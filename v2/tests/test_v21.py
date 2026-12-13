"""v2.1 offline tests: fixtures/mocks only, no real network, no real token.

Run: python3 -m unittest discover -s v2/tests -v
Maps to spec section 20 items 1-35 (see TEST_REPORT.md).
"""
import json
import os
import resource
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as srv  # noqa: E402

TZ = srv.TZ
FRI = datetime(2026, 12, 11, 10, 0, 0, tzinfo=TZ)  # Friday, open session


def etf_row(code, price, nav, official=None, when=None, name=None):
    when = when or FRI
    if official is None and price is not None and nav:
        official = round((price / nav - 1) * 100, 2)
    return {"a": code, "b": name or f"ETF{code}",
            "e": "" if price is None else str(price),
            "f": "" if nav is None else str(nav),
            "g": "" if official is None else str(official),
            "h": "", "i": when.strftime("%Y%m%d"),
            "j": (when - timedelta(seconds=10)).strftime("%H:%M:%S")}


def payload(rows):
    return {"a1": [{"msgArray": rows}]}


def quote(price, when=None, prev=100.0, kind="latest"):
    when = when or FRI
    return {"price": srv.dec(price), "price_kind": kind if price else None,
            "prev_close": srv.dec(prev),
            "trade_date": when.strftime("%Y%m%d"),
            "trade_time": (when - timedelta(seconds=5)).strftime("%H:%M:%S")}


class MonitorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = dict(srv.DEFAULT_CONFIG)
        self.cfg["live_fetch_enabled"] = True
        self.now = FRI
        self.mon = srv.Monitor(self.cfg, self.dir, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def cycle(self, rows, quotes, now=None, shadow=False):
        now = now or self.now
        self.now = now
        return self.mon.run_cycle(
            now=now, shadow=shadow,
            fetchers={"all_etf": lambda deadline: payload(rows),
                      "quotes": lambda codes, deadline: quotes})

    def one(self, price, nav, quote_price, now=None, code="0050", shadow=False):
        now = now or self.now
        rows = [etf_row(code, price, nav, when=now)]
        quotes = {code: quote(quote_price, when=now)}
        return self.cycle(rows, quotes, now=now, shadow=shadow)

    def outbox(self):
        c = sqlite3.connect(self.dir / "monitor.db")
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(
                "SELECT * FROM outbox ORDER BY created_at, event_id")]
        finally:
            c.close()

    def events(self, result):
        return [e["event_type"] for e in result["events"]]


