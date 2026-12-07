import collections
import contextlib
import atexit
import sys
import unittest
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import launch_check as cc  # noqa: E402

_CACHE_DIR = tempfile.TemporaryDirectory()
_OLD_CACHE = os.environ.get("LAUNCH_CHECK_CACHE")
os.environ["LAUNCH_CHECK_CACHE"] = _CACHE_DIR.name


def _restore_cache_env():
    if _OLD_CACHE is None:
        os.environ.pop("LAUNCH_CHECK_CACHE", None)
    else:
        os.environ["LAUNCH_CHECK_CACHE"] = _OLD_CACHE
    _CACHE_DIR.cleanup()


atexit.register(_restore_cache_env)

CREATOR = "0x48ad71ab6467b0d0d9c5e23caf77452a343cdeeb"


class WalletKind(unittest.TestCase):
    def test_eip7702_smart_eoa_is_still_a_person(self):
        # a wallet seen on Base with EIP-7702 delegation code 0xef0100…
        self.assertEqual(cc.wallet_kind("0xef0100e6cae83bde06e4c305530e199d7217f42808555b"), "person (7702)")

    def test_plain_eoa_and_contract(self):
        self.assertEqual(cc.wallet_kind("0x"), "person")
        self.assertEqual(cc.wallet_kind("0x6080604052"), "contract")


class FunderClusters(unittest.TestCase):
    def test_creator_funding_counts_at_any_size(self):
        # seen on a real launch: the minting wallet itself sent gas money to the first buyers
        cl = cc.funder_clusters([(CREATOR, "0xa"), (CREATOR, "0xb")], CREATOR)
        self.assertEqual(cl, {CREATOR: ["0xa", "0xb"]})

    def test_other_funder_needs_three_wallets(self):
        sends = [("0xf1", "0xa"), ("0xf1", "0xb"), ("0xf2", "0xa"), ("0xf2", "0xb"), ("0xf2", "0xc")]
        self.assertEqual(list(cc.funder_clusters(sends, CREATOR)), ["0xf2"])

    def test_repeat_sends_to_one_wallet_dont_make_a_cluster(self):
        self.assertEqual(cc.funder_clusters([("0xf1", "0xa")] * 5, CREATOR), {})

    def test_evm_dust_cluster_is_filtered_but_creator_is_exempt(self):
        funder = "0x" + "ab" * 20
        wallets = ["0x" + f"{i:040x}" for i in range(1, 4)]
        recv = {wallet: 1.0 for wallet in wallets}
        rows = cc.build_funder_clusters(
            "base", [(funder, wallet) for wallet in wallets], CREATOR,
            recv, 10_000.0, {}, {funder: 10}, len(wallets),
        )
        self.assertEqual(rows, [])
        creator_rows = cc.build_funder_clusters(
            "base", [(CREATOR, wallets[0])], CREATOR,
            recv, 10_000.0, {}, {CREATOR: cc.BUSY_NONCE}, len(wallets),
        )
        self.assertEqual(len(creator_rows), 1)

    def test_source_hop2_can_be_resolved_beyond_normal_seven_day_window(self):
        wallet = "0x" + "ab" * 20
        upstream = "0x" + "cd" * 20
        launch = 4_000_000
        funded = launch - 10 * 86400

        class FakeRpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                out = []
                for method, params in calls:
                    if method == "eth_getBalance":
                        out.append("0x1" if int(params[1], 16) >= funded else "0x0")
                    elif method == "eth_getBlockByNumber":
                        block = int(params[0], 16)
                        out.append({"transactions": ([{"from": upstream, "to": wallet, "value": "0x1"}]
                                                     if block == funded else [])})
                    else:
                        raise AssertionError((method, params))
                return out

        self.assertIsNone(cc.first_funder(FakeRpc(), wallet, launch, launch, 1.0))
        detail = cc.first_funder(FakeRpc(), wallet, launch, launch, 1.0, lookback_days=30)
        self.assertEqual(detail["funder"], upstream)
        self.assertEqual(detail["block"], funded)

    def test_known_infrastructure_is_the_only_hard_cluster_exclusion(self):
        funder = "0x" + "ab" * 20
        wallets = ["0x" + f"{i:040x}" for i in range(1, 4)]
        recv = {wallet: 10.0 for wallet in wallets}
        cc.KNOWN_INFRA["base"][funder] = "Known exchange"
        try:
            rows = cc.build_funder_clusters(
                "base", [(funder, wallet) for wallet in wallets], CREATOR,
                recv, 100.0, {}, {funder: cc.EXCHANGE_NONCE}, len(wallets),
            )
        finally:
            cc.KNOWN_INFRA["base"].pop(funder)
        self.assertEqual(rows, [])


class Supply(unittest.TestCase):
    def test_real_fdv_excludes_burned_supply(self):
        # 4B minted, 3B burned: an FDV on 4B reads ~$17.5M, on the 1B still in existence ~$4.4M at $0.004386
        self.assertAlmostEqual(cc.real_fdv(0.004386, 4e9, 3e9), 4.386e6)


class Timings(unittest.TestCase):
    def test_stages_use_fake_clock_and_rpc_deltas(self):
        class FakeRpc:
            request_count = 0
            rate_limited = 0

        rpc = FakeRpc()
        ticks = iter(((0.0, 0, 0), (1.25, 3, 2), (4.0, 8, 3)))

        def clock():
            now, rpc.request_count, rpc.rate_limited = next(ticks)
            return now

        report = {}
        timer = cc.StageTimer(report, rpc, clock=clock)
        timer.stage("first")
        timer.stage("second")
        timer.finish()

        self.assertEqual(report["timings"]["first"], {"seconds": 1.25, "rpc_calls": 3, "rate_limited": 2})
        self.assertEqual(report["timings"]["second"], {"seconds": 2.75, "rpc_calls": 5, "rate_limited": 1})
        self.assertEqual(report["timings"]["total"], {"seconds": 4.0, "rpc_calls": 8, "rate_limited": 3})

    def test_total_timing_records_the_final_inflight_cap(self):
        class FakeRpc:
            request_count = 4
            rate_limited = 2
            max_inflight = 5

        ticks = iter((0.0, 1.0))
        report = {}
        timer = cc.StageTimer(report, FakeRpc(), clock=lambda: next(ticks))
        timer.finish()
        self.assertEqual(report["timings"]["total"], {
            "seconds": 1.0, "rpc_calls": 0, "rate_limited": 0, "max_inflight": 5,
        })

    def test_timings_cli_prints_sorted_table_and_default_is_unchanged(self):
        report = {"timings": {
            "fast": {"seconds": 0.25, "rpc_calls": 1},
            "slow": {"seconds": 2.0, "rpc_calls": 4},
            "total": {"seconds": 2.5, "rpc_calls": 5},
        }}
        import contextlib
        import io
        with mock.patch.object(cc, "check", return_value=report), mock.patch.object(cc, "fmt", return_value="REPORT"):
            default = io.StringIO()
            with contextlib.redirect_stdout(default):
                cc.run([CREATOR])
            timed = io.StringIO()
            with contextlib.redirect_stdout(timed):
                cc.run([CREATOR, "--timings"])
            json_output = io.StringIO()
            with contextlib.redirect_stdout(json_output):
                cc.run([CREATOR, "--json"])
        self.assertEqual(default.getvalue(), "REPORT\n")
        self.assertEqual(json.loads(json_output.getvalue())["timings"], report["timings"])
        output = timed.getvalue()
        self.assertLess(output.index("slow"), output.index("fast"))
        self.assertIn("Stage", output)
        self.assertIn("Seconds", output)
        self.assertIn("Calls", output)
        self.assertIn("Rate limited", output)
        self.assertIn("Total wall time", output)


class ParallelStages(unittest.TestCase):
    def test_stages_overlap_and_merge_in_declared_order(self):
        def stage(value):
            time.sleep(0.08)
            return {"value": value}

        started = time.monotonic()
        results = cc.run_parallel_stages([
            ("one", lambda: stage(1)),
            ("two", lambda: stage(2)),
            ("three", lambda: stage(3)),
            ("four", lambda: stage(4)),
        ])
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.25)
        self.assertEqual(list(results), ["one", "two", "three", "four"])
        self.assertEqual([row["value"] for row in results.values()], [1, 2, 3, 4])

    def test_failing_stage_does_not_cancel_other_stages(self):
        results = cc.run_parallel_stages([
            ("bad", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
            ("good", lambda: {"value": 2}),
        ])
        self.assertIsInstance(results["bad"], RuntimeError)
        self.assertEqual(results["good"], {"value": 2})

    def test_keyboard_interrupt_cancels_rpc_without_waiting_for_other_stages(self):
        class FakeRpc:
            def __init__(self):
                self.cancelled = False

            def cancel_work(self):
                self.cancelled = True

        rpc = FakeRpc()

        def slow():
            time.sleep(0.3)

        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            cc.run_parallel_stages([
                ("interrupt", lambda: (_ for _ in ()).throw(KeyboardInterrupt())),
                ("slow", slow),
            ], max_workers=2, rpc=rpc)

        self.assertLess(time.monotonic() - started, 0.2)
        self.assertTrue(rpc.cancelled)

    def test_keyboard_interrupt_releases_ready_waiters(self):
        post_early_ready = threading.Event()
        network_ready = threading.Event()
        waiters_started = threading.Barrier(3)
        waiters_stopped = [threading.Event(), threading.Event()]

        class FakeRpc:
            def __init__(self):
                self._cancelled = threading.Event()

            def cancel_work(self):
                self._cancelled.set()

            def _raise_if_cancelled(self):
                if self._cancelled.is_set():
                    raise RuntimeError("RPC work cancelled")

        rpc = FakeRpc()

        def waiter(ready, stopped):
            waiters_started.wait()
            ready.wait()
            try:
                rpc._raise_if_cancelled()
            finally:
                stopped.set()

        def interrupt():
            waiters_started.wait()
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            cc.run_parallel_stages([
                ("post", lambda: waiter(post_early_ready, waiters_stopped[0])),
                ("network", lambda: waiter(network_ready, waiters_stopped[1])),
                ("interrupt", interrupt),
            ], max_workers=3, rpc=rpc,
                cancel_events=(post_early_ready, network_ready))

        self.assertTrue(post_early_ready.is_set())
        self.assertTrue(network_ready.is_set())
        self.assertTrue(all(stopped.wait(0.2) for stopped in waiters_stopped))

    def test_check_finally_releases_registered_ready_waiters(self):
        post_early_ready = threading.Event()
        network_ready = threading.Event()

        class FakeRpc:
            def cancel_work(self):
                pass

        stages = object.__new__(cc._PrestartedEvmStages)
        stages.closed = False
        stages.cancelled = threading.Event()
        stages.cancel_events = [post_early_ready, network_ready]
        stages._publish_lock = threading.Lock()
        stages._transfer_logs_ready = threading.Event()
        stages.rpc = FakeRpc()
        stages.executor = mock.Mock()

        def interrupt(_addr, _chain, _any_age, _serial, _deep, _callback, prestarted):
            prestarted.append(stages)
            raise KeyboardInterrupt()

        with mock.patch.object(cc, "_check", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            cc.check("token")

        self.assertTrue(post_early_ready.is_set())
        self.assertTrue(network_ready.is_set())
        stages.executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_lp_note_stays_before_copycat_note(self):
        import contract_traps
        import creator_network
        import dump_explainer
        import serial_launcher

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return ["0x0"] * len(calls)

            def eth_call(self, addr, data):
                return "0x0"

        report = {
            "address": CREATOR, "chain": "base", "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {
                "pairs": [], "pairs_any": [], "pair_liquidity": {},
                "copycat_note": "copycat note",
            },
            "notes": [], "extra_flags": [], "supply": {},
        }

        def serial(*args, **kwargs):
            args[2]["serial"] = {"partial": False, "provider": "fixture"}
            return []

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "lp_control", return_value=([], ["LP note"])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(serial_launcher, "check", side_effect=serial), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=lambda *a, **k: a[2].update(creator_network={"cant_check": []})), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=lambda *a, **k: a[2].update(dump_explainer={"cant_check": []})):
            result = cc.finish(report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[])

        self.assertLess(result["notes"].index("LP note"), result["notes"].index("copycat note"))

    def test_prestarted_creator_history_matches_later_direct_order(self):
        import contract_traps
        import creator

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def stage_counts(self, name):
                return 0, 0

            def account_stage(self, name):
                return contextlib.nullcontext()

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": ["base note"],
            "extra_flags": ["base flag"],
        }
        rpc = FakeRpc()

        def history(cc_module, rpc, local, *args):
            local["extra_flags"].append("history flag")
            local["notes"].append("history note")
            return ["history unavailable"]

        with mock.patch.object(creator, "add_evm_creator_history", side_effect=history), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(cc, "lp_control", return_value=([], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]):
            prestarted = cc._PrestartedEvmStages(
                report, rpc, CREATOR, 1, 1, 10, 100, 20, True,
                time.monotonic(), None, True, True, False,
            )
            prestarted_values = {
                "creator_history": prestarted.creator_history_outcome()["value"],
            }
            prestarted.shutdown()
            report.pop("early_verdict", None)
            direct_values = {
                "creator_history": cc._creator_history_stage(rpc, report, CREATOR, 10, 100, 20),
            }

        self.assertEqual(prestarted_values, direct_values)


class EarlyVerdict(unittest.TestCase):
    def report(self, early, final):
        return {
            "address": CREATOR,
            "chain": "base",
            "symbol": "TEST",
            "market": None,
            "supply": {"total": 1, "burned": 0, "real_fdv": None},
            "holders": {},
            "flags": [],
            "verdict": final,
            "early_verdict": {"verdict": early, "seconds": 0.1},
            "notes": [],
            "cant_check": [],
        }

    def test_cli_prints_early_verdict_before_full_report(self):
        import contextlib
        import io

        report = self.report("Main risk: early", "Main risk: final")

        def check(addr, chain=None, any_age=False, early_callback=None, **kwargs):
            early_callback(report["early_verdict"])
            return report

        output = io.StringIO()
        with mock.patch.object(cc, "check", side_effect=check), contextlib.redirect_stdout(output):
            cc.run([CREATOR])
        text = output.getvalue()
        self.assertLess(text.index("Early look"), text.index("Launch check:"))
        self.assertIn("Early LP/contract look: Main risk: early", text)

    def test_json_keeps_early_verdict_without_progress_line(self):
        import contextlib
        import io

        report = self.report("Main risk: same", "Main risk: same")
        output = io.StringIO()
        with mock.patch.object(cc, "check", return_value=report), contextlib.redirect_stdout(output):
            cc.run([CREATOR, "--json"])
        self.assertEqual(json.loads(output.getvalue())["early_verdict"], report["early_verdict"])
        self.assertNotIn("Early look (", output.getvalue())

    def test_no_serial_and_deep_reach_the_checker(self):
        import contextlib
        import io

        seen = []

        def check(addr, chain=None, any_age=False, **kwargs):
            seen.append(kwargs)
            return self.report("Main risk: same", "Main risk: same")

        with mock.patch.object(cc, "check", side_effect=check), contextlib.redirect_stdout(io.StringIO()):
            cc.run([CREATOR, "--json", "--no-serial"])
            cc.run([CREATOR, "--json", "--deep"])
        self.assertFalse(seen[0]["serial"])
        self.assertTrue(seen[1]["deep"])

    def test_early_verdict_precedes_deep_stages_and_matches_when_they_add_no_flags(self):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher

        early_ready = threading.Event()
        deep_saw_early = []
        funder_done = threading.Event()
        network_invoked = threading.Event()
        funder_saw_network = []
        network_funding = []

        def deep_started(*args, **kwargs):
            deep_saw_early.append(early_ready.is_set())
            time.sleep(0.02)
            return []

        def network_started(cc_module, rpc, report, *args, **kwargs):
            deep_started()
            network_invoked.set()
            funder_done.wait(0.2)
            network_funding.append(report.get("creator_funding"))
            report["creator_network"] = {"cant_check": []}

        def dump_started(cc_module, rpc, report, *args, **kwargs):
            deep_started()
            report["dump_explainer"] = {"cant_check": []}

        def funder_started(report):
            deep_started()
            funder_saw_network.append(network_invoked.wait(0.05))
            report["clusters"] = []
            report["creator_funding"] = {"funder": CREATOR}
            funder_done.set()
            return []

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

        report = {
            "address": CREATOR,
            "chain": "base",
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }
        patches = (
            mock.patch.object(cc, "gt_holders", return_value=None),
            mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])),
            mock.patch.object(cc, "lp_control", return_value=([], [])),
            mock.patch.object(cc, "lp_control_v4", return_value=([], [])),
            mock.patch.object(cc, "liquidity_pulls", return_value=[]),
            mock.patch.object(cc, "v4_manager", return_value=None),
            mock.patch.object(contract_traps, "check_contract_traps", return_value={}),
            mock.patch.object(creator, "add_evm_creator_history", side_effect=deep_started),
            mock.patch.object(serial_launcher, "check", side_effect=deep_started),
            mock.patch.object(creator_network, "add_evm_creator_network", side_effect=network_started),
            mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=dump_started),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], \
                patches[7], patches[8], patches[9], patches[10]:
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                run_creator_history=True,
                early_callback=lambda value: early_ready.set(),
                post_early_stage=funder_started,
            )

        self.assertEqual(deep_saw_early, [True] * 5)
        self.assertEqual(funder_saw_network, [False])
        self.assertEqual(network_funding, [{"funder": CREATOR}])
        self.assertEqual(result["early_verdict"]["verdict"], "No LP or contract trap found yet.")
        self.assertIn("launch checks didn't run", result["verdict"])

    def test_dump_scans_overlap_slow_creator_network_and_keep_final_classes(self):
        import contract_traps
        import creator_network
        import dump_explainer

        seller = "0x" + "2" * 40
        scan_started = threading.Event()
        network_started = threading.Event()
        release_network = threading.Event()

        def add_network(cc_module, rpc, report, *args, **kwargs):
            network_started.set()
            self.assertTrue(scan_started.wait(0.5))
            self.assertTrue(release_network.wait(0.5))
            report["creator_network"] = {
                "cant_check": [], "related_contracts": [{"address": seller}],
            }

        def add_dump(cc_module, rpc, report, *args, before_classify=None, **kwargs):
            self.assertTrue(network_started.wait(0.5))
            scan_started.set()
            release_network.set()
            before_classify(report)
            related = {
                row["address"] for row in report["creator_network"]["related_contracts"]
            }
            report["dump_explainer"] = {
                "cant_check": [],
                "events": [{
                    "seller": seller,
                    "class": "creator_network" if seller in related else "other",
                }],
            }

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

        report = {
            "address": CREATOR,
            "chain": "base",
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }
        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "lp_control", return_value=([], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=add_network), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=add_dump):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                post_early_stage=lambda local: [],
            )

        self.assertTrue(scan_started.is_set())
        self.assertEqual(
            result["dump_explainer"]["events"],
            [{"seller": seller, "class": "creator_network"}],
        )

    def test_deep_higher_severity_flag_recomputes_final_verdict_and_prints_mismatch(self):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher

        bundle = "Likely bundle: 6 wallets bought 43.0% of supply within 4 s of trading opening."

        def add_history(cc_module, rpc, report, *args):
            report.setdefault("extra_flags", []).append(
                "Selling reverts in simulation; this token may be a honeypot."
            )
            return []

        def add_network(cc_module, rpc, report, *args, **kwargs):
            report["creator_network"] = {"cant_check": []}

        def add_dump(cc_module, rpc, report, *args, **kwargs):
            report["dump_explainer"] = {"cant_check": []}

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

        report = {
            "address": CREATOR,
            "chain": "base",
            "symbol": "TEST",
            "market": None,
            "notes": [],
            "extra_flags": [bundle],
            "supply": {"total": 1, "burned": 0},
        }
        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(creator, "add_evm_creator_history", side_effect=add_history), \
                mock.patch.object(serial_launcher, "check", return_value=[]), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=add_network), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=add_dump):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                run_creator_history=True,
            )

        self.assertEqual(result["early_verdict"]["verdict"], "No LP or contract trap found yet.")
        self.assertIn("selling can fail", result["verdict"])
        self.assertIn("Early LP/contract look:", cc.fmt(result))

    def test_bundled_report_early_look_never_claims_no_red_flags(self):
        import contract_traps

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def stage_counts(self, name):
                return 0, 0

            def account_stage(self, name):
                return contextlib.nullcontext()

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "bundles": [{"wallets": [], "text": "Likely bundle: synthetic fixture."}],
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }
        with mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(cc, "lp_control", return_value=([], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]):
            stages = cc._PrestartedEvmStages(
                report, FakeRpc(), CREATOR, 1, 1, 10, 100, 20, True,
                time.monotonic(), None, False, True, False,
            )
            try:
                early = stages.early_value()["verdict"]
            finally:
                stages.shutdown()

        self.assertEqual(early, "No LP or contract trap found yet.")
        self.assertNotIn("No red flags", early)


class ParallelMergeOrder(unittest.TestCase):
    def test_final_extra_flag_order_matches_sequential_main(self):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

            def eth_call(self, addr, data):
                return "0x0"

        def add_flag(name):
            def add(*args, **kwargs):
                report = args[2]
                report.setdefault("extra_flags", []).append(name)
                return []
            return add

        def add_network(*args, **kwargs):
            report = args[2]
            report.setdefault("extra_flags", []).append("network")
            report["creator_network"] = {"cant_check": []}

        def add_dump(*args, **kwargs):
            report = args[2]
            report.setdefault("extra_flags", []).append("dump")
            report["dump_explainer"] = {"cant_check": []}

        def add_serial(*args, **kwargs):
            report = args[2]
            report.setdefault("extra_flags", []).insert(0, "serial")
            report["serial"] = {"partial": False, "provider": "fixture"}
            return []

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "market": {
                "pairs": [], "pairs_any": [], "pair_liquidity": {},
                "copycat_flag": "copycat",
            },
            "bundles": [{"wallets": [], "text": "bundle."}],
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }

        def funder(local):
            local.setdefault("extra_flags", []).append("funder")
            return []

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=(["holder"], [])), \
                mock.patch.object(cc, "lp_control", return_value=(["lp"], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={"flags": ["contract"]}), \
                mock.patch.object(creator, "add_evm_creator_history", side_effect=add_flag("history")), \
                mock.patch.object(serial_launcher, "check", side_effect=add_serial), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=add_network), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=add_dump):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                run_creator_history=True, post_early_stage=funder,
            )

        self.assertEqual(result["extra_flags"], [
            "serial", "funder", "history", "network", "dump",
            "bundle; they hold 0.0% now.", "lp", "holder", "copycat", "contract",
        ])

    def test_finish_time_notes_follow_funder_creator_and_serial_notes(self):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

        report = {
            "address": CREATOR, "chain": "base",
            "market": {
                "pairs": [], "pairs_any": [], "pair_liquidity": {},
                "copycat_note": "finish note",
            },
            "notes": ["entry note"], "extra_flags": [], "supply": {},
        }

        def note(name):
            def add(*args, **kwargs):
                args[2]["notes"].append(name)
                return []
            return add

        def serial(*args, **kwargs):
            args[2]["notes"].append("serial note")
            args[2]["serial"] = {"partial": False, "provider": "fixture"}
            return []

        def network(*args, **kwargs):
            args[2]["notes"].append("network note")
            args[2]["creator_network"] = {"cant_check": []}

        def dump(*args, **kwargs):
            args[2]["notes"].append("dump note")
            args[2]["dump_explainer"] = {"cant_check": []}

        def funder(local):
            local["notes"].append("funder note")
            return []

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(creator, "add_evm_creator_history", side_effect=note("creator note")), \
                mock.patch.object(serial_launcher, "check", side_effect=serial), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=network), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=dump):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                run_creator_history=True, post_early_stage=funder,
            )

        markers = [line for line in result["notes"] if line.endswith(" note")]
        self.assertEqual(markers, [
            "entry note", "funder note", "creator note", "serial note",
            "network note", "dump note", "finish note",
        ])


class SerialFunderDependency(unittest.TestCase):
    def test_cluster_funder_is_available_to_serial_and_can_be_the_only_match(self):
        import contract_traps
        import creator_network
        import dump_explainer
        import serial_launcher

        funder = "0x" + "f1" * 20

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

            def eth_call(self, addr, data):
                return "0x0"

            def stage_counts(self, name):
                return 0, 0

            def account_stage(self, name):
                return contextlib.nullcontext()

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }

        def funder_stage(local):
            local["clusters"] = [{
                "funder": funder, "wallets": [CREATOR], "bought_share": 0.1,
                "held_share": 0.1, "busy": False, "nonce": 1,
            }]
            local["creator_funding"] = {"funder": None}
            local["_creator_funding_lookups"] = 2
            return []

        def serial_check(cc_module, rpc, local, *args, **kwargs):
            self.assertEqual(local["clusters"][0]["funder"], funder)
            self.assertNotIn("_creator_funding_lookups", local)
            local["serial"] = {"partial": False, "provider": "fixture"}
            local.setdefault("extra_flags", []).insert(
                0, "Serial launcher: the wallet that funded an early buyer also funded other launches"
            )
            return []

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "lp_control", return_value=([], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(serial_launcher, "check", side_effect=serial_check), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=lambda *a, **k: a[2].update(creator_network={"cant_check": []})), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=lambda *a, **k: a[2].update(dump_explainer={"cant_check": []})):
            prestarted = cc._PrestartedEvmStages(
                report, FakeRpc(), CREATOR, 1, 1, 10, 100, 20, True,
                time.monotonic(), None, False, True, False,
            )
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                post_early_stage=funder_stage, prestarted=prestarted,
            )

        self.assertIn("SERIAL_NET", [row["code"] for row in result["flag_codes"]])

    def test_serial_source_retry_is_shared_with_network_and_dump(self):
        import contract_traps
        import creator_network
        import dump_explainer
        import serial_launcher

        upstream = "0x" + "f2" * 20
        seen = {"network": [], "dump": []}

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

            def eth_call(self, addr, data):
                return "0x0"

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }

        def funder(local):
            local["creator_funding"] = {
                "funder": None, "funder_of_funder": None, "how": None, "block": 10,
            }
            local["_creator_funding_lookups"] = 1
            return []

        def serial_check(cc_module, rpc, local, token, launch_block, head, **kwargs):
            serial_launcher._ensure_source_hops(
                cc_module, rpc, local, launch_block, time.monotonic() + 1,
            )
            self.assertEqual(local["creator_funding"]["funder"], upstream)
            local["serial"] = {"partial": False, "provider": "fixture"}
            return []

        def network(*args, **kwargs):
            local = args[2]
            seen["network"].append(dict(local.get("creator_funding") or {}))
            local["creator_network"] = {"cant_check": []}

        def dump(*args, before_classify=None, **kwargs):
            local = args[2]
            before_classify(local)
            seen["dump"].append(dict(local.get("creator_funding") or {}))
            local["dump_explainer"] = {"cant_check": []}

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(cc, "first_funder", return_value={
                    "funder": upstream, "how": "native transfer", "block": 9,
                }), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(serial_launcher, "check", side_effect=serial_check), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=network), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=dump):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                post_early_stage=funder,
            )

        self.assertEqual(seen["network"][0]["funder"], upstream)
        self.assertEqual(seen["dump"][0]["funder"], upstream)
        self.assertEqual(result["creator_funding"]["funder"], upstream)
        self.assertNotIn("_creator_funding_lookups", result)

    def test_serial_does_not_repeat_funder_stage_source_hops_or_notes(self):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def batch(self, calls, deadline=None):
                return []

            def eth_call(self, addr, data):
                return "0x0"

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }

        def funder(local):
            cc.first_funder(None, CREATOR, 10, 10, 1.0)
            local["creator_funding"] = {
                "funder": None, "funder_of_funder": None, "how": None, "block": 10,
            }
            local["_creator_funding_lookups"] = 1
            return []

        def serial_check(cc_module, rpc, local, token, launch_block, head, **kwargs):
            cant = serial_launcher._ensure_source_hops(
                cc_module, rpc, local, launch_block, time.monotonic() + 1,
            )
            local["serial"] = {"partial": True, "provider": "fixture"}
            return cant

        def history(*args, **kwargs):
            local = args[2]
            local["notes"].append("Creator history: fixture history note.")
            return []

        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(cc, "first_funder", return_value=None) as first_funder, \
                mock.patch.object(creator, "add_evm_creator_history", side_effect=history), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(serial_launcher, "check", side_effect=serial_check), \
                mock.patch.object(creator_network, "add_evm_creator_network", side_effect=lambda *a, **k: a[2].update(creator_network={"cant_check": []})), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=lambda *a, **k: a[2].update(dump_explainer={"cant_check": []})):
            result = cc.finish(
                report, FakeRpc(), CREATOR, 1, 1, 0, 10, 20, logs=[],
                post_early_stage=funder, run_creator_history=True, launch_ts=100,
            )

        self.assertEqual(first_funder.call_count, 2)
        for hop in ("hop 1", "hop 2"):
            self.assertEqual(sum(hop in note for note in result["notes"]), 1, result["notes"])
            self.assertEqual(sum(hop in line for line in result["cant_check"]), 1, result["cant_check"])
        history_index = result["notes"].index("Creator history: fixture history note.")
        hop_index = next(i for i, note in enumerate(result["notes"]) if "creator funder hop 1" in note)
        self.assertLess(history_index, hop_index, result["notes"])
        self.assertFalse(any(key.startswith("_creator_funding_hops_") for key in result), result)


