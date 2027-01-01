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
    missing: list[str]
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
    name: str
    encore: bool
    tape: bool
    cover: bool
    info: str | None


class ShowDetail(ShowOut):
    songs: list[SetlistSongOut]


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
