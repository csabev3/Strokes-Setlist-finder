"""Text helpers shared by video scoring and chapter parsing."""

import re
import unicodedata
from datetime import date, timedelta
from functools import lru_cache

# Tour stops are days apart, so a title naming a nearby date that isn't the
# show's is almost certainly a different show (e.g. Chile on the 20th vs Brazil on the 25th).
NEARBY_DAYS = 45

_MONTHS = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]  # fmt: skip
# Misspellings seen in real uploads, e.g. "Recorded 2nd Feburary 2002" ($2 Bill show).
_MONTH_TYPOS = {
    1: ["janurary", "janaury"], 2: ["feburary", "febuary", "febraury"],
    9: ["septmber", "setember"], 11: ["novmber"], 12: ["decmber"],
}  # fmt: skip


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIDEO_URL = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/))([A-Za-z0-9_-]{11})"
)


def parse_video_id(text: str) -> str:
    """The 11-character video id from a YouTube link (any common form) or a bare id."""
    text = text.strip()
    if _VIDEO_ID.match(text):
        return text
    if match := _VIDEO_URL.search(text):
        return match.group(1)
    raise ValueError(f"Not a YouTube video link or id: {text!r}")


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation: "São Paulo!" -> "sao paulo"."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


@lru_cache(maxsize=4096)
def date_patterns(d: date) -> tuple[re.Pattern[str], ...]:
    """Regexes for the common ways a date is written, on normalize()d text.

    After normalize(), "25/03/2022", "2022-03-25" and "25.3.22" all become
    space-separated numbers, so a handful of patterns cover most styles.
    """
    day, month, y, yy = d.day, d.month, d.year, d.year % 100
    year = f"(?:{y}|{yy:02d})"
    full = _MONTHS[month - 1]
    name = f"(?:{'|'.join([full, full[:3], *_MONTH_TYPOS.get(month, [])])})"
    ordinal = f"0?{day}(?:st|nd|rd|th)?"
    patterns = [
        rf"\b{y} 0?{month} 0?{day}\b",  # 2022-03-25
        rf"\b0?{day} 0?{month} {year}\b",  # 25/03/2022, 25.3.22
        rf"\b0?{month} 0?{day} {year}\b",  # 03/25/2022 (US)
        rf"\b{name} {ordinal}\b",  # March 25th
        rf"\b{ordinal} (?:of )?{name}\b",  # 25 March, 25th of March
    ]
    return tuple(re.compile(p) for p in patterns)


def other_nearby_date(text: str, event: date) -> date | None:
    """A date within NEARBY_DAYS of the show (but not the show's) written in `text`."""
    for offset in range(-NEARBY_DAYS, NEARBY_DAYS + 1):
        d = event + timedelta(days=offset)
        if offset and any(p.search(text) for p in date_patterns(d)):
            return d
    return None
