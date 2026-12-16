"""Polite, rate-limited, cache-aware HTTP client with configurable scrape budgets."""

from __future__ import annotations

import gzip
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Optional

from . import __version__
from .cache import MediaCache


class RateLimitBudgetExceeded(Exception):
    """Raised when per-run or daily outbound request limit is reached."""


class RemoteRateLimitedError(Exception):
    """Raised when the remote site repeatedly returns HTTP 429/503."""


@dataclass
class RateLimitConfig:
    delay_seconds: float = 2.0
    jitter_seconds: float = 0.5
    max_requests_per_run: int = 25
    daily_limit: int = 150  # 0 disables daily cap
    cooldown_on_429: float = 30.0
    max_retries: int = 2
    timeout_seconds: float = 20.0


class PoliteHttpClient:
    """HTTP client enforcing per-domain delays, per-run caps, daily caps, and caching."""

    DEFAULT_HEADERS = {
        "User-Agent": f"media-rename/{__version__} (Plex/Jellyfin Media Organizer)",
        "Accept": "application/json,text/plain,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip",
    }

    def __init__(
        self,
        cache: MediaCache,
        config: Optional[RateLimitConfig] = None,
        offline: bool = False,
    ):
        self.cache = cache
        self.config = config or RateLimitConfig()
        self.offline = offline
        self.requests_made_this_run = 0
        self.cache_hits = 0
        self._last_request_by_domain: Dict[str, float] = {}

    @property
    def remaining_run_budget(self) -> int:
        if self.config.max_requests_per_run <= 0:
            return 999_999
        return max(0, self.config.max_requests_per_run - self.requests_made_this_run)

    @property
    def remaining_daily_budget(self) -> int:
        if self.config.daily_limit <= 0:
            return 999_999
        used = self.cache.get_today_request_count()
        return max(0, self.config.daily_limit - used)

    def can_make_request(self) -> bool:
        if self.offline:
            return False
        if self.config.max_requests_per_run > 0 and self.requests_made_this_run >= self.config.max_requests_per_run:
            return False
        if self.config.daily_limit > 0 and self.cache.get_today_request_count() >= self.config.daily_limit:
            return False
        return True

    def _enforce_budget(self, url: str) -> None:
        if self.offline:
            raise RateLimitBudgetExceeded(f"Offline mode enabled; URL not in cache: {url}")
        if self.config.max_requests_per_run > 0 and self.requests_made_this_run >= self.config.max_requests_per_run:
            raise RateLimitBudgetExceeded(
                f"Per-run request limit reached ({self.config.max_requests_per_run} requests). "
                "Cached data has been saved — re-run later or increase --max-requests."
            )
        if self.config.daily_limit > 0:
            used = self.cache.get_today_request_count()
            if used >= self.config.daily_limit:
                raise RateLimitBudgetExceeded(
                    f"Daily request limit reached ({used}/{self.config.daily_limit} requests today). "
                    "Re-run tomorrow or raise --daily-limit."
                )

    def _sleep_if_needed(self, domain: str) -> None:
        last = self._last_request_by_domain.get(domain)
        if last is None:
            return
        jitter = random.uniform(-self.config.jitter_seconds, self.config.jitter_seconds)
        target_gap = max(0.0, self.config.delay_seconds + jitter)
        elapsed = time.monotonic() - last
        if elapsed < target_gap:
            time.sleep(target_gap - elapsed)

    def get_text(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        use_cache: bool = True,
        cache_ttl_seconds: Optional[float] = None,
    ) -> str:
        """Fetch URL text with cache lookup, rate-limit delay, and budget enforcement."""
        if use_cache:
            cached = self.cache.get_http(url, max_age_seconds=cache_ttl_seconds)
            if cached is not None:
                self.cache_hits += 1
                return cached

        self._enforce_budget(url)

        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc.lower()

        req_headers = dict(self.DEFAULT_HEADERS)
        if headers:
            req_headers.update(headers)

        last_err: Optional[Exception] = None
        for attempt in range(self.config.max_retries + 1):
            self._sleep_if_needed(domain)
            self._last_request_by_domain[domain] = time.monotonic()
            self.requests_made_this_run += 1
            self.cache.record_request(domain)

            req = urllib.request.Request(url, headers=req_headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                    charset = resp.headers.get_content_charset() or "utf-8"
                    text = raw.decode(charset, errors="replace")
                    low_head = text[:3000].lower()
                    is_challenge = any(
                        m in low_head
                        for m in ("captcha-protect", "poj-captcha", "cf-browser-verification", "challenges.cloudflare.com")
                    )
                    if use_cache and not is_challenge:
                        self.cache.set_http(url, resp.status, text)
                    return text
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code in (429, 503):
                    retry_after = err.headers.get("Retry-After") if err.headers else None
                    wait = (
                        float(retry_after)
                        if (retry_after and retry_after.isdigit())
                        else self.config.cooldown_on_429 * (attempt + 1)
                    )
                    if attempt < self.config.max_retries and self.can_make_request():
                        time.sleep(min(wait, 120.0))
                        continue
                    raise RemoteRateLimitedError(
                        f"Remote host {domain} returned HTTP {err.code} (rate limited). "
                        "Stopping politely; try again later with a larger --delay."
                    ) from err
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < self.config.max_retries and self.can_make_request():
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise

        assert last_err is not None
        raise last_err