class Replay(unittest.TestCase):
    def test_balances_from_transfers(self):
        def log(frm, to, amt):
            return {"topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]], "data": hex(amt)}
        z, a, b = cc.ZERO, "0x" + "a" * 40, "0x" + "b" * 40
        bal = cc.replay([log(z, a, 100), log(a, b, 30)])
        self.assertEqual((bal[a], bal[b], bal[z]), (70, 30, -100))

    def test_streaming_replay_keeps_full_history_through_public_cap(self):
        def log(frm, to, amt, block):
            return {
                "blockNumber": hex(block),
                "transactionHash": "0x" + "1" * 64,
                "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
                "data": hex(amt),
            }

        a, b = "0x" + "a" * 40, "0x" + "b" * 40
        logs = [log(cc.ZERO, a, 150_000, 1)] + [log(a, b, 1, block) for block in range(2, 150_001)]
        streamed = cc.TransferReplay(
            cap=500_000, creator=a, token=CREATOR, swap_sources=set(),
            launch_block=1, launch_window_blocks=180, recent_from_block=100_000,
        )
        for i in range(0, len(logs), 997):
            streamed.consume(logs[i:i + 997])

        self.assertTrue(streamed.complete)
        self.assertEqual(streamed.transfer_count, len(logs))
        self.assertEqual(streamed.balances, cc.replay(logs))
        self.assertEqual(streamed.logs, logs)

    def test_streaming_replay_snapshots_pre_state_at_first_any_sale(self):
        def log(frm, to, amt, block):
            return {
                "blockNumber": hex(block),
                "transactionHash": "0x" + f"{block:064x}",
                "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
                "data": hex(amt),
            }

        token = "0x" + "9" * 40
        first, late = "0x" + "a" * 40, "0x" + "b" * 40
        seller = "0x" + "c" * 40
        streamed = cc.TransferReplay(
            cap=500_000, creator=CREATOR, token=token, swap_sources=set(),
            launch_block=1, launch_window_blocks=10, recent_from_block=1_000,
        )
        streamed.consume([
            log(CREATOR, first, 10, 2),
            log(seller, first, 1, 3),
            log(CREATOR, late, 20, 10_000),
        ])

        pairs, recipients, receipts = streamed.pre_state(source=False)
        self.assertEqual(pairs, [(CREATOR, first)])
        self.assertEqual(recipients, {first})
        self.assertEqual(receipts, {first: 10})

    def test_streaming_replay_records_an_inferred_pool_sender(self):
        pool = "0x" + "c" * 40
        buyer = "0x" + "a" * 40
        streamed = cc.TransferReplay(
            cap=500_000, creator=CREATOR, token="0x" + "9" * 40, swap_sources=set(),
            launch_block=1, launch_window_blocks=10, recent_from_block=1_000,
        )
        streamed.consume([{
            "blockNumber": "0x2",
            "transactionHash": "0x" + "1" * 64,
            "topics": [cc.TRANSFER, "0x" + "0" * 24 + pool[2:], "0x" + "0" * 24 + buyer[2:]],
            "data": "0x1",
        }])

        self.assertIn(pool, streamed.senders_seen)

    def test_trimmed_wallet_flow_rounding_matches_full_log_replay(self):
        wallet = "0x" + "a" * 40
        pool = "0x" + "b" * 40
        log = {
            "blockNumber": "0x2",
            "transactionHash": "0x" + "1" * 64,
            "topics": [
                cc.TRANSFER,
                "0x" + "0" * 24 + wallet[2:],
                "0x" + "0" * 24 + pool[2:],
            ],
            "data": "0x1",
        }
        logs = [log] * 150_001
        streamed = cc.TransferReplay(
            cap=500_000, creator=CREATOR, token="0x" + "9" * 40,
            swap_sources={pool}, launch_block=1, launch_window_blocks=10,
            recent_from_block=1_000, unit=3,
        )
        streamed.consume(logs)
        total = 33_333_555.555555556

        full_note = cc.wallet_flow_note(
            None, streamed.token, [wallet], total, 3, True, logs,
            streamed.balances, {pool},
        )
        trimmed_note = cc.wallet_flow_note(
            None, streamed.token, [wallet], total, 3, True, None,
            streamed.balances, {pool}, streamed.outflows, streamed.outflow_first,
        )

        self.assertTrue(streamed.trimmed)
        self.assertEqual(trimmed_note, full_note)

    def test_trimmed_keyed_replay_runs_real_wallet_farm_check(self):
        token = "0x" + "9" * 40
        pool = "0x" + "8" * 40
        farm = ["0x" + f"{i:040x}" for i in range(1, 26)]
        funder = "0x" + "7" * 40

        def transfer(frm, to, amount, block):
            return {
                "blockNumber": hex(block),
                "transactionHash": "0x" + f"{block:064x}",
                "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
                "data": hex(amount),
            }

        streamed = cc.TransferReplay(
            cap=cc.KEYED_MAX_LOGS, creator=CREATOR, token=token, swap_sources={pool},
            launch_block=1, launch_window_blocks=100, recent_from_block=400_000,
        )
        streamed.consume([transfer(pool, wallet, 1, 10 + i) for i, wallet in enumerate(farm)])
        filler = transfer("0x" + "6" * 40, "0x" + "5" * 40, 0, 200_000)
        streamed.consume([filler] * (cc.MAX_LOGS + 1))

        class FakeRpc:
            def batch(self, calls, deadline=None):
                out = []
                for method, params in calls:
                    if method == "eth_getCode":
                        out.append("0x")
                    elif method == "eth_getTransactionCount":
                        out.append("0x1")
                    elif method == "eth_getBalance":
                        out.append("0x1")
                    elif method == "eth_getBlockByNumber":
                        out.append({"transactions": [
                            {"to": wallet, "from": funder, "value": "0x1"}
                            for wallet in farm
                        ]})
                    else:
                        raise AssertionError((method, params))
                return out

        flags, cant = cc.holder_patterns.evm_holder_pattern_flags(
            FakeRpc(), token, len(farm), 1, {}, streamed.logs, streamed.balances, [pool], 2.0,
            first_receive_block=streamed.first_receive_block,
            replay_advice=cc.holder_replay_advice("base"),
        )

        self.assertTrue(streamed.complete)
        self.assertTrue(streamed.trimmed)
        self.assertGreater(streamed.transfer_count, cc.MAX_LOGS)
        self.assertTrue(any("wallets hold 100.0% in near-equal slices" in flag for flag in flags), flags)
        self.assertFalse(any("needs a full holder replay" in line for line in cant), cant)

    def test_streaming_replay_keeps_provisional_window_below_public_cap(self):
        def log(frm, to, block):
            return {
                "blockNumber": hex(block),
                "transactionHash": "0x" + f"{block:064x}",
                "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
                "data": "0x1",
            }

        pool = "0x" + "c" * 40
        a, b = "0x" + "a" * 40, "0x" + "b" * 40
        streamed = cc.TransferReplay(
            cap=500_000, creator=CREATOR, token="0x" + "9" * 40, swap_sources={pool},
            launch_block=1, launch_window_blocks=10, recent_from_block=1_000,
        )
        streamed.consume([
            log(a, b, 2),
            log(a, b, 3),
            log(pool, b, 100),
            log(pool, a, 101),
        ])

        self.assertEqual([int(row["blockNumber"], 16) for row in streamed.logs], [2, 3, 100, 101])

    def test_streaming_replay_normalizes_creator_prelaunch_receipts(self):
        recipient = "0x" + "a" * 40
        streamed = cc.TransferReplay(
            cap=500_000, creator=CREATOR, token="0x" + "9" * 40, swap_sources=set(),
            launch_block=1, launch_window_blocks=10, recent_from_block=1_000, unit=100,
        )
        streamed.consume([{
            "blockNumber": "0x2",
            "transactionHash": "0x" + "1" * 64,
            "topics": [cc.TRANSFER, "0x" + "0" * 24 + CREATOR[2:], "0x" + "0" * 24 + recipient[2:]],
            "data": hex(25),
        }])

        self.assertEqual(streamed.creator_pre_receipts[recipient], 0.25)

    def test_replay_cap_is_500k_only_for_keyed_rpc(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cc._rpc_settings("elysium")["replay_cap"], 150_000)
        with mock.patch.dict(os.environ, {"RPC_ELYSIUM": "https://keyed.example"}, clear=True):
            self.assertEqual(cc._rpc_settings("elysium")["replay_cap"], 500_000)
        with mock.patch.dict(os.environ, {"PUBLICNODE_TOKEN": "fixture"}, clear=True):
            self.assertEqual(cc._rpc_settings("base")["replay_cap"], 500_000)
            self.assertEqual(cc._rpc_settings("elysium")["replay_cap"], 150_000)

    def test_replay_advice_is_chain_specific(self):
        self.assertEqual(
            cc.holder_replay_advice("elysium"),
            "Set RPC_ELYSIUM to a keyed archive RPC for deeper history on this chain.",
        )
        self.assertEqual(
            cc.holder_replay_advice("base"),
            "Set PUBLICNODE_TOKEN (free at allnodes.com/publicnode) for deeper history on supported EVM chains.",
        )


class RealRpcReplayParity(unittest.TestCase):
    TOKEN = "0x" + "91" * 20
    CREATOR = "0x" + "92" * 20
    POOL = "0x" + "93" * 20
    FUNDER = "0x" + "94" * 20
    BUYERS = ["0x" + f"{value:02x}" * 20 for value in range(0xa1, 0xa5)]
    DESTINATIONS = ["0x" + f"{value:02x}" * 20 for value in range(0xb1, 0xb5)]
    HEAD = 200_000
    MINT_BLOCK = 1_000
    MINT_TX = "0x" + "11" * 32
    LP_TX = "0x" + "12" * 32
    MULTISEND = "0x" + "95" * 20
    TEAM = "0x" + "96" * 20
    OUTSIDER = "0x" + "97" * 20
    DROPPED = ["0x" + f"{value:02x}" * 20 for value in range(0xc1, 0xc4)]
    UNLISTED = "0x" + "98" * 20
    VAULTS = ["0x" + f"{value:02x}" * 20 for value in range(0xe1, 0xe4)]
    MULTISENDS = ["0x" + f"{value:02x}" * 20 for value in range(0x70, 0x7b)]
    TRADES = ()
    TRADE_ERROR = None

    @staticmethod
    def transfer(frm, to, amount, block, tx_hash):
        return {
            "address": RealRpcReplayParity.TOKEN,
            "blockNumber": hex(block),
            "transactionIndex": "0x0",
            "logIndex": "0x0",
            "transactionHash": tx_hash,
            "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
            "data": hex(amount),
        }

    def history(self, filler_count):
        rows = [
            self.transfer(cc.ZERO, self.CREATOR, 1_000, self.MINT_BLOCK, self.MINT_TX),
            self.transfer(self.CREATOR, self.POOL, 800, self.MINT_BLOCK + 1, self.LP_TX),
        ]
        rows.extend(
            self.transfer(self.POOL, buyer, 10, self.MINT_BLOCK + 10 + index, "0x" + f"{20 + index:064x}")
            for index, buyer in enumerate(self.BUYERS)
        )
        filler = self.transfer(
            "0x" + "d1" * 20, "0x" + "d2" * 20, 0, 10_000, "0x" + "13" * 32,
        )
        rows.extend([filler] * filler_count)
        rows.append(self.transfer(self.CREATOR, cc.DEAD, 10, 40_000, "0x" + "14" * 32))
        for index, (buyer, destination) in enumerate(zip(self.BUYERS, self.DESTINATIONS)):
            rows.append(self.transfer(buyer, self.POOL, 8, 50_000 + index, "0x" + f"{40 + index:064x}"))
            rows.append(self.transfer(buyer, destination, 1, 50_100 + index, "0x" + f"{50 + index:064x}"))
        return rows

    def run_check(self, filler_count, streaming, listed=True, replay_cap=500_000,
                  variable_block_time=False, history=None, transfer_reads=None, v4=False):
        import contract_traps
        import creator
        import creator_network
        import dump_explainer
        import serial_launcher
        import snipers

        logs = history if history is not None else self.history(filler_count)
        balances = cc.replay(logs)
        holder_calls = []

        def result(method, params):
            if method == "eth_blockNumber":
                return hex(self.HEAD)
            if method == "eth_getBlockByNumber":
                block = int(params[0], 16)
                timestamp = (block * 3 if block <= 2_000 else 6_000 + block - 2_000) if variable_block_time else block * 3
                return {"timestamp": hex(timestamp), "transactions": []}
            if method == "eth_getTransactionByHash":
                return {"from": self.CREATOR}
            if method == "eth_getTransactionReceipt":
                tx_hash = params[0]
                return {"logs": ([{"address": self.POOL, "topics": [cc.MINT_V2]}]
                                  if tx_hash == self.LP_TX else [])}
            if method == "eth_getLogs":
                flt = params[0]
                frm, to = int(flt["fromBlock"], 16), int(flt["toBlock"], 16)
                topics = flt.get("topics")
                if topics == [cc.TRANSFER, cc.ZERO_TOPIC]:
                    source = [logs[0]]
                elif topics == [cc.TRANSFER]:
                    if flt.get("address") == self.TOKEN and transfer_reads is not None:
                        transfer_reads.append((frm, to))
                    source = logs
                elif flt.get("address") == self.POOL and topics == [cc.POOL_TRADE]:
                    source = [{"blockNumber": hex(self.MINT_BLOCK + 10)}]
                elif isinstance(flt.get("address"), list) and topics and cc.POOL_TRADE[0] in topics[0]:
                    if len(flt["address"]) > 10:
                        return {"error": {"code": -32602, "message": "A maximum of 10 addresses is allowed."}}
                    if self.TRADE_ERROR:
                        return {"error": self.TRADE_ERROR}
                    source = [row for row in self.TRADES if row["address"] in flt["address"]]
                else:
                    source = []
                return [row for row in source if frm <= int(row["blockNumber"], 16) <= to]
            if method == "eth_call":
                data = params[0]["data"]
                if data == "0x313ce567":
                    return "0x0"
                if data == "0x18160ddd":
                    return hex(1_000)
                if data.startswith("0x70a08231"):
                    return hex(max(balances.get("0x" + data[-40:], 0), 0))
                raise AssertionError((method, params))
            if method == "eth_getCode":
                return ("0x6080" if params[0] in (self.POOL, self.TOKEN, self.MULTISEND, self.UNLISTED, *self.VAULTS,
                                                  *self.MULTISENDS) else "0x")
            if method == "eth_getTransactionCount":
                return "0x1"
            raise AssertionError((method, params))

        def reply(item):
            got = result(item["method"], item["params"])
            if isinstance(got, dict) and set(got) == {"error"}:
                return {"jsonrpc": "2.0", "id": item["id"], **got}
            return {"jsonrpc": "2.0", "id": item["id"], "result": got}

        def http_json(url, body=None, **kwargs):
            calls = body if isinstance(body, list) else [body]
            replies = [reply(item) for item in calls]
            return replies if isinstance(body, list) else replies[0]

        def holder_patterns(*args, **kwargs):
            holder_calls.append((args[5], args[6], kwargs.get("first_receive_block")))
            return [], []

        def serial(*args, **kwargs):
            report = args[2]
            report["serial"] = {
                "sources": [], "siblings_7d": 0, "siblings_30d": 0, "examples": [],
                "traced": 0, "total": 0, "partial": False, "provider": "fixture", "cached": 0,
            }
            return []

        original_logs = cc.Rpc.logs

        def non_streaming_logs(rpc, *args, **kwargs):
            return original_logs(rpc, *args, **kwargs)

        settings = {
            "url": "https://rpc.invalid", "chunk": self.HEAD + 1, "workers": 1,
            "batch": 100, "rps": None, "max_inflight": 2, "replay_cap": replay_cap,
        }
        market = {
            "symbol": "SYN", "price": 1.0, "liquidity": 50_000.0, "dex_fdv": 1_000.0,
            "first_pair_ts": self.MINT_BLOCK * 3,
            "pairs": [self.POOL] if listed else [],
            "pairs_any": ([self.POOL, "0x" + "55" * 32] if v4 else [self.POOL]) if listed else [],
            "pair_liquidity": {self.POOL: 50_000.0} if listed else {},
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(cc, "_rpc_settings", return_value=settings))
            stack.enter_context(mock.patch.object(cc, "http_json", side_effect=http_json))
            stack.enter_context(mock.patch.object(cc, "market", return_value=("base", market)))
            stack.enter_context(mock.patch.object(cc, "gt_holders", return_value=None))
            stack.enter_context(mock.patch.object(cc.copycat, "find_copycat_flag", return_value=(None, None, None)))
            stack.enter_context(mock.patch.object(cc, "first_funders", side_effect=lambda rpc, wallets, *a, **k: ([(self.FUNDER, w) for w in wallets], 0)))
            stack.enter_context(mock.patch.object(cc, "first_funder", return_value=None))
            stack.enter_context(mock.patch.object(cc, "lp_control", return_value=([], [])))
            stack.enter_context(mock.patch.object(cc, "lp_control_v4", return_value=([], [])))
            stack.enter_context(mock.patch.object(cc, "liquidity_pulls", return_value=[]))
            stack.enter_context(mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", side_effect=holder_patterns))
            stack.enter_context(mock.patch.object(contract_traps, "check_contract_traps", return_value={}))
            stack.enter_context(mock.patch.object(creator, "add_evm_creator_history", return_value=[]))
            stack.enter_context(mock.patch.object(serial_launcher, "check", side_effect=serial))
            stack.enter_context(mock.patch.object(creator_network, "add_evm_creator_network", side_effect=lambda *a, **k: a[2].update(creator_network={"cant_check": []})))
            stack.enter_context(mock.patch.object(dump_explainer, "add_evm_dump_explainer", side_effect=lambda *a, **k: a[2].update(dump_explainer={"cant_check": []})))
            stack.enter_context(mock.patch.object(snipers, "evm_wallet_profiles", return_value={}))
            stack.enter_context(mock.patch.object(cc, "MAX_LOGS", 500_000 if not streaming else 150_000))
            if not streaming:
                stack.enter_context(mock.patch.object(cc.Rpc, "logs", new=non_streaming_logs))
            report = cc.check(self.TOKEN, "base", any_age=True)
        return report, holder_calls

    def assert_parity(self, filler_count, listed=True, history=None):
        streamed, holder_calls = self.run_check(
            filler_count, streaming=True, listed=listed, history=history,
        )
        full, _ = self.run_check(
            filler_count, streaming=False, listed=listed, history=history,
        )
        for key in ("flags", "verdict", "launch", "clusters", "holders", "notes", "cant_check"):
            self.assertEqual(streamed[key], full[key], key)
        self.assertTrue(holder_calls)
        self.assertIsNotNone(holder_calls[0][1])
        return streamed

    def test_real_rpc_streaming_matches_full_history_below_public_cap(self):
        report = self.assert_parity(2)
        self.assertTrue(any("moved 1.00%" in flag and cc.DEAD in flag for flag in report["flags"]), report["flags"])
        self.assertIn("sold 3.2% into the pools", report["clusters"][0]["flow_note"])
        self.assertIn("0.4% moved to 4 other addresses", report["clusters"][0]["flow_note"])

    def test_real_rpc_trimmed_history_keeps_creator_exit_and_wallet_flow_text(self):
        report = self.assert_parity(150_001)
        self.assertTrue(any("moved 1.00%" in flag and cc.DEAD in flag for flag in report["flags"]), report["flags"])
        self.assertIn("sold 3.2% into the pools", report["clusters"][0]["flow_note"])
        self.assertIn("0.4% moved to 4 other addresses", report["clusters"][0]["flow_note"])

    def test_real_rpc_streaming_counts_buyers_from_an_inferred_v2_pool(self):
        report = self.assert_parity(2, listed=False)
        self.assertEqual(report["launch"]["early_buyers"], 4)
        self.assertEqual(report["launch"]["early_bought_share"], 0.04)
        self.assertEqual(len(report["clusters"]), 1)

    def test_same_block_creator_send_matches_non_streaming_airdrop_share(self):
        recipient = "0x" + "c1" * 20
        history = [
            self.transfer(cc.ZERO, self.CREATOR, 1_000, self.MINT_BLOCK, self.MINT_TX),
            self.transfer(self.CREATOR, self.POOL, 800, self.MINT_BLOCK + 1, self.LP_TX),
            self.transfer(self.CREATOR, recipient, 50, self.MINT_BLOCK + 10, "0x" + "21" * 32),
            self.transfer(self.POOL, self.BUYERS[0], 10, self.MINT_BLOCK + 10, "0x" + "22" * 32),
        ]

        report = self.assert_parity(0, history=history)

        self.assertEqual(report["launch"]["airdropped"]["share"], 0.05)

    def test_no_sale_creator_airdrops_match_only_the_t0_window(self):
        early = "0x" + "c2" * 20
        late = "0x" + "c3" * 20
        history = [
            self.transfer(cc.ZERO, self.CREATOR, 1_000, self.MINT_BLOCK, self.MINT_TX),
            self.transfer(self.CREATOR, early, 50, self.MINT_BLOCK + 10, "0x" + "23" * 32),
            self.transfer(self.CREATOR, late, 70, self.MINT_BLOCK + 1_000, "0x" + "24" * 32),
        ]

        report = self.assert_parity(0, listed=False, history=history)

        self.assertEqual(report["launch"]["airdropped"]["share"], 0.05)
        self.assertEqual(report["launch"]["airdropped"]["wallets"], [early])

    def multisend_history(self, *sends):
        return ([self.transfer(cc.ZERO, self.CREATOR, 1_000, self.MINT_BLOCK, self.MINT_TX),
                 self.transfer(self.CREATOR, self.POOL, 800, self.MINT_BLOCK + 1, self.LP_TX)]
                + list(sends)
                + [self.transfer(self.POOL, buyer, 10, self.MINT_BLOCK + 10 + index, "0x" + f"{20 + index:064x}")
                   for index, buyer in enumerate(self.BUYERS)])

    def test_streaming_creator_paid_multisend_before_the_pool_is_an_airdrop(self):
        tx = "0x" + "31" * 32
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.MULTISEND, 30, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, tx) for w in self.DROPPED),
        )

        report = self.assert_parity(0, history=history)

        air = report["launch"]["airdropped"]
        self.assertEqual(sorted(air["wallets"]), sorted(self.DROPPED))
        self.assertAlmostEqual(air["share"], 0.03)
        self.assertNotIn("funders_not_creator", air)
        self.assertFalse(any("before the listed pool" in c for c in report["cant_check"]), report["cant_check"])
        self.assertEqual(report["launch"]["early_buyers"], 4)
        self.assertIn("Before the pool, the team's multisend sent 3.0% of supply to 3 wallets (airdrop-style; same-transaction presale payouts look the same).", cc.fmt(report).splitlines())

    def test_streaming_team_wallet_paid_multisend_names_the_funder(self):
        tx = "0x" + "32" * 32
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.TEAM, 40, self.MINT_BLOCK + 3, "0x" + "33" * 32),
            self.transfer(self.TEAM, self.MULTISEND, 30, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, tx) for w in self.DROPPED),
        )

        report = self.assert_parity(0, history=history)

        air = report["launch"]["airdropped"]
        self.assertEqual(sorted(air["wallets"]), sorted(self.DROPPED + [self.TEAM]))
        self.assertEqual(air["funders_not_creator"], [self.TEAM])
        self.assertAlmostEqual(air["share"], 0.04)
        self.assertIn("Before the pool, the team's multisend sent 3.0% of supply to 3 wallets (airdrop-style; same-transaction presale payouts look the same); 1 team wallet other than the creator paid it.", cc.fmt(report).splitlines())

    def test_streaming_contract_paid_by_an_outsider_once_is_not_a_multisend(self):
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.MULTISEND, 20, self.MINT_BLOCK + 4, "0x" + "34" * 32),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 4, "0x" + "34" * 32) for w in self.DROPPED[:2]),
            self.transfer(self.CREATOR, self.OUTSIDER, 20, self.MINT_BLOCK + 3, "0x" + "35" * 32),
            self.transfer(self.OUTSIDER, self.DESTINATIONS[0], 5, self.MINT_BLOCK + 3, "0x" + "36" * 32),
            self.transfer(self.OUTSIDER, self.MULTISEND, 10, self.MINT_BLOCK + 5, "0x" + "37" * 32),
            self.transfer(self.MULTISEND, self.DROPPED[2], 10, self.MINT_BLOCK + 5, "0x" + "37" * 32),
        )

        report = self.assert_parity(0, history=history)

        self.assertEqual(report["launch"]["airdropped"]["wallets"], [self.OUTSIDER])
        self.assertNotIn("funders_not_creator", report["launch"]["airdropped"])
        self.assertTrue(any("before the listed pool" in c for c in report["cant_check"]), report["cant_check"])

    def assert_not_a_multisend(self, report, airdropped=None):
        self.assertNotIn("multisend", cc.fmt(report))
        self.assertEqual(report["launch"].get("airdropped", {}).get("wallets"), airdropped)
        self.assertNotIn("funders_not_creator", report["launch"].get("airdropped", {}))
        self.assertTrue(any("before the listed pool" in c for c in report["cant_check"]), report["cant_check"])

    def test_streaming_creator_paid_contract_that_logged_a_pool_trade_is_not_a_multisend(self):
        tx = "0x" + "38" * 32
        self.TRADES = [{"address": self.MULTISEND, "blockNumber": hex(self.MINT_BLOCK + 5), "transactionHash": tx,
                        "topics": [cc.POOL_TRADE[0]], "data": "0x" + "0" * 128}]
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.MULTISEND, 30, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, tx) for w in self.DROPPED),
        )

        self.assert_not_a_multisend(self.assert_parity(0, history=history))

    def test_streaming_contract_paid_by_another_contract_is_not_a_multisend(self):
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.UNLISTED, 50, self.MINT_BLOCK + 2, "0x" + "39" * 32),
            *[row for i, w in enumerate(self.DROPPED) for row in (
                self.transfer(self.UNLISTED, self.MULTISEND, 10, self.MINT_BLOCK + 4 + i, "0x" + f"{0x60 + i:064x}"),
                self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 4 + i, "0x" + f"{0x60 + i:064x}"))],
        )

        self.assert_not_a_multisend(self.assert_parity(0, history=history))

    def test_streaming_payer_the_creator_never_paid_is_not_a_team_wallet(self):
        tx = "0x" + "3a" * 32
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.TEAM, 40, self.MINT_BLOCK + 2, "0x" + "3b" * 32),
            self.transfer(self.TEAM, self.OUTSIDER, 30, self.MINT_BLOCK + 3, "0x" + "3c" * 32),
            self.transfer(self.OUTSIDER, self.MULTISEND, 30, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, tx) for w in self.DROPPED),
        )

        self.assert_not_a_multisend(self.assert_parity(0, history=history), [self.TEAM])

    def test_streaming_team_payment_smaller_than_the_send_is_not_a_multisend(self):
        tx = "0x" + "3d" * 32
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.OUTSIDER, 50, self.MINT_BLOCK + 2, "0x" + "3e" * 32),
            self.transfer(self.OUTSIDER, self.MULTISEND, 50, self.MINT_BLOCK + 3, "0x" + "3f" * 32),
            self.transfer(self.CREATOR, self.MULTISEND, 1, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, tx) for w in self.DROPPED),
        )

        self.assert_not_a_multisend(self.assert_parity(0, history=history), [self.OUTSIDER])

    def test_streaming_multisend_to_contracts_only_names_no_funder(self):
        tx = "0x" + "40" * 32
        history = self.multisend_history(
            self.transfer(self.CREATOR, self.TEAM, 40, self.MINT_BLOCK + 3, "0x" + "41" * 32),
            self.transfer(self.TEAM, self.MULTISEND, 30, self.MINT_BLOCK + 5, tx),
            *(self.transfer(self.MULTISEND, v, 10, self.MINT_BLOCK + 5, tx) for v in self.VAULTS),
        )

        report = self.assert_parity(0, history=history)

        air = report["launch"]["airdropped"]
        self.assertEqual(air["wallets"], [self.TEAM])
        self.assertAlmostEqual(air["share"], 0.01)
        self.assertNotIn("funders_not_creator", air)

    def many_multisends_history(self):
        sends = []
        for i, (contract, wallet) in enumerate(zip(self.MULTISENDS, self.recipients())):
            tx = "0x" + f"{0x80 + i:064x}"
            sends += [self.transfer(self.CREATOR, contract, 10, self.MINT_BLOCK + 3, tx),
                      self.transfer(contract, wallet, 10, self.MINT_BLOCK + 3, tx)]
        return self.multisend_history(*sends)

    def recipients(self):
        return ["0x" + f"{value:02x}" * 20 for value in range(0x40, 0x40 + len(self.MULTISENDS))]

    def test_streaming_pool_trade_guard_asks_for_at_most_10_addresses_at_a_time(self):
        with mock.patch.object(cc.Rpc, "_retry_sleep", lambda *a, **k: None):
            report = self.assert_parity(0, history=self.many_multisends_history())

        air = report["launch"]["airdropped"]
        self.assertEqual(sorted(air["wallets"]), sorted(self.recipients()))
        self.assertAlmostEqual(air["share"], 0.11)
        self.assertIn("Before the pool, the team's multisends sent 11.0% of supply to 11 wallets (airdrop-style; "
                      "same-transaction presale payouts look the same).", cc.fmt(report).splitlines())
        self.assertFalse(any("before the listed pool" in c for c in report["cant_check"]), report["cant_check"])

    def test_streaming_pool_trade_guard_error_keeps_the_contracts_as_unknown(self):
        self.TRADE_ERROR = {"code": -32005, "message": "rate limited"}
        with mock.patch.object(cc.Rpc, "_retry_sleep", lambda *a, **k: None):
            report = self.assert_parity(0, history=self.multisend_history(
                self.transfer(self.CREATOR, self.MULTISEND, 30, self.MINT_BLOCK + 5, "0x" + "42" * 32),
                *(self.transfer(self.MULTISEND, w, 10, self.MINT_BLOCK + 5, "0x" + "42" * 32) for w in self.DROPPED),
            ))

        self.assert_not_a_multisend(report)

    def test_prestarted_v4_lookup_reuses_the_main_transfer_fetch(self):
        transfer_reads = []

        self.run_check(2, streaming=True, transfer_reads=transfer_reads, v4=True)

        self.assertEqual(transfer_reads, [(self.MINT_BLOCK, self.HEAD)])

    def test_incomplete_streaming_scan_ignores_all_provisional_launch_state(self):
        report, holder_calls = self.run_check(2, streaming=True, replay_cap=2)
        self.assertEqual(report["launch"]["first_buy_block"], self.MINT_BLOCK)
        self.assertNotIn("airdropped", report["launch"])
        self.assertIsNone(holder_calls[0][0])
        self.assertIsNone(holder_calls[0][1])

    def test_cluster_trades_match_streaming_on_the_full_history_path(self):
        import cluster_selling
        import contract_traps

        manager, router = cc.V4_POOL_MANAGERS["base"], contract_traps.ROUTER_BY_CHAIN["base"]
        from_pool, from_manager, from_router, from_creator, from_funder = ("0x" + f"{v:02x}" * 20
                                                                           for v in range(0xe1, 0xe6))
        rows = [(cc.ZERO, self.CREATOR, 1_000, self.MINT_BLOCK), (self.CREATOR, self.POOL, 600, self.MINT_BLOCK + 1),
                (self.CREATOR, manager, 100, self.MINT_BLOCK + 2), (self.CREATOR, router, 100, self.MINT_BLOCK + 3),
                (self.POOL, from_pool, 10, self.MINT_BLOCK + 10), (manager, from_manager, 20, self.MINT_BLOCK + 11),
                (router, from_router, 30, self.MINT_BLOCK + 12), (self.CREATOR, from_creator, 40, self.MINT_BLOCK + 13),
                (self.CREATOR, self.FUNDER, 50, self.MINT_BLOCK + 14),
                (self.FUNDER, from_funder, 50, self.MINT_BLOCK + 15),
                (from_pool, self.POOL, 4, 190_000)]
        history = [self.transfer(frm, to, raw, block, "0x" + f"{60 + i:064x}")
                   for i, (frm, to, raw, block) in enumerate(rows)]
        hop = "0x" + "e7" * 20
        history += [self.transfer(from_manager, hop, 5, 190_001, "0x" + "5e" * 32),
                    self.transfer(hop, self.POOL, 5, 190_001, "0x" + "5e" * 32),
                    self.transfer(from_router, hop, 3, 190_002, "0x" + "7a" * 32),
                    self.transfer(hop, self.POOL, 3, 190_002, "0x" + "7b" * 32)]
        seen = {}

        def stage(cc_, rpc, r, head, supply_raw, balances, trades, clock=None):
            seen[streaming] = trades
            r["cluster_selling"] = {"cant_check": [], "notes": []}
            return r["cluster_selling"]

        with mock.patch.object(cluster_selling, "add_evm_cluster_selling", side_effect=stage):
            for streaming in (True, False):
                self.run_check(0, streaming=streaming, history=history)
        streamed, full = seen[True], seen[False]
        self.assertEqual(full.recent_from_block, self.HEAD - 86_400 // 3)
        self.assertEqual(full.recent_from_block, streamed.recent_from_block)
        self.assertEqual(full.sources, streamed.sources)
        self.assertEqual(full.rows, streamed.rows)
        self.assertEqual(full.first_receive, streamed.first_receive)
        self.assertEqual(full.rows[from_pool], [1, 10, 1, 4, 1, 4, 190_000])
        self.assertEqual(full.rows[from_manager], [1, 20, 1, 5, 1, 5, 190_001])  # sold through an intermediary
        self.assertEqual(full.rows[hop], [0, 0, 1, 3, 1, 3, 190_002])  # a later tx in the same block is the hop's own
        self.assertEqual(full.rows[from_router], [1, 30, 0, 0, 0, 0, None])
        for wallet in (from_creator, from_funder, self.FUNDER):
            self.assertNotIn(wallet, full.rows)

    def test_recent_retention_uses_current_not_launch_era_block_time(self):
        seen = []
        original = cc.TransferReplay

        class RecordingReplay(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                seen.append(self.recent_from_block)

        with mock.patch.object(cc, "TransferReplay", RecordingReplay):
            self.run_check(2, streaming=True, variable_block_time=True)

        self.assertEqual(seen, [self.HEAD - 86_400])


class Flags(unittest.TestCase):
    def base(self, **kw):
        r = {"supply": {"real_fdv": 4.4e6}, "market": {"dex_fdv": 4.5e6}, "creator": CREATOR,
             "creator_share": 0.0, "clusters": [], "holders": {}}
        r.update(kw)
        return r

    def test_clean_report_has_no_flags(self):
        self.assertEqual(cc.flags(self.base()), [])

    def test_creator_share_over_5pct(self):
        self.assertIn("40.0%", cc.flags(self.base(creator_share=0.40))[0])

    def test_dexscreener_fdv_mismatch(self):
        f = cc.flags(self.base(market={"dex_fdv": 17.5e6}))
        self.assertTrue(any("DexScreener FDV" in x for x in f))

    def test_creator_funded_cluster_names_the_creator(self):
        f = cc.flags(self.base(clusters=[{"funder": CREATOR, "wallets": ["0xa"] * 18, "bought_share": 0.259,
                                          "held_share": 0.229}]))
        self.assertTrue(f[0].startswith("The creator funded 18"))

    def test_cluster_flow_note_joins_without_dot_semicolon(self):
        f = cc.flags(self.base(clusters=[{"funder": CREATOR, "wallets": ["0xa"] * 4, "bought_share": 0.50,
                                          "held_share": 0.0, "flow_note": "; they hold 0.0% now (sold 50.0% into the pools)."}]))
        self.assertIn("bought 50.0%; they hold 0.0% now", f[0])
        self.assertNotIn(".;", f[0])

    def test_busy_creator_keeps_creator_name_and_flow_note(self):
        flow = "; they hold 0.0% now (sold 22.0% into the pools)."
        f = cc.flags(self.base(
            launch={"early_buyers": 40},
            clusters=[{"funder": CREATOR, "wallets": ["0xa"] * 6, "buyer_share": 0.15,
                       "bought_share": 0.22, "held_share": 0.0, "busy": True, "flow_note": flow}],
        ))
        self.assertTrue(f[0].startswith("The creator funded 6 first-minutes buyers"), f)
        self.assertIn("sold 22.0% into the pools", f[0])
        self.assertNotIn("could be an exchange", f[0])

    def test_busy_cluster_flag_shows_coverage_and_ambiguity(self):
        funder = "0x" + "ab" * 20
        wallets = ["0x" + f"{i:040x}" for i in range(34)]
        f = cc.flags(self.base(
            launch={"early_buyers": 60},
            clusters=[{"funder": funder, "wallets": wallets, "buyer_share": 34 / 60,
                       "bought_share": 0.41, "held_share": 0.0, "busy": True}],
        ))
        self.assertIn("busy wallet", f[0].lower())
        self.assertIn("funded 34 of 60 first-window buyers (56.7%)", f[0])
        self.assertIn("exchange, faucet or bot hub, or one operator", f[0])


class RpcBatch(unittest.TestCase):
    def setUp(self):
        self._http, self._sleep = cc.http_json, cc.time.sleep
        cc.time.sleep = lambda s: None

    def tearDown(self):
        cc.http_json, cc.time.sleep = self._http, self._sleep

    def test_item_error_is_retried_not_read_as_empty(self):
        # Robinhood's RPC rate-limits single items inside a batch (Nov 10); those must not become empty blocks
        replies = [[{"id": 0, "result": "0x1"}, {"id": 1, "error": {"code": 429}}],
                   [{"id": 0, "result": "0x1"}, {"id": 1, "result": "0x2"}]]
        cc.http_json = lambda url, body=None, **kw: replies.pop(0)
        self.assertEqual(cc.Rpc("u", 1000, 1).batch([("m", []), ("m", [])]), ["0x1", "0x2"])

    def test_each_rate_limited_batch_item_lowers_the_inflight_cap(self):
        replies = [
            [{"id": i, "error": {"code": 429, "message": "rate limited"}} for i in range(3)],
            [{"id": i, "result": hex(i)} for i in range(3)],
        ]
        cc.http_json = lambda url, body=None, **kw: replies.pop(0)
        rpc = cc.Rpc("u", 1000, 1, max_inflight=8)

        self.assertEqual(rpc.batch([("m", [])] * 3), ["0x0", "0x1", "0x2"])
        self.assertEqual(rpc.rate_limited, 3)
        self.assertEqual(rpc.max_inflight, 5)

    def test_reverted_item_returns_none_without_retry(self):
        calls = []

        def one_revert(url, body=None, **kw):
            calls.append((url, body))
            return [{"id": 1, "result": "0x2"}, {"id": 0, "error": {"code": 3, "message": "execution reverted"}}]

        cc.http_json = one_revert
        self.assertEqual(cc.Rpc("u", 1000, 1).batch([("m", []), ("m", [])]), [None, "0x2"])
        self.assertEqual(len(calls), 1)

    def test_non_batch_fallback_keeps_old_call_signature_without_hook(self):
        class SingleOnlyRpc(cc.Rpc):
            def call(self, method, params, deadline=None):
                return method

        rpc = SingleOnlyRpc("u", 1000, 1)
        rpc._request = lambda url, body, deadline=None: {"error": "batches unsupported"}
        self.assertEqual(rpc.batch([("first", []), ("second", [])]), ["first", "second"])

    def test_block_search_never_asks_for_ancient_blocks(self):
        # publicnode refuses old blocks as archive requests, so the search starts near the target time
        asked = []
        r = cc.Rpc("u", 1000, 1)
        r.block_ts = lambda n: asked.append(n) or n * 2  # 2s blocks, block n at t = 2n
        self.assertEqual(r.block_at(2 * 9_990_000, 10_000_000, 20_000_000, 2.0), 9_990_000)
        self.assertGreater(min(asked), 9_900_000)


class RpcCall(unittest.TestCase):
    def setUp(self):
        self._http, self._sleep = cc.http_json, cc.time.sleep
        cc.time.sleep = lambda s: None

    def tearDown(self):
        cc.http_json, cc.time.sleep = self._http, self._sleep

    def test_execution_reverted_is_not_retried(self):
        calls = []

        def reverted(url, body=None, **kw):
            calls.append((url, body))
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "execution reverted"}}

        cc.http_json = reverted
        with self.assertRaisesRegex(RuntimeError, "execution reverted"):
            cc.Rpc("u", 1000, 1).call("eth_call", [])
        self.assertEqual(len(calls), 1)

    def test_logs_range_limit_error_is_not_retried(self):
        calls = []

        def limited(url, body=None, **kw):
            calls.append((url, body))
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "query spans 13223085 blocks; narrow the block range"}}

        cc.http_json = limited
        with self.assertRaisesRegex(RuntimeError, "query spans"):
            cc.Rpc("u", 1000, 1).call("eth_getLogs", [{}])
        self.assertEqual(len(calls), 1)

    def test_json_rpc_rate_limit_is_counted(self):
        replies = [
            {"error": {"code": -32005, "message": "rate limit exceeded"}},
            {"result": "0x2a"},
        ]
        cc.http_json = lambda url, body=None, **kw: replies.pop(0)
        rpc = cc.Rpc("u", 1000, 1)
        self.assertEqual(rpc.call("eth_blockNumber", []), "0x2a")
        self.assertEqual(rpc.rate_limited, 1)

    def test_request_count_is_thread_safe(self):
        rpc = cc.Rpc("u", 1000, 8)
        rpc._request = lambda url, body, deadline=None, retry_hook=None: {"result": True}
        with cc.ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda _: rpc.call_once("method", []), range(1000)))
        self.assertEqual(rpc.request_count, 1000)

    def test_global_inflight_cap_is_shared_across_threads(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def reply(url, body=None, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            self._sleep(0.01)
            with lock:
                active -= 1
            return {"result": True}

        cc.http_json = reply
        rpc = cc.Rpc("u", 1000, 12, max_inflight=3)
        with cc.ThreadPoolExecutor(12) as executor:
            list(executor.map(lambda _: rpc.call_once("method", []), range(24)))
        self.assertEqual(peak, 3)

    def test_inflight_cap_lowers_on_rate_limit_and_recovers_after_clean_replies(self):
        replies = [
            {"error": {"code": 429, "message": "rate limited"}},
            {"result": True},
        ]
        cc.http_json = lambda url, body=None, **kwargs: replies.pop(0) if replies else {"result": True}
        rpc = cc.Rpc("u", 1000, 1, max_inflight=4)

        self.assertTrue(rpc.call("method", []))
        self.assertEqual(rpc.max_inflight, 3)
        for _ in range(cc.INFLIGHT_RECOVERY_REPLIES - 1):
            self.assertTrue(rpc.call_once("method", []))
        self.assertEqual(rpc.max_inflight, 4)

    def test_oversize_logs_refused_with_http_400_are_split(self):
        import io
        body = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Log response size exceeded."}}'
        asked = []

        def reply(req, timeout=None):
            f = cc.json.loads(req.data)["params"][0]
            a, b = int(f["fromBlock"], 16), int(f["toBlock"], 16)
            asked.append((a, b))
            if b - a > 100:
                raise cc.urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))

            class R(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *e): pass
            return R(b'{"jsonrpc":"2.0","id":1,"result":[{"blockNumber":"0x1"}]}')

        cc.http_json = self._http
        saved = cc.urllib.request.urlopen
        cc.urllib.request.urlopen = reply
        try:
            got, done = cc.Rpc("https://rpc.example", 1000, 1).logs({}, 0, 399)
        finally:
            cc.urllib.request.urlopen = saved
        self.assertTrue(done)
        self.assertEqual(len(got), 4)
        self.assertEqual(asked[0], (0, 399))


    def test_logs_response_too_big_is_not_retried(self):
        calls = []

        def too_big(url, body=None, **kw):
            calls.append(body)
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Response is too big"}}

        cc.http_json = too_big
        with self.assertRaisesRegex(RuntimeError, "too big"):
            cc.Rpc("u", 1000, 1).call("eth_getLogs", [{}])
        self.assertEqual(len(calls), 1)

