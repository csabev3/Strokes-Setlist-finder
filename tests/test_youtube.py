from datetime import UTC, date, datetime

import httpx
import pytest

from setlist_finder.quota import QuotaExceeded
from setlist_finder.youtube.client import YouTubeClient, YouTubeError, YouTubeVideo, parse_duration
from setlist_finder.youtube.scoring import (
    MIN_SCORE,
    ShowContext,
    date_patterns,
    looks_pro_shot,
    normalize,
    score_video,
)
from setlist_finder.youtube.text import parse_video_id

SHOW = ShowContext(date(2022, 3, 25), "Autódromo de Interlagos", "São Paulo")


def video(title: str, **kw) -> YouTubeVideo:
    defaults = dict(
        id="abc",
        title=title,
        description="",
        channel="some fan",
        published_at=datetime(2022, 3, 27, tzinfo=UTC),
        duration_s=300,
    )
    return YouTubeVideo(**(defaults | kw))


# ---- client -----------------------------------------------------------------


def make_client(handler) -> YouTubeClient:
    return YouTubeClient("secret-key", transport=httpx.MockTransport(handler))


def test_parse_duration():
    assert parse_duration("PT1H2M3S") == 3723
    assert parse_duration("PT4M") == 240
    assert parse_duration("P0D") is None  # live stream
    assert parse_duration("garbage") is None


def test_search_sends_key_in_header_not_url():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"items": [{"id": {"videoId": "v1"}}]})

    ids = make_client(handler).search("the strokes", published_after=date(2022, 3, 25))

    assert ids == ["v1"]
    assert seen[0].headers["X-Goog-Api-Key"] == "secret-key"
    assert "secret-key" not in str(seen[0].url)
    assert seen[0].url.params["publishedAfter"] == "2022-03-25T00:00:00Z"


def test_videos_parses_details():
    item = {
        "id": "v1",
        "snippet": {
            "title": "The Strokes live",
            "description": "d",
            "channelTitle": "c",
            "publishedAt": "2022-03-26T03:00:00Z",
        },
        "contentDetails": {"duration": "PT1H30M"},
    }
    [v] = make_client(lambda _: httpx.Response(200, json={"items": [item]})).videos(["v1"])
    assert v.duration_s == 5400
    assert v.published_at == datetime(2022, 3, 26, 3, tzinfo=UTC)
    assert v.url == "https://www.youtube.com/watch?v=v1"


def test_quota_error_is_quota_exceeded():
    body = {"error": {"message": "quota", "errors": [{"reason": "quotaExceeded"}]}}
    client = make_client(lambda _: httpx.Response(403, json=body))
    with pytest.raises(QuotaExceeded):
        client.search("x", published_after=date(2022, 1, 1))


def test_other_errors_are_clear():
    body = {"error": {"message": "API key not valid", "errors": [{"reason": "badRequest"}]}}
    client = make_client(lambda _: httpx.Response(400, json=body))
    with pytest.raises(YouTubeError, match="API key not valid"):
        client.search("x", published_after=date(2022, 1, 1))


# ---- scoring ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "2022-03-25",
        "25/03/2022",
        "25.3.22",
        "03/25/2022",
        "March 25th",
        "25 Mar",
        "25th of March 2022",
    ],
)
def test_date_patterns_match_common_formats(text):
    assert any(p.search(normalize(text)) for p in date_patterns(date(2022, 3, 25)))


@pytest.mark.parametrize("text", ["2022-03-26", "25/04/2022", "March 2", "125 march"])
def test_date_patterns_reject_other_dates(text):
    assert not any(p.search(normalize(text)) for p in date_patterns(date(2022, 3, 25)))


def test_full_show_with_date_and_place_scores_high():
    result = score_video(
        video("The Strokes - Full Show - Interlagos, São Paulo 25/03/2022", duration_s=4800),
        SHOW,
    )
    assert result.score > 0.9  # 3 of 4 place words: "autodromo" is missing
    assert result.accepted


