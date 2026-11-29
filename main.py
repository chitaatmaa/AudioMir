import sys
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QLocale, QTranslator
from PySide6.QtWidgets import QApplication

from core.factory import create_services
from ui.main_window import MainWindow

BASE_DIR = Path(__file__).resolve().parent


def load_stylesheet() -> str:
    # стили лежат в отдельном файле
    qss = (BASE_DIR / "resources" / "style.qss").read_text(encoding="utf-8")
    return qss.replace("@ICONS@", (BASE_DIR / "resources" / "icons").as_posix())


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("АудиоМир")
    app.setApplicationDisplayName("АудиоМир")
    app.setStyle("Fusion")
    app.setStyleSheet(load_stylesheet())

    translator = QTranslator()
    if translator.load(QLocale("ru"), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)

    window = MainWindow(create_services())
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
