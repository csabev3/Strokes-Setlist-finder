"""Find, score and cache YouTube videos for concerts.

Quota budget: one search (100 units) + one details call (1 unit) per show,
so ~95 shows/day on YouTube's free 10,000 units. Hence:
  - every search is recorded in `video_searches`, even with zero results,
    so a show is never searched twice by accident;
  - raw video details are stored in `videos`, so `rescore()` can re-rank
    every candidate after the scoring rules change, at no quota cost;
  - `backfill()` works through un-searched shows, newest first (newer shows
    have more footage), and is meant to run once a day.
"""

import logging
from collections.abc import Iterable
from datetime import date

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, selectinload

from setlist_finder.models import Setlist, SetlistSong, ShowVideo, Video, VideoSearch
from setlist_finder.youtube.client import YouTubeClient, YouTubeVideo
from setlist_finder.youtube.scoring import (
    MIN_SCORE,
    ShowContext,
    looks_like_full_show,
    normalize,
    score_video,
)

log = logging.getLogger(__name__)


def show_context(setlist: Setlist) -> ShowContext:
    venue = setlist.venue
    return ShowContext(
        event_date=setlist.event_date,
        venue=venue.name if venue else None,
        city=venue.city if venue else None,
    )


def build_query(setlist: Setlist, artist_name: str = "The Strokes") -> str:
    """e.g. 'The Strokes Autódromo de Interlagos São Paulo 2022'."""
    venue = setlist.venue
    parts = [artist_name]
    if venue:
        parts += [venue.name, venue.city or ""]
    parts.append(str(setlist.event_date.year))
    return " ".join(p for p in parts if p)


def _to_youtube_video(v: Video) -> YouTubeVideo:
    return YouTubeVideo(
        id=v.id,
        title=v.title,
        description=v.description,
        channel=v.channel,
        published_at=v.published_at,
        duration_s=v.duration_s,
    )


def rank_for_songs(
    videos: Iterable[ShowVideo], songs: Iterable[str] = (), limit: int = 3
) -> list[ShowVideo]:
    """Order a show's videos for the songs a user picked (`songs` = picks it played).

    - 2+ songs: a full-show recording first, since one video covers them all;
      then clips that name one of the songs; then by score.
    - 1 song: a clip of that song first; then full shows; then by score.

    Scores are stored per show; which songs a user picked is only known at query
    time, so this preference is applied here rather than baked into the score.
    """
    wanted = [f" {normalize(s)} " for s in songs]

    def names_a_song(sv: ShowVideo) -> bool:
        title = f" {normalize(sv.video.title)} "
        return any(w in title for w in wanted)

    def full_show(sv: ShowVideo) -> bool:
        return looks_like_full_show(sv.video.title, sv.video.duration_s)

    if len(wanted) >= 2:
        key = lambda sv: (full_show(sv), names_a_song(sv), sv.score)  # noqa: E731
    else:
        key = lambda sv: (names_a_song(sv), full_show(sv), sv.score)  # noqa: E731
    return sorted(videos, key=key, reverse=True)[:limit]


