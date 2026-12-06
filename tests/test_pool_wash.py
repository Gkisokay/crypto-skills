"""POOL_WASH_HANDOFF: in one sell transaction in the first 300 s, the seller sells the coin into a pool and the pool
also sends the coin to another wallet.

Fixtures are real chain reads from Dec 6 2026: Troy (Elysium, 15 handoffs by 4 launch wallets), POCKET (a clean
Elysium launch), and two ordinary Base trades where a pool or a hook sends the coin to someone other than the seller in
the same transaction: a Zora hook paying fee recipients while a smart account sells ZORA, and an Aerodrome pool paying
its fee contract while a wallet sells AERO.
"""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import launch_check as cc  # noqa: E402
import pool_wash as pw  # noqa: E402
import test_launch_check as tlc  # noqa: E402
import verdict  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def fixture(name):
    return json.loads((FIX / f"pool_wash_{name}.json").read_text())


class FakeRpc:
    def __init__(self, d):
        self.d = d

    def _one(self, method, params):
        if method == "eth_getTransactionByHash":
            return self.d["tx"][params[0]]
        if method == "eth_getCode":
            return self.d["codes"][params[0]]
        if method == "eth_call":
            return self.d["balances"].get("0x" + params[0]["data"][-40:], "0x0")
        raise AssertionError(method)

    def call(self, method, params, deadline=None):
        return self._one(method, params)

    def batch(self, calls, deadline=None):
        return [self._one(m, p) for m, p in calls]


class FundedRpc(FakeRpc):
    """funded: {wallet: (block, funder)}, the block each wallet first got native coin and who sent it. sent: {wallet:
    [blocks]}, the blocks of the transactions it sent; its native coin is gone from the last of them on when swept."""
    def __init__(self, d, funded, sent=None, swept=()):
        super().__init__(d)
        self.funded, self.sent, self.swept = funded, sent or {}, swept

    def _one(self, method, params):
        if method == "eth_getBalance":
            block, n = self.funded.get(params[0], (None, None))[0], int(params[1], 16)
            gone = params[0] in self.swept and n >= max(self.sent[params[0]])
            return "0x1" if block is not None and n >= block and not gone else "0x0"
        if method == "eth_getTransactionCount":
            return hex(sum(b <= int(params[1], 16) for b in self.sent.get(params[0], [])))
        if method == "eth_getBlockByNumber":
            n = int(params[0], 16)
            return {"transactions": [{"from": f, "to": w, "value": "0x1", "blockNumber": hex(n)}
                                     for w, (block, f) in self.funded.items() if block == n]}
        return super()._one(method, params)


def run(d, **kwargs):
    return pw.check(FakeRpc(d), d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"], d["t0"],
                    d["block_time"], creator=d["creator"], funder=lambda rpc, w, **_: d["funders"].get(w), **kwargs)


def candidates(d):
    return pw.candidates(d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["t0"], d["block_time"])


