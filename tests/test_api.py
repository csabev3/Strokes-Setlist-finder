from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from setlist_finder.api.app import IndexCache, create_app
from setlist_finder.ingest import SetlistIngester
from setlist_finder.models import Base
from setlist_finder.quota import QuotaExceeded
from setlist_finder.setlistfm import SetlistPage
from setlist_finder.youtube.client import YouTubeVideo

MBID = "f181961b-20f7-459e-89de-920ef03c7ed0"
SF_SHOW = "63de4613"

GOOD = YouTubeVideo(
    id="good",
    title="The Strokes - Golden Gate Park, San Francisco 08/12/2006 full show",
    description="",
    channel="fan",
    published_at=datetime(2006, 8, 14, tzinfo=UTC),
    duration_s=3000,
)


class FakeYouTube:
    def __init__(self, videos=(), fail_with: Exception | None = None) -> None:
        self._videos = list(videos)
        self._fail_with = fail_with
        self.searches = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def search(self, query, *, published_after, max_results=15):
        if self._fail_with:
            raise self._fail_with
        self.searches += 1
        return [v.id for v in self._videos]

    def videos(self, ids):
        return [v for v in self._videos if v.id in ids]


@pytest.fixture
def engine(page1):
    # One shared in-memory DB across threads (TestClient runs the app in another thread).
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        SetlistIngester(session).ingest(SetlistPage.model_validate(page1).setlist)
    return engine


def make_client(engine, youtube=None) -> TestClient:
    return TestClient(create_app(engine=engine, youtube_factory=lambda: youtube))


def song_id(client: TestClient, name: str) -> int:
    return next(s["id"] for s in client.get("/api/songs").json() if s["name"] == name)


def test_health(engine):
    body = make_client(engine).get("/api/health").json()
    assert body["status"] == "ok"
    assert body["shows"] == 1  # the fixture's second show has no songs yet
    assert "setlist.fm" in body["data_source"]


def test_songs_are_alphabetical_with_weights(engine):
    songs = make_client(engine).get("/api/songs").json()
    names = [s["name"] for s in songs]
    assert names == sorted(names, key=str.casefold)
    assert all(s["weight"] > 0 and s["play_count"] == 1 for s in songs)


def test_match(engine):
    client = make_client(engine)
    body = client.get(
        "/api/match", params={"song_ids": [song_id(client, "Hard to Explain")]}
    ).json()

    [result] = body["results"]
    assert body["songs"][0]["name"] == "Hard to Explain"
    assert result["show"]["id"] == SF_SHOW
    assert result["show"]["city"] == "San Francisco"
    assert result["show"]["setlist_url"].startswith("https://www.setlist.fm/")
    assert result["coverage"] == 1.0
    assert result["matched"] == ["Hard to Explain"]
    assert result["videos_searched"] is False
    assert result["videos"] == []


@pytest.mark.parametrize(
    "params",
    [{}, {"song_ids": [999]}, {"song_ids": list(range(11))}, {"song_ids": [1], "limit": 0}],
)
def test_match_rejects_bad_input(engine, params):
    assert make_client(engine).get("/api/match", params=params).status_code == 422


def test_show_detail(engine):
    body = make_client(engine).get(f"/api/shows/{SF_SHOW}").json()
    assert body["venue"] == "Golden Gate Park"
    assert [s["name"] for s in body["songs"]][:2] == ["Juicebox", "I\u2019ll Try Anything Once"]
    assert body["songs"][-1]["encore"] and body["songs"][-1]["cover"]


def test_unknown_show_is_404(engine):
    client = make_client(engine)
    assert client.get("/api/shows/nope").status_code == 404
    assert client.get("/api/shows/nope/videos").status_code == 404


def test_videos_search_once_then_cached_and_shown_in_match(engine):
    youtube = FakeYouTube([GOOD])
    client = make_client(engine, youtube)

    first = client.get(f"/api/shows/{SF_SHOW}/videos").json()
    second = client.get(f"/api/shows/{SF_SHOW}/videos").json()

    assert first["searched"] and [v["id"] for v in first["videos"]] == ["good"]
    assert second == first
    assert youtube.searches == 1

    match = client.get("/api/match", params={"song_ids": [song_id(client, "Juicebox")]}).json()
    assert match["results"][0]["videos_searched"] is True
    assert match["results"][0]["videos"][0]["url"].endswith("v=good")
    assert match["results"][0]["videos"][0]["reasons"]
    assert match["results"][0]["videos"][0]["full_show"] is True


def test_videos_when_youtube_not_configured(engine):
    body = make_client(engine, youtube=None).get(f"/api/shows/{SF_SHOW}/videos").json()
    assert body["searched"] is False
    assert "configured" in body["note"]


def test_videos_when_quota_used_up(engine):
    youtube = FakeYouTube(fail_with=QuotaExceeded("used up"))
    body = make_client(engine, youtube).get(f"/api/shows/{SF_SHOW}/videos").json()
    assert body["searched"] is False
    assert "quota" in body["note"]


