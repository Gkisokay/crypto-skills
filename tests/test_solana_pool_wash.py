"""POOL_WASH_HANDOFF on Solana (solana_pool_wash.py).

Two shapes. Same transaction (the EVM rule): the seller signs, its coin goes into the curve or pool, and the curve or
pool hands coin to another wallet in that transaction. Distinct transactions (Solana only): the seller sells, and other
wallets buy from the curve or pool in their own transactions within 2 slots of a 1%+ sell, each paid by a transaction
touching the coin that the seller signed at or before its buy (or sharing a first funder that isn't busy with the
seller or creator).

$LAUNCH is real chain data (Dec 6 2026, a Raydium LaunchLab coin): the 30% wallet sold it all two slots after the
create, and its sell transaction paid the three wallets that bought 29.15% at the next three indices. (Four slots later
one of those three sold 1.98% and paid a wallet that bought 1.91%; that pair is left out because the buyer's account
couldn't be confirmed as System-owned.) The rest are
synthetic transactions in the jsonParsed shape, the first page of the $BEAR and $NINU launch windows (real chain data,
Dec 6 2026, with instructions), and the BRO, SPIN and ANTITRUMP launch windows already in fixtures.
"""
import gzip
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import launch_check  # noqa: E402
import pool_wash  # noqa: E402
import solana_check  # noqa: E402
import solana_pool_wash as spw  # noqa: E402
import verdict  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
MINT = "Coin" + "1" * 40
QUOTE = "So11111111111111111111111111111111111111112"  # wrapped SOL
POOL = "Pool" + "1" * 40
SUPPLY = 1_000_000_000.0
DEC = 6
T0 = 1_800_000_000


def load(name):
    if name.endswith(".gz"):
        with gzip.open(FIX / name, "rt") as f:
            return json.load(f)
    return json.loads((FIX / name).read_text())


def acct(owner, mint=MINT, n=0):
    return f"{owner}:{mint[:5]}:{n}"


def xfer(src, dst, amount, authority=None, mint=MINT, src_n=0, dst_n=0, fee=None):
    """A parsed SPL token transfer of `amount` (ui) between the token accounts of two owners."""
    info = {"source": acct(src, mint, src_n), "destination": acct(dst, mint, dst_n), "authority": authority or src,
            "mint": mint,
            "tokenAmount": {"amount": str(round(amount * 10 ** DEC)), "decimals": DEC, "uiAmount": amount}}
    kind = "transferChecked"
    if fee is not None:
        kind = "transferCheckedWithFee"
        info["feeAmount"] = {"amount": str(round(fee * 10 ** DEC)), "decimals": DEC, "uiAmount": fee}
    return {"program": "spl-token", "programId": "Tokenz", "parsed": {"type": kind, "info": info}}


def sol(src, dst, lamports=50_000_000):
    return {"program": "system", "programId": "11111111111111111111111111111111",
            "parsed": {"type": "transfer", "info": {"source": src, "destination": dst, "lamports": lamports}}}


def rent(src, owner, mint=QUOTE):
    """The seller paying for a token account another wallet owns (createAccount + initializeAccount3)."""
    return [{"program": "system", "parsed": {"type": "createAccount", "info": {
                "source": src, "newAccount": acct(owner, mint), "lamports": 2_039_280, "owner": "Token"}}},
            {"program": "spl-token", "parsed": {"type": "initializeAccount3", "info": {
                "account": acct(owner, mint), "mint": mint, "owner": owner}}}]


def swap(inner):
    """An AMM instruction with its token moves as inner instructions."""
    return {"programId": "Amm111", "inner": inner}


