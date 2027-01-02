# The Strokes Setlist Finder

[![CI](https://github.com/csabev3/Strokes-Setlist-finder/actions/workflows/ci.yml/badge.svg)](https://github.com/csabev3/Strokes-Setlist-finder/actions/workflows/ci.yml)

Pick a few songs by The Strokes and find the concerts whose setlists match them best,
ranked by closeness, with a YouTube video of the show when one exists.

setlist.fm shows one concert, or one song's stats, at a time. This project pulls
every Strokes setlist into Postgres so you can query across all of them.

> **Status:** works end to end locally (pipeline, matching, videos, API, web page),
> with the data in a free Neon Postgres database.

![Search: Reptilia as the opener, Last Nite as the closer, plus Bad Decisions](docs/screenshots/search.png)

| Show page (Austin City Limits 2025) | Song page (Ode to the Mets) |
|---|---|
| ![Show page with setlist, pro-shot full-show video and similar shows](docs/screenshots/show.png) | ![Song page with stats, plays per year and the best clips](docs/screenshots/song.png) |

**What you can do**
- Pick up to 10 songs and get every show ranked by how well it matches, rare songs counting more.
- Ask for a **spot in the set** per song (the ▾ on a chip): opener, closer or encore.
  "Reptilia · opener" only counts at shows that opened with it.
- Filter by years, country, tour, and shows with a **full-show** or **pro-shot** video.
- Watch the best YouTube video of each show, started at your song when the uploader timestamped it.
- Open a **show page** (search "$2 bill" or "coachella") with its setlist, videos and
  "Shows like this one", or a **song page** with its stats and best clips.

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
- **Monthly refresh** ([`.github/workflows/refresh.yml`](.github/workflows/refresh.yml)):
  a free GitHub Actions job runs `ingest` on the 1st of each month to pick up new shows, then
  searches YouTube for up to 10 of them. Quota use is counted in the database, so
  the job and the website share the same daily limits.
- **`models.py`**: the schema (SQLAlchemy 2.0):

  | table           | one row per…                                          |
  |-----------------|-------------------------------------------------------|
  | `artists`       | artist (keyed by MusicBrainz ID)                       |
  | `venues`        | venue                                                  |
  | `songs`         | distinct song per artist                               |
  | `setlists`      | concert                                                |
  | `setlist_songs` | song played at a concert (position, encore, tape, cover) |

### Matching (`matching.py`)

Each song gets a rarity weight, `ln((1 + N) / (1 + plays)) + 1` (smoothed IDF),
so a staple like "Hard to Explain" (~550 shows) is worth ~1.2 and a rarity like
"Eternal Summer" (11 shows) ~5. Shows are ranked by:

1. **Coverage:** weighted share of your picked songs the show played.
2. **Weighted Jaccard** (tie-breaker): how much of the show is your picks.

Coverage comes first, so a full concert with all your songs beats a short TV
spot with one. Intro tapes don't count. On the website, among shows that match
equally well, shows whose video best fits your picks come first: with one song,
a clip of that song, then a full show timestamped at it; with several, a full
show. Then any video, then shows not searched yet, then shows with none.

You can narrow results by year range, country and tour (`ShowFilter`), and ask for a
song's **spot in the set** (`positions={12: "opener"}`: opener, closer or encore). A
show that played it somewhere else counts as not playing it, and the result lists it
as *misplaced*, so the page can say "Last Nite (not closer)". Each result
also carries **notes** about your songs: setlist.fm's own notes ("Live debut",
"First time since 2011", "Crowd request") plus ones worked out from the data
("only time ever played live", "most recent performance").

```
$ uv run python -m setlist_finder match "Eternal Summer" "Ode to the Mets" "Hard to Explain"
 1. 2022-03-25  Autódromo de Interlagos, São Paulo, Brazil
    coverage 100%  jaccard 0.26  15 songs
    played:  Eternal Summer, Ode to the Mets, Hard to Explain
```

### YouTube videos (`youtube/`, `videos.py`)

For each show we search YouTube for `"The Strokes <venue> <city> <year>"`
(or `"The Strokes <event> <year>"` when the show has an event name, below),
uploaded on or after the show date, then score every result
([`youtube/scoring.py`](src/setlist_finder/youtube/scoring.py)):

- **Required:** "strokes" in the title or channel, uploaded after the show, playable
  on other sites (embeddable), and not in YouTube's "News & Politics" category.
- **Required:** something tying it to *this* show: the date or a venue/city word.
  Year + length + "full set" alone fit any show that year.
- **Points for:** the exact date in the title (in any common format: `25/03/2022`,
  `Mar 25`, `8/6-2022`, …), venue/city words, upload within 2 weeks, full-show length.
- **TV spots** (SNL, late-night shows) rarely have a date in the title, so the venue's
  initials count ("SNL" = Saturday Night Live), and for spots of 4 songs or fewer a
  song from that spot in the title counts too. That tells SNL 2020 from SNL 2026.
- **Event names:** setlist.fm often lists a festival by its stage ("T-Mobile Stage",
  "Flow Stage") and the $2 Bill concert as "Zoetrope Studios", which nobody searches
  for. [`data/event_names.csv`](data/event_names.csv) maps those shows to the names
  people use ("Austin City Limits (Weekend 1)", "MTV $2 Bill Concert"); load it with
  `event-names`. The event name counts as the place, but only as a whole: "Lollapalooza
  Chile" is a different show from "Lollapalooza Argentina", and a title saying
  "weekend 2" doesn't count for weekend 1.
- **Points against:** a nearby *different* date (another tour stop), a different year, Shorts,
  and news/commentary ("news", "reaction", "interview" in the title, channel or description).

Each score keeps its reasons (e.g. `+0.35 exact date in title`), so the ranking
is easy to inspect.

**Chapters** ([`youtube/chapters.py`](src/setlist_finder/youtube/chapters.py)):
many uploads list timestamps in their description (`4:40 Killing Lies`). They are used to:
- spot **compilations** of many shows (several dated chapters) and only credit
  the video to the show that has its own chapter;
- start the player at **your song** when you pick one, and offer "jump to"
  buttons for each of your songs in a full-show video.

A video is only ever shown for the **one show it matches best**, so two shows
never share the same video. Shows in the same city within a month of each other
(festival weekends, two nights at one venue) also score each other's search
results, because YouTube returns a slightly different top 15 each time. When you pick 2+ songs, a full-show recording (30+ minutes, or "full
show" in the title) is shown first, since it covers them all. With one song, a
clip whose title names it comes first.

**Quota:** YouTube gives 10,000 units a day and a search costs 100, so:
- every search is cached in Postgres, including empty ones, so a show is never
  searched twice;
- raw video details are stored, so `videos --rescore` re-ranks everything after
  a scoring change without using any quota;
- `videos --limit 90` backfills un-searched shows, newest first, about 90 a day;
- `videos --refresh` re-fetches stored videos' details (50 per unit) to catch
  ones deleted, made private or blocked from embedding;
- the quota day follows YouTube's reset at midnight Pacific time.

### REST API (`api/`)

FastAPI app with interactive docs at `/docs`. Start it with
`uv run python -m setlist_finder serve --reload` and open <http://127.0.0.1:8000/docs>.

| Endpoint | Returns | Uses YouTube quota? |
|---|---|---|
| `GET /api/songs` | every song played live, with play count and rarity weight | no |
| `GET /api/match?song_ids=12&song_ids=40` | shows ranked by match, with cached videos and notes. Optional `year_from`, `year_to`, `country`, `tour`, `full_show`, `pro_shot`, `position=12:opener`, `limit`, `offset`; returns `total` and `full_matches` for paging | no |
| `POST /api/videos/{id}/unplayable` | hides a video the page's YouTube player couldn't play (e.g. a label blocks embedding, which the API can't tell) | no |
| `GET /api/filters` | year range and countries (with show counts) for the filter menus | no |
| `GET /api/shows?q=coachella` | shows found by event, venue, city or year, for the search box | no |
| `GET /api/shows/{id}` | one show's full setlist | no |
| `GET /api/shows/{id}/similar` | the shows with the closest whole setlists (rare songs count more) | no |
| `GET /api/songs/{id}` | a song's stats: plays per year, debut, longest gap, openers/closers, best clips | no |
| `GET /api/shows/{id}/videos` | videos of a show; searches YouTube the first time | once per show, ever |
| `GET /api/health` | status and data counts | no |

`/api/match` never calls YouTube. The videos endpoint searches a show only if it has
never been searched, and caches the result forever, so the most the whole site can ever
spend is one search per show. A per-show lock stops simultaneous requests from
searching twice. The song index stays in memory (each match takes milliseconds)
and reloads every 10 minutes to pick up new `ingest` runs.

### Web page (`web/`)

Plain HTML/CSS/JS with no build step, served by FastAPI at `/`, styled as a retro
desktop: each show is a "window" and each video a "media player". Pick songs with an
autocomplete (arrow keys, Enter, Backspace). Results show the match, which of your
songs were played, notes, the full setlist, and the best video. Filter by years
and country; results come 10 at a time with a "Load more" button and a true total.
The URL keeps your picks and filters (`/?songs=12,40&from=2020&country=Canada`),
so a search can be shared. "Load more" sends the shows already on screen
(`exclude`) rather than an offset, since rankings shift as shows get searched.
Each result's headline is the event name if it has one, else the venue.
Typing in the search box also suggests **shows** ("$2 bill", "coachella 2026"),
which open a **show page** (`#/show/<id>`): full setlist, videos, and "Shows like
this one". Every song name links to a **song page** (`#/song/<id>`). The colours follow [thestrokes.com](https://www.thestrokes.com)'s
palette. Video thumbnails only turn into
YouTube players when clicked, which keeps the page light. Videos load
automatically only for the top 3 un-searched results; the rest have a button,
so one visit can't use up the YouTube quota.

## Setup

You need [uv](https://docs.astral.sh/uv/) and a Postgres database: either a free
[Neon](https://neon.com) database (put its URL in `DATABASE_URL`) or a local one
with Docker (`docker compose up -d`).

```bash
cp .env.example .env          # then paste your API keys into .env
docker compose up -d          # only if using local Postgres instead of Neon
uv sync                       # install dependencies
uv run python -m setlist_finder ingest -v   # fetch every Strokes setlist (~1 min)
uv run python -m setlist_finder stats       # see what was loaded
uv run python -m setlist_finder match "Eternal Summer" "Hard to Explain" --videos
uv run python -m setlist_finder event-names data/event_names.csv  # festival/TV names
uv run python -m setlist_finder pro-shot --file data/pro_shot_reviews.csv  # reviewed labels
uv run python -m setlist_finder videos --limit 20   # find videos for 20 more shows
uv run python -m setlist_finder add-video <youtube link> <setlist id>  # add one by hand
uv run python -m setlist_finder serve --reload      # site at http://127.0.0.1:8000, API docs at /docs
uv run pytest                 # run tests (offline, no API key needed)
```

Get a free setlist.fm API key at <https://www.setlist.fm/settings/api>.

## Credits

Setlist data comes from [setlist.fm](https://www.setlist.fm), used under their
[API terms](https://www.setlist.fm/help/terms) for non-commercial purposes.
Every concert links back to its setlist.fm page. Videos are found with the
[YouTube Data API](https://developers.google.com/youtube/v3) and link to YouTube.

Built with help from [Claude Code](https://claude.com/claude-code).