class HttpJson(unittest.TestCase):
    def setUp(self):
        self._open, self._sleep = cc.urllib.request.urlopen, cc.time.sleep
        cc.time.sleep = lambda s: None

    def tearDown(self):
        cc.urllib.request.urlopen, cc.time.sleep = self._open, self._sleep

    def test_archive_refusal_is_not_retried_as_throttling(self):
        # publicnode BNB without a token (Nov 11): old state answers HTTP 403 "Archive requests require a personal
        # token"; it must reach the pruned-state fallbacks as a RuntimeError, not be retried as rate limiting
        import io
        body = b'{"jsonrpc":"2.0","error":{"code":-32602,"message":"Archive requests require a personal token."},"id":1}'
        calls = []

        def refuse(req, timeout=None):
            calls.append(req)
            raise cc.urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(body))

        cc.urllib.request.urlopen = refuse
        with self.assertRaisesRegex(RuntimeError, "Archive"):
            cc.http_json("https://rpc.example", {})
        self.assertEqual(len(calls), 1)

    def test_json_rpc_error_in_http_400_is_returned(self):
        # some hosted RPCs (Nov 16) send a refused eth_getLogs as HTTP 400 with the JSON-RPC error in the body;
        # the caller must see the error to split the range, not an HTTPError
        import io
        body = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Log response size exceeded."}}'
        calls = []

        def refuse(req, timeout=None):
            calls.append(req)
            raise cc.urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))

        cc.urllib.request.urlopen = refuse
        self.assertEqual(cc.http_json("https://rpc.example", {})["error"]["message"], "Log response size exceeded.")
        self.assertEqual(len(calls), 1)

    def test_http_400_without_json_rpc_error_raises(self):
        import io

        def refuse(req, timeout=None):
            raise cc.urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(b"bad request"))

        cc.urllib.request.urlopen = refuse
        with self.assertRaises(cc.urllib.error.HTTPError):
            cc.http_json("https://rpc.example", {})

    def test_rpc_charge_hook_counts_http_transport_retries(self):
        import io

        replies = [cc.urllib.error.URLError("reset"), io.BytesIO(b'{"result":"0x1"}')]

        def open_reply(req, timeout=None):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        cc.urllib.request.urlopen = open_reply
        charges = []
        self.assertEqual(
            cc.Rpc("https://rpc.example", 100, 1).call(
                "eth_blockNumber", [], request_hook=charges.append,
            ),
            "0x1",
        )
        self.assertEqual(charges, [1, 1])

    def test_rpc_releases_its_inflight_slot_during_retry_backoff(self):
        import io

        replies = [cc.urllib.error.URLError("reset"), io.BytesIO(b'{"result":"0x1"}')]

        def open_reply(req, timeout=None):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        rpc = cc.Rpc("https://rpc.example", 100, 1, max_inflight=2)
        active_during_sleep = []
        cc.urllib.request.urlopen = open_reply
        rpc._cancelled.wait = lambda seconds: active_during_sleep.append(rpc._inflight) or False

        self.assertEqual(rpc.call("eth_blockNumber", []), "0x1")
        self.assertEqual(active_during_sleep, [0])

    def test_retry_backoff_runs_outside_request_context(self):
        import io

        active = 0
        active_during_sleep = []
        replies = [cc.urllib.error.URLError("reset"), io.BytesIO(b'{"result":"0x1"}')]

        @contextlib.contextmanager
        def request_context():
            nonlocal active
            active += 1
            try:
                yield
            finally:
                active -= 1

        def open_reply(req, timeout=None):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        cc.urllib.request.urlopen = open_reply
        cc.time.sleep = lambda seconds: active_during_sleep.append(active)
        self.assertEqual(
            cc.http_json("https://rpc.example", {}, tries=2, request_context=request_context),
            {"result": "0x1"},
        )
        self.assertEqual(active_during_sleep, [0])

    def test_retry_backoff_can_be_cancelled(self):
        class Cancelled:
            def wait(self, seconds):
                return True

        cc.urllib.request.urlopen = lambda *args, **kwargs: (_ for _ in ()).throw(
            cc.urllib.error.URLError("reset")
        )
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            cc.http_json(
                "https://example.invalid", tries=2, deadline=cc.MONO() + 10,
                cancel_event=Cancelled(),
            )


class NoArchive(unittest.TestCase):
    """publicnode Base/BNB without a token (Nov 11): an old token's first pool is past the RPC's recent state."""

    def setUp(self):
        self._saved = cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag

        class FakeRpc:
            url = "https://base-rpc.publicnode.com"

            def __init__(self, *a):
                pass

            def eth_call(self, to, data):
                return "0x12" if data == "0x313ce567" else hex(10**27)

            def batch(self, calls, deadline=None):
                return ["0x0"] * len(calls)

            def call(self, method, params, deadline=None):
                return "0x3556f6d"

            def block_ts(self, n):
                return n * 2

            def block_at(self, *a):
                raise RuntimeError('{"error":{"message":"Archive requests require a personal token."}}')

        cc.Rpc = FakeRpc
        cc.market = lambda addr, chain: ("base", {"symbol": "OLD", "price": 1.0, "liquidity": 1.0, "dex_fdv": 1.0,
                                                 "first_pair_ts": 1, "pairs": []})
        cc.gt_holders = lambda chain, addr: None
        cc.copycat.find_copycat_flag = lambda *a, **k: (None, None, None)

    def tearDown(self):
        cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag = self._saved

    def test_old_token_reports_failed_automatic_attempt(self):
        r = cc.check("0x" + "ab" * 20, "base", any_age=None)
        self.assertTrue(any("attempted automatically" in n and "couldn't run" in n for n in r["notes"]), r["notes"])
        self.assertFalse(any("ran automatically" in n for n in r["notes"]), r["notes"])

    def test_report_says_launch_checks_did_not_run(self):
        out = cc.fmt(cc.check("0x" + "ab" * 20, "base", any_age=None))
        self.assertIn("launch checks didn't run", out)
        self.assertNotIn("Too many transfers", out)


class AgeGate(unittest.TestCase):
    def setUp(self):
        import dump_explainer
        self._saved = cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag
        self._dump_saved = dump_explainer.add_evm_dump_explainer
        dump_explainer.add_evm_dump_explainer = lambda *args, **kwargs: None
        made = []

        class FakeRpc:
            url = "https://rpc.example"

            def __init__(self, *a):
                self.logs_calls = 0
                made.append(self)

            def eth_call(self, to, data):
                if data == "0x313ce567":
                    return "0x12"
                if data == "0x18160ddd":
                    return hex(10**24)
                if data.startswith("0x70a08231"):
                    return "0x0"
                raise AssertionError((to, data))

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_call":
                        out.append("0x0")
                    else:
                        raise AssertionError((m, p))
                return out

            def call(self, method, params, deadline=None):
                if method == "eth_blockNumber":
                    return hex(2_000_000)
                raise AssertionError((method, params))

            def block_ts(self, n):
                return n

            def logs(self, flt, frm, to, cap=None):
                self.logs_calls += 1
                return [], True

        cc.Rpc = FakeRpc
        cc.market = lambda addr, chain: ("base", {"symbol": "OLD", "price": 1.0, "liquidity": 1.0, "dex_fdv": 1.0,
                                                   "first_pair_ts": 2_000_000 - 16 * 86400, "pairs": [], "pairs_any": [], "pair_liquidity": {}})
        cc.gt_holders = lambda chain, addr: None
        cc.copycat.find_copycat_flag = lambda *a, **k: (None, None, None)
        self.made = made

    def tearDown(self):
        import dump_explainer
        cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag = self._saved
        dump_explainer.add_evm_dump_explainer = self._dump_saved

    def test_old_coin_skips_launch_checks_without_log_scans(self):
        import dump_explainer
        calls = []
        dump_explainer.add_evm_dump_explainer = lambda *args, **kwargs: calls.append(args)
        r = cc.check("0x" + "ab" * 20, "base", any_age=False)
        self.assertEqual(self.made[0].logs_calls, 0)
        self.assertEqual(calls, [])
        self.assertEqual(
            r["dump_explainer"]["cant_check"],
            ["couldn't check dump sellers: skipped by --quick"],
        )
        self.assertTrue(any("16 days old" in n and "first 7 days" in n for n in r["notes"]), r["notes"])
        self.assertIn("launch checks didn't run", cc.fmt(r))

    def test_quick_old_coin_says_the_creator_linked_check_was_skipped(self):
        r = cc.check("0x" + "ab" * 20, "base", any_age=False)
        self.assertIn("Creator-linked wallets: couldn't check: skipped by --quick.", r["cant_check"])

    def test_no_serial_records_the_skip_reason(self):
        r = cc.check("0x" + "ab" * 20, "base", any_age=False, serial=False)
        self.assertIn("couldn't check: serial-launcher skipped (--no-serial)", r["cant_check"])
        self.assertEqual(r["serial"]["error"], "serial-launcher skipped (--no-serial)")

    def test_quick_old_coin_early_line_says_lp_checks_were_skipped(self):
        r = cc.check("0x" + "ab" * 20, "base", any_age=False)
        self.assertIn("LP checks were skipped", r["early_verdict"]["verdict"])
        self.assertNotEqual(r["early_verdict"]["verdict"], "No LP or contract trap found yet.")

    def test_market_keeps_each_pool_native_price_for_v4_currency_order(self):
        token = "0x" + "ab" * 20
        pool = "0x" + "cd" * 32
        payload = {"pairs": [{
            "chainId": "base", "pairAddress": pool, "pairCreatedAt": 1000,
            "baseToken": {"address": token, "symbol": "COIN"},
            "quoteToken": {"address": "0x" + "ef" * 20},
            "priceUsd": "2", "priceNative": "0.25", "fdv": 100,
            "liquidity": {"usd": 1000, "base": 100},
        }]}
        with mock.patch.object(cc, "http_json", return_value=payload):
            _, market = self._saved[1](token, "base")
        self.assertEqual(market["pair_price_native"], {pool: 0.25})


