import math
import random
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QTimer

from core.api import EditorService, LibraryService, PlaybackService, Services
from core.models import Playlist, RepeatMode, Track

# файл, название, автор, альбом, длительность, формат, папка
_DEMO = [
    ("podcast_012.mp3", "Утренний подкаст №12", "Редакция", "Подкасты 2026", 1845, "MP3", "D:/Подкасты/Выпуски"),
    ("podcast_013.mp3", "Утренний подкаст №13", "Редакция", "Подкасты 2026", 1720, "MP3", "D:/Подкасты/Выпуски"),
    ("lecture_physics.wav", "Лекция: волны и звук", "Каф. физики", "Лекции", 2710, "WAV", "D:/Подкасты/Выпуски"),
    ("intro_v3.wav", "Интро для видео", "Студия", "Заставки", 12, "WAV", "C:/video/clips"),
    ("outro.mp3", "Концовка", "Студия", "Заставки", 18, "MP3", "C:/video/clips"),
    ("rain.wav", "Шум дождя", "Звуки природы", "Атмосфера", 300, "WAV", "C:/video/clips"),
    ("voice_note_0912.mp3", "Голосовая заметка 12.09", "Я", "Заметки", 64, "MP3", "C:/music/2026"),
    ("demo_song.mp3", "Demo song", "Garage Band", "Demo", 215, "MP3", "C:/music/2026"),
    ("track01.mp3", "Название дорожки", "Author A", "Album 1", 225, "MP3", "C:/music/2026"),
    ("track02.mp3", "Дорога домой", "Author A", "Album 1", 198, "MP3", "C:/music/2026"),
    ("track03.mp3", "Ночной город", "Author B", "Album 2", 243, "MP3", "C:/music/2026"),
    ("piano_loop.wav", "Фортепиано (луп)", "Author C", "Samples", 32, "WAV", "C:/music/2026"),
    ("guitar_riff.wav", "Гитарный рифф", "Author C", "Samples", 21, "WAV", "C:/music/2026"),
    ("interview_anna.mp3", "Интервью с Анной", "Редакция", "Интервью", 1380, "MP3", "D:/Подкасты/Выпуски"),
]


