"""Score how likely a YouTube video is footage of a specific concert.

Pure function, no network or database: easy to test, and stored candidates
can be re-scored for free after tweaking the weights (`videos --rescore`).

Hard requirements (otherwise rejected):
  - "strokes" in the title or channel name
  - uploaded on/after the show date
  - can be embedded (played on other sites)
  - not in YouTube's "News & Politics" category (talk about a show, not the show)

Points (max 1.0):
  +0.35  exact show date in the title, or a description chapter for this show
         (e.g. "08:06 Chicago, 09/15/2006" in a multi-show compilation)
  -0.40  a different date near the show in the title (another tour stop)
  -0.40  a compilation of several shows with no chapter for this one
  +0.20  exact show date elsewhere in the description
  +0.10  show year in the title (when no exact date)
  -0.40  a *different* year in the title, and not the show's year
  +0.30  venue/city words found (title counts fully, description half); the
         venue's initials count as the whole venue ("SNL" = Saturday Night Live)
  +0.20  a short TV/radio spot (<= 4 songs) and the title names one of its songs:
         the songs tell apart e.g. SNL 2020 from SNL 2026, whose videos rarely
         carry a date. (Not used for concerts: every show plays the hits.)
  +0.15  uploaded within 14 days of the show (fans post fast)
  +0.15  30+ minutes long (likely a full show)
  +0.10  title says "full show/concert/set"
  -0.20  under a minute (a Short)
  -0.30  title or channel looks like news/commentary ("news", "reaction", "interview"),
         or the description says "news" (media outlets: "Page Six ... news")

A video is shown to users if it scores at least MIN_SCORE, and only if something
ties it to *this* show: the date (title, description or a chapter) or a venue/city
word. Year + length + "full set" alone fit any show that year (e.g. an
"Outside Lands 2026 | Full Set" video for a Coachella 2026 show), so such a video
is capped just below MIN_SCORE.
"""

import re
from dataclasses import dataclass
from datetime import date

from setlist_finder.youtube.chapters import (
    chapter_for_show,
    is_show_compilation,
    parse_chapters,
)
from setlist_finder.youtube.client import YouTubeVideo
from setlist_finder.youtube.text import date_patterns, normalize, other_nearby_date

MIN_SCORE = 0.35

# A video at least this long is treated as a full-show recording.
FULL_SHOW_MIN_S = 30 * 60
_FULL_SHOW_TITLE = re.compile(r"\bfull (?:show|concert|set|performance)\b")

NEWS_CATEGORY = "25"  # YouTube's "News & Politics"
# Words that mark talk *about* the band rather than footage of a show.
_COMMENTARY = re.compile(
    r"\b(?:news|noticias?|reacts?|reaction|reacting|interview|entrevista|podcast"
    r"|explained|review|analysis)\b"
)


# Words too generic to identify a venue ("Main Stage", "Escenario Principal").
_STOPWORDS = {
    "the", "and", "of", "at", "de", "da", "do", "del", "la", "le", "el", "les", "los", "das",
    "stage", "main", "escenario", "principal", "scene", "palco", "buhne",
    "live",  # in nearly every concert video title ("Saturday Night Live", "Billboard Live")
    "festival", "music", "arts", "weekend", "concert",  # generic parts of event names
    "park", "stadium", "arena",  # generic parts of venue names ("T in the Park" isn't Hylands Park)
}  # fmt: skip

SHORT_SPOT_SONGS = 4  # a setlist this short is a TV/radio spot, not a concert


@dataclass(frozen=True)
class ShowContext:
    event_date: date
    venue: str | None = None
    city: str | None = None
    songs: tuple[str, ...] = ()  # songs played (not tapes), for short TV/radio spots
    event: str | None = None  # e.g. "Austin City Limits (Weekend 1)"; setlist.fm lacks it


@dataclass(frozen=True)
class VideoScore:
    score: float
    reasons: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return self.score >= MIN_SCORE


def looks_like_full_show(title: str, duration_s: int | None) -> bool:
    """Long enough to be a whole set, or says so in the title."""
    if duration_s is not None and duration_s >= FULL_SHOW_MIN_S:
        return True
    return bool(_FULL_SHOW_TITLE.search(normalize(title)))