def test_fan_clip_with_year_and_city_is_accepted():
    result = score_video(video("The Strokes - Reptilia (São Paulo 2022)"), SHOW)
    assert result.accepted


def test_requires_strokes():
    result = score_video(video("Lollapalooza Brasil 25/03/2022 Interlagos"), SHOW)
    assert result.score == 0
    assert not result.accepted


def test_official_channel_counts_as_strokes():
    result = score_video(video("Live in São Paulo 25/03/2022", channel="The Strokes"), SHOW)
    assert result.accepted


def test_uploaded_before_show_is_rejected():
    early = video("The Strokes São Paulo 2022", published_at=datetime(2022, 3, 1, tzinfo=UTC))
    assert score_video(early, SHOW).score == 0


def test_wrong_year_is_penalised():
    right = score_video(video("The Strokes São Paulo 2022"), SHOW)
    wrong = score_video(video("The Strokes São Paulo 2017"), SHOW)
    assert wrong.score < right.score
    assert not wrong.accepted


def test_shorts_are_penalised():
    long = score_video(video("The Strokes São Paulo 2022"), SHOW)
    short = score_video(video("The Strokes São Paulo 2022", duration_s=30), SHOW)
    assert short.score < long.score


def test_reasons_explain_the_score():
    result = score_video(video("The Strokes São Paulo 2022"), SHOW)
    assert any("year" in r for r in result.reasons)
    assert any("paulo" in r for r in result.reasons)
    assert MIN_SCORE > 0


def test_other_tour_stop_is_rejected():
    # Real case: Lollapalooza Chile (Mar 20) came up when searching for Brazil (Mar 25).
    chile = video(
        "The Strokes - Lollapalooza Chile, Santiago, CL (Mar 20, 2022) HDTV", duration_s=4800
    )
    result = score_video(chile, SHOW)
    assert not result.accepted
    assert any("different date" in r for r in result.reasons)


def test_generic_full_set_of_another_show_is_not_accepted():
    # Real case: "Outside Lands 2026 | Full Set" was shown for Coachella 2026 on
    # year + length + "full set" alone. Nothing in it points at this show.
    other_festival = video("The Strokes | Outside Lands 2022 | Full Set", duration_s=4571)
    result = score_video(other_festival, SHOW)
    assert not result.accepted
    assert any("no date or place" in r for r in result.reasons)


def test_full_set_with_this_shows_place_is_accepted():
    here = video("The Strokes | Interlagos 2022 | Full Set", duration_s=4571)
    assert score_video(here, SHOW).accepted


def test_videos_parses_category_and_embeddable():
    item = {
        "id": "v1",
        "snippet": {
            "title": "t",
            "channelTitle": "c",
            "publishedAt": "2022-03-26T03:00:00Z",
            "categoryId": "25",
        },
        "contentDetails": {"duration": "PT4M"},
        "status": {"embeddable": False},
    }
    [v] = make_client(lambda _: httpx.Response(200, json={"items": [item]})).videos(["v1"])
    assert v.category_id == "25"
    assert v.embeddable is False


def test_news_category_is_rejected():
    # Real case: a news report on the band's Coachella speech came up for Coachella.
    news = video("The Strokes São Paulo 2022 25/03/2022", category_id="25")
    result = score_video(news, SHOW)
    assert result.score == 0
    assert any("News" in r for r in result.reasons)


def test_commentary_words_are_penalised():
    clip = score_video(video("The Strokes São Paulo 2022"), SHOW)
    talk = score_video(video("The Strokes São Paulo 2022", channel="Noticias LAT"), SHOW)
    assert talk.score < clip.score
    assert not talk.accepted


def test_videos_that_cant_be_embedded_are_rejected():
    blocked = video("The Strokes São Paulo 25/03/2022", embeddable=False)
    assert score_video(blocked, SHOW).score == 0


