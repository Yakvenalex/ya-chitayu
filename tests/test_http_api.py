import asyncio
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
import importlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit


PREFIX = '/api/v1'
TOKEN = 'integration-test-token'
WEB_USER = 'test-reader'
WEB_PASSWORD = 'test-web-password'
LEGACY_TIMER_INSERT = '''INSERT INTO reading_timer(id, book_id, started_at, page_before, device_page_count, device_page_before)
                         VALUES (1, ?, ?, ?, ?, ?)'''  # app.py at 542a10a


def setUpModule():
    global tracker
    with TemporaryDirectory() as directory, patch('dotenv.load_dotenv'), patch.dict(os.environ, {
        'PYTHON_DOTENV_DISABLED': '1',
        'TRACKER_USERNAME': WEB_USER,
        'TRACKER_PASSWORD': WEB_PASSWORD,
        'TRACKER_SESSION_SECRET': 'test-only-signing-key-long-enough',
        'TRACKER_API_TOKEN': TOKEN,
        'TRACKER_DB_PATH': str(Path(directory) / 'import.sqlite3'),
        'TRACKER_SECURE_COOKIE': 'false',
        'TRACKER_TIMEZONE': 'Europe/Moscow',
    }):
        tracker = importlib.import_module('app')


class Response:
    def __init__(self, messages):
        self.status = messages[0]['status']
        self.headers = dict(messages[0]['headers'])
        self.body = b''.join(item.get('body', b'') for item in messages[1:])

    def json(self):
        return json.loads(self.body)

    def hidden(self, name):
        return re.search(rb'name="' + name.encode() + rb'" value="([^"]+)"', self.body)[1].decode()