class VideoFinder:
    def __init__(self, session: Session, client: YouTubeClient | None = None) -> None:
        self.session = session
        self.client = client  # only needed for methods that call YouTube

    # ---- reading the cache (free) -------------------------------------------

    def cached(
        self, setlist_id: str, limit: int = 3, songs: Iterable[str] = ()
    ) -> list[ShowVideo] | None:
        """Best accepted videos for a show, or None if it was never searched."""
        if self.session.get(VideoSearch, setlist_id) is None:
            return None
        accepted = self.session.scalars(
            select(ShowVideo)
            .where(ShowVideo.setlist_id == setlist_id, ShowVideo.score >= MIN_SCORE)
            .options(selectinload(ShowVideo.video))
        )
        return rank_for_songs(accepted, songs, limit)

    def cached_many(self, setlist_ids: list[str]) -> dict[str, list[ShowVideo]]:
        """Accepted videos for many shows in two queries (for a page of results).

        Only shows that have been searched appear as keys; use rank_for_songs()
        on each list to order it.
        """
        searched = set(
            self.session.scalars(
                select(VideoSearch.setlist_id).where(VideoSearch.setlist_id.in_(setlist_ids))
            )
        )
        result: dict[str, list[ShowVideo]] = {sid: [] for sid in searched}
        if searched:
            rows = self.session.scalars(
                select(ShowVideo)
                .where(ShowVideo.setlist_id.in_(list(searched)), ShowVideo.score >= MIN_SCORE)
                .options(selectinload(ShowVideo.video))
            )
            for row in rows:
                result[row.setlist_id].append(row)
        return result

    # ---- calling YouTube (costs quota) ------------------------------------

    def search_show(self, setlist: Setlist) -> list[ShowVideo]:
        """Search YouTube for one show, store and score every result. ~101 units."""
        if self.client is None:
            raise RuntimeError("VideoFinder needs a YouTubeClient to search.")
        query = build_query(setlist)
        ids = self.client.search(query, published_after=setlist.event_date)
        found = self.client.videos(ids)
        log.info("%s: %r -> %d videos", setlist.event_date, query, len(found))

        context = show_context(setlist)
        rows = []
        for yt in found:
            self.session.merge(Video(**yt.model_dump()))
            result = score_video(yt, context)
            rows.append(
                self.session.merge(
                    ShowVideo(
                        setlist_id=setlist.id,
                        video_id=yt.id,
                        score=result.score,
                        reasons="\n".join(result.reasons),
                    )
                )
            )
        self.session.merge(VideoSearch(setlist_id=setlist.id, query=query, result_count=len(found)))
        self.session.commit()
        return sorted((r for r in rows if r.score >= MIN_SCORE), key=lambda r: -r.score)

    def find(self, setlist_id: str, limit: int = 3, songs: Iterable[str] = ()) -> list[ShowVideo]:
        """Cached videos if we have them, otherwise search now."""
        cached = self.cached(setlist_id, limit, songs)
        if cached is not None:
            return cached
        setlist = self.session.get(Setlist, setlist_id)
        if setlist is None:
            raise KeyError(setlist_id)
        return rank_for_songs(self.search_show(setlist), songs, limit)

    def backfill(self, artist_mbid: str, limit: int, today: date | None = None) -> int:
        """Search up to `limit` never-searched past shows, newest first."""
        has_live_songs = exists().where(
            SetlistSong.setlist_id == Setlist.id, SetlistSong.is_tape.is_(False)
        )
        already_searched = exists().where(VideoSearch.setlist_id == Setlist.id)
        todo = self.session.scalars(
            select(Setlist)
            .where(
                Setlist.artist_mbid == artist_mbid,
                Setlist.event_date <= (today or date.today()),
                has_live_songs,
                ~already_searched,
            )
            .options(selectinload(Setlist.venue))
            .order_by(Setlist.event_date.desc())
            .limit(limit)
        ).all()
        for setlist in todo:
            self.search_show(setlist)
        return len(todo)

    # ---- re-scoring (free) -------------------------------------------------

    def rescore(self) -> int:
        """Re-run score_video() on every stored candidate. Uses no quota."""
        rows = self.session.scalars(
            select(ShowVideo).options(
                selectinload(ShowVideo.video),
            )
        ).all()
        setlists = {
            s.id: s
            for s in self.session.scalars(
                select(Setlist)
                .where(Setlist.id.in_(list({r.setlist_id for r in rows})))
                .options(selectinload(Setlist.venue))
            )
        }
        for row in rows:
            result = score_video(
                _to_youtube_video(row.video), show_context(setlists[row.setlist_id])
            )
            row.score = result.score
            row.reasons = "\n".join(result.reasons)
        self.session.commit()
        return len(rows)