class TestFormulaAndQuality(MonitorCase):
    def test_01_boundaries(self):  # spec 20.1
        cfg = self.cfg
        self.assertEqual(srv.direction_of(Decimal("3.0"), cfg), "premium")
        self.assertEqual(srv.direction_of(Decimal("-3.0"), cfg), "discount")
        self.assertTrue(srv.is_urgent(Decimal("5.0"), cfg))
        self.assertTrue(srv.is_urgent(Decimal("-5.0"), cfg))
        self.assertIsNone(srv.direction_of(Decimal("2.9999"), cfg))
        # exactly +3% through a full cycle alerts
        r = self.one(103.0, 100.0, 103.0)
        self.assertEqual(self.events(r), ["first_breach"])

    def test_02_invalid_values(self):  # spec 20.2
        for bad in (None, "NaN", "Infinity", "-Infinity", "abc"):
            self.assertIsNone(srv.dec(bad), bad)
        self.assertIsNone(srv.premium_pct(100, 0))
        self.assertIsNone(srv.premium_pct(-100, 100))
        self.assertIsNone(srv.premium_pct(0, 100))
        self.assertIsNone(srv.premium_pct(100, -100))
        r = self.one(None, 100.0, 100.0)
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "missing")

    def test_03_dates(self):  # spec 20.3
        yday = etf_row("0050", 103.0, 100.0, when=FRI - timedelta(days=1))
        r = self.cycle([yday], {"0050": quote(103.0)})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "stale")
        future = etf_row("0050", 103.0, 100.0, when=FRI + timedelta(minutes=5))
        r = self.cycle([future], {"0050": quote(103.0)})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "anomaly")

    def test_04_official_mismatch(self):  # spec 20.4
        row = etf_row("0050", 103.0, 100.0, official=1.0)  # 2pp off
        r = self.cycle([row], {"0050": quote(103.0)})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "anomaly")
        # official g missing -> unverified, never a silent pass
        row = etf_row("0050", 103.0, 100.0, official=None)
        row["g"] = ""
        r = self.cycle([row], {"0050": quote(103.0)})
        self.assertEqual(r["events"], [])

    def test_10_empty_and_coverage(self):  # spec 20.10
        with self.assertRaises(srv.SourceError):
            srv.parse_rows({"a1": [{"msgArray": []}]})
        with self.assertRaises(srv.SourceError):
            srv.parse_rows({})
        # mass missing: universe expects 100, only 50 arrive -> critical
        rows = [etf_row(f"{i:04d}", 100.0, 100.0) for i in range(100)]
        quotes = {f"{i:04d}": quote(100.0) for i in range(100)}
        self.cycle(rows, quotes)
        rows50 = rows[:50]
        r = self.cycle(rows50, {k: quotes[k] for k in list(quotes)[:50]},
                       now=FRI + timedelta(minutes=1))
        self.assertTrue(r["critical"])
        self.assertTrue(r["degraded"])
        types = [e["event_type"] for e in self.outbox()]
        self.assertIn("system_error", types)

    def test_11_inav_stale_delayed(self):  # spec 20.11
        old = etf_row("0050", 103.0, 100.0, when=FRI)
        old["j"] = (FRI - timedelta(seconds=700)).strftime("%H:%M:%S")
        r = self.cycle([old], {"0050": quote(103.0)})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "stale")
        delayed = etf_row("0050", 103.0, 100.0, when=FRI)
        delayed["j"] = (FRI - timedelta(seconds=200)).strftime("%H:%M:%S")
        r = self.cycle([delayed], {"0050": quote(103.0)},
                       now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "delayed")


class TestLiveVerification(MonitorCase):
    def test_05_premarket_fake_00675l(self):  # spec 20.5
        pre = datetime(2026, 12, 11, 8, 55, tzinfo=TZ)
        row = etf_row("00675L", 208.6, 191.58, official=8.88, when=pre)
        r = self.cycle([row], {}, now=pre)
        self.assertEqual(r["events"], [])
        # after open, still not traded -> no_trade, no alert
        opened = datetime(2026, 12, 11, 9, 5, tzinfo=TZ)
        row = etf_row("00675L", 208.6, 191.58, official=8.88, when=opened)
        q = {"00675L": quote(None, when=opened, prev=208.6)}
        r = self.cycle([row], q, now=opened)
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "no_trade")
        # live price shows the real premium is ~+0.37%
        q = {"00675L": quote(192.29, when=opened, prev=208.6)}
        r = self.cycle([row], q, now=opened + timedelta(minutes=1))
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertTrue(snap["etfs"][0]["verified"])
        self.assertAlmostEqual(snap["etfs"][0]["premium_discount_pct"], 0.37,
                               places=1)

    def test_06_partial_quote_failure(self):  # spec 20.6
        rows = [etf_row("0050", 104.0, 100.0),
                etf_row("0056", 104.0, 100.0)]
        quotes = {"0050": quote(104.0)}  # 0056 missing from response
        r = self.cycle(rows, quotes)
        self.assertEqual([e["etf_code"] for e in r["events"]], ["0050"])
        snap = json.loads((self.dir / "latest.json").read_text())
        by_code = {e["code"]: e for e in snap["etfs"]}
        self.assertEqual(by_code["0056"]["status"], "unverified")
        self.assertEqual(by_code["0050"]["status"], "ok")

    def test_07_total_quote_failure(self):  # spec 20.7
        r = self.one(104.0, 100.0, 104.0)
        self.assertEqual(self.events(r), ["first_breach"])
        # next cycle quotes totally fail: no new alert, row unverified
        rows = [etf_row("0050", 106.0, 100.0, when=FRI + timedelta(minutes=31))]
        r = self.cycle(rows, {}, now=FRI + timedelta(minutes=31))
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "unverified")

    def test_08_after_0915_no_trade(self):  # spec 20.8
        late = datetime(2026, 12, 11, 11, 0, tzinfo=TZ)
        row = etf_row("0050", 104.0, 100.0, when=late)
        r = self.cycle([row], {"0050": quote(None, when=late)}, now=late)
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "no_trade")

    def test_09_live_only_breach(self):  # spec 20.9
        # file pd +2.5% (near tier), live price already +3.5%
        r = self.one(102.5, 100.0, 103.5)
        self.assertEqual(self.events(r), ["first_breach"])

    def test_32_illiquid(self):  # spec 20.32
        # traded today but long ago: verified, trade time recorded
        q = quote(104.0)
        q["trade_time"] = "09:01:00"
        rows = [etf_row("0050", 104.0, 100.0)]
        r = self.cycle(rows, {"0050": q})
        self.assertEqual(self.events(r), ["first_breach"])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["trade_time"], "09:01:00")
        # never traded: no_trade regardless of file premium
        r = self.one(104.0, 100.0, None, now=FRI + timedelta(minutes=1),
                     code="0056")
        self.assertEqual(r["events"], [])

    def test_34_quote_date_mismatch(self):  # spec 20.34
        q = quote(104.0)
        q["trade_date"] = "20261210"  # yesterday's quote
        r = self.cycle([etf_row("0050", 104.0, 100.0)], {"0050": q})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "no_trade")


