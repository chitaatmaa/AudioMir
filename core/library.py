from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QStandardPaths, QThread, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QMediaMetaData, QMediaPlayer

from core.api import LibraryService
from core.metadata import fix_tag_encoding, is_supported_audio, read_audio_metadata
from core.models import Playlist, Track
from core.query import SearchIndex, TrackFilterCriteria, filter_tracks, sort_tracks

# ~16 строк на трек при indent=2 -> 310 треков ≈ 4960 строк в одном JSON-файле
SHARD_MAX_TRACKS = 310
_SHARD_NUM_RX = re.compile(r"^tracks_(\d+)\.json$")


def normalize_path(path: str) -> str:
    return os.path.normpath(os.path.abspath(path)).replace("\\", "/")


def make_track_id(norm_path: str) -> str:
    key = norm_path.lower() if os.name == "nt" else norm_path
    return "t_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _default_storage_path() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
    folder = Path(base) if base else (Path.home() / ".audiomir")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "library.json"


@dataclass(frozen=True)
class _CachedRecord:
    track: Track
    mtime_ns: int
    size: int
    user_edited: bool


class _ScanWorker(QObject):
    progress = Signal(int, int)
    finished = Signal(list, list, list, list)  # scanned_folders, new_records, need_qt_probe, errors

    def __init__(
        self,
        target_folders: list[str],
        all_folders: list[str],
        cached_by_path: dict[str, _CachedRecord],
    ):
        super().__init__()
        self._targets = target_folders
        self._all_folders = sorted(all_folders, key=len, reverse=True)
        self._cached = cached_by_path
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def _owner_folder(self, file_path: str, fallback: str) -> str:
        prefix_target = file_path.lower() if os.name == "nt" else file_path
        for root in self._all_folders:
            cmp_root = root.lower() if os.name == "nt" else root
            if prefix_target.startswith(cmp_root.rstrip("/") + "/"):
                return root
        return fallback

    def run(self) -> None:
        discovered: list[tuple[str, str, os.stat_result | None]] = []
        seen_paths: set[str] = set()
        errors: list[str] = []

        for root in self._targets:
            if self._cancel.is_set():
                break
            if not os.path.isdir(root):
                errors.append(f"Папка недоступна: {root}")
                continue
            stack = [root]
            while stack and not self._cancel.is_set():
                current_dir = stack.pop()
                try:
                    with os.scandir(current_dir) as it:
                        for entry in it:
                            if self._cancel.is_set():
                                break
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    stack.append(entry.path)
                                elif entry.is_file(follow_symlinks=False) and is_supported_audio(entry.name):
                                    norm_p = normalize_path(entry.path)
                                    dedup_key = norm_p.lower() if os.name == "nt" else norm_p
                                    if dedup_key in seen_paths:
                                        continue
                                    seen_paths.add(dedup_key)
                                    st = entry.stat(follow_symlinks=False)
                                    owner = self._owner_folder(norm_p, root)
                                    discovered.append((owner, norm_p, st))
                            except OSError:
                                discovered.append((root, normalize_path(entry.path), None))
                except OSError as exc:
                    errors.append(f"Нет доступа к папке {current_dir}: {exc}")

        if self._cancel.is_set():
            self.finished.emit([], [], [], [])
            return

        total = len(discovered)
        records: list[_CachedRecord] = []
        need_qt_probe: list[tuple[str, str, os.stat_result | None, _CachedRecord | None]] = []
        to_parse: list[tuple[str, str, os.stat_result, _CachedRecord | None]] = []

        for owner, norm_p, st in discovered:
            if st is None:
                need_qt_probe.append((owner, norm_p, None, None))
                continue
            cached = self._cached.get(norm_p)
            if cached and cached.mtime_ns == st.st_mtime_ns and cached.size == st.st_size:
                track = cached.track
                if track.folder != owner:
                    track = replace(track, folder=owner)
                records.append(_CachedRecord(track, cached.mtime_ns, cached.size, cached.user_edited))
            else:
                to_parse.append((owner, norm_p, st, cached))

        done = len(records) + len(need_qt_probe)
        self.progress.emit(done, max(total, 1) if total else 0)

        if to_parse and not self._cancel.is_set():
            workers = min(8, (os.cpu_count() or 2) * 2)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(read_audio_metadata, norm_p, st): (owner, norm_p, st, cached)
                    for owner, norm_p, st, cached in to_parse
                }
                for fut in as_completed(futures):
                    if self._cancel.is_set():
                        break
                    owner, norm_p, st, cached = futures[fut]
                    try:
                        meta = fut.result()
                        tid = cached.track.id if cached else make_track_id(norm_p)
                        user_edited = bool(cached and cached.user_edited)
                        track = Track(
                            id=tid,
                            path=norm_p,
                            title=cached.track.title if user_edited else meta.title,
                            artist=cached.track.artist if user_edited else meta.artist,
                            album=cached.track.album if user_edited else meta.album,
                            duration=meta.duration,
                            format=meta.format,
                            sample_rate=meta.sample_rate,
                            channels=meta.channels,
                            folder=owner,
                            modified=meta.modified,
                        )
                        records.append(_CachedRecord(track, meta.mtime_ns, meta.size, user_edited))
                    except Exception:
                        need_qt_probe.append((owner, norm_p, st, cached))

                    done += 1
                    if done % 15 == 0 or done == total:
                        self.progress.emit(done, total)

        if self._cancel.is_set():
            self.finished.emit([], [], [], [])
            return

        self.progress.emit(total, total)
        self.finished.emit(self._targets, records, need_qt_probe, errors)


