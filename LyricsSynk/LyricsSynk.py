import vlc, sys, bisect, os, math
from PySide6.QtGui import QIcon, QPalette, QFontDatabase, QFont, QPainter, QPen

os.environ["QT_MEDIA_BACKEND"] = "ffmpeg"
from PySide6.QtWidgets import (
    QApplication, QPushButton, QVBoxLayout, QWidget,
    QFileDialog, QHBoxLayout, QLabel, QSlider, QStackedWidget, QMainWindow, QFrame, QScrollArea, QTabWidget,
    QPlainTextEdit, QComboBox, QStyle, QToolButton, QSizePolicy, QButtonGroup, QTabBar
)

from PySide6.QtCore import Qt, QUrl, Signal, QSize
from MusicPlayer import MusicPlayer
from Widgets import format_time, set_current_time, SingerType
import time
from SyncedLyricsView import SyncedLyricsView
from GraphView import GraphView


def themed_icon(name, fallback=None):
    """Icon from the user's icon theme (Breeze on KDE); falls back to Qt's built-in icon."""
    default = QApplication.style().standardIcon(fallback) if fallback is not None else QIcon()
    return QIcon.fromTheme(name, default)


def hint_label(text, centered=False):
    """Secondary text, colored from the palette so it adapts to any theme."""
    label = QLabel(text)
    label.setForegroundRole(QPalette.PlaceholderText)
    if centered:
        label.setAlignment(Qt.AlignCenter)
    return label


def separator():
    line = QFrame()
    line.setFrameShape(QFrame.VLine)
    line.setFrameShadow(QFrame.Sunken)
    return line


