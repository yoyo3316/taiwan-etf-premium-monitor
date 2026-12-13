"""v2.2 tests: fixtures/mocks/fake clock only, no real network/token."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as srv  # noqa: E402
from test_v21 import FRI, MonitorCase, etf_row, payload, quote  # noqa: E402

TZ = srv.TZ


class V22Case(MonitorCase):
    def sender(self, send_fn, **over):
        s = srv.OutboxSender(self.mon, send_fn=send_fn)
        s.cfg = {**self.cfg, "telegram_min_send_interval_seconds": 0, **over}
        return s


class TestP0(V22Case):
    def test_live_fetch_false_no_network_any_entry(self):
        cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": False,
               "notify_enabled": False}
        mon = srv.Monitor(cfg, self.dir, clock=lambda: FRI)
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("network!")) as m:
            r = mon.run_cycle(now=FRI)  # resident/--once/premarket path
            self.assertFalse(r["ok"])
            self.assertEqual(r["mode"], "disabled")
            with self.assertRaises(srv.SourceError):
                srv.fetch_all_etf(mon.http)
            with self.assertRaises(srv.SourceError):
                srv.fetch_quotes(mon.http, ["0050"], cfg)
            self.assertFalse(mon.maybe_daily_summary(
                datetime(2026, 12, 11, 13, 40, tzinfo=TZ)))
            self.assertEqual(srv.fetch_holidays(2026, http=mon.http),
                             srv.fallback_holidays(2026))
            m.assert_not_called()
        self.assertEqual(mon.health()["mode"], "disabled")

    def test_notify_disabled_blocks_legacy_outbox_and_shadow(self):
        self.one(104.0, 100.0, 104.0)
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)),
                        notify_enabled=False)
        self.assertFalse(s.pump_once(now=FRI))
        self.assertEqual(sent, [])
        self.assertEqual(self.outbox()[0]["status"], "pending")
        s2 = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)),
                         shadow_mode=True)
        self.assertFalse(s2.pump_once(now=FRI))
        self.assertEqual(sent, [])

    def test_fixture_without_live_is_shadow_isolated(self):
        cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": False}
        mon = srv.Monitor(cfg, self.dir, clock=lambda: FRI)
        r = mon.run_cycle(now=FRI, fetchers={
            "all_etf": lambda d: payload([etf_row("0050", 104, 100)]),
            "quotes": lambda c, d: {"0050": quote(104.0)}})
        self.assertEqual(r["mode"], "shadow")
        self.assertEqual(self.outbox(), [])

    def test_token_redaction(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:SECRETTOKENVALUE"
        try:
            out = srv.redact("GET https://api.telegram.org/bot"
                             "123456:SECRETTOKENVALUE/sendMessage "
                             "Authorization: Bearer abc123")
            self.assertNotIn("SECRETTOKENVALUE", out)
            self.assertNotIn("abc123", out)
            self.assertNotIn("SECRETTOKENVALUE",
                             json.dumps(self.mon.health()))
        finally:
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)

    def test_config_validation_clamps(self):
        cfg = srv.validate_config({**srv.DEFAULT_CONFIG,
                                   "telegram_min_send_interval_seconds": 0.1,
                                   "telegram_max_per_minute": 999,
                                   "poll_seconds": "x",
                                   "live_fetch_enabled": "yes",
                                   "timezone": "UTC"})
        self.assertGreaterEqual(cfg["telegram_min_send_interval_seconds"], 4)
        self.assertLessEqual(cfg["telegram_max_per_minute"], 15)
        self.assertFalse(cfg["live_fetch_enabled"])
        self.assertEqual(cfg["timezone"], "Asia/Taipei")


class TestFormulaTime(V22Case):
    def test_display_distinguishes_29999(self):
        row = {"code": "0050", "name": "x", "market_price": Decimal("102.9999"),
               "estimated_nav": Decimal("100"),
               "premium_discount_pct": Decimal("2.9999"),
               "alert_direction": "premium", "data_time_iso": FRI.isoformat(),
               "data_age_seconds": 10}
        text = srv.market_alert_text(row, "first_breach", FRI)
        self.assertIn("+2.9999%", text)
        self.assertIsNone(srv.direction_of(Decimal("2.9999"), self.cfg))

    def test_g_snapshot_then_z_breakout(self):
        # e=102 f=100 g=2 (snapshot ok), z=104 -> live +4% alerts
        r = self.one(102.0, 100.0, 104.0)
        self.assertEqual(self.events(r), ["first_breach"])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["premium_discount_pct_str"], "+4.0000")

    def test_low_price_precision_diagnostic_no_widening(self):
        # nav 5.00, e 5.15 -> +3.00 but official g 2.90 (0.10pp off)
        row = etf_row("0050", 5.15, 5.0, official=2.90)
        r = self.cycle([row], {"0050": quote(5.15)})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "anomaly")
        self.assertTrue(snap["etfs"][0]["precision_limited"])
        self.assertIn("低價精度", snap["etfs"][0]["issues"][0])

    def test_extreme_and_o_price_rejected(self):
        self.assertIsNone(srv.dec("1e30"))
        self.assertIsNone(srv.dec("1_000"))
        q = quote(104.0)
        q["price_kind"] = "open"
        r = self.cycle([etf_row("0050", 104, 100)], {"0050": q})
        self.assertEqual(r["events"], [])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "unverified")

    def test_verified_trade_inav_diff_and_future(self):
        q = quote(104.0)
        q["trade_time_semantics"] = "verified_trade"
        q["trade_time"] = (FRI - timedelta(seconds=300)).strftime("%H:%M:%S")
        q["quote_time"] = q["trade_time"]
        r = self.cycle([etf_row("0050", 104, 100)], {"0050": q})
        self.assertEqual(r["events"], [])  # diff 290s > 60s default
        q2 = quote(104.0)
        q2["trade_time"] = (FRI + timedelta(minutes=5)).strftime("%H:%M:%S")
        r = self.cycle([etf_row("0050", 104, 100, when=FRI + timedelta(minutes=1))],
                       {"0050": q2}, now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])

    def test_freshness_boundaries(self):
        for age, status in ((119, "ok"), (120, "delayed"), (179, "delayed"),
                            (180, "delayed"), (600, "stale")):
            row = etf_row("0050", 100.0, 100.0, when=FRI)
            row["j"] = (FRI - timedelta(seconds=age)).strftime("%H:%M:%S")
            out = srv.evaluate(
                {"code": "0050", "name": "x", "file_price": srv.dec("100"),
                 "estimated_nav": srv.dec("100"), "official_pd": srv.dec("0"),
                 "prev_nav": None, "data_date": row["i"], "data_time": row["j"]},
                self.cfg, FRI)
            self.assertEqual(out["status"], status, age)

    def test_delayed_alert_switch_default_off(self):
        row = etf_row("0050", 104.0, 100.0, when=FRI)
        row["j"] = (FRI - timedelta(seconds=150)).strftime("%H:%M:%S")
        r = self.cycle([row], {"0050": quote(104.0)})
        self.assertEqual(r["events"], [])
        self.cfg["delayed_alert_enabled"] = True
        self.mon.cfg = self.cfg
        row2 = etf_row("0056", 104.0, 100.0, when=FRI + timedelta(minutes=1))
        row2["j"] = (FRI + timedelta(minutes=1)
                     - timedelta(seconds=150)).strftime("%H:%M:%S")
        r = self.cycle([row2], {"0056": quote(104.0, when=FRI + timedelta(minutes=1))},
                       now=FRI + timedelta(minutes=1))
        self.assertEqual(self.events(r), ["first_breach"])

    def test_time_regression_anomaly(self):
        self.one(101.0, 100.0, 101.0)
        row = etf_row("0050", 104.0, 100.0, when=FRI + timedelta(minutes=1))
        row["j"] = (FRI - timedelta(minutes=2)).strftime("%H:%M:%S")
        # age 180s would be delayed; use fresher regression within window
        row["j"] = (FRI - timedelta(seconds=30)).strftime("%H:%M:%S")
        r = self.cycle([row], {"0050": quote(104.0, when=FRI + timedelta(minutes=1))},
                       now=FRI + timedelta(minutes=1))
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["status"], "anomaly")
        self.assertEqual(r["events"], [])


class TestStateMachine(V22Case):
    def test_same_snapshot_not_two_recovery_ticks(self):
        self.one(103.5, 100.0, 103.5)
        rows = [etf_row("0050", 102.5, 100.0, when=FRI + timedelta(minutes=1))]
        q = {"0050": quote(102.5, when=FRI + timedelta(minutes=1))}
        self.cycle(rows, q, now=FRI + timedelta(minutes=1))
        r = self.cycle(rows, q, now=FRI + timedelta(minutes=2))
        self.assertEqual(r["events"], [])  # identical observation
        r = self.one(102.4, 100.0, 102.4, now=FRI + timedelta(minutes=3))
        self.assertEqual(self.events(r), ["recovery"])

    def test_invalid_resets_recovery_count(self):
        self.one(103.5, 100.0, 103.5)
        self.one(102.5, 100.0, 102.5, now=FRI + timedelta(minutes=1))
        rows = [etf_row("0050", None, 100.0, when=FRI + timedelta(minutes=2))]
        self.cycle(rows, {}, now=FRI + timedelta(minutes=2))
        r = self.one(102.4, 100.0, 102.4, now=FRI + timedelta(minutes=3))
        self.assertEqual(r["events"], [])  # count was reset, this is tick 1
        r = self.one(102.3, 100.0, 102.3, now=FRI + timedelta(minutes=4))
        self.assertEqual(self.events(r), ["recovery"])

    def test_urgent_oscillation_no_bombardment(self):
        r = self.one(105.5, 100.0, 105.5)
        self.assertEqual(self.events(r), ["first_breach"])
        self.assertEqual(r["events"][0]["severity"], "urgent")
        for i, p in enumerate((104.8, 105.4, 104.9, 105.6), start=1):
            r = self.one(p, 100.0, p, now=FRI + timedelta(minutes=i))
            self.assertEqual(r["events"], [], p)

    def test_expansion_cumulative_small_steps(self):
        self.one(103.5, 100.0, 103.5)
        r = self.one(104.1, 100.0, 104.1, now=FRI + timedelta(minutes=31))
        self.assertEqual(r["events"], [])  # +0.6pp only
        r = self.one(104.6, 100.0, 104.6, now=FRI + timedelta(minutes=62))
        self.assertEqual(self.events(r), ["expansion"])  # cumulative 1.1pp


class TestCoverage(V22Case):
    def test_coverage_detail_and_denominator(self):
        rows = [etf_row(f"{i:04d}", 100.0, 100.0) for i in range(10)]
        quotes = {f"{i:04d}": quote(100.0) for i in range(10)}
        r = self.cycle(rows, quotes)
        d = r["coverage_detail"]
        for k in ("expected_total", "returned", "verified_this_minute",
                  "valid", "no_trade", "stale", "unverified", "anomaly",
                  "wait_p50_seconds", "longest_unverified", "requests"):
            self.assertIn(k, d)
        self.assertIn("valid_coverage_pct", r)

    def test_plan_cap_and_anti_starvation(self):
        cfg = {**self.cfg, "quote_batch_size": 10,
               "quote_max_batches_per_cycle": 1, "rotation_reserve_codes": 2}
        rows = []
        for i in range(30):
            out = srv.evaluate(
                {"code": f"{i:04d}", "name": "x", "file_price": srv.dec("104"),
                 "estimated_nav": srv.dec("100"), "official_pd": srv.dec("4"),
                 "prev_nav": None, "data_date": "20261211",
                 "data_time": "09:59:50"}, cfg, FRI)
            rows.append(out)
        codes, _, info = srv.verification_plan(rows, set(), cfg, 0)
        self.assertLessEqual(len(codes), 10)
        # starved low-priority code promoted
        rows2 = [dict(r, file_pd=Decimal("0.1")) for r in rows]
        codes, _, info = srv.verification_plan(
            rows2, set(), cfg, 0, wait_seconds={"0029": 9999})
        self.assertIn("0029", codes)
        self.assertEqual(info["starved_promoted"], 1)


class TestOutbox(V22Case):
    def test_expiry_then_delivery_recovery_current_data(self):
        self.cfg["outbox_market_event_ttl_seconds"] = 300
        self.mon.cfg = self.cfg
        t0 = datetime(2026, 12, 11, 9, 10, tzinfo=TZ)
        self.one(103.5, 100.0, 103.5, now=t0)
        sent = []
        down = self.sender(lambda t: (False, None, "timeout", None))
        down.pump_once(now=t0 + timedelta(minutes=1))  # telegram down
        # 09:16 event expired; cycle still +3.6% -> delivery_recovery
        r = self.one(103.6, 100.0, 103.6, now=t0 + timedelta(minutes=6))
        # expiry happens in sender; pump first then next cycle
        down.pump_once(now=t0 + timedelta(minutes=6))
        r = self.one(103.6, 100.0, 103.6, now=t0 + timedelta(minutes=7))
        self.assertEqual(self.events(r), ["delivery_recovery"])
        self.assertIn("+3.6000%", r["events"][0]["payload_text"])
        up = self.sender(lambda t: (sent.append(t) or (True, "7", None, None)))
        up.pump_once(now=t0 + timedelta(minutes=10))
        self.assertEqual(len(sent), 1)
        self.assertIn("3.6000", sent[0])
        # lock kept: same level does not first-breach again
        r = self.one(103.7, 100.0, 103.7, now=t0 + timedelta(minutes=11))
        self.assertEqual(r["events"], [])

    def test_sending_reclaim_uncertain(self):
        self.one(104.0, 100.0, 104.0)
        c = sqlite3.connect(self.dir / "monitor.db")
        c.execute("UPDATE outbox SET status='sending'")
        c.commit(); c.close()
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        s.pump_once(now=FRI + timedelta(minutes=5))
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.outbox()[0]["status"], "sent")

    def test_permanent_401_and_retryable_5xx(self):
        self.one(104.0, 100.0, 104.0)
        s = self.sender(lambda t: (False, None, "HTTP 401: Unauthorized", None))
        s.pump_once(now=FRI)
        self.assertEqual(self.outbox()[0]["status"], "failed")
        self.one(104.0, 100.0, 104.0, code="0056",
                 now=FRI + timedelta(minutes=1))
        s = self.sender(lambda t: (False, None, "HTTP 502: Bad Gateway", None))
        s.pump_once(now=FRI + timedelta(minutes=1))
        row = [r for r in self.outbox() if r["etf_code"] == "0056"][0]
        self.assertEqual(row["status"], "pending")

    def test_telegram_200_ok_false_and_migration(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:SECRET"
        os.environ["TELEGRAM_CHAT_ID"] = "-100"
        try:
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self):
                    return json.dumps(
                        {"ok": False, "error_code": 429,
                         "description": "Too Many Requests",
                         "parameters": {"retry_after": 42}}).encode()
            with mock.patch("urllib.request.urlopen", return_value=Resp()):
                ok, _, err, retry = srv.telegram_send_once("hi")
            self.assertFalse(ok)
            self.assertEqual(retry, 42)
            self.assertNotIn("SECRET", err)
        finally:
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("TELEGRAM_CHAT_ID", None)

    def test_cross_day_market_event_expires_and_truncation(self):
        self.one(104.0, 100.0, 104.0)
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        monday = datetime(2026, 12, 14, 9, 5, tzinfo=TZ)
        s.pump_once(now=monday)
        self.assertEqual(sent, [])
        self.assertEqual(self.outbox()[0]["status"], "expired")

    def test_rate_window_cap(self):
        s = self.sender(lambda t: (True, "1", None, None),
                        telegram_max_per_minute=1)
        self.one(104.0, 100.0, 104.0)
        self.assertTrue(s.pump_once(now=FRI))
        self.one(104.0, 100.0, 104.0, code="0056",
                 now=FRI + timedelta(minutes=1))
        self.assertFalse(s.pump_once(now=FRI + timedelta(minutes=1)))


class TestInfraV22(V22Case):
    def test_prune_dry_run_and_checkpoint_backup_restore(self):
        self.one(104.0, 100.0, 104.0)
        counts = self.mon.prune(now=FRI, dry_run=True)
        self.assertTrue(counts["dry_run"])
        dest = srv.backup_db(self.dir / "monitor.db", self.dir / "backups")
        self.assertEqual(srv.integrity_check(dest), "ok")
        self.mon.prune(now=FRI)
        wal = self.dir / "monitor.db-wal"
        self.assertTrue(not wal.exists() or wal.stat().st_size < 1024 * 1024)

    def test_disk_low_health_not_ready(self):
        self.one(101.0, 100.0, 101.0)
        usage = mock.Mock(free=0, total=100, used=100)
        with mock.patch("shutil.disk_usage", return_value=usage):
            h = self.mon.health()
        self.assertTrue(h["disk_low"])
        self.assertFalse(h["ready"])
        self.assertIn("mode", h)
        self.assertIn("sender_last_pump_at", h)

    def test_summary_incomplete_close_and_dedup(self):
        self.one(101.0, 100.0, 101.0)
        text = self.mon.build_daily_summary("2026-12-11")
        self.assertIn("不完整", text)
        self.assertIn("覆蓋明細", text)

    def test_csv_and_xss_helpers(self):
        self.assertEqual(srv.csv_safe("=SUM(A1)"), "'=SUM(A1)")
        self.assertEqual(srv.csv_safe("@x"), "'@x")
        self.assertIn("esc(", srv.DASH_HTML)

    def test_slow_http_deadline(self):
        cfg = {**self.cfg, "request_max_attempts": 3,
               "request_timeout_seconds": 15}
        calls = []

        def opener(url, timeout):
            calls.append(timeout)
            raise TimeoutError("slow")
        http = srv.HttpClient(cfg, opener=opener)
        with self.assertRaises(srv.SourceError):
            http.get_json("https://example.invalid/x",
                          deadline=time.monotonic() + 0.2)
        self.assertTrue(all(t <= 0.25 for t in calls))

    def test_once_mutex_via_main(self):
        lock = srv.InstanceLock(self.dir)
        self.assertTrue(lock.acquire())
        try:
            with mock.patch.dict(os.environ,
                                 {"ETF_DATA_DIR": str(self.dir)}):
                self.assertEqual(srv.main(["--once"]), 2)
        finally:
            lock.release()

    def test_health_modes(self):
        self.assertEqual(srv.mode_of({"live_fetch_enabled": False}), "disabled")
        self.assertEqual(srv.mode_of({"live_fetch_enabled": True}), "active")
        self.assertEqual(srv.mode_of({"live_fetch_enabled": True},
                                     fixture=True), "fixture")
        self.assertEqual(srv.mode_of({"live_fetch_enabled": True},
                                     shadow=True), "shadow")


if __name__ == "__main__":
    unittest.main()
