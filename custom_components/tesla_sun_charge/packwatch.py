"""Optional Packwatch solar/home-battery/grid telemetry push client.

Never logs or exposes bearer tokens.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

PACKWATCH_PING_TIMEOUT = 10.0  # seconds (config flow validation & manual test)
PACKWATCH_PUSH_TIMEOUT = 6.0  # seconds (30 s coordinator loop)
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 600
MAX_STATUS_LENGTH = 255


def normalize_base_url(raw: str | None) -> str | None:
    """Trim whitespace and trailing slash; return None if not a valid http(s) URL."""
    if not raw:
        return None
    url = raw.strip().rstrip("/")
    if not url or any(ch.isspace() for ch in url):
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def _clean_non_negative(value: float | None) -> float | None:
    """Return a finite value >= 0.0 (clamping negative sensor noise), or None to omit."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except TypeError, ValueError:
        return None
    if not math.isfinite(num):
        return None
    if num <= 0.0:
        return 0.0
    return round(num, 4)


def build_energy_source_payload(
    ts_ms: int,
    *,
    solar_kw: float | None = None,
    home_battery_kw: float | None = None,
    grid_kw: float | None = None,
    solar_kwh_total: float | None = None,
    home_battery_kwh_total: float | None = None,
    grid_kwh_total: float | None = None,
) -> dict[str, int | float]:
    """Build the Packwatch /energy-source JSON payload, omitting unavailable or non-finite values."""
    payload: dict[str, int | float] = {"ts_ms": int(ts_ms)}
    metrics = (
        ("solar_kw", solar_kw),
        ("home_battery_kw", home_battery_kw),
        ("grid_kw", grid_kw),
        ("solar_kwh_total", solar_kwh_total),
        ("home_battery_kwh_total", home_battery_kwh_total),
        ("grid_kwh_total", grid_kwh_total),
    )
    for key, raw in metrics:
        cleaned = _clean_non_negative(raw)
        if cleaned is not None:
            payload[key] = cleaned
    return payload


@dataclass(frozen=True)
class PackwatchResult:
    """Outcome of a single Packwatch HTTP call."""

    ok: bool
    http_status: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    server_time_ms: int | None = None
    last_sample_ms: int | None = None


@dataclass
class PackwatchState:
    """Per-car Packwatch diagnostic state and failure backoff."""

    configured: bool = False
    url: str | None = None
    connected: bool = False
    last_push: datetime | None = None
    last_test: datetime | None = None
    last_http_status: int | None = None
    last_error: str | None = None
    last_sample_ms: int | None = None
    consecutive_failures: int = 0
    next_retry_after: datetime | None = None

    def status_text(self) -> str:
        """Short state for the diagnostic Packwatch status sensor."""
        if not self.configured:
            return "Not configured"
        if self.last_error:
            return f"Error: {self.last_error}"[:MAX_STATUS_LENGTH]
        if self.connected:
            return "Connected"
        return "Configured"

    def should_skip_for_backoff(self, now: datetime) -> bool:
        """Return True while waiting out exponential backoff after repeated failures."""
        return self.next_retry_after is not None and now < self.next_retry_after

    def record_success(
        self,
        now: datetime,
        result: PackwatchResult,
        *,
        is_push: bool,
    ) -> None:
        self.connected = True
        self.last_http_status = result.http_status
        self.last_error = None
        self.consecutive_failures = 0
        self.next_retry_after = None
        if is_push:
            self.last_push = now
        else:
            self.last_test = now
            if result.last_sample_ms is not None:
                self.last_sample_ms = result.last_sample_ms

    def record_failure(
        self,
        now: datetime,
        result: PackwatchResult,
        *,
        is_push: bool,
    ) -> bool:
        """Record a failed call; return True when a warning should be logged (rate-limited)."""
        self.connected = False
        self.last_http_status = result.http_status
        self.last_error = result.error_message or "Request failed"
        if not is_push:
            self.last_test = now
            return True
        self.consecutive_failures += 1
        delay = min(BACKOFF_BASE_SECONDS * (2 ** (self.consecutive_failures - 1)), BACKOFF_MAX_SECONDS)
        self.next_retry_after = now + timedelta(seconds=delay)
        return self.consecutive_failures == 1 or self.consecutive_failures % 5 == 0


