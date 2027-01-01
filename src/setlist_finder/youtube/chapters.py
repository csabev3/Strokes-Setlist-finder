"""Chapter timestamps in YouTube descriptions.

Uploaders often list what's in a video, one line per chapter:

    00:00 Tokyo Duo Music Exchange, 11/18/2005      <- compilation of shows
    08:06 Chicago Charter One Pavilion, 09/15/2006

    0:00 Juicebox                                   <- full show with a setlist
    3:21 Killing Lies

We use these to (a) tell whether a compilation actually contains *this* show,
and (b) start the player at the right moment, e.g. at the song a user picked.
Everything here works on stored descriptions, so it costs no API quota.
"""

import re
from dataclasses import dataclass
from datetime import date

from setlist_finder.youtube.text import date_patterns, normalize

# A timestamp like 3:21, 03:21 or 1:02:03 that isn't part of a longer number.
_TIMESTAMP = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?![\d:])")
# Any written date (11/18/2005, 18.11.05, 2005-11-18) -- used to spot show compilations.
_ANY_DATE = re.compile(r"\b\d{1,4}[/.\-]\d{1,2}[/.\-]\d{2,4}\b")
_TRIM = " \t-–—|:•·*()[]"


@dataclass(frozen=True)
class Chapter:
    start_s: int
    label: str

    @property
    def start_text(self) -> str:
        h, rest = divmod(self.start_s, 3600)
        m, s = divmod(rest, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_chapters(description: str) -> list[Chapter]:
    """Lines with exactly one timestamp become chapters (need at least two)."""
    chapters = []
    for line in description.splitlines():
        stamps = list(_TIMESTAMP.finditer(line))
        if len(stamps) != 1:
            continue
        m = stamps[0]
        h, mins, secs = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
        if secs >= 60:
            continue
        label = (line[: m.start()] + " " + line[m.end() :]).strip(_TRIM).strip()
        if label:
            chapters.append(Chapter(h * 3600 + mins * 60 + secs, label))
    if len(chapters) < 2:
        return []
    return sorted(chapters, key=lambda c: c.start_s)


def is_show_compilation(chapters: list[Chapter]) -> bool:
    """Chapters that are dated look like clips from several different shows."""
    return sum(1 for c in chapters if _ANY_DATE.search(c.label)) >= 2


# This many song chapters reads as the video's full tracklist, so a song missing
# from it isn't in the video (e.g. a phone that died before the encore).
TRACKLIST_MIN = 5


def is_tracklist(chapters: list[Chapter]) -> bool:
    return len(chapters) >= TRACKLIST_MIN and not is_show_compilation(chapters)


def chapter_for_show(chapters: list[Chapter], event_date: date) -> Chapter | None:
    patterns = date_patterns(event_date)
    return next((c for c in chapters if any(p.search(normalize(c.label)) for p in patterns)), None)


def chapter_for_song(chapters: list[Chapter], song: str) -> Chapter | None:
    wanted = f" {normalize(song)} "
    return next((c for c in chapters if wanted in f" {normalize(c.label)} "), None)