class _QtMediaProber(QObject):
    """Тихая проба нестандартных файлов (MP4/MKV/гигантские обложки) встроенным движком QtMultimedia."""
    done = Signal(list, list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._player = QMediaPlayer(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(3000)

        self._items: list[tuple[str, str, os.stat_result | None, _CachedRecord | None]] = []
        self._idx = -1
        self._records: list[_CachedRecord] = []
        self._skipped: list[str] = []
        self._active = False

        self._player.mediaStatusChanged.connect(self._on_status)
        self._player.errorOccurred.connect(self._on_error)
        self._timer.timeout.connect(self._on_timeout)

    def start(self, items: list[tuple[str, str, os.stat_result | None, _CachedRecord | None]]) -> None:
        self._items = items
        self._idx = -1
        self._records = []
        self._skipped = []
        self._active = True
        self._next()

    def cancel(self) -> None:
        self._active = False
        self._timer.stop()
        self._player.stop()
        self._player.setSource(QUrl())

    def _next(self) -> None:
        if not self._active:
            return
        self._idx += 1
        while self._idx < len(self._items):
            owner, norm_p, st, cached = self._items[self._idx]
            if st is None or st.st_size <= 0 or not os.path.isfile(norm_p):
                self._skipped.append(norm_p)
                self._idx += 1
                continue
            self._timer.start()
            self._player.setSource(QUrl.fromLocalFile(norm_p))
            return

        self._active = False
        self._timer.stop()
        self._player.setSource(QUrl())
        self.done.emit(self._records, self._skipped)

    def _on_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if not self._active:
            return
        if status in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia):
            self._timer.stop()
            owner, norm_p, st, cached = self._items[self._idx]
            dur_ms = self._player.duration()
            if dur_ms > 0 and st is not None:
                md = self._player.metaData()
                stem = Path(norm_p).stem or Path(norm_p).name
                ext = (Path(norm_p).suffix[1:] or "AUDIO").upper()
                title = fix_tag_encoding(str(md.value(QMediaMetaData.Key.Title) or "")) or stem
                artist = fix_tag_encoding(
                    str(md.value(QMediaMetaData.Key.ContributingArtist) or md.value(QMediaMetaData.Key.Author) or "")
                ) or "Неизвестный автор"
                album = fix_tag_encoding(str(md.value(QMediaMetaData.Key.AlbumTitle) or "")) or "—"

                tid = cached.track.id if cached else make_track_id(norm_p)
                user_edited = bool(cached and cached.user_edited)
                track = Track(
                    id=tid,
                    path=norm_p,
                    title=cached.track.title if user_edited else title,
                    artist=cached.track.artist if user_edited else artist,
                    album=cached.track.album if user_edited else album,
                    duration=dur_ms / 1000.0,
                    format=ext,
                    sample_rate=44100,
                    channels=2,
                    folder=owner,
                    modified=datetime.fromtimestamp(st.st_mtime),
                )
                self._records.append(_CachedRecord(track, st.st_mtime_ns, st.st_size, user_edited))
            else:
                self._skipped.append(norm_p)
            self._next()
        elif status == QMediaPlayer.InvalidMedia:
            self._timer.stop()
            self._skipped.append(self._items[self._idx][1])
            self._next()

    def _on_error(self, _err, _msg: str) -> None:
        if not self._active:
            return
        self._timer.stop()
        self._skipped.append(self._items[self._idx][1])
        self._next()

    def _on_timeout(self) -> None:
        if not self._active:
            return
        self._skipped.append(self._items[self._idx][1])
        self._next()


class RealLibrary(LibraryService):
    def __init__(self, storage_path: str | Path | None = None):
        super().__init__()
        self._manifest_path = Path(storage_path) if storage_path else _default_storage_path()
        self._storage_dir = self._manifest_path.parent
        self._storage_dir.mkdir(parents=True, exist_ok=True)

        self._folders: list[str] = []
        self._records: dict[str, _CachedRecord] = {}
        self._by_path: dict[str, str] = {}
        self._tracks: list[Track] = []
        self._playlists: dict[str, Playlist] = {}
        self._search_index = SearchIndex()

        # Шарды: shard_name -> list[track_id], track_id -> shard_name
        self._shards: dict[str, list[str]] = {}
        self._track_shard: dict[str, str] = {}
        self._dirty_manifest = False
        self._dirty_shards: set[str] = set()
        self._removed_shards: set[str] = set()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(50)
        self._save_timer.timeout.connect(self._flush_save)

        self._scan_thread: QThread | None = None
        self._scan_worker: _ScanWorker | None = None
        self._prober = _QtMediaProber(self)
        self._prober.done.connect(self._on_qt_probe_done)
        self._pending_scan_context: tuple[list[str], list[_CachedRecord], list[str]] | None = None

        self._load_from_json()

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # ---------- Шардированное JSON-хранилище (~5000 строк в файле) ----------

    def _next_shard_name(self) -> str:
        max_idx = -1
        for name in list(self._shards.keys()) + list(self._removed_shards):
            m = _SHARD_NUM_RX.match(name)
            if m:
                max_idx = max(max_idx, int(m.group(1)))
        return f"tracks_{max_idx + 1:03d}.json"

    def _assign_to_shard(self, track_id: str) -> None:
        if track_id in self._track_shard:
            shard = self._track_shard[track_id]
            self._dirty_shards.add(shard)
            return

        target_shard = next((name for name, tids in self._shards.items() if len(tids) < SHARD_MAX_TRACKS), None)
        if target_shard is None:
            target_shard = self._next_shard_name()
            self._shards[target_shard] = []
            self._removed_shards.discard(target_shard)
            self._dirty_manifest = True

        self._shards[target_shard].append(track_id)
        self._track_shard[track_id] = target_shard
        self._dirty_shards.add(target_shard)

    def _remove_from_shard(self, track_id: str) -> None:
        shard = self._track_shard.pop(track_id, None)
        if not shard or shard not in self._shards:
            return
        tids = self._shards[shard]
        if track_id in tids:
            tids.remove(track_id)
        if not tids:
            self._shards.pop(shard, None)
            self._dirty_shards.discard(shard)
            self._removed_shards.add(shard)
            self._dirty_manifest = True
        else:
            self._dirty_shards.add(shard)

    def _parse_track_items(self, items: list, assign_shards: bool, shard_name: str | None = None) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                path = normalize_path(str(item["path"]))
                tid = str(item.get("id") or make_track_id(path))
                user_edited = bool(item.get("user_edited", False))
                title = str(item["title"])
                artist = str(item.get("artist", "Неизвестный автор"))
                album = str(item.get("album", "—"))
                if not user_edited:
                    fixed_t = fix_tag_encoding(title) or title
                    fixed_ar = fix_tag_encoding(artist) or artist
                    fixed_al = fix_tag_encoding(album) or album
                    if (fixed_t, fixed_ar, fixed_al) != (title, artist, album):
                        title, artist, album = fixed_t, fixed_ar, fixed_al
                        if shard_name:
                            self._dirty_shards.add(shard_name)

                track = Track(
                    id=tid,
                    path=path,
                    title=title,
                    artist=artist,
                    album=album,
                    duration=float(item["duration"]),
                    format=str(item["format"]),
                    sample_rate=int(item["sample_rate"]),
                    channels=int(item["channels"]),
                    folder=normalize_path(str(item["folder"])),
                    modified=datetime.fromtimestamp(float(item["modified_ts"])),
                )
                rec = _CachedRecord(
                    track=track,
                    mtime_ns=int(item["mtime_ns"]),
                    size=int(item["size"]),
                    user_edited=user_edited,
                )
                self._records[tid] = rec
                self._by_path[path] = tid
                if assign_shards:
                    self._assign_to_shard(tid)
                elif shard_name:
                    self._shards.setdefault(shard_name, []).append(tid)
                    self._track_shard[tid] = shard_name
            except (KeyError, TypeError, ValueError, OSError):
                continue

    def _load_from_json(self) -> None:
        if not self._manifest_path.exists():
            return

        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Некорректная структура library.json")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            self.error.emit(f"Не удалось прочитать кэш библиотеки ({exc}). Будет создан новый.")
            return

        self._folders = list(
            dict.fromkeys(
                normalize_path(p)
                for p in data.get("folders", [])
                if isinstance(p, str) and p.strip()
            )
        )

        self._playlists.clear()
        for pl in data.get("playlists", []):
            if not isinstance(pl, dict):
                continue
            try:
                pid = str(pl["id"])
                name = str(pl["name"])
                created = datetime.fromtimestamp(float(pl.get("created_ts", 0.0)))
                track_ids = tuple(str(i) for i in pl.get("track_ids", []) if isinstance(i, str))
                self._playlists[pid] = Playlist(pid, name, created, track_ids)
            except (KeyError, TypeError, ValueError):
                continue

        self._records.clear()
        self._by_path.clear()
        self._shards.clear()
        self._track_shard.clear()

        shard_names = [s for s in data.get("shards", []) if isinstance(s, str)]
        for shard_name in shard_names:
            shard_path = self._storage_dir / shard_name
            if not shard_path.is_file():
                self._dirty_manifest = True
                continue
            try:
                shard_data = json.loads(shard_path.read_text(encoding="utf-8"))
                items = shard_data.get("tracks", []) if isinstance(shard_data, dict) else shard_data
                if isinstance(items, list):
                    self._parse_track_items(items, assign_shards=False, shard_name=shard_name)
                    if not self._shards.get(shard_name):
                        self._shards.pop(shard_name, None)
                        self._removed_shards.add(shard_name)
                        self._dirty_manifest = True
            except (OSError, json.JSONDecodeError, ValueError):
                self._dirty_manifest = True

        # Автоматическая миграция со старого единого library.json (v1) в шарды
        legacy_tracks = data.get("tracks")
        if isinstance(legacy_tracks, list) and legacy_tracks:
            self._parse_track_items(legacy_tracks, assign_shards=True)
            self._dirty_manifest = True

        self._rebuild_memory_views()
        if self._dirty_manifest or self._dirty_shards or self._removed_shards:
            self._flush_save()

    @staticmethod
    def _write_json_atomic(target_path: Path, payload: dict) -> None:
        tmp_path: str | None = None
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target_path.parent),
                prefix=target_path.stem + "_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
            os.replace(tmp_path, target_path)
            tmp_path = None
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _schedule_save(self, manifest: bool = False) -> None:
        if manifest:
            self._dirty_manifest = True
        self._save_timer.start()

    def _flush_save(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()

        if not self._dirty_manifest and not self._dirty_shards and not self._removed_shards:
            return

        try:
            for shard_name in list(self._dirty_shards):
                tids = self._shards.get(shard_name, [])
                if not tids:
                    self._removed_shards.add(shard_name)
                    continue
                shard_payload = {
                    "tracks": [
                        {
                            "id": r.track.id,
                            "path": r.track.path,
                            "title": r.track.title,
                            "artist": r.track.artist,
                            "album": r.track.album,
                            "duration": r.track.duration,
                            "format": r.track.format,
                            "sample_rate": r.track.sample_rate,
                            "channels": r.track.channels,
                            "folder": r.track.folder,
                            "modified_ts": r.track.modified.timestamp(),
                            "mtime_ns": r.mtime_ns,
                            "size": r.size,
                            "user_edited": r.user_edited,
                        }
                        for tid in tids
                        if (r := self._records.get(tid)) is not None
                    ]
                }
                self._write_json_atomic(self._storage_dir / shard_name, shard_payload)

            if self._dirty_manifest:
                manifest_payload = {
                    "version": 2,
                    "folders": self._folders,
                    "shards": list(self._shards.keys()),
                    "playlists": [
                        {
                            "id": pl.id,
                            "name": pl.name,
                            "created_ts": pl.created.timestamp(),
                            "track_ids": list(pl.track_ids),
                        }
                        for pl in self._playlists.values()
                    ],
                }
                self._write_json_atomic(self._manifest_path, manifest_payload)

            for shard_name in list(self._removed_shards):
                p = self._storage_dir / shard_name
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass

            self._dirty_manifest = False
            self._dirty_shards.clear()
            self._removed_shards.clear()
        except OSError as exc:
            self.error.emit(f"Ошибка сохранения библиотеки в JSON: {exc}")

    def _rebuild_memory_views(self) -> None:
        self._tracks = sort_tracks((r.track for r in self._records.values()), sort_by="title")
        self._search_index.rebuild(self._tracks)

    def _prune_playlists(self, removed_ids: set[str]) -> bool:
        if not removed_ids:
            return False
        touched = False
        for pid, pl in list(self._playlists.items()):
            new_ids = tuple(tid for tid in pl.track_ids if tid not in removed_ids)
            if new_ids != pl.track_ids:
                self._playlists[pid] = replace(pl, track_ids=new_ids)
                touched = True
        return touched
    # ---------- Контракт LibraryService ----------

    def folders(self) -> list:
        return list(self._folders)

    def tracks(self) -> list:
        return list(self._tracks)

    def playlists(self) -> list:
        return list(self._playlists.values())

    def find(self, track_id: str) -> Track | None:
        rec = self._records.get(track_id)
        return rec.track if rec else None

    def query_tracks(
        self,
        criteria: TrackFilterCriteria,
        sort_by: str = "title",
        descending: bool = False,
    ) -> list[Track]:
        filtered = filter_tracks(self._tracks, criteria, index=self._search_index)
        return filtered if criteria.preserve_id_order else sort_tracks(filtered, sort_by, descending)

    def add_folder(self, path: str) -> None:
        norm = normalize_path(path)
        if not os.path.isdir(norm):
            self.error.emit(f"Папка не найдена: {path}")
            return
        if norm not in self._folders:
            self._folders.append(norm)
            self._schedule_save(manifest=True)
            self.folders_changed.emit()
        self.rescan(norm)

    def remove_folder(self, path: str) -> None:
        norm = normalize_path(path)
        if norm not in self._folders:
            return
        self._folders.remove(norm)
        removed_ids = {tid for tid, rec in self._records.items() if rec.track.folder == norm}
        for tid in removed_ids:
            rec = self._records.pop(tid)
            self._by_path.pop(rec.track.path, None)
            self._remove_from_shard(tid)

        playlists_touched = self._prune_playlists(removed_ids)
        self._rebuild_memory_views()
        self._schedule_save(manifest=True)
        self.folders_changed.emit()
        self.library_changed.emit()
        if playlists_touched:
            self.playlists_changed.emit()

    def rescan(self, path: str | None = None) -> None:
        self._stop_scan_thread()
        self._prober.cancel()

        targets = [normalize_path(path)] if path else list(self._folders)
        if not targets:
            self.scan_started.emit()
            self.scan_progress.emit(0, 0)
            self.scan_finished.emit([])
            return

        self.scan_started.emit()
        cached_by_path = {rec.track.path: rec for rec in self._records.values()}

        thread = QThread(self)
        worker = _ScanWorker(targets, list(self._folders), cached_by_path)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self.scan_progress)
        worker.finished.connect(self._on_scan_done)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_scan_refs)

        self._scan_thread = thread
        self._scan_worker = worker
        thread.start()

    def _clear_scan_refs(self) -> None:
        self._scan_thread = None
        self._scan_worker = None

    def _stop_scan_thread(self) -> None:
        if self._scan_worker is not None:
            self._scan_worker.cancel()
        if self._scan_thread is not None and self._scan_thread.isRunning():
            self._scan_thread.quit()
            self._scan_thread.wait(2000)

    def _on_scan_done(
        self,
        scanned_folders: list[str],
        new_records: list[_CachedRecord],
        need_qt_probe: list,
        errors: list[str],
    ) -> None:
        if not scanned_folders and not new_records and not need_qt_probe and not errors:
            return

        if need_qt_probe:
            self._pending_scan_context = (scanned_folders, new_records, errors)
            self._prober.start(need_qt_probe)
            return

        self._commit_scan(scanned_folders, new_records, [], errors)

    def _on_qt_probe_done(self, probed_records: list[_CachedRecord], skipped: list[str]) -> None:
        ctx = self._pending_scan_context
        self._pending_scan_context = None
        if not ctx:
            return
        scanned_folders, new_records, errors = ctx
        self._commit_scan(scanned_folders, new_records + probed_records, skipped, errors)

    def _commit_scan(
        self,
        scanned_folders: list[str],
        new_records: list[_CachedRecord],
        skipped: list[str],
        errors: list[str],
    ) -> None:
        scanned_set = set(scanned_folders)
        new_ids = {r.track.id for r in new_records}

        removed_ids = {
            k for k, v in self._records.items()
            if v.track.folder in scanned_set and k not in new_ids
        }
        for tid in removed_ids:
            old = self._records.pop(tid)
            self._by_path.pop(old.track.path, None)
            self._remove_from_shard(tid)

        for rec in new_records:
            old_id = self._by_path.get(rec.track.path)
            if old_id and old_id != rec.track.id:
                self._records.pop(old_id, None)
                self._remove_from_shard(old_id)
            prev = self._records.get(rec.track.id)
            self._records[rec.track.id] = rec
            self._by_path[rec.track.path] = rec.track.id
            if prev is None or prev != rec:
                self._assign_to_shard(rec.track.id)

        # Чистим плейлисты от удалённых файлов, только если папка была доступна (без errors)
        playlists_touched = self._prune_playlists(removed_ids) if not errors else False
        self._rebuild_memory_views()
        self._schedule_save(manifest=playlists_touched)
        self.library_changed.emit()
        if playlists_touched:
            self.playlists_changed.emit()

        for msg in errors:
            self.error.emit(msg)
        self.scan_finished.emit(skipped)

    def add_file(self, path: str) -> None:
        norm = normalize_path(path)
        if not os.path.isfile(norm):
            self.error.emit(f"Файл не найден: {path}")
            return
        if norm in self._by_path:
            return

        folder = normalize_path(str(Path(norm).parent))
        for watched in sorted(self._folders, key=len, reverse=True):
            cmp_norm = norm.lower() if os.name == "nt" else norm
            cmp_root = watched.lower() if os.name == "nt" else watched
            if cmp_norm.startswith(cmp_root.rstrip("/") + "/"):
                folder = watched
                break

        try:
            meta = read_audio_metadata(norm)
            tid = make_track_id(norm)
            track = Track(
                id=tid,
                path=norm,
                title=meta.title,
                artist=meta.artist,
                album=meta.album,
                duration=meta.duration,
                format=meta.format,
                sample_rate=meta.sample_rate,
                channels=meta.channels,
                folder=folder,
                modified=meta.modified,
            )
            self._records[tid] = _CachedRecord(track, meta.mtime_ns, meta.size, False)
            self._by_path[norm] = tid
            self._assign_to_shard(tid)
            self._rebuild_memory_views()
            self._schedule_save()
            self.library_changed.emit()
        except Exception:
            st = os.stat(norm)
            self._pending_scan_context = ([], [], [])
            self._prober.start([(folder, norm, st, None)])

    def update_track(self, track_id: str, title: str, artist: str, album: str) -> None:
        rec = self._records.get(track_id)
        if not rec:
            return
        updated = replace(rec.track, title=title, artist=artist, album=album)
        self._records[track_id] = _CachedRecord(updated, rec.mtime_ns, rec.size, True)
        self._assign_to_shard(track_id)

        self._rebuild_memory_views()
        self._schedule_save()
        self.library_changed.emit()

    def remove_track(self, track_id: str) -> None:
        rec = self._records.pop(track_id, None)
        if rec:
            self._by_path.pop(rec.track.path, None)
            self._remove_from_shard(track_id)

        playlists_touched = False
        for pid, pl in list(self._playlists.items()):
            if track_id in pl.track_ids:
                self._playlists[pid] = replace(
                    pl, track_ids=tuple(i for i in pl.track_ids if i != track_id)
                )
                playlists_touched = True

        self._rebuild_memory_views()
        self._schedule_save(manifest=playlists_touched)
        self.library_changed.emit()
        if playlists_touched:
            self.playlists_changed.emit()

    def create_playlist(self, name: str) -> str:
        pid = f"p_{uuid.uuid4().hex[:12]}"
        self._playlists[pid] = Playlist(pid, name, datetime.now(), ())
        self._schedule_save(manifest=True)
        self.playlists_changed.emit()
        return pid

    def rename_playlist(self, playlist_id: str, name: str) -> None:
        pl = self._playlists.get(playlist_id)
        if not pl:
            return
        self._playlists[playlist_id] = replace(pl, name=name)
        self._schedule_save(manifest=True)
        self.playlists_changed.emit()

    def delete_playlist(self, playlist_id: str) -> None:
        if playlist_id not in self._playlists:
            return
        self._playlists.pop(playlist_id, None)
        self._schedule_save(manifest=True)
        self.playlists_changed.emit()

    def add_to_playlist(self, playlist_id: str, track_ids: list) -> None:
        pl = self._playlists.get(playlist_id)
        if not pl:
            return
        existing = set(pl.track_ids)
        added = [tid for tid in track_ids if tid not in existing]
        if not added:
            return
        self._playlists[playlist_id] = replace(pl, track_ids=tuple(list(pl.track_ids) + added))
        self._schedule_save(manifest=True)
        self.playlists_changed.emit()

    def remove_from_playlist(self, playlist_id: str, track_ids: list) -> None:
        pl = self._playlists.get(playlist_id)
        if not pl:
            return
        remove_set = set(track_ids)
        new_ids = tuple(tid for tid in pl.track_ids if tid not in remove_set)
        self._playlists[playlist_id] = replace(pl, track_ids=new_ids)
        self._schedule_save(manifest=True)
        self.playlists_changed.emit()

    def shutdown(self) -> None:
        self._prober.cancel()
        self._stop_scan_thread()
        self._flush_save()