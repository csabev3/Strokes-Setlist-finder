"""Shared base for our external API clients (setlist.fm, YouTube).

Every request goes through `_get_json`, which is "polite" in three ways:
  1. Throttling: never sends requests closer than `min_interval_s` apart,
     to respect per-second rate limits.
  2. Daily cap: if a `DailyQuota` is given, each request (retries too) is
     counted in the database *before* it is sent, and refused once the day's
     limit is reached.
  3. Retrying: on "too many requests" (429), a server error (5xx) or a network
     blip, it waits and tries again with exponential backoff.

Subclasses only describe their API: base URL, auth headers, and how to turn
a 4xx response into a clear error (`_client_error`).
"""

import logging
import time
from collections.abc import Callable

import httpx

from setlist_finder.quota import DailyQuota

log = logging.getLogger(__name__)


class ApiError(RuntimeError):
    pass


class ApiClient:
    error_class: type[ApiError] = ApiError

    def __init__(
        self,
        *,
        base_url: str,
        headers: dict[str, str],
        min_interval_s: float = 0.0,
        max_retries: int = 5,
        quota: DailyQuota | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Accept": "application/json", "User-Agent": "setlist-finder/0.1", **headers},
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

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- for subclasses ---------------------------------------------------

    def _client_error(self, resp: httpx.Response) -> Exception:
        """The exception to raise for a 4xx response (other than 404 and 429)."""
        return self.error_class(f"HTTP {resp.status_code} from {resp.url.path}: {resp.text[:300]}")

    def _get_json(self, path: str, params: dict | None = None, *, units: int = 1) -> dict | None:
        """GET `path` and return parsed JSON, or None for 404.

        `units` is how much of the daily quota this call costs (YouTube charges
        100 for a search but 1 for most other calls).
        """
        for attempt in range(self._max_retries + 1):
            self._throttle()
            if self._quota is not None:
                self._quota.consume(units)  # raises QuotaExceeded before we go over
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as exc:  # network blip, timeout, ...
                if attempt == self._max_retries:
                    raise self.error_class(f"Network error calling {path}: {exc}") from exc
                self._backoff(attempt, None, reason=str(exc))
                continue

            if resp.status_code == 404:
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == self._max_retries:
                    break
                self._backoff(attempt, resp.headers.get("Retry-After"), reason=resp.status_code)
                continue
            if resp.status_code >= 400:
                raise self._client_error(resp)
            return resp.json()

        raise self.error_class(f"Gave up on {path} after {self._max_retries} retries.")

    # ---- internals --------------------------------------------------------

    def _throttle(self) -> None:
        if self._last_request_at is not None:
            wait = self._min_interval_s - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()

    def _backoff(self, attempt: int, retry_after: str | None, reason: object) -> None:
        # Respect the server's Retry-After header if given; otherwise 1s, 2s, 4s, ...
        delay = float(retry_after) if retry_after and retry_after.isdigit() else 2.0**attempt
        log.warning("Request failed (%s); retrying in %.1fs", reason, delay)
        self._sleep(delay)
