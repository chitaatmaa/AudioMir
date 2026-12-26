from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    import mutagen
    from mutagen.easyid3 import EasyID3
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

SUPPORTED_EXTENSIONS = {".mp3", ".wav", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wma"}

_MPEG_SAMPLERATES = {
    3: (44100, 48000, 32000),  # MPEG 1
    2: (22050, 24000, 16000),  # MPEG 2
    0: (11025, 12000, 8000),   # MPEG 2.5
}

_MPEG_BITRATES = {
    (3, 1): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (3, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (3, 3): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 1): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 3): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}


@dataclass(frozen=True)
class AudioMetadata:
    title: str
    artist: str
    album: str
    duration: float
    format: str
    sample_rate: int
    channels: int
    modified: datetime
    mtime_ns: int
    size: int


def is_supported_audio(path: str) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS


def fix_tag_encoding(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\x00", "").strip()
    if not text:
        return ""

    # 1. Битый UTF-16 с перепутанными байтами (например, ⌄㜄㴄... -> Узники...)
    cyr_swapped = sum(1 for c in text if (ord(c) & 0xFF) == 0x04 and (ord(c) >> 8) <= 0x5F)
    ascii_swapped = sum(1 for c in text if (ord(c) & 0xFF) == 0x00 and 0x20 <= (ord(c) >> 8) <= 0x7E)
    if cyr_swapped >= 2 and (cyr_swapped + ascii_swapped) >= len(text) * 0.65:
        swapped = []
        for c in text:
            code = ord(c)
            lo, hi = code & 0xFF, code >> 8
            if (lo == 0x04 and hi <= 0x5F) or (lo == 0x00 and 0x20 <= hi <= 0x7E):
                swapped.append(chr((lo << 8) | hi))
            else:
                swapped.append(c)
        return "".join(swapped).strip()

    # 2. UTF-8 или CP1251, прочитанный как Latin-1 (ID3v1 и старые теги)
    if any(0x80 <= ord(c) <= 0xFF for c in text) and all(ord(c) <= 0xFF for c in text):
        raw = text.encode("latin-1", errors="ignore")
        try:
            decoded_utf8 = raw.decode("utf-8")
            if decoded_utf8 != text:
                return decoded_utf8.strip()
        except UnicodeDecodeError:
            pass
        hi_count = sum(1 for c in text if 0xC0 <= ord(c) <= 0xFF)
        ascii_letters = sum(1 for c in text if 0x41 <= ord(c) <= 0x7A)
        if hi_count >= 3 and hi_count >= ascii_letters:
            return raw.decode("cp1251", errors="replace").strip()

    return text


def read_audio_metadata(path: str, stat_result: os.stat_result | None = None) -> AudioMetadata:
    if stat_result is None:
        stat_result = os.stat(path)

    if stat_result.st_size <= 0:
        raise ValueError("Пустой файл")

    ext = Path(path).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"Неподдерживаемый формат: {ext or 'без расширения'}")

    stem = Path(path).stem or Path(path).name
    modified = datetime.fromtimestamp(stat_result.st_mtime)

    if HAS_MUTAGEN:
        for easy in (True, False):
            try:
                return _read_with_mutagen(path, ext, stem, modified, stat_result, easy=easy)
            except Exception:
                pass

    for reader in (_read_wav_pure, _read_flac_pure, _read_mp3_pure):
        try:
            title, artist, album, duration, sample_rate, channels = reader(path, stat_result.st_size)
            if duration > 0 and sample_rate > 0 and channels > 0:
                return AudioMetadata(
                    title=title or stem,
                    artist=artist or "Неизвестный автор",
                    album=album or "—",
                    duration=float(duration),
                    format=ext[1:].upper(),
                    sample_rate=int(sample_rate),
                    channels=int(channels),
                    modified=modified,
                    mtime_ns=stat_result.st_mtime_ns,
                    size=stat_result.st_size,
                )
        except Exception:
            pass

    ff_meta = _read_with_ffprobe(path, ext, stem, modified, stat_result)
    if ff_meta is not None:
        return ff_meta

    raise ValueError(f"Требуется проба через QtMultimedia: {path}")


