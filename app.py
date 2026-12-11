from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from hmac import compare_digest
from io import BytesIO
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import os

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.sessions import SessionMiddleware

import music
from http_api import APIAccess, PREFIX, make_api
from reading import Reading, hours, timer_matches
from storage import BOOKS_PER_PAGE, Storage

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
USERNAME = os.environ['TRACKER_USERNAME']
PASSWORD = os.environ['TRACKER_PASSWORD']
SECRET = os.environ['TRACKER_SESSION_SECRET']
API_TOKEN = os.getenv('TRACKER_API_TOKEN', '')
if not USERNAME or not PASSWORD or len(SECRET) < 32:
    raise RuntimeError('Заполни TRACKER_USERNAME, TRACKER_PASSWORD и TRACKER_SESSION_SECRET в .env.')

ZONE = ZoneInfo(os.getenv('TRACKER_TIMEZONE', 'Europe/Moscow'))
DB = Storage(ROOT / os.getenv('TRACKER_DB_PATH', 'data/reading.sqlite3'))
reading = Reading(DB, ZONE, lambda: datetime.now(UTC))
MAX_COVER_BYTES = 6 * 1024 * 1024
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')
WEEKDAYS = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')
READING_STATUSES = {'reading': 'Читаю', 'finished': 'Прочитано', 'unread': 'Не читал'}


@asynccontextmanager
async def lifespan(_: FastAPI):
    DB.initialize()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware, secret_key=SECRET, session_cookie='reading_tracker_session',
    max_age=60 * 60 * 24 * 30,
    https_only=os.getenv('TRACKER_SECURE_COOKIE', 'false').lower() == 'true',
)
app.add_middleware(APIAccess, get_token=lambda: API_TOKEN)
app.mount(PREFIX, make_api(DB, reading))
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')
templates = Jinja2Templates(directory=ROOT / 'templates')


def today() -> date:
    return reading.clock().astimezone(ZONE).date()


def format_day(value: str | date) -> str:
    day = date.fromisoformat(value) if isinstance(value, str) else value
    return f'{day.day} {MONTHS[day.month - 1]}'


def duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if hours:
        return f'{hours} ч {rest} мин' if rest else f'{hours} ч'
    return f'{minutes} мин'


def book_count(value: int) -> str:
    if 11 <= value % 100 <= 14:
        word = 'книг'
    elif value % 10 == 1:
        word = 'книга'
    elif 2 <= value % 10 <= 4:
        word = 'книги'
    else:
        word = 'книг'
    return f'{value} {word}'


def shelf_query(page: int, query: str, status: str, **extra: str) -> str:
    params = {'q': query.strip()[:240], 'status': status if status in READING_STATUSES else '',
              'page': page if page > 1 else '', **extra}
    encoded = urlencode({key: value for key, value in params.items() if value})
    return f'?{encoded}' if encoded else ''


def page_url(page: int, query: str, status: str = '') -> str:
    return f'/{shelf_query(page, query, status)}#shelf'


def page_links(current: int, last: int) -> list[int | None]:
    if last <= 5:
        return list(range(1, last + 1))
    visible = sorted({1, last, *range(max(1, current - 1), min(last, current + 1) + 1)})
    result: list[int | None] = [visible[0]]
    for previous, following in zip(visible, visible[1:]):
        if following - previous > 1:
            result.append(None)
        result.append(following)
    return result


templates.env.filters.update(date_ru=format_day, duration=duration, book_count=book_count)
templates.env.globals.update(page_url=page_url, shelf_query=shelf_query, reading_statuses=READING_STATUSES)


def redirect(path: str):
    return RedirectResponse(path, status_code=303)


def view(request: Request, name: str, *, status_code: int = 200, **context):
    if 'csrf' not in request.session:
        request.session['csrf'] = token_urlsafe(32)
    return templates.TemplateResponse(
        request=request, name=f'{name}.html', context={'csrf': request.session['csrf'], **context},
        status_code=status_code, headers={'Cache-Control': 'no-store'},
    )


def check_csrf(request: Request, form) -> None:
    token = request.session.get('csrf', '')
    if not token or not compare_digest(token.encode(), str(form.get('csrf', '')).encode()):
        raise HTTPException(403, 'Срок действия формы истёк. Обнови страницу.')


