#!/usr/bin/env python3
"""Taiwan ETF intraday premium/discount monitor — v2 persistent service.

Single-file, stdlib-only service (no pip install needed):
  * poll loop: every POLL_SECONDS (default 20s) in session 08:50-13:30 Asia/Taipei,
    60s outside session; sleeps on holidays/weekends.
  * data: TWSE official https://mis.twse.com.tw/stock/data/all_etf.txt
    (market price e, estimated NAV / indicator value f, official % g).
    Formula: (price / nav - 1) * 100. Cross-checked vs official g within
    0.05pp; mismatch -> anomaly, no alert. Stale (>10 min in session) -> no alert.
    There is NO second official iNAV source with the same coverage: the
    fallback is retry + last-good snapshot clearly marked STALE, never a
    fabricated NAV. Price-only sources cannot produce a premium/discount.
  * live price check: before 09:00 the all_etf.txt "market price" is still
    yesterday's close, so a pre-market premium computed from it is fake.
    Any breach candidate is therefore re-checked against TWSE real-time
    quotes (mis.twse.com.tw getStockInfo.jsp, z = latest trade price):
    no trade yet -> status no_trade, recorded but never alerted; a live
    price that differs replaces the file price and the premium is
    recomputed (official-g cross-check is skipped then, because g tracks
    the file price, not the live price).
  * storage: SQLite (ticks, alerts, errors, heartbeats, daily stats).
    Ticks retained 30 days, daily aggregates kept.
  * notify: Telegram Bot API, retry x3 with backoff, per-code+direction lock,
    re-alert only on +1pp expansion after COOLDOWN_SECONDS (default 1800s),
    recovery notice when back inside thresholds. Daily open/close summaries.
  * dashboard: http://host:PORT/ — dark financial style, mobile friendly,
    auto-refresh, search, ranking, history chart (canvas), CSV export,
    /health, /api/latest, /api/history?code=, /api/alerts, /api/errors.
  * safety: single-instance file lock, heartbeat.json every cycle,
    all secrets from env only (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
    DASHBOARD_TOKEN optional). Never trades.

Usage:
  python3 v2/server.py --once            # one cycle (cron / Actions friendly)
  python3 v2/server.py --serve           # poll loop + dashboard (default)
  python3 v2/server.py --serve --port 8765 --host 127.0.0.1
  python3 v2/server.py --test-notify     # send one test Telegram message
  python3 v2/server.py --selftest        # offline logic tests, no network
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import io
import json
import logging
import os
import random
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("ETF_DATA_DIR") or (ROOT / "data-v2"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "monitor.db"
HEARTBEAT_PATH = DATA_DIR / "heartbeat.json"
LATEST_PATH = DATA_DIR / "latest.json"
CONFIG_PATH = Path(os.environ.get("ETF_CONFIG") or (ROOT / "v2" / "config.json"))

TWSE_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
TWSE_QUOTE_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
TWSE_HOLIDAY_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidayList"
TWSE_PAGE = "https://mis.twse.com.tw/stock/various-areas/etf-price/indicator-disclosure-etf?lang=zhHant"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; taiwan-etf-premium-monitor-v2/2.0)",
    "Accept": "application/json,text/plain,*/*",
    "Referer": TWSE_PAGE,
}
# Fallback holidays actually verified in v1 (2026). 2027: only 2027-01-01 is
# certain here; the live TWSE holiday API is primary for 2027+. If that API
# fails, weekdays are treated as trading days (fail-open, logged).
FALLBACK_HOLIDAYS = {
    "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-27", "2026-04-03", "2026-04-06",
    "2026-05-01", "2026-06-19", "2026-09-25", "2026-10-09", "2026-10-12",
    # 2027 (TWSE 116年開休市公告, verified 2026-12-10 via TWSE announcement
    # summaries; 2/2-2/3 are settlement-only, no trading):
    "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05",
    "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09", "2027-02-10",
    "2027-03-01", "2027-04-05", "2027-04-06", "2027-04-30", "2027-06-09",
    "2027-09-15", "2027-09-28", "2027-10-11", "2027-10-25", "2027-12-24",
    "2027-12-31",
}
DEFAULT_CONFIG = {
    "premium_threshold": 3.0, "discount_threshold": -3.0,
    "data_max_age_minutes": 10, "cross_check_tolerance_pp": 0.05,
    "poll_seconds": 20, "idle_poll_seconds": 60,
    "cooldown_seconds": 1800, "expansion_pp": 1.0,
    "urgent_threshold": 5.0, "watchlist": None, "port": 8765,
    "live_price_check": True, "live_price_batch": 20,
}
log = logging.getLogger("etf-v2")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            log.warning("config unreadable, using defaults: %s", exc)
    for k, env in (("premium_threshold", "PREMIUM_THRESHOLD"),
                   ("discount_threshold", "DISCOUNT_THRESHOLD")):
        if os.environ.get(env):
            try:
                cfg[k] = float(os.environ[env])
            except ValueError:
                pass
    return cfg


def now_taipei() -> datetime:
    return datetime.now(TZ)


# ---------- market calendar ----------
_holiday_cache: dict[int, set[date]] = {}


def fetch_holidays(year: int) -> set[date]:
    if year in _holiday_cache:
        return _holiday_cache[year]
    out: set[date] = set()
    try:
        req = urllib.request.Request(
            f"{TWSE_HOLIDAY_URL}?response=json&queryYear={year}",
            headers={"User-Agent": "taiwan-etf-premium-monitor-v2/2.0"}, method="GET")
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.loads(r.read().decode("utf-8"))
        rows = payload.get("data") or []
        for row in rows:
            if isinstance(row, (list, tuple)) and row:
                try:
                    out.add(datetime.strptime(str(row[0]).strip(), "%Y%m%d").date())
                except ValueError:
                    pass
    except Exception as exc:
        log.warning("TWSE holiday API failed for %s: %s (using fallback)", year, exc)
    for s in FALLBACK_HOLIDAYS:
        try:
            d = datetime.strptime(s, "%Y-%m-%d").date()
            if d.year == year:
                out.add(d)
        except ValueError:
            pass
    _holiday_cache[year] = out
    return out


def is_trading_day(d: date | None = None) -> bool:
    d = d or now_taipei().date()
    return d.weekday() < 5 and d not in fetch_holidays(d.year)


def session_state(when: datetime | None = None) -> str:
    when = when or now_taipei()
    if not is_trading_day(when.date()):
        return "closed_day"
    t = when.time()
    if t < dtime(8, 50):
        return "before_watch"
    if t < dtime(9, 0):
        return "pre_market"
    if t <= dtime(13, 30):
        return "open"
    return "after_market"


# ---------- TWSE fetch ----------
def _f(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "N/A", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fetch_twse(attempts: int = 4, timeout: int = 15) -> dict:
    last: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            url = f"{TWSE_URL}?_={int(time.time()*1000)}"
            req = urllib.request.Request(url, headers=HEADERS, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if r.status not in (200,):
                    raise urllib.error.HTTPError(url, r.status, "bad status", None, None)
                data = json.loads(r.read().decode("utf-8"))
            if not isinstance(data, dict) or "a1" not in data:
                raise ValueError("unexpected all_etf.txt structure")
            return data
        except Exception as exc:  # noqa: BLE001 - retryable by design
            last = exc
            if i == attempts:
                break
            delay = min(8, 2 ** (i - 1)) + random.uniform(0, 0.5)
            log.warning("TWSE fetch attempt %d/%d failed: %s; retry in %.1fs", i, attempts, exc, delay)
            time.sleep(delay)
    raise RuntimeError(f"TWSE fetch failed after {attempts} attempts") from last


def parse_rows(payload: dict) -> list[dict]:
    rows, seen = [], set()
    for block in payload.get("a1") or []:
        for row in (block.get("msgArray") or []):
            code = str(row.get("a") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            rows.append({
                "code": code, "name": str(row.get("b") or "").strip(),
                "market_price": _f(row.get("e")), "estimated_nav": _f(row.get("f")),
                "official_pd": _f(row.get("g")), "prev_nav": _f(row.get("h")),
                "data_date": str(row.get("i") or ""), "data_time": str(row.get("j") or ""),
            })
    rows.sort(key=lambda r: r["code"])
    return rows


def premium(price, nav):
    if price is None or nav is None or nav <= 0 or price <= 0:
        return None
    return (price - nav) / nav * 100.0


def parse_twse_dt(ds: str, ts: str):
    if not ds or not ts:
        return None
    for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M"):
        try:
            return datetime.strptime(f"{ds} {ts}", fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def evaluate(row: dict, cfg: dict, now: datetime) -> dict:
    calc = premium(row["market_price"], row["estimated_nav"])
    off = row["official_pd"]
    dt = parse_twse_dt(row["data_date"], row["data_time"])
    max_age = cfg["data_max_age_minutes"]
    if session_state(now) == "pre_market":
        max_age = max(max_age, 18 * 60)
    stale = True if dt is None else (now - dt) > timedelta(minutes=max_age)
    status, issues = "ok", []
    if row["market_price"] is None:
        status, issues = "missing", ["缺市價"]
    elif row["estimated_nav"] is None:
        status, issues = "missing", ["缺預估淨值"]
    elif calc is None:
        status, issues = "invalid", ["市價/淨值<=0"]
    elif off is not None and abs(calc - off) > cfg["cross_check_tolerance_pp"]:
        status, issues = "anomaly", [f"交叉驗證誤差 {abs(calc-off):.4f}pp"]
    elif stale:
        status, issues = "stale", [f"資料超過 {max_age} 分鐘"]
    direction = None
    if status == "ok" and calc is not None:
        if calc >= cfg["premium_threshold"]:
            direction = "premium"
        elif calc <= cfg["discount_threshold"]:
            direction = "discount"
    return {**row, "premium_discount_pct": None if calc is None else round(calc, 4),
            "data_time_iso": dt.isoformat() if dt else None, "is_stale": stale,
            "status": status, "issues": issues, "alert_direction": direction,
            "price_source": "all_etf",
            "source": "TWSE mis.twse.com.tw all_etf.txt"}


def fetch_live_prices(codes: list[str], attempts: int = 3, timeout: int = 20, batch: int = 20) -> dict:
    """Real-time trade prices from TWSE MIS getStockInfo.jsp.

    Returns {code: {"price": float|None, "prev_close": float|None}}.
    price is the latest trade price (z); if there is no trade yet but an
    opening-auction price (o) exists, that is used instead — it is still a
    real price from today. price is None only when neither exists, which
    is exactly the pre-open case where all_etf.txt still shows yesterday's
    close. Tries tse_ then otc_ for codes not found. Batches are kept
    small (default 20): one big batch timed out at the 09:00 open.
    A total failure returns {} and the caller decides (see apply_live_prices).
    """
    out: dict[str, dict] = {}
    remaining = list(dict.fromkeys(codes))
    if not remaining:
        return out
    for prefix in ("tse", "otc"):
        if not remaining:
            break
        for i in range(0, len(remaining), batch):
            chunk = remaining[i:i + batch]
            ex_ch = "|".join(f"{prefix}_{c}.tw" for c in chunk)
            url = f"{TWSE_QUOTE_URL}?ex_ch={urllib.parse.quote(ex_ch, safe='|._')}&json=1&delay=0"
            for attempt in range(1, attempts + 1):
                try:
                    req = urllib.request.Request(url, headers=HEADERS, method="GET")
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        data = json.loads(r.read().decode("utf-8"))
                    for m in data.get("msgArray") or []:
                        code = str(m.get("c") or "").strip()
                        if code:
                            price = _f(m.get("z"))
                            if price is None:
                                price = _f(m.get("o"))
                            out[code] = {"price": price, "prev_close": _f(m.get("y"))}
                    break
                except Exception as exc:  # noqa: BLE001
                    log.warning("live quote %s attempt %d failed: %s", prefix, attempt, exc)
                    if attempt < attempts:
                        time.sleep(1)
        found = set(out)
        remaining = [c for c in remaining if c not in found]
    return out


def recheck_with_live(row: dict, live: dict | None, cfg: dict) -> dict:
    """Pure re-check of one breach candidate against a live trade price."""
    if live is None:
        # Quote endpoint gave nothing for this code: keep the file price,
        # do not invent a verdict.
        return row
    price = live.get("price")
    if price is None:
        # No trade yet today: the file price is yesterday's close, so any
        # premium computed from it is not tradable. Record, never alert.
        return {**row, "status": "no_trade", "issues": ["尚未成交（無即時成交價）"],
                "alert_direction": None}
    if row["market_price"] is not None and abs(price - row["market_price"]) < 1e-9:
        return {**row, "price_source": "live_quote"}
    calc = premium(price, row["estimated_nav"])
    if calc is None:
        return {**row, "status": "invalid", "issues": ["即時市價/淨值<=0"],
                "alert_direction": None}
    direction = None
    if calc >= cfg["premium_threshold"]:
        direction = "premium"
    elif calc <= cfg["discount_threshold"]:
        direction = "discount"
    # Official g tracks the all_etf.txt file price, not the live price, so
    # the g cross-check no longer applies once the price is replaced.
    return {**row, "market_price": price,
            "premium_discount_pct": round(calc, 4),
            "status": "ok", "issues": [], "alert_direction": direction,
            "price_source": "live_quote"}


def apply_live_prices(evaluated: list[dict], cfg: dict, now: datetime | None = None, fetcher=None) -> list[dict]:
    """Re-check breach candidates against real-time quotes.

    Only candidates are checked (load control); non-breach rows use the
    all_etf.txt price, which is a live trade price during the session.
    If the quote endpoint fails completely, pre-market and the first 15
    minutes after the open are fail-closed: candidates are marked
    "unverified" and do not alert, because the file price there is still
    yesterday's close. After 09:15 the file price is a live trade price
    for anything that trades, so unverified rows keep their alert.
    """
    if not cfg.get("live_price_check", True):
        return evaluated
    cands = [r for r in evaluated if r["status"] == "ok" and r["alert_direction"]]
    if not cands:
        return evaluated
    try:
        live = (fetcher or (lambda codes: fetch_live_prices(codes, batch=cfg.get("live_price_batch", 20))))([r["code"] for r in cands])
    except Exception as exc:  # noqa: BLE001
        log.warning("live price check unavailable, keeping file prices: %s", exc)
        live = {}
    if not live:
        when = now or now_taipei()
        sess = session_state(when)
        early = sess == "pre_market" or (sess == "open" and when.time() < dtime(9, 15))
        if early:
            log.warning("live price check returned no data in %s; suppressing %d unverified breach(es)", sess, len(cands))
            by_code = {r["code"]: r for r in evaluated}
            for r in cands:
                by_code[r["code"]] = {**r, "status": "unverified",
                                      "issues": ["即時報價無法對照，暫不告警"],
                                      "alert_direction": None}
            return [by_code[r["code"]] for r in evaluated]
        log.warning("live price check returned no data after 09:15, keeping file prices")
        return evaluated
    by_code = {r["code"]: r for r in evaluated}
    for r in cands:
        by_code[r["code"]] = recheck_with_live(r, live.get(r["code"]), cfg)
    return [by_code[r["code"]] for r in evaluated]


# ---------- storage ----------
def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS ticks(
      id INTEGER PRIMARY KEY, code TEXT, name TEXT, price REAL, nav REAL,
      pd REAL, status TEXT, data_time TEXT, fetched_at TEXT);
    CREATE INDEX IF NOT EXISTS idx_ticks_code_time ON ticks(code, fetched_at);
    CREATE TABLE IF NOT EXISTS alerts(
      id INTEGER PRIMARY KEY, code TEXT, name TEXT, direction TEXT,
      rate REAL, price REAL, nav REAL, data_time TEXT, notified_at TEXT,
      kind TEXT, message TEXT);
    CREATE TABLE IF NOT EXISTS errors(
      id INTEGER PRIMARY KEY, at TEXT, kind TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS heartbeats(
      id INTEGER PRIMARY KEY, at TEXT, session TEXT, total INT, valid INT,
      notified INT, source TEXT, latency_ms INT);
    CREATE TABLE IF NOT EXISTS locks(
      code TEXT, direction TEXT, rate REAL, notified_at TEXT,
      last_expand_at TEXT, PRIMARY KEY(code, direction));
    CREATE TABLE IF NOT EXISTS daily_stats(
      date TEXT, code TEXT, max_pd REAL, min_pd REAL, alerts INT,
      PRIMARY KEY(date, code));
    """)
    c.commit()
    return c