def _first_tag(tags, keys: tuple[str, ...]) -> str:
    if not tags:
        return ""
    for k in keys:
        try:
            val = tags.get(k)
        except Exception:
            val = None
        if not val:
            continue
        raw = val[0] if isinstance(val, (list, tuple)) else val
        if hasattr(raw, "text"):
            raw = raw.text[0] if isinstance(raw.text, (list, tuple)) and raw.text else raw.text
        text = fix_tag_encoding(str(raw))
        if text:
            return text
    return ""


def _read_with_mutagen(
    path: str, ext: str, stem: str, modified: datetime, st: os.stat_result, easy: bool
) -> AudioMetadata:
    audio = mutagen.File(path, easy=easy)
    if audio is None or audio.info is None:
        raise ValueError("Не удалось распознать аудиофайл")

    duration = float(getattr(audio.info, "length", 0.0) or 0.0)
    sample_rate = int(getattr(audio.info, "sample_rate", 0) or 44100)
    channels = int(getattr(audio.info, "channels", 0) or 2)
    if duration <= 0:
        raise ValueError("Нулевая длительность аудиофайла")

    tags = audio.tags
    if ext == ".mp3" and tags is None:
        try:
            tags = EasyID3(path)
        except Exception:
            tags = None

    title = _first_tag(tags, ("title", "TIT2", "\xa9nam", "Title", "INAM"))
    artist = _first_tag(tags, ("artist", "albumartist", "TPE1", "TPE2", "\xa9ART", "Author", "IART"))
    album = _first_tag(tags, ("album", "TALB", "\xa9alb", "WM/AlbumTitle", "IPRD"))

    return AudioMetadata(
        title=title or stem,
        artist=artist or "Неизвестный автор",
        album=album or "—",
        duration=duration,
        format=ext[1:].upper(),
        sample_rate=sample_rate,
        channels=channels,
        modified=modified,
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
    )


def _read_with_ffprobe(
    path: str, ext: str, stem: str, modified: datetime, st: os.stat_result
) -> AudioMetadata | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "quiet",
                "-print_format", "json",
                "-show_format", "-show_streams",
                path,
            ],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        info = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except Exception:
        return None

    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio_stream is None:
        return None

    duration = float(fmt.get("duration") or audio_stream.get("duration") or 0.0)
    sample_rate = int(audio_stream.get("sample_rate") or 44100)
    channels = int(audio_stream.get("channels") or 2)
    if duration <= 0:
        return None

    tags = {}
    for src in (audio_stream.get("tags") or {}, fmt.get("tags") or {}):
        for k, v in src.items():
            tags[str(k).lower()] = v

    return AudioMetadata(
        title=fix_tag_encoding(str(tags.get("title") or "")) or stem,
        artist=fix_tag_encoding(str(tags.get("artist") or tags.get("album_artist") or "")) or "Неизвестный автор",
        album=fix_tag_encoding(str(tags.get("album") or "")) or "—",
        duration=duration,
        format=ext[1:].upper(),
        sample_rate=sample_rate,
        channels=channels,
        modified=modified,
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
    )