class MusicPlayerWindow(MusicPlayer):
    # VLC calls our callbacks on its own thread, and widgets may only be touched on the GUI
    # thread. The callbacks therefore emit these signals and the _apply_* slots do the widget work.
    _time_changed = Signal(int)
    _length_changed = Signal(int)
    _play_state_changed = Signal(bool)


    TAB_NAMES = ("Word Boxes", "Editor", "Synced Lyrics", "Waveform")
    EDITOR_TAB = 1
    SYNCED_TAB = 2

    def __init__(self):
        super().__init__()
        self.imprecise_time = 0
        self.last_event_time = 0.0
        self.lineReached = 0
        self.wordReached = 0
        self._seeking = False
        self._last_volume = 50
        central = QWidget()
        self.setCentralWidget(central)
        self.stack = QStackedWidget()
        self.editor_widget = None
        self.lyrics_widget = None
        self.load_initial_lyrics_views()
        self.words = []
        self.starts = []  # Start times
        self.file_path = ""

        outer = QVBoxLayout(central)
        outer.addLayout(self._build_top_bar())
        outer.addWidget(self._build_tabs())
        outer.addWidget(self.stack, 1)  # stretch: lyrics area takes all spare space
        outer.addWidget(self._build_transport())

        # Keep keyboard focus off the controls so your keyPressEvent shortcuts (arrows, D/F/S/J/K...)
        # are never swallowed by a focused slider, tab bar or button.
        for w in (self.tab_bar, self.load_btn,
                  self.load_lyrics_btn, self.save_lyrics_btn, self.slider, self.volume_slider,
                  self.playbackspeed_slider, self.play_btn, self.mute_btn, self.speed_reset_btn):
            w.setFocusPolicy(Qt.NoFocus)

        self._time_changed.connect(self._apply_time)
        self._length_changed.connect(self._apply_length)
        self._play_state_changed.connect(self._apply_play_state)
        self._play_state_changed.connect(self.lyrics_widget.set_playing)
        self._play_state_changed.connect(self.synced_view.set_playing)
        self.player.event_manager().event_attach(vlc.EventType.MediaPlayerLengthChanged, self.update_duration)
        self.player.event_manager().event_attach(vlc.EventType.MediaPlayerTimeChanged, self.update_slider)
        self.player.event_manager().event_attach(vlc.EventType.MediaPlayerPlaying, self.play)
        self.player.event_manager().event_attach(vlc.EventType.MediaPlayerPaused, self.pause)

    # ------------------------------------------------------------------ layout
    def _build_top_bar(self):
        bar = QHBoxLayout()

        # File label: now the song title, left aligned in the top bar
        self.label = QLabel("No file loaded")
        font = self.label.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.4)
        self.label.setFont(font)
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)  # long names can't widen the window
        bar.addWidget(self.label, 1)

        # Load / save
        self.load_btn = QPushButton(themed_icon("audio-x-generic", QStyle.SP_DialogOpenButton), "Load song…")
        self.load_btn.clicked.connect(self.load_song_dialog)
        self.load_lyrics_btn = QPushButton(themed_icon("text-x-generic", QStyle.SP_FileIcon), "Load lyrics…")
        self.load_lyrics_btn.clicked.connect(self.load_lyrics_from_file)
        self.save_lyrics_btn = QPushButton(themed_icon("document-save", QStyle.SP_DialogSaveButton), "Save lyrics")
        self.save_lyrics_btn.clicked.connect(self.save_lyrics)
        self.save_lyrics_btn.setEnabled(False)
        bar.addWidget(self.load_btn)
        bar.addWidget(self.load_lyrics_btn)
        bar.addWidget(self.save_lyrics_btn)

        return bar

    def _build_tabs(self):
        # Tab bar drives your existing QStackedWidget. Stack pages 0 and 1 are the ones
        # load_initial_lyrics_views() created (word boxes, editor); the future tabs get placeholders.
        self.tab_bar = QTabBar()
        self.tab_bar.setExpanding(False)
        for name in self.TAB_NAMES:
            self.tab_bar.addTab(name)

        self.synced_view = SyncedLyricsView(rate_provider=lambda: self.player.get_rate())
        self.graph_view = GraphView(song_path = self.file_path)
        self._tab_pages = [
            0,
            1,
            self.stack.addWidget(self.synced_view),
            self.stack.addWidget(self.graph_view),
        ]

        # Start on whatever page the stack is showing
        start = self.stack.currentIndex()
        self._current_tab = self._tab_pages.index(start) if start in self._tab_pages else 0
        self.tab_bar.setCurrentIndex(self._current_tab)

        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        self.stack.currentChanged.connect(self._on_stack_changed)
        return self.tab_bar

    def _placeholder(self, text):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.addWidget(hint_label(text, centered=True))
        return page

    def _build_transport(self):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        lay.addWidget(line)

        # Row 1: seek slider with the times on both sides
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        self.slider_position = QLabel("00:00")
        self.slider_song_duration = QLabel("00:00")
        self.slider_position.setFont(mono)
        self.slider_song_duration.setFont(mono)
        # Fixed minimum widths so the slider doesn't jitter as the digits change
        self.slider_position.setMinimumWidth(self.slider_position.fontMetrics().horizontalAdvance("00:00.000") + 6)
        self.slider_song_duration.setMinimumWidth(
            self.slider_song_duration.fontMetrics().horizontalAdvance("00:00") + 6)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.setSingleStep(1000)
        self.slider.setPageStep(5000)
        self.slider.sliderPressed.connect(self._seek_pressed)
        self.slider.sliderReleased.connect(self._seek_released)
        self.slider.sliderMoved.connect(self._seek_moved)  # live scrubbing, as before
        self.slider.actionTriggered.connect(self._seek_action)  # clicks on the groove / wheel

        seek_row = QHBoxLayout()
        seek_row.addWidget(self.slider_position)
        seek_row.addWidget(self.slider, 1)
        seek_row.addWidget(self.slider_song_duration)
        lay.addLayout(seek_row)

        # Row 2: speed (left) | play/pause (center) | volume (right)
        controls = QHBoxLayout()

        left = QHBoxLayout()
        left.addWidget(QLabel("Speed:"))
        self.playbackspeed_slider = QSlider(Qt.Orientation.Horizontal)
        self.playbackspeed_slider.setRange(25, 200)  # VLC drops the audio below ~0.25x, and 0 would mean rate 0
        self.playbackspeed_slider.setFixedWidth(150)
        self.playbackspeed_slider.setValue(100)
        self.playbackspeed_slider.valueChanged.connect(self.update_playbackSpeed)
        self.playbackspeed_label = QLabel("1.00x")
        self.playbackspeed_label.setMinimumWidth(self.playbackspeed_label.fontMetrics().horizontalAdvance("0.00x") + 6)
        self.speed_reset_btn = QToolButton()
        self.speed_reset_btn.setText("1x")
        self.speed_reset_btn.setAutoRaise(True)
        self.speed_reset_btn.setToolTip("Reset speed to 1.0x")
        self.speed_reset_btn.clicked.connect(lambda: self.playbackspeed_slider.setValue(100))
        left.addWidget(self.playbackspeed_slider)
        left.addWidget(self.playbackspeed_label)
        left.addWidget(self.speed_reset_btn)
        left.addStretch(1)

        self._icon_play = themed_icon("media-playback-start", QStyle.SP_MediaPlay)
        self._icon_pause = themed_icon("media-playback-pause", QStyle.SP_MediaPause)
        self.play_btn = QToolButton()
        self.play_btn.setIcon(self._icon_play)
        self.play_btn.setIconSize(QSize(32, 32))
        self.play_btn.setAutoRaise(True)
        self.play_btn.setToolTip("Play / Pause (Space)")
        self.play_btn.setShortcut(Qt.Key_Space)
        self.play_btn.setEnabled(False)
        self.play_btn.clicked.connect(self.toggle_playback)

        right = QHBoxLayout()
        right.addStretch(1)
        self.mute_btn = QToolButton()
        self.mute_btn.setAutoRaise(True)
        self.mute_btn.setToolTip("Mute")
        self.mute_btn.clicked.connect(self.toggle_mute)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setFixedWidth(130)
        self.volume_slider.setValue(50)
        self.volume_slider.valueChanged.connect(self.set_volume)
        self.volume_label = QLabel("50")
        self.volume_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.volume_label.setMinimumWidth(self.volume_label.fontMetrics().horizontalAdvance("100") + 6)
        self._update_volume_icon(50)
        right.addWidget(self.mute_btn)
        right.addWidget(self.volume_slider)
        right.addWidget(self.volume_label)

        # equal stretch on both sides keeps the play button truly centered
        controls.addLayout(left, 1)
        controls.addWidget(self.play_btn)
        controls.addLayout(right, 1)
        lay.addLayout(controls)
        return box

    # ------------------------------------------------------------------ tabs
    def _on_tab_changed(self, tab):
        previous, self._current_tab = self._current_tab, tab
        if previous == self.EDITOR_TAB and tab != self.EDITOR_TAB:
            self.apply_lyrics_from_editor()
        if tab == self.SYNCED_TAB and self.lines_changed:
            self.synced_view.set_lyrics(self.lyrics)
            self.lines_changed.clear()
        self.stack.setCurrentIndex(self._tab_pages[tab])

    def _on_stack_changed(self, page):
        # If something else switches the stack (e.g. apply_lyrics_from_editor), keep the tabs in sync.
        if page in self._tab_pages:
            tab = self._tab_pages.index(page)
            if tab != self.tab_bar.currentIndex():
                self.tab_bar.blockSignals(True)
                self.tab_bar.setCurrentIndex(tab)
                self.tab_bar.blockSignals(False)
                self._current_tab = tab

    # ------------------------------------------------------------ seek slider
    def _seek_pressed(self):
        self._seeking = True  # stop VLC's time events from pulling the handle while dragging

    def _seek_released(self):
        self._seeking = False

    def _seek_moved(self, position):
        self.slider_position.setText(format_time(position))
        self.seek(position)

    def _seek_action(self, action):
        # Clicks on the groove / mouse wheel: sliderMoved is not emitted for these, so seek here.
        if not self.slider.isSliderDown():
            self.seek(self.slider.sliderPosition())

    # ------------------------------------------------------------------ logic

    def load_song_dialog(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Open Song", "", "Audio Files (*.mp3 *.wav *.flac *.ogg *.m4a)"
        )
        if file_path:
            self.load_song(file_path)

    def set_volume(self, value):
        self.player.audio_set_volume(value)
        self.volume_label.setText(f"{value}")
        if value > 0:
            self._last_volume = value
        self._update_volume_icon(value)

    def toggle_mute(self):
        self.volume_slider.setValue(self._last_volume if self.volume_slider.value() == 0 else 0)

    def _update_volume_icon(self, value):
        if value == 0:
            icon = themed_icon("audio-volume-muted", QStyle.SP_MediaVolumeMuted)
        elif value < 34:
            icon = themed_icon("audio-volume-low", QStyle.SP_MediaVolume)
        elif value < 67:
            icon = themed_icon("audio-volume-medium", QStyle.SP_MediaVolume)
        else:
            icon = themed_icon("audio-volume-high", QStyle.SP_MediaVolume)
        self.mute_btn.setIcon(icon)

    def update_playbackSpeed(self, speed):
        self.player.set_rate(speed * 0.01)
        self.playbackspeed_label.setText(f"{speed * 0.01:.2f}x")
        self.imprecise_time = self.player.get_time()
        self.last_event_time = time.perf_counter()

    def toggle_playback(self):
        if self.player.get_state() == vlc.State.Playing:
            self.player.pause()
            self.imprecise_time = self.player.get_time()
            self.last_event_time = time.perf_counter()
            set_current_time(self.imprecise_time)
            self.lyrics_widget.stop_timer()
        else:
            self.player.play()
            set_current_time(self.player.get_time())


    # ---- VLC callbacks (run on VLC's thread: only record timing and emit signals) ----
    def play(self, state, userdata=None):
        self._play_state_changed.emit(True)

    def pause(self, state, userdata=None):
        self._play_state_changed.emit(False)

    def update_slider(self, event, userdata=None):
        # Timing is captured first, directly on this thread, so precision is unchanged.
        t = self.player.get_time()
        self.imprecise_time = t
        self.last_event_time = time.perf_counter()
        set_current_time(self.imprecise_time)
        self._time_changed.emit(t)

    def update_duration(self, event, userdata=None):
        self._length_changed.emit(self.player.get_length())

    # ---- GUI-thread slots for the signals above ----
    def _apply_play_state(self, playing):
        self.play_btn.setIcon(self._icon_pause if playing else self._icon_play)

    def _apply_time(self, ms):
        if self._seeking:
            return
        self.slider.blockSignals(True)
        self.slider.setValue(ms)
        self.slider_position.setText(format_time(ms))
        self.slider.blockSignals(False)

    def _apply_length(self, ms):
        self.slider.setRange(0, ms)
        self.slider_song_duration.setText(format_time(ms)[:5])
        print(ms, format_time(ms))

    def seek(self, position):
        self.player.set_time(position)
        self.lyrics_widget.sync_to(position)
        self.synced_view.sync_to(position)

    def keyPressEvent(self, event):
        if event.isAutoRepeat():
            return

        elif event.key() == Qt.Key_J and event.modifiers() & Qt.AltModifier:
            self.seek(max(0, self.player.get_time() - 500))
        elif event.key() == Qt.Key_K and event.modifiers() & Qt.AltModifier:
            self.seek(min(self.player.get_length(), self.player.get_time() + 500))
        elif event.key() == Qt.Key_Left:
            self.navigate_word(-1)
        elif event.key() == Qt.Key_Right:
            self.navigate_word(1)
        elif event.key() == Qt.Key_D:
            self.save_start_time_no_skip()
        elif event.key() == Qt.Key_F:
            self.save_end_time_is_precise()
        elif event.key() == Qt.Key_J:
            self.seek(max(0, self.player.get_time() - 1000))
        elif event.key() == Qt.Key_K:
            self.seek(min(self.player.get_length(), self.player.get_time() + 1000))
        elif event.key() == Qt.Key_V:
            self.set_line_singer("v1")
        elif event.key() == Qt.Key_B:
            self.set_line_singer("v2")
        elif event.key() == Qt.Key_N:
            self.set_line_singer("bg")
        elif event.key() == Qt.Key_S:
            self.save_end_time_and_next_start()
        super().keyPressEvent(event)

    def navigate_word(self, direction):
        if not self.lyrics_widget or not self.lyrics.lines:
            return

        current_line = self.lyrics_widget.current_line
        current_word = self.lyrics_widget.current_word

        if direction == -1:  # Left arrow
            if current_word > 0:
                current_word -= 1
            elif current_line > 0:
                current_line -= 1
                current_word = len(self.lyrics.lines[current_line].words) - 1
        else:  # Right arrow
            if current_word < len(self.lyrics.lines[current_line].words) - 1:
                current_word += 1
            elif current_line < len(self.lyrics.lines) - 1:
                current_line += 1
                current_word = 0

        self.lyrics_widget.select_word(current_line, current_word)
        self.lineReached = current_line
        self.wordReached = current_word

    def set_line_singer(self, singer):
        if not self.lyrics.lines or not (0 <= self.lineReached < len(self.lyrics.lines)):
            return
        if singer == "v1":
            self.lyrics.lines[self.lineReached].singer = SingerType.v1
        elif singer == "v2":
            self.lyrics.lines[self.lineReached].singer = SingerType.v2
        elif singer == "bg":
            self.lyrics.lines[self.lineReached].singer = SingerType.bg
        self.add_line_changed(self.lineReached)
        self.lyrics_widget.refresh_line(self.lineReached)
        self.editor_widget.update_line(self.lineReached)

    def save_start_time_no_skip(self):
        if not self.lyrics.lines or not (0 <= self.lineReached < len(self.lyrics.lines)):
            return
        line = self.lyrics.lines[self.lineReached]
        if not (0 <= self.wordReached < len(line.words)):
            return
        pos = max(0, self.get_precise_time() - math.floor(110 * self.player.get_rate()))
        line.words[self.wordReached].start_time = pos
        if self.wordReached == 0:
            line.start_time = pos
        self.lyrics_widget.refresh_word(self.lineReached, self.wordReached)
        self.add_line_changed(self.lineReached)
        self.editor_widget.update_line(self.lineReached)

    def save_end_time_and_next_start(self):
        if not self.lyrics.lines or not (0 <= self.lineReached < len(self.lyrics.lines)):
            return
        line = self.lyrics.lines[self.lineReached]
        if not (0 <= self.wordReached < len(line.words)):
            return

        pos = max(0, self.get_precise_time() - math.floor(110 * self.player.get_rate()))
        prev_line, prev_word = self.lineReached, self.wordReached

        if self.wordReached == 0 and line.start_time is None:
            line.start_time = pos
        line.words[self.wordReached].end_time = pos

        if self.wordReached < len(line.words) - 1:
            line.words[self.wordReached + 1].start_time = pos
            self.wordReached += 1
        elif self.lineReached < len(self.lyrics.lines) - 1:
            line.end_time = pos
            self.add_line_changed(self.lineReached)
            self.lineReached += 1
            self.wordReached = 0
            next_line = self.lyrics.lines[self.lineReached]
            next_line.words[0].start_time = pos
            next_line.start_time = pos
        else:
            line.end_time = pos

        self.add_line_changed(self.lineReached)
        self.lyrics_widget.refresh_word(prev_line, prev_word)
        self.lyrics_widget.refresh_word(self.lineReached, self.wordReached)
        self.lyrics_widget.select_word(self.lineReached, self.wordReached)
        self.editor_widget.update_line(prev_line)
        if self.lineReached != prev_line:
            self.editor_widget.update_line(self.lineReached)

    def save_end_time_is_precise(self):
        if not self.lyrics.lines or not (0 <= self.lineReached < len(self.lyrics.lines)):
            return
        line = self.lyrics.lines[self.lineReached]
        if not (0 <= self.wordReached < len(line.words)):
            return

        pos = max(0, self.get_precise_time() - math.floor(130 * self.player.get_rate()))
        length = self.player.get_length()
        if length > 0 and pos > length:
            pos = length

        prev_line, prev_word = self.lineReached, self.wordReached
        line.words[self.wordReached].end_time = pos
        self.add_line_changed(self.lineReached)

        if self.wordReached == len(line.words) - 1:
            line.end_time = pos
            if self.lineReached == len(self.lyrics.lines) - 1:
                self.lyrics_widget.refresh_word(prev_line, prev_word)
                self.editor_widget.update_line(prev_line)
                return
            self.wordReached = 0
            self.lineReached += 1
        else:
            self.wordReached += 1

        self.lyrics_widget.refresh_word(prev_line, prev_word)
        self.lyrics_widget.select_word(self.lineReached, self.wordReached)
        self.editor_widget.update_line(prev_line)

    def get_precise_time(self):
        elapsed = time.perf_counter() - self.last_event_time
        interpolated = self.imprecise_time + (elapsed * 1000 * self.player.get_rate())
        if self.player.get_state() == vlc.State.Playing:
            return int(interpolated)
        else:
            return max(0, self.player.get_time())


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MusicPlayerWindow()
    window.show()
    sys.exit(app.exec())

