"""Coverage mock tests: synthetic 375-ETF universe, fake transport only.

No real network: every HttpClient gets an injected opener, and
urllib.request.urlopen is patched to explode for the whole module.
live_fetch_enabled stays False in config.json / DEFAULT_CONFIG; the
injected opener is the existing test-only path in HttpClient._raw_get.

Scenarios measured (request counts + verified coverage are real counts
from running verification_plan / fetch_quotes / apply_verification):
  S0 baseline          batch=20, max_batches=12, budget=30/min (shipped)
  S1 raise batch cap   batch=20, max_batches=19, budget=30/min (config only)
  S2 larger batches    batch=50, max_batches=8,  budget=30/min (config only,
                       IF the licensed source accepts 50 codes/request)
  S3 exchange-aware    simulated grouping by known exchange (NOT in
                       production fetch_quotes; test-side simulator)
  S4 parallel batches  simulated ThreadPool fetch (NOT in production;
                       production fetch_quotes is sequential)
  S5 tiered/rotation   priority + rotation under the shipped 240 cap

Latency numbers are deterministic arithmetic on an assumed per-request
latency (labelled simulated), except S4 which sleeps 50ms/request in the
fake transport to compare sequential vs parallel makespan.
"""
import json
import math
import sys
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as srv  # noqa: E402

TZ = srv.TZ
NOW = datetime(2026, 12, 11, 10, 0, 0, tzinfo=TZ)  # Friday, open session
N = 375


def make_codes(n=N):
    return [f"E{i:04d}" for i in range(n)]


def make_rows(codes):
    """Eligible rows: status ok, file pd +0.5% (no breach, not near)."""
    return [{"code": c, "status": "ok", "file_pd": Decimal("0.5"),
             "estimated_nav": Decimal("100"), "file_price": Decimal("100.5"),
             "data_time_iso": NOW.isoformat(), "issues": [],
             "verified": False, "live_price": None, "market_price": None,
             "premium_discount_pct": Decimal("0.5"),
             "alert_direction": None, "price_source": "all_etf",
             "last_verified_at": None} for c in codes]


class FakeTransport:
    """Injected opener. A code only answers under its own exchange prefix,
    mirroring fetch_quotes' tse-then-otc retry for unknown exchange."""

    def __init__(self, exchange_by_code, no_trade=(), missing=()):
        self.exchange_by_code = exchange_by_code
        self.no_trade = set(no_trade)
        self.missing = set(missing)
        self.calls = []          # (kind, prefix, n_codes)
        self.lock = threading.Lock()

    def __call__(self, url, timeout):
        with self.lock:
            if "all_etf" in url:
                self.calls.append(("all_etf", None, 0))
                rows = [{"a": c, "b": f"ETF{c}", "e": "100.5", "f": "100",
                         "g": "0.5", "h": "", "i": "20261211",
                         "j": "09:59:50",
                         "exchange": self.exchange_by_code[c]}
                        for c in self.exchange_by_code]
                return 200, {}, json.dumps(
                    {"a1": [{"msgArray": rows}]}).encode()
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            entries = qs["ex_ch"][0].split("|")       # tse_E0001.tw
            parsed = [(e.split("_")[0], e.split("_")[1][:-3])
                      for e in entries]
            self.calls.append(("quote", parsed[0][0], len(parsed)))
            msg = []
            for prefix, code in parsed:
                if self.exchange_by_code.get(code) != prefix:
                    continue                          # wrong exchange: absent
                if code in self.missing:
                    continue                          # absent from response
                msg.append({"c": code,
                            "z": "" if code in self.no_trade else "100.5",
                            "o": "100.5", "y": "100",
                            "d": "20261211", "t": "09:59:55"})
            return 200, {}, json.dumps({"msgArray": msg}).encode()

    @property
    def total_requests(self):
        return len(self.calls)

    @property
    def quote_requests(self):
        return sum(1 for k, _, _ in self.calls if k == "quote")


