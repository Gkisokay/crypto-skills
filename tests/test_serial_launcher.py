import json
import http.client
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import launch_check as cc  # noqa: E402
import serial_launcher as sl  # noqa: E402


def addr(byte):
    return "0x" + f"{byte:02x}" * 20


class SerialLauncherTests(unittest.TestCase):
    NOW = 2_000_000_000
    TOKEN = addr(240)
    HOP1 = addr(1)
    HOP2 = addr(2)
    CLUSTER = addr(3)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_cache = os.environ.get("LAUNCH_CHECK_CACHE")
        os.environ["LAUNCH_CHECK_CACHE"] = self.temp.name
        self.saved_first_funder = cc.first_funder

    def tearDown(self):
        cc.first_funder = self.saved_first_funder
        if self.old_cache is None:
            os.environ.pop("LAUNCH_CHECK_CACHE", None)
        else:
            os.environ["LAUNCH_CHECK_CACHE"] = self.old_cache
        self.temp.cleanup()

    def report(self, chain="elysium", cluster_nonce=1_700):
        return {
            "chain": chain,
            "creator": addr(10),
            "symbol": "CURRENT",
            "creator_funding": {
                "funder": self.HOP1,
                "funder_of_funder": self.HOP2,
                "how": "direct native transfer",
                "block": 900,
            },
            "clusters": [{
                "funder": self.CLUSTER,
                "wallets": [addr(30), addr(31), addr(32), addr(33)],
                "bought_share": 0.4,
                "held_share": 0.0,
                "busy": cluster_nonce >= cc.BUSY_NONCE,
                "nonce": cluster_nonce,
            }],
            "launch": {"block": 1000, "ts": self.NOW - 60, "block_time_s": 1.0},
            "extra_flags": [],
            "notes": [],
        }

    def launches(self, count=3):
        return [
            {
                "address": addr(100 + i),
                "symbol": f"SYM{i + 1}",
                "createdAt": (self.NOW - (i + 1) * 86400) * 1000,
                "launchpad": "test",
            }
            for i in range(count)
        ]

    def agora_fetch(self, launches, creators, calls, malformed=None):
        malformed = set(malformed or [])

        def fetch(url, deadline=None):
            calls.append(url)
            if "/api/tokens?" in url:
                return {"tokens": launches}
            token = url.split("/api/tokens/", 1)[1].split("?", 1)[0].lower()
            return {} if token in malformed else {"creator": creators[token]}

        return fetch

    def run_agora(self, funders, count=3, report=None, malformed=None, cache_dir=None):
        launches = self.launches(count)
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(launches)}
        calls = []
        traces = []

        def first_funder(rpc, wallet, t0, end, bt, budget_s=None, lookback_days=None):
            traces.append((wallet, budget_s))
            return funders.get(wallet)

        cc.first_funder = first_funder
        rpc = AgoraRpc(self.NOW)
        r = report or self.report()
        cant = sl.check(
            cc,
            rpc,
            r,
            self.TOKEN,
            1000,
            1100,
            now=self.NOW,
            fetch_json=self.agora_fetch(launches, creators, calls, malformed),
            cache_dir=cache_dir,
        )
        return r, cant, calls, traces, creators

    def test_hop2_and_hop1_matches_flag_but_two_siblings_do_not(self):
        creators = [addr(150 + i) for i in range(3)]
        mids = [addr(180 + i) for i in range(3)]
        funders = {}
        for creator, mid in zip(creators, mids):
            funders[creator] = {"funder": mid, "how": "direct native transfer", "block": 800}
            funders[mid] = {"funder": self.HOP2, "how": "direct native transfer", "block": 700}
        r, _, _, _, _ = self.run_agora(funders)
        self.assertEqual(r["serial"]["siblings_30d"], 3)
        self.assertTrue(any("creator's funder's funder also funded" in flag for flag in r["extra_flags"]))

        hop1 = {
            creator: {"funder": self.HOP1, "how": "direct native transfer", "block": 800}
            for creator in creators[:2]
        }
        r, _, _, _, _ = self.run_agora(hop1, count=2)
        self.assertEqual(r["serial"]["siblings_30d"], 2)
        self.assertFalse(any(flag.startswith("Serial launcher:") for flag in r["extra_flags"]))

    def test_exchange_scale_sources_are_excluded_but_1700_tx_operator_counts(self):
        r = self.report(cluster_nonce=1_700)
        rpc = AgoraRpc(self.NOW, nonces={self.HOP1: cc.EXCHANGE_NONCE, self.HOP2: 1_700, self.CLUSTER: 1_700})
        cant = sl.check(
            cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": []},
        )
        self.assertEqual(cant, [])
        self.assertEqual(r["serial"]["sources"], [self.HOP2, self.CLUSTER])
        self.assertTrue(any(self.HOP1 in note and "20,000" in note for note in r["notes"]), r["notes"])

    def test_known_infrastructure_source_is_excluded_with_label_note(self):
        cc.KNOWN_INFRA["elysium"][self.CLUSTER] = "Known exchange"
        try:
            r = self.report()
            sl.check(
                cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
                fetch_json=lambda url, deadline=None: {"tokens": []},
            )
        finally:
            cc.KNOWN_INFRA["elysium"].pop(self.CLUSTER)
        self.assertNotIn(self.CLUSTER, r["serial"]["sources"])
        self.assertTrue(any(self.CLUSTER in note and "Known exchange" in note for note in r["notes"]), r["notes"])

    def test_first_funder_uses_remaining_overall_budget(self):
        creators = [addr(150)]
        funders = {creators[0]: {"funder": self.HOP1, "how": "direct native transfer", "block": 800}}
        _, _, _, traces, _ = self.run_agora(funders, count=1)
        self.assertTrue(traces)
        self.assertTrue(all(0 < budget <= sl.SERIAL_MAX_SECONDS for wallet, budget in traces), traces)

    def test_default_budget_is_45_seconds_and_env_or_deep_can_extend_it(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LAUNCH_CHECK_SERIAL_SECONDS", None)
            self.assertEqual(sl.serial_seconds(), 45)
            self.assertEqual(sl.serial_seconds(deep=True), 120)
        with mock.patch.dict(os.environ, {"LAUNCH_CHECK_SERIAL_SECONDS": "17"}):
            self.assertEqual(sl.serial_seconds(), 17)
            self.assertEqual(sl.serial_seconds(deep=True), 120)

    def test_keyed_agora_candidate_funding_lookups_use_four_workers(self):
        rows = self.launches(4)
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(rows)}

        def fetch(url, deadline=None):
            if "/api/tokens/" in url:
                token = url.split("/api/tokens/", 1)[1].split("?", 1)[0]
                return {"creator": creators[token]}
            return {"tokens": rows if "sort=volume" in url and "offset=0" in url else []}

        def first_funder(rpc, wallet, t0, end, bt, **kwargs):
            if wallet in creators.values():
                time.sleep(0.05)
                return {"funder": self.HOP1, "how": "direct native transfer", "block": 800}
            return None

        cc.first_funder = first_funder
        r = self.report()
        started = time.monotonic()
        sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertEqual(r["serial"]["traced"], 4)

    def test_budget_cut_reports_checked_counts(self):
        creators = [addr(150 + i) for i in range(3)]
        funders = {
            creator: {"funder": self.HOP1, "how": "direct native transfer", "block": 800}
            for creator in creators
        }
        old = sl.SERIAL_MAX_NEW_CREATORS
        sl.SERIAL_MAX_NEW_CREATORS = 1
        try:
            r, _, _, _, _ = self.run_agora(funders)
            line = sl.card_lines(r)[0]
        finally:
            sl.SERIAL_MAX_NEW_CREATORS = old
        self.assertTrue(r["serial"]["partial"])
        self.assertIn("partial: 1 siblings found in 1 of 3 checked", line)

    def test_agora_candidate_union_is_bounded_and_filters_new_firehose(self):
        recent = self.NOW - 3600
        rows = {
            ("volume", 0): [{"address": addr(100), "symbol": "VOL1", "createdAt": recent * 1000}],
            ("volume", 200): [{"address": addr(101), "symbol": "VOL2", "createdAt": recent * 1000}],
            ("trades", 0): [{"address": addr(102), "symbol": "TRD1", "createdAt": recent * 1000}],
            ("trades", 200): [{"address": addr(100), "symbol": "VOL1", "createdAt": recent * 1000}],
            ("new", 0): [
                {"address": addr(103), "symbol": "NEW1", "createdAt": recent * 1000,
                 "stats": {"volume": {"24h": 5}, "trades24h": 20}},
                {"address": addr(104), "symbol": "IDLE", "createdAt": recent * 1000,
                 "stats": {"volume": {"24h": 5}, "trades24h": 19}},
                {"address": addr(105), "symbol": "OLD", "createdAt": (self.NOW - 25 * 3600) * 1000,
                 "stats": {"volume": {"24h": 10}, "trades24h": 100}},
            ],
        }
        creators = {addr(i): addr(i + 50) for i in range(100, 106)}
        calls = []

        def fetch(url, deadline=None):
            calls.append(url)
            if "/api/tokens/" in url:
                token = url.split("/api/tokens/", 1)[1].split("?", 1)[0]
                return {"creator": creators[token]}
            sort = "volume"
            if "sort=trades" in url:
                sort = "trades"
            elif "sort=new" in url:
                sort = "new"
            offset = int(url.split("offset=", 1)[1].split("&", 1)[0])
            return {"tokens": rows.get((sort, offset), [])}

        cc.first_funder = lambda rpc, wallet, t0, end, bt, **kwargs: {
            "funder": self.HOP1, "how": "direct native transfer", "block": 800,
        }
        r = self.report()
        sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertEqual(r["serial"]["total"], 4)
        self.assertEqual(r["serial"]["traced"], 4)
        self.assertEqual(sum("sort=volume" in url for url in calls), 2)
        self.assertEqual(sum("sort=trades" in url for url in calls), 2)
        self.assertEqual(sum("sort=new" in url for url in calls), 1)
        line = " ".join(sl.card_lines(r))
        self.assertIn("checked 4 of 4 nearest active coins", line)
        self.assertIn("top 400 by volume and by trades, plus new coins with trades in 24 h", line)

    def test_creator_traces_are_ordered_by_launch_time_then_volume(self):
        launch_ts = self.NOW - 600
        rows = [
            {"address": addr(100), "symbol": "FAR", "createdAt": (launch_ts - 500) * 1000,
             "stats": {"volume": {"24h": 100}}},
            {"address": addr(101), "symbol": "CLOSELOW", "createdAt": (launch_ts - 10) * 1000,
             "stats": {"volume": {"24h": 10}}},
            {"address": addr(102), "symbol": "CLOSEHIGH", "createdAt": (launch_ts + 10) * 1000,
             "stats": {"volume": {"24h": 1000}}},
        ]
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(rows)}
        order = []

        def fetch(url, deadline=None):
            if "/api/tokens/" in url:
                token = url.split("/api/tokens/", 1)[1].split("?", 1)[0]
                return {"creator": creators[token]}
            return {"tokens": rows if "sort=volume" in url and "offset=0" in url else []}

        def first_funder(rpc, wallet, t0, end, bt, **kwargs):
            if wallet in creators.values():
                order.append(wallet)
            return {"funder": self.HOP1, "how": "direct native transfer", "block": 800}

        cc.first_funder = first_funder
        r = self.report()
        r["launch"]["ts"] = launch_ts
        sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertEqual(order[:3], [creators[addr(102)], creators[addr(101)], creators[addr(100)]])

    def test_missing_source_hop2_trace_precedes_candidate_fetch(self):
        events = []
        r = self.report()
        r["creator_funding"]["funder_of_funder"] = None

        def first_funder(rpc, wallet, t0, end, bt, budget_s=None, lookback_days=None):
            events.append(("funder", wallet, budget_s, lookback_days, t0, end))
            if wallet == self.HOP1 and lookback_days == 30:
                return {"funder": self.HOP2, "how": "direct native transfer", "block": 700}
            return None

        def fetch(url, deadline=None):
            events.append(("agora", url))
            return {"tokens": []}

        cc.first_funder = first_funder
        sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertEqual(r["creator_funding"]["funder_of_funder"], self.HOP2)
        self.assertEqual(events[0][0], "funder")
        funder = next(event for event in events if event[0] == "funder")
        self.assertLessEqual(funder[2], 30)
        self.assertEqual(funder[3], 30)
        self.assertEqual(funder[4:], (899, 899))

    def test_timeout_keeps_completed_candidate_results_and_counts(self):
        rows = self.launches(2)
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(rows)}
        calls = {"funders": 0}

        def fetch(url, deadline=None):
            if "/api/tokens/" in url:
                token = url.split("/api/tokens/", 1)[1].split("?", 1)[0]
                return {"creator": creators[token]}
            return {"tokens": rows if "sort=volume" in url and "offset=0" in url else []}

        def first_funder(rpc, wallet, t0, end, bt, **kwargs):
            if wallet in creators.values():
                calls["funders"] += 1
                if calls["funders"] > 1:
                    raise TimeoutError("deadline")
                return {"funder": self.HOP1, "how": "direct native transfer", "block": 800}
            return None

        cc.first_funder = first_funder
        r = self.report()
        cant = sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertEqual(cant, [])
        self.assertEqual(r["serial"]["siblings_30d"], 1)
        self.assertEqual(r["serial"]["traced"], 1)
        self.assertTrue(r["serial"]["partial"])
        self.assertNotIn("error", r["serial"])
        line = " ".join(sl.card_lines(r))
        self.assertIn("partial: 1 siblings found in 1 of 2 checked", line)
        self.assertNotIn("at least", line)

    def test_serial_step_reports_its_own_seconds(self):
        r = self.report()
        sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": []},
        )
        self.assertIn("seconds", r["serial"])
        self.assertGreaterEqual(r["serial"]["seconds"], 0)

    def test_http_and_attribute_errors_become_couldnt_check(self):
        saved_http = cc.http_json

        def truncated(*args, **kwargs):
            raise http.client.IncompleteRead(b"x", 10)

        cc.http_json = truncated
        try:
            r = self.report()
            cant = sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW)
        finally:
            cc.http_json = saved_http
        self.assertTrue(cant)
        self.assertIn("couldn't check", sl.card_lines(r)[0])

        class AttributeRpc(AgoraRpc):
            def batch(self, calls, deadline=None):
                raise AttributeError("bad block")

        r = self.report()
        cant = sl.check(
            cc, AttributeRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": []},
        )
        self.assertTrue(cant)
        self.assertIn("couldn't check", sl.card_lines(r)[0])

    def test_rate_limited_http_and_rpc_replies_are_retried_within_budget(self):
        http_attempts = 0

        def fetch(url, deadline=None):
            nonlocal http_attempts
            http_attempts += 1
            if http_attempts <= 2:
                raise cc.urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return {"tokens": []}

        class RateLimitedRpc(AgoraRpc):
            def __init__(self, now):
                super().__init__(now)
                self.rate_limits = 0

            def batch(self, calls, deadline=None):
                if self.rate_limits < 2:
                    self.rate_limits += 1
                    raise RuntimeError("batch kept failing: rate limited (429)")
                return super().batch(calls, deadline)

        rpc = RateLimitedRpc(self.NOW)
        r = self.report()
        with mock.patch.object(sl.time, "sleep", return_value=None):
            cant = sl.check(
                cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW,
                fetch_json=fetch, max_seconds=2,
            )

        self.assertEqual(cant, [])
        self.assertEqual(rpc.rate_limits, 2)
        self.assertGreater(http_attempts, 2)
        self.assertNotIn("error", r["serial"])

    def test_agora_candidate_fetch_does_not_wait_for_rpc_capacity(self):
        release_rpc = threading.Event()
        fetch_started = threading.Event()
        occupied = threading.Barrier(3)
        rpc = cc.Rpc("unused", 1_000, 2, max_inflight=2)

        def hold_slot():
            with rpc._inflight_slot():
                occupied.wait()
                release_rpc.wait(1)

        holders = [threading.Thread(target=hold_slot) for _ in range(2)]
        for holder in holders:
            holder.start()
        occupied.wait()

        def fetch(url, deadline=None):
            fetch_started.set()
            return {"tokens": []}

        def rpc_json(url, body=None, **kwargs):
            replies = []
            for item in body:
                result = (
                    {"timestamp": hex(self.NOW)}
                    if item["method"] == "eth_getBlockByNumber" else "0xa"
                )
                replies.append({"id": item["id"], "result": result})
            return replies

        r = self.report()
        worker = threading.Thread(target=sl.check, args=(
            cc, rpc, r, self.TOKEN, 1000, 1100,
        ), kwargs={"now": self.NOW, "fetch_json": fetch})
        saved_http = cc.http_json
        cc.http_json = rpc_json
        try:
            worker.start()
            self.assertTrue(fetch_started.wait(0.2))
        finally:
            release_rpc.set()
            worker.join(2)
            for holder in holders:
                holder.join(2)
            cc.http_json = saved_http
        self.assertFalse(worker.is_alive())

    def test_agora_rpc_timeout_after_candidate_fetch_reports_partial_counts(self):
        launches = self.launches(2)

        class TimedOutRpc(AgoraRpc):
            def batch(self, calls, deadline=None):
                raise TimeoutError("RPC deadline reached")

        r = self.report()
        cant = sl.check(
            cc, TimedOutRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": launches},
        )

        self.assertTrue(r["serial"]["partial"])
        self.assertEqual(r["serial"]["total"], 2)
        self.assertNotIn("error", r["serial"])
        self.assertFalse(any("not checked" in line for line in cant), cant)

    def test_sibling_records_and_flag_name_the_exact_matching_source(self):
        funders = {
            addr(150 + i): {"funder": self.CLUSTER, "how": "direct native transfer", "block": 800}
            for i in range(3)
        }
        r, _, _, _, _ = self.run_agora(funders, count=3)
        self.assertEqual(len(r["serial"]["siblings"]), 3)
        self.assertTrue(all(row["source"] == self.CLUSTER for row in r["serial"]["siblings"]))
        self.assertTrue(all(row["source_label"] == "the wallet that funded 4 early buyers"
                            for row in r["serial"]["siblings"]))
        flag = next(flag for flag in r["extra_flags"] if flag.startswith("Serial launcher:"))
        self.assertIn("the wallet that funded 4 early buyers", flag)

    def test_exact_creator_hop_labels_are_available(self):
        r = self.report()
        labels = sl.source_labels(r)
        self.assertEqual(labels[self.HOP1], "the creator's funder")
        self.assertEqual(labels[self.HOP2], "the creator's funder's funder")
        self.assertEqual(labels[self.CLUSTER], "the wallet that funded 4 early buyers")

    def test_unresolved_creator_hops_are_disclosed(self):
        r = self.report()
        r["creator_funding"] = {"funder": None, "funder_of_funder": None, "how": None, "block": 1000}
        cc.first_funder = lambda *args, **kwargs: None
        cant = sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": []},
        )
        self.assertTrue(any("creator funder hop 1" in line for line in cant), cant)
        self.assertTrue(any("creator funder hop 2" in line for line in cant), cant)
        self.assertTrue(any("creator funder hop 1" in note for note in r["notes"]), r["notes"])

    def test_no_sources_keeps_unresolved_creator_hop_disclosures(self):
        r = self.report()
        r["creator_funding"] = {"funder": None, "funder_of_funder": None, "how": None, "block": 1000}
        r["clusters"] = []
        cc.first_funder = lambda *args, **kwargs: None

        cant = sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": []},
        )

        self.assertEqual(cant, [
            "Serial-launcher check: creator funder hop 1 couldn't be traced; that source wasn't checked.",
            "Serial-launcher check: creator funder hop 2 couldn't be traced; that source wasn't checked.",
            sl.NO_SOURCES,
        ])

    def test_agora_failure_keeps_unresolved_creator_hop_disclosures(self):
        r = self.report()
        r["creator_funding"] = {"funder": None, "funder_of_funder": None, "how": None, "block": 1000}
        cc.first_funder = lambda *args, **kwargs: None

        def failed_fetch(url, deadline=None):
            raise ValueError("bad Agora reply")

        cant = sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=failed_fetch,
        )

        self.assertEqual(cant, [
            "Serial-launcher check: creator funder hop 1 couldn't be traced; that source wasn't checked.",
            "Serial-launcher check: creator funder hop 2 couldn't be traced; that source wasn't checked.",
            "Serial-launcher check: Agora or RPC request failed; not checked.",
        ])

    def test_unexpected_agora_failure_keeps_unresolved_creator_hop_disclosures(self):
        r = self.report()
        r["creator_funding"] = {"funder": None, "funder_of_funder": None, "how": None, "block": 1000}
        cc.first_funder = lambda *args, **kwargs: None

        def failed_fetch(url, deadline=None):
            raise AssertionError("unexpected Agora failure")

        cant = sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=failed_fetch,
        )

        self.assertEqual(cant, [
            "Serial-launcher check: creator funder hop 1 couldn't be traced; that source wasn't checked.",
            "Serial-launcher check: creator funder hop 2 couldn't be traced; that source wasn't checked.",
            "Serial-launcher check: couldn't check (AssertionError); not checked.",
        ])

    def test_no_sources_does_not_report_unchecked_agora_candidates_as_total(self):
        r = self.report()
        r["creator_funding"] = {"funder": None, "funder_of_funder": None, "how": None, "block": 1000}
        r["clusters"] = []
        cc.first_funder = lambda *args, **kwargs: None
        sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=lambda url, deadline=None: {"tokens": self.launches(3)},
        )
        self.assertEqual(r["serial"]["total"], 0)

    def test_agora_limits_nearest_candidates_new_pages_and_block_boundaries(self):
        launch_ts = self.NOW - 1000
        rows = [
            {"address": addr(i), "symbol": f"T{i}", "createdAt": (launch_ts + i) * 1000,
             "stats": {"volume": {"24h": i + 1}}}
            for i in range(80, 160)
        ]
        creators = {row["address"]: addr((i % 80) + 160) for i, row in enumerate(rows)}
        new_pages = {"count": 0}

        def fetch(url, deadline=None):
            if "/api/tokens/" in url:
                token = url.split("/api/tokens/", 1)[1].split("?", 1)[0]
                return {"creator": creators[token]}
            if "sort=new" in url:
                new_pages["count"] += 1
                return {"tokens": [{
                    "address": addr(220), "symbol": "NEW", "createdAt": (self.NOW - 10) * 1000,
                    "stats": {"volume": {"24h": 1}, "trades24h": 20},
                }]}
            return {"tokens": rows if "sort=volume" in url and "offset=0" in url else []}

        cc.first_funder = lambda *args, **kwargs: {
            "funder": self.HOP1, "how": "direct native transfer", "block": 800,
        }
        rpc = CountingAgoraRpc(self.NOW)
        r = self.report()
        r["launch"]["ts"] = launch_ts
        sl.check(cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fetch)
        self.assertEqual(r["serial"]["total"], 60)
        self.assertEqual(new_pages["count"], 30)
        self.assertLess(rpc.block_reads, 25)

    def test_token0_only_marks_a_successful_address_word_as_pair(self):
        self.assertFalse(sl.is_pair_token0(None))
        self.assertFalse(sl.is_pair_token0("0x"))
        self.assertFalse(sl.is_pair_token0("0x1234"))
        self.assertTrue(sl.is_pair_token0("0x" + "0" * 24 + addr(9)[2:]))

    def test_malformed_agora_row_is_skipped_counted_and_success_cache_is_saved(self):
        launches = self.launches(2)
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(launches)}
        funders = {
            creators[launches[0]["address"]]: {
                "funder": self.HOP1, "how": "direct native transfer", "block": 800,
            }
        }
        calls = []

        def first_funder(rpc, wallet, t0, end, bt, **kwargs):
            return funders.get(wallet)

        cc.first_funder = first_funder
        r = self.report()
        cant = sl.check(
            cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW,
            fetch_json=self.agora_fetch(launches, creators, calls, {launches[1]["address"]}),
        )
        self.assertEqual(cant, [])
        self.assertEqual(r["serial"]["malformed"], 1)
        self.assertEqual(r["serial"]["traced"], 1)
        self.assertIn("1 malformed skipped", " ".join(sl.card_lines(r)))
        cache = json.loads((Path(self.temp.name) / "serial-elysium.json").read_text())
        self.assertIn(launches[0]["address"], cache["tokens"])

    def test_agora_failure_says_couldnt_check_and_still_writes_private_cache(self):
        def fail(url, deadline=None):
            raise OSError("offline")

        r = self.report()
        cant = sl.check(cc, AgoraRpc(self.NOW), r, self.TOKEN, 1000, 1100, now=self.NOW, fetch_json=fail)
        path = Path(self.temp.name) / "serial-elysium.json"
        self.assertTrue(any("Agora" in line and "not checked" in line for line in cant), cant)
        self.assertIn("couldn't check", sl.card_lines(r)[0])
        self.assertTrue(path.exists())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_one_creator_detail_timeout_keeps_other_resolved_creators(self):
        launches = self.launches(3)
        creators = {row["address"]: addr(150 + i) for i, row in enumerate(launches)}
        funders = {
            creators[launches[0]["address"]]: {"funder": self.HOP1, "how": "native transfer", "block": 800},
            creators[launches[2]["address"]]: {"funder": self.HOP1, "how": "native transfer", "block": 800},
        }

        def first_funder(rpc, wallet, t0, end, bt, **kwargs):
            return funders.get(wallet)

        def fetch(url, deadline=None):
            if "/api/tokens?" in url:
                return {"tokens": launches}
            token = url.split("/api/tokens/", 1)[1].split("?", 1)[0].lower()
            if token == launches[1]["address"]:
                raise TimeoutError("fixture timeout")
            return {"creator": creators[token]}

        cc.first_funder = first_funder
        report = self.report()
        sl.check(
            cc, AgoraRpc(self.NOW), report, self.TOKEN, 1000, 1100,
            now=self.NOW, fetch_json=fetch,
        )

        self.assertTrue(report["serial"]["partial"])
        self.assertEqual(report["serial"]["traced"], 2)
        self.assertEqual(report["serial"]["malformed"], 0)

    def test_chain_specific_cache_paths_under_override(self):
        self.assertEqual(sl.cache_path("base"), Path(self.temp.name) / "serial-base.json")
        self.assertEqual(sl.cache_path("elysium"), Path(self.temp.name) / "serial-elysium.json")

    def test_cache_reuse_avoids_repeat_detail_and_funder_calls(self):
        creators = [addr(150 + i) for i in range(3)]
        funders = {
            creator: {"funder": self.HOP1, "how": "direct native transfer", "block": 800}
            for creator in creators
        }
        first, _, first_calls, first_traces, _ = self.run_agora(funders)
        self.assertTrue(first_traces)
        second, _, second_calls, second_traces, _ = self.run_agora({})
        self.assertEqual(second_traces, [])
        self.assertFalse(any("/api/tokens/" in url and "?" in url for url in second_calls))
        self.assertEqual(second["serial"]["siblings_30d"], first["serial"]["siblings_30d"])

    def test_trace_probe_is_single_call_and_unsupported_returns_no_provider(self):
        rpc = NoTraceRpc(self.NOW)
        r = self.report("base")
        cant = sl.check(cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW)
        self.assertEqual(rpc.probes, 1)
        self.assertEqual(rpc.calls, 0)
        self.assertIn(sl.NO_PROVIDER, cant)

    def test_rpc_call_once_does_not_back_off_on_method_not_found(self):
        saved_http, saved_sleep = cc.http_json, cc.time.sleep
        calls, sleeps = [], []

        def fake_http(url, body=None, **kwargs):
            calls.append(body)
            return {"jsonrpc": "2.0", "id": 1,
                    "error": {"code": -32601, "message": "method not found"}}

        cc.http_json = fake_http
        cc.time.sleep = sleeps.append
        try:
            rpc = cc.Rpc("https://rpc.invalid", 100, 1)
            with self.assertRaises(RuntimeError):
                rpc.call_once("trace_filter", [{}])
        finally:
            cc.http_json, cc.time.sleep = saved_http, saved_sleep
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_rate_limit_backoff_can_be_cancelled(self):
        class Cancelled:
            def wait(self, seconds):
                return True

        def limited():
            raise RuntimeError("rate limit")

        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            sl._retry_rate_limited(
                limited, time.monotonic() + 10, cancel_event=Cancelled(),
            )

    def test_agora_fetch_backoff_can_be_cancelled(self):
        class Cancelled:
            def wait(self, seconds):
                return True

        def failed(url, deadline=None):
            raise OSError("reset")

        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            sl._fetch(
                failed, "https://example.invalid", time.monotonic() + 10,
                cancel_event=Cancelled(),
            )

    def test_trace_path_batches_block_times_filters_pairs_and_requires_symbol(self):
        rpc = TokenTraceRpc(self.NOW, [self.HOP1, self.HOP2, self.CLUSTER])
        r = self.report("base")
        cant = sl.check(cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW)
        self.assertEqual(cant, [])
        self.assertEqual(r["serial"]["siblings_30d"], 3)
        self.assertEqual(rpc.block_ts_calls, 0)
        flag = next(flag for flag in r["extra_flags"] if flag.startswith("Serial launcher:"))
        self.assertIn("sent funds to wallets that deployed 3 token contracts", flag)
        cache = json.loads((Path(self.temp.name) / "serial-base.json").read_text())
        self.assertEqual(cache["creators"], {})

    def test_trace_coverage_describes_recipient_sample_and_cap(self):
        rpc = CappedTraceRpc(self.NOW, [self.HOP1, self.HOP2, self.CLUSTER], recipients=55)
        r = self.report("base")
        sl.check(cc, rpc, r, self.TOKEN, 1000, 1100, now=self.NOW)
        line = " ".join(sl.card_lines(r))
        self.assertTrue(r["serial"]["partial"])
        self.assertEqual((r["serial"]["traced"], r["serial"]["total"]), (50, 55))
        self.assertIn("sampled 50 of 55 funded wallets", line)
        self.assertNotIn("launches in 30 d", line)
        self.assertIn("partial: 0 siblings found in 50 of 55 checked", line)
        self.assertNotIn("Elysium, Agora", line)
        self.assertNotIn("at least 0", line)

    def test_serial_sentence_appears_once_in_formatted_card(self):
        serial_result = {
            "sources": [self.HOP1], "siblings_7d": 3, "siblings_30d": 3,
            "examples": ["ONE", "TWO", "THREE"], "traced": 3, "total": 3,
            "partial": False, "provider": "agora", "cached": 0, "malformed": 0,
            "match_label": "the creator's funder",
        }
        flag = ("Serial launcher: the creator's funder also funded the creators of 3 other tokens "
                "in 30 d (3 in 7 d), e.g. ONE, TWO, THREE")
        r = {
            "address": self.TOKEN, "chain": "elysium", "symbol": "TEST", "market": None,
            "supply": {"total": 1_000_000, "burned": 0, "real_fdv": None},
            "flags": [flag], "verdict": cc.verdict.main_verdict([flag]), "serial": serial_result,
            "holders": {}, "notes": [], "cant_check": [],
        }
        out = cc.fmt(r)
        self.assertEqual(out.count(flag), 1)
        self.assertEqual(out.splitlines()[2], flag)


