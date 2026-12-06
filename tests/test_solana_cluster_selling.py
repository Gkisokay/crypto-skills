"""CREATOR_CLUSTER_SELLING on Solana.

No live Solana positive has been found yet (Dec 6 2026: the $LAUNCH, FOOD and NINU creators paid none of their launch
buyers), so the positives are synthetic jsonParsed transactions. The real negatives run recorded Helius replies
(trimmed to the fields the check reads) through plain_sends, paid_in, _first_funder, account_kinds and wallet_trades:
FOOD and NINU end to end on the creator side plus NINU's top funder; $LAUNCH only shows that its creator's sends are
all tips, rent or inside launch calls (live it is too busy to trace, a couldn't-check line). The funders of FOOD and
the other NINU funders weren't fetched. BRO and SPIN are the older fixtures.
"""
import gzip
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import cluster_selling as cs  # noqa: E402
import launch_check as cc  # noqa: E402
import solana_check as sc  # noqa: E402
import solana_cluster_selling as scs  # noqa: E402
import verdict  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
MINT = sc.b58encode(hashlib.sha256(b"mint").digest())
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
PUMP_PROGRAM = sc.PUMP
CURVE = sc.pda([b"bonding-curve", sc.b58decode(MINT)], PUMP_PROGRAM)
T0 = 1_800_000_000
SLOT0 = 400_000_000
SUPPLY = 1_000_000_000.0
NOW = T0 + 3 * 86400
URL = "https://mainnet.helius-rpc.com/?api-key=x"


def person(name):
    """A deterministic on-curve address."""
    n = 0
    while True:
        raw = hashlib.sha256(f"{name}:{n}".encode()).digest()
        if sc.on_curve(raw):
            return sc.b58encode(raw)
        n += 1


def ata(wallet):
    return sc.pda([sc.b58decode(wallet), sc.b58decode(TOKEN), sc.b58decode(MINT)], scs.ATA_PROGRAM)


CREATOR, FUNDER = person("creator"), person("funder")
KIDS = [person(f"kid{i}") for i in range(4)]


class Chain:
    """A tiny ledger: transactions in order, each a jsonParsed object with the addresses it touches."""

    def __init__(self):
        self.txs = []
        self.holdings = {}
        self.owners = {}  # address -> account owner for getMultipleAccounts; default System

    def _tx(self, ts, slot, signer, instructions, keys=(), balances=None):
        n = len(self.txs)
        sig = f"sig{n}"
        pre, post = [], []
        for owner, account, before, after in balances or []:
            pre.append({"mint": MINT, "owner": owner, "uiTokenAmount": {"uiAmount": before}})
            post.append({"mint": MINT, "owner": owner, "uiTokenAmount": {"uiAmount": after}})
        tx = {"slot": slot, "transactionIndex": n, "blockTime": ts,
              "transaction": {"signatures": [sig], "message": {
                  "accountKeys": [{"pubkey": signer, "signer": True}] + [{"pubkey": k, "signer": False} for k in keys],
                  "instructions": instructions}},
              "meta": {"err": None, "innerInstructions": [], "preTokenBalances": pre, "postTokenBalances": post}}
        tx["_touch"] = {signer, *keys} | {b[1] for b in balances or []}
        self.txs.append(tx)
        return tx

    def pay(self, ts, src, dst, lamports, extra_program=None):
        ins = [{"programId": sc.SYSTEM, "program": "system",
                "parsed": {"type": "transfer", "info": {"source": src, "destination": dst, "lamports": lamports}}}]
        if extra_program:
            ins.append({"programId": extra_program, "data": "x"})
        return self._tx(ts, SLOT0 + ts - T0, src, ins, keys=[dst])

    def trade(self, ts, wallet, amount, pool=CURVE, slot=None):
        """amount > 0 buys from the pool, < 0 sells into it."""
        held = self.holdings.get(wallet, 0.0)
        pool_held = self.holdings.get(pool, SUPPLY)
        self.holdings[wallet] = held + amount
        self.holdings[pool] = pool_held - amount
        return self._tx(ts, slot if slot is not None else SLOT0 + ts - T0, wallet,
                        [{"programId": PUMP_PROGRAM, "data": "x"}],
                        balances=[(wallet, ata(wallet), held, held + amount),
                                  (pool, "pool-vault", pool_held, pool_held - amount)])

    def fund_and_buy(self, ts, payer, wallet, lamports, amount):
        """One transaction: the payer sends the wallet SOL and the wallet, co-signing, buys amount from the curve."""
        held, pool_held = self.holdings.get(wallet, 0.0), self.holdings.get(CURVE, SUPPLY)
        self.holdings[wallet], self.holdings[CURVE] = held + amount, pool_held - amount
        tx = self._tx(ts, SLOT0 + ts - T0, payer, [
            {"programId": sc.SYSTEM, "program": "system",
             "parsed": {"type": "transfer", "info": {"source": payer, "destination": wallet, "lamports": lamports}}},
            {"programId": PUMP_PROGRAM, "data": "x"}],
            keys=[wallet], balances=[(wallet, ata(wallet), held, held + amount),
                                     (CURVE, "pool-vault", pool_held, pool_held - amount)])
        tx["transaction"]["message"]["accountKeys"][1]["signer"] = True
        return tx

    def send_coin(self, ts, src, dst, amount):
        a, b = self.holdings.get(src, 0.0), self.holdings.get(dst, 0.0)
        self.holdings[src], self.holdings[dst] = a - amount, b + amount
        return self._tx(ts, SLOT0 + ts - T0, src, [{"programId": TOKEN, "data": "x"}],
                        balances=[(src, ata(src), a, a - amount), (dst, ata(dst), b, b + amount)])

    def of(self, address, lo=None, hi=None):
        return [t for t in self.txs if address in t["_touch"]
                and (lo is None or t["blockTime"] >= lo) and (hi is None or t["blockTime"] <= hi)]


