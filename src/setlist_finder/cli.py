"""Command-line entry point.

uv run python -m setlist_finder init-db   # create tables
uv run python -m setlist_finder ingest    # fetch all Strokes setlists into the DB
uv run python -m setlist_finder stats     # quick look at what's in the DB
uv run python -m setlist_finder match "Eternal Summer" "Hard to Explain" --videos
uv run python -m setlist_finder videos --limit 90   # search YouTube for un-searched shows
uv run python -m setlist_finder videos --rescore    # re-rank stored videos (free)
uv run python -m setlist_finder videos --refresh    # re-fetch stored videos' details (~1 unit/50)
uv run python -m setlist_finder add-video https://youtu.be/KJWWMTQxPyE 348bd9b --pro  # by hand
uv run python -m setlist_finder pro-shot --file data/pro_shot_reviews.csv  # reviewed labels
uv run python -m setlist_finder event-names data/event_names.csv  # "Austin City Limits", ...
uv run python -m setlist_finder serve --reload      # web API on http://127.0.0.1:8000
"""

import argparse
import csv
import logging
import sys
from contextlib import nullcontext
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from setlist_finder import STROKES_MBID
from setlist_finder.config import get_settings
from setlist_finder.db import init_db, make_engine, session_scope
from setlist_finder.ingest import SetlistIngester
from setlist_finder.matching import SetlistIndex, UnknownSongError
from setlist_finder.models import Setlist, SetlistSong, Song, Video
from setlist_finder.quota import DailyQuota, QuotaExceeded
from setlist_finder.setlistfm import SetlistFmClient
from setlist_finder.videos import VideoFinder
from setlist_finder.youtube.client import YouTubeClient
from setlist_finder.youtube.scoring import MIN_SCORE
from setlist_finder.youtube.text import parse_video_id


def cmd_init_db(_: argparse.Namespace) -> None:
    init_db(make_engine())
    print("Tables created.")


def cmd_ingest(args: argparse.Namespace) -> None:
    settings = get_settings()
    engine = make_engine()
    init_db(engine)
    quota = DailyQuota(engine, "setlistfm", settings.setlistfm_daily_limit)
    try:
        with (
            SetlistFmClient(
                settings.setlistfm_api_key,
                min_interval_s=settings.setlistfm_min_interval_s,
                quota=quota,
            ) as client,
            session_scope(engine) as session,
        ):
            stats = SetlistIngester(session).ingest(client.iter_artist_setlists(args.artist_mbid))
    except QuotaExceeded as exc:
        raise SystemExit(f"Stopped: {exc} Progress so far is saved; re-run later.") from exc
    print(
        f"Done: {stats.total} setlists ({stats.inserted} new, "
        f"{stats.updated} updated, {stats.unchanged} unchanged)."
    )


def cmd_stats(args: argparse.Namespace) -> None:
    engine = make_engine()
    with session_scope(engine) as session:
        n_shows, first, last = session.execute(
            select(func.count(), func.min(Setlist.event_date), func.max(Setlist.event_date))
        ).one()
        n_songs = session.scalar(select(func.count()).select_from(Song))
        print(f"{n_shows} shows from {first} to {last}, {n_songs} distinct songs.\n")

        plays = func.count(SetlistSong.setlist_id).label("plays")
        top = session.execute(
            select(Song.name, plays)
            .join(SetlistSong, SetlistSong.song_id == Song.id)
            .where(SetlistSong.is_tape.is_(False))
            .group_by(Song.id)
            .order_by(plays.desc())
            .limit(args.top)
        ).all()
        print(f"Top {args.top} most-played songs:")
        for name, count in top:
            print(f"  {count:5d}  {name}")


def make_youtube_client(engine) -> YouTubeClient:
    settings = get_settings()
    quota = DailyQuota(
        engine, "youtube", settings.youtube_daily_units, ZoneInfo(settings.youtube_quota_tz)
    )
    return YouTubeClient(settings.youtube_api_key, quota=quota)


