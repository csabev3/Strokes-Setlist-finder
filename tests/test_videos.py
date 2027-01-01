from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from setlist_finder.ingest import SetlistIngester
from setlist_finder.models import Setlist, ShowVideo, Video
from setlist_finder.setlistfm import SetlistPage
from setlist_finder.videos import VideoFinder, build_query, rank_for_songs, song_tier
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


def test_build_query_uses_the_event_name(loaded):
    setlist = loaded.get(Setlist, SF_SHOW)
    setlist.event_name = "Outside Lands (Day 1)"
    assert build_query(setlist) == "The Strokes Outside Lands 2006"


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


SETLIST_DESC = "Full set!\n0:00 Juicebox\n4:40 Hard to Explain\n9:10 Take It or Leave It\n"
FULL_WITH_CHAPTERS = YouTubeVideo(
    id="chap",
    title="The Strokes - Golden Gate Park, San Francisco 08/12/2006",
    description=SETLIST_DESC,
    channel="fan",
    published_at=datetime(2006, 8, 14, tzinfo=UTC),
    duration_s=3600,
)


def test_one_song_starts_at_its_chapter(loaded):
    [pick] = VideoFinder(loaded, FakeYouTube([FULL_WITH_CHAPTERS])).find(
        SF_SHOW, songs=["Hard to Explain"]
    )
    assert pick.start_s == 280
    assert pick.start_label == "Hard to Explain"


def test_several_songs_get_jump_points_and_start_at_zero(loaded):
    [pick] = VideoFinder(loaded, FakeYouTube([FULL_WITH_CHAPTERS])).find(
        SF_SHOW, songs=["Take It or Leave It", "Hard to Explain"]
    )
    assert pick.start_s is None
    assert [(m.song, m.start_s) for m in pick.song_moments] == [
        ("Hard to Explain", 280),
        ("Take It or Leave It", 550),
    ]


def test_one_song_prefers_a_jumpable_full_show_over_a_plain_one(loaded):
    plain = YouTubeVideo(**(FULL_WITH_CHAPTERS.model_dump() | {"id": "plain", "description": ""}))
    picks = VideoFinder(loaded, FakeYouTube([plain, FULL_WITH_CHAPTERS])).find(
        SF_SHOW, songs=["Hard to Explain"]
    )
    assert [p.video_id for p in picks] == ["chap", "plain"]


def test_video_is_only_shown_for_its_best_matching_show(loaded):
    from setlist_finder.models import VideoSearch

    VideoFinder(loaded, FakeYouTube([GOOD])).find(SF_SHOW)
    loaded.scalar(select(ShowVideo)).score = 0.6
    # Pretend the same video was also found, with a higher score, for another show.
    other = Setlist(
        id="other", version_id="1", artist_mbid=MBID, event_date=date(2006, 8, 13), url="u"
    )
    loaded.add_all(
        [
            other,
            ShowVideo(setlist_id="other", video_id="good", score=0.99, reasons=""),
            VideoSearch(setlist_id="other", query="q", result_count=1),
        ]
    )
    loaded.commit()

    finder = VideoFinder(loaded)
    assert finder.cached(SF_SHOW) == []
    assert [p.video_id for p in finder.cached("other")] == ["good"]


def add_twin_show(session, show_id: str, event_date: date) -> Setlist:
    """Another show at the SF show's venue on another date."""
    sf = session.get(Setlist, SF_SHOW)
    twin = Setlist(
        id=show_id,
        version_id="1",
        artist_mbid=MBID,
        venue_id=sf.venue_id,
        event_date=event_date,
        url="u",
    )
    session.add(twin)
    session.commit()
    return twin


def test_nearby_shows_in_one_city_share_search_results(loaded):
    # Real case: both Coachella weekends run the same search, and YouTube's
    # top 15 differ. The right video for weekend 2 only came up for weekend 1.
    add_twin_show(loaded, "night2", date(2006, 8, 20))
    night2_clip = yt("n2", "The Strokes San Francisco 08/20/2006", days_after=10, duration_s=300)

    finder = VideoFinder(loaded, FakeYouTube([night2_clip]))
    finder.find(SF_SHOW)  # the clip turns up in night 1's search
    assert finder.cached(SF_SHOW) == []  # wrong date for night 1

    finder.client = FakeYouTube([])  # night 2's own search finds nothing
    assert [p.video_id for p in finder.find("night2")] == ["n2"]


def test_rescore_shares_results_between_shows_searched_earlier(loaded):
    from setlist_finder.models import VideoSearch

    VideoFinder(loaded, FakeYouTube([GOOD])).find(SF_SHOW)
    # Night 2 was searched before results were shared, and found nothing itself.
    add_twin_show(loaded, "night2", date(2006, 8, 20))
    loaded.add(VideoSearch(setlist_id="night2", query="q", result_count=0))
    loaded.commit()
    assert VideoFinder(loaded).share_related() == 1
    assert loaded.get(ShowVideo, ("night2", "good")) is not None
    assert VideoFinder(loaded).share_related() == 0  # nothing new the second time