def _read_wav_pure(path: str, file_size: int) -> tuple[str, str, str, float, int, int]:
    with open(path, "rb") as f:
        header = f.read(12)
        if len(header) < 12:
            raise ValueError("Не WAV")
        riff, _, wave_id = struct.unpack("<4sI4s", header)
        if riff != b"RIFF" or wave_id != b"WAVE":
            raise ValueError("Не WAV")

        channels = sample_rate = byte_rate = bits_per_sample = data_size = 0
        title = artist = album = ""

        while f.tell() + 8 <= file_size:
            chunk_hdr = f.read(8)
            if len(chunk_hdr) < 8:
                break
            chunk_id, chunk_size = struct.unpack("<4sI", chunk_hdr)
            chunk_start = f.tell()

            if chunk_id == b"fmt " and chunk_size >= 16:
                fmt = f.read(min(chunk_size, 40))
                if len(fmt) < 16:
                    raise ValueError("Повреждённый fmt-блок WAV")
                _, channels, sample_rate, byte_rate, _, bits_per_sample = struct.unpack("<HHIIHH", fmt[:16])
            elif chunk_id == b"data":
                data_size = min(chunk_size, max(0, file_size - chunk_start))
            elif chunk_id == b"LIST" and chunk_size >= 4:
                if f.read(4) == b"INFO":
                    end_pos = min(file_size, chunk_start + chunk_size)
                    while f.tell() + 8 <= end_pos:
                        sub_hdr = f.read(8)
                        if len(sub_hdr) < 8:
                            break
                        sub_id, sub_sz = struct.unpack("<4sI", sub_hdr)
                        raw = f.read(min(sub_sz, end_pos - f.tell()))
                        text = fix_tag_encoding(raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace"))
                        if sub_id == b"INAM" and text:
                            title = text
                        elif sub_id == b"IART" and text:
                            artist = text
                        elif sub_id == b"IPRD" and text:
                            album = text
                        if sub_sz & 1:
                            f.seek(1, os.SEEK_CUR)

            next_pos = chunk_start + chunk_size + (chunk_size & 1)
            if next_pos <= chunk_start or next_pos > file_size:
                break
            f.seek(next_pos)

    if channels <= 0 or sample_rate <= 0 or data_size <= 0:
        raise ValueError("Некорректный WAV")

    if byte_rate > 0:
        duration = data_size / byte_rate
    elif bits_per_sample > 0:
        duration = data_size / (sample_rate * channels * (bits_per_sample / 8))
    else:
        raise ValueError("Невозможно вычислить длительность WAV")

    return title, artist, album, duration, sample_rate, channels


def _read_flac_pure(path: str, file_size: int) -> tuple[str, str, str, float, int, int]:
    with open(path, "rb") as f:
        head = f.read(min(file_size, 4 * 1024 * 1024))
    idx = head.find(b"fLaC")
    if idx < 0 or idx + 42 > len(head):
        raise ValueError("Не FLAC")

    pos = idx + 4
    sample_rate = channels = total_samples = 0
    title = artist = album = ""

    while pos + 4 <= len(head):
        hdr = head[pos]
        is_last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(head[pos + 1:pos + 4], "big")
        pos += 4
        block = head[pos:pos + blen]
        pos += blen

        if btype == 0 and len(block) >= 18:
            val = int.from_bytes(block[10:18], "big")
            sample_rate = (val >> 44) & 0xFFFFF
            channels = ((val >> 41) & 0x07) + 1
            total_samples = val & 0xFFFFFFFFF
        elif btype == 4 and len(block) >= 8:
            try:
                vlen = struct.unpack("<I", block[:4])[0]
                vp = 4 + vlen
                if vp + 4 <= len(block):
                    count = struct.unpack("<I", block[vp:vp + 4])[0]
                    vp += 4
                    for _ in range(min(count, 256)):
                        if vp + 4 > len(block):
                            break
                        clen = struct.unpack("<I", block[vp:vp + 4])[0]
                        vp += 4
                        comment = block[vp:vp + clen].decode("utf-8", errors="replace")
                        vp += clen
                        if "=" in comment:
                            k, v = comment.split("=", 1)
                            kl = k.strip().lower()
                            v = fix_tag_encoding(v)
                            if kl == "title" and v and not title:
                                title = v
                            elif kl in ("artist", "albumartist") and v and not artist:
                                artist = v
                            elif kl == "album" and v and not album:
                                album = v
            except Exception:
                pass
        if is_last:
            break

    if sample_rate <= 0 or channels <= 0 or total_samples <= 0:
        raise ValueError("Некорректный FLAC STREAMINFO")

    return title, artist, album, total_samples / sample_rate, sample_rate, channels


def _decode_id3_text(payload: bytes) -> str:
    if not payload:
        return ""
    enc = payload[0]
    raw = payload[1:]
    try:
        if enc == 0:
            text = raw.decode("latin-1", errors="replace")
        elif enc == 1:
            if raw.startswith(b"\xff\xfe"):
                text = raw[2:].decode("utf-16-le", errors="replace")
            elif raw.startswith(b"\xfe\xff"):
                text = raw[2:].decode("utf-16-be", errors="replace")
            else:
                text = raw.decode("utf-16-le", errors="replace")
        elif enc == 2:
            text = raw.decode("utf-16-be", errors="replace")
        else:
            text = raw.decode("utf-8", errors="replace")
    except Exception:
        text = raw.decode("latin-1", errors="replace")
    return fix_tag_encoding(text)


def _parse_id3v2(f, file_size: int) -> tuple[int, str, str, str]:
    f.seek(0)
    hdr = f.read(10)
    if len(hdr) < 10 or hdr[:3] != b"ID3":
        return 0, "", "", ""

    ver_major = hdr[3]
    flags = hdr[5]
    tag_size = (
        ((hdr[6] & 0x7F) << 21)
        | ((hdr[7] & 0x7F) << 14)
        | ((hdr[8] & 0x7F) << 7)
        | (hdr[9] & 0x7F)
    )
    tag_end = min(file_size, 10 + tag_size + (10 if (flags & 0x10) else 0))

    title = artist = album = ""
    if ver_major in (2, 3, 4):
        raw_tag = f.read(min(tag_size, 1024 * 1024, max(0, file_size - 10)))
        pos = 0
        if ver_major in (3, 4) and (flags & 0x40) and len(raw_tag) >= 4:
            ext_sz = struct.unpack(">I", raw_tag[:4])[0]
            pos += ext_sz if ver_major == 3 else (
                ((raw_tag[0] & 0x7F) << 21)
                | ((raw_tag[1] & 0x7F) << 14)
                | ((raw_tag[2] & 0x7F) << 7)
                | (raw_tag[3] & 0x7F)
            )

        while pos < len(raw_tag):
            if ver_major == 2:
                if pos + 6 > len(raw_tag):
                    break
                fid = raw_tag[pos:pos + 3]
                if fid == b"\x00\x00\x00":
                    break
                fsz = (raw_tag[pos + 3] << 16) | (raw_tag[pos + 4] << 8) | raw_tag[pos + 5]
                pos += 6
                val = _decode_id3_text(raw_tag[pos:pos + fsz]) if fsz > 0 else ""
                if fid == b"TT2" and val:
                    title = val
                elif fid == b"TP1" and val:
                    artist = val
                elif fid == b"TAL" and val:
                    album = val
                pos += fsz
            else:
                if pos + 10 > len(raw_tag):
                    break
                fid = raw_tag[pos:pos + 4]
                if fid == b"\x00\x00\x00\x00":
                    break
                if ver_major == 4:
                    fsz = (
                        ((raw_tag[pos + 4] & 0x7F) << 21)
                        | ((raw_tag[pos + 5] & 0x7F) << 14)
                        | ((raw_tag[pos + 6] & 0x7F) << 7)
                        | (raw_tag[pos + 7] & 0x7F)
                    )
                else:
                    fsz = struct.unpack(">I", raw_tag[pos + 4:pos + 8])[0]
                pos += 10
                if fsz <= 0 or pos + fsz > len(raw_tag):
                    break
                if fid in (b"TIT2", b"TPE1", b"TALB"):
                    val = _decode_id3_text(raw_tag[pos:pos + fsz])
                    if fid == b"TIT2" and val:
                        title = val
                    elif fid == b"TPE1" and val:
                        artist = val
                    elif fid == b"TALB" and val:
                        album = val
                pos += fsz

    return tag_end, title, artist, album


def _parse_mpeg_header(b0: int, b1: int, b2: int, b3: int):
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    ver = (b1 >> 3) & 0x03
    layer_bits = (b1 >> 1) & 0x03
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    padding = (b2 >> 1) & 0x01
    ch_mode = (b3 >> 6) & 0x03

    if ver == 1 or layer_bits == 0 or br_idx in (0, 15) or sr_idx == 3:
        return None

    layer = 4 - layer_bits
    ver_group = 3 if ver == 3 else 2
    bitrate_kbps = _MPEG_BITRATES[(ver_group, layer)][br_idx]
    sample_rate = _MPEG_SAMPLERATES[ver][sr_idx]
    channels = 1 if ch_mode == 3 else 2

    if layer == 1:
        samples = 384
        frame_size = (12 * bitrate_kbps * 1000 // sample_rate + padding) * 4
    elif layer == 2:
        samples = 1152
        frame_size = 144 * bitrate_kbps * 1000 // sample_rate + padding
    else:
        samples = 1152 if ver == 3 else 576
        coeff = 144 if ver == 3 else 72
        frame_size = coeff * bitrate_kbps * 1000 // sample_rate + padding

    if frame_size < 4:
        return None
    return ver, layer, bitrate_kbps, sample_rate, channels, samples, frame_size


def _read_mp3_pure(path: str, file_size: int) -> tuple[str, str, str, float, int, int]:
    with open(path, "rb") as f:
        id3v2_end, title, artist, album = _parse_id3v2(f, file_size)

        has_id3v1 = False
        if file_size >= 128:
            f.seek(file_size - 128)
            v1 = f.read(128)
            if len(v1) == 128 and v1[:3] == b"TAG":
                has_id3v1 = True
                if not title:
                    title = fix_tag_encoding(v1[3:33].split(b"\x00", 1)[0].decode("latin-1", errors="replace"))
                if not artist:
                    artist = fix_tag_encoding(v1[33:63].split(b"\x00", 1)[0].decode("latin-1", errors="replace"))
                if not album:
                    album = fix_tag_encoding(v1[63:93].split(b"\x00", 1)[0].decode("latin-1", errors="replace"))

        f.seek(id3v2_end)
        buf = f.read(min(8 * 1024 * 1024, max(0, file_size - id3v2_end)))

        parsed = None
        frame_offset = -1
        for i in range(len(buf) - 4):
            if buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
                continue
            info = _parse_mpeg_header(buf[i], buf[i + 1], buf[i + 2], buf[i + 3])
            if info is None:
                continue
            nxt = i + info[6]
            if nxt + 4 <= len(buf):
                info2 = _parse_mpeg_header(buf[nxt], buf[nxt + 1], buf[nxt + 2], buf[nxt + 3])
                if info2 is not None and info2[3] == info[3]:
                    parsed = info
                    frame_offset = i
                    break

        if parsed is None:
            raise ValueError("Не найдены валидные MPEG-фреймы MP3")

        ver, _layer, bitrate_kbps, sample_rate, channels, samples, _frame_size = parsed
        frame_data = buf[frame_offset:frame_offset + 256]

        duration = 0.0
        xing_off = (36 if channels == 2 else 21) if ver == 3 else (21 if channels == 2 else 13)
        if len(frame_data) >= xing_off + 12 and frame_data[xing_off:xing_off + 4] in (b"Xing", b"Info"):
            xflags = struct.unpack(">I", frame_data[xing_off + 4:xing_off + 8])[0]
            if xflags & 0x01:
                num_frames = struct.unpack(">I", frame_data[xing_off + 8:xing_off + 12])[0]
                if num_frames > 0:
                    duration = num_frames * samples / sample_rate
        elif len(frame_data) >= 54 and frame_data[36:40] == b"VBRI":
            num_frames = struct.unpack(">I", frame_data[50:54])[0]
            if num_frames > 0:
                duration = num_frames * samples / sample_rate

        if duration <= 0.0:
            audio_bytes = max(0, file_size - (id3v2_end + frame_offset) - (128 if has_id3v1 else 0))
            duration = (audio_bytes * 8) / (bitrate_kbps * 1000)

    return title, artist, album, duration, sample_rate, channels