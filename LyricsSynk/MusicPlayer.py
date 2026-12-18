import os
import vlc

os.environ["QT_MEDIA_BACKEND"] = "ffmpeg"

from PySide6.QtWidgets import (
    QMainWindow, QPushButton, QVBoxLayout, QWidget,
    QFileDialog, QHBoxLayout, QStackedWidget,
)

from LyricsClasses import Lyrics
from Widgets import WordBoxesView, EditorWidget


class MusicPlayer(QMainWindow):
    def __init__(self):
        super().__init__()
        self.lyrics = Lyrics("")
        self.setWindowTitle("Music Player")
        self.setBaseSize(500, 500)
        self.lineReached = 0
        self.wordReached = 0
        self.vlc_instance = vlc.Instance('--skip-frames', '')
        self.player = self.vlc_instance.media_player_new()
        self.player.audio_set_volume(50)
        central = QWidget()
        self.setCentralWidget(central)
        self.stack = QStackedWidget()
        self.lyrics_widget = None
        self.editor_widget = None
        outer = QVBoxLayout(central)
        outer.addWidget(self.stack)
        self.lines_changed = []

        nav = QHBoxLayout()
        self.switch_to_boxes_btn = QPushButton("Word Boxes")
        self.switch_to_editor_btn = QPushButton("Editor")
        self.switch_to_boxes_btn.clicked.connect(self._switch_to_boxes)
        self.switch_to_editor_btn.clicked.connect(lambda: self.stack.setCurrentIndex(1))
        nav.addWidget(self.switch_to_boxes_btn)
        nav.addWidget(self.switch_to_editor_btn)
        outer.addLayout(nav)

    def _switch_to_boxes(self):
        self.apply_lyrics_from_editor()
        self.stack.setCurrentIndex(0)

    def load_song(self, file_path):
        if file_path:
            media = self.vlc_instance.media_new(file_path)
            self.player.set_media(media)
            self.label.setText(os.path.basename(file_path))
            self.play_btn.setEnabled(True)

    def load_lyrics_from_file(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Open Lyrics", "", "Text Files (*.txt *.lrc *.elrc)"
        )
        if not file_path:
            return

        with open(file_path, "r", encoding="utf-8") as f:
            self.lyrics = Lyrics(f.read())
            self.lyrics.lyricsPath = file_path
            self.lyrics.songName = os.path.basename(file_path)

        self.lineReached = 0
        self.wordReached = 0
        self.lyrics_widget.set_lyrics(self.lyrics)
        self.editor_widget.set_lyrics(self.lyrics)
        if hasattr(self, "synced_view"):
            self.synced_view.set_lyrics(self.lyrics)
        if self.lyrics.lines:
            self.lyrics_widget.select_word(0, 0, scroll=False)
        self.stack.setCurrentIndex(0)
        self.save_lyrics_btn.setEnabled(bool(self.lyrics.lines))

    def load_initial_lyrics_views(self):
        self.lyrics_widget = WordBoxesView(
            self.lyrics, self, rate_provider=lambda: self.player.get_rate()
        )
        self.lyrics_widget.word_clicked.connect(self.jump_to_word_index)
        self.editor_widget = EditorWidget(self.lyrics, self.lines_changed, self)
        self.editor_widget.text.setPlaceholderText("Import lyrics or input them here...")
        self.stack.insertWidget(0, self.lyrics_widget)
        self.stack.insertWidget(1, self.editor_widget)
        self.stack.setCurrentIndex(1)

    def apply_lyrics_from_editor(self):
        if not self.editor_widget or not self.editor_widget.is_dirty:
            return

        text = self.editor_widget.text.toPlainText()
        song_name = self.lyrics.songName
        lyrics_path = self.lyrics.lyricsPath

        self.lyrics = Lyrics(text)
        self.lyrics.songName = song_name
        self.lyrics.lyricsPath = lyrics_path

        # Keep the editor text & undo history intact while refreshing its line->block map
        self.editor_widget.sync_line_map(self.lyrics)
        self.lyrics_widget.set_lyrics(self.lyrics)
        if hasattr(self, "synced_view"):
            self.synced_view.set_lyrics(self.lyrics)

        # Restore selection within bounds
        if self.lyrics.lines:
            self.lineReached = max(0, min(self.lineReached, len(self.lyrics.lines) - 1))
            max_word = len(self.lyrics.lines[self.lineReached].words) - 1
            self.wordReached = max(0, min(self.wordReached, max_word))
            self.lyrics_widget.select_word(self.lineReached, self.wordReached)
        else:
            self.lineReached = 0
            self.wordReached = 0

        if hasattr(self, "save_lyrics_btn"):
            self.save_lyrics_btn.setEnabled(bool(self.lyrics.lines))

    def jump_to_word_index(self, line_idx: int, word_idx: int):
        if not self.lyrics or not (0 <= line_idx < len(self.lyrics.lines)):
            return
        words = self.lyrics.lines[line_idx].words
        if not (0 <= word_idx < len(words)):
            return

        word = words[word_idx]
        if word.start_time is not None:
            if hasattr(self, "seek"):
                self.seek(word.start_time)
            else:
                self.player.set_time(word.start_time)

        self.lineReached = line_idx
        self.wordReached = word_idx
        self.lyrics_widget.select_word(line_idx, word_idx)

    def save_lyrics(self):
        file_path, _ = QFileDialog.getSaveFileName(
            None,
            "Save lyrics",
            f"{self.lyrics.songName}",
            "Lyrics files (*.elrc *.lrc *.txt);;All files (*)",
        )
        if file_path:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(self.editor_widget.text.toPlainText())

    def add_line_changed(self, line):
        if line not in self.lines_changed:
            self.lines_changed.append(line)
