"""Pipeline: fetch setlists from setlist.fm and save them to Postgres.

Re-running is safe ("idempotent"): each setlist is keyed by its setlist.fm id,
and setlist.fm gives every edit a new `versionId`. If the version we stored
matches, the setlist is skipped; if it changed, its songs are rewritten.
"""

import logging
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from setlist_finder.models import Artist, Setlist, SetlistSong, Song, Venue
from setlist_finder.setlistfm.schemas import SetlistIn, VenueIn

log = logging.getLogger(__name__)

COMMIT_EVERY = 100

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def normalize_song_name(name: str) -> str:
    """Canonical form used to tell whether two song names are the same song.

    "I'll Try Anything Once" and "i\u2019ll try  anything once" both become
    "i'll try anything once".
    """
    name = unicodedata.normalize("NFKC", name).translate(_QUOTES)
    return re.sub(r"\s+", " ", name).strip().casefold()


@dataclass
class IngestStats:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0

    @property
    def total(self) -> int:
        return self.inserted + self.updated + self.unchanged


class SetlistIngester:
    """Saves parsed setlists into the database, reusing artist/song/venue rows."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.stats = IngestStats()
        self._songs: dict[tuple[str, str], Song] = {}  # (artist_mbid, normalized) -> Song
        self._known_artists: set[str] = set()

    def ingest(self, setlists: Iterable[SetlistIn]) -> IngestStats:
        for i, setlist in enumerate(setlists, start=1):
            self.save(setlist)
            if i % COMMIT_EVERY == 0:
                self.session.commit()
                log.info("Saved %d setlists so far", i)
        self.session.commit()
        return self.stats

    def save(self, data: SetlistIn) -> None:
        existing = self.session.get(Setlist, data.id)
        if existing is not None and existing.version_id == data.version_id:
            self.stats.unchanged += 1
            return

        self._ensure_artist(data)
        venue_id = self._upsert_venue(data.venue) if data.venue else None

        if existing is None:
            setlist = Setlist(id=data.id)
            self.session.add(setlist)
            self.stats.inserted += 1
        else:
            setlist = existing
            setlist.songs.clear()
            self.session.flush()  # delete old rows before re-inserting the same positions
            self.stats.updated += 1

        setlist.version_id = data.version_id
        setlist.artist_mbid = data.artist.mbid
        setlist.venue_id = venue_id
        setlist.event_date = data.event_date
        setlist.tour_name = data.tour.name if data.tour else None
        setlist.url = data.url
        setlist.last_updated = data.last_updated
        with self.session.no_autoflush:  # don't write half-built rows mid-lookup
            setlist.songs = self._build_songs(data)

    # ---- helpers ----------------------------------------------------------

    def _ensure_artist(self, data: SetlistIn) -> None:
        if data.artist.mbid not in self._known_artists:
            self.session.merge(Artist(mbid=data.artist.mbid, name=data.artist.name))
            self._known_artists.add(data.artist.mbid)

    def _upsert_venue(self, v: VenueIn) -> str:
        city = v.city
        self.session.merge(
            Venue(
                id=v.id,
                name=v.name,
                city=city.name if city else None,
                state=city.state if city else None,
                country_code=city.country.code if city and city.country else None,
                country=city.country.name if city and city.country else None,
                lat=city.coords.lat if city and city.coords else None,
                lng=city.coords.long if city and city.coords else None,
            )
        )
        return v.id

    def _build_songs(self, data: SetlistIn) -> list[SetlistSong]:
        rows: list[SetlistSong] = []
        for set_ in data.sets.set:
            for s in set_.song:
                if not s.name.strip():  # setlist.fm uses blank entries for unknown songs
                    continue
                rows.append(
                    SetlistSong(
                        position=len(rows),
                        song=self._get_or_create_song(data.artist.mbid, s.name),
                        is_encore=bool(set_.encore),
                        is_tape=s.tape,
                        is_cover=s.cover is not None,
                        info=s.info,
                    )
                )
        return rows

    def _get_or_create_song(self, artist_mbid: str, name: str) -> Song:
        key = (artist_mbid, normalize_song_name(name))
        song = self._songs.get(key)
        if song is None:
            song = self.session.scalar(
                select(Song).where(Song.artist_mbid == key[0], Song.normalized_name == key[1])
            )
            if song is None:
                song = Song(artist_mbid=artist_mbid, name=name.strip(), normalized_name=key[1])
                self.session.add(song)
            self._songs[key] = song
        return song
