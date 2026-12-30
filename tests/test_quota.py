from datetime import date

import httpx
import pytest
from sqlalchemy import create_engine

from setlist_finder.db import make_engine
from setlist_finder.models import Base
from setlist_finder.quota import DailyQuota, QuotaExceeded
from setlist_finder.setlistfm import SetlistFmClient

DAY = date(2026, 12, 20)


@pytest.fixture
def engine():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine


def test_counts_up_to_the_limit_then_refuses(engine):
    quota = DailyQuota(engine, "setlistfm", limit=3)
    assert [quota.consume(today=DAY) for _ in range(3)] == [1, 2, 3]
    with pytest.raises(QuotaExceeded):
        quota.consume(today=DAY)


def test_usage_survives_a_new_quota_object(engine):
    # Simulates a second run of the program on the same day.
    DailyQuota(engine, "setlistfm", limit=2).consume(today=DAY)
    DailyQuota(engine, "setlistfm", limit=2).consume(today=DAY)
    with pytest.raises(QuotaExceeded):
        DailyQuota(engine, "setlistfm", limit=2).consume(today=DAY)


def test_resets_each_day_and_is_per_api(engine):
    quota = DailyQuota(engine, "setlistfm", limit=1)
    quota.consume(today=DAY)
    assert quota.consume(today=date(2026, 12, 21)) == 1
    assert DailyQuota(engine, "youtube", limit=1).consume(today=DAY) == 1


def test_multi_unit_requests(engine):
    quota = DailyQuota(engine, "youtube", limit=250)
    quota.consume(100, today=DAY)
    quota.consume(100, today=DAY)
    with pytest.raises(QuotaExceeded):
        quota.consume(100, today=DAY)  # would be 300 > 250


def test_client_stops_before_sending_once_quota_is_used(engine, page1):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=page1)

    client = SetlistFmClient(
        "k",
        min_interval_s=0,
        quota=DailyQuota(engine, "setlistfm", limit=1),
        transport=httpx.MockTransport(handler),
    )
    client.artist_setlists_page("m", 1)
    with pytest.raises(QuotaExceeded):
        client.artist_setlists_page("m", 2)
    assert len(sent) == 1  # the second request never left the machine


def test_neon_style_url_gets_ssl_for_pg8000():
    engine = make_engine(
        "postgresql+pg8000://u:p@ep-x.neon.tech/db?sslmode=require&channel_binding=require"
    )
    assert "sslmode" not in str(engine.url)
    assert "channel_binding" not in str(engine.url)


def test_plain_postgresql_url_uses_pg8000():
    engine = make_engine("postgresql://u:p@ep-x.neon.tech/db?sslmode=require")
    assert engine.url.drivername == "postgresql+pg8000"


def test_init_db_adds_new_columns_to_old_tables():
    from sqlalchemy import create_engine, inspect, text

    from setlist_finder.db import init_db

    engine = create_engine("sqlite://")
    init_db(engine)
    with engine.begin() as conn:  # make it look like a database from before these existed
        conn.execute(text("ALTER TABLE videos DROP COLUMN category_id"))
        conn.execute(text("ALTER TABLE videos DROP COLUMN embeddable"))
    init_db(engine)
    columns = {c["name"] for c in inspect(engine).get_columns("videos")}
    assert {"category_id", "embeddable"} <= columns
    init_db(engine)  # running again is a no-op