class FakeCall:
    def __init__(self, chain):
        self.chain = chain
        self.counts = {}
        self.deadlines = set()

    def __call__(self, method, params, deadline=None):
        self.counts[method] = self.counts.get(method, 0) + 1
        self.deadlines.add(deadline)
        if method == "getTransactionsForAddress":
            address, opts = params
            span = (opts.get("filters") or {}).get("blockTime") or {}
            txs = self.chain.of(address, span.get("gte"), span.get("lte"))
            start = int(opts.get("paginationToken") or 0)
            page = txs[start:start + opts["limit"]]
            token = str(start + opts["limit"]) if start + opts["limit"] < len(txs) else None
            if opts["transactionDetails"] == "signatures":
                page = [{"signature": t["transaction"]["signatures"][0], "slot": t["slot"],
                         "blockTime": t["blockTime"], "err": None} for t in page]
            return {"data": page, "paginationToken": token}
        if method == "getSignaturesForAddress":
            return [{"signature": t["transaction"]["signatures"][0], "err": None}
                    for t in reversed(self.chain.of(params[0]))][:params[1]["limit"]]
        if method == "getTransaction":  # a plain getTransaction reply has no transactionIndex
            tx = next(t for t in self.chain.txs if t["transaction"]["signatures"][0] == params[0])
            return {k: v for k, v in tx.items() if k != "transactionIndex"}
        if method == "getMultipleAccounts":
            return {"value": [{"owner": self.chain.owners.get(w, sc.SYSTEM)} for w in params[0]]}
        if method == "getTokenAccountsByOwner":
            amount = self.chain.holdings.get(params[0], 0.0)
            return {"value": [{"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": amount}}}}}}]}
        raise AssertionError(method)


def farm(chain, payer=FUNDER, lamports=40_000_000, extra_program=None):
    """The funder pays the creator first, then pays four kids 200 s before launch; each buys 3% at launch, two sell
    1% each a day later."""
    chain.pay(T0 - 86400 * 5, payer if payer != CREATOR else FUNDER, CREATOR, 1_000_000_000)
    for kid in KIDS:
        chain.pay(T0 - 200, payer, kid, lamports, extra_program)
    for kid in KIDS:
        chain.trade(T0, kid, 30_000_000.0)
    for kid in KIDS[:2]:
        chain.trade(T0 + 86400, kid, -10_000_000.0)


def report(early=()):
    return {"creator": CREATOR, "launch": {"ts": T0, "block": SLOT0, "early_buyer_wallets": sorted(early)},
            "extra_flags": [], "notes": []}


def run(chain, r=None, **kwargs):
    r = r or report()
    call = FakeCall(chain)
    result = scs.add_solana_cluster_selling(call, kwargs.pop("url", URL), r, MINT, TOKEN, SUPPLY, now=NOW, **kwargs)
    return r, result, call