def tx(slot, index, signers, balances, ixs=None, t=None, others=()):
    """balances: {(owner, mint, n): (pre, post)} in ui units; ixs None leaves the instructions out."""
    keys = [{"pubkey": s, "signer": True} for s in signers]
    pre, post = [], []
    for (owner, mint, n), (a, b) in balances.items():
        keys.append({"pubkey": acct(owner, mint, n), "signer": False})
        i = len(keys) - 1
        for side, amount in ((pre, a), (post, b)):
            if amount is not None:
                side.append({"accountIndex": i, "mint": mint, "owner": owner,
                             "uiTokenAmount": {"amount": str(round(amount * 10 ** DEC)), "decimals": DEC,
                                               "uiAmount": amount}})
    keys += [{"pubkey": k, "signer": False} for k in others]
    message = {"accountKeys": keys}
    meta = {"err": None, "preTokenBalances": pre, "postTokenBalances": post}
    if ixs is not None:
        outer, inner = [], []
        for n, ix in enumerate(ixs):
            if "inner" in ix:
                inner.append({"index": n, "instructions": ix["inner"]})
                ix = {"programId": ix["programId"]}
            outer.append(ix)
        message["instructions"] = outer
        meta["innerInstructions"] = inner
    return {"slot": slot, "transactionIndex": index, "blockTime": T0 + (t if t is not None else (slot - 100) // 3),
            "transaction": {"signatures": [f"sig{slot}-{index}"], "message": message}, "meta": meta}


def pct(x):
    return x / 100 * SUPPLY


def create():
    """The create transaction: the whole supply minted to the pool, then the creator buys 1%."""
    return tx(100, 0, ["Creator"], {("Pool", MINT, 0): (None, pct(99)), ("Creator", MINT, 0): (None, pct(1))},
              [xfer("Pool", "Creator", pct(1), authority="Pool")])


def buy(slot, index, wallet, share, pool_before=50.0, payer=None, ixs=None):
    ixs = ixs if ixs is not None else [swap([xfer("Pool", wallet, pct(share), authority="Pool")])]
    return tx(slot, index, [payer or wallet], {("Pool", MINT, 0): (pct(pool_before), pct(pool_before - share)),
                                               (wallet, MINT, 0): (None, pct(share))}, ixs)


def sell(slot, index, wallet, share, extra=(), pool_before=50.0, had=None, balances=None):
    had = share if had is None else had
    return tx(slot, index, [wallet], {("Pool", MINT, 0): (pct(pool_before), pct(pool_before + share)),
                                      (wallet, MINT, 0): (pct(had), pct(had - share)), **(balances or {})},
              [swap([xfer(wallet, "Pool", pct(share))])] + list(extra))


def handoff(slot, index, seller, share, receiver, got=None, fee=None, t=None):
    """Troy-shaped: the seller signs, its coin goes into the pool, and the pool hands coin to another wallet."""
    got = share if got is None else got
    sent = got + (fee or 0)
    return tx(slot, index, [seller], {("Pool", MINT, 0): (pct(50), pct(50 + share - sent)),
                                      (seller, MINT, 0): (pct(share), 0.0),
                                      (receiver, MINT, 0): (None, pct(got))},
              [swap([xfer(seller, "Pool", pct(share)),
                     xfer("Pool", receiver, pct(sent), authority="Pool", fee=pct(fee) if fee else None)])], t=t)


KINDS = {"Pool": "program", "Router": "program", "Vault": "program"}


def kinds(*people):
    out = dict(KINDS)
    out.update({p: "person" for p in people + ("Creator",)})
    return out


def run(txs, people, **kw):
    kw.setdefault("read_until", T0 + spw.WINDOW_S)
    if kw.get("funder") is not None:
        kw.setdefault("busy", lambda wallet: False)
    return spw.check(txs, MINT, kinds(*people), SUPPLY, creator="Creator", **kw)


def token_2022(txs):
    """The same transactions with every SPL token instruction parsed as Token-2022's."""
    for t in txs:
        groups = [t["transaction"]["message"].get("instructions") or []]
        groups += [g["instructions"] for g in t["meta"].get("innerInstructions") or []]
        for ix in (ix for g in groups for ix in g):
            if ix.get("program") == "spl-token":
                ix["program"] = "spl-token-2022"
    return txs


def paid_sell(slot, index, seller, share, buyers, quote=True, rent_paid=True):
    extra, balances = [], {}
    for b in buyers:
        if rent_paid:
            extra += rent(seller, b)
        if quote:
            extra.append(xfer(seller, b, 40.0, mint=QUOTE))
            balances[(b, QUOTE, 0)] = (None, 40.0)
    return sell(slot, index, seller, share, extra, balances=balances)


class LaunchRealChain(unittest.TestCase):
    def setUp(self):
        self.d = load("solana_pool_wash_launch.json")

    def check(self, txs=None, **kw):
        d = self.d
        txs = txs or d["txs"]
        kw.setdefault("read_until", txs[0]["blockTime"] + 300)
        return spw.check(txs, d["mint"], d["owner_kinds"], d["supply_ui"], creator=d["creator"], **kw)

    def test_the_sell_that_paid_three_buyers_fires(self):
        # the first three slots: the 30% wallet's sell and the three buys it paid for, at the next three indices
        txs = [t for t in self.d["txs"] if t["slot"] <= self.d["txs"][0]["slot"] + 2]
        found, lines = self.check(txs, holding=lambda wallet: 0.0)
        self.assertEqual(lines, [])
        self.assertEqual(found["rule"], "paid")
        self.assertEqual((found["handoffs"], found["receivers"], found["sells"]), (3, 3, 1))
        self.assertAlmostEqual(found["handed_share"], 0.29150, places=4)
        self.assertAlmostEqual(found["sold_share"], 0.30000, places=4)
        self.assertTrue(found["exact"] and found["from_sell_tx"])
        self.assertEqual(spw.flag_text(found),
                         "Paid handoff: the seller's own transaction paid 3 wallets that bought 29.2% of "
                         "supply within 2 slots of its sell of 30.0%, within 1 s of launch; those wallets hold 0.0% "
                         "now.")
        self.assertEqual(verdict.flag_codes([spw.flag_text(found)])[0]["code"], "POOL_WASH_HANDOFF")

    def test_the_whole_window_finds_the_same_three(self):
        found, lines = self.check(holding=lambda wallet: 0.0)
        self.assertEqual(lines, [])
        self.assertEqual((found["handoffs"], found["receivers"], found["sells"], found["sellers"]), (3, 3, 1, 1))
        self.assertAlmostEqual(found["handed_share"], 0.29150, places=4)

    def test_the_same_transaction_rule_alone_finds_nothing(self):
        d = self.d
        self.assertEqual(spw.scan(d["txs"], d["mint"], d["owner_kinds"])["pairs"], [])

    def test_both_rules_map_to_the_pool_wash_code_with_their_own_verdict(self):
        paid = self.check([t for t in self.d["txs"] if t["slot"] <= self.d["txs"][0]["slot"] + 2])[0]
        same = run([create(), handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")],
                   ("S1", "S2", "R1", "R2"))[0]
        for found, words in ((paid, "a wallet sold into the pool while wallets it paid or shares a funder with "
                                    "bought within 2 slots"),
                             (same, "handed the coin to other wallets in the same transaction")):
            text = spw.flag_text(found)
            self.assertEqual(verdict.flag_codes([text])[0]["code"], "POOL_WASH_HANDOFF")
            primary = verdict.primary_flag(["Creator wallet holds 14.0% of supply.", text])
            self.assertEqual((primary["code"], primary["severity"]), ("POOL_WASH_HANDOFF", 3))
            self.assertIn(words, primary["verdict"])
        self.assertTrue(spw.flag_text(paid).startswith("Paid handoff: "))
        for line in (spw.NO_FUNDER, spw.NOT_FOUND_BUYERS):
            self.assertTrue(line.startswith("Paid handoff: "), line)

    def test_holdings_that_cant_be_read_are_left_out(self):
        def fail(wallet):
            raise RuntimeError("rpc down")
        found, lines = self.check(holding=fail)
        self.assertIsNone(found["held_now"])
        self.assertTrue(spw.flag_text(found).endswith("within 1 s of launch."))


class SameTransaction(unittest.TestCase):
    def test_a_seller_that_signs_and_hands_coin_through_the_pool_fires(self):
        txs = [create(), handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")]
        found, lines = run(txs, ("S1", "S2", "R1", "R2"), holding=lambda w: pct(1))
        self.assertEqual(lines, [])
        self.assertEqual(found["rule"], "same_tx")
        self.assertEqual(spw.flag_text(found),
                         "Same-transaction handoff: 2 sells handed 3.5% of supply to 2 other wallets in the same "
                         "transaction within 2 s of launch; those wallets hold 2.0% now.")

    def test_a_seller_that_did_not_sign_is_not_counted(self):
        relayed = handoff(103, 5, "S1", 2.0, "R1")
        relayed["transaction"]["message"]["accountKeys"][0]["pubkey"] = "Relayer"
        txs = [create(), relayed, handoff(106, 2, "S2", 1.5, "R2")]
        self.assertEqual(run(txs, ("S1", "S2", "R1", "R2", "Relayer")), (None, []))

    def test_a_route_through_the_sellers_own_token_accounts_is_not_a_handoff(self):
        # the coin leaves through a second token account of the same owner, and the pool pays back to a third one
        routed = tx(103, 5, ["S1"], {("Pool", MINT, 0): (pct(50), pct(50)), ("S1", MINT, 0): (pct(3), 0.0),
                                     ("S1", MINT, 1): (None, 0.0), ("S1", MINT, 2): (None, pct(3))},
                    [swap([xfer("S1", "S1", pct(3), dst_n=1), xfer("S1", "Pool", pct(3), src_n=1),
                           xfer("Pool", "S1", pct(3), authority="Pool", dst_n=2)])])
        found, lines = run([create(), routed, routed], ("S1",))
        self.assertIsNone(found)
        self.assertEqual(spw.scan([create(), routed], MINT, kinds("S1"))["pairs"], [])

    def test_a_token_2022_fee_does_not_inflate_what_was_handed(self):
        # the instructions send 1.25% and 2.0%; the receivers get 1.0% and 1.8% after the withheld fee: 2.8% < 3%
        txs = [create(), handoff(103, 5, "S1", 2.0, "R1", got=1.8, fee=0.2), handoff(106, 2, "S2", 1.25, "R2", got=1.0,
                                                                                    fee=0.25)]
        found, lines = run(txs, ("S1", "S2", "R1", "R2"))
        self.assertIsNone(found)

    def test_token_2022_instructions_count_like_spl_token(self):
        txs = token_2022([create(), handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")])
        found, _ = run(txs, ("S1", "S2", "R1", "R2"))
        self.assertEqual((found["rule"], found["handoffs"]), ("same_tx", 2))

    def test_receivers_are_counted_by_owner_not_token_account(self):
        two = tx(103, 5, ["S1"], {("Pool", MINT, 0): (pct(50), pct(50)), ("S1", MINT, 0): (pct(4), 0.0),
                                  ("R1", MINT, 0): (None, pct(2)), ("R1", MINT, 1): (None, pct(2))},
                 [swap([xfer("S1", "Pool", pct(4)), xfer("Pool", "R1", pct(2), authority="Pool"),
                        xfer("Pool", "R1", pct(2), authority="Pool", dst_n=1)])])
        found, _ = run([create(), two, handoff(106, 2, "S2", 1.5, "R2")], ("S1", "S2", "R1", "R2"))
        self.assertEqual((found["handoffs"], found["receivers"]), (2, 2))
        self.assertAlmostEqual(found["handed_share"], 0.055)

    def test_the_pool_seeding_transaction_is_not_a_sell(self):
        # a wallet seeds a fresh pool with 10% while the pool pays another wallet in the same transaction
        seed = tx(101, 0, ["Dev"], {("Pool2", MINT, 0): (None, pct(6)), ("Dev", MINT, 0): (pct(10), 0.0),
                                    ("R1", MINT, 0): (None, pct(4))},
                  [xfer("Dev", "Pool2", pct(10)), xfer("Pool2", "R1", pct(4), authority="Pool2")])
        k = kinds("Dev", "R1", "S2", "R2")
        k["Pool2"] = "program"
        found, _ = spw.check([create(), seed, handoff(106, 2, "S2", 1.5, "R2")], MINT, k, SUPPLY, read_until=T0 + 300)
        self.assertIsNone(found)

    def test_a_fee_to_a_new_program_account_does_not_make_a_sell_a_seeding(self):
        # each sell pays 0.05% to a fee vault the coin hasn't reached before; the vault takes far less than half
        def with_fee(slot, index, seller, share, receiver):
            return tx(slot, index, [seller], {("Pool", MINT, 0): (pct(50), pct(50 - 0.05)),
                                              (seller, MINT, 0): (pct(share + 0.05), 0.0),
                                              (receiver, MINT, 0): (None, pct(share)),
                                              ("Vault", MINT, 0): (None, pct(0.05))},
                      [swap([xfer(seller, "Pool", pct(share + 0.05)),
                             xfer("Pool", receiver, pct(share), authority="Pool"),
                             xfer("Pool", "Vault", pct(0.05), authority="Pool")])])
        found, _ = run([create(), with_fee(103, 5, "S1", 2.0, "R1"), with_fee(106, 2, "S2", 1.5, "R2")],
                       ("S1", "S2", "R1", "R2"))
        self.assertEqual((found["rule"], found["handoffs"]), ("same_tx", 2))

    def test_the_create_transaction_is_not_a_handoff(self):
        launch = tx(100, 0, ["Creator"], {("Pool", MINT, 0): (None, pct(90)), ("Creator", MINT, 0): (None, pct(5)),
                                          ("R1", MINT, 0): (None, pct(5))},
                    [xfer("Pool", "Creator", pct(5), authority="Pool"), xfer("Pool", "R1", pct(5), authority="Pool")])
        self.assertEqual(spw.scan([launch, handoff(106, 2, "S2", 1.5, "R2")], MINT, kinds("R1", "S2", "R2"))["pairs"]
                         [0]["seller"], "S2")

    def test_one_large_handoff_needs_a_shared_funder(self):
        txs = [create(), handoff(103, 5, "S1", 2.5, "R1")]
        found, lines = run(txs, ("S1", "R1"))
        self.assertIsNone(found)
        self.assertEqual(lines, ["Same-transaction handoff: a sell handed 2% of supply or more to another wallet in "
                                 "the same transaction, but who funded that wallet wasn't checked."])
        found, lines = run(txs, ("S1", "R1"), funder=lambda w: {"R1": "Hub", "Creator": "Hub"}.get(w))
        self.assertTrue(found["shared_funder"])
        self.assertIn("a receiving wallet shares a funder with the seller or creator", spw.flag_text(found))
        found, lines = run(txs, ("S1", "R1"), funder=lambda w: {"R1": "Elsewhere"}.get(w))
        self.assertEqual((found, lines), (None, []))

    def test_a_busy_shared_funder_never_links(self):
        # the receiver and the creator were both first funded by a hub with 500+ signatures (an exchange, a bot)
        txs = [create(), handoff(103, 5, "S1", 2.5, "R1")]
        funders = {"R1": "Hub", "Creator": "Hub"}.get
        self.assertEqual(run(txs, ("S1", "R1"), funder=funders, busy=lambda w: w == "Hub"), (None, []))
        self.assertTrue(run(txs, ("S1", "R1"), funder=funders, busy=lambda w: False)[0]["shared_funder"])

    def test_a_wallet_first_funded_by_the_seller_or_creator_itself_links_even_when_busy(self):
        txs = [create(), handoff(103, 5, "S1", 2.5, "R1")]
        for funder in ("S1", "Creator"):
            found, lines = run(txs, ("S1", "R1"), funder={"R1": funder}.get, busy=lambda w: True)
            self.assertTrue(found and found["shared_funder"], funder)
        paid = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.5)]
        self.assertIsNotNone(run(paid, ("S", "B1"), funder={"B1": "S"}.get, busy=lambda w: True)[0])

    def test_a_funder_lookup_needs_a_busy_check(self):
        with self.assertRaises(TypeError):
            spw.check([create()], MINT, kinds(), SUPPLY, funder=lambda w: None)

    def test_a_funder_that_cant_be_found_says_so(self):
        def funder(wallet):
            raise pool_wash.FunderNotFound(wallet)
        found, lines = run([create(), handoff(103, 5, "S1", 2.5, "R1")], ("S1", "R1"), funder=funder)
        self.assertIsNone(found)
        self.assertEqual(lines, [pool_wash.NOT_FOUND])

    def test_funder_lookups_out_of_budget_say_so(self):
        found, lines = run([create(), handoff(103, 5, "S1", 2.5, "R1")], ("S1", "R1"), funder=lambda w: None,
                           read_cap=1)
        self.assertIsNone(found)
        self.assertEqual(lines, [spw.CANT])
        ticks = iter(range(0, 1000, 30))
        found, lines = run([create(), handoff(103, 5, "S1", 2.5, "R1")], ("S1", "R1"), funder=lambda w: None,
                           clock=lambda: next(ticks))
        self.assertEqual(lines, [spw.CANT])

    def test_running_out_of_reads_keeps_the_other_lines_and_findings(self):
        txs = [create(), handoff(103, 5, "S1", 2.5, "R1")]
        found, lines = run(txs, ("S1", "R1"), funder=lambda w: None, read_cap=1, read_until=T0 + 120)
        self.assertIsNone(found)
        self.assertEqual(lines, [spw.CANT, "Same-transaction handoff: only the first 120 s after trading opened were "
                                           "read, so later sells weren't checked.",
                                 "Paid handoff: only the first 120 s after trading opened were read, so later sells "
                                 "weren't checked."])
        # the paid buys need no reads, so they still fire after the same-transaction lookups ran out
        txs += [paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        found, lines = run(txs, ("S1", "R1", "S", "B1", "B2"), funder=lambda w: None, read_cap=1)
        self.assertEqual((found["rule"], found["handoffs"], lines), ("paid", 2, []))

    def test_transactions_read_without_instructions_are_said_when_they_could_fire_it(self):
        bare = [handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")]
        for t in bare:
            del t["transaction"]["message"]["instructions"]
        found, lines = run([create()] + bare, ("S1", "S2", "R1", "R2"))
        self.assertIsNone(found)
        self.assertEqual(lines, ["Same-transaction handoff: couldn't read 2 transactions in full, so they weren't "
                                 "counted."])

    def test_the_window_is_the_180_s_solana_check_reads_and_evm_keeps_300(self):
        self.assertEqual((spw.WINDOW_S, launch_check.LAUNCH_WINDOW_S, pool_wash.WINDOW_S), (180, 180, 300))
        self.assertIn("first 180 s", spw.CANT)

    def test_a_handoff_at_180_s_after_trading_opens_counts(self):
        found, _ = run([create(), handoff(103, 5, "S1", 2.0, "R1"), handoff(1000, 2, "S2", 1.5, "R2", t=180)],
                       ("S1", "S2", "R1", "R2"))
        self.assertEqual((found["handoffs"], found["seconds"]), (2, 180))

    def test_a_fire_after_the_opening_slot_in_the_first_second_says_within_1_s(self):
        found, _ = run([create(), handoff(101, 5, "S1", 2.0, "R1"), handoff(102, 2, "S2", 1.5, "R2")],
                       ("S1", "S2", "R1", "R2"))
        self.assertEqual((found["seconds"], found["opening_slot"]), (0, False))
        self.assertIn(" within 1 s of launch", spw.flag_text(found))

    def test_a_block_time_before_trading_opened_counts_as_0_s_not_negative(self):
        found, _ = run([create(), handoff(103, 5, "S1", 2.0, "R1", t=-5), handoff(106, 2, "S2", 1.5, "R2", t=-3)],
                       ("S1", "S2", "R1", "R2"))
        self.assertEqual(found["seconds"], 0)
        self.assertIn(" within 1 s of launch", spw.flag_text(found))
        early = [paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(110, 6, "B2", 1.5)]
        for t in early:
            t["blockTime"] = T0 - 5
        found, _ = run([create()] + early, ("S", "B1", "B2"))
        self.assertEqual((found["rule"], found["seconds"]), ("paid", 0))

    def test_after_the_window_is_not_counted(self):
        late = handoff(1000, 2, "S2", 1.5, "R2", t=181)
        self.assertEqual(run([create(), handoff(103, 5, "S1", 2.0, "R1"), late], ("S1", "S2", "R1", "R2"),
                             funder=lambda w: None), (None, []))

    def test_a_window_read_only_in_part_is_said_and_makes_counts_floors(self):
        txs = [create(), handoff(103, 5, "S1", 2.0, "R1")]
        self.assertEqual(run(txs, ("S1", "R1"), read_until=T0 + 120, funder=lambda w: None),
                         (None, ["Same-transaction handoff: only the first 120 s after trading opened were read, so "
                                 "later sells weren't checked.",
                                 "Paid handoff: only the first 120 s after trading opened were read, so later sells "
                                 "weren't checked."]))
        txs.append(handoff(106, 2, "S2", 1.5, "R2"))
        found, lines = run(txs, ("S1", "S2", "R1", "R2"), read_until=T0 + 120)
        self.assertFalse(found["exact"])
        self.assertTrue(spw.flag_text(found).startswith("Same-transaction handoff: at least 2 sells handed at least "
                                                        "3.5% of supply to at least 2 other wallets"))

    def test_a_window_read_only_in_part_keeps_the_holding_exact(self):
        txs = [create(), handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")]
        found, _ = run(txs, ("S1", "S2", "R1", "R2"), read_until=T0 + 120, holding=lambda w: 0.0)
        line = spw.flag_text(found)
        self.assertIn("to at least 2 other wallets", line)
        self.assertTrue(line.endswith("; those wallets hold 0.0% now."), line)

    def test_trading_open_time_unknown_says_so(self):
        first = create()
        del first["blockTime"]
        self.assertEqual(run([first, handoff(103, 5, "S1", 2.0, "R1")], ("S1", "R1")), (None, [pool_wash.NO_OPEN]))

    def test_shares_never_pass_all_of_supply(self):
        txs = [create()] + [handoff(103 + i, 1, f"S{i}", 40.0, f"R{i}") for i in range(4)]
        found, _ = run(txs, tuple(f"S{i}" for i in range(4)) + tuple(f"R{i}" for i in range(4)))
        self.assertEqual((found["handed_share"], found["sold_share"]), (1.0, 1.0))


class DistinctTransactions(unittest.TestCase):
    def test_buyers_paid_by_the_sell_transaction_fire(self):
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        found, lines = run(txs, ("S", "B1", "B2"))
        self.assertEqual(lines, [])
        self.assertEqual((found["rule"], found["handoffs"], found["receivers"]), ("paid", 2, 2))
        self.assertEqual(spw.flag_text(found), "Paid handoff: the seller's own transaction paid 2 wallets "
                                               "that bought 3.5% of supply within 2 slots of its sell of 5.0%, within "
                                               "3 s of launch.")

    def test_coin_a_paid_buyer_sells_on_to_the_next_wallet_is_counted_once(self):
        # S sells 5% and pays B1 and B2, which buy 3.5%; B1 sells its 2% and pays C, which buys 1.9% of that same coin
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5),
               paid_sell(120, 3, "B1", 2.0, ["C"]), buy(120, 4, "C", 1.9)]
        found, lines = run(txs, ("S", "B1", "B2", "C"))
        self.assertEqual(lines, [])
        self.assertEqual((found["handoffs"], found["sells"], found["sellers"], found["receivers"]), (3, 2, 2, 3))
        self.assertAlmostEqual(found["handed_share"], 0.035)
        self.assertAlmostEqual(found["sold_share"], 0.05)
        self.assertIn("paid 3 wallets that bought 3.5% of supply within 2 slots of their sells of 5.0%",
                      spw.flag_text(found))

    def test_the_same_coin_passed_on_twice_does_not_reach_the_3_percent(self):
        txs = [create(), paid_sell(110, 4, "S", 1.6, ["B1"]), buy(110, 5, "B1", 1.6),
               paid_sell(120, 3, "B1", 1.6, ["C"]), buy(120, 4, "C", 1.55)]
        self.assertEqual(run(txs, ("S", "B1", "C"), funder=lambda w: None), (None, []))

    def test_buys_count_up_to_what_the_sell_sold(self):
        txs = [create(), paid_sell(110, 4, "S", 1.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None), (None, []))
        txs = [create(), paid_sell(110, 4, "S", 2.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5),
               paid_sell(112, 4, "S2", 1.2, ["B3"]), buy(112, 5, "B3", 1.5)]
        found, _ = run(txs, ("S", "S2", "B1", "B2", "B3"))
        self.assertAlmostEqual(found["handed_share"], 0.032)
        # one buyer sharing a funder with the seller counts alone from 2%, of what the sell sold
        txs = [create(), paid_sell(110, 4, "S", 1.5, ["B1"]), buy(110, 5, "B1", 2.5)]
        self.assertEqual(run(txs, ("S", "B1"), funder=lambda w: {"B1": "Hub", "S": "Hub"}.get(w)), (None, []))

    def test_two_sellers_in_one_transaction_are_credited_what_each_put_in_the_pool(self):
        # S1 and S2 each lose 6% but only S1's enters the pool (S2's is burned): S1 sold 6% and S2 sold nothing; read
        # without instructions, the 6% that entered the pool is split by outflow, 3% each
        burn = {"program": "spl-token", "parsed": {"type": "burnChecked", "info": {
            "account": acct("S2"), "mint": MINT, "tokenAmount": {"amount": str(round(pct(6) * 10 ** DEC)),
                                                                 "decimals": DEC, "uiAmount": pct(6)}}}}
        both = tx(110, 4, ["S1", "S2"], {("Pool", MINT, 0): (pct(50), pct(56)), ("S1", MINT, 0): (pct(6), 0.0),
                                         ("S2", MINT, 0): (pct(6), 0.0)},
                  [swap([xfer("S1", "Pool", pct(6))]), burn])
        found, _ = run([create(), both, buy(111, 0, "B1", 2.5)], ("S1", "S2", "B1"), funder={"B1": "S1"}.get)
        self.assertAlmostEqual(found["sold_share"], 0.06)
        self.assertEqual(spw.scan([create(), both], MINT, kinds("S1", "S2"))["window"][0]["sells"], {"S1": pct(6)})
        del both["transaction"]["message"]["instructions"]
        sells = spw.scan([create(), both], MINT, kinds("S1", "S2"))["window"][0]["sells"]
        self.assertEqual(set(sells), {"S1", "S2"})
        self.assertAlmostEqual(sells["S1"], pct(3))
        self.assertAlmostEqual(sells["S2"], pct(3))

    def test_a_co_signer_sending_coin_to_a_person_is_not_a_sell_and_does_not_shrink_the_sellers(self):
        # A sells 6% into the pool; co-signer B sends 6% to a person in the same transaction
        both = tx(110, 4, ["A", "B"], {("Pool", MINT, 0): (pct(50), pct(56)), ("A", MINT, 0): (pct(6), 0.0),
                                       ("B", MINT, 0): (pct(6), 0.0), ("P", MINT, 0): (None, pct(6))},
                  [swap([xfer("A", "Pool", pct(6))]), xfer("B", "P", pct(6))])
        it = spw.scan([create(), both], MINT, kinds("A", "B", "P"))["window"][0]
        self.assertEqual(set(it["sells"]), {"A"})
        self.assertAlmostEqual(it["sells"]["A"], pct(6))

    def test_only_sells_of_1_percent_or_more_anchor(self):
        for share, fires in ((0.9, False), (1.0, True)):
            txs = [create()]
            for i in range(4):
                txs += [paid_sell(110 + 10 * i, 4, f"S{i}", share, [f"B{i}"]), buy(110 + 10 * i, 5, f"B{i}", share)]
            found, lines = run(txs, tuple(f"S{i}" for i in range(4)) + tuple(f"B{i}" for i in range(4)))
            self.assertEqual(found is not None, fires, share)
            if not fires:
                self.assertEqual(lines, [])

    def test_wrapped_sol_alone_is_a_payment_and_rent_alone_is_not(self):
        for quote, rent_paid, fires in ((True, False, True), (False, True, False)):
            txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"], quote=quote, rent_paid=rent_paid),
                   buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
            self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None)[0] is not None, fires,
                             (quote, rent_paid))

    def payments(self, pays, people=("S", "B1", "B2")):
        quote = {(b, QUOTE, 0): (None, 1.0) for b in ("B1", "B2")}
        txs = [create(), sell(110, 4, "S", 5.0, [p("B1") for p in pays] + [p("B2") for p in pays], balances=quote),
               buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        return run(txs, people, funder=lambda w: None)[0]

    def test_sol_and_wrapped_sol_link_from_0_003_sol(self):
        for lamports, fires in ((2_999_999, False), (3_000_000, True)):
            self.assertEqual(self.payments([lambda b: sol("S", b, lamports)]) is not None, fires, lamports)
            wrapped = [lambda b: xfer("S", b, lamports / 10 ** DEC, mint=QUOTE)]
            self.assertEqual(self.payments(wrapped) is not None, fires, lamports)

    def test_an_account_opened_with_more_than_rent_links(self):
        # the seller opens the buyer's wrapped SOL account holding 10 SOL more than its rent
        def opened(b, lamports):
            ixs = rent("S", b)
            ixs[0]["parsed"]["info"]["lamports"] = lamports
            return ixs
        for lamports, fires in ((2_039_280, False), (10_002_039_280, True)):
            txs = [create(), sell(110, 4, "S", 5.0, opened("B1", lamports) + opened("B2", lamports)),
                   buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
            self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None)[0] is not None, fires, lamports)

    def test_closing_the_sellers_wrapped_sol_account_to_the_buyer_links(self):
        # how wrapped SOL proceeds usually move: the seller closes its wSOL account with the buyer as the destination
        def close(b, lamports):
            ix = {"program": "spl-token", "parsed": {"type": "closeAccount", "info": {
                "account": acct("S", QUOTE, 1), "destination": b, "owner": "S"}}}
            return ix, lamports
        for lamports, fires in ((2_039_280, False), (8_000_000_000, True)):
            closes = [close("B1", lamports), close("B2", lamports)]
            t = sell(110, 4, "S", 5.0, [c[0] for c in closes], balances={("S", QUOTE, 1): (0.0, None)})
            keys = t["transaction"]["message"]["accountKeys"]
            keys += [{"pubkey": "B1", "signer": False}, {"pubkey": "B2", "signer": False}]
            t["meta"]["preBalances"] = [0] * len(keys)
            t["meta"]["postBalances"] = [0] * (len(keys) - 2) + [lamports, lamports]
            txs = [create(), t, buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
            self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None)[0] is not None, fires, lamports)

    def test_a_token_2022_coin_payment_links_and_another_token_does_not(self):
        for mint, amount, fires in ((MINT, pct(0.1), True), ("Spam" + "1" * 40, 1000.0, False)):
            balances = {("S", mint, 1): (2 * amount, 0.0), ("B1", mint, 2): (None, amount),
                        ("B2", mint, 2): (None, amount)}
            pays = [xfer("S", b, amount, mint=mint, src_n=1, dst_n=2) for b in ("B1", "B2")]
            txs = token_2022([create(), sell(110, 4, "S", 5.0, pays, balances=balances), buy(110, 5, "B1", 2.0),
                              buy(111, 0, "B2", 1.5)])
            found, _ = run(txs, ("S", "B1", "B2"), funder=lambda w: None)
            self.assertEqual(found and (found["rule"], found["handoffs"]), ("paid", 2) if fires else None, mint)

    def test_dip_buyers_the_seller_did_not_pay_do_not_fire(self):
        txs = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "Bot1", 2.0), buy(111, 0, "Bot2", 1.5),
               buy(112, 3, "Bot3", 2.5)]
        people = ("S", "Bot1", "Bot2", "Bot3")
        self.assertEqual(run(txs, people, funder=lambda w: {"Bot1": "Ex", "Bot2": "Ex", "Bot3": "Ex"}.get(w)),
                         (None, []))
        found, lines = run(txs, people)
        self.assertIsNone(found)
        self.assertEqual(lines, [spw.NO_FUNDER])

    def test_a_payment_after_the_buy_does_not_link(self):
        txs = [create(), buy(110, 1, "B1", 2.0), buy(110, 2, "B2", 1.5), paid_sell(110, 4, "S", 5.0, ["B1", "B2"])]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None), (None, []))

    def test_an_earlier_transaction_the_seller_signed_links(self):
        # only transactions touching the coin are read, so the text says where the payments were seen
        pay = tx(105, 0, ["S"], {("S", MINT, 0): (pct(5), pct(5))}, [sol("S", "B1"), sol("S", "B2")])
        txs = [create(), pay, sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        found, _ = run(txs, ("S", "B1", "B2"))
        self.assertIn("the seller's own transactions in this coin paid 2 wallets", spw.flag_text(found))

    def test_a_payment_from_someone_else_does_not_link(self):
        other = tx(110, 3, ["X"], {}, [sol("X", "B1"), xfer("X", "B2", 40.0, mint=QUOTE)] + rent("X", "B2"))
        txs = [create(), other, sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S", "X", "B1", "B2"), funder=lambda w: None), (None, []))

    def test_a_co_signer_paying_inside_the_sellers_transaction_does_not_link(self):
        quote = {(b, QUOTE, 0): (None, 40.0) for b in ("B1", "B2")}
        for pays in ([sol("X", "B1"), sol("X", "B2")],
                     [xfer("X", "B1", 40.0, mint=QUOTE), xfer("X", "B2", 40.0, mint=QUOTE)]):
            cosigned = sell(110, 4, "S", 5.0, pays, balances=quote)
            cosigned["transaction"]["message"]["accountKeys"].insert(1, {"pubkey": "X", "signer": True})
            for b in cosigned["meta"]["preTokenBalances"] + cosigned["meta"]["postTokenBalances"]:
                b["accountIndex"] += 1
            txs = [create(), cosigned, buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
            self.assertEqual(run(txs, ("S", "X", "B1", "B2"), funder=lambda w: None), (None, []))

    def test_buys_up_to_two_slots_away_link_and_three_do_not(self):
        for slot, fires in ((112, True), (113, False)):
            txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(slot, 0, "B2", 1.5)]
            found, _ = run(txs, ("S", "B1", "B2"), funder=lambda w: None)
            self.assertEqual(found is not None, fires, slot)

    def test_a_sell_at_180_s_after_trading_opens_counts_and_at_181_s_does_not(self):
        for t, fires in ((180, True), (181, False)):
            txs = [create(), paid_sell(1000, 4, "S", 5.0, ["B1", "B2"]), buy(1000, 5, "B1", 2.0),
                   buy(1001, 0, "B2", 1.5)]
            for x in txs[1:]:
                x["blockTime"] = T0 + t
            found, _ = run(txs, ("S", "B1", "B2"), funder=lambda w: None)
            self.assertEqual(found is not None, fires, t)

    def test_buys_more_than_two_slots_away_do_not_link(self):
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(113, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None), (None, []))

    def test_the_migration_transaction_is_not_a_sell(self):
        # the curve's coin moves to a fresh pool, signed by the migrator, which also pays two wallets that buy next
        migrate = tx(110, 4, ["Migrator"], {("Pool", MINT, 0): (pct(20), 0.0), ("Pool2", MINT, 0): (None, pct(20))},
                     [xfer("Pool", "Pool2", pct(20), authority="Pool"), sol("Migrator", "B1"), sol("Migrator", "B2")])
        seed_by_wallet = tx(110, 4, ["Dev"], {("Pool2", MINT, 0): (None, pct(20)), ("Dev", MINT, 0): (pct(20), 0.0)},
                            [xfer("Dev", "Pool2", pct(20)), sol("Dev", "B1"), sol("Dev", "B2")])
        # two-step migration: the migrator withdraws the curve's coin, then deposits it into the new pool (a sell into
        # a program, signed by the migrator) in a transaction that also pays the next two buyers
        withdraw = tx(108, 0, ["Migrator"], {("Pool", MINT, 0): (pct(20), 0.0), ("Migrator", MINT, 0): (None, pct(20))},
                      [xfer("Pool", "Migrator", pct(20), authority="Pool")])
        deposit = tx(110, 4, ["Migrator"], {("Pool2", MINT, 0): (None, pct(20)),
                                            ("Migrator", MINT, 0): (pct(20), 0.0)},
                     [xfer("Migrator", "Pool2", pct(20)), sol("Migrator", "B1"), sol("Migrator", "B2")])
        for name, seed in (("migrate", [migrate]), ("seed by wallet", [seed_by_wallet]),
                           ("withdraw and deposit", [withdraw, deposit])):
            k = kinds("Migrator", "Dev", "B1", "B2")
            k["Pool2"] = "program"
            txs = [create()] + seed + [buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
            for t in txs[-2:]:
                for b in t["meta"]["preTokenBalances"] + t["meta"]["postTokenBalances"]:
                    if b["owner"] == "Pool":
                        b["owner"] = "Pool2"
            self.assertEqual(spw.check(txs, MINT, k, SUPPLY, read_until=T0 + 300), (None, []), name)

    def test_one_paid_buyer_needs_a_shared_funder_like_the_evm_single_path(self):
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1"]), buy(110, 5, "B1", 2.5)]
        found, lines = run(txs, ("S", "B1"))
        self.assertIsNone(found)
        self.assertEqual(lines, [spw.NO_FUNDER])
        found, _ = run(txs, ("S", "B1"), funder=lambda w: {"B1": "Hub", "S": "Hub"}.get(w))
        self.assertTrue(found["shared_funder"])

    def test_buyers_sharing_a_busy_funder_with_the_seller_do_not_fire(self):
        txs = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "B1", 1.9), buy(111, 0, "B2", 1.5)]
        funders = {"S": "Hub", "B1": "Hub", "B2": "Hub"}.get
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=funders, busy=lambda w: w == "Hub"), (None, []))
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=funders)[0]["handoffs"], 2)

    def test_buyers_sharing_a_funder_with_the_seller_fire_without_a_payment(self):
        txs = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "B1", 1.6), buy(111, 0, "B2", 1.5)]
        found, _ = run(txs, ("S", "B1", "B2"), funder=lambda w: {"B1": "S", "B2": "S"}.get(w))
        self.assertEqual((found["rule"], found["handoffs"], found["exact"]), ("paid", 2, True))
        self.assertIn("2 wallets paid by the seller or sharing a funder with the seller or creator bought 3.1%",
                      spw.flag_text(found))

    def test_a_shared_funder_alone_is_not_called_a_payment_in_the_verdict(self):
        # no payment: the seller and B1 share a first funder that isn't busy, and B1 and B2 buy one slot after the sell
        txs = [create(), sell(110, 4, "S", 5.0), buy(111, 0, "B1", 2.5), buy(111, 1, "B2", 2.5)]
        found, _ = run(txs, ("S", "B1", "B2"), funder={"S": "Hub", "B1": "Hub"}.get)
        self.assertFalse(found["paid_all"])
        head = verdict.primary_flag([spw.flag_text(found)])["verdict"].split(" (")[0]
        self.assertEqual(head, "Main risk: a wallet sold into the pool while wallets it paid or shares a funder with "
                               "bought within 2 slots")

    def test_the_verdict_and_couldnt_check_lines_say_the_rules_slot_count(self):
        (rule,) = [r for r in verdict.RULES if r.pattern.pattern == r"^paid handoff:"]
        within = f"within {spw.SLOTS} slots"
        self.assertTrue(rule.verdict.endswith(within))
        for line in (spw.NO_FUNDER, spw.NOT_FOUND_BUYERS):
            self.assertIn(f"{within} of a sell", line)

    def test_buyer_funder_lookups_out_of_budget_say_so_as_paid_handoff(self):
        txs = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "B1", 1.6), buy(111, 0, "B2", 1.5)]
        found, lines = run(txs, ("S", "B1", "B2"), funder=lambda w: None, read_cap=1)
        self.assertEqual((found, lines), (None, [spw.CANT_PAID]))
        self.assertEqual(spw.CANT_PAID, "Paid handoff: ran out of time or RPC calls before the buys near sells in the "
                                        "first 180 s were checked, so it wasn't checked.")

    def test_a_buyer_near_two_sells_is_checked_against_both_sellers(self):
        # B1 and B2 buy right after S1's and S2's sells; their first funder is S2, the later seller
        txs = [create(), sell(110, 4, "S1", 5.0), sell(110, 6, "S2", 4.0), buy(110, 7, "B1", 1.6),
               buy(111, 0, "B2", 1.5)]
        found, _ = run(txs, ("S1", "S2", "B1", "B2"), funder={"B1": "S2", "B2": "S2"}.get)
        self.assertEqual((found["handoffs"], found["sellers"], found["sells"]), (2, 1, 1))
        self.assertAlmostEqual(found["sold_share"], 0.04)

    def test_a_funder_path_that_stops_once_it_fires_gives_floors(self):
        txs = [create(), sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.5), buy(111, 0, "B2", 1.5)]
        found, _ = run(txs, ("S", "B1", "B2"), funder=lambda w: {"B1": "S", "B2": "S"}.get(w))
        self.assertEqual((found["handoffs"], found["exact"]), (1, False))
        self.assertIn("at least 1 wallet paid by the seller", spw.flag_text(found))

    def test_a_payment_whose_order_in_the_slot_is_unknown_is_said(self):
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(110, 6, "B2", 1.5)]
        for t in txs[1:]:
            del t["transactionIndex"]
        found, lines = run(txs, ("S", "B1", "B2"), funder=lambda w: None)
        self.assertIsNone(found)
        self.assertEqual(lines, ["Paid handoff: couldn't tell the order of 2 transactions in their slot, "
                                 "so they weren't counted."])

    def test_unknown_order_counts_transactions_not_buyers(self):
        two = tx(110, 5, ["B1"], {("Pool", MINT, 0): (pct(50), pct(46.5)), ("B1", MINT, 0): (None, pct(2.0)),
                                  ("B2", MINT, 0): (None, pct(1.5))},
                 [swap([xfer("Pool", "B1", pct(2.0), authority="Pool"),
                        xfer("Pool", "B2", pct(1.5), authority="Pool")])])
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), two]
        for t in txs[1:]:
            del t["transactionIndex"]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None),
                         (None, ["Paid handoff: couldn't tell the order of 1 transaction in its slot, "
                                 "so it wasn't counted."]))

    def test_an_unread_payer_transaction_is_counted_once(self):
        unread = tx(105, 0, ["S"], {("S", MINT, 0): (pct(5), pct(5))}, [sol("S", "B1"), sol("S", "B2")])
        del unread["transaction"]["message"]["instructions"]
        txs = [create(), unread, sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None),
                         (None, ["Paid handoff: couldn't read 1 transaction in full, so it wasn't counted."]))

    def test_unread_transactions_are_said_per_rule(self):
        bare = [handoff(103, 5, "S1", 2.0, "R1"), handoff(106, 2, "S2", 1.5, "R2")]
        unread = tx(105, 0, ["S"], {("S", MINT, 0): (pct(5), pct(5))}, [sol("S", "B1"), sol("S", "B2")])
        for t in bare + [unread]:
            del t["transaction"]["message"]["instructions"]
        txs = [create()] + bare + [unread, sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S1", "S2", "R1", "R2", "S", "B1", "B2"), funder=lambda w: None),
                         (None, ["Same-transaction handoff: couldn't read 2 transactions in full, so they weren't "
                                 "counted.", "Paid handoff: couldn't read 1 transaction in full, so it wasn't counted."]))

    def test_a_transaction_without_a_slot_is_skipped_as_a_sell_or_buy_and_unordered_as_a_payment(self):
        stray = buy(110, 9, "B3", 2.0)
        del stray["slot"]
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2", "B3"]), buy(110, 5, "B1", 2.0),
               buy(111, 0, "B2", 1.5), stray]
        found, lines = run(txs, ("S", "B1", "B2", "B3"))
        self.assertEqual((found["handoffs"], lines), (2, []))
        pay = tx(105, 0, ["S"], {("S", MINT, 0): (pct(5), pct(5))}, [sol("S", "B1"), sol("S", "B2")])
        del pay["slot"]
        txs = [create(), pay, sell(110, 4, "S", 5.0), buy(110, 5, "B1", 2.0), buy(111, 0, "B2", 1.5)]
        self.assertEqual(run(txs, ("S", "B1", "B2"), funder=lambda w: None),
                         (None, ["Paid handoff: couldn't tell the order of 2 transactions in their slot, so they "
                                 "weren't counted."]))

    def test_indices_from_signature_rows_order_the_slot(self):
        txs = [create(), paid_sell(110, 4, "S", 5.0, ["B1", "B2"]), buy(110, 5, "B1", 2.0), buy(110, 6, "B2", 1.5)]
        rows = [{"slot": t["slot"], "transactionIndex": t.pop("transactionIndex")} for t in txs]
        self.assertIsNotNone(run(txs, ("S", "B1", "B2"), rows=rows)[0])