def parse_day(value: str | None) -> date:
    if not value:
        return today()
    try:
        day = date.fromisoformat(value)
        if not (date(1900, 1, 1) <= day <= date(9998, 12, 31)):
            raise ValueError
        return day
    except ValueError as error:
        raise ValueError('Укажи корректную дату.') from error


def number(value: str, minimum: int, label: str) -> int:
    try:
        result = int(value)
        if not (minimum <= result <= 1_000_000):
            raise ValueError
        return result
    except ValueError as error:
        raise ValueError(f'{label} — укажи целое число от {minimum}.') from error


def week_totals(db, first_day: date):
    last_day = first_day + timedelta(days=6)
    return {row['day']: row for row in db.execute(
        '''SELECT day, SUM(pages) AS pages, SUM(minutes) AS minutes
           FROM daily_reading WHERE day BETWEEN ? AND ? GROUP BY day''',
        (first_day.isoformat(), last_day.isoformat()),
    )}


def week_chart(first_day: date, totals):
    peak = max((row['pages'] for row in totals.values()), default=0)
    chart = []
    for offset in range(7):
        day = first_day + timedelta(days=offset)
        item = totals.get(day.isoformat())
        pages = item['pages'] if item else 0
        chart.append({'day': day, 'label': WEEKDAYS[day.weekday()], 'pages': pages,
                      'logged': bool(item), 'height': 100 * pages / peak if peak else 0})
    return chart


@app.get('/login')
def login_page(request: Request):
    return redirect('/') if request.session.get('authenticated') else view(request, 'login')


@app.post('/login')
async def login(request: Request):
    async with request.form(max_fields=4, max_files=0) as form:
        check_csrf(request, form)
        username = str(form.get('username', '')).strip()
        password = str(form.get('password', ''))
        valid_name = compare_digest(username.encode(), USERNAME.encode())
        valid_password = compare_digest(password.encode(), PASSWORD.encode())
        if not (valid_name and valid_password):
            return view(request, 'login', status_code=401, error='Проверь логин и пароль.', username=username)
    request.session.clear()
    request.session['authenticated'] = True
    return redirect('/')


@app.post('/logout')
async def logout(request: Request):
    async with request.form(max_fields=2, max_files=0) as form:
        check_csrf(request, form)
    request.session.clear()
    return redirect('/login')


@app.get('/')
def dashboard(request: Request, q: str = '', page: int = 1, status: str = ''):
    if not request.session.get('authenticated'):
        return redirect('/login')
    query = q.strip()[:240]
    status_filter = status if status in READING_STATUSES else ''
    now = today()
    first_day = now - timedelta(days=6)
    with DB.connect() as db:
        db.execute('BEGIN')
        books, count, current_page, page_count = DB.books_page(db, query, page, status_filter)
        overview = not query and not status_filter and current_page == 1
        week = week_totals(db, first_day) if overview else {}
    chart = week_chart(first_day, week) if overview else []
    current = week.get(now.isoformat())
    return view(request, 'index', page='books', books=books, today=now, chart=chart,
                pages=current['pages'] if current else 0, minutes=current['minutes'] if current else 0,
                days_active=len(week), overview=overview, query=query, status_filter=status_filter,
                count=count, current_page=current_page,
                page_count=page_count, page_links=page_links(current_page, page_count),
                first_result=(current_page - 1) * BOOKS_PER_PAGE + 1,
                last_result=(current_page - 1) * BOOKS_PER_PAGE + len(books))


@app.get('/journal')
def journal(request: Request, day: str | None = None):
    if not request.session.get('authenticated'):
        return redirect('/login')
    try:
        selected = parse_day(day)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    now = today()
    first_day = selected - timedelta(days=selected.weekday())
    with DB.connect() as db:
        db.execute('BEGIN')
        entries = DB.daily_for_day(db, selected.isoformat())
        sessions = DB.sessions_for_day(db, selected.isoformat())
        week = week_totals(db, first_day)
    return view(request, 'journal', page='journal', day=selected, today=now, entries=entries, sessions=sessions,
                week=week_chart(first_day, week), week_pages=sum(row['pages'] for row in week.values()),
                missing_time=any(not row['sessions'] for row in entries),
                previous=selected - timedelta(days=1), next_day=selected + timedelta(days=1),
                pages=sum(row['pages'] for row in entries), minutes=sum(row['minutes'] for row in entries))


