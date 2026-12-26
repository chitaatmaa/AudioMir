import faulthandler
import os
import sys
from importlib.metadata import PackageNotFoundError, version as pkg_version
from pathlib import Path

faulthandler.enable()

if sys.platform.startswith("linux"):
    os.environ.setdefault("QT_QPA_PLATFORMTHEME", "generic")
elif sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORMTHEME") == "generic":
    os.environ.pop("QT_QPA_PLATFORMTHEME", None)

os.environ.setdefault("QT_STYLE_OVERRIDE", "Fusion")
os.environ.setdefault("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", ",")
os.environ.setdefault("QT_FFMPEG_ENCODING_HW_DEVICE_TYPES", ",")

if sys.platform == "win32" and "QT_MEDIA_BACKEND" not in os.environ:
    try:
        if pkg_version("PySide6").startswith("6.12."):
            os.environ["QT_MEDIA_BACKEND"] = "windows"
    except PackageNotFoundError:
        pass

from PySide6.QtCore import QLibraryInfo, QLocale, QTranslator
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from core.factory import create_services
from core.settings import AppSettings
from ui.main_window import MainWindow

BASE_DIR = Path(__file__).resolve().parent


def build_dark_palette() -> QPalette:
    palette = QPalette()
    bg_window = QColor("#1A1D21")
    bg_base = QColor("#15181C")
    bg_alt = QColor("#181B20")
    bg_btn = QColor("#22262B")
    text = QColor("#E6E8EB")
    muted = QColor("#9AA3AD")
    disabled = QColor("#5B6570")
    accent = QColor("#2DD4BF")
    on_accent = QColor("#0B1F1C")

    palette.setColor(QPalette.Window, bg_window)
    palette.setColor(QPalette.WindowText, text)
    palette.setColor(QPalette.Base, bg_base)
    palette.setColor(QPalette.AlternateBase, bg_alt)
    palette.setColor(QPalette.ToolTipBase, bg_btn)
    palette.setColor(QPalette.ToolTipText, text)
    palette.setColor(QPalette.Text, text)
    palette.setColor(QPalette.Button, bg_btn)
    palette.setColor(QPalette.ButtonText, text)
    palette.setColor(QPalette.BrightText, QColor("#FFFFFF"))
    palette.setColor(QPalette.Highlight, accent)
    palette.setColor(QPalette.HighlightedText, on_accent)
    palette.setColor(QPalette.PlaceholderText, muted)
    palette.setColor(QPalette.Link, accent)

    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, disabled)
    return palette


def load_stylesheet() -> str:
    qss = (BASE_DIR / "resources" / "style.qss").read_text(encoding="utf-8")
    return qss.replace("@ICONS@", (BASE_DIR / "resources" / "icons").as_posix())


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("АудиоМир")
    app.setApplicationDisplayName("АудиоМир")
    app.setStyle("Fusion")
    app.setPalette(build_dark_palette())
    app.setStyleSheet(load_stylesheet())

    translator = QTranslator()
    if translator.load(QLocale("ru"), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)

    settings = AppSettings()
    window = MainWindow(create_services(settings=settings), settings=settings)
    if settings.data.start_maximized:
        window.showMaximized()
    else:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()