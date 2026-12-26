from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, QThread, Signal

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_DIR / "data"


def _pointer_file() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
    folder = Path(base) if base else (Path.home() / ".audiomir")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "data_dir.txt"


def app_data_dir() -> Path:
    ptr = _pointer_file()
    folder = DEFAULT_DATA_DIR
    if ptr.is_file():
        try:
            custom = ptr.read_text(encoding="utf-8").strip()
            if custom and os.path.isabs(custom):
                folder = Path(custom)
        except OSError:
            pass
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def set_data_dir_and_migrate(new_dir: Path) -> bool:
    """Меняет папку данных и переносит существующие файлы. Возвращает True, если путь изменился."""
    cur = app_data_dir().resolve()
    target = Path(os.path.abspath(str(new_dir)))
    if cur == target:
        return False

    target.mkdir(parents=True, exist_ok=True)

    for pattern in ("library.json", "tracks_*.json", "settings.json"):
        for src in cur.glob(pattern):
            dst = target / src.name
            if src.is_file() and not dst.exists():
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass

    old_wf = cur / "waveforms"
    new_wf = target / "waveforms"
    if old_wf.is_dir():
        new_wf.mkdir(parents=True, exist_ok=True)
        for src in old_wf.glob("*.npy"):
            dst = new_wf / src.name
            if src.is_file() and not dst.exists():
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass

    ptr = _pointer_file()
    if target.resolve() == DEFAULT_DATA_DIR.resolve():
        if ptr.exists():
            try:
                ptr.unlink()
            except OSError:
                pass
    else:
        ptr.write_text(str(target), encoding="utf-8")
    return True


ADDON_CATALOG = [
    {
        "id": "python_stretch",
        "title": "Signalsmith Stretch (C++)",
        "section": "Тон и скорость",
        "description": "Студийный движок изменения тональности и скорости при сохранении файлов.",
        "module": "python_stretch",
        "package": "python-stretch",
        "downloadable": True,
    },
    {
        "id": "pyav",
        "title": "PyAV (ускорение декодирования)",
        "section": "Библиотека",
        "description": "Быстрое чтение и декодирование аудиоконтейнеров без запуска внешних процессов.",
        "module": "av",
        "package": "av",
        "downloadable": True,
    },
    {
        "id": "ai_enhance",
        "title": "Модель улучшения аудио и шумоподавления",
        "section": "Улучшение аудио",
        "description": "Нейросетевая очистка речи и музыки (будет доступна для скачивания в обновлении).",
        "module": "",
        "package": "",
        "downloadable": False,
    },
    {
        "id": "ai_chords",
        "title": "Модель распознавания нот и аккордов",
        "section": "Ноты и аккорды",
        "description": "Автоматический подбор аккордов и тональности (будет доступна для скачивания в обновлении).",
        "module": "",
        "package": "",
        "downloadable": False,
    },
]


def is_addon_installed(module_name: str) -> bool:
    if not module_name:
        return False
    try:
        __import__(module_name)
        return True
    except Exception:
        return False


def build_addons_manifest() -> dict:
    out = {}
    for item in ADDON_CATALOG:
        installed = is_addon_installed(item["module"])
        out[item["id"]] = {
            "title": item["title"],
            "section": item["section"],
            "package": item["package"],
            "installed": installed,
            "can_download": bool(item["downloadable"] and not installed),
            "status": "installed" if installed else ("available" if item["downloadable"] else "coming_soon"),
        }
    return out


class AddonInstallWorker(QThread):
    finished_ok = Signal(str, bool, str)

    def __init__(self, addon_id: str, package: str, parent=None):
        super().__init__(parent)
        self.addon_id = addon_id
        self.package = package

    def run(self) -> None:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", self.package],
                capture_output=True,
                text=True,
                timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                self.finished_ok.emit(self.addon_id, True, f"Модуль «{self.package}» успешно установлен.")
            else:
                err = (proc.stderr or proc.stdout or "Ошибка установки pip").strip()
                self.finished_ok.emit(self.addon_id, False, err[-500:])
        except Exception as exc:
            self.finished_ok.emit(self.addon_id, False, str(exc))


@dataclass
class SettingsData:
    start_maximized: bool = True
    remember_last_track: bool = True
    last_track_id: str = ""
    remember_volume: bool = True
    volume: int = 80

    auto_rescan_on_startup: bool = True
    show_skipped_dialog: bool = True
    auto_cache_waveforms: bool = True
    waveform_cache_limit_mb: int = 0

    output_device_id: str = ""
    output_device_label: str = ""
    stream_buffer_ms: int = 80
    prev_restart_sec: int = 3

    persist_tone_speed: bool = True
    semitones: float = 0.0
    speed_pct: float = 100.0
    speed_unit: str = "pct"
    export_engine: str = "auto"

    export_format: str = "source"
    export_mp3_bitrate: int = 192
    export_sample_rate: int = 0
    auto_add_exported: bool = True

    waveform_update_sec: int = 3
    waveform_start_from_cursor: bool = True
    waveform_autoscroll: bool = True
    confirm_destructive: bool = True


class AppSettings(QObject):
    changed = Signal()

    def __init__(self, path: Path | None = None):
        super().__init__()
        self._path = path or (app_data_dir() / "settings.json")
        self.data = SettingsData()
        self.load()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        if not self._path.is_file():
            self.save(emit_signal=False)
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            valid_fields = asdict(self.data)
            for k, default_val in valid_fields.items():
                if k in raw:
                    val = raw[k]
                    try:
                        if isinstance(default_val, bool):
                            setattr(self.data, k, bool(val))
                        elif isinstance(default_val, int):
                            setattr(self.data, k, int(val))
                        elif isinstance(default_val, float):
                            setattr(self.data, k, float(val))
                        elif isinstance(default_val, str):
                            setattr(self.data, k, str(val))
                    except (TypeError, ValueError):
                        pass
        except (OSError, json.JSONDecodeError):
            pass

    def save(self, emit_signal: bool = True) -> None:
        try:
            payload = asdict(self.data)
            payload["addons"] = build_addons_manifest()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        if emit_signal:
            self.changed.emit()

    def snapshot(self) -> SettingsData:
        return SettingsData(**asdict(self.data))

    def apply(self, new_data: SettingsData) -> None:
        self.data = new_data
        self.save(emit_signal=True)