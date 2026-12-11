from datetime import date
from hashlib import sha256
from hmac import compare_digest
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException

from reading import ReadingError, timer_matches
from storage import BOOKS_PER_PAGE


PREFIX = '/api/v1'


def error_response(status, code, message, headers=None):
    return JSONResponse({'error': {'code': code, 'message': message}}, status, headers)


class APIAccess:
    def __init__(self, app, get_token):
        self.app = app
        self.get_token = get_token

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path = scope['path']
        root = scope.get('root_path', '')
        if root and path.startswith(root + '/'):
            path = path[len(root):]
        if path != PREFIX and not path.startswith(PREFIX + '/'):
            await self.app(scope, receive, send)
            return

        async def no_cache(message):
            if message['type'] == 'http.response.start':
                MutableHeaders(scope=message)['cache-control'] = 'no-store'
            await send(message)

        authorization = Headers(scope=scope).getlist('authorization')
        parts = authorization[0].split() if len(authorization) == 1 else []
        expected = self.get_token().strip()
        if (not expected or len(parts) != 2 or parts[0].lower() != 'bearer'
                or not compare_digest(parts[1].encode(), expected.encode())):
            response = error_response(401, 'unauthorized', 'Требуется токен API.', {'WWW-Authenticate': 'Bearer'})
            await response(scope, receive, no_cache)
        elif path == PREFIX:
            response = error_response(404, 'not_found', 'Маршрут не найден.')
            await response(scope, receive, no_cache)
        else:
            await self.app(scope, receive, no_cache)