def get_book(db, book_id: int):
    book = DB.book(db, book_id)
    if book is None:
        raise HTTPException(404, 'Книга не найдена.')
    return book


def note_books(db):
    return db.execute('SELECT id, title, author FROM books ORDER BY search_text(title), id').fetchall()


def get_note(db, note_id: int):
    note = DB.note(db, note_id)
    if note is None:
        raise HTTPException(404, 'Заметка не найдена.')
    return note


def note_session(db, session_id: int):
    session = db.execute(
        '''SELECT e.id, e.book_id, e.day, e.start_time, e.end_time, b.title AS book_title
           FROM reading_entries e JOIN books b ON b.id = e.book_id
           WHERE e.id = ? AND e.start_time IS NOT NULL''', (session_id,),
    ).fetchone()
    if session is None:
        raise HTTPException(404, 'Сеанс не найден.')
    return session


def note_return(source: str, book_id: int | None, session) -> str:
    if source == 'book' and book_id is not None:
        path = f'/books/{book_id}'
        return f"{path}?day={session['day']}#session-{session['id']}" if session else f'{path}#book-notes'
    if session:
        return f"/notes?session_id={session['id']}"
    return f'/notes?book={book_id}' if book_id is not None else '/notes'


@app.get('/notes')
def notebook(request: Request, q: str = '', book: str = '', session_id: int | None = None):
    if not request.session.get('authenticated'):
        return redirect('/login')
    query = q.strip()[:240]
    with DB.connect() as db:
        books = note_books(db)
        session = note_session(db, session_id) if session_id is not None else None
        book_id = session['book_id'] if session else next((item['id'] for item in books if str(item['id']) == book), None)
        general = not session and book == 'general'
        notes = DB.notes(db, query=query, book_id=book_id, session_id=session_id, general=general)
    return view(request, 'notes', page='notes', query=query, book_filter='general' if general else str(book_id or ''),
                books=books, book_id=book_id, session=session, notes=notes)


@app.api_route('/notes/new', methods=['GET', 'POST'])
@app.api_route('/notes/{note_id}/edit', methods=['GET', 'POST'])
async def write_note(request: Request, note_id: int | None = None, book_id: int | None = None,
                     session_id: int | None = None, source: str = ''):
    if not request.session.get('authenticated'):
        return redirect('/login')
    submitted = request.method == 'POST'
    if submitted:
        async with request.form(max_files=0, max_fields=4) as form:
            check_csrf(request, form)
            values = {key: str(form.get(key, '')).strip() for key in ('body', 'kind', 'book_id')}
    error = None
    with DB.connect() as db:
        if submitted:
            db.execute('BEGIN IMMEDIATE')
        note = get_note(db, note_id) if note_id is not None else None
        books = note_books(db)
        if note:
            book_id, session_id = note['book_id'], note['session_id']
        session = note_session(db, session_id) if session_id is not None else None
        if session:
            if book_id is not None and book_id != session['book_id']:
                raise HTTPException(404, 'Сеанс этой книги не найден.')
            book_id = session['book_id']
        if not submitted:
            values = {'body': note['body'] if note else '', 'kind': note['kind'] if note else 'note',
                      'book_id': str(book_id or '')}
        else:
            chosen = book_id if session else next((item['id'] for item in books if str(item['id']) == values['book_id']), None)
            if not 1 <= len(values['body']) <= 6000:
                error = 'Введи текст заметки до 6000 символов.'
            elif values['kind'] not in ('note', 'quote'):
                error = 'Выбери заметку или цитату.'
            elif not session and values['book_id'] and chosen is None:
                error = 'Выбери книгу из списка.'
            else:
                fields = (chosen, values['kind'], values['body'])
                if note:
                    db.execute('UPDATE notes SET book_id = ?, kind = ?, body = ? WHERE id = ?', (*fields, note_id))
                else:
                    db.execute('''INSERT INTO notes (book_id, kind, body, session_id, created_at) VALUES (?, ?, ?, ?, ?)''',
                               (*fields, session_id, datetime.now(ZONE).isoformat(timespec='seconds')))
                return redirect(note_return(source, chosen, session))
    action = f'/notes/{note_id}/edit' if note else '/notes/new'
    params = {key: value for key, value in (('book_id', book_id), ('session_id', session_id), ('source', source)) if value}
    back = note_return(source, book_id, session)
    action += f'?{urlencode(params)}' if params else ''
    if '#' in back:
        action += '#' + back.split('#', 1)[1]
    return view(request, 'note_form', page='notes', note=note, books=books, session=session, values=values, error=error,
                action=action, back=back, status_code=400 if error else 200)


