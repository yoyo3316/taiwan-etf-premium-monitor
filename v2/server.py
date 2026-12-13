#!/usr/bin/env python3
"""Taiwan ETF intraday premium/discount monitor — v2.1 stability hardening.

Single-file, stdlib-only service (no pip install needed). Monitoring and
notification only: this program never places orders and holds no broker
credentials.

Key v2.1 rules (see README.md / CHANGELOG.md):
  * 60-second fixed-beat polling (monotonic clock) 09:00-13:30 Asia/Taipei;
    08:50-09:00 is warm-up only and never raises market alerts.
  * premium_pct = (market_price / estimated_nav - 1) * 100, computed with
    Decimal; thresholds are judged on the unrounded value.
  * A market alert requires status=ok AND a same-day verified trade price.
    The all_etf.txt file price alone never alerts: before the open (and for
    not-yet-traded ETFs all session) it is yesterday's close. There is no
    09:15 fail-open. Unverified / no-trade / stale / anomaly rows are
    recorded and shown as blind spots, never silently treated as normal.
  * Live-price verification priority: file-price breaches, locked alerts,
    near-threshold (|pd| >= 2%), then rotation over the rest. The snapshot
    reports verification coverage and the rotation scan period honestly.
  * Alerts go through a SQLite transactional outbox; a separate sender
    thread delivers to Telegram so sending never blocks monitoring.
  * live_fetch_enabled defaults to false: until the data-source licence is
    confirmed, the service does not fetch production quotes. Development
    and tests use fixtures/mocks. Enabling it asserts permission obtained.
  * Secrets come from environment variables only. Dashboard binds
    127.0.0.1 by default and market APIs require a Bearer token.

Usage:
  python3 v2/server.py --serve            # poll loop + dashboard (default)
  python3 v2/server.py --once             # one cycle (takes the instance lock)
  python3 v2/server.py --once --shadow    # shadow cycle: no formal state change
  python3 v2/server.py --selftest         # offline logic tests, no network
  python3 v2/server.py --backup           # consistent SQLite backup, then exit
  python3 v2/server.py --integrity-check  # PRAGMA integrity_check, then exit
  python3 v2/server.py --version
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import hmac
import io
import json
import logging
import math
import os
import random
import shutil
import signal
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "2.2.0"
SCHEMA_VERSION = 4
TZ = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parents[1]

TWSE_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
TWSE_QUOTE_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
TWSE_HOLIDAY_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidayList"
TWSE_PAGE = "https://mis.twse.com.tw/stock/various-areas/etf-price/indicator-disclosure-etf?lang=zhHant"
HEADERS = {
    "User-Agent": "taiwan-etf-premium-monitor/2.1 (private monitoring; contact: repo owner)",
    "Accept": "application/json,text/plain,*/*",
    "Referer": TWSE_PAGE,
}

# Fallback TWSE holidays. The official holiday API is primary; when it fails
# or returns empty, this verified list is used instead of assuming every
# weekday trades. 2026-12-25 (行憲紀念日) is a market holiday.
FALLBACK_HOLIDAYS = {
    "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-27", "2026-04-03", "2026-04-06",
    "2026-05-01", "2026-06-19", "2026-09-25", "2026-10-09", "2026-10-12",
    "2026-12-25",
    # 2027 (TWSE 116年開休市公告, verified 2026-12-10; 2027-02-02/03 are
    # settlement-only days with no trading):
    "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05",
    "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09", "2027-02-10",
    "2027-03-01", "2027-04-05", "2027-04-06", "2027-04-30", "2027-06-09",
    "2027-09-15", "2027-09-28", "2027-10-11", "2027-10-25", "2027-12-24",
    "2027-12-31",
}

DEFAULT_CONFIG = {
    "timezone": "Asia/Taipei",
    "poll_seconds": 60,
    "premarket_start": "08:50",
    "market_start": "09:00",
    "market_end": "13:30",
    "daily_summary_time": "13:40",
    "premium_threshold_pct": 3.0,
    "discount_threshold_pct": -3.0,
    "urgent_threshold_pct": 5.0,
    "expansion_pp": 1.0,
    "cooldown_minutes": 30,
    "recovery_threshold_abs_pct": 2.8,
    "recovery_confirm_ticks": 2,
    "official_tolerance_pp": 0.05,
    "delayed_seconds": 120,
    "alert_max_data_age_seconds": 180,
    "stale_seconds": 600,
    "future_timestamp_tolerance_seconds": 5,
    "retention_days": 30,
    "consecutive_failure_alert": 2,
    "coverage_warning_pct": 98,
    "coverage_critical_pct": 90,
    "price_verify_near_threshold_pct": 2.0,
    "quote_batch_size": 20,
    "quote_max_batches_per_cycle": 12,
    "cycle_deadline_seconds": 45,
    "heartbeat_seconds": 30,
    # Formal quote fetching stays OFF until the data-source licence is
    # confirmed (see DATA_SOURCE_POLICY.md). Tests use fixtures/mocks.
    "live_fetch_enabled": False,
    "trading_day_summary_only": True,
    "port": 8765,
    "host": "127.0.0.1",
    "watchlist": None,
    "test_notify_enabled": False,
    "manual_holidays": [],
    "manual_trading_days": [],
    # outbound request budget / resilience
    "request_budget_per_minute": 30,
    "request_timeout_seconds": 15,
    "request_max_attempts": 3,
    "response_max_bytes": 8 * 1024 * 1024,
    "circuit_breaker_failures": 5,
    "circuit_breaker_cooldown_seconds": 120,
    # telegram outbox
    "outbox_market_event_ttl_seconds": 900,
    "outbox_max_attempts": 8,
    "telegram_min_send_interval_seconds": 4.5,
    "telegram_merge_threshold": 5,
    # v2.2: formal fetching and formal notification are independent
    # switches. None = inherit live_fetch_enabled (programmatic default
    # only); shipped config.json sets it explicitly to false (safe).
    "notify_enabled": None,
    "shadow_mode": False,
    "delayed_alert_enabled": False,
    "trade_inav_max_diff_seconds": 60,
    "max_abs_premium_pct": 500,
    "max_price_nav_value": 10000000,
    "rotation_reserve_codes": 20,
    "max_verify_wait_seconds": 600,
    "universe_inactive_after_days": 5,
    "telegram_max_per_minute": 15,
    "telegram_message_max_chars": 3900,
    "outbox_sending_reclaim_seconds": 120,
    "retention_raw_trading_days": 90,
    "backup_keep": 14,
    "disk_free_min_bytes": 104857600,
    "sqlite_busy_timeout_ms": 5000,
}
# v2 config key compatibility (old name -> v2.1 name)
_CONFIG_ALIASES = {
    "premium_threshold": "premium_threshold_pct",
    "discount_threshold": "discount_threshold_pct",
    "urgent_threshold": "urgent_threshold_pct",
    "cross_check_tolerance_pp": "official_tolerance_pp",
    "cooldown_seconds": None,  # handled specially (seconds -> minutes)
    "live_price_batch": "quote_batch_size",
}
log = logging.getLogger("etf-v2.1")


def data_dir() -> Path:
    d = Path(os.environ.get("ETF_DATA_DIR") or (ROOT / "data-v2"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return Path(os.environ.get("ETF_CONFIG") or (ROOT / "v2" / "config.json"))


_SECRET_RE = None


def redact(text) -> str:
    """Mask bot tokens / Authorization values in any log or error text."""
    global _SECRET_RE
    if _SECRET_RE is None:
        import re as _re
        _SECRET_RE = _re.compile(
            r"(Authorization\s*[:=]\s*(?:Bearer\s+)?\S+|Bearer\s+\S+|"
            r"bot\d+:[A-Za-z0-9_-]+|"
            r"(?:TELEGRAM_BOT_TOKEN|DASHBOARD_TOKEN)\s*[:=]\s*\S+)", _re.IGNORECASE)
    out = _SECRET_RE.sub("[REDACTED]", str(text))
    for env in ("TELEGRAM_BOT_TOKEN", "DASHBOARD_TOKEN"):
        v = os.environ.get(env)
        if v and len(v) >= 6:
            out = out.replace(v, "[REDACTED]")
    return out


def effective_notify(cfg: dict) -> bool:
    v = cfg.get("notify_enabled")
    return bool(cfg.get("live_fetch_enabled")) if v is None else bool(v)


def mode_of(cfg: dict, fixture: bool = False, shadow: bool = False) -> str:
    if shadow or cfg.get("shadow_mode"):
        return "shadow"
    if fixture:
        return "fixture"
    if not cfg.get("live_fetch_enabled"):
        return "disabled"
    return "active"


def validate_config(cfg: dict) -> dict:
    """Clamp/validate every numeric switch; log each correction."""
    def clamp(key, lo, hi):
        try:
            v = float(cfg[key])
        except (TypeError, ValueError):
            log.warning("config %s invalid (%r); using %s", key, cfg.get(key), lo)
            cfg[key] = lo
            return
        nv = min(hi, max(lo, v))
        if nv != v:
            log.warning("config %s=%s clamped to %s", key, v, nv)
        cfg[key] = int(nv) if isinstance(DEFAULT_CONFIG.get(key), int) else nv
    if cfg.get("timezone") != "Asia/Taipei":
        log.warning("config timezone %r unsupported; forcing Asia/Taipei",
                    cfg.get("timezone"))
        cfg["timezone"] = "Asia/Taipei"
    for key, lo, hi in [
            ("poll_seconds", 10, 3600), ("cycle_deadline_seconds", 1, 3600),
            ("premium_threshold_pct", 0.01, 100),
            ("discount_threshold_pct", -100, -0.01),
            ("urgent_threshold_pct", 0.01, 200), ("expansion_pp", 0.01, 100),
            ("cooldown_minutes", 0, 1440),
            ("recovery_threshold_abs_pct", 0, 100),
            ("recovery_confirm_ticks", 1, 10),
            ("official_tolerance_pp", 0.001, 5),
            ("delayed_seconds", 1, 3600),
            ("alert_max_data_age_seconds", 1, 7200),
            ("stale_seconds", 1, 86400),
            ("future_timestamp_tolerance_seconds", 0, 600),
            ("trade_inav_max_diff_seconds", 0, 3600),
            ("max_abs_premium_pct", 10, 100000),
            ("coverage_warning_pct", 0, 100),
            ("coverage_critical_pct", 0, 100),
            ("quote_batch_size", 1, 200),
            ("quote_max_batches_per_cycle", 1, 200),
            ("request_budget_per_minute", 1, 10000),
            ("request_timeout_seconds", 0.1, 120),
            ("request_max_attempts", 1, 10),
            ("response_max_bytes", 1024, 268435456),
            ("outbox_market_event_ttl_seconds", 30, 86400),
            ("outbox_max_attempts", 1, 100),
            # group rate: at most 15/min -> interval at least 4s
            ("telegram_min_send_interval_seconds", 4.0, 3600),
            ("telegram_max_per_minute", 1, 15),
            ("telegram_merge_threshold", 1, 1000),
            ("telegram_message_max_chars", 100, 4096),
            ("outbox_sending_reclaim_seconds", 10, 86400),
            ("retention_raw_trading_days", 1, 3650),
            ("retention_days", 1, 3650), ("backup_keep", 1, 365),
            ("disk_free_min_bytes", 0, 10 ** 15),
            ("sqlite_busy_timeout_ms", 0, 60000),
            ("rotation_reserve_codes", 0, 10000),
            ("max_verify_wait_seconds", 0, 86400),
            ("universe_inactive_after_days", 1, 365),
            ("port", 1, 65535)]:
        if key in cfg:
            clamp(key, lo, hi)
    if cfg["cycle_deadline_seconds"] >= cfg["poll_seconds"]:
        cfg["cycle_deadline_seconds"] = max(1, cfg["poll_seconds"] - 15)
        log.warning("cycle_deadline_seconds clamped below poll_seconds")
    if cfg["sqlite_busy_timeout_ms"] > cfg["cycle_deadline_seconds"] * 1000:
        cfg["sqlite_busy_timeout_ms"] = int(cfg["cycle_deadline_seconds"] * 1000)
        log.warning("sqlite_busy_timeout_ms clamped to cycle budget")
    if not (cfg["delayed_seconds"] < cfg["alert_max_data_age_seconds"]
            < cfg["stale_seconds"]):
        log.warning("freshness tiers out of order; resetting 120/180/600")
        cfg.update(delayed_seconds=120, alert_max_data_age_seconds=180,
                   stale_seconds=600)
    if cfg["coverage_critical_pct"] >= cfg["coverage_warning_pct"]:
        cfg["coverage_critical_pct"] = max(0, cfg["coverage_warning_pct"] - 8)
        log.warning("coverage_critical_pct clamped below warning")
    if cfg["urgent_threshold_pct"] < cfg["premium_threshold_pct"]:
        cfg["urgent_threshold_pct"] = cfg["premium_threshold_pct"]
        log.warning("urgent_threshold_pct clamped >= premium threshold")
    for key in ("live_fetch_enabled", "shadow_mode", "delayed_alert_enabled",
                "test_notify_enabled", "trading_day_summary_only"):
        if not isinstance(cfg.get(key), bool):
            log.warning("config %s non-bool %r; forcing False", key, cfg.get(key))
            cfg[key] = False
    if cfg.get("notify_enabled") is not None and not isinstance(
            cfg["notify_enabled"], bool):
        log.warning("config notify_enabled non-bool; forcing False")
        cfg["notify_enabled"] = False
    return cfg


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    p = path or config_path()
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            for k, v in raw.items():
                if k in _CONFIG_ALIASES:
                    new = _CONFIG_ALIASES[k]
                    if new:
                        cfg[new] = v
                    elif k == "cooldown_seconds":
                        cfg["cooldown_minutes"] = max(1, int(round(float(v) / 60)))
                elif k in cfg:
                    cfg[k] = v
                else:
                    log.warning("unknown config key ignored: %s", k)
        except Exception as exc:  # noqa: BLE001
            log.warning("config unreadable, using defaults: %s", exc)
    # Environment overrides (deployment-time, never secrets in config.json)
    live_env = (os.environ.get("LIVE_FETCH_ENABLED") or "").strip().lower()
    if live_env in ("1", "true", "yes"):
        cfg["live_fetch_enabled"] = True
    elif live_env in ("0", "false", "no"):
        cfg["live_fetch_enabled"] = False  # explicit kill switch wins
    if os.environ.get("ETF_PORT"):
        try:
            cfg["port"] = int(os.environ["ETF_PORT"])
        except ValueError:
            pass
    notify_env = (os.environ.get("NOTIFY_ENABLED") or "").strip().lower()
    if notify_env in ("1", "true", "yes"):
        cfg["notify_enabled"] = True
    elif notify_env in ("0", "false", "no"):
        cfg["notify_enabled"] = False  # explicit kill switch wins
    return validate_config(cfg)


def now_taipei() -> datetime:
    return datetime.now(TZ)


def _parse_hm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


# ---------- market calendar ----------
_holiday_cache: dict[int, set[date]] = {}


def fallback_holidays(year: int) -> set[date]:
    out = set()
    for s in FALLBACK_HOLIDAYS:
        d = datetime.strptime(s, "%Y-%m-%d").date()
        if d.year == year:
            out.add(d)
    return out


def fetch_holidays(year: int, http=None) -> set[date]:
    """Official holiday list with verified fallback.

    An empty/error API response never turns every weekday into a trading
    day: the fallback list stays authoritative for its years.
    """
    if year in _holiday_cache:
        return _holiday_cache[year]
    out = fallback_holidays(year)
    if http is not None and not getattr(http, "cfg", {}).get(
            "live_fetch_enabled") and getattr(http, "_opener", None) is None:
        http = None  # unlicensed: never issue real HTTP, use fallback list
    if http is not None:
        try:
            payload = http.get_json(
                f"{TWSE_HOLIDAY_URL}?response=json&queryYear={year}")
            rows = payload.get("data") or []
            api_days = set()
            for row in rows:
                if isinstance(row, (list, tuple)) and row:
                    try:
                        api_days.add(datetime.strptime(
                            str(row[0]).strip(), "%Y%m%d").date())
                    except ValueError:
                        pass
            if api_days:
                out |= api_days
            else:
                log.warning("TWSE holiday API empty for %s; using fallback", year)
        except Exception as exc:  # noqa: BLE001
            log.warning("TWSE holiday API failed for %s: %s (using fallback)",
                        year, exc)
    _holiday_cache[year] = out
    return out


def is_trading_day(d: date | None = None, cfg: dict | None = None,
                   http=None) -> bool:
    d = d or now_taipei().date()
    cfg = cfg or DEFAULT_CONFIG
    if d.isoformat() in set(cfg.get("manual_trading_days") or []):
        return True
    if d.isoformat() in set(cfg.get("manual_holidays") or []):
        return False
    return d.weekday() < 5 and d not in fetch_holidays(d.year, http=http)


def session_state(when: datetime | None = None, cfg: dict | None = None,
                  http=None) -> str:
    """closed_day | standby | pre_market | open | after_market"""
    cfg = cfg or DEFAULT_CONFIG
    when = when or now_taipei()
    if not is_trading_day(when.date(), cfg, http=http):
        return "closed_day"
    t = when.time()
    if t < _parse_hm(cfg["premarket_start"]):
        return "standby"
    if t < _parse_hm(cfg["market_start"]):
        return "pre_market"
    if t <= _parse_hm(cfg["market_end"]):
        return "open"
    return "after_market"


# ---------- numeric helpers (Decimal, NaN/Inf safe) ----------
def dec(v) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() else None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return None
        try:
            return Decimal(str(v))
        except InvalidOperation:
            return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "N/A", "null", "NaN", "nan", "Infinity", "inf",
             "-Infinity", "-inf") or "_" in s or len(s) > 32:
        return None
    try:
        d = Decimal(s)  # direct from source string, never via float
    except InvalidOperation:
        return None
    if not d.is_finite() or abs(d) > Decimal("1e12"):
        return None
    return d


def premium_pct(price, nav) -> Decimal | None:
    """(price/nav - 1) * 100 with Decimal; None for invalid inputs."""
    p, n = dec(price), dec(nav)
    if p is None or n is None or p <= 0 or n <= 0:
        return None
    return (p / n - Decimal(1)) * Decimal(100)


def direction_of(pd: Decimal | None, cfg: dict) -> str | None:
    if pd is None:
        return None
    if pd >= dec(cfg["premium_threshold_pct"]):
        return "premium"
    if pd <= dec(cfg["discount_threshold_pct"]):
        return "discount"
    return None


def is_urgent(pd: Decimal | None, cfg: dict) -> bool:
    return pd is not None and abs(pd) >= dec(cfg["urgent_threshold_pct"])


def parse_twse_dt(ds: str, ts: str) -> datetime | None:
    if not ds or not ts:
        return None
    for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M"):
        try:
            return datetime.strptime(f"{ds} {ts}", fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------- outbound HTTP: budget, breaker, retry, size cap ----------
class SourceError(Exception):
    """Data-source failure (network, HTTP, malformed payload, breaker open)."""


class RateLimiter:
    """Global outbound request budget (requests per rolling minute)."""

    def __init__(self, per_minute: int):
        self.per_minute = max(1, int(per_minute))
        self._times: deque[float] = deque()
        self._lock = threading.Lock()
        self.total = 0
        self.by_day: dict[str, int] = {}

    def acquire(self, deadline: float | None = None) -> None:
        while True:
            with self._lock:
                now_m = time.monotonic()
                while self._times and now_m - self._times[0] >= 60:
                    self._times.popleft()
                if len(self._times) < self.per_minute:
                    self._times.append(now_m)
                    self.total += 1
                    day = now_taipei().strftime("%Y-%m-%d")
                    self.by_day[day] = self.by_day.get(day, 0) + 1
                    return
                wait = 60 - (now_m - self._times[0]) + 0.05
            if deadline is not None and time.monotonic() + wait > deadline:
                raise SourceError("request budget exhausted within cycle deadline")
            time.sleep(min(wait, 5))

    def stats(self) -> dict:
        with self._lock:
            now_m = time.monotonic()
            recent = sum(1 for t in self._times if now_m - t < 60)
            day = now_taipei().strftime("%Y-%m-%d")
            return {"requests_last_minute": recent,
                    "requests_today": self.by_day.get(day, 0),
                    "requests_total": self.total,
                    "budget_per_minute": self.per_minute}


class CircuitBreaker:
    def __init__(self, failures: int, cooldown_seconds: int):
        self.threshold = max(1, int(failures))
        self.cooldown = int(cooldown_seconds)
        self.consecutive_failures = 0
        self.open_until = 0.0
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            if time.monotonic() < self.open_until:
                raise SourceError("circuit breaker open (source failing)")

    def record_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0
            self.open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.threshold:
                self.open_until = time.monotonic() + self.cooldown
                log.warning("circuit breaker opened for %ss after %d failures",
                            self.cooldown, self.consecutive_failures)


class HttpClient:
    """Bounded, polite HTTP GET JSON client. TLS verification stays on."""

    def __init__(self, cfg: dict, opener=None):
        self.cfg = cfg
        self.limiter = RateLimiter(cfg["request_budget_per_minute"])
        self.breaker = CircuitBreaker(cfg["circuit_breaker_failures"],
                                      cfg["circuit_breaker_cooldown_seconds"])
        self._opener = opener  # injectable for tests: fn(url, timeout)->(status, headers, bytes)

    def _raw_get(self, url: str, timeout: float):
        if self._opener is not None:
            return self._opener(url, timeout)
        req = urllib.request.Request(url, headers=HEADERS, method="GET")
        ctx = ssl.create_default_context()  # certificate verification on
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                body = r.read(self.cfg["response_max_bytes"] + 1)
                return r.status, dict(r.headers), body
        except urllib.error.HTTPError as e:
            body = e.read(self.cfg["response_max_bytes"] + 1) if e.fp else b""
            return e.code, dict(e.headers or {}), body

    def get_json(self, url: str, deadline: float | None = None) -> dict:
        if not self.cfg.get("live_fetch_enabled") and self._opener is None:
            raise SourceError(
                "live_fetch_enabled=false: real market HTTP blocked")
        self.breaker.check()
        attempts = max(1, int(self.cfg["request_max_attempts"]))
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                self.limiter.acquire(deadline=deadline)
                timeout = float(self.cfg["request_timeout_seconds"])
                if deadline is not None:
                    timeout = max(0.05, min(timeout, deadline - time.monotonic()))
                status, headers, body = self._raw_get(url, timeout)
                if len(body) > self.cfg["response_max_bytes"]:
                    raise SourceError("response exceeds size limit")
                if status == 429:
                    retry_after = headers.get("Retry-After") or headers.get("retry-after")
                    wait = float(retry_after) if retry_after and str(retry_after).isdigit() else min(30, 2 ** attempt)
                    last = SourceError(f"HTTP 429 rate limited; Retry-After {wait}s")
                    if attempt < attempts:
                        if deadline is not None and time.monotonic() + wait > deadline:
                            break
                        time.sleep(wait)
                        continue
                    break
                if status != 200:
                    raise SourceError(f"HTTP {status}")
                try:
                    data = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise SourceError(f"malformed JSON response: {exc}") from exc
                if not isinstance(data, dict):
                    raise SourceError("unexpected JSON structure (not an object)")
                self.breaker.record_success()
                return data
            except SourceError as exc:
                last = exc
                if attempt < attempts:
                    delay = min(8, 2 ** (attempt - 1)) + random.uniform(0, 0.5)
                    if deadline is not None and time.monotonic() + delay > deadline:
                        break
                    time.sleep(delay)
            except Exception as exc:  # noqa: BLE001 - network errors are retryable
                last = SourceError(redact(exc))
                if attempt < attempts:
                    delay = min(8, 2 ** (attempt - 1)) + random.uniform(0, 0.5)
                    if deadline is not None and time.monotonic() + delay > deadline:
                        break
                    time.sleep(delay)
        self.breaker.record_failure()
        raise SourceError(str(last) if last else "request failed")


# ---------- data source fetch + parse ----------
def _require_live(http) -> None:
    if not getattr(http, "cfg", {}).get("live_fetch_enabled") and \
            getattr(http, "_opener", None) is None:
        raise SourceError("live_fetch_enabled=false: real market HTTP blocked")


def fetch_all_etf(http: HttpClient, deadline: float | None = None) -> dict:
    _require_live(http)
    url = f"{TWSE_URL}?_={int(time.time() * 1000)}"
    data = http.get_json(url, deadline=deadline)
    if "a1" not in data:
        raise SourceError("all_etf.txt structure unexpected (missing a1)")
    return data


def parse_rows(payload: dict) -> tuple[list[dict], dict]:
    """Parse all_etf.txt. Returns (rows, parse_stats).

    Empty payloads, HTML error pages (already rejected as malformed JSON),
    zero rows and mass duplication are source errors, not success.
    """
    rows, seen, duplicates = [], set(), 0
    for block in payload.get("a1") or []:
        for row in (block.get("msgArray") or []):
            code = str(row.get("a") or "").strip()
            if not code:
                continue
            if code in seen:
                duplicates += 1
                continue
            seen.add(code)
            rows.append({
                "exchange": str(row.get("exchange") or block.get("exchange")
                                or "").strip().lower() or None,
                "code": code,
                "name": str(row.get("b") or "").strip(),
                "file_price": dec(row.get("e")),
                "estimated_nav": dec(row.get("f")),
                "official_pd": dec(row.get("g")),
                "prev_nav": dec(row.get("h")),
                "data_date": str(row.get("i") or ""),
                "data_time": str(row.get("j") or ""),
            })
    rows.sort(key=lambda r: r["code"])
    stats = {"rows": len(rows), "duplicates": duplicates}
    if not rows:
        raise SourceError("all_etf.txt contained zero ETF rows")
    return rows, stats


def fetch_quotes(http: HttpClient, codes: list[str], cfg: dict,
                 deadline: float | None = None) -> dict:
    """Same-day trade evidence from getStockInfo.jsp.

    Returns {code: {price, prev_close, trade_date, trade_time}} where price
    is z (latest trade) or o (opening auction) — both are today's trades.
    prev_close (y) is recorded for reference and NEVER used as today's
    price. Codes missing from the response are simply absent: the caller
    marks them unverified (partial failure must not verify the rest).
    """
    _require_live(http)
    out: dict[str, dict] = {}
    remaining = list(dict.fromkeys(codes))
    batch = max(1, int(cfg["quote_batch_size"]))
    for prefix in ("tse", "otc"):
        if not remaining:
            break
        for i in range(0, len(remaining), batch):
            chunk = remaining[i:i + batch]
            ex_ch = "|".join(f"{prefix}_{c}.tw" for c in chunk)
            url = (f"{TWSE_QUOTE_URL}?ex_ch="
                   f"{urllib.parse.quote(ex_ch, safe='|._')}&json=1&delay=0")
            try:
                data = http.get_json(url, deadline=deadline)
            except SourceError as exc:
                log.warning("live quote %s batch failed: %s", prefix, exc)
                continue
            for m in data.get("msgArray") or []:
                code = str(m.get("c") or "").strip()
                if not code:
                    continue
                # Only z (latest trade) is trade evidence. o (open) and
                # y (prev close) are recorded for reference, never used
                # as today's price. t semantics are unverified: it is a
                # quote time, not assumed to be the trade time.
                price = dec(m.get("z"))
                out[code] = {
                    "price": price,
                    "price_kind": "latest" if price is not None else None,
                    "open_price": dec(m.get("o")),
                    "prev_close": dec(m.get("y")),
                    "exchange": prefix,
                    "trade_date": str(m.get("d") or ""),
                    "trade_time": str(m.get("t") or ""),
                    "quote_time": str(m.get("t") or ""),
                    "trade_time_semantics": "unverified",
                }
        remaining = [c for c in remaining if c not in out]
    return out


# ---------- per-ETF evaluation ----------
def evaluate(row: dict, cfg: dict, now: datetime) -> dict:
    """File-data evaluation. Live verification happens afterwards; a row
    only becomes alertable once apply_verification confirms today's trade.
    """
    file_pd = premium_pct(row["file_price"], row["estimated_nav"])
    off = row["official_pd"]
    dt = parse_twse_dt(row["data_date"], row["data_time"])
    issues: list[str] = []
    status = "ok"
    if row["file_price"] is None:
        status, issues = "missing", ["缺檔案市價或市價無效"]
    elif row["estimated_nav"] is None or row["estimated_nav"] <= 0:
        status, issues = "missing", ["缺盤中預估淨值或淨值無效"]
    elif file_pd is None:
        status, issues = "missing", ["市價/淨值不合理"]
    elif dt is None:
        status, issues = "missing", ["缺資料日期時間"]
    elif dt.date() != now.date():
        status, issues = "stale", [f"資料日期 {dt.date()} 不是今日"]
    elif (dt - now).total_seconds() > cfg["future_timestamp_tolerance_seconds"]:
        status, issues = "anomaly", ["資料時間為未來時間戳"]
    elif abs(file_pd) > dec(cfg.get("max_abs_premium_pct", 500)) or \
            row["file_price"] > dec(cfg.get("max_price_nav_value", 10000000)) or \
            row["estimated_nav"] > dec(cfg.get("max_price_nav_value", 10000000)):
        status, issues = "anomaly", [f"折溢價/價格極端值 {file_pd:.4f}%"]
    elif off is None:
        status, issues = "unverified", ["官方折溢價 g 缺失，驗證資訊不足"]
    elif abs(file_pd - off) > dec(cfg["official_tolerance_pp"]):
        # Low-priced ETFs: one tick is a large pp step. Diagnose it, but
        # never widen the 0.05pp tolerance to make the row pass.
        tick_pp = (Decimal("0.01") / row["estimated_nav"] * 100
                   if row["estimated_nav"] else None)
        diag = (f"；低價精度限制：1 tick≈{tick_pp:.4f}pp"
                if tick_pp is not None
                and tick_pp > dec(cfg["official_tolerance_pp"]) else "")
        status, issues = "anomaly", [
            f"檔案交叉驗證誤差 {abs(file_pd - off):.4f}pp{diag}"]
    else:
        age = (now - dt).total_seconds()
        # <120 ok; 120-<180 delayed; >=180 no formal alert; >=600 stale
        if age >= cfg["stale_seconds"]:
            status, issues = "stale", [f"iNAV 資料年齡 {int(age)} 秒"]
        elif age >= cfg["delayed_seconds"]:
            status, issues = "delayed", [f"iNAV 資料年齡 {int(age)} 秒（延遲）"]
            if age >= cfg["alert_max_data_age_seconds"]:
                issues.append("超過告警時效，不發新市場告警")
    return {
        **row,
        "file_pd": file_pd,
        "premium_discount_pct": file_pd,
        "market_price": row["file_price"],
        "live_price": None,
        "price_source": "all_etf",
        "verified": False,
        "data_time_iso": dt.isoformat() if dt else None,
        "inav_time_iso": dt.isoformat() if dt else None,
        "official_diff_pp": (str(abs(file_pd - off))
                             if file_pd is not None and off is not None
                             else None),
        "precision_limited": bool(
            row["estimated_nav"] and row["estimated_nav"] > 0
            and Decimal("0.01") / row["estimated_nav"] * 100
            > dec(cfg["official_tolerance_pp"])),
        "freshness_tier": status,
        "http_received_at": None, "quote_received_at": None,
        "quote_time": None, "trade_time_semantics": None,
        "last_verified_at": None,
        "data_age_seconds": (now - dt).total_seconds() if dt else None,
        "status": status,
        "issues": issues,
        "alert_direction": None,  # set only after live verification
        "source": "TWSE mis.twse.com.tw all_etf.txt",
    }


def apply_verification(rows: list[dict], quotes: dict, cfg: dict,
                       now: datetime) -> list[dict]:
    """Attach same-day trade evidence. Only verified rows may alert.

    Partial quote failure is per-ETF: a code absent from `quotes` becomes
    unverified even if every other code succeeded. Yesterday's close (y)
    is never used as today's price. There is no time-of-day fail-open.
    """
    for r in rows:
        if r["status"] in ("missing", "anomaly", "stale"):
            continue
        q = quotes.get(r["code"])
        if q is None:
            if r["status"] == "ok":
                r["status"] = "unverified"
                r["issues"] = ["即時報價未取得（部分失敗或未排入驗證）"]
            continue
        r["live_price"] = q["price"]
        r["prev_close"] = q["prev_close"]
        r["open_price"] = q.get("open_price")
        if q.get("exchange"):
            r["exchange"] = q["exchange"]
        r["trade_date"] = q["trade_date"]
        r["trade_time"] = q["trade_time"]
        r["quote_time"] = q.get("quote_time", q["trade_time"])
        r["trade_time_semantics"] = q.get("trade_time_semantics",
                                          "unverified")
        if q.get("price_kind") not in (None, "latest"):
            r["status"] = "unverified"
            r["issues"] = ["僅有未驗證開盤價 o，不代替最新成交價 z"]
            continue
        if q["price"] is None:
            r["status"] = "no_trade"
            r["issues"] = ["今日尚未成交（無即時成交價/開盤價）"]
            continue
        if q["trade_date"] and q["trade_date"] != now.strftime("%Y%m%d"):
            r["status"] = "no_trade"
            r["issues"] = [f"報價日期 {q['trade_date']} 不是今日"]
            continue
        # Time synchronisation. Quote time t is NOT assumed to be the
        # trade time (semantics unverified unless the source proves it);
        # only a verified trade time is diffed against the iNAV time.
        qdt = parse_twse_dt(q["trade_date"], q["trade_time"]) \
            if q["trade_date"] and q["trade_time"] else None
        r["quote_time_iso"] = qdt.isoformat() if qdt else None
        if qdt is not None and (qdt - now).total_seconds() > \
                cfg["future_timestamp_tolerance_seconds"]:
            r["status"] = "anomaly"
            r["issues"] = ["報價時間為未來時間戳"]
            continue
        if r["trade_time_semantics"] == "verified_trade" and qdt is not None:
            inav_dt = (datetime.fromisoformat(r["data_time_iso"])
                       if r.get("data_time_iso") else None)
            if inav_dt is not None and abs(
                    (qdt - inav_dt).total_seconds()) > \
                    cfg.get("trade_inav_max_diff_seconds", 60):
                r["status"] = "unverified"
                r["issues"] = ["成交-iNAV 時間差 "
                               f"{int(abs((qdt-inav_dt).total_seconds()))} 秒"
                               "超過上限"]
                continue
            trade_age = (now - qdt).total_seconds()
            if trade_age >= cfg["stale_seconds"]:
                r["status"] = "stale"
                r["issues"] = [f"成交資料年齡 {int(trade_age)} 秒"]
                continue
            if trade_age >= cfg["delayed_seconds"] and r["status"] == "ok":
                r["status"] = "delayed"
                r["issues"] = [f"成交資料年齡 {int(trade_age)} 秒（延遲）"]
        elif qdt is not None and (now - qdt).total_seconds() >= \
                cfg["stale_seconds"]:
            r["issues"] = list(r.get("issues") or []) + [
                "報價時間久未更新（語意未驗證，僅診斷）"]
        # Verified same-day trade. Recompute from z/f (never z vs old g);
        # the file e/f/g consistency was already checked in evaluate().
        live_pd = premium_pct(q["price"], r["estimated_nav"])
        if live_pd is None:
            r["status"] = "missing"
            r["issues"] = ["即時成交價/淨值不合理"]
            continue
        if abs(live_pd) > dec(cfg.get("max_abs_premium_pct", 500)):
            r["status"] = "anomaly"
            r["issues"] = [f"即時折溢價極端值 {live_pd:.4f}%"]
            continue
        r["verified"] = True
        r["last_verified_at"] = now.isoformat()
        r["price_source"] = "live_quote"
        r["market_price"] = q["price"]
        r["premium_discount_pct"] = live_pd
        if r["status"] in ("ok", "delayed"):
            # Direction is computed for delayed rows too, but the state
            # machine only alerts on them when delayed_alert_enabled.
            r["alert_direction"] = direction_of(live_pd, cfg)
    return rows


def verification_plan(rows: list[dict], locked_codes: set[str], cfg: dict,
                      rotation_cursor: int,
                      wait_seconds: dict | None = None
                      ) -> tuple[list[str], int, dict]:
    """Priority order for live-price verification within request budget.

    Tier 1: file-price breaches. Tier 2: locked (already alerted) ETFs.
    Tier 3: near threshold (|file pd| >= 2%). Tier 4: rotation over rest.
    Returns (codes_to_verify, new_cursor, plan_info).
    """
    max_codes = int(cfg["quote_max_batches_per_cycle"]) * int(cfg["quote_batch_size"])
    near = dec(cfg["price_verify_near_threshold_pct"])
    tier1 = [r["code"] for r in rows if r["status"] in ("ok", "delayed")
             and r["file_pd"] is not None
             and direction_of(r["file_pd"], cfg) is not None]
    tier2 = [c for c in locked_codes if c not in tier1]
    tier3 = [r["code"] for r in rows if r["status"] in ("ok", "delayed")
             and r["code"] not in tier1 and r["code"] not in tier2
             and r["file_pd"] is not None and abs(r["file_pd"]) >= near]
    rest = [r["code"] for r in rows if r["status"] in ("ok", "delayed")
            and r["code"] not in tier1 and r["code"] not in tier2
            and r["code"] not in tier3]
    # Anti-starvation: codes waiting past max_verify_wait_seconds are
    # promoted ahead of near-threshold, and a rotation reserve is kept
    # even when higher tiers would otherwise consume the whole budget.
    wait_seconds = wait_seconds or {}
    max_wait = cfg.get("max_verify_wait_seconds", 600)
    starved = [c for c in rest if wait_seconds.get(c, 0) >= max_wait] \
        if max_wait else []
    starved.sort(key=lambda c: -wait_seconds.get(c, 0))
    rest = [c for c in rest if c not in starved]
    reserve = min(int(cfg.get("rotation_reserve_codes", 20)),
                  max_codes // 4) if rest else 0
    priority = tier1 + tier2 + starved + tier3
    chosen = priority[:max(0, max_codes - reserve)]
    if len(chosen) < min(len(priority), max_codes) and not rest:
        chosen = priority[:max_codes]
    remaining_budget = max(0, max_codes - len(chosen))
    rotated: list[str] = []
    if rest and remaining_budget:
        # Oldest-waiting first when wait data exists, else round-robin.
        if any(wait_seconds.get(c) for c in rest):
            ordered = sorted(rest, key=lambda c: -wait_seconds.get(c, 0))
            rotated = ordered[:remaining_budget]
        else:
            start = rotation_cursor % len(rest)
            take = min(remaining_budget, len(rest))
            rotated = [rest[(start + i) % len(rest)] for i in range(take)]
            rotation_cursor = start + take
    chosen = chosen + rotated
    # Full-market scan period for the rotation tier (minutes per sweep).
    per_cycle = max(1, len(rotated)) if rest else max(1, len(rest))
    scan_minutes = (len(rest) + per_cycle - 1) // per_cycle if rest else 1
    info = {"tier1_breach": len(tier1), "tier2_locked": len(tier2),
            "tier3_near": len(tier3), "tier4_rotation_pool": len(rest),
            "tier4_this_cycle": len(rotated),
            "starved_promoted": len(starved),
            "priority_capped": max(0, len(priority) - len(
                [c for c in chosen if c in priority])),
            "rotation_scan_minutes": scan_minutes,
            "verify_budget_codes": max_codes}
    return chosen, rotation_cursor, info


# ---------- storage ----------
def open_db(path: Path, cfg: dict | None = None) -> sqlite3.Connection:
    busy_ms = int((cfg or DEFAULT_CONFIG).get("sqlite_busy_timeout_ms", 5000))
    c = sqlite3.connect(path, timeout=max(0.1, busy_ms / 1000))
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(f"PRAGMA busy_timeout={busy_ms}")
    c.execute("PRAGMA synchronous=NORMAL")
    migrate(c)
    return c


def migrate(c: sqlite3.Connection) -> None:
    # Fast path: current schema -> no writes (avoids lock contention when
    # opening a second connection during a write transaction).
    try:
        ver = c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        cols = {r[1] for r in c.execute("PRAGMA table_info(alert_state)")}
        if ver is not None and ver >= SCHEMA_VERSION and \
                "last_recovery_observation_id" in cols:
            return
    except sqlite3.Error:
        pass
    c.executescript("""
    CREATE TABLE IF NOT EXISTS schema_version(version INT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS ticks(
      id INTEGER PRIMARY KEY, code TEXT, name TEXT,
      file_price REAL, live_price REAL, price REAL, nav REAL,
      official_pd REAL, file_pd REAL, pd REAL, status TEXT,
      price_source TEXT, verified INT, data_time TEXT, trade_time TEXT,
      trading_date TEXT, fetched_at TEXT);
    CREATE INDEX IF NOT EXISTS idx_ticks_fetched ON ticks(fetched_at);
    CREATE INDEX IF NOT EXISTS idx_ticks_date ON ticks(trading_date);
    CREATE INDEX IF NOT EXISTS idx_ticks_code_time ON ticks(code, fetched_at);
    CREATE TABLE IF NOT EXISTS etf_universe(
      code TEXT PRIMARY KEY, name TEXT, first_seen TEXT, last_seen TEXT,
      last_verified_at TEXT, active INT DEFAULT 1);
    CREATE TABLE IF NOT EXISTS alert_state(
      trading_date TEXT, code TEXT, direction TEXT, state TEXT,
      first_breach_at TEXT, last_notified_pd REAL, last_notified_at TEXT,
      urgent_notified INT DEFAULT 0, recovery_count INT DEFAULT 0,
      updated_at TEXT, PRIMARY KEY(trading_date, code));
    CREATE TABLE IF NOT EXISTS outbox(
      event_id TEXT PRIMARY KEY, event_type TEXT, etf_code TEXT,
      trading_date TEXT, severity TEXT, created_at TEXT, expires_at TEXT,
      status TEXT, attempts INT DEFAULT 0, next_retry_at TEXT,
      sent_at TEXT, telegram_message_id TEXT, last_error TEXT,
      payload_text TEXT);
    CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, next_retry_at);
    CREATE TABLE IF NOT EXISTS alerts(
      id INTEGER PRIMARY KEY, code TEXT, name TEXT, direction TEXT,
      rate REAL, price REAL, nav REAL, data_time TEXT, notified_at TEXT,
      kind TEXT, message TEXT);
    CREATE TABLE IF NOT EXISTS errors(
      id INTEGER PRIMARY KEY, at TEXT, kind TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS heartbeats(
      id INTEGER PRIMARY KEY, at TEXT, session TEXT, total INT, valid INT,
      notified INT, source TEXT, latency_ms INT);
    CREATE TABLE IF NOT EXISTS cycle_stats(
      id INTEGER PRIMARY KEY, trading_date TEXT, started_at TEXT,
      finished_at TEXT, session TEXT, ok INT, total INT, valid INT,
      verified INT, coverage_pct REAL, verify_coverage_pct REAL,
      latency_ms INT, skipped_beats INT DEFAULT 0, note TEXT);
    CREATE INDEX IF NOT EXISTS idx_cycle_date ON cycle_stats(trading_date);
    CREATE TABLE IF NOT EXISTS daily_stats(
      date TEXT, code TEXT, max_pd REAL, min_pd REAL, alerts INT,
      PRIMARY KEY(date, code));
    CREATE TABLE IF NOT EXISTS shadow_events(
      id INTEGER PRIMARY KEY, at TEXT, trading_date TEXT, code TEXT,
      event_type TEXT, pd REAL, note TEXT);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    # v2 -> v2.1 column additions for pre-existing ticks tables
    cols = {r[1] for r in c.execute("PRAGMA table_info(ticks)")}
    for col, typ in (("file_price", "REAL"), ("live_price", "REAL"),
                     ("official_pd", "REAL"), ("file_pd", "REAL"),
                     ("price_source", "TEXT"), ("verified", "INT"),
                     ("trade_time", "TEXT"), ("trading_date", "TEXT")):
        if col not in cols:
            c.execute(f"ALTER TABLE ticks ADD COLUMN {col} {typ}")
    extra = {"ticks": (("observation_id", "TEXT"),
                       ("http_received_at", "TEXT"),
                       ("quote_time", "TEXT"),
                       ("trade_time_semantics", "TEXT"),
                       ("exchange", "TEXT")),
             "etf_universe": (("exchange", "TEXT"),),
             "alert_state": (("last_recovery_observation_id", "TEXT"),),
             "outbox": (("delivery_state", "TEXT"),)}
    try:
        c.execute("BEGIN")
        for table, cols_ in extra.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols_:
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        c.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(?)",
                  (SCHEMA_VERSION,))
        c.commit()
    except Exception:
        c.rollback()  # migration failure leaves the old schema usable
        raise