def test_index_cache_reloads_after_ttl(engine):
    from sqlalchemy.orm import sessionmaker

    now = [0.0]
    cache = IndexCache(sessionmaker(engine), MBID, ttl_s=60, clock=lambda: now[0])
    first = cache.get()
    assert cache.get() is first
    now[0] = 61
    assert cache.get() is not first


def test_serves_web_page(engine):
    client = make_client(engine)
    page = client.get("/")
    assert page.status_code == 200
    assert "Strokes Setlist Finder" in page.text
    assert "setlist.fm" in page.text  # attribution required by setlist.fm's terms
    assert client.get("/app.js").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"  # API still wins over static


def test_filters_endpoint_and_match_filters(engine):
    client = make_client(engine)
    facets = client.get("/api/filters").json()
    assert facets == {
        "year_min": 2006,
        "year_max": 2006,
        "countries": [{"name": "United States", "shows": 1}],
        "tours": [{"name": "First Impressions of Earth", "shows": 1}],
    }
    sid = song_id(client, "Juicebox")
    hit = client.get("/api/match", params={"song_ids": [sid], "country": "United States"})
    miss = client.get("/api/match", params={"song_ids": [sid], "year_from": 2010})
    bad = client.get("/api/match", params={"song_ids": [sid], "year_from": 2010, "year_to": 2000})
    assert len(hit.json()["results"]) == 1
    assert miss.json()["results"] == []
    assert bad.status_code == 422


def test_match_reports_totals_and_pages(engine):
    client = make_client(engine)
    sid = song_id(client, "Juicebox")
    body = client.get("/api/match", params={"song_ids": [sid]}).json()
    assert (body["total"], body["full_matches"], body["offset"]) == (1, 1, 0)
    page2 = client.get("/api/match", params={"song_ids": [sid], "offset": 1}).json()
    assert page2["results"] == [] and page2["total"] == 1


def test_match_includes_song_notes(engine):
    client = make_client(engine)
    sid = song_id(client, "I\u2019ll Try Anything Once")
    [result] = client.get("/api/match", params={"song_ids": [sid]}).json()["results"]
    notes = {(n["note"], n["source"]) for n in result["notes"]}
    assert ("acoustic", "setlist.fm") in notes  # from the setlist itself
    assert ("only time ever played live", "stats") in notes  # worked out from our data


def test_shows_with_videos_rank_first_among_equal_matches(page1):
    # Two identical setlists on different dates; only the OLDER one has a video.
    # Without videos, newer wins ties; with one, the show with a video comes first.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    twin = page1["setlist"][0] | {"id": "twin0001", "versionId": "x", "eventDate": "01-01-2010"}
    page = page1 | {"setlist": [page1["setlist"][0], twin]}
    with Session(engine) as session:
        SetlistIngester(session).ingest(SetlistPage.model_validate(page).setlist)

    client = make_client(engine, FakeYouTube([GOOD]))
    sid = song_id(client, "Juicebox")

    def order():
        body = client.get("/api/match", params={"song_ids": [sid]}).json()
        return [r["show"]["id"] for r in body["results"]]

    assert order() == ["twin0001", SF_SHOW]  # tie -> newest first
    client.get(f"/api/shows/{SF_SHOW}/videos")  # SF (2006) gets a video
    assert order() == [SF_SHOW, "twin0001"]


def test_ranking_prefers_the_video_that_fits_your_songs(page1):
    # Two identical setlists. The newer has a clip of Juicebox, the older a full show.
    # Picking just Juicebox, the clip of it wins; picking two songs, the full
    # show covers both, so it comes first.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    twin = page1["setlist"][0] | {"id": "twin0001", "versionId": "x", "eventDate": "01-01-2010"}
    page = page1 | {"setlist": [page1["setlist"][0], twin]}
    with Session(engine) as session:
        SetlistIngester(session).ingest(SetlistPage.model_validate(page).setlist)
    clip = YouTubeVideo(
        id="clip",
        title="The Strokes - Juicebox - Golden Gate Park, San Francisco 01/01/2010",
        description="",
        channel="fan",
        published_at=datetime(2010, 1, 2, tzinfo=UTC),
        duration_s=240,
    )
    client = make_client(engine, FakeYouTube([GOOD, clip]))
    client.get(f"/api/shows/{SF_SHOW}/videos")
    client.get("/api/shows/twin0001/videos")
    one = [song_id(client, "Juicebox")]
    two = one + [song_id(client, "Hard to Explain")]

    def order(ids):
        body = client.get("/api/match", params={"song_ids": ids}).json()
        return [r["show"]["id"] for r in body["results"]]

    assert order(one) == ["twin0001", SF_SHOW]
    assert order(two) == [SF_SHOW, "twin0001"]


def test_load_more_with_exclude_never_repeats_or_skips(engine):
    client = make_client(engine)
    sid = song_id(client, "Juicebox")
    everything = client.get("/api/match", params={"song_ids": [sid], "limit": 50}).json()
    first = everything["results"][0]["show"]["id"]
    rest = client.get("/api/match", params={"song_ids": [sid], "exclude": [first]}).json()
    assert first not in [r["show"]["id"] for r in rest["results"]]
    assert len(rest["results"]) == len(everything["results"]) - 1
    assert rest["total"] == everything["total"]  # total still counts every match


