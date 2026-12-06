"""CREATOR_CLUSTER_SELLING: wallets the creator or its funder paid around launch that bought, hold or sold the coin.

Recorded fixtures are Elysium launches read from chain on Dec 6 2026 (ICE, Troy, POCKET, EVERMOR), trimmed to the
creator's and funder's native sends, the funded wallets' kinds, their pool trades and their balances.
"""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import cluster_selling as cs  # noqa: E402
import launch_check as cc  # noqa: E402
import verdict  # noqa: E402
import wallet_history  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
SUPPLY = 10 ** 27
E18 = 10 ** 18


def addr(n):
    return "0x" + f"{n:040x}"


def fixture(name):
    return json.loads((FIX / f"cluster_selling_{name}.json").read_text())


def assess_fixture(name):
    d = fixture(name)
    lo, hi = d["t0_ts"] - cs.WINDOW_BEFORE_S, d["t0_ts"] + cs.WINDOW_AFTER_S
    sent = [{"to": to, "value": int(value), "ts": ts, "block": block} for to, value, ts, block in d["sent"]]
    funded = cs.funded_recipients(sent, lo, hi, set(d["roots"]))
    eoas = {a: b for a, b in funded.items() if d["kinds"].get(a) == "person"}
    trades = cs.TradeStats(set(), d["recent_from_block"])
    trades.rows = {a: list(row) for a, row in d["trades"].items()}
    trades.first_receive = dict(d["first_receive"])
    balances = {a: int(v) for a, v in d["balances"].items()}
    return funded, cs.assess(eoas, trades, balances, d["supply"], set(d["early_buyers"]))


class RecordedLaunches(unittest.TestCase):
    def test_ice_funder_farm_fires(self):
        funded, found = assess_fixture("ice")
        self.assertEqual(len(funded), 114)  # the creator is a root, not a recipient
        self.assertTrue(found["fires"])
        self.assertEqual(found["wallets"], 100)
        self.assertAlmostEqual(found["bought"], 1.5867, places=4)
        self.assertAlmostEqual(found["sold"], 1.3665, places=4)
        self.assertEqual(found["sells"], 6350)
        self.assertEqual(found["one_way"], 35)
        self.assertAlmostEqual(found["held"], 0.1416, places=4)
        self.assertEqual(found["holding"], 32)
        self.assertEqual(found["parked"]["count"], 22)
        self.assertEqual(found["recent"]["sellers"], 1)
        self.assertAlmostEqual(found["net"], 0.2202, places=4)
        self.assertEqual(found["paid_after"], 0)
        text = cs.flag_text(found, last_sell_age_s=15 * 3600, sell_span_s=50 * 3600)
        self.assertEqual(text, "Creator-linked wallets: 100 linked wallets (paid by the creator or its funder before "
                               "they first got the coin) took 22.0% of supply net of their sells and sold 86% of their "
                               "take over 50 h; they hold 14.2% now; 22 of them are parked at 0.53%-0.58% each, just "
                               "under 1%. Last 24 h: 1 wallet sold 0.03% of supply over 1 sell; last sell 15 h ago. "
                               "This looks like one operator spreading supply over many wallets.")
        self.assertEqual(verdict.flag_codes([text])[0]["code"], "CREATOR_CLUSTER_SELLING")

    def test_troy(self):
        _funded, found = assess_fixture("troy")
        self.assertEqual((found["fires"], found["wallets"], found["holding"], found["paid_after"]), (True, 19, 14, 0))
        self.assertAlmostEqual(found["net"], 0.1076, places=4)
        self.assertAlmostEqual(found["held"], 0.0882, places=4)
        self.assertEqual((found["sells"], found["recent"]["sells"]), (776, 50))

    def test_clean_launches_dont_fire(self):
        for name in ("pocket", "evermor"):
            with self.subTest(name=name):
                _funded, found = assess_fixture(name)
                self.assertFalse(found["fires"])
        self.assertEqual(assess_fixture("pocket")[1]["paid_after"], 1)  # the team wallet got its 45% before it was paid