class BearAndNinu(unittest.TestCase):
    """The first 100 succeeded transactions of two pump.fun launches, with their instructions: $BEAR's cover 5 s,
    $NINU's 43 s."""

    def check(self, name, funder=None, busy=None):
        d = load(name)
        return spw.check(d["txs"], d["mint"], d["owner_kinds"], d["supply_ui"], read_until=d["txs"][-1]["blockTime"],
                         funder=funder, busy=busy)

    def test_bear_small_sells_and_dip_buyers_do_not_fire_even_with_one_hub_funding_everyone(self):
        # every sell in the first 5 s is under 1% of supply and paid no buyer; dip buyers near them don't count, even
        # when every wallet's first funder is the same hub, busy (an exchange) or not
        partial = ["Same-transaction handoff: only the first 5 s after trading opened were read, so later sells "
                   "weren't checked.",
                   "Paid handoff: only the first 5 s after trading opened were read, so later sells weren't checked."]
        self.assertEqual(self.check("solana_pool_wash_bear.json.gz"), (None, partial))
        for busy in (lambda w: w == "Hub", lambda w: False):
            self.assertEqual(self.check("solana_pool_wash_bear.json.gz", lambda w: "Hub", busy), (None, partial))

    def test_ninu_sells_that_pay_the_next_buyers_fire(self):
        # 5 wallets that bought in the opening slot sell in 9 chunks, and each sell transaction sends 0.7-41 SOL of
        # wrapped SOL to 1 or 2 fresh wallets that buy at the next indices. The other buyers those sells opened an
        # account for (rent alone) aren't paid, and neither are the later sells by the paid wallets, which only paid
        # rent.
        d = load("solana_pool_wash_ninu.json.gz")
        sells, buys = (22, 35, 48, 51, 59, 63, 67, 70, 80), (23, 36, 37, 49, 52, 53, 60, 64, 65, 68, 71, 72, 81)

        def delta(n):
            # the signer's (sell) or the one wallet's (buy) change in the coin, from the raw token balances
            meta, change = d["txs"][n]["meta"], {}
            for side, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
                for bal in meta[side]:
                    if bal["mint"] == d["mint"] and d["owner_kinds"].get(bal["owner"]) == "person":
                        ui = float(bal["uiTokenAmount"]["uiAmount"] or 0)
                        change[bal["owner"]] = change.get(bal["owner"], 0) + sign * ui
            (x,) = [v for v in change.values() if abs(v) > 0]
            return abs(x) / d["supply_ui"]

        found, lines = self.check("solana_pool_wash_ninu.json.gz")
        self.assertEqual(lines, [])
        self.assertEqual((found["rule"], found["sellers"], found["sells"], found["receivers"]), ("paid", 5, 9, 13))
        self.assertTrue(found["paid_all"] and found["from_sell_tx"])
        self.assertAlmostEqual(found["handed_share"], sum(map(delta, buys)), places=6)
        self.assertAlmostEqual(found["sold_share"], sum(map(delta, sells)), places=6)
        self.assertEqual((round(sum(map(delta, buys)), 3), round(sum(map(delta, sells)), 3)), (0.539, 0.870))
        self.assertEqual(spw.flag_text(found),
                         "Paid handoff: 5 sellers' own transactions paid at least 13 wallets that bought at least "
                         "53.9% of supply within 2 slots of their sells of 87.0%, within 37 s of launch.")


