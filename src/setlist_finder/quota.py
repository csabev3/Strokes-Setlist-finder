"""Daily API quotas that persist across runs.

A per-second limit only needs a timer in memory (see ApiClient._throttle).
A per-day limit has to survive restarts, cron runs and crashes, so we count
usage in the database: one row per (api, day). "Day" is in the API's own time
zone: YouTube's quota resets at midnight Pacific time, not UTC.

`consume()` is a single atomic SQL statement:

    INSERT ... ON CONFLICT (api, day)
    DO UPDATE SET used = used + n  WHERE used + n <= limit
    RETURNING used

If the update would go over the limit, no row comes back and we refuse the
request *before* sending it. Because it's one statement, two processes running
at once can't both squeeze in the "last" request.
"""

from datetime import UTC, date, datetime, tzinfo

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Engine

from setlist_finder.models import ApiUsage


class QuotaExceeded(RuntimeError):
    pass


class DailyQuota:
    def __init__(self, engine: Engine, api: str, limit: int, tz: tzinfo = UTC) -> None:
        self.engine = engine
        self.api = api
        self.limit = limit
        self.tz = tz  # when this API's "day" starts

    def consume(self, units: int = 1, today: date | None = None) -> int:
        """Record `units` of usage; raise QuotaExceeded instead if it would pass the limit.

        Returns the total used today, including this call.
        """
        day = today or datetime.now(self.tz).date()
        if units > self.limit:
            raise QuotaExceeded(f"{self.api}: {units} units is more than the daily limit.")

        dialect = postgresql if self.engine.dialect.name == "postgresql" else sqlite
        table = ApiUsage.__table__
        stmt = (
            dialect.insert(table)
            .values(api=self.api, day=day, used=units)
            .on_conflict_do_update(
                index_elements=[table.c.api, table.c.day],
                set_={"used": table.c.used + units},
                where=table.c.used + units <= self.limit,
            )
            .returning(table.c.used)
        )
        with self.engine.begin() as conn:
            used = conn.execute(stmt).scalar()
        if used is None:
            raise QuotaExceeded(
                f"{self.api}: daily limit of {self.limit} reached; try again tomorrow ({self.tz})."
            )
        return used
