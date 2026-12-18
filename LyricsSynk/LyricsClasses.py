import re
from collections import namedtuple
from enum import Enum

Token = namedtuple("Token", "kind value start end")


class SingerType(Enum):
    v1 = "v1:"
    v2 = "v2:"
    bg = "bg:"


def format_time(ms):
    if ms is None:
        return "00:00.000"
    ms = max(0, int(ms))
    milliseconds = str(ms % 1000).zfill(3)
    seconds = str((ms // 1000) % 60).zfill(2)
    minutes = str((ms // 1000) // 60).zfill(2)
    return f"{minutes}:{seconds}.{milliseconds}"


_TIME_RE = re.compile(r"(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?")

RULES = [
    ("NEWLINE", re.compile(r"\r\n|\r|\n")),
    ("TIME_SQ", re.compile(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]")),
    ("BG_OPEN", re.compile(r"\[bg:", re.IGNORECASE)),
    ("SINGER",  re.compile(r"(?:v\d{1,2}|bg):", re.IGNORECASE)),
    ("ANGLE",   re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")),
    ("SPACE",   re.compile(r"[ \t]+")),
    ("SLASH",   re.compile(r"/")),
    ("RBRACK",  re.compile(r"\]")),
    ("TEXT",    re.compile(r"[^<\[\]/ \t\r\n]+")),
]


def tokenize(s: str) -> list[Token]:
    pos, out = 0, []
    while pos < len(s):
        for kind, rx in RULES:
            m = rx.match(s, pos)
            if m:
                out.append(Token(kind, m.group(), pos, m.end()))
                pos = m.end()
                break
        else:
            out.append(Token("ERROR", s[pos], pos, pos + 1))
            pos += 1
    return out


def string_time_to_ms(string: str) -> int | None:
    m = _TIME_RE.search(string)
    if not m:
        return None
    minutes = int(m.group(1))
    seconds = int(m.group(2))
    frac = m.group(3)
    if frac is None:
        ms = 0
    else:
        # Handle 1-, 2-, or 3-digit fractional seconds (.9 -> 900, .43 -> 430, .851 -> 851)
        ms = int(frac.ljust(3, "0")[:3])
    return (minutes * 60 + seconds) * 1000 + ms


class LyricsWord:
    """Pure data model for a single word or syllable."""

    def __init__(self, word, line_start_time, line_number, word_number, line=None):
        self._word = word
        self.line_start_time = line_start_time
        self.line_number = line_number
        self.word_number = word_number
        self._line = line
        self._space_after = False
        self._start_time = None
        self._end_time = None

    def _touch(self):
        if self._line is not None:
            self._line.invalidate()

    @property
    def word(self):
        return self._word

    @word.setter
    def word(self, value):
        if value != self._word:
            self._word = value
            self._touch()

    @property
    def text(self):
        return self._word

    @text.setter
    def text(self, value):
        self.word = value

    @property
    def start_time(self):
        return self._start_time

    @start_time.setter
    def start_time(self, value):
        if value != self._start_time:
            self._start_time = value
            self._touch()

    @property
    def end_time(self):
        return self._end_time

    @end_time.setter
    def end_time(self, value):
        if value != self._end_time:
            self._end_time = value
            self._touch()

    @property
    def space_after(self):
        return self._space_after

    @space_after.setter
    def space_after(self, value):
        if value != self._space_after:
            self._space_after = value
            self._touch()


class LyricsLine:
    """Pure data model for one line of lyrics."""

    def __init__(self, line: str, line_number: int, source_line: int | None = None):
        self._cache = None
        self._start_time = None
        self._end_time = None
        self._singer = None
        self.words: list[LyricsWord] = []
        self.words_with_time = line
        self.is_empty = False
        self.line_number = line_number
        self.source_line = line_number if source_line is None else source_line
        self.number_of_words = 0
        self.import_from_string(line)

    def toarray(self):
        return self.words

    @property
    def singer(self):
        return self._singer

    @singer.setter
    def singer(self, value):
        if value != self._singer:
            self._singer = value
            self.invalidate()

    @property
    def start_time(self):
        return self._start_time

    @start_time.setter
    def start_time(self, value):
        if value != self._start_time:
            self._start_time = value
            self.invalidate()

    @property
    def end_time(self):
        return self._end_time

    @end_time.setter
    def end_time(self, value):
        if value != self._end_time:
            self._end_time = value
            self.invalidate()

    @property
    def to_text(self) -> str:
        if self._cache is None:
            self._cache = self._create_string()
        return self._cache

    def invalidate(self):
        self._cache = None

    def _create_string(self) -> str:
        parts = []
        if self._singer == SingerType.bg:
            parts.append("[bg:")
        else:
            line_start = (
                self.words[0].start_time
                if (self.words and self.words[0].start_time is not None)
                else self._start_time
            )
            if line_start is not None:
                parts.append(f"[{format_time(line_start)}]")
            if self._singer is not None:
                parts.append(self._singer.value)

        last_idx = len(self.words) - 1
        for i, w in enumerate(self.words):
            if w.start_time is not None:
                parts.append(f"<{format_time(w.start_time)}>")
            parts.append(w.word)
            if w.end_time is not None:
                parts.append(f"<{format_time(w.end_time)}>")

            if i < last_idx:
                if w.space_after:
                    parts.append(" ")
                elif w.end_time is None and self.words[i + 1].start_time is None:
                    # Preserve untimed syllable split across Editor round-trips
                    parts.append("/")

        if self._singer == SingerType.bg:
            parts.append("]")
        elif self._end_time is not None:
            parts.append(f"<{format_time(self._end_time)}>")

        return "".join(parts)

    def import_from_string(self, string: str, reset_words: bool = True):
        """Parse a line in .elrc / .lrc / plain text format.

        Format examples:
          [00:11.756]v1:<00:11.756>It<00:11.842> <00:11.842>never<00:12.171>
          [bg:<00:00.257>Who<00:00.377> <00:00.377>do<00:00.543>]
          Plain text with syl/la/ble splits
        """
        word_before = False
        pending_start_time = None
        if reset_words:
            self.words = []
            self.number_of_words = 0
            self._start_time = None
            self._end_time = None
            self._singer = None

        tokens = tokenize(string)
        for token in tokens:
            if token.kind == "TIME_SQ":
                t = string_time_to_ms(token.value)
                if t is not None and self._start_time is None:
                    self._start_time = t
            elif token.kind == "BG_OPEN":
                self._singer = SingerType.bg
            elif token.kind == "SINGER":
                val = token.value.lower()
                if val == "v1:":
                    self._singer = SingerType.v1
                elif val == "v2:":
                    self._singer = SingerType.v2
                elif val == "bg:":
                    self._singer = SingerType.bg
            elif token.kind == "ANGLE":
                t = string_time_to_ms(token.value)
                if t is None:
                    continue
                if word_before and self.words:
                    self.words[-1].end_time = t
                    word_before = False
                else:
                    pending_start_time = t
            elif token.kind == "TEXT":
                idx = self.number_of_words
                self.number_of_words += 1
                w = LyricsWord(token.value, self._start_time, self.line_number, idx, line=self)
                if pending_start_time is not None:
                    w.start_time = pending_start_time
                    pending_start_time = None
                self.words.append(w)
                word_before = True
            elif token.kind == "SPACE":
                if self.words:
                    self.words[-1].space_after = True
            elif token.kind == "SLASH":
                # Syllable boundary: explicitly no space after previous syllable
                if self.words:
                    self.words[-1].space_after = False
                word_before = False
            elif token.kind == "RBRACK":
                # Closing ']' for [bg:...]
                pass

        if pending_start_time is not None:
            self._end_time = pending_start_time
        if self.words:
            self.words[-1].space_after = False
            if self._start_time is None and self.words[0].start_time is not None:
                self._start_time = self.words[0].start_time
        else:
            self.is_empty = True
        self.invalidate()


class Lyrics:
    """Pure data container for all parsed lyric lines."""

    def __init__(self, lyrics: str = ""):
        self.lines: list[LyricsLine] = []
        self.lyricsPath = ""
        self.songName = ""
        self.number_of_lines = 0
        self.parse(lyrics)

    def parse(self, lyrics: str):
        self.lines = []
        self.number_of_lines = 0
        for block_idx, ln in enumerate(lyrics.splitlines()):
            if ln.strip():
                line = LyricsLine(ln, self.number_of_lines, source_line=block_idx)
                if line.words:
                    self.lines.append(line)
                    self.number_of_lines += 1

    def to_text(self) -> str:
        return "\n".join(ln.to_text for ln in self.lines)

    def toarray(self):
        return [ln.toarray() for ln in self.lines]