@app.post('/notes/{note_id}/remove')
async def remove_note(request: Request, note_id: int, source: str = ''):
    if not request.session.get('authenticated'):
        return redirect('/login')
    async with request.form(max_files=0, max_fields=1) as form:
        check_csrf(request, form)
    with DB.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        note = get_note(db, note_id)
        session = note_session(db, note['session_id']) if note['session_id'] is not None else None
        db.execute('DELETE FROM notes WHERE id = ?', (note_id,))
    return redirect(note_return(source, note['book_id'], session))


@app.get('/books/new')
def new_book(request: Request):
    if not request.session.get('authenticated'):
        return redirect('/login')
    return view(request, 'book_form', page='books', values={})


@app.get('/books/{book_id}/edit')
def edit_book(request: Request, book_id: int):
    if not request.session.get('authenticated'):
        return redirect('/login')
    with DB.connect() as db:
        book = get_book(db, book_id)
    return view(request, 'book_form', page='books', book=book, values=dict(book))


def read_cover(file: UploadFile) -> bytes:
    raw = file.file.read(MAX_COVER_BYTES + 1)
    if len(raw) > MAX_COVER_BYTES:
        raise ValueError('Обложка должна быть не больше 6 МБ.')
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > 20_000_000:
                raise ValueError('Выбери JPEG, PNG или WebP размером до 20 мегапикселей.')
            prepared = ImageOps.exif_transpose(image).convert('RGBA')
            prepared.thumbnail((600, 900))
            result = Image.new('RGB', prepared.size, '#f4efe7')
            result.paste(prepared, mask=prepared.getchannel('A'))
            output = BytesIO()
            result.save(output, 'WEBP', quality=85)
            return output.getvalue()
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError('Не удалось открыть обложку. Выбери JPEG, PNG или WebP.') from error


@app.post('/books/new')
@app.post('/books/{book_id}/edit')
async def save_book(request: Request, book_id: int | None = None):
    if not request.session.get('authenticated'):
        return redirect('/login')
    with DB.connect() as db:
        book = get_book(db, book_id) if book_id is not None else None
    async with request.form(max_files=1, max_fields=10) as form:
        check_csrf(request, form)
        values = {key: str(form.get(key, '')).strip() for key in ('title', 'author', 'description', 'page_count', 'start_date')}
        try:
            if not 1 <= len(values['title']) <= 200 or not 1 <= len(values['author']) <= 160:
                raise ValueError('Укажи название до 200 символов и автора до 160 символов.')
            if len(values['description']) > 1500:
                raise ValueError('Описание должно быть не длиннее 1500 символов.')
            pages = number(values['page_count'], 1, 'Количество страниц') if values['page_count'] else None
            start_date = parse_day(values['start_date']).isoformat() if values['start_date'] else None
            upload = form.get('cover')
            cover = read_cover(upload) if isinstance(upload, UploadFile) and upload.filename else None
        except ValueError as error:
            return view(request, 'book_form', page='books', status_code=400, book=book, values=values, error=str(error))
        remove_cover = form.get('remove_cover') == 'on'
    fields = (values['title'], values['author'], values['description'], pages, start_date)
    with DB.connect() as db:
        if book_id is None:
            book_id = db.execute(
                'INSERT INTO books(title, author, description, page_count, start_date, cover) VALUES (?, ?, ?, ?, ?, ?)',
                (*fields, cover),
            ).lastrowid
        else:
            db.execute(
                '''UPDATE books SET title = ?, author = ?, description = ?, page_count = ?, start_date = ?,
                   cover = CASE WHEN ? IS NOT NULL THEN ? WHEN ? THEN NULL ELSE cover END WHERE id = ?''',
                (*fields, cover, cover, remove_cover, book_id),
            )
    return redirect(f'/books/{book_id}')


