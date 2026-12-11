-- SCHEMA из storage.py версии 542a10a.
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
    device_page_before INTEGER CHECK (device_page_before BETWEEN 0 AND device_page_count)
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
