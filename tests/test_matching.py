from datetime import date

import pytest

from setlist_finder.ingest import SetlistIngester
from setlist_finder.matching import SetlistIndex, Show, UnknownSongError
from setlist_finder.setlistfm import SetlistPage

# Song ids: 1 = common staple, 2 = mid, 3 = rare, 4/5 = filler
NAMES = {1: "Someday", 2: "Hard to Explain", 3: "Slow Animals", 4: "Juicebox", 5: "Reptilia"}


def show(id_: str, songs: set[int], day: int = 1) -> Show:
    return Show(id=id_, event_date=date(2020, 1, day), url=f"u/{id_}", song_ids=frozenset(songs))


@pytest.fixture
def index() -> SetlistIndex:
    return SetlistIndex(
        [
            show("full", {1, 2, 3, 4, 5}),  # all three picks, plus filler
            show("short", {2, 3}, day=2),  # two picks, missing the staple
            show("staples", {1, 2, 4, 5}, day=3),  # misses the rare one
            show("only-common", {1, 4}, day=4),
            show("nothing", {4, 5}, day=5),
            show("empty", set(), day=6),  # announced, no setlist yet
            show("filler1", {1, 4, 5}, day=7),
            show("filler2", {1, 2, 5}, day=8),
        ],
        NAMES,
    )


def test_rare_songs_weigh_more(index):
    assert index.songs[3].weight > index.songs[2].weight > index.songs[1].weight


def test_empty_setlists_are_ignored(index):
    assert "empty" not in {s.id for s in index.shows}


def test_ranks_by_coverage_then_jaccard(index):
    results = index.match([1, 2, 3])
    ids = [m.show.id for m in results]

    assert ids[0] == "full"
    assert results[0].coverage == pytest.approx(1.0)
    # Missing the rare song hurts more than missing the staple:
    assert ids.index("short") < ids.index("staples")
    assert "nothing" not in ids  # no overlap at all


def test_jaccard_breaks_ties_in_favour_of_focused_sets():
    idx = SetlistIndex(
        [show("long", {1, 2, 3, 4}), show("tight", {1, 2}, day=2), show("x", {3, 4}, day=3)],
        {1: "a", 2: "b", 3: "c", 4: "d"},
    )
    results = idx.match([1, 2])
    assert [m.show.id for m in results[:2]] == ["tight", "long"]
    assert results[0].coverage == results[1].coverage == pytest.approx(1.0)


def test_reports_matched_and_missing_rarest_first(index):
    result = next(m for m in index.match([1, 2, 3]) if m.show.id == "staples")
    assert result.matched == ("Hard to Explain", "Someday")
    assert result.missing == ("Slow Animals",)


def test_limit(index):
    assert len(index.match([1], limit=2)) == 2


def test_resolve_ignores_case_and_curly_quotes(index):
    assert index.resolve(["slow animals", "HARD TO EXPLAIN"]) == [3, 2]


def test_resolve_suggests_close_names(index):
    with pytest.raises(UnknownSongError) as err:
        index.resolve(["Slow Animal"])
    assert err.value.suggestions == ["Slow Animals"]


def test_from_db_skips_tapes(session, page1):
    page1["setlist"][0]["sets"]["set"][0]["song"][0]["tape"] = True  # Juicebox from tape
    SetlistIngester(session).ingest(SetlistPage.model_validate(page1).setlist)

    idx = SetlistIndex.from_db(session, page1["setlist"][0]["artist"]["mbid"])

    assert len(idx.shows) == 1  # second fixture show has no songs yet
    assert idx.shows[0].city == "San Francisco"
    assert "Juicebox" not in {s.name for s in idx.songs.values()}
    [m] = idx.match(idx.resolve(["I'll try anything once"]))
    assert m.coverage == 1.0


def test_filters_by_year_country_and_tour():
    from setlist_finder.matching import ShowFilter

    def placed(id_, year, country, tour=None):
        return Show(
            id=id_,
            event_date=date(year, 6, 1),
            url="u",
            song_ids=frozenset({1}),
            country=country,
            tour=tour,
        )

    idx = SetlistIndex(
        [
            placed("a", 2006, "Brazil", "First Impressions"),
            placed("b", 2022, "Brazil", "The New Abnormal"),
            placed("c", 2022, "Chile"),
        ],
        {1: "Someday"},
    )
    ids = lambda where: sorted(m.show.id for m in idx.match([1], where=where))  # noqa: E731
    assert ids(ShowFilter(year_from=2020)) == ["b", "c"]
    assert ids(ShowFilter(year_to=2010)) == ["a"]
    assert ids(ShowFilter(year_from=2020, country="Brazil")) == ["b"]
    assert ids(ShowFilter(tour="First Impressions")) == ["a"]
    facets = idx.facets()
    assert (facets.year_min, facets.year_max) == (2006, 2022)
    assert facets.countries == [("Brazil", 2), ("Chile", 1)]
    assert facets.tours == [("The New Abnormal", 1), ("First Impressions", 1)]  # newest first


