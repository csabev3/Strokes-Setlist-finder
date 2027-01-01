"""Rank concerts by how well their setlists match a set of chosen songs.

Scoring
-------
Each song gets a rarity weight (smoothed IDF, as used in search engines):

    weight(song) = ln((1 + N) / (1 + shows_that_played_it)) + 1

so a staple like "Someday" (played at ~75% of shows) is worth ~1.3, while a
song played at a handful of shows is worth ~5. Matching a rare song matters more.

For picked songs Q and a show's songs S:

    coverage = weight(Q ∩ S) / weight(Q)       # share of your picks it played
    jaccard  = weight(Q ∩ S) / weight(Q ∪ S)   # how much of the show is your picks

A pick can also ask for a spot in the set ("Reptilia as the opener"). A show
that played the song somewhere else counts as not playing it.

Shows are ranked by coverage, then jaccard, then most recent. Coverage comes
first because the question is "which shows played my songs"; plain Jaccard
would rank a 5-song TV spot with one pick near a full concert with all of them.

The whole catalogue is small (hundreds of shows), so it's loaded into memory
once as a `SetlistIndex` and scored in Python: fast, and easy to test.
"""

import difflib
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Literal, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from setlist_finder.ingest import normalize_song_name
from setlist_finder.models import Setlist, Song
from setlist_finder.youtube.text import normalize


@dataclass(frozen=True)
class Show:
    id: str
    event_date: date
    url: str
    song_ids: frozenset[int]  # songs played live (intro tapes excluded)
    venue: str | None = None
    city: str | None = None
    country: str | None = None
    tour: str | None = None
    event: str | None = None  # "Austin City Limits (Weekend 1)"; see Setlist.event_name
    order: tuple[int, ...] = ()  # live songs in the order played (empty if unknown)
    encore: frozenset[int] = frozenset()  # songs played in an encore


Position = Literal["anywhere", "opener", "closer", "encore"]
POSITIONS: tuple[str, ...] = get_args(Position)


def played_as(show: Show, song_id: int, position: str = "anywhere") -> bool:
    """Did this show play the song, in that spot? Opener/closer need the set order."""
    if song_id not in show.song_ids:
        return False
    if position == "opener":
        return show.order[:1] == (song_id,)
    if position == "closer":
        return show.order[-1:] == (song_id,)
    if position == "encore":
        return song_id in show.encore
    return True


@dataclass(frozen=True)
class ShowFilter:
    """Optional limits on which shows can match. None means "any"."""

    year_from: int | None = None
    year_to: int | None = None
    country: str | None = None
    tour: str | None = None

    def allows(self, show: "Show") -> bool:
        year = show.event_date.year
        if self.year_from is not None and year < self.year_from:
            return False
        if self.year_to is not None and year > self.year_to:
            return False
        if self.country is not None and show.country != self.country:
            return False
        return self.tour is None or show.tour == self.tour


@dataclass(frozen=True)
class Facets:
    """What the filter menus can offer."""

    year_min: int
    year_max: int
    countries: list[tuple[str, int]]  # (name, shows), most shows first
    tours: list[tuple[str, int]]  # (name, shows), newest tour first


@dataclass(frozen=True)
class SongInfo:
    id: int
    name: str
    play_count: int  # number of shows it was played at
    weight: float
    last_played: date | None = None  # most recent show that played it


@dataclass(frozen=True)
class Match:
    show: Show
    coverage: float
    jaccard: float
    matched: tuple[str, ...]
    missing: tuple[str, ...]  # includes misplaced
    misplaced: tuple[str, ...] = ()  # played, but not in the spot you asked for


@dataclass(frozen=True)
class Gap:
    days: int
    before: Show  # last time played before the gap
    after: Show  # first time played after it


@dataclass(frozen=True)
class SongStats:
    """One song's live history, for the song page."""

    song: SongInfo
    total_shows: int  # all shows in the index, for "played at X% of shows"
    shows: list[Show]  # every show that played it, oldest first
    per_year: list[tuple[int, int, int]]  # (year, shows that played it, all shows that year)
    longest_gap: Gap | None  # longest wait between two performances
    openers: int  # times it opened the show
    closers: int  # times it was the last song of the night
    encores: int  # times it was played in an encore

    @property
    def first(self) -> Show:
        return self.shows[0]

    @property
    def last(self) -> Show:
        return self.shows[-1]


class UnknownSongError(ValueError):
    def __init__(self, name: str, suggestions: list[str]) -> None:
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        super().__init__(f"No song called {name!r}.{hint}")
        self.name = name
        self.suggestions = suggestions


def _word_matches(typed: str, word: str) -> bool:
    """A typed word matches the start of a word; short numbers must match whole
    ("2" in "$2 bill" shouldn't match "2025", but "202" may)."""
    if typed.isdigit() and len(typed) < 3:
        return typed == word
    return word.startswith(typed)


