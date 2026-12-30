"""Client for the two YouTube Data API v3 calls we need.

Quota costs (out of 10,000 units/day):
  search.list  100 units -> up to 50 video ids matching a text query
  videos.list    1 unit  -> details (duration, full description, category,
                            embeddable) for up to 50 ids

So we search once per concert and then fetch details for all results in one
cheap call. Docs: https://developers.google.com/youtube/v3/docs
"""

import re
from datetime import UTC, date, datetime, time

import httpx
from pydantic import BaseModel

from setlist_finder.http_client import ApiClient, ApiError
from setlist_finder.quota import QuotaExceeded

BASE_URL = "https://www.googleapis.com/youtube/v3"
SEARCH_COST = 100
VIDEOS_COST = 1


class YouTubeError(ApiError):
    pass


class YouTubeVideo(BaseModel):
    id: str
    title: str
    description: str
    channel: str
    published_at: datetime
    duration_s: int | None  # None for live streams / premieres with no duration yet
    category_id: str | None = None  # YouTube category, e.g. "10" Music, "25" News & Politics
    embeddable: bool = True  # False if the uploader blocks playing it on other sites

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"


_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def parse_duration(iso: str) -> int | None:
    """ISO 8601 duration to seconds: "PT1H2M3S" -> 3723. "P0D" (live) -> None."""
    m = _DURATION.match(iso or "")
    if not m:
        return None
    d, h, mins, s = (int(x or 0) for x in m.groups())
    total = d * 86400 + h * 3600 + mins * 60 + s
    return total or None


class YouTubeClient(ApiClient):
    error_class = YouTubeError

    def __init__(self, api_key: str, **kwargs) -> None:
        if not api_key:
            raise YouTubeError("YOUTUBE_API_KEY is not set; add it to your .env file.")
        # Sent as a header rather than ?key=..., so it never appears in logged URLs.
        super().__init__(base_url=BASE_URL, headers={"X-Goog-Api-Key": api_key}, **kwargs)

    def _client_error(self, resp: httpx.Response) -> Exception:
        try:
            error = resp.json()["error"]
            reasons = {e.get("reason") for e in error.get("errors", [])}
            message = error.get("message", "")
        except (ValueError, KeyError, TypeError):
            reasons, message = set(), resp.text[:300]
        if reasons & {"quotaExceeded", "dailyLimitExceeded"}:
            return QuotaExceeded("YouTube says today's quota is used up.")
        return YouTubeError(f"YouTube API error {resp.status_code}: {message}")

    def search(self, query: str, *, published_after: date, max_results: int = 15) -> list[str]:
        """Video ids for `query`, only videos uploaded on/after `published_after`."""
        data = self._get_json(
            "/search",
            params={
                "part": "id",
                "type": "video",
                "q": query,
                "maxResults": max_results,
                "publishedAfter": datetime.combine(published_after, time(), UTC)
                .isoformat()
                .replace("+00:00", "Z"),
            },
            units=SEARCH_COST,
        )
        return [item["id"]["videoId"] for item in (data or {}).get("items", [])]

    def videos(self, ids: list[str]) -> list[YouTubeVideo]:
        """Full details for up to 50 videos, in one 1-unit call.

        Deleted or private videos are simply missing from the result.
        """
        if not ids:
            return []
        data = self._get_json(
            "/videos",
            params={"part": "snippet,contentDetails,status", "id": ",".join(ids[:50])},
            units=VIDEOS_COST,
        )
        return [
            YouTubeVideo(
                id=item["id"],
                title=item["snippet"]["title"],
                description=item["snippet"].get("description", ""),
                channel=item["snippet"].get("channelTitle", ""),
                published_at=item["snippet"]["publishedAt"],
                duration_s=parse_duration(item.get("contentDetails", {}).get("duration", "")),
                category_id=item["snippet"].get("categoryId"),
                embeddable=item.get("status", {}).get("embeddable", True),
            )
            for item in (data or {}).get("items", [])
        ]