def run_scenario(label, cfg_over, tse_count, n=N, no_trade=0, missing=0,
                 deadline_seconds=45):
    codes = make_codes(n)
    exchange = {c: ("tse" if i < tse_count else "otc")
                for i, c in enumerate(codes)}
    transport = FakeTransport(
        exchange, no_trade=codes[n - no_trade:] if no_trade else (),
        missing=codes[n - no_trade - missing:n - no_trade] if missing else ())
    cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": False,
           "notify_enabled": False, **cfg_over}
    rows = make_rows(codes)
    planned, _, plan = srv.verification_plan(rows, set(), cfg, 0)
    http = srv.HttpClient(cfg, opener=transport)
    deadline = time.monotonic() + deadline_seconds
    srv.fetch_all_etf(http, deadline=deadline)        # 1 request, as in cycle
    quotes = srv.fetch_quotes(http, planned, cfg, deadline=deadline)
    out = srv.apply_verification(make_rows(codes), quotes, cfg, NOW)
    verified = sum(1 for r in out if r["verified"])
    m = {"label": label, "n": n, "tse": tse_count, "planned": len(planned),
         "quote_requests": transport.quote_requests,
         "total_requests": transport.total_requests,
         "budget": cfg["request_budget_per_minute"],
         "verified": verified,
         "coverage_pct": round(verified / n * 100, 2),
         "plan": plan}
    print(f"[coverage] {label}: n={n} tse={tse_count} planned={len(planned)} "
          f"quote_req={m['quote_requests']} total_req={m['total_requests']} "
          f"budget={m['budget']} verified={verified} "
          f"coverage={m['coverage_pct']}%")
    return m


def exchange_aware_sim(label, batch, tse_count, n=N, budget=30):
    """S3 simulator (not production code): group by known exchange first,
    so no code is queried under the wrong prefix."""
    codes = make_codes(n)
    exchange = {c: ("tse" if i < tse_count else "otc")
                for i, c in enumerate(codes)}
    transport = FakeTransport(exchange)
    cfg = {**srv.DEFAULT_CONFIG, "live_fetch_enabled": False,
           "quote_batch_size": batch, "request_budget_per_minute": budget}
    http = srv.HttpClient(cfg, opener=transport)
    deadline = time.monotonic() + 45
    srv.fetch_all_etf(http, deadline=deadline)
    quotes = {}
    for prefix in ("tse", "otc"):
        group = [c for c in codes if exchange[c] == prefix]
        for i in range(0, len(group), batch):
            chunk = group[i:i + batch]
            ex_ch = "|".join(f"{prefix}_{c}.tw" for c in chunk)
            url = (f"{srv.TWSE_QUOTE_URL}?ex_ch="
                   f"{urllib.parse.quote(ex_ch, safe='|._')}&json=1&delay=0")
            data = http.get_json(url, deadline=deadline)
            for msg in data.get("msgArray") or []:
                quotes[msg["c"]] = {"price": srv.dec(msg["z"]),
                                    "price_kind": "latest",
                                    "prev_close": srv.dec(msg["y"]),
                                    "open_price": srv.dec(msg["o"]),
                                    "exchange": prefix,
                                    "trade_date": msg["d"],
                                    "trade_time": msg["t"],
                                    "quote_time": msg["t"],
                                    "trade_time_semantics": "unverified"}
    out = srv.apply_verification(make_rows(codes), quotes, cfg, NOW)
    verified = sum(1 for r in out if r["verified"])
    print(f"[coverage] {label}: n={n} tse={tse_count} batch={batch} "
          f"quote_req={transport.quote_requests} "
          f"total_req={transport.total_requests} budget={budget} "
          f"verified={verified} coverage={round(verified / n * 100, 2)}%")
    return {"quote_requests": transport.quote_requests,
            "total_requests": transport.total_requests,
            "verified": verified}


class NoNetworkCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("real network in coverage mock test"))
        patcher.start()
        self.addCleanup(patcher.stop)


class TestShippedDefaults(NoNetworkCase):
    def test_config_and_defaults_unchanged_safe(self):
        cfg = json.loads((Path(__file__).resolve().parents[1]
                          / "config.json").read_text())
        for src in (cfg, srv.DEFAULT_CONFIG):
            self.assertIs(src["live_fetch_enabled"], False)
            self.assertEqual(src["quote_batch_size"], 20)
            self.assertEqual(src["quote_max_batches_per_cycle"], 12)
            self.assertEqual(src["request_budget_per_minute"], 30)
            self.assertEqual(src["cycle_deadline_seconds"], 45)
            self.assertEqual(src["poll_seconds"], 60)
        self.assertIs(cfg["notify_enabled"], False)


class TestBaselineAndConfigSchemes(NoNetworkCase):
    def test_s0_baseline_240_of_375(self):
        m = run_scenario("S0 baseline batch20x12 all-tse", {}, tse_count=375)
        self.assertEqual(m["planned"], 240)           # 12 * 20 plan cap
        self.assertEqual(m["verified"], 240)
        self.assertEqual(m["coverage_pct"], 64.0)
        self.assertEqual(m["total_requests"], 13)     # 1 all_etf + 12 quote
        # Binding constraint is the plan cap, not the 30/min budget:
        # 13 of 30 budget used, yet coverage stops at 64%.
        self.assertLess(m["total_requests"], m["budget"])

    def test_s1_raise_batch_cap_to_19(self):
        over = {"quote_max_batches_per_cycle": 19}    # ceil(375/20)
        m = run_scenario("S1 batch20x19 all-tse", over, tse_count=375)
        self.assertEqual((m["planned"], m["verified"]), (375, 375))
        self.assertEqual(m["total_requests"], 20)     # 1 + 19
        m = run_scenario("S1 batch20x19 mixed 340tse/35otc", over,
                         tse_count=340)
        # tse pass queries all 375 codes (19 req), otc remainder 35 -> 2 req
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 22)
        self.assertLessEqual(m["total_requests"], m["budget"])

    def test_s1_worst_case_all_otc_blows_budget(self):
        # Exchange unknown to fetch_quotes: every code is tried as tse
        # first. All-otc is the worst case for duplicate querying.
        # deadline near expiry so budget-exhausted retries break at once
        # instead of sleeping (production deadline is 45s; same outcome,
        # just slower: retries also burn the cycle budget).
        m = run_scenario("S1 batch20x19 all-otc worst case",
                         {"quote_max_batches_per_cycle": 19}, tse_count=0,
                         deadline_seconds=1)
        # 1 all_etf + 19 tse (all miss) = 20; budget 30 leaves 10 otc
        # batches = 200 codes; remaining 9 batches are budget-blocked.
        self.assertEqual(m["verified"], 200)
        self.assertEqual(m["coverage_pct"], 53.33)
        self.assertEqual(m["total_requests"], 30)     # budget fully consumed

    def test_s2_larger_batch_50(self):
        over = {"quote_batch_size": 50, "quote_max_batches_per_cycle": 8}
        m = run_scenario("S2 batch50x8 all-tse", over, tse_count=375)
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 9)      # 1 + ceil(375/50)=8
        m = run_scenario("S2 batch50x8 mixed 340tse/35otc", over,
                         tse_count=340)
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 10)     # 1 + 8 tse + 1 otc
        m = run_scenario("S2 batch50x8 all-otc worst case", over,
                         tse_count=0)
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 17)     # 1 + 8 + 8, fits budget

    def test_full_plan_still_not_100_verified_with_no_trade(self):
        # Attempt coverage != verified coverage: no same-day trade (z
        # empty) or absent from response can never count as verified,
        # and must not be redefined away to inflate coverage.
        m = run_scenario("S1 batch20x19 mixed, 15 no-trade + 5 missing",
                         {"quote_max_batches_per_cycle": 19}, tse_count=340,
                         no_trade=15, missing=5)
        self.assertEqual(m["planned"], 375)
        self.assertEqual(m["verified"], 355)
        self.assertEqual(m["coverage_pct"], 94.67)

    def test_growth_to_500(self):
        m = run_scenario("S1 batch20x25 n=500 mixed 460tse/40otc",
                         {"quote_max_batches_per_cycle": 25}, tse_count=460,
                         n=500)
        self.assertEqual(m["verified"], 500)
        self.assertEqual(m["total_requests"], 28)     # 1 + 25 + 2, budget 30
        m = run_scenario("S2 batch50x10 n=500 mixed 460tse/40otc",
                         {"quote_batch_size": 50,
                          "quote_max_batches_per_cycle": 10},
                         tse_count=460, n=500)
        self.assertEqual(m["verified"], 500)
        self.assertEqual(m["total_requests"], 12)     # 1 + 10 + 1


class TestExchangeAwareSim(NoNetworkCase):
    def test_s3_exchange_aware_batch20(self):
        m = exchange_aware_sim("S3 exchange-aware batch20 mixed 340/35",
                               batch=20, tse_count=340)
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 20)     # 1 + 17 + 2 (S1: 22)
        m = exchange_aware_sim("S3 exchange-aware batch20 all-otc",
                               batch=20, tse_count=0)
        self.assertEqual(m["verified"], 375)
        self.assertEqual(m["total_requests"], 20)     # 1 + 19, no duplicates
        # Worst split for batch=20 (both groups spill): quote batches = 20
        m = exchange_aware_sim("S3 exchange-aware batch20 split 361/14",
                               batch=20, tse_count=361)
        self.assertEqual(m["total_requests"], 21)     # 1 + 19 + 1
        m = exchange_aware_sim("S3 exchange-aware batch50 mixed 340/35",
                               batch=50, tse_count=340)
        self.assertEqual(m["total_requests"], 9)      # 1 + 7 + 1


class TestParallelSim(NoNetworkCase):
    def test_s4_parallel_same_requests_less_makespan(self):
        # 19 batches x 50ms fake latency. Parallelism changes makespan
        # only: request count and coverage are identical, burst load up.
        batches = [make_codes(375)[i:i + 20] for i in range(0, 375, 20)]
        self.assertEqual(len(batches), 19)

        def fetch(chunk):
            time.sleep(0.05)
            return list(chunk)

        t0 = time.monotonic()
        seq = [c for chunk in batches for c in fetch(chunk)]
        seq_s = time.monotonic() - t0
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            par = [c for part in pool.map(fetch, batches) for c in part]
        par_s = time.monotonic() - t0
        print(f"[coverage] S4 parallel sim: batches=19 latency=50ms "
              f"sequential={seq_s:.2f}s parallel4={par_s:.2f}s "
              f"requests=19 both, codes={len(par)} both")
        self.assertEqual(sorted(seq), sorted(par))
        self.assertLess(par_s, seq_s * 0.6)


class TestTieredAndLatencySim(NoNetworkCase):
    def test_s5_rotation_two_cycles_union_not_per_minute(self):
        rows = make_rows(make_codes())
        cfg = dict(srv.DEFAULT_CONFIG)
        first, cursor, info = srv.verification_plan(rows, set(), cfg, 0)
        second, _, _ = srv.verification_plan(rows, set(), cfg, cursor)
        print(f"[coverage] S5 rotation: cycle1={len(first)} "
              f"cycle2={len(second)} union2={len(set(first) | set(second))} "
              f"scan_minutes={info['rotation_scan_minutes']}")
        self.assertEqual(len(first), 240)
        self.assertEqual(len(set(first) | set(second)), 375)  # swept in 2 min
        self.assertLess(len(first), 375)              # but not in 1 minute

    def test_latency_and_retry_arithmetic(self):
        # Deterministic arithmetic on assumed per-request latency.
        # (label, total_requests) from the measured scenarios above.
        scenarios = [("S0 baseline", 13), ("S1 mixed", 22),
                     ("S3 exch-aware b20 mixed", 20), ("S2 mixed b50", 10),
                     ("S3 exch-aware b50 mixed", 9)]
        for latency in (0.2, 0.5, 1.0, 2.0, 3.0):
            line = " ".join(f"{name}={req * latency:.1f}s"
                            for name, req in scenarios)
            print(f"[coverage] latency sim {latency}s/req sequential: {line}"
                  f" (cycle deadline 45s)")
        # At 2s/request S1 sequential = 44s, already at the 45s deadline
        # before parsing/DB/alert work; at 3s it cannot finish.
        self.assertEqual(22 * 2.0, 44.0)
        self.assertGreater(22 * 3.0, 45)
        self.assertLessEqual(10 * 3.0, 45)
        # One retry of every quote batch (each attempt consumes budget):
        for name, total in scenarios:
            with_retry = 1 + (total - 1) * 2
            print(f"[coverage] retry sim {name}: base={total} "
                  f"one-retry-each={with_retry} budget=30 "
                  f"fits={with_retry <= 30}")
        self.assertGreater(1 + 21 * 2, 30)           # S1 mixed: 43 > 30
        self.assertLessEqual(1 + 9 * 2, 30)          # S2 mixed: 19 <= 30
        # Minimum quota arithmetic (batch=20, exchange-aware, n=375):
        # worst-split quote batches 20 + 1 all_etf = 21 bare minimum.
        self.assertEqual(math.ceil(361 / 20) + math.ceil(14 / 20) + 1, 21)


if __name__ == "__main__":
    unittest.main()
