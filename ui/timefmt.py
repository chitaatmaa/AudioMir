import re

_RX = re.compile(r"^\s*(?:(\d+):)?(\d+(?:[.,]\d+)?)\s*$")


def fmt_time(sec: float, decimals: int = 0) -> str:
    sec = max(0.0, float(sec))
    if decimals:
        total = round(sec, decimals)
        minutes = int(total // 60)
        rest = total - minutes * 60
        return f"{minutes:02d}:{rest:0{decimals + 3}.{decimals}f}"
    total = int(sec)
    return f"{total // 60:02d}:{total % 60:02d}"


def parse_time(text: str):
    m = _RX.match(text or "")
    if not m:
        return None
    return int(m.group(1) or 0) * 60 + float(m.group(2).replace(",", "."))
