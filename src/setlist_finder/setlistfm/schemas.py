"""Pydantic models for the parts of setlist.fm's JSON responses we use.

Validating the response up front means the rest of the code works with
typed objects instead of digging through nested dicts and guessing keys.
Docs: https://api.setlist.fm/docs/1.0/json_Setlists.html
"""

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    # setlist.fm uses camelCase keys ("eventDate"); we use snake_case attributes.
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class Coords(ApiModel):
    lat: float | None = None
    long: float | None = None


class Country(ApiModel):
    code: str | None = None
    name: str | None = None


class City(ApiModel):
    name: str | None = None
    state: str | None = None
    coords: Coords | None = None
    country: Country | None = None


class VenueIn(ApiModel):
    id: str
    name: str
    city: City | None = None


class ArtistIn(ApiModel):
    mbid: str
    name: str


class TourIn(ApiModel):
    name: str


class SongIn(ApiModel):
    name: str = ""
    info: str | None = None
    tape: bool = False
    cover: dict | None = None  # present when the song is a cover; we only need yes/no


class SetIn(ApiModel):
    name: str | None = None
    encore: int | None = None  # 1 for the first encore, 2 for the second, ...
    song: list[SongIn] = []


class SetsIn(ApiModel):
    set: list[SetIn] = []


class SetlistIn(ApiModel):
    id: str
    version_id: str
    event_date: date
    last_updated: datetime | None = None
    artist: ArtistIn
    venue: VenueIn | None = None
    tour: TourIn | None = None
    sets: SetsIn = SetsIn()
    url: str

    @field_validator("event_date", mode="before")
    @classmethod
    def _parse_event_date(cls, value: object) -> object:
        # setlist.fm sends dates as "dd-MM-yyyy", e.g. "23-10-2001".
        if isinstance(value, str):
            return datetime.strptime(value, "%d-%m-%Y").date()
        return value

    @field_validator("last_updated", mode="before")
    @classmethod
    def _parse_last_updated(cls, value: object) -> object:
        # e.g. "2013-10-20T05:18:08.000+0000" (no colon in the offset).
        if isinstance(value, str):
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
        return value


class SetlistPage(ApiModel):
    total: int = 0
    page: int = 1
    items_per_page: int = 20
    setlist: list[SetlistIn] = []