class TestAlertStateMachine(MonitorCase):
    def test_13_first_breach(self):  # spec 20.13
        r = self.one(103.5, 100.0, 103.5)
        self.assertEqual(self.events(r), ["first_breach"])
        # immediate repeat next minute: no duplicate
        r = self.one(103.6, 100.0, 103.6, now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])

    def test_14_urgent_upgrade(self):  # spec 20.14
        self.one(103.5, 100.0, 103.5)
        r = self.one(105.2, 100.0, 105.2, now=FRI + timedelta(minutes=1))
        self.assertEqual(self.events(r), ["urgent_upgrade"])
        # first breach directly urgent
        r = self.one(106.0, 100.0, 106.0, code="0056")
        self.assertEqual(r["events"][0]["severity"], "urgent")

    def test_15_expansion_cooldown(self):  # spec 20.15
        self.one(103.5, 100.0, 103.5)
        # +1.1pp expansion but only 10 min later: cooldown blocks
        r = self.one(104.6, 100.0, 104.6, now=FRI + timedelta(minutes=10))
        self.assertEqual(r["events"], [])
        # after 31 min and still expanded >=1pp vs last notified: fires
        r = self.one(104.6, 100.0, 104.6, now=FRI + timedelta(minutes=31))
        self.assertEqual(self.events(r), ["expansion"])

    def test_16_recovery_two_ticks(self):  # spec 20.16
        self.one(103.5, 100.0, 103.5)
        # dip to 2.9% (above recovery threshold): no recovery progress
        r = self.one(102.9, 100.0, 102.9, now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])
        # one tick below 2.8: not yet recovered
        r = self.one(102.5, 100.0, 102.5, now=FRI + timedelta(minutes=2))
        self.assertEqual(r["events"], [])
        # second consecutive tick below 2.8: recovery
        r = self.one(102.4, 100.0, 102.4, now=FRI + timedelta(minutes=3))
        self.assertEqual(self.events(r), ["recovery"])
        # can alert again after recovery
        r = self.one(103.5, 100.0, 103.5, now=FRI + timedelta(minutes=4))
        self.assertEqual(self.events(r), ["first_breach"])

    def test_17_reversal(self):  # spec 20.17
        self.one(103.5, 100.0, 103.5)
        r = self.one(96.5, 100.0, 96.5, now=FRI + timedelta(minutes=1))
        self.assertEqual(self.events(r), ["direction_reversal"])

    def test_18_next_day(self):  # spec 20.18
        self.one(103.5, 100.0, 103.5)
        mon = datetime(2026, 12, 14, 10, 0, tzinfo=TZ)  # Monday
        r = self.one(103.5, 100.0, 103.5, now=mon)
        self.assertEqual(self.events(r), ["first_breach"])

    def test_19_invalid_no_recovery(self):  # spec 20.19
        self.one(103.5, 100.0, 103.5)
        # invalid data for two cycles must not clear the lock
        for i in (1, 2):
            rows = [etf_row("0050", None, 100.0, when=FRI + timedelta(minutes=i))]
            r = self.cycle(rows, {}, now=FRI + timedelta(minutes=i))
            self.assertEqual(r["events"], [])
        # still locked: same level does not re-alert as first breach
        r = self.one(103.6, 100.0, 103.6, now=FRI + timedelta(minutes=3))
        self.assertEqual(r["events"], [])

    def test_shadow_no_formal_state(self):
        r = self.one(104.0, 100.0, 104.0, shadow=True)
        self.assertEqual(self.events(r), ["first_breach"])  # computed
        self.assertEqual(self.outbox(), [])  # but nothing enqueued
        # formal run afterwards still sees it as first breach
        r = self.one(104.0, 100.0, 104.0, now=FRI + timedelta(minutes=1))
        self.assertEqual(self.events(r), ["first_breach"])