def log_error(kind: str, detail: str):
    try:
        c = db()
        c.execute("INSERT INTO errors(at,kind,detail) VALUES(?,?,?)",
                  (now_taipei().isoformat(), kind, detail[:2000]))
        c.execute("DELETE FROM errors WHERE id NOT IN (SELECT id FROM errors ORDER BY id DESC LIMIT 500)")
        c.commit(); c.close()
    except Exception:
        log.exception("log_error failed")


def prune():
    try:
        c = db()
        cutoff = (now_taipei() - timedelta(days=30)).isoformat()
        c.execute("DELETE FROM ticks WHERE fetched_at < ?", (cutoff,))
        c.execute("DELETE FROM heartbeats WHERE at < ?", (cutoff,))
        c.commit(); c.close()
    except Exception:
        log.exception("prune failed")


# ---------- Telegram ----------
def telegram_send(text: str, retries: int = 3) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        log.warning("Telegram credentials missing; notification skipped (not an error in data path)")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
    for i in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                if json.loads(r.read().decode()).get("ok"):
                    return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram send attempt %d/%d failed: %s", i, retries, exc)
            time.sleep(min(8, 2 ** (i - 1)))
    return False


def alert_text(row: dict, kind: str, dash: str) -> str:
    direction = row["alert_direction"]
    title = {"premium": "🔴 溢價警示", "discount": "🔵 折價警示"}.get(direction, "⚠️ ETF 折溢價警示")
    if kind == "recovery":
        title = "✅ 已恢復正常"
    elif kind == "expansion":
        title += "（持續擴大）"
    elif kind == "urgent":
        title = "🚨 " + title
    lines = [title, "", f"代號：{row['code']}", f"名稱：{row['name']}",
             f"市價：{row['market_price']:.4f}" if row["market_price"] is not None else "市價：N/A",
             f"預估淨值：{row['estimated_nav']:.4f}" if row["estimated_nav"] is not None else "預估淨值：N/A",
             f"折溢價：{row['premium_discount_pct']:+.2f}%" if row["premium_discount_pct"] is not None else "折溢價：N/A",
             f"資料時間：{row['data_time_iso'] or ''}",
             f"資料來源：TWSE {TWSE_PAGE}",
             f"市價來源：{'即時報價（已對照）' if row.get('price_source') == 'live_quote' else 'TWSE ETF 檔案'}",
             f"狀態：{row['status']}",
             f"儀表板：{dash}" if dash else "儀表板：未設定 DASHBOARD_URL",
             "※僅供參考，非投資建議；本系統不下單"]
    return "\n".join(lines)


