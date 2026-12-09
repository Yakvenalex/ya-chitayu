document.addEventListener('submit', (event) => {
    const form = event.target;
    if (form.hasAttribute('data-confirm') && !window.confirm(form.dataset.confirm)) event.preventDefault();
});

function scalePage(page, sourceTotal, targetTotal) {
    return Math.floor((page * targetTotal + Math.floor(sourceTotal / 2)) / sourceTotal);
}

let clockInterval;

function initReadingControls() {
    window.clearInterval(clockInterval);
    document.querySelectorAll('[data-session-pages]').forEach((fields) => {
        const form = fields.closest('form');
        const day = form.elements.namedItem('day');
        const start = form.elements.namedItem('start_time');
        const before = form.elements.namedItem('page_before');
        const after = form.elements.namedItem('page_after');
        const device = form.elements.namedItem('device_page_count');
        const preview = fields.querySelector('[data-session-preview]');
        const hint = preview.textContent;
        const bookTotal = Number(fields.dataset.bookTotal);
        const fixedStart = fields.hasAttribute('data-fixed-start');

        function updatePreview() {
            const canSuggest = fields.dataset.suggestedPage !== undefined && (fixedStart
                || (day.value === day.defaultValue && start.value !== '' && start.value >= fields.dataset.latestSessionTime));
            const total = device?.validity.valid && device.value ? device.valueAsNumber : null;
            const suggested = Number(fields.dataset.suggestedPage);
            const basePage = total ? Math.min(suggested, bookTotal) : suggested;
            const matchingDevice = total && total === Number(fields.dataset.deviceTotal) && fields.dataset.deviceBefore !== '';
            const autoPage = matchingDevice ? Number(fields.dataset.deviceBefore)
                : total ? scalePage(basePage, bookTotal, total) : basePage;
            const useAutoPage = before.value === '' && canSuggest;
            const firstPage = useAutoPage ? String(autoPage) : before.value;
            before.placeholder = canSuggest ? String(autoPage) : 'Автоматически';
            let message = hint;
            if (firstPage !== '' && after.value !== '' && before.validity.valid && after.validity.valid && (!device || device.validity.valid)) {
                const first = Number(firstPage);
                const last = after.valueAsNumber;
                if (total && (first > total || last > total)) {
                    message = `На устройстве всего ${total} стр.`;
                } else if (last < first) {
                    message = `Страница остановки должна быть не меньше ${first}.`;
                } else if (total) {
                    const from = useAutoPage ? basePage : scalePage(first, total, bookTotal);
                    const to = last === first ? from : Math.max(from, scalePage(last, total, bookTotal));
                    message = `${to - from} стр. за сеанс по шкале книги · с ${from} до ${to}`;
                } else {
                    message = `${last - first} стр. за сеанс · с ${first} до ${last}`;
                }
            }
            if (preview.textContent !== message) preview.textContent = message;
        }

        form.addEventListener('input', updatePreview);
        updatePreview();
    });

    const timerStart = document.querySelector('[data-timer-start]');
    if (timerStart) {
        const before = timerStart.elements.namedItem('page_before');
        const device = timerStart.elements.namedItem('device_page_count');
        function updateStartingPage() {
            const bookTotal = Number(timerStart.dataset.bookTotal);
            const current = Number(timerStart.dataset.suggestedPage);
            before.placeholder = device.value && device.validity.valid
                ? String(scalePage(Math.min(current, bookTotal), bookTotal, device.valueAsNumber)) : String(current);
        }
        device.addEventListener('input', updateStartingPage);
        updateStartingPage();
    }

    const clock = document.querySelector('[data-reading-clock]');
    if (clock) {
        const openedAt = Date.now();
        const elapsedAtOpen = Number(clock.dataset.readingClock);
        clockInterval = window.setInterval(() => {
            const seconds = elapsedAtOpen + Math.max(0, Math.floor((Date.now() - openedAt) / 1000));
            clock.textContent = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
                .map((unit) => String(unit).padStart(2, '0')).join(':');
        }, 1000);
    }
}

initReadingControls();
document.addEventListener('reading:navigate', initReadingControls);