def test_news_in_description_is_penalised():
    # Real case: a Page Six report (category "Entertainment") on the band's Coachella speech.
    clip = score_video(video("The Strokes São Paulo 2022 performance"), SHOW)
    report = score_video(
        video(
            "The Strokes São Paulo 2022 performance",
            description="The Strokes delivered a message... More news: pagesix.com",
        ),
        SHOW,
    )
    assert report.score < clip.score
    assert not report.accepted


def test_date_patterns_allow_common_month_typos():
    # Real case: the MTV $2 Bill concert video says "Recorded 2nd Feburary 2002".
    from setlist_finder.youtube.text import date_patterns, normalize

    text = normalize("Recorded 2nd Feburary 2002 for MTV")
    assert any(p.search(text) for p in date_patterns(date(2002, 2, 2)))


SNL_2020 = ShowContext(
    date(2020, 10, 31),
    "Saturday Night Live",
    "New York",
    songs=("Bad Decisions", "The Adults Are Talking"),
)


def snl_clip(title: str) -> YouTubeVideo:
    # Real cases: SNL clips rarely have a date, and are often uploaded years later.
    return video(title, published_at=datetime(2021, 2, 25, tzinfo=UTC), duration_s=270)


def test_snl_initials_and_the_spots_own_song_identify_a_tv_performance():
    result = score_video(
        snl_clip("The Strokes - The Adults Are Talking (Live SNL) Full HD"), SNL_2020
    )
    assert result.accepted
    assert any("initials" in r for r in result.reasons)
    assert any("names a song" in r for r in result.reasons)


def test_a_later_snl_appearance_is_not_accepted_for_this_one():
    # SNL 2026 played Lonely in the Future, which wasn't in the 2020 spot.
    assert not score_video(
        snl_clip("The Strokes - Lonely in the Future (Live from SNL)"), SNL_2020
    ).accepted


def test_song_names_only_count_for_short_spots():
    concert = ShowContext(
        date(2022, 3, 25), "Autódromo de Interlagos", "São Paulo", songs=("Reptilia",) * 15
    )
    plain = score_video(video("The Strokes Reptilia 2022"), SHOW)
    with_songs = score_video(video("The Strokes Reptilia 2022"), concert)
    assert plain.score == with_songs.score


@pytest.mark.parametrize(
    ("title", "channel", "duration_s"),
    [
        ("The Strokes - Last Nite (Ao Vivo) | Primavera Sound 2026", "Música Multishow", 183),
        ("The Strokes - Reptilia (Live)", "The Strokes", 220),
        ("The Strokes - Someday (Lollapalooza webcast)", "fan", 200),
        ("The Strokes - Outside Lands 2021 HD", "World Music Festivals CH5", 3726),
        ("The Strokes - Irving Plaza 2021 (soundboard audio)", "fan", 3312),
        ("The Strokes - The Adults Are Talking (Live SNL)", "fan", 240),  # TV show
        ("The Strokes - Live at MTV $2 Dollar Bill Concert", "gigarchive", 3780),
    ],
)
def test_looks_pro_shot(title, channel, duration_s):
    assert looks_pro_shot(title, channel, duration_s)


@pytest.mark.parametrize(
    ("title", "duration_s"),
    [
        ("The Strokes - Live at United Center, Chicago 6/17/26", 4255),  # fan-filmed arena show
        ("The Strokes - Someday - Lollapalooza Argentina 2017", 132),  # fan clip at a festival
        ("The Strokes FULL SET from the pit - Lollapalooza 2022", 4800),  # says it's a fan's
        # A whole festival set isn't proof: fans film those too.
        ("The Strokes México 26 Corona Capital 4K Full Concert", 5520),
        ("The Strokes Coachella 2026 #shorts webcast", 40),
    ],
)
def test_fan_filmed_is_not_pro_shot(title, duration_s):
    assert not looks_pro_shot(title, "fan", duration_s)