class Rules(unittest.TestCase):
    POOL = addr(0xE1)
    ROOT = addr(0xF1)

    def trades(self, rows):
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for block, frm, to, share in rows:
            t.add(block, frm, to, int(share * SUPPLY))
        return t

    def test_trade_stats_count_buys_sells_and_the_last_day(self):
        w = addr(1)
        t = self.trades([(10, self.POOL, w, 0.02), (20, w, self.POOL, 0.005), (1500, w, self.POOL, 0.001),
                         (1600, w, addr(2), 0.001), (1700, self.POOL, addr(3), 0.01)])
        self.assertEqual(t.rows[w], [1, int(0.02 * SUPPLY), 2, int(0.005 * SUPPLY) + int(0.001 * SUPPLY), 1,
                                     int(0.001 * SUPPLY), 1500])
        self.assertEqual(t.rows[addr(3)][:2], [1, int(0.01 * SUPPLY)])
        self.assertNotIn(addr(2), t.rows)

    def test_funded_recipients_need_the_window_and_a_thousandth_of_a_coin(self):
        sent = [
            {"to": addr(1), "value": E18 // 1000, "ts": 100, "block": 100},  # 0.001: counts
            {"to": addr(2), "value": E18 // 1000 - 1, "ts": 100, "block": 100},  # dust under 0.001
            {"to": addr(3), "value": E18, "ts": 49, "block": 49},               # before the window
            {"to": addr(4), "value": E18, "ts": 301, "block": 301},              # after it
            {"to": self.ROOT, "value": E18, "ts": 100, "block": 100},            # the other root
            {"to": addr(1), "value": E18, "ts": 120, "block": 120},
            {"to": None, "value": E18, "ts": 100, "block": 100},                 # a deployment
        ]
        self.assertEqual(cs.funded_recipients(sent, 50, 300, {self.ROOT}), {addr(1): 100})

    def case(self, n, held_each=0.0, bought_each=0.0, sells=0):
        wallets = [addr(0x100 + i) for i in range(n)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            if bought_each:
                t.add(10, self.POOL, w, int(bought_each * SUPPLY))
            for k in range(sells):
                t.add(900 + k * 50, w, self.POOL, SUPPLY // 10 ** 6)
        balances = {w: int(held_each * SUPPLY) for w in wallets}
        return wallets, cs.assess(dict.fromkeys(wallets, 1), t, balances, SUPPLY, set())

    def test_three_wallets_and_five_percent_fire(self):
        self.assertTrue(self.case(3, held_each=0.017)[1]["fires"])
        self.assertTrue(self.case(3, bought_each=0.017, sells=1)[1]["fires"])  # net 1.7% each

    def test_day_traders_with_big_gross_volume_and_no_holdings_dont_fire(self):
        wallets = [addr(0x400 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            for k in range(20):
                t.add(10 + k, self.POOL, w, int(0.01 * SUPPLY))
                t.add(10 + k, w, self.POOL, int(0.01 * SUPPLY))
        found = cs.assess(dict.fromkeys(wallets, 1), t, {}, SUPPLY, set())
        self.assertEqual(found["wallets"], 3)
        self.assertAlmostEqual(found["bought"], 0.6)
        self.assertEqual((found["net"], found["fires"]), (0.0, False))

    def test_a_wallet_paid_after_it_first_got_the_coin_isnt_linked(self):
        wallets = [addr(0x500 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(50, self.POOL, w, int(0.03 * SUPPLY))
        balances = {w: int(0.03 * SUPPLY) for w in wallets}
        paid = {wallets[0]: 40, wallets[1]: 50, wallets[2]: 60}  # the last one was paid after its buy: a giveaway or wage
        found = cs.assess(paid, t, balances, SUPPLY, set())
        self.assertEqual((found["wallets"], found["paid_after"], found["fires"]), (2, 1, False))

    def test_two_wallets_or_under_five_percent_dont(self):
        self.assertFalse(self.case(2, held_each=0.03)[1]["fires"])
        self.assertFalse(self.case(4, held_each=0.01, bought_each=0.012)[1]["fires"])

    def test_a_funded_wallet_that_never_touched_the_coin_isnt_linked(self):
        wallets, found = self.case(3, held_each=0.03)
        balances = {w: int(0.03 * SUPPLY) for w in wallets}
        balances[wallets[0]] = int(0.000005 * SUPPLY)  # under 0.001%: dust, not a holder
        found = cs.assess(dict.fromkeys(wallets, 1), cs.TradeStats({self.POOL}, 1000), balances, SUPPLY, set())
        self.assertEqual(found["wallets"], 2)
        self.assertFalse(found["fires"])
        found = cs.assess(dict.fromkeys(wallets, 1), cs.TradeStats({self.POOL}, 1000), balances, SUPPLY,
                          {wallets[0]})
        self.assertEqual(found["wallets"], 3)  # a launch buyer counts even after it sold out elsewhere

    def test_one_way_sellers_and_last_day_pace(self):
        _wallets, found = self.case(4, held_each=0.02, bought_each=0.03, sells=10)
        self.assertEqual((found["one_way"], found["sells"]), (4, 40))
        self.assertEqual(found["recent"], {"sellers": 4, "sold": 4 * 8 / 10 ** 6, "sells": 32, "last_block": 1350})

    def test_sub_one_percent_parking_needs_ten_wallets_in_a_tenth_of_a_percent(self):
        def parked(shares):
            wallets = [addr(0x200 + i) for i in range(len(shares))]
            balances = {w: int(s * SUPPLY) for w, s in zip(wallets, shares)}
            return cs.assess(dict.fromkeys(wallets, 1), cs.TradeStats({self.POOL}, 1000), balances, SUPPLY,
                             set())["parked"]

        got = parked([0.0057 + i * 0.00001 for i in range(10)] + [0.002, 0.012])
        self.assertEqual(got["count"], 10)
        self.assertAlmostEqual(got["low"], 0.0057)
        self.assertIsNone(parked([0.0057 + i * 0.00001 for i in range(9)] + [0.0080]))
        self.assertIsNone(parked([0.0101 + i * 0.00001 for i in range(12)]))  # over 1%: shows on holder lists

    def test_flag_text_is_measured_and_soft(self):
        _wallets, found = self.case(4, held_each=0.02, bought_each=0.03, sells=10)
        text = cs.flag_text(found, last_sell_age_s=90, sell_span_s=7200)
        for word in ("rug", "dump"):
            self.assertNotIn(word, text.lower())
        self.assertIn("looks like", text)
        self.assertIn("1 min ago", text)
        self.assertIn("took 12.0% of supply net of their sells and sold 0% of their take over 2 h; they hold 8.0% now",
                      text)
        self.assertIn("one operator spreading supply over several wallets", text)
        primary = verdict.primary_flag([text])
        self.assertEqual((primary["code"], primary["severity"]), ("CREATOR_CLUSTER_SELLING", 3))
        self.assertNotIn("sell", primary["verdict"].split("(")[0])

    def test_held_only_wording_has_no_buy_or_sell_figures(self):
        _wallets, found = self.case(3, held_each=0.02)
        text = cs.flag_text(found)
        self.assertEqual(text, "Creator-linked wallets: 3 linked wallets (paid by the creator or its funder before "
                               "they first got the coin) hold 6.0% of supply now. This looks like one operator "
                               "spreading supply over several wallets.")


class FakeRpc:
    """Creator and funder send native coin to a few wallets; nonces are dense in blocks 100..."""
    batch_size = 20

    def __init__(self, sends, nonces, codes=None, head=10_000, fail=None):
        self.sends = sends  # wallet -> [(block, to, value)]
        self.nonces = nonces
        self.codes = codes or {}
        self.head = head
        self.fail = fail
        self.calls = 0

    def call(self, method, params, deadline=None):
        self.calls += 1
        if self.fail:
            raise self.fail
        if method == "eth_blockNumber":
            return hex(self.head)
        if method == "eth_getCode":
            return self.codes[params[0]] if params[0] in self.codes else "0x"
        if method == "eth_getTransactionCount":
            wallet, tag = params
            rows = self.sends.get(wallet, [])
            if tag == "latest":
                return hex(self.nonces.get(wallet, len(rows)))
            return hex(sum(b <= int(tag, 16) for b, _to, _v in rows))
        if method == "eth_getBlockByNumber":
            block = int(params[0], 16)
            txs = [{"from": w, "to": to, "nonce": hex(n), "value": hex(v), "input": "0x", "hash": "0x" + "ab" * 32}
                   for w, rows in self.sends.items() for n, (b, to, v) in enumerate(rows) if b == block]
            return {"timestamp": hex(block), "transactions": txs}
        raise AssertionError((method, params))

    def batch(self, calls, deadline=None):
        return [self.call(m, p) for m, p in calls]


class Pipeline(unittest.TestCase):
    CREATOR, FUNDER, POOL = addr(0xC0), addr(0xF0), addr(0xE1)
    KIDS = [addr(0x300 + i) for i in range(4)]

    def report(self, funder=None):
        return {"chain": "elysium", "creator": self.CREATOR,
                "creator_funding": {"funder": funder or self.FUNDER},
                "launch": {"block": 5000, "ts": 5000, "block_time_s": 1.0, "early_buyer_wallets": []}}

    def run_stage(self, rpc, r=None, clock=time.monotonic):
        r = r or self.report()
        trades = cs.TradeStats({self.POOL}, recent_from_block=9000)
        balances = {k: int(0.02 * SUPPLY) for k in self.KIDS}
        result = cs.add_evm_cluster_selling(cc, rpc, r, rpc.head, SUPPLY, balances, trades, clock=clock)
        return r, result

    def sends(self, funder_nonce=None):
        rows = [(4000 + i, k, E18 // 200) for i, k in enumerate(self.KIDS)]
        return FakeRpc({self.FUNDER: rows, self.CREATOR: []},
                       {self.FUNDER: funder_nonce or len(rows), self.CREATOR: 0})

    def test_funder_kids_holding_eight_percent_fire(self):
        r, result = self.run_stage(self.sends())
        self.assertEqual(result["funded"], 4)
        self.assertTrue(result["fires"])
        self.assertEqual(sum(f.startswith("Creator-linked wallets:") for f in r["extra_flags"]), 1)
        self.assertEqual(result["cant_check"], [])

    def test_busy_funder_is_never_traced(self):
        for nonce in (cs.MAX_ROOT_NONCE + 1, cc.BUSY_NONCE):
            with self.subTest(nonce=nonce):
                rpc = self.sends(funder_nonce=nonce)
                r, result = self.run_stage(rpc)
                self.assertEqual(result["funded"], 0)
                self.assertFalse(r.get("extra_flags"))
                self.assertIn("funder has sent", " ".join(result["notes"]))

    def test_contract_kids_are_not_linked(self):
        rpc = self.sends()
        rpc.codes = {k: "0x6080" for k in self.KIDS}
        r, result = self.run_stage(rpc)
        self.assertEqual(result["funded"], 0)
        self.assertFalse(r.get("extra_flags"))

    def test_rpc_failure_is_a_cant_check_line_not_a_crash(self):
        r, result = self.run_stage(self.sends().__class__({}, {}, fail=RuntimeError("boom")))
        self.assertFalse(r.get("extra_flags"))
        self.assertTrue(result["cant_check"][0].startswith("Creator-linked wallets: couldn't"))

    def test_deadline_stops_the_trace(self):
        ticks = iter(range(0, 10_000, 1000))
        r, result = self.run_stage(self.sends(), clock=lambda: next(ticks))
        self.assertTrue(result["cant_check"])
        self.assertIn("Creator-linked wallets", result["cant_check"][0])

    def test_no_archive_nonce_history_is_a_cant_check_line(self):
        class PrunedState(RuntimeError):
            pass

        class PrunedRpc(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] != "latest":
                    raise PrunedState("missing trie node")
                return super().call(method, params, deadline)

        base = self.sends()
        r, result = self.run_stage(PrunedRpc(base.sends, base.nonces))
        self.assertFalse(r.get("extra_flags"))
        self.assertIn(f"Creator-linked wallets: {wallet_history.NO_ARCHIVE}", result["cant_check"])
        self.assertEqual(len(result["cant_check"]), len(set(result["cant_check"])))

    def test_unknown_code_is_not_a_person(self):
        rpc = self.sends()
        rpc.codes = {k: None for k in self.KIDS}
        r, result = self.run_stage(rpc)
        self.assertEqual(result["funded"], 0)
        self.assertFalse(r.get("extra_flags"))

    def test_no_replay_is_a_cant_check_line(self):
        r = self.report()
        result = cs.add_evm_cluster_selling(cc, self.sends(), r, 10_000, SUPPLY, None, None)
        self.assertFalse(r.get("extra_flags"))
        self.assertIn("transfer history", result["cant_check"][0])


class WindowedHistory(unittest.TestCase):
    def test_only_nonces_inside_the_block_window_are_fetched(self):
        wallet = addr(0xF0)
        rows = [(b, addr(1), 1) for b in (10, 20, 500, 600, 700, 9000)]
        rpc = FakeRpc({wallet: rows}, {wallet: len(rows)})
        got = wallet_history.evm_sent_transactions(rpc, wallet, head=10_000, cap=500,
                                                   since_block=400, until_block=800)
        self.assertEqual([row["block"] for row in got], [500, 600, 700])
        self.assertEqual([row["nonce"] for row in got], [2, 3, 4])


class Wiring(unittest.TestCase):
    TOKEN, CREATOR, POOL, KID = addr(0xA0), addr(0xC0), addr(0xE1), addr(0x301)

    def log(self, block, frm, to, raw):
        topic = lambda a: "0x" + "0" * 24 + a[2:]
        return {"blockNumber": hex(block), "topics": [cc.TRANSFER, topic(frm), topic(to)], "data": hex(raw),
                "transactionHash": "0x" + f"{block:064x}"}

    def test_transfer_replay_counts_pool_trades(self):
        replay = cc.TransferReplay(1000, self.CREATOR, self.TOKEN, {self.POOL}, 1, 10, 50)
        replay.consume([self.log(5, self.POOL, self.KID, 7), self.log(60, self.KID, self.POOL, 3)])
        self.assertEqual(replay.trades.rows[self.KID], [1, 7, 1, 3, 1, 3, 60])
        self.assertEqual(replay.trades.first_receive[self.KID], 5)

    def test_finish_runs_the_stage_and_reports_its_flag_and_cant_lines(self):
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

        seen = {}

        def stage(cc_, rpc, r, head, supply_raw, balances, trades, clock=None):
            seen.update(funding=r.get("creator_funding"), balances=balances, trades=trades)
            r.setdefault("extra_flags", []).append("Creator-linked wallets: 3 wallets test.")
            r["cluster_selling"] = {"cant_check": ["Creator-linked wallets: couldn't test."],
                                    "linked_wallets": [addr(0x777)]}
            return r["cluster_selling"]

        def funding(local):
            local["creator_funding"] = {"funder": addr(0xF0)}
            return []

        report = {"address": self.TOKEN, "chain": "base", "creator": self.CREATOR, "symbol": "TEST",
                  "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
                  "market": {"pairs": [self.POOL], "pairs_any": [], "pair_liquidity": {}},
                  "notes": [], "extra_flags": [], "supply": {}}
        with mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(cc.holder_patterns, "evm_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(cc, "lp_control", return_value=([], [])), \
                mock.patch.object(cc, "lp_control_v4", return_value=([], [])), \
                mock.patch.object(cc, "liquidity_pulls", return_value=[]), \
                mock.patch.object(cc, "v4_manager", return_value=None), \
                mock.patch.object(contract_traps, "check_contract_traps", return_value={}), \
                mock.patch.object(serial_launcher, "check", return_value=[]), \
                mock.patch.object(creator_network, "add_evm_creator_network",
                                  side_effect=lambda *a, **k: a[2].update(creator_network={"cant_check": []})), \
                mock.patch.object(dump_explainer, "add_evm_dump_explainer",
                                  side_effect=lambda *a, **k: a[2].update(dump_explainer={"cant_check": []})), \
                mock.patch.object(cs, "add_evm_cluster_selling", side_effect=stage):
            router = addr(0xE2)
            logs = [self.log(11, self.POOL, self.KID, 5), self.log(15, self.KID, router, 2),
                    self.log(15, router, self.POOL, 2)]
            result = cc.finish(report, FakeRpc(), self.TOKEN, 1, 100, 0, 10, 20, logs=logs,
                               post_early_stage=funding, trade_sources={self.POOL, router}, recent_from_block=14)
        self.assertEqual(seen["funding"], {"funder": addr(0xF0)})
        self.assertEqual(seen["balances"][self.KID], 3)
        self.assertEqual(seen["trades"].rows[self.KID], [1, 5, 1, 2, 1, 2, 15])  # the router sell credits the user
        self.assertNotIn(router, seen["trades"].rows)
        self.assertIn("Creator-linked wallets: 3 wallets test.", result["flags"])
        self.assertIn("Creator-linked wallets: couldn't test.", result["cant_check"])
        self.assertIn("cluster_selling", result["timings"])
        self.assertEqual(result["cluster_selling"]["linked_wallets"], [addr(0x777)])  # JSON keeps them, like clusters
        shown = cc.fmt({**result, "market": {}, "supply": {"total": 100, "burned": 0},
                        "launch": {**result["launch"], "creator": self.CREATOR}})
        self.assertIn("Creator-linked wallets: 3 wallets test.", shown)
        self.assertNotIn(addr(0x777), shown)
        self.assertEqual(result["flag_codes"][result["flags"].index("Creator-linked wallets: 3 wallets test.")]["code"],
                         "CREATOR_CLUSTER_SELLING")

    def test_check_passes_the_replay_sources_and_recent_block_to_finish(self):
        import inspect
        source = inspect.getsource(cc._check)
        self.assertTrue("trade_sources=trade_sources" in source)
        self.assertTrue("recent_from_block=recent_from_block" in source)


if __name__ == "__main__":
    unittest.main()
