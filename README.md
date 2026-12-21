# Strokes Setlist Finder

Pick a few Strokes songs and find the concerts whose setlists match them best,
ranked by closeness, with a YouTube video of the show when one exists.

setlist.fm shows one concert, or one song's stats, at a time. This project pulls
every Strokes setlist into Postgres so you can query across all of them.

> **Status:** data pipeline done. Matching, YouTube search, API and frontend are next.

## How it works

```
setlist.fm API ──► SetlistFmClient ──► SetlistIngester ──► Postgres
                  (throttle + retry)    (idempotent upsert)
```

- **`setlistfm/client.py`**: pages through every setlist for an artist. It spaces
  requests at least 0.6 s apart to stay under setlist.fm's rate limit, and retries
  `429`/`5xx` responses with exponential backoff (it honours `Retry-After`).
- **`setlistfm/schemas.py`**: Pydantic models that check the JSON and turn it into
  typed objects (for example, `"23-10-2001"` becomes a `date`).
- **`ingest.py`**: saves setlists, venues and songs. Song names are normalized
  (case, curly quotes, spacing), so the same song always maps to one row. Re-running
  is safe: a setlist is only rewritten when its setlist.fm `versionId` changes.
- **`models.py`**: the schema (SQLAlchemy 2.0):

  | table           | one row per…                                          |
  |-----------------|-------------------------------------------------------|
  | `artists`       | artist (keyed by MusicBrainz ID)                       |
  | `venues`        | venue                                                  |
  | `songs`         | distinct song per artist                               |
  | `setlists`      | concert                                                |
  | `setlist_songs` | song played at a concert (position, encore, tape, cover) |

## Setup

You need [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env          # then paste your SETLISTFM_API_KEY into .env
docker compose up -d          # start local Postgres
uv sync                       # install dependencies
uv run python -m setlist_finder ingest -v   # fetch every Strokes setlist (~1 min)
uv run python -m setlist_finder stats       # see what was loaded
uv run pytest                 # run tests (offline, no API key needed)
```

Get a free setlist.fm API key at <https://www.setlist.fm/settings/api>.

## Credits

Setlist data comes from [setlist.fm](https://www.setlist.fm), used under their
[API terms](https://www.setlist.fm/help/terms) for non-commercial purposes.
Every concert links back to its setlist.fm page.
