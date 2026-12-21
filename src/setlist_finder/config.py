"""App settings, read from environment variables or a local .env file."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    setlistfm_api_key: str = ""
    youtube_api_key: str = ""
    database_url: str = "postgresql+pg8000://setlist:setlist@localhost:5432/setlist_finder"

    # setlist.fm limits: 2 requests/second and 1440 requests/day.
    # 0.6s apart = ~1.7/s. The daily cap keeps a margin in case setlist.fm's
    # "day" doesn't reset at midnight UTC like ours does.
    setlistfm_min_interval_s: float = 0.6
    setlistfm_daily_limit: int = 1400

    # YouTube Data API: 10,000 quota units/day; one search costs 100 units.
    # Quota resets at midnight Pacific time. We stop at 9,500 to leave a margin.
    youtube_daily_units: int = 9500
    youtube_quota_tz: str = "America/Los_Angeles"


@lru_cache
def get_settings() -> Settings:
    return Settings()
