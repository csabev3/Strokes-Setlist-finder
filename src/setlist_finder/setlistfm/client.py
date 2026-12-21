"""A small, polite HTTP client for setlist.fm.

"Polite" means two things:
  1. Throttling: never send requests faster than `min_interval_s` apart,
     so we stay under setlist.fm's rate limit (about 2 requests/second).
  2. Daily cap: if a `DailyQuota` is given, every request (retries too) is
     counted in the database before it is sent, and refused once the day's
     limit is reached.
  3. Retrying: if the server says "too many requests" (429) or has a
     temporary error (5xx), wait and try again with exponential backoff
     instead of crashing.
"""

import logging
import math
import time
from collections.abc import Callable, Iterator

import httpx

from setlist_finder.quota import DailyQuota
from setlist_finder.setlistfm.schemas import SetlistIn, SetlistPage

log = logging.getLogger(__name__)

BASE_URL = "https://api.setlist.fm/rest/1.0"


class SetlistFmError(RuntimeError):
    pass


class SetlistFmClient:
    def __init__(
        self,
        api_key: str,
        *,
        min_interval_s: float = 0.6,
        max_retries: int = 5,
        quota: DailyQuota | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise SetlistFmError("SETLISTFM_API_KEY is not set; add it to your .env file.")
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers={
                "x-api-key": api_key,
                "Accept": "application/json",
                "User-Agent": "setlist-finder/0.1",
            },
            timeout=30.0,
            transport=transport,  # tests pass a fake transport; None means real network
        )
        self._min_interval_s = min_interval_s
        self._max_retries = max_retries
        self._quota = quota
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "SetlistFmClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- public API -------------------------------------------------------

    def artist_setlists_page(self, mbid: str, page: int = 1) -> SetlistPage:
        """One page (20 setlists) of an artist's setlists, newest first."""
        data = self._get(f"/artist/{mbid}/setlists", params={"p": page})
        if data is None:  # 404: artist has no setlists, or page is past the end
            return SetlistPage(total=0, page=page)
        return SetlistPage.model_validate(data)

    def iter_artist_setlists(self, mbid: str) -> Iterator[SetlistIn]:
        """Yield every setlist for an artist, fetching page after page."""
        first = self.artist_setlists_page(mbid, 1)
        yield from first.setlist
        total_pages = math.ceil(first.total / first.items_per_page) if first.total else 0
        log.info("%d setlists across %d pages", first.total, total_pages)
        for page in range(2, total_pages + 1):
            log.info("Fetching page %d/%d", page, total_pages)
            yield from self.artist_setlists_page(mbid, page).setlist

    # ---- internals --------------------------------------------------------

    def _throttle(self) -> None:
        if self._last_request_at is not None:
            wait = self._min_interval_s - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()

    def _get(self, path: str, params: dict | None = None) -> dict | None:
        for attempt in range(self._max_retries + 1):
            self._throttle()
            if self._quota is not None:
                self._quota.consume()  # raises QuotaExceeded before we go over
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as exc:  # network blip, timeout, ...
                if attempt == self._max_retries:
                    raise SetlistFmError(f"Network error calling {path}: {exc}") from exc
                self._backoff(attempt, None, reason=str(exc))
                continue

            if resp.status_code == 404:
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == self._max_retries:
                    break
                self._backoff(attempt, resp.headers.get("Retry-After"), reason=resp.status_code)
                continue
            if resp.status_code in (401, 403):
                raise SetlistFmError("setlist.fm rejected the API key (check SETLISTFM_API_KEY).")
            resp.raise_for_status()
            return resp.json()

        raise SetlistFmError(f"Gave up on {path} after {self._max_retries} retries.")

    def _backoff(self, attempt: int, retry_after: str | None, reason: object) -> None:
        # Respect the server's Retry-After header if given; otherwise 1s, 2s, 4s, ...
        delay = float(retry_after) if retry_after and retry_after.isdigit() else 2.0**attempt
        log.warning("Request failed (%s); retrying in %.1fs", reason, delay)
        self._sleep(delay)
