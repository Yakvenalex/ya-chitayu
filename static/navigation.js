(() => {
    const player = document.querySelector('#music-player');
    let pending = null;
    let saving = false;
    let rendered = window.location.pathname + window.location.search;

    function accepts(url) {
        return url.origin === window.location.origin && /^\/(?:$|journal\/?$|books\/|notes(?:\/|$))/.test(url.pathname);
    }

    function showPosition(url, back) {
        let anchor = null;
        try { anchor = url.hash && document.getElementById(decodeURIComponent(url.hash.slice(1))); }
        catch { /* keep the top of the page for an invalid fragment */ }
        if (anchor) anchor.scrollIntoView();
        else window.scrollTo(0, back ? history.state?.readingScroll ?? 0 : 0);
    }

    async function navigate(url, {method = 'GET', body, back = false, fragment = url.hash} = {}) {
        if (saving) return;
        pending?.abort();
        const controller = new AbortController();
        pending = controller;
        saving = method === 'POST';
        if (!back) history.replaceState({...history.state, readingScroll: window.scrollY}, '');
        try {
            const response = await fetch(url, {method, body, signal: controller.signal});
            let destination = new URL(response.url);
            if (destination.pathname === '/login') {
                window.location.assign(destination);
                return;
            }
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const regions = ['[data-app-header]', '[data-app-page]', '[data-app-footer]'];
            const incoming = regions.map((selector) => page.querySelector(selector));
            if (!accepts(destination) || incoming.some((region) => !region)) throw new Error();
            if (controller.signal.aborted) return;
            if (method === 'POST' && !response.redirected) destination = new URL(window.location.href);
            if (fragment) destination.hash = fragment;
            for (const [index, selector] of regions.entries()) {
                document.querySelector(selector).replaceWith(incoming[index]);
            }
            document.title = page.title;
            rendered = destination.pathname + destination.search;
            if (!back) {
                if (window.location.href !== destination.href) history.pushState({readingScroll: 0}, '', destination);
                else history.replaceState({readingScroll: 0}, '', destination);
            }
            document.dispatchEvent(new Event('reading:navigate'));
            if (!back) {
                const main = document.querySelector('[data-app-page]');
                main.tabIndex = -1;
                main.focus({preventScroll: true});
            }
            showPosition(destination, back);
        } catch {
            if (controller.signal.aborted) return;
            if (method === 'GET') {
                window.location.assign(url);
            } else {
                const alert = document.createElement('p');
                alert.className = 'alert';
                alert.setAttribute('role', 'alert');
                alert.textContent = 'Не удалось показать результат. Обнови страницу и проверь запись в журнале.';
                document.querySelector('[data-app-page]').prepend(alert);
                alert.scrollIntoView();
            }
        } finally {
            if (pending === controller) pending = null;
            if (method === 'POST') saving = false;
        }
    }

    document.addEventListener('click', (event) => {
        if (event.defaultPrevented || !player.hasAttribute('data-keep-alive') || event.button !== 0
            || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest('a[href]');
        if (!link?.closest('[data-app-header], [data-app-page], [data-app-footer]') || link.hasAttribute('download')
            || (link.target && link.target !== '_self')) return;
        const url = new URL(link.href);
        if (!accepts(url) || (url.hash && url.pathname + url.search === rendered)) return;
        event.preventDefault();
        navigate(url);
    });

    document.addEventListener('submit', (event) => {
        const form = event.target;
        if (event.defaultPrevented || !player.hasAttribute('data-keep-alive') || !form.closest('[data-app-page]')) return;
        const submitter = event.submitter;
        const action = submitter?.getAttribute('formaction') || form.getAttribute('action') || window.location.href;
        const url = new URL(action, document.baseURI);
        const method = (submitter?.getAttribute('formmethod') || form.getAttribute('method') || 'GET').toUpperCase();
        if (!accepts(url) || !['GET', 'POST'].includes(method)) return;
        const data = new FormData(form, submitter);
        const params = () => new URLSearchParams(Array.from(data, ([key, value]) => [key, typeof value === 'string' ? value : value.name]));
        event.preventDefault();
        if (method === 'GET') {
            url.search = params();
            navigate(url);
        } else {
            const fragment = form.id === 'reading-status' ? '#reading-status' : form.closest('.shelf-item') ? '#shelf' : url.hash;
            navigate(url, {method, fragment, body: form.enctype === 'multipart/form-data' ? data : params()});
        }
    });

    window.addEventListener('popstate', () => {
        if (!player.hasAttribute('data-keep-alive')) return;
        const url = new URL(window.location.href);
        if (!accepts(url)) { window.location.reload(); return; }
        if (url.pathname + url.search === rendered) showPosition(url, true);
        else navigate(url, {back: true});
    });
})();