def test_report_unplayable_hides_the_video(engine):
    client = make_client(engine, FakeYouTube([GOOD]))
    assert client.get(f"/api/shows/{SF_SHOW}/videos").json()["videos"]
    assert client.post("/api/videos/good/unplayable").status_code == 204
    assert client.get(f"/api/shows/{SF_SHOW}/videos").json()["videos"] == []
    assert client.post("/api/videos/nope/unplayable").status_code == 404
    assert client.post("/api/videos/bad%20id!/unplayable").status_code == 422


def test_song_detail(engine):
    client = make_client(engine)
    closer = client.get(f"/api/shows/{SF_SHOW}").json()["songs"][-1]

    body = client.get(f"/api/songs/{closer['song_id']}").json()

    assert body["name"] == closer["name"]
    assert body["play_count"] == 1 and body["total_shows"] == 1
    assert body["cover"] is True
    assert body["first"]["id"] == body["last"]["id"] == SF_SHOW
    assert body["per_year"] == [{"year": 2006, "plays": 1, "shows": 1}]
    assert body["longest_gap"] is None
    assert (body["openers"], body["closers"], body["encores"]) == (0, 1, 1)
    assert body["videos"] == []


def test_song_detail_lists_clips_of_the_song_but_not_plain_full_shows(engine):
    clip = YouTubeVideo(
        id="clip",
        title="The Strokes - Hard to Explain - Golden Gate Park San Francisco 08/12/2006",
        description="",
        channel="fan",
        published_at=datetime(2006, 8, 14, tzinfo=UTC),
        duration_s=200,
    )
    client = make_client(engine, FakeYouTube([GOOD, clip]))
    client.get(f"/api/shows/{SF_SHOW}/videos")  # search once, fills the cache

    body = client.get(f"/api/songs/{song_id(client, 'Hard to Explain')}").json()

    assert [v["video"]["id"] for v in body["videos"]] == ["clip"]
    assert body["videos"][0]["show"]["id"] == SF_SHOW


def test_unknown_song_is_404(engine):
    assert make_client(engine).get("/api/songs/999").status_code == 404


def test_match_filters_by_video_kind(engine):
    client = make_client(engine, FakeYouTube([GOOD]))  # GOOD: a full show, fan-filmed
    client.get(f"/api/shows/{SF_SHOW}/videos")
    ids = {"song_ids": [song_id(client, "Juicebox")]}

    def shows(**flags):
        return [
            r["show"]["id"] for r in client.get("/api/match", params=ids | flags).json()["results"]
        ]

    assert shows(full_show=True) == [SF_SHOW]
    assert shows(pro_shot=True) == []
    assert shows(full_show=True, pro_shot=True) == []


def test_pro_filter_counts_only_videos_of_your_songs_and_shows_them_first(engine):
    pro_clip = GOOD.model_copy(
        update={
            "id": "proclip",
            "title": "The Strokes - Juicebox - San Francisco 2006 webcast",
            "duration_s": 220,
        }
    )
    client = make_client(engine, FakeYouTube([GOOD, pro_clip]))
    client.get(f"/api/shows/{SF_SHOW}/videos")

    def match(song):
        params = {"song_ids": [song_id(client, song)], "pro_shot": True}
        return client.get("/api/match", params=params).json()["results"]

    [juicebox] = match("Juicebox")
    assert juicebox["videos"][0]["id"] == "proclip"
    assert match("Hard to Explain") == []  # its only pro video is of another song


def test_find_and_similar_shows(engine):
    client = make_client(engine)
    assert [s["id"] for s in client.get("/api/shows", params={"q": "golden gate"}).json()] == [
        SF_SHOW
    ]
    assert client.get("/api/shows", params={"q": "nowhere"}).json() == []
    assert client.get(f"/api/shows/{SF_SHOW}/similar").json() == []  # the only show
    assert client.get("/api/shows/nope/similar").status_code == 404


def test_match_by_spot_in_the_set(engine):
    client = make_client(engine)
    juicebox, encore_song = song_id(client, "Juicebox"), song_id(client, "Take It or Leave It")

    def results(*positions):
        params = {"song_ids": [juicebox, encore_song], "position": list(positions)}
        response = client.get("/api/match", params=params)
        assert response.status_code == 200
        return response.json()["results"]

    [opener] = results(f"{juicebox}:opener", f"{encore_song}:encore")
    assert opener["coverage"] == 1.0 and opener["misplaced"] == []
    [closer] = results(f"{juicebox}:closer")  # Juicebox opened, so it's missing here
    assert closer["misplaced"] == ["Juicebox"] and "Juicebox" in closer["missing"]
    assert closer["matched"] == ["Take It or Leave It"]


@pytest.mark.parametrize("position", ["12", "abc:opener", "12:middle"])
def test_match_rejects_bad_positions(engine, position):
    client = make_client(engine)
    params = {"song_ids": [song_id(client, "Juicebox")], "position": [position]}
    assert client.get("/api/match", params=params).status_code == 422