class FakeLibrary(LibraryService):
    def __init__(self):
        super().__init__()
        now = datetime.now()
        self._tracks = [
            Track(id=f"t{i:02d}", path=f"{folder}/{fn}", title=title, artist=artist, album=album,
                  duration=float(dur), format=fmt, sample_rate=48000 if i % 3 == 0 else 44100,
                  channels=1 if i in (6, 12) else 2, folder=folder, modified=now - timedelta(days=3 * i + 1))
            for i, (fn, title, artist, album, dur, fmt, folder) in enumerate(_DEMO)]
        self._folders = ["C:/music/2026", "C:/video/clips", "D:/Подкасты/Выпуски"]
        self._playlists = {
            "p1": Playlist("p1", "Для работы", now - timedelta(days=60), ("t00", "t01", "t13")),
            "p2": Playlist("p2", "Дорога", now - timedelta(days=40), ("t09", "t10", "t07")),
            "p3": Playlist("p3", "Материалы для видео", now - timedelta(days=9), ("t03", "t04", "t05")),
        }
        self._seq = 100
        self._first_scan = True
        self._scan_step = 0

    def _new_id(self, prefix):
        self._seq += 1
        return f"{prefix}{self._seq}"

    def find(self, track_id):
        return next((t for t in self._tracks if t.id == track_id), None)

    def folders(self): return list(self._folders)
    def tracks(self): return list(self._tracks)
    def playlists(self): return list(self._playlists.values())

    def add_folder(self, path):
        if path not in self._folders:
            self._folders.append(path)
            self.folders_changed.emit()
        self.rescan(path)

    def remove_folder(self, path):
        if path in self._folders:
            self._folders.remove(path)
            self._tracks = [t for t in self._tracks if t.folder != path]
            self.folders_changed.emit()
            self.library_changed.emit()

    def rescan(self, path=None):
        self.scan_started.emit()
        self._scan_step = 0
        QTimer.singleShot(0, self._scan_tick)

    def _scan_tick(self):
        self._scan_step += 1
        self.scan_progress.emit(self._scan_step * 10, 100)
        if self._scan_step < 10:
            QTimer.singleShot(60, self._scan_tick)
            return
        # в первый раз вернём один битый файл, чтобы был виден диалог
        skipped = ["C:/music/2026/поврежденный_файл.mp3"] if self._first_scan else []
        self._first_scan = False
        self.scan_finished.emit(skipped)

    def add_file(self, path):
        p = Path(path)
        norm = p.as_posix()
        if any(t.path == norm for t in self._tracks):
            return
        self._tracks.append(Track(
            id=self._new_id("t"), path=norm, title=p.stem, artist="Неизвестный автор", album="—",
            duration=180.0, format=(p.suffix[1:] or "mp3").upper(), sample_rate=44100, channels=2,
            folder=p.parent.as_posix(), modified=datetime.now()))
        self.library_changed.emit()

    def update_track(self, track_id, title, artist, album):
        for i, t in enumerate(self._tracks):
            if t.id == track_id:
                self._tracks[i] = replace(t, title=title, artist=artist, album=album)
        self.library_changed.emit()

    def remove_track(self, track_id):
        self._tracks = [t for t in self._tracks if t.id != track_id]
        for pid, pl in list(self._playlists.items()):
            self._playlists[pid] = replace(pl, track_ids=tuple(i for i in pl.track_ids if i != track_id))
        self.library_changed.emit()
        self.playlists_changed.emit()

    def create_playlist(self, name):
        pid = self._new_id("p")
        self._playlists[pid] = Playlist(pid, name, datetime.now(), ())
        self.playlists_changed.emit()
        return pid

    def rename_playlist(self, playlist_id, name):
        self._playlists[playlist_id] = replace(self._playlists[playlist_id], name=name)
        self.playlists_changed.emit()

    def delete_playlist(self, playlist_id):
        self._playlists.pop(playlist_id, None)
        self.playlists_changed.emit()

    def add_to_playlist(self, playlist_id, track_ids):
        pl = self._playlists[playlist_id]
        ids = list(pl.track_ids) + [i for i in track_ids if i not in pl.track_ids]
        self._playlists[playlist_id] = replace(pl, track_ids=tuple(ids))
        self.playlists_changed.emit()

    def remove_from_playlist(self, playlist_id, track_ids):
        pl = self._playlists[playlist_id]
        self._playlists[playlist_id] = replace(pl, track_ids=tuple(i for i in pl.track_ids if i not in track_ids))
        self.playlists_changed.emit()


