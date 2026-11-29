from pathlib import Path

from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon

ICON_DIR = Path(__file__).resolve().parent.parent / "resources" / "icons"


def icon(name: str, on: str | None = None) -> QIcon:
    result = QIcon()
    result.addFile(str(ICON_DIR / f"{name}.svg"), QSize(), QIcon.Normal, QIcon.Off)
    if on:
        result.addFile(str(ICON_DIR / f"{on}.svg"), QSize(), QIcon.Normal, QIcon.On)
    return result
