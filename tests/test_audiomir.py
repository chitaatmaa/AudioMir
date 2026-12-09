import math
import os
import struct
import time
import wave
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication

from core.audio_dsp import TARGET_SR, decode_audio_slice, export_audio, process_audio
from core.editor import RealEditor
from core.library import RealLibrary
from core.metadata import fix_tag_encoding, is_supported_audio, read_audio_metadata
from core.models import EditParams, Track
from core.query import TrackFilterCriteria, filter_tracks, natural_sort_key, sort_tracks
from ui.timefmt import fmt_time, parse_time


@pytest.fixture(scope="session")
def qapp():
    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([])
    return app


def _make_sine_wav(path: Path, freq: float = 440.0, duration_s: float = 1.0, sr: int = 44100, channels: int = 2) -> Path:
    n_samples = int(sr * duration_s)
    t = np.arange(n_samples, dtype=np.float32) / sr
    mono = 0.5 * np.sin(2.0 * math.pi * freq * t)
    if channels == 2:
        data = np.column_stack([mono, mono])
    else:
        data = mono[:, None]
    pcm = (np.clip(data, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _wait_until(app: QCoreApplication, predicate, timeout_s: float = 5.0):
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("Превышено время ожидания асинхронной операции")
        app.processEvents()
        time.sleep(0.01)


# ---------- Unit-тесты: форматирование времени и модели ----------

def test_timefmt_roundtrip():
    assert fmt_time(0) == "00:00"
    assert fmt_time(65) == "01:05"
    assert fmt_time(12.34, decimals=1) == "00:12.3"
    assert parse_time("01:30.5") == pytest.approx(90.5)
    assert parse_time("45") == pytest.approx(45.0)
    assert parse_time("не число") is None


def test_edit_params_default():
    assert EditParams().is_default()
    assert not EditParams(semitones=2).is_default()
    assert not EditParams(speed=1.25).is_default()


# ---------- Unit-тесты: поиск и сортировка (core/query.py) ----------

def test_natural_sort_and_filter():
    now = datetime.now()
    t1 = Track("1", "C:/a/Track 10.mp3", "Track 10", "Artist B", "Alb", 100.0, "MP3", 44100, 2, "C:/a", now)
    t2 = Track("2", "C:/a/Track 2.wav", "Track 2", "Artist A", "Alb", 200.0, "WAV", 44100, 2, "C:/a", now)
    t3 = Track("3", "C:/b/Song.mp3", "Спокойная ночь", "Кино", "Звезда", 300.0, "MP3", 48000, 2, "C:/b", now)

    sorted_by_title = sort_tracks([t1, t2, t3], sort_by="title")
    assert [t.id for t in sorted_by_title] == ["2", "1", "3"]
    assert natural_sort_key("Track 2") < natural_sort_key("Track 10")

    res = filter_tracks([t1, t2, t3], TrackFilterCriteria(text="спокой"))
    assert [t.id for t in res] == ["3"]

    res_wav = filter_tracks([t1, t2, t3], TrackFilterCriteria(formats=frozenset({"WAV"})))
    assert [t.id for t in res_wav] == ["2"]


# ---------- Unit-тесты: метаданные и кодировки (core/metadata.py) ----------

def test_fix_tag_encoding_and_wav_metadata(tmp_path):
    assert is_supported_audio("test.mp3")
    assert is_supported_audio("test.WAV")
    assert not is_supported_audio("readme.txt")

    cp1251_as_latin1 = "Кино".encode("cp1251").decode("latin-1")
    assert fix_tag_encoding(cp1251_as_latin1) == "Кино"

    wav_file = _make_sine_wav(tmp_path / "tone_440.wav", freq=440.0, duration_s=1.0, sr=44100, channels=1)
    meta = read_audio_metadata(str(wav_file))
    assert meta.title == "tone_440"
    assert meta.format == "WAV"
    assert meta.sample_rate == 44100
    assert meta.channels == 1
    assert meta.duration == pytest.approx(1.0, abs=0.05)

    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        read_audio_metadata(str(empty))


# ---------- Unit-тесты: DSP-обработка (core/audio_dsp.py) ----------

def test_dsp_pitch_and_speed_accuracy(tmp_path):
    wav_file = _make_sine_wav(tmp_path / "src.wav", freq=440.0, duration_s=1.5, sr=TARGET_SR, channels=2)
    samples, sr = decode_audio_slice(str(wav_file))
    assert sr == TARGET_SR
    assert samples.shape[0] == pytest.approx(int(1.5 * TARGET_SR), abs=10)

    # +12 полутонов -> частота ~880 Гц, длительность сохраняется
    pitched = process_audio(samples, sr, semitones=12, speed=1.0)
    assert abs(pitched.shape[0] - samples.shape[0]) / samples.shape[0] <= 0.05

    spectrum = np.abs(np.fft.rfft(pitched[:, 0]))
    freqs = np.fft.rfftfreq(pitched.shape[0], d=1.0 / sr)
    peak_freq = freqs[int(np.argmax(spectrum))]
    assert peak_freq == pytest.approx(880.0, rel=0.02)

    # Скорость 2.0x -> длительность ~50%
    sped_up = process_audio(samples, sr, semitones=0, speed=2.0)
    assert abs(sped_up.shape[0] - samples.shape[0] * 0.5) / (samples.shape[0] * 0.5) <= 0.05

    # Атомарный экспорт в WAV
    out_wav = tmp_path / "out.wav"
    export_audio(pitched, sr, str(out_wav))
    assert out_wav.is_file()
    assert len(list(tmp_path.glob("out_*.wav"))) == 0  # временный файл удалён


# ---------- Интеграционные тесты: библиотека, плейлисты и редактор ----------

def test_library_scan_cache_and_playlists(qapp, tmp_path):
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    wav1 = _make_sine_wav(music_dir / "a.wav", duration_s=0.5)
    _make_sine_wav(music_dir / "b.wav", duration_s=0.5)
    (music_dir / "notes.txt").write_text("ignore me", encoding="utf-8")

    cache_file = tmp_path / "cache" / "library.json"
    lib = RealLibrary(storage_path=cache_file)

    finished = []
    lib.scan_finished.connect(lambda skipped: finished.append(skipped))
    lib.add_folder(str(music_dir))
    _wait_until(qapp, lambda: len(finished) == 1)

    tracks = lib.tracks()
    assert len(tracks) == 2
    assert {t.filename for t in tracks} == {"a.wav", "b.wav"}

    # Редактирование метаданных в кеше + плейлисты
    tid = tracks[0].id
    lib.update_track(tid, "Новое имя", "Автор", "Альбом")
    pid = lib.create_playlist("Учёба")
    lib.add_to_playlist(pid, [tid])
    lib.shutdown()

    # Повторная загрузка из шардированного JSON-кеша
    lib2 = RealLibrary(storage_path=cache_file)
    assert len(lib2.tracks()) == 2
    assert lib2.find(tid).title == "Новое имя"
    assert lib2.playlists()[0].name == "Учёба"
    assert tid in lib2.playlists()[0].track_ids

    # Удаление из библиотеки не удаляет файл с диска
    lib2.remove_track(tid)
    assert wav1.exists()
    lib2.shutdown()


def test_editor_waveform_and_save_fragment(qapp, tmp_path):
    src = _make_sine_wav(tmp_path / "song.wav", duration_s=1.2)
    lib = RealLibrary(storage_path=tmp_path / "cache" / "library.json")
    lib.add_file(str(src))
    track = lib.tracks()[0]

    editor = RealEditor(lib)
    waves = []
    editor.waveform_ready.connect(lambda tid, peaks, dur: waves.append((tid, peaks, dur)))
    editor.load_waveform(track.id)
    _wait_until(qapp, lambda: len(waves) == 1)
    assert len(waves[0][1]) >= 3000

    suggested = editor.suggest_save_path(track.id, fragment_only=False)
    assert suggested.endswith("_redacted.wav")

    out_path = str(tmp_path / "song_fragment.wav")
    saved = []
    editor.save_finished.connect(lambda p: saved.append(p))
    editor.save(track.id, EditParams(semitones=2, speed=1.0, selection=(0.2, 0.8)), out_path, fragment_only=True)
    _wait_until(qapp, lambda: len(saved) == 1)

    assert Path(out_path).is_file()
    assert len(lib.tracks()) == 2  # сохранённый фрагмент добавился в библиотеку
    editor.shutdown()
    lib.shutdown()