# Контракт для бэкенда: три класса ниже. Интерфейс больше ни с чем не работает.
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

from core.models import EditParams, Playlist, RepeatMode, Track


def _abstract():
    raise NotImplementedError("Этот метод должен быть реализован в бэкенде")


# папки, записи, плейлисты
class LibraryService(QObject):

    folders_changed = Signal()
    library_changed = Signal()
    playlists_changed = Signal()
    scan_started = Signal()
    scan_progress = Signal(int, int)  # сколько обработано, сколько всего
    scan_finished = Signal(list)  # список путей к пропущенным файлам
    error = Signal(str)

    # чтение из памяти, без обращения к диску
    def folders(self) -> list: _abstract()
    def tracks(self) -> list: _abstract()
    def playlists(self) -> list: _abstract()

    # добавить папку и сразу просканировать
    def add_folder(self, path: str) -> None:
        _abstract()

    # файлы на диске не трогаем, только убираем записи
    def remove_folder(self, path: str) -> None:
        _abstract()

    def rescan(self, path: str | None = None) -> None:
        _abstract()

    def add_file(self, path: str) -> None:
        _abstract()

    # меняем только то, что показываем в программе, теги файла остаются
    def update_track(self, track_id: str, title: str, artist: str, album: str) -> None:
        _abstract()

    # из библиотеки и плейлистов, сам файл не удаляем
    def remove_track(self, track_id: str) -> None:
        _abstract()

    def create_playlist(self, name: str) -> str:
        _abstract()

    def rename_playlist(self, playlist_id: str, name: str) -> None: _abstract()
    def delete_playlist(self, playlist_id: str) -> None: _abstract()
    def add_to_playlist(self, playlist_id: str, track_ids: list) -> None: _abstract()
    def remove_from_playlist(self, playlist_id: str, track_ids: list) -> None: _abstract()


# плеер и очередь
class PlaybackService(QObject):

    track_changed = Signal(object)
    state_changed = Signal(bool)
    position_changed = Signal(int)  # мс, во время игры примерно 20 раз в секунду
    error = Signal(str)

    # очередь в том порядке, в котором список на экране
    def play_queue(self, tracks: list, index: int, autoplay: bool = True) -> None:
        _abstract()

    def play(self) -> None: _abstract()
    def pause(self) -> None: _abstract()
    def toggle(self) -> None: _abstract()
    def next(self) -> None: _abstract()
    # если играет больше порога, то в начало текущей, иначе предыдущая
    def previous(self) -> None:
        _abstract()

    # после перемотки обязательно отправить position_changed, даже на паузе
    def seek(self, ms: int) -> None:
        _abstract()

    def set_volume(self, percent: int) -> None: _abstract()
    def set_repeat(self, mode: RepeatMode) -> None: _abstract()
    def set_shuffle(self, on: bool) -> None: _abstract()

    # играть обработанный звук без записи файла; None - вернуться к оригиналу
    def set_preview(self, params: EditParams | None) -> None:
        _abstract()

    def set_bounds(self, selection: tuple | None) -> None:
        pass

    def set_output_device(self, device_id: str) -> None:
        pass

    def set_stream_buffer_ms(self, ms: int) -> None:
        pass

    def set_prev_restart_ms(self, ms: int) -> None:
        pass

    def current_track(self) -> Track | None: _abstract()
    def position(self) -> int: _abstract()
    def is_playing(self) -> bool: _abstract()


# волна и сохранение
class EditorService(QObject):

    waveform_ready = Signal(str, object, float)
    waveform_progress = Signal(str, object, float)
    waveform_failed = Signal(str, str)
    precache_progress = Signal(int, int)
    precache_finished = Signal(bool)
    save_progress = Signal(int)
    save_finished = Signal(str)
    save_failed = Signal(str)
    error = Signal(str)

    # peaks: список пар (min, max) от -1 до 1, не меньше 3000 штук на всю запись
    def load_waveform(self, track_id: str, start_sec: float = 0.0) -> None:
        _abstract()

    def prioritize_waveform(self, track_id: str, start_sec: float) -> None:
        pass

    def cache_stats(self) -> tuple[int, int, int]:
        return 0, 0, 0

    def clear_waveform_cache(self) -> None:
        pass

    def start_precache(self, tracks: list | None = None) -> None:
        pass

    def stop_precache(self) -> None:
        pass

    def is_precaching(self) -> bool:
        return False

    # папка исходного файла, имя Название_redacted.ext
    def suggest_save_path(self, track_id: str, fragment_only: bool = False) -> str:
        _abstract()

    # писать через временный файл; после сохранения добавить файл в библиотеку
    def save(self, track_id: str, params: EditParams, path: str, fragment_only: bool = False) -> None:
        _abstract()


@dataclass
class Services:
    library: LibraryService
    playback: PlaybackService
    editor: EditorService