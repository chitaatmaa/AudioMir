from __future__ import annotations

import os
import sys
import time
from typing import Callable

from PySide6.QtCore import (QAbstractNativeEventFilter, QCoreApplication, QEvent,
                            QMetaType, QObject, Qt, Signal, Slot)

try:
    from PySide6.QtCore import ClassInfo, Property
    from PySide6.QtDBus import (QDBusAbstractAdaptor, QDBusArgument,
                                QDBusConnection, QDBusMessage, QDBusObjectPath)
    HAS_QTDBUS = True
except ImportError:
    HAS_QTDBUS = False

try:
    from winrt.windows.media import (MediaPlaybackStatus, MediaPlaybackType,
                                     SystemMediaTransportControlsButton)
    from winrt.windows.media.playback import MediaPlayer as WinRtMediaPlayer
    HAS_WINRT_SMTC = True
except ImportError:
    HAS_WINRT_SMTC = False


def _empty_dbus_string_array():
    if not HAS_QTDBUS:
        return []
    arg = QDBusArgument()
    try:
        arg.beginArray(QMetaType(QMetaType.Type.QString))
    except TypeError:
        arg.beginArray(QMetaType.Type.QString.value)
    arg.endArray()
    return arg


if HAS_QTDBUS:
    @ClassInfo({"D-Bus Interface": "org.mpris.MediaPlayer2"})
    class _MprisRootAdaptor(QDBusAbstractAdaptor):
        def __init__(self, parent: QObject, bridge: MediaControlsBridge):
            super().__init__(parent)
            self._bridge = bridge

        @Property(bool)
        def CanQuit(self) -> bool:
            return True

        @Property(bool)
        def CanRaise(self) -> bool:
            return True

        @Property(bool)
        def HasTrackList(self) -> bool:
            return False

        @Property(str)
        def Identity(self) -> str:
            return "АудиоМир"

        @Property(str)
        def DesktopEntry(self) -> str:
            return "audiomir"

        @Slot()
        def Raise(self) -> None:
            self._bridge.raise_window()

        @Slot()
        def Quit(self) -> None:
            self._bridge.quit_app()

    @ClassInfo({"D-Bus Interface": "org.mpris.MediaPlayer2.Player"})
    class _MprisPlayerAdaptor(QDBusAbstractAdaptor):
        def __init__(self, parent: QObject, bridge: MediaControlsBridge):
            super().__init__(parent)
            self._bridge = bridge

        @Property(str)
        def PlaybackStatus(self) -> str:
            return self._bridge.mpris_status()

        @Property(float)
        def Rate(self) -> float:
            return 1.0

        @Property(float)
        def MinimumRate(self) -> float:
            return 1.0

        @Property(float)
        def MaximumRate(self) -> float:
            return 1.0

        @Property(float)
        def Volume(self) -> float:
            return self._bridge.mpris_volume()

        @Property("qlonglong")
        def Position(self) -> int:
            return int(self._bridge.playback.position()) * 1000

        @Property("QVariantMap")
        def Metadata(self) -> dict:
            return self._bridge.mpris_metadata()

        @Property(bool)
        def CanGoNext(self) -> bool:
            return True

        @Property(bool)
        def CanGoPrevious(self) -> bool:
            return True

        @Property(bool)
        def CanPlay(self) -> bool:
            return True

        @Property(bool)
        def CanPause(self) -> bool:
            return True

        @Property(bool)
        def CanSeek(self) -> bool:
            return True

        @Property(bool)
        def CanControl(self) -> bool:
            return True

        @Slot()
        def Next(self) -> None:
            self._bridge.cmd_next()

        @Slot()
        def Previous(self) -> None:
            self._bridge.cmd_previous()

        @Slot()
        def Pause(self) -> None:
            self._bridge.cmd_pause()

        @Slot()
        def PlayPause(self) -> None:
            self._bridge.cmd_toggle()

        @Slot()
        def Stop(self) -> None:
            self._bridge.cmd_stop()

        @Slot()
        def Play(self) -> None:
            self._bridge.cmd_play()

        @Slot("qlonglong")
        def Seek(self, offset_us: int) -> None:
            self._bridge.cmd_seek_rel(int(offset_us) // 1000)

        @Slot(QDBusObjectPath, "qlonglong")
        def SetPosition(self, _track_id: QDBusObjectPath, pos_us: int) -> None:
            self._bridge.cmd_seek_abs(int(pos_us) // 1000)


class _WinNativeEventFilter(QAbstractNativeEventFilter):
    """Перехват WM_HOTKEY и WM_APPCOMMAND для Bluetooth-гарнитур на Windows."""

    WM_HOTKEY = 0x0312
    WM_APPCOMMAND = 0x0319

    VK_MEDIA_NEXT_TRACK = 0xB0
    VK_MEDIA_PREV_TRACK = 0xB1
    VK_MEDIA_STOP = 0xB2
    VK_MEDIA_PLAY_PAUSE = 0xB3
    MOD_NOREPEAT = 0x4000

    APPCOMMAND_MEDIA_NEXTTRACK = 11
    APPCOMMAND_MEDIA_PREVIOUSTRACK = 12
    APPCOMMAND_MEDIA_STOP = 13
    APPCOMMAND_MEDIA_PLAY_PAUSE = 14
    APPCOMMAND_MEDIA_PLAY = 46
    APPCOMMAND_MEDIA_PAUSE = 47

    def __init__(self, bridge: MediaControlsBridge, register_global_hotkeys: bool = True):
        super().__init__()
        self._bridge = bridge
        self._registered_ids: list[int] = []
        self._user32 = None
        if register_global_hotkeys and sys.platform == "win32":
            try:
                import ctypes
                self._user32 = ctypes.windll.user32
                for hk_id, vk in (
                    (9001, self.VK_MEDIA_NEXT_TRACK),
                    (9002, self.VK_MEDIA_PREV_TRACK),
                    (9003, self.VK_MEDIA_STOP),
                    (9004, self.VK_MEDIA_PLAY_PAUSE),
                ):
                    if self._user32.RegisterHotKey(None, hk_id, self.MOD_NOREPEAT, vk):
                        self._registered_ids.append(hk_id)
            except Exception:
                pass

    def unregister(self) -> None:
        if self._user32 is not None:
            for hk_id in self._registered_ids:
                try:
                    self._user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
            self._registered_ids.clear()

    def nativeEventFilter(self, event_type, message):
        if event_type != b"windows_generic_MSG":
            return False, 0
        try:
            import ctypes
            from ctypes import wintypes

            class _MSG(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wintypes.HWND),
                    ("message", wintypes.UINT),
                    ("wParam", wintypes.WPARAM),
                    ("lParam", wintypes.LPARAM),
                    ("time", wintypes.DWORD),
                    ("pt", wintypes.POINT),
                ]

            msg = _MSG.from_address(int(message))
            if msg.message == self.WM_HOTKEY:
                hk = int(msg.wParam)
                if hk == 9001:
                    self._bridge.cmd_next()
                    return True, 0
                if hk == 9002:
                    self._bridge.cmd_previous()
                    return True, 0
                if hk == 9003:
                    self._bridge.cmd_stop()
                    return True, 0
                if hk == 9004:
                    self._bridge.cmd_toggle()
                    return True, 0
            elif msg.message == self.WM_APPCOMMAND:
                cmd = (int(msg.lParam) >> 16) & 0x0FFF
                if cmd == self.APPCOMMAND_MEDIA_NEXTTRACK:
                    self._bridge.cmd_next()
                    return True, 1
                if cmd == self.APPCOMMAND_MEDIA_PREVIOUSTRACK:
                    self._bridge.cmd_previous()
                    return True, 1
                if cmd == self.APPCOMMAND_MEDIA_STOP:
                    self._bridge.cmd_stop()
                    return True, 1
                if cmd == self.APPCOMMAND_MEDIA_PLAY_PAUSE:
                    self._bridge.cmd_toggle()
                    return True, 1
                if cmd == self.APPCOMMAND_MEDIA_PLAY:
                    self._bridge.cmd_play()
                    return True, 1
                if cmd == self.APPCOMMAND_MEDIA_PAUSE:
                    self._bridge.cmd_pause()
                    return True, 1
        except Exception:
            pass
        return False, 0


class MediaControlsBridge(QObject):
    """Интеграция кнопок Bluetooth-гарнитуры и системных медиа-клавиш (Linux MPRIS2 + Windows SMTC/Win32)."""

    _smtc_btn_signal = Signal(int)

    def __init__(self, playback, window=None, on_play_empty: Callable[[], None] | None = None):
        super().__init__(window)
        self.playback = playback
        self._window = window
        self._on_play_empty = on_play_empty
        self._volume_frac = 0.8
        self._last_cmd: tuple[str, float] = ("", 0.0)
        self._last_track_id: str | None = None

        self._mpris_host: QObject | None = None
        self._mpris_service: str | None = None
        self._win_filter: _WinNativeEventFilter | None = None
        self._smtc_player = None
        self._smtc = None
        self._smtc_token = None

        self._smtc_btn_signal.connect(self._on_smtc_button_main)

        app = QCoreApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        if sys.platform.startswith("linux"):
            self._init_linux_mpris()
        elif sys.platform == "win32":
            self._init_windows_controls()

        playback.track_changed.connect(self._on_track_or_state_changed)
        playback.state_changed.connect(self._on_track_or_state_changed)

    def set_volume_percent(self, percent: int) -> None:
        self._volume_frac = max(0.0, min(1.0, percent / 100.0))

    # ---------- Защита от двойного срабатывания (HID + AVRCP) ----------
    def _allow_cmd(self, group: str) -> bool:
        now = time.monotonic()
        if self._last_cmd[0] == group and (now - self._last_cmd[1]) < 0.15:
            return False
        self._last_cmd = (group, now)
        return True

    def cmd_play(self) -> None:
        if not self._allow_cmd("play_state"):
            return
        if self.playback.current_track() is None and self._on_play_empty is not None:
            self._on_play_empty()
        else:
            self.playback.play()

    def cmd_pause(self) -> None:
        if self._allow_cmd("play_state"):
            self.playback.pause()

    def cmd_toggle(self) -> None:
        if not self._allow_cmd("play_state"):
            return
        if self.playback.current_track() is None and self._on_play_empty is not None:
            self._on_play_empty()
        else:
            self.playback.toggle()

    def cmd_stop(self) -> None:
        if self._allow_cmd("play_state"):
            self.playback.pause()
            self.playback.seek(0)

    def cmd_next(self) -> None:
        if self._allow_cmd("next"):
            self.playback.next()

    def cmd_previous(self) -> None:
        if self._allow_cmd("prev"):
            self.playback.previous()

    def cmd_seek_rel(self, delta_ms: int) -> None:
        self.playback.seek(self.playback.position() + delta_ms)

    def cmd_seek_abs(self, pos_ms: int) -> None:
        self.playback.seek(pos_ms)

    def raise_window(self) -> None:
        if self._window is not None:
            self._window.show()
            self._window.raise_()
            self._window.activateWindow()

    def quit_app(self) -> None:
        if self._window is not None:
            self._window.close()

    # ---------- Медиа-клавиши Qt (когда окно в фокусе) ----------
    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
            key = event.key()
            if key == Qt.Key.Key_MediaPlay:
                # На X11/Wayland кнопка Play/Pause часто приходит как XF86AudioPlay (Key_MediaPlay)
                self.cmd_toggle()
                return True
            if key == Qt.Key.Key_MediaPause:
                self.cmd_pause()
                return True
            if key == Qt.Key.Key_MediaTogglePlayPause:
                self.cmd_toggle()
                return True
            if key == Qt.Key.Key_MediaNext:
                self.cmd_next()
                return True
            if key == Qt.Key.Key_MediaPrevious:
                self.cmd_previous()
                return True
            if key == Qt.Key.Key_MediaStop:
                self.cmd_stop()
                return True
        return super().eventFilter(watched, event)

    # ---------- Linux MPRIS2 ----------
    def _init_linux_mpris(self) -> None:
        if not HAS_QTDBUS:
            return
        try:
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected():
                return
            host = QObject(self)
            _MprisRootAdaptor(host, self)
            _MprisPlayerAdaptor(host, self)

            service = "org.mpris.MediaPlayer2.AudioMir"
            if not bus.registerService(service):
                service = f"org.mpris.MediaPlayer2.AudioMir.instance{os.getpid()}"
                if not bus.registerService(service):
                    return

            if bus.registerObject(
                "/org/mpris/MediaPlayer2",
                host,
                QDBusConnection.RegisterOption.ExportAdaptors,
            ):
                self._mpris_host = host
                self._mpris_service = service
        except Exception:
            pass

    def mpris_status(self) -> str:
        if self.playback.current_track() is None:
            return "Stopped"
        return "Playing" if self.playback.is_playing() else "Paused"

    def mpris_volume(self) -> float:
        return self._volume_frac

    def mpris_metadata(self) -> dict:
        t = self.playback.current_track()
        if t is None:
            return {}
        safe_id = "".join(c if (c.isalnum() or c == "_") else "_" for c in t.id) or "0"
        return {
            "mpris:trackid": QDBusObjectPath(f"/org/audiomir/track/{safe_id}"),
            "mpris:length": int(max(0.0, t.duration) * 1_000_000),
            "xesam:title": t.title,
            "xesam:album": t.album,
        }

    def _emit_mpris_props(self, bus, changed: dict) -> None:
        msg = QDBusMessage.createSignal(
            "/org/mpris/MediaPlayer2",
            "org.freedesktop.DBus.Properties",
            "PropertiesChanged",
        )
        msg.setArguments(["org.mpris.MediaPlayer2.Player", changed, _empty_dbus_string_array()])
        bus.send(msg)

    def _notify_mpris(self) -> None:
        if not (HAS_QTDBUS and self._mpris_host is not None):
            return
        try:
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected():
                return
            self._emit_mpris_props(bus, {"PlaybackStatus": self.mpris_status()})
            cur = self.playback.current_track()
            cur_id = cur.id if cur else None
            if cur_id != self._last_track_id:
                self._last_track_id = cur_id
                self._emit_mpris_props(bus, {"Metadata": self.mpris_metadata()})
        except Exception:
            pass

    # ---------- Windows SMTC + RegisterHotKey/WM_APPCOMMAND ----------
    def _init_windows_controls(self) -> None:
        smtc_ok = False
        if HAS_WINRT_SMTC:
            try:
                mp = WinRtMediaPlayer()
                mp.command_manager.is_enabled = False
                smtc = mp.system_media_transport_controls
                smtc.is_enabled = True
                smtc.is_play_enabled = True
                smtc.is_pause_enabled = True
                smtc.is_next_enabled = True
                smtc.is_previous_enabled = True
                smtc.is_stop_enabled = True
                smtc.playback_status = MediaPlaybackStatus.STOPPED
                self._smtc_token = smtc.add_button_pressed(
                    lambda _s, args: self._smtc_btn_signal.emit(int(args.button))
                )
                self._smtc_player = mp
                self._smtc = smtc
                smtc_ok = True
            except Exception:
                self._smtc_player = None
                self._smtc = None

        app = QCoreApplication.instance()
        if app is not None:
            self._win_filter = _WinNativeEventFilter(self, register_global_hotkeys=(not smtc_ok))
            app.installNativeEventFilter(self._win_filter)

    @Slot(int)
    def _on_smtc_button_main(self, btn_val: int) -> None:
        if not HAS_WINRT_SMTC:
            return
        if btn_val == int(SystemMediaTransportControlsButton.PLAY):
            self.cmd_play()
        elif btn_val == int(SystemMediaTransportControlsButton.PAUSE):
            self.cmd_pause()
        elif btn_val == int(SystemMediaTransportControlsButton.STOP):
            self.cmd_stop()
        elif btn_val == int(SystemMediaTransportControlsButton.NEXT):
            self.cmd_next()
        elif btn_val == int(SystemMediaTransportControlsButton.PREVIOUS):
            self.cmd_previous()

    def _notify_smtc(self) -> None:
        if not (HAS_WINRT_SMTC and self._smtc is not None):
            return
        try:
            t = self.playback.current_track()
            if t is None:
                self._smtc.playback_status = MediaPlaybackStatus.STOPPED
                return
            self._smtc.playback_status = (
                MediaPlaybackStatus.PLAYING if self.playback.is_playing() else MediaPlaybackStatus.PAUSED
            )
            upd = self._smtc.display_updater
            upd.type = MediaPlaybackType.MUSIC
            upd.music_properties.title = t.title or ""
            upd.music_properties.artist = t.artist or ""
            upd.music_properties.album_title = t.album or ""
            upd.update()
        except Exception:
            pass

    def _on_track_or_state_changed(self, _arg=None) -> None:
        self._notify_mpris()
        self._notify_smtc()

    def shutdown(self) -> None:
        app = QCoreApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
            if self._win_filter is not None:
                self._win_filter.unregister()
                try:
                    app.removeNativeEventFilter(self._win_filter)
                except Exception:
                    pass
                self._win_filter = None

        if self._smtc is not None and self._smtc_token is not None:
            try:
                self._smtc.remove_button_pressed(self._smtc_token)
            except Exception:
                pass
            self._smtc_token = None
        self._smtc = None
        self._smtc_player = None

        if HAS_QTDBUS and self._mpris_service is not None:
            try:
                bus = QDBusConnection.sessionBus()
                if bus.isConnected():
                    bus.unregisterObject("/org/mpris/MediaPlayer2")
                    bus.unregisterService(self._mpris_service)
            except Exception:
                pass
            self._mpris_service = None
            self._mpris_host = None