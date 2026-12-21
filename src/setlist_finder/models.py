"""Database tables.

    artists 1--* setlists *--1 venues
    setlists 1--* setlist_songs *--1 songs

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
