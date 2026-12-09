(() => {
    const dock = document.querySelector('#music-player');
    const panel = dock.querySelector('#music-panel');
    const launcher = dock.querySelector('[data-music-launcher]');
    const toggle = dock.querySelector('[data-music-toggle]');
    const close = dock.querySelector('[data-music-close]');
    const deck = dock.querySelector('[data-music-deck]');
    const playButtons = dock.querySelectorAll('[data-music-play]');
    const quick = launcher.querySelector('[data-music-play]');
    const previous = dock.querySelector('[data-music-previous]');
    const next = dock.querySelector('[data-music-next]');
    const audio = dock.querySelector('audio');
    const title = dock.querySelector('[data-music-title]');
    const miniTitle = dock.querySelector('[data-music-mini-title]');
    const miniLabel = dock.querySelector('[data-music-label]');
    const seek = dock.querySelector('[data-music-seek]');
    const elapsed = dock.querySelector('[data-music-elapsed]');
    const duration = dock.querySelector('[data-music-duration]');
    const volume = dock.querySelector('[data-music-volume]');
    const mute = dock.querySelector('[data-music-mute]');
    const list = dock.querySelector('[data-music-tracks]');
    const empty = dock.querySelector('[data-music-empty]');
    const status = dock.querySelector('[data-music-status]');
    const upload = dock.querySelector('.music-upload');
    const add = dock.querySelector('[data-music-add]');
    let tracks = [];
    let selected = null;
    let scrubbing = false;

    function message(text) {
        status.textContent = text;
        status.hidden = !text;
    }

    function expand(open) {
        dock.dataset.keepAlive = '';
        panel.hidden = !open;
        launcher.hidden = open;
        toggle.setAttribute('aria-expanded', String(open));
        (open ? close : toggle).focus({preventScroll: true});
    }

    function syncControls() {
        const playing = !audio.paused;
        const label = playing ? 'Пауза' : 'Воспроизвести';
        for (const button of playButtons) {
            button.toggleAttribute('data-playing', playing);
            button.setAttribute('aria-label', label);
            button.title = label;
        }
        miniLabel.textContent = playing ? 'Сейчас играет' : 'Музыка';
    }

    function timeLabel(seconds) {
        const total = Math.floor(seconds);
        const minutes = Math.floor(total / 60);
        const remainder = String(total % 60).padStart(2, '0');
        if (minutes < 60) return `${minutes}:${remainder}`;
        return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${remainder}`;
    }

    function fillRange(range, percent) {
        range.style.setProperty('--music-fill', `${percent}%`);
    }

    function syncTimeline() {
        const length = Number.isFinite(audio.duration) ? audio.duration : 0;
        seek.disabled = length <= 0;
        seek.max = length;
        if (!scrubbing) seek.value = length ? audio.currentTime : 0;
        const position = seek.valueAsNumber;
        fillRange(seek, length ? position / length * 100 : 0);
        elapsed.textContent = timeLabel(position);
        duration.textContent = timeLabel(length);
        seek.setAttribute('aria-valuetext', `${elapsed.textContent} из ${duration.textContent}`);
    }

    function syncVolume() {
        const silent = audio.muted || audio.volume === 0;
        const label = silent ? 'Включить звук' : 'Выключить звук';
        mute.setAttribute('aria-pressed', String(silent));
        mute.setAttribute('aria-label', label);
        mute.title = label;
        volume.value = silent ? 0 : Math.round(audio.volume * 100);
        fillRange(volume, volume.valueAsNumber);
    }

    function positionInQueue() {
        return tracks.findIndex((track) => track.id === selected?.id);
    }

    function syncQueue() {
        const position = positionInQueue();
        previous.disabled = position <= 0;
        next.disabled = position < 0 || position >= tracks.length - 1;
        for (const button of list.querySelectorAll('[data-track-id]')) {
            if (Number(button.dataset.trackId) === selected?.id) button.setAttribute('aria-current', 'true');
            else button.removeAttribute('aria-current');
        }
    }

    async function play() {
        dock.dataset.keepAlive = '';
        const track = selected;
        try {
            await audio.play();
        } catch (error) {
            if (error.name === 'AbortError' || selected?.id !== track?.id) return;
            expand(true);
            message('Не удалось запустить трек. Попробуй выбрать другой аудиофайл.');
        }
    }

    function renderTracks() {
        list.replaceChildren();
        empty.hidden = tracks.length > 0;
        for (const [index, track] of tracks.entries()) {
            const item = document.createElement('li');
            const choose = document.createElement('button');
            choose.type = 'button';
            choose.className = 'music-track-name';
            choose.dataset.trackId = track.id;
            const number = document.createElement('span');
            number.setAttribute('aria-hidden', 'true');
            number.textContent = String(index + 1);
            const name = document.createElement('span');
            name.textContent = track.title;
            choose.append(number, name);
            choose.title = track.title;
            choose.addEventListener('click', () => select(track, true));
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'music-icon-button';
            remove.textContent = '×';
            remove.setAttribute('aria-label', `Убрать «${track.title}» из плейлиста`);
            remove.addEventListener('click', () => removeTrack(track));
            item.append(choose, remove);
            list.append(item);
        }
        syncQueue();
    }

    function select(track, autoplay = false) {
        if (track?.id !== selected?.id) {
            if (track) {
                audio.src = `/music/tracks/${track.id}/audio`;
                title.textContent = track.title;
                title.title = track.title;
                miniTitle.textContent = track.title;
                sessionStorage.setItem('reading-music-track', String(track.id));
            } else {
                audio.removeAttribute('src');
                audio.load();
                sessionStorage.removeItem('reading-music-track');
            }
            selected = track;
            scrubbing = false;
            deck.hidden = miniTitle.hidden = quick.hidden = !track;
            syncTimeline();
            syncControls();
            syncQueue();
        }
        message('');
        if (autoplay) play();
    }

    function playNeighbor(offset) {
        const track = tracks[positionInQueue() + offset];
        if (!track) return;
        select(track, true);
    }

    async function refreshTracks() {
        const response = await fetch('/music/tracks');
        if (!response.ok) throw new Error('Не удалось открыть плейлист.');
        ({tracks} = await response.json());
        const previous = sessionStorage.getItem('reading-music-track');
        select(tracks.find((track) => String(track.id) === previous) ?? tracks[0] ?? null);
        renderTracks();
    }

    async function send(url, body) {
        const response = await fetch(url, {method: 'POST', body});
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(typeof error.detail === 'string' ? error.detail : 'Не удалось обновить плейлист.');
        }
    }

    async function removeTrack(track) {
        if (!window.confirm(`Убрать «${track.title}» из плейлиста?`)) return;
        try {
            await send(`/music/tracks/${track.id}/remove`, new URLSearchParams({csrf: dock.dataset.csrf}));
            await refreshTracks();
        } catch (error) {
            message(error.message);
        }
    }

    function showUpload(open) {
        upload.hidden = !open;
        add.setAttribute('aria-expanded', String(open));
        (open ? upload.elements.tracks : add).focus({preventScroll: !open});
    }

    upload.addEventListener('submit', async (event) => {
        event.preventDefault();
        const button = upload.querySelector('[type=submit]');
        const body = new FormData(upload);
        if (!upload.elements.playlist.files.length) body.delete('playlist');
        button.disabled = true;
        message('Загружаю аудиофайлы…');
        try {
            await send(upload.action, body);
            upload.reset();
            await refreshTracks();
            showUpload(false);
            message('Плейлист обновлён.');
        } catch (error) {
            message(error.message);
        } finally {
            button.disabled = false;
        }
    });
    toggle.addEventListener('click', () => expand(true));
    close.addEventListener('click', () => expand(false));
    add.addEventListener('click', () => showUpload(upload.hidden));
    panel.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') expand(false);
    });
    for (const button of playButtons) button.addEventListener('click', () => audio.paused ? play() : audio.pause());
    previous.addEventListener('click', () => playNeighbor(-1));
    next.addEventListener('click', () => playNeighbor(1));
    seek.addEventListener('input', () => { scrubbing = true; syncTimeline(); });
    seek.addEventListener('change', () => {
        scrubbing = false;
        if (!seek.disabled) audio.currentTime = seek.valueAsNumber;
        syncTimeline();
    });
    seek.addEventListener('pointercancel', () => { scrubbing = false; syncTimeline(); });
    volume.addEventListener('input', () => {
        audio.volume = volume.valueAsNumber / 100;
        audio.muted = false;
    });
    mute.addEventListener('click', () => {
        if (audio.volume === 0) { audio.volume = 0.5; audio.muted = false; }
        else audio.muted = !audio.muted;
    });
    audio.addEventListener('volumechange', syncVolume);
    for (const event of ['durationchange', 'timeupdate', 'emptied']) audio.addEventListener(event, syncTimeline);
    audio.addEventListener('play', syncControls);
    audio.addEventListener('pause', syncControls);
    audio.addEventListener('ended', () => { syncControls(); playNeighbor(1); });
    audio.addEventListener('error', () => {
        if (selected) message('Браузер не смог воспроизвести этот трек.');
    });
    syncVolume();
    refreshTracks().catch((error) => message(error.message));
    dock.hidden = false;
})();