# ---- pro-shot: filmed by the festival/TV cameras (better sound) ------------------
# Applied at query time as a ranking preference, not as evidence of *which* show a
# video is: that's still score_video()'s job. All patterns run on normalize()d text
# (lowercase, no accents, punctuation -> spaces), so "#Shorts" is "shorts".

# Channels of festivals, broadcasters and TV shows, and the band's own.
_PRO_CHANNEL = re.compile(
    r"^(?:the strokes|thestrokesvevo)$"
    r"|\b(?:vevo|bbc|arte|kexp|npr|siriusxm|mtv|multishow|globoplay|canal bis"
    r"|coachella|lollapalooza|corona capital|primavera sound|glastonbury|rock in rio"
    r"|austin city limits|governors ball|outside lands|summer sonic|fuji rock"
    r"|reading (?:and )?leeds|rock werchter|mad cool|nos alive|osheaga|pitchfork"
    r"|saturday night live|snl|tonight show|late show|late night|jimmy kimmel|letterman"
    r"|conan|jools holland|later with|world music festivals|exelixis)\b"
)
# Title words that say it's a broadcast, or has desk (soundboard) audio, and TV
# shows (nobody films SNL on a phone). Not "festival + full set": reviewing every
# stored video showed fans film whole festival sets too (data/pro_shot_reviews.csv).
_PRO_TITLE = re.compile(
    r"\b(?:pro ?shot|webcast|live ?stream|broadcast|transmission|transmision|hdtv"
    r"|soundboard|sbd"
    r"|snl|saturday night live|tonight show|late show|late night|kimmel|letterman"
    r"|conan|jools holland|mtv)\b"
)
# Words only a fan's phone video has. They veto the title-based signals above.
_FAN_FILMED = re.compile(
    r"\b(?:shorts|pov|front row|from the (?:pit|crowd|floor|rail|barricade)|barricade"
    r"|my view|cheap seats|crowd view|vertical|iphone|gopro|fancam|fan cam)\b"
)


def looks_pro_shot(title: str, channel: str, duration_s: int | None) -> bool:
    """Filmed by the festival's or a TV show's cameras (or with soundboard audio),
    not on a fan's phone: the sound is usually far better.

    A guess from the channel and the title; see the patterns above. It misses
    re-uploads with plain titles, so videos people checked are marked by hand
    (`pro-shot` command, data/pro_shot_reviews.csv) and that wins over this guess.
    """
    if _PRO_CHANNEL.search(normalize(channel)):
        return True
    title = normalize(title)
    if _FAN_FILMED.search(title):
        return False
    return bool(_PRO_TITLE.search(title))


def _tokens(text: str) -> set[str]:
    return {w for w in normalize(text).split() if len(w) > 2 and w not in _STOPWORDS}


def place_groups(show: ShowContext) -> list[tuple[set[str], bool]]:
    """Word sets that each identify the place, and whether all words must match.

    Venue + city, and the event's name, are matched separately, so "Outside Lands
    2021" in a title counts as fully as "Golden Gate Park, San Francisco" would (as
    one big set, either would only match a fraction of it). Part of a venue still
    counts for something, but part of an event's name usually means another edition:
    "Lollapalooza Chile" is not "Lollapalooza Argentina". So the event needs all its words.
    """
    groups = [(_tokens(f"{show.venue or ''} {show.city or ''}"), False)]
    if show.event:
        groups.append((_tokens(re.sub(r"\(.*?\)", " ", show.event)), True))  # drop "(Weekend 1)"
    return [(words, whole) for words, whole in groups if words]


def _weekend(text: str) -> str | None:
    """'coachella weekend 2' / 'acl w2' / 'wknd 1' -> '2' / '2' / '1'.

    None if no weekend is named, or both are ("weekends 1 and 2" fits either).
    """
    found = set(re.findall(r"\b(?:weekend|wknd|w)\s*([12])\b", text))
    return found.pop() if len(found) == 1 else None