class ExistingSolanaFixtures(unittest.TestCase):
    """BRO, SPIN and ANTITRUMP launch windows (balances only, no instructions or transaction indices)."""

    def check(self, name, funder):
        d = load(name)
        # as solana_check.account_kinds: off-curve owners (the pools) are programs before any account read
        kinds = {o: k if solana_check.on_curve(solana_check.b58decode(o)) else "program"
                 for o, k in d["owner_kinds"].items()}
        return spw.check(d["txs"], d["mint"], kinds, d["supply_ui"], read_until=d["txs"][0]["blockTime"] + 300,
                         funder=funder, busy=funder and (lambda w: False))

    def test_none_fires(self):
        for name in ("solana_bro.json", "solana_spin.json", "solana_antitrump.json"):
            for funder in (lambda w: None, None):
                found, lines = self.check(name, funder)
                self.assertIsNone(found, name)
                for line in lines:
                    self.assertTrue(line.startswith(("Same-transaction handoff: ", "Paid handoff: ")), line)


class CheckSolana(unittest.TestCase):
    """check_solana end to end with the RPC and the other stages stubbed, on the real $LAUNCH and $NINU windows: a
    handoff lands in the flags, and a couldn't-check line lands only in cant_check."""

    def run_check(self, d, first_funders=None, early_cap=None):
        import creator
        import creator_network
        import dump_explainer
        import solana_cluster_selling
        from unittest import mock

        txs = d["txs"]
        rows = [{"signature": t["transaction"]["signatures"][0], "slot": t["slot"], "blockTime": t["blockTime"],
                 "transactionIndex": t["transactionIndex"], "err": None} for t in txs]
        supply = d["supply_ui"]

        class Rpc:
            url = "https://mainnet.helius-rpc.com/?api-key=test"

            def __init__(self, *args, **kwargs):
                pass

            def call(self, method, params, **kwargs):
                if method == "getAccountInfo":
                    return {"value": {"data": {"parsed": {"info": {"supply": str(int(supply * 10 ** DEC)),
                                                                   "decimals": DEC}}}}}
                if method == "getTransaction":
                    return txs[0]
                if method in ("getTokenLargestAccounts", "getMultipleAccounts"):
                    return {"value": []}
                if method == "getSignaturesForAddress":
                    return []
                raise AssertionError((method, params))

        kinds = d["owner_kinds"]
        with mock.patch.object(launch_check, "Rpc", Rpc), \
                mock.patch.object(launch_check, "gt_holders", return_value=None), \
                mock.patch.object(solana_check, "MAX_EARLY_TXS", early_cap or solana_check.MAX_EARLY_TXS), \
                mock.patch.object(solana_check, "launch_sigs", return_value=(rows, False)), \
                mock.patch.object(solana_check, "launch_txs", side_effect=lambda call, url, mint, early, notes: [
                    t for t in txs if t["transaction"]["signatures"][0] in {r["signature"] for r in early}]), \
                mock.patch.object(solana_check, "account_kinds",
                                  side_effect=lambda call, ws: {w: kinds.get(w, "program") for w in ws}), \
                mock.patch.object(solana_check, "holding", return_value=0.0), \
                mock.patch.object(solana_check, "first_funders", side_effect=first_funders or (lambda call, ws: ([], 0, 0))), \
                mock.patch.object(solana_check.snipers, "solana_wallet_profiles", return_value={}), \
                mock.patch.object(solana_check.solana_traps, "mint_trap_findings", return_value=([], [], [])), \
                mock.patch.object(solana_check.solana_liquidity, "apply_solana_checks",
                                  return_value={"flags": [], "notes": [], "cant_check": []}), \
                mock.patch.object(solana_check.holder_patterns, "solana_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(solana_cluster_selling, "add_solana_cluster_selling", return_value={}), \
                mock.patch.object(creator, "add_solana_creator_checks", return_value=[]), \
                mock.patch.object(creator_network, "add_solana_creator_network"), \
                mock.patch.object(dump_explainer, "add_solana_dump_explainer"):
            return solana_check.check_solana(launch_check, d["mint"], None)

    def handoffs(self, out):
        return [f for f in out["extra_flags"] if f.startswith(("Same-transaction handoff:", "Paid handoff:"))]

    def test_launch_paid_handoff_lands_in_the_report(self):
        out = self.run_check(load("solana_pool_wash_launch.json"))
        self.assertEqual(self.handoffs(out), [
            "Paid handoff: the seller's own transaction paid 3 wallets that bought 29.2% of supply within 2 slots of "
            "its sell of 30.0%, within 1 s of launch; those wallets hold 0.0% now."])
        self.assertIn("POOL_WASH_HANDOFF", [c["code"] for c in out["flag_codes"]])
        self.assertEqual(out["launch"]["pool_wash"]["receivers"], 3)

    def test_ninu_paid_handoff_lands_in_the_report(self):
        out = self.run_check(load("solana_pool_wash_ninu.json.gz"))
        (line,) = self.handoffs(out)
        self.assertTrue(line.startswith("Paid handoff: 5 sellers' own transactions paid 13 wallets"), line)
        self.assertIn("POOL_WASH_HANDOFF", [c["code"] for c in out["flag_codes"]])

    def test_a_window_read_in_part_is_a_cant_check_line(self):
        # only the creation slot's 6 transactions read: the sell two slots later isn't seen
        out = self.run_check(load("solana_pool_wash_launch.json"), early_cap=6)
        self.assertEqual(self.handoffs(out), [])
        for rule in ("Same-transaction handoff", "Paid handoff"):
            self.assertIn(f"{rule}: only the creation slot was read, so later sells weren't checked.", out["cant_check"])
        self.assertFalse([x for x in out["cant_check"] if "only the first 0 s" in x])

    def unpaid_launch(self):
        # the sell's payments to its three buyers taken out: the buys count only through a shared funder
        d = load("solana_pool_wash_launch.json")
        sell = next(t for t in d["txs"] if t["transactionIndex"] == 131)
        ixs = sell["transaction"]["message"]["instructions"]
        sell["transaction"]["message"]["instructions"] = ixs[:5] + ixs[10:11]
        sell["meta"]["innerInstructions"] = [g for g in sell["meta"]["innerInstructions"] if g["index"] < 5]
        seller = solana_check.fee_payer(sell)
        return d, seller

    def test_buyers_first_funded_by_the_seller_fire(self):
        d, seller = self.unpaid_launch()
        out = self.run_check(d, first_funders=lambda call, ws: ([(seller, w) for w in ws], 0, 0))
        (line,) = self.handoffs(out)
        # the largest buyer alone fires; the other two are never looked up, so the counts are floors
        self.assertTrue(line.startswith("Paid handoff: at least 1 wallet paid by the seller or sharing a funder with "
                                        "the seller or creator bought at least 16.7% of supply"), line)

    def test_funder_reads_that_fail_are_a_cant_check_line_and_never_a_main_risk(self):
        d, _ = self.unpaid_launch()

        calls = []

        def broken(call, ws):
            # funder tracing's own read goes through; the handoff stage's reads fail
            calls.append(ws)
            if len(calls) > 1:
                raise RuntimeError("getSignaturesForAddress: rate limited")
            return [], 0, 0

        out = self.run_check(d, first_funders=broken)
        self.assertEqual(self.handoffs(out), [])
        self.assertIn(spw.NOT_FOUND_BUYERS, out["cant_check"])
        self.assertNotIn("POOL_WASH_HANDOFF", [c["code"] for c in out["flag_codes"]])
        self.assertNotIn("handed", out["verdict"])

    def test_a_seller_first_transaction_the_rpc_cant_return_is_a_funder_not_found(self):
        d, seller = self.unpaid_launch()
        looked_up = []
        real = solana_check.first_funders

        def call(method, params, **kw):
            if method == "getSignaturesForAddress":
                return [{"signature": "first:" + params[0]}]
            wallet = params[0].split(":", 1)[1]
            looked_up.append(wallet)
            return None if wallet == seller else {"transaction": {"message": {"accountKeys": [seller]}}}

        out = self.run_check(d, first_funders=lambda _, ws: real(call, ws))
        self.assertIn(seller, looked_up)
        (line,) = self.handoffs(out)
        self.assertTrue(line.startswith("Paid handoff: at least 1 wallet paid by the seller"), line)
        self.assertEqual(real(call, [seller]), ([], 0, 1))

    def test_busy_and_unreadable_early_buyers_get_their_own_notes(self):
        real = solana_check.first_funders
        first_ws = []

        def call(method, params, **kw):
            if method == "getSignaturesForAddress":
                if params[0] == first_ws[0]:
                    return [{"signature": "busy"}] * 1000
                return [{"signature": "first:" + params[0]}]
            return None

        def funders(_, ws):
            if not first_ws:
                first_ws.extend(ws)
            return real(call, ws)

        out = self.run_check(load("solana_pool_wash_launch.json"), first_funders=funders)
        self.assertGreater(len(first_ws), 1)
        self.assertIn("1 early buyers aren't fresh wallets (1,000+ past transactions), so their funding wasn't "
                      "traced.", out["notes"])
        self.assertIn(f"{len(first_ws) - 1} early buyers' first transactions couldn't be read, so their funding "
                      "wasn't traced.", out["notes"])

        def payer_call(method, params, **kw):
            if method == "getSignaturesForAddress":
                return call(method, params)
            wallet = params[0].split(":", 1)[1]
            return None if wallet == first_ws[1] else {"transaction": {"message": {"accountKeys": ["payer"]}}}

        self.assertEqual(real(payer_call, first_ws[:3]), ([("payer", first_ws[2])], 1, 1))

    def test_couldnt_check_lines_never_give_a_main_risk(self):
        from unittest import mock
        lines = [spw.CANT, spw.CANT_PAID, spw.NO_FUNDER_SAME, spw.NOT_FOUND_BUYERS]
        with mock.patch.object(spw, "check", return_value=(None, lines)):
            out = self.run_check(load("solana_pool_wash_launch.json"))
        for line in lines:
            self.assertIn(line, out["cant_check"])
        self.assertEqual(self.handoffs(out), [])
        self.assertNotIn("POOL_WASH_HANDOFF", [c["code"] for c in out["flag_codes"]])


if __name__ == "__main__":
    unittest.main()