# ---------- one cycle ----------
def run_cycle(cfg: dict, notify: bool = True) -> dict:
    now = now_taipei()
    sess = session_state(now)
    t0 = time.monotonic()
    result: dict = {"fetched_at": now.isoformat(), "session": sess, "ok": False,
                    "total": 0, "valid": 0, "notified": [], "errors": []}
    try:
        payload = fetch_twse()
        rows = parse_rows(payload)
    except Exception as exc:  # noqa: BLE001
        log_error("fetch", str(exc))
        result["errors"].append(str(exc))
        _heartbeat(now, sess, 0, 0, 0, "TWSE", int((time.monotonic() - t0) * 1000), ok=False)
        return result
    latency = int((time.monotonic() - t0) * 1000)
    watch = cfg.get("watchlist")
    if watch:
        rows = [r for r in rows if r["code"] in set(watch)]
    evaluated = [evaluate(r, cfg, now) for r in rows]
    evaluated = apply_live_prices(evaluated, cfg, now)
    valid = sum(1 for r in evaluated if r["status"] == "ok")
    result.update({"ok": True, "total": len(evaluated), "valid": valid,
                   "latency_ms": latency, "source": "TWSE all_etf.txt"})
    dash = os.environ.get("DASHBOARD_URL") or ""
    c = db()
    try:
        for r in evaluated:
            c.execute("INSERT INTO ticks(code,name,price,nav,pd,status,data_time,fetched_at) VALUES(?,?,?,?,?,?,?,?)",
                      (r["code"], r["name"], r["market_price"], r["estimated_nav"],
                       r["premium_discount_pct"], r["status"], r["data_time_iso"], now.isoformat()))
        # locks: recovery + cooldown/expansion + urgent escalation
        for r in evaluated:
            code, direction, pd = r["code"], r["alert_direction"], r["premium_discount_pct"]
            lock = c.execute("SELECT rate, notified_at, last_expand_at FROM locks WHERE code=? AND direction=?",
                             (code, direction or "")).fetchone() if direction else None
            if direction is None and r["status"] == "ok" and pd is not None:
                for d in ("premium", "discount"):
                    old = c.execute("SELECT rate FROM locks WHERE code=? AND direction=?", (code, d)).fetchone()
                    if old:
                        c.execute("DELETE FROM locks WHERE code=? AND direction=?", (code, d))
                        if notify:
                            msg = alert_text({**r, "alert_direction": d}, "recovery", dash)
                            if telegram_send(msg):
                                c.execute("INSERT INTO alerts(code,name,direction,rate,price,nav,data_time,notified_at,kind,message) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                          (code, r["name"], d, pd, r["market_price"], r["estimated_nav"], r["data_time_iso"], now.isoformat(), "recovery", msg))
                                result["notified"].append({"code": code, "kind": "recovery"})
                continue
            if not direction or r["status"] != "ok" or not notify:
                continue
            if not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
                continue
            kind = "urgent" if abs(pd) >= cfg["urgent_threshold"] else "alert"
            if lock is None:
                msg = alert_text(r, kind, dash)
                if telegram_send(msg):
                    c.execute("INSERT OR REPLACE INTO locks VALUES(?,?,?, ?,?)",
                              (code, direction, pd, now.isoformat(), now.isoformat()))
                    c.execute("INSERT INTO alerts(code,name,direction,rate,price,nav,data_time,notified_at,kind,message) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (code, r["name"], direction, pd, r["market_price"], r["estimated_nav"], r["data_time_iso"], now.isoformat(), kind, msg))
                    result["notified"].append({"code": code, "kind": kind, "rate": pd})
            else:
                old_rate, _, last_expand = lock
                last = datetime.fromisoformat(last_expand) if last_expand else datetime.fromisoformat(lock[1])
                expanded = abs(pd) - abs(old_rate) >= cfg["expansion_pp"]
                cooled = (now - last) >= timedelta(seconds=cfg["cooldown_seconds"])
                if expanded and cooled:
                    msg = alert_text(r, "expansion", dash)
                    if telegram_send(msg):
                        c.execute("UPDATE locks SET rate=?, last_expand_at=? WHERE code=? AND direction=?",
                                  (pd, now.isoformat(), code, direction))
                        c.execute("INSERT INTO alerts(code,name,direction,rate,price,nav,data_time,notified_at,kind,message) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                  (code, r["name"], direction, pd, r["market_price"], r["estimated_nav"], r["data_time_iso"], now.isoformat(), "expansion", msg))
                        result["notified"].append({"code": code, "kind": "expansion", "rate": pd})
        # daily stats (max/min pd per code today)
        today = now.strftime("%Y-%m-%d")
        for r in evaluated:
            if r["premium_discount_pct"] is None:
                continue
            c.execute("""INSERT INTO daily_stats(date,code,max_pd,min_pd,alerts) VALUES(?,?,?,?,?)
                         ON CONFLICT(date,code) DO UPDATE SET
                         max_pd=MAX(max_pd,excluded.max_pd), min_pd=MIN(min_pd,excluded.min_pd),
                         alerts=alerts+excluded.alerts""",
                      (today, r["code"], r["premium_discount_pct"], r["premium_discount_pct"],
                       1 if r["alert_direction"] else 0))
        c.commit()
    finally:
        c.close()
    # snapshot for dashboard / external watchdog
    snap = {**result, "thresholds": {"premium": cfg["premium_threshold"], "discount": cfg["discount_threshold"]},
            "etfs": evaluated, "disclaimer": "僅供參考，非投資建議；不下單。"}
    LATEST_PATH.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    _heartbeat(now, sess, len(evaluated), valid, len(result["notified"]), "TWSE", latency, ok=True)
    if now.hour == 13 and now.minute < 5 or sess == "after_market":
        prune()
    return result


def _heartbeat(now, sess, total, valid, notified, source, latency, ok=True):
    hb = {"at": now.isoformat(), "session": sess, "total": total, "valid": valid,
          "notified": notified, "source": source, "latency_ms": latency, "ok": ok,
          "pid": os.getpid()}
    HEARTBEAT_PATH.write_text(json.dumps(hb, ensure_ascii=False), encoding="utf-8")
    try:
        c = db()
        c.execute("INSERT INTO heartbeats(at,session,total,valid,notified,source,latency_ms) VALUES(?,?,?,?,?,?,?)",
                  (hb["at"], sess, total, valid, notified, source, latency))
        c.commit(); c.close()
    except Exception:
        pass


# ---------- dashboard ----------
DASH_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETF 折溢價監控</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;background:#0b0f14;color:#e6edf3;font-family:-apple-system,"Noto Sans TC",sans-serif}
header{padding:14px 16px;border-bottom:1px solid #222;position:sticky;top:0;background:#0b0f14}
h1{font-size:18px;margin:0}.sub{color:#8b98a5;font-size:12px;margin-top:4px}
.cards{display:flex;gap:8px;flex-wrap:wrap;padding:12px 16px}
.card{flex:1;min-width:110px;background:#161b22;border:1px solid #222;border-radius:10px;padding:10px}
.card b{font-size:20px;display:block}.card span{color:#8b98a5;font-size:12px}
.controls{padding:0 16px 12px;display:flex;gap:8px}
input{flex:1;background:#161b22;border:1px solid #333;color:#e6edf3;border-radius:8px;padding:9px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:9px 8px;border-bottom:1px solid #1c2128;text-align:right;white-space:nowrap}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
.prem{color:#ff7b72;font-weight:700}.disc{color:#58a6ff;font-weight:700}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;background:#161b22;border:1px solid #333}
.stale{color:#f0883e}.ok{color:#3fb950}
a{color:#58a6ff}.wrap{padding:0 8px 40px;overflow-x:auto}
canvas{width:100%;height:180px;background:#161b22;border-radius:10px}
section{padding:0 16px 16px}
</style></head><body>
<header><h1>台股 ETF 折溢價監控</h1><div class="sub" id="meta">載入中…</div></header>
<div class="cards">
<div class="card"><b id="c-total">–</b><span>檔數</span></div>
<div class="card"><b id="c-valid">–</b><span>有效 / 過期</span></div>
<div class="card"><b id="c-prem">–</b><span>溢價 ≥3%</span></div>
<div class="card"><b id="c-disc">–</b><span>折價 ≤-3%</span></div>
<div class="card"><b id="c-hb">–</b><span>心跳 / 延遲</span></div>
</div>
<div class="controls"><input id="q" placeholder="搜尋代號或名稱，例如 0050 / 台灣50"><button onclick="load()" style="background:#1f6feb;color:#fff;border:0;border-radius:8px;padding:9px 14px">更新</button></div>
<section><canvas id="chart"></canvas><div class="sub">點一列看該檔當日折溢價走勢（每 20 秒一筆，保留 30 天）</div></section>
<div class="wrap"><table><thead><tr><th>代號</th><th>名稱</th><th>市價</th><th>預估淨值</th><th>折溢價</th><th>狀態</th><th>資料時間</th></tr></thead><tbody id="rows"></tbody></table></div>
<section><a href="/api/export.csv">匯出最新快照 CSV</a> · <a href="/health">健康檢查</a> · <a href="/api/alerts">通知紀錄</a> · <a href="/api/errors">錯誤紀錄</a><div class="sub">資料來源：TWSE mis.twse.com.tw all_etf.txt（官方）。折溢價=(市價/預估淨值-1)×100%，並與官方 g 欄交叉驗證（誤差&gt;0.05pp 不告警）。突破 ±3% 者會再以 TWSE 即時報價對照市價，盤前尚未成交者不告警。過期資料不告警、不冒充即時。僅供參考，不下單。</div></section>
<script>
let data=null, sel=null;
async function load(){
  const r=await fetch('/api/latest'); data=await r.json();
  document.getElementById('meta').textContent=
    `更新：${data.fetched_at||''} · 時段：${data.session||''} · 來源：${data.source||'TWSE'} · 延遲 ${data.latency_ms??''}ms`;
  document.getElementById('c-total').textContent=data.total??'–';
  document.getElementById('c-valid').textContent=`${data.valid??'–'} / ${(data.total??0)-(data.valid??0)}`;
  const etfs=data.etfs||[];
  document.getElementById('c-prem').textContent=etfs.filter(e=>e.premium_discount_pct>=3).length;
  document.getElementById('c-disc').textContent=etfs.filter(e=>e.premium_discount_pct<=-3).length;
  document.getElementById('c-hb').textContent=data.ok?'正常':'異常';
  const q=(document.getElementById('q').value||'').trim();
  const list=etfs.filter(e=>!q||e.code.includes(q)||(e.name||'').includes(q))
    .sort((a,b)=>Math.abs(b.premium_discount_pct||0)-Math.abs(a.premium_discount_pct||0)).slice(0,200);
  document.getElementById('rows').innerHTML=list.map(e=>{
    const pd=e.premium_discount_pct; const cls=pd>=0?'prem':'disc';
    return `<tr onclick="chart('${e.code}')"><td>${e.code}</td><td style="white-space:normal;min-width:140px">${e.name||''}</td><td>${e.market_price??''}</td><td>${e.estimated_nav??''}</td><td class="${cls}">${pd==null?'N/A':pd.toFixed(2)+'%'}</td><td><span class="badge ${e.status==='ok'?'ok':'stale'}">${e.status}</span></td><td>${(e.data_time_iso||'').slice(11,19)}</td></tr>`}).join('');
}
async function chart(code){
  const r=await fetch('/api/history?code='+code); const h=await r.json();
  const cv=document.getElementById('chart'), ctx=cv.getContext('2d');
  cv.width=cv.clientWidth*2; cv.height=360;
  ctx.clearRect(0,0,cv.width,cv.height); ctx.strokeStyle='#58a6ff'; ctx.lineWidth=2; ctx.beginPath();
  const pts=h.points||[]; if(!pts.length){ctx.fillStyle='#8b98a5';ctx.font='28px sans-serif';ctx.fillText(code+' 當日尚無歷史',20,60);return;}
  const vs=pts.map(p=>p.pd), mn=Math.min(...vs,0), mx=Math.max(...vs,0), rg=(mx-mn)||1;
  pts.forEach((p,i)=>{const x=20+i/(pts.length-1||1)*(cv.width-40), y=20+(1-(p.pd-mn)/rg)*300; i?ctx.lineTo(x,y):ctx.moveTo(x,y);});
  ctx.stroke(); ctx.fillStyle='#8b98a5'; ctx.font='24px sans-serif';
  ctx.fillText(`${code} 折溢價走勢 最高 ${mx.toFixed(2)}% / 最低 ${mn.toFixed(2)}%（${pts.length} 筆）`,20,40);
}
load(); setInterval(load,20000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self._send(200, DASH_HTML, "text/html; charset=utf-8")
            elif u.path == "/health":
                hb = json.loads(HEARTBEAT_PATH.read_text()) if HEARTBEAT_PATH.exists() else {}
                age = None
                if hb.get("at"):
                    age = (now_taipei() - datetime.fromisoformat(hb["at"])).total_seconds()
                ok = bool(hb.get("ok")) and (age is None or age < 600)
                self._json({"ok": ok, "heartbeat": hb, "heartbeat_age_seconds": age})
            elif u.path == "/api/latest":
                self._send(200, LATEST_PATH.read_text() if LATEST_PATH.exists() else "{}", "application/json")
            elif u.path == "/api/history":
                code = (q.get("code") or [""])[0]
                c = db()
                rows = c.execute(
                    "SELECT pd, fetched_at FROM ticks WHERE code=? AND date(fetched_at)=date('now','+8 hours') ORDER BY fetched_at",
                    (code,)).fetchall()
                c.close()
                self._json({"code": code, "points": [{"pd": r[0], "at": r[1]} for r in rows if r[0] is not None]})
            elif u.path == "/api/alerts":
                c = db()
                rows = c.execute("SELECT code,name,direction,rate,notified_at,kind FROM alerts ORDER BY id DESC LIMIT 100").fetchall()
                c.close()
                self._json([{"code": r[0], "name": r[1], "direction": r[2], "rate": r[3], "at": r[4], "kind": r[5]} for r in rows])
            elif u.path == "/api/errors":
                c = db()
                rows = c.execute("SELECT at,kind,detail FROM errors ORDER BY id DESC LIMIT 100").fetchall()
                c.close()
                self._json([{"at": r[0], "kind": r[1], "detail": r[2]} for r in rows])
            elif u.path == "/api/export.csv":
                snap = json.loads(LATEST_PATH.read_text()) if LATEST_PATH.exists() else {"etfs": []}
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["code", "name", "price", "nav", "premium_discount_pct", "status", "data_time", "source"])
                for e in snap.get("etfs", []):
                    w.writerow([e.get("code"), e.get("name"), e.get("market_price"), e.get("estimated_nav"),
                                e.get("premium_discount_pct"), e.get("status"), e.get("data_time_iso"), e.get("source")])
                self._send(200, buf.getvalue(), "text/csv; charset=utf-8")
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            log.exception("http error")
            self._json({"error": str(exc)}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/test-notify":
            token = os.environ.get("DASHBOARD_TOKEN")
            q = urllib.parse.parse_qs(u.query)
            if token and q.get("token", [""])[0] != token:
                self._json({"error": "unauthorized"}, 401)
                return
            ok = telegram_send("🧪 ETF 折溢價監控測試通知\n系統運作正常。\n時間：" + now_taipei().isoformat())
            self._json({"sent": ok})
        else:
            self._json({"error": "not found"}, 404)


def serve(cfg: dict, host: str, port: int):
    def loop():
        while True:
            sess = session_state()
            try:
                if sess in ("open", "pre_market"):
                    run_cycle(cfg)
                    time.sleep(cfg["poll_seconds"])
                elif sess == "before_watch":
                    # wake at 08:50
                    now = now_taipei()
                    target = now.replace(hour=8, minute=50, second=0, microsecond=0)
                    time.sleep(max(10, min(300, (target - now).total_seconds())))
                else:
                    run_cycle(cfg, notify=False)
                    time.sleep(300)
            except Exception as exc:  # noqa: BLE001 - loop must never die
                log.exception("cycle failed: %s", exc)
                log_error("cycle", str(exc))
                time.sleep(30)
    threading.Thread(target=loop, daemon=True).start()
    srv = ThreadingHTTPServer((host, port), Handler)
    log.info("dashboard on http://%s:%d", host, port)
    srv.serve_forever()


def selftest() -> bool:
    assert abs(premium(103, 100) - 3.0) < 1e-9
    assert abs(premium(97, 100) + 3.0) < 1e-9
    assert premium(100, 0) is None and premium(None, 100) is None
    now = datetime(2026, 7, 10, 10, 0, tzinfo=TZ)
    cfg = dict(DEFAULT_CONFIG)
    row = {"code": "0050", "name": "x", "market_price": 103.5, "estimated_nav": 100.0,
           "official_pd": 3.5, "prev_nav": 100, "data_date": "20260710", "data_time": "10:00:00"}
    out = evaluate(row, cfg, now)
    assert out["status"] == "ok" and out["alert_direction"] == "premium", out
    bad = dict(row, official_pd=1.0)
    assert evaluate(bad, cfg, now)["status"] == "anomaly"
    stale = dict(row, data_time="09:00:00")
    assert evaluate(stale, cfg, now)["status"] == "stale"
    assert session_state(datetime(2026, 12, 12, 10, 0, tzinfo=TZ)) == "closed_day"  # Sat
    # live price re-check: no trade yet -> no_trade, never alerts
    cand = evaluate(row, cfg, now)
    assert cand["alert_direction"] == "premium"
    assert recheck_with_live(cand, {"price": None, "prev_close": 100.0}, cfg)["status"] == "no_trade"
    assert recheck_with_live(cand, {"price": None, "prev_close": 100.0}, cfg)["alert_direction"] is None
    # live price differs -> premium recomputed, direction follows live price
    fixed = recheck_with_live(cand, {"price": 101.0, "prev_close": 100.0}, cfg)
    assert fixed["market_price"] == 101.0 and abs(fixed["premium_discount_pct"] - 1.0) < 1e-9
    assert fixed["alert_direction"] is None and fixed["price_source"] == "live_quote", fixed
    # live price confirms the breach -> still alerts
    kept = recheck_with_live(cand, {"price": 103.5, "prev_close": 100.0}, cfg)
    assert kept["alert_direction"] == "premium" and kept["price_source"] == "live_quote"
    # quote endpoint totally down before the open -> fail-closed, no alert
    pre = datetime(2026, 7, 10, 8, 55, tzinfo=TZ)
    pre_row = dict(row, data_time="08:49:00")
    pre_cand = evaluate(pre_row, cfg, pre)
    assert pre_cand["alert_direction"] == "premium", pre_cand
    suppressed = apply_live_prices([pre_cand], cfg, pre, fetcher=lambda codes: {})
    assert suppressed[0]["status"] == "unverified" and suppressed[0]["alert_direction"] is None, suppressed
    # same outage after 09:15 -> file price (live by then) still alerts
    late = datetime(2026, 7, 10, 10, 0, tzinfo=TZ)
    kept_late = apply_live_prices([cand], cfg, late, fetcher=lambda codes: {})
    assert kept_late[0]["alert_direction"] == "premium", kept_late
    print("selftest OK")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    cfg = load_config()
    if args.selftest:
        return 0 if selftest() else 1
    if args.test_notify:
        print("sent:", telegram_send("🧪 ETF 折溢價監控測試通知\n時間：" + now_taipei().isoformat()))
        return 0
    # single-instance lock (only for long-running serve)
    lock_f = None
    if args.serve or not args.once:
        lock_f = open(DATA_DIR / "server.lock", "w")
        try:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another monitor instance is already running; exiting")
            return 2
    if args.once:
        r = run_cycle(cfg, notify=not args.no_notify)
        print(f"OK fetched_at={r.get('fetched_at')} session={r.get('session')} "
              f"total={r.get('total')} valid={r.get('valid')} notified={len(r.get('notified') or [])} "
              f"errors={r.get('errors')}")
        return 0 if r.get("ok") else 1
    serve(cfg, args.host, args.port or cfg["port"])


if __name__ == "__main__":
    raise SystemExit(main())
