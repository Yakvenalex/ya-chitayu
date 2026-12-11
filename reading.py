from datetime import datetime, time
from math import ceil
from uuid import uuid4


class ReadingError(ValueError):
    pass


def check_device_total(total: int | None, book_total: int | None) -> None:
    if total is not None and not book_total:
        raise ReadingError('Для пересчёта укажи «Всего страниц» в карточке книги.')


def scale_page(page: int, source_total: int, target_total: int) -> int:
    return (page * target_total + source_total // 2) // source_total


def device_page(value: int, total: int) -> int:
    if value > total:
        raise ReadingError(f'На устройстве всего {total} стр. Проверь введённое число страниц.')
    return value


def session_range(before, after, previous, source_total, book_total, saved_device_page=None):
    if source_total:
        after = device_page(after, source_total)
        previous = min(previous, book_total)
        displayed_before = saved_device_page if saved_device_page is not None else scale_page(previous, book_total, source_total)
        first = device_page(before, source_total) if before is not None else displayed_before
    else:
        first = before if before is not None else previous
    if after < first:
        raise ReadingError(f'До сеанса была страница {first}. Укажи страницу остановки или поправь страницу до сеанса.')
    if not source_total:
        return first, after
    canonical_before = scale_page(first, source_total, book_total) if before is not None else previous
    canonical_after = scale_page(after, source_total, book_total) if after > first else canonical_before
    return canonical_before, max(canonical_before, canonical_after)


def hours(start: str, end: str) -> int:
    try:
        begin = time.fromisoformat(start)
        finish = time.fromisoformat(end)
        if any((begin.second, finish.second, begin.microsecond, finish.microsecond, begin.tzinfo, finish.tzinfo)):
            raise ValueError
        minutes = ((finish.hour - begin.hour) * 60 + finish.minute - begin.minute) % (24 * 60)
        if not minutes:
            raise ValueError
        return minutes
    except ValueError as error:
        raise ReadingError('Укажи разные значения времени начала и окончания.') from error


def timer_matches(timer, book_id=None, timer_id=None, started_at=None):
    return ((book_id is None or timer['book_id'] == book_id)
            and (timer_id is None or timer['timer_id'] == timer_id)
            and (started_at is None or timer['started_at'] == started_at))


class Reading:
    def __init__(self, storage, zone, clock):
        self.storage = storage
        self.zone = zone
        self.clock = clock

    def timing(self, timer, now=None):
        started = datetime.fromisoformat(timer['started_at'])
        ended = datetime.fromisoformat(timer['stopped_at']) if timer['stopped_at'] else (now or self.clock())
        cutoff = datetime.fromisoformat(timer['paused_at']) if timer['paused_at'] else ended
        elapsed = max(0, (cutoff - started).total_seconds() - timer['paused_seconds'])
        local_start, local_end = started.astimezone(self.zone), ended.astimezone(self.zone)
        return {'day': local_start.date(), 'start_time': local_start.strftime('%H:%M'),
                'end_time': local_end.strftime('%H:%M'), 'seconds': int(elapsed),
                'minutes': max(1, ceil(elapsed / 60))}

    def change_timer(self, db, timer, now, *, action, book_id=None, timer_id=None, started_at=None,
                     page_before=None, device_page_count=None):
        # The caller holds a write transaction across lookup, action and response.
        if timer and not timer_matches(timer, book_id, timer_id, started_at):
            return 'conflict', timer
        if timer is None:
            if timer_id is not None:
                return 'conflict', None
            if action != 'start':
                return 'no_timer', None
            book = self.storage.book_metadata(db, book_id)
            if book is None:
                return 'book_not_found', None
            self.start_timer(db, book, now, page_before, device_page_count)
        elif action == 'discard':
            db.execute('DELETE FROM reading_timer WHERE id = 1')
        elif timer['stopped_at']:
            return 'unchanged', timer
        elif action == 'stop':
            db.execute('UPDATE reading_timer SET stopped_at = ? WHERE id = 1', (now.isoformat(),))
        elif action == 'pause' and not timer['paused_at']:
            db.execute('UPDATE reading_timer SET paused_at = ? WHERE id = 1', (now.isoformat(),))
        elif action == 'resume' and timer['paused_at']:
            paused = max(0, (now - datetime.fromisoformat(timer['paused_at'])).total_seconds())
            db.execute('UPDATE reading_timer SET paused_at = NULL, paused_seconds = paused_seconds + ? WHERE id = 1',
                       (paused,))
        else:
            return 'unchanged', timer
        return 'updated', self.storage.timer(db)

    def start_timer(self, db, book, now, page, device_total):
        book_total = book['page_count']
        check_device_total(device_total, book_total)
        source_page = None
        if page is None:
            local = now.astimezone(self.zone)
            page = self.storage.page_before_session(db, book['id'], local.date().isoformat(), local.strftime('%H:%M'))
            if device_total:
                page = min(page, book_total)
                source_page = scale_page(page, book_total, device_total)
        elif device_total:
            source_page = device_page(page, device_total)
            page = scale_page(source_page, device_total, book_total)
        db.execute('''INSERT INTO reading_timer
                      (id, book_id, started_at, page_before, device_page_count, device_page_before, timer_id)
                      VALUES (1, ?, ?, ?, ?, ?, ?)''',
                   (book['id'], now.isoformat(), page, device_total, source_page, uuid4().hex))

    def save_session(self, db, book, *, day=None, start_time=None, end_time=None, minutes=None,
                     pages=None, page_before=None, page_after=None, device_page_count=None,
                     entry_id=None, timer=None):
        # Both the entry and timer consumption are committed by the caller.
        if timer is not None:
            timing = self.timing(timer)
            day, start_time, end_time, minutes = (
                timing['day'], timing['start_time'], timing['end_time'], timing['minutes'],
            )
        elif minutes is None:
            minutes = hours(start_time, end_time)
        day = day.isoformat()
        book_id, book_total = book['id'], book['page_count']
        check_device_total(device_page_count, book_total)
        if page_after is not None:
            previous, device_before = 0, None
            if timer is not None:
                previous = timer['page_before']
                if device_page_count == timer['device_page_count']:
                    device_before = timer['device_page_before']
            elif page_before is None:
                previous = self.storage.page_before_session(db, book_id, day, start_time, entry_id)
            page_before, page_after = session_range(
                page_before, page_after, previous, device_page_count, book_total, device_before,
            )
            pages = page_after - page_before
        else:
            page_before = None
            if device_page_count:
                pages = scale_page(device_page(pages, device_page_count), device_page_count, book_total)
        fields = (day, pages, start_time, end_time, minutes, page_before, page_after, book_id)
        if entry_id is None:
            entry_id = db.execute(
                '''INSERT INTO reading_entries (day, pages, start_time, end_time, minutes, page_before, page_after, book_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', fields,
            ).lastrowid
        else:
            result = db.execute(
                '''UPDATE reading_entries SET day = ?, pages = ?, start_time = ?, end_time = ?, minutes = ?,
                   page_before = ?, page_after = ? WHERE book_id = ? AND id = ? AND start_time IS NOT NULL''',
                (*fields, entry_id),
            )
            if not result.rowcount:
                return None
        if timer is not None:
            db.execute('DELETE FROM reading_timer WHERE id = 1')
        return entry_id