def check_day(value: str) -> str:
    if not date(1900, 1, 1) <= date.fromisoformat(value) <= date(9998, 12, 31):
        raise ValueError('Дата вне допустимого диапазона.')
    return value


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Author = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1500)]
Day = Annotated[str, StringConstraints(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$'), AfterValidator(check_day)]
Time = Annotated[str, StringConstraints(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
Status = Literal['unread', 'reading', 'finished']
PageCount = Annotated[int, Field(ge=1, le=1_000_000)]
Position = Annotated[int, Field(ge=0, le=1_000_000)]
BookId = Annotated[int, Field(ge=1, le=2**63 - 1)]
BookPath = Annotated[int, Path(ge=1, le=2**63 - 1)]
TimerId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
KEY_PATTERN = r'^[!-~]{1,128}$'


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class CreateBook(Input):
    title: Title
    author: Author
    description: Description = ''
    page_count: PageCount | None = None
    start_date: Day | None = None
    reading_status: Status = 'unread'
    allow_duplicate: bool = False


class PatchBook(Input):
    title: Title | None = None
    author: Author | None = None
    description: Description | None = None
    page_count: PageCount | None = None
    start_date: Day | None = None
    reading_status: Status | None = None

    @model_validator(mode='after')
    def reject_null_metadata(self):
        if any(getattr(self, name) is None for name in self.model_fields_set - {'page_count', 'start_date'}):
            raise ValueError('Только page_count и start_date допускают null.')
        return self


class SessionPages(Input):
    page_before: Position | None = None
    page_after: Position | None = None
    pages: Position | None = None
    device_page_count: PageCount | None = None

    @model_validator(mode='after')
    def check_pages(self):
        if (self.page_after is None) == (self.pages is None):
            raise ValueError('Укажи страницу остановки или количество прочитанных страниц.')
        if self.pages is not None and self.page_before is not None:
            raise ValueError('Страница до сеанса требует страницу остановки.')
        return self


class ManualSession(SessionPages):
    day: Day
    start_time: Time
    end_time: Time


class TimerAction(Input):
    action: Literal['start', 'pause', 'resume', 'stop']
    book_id: BookId | None = None
    timer_id: TimerId | None = None
    page_before: Position | None = None
    device_page_count: PageCount | None = None

    @model_validator(mode='after')
    def check_start(self):
        if any(getattr(self, name) is None for name in self.model_fields_set & {'book_id', 'timer_id'}):
            raise ValueError('Указанный идентификатор не может быть null.')
        if self.action == 'start' and self.book_id is None:
            raise ValueError('Запуск требует book_id.')
        if self.action != 'start' and self.model_fields_set & {'page_before', 'device_page_count'}:
            raise ValueError('Позиция и размер издания задаются при запуске.')
        return self


class FinishTimer(SessionPages):
    timer_id: TimerId


class APIError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message


def book_not_found():
    return APIError(404, 'book_not_found', 'Книга не найдена.')


def request_fingerprint(payload, **path_fields):
    canonical = json.dumps(
        {**path_fields, **payload.model_dump(mode='json', exclude_unset=True)},
        sort_keys=True, separators=(',', ':'),
    )
    return sha256(canonical.encode()).hexdigest()


def receipt(db, scope, key, fingerprint):
    row = db.execute(
        'SELECT fingerprint, response FROM api_receipts WHERE scope = ? AND key = ?', (scope, key),
    ).fetchone()
    if row is None:
        return None
    if row['fingerprint'] != fingerprint:
        raise APIError(409, 'idempotency_conflict', 'Ключ уже использован с другими данными.')
    return {'result': 'replayed', **json.loads(row['response'])}


def remember(db, scope, key, fingerprint, body):
    db.execute('INSERT INTO api_receipts (scope, key, fingerprint, response) VALUES (?, ?, ?, ?)',
               (scope, key, fingerprint, json.dumps(body, ensure_ascii=False)))


def session_data(row):
    fields = ('id', 'book_id', 'day', 'pages', 'start_time', 'end_time', 'minutes', 'page_before', 'page_after')
    return {field: row[field] for field in fields}


def timer_data(reading, timer, now=None):
    if timer is None:
        return None
    phase = 'running'
    if timer['stopped_at']:
        phase = 'stopped'
    elif timer['paused_at']:
        phase = 'paused'
    return {
        'id': timer['timer_id'], 'book_id': timer['book_id'],
        'book': {'id': timer['book_id'], 'title': timer['title'], 'author': timer['author']},
        'phase': phase, 'elapsed_seconds': reading.timing(timer, now)['seconds'],
        **{field: timer[field] for field in (
            'started_at', 'paused_at', 'stopped_at', 'page_before', 'device_page_count', 'device_page_before',
        )},
    }


def make_api(storage, reading):
    api = FastAPI(redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None)

    @api.exception_handler(APIError)
    async def api_error(_request: Request, exc: APIError):
        return error_response(exc.status, exc.code, exc.message)

    @api.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError):
        return error_response(422, 'validation_error', 'Проверь поля запроса и формат JSON.')

    @api.exception_handler(ReadingError)
    async def invalid_reading(_request: Request, exc: ReadingError):
        return error_response(422, 'validation_error', str(exc))

    @api.exception_handler(HTTPException)
    async def routing_error(_request: Request, exc: HTTPException):
        errors = {404: ('not_found', 'Маршрут не найден.'),
                  405: ('method_not_allowed', 'Метод не поддерживается.')}
        code, message = errors.get(exc.status_code, ('bad_request', 'Запрос не обработан.'))
        return error_response(exc.status_code, code, message, exc.headers)

    @api.exception_handler(sqlite3.OperationalError)
    async def database_error(_request: Request, exc: sqlite3.OperationalError):
        if (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return error_response(503, 'database_busy', 'База занята. Повтори запрос.')
        raise exc

    @api.exception_handler(500)
    async def server_error(_request: Request, _exc: Exception):
        return error_response(500, 'internal_error', 'Внутренняя ошибка сервера.')

    def get_book(db, book_id):
        book = storage.book_metadata(db, book_id)
        if book is None:
            raise book_not_found()
        return dict(book)

    def saved_session(db, book_id, session_id):
        row = db.execute('SELECT * FROM reading_entries WHERE id = ?', (session_id,)).fetchone()
        return {'session': session_data(row), 'book': get_book(db, book_id)}

    def selected_day(day):
        return day if day is not None else reading.clock().astimezone(reading.zone).date().isoformat()

    @api.get('/books')
    def books(q: Annotated[str, Query(max_length=240)] = '', status: Status | None = None,
              page: Annotated[int, Query(ge=1)] = 1):
        with storage.connect() as db:
            db.execute('BEGIN')
            items, total, current, total_pages = storage.books_page(db, q.strip(), page, status or '', summary=False)
        return {'items': [dict(book) for book in items],
                'pagination': {'page': current, 'page_size': BOOKS_PER_PAGE, 'total': total, 'total_pages': total_pages}}

    @api.get('/books/{book_id}')
    def book(book_id: BookPath):
        with storage.connect() as db:
            return get_book(db, book_id)

    @api.post('/books', status_code=201)
    def create_book(payload: CreateBook, response: Response,
                    idempotency_key: Annotated[str | None, Header(pattern=KEY_PATTERN)] = None):
        with storage.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if idempotency_key is not None:
                fingerprint = request_fingerprint(payload)
                previous = receipt(db, 'books', idempotency_key, fingerprint)
                if previous is not None:
                    response.status_code = 200
                    return previous
            duplicate = None
            if not payload.allow_duplicate:
                duplicate = db.execute(
                    'SELECT id FROM books WHERE trim(title) = ? AND trim(author) = ? ORDER BY id LIMIT 1',
                    (payload.title, payload.author),
                ).fetchone()
            if duplicate is not None:
                result, book_id = 'duplicate', duplicate['id']
                response.status_code = 200
            else:
                values = payload.model_dump(exclude={'allow_duplicate'})
                book_id = db.execute(
                    '''INSERT INTO books (title, author, description, page_count, start_date, reading_status)
                       VALUES (:title, :author, :description, :page_count, :start_date, :reading_status)''', values,
                ).lastrowid
                result = 'created'
            body = {'book': get_book(db, book_id)}
            if idempotency_key is not None:
                remember(db, 'books', idempotency_key, fingerprint, body)
            return {'result': result, **body}

    @api.patch('/books/{book_id}')
    def update_book(book_id: BookPath, payload: PatchBook):
        changes = payload.model_dump(exclude_unset=True)
        with storage.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if changes:
                assignments = ', '.join(f'{name} = :{name}' for name in changes)
                db.execute(f'UPDATE books SET {assignments} WHERE id = :id', {**changes, 'id': book_id})
            return get_book(db, book_id)

    @api.get('/books/{book_id}/sessions')
    def sessions(book_id: BookPath, day: Day | None = None):
        day = selected_day(day)
        with storage.connect() as db:
            db.execute('BEGIN')
            book = get_book(db, book_id)
            rows = storage.sessions_for_day(db, day, book_id)
        return {'day': day, 'book': book, 'sessions': [session_data(row) for row in rows]}

    @api.post('/books/{book_id}/sessions', status_code=201)
    def record_session(book_id: BookPath, payload: ManualSession, response: Response,
                       idempotency_key: Annotated[str, Header(pattern=KEY_PATTERN)]):
        fingerprint = request_fingerprint(payload, book_id=book_id)
        with storage.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = receipt(db, 'sessions', idempotency_key, fingerprint)
            if previous is not None:
                response.status_code = 200
                return previous
            fields = payload.model_dump(exclude={'day'})
            session_id = reading.save_session(db, get_book(db, book_id), day=date.fromisoformat(payload.day), **fields)
            body = saved_session(db, book_id, session_id)
            remember(db, 'sessions', idempotency_key, fingerprint, body)
            return {'result': 'created', **body}

    @api.get('/journal')
    def journal(day: Day | None = None):
        day = selected_day(day)
        with storage.connect() as db:
            db.execute('BEGIN')
            entries = storage.daily_for_day(db, day)
            sessions = storage.sessions_for_day(db, day)
        fields = ('book_id', 'title', 'author', 'pages', 'minutes', 'sessions', 'manual_pages')
        return {'day': day, 'books': [{field: row[field] for field in fields} for row in entries],
                'totals': {field: sum(row[field] for row in entries) for field in ('pages', 'minutes', 'sessions')},
                'sessions': [session_data(row) for row in sessions]}

    @api.get('/timer')
    def current_timer():
        with storage.connect() as db:
            return timer_data(reading, storage.timer(db))

    @api.post('/timer/actions')
    def timer_action(payload: TimerAction, response: Response):
        with storage.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            timer = storage.timer(db)
            now = reading.clock()
            result, saved = reading.change_timer(db, timer, now, **payload.model_dump())
            if result == 'book_not_found':
                raise book_not_found()
            response.status_code = {'conflict': 409, 'no_timer': 404}.get(result, 200)
            return {'result': result, 'timer': timer_data(reading, saved, now)}

    @api.post('/timer/finish', status_code=201)
    def finish_timer(payload: FinishTimer, response: Response):
        fingerprint = request_fingerprint(payload)
        with storage.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = receipt(db, 'finish', payload.timer_id, fingerprint)
            if previous is not None:
                response.status_code = 200
                return previous
            timer = storage.timer(db)
            if not timer or not timer['stopped_at'] or not timer_matches(timer, timer_id=payload.timer_id):
                raise APIError(409, 'timer_conflict', 'Таймер отсутствует, уже закрыт или ещё не остановлен.')
            book_id = timer['book_id']
            fields = payload.model_dump(exclude={'timer_id'})
            if 'device_page_count' not in payload.model_fields_set:
                fields['device_page_count'] = timer['device_page_count']
            session_id = reading.save_session(db, get_book(db, book_id), timer=timer, **fields)
            body = saved_session(db, book_id, session_id)
            body.update(timer_id=timer['timer_id'], elapsed_seconds=reading.timing(timer)['seconds'])
            remember(db, 'finish', payload.timer_id, fingerprint, body)
            return {'result': 'created', **body}

    return api
