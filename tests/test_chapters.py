from datetime import UTC, date, datetime

from setlist_finder.youtube.chapters import (
    chapter_for_show,
    chapter_for_song,
    is_show_compilation,
    parse_chapters,
)
from setlist_finder.youtube.client import YouTubeVideo
from setlist_finder.youtube.scoring import ShowContext, score_video

# Real description of a multi-show compilation that was wrongly matched to
# both Chicago (it has a chapter) and Atlanta (only mentioned as a lost recording).
COMPILATION = """These are all of the recorded performances of Killing Lies on the tour.

00:00 Tokyo Duo Music Exchange, 11/18/2005
03:53 Virgin Festival Toronto, 09/10/2006
08:06 Chicago Charter One Pavilion, 09/15/2006 (Incomplete)
08:57 Boston Bank of America Pavilion, 09/12/2006
13:31 Kansas City Memorial Hall, 10/01/2006

The only exception is one lost concert recording; the Atlanta 09/22/2006 at the
HiFi Buys Amphitheatre."""

FULL_SHOW = """The Strokes live, full set.

Setlist:
0:00 Intro
1:05 Juicebox
4:40 Killing Lies
1:02:10 Take It or Leave It
"""


def video(title: str, description: str, duration_s: int = 1084) -> YouTubeVideo:
    return YouTubeVideo(
        id="v",
        title=title,
        description=description,
        channel="fan",
        published_at=datetime(2022, 7, 11, tzinfo=UTC),
        duration_s=duration_s,
    )


def test_parse_chapters():
    chapters = parse_chapters(FULL_SHOW)
    assert [(c.start_s, c.label) for c in chapters] == [
        (0, "Intro"),
        (65, "Juicebox"),
        (280, "Killing Lies"),
        (3730, "Take It or Leave It"),
    ]
    assert chapters[-1].start_text == "1:02:10"


def test_single_timestamp_is_not_chapters():
    assert parse_chapters("Recorded at 9:30 by me") == []


def test_compilation_detection_and_show_chapter():
    chapters = parse_chapters(COMPILATION)
    assert is_show_compilation(chapters)
    assert not is_show_compilation(parse_chapters(FULL_SHOW))
    assert chapter_for_show(chapters, date(2006, 9, 15)).start_s == 8 * 60 + 6
    assert chapter_for_show(chapters, date(2006, 9, 22)) is None  # Atlanta: not a chapter


def test_chapter_for_song_ignores_case_and_punctuation():
    chapters = parse_chapters(FULL_SHOW)
    assert chapter_for_song(chapters, "killing lies").start_s == 280
    assert chapter_for_song(chapters, "Reptilia") is None


def test_compilation_only_matches_the_show_it_has_a_chapter_for():
    v = video("The Strokes - Killing Lies live (2005-2006 Tour)", COMPILATION)
    chicago = score_video(v, ShowContext(date(2006, 9, 15), "Charter One Pavilion", "Chicago"))
    atlanta = score_video(v, ShowContext(date(2006, 9, 22), "HiFi Buys Amphitheatre", "Atlanta"))

    assert chicago.accepted
    assert any("chapter for this show at 8:06" in r for r in chicago.reasons)
    assert not atlanta.accepted
    assert any("compilation of other shows" in r for r in atlanta.reasons)
