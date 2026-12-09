from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from core.models import Track

_NUM_SPLIT_RX = re.compile(r"(\d+)")


def natural_sort_key(text: str) -> tuple:
    """Ключ естественной сортировки: без учёта регистра, числа сравниваются как числа."""
    parts = _NUM_SPLIT_RX.split((text or "").casefold())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)


SORT_FIELDS = {
    "title": lambda t: natural_sort_key(t.title),
    "artist": lambda t: natural_sort_key(t.artist),
    "album": lambda t: natural_sort_key(t.album),
    "duration": lambda t: t.duration,
    "filename": lambda t: natural_sort_key(t.filename),
    "modified": lambda t: t.modified.timestamp(),
    "folder": lambda t: natural_sort_key(t.folder),
    "format": lambda t: t.format.casefold(),
    "sample_rate": lambda t: t.sample_rate,
}


def sort_tracks(
    tracks: Iterable[Track],
    sort_by: str = "title",
    descending: bool = False,
) -> list[Track]:
    """Сортировка треков (Timsort) с естественным порядком строк и детерминированным тай-брейкером."""
    primary = SORT_FIELDS.get(sort_by, SORT_FIELDS["title"])
    return sorted(
        tracks,
        key=lambda t: (primary(t), natural_sort_key(t.title), t.path.casefold()),
        reverse=descending,
    )


@dataclass(frozen=True)
class TrackFilterCriteria:
    text: str = ""
    folder: str | None = None
    include_subfolders: bool = False
    track_ids: tuple[str, ...] | None = None
    preserve_id_order: bool = False
    formats: frozenset[str] | None = None
    min_duration: float | None = None
    max_duration: float | None = None


class SearchIndex:
    """Быстрый предрасчитанный индекс для многократной фильтрации без повторного форматирования строк."""

    def __init__(self):
        self._blobs: dict[str, str] = {}

    def rebuild(self, tracks: Iterable[Track]) -> None:
        self._blobs = {
            t.id: f"{t.title}\n{t.artist}\n{t.album}\n{t.filename}".casefold()
            for t in tracks
        }

    def update(self, track: Track) -> None:
        self._blobs[track.id] = f"{track.title}\n{track.artist}\n{track.album}\n{track.filename}".casefold()

    def remove(self, track_id: str) -> None:
        self._blobs.pop(track_id, None)

    def matches(self, track: Track, tokens: list[str]) -> bool:
        if not tokens:
            return True
        blob = self._blobs.get(track.id)
        if blob is None:
            blob = f"{track.title}\n{track.artist}\n{track.album}\n{track.filename}".casefold()
        return all(tok in blob for tok in tokens)


def filter_tracks(
    tracks: Iterable[Track],
    criteria: TrackFilterCriteria,
    index: SearchIndex | None = None,
) -> list[Track]:
    """Фильтрация треков по области (папка/плейлист), формату, длительности и поисковым токенам."""
    tokens = [tok for tok in criteria.text.strip().casefold().split() if tok]
    id_set = set(criteria.track_ids) if criteria.track_ids is not None else None
    folder_prefix = (
        criteria.folder.rstrip("/") + "/"
        if criteria.folder and criteria.include_subfolders
        else None
    )

    result: list[Track] = []
    for t in tracks:
        if id_set is not None and t.id not in id_set:
            continue
        if criteria.folder is not None:
            if criteria.include_subfolders:
                if t.folder != criteria.folder and not t.folder.startswith(folder_prefix):
                    continue
            elif t.folder != criteria.folder:
                continue
        if criteria.formats and t.format.upper() not in criteria.formats:
            continue
        if criteria.min_duration is not None and t.duration < criteria.min_duration:
            continue
        if criteria.max_duration is not None and t.duration > criteria.max_duration:
            continue
        if tokens:
            if index is not None:
                if not index.matches(t, tokens):
                    continue
            else:
                blob = f"{t.title}\n{t.artist}\n{t.album}\n{t.filename}".casefold()
                if not all(tok in blob for tok in tokens):
                    continue
        result.append(t)

    if criteria.preserve_id_order and criteria.track_ids is not None:
        pos = {tid: i for i, tid in enumerate(criteria.track_ids)}
        result.sort(key=lambda t: pos.get(t.id, len(pos)))

    return result