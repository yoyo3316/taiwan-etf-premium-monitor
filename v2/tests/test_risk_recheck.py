"""v2.2 remaining-risk recheck: fixtures/mock/fake clock/temp SQLite only.

No real TWSE/Telegram/Oracle network. Subprocess cases run backup.sh,
restore.sh and update.sh only inside TemporaryDirectory with
SKIP_SYSTEMCTL=1 and a loopback fake health endpoint.
"""
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "oracle-retry"))
import server as srv  # noqa: E402
import launch_retry as lr  # noqa: E402
from test_v21 import FRI, MonitorCase, etf_row, payload, quote  # noqa: E402

TZ = srv.TZ
ROOT = Path(__file__).resolve().parents[2]


class RecheckCase(MonitorCase):
    def sender(self, send_fn, **over):
        s = srv.OutboxSender(self.mon, send_fn=send_fn)
        s.cfg = {**self.cfg, "telegram_min_send_interval_seconds": 0, **over}
        return s

    def db_rows(self, sql, args=()):
        c = sqlite3.connect(self.dir / "monitor.db")
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(sql, args)]
        finally:
            c.close()

    def failing(self, now, shadow=False):
        self.now = now

        def boom(deadline):
            raise srv.SourceError("HTTP 502 (fixture)")
        return self.mon.run_cycle(
            now=now, shadow=shadow,
            fetchers={"all_etf": boom, "quotes": lambda c, d: {}})


class Test1OutboxRecovery(RecheckCase):
    def test_delivery_recovery_not_duplicated_by_same_cycle_expansion(self):
        # first_breach expires unsent; 31 min later expansion fires in the
        # same cycle that would also generate delivery_recovery. Only one
        # notification for the same code/cycle may be enqueued.
        self.one(103.5, 100.0, 103.5)
        c = sqlite3.connect(self.dir / "monitor.db")
        c.execute("UPDATE outbox SET status='expired',"
                  "delivery_state='expired'")
        c.commit(); c.close()
        r = self.one(104.6, 100.0, 104.6, now=FRI + timedelta(minutes=31))
        self.assertEqual(self.events(r), ["expansion"])
        pending = [o for o in self.outbox() if o["status"] == "pending"]
        self.assertEqual([o["event_type"] for o in pending], ["expansion"])

    def test_delivery_recovery_pending_then_sent_blocks_regeneration(self):
        self.cfg["outbox_market_event_ttl_seconds"] = 300
        self.mon.cfg = self.cfg
        t0 = datetime(2026, 12, 11, 9, 10, tzinfo=TZ)
        self.one(103.5, 100.0, 103.5, now=t0)
        down = self.sender(lambda t: (False, None, "timeout", None))
        down.pump_once(now=t0 + timedelta(minutes=6))  # expires original
        r = self.one(103.6, 100.0, 103.6, now=t0 + timedelta(minutes=7))
        self.assertEqual(self.events(r), ["delivery_recovery"])
        # pending delivery_recovery blocks another one next cycle
        r = self.one(103.7, 100.0, 103.7, now=t0 + timedelta(minutes=8))
        self.assertEqual(r["events"], [])
        sent = []
        up = self.sender(lambda t: (sent.append(t) or (True, "7", None, None)))
        up.pump_once(now=t0 + timedelta(minutes=9))
        self.assertEqual(len(sent), 1)
        # sent blocks regeneration while still breaching at same level
        r = self.one(103.8, 100.0, 103.8, now=t0 + timedelta(minutes=10))
        self.assertEqual(r["events"], [])
        ids = [o["event_id"] for o in self.outbox()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_sending_reclaim_waits_for_claim_age_not_created_age(self):
        # Event created long ago, claimed just now (next_retry_at is the
        # claim timestamp while status='sending'): a concurrent/restarted
        # pump must not reclaim and resend it immediately.
        self.one(104.0, 100.0, 104.0)
        now = FRI + timedelta(minutes=10)
        c = sqlite3.connect(self.dir / "monitor.db")
        c.execute("UPDATE outbox SET status='sending',"
                  "delivery_state='sending',next_retry_at=?",
                  (now.isoformat(),))
        c.commit(); c.close()
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        self.assertFalse(s.pump_once(now=now + timedelta(seconds=30)))
        self.assertEqual(sent, [])
        self.assertEqual(self.outbox()[0]["status"], "sending")
        # After the reclaim window from claim time it is retried once.
        s.pump_once(now=now + timedelta(seconds=121))
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.outbox()[0]["status"], "sent")


