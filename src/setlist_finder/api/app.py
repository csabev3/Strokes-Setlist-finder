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
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, selectinload, sessionmaker

from setlist_finder import STROKES_MBID
from setlist_finder.api.schemas import (
    Health,
    MatchOut,
    MatchResponse,
    SetlistSongOut,
    ShowDetail,
    ShowOut,
    SongOut,
    VideoOut,
    VideosResponse,
)
from setlist_finder.config import get_settings
from setlist_finder.db import init_db, make_engine
from setlist_finder.matching import SetlistIndex, Show, SongInfo
from setlist_finder.models import Setlist, SetlistSong, ShowVideo
from setlist_finder.quota import DailyQuota, QuotaExceeded
from setlist_finder.videos import VideoFinder, rank_for_songs
from setlist_finder.youtube.client import YouTubeClient, YouTubeError
from setlist_finder.youtube.scoring import looks_like_full_show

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


def video_out(sv: ShowVideo) -> VideoOut:
    v = sv.video
    return VideoOut(
        id=v.id,
        url=v.url,
        title=v.title,
        channel=v.channel,
        published_at=v.published_at,
        duration_s=v.duration_s,
        score=sv.score,
        full_show=looks_like_full_show(v.title, v.duration_s),
        reasons=sv.reasons.splitlines(),
    )


def show_out(show: Show) -> ShowOut:
    return ShowOut(
        id=show.id,
        date=show.event_date,
        venue=show.venue,
        city=show.city,
        country=show.country,
        tour=show.tour,
        setlist_url=show.url,
    )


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
        title="Strokes Setlist Finder",
        description="Find the Strokes concerts whose setlists best match the songs you pick. "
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

    @app.get("/api/match", response_model=MatchResponse)
    def match(
        song_ids: Annotated[list[int], Query(min_length=1, max_length=MAX_PICKS)],
        index: IndexDep,
        session: SessionDep,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> MatchResponse:
        """Shows ranked by how well they match the picked songs, with any cached videos."""
        try:
            results = index.match(song_ids, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        videos = VideoFinder(session).cached_many([m.show.id for m in results])
        return MatchResponse(
            songs=[song_out(index.songs[i]) for i in dict.fromkeys(song_ids)],
            results=[
                MatchOut(
                    show=show_out(m.show),
                    coverage=round(m.coverage, 4),
                    jaccard=round(m.jaccard, 4),
                    song_count=len(m.show.song_ids),
                    matched=list(m.matched),
                    missing=list(m.missing),
                    videos_searched=m.show.id in videos,
                    videos=[
                        video_out(sv) for sv in rank_for_songs(videos.get(m.show.id, []), m.matched)
                    ],
                )
                for m in results
            ],
        )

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
            venue=venue.name if venue else None,
            city=venue.city if venue else None,
            country=venue.country if venue else None,
            tour=setlist.tour_name,
            setlist_url=setlist.url,
            songs=[
                SetlistSongOut(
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

        def respond(videos: list[ShowVideo] | None, note: str | None = None) -> VideosResponse:
            return VideosResponse(
                setlist_id=setlist_id,
                searched=videos is not None,
                videos=[video_out(sv) for sv in videos or []],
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

    # The web page. Mounted last so the /api routes above take priority.
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")

    return app