def test_refresh_details_updates_and_hides_deleted_videos(loaded):
    VideoFinder(loaded, FakeYouTube([GOOD, MEH])).find(SF_SHOW)
    # YouTube now says: GOOD is a news video, MEH is gone (missing from the reply).
    news = GOOD.model_copy(update={"category_id": "25"})
    finder = VideoFinder(loaded, FakeYouTube([news]))
    assert finder.refresh_details() == (1, 1)
    assert loaded.get(Video, "good").category_id == "25"
    assert loaded.get(Video, "meh").embeddable is False
    finder.rescore()
    assert finder.cached(SF_SHOW) == []


def test_video_status_rates_videos_for_the_picked_songs(loaded):
    finder = VideoFinder(loaded, FakeYouTube([GOOD, MEH]))
    finder.find(SF_SHOW)
    juicebox = finder.video_status({SF_SHOW: ["Juicebox"]})[SF_SHOW]
    assert juicebox.fit == 6  # MEH is a Juicebox clip: tier 3, x 2, not pro
    assert finder.video_status({SF_SHOW: ["Hard to Explain"]})[SF_SHOW].fit == 2  # full show
    assert finder.video_status({"never-searched": ["Juicebox"]}) == {}
    assert juicebox.kinds == {(True, False), (False, False)}  # GOOD full show, MEH clip
    assert juicebox.has(full_show=True) and not juicebox.has(pro_shot=True)


def test_refresh_keeps_videos_reported_unplayable_hidden(loaded):
    finder = VideoFinder(loaded, FakeYouTube([GOOD]))
    finder.find(SF_SHOW)
    assert finder.mark_unplayable("good")
    assert finder.cached(SF_SHOW) == []
    finder.refresh_details()  # YouTube's API still says embeddable...
    finder.rescore()
    assert loaded.get(Video, "good").embed_blocked is True
    assert finder.cached(SF_SHOW) == []  # ...but the player said otherwise


ENDS_BEFORE_ENCORE = "\n".join(
    # Real case: "my phone gave up before the encore" (Columbia, MD 2026).
    ["0:00 Juicebox", "3:10 Hard to Explain", "6:40 Someday", "10:05 Reptilia", "13:30 Last Nite"]
)


def test_songs_missing_from_a_recordings_tracklist(loaded):
    VideoFinder(loaded, FakeYouTube([GOOD])).find(SF_SHOW)
    loaded.get(Video, "good").description = ENDS_BEFORE_ENCORE
    loaded.commit()
    sv = loaded.scalar(select(ShowVideo))

    [pick] = rank_for_songs([sv], ["Reptilia", "Clampdown"], event_date=date(2006, 8, 12))
    assert pick.missing_songs == ("Clampdown",)
    assert song_tier(pick, ["Reptilia", "Clampdown"]) == 1  # covers only some

    [pick] = rank_for_songs([sv], ["Clampdown"], event_date=date(2006, 8, 12))
    assert song_tier(pick, ["Clampdown"]) == 0  # a full show, but not of this song


def test_a_clip_beats_a_recording_that_lacks_the_songs(loaded):
    VideoFinder(loaded, FakeYouTube([GOOD, MEH])).find(SF_SHOW)
    loaded.get(Video, "good").description = ENDS_BEFORE_ENCORE.replace("Juicebox", "Intro")
    loaded.commit()
    picks = VideoFinder(loaded).cached(SF_SHOW, songs=["Juicebox", "Clampdown"])
    assert [p.video_id for p in picks] == ["meh", "good"]  # meh is a Juicebox clip


def test_pro_shot_wins_among_equally_good_videos(loaded):
    fan = yt("fan", "The Strokes - Golden Gate Park San Francisco 08/12/2006 full show")
    pro = yt("pro", "The Strokes - Golden Gate Park San Francisco 08/12/2006 webcast")
    finder = VideoFinder(loaded, FakeYouTube([fan, pro]))
    picks = finder.find(SF_SHOW, songs=["Juicebox", "Hard to Explain"])
    assert [p.video_id for p in picks] == ["pro", "fan"]
    assert picks[0].pro_shot and not picks[1].pro_shot


def test_hand_added_video_is_shown_and_survives_rescoring(loaded):
    # A title with nothing that ties it to the show: score_video() alone rejects it.
    vague = yt("vague", "The Strokes - Juicebox (Live SS 2006)", duration_s=240)
    setlist = loaded.get(Setlist, SF_SHOW)
    finder = VideoFinder(loaded)

    row = finder.add_manual(setlist, vague, pro_shot=True)

    assert row.manual and row.score == 1.0
    assert row.reasons.startswith("added by hand")
    assert loaded.get(Video, "vague").pro_shot is True
    finder.rescore()
    assert loaded.get(ShowVideo, (SF_SHOW, "vague")).score == 1.0
    # Its show still gets searched normally later, and the search keeps it.
    VideoFinder(loaded, FakeYouTube([GOOD, vague])).find(SF_SHOW)
    picks = finder.cached(SF_SHOW, songs=["Juicebox"])
    assert "vague" in [p.video_id for p in picks]
    # ...unless YouTube won't play it on other sites.
    finder.mark_unplayable("vague")
    assert "vague" not in [p.video_id for p in finder.cached(SF_SHOW)]