class RealChain(unittest.TestCase):
    def test_troy_fires_with_fifteen_handoffs(self):
        found, cant = run(fixture("troy"))
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["receivers"], found["seconds"]), (15, 15, 17))
        self.assertAlmostEqual(found["sold_share"], 0.2611, places=4)
        self.assertAlmostEqual(found["handed_share"], 0.2461, places=4)
        self.assertAlmostEqual(found["held_now"], 0.0921, places=4)
        self.assertEqual(pw.flag_text(found),
                         "Same-transaction handoff: 15 sells handed 24.6% of supply to 15 other wallets in the same "
                         "transaction within 17 s of launch; those wallets hold 9.2% now.")

    def test_the_flag_maps_to_its_code_and_bundle_tier(self):
        text = pw.flag_text(run(fixture("troy"))[0])
        self.assertEqual(verdict.flag_codes([text])[0]["code"], "POOL_WASH_HANDOFF")
        primary = verdict.primary_flag(["Creator wallet holds 14.0% of supply.", text])
        self.assertEqual((primary["code"], primary["severity"]), ("POOL_WASH_HANDOFF", 3))
        self.assertIn("handed the coin to other wallets in the same transaction", primary["verdict"])
        rows = [rule.code for rule in verdict.RULES]
        self.assertEqual(rows.index("POOL_WASH_HANDOFF"), len(rows) - rows[::-1].index("ATOMIC_LAUNCH_BUNDLE"))

    def test_pocket_clean_launch_never_fires(self):
        self.assertEqual(run(fixture("pocket")), (None, None))

    def test_hook_paying_fee_recipients_while_a_smart_account_sells(self):
        # the shape is there (a net seller into the pool, the coin out of the pool to a plain wallet), but the seller
        # is a smart account inside an ERC-4337 bundle, not the transaction's sender
        d = fixture("zora_hook")
        self.assertEqual(len(candidates(d)), 1)
        self.assertEqual(pw.confirmed_pairs(FakeRpc(d), candidates(d))[0], [])

    def test_pool_paying_its_fee_contract_while_a_wallet_sells(self):
        d = fixture("aero_fees")  # the seller is the sender here; the coin out of the pool goes to a contract
        self.assertEqual(len(candidates(d)), 1)
        self.assertEqual(pw.confirmed_pairs(FakeRpc(d), candidates(d))[0], [])


