from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import PureWindowsPath


class RepeatMode(Enum):
    OFF = 0
    ALL = 1
    ONE = 2


@dataclass(frozen=True)
class Track:
    id: str
    path: str
    title: str
    artist: str
    album: str
    duration: float  # секунды
    format: str
    sample_rate: int
    channels: int  # 1 моно, 2 стерео
    folder: str  # из какой папки взята запись
    modified: datetime

    @property
    def filename(self) -> str:
        return PureWindowsPath(self.path).name


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str
    created: datetime
    track_ids: tuple = ()  # id записей по порядку


@dataclass
class EditParams:
    semitones: int = 0
    speed: float = 1.0
    selection: tuple | None = None  # (начало, конец) в секундах, None если вся запись

    def is_default(self) -> bool:
        return self.semitones == 0 and abs(self.speed - 1.0) < 1e-9