class FakePlayback(PlaybackService):
    TICK_MS = 50

    def __init__(self):
        super().__init__()
        self._queue, self._order, self._cursor = [], [], -1
        self._pos, self._playing = 0, False
        self._repeat, self._shuffle, self._preview = RepeatMode.OFF, False, None
        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

    def current_track(self):
        return self._queue[self._order[self._cursor]] if 0 <= self._cursor < len(self._order) else None

    def position(self): return self._pos
    def is_playing(self): return self._playing

    def _build_order(self, first):
        idx = list(range(len(self._queue)))
        if self._shuffle:
            rest = [i for i in idx if i != first]
            random.shuffle(rest)
            self._order = [first] + rest
        else:
            self._order = idx

    def _start(self, cursor):
        self._cursor, self._pos, self._playing = cursor, 0, True
        self._timer.start()
        self.track_changed.emit(self.current_track())
        self.state_changed.emit(True)
        self.position_changed.emit(0)

    def play_queue(self, tracks, index):
        self._queue = list(tracks)
        self._build_order(index)
        self._start(self._order.index(index))

    def play(self):
        if self.current_track() and not self._playing:
            self._playing = True
            self._timer.start()
            self.state_changed.emit(True)

    def pause(self):
        if self._playing:
            self._playing = False
            self._timer.stop()
            self.state_changed.emit(False)

    def toggle(self):
        self.pause() if self._playing else self.play()

    def _step(self, delta, auto):
        new = self._cursor + delta
        if 0 <= new < len(self._order):
            self._start(new)
        elif self._repeat == RepeatMode.ALL and self._order:
            self._start(new % len(self._order))
        elif auto:
            self.pause()
            self._pos = 0
            self.position_changed.emit(0)

    def next(self): self._step(+1, auto=False)

    def previous(self):
        if self._pos > 3000:
            self.seek(0)
        else:
            self._step(-1, auto=False)

    def seek(self, ms):
        t = self.current_track()
        if t:
            self._pos = max(0, min(int(ms), int(t.duration * 1000)))
            self.position_changed.emit(self._pos)

    def _tick(self):
        t = self.current_track()
        if not t:
            return
        self._pos += self.TICK_MS
        if self._pos >= t.duration * 1000:
            if self._repeat == RepeatMode.ONE:
                self._start(self._cursor)
            else:
                self._step(+1, auto=True)
        else:
            self.position_changed.emit(self._pos)

    def set_volume(self, percent): pass

    def set_repeat(self, mode): self._repeat = mode

    def set_shuffle(self, on):
        self._shuffle = on
        if self._queue and self._cursor >= 0:
            cur = self._order[self._cursor]
            self._build_order(cur)
            self._cursor = self._order.index(cur)

    def set_preview(self, params): self._preview = params


def _make_peaks(seed, n=3000):
    rnd = random.Random(seed)
    f1, f2, f3 = rnd.uniform(2, 6), rnd.uniform(8, 20), rnd.uniform(30, 60)
    p1, p2, p3 = (rnd.uniform(0, 6.28) for _ in range(3))
    peaks = []
    for i in range(n):
        x = i / n
        env = 0.45 + 0.25 * math.sin(6.28 * f1 * x + p1) + 0.15 * math.sin(6.28 * f2 * x + p2)
        env = abs(env) * (0.8 + 0.2 * math.sin(6.28 * f3 * x + p3))
        env = max(0.04, min(1.0, env)) * min(1.0, x * 30, (1 - x) * 30)
        peaks.append((-env * rnd.uniform(0.7, 1.0), env * rnd.uniform(0.7, 1.0)))
    return peaks


class FakeEditor(EditorService):
    def __init__(self, library):
        super().__init__()
        self._library = library
        self._save_step = 0
        self._save_path = ""

    def load_waveform(self, track_id):
        t = self._library.find(track_id)
        if t:
            QTimer.singleShot(250, lambda: self.waveform_ready.emit(track_id, _make_peaks(track_id), t.duration))

    def suggest_save_path(self, track_id, fragment_only=False):
        t = self._library.find(track_id)
        name = "".join(c for c in t.title if c not in '<>:"/\\|?*') or "audio"
        src = Path(t.path)
        tag = "_fragment" if fragment_only else "_redacted"
        return (src.parent / f"{name}{tag}{src.suffix}").as_posix()

    def save(self, track_id, params, path, fragment_only=False):
        self._save_step, self._save_path = 0, path
        QTimer.singleShot(0, self._save_tick)

    def _save_tick(self):
        self._save_step += 1
        self.save_progress.emit(self._save_step * 10)
        if self._save_step < 10:
            QTimer.singleShot(80, self._save_tick)
        else:
            # сохранённый файл попадает в библиотеку
            self._library.add_file(self._save_path)
            self.save_finished.emit(self._save_path)


def create_fake_services() -> Services:
    library = FakeLibrary()
    return Services(library, FakePlayback(), FakeEditor(library))