class Test2ShadowIsolation(RecheckCase):
    def test_shadow_leaves_formal_tables_and_snapshot_untouched(self):
        self.one(104.0, 100.0, 104.0)  # formal lock + outbox + ticks
        before = {t: self.db_rows(f"SELECT * FROM {t} ORDER BY 1,2")
                  for t in ("alert_state", "outbox", "ticks", "etf_universe",
                            "cycle_stats", "heartbeats")}
        latest_before = (self.dir / "latest.json").read_text()
        r = self.one(96.0, 100.0, 96.0, code="0056",
                     now=FRI + timedelta(minutes=1), shadow=True)
        self.assertEqual(self.events(r), ["first_breach"])  # computed only
        after = {t: self.db_rows(f"SELECT * FROM {t} ORDER BY 1,2")
                 for t in before}
        self.assertEqual(before, after)
        self.assertEqual((self.dir / "latest.json").read_text(), latest_before)
        self.assertTrue((self.dir / "shadow-latest.json").exists())
        self.assertEqual(len(self.db_rows("SELECT * FROM shadow_events")), 1)
        # sender in shadow_mode never sends the formal legacy outbox
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)),
                        shadow_mode=True)
        self.assertFalse(s.pump_once(now=FRI + timedelta(minutes=2)))
        self.assertEqual(sent, [])

    def test_shadow_does_not_pollute_system_alert_flags(self):
        self.one(101.0, 100.0, 101.0)
        self.failing(FRI + timedelta(minutes=1))
        self.failing(FRI + timedelta(minutes=2))  # system_error active
        self.assertTrue(self.mon._system_alert_active)
        # shadow success must not clear the formal flag nor enqueue recovery
        self.one(101.0, 100.0, 101.0, now=FRI + timedelta(minutes=3),
                 shadow=True)
        self.assertTrue(self.mon._system_alert_active)
        self.assertNotIn("system_recovery",
                         [o["event_type"] for o in self.outbox()])
        # formal success still sends the recovery notification
        self.one(101.0, 100.0, 101.0, now=FRI + timedelta(minutes=4))
        self.assertIn("system_recovery",
                      [o["event_type"] for o in self.outbox()])

    def test_shadow_failures_and_coverage_do_not_suppress_formal_alerts(self):
        rows = [etf_row(f"{i:04d}", 100.0, 100.0) for i in range(100)]
        self.cycle(rows, {f"{i:04d}": quote(100.0) for i in range(100)})
        # shadow critical-coverage cycle: no formal flag, no system_error
        half = rows[:50]
        self.cycle(half, {f"{i:04d}": quote(100.0) for i in range(50)},
                   now=FRI + timedelta(minutes=1), shadow=True)
        self.assertFalse(self.mon._coverage_alert_active)
        self.assertEqual(self.mon.consecutive_failures, 0)
        self.assertNotIn("system_error",
                         [o["event_type"] for o in self.outbox()])
        # shadow source failures do not count toward the formal threshold
        self.failing(FRI + timedelta(minutes=2), shadow=True)
        self.failing(FRI + timedelta(minutes=3), shadow=True)
        self.assertEqual(self.mon.consecutive_failures, 0)
        self.assertEqual(self.db_rows("SELECT * FROM errors"), [])
        # formal critical coverage still alerts
        self.cycle(half, {f"{i:04d}": quote(100.0) for i in range(50)},
                   now=FRI + timedelta(minutes=4))
        self.assertIn("system_error",
                      [o["event_type"] for o in self.outbox()])

    def test_shadow_payload_and_seen_times_do_not_poison_formal_cycle(self):
        # Shadow sees payload P first; the formal cycle with the same
        # payload must still persist ticks (not "identical, skip").
        self.one(101.0, 100.0, 101.0, shadow=True)
        self.assertEqual(self.db_rows("SELECT * FROM ticks"), [])
        self.one(101.0, 100.0, 101.0, now=FRI)  # identical payload, formal
        self.assertEqual(len(self.db_rows("SELECT * FROM ticks")), 1)


class Test3TradeTimeSemantics(RecheckCase):
    def test_unverified_semantics_does_not_block_but_unverified_status_does(self):
        # Current design (documented remaining risk): t semantics
        # 'unverified' only disables the trade-iNAV time-diff check; a
        # same-day z price still alerts even if t is old. This test pins
        # that behaviour so the risk is explicit, not accidental.
        q = quote(104.0)
        q["trade_time"] = "09:01:00"
        q["quote_time"] = "09:01:00"
        q["trade_time_semantics"] = "unverified"
        r = self.cycle([etf_row("0050", 104.0, 100.0)], {"0050": q})
        self.assertEqual(self.events(r), ["first_breach"])
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["etfs"][0]["trade_time_semantics"], "unverified")
        # status='unverified' (no quote at all) never alerts
        r = self.cycle([etf_row("0056", 104.0, 100.0)], {},
                       now=FRI + timedelta(minutes=1))
        self.assertEqual(r["events"], [])
        # verified_trade semantics with a large diff does block
        q2 = quote(104.0, when=FRI + timedelta(minutes=2))
        q2["trade_time_semantics"] = "verified_trade"
        q2["trade_time"] = (FRI - timedelta(seconds=300)).strftime("%H:%M:%S")
        q2["quote_time"] = q2["trade_time"]
        r = self.cycle([etf_row("0057", 104.0, 100.0,
                                when=FRI + timedelta(minutes=2))],
                       {"0057": q2}, now=FRI + timedelta(minutes=2))
        self.assertEqual(r["events"], [])


class Test4SourceRecovery(RecheckCase):
    def test_long_failure_stale_recovery_no_alert_fresh_reverified(self):
        self.cfg["outbox_market_event_ttl_seconds"] = 300
        self.mon.cfg = self.cfg
        t0 = datetime(2026, 12, 11, 9, 10, tzinfo=TZ)
        self.one(103.5, 100.0, 103.5, now=t0)  # breach, lock, pending
        for i in range(1, 6):  # long source outage
            r = self.failing(t0 + timedelta(minutes=i))
            self.assertEqual(r["events"], [])
            self.assertEqual(r["source_state"], "source_error")
        snap = json.loads((self.dir / "latest.json").read_text())
        self.assertEqual(snap["source_state"], "source_error")
        self.assertIsNotNone(snap["snapshot_age_seconds"])
        types = [o["event_type"] for o in self.outbox()]
        self.assertEqual(types.count("system_error"), 1)  # 30-min dedup
        # pending market event expires during the outage, never sent stale
        sent = []
        s = self.sender(lambda t: (sent.append(t) or (True, "1", None, None)))
        s.pump_once(now=t0 + timedelta(minutes=6))
        self.assertEqual(sent, [sent[0]] if sent else [])
        market = [o for o in self.outbox()
                  if o["event_type"] == "first_breach"][0]
        self.assertEqual(market["status"], "expired")
        # recovery with stale iNAV data: no market alert from old snapshot
        stale = etf_row("0050", 103.6, 100.0, when=t0 + timedelta(minutes=7))
        stale["j"] = (t0 - timedelta(seconds=700)).strftime("%H:%M:%S")
        r = self.cycle([stale], {"0050": quote(103.6, when=t0 + timedelta(minutes=7))},
                       now=t0 + timedelta(minutes=7))
        self.assertEqual([e for e in self.events(r)
                          if e != "system_recovery"], [])
        # recovery with fresh verified data still breaching: exactly one
        # delivery_recovery with current data, lock preserved
        r = self.one(103.6, 100.0, 103.6, now=t0 + timedelta(minutes=8))
        self.assertEqual(self.events(r), ["delivery_recovery"])
        r = self.one(103.6, 100.0, 103.6, now=t0 + timedelta(minutes=9))
        self.assertEqual(r["events"], [])


