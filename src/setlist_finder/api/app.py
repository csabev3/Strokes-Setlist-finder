"""FastAPI application.

Run:   uv run python -m setlist_finder serve      (docs at http://127.0.0.1:8000/docs)

`create_app()` is a factory: the database engine and YouTube client are passed
in, so tests can use SQLite and a fake YouTube without touching real services.

Protecting the YouTube quota: /api/match only returns *cached* videos. The
first request to /api/shows/{id}/videos searches YouTube, and the result is
cached forever, so each show costs at most one search, ever, no matter how
many people use the site. A per-show lock stops two simultaneous requests
from paying for the same search twice.
"""

import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path as FilePath
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.staticfiles import StaticFiles
from sqlalchemy import exists, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, selectinload, sessionmaker

from setlist_finder import STROKES_MBID
from setlist_finder.api.schemas import (
    Filters,
    GapOut,
    Health,
    MatchOut,
    MatchResponse,
    NameCount,
    SetlistSongOut,
    ShowDetail,
    ShowOut,
    ShowVideoOut,
    SimilarShow,
    SongDetail,
    SongMomentOut,
    SongNoteOut,
    SongOut,
    VideoOut,
    VideosResponse,
    YearPlays,
)
from setlist_finder.config import get_settings
from setlist_finder.db import init_db, make_engine
from setlist_finder.matching import POSITIONS, SetlistIndex, Show, ShowFilter, SongInfo
from setlist_finder.models import Setlist, SetlistSong
from setlist_finder.quota import DailyQuota, QuotaExceeded
from setlist_finder.videos import VideoFinder, VideoPick, rank_for_songs
from setlist_finder.youtube.client import YouTubeClient, YouTubeError

WEB_DIR = FilePath(__file__).parent.parent / "web"  # index.html, app.js, style.css
MAX_PICKS = 10
VIDEOS_PER_SHOW = 3

YouTubeFactory = Callable[[], YouTubeClient | None]