def _endpoint(base_url: str, vin: str, suffix: str) -> str:
    return f"{base_url}/api/vehicles/{quote(vin, safe='')}/{suffix}"


async def async_ping(
    session: aiohttp.ClientSession,
    base_url: str,
    vin: str,
    token: str,
    *,
    request_timeout: float = PACKWATCH_PING_TIMEOUT,
) -> PackwatchResult:
    """Validate Packwatch URL, token and VIN without writing to the database."""
    normalized = normalize_base_url(base_url)
    if normalized is None:
        return PackwatchResult(ok=False, error_code="invalid_url", error_message="Invalid Packwatch URL")
    if not vin:
        return PackwatchResult(ok=False, error_code="missing_vin", error_message="Vehicle VIN is missing")

    url = _endpoint(normalized, vin, "energy-source/ping")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        async with (
            asyncio.timeout(request_timeout),
            session.get(url, headers=headers) as resp,
        ):
            status = resp.status
            if status == 200:
                body: dict[str, Any] = {}
                try:
                    parsed = await resp.json(content_type=None)
                    if isinstance(parsed, dict):
                        body = parsed
                except ValueError, aiohttp.ContentTypeError:
                    body = {}
                if body.get("ok") is False:
                    return PackwatchResult(
                        ok=False,
                        http_status=status,
                        error_code="http_error",
                        error_message="Packwatch rejected ping",
                    )
                return PackwatchResult(
                    ok=True,
                    http_status=status,
                    server_time_ms=body.get("server_time_ms"),
                    last_sample_ms=body.get("last_sample_ms"),
                )
            if status in (401, 403):
                return PackwatchResult(
                    ok=False,
                    http_status=status,
                    error_code="invalid_auth",
                    error_message=f"Unauthorized (HTTP {status}): invalid token or VIN",
                )
            return PackwatchResult(
                ok=False,
                http_status=status,
                error_code="http_error",
                error_message=f"HTTP {status}",
            )
    except TimeoutError:
        return PackwatchResult(ok=False, error_code="cannot_connect", error_message="Connection timed out")
    except (aiohttp.ClientError, OSError) as err:
        return PackwatchResult(
            ok=False,
            error_code="cannot_connect",
            error_message=f"Connection error ({type(err).__name__})",
        )


async def async_push_energy_source(
    session: aiohttp.ClientSession,
    base_url: str,
    vin: str,
    token: str,
    payload: dict[str, int | float],
    *,
    dry_run: bool = False,
    request_timeout: float = PACKWATCH_PUSH_TIMEOUT,
) -> PackwatchResult:
    """Push a live charging energy-source sample to Packwatch."""
    normalized = normalize_base_url(base_url)
    if normalized is None:
        return PackwatchResult(ok=False, error_code="invalid_url", error_message="Invalid Packwatch URL")
    if not vin:
        return PackwatchResult(ok=False, error_code="missing_vin", error_message="Vehicle VIN is missing")

    url = _endpoint(normalized, vin, "energy-source")
    params = {"dry_run": "true"} if dry_run else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        async with (
            asyncio.timeout(request_timeout),
            session.post(url, headers=headers, json=payload, params=params) as resp,
        ):
            status = resp.status
            if status in (200, 202):
                return PackwatchResult(ok=True, http_status=status)
            if status in (401, 403):
                return PackwatchResult(
                    ok=False,
                    http_status=status,
                    error_code="invalid_auth",
                    error_message=f"Unauthorized (HTTP {status}): invalid token or VIN",
                )
            return PackwatchResult(
                ok=False,
                http_status=status,
                error_code="http_error",
                error_message=f"HTTP {status}",
            )
    except TimeoutError:
        return PackwatchResult(ok=False, error_code="cannot_connect", error_message="Connection timed out")
    except (aiohttp.ClientError, OSError) as err:
        return PackwatchResult(
            ok=False,
            error_code="cannot_connect",
            error_message=f"Connection error ({type(err).__name__})",
        )