@pytest.mark.parametrize(
    "link",
    [
        "https://youtu.be/KJWWMTQxPyE?si=8fxM86xux3dOlqni",
        "https://www.youtube.com/watch?v=KJWWMTQxPyE&t=30s",
        "https://www.youtube.com/watch?feature=share&v=KJWWMTQxPyE",
        "https://youtube.com/shorts/KJWWMTQxPyE",
        "KJWWMTQxPyE",
    ],
)
def test_parse_video_id(link):
    assert parse_video_id(link) == "KJWWMTQxPyE"


def test_parse_video_id_rejects_other_links():
    with pytest.raises(ValueError):
        parse_video_id("https://example.com/watch?v=nope")


def test_pro_shot_reviews_file_parses():
    from pathlib import Path

    from setlist_finder.cli import read_pro_shot_reviews

    path = Path(__file__).parent.parent / "data" / "pro_shot_reviews.csv"
    labels = read_pro_shot_reviews(str(path))
    assert labels["KJWWMTQxPyE"] is True  # Summer Sonic 2026 broadcast re-upload
    assert set(labels.values()) <= {True, False, None}


ACL = ShowContext(
    date(2025, 10, 4), "T-Mobile Stage", "Austin", event="Austin City Limits (Weekend 1)"
)


def test_event_name_counts_as_the_place():
    after = datetime(2025, 10, 20, tzinfo=UTC)  # not within 14 days: no upload bonus
    full_name = score_video(video("The Strokes - Austin City Limits 2025", published_at=after), ACL)
    initials = score_video(video("The Strokes ACL 2025 Full Set", published_at=after), ACL)
    assert full_name.accepted and initials.accepted
    assert any("ACL" in r for r in initials.reasons)
    # Without the event name, the title says nothing about T-Mobile Stage.
    no_event = ShowContext(ACL.event_date, ACL.venue, "Dallas")
    title = video("The Strokes - Austin City Limits 2025", published_at=after)
    assert not score_video(title, no_event).accepted


def test_part_of_an_event_name_is_another_edition():
    lolla = ShowContext(
        date(2022, 3, 19), "Flow Stage", "San Isidro", event="Lollapalooza Argentina"
    )
    after = datetime(2022, 4, 20, tzinfo=UTC)
    chile = score_video(video("The Strokes - Lollapalooza Chile 2022", published_at=after), lolla)
    title = "The Strokes Lollapalooza Argentina 2022"
    argentina = score_video(video(title, published_at=after), lolla)
    assert not any("place" in r for r in chile.reasons)
    assert any("place" in r for r in argentina.reasons)


def test_generic_venue_words_are_not_the_place():
    v_fest = ShowContext(date(2004, 8, 22), "Hylands Park", "Chelmsford")
    t_in_the_park = video("The Strokes - T in the Park festival 2004", duration_s=2720)
    assert not score_video(t_in_the_park, v_fest).accepted


def test_the_other_weekend_is_another_show():
    weekend_1 = ShowContext(
        date(2026, 4, 11), "Coachella Stage", "Indio", event="Coachella (Weekend 1)"
    )
    after = datetime(2026, 5, 20, tzinfo=UTC)
    other = score_video(
        video("The Strokes - Reptilia (Coachella 2026) Weekend 2", published_at=after), weekend_1
    )
    same = score_video(
        video("The Strokes - Reptilia (Coachella 2026) W1", published_at=after), weekend_1
    )
    assert not other.accepted
    assert same.accepted


def test_the_other_weekend_in_the_description():
    weekend_1 = ShowContext(
        date(2026, 4, 11), "Coachella Stage", "Indio", event="Coachella (Weekend 1)"
    )
    after = datetime(2026, 5, 20, tzinfo=UTC)
    title = "The Strokes - Reptilia (Live at Coachella 2026)"
    other = video(title, published_at=after, description="The loudest moment of weekend 2.")
    both = video(title, published_at=after, description="Filmed at weekend 1 and weekend 2.")
    assert not score_video(other, weekend_1).accepted
    assert score_video(both, weekend_1).accepted
