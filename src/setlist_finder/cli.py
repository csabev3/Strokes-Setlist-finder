"""Command-line entry point.

uv run python -m setlist_finder init-db   # create tables
uv run python -m setlist_finder ingest    # fetch all Strokes setlists into the DB
uv run python -m setlist_finder stats     # quick look at what's in the DB
"""

import argparse
import logging

from sqlalchemy import func, select

from setlist_finder import STROKES_MBID
from setlist_finder.config import get_settings
from setlist_finder.db import init_db, make_engine, session_scope
from setlist_finder.ingest import SetlistIngester
from setlist_finder.models import Setlist, SetlistSong, Song
from setlist_finder.quota import DailyQuota, QuotaExceeded
from setlist_finder.setlistfm import SetlistFmClient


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

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args.func(args)


if __name__ == "__main__":
    main()