def backup_db(db_path: Path, backup_dir: Path) -> Path:
    """Consistent backup via the SQLite Backup API (safe under WAL)."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_taipei().strftime("%Y%m%d-%H%M%S")
    dest_path = backup_dir / f"monitor-{stamp}.db"
    tmp_path = backup_dir / f".monitor-{stamp}.db.tmp.{os.getpid()}"
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(tmp_path)
            try:
                src.backup(dest)
            finally:
                dest.close()
        finally:
            src.close()
        if integrity_check(tmp_path) != "ok":
            raise sqlite3.DatabaseError("backup integrity_check failed")
        os.replace(tmp_path, dest_path)  # never leave a partial backup
        Path(str(tmp_path) + "-wal").unlink(missing_ok=True)
        Path(str(tmp_path) + "-shm").unlink(missing_ok=True)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        Path(str(tmp_path) + "-wal").unlink(missing_ok=True)
        Path(str(tmp_path) + "-shm").unlink(missing_ok=True)
        raise
    return dest_path


def integrity_check(db_path: Path) -> str:
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return str(c.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        c.close()


# ---------- alert text ----------
def _fmt_dec(v, places=2) -> str:
    if v is None:
        return "N/A"
    q = Decimal(1).scaleb(-places)
    return format(dec(v).quantize(q), "f")


def market_alert_text(row: dict, event_type: str, now: datetime) -> str:
    pd = row["premium_discount_pct"]
    direction = row["alert_direction"]
    urgent = abs(pd) >= Decimal(5)
    if event_type == "recovery":
        title = "✅ ETF 折溢價已恢復正常"
    elif direction == "premium":
        title = "🚨 ETF 溢價緊急警報" if urgent else "🔴 ETF 溢價警報"
    else:
        title = "🚨 ETF 折價緊急警報" if urgent else "🔵 ETF 折價警報"
    kind_zh = {"first_breach": "首次突破", "urgent_upgrade": "升級為緊急",
               "expansion": "持續擴大", "recovery": "已恢復正常",
               "direction_reversal": "方向反轉",
               "delivery_recovery": "先前通知未送達，依當前行情補發"
               }.get(event_type, event_type)
    age = row.get("data_age_seconds")
    lines = [title, "",
             f"代號：{row['code']}",
             f"名稱：{row['name']}",
             f"即時成交價：{_fmt_dec(row['market_price'])} 元",
             f"盤中預估淨值：{_fmt_dec(row['estimated_nav'])} 元",
             f"折溢價：{pd:+.4f}%",  # 2.9999% must not display as 3.00%
             f"狀態：{kind_zh}",
             f"資料時間：{(row.get('data_time_iso') or '')[11:19]}",
             "價格驗證：已確認當日成交",
             f"資料年齡：{int(age)} 秒" if age is not None else "資料年齡：未知",
             f"通知時間：{now.strftime('%H:%M:%S')}",
             "",
             "此為監控提醒，非交易指令。"]
    return "\n".join(lines)


# ---------- monitor core ----------
class Monitor:
    def __init__(self, cfg: dict, directory: Path, http: HttpClient | None = None,
                 clock=None):
        self.cfg = cfg
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "monitor.db"
        self.latest_path = self.dir / "latest.json"
        self.heartbeat_path = self.dir / "heartbeat.json"
        self.http = http or HttpClient(cfg)
        self.clock = clock or now_taipei
        self.rotation_cursor = 0
        self.consecutive_failures = 0
        self.last_fetch_ok_at: datetime | None = None
        self.last_cycle_started_at: datetime | None = None
        self.last_cycle_finished_at: datetime | None = None
        self.skipped_beats = 0
        self.process_heartbeat_at = self.clock()
        self._last_payload_hash: str | None = None
        self._last_snapshot: dict = {}
        self._system_alert_active = False
        self._last_system_alert_at: datetime | None = None
        self._final_snapshot_date: str | None = None
        self.fixture_mode = False
        self.sender_last_pump_at: datetime | None = None
        self._seen_times: dict[str, tuple[str, str]] = {}
        self._coverage_detail: dict = {}
        self._coverage_alert_active = False
        self._lock = threading.Lock()
        open_db(self.db_path).close()

    # ----- helpers -----
    def _db(self) -> sqlite3.Connection:
        return open_db(self.db_path, self.cfg)

    def _verify_waits(self, now: datetime) -> dict[str, float]:
        c = self._db()
        try:
            rows = c.execute(
                "SELECT code, first_seen, last_verified_at FROM etf_universe "
                "WHERE active=1").fetchall()
        finally:
            c.close()
        out = {}
        for code, first_seen, last_verified in rows:
            ref = last_verified or first_seen
            try:
                out[code] = max(0.0, (now - datetime.fromisoformat(ref)
                                      ).total_seconds())
            except (TypeError, ValueError):
                out[code] = 0.0
        return out

    def locked_codes(self, trading_date: str) -> set[str]:
        c = self._db()
        try:
            return {r[0] for r in c.execute(
                "SELECT code FROM alert_state WHERE trading_date=? AND state='alerting'",
                (trading_date,))}
        finally:
            c.close()

    def expected_universe(self) -> int:
        c = self._db()
        try:
            n = c.execute("SELECT COUNT(*) FROM etf_universe WHERE active=1").fetchone()[0]
            return int(n or 0)
        finally:
            c.close()

    def _enqueue(self, c: sqlite3.Connection, event: dict) -> None:
        c.execute(
            """INSERT OR IGNORE INTO outbox(event_id,event_type,etf_code,
               trading_date,severity,created_at,expires_at,status,attempts,
               next_retry_at,payload_text) VALUES(?,?,?,?,?,?,?,'pending',0,?,?)""",
            (event["event_id"], event["event_type"], event.get("etf_code"),
             event["trading_date"], event.get("severity", "normal"),
             event["created_at"], event["expires_at"], event["created_at"],
             event["payload_text"]))

    # ----- alert state machine -----
    def process_alert_state(self, c: sqlite3.Connection, row: dict,
                            now: datetime, shadow: bool) -> list[dict]:
        """Advance one ETF's daily alert state; return events to enqueue.

        Invalid data never counts as recovery. Shadow mode computes the
        same events but writes nothing to formal state/outbox.
        """
        cfg = self.cfg
        today = now.strftime("%Y-%m-%d")
        code = row["code"]
        state = c.execute(
            "SELECT * FROM alert_state WHERE trading_date=? AND code=?",
            (today, code)).fetchone()
        events: list[dict] = []

        def make_event(event_type: str, severity: str = "normal") -> dict:
            return {"event_id": f"{event_type}:{today}:{code}:{uuid.uuid4().hex[:12]}",
                    "event_type": event_type, "etf_code": code,
                    "trading_date": today, "severity": severity,
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(
                        seconds=cfg["outbox_market_event_ttl_seconds"])).isoformat(),
                    "payload_text": market_alert_text(row, event_type, now)}

        def save(direction, urgent_notified, last_pd, last_at, recovery_count,
                 first_at=None, recovery_obs=None):
            if shadow:
                return
            c.execute(
                """INSERT INTO alert_state(trading_date,code,direction,state,
                   first_breach_at,last_notified_pd,last_notified_at,
                   urgent_notified,recovery_count,updated_at)
                   VALUES(?,?,?,'alerting',?,?,?,?,?,?)
                   ON CONFLICT(trading_date,code) DO UPDATE SET
                   direction=excluded.direction, state='alerting',
                   last_notified_pd=excluded.last_notified_pd,
                   last_notified_at=excluded.last_notified_at,
                   urgent_notified=excluded.urgent_notified,
                   recovery_count=excluded.recovery_count,
                   last_recovery_observation_id=
                     excluded.last_recovery_observation_id,
                   updated_at=excluded.updated_at""",
                (today, code, direction, first_at or now.isoformat(),
                 float(last_pd) if last_pd is not None else None,
                 last_at.isoformat() if last_at else None,
                 1 if urgent_notified else 0, recovery_count, now.isoformat()))
            c.execute(
                "UPDATE alert_state SET last_recovery_observation_id=? "
                "WHERE trading_date=? AND code=?",
                (recovery_obs, today, code))

        def clear():
            if not shadow:
                c.execute("DELETE FROM alert_state WHERE trading_date=? AND code=?",
                          (today, code))

        alertable = row["status"] == "ok" or (
            row["status"] == "delayed"
            and cfg.get("delayed_alert_enabled")
            and (row.get("data_age_seconds") or 0)
            < cfg["alert_max_data_age_seconds"])
        if not alertable or not row.get("verified"):
            # Invalid data: no alert, lock kept, recovery count reset.
            if state is not None and not shadow:
                c.execute(
                    "UPDATE alert_state SET recovery_count=0,"
                    "last_recovery_observation_id=NULL,updated_at=? "
                    "WHERE trading_date=? AND code=?",
                    (now.isoformat(), today, code))
            return events
        pd = row["premium_discount_pct"]
        direction = row["alert_direction"]
        urgent = is_urgent(pd, cfg)
        if direction is not None:
            if state is None:
                events.append(make_event("first_breach",
                                         "urgent" if urgent else "normal"))
                save(direction, urgent, pd, now, 0)
            elif state["direction"] != direction:
                events.append(make_event("direction_reversal",
                                         "urgent" if urgent else "normal"))
                save(direction, urgent, pd, now, 0)
            else:
                last_pd = dec(state["last_notified_pd"])
                last_at = (datetime.fromisoformat(state["last_notified_at"])
                           if state["last_notified_at"] else None)
                if urgent and not state["urgent_notified"]:
                    events.append(make_event("urgent_upgrade", "urgent"))
                    save(direction, True, pd, now, 0,
                         first_at=state["first_breach_at"])
                elif (last_pd is not None and last_at is not None
                      and abs(pd) - abs(last_pd) >= dec(cfg["expansion_pp"])
                      and (now - last_at) >= timedelta(
                          minutes=cfg["cooldown_minutes"])):
                    events.append(make_event("expansion",
                                             "urgent" if urgent else "normal"))
                    save(direction, urgent or bool(state["urgent_notified"]),
                         pd, now, 0, first_at=state["first_breach_at"])
                else:
                    save(direction, bool(state["urgent_notified"]),
                         last_pd, last_at, 0,
                         first_at=state["first_breach_at"])
        else:
            if state is not None:
                if row["status"] != "ok":
                    return events  # recovery only on fresh ok data
                if abs(pd) < dec(cfg["recovery_threshold_abs_pct"]):
                    obs = row.get("observation_id")
                    last_obs = state["last_recovery_observation_id"] \
                        if "last_recovery_observation_id" in state.keys() \
                        else None
                    if obs is not None and obs == last_obs:
                        return events  # same snapshot is not a second tick
                    count = int(state["recovery_count"] or 0) + 1
                    if count >= int(cfg["recovery_confirm_ticks"]):
                        rec_row = {**row, "alert_direction": state["direction"]}
                        ev = make_event("recovery")
                        ev["payload_text"] = market_alert_text(
                            rec_row, "recovery", now)
                        events.append(ev)
                        clear()
                    else:
                        save(state["direction"], bool(state["urgent_notified"]),
                             dec(state["last_notified_pd"]),
                             datetime.fromisoformat(state["last_notified_at"])
                             if state["last_notified_at"] else None,
                             count, first_at=state["first_breach_at"],
                             recovery_obs=obs)
                else:
                    save(state["direction"], bool(state["urgent_notified"]),
                         dec(state["last_notified_pd"]),
                         datetime.fromisoformat(state["last_notified_at"])
                         if state["last_notified_at"] else None,
                         0, first_at=state["first_breach_at"])
        return events

    # ----- one monitoring cycle -----
    def run_cycle(self, now: datetime | None = None, shadow: bool = False,
                  fetchers: dict | None = None) -> dict:
        """One cycle. `fetchers` injects fixture data for tests:
        {"all_etf": fn(deadline)->payload, "quotes": fn(codes, deadline)->dict}
        """
        cfg = self.cfg
        now = now or self.clock()
        sess = session_state(now, cfg)
        self.process_heartbeat_at = now
        self.last_cycle_started_at = now
        t0 = time.monotonic()
        deadline = t0 + float(cfg["cycle_deadline_seconds"])
        self.fixture_mode = fetchers is not None
        if fetchers is not None:
            if not cfg["live_fetch_enabled"]:
                shadow = True  # fixture data never pollutes formal state
        if cfg.get("shadow_mode"):
            shadow = True
        result = {"fetched_at": now.isoformat(), "session": sess, "ok": False,
                  "mode": mode_of(cfg, fixture=fetchers is not None,
                                  shadow=shadow),
                  "notify_enabled": effective_notify(cfg),
                  "total": 0, "valid": 0, "verified": 0, "events": [],
                  "errors": [], "shadow": shadow}
        trading_date = now.strftime("%Y-%m-%d")

        if sess in ("closed_day", "standby"):
            result.update({"ok": True, "note": "market closed / standby; heartbeat only"})
            self._write_snapshot(result, [], now, sess, source_state="market_closed")
            self.last_cycle_finished_at = self.clock()
            return result

        if not cfg["live_fetch_enabled"] and fetchers is None:
            # Licence not confirmed: do not fetch production quotes.
            result.update({"ok": False, "source_state": "live_fetch_disabled",
                           "errors": ["live_fetch_enabled=false（資料來源授權未確認，未抓取正式行情）"]})
            self._write_snapshot(result, [], now, sess,
                                 source_state="live_fetch_disabled")
            self.last_cycle_finished_at = self.clock()
            return result

        # --- fetch all_etf ---
        try:
            if fetchers and "all_etf" in fetchers:
                payload = fetchers["all_etf"](deadline)
            else:
                payload = fetch_all_etf(self.http, deadline=deadline)
            rows_raw, parse_stats = parse_rows(payload)
        except Exception as exc:  # noqa: BLE001
            if not shadow:
                self.consecutive_failures += 1
            result["errors"].append(str(exc))
            result["source_state"] = "source_error"
            self._record_failure(now, sess, str(exc), shadow)
            self._maybe_system_alert(now, sess, f"行情抓取失敗：{exc}", shadow)
            # Keep last-good snapshot visible, clearly marked, never alerted.
            snap = dict(self._last_snapshot)
            snap.update({"source_state": "source_error",
                         "source_error": str(exc),
                         "last_fetch_ok_at": self.last_fetch_ok_at.isoformat()
                         if self.last_fetch_ok_at else None,
                         "snapshot_age_seconds": (now - self.last_fetch_ok_at).total_seconds()
                         if self.last_fetch_ok_at else None})
            if not shadow:
                atomic_write_text(self.latest_path,
                                  json.dumps(snap, ensure_ascii=False, default=str))
            self.last_cycle_finished_at = self.clock()
            return result

        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        identical = payload_hash == self._last_payload_hash
        if not shadow:
            self._last_payload_hash = payload_hash
            self.consecutive_failures = 0
            self.last_fetch_ok_at = now
            if self._system_alert_active and not self._coverage_alert_active:
                self._system_recovery(now, shadow)

        expected_before = self.expected_universe()
        expected = max(expected_before, len(rows_raw))
        evaluated = [evaluate(r, cfg, now) for r in rows_raw]
        http_received_at = self.clock().isoformat()
        for r in evaluated:
            r["http_received_at"] = http_received_at
            prev = self._seen_times.get(r["code"])
            cur = (trading_date, r["data_time_iso"] or "")
            if prev and prev[0] == trading_date and cur[1] and prev[1] \
                    and cur[1] < prev[1] and r["status"] == "ok":
                r["status"] = "anomaly"
                r["issues"] = ["iNAV 時間倒退"]
            if cur[1] and not shadow:
                self._seen_times[r["code"]] = cur

        # --- live-price verification (open session; warm-up skips alerts) ---
        plan_info = {}
        if sess == "open":
            locked = self.locked_codes(trading_date)
            codes, new_cursor, plan_info = verification_plan(
                evaluated, locked, cfg, self.rotation_cursor,
                wait_seconds=self._verify_waits(now))
            if not shadow:
                self.rotation_cursor = new_cursor
            if codes:
                try:
                    if fetchers and "quotes" in fetchers:
                        quotes = fetchers["quotes"](codes, deadline)
                    else:
                        quotes = fetch_quotes(self.http, codes, cfg,
                                              deadline=deadline)
                except Exception as exc:  # noqa: BLE001
                    log.warning("quote fetch failed entirely: %s", exc)
                    quotes = {}
                # Only codes actually requested this cycle count as
                # verified; extra keys must not inflate coverage.
                quotes = {c: quotes[c] for c in codes if c in quotes}
                evaluated = apply_verification(evaluated, quotes, cfg, now)
                for r in evaluated:
                    r["quote_received_at"] = self.clock().isoformat()
            else:
                evaluated = apply_verification(evaluated, {}, cfg, now)
        elif sess == "pre_market":
            for r in evaluated:
                if r["status"] == "ok":
                    r["status"] = "unverified"
                    r["issues"] = ["盤前預熱，不發市場告警"]
        # after_market: final snapshot only, no new market alerts.
        if sess == "after_market":
            for r in evaluated:
                r["alert_direction"] = None

        # --- final freshness re-check after all network work ---
        fresh_now = self.clock()
        for r in evaluated:
            if r["status"] == "ok" and r.get("data_time_iso"):
                age = (fresh_now - datetime.fromisoformat(
                    r["data_time_iso"])).total_seconds()
                r["data_age_seconds"] = age
                if age >= cfg["stale_seconds"]:
                    r["status"], r["alert_direction"] = "stale", None
                    r["issues"] = [f"iNAV 資料年齡 {int(age)} 秒"]
                elif age >= cfg["delayed_seconds"] and r["status"] == "ok":
                    r["status"] = "delayed"
                    if not cfg.get("delayed_alert_enabled"):
                        r["alert_direction"] = None
                    r["issues"] = [f"iNAV 資料年齡 {int(age)} 秒（延遲）"]
                r["freshness_tier"] = r["status"]
        for r in evaluated:
            r["observation_id"] = hashlib.sha256("|".join(str(x) for x in (
                r["code"], r.get("data_time_iso"), r.get("trade_date"),
                r.get("trade_time"), r.get("file_price"),
                r.get("live_price"), r.get("estimated_nav"))).encode()
            ).hexdigest()[:24]

        from collections import Counter as _Counter
        _counts = _Counter(r["status"] for r in evaluated)
        _waits = self._verify_waits(now)
        _unverified_waits = sorted(
            (w for c_, w in _waits.items()
             if c_ not in {r["code"] for r in evaluated if r["verified"]}),
            reverse=True)
        def _pct(vals, q):
            if not vals:
                return None
            v = sorted(vals)
            return v[min(len(v) - 1, int(q * len(v)))]
        coverage_detail = {
            "expected_total": expected, "returned": len(evaluated),
            "verified_this_minute": sum(1 for r in evaluated if r["verified"]),
            "valid": sum(1 for r in evaluated if r["status"] == "ok"),
            "no_trade": _counts.get("no_trade", 0),
            "delayed": _counts.get("delayed", 0),
            "stale": _counts.get("stale", 0),
            "unverified": _counts.get("unverified", 0),
            "anomaly": _counts.get("anomaly", 0),
            "missing": _counts.get("missing", 0),
            "freshness_loss": sum(
                1 for r in evaluated if r["status"] in ("delayed", "stale")),
            "tse": sum(1 for r in evaluated if r.get("exchange") == "tse"),
            "otc": sum(1 for r in evaluated if r.get("exchange") == "otc"),
            "wait_p50_seconds": _pct(_unverified_waits, 0.50),
            "wait_p95_seconds": _pct(_unverified_waits, 0.95),
            "wait_max_seconds": max(_unverified_waits) if _unverified_waits else None,
            "longest_unverified": [
                {"code": c_, "wait_seconds": int(w)}
                for c_, w in sorted(_waits.items(), key=lambda kv: -kv[1])[:10]
                if c_ not in {r["code"] for r in evaluated if r["verified"]}],
            "requests": self.http.limiter.stats(),
        }
        valid = sum(1 for r in evaluated if r["status"] == "ok")
        verified = sum(1 for r in evaluated if r["verified"])
        coverage = (len(evaluated) / expected * 100) if expected else 100.0
        verify_coverage = (verified / expected * 100) if expected else 0.0
        degraded = coverage < cfg["coverage_warning_pct"]
        critical = coverage < cfg["coverage_critical_pct"]
        if not shadow:
            self._coverage_detail = coverage_detail
        result.update({"ok": True, "total": len(evaluated), "valid": valid,
                       "verified": verified, "expected": expected,
                       "coverage_pct": round(coverage, 2),
                       "verify_coverage_pct": round(verify_coverage, 2),
                       "degraded": degraded, "critical": critical,
                       "coverage_detail": coverage_detail,
                       "valid_coverage_pct": round(
                           valid / expected * 100, 2) if expected else 0.0,
                       "deadline_exceeded": time.monotonic() > deadline,
                       "parse": parse_stats, "plan": plan_info,
                       "latency_ms": int((time.monotonic() - t0) * 1000),
                       "source": "TWSE all_etf.txt + getStockInfo.jsp"})
        if critical and sess == "open" and not shadow \
                and not self._coverage_alert_active:
            self._coverage_alert_active = True
            self._maybe_system_alert(
                now, sess,
                f"ETF 覆蓋率嚴重不足：{coverage:.1f}%（{len(evaluated)}/{expected}）",
                shadow)
        elif (self._coverage_alert_active and not degraded
              and sess == "open" and not shadow):
            self._coverage_alert_active = False
            self._system_recovery(now, shadow)

        # --- persist + alert state machine in one transaction ---
        events: list[dict] = []
        c = self._db()
        try:
            c.execute("BEGIN")
            if not shadow:
                for r in evaluated:
                    c.execute(
                        """INSERT INTO etf_universe(code,name,first_seen,
                           last_seen,last_verified_at,active,exchange)
                           VALUES(?,?,?,?,?,1,?)
                           ON CONFLICT(code) DO UPDATE SET name=excluded.name,
                           last_seen=excluded.last_seen, active=1,
                           exchange=COALESCE(excluded.exchange,
                                             etf_universe.exchange),
                           last_verified_at=COALESCE(
                             excluded.last_verified_at,
                             etf_universe.last_verified_at)""",
                        (r["code"], r["name"], now.isoformat(),
                         now.isoformat(),
                         now.isoformat() if r["verified"] else None,
                         r.get("exchange")))
                # Delisted: absent for N days while coverage is healthy.
                if coverage >= cfg["coverage_critical_pct"]:
                    cutoff = (now - timedelta(days=int(cfg.get(
                        "universe_inactive_after_days", 5)))).isoformat()
                    c.execute("UPDATE etf_universe SET active=0 "
                              "WHERE active=1 AND last_seen<?", (cutoff,))
            if not identical and not shadow:
                for r in evaluated:
                    c.execute(
                        """INSERT INTO ticks(code,name,file_price,live_price,
                           price,nav,official_pd,file_pd,pd,status,price_source,
                           verified,data_time,trade_time,trading_date,fetched_at,
                           observation_id,http_received_at,quote_time,
                           trade_time_semantics,exchange)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (r["code"], r["name"],
                         float(r["file_price"]) if r["file_price"] is not None else None,
                         float(r["live_price"]) if r.get("live_price") is not None else None,
                         float(r["market_price"]) if r["market_price"] is not None else None,
                         float(r["estimated_nav"]) if r["estimated_nav"] is not None else None,
                         float(r["official_pd"]) if r["official_pd"] is not None else None,
                         float(r["file_pd"]) if r["file_pd"] is not None else None,
                         float(r["premium_discount_pct"]) if r["premium_discount_pct"] is not None else None,
                         r["status"], r["price_source"], 1 if r["verified"] else 0,
                         r["data_time_iso"], r.get("trade_time"),
                         trading_date, now.isoformat(),
                         r.get("observation_id"), r.get("http_received_at"),
                         r.get("quote_time"), r.get("trade_time_semantics"),
                         r.get("exchange")))
                    if r["status"] == "ok" and r["premium_discount_pct"] is not None:
                        pd_f = float(r["premium_discount_pct"])
                        c.execute(
                            """INSERT INTO daily_stats(date,code,max_pd,min_pd,alerts)
                               VALUES(?,?,?,?,0) ON CONFLICT(date,code) DO UPDATE SET
                               max_pd=MAX(max_pd,excluded.max_pd),
                               min_pd=MIN(min_pd,excluded.min_pd)""",
                            (trading_date, r["code"], pd_f, pd_f))
            if sess == "open":
                for r in evaluated:
                    events.extend(self.process_alert_state(c, r, now, shadow))
                if not shadow:
                    events.extend(self._delivery_recovery_events(
                        c, evaluated, now, trading_date,
                        pending_codes={ev.get("etf_code") for ev in events}))
                    present = {r["code"] for r in evaluated}
                    locked_now = {r[0] for r in c.execute(
                        "SELECT code FROM alert_state WHERE trading_date=? "
                        "AND state='alerting'", (trading_date,))}
                    for code in locked_now - present:
                        c.execute(
                            "UPDATE alert_state SET recovery_count=0,"
                            "last_recovery_observation_id=NULL "
                            "WHERE trading_date=? AND code=?",
                            (trading_date, code))
            if shadow:
                for ev in events:
                    c.execute(
                        "INSERT INTO shadow_events(at,trading_date,code,event_type,pd,note)"
                        " VALUES(?,?,?,?,?,?)",
                        (now.isoformat(), trading_date, ev.get("etf_code"),
                         ev["event_type"], None, "shadow mode; formal state untouched"))
            else:
                for ev in events:
                    self._enqueue(c, ev)
            if not shadow:
                c.execute(
                """INSERT INTO cycle_stats(trading_date,started_at,finished_at,
                   session,ok,total,valid,verified,coverage_pct,
                   verify_coverage_pct,latency_ms,skipped_beats,note)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (trading_date, now.isoformat(), self.clock().isoformat(), sess,
                 1, len(evaluated), valid, verified, round(coverage, 2),
                 round(verify_coverage, 2), result["latency_ms"],
                 self.skipped_beats, ""))
                c.execute(
                "INSERT INTO heartbeats(at,session,total,valid,notified,source,latency_ms)"
                " VALUES(?,?,?,?,?,?,?)",
                (now.isoformat(), sess, len(evaluated), valid, len(events),
                 "TWSE", result["latency_ms"]))
            c.commit()
        finally:
            c.close()
        result["events"] = events
        self._write_snapshot(result, evaluated, now, sess,
                             source_state="degraded" if degraded else "ok",
                             shadow=shadow)
        self.last_cycle_finished_at = self.clock()
        return result

    def _delivery_recovery_events(self, c, evaluated, now, trading_date,
                                  pending_codes=None):
        """Expired/failed market alert + still breaching now -> re-notify
        with CURRENT data (never resend the stale payload, never unlock).
        """
        out = []
        for r in evaluated:
            if r["code"] in (pending_codes or ()):
                continue  # same-cycle event already notifies this code
            if r["status"] != "ok" or not r.get("verified") \
                    or r.get("alert_direction") is None:
                continue
            bad = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? "
                "AND etf_code=? AND status IN ('expired','failed') "
                "AND event_type IN ('first_breach','urgent_upgrade',"
                "'expansion','direction_reversal','delivery_recovery')",
                (trading_date, r["code"])).fetchone()[0]
            if not bad:
                continue
            sent = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? "
                "AND etf_code=? AND status='sent' AND event_type IN "
                "('first_breach','urgent_upgrade','expansion',"
                "'direction_reversal','delivery_recovery')",
                (trading_date, r["code"])).fetchone()[0]
            pending = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? "
                "AND etf_code=? AND status IN ('pending','sending')",
                (trading_date, r["code"])).fetchone()[0]
            if sent or pending:
                continue
            out.append({
                "event_id": f"delivery_recovery:{trading_date}:{r['code']}:"
                            f"{r.get('observation_id')}",
                "event_type": "delivery_recovery", "etf_code": r["code"],
                "trading_date": trading_date,
                "severity": "urgent" if is_urgent(
                    r["premium_discount_pct"], self.cfg) else "normal",
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(seconds=self.cfg[
                    "outbox_market_event_ttl_seconds"])).isoformat(),
                "payload_text": market_alert_text(
                    r, "delivery_recovery", now)})
        return out

    def _record_failure(self, now, sess, detail, shadow):
        if shadow:
            return
        c = self._db()
        try:
            c.execute("INSERT INTO errors(at,kind,detail) VALUES(?,?,?)",
                      (now.isoformat(), "fetch", detail[:2000]))
            c.execute(
                "INSERT INTO cycle_stats(trading_date,started_at,finished_at,"
                "session,ok,total,valid,verified,coverage_pct,"
                "verify_coverage_pct,latency_ms,skipped_beats,note)"
                " VALUES(?,?,?,?,0,0,0,0,0,0,0,?,?)",
                (now.strftime("%Y-%m-%d"), now.isoformat(), now.isoformat(),
                 sess, self.skipped_beats, detail[:500]))
            c.commit()
        finally:
            c.close()

    def _maybe_system_alert(self, now, sess, reason, shadow):
        cfg = self.cfg
        stale_data = (self.last_fetch_ok_at is not None
                      and (now - self.last_fetch_ok_at).total_seconds() > 180)
        trigger = (self.consecutive_failures >= cfg["consecutive_failure_alert"]
                   or stale_data or "覆蓋率" in reason)
        if not trigger or shadow:
            return
        if (self._last_system_alert_at is not None
                and (now - self._last_system_alert_at) < timedelta(minutes=30)):
            return
        self._system_alert_active = True
        self._last_system_alert_at = now
        ev = {"event_id": f"system_error:{now.strftime('%Y%m%d%H%M')}:{uuid.uuid4().hex[:8]}",
              "event_type": "system_error", "etf_code": None,
              "trading_date": now.strftime("%Y-%m-%d"), "severity": "urgent",
              "created_at": now.isoformat(),
              "expires_at": (now + timedelta(hours=6)).isoformat(),
              "payload_text": (f"🚨 ETF 監控系統異常\n\n{reason}\n"
                               f"時段：{sess}\n時間：{now.strftime('%H:%M:%S')}\n"
                               "監控能力下降，市場告警可能延遲或缺漏。")}
        c = self._db()
        try:
            self._enqueue(c, ev)
            c.commit()
        finally:
            c.close()

    def _system_recovery(self, now, shadow):
        if shadow:
            return  # never clear formal alert state from a shadow cycle
        self._system_alert_active = False
        ev = {"event_id": f"system_recovery:{now.strftime('%Y%m%d%H%M')}:{uuid.uuid4().hex[:8]}",
              "event_type": "system_recovery", "etf_code": None,
              "trading_date": now.strftime("%Y-%m-%d"), "severity": "normal",
              "created_at": now.isoformat(),
              "expires_at": (now + timedelta(hours=6)).isoformat(),
              "payload_text": (f"✅ ETF 監控系統已恢復\n\n"
                               f"時間：{now.strftime('%H:%M:%S')}\n"
                               "行情抓取恢復正常。")}
        c = self._db()
        try:
            self._enqueue(c, ev)
            c.commit()
        finally:
            c.close()

    def _write_snapshot(self, result, evaluated, now, sess, source_state,
                        shadow=False):
        cfg = self.cfg
        from collections import Counter
        counts = Counter(r["status"] for r in evaluated)
        ok_rows = [r for r in evaluated if r["status"] == "ok"
                   and r["premium_discount_pct"] is not None]
        day_max = day_min = None
        c = self._db()
        try:
            row = c.execute(
                "SELECT code, max_pd FROM daily_stats WHERE date=? "
                "ORDER BY max_pd DESC LIMIT 1",
                (now.strftime("%Y-%m-%d"),)).fetchone()
            if row:
                day_max = {"code": row[0], "pd": row[1]}
            row = c.execute(
                "SELECT code, min_pd FROM daily_stats WHERE date=? "
                "ORDER BY min_pd ASC LIMIT 1",
                (now.strftime("%Y-%m-%d"),)).fetchone()
            if row:
                day_min = {"code": row[0], "pd": row[1]}
            pending = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0]
        finally:
            c.close()
        snap = {
            **{k: v for k, v in result.items() if k != "events"},
            "version": VERSION,
            "commit": os.environ.get("GIT_COMMIT", "unknown"),
            "source_state": source_state,
            "mode": mode_of(cfg, fixture=self.fixture_mode, shadow=shadow),
            "notify_enabled": effective_notify(cfg),
            "coverage_detail": result.get("coverage_detail",
                                          self._coverage_detail),
            "live_fetch_enabled": bool(cfg["live_fetch_enabled"]),
            "status_counts": dict(counts),
            "premium_breach_count": sum(1 for r in ok_rows
                                        if r["alert_direction"] == "premium"),
            "discount_breach_count": sum(1 for r in ok_rows
                                         if r["alert_direction"] == "discount"),
            "urgent_count": sum(1 for r in ok_rows
                                if r["alert_direction"] and is_urgent(
                                    r["premium_discount_pct"], cfg)),
            "day_max_premium": day_max,
            "day_min_discount": day_min,
            "outbox_pending": pending,
            "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")
                                        and os.environ.get("TELEGRAM_CHAT_ID")),
            "last_fetch_ok_at": self.last_fetch_ok_at.isoformat()
            if self.last_fetch_ok_at else None,
            "thresholds": {"premium": cfg["premium_threshold_pct"],
                           "discount": cfg["discount_threshold_pct"],
                           "urgent": cfg["urgent_threshold_pct"]},
            "etfs": [{**r,
                      "file_price": float(r["file_price"]) if r.get("file_price") is not None else None,
                      "live_price": float(r["live_price"]) if r.get("live_price") is not None else None,
                      "market_price": float(r["market_price"]) if r.get("market_price") is not None else None,
                      "estimated_nav": float(r["estimated_nav"]) if r.get("estimated_nav") is not None else None,
                      "official_pd": float(r["official_pd"]) if r.get("official_pd") is not None else None,
                      "file_pd": float(r["file_pd"]) if r.get("file_pd") is not None else None,
                      "premium_discount_pct": float(r["premium_discount_pct"]) if r.get("premium_discount_pct") is not None else None,
                      "premium_discount_pct_str": (f"{r['premium_discount_pct']:+.4f}" if r.get("premium_discount_pct") is not None else None),
                      "prev_close": float(r["prev_close"]) if r.get("prev_close") is not None else None}
                     for r in evaluated],
            "disclaimer": "僅供參考，非投資建議；不下單。",
        }
        if not shadow:
            self._last_snapshot = snap
        target = (self.dir / "shadow-latest.json") if shadow else self.latest_path
        atomic_write_text(target, json.dumps(snap, ensure_ascii=False, default=str))
        hb = {"at": now.isoformat(), "session": sess,
              "total": result.get("total", 0), "valid": result.get("valid", 0),
              "ok": result.get("ok", False), "source_state": source_state,
              "pid": os.getpid(), "version": VERSION}
        if not shadow:
            atomic_write_text(self.heartbeat_path,
                              json.dumps(hb, ensure_ascii=False))

    # ----- daily summary -----
    def build_daily_summary(self, trading_date: str) -> str:
        cfg = self.cfg
        c = self._db()
        try:
            cycles = c.execute(
                "SELECT COUNT(*) FROM cycle_stats WHERE trading_date=? AND ok=1",
                (trading_date,)).fetchone()[0]
            failed = c.execute(
                "SELECT COUNT(*) FROM cycle_stats WHERE trading_date=? AND ok=0",
                (trading_date,)).fetchone()[0]
            expected_cycles = 271  # 09:00:00..13:30:00 every 60s inclusive
            last = c.execute(
                "SELECT total, valid, verified, coverage_pct, verify_coverage_pct "
                "FROM cycle_stats WHERE trading_date=? AND ok=1 "
                "ORDER BY id DESC LIMIT 1", (trading_date,)).fetchone()
            events = dict(c.execute(
                "SELECT event_type, COUNT(*) FROM outbox WHERE trading_date=? "
                "GROUP BY event_type", (trading_date,)).fetchall())
            sent = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? AND status='sent'",
                (trading_date,)).fetchone()[0]
            undelivered = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? "
                "AND status IN ('pending','failed')", (trading_date,)).fetchone()[0]
            expired = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? AND status='expired'",
                (trading_date,)).fetchone()[0]
            breach_codes = c.execute(
                "SELECT COUNT(DISTINCT etf_code) FROM outbox WHERE trading_date=? "
                "AND event_type IN ('first_breach','direction_reversal')",
                (trading_date,)).fetchone()[0]
            urgent_events = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE trading_date=? AND severity='urgent' "
                "AND event_type IN ('first_breach','urgent_upgrade','expansion','direction_reversal')",
                (trading_date,)).fetchone()[0]
            day_max = c.execute(
                "SELECT code, max_pd FROM daily_stats WHERE date=? "
                "ORDER BY max_pd DESC LIMIT 1", (trading_date,)).fetchone()
            day_min = c.execute(
                "SELECT code, min_pd FROM daily_stats WHERE date=? "
                "ORDER BY min_pd ASC LIMIT 1", (trading_date,)).fetchone()
            last_tick = c.execute(
                "SELECT MAX(data_time), SUM(CASE WHEN status='ok' THEN 1 "
                "ELSE 0 END) FROM ticks WHERE trading_date=?",
                (trading_date,)).fetchone()
            gaps = c.execute(
                "SELECT started_at FROM cycle_stats WHERE trading_date=? AND ok=1 "
                "ORDER BY started_at", (trading_date,)).fetchall()
        finally:
            c.close()
        downtime = 0
        prev = None
        for (started,) in gaps:
            t = datetime.fromisoformat(started)
            if prev is not None:
                gap = (t - prev).total_seconds()
                if gap > 120:
                    downtime += int(gap - 60)
            prev = t
        total = last[0] if last else 0
        valid = last[1] if last else 0
        coverage = last[3] if last else 0
        verify_cov = last[4] if last else 0
        close_note = "收盤資料完整"
        if not last_tick or not last_tick[0] or not last_tick[1]:
            close_note = "⚠️ 無有效收盤資料（摘要不完整）"
        elif last_tick[0][11:19] < "13:30:00":
            close_note = (f"⚠️ 最後有效資料時間 {last_tick[0][11:19]}，"
                          "未更新至 13:30，不標示為正式收盤（摘要不完整）")
        lines = [
            f"📋 ETF 折溢價每日摘要（{trading_date}）", "",
            close_note,
            f"預期監控檔數：{self.expected_universe()}",
            f"最後一輪有效檔數：{valid}/{total}",
            f"資料覆蓋率：{coverage:.1f}%；價格驗證覆蓋率：{verify_cov:.1f}%",
            f"完成輪詢：{cycles} 輪（預期約 {expected_cycles} 輪）；抓取失敗：{failed} 輪",
            f"有效突破 ETF：{breach_codes} 檔",
            f"溢價/折價事件：首次 {events.get('first_breach', 0)}、"
            f"擴大 {events.get('expansion', 0)}、恢復 {events.get('recovery', 0)}、"
            f"反轉 {events.get('direction_reversal', 0)}",
            f"urgent 事件：{urgent_events}",
            f"當日最高有效溢價：{day_max[0]} {day_max[1]:+.2f}%" if day_max else "當日最高有效溢價：無有效資料",
            f"當日最低有效折價：{day_min[0]} {day_min[1]:+.2f}%" if day_min else "當日最低有效折價：無有效資料",
            f"Telegram 成功通知：{sent}；未送達：{undelivered}；過期：{expired}",
            f"監控中斷時間（估計）：{downtime} 秒",
            f"覆蓋明細：預期 {self._coverage_detail.get('expected_total', '?')}、"
            f"回傳 {self._coverage_detail.get('returned', '?')}、"
            f"未成交 {self._coverage_detail.get('no_trade', '?')}、"
            f"過期 {self._coverage_detail.get('stale', '?')}、"
            f"未驗證 {self._coverage_detail.get('unverified', '?')}、"
            f"異常 {self._coverage_detail.get('anomaly', '?')}、"
            f"時效損失 {self._coverage_detail.get('freshness_loss', '?')}",
            f"服務版本：{VERSION}",
            "",
            "此為監控提醒，非交易指令。",
        ]
        return "\n".join(lines)

    def maybe_daily_summary(self, now: datetime, shadow: bool = False) -> bool:
        cfg = self.cfg
        if shadow or cfg.get("shadow_mode"):
            return False
        if not cfg["live_fetch_enabled"] and not self.fixture_mode:
            return False  # disabled mode: no summary from no data
        if not effective_notify(cfg):
            return False
        if cfg["trading_day_summary_only"] and not is_trading_day(now.date(), cfg):
            return False
        if now.time() < _parse_hm(cfg["daily_summary_time"]):
            return False
        today = now.strftime("%Y-%m-%d")
        text = self.build_daily_summary(today)
        ev = {"event_id": f"daily_summary:{today}",
              "event_type": "daily_summary", "etf_code": None,
              "trading_date": today, "severity": "normal",
              "created_at": now.isoformat(),
              "expires_at": (now + timedelta(hours=12)).isoformat(),
              "payload_text": text}
        if shadow:
            return True
        c = self._db()
        try:
            before = c.total_changes
            self._enqueue(c, ev)  # INSERT OR IGNORE dedups restarts
            c.commit()
            return c.total_changes > before
        finally:
            c.close()

    # ----- maintenance -----
    def prune(self, now: datetime | None = None, dry_run: bool = False) -> dict:
        """Retention: raw ticks keep N trading days; alerts/outbox kept.
        Dry-run reports counts and deletes nothing."""
        now = now or self.clock()
        keep = int(self.cfg.get("retention_raw_trading_days", 90))
        d, counted = now.date(), 0
        while counted < keep:
            d -= timedelta(days=1)
            if is_trading_day(d, self.cfg):
                counted += 1
        cutoff = datetime(d.year, d.month, d.day, tzinfo=TZ).isoformat()
        c = self._db()
        counts = {}
        try:
            for table, col in (("ticks", "fetched_at"),
                               ("heartbeats", "at"),
                               ("cycle_stats", "started_at")):
                counts[table] = c.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {col}<?",
                    (cutoff,)).fetchone()[0]
                if not dry_run:
                    c.execute(f"DELETE FROM {table} WHERE {col}<?", (cutoff,))
            if not dry_run:
                c.execute("DELETE FROM errors WHERE id NOT IN "
                          "(SELECT id FROM errors ORDER BY id DESC LIMIT 1000)")
                c.commit()
                try:
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error as exc:
                    log.warning("WAL checkpoint failed: %s", redact(exc))
            counts["cutoff"] = cutoff
            counts["dry_run"] = dry_run
            return counts
        finally:
            c.close()

    def rotate_backups(self) -> int:
        bdir = self.dir / "backups"
        if not bdir.exists():
            return 0
        files = sorted(bdir.glob("monitor-*.db"),
                       key=lambda f: f.stat().st_mtime, reverse=True)
        removed = 0
        for f in files[int(self.cfg.get("backup_keep", 14)):]:
            f.unlink()
            removed += 1
        return removed

    def health(self) -> dict:
        now = self.clock()
        sess = session_state(now, self.cfg)
        c = self._db()
        try:
            db_ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            pending = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE status='pending'").fetchone()[0]
            oldest = c.execute(
                "SELECT MIN(created_at) FROM outbox WHERE status='pending'").fetchone()[0]
        except Exception:  # noqa: BLE001
            db_ok, pending, oldest = False, -1, None
        finally:
            c.close()
        disk = shutil.disk_usage(self.dir)
        fetch_age = ((now - self.last_fetch_ok_at).total_seconds()
                     if self.last_fetch_ok_at else None)
        snap = self._last_snapshot
        in_session = sess == "open"
        disk_low = disk.free < int(self.cfg.get("disk_free_min_bytes", 0))
        db_writable = db_ok and os.access(self.db_path, os.W_OK)
        ready = db_ok and not disk_low and (
            not in_session
            or not self.cfg["live_fetch_enabled"]
            or (fetch_age is not None and fetch_age <= 180
                and self.consecutive_failures < 2))
        return {
            "ok": bool(ready),
            "live": True,
            "ready": bool(ready),
            "version": VERSION,
            "commit": os.environ.get("GIT_COMMIT", "unknown"),
            "session": sess,
            "mode": mode_of(self.cfg, fixture=self.fixture_mode),
            "notify_enabled": effective_notify(self.cfg),
            "coverage_detail": self._coverage_detail,
            "db_writable": db_writable,
            "disk_low": disk_low,
            "sender_last_pump_at": self.sender_last_pump_at.isoformat()
            if self.sender_last_pump_at else None,
            "loop_age_seconds": (now - self.last_cycle_finished_at
                                 ).total_seconds()
            if self.last_cycle_finished_at else None,
            "live_fetch_enabled": bool(self.cfg["live_fetch_enabled"]),
            "process_heartbeat_age_seconds": (now - self.process_heartbeat_at).total_seconds(),
            "last_fetch_ok_at": self.last_fetch_ok_at.isoformat() if self.last_fetch_ok_at else None,
            "fetch_age_seconds": fetch_age,
            "last_cycle_started_at": self.last_cycle_started_at.isoformat() if self.last_cycle_started_at else None,
            "last_cycle_finished_at": self.last_cycle_finished_at.isoformat() if self.last_cycle_finished_at else None,
            "consecutive_failures": self.consecutive_failures,
            "expected_etfs": snap.get("expected"),
            "valid_etfs": snap.get("valid"),
            "coverage_pct": snap.get("coverage_pct"),
            "verify_coverage_pct": snap.get("verify_coverage_pct"),
            "source_state": snap.get("source_state"),
            "db_ok": db_ok,
            "disk_free_bytes": disk.free,
            "outbox_pending": pending,
            "outbox_oldest_pending_at": oldest,
            "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")
                                        and os.environ.get("TELEGRAM_CHAT_ID")),
            "requests": self.http.limiter.stats(),
            "skipped_beats": self.skipped_beats,
        }


# ---------- telegram transport + outbox sender ----------
def telegram_send_once(text: str, chat_override: str | None = None
                       ) -> tuple[bool, str | None, str | None, float | None]:
    """One Telegram send attempt. Returns (ok, message_id, error, retry_after).
    Token comes from the environment only and is redacted from all errors.
    Plain text (no parse_mode): HTML/Markdown specials need no escaping."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = chat_override or os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, None, "telegram credentials not configured", None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat, "text": text,
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20,
                                    context=ssl.create_default_context()) as r:
            data = json.loads(r.read().decode())
        if data.get("ok"):
            return True, str(data["result"]["message_id"]), None, None
        params = data.get("parameters") or {}
        if params.get("migrate_to_chat_id"):
            return False, None, f"chat_migrated:{params['migrate_to_chat_id']}", None
        code = data.get("error_code")
        return (False, None,
                redact(f"HTTP {code}: {data.get('description', 'telegram error')}"),
                params.get("retry_after"))
    except urllib.error.HTTPError as e:
        retry_after = None
        try:
            data = json.loads(e.read().decode())
            params = data.get("parameters") or {}
            retry_after = params.get("retry_after")
            if params.get("migrate_to_chat_id"):
                return False, None, f"chat_migrated:{params['migrate_to_chat_id']}", None
            desc = data.get("description", str(e))
        except Exception:  # noqa: BLE001
            desc = str(e)
        return False, None, redact(f"HTTP {e.code}: {desc}"), retry_after
    except Exception as exc:  # noqa: BLE001
        return False, None, redact(exc), None