def venue_initials(venue: str | None) -> str | None:
    """'Saturday Night Live' -> 'snl'. None for venues under 3 words."""
    venue = re.sub(r"\(.*?\)", " ", venue or "")  # "ACL (Weekend 1)" -> "ACL"
    words = [w for w in normalize(venue).split() if w not in {"the", "of", "and", "with"}]
    return "".join(w[0] for w in words) if len(words) >= 3 else None


def score_video(video: YouTubeVideo, show: ShowContext) -> VideoScore:
    title = normalize(video.title)
    description = normalize(video.description)
    chapters = parse_chapters(video.description)

    if "strokes" not in title and "strokes" not in normalize(video.channel):
        return VideoScore(0.0, ("no 'strokes' in title or channel",))
    days_after = (video.published_at.date() - show.event_date).days
    if days_after < 0:
        return VideoScore(0.0, ("uploaded before the show",))
    if not video.embeddable:
        return VideoScore(0.0, ("uploader doesn't allow playing it on other sites",))
    if video.category_id == NEWS_CATEGORY:
        return VideoScore(0.0, ("a News & Politics video, not a performance",))

    score = 0.0
    reasons: list[str] = []
    specific = False  # found a date or place that points at this show

    def add(points: float, reason: str) -> None:
        nonlocal score
        score += points
        reasons.append(f"{points:+.2f} {reason}")

    # When
    patterns = date_patterns(show.event_date)
    if any(p.search(title) for p in patterns):
        add(0.35, "exact date in title")
        specific = True
    elif other := other_nearby_date(title, show.event_date):
        add(-0.40, f"different date in title ({other:%b %d})")
    elif chapter := chapter_for_show(chapters, show.event_date):
        add(0.35, f"chapter for this show at {chapter.start_text}")
        specific = True
    elif is_show_compilation(chapters):
        add(-0.40, "compilation of other shows (no chapter for this one)")
    elif any(p.search(description) for p in patterns):
        add(0.20, "exact date in description")
        specific = True
    else:
        years = set(re.findall(r"\b(?:19|20)\d\d\b", title))
        if str(show.event_date.year) in years:
            add(0.10, "show year in title")
        elif years:
            add(-0.40, f"different year in title ({', '.join(sorted(years))})")

    # Where: the venue/city or the event, by name or initials ("SNL", "ACL")
    title_words, desc_words = set(title.split()), set(description.split())
    initials = [i for i in (venue_initials(show.venue), venue_initials(show.event)) if i]
    if found := next((i for i in initials if i in title_words), None):
        add(0.30, f"venue/event initials in title ({found.upper()})")
        specific = True
    else:
        best, best_words = 0.0, set()
        for tokens, whole in place_groups(show):
            in_title = tokens & title_words
            in_desc = (tokens & desc_words) - in_title
            if whole and len(in_title | in_desc) < len(tokens):
                continue
            fraction = (len(in_title) + 0.5 * len(in_desc)) / len(tokens)
            if fraction > best:
                best, best_words = fraction, in_title | in_desc
        if best:
            add(0.30 * best, f"place words: {', '.join(sorted(best_words))}")
            specific = True

    # What: a TV/radio spot's own song (only a few songs, so they're telling)
    if 0 < len(show.songs) <= SHORT_SPOT_SONGS:
        padded = f" {title} "
        if named := next((s for s in show.songs if f" {normalize(s)} " in padded), None):
            add(0.20, f"names a song from this spot ({named})")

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

    # "Coachella (Weekend 1)": a title saying weekend 2 is the other show
    ours = _weekend(normalize(show.event or ""))
    theirs = _weekend(title) or _weekend(description)
    if ours and theirs and theirs != ours:
        add(-0.30, f"says weekend {theirs}; this was weekend {ours}")

    # Talk about the band, not the band playing
    if m := _COMMENTARY.search(f"{title} {normalize(video.channel)}"):
        add(-0.30, f"looks like news/commentary ('{m.group()}')")
    elif re.search(r"\bnews\b", description):
        add(-0.30, "description mentions news (likely a media outlet)")

    if not specific and score >= MIN_SCORE:
        capped = MIN_SCORE - 0.05
        reasons.append(f"capped at {capped:.2f}: no date or place ties it to this show")
        score = capped

    return VideoScore(round(min(score, 1.0), 3), tuple(reasons))
