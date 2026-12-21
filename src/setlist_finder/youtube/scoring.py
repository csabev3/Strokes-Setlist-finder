"""Score how likely a YouTube video is footage of a specific concert.

Pure function, no network or database: easy to test, and stored candidates
can be re-scored for free after tweaking the weights (`videos --rescore`).

Hard requirements (otherwise rejected):
  - "strokes" in the title or channel name
  - uploaded on/after the show date

Points (max 1.0):
  +0.35  exact show date in the title (+0.20 if only in the description)
  -0.40  a different date near the show in the title (another tour stop)
  +0.10  show year in the title (when no exact date)
  -0.40  a *different* year in the title, and not the show's year
  +0.30  venue/city words found (title counts fully, description half)
  +0.15  uploaded within 14 days of the show (fans post fast)
  +0.15  30+ minutes long (likely a full show)
  +0.10  title says "full show/concert/set"
  -0.20  under a minute (a Short)

A video is shown to users if it scores at least MIN_SCORE.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

from setlist_finder.youtube.client import YouTubeVideo

MIN_SCORE = 0.35

# A video at least this long is treated as a full-show recording.
FULL_SHOW_MIN_S = 30 * 60
_FULL_SHOW_TITLE = re.compile(r"\bfull (?:show|concert|set|performance)\b")

# Tour stops are days apart, so a title naming a nearby date that isn't the
# show's is almost certainly a different show (e.g. Chile on the 20th vs Brazil on the 25th).
NEARBY_DAYS = 45

# Words too generic to identify a venue ("Main Stage", "Escenario Principal").
_STOPWORDS = {
    "the", "and", "of", "at", "de", "da", "do", "del", "la", "le", "el", "les", "los", "das",
    "stage", "main", "escenario", "principal", "scene", "palco", "buhne",
}  # fmt: skip

_MONTHS = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]  # fmt: skip


@dataclass(frozen=True)
class ShowContext:
    event_date: date
    venue: str | None = None
    city: str | None = None


@dataclass(frozen=True)
class VideoScore:
    score: float
    reasons: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return self.score >= MIN_SCORE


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
    name = f"(?:{_MONTHS[month - 1]}|{_MONTHS[month - 1][:3]})"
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


def looks_like_full_show(title: str, duration_s: int | None) -> bool:
    """Long enough to be a whole set, or says so in the title."""
    if duration_s is not None and duration_s >= FULL_SHOW_MIN_S:
        return True
    return bool(_FULL_SHOW_TITLE.search(normalize(title)))


def place_tokens(show: ShowContext) -> set[str]:
    words = normalize(f"{show.venue or ''} {show.city or ''}").split()
    return {w for w in words if len(w) > 2 and w not in _STOPWORDS}


def score_video(video: YouTubeVideo, show: ShowContext) -> VideoScore:
    title = normalize(video.title)
    description = normalize(video.description)

    if "strokes" not in title and "strokes" not in normalize(video.channel):
        return VideoScore(0.0, ("no 'strokes' in title or channel",))
    days_after = (video.published_at.date() - show.event_date).days
    if days_after < 0:
        return VideoScore(0.0, ("uploaded before the show",))

    score = 0.0
    reasons: list[str] = []

    def add(points: float, reason: str) -> None:
        nonlocal score
        score += points
        reasons.append(f"{points:+.2f} {reason}")

    # When
    patterns = date_patterns(show.event_date)
    if any(p.search(title) for p in patterns):
        add(0.35, "exact date in title")
    elif other := other_nearby_date(title, show.event_date):
        add(-0.40, f"different date in title ({other:%b %d})")
    elif any(p.search(description) for p in patterns):
        add(0.20, "exact date in description")
    else:
        years = set(re.findall(r"\b(?:19|20)\d\d\b", title))
        if str(show.event_date.year) in years:
            add(0.10, "show year in title")
        elif years:
            add(-0.40, f"different year in title ({', '.join(sorted(years))})")

    # Where
    tokens = place_tokens(show)
    if tokens:
        title_words, desc_words = set(title.split()), set(description.split())
        in_title = tokens & title_words
        in_desc = (tokens & desc_words) - in_title
        fraction = (len(in_title) + 0.5 * len(in_desc)) / len(tokens)
        if fraction:
            add(0.30 * fraction, f"place words: {', '.join(sorted(in_title | in_desc))}")

    # Upload timing
    if days_after <= 14:
        add(0.15, f"uploaded {days_after} day(s) after the show")

    # Length
    if video.duration_s is not None:
        if video.duration_s >= FULL_SHOW_MIN_S:
            add(0.15, f"{video.duration_s // 60} min long")
        elif video.duration_s < 60:
            add(-0.20, "under a minute")
    if _FULL_SHOW_TITLE.search(title):
        add(0.10, "title says full show")

    return VideoScore(round(min(score, 1.0), 3), tuple(reasons))