class OutboxSender(threading.Thread):
    """Delivers outbox events without ever blocking the monitor loop.

    Telegram cannot guarantee exactly-once delivery; unique event IDs,
    persisted state and expiry checks minimise loss and duplication.
    """

    def __init__(self, monitor: Monitor, send_fn=None):
        super().__init__(daemon=True, name="outbox-sender")
        self.monitor = monitor
        self.cfg = monitor.cfg
        self.send_fn = send_fn or telegram_send_once
        self.stop_event = threading.Event()
        self._last_send_at = 0.0
        self._send_times: deque[float] = deque()

    def stop(self):
        self.stop_event.set()

    def run(self):
        while not self.stop_event.is_set():
            try:
                did = self.pump_once()
            except Exception:  # noqa: BLE001
                log.exception("outbox sender error")
                did = False
            self.stop_event.wait(0.5 if did else 2.0)

    def pump_once(self, now: datetime | None = None) -> bool:
        now = now or self.monitor.clock()
        if not effective_notify(self.cfg) or self.cfg.get("shadow_mode"):
            return False  # never send legacy formal outbox while disabled
        self.monitor.sender_last_pump_at = now
        # Reclaim rows stuck in 'sending' (crash after Telegram received
        # the message but before we recorded it): delivery is uncertain,
        # so retry with the same event_id rather than losing the alert.
        c = self.monitor._db()
        try:
            reclaim_before = (now - timedelta(seconds=int(self.cfg.get(
                "outbox_sending_reclaim_seconds", 120)))).isoformat()
            # While status='sending', next_retry_at holds the claim
            # timestamp (set at claim time below); reclaim by claim age,
            # not created age, so a just-claimed old event is not resent
            # by a concurrent/restarted pump. Legacy rows fall back to
            # created_at via COALESCE.
            c.execute(
                "UPDATE outbox SET status='pending',"
                "delivery_state='uncertain',next_retry_at=?,"
                "last_error='reclaimed from sending (delivery uncertain)' "
                "WHERE status='sending' "
                "AND COALESCE(next_retry_at, created_at)<?",
                (now.isoformat(), reclaim_before))
            c.commit()
        finally:
            c.close()
        c = self.monitor._db()
        try:
            rows = c.execute(
                "SELECT * FROM outbox WHERE status='pending' "
                "AND (next_retry_at IS NULL OR next_retry_at<=?) "
                "ORDER BY CASE severity WHEN 'urgent' THEN 0 ELSE 1 END, created_at "
                "LIMIT 50", (now.isoformat(),)).fetchall()
        finally:
            c.close()
        if not rows:
            return False
        # Expire stale market events instead of sending meaningless alerts.
        live_rows = []
        c = self.monitor._db()
        try:
            for r in rows:
                cross_day = (r["event_type"] in (
                    "first_breach", "urgent_upgrade", "expansion",
                    "direction_reversal", "delivery_recovery", "recovery")
                    and r["trading_date"] != now.strftime("%Y-%m-%d"))
                if cross_day or (r["expires_at"]
                                 and now.isoformat() > r["expires_at"]):
                    c.execute("UPDATE outbox SET status='expired',"
                              "delivery_state='expired' WHERE event_id=?",
                              (r["event_id"],))
                else:
                    live_rows.append(r)
            c.commit()
        finally:
            c.close()
        if not live_rows:
            return True
        # Merge bursts of market alerts into one message (urgent first).
        market = [r for r in live_rows if r["event_type"] in (
            "first_breach", "urgent_upgrade", "expansion", "direction_reversal")]
        if len(market) > int(self.cfg["telegram_merge_threshold"]):
            batch = market
            header = f"📊 ETF 折溢價警報（合併 {len(batch)} 檔，緊急優先）\n\n"
            text = header + "\n\n---\n\n".join(r["payload_text"] for r in batch)
            if len(text) > 3900:
                text = text[:3900] + "\n…（其餘請看儀表板）"
        else:
            batch = [live_rows[0]]
            text = batch[0]["payload_text"]
        max_chars = int(self.cfg.get("telegram_message_max_chars", 3900))
        if len(text) > max_chars:
            text = text[:max_chars] + "\n…（截斷，其餘請看儀表板）"
        # Respect Telegram group rate limits (interval + per-minute cap).
        wait = self.cfg["telegram_min_send_interval_seconds"] - (
            time.monotonic() - self._last_send_at)
        if wait > 0:
            time.sleep(wait)
        now_m = time.monotonic()
        while self._send_times and now_m - self._send_times[0] >= 60:
            self._send_times.popleft()
        if len(self._send_times) >= int(self.cfg.get(
                "telegram_max_per_minute", 15)):
            return False  # leave pending; next pump after the window
        c = self.monitor._db()
        try:
            claimed = []
            for r in batch:
                cur = c.execute(
                    "UPDATE outbox SET status='sending',attempts=attempts+1,"
                    "delivery_state='sending',next_retry_at=? "
                    "WHERE event_id=? AND status='pending'",
                    (now.isoformat(), r["event_id"]))
                if cur.rowcount:
                    claimed.append(r)
            c.commit()
            batch = claimed
            if not batch:
                return True
        finally:
            c.close()
        ok, message_id, error, retry_after = self.send_fn(text)
        self._last_send_at = time.monotonic()
        self._send_times.append(self._last_send_at)
        error = redact(error) if error else error
        # Group migration: record the new chat id and retry once via meta.
        if error and error.startswith("chat_migrated:"):
            new_chat = error.split(":", 1)[1]
            c = self.monitor._db()
            try:
                c.execute("INSERT INTO meta(key,value) VALUES"
                          "('telegram_chat_id_override',?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (new_chat,))
                c.commit()
            finally:
                c.close()
            if self.send_fn is telegram_send_once:
                ok, message_id, error, retry_after = telegram_send_once(
                    text, chat_override=new_chat)
                error = redact(error) if error else error
        c = self.monitor._db()
        try:
            for r in batch:
                if ok:
                    c.execute(
                        "UPDATE outbox SET status='sent', sent_at=?, "
                        "telegram_message_id=?, last_error=NULL,"
                        "delivery_state='delivered' WHERE event_id=?",
                        (now.isoformat(), message_id, r["event_id"]))
                else:
                    attempts = int(r["attempts"] or 0) + 1
                    permanent = bool(error) and any(
                        f"HTTP {code}" in error for code in (401, 403, 404))
                    if permanent or attempts >= int(
                            self.cfg["outbox_max_attempts"]):
                        c.execute(
                            "UPDATE outbox SET status='failed', last_error=?,"
                            "delivery_state='failed' WHERE event_id=?",
                            (error, r["event_id"]))
                    else:
                        delay = retry_after if retry_after else min(
                            300, 5 * (2 ** (attempts - 1)))
                        c.execute(
                            "UPDATE outbox SET status='pending', last_error=?,"
                            "delivery_state='pending',"
                            "next_retry_at=? WHERE event_id=?",
                            (error, (now + timedelta(seconds=delay)).isoformat(),
                             r["event_id"]))
            c.commit()
        finally:
            c.close()
        return True


# ---------- dashboard ----------
DASH_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETF 折溢價監控 v2.1</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;background:#0b0f14;color:#e6edf3;font-family:-apple-system,"Noto Sans TC",sans-serif}
header{padding:14px 16px;border-bottom:1px solid #222;position:sticky;top:0;background:#0b0f14}
h1{font-size:18px;margin:0}.sub{color:#8b98a5;font-size:12px;margin-top:4px}
.cards{display:flex;gap:8px;flex-wrap:wrap;padding:12px 16px}
.card{flex:1;min-width:105px;background:#161b22;border:1px solid #222;border-radius:10px;padding:10px}
.card b{font-size:19px;display:block}.card span{color:#8b98a5;font-size:12px}
.controls{padding:0 16px 12px;display:flex;gap:8px;flex-wrap:wrap}
input,select{flex:1;min-width:140px;background:#161b22;border:1px solid #333;color:#e6edf3;border-radius:8px;padding:9px}
button{background:#1f6feb;color:#fff;border:0;border-radius:8px;padding:9px 14px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:9px 8px;border-bottom:1px solid #1c2128;text-align:right;white-space:nowrap}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
.prem{color:#ff7b72;font-weight:700}.disc{color:#58a6ff;font-weight:700}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;background:#161b22;border:1px solid #333}
.warn{color:#f0883e}.ok{color:#3fb950}.bad{color:#ff7b72}
a{color:#58a6ff}.wrap{padding:0 8px 40px;overflow-x:auto}
canvas{width:100%;height:180px;background:#161b22;border-radius:10px}
section{padding:0 16px 16px}
</style></head><body>
<header><h1>台股 ETF 折溢價監控 v2.1</h1><div class="sub" id="meta">載入中…</div></header>
<div class="cards" id="cards"></div>
<div class="controls">
<input id="q" placeholder="搜尋代號或名稱，例如 0050 / 台灣50">
<select id="sort"><option value="abs">依 |折溢價| 排序</option>
<option value="code">依代號排序</option><option value="pd">依折溢價排序</option></select>
<button id="prev">上一頁</button><button id="next">下一頁</button>
<button id="refresh">更新</button></div>
<section><canvas id="chart"></canvas><div class="sub">點一列看該檔當日有效折溢價走勢（stale/anomaly/missing 不繪入）</div></section>
<div class="wrap"><table><thead><tr><th>代號</th><th>名稱</th><th>成交價</th><th>預估淨值</th><th>折溢價</th><th>狀態</th><th>驗證</th><th>資料時間</th></tr></thead><tbody id="rows"></tbody></table></div>
<section><div class="sub" id="blind"></div>
<div class="sub">折溢價=(成交價/預估淨值-1)×100%。突破 ±3% 須經當日成交價驗證才告警；
未成交/未驗證/過期/異常一律不告警，並在此顯示為監控盲區。僅供參考，不下單。</div></section>
<script>
const PAGE=100; let data=null, page=0;
function esc(s){const d=document.createElement('div');d.textContent=String(s??'');return d.innerHTML;}
function token(){return sessionStorage.getItem('dash_token')||'';}
async function api(path){
  let r=await fetch(path,{headers:token()?{'Authorization':'Bearer '+token()}:{}});
  if(r.status===401){
    const t=prompt('請輸入儀表板 Token（DASHBOARD_TOKEN）');
    if(t){sessionStorage.setItem('dash_token',t);
      r=await fetch(path,{headers:{'Authorization':'Bearer '+t}});}
  }
  if(!r.ok) throw new Error('HTTP '+r.status);
  return r.json();
}
function card(v,label,cls){return `<div class="card"><b class="${cls||''}">${esc(v)}</b><span>${esc(label)}</span></div>`;}
async function load(){
  try{ data=await api('/api/latest'); }catch(e){
    document.getElementById('meta').textContent='載入失敗：'+e.message; return; }
  const age=data.last_fetch_ok_at?Math.max(0,Math.round((Date.now()-new Date(data.last_fetch_ok_at))/1000)):null;
  document.getElementById('meta').textContent=
    `時段：${data.session||''} · 來源狀態：${data.source_state||''} · 最後成功抓取：${data.last_fetch_ok_at||'無'}（${age??'未知'} 秒前） · 版本 ${data.version||''}`+
    (data.live_fetch_enabled?'':' · ⚠️ 正式行情抓取未啟用（待資料來源授權）');
  const c=data.status_counts||{};
  document.getElementById('cards').innerHTML=
    card(`${data.valid??0}/${data.expected??data.total??0}`,'有效 / 預期檔數')+
    card((data.coverage_pct??'–')+'%','資料覆蓋率',(data.coverage_pct<98)?'warn':'ok')+
    card((data.verify_coverage_pct??'–')+'%','價格驗證覆蓋率',(data.verify_coverage_pct<90)?'warn':'')+
    card(data.premium_breach_count??0,'溢價突破','bad')+
    card(data.discount_breach_count??0,'折價突破')+
    card(data.urgent_count??0,'urgent','bad')+
    card(data.day_max_premium?data.day_max_premium.code+' '+data.day_max_premium.pd.toFixed(4)+'%':'–','當日最高溢價')+
    card(data.day_min_discount?data.day_min_discount.code+' '+data.day_min_discount.pd.toFixed(2)+'%':'–','當日最低折價')+
    card(data.outbox_pending??0,'待發通知',(data.outbox_pending>0)?'warn':'ok')+
    card(data.telegram_configured?'已設定':'未設定','Telegram',data.telegram_configured?'ok':'warn');
  document.getElementById('blind').textContent=
    `監控盲區：未成交 ${c.no_trade||0} · 未驗證 ${c.unverified||0} · 缺失 ${c.missing||0} · 異常 ${c.anomaly||0} · 過期 ${c.stale||0} · 延遲 ${c.delayed||0}`+
    (data.plan?` · 輪替驗證掃描週期約 ${data.plan.rotation_scan_minutes} 分鐘`:'');
  render();
}
function render(){
  const q=(document.getElementById('q').value||'').trim();
  const sort=document.getElementById('sort').value;
  let list=(data.etfs||[]).filter(e=>!q||e.code.includes(q)||(e.name||'').includes(q));
  if(sort==='code') list.sort((a,b)=>a.code.localeCompare(b.code));
  else if(sort==='pd') list.sort((a,b)=>(b.premium_discount_pct??-999)-(a.premium_discount_pct??-999));
  else list.sort((a,b)=>Math.abs(b.premium_discount_pct||0)-Math.abs(a.premium_discount_pct||0));
  const pages=Math.max(1,Math.ceil(list.length/PAGE));
  page=Math.min(page,pages-1);
  const slice=list.slice(page*PAGE,(page+1)*PAGE);
  document.getElementById('rows').innerHTML=slice.map(e=>{
    const pd=e.premium_discount_pct; const cls=(pd??0)>=0?'prem':'disc';
    const stCls=e.status==='ok'?'ok':(e.status==='delayed'||e.status==='unverified')?'warn':'bad';
    return `<tr data-code="${esc(e.code)}"><td>${esc(e.code)}</td><td style="white-space:normal;min-width:130px">${esc(e.name)}</td><td>${e.market_price??''}</td><td>${e.estimated_nav??''}</td><td class="${cls}">${pd==null?'N/A':pd.toFixed(2)+'%'}</td><td><span class="badge ${stCls}">${esc(e.status)}</span></td><td>${e.verified?'已驗證':'未驗證'}</td><td>${esc((e.data_time_iso||'').slice(11,19))}</td></tr>`}).join('')
    +`<tr><td colspan="8" style="text-align:center;color:#8b98a5">第 ${page+1}/${pages} 頁 · 共 ${list.length} 檔</td></tr>`;
  document.querySelectorAll('#rows tr[data-code]').forEach(tr=>{
    tr.addEventListener('click',()=>chart(tr.dataset.code));});
}
async function chart(code){
  const h=await api('/api/history?code='+encodeURIComponent(code));
  const cv=document.getElementById('chart'), ctx=cv.getContext('2d');
  cv.width=cv.clientWidth*2; cv.height=360;
  ctx.clearRect(0,0,cv.width,cv.height);
  const pts=h.points||[];
  ctx.fillStyle='#8b98a5'; ctx.font='26px sans-serif';
  if(!pts.length){ctx.fillText(code+' 當日尚無有效歷史',20,60);return;}
  const vs=pts.map(p=>p.pd), mn=Math.min(...vs,0), mx=Math.max(...vs,0), rg=(mx-mn)||1;
  ctx.strokeStyle='#58a6ff'; ctx.lineWidth=2; ctx.beginPath();
  pts.forEach((p,i)=>{const x=20+i/(pts.length-1||1)*(cv.width-40),
    y=20+(1-(p.pd-mn)/rg)*300; i?ctx.lineTo(x,y):ctx.moveTo(x,y);});
  ctx.stroke();
  ctx.fillText(`${code} 有效折溢價 最高 ${mx.toFixed(2)}% / 最低 ${mn.toFixed(2)}%（${pts.length} 筆）`,20,40);
}
document.getElementById('refresh').addEventListener('click',load);
document.getElementById('prev').addEventListener('click',()=>{page=Math.max(0,page-1);render();});
document.getElementById('next').addEventListener('click',()=>{page+=1;render();});
document.getElementById('q').addEventListener('input',()=>{page=0;render();});
document.getElementById('sort').addEventListener('change',render);
load(); setInterval(load,60000);
</script></body></html>"""


def csv_safe(value) -> str:
    s = "" if value is None else str(value)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


class Handler(BaseHTTPRequestHandler):
    monitor: Monitor | None = None
    cfg: dict = DEFAULT_CONFIG
    _rate: dict[str, deque] = {}
    _rate_lock = threading.Lock()

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str))

    def _rate_limited(self) -> bool:
        ip = self.client_address[0]
        now_m = time.monotonic()
        with Handler._rate_lock:
            q = Handler._rate.setdefault(ip, deque())
            while q and now_m - q[0] >= 60:
                q.popleft()
            if len(q) >= 120:
                return True
            q.append(now_m)
            return False

    def _authorized(self) -> bool:
        token = os.environ.get("DASHBOARD_TOKEN")
        if not token:
            # No token configured: localhost only, never public.
            return self.client_address[0] in ("127.0.0.1", "::1")
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:], token)

    def do_GET(self):
        if self._rate_limited():
            self._json({"error": "rate limited"}, 429)
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        mon = Handler.monitor
        try:
            if u.path in ("/health/live",):
                self._json({"ok": True, "version": VERSION,
                            "mode": mode_of(Handler.cfg,
                                            fixture=bool(mon and mon.fixture_mode))})
            elif u.path in ("/health/ready",):
                h = mon.health()
                # Minimal public health info only.
                self._json({"ok": h["ready"], "session": h["session"],
                            "mode": h["mode"],
                            "fetch_age_seconds": h["fetch_age_seconds"],
                            "version": VERSION},
                           200 if h["ready"] else 503)
            elif u.path in ("/", "/index.html"):
                self._send(200, DASH_HTML, "text/html; charset=utf-8")
            elif not self._authorized():
                self._json({"error": "unauthorized"}, 401)
            elif u.path == "/health":
                h = mon.health()
                self._json(h, 200 if h["ok"] else 503)
            elif u.path == "/api/latest":
                snap = mon._last_snapshot
                if not snap and mon.latest_path.exists():
                    snap = json.loads(mon.latest_path.read_text())
                limit = q.get("limit", [None])[0]
                if limit is not None:
                    try:
                        offset = max(0, int(q.get("offset", ["0"])[0]))
                        lim = min(1000, max(0, int(limit)))
                    except ValueError:
                        self._json({"error": "invalid pagination"}, 400)
                        return
                    snap = {**snap, "etfs": snap.get("etfs", [])[offset:offset + lim]}
                self._json(snap)
            elif u.path == "/api/history":
                code = (q.get("code") or [""])[0]
                c = mon._db()
                try:
                    rows = c.execute(
                        "SELECT pd, fetched_at FROM ticks WHERE code=? "
                        "AND trading_date=? AND status='ok' "
                        "ORDER BY fetched_at LIMIT 1000",
                        (code, now_taipei().strftime("%Y-%m-%d"))).fetchall()
                finally:
                    c.close()
                self._json({"code": code, "points": [
                    {"pd": r[0], "at": r[1]} for r in rows if r[0] is not None]})
            elif u.path == "/api/alerts":
                c = mon._db()
                try:
                    rows = c.execute(
                        "SELECT event_id,event_type,etf_code,severity,created_at,"
                        "status,sent_at,telegram_message_id FROM outbox "
                        "ORDER BY created_at DESC LIMIT 100").fetchall()
                finally:
                    c.close()
                self._json([dict(r) for r in rows])
            elif u.path == "/api/errors":
                c = mon._db()
                try:
                    rows = c.execute(
                        "SELECT at,kind FROM errors ORDER BY id DESC LIMIT 100"
                    ).fetchall()
                finally:
                    c.close()
                # Error detail stays server-side; visitors get kinds only.
                self._json([{"at": r[0], "kind": r[1]} for r in rows])
            elif u.path == "/api/export.csv":
                snap = mon._last_snapshot
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["code", "name", "price", "nav",
                            "premium_discount_pct", "status", "verified",
                            "data_time", "source"])
                for e in snap.get("etfs", []):
                    w.writerow([csv_safe(e.get("code")), csv_safe(e.get("name")),
                                e.get("market_price"), e.get("estimated_nav"),
                                e.get("premium_discount_pct"), e.get("status"),
                                e.get("verified"), e.get("data_time_iso"),
                                csv_safe(e.get("source"))])
                self._send(200, buf.getvalue(), "text/csv; charset=utf-8")
            else:
                self._json({"error": "not found"}, 404)
        except Exception:  # noqa: BLE001
            log.exception("http error")
            self._json({"error": "internal error"}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/test-notify":
            if not Handler.cfg.get("test_notify_enabled") \
                    or not effective_notify(Handler.cfg) \
                    or Handler.cfg.get("shadow_mode"):
                self._json({"error": "test notify disabled"}, 403)
                return
            if not self._authorized():
                self._json({"error": "unauthorized"}, 401)
                return
            ok, message_id, error, _ = telegram_send_once(
                "🧪 ETF 折溢價監控測試通知\n系統運作正常。\n時間："
                + now_taipei().isoformat())
            self._json({"sent": ok, "message_id": message_id,
                        "error": None if ok else "send failed"})
        else:
            self._json({"error": "not found"}, 404)


# ---------- fixed-beat scheduler ----------
def next_beat(start_mono: float, period: float, now_mono: float) -> tuple[float, int]:
    """Next fixed beat time and how many beats were skipped.

    Beats are anchored to `start_mono`; a slow cycle skips beats instead
    of drifting or overlapping.
    """
    elapsed = now_mono - start_mono
    k = int(elapsed // period) + 1
    skipped = max(0, k - 1 - int(elapsed // period)) if elapsed >= period else 0
    # skipped = beats that fully passed while the cycle was running
    skipped = max(0, int(elapsed // period))
    return start_mono + k * period, skipped


class InstanceLock:
    """Single-instance lock for every entry point that mutates state."""

    def __init__(self, directory: Path):
        self.path = Path(directory) / "server.lock"
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "w")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            return False

    def release(self):
        if self._fh:
            try:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._fh = None


def serve(cfg: dict, host: str, port: int, monitor: Monitor | None = None):
    mon = monitor or Monitor(cfg, data_dir())
    sender = OutboxSender(mon)
    sender.start()
    stop = threading.Event()

    def _signal(signum, frame):  # noqa: ARG001
        log.info("signal %s received; shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)

    def loop():
        period = float(cfg["poll_seconds"])
        anchor = time.monotonic()
        beat = 0
        last_prune_day = None
        while not stop.is_set():
            beat_start = anchor + beat * period
            wait = beat_start - time.monotonic()
            if wait > 0:
                stop.wait(min(wait, float(cfg["heartbeat_seconds"])))
                mon.process_heartbeat_at = mon.clock()
                if time.monotonic() < beat_start:
                    continue
            try:
                now = mon.clock()
                sess = session_state(now, cfg)
                if sess in ("pre_market", "open"):
                    mon.run_cycle(now)
                elif sess == "after_market":
                    # One final close snapshot, then summary at 13:40.
                    if mon._final_snapshot_date != now.strftime("%Y-%m-%d"):
                        mon.run_cycle(now)
                        mon._final_snapshot_date = now.strftime("%Y-%m-%d")
                    mon.maybe_daily_summary(now)
                else:
                    mon.process_heartbeat_at = now
                if last_prune_day != now.date():
                    mon.prune(now)
                    mon.rotate_backups()
                    last_prune_day = now.date()
            except Exception as exc:  # noqa: BLE001 - loop must never die
                log.exception("cycle failed: %s", exc)
            # Advance to the next fixed beat; count skipped beats.
            now_mono = time.monotonic()
            elapsed_beats = int((now_mono - anchor) // period)
            if elapsed_beats > beat:
                mon.skipped_beats += elapsed_beats - beat
                log.warning("cycle overran; skipped %d beat(s)",
                            elapsed_beats - beat)
            beat = elapsed_beats + 1

    thread = threading.Thread(target=loop, daemon=True, name="monitor-loop")
    thread.start()
    Handler.monitor = mon
    Handler.cfg = cfg
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.timeout = 1.0
    log.info("dashboard on http://%s:%d (version %s)", host, port, VERSION)
    try:
        while not stop.is_set():
            srv.handle_request()
    finally:
        sender.stop()
        srv.server_close()
    return 0


# ---------- selftest (offline) ----------
def selftest() -> bool:
    cfg = dict(DEFAULT_CONFIG)
    cfg["live_fetch_enabled"] = True
    assert premium_pct(103, 100) == Decimal("3.00")
    assert premium_pct(97, 100) == Decimal("-3.00")
    assert direction_of(Decimal("3.0"), cfg) == "premium"
    assert direction_of(Decimal("-3.0"), cfg) == "discount"
    assert is_urgent(Decimal("5.0"), cfg) and is_urgent(Decimal("-5.0"), cfg)
    assert premium_pct(100, 0) is None and premium_pct(None, 100) is None
    assert dec("NaN") is None and dec("Infinity") is None
    now = datetime(2026, 12, 11, 10, 0, tzinfo=TZ)  # Friday
    row = {"code": "00675L", "name": "x", "file_price": dec("208.6"),
           "estimated_nav": dec("191.58"), "official_pd": dec("8.88"),
           "prev_nav": None, "data_date": "20261211", "data_time": "09:59:50"}
    out = evaluate(row, cfg, now)
    assert out["status"] == "ok" and out["alert_direction"] is None, out
    # 00675L pre-open fake premium: no trade yet -> no_trade, never alerts
    checked = apply_verification([dict(out)], {"00675L": {
        "price": None, "price_kind": None, "prev_close": dec("208.6"),
        "trade_date": "20261211", "trade_time": "09:59:00"}}, cfg, now)
    assert checked[0]["status"] == "no_trade"
    assert checked[0]["alert_direction"] is None
    # live price confirms real premium is small
    checked = apply_verification([dict(out)], {"00675L": {
        "price": dec("192.29"), "price_kind": "latest",
        "prev_close": dec("208.6"), "trade_date": "20261211",
        "trade_time": "09:59:55"}}, cfg, now)
    assert checked[0]["verified"] and checked[0]["alert_direction"] is None
    # partial failure: missing code -> unverified (no 09:15 fail-open)
    late = datetime(2026, 12, 11, 11, 0, tzinfo=TZ)
    out2 = evaluate({**row, "data_time": "10:59:50"}, cfg, late)
    checked = apply_verification([dict(out2)], {}, cfg, late)
    assert checked[0]["status"] == "unverified"
    # official g missing -> unverified, not silent pass
    out3 = evaluate({**row, "official_pd": None}, cfg, now)
    assert out3["status"] == "unverified"
    # future timestamp -> anomaly
    out4 = evaluate({**row, "data_time": "10:05:00"}, cfg, now)
    assert out4["status"] == "anomaly"
    # 2026-12-25 holiday, weekend closed
    assert not is_trading_day(date(2026, 12, 25), cfg)
    assert session_state(datetime(2026, 12, 12, 10, 0, tzinfo=TZ), cfg) == "closed_day"
    # fixed-beat math: no drift, skips counted
    nxt, skipped = next_beat(1000.0, 60.0, 1000.0 + 130.0)
    assert nxt == 1000.0 + 180.0 and skipped == 2, (nxt, skipped)
    print("selftest OK")
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--shadow", action="store_true",
                    help="shadow mode: compute events, never touch formal state")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--backup", action="store_true")
    ap.add_argument("--integrity-check", action="store_true")
    ap.add_argument("--version", action="store_true")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-notify", action="store_true",
                    help="compat: run as shadow (formal state untouched)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    cfg = load_config()
    if args.version:
        print(VERSION)
        return 0
    if args.selftest:
        return 0 if selftest() else 1
    directory = data_dir()
    if args.integrity_check:
        result = integrity_check(directory / "monitor.db")
        print(result)
        return 0 if result == "ok" else 1
    # Every mutating entry point takes the same single-instance lock.
    lock = InstanceLock(directory)
    if not lock.acquire():
        print("another monitor instance is already running; exiting")
        return 2
    try:
        if args.backup:
            dest = backup_db(directory / "monitor.db",
                             directory / "backups")
            print(f"backup written: {dest}")
            return 0
        if args.shadow:
            cfg["shadow_mode"] = True
        mon = Monitor(cfg, directory)
        if args.once:
            shadow = args.shadow or args.no_notify
            r = mon.run_cycle(shadow=shadow)
            print(f"OK fetched_at={r.get('fetched_at')} session={r.get('session')} "
                  f"total={r.get('total')} valid={r.get('valid')} "
                  f"verified={r.get('verified')} events={len(r.get('events') or [])} "
                  f"errors={r.get('errors')}")
            return 0 if r.get("ok") else 1
        return serve(cfg, args.host or cfg["host"],
                     args.port or cfg["port"], monitor=mon)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