class TestOutboxAndTelegram(MonitorCase):
    def sender(self, send_fn):
        s = srv.OutboxSender(self.mon, send_fn=send_fn)
        s.cfg = {**self.cfg, "telegram_min_send_interval_seconds": 0}
        return s

    def test_20_telegram_429_and_failure(self):  # spec 20.20
        self.one(104.0, 100.0, 104.0)
        calls = []

        def flaky(text):
            calls.append(text)
            if len(calls) == 1:
                return False, None, "HTTP 429: Too Many Requests", 30
            return True, "12345", None, None

        s = self.sender(flaky)
        self.assertTrue(s.pump_once(now=FRI))
        row = self.outbox()[0]
        self.assertEqual(row["status"], "pending")
        self.assertIn("429", row["last_error"])
        # next_retry_at honours retry_after=30s
        self.assertEqual(row["next_retry_at"],
                         (FRI + timedelta(seconds=30)).isoformat())
        self.assertTrue(s.pump_once(now=FRI + timedelta(seconds=31)))
        row = self.outbox()[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["telegram_message_id"], "12345")

    def test_21_sender_nonblocking(self):  # spec 20.21
        def always_fail(text):
            return False, None, "timeout", None

        s = self.sender(always_fail)
        started = time.monotonic()
        r = self.one(104.0, 100.0, 104.0)  # cycle never calls telegram
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.events(r), ["first_breach"])
        s.pump_once(now=FRI)
        self.assertEqual(self.outbox()[0]["status"], "pending")
        # monitoring keeps working while delivery is failing
        r = self.one(101.0, 100.0, 101.0, now=FRI + timedelta(minutes=1))
        self.assertTrue(r["ok"])

    def test_22_restart_recovers_pending(self):  # spec 20.22
        self.one(104.0, 100.0, 104.0)
        # simulate service restart: brand-new Monitor + Sender, same DB dir
        mon2 = srv.Monitor(self.cfg, self.dir, clock=lambda: FRI)
        sent = []
        s = srv.OutboxSender(mon2, send_fn=lambda t: (sent.append(t) or
                                                      (True, "999", None, None)))
        s.cfg = {**self.cfg, "telegram_min_send_interval_seconds": 0}
        self.assertTrue(s.pump_once(now=FRI))
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.outbox()[0]["status"], "sent")
        # alert state also survives: no duplicate first breach after restart
        self.mon = mon2
        r = self.one(104.1, 100.0, 104.1, now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])

    def test_31_merge_burst(self):  # spec 20.31
        rows = [etf_row(f"{i:04d}", 104.0, 100.0) for i in range(10)]
        quotes = {f"{i:04d}": quote(104.0) for i in range(10)}
        self.cycle(rows, quotes)
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        s.pump_once(now=FRI)
        self.assertEqual(len(sent), 1)  # merged into one message
        self.assertIn("合併 10 檔", sent[0])
        self.assertTrue(all(r["status"] == "sent" for r in self.outbox()))

    def test_expired_event_not_sent(self):
        self.one(104.0, 100.0, 104.0)
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        late = FRI + timedelta(seconds=self.cfg["outbox_market_event_ttl_seconds"] + 60)
        s.pump_once(now=late)
        self.assertEqual(sent, [])
        self.assertEqual(self.outbox()[0]["status"], "expired")


