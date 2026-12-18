from bisect import bisect_right
import time

from PySide6.QtCore import Qt, QRectF, QTimer, QRegularExpression, Signal, Slot
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPalette, QPen,
    QSyntaxHighlighter, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import QAbstractScrollArea, QPlainTextEdit, QVBoxLayout, QWidget

from LyricsClasses import SingerType, format_time

# Shared playback clock (read by WordBoxesView and SyncedLyricsView)
current_time = 0
last_event_clock = 0.0

FRAME_MS = 1000 // 60          # 60 FPS playback highlight cadence
MAX_INTERPOLATION_S = 1.0      # clamp extrapolated playback time
USER_SCROLL_HOLD_S = 1.5       # pause auto-scroll after manual scrolling


def get_current_time():
    return current_time


def set_current_time(new_time):
    global current_time, last_event_clock
    current_time = new_time
    last_event_clock = time.perf_counter()


class LyricsHighlighter(QSyntaxHighlighter):
    """Syntax colouring for .elrc lines in the Editor tab."""

    PREFIX = QRegularExpression(
        r"^\s*(?P<time>\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])"
        r"(?P<singer>\s*(?:v[1-9]|bg)\s*:)?"
    )
    BG_OPEN = QRegularExpression(r"^\s*(?P<bg>\[bg:)", QRegularExpression.CaseInsensitiveOption)
    TAG = QRegularExpression(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")
    BRACKET = QRegularExpression(r"[<\[]")

    def __init__(self, document):
        super().__init__(document)
        self.f_time = self._fmt("#6c99bb", bold=True)
        self.f_singer = self._fmt("#d197d9", bold=True)
        self.f_tag = self._fmt("#4f8f4f")
        self.f_bad = self._fmt("#cc5555", bold=True, underline=True)
        self._valid: list[tuple[int, int]] = []

    @staticmethod
    def _fmt(color: str, *, bold=False, underline=False) -> QTextCharFormat:
        f = QTextCharFormat()
        f.setForeground(QColor(color))
        if bold:
            f.setFontWeight(QFont.Weight.Bold)
        if underline:
            f.setFontUnderline(True)
        return f

    def highlightBlock(self, text: str) -> None:
        self._valid.clear()

        m = self.PREFIX.match(text)
        if m.hasMatch():
            self._paint(m, "time", self.f_time)
            self._paint(m, "singer", self.f_singer)
        else:
            bg = self.BG_OPEN.match(text)
            if bg.hasMatch():
                self._paint(bg, "bg", self.f_singer)

        it = self.TAG.globalMatch(text)
        while it.hasNext():
            hit = it.next()
            s, n = hit.capturedStart(), hit.capturedLength()
            self.setFormat(s, n, self.f_tag)
            self._valid.append((s, s + n))

        it = self.BRACKET.globalMatch(text)
        while it.hasNext():
            pos = it.next().capturedStart()
            if not any(s <= pos < e for s, e in self._valid):
                self.setFormat(pos, 1, self.f_bad)

    def _paint(self, m, name: str, fmt: QTextCharFormat) -> None:
        s = m.capturedStart(name)
        if s < 0:
            return
        n = m.capturedLength(name)
        if n:
            self.setFormat(s, n, fmt)
            self._valid.append((s, s + n))


class WordBoxesView(QAbstractScrollArea):
    """Virtualised, custom-painted word-box view.

    Draws only the lyric lines currently visible in the viewport using QPainter,
    avoiding allocating one QPushButton per word.
    """

    word_clicked = Signal(int, int)   # (line_idx, word_idx)

    BOX_H = 54
    MIN_BOX_W = 94
    GAP_X = 10
    GAP_Y = 10
    PAD = 14
    CORNER_R = 10

    def __init__(self, lyrics=None, parent=None, rate_provider=None):
        super().__init__(parent)
        self._rate = rate_provider or (lambda: 1.0)
        self.lyrics = lyrics
        self.current_line = 0
        self.current_word = 0
        self._active_words: set[tuple[int, int]] = set()
        self._hover: tuple[int, int] | None = None
        self._playing = False
        self._hold_until = 0.0
        self._programmatic_scroll = False

        # Virtual layout cache (document coordinates)
        self._line_rects: list[list[QRectF]] = []
        self._line_tops: list[float] = []
        self._line_bottoms: list[float] = []
        self._total_h = 0
        self._total_w = 0

        # Cached sorted timed-word index for O(log n) playback lookup
        self._timed: list[tuple[float, float, int, int]] = []
        self._starts: list[float] = []
        self._timed_dirty = True
        self._last_t = -1

        # Fonts & reusable pens/brushes
        self._word_font = QFont(self.font())
        self._word_font.setPixelSize(14)
        self._bg_word_font = QFont(self._word_font)
        self._bg_word_font.setItalic(True)
        self._time_font = QFont(self.font())
        self._time_font.setPixelSize(10)

        self._pen_normal = QPen(QColor("#555555"), 2)
        self._pen_hover = QPen(QColor("#888888"), 2)
        self._pen_bg = QPen(QColor("#665a80"), 2)
        self._pen_selected = QPen(QColor("#1e90ff"), 3)
        self._pen_active = QPen(QColor("#38b6ff"), 3)

        self._brush_normal = QColor("#222222")
        self._brush_hover = QColor("#2c2c2c")
        self._brush_bg = QColor("#231f2e")
        self._brush_selected = QColor("#333333")
        self._brush_active = QColor("#283a4e")
        self._color_text = QColor("#ffffff")
        self._color_time = QColor("#c8d0d8")

        # Keep keyboard focus off this widget so MusicPlayerWindow.keyPressEvent receives shortcuts
        self.setFocusPolicy(Qt.NoFocus)
        self.viewport().setFocusPolicy(Qt.NoFocus)
        self.viewport().setMouseTracking(True)

        self.verticalScrollBar().valueChanged.connect(self._on_user_scroll)

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

        self._recompute_layout()

    # ------------------------------------------------------------ public API
    def set_lyrics(self, lyrics):
        self.lyrics = lyrics
        self.current_line = 0
        self.current_word = 0
        self._active_words.clear()
        self._hover = None
        self._timed_dirty = True
        self._last_t = -1
        self._recompute_layout()
        self.viewport().update()

    def select_word(self, line_idx: int, word_idx: int, scroll: bool = True):
        if not self.lyrics or not self.lyrics.lines:
            return
        if not (0 <= line_idx < len(self.lyrics.lines)):
            return
        words = self.lyrics.lines[line_idx].words
        if not (0 <= word_idx < len(words)):
            return

        old = (self.current_line, self.current_word)
        self.current_line = line_idx
        self.current_word = word_idx
        if scroll:
            self.scroll_to_word(line_idx, word_idx)
        self._update_word_rect(*old)
        self._update_word_rect(line_idx, word_idx)

    def refresh_word(self, line_idx: int, word_idx: int):
        """Repaint a single word box after a timing edit."""
        self._timed_dirty = True
        self._update_word_rect(line_idx, word_idx)

    def refresh_line(self, line_idx: int):
        """Recompute layout and repaint after a line-level change (e.g. singer alignment)."""
        self._timed_dirty = True
        self._recompute_layout()
        self.viewport().update()

    def update_times(self):
        """Mark cached timings dirty and repaint the visible viewport."""
        self._timed_dirty = True
        self.viewport().update()

    def scroll_to_word(self, line_idx: int, word_idx: int):
        if not (0 <= line_idx < len(self._line_rects)):
            return
        if not (0 <= word_idx < len(self._line_rects[line_idx])):
            return

        rect = self._line_rects[line_idx][word_idx]
        vsb = self.verticalScrollBar()
        hsb = self.horizontalScrollBar()
        vh = self.viewport().height()
        vw = self.viewport().width()

        self._programmatic_scroll = True
        try:
            if rect.top() < vsb.value() + self.PAD:
                vsb.setValue(max(0, int(rect.top()) - self.PAD))
            elif rect.bottom() > vsb.value() + vh - self.PAD:
                vsb.setValue(int(rect.bottom()) - vh + self.PAD)

            if rect.left() < hsb.value() + self.PAD:
                hsb.setValue(max(0, int(rect.left()) - self.PAD))
            elif rect.right() > hsb.value() + vw - self.PAD:
                hsb.setValue(int(rect.right()) - vw + self.PAD)
        finally:
            self._programmatic_scroll = False

    # ------------------------------------------------------- playback clock
    @Slot(bool)
    def set_playing(self, playing: bool):
        self._playing = bool(playing)
        if self._playing:
            if self.isVisible() and not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            if self._active_words:
                self._active_words.clear()
                self.viewport().update()

    @Slot(int)
    def sync_to(self, ms: int):
        self._last_t = -1
        if self._playing:
            self._apply_time(float(ms), allow_scroll=True)

    def stop_timer(self):
        self.set_playing(False)

    def _rebuild_timed_index(self):
        timed = []
        if self.lyrics and self.lyrics.lines:
            for li, line in enumerate(self.lyrics.lines):
                for wi, w in enumerate(line.words):
                    if w.start_time is not None and w.end_time is not None and w.end_time > w.start_time:
                        timed.append((float(w.start_time), float(w.end_time), li, wi))
        timed.sort(key=lambda item: item[0])
        self._timed = timed
        self._starts = [item[0] for item in timed]
        self._timed_dirty = False

    def _now(self) -> float:
        base = float(current_time)
        if not self._playing:
            return base
        elapsed = time.perf_counter() - last_event_clock
        if elapsed > MAX_INTERPOLATION_S:
            return base
        try:
            rate = float(self._rate()) or 1.0
        except Exception:
            rate = 1.0
        return base + elapsed * 1000.0 * rate

    def _tick(self):
        if not self._playing:
            return
        t = self._now()
        if int(t) == self._last_t:
            return
        self._apply_time(t)

    def _apply_time(self, t: float, allow_scroll: bool = True):
        self._last_t = int(t)
        if self._timed_dirty:
            self._rebuild_timed_index()
        if not self._timed:
            return

        new_active: set[tuple[int, int]] = set()
        # Walk backwards from the last word that started at or before t to catch overlaps
        idx = bisect_right(self._starts, t) - 1
        scan = idx
        while scan >= 0:
            s, e, li, wi = self._timed[scan]
            if s <= t < e:
                new_active.add((li, wi))
            elif t - s > 30_000:
                # No reasonable single word lasts longer than 30s
                break
            scan -= 1

        if new_active != self._active_words:
            changed = self._active_words ^ new_active
            self._active_words = new_active
            for li, wi in changed:
                self._update_word_rect(li, wi)
            if allow_scroll and new_active and time.perf_counter() >= self._hold_until:
                target = max(new_active)
                self.scroll_to_word(target[0], target[1])

    # -------------------------------------------------------- virtual layout
    def _recompute_layout(self):
        self._line_rects.clear()
        self._line_tops.clear()
        self._line_bottoms.clear()

        if not self.lyrics or not self.lyrics.lines:
            self._total_h = 0
            self._total_w = 0
            self._update_scrollbars()
            return

        fm = QFontMetrics(self._word_font)
        view_w = max(200, self.viewport().width())
        y = float(self.PAD)
        max_w = 0.0

        for line in self.lyrics.lines:
            widths = [
                float(max(self.MIN_BOX_W, fm.horizontalAdvance(w.word) + 22))
                for w in line.words
            ]
            row_w = sum(widths) + self.GAP_X * max(0, len(widths) - 1)
            max_w = max(max_w, row_w + 2 * self.PAD)

            if line.singer == SingerType.v2:
                x = max(float(self.PAD), view_w - self.PAD - row_w)
            elif line.singer == SingerType.bg:
                x = max(float(self.PAD), (view_w - row_w) / 2.0)
            else:
                x = float(self.PAD)

            rects = []
            for w_px in widths:
                rects.append(QRectF(x, y, w_px, self.BOX_H))
                x += w_px + self.GAP_X

            self._line_rects.append(rects)
            self._line_tops.append(y)
            self._line_bottoms.append(y + self.BOX_H)
            y += self.BOX_H + self.GAP_Y

        self._total_h = int(y + self.PAD)
        self._total_w = int(max_w)
        self._update_scrollbars()

    def _update_scrollbars(self):
        vw = self.viewport().width()
        vh = self.viewport().height()

        vsb = self.verticalScrollBar()
        vsb.setPageStep(vh)
        vsb.setSingleStep(32)
        vsb.setRange(0, max(0, self._total_h - vh))

        hsb = self.horizontalScrollBar()
        hsb.setPageStep(vw)
        hsb.setSingleStep(32)
        hsb.setRange(0, max(0, self._total_w - vw))

    def _update_word_rect(self, line_idx: int, word_idx: int):
        if 0 <= line_idx < len(self._line_rects) and 0 <= word_idx < len(self._line_rects[line_idx]):
            r = self._line_rects[line_idx][word_idx]
            dx = self.horizontalScrollBar().value()
            dy = self.verticalScrollBar().value()
            # Expand slightly so 3px borders are always fully repainted
            self.viewport().update(r.translated(-dx, -dy).adjusted(-4, -4, 4, 4).toAlignedRect())

    def _hit_test(self, vp_x: float, vp_y: float) -> tuple[int, int] | None:
        if not self._line_tops:
            return None
        doc_x = vp_x + self.horizontalScrollBar().value()
        doc_y = vp_y + self.verticalScrollBar().value()

        line_idx = bisect_right(self._line_tops, doc_y) - 1
        if not (0 <= line_idx < len(self._line_rects)):
            return None
        if doc_y > self._line_bottoms[line_idx]:
            return None

        for word_idx, rect in enumerate(self._line_rects[line_idx]):
            if rect.contains(doc_x, doc_y):
                return (line_idx, word_idx)
        return None

    def _on_user_scroll(self, _value):
        if not self._programmatic_scroll:
            self._hold_until = time.perf_counter() + USER_SCROLL_HOLD_S

    # ------------------------------------------------------------ Qt events
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recompute_layout()

    def scrollContentsBy(self, dx, dy):
        self.viewport().update()

    def showEvent(self, event):
        super().showEvent(event)
        self._last_t = -1
        if self._playing and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        if not self.lyrics or not self._line_tops:
            p.setPen(self.palette().color(QPalette.PlaceholderText))
            p.drawText(
                self.viewport().rect(),
                Qt.AlignCenter,
                "No lyrics loaded — load a file or enter lyrics in the Editor tab.",
            )
            return

        scroll_x = self.horizontalScrollBar().value()
        scroll_y = self.verticalScrollBar().value()
        vw = self.viewport().width()
        vh = self.viewport().height()

        first = max(0, bisect_right(self._line_tops, scroll_y) - 1)
        p.translate(-scroll_x, -scroll_y)

        selected = (self.current_line, self.current_word)

        for line_idx in range(first, len(self._line_tops)):
            if self._line_tops[line_idx] > scroll_y + vh:
                break

            line = self.lyrics.lines[line_idx]
            rects = self._line_rects[line_idx]
            is_bg = line.singer == SingerType.bg
            wfont = self._bg_word_font if is_bg else self._word_font

            for word_idx, (word, rect) in enumerate(zip(line.words, rects)):
                # Horizontal culling
                if rect.right() < scroll_x or rect.left() > scroll_x + vw:
                    continue

                key = (line_idx, word_idx)
                is_selected = key == selected
                is_active = key in self._active_words
                is_hovered = key == self._hover

                if is_selected:
                    p.setPen(self._pen_selected)
                    p.setBrush(self._brush_selected)
                elif is_active:
                    p.setPen(self._pen_active)
                    p.setBrush(self._brush_active)
                elif is_hovered:
                    p.setPen(self._pen_hover)
                    p.setBrush(self._brush_hover)
                elif is_bg:
                    p.setPen(self._pen_bg)
                    p.setBrush(self._brush_bg)
                else:
                    p.setPen(self._pen_normal)
                    p.setBrush(self._brush_normal)

                p.drawRoundedRect(rect, self.CORNER_R, self.CORNER_R)

                # Word text centered
                p.setFont(wfont)
                p.setPen(self._color_text)
                p.drawText(rect, Qt.AlignCenter, word.word)

                # Start/end timestamps in top-right and bottom-right corners
                if word.start_time is not None or word.end_time is not None:
                    p.setFont(self._time_font)
                    p.setPen(self._color_time)
                    if word.start_time is not None:
                        p.drawText(
                            rect.adjusted(4, 2, -6, 0),
                            Qt.AlignTop | Qt.AlignRight,
                            format_time(word.start_time),
                        )
                    if word.end_time is not None:
                        p.drawText(
                            rect.adjusted(4, 0, -6, -2),
                            Qt.AlignBottom | Qt.AlignRight,
                            format_time(word.end_time),
                        )

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        pos = event.position()
        hit = self._hit_test(pos.x(), pos.y())
        if hit is not None:
            self.word_clicked.emit(hit[0], hit[1])

    def mouseMoveEvent(self, event):
        pos = event.position()
        hit = self._hit_test(pos.x(), pos.y())
        if hit != self._hover:
            old = self._hover
            self._hover = hit
            if old is not None:
                self._update_word_rect(*old)
            if hit is not None:
                self._update_word_rect(*hit)
            self.viewport().setCursor(
                Qt.PointingHandCursor if hit is not None else Qt.ArrowCursor
            )

    def leaveEvent(self, event):
        if self._hover is not None:
            old = self._hover
            self._hover = None
            self._update_word_rect(*old)
            self.viewport().setCursor(Qt.ArrowCursor)
        super().leaveEvent(event)


# Backwards-compatible alias
LyricsWidget = WordBoxesView


class EditorWidget(QWidget):
    def __init__(self, lyrics=None, lines_changed=None, parent=None):
        super().__init__(parent)
        self.lines_changed = lines_changed if lines_changed is not None else []
        self.lyrics = lyrics
        self.is_dirty = False
        self._updating = False
        self._line_to_block: list[int] = []
        self.text = QPlainTextEdit()
        self.init_ui()

    def init_ui(self):
        v = QVBoxLayout(self)
        self.highlighter = LyricsHighlighter(self.text.document())
        self.text.textChanged.connect(self._on_text_changed)
        self.set_lyrics(self.lyrics)
        v.addWidget(self.text)

    def _on_text_changed(self):
        if not self._updating:
            self.is_dirty = True

    def set_lyrics(self, lyrics):
        """Load a Lyrics model into the editor without marking it dirty."""
        self.lyrics = lyrics
        self._updating = True
        try:
            if self.lyrics is None or not self.lyrics.lines:
                self.text.setPlainText("")
                self._line_to_block = []
            else:
                self.text.setPlainText(self.lyrics.to_text())
                self._line_to_block = list(range(len(self.lyrics.lines)))
            self.text.document().setModified(False)
            self.is_dirty = False
        finally:
            self._updating = False

    def sync_line_map(self, lyrics):
        """Keep existing editor text (and undo stack) while updating block mappings."""
        self.lyrics = lyrics
        if lyrics is None:
            self._line_to_block = []
        else:
            self._line_to_block = [ln.source_line for ln in lyrics.lines]
        self.is_dirty = False
        self.text.document().setModified(False)

    def update_line(self, line_idx: int):
        """Update a single line in the editor without marking the document dirty."""
        if self.lyrics is None or not (0 <= line_idx < len(self.lyrics.lines)):
            return
        block_num = (
            self._line_to_block[line_idx]
            if line_idx < len(self._line_to_block)
            else line_idx
        )
        block = self.text.document().findBlockByNumber(block_num)
        if not block.isValid():
            return

        self._updating = True
        try:
            cur = QTextCursor(block)
            cur.movePosition(QTextCursor.MoveOperation.StartOfBlock)
            cur.movePosition(
                QTextCursor.MoveOperation.EndOfBlock,
                QTextCursor.MoveMode.KeepAnchor,
            )
            cur.insertText(self.lyrics.lines[line_idx].to_text)
        finally:
            self._updating = False