class AnyAge(unittest.TestCase):
    """Automatic and explicit any-age checks on a 16-day-old coin."""
    TOKEN = "0x" + "ab" * 20
    POOL = "0x" + "cd" * 20
    MAKER = "0x" + "c1" * 20
    FUNDER = "0x" + "f1" * 20
    BUYERS = ["0x" + "a1" * 20, "0x" + "a2" * 20, "0x" + "a3" * 20]
    HEAD = 2_000_000
    MINT = HEAD - 16 * 86400 - 100

    def setUp(self):
        import contract_traps
        import creator
        import dump_explainer
        import serial_launcher
        import snipers
        t = self
        self._saved = [(cc, n, getattr(cc, n)) for n in ("Rpc", "market", "gt_holders", "first_funders", "lp_control",
                                                          "lp_control_v4", "liquidity_pulls", "check")]
        self._saved += [(creator, "add_evm_creator_context", creator.add_evm_creator_context),
                        (creator, "add_evm_creator_history", creator.add_evm_creator_history),
                        (dump_explainer, "add_evm_dump_explainer", dump_explainer.add_evm_dump_explainer),
                        (serial_launcher, "check", serial_launcher.check),
                        (snipers, "evm_wallet_profiles", snipers.evm_wallet_profiles),
                        (cc.copycat, "find_copycat_flag", cc.copycat.find_copycat_flag),
                        (cc.holder_patterns, "evm_holder_pattern_flags", cc.holder_patterns.evm_holder_pattern_flags),
                        (contract_traps, "check_contract_traps", contract_traps.check_contract_traps)]
        made = []

        def log(frm, to, amt, block):
            return {"blockNumber": hex(block), "transactionHash": "0x" + "7" * 64, "data": hex(amt),
                    "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]]}

        transfers = [log(cc.ZERO, t.MAKER, 10**24, t.MINT), log(t.MAKER, t.POOL, 9 * 10**23, t.MINT)]
        transfers += [log(t.POOL, b, 5 * 10**22, t.MINT + 10) for b in t.BUYERS]
        balances = {t.MAKER: 10**23, t.POOL: 75 * 10**22, **{b: 5 * 10**22 for b in t.BUYERS}}

        class FakeRpc:
            url = "https://rpc.example"
            chunk = 50000

            def __init__(self, *a):
                self.logs_calls = 0
                made.append(self)

            def eth_call(self, to, data):
                if data == "0x313ce567":
                    return "0x12"
                if data == "0x18160ddd":
                    return hex(10**24)
                if data.startswith("0x70a08231"):
                    return hex(balances.get("0x" + data[-40:], 0))
                raise AssertionError((to, data))

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_call":
                        out.append(hex(balances.get("0x" + p[0]["data"][-40:], 0)))
                    elif m == "eth_getCode":
                        out.append("0x6080" if p[0] in (t.POOL, t.TOKEN) else "0x")
                    elif m == "eth_getBlockByNumber":
                        out.append({"timestamp": p[0]})
                    elif m == "eth_getTransactionCount":
                        out.append("0x5")
                    else:
                        raise AssertionError((m, p))
                return out

            def call(self, method, params, deadline=None):
                if method == "eth_blockNumber":
                    return hex(t.HEAD)
                if method == "eth_getTransactionByHash":
                    return {"from": t.MAKER}
                if method == "eth_getTransactionReceipt":
                    return {"logs": []}
                raise AssertionError((method, params))

            def block_ts(self, n):
                return n

            def block_at(self, ts, head, head_ts, bt):
                return ts

            def logs(self, flt, frm, to, cap=None):
                self.logs_calls += 1
                rows = [l for l in transfers if frm <= int(l["blockNumber"], 16) <= to
                        and all(a == b for a, b in zip(flt["topics"], l["topics"]))]
                return rows, True

        cc.Rpc = FakeRpc
        cc.market = lambda addr, chain: ("base", {"symbol": "OLD", "price": 1.0, "liquidity": 50000.0, "dex_fdv": 1e6,
                                                   "first_pair_ts": t.HEAD - 16 * 86400, "pairs": [t.POOL],
                                                   "pairs_any": [t.POOL], "pair_liquidity": {t.POOL: 50000.0}})
        cc.gt_holders = lambda chain, addr: None
        cc.first_funders = lambda rpc, wallets, t0, end, bt, r: ([(t.FUNDER, w) for w in wallets], 0)
        self.lp_scans = []
        cc.lp_control = lambda *a, **k: self.lp_scans.append("control") or ([], [])
        cc.lp_control_v4 = lambda *a, **k: self.lp_scans.append("control v4") or ([], [])
        cc.liquidity_pulls = lambda *a, **k: self.lp_scans.append("pulls") or []
        creator.add_evm_creator_context = lambda *a, **k: []
        creator.add_evm_creator_history = lambda *a, **k: []
        dump_explainer.add_evm_dump_explainer = lambda *a, **k: None
        self.serial_calls = []
        serial_launcher.check = lambda cc, rpc, r, token, launch_block, head, **kwargs: self.serial_calls.append(
            (token, launch_block, head)
        ) or r.update(
            serial={"sources": [], "siblings_7d": 0, "siblings_30d": 0, "examples": [],
                    "traced": 0, "total": 0, "partial": False, "provider": "fake", "cached": 0}
        ) or []
        snipers.evm_wallet_profiles = lambda rpc, wallets: {}
        cc.copycat.find_copycat_flag = lambda *a, **k: (None, None, None)
        cc.holder_patterns.evm_holder_pattern_flags = lambda *a, **k: ([], [])
        contract_traps.check_contract_traps = lambda *a, **k: {}
        self.made = made

    def tearDown(self):
        for mod, name, value in self._saved:
            setattr(mod, name, value)

    def test_automatic_runs_full_checks_on_an_old_coin(self):
        r = cc.check(self.TOKEN, "base", any_age=None)
        self.assertGreater(self.made[0].logs_calls, 0)
        self.assertEqual(r["creator"], self.MAKER)
        self.assertEqual([(c["funder"], sorted(c["wallets"])) for c in r["clusters"]], [(self.FUNDER, self.BUYERS)])
        self.assertIn("top", r["holders"])
        self.assertTrue(any("16 days old" in n and "ran automatically" in n and "takes minutes" in n
                            for n in r["notes"]), r["notes"])
        self.assertEqual(len(self.serial_calls), 1)

    def test_independent_stages_start_before_transfer_fetch_and_serial_waits_for_funders(self):
        import contract_traps
        import creator
        import creator_network
        import serial_launcher

        history_started = threading.Event()
        serial_started = threading.Event()
        network_started = threading.Event()
        lp_started = threading.Event()
        pulls_started = threading.Event()
        traps_started = threading.Event()
        fetch_started = threading.Event()
        base_rpc = cc.Rpc
        self_test = self

        class OrderedRpc(base_rpc):
            def logs(self, flt, frm, to, cap=None):
                if flt.get("topics") == [cc.TRANSFER] and cap == cc.MAX_LOGS:
                    fetch_started.set()
                    self_test.assertTrue(history_started.wait(0.5))
                    self_test.assertFalse(serial_started.is_set())
                    self_test.assertFalse(network_started.is_set())
                    self_test.assertTrue(lp_started.wait(0.5))
                    self_test.assertTrue(pulls_started.wait(0.5))
                    self_test.assertTrue(traps_started.wait(0.5))
                return super().logs(flt, frm, to, cap=cap)

        cc.Rpc = OrderedRpc

        def history(*args, **kwargs):
            history_started.set()
            self.assertTrue(fetch_started.wait(0.5))
            return []

        def lp(*args, **kwargs):
            lp_started.set()
            self.assertTrue(fetch_started.wait(0.5))
            return [], []

        creator.add_evm_creator_history = history
        serial_launcher.check = lambda *args, **kwargs: serial_started.set() or []
        creator_network.add_evm_creator_network = lambda *args, **kwargs: network_started.set() or {}
        cc.lp_control = lp
        cc.liquidity_pulls = lambda *args, **kwargs: pulls_started.set() or []
        contract_traps.check_contract_traps = lambda *args, **kwargs: traps_started.set() or {}
        market_data = cc.market(self.TOKEN, "base")[1]
        market_data["first_pair_ts"] = self.MINT
        cc.market = lambda addr, chain: ("base", market_data)
        old_max_age = cc.MAX_AGE_DAYS
        cc.MAX_AGE_DAYS = 30
        try:
            cc.check(self.TOKEN, "base", any_age=True)
        finally:
            cc.MAX_AGE_DAYS = old_max_age
        self.assertTrue(network_started.is_set())
        self.assertTrue(serial_started.is_set())

    def test_early_verdict_does_not_wait_for_full_transfer_history(self):
        import contract_traps
        import creator

        fetch_started = threading.Event()
        release_fetch = threading.Event()
        early_ready = threading.Event()
        base_rpc = cc.Rpc

        class SlowTransferRpc(base_rpc):
            def logs(self, flt, frm, to, cap=None):
                if flt.get("topics") == [cc.TRANSFER] and cap == cc.MAX_LOGS:
                    fetch_started.set()
                    release_fetch.wait(1.0)
                return super().logs(flt, frm, to, cap=cap)

        cc.Rpc = SlowTransferRpc
        creator.add_evm_creator_history = lambda *args, **kwargs: []
        cc.lp_control = lambda *args, **kwargs: ([], [])
        contract_traps.check_contract_traps = lambda *args, **kwargs: {}
        outcome = {}

        def run_check():
            try:
                outcome["report"] = cc.check(
                    self.TOKEN, "base", any_age=True,
                    early_callback=lambda value: early_ready.set(),
                )
            except Exception as error:
                outcome["error"] = error

        worker = threading.Thread(target=run_check)
        worker.start()
        try:
            self.assertTrue(fetch_started.wait(0.5))
            self.assertTrue(early_ready.wait(0.5))
        finally:
            release_fetch.set()
            worker.join(2.0)
        self.assertFalse(worker.is_alive())
        if "error" in outcome:
            raise outcome["error"]

    def test_transfer_failure_cancels_prestarted_stages(self):
        base_rpc = next(value for module, name, value in self._saved if module is cc and name == "Rpc")
        rpc = base_rpc("https://rpc.invalid", 100, 1, max_inflight=2)
        release = threading.Event()
        all_started = threading.Event()
        started = 0
        lock = threading.Lock()
        stage_value = {"report": {}, "flags": [], "notes": [], "cant": []}

        def mark_started():
            nonlocal started
            with lock:
                started += 1
                if started == 3:
                    all_started.set()

        def spin():
            mark_started()
            while not release.is_set():
                rpc.call("eth_blockNumber", [])

        def history(*args):
            spin()
            return stage_value

        def contract(*args):
            spin()
            return stage_value

        def lp(*args):
            spin()
            return stage_value, None

        def http_json(url, body=None, **kwargs):
            item = body[0] if isinstance(body, list) else body
            if item["method"] == "eth_getLogs":
                raise OSError("fixture transfer failure")
            reply = {"jsonrpc": "2.0", "id": item["id"], "result": "0x1"}
            return [reply] if isinstance(body, list) else reply

        report = {
            "address": self.TOKEN, "chain": "base", "creator": self.MAKER,
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [], "extra_flags": [], "supply": {},
        }
        try:
            with mock.patch.object(cc, "http_json", side_effect=http_json), \
                    mock.patch.object(cc, "_creator_history_stage", side_effect=history), \
                    mock.patch.object(cc, "_contract_stage", side_effect=contract), \
                    mock.patch.object(cc, "_lp_stage", side_effect=lp):
                stages = cc._PrestartedEvmStages(
                    report, rpc, self.TOKEN, 1, 1, 10, 100, 20, True,
                    time.monotonic(), None, True, True, False,
                )
                self.assertTrue(all_started.wait(0.5))
                with self.assertRaisesRegex(OSError, "fixture transfer failure"):
                    rpc.logs(
                        {"address": self.TOKEN, "topics": [cc.TRANSFER]}, 10, 20,
                        cap=cc.MAX_LOGS, on_chunk=lambda rows: None,
                    )
                stages.shutdown(cancel_futures=True)
                ended = True
                for future in stages.futures.values():
                    try:
                        future.result(timeout=0.2)
                    except TimeoutError:
                        ended = False
        finally:
            release.set()
            if "stages" in locals():
                for future in stages.futures.values():
                    future.result(timeout=1.0)
        self.assertTrue(ended)

    def test_cancelled_prestarted_stages_do_not_publish_an_early_look(self):
        import contract_traps

        release_lp = threading.Event()
        callback_values = []

        class FakeRpc:
            request_count = 0
            rate_limited = 0

            def stage_counts(self, name):
                return 0, 0

            def account_stage(self, name):
                return contextlib.nullcontext()

        report = {
            "address": CREATOR,
            "chain": "base",
            "creator": CREATOR,
            "market": {"pairs": [], "pairs_any": [], "pair_liquidity": {}},
            "notes": [],
            "extra_flags": [],
            "supply": {},
        }

        def delayed_lp(*args, **kwargs):
            release_lp.wait(1.0)
            return ({"flags": [], "notes": [], "cant": [], "report": report}, None)

        with mock.patch.object(cc, "_lp_stage", side_effect=delayed_lp), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}):
            stages = cc._PrestartedEvmStages(
                report, FakeRpc(), CREATOR, 1, 1, 10, 100, 20, True,
                time.monotonic(), callback_values.append, False, True, False,
            )
            deadline = time.monotonic() + 1.0
            while not stages.futures["early_verdict"].running() and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertTrue(stages.futures["early_verdict"].running())
            stages.shutdown(cancel_futures=True)
            release_lp.set()
            for future in stages.futures.values():
                future.result(timeout=1.0)

        self.assertEqual(callback_values, [])
        self.assertNotIn("early_verdict", report)

    def test_default_still_skips_an_old_coin(self):
        r = cc.check(self.TOKEN, "base")
        self.assertEqual(self.made[0].logs_calls, 0)
        self.assertNotIn("launch", r)
        self.assertNotIn("clusters", r)
        self.assertNotIn("top", r["holders"])

    def test_false_keeps_the_quick_path(self):
        r = cc.check(self.TOKEN, "base", any_age=False)
        self.assertEqual(self.made[0].logs_calls, 0)
        self.assertNotIn("launch", r)
        self.assertNotIn("clusters", r)
        self.assertNotIn("top", r["holders"])
        self.assertTrue(any("full run is the default for older coins" in n and "this run used --quick" in n
                            for n in r["notes"]), r["notes"])
        self.assertFalse(any("Pass --quick" in n for n in r["notes"]), r["notes"])

    def test_any_age_finds_the_creator_and_their_share(self):
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertEqual(r["creator"], self.MAKER)
        self.assertAlmostEqual(r["creator_share"], 0.1)

    def test_any_age_finds_funder_clusters(self):
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertEqual([(c["funder"], sorted(c["wallets"])) for c in r["clusters"]], [(self.FUNDER, self.BUYERS)])
        self.assertAlmostEqual(r["clusters"][0]["held_share"], 0.15)

    def test_busy_funder_is_still_a_cluster(self):
        old = cc.BUSY_NONCE
        cc.BUSY_NONCE = 1
        try:
            r = cc.check(self.TOKEN, "base", any_age=True)
        finally:
            cc.BUSY_NONCE = old
        self.assertEqual([c["funder"] for c in r["clusters"]], [self.FUNDER])
        self.assertTrue(r["clusters"][0]["busy"])
        self.assertTrue(any("busy wallet" in f.lower() for f in r["flags"]), r["flags"])

    def test_any_age_labels_the_holders(self):
        r = cc.check(self.TOKEN, "base", any_age=True)
        kinds = {h["address"]: h["kind"] for h in r["holders"]["top"]}
        self.assertEqual(kinds, {self.POOL: "pool", self.MAKER: "creator", **{b: "person" for b in self.BUYERS}})

    def test_any_age_report_says_the_age_and_what_ran(self):
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertTrue(any("16 days old" in n and "any-age" in n for n in r["notes"]), r["notes"])
        self.assertNotIn("launch checks didn't run", cc.fmt(r))

    def test_any_age_leaves_the_liquidity_history_out_and_says_so(self):
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertEqual(self.lp_scans, [])
        self.assertTrue(any("liquidity checks" in n and "were skipped" in n for n in r["notes"]), r["notes"])

    def test_any_age_without_a_mint_leaves_the_liquidity_history_out_and_says_so(self):
        m = cc.market(self.TOKEN, "base")[1]
        m["first_pair_ts"] = self.HEAD - 8 * 86400  # the mint is 8 days before the first pool, outside the 7-day walk back
        cc.market = lambda addr, chain: ("base", m)
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertNotIn("launch", r)
        self.assertEqual(self.lp_scans, [])
        self.assertTrue(any("Couldn't find the mint within 7 days" in n for n in r["notes"]), r["notes"])
        self.assertTrue(any("liquidity checks" in n and "were skipped" in n for n in r["notes"]), r["notes"])
        self.assertEqual(len(self.serial_calls), 1)

    def test_no_mint_says_the_creator_linked_check_had_no_launch_block(self):
        m = cc.market(self.TOKEN, "base")[1]
        m["first_pair_ts"] = self.HEAD - 8 * 86400
        cc.market = lambda addr, chain: ("base", m)
        r = cc.check(self.TOKEN, "base", any_age=True)
        self.assertNotIn("launch", r)
        self.assertIn("Creator-linked wallets: couldn't check: no launch block.", r["cant_check"])

    def test_any_age_changes_nothing_on_a_new_coin(self):
        fresh = cc.market(self.TOKEN, "base")[1]
        fresh["first_pair_ts"] = self.HEAD - 86400
        cc.market = lambda addr, chain: ("base", fresh)
        def stable(report):
            report = dict(report)
            report.pop("timings", None)
            report.pop("early_verdict", None)
            return report

        default = stable(cc.check(self.TOKEN, "base"))
        self.assertEqual(stable(cc.check(self.TOKEN, "base", any_age=None)), default)
        self.assertEqual(stable(cc.check(self.TOKEN, "base", any_age=True)), default)
        self.assertEqual(stable(cc.check(self.TOKEN, "base", any_age=False)), default)
        self.assertEqual(self.lp_scans, ["control", "control v4", "pulls"] * 4)

    def test_cli_age_flags_reach_check(self):
        import contextlib
        import io
        seen = []
        cc.check = lambda addr, chain=None, any_age=False, **kwargs: seen.append((addr, chain, any_age)) or {"x": 1}
        with contextlib.redirect_stdout(io.StringIO()):
            cc.run([self.TOKEN, "--chain", "base", "--json", "--quick"])
            cc.run([self.TOKEN, "--chain", "base", "--json", "--any-age"])
        self.assertEqual(seen, [(self.TOKEN, "base", False), (self.TOKEN, "base", True)])

    def test_cli_default_is_automatic(self):
        import contextlib
        import io
        seen = []
        cc.check = lambda addr, chain=None, any_age=False, **kwargs: seen.append((addr, chain, any_age)) or {"x": 1}
        with contextlib.redirect_stdout(io.StringIO()):
            cc.run([self.TOKEN, "--json"])
        self.assertEqual(seen, [(self.TOKEN, None, None)])