class IndexCache:
    """Keeps the in-memory SetlistIndex, reloading it from the DB every `ttl_s` seconds.

    A separate `ingest` run updates the database; this picks the changes up
    without restarting the server.
    """

    def __init__(
        self,
        session_factory: sessionmaker,
        artist_mbid: str,
        ttl_s: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._artist_mbid = artist_mbid
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._index: SetlistIndex | None = None
        self._loaded_at = 0.0

    def get(self) -> SetlistIndex:
        with self._lock:
            if self._index is None or self._clock() - self._loaded_at > self._ttl_s:
                with self._session_factory() as session:
                    self._index = SetlistIndex.from_db(session, self._artist_mbid)
                self._loaded_at = self._clock()
            return self._index


def default_youtube_factory(engine: Engine) -> YouTubeFactory:
    settings = get_settings()
    if not settings.youtube_api_key:
        return lambda: None
    quota = DailyQuota(
        engine, "youtube", settings.youtube_daily_units, ZoneInfo(settings.youtube_quota_tz)
    )
    return lambda: YouTubeClient(settings.youtube_api_key, quota=quota)


# ---- converting internal objects to API responses -----------------------------


def song_out(song: SongInfo) -> SongOut:
    return SongOut(
        id=song.id, name=song.name, play_count=song.play_count, weight=round(song.weight, 3)
    )


def video_out(pick: VideoPick) -> VideoOut:
    v = pick.video
    return VideoOut(
        id=v.id,
        url=v.url,
        title=v.title,
        channel=v.channel,
        published_at=v.published_at,
        duration_s=v.duration_s,
        score=pick.score,
        full_show=pick.full_show,
        pro_shot=pick.pro_shot,
        start_s=pick.start_s,
        start_label=pick.start_label,
        song_moments=[SongMomentOut(song=m.song, start_s=m.start_s) for m in pick.song_moments],
        missing_songs=list(pick.missing_songs),
        reasons=pick.show_video.reasons.splitlines(),
    )


def show_out(show: Show) -> ShowOut:
    return ShowOut(
        id=show.id,
        date=show.event_date,
        event=show.event,
        venue=show.venue,
        city=show.city,
        country=show.country,
        tour=show.tour,
        setlist_url=show.url,
    )


def parse_positions(values: list[str]) -> dict[int, str]:
    """["12:opener", "40:encore"] -> {12: "opener", 40: "encore"}; 422 if malformed."""
    positions = {}
    for value in values:
        song_id, _, where = value.partition(":")
        if not song_id.isdigit() or where not in POSITIONS:
            raise HTTPException(
                422, f"position must look like 12:opener (one of {', '.join(POSITIONS)})"
            )
        positions[int(song_id)] = where
    return positions


def song_notes(
    session: Session, index: SetlistIndex, results: list, picked: set[int]
) -> dict[str, list[SongNoteOut]]:
    """Notes about the picked songs at each result show.

    Two sources: setlist.fm's own per-song notes ("Live debut", "First time
    since 2011", ...), and facts worked out from our data ("only time ever
    played live", "most recent performance").
    """
    out: dict[str, list[SongNoteOut]] = {m.show.id: [] for m in results}
    if not results:
        return out
    rows = session.execute(
        select(SetlistSong.setlist_id, SetlistSong.song_id, SetlistSong.info).where(
            SetlistSong.setlist_id.in_(list(out)),
            SetlistSong.song_id.in_(list(picked)),
            SetlistSong.info.is_not(None),
            SetlistSong.info != "",
        )
    )
    for setlist_id, song_id, info in rows:
        if song_id in index.songs:
            out[setlist_id].append(
                SongNoteOut(song=index.songs[song_id].name, note=info, source="setlist.fm")
            )
    for m in results:
        for name, note in index.song_notes(m.show, picked & m.show.song_ids):
            out[m.show.id].append(SongNoteOut(song=name, note=note, source="stats"))
    return out


# ---- the app -----------------------------------------------------------------


def create_app(
    engine: Engine | None = None,
    youtube_factory: YouTubeFactory | None = None,
    artist_mbid: str = STROKES_MBID,
    index_ttl_s: float = 600,
) -> FastAPI:
    engine = engine or make_engine()
    youtube_factory = youtube_factory or default_youtube_factory(engine)
    session_factory = sessionmaker(bind=engine)
    index_cache = IndexCache(session_factory, artist_mbid, ttl_s=index_ttl_s)
    search_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
    locks_guard = threading.Lock()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db(engine)  # create tables on first run
        yield
        engine.dispose()

    app = FastAPI(
        title="The Strokes Setlist Finder",
        description="Find the concerts by The Strokes whose setlists best match your songs. "
        "Setlist data from [setlist.fm](https://www.setlist.fm).",
        version="0.1.0",
        lifespan=lifespan,
    )

    def get_session() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    def get_index() -> SetlistIndex:
        return index_cache.get()

    # "Dependencies": FastAPI calls these for each request and passes the result in.
    IndexDep = Annotated[SetlistIndex, Depends(get_index)]
    SessionDep = Annotated[Session, Depends(get_session)]
    ShowId = Annotated[str, Path(max_length=32)]

    # ---- routes ---------------------------------------------------------------

    @app.get("/api/health", response_model=Health)
    def health(index: IndexDep) -> Health:
        return Health(status="ok", shows=len(index.shows), songs=len(index.songs))

    @app.get("/api/songs", response_model=list[SongOut])
    def list_songs(index: IndexDep) -> list[SongOut]:
        """Every song played live at least once, alphabetically (for the song picker)."""
        return [song_out(s) for s in sorted(index.songs.values(), key=lambda s: s.name.casefold())]

    @app.get("/api/songs/{song_id}", response_model=SongDetail)
    def song_detail(song_id: int, index: IndexDep, session: SessionDep) -> SongDetail:
        """One song's live history: debut, last time, plays per year, longest gap,
        where in the set it goes, and the best videos of it found so far."""
        try:
            stats = index.song_stats(song_id)
        except KeyError:
            raise HTTPException(404, "Song not found (or never played live)") from None
        debut_note = session.scalar(
            select(SetlistSong.info).where(
                SetlistSong.setlist_id == stats.first.id, SetlistSong.song_id == song_id
            )
        )
        cover = session.scalar(
            select(exists().where(SetlistSong.song_id == song_id, SetlistSong.is_cover.is_(True)))
        )
        shows = {s.id: s for s in stats.shows}
        videos = VideoFinder(session).song_videos(shows, stats.song.name)
        gap = stats.longest_gap
        return SongDetail(
            **song_out(stats.song).model_dump(),
            total_shows=stats.total_shows,
            cover=bool(cover),
            first=show_out(stats.first),
            debut_note=debut_note or None,
            last=show_out(stats.last),
            per_year=[YearPlays(year=y, plays=p, shows=n) for y, p, n in stats.per_year],
            longest_gap=gap
            and GapOut(days=gap.days, before=show_out(gap.before), after=show_out(gap.after)),
            openers=stats.openers,
            closers=stats.closers,
            encores=stats.encores,
            videos=[
                ShowVideoOut(show=show_out(shows[sid]), video=video_out(pick))
                for sid, pick in videos
            ],
        )

    @app.get("/api/filters", response_model=Filters)
    def filters(index: IndexDep) -> Filters:
        """Year range, countries and tours (with show counts), for the filter menus."""
        facets = index.facets()
        return Filters(
            year_min=facets.year_min,
            year_max=facets.year_max,
            countries=[NameCount(name=n, shows=c) for n, c in facets.countries],
            tours=[NameCount(name=n, shows=c) for n, c in facets.tours],
        )

    @app.get("/api/match", response_model=MatchResponse)
    def match(
        song_ids: Annotated[list[int], Query(min_length=1, max_length=MAX_PICKS)],
        index: IndexDep,
        session: SessionDep,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        offset: Annotated[int, Query(ge=0)] = 0,
        year_from: Annotated[int | None, Query(ge=1990, le=2100)] = None,
        year_to: Annotated[int | None, Query(ge=1990, le=2100)] = None,
        country: Annotated[str | None, Query(max_length=64)] = None,
        tour: Annotated[str | None, Query(max_length=255)] = None,
        full_show: bool = False,
        pro_shot: bool = False,
        exclude: Annotated[list[str] | None, Query(max_length=500)] = None,
        position: Annotated[list[str] | None, Query(max_length=MAX_PICKS)] = None,
    ) -> MatchResponse:
        """Shows ranked by how well they match the picked songs, with any cached videos.

        Ranking: match (coverage) first. Among shows with the same match, ones
        whose video best fits your songs come first (1 song: a clip of it or a
        timestamped full show; 2+ songs: a full show; pro-shot beats phone-filmed
        among equal fits), then any video, then ones
        not searched on YouTube yet, then ones known to have none; then weighted
        Jaccard; then most recent.

        `position` asks for a spot in the set, one per song: `position=12:opener`
        (opener, closer or encore). A show that played song 12 elsewhere counts as
        not playing it.

        Optional filters: `year_from`/`year_to` (inclusive), `country` and `tour`
        (exact names, as listed by /api/filters). `full_show` / `pro_shot`: only shows
        with a video that is a full show / pro-shot (both: a pro-shot full show).
        Those only know about shows already searched on YouTube. Page with
        `offset`/`limit`.

        For "load more", pass the show ids already on screen as `exclude` instead
        of an offset: rankings shift as YouTube gets searched (a show found to have
        no video drops), so a plain offset would repeat some shows and skip others.
        """
        if year_from is not None and year_to is not None and year_from > year_to:
            raise HTTPException(422, "year_from must not be after year_to")
        where = ShowFilter(
            year_from=year_from, year_to=year_to, country=country or None, tour=tour or None
        )
        positions = parse_positions(position or [])
        try:
            everything = index.match(song_ids, limit=None, where=where, positions=positions)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        finder = VideoFinder(session)
        status = finder.video_status({m.show.id: m.matched for m in everything})
        if full_show or pro_shot:
            everything = [
                m
                for m in everything
                if m.show.id in status and status[m.show.id].has(full_show, pro_shot)
            ]

        def video_rank(show_id: str) -> int:
            # A video made for your song(s) > any video > not searched yet > none;
            # pro-shot (festival/TV cameras) breaks ties between equally good fits.
            if show_id not in status:
                return 1  # not searched: might have one
            fit = status[show_id].fit
            return 0 if fit is None else 2 + fit

        def rank_key(m):
            return (
                round(m.coverage, 6),
                video_rank(m.show.id),
                m.jaccard,
                m.show.event_date,
            )

        everything.sort(key=rank_key, reverse=True)
        hidden = set(exclude or ())
        results = [m for m in everything if m.show.id not in hidden][offset : offset + limit]
        videos = finder.cached_many([m.show.id for m in results])
        notes = song_notes(session, index, results, set(song_ids))

        return MatchResponse(
            songs=[song_out(index.songs[i]) for i in dict.fromkeys(song_ids)],
            total=len(everything),
            full_matches=sum(1 for m in everything if m.coverage >= 0.9999),
            offset=offset,
            results=[
                MatchOut(
                    show=show_out(m.show),
                    coverage=round(m.coverage, 4),
                    jaccard=round(m.jaccard, 4),
                    song_count=len(m.show.song_ids),
                    matched=list(m.matched),
                    missing=list(m.missing),
                    misplaced=list(m.misplaced),
                    videos_searched=m.show.id in videos,
                    videos=[
                        video_out(p)
                        for p in rank_for_songs(
                            videos.get(m.show.id, []),
                            m.matched,
                            event_date=m.show.event_date,
                            want_full_show=full_show,
                            want_pro_shot=pro_shot,
                        )
                    ],
                    notes=notes.get(m.show.id, []),
                )
                for m in results
            ],
        )

    @app.get("/api/shows", response_model=list[ShowOut])
    def find_shows(
        q: Annotated[str, Query(min_length=1, max_length=100)],
        index: IndexDep,
        limit: Annotated[int, Query(ge=1, le=20)] = 6,
    ) -> list[ShowOut]:
        """Shows by name, venue, city, country or year: "$2 bill", "acl 2025", "lolla"."""
        return [show_out(s) for s in index.find_shows(q, limit)]

    @app.get("/api/shows/{setlist_id}/similar", response_model=list[SimilarShow])
    def similar_shows(
        setlist_id: ShowId,
        index: IndexDep,
        limit: Annotated[int, Query(ge=1, le=20)] = 5,
    ) -> list[SimilarShow]:
        """Shows with the closest whole setlist (rare songs count more)."""
        try:
            pairs = index.similar(setlist_id, limit)
        except KeyError:
            raise HTTPException(404, "Show not found (or it has no setlist)") from None
        return [
            SimilarShow(show=show_out(s), similarity=round(sim, 4), song_count=len(s.song_ids))
            for s, sim in pairs
        ]

    @app.get("/api/shows/{setlist_id}", response_model=ShowDetail)
    def show_detail(setlist_id: ShowId, session: SessionDep) -> ShowDetail:
        """One show's full setlist, in order."""
        setlist = session.scalar(
            select(Setlist)
            .where(Setlist.id == setlist_id)
            .options(
                selectinload(Setlist.venue),
                selectinload(Setlist.songs).selectinload(SetlistSong.song),  # 2 queries, not N
            )
        )
        if setlist is None:
            raise HTTPException(404, "Show not found")
        venue = setlist.venue
        return ShowDetail(
            id=setlist.id,
            date=setlist.event_date,
            event=setlist.event_name,
            venue=venue.name if venue else None,
            city=venue.city if venue else None,
            country=venue.country if venue else None,
            tour=setlist.tour_name,
            setlist_url=setlist.url,
            songs=[
                SetlistSongOut(
                    song_id=ss.song_id,
                    name=ss.song.name,
                    encore=ss.is_encore,
                    tape=ss.is_tape,
                    cover=ss.is_cover,
                    info=ss.info,
                )
                for ss in setlist.songs
            ],
        )

    @app.get("/api/shows/{setlist_id}/videos", response_model=VideosResponse)
    def show_videos(
        setlist_id: ShowId,
        index: IndexDep,
        session: SessionDep,
        song_ids: Annotated[list[int] | None, Query(max_length=MAX_PICKS)] = None,
    ) -> VideosResponse:
        """YouTube videos of a show. Searches YouTube the first time a show is asked for."""
        if session.get(Setlist, setlist_id) is None:
            raise HTTPException(404, "Show not found")
        songs = [index.songs[i].name for i in song_ids or [] if i in index.songs]

        def respond(videos: list[VideoPick] | None, note: str | None = None) -> VideosResponse:
            return VideosResponse(
                setlist_id=setlist_id,
                searched=videos is not None,
                videos=[video_out(p) for p in videos or []],
                note=note,
            )

        finder = VideoFinder(session)
        cached = finder.cached(setlist_id, VIDEOS_PER_SHOW, songs)
        if cached is not None:
            return respond(cached)

        with locks_guard:
            lock = search_locks[setlist_id]
        with lock:
            # Another request may have searched while we waited for the lock.
            cached = finder.cached(setlist_id, VIDEOS_PER_SHOW, songs)
            if cached is not None:
                return respond(cached)
            client = youtube_factory()
            if client is None:
                return respond(None, "YouTube search isn't configured on this server.")
            with client:
                finder.client = client
                try:
                    return respond(finder.find(setlist_id, VIDEOS_PER_SHOW, songs))
                except QuotaExceeded:
                    return respond(None, "Today's YouTube search quota is used up; try tomorrow.")
                except YouTubeError as exc:
                    raise HTTPException(502, f"YouTube search failed: {exc}") from exc

    @app.post("/api/videos/{video_id}/unplayable", status_code=204)
    def report_unplayable(
        video_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,16}$")],
        session: SessionDep,
    ) -> None:
        """The page's YouTube player said this video can't play on other sites.

        YouTube's API can't tell us that in advance (e.g. a record label blocks
        embedding of a video it claimed), so visitors' players report it, and the
        video is hidden from then on. No login, so anyone could report a video;
        a wrongly hidden one can be restored by clearing `videos.embed_blocked`.
        """
        if not VideoFinder(session).mark_unplayable(video_id):
            raise HTTPException(404, "Video not found")

    # The web page. Mounted last so the /api routes above take priority.
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")

    return app
