"""Database tables.

    artists 1--* setlists *--1 venues
    setlists 1--* setlist_songs *--1 songs
    setlists 1--* show_videos *--1 videos      (YouTube candidates, scored)
    setlists 1--1 video_searches               (so we never re-search by accident)

Songs are stored once per artist and referenced by each performance, so
"which shows played song X" is a simple join and song frequency is a GROUP BY.
"""

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Artist(Base):
    __tablename__ = "artists"

    mbid: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))


class Venue(Base):
    __tablename__ = "venues"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # setlist.fm venue id
    name: Mapped[str] = mapped_column(String(255))
    city: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str | None] = mapped_column(String(255))
    country_code: Mapped[str | None] = mapped_column(String(8))
    country: Mapped[str | None] = mapped_column(String(255))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)


class Song(Base):
    __tablename__ = "songs"
    __table_args__ = (UniqueConstraint("artist_mbid", "normalized_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    artist_mbid: Mapped[str] = mapped_column(ForeignKey("artists.mbid"))
    name: Mapped[str] = mapped_column(String(255))  # display name as first seen
    normalized_name: Mapped[str] = mapped_column(String(255), index=True)


class Setlist(Base):
    __tablename__ = "setlists"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # setlist.fm setlist id
    version_id: Mapped[str] = mapped_column(String(32))  # changes whenever the setlist is edited
    artist_mbid: Mapped[str] = mapped_column(ForeignKey("artists.mbid"), index=True)
    venue_id: Mapped[str | None] = mapped_column(ForeignKey("venues.id"))
    event_date: Mapped[date] = mapped_column(Date, index=True)
    tour_name: Mapped[str | None] = mapped_column(String(255))
    # What people call the show ("Austin City Limits (Weekend 1)", "MTV $2 Bill
    # Concert"): setlist.fm's API has no such field, only the venue, which for a
    # festival is often a stage ("T-Mobile Stage"). From data/event_names.csv;
    # the setlist.fm import never touches it.
    event_name: Mapped[str | None] = mapped_column(String(255))
    url: Mapped[str] = mapped_column(String(512))
    last_updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    venue: Mapped[Venue | None] = relationship()
    songs: Mapped[list["SetlistSong"]] = relationship(
        back_populates="setlist",
        cascade="all, delete-orphan",
        order_by="SetlistSong.position",
    )


class ApiUsage(Base):
    """How much of an external API's daily quota we've used (one row per API per UTC day)."""

    __tablename__ = "api_usage"

    api: Mapped[str] = mapped_column(String(32), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    used: Mapped[int] = mapped_column(Integer, default=0)


class SetlistSong(Base):
    """One song performed at one show, in order."""

    __tablename__ = "setlist_songs"

    setlist_id: Mapped[str] = mapped_column(
        ForeignKey("setlists.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)  # 0-based, across all sets
    song_id: Mapped[int] = mapped_column(ForeignKey("songs.id"), index=True)
    is_encore: Mapped[bool] = mapped_column(Boolean, default=False)
    is_tape: Mapped[bool] = mapped_column(Boolean, default=False)  # played from tape, not live
    is_cover: Mapped[bool] = mapped_column(Boolean, default=False)
    info: Mapped[str | None] = mapped_column(String(512))  # e.g. "acoustic", "with guest"

    setlist: Mapped[Setlist] = relationship(back_populates="songs")
    song: Mapped[Song] = relationship()


class Video(Base):
    """A YouTube video as returned by the API, stored raw so it can be re-scored for free."""

    __tablename__ = "videos"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # YouTube video id
    title: Mapped[str] = mapped_column(String(512))
    description: Mapped[str] = mapped_column(Text, default="")
    channel: Mapped[str] = mapped_column(String(255), default="")
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_s: Mapped[int | None] = mapped_column(Integer)
    category_id: Mapped[str | None] = mapped_column(String(8))  # "25" = News & Politics
    embeddable: Mapped[bool | None] = mapped_column(Boolean)  # None = not checked yet
    # Set when a visitor's player reported it can't play here. YouTube's API can't
    # tell (e.g. a label blocks embedding of a claimed video), only the player can.
    # Kept apart from `embeddable` so `videos --refresh` doesn't undo it.
    embed_blocked: Mapped[bool | None] = mapped_column(Boolean)
    # Filmed by festival/TV cameras? None = guess from title/channel (looks_pro_shot);
    # True/False = set by hand (`videos --add --pro`), for re-uploads we can't detect.
    pro_shot: Mapped[bool | None] = mapped_column(Boolean)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"


class VideoSearch(Base):
    """Records that we searched YouTube for a show (even if nothing was found)."""

    __tablename__ = "video_searches"

    setlist_id: Mapped[str] = mapped_column(
        ForeignKey("setlists.id", ondelete="CASCADE"), primary_key=True
    )
    query: Mapped[str] = mapped_column(String(512))
    result_count: Mapped[int] = mapped_column(Integer)
    searched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ShowVideo(Base):
    """A candidate video for a show, with its match score and the reasons for it."""

    __tablename__ = "show_videos"

    setlist_id: Mapped[str] = mapped_column(
        ForeignKey("setlists.id", ondelete="CASCADE"), primary_key=True
    )
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), primary_key=True)
    score: Mapped[float] = mapped_column(Float, index=True)
    reasons: Mapped[str] = mapped_column(Text, default="")  # one reason per line
    # Added by hand (`videos --add`): a person checked it's this show, so it's
    # always accepted, whatever score_video() makes of its title.
    manual: Mapped[bool | None] = mapped_column(Boolean)

    video: Mapped[Video] = relationship()
    setlist: Mapped[Setlist] = relationship()
