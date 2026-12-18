import vlc, sys, bisect, os, math
from PySide6.QtGui import QIcon, QPalette, QFontDatabase, QFont, QPainter, QPen
os.environ["QT_MEDIA_BACKEND"] = "ffmpeg"
from PySide6.QtWidgets import (
    QApplication, QPushButton, QVBoxLayout, QWidget,
    QFileDialog, QHBoxLayout, QLabel, QSlider, QStackedWidget, QMainWindow, QFrame, QScrollArea, QTabWidget,
    QPlainTextEdit, QComboBox, QStyle, QToolButton, QSizePolicy, QButtonGroup, QTabBar
)

from PySide6.QtCore import Qt, QUrl, Signal, QSize, QPropertyAnimation, QEasingCurve
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput

import pyqtgraph as pg
import librosa

class GraphView(QWidget):
    def __init__(self, parent=None, song_path = None, rate_provider=None):
        super().__init__(parent)
        self._rate = rate_provider or (lambda: 1.0)
        self.lyrics = None
        self._song_path = song_path
        self._playing = False

        self._build_ui()

    def _build_ui(self):
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFocusPolicy(Qt.NoFocus)
        self.setFocusPolicy(Qt.NoFocus)  # never steal arrows/letters from keyPressEvent

        self._container = QWidget()
        self._hbox = QHBoxLayout(self._container)
        self._hbox.setContentsMargins(18, 0, 18, 0)
        self._hbox.setSpacing(6)

        self._hint = QLabel("No lyrics yet - add timings in the Editor tab.")
        self._hint.setAlignment(Qt.AlignCenter)
        self._hint.setForegroundRole(QPalette.PlaceholderText)
        self._hint.setWordWrap(True)

        #self._hbox.addWidget(self._top_spacer)
        self._hbox.addWidget(self._hint)
        #self._hbox.addWidget(self._bottom_spacer)
        self._scroll.setWidget(self._container)

        sb = self._scroll.horizontalScrollBar()
        self._anim = QPropertyAnimation(sb, b"value", self)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)