def print_videos(
    finder: VideoFinder, setlist_id: str, songs: tuple[str, ...], search: bool
) -> None:
    try:
        if search:
            videos = finder.find(setlist_id, songs=songs)
        else:
            videos = finder.cached(setlist_id, songs=songs)
    except QuotaExceeded as exc:
        print(f"    video: (not searched: {exc})")
        return
    if videos is None:
        print("    video: (not searched yet)")
    elif not videos:
        print("    video: none found")
    for sv in videos or []:
        print(f"    video [{sv.score:.2f}]: {sv.video.title}")
        print(f"      {sv.video.url}")


def cmd_videos(args: argparse.Namespace) -> None:
    engine = make_engine()
    init_db(engine)
    with session_scope(engine) as session:
        if args.rescore:
            n = VideoFinder(session).rescore()
            print(f"Re-scored {n} stored candidates (no quota used).")
            return
        with make_youtube_client(engine) as client:
            if args.refresh:
                refreshed, gone = VideoFinder(session, client).refresh_details()
                n = VideoFinder(session).rescore()
                print(f"Refreshed {refreshed} videos ({gone} gone/private); re-scored {n}.")
                return
            try:
                n = VideoFinder(session, client).backfill(args.artist_mbid, args.limit)
            except QuotaExceeded as exc:
                raise SystemExit(f"Stopped: {exc} Searches so far are saved.") from exc
        print(f"Searched YouTube for {n} shows.")


def cmd_add_video(args: argparse.Namespace) -> None:
    """Attach a video found by a person to a show (1 unit: fetches its details)."""
    try:
        video_id = parse_video_id(args.video)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    engine = make_engine()
    init_db(engine)
    with session_scope(engine) as session:
        setlist = session.get(Setlist, args.show_id)
        if setlist is None:
            raise SystemExit(f"No show with setlist id {args.show_id!r}.")
        with make_youtube_client(engine) as client:
            found = client.videos([video_id])
        if not found:
            raise SystemExit(f"YouTube has no public video {video_id!r}.")
        pro_shot = True if args.pro else False if args.not_pro else None
        row = VideoFinder(session).add_manual(setlist, found[0], pro_shot=pro_shot)
        shown = (
            "shown" if row.score >= MIN_SCORE else "hidden: YouTube won't play it on other sites"
        )
        print(f"Added {found[0].title!r} to {setlist.event_date} ({shown}).")


def read_pro_shot_reviews(path: str) -> dict[str, bool | None]:
    """video id -> True/False from a reviews CSV ("unsure" -> None: leave to the guess)."""
    with open(path, encoding="utf-8", newline="") as f:
        lines = (line for line in f if not line.startswith("#"))
        verdicts = {"yes": True, "no": False, "unsure": None}
        return {row["video_id"]: verdicts[row["pro_shot"]] for row in csv.DictReader(lines)}


def cmd_pro_shot(args: argparse.Namespace) -> None:
    """Mark videos as pro-shot or not by hand (no quota: only changes our DB)."""
    if args.file:
        labels = read_pro_shot_reviews(args.file)
    else:
        value = None if args.auto else not args.no
        try:
            labels = {parse_video_id(v): value for v in args.videos}
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    engine = make_engine()
    init_db(engine)
    with session_scope(engine) as session:
        found = 0
        for video_id, value in labels.items():
            if video := session.get(Video, video_id):
                video.pro_shot = value
                found += 1
    print(f"Updated {found} of {len(labels)} videos ({len(labels) - found} not in this database).")


def read_event_names(path: str) -> dict[str, str | None]:
    """setlist id -> event name from a CSV (blank name = none)."""
    with open(path, encoding="utf-8", newline="") as f:
        lines = (line for line in f if not line.startswith("#"))
        return {row["setlist_id"]: row["event"].strip() or None for row in csv.DictReader(lines)}


def cmd_event_names(args: argparse.Namespace) -> None:
    """Give shows the names people know them by (setlist.fm only has the venue)."""
    names = read_event_names(args.file)
    engine = make_engine()
    init_db(engine)
    with session_scope(engine) as session:
        found = 0
        for setlist_id, name in names.items():
            if setlist := session.get(Setlist, setlist_id):
                setlist.event_name = name
                found += 1
    print(f"Named {found} of {len(names)} shows ({len(names) - found} not in this database).")