class SwapSourcedBuyers(unittest.TestCase):
    """Early buyers are wallets that got the coin from one of its pools or a known router: an airdrop or a
    wallet-to-wallet send isn't a buy. Shape of the stored BSC case (Nov 19): a fresh coin, a few pool buys, then the
    same list of wallets sent the coin by a plain address, which made a 1,377-wallet 'bundle' that took 4,692.7%."""
    TOKEN = "0x" + "ab" * 20
    POOL = "0x" + "cd" * 20
    MAKER = "0x" + "c1" * 20
    SPRAYER = "0x" + "e1" * 20
    HOP = "0x" + "b0" * 20  # an aggregator or router contract the pool pays first
    CURVE = "0x" + "c0" * 20  # a launchpad bonding curve DexScreener doesn't list
    FACTORY = "0x" + "fa" * 20  # a launchpad factory that mints the coin and adds the pool
    SAFE = "0x" + "5a" * 20  # a team multisig
    DISPERSER = "0x" + "d1" * 20  # a multisend contract: takes the team's coin and passes it on in the same tx
    TEAM = "0x" + "7e" * 20
    DISPERSERS = ["0x" + "%04x" % (0xd100 + i) * 10 for i in range(11)]
    TRADE_ERROR = None
    POOL_BUYERS = ["0x" + "a%d" % i * 20 for i in range(1, 5)]
    DROPPED = ["0x" + "%04x" % (0xd000 + i) * 10 for i in range(50)]
    HEAD = 2_000_000
    MINT = HEAD - 3600

    def setUp(self):
        import contract_traps
        import creator
        import dump_explainer
        import snipers
        self._saved = [(cc, n, getattr(cc, n)) for n in ("Rpc", "market", "gt_holders", "first_funders", "lp_control",
                                                          "lp_control_v4", "liquidity_pulls")]
        self._saved += [(creator, "add_evm_creator_context", creator.add_evm_creator_context),
                        (creator, "add_evm_creator_history", creator.add_evm_creator_history),
                        (dump_explainer, "add_evm_dump_explainer", dump_explainer.add_evm_dump_explainer),
                        (snipers, "evm_wallet_profiles", snipers.evm_wallet_profiles),
                        (cc.copycat, "find_copycat_flag", cc.copycat.find_copycat_flag),
                        (cc.holder_patterns, "evm_holder_pattern_flags", cc.holder_patterns.evm_holder_pattern_flags),
                        (contract_traps, "check_contract_traps", contract_traps.check_contract_traps)]
        cc.gt_holders = lambda chain, addr: None
        cc.first_funders = lambda rpc, wallets, t0, end, bt, r: ([], 0)
        cc.lp_control = lambda *a, **k: ([], [])
        cc.lp_control_v4 = lambda *a, **k: ([], [])
        cc.liquidity_pulls = lambda *a, **k: []
        creator.add_evm_creator_context = lambda *a, **k: []
        creator.add_evm_creator_history = lambda *a, **k: []
        dump_explainer.add_evm_dump_explainer = lambda *a, **k: None
        snipers.evm_wallet_profiles = lambda rpc, wallets: {}
        cc.copycat.find_copycat_flag = lambda *a, **k: (None, None, None)
        cc.holder_patterns.evm_holder_pattern_flags = lambda *a, **k: ([], [])
        contract_traps.check_contract_traps = lambda *a, **k: {}

    def tearDown(self):
        for mod, name, value in self._saved:
            setattr(mod, name, value)

    def run_check(self, transfers, chain="bsc", pairs=None, events=()):
        t = self
        pairs = [t.POOL] if pairs is None else pairs
        balances = {}
        for l in transfers:
            amt = int(l["data"], 16)
            balances["0x" + l["topics"][1][26:]] = balances.get("0x" + l["topics"][1][26:], 0) - amt
            balances["0x" + l["topics"][2][26:]] = balances.get("0x" + l["topics"][2][26:], 0) + amt
        contracts = {t.POOL, t.TOKEN, t.HOP, t.CURVE, t.FACTORY, t.SAFE, t.DISPERSER, *t.DISPERSERS,
                     cc.V4_POOL_MANAGERS["base"]}
        rows_all = [dict(l, address=t.TOKEN) for l in transfers] + list(events)

        class FakeRpc:
            url = "https://rpc.example"
            chunk = 50000

            def __init__(self, *a):
                pass

            def eth_call(self, to, data):
                if data == "0x313ce567":
                    return "0x12"
                if data == "0x18160ddd":
                    return hex(10**24)
                if data.startswith("0x70a08231"):
                    return hex(max(balances.get("0x" + data[-40:], 0), 0))
                raise AssertionError((to, data))

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_call":
                        out.append(hex(max(balances.get("0x" + p[0]["data"][-40:], 0), 0)))
                    elif m == "eth_getCode":
                        out.append("0x6080" if p[0] in contracts else "0x")
                    elif m == "eth_getBlockByNumber":
                        out.append({"timestamp": p[0]})
                    elif m == "eth_getTransactionCount":
                        out.append("0x5")
                    else:
                        raise AssertionError((m, p))
                return out

            def call(self, method, params, deadline=None):
                if method == "eth_blockNumber":
                    return hex(t.HEAD)
                if method == "eth_getTransactionByHash":
                    return {"from": t.MAKER}
                if method == "eth_getTransactionReceipt":
                    return {"logs": []}
                raise AssertionError((method, params))

            def block_ts(self, n):
                return n

            def block_at(self, ts, head, head_ts, bt):
                return ts

            def logs(self, flt, frm, to, cap=None, deadline=None):
                if isinstance(flt["address"], list) and cc.POOL_TRADE[0] in flt["topics"][0]:
                    if len(flt["address"]) > 10:
                        raise RuntimeError("eth_getLogs: A maximum of 10 addresses is allowed.")
                    if t.TRADE_ERROR:
                        raise t.TRADE_ERROR
                want = lambda v, f: v in f if isinstance(f, list) else v == f
                rows = [l for l in rows_all if frm <= int(l["blockNumber"], 16) <= to
                        and want(l["address"], flt["address"]) and want(l["topics"][0], flt["topics"][0])
                        and (len(flt["topics"]) < 2 or l["topics"][1] == flt["topics"][1])]
                return rows, True

        cc.Rpc = FakeRpc
        cc.market = lambda addr, c: (chain, {"symbol": "DROP", "price": 1.0, "liquidity": 50000.0, "dex_fdv": 1e6,
                                             "first_pair_ts": t.MINT, "pairs": pairs, "pairs_any": pairs,
                                             "pair_liquidity": {p: 50000.0 for p in pairs}})
        return cc.check(self.TOKEN, chain)

    def log(self, frm, to, amt, block, tx="7"):
        return {"blockNumber": hex(block), "transactionHash": "0x" + tx * 64, "data": hex(amt),
                "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]]}

    def launch(self):
        return [self.log(cc.ZERO, self.MAKER, 10**24, self.MINT), self.log(self.MAKER, self.POOL, 6 * 10**23, self.MINT)]

    def pool_buys(self):
        return [self.log(self.POOL, b, 2 * 10**22, self.MINT + 10 + i) for i, b in enumerate(self.POOL_BUYERS)]

    def test_funder_lookup_cant_check_line_reaches_the_report_once(self):
        line = "couldn't check: who funded 4 of 4 early buyers: test reason."

        def funders(rpc, wallets, t0, end, bt, r):
            r.setdefault("cant_check", []).append(line)
            return [], len(wallets)

        cc.first_funders = funders
        r = self.run_check(self.launch() + self.pool_buys())
        self.assertEqual(r["cant_check"].count(line), 1, r["cant_check"])

    def test_creator_airdrop_to_50_wallets_adds_no_early_buyers(self):
        drops = [self.log(self.MAKER, w, 8 * 10**21, self.MINT + 20) for w in self.DROPPED]
        r = self.run_check(self.launch() + self.pool_buys() + drops)
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertAlmostEqual(r["launch"]["early_bought_share"], 0.08)
        self.assertFalse(any(w in g["wallets"] for g in r.get("bundles", []) for w in self.DROPPED), r.get("bundles"))

    def test_pool_and_router_sourced_buys_count(self):
        manager = cc.V4_POOL_MANAGERS["base"]
        r = self.run_check(self.launch() + self.pool_buys()[:2]
                           + [self.log(self.POOL, manager, 2 * 10**22, self.MINT + 12)]
                           + [self.log(manager, b, 10**22, self.MINT + 13) for b in self.POOL_BUYERS[2:]], chain="base")
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertAlmostEqual(r["launch"]["early_bought_share"], 0.06)

    def test_wallet_to_wallet_send_is_not_a_buy(self):
        r = self.run_check(self.launch() + self.pool_buys()
                           + [self.log(self.POOL_BUYERS[0], self.DROPPED[0], 10**22, self.MINT + 30)])
        self.assertEqual(r["launch"]["early_buyers"], 4)

    def sync(self, pool, block):
        return {"address": pool, "blockNumber": hex(block), "transactionHash": "0x" + "9" * 64, "data": "0x",
                "topics": ["0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"]}

    def test_pool_dexscreener_no_longer_lists_is_taken_from_the_logs(self):
        r = self.run_check(self.launch() + self.pool_buys(), pairs=[], events=[self.sync(self.POOL, self.MINT + 10)])
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertAlmostEqual(r["launch"]["early_bought_share"], 0.08)

    def test_unlisted_contract_with_no_swap_or_sync_is_not_taken_as_the_pool(self):
        # a distributor contract the creator loaded sends the coin out; it never logged a pool Swap or Sync
        r = self.run_check(self.launch() + self.pool_buys(), pairs=[])
        self.assertIsNone(r["launch"]["early_buyers"])
        self.assertIsNone(r["launch"]["funding_unresolved_share"])
        self.assertTrue(any("Early buyers" in c for c in r["cant_check"]), r["cant_check"])
        self.assertNotIn("No red flags found", r["verdict"])

    def test_curve_that_sold_before_the_listed_pool_is_disclosed_not_counted(self):
        # the curve sold first, then graduated into the listed pool: trading still starts at the pool's first sale
        curve_buys = [self.log(self.CURVE, b, 10**22, self.MINT + 2 + i, tx=str(i)) for i, b in enumerate(self.DROPPED[:3])]
        r = self.run_check([self.log(cc.ZERO, self.MAKER, 10**24, self.MINT), self.log(self.MAKER, self.CURVE, 8 * 10**23, self.MINT)]
                           + curve_buys + [self.log(self.CURVE, self.POOL, 6 * 10**23, self.MINT + 8)] + self.pool_buys())
        self.assertEqual(r["launch"]["first_buy_block"], self.MINT + 10)
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertIn(self.EARLIER_SENDER, r["cant_check"])

    EARLIER_SENDER = ("Early buyers: a contract sent the coin out before the listed pool opened (a bonding curve, an "
                      "earlier pool or a distributor); buyers there aren't counted.")

    def test_factory_adding_the_pool_before_the_first_trade_adds_no_disclosure(self):
        # Clanker-style: the factory mints, adds the pool a block before anyone trades, no dev buy
        r = self.run_check([self.log(cc.ZERO, self.FACTORY, 10**24, self.MINT),
                            self.log(self.FACTORY, self.POOL, 10**24, self.MINT + 1)] + self.pool_buys())
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertFalse(any("before the listed pool" in c for c in r["cant_check"]), r["cant_check"])

    def test_safe_adding_liquidity_adds_no_disclosure(self):
        r = self.run_check([self.log(cc.ZERO, self.MAKER, 10**24, self.MINT), self.log(self.MAKER, self.SAFE, 6 * 10**23, self.MINT),
                            self.log(self.SAFE, self.POOL, 6 * 10**23, self.MINT + 1)] + self.pool_buys())
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertFalse(any("before the listed pool" in c for c in r["cant_check"]), r["cant_check"])

    def test_wallet_sending_before_the_pool_adds_no_disclosure(self):
        r = self.run_check(self.launch() + [self.log(self.MAKER, self.SPRAYER, 10**22, self.MINT),
                                            self.log(self.SPRAYER, self.DROPPED[0], 10**21, self.MINT + 1)] + self.pool_buys())
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertFalse(any("before the listed pool" in c for c in r["cant_check"]), r["cant_check"])

    def test_creator_paid_multisend_before_the_pool_is_an_airdrop(self):
        sends = [self.log(self.MAKER, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        r = self.run_check(self.launch() + sends + self.pool_buys())
        self.assertEqual(sorted(r["launch"]["airdropped"]["wallets"]), sorted(self.DROPPED[:3]))
        self.assertAlmostEqual(r["launch"]["airdropped"]["share"], 0.03)
        self.assertNotIn("funders_not_creator", r["launch"]["airdropped"])
        self.assertNotIn(self.EARLIER_SENDER, r["cant_check"])
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertIn("Before the pool, the team's multisend sent 3.0% of supply to 3 wallets (airdrop-style; same-transaction presale payouts look the same).", cc.fmt(r).splitlines())

    def test_team_wallet_paid_multisend_names_the_funder(self):
        sends = [self.log(self.MAKER, self.TEAM, 4 * 10**22, self.MINT + 1, tx="e"),
                 self.log(self.TEAM, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        r = self.run_check(self.launch() + sends + self.pool_buys())
        air = r["launch"]["airdropped"]
        self.assertEqual(sorted(air["wallets"]), sorted(self.DROPPED[:3] + [self.TEAM]))
        self.assertEqual(air["funders_not_creator"], [self.TEAM])
        self.assertAlmostEqual(air["share"], 0.04)
        self.assertNotIn(self.EARLIER_SENDER, r["cant_check"])
        self.assertIn("Before the pool, the team's multisend sent 3.0% of supply to 3 wallets (airdrop-style; same-transaction presale payouts look the same); 1 team wallet other than the creator paid it.", cc.fmt(r).splitlines())

    def test_contract_paid_by_an_outsider_once_is_not_a_multisend(self):
        sends = [self.log(self.MAKER, self.DISPERSER, 2 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:2]]
        sends += [self.log(self.MAKER, self.SPRAYER, 2 * 10**22, self.MINT + 1, tx="e"),
                  self.log(self.SPRAYER, self.DROPPED[9], 10**21, self.MINT + 1, tx="f"),
                  self.log(self.SPRAYER, self.DISPERSER, 10**22, self.MINT + 3, tx="1"),
                  self.log(self.DISPERSER, self.DROPPED[2], 10**22, self.MINT + 3, tx="1")]
        r = self.run_check(self.launch() + sends + self.pool_buys())
        self.assertEqual(r["launch"]["airdropped"]["wallets"], [self.SPRAYER])
        self.assertNotIn("funders_not_creator", r["launch"]["airdropped"])
        self.assertIn(self.EARLIER_SENDER, r["cant_check"])

    def assert_not_a_multisend(self, r, airdropped=None):
        self.assertNotIn("multisend", cc.fmt(r))
        self.assertEqual(r["launch"].get("airdropped", {}).get("wallets"), airdropped)
        self.assertNotIn("funders_not_creator", r["launch"].get("airdropped", {}))
        self.assertIn(self.EARLIER_SENDER, r["cant_check"])

    def test_creator_paid_contract_that_logged_a_pool_trade_is_not_a_multisend(self):
        sends = [self.log(self.MAKER, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        r = self.run_check(self.launch() + sends + self.pool_buys(), events=[self.sync(self.DISPERSER, self.MINT + 2)])
        self.assert_not_a_multisend(r)

    def test_contract_paid_by_another_contract_is_not_a_multisend(self):
        sends = [self.log(self.MAKER, self.CURVE, 5 * 10**22, self.MINT + 1, tx="e")]
        for i, w in enumerate(self.DROPPED[:3]):
            sends += [self.log(self.CURVE, self.HOP, 10**22, self.MINT + 2 + i, tx=str(i + 1)),
                      self.log(self.HOP, w, 10**22, self.MINT + 2 + i, tx=str(i + 1))]
        self.assert_not_a_multisend(self.run_check(self.launch() + sends + self.pool_buys()))

    def test_payer_the_creator_never_paid_is_not_a_team_wallet(self):
        sends = [self.log(self.MAKER, self.TEAM, 4 * 10**22, self.MINT + 1, tx="e"),
                 self.log(self.TEAM, self.SPRAYER, 3 * 10**22, self.MINT + 1, tx="f"),
                 self.log(self.SPRAYER, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        self.assert_not_a_multisend(self.run_check(self.launch() + sends + self.pool_buys()), [self.TEAM])

    def test_team_payment_smaller_than_the_send_is_not_a_multisend(self):
        sends = [self.log(self.MAKER, self.SPRAYER, 5 * 10**22, self.MINT + 1, tx="e"),
                 self.log(self.SPRAYER, self.DISPERSER, 5 * 10**22, self.MINT + 1, tx="f"),
                 self.log(self.MAKER, self.DISPERSER, 10**18, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        self.assert_not_a_multisend(self.run_check(self.launch() + sends + self.pool_buys()), [self.SPRAYER])

    def test_multisend_to_contracts_only_names_no_funder(self):
        sends = [self.log(self.MAKER, self.TEAM, 4 * 10**22, self.MINT + 1, tx="e"),
                 self.log(self.TEAM, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, c, 10**22, self.MINT + 2, tx="d") for c in (self.SAFE, self.FACTORY, self.HOP)]
        r = self.run_check(self.launch() + sends + self.pool_buys())
        air = r["launch"]["airdropped"]
        self.assertEqual(air["wallets"], [self.TEAM])
        self.assertAlmostEqual(air["share"], 0.01)
        self.assertNotIn("funders_not_creator", air)
        self.assertNotIn("multisend", cc.fmt(r))

    def test_pool_trade_guard_asks_for_at_most_10_addresses_at_a_time(self):
        sends = []
        for i, (contract, w) in enumerate(zip(self.DISPERSERS, self.DROPPED)):
            tx = "%x" % i
            sends += [self.log(self.MAKER, contract, 10**22, self.MINT + 2, tx=tx),
                      self.log(contract, w, 10**22, self.MINT + 2, tx=tx)]
        r = self.run_check(self.launch() + sends + self.pool_buys())
        self.assertEqual(sorted(r["launch"]["airdropped"]["wallets"]), sorted(self.DROPPED[:11]))
        self.assertAlmostEqual(r["launch"]["airdropped"]["share"], 0.11)
        self.assertNotIn(self.EARLIER_SENDER, r["cant_check"])

    def test_pool_trade_guard_error_keeps_the_contracts_as_unknown(self):
        self.TRADE_ERROR = TimeoutError("RPC deadline reached")
        sends = [self.log(self.MAKER, self.DISPERSER, 3 * 10**22, self.MINT + 2, tx="d")]
        sends += [self.log(self.DISPERSER, w, 10**22, self.MINT + 2, tx="d") for w in self.DROPPED[:3]]
        self.assert_not_a_multisend(self.run_check(self.launch() + sends + self.pool_buys()))

    def test_no_pool_seen_sending_is_unknown_not_zero(self):
        spray = [self.log(self.SPRAYER, w, 10**21, self.MINT + 15) for w in self.DROPPED]
        r = self.run_check(self.launch() + [self.log(self.MAKER, self.SPRAYER, 10**23, self.MINT + 1)] + spray, pairs=[])
        self.assertIsNone(r["launch"]["early_buyers"])
        self.assertIsNone(r["launch"]["early_bought_share"])
        self.assertTrue(any("Early buyers" in c and "pool" in c for c in r["cant_check"]), r["cant_check"])
        self.assertNotIn("wallets took", cc.fmt(r))

    def test_creator_airdrop_is_reported_apart_from_buys(self):
        drops = [self.log(self.MAKER, w, 8 * 10**21, self.MINT + 20) for w in self.DROPPED]
        r = self.run_check(self.launch() + self.pool_buys() + drops)
        air = r["launch"]["airdropped"]
        self.assertEqual(sorted(air["wallets"]), sorted(self.DROPPED))
        self.assertEqual(air["count"], 50)
        self.assertAlmostEqual(air["share"], 0.4)

    def test_airdrop_list_is_capped(self):
        many = ["0x" + "%08x" % (0xe0000000 + i) * 5 for i in range(cc.MAX_AIRDROP_WALLETS + 10)]
        drops = [self.log(self.MAKER, w, 10**20, self.MINT + 20) for w in many]
        air = self.run_check(self.launch() + self.pool_buys() + drops)["launch"]["airdropped"]
        self.assertEqual(air["count"], len(many))
        self.assertEqual(len(air["wallets"]), cc.MAX_AIRDROP_WALLETS)

    def test_buy_through_a_router_contract_in_the_same_tx_counts(self):
        r = self.run_check(self.launch() + [self.log(self.POOL, self.HOP, 4 * 10**22, self.MINT + 10, tx="8"),
                                            self.log(self.HOP, self.POOL_BUYERS[0], 4 * 10**22, self.MINT + 10, tx="8")])
        self.assertEqual(r["launch"]["early_buyers"], 1)
        self.assertAlmostEqual(r["launch"]["early_bought_share"], 0.04)

    def test_a_send_before_trading_does_not_open_the_window(self):
        early = [self.log(self.MAKER, self.SPRAYER, 10**23, self.MINT + 1), self.log(self.SPRAYER, self.DROPPED[0], 10**21, self.MINT + 2)]
        r = self.run_check(self.launch() + early + self.pool_buys())
        self.assertEqual(r["launch"]["first_buy_block"], self.MINT + 10)

    def test_sprayed_transfers_cannot_make_bought_share_pass_100_percent(self):
        # a plain address the token says sent 1,000x the supply to the same wallet list
        spray = [self.log(self.SPRAYER, w, 10**27 // 50, self.MINT + 15) for w in self.DROPPED]
        r = self.run_check(self.launch() + self.pool_buys() + spray)
        self.assertLessEqual(r["launch"]["early_bought_share"], 1.0)
        self.assertEqual(r["launch"]["early_buyers"], 4)
        self.assertEqual(r.get("bundles"), [])


class MintMissingRugChecks(unittest.TestCase):
    def test_rug_checks_run_when_mint_missing_but_pool_block_known(self):
        import dump_explainer
        token = "0x" + "ab" * 20
        pool = "0x" + "cd" * 20
        wallet = "0x" + "11" * 20
        wbnb = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
        saved = cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag
        saved_dump = dump_explainer.add_evm_dump_explainer

        class FakeRpc:
            url = "https://bsc-rpc.publicnode.com"
            chunk = 50000

            def __init__(self, *a):
                pass

            def eth_call(self, to, data):
                to = to.lower()
                if to == token and data == "0x313ce567":
                    return hex(18)
                if to == token and data == "0x18160ddd":
                    return hex(10**24)
                if to == pool and data == "0x18160ddd":
                    return hex(10**18 + 1000)
                if to == pool and data == "0x0dfe1681":
                    return "0x" + "0" * 24 + wbnb[2:]
                if to == pool and data == "0xd21220a7":
                    return "0x" + "0" * 24 + token[2:]
                if to == pool and data == "0xc45a0155":
                    raise RuntimeError("execution reverted")
                if to == wbnb and data == "0x313ce567":
                    return hex(18)
                if to == wbnb and data == "0x95d89b41":
                    return "0x" + hex(32)[2:].zfill(64) + hex(4)[2:].zfill(64) + b"WBNB".hex().ljust(64, "0")
                if to == wbnb and data.startswith("0x70a08231"):
                    return hex(500_000_000_000_000)  # 0.0005 left
                if data.startswith("0x70a08231"):
                    return "0x0"
                raise AssertionError((to, data))

            def call(self, method, params, deadline=None):
                if method == "eth_blockNumber":
                    return hex(1_000_000)
                raise AssertionError((method, params))

            def block_ts(self, n):
                return n * 3

            def block_at(self, t, head, head_ts, bt):
                return 900_000

            def logs(self, flt, frm, to, cap=None):
                addr = flt["address"]
                topics = flt["topics"]
                if addr == token and topics == [cc.TRANSFER, cc.ZERO_TOPIC]:
                    return [], True  # mint never found
                if addr == pool and topics == [cc.TRANSFER]:
                    return [
                        {"address": pool, "topics": [cc.TRANSFER, cc.ZERO_TOPIC, cc.ZERO_TOPIC], "data": hex(1000)},
                        {"address": pool, "topics": [cc.TRANSFER, cc.ZERO_TOPIC, "0x" + "0" * 24 + wallet[2:]], "data": hex(10**18)},
                    ], True
                if addr == [pool] and topics == [[cc.BURN_V2, cc.BURN_V3, cc.MINT_V2, cc.MINT_V3, cc.MINT_RAMSES]]:
                    return [{
                        "address": pool,
                        "blockNumber": "0x100",
                        "transactionHash": "0x" + "9" * 64,
                        "topics": [cc.BURN_V2, "0x" + "0" * 64, "0x" + "0" * 64],
                        "data": "0x" + hex(50 * 10**18)[2:].zfill(64) + hex(1)[2:].zfill(64),
                    }], True
                raise AssertionError((flt, frm, to, cap))

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_call":
                        out.append("0x0")
                    elif m == "eth_getCode":
                        out.append("0x")
                    elif m == "eth_getTransactionByHash":
                        out.append({"from": wallet})
                    else:
                        raise AssertionError((m, p))
                return out

        cc.Rpc = FakeRpc
        cc.market = lambda a, c: ("bsc", {"symbol": "T", "price": 1.0, "dex_fdv": 1.0, "liquidity": 23500.0,
                                          "first_pair_ts": 2_700_000, "pairs": [pool], "pairs_any": [pool],
                                          "pair_liquidity": {pool: 23500.0}})
        cc.gt_holders = lambda c, a: None
        cc.copycat.find_copycat_flag = lambda *a, **k: (None, None, None)
        dump_explainer.add_evm_dump_explainer = lambda *a, **k: None
        try:
            r = cc.check(token, "bsc")
        finally:
            cc.Rpc, cc.market, cc.gt_holders, cc.copycat.find_copycat_flag = saved
            dump_explainer.add_evm_dump_explainer = saved_dump
        self.assertTrue(any("Couldn't find the mint within 7 days" in n for n in r["notes"]), r["notes"])
        self.assertTrue(any("Liquidity can be pulled: wallet " + wallet in f for f in r["flags"]), r["flags"])
        self.assertTrue(any("Liquidity pulled: Wallet " + wallet in f and "50 WBNB" in f for f in r["flags"]), r["flags"])


class FirstFunders(unittest.TestCase):
    def test_finds_funding_an_hour_before_launch(self):
        # buyers funded 47-87 min before the mint (blocks 86643-87116, mint 87784)
        funded = {"0xa": 86643, "0xb": 87116}

        class FakeRpc:
            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_getBalance":
                        out.append(hex(10**18) if int(p[1], 16) >= funded[p[0]] else "0x0")
                    else:
                        b = int(p[0], 16)
                        out.append({"transactions": [{"from": CREATOR, "to": w, "value": hex(10**18)}
                                                     for w, fb in funded.items() if fb == b]})
                return out

        r = {"launch": {}}
        sends, unresolved = cc.first_funders(FakeRpc(), ["0xa", "0xb"], 87784, 88352, 2.6, r)
        self.assertEqual((sorted(sends), unresolved), ([(CREATOR, "0xa"), (CREATOR, "0xb")], 0))
        self.assertIn("first-funded block", r["launch"]["funding_method"])

    def test_funding_budget_timeout_returns_partial_and_note(self):
        funded = {"0xa": 86643, "0xb": 87116}
        state = {"block_batches": 0}
        old_mono, old_budget = cc.MONO, cc.FUNDING_BUDGET_S
        cc.FUNDING_BUDGET_S = 60
        cc.MONO = lambda: 61 if state["block_batches"] >= 1 else 0

        class FakeRpc:
            batch_size = 1

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_getBalance":
                        out.append(hex(10**18) if int(p[1], 16) >= funded[p[0]] else "0x0")
                    elif m == "eth_getBlockByNumber":
                        state["block_batches"] += 1
                        b = int(p[0], 16)
                        out.append({"transactions": [{"from": CREATOR, "to": w, "value": hex(10**18)}
                                                     for w, fb in funded.items() if fb == b]})
                    else:
                        raise AssertionError((m, p))
                return out

        try:
            r = {"launch": {}, "notes": []}
            sends, unresolved = cc.first_funders(FakeRpc(), ["0xa", "0xb"], 87784, 88352, 2.6, r)
        finally:
            cc.MONO, cc.FUNDING_BUDGET_S = old_mono, old_budget
        self.assertEqual((sorted(sends), unresolved), ([(CREATOR, "0xa")], 1))
        self.assertTrue(any("Funding lookups stopped after 60 s" in n and "1 of 2 early buyers traced" in n for n in r["notes"]), r["notes"])

    def test_funding_within_budget_is_unchanged(self):
        funded = {"0xa": 86643, "0xb": 87116}
        old_mono, old_budget = cc.MONO, cc.FUNDING_BUDGET_S
        cc.FUNDING_BUDGET_S = 60
        cc.MONO = lambda: 0

        class FakeRpc:
            batch_size = 1

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_getBalance":
                        out.append(hex(10**18) if int(p[1], 16) >= funded[p[0]] else "0x0")
                    elif m == "eth_getBlockByNumber":
                        b = int(p[0], 16)
                        out.append({"transactions": [{"from": CREATOR, "to": w, "value": hex(10**18)}
                                                     for w, fb in funded.items() if fb == b]})
                    else:
                        raise AssertionError((m, p))
                return out

        try:
            r = {"launch": {}, "notes": []}
            sends, unresolved = cc.first_funders(FakeRpc(), ["0xa", "0xb"], 87784, 88352, 2.6, r)
        finally:
            cc.MONO, cc.FUNDING_BUDGET_S = old_mono, old_budget
        self.assertEqual((sorted(sends), unresolved), ([(CREATOR, "0xa"), (CREATOR, "0xb")], 0))
        self.assertEqual(r["notes"], [])


class LogRanges(unittest.TestCase):
    def test_deadline_stops_split_log_requests(self):
        ticks = iter((0, 0, 2, 2, 2, 2, 2, 2))
        r = cc.Rpc("u", 100, 1)

        def request(url, body, deadline=None, retry_hook=None):
            flt = body["params"][0]
            a, b = int(flt["fromBlock"], 16), int(flt["toBlock"], 16)
            return ({"error": {"code": -32000, "message": "block range too large"}}
                    if b - a + 1 > 10 else {"result": []})

        r._request = request
        with mock.patch.object(cc, "MONO", side_effect=lambda: next(ticks)):
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                r.logs({}, 0, 99, deadline=1)

    def test_request_hook_stops_split_log_requests_at_call_cap(self):
        r = cc.Rpc("u", 100, 1)

        def request(url, body, deadline=None, retry_hook=None):
            flt = body["params"][0]
            a, b = int(flt["fromBlock"], 16), int(flt["toBlock"], 16)
            return ({"error": {"code": -32000, "message": "block range too large"}}
                    if b - a + 1 > 10 else {"result": []})

        r._request = request
        calls = []

        def charge(count):
            if len(calls) >= 3:
                raise TimeoutError("call cap reached")
            calls.append(count)

        with self.assertRaisesRegex(TimeoutError, "call cap"):
            r.logs({}, 0, 99, charge=charge)
        self.assertEqual(calls, [1, 1, 1])

    def test_refused_range_shrinks_future_chunks(self):
        # Chainstack's free plan caps eth_getLogs at 100 blocks; the skill should settle on a size that works
        r = cc.Rpc("u", 10000, 1)
        calls = []

        def call(method, params):
            a, b = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            calls.append(b - a + 1)
            if b - a + 1 > 100:
                raise RuntimeError("eth_getLogs: block range too large")
            return []
        r.call = call
        got, complete = r.logs({}, 0, 999)
        self.assertTrue(complete)
        self.assertLessEqual(r.chunk, 100)

    def test_range_error_halves_the_adaptive_chunk(self):
        rpc = cc.Rpc("u", 1_000, 1)
        refused = {"once": False}
        ranges = []

        def call(method, params):
            start = int(params[0]["fromBlock"], 16)
            end = int(params[0]["toBlock"], 16)
            ranges.append((start, end))
            if not refused["once"]:
                refused["once"] = True
                raise RuntimeError("eth_getLogs: block range too large")
            return []

        rpc.call = call
        self.assertEqual(rpc.logs({}, 0, 999), ([], True))
        self.assertEqual(ranges[:3], [(0, 999), (0, 499), (500, 999)])
        self.assertEqual(rpc.chunk, 500)

    def test_concurrent_chunk_shrinks_are_lock_protected(self):
        rpc = cc.Rpc("u", 10_000, 8)

        class TrackingLock:
            def __init__(self):
                self.lock = cc.threading.Lock()
                self.entries = 0

            def __enter__(self):
                self.lock.acquire()
                self.entries += 1

            def __exit__(self, *args):
                self.lock.release()

        tracking = TrackingLock()
        rpc._chunk_lock = tracking
        limits = list(range(100, 200))
        with cc.ThreadPoolExecutor(8) as executor:
            list(executor.map(rpc._shrink_chunk, limits))
        self.assertEqual(tracking.entries, len(limits))
        self.assertEqual(rpc.chunk, 100)

    def test_max_results_split_does_not_shrink_default_chunk(self):
        r = cc.Rpc("u", 1000, 1)
        calls = []
        failed = {"done": False}

        def call(method, params):
            a, b = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            calls.append((a, b))
            if a == 1000 and b == 1999 and not failed["done"]:
                failed["done"] = True
                raise RuntimeError("eth_getLogs: query exceeds max results 20000")
            return []

        r.call = call
        got, complete = r.logs({}, 0, 2999)
        self.assertTrue(complete)
        self.assertEqual(r.chunk, 1000)
        self.assertIn((2000, 2999), calls)  # next top-level span keeps original chunk

    def test_robinhood_result_limit_splits_without_retrying(self):
        # Robinhood Chain's RPC, Nov 15: each refused range was retried 6 times (~30 s of waits) before it was split
        sent = []
        saved = cc.http_json
        cc.http_json = lambda url, body=None, **kw: sent.append(body) or {
            "error": {"code": -32000, "message": "logs matched by query exceeds limit of 10000"}}
        try:
            with self.assertRaisesRegex(RuntimeError, "exceeds limit"):
                cc.Rpc("u", 1000, 1).call("eth_getLogs", [{"fromBlock": "0x0", "toBlock": "0x3e7"}])
        finally:
            cc.http_json = saved
        self.assertEqual(len(sent), 1)

    def test_cap_stops_the_scan_inside_a_span_that_keeps_splitting(self):
        # Robinhood Chain: one 5,000,000-block span of a busy coin split into hundreds of calls before the cap was looked at
        r = cc.Rpc("u", 1_000_000, 1)
        calls = []

        def call(method, params):
            a, b = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            calls.append((a, b))
            if b - a + 1 > 1000:
                raise RuntimeError("eth_getLogs: logs matched by query exceeds limit of 10000")
            return [{}] * 100
        r.call = call
        got, complete = r.logs({}, 0, 999_999, cap=250)
        self.assertFalse(complete)
        self.assertEqual(len([c for c in calls if c[1] - c[0] + 1 <= 1000]), 3)  # 300 logs: the first read past 250

    def test_without_a_cap_every_block_is_read(self):
        r = cc.Rpc("u", 1_000_000, 1)

        def call(method, params):
            a, b = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            if b - a + 1 > 100_000:
                raise RuntimeError("eth_getLogs: logs matched by query exceeds limit of 10000")
            return [{"blockNumber": hex(a)}]
        r.call = call
        got, complete = r.logs({}, 0, 999_999)
        self.assertTrue(complete)
        self.assertEqual(len(got), 16)


class ChainChunks(unittest.TestCase):
    def test_updated_chain_chunks(self):
        self.assertEqual(cc.CHAINS["robinhood"]["chunk"], 5_000_000)
        self.assertEqual(cc.CHAINS["base"]["chunk"], 50_000)
        self.assertEqual(cc.CHAINS["bsc"]["chunk"], 50_000)
        keyed = {
            "elysium": (150_000, 6, 20),
            "hyperevm": (20_000, 6, 20),
            "ethereum": (50_000, 6, 20),
            "base": (100_000, 6, 20),
            "bsc": (100_000, 6, 20),
            "robinhood": (5_000_000, 4, 10),
        }
        for chain, expected in keyed.items():
            cfg = cc.CHAINS[chain]
            self.assertEqual((cfg["keyed_chunk"], cfg["keyed_workers"], cfg["keyed_batch"]), expected)

    def test_keyed_config_is_only_selected_for_a_chain_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            public = cc._rpc_settings("elysium")
            self.assertEqual((public["chunk"], public["workers"], public["batch"]), (5_000, 2, 10))
            os.environ["RPC_ELYSIUM"] = "https://keyed.example"
            keyed = cc._rpc_settings("elysium")
        self.assertEqual((keyed["chunk"], keyed["workers"], keyed["batch"]), (150_000, 6, 20))
        self.assertIsNone(keyed["rps"])

    def test_publicnode_token_selects_keyed_config_only_for_publicnode_chains(self):
        with mock.patch.dict(os.environ, {"PUBLICNODE_TOKEN": "token"}, clear=True):
            base = cc._rpc_settings("base")
            elysium = cc._rpc_settings("elysium")
        self.assertEqual((base["chunk"], base["workers"], base["batch"]), (100_000, 6, 20))
        self.assertEqual((elysium["chunk"], elysium["workers"], elysium["batch"]), (5_000, 2, 10))

    def test_chunk_and_worker_env_overrides_take_precedence(self):
        env = {"RPC_ELYSIUM": "https://keyed.example",
               "LAUNCH_CHECK_CHUNK": "321", "LAUNCH_CHECK_WORKERS": "3"}
        with mock.patch.dict(os.environ, env, clear=True):
            settings = cc._rpc_settings("elysium")
        self.assertEqual((settings["chunk"], settings["workers"], settings["batch"]), (321, 3, 20))

    def test_keyed_rpc_defaults_to_five_inflight_and_env_overrides_it(self):
        with mock.patch.dict(os.environ, {"RPC_ELYSIUM": "https://keyed.example"}, clear=True):
            self.assertEqual(cc._rpc_settings("elysium")["max_inflight"], 5)
        env = {"RPC_ELYSIUM": "https://keyed.example", "LAUNCH_CHECK_MAX_INFLIGHT": "3"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cc._rpc_settings("elysium")["max_inflight"], 3)


class Solana(unittest.TestCase):
    def test_pump_curve_address_matches_known_curve(self):
        import solana_check as sc
        amd = "DDmGnuvroxVrb7CSyjYcezFU8gnAfhKasg4ZZezmpump"
        self.assertEqual(sc.pda([b"bonding-curve", sc.b58decode(amd)], sc.PUMP), "CJyaPwhfcRHL57Nrmr4yTV2egpWoGx9ZeKQjScDfi3Hd")

    def test_owner_deltas_counts_buyers_from_zero_and_ignores_other_mints(self):
        import solana_check as sc
        def bal(owner, mint, amt):
            return {"owner": owner, "mint": mint, "uiTokenAmount": {"uiAmount": amt}}
        tx = {"meta": {"preTokenBalances": [bal("curve", "M", 1000.0)],
                       "postTokenBalances": [bal("curve", "M", 900.0), bal("buyer", "M", 100.0), bal("x", "OTHER", 5.0)]}}
        self.assertEqual(dict(sc.owner_deltas(tx, "M")), {"curve": -100.0, "buyer": 100.0})

    def test_helius_oldest_first_signatures_and_fallback(self):
        import solana_check as sc
        calls = []

        def helius(method, params):
            calls.append((method, params))
            if method == "getTransactionsForAddress":
                return {"data": [{"signature": "s0", "slot": 1, "blockTime": 1}, {"signature": "s1", "slot": 2, "blockTime": 2}],
                        "paginationToken": "x"}
            raise AssertionError((method, params))

        sigs, capped = sc.launch_sigs(helius, "https://mainnet.helius-rpc.com/?api-key=x", "mint")
        self.assertFalse(capped)
        self.assertEqual([s["signature"] for s in sigs], ["s0", "s1"])
        m, p = calls[0]
        self.assertEqual(m, "getTransactionsForAddress")
        self.assertEqual(p[1]["sortOrder"], "asc")

        fb_calls = []

        def fallback(method, params):
            fb_calls.append((method, params))
            if method == "getTransactionsForAddress":
                raise RuntimeError("boom")
            if method == "getSignaturesForAddress":
                return [{"signature": "new", "err": None}, {"signature": "old", "err": None}]
            raise AssertionError((method, params))

        sigs2, capped2 = sc.launch_sigs(fallback, "https://mainnet.helius-rpc.com/?api-key=x", "mint")
        self.assertFalse(capped2)
        self.assertEqual([s["signature"] for s in sigs2], ["old", "new"])
        self.assertTrue(any(m == "getSignaturesForAddress" for m, _ in fb_calls))

    def test_helius_pages_past_failed_sniper_spam_to_cover_the_launch_window(self):
        # $MAX (Nov 11 2026): 1,000 signatures, 964 of them failed snipes, only reached 55 s after creation
        import solana_check as sc
        calls = []
        page1 = [{"signature": f"f{i}", "slot": 1 + i // 20, "blockTime": 1 + i * 54 // 999, "err": {"x": 1} if i % 28 else None}
                 for i in range(1000)]
        page2 = [{"signature": f"burst{i}", "slot": 60, "blockTime": 55, "err": None} for i in range(24)]

        def helius(method, params):
            calls.append(params[1].get("paginationToken"))
            return {"data": page1, "paginationToken": "p2"} if len(calls) == 1 else {"data": page2, "paginationToken": None}

        sigs, capped = sc.launch_sigs(helius, "https://mainnet.helius-rpc.com/?api-key=x", "mint")
        self.assertFalse(capped)
        self.assertEqual(calls, [None, "p2"])
        self.assertEqual(sum(1 for s in sigs if s["signature"].startswith("burst")), 24)
        self.assertFalse(any(s.get("err") for s in sigs))

    def test_header_says_how_much_of_the_window_was_read(self):
        r = {"address": "M", "chain": "solana", "symbol": "MAX", "market": None, "flags": [], "notes": [], "cant_check": [],
             "supply": {"total": 1e9, "burned": 0, "real_fdv": None}, "holders": {},
             "launch": {"block": 1, "ts": 0, "creator": "C", "early_buyers": 19, "early_bought_share": 0.12, "window_s": 41}}
        self.assertIn("First 41s of trading: 19 wallets", cc.fmt(r))

    def test_bundle_flags_three_minute_on_sol(self):
        import solana_check as sc
        buys = {}
        vals = [4.0, 3.5, 2.8, 2.7, 2.5, 2.6, 2.9, 2.4, 2.2, 3.1, 2.8, 2.5, 2.0, 4.0]  # 40%
        for i, v in enumerate(vals):
            w = "w" + str(i)
            buys[w] = (v, 100 + i * 12)  # spread over 3 minutes
        holds = {w: 0.0 for w in buys}
        out = sc.bundle_flags_with_holding(cc, 100, buys, 100.0, holds)
        self.assertTrue(any("first 156 s of trading" in x and "40.0%" in x for x in out), out)

    def test_bundle_flags_likely_bundle_on_sol(self):
        import solana_check as sc
        buys = {}
        for i, v in enumerate((6.0, 6.1, 5.9, 6.0, 6.0)):  # 30%
            buys["w" + str(i)] = (v, 100 + i * 0.4)  # first 2s
        holds = {w: 0.0 for w in buys}
        out = sc.bundle_flags_with_holding(cc, 100, buys, 100.0, holds)
        self.assertTrue(any("Likely bundle" in x and "30.0%" in x for x in out), out)

    def test_bundle_flags_small_early_buying_no_new_flag(self):
        import solana_check as sc
        buys = {"w1": (2.0, 101), "w2": (3.0, 102), "w3": (4.0, 103)}
        out = sc.bundle_flags_with_holding(cc, 100, buys, 100.0, {"w1": 0.0, "w2": 0.0, "w3": 0.0})
        self.assertEqual(out, [])

    def test_early_buys_rebuy_counts_peak_not_gross(self):
        import solana_check as sc

        def bal(owner, mint, amt):
            return {"owner": owner, "mint": mint, "uiTokenAmount": {"uiAmount": amt}}

        pool, w = "pool", "w1"
        txs = [
            {"slot": 1, "blockTime": 101, "meta": {"preTokenBalances": [bal(pool, "M", 1000)],
                                                    "postTokenBalances": [bal(pool, "M", 990), bal(w, "M", 10)]}},
            {"slot": 2, "blockTime": 102, "meta": {"preTokenBalances": [bal(pool, "M", 990), bal(w, "M", 10)],
                                                    "postTokenBalances": [bal(pool, "M", 1000)]}},
            {"slot": 3, "blockTime": 103, "meta": {"preTokenBalances": [bal(pool, "M", 1000)],
                                                    "postTokenBalances": [bal(pool, "M", 990), bal(w, "M", 10)]}},
        ]
        bought, _, _ = sc.early_buys(txs, "M", {w}, 100)
        self.assertEqual(bought[w], 10.0)

    def test_early_buys_wallet_to_wallet_not_double_counted(self):
        import solana_check as sc

        def bal(owner, mint, amt):
            return {"owner": owner, "mint": mint, "uiTokenAmount": {"uiAmount": amt}}

        pool, w1, w2 = "pool", "w1", "w2"
        txs = [
            {"slot": 1, "blockTime": 101, "meta": {"preTokenBalances": [bal(pool, "M", 1000)],
                                                    "postTokenBalances": [bal(pool, "M", 990), bal(w1, "M", 10)]}},
            {"slot": 2, "blockTime": 102, "meta": {"preTokenBalances": [bal(w1, "M", 10)],
                                                    "postTokenBalances": [bal(w2, "M", 10)]}},
        ]
        bought, _, _ = sc.early_buys(txs, "M", {w1, w2}, 100)
        self.assertEqual((bought[w1], bought[w2]), (10.0, 0.0))

    def test_early_buys_total_stays_under_supply(self):
        import solana_check as sc

        def bal(owner, mint, amt):
            return {"owner": owner, "mint": mint, "uiTokenAmount": {"uiAmount": amt}}

        pool, w1, w2 = "pool", "w1", "w2"
        txs = [
            {"slot": 1, "blockTime": 101, "meta": {"preTokenBalances": [bal(pool, "M", 1000)],
                                                    "postTokenBalances": [bal(pool, "M", 900), bal(w1, "M", 100)]}},
            {"slot": 2, "blockTime": 102, "meta": {"preTokenBalances": [bal(pool, "M", 900), bal(w1, "M", 100)],
                                                    "postTokenBalances": [bal(pool, "M", 950), bal(w1, "M", 50)]}},
            {"slot": 3, "blockTime": 103, "meta": {"preTokenBalances": [bal(pool, "M", 950)],
                                                    "postTokenBalances": [bal(pool, "M", 900), bal(w2, "M", 50)]}},
        ]
        kinds = {pool: "program", w1: "person", w2: "person"}
        bought, _, _, _, _, held = sc.early_flows(txs, "M", kinds, 100)
        self.assertEqual((bought[w1], bought[w2]), (100.0, 50.0))  # what each really bought, unscaled
        self.assertEqual(held, 100.0)  # the most held at once never exceeds what left the pool


class SolanaPagedLaunchReads(unittest.TestCase):
    """The launch window's transactions read from getTransactionsForAddress pages match single getTransaction reads."""
    HELIUS = "https://mainnet.helius-rpc.com/?api-key=x"
    OPTS = {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}

    def chain(self, n=320, t0=1000):
        # synthetic launch: bursts of up to 7 transactions sharing a second (so pages split seconds), every 5th one
        # failed, spread past the 180 s window
        txs = []
        for i in range(n):
            t = t0 + (i * 230) // n
            err = {"InstructionError": [0, {"Custom": 6001}]} if i % 5 == 3 else None
            txs.append({"slot": 500 + i // 3, "blockTime": t,
                        "meta": {"err": err, "preTokenBalances": [], "postTokenBalances": [
                            {"owner": f"w{i % 37}", "mint": "M", "uiTokenAmount": {"uiAmount": float(i + 1)}}]},
                        "transaction": {"signatures": [f"sig{i:04d}"], "message": {"accountKeys": [f"w{i % 37}"]}}})
        return txs

    def helius(self, txs, honor_status=True, missing=(), page_error=False, junk=False, page_cap=None, sent=None):
        by_sig = {tx["transaction"]["signatures"][0]: tx for tx in txs}
        counts = collections.Counter()

        def call(method, params):
            counts[method] += 1
            if method == "getTransaction":
                self.assertEqual(params[1], self.OPTS)
                return None if params[0] in missing else by_sig.get(params[0])
            if method != "getTransactionsForAddress":
                raise AssertionError((method, params))
            opts = params[1]
            if opts.get("transactionDetails") == "full" and page_error:
                raise RuntimeError("getTransactionsForAddress: boom")
            if opts.get("transactionDetails") == "full" and sent is not None:
                sent.append(opts.get("filters"))
            rows = sorted(txs, key=lambda t: (t["slot"], t["transaction"]["signatures"][0]),
                          reverse=opts.get("sortOrder") == "desc")
            f = opts.get("filters") or {}
            bt = f.get("blockTime") or {}
            if bt:
                rows = [t for t in rows if bt["gte"] <= t["blockTime"] <= bt["lte"]]
            if honor_status and f.get("status") == "succeeded":
                rows = [t for t in rows if not t["meta"]["err"]]
            start = int(opts.get("paginationToken") or 0)
            size = min(opts["limit"], page_cap or opts["limit"])
            part = rows[start:start + size]
            nxt = str(start + size) if start + size < len(rows) else None
            if opts["transactionDetails"] == "signatures":
                part = [{"signature": t["transaction"]["signatures"][0], "slot": t["slot"], "blockTime": t["blockTime"],
                         "err": t["meta"]["err"]} for t in part]
            else:
                part = [t for t in part if t["transaction"]["signatures"][0] not in missing]
                self.assertEqual({k: opts[k] for k in self.OPTS}, self.OPTS)
                if junk:  # rows without a transaction.signatures[0]
                    part = [None, {}, {"transaction": None}, {"transaction": {"signatures": []}},
                            {"transaction": {"signatures": None}}, "x"] + part
            return {"data": part, "paginationToken": nxt}
        return call, counts

    def window(self, sc, call):
        sigs, _ = sc.launch_sigs(call, self.HELIUS, "M")
        t0 = sigs[0]["blockTime"]
        return [s for s in sigs if (s.get("blockTime") or t0) <= t0 + cc.LAUNCH_WINDOW_S][:sc.MAX_EARLY_TXS]

    def singles(self, call, early):
        return [call("getTransaction", [s["signature"], self.OPTS]) for s in early]

    def test_pages_return_the_same_transactions_with_far_fewer_requests(self):
        import solana_check as sc
        call, counts = self.helius(self.chain())
        early = self.window(sc, call)
        self.assertEqual(len(early), sc.MAX_EARLY_TXS)  # more than one page of successful transactions in the window
        want = self.singles(call, early)
        counts.clear()
        self.assertEqual(sc.launch_txs(call, self.HELIUS, "M", early), want)
        self.assertEqual(counts["getTransaction"], 0)
        self.assertLessEqual(counts["getTransactionsForAddress"], 2)

    def test_window_cutoff_inside_the_cap_stops_at_the_window(self):
        import solana_check as sc
        call, counts = self.helius(self.chain(n=200))  # ~125 successful in 180 s, more after the cutoff
        early = self.window(sc, call)
        self.assertLess(len(early), sc.MAX_EARLY_TXS)
        self.assertGreater(len(early), 100)
        self.assertLessEqual(early[-1]["blockTime"], early[0]["blockTime"] + cc.LAUNCH_WINDOW_S)
        want = self.singles(call, early)
        counts.clear()
        self.assertEqual(sc.launch_txs(call, self.HELIUS, "M", early), want)
        self.assertEqual(counts["getTransaction"], 0)
        self.assertLessEqual(counts["getTransactionsForAddress"], 2)

    def test_failed_transactions_on_pages_are_dropped_as_the_signature_list_drops_them(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        want = self.singles(call, early)
        lax, counts = self.helius(self.chain(), honor_status=False)  # pages that ignore the status filter
        got = sc.launch_txs(lax, self.HELIUS, "M", early)
        self.assertEqual(got, want)
        self.assertFalse(any(tx["meta"]["err"] for tx in got))
        self.assertLessEqual(counts["getTransactionsForAddress"], 4)

    def test_a_transaction_missing_from_the_pages_is_read_on_its_own(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        gone = {early[7]["signature"], early[120]["signature"]}
        want = self.singles(self.helius(self.chain(), missing=gone)[0], early)
        holey, counts = self.helius(self.chain(), missing=gone)
        self.assertEqual(sc.launch_txs(holey, self.HELIUS, "M", early), want)
        self.assertEqual(counts["getTransaction"], 2)

    def test_page_errors_and_other_rpcs_fall_back_to_single_reads(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        want = self.singles(call, early)
        broken, counts = self.helius(self.chain(), page_error=True)
        self.assertEqual(sc.launch_txs(broken, self.HELIUS, "M", early), want)
        self.assertEqual(counts["getTransaction"], len(early))
        other, counts = self.helius(self.chain())
        self.assertEqual(sc.launch_txs(other, "https://api.mainnet-beta.solana.com", "M", early), want)
        self.assertEqual((counts["getTransaction"], counts["getTransactionsForAddress"]), (len(early), 0))

    def test_a_page_fallback_is_noted(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        notes = []
        sc.launch_txs(self.helius(self.chain(), page_error=True)[0], self.HELIUS, "M", early, notes)
        self.assertEqual(len(notes), 1)
        self.assertIn("one at a time", notes[0])
        notes = []
        sc.launch_txs(call, self.HELIUS, "M", early, notes)
        self.assertEqual(notes, [])

    def test_malformed_page_rows_are_skipped_not_fatal(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        want = self.singles(call, early)
        messy, counts = self.helius(self.chain(), junk=True)
        self.assertEqual(sc.launch_txs(messy, self.HELIUS, "M", early), want)
        self.assertEqual(counts["getTransaction"], 0)

    def test_page_budget_spent_reads_the_rest_on_their_own_in_order(self):
        import solana_check as sc
        call, _ = self.helius(self.chain())
        early = self.window(sc, call)
        want = self.singles(call, early)
        short, counts = self.helius(self.chain(), page_cap=30)  # the RPC returns 30 rows a page, whatever is asked
        self.assertEqual(sc.launch_txs(short, self.HELIUS, "M", early), want)
        pages = -(-len(early) // sc.TX_PAGE) + sc.MAX_EXTRA_TX_PAGES
        self.assertEqual(counts["getTransactionsForAddress"], pages)
        self.assertEqual(counts["getTransaction"], len(early) - 30 * pages)

    def test_signatures_without_block_times_send_no_time_filter(self):
        import solana_check as sc
        txs = self.chain()
        for tx in txs:
            tx["blockTime"] = None
        call, _ = self.helius(txs)
        early = sc.launch_sigs(call, self.HELIUS, "M")[0][:sc.MAX_EARLY_TXS]
        self.assertTrue(all(s["blockTime"] is None for s in early))
        want = self.singles(call, early)
        sent = []
        paged, counts = self.helius(txs, sent=sent)
        self.assertEqual(sc.launch_txs(paged, self.HELIUS, "M", early), want)
        self.assertEqual(sent, [{"status": "succeeded"}] * len(sent))
        self.assertEqual(counts["getTransaction"], 0)


class SolanaPeaks(unittest.TestCase):
    def test_per_wallet_buys_are_not_scaled_and_aggregate_is_peak_held(self):
        # A buys 30% and sells it back, then B buys 30%: each bought 30% (bundle sizes depend on it), and early
        # buyers never held more than 30% at once
        import solana_check as sc
        POOL, A, B, MINT = "pool", "walletA", "walletB", "m"

        def tx(slot, deltas):
            pre = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": 100.0}} for o in deltas]
            post = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": 100.0 + v}} for o, v in deltas.items()]
            return {"slot": slot, "blockTime": slot, "meta": {"preTokenBalances": pre, "postTokenBalances": post}}

        txs = [tx(1, {POOL: -30.0, A: 30.0}), tx(2, {A: -30.0, POOL: 30.0}), tx(3, {POOL: -30.0, B: 30.0})]
        kinds = {POOL: "program", A: "person", B: "person"}
        bought, _, _, _, _, peak_held = sc.early_flows(txs, MINT, kinds, 0)
        self.assertAlmostEqual(bought[A], 30.0)
        self.assertAlmostEqual(bought[B], 30.0)
        self.assertAlmostEqual(peak_held, 30.0)

    def test_three_minute_flag_uses_peak_held_not_resold_sum(self):
        buys = {"a": (60.0, 10), "b": (60.0, 20)}  # 120% by sum after resales; at most 40% held at once
        self.assertEqual(cc.bundle_groups(0, buys, 100.0, held=40.0)[0]["text"],
                         "2 wallets took 40.0% of supply in the first 20 s of trading.")


class SolanaFixtures(unittest.TestCase):
    FIX = Path(__file__).parent / "fixtures"

    def load(self, name):
        return json.loads((self.FIX / name).read_text())

    def kinds_from_fixture(self, sc, d):
        wallets = list(d["owner_kinds"])

        def call(method, params):
            if method != "getMultipleAccounts":
                raise AssertionError((method, params))
            return {"value": [None for _ in params[0]]}

        return sc.account_kinds(call, wallets)

    def test_bro_pool_curve_is_program_and_share_not_over_100(self):
        import solana_check as sc
        d = self.load("solana_bro.json")
        kinds = self.kinds_from_fixture(sc, d)
        self.assertEqual(kinds["2tHSj5CRX9uXRuDw5PJoSuWvw4JT9TFxFc8zZYFSVnyP"], "program")
        self.assertEqual(sum(1 for v in kinds.values() if v == "program"), 1)
        t0 = d["txs"][0]["blockTime"]
        launch = sc.launch_supply(d["supply_ui"], d["txs"], d["mint"], kinds)
        bought, _, _, _, _, held = sc.early_flows(d["txs"], d["mint"], kinds, t0)
        self.assertLessEqual(held / launch, 1.0)

    def test_spin_pool_program_buyer_and_fanout(self):
        import solana_check as sc
        d = self.load("solana_spin.json")
        kinds = self.kinds_from_fixture(sc, d)
        pool = "FhVo3mqL8PW5pH5U2CN4XE33DokiyZnUwuGpH2hmHLuM"
        src = "Hkm9m53BVZsV3SRf23zzq6BVEpcsfz2M6Ucsa837Nzk7"
        self.assertEqual(kinds[pool], "program")
        launch = sc.launch_supply(d["supply_ui"], d["txs"], d["mint"], kinds)
        bought, _, _, handoffs, hand_times, held = sc.early_flows(d["txs"], d["mint"], kinds, d["txs"][0]["blockTime"])
        self.assertAlmostEqual(100 * bought.get(src, 0.0) / launch, 2.3, delta=0.7)
        fresh = [w for w in handoffs.get(src, {}) if bought.get(w, 0) == 0]
        self.assertGreaterEqual(len(fresh), 40)
        flags = sc.handoff_flags(src, bought, handoffs, hand_times, launch, {w: 0.0 for w in fresh})
        self.assertTrue(flags and "sent tokens on to" in flags[0], flags)
        m = re.search(r"to (\d+) wallets that hadn't bought", flags[0])
        self.assertTrue(m and int(m.group(1)) >= 40, flags[0])
        self.assertTrue(all(bought.get(w, 0) == 0 for w in fresh))
        self.assertLessEqual(held / launch, 1.0)

    def test_antitrump_creator_mint_deposit_not_buy(self):
        import solana_check as sc
        d = self.load("solana_antitrump.json")
        kinds = self.kinds_from_fixture(sc, d)
        pool = "HLnpSz9h2S4hiLQ43rnSD9XkcUThA7B8hQMKmDaiTLcC"
        creator = "7cW45tcSDSiog8poB5LFu7CD1g4TX6JYJ8s4Ur29cb5H"
        self.assertEqual(kinds[pool], "program")
        launch = sc.launch_supply(d["supply_ui"], d["txs"], d["mint"], kinds)
        t0 = d["txs"][0]["blockTime"]
        bought, _, first_ts, _, _, held = sc.early_flows(d["txs"], d["mint"], kinds, t0)
        self.assertEqual(bought.get(creator, 0), 0.0)
        buyers = [w for w, amt in bought.items() if amt > 0]
        buys = {w: (bought[w], first_ts.get(w, t0)) for w in buyers}
        flags = [g["text"] for g in cc.bundle_groups(t0, buys, launch, held)]
        self.assertFalse(any("1 wallets took 100.0%" in f for f in flags), flags)
        self.assertLessEqual(held / launch, 1.0)


class FirstBuy(unittest.TestCase):
    def log(self, blk, frm, to):
        return {"blockNumber": hex(blk), "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
                "data": "0x1"}

    def test_trading_starts_when_pool_pays_a_buyer_not_at_mint(self):
        # minted at 23:05, pool added ~11h later
        pool, buyer = "0x" + "1" * 40, "0x" + "2" * 40
        logs = [self.log(100, cc.ZERO, CREATOR), self.log(5000, CREATOR, pool), self.log(5002, pool, buyer)]
        self.assertEqual(cc.first_buy_block(logs, CREATOR, "0x" + "3" * 40), 5002)

    def test_curve_paying_the_creator_is_not_a_buy(self):
        # a bonding curve that first sent tokens to the minting wallet, which burned most of them
        curve, buyer = "0x" + "1" * 40, "0x" + "2" * 40
        logs = [self.log(10, cc.ZERO, curve), self.log(10, curve, CREATOR), self.log(12, curve, buyer)]
        self.assertEqual(cc.first_buy_block(logs, CREATOR, "0x" + "3" * 40), 12)

    def test_token_contract_sending_its_own_coin_is_not_a_sale(self):
        # tax and reflection tokens move fees out of their own balance; that isn't a pool selling
        token, pool, buyer = "0x" + "3" * 40, "0x" + "1" * 40, "0x" + "2" * 40
        logs = [self.log(10, cc.ZERO, CREATOR), self.log(11, token, buyer), self.log(12, pool, buyer)]
        self.assertEqual(cc.first_sale(logs, CREATOR, token), (12, pool))


class Multisend(unittest.TestCase):
    def test_three_buyers_funded_inside_one_contract_call_are_a_cluster(self):
        # seen on BNB: most first buyers were funded inside contract calls, not direct sends
        funded = {"0xa": 500, "0xb": 500, "0xc": 500, "0xd": 700}

        class FakeRpc:
            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_getBalance":
                        out.append(hex(1) if int(p[1], 16) >= funded[p[0]] else "0x0")
                    else:
                        out.append({"transactions": [{"from": "0xrouter", "to": "0xdisperse", "value": hex(3)}]})
                return out

        sends, unresolved = cc.first_funders(FakeRpc(), list(funded), 1000, 1100, 3.0, {"launch": {}})
        self.assertEqual(sorted(w for f, w in sends if f == "contract call in block 500"), ["0xa", "0xb", "0xc"])
        self.assertEqual(unresolved, 1)
        f = cc.flags({"supply": {}, "market": {}, "clusters": [{"funder": "contract call in block 500", "wallets": ["0xa"] * 3,
                                                                "bought_share": 0.05, "held_share": 0.0}], "holders": {}})
        self.assertIn("multisend", f[0])

    def test_tiny_fdv_mismatch_is_not_flagged(self):
        self.assertEqual(cc.flags({"supply": {"real_fdv": 0.4}, "market": {"dex_fdv": 2}, "clusters": [], "holders": {}}), [])


class UnresolvedFundingReport(unittest.TestCase):
    def report(self, unresolved):
        share = unresolved / 6
        return {
            "address": "0x" + "ab" * 20,
            "chain": "base",
            "symbol": "TEST",
            "market": None,
            "supply": {"total": 1_000_000, "burned": 0, "real_fdv": None},
            "launch": {"block": 100, "ts": 1700000000, "creator": "0x" + "cd" * 20,
                       "early_buyers": 6, "early_bought_share": 0.3,
                       "funding_unresolved": collections.Counter({"lookup": unresolved}),
                       "funding_unresolved_count": unresolved, "funding_unresolved_share": share},
            "creator_share": 0,
            "flags": [],
            "holders": {},
            "notes": [],
            "cant_check": [],
        }

    def test_unresolved_funders_are_on_the_main_card(self):
        out = cc.fmt(self.report(2))
        self.assertIn("Couldn't trace the funder of 2 of 6 early buyers (33.3%)", out)
        self.assertEqual(out.count("Couldn't trace the funder of 2 of 6 early buyers (33.3%)"), 1)

    def test_half_unresolved_does_not_get_the_clean_verdict(self):
        out = cc.fmt(self.report(3))
        self.assertIn("at least half of early-buyer funders couldn't be traced", out)
        self.assertNotIn("No red flags found by these checks; that isn't the same as safe.", out)

    def test_no_early_buyers_is_couldnt_check_not_zero_percent_unresolved(self):
        r = self.report(0)
        r["launch"]["early_buyers"] = 0
        r["launch"]["early_bought_share"] = 0.0
        r["launch"]["funding_unresolved_share"] = None
        out = cc.fmt(r)
        self.assertIn("funder-cluster check", out.lower())
        self.assertNotIn("No red flags found", out)


class Pacing(unittest.TestCase):
    def test_batches_count_each_call_against_the_rate(self):
        # Conduit (Elysium) allows 25 req/s and counts every call inside a batch
        r = cc.Rpc("u", 1000, 1, rps=20)
        slept = []
        r._cancelled.wait = lambda seconds: slept.append(seconds) or False
        r._pace(20)
        r._pace(20)
        self.assertGreaterEqual(slept[-1], 0.9)  # the second batch of 20 waits ~1s

    def test_pacing_does_not_sleep_past_deadline(self):
        r = cc.Rpc("u", 1000, 1, rps=1)
        r._next = 10
        with mock.patch.object(cc, "MONO", return_value=1), \
                mock.patch.object(cc.time, "sleep") as sleep:
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                r._pace(1, deadline=5)
        sleep.assert_not_called()


class LiquidityPulls(unittest.TestCase):
    """Recorded from a public Base transaction (tx 0xf5d95153…20aa): the wallet that minted the token removed
    17.72 WETH from its Uniswap v2 pool 29 minutes after adding 15 WETH; the pool was left with 0.00074 WETH.
    The fixture records what the chain shows; it says nothing about why."""
    TOKEN = "0xeebaa9bcf270e227b52b6206bda794a74ebc43fe"
    POOL = "0xad72b3e45a2c999a24ae02cf355d9fc9937d161d"
    WETH = "0x4200000000000000000000000000000000000006"
    LP_REMOVER = "0xf5553fa8eb2991e9f003056e536eec629e292b24"
    ROUTER = "0x0000000000000000000000004752ba5dbc23f44d87826276bf6fd6b1c372ad24"
    TX = "0xf5d9515350ee7a80945f45c0c1e66564ab1d1fe8c5bf884a96cc0365ac9620aa"

    def fake(self, logs, pool_weth, senders=None):
        t = self

        class FakeRpc:
            def logs(self, flt, frm, to, cap=None):
                kinds = flt["topics"][0]
                return [l for l in logs if l["address"] in flt["address"] and l["topics"][0] in kinds], True

            def eth_call(self, to, data):
                if data == "0x0dfe1681":
                    return "0x" + "0" * 24 + t.WETH[2:]
                if data == "0xd21220a7":
                    return "0x" + "0" * 24 + t.TOKEN[2:]
                if data == "0x313ce567":
                    return hex(18)
                if data == "0x95d89b41":  # symbol() as an ABI string
                    return "0x" + hex(32)[2:].zfill(64) + hex(4)[2:].zfill(64) + b"WETH".hex().ljust(64, "0")
                return hex(pool_weth)  # balanceOf(pool)

            def batch(self, calls, deadline=None):
                return [{"from": (senders or {}).get(c[1][0], t.LP_REMOVER)} for c in calls]

            def block_ts(self, n):
                return 1794375412 + 1754 if n == 0x3557c00 else 1794375412

        return FakeRpc()

    def burn_v2(self, weth, tokens, tx=TX, block="0x3557c00"):
        return {"address": self.POOL, "blockNumber": block, "transactionHash": tx,
                "topics": [cc.BURN_V2, self.ROUTER, self.ROUTER],
                "data": "0x" + hex(weth)[2:].zfill(64) + hex(tokens)[2:].zfill(64)}

    def test_creator_removal_is_flagged_with_tx(self):
        logs = [self.burn_v2(0xf5e94eda6b32af79, 0x12e182dc4e359f685f17f11d)]
        out = cc.liquidity_pulls(self.fake(logs, 736889873114803), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, 1794375412)
        self.assertEqual(len(out), 1)
        self.assertIn("The creator", out[0])
        self.assertIn("17.72 WETH", out[0])
        self.assertIn(self.TX, out[0])
        self.assertIn("29 min after the first pool", out[0])

    def test_small_withdrawal_is_not_flagged(self):
        logs = [self.burn_v2(10**18, 10**20)]  # 1 WETH out of a pool that still holds 50
        self.assertEqual(cc.liquidity_pulls(self.fake(logs, 50 * 10**18), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, 1794375412), [])

    def test_zero_amount_v3_poke_is_ignored(self):
        poke = {"address": self.POOL, "blockNumber": "0x3557c00", "transactionHash": self.TX,
                "topics": [cc.BURN_V3, self.ROUTER, "0x" + "0" * 64, "0x" + "0" * 64], "data": "0x" + "0" * 192}
        self.assertEqual(cc.liquidity_pulls(self.fake([poke], 0), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, 1794375412), [])

    def mint_v2(self, weth, tokens, block):
        return {"address": self.POOL, "blockNumber": block, "transactionHash": "0x" + "77" * 32,
                "topics": [cc.MINT_V2, self.ROUTER], "data": "0x" + hex(weth)[2:].zfill(64) + hex(tokens)[2:].zfill(64)}

    def test_liquidity_put_back_by_the_same_wallet_is_not_a_pull(self):
        logs = [self.burn_v2(10 * 10**18, 10**20, block="0x3557c00"), self.mint_v2(10 * 10**18, 10**20, "0x3557c01")]
        out = cc.liquidity_pulls(self.fake(logs, 10 * 10**18), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c01, 1794375412)
        self.assertEqual(out, [])

    def test_ramses_v3_re_add_by_the_same_wallet_is_not_a_pull(self):
        # Ramses-style v3 pools (Elysium, a Robinhood side pool) emit Mint with an extra uint256 index after the
        # sender: data = sender, index, liquidity, amount0, amount1; their Burn is the standard v3 one
        ticks = ["0x" + "f" * 59 + "e81f8", "0x" + "f" * 59 + "e89c8"]
        burn = {"address": self.POOL, "blockNumber": "0x3557c00", "transactionHash": self.TX,
                "topics": [cc.BURN_V3, self.ROUTER] + ticks,
                "data": "0x" + "".join(hex(x)[2:].zfill(64) for x in (5000, 100 * 10**18, 10**20))}
        mint = {"address": self.POOL, "blockNumber": "0x3557c01", "transactionHash": "0x" + "78" * 32,
                "topics": ["0xd78218c0d304e8893cb3200abe394bbc8d5b7804d9c51f236df9fdcf481d02d3", self.ROUTER] + ticks,
                "data": "0x" + self.ROUTER[2:] + "".join(hex(x)[2:].zfill(64) for x in (10677, 5000, 100 * 10**18, 10**20))}
        out = cc.liquidity_pulls(self.fake([burn, mint], 10 * 10**18), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c01, 1794375412)
        self.assertEqual(out, [])

    def test_removal_before_the_listed_pool_opening_never_prints_negative_minutes(self):
        logs = [self.burn_v2(0xf5e94eda6b32af79, 0x12e182dc4e359f685f17f11d)]
        listed_open = 1794375412 + 1754 + 1120 * 60  # DexScreener's opening time is later than the removal
        out = cc.liquidity_pulls(self.fake(logs, 736889873114803), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, listed_open)
        self.assertEqual(len(out), 1)
        self.assertNotRegex(out[0], r"-\d+(\.\d+)? ?(s|min|h)\b")
        self.assertIn("time unknown after the first pool opened", out[0])

    def test_small_removal_after_another_wallet_emptied_the_pool_is_not_a_pull(self):
        big, small = "0x" + "a1" * 32, "0x" + "b2" * 32
        other_a, other_b = "0x" + "a1" * 20, "0x" + "b2" * 20
        logs = [self.burn_v2(99 * 10**18, 10**20, tx=big), self.burn_v2(5 * 10**16, 10**18, tx=small)]
        rpc = self.fake(logs, 10**15, senders={big: other_a, small: other_b})
        out = cc.liquidity_pulls(rpc, {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, 1794375412)
        self.assertEqual(len(out), 1, out)
        self.assertIn(other_a, out[0])

    def test_removal_is_timed_from_that_pools_own_first_liquidity_add(self):
        logs = [self.mint_v2(15 * 10**18, 10**20, "0x3557bff"), self.burn_v2(0xf5e94eda6b32af79, 0x12e182dc4e359f685f17f11d)]
        listed_open = 1794375412 + 1754 + 1120 * 60
        out = cc.liquidity_pulls(self.fake(logs, 736889873114803), {self.POOL}, self.TOKEN, self.LP_REMOVER, 0, 0x3557c00, listed_open)
        self.assertEqual(len(out), 1, out)
        self.assertIn("29 min after liquidity was first added to that pool", out[0])


class LpControl(unittest.TestCase):
    CREATOR = "0xf5553fa8eb2991e9f003056e536eec629e292b24"
    POOL = "0xad72b3e45a2c999a24ae02cf355d9fc9937d161d"
    LOCKER = "0x1111111111111111111111111111111111111111"
    MANAGER = "0x03a520b32c04bf3beef7beb72e919cf822ed34f1"
    MINT_V3 = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"
    MINT_RAMSES = "0xd78218c0d304e8893cb3200abe394bbc8d5b7804d9c51f236df9fdcf481d02d3"
    INCREASE_V3 = "0x3067048beee31b25b2f1681f88dac838c8bba36af25bfb2b7cf7473a5847e35f"

    def topic(self, addr):
        return "0x" + "0" * 24 + addr[2:].lower()

    def word(self, n):
        return hex(n)[2:].zfill(64)

    def transfer(self, frm, to, amt):
        return {"address": self.POOL,
                "topics": [cc.TRANSFER, self.topic(frm), self.topic(to)],
                "data": hex(amt)}

    def mint_v3(self, tx, owner, liq, tick_lo="0x" + "0" * 63 + "1", tick_hi="0x" + "0" * 63 + "2"):
        return {"address": self.POOL, "transactionHash": tx,
                "topics": [self.MINT_V3, self.topic(owner), tick_lo, tick_hi],
                "data": "0x" + self.word(1) + self.word(liq) + self.word(2) + self.word(3)}

    def burn_v3(self, tx, owner, liq, tick_lo="0x" + "0" * 63 + "1", tick_hi="0x" + "0" * 63 + "2"):
        return {"address": self.POOL, "transactionHash": tx,
                "topics": [cc.BURN_V3, self.topic(owner), tick_lo, tick_hi],
                "data": "0x" + self.word(liq) + self.word(2) + self.word(3)}

    def increase_log(self, token_id):
        return {"address": self.MANAGER, "topics": [self.INCREASE_V3, "0x" + self.word(token_id)]}

    def positions_resp(self, liq):
        return "0x" + self.word(0) * 7 + self.word(liq) + self.word(0) * 4

    def owner_resp(self, owner):
        return "0x" + "0" * 24 + owner[2:].lower()

    def fake_rpc(self, transfer_logs=None, mint_logs=None, burn_logs=None, total_supply=0, codes=None,
                 receipts=None, positions=None, owners=None, factory=None, fee_to=None):
        transfer_logs = transfer_logs or []
        mint_logs = mint_logs or []
        burn_logs = burn_logs or []
        codes = {k.lower(): v for k, v in (codes or {}).items()}
        receipts = receipts or {}
        positions = positions or {}
        owners = owners or {}
        factory = (factory or "").lower()
        fee_to = (fee_to or "").lower()

        class FakeRpc:
            def eth_call(self, to, data):
                to = to.lower()
                if data == "0x18160ddd":
                    return hex(total_supply)
                if data == "0xc45a0155":
                    if not factory:
                        raise RuntimeError("execution reverted")
                    return "0x" + "0" * 24 + factory[2:]
                if data == "0x017e7e58":
                    if to != factory or not fee_to:
                        raise RuntimeError("execution reverted")
                    return "0x" + "0" * 24 + fee_to[2:]
                if data == "0x6352211e":
                    raise AssertionError("ownerOf without tokenId")
                raise AssertionError((to, data))

            def logs(self, flt, frm, to, cap=None):
                addrs = flt["address"] if isinstance(flt["address"], list) else [flt["address"]]
                topics = flt.get("topics") or []
                if topics == [cc.TRANSFER]:
                    source = transfer_logs
                elif topics and LpControl.MINT_V3 in (topics[0] if isinstance(topics[0], list) else [topics[0]]):
                    kinds = topics[0] if isinstance(topics[0], list) else [topics[0]]
                    source = [x for x in mint_logs if x["topics"][0] in kinds]
                elif topics == [cc.BURN_V3]:
                    source = burn_logs
                else:
                    raise AssertionError((topics, frm, to, cap))
                return [x for x in source if x["address"] in addrs], True

            def batch(self, calls, deadline=None):
                out = []
                for method, params in calls:
                    if method == "eth_getCode":
                        out.append(codes.get(params[0].lower(), "0x"))
                        continue
                    if method == "eth_getTransactionReceipt":
                        out.append(receipts.get(params[0], {"logs": []}))
                        continue
                    if method == "eth_call":
                        to, data = params[0]["to"].lower(), params[0]["data"]
                        if data.startswith("0x99fbab88"):
                            token_id = int(data[10:], 16)
                            out.append(positions[token_id])
                            continue
                        if data.startswith("0x6352211e"):
                            token_id = int(data[10:], 16)
                            out.append(owners[token_id])
                            continue
                        raise AssertionError((method, params))
                    raise AssertionError((method, params))
                return out

        return FakeRpc()

    def test_montra_pre_pull_state_flags_creator_lp_control(self):
        logs = [self.transfer(cc.ZERO, cc.ZERO, 1000), self.transfer(cc.ZERO, self.CREATOR, 10**18)]
        flags, notes = cc.lp_control(self.fake_rpc(transfer_logs=logs, total_supply=10**18 + 1000), {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(len(flags), 1)
        self.assertIn("Liquidity can be pulled", flags[0])
        self.assertIn("(the creator)", flags[0])
        self.assertIn(self.CREATOR, flags[0])
        self.assertIn("100.0%", flags[0])
        self.assertEqual(notes, [])

    def test_dead_holding_lp_is_burned_not_flagged(self):
        logs = [self.transfer(cc.ZERO, cc.ZERO, 1000), self.transfer(cc.ZERO, self.CREATOR, 10**18),
                self.transfer(self.CREATOR, cc.DEAD, 10**18)]
        flags, notes = cc.lp_control(self.fake_rpc(transfer_logs=logs, total_supply=10**18 + 1000), {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(flags, [])
        self.assertTrue(any("burned" in n and self.POOL in n for n in notes), notes)

    def test_contract_holding_lp_adds_locker_note(self):
        logs = [self.transfer(cc.ZERO, cc.ZERO, 1000), self.transfer(cc.ZERO, self.LOCKER, 10**18)]
        codes = {self.LOCKER: "0x6080604052"}
        flags, notes = cc.lp_control(self.fake_rpc(transfer_logs=logs, total_supply=10**18 + 1000, codes=codes), {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(flags, [])
        self.assertTrue(any("may be a locker" in n and self.LOCKER in n for n in notes), notes)

    def test_pair_burn_on_liquidity_removal_is_not_counted_as_burned_lp(self):
        logs = [self.transfer(cc.ZERO, cc.ZERO, 1000), self.transfer(cc.ZERO, self.CREATOR, 10**18),
                self.transfer(self.CREATOR, self.POOL, 5 * 10**17), self.transfer(self.POOL, cc.ZERO, 5 * 10**17)]
        _, notes = cc.lp_control(self.fake_rpc(transfer_logs=logs, total_supply=5 * 10**17 + 1000), {self.POOL}, self.CREATOR, 0, 1)
        self.assertFalse(any("burned" in n for n in notes), notes)

    def test_pool_it_cannot_classify_is_reported_not_silently_skipped(self):
        flags, notes = cc.lp_control(self.fake_rpc(), {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(flags, [])
        self.assertTrue(any("wasn't checked" in n and self.POOL in n for n in notes), notes)

    def test_v2_fee_to_mint_after_removal_is_excluded(self):
        fee_to = "0x9bd25e67bf390437c8faf480ac735a27bcf6168c"
        factory = "0x7777777777777777777777777777777777777777"
        logs = [self.transfer(cc.ZERO, cc.ZERO, 1000), self.transfer(cc.ZERO, self.CREATOR, 10**18),
                self.transfer(self.CREATOR, self.POOL, 10**18), self.transfer(self.POOL, cc.ZERO, 10**18),
                self.transfer(cc.ZERO, fee_to, 13360559746626339980)]
        flags, notes = cc.lp_control(self.fake_rpc(transfer_logs=logs, total_supply=13360559746626340980,
                                                   codes={fee_to: "0x6080604052"}, factory=factory, fee_to=fee_to),
                                     {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(flags, [])
        self.assertFalse(any("locker" in n for n in notes), notes)

    def test_v3_creator_controls_most_liquidity(self):
        tx = "0x" + "a" * 64
        mints = [self.mint_v3(tx, self.MANAGER, 10**9)]
        rec = {tx: {"logs": [self.increase_log(7)]}}
        pos = {7: self.positions_resp(10**9)}
        own = {7: self.owner_resp(self.CREATOR)}
        flags, notes = cc.lp_control(self.fake_rpc(mint_logs=mints, receipts=rec, positions=pos, owners=own),
                                     {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(len(flags), 1)
        self.assertIn("v3 positions", flags[0])
        self.assertIn(self.CREATOR, flags[0])
        self.assertIn("(the creator)", flags[0])
        self.assertEqual(notes, [])

    def test_v3_nft_in_contract_adds_locker_note(self):
        tx = "0x" + "b" * 64
        mints = [self.mint_v3(tx, self.MANAGER, 2000)]
        rec = {tx: {"logs": [self.increase_log(11)]}}
        pos = {11: self.positions_resp(2000)}
        own = {11: self.owner_resp(self.LOCKER)}
        codes = {self.LOCKER: "0x6080604052"}
        flags, notes = cc.lp_control(self.fake_rpc(mint_logs=mints, receipts=rec, positions=pos, owners=own, codes=codes),
                                     {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual(flags, [])
        self.assertTrue(any("may be a locker" in n and self.LOCKER in n for n in notes), notes)

    def test_v3_direct_position_fully_burned_has_no_flag(self):
        user = "0x9999999999999999999999999999999999999999"
        tx = "0x" + "c" * 64
        mints = [self.mint_v3(tx, user, 5000)]
        burns = [self.burn_v3(tx, user, 5000)]
        flags, notes = cc.lp_control(self.fake_rpc(mint_logs=mints, burn_logs=burns), {self.POOL}, self.CREATOR, 0, 1)
        self.assertEqual((flags, notes), ([], []))

    def test_ramses_v3_direct_position_reads_liquidity_after_the_index(self):
        user = "0x9999999999999999999999999999999999999999"
        mint = {"address": self.POOL, "transactionHash": "0x" + "e" * 64,
                "topics": [self.MINT_RAMSES, self.topic(user), "0x" + "0" * 63 + "1", "0x" + "0" * 63 + "2"],
                "data": "0x" + self.word(1) + self.word(7) + self.word(5000) + self.word(2) + self.word(3)}
        held, total, burned = cc.lp_v3_state(self.fake_rpc(mint_logs=[mint]), self.POOL, 0, 1)
        self.assertEqual(dict(held), {user: 5000})
        self.assertEqual(total, 5000)

    def test_ramses_v3_nft_position_reads_liquidity_from_its_own_positions_layout(self):
        # the Ramses-style position manager's positions() returns token0, token1, tickSpacing, tickLower, tickUpper,
        # liquidity, ... (read on Elysium), not Uniswap's nonce, operator, token0, token1, fee, ticks, liquidity
        tx = "0x" + "f" * 64
        mint = {"address": self.POOL, "transactionHash": tx,
                "topics": [self.MINT_RAMSES, self.topic(self.MANAGER), "0x" + "0" * 63 + "1", "0x" + "0" * 63 + "2"],
                "data": "0x" + self.word(1) + self.word(9) + self.word(4000) + self.word(2) + self.word(3)}
        rec = {tx: {"logs": [self.increase_log(9)]}}
        pos = {9: "0x" + self.word(0) * 5 + self.word(4000) + self.word(0) * 4}
        own = {9: self.owner_resp(self.CREATOR)}
        held, total, _ = cc.lp_v3_state(self.fake_rpc(mint_logs=[mint], receipts=rec, positions=pos, owners=own), self.POOL, 0, 1)
        self.assertEqual(dict(held), {self.CREATOR: 4000})
        self.assertEqual(total, 4000)

    def ramses_nft_mint(self, tx, token_id, liq):
        return {"address": self.POOL, "transactionHash": tx,
                "topics": [self.MINT_RAMSES, self.topic(self.MANAGER), "0x" + "0" * 63 + "1", "0x" + "0" * 63 + "2"],
                "data": "0x" + self.word(1) + self.word(token_id) + self.word(liq) + self.word(2) + self.word(3)}

    def test_ramses_mint_with_a_uniswap_layout_manager_reads_liquidity_at_word_7(self):
        tx = "0x" + "1f" * 32
        negative_tick = "f" * 64
        pos = {9: "0x" + self.word(0) * 5 + negative_tick + self.word(0) + self.word(4000) + self.word(0) * 4}
        held, total, _ = cc.lp_v3_state(self.fake_rpc(mint_logs=[self.ramses_nft_mint(tx, 9, 4000)],
                                                      receipts={tx: {"logs": [self.increase_log(9)]}}, positions=pos,
                                                      owners={9: self.owner_resp(self.CREATOR)}), self.POOL, 0, 1)
        self.assertEqual(dict(held), {self.CREATOR: 4000})
        self.assertEqual(total, 4000)

    def test_positions_reply_of_an_unknown_length_is_not_read(self):
        tx = "0x" + "2f" * 32
        pos = {9: "0x" + self.word(0) * 7 + self.word(4000) + self.word(0) * 3}
        held, total, _ = cc.lp_v3_state(self.fake_rpc(mint_logs=[self.mint_v3(tx, self.MANAGER, 4000)],
                                                      receipts={tx: {"logs": [self.increase_log(9)]}}, positions=pos,
                                                      owners={9: self.owner_resp(self.CREATOR)}), self.POOL, 0, 1)
        self.assertEqual((dict(held), total), ({}, 0))

    def test_positions_replies_of_an_unknown_layout_are_a_note(self):
        tx = "0x" + "3f" * 32
        replies = {10: "0x" + self.word(0) * 5 + self.word(4000) + self.word(0) * 4,
                   11: "0x" + self.word(0) * 7 + self.word(4000) + self.word(0) * 3,
                   12: self.positions_resp(4000)}
        for words, reply in replies.items():
            with self.subTest(words=words):
                rpc = self.fake_rpc(mint_logs=[self.mint_v3(tx, self.MANAGER, 4000)],
                                    receipts={tx: {"logs": [self.increase_log(9)]}}, positions={9: reply},
                                    owners={9: self.owner_resp(self.LOCKER)}, codes={self.LOCKER: "0x6080604052"})
                _flags, notes = cc.lp_control(rpc, {self.POOL}, self.CREATOR, 0, 1)
                unread = [n for n in notes if "couldn't be read" in n]
                if words == 11:
                    self.assertEqual(unread, [f"1 liquidity position in pool {self.POOL} couldn't be read (unknown "
                                              "position-manager layout), so LP control may be understated."])
                else:
                    self.assertEqual(unread, [])

    def test_v3_burned_nft_position_is_skipped(self):
        tx = "0x" + "d" * 64
        mints = [self.mint_v3(tx, self.MANAGER, 1000), self.mint_v3(tx, self.MANAGER, 2000, tick_lo="0x" + "0" * 63 + "3", tick_hi="0x" + "0" * 63 + "4")]
        rec = {tx: {"logs": [self.increase_log(7), self.increase_log(8)]}}
        pos = {7: self.positions_resp(1000), 8: None}
        own = {7: self.owner_resp(self.CREATOR)}
        held, total, burned = cc.lp_v3_state(self.fake_rpc(mint_logs=mints, receipts=rec, positions=pos, owners=own), self.POOL, 0, 1)
        self.assertEqual(held[self.CREATOR], 1000)
        self.assertEqual(total, 1000)
        self.assertEqual(burned, 0.0)

    def test_liquidity_pull_flag_requires_one_wallet_over_half(self):
        w1 = "0x1111111111111111111111111111111111111111"
        w2 = "0x2222222222222222222222222222222222222222"
        w3 = "0x3333333333333333333333333333333333333333"

        class FakeRpc:
            def batch(self, calls, deadline=None):
                return ["0x"] * len(calls)

        flags, _ = cc.lp_findings(FakeRpc(), self.POOL, self.CREATOR, {w1: 34, w2: 33, w3: 33}, 100, 0.0, "v2")
        self.assertEqual(flags, [])


class DustPools(unittest.TestCase):
    def test_checks_only_run_on_pools_over_min_liquidity(self):
        p_low = "0x" + "1" * 40
        p_hi = "0x" + "2" * 40
        v4_low = "0x" + "a" * 64
        v4_hi = "0x" + "b" * 64
        called = {}
        saved = cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager

        class FakeRpc:
            def batch(self, calls, deadline=None):
                return []

        def lp_control(rpc, pools, creator, frm, to):
            called["lp"] = set(pools)
            return [], []

        def pulls(rpc, pools, token, creator, frm, to, start):
            called["pulls"] = set(pools)
            return []

        def v4(rpc, token, ids, creator, frm, to, start, manager=None, ids_control=None, pool_liquidity=None):
            called["v4"] = set(ids)
            called["v4_ctrl"] = set(ids_control or [])
            return [], []

        cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager = lp_control, pulls, v4, (lambda c, a: None), (lambda *a: None)
        try:
            r = {"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {},
                 "market": {"first_pair_ts": 1, "pairs": [p_low, p_hi], "pairs_any": [p_low, p_hi, v4_low, v4_hi],
                            "pair_liquidity": {p_low: 261.0, p_hi: 87000.0, v4_low: 261.0, v4_hi: 87000.0}}}
            cc.finish(r, FakeRpc(), r["address"], 1, 1, 0, 10, 20, [])
        finally:
            cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager = saved
        self.assertEqual(called["lp"], {p_hi})
        self.assertEqual(called["pulls"], {p_low, p_hi})
        self.assertEqual(called["v4"], {v4_low, v4_hi})
        self.assertEqual(called["v4_ctrl"], {v4_hi})

    def test_pull_checks_run_on_all_pools_even_dust(self):
        p_low = "0x" + "1" * 40
        p_hi = "0x" + "2" * 40
        v4_low = "0x" + "a" * 64
        v4_hi = "0x" + "b" * 64
        called = {}
        saved = cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager

        class FakeRpc:
            def batch(self, calls, deadline=None):
                return []

        def lp_control(rpc, pools, creator, frm, to):
            called["lp"] = set(pools)
            return ([], [])

        def pulls(rpc, pools, token, creator, frm, to, start):
            called["pulls"] = set(pools)
            return ["Liquidity pulled: creator on low pool"]

        def v4(rpc, token, ids, creator, frm, to, start, manager=None, ids_control=None, pool_liquidity=None):
            called["v4_ids"] = set(ids)
            called["v4_ctrl"] = set(ids_control or [])
            return ([], [])

        cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager = lp_control, pulls, v4, (lambda c, a: None), (lambda *a: "0xpoolmgr")
        try:
            r = {"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {},
                 "market": {"first_pair_ts": 1, "pairs": [p_low, p_hi], "pairs_any": [p_low, p_hi, v4_low, v4_hi],
                            "pair_liquidity": {p_low: 3.0, p_hi: 87000.0, v4_low: 261.0, v4_hi: 87000.0}}}
            out = cc.finish(r, FakeRpc(), r["address"], 1, 1, 0, 10, 20, [])
        finally:
            cc.lp_control, cc.liquidity_pulls, cc.lp_control_v4, cc.gt_holders, cc.v4_manager = saved
        self.assertEqual(called["lp"], {p_hi})
        self.assertEqual(called["pulls"], {p_low, p_hi})
        self.assertEqual(called["v4_ids"], {v4_low, v4_hi})
        self.assertEqual(called["v4_ctrl"], {v4_hi})
        self.assertTrue(any("Liquidity pulled" in x for x in out["flags"]), out["flags"])


class BundleTiming(unittest.TestCase):
    def test_seer_shape_flags_likely_bundle(self):
        buys = {}
        for i, pct in enumerate((4.93, 4.97, 5.02, 4.96, 5.01, 4.99, 4.95, 5.0, 4.98, 4.94)):
            w = "0x" + hex(i + 1)[2:].rjust(40, "0")
            buys[w] = (pct, 100.0 + i * 0.093)
        flags = cc.bundle_flags(100.0, buys, 100.0)
        self.assertTrue(any("Likely bundle" in f and "10 wallets" in f for f in flags), flags)

    def test_large_early_take_without_bundle_gets_3m_flag(self):
        vals = (1, 2, 3, 4, 5, 6, 2, 4, 3, 5)  # 35%
        buys = {}
        for i, pct in enumerate(vals):
            w = "0x" + hex(i + 1)[2:].rjust(40, "0")
            buys[w] = (pct, 100.0 + i * 12.0)
        flags = cc.bundle_flags(100.0, buys, 100.0)
        self.assertFalse(any("Likely bundle" in f for f in flags), flags)
        self.assertTrue(any("first 108 s of trading" in f and "35.0%" in f for f in flags), flags)

    def test_small_early_buyers_have_no_timing_flag(self):
        buys = {"0x" + "1" * 40: (2.0, 101.0), "0x" + "2" * 40: (3.0, 102.0), "0x" + "3" * 40: (4.0, 103.0)}
        self.assertEqual(cc.bundle_flags(100.0, buys, 100.0), [])

    def test_bundle_wallets_sold_into_pools_note(self):
        pool = "0x8366a39cc670b4001a1121b8f6a443a643e40951"
        ws = ["0x" + hex(i + 1)[2:].rjust(40, "0") for i in range(10)]
        logs = []
        for w in ws:
            logs.append({"topics": [cc.TRANSFER, "0x" + "0" * 24 + cc.ZERO[2:], "0x" + "0" * 24 + w[2:]], "data": hex(5)})
            logs.append({"topics": [cc.TRANSFER, "0x" + "0" * 24 + w[2:], "0x" + "0" * 24 + pool[2:]], "data": hex(5)})
        note = cc.wallet_flow_note(None, "0x" + "ab" * 20, ws, 100.0, 1, True, logs, cc.replay(logs), {pool})
        self.assertIn("hold 0.0% now", note)
        self.assertIn("sold 50.0% into the pools", note)

    def test_bundle_text_and_flow_note_join_without_dot_semicolon(self):
        saved = cc.lp_control, cc.lp_control_v4, cc.liquidity_pulls, cc.gt_holders, cc.v4_manager

        class FakeRpc:
            def batch(self, calls, deadline=None):
                return ["0x0"] * len(calls)

        cc.lp_control = lambda *a, **k: ([], [])
        cc.lp_control_v4 = lambda *a, **k: ([], [])
        cc.liquidity_pulls = lambda *a, **k: []
        cc.gt_holders = lambda *a, **k: None
        cc.v4_manager = lambda *a, **k: None
        try:
            r = {"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {},
                 "market": {"first_pair_ts": 1, "pairs": [], "pairs_any": [], "pair_liquidity": {}},
                 "bundles": [{"wallets": ["0x" + "1" * 40],
                              "text": "Likely bundle: 10 wallets bought 50.0% of supply within 0.93 s of trading opening, in near-identical sizes (~5.0% each)."}]}
            out = cc.finish(r, FakeRpc(), r["address"], 1, 1, 0, None, 20)
        finally:
            cc.lp_control, cc.lp_control_v4, cc.liquidity_pulls, cc.gt_holders, cc.v4_manager = saved
        msg = next(x for x in out["flags"] if x.startswith("Likely bundle:"))
        self.assertIn("(~5.0% each); they hold", msg)
        self.assertNotIn(".;", msg)

    def test_bundle_wallets_moved_to_one_wallet_note(self):
        recv = "0x9999999999999999999999999999999999999999"
        ws = ["0x" + hex(i + 1)[2:].rjust(40, "0") for i in range(10)]
        logs = []
        for w in ws:
            logs.append({"topics": [cc.TRANSFER, "0x" + "0" * 24 + cc.ZERO[2:], "0x" + "0" * 24 + w[2:]], "data": hex(5)})
            logs.append({"topics": [cc.TRANSFER, "0x" + "0" * 24 + w[2:], "0x" + "0" * 24 + recv[2:]], "data": hex(4)})

        class FakeRpc:
            def batch(self, calls, deadline=None):
                return ["0x"] * len(calls)

        note = cc.wallet_flow_note(FakeRpc(), "0x" + "ab" * 20, ws, 100.0, 1, True, logs, cc.replay(logs), set())
        self.assertIn("hold 10.0% now", note)
        self.assertIn("40.0% moved to " + recv, note)
        self.assertIn("a plain wallet", note)
        self.assertIn("holds 40.0% now", note)


class HolderKinds(unittest.TestCase):
    def test_v4_pool_manager_is_labeled_pool_in_top_holders(self):
        token = "0x" + "ab" * 20
        mgr = "0x8366a39cc670b4001a1121b8f6a443a643e40951"
        pool_id = "0x" + "4" * 64
        saved = cc.lp_control, cc.lp_control_v4, cc.liquidity_pulls, cc.gt_holders

        def t(frm, to, amt, txh):
            return {"transactionHash": txh,
                    "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]], "data": hex(amt)}

        holder_logs = [t(cc.ZERO, mgr, 9926, "0x1"), t(cc.ZERO, "0x" + "1" * 40, 90000, "0x2")]
        token_logs = [dict(t("0x" + "2" * 40, "0x" + "3" * 40, 1, "0xaaa"), blockNumber="0x10", transactionIndex="0x0", logIndex="0x0")]

        class FakeRpc:
            def eth_call(self, to, data):
                if data.startswith("0x70a08231"):
                    return "0x0"
                raise AssertionError((to, data))

            def logs(self, flt, frm, to, cap=None):
                if flt["topics"] == [cc.TRANSFER]:
                    return token_logs, True
                raise AssertionError((flt, frm, to, cap))

            def batch(self, calls, deadline=None):
                out = []
                for m, p in calls:
                    if m == "eth_getCode":
                        out.append("0x6080604052")
                    elif m == "eth_getTransactionReceipt":
                        out.append({"logs": [{"address": mgr, "topics": [cc.SWAP_V4, pool_id]}]})
                    else:
                        raise AssertionError((m, p))
                return out

        cc.lp_control = lambda *a, **k: ([], [])
        cc.lp_control_v4 = lambda *a, **k: ([], [])
        cc.liquidity_pulls = lambda *a, **k: []
        cc.gt_holders = lambda *a, **k: None
        try:
            r = {"address": token, "chain": "robinhood", "notes": [], "market": {"pairs": [], "pairs_any": [pool_id],
                 "pair_liquidity": {pool_id: 87000.0}, "first_pair_ts": 1}, "supply": {}}
            out = cc.finish(r, FakeRpc(), token, 1, 100000, 0, 10, 20, holder_logs)
        finally:
            cc.lp_control, cc.lp_control_v4, cc.liquidity_pulls, cc.gt_holders = saved
        row = next(x for x in out["holders"]["top"] if x["address"] == mgr)
        self.assertEqual(row["kind"], "pool")


class V4Pools(unittest.TestCase):
    TOKEN = "0x24d18d0592180d79b563a49500c2da1480a3967a"
    CREATOR = "0xf5553fa8eb2991e9f003056e536eec629e292b24"
    POOL_ID = "0x41acccd31521fd4113f1a85f051981fdfdafaceb119c2aee91140c1363d0c685"
    POOL_MANAGER = "0x498581ff718922c3f8e6a244956af099b2652b2b"
    POS_MGR = "0x7c5f5a4bbd8fd63184577525326123b519429bdc"
    LOCKER = "0x1111111111111111111111111111111111111111"
    HOOK = "0x2222222222222222222222222222222222222222"
    INITIALIZE = "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
    MODIFY = "0xf208f4912782fd25c7f114ca3723a2d5dd6f3bcc3ac8db5af63baa85f711d5ec"
    SWAP = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"
    HOOK_TOPIC = "0x" + "9" * 64

    def word(self, n):
        return hex(n)[2:].zfill(64)

    def topic(self, addr):
        return "0x" + "0" * 24 + addr[2:].lower()

    def addr_word(self, addr):
        return "0" * 24 + addr[2:].lower()

    def i256(self, n):
        return n if n >= 0 else (1 << 256) + n

    def enc_str(self, s):
        b = s.encode()
        pad = ((len(b) + 31) // 32) * 64
        return "0x" + self.word(32) + self.word(len(b)) + b.hex().ljust(pad, "0")

    def transfer(self, tx):
        return {"address": self.TOKEN, "blockNumber": "0x10", "transactionIndex": "0x0", "logIndex": "0x0",
                "transactionHash": tx, "topics": [cc.TRANSFER, self.topic(self.CREATOR), self.topic(self.LOCKER)], "data": "0x1"}

    def init(self):
        data = "0x" + self.word(3000) + self.word(60) + self.addr_word(self.HOOK) + self.word(1) + self.word(0)
        return {"address": self.POOL_MANAGER, "blockNumber": "0x10", "transactionHash": "0xinit",
                "topics": [self.INITIALIZE, self.POOL_ID, self.topic(self.TOKEN), self.topic(self.LOCKER)], "data": data}

    def mod(self, tx, sender, lo, hi, delta, salt):
        data = "0x" + self.word(lo) + self.word(hi) + self.word(self.i256(delta)) + self.word(salt)
        return {"address": self.POOL_MANAGER, "blockNumber": "0x10", "transactionHash": tx,
                "topics": [self.MODIFY, self.POOL_ID, self.topic(sender)], "data": data}

    def fake_rpc(self, token_logs=None, manager_logs=None, receipts=None, tx_from=None, owners=None, names=None, codes=None):
        t = self
        token_logs = token_logs or []
        manager_logs = manager_logs or []
        receipts = receipts or {}
        tx_from = tx_from or {}
        owners = owners or {}
        names = {k.lower(): v for k, v in (names or {}).items()}
        codes = {k.lower(): v for k, v in (codes or {}).items()}

        class FakeRpc:
            def eth_call(self, to, data):
                to = to.lower()
                if data == "0x06fdde03":
                    if to not in names:
                        raise RuntimeError("execution reverted")
                    return t.enc_str(names[to])
                if data.startswith("0x6352211e"):
                    token_id = int(data[10:], 16)
                    return "0x" + "0" * 24 + owners[token_id][2:].lower()
                raise AssertionError((to, data))

            def block_ts(self, n):
                return 100 if n == 0x10 else 0

            def logs(self, flt, frm, to, cap=None):
                if flt["topics"] == [cc.TRANSFER]:
                    return token_logs, True
                if flt["topics"][0] == [V4Pools.INITIALIZE, V4Pools.MODIFY]:
                    return manager_logs, True
                raise AssertionError((flt, frm, to, cap))

            def batch(self, calls, deadline=None):
                out = []
                for method, params in calls:
                    if method == "eth_getTransactionReceipt":
                        out.append(receipts.get(params[0], {"logs": []}))
                    elif method == "eth_getTransactionByHash":
                        out.append(tx_from.get(params[0], {"from": V4Pools.CREATOR}))
                    elif method == "eth_getCode":
                        out.append(codes.get(params[0].lower(), "0x6080604052"))
                    elif method == "eth_call":
                        to, data = params[0]["to"].lower(), params[0]["data"]
                        if data == "0x06fdde03":
                            if to not in names:
                                raise RuntimeError("execution reverted")
                            out.append(t.enc_str(names[to]))
                        elif data.startswith("0x6352211e"):
                            token_id = int(data[10:], 16)
                            out.append("0x" + "0" * 24 + owners[token_id][2:].lower())
                        else:
                            raise AssertionError((method, params))
                    else:
                        raise AssertionError((method, params))
                return out

        return FakeRpc()

    def test_v4_contract_sender_gets_contract_and_hook_notes(self):
        tx = "0x" + "a" * 64
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        mods = [self.mod("0xmod", self.LOCKER, 1, 2, 1000, 1)]
        flags, notes = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=[self.init()] + mods, receipts=receipts),
                                        self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100)
        self.assertEqual(flags, [])
        self.assertTrue(any("may be a launchpad" in n and self.LOCKER in n for n in notes), notes)
        self.assertTrue(any("uses hook contract" in n and self.HOOK in n for n in notes), notes)

    def test_v4_manager_ignores_hook_log_before_real_manager(self):
        tx = "0x" + "e" * 64
        fake_hook = {"address": self.HOOK, "topics": [self.HOOK_TOPIC, self.POOL_ID]}
        real_mgr = {"address": self.POOL_MANAGER, "topics": [self.MODIFY, self.POOL_ID]}
        receipts = {tx: {"logs": [fake_hook, real_mgr]}}
        got = cc.v4_manager(self.fake_rpc(token_logs=[self.transfer(tx)], receipts=receipts),
                            self.TOKEN, {self.POOL_ID}, 0, 20)
        self.assertEqual(got, self.POOL_MANAGER)

    def test_v4_creator_owned_position_nft_flags_pullable(self):
        tx = "0x" + "b" * 64
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        mods = [self.mod("0xadd", self.POS_MGR, 1, 2, 5000, 9)]
        names = {self.POS_MGR: "Uniswap v4 Positions NFT"}
        owners = {9: self.CREATOR}
        txs = {"0xadd": {"from": self.CREATOR}}
        flags, notes = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=mods, receipts=receipts,
                                                      names=names, owners=owners, tx_from=txs),
                                        self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100)
        self.assertEqual(len(flags), 1)
        self.assertIn("Liquidity can be pulled", flags[0])
        self.assertIn(self.CREATOR, flags[0])
        self.assertEqual(notes, [])

    def test_v4_creator_removal_flags_liquidity_pull(self):
        tx = "0x" + "c" * 64
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        names = {self.POS_MGR: "Uniswap v4 Positions NFT"}
        owners = {7: self.CREATOR}
        mods = [self.mod("0xadd", self.POS_MGR, 1, 2, 5000, 7), self.mod("0xrm", self.POS_MGR, 1, 2, -5000, 7)]
        txs = {"0xadd": {"from": self.CREATOR}, "0xrm": {"from": self.CREATOR}}
        flags, _ = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=mods, receipts=receipts,
                                                  names=names, owners=owners, tx_from=txs),
                                    self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100)
        self.assertTrue(any("Liquidity pulled" in x and "0xrm" in x for x in flags), flags)

    def test_v4_creator_removal_high_liquidity_is_note_not_flag(self):
        tx = "0x" + "c" * 64
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        names = {self.POS_MGR: "Uniswap v4 Positions NFT"}
        owners = {7: self.CREATOR}
        mods = [self.mod("0xadd", self.POS_MGR, 1, 2, 5000, 7), self.mod("0xrm", self.POS_MGR, 1, 2, -5000, 7)]
        txs = {"0xadd": {"from": self.CREATOR}, "0xrm": {"from": self.CREATOR}}
        flags, notes = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=mods, receipts=receipts,
                                                      names=names, owners=owners, tx_from=txs),
                                        self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100,
                                        pool_liquidity={self.POOL_ID: 28000.0})
        self.assertFalse(any("Liquidity pulled" in x for x in flags), flags)
        self.assertTrue(any("but the pool still shows $28,000" in n for n in notes), notes)

    def test_v4_creator_removal_low_liquidity_stays_flag(self):
        tx = "0x" + "c" * 64
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        names = {self.POS_MGR: "Uniswap v4 Positions NFT"}
        owners = {7: self.CREATOR}
        mods = [self.mod("0xadd", self.POS_MGR, 1, 2, 5000, 7), self.mod("0xrm", self.POS_MGR, 1, 2, -5000, 7)]
        txs = {"0xadd": {"from": self.CREATOR}, "0xrm": {"from": self.CREATOR}}
        flags, notes = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=mods, receipts=receipts,
                                                      names=names, owners=owners, tx_from=txs),
                                        self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100,
                                        pool_liquidity={self.POOL_ID: 3.0})
        self.assertTrue(any("Liquidity pulled" in x for x in flags), flags)
        self.assertFalse(any("but the pool still shows" in n for n in notes), notes)

    def test_v4_rebalance_same_tx_has_no_pull_flag(self):
        tx = "0x" + "f" * 64
        trader = "0x9999999999999999999999999999999999999999"
        receipts = {tx: {"logs": [{"address": self.POOL_MANAGER, "topics": [self.SWAP, self.POOL_ID]}]}}
        mods = [self.mod("0xadd", self.LOCKER, 1, 2, 5000, 1),
                self.mod("0xreb", self.LOCKER, 1, 2, -5000, 1),
                self.mod("0xreb", self.LOCKER, 1, 2, 5000, 1)]
        txs = {"0xadd": {"from": self.CREATOR}, "0xreb": {"from": trader}}
        flags, _ = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer(tx)], manager_logs=mods, receipts=receipts, tx_from=txs),
                                    self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100)
        self.assertFalse(any("Liquidity pulled" in x for x in flags), flags)

    def test_v4_manager_not_found_adds_note(self):
        flags, notes = cc.lp_control_v4(self.fake_rpc(token_logs=[self.transfer("0x" + "d" * 64)], manager_logs=[]),
                                        self.TOKEN, {self.POOL_ID}, self.CREATOR, 0, 20, 100)
        self.assertEqual(flags, [])
        self.assertTrue(any("v4 pools couldn't be checked" in n.lower() for n in notes), notes)

    def test_i256_negative_decoding(self):
        self.assertEqual(cc.i256("0x" + "f" * 64), -1)
        self.assertEqual(cc.i256("0x" + "0" * 63 + "a"), 10)


class KeyHelp(unittest.TestCase):
    def test_failure_names_the_free_keys_and_where(self):
        saved = cc.run

        def throttled(argv):
            raise cc.urllib.error.HTTPError("u", 403, "Forbidden", {}, None)

        cc.run = throttled
        try:
            with self.assertRaises(SystemExit) as e:
                cc.main(["0x" + "ab" * 20])
        finally:
            cc.run = saved
        self.assertIn("allnodes.com/publicnode", str(e.exception))
        self.assertIn("helius.dev", str(e.exception))


class BadInput(unittest.TestCase):
    def exits(self, argv):
        saved = cc.check
        cc.check = lambda *a: self.fail("check() must not run on bad input")
        try:
            with self.assertRaises(SystemExit) as e:
                cc.main(argv)
        finally:
            cc.check = saved
        return str(e.exception)

    def test_free_text_is_refused_before_any_request(self):
        self.assertIn("isn't a token address", self.exits(["check this coin"]))
        self.assertIn("isn't a token address", self.exits(["0x1234; rm -rf ~"]))

    def test_chain_flag_needs_a_known_value(self):
        self.assertIn("--chain needs a value", self.exits(["0x" + "ab" * 20, "--chain"]))
        self.assertIn("Unknown chain 'polygon'", self.exits(["0x" + "ab" * 20, "--chain", "polygon"]))

    def test_address_and_chain_must_agree(self):
        self.assertIn("EVM address", self.exits(["0x" + "ab" * 20, "--chain", "solana"]))
        self.assertIn("looks like a Solana address", self.exits(["DDmGnuvroxVrb7CSyjYcezFU8gnAfhKasg4ZZezmpump", "--chain", "base"]))

    def test_unexpected_data_is_one_line_not_a_traceback(self):
        saved = cc.run

        def broken(argv):
            raise TypeError("'NoneType' object is not subscriptable")

        cc.run = broken
        try:
            with self.assertRaises(SystemExit) as e:
                cc.main(["0x" + "ab" * 20])
            with self.assertRaises(TypeError):
                cc.main(["0x" + "ab" * 20, "--debug"])
        finally:
            cc.run = saved
        self.assertIn("Nothing was found either way", str(e.exception))

    def test_rejected_key_is_not_called_rate_limiting_and_is_not_echoed(self):
        saved = cc.run

        def rejected(argv):
            raise cc.urllib.error.HTTPError("https://mainnet.helius-rpc.com/?api-key=SECRETKEY", 401, "Unauthorized", {}, None)

        cc.run = rejected
        try:
            with self.assertRaises(SystemExit) as e:
                cc.main(["DDmGnuvroxVrb7CSyjYcezFU8gnAfhKasg4ZZezmpump"])
        finally:
            cc.run = saved
        self.assertIn("rejected the request (HTTP 401)", str(e.exception))
        self.assertNotIn("SECRETKEY", str(e.exception))
        self.assertNotIn("rate limiting", str(e.exception))


class NetworkRetries(unittest.TestCase):
    def test_errors_while_reading_the_body_are_retried(self):
        import socket

        class Reply:
            def __init__(self, err):
                self.err = err

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                if self.err:
                    raise self.err
                return b'{"ok": 1}'

        queue = [socket.timeout("timed out"), ConnectionResetError(104, "reset"), cc.http.client.IncompleteRead(b""), None]
        saved, saved_sleep = cc.urllib.request.urlopen, cc.time.sleep
        cc.urllib.request.urlopen = lambda *a, **k: Reply(queue.pop(0))
        cc.time.sleep = lambda s: None
        try:
            self.assertEqual(cc.http_json("https://example.invalid/"), {"ok": 1})
        finally:
            cc.urllib.request.urlopen, cc.time.sleep = saved, saved_sleep
        self.assertEqual(queue, [])


class MarketData(unittest.TestCase):
    TOKEN = "0x" + "ab" * 20
    V4 = "0x" + "cd" * 32

    def market(self, pairs):
        saved = cc.http_json
        cc.http_json = lambda url, body=None, tries=7, **kw: {"pairs": pairs}
        try:
            return cc.market(self.TOKEN, "base")[1]
        finally:
            cc.http_json = saved

    def pair(self, address, liquidity, base=None, price="1"):
        p = {"chainId": "base", "pairAddress": address, "baseToken": {"address": self.TOKEN, "symbol": "T"},
             "priceUsd": price, "fdv": 1000, "pairCreatedAt": 1794375412000}
        if liquidity is not None:
            p["liquidity"] = {"usd": liquidity}
            if base is not None:
                p["liquidity"]["base"] = base
        return p

    def test_real_money_leaves_out_the_coins_own_tokens(self):
        # one token priced like one WETH: 299.2364 tokens and 2.9997 WETH list as ~$546K, but only ~$5.4K is real money
        pool = "0x" + "22" * 20
        m = self.market([self.pair(pool, 545838.4, base=299.2364, price="1806")])
        self.assertAlmostEqual(m["liquidity"], 545838.4)
        self.assertAlmostEqual(m["real_liquidity"], 5417.2, delta=1)
        self.assertAlmostEqual(m["pair_real_liquidity"][pool], 5417.2, delta=1)
        self.assertGreater(m["coin_side_share"], 0.98)
        flag, cant = cc.holder_patterns.coin_side_flag(m)
        self.assertEqual(flag, "The pool is mostly this coin's own tokens; real money in it is about $5,417.")
        self.assertIsNone(cant)

    def test_normal_pool_is_unchanged_except_the_real_money_fields(self):
        pool = "0x" + "33" * 20
        m = self.market([self.pair(pool, 2000.0, base=1000.0)])
        self.assertEqual((m["liquidity"], m["pair_liquidity"], m["pairs"], m["price"], m["dex_fdv"]),
                         (2000.0, {pool: 2000.0}, [pool], 1.0, 1000))
        self.assertEqual((m["real_liquidity"], m["pair_real_liquidity"], m["coin_side_share"]), (1000.0, {pool: 1000.0}, 0.5))
        self.assertEqual(cc.holder_patterns.coin_side_flag(m), (None, None))

    def test_missing_coin_side_figure_is_not_checked_not_guessed(self):
        pool = "0x" + "44" * 20
        m = self.market([self.pair(pool, 545838.4, price="1806")])
        self.assertIsNone(m["real_liquidity"])
        self.assertIsNone(m["coin_side_share"])
        self.assertEqual(m["pair_real_liquidity"], {})
        flag, cant = cc.holder_patterns.coin_side_flag(m)
        self.assertIsNone(flag)
        self.assertEqual(cant, "How much of the main pool is real money wasn't checked: DexScreener gave no figure for "
                               "the coin's own side of it.")

    def test_missing_liquidity_figure_is_unknown_not_zero(self):
        m = self.market([self.pair(self.V4, None)])
        self.assertIsNone(m["liquidity"])
        self.assertNotIn(self.V4, m["pair_liquidity"])
        self.assertIn("liquidity unknown", cc.fmt({"symbol": "T", "chain": "base", "address": self.TOKEN, "market": m,
                                                  "supply": {"total": 1.0, "burned": 0.0}, "flags": [], "holders": {},
                                                  "notes": [], "cant_check": []}))

    def test_known_liquidity_is_summed(self):
        m = self.market([self.pair(self.V4, 500.0), self.pair("0x" + "11" * 20, 2500.0)])
        self.assertEqual(m["liquidity"], 3000.0)
        self.assertEqual(m["first_pair_ts"], 1794375412)

    def test_solana_pool_addresses_keep_their_case(self):
        mint, pool = "DDmGnuvroxVrb7CSyjYcezFU8gnAfhKasg4ZZezmpump", "CJyaPwhfcRHL57Nrmr4yTV2egpWoGx9ZeKQjScDfi3Hd"
        saved = cc.http_json
        cc.http_json = lambda url, body=None, tries=7, **kw: {"pairs": [{
            "chainId": "solana", "pairAddress": pool, "baseToken": {"address": mint, "symbol": "T"}, "priceUsd": "1"}]}
        try:
            m = cc.market(mint, "solana")[1]
        finally:
            cc.http_json = saved
        self.assertEqual(m["pairs_any"], [pool])


class HolderPatternHookErrors(unittest.TestCase):
    def test_finish_reports_allowed_holder_pattern_error_class(self):
        saved = cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders

        class FakeRpc:
            pass

        cc.holder_patterns.evm_holder_pattern_flags = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rpc limit"))
        cc.gt_holders = lambda chain, addr: None
        try:
            out = cc.finish({"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {}, "market": {}},
                            FakeRpc(), "0x" + "ab" * 20, 1, 1, 0, None, 1)
        finally:
            cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders = saved
        line = next(c for c in out["cant_check"] if c.startswith("Wallet-farm and fake-volume"))
        self.assertEqual(
            line,
            "Wallet-farm and fake-volume checks couldn't complete on this RPC (RuntimeError); "
            "set PUBLICNODE_TOKEN (free at allnodes.com/publicnode).",
        )

    def test_finish_reports_non_publicnode_holder_pattern_error_with_rpc_env(self):
        class FakeRpc:
            pass

        for chain, rpc_env in (("robinhood", "RPC_ROBINHOOD"), ("elysium", "RPC_ELYSIUM")):
            with self.subTest(chain=chain), mock.patch.object(
                    cc.holder_patterns, "evm_holder_pattern_flags", side_effect=RuntimeError("rpc limit")), \
                    mock.patch.object(cc, "gt_holders", return_value=None):
                out = cc.finish(
                    {"address": "0x" + "ab" * 20, "chain": chain, "notes": [], "supply": {}, "market": {}},
                    FakeRpc(), "0x" + "ab" * 20, 1, 1, 0, None, 1,
                )

            line = next(c for c in out["cant_check"] if c.startswith("Wallet-farm and fake-volume"))
            self.assertEqual(
                line,
                "Wallet-farm and fake-volume checks couldn't complete on this RPC (RuntimeError); "
                f"set {rpc_env} to a keyed archive RPC.",
            )

    def test_holder_replay_advice_matches_main_on_base(self):
        self.assertEqual(
            cc.holder_replay_advice("base"),
            "Set PUBLICNODE_TOKEN (free at allnodes.com/publicnode) for deeper history on supported EVM chains.",
        )

    def test_holder_replay_advice_names_elysium_rpc(self):
        self.assertEqual(
            cc.holder_replay_advice("elysium"),
            "Set RPC_ELYSIUM to a keyed archive RPC for deeper history on this chain.",
        )

    def test_finish_does_not_swallow_unexpected_holder_pattern_error_type(self):
        saved = cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders

        class FakeRpc:
            pass

        cc.holder_patterns.evm_holder_pattern_flags = lambda *a, **k: (_ for _ in ()).throw(ValueError("bad"))
        cc.gt_holders = lambda chain, addr: None
        try:
            with self.assertRaises(ValueError):
                cc.finish({"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {}, "market": {}},
                          FakeRpc(), "0x" + "ab" * 20, 1, 1, 0, None, 1)
        finally:
            cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders = saved

    def test_finish_words_contract_trap_rpc_error_plainly(self):
        import contract_traps
        saved = cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders, contract_traps.check_contract_traps

        class FakeRpc:
            pass

        cc.holder_patterns.evm_holder_pattern_flags = lambda *a, **k: ([], [])
        cc.gt_holders = lambda chain, addr: None
        contract_traps.check_contract_traps = lambda *a, **k: (_ for _ in ()).throw(RuntimeError(
            "eth_call: {'code': -32602, 'message': 'Invalid params', 'data': 'odd number of digits at line 1 column 150'}"))
        try:
            out = cc.finish({"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {}, "market": {}},
                            FakeRpc(), "0x" + "ab" * 20, 1, 1, 0, None, 1)
        finally:
            cc.holder_patterns.evm_holder_pattern_flags, cc.gt_holders, contract_traps.check_contract_traps = saved
        traps = [c for c in out["cant_check"] if c.startswith("Contract trap")]
        self.assertEqual(traps, ["Contract trap checks couldn't finish: this RPC refused one of the calls (RuntimeError)."])


class ReportWording(unittest.TestCase):
    def fdv_flag(self, dex, real):
        r = {"supply": {"real_fdv": real}, "market": {"dex_fdv": dex}, "holders": {}}
        return [f for f in cc.flags(r) if "FDV" in f]

    def test_fdv_gap_is_explained_in_the_right_direction(self):
        self.assertIn("burned", self.fdv_flag(17_500_000, 4_400_000)[0])
        low = self.fdv_flag(4_400_000, 17_500_000)[0]
        self.assertNotIn("burned", low)
        self.assertIn("smaller supply", low)

    def test_creator_network_gets_native_unit_separately_from_nine_decimal_token(self):
        import creator_network

        r = {"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {}, "market": {}}
        with mock.patch.object(creator_network, "add_evm_creator_network") as add_network, \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch("contract_traps.check_contract_traps", return_value={"flags": [], "cant_check": []}):
            cc.finish(r, object(), r["address"], 10**9, 1_000, 0, None, 1)

        self.assertEqual(add_network.call_args.args[5:7], (10**9, 1_000))
        self.assertEqual(add_network.call_args.kwargs["native_unit"], 10**18)

    def test_finish_merges_creator_network_cant_check_notes(self):
        import creator_network

        note = "couldn't check related contracts"
        r = {"address": "0x" + "ab" * 20, "chain": "base", "notes": [], "supply": {}, "market": {}}

        def add_network(module, rpc, report, *args, **kwargs):
            report["creator_network"] = {"cant_check": [note, note]}

        with mock.patch.object(creator_network, "add_evm_creator_network", side_effect=add_network), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch("contract_traps.check_contract_traps", return_value={"flags": [], "cant_check": []}):
            out = cc.finish(r, object(), r["address"], 1, 1, 0, None, 1)

        self.assertEqual(out["cant_check"].count(note), 1)

    def test_solana_check_merges_creator_network_cant_check_notes(self):
        import creator_network
        import solana_check as sc

        note = "couldn't check on Solana: related contracts, funder hops"

        class Rpc:
            url = "test"

            def __init__(self, *args, **kwargs):
                pass

            def call(self, method, params):
                if method == "getAccountInfo":
                    return {"value": {"data": {"parsed": {"info": {"supply": "1", "decimals": 0}}}}}
                if method == "getTokenLargestAccounts":
                    return {"value": []}
                if method == "getMultipleAccounts":
                    return {"value": []}
                raise AssertionError((method, params))

        with mock.patch.object(cc, "Rpc", Rpc), \
                mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(sc, "launch_sigs", return_value=([], False)), \
                mock.patch.object(sc.solana_traps, "mint_trap_findings", return_value=([], [], [])), \
                mock.patch.object(sc.holder_patterns, "solana_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(creator_network, "add_solana_creator_network") as add_network:
            add_network.side_effect = lambda module, call, report: report.update(
                creator_network={"cant_check": [note]}
            )
            out = sc.check_solana(cc, "Mint", None)

        self.assertEqual(out["cant_check"].count(note), 1)


if __name__ == "__main__":
    unittest.main()
