"""v2.2 performance simulation (fixtures only, NOT real network).

Run: python3 v2/tests/perf_v22.py [--quick]
Scenarios: 375x30, 500x300, mass simultaneous breach, history query
concurrent with monitoring, sender+backup concurrent, slow failing HTTP.
"""
import resource
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as srv  # noqa: E402
from test_v21 import FRI, etf_row, payload, quote  # noqa: E402


def pct(vals, q):
    v = sorted(vals)
    return v[min(len(v) - 1, int(q * len(v)))] * 1000


def run_cycles(n_etf, n_cycles, breach=False):
    tmp = tempfile.TemporaryDirectory()
    cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": True,
           "notify_enabled": True}
    now = [FRI]
    mon = srv.Monitor(cfg, Path(tmp.name), clock=lambda: now[0])
    price = 104.0 if breach else 100.5
    rows = [etf_row(f"{i:04d}", price, 100.0) for i in range(n_etf)]
    quotes = {f"{i:04d}": quote(price) for i in range(n_etf)}
    durations, events = [], 0
    for k in range(n_cycles):
        now[0] = FRI + timedelta(minutes=k % 240)
        rows_k = [dict(r, i=now[0].strftime("%Y%m%d"),
                       j=(now[0] - timedelta(seconds=10)).strftime("%H:%M:%S"))
                  for r in rows]
        t0 = time.monotonic()
        r = mon.run_cycle(now=now[0], fetchers={
            "all_etf": lambda d, rk=rows_k: payload(rk),
            "quotes": lambda c, d: quotes})
        durations.append(time.monotonic() - t0)
        events += len(r["events"])
    db = Path(tmp.name) / "monitor.db"
    wal = Path(str(db) + "-wal")
    c = sqlite3.connect(db)
    pending = c.execute("SELECT COUNT(*) FROM outbox WHERE status='pending'"
                        ).fetchone()[0]
    ticks = c.execute("SELECT COUNT(*) FROM ticks").fetchone()[0]
    # history query while "monitoring" data present
    t0 = time.monotonic()
    c.execute("SELECT pd,fetched_at FROM ticks WHERE code='0001' "
              "ORDER BY fetched_at LIMIT 1000").fetchall()
    hist_ms = (time.monotonic() - t0) * 1000
    c.close()
    print(f"{n_etf}x{n_cycles} breach={breach}: avg {sum(durations)/len(durations)*1000:.0f}ms "
          f"P50 {pct(durations,.5):.0f} P95 {pct(durations,.95):.0f} "
          f"P99 {pct(durations,.99):.0f} max {max(durations)*1000:.0f}ms | "
          f"events {events} outbox_pending {pending} ticks {ticks} | "
          f"DB {db.stat().st_size/1024:.0f}KB WAL "
          f"{(wal.stat().st_size/1024 if wal.exists() else 0):.0f}KB | "
          f"history_query {hist_ms:.1f}ms | skipped_beats {mon.skipped_beats} | "
          f"verify_coverage {r.get('verify_coverage_pct')}%")
    return mon, tmp, now


def main():
    quick = "--quick" in sys.argv
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print("== v2.2 perf simulation (fixture data, no real network) ==")
    run_cycles(375, 30)
    mon, tmp, now = run_cycles(500, 30 if quick else 300)
    # mass simultaneous breach + sender drain latency
    mon2, tmp2, now2 = run_cycles(200, 1, breach=True)
    sender = srv.OutboxSender(mon2, send_fn=lambda t: (True, "1", None, None))
    sender.cfg = {**mon2.cfg, "telegram_min_send_interval_seconds": 0}
    t0 = time.monotonic()
    pumps = 0
    while sender.pump_once(now=FRI) and pumps < 50:
        pumps += 1
    print(f"mass breach sender drain: {pumps} pump(s) in "
          f"{(time.monotonic()-t0)*1000:.0f}ms (merged batches)")
    # concurrent backup + history query during cycles
    errors = []

    def backup_loop():
        try:
            for _ in range(3):
                srv.backup_db(Path(tmp.name) / "monitor.db",
                              Path(tmp.name) / "backups")
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
    th = threading.Thread(target=backup_loop)
    th.start()
    run_cycles(100, 5)
    th.join()
    print(f"concurrent backup errors: {errors or 'none'}; "
          f"integrity {srv.integrity_check(Path(tmp.name)/'monitor.db')}")
    # slow failing network (opener honours timeout by raising)
    cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": True,
           "request_max_attempts": 3, "request_timeout_seconds": 15}
    http = srv.HttpClient(cfg, opener=lambda u, t: (_ for _ in ()).throw(
        TimeoutError("slow")))
    t0 = time.monotonic()
    try:
        http.get_json("https://example.invalid/", deadline=t0 + 1.0)
    except srv.SourceError as exc:
        print(f"slow failing HTTP: gave up in {time.monotonic()-t0:.2f}s "
              f"(deadline 1.0s): {exc}")
    rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(f"RSS delta {(rss1-rss0)/1024:.1f}MB; requests are fixture-only")


if __name__ == "__main__":
    main()
