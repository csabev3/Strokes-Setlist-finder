"""JSON shapes returned by the API.

FastAPI uses these to validate responses and to generate the docs at /docs.
"""

from datetime import date, datetime

from pydantic import BaseModel, Field


class SongOut(BaseModel):
    id: int
    name: str
    play_count: int = Field(description="Number of shows it was played at")
    weight: float = Field(description="Rarity weight used in matching (rarer = higher)")


class SongMomentOut(BaseModel):
    song: str
    start_s: int


class VideoOut(BaseModel):
    id: str
    url: str
    title: str
    channel: str
    published_at: datetime
    duration_s: int | None
    score: float = Field(description="How likely this is footage of the show, 0-1")
    full_show: bool = Field(description="Looks like a recording of the whole set")
    pro_shot: bool = Field(
        description="Filmed by festival/TV cameras (or soundboard audio): better sound"
    )
    start_s: int | None = Field(
        None, description="Where to start playing (a chapter for your song or this show)"
    )
    start_label: str | None = Field(None, description="What's at start_s")
    song_moments: list[SongMomentOut] = Field(
        default=[], description="Timestamps of your picked songs, from the description"
    )
    missing_songs: list[str] = Field(
        default=[], description="Your picked songs absent from the video's own tracklist"
    )
    reasons: list[str]


class ShowOut(BaseModel):
    id: str
    date: date
    event: str | None = Field(
        None, description='What people call it, e.g. "Austin City Limits (Weekend 1)"'
    )
    venue: str | None
    city: str | None
    country: str | None
    tour: str | None
    setlist_url: str = Field(description="Source setlist on setlist.fm")


class SongNoteOut(BaseModel):
    song: str
    note: str = Field(description='e.g. "Live debut", "First time since 2011"')
    source: str = Field(description='"setlist.fm" (from the setlist) or "stats" (worked out)')


class MatchOut(BaseModel):
    show: ShowOut
    coverage: float = Field(description="Weighted share of the picked songs this show played")
    jaccard: float = Field(description="Weighted overlap of picks and the whole setlist")
    song_count: int
    matched: list[str]
    missing: list[str] = Field(description="Picks not played (or not in the spot asked for)")
    misplaced: list[str] = Field(
        default=[], description="Picks played, but not in the spot asked for (also in missing)"
    )
    videos_searched: bool = Field(
        description="False if YouTube hasn't been searched for this show yet; "
        "call /api/shows/{id}/videos to search."
    )
    videos: list[VideoOut]
    notes: list[SongNoteOut] = Field(default=[], description="Notes about your songs at this show")


class MatchResponse(BaseModel):
    songs: list[SongOut]
    total: int = Field(description="How many shows played at least one of the songs")
    full_matches: int = Field(description="How many shows played all of them")
    offset: int
    results: list[MatchOut]


class SetlistSongOut(BaseModel):
    song_id: int
    name: str
    encore: bool
    tape: bool
    cover: bool
    info: str | None


class SimilarShow(BaseModel):
    show: ShowOut
    similarity: float = Field(description="Weighted overlap of the two setlists, 0-1")
    song_count: int


class ShowDetail(ShowOut):
    songs: list[SetlistSongOut]


class YearPlays(BaseModel):
    year: int
    plays: int = Field(description="Shows that year that played the song")
    shows: int = Field(description="All shows that year")


class GapOut(BaseModel):
    days: int
    before: ShowOut = Field(description="Last time played before the gap")
    after: ShowOut = Field(description="First time played after it")


class ShowVideoOut(BaseModel):
    show: ShowOut
    video: VideoOut


class SongDetail(SongOut):
    total_shows: int = Field(description="All shows, for 'played at X% of shows'")
    cover: bool = Field(description="A cover of another artist's song")
    first: ShowOut = Field(description="Live debut (first show we have it at)")
    debut_note: str | None = Field(None, description="setlist.fm's note on it at that show")
    last: ShowOut
    per_year: list[YearPlays] = Field(description="From the debut year to the last year played")
    longest_gap: GapOut | None = Field(description="Longest wait between two performances")
    openers: int
    closers: int
    encores: int
    videos: list[ShowVideoOut] = Field(
        description="Best videos of the song found so far (cached only)"
    )


class VideosResponse(BaseModel):
    setlist_id: str
    searched: bool
    videos: list[VideoOut]
    note: str | None = None


class NameCount(BaseModel):
    name: str
    shows: int


class Filters(BaseModel):
    year_min: int
    year_max: int
    countries: list[NameCount] = Field(description="Most shows first")
    tours: list[NameCount] = Field(description="Newest tour first")


class Health(BaseModel):
    status: str
    shows: int
    songs: int
    data_source: str = "Setlist data from setlist.fm (https://www.setlist.fm)"
