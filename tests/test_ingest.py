from sqlalchemy import func, select

from setlist_finder.ingest import SetlistIngester, normalize_song_name
from setlist_finder.models import Setlist, SetlistSong, Song, Venue
from setlist_finder.setlistfm import SetlistPage


def test_normalize_song_name():
    assert normalize_song_name("I\u2019ll  Try Anything Once ") == "i'll try anything once"
    assert normalize_song_name("Hard To Explain") == normalize_song_name("hard to explain")


def test_ingest_saves_setlists_songs_and_venues(session, page1):
    stats = SetlistIngester(session).ingest(SetlistPage.model_validate(page1).setlist)

    assert (stats.inserted, stats.updated, stats.unchanged) == (2, 0, 0)
    show = session.get(Setlist, "63de4613")
    assert show.venue.city == "San Francisco"
    assert show.tour_name == "First Impressions of Earth"
    names = [ss.song.name for ss in show.songs]
    # blank song entry is dropped; order is kept across sets
    assert names == [
        "Juicebox",
        "I\u2019ll Try Anything Once",
        "Hard to Explain",
        "Take It or Leave It",
        "Clampdown",
    ]
    assert [ss.is_encore for ss in show.songs] == [False, False, False, True, True]
    assert show.songs[-1].is_cover
    assert show.songs[1].info == "acoustic"
    assert session.scalar(select(func.count()).select_from(Venue)) == 2


def test_reingest_is_idempotent(session, page1):
    setlists = SetlistPage.model_validate(page1).setlist
    SetlistIngester(session).ingest(setlists)
    stats = SetlistIngester(session).ingest(setlists)

    assert stats.unchanged == 2
    assert session.scalar(select(func.count()).select_from(Setlist)) == 2
    assert session.scalar(select(func.count()).select_from(Song)) == 5


def test_changed_version_rewrites_songs(session, page1):
    SetlistIngester(session).ingest(SetlistPage.model_validate(page1).setlist)

    edited = page1["setlist"][0] | {"versionId": "new-version"}
    edited["sets"] = {"set": [{"song": [{"name": "Hard to Explain"}, {"name": "Slow Animals"}]}]}
    stats = SetlistIngester(session).ingest(
        SetlistPage.model_validate({**page1, "setlist": [edited]}).setlist
    )

    assert stats.updated == 1
    show = session.get(Setlist, "63de4613")
    assert [ss.song.name for ss in show.songs] == ["Hard to Explain", "Slow Animals"]
    assert session.scalar(select(func.count()).select_from(SetlistSong)) == 2
    # "Hard to Explain" reused the existing song row rather than duplicating it
    assert session.scalar(select(func.count()).select_from(Song)) == 6
