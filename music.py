from pathlib import Path
from shutil import copyfileobj
from typing import BinaryIO, NamedTuple
from uuid import uuid4

from storage import Storage


MAX_TRACKS = 30
MAX_TRACK_BYTES = 512 * 1024**2
MAX_BATCH_BYTES = 2 * 1024**3
MAX_PLAYLIST_BYTES = 128 * 1024
MEDIA_TYPES = {
    '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.aac': 'audio/aac', '.flac': 'audio/flac',
    '.ogg': 'audio/ogg', '.opus': 'audio/ogg', '.wav': 'audio/wav',
}


class TrackInput(NamedTuple):
    name: str
    file: BinaryIO
    size: int


def track_dir(storage: Storage) -> Path:
    return storage.path.parent / 'music'


def basename(name: str) -> str:
    return name.replace('\\', '/').rsplit('/', 1)[-1]


def playlist_order(tracks: list[TrackInput], playlist: BinaryIO) -> list[TrackInput]:
    raw = playlist.read(MAX_PLAYLIST_BYTES + 1)
    if len(raw) > MAX_PLAYLIST_BYTES:
        raise ValueError('Файл M3U должен быть меньше 128 КБ.')
    try:
        lines = raw.decode('utf-8-sig').splitlines()
    except UnicodeDecodeError:
        lines = raw.decode('cp1251', errors='replace').splitlines()
    uploaded = {basename(track.name).casefold(): track for track in tracks}
    if len(uploaded) != len(tracks):
        raise ValueError('Для импорта M3U нужны аудиофайлы с разными именами.')
    names = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]
    if not names:
        raise ValueError('В M3U нет треков.')
    ordered = []
    for name in names:
        track = uploaded.pop(basename(name).casefold(), None)
        if track is None or '://' in name:
            raise ValueError('Выбери вместе с M3U все аудиофайлы из списка. Внешние ссылки не загружаются.')
        ordered.append(track)
    return [*ordered, *uploaded.values()]


def media_type(track: TrackInput, suffix: str) -> str:
    header = track.file.read(12)
    track.file.seek(0)
    matches = {
        '.mp3': header.startswith(b'ID3') or (len(header) > 1 and header[0] == 255 and (header[1] & 224) == 224),
        '.aac': len(header) > 1 and header[0] == 255 and (header[1] & 246) == 240,
        '.m4a': header[4:8] == b'ftyp',
        '.flac': header.startswith(b'fLaC'),
        '.ogg': header.startswith(b'OggS'),
        '.opus': header.startswith(b'OggS'),
        '.wav': header.startswith((b'RIFF', b'RF64')) and header[8:12] == b'WAVE',
    }
    if not matches.get(suffix):
        raise ValueError(f'Не удалось распознать аудио «{basename(track.name)[:150]}».')
    return MEDIA_TYPES[suffix]


def add_tracks(storage: Storage, tracks: list[TrackInput], playlist: BinaryIO | None = None) -> None:
    if not 1 <= len(tracks) <= MAX_TRACKS:
        raise ValueError('Выбери от 1 до 30 аудиофайлов.')
    if any(track.size < 1 or track.size > MAX_TRACK_BYTES for track in tracks) or sum(track.size for track in tracks) > MAX_BATCH_BYTES:
        raise ValueError('Загрузи до 512 МБ на трек и до 2 ГБ за раз.')
    ordered = playlist_order(tracks, playlist) if playlist else tracks
    metadata = []
    for track in ordered:
        name = Path(basename(track.name))
        suffix = name.suffix.lower()
        if suffix not in MEDIA_TYPES:
            raise ValueError('Поддерживаются MP3, M4A, AAC, FLAC, OGG, Opus и WAV.')
        metadata.append((name.stem[:240], uuid4().hex + suffix, media_type(track, suffix)))
    root = track_dir(storage)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    created = []
    try:
        for track, (_, stored_name, _) in zip(ordered, metadata, strict=True):
            path = root / stored_name
            path.touch(mode=0o600, exist_ok=False)
            created.append(path)
            with path.open('wb') as target:
                copyfileobj(track.file, target, length=1024**2)
        with storage.connect() as db:
            db.executemany('INSERT INTO music_tracks (title, stored_name, media_type) VALUES (?, ?, ?)', metadata)
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