class SyntheticLaunches(unittest.TestCase):
    def test_a_funder_farm_that_bought_and_sold_fires(self):
        chain = Chain()
        farm(chain)
        r, result, _ = run(chain)
        self.assertTrue(result["fires"], result)
        self.assertEqual((result["funded"], result["wallets"], result["market_wallets"]), (4, 4, 4))
        self.assertAlmostEqual(result["net"], 0.10)
        self.assertAlmostEqual(result["held"], 0.10)
        self.assertEqual(r["extra_flags"], [
            "Creator-linked wallets: 4 linked wallets (paid by the creator or a wallet that paid it before they "
            "first got the coin) took 10.0% of supply net of their sells and sold 17% of their take within 24 h of launch; they "
            "hold 10.0% now. No sells in the last 24 h; last sell 48 h ago. This looks like one operator spreading "
            "supply over several wallets."])
        self.assertEqual(verdict.flag_codes(r["extra_flags"])[0]["code"], "CREATOR_CLUSTER_SELLING")
        self.assertEqual(result["cant_check"], [])
        self.assertLessEqual(result["credits"], scs.CREDIT_CAP)

    def test_the_creator_paying_the_farm_fires_too(self):
        chain = Chain()
        farm(chain, payer=CREATOR)
        _r, result, _ = run(chain)
        self.assertTrue(result["fires"])

    def test_rent_sized_sends_arent_funding(self):
        chain = Chain()
        farm(chain, lamports=2_039_280)
        _r, result, call = run(chain)
        self.assertEqual((result["funded"], result["fires"]), (0, False))
        self.assertNotIn("getSignaturesForAddress", call.counts)

    def test_sol_moved_inside_a_program_call_isnt_funding(self):
        # pump.fun creator rewards, fees, tips inside swaps and migrations all ride on another program's call
        chain = Chain()
        farm(chain, extra_program=PUMP_PROGRAM)
        _r, result, _ = run(chain)
        self.assertEqual((result["funded"], result["fires"]), (0, False))

    def test_funding_and_buying_in_one_transaction_fires(self):
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for kid in KIDS:
            chain.fund_and_buy(T0, FUNDER, kid, 40_000_000, 30_000_000.0)
        _r, result, _ = run(chain)
        self.assertEqual((result["funded"], result["wallets"], result["fires"]), (4, 4, True))

    def test_a_co_signer_paid_inside_a_program_call_that_buys_nothing_isnt_funding(self):
        # like a create transaction that pays a co-signer: SOL moves inside a pump call, but the receiver buys nothing
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for kid in KIDS:
            tx = chain.fund_and_buy(T0 - 200, FUNDER, kid, 40_000_000, 0.0)
            tx["meta"]["preTokenBalances"], tx["meta"]["postTokenBalances"] = [], []
            chain.trade(T0, kid, 30_000_000.0)
        _r, result, _ = run(chain)
        self.assertEqual((result["funded"], result["fires"]), (0, False))

    def test_program_owned_and_off_curve_recipients_arent_people(self):
        chain = Chain()
        farm(chain)
        chain.owners[KIDS[0]] = PUMP_PROGRAM
        off = sc.pda([b"vault"], PUMP_PROGRAM)
        chain.pay(T0 - 100, FUNDER, off, 40_000_000)
        _r, result, _ = run(chain)
        self.assertEqual(result["funded"], 3)

    def test_two_wallets_dont_fire(self):
        chain = Chain()
        farm(chain)
        for kid in KIDS[2:]:
            chain.owners[kid] = PUMP_PROGRAM
        _r, result, _ = run(chain)
        self.assertEqual((result["market_wallets"], result["fires"]), (2, False))

    def test_a_wallet_paid_after_it_first_got_the_coin_isnt_linked(self):
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for kid in KIDS:
            chain.trade(T0, kid, 30_000_000.0)
        for kid in KIDS:
            chain.pay(T0 + 600, FUNDER, kid, 40_000_000)
        r, result, _ = run(chain)
        self.assertEqual((result["paid_after"], result["wallets"], result["fires"]), (4, 0, False))
        self.assertIn("got the coin before the creator's side paid them", " ".join(result["notes"]))

    def test_a_bundle_that_funds_then_buys_in_one_slot_fires(self):
        # a Jito bundle: the funder's send and each kid's buy share a slot; the kids' token-account reads are single
        # getTransaction replies, which carry no transactionIndex
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for kid in KIDS:
            chain.pay(T0, FUNDER, kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        _r, result, call = run(chain)
        self.assertIn("getTransaction", call.counts)
        self.assertEqual((result["paid_after"], result["wallets"], result["fires"]), (0, 4, True))

    def test_coin_got_directly_isnt_a_buy(self):
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        chain.trade(T0, CREATOR, 200_000_000.0)
        for kid in KIDS:
            chain.pay(T0 - 200, FUNDER, kid, 40_000_000)
            chain.send_coin(T0 + 10, CREATOR, kid, 30_000_000.0)
        _r, result, _ = run(chain)
        self.assertEqual((result["market_wallets"], result["fires"]), (0, False))
        self.assertAlmostEqual(result["held_direct"], 0.12)

    def test_sends_outside_the_window_dont_count(self):
        chain = Chain()
        farm(chain)
        early = Chain()
        early.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for kid in KIDS:
            early.pay(T0 - cs.WINDOW_BEFORE_S - 60, FUNDER, kid, 40_000_000)
        early.txs += [t for t in chain.txs if t["blockTime"] >= T0]
        early.holdings = chain.holdings
        _r, result, _ = run(early)
        self.assertEqual(result["funded"], 0)

    def test_a_busy_root_counts_only_its_window(self):
        # the funder was busy long ago (a serial deployer is busy for life) but quiet inside the window: still traced
        chain = Chain()
        for i in range(scs.MAX_ROOT_WINDOW_TXS + 50):
            chain.pay(T0 - 30 * 86400 + i, FUNDER, person(f"old{i}"), 40_000_000)
        farm(chain)
        _r, result, _ = run(chain)
        self.assertTrue(result["fires"])

    def test_a_root_busy_inside_the_window_isnt_traced(self):
        chain = Chain()
        farm(chain)
        for i in range(scs.MAX_ROOT_WINDOW_TXS):
            chain.pay(T0 - 3600 + i, FUNDER, person(f"busy{i}"), 1_000)
        _r, result, call = run(chain)
        self.assertFalse(result["fires"])
        self.assertIn("a wallet that paid the creator has 504 transactions between 48 h before launch and 24 h after "
                      "(over 500), so its sends weren't traced.", " ".join(result["notes"]))
        self.assertLessEqual(result["credits"], 60)

    def test_a_busy_creator_is_a_cant_check_line_even_when_the_funder_was_traced(self):
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        for i in range(scs.MAX_ROOT_WINDOW_TXS + 1):
            chain.pay(T0 - 3600 + i, CREATOR, person(f"busy{i}"), 1_000)
        _r, result, _ = run(chain)
        self.assertEqual(result["fires"], False)
        self.assertIn("Creator-linked wallets: couldn't check: the creator's own sends weren't traced: 501 transactions "
                      "between 48 h before launch and 24 h after (over 500).", result["cant_check"])
        self.assertNotIn(cs.NO_ROOT, result["cant_check"])

    def test_short_pages_with_a_token_left_are_a_cant_check_line(self):
        chain = Chain()
        farm(chain)
        for i in range(150):
            chain.pay(T0 - 3600 + i, CREATOR, person(f"tip{i}"), 1_000)

        class Short(FakeCall):
            def __call__(self, method, params, deadline=None):
                reply = super().__call__(method, params, deadline)
                if method == "getTransactionsForAddress" and params[1]["transactionDetails"] == "full" \
                        and params[0] == CREATOR and params[1]["limit"] == scs.PAGE:
                    start = int(params[1].get("paginationToken") or 0)
                    reply = {"data": reply["data"][:50], "paginationToken": str(start + 50)}
                return reply

        result = scs.add_solana_cluster_selling(Short(chain), URL, report(), MINT, TOKEN, SUPPLY, now=NOW)
        self.assertIn("Creator-linked wallets: couldn't check all of the creator's sends: its window pages came back "
                      "short (100 of 150 transactions read), so the linked count is a floor.", result["cant_check"])

    def test_a_busy_creator_with_no_funder_doesnt_claim_it_was_traced(self):
        chain = Chain()
        for i in range(scs.MAX_ROOT_WINDOW_TXS + 1):
            chain.pay(T0 - 3600 + i, CREATOR, person(f"busy{i}"), 1_000)
        _r, result, _ = run(chain)
        self.assertEqual(result["notes"], [])
        self.assertEqual(len(result["cant_check"]), 1)
        self.assertIn("the creator's own sends weren't traced", result["cant_check"][0])

    def test_spent_credits_are_a_cant_check_line_not_silence(self):
        chain = Chain()
        farm(chain)
        with mock.patch.object(scs, "CREDIT_CAP", 45):
            _r, result, _ = run(chain)
        self.assertTrue(result["capped"])
        self.assertTrue(any("credit Helius budget for this check ran out" in x for x in result["cant_check"]),
                        result["cant_check"])
        self.assertLessEqual(result["credits"], 45)

    def test_a_drip_seller_is_cut_short_with_a_note(self):
        chain = Chain()
        farm(chain)
        for i in range(scs.MAX_WALLET_PAGES * scs.PAGE + 5):
            chain.trade(T0 + 2 * 86400 + i, KIDS[0], -1.0)
        _r, result, _ = run(chain)
        self.assertTrue(result["fires"])
        self.assertIn("1 linked wallet had more than 300 coin transactions", " ".join(result["notes"]))

    def test_a_deadline_is_a_cant_check_line(self):
        chain = Chain()
        farm(chain)
        ticks = iter(range(0, 10_000, 100))
        _r, result, _ = run(chain, clock=lambda: next(ticks))
        self.assertIn(scs.OUT_OF_TIME, result["cant_check"])

    def test_every_read_carries_the_trace_deadline(self):
        chain = Chain()
        farm(chain)
        _r, _result, call = run(chain, clock=lambda: 1000.0)
        self.assertEqual(call.deadlines, {1000.0 + scs.TRACE_SECONDS})

    def test_a_request_timeout_before_the_deadline_isnt_time_running_out(self):
        import socket
        for error in (TimeoutError("read timed out"), socket.timeout("timed out")):
            with self.subTest(error=type(error).__name__):
                chain = Chain()
                farm(chain)

                class Slow(FakeCall):
                    def __call__(self, method, params, deadline=None):
                        if method == "getMultipleAccounts":
                            raise error
                        return super().__call__(method, params, deadline)

                result = scs.add_solana_cluster_selling(Slow(chain), URL, report(), MINT, TOKEN, SUPPLY, now=NOW,
                                                        clock=lambda: 0.0)
                self.assertEqual(result["cant_check"], [scs.REQUEST_TIMED_OUT])

    def test_an_rpc_error_is_a_cant_check_line(self):
        chain = Chain()
        farm(chain)

        class Broken(FakeCall):
            def __call__(self, method, params, deadline=None):
                if method == "getMultipleAccounts":
                    raise RuntimeError("boom")
                return super().__call__(method, params, deadline)

        r = report()
        result = scs.add_solana_cluster_selling(Broken(chain), URL, r, MINT, TOKEN, SUPPLY, now=NOW)
        self.assertIn("Creator-linked wallets: couldn't finish the creator/funder trace (RuntimeError).",
                      result["cant_check"])

    def test_a_plan_without_the_history_method_says_so(self):
        for message in ("getTransactionsForAddress: {'code': -32601, 'message': 'Method not found'}",
                        "getTransactionsForAddress: {'code': -32403, 'message': 'This method is not available on "
                        "your current plan. Please upgrade.'}"):
            with self.subTest(message=message):
                chain = Chain()
                farm(chain)

                class Free(FakeCall):
                    def __call__(self, method, params, deadline=None):
                        if method == "getTransactionsForAddress":
                            raise RuntimeError(message)
                        return super().__call__(method, params, deadline)

                result = scs.add_solana_cluster_selling(Free(chain), URL, report(), MINT, TOKEN, SUPPLY, now=NOW)
                self.assertEqual(result["cant_check"], [scs.NO_HISTORY_METHOD])

    def test_an_unexpected_reply_shape_is_a_cant_check_line(self):
        shapes = {"getTransactionsForAddress": [], "getSignaturesForAddress": {"value": []},
                  "getTransaction": ["not", "a", "transaction"]}
        for bad_method, reply in shapes.items():
            with self.subTest(method=bad_method):
                chain = Chain()
                chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
                for kid in KIDS:
                    chain.pay(T0 - 200, FUNDER, kid, 40_000_000)
                    chain.trade(T0, kid, 30_000_000.0)

                class Odd(FakeCall):
                    def __call__(self, method, params, deadline=None):
                        if method == bad_method:
                            return reply
                        return super().__call__(method, params, deadline)

                result = scs.add_solana_cluster_selling(Odd(chain), URL, report(), MINT, TOKEN, SUPPLY, now=NOW)
                self.assertEqual(result["cant_check"], [
                    f"Creator-linked wallets: couldn't finish the creator/funder trace (a {bad_method} reply had an "
                    "unexpected shape), so the linked count is a floor."])

    def test_malformed_inner_instructions_or_account_items_are_a_cant_check_line(self):
        cases = {"getTransactionsForAddress": lambda chain: chain.txs[0]["meta"].update(innerInstructions=["x"]),
                 "getMultipleAccounts": lambda chain: None}
        for bad_method, spoil in cases.items():
            with self.subTest(method=bad_method):
                chain = Chain()
                farm(chain)
                spoil(chain)

                class Odd(FakeCall):
                    def __call__(self, method, params, deadline=None):
                        reply = super().__call__(method, params, deadline)
                        if method == "getMultipleAccounts" and bad_method == method:
                            reply["value"][0] = "not an account"
                        return reply

                result = scs.add_solana_cluster_selling(Odd(chain), URL, report(), MINT, TOKEN, SUPPLY, now=NOW)
                self.assertEqual(result["cant_check"], [
                    f"Creator-linked wallets: couldn't finish the creator/funder trace (a {bad_method} reply had an "
                    "unexpected shape), so the linked count is a floor."])

    def test_no_helius_no_creator_or_no_launch_say_so(self):
        chain = Chain()
        _r, result, call = run(chain, url="https://api.mainnet-beta.solana.com")
        self.assertEqual((result["cant_check"], call.counts), ([scs.NO_HELIUS], {}))
        r = report()
        r["creator"] = None
        _r, result, _ = run(chain, r=r)
        self.assertEqual(result["cant_check"], [cs.NO_ROOT])
        r = report()
        r["launch"] = {}
        _r, result, _ = run(chain, r=r)
        self.assertEqual(result["cant_check"], [cs.NO_LAUNCH])

    def test_an_unknown_funder_is_a_note(self):
        chain = Chain()
        chain.trade(T0 - 86400, CREATOR, 1.0)  # its first transaction is its own
        for kid in KIDS:
            chain.pay(T0 - 200, CREATOR, kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        _r, result, _ = run(chain)
        self.assertIn("Creator-linked wallets: the creator's funder is unknown, so only the creator was traced.",
                      result["notes"])
        self.assertTrue(result["fires"])

    def fan_in(self, payer_of_kids):
        """Five wallets fund the creator inside the window, the first with the least; one of them pays the kids."""
        chain = Chain()
        payers = [person(f"fan{i}") for i in range(5)]
        for payer, lamports in zip(payers, (50_000_000, 500_000_000, 300_000_000, 200_000_000, 100_000_000)):
            chain.pay(T0 - 3000, payer, CREATOR, lamports)
        for kid in KIDS:
            chain.pay(T0 - 200, payers[payer_of_kids], kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        return run(chain)

    def test_a_fan_in_traces_the_most_paid_senders(self):
        _r, result, _ = self.fan_in(2)
        self.assertTrue(result["fires"], result)
        self.assertLessEqual(result["credits"], scs.CREDIT_CAP)

    def test_a_wallet_that_pays_the_creator_after_launch_isnt_its_funder(self):
        # a tip, donation or promo fee after launch: the payer's own pre-funded snipers aren't the creator's side
        chain = Chain()
        whale = person("whale")
        chain.trade(T0 - 86400, CREATOR, 1.0)  # its first transaction is its own
        for kid in KIDS:
            chain.pay(T0 - 600, whale, kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        chain.pay(T0 + 7200, whale, CREATOR, 100_000_000)
        _r, result, _ = run(chain)
        self.assertEqual((result["funded"], result["fires"]), (0, False))

    def first_funder_and_fan_in(self, payer_of_kids):
        """FUNDER pays the creator 1 SOL in its first transaction; three others pay it more before launch."""
        chain = Chain()
        chain.pay(T0 - 86400 * 5, FUNDER, CREATOR, 1_000_000_000)
        payers = [person(f"big{i}") for i in range(3)]
        for payer, lamports in zip(payers, (4_000_000_000, 3_000_000_000, 2_000_000_000)):
            chain.pay(T0 - 3000, payer, CREATOR, lamports)
        payer = FUNDER if payer_of_kids is None else payers[payer_of_kids]
        for kid in KIDS:
            chain.pay(T0 - 200, payer, kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        return run(chain)

    def test_the_first_funder_is_traced_even_when_others_paid_more(self):
        _r, result, _ = self.first_funder_and_fan_in(None)
        self.assertTrue(result["fires"], result)

    def test_the_first_funder_leaves_the_top_paid_senders_traced(self):
        for rank in (0, 1):
            with self.subTest(rank=rank):
                _r, result, _ = self.first_funder_and_fan_in(rank)
                self.assertTrue(result["fires"], result)

    def test_the_first_funder_ranks_by_the_most_it_paid(self):
        funded_by = (FUNDER, 5_000_000_000)
        payers = {FUNDER: 10_000_000, KIDS[0]: 3_000_000_000, KIDS[1]: 2_000_000_000, KIDS[2]: 1_000_000_000}
        self.assertEqual(scs.pick_roots(payers, funded_by), [FUNDER, KIDS[0], KIDS[1]])
        self.assertEqual(scs.pick_roots(payers, None), [KIDS[0], KIDS[1], KIDS[2]])

    def test_a_fan_in_traces_at_most_three_senders(self):
        _r, result, _ = self.fan_in(4)
        self.assertEqual((result["funded"], result["fires"]), (0, False))

    def test_a_fee_payer_that_sent_no_sol_isnt_the_funder(self):
        chain = Chain()
        stranger = person("stranger")
        chain._tx(T0 - 86400, T0 - 86400, stranger, [{"programId": PUMP_PROGRAM, "data": "x"}], keys=[CREATOR])
        for kid in KIDS:
            chain.pay(T0 - 200, stranger, kid, 40_000_000)
            chain.trade(T0, kid, 30_000_000.0)
        _r, result, _ = run(chain)
        self.assertIn("Creator-linked wallets: the creator's funder is unknown, so only the creator was traced.",
                      result["notes"])
        self.assertEqual((result["funded"], result["fires"]), (0, False))

    def test_trades_are_counted_by_owner(self):
        chain = Chain()
        wallet = KIDS[0]
        tx = chain.trade(T0, wallet, 5.0)
        tx["meta"]["preTokenBalances"].append({"mint": MINT, "owner": wallet, "uiTokenAmount": {"uiAmount": 0.0}})
        tx["meta"]["postTokenBalances"].append({"mint": MINT, "owner": wallet, "uiTokenAmount": {"uiAmount": 2.0}})
        row, first = scs.wallet_trades([tx], wallet, MINT, T0)
        self.assertEqual((row[0], row[1], first), (1, 7.0, (tx["slot"], 0)))


class MissingMethod(unittest.TestCase):
    def requests_for(self, error):
        rpc = cc.Rpc("u", 100, 1)
        sent = []

        def request(url, body, deadline=None, retry_hook=None):
            sent.append(body)
            return {"jsonrpc": "2.0", "id": 1, "error": error}

        rpc._request = request
        with mock.patch.object(rpc, "_retry_sleep"), self.assertRaises(RuntimeError) as raised:
            rpc.call("getTransactionsForAddress", [CREATOR, {}])
        return len(sent), str(raised.exception)

    def test_a_missing_method_fails_at_once(self):
        for error in ({"code": -32601, "message": "Method not found"}, {"code": -32600, "message": "method not found"}):
            with self.subTest(error=error):
                count, message = self.requests_for(error)
                self.assertEqual(count, 1)
                self.assertTrue(scs._no_history_method(RuntimeError(message)))

    def test_other_errors_still_retry(self):
        for error in ({"code": -32000, "message": "throttled"}, {"code": -32603, "message": "internal error"}):
            with self.subTest(error=error):
                self.assertEqual(self.requests_for(error)[0], 6)


class RecordedNegatives(unittest.TestCase):
    def real(self):
        with gzip.open(FIX / "solana_cluster_selling_negatives.json.gz", "rt", encoding="utf-8") as handle:
            return json.load(handle)

    def test_food_and_ninu_run_the_real_path_and_stay_silent(self):
        # the creators' own window transactions (3 h before launch to 24 h after), the owners of the wallets they
        # paid, FOOD's first 100 mint transactions and the window of NINU's top-ranked funder, all as Helius sent them
        d = self.real()
        expect = {"food": {"paid": 4, "payers": 11, "first_funder": False},
                  "ninu": {"paid": 1, "payers": 10, "first_funder": True}}
        for name, want in expect.items():
            with self.subTest(name=name):
                coin = d[name]
                txs, creator, mint = coin["window_txs"], coin["creator"], coin["mint"]
                lo, hi = coin["t0"] - cs.WINDOW_BEFORE_S, coin["t0"] + cs.WINDOW_AFTER_S
                payers = scs.paid_in([t for t in txs if t["blockTime"] <= coin["t0"]], creator)
                self.assertEqual(len(payers), want["payers"])  # a fan-in of equal payments, as Proxima advises
                funded_by = scs._first_funder(lambda m, p, deadline=None: {"data": txs[:1]}, creator)
                roots = scs.pick_roots(payers, funded_by)
                self.assertEqual(bool(funded_by), want["first_funder"])
                self.assertTrue(not funded_by or funded_by[0] in roots)
                sent = scs.plain_sends(txs, creator, mint)
                if coin.get("funder_window_txs"):
                    funder_sends = scs.plain_sends(coin["funder_window_txs"], roots[0], mint)
                    self.assertEqual({row["to"] for row in funder_sends}, {creator})  # it paid only the creator
                    sent += funder_sends
                funded = cs.funded_recipients(sent, lo, hi, {creator, *roots}, scs.MIN_LAMPORTS)
                funded = {w: b for w, b in funded.items() if not scs._is_program(w)}
                kinds = sc.account_kinds(
                    lambda m, p: {"value": [None if coin["owners"][w] is None else {"owner": coin["owners"][w]}
                                            for w in p[0]]}, sorted(funded))
                people = {w: b for w, b in funded.items() if kinds[w] == "person"}
                self.assertEqual(len(people), want["paid"])
                self.assertFalse(set(people) & set(coin["buyers"]))
                rows, first = {}, {}
                for w in people:
                    rows[w], got = scs.wallet_trades(coin.get("mint_txs") or [], w, mint, coin["t0"])
                    if got is not None:
                        first[w] = got
                trades = cs.TradeStats(set(), 0)
                trades.rows, trades.first_receive = rows, first
                found = cs.assess(people, trades, {}, coin["supply"], set(coin["buyers"]))
                self.assertEqual((found["wallets"], found["fires"]), (0, False))

    def test_launch_creator_sends_are_all_tips_rent_or_inside_program_calls(self):
        # $LAUNCH's creator is a serial deployer (1,000+ transactions in the window, so live it is a couldn't-check
        # line); on its first 100 window transactions none of 83 System sends is a plain send of 0.003+ SOL: they are
        # sub-rent payments to new launch accounts, tips, or ride inside launch transactions
        coin = self.real()["launch"]
        txs, creator = coin["window_txs"], coin["creator"]
        raw = [i for t in txs for i in scs._instructions(t) if i.get("programId") == sc.SYSTEM
               and i["parsed"]["type"] == "transfer" and i["parsed"]["info"].get("source") == creator]
        self.assertEqual(len(raw), 83)
        self.assertEqual(scs.plain_sends(txs, creator, coin["mint"]), [])
        self.assertEqual(len(scs.paid_in(txs, creator)), 13)

    def test_bro_and_spin_stay_silent(self):
        for name in ("solana_bro.json", "solana_spin.json"):
            with self.subTest(name=name):
                d = json.loads((FIX / name).read_text())
                kinds = {w: k for w, k in d["owner_kinds"].items()}
                txs = d["txs"]
                creator = sc.fee_payer(txs[0])
                t0 = txs[0]["blockTime"]
                launch_total = sc.launch_supply(d["supply_ui"], txs, d["mint"], kinds)
                bought, _, _, _, _, _ = sc.early_flows(txs, d["mint"], kinds, t0)
                early = {w for w, x in bought.items() if x > 0}
                sends = [row for row in scs.plain_sends(txs, creator)]
                funded = cs.funded_recipients(sends, t0 - cs.WINDOW_BEFORE_S, t0 + cs.WINDOW_AFTER_S, {creator},
                                              scs.MIN_LAMPORTS)
                rows, first = {}, {}
                for w in funded:
                    rows[w], first[w] = scs.wallet_trades(txs, w, d["mint"], t0)
                trades = cs.TradeStats(set(), 0)
                trades.rows, trades.first_receive = rows, {w: f for w, f in first.items() if f}
                found = cs.assess(funded, trades, {}, launch_total, early)
                self.assertFalse(found["fires"])


class Wiring(unittest.TestCase):
    def test_check_solana_runs_the_stage_and_reports_its_lines(self):
        creator = CREATOR
        create = {"slot": SLOT0, "blockTime": T0, "transaction": {"signatures": ["s0"], "message": {
            "accountKeys": [{"pubkey": creator, "signer": True}], "instructions": []}},
            "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []}}

        class Rpc:
            url = URL

            def __init__(self, *args, **kwargs):
                pass

            def call(self, method, params, deadline=None):
                if deadline is not None:
                    seen["deadline"] = deadline
                if method == "getAccountInfo":
                    return {"value": {"owner": TOKEN, "data": {"parsed": {"info": {"supply": "1000", "decimals": 0}}}}}
                if method == "getTransaction":
                    return create
                if method in ("getTokenLargestAccounts", "getMultipleAccounts", "getTokenAccountsByOwner"):
                    return {"value": []}
                raise AssertionError((method, params))

        seen = {}

        def stage(call, url, r, mint, token_program, supply, **kwargs):
            seen.update(url=url, mint=mint, token_program=token_program, supply=supply, creator=r.get("creator"))
            call("getTokenAccountsByOwner", [creator, {"mint": mint}, {"encoding": "jsonParsed"}], deadline=12.5)
            r["extra_flags"].append("Creator-linked wallets: 3 linked wallets (test).")
            r["cluster_selling"] = {"notes": ["cluster note"], "cant_check": ["cluster cant"]}
            return r["cluster_selling"]

        import creator as creator_checks
        import creator_network
        with mock.patch.object(cc, "Rpc", Rpc), \
                mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(sc, "launch_sigs", return_value=([{"signature": "s0", "blockTime": T0}], False)), \
                mock.patch.object(sc, "launch_txs", return_value=[create]), \
                mock.patch.object(sc.solana_traps, "mint_trap_findings", return_value=([], [], [])), \
                mock.patch.object(sc.solana_liquidity, "apply_solana_checks",
                                  return_value={"flags": [], "notes": [], "cant_check": []}), \
                mock.patch.object(creator_checks, "add_solana_creator_checks", return_value=[]), \
                mock.patch.object(sc.holder_patterns, "solana_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(creator_network, "add_solana_creator_network"), \
                mock.patch.object(scs, "add_solana_cluster_selling", side_effect=stage):
            out = sc.check_solana(cc, MINT, None)

        self.assertEqual(seen, {"url": URL, "mint": MINT, "token_program": TOKEN, "supply": 1000.0,
                                "creator": creator, "deadline": 12.5})
        self.assertIn("cluster note", out["notes"])
        self.assertIn("cluster cant", out["cant_check"])
        self.assertIn("CREATOR_CLUSTER_SELLING", [x["code"] for x in out["flag_codes"]])


if __name__ == "__main__":
    unittest.main()