class Rules(unittest.TestCase):
    TOKEN = "0x" + "70" * 20
    POOL = "0x" + "e1" * 20
    CREATOR = "0x" + "71" * 20
    FUNDER = "0x" + "72" * 20
    SUPPLY = 10 ** 27
    T0 = 1000

    def topic(self, address):
        return "0x" + "0" * 24 + address[2:]

    def sell(self, n, seller, receiver, sold, handed, block=None):
        h = "0x" + f"{n:064x}"
        block = hex(block or self.T0 + n)
        logs = [{"address": self.TOKEN, "topics": [TRANSFER, self.topic(a), self.topic(b)], "data": hex(raw),
                 "blockNumber": block, "transactionHash": h, "logIndex": hex(i)}
                for i, (a, b, raw) in enumerate([(seller, self.POOL, sold), (self.POOL, receiver, handed)])]
        return h, logs

    def world(self, shares, funders=None):
        d = {"token": self.TOKEN, "targets": [self.POOL], "supply": self.SUPPLY, "t0": self.T0, "block_time": 1.0,
             "creator": self.CREATOR, "launch_tx": "0x" + "ff" * 32, "logs": [], "tx": {}, "codes": {}, "balances": {},
             "funders": funders or {}}
        for n, share in enumerate(shares, 1):
            seller, receiver = "0x" + f"{0x10 + n:02x}" * 20, "0x" + f"{0x80 + n:02x}" * 20
            h, logs = self.sell(n, seller, receiver, int(share * 1.06 * self.SUPPLY), int(share * self.SUPPLY))
            d["logs"] += logs
            d["tx"][h] = {"from": seller, "to": seller}
            d["codes"].update({seller: "0x", receiver: "0x"})
            d["balances"][receiver] = hex(int(share * self.SUPPLY))
        return d

    def test_one_large_handoff_without_a_shared_funder_does_not_fire(self):
        d = self.world([0.025], {"0x" + "81" * 20: "0x" + "99" * 20, self.CREATOR: self.FUNDER})
        self.assertEqual(run(d), (None, None))

    def test_one_large_handoff_to_a_wallet_sharing_the_creators_funder_fires(self):
        d = self.world([0.025], {"0x" + "81" * 20: self.FUNDER, self.CREATOR: self.FUNDER})
        found, cant = run(d)
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["shared_funder"]), (1, True))
        self.assertIn("shares a funder with the seller or creator", pw.flag_text(found))

    def test_counts_are_exact_when_every_sell_was_read(self):
        found, _ = run(self.world([0.015, 0.016]))
        self.assertEqual((found["candidates"], found["candidates_read"], found["read_all"]), (2, 2, True))
        self.assertEqual(pw.flag_text(found), "Same-transaction handoff: 2 sells handed 3.1% of supply to 2 other wallets in "
                                              "the same transaction within 2 s of launch; those wallets hold 3.1% now.")

    def test_handoffs_in_the_opening_block_say_so(self):
        d = self.world([0.015, 0.016])
        for log in d["logs"]:
            log["blockNumber"] = hex(self.T0)
        self.assertEqual(pw.flag_text(run(d)[0]), "Same-transaction handoff: 2 sells handed 3.1% of supply to 2 other wallets "
                                                   "in the same transaction in the opening block; those wallets hold "
                                                   "3.1% now.")

    def test_counts_are_floors_when_reading_stopped_early(self):
        # 62 handoffs handing 28.0% in 62 s; it fires on the first 50 read, so the rest are never read
        found, cant = run(self.world([0.02, 0.02] + [0.004] * 60))
        self.assertIsNone(cant)
        self.assertEqual((found["candidates"], found["candidates_read"], found["read_all"]), (62, 50, False))
        self.assertEqual(pw.flag_text(found), "Same-transaction handoff: at least 50 sells handed at least 23.2% of supply to "
                                              "at least 50 other wallets in the same transaction within 300 s of "
                                              "launch; those wallets hold at least 23.2% now.")

    def test_two_small_handoffs_under_three_percent_do_not_fire(self):
        self.assertEqual(run(self.world([0.012, 0.012])), (None, None))

    def test_two_handoffs_over_three_percent_fire(self):
        found, _ = run(self.world([0.015, 0.016]))
        self.assertEqual((found["pairs"], found["receivers"]), (2, 2))

    def test_the_launch_transaction_is_not_a_handoff(self):
        d = self.world([0.02, 0.02])
        d["launch_tx"] = d["logs"][0]["transactionHash"]
        self.assertEqual(len(candidates(d)), 1)

    def test_the_transaction_that_seeds_the_pool_is_not_a_sell(self):
        d = self.world([], {self.CREATOR: self.FUNDER})
        h, logs = self.sell(1, self.CREATOR, self.POOL, int(0.6 * self.SUPPLY), 0)
        for n in range(10):
            receiver = "0x" + f"{0xe0 + n:02x}" * 20
            logs.append({**logs[1], "topics": [TRANSFER, self.topic(self.POOL), self.topic(receiver)],
                         "data": hex(self.SUPPLY // 50), "logIndex": hex(2 + n)})
            d["codes"][receiver], d["funders"][receiver] = "0x", self.FUNDER
        d["logs"], d["tx"][h], d["codes"][self.CREATOR] = logs[:1] + logs[2:], {"from": self.CREATOR}, "0x"
        self.assertEqual(pw.first_pool_tx(d["logs"], d["targets"]), h)
        self.assertEqual(run(d, seed_tx=h), (None, None))

    def test_a_later_sell_by_whoever_seeded_the_pool_still_counts(self):
        # the creator seeds the pool inside the window, then sells with a handoff in a later transaction of its own
        d = self.world([0.015])
        seed, logs = self.sell(0, self.CREATOR, self.POOL, int(0.6 * self.SUPPLY), 0, block=self.T0)
        later, sold = self.sell(2, self.CREATOR, "0x" + "82" * 20, int(0.017 * self.SUPPLY), int(0.016 * self.SUPPLY))
        d["logs"] = logs[:1] + d["logs"] + sold
        d["tx"][later], d["codes"][self.CREATOR], d["codes"]["0x" + "82" * 20] = {"from": self.CREATOR}, "0x", "0x"
        self.assertEqual(pw.first_pool_tx(d["logs"], d["targets"]), seed)
        found, cant = run(d, seed_tx=seed)
        self.assertEqual((found["pairs"], found["wallets"], cant), (2, ["0x" + "81" * 20, "0x" + "82" * 20], None))

    def test_after_the_window_is_not_counted(self):
        d = self.world([0.02])
        h, logs = self.sell(9, "0x" + "19" * 20, "0x" + "89" * 20, 10 ** 26, 10 ** 26, block=self.T0 + 301)
        d["logs"] += logs
        self.assertEqual(len(candidates(d)), 1)

    def test_a_receiver_whose_code_cant_be_read_is_not_counted_and_said(self):
        d = self.world([0.015, 0.016])
        d["codes"]["0x" + "82" * 20] = None
        self.assertEqual(run(d), (None, "Same-transaction handoff: couldn't read 1 receiving wallet, so it wasn't counted."))

    def test_shares_summed_over_relay_loops_never_pass_all_of_supply(self):
        # the same coin passed A -> pool -> B, B -> pool -> C ... counts in every tx it moves through
        found, cant = run(self.world([0.6, 0.6]))
        self.assertIsNone(cant)
        self.assertEqual((found["handed_share"], found["sold_share"]), (1.0, 1.0))
        self.assertIn(" handed 100.0% of supply", pw.flag_text(found))

    def test_unread_receivers_are_not_said_when_it_fires_anyway(self):
        d = self.world([0.015, 0.016, 0.017])
        d["codes"]["0x" + "83" * 20] = None
        found, cant = run(d)
        self.assertEqual((found["pairs"], cant), (2, None))
        self.assertTrue(pw.flag_text(found).startswith("Same-transaction handoff: at least 2 sells handed at least 3.1% "),
                        pw.flag_text(found))

    def test_one_large_unread_receiver_is_said(self):
        d = self.world([0.025])
        d["codes"]["0x" + "81" * 20] = None
        self.assertEqual(run(d), (None, "Same-transaction handoff: couldn't read 1 receiving wallet, so it wasn't counted."))

    def test_unread_receivers_that_change_nothing_are_not_said(self):
        d = self.world([0.005])
        d["codes"]["0x" + "81" * 20] = None
        self.assertEqual(run(d), (None, None))

    def test_a_sell_whose_sender_cant_be_read_is_not_counted_and_said(self):
        d = self.world([0.015, 0.016])
        d["tx"]["0x" + f"{2:064x}"] = None
        self.assertEqual(run(d), (None, "Same-transaction handoff: couldn't read 1 sell transaction, so it wasn't counted."))

    def test_empty_and_zero_code_are_plain_wallets(self):
        for code in ("", "0x0"):
            d = self.world([0.015, 0.016])
            d["codes"]["0x" + "82" * 20] = code
            found, cant = run(d)
            self.assertEqual((found["pairs"], cant), (2, None), code)

    def test_budget_runs_out_says_so(self):
        found, cant = run(self.world([0.015, 0.016]), call_cap=1)
        self.assertIsNone(found)
        self.assertEqual(cant, "Same-transaction handoff: ran out of time or RPC calls before the sells in the first 300 s "
                               "were checked, so it wasn't checked.")

    def test_a_fired_flag_stands_when_the_holdings_read_runs_out_of_calls(self):
        # 50 handoffs to 2 wallets each: 150 calls settle that it fires; reading 100 balances would pass the cap
        d = self.world([0.004] * 50)
        for log in [log for log in d["logs"] if log["topics"][1] == self.topic(self.POOL)]:
            second = "0xc0" + log["topics"][2][-38:]
            topics = [TRANSFER, self.topic(self.POOL), self.topic(second)]
            d["logs"].append({**log, "topics": topics, "logIndex": "0x5"})
            d["codes"][second] = "0x"
        found, cant = run(d)
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["receivers"], found["held_now"]), (50, 100, None))
        self.assertEqual(pw.flag_text(found), "Same-transaction handoff: 50 sells handed 40.0% of supply to 100 other wallets "
                                              "in the same transaction within 50 s of launch.")

    def test_a_balance_that_cant_be_read_drops_the_holdings_clause(self):
        d = self.world([0.015, 0.016])
        d["balances"]["0x" + "82" * 20] = None
        found, cant = run(d)
        self.assertEqual((found["pairs"], found["held_now"], cant), (2, None, None))
        self.assertTrue(pw.flag_text(found).endswith("in the same transaction within 2 s of launch."))

    def bundled(self, d, count, share):
        """count sells by smart accounts in someone else's transaction, each paying share of supply to a plain wallet
        (a hook paying a fee recipient): candidates from the logs alone that never confirm."""
        for n in range(1000, 1000 + count):
            seller, receiver = f"0x{0xa0 << 152 | n:040x}", f"0x{0xb0 << 152 | n:040x}"
            h, logs = self.sell(n, seller, receiver, int(share * 2 * self.SUPPLY), int(share * self.SUPPLY),
                                block=self.T0 + 50)
            d["logs"] += logs
            d["tx"][h] = {"from": "0x" + "4b" * 20, "to": "0x" + "4c" * 20}
            d["codes"][receiver] = "0x"
        return d

    def test_many_small_bundled_sells_dont_use_up_the_budget_before_the_handoffs(self):
        d = self.bundled(self.world([0.015, 0.016]), 250, 0.00001)
        found, cant = run(d)
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["receivers"]), (2, 2))
        self.assertLessEqual(found["calls"], pw.CALL_CAP)

    def test_small_sells_that_cant_change_the_outcome_arent_read(self):
        d = self.bundled(self.world([0.012]), 250, 0.00001)
        calls = []
        rpc = FakeRpc(d)
        rpc.batch = lambda batch, deadline=None: calls.extend(batch) or [rpc._one(m, p) for m, p in batch]
        found, cant = pw.check(rpc, d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"], d["t0"],
                               d["block_time"], creator=d["creator"])
        self.assertEqual((found, cant), (None, None))
        self.assertEqual(calls, [])

    def test_many_large_bundled_sells_beyond_the_budget_say_so(self):
        d = self.bundled(self.world([0.015]), 250, 0.005)
        self.assertEqual(run(d), (None, pw.CANT))

    def test_a_receiver_funded_after_the_window_is_traced(self):
        d = self.world([0.025])
        rpc = FundedRpc(d, {self.CREATOR: (500, self.FUNDER), "0x" + "11" * 20: (400, "0x" + "98" * 20),
                            "0x" + "81" * 20: (self.T0 + 1_000, self.FUNDER)})
        funder = cc.pool_wash_funder(self.T0, self.T0 + 300, self.T0 + 5_000, 1.0)
        found, cant = pw.check(rpc, d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"], d["t0"],
                               d["block_time"], creator=d["creator"], funder=funder)
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["shared_funder"]), (1, True))

    def receiver_funded(self, rpc_class=FundedRpc, call_cap=pw.CALL_CAP, **kwargs):
        """One 2.5% handoff; the receiver got native coin from the creator's funder 1,000 blocks after trading opened
        (or never, with funded=False); the chain head is 5,000 blocks after it."""
        d, receiver = self.world([0.025]), "0x" + "81" * 20
        funded = {self.CREATOR: (500, self.FUNDER), "0x" + "11" * 20: (400, "0x" + "98" * 20)}
        if kwargs.pop("funded", True):
            funded[receiver] = (self.T0 + 1_000, self.FUNDER)
        rpc = rpc_class(d, funded, **kwargs)
        funder = cc.pool_wash_funder(self.T0, self.T0 + 300, self.T0 + 5_000, 1.0)
        return pw.check(rpc, d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"], d["t0"],
                        d["block_time"], creator=d["creator"], funder=funder, call_cap=call_cap)

    def test_a_receiver_swept_before_the_head_is_still_traced(self):
        # funded at T0+1000, all of it sent on at T0+1300: no native coin at the head
        found, cant = self.receiver_funded(sent={"0x" + "81" * 20: [self.T0 + 1_300]}, swept={"0x" + "81" * 20})
        self.assertIsNone(cant)
        self.assertEqual((found["pairs"], found["shared_funder"]), (1, True))

    def test_a_receiver_that_sent_transactions_without_a_funder_found_says_so(self):
        # it sent a transaction (gas paid by someone else, or a funding this lookup can't see) and holds nothing now
        found, cant = self.receiver_funded(funded=False, sent={"0x" + "81" * 20: [self.T0 + 1_300]})
        self.assertEqual((found, cant), (None, pw.NOT_FOUND))
        self.assertEqual(cant, "Same-transaction handoff: a sell handed 2% of supply or more to another wallet in the same "
                               "transaction, but who funded that wallet couldn't be found, so it wasn't checked.")

    def test_a_receiver_paid_inside_a_contract_call_says_so(self):
        # paid by an internal transfer (a 7702 batch, a disperse contract): no tx in its funding block is sent to it
        class Internal(FundedRpc):
            def _one(self, method, params):
                got = super()._one(method, params)
                if method == "eth_getBlockByNumber":
                    for tx in got["transactions"]:
                        tx["to"] = "0x" + "11" * 20
                return got

        self.assertEqual(self.receiver_funded(Internal), (None, pw.NOT_FOUND))

    def test_a_creator_funded_before_the_lookback_says_so(self):
        self.T0 = 2_000_000
        d, receiver = self.world([0.025]), "0x" + "81" * 20
        rpc = FundedRpc(d, {self.CREATOR: (100, self.FUNDER), "0x" + "11" * 20: (self.T0 - 1_000, "0x" + "98" * 20),
                            receiver: (self.T0 + 1_000, self.FUNDER)})
        funder = cc.pool_wash_funder(self.T0, self.T0 + 300, self.T0 + 5_000, 1.0)
        found, cant = pw.check(rpc, d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"], d["t0"],
                               d["block_time"], creator=d["creator"], funder=funder, call_cap=5_000)
        self.assertEqual((found, cant), (None, pw.NOT_FOUND))

    def test_a_receiver_that_never_held_native_coin_is_quiet(self):
        # no native coin at the head and it never sent a transaction, so none ever left it: it was never funded
        self.assertEqual(self.receiver_funded(funded=False), (None, None))

    def test_a_balance_search_error_says_so_instead_of_reading_as_no_funder(self):
        class Busy(FundedRpc):
            def _one(self, method, params):
                if method == "eth_getBalance" and params[0] == "0x" + "81" * 20:
                    raise RuntimeError("eth_getBalance: upstream busy")
                return super()._one(method, params)

        self.assertEqual(self.receiver_funded(Busy, call_cap=100_000), (None, pw.NOT_FOUND))

    def test_a_funder_on_an_rpc_without_balance_history_says_so(self):
        class Pruned(FundedRpc):
            def _one(self, method, params):
                if method == "eth_getBalance":
                    raise cc.PrunedState("missing trie node")
                return super()._one(method, params)

        d = self.world([0.025])
        rpc = Pruned(d, {self.CREATOR: (500, self.FUNDER), "0x" + "81" * 20: (self.T0 + 1_000, self.FUNDER)})
        funder = cc.pool_wash_funder(self.T0, self.T0 + 300, self.T0 + 5_000, 1.0)
        for cap in (pw.CALL_CAP, 5_000):  # whether or not the block scan it falls back to runs out of calls
            found, cant = pw.check(rpc, d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"],
                                   d["t0"], d["block_time"], creator=d["creator"], funder=funder, call_cap=cap)
            self.assertEqual((found, cant), (None, "Same-transaction handoff: a sell handed 2% of supply or more to another "
                                                   "wallet in the same transaction, but this RPC keeps no balance "
                                                   "history, so who funded that wallet wasn't checked."), cap)

    def test_a_funder_lookup_out_of_budget_says_so(self):
        d = self.world([0.025], {"0x" + "81" * 20: self.FUNDER, self.CREATOR: self.FUNDER})
        funder = cc.pool_wash_funder(self.T0, self.T0 + 300, self.T0 + 5_000, 1.0)
        found, cant = pw.check(FakeRpc(d), d["token"], d["logs"], set(d["targets"]), d["launch_tx"], d["supply"],
                               d["t0"], d["block_time"], creator=d["creator"], funder=funder, call_cap=2)
        self.assertEqual((found, cant), (None, pw.CANT))