class AgoraRpc:
    def __init__(self, now, nonces=None):
        self.now = now
        self.nonces = nonces or {}

    def block_at(self, ts, head, head_ts, bt):
        return max(1, head - int((head_ts - ts) / bt))

    def batch(self, calls, deadline=None):
        out = []
        for method, params in calls:
            if method == "eth_getTransactionCount":
                out.append(hex(self.nonces.get(params[0], 10)))
            elif method == "eth_getBlockByNumber":
                block = int(params[0], 16)
                out.append({"timestamp": hex(self.now - (1100 - block))})
            else:
                raise AssertionError((method, params))
        return out


class CountingAgoraRpc(AgoraRpc):
    def __init__(self, now, nonces=None):
        super().__init__(now, nonces)
        self.block_reads = 0

    def batch(self, calls, deadline=None):
        self.block_reads += int(any(method == "eth_getBlockByNumber" for method, params in calls))
        return super().batch(calls, deadline)


class NoTraceRpc(AgoraRpc):
    def __init__(self, now):
        super().__init__(now)
        self.probes = 0
        self.calls = 0

    def call_once(self, method, params, deadline=None):
        self.probes += 1
        raise RuntimeError("trace_filter: {'code': -32601, 'message': 'method not found'}")

    def call(self, method, params, deadline=None):
        self.calls += 1
        raise AssertionError("retrying an unsupported trace_filter")


