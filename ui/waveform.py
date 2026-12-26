import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QWidget

from ui.timefmt import fmt_time

RULER_H = 24
EDGE_PX = 6
MIN_SEL = 0.05
MIN_VIEW = 0.25
STEPS = [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600]

BG, RULER_BG, BORDER = QColor("#15181C"), QColor("#1A1D21"), QColor("#2E343B")
WAVE, WAVE_SEL = QColor("#2C9E92"), QColor("#7BF3E3")
ACCENT, AMBER, MUTED = QColor("#2DD4BF"), QColor("#F5A524"), QColor("#9AA3AD")
SEL_FILL, MID_LINE = QColor(45, 212, 191, 38), QColor("#262C33")


class Waveform(QWidget):
    seek_requested = Signal(float)
    selection_changed = Signal(object)
    selection_committed = Signal(object)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(150)
        self.setMouseTracking(True)
        self.peaks = None
        self._peaks_rev = 0
        self.duration = 0.0
        self.loading = False
        self.position = 0.0
        self.sel = None
        self._pending_mark = None
        self.autoscroll = True
        self.view_start, self.view_len = 0.0, 1.0
        self._mode = None
        self._press_x, self._press_t = 0.0, 0.0
        self._cache, self._cache_key = None, None

    def clear(self):
        self.peaks, self.duration, self.loading, self.sel, self.position = None, 0.0, False, None, 0.0
        self._pending_mark = None
        self._peaks_rev += 1
        self.update()

    def set_loading(self):
        self.clear()
        self.loading = True
        self._peaks_rev += 1
        self.update()

    def set_flat(self, duration):
        self.duration = max(0.0, float(duration))
        self.peaks = [(0.0, 0.0)] * 3000 if self.duration > 0 else None
        self.loading = False
        self._pending_mark = None
        self._peaks_rev += 1
        self.view_start, self.view_len = 0.0, max(self.duration, 0.001)
        self.sel, self.position = None, 0.0
        self.update()

    def set_peaks(self, peaks, duration):
        self.peaks, self.duration, self.loading = peaks, float(duration), False
        self._pending_mark = None
        self._peaks_rev += 1
        self.view_start, self.view_len = 0.0, max(self.duration, 0.001)
        self.sel, self.position = None, 0.0
        self.update()

    def update_peaks(self, peaks, duration):
        self.peaks = peaks
        if duration > 0 and self.duration <= 0:
            self.duration = float(duration)
            self.view_start, self.view_len = 0.0, max(self.duration, 0.001)
        self.loading = False
        self._peaks_rev += 1
        self.update()

    def set_selection(self, sel):
        self.sel = sel
        self._pending_mark = None
        self.update()

    def set_position(self, sec):
        self.position = sec
        if self.autoscroll and self.duration and self._mode is None:
            end = self.view_start + self.view_len
            if sec < self.view_start or sec > end:
                self.view_start = sec - 0.05 * self.view_len
                self._clamp_view()
        self.update()

    def _clamp_view(self):
        top = max(self.duration, 0.001)
        self.view_len = min(max(self.view_len, min(MIN_VIEW, top)), top)
        self.view_start = min(max(self.view_start, 0.0), max(0.0, top - self.view_len))

    def zoom_by(self, factor, anchor_x=None):
        if not self.duration:
            return
        ax = self.width() / 2 if anchor_x is None else anchor_x
        anchor_t = self._t_at(ax)
        new_len = min(max(self.view_len * factor, min(MIN_VIEW, self.duration)), self.duration)
        self.view_start = anchor_t - ax / max(1, self.width()) * new_len
        self.view_len = new_len
        self._clamp_view()
        self.update()

    def zoom_fit(self):
        self.view_start, self.view_len = 0.0, max(self.duration, 0.001)
        self.update()

    def zoom_selection(self):
        if self.sel:
            self.view_start, self.view_len = self.sel[0], max(self.sel[1] - self.sel[0], MIN_VIEW)
            self._clamp_view()
            self.update()

    def _t_at(self, x):
        return self.view_start + x / max(1, self.width()) * self.view_len

    def _x_at(self, t):
        return (t - self.view_start) / self.view_len * self.width()

    def _clamp_t(self, t):
        return min(max(t, 0.0), self.duration)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.drawPixmap(0, 0, self._base())
        if not self.peaks or self.duration <= 0:
            return
        w, h = self.width(), self.height()
        p.setRenderHint(QPainter.Antialiasing)
        if self.sel:
            p.setPen(QPen(ACCENT, 2))
            for t in self.sel:
                x = self._x_at(t)
                if -2 <= x <= w + 2:
                    p.drawLine(QPointF(x, RULER_H), QPointF(x, h))
                    p.fillRect(QRectF(x - 3, RULER_H + 1, 6, 14), ACCENT)
        elif self._pending_mark is not None:
            xm = self._x_at(self._pending_mark)
            if -2 <= xm <= w + 2:
                pen = QPen(ACCENT, 2, Qt.DashLine)
                p.setPen(pen)
                p.drawLine(QPointF(xm, RULER_H), QPointF(xm, h))
                p.fillRect(QRectF(xm - 3, RULER_H + 1, 6, 10), ACCENT)
        x = self._x_at(self.position)
        if 0 <= x <= w:
            p.setPen(QPen(AMBER, 2))
            p.drawLine(QPointF(x, RULER_H), QPointF(x, h))
            p.setPen(Qt.NoPen)
            p.setBrush(AMBER)
            p.drawPolygon(QPolygonF([QPointF(x - 6, RULER_H - 9), QPointF(x + 6, RULER_H - 9), QPointF(x, RULER_H + 1)]))

    def _base(self):
        dpr = self.devicePixelRatioF()
        key = (self.width(), self.height(), dpr, self.view_start, self.view_len, self.sel,
               self._peaks_rev, self.loading)
        if key != self._cache_key:
            pm = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
            pm.setDevicePixelRatio(dpr)
            painter = QPainter(pm)
            self._draw_base(painter)
            painter.end()
            self._cache, self._cache_key = pm, key
        return self._cache

    def _draw_base(self, p):
        w, h = self.width(), self.height()
        p.fillRect(QRectF(0, 0, w, h), BG)
        p.fillRect(QRectF(0, 0, w, RULER_H), RULER_BG)
        p.setPen(BORDER)
        p.drawLine(QPointF(0, RULER_H), QPointF(w, RULER_H))

        if not self.peaks or self.duration <= 0:
            p.setPen(MUTED)
            text = "Загрузка формы волны…" if self.loading else "Откройте запись из списка двойным щелчком"
            p.drawText(QRectF(0, RULER_H, w, h - RULER_H), Qt.AlignCenter, text)
            return

        self._draw_ruler(p, w)
        top = RULER_H + 1
        area_h = h - top
        mid, half = top + area_h / 2, area_h / 2 - 6

        if self.sel:
            xa, xb = self._x_at(self.sel[0]), self._x_at(self.sel[1])
            p.fillRect(QRectF(xa, top, xb - xa, area_h), SEL_FILL)
        p.setPen(MID_LINE)
        p.drawLine(QPointF(0, mid), QPointF(w, mid))

        n = len(self.peaks)
        per_px = self.view_len / max(1, w)
        for x in range(w):
            t0 = self.view_start + x * per_px
            i0 = min(int(t0 / self.duration * n), n - 1)
            i1 = max(i0 + 1, int((t0 + per_px) / self.duration * n))
            chunk = self.peaks[i0:i1]
            lo = min(c[0] for c in chunk)
            hi = max(c[1] for c in chunk)
            y1, y2 = mid - hi * half, mid - lo * half
            if y2 - y1 < 1:
                y2 = y1 + 1
            inside = self.sel is not None and self.sel[0] <= t0 <= self.sel[1]
            p.setPen(WAVE_SEL if inside else WAVE)
            p.drawLine(QPointF(x + 0.5, y1), QPointF(x + 0.5, y2))

    def _draw_ruler(self, p, w):
        px_per_s = w / self.view_len
        step = next((s for s in STEPS if s * px_per_s >= 90), STEPS[-1])
        decimals = 0 if step >= 1 else (1 if step >= 0.5 else 2)
        font = QFont(self.font())
        font.setPixelSize(11)
        p.setFont(font)
        t = math.floor(self.view_start / step) * step
        while t <= self.view_start + self.view_len + step:
            x = (t - self.view_start) * px_per_s
            if t >= -1e-9:
                p.setPen(MUTED)
                p.drawLine(QPointF(x, RULER_H - 9), QPointF(x, RULER_H))
                p.drawText(QPointF(x + 4, 14), fmt_time(t, decimals))
            p.setPen(BORDER)
            for k in range(1, 5):
                xm = x + k * step * px_per_s / 5
                p.drawLine(QPointF(xm, RULER_H - 4), QPointF(xm, RULER_H))
            t += step

    def _edge_at(self, x):
        if self.sel:
            for i, t in enumerate(self.sel):
                if abs(self._x_at(t) - x) <= EDGE_PX:
                    return i
        return None

    def mousePressEvent(self, e):
        if not self.duration:
            return
        x, y = e.position().x(), e.position().y()
        self._press_x = x
        self._press_t = self._clamp_t(self._t_at(x))

        if e.button() == Qt.LeftButton:
            if y <= RULER_H:
                self._mode = "ruler"
                self.seek_requested.emit(self._press_t)
                return
            edge = self._edge_at(x)
            if edge is not None:
                self._mode = ("edge", edge)
            else:
                self._mode = "lmb_seek"
                self.seek_requested.emit(self._press_t)
        elif e.button() == Qt.RightButton:
            edge = self._edge_at(x)
            if edge is not None:
                self._mode = ("edge", edge)
            else:
                self._mode = "rclick"

    def mouseMoveEvent(self, e):
        x = e.position().x()
        if self._mode is None:
            self.setCursor(Qt.SizeHorCursor if self._edge_at(x) is not None else Qt.ArrowCursor)
            return
        t = self._clamp_t(self._t_at(x))
        if self._mode in ("ruler", "lmb_seek"):
            self.seek_requested.emit(t)
        elif isinstance(self._mode, tuple):
            a, b = self.sel
            if self._mode[1] == 0:
                a = min(t, b - MIN_SEL)
            else:
                b = max(t, a + MIN_SEL)
            self.sel = (max(0.0, a), min(self.duration, b))
            self.selection_changed.emit(self.sel)
            self.update()
        else:
            if self._mode == "rclick" and abs(x - self._press_x) > 4:
                self._mode = "rselect"
                self._pending_mark = None
            if self._mode == "rselect":
                a, b = sorted((self._press_t, t))
                if b - a >= MIN_SEL:
                    self.sel = (a, b)
                    self.selection_changed.emit(self.sel)
                    self.update()

    def mouseReleaseEvent(self, e):
        if self._mode == "lmb_seek":
            self.seek_requested.emit(self._clamp_t(self._t_at(e.position().x())))
        elif self._mode == "rclick":
            t = self._press_t
            if self.sel is None:
                if self._pending_mark is None:
                    self._pending_mark = t
                else:
                    a, b = sorted((self._pending_mark, t))
                    self._pending_mark = None
                    if b - a >= MIN_SEL:
                        self.sel = (a, b)
                        self.selection_changed.emit(self.sel)
                        self.selection_committed.emit(self.sel)
                self.update()
            else:
                a, b = self.sel
                if abs(t - a) <= abs(t - b):
                    a = min(t, b - MIN_SEL)
                else:
                    b = max(t, a + MIN_SEL)
                self.sel = (max(0.0, a), min(self.duration, b))
                self.selection_changed.emit(self.sel)
                self.selection_committed.emit(self.sel)
                self.update()
        elif self._mode == "rselect" or isinstance(self._mode, tuple):
            self.selection_committed.emit(self.sel)
        self._mode = None

    def wheelEvent(self, e):
        if not self.duration:
            return
        dy = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & Qt.ControlModifier:
            self.zoom_by(0.8 if dy > 0 else 1.25, e.position().x())
        else:
            self.view_start += (-1 if dy > 0 else 1) * self.view_len * 0.15
            self._clamp_view()
            self.update()
        e.accept()