class Wiring(unittest.TestCase):
    """_check on the fake RPC launch-check's own tests use: a launch with two same-transaction sell-and-handoffs by
    the creator in its first seconds (Troy's shape), and the ordinary launch those tests already use (POCKET's)."""
    H = tlc.RealRpcReplayParity
    WASHED = ["0x" + "c5" * 20, "0x" + "c6" * 20]

    def washed_history(self, opens=0):
        """opens: blocks after the mint that the liquidity goes in (3 s blocks)."""
        h = self.H
        rows = [h.transfer(cc.ZERO, h.CREATOR, 1_000, h.MINT_BLOCK, h.MINT_TX),
                h.transfer(h.CREATOR, h.POOL, 800, h.MINT_BLOCK + 1 + opens, h.LP_TX)]
        for n, wallet in enumerate(self.WASHED):
            tx = "0x" + f"{70 + n:064x}"
            rows += [h.transfer(h.CREATOR, h.POOL, 30, h.MINT_BLOCK + 5 + opens + n, tx),
                     h.transfer(h.POOL, wallet, 20, h.MINT_BLOCK + 5 + opens + n, tx)]
        rows += [h.transfer(h.POOL, buyer, 10, h.MINT_BLOCK + 10 + opens + i, "0x" + f"{20 + i:064x}")
                 for i, buyer in enumerate(h.BUYERS)]
        return rows

    def run_check(self, **kwargs):
        return self.H("run_check").run_check(0, **kwargs)[0]

    def test_a_washed_launch_flags_streaming_and_not(self):
        for streaming in (True, False):
            reads = []
            report = self.run_check(streaming=streaming, history=self.washed_history(), transfer_reads=reads)
            text = ("Same-transaction handoff: 2 sells handed 4.0% of supply to 2 other wallets in the same transaction "
                    "within 3 s of launch; those wallets hold 4.0% now.")  # trading opens with the first wash
            self.assertIn(text, report["flags"], streaming)
            self.assertIn({"code": "POOL_WASH_HANDOFF", "text": text}, report["flag_codes"])
            self.assertEqual(report["launch"]["pool_wash"]["pairs"], 2)
            self.assertIn("pool_wash", report["timings"])
            self.assertEqual(reads, [(self.H.MINT_BLOCK, self.H.HEAD)], streaming)  # the main fetch is reused
            self.assertFalse([x for x in report["cant_check"] if x.startswith("Same-transaction handoff")])

    def test_the_window_starts_when_trading_opens_not_at_the_mint(self):
        # liquidity goes in 450 s after the mint (150 blocks of 3 s): a window from the mint would end before it
        for streaming in (True, False):
            report = self.run_check(streaming=streaming, history=self.washed_history(opens=150))
            self.assertIn("Same-transaction handoff: 2 sells handed 4.0% of supply to 2 other wallets in the same "
                          "transaction within 3 s of launch; those wallets hold 4.0% now.", report["flags"], streaming)

    def test_a_trimmed_scan_reads_the_first_300_s_after_trading_opens_itself(self):
        reads = []
        filler = self.H.transfer("0x" + "d1" * 20, "0x" + "d2" * 20, 0, 10_000, "0x" + "13" * 32)
        history = self.washed_history() + [filler] * 150_001
        report = self.run_check(streaming=True, history=history, transfer_reads=reads)
        self.assertIn((self.H.MINT_BLOCK, self.H.MINT_BLOCK + 5 + 100), reads)
        self.assertIn("POOL_WASH_HANDOFF", [c["code"] for c in report["flag_codes"]])

    def test_a_scan_that_stopped_early_doesnt_know_when_trading_opened_and_says_so(self):
        report = self.run_check(streaming=True, history=self.washed_history(), replay_cap=2)
        self.assertNotIn("pool_wash", report["launch"])
        self.assertIn("Same-transaction handoff: couldn't tell when trading opened, so it wasn't checked.",
                      report["cant_check"])

    def test_liquidity_added_with_buys_in_one_transaction_is_not_a_sell(self):
        # the creator seeds the pool with 60% and the same transaction buys 2% each for 10 wallets sharing its funder
        h = self.H
        wallets = ["0x" + f"{0xe0 + n:02x}" * 20 for n in range(10)]
        history = ([h.transfer(cc.ZERO, h.CREATOR, 1_000, h.MINT_BLOCK, h.MINT_TX),
                    h.transfer(h.CREATOR, h.POOL, 600, h.MINT_BLOCK + 1, h.LP_TX)]
                   + [h.transfer(h.POOL, w, 20, h.MINT_BLOCK + 1, h.LP_TX) for w in wallets]
                   + [h.transfer(h.POOL, buyer, 10, h.MINT_BLOCK + 10 + i, "0x" + f"{20 + i:064x}")
                      for i, buyer in enumerate(h.BUYERS)])
        linked = mock.patch.object(cc, "pool_wash_funder", return_value=lambda rpc, wallet, **kwargs: h.FUNDER)
        for streaming in (True, False):
            with linked:
                report = self.run_check(streaming=streaming, history=history)
            self.assertNotIn("pool_wash", report["launch"], streaming)
            self.assertFalse([x for x in report["flags"] + report["cant_check"] if x.startswith("Same-transaction handoff")])

    def test_an_ordinary_launch_is_quiet(self):
        for streaming in (True, False):
            report = self.run_check(streaming=streaming)
            self.assertNotIn("pool_wash", report["launch"])
            self.assertNotIn("POOL_WASH_HANDOFF", [c["code"] for c in report["flag_codes"]])
            self.assertFalse([x for x in report["cant_check"] if x.startswith("Same-transaction handoff")])

    def test_an_rpc_error_is_said_and_the_report_stands(self):
        for streaming in (True, False):
            for error in (RuntimeError("eth_getLogs: busy"), TimeoutError("read timed out"),
                          cc.urllib.error.HTTPError("https://rpc.invalid", 413, "too large", None, None),
                          KeyError("from"), TypeError("'NoneType' object is not subscriptable"),
                          AttributeError("'list' object has no attribute 'lower'")):
                with mock.patch.object(cc.pool_wash, "check", side_effect=error):
                    report = self.run_check(streaming=streaming, history=self.washed_history())
                self.assertIn("Same-transaction handoff: couldn't read the first 300 s of trades, so it wasn't checked.",
                              report["cant_check"])
                self.assertNotIn("pool_wash", report["launch"])
                self.assertEqual(report["launch"]["early_buyers"], 6)
                self.assertTrue(report["verdict"])

    def test_the_module_couldnt_check_line_reaches_the_report(self):
        with mock.patch.object(cc.pool_wash, "check", return_value=(None, pw.CANT)):
            report = self.run_check(streaming=True, history=self.washed_history())
        self.assertIn(pw.CANT, report["cant_check"])


if __name__ == "__main__":
    unittest.main()