class TokenTraceRpc(AgoraRpc):
    def __init__(self, now, sources):
        super().__init__(now, {source: 1_700 for source in sources})
        self.sources = sources
        self.recipients = [addr(60 + i) for i in range(5)]
        self.contracts = [addr(70 + i) for i in range(5)]
        self.block_ts_calls = 0
        self.probed = False

    def outgoing(self):
        return [
            {"type": "call", "action": {"to": recipient, "value": "0x1"}, "blockNumber": hex(1050 + i)}
            for i, recipient in enumerate(self.recipients)
        ]

    def call_once(self, method, params, deadline=None):
        self.probed = True
        return self.outgoing()

    def call(self, method, params, deadline=None):
        source = params[0]["fromAddress"][0]
        if source in self.sources:
            return [] if self.probed and source == self.sources[0] else self.outgoing()
        if source in self.recipients:
            i = self.recipients.index(source)
            return [{"type": "create", "result": {"address": self.contracts[i]}, "blockNumber": hex(1060 + i)}]
        raise AssertionError(source)

    def block_ts(self, block):
        self.block_ts_calls += 1
        raise AssertionError("CREATE block timestamps must be batched")

    def batch(self, calls, deadline=None):
        out = []
        for method, params in calls:
            if method == "eth_getTransactionCount":
                out.append(hex(self.nonces.get(params[0], 10)))
                continue
            if method == "eth_getBlockByNumber":
                block = int(params[0], 16)
                out.append({"timestamp": hex(self.now - (1100 - block))})
                continue
            if method != "eth_call":
                raise AssertionError((method, params))
            contract = params[0]["to"]
            data = params[0]["data"]
            i = self.contracts.index(contract)
            if data == "0x18160ddd":
                out.append("0x1")
            elif data == "0x95d89b41":
                out.append("0x" if i == 3 else abi_string(f"TOKEN{i + 1}"))
            elif data == "0x0dfe1681":
                out.append("0x" + "0" * 24 + addr(99)[2:] if i == 4 else None)
            else:
                raise AssertionError(data)
        return out


class CappedTraceRpc(TokenTraceRpc):
    def __init__(self, now, sources, recipients):
        super().__init__(now, sources)
        self.recipients = [addr(60 + i) for i in range(recipients)]
        self.contracts = [addr(120)]

    def call(self, method, params, deadline=None):
        source = params[0]["fromAddress"][0]
        if source in self.sources:
            return [] if self.probed and source == self.sources[0] else self.outgoing()
        if source in self.recipients:
            return []
        raise AssertionError(source)


def abi_string(text):
    value = text.encode()
    return "0x" + hex(32)[2:].zfill(64) + hex(len(value))[2:].zfill(64) + value.hex().ljust(64, "0")


if __name__ == "__main__":
    unittest.main()
