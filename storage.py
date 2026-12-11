from collections.abc import Iterator
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
import re
import sqlite3
from unicodedata import normalize


SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    page_count INTEGER CHECK (page_count > 0),
    cover BLOB,
    start_date TEXT,
    reading_status TEXT NOT NULL DEFAULT 'unread' CHECK (reading_status IN ('unread', 'reading', 'finished')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS reading_entries (
    id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    pages INTEGER NOT NULL CHECK (pages >= 0),
    start_time TEXT,
    end_time TEXT,
    minutes INTEGER,
    page_before INTEGER CHECK (page_before >= 0),
    page_after INTEGER CHECK (page_after >= page_before),
    CHECK (
        (start_time IS NULL AND end_time IS NULL AND minutes IS NULL) OR
        (start_time IS NOT NULL AND end_time IS NOT NULL AND minutes IS NOT NULL AND minutes > 0)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS reading_day_totals
    ON reading_entries (book_id, day) WHERE start_time IS NULL;
CREATE INDEX IF NOT EXISTS reading_entries_day ON reading_entries (day, book_id);
CREATE INDEX IF NOT EXISTS reading_entries_book_time ON reading_entries (book_id, day, start_time);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    book_id INTEGER REFERENCES books(id) ON DELETE CASCADE,
    session_id INTEGER REFERENCES reading_entries(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'note' CHECK (kind IN ('note', 'quote')),
    body TEXT NOT NULL CHECK (length(trim(body)) BETWEEN 1 AND 6000),
    created_at TEXT NOT NULL,
    CHECK (session_id IS NULL OR book_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS notes_book ON notes (book_id, id);
CREATE INDEX IF NOT EXISTS notes_session ON notes (session_id, id);

CREATE TABLE IF NOT EXISTS reading_timer (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL,
    stopped_at TEXT,
    paused_at TEXT,
    paused_seconds REAL NOT NULL DEFAULT 0 CHECK (paused_seconds >= 0),
    page_before INTEGER NOT NULL CHECK (page_before >= 0),
    device_page_count INTEGER CHECK (device_page_count > 0),
    device_page_before INTEGER CHECK (device_page_before BETWEEN 0 AND device_page_count),
    timer_id TEXT
);

CREATE TABLE IF NOT EXISTS api_receipts (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY (scope, key)
);

CREATE TABLE IF NOT EXISTS music_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    stored_name TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS daily_reading AS
SELECT book_id, day,
    COALESCE(MAX(pages) FILTER (WHERE start_time IS NULL), SUM(pages)) AS pages,
    COALESCE(SUM(minutes), 0) AS minutes,
    COUNT(start_time) AS sessions,
    MAX(pages) FILTER (WHERE start_time IS NULL) AS manual_pages
FROM reading_entries GROUP BY book_id, day;
"""

BOOK_BOOKMARK = """
LEFT JOIN reading_entries AS bookmark ON bookmark.id = (
    SELECT id FROM reading_entries WHERE book_id = books.id AND page_after IS NOT NULL
    ORDER BY day DESC, start_time DESC, id DESC LIMIT 1
)
"""

BOOK_METADATA = """
SELECT books.id, books.title, books.author, books.description, books.page_count, books.start_date,
       books.reading_status, bookmark.page_after AS last_page
FROM books
""" + BOOK_BOOKMARK

BOOK_SUMMARY = """
SELECT books.id, books.title, books.author, books.description, books.page_count,
       books.reading_status,
       books.cover IS NOT NULL AS has_cover,
       COALESCE(SUM(daily_reading.pages), 0) AS pages_read,
       bookmark.page_after AS last_page,
       CASE WHEN bookmark.page_after IS NOT NULL THEN bookmark.page_after
           + COALESCE(SUM(daily_reading.pages) FILTER (WHERE daily_reading.day > bookmark.day), 0)
           + (SELECT COALESCE(SUM(later.pages), 0) FROM reading_entries AS later
              WHERE later.book_id = books.id AND later.day = bookmark.day
                AND (later.start_time, later.id) > (bookmark.start_time, bookmark.id))
       END AS reading_position,
       COALESCE(SUM(daily_reading.minutes), 0) AS minutes_read,
       books.start_date,
       COALESCE(books.start_date, MIN(daily_reading.day)) AS started_on,
       MAX(daily_reading.day) AS last_read
FROM books LEFT JOIN daily_reading ON books.id = daily_reading.book_id
""" + BOOK_BOOKMARK


BOOKS_PER_PAGE = 12
NOTE_ROWS = """
SELECT n.*, b.title AS book_title, e.day AS session_day, e.start_time, e.end_time
FROM notes AS n LEFT JOIN books AS b ON b.id = n.book_id
LEFT JOIN reading_entries AS e ON e.id = n.session_id
"""


def search_text(value: str) -> str:
    return normalize('NFKC', value).casefold().replace('ё', 'е')


class Storage:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        db.create_function('search_text', 1, search_text, deterministic=True)
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode = WAL')
            db.executescript(SCHEMA)
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(books)')}
            if 'start_date' not in columns:
                db.execute('ALTER TABLE books ADD COLUMN start_date TEXT')
            if 'reading_status' not in columns:
                db.execute("""ALTER TABLE books ADD COLUMN reading_status TEXT NOT NULL DEFAULT 'unread'
                              CHECK (reading_status IN ('unread', 'reading', 'finished'))""")
                db.execute("""UPDATE books SET reading_status = 'reading'
                              WHERE start_date IS NOT NULL OR id IN (SELECT book_id FROM reading_entries)""")
            entries = {row['name'] for row in db.execute('PRAGMA table_info(reading_entries)')}
            if 'page_before' not in entries:
                db.execute('ALTER TABLE reading_entries ADD COLUMN page_before INTEGER CHECK (page_before >= 0)')
            if 'page_after' not in entries:
                db.execute('ALTER TABLE reading_entries ADD COLUMN page_after INTEGER CHECK (page_after >= page_before)')
            db.execute('''CREATE INDEX IF NOT EXISTS reading_entries_bookmark
                          ON reading_entries (book_id, day DESC, start_time DESC, id DESC, page_after)
                          WHERE page_after IS NOT NULL''')
            timer = {row['name'] for row in db.execute('PRAGMA table_info(reading_timer)')}
            if 'paused_at' not in timer:
                db.execute('ALTER TABLE reading_timer ADD COLUMN paused_at TEXT')
            if 'paused_seconds' not in timer:
                db.execute('ALTER TABLE reading_timer ADD COLUMN paused_seconds REAL NOT NULL DEFAULT 0 CHECK (paused_seconds >= 0)')
            if 'device_page_count' not in timer:
                db.execute('ALTER TABLE reading_timer ADD COLUMN device_page_count INTEGER CHECK (device_page_count > 0)')
            if 'device_page_before' not in timer:
                db.execute('ALTER TABLE reading_timer ADD COLUMN device_page_before INTEGER CHECK (device_page_before BETWEEN 0 AND device_page_count)')
            if 'timer_id' not in timer:
                db.execute('ALTER TABLE reading_timer ADD COLUMN timer_id TEXT')
            # The previous version can insert a timer without an ID during a rollback.
            db.execute('UPDATE reading_timer SET timer_id = lower(hex(randomblob(16))) WHERE timer_id IS NULL')

    def books_page(
        self, db: sqlite3.Connection, query: str, requested_page: int, status: str = '', *, summary: bool = True,
    ) -> tuple[list[sqlite3.Row], int, int, int]:
        normalized = search_text(query)
        terms = list(dict.fromkeys(re.findall(r'[^\W_]+', normalized))) or ([normalized] if normalized else [])
        match = "instr(search_text(books.title || ' ' || books.author), ?) > 0"
        conditions = [match] * len(terms)
        params = terms.copy()
        if status:
            conditions.append('books.reading_status = ?')
            params.append(status)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        count = db.execute('SELECT COUNT(*) FROM books' + where, params).fetchone()[0]
        page_count = max(1, (count + BOOKS_PER_PAGE - 1) // BOOKS_PER_PAGE)
        current = min(max(requested_page, 1), page_count)
        if summary:
            selection = BOOK_SUMMARY + where + ' GROUP BY books.id'
            last_read = 'last_read'
        else:
            selection = BOOK_METADATA + where
            last_read = '(SELECT MAX(day) FROM reading_entries WHERE book_id = books.id)'
        books = db.execute(
            selection + f''' ORDER BY (books.reading_status = 'reading') DESC,
                       {last_read} DESC, books.id DESC LIMIT ? OFFSET ?''',
            (*params, BOOKS_PER_PAGE, (current - 1) * BOOKS_PER_PAGE),
        ).fetchall()
        return books, count, current, page_count

    def book(self, db: sqlite3.Connection, book_id: int) -> sqlite3.Row | None:
        return db.execute(BOOK_SUMMARY + ' WHERE books.id = ? GROUP BY books.id', (book_id,)).fetchone()

    def book_metadata(self, db: sqlite3.Connection, book_id: int) -> sqlite3.Row | None:
        return db.execute(BOOK_METADATA + ' WHERE books.id = ?', (book_id,)).fetchone()

    def timer(self, db: sqlite3.Connection) -> sqlite3.Row | None:
        return db.execute('''SELECT reading_timer.*, books.title, books.author
                             FROM reading_timer JOIN books ON books.id = book_id''').fetchone()

    def daily_for_day(self, db: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
        return db.execute(
            '''SELECT b.id, b.title, b.author, b.cover IS NOT NULL AS has_cover, d.* FROM daily_reading d
               JOIN books b ON b.id = d.book_id WHERE day = ? ORDER BY b.title, b.id''',
            (day,),
        ).fetchall()

    def sessions_for_day(self, db: sqlite3.Connection, day: str, book_id: int | None = None) -> list[sqlite3.Row]:
        query = '''SELECT e.*, b.title FROM reading_entries e JOIN books b ON b.id = e.book_id
                   WHERE e.day = ? AND e.start_time IS NOT NULL'''
        params = (day,)
        if book_id is not None:
            query += ' AND e.book_id = ?'
            params += (book_id,)
        return db.execute(query + ' ORDER BY e.start_time, e.id', params).fetchall()

    def notes(self, db: sqlite3.Connection, *, query: str = '', book_id: int | None = None,
              session_id: int | None = None, general: bool = False, limit: int = -1) -> list[sqlite3.Row]:
        conditions = []
        params = []
        if session_id is not None:
            conditions.append('n.session_id = ?')
            params.append(session_id)
        elif general:
            conditions.append('n.book_id IS NULL')
        elif book_id is not None:
            conditions.append('n.book_id = ?')
            params.append(book_id)
        if query:
            conditions.append("instr(search_text(n.body || ' ' || COALESCE(b.title, '')), ?) > 0")
            params.append(search_text(query))
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        return db.execute(NOTE_ROWS + where + ' ORDER BY n.id DESC LIMIT ?', (*params, limit)).fetchall()

    def note(self, db: sqlite3.Connection, note_id: int) -> sqlite3.Row | None:
        return db.execute(NOTE_ROWS + ' WHERE n.id = ?', (note_id,)).fetchone()

    def page_before_session(
        self, db: sqlite3.Connection, book_id: int, day: str, start_time: str = '23:59', entry_id: int | None = None,
    ) -> int:
        prior = db.execute(
            '''SELECT day, start_time, pages, page_after FROM reading_entries
               WHERE book_id = ? AND id IS NOT ? AND (
                   day < ? OR (day = ? AND (start_time < ? OR (start_time = ? AND (? IS NULL OR id < ?))))
               ) ORDER BY day, start_time, id''',
            (book_id, entry_id, day, day, start_time, start_time, entry_id, entry_id),
        )
        position = 0
        for _, entries in groupby(prior, key=lambda entry: entry['day']):
            start, counted, daily_total = position, 0, None
            for entry in entries:
                if entry['start_time'] is None:
                    daily_total = entry['pages']
                elif entry['page_after'] is not None:
                    # An explicit position already includes the earlier reading that day.
                    start, counted, daily_total = entry['page_after'], 0, None
                else:
                    counted += entry['pages']
            position = start + (counted if daily_total is None else daily_total)
        return position

    def save_daily_total(self, db: sqlite3.Connection, book_id: int, day: str, pages: int) -> None:
        db.execute(
            '''INSERT INTO reading_entries (book_id, day, pages) VALUES (?, ?, ?)
               ON CONFLICT(book_id, day) WHERE start_time IS NULL
               DO UPDATE SET pages = excluded.pages''',
            (book_id, day, pages),
        )