class Client:
    def __init__(self):
        self.cookies = SimpleCookie()

    async def request(self, method, target, *, headers=None, data=None, form=None):
        url = urlsplit(target)
        headers = dict(headers or {})
        body = b''
        if data is not None:
            body = json.dumps(data).encode()
            headers['content-type'] = 'application/json'
        if form is not None:
            body = urlencode(form).encode()
            headers['content-type'] = 'application/x-www-form-urlencoded'
        if self.cookies:
            headers['cookie'] = '; '.join(f'{name}={cookie.value}' for name, cookie in self.cookies.items())
        scope = {
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
            'http_version': '1.1', 'method': method, 'scheme': 'http',
            'path': url.path, 'query_string': url.query.encode(), 'root_path': '',
            'server': ('testserver', 80), 'client': ('127.0.0.1', 12345),
            'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        }
        messages = []
        response_sent = asyncio.Event()
        request_sent = False

        async def receive():
            nonlocal request_sent
            if request_sent:
                await response_sent.wait()
                return {'type': 'http.disconnect'}
            request_sent = True
            return {'type': 'http.request', 'body': body}

        async def send(message):
            messages.append(message)
            if message['type'] == 'http.response.body' and not message.get('more_body'):
                response_sent.set()

        async with asyncio.timeout(10):
            app_task = asyncio.create_task(tracker.app(scope, receive, send))
            try:
                while not app_task.done():
                    # Restricted sandboxes may block worker threads from waking asyncio's socketpair.
                    await asyncio.wait((app_task,), timeout=0.01)
                await app_task
            finally:
                if not app_task.done():
                    app_task.cancel()
        response = Response(messages)
        if cookie := response.headers.get(b'set-cookie'):
            self.cookies.load(cookie.decode())
        return response


class HttpAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(tracker.DB, 'path', Path(directory) / 'test.sqlite3'))
        self.enterContext(patch.object(tracker, 'API_TOKEN', TOKEN))
        await self.enterAsyncContext(tracker.app.router.lifespan_context(tracker.app))
        self.client = Client()
        self.now = datetime(2026, 2, 4, 9, 0, tzinfo=UTC)

    async def api(self, method, path, *, data=None, key=None, status=200):
        headers = {'authorization': f'Bearer {TOKEN}'}
        if key is not None:
            headers['idempotency-key'] = key
        response = await self.client.request(method, PREFIX + path, headers=headers, data=data)
        self.assertEqual(response.status, status, response.body)
        self.assertEqual(response.headers[b'content-type'], b'application/json')
        self.assertEqual(response.headers[b'cache-control'], b'no-store')
        return response.json()

    async def create_book(self, title='Ёлка'):
        return (await self.api('POST', '/books', status=201, data={
            'title': title, 'author': 'Автор', 'description': 'Описание', 'page_count': 200,
            'start_date': '2026-02-04', 'reading_status': 'reading',
        }))['book']

    async def web_login(self):
        page = await self.client.request('GET', '/login')
        self.assertEqual(page.status, 200)
        response = await self.client.request('POST', '/login', form={
            'username': WEB_USER, 'password': WEB_PASSWORD, 'csrf': page.hidden('csrf'),
        })
        self.assertEqual((response.status, response.headers[b'location']), (303, b'/'))

    async def test_auth_and_web_login(self):
        for token, authorization in (
            ('', f'Bearer {TOKEN}'), ('  ', f'Bearer {TOKEN}'),
            (TOKEN, ''), (TOKEN, 'Bearer invalid'), (TOKEN, f'Basic {TOKEN}'),
        ):
            with patch.object(tracker, 'API_TOKEN', token):
                for path in ('/books', '/unknown', ''):
                    response = await self.client.request('GET', PREFIX + path, headers={
                        'authorization': authorization,
                    })
                    self.assertEqual(response.status, 401, response.body)
                    self.assertEqual(response.headers[b'www-authenticate'], b'Bearer')
                    self.assertEqual(response.json()['error']['code'], 'unauthorized')
                    self.assertNotIn(b'location', response.headers)
        self.assertEqual(await self.api('GET', '/timer'), None)
        self.assertEqual((await self.api('GET', '/unknown', status=404))['error']['code'], 'not_found')
        self.assertEqual((await self.api('DELETE', '/books', status=405))['error']['code'], 'method_not_allowed')
        html = await self.client.request('GET', '/', headers={'authorization': f'Bearer {TOKEN}'})
        self.assertEqual((html.status, html.headers[b'location']), (303, b'/login'))
        page = await self.client.request('GET', '/login')
        self.assertEqual((await self.client.request('POST', '/login', form={
            'username': WEB_USER, 'password': WEB_PASSWORD,
        })).status, 403)
        self.assertEqual((await self.client.request('POST', '/login', form={
            'username': WEB_USER, 'password': 'wrong', 'csrf': page.hidden('csrf'),
        })).status, 401)
        await self.web_login()
        self.assertEqual((await self.client.request('GET', '/')).status, 200)
        self.assertEqual((await self.client.request('GET', PREFIX + '/books')).status, 401)

    async def test_search_card_add_patch_and_book_idempotency(self):
        book = await self.create_book()
        book_id = book['id']
        with tracker.DB.connect() as db:
            db.execute('UPDATE books SET cover = ? WHERE id = ?', (b'cover bytes', book_id))
            db.execute("""INSERT INTO reading_entries
                       (book_id, day, start_time, end_time, minutes, pages, page_before, page_after)
                       VALUES (?, '2026-02-01', '10:00', '10:15', 15, 20, 30, 50)""", (book_id,))
            db.execute("INSERT INTO reading_entries (book_id, day, pages) VALUES (?, '2026-02-02', 5)", (book_id,))
        card = await self.api('GET', f'/books/{book_id}')
        self.assertEqual(card, {**book, 'last_page': 50})
        self.assertEqual(set(card), {
            'id', 'title', 'author', 'description', 'page_count', 'start_date', 'reading_status', 'last_page',
        })
        query = urlencode({'q': 'ЕЛКА автор', 'status': 'reading', 'page': 2})
        self.assertEqual(await self.api('GET', '/books?' + query), {
            'items': [card], 'pagination': {'page': 1, 'page_size': 12, 'total': 1, 'total_pages': 1},
        })
        self.assertEqual((await self.api('GET', '/books?status=finished'))['items'], [])
        self.assertEqual((await self.api('GET', '/books/999', status=404))['error']['code'], 'book_not_found')
        duplicate = await self.api('POST', '/books', data={
            'title': ' Ёлка ', 'author': 'Автор', 'description': 'Игнорируется при дубле',
        })
        self.assertEqual(duplicate, {'result': 'duplicate', 'book': card})
        payload = {'title': 'Ёлка', 'author': 'Автор', 'allow_duplicate': True}
        second = await self.api('POST', '/books', data=payload, key='book-key', status=201)
        self.assertNotEqual(second['book']['id'], book_id)
        self.assertEqual(await self.api('POST', '/books', data=payload, key='book-key'),
                         {**second, 'result': 'replayed'})
        await self.api('POST', '/books', data={**payload, 'title': 'Другая'}, key='book-key', status=409)
        updated = await self.api('PATCH', f'/books/{book_id}', data={
            'reading_status': 'finished', 'page_count': None, 'start_date': None,
        })
        self.assertEqual(updated, {**card, 'reading_status': 'finished', 'page_count': None, 'start_date': None})
        await self.api('PATCH', f'/books/{book_id}', data={'description': None}, status=422)
        await self.api('PATCH', f'/books/{book_id}', data={'cover': 'ignored'}, status=422)
        with tracker.DB.connect() as db:
            self.assertEqual(db.execute('SELECT cover FROM books WHERE id = ?', (book_id,)).fetchone()[0], b'cover bytes')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reading_entries').fetchone()[0], 2)
            for index in range(12):
                db.execute('INSERT INTO books (title, author) VALUES (?, ?)', (f'Книга {index}', 'Автор'))
        page = await self.api('GET', '/books?page=2')
        self.assertEqual(page['pagination'], {'page': 2, 'page_size': 12, 'total': 14, 'total_pages': 2})
        self.assertEqual(len(page['items']), 2)

    async def test_manual_sessions_position_night_device_and_journal(self):
        book_id = (await self.create_book())['id']
        path = f'/books/{book_id}/sessions'
        first = {'day': '2026-02-03', 'start_time': '19:00', 'end_time': '19:20', 'page_before': 12, 'page_after': 40}
        await self.api('POST', path, data=first, key='first', status=201)
        night = {'day': '2026-02-04', 'start_time': '23:50', 'end_time': '00:15',
                 'device_page_count': 400, 'page_after': 100}
        later = {'day': '2026-02-05', 'start_time': '10:00', 'end_time': '10:10', 'page_before': 100, 'page_after': 110}
        await self.api('POST', path, data=later, key='later', status=201)
        await self.api('POST', path, data=night, status=422)
        saved, repeated = await asyncio.gather(*[
            self.client.request('POST', PREFIX + path, data=night, headers={
                'authorization': f'Bearer {TOKEN}', 'idempotency-key': 'night',
            }) for _ in range(2)
        ])
        saved, repeated = sorted([saved, repeated], key=lambda result: -result.status)
        self.assertEqual((saved.status, repeated.status), (201, 200))
        saved, repeated = saved.json(), repeated.json()
        self.assertEqual(saved['result'], 'created')
        self.assertEqual(repeated, {**saved, 'result': 'replayed'})
        session = saved['session']
        self.assertEqual(session, {
            'id': session['id'], 'book_id': book_id, 'day': '2026-02-04',
            'start_time': '23:50', 'end_time': '00:15', 'minutes': 25,
            'page_before': 40, 'page_after': 50, 'pages': 10,
        })
        self.assertEqual(saved['book']['last_page'], 110)
        error = await self.api('POST', path, data={**night, 'page_after': 102}, key='night', status=409)
        self.assertEqual(error['error']['code'], 'idempotency_conflict')
        amount = await self.api('POST', path, data={
            'day': '2026-02-04', 'start_time': '18:00', 'end_time': '18:10', 'pages': 12, 'device_page_count': 400,
        }, key='amount', status=201)
        self.assertEqual((amount['session']['pages'], amount['session']['page_after']), (6, None))
        daily = await self.api('GET', path + '?day=2026-02-04')
        self.assertEqual(daily, {
            'day': '2026-02-04', 'book': saved['book'], 'sessions': [amount['session'], session],
        })
        journal = await self.api('GET', '/journal?day=2026-02-04')
        self.assertEqual(journal, {
            'day': '2026-02-04', 'totals': {'pages': 16, 'minutes': 35, 'sessions': 2},
            'books': [{'book_id': book_id, 'title': 'Ёлка', 'author': 'Автор',
                       'pages': 16, 'minutes': 35, 'sessions': 2, 'manual_pages': None}],
            'sessions': daily['sessions'],
        })
        self.assertEqual((await self.api('GET', '/journal?day=2026-02-06'))['totals'],
                         {'pages': 0, 'minutes': 0, 'sessions': 0})
        await self.api('GET', '/journal?day=2026-02-30', status=422)

    async def test_shared_timer_pause_stale_stop_finish_and_manual_write(self):
        first = (await self.create_book())['id']
        other = (await self.create_book('Другая'))['id']
        path = '/timer/actions'
        await self.web_login()
        html = await self.client.request('GET', f'/books/{first}')
        csrf = html.hidden('csrf')
        with patch.object(tracker.reading, 'clock', lambda: self.now):
            wrong_csrf = await self.client.request('POST', f'/books/{first}/timer', form={'action': 'start'})
            self.assertEqual(wrong_csrf.status, 403)
            self.assertEqual(await self.api('POST', path, data={'action': 'stop'}, status=404),
                             {'result': 'no_timer', 'timer': None})
            await self.api('POST', path, data={'action': 'start'}, status=422)
            web_start = await self.client.request('POST', f'/books/{first}/timer', form={
                'action': 'start', 'csrf': csrf, 'page_before': '60', 'device_page_count': '400',
            })
            self.assertEqual(web_start.status, 303)
            running = await self.api('GET', '/timer')
            timer_id = running['id']
            self.assertEqual((running['book_id'], running['book']['id'], running['phase'], running['elapsed_seconds']),
                             (first, first, 'running', 0))
            for identifier in ('timer_id', 'book_id'):
                await self.api('POST', path, data={'action': 'stop', identifier: None}, status=422)
            self.assertEqual(await self.api('GET', '/timer'), running)
            for body in ({'action': 'stop', 'book_id': other}, {'action': 'pause', 'timer_id': 'stale'},
                         {'action': 'start', 'book_id': other}):
                self.assertEqual(await self.api('POST', path, data=body, status=409),
                                 {'result': 'conflict', 'timer': running})
            await self.api('POST', '/timer/finish', data={'timer_id': timer_id, 'page_after': 70}, status=409)
            self.now += timedelta(seconds=30)
            paused = (await self.api('POST', path, data={'action': 'pause'}))['timer']
            self.assertEqual((paused['phase'], paused['elapsed_seconds']), ('paused', 30))
            self.now += timedelta(minutes=10)
            self.assertEqual(await self.api('POST', path, data={'action': 'pause', 'timer_id': timer_id}),
                             {'result': 'unchanged', 'timer': paused})
            await self.api('POST', f'/books/{first}/sessions', data={
                'day': '2026-02-03', 'start_time': '11:30', 'end_time': '11:50', 'pages': 5,
            }, key='while-paused', status=201)
            self.assertEqual(await self.api('GET', '/timer'), paused)
            resumed = await self.api('POST', path, data={'action': 'resume'})
            self.assertEqual((resumed['result'], resumed['timer']['elapsed_seconds']), ('updated', 30))
            self.now += timedelta(seconds=35)
            stopped = (await self.api('POST', path, data={'action': 'stop'}))['timer']
            self.assertEqual((stopped['phase'], stopped['id'], stopped['elapsed_seconds']), ('stopped', timer_id, 65))
            self.assertEqual(await self.api('POST', path, data={'action': 'stop'}),
                             {'result': 'unchanged', 'timer': stopped})
            self.assertEqual((await self.api('GET', f'/books/{first}/sessions?day=2026-02-04'))['sessions'], [])
            payload = {'timer_id': timer_id, 'page_after': 70}
            attempts = await asyncio.gather(*[
                self.client.request('POST', PREFIX + '/timer/finish', data=payload, headers={
                    'authorization': f'Bearer {TOKEN}',
                }) for _ in range(2)
            ])
            saved, replay = sorted(attempts, key=lambda result: -result.status)
            self.assertEqual((saved.status, replay.status), (201, 200))
            saved = saved.json()
            self.assertEqual(saved['result'], 'created')
            self.assertEqual((saved['timer_id'], saved['elapsed_seconds']), (timer_id, 65))
            self.assertEqual(replay.json(), {**saved, 'result': 'replayed'})
            self.assertEqual((saved['session']['minutes'], saved['session']['page_before'],
                              saved['session']['page_after'], saved['book']['last_page']), (2, 30, 35, 35))
            self.assertEqual((await self.api('GET', f'/books/{first}/sessions?day=2026-02-04'))['sessions'],
                             [saved['session']])
            self.assertIsNone(await self.api('GET', '/timer'))
            restarted = (await self.api('POST', path, data={'action': 'start', 'book_id': first}))['timer']
            self.assertNotEqual(restarted['id'], timer_id)
            await self.api('POST', '/timer/finish', data={**payload, 'page_after': 80}, status=409)
            self.assertEqual(await self.api('POST', path, data={'action': 'stop', 'timer_id': timer_id}, status=409),
                             {'result': 'conflict', 'timer': restarted})
            html = await self.client.request('GET', f'/books/{first}')
            self.assertIn(b'data-reading-clock="0"', html.body)
            self.now += timedelta(seconds=61)
            web_pause = await self.client.request('POST', f'/books/{first}/timer', form={
                'action': 'pause', 'csrf': csrf, 'timer_started_at': html.hidden('timer_started_at'),
            })
            self.assertEqual(web_pause.status, 303)
            self.now += timedelta(minutes=5)
            web_stop = await self.client.request('POST', f'/books/{first}/timer', form={
                'action': 'stop', 'csrf': csrf, 'timer_started_at': html.hidden('timer_started_at'),
            })
            self.assertEqual(web_stop.status, 303)
            self.assertEqual((await self.api('GET', '/timer'))['elapsed_seconds'], 61)
            web_finish = await self.client.request('POST', f'/books/{first}/reading', form={
                'mode': 'session', 'csrf': csrf, 'timer_started_at': html.hidden('timer_started_at'), 'pages': '2',
            })
            self.assertEqual(web_finish.status, 303)
            self.assertIsNone(await self.api('GET', '/timer'))
            await self.api('POST', '/timer/finish', data={'timer_id': restarted['id'], 'pages': 2}, status=409)
            sessions = (await self.api('GET', f'/books/{first}/sessions?day=2026-02-04'))['sessions']
            self.assertEqual([(item['pages'], item['minutes']) for item in sessions], [(5, 2), (2, 2)])

    async def test_html_session_edit_and_daily_total_are_visible_through_api(self):
        book_id = (await self.create_book())['id']
        await self.web_login()
        html = await self.client.request('GET', f'/books/{book_id}')
        csrf = html.hidden('csrf')
        web_path = f'/books/{book_id}/reading'
        day = '2026-02-04'
        form = {'mode': 'session', 'csrf': csrf, 'day': day, 'start_time': '20:00', 'end_time': '20:15'}
        created = await self.client.request('POST', web_path, form={**form, 'page_after': '9'})
        self.assertEqual(created.status, 303)
        path = f'/books/{book_id}/sessions?day={day}'
        session, = (await self.api('GET', path))['sessions']
        self.assertEqual((session['page_before'], session['page_after']), (0, 9))
        edited = await self.client.request('POST', web_path, form={
            **form, 'entry_id': str(session['id']), 'page_before': '3', 'page_after': '12',
        })
        self.assertEqual(edited.status, 303)
        total = await self.client.request('POST', web_path, form={'mode': 'total', 'csrf': csrf, 'day': day, 'pages': '16'})
        self.assertEqual(total.status, 303)
        journal = await self.api('GET', f'/journal?day={day}')
        self.assertEqual(journal['totals'], {'pages': 16, 'minutes': 15, 'sessions': 1})
        self.assertEqual(journal['books'][0]['manual_pages'], 16)
        self.assertEqual(journal['sessions'], [{**session, 'page_before': 3, 'page_after': 12}])
        self.assertEqual((await self.api('GET', path))['book']['last_page'], 12)

    async def test_migration_preserves_legacy_timer_and_is_repeatable(self):
        book_id = (await self.create_book())['id']
        with tracker.DB.connect() as db:
            db.execute('DROP TABLE reading_timer')
            db.execute("""CREATE TABLE reading_timer (
                id INTEGER PRIMARY KEY CHECK (id = 1), book_id INTEGER NOT NULL REFERENCES books(id),
                started_at TEXT NOT NULL, stopped_at TEXT, page_before INTEGER NOT NULL)""")
            db.execute("INSERT INTO reading_timer VALUES (1, ?, '2026-02-04T09:00:00+00:00', NULL, 23)", (book_id,))
        tracker.DB.initialize()
        tracker.DB.initialize()
        with patch.object(tracker.reading, 'clock', lambda: self.now):
            timer = await self.api('GET', '/timer')
            self.assertEqual((timer['book_id'], timer['phase'], timer['page_before']), (book_id, 'running', 23))
            tracker.DB.initialize()
            self.assertEqual(await self.api('GET', '/timer'), timer)

    async def test_rollback_insert_on_fresh_database_can_finish_after_redeploy(self):
        book_id = (await self.create_book())['id']
        with tracker.DB.connect() as db:
            db.execute(LEGACY_TIMER_INSERT, (book_id, self.now.isoformat(), 30, 400, 60))

        tracker.DB.initialize()
        with patch.object(tracker.reading, 'clock', lambda: self.now):
            running = await self.api('GET', '/timer')
            timer_id = running['id']
            self.assertIsInstance(timer_id, str)
            self.assertRegex(timer_id, r'\A[0-9a-f]{32}\Z')
            self.assertEqual(
                (running['phase'], running['book_id'], running['started_at'], running['page_before'],
                 running['device_page_count'], running['device_page_before']),
                ('running', book_id, self.now.isoformat(), 30, 400, 60),
            )
            tracker.DB.initialize()
            self.assertEqual(await self.api('GET', '/timer'), running)
            self.now += timedelta(seconds=65)
            stopped = await self.api('POST', '/timer/actions', data={'action': 'stop', 'timer_id': timer_id})
            self.assertEqual((stopped['timer']['id'], stopped['timer']['phase']), (timer_id, 'stopped'))
            payload = {'timer_id': timer_id, 'page_after': 70}
            saved = await self.api('POST', '/timer/finish', data=payload, status=201)
            self.assertEqual((saved['timer_id'], saved['elapsed_seconds']), (timer_id, 65))
            session = saved['session']
            self.assertEqual((session['page_before'], session['page_after'], session['pages']), (30, 35, 5))
            tracker.DB.initialize()
            self.assertEqual(await self.api('POST', '/timer/finish', data=payload), {**saved, 'result': 'replayed'})
            self.assertEqual((await self.api('GET', f'/books/{book_id}/sessions?day=2026-02-04'))['sessions'],
                             [session])
            self.assertIsNone(await self.api('GET', '/timer'))

    async def test_rollback_insert_after_upgrade_gets_a_stable_id_on_redeploy(self):
        self.enterContext(patch.object(tracker.DB, 'path', tracker.DB.path.with_name('legacy.sqlite3')))
        schema = Path(__file__).with_name('fixtures') / 'schema_542a10a.sql'
        with tracker.DB.connect() as db:
            db.executescript(schema.read_text(encoding='utf-8'))
            book_id = db.execute(
                'INSERT INTO books (title, author, page_count) VALUES (?, ?, ?)', ('Книга', 'Автор', 200),
            ).lastrowid
            db.execute(LEGACY_TIMER_INSERT, (book_id, self.now.isoformat(), 20, 400, 40))

        tracker.DB.initialize()
        with patch.object(tracker.reading, 'clock', lambda: self.now):
            upgraded = await self.api('GET', '/timer')
            self.assertIsInstance(upgraded['id'], str)
            self.assertRegex(upgraded['id'], r'\A[0-9a-f]{32}\Z')
            tracker.DB.initialize()
            self.assertEqual(await self.api('GET', '/timer'), upgraded)

            started = self.now + timedelta(minutes=1)
            paused = started + timedelta(seconds=45)
            self.now = paused + timedelta(minutes=5)
            with tracker.DB.connect() as db:
                db.execute('DELETE FROM reading_timer WHERE id = 1')
                db.execute(LEGACY_TIMER_INSERT, (book_id, started.isoformat(), 30, 400, 60))
                db.execute('UPDATE reading_timer SET paused_at = ?, paused_seconds = ? WHERE id = 1',
                           (paused.isoformat(), 10))

            tracker.DB.initialize()
            redeployed = await self.api('GET', '/timer')
            self.assertIsInstance(redeployed['id'], str)
            self.assertRegex(redeployed['id'], r'\A[0-9a-f]{32}\Z')
            self.assertNotEqual(redeployed['id'], upgraded['id'])
            self.assertEqual(redeployed, {
                **upgraded, 'id': redeployed['id'], 'phase': 'paused', 'elapsed_seconds': 35,
                'started_at': started.isoformat(), 'paused_at': paused.isoformat(), 'page_before': 30,
                'device_page_before': 60,
            })
            tracker.DB.initialize()
            self.assertEqual(await self.api('GET', '/timer'), redeployed)