def cmd_match(args: argparse.Namespace) -> None:
    engine = make_engine()
    init_db(engine)
    with session_scope(engine) as session:
        index = SetlistIndex.from_db(session, args.artist_mbid)
    try:
        song_ids = index.resolve(args.songs)
    except UnknownSongError as exc:
        raise SystemExit(str(exc)) from exc

    print("Song weights (rarer = higher):")
    for song_id in song_ids:
        song = index.songs[song_id]
        print(f"  {song.weight:4.2f}  {song.name}  (played at {song.play_count} shows)")
    print()

    with (
        session_scope(engine) as session,
        make_youtube_client(engine) if args.videos else nullcontext() as client,
    ):
        finder = VideoFinder(session, client)
        for rank, m in enumerate(index.match(song_ids, limit=args.limit), start=1):
            s = m.show
            where = ", ".join(x for x in (s.venue, s.city, s.country) if x)
            print(f"{rank:2d}. {s.event_date}  {where}")
            print(
                f"    coverage {m.coverage:4.0%}  jaccard {m.jaccard:.2f}  {len(s.song_ids)} songs"
            )
            print(f"    played:  {', '.join(m.matched)}")
            if m.missing:
                print(f"    missing: {', '.join(m.missing)}")
            print(f"    {s.url}")
            print_videos(finder, s.id, m.matched, search=args.videos)


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn  # imported here so other commands don't pay for it

    uvicorn.run(
        "setlist_finder.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
    )


def main() -> None:
    # Shared options, accepted after any subcommand (e.g. `ingest -v`).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", help="show progress logs")

    parser = argparse.ArgumentParser(prog="setlist-finder")
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("init-db", parents=[common], help="create database tables")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser(
        "ingest", parents=[common], help="fetch setlists from setlist.fm into the database"
    )
    p.add_argument("--artist-mbid", default=STROKES_MBID, help="MusicBrainz artist id")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("stats", parents=[common], help="summarize what's in the database")
    p.add_argument("--top", type=int, default=15)
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("match", parents=[common], help="find shows that best match some songs")
    p.add_argument("songs", nargs="+", help='song names, e.g. "Slow Animals"')
    p.add_argument("--limit", type=int, default=10)
    p.add_argument(
        "--videos",
        action="store_true",
        help="search YouTube for results not searched yet (100 quota units each)",
    )
    p.add_argument("--artist-mbid", default=STROKES_MBID, help="MusicBrainz artist id")
    p.set_defaults(func=cmd_match)

    p = sub.add_parser("videos", parents=[common], help="find YouTube videos for shows")
    p.add_argument("--limit", type=int, default=20, help="max shows to search (~101 units each)")
    p.add_argument("--rescore", action="store_true", help="re-score stored videos, no API calls")
    p.add_argument(
        "--refresh", action="store_true", help="re-fetch stored videos' details, then re-score"
    )
    p.add_argument("--artist-mbid", default=STROKES_MBID, help="MusicBrainz artist id")
    p.set_defaults(func=cmd_videos)

    p = sub.add_parser("add-video", parents=[common], help="attach a video to a show by hand")
    p.add_argument("video", help="YouTube link or video id")
    p.add_argument("show_id", help="setlist.fm setlist id (end of the setlist page's URL)")
    pro = p.add_mutually_exclusive_group()
    pro.add_argument("--pro", action="store_true", help="mark as filmed by festival/TV cameras")
    pro.add_argument("--not-pro", action="store_true", help="mark as not pro-shot")
    p.set_defaults(func=cmd_add_video)

    p = sub.add_parser("pro-shot", parents=[common], help="mark videos as pro-shot by hand")
    p.add_argument("videos", nargs="*", help="YouTube links or ids")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--no", action="store_true", help="mark as not pro-shot")
    which.add_argument("--auto", action="store_true", help="forget the mark; guess again")
    which.add_argument("--file", help="apply a reviews CSV (data/pro_shot_reviews.csv)")
    p.set_defaults(func=cmd_pro_shot)

    p = sub.add_parser("event-names", parents=[common], help="name shows (festivals, TV)")
    p.add_argument("file", help="CSV of setlist_id,event (data/event_names.csv)")
    p.set_defaults(func=cmd_event_names)

    p = sub.add_parser("serve", parents=[common], help="run the web API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true", help="restart on code changes (dev)")
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    # Windows pipes default to cp1252, which garbles names like "São Paulo".
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args.func(args)


if __name__ == "__main__":
    main()
