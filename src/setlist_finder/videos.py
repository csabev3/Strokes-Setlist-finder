"""Find, score and cache YouTube videos for concerts.

Quota budget: one search (100 units) + one details call (1 unit) per show,
so ~95 shows/day on YouTube's free 10,000 units. Hence:
  - every search is recorded in `video_searches`, even with zero results,
    so a show is never searched twice by accident;
  - raw video details are stored in `videos`, so `rescore()` can re-rank
    every candidate after the scoring rules change, at no quota cost;
  - `backfill()` works through un-searched shows, newest first (newer shows
    have more footage), and is meant to run once a day;
  - shows in the same city within RELATED_DAYS of each other (festival
    weekends, two nights at one venue) get near-identical search results, so
    each one's candidates are also scored for the others. YouTube returns a
    slightly different top 15 every time, and the right video for one night
    often only turns up in the search for the other.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased, selectinload

from setlist_finder.models import Setlist, SetlistSong, ShowVideo, Venue, Video, VideoSearch
from setlist_finder.youtube.chapters import (
    chapter_for_show,
    chapter_for_song,
    is_show_compilation,
    is_tracklist,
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

RELATED_DAYS = 31


def show_context(setlist: Setlist) -> ShowContext:
    venue = setlist.venue
    return ShowContext(
        event_date=setlist.event_date,
        venue=venue.name if venue else None,
        city=venue.city if venue else None,
        songs=tuple(ss.song.name for ss in setlist.songs if not ss.is_tape),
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
        category_id=v.category_id,
        # None = not checked yet; embed_blocked = a visitor's player couldn't play it
        embeddable=v.embeddable is not False and not v.embed_blocked,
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
    # Picked songs absent from the video's own tracklist (only known when it has one)
    missing_songs: tuple[str, ...] = field(default=())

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

    found = {m.song for m in moments}
    missing = tuple(s for s in songs if s not in found) if is_tracklist(chapters) else ()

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
        missing_songs=missing,
    )


def _names_a_song(pick: VideoPick, songs: list[str]) -> bool:
    title = f" {normalize(pick.video.title)} "
    return any(f" {normalize(s)} " in title for s in songs)


def song_tier(pick: VideoPick, songs: list[str]) -> int:
    """How well a video serves the picked songs (`songs` = picks the show played), 0-3.

    1 song:   3 a clip of that song; 2 a video we can start at that song (a
              chapter timestamp); 1 a full show (it's in there somewhere); 0 other.
    2+ songs: 3 a full show with your songs timestamped; 2 a full show, since one
              video covers them all; 1 a clip naming one of the songs, or a
              recording whose tracklist has only some of them; 0 other.

    A "full show" whose own tracklist lacks your songs (say it stops before the
    encore) doesn't count as covering them.
    """
    complete = pick.full_show and not pick.missing_songs
    if len(songs) >= 2:
        if complete:
            return 3 if pick.song_moments else 2
        if pick.song_moments or _names_a_song(pick, songs):
            return 1
        return 0
    if _names_a_song(pick, songs) and not pick.full_show:
        return 3
    if pick.start_s is not None:
        return 2
    return 1 if complete else 0


def rank_for_songs(
    videos: Iterable[ShowVideo],
    songs: Iterable[str] = (),
    limit: int = 3,
    event_date: date | None = None,
) -> list[VideoPick]:
    """Order a show's videos for the songs a user picked: song_tier(), then the
    number of your songs timestamped, then score.

    Scores are stored per show; which songs a user picked is only known at query
    time, so this preference is applied here rather than baked into the score.
    """
    songs = list(songs)
    picks = [pick_video(sv, songs, event_date) for sv in videos]
    picks.sort(key=lambda p: (song_tier(p, songs), len(p.song_moments), p.score), reverse=True)
    return picks[:limit]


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

    def video_status(self, matched: dict[str, list[str]]) -> dict[str, int | None]:
        """How well each *searched* show's best video fits its matched songs.

        `matched` maps show id -> the picked songs it played. Returns show id ->
        song_tier() of its best video (0-3), or None if it has no video.
        Un-searched shows are left out.
        """
        if not matched:
            return {}
        searched = set(
            self.session.scalars(
                select(VideoSearch.setlist_id).where(VideoSearch.setlist_id.in_(list(matched)))
            )
        )
        status: dict[str, int | None] = dict.fromkeys(searched)
        rows = self.session.execute(
            select(ShowVideo, Setlist.event_date)
            .join(Setlist, Setlist.id == ShowVideo.setlist_id)
            .where(
                ShowVideo.setlist_id.in_(list(searched)),
                ShowVideo.score >= MIN_SCORE,
                _best_show_for_video(),
            )
            .options(selectinload(ShowVideo.video))
        )
        for sv, event_date in rows:
            songs = matched[sv.setlist_id]
            tier = song_tier(pick_video(sv, songs, event_date), songs)
            best = status[sv.setlist_id]
            status[sv.setlist_id] = tier if best is None else max(best, tier)
        return status

    # ---- calling YouTube (costs quota) ------------------------------------

    def related_shows(self, setlist: Setlist) -> list[Setlist]:
        """Other shows in the same city within RELATED_DAYS (e.g. both Coachella weekends)."""
        if setlist.venue is None or not setlist.venue.city:
            return []
        window = timedelta(days=RELATED_DAYS)
        return list(
            self.session.scalars(
                select(Setlist)
                .join(Venue, Venue.id == Setlist.venue_id)
                .where(
                    Setlist.id != setlist.id,
                    Setlist.artist_mbid == setlist.artist_mbid,
                    Venue.city == setlist.venue.city,
                    Setlist.event_date.between(
                        setlist.event_date - window, setlist.event_date + window
                    ),
                )
                .options(selectinload(Setlist.venue))
            )
        )

    def _store_scores(self, setlist: Setlist, videos: Iterable[YouTubeVideo]) -> list[ShowVideo]:
        """Score videos for one show and save the results (replacing old scores)."""
        context = show_context(setlist)
        rows = []
        for yt in videos:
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
        return rows

    def _candidates(self, setlist_ids: list[str]) -> list[YouTubeVideo]:
        """Every stored video that came up for any of these shows."""
        if not setlist_ids:
            return []
        videos = self.session.scalars(
            select(Video)
            .join(ShowVideo, ShowVideo.video_id == Video.id)
            .where(ShowVideo.setlist_id.in_(setlist_ids))
            .distinct()
        )
        return [_to_youtube_video(v) for v in videos]

    def search_show(self, setlist: Setlist) -> list[ShowVideo]:
        """Search YouTube for one show, store and score every result. ~101 units.

        Results are also scored for related shows, and their stored candidates
        for this show (free: no extra YouTube calls).
        """
        if self.client is None:
            raise RuntimeError("VideoFinder needs a YouTubeClient to search.")
        query = build_query(setlist)
        ids = self.client.search(query, published_after=setlist.event_date)
        found = self.client.videos(ids)
        log.info("%s: %r -> %d videos", setlist.event_date, query, len(found))
        for yt in found:
            self.session.merge(Video(**yt.model_dump()))

        related = self.related_shows(setlist)
        found_ids = {yt.id for yt in found}
        borrowed = [v for v in self._candidates([s.id for s in related]) if v.id not in found_ids]
        rows = self._store_scores(setlist, [*found, *borrowed])
        for other in related:
            self._store_scores(other, found)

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

    def refresh_details(self) -> tuple[int, int]:
        """Re-fetch details of every stored video, 50 per 1-unit call.

        Picks up fields added later (category, embeddable) and videos that were
        deleted or made private since (marked not embeddable, so they're hidden).
        Returns (refreshed, gone). Run rescore() afterwards.
        """
        if self.client is None:
            raise RuntimeError("VideoFinder needs a YouTubeClient to refresh videos.")
        ids = list(self.session.scalars(select(Video.id).order_by(Video.id)))
        refreshed = gone = 0
        for i in range(0, len(ids), 50):
            batch = ids[i : i + 50]
            found = {yt.id: yt for yt in self.client.videos(batch)}
            for video_id in batch:
                if video_id in found:
                    self.session.merge(Video(**found[video_id].model_dump()))
                    refreshed += 1
                else:
                    self.session.get(Video, video_id).embeddable = False
                    gone += 1
            self.session.commit()
        return refreshed, gone

    # ---- re-scoring (free) -------------------------------------------------

    def mark_unplayable(self, video_id: str) -> bool:
        """Hide a video a visitor's player couldn't play; re-score it everywhere.

        Returns False if we don't have this video.
        """
        video = self.session.get(Video, video_id)
        if video is None:
            return False
        video.embed_blocked = True
        yt = _to_youtube_video(video)
        rows = self.session.scalars(
            select(ShowVideo)
            .where(ShowVideo.video_id == video_id)
            .options(selectinload(ShowVideo.setlist).selectinload(Setlist.venue))
        )
        for row in rows:
            result = score_video(yt, show_context(row.setlist))
            row.score = result.score
            row.reasons = "\n".join(result.reasons)
        self.session.commit()
        return True

    def share_related(self) -> int:
        """Score each searched show's candidates for its related shows too. Uses no quota.

        Catches up shows searched before candidates were shared. Returns new rows.
        """
        searched = self.session.scalars(
            select(Setlist)
            .join(VideoSearch, VideoSearch.setlist_id == Setlist.id)
            .options(selectinload(Setlist.venue))
        ).all()
        added = 0
        for setlist in searched:
            have = set(
                self.session.scalars(
                    select(ShowVideo.video_id).where(ShowVideo.setlist_id == setlist.id)
                )
            )
            related = [s.id for s in self.related_shows(setlist)]
            new = [v for v in self._candidates(related) if v.id not in have]
            self._store_scores(setlist, new)
            added += len(new)
        self.session.commit()
        return added

    def rescore(self) -> int:
        """Re-run score_video() on every stored candidate. Uses no quota."""
        self.share_related()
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
                .options(
                    selectinload(Setlist.venue),
                    selectinload(Setlist.songs).selectinload(SetlistSong.song),
                )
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
