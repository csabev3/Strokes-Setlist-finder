# Strokes Setlist Finder

## Goal
Pick a few Strokes songs (e.g. "I'll Try Anything Once", "Slow Animals",
"Hard to Explain") and find the concerts whose setlists best match them,
ranked by closeness, with a YouTube video of the performance when one exists.
setlist.fm can't do this: it only shows one show or one song's stats at a time.

This is a resume project for a University of Waterloo student, so the code
should be clean and well structured and show real backend skills (APIs,
data pipelines, databases). Budget is $0: free tiers only.

## Plan
1. **Pipeline:** pull every Strokes setlist from the setlist.fm API
   (https://api.setlist.fm/docs/1.0/index.html), respect rate limits,
   cache it in Postgres (Neon/Supabase free tier, or local), refresh on a schedule.
2. **Matching:** score each show against the chosen songs (weighted Jaccard;
   rare songs count more), return the top shows ranked.
3. **Video:** YouTube Data API v3 search "the strokes + venue + date",
   rank results by title/date/length match.
4. **API + frontend:** FastAPI backend, simple page to pick songs and see results.
   Deploy on a free host (Vercel/Render); a README with a demo GIF is enough.
5. Later: support any artist.

## Rules
- Python 3.12+, FastAPI, Postgres.
- API keys (SETLISTFM_API_KEY, YOUTUBE_API_KEY) live in `.env`, never committed;
  `.env` is in `.gitignore`. Provide `.env.example`.
- Credit setlist.fm and link to source setlist pages (their ToS, non-commercial).
- Explain things simply; I'm still learning this stack.