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
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased, selectinload

from setlist_finder.models import Setlist, SetlistSong, ShowVideo, Video, VideoSearch
from setlist_finder.youtube.chapters import (
    chapter_for_show,
    chapter_for_song,
    is_show_compilation,
    parse_chapters,
)
from setlist_finder.youtube.client import YouTubeClient, YouTubeVideo
from setlist_finder.youtube.scoring import (
    MIN_SCORE,
    ShowContext,
    looks_like_full_show,
    score_video,
)
from setlist_finder.youtube.text import normalize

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


@dataclass(frozen=True)
class SongMoment:
    song: str
    start_s: int


@dataclass(frozen=True)
class VideoPick:
    """A stored video chosen for a user's search, plus where to start playing it."""

    show_video: ShowVideo
    full_show: bool
    start_s: int | None = None  # where the player should start, if we know
    start_label: str | None = None  # what's at start_s, e.g. "Killing Lies"
    song_moments: tuple[SongMoment, ...] = field(default=())  # chapters for picked songs

    # Shortcuts so a pick can be used like the ShowVideo it wraps.
    @property
    def video(self) -> Video:
        return self.show_video.video

    @property
    def video_id(self) -> str:
        return self.show_video.video_id

    @property
    def score(self) -> float:
        return self.show_video.score


def pick_video(sv: ShowVideo, songs: list[str], event_date: date | None) -> VideoPick:
    """Work out where to start a video for these songs, from its description chapters."""
    video = sv.video
    chapters = parse_chapters(video.description)
    compilation = is_show_compilation(chapters)
    show_chapter = chapter_for_show(chapters, event_date) if event_date and compilation else None

    moments = []
    if not compilation:  # in a show compilation, chapters are shows, not songs
        for song in songs:
            if chapter := chapter_for_song(chapters, song):
                moments.append(SongMoment(song, chapter.start_s))

    start_s = start_label = None
    if len(songs) == 1 and moments:
        start_s, start_label = moments[0].start_s, moments[0].song
    elif show_chapter:
        start_s, start_label = show_chapter.start_s, show_chapter.label
    return VideoPick(
        show_video=sv,
        full_show=looks_like_full_show(video.title, video.duration_s),
        start_s=start_s,
        start_label=start_label,
        song_moments=tuple(sorted(moments, key=lambda m: m.start_s)),
    )


def rank_for_songs(
    videos: Iterable[ShowVideo],
    songs: Iterable[str] = (),
    limit: int = 3,
    event_date: date | None = None,
) -> list[VideoPick]:
    """Order a show's videos for the songs a user picked (`songs` = picks it played).

    - 1 song: a clip of that song first; then a video we can start at that song
      (a chapter timestamp); then a full show; then by score.
    - 2+ songs: a full-show recording first, since one video covers them all
      (the one with the most of your songs timestamped wins); then clips that
      name one of the songs; then by score.

    Scores are stored per show; which songs a user picked is only known at query
    time, so this preference is applied here rather than baked into the score.
    """
    songs = list(songs)
    wanted = [f" {normalize(s)} " for s in songs]
    picks = [pick_video(sv, songs, event_date) for sv in videos]

    def names_a_song(p: VideoPick) -> bool:
        title = f" {normalize(p.video.title)} "
        return any(w in title for w in wanted)

    def key(p: VideoPick) -> tuple:
        if len(songs) >= 2:
            return (p.full_show, len(p.song_moments), names_a_song(p), p.score)
        if names_a_song(p) and not p.full_show:
            tier = 3  # a clip of the song itself
        elif p.start_s is not None:
            tier = 2  # can jump straight to the song / this show's part
        elif p.full_show:
            tier = 1  # the song is in there somewhere
        else:
            tier = 0
        return (tier, p.score)

    return sorted(picks, key=key, reverse=True)[:limit]


def _best_show_for_video():
    """SQL condition: this row is the video's best-scoring show.

    A video can come up in searches for several shows (e.g. a tour compilation);
    it's only shown for the show it matches best.
    """
    other = aliased(ShowVideo)
    best = (
        select(func.max(other.score)).where(other.video_id == ShowVideo.video_id).scalar_subquery()
    )
    return ShowVideo.score >= best


class VideoFinder:
    def __init__(self, session: Session, client: YouTubeClient | None = None) -> None:
        self.session = session
        self.client = client  # only needed for methods that call YouTube

    # ---- reading the cache (free) -------------------------------------------

    def cached(
        self, setlist_id: str, limit: int = 3, songs: Iterable[str] = ()
    ) -> list[VideoPick] | None:
        """Best accepted videos for a show, or None if it was never searched."""
        if self.session.get(VideoSearch, setlist_id) is None:
            return None
        setlist = self.session.get(Setlist, setlist_id)
        accepted = self.session.scalars(
            select(ShowVideo)
            .where(
                ShowVideo.setlist_id == setlist_id,
                ShowVideo.score >= MIN_SCORE,
                _best_show_for_video(),
            )
            .options(selectinload(ShowVideo.video))
        )
        return rank_for_songs(accepted, songs, limit, setlist.event_date if setlist else None)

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
                .where(
                    ShowVideo.setlist_id.in_(list(searched)),
                    ShowVideo.score >= MIN_SCORE,
                    _best_show_for_video(),
                )
                .options(selectinload(ShowVideo.video))
            )
            for row in rows:
                result[row.setlist_id].append(row)
        return result

    def video_status(self, setlist_ids: list[str]) -> dict[str, bool]:
        """For each *searched* show: True if it has a video. Un-searched shows are left out."""
        if not setlist_ids:
            return {}
        searched = set(
            self.session.scalars(
                select(VideoSearch.setlist_id).where(VideoSearch.setlist_id.in_(setlist_ids))
            )
        )
        with_video = set(
            self.session.scalars(
                select(ShowVideo.setlist_id)
                .where(
                    ShowVideo.setlist_id.in_(list(searched)),
                    ShowVideo.score >= MIN_SCORE,
                    _best_show_for_video(),
                )
                .distinct()
            )
        )
        return {sid: sid in with_video for sid in searched}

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

    def find(self, setlist_id: str, limit: int = 3, songs: Iterable[str] = ()) -> list[VideoPick]:
        """Cached videos if we have them, otherwise search now."""
        cached = self.cached(setlist_id, limit, songs)
        if cached is not None:
            return cached
        setlist = self.session.get(Setlist, setlist_id)
        if setlist is None:
            raise KeyError(setlist_id)
        self.search_show(setlist)
        # Read back through cached() so the same rules apply (e.g. a video that
        # matches another show better isn't shown here).
        return self.cached(setlist_id, limit, songs) or []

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