class TestSourceFailure(MonitorCase):
    def failing_cycle(self, now):
        self.now = now

        def boom(deadline):
            raise srv.SourceError("HTTP 502")
        return self.mon.run_cycle(
            now=now, fetchers={"all_etf": boom, "quotes": lambda c, d: {}})

    def test_12_source_failure_snapshot(self):  # spec 20.12
        self.one(101.0, 100.0, 101.0)
        r = self.failing_cycle(FRI + timedelta(minutes=1))
        self.assertFalse(r["ok"])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["source_state"], "source_error")
        self.assertIsNotNone(snap["last_fetch_ok_at"])
        self.assertEqual(r["events"], [])

    def test_33_disconnect_and_recovery(self):  # spec 20.33
        self.one(101.0, 100.0, 101.0)
        self.failing_cycle(FRI + timedelta(minutes=1))
        self.failing_cycle(FRI + timedelta(minutes=2))
        types = [e["event_type"] for e in self.outbox()]
        self.assertIn("system_error", types)
        # recovery on next successful fetch
        self.one(101.0, 100.0, 101.0, now=FRI + timedelta(minutes=3))
        types = [e["event_type"] for e in self.outbox()]
        self.assertIn("system_recovery", types)


class TestInfra(MonitorCase):
    def test_23_instance_lock(self):  # spec 20.23
        lock1 = srv.InstanceLock(self.dir)
        self.assertTrue(lock1.acquire())
        lock2 = srv.InstanceLock(self.dir)
        self.assertFalse(lock2.acquire())
        lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()

    def test_24_backup_restore(self):  # spec 20.24
        self.one(104.0, 100.0, 104.0)
        dest = srv.backup_db(self.dir / "monitor.db", self.dir / "backups")
        self.assertTrue(dest.exists())
        self.assertEqual(srv.integrity_check(dest), "ok")
        c = sqlite3.connect(dest)
        try:
            n = c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        finally:
            c.close()
        self.assertEqual(n, 1)

    def test_25_atomic_write(self):  # spec 20.25
        target = self.dir / "x.json"
        srv.atomic_write_text(target, '{"a": 1}')
        self.assertEqual(json.loads(target.read_text()), {"a": 1})
        self.assertFalse((self.dir / "x.json.tmp").exists())
        srv.atomic_write_text(target, '{"a": 2}')
        self.assertEqual(json.loads(target.read_text()), {"a": 2})

    def test_26_calendar(self):  # spec 20.26
        cfg = self.cfg
        self.assertFalse(srv.is_trading_day(
            datetime(2026, 12, 25).date(), cfg))  # 2026-12-25 holiday
        self.assertFalse(srv.is_trading_day(
            datetime(2026, 12, 12).date(), cfg))  # Saturday
        self.assertTrue(srv.is_trading_day(
            datetime(2026, 12, 14).date(), cfg))  # Monday
        self.assertEqual(srv.session_state(
            datetime(2026, 12, 11, 8, 55, tzinfo=TZ), cfg), "pre_market")
        self.assertEqual(srv.session_state(
            datetime(2026, 12, 11, 9, 0, tzinfo=TZ), cfg), "open")
        self.assertEqual(srv.session_state(
            datetime(2026, 12, 11, 13, 31, tzinfo=TZ), cfg), "after_market")
        # manual typhoon override
        cfg2 = {**cfg, "manual_holidays": ["2026-12-14"]}
        self.assertFalse(srv.is_trading_day(datetime(2026, 12, 14).date(), cfg2))

    def test_27_summary_dedup(self):  # spec 20.27
        self.one(104.0, 100.0, 104.0)
        at = datetime(2026, 12, 11, 13, 40, tzinfo=TZ)
        self.assertTrue(self.mon.maybe_daily_summary(at))
        self.assertFalse(self.mon.maybe_daily_summary(at))  # deduped
        summaries = [e for e in self.outbox()
                     if e["event_type"] == "daily_summary"]
        self.assertEqual(len(summaries), 1)
        self.assertIn("每日摘要", summaries[0]["payload_text"])
        # weekend: trading_day_summary_only suppresses
        sat = datetime(2026, 12, 12, 13, 40, tzinfo=TZ)
        self.assertFalse(self.mon.maybe_daily_summary(sat))

    def test_30_fixed_beat(self):  # spec 20.30
        anchor, period = 1000.0, 60.0
        # simulate cycles of varying duration; beats stay on the grid
        beat = 0
        t = anchor
        for duration in (5, 70, 3, 130, 10, 59, 61, 1):
            beat_start = anchor + beat * period
            self.assertAlmostEqual(beat_start % period, anchor % period)
            t = max(t, beat_start) + duration
            elapsed_beats = int((t - anchor) // period)
            beat = elapsed_beats + 1
        nxt, skipped = srv.next_beat(anchor, period, anchor + 130)
        self.assertEqual(nxt, anchor + 180)
        self.assertEqual(skipped, 2)

    def test_35_restart_state_preserved(self):  # spec 20.35 (partial: no Oracle)
        unit = (Path(__file__).resolve().parents[1]
                / "etf-monitor.service").read_text()
        self.assertIn("Restart=on-failure", unit)  # v2.2: deliberate; clean stop (maintenance) must not auto-restart
        self.assertIn("User=etfmon", unit)
        self.one(104.0, 100.0, 104.0)
        mon2 = srv.Monitor(self.cfg, self.dir, clock=lambda: FRI)
        self.assertEqual(mon2.health()["version"], srv.VERSION)
        self.mon = mon2
        r = self.one(104.0, 100.0, 104.0, now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])  # lock survived "reboot"