def test_duplicate_listings_of_one_night_are_dropped():
    # Real case: setlist.fm has SNL 2026-11-07 twice, with 2 songs and with 1 of them.
    from setlist_finder.matching import drop_duplicate_listings

    night = dict(
        event_date=date(2026, 11, 7), url="u", venue="Saturday Night Live", city="New York"
    )
    full = Show(id="a", song_ids=frozenset({1, 2}), **night)
    part = Show(id="b", song_ids=frozenset({1}), **night)
    other_night = Show(
        id="c", song_ids=frozenset({1}), **(night | {"event_date": date(2020, 10, 31)})
    )
    assert {s.id for s in drop_duplicate_listings([part, full, other_night])} == {"a", "c"}


def test_song_stats():
    def played(id_, day, order, encore=(), year=2020):
        return Show(
            id=id_,
            event_date=date(year, 1, day),
            url=f"u/{id_}",
            song_ids=frozenset(order),
            order=tuple(order),
            encore=frozenset(encore),
        )

    idx = SetlistIndex(
        [
            played("a", 1, [3, 1, 2]),  # opens
            played("b", 2, [1, 2, 3], encore=[3]),  # closes, in the encore
            played("c", 3, [1, 2]),  # not played
            played("d", 10, [1, 3, 2], year=2022),  # two years later
        ],
        NAMES,
    )

    stats = idx.song_stats(3)

    assert [s.id for s in stats.shows] == ["a", "b", "d"]
    assert stats.first.id == "a" and stats.last.id == "d"
    assert stats.total_shows == 4
    assert stats.per_year == [(2020, 2, 3), (2021, 0, 0), (2022, 1, 1)]
    assert (stats.longest_gap.before.id, stats.longest_gap.after.id) == ("b", "d")
    assert stats.longest_gap.days == (date(2022, 1, 10) - date(2020, 1, 2)).days
    assert (stats.openers, stats.closers, stats.encores) == (1, 1, 1)


def test_song_stats_for_a_song_played_once():
    idx = SetlistIndex([show("x", {3})], NAMES)
    stats = idx.song_stats(3)
    assert stats.longest_gap is None
    assert stats.per_year == [(2020, 1, 1)]


def test_find_shows_by_name_initials_and_place():
    def named(id_, day, event, city):
        return Show(
            id=id_,
            event_date=date(2025, 10, day),
            url="u",
            song_ids=frozenset({1}),
            venue="T-Mobile Stage",
            city=city,
            country="United States",
            event=event,
        )

    idx = SetlistIndex(
        [
            named("acl1", 4, "Austin City Limits (Weekend 1)", "Austin"),
            named("acl2", 11, "Austin City Limits (Weekend 2)", "Austin"),
            named("bill", 2, "MTV $2 Bill Concert", "Los Angeles"),
            named("plain", 20, None, "Austin"),
        ],
        NAMES,
    )
    ids = lambda q: [s.id for s in idx.find_shows(q)]  # noqa: E731
    assert ids("$2 bill") == ["bill"]
    assert ids("acl") == ["acl2", "acl1"]  # initials; newest first
    assert ids("austin city") == ["acl2", "acl1"]
    assert ids("austin")[-1] == "plain"  # unnamed shows after named ones
    assert ids("weekend 2") == ["acl2"]
    assert ids("nothing like this") == []


def test_similar_shows_by_whole_setlist(index):
    similar = index.similar("full", limit=3)
    assert similar[0][0].id == "staples"  # shares 4 of its 5 songs
    assert all(s.id != "full" for s, _ in similar)
    assert similar == sorted(similar, key=lambda p: p[1], reverse=True)


def test_repeated_songs_make_a_setlist_less_alike():
    # Same songs, but one show played song 2 twice (like the $2 Bill show's repeats).
    twice = Show(
        id="twice", event_date=date(2002, 2, 2), url="u/twice",
        song_ids=frozenset({1, 2, 3}), order=(1, 2, 3, 2),
    )  # fmt: skip
    once = Show(
        id="once", event_date=date(2002, 3, 1), url="u/once",
        song_ids=frozenset({1, 2, 3}), order=(1, 2, 3),
    )  # fmt: skip
    same = Show(
        id="same", event_date=date(2002, 3, 2), url="u/same",
        song_ids=frozenset({1, 2, 3}), order=(3, 2, 1, 2),
    )  # fmt: skip
    index = SetlistIndex([twice, once, same], NAMES)
    (first, a), (second, b) = index.similar("twice")
    assert first.id == "same" and a == 1.0  # same songs, same repeats
    assert second.id == "once" and 0 < b < 1


def test_a_song_in_the_wrong_spot_counts_as_missing():
    opener_show = Show(
        id="a", event_date=date(2020, 1, 1), url="u/a", song_ids=frozenset({5, 1, 2}),
        order=(5, 1, 2), encore=frozenset({2}),
    )  # fmt: skip
    closer_show = Show(
        id="b", event_date=date(2020, 1, 2), url="u/b", song_ids=frozenset({1, 5}),
        order=(1, 5),
    )  # fmt: skip
    index = SetlistIndex([opener_show, closer_show], NAMES)
    [only] = index.match([5], positions={5: "opener"})
    assert only.show.id == "a"
    both = {m.show.id: m for m in index.match([5, 2], positions={5: "closer", 2: "encore"})}
    assert both["a"].matched == ("Hard to Explain",) and both["a"].misplaced == ("Reptilia",)
    assert both["b"].matched == ("Reptilia",) and both["b"].misplaced == ()
    with pytest.raises(ValueError):
        index.match([5], positions={5: "middle"})