@app.get('/books/{book_id}/cover')
def cover(request: Request, book_id: int):
    if not request.session.get('authenticated'):
        raise HTTPException(404)
    with DB.connect() as db:
        item = db.execute('SELECT cover FROM books WHERE id = ?', (book_id,)).fetchone()
    if not item or item['cover'] is None:
        raise HTTPException(404)
    return Response(item['cover'], media_type='image/webp', headers={'Cache-Control': 'private, no-cache'})


@app.get('/music/tracks')
def music_tracks(request: Request):
    if not request.session.get('authenticated'):
        raise HTTPException(401, 'Войди в журнал, чтобы открыть плейлист.')
    with DB.connect() as db:
        tracks = db.execute('SELECT id, title FROM music_tracks ORDER BY id').fetchall()
    return {'tracks': [dict(track) for track in tracks]}


@app.post('/music/tracks', status_code=204)
async def upload_music(request: Request):
    if not request.session.get('authenticated'):
        raise HTTPException(401, 'Войди в журнал, чтобы загрузить музыку.')
    async with request.form(max_files=music.MAX_TRACKS + 1, max_fields=2) as form:
        check_csrf(request, form)
        tracks = [music.TrackInput(file.filename, file.file, file.size or 0) for file in form.getlist('tracks')
                  if isinstance(file, UploadFile) and file.filename]
        playlist = form.get('playlist')
        try:
            await run_in_threadpool(music.add_tracks, DB, tracks,
                                    playlist.file if isinstance(playlist, UploadFile) and playlist.filename else None)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        except OSError as error:
            raise HTTPException(500, 'Не удалось записать музыку на диск.') from error
    return Response(status_code=204)


