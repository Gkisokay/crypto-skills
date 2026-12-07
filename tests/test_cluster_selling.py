"""CREATOR_CLUSTER_SELLING: wallets the creator or its funder paid around launch that bought, hold or sold the coin.

Recorded fixtures are Elysium launches read from chain on Dec 6 2026 (ICE, Troy, POCKET, EVERMOR), trimmed to the
creator's and funder's native sends, the funded wallets' kinds, their pool trades and their balances.
"""
import gzip
import json
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import cluster_selling as cs  # noqa: E402
import launch_check as cc  # noqa: E402
import solana_cluster_selling as scs  # noqa: E402
import verdict  # noqa: E402
import wallet_history  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
SUPPLY = 10 ** 27
E18 = 10 ** 18
ZERO_ADDR = "0x" + "0" * 40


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
                               "take within 50 h of launch; they hold 14.2% now; 22 of them are parked at 0.53%-0.58% "
                               "each, just under 1%. Last 24 h: 1 wallet sold 0.03% of supply over 1 sell; last sell "
                               "15 h ago. This looks like one operator spreading supply over many wallets.")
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
        self.assertTrue(self.case(3, held_each=0.017, bought_each=0.001)[1]["fires"])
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

    def test_a_sell_through_an_intermediary_is_the_wallets_sell(self):
        hop = addr(0xE9)
        wallets = [addr(0x600 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for i, w in enumerate(wallets):
            t.add(10, self.POOL, w, int(0.02 * SUPPLY), tx=f"0xb{i}")
            t.add(20, w, hop, int(0.02 * SUPPLY), tx=f"0x5{i}")
            t.add(20, hop, self.POOL, int(0.02 * SUPPLY), tx=f"0x5{i}")
        found = cs.assess(dict.fromkeys(wallets, 1), t, {}, SUPPLY, set())
        self.assertEqual(found["wallets"], 3)
        self.assertAlmostEqual(found["sold"], 0.06)
        self.assertEqual((found["net"], found["fires"]), (0.0, False))
        self.assertNotIn(hop, t.rows)

    def test_an_intermediary_sell_is_capped_at_what_the_wallet_sent_in_that_tx(self):
        hop, w = addr(0xE9), addr(0x601)
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        t.add(20, w, hop, 10, tx="0x1")
        t.add(20, hop, self.POOL, 30, tx="0x1")
        t.add(30, w, hop, 5, tx="0x2")
        t.add(31, hop, self.POOL, 5, tx="0x3")
        self.assertEqual(t.rows[w], [0, 0, 1, 10, 0, 0, 20])
        self.assertEqual(t.rows[hop], [0, 0, 2, 25, 0, 0, 31])

    def test_a_zero_amount_transfer_doesnt_set_first_receive(self):
        w = addr(0x602)
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        t.add(5, addr(0xC0), w, 0)
        t.add(10, self.POOL, w, int(0.02 * SUPPLY))
        self.assertEqual(t.first_receive[w], 10)

    def test_a_team_that_only_got_the_coin_directly_and_holds_doesnt_fire(self):
        creator = addr(0xC0)
        wallets = [addr(0x700 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(1300, creator, w, int(0.02 * SUPPLY))  # an hour after the gas at block 100
        balances = {w: int(0.02 * SUPPLY) for w in wallets}
        found = cs.assess(dict.fromkeys(wallets, 100), t, balances, SUPPLY, set())
        self.assertEqual(found["wallets"], 3)
        self.assertEqual(found["held"], 0.0)
        self.assertAlmostEqual(found["held_direct"], 0.06)
        self.assertFalse(found["fires"])

    def test_zero_amount_pool_transfers_dont_make_a_team_market_touching(self):
        creator = addr(0xC0)
        wallets = [addr(0x710 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(1300, creator, w, int(0.02 * SUPPLY))
            t.add(1400, self.POOL, w, 0)  # a skim with no excess, or a spoofed transferFrom(pool, w, 0)
            t.add(1500, w, self.POOL, 0)
        balances = {w: int(0.02 * SUPPLY) for w in wallets}
        found = cs.assess(dict.fromkeys(wallets, 100), t, balances, SUPPLY, set())
        self.assertEqual(found["held"], 0.0)
        self.assertAlmostEqual(found["held_direct"], 0.06)
        self.assertEqual((found["buys"], found["sells"]), (0, 0))
        self.assertFalse(found["fires"])

    def test_dust_left_after_selling_isnt_parked(self):
        sellers = [addr(0xA00 + i) for i in range(12)]
        holders = [addr(0xB00 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in sellers:
            t.add(10, self.POOL, w, int(0.005 * SUPPLY))
            t.add(20, w, self.POOL, int(0.005 * SUPPLY) - 1)
        for w in holders:
            t.add(10, self.POOL, w, int(0.02 * SUPPLY))
        balances = {**{w: 1 for w in sellers}, **{w: int(0.02 * SUPPLY) for w in holders}}
        found = cs.assess(dict.fromkeys(sellers + holders, 1), t, balances, SUPPLY, set())
        self.assertTrue(found["fires"])
        self.assertIsNone(found["parked"])
        self.assertNotIn("parked", cs.flag_text(found))

    def test_three_wallets_must_touch_the_market(self):
        creator = addr(0xC0)
        buyer, team = addr(0xD00), [addr(0xD01), addr(0xD02)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        t.add(10, self.POOL, buyer, int(0.05 * SUPPLY))
        for w in team:
            t.add(1300, creator, w, int(0.001 * SUPPLY))
        balances = {buyer: int(0.05 * SUPPLY), **{w: int(0.001 * SUPPLY) for w in team}}
        found = cs.assess(dict.fromkeys([buyer] + team, 1), t, balances, SUPPLY, set())
        self.assertEqual(found["wallets"], 3)
        self.assertFalse(found["fires"])

    def test_direct_only_holders_arent_counted_as_parked(self):
        creator = addr(0xC0)
        team = [addr(0x900 + i) for i in range(10)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in team:
            t.add(1300, creator, w, int(0.0095 * SUPPLY))
        balances = {w: int(0.0095 * SUPPLY) for w in team}
        found = cs.assess(dict.fromkeys(team, 100), t, balances, SUPPLY, set())
        self.assertIsNone(found["parked"])

    def test_net_take_with_no_sells_isnt_worded_as_net_of_sells(self):
        _wallets, found = self.case(3, held_each=0.02, bought_each=0.02)
        self.assertTrue(found["fires"])
        text = cs.flag_text(found)
        self.assertIn("took 6.0% of supply from the pools; they hold 6.0% now", text)
        self.assertNotIn("net of their sells", text)

    def test_wallets_holding_coin_they_got_directly_are_their_own_clause(self):
        creator, team = addr(0xC0), addr(0x7FF)
        wallets = [addr(0x720 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(10, self.POOL, w, int(0.03 * SUPPLY))
            t.add(20, w, self.POOL, int(0.01 * SUPPLY))
        t.add(1300, creator, team, int(0.10 * SUPPLY))
        balances = {w: int(0.02 * SUPPLY) for w in wallets}
        balances[team] = int(0.10 * SUPPLY)
        found = cs.assess(dict.fromkeys(wallets + [team], 1), t, balances, SUPPLY, set())
        self.assertTrue(found["fires"])
        text = cs.flag_text(found)
        self.assertTrue(text.startswith(f"{cs.LABEL}: 3 linked wallets "), text)
        self.assertIn("took 6.0% of supply net of their sells and sold 33% of their take; they hold 6.0% now; 1 more "
                      "linked wallet holds 10.0% it got directly. ", text)

    def test_selling_more_than_they_bought_is_a_share_of_supply(self):
        wallets = [addr(0x800 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(10, self.POOL, w, int(0.02 * SUPPLY))
            t.add(20, w, self.POOL, int(0.03 * SUPPLY))
        balances = {w: int(0.02 * SUPPLY) for w in wallets}
        found = cs.assess(dict.fromkeys(wallets, 1), t, balances, SUPPLY, set())
        self.assertTrue(found["fires"])
        text = cs.flag_text(found)
        self.assertIn(" sold 9.0% of supply", text)
        self.assertNotIn("of their take", text)

    def test_tiny_sells_of_supply_read_under_a_tenth_of_a_percent(self):
        wallets = [addr(0x900 + i) for i in range(3)]
        t = cs.TradeStats({self.POOL}, recent_from_block=1000)
        for w in wallets:
            t.add(20, w, self.POOL, SUPPLY // 10 ** 6)
        balances = {w: int(0.02 * SUPPLY) for w in wallets}
        found = cs.assess(dict.fromkeys(wallets, 1), t, balances, SUPPLY, set(wallets))
        self.assertTrue(found["fires"])
        self.assertIn(" sold under 0.1% of supply", cs.flag_text(found))

    def test_one_way_sellers_and_last_day_pace(self):
        _wallets, found = self.case(4, held_each=0.02, bought_each=0.03, sells=10)
        self.assertEqual((found["one_way"], found["sells"]), (4, 40))
        self.assertEqual(found["recent"], {"sellers": 4, "sold": 4 * 8 / 10 ** 6, "sells": 32, "last_block": 1350})

    def test_sub_one_percent_parking_needs_ten_wallets_in_a_tenth_of_a_percent(self):
        def parked(shares):
            wallets = [addr(0x200 + i) for i in range(len(shares))]
            balances = {w: int(s * SUPPLY) for w, s in zip(wallets, shares)}
            return cs.assess(dict.fromkeys(wallets, 1), cs.TradeStats({self.POOL}, 1000), balances, SUPPLY,
                             set(wallets))["parked"]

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
        self.assertIn("took 12.0% of supply net of their sells and sold under 1% of their take within 2 h of launch; "
                      "they hold 8.0% now", text)
        self.assertIn("Last 24 h: 4 wallets sold under 0.01% of supply over 32 sells", text)
        self.assertIn("one operator spreading supply over several wallets", text)
        primary = verdict.primary_flag([text])
        self.assertEqual((primary["code"], primary["severity"]), ("CREATOR_CLUSTER_SELLING", 3))
        self.assertNotIn("sell", primary["verdict"].split("(")[0])

    def test_held_only_wording_has_no_buy_or_sell_figures(self):
        _wallets, found = self.case(3, held_each=0.02, bought_each=0.001)
        text = cs.flag_text(found)
        self.assertEqual(text, "Creator-linked wallets: 3 linked wallets (paid by the creator or its funder before "
                               "they first got the coin) hold 6.0% of supply now. This looks like one operator "
                               "spreading supply over several wallets.")

    def test_solana_wording_names_the_wallets_that_paid_the_creator(self):
        _wallets, found = self.case(3, held_each=0.02, bought_each=0.001)
        evm, sol = cs.flag_text(found), cs.flag_text(found, paid_by=scs.PAID_BY)
        self.assertEqual(sol, evm.replace("the creator or its funder", "the creator or a wallet that paid it"))
        self.assertNotEqual(sol, evm)
        for text in (evm, sol):
            self.assertEqual(verdict.flag_codes([text])[0]["code"], "CREATOR_CLUSTER_SELLING")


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
        for k in self.KIDS:
            trades.add(5001, self.POOL, k, int(0.021 * SUPPLY))
            trades.add(9500, k, self.POOL, int(0.001 * SUPPLY))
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

    def test_an_unreadable_liquidity_history_is_a_cant_check_line_and_the_flag_stands(self):
        class NoLogs(FakeRpc):
            def logs(self, flt, frm, to, **_kw):
                raise RuntimeError("logs refused")

        r = self.report()
        r["market"] = {"pairs": [self.POOL], "pairs_any": []}
        trades = cs.TradeStats({self.POOL}, recent_from_block=9000)
        for i, k in enumerate(self.KIDS):
            trades.add(5001, self.POOL, k, int(0.021 * SUPPLY), "0x" + f"{i:064x}")
        rpc = self.sends()
        rpc.__class__ = NoLogs
        result = cs.add_evm_cluster_selling(cc, rpc, r, rpc.head, SUPPLY, {k: int(0.02 * SUPPLY) for k in self.KIDS},
                                            trades)
        self.assertIn(cs.NO_LP, result["cant_check"])
        self.assertTrue(result["fires"])

    def test_the_liquidity_scan_has_its_own_budget_and_never_cuts_the_send_history(self):
        class ChargedLogs(FakeRpc):
            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None, **_kw):
                charge(1)
                return [], True

        r = self.report()
        r["market"] = {"pairs": [self.POOL], "pairs_any": []}
        trades = cs.TradeStats({self.POOL}, recent_from_block=9000)
        for i, k in enumerate(self.KIDS):
            trades.add(5001, self.POOL, k, int(0.021 * SUPPLY), "0x" + f"{i:064x}")
        rpc = self.sends()
        rpc.__class__ = ChargedLogs
        with mock.patch.object(cs, "LP_CALL_CAP", 0):
            result = cs.add_evm_cluster_selling(cc, rpc, r, rpc.head, SUPPLY,
                                                {k: int(0.02 * SUPPLY) for k in self.KIDS}, trades)
        self.assertIn(cs.NO_LP_BUDGET, result["cant_check"])
        self.assertFalse(result["capped"])
        self.assertFalse(any("cut short" in line for line in result["cant_check"]))
        self.assertTrue(result["fires"])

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
        self.assertEqual(result["cant_check"],
                         ["Creator-linked wallets: couldn't finish the creator/funder trace (time or call budget ran "
                          "out)."])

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
        self.assertIn("Creator-linked wallets: couldn't read 4 paid wallets, so they were skipped.",
                      result["cant_check"])

    def test_unknown_nonce_of_a_paid_wallet_is_unknown_not_zero(self):
        kids = set(self.KIDS)

        class NoNonce(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[0] in kids:
                    return None
                return super().call(method, params, deadline)

        base = self.sends()
        r, result = self.run_stage(NoNonce(base.sends, base.nonces))
        self.assertEqual(result["funded"], 0)
        self.assertFalse(r.get("extra_flags"))
        self.assertIn("Creator-linked wallets: couldn't read 4 paid wallets, so they were skipped.",
                      result["cant_check"])

    def test_unreadable_root_code_or_nonce_is_a_cant_check_line(self):
        rpc = self.sends()
        rpc.codes = {self.CREATOR: None}
        r, result = self.run_stage(rpc)
        self.assertTrue(result["fires"])
        self.assertIn("Creator-linked wallets: couldn't read the creator's code, so its sends weren't traced.",
                      result["cant_check"])
        funder = self.FUNDER

        class NoNonce(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params == [funder, "latest"]:
                    return None
                return super().call(method, params, deadline)

        base = self.sends()
        r, result = self.run_stage(NoNonce(base.sends, base.nonces))
        self.assertEqual(result["funded"], 0)
        self.assertIn("Creator-linked wallets: couldn't read the funder's transaction count, so its sends weren't "
                      "traced.", result["cant_check"])

    def test_no_traceable_root_is_a_cant_check_line(self):
        rpc = self.sends()
        rpc.codes = {self.CREATOR: "0x6080", self.FUNDER: "0x6080"}
        r, result = self.run_stage(rpc)
        self.assertFalse(r.get("extra_flags"))
        self.assertIn(cs.NO_ROOT, result["cant_check"])

    def test_an_unknown_funder_is_a_note_that_only_the_creator_was_traced(self):
        r = self.report()
        r["creator_funding"] = {}
        _r, result = self.run_stage(self.sends(), r=r)
        self.assertIn("Creator-linked wallets: the creator's funder is unknown, so only the creator was traced.",
                      result["notes"])

    def test_a_late_timeout_on_the_sell_times_keeps_the_flag(self):
        class LateTimeout(FakeRpc):
            def batch(self, calls, deadline=None):
                if ("eth_getBlockByNumber", [hex(self.head), False]) in calls:
                    raise TimeoutError("creator-network deadline reached")
                return super().batch(calls, deadline)

        base = self.sends()
        r, result = self.run_stage(LateTimeout(base.sends, base.nonces))
        self.assertTrue(result["fires"])
        flag = [f for f in r["extra_flags"] if f.startswith("Creator-linked wallets:")]
        self.assertEqual(len(flag), 1)
        self.assertNotIn(" ago", flag[0])
        self.assertNotIn("of launch", flag[0])
        self.assertFalse([line for line in result["cant_check"] if "couldn't finish" in line])

    def test_an_odd_sell_time_row_keeps_the_flag(self):
        for name, row in (("hex prefix only", {"timestamp": "0x"}), ("not a dict", ["0x10"])):
            class OddRow(FakeRpc):
                def call(self, method, params, deadline=None):
                    if method == "eth_getBlockByNumber" and params == [hex(9500), False]:
                        return row
                    return super().call(method, params, deadline)

            with self.subTest(name):
                base = self.sends()
                r, result = self.run_stage(OddRow(base.sends, base.nonces))
                self.assertTrue(result["fires"])
                flag = [f for f in r.get("extra_flags") or [] if f.startswith("Creator-linked wallets:")]
                self.assertEqual(len(flag), 1)
                self.assertNotIn("of launch", flag[0])
                self.assertNotIn(" ago", flag[0])
                self.assertFalse([line for line in result["cant_check"] if "couldn't finish" in line])

    def test_a_null_windowed_nonce_is_a_cant_check_line(self):
        class NullNonce(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] != "latest":
                    return None
                return super().call(method, params, deadline)

        base = self.sends()
        r, result = self.run_stage(NullNonce(base.sends, base.nonces))
        self.assertFalse(r.get("extra_flags"))
        self.assertIn("Creator-linked wallets: couldn't check: nonce history read failed: no transaction count "
                      "returned", result["cant_check"])

    def test_a_cut_address_in_a_long_rpc_error_is_redacted(self):
        cut = "y" * 130 + " 0x" + "ab" * 20

        class Reverts(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] != "latest":
                    raise RuntimeError(cut)
                return super().call(method, params, deadline)

        base = self.sends()
        _r, result = self.run_stage(Reverts(base.sends, base.nonces))
        lines = " ".join(result["cant_check"])
        self.assertIn("y" * 130 + " a wallet", lines)
        self.assertIsNone(re.search(r"0x[0-9a-fA-F]{8,}", lines))

    def test_a_deadline_inside_the_send_history_reads_time_ran_out(self):
        class Late(FakeRpc):
            def batch(self, calls, deadline=None):
                if any(m == "eth_getTransactionCount" and p[1] != "latest" for m, p in calls):
                    raise TimeoutError("creator-network deadline reached")
                return super().batch(calls, deadline)

        base = self.sends()
        _r, result = self.run_stage(Late(base.sends, base.nonces))
        self.assertIn("Creator-linked wallets: couldn't check: time ran out", result["cant_check"])
        self.assertNotIn("creator-network", " ".join(result["cant_check"]))

    def test_a_null_head_block_has_no_age(self):
        class NullHead(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getBlockByNumber" and params[0] == hex(self.head):
                    return None
                return super().call(method, params, deadline)

        base = self.sends()
        r, result = self.run_stage(NullHead(base.sends, base.nonces))
        flag = [f for f in r["extra_flags"] if f.startswith("Creator-linked wallets:")][0]
        self.assertNotIn(" ago", flag)
        self.assertIn("within 1 h of launch", flag)

    def test_addresses_in_copied_rpc_errors_are_redacted(self):
        leaked = "0x" + "ab" * 20

        class Reverts(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] != "latest":
                    raise RuntimeError(f"header not found for {leaked}")
                return super().call(method, params, deadline)

        base = self.sends()
        _r, result = self.run_stage(Reverts(base.sends, base.nonces))
        lines = " ".join(result["cant_check"])
        self.assertIn("nonce history read failed: header not found for a wallet", lines)
        self.assertNotIn(leaked, lines)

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

    def run_finish(self, report=None, **kwargs):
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

        report = report or self.report()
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
            aggregator = addr(0xE2)
            logs = [self.log(11, self.POOL, self.KID, 5), self.log(15, self.KID, aggregator, 2),
                    self.log(15, aggregator, self.POOL, 2)]
            kwargs.setdefault("logs", logs)
            result = cc.finish(report, FakeRpc(), self.TOKEN, 1, 100, 0, 10, 20, post_early_stage=funding,
                               trade_sources={self.POOL}, recent_from_block=14, **kwargs)
        return result, seen

    def report(self, **kw):
        return {"address": self.TOKEN, "chain": "base", "creator": self.CREATOR, "symbol": "TEST",
                "launch": {"block": 10, "ts": 100, "block_time_s": 1.0},
                "market": {"pairs": [self.POOL], "pairs_any": [], "pair_liquidity": {}},
                "notes": [], "extra_flags": [], "supply": {}, **kw}

    def test_an_incomplete_replay_says_the_stage_couldnt_check(self):
        result, seen = self.run_finish(logs=None, too_many=True)
        self.assertNotIn("trades", seen)
        self.assertIn(cs.NO_REPLAY, result["cant_check"])

    def test_no_creator_says_the_stage_couldnt_check(self):
        result, seen = self.run_finish(self.report(creator=None))
        self.assertNotIn("trades", seen)
        self.assertIn(cs.NO_ROOT, result["cant_check"])

    def test_finish_runs_the_stage_and_reports_its_flag_and_cant_lines(self):
        result, seen = self.run_finish()
        aggregator = addr(0xE2)
        self.assertEqual(seen["funding"], {"funder": addr(0xF0)})
        self.assertEqual(seen["balances"][self.KID], 3)
        self.assertNotIn(aggregator, seen["trades"].sources)
        self.assertEqual(seen["trades"].rows[self.KID], [1, 5, 1, 2, 1, 2, 15])  # the aggregator sell credits the user
        self.assertNotIn(aggregator, seen["trades"].rows)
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


def topic(a):
    return "0x" + "0" * 24 + a[2:]


def u(n):
    return format(n % (1 << 256), "064x")


class LpRpc:
    """Pool liquidity logs, receipts, token calls and block times for lp_positions."""
    batch_size = 20

    def __init__(self, logs, receipts, calls, blocks):
        self.pool_logs, self.receipts, self.calls, self.blocks = logs, receipts, calls, blocks
        self.receipt_reads = 0

    def logs(self, flt, frm, to, cap=None, **_kw):
        addresses = flt["address"] if isinstance(flt["address"], list) else [flt["address"]]

        def matches(l):
            for i, want in enumerate(flt["topics"]):
                if want is None:
                    continue
                if len(l["topics"]) <= i or l["topics"][i] not in (want if isinstance(want, list) else [want]):
                    return False
            return True

        got = [l for l in self.pool_logs if l["address"] in addresses and matches(l)
               and frm <= int(l["blockNumber"], 16) <= to]
        return got, cap is None or len(got) <= cap

    def batch(self, calls, deadline=None):
        out = []
        for method, params in calls:
            if method == "eth_getTransactionReceipt":
                self.receipt_reads += 1
                out.append(self.receipts[params[0]])
            elif method == "eth_call":
                out.append(self.calls[params[0]["to"] + ":" + params[0]["data"]])
            elif method == "eth_getBlockByNumber":
                out.append({"timestamp": self.blocks[params[0]]})
            else:
                raise AssertionError((method, params))
        return out


def orbio():
    return json.loads(gzip.decompress((FIX / "cluster_selling_lp_orbio.json.gz").read_bytes()))


class LiquidityPositions(unittest.TestCase):
    """ORBIO (Robinhood Chain, Uniswap v4 PositionManager) is the recorded case, read Dec 7 2026: a wallet the creator
    paid gas 7.4 h after launch, before it first got the coin, made and provided liquidity to the main ORBIO/USDG pool.
    The fixture keeps that wallet's 945 pool transactions (its coin moves and ModifyLiquidity logs), receipts of its 13
    position changes, and every other ModifyLiquidity in the pool merged into one log per gap (same running total)."""

    def run_orbio(self):
        d = orbio()
        w, mgr = d["wallet"], d["manager"]
        trades = cs.TradeStats({mgr}, recent_from_block=d["head"] - 86_400)
        for block, tx, sent, got in sorted(d["transfers"]):
            if int(sent, 16):
                trades.add(block, w, mgr, int(sent, 16), tx)
            if int(got, 16):
                trades.add(block, mgr, w, int(got, 16), tx)
        before = list(trades.rows[w])
        rpc = LpRpc(d["modify"] + d["nft"], d["receipts"], d["calls"], d["blocks"])
        lp = cs.lp_positions(cc, rpc, {w}, trades, d["coin"], "ORBIO", set(), mgr, {d["pool_id"]}, 0, d["head"],
                             d["launch_ts"])
        found = cs.assess({w: d["paid_block"]}, trades, {w: d["balance"]}, d["supply"], set(), lp)
        return d, before, lp, found, rpc

    def test_orbio_lp_adds_are_not_sells_and_fee_collects_are_not_buys(self):
        _d, before, lp, found, rpc = self.run_orbio()
        self.assertEqual(before[0] + before[2], 945)  # today: 6 adds read as sells, removes and fee collects as buys
        self.assertEqual(before[2], 6)
        self.assertEqual((found["buys"], found["sells"], found["bought"], found["sold"]), (0, 0, 0, 0))
        self.assertEqual(lp["cant_check"], [])
        self.assertEqual(rpc.receipt_reads, 13)  # fee collects need no receipt

    def test_orbio_three_clauses(self):
        d, _before, _lp, found, _rpc = self.run_orbio()
        self.assertEqual(found["wallets"], 1)
        self.assertEqual(found["lp_positions_sold"], 1)  # only the filled 10M range; unfilled coin-only ranges are neither
        self.assertAlmostEqual(found["lp_sold"] * d["supply"] / 1e18, 9_993_625.25, places=1)
        self.assertEqual(found["lp_sold_for"], "9,993,625 ORBIO out for 262,282 USDG")
        self.assertAlmostEqual(found["lp_bought"] * d["supply"] / 1e18, 1_403_391.21 + 5_582_249.04, places=0)
        self.assertEqual(found["lp_bought_for"], "116,143 USDG in for 6,985,640 ORBIO")
        self.assertAlmostEqual(found["lp_removed"]["share"], 0.7267, places=4)
        self.assertEqual((found["lp_removed"]["pool"], found["lp_removed"]["day"]), ("ORBIO/USDG", 80.8))
        self.assertEqual(found["net"], 0)
        text = cs.flag_text(found)
        self.assertIn("; they sold 1.1% of supply through liquidity positions (9,993,625 ORBIO out for 262,282 USDG)",
                      text)
        self.assertIn("; they bought 0.7% of supply through liquidity positions (116,143 USDG in for 6,985,640 ORBIO)",
                      text)
        self.assertIn("; they removed 72.7% of the pool's liquidity units in one withdrawal (ORBIO/USDG on day 80.8)",
                      text)
        self.assertNotIn(" sold 0", text)
        self.assertEqual(verdict.flag_codes([text])[0]["code"], "CREATOR_CLUSTER_SELLING")

    def test_too_many_liquidity_events_is_a_cant_check_line(self):
        d = orbio()
        rpc = LpRpc(d["modify"], d["receipts"], d["calls"], d["blocks"])
        trades = cs.TradeStats({d["manager"]}, 0)
        trades.add(1, d["wallet"], d["manager"], 5, d["transfers"][0][1])
        with mock.patch.object(cs, "LP_LOG_CAP", 100):
            lp = cs.lp_positions(cc, rpc, {d["wallet"]}, trades, d["coin"], "ORBIO", set(), d["manager"],
                                 {d["pool_id"]}, 0, d["head"], d["launch_ts"])
        self.assertEqual(lp["cant_check"], [cs.NO_LP])
        self.assertEqual(lp["wallets"], {})

    COIN, QUOTE, POOL, PM, OTHER = addr(0xA0), addr(0xB0), addr(0xE1), addr(0xD1), addr(0xD2)
    W = addr(0x301)

    def calls(self, pool, token0, token1):
        string = lambda s: "0x" + u(32) + u(len(s)) + s.encode().hex().ljust(64, "0")
        return {pool + ":0x0dfe1681": "0x" + u(int(token0, 16)), pool + ":0xd21220a7": "0x" + u(int(token1, 16)),
                self.COIN + ":0x313ce567": "0x" + u(18), self.COIN + ":0x95d89b41": string("TEST"),
                self.QUOTE + ":0x313ce567": "0x" + u(6), self.QUOTE + ":0x95d89b41": string("USDC")}

    def log(self, block, index, tx, address, topics, words):
        return {"blockNumber": hex(block), "logIndex": hex(index), "transactionHash": tx, "address": address,
                "topics": topics, "data": "0x" + "".join(u(x) for x in words)}

    def transfer(self, block, index, tx, token, frm, to, raw):
        return self.log(block, index, tx, token, [cc.TRANSFER, topic(frm), topic(to)], [raw])

    def nft(self, block, tx, manager, frm, to, token_id):
        return self.log(block, 9, tx, manager, [cc.TRANSFER, topic(frm), topic(to), "0x" + u(token_id)], [])

    def run_lp(self, logs, receipts, calls, trades, pools=None, manager=None, ids=()):
        rpc = LpRpc(logs, {r["transactionHash"]: r for r in receipts}, calls,
                    {hex(b): hex(1_000 + b * 86_400) for b in range(0, 200)})
        lp = cs.lp_positions(cc, rpc, {self.W}, trades, self.COIN, "TEST", pools or {self.POOL}, manager, set(ids),
                             0, 199, 1_000)
        return cs.assess({self.W: 0}, trades, {self.W: 0}, SUPPLY, set(), lp)

    def test_v3_filled_range_is_a_sale_and_a_swap_sell_stays_a_sell(self):
        add, rem, swap = "0x" + "a1" * 32, "0x" + "a2" * 32, "0x" + "a3" * 32
        ticks = [topic(self.PM), "0x" + u(-600), "0x" + u(600)]
        mint = self.log(10, 1, add, self.POOL, [cc.MINT_V3] + ticks, [int(self.PM, 16), 1000, SUPPLY // 10, 0])
        other = self.log(5, 1, "0x" + "a4" * 32, self.POOL, [cc.MINT_V3, topic(self.OTHER), "0x" + u(-60),
                                                              "0x" + u(60)], [int(self.OTHER, 16), 3000, E18, 10 ** 6])
        burn = self.log(20, 1, rem, self.POOL, [cc.BURN_V3] + ticks, [1000, 0, 50 * 10 ** 6])
        poke = self.log(30, 1, "0x" + "a5" * 32, self.POOL, [cc.BURN_V3] + ticks, [0, 0, 0])
        nft = "0x" + u(77)
        increase = self.log(10, 2, add, self.PM, [cc.INCREASE_V3, nft], [1000, SUPPLY // 10, 0])
        decrease = self.log(20, 2, rem, self.PM, [cc.DECREASE_V3, nft], [1000, 0, 50 * 10 ** 6])
        receipts = [{"transactionHash": add, "logs": [mint, increase, self.transfer(10, 0, add, self.COIN, self.W,
                                                                                       self.POOL, SUPPLY // 10)]},
                    {"transactionHash": rem, "logs": [burn, decrease]}]  # filled: quote only, none of the coin
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, SUPPLY // 10, add)
        trades.add(40, self.W, self.POOL, SUPPLY // 100, swap)
        minted = self.nft(10, add, self.PM, ZERO_ADDR, self.W, 77)
        found = self.run_lp([other, mint, burn, poke, increase, decrease, minted], receipts, self.calls(self.POOL, self.COIN, self.QUOTE), trades)
        self.assertEqual((found["sells"], found["sold"]), (1, 0.01))
        self.assertEqual(found["lp_sold"], 0.1)
        self.assertEqual(found["lp_sold_for"], "100,000,000 TEST out for 50 USDC")
        self.assertEqual(found["lp_removed"], {"share": 0.25, "pool": "TEST/USDC", "day": 20.0})
        text = cs.flag_text(found)
        self.assertIn(" sold 1.0% of supply;", text)
        self.assertIn("; they sold 10.0% of supply through liquidity positions (100,000,000 TEST out for 50 USDC)",
                      text)

    def test_a_ramses_mint_reads_liquidity_after_its_index(self):
        add, rem = "0x" + "e1" * 32, "0x" + "e2" * 32
        ticks = [topic(self.W), "0x" + u(-600), "0x" + u(600)]
        mint = self.log(10, 1, add, self.POOL, [cc.MINT_RAMSES] + ticks, [int(self.W, 16), 9, 1000, SUPPLY // 10, 0])
        burn = self.log(20, 1, rem, self.POOL, [cc.BURN_V3] + ticks, [1000, SUPPLY // 20, 25 * 10 ** 6])
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, SUPPLY // 10, add)
        trades.add(20, self.POOL, self.W, SUPPLY // 20, rem)
        collect = self.log(20, 2, rem, self.POOL, [cc.COLLECT_V3] + ticks,
                           [int(self.W, 16), SUPPLY // 20, 25 * 10 ** 6])
        found = self.run_lp([mint, burn], [{"transactionHash": add, "logs": [mint]}, {"transactionHash": rem,
                                                                                     "logs": [burn, collect]}],
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades)
        self.assertEqual((found["sells"], found["buys"], found["lp_sold"]), (0, 0, 0.05))
        self.assertEqual(found["lp_sold_for"], "50,000,000 TEST out for 25 USDC")
        self.assertEqual(found["lp_removed"]["share"], 1.0)

    def test_v2_remove_with_less_coin_is_a_sale_measured_from_the_burn(self):
        add, rem = "0x" + "b1" * 32, "0x" + "b2" * 32
        mint = self.log(10, 2, add, self.POOL, [cc.MINT_V2, topic(self.OTHER)], [10 ** 6, 1000 * E18])
        lp_in = self.transfer(10, 1, add, self.POOL, ZERO_ADDR, self.W, 100)
        burn = self.log(30, 3, rem, self.POOL, [cc.BURN_V2, topic(self.OTHER), topic(self.W)], [int(1.5 * 10 ** 6), 500 * E18])
        lp_out = self.transfer(30, 1, rem, self.POOL, self.POOL, ZERO_ADDR, 100)
        sync = self.log(30, 2, rem, self.POOL, [cc.POOL_TRADE[0]], [int(0.5 * 10 ** 6), 1500 * E18])
        lp_back = self.transfer(30, 0, rem, self.POOL, self.W, self.POOL, 100)
        receipts = [{"transactionHash": add, "logs": [lp_in, mint]},
                    {"transactionHash": rem, "logs": [lp_back, lp_out, sync, burn]}]
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, 1000 * E18, add)
        trades.add(30, self.POOL, self.W, 500 * E18, rem)
        found = self.run_lp([mint, burn, lp_in, lp_back, lp_out], receipts, self.calls(self.POOL, self.QUOTE, self.COIN),
                            trades)
        self.assertEqual((found["buys"], found["sells"]), (0, 0))
        self.assertEqual(found["lp_sold"], 500 * E18 / SUPPLY)
        self.assertEqual(found["lp_sold_for"], "500 TEST out for 0.5 USDC")
        self.assertEqual(found["lp_removed"]["share"], 0.25)
        self.assertIn("; they removed 25.0% of the pool's coin reserve in one withdrawal (TEST/USDC on day 30.0)",
                      cs.flag_text(found))

    def test_an_open_v2_position_is_neither(self):
        add = "0x" + "b3" * 32
        mint = self.log(10, 2, add, self.POOL, [cc.MINT_V2, topic(self.OTHER)], [10 ** 6, 1000 * E18])
        lp_in = self.transfer(10, 1, add, self.POOL, ZERO_ADDR, self.W, 100)
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, 1000 * E18, add)
        found = self.run_lp([mint, lp_in], [{"transactionHash": add, "logs": [lp_in, mint]}],
                            self.calls(self.POOL, self.QUOTE, self.COIN), trades)
        self.assertEqual((found["sells"], found["lp_sold"], found["lp_bought"], found["lp_removed"]), (0, 0, 0, None))

    def test_adding_and_removing_the_same_coin_is_neither_a_sell_nor_a_buy(self):
        add, rem, collect = "0x" + "c1" * 32, "0x" + "c2" * 32, "0x" + "c3" * 32
        mgr, pid = addr(0x4444), "0x" + "ee" * 32
        key = [cc.MODIFY_V4, pid, topic(self.PM)]
        plus = self.log(10, 1, add, mgr, key, [600, 1200, 5000, 7])
        minus = self.log(20, 1, rem, mgr, key, [600, 1200, -5000, 7])
        fees = self.log(15, 1, collect, mgr, key, [600, 1200, 0, 7])
        receipts = [{"transactionHash": add, "logs": [plus, self.transfer(10, 0, add, self.COIN, self.W, mgr, 100 * E18)]},
                    {"transactionHash": rem, "logs": [minus, self.transfer(20, 2, rem, self.COIN, mgr, self.W,
                                                                              100 * E18)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, 100 * E18, add)
        trades.add(15, mgr, self.W, E18, collect)
        trades.add(20, mgr, self.W, 100 * E18, rem)
        found = self.run_lp([plus, fees, minus, self.nft(10, add, self.PM, ZERO_ADDR, self.W, 7)], receipts,
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})
        self.assertEqual((found["buys"], found["sells"], found["bought"], found["sold"]), (0, 0, 0, 0))
        self.assertEqual((found["lp_sold"], found["lp_bought"], found["lp_positions_sold"]), (0, 0, 0))
        self.assertNotIn("through liquidity positions", cs.flag_text(found))

    def test_a_hook_moving_liquidity_in_every_swap_leaves_the_swaps_as_trades(self):
        mgr, pid, hook = addr(0x4444), "0x" + "ee" * 32, addr(0xBEEF)
        kids = [addr(0x500 + i) for i in range(3)]
        trades = cs.TradeStats({mgr}, 0)
        logs = []
        for i, k in enumerate(kids):
            buy, sell = "0x" + f"{2 * i + 1:064x}", "0x" + f"{2 * i + 2:064x}"
            trades.add(10 + i, mgr, k, SUPPLY // 20, buy)
            trades.add(50 + i, k, mgr, SUPPLY // 100, sell)
            for block, tx in ((10 + i, buy), (50 + i, sell)):
                logs.append(self.log(block, 1, tx, mgr, [cc.MODIFY_V4, pid, topic(hook)], [600, 1200, 10 ** 9, 0]))
        rpc = LpRpc(logs, {}, self.calls(self.POOL, self.COIN, self.QUOTE), {})
        lp = cs.lp_positions(cc, rpc, set(kids), trades, self.COIN, "TEST", set(), mgr, {pid}, 0, 199, 1_000)
        found = cs.assess({k: 0 for k in kids}, trades, {k: 0 for k in kids}, SUPPLY, set(), lp)
        self.assertEqual((found["buys"], found["sells"], found["lp_removed"]), (3, 3, None))
        self.assertTrue(found["fires"])

    def test_a_position_nft_sold_on_isnt_the_wallets_afterwards(self):
        mgr, pid = addr(0x4444), "0x" + "ee" * 32
        add, rem = "0x" + "f1" * 32, "0x" + "f2" * 32
        key = [cc.MODIFY_V4, pid, topic(self.PM)]
        plus = self.log(10, 1, add, mgr, key, [600, 1200, 5000, 7])
        minus = self.log(20, 1, rem, mgr, key, [600, 1200, -5000, 7])
        receipts = [{"transactionHash": add, "logs": [plus, self.transfer(10, 0, add, self.COIN, self.W, mgr,
                                                                             SUPPLY // 10)]},
                    {"transactionHash": rem, "logs": [minus, self.transfer(20, 2, rem, self.QUOTE, mgr, self.OTHER,
                                                                              10 ** 6)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, SUPPLY // 10, add)
        found = self.run_lp([plus, minus, self.nft(10, add, self.PM, ZERO_ADDR, self.W, 7),
                             self.nft(15, "0x" + "f3" * 32, self.PM, self.W, self.OTHER, 7)], receipts,
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})
        self.assertEqual((found["sells"], found["lp_sold"], found["lp_removed"]), (0, 0, None))

    def test_a_zap_in_counts_the_half_it_swapped_as_a_sell(self):
        add = "0x" + "b4" * 32
        mint = self.log(10, 3, add, self.POOL, [cc.MINT_V2, topic(self.OTHER)], [10 ** 6, SUPPLY // 20])
        lp_in = self.transfer(10, 4, add, self.POOL, ZERO_ADDR, self.W, 100)
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, SUPPLY // 10, add)  # half swapped for quote, half added with it
        found = self.run_lp([mint, lp_in], [{"transactionHash": add, "logs": [lp_in, mint]}],
                            self.calls(self.POOL, self.QUOTE, self.COIN), trades)
        self.assertEqual((found["sells"], found["sold"], found["buys"]), (1, 0.05, 0))

    def test_a_remove_then_swap_out_counts_the_sell(self):
        add, rem = "0x" + "a6" * 32, "0x" + "a7" * 32
        ticks = [topic(self.PM), "0x" + u(-600), "0x" + u(600)]
        nft = "0x" + u(78)
        mint = self.log(10, 1, add, self.POOL, [cc.MINT_V3] + ticks, [int(self.PM, 16), 1000, SUPPLY // 10, 0])
        increase = self.log(10, 2, add, self.PM, [cc.INCREASE_V3, nft], [1000, SUPPLY // 10, 0])
        burn = self.log(20, 1, rem, self.POOL, [cc.BURN_V3] + ticks, [1000, SUPPLY // 10, 0])
        decrease = self.log(20, 2, rem, self.PM, [cc.DECREASE_V3, nft], [1000, SUPPLY // 10, 0])
        collect = self.log(20, 3, rem, self.POOL, [cc.COLLECT_V3] + ticks, [int(self.W, 16), SUPPLY // 10, 0])
        receipts = [{"transactionHash": add, "logs": [mint, increase]},
                    {"transactionHash": rem, "logs": [burn, decrease, collect]}]
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, SUPPLY // 10, add)
        trades.add(20, self.POOL, self.W, SUPPLY // 10, rem)
        trades.add(20, self.W, self.POOL, SUPPLY // 10, rem)  # then sold it in the same transaction
        found = self.run_lp([mint, increase, burn, decrease, collect, self.nft(10, add, self.PM, ZERO_ADDR, self.W, 78)],
                            receipts, self.calls(self.POOL, self.COIN, self.QUOTE), trades)
        self.assertEqual((found["sells"], found["sold"], found["buys"], found["lp_sold"]), (1, 0.1, 0, 0))

    def test_a_v4_fee_collect_with_a_sell_in_the_same_transaction_keeps_the_sell(self):
        mgr, pid = addr(0x4444), "0x" + "ee" * 32
        add, both = "0x" + "c4" * 32, "0x" + "c5" * 32
        key = [cc.MODIFY_V4, pid, topic(self.PM)]
        plus = self.log(10, 1, add, mgr, key, [600, 1200, 5000, 7])
        fees = self.log(20, 1, both, mgr, key, [600, 1200, 0, 7])
        receipts = [{"transactionHash": add, "logs": [plus, self.transfer(10, 0, add, self.COIN, self.W, mgr,
                                                                             SUPPLY // 10)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, SUPPLY // 10, add)
        trades.add(20, mgr, self.W, E18, both)  # 1 coin of fees
        trades.add(20, self.W, mgr, SUPPLY // 20, both)  # and a sell
        found = self.run_lp([plus, fees, self.nft(10, add, self.PM, ZERO_ADDR, self.W, 7)], receipts,
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})
        self.assertEqual((found["sells"], found["buys"]), (1, 0))
        self.assertAlmostEqual(found["sold"], 0.05 - E18 / SUPPLY)

    def test_a_v4_zap_into_an_open_position_counts_the_swapped_half_as_a_sell(self):
        mgr, pid = addr(0x4444), "0x" + "ee" * 32
        zap = "0x" + "c6" * 32
        plus = self.log(10, 2, zap, mgr, [cc.MODIFY_V4, pid, topic(self.PM)], [600, 1200, 5000, 7])
        swap = self.log(10, 1, zap, mgr, [cc.SWAP_V4, pid, topic(self.PM)], [-(SUPPLY // 20), 10 ** 6, 0, 0, 0, 0])
        init = self.log(5, 1, "0x" + "c7" * 32, mgr, [cc.INITIALIZE_V4, pid, topic(self.COIN), topic(self.QUOTE)],
                        [3000, 60, 0, 0, 0])
        receipts = [{"transactionHash": zap, "from": self.W,
                     "logs": [swap, plus, self.transfer(10, 0, zap, self.COIN, self.W, mgr, SUPPLY // 10)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, SUPPLY // 10, zap)
        found = self.run_lp([plus, init, self.nft(10, zap, self.PM, ZERO_ADDR, self.W, 7)], receipts,
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})
        self.assertEqual((found["sells"], found["sold"], found["buys"], found["lp_sold"]), (1, 0.05, 0, 0))

    def test_a_fee_mint_to_the_fee_address_doesnt_keep_a_closed_v2_position_open(self):
        add, rem = "0x" + "b5" * 32, "0x" + "b6" * 32
        mint = self.log(10, 2, add, self.POOL, [cc.MINT_V2, topic(self.OTHER)], [10 ** 6, 1000 * E18])
        lp_in = self.transfer(10, 1, add, self.POOL, ZERO_ADDR, self.W, 100)
        fee_mint = self.transfer(30, 0, rem, self.POOL, ZERO_ADDR, addr(0xFEE), 1)
        lp_back = self.transfer(30, 1, rem, self.POOL, self.W, self.POOL, 100)
        lp_out = self.transfer(30, 2, rem, self.POOL, self.POOL, ZERO_ADDR, 100)
        burn = self.log(30, 4, rem, self.POOL, [cc.BURN_V2, topic(self.OTHER), topic(self.W)],
                        [int(1.5 * 10 ** 6), 500 * E18])
        receipts = [{"transactionHash": add, "logs": [lp_in, mint]},
                    {"transactionHash": rem, "logs": [fee_mint, lp_back, lp_out, burn]}]
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, 1000 * E18, add)
        trades.add(30, self.POOL, self.W, 500 * E18, rem)
        found = self.run_lp([mint, burn, lp_in, lp_back, lp_out], receipts, self.calls(self.POOL, self.QUOTE, self.COIN),
                            trades)
        self.assertEqual(found["lp_sold"], 500 * E18 / SUPPLY)

    def test_a_v4_swap_by_someone_else_in_the_same_bundle_isnt_the_wallets(self):
        mgr, pid, other = addr(0x4444), "0x" + "ee" * 32, addr(0x777)
        bundle = "0x" + "c8" * 32
        plus = self.log(10, 2, bundle, mgr, [cc.MODIFY_V4, pid, topic(self.PM)], [600, 1200, 5000, 7])
        swap = self.log(10, 1, bundle, mgr, [cc.SWAP_V4, pid, topic(self.PM)], [-(SUPPLY // 20), 10 ** 6, 0, 0, 0, 0])
        init = self.log(5, 1, "0x" + "c9" * 32, mgr, [cc.INITIALIZE_V4, pid, topic(self.COIN), topic(self.QUOTE)],
                        [3000, 60, 0, 0, 0])
        receipts = [{"transactionHash": bundle, "from": addr(0xB0B),  # a bundler: the swap is another user's
                     "logs": [swap, plus, self.transfer(10, 0, bundle, self.COIN, self.W, mgr, SUPPLY // 10),
                              self.transfer(10, 3, bundle, self.COIN, other, mgr, SUPPLY // 20),
                              self.transfer(10, 4, bundle, self.QUOTE, mgr, other, 10 ** 6)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, SUPPLY // 10, bundle)
        found = self.run_lp([plus, init, self.nft(10, bundle, self.PM, ZERO_ADDR, self.W, 7)], receipts,
                            self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})
        self.assertEqual((found["sells"], found["buys"]), (0, 0))

    def test_pair_tokens_passed_on_in_the_same_transaction_keep_the_position_open(self):
        add = "0x" + "b7" * 32
        locker = addr(0x10C)
        mint = self.log(10, 3, add, self.POOL, [cc.MINT_V2, topic(self.OTHER)], [10 ** 6, 1000 * E18])
        lp_in = self.transfer(10, 1, add, self.POOL, ZERO_ADDR, self.W, 100)
        locked = self.transfer(10, 4, add, self.POOL, self.W, locker, 100)
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, 1000 * E18, add)
        found = self.run_lp([mint, lp_in, locked], [{"transactionHash": add, "logs": [lp_in, mint, locked]}],
                            self.calls(self.POOL, self.QUOTE, self.COIN), trades)
        self.assertEqual((found["sells"], found["lp_sold"], found["lp_bought"]), (0, 0, 0))

    def v4_remove_and_sell(self, remove_delta, coin_back, net=False):
        """An NFT position added with 20% of supply; then, in one transaction the wallet sent, a remove of
        remove_delta units giving coin_back of the coin, and a sell of 2% of supply for 3 USDC. net: settled the way
        v4 flash accounting does it, one coin transfer for the difference."""
        mgr, pid = addr(0x4444), "0x" + "ee" * 32
        add, rem = "0x" + "d4" * 32, "0x" + "d5" * 32
        key = [cc.MODIFY_V4, pid, topic(self.PM)]
        plus = self.log(10, 1, add, mgr, key, [600, 1200, 5000, 7])
        minus = self.log(20, 1, rem, mgr, key, [600, 1200, -remove_delta, 7])
        swap = self.log(20, 2, rem, mgr, [cc.SWAP_V4, pid, topic(self.PM)], [-(SUPPLY // 50), 3 * 10 ** 6, 0, 0, 0, 0])
        init = self.log(5, 1, "0x" + "d6" * 32, mgr, [cc.INITIALIZE_V4, pid, topic(self.COIN), topic(self.QUOTE)],
                        [3000, 60, 0, 0, 0])
        receipts = [{"transactionHash": add, "from": self.W,
                     "logs": [plus, self.transfer(10, 0, add, self.COIN, self.W, mgr, SUPPLY // 5)]},
                    {"transactionHash": rem, "from": self.W,
                     "logs": [minus, swap, self.transfer(20, 5, rem, self.QUOTE, mgr, self.W, 3 * 10 ** 6)]}]
        trades = cs.TradeStats({mgr}, 0)
        trades.add(10, self.W, mgr, SUPPLY // 5, add)
        if net:
            receipts[1]["logs"].append(self.transfer(20, 3, rem, self.COIN, mgr, self.W, coin_back - SUPPLY // 50))
            trades.add(20, mgr, self.W, coin_back - SUPPLY // 50, rem)
        else:
            receipts[1]["logs"] += [self.transfer(20, 3, rem, self.COIN, mgr, self.W, coin_back),
                                    self.transfer(20, 4, rem, self.COIN, self.W, mgr, SUPPLY // 50)]
            trades.add(20, mgr, self.W, coin_back, rem)
            trades.add(20, self.W, mgr, SUPPLY // 50, rem)
        return self.run_lp([plus, minus, init, self.nft(10, add, self.PM, ZERO_ADDR, self.W, 7)], receipts,
                           self.calls(self.POOL, self.COIN, self.QUOTE), trades, pools=set(), manager=mgr, ids={pid})

    def test_a_v4_partial_remove_then_a_sell_counts_the_sell(self):
        for net in (False, True):
            with self.subTest(net=net):
                found = self.v4_remove_and_sell(2500, SUPPLY // 10, net)
                self.assertEqual((found["sells"], found["sold"], found["buys"], found["lp_sold"]), (1, 0.02, 0, 0))

    def test_a_v4_full_close_then_a_sell_keeps_the_sell_out_of_the_position(self):
        for net in (False, True):
            with self.subTest(net=net):
                found = self.v4_remove_and_sell(5000, SUPPLY // 5, net)
                self.assertEqual((found["sells"], found["sold"], found["buys"]), (1, 0.02, 0))
                self.assertEqual((found["lp_sold"], found["lp_bought"], found["lp_sold_for"]), (0, 0, None))

    def test_without_lp_data_assess_counts_as_before(self):
        trades = cs.TradeStats({self.POOL}, 0)
        trades.add(10, self.W, self.POOL, 5, "0x" + "d1" * 32)
        found = cs.assess({self.W: 0}, trades, {self.W: 0}, SUPPLY, set())
        self.assertEqual((found["sells"], found["lp_sold"], found["lp_removed"]), (1, 0, None))


if __name__ == "__main__":
    unittest.main()
