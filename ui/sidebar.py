from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QInputDialog, QMenu,
                               QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from ui.dialogs import confirm
from ui.icons import icon
from ui.widgets import Pane

ALL = ("all", None)


class Sidebar(Pane):
    scope_changed = Signal(str, object)
    settings_requested = Signal()

    def __init__(self, library):
        super().__init__(dark=True)
        self.library = library
        self._current = ALL

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        top = QWidget()
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(10, 8, 10, 0)
        settings = QPushButton("  Настройки")
        settings.setIcon(icon("gear"))
        settings.setProperty("ghost", True)
        settings.setCursor(Qt.PointingHandCursor)
        settings.clicked.connect(lambda: self.settings_requested.emit())
        top_row.addWidget(settings)
        top_row.addStretch(1)
        column.addWidget(top)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(8)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setTextElideMode(Qt.ElideMiddle)
        self.tree.setUniformRowHeights(True)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.currentItemChanged.connect(self._on_current)
        # разделы не сворачиваем
        self.tree.itemCollapsed.connect(lambda item: item.setExpanded(True))
        column.addWidget(self.tree, 1)

        footer = QFrame()
        footer.setObjectName("listBar")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(10, 8, 10, 8)
        add = QPushButton("  Добавить")
        add.setIcon(icon("plus"))
        add.setProperty("compact", True)
        add.setCursor(Qt.PointingHandCursor)
        menu = QMenu(add)
        self._add_action(menu, "Создать плейлист", self.create_playlist)
        self._add_action(menu, "Добавить папку…", self.add_folder)
        self._add_action(menu, "Добавить файл…", self.add_file)
        add.setMenu(menu)
        foot.addWidget(add)
        foot.addStretch(1)
        column.addWidget(footer)

        for signal in (library.folders_changed, library.playlists_changed, library.library_changed):
            signal.connect(self.rebuild)
        self.rebuild()

    @staticmethod
    def _add_action(menu, text, slot):
        action = menu.addAction(text)
        action.triggered.connect(lambda checked=False: slot())
        return action

    def _section(self, text):
        item = QTreeWidgetItem(self.tree, [text])
        item.setFlags(Qt.ItemIsEnabled)
        font = QFont(self.tree.font())
        font.setPixelSize(11)
        font.setBold(True)
        item.setFont(0, font)
        item.setForeground(0, QColor("#6B7580"))
        item.setExpanded(True)
        return item

    def _leaf(self, parent, text, key, icon_name, tooltip=None):
        item = QTreeWidgetItem(parent, [text])
        item.setIcon(0, icon(icon_name))
        item.setData(0, Qt.UserRole, key)
        if tooltip:
            item.setToolTip(0, tooltip)
        return item

    def rebuild(self):
        keep = self._current
        self.tree.blockSignals(True)
        self.tree.clear()

        lib = self._section("БИБЛИОТЕКА")
        self._leaf(lib, f"Все записи  ·  {len(self.library.tracks())}", ALL, "music_s")

        pls = self._section("ПЛЕЙЛИСТЫ")
        for p in self.library.playlists():
            self._leaf(pls, f"{p.name}  ·  {len(p.track_ids)}", ("playlist", p.id), "list_s")

        fds = self._section("ПАПКИ")
        for path in self.library.folders():
            self._leaf(fds, path, ("folder", path), "folder_s", tooltip=path)

        target = self._find(keep) or self._find(ALL)
        self.tree.setCurrentItem(target)
        self.tree.blockSignals(False)

        new_key = target.data(0, Qt.UserRole)
        # выбранное пропало (удалили плейлист или папку), вернулись на все записи
        if new_key != keep:
            self._current = new_key
            self.scope_changed.emit(*new_key)

    def _find(self, key):
        for i in range(self.tree.topLevelItemCount()):
            section = self.tree.topLevelItem(i)
            for j in range(section.childCount()):
                if section.child(j).data(0, Qt.UserRole) == key:
                    return section.child(j)
        return None

    def select(self, key):
        item = self._find(key)
        if item:
            self.tree.setCurrentItem(item)

    def _on_current(self, current, _previous):
        key = current.data(0, Qt.UserRole) if current else None
        if key:
            self._current = key
            self.scope_changed.emit(*key)

    def create_playlist(self):
        n = len(self.library.playlists()) + 1
        name, ok = QInputDialog.getText(self, "Новый плейлист", "Название плейлиста:", text=f"Новый плейлист {n}")
        if ok and name.strip():
            pid = self.library.create_playlist(name.strip())
            self.select(("playlist", pid))

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Выберите папку с аудиофайлами")
        if path:
            self.library.add_folder(path)

    def add_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Добавить аудиофайл", "", "Аудио (*.mp3 *.wav)")
        if path:
            self.library.add_file(path)

    def _context_menu(self, pos):
        menu = self.build_context_menu(pos)
        if menu:
            menu.exec(self.tree.viewport().mapToGlobal(pos))

    def build_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        key = item.data(0, Qt.UserRole) if item else None
        if not key or key[0] == "all":
            return None
        menu = QMenu(self)
        kind, value = key
        if kind == "playlist":
            self._add_action(menu, "Переименовать…", lambda: self._rename(value))
            self._add_action(menu, "Удалить плейлист", lambda: self._delete_playlist(value))
        else:
            self._add_action(menu, "Обновить список файлов", lambda: self.library.rescan(value))
            self._add_action(menu, "Убрать папку из списка", lambda: self.library.remove_folder(value))
        return menu

    def _rename(self, playlist_id):
        pl = next(p for p in self.library.playlists() if p.id == playlist_id)
        name, ok = QInputDialog.getText(self, "Переименовать плейлист", "Название:", text=pl.name)
        if ok and name.strip():
            self.library.rename_playlist(playlist_id, name.strip())

    def _delete_playlist(self, playlist_id):
        pl = next(p for p in self.library.playlists() if p.id == playlist_id)
        if confirm(self, f"Удалить плейлист «{pl.name}»?", "Записи останутся в библиотеке."):
            self.library.delete_playlist(playlist_id)