@app.get('/music/tracks/{track_id}/audio')
def track_audio(request: Request, track_id: int):
    if not request.session.get('authenticated'):
        raise HTTPException(404)
    with DB.connect() as db:
        track = db.execute('SELECT stored_name, media_type FROM music_tracks WHERE id = ?', (track_id,)).fetchone()
    path = music.track_dir(DB) / track['stored_name'] if track else None
    if path is None or not path.is_file():
        raise HTTPException(404, 'Трек не найден.')
    return FileResponse(path, media_type=track['media_type'],
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@app.post('/music/tracks/{track_id}/remove', status_code=204)
async def remove_track(request: Request, track_id: int):
    if not request.session.get('authenticated'):
        raise HTTPException(401, 'Войди в журнал, чтобы изменить плейлист.')
    async with request.form(max_files=0, max_fields=1) as form:
        check_csrf(request, form)
    with DB.connect() as db:
        removed = db.execute('DELETE FROM music_tracks WHERE id = ? RETURNING stored_name', (track_id,)).fetchone()
    if removed:
        (music.track_dir(DB) / removed['stored_name']).unlink(missing_ok=True)
    return Response(status_code=204)


def book_page(request: Request, book_id: int, day: date, *, error=None, values=None,
              saved=None, mode=None, current_page=1, query='', status_filter=''):
    with DB.connect() as db:
        db.execute('BEGIN')
        book = get_book(db, book_id)
        history = db.execute('SELECT * FROM daily_reading WHERE book_id = ? ORDER BY day DESC', (book_id,)).fetchall()
        sessions = db.execute(
            '''SELECT reading_entries.*, (SELECT COUNT(*) FROM notes WHERE session_id = reading_entries.id) AS note_count
               FROM reading_entries WHERE book_id = ? AND day = ? AND start_time IS NOT NULL
               ORDER BY start_time, id''', (book_id, day.isoformat()),
        ).fetchall()
        recent_notes = DB.notes(db, book_id=book_id, limit=3)
        summary = next((row for row in history if row['day'] == day.isoformat()), None)
        suggested_page = DB.page_before_session(db, book_id, day.isoformat())
        timer = DB.timer(db)
        now = reading.clock().astimezone(ZONE)
        timer_start_page = None if timer else DB.page_before_session(db, book_id, now.date().isoformat(), now.strftime('%H:%M'))
    return view(request, 'book', page='books', book=book, day=day, today=today(), history=history,
                sessions=sessions, recent_notes=recent_notes, summary=summary,
                error=error, values=values or {}, mode=mode, saved=saved,
                suggested_page=suggested_page, latest_session_time=sessions[-1]['start_time'] if sessions else '',
                timer_start_page=timer_start_page,
                timer=timer, timing=reading.timing(timer) if timer and timer['book_id'] == book_id else None,
                shelf_url=page_url(current_page, query, status_filter),
                status_action=f'/books/{book_id}/status' + shelf_query(current_page, query, status_filter, day=day.isoformat()),
                status_code=400 if error else 200)


@app.get('/books/{book_id}')
def show_book(request: Request, book_id: int, day: str | None = None, saved: str | None = None,
              q: str = '', page: int = 1, status: str = ''):
    if not request.session.get('authenticated'):
        return redirect('/login')
    try:
        selected = parse_day(day)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return book_page(request, book_id, selected, saved=saved, current_page=page, query=q, status_filter=status)


@app.post('/books/{book_id}/status')
async def change_reading_status(request: Request, book_id: int, q: str = '', page: int = 1,
                                status: str = '', day: str = '', source: str = ''):
    if not request.session.get('authenticated'):
        return redirect('/login')
    async with request.form(max_files=0, max_fields=2) as form:
        check_csrf(request, form)
        reading_status = str(form.get('reading_status', ''))
    if reading_status not in READING_STATUSES:
        raise HTTPException(400, 'Выбери статус чтения.')
    with DB.connect() as db:
        result = db.execute('UPDATE books SET reading_status = ? WHERE id = ?', (reading_status, book_id))
        if not result.rowcount:
            raise HTTPException(404, 'Книга не найдена.')
    if source == 'shelf':
        return redirect(page_url(1, q, status))
    return redirect(f'/books/{book_id}{shelf_query(page, q, status, day=day)}#reading-status')


@app.post('/books/{book_id}/timer')
async def update_timer(request: Request, book_id: int):
    if not request.session.get('authenticated'):
        return redirect('/login')
    async with request.form(max_files=0, max_fields=4) as form:
        check_csrf(request, form)
        action = str(form.get('action', ''))
        token = str(form.get('timer_started_at', ''))
        page_before = str(form.get('page_before', '')).strip()
        device_count = str(form.get('device_page_count', '')).strip()
    day = today()
    try:
        if action not in ('start', 'stop', 'discard', 'pause', 'resume'):
            raise HTTPException(400, 'Неизвестное действие с таймером.')
        with DB.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            get_book(db, book_id)
            now = reading.clock()
            day = now.astimezone(ZONE).date()
            existing = DB.timer(db)
            if existing and existing['book_id'] != book_id:
                return redirect(f"/books/{existing['book_id']}#reading-timer")
            before = total = None
            if action == 'start' and existing is None:
                before = number(page_before, 0, 'Страница до сеанса') if page_before else None
                total = number(device_count, 1, 'Страниц на устройстве') if device_count else None
            reading.change_timer(
                db, existing, now, action=action, book_id=book_id, started_at=token if action != 'start' else None,
                page_before=before, device_page_count=total,
            )
            if existing and timer_matches(existing, started_at=token):
                day = reading.timing(existing, now)['day']
    except ValueError as error:
        return book_page(request, book_id, day, error=str(error), mode='timer-start',
                         values={'page_before': page_before, 'device_page_count': device_count})
    return redirect(f'/books/{book_id}?day={day.isoformat()}#reading-timer')


@app.post('/books/{book_id}/reading')
async def record_reading(request: Request, book_id: int):
    if not request.session.get('authenticated'):
        return redirect('/login')
    async with request.form(max_files=0, max_fields=11) as form:
        check_csrf(request, form)
        values = {key: str(form.get(key, '')).strip() for key in (
            'day', 'pages', 'start_time', 'end_time', 'entry_id', 'page_before', 'page_after', 'timer_started_at', 'device_page_count',
        )}
        mode = str(form.get('mode', ''))
    if mode not in ('session', 'total'):
        raise HTTPException(400, 'Выбери сеанс или итог дня.')
    entry_id = None
    original_day = None
    original = None
    if mode == 'session' and values['entry_id']:
        try:
            entry_id = int(values['entry_id'])
        except ValueError as error:
            raise HTTPException(400, 'Неверный номер сеанса.') from error
        with DB.connect() as db:
            original = db.execute(
                '''SELECT day, start_time, end_time, minutes FROM reading_entries
                   WHERE id = ? AND book_id = ? AND start_time IS NOT NULL''',
                (entry_id, book_id),
            ).fetchone()
        if original is None:
            raise HTTPException(404, 'Сеанс не найден.')
        original_day = date.fromisoformat(original['day'])
    selected = today()
    from_timer = bool(values['timer_started_at'])
    if from_timer and (mode != 'session' or entry_id is not None):
        raise HTTPException(400, 'Таймер создаёт новый сеанс.')
    try:
        selected = parse_day(values['day'])
        minutes = None
        if mode == 'session' and not from_timer:
            if original and (selected, values['start_time'], values['end_time']) == (
                original_day, original['start_time'], original['end_time'],
            ):
                minutes = original['minutes']
            else:
                minutes = hours(values['start_time'], values['end_time'])
        page_before = page_after = None
        if mode == 'session' and values['page_after']:
            if values['pages']:
                raise ValueError('Укажи страницу остановки или количество прочитанных страниц.')
            page_after = number(values['page_after'], 0, 'Страница остановки')
            if values['page_before']:
                page_before = number(values['page_before'], 0, 'Страница до сеанса')
            pages = 0
        else:
            if mode == 'session' and values['page_before'] and not from_timer:
                raise ValueError('Укажи, на какой странице остановился.')
            pages = number(values['pages'], 0, 'Прочитано страниц')
        with DB.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            book = get_book(db, book_id)
            if mode == 'total':
                DB.save_daily_total(db, book_id, selected.isoformat(), pages)
            else:
                timer = None
                total = number(values['device_page_count'], 1, 'Страниц на устройстве') if values['device_page_count'] else None
                if from_timer:
                    timer = DB.timer(db)
                    if not timer or not timer['stopped_at'] or not timer_matches(
                        timer, book_id=book_id, started_at=values['timer_started_at'],
                    ):
                        raise ValueError('Этот таймер уже закрыт или ещё идёт. Проверь текущий сеанс.')
                    selected = reading.timing(timer)['day']
                saved_id = reading.save_session(
                    db, book, day=selected, start_time=values['start_time'], end_time=values['end_time'],
                    minutes=minutes, pages=pages, page_before=page_before, page_after=page_after,
                    device_page_count=total, entry_id=entry_id, timer=timer,
                )
                if saved_id is None:
                    raise HTTPException(404, 'Сеанс не найден.')
    except ValueError as error:
        return book_page(request, book_id, original_day or selected, error=str(error), values=values, mode=mode)
    return redirect(f'/books/{book_id}?day={selected.isoformat()}&saved={mode}')


@app.post('/books/{book_id}/reading/remove')
async def remove_reading(request: Request, book_id: int):
    if not request.session.get('authenticated'):
        return redirect('/login')
    async with request.form(max_files=0, max_fields=5) as form:
        check_csrf(request, form)
        try:
            selected = parse_day(str(form.get('day', '')))
            entry_id = int(form.get('entry_id') or 0)
        except ValueError as error:
            raise HTTPException(400, 'Некорректная запись журнала.') from error
    with DB.connect() as db:
        get_book(db, book_id)
        if entry_id:
            db.execute('DELETE FROM reading_entries WHERE id = ? AND book_id = ? AND day = ?',
                       (entry_id, book_id, selected.isoformat()))
        else:
            db.execute('DELETE FROM reading_entries WHERE book_id = ? AND day = ? AND start_time IS NULL',
                       (book_id, selected.isoformat()))
    return redirect(f'/books/{book_id}?day={selected.isoformat()}&saved=removed')
