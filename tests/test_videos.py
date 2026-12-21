from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from setlist_finder.ingest import SetlistIngester
from setlist_finder.models import Setlist, ShowVideo, Video
from setlist_finder.setlistfm import SetlistPage
from setlist_finder.videos import VideoFinder, build_query
from setlist_finder.youtube.client import YouTubeVideo

MBID = "f181961b-20f7-459e-89de-920ef03c7ed0"
SF_SHOW = "63de4613"  # 12-08-2006, Golden Gate Park, San Francisco


class FakeYouTube:
    """Stands in for YouTubeClient and counts calls, so tests can check caching."""

    def __init__(self, videos: list[YouTubeVideo]) -> None:
        self._videos = videos
        self.searches: list[str] = []

    def search(self, query, *, published_after, max_results=15):
        self.searches.append(query)
        return [v.id for v in self._videos]

    def videos(self, ids):
        return [v for v in self._videos if v.id in ids]


def yt(id_: str, title: str, days_after: int = 2, duration_s: int = 3000) -> YouTubeVideo:
    return YouTubeVideo(
        id=id_,
        title=title,
        description="",
        channel="fan",
        published_at=datetime(2006, 8, 12 + days_after, tzinfo=UTC),
        duration_s=duration_s,
    )


GOOD = yt("good", "The Strokes - Golden Gate Park, San Francisco 08/12/2006 full show")
MEH = yt("meh", "The Strokes Juicebox San Francisco 2006", duration_s=240)  # one-song clip
BAD = yt("bad", "The Strokes live 2011")


@pytest.fixture
def loaded(session, page1):
    SetlistIngester(session).ingest(SetlistPage.model_validate(page1).setlist)
    return session


def test_build_query(loaded):
    query = build_query(loaded.get(Setlist, SF_SHOW))
    assert query == "The Strokes Golden Gate Park San Francisco 2006"


def test_search_scores_stores_and_caches(loaded):
    fake = FakeYouTube([BAD, MEH, GOOD])
    finder = VideoFinder(loaded, fake)

    first = finder.find(SF_SHOW)
    second = finder.find(SF_SHOW)

    assert [sv.video_id for sv in first] == ["good", "meh"]  # bad is stored but not shown
    assert [sv.video_id for sv in second] == ["good", "meh"]
    assert len(fake.searches) == 1  # second call came from the cache
    assert loaded.scalar(select(func.count()).select_from(ShowVideo)) == 3


def test_empty_search_is_remembered(loaded):
    fake = FakeYouTube([])
    finder = VideoFinder(loaded, fake)
    assert finder.find(SF_SHOW) == []
    assert finder.cached(SF_SHOW) == []  # [] means "searched, nothing"; None means "never"
    finder.find(SF_SHOW)
    assert len(fake.searches) == 1


def test_backfill_skips_searched_empty_and_future_shows(loaded):
    fake = FakeYouTube([GOOD])
    finder = VideoFinder(loaded, fake)

    # Fixture has the 2006 show (with songs) and a 2026 show with no songs.
    assert finder.backfill(MBID, limit=10, today=date(2030, 1, 1)) == 1
    assert finder.backfill(MBID, limit=10, today=date(2030, 1, 1)) == 0  # already searched
    assert len(fake.searches) == 1


def test_backfill_skips_future_shows(loaded):
    finder = VideoFinder(loaded, FakeYouTube([GOOD]))
    assert finder.backfill(MBID, limit=10, today=date(2000, 1, 1)) == 0


def test_rescore_uses_stored_data(loaded):
    VideoFinder(loaded, FakeYouTube([GOOD])).find(SF_SHOW)
    row = loaded.scalar(select(ShowVideo))
    row.score = 0.0  # pretend the old scoring rules said otherwise
    loaded.commit()

    assert VideoFinder(loaded).rescore() == 1  # no client needed
    assert loaded.scalar(select(ShowVideo)).score > 0.5
    assert loaded.get(Video, "good").title.startswith("The Strokes")


def test_clips_of_picked_songs_come_first(loaded):
    finder = VideoFinder(loaded, FakeYouTube([GOOD, MEH]))
    assert [sv.video_id for sv in finder.find(SF_SHOW)] == ["good", "meh"]
    # "meh" is a Juicebox clip; if the user picked Juicebox, show it first.
    assert [sv.video_id for sv in finder.find(SF_SHOW, songs=["Juicebox"])] == ["meh", "good"]


def test_full_show_comes_first_when_several_songs_picked(loaded):
    finder = VideoFinder(loaded, FakeYouTube([GOOD, MEH]))
    # One song: the Juicebox clip wins. Two songs: the full show covers both.
    assert finder.find(SF_SHOW, songs=["Juicebox"])[0].video_id == "meh"
    assert finder.find(SF_SHOW, songs=["Juicebox", "Hard to Explain"])[0].video_id == "good"