class TestHttp(MonitorCase):
    def setUp(self):
        super().setUp()
        self.one(101.0, 100.0, 101.0)
        srv.Handler.monitor = self.mon
        srv.Handler.cfg = self.cfg
        srv.Handler._rate = {}
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        os.environ.pop("DASHBOARD_TOKEN", None)
        super().tearDown()

    def get(self, path, headers=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers or {})

    def test_28_auth(self):  # spec 20.28
        os.environ["DASHBOARD_TOKEN"] = "test-token"
        status, _, _ = self.get("/api/latest")
        self.assertEqual(status, 401)
        status, _, headers = self.get(
            "/api/latest", {"Authorization": "Bearer test-token"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        status, _, _ = self.get("/api/latest?token=test-token")
        self.assertEqual(status, 401)  # secrets never in query string
        status, body, _ = self.get("/health/live")
        self.assertEqual(status, 200)
        self.assertNotIn("etfs", body)

    def test_29_health_503(self):  # spec 20.29
        # in-session but fetch is 10 minutes old -> not ready
        self.mon.last_fetch_ok_at = FRI - timedelta(seconds=600)
        self.mon.consecutive_failures = 3
        status, body, _ = self.get("/health/ready")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertFalse(data["ok"])
        self.assertNotIn("etfs", body)  # minimal public info


class TestPerfSimulation(MonitorCase):
    def test_perf_375(self):
        rows = [etf_row(f"{i:04d}", 100.0 + (i % 7) * 0.1, 100.0)
                for i in range(375)]
        quotes = {f"{i:04d}": quote(100.0 + (i % 7) * 0.1)
                  for i in range(375)}
        rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        durations = []
        for k in range(30):
            now = FRI + timedelta(minutes=k)
            rows_k = [dict(r, j=(now - timedelta(seconds=10)).strftime("%H:%M:%S"))
                      for r in rows]
            started = time.monotonic()
            r = self.cycle(rows_k, quotes, now=now)
            durations.append(time.monotonic() - started)
            self.assertTrue(r["ok"])
            self.assertEqual(r["total"], 375)
        rss_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        db_bytes = (self.dir / "monitor.db").stat().st_size
        print(f"\n[perf] 375 ETFs x30 cycles: avg {sum(durations)/len(durations)*1000:.0f}ms "
              f"max {max(durations)*1000:.0f}ms | RSS delta "
              f"{(rss_after-rss_before)/1024:.1f}MB | DB {db_bytes/1024:.0f}KB")
        self.assertLess(max(durations), 20)  # spec: cycle target <20s


if __name__ == "__main__":
    unittest.main()
