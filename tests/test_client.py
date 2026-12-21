from datetime import date

import httpx
import pytest

from setlist_finder.setlistfm import SetlistFmClient, SetlistFmError, SetlistPage


def make_client(handler, sleeps: list[float] | None = None) -> SetlistFmClient:
    sleeps = sleeps if sleeps is not None else []
    return SetlistFmClient(
        "test-key",
        min_interval_s=0,
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,  # record waits instead of really sleeping
    )


def test_parses_page(page1):
    page = SetlistPage.model_validate(page1)
    first = page.setlist[0]
    assert page.total == 2
    assert first.event_date == date(2006, 8, 12)
    assert first.venue.city.coords.long == pytest.approx(-122.4194155)
    assert first.sets.set[1].encore == 1
    assert first.sets.set[1].song[1].cover is not None


def test_sends_api_key_and_pages(page1):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=page1)

    setlists = list(make_client(handler).iter_artist_setlists("mbid-1"))

    assert len(setlists) == 2
    assert len(seen) == 1  # total=2 fits on one page
    assert seen[0].headers["x-api-key"] == "test-key"
    assert seen[0].url.path == "/rest/1.0/artist/mbid-1/setlists"


def test_fetches_every_page(page1):
    page1 = {**page1, "total": 45}  # 45 setlists / 20 per page = 3 pages
    pages = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params["p"])
        return httpx.Response(200, json=page1)

    list(make_client(handler).iter_artist_setlists("mbid-1"))
    assert pages == ["1", "2", "3"]


def test_retries_after_429(page1):
    responses = iter(
        [httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200, json=page1)]
    )
    sleeps: list[float] = []
    page = make_client(lambda _: next(responses), sleeps).artist_setlists_page("mbid-1")

    assert page.total == 2
    assert sleeps == [3.0]  # honoured the Retry-After header


def test_gives_up_after_max_retries():
    client = make_client(lambda _: httpx.Response(503))
    with pytest.raises(SetlistFmError, match="Gave up"):
        client.artist_setlists_page("mbid-1")


def test_bad_key_is_a_clear_error():
    with pytest.raises(SetlistFmError, match="API key"):
        make_client(lambda _: httpx.Response(403)).artist_setlists_page("mbid-1")


def test_404_means_no_setlists():
    page = make_client(lambda _: httpx.Response(404)).artist_setlists_page("mbid-1")
    assert page.setlist == []


def test_throttles_between_requests(page1):
    now = [0.0]
    sleeps: list[float] = []
    client = SetlistFmClient(
        "k",
        min_interval_s=0.6,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=page1)),
        sleep=sleeps.append,
        clock=lambda: now[0],
    )
    client.artist_setlists_page("m", 1)
    now[0] = 0.2  # only 0.2s later
    client.artist_setlists_page("m", 2)
    assert sleeps == [pytest.approx(0.4)]