class Test5SqliteResilience(RecheckCase):
    def test_disk_full_rollback_keeps_prior_data_and_integrity(self):
        p = self.dir / "full.db"
        c = srv.open_db(p)
        try:
            c.execute("CREATE TABLE marker(x)")
            c.execute("INSERT INTO marker VALUES('keep')")
            c.commit()
            pages = c.execute("PRAGMA page_count").fetchone()[0]
            c.execute(f"PRAGMA max_page_count={pages}")
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("BEGIN")
                c.execute("INSERT INTO marker VALUES(zeroblob(2000000))")
                c.commit()
            c.rollback()
            self.assertEqual([r[0] for r in c.execute("SELECT x FROM marker")],
                             ["keep"])
            self.assertEqual(
                c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            c.close()

    def test_migration_failure_raises_and_old_data_usable(self):
        p = self.dir / "mig.db"
        c = sqlite3.connect(p)
        try:
            c.execute("CREATE TABLE marker(x)")
            c.execute("INSERT INTO marker VALUES('keep')")
            c.execute("CREATE VIEW outbox AS SELECT 1 AS event_id")
            c.commit()
            with self.assertRaises(sqlite3.Error):
                srv.migrate(c)
            self.assertEqual([r[0] for r in c.execute("SELECT x FROM marker")],
                             ["keep"])
            ver = c.execute(
                "SELECT MAX(version) FROM schema_version").fetchone()[0]
            self.assertIsNone(ver)  # not marked migrated
        finally:
            c.close()

    def test_migration_adds_columns_preserving_outbox_row(self):
        p = self.dir / "old.db"
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE schema_version(version INT PRIMARY KEY)")
        c.execute("INSERT INTO schema_version VALUES(3)")
        c.execute("CREATE TABLE alert_state(trading_date TEXT, code TEXT,"
                  " direction TEXT, state TEXT, first_breach_at TEXT,"
                  " last_notified_pd REAL, last_notified_at TEXT,"
                  " urgent_notified INT, recovery_count INT, updated_at TEXT,"
                  " PRIMARY KEY(trading_date, code))")
        c.execute("CREATE TABLE outbox(event_id TEXT PRIMARY KEY,"
                  " event_type TEXT, etf_code TEXT, trading_date TEXT,"
                  " severity TEXT, created_at TEXT, expires_at TEXT,"
                  " status TEXT, attempts INT, next_retry_at TEXT,"
                  " sent_at TEXT, telegram_message_id TEXT, last_error TEXT,"
                  " payload_text TEXT)")
        c.execute("INSERT INTO outbox(event_id,event_type,status)"
                  " VALUES('e1','first_breach','pending')")
        c.commit(); c.close()
        c = srv.open_db(p)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(outbox)")}
            self.assertIn("delivery_state", cols)
            self.assertEqual(
                c.execute("SELECT status FROM outbox WHERE event_id='e1'")
                .fetchone()[0], "pending")
            self.assertEqual(
                c.execute("SELECT MAX(version) FROM schema_version")
                .fetchone()[0], srv.SCHEMA_VERSION)
        finally:
            c.close()

    def test_backup_db_atomic_integrity_no_tmp_left(self):
        self.one(104.0, 100.0, 104.0)
        dest = srv.backup_db(self.dir / "monitor.db", self.dir / "backups")
        self.assertEqual(srv.integrity_check(dest), "ok")
        leftovers = [f.name for f in (self.dir / "backups").iterdir()
                     if ".tmp" in f.name]
        self.assertEqual(leftovers, [])

    def _run_script(self, script, args, env):
        return subprocess.run(["bash", str(script), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def test_backup_restore_scripts_roundtrip_and_rejections(self):
        data = self.dir / "data"; data.mkdir()
        backups = self.dir / "backups"
        db = data / "monitor.db"
        c = srv.open_db(db)
        c.execute("CREATE TABLE marker(x)")
        c.execute("INSERT INTO marker VALUES('v1')")
        c.commit(); c.close()
        env = {**os.environ, "ETF_DATA_DIR": str(data),
               "BACKUP_DIR": str(backups), "SKIP_SYSTEMCTL": "1",
               "ETF_APP_DIR": str(ROOT)}
        r = self._run_script(ROOT / "v2/scripts/backup.sh", [], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        backup_file = Path(r.stdout.strip().splitlines()[-1])
        self.assertTrue(backup_file.exists())
        # mutate live DB, then restore
        c = sqlite3.connect(db)
        c.execute("UPDATE marker SET x='v2'"); c.commit(); c.close()
        r = self._run_script(ROOT / "v2/scripts/restore.sh",
                             ["--yes", str(backup_file)], env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        c = sqlite3.connect(db)
        self.assertEqual(c.execute("SELECT x FROM marker").fetchone()[0], "v1")
        c.close()
        self.assertTrue(list(data.glob("monitor.db.pre-restore-*")))
        # corrupt backup rejected, live DB untouched
        bad = self.dir / "monitor-20990101-000000.db"
        bad.write_bytes(b"not a database at all" * 100)
        r = self._run_script(ROOT / "v2/scripts/restore.sh",
                             ["--yes", str(bad)], env)
        self.assertNotEqual(r.returncode, 0)
        c = sqlite3.connect(db)
        self.assertEqual(c.execute("SELECT x FROM marker").fetchone()[0], "v1")
        c.close()
        # newer-schema backup rejected by the compatibility gate
        newer = self.dir / "monitor-20990102-000000.db"
        shutil.copy(backup_file, newer)
        c = sqlite3.connect(newer)
        c.execute("INSERT OR REPLACE INTO schema_version VALUES(999)")
        c.commit(); c.close()
        r = self._run_script(ROOT / "v2/scripts/restore.sh",
                             ["--yes", str(newer)], env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema", r.stdout + r.stderr)


class _HealthHandler(BaseHTTPRequestHandler):
    version = "2.2.0"

    def do_GET(self):
        body = json.dumps({"ok": True, "version": self.version}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Test6UpdateScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.health = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
        threading.Thread(target=self.health.serve_forever, daemon=True).start()
        self.addCleanup(self.health.shutdown)

    def _git(self, repo, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        return subprocess.run(["git", "-C", str(repo), *args], env=env,
                              capture_output=True, text=True, check=True)

    def _build(self, mutate):
        """Temp repo (old -> new commit) + temp APP/DATA/BACKUP dirs."""
        repo = self.base / "repo"
        shutil.copytree(ROOT / "v2", repo / "v2",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self._git(repo, "init", "-q")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "old")
        old_commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        mutate(repo)
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "new")
        new_commit = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        self._git(repo, "checkout", "-q", old_commit)
        app = self.base / "app"
        shutil.copytree(ROOT / "v2", app / "v2",
                        ignore=shutil.ignore_patterns("__pycache__"))
        #現場 custom config that rollback must restore exactly
        cfg = json.loads((app / "v2/config.json").read_text())
        cfg["cooldown_minutes"] = 45
        (app / "v2/config.json").write_text(json.dumps(cfg))
        (app / "v2/.deployed-commit").write_text(old_commit + "\n")
        data = self.base / "data"; data.mkdir()
        c = srv.open_db(data / "monitor.db")
        c.execute("CREATE TABLE marker(x)")
        c.execute("INSERT INTO marker VALUES('keep')")
        c.commit(); c.close()
        bindir = self.base / "bin"; bindir.mkdir()
        fake_sleep = bindir / "sleep"
        fake_sleep.write_text("#!/bin/sh\nexit 0\n")
        fake_sleep.chmod(0o755)
        env = {**os.environ,
               "PATH": f"{bindir}:{os.environ['PATH']}",
               "ETF_REPO_DIR": str(repo), "APP_DIR": str(app),
               "ETF_DATA_DIR": str(data),
               "BACKUP_DIR": str(self.base / "backups"),
               "ENV_FILE": str(self.base / "etf.env"),
               "SKIP_SYSTEMCTL": "1", "ETF_UPDATE_NO_FETCH": "1",
               "HEALTH_LIVE_URL":
                   f"http://127.0.0.1:{self.health.server_address[1]}/health/live"}
        (self.base / "etf.env").write_text("PLACEHOLDER=1\n")
        return repo, app, data, env, old_commit, new_commit

    def _marker(self, data):
        c = sqlite3.connect(data / "monitor.db")
        try:
            return c.execute("SELECT x FROM marker").fetchone()[0]
        finally:
            c.close()

    def test_update_health_failure_rolls_back_program_config_and_db(self):
        def mutate(repo):
            p = repo / "v2/server.py"
            p.write_text(p.read_text().replace(
                'VERSION = "2.2.0"', 'VERSION = "9.9.9"'))
        repo, app, data, env, old, new = self._build(mutate)
        _HealthHandler.version = "2.2.0"  # old service still answering
        r = subprocess.run(["bash", str(ROOT / "v2/scripts/update.sh"), new],
                           env=env, capture_output=True, text=True, timeout=300)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('VERSION = "2.2.0"', (app / "v2/server.py").read_text())
        cfg = json.loads((app / "v2/config.json").read_text())
        self.assertEqual(cfg["cooldown_minutes"], 45)  #現場 config restored
        self.assertEqual((app / "v2/.deployed-commit").read_text().strip(), old)
        self.assertEqual(self._marker(data), "keep")
        self.assertEqual(
            self._git(repo, "rev-parse", "HEAD").stdout.strip(), old)
        self.assertTrue(list((self.base / "backups").glob("*pre-update*")))

    def test_update_success_and_notify_gate(self):
        def mutate(repo):
            p = repo / "v2/server.py"
            p.write_text(p.read_text().replace(
                'VERSION = "2.2.0"', 'VERSION = "9.9.9"'))
        repo, app, data, env, old, new = self._build(mutate)
        _HealthHandler.version = "9.9.9"
        r = subprocess.run(["bash", str(ROOT / "v2/scripts/update.sh"), new],
                           env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('VERSION = "9.9.9"', (app / "v2/server.py").read_text())
        self.assertEqual((app / "v2/.deployed-commit").read_text().strip(), new)
        self.assertEqual(self._marker(data), "keep")
        # target config with notify_enabled=true must be refused pre-switch
        def mutate2(repo):
            p = repo / "v2/config.json"
            cfg = json.loads(p.read_text()); cfg["notify_enabled"] = True
            p.write_text(json.dumps(cfg))
        self.tmp.cleanup(); self.setUp()
        repo, app, data, env, old, new = self._build(mutate2)
        _HealthHandler.version = "2.2.0"
        r = subprocess.run(["bash", str(ROOT / "v2/scripts/update.sh"), new],
                           env=env, capture_output=True, text=True, timeout=300)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("notify_enabled", r.stdout + r.stderr)
        cfg = json.loads((app / "v2/config.json").read_text())
        self.assertEqual(cfg["cooldown_minutes"], 45)  # untouched
        self.assertEqual(self._marker(data), "keep")


def _resp(data):
    return SimpleNamespace(data=data)


def _inst(id="ocid1.instance.oc1..aaaa1111bbbb2222", state="RUNNING"):
    return SimpleNamespace(id=id, lifecycle_state=state,
                           display_name="etf-monitor")


class _FakeCompute:
    def __init__(self, existing=None, outcomes=None):
        self.existing = list(existing or [])
        self.outcomes = list(outcomes or [])
        self.launch_calls = []
        self.list_calls = 0

    def list_instances(self, compartment_id, **kw):
        self.list_calls += 1
        return _resp(list(self.existing))

    def launch_instance(self, details, opc_retry_token=None):
        self.launch_calls.append(opc_retry_token)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        self.existing.append(out)
        return _resp(out)

    def list_boot_volumes(self, compartment_id, **kw):
        return _resp([])

    def list_boot_volume_attachments(self, compartment_id, **kw):
        return _resp([])


class Test7OracleRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.state = str(d / "state.json")
        self.log = str(d / "retry.log")
        self.token = str(d / "retry-token.json")
        self.pubkey = str(d / "key.pub")
        Path(self.pubkey).write_text("ssh-ed25519 AAAATESTKEY t@example\n")

    def runner(self, compute):
        return lr.RetryRunner(
            compute=compute, details_factory=lambda k: {"ssh": k},
            sleep=lambda s: None, state_path=self.state, log_path=self.log,
            token_path=self.token, ssh_pubkey_path=self.pubkey)

    def test_concurrent_runner_blocked_by_lock_no_duplicate_launch(self):
        compute = _FakeCompute(outcomes=[_inst()])
        lock_fh = open(self.state + ".lock", "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.runner(compute).run(), 2)
        finally:
            lock_fh.close()
        self.assertEqual(compute.launch_calls, [])
        self.assertEqual(compute.list_calls, 0)
        # after the lock is released a normal run proceeds
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(len(compute.launch_calls), 1)

    def test_multiple_existing_warns_and_never_launches(self):
        compute = _FakeCompute(existing=[_inst(), _inst(
            id="ocid1.instance.oc1..cccc3333dddd4444")])
        self.assertEqual(self.runner(compute).run(), 0)
        self.assertEqual(compute.launch_calls, [])
        self.assertIn("WARNING", Path(self.log).read_text())


class Test8SafeDefaults(RecheckCase):
    def test_shipped_and_program_defaults_are_safe(self):
        shipped = json.loads((ROOT / "v2/config.json").read_text())
        for key in ("live_fetch_enabled", "notify_enabled", "shadow_mode",
                    "test_notify_enabled", "delayed_alert_enabled"):
            self.assertIs(shipped[key], False, key)
        self.assertIs(srv.DEFAULT_CONFIG["live_fetch_enabled"], False)
        self.assertFalse(srv.effective_notify(srv.DEFAULT_CONFIG))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LIVE_FETCH_ENABLED", None)
            os.environ.pop("NOTIFY_ENABLED", None)
            cfg = srv.load_config(ROOT / "v2/config.json")
        self.assertFalse(cfg["live_fetch_enabled"])
        self.assertFalse(srv.effective_notify(cfg))

    def test_env_kill_switch_disables_live_and_notify(self):
        p = self.dir / "cfg.json"
        p.write_text(json.dumps({"live_fetch_enabled": True,
                                 "notify_enabled": True}))
        with mock.patch.dict(os.environ, {"LIVE_FETCH_ENABLED": "0",
                                          "NOTIFY_ENABLED": "false"}):
            cfg = srv.load_config(p)
        self.assertFalse(cfg["live_fetch_enabled"])
        self.assertFalse(srv.effective_notify(cfg))
        # case-insensitive explicit values, both directions
        with mock.patch.dict(os.environ, {"LIVE_FETCH_ENABLED": "FALSE",
                                          "NOTIFY_ENABLED": "No"}):
            cfg = srv.load_config(p)
        self.assertFalse(cfg["live_fetch_enabled"])
        self.assertFalse(srv.effective_notify(cfg))

    def test_all_network_entries_blocked_when_disabled(self):
        cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": False,
               "notify_enabled": False}
        mon = srv.Monitor(cfg, self.dir, clock=lambda: FRI)
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("network!")) as m:
            self.assertFalse(mon.run_cycle(now=FRI)["ok"])
            with self.assertRaises(srv.SourceError):
                srv.fetch_all_etf(mon.http)
            with self.assertRaises(srv.SourceError):
                srv.fetch_quotes(mon.http, ["0050"], cfg)
            with self.assertRaises(srv.SourceError):
                mon.http.get_json("https://example.invalid/x")
            srv._holiday_cache.pop(2026, None)
            self.assertEqual(srv.fetch_holidays(2026, http=mon.http),
                             srv.fallback_holidays(2026))
            self.assertFalse(mon.maybe_daily_summary(
                datetime(2026, 12, 11, 13, 40, tzinfo=TZ)))
            s = srv.OutboxSender(mon, send_fn=lambda t: (True, "1", None, None))
            self.assertFalse(s.pump_once(now=FRI))
            m.assert_not_called()


if __name__ == "__main__":
    unittest.main()
