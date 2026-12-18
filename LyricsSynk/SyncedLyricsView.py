"""SyncedLyricsView.py - karaoke-style synced lyrics view (PySide6).

Stack page for the MusicPlayer window. Reads the shared playback clock in
Widgets (current_time + perf_counter interpolation), so it stays in lockstep
with the Word-Box view without any signal plumbing.

Per-line states: PENDING -> ACTIVE -> DONE. Any number of lines can be ACTIVE at
the same time (background vocals over a lead line, overlapping v1/v2 lines).
Spacing comes from the .elrc text itself: syllable parts are never padded.
"""

from __future__ import annotations

import time
from bisect import bisect_right
from unittest import case

import Widgets as _clock  # shared playback clock
from Widgets import SingerType
from PySide6.QtCore import (
    QAbstractAnimation, QEasingCurve, QEvent, QPointF, QPropertyAnimation,
    QRectF, QSize, Qt, QTimer, QVariantAnimation, Slot,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette
from PySide6.QtWidgets import (
    QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

FRAME_MS = 1000 // 60        # repaint cadence while a page is visible
SCROLL_MS = 260              # active-line scroll animation
USER_SCROLL_HOLD_S = 1.5     # pause auto-scroll this long after manual scrolling
MAX_INTERPOLATION_S = 1.0    # sanity clamp on the extrapolated clock
MIN_POINTS = 12.0            # lyric text is never smaller than this

BG_SCALE = 0.90              # background-voice lines render smaller (italic)
ACTIVE_SCALE = 1.16          # font growth while a line is active
SCALE_ANIM_MS = 170          # grow / shrink animation

PENDING, ACTIVE, DONE = 0, 1, 2

# Finished lines: 255 = full "sung" colour, lower it (e.g. 170) if the page
# ends up looking too loud once a whole verse is behind you.
DONE_ALPHA = 255
IDLE_TEXT_ALPHA = 90         # not-yet-sung words of a pending line
ACTIVE_TEXT_ALPHA = 235      # not-yet-sung words of an active line
IDLE_SUNG_ALPHA = 120        # sung words of a line that is not active

INF = float("inf")


def _scaled_font(base: QFont, factor: float, italic: bool = False) -> QFont:
    f = QFont(base)
    if f.pointSizeF() > 0:
        f.setPointSizeF(max(f.pointSizeF(), MIN_POINTS) * factor)
    else:
        px = f.pixelSize() if f.pixelSize() > 0 else 16
        f.setPixelSize(max(1, int(px * factor)))
    f.setItalic(italic)
    return f


class SyncedLineWidget(QWidget):
    """One lyric line. Paints its words and wipes them left-to-right as they are sung."""

    PAD_V = 7
    PAD_H = 14

    def __init__(self, line, view):
        super().__init__()
        self.line = line
        self.own_end = INF           # filled in by the view (line end, or next line start)
        self._state = PENDING
        self._scale = 1.0
        self._segs = []              # (word_index, x, baseline_y, visible_width, text)
        self._max_rows = 1
        self._w = 0
        self._relaying = False

        self._words = list(line.words)
        self._texts = [
            w.word + (" " if getattr(w, "space_after", False) and not w.word.endswith(" ") else "")
            for w in self._words
        ]
        self._frac = [0.0] * len(self._words)
        self._ends = self._compute_ends()

        # Fonts: one base font, scaled copies cached by size (paint + animation).
        bg = bool(line.singer == SingerType.bg)
        self._base_font = _scaled_font(view.font(), BG_SCALE if bg else 1.0, italic=bg)
        self._base_pt = self._base_font.pointSizeF()
        self._base_px = self._base_font.pixelSize() if self._base_pt <= 0 else 0
        self._fonts = {}
        self._metrics = {}

        _, fm_max = self._font(ACTIVE_SCALE)
        self._row_h = fm_max.height()      # row pitch is fixed at the grown size

        # Advance widths are measured once at scale 1.0 and scaled linearly:
        # cheap enough to re-layout every animation frame without re-measuring.
        fm0 = self._font(1.0)[1]
        self._adv0 = [float(fm0.horizontalAdvance(t)) for t in self._texts]
        self._vis0 = [float(fm0.horizontalAdvance(t.rstrip())) for t in self._texts]

        starts = [w.start_time for w in self._words if w.start_time is not None]
        first = min(starts) if starts else None
        if line.start_time is not None:
            first = line.start_time if first is None else min(first, line.start_time)
        self.first_start = first

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._colors()

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(SCALE_ANIM_MS)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_scale_changed)

        self._relayout()

    # ---------------------------------------------------------------- timing
    def _compute_ends(self):
        """A word without end_time ends where the next timed word starts."""
        ends = [w.end_time for w in self._words]
        for i, w in enumerate(self._words):
            if ends[i] is None and w.start_time is not None:
                nxt = next((x.start_time for x in self._words[i + 1:]
                            if x.start_time is not None), None)
                if nxt is not None and nxt > w.start_time:
                    ends[i] = nxt
        return ends

    def own_end_time(self):
        """This line's end from its own data (word ends and/or line.end_time)."""
        ends = [e for e in self._ends if e is not None]
        if self.line.end_time is not None:
            ends.append(self.line.end_time)
        return max(ends) if ends else None

    def _fraction(self, i, t):
        s = self._words[i].start_time
        if s is None or t <= s:
            return 0.0
        e = self._ends[i]
        if e is None or e <= s or t >= e:
            return 1.0
        return (t - s) / (e - s)

    def update_time(self, t):
        """Recompute the wipe for an ACTIVE line only; idle lines cost nothing."""
        if self._state != ACTIVE:
            return
        dirty = False
        for i in range(len(self._words)):
            f = self._fraction(i, t)
            if abs(f - self._frac[i]) > 0.004:
                self._frac[i] = f
                dirty = True
        if dirty:
            self.update()

    def set_state(self, state):
        """PENDING / ACTIVE / DONE - drives the font growth and the colour rules."""
        if state == self._state:
            return
        self._state = state
        if state == DONE:
            self._frac = [1.0] * len(self._words)
        target = ACTIVE_SCALE if state == ACTIVE else 1.0
        self._anim.stop()
        self._anim.setStartValue(float(self._scale))
        self._anim.setEndValue(float(target))
        self._anim.start()
        self.update()

    def _on_scale_changed(self, value):
        self._scale = float(value)
        self._rebuild_segs()
        self.update()

    # ----------------------------------------------------------------- fonts
    def _font(self, scale):
        key = round(scale * 100)
        font = self._fonts.get(key)
        if font is None:
            font = QFont(self._base_font)
            if self._base_pt > 0:
                font.setPointSizeF(self._base_pt * scale)
            else:
                font.setPixelSize(max(1, int(round(self._base_px * scale))))
            self._fonts[key] = font
            self._metrics[key] = QFontMetrics(font)
        return font, self._metrics[key]

    # ----------------------------------------------------------------- paint
    def _colors(self):
        pal = self.palette()
        txt = pal.color(QPalette.WindowText)
        self._c_pending = QColor(txt); self._c_pending.setAlpha(IDLE_TEXT_ALPHA)
        self._c_active = QColor(txt);  self._c_active.setAlpha(ACTIVE_TEXT_ALPHA)
        sung = pal.color(QPalette.Highlight)
        self._c_sung = QColor(sung)
        self._c_done = QColor(sung);      self._c_done.setAlpha(DONE_ALPHA)
        self._c_sung_dim = QColor(sung);  self._c_sung_dim.setAlpha(IDLE_SUNG_ALPHA)

    def changeEvent(self, event):
        if event.type() == QEvent.PaletteChange:
            self._colors()
            self.update()
        super().changeEvent(event)

    def paintEvent(self, event):
        if not self._segs:
            return
        font, fm = self._font(self._scale)
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setFont(font)

        if self._state == DONE:
            unsung = sung = self._c_done
        elif self._state == ACTIVE:
            unsung, sung = self._c_active, self._c_sung
        else:
            unsung, sung = self._c_pending, self._c_sung_dim

        pad = 2
        for i, x, y, wpx, text in self._segs:
            p.setPen(unsung)
            p.drawText(QPointF(x, y), text)
            if self._state == DONE or wpx <= 0.0:
                continue
            f = self._frac[i]
            if f > 0.0:
                p.save()
                p.setClipRect(QRectF(x, y - fm.ascent() - pad,
                                     wpx * f + pad, self._row_h + 2 * pad))
                p.setPen(sung)
                p.drawText(QPointF(x, y), text)
                p.restore()

    # ---------------------------------------------------------------- layout
    def _align(self):
        match self.line.singer:
            case SingerType.v1:
                return Qt.AlignLeft
            case SingerType.v2:
                return Qt.AlignRight
        return Qt.AlignHCenter        # default + background voice

    def _layout(self, scale):
        """Greedy wrap using cached advances; trailing whitespace never ends a row width."""
        avail = max(40.0, self.width() - 2.0 * self.PAD_H)
        rows, cur, cur_w = [], [], 0.0
        for i, adv in enumerate(self._adv0):
            a = adv * scale
            if cur and cur_w + self._vis0[i] * scale > avail:
                rows.append(cur)
                cur, cur_w = [i], a
            else:
                cur.append(i)
                cur_w += a
        if cur:
            rows.append(cur)
        return rows

    def _rebuild_segs(self):
        scale = self._scale
        rows = self._layout(scale)
        _, fm = self._font(scale)
        row_h = self._row_h
        # Text block is vertically centred on the reserved (grown) height, so
        # growing/shrinking never moves the lines around it.
        y0 = self.PAD_V + max(0, (self._max_rows - len(rows)) // 2) * row_h
        align = self._align()
        width = self.width()
        segs, widest = [], 0.0
        for r, idxs in enumerate(rows):
            row_w = sum(self._adv0[i] for i in idxs) * scale
            last = idxs[-1]
            row_w -= (self._adv0[last] - self._vis0[last]) * scale   # drop trailing spaces
            if align == Qt.AlignLeft:
                x = float(self.PAD_H)
            elif align == Qt.AlignRight:
                x = width - self.PAD_H - row_w
            else:
                x = (width - row_w) / 2.0
            top = y0 + r * row_h
            base = top + (row_h - fm.height()) / 2.0 + fm.ascent()
            for i in idxs:
                segs.append((i, x, base, self._vis0[i] * scale, self._texts[i]))
                x += self._adv0[i] * scale
            widest = max(widest, row_w)
        self._segs = segs
        self._w = widest

    def _relayout(self):
        if self._relaying:
            return
        self._relaying = True
        try:
            max_rows = len(self._layout(ACTIVE_SCALE)) or 1
            h = max_rows * self._row_h + 2 * self.PAD_V
            if max_rows != self._max_rows or self.height() != h:
                self._max_rows = max_rows
                self.setFixedHeight(h)
            self._rebuild_segs()
        finally:
            self._relaying = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout()

    def sizeHint(self):
        return QSize(int(self._w) + 2 * self.PAD_H, self.height())

    def minimumSizeHint(self):
        return QSize(0, self.height())


class SyncedLyricsView(QWidget):
    """Scrollable karaoke view. Put it on a QStackedWidget page and call set_lyrics()."""

    def __init__(self, parent=None, rate_provider=None):
        super().__init__(parent)
        self._rate = rate_provider or (lambda: 1.0)
        self._playing = False
        self.lyrics = None
        self._line_widgets = []      # file order (display order)
        self._timed = []             # [(start, end, widget)] sorted by start
        self._starts = []
        self._active = set()         # indices into _timed
        self._cursor = -1
        self._prev_t = -1.0
        self._last_t = -1
        self._hold_until = 0.0
        self._block_hold = False
        self._build_ui()

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------ ui
    def _build_ui(self):
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFocusPolicy(Qt.NoFocus)
        self.setFocusPolicy(Qt.NoFocus)   # never steal arrows/letters from keyPressEvent

        self._container = QWidget()
        self._vbox = QVBoxLayout(self._container)
        self._vbox.setContentsMargins(18, 0, 18, 0)
        self._vbox.setSpacing(6)

        self._top_spacer = QWidget(self._container)
        self._bottom_spacer = QWidget(self._container)
        for sp in (self._top_spacer, self._bottom_spacer):
            sp.setFixedHeight(0)

        self._hint = QLabel("No synced lyrics yet - add timings in the Editor tab.")
        self._hint.setAlignment(Qt.AlignCenter)
        self._hint.setForegroundRole(QPalette.PlaceholderText)
        self._hint.setWordWrap(True)

        self._vbox.addWidget(self._top_spacer)
        self._vbox.addWidget(self._hint)
        self._vbox.addWidget(self._bottom_spacer)
        self._scroll.setWidget(self._container)

        sb = self._scroll.verticalScrollBar()
        self._anim = QPropertyAnimation(sb, b"value", self)
        self._anim.setDuration(SCROLL_MS)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        sb.valueChanged.connect(self._on_scroll)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)

    # ----------------------------------------------------------------- data
    def set_lyrics(self, lyrics):
        self._anim.stop()
        self._hold_until = 0.0
        for lw in self._line_widgets:
            self._vbox.removeWidget(lw)
            lw.deleteLater()
        self._line_widgets = []
        self._timed = []
        self._starts = []
        self._active.clear()
        self._cursor = -1
        self._prev_t = -1.0
        self._last_t = -1
        self.lyrics = lyrics

        if lyrics is not None:
            for line in lyrics.lines:
                if not line.words:
                    continue
                lw = SyncedLineWidget(line, self)
                self._vbox.insertWidget(self._vbox.count() - 1, lw)  # before bottom spacer
                self._line_widgets.append(lw)

        # Line ends, resolved in file order: own timing data, else next line's start.
        timed = [lw for lw in self._line_widgets if lw.first_start is not None]
        for k, lw in enumerate(timed):
            end = lw.own_end_time()
            if end is None:
                end = next((o.first_start for o in timed[k + 1:]), None)
            lw.own_end = INF if end is None else float(end)

        timed.sort(key=lambda lw: lw.first_start)        # chronological for bisect
        self._timed = [(float(lw.first_start), lw.own_end, lw) for lw in timed]
        self._starts = [s for s, _, _ in self._timed]

        self._hint.setVisible(not self._timed)
        QTimer.singleShot(0, lambda: self._apply_time(self._now(), force=True))

    # ------------------------------------------------------------ time feed
    def _now(self) -> float:
        base = float(_clock.current_time)
        if not self._playing:
            return base
        elapsed = time.perf_counter() - _clock.last_event_clock
        if elapsed > MAX_INTERPOLATION_S:
            return base
        try:
            rate = float(self._rate()) or 1.0
        except Exception:
            rate = 1.0
        return base + elapsed * 1000.0 * rate

    @Slot(bool)
    def set_playing(self, playing):
        self._playing = bool(playing)
        self._apply_time(self._now())

    @Slot(int)
    def sync_to(self, ms):
        """Hard jump (seek/scrub): also moves the shared clock for the other views."""
        _clock.set_current_time(int(ms))
        self._apply_time(float(ms), force=True)

    def _tick(self):
        t = self._now()
        if int(t) == self._last_t:
            return
        self._apply_time(t)

    # ------------------------------------------------------- active-line set
    def _apply_time(self, t, force=False):
        self._last_t = int(t)
        if not self._timed:
            return
        if force or t < self._prev_t - 30.0:
            self._rebuild_states(t)
            if self._cursor >= 0:
                self._follow(self._timed[self._cursor][2], animate=False, force=True)
        else:
            previous = self._cursor
            self._advance(t)
            if self._cursor != previous and self._cursor >= 0:
                self._follow(self._timed[self._cursor][2])
        self._prev_t = t

    def _rebuild_states(self, t):
        """Full pass: used on seeks and on the first frame after set_lyrics()."""
        self._active.clear()
        for i, (start, end, lw) in enumerate(self._timed):
            if start <= t < end:
                self._active.add(i)
                lw.set_state(ACTIVE)
                lw.update_time(t)
            elif t >= end:
                lw.set_state(DONE)
            else:
                lw.set_state(PENDING)
        self._cursor = bisect_right(self._starts, t) - 1

    def _advance(self, t):
        """Incremental pass for normal playback: enter lines, retire finished ones."""
        n = len(self._timed)
        while self._cursor + 1 < n and self._timed[self._cursor + 1][0] <= t:
            self._cursor += 1
            self._active.add(self._cursor)
        for i in [i for i in self._active if t >= self._timed[i][1]]:
            self._active.discard(i)
            self._timed[i][2].set_state(DONE)
        for i in self._active:
            lw = self._timed[i][2]
            lw.set_state(ACTIVE)
            lw.update_time(t)

    # ---------------------------------------------------------------- scroll
    def _follow(self, lw, animate=True, force=False):
        if not force and time.perf_counter() < self._hold_until:
            return
        sb = self._scroll.verticalScrollBar()
        target = lw.y() + lw.height() // 2 - self._scroll.viewport().height() // 2
        target = max(sb.minimum(), min(sb.maximum(), target))
        if abs(target - sb.value()) <= 1:
            return
        if not animate:
            self._block_hold = True
            sb.setValue(target)
            self._block_hold = False
            return
        self._anim.stop()
        self._anim.setStartValue(sb.value())
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_scroll(self, value):
        if self._block_hold or self._anim.state() == QAbstractAnimation.Running:
            return
        self._hold_until = time.perf_counter() + USER_SCROLL_HOLD_S

    # --------------------------------------------------------------- events
    def resizeEvent(self, event):
        super().resizeEvent(event)
        half = max(0, self._scroll.viewport().height() // 2)
        if half != self._top_spacer.height():
            self._top_spacer.setFixedHeight(half)
            self._bottom_spacer.setFixedHeight(half)
            QTimer.singleShot(0, self._recenter)

    def _recenter(self):
        if 0 <= self._cursor < len(self._timed):
            self._follow(self._timed[self._cursor][2], animate=False, force=True)

    def showEvent(self, event):
        super().showEvent(event)
        self._last_t = -1
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()          # nothing to animate while the page is hidden
        super().hideEvent(event)
