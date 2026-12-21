"""Client for the setlist.fm REST API.

Throttling, the daily cap and retries come from `ApiClient`; this class only
knows setlist.fm's URLs, auth header and paging.
Docs: https://api.setlist.fm/docs/1.0/index.html
"""

import logging
import math
from collections.abc import Iterator

import httpx

from setlist_finder.http_client import ApiClient, ApiError
from setlist_finder.setlistfm.schemas import SetlistIn, SetlistPage

log = logging.getLogger(__name__)

BASE_URL = "https://api.setlist.fm/rest/1.0"


class SetlistFmError(ApiError):
    pass


class SetlistFmClient(ApiClient):
    error_class = SetlistFmError

    def __init__(self, api_key: str, *, min_interval_s: float = 0.6, **kwargs) -> None:
        if not api_key:
            raise SetlistFmError("SETLISTFM_API_KEY is not set; add it to your .env file.")
        super().__init__(
            base_url=BASE_URL,
            headers={"x-api-key": api_key},
            min_interval_s=min_interval_s,
            **kwargs,
        )

    def _client_error(self, resp: httpx.Response) -> Exception:
        if resp.status_code in (401, 403):
            return SetlistFmError("setlist.fm rejected the API key (check SETLISTFM_API_KEY).")
        return super()._client_error(resp)

    def artist_setlists_page(self, mbid: str, page: int = 1) -> SetlistPage:
        """One page (20 setlists) of an artist's setlists, newest first."""
        data = self._get_json(f"/artist/{mbid}/setlists", params={"p": page})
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