def drop_duplicate_listings(shows: list[Show]) -> list[Show]:
    """Drop a show listed twice on setlist.fm (same date and venue) when another
    listing of it already has all its songs (e.g. one SNL night entered twice,
    once with both songs and once with one). Duplicates would show up twice and
    count a song's plays twice in the rarity weights.
    """
    by_night: dict[tuple, list[Show]] = defaultdict(list)
    for show in shows:
        by_night[(show.event_date, show.venue, show.city)].append(show)
    keep = []
    for night in by_night.values():
        # Biggest setlist first; ties broken by id so the choice is stable.
        night.sort(key=lambda s: (-len(s.song_ids), s.id))
        kept: list[Show] = []
        for show in night:
            if not any(show.song_ids <= k.song_ids for k in kept):
                kept.append(show)
        keep += kept
    return keep


class SetlistIndex:
    def __init__(self, shows: list[Show], song_names: dict[int, str]) -> None:
        self.shows = [s for s in shows if s.song_ids]  # skip empty/announced-only setlists
        play_counts = Counter(song_id for show in self.shows for song_id in show.song_ids)
        last_played: dict[int, date] = {}
        for show in self.shows:
            for song_id in show.song_ids:
                if song_id not in last_played or show.event_date > last_played[song_id]:
                    last_played[song_id] = show.event_date
        n = len(self.shows)
        self.songs: dict[int, SongInfo] = {
            song_id: SongInfo(
                id=song_id,
                name=song_names[song_id],
                play_count=count,
                weight=math.log((1 + n) / (1 + count)) + 1,
                last_played=last_played[song_id],
            )
            for song_id, count in play_counts.items()
        }
        self._by_normalized = {normalize_song_name(s.name): s.id for s in self.songs.values()}

    # ---- loading ----------------------------------------------------------

    @classmethod
    def from_db(cls, session: Session, artist_mbid: str) -> "SetlistIndex":
        setlists = session.scalars(
            select(Setlist)
            .where(Setlist.artist_mbid == artist_mbid)
            .options(selectinload(Setlist.venue), selectinload(Setlist.songs))
        ).all()
        shows = []
        for s in setlists:
            live = [ss for ss in s.songs if not ss.is_tape]
            shows.append(
                Show(
                    id=s.id,
                    event_date=s.event_date,
                    url=s.url,
                    song_ids=frozenset(ss.song_id for ss in live),
                    venue=s.venue.name if s.venue else None,
                    city=s.venue.city if s.venue else None,
                    country=s.venue.country if s.venue else None,
                    tour=s.tour_name,
                    event=s.event_name,
                    order=tuple(ss.song_id for ss in live),
                    encore=frozenset(ss.song_id for ss in live if ss.is_encore),
                )
            )
        shows = drop_duplicate_listings(shows)
        song_names = dict(
            session.execute(select(Song.id, Song.name).where(Song.artist_mbid == artist_mbid)).all()
        )
        return cls(shows, song_names)

    # ---- queries ----------------------------------------------------------

    def resolve(self, names: list[str]) -> list[int]:
        """Turn song names typed by a user into song ids (case/quote-insensitive)."""
        ids = []
        for name in names:
            song_id = self._by_normalized.get(normalize_song_name(name))
            if song_id is None:
                close = difflib.get_close_matches(
                    normalize_song_name(name), self._by_normalized, n=3, cutoff=0.6
                )
                raise UnknownSongError(
                    name, [self.songs[self._by_normalized[c]].name for c in close]
                )
            ids.append(song_id)
        return ids

    def match(
        self,
        song_ids: list[int],
        limit: int | None = 10,
        where: ShowFilter | None = None,
        positions: Mapping[int, str] | None = None,
    ) -> list[Match]:
        """Top `limit` shows (all if None) that played at least one of the songs, best first.

        `where` narrows which shows count (years, country). Rarity weights still
        come from the band's whole history, so a song stays "rare" either way.
        `positions` asks for a spot in the set per song ({12: "opener"}); a song
        played elsewhere in the set counts as missing (and is listed as misplaced).
        """
        query = frozenset(song_ids)
        unknown = query - self.songs.keys()
        if unknown:
            raise ValueError(f"Unknown song ids: {sorted(unknown)}")
        positions = {i: p for i, p in (positions or {}).items() if p != "anywhere"}
        if bad := {p for p in positions.values() if p not in POSITIONS}:
            raise ValueError(f"Unknown positions: {sorted(bad)}")
        if not query:
            return []

        query_weight = self._weight(query)
        matches = []
        for show in self.shows:
            if where is not None and not where.allows(show):
                continue
            played = query & show.song_ids
            shared = frozenset(
                i for i in played if played_as(show, i, positions.get(i, "anywhere"))
            )
            if not shared:
                continue
            shared_weight = self._weight(shared)
            matches.append(
                Match(
                    show=show,
                    coverage=shared_weight / query_weight,
                    jaccard=shared_weight / self._weight(query | show.song_ids),
                    matched=self._names(shared),
                    missing=self._names(query - shared),
                    misplaced=self._names(played - shared),
                )
            )
        matches.sort(key=lambda m: (m.coverage, m.jaccard, m.show.event_date), reverse=True)
        return matches if limit is None else matches[:limit]

    def song_notes(self, show: Show, song_ids: Iterable[int]) -> list[tuple[str, str]]:
        """Notes worked out from the data: (song name, note) for this show."""
        notes = []
        for song_id in song_ids:
            song = self.songs[song_id]
            if song.play_count == 1:
                notes.append((song.name, "only time ever played live"))
            elif show.event_date == song.last_played:
                notes.append((song.name, "most recent performance"))
        return notes

    def song_stats(self, song_id: int) -> SongStats:
        """First/last played, plays per year, longest gap and where in the set it goes."""
        if song_id not in self.songs:
            raise KeyError(song_id)
        played = sorted(
            (s for s in self.shows if song_id in s.song_ids), key=lambda s: (s.event_date, s.id)
        )
        all_per_year = Counter(s.event_date.year for s in self.shows)
        played_per_year = Counter(s.event_date.year for s in played)
        first_year, last_year = played[0].event_date.year, played[-1].event_date.year
        per_year = [
            (year, played_per_year[year], all_per_year[year])
            for year in range(first_year, last_year + 1)
        ]
        gaps = [
            Gap((after.event_date - before.event_date).days, before, after)
            for before, after in zip(played, played[1:], strict=False)
        ]
        return SongStats(
            song=self.songs[song_id],
            total_shows=len(self.shows),
            shows=played,
            per_year=per_year,
            longest_gap=max(gaps, key=lambda g: g.days, default=None),
            openers=sum(1 for s in played if played_as(s, song_id, "opener")),
            closers=sum(1 for s in played if played_as(s, song_id, "closer")),
            encores=sum(1 for s in played if played_as(s, song_id, "encore")),
        )

    def find_shows(self, query: str, limit: int = 6) -> list[Show]:
        """Shows whose name, venue, city, country or year match every word typed,
        e.g. "$2 bill", "acl 2025", "coachella", "lolla chile". Words match the
        start of a word ("lolla" finds Lollapalooza); an event's initials count
        too ("acl"). Named events first, then newest.
        """
        words = normalize(query).split()
        if not words:
            return []
        found = []
        for show in self.shows:
            name = show.event or ""
            text = normalize(
                f"{name} {show.venue or ''} {show.city or ''} {show.country or ''}"
                f" {show.event_date.year} {show.event_date:%B}"
            ).split()
            initials = "".join(w[0] for w in normalize(re.sub(r"\(.*?\)", "", name)).split())
            if len(initials) >= 3:
                text.append(initials)
            if all(any(_word_matches(w, t) for t in text) for w in words):
                found.append(show)
        found.sort(key=lambda s: (s.event is not None, s.event_date), reverse=True)
        return found[:limit]

    def similar(self, show_id: str, limit: int = 5) -> list[tuple[Show, float]]:
        """Shows with the closest whole setlist, best first.

        Weighted Jaccard over songs *with repeats*: a song played twice counts
        twice, so the $2 Bill show (17 songs, 3 of them played twice) isn't
        "100% alike" a show that played each of its 14 songs once. Rare songs count
        more. Same-night duplicate listings are already dropped.
        """
        show = next((s for s in self.shows if s.id == show_id), None)
        if show is None:
            raise KeyError(show_id)
        plays = self._plays(show)
        scored = []
        for other in self.shows:
            if other.id == show_id or not other.song_ids & show.song_ids:
                continue
            theirs = self._plays(other)
            both = plays.keys() | theirs.keys()
            shared = sum(self.songs[i].weight * min(plays[i], theirs[i]) for i in both)
            total = sum(self.songs[i].weight * max(plays[i], theirs[i]) for i in both)
            scored.append((other, shared / total))
        scored.sort(key=lambda pair: (pair[1], pair[0].event_date), reverse=True)
        return scored[:limit]

    @staticmethod
    def _plays(show: Show) -> Counter[int]:
        """How many times each song was played (once each if the order is unknown)."""
        return Counter(show.order or show.song_ids)

    def facets(self) -> Facets:
        """Year range, countries and tours with show counts, for the filter menus."""
        years = [s.event_date.year for s in self.shows]
        countries = Counter(s.country for s in self.shows if s.country)
        tours = Counter(s.tour for s in self.shows if s.tour)
        first_show: dict[str, date] = {}
        for s in self.shows:
            if s.tour and (s.tour not in first_show or s.event_date < first_show[s.tour]):
                first_show[s.tour] = s.event_date
        return Facets(
            year_min=min(years, default=0),
            year_max=max(years, default=0),
            countries=countries.most_common(),
            tours=[(t, tours[t]) for t in sorted(tours, key=first_show.get, reverse=True)],
        )

    # ---- helpers ----------------------------------------------------------

    def _weight(self, song_ids: frozenset[int]) -> float:
        return sum(self.songs[i].weight for i in song_ids)

    def _names(self, song_ids: frozenset[int]) -> tuple[str, ...]:
        # Rarest first: those are the interesting ones to show a user.
        return tuple(
            self.songs[i].name for i in sorted(song_ids, key=lambda i: -self.songs[i].weight)
        )
