"""ATOMIC_LAUNCH_BUNDLE on Solana: buyers in the create transaction and the transactions at the next consecutive indices
of the creation slot, when that run pays a Jito tip.

Transactions here are synthetic, shaped like jsonParsed getTransaction results (account keys, SOL and token balances
with owners, parsed outer and inner instructions) and Helius getTransactionsForAddress signature rows (slot,
transactionIndex).
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import solana_atomic as sa  # noqa: E402
import solana_check as sc  # noqa: E402
import verdict  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
MINT = "MintAtomic11111111111111111111111111111111"
TIP = "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5"
CURVE, POOL, FEE = "CurvePda111111111111111111111111111111111", "PoolPda1111111111111111111111111111111111", "FeePda11111111111111111111111111111111111"
CREATOR = "Creator1111111111111111111111111111111111"
A, B, C, D = ("BuyerA111111111111111111111111111111111111", "BuyerB111111111111111111111111111111111111",
              "BuyerC111111111111111111111111111111111111", "BuyerD111111111111111111111111111111111111")
TOTAL = 1_000_000_000.0
DEC = 6
SLOT = 400_000_000
KINDS = {CURVE: "program", POOL: "program", FEE: "program", CREATOR: "person", A: "person", B: "person", C: "person",
         D: "person"}


def ui(share):
    return share * TOTAL


def balance(index, owner, amount):
    return {"accountIndex": index, "mint": MINT, "owner": owner,
            "uiTokenAmount": {"amount": str(int(round(amount * 10 ** DEC))), "decimals": DEC, "uiAmount": amount}}


def tx(changes, slot=SLOT, mint_to=(), tip=False, payer=None):
    """changes: (owner, token account, ui before or None, ui after); mint_to: (token account, ui minted)."""
    payer = payer or (changes[0][0] if changes else CREATOR)
    keys = [payer] + [acct for _, acct, _, _ in changes] + ([TIP] if tip else []) + ["11111111111111111111111111111111"]
    pre_sol = [5_000_000_000] + [2_039_280] * len(changes) + ([1_000_000] if tip else []) + [1]
    post_sol = list(pre_sol)
    instructions, inner = [], []
    if tip:
        post_sol[0] -= 1_000_000
        post_sol[keys.index(TIP)] += 1_000_000
        instructions.append({"program": "system", "programId": "11111111111111111111111111111111",
                             "parsed": {"type": "transfer", "info": {"source": payer, "destination": TIP,
                                                                     "lamports": 1_000_000}}})
    for acct, amount in mint_to:
        inner.append({"program": "spl-token", "programId": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                      "parsed": {"type": "mintTo", "info": {"mint": MINT, "account": acct, "mintAuthority": CURVE,
                                                            "amount": str(int(round(amount * 10 ** DEC)))}}})
    pre = [balance(i + 1, o, before) for i, (o, _, before, _) in enumerate(changes) if before is not None]
    post = [balance(i + 1, o, after) for i, (o, _, _, after) in enumerate(changes)]
    return {"slot": slot, "blockTime": 1_800_000_000, "transaction": {
        "signatures": [f"sig{id(changes)}"],
        "message": {"accountKeys": [{"pubkey": k, "signer": i == 0, "writable": True} for i, k in enumerate(keys)],
                    "instructions": instructions}},
        "meta": {"err": None, "preBalances": pre_sol, "postBalances": post_sol, "preTokenBalances": pre,
                 "postTokenBalances": post, "innerInstructions": [{"index": 0, "instructions": inner}] if inner else []}}


def rows_for(txs, indices, slots=None):
    return [{"signature": t["transaction"]["signatures"][0], "slot": (slots or [t["slot"] for t in txs])[i],
             "transactionIndex": idx, "blockTime": t["blockTime"], "err": None} for i, (t, idx) in enumerate(zip(txs, indices))]


def create(creator_buy=0.01, tip=False):
    """pump.fun-style create: the whole supply is minted to the curve, which sells creator_buy to the creator."""
    return tx([(CURVE, "CurveAta", None, ui(1 - creator_buy)), (CREATOR, "CreatorAta", None, ui(creator_buy))],
              mint_to=[("CurveAta", ui(1.0))], payer=CREATOR, tip=tip)


def buy(who, share, curve_before, tip=False, acct=None, slot=SLOT, received=None):
    got = share if received is None else received
    return tx([(who, acct or who[:6] + "Ata", None, ui(got)), (CURVE, "CurveAta", ui(curve_before), ui(curve_before - share))],
              tip=tip, slot=slot, payer=who)


def bundled_launch(tip_last=True):
    """create (creator buys 1%), then A, B, C buy 2% each at the next three indices; the last one tips."""
    return [create(), buy(A, 0.02, 0.99), buy(B, 0.02, 0.97), buy(C, 0.02, 0.95, tip=tip_last)]


class Rule(unittest.TestCase):
    def test_tipped_consecutive_run_of_buyers_fires(self):
        txs = bundled_launch()
        found = sa.detect(rows_for(txs, [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL)
        self.assertIsNotNone(found)
        self.assertEqual(found["recipients"], 3)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))
        self.assertAlmostEqual(found["share"], 0.06)
        self.assertAlmostEqual(found["creator_share"], 0.01)
        self.assertEqual(found["txs"], 4)

    def test_the_creators_buy_in_the_create_doesnt_count_toward_the_wallets(self):
        # a tipped create with a 5% dev buy, then untipped 0.5% buys by A and B
        txs = [create(0.05, tip=True), buy(A, 0.005, 0.95), buy(B, 0.005, 0.945)]
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2]), txs, MINT, KINDS, TOTAL))

    def test_a_creator_buy_after_the_create_is_its_share_not_a_wallet(self):
        txs = [create(0.0), buy(CREATOR, 0.03, 1.0), buy(A, 0.02, 0.97), buy(B, 0.02, 0.95), buy(C, 0.02, 0.93, tip=True)]
        found = sa.detect(rows_for(txs, range(5)), txs, MINT, KINDS, TOTAL)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))
        self.assertAlmostEqual(found["creator_share"], 0.03)
        self.assertTrue(sa.flag_text(found).endswith(" The creator took 3.0% in the tipped run."), sa.flag_text(found))

    def test_bro_shape_doesnt_fire(self):
        # BRO on mainnet: a tipped create with the creator's 17.88% dev buy, then one untipped two-signer transaction
        # at the next index buying 3.76% and 2.83%
        pair = tx([(A, "BuyerAAta", None, ui(0.0376)), (B, "BuyerBAta", None, ui(0.0283)),
                   (CURVE, "CurveAta", ui(0.8212), ui(0.8212 - 0.0659))], payer=A)
        txs = [create(0.1788, tip=True), pair]
        self.assertIsNone(sa.detect(rows_for(txs, [20, 21]), txs, MINT, KINDS, TOTAL))
        take = sa.tipped_take(rows_for(txs, [20, 21]), txs, MINT, KINDS, TOTAL)
        self.assertEqual(take["wallets"], [CREATOR])
        self.assertEqual(sa.take_text(take),
                         "The creator took 17.9% of supply inside the create transaction, with a Jito tip.")

    def test_a_tip_after_the_first_five_transactions_isnt_the_creates_bundle(self):
        # untipped create, 2% buys by A, B, C, small buys at +4 and +5, then a sniper's self-tipped 0.1% at +6
        txs = [create(0.0), buy(A, 0.02, 1.0), buy(B, 0.02, 0.98), buy(C, 0.02, 0.96), buy(D, 0.001, 0.94),
               buy(D, 0.001, 0.939, acct="AtaD2"), buy("Sniper1111111111111111111111111111111111111", 0.001, 0.938, tip=True)]
        kinds = dict(KINDS, Sniper1111111111111111111111111111111111111="person")
        self.assertIsNone(sa.detect(rows_for(txs, range(7)), txs, MINT, kinds, TOTAL))

    def test_only_the_first_five_transactions_count(self):
        # tip in the 5th; a large buy at +5 is outside a 5-transaction bundle
        txs = [create(0.0), buy(A, 0.02, 1.0), buy(B, 0.02, 0.98), buy(C, 0.02, 0.96), buy(D, 0.001, 0.94, tip=True),
               buy("Late111111111111111111111111111111111111111", 0.3, 0.939)]
        kinds = dict(KINDS, Late111111111111111111111111111111111111111="person")
        found = sa.detect(rows_for(txs, range(6)), txs, MINT, kinds, TOTAL)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))
        self.assertAlmostEqual(found["share"], 0.06)
        self.assertEqual(found["txs"], 5)

    def test_untipped_buys_after_the_last_tip_arent_the_bundle(self):
        # the creator tips its own create with a 2% dev buy; untipped 2% snipers follow at +1..+3
        txs = [create(0.02, tip=True), buy(A, 0.02, 0.98), buy(B, 0.02, 0.96), buy(C, 0.02, 0.94)]
        self.assertIsNone(sa.detect(rows_for(txs, range(4)), txs, MINT, KINDS, TOTAL))

    def test_separately_tipped_snipers_dont_fire(self):
        # untipped create, then A, B and C each pay their own Jito tip: separate bundles, not one with the create
        txs = [create(0.0), buy(A, 0.02, 1.0, tip=True), buy(B, 0.02, 0.98, tip=True), buy(C, 0.02, 0.96, tip=True)]
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))

    def test_a_tipped_create_without_a_buy_is_a_second_tipper(self):
        # the creator tips a create it buys nothing in; B and C buy untipped; A tips its own buy at +3
        txs = [create(0.0, tip=True), buy(B, 0.02, 1.0), buy(C, 0.02, 0.98), buy(A, 0.02, 0.96, tip=True)]
        self.assertIsNone(sa.detect(rows_for(txs, range(4)), txs, MINT, KINDS, TOTAL))

    def test_a_tipped_sell_by_another_signer_is_a_second_tipper(self):
        sell = tx([(D, "BuyerDAta", ui(0.001), 0.0), (CURVE, "CurveAta", ui(0.98), ui(0.981))], tip=True, payer=D)
        txs = [create(0.0), buy(A, 0.02, 1.0), sell, buy(B, 0.02, 0.981), buy(C, 0.02, 0.961, tip=True)]
        self.assertIsNone(sa.detect(rows_for(txs, range(5)), txs, MINT, KINDS, TOTAL))

    def test_one_signer_tipping_twice_is_still_one_tipper(self):
        txs = [create(0.0), buy(A, 0.02, 1.0, tip=True), buy(B, 0.02, 0.98), buy(C, 0.02, 0.96),
               buy(A, 0.02, 0.94, acct="AtaA2", tip=True)]
        found = sa.detect(rows_for(txs, [0, 1, 2, 3, 4]), txs, MINT, KINDS, TOTAL)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))

    def test_same_buys_without_a_tip_dont_fire(self):
        txs = bundled_launch(tip_last=False)
        self.assertIsNone(sa.detect(rows_for(txs, [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL))

    def test_same_buys_at_non_consecutive_indices_dont_fire(self):
        txs = bundled_launch()
        self.assertIsNone(sa.detect(rows_for(txs, [10, 12, 14, 16]), txs, MINT, KINDS, TOTAL))

    def test_same_buys_spread_over_slots_dont_fire(self):
        txs = bundled_launch()
        rows = rows_for(txs, [10, 11, 12, 13], slots=[SLOT, SLOT + 1, SLOT + 1, SLOT + 1])
        self.assertIsNone(sa.detect(rows, txs, MINT, KINDS, TOTAL))

    def test_run_stops_at_the_first_gap(self):
        txs = bundled_launch()
        # C's tipped buy sits after a gap: the run is create, A, B, and nothing in it tipped
        self.assertIsNone(sa.detect(rows_for(txs, [10, 11, 12, 14]), txs, MINT, KINDS, TOTAL))

    def test_below_the_evm_thresholds_doesnt_fire(self):
        txs = [create(0.0), buy(A, 0.002, 1.0), buy(B, 0.02, 0.998), buy(C, 0.02, 0.978, tip=True)]
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))  # A is under 0.25%
        txs = [create(0.0), buy(A, 0.01, 1.0), buy(B, 0.01, 0.99), buy(C, 0.01, 0.98, tip=True)]
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))  # 3% in all, under 5%

    def test_one_owner_with_three_token_accounts_is_one_wallet(self):
        txs = [create(0.0), buy(A, 0.03, 1.0, acct="AtaA1"), buy(A, 0.03, 0.97, acct="AtaA2"),
               buy(A, 0.03, 0.94, acct="AtaA3"), buy(B, 0.03, 0.91, tip=True)]
        rows = rows_for(txs, [0, 1, 2, 3, 4])
        self.assertIsNone(sa.detect(rows, txs, MINT, KINDS, TOTAL))
        kept = sa.run_buys(txs, MINT, KINDS)
        self.assertAlmostEqual(kept[A], ui(0.09))
        self.assertEqual(sorted(w for w, v in kept.items() if v > 0), [A, B])

    def test_a_wallet_to_wallet_transfer_isnt_a_buy(self):
        send = tx([(A, "BuyerAAta", ui(0.02), 0.0), (B, "BuyerBAta", None, ui(0.02))], tip=True, payer=A)
        self.assertNotIn(B, sa.run_buys([send], MINT, KINDS))
        sell_out = tx([(A, "BuyerAAta", ui(0.02), 0.0), (CURVE, "CurveAta", ui(0.9), ui(0.92))], payer=A)
        self.assertNotIn(A, sa.run_buys([buy(A, 0.02, 0.92), sell_out], MINT, KINDS))

    def test_curve_pool_and_fee_accounts_arent_buyers(self):
        migrate = tx([(CURVE, "CurveAta", ui(0.99), 0.0), (POOL, "PoolAta", None, ui(0.98)), (FEE, "FeeAta", None, ui(0.01))],
                     payer=A)
        txs = [create(0.0), migrate, buy(A, 0.03, 0.0), buy(B, 0.03, 0.0, tip=True)]
        kept = sa.run_buys(txs, MINT, KINDS)
        self.assertNotIn(CURVE, kept)
        self.assertNotIn(POOL, kept)
        self.assertNotIn(FEE, kept)
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))

    def test_an_unknown_program_owner_buying_isnt_the_migration(self):
        # an owner missing from kinds (read as a program) buys 2% at +1; the curve doesn't empty, so the run goes on
        txs = [create(0.0), buy("Unknown111111111111111111111111111111111111", 0.02, 1.0), buy(A, 0.02, 0.98),
               buy(B, 0.02, 0.96), buy(C, 0.02, 0.94, tip=True)]
        self.assertFalse(sa.migrates(txs[1], MINT, KINDS))
        found = sa.detect(rows_for(txs, range(5)), txs, MINT, KINDS, TOTAL)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))
        self.assertEqual(found["txs"], 5)

    def test_a_program_wallet_selling_out_to_the_curve_isnt_the_migration(self):
        # a smart-wallet PDA (labelled program) sells all it holds back to the curve at +2; the curve doesn't empty
        bot = "BotPda11111111111111111111111111111111111111"
        sell = tx([(bot, "BotAta", ui(0.01), 0.0), (CURVE, "CurveAta", ui(0.98), ui(0.99))], payer=A)
        kinds = dict(KINDS, **{bot: "program"})
        txs = [create(0.0), buy(A, 0.02, 1.0), sell, buy(B, 0.02, 0.99), buy(C, 0.02, 0.97, tip=True)]
        self.assertFalse(sa.migrates(sell, MINT, kinds, curves={CURVE}))
        found = sa.detect(rows_for(txs, range(5)), txs, MINT, kinds, TOTAL)
        self.assertIsNotNone(found)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))

    def test_coin_moving_into_a_known_pool_is_the_migration(self):
        # the curve sends part of its coin to the pool without emptying: a migration only because the pool is known
        move = tx([(CURVE, "CurveAta", ui(0.9), ui(0.1)), (POOL, "PoolAta", None, ui(0.8))], payer=A)
        self.assertFalse(sa.migrates(move, MINT, KINDS))
        self.assertTrue(sa.migrates(move, MINT, KINDS, pools={POOL}))
        txs = [create(0.0), buy(A, 0.02, 1.0), move, buy(B, 0.02, 0.1), buy(C, 0.02, 0.08, tip=True)]
        self.assertEqual(len(sa.creation_run(rows_for(txs, range(5)), txs, MINT, KINDS, pools={POOL})), 2)

    def test_token_2022_transfer_fee_doesnt_inflate_the_share(self):
        # the curve sends 3% each; a 1% transfer fee is withheld, so each buyer receives 2.97%
        txs = [create(0.0), buy(A, 0.03, 1.0, received=0.0297), buy(B, 0.03, 0.97, received=0.0297),
               buy(C, 0.03, 0.94, received=0.0297, tip=True)]
        found = sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL)
        self.assertAlmostEqual(found["share"], 0.0891)

    def test_mint_to_creator_is_an_allocation_not_a_buy(self):
        # the whole supply is minted to the creator, who seeds a pool with 80% and keeps 20%
        seed = tx([(CREATOR, "CreatorAta", None, ui(0.2)), (POOL, "PoolAta", None, ui(0.8))],
                  mint_to=[("CreatorAta", ui(1.0))], payer=CREATOR)
        txs = [seed, buy(A, 0.02, 0.8), buy(B, 0.02, 0.78), buy(C, 0.02, 0.76, tip=True)]
        found = sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL)
        self.assertIsNotNone(found)
        self.assertNotIn(CREATOR, found["wallets"])
        self.assertAlmostEqual(found["share"], 0.06)

    def test_coin_sent_by_the_creator_isnt_bought(self):
        seed = tx([(CREATOR, "CreatorAta", None, ui(1.0))], mint_to=[("CreatorAta", ui(1.0))], payer=CREATOR)
        sends = [tx([(CREATOR, "CreatorAta", ui(1.0 - 0.02 * i), ui(1.0 - 0.02 * (i + 1))), (w, w[:6] + "Ata", None, ui(0.02))],
                    tip=i == 2, payer=CREATOR) for i, w in enumerate((A, B, C))]
        txs = [seed] + sends
        self.assertIsNone(sa.detect(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))

    def test_a_sale_inside_the_run_lowers_what_is_kept(self):
        sell = tx([(A, "BuyerAAta", ui(0.04), ui(0.02)), (CURVE, "CurveAta", ui(0.96), ui(0.98))], payer=A)
        txs = [create(0.0), buy(A, 0.04, 1.0), sell, buy(B, 0.02, 0.98), buy(C, 0.02, 0.96, tip=True)]
        found = sa.detect(rows_for(txs, [10, 11, 12, 13, 14]), txs, MINT, KINDS, TOTAL)
        self.assertEqual(sorted(found["wallets"]), sorted([A, B, C]))
        self.assertAlmostEqual(found["share"], 0.06)

    def test_tip_accounts_are_the_eight_jito_accounts(self):
        self.assertEqual(len(sa.TIP_ACCOUNTS), 8)
        self.assertIn(TIP, sa.TIP_ACCOUNTS)


class Wording(unittest.TestCase):
    def found(self, wallets=(A, B, C), held_now=0.01):
        return {"recipients": len(wallets), "share": 0.07, "txs": 4, "wallets": sorted(wallets), "held_now": held_now}

    SAME_SLOT = "Likely bundle: 3 wallets took 7.0% in the launch block; of the 3 profiled, 0 look like sniper bots (1,000+ txs) and 3 are fresh wallets made for this launch."

    def test_flag_text_is_measured(self):
        text = sa.flag_text(self.found())
        self.assertEqual(text, "Atomic launch bundle: 3 wallets took 7.0% of supply in the create transaction and the 3 "
                               "right after it, in the creation slot, with a Jito tip; they hold 1.0% now.")
        self.assertEqual(verdict.flag_codes([text])[0]["code"], "ATOMIC_LAUNCH_BUNDLE")

    def test_same_wallets_fold_into_one_atomic_line(self):
        suffix = " Of the 3 profiled, 0 are sniper bots (1,000+ txs) and 3 are fresh wallets made for this launch."
        lines = sa.report_lines(self.found(), [A, B, C], self.SAME_SLOT, suffix)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("Atomic launch bundle: 3 wallets took 7.0%"), lines)
        self.assertTrue(lines[0].endswith(suffix), lines)
        self.assertEqual([c["code"] for c in verdict.flag_codes(lines)], ["ATOMIC_LAUNCH_BUNDLE"])

    def test_same_slot_covering_more_wallets_keeps_both_without_repeating_numbers(self):
        same = "Likely bundle: 6 wallets took 12.0% in the launch block; of the 6 profiled, 0 look like sniper bots (1,000+ txs) and 6 are fresh wallets made for this launch."
        lines = sa.report_lines(self.found(), [A, B, C, D, "Other", "Other2"], same, "")
        self.assertEqual(lines[1], same)
        self.assertEqual(lines[0], "Atomic launch bundle: 3 of the creation-slot buyers took 7.0% of supply in the create "
                                   "transaction and the 3 right after it, with a Jito tip; they hold 1.0% now.")
        self.assertNotIn("12.0%", lines[0])
        self.assertNotIn(" 6 ", lines[0])
        self.assertEqual(verdict.primary_flag(lines)["code"], "ATOMIC_LAUNCH_BUNDLE")

    def test_different_wallets_keep_both_full_lines(self):
        same = "Likely bundle: 3 wallets took 9.0% in the launch block; of the 3 profiled, 0 look like sniper bots (1,000+ txs) and 3 are fresh wallets made for this launch."
        lines = sa.report_lines(self.found(), [A, B, D], same, "")
        self.assertEqual(lines, [sa.flag_text(self.found()), same])
        self.assertEqual(verdict.primary_flag(lines)["code"], "ATOMIC_LAUNCH_BUNDLE")

    def test_mostly_sniper_same_slot_line_is_never_folded_away(self):
        same = "Snipers: 3 wallets took 7.0% in the launch block; 2 of the 3 profiled are sniper bots (1,000+ txs)."
        suffix = " They are mostly sniper bots: 2 of the 3 profiled have 1,000+ txs."
        lines = sa.report_lines(self.found(), self.found()["wallets"], same, suffix)
        self.assertEqual(lines, [sa.flag_text(self.found()), same])
        self.assertEqual([c["code"] for c in verdict.flag_codes(lines)], ["ATOMIC_LAUNCH_BUNDLE", "SNIPER_CLUSTER"])

    def test_no_same_slot_line_leaves_the_atomic_line_alone(self):
        self.assertEqual(sa.report_lines(self.found(), [], "", ""), [sa.flag_text(self.found())])

    def test_no_bundle_leaves_the_same_slot_line_alone(self):
        self.assertEqual(sa.report_lines(None, [A, B, C], self.SAME_SLOT, ""), [self.SAME_SLOT])
        self.assertEqual(sa.report_lines(None, [], "", ""), [])

    def test_verdict_describes_the_solana_run_and_leaves_evm_alone(self):
        import atomic_bundle
        solana = ("a crowd of wallets took a large share in the create transaction and the transactions right after it, "
                  "with a Jito tip")
        for text in (sa.flag_text(self.found()), sa.flag_text(self.found(), of_same_slot=True)):
            primary = verdict.primary_flag([text])
            self.assertEqual((primary["code"], primary["severity"]), ("ATOMIC_LAUNCH_BUNDLE", 3))
            self.assertEqual(primary["verdict"], f"Main risk: {solana} ({text})")
        evm = atomic_bundle.flag_text({"recipients": 5, "people": 5, "contracts": 0, "share": 0.2,
                                       "tag": "same-transaction bundle", "held_now": 0.01})
        primary = verdict.primary_flag([evm])
        self.assertEqual(primary["code"], "ATOMIC_LAUNCH_BUNDLE")
        self.assertEqual(primary["verdict"],
                         f"Main risk: a crowd of wallets took a large share inside the launch transaction itself ({evm})")

    def test_verdict_for_a_create_only_run_names_only_the_create(self):
        one = dict(self.found(), txs=1)
        for text in (sa.flag_text(one), sa.flag_text(one, of_same_slot=True)):
            primary = verdict.primary_flag([text])
            self.assertEqual((primary["code"], primary["severity"]), ("ATOMIC_LAUNCH_BUNDLE", 3))
            self.assertEqual(primary["verdict"], "Main risk: a crowd of wallets took a large share in the create "
                                                 f"transaction, with a Jito tip ({text})")
        take = {"wallets": [A], "share": 0.03, "positions": [0], "by_creator": False}
        multi = f"{sa.flag_text(self.found())} {sa.take_text(take)}"
        self.assertIn("in the create transaction, with a Jito tip", multi)
        self.assertIn("and the transactions right after it", verdict.primary_flag([multi])["verdict"])

    def test_creator_clause_only_when_the_creator_took_a_share(self):
        text = sa.flag_text(dict(self.found(), creator_share=0.05, held_now=None))
        self.assertTrue(text.endswith("with a Jito tip. The creator took 5.0% in the tipped run."), text)
        self.assertNotIn("creator", sa.flag_text(dict(self.found(), creator_share=0.0001)))

    def test_unknown_holdings_drop_the_hold_clause(self):
        self.assertNotIn("hold", sa.flag_text(self.found(held_now=None)))


class CouldntCheck(unittest.TestCase):
    def test_rows_without_transaction_indices_say_so(self):
        txs = bundled_launch()
        rows = [{"signature": "s", "slot": SLOT, "blockTime": 1} for _ in txs]  # getSignaturesForAddress rows
        found, cant = sa.check(rows, txs, MINT, KINDS, TOTAL)
        self.assertIsNone(found)
        self.assertEqual(cant, [sa.CANT_CHECK])

    def test_malformed_creation_transaction_says_so(self):
        txs = bundled_launch()
        txs[0] = {"slot": SLOT, "meta": None, "transaction": None}
        found, cant = sa.check(rows_for(bundled_launch(), [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL)
        self.assertIsNone(found)
        self.assertEqual(cant, [sa.CANT_CHECK])
        self.assertEqual(sa.check([], [], MINT, KINDS, TOTAL), (None, [sa.CANT_CHECK]))

    def test_a_missing_transaction_says_so(self):
        txs = bundled_launch()
        txs[2] = None  # getTransaction found nothing
        self.assertEqual(sa.check(rows_for(bundled_launch(), [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL),
                         (None, [sa.CANT_CHECK]))
        self.assertIsNone(sa.tipped_take(rows_for(bundled_launch(), [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL))

    def test_missing_sol_balances_say_so(self):
        for field in ("preBalances", "postBalances"):
            for broken in ({field: None}, {}):
                txs = bundled_launch()
                meta = {k: v for k, v in txs[0]["meta"].items() if k != field}
                txs[0]["meta"] = dict(meta, **broken)
                rows = rows_for(bundled_launch(), [10, 11, 12, 13])
                self.assertEqual(sa.check(rows, txs, MINT, KINDS, TOTAL), (None, [sa.CANT_CHECK]), (field, broken))
                self.assertIsNone(sa.tipped_take(rows, txs, MINT, KINDS, TOTAL))

    def test_coding_errors_raise(self):
        txs = bundled_launch()
        rows = rows_for(txs, [10, 11, 12, 13])
        for err in (TypeError, AttributeError):
            with mock.patch.object(sa, "run_buys", side_effect=err("bug")):
                self.assertRaises(err, sa.check, rows, txs, MINT, KINDS, TOTAL)
                self.assertRaises(err, sa.tipped_take, rows, txs, MINT, KINDS, TOTAL)

    def test_clean_read_has_no_cant_check(self):
        txs = bundled_launch()
        found, cant = sa.check(rows_for(txs, [10, 11, 12, 13]), txs, MINT, KINDS, TOTAL)
        self.assertIsNotNone(found)
        self.assertEqual(cant, [])


class ExistingFixtures(unittest.TestCase):
    """BRO, SPIN and ANTITRUMP carry no transaction indices, so every creation-slot transaction is treated as
    consecutive in fixture order: the widest run the data allows. They carry no parsed instructions either, so a buy
    inside the create transaction (minted to the curve, sold to the creator) can't be told from a mint-to-creator and
    isn't counted. These test reading old fixtures without indices or instructions, not real behaviour: BRO's real
    on-chain shape is Rule.test_bro_shape_doesnt_fire."""

    def run_fixture(self, name):
        d = json.loads((FIX / f"solana_{name}.json").read_text())
        kinds = sc.account_kinds(lambda method, params: {"value": [None for _ in params[0]]}, list(d["owner_kinds"]))
        txs = d["txs"]
        rows = rows_for(txs, list(range(len(txs))))
        total = sc.launch_supply(d["supply_ui"], txs, d["mint"], kinds)
        return sa.detect(rows, txs, d["mint"], kinds, total), sa.creation_run(rows, txs, d["mint"], kinds)

    def test_bro_fixture_without_indices_or_instructions_doesnt_fire(self):
        found, run = self.run_fixture("bro")
        self.assertIsNone(found)
        self.assertEqual(len(run), 2)

    def test_spin_doesnt_fire(self):
        found, run = self.run_fixture("spin")
        self.assertIsNone(found)
        self.assertEqual(len(run), 3)

    def test_antitrump_doesnt_fire(self):
        found, run = self.run_fixture("antitrump")
        self.assertIsNone(found)
        self.assertEqual(len(run), 1)


class RealChain(unittest.TestCase):
    """Creation slots read from Solana mainnet, trimmed to the coin's first transactions (see each fixture's source)."""

    def load(self, name):
        d = json.loads((FIX / f"solana_atomic_{name}.json").read_text())
        kinds = dict(d["owner_kinds"])
        total = sc.launch_supply(d["supply_ui"], d["txs"], d["mint"], kinds)
        return d, kinds, total

    def test_bear_fires(self):
        # create, then four single-signer curve buys at the next four indices; the last one tips Jito
        d, kinds, total = self.load("bear")
        run = sa.creation_run(d["rows"], d["txs"], d["mint"], kinds)
        self.assertEqual([k for k, t in enumerate(run) if sa.tipped(t)], [4])
        found = sa.detect(d["rows"], d["txs"], d["mint"], kinds, total)
        self.assertIsNotNone(found)
        self.assertEqual(found["recipients"], 4)
        self.assertEqual(found["txs"], 5)
        self.assertAlmostEqual(found["share"], 0.6500, places=4)
        kept = sa.run_buys(d["txs"], d["mint"], kinds)
        shares = sorted(round(kept[w] / total * 100, 2) for w in found["wallets"])
        self.assertEqual(shares, [11.31, 15.39, 16.09, 22.22])
        self.assertEqual(sa.flag_text(dict(found, held_now=None)),
                         "Atomic launch bundle: 4 wallets took 65.0% of supply in the create transaction and the 4 right "
                         "after it, in the creation slot, with a Jito tip.")

    def test_ninu_migration_isnt_a_buy_and_ends_the_run(self):
        # create, two two-signer curve buys that empty the curve, the PumpSwap migration, then the migrator's tipped buy
        d, kinds, total = self.load("ninu")
        migration = d["txs"][3]
        curves = sa.launch_curves(d["txs"][0], d["mint"], kinds)
        self.assertEqual(len(curves), 1)
        self.assertTrue(sa.migrates(migration, d["mint"], kinds, curves=curves))
        self.assertEqual(sa.run_buys([migration], d["mint"], kinds), {})
        self.assertFalse(any(sa.migrates(t, d["mint"], kinds, curves=curves) for t in d["txs"][:3] + d["txs"][4:]))
        self.assertEqual(len(sa.creation_run(d["rows"], d["txs"], d["mint"], kinds)), 3)

    def test_ninu_doesnt_fire(self):
        # the run is the create and the two untipped buys; the only tip is the migrator's, after the run ends
        d, kinds, total = self.load("ninu")
        self.assertIsNone(sa.detect(d["rows"], d["txs"], d["mint"], kinds, total))


class TippedTake(unittest.TestCase):
    """$LAUNCH (mainnet): the creator's 1.0% inside the create, then one wallet's Jito-tipped 30.0% buy at the next index.
    One tipped wallet isn't an atomic bundle (3+ wallets), but the report names that buy."""

    def load(self):
        return RealChain.load(self, "launch")

    def test_one_tipped_buyer_isnt_an_atomic_bundle(self):
        d, kinds, total = self.load()
        self.assertEqual(len(sa.creation_run(d["rows"], d["txs"], d["mint"], kinds)), 2)
        self.assertIsNone(sa.detect(d["rows"], d["txs"], d["mint"], kinds, total))

    def test_the_tipped_buy_is_measured(self):
        d, kinds, total = self.load()
        take = sa.tipped_take(d["rows"], d["txs"], d["mint"], kinds, total)
        self.assertEqual(len(take["wallets"]), 1)
        self.assertAlmostEqual(take["share"], 0.30, places=4)
        self.assertEqual(sa.take_text(take),
                         "1 wallet took 30.0% of supply in the transaction right after the create, with a Jito tip.")

    def test_untipped_or_small_takes_arent_named(self):
        txs = bundled_launch(tip_last=False)
        self.assertIsNone(sa.tipped_take(rows_for(txs, [0, 1, 2, 3]), txs, MINT, KINDS, TOTAL))
        txs = [create(0.0), buy(A, 0.04, 1.0, tip=True)]
        self.assertIsNone(sa.tipped_take(rows_for(txs, [0, 1]), txs, MINT, KINDS, TOTAL))  # under 5%

    def test_where_wording(self):
        take = {"wallets": [A, B], "share": 0.2, "positions": [0]}
        self.assertEqual(sa.take_text(take), "2 wallets took 20.0% of supply in the create transaction, with a Jito tip.")
        self.assertIn("in the transaction 3 after the create,", sa.take_text(dict(take, positions=[3])))
        self.assertIn("in 2 tipped transactions from the create on,", sa.take_text(dict(take, positions=[1, 3])))

    def test_no_covering_line_gives_the_sentence_back(self):
        take = {"wallets": [A], "share": 0.3, "positions": [1]}
        self.assertEqual(sa.name_take(["x."], [[B, C]], take), (["x."], sa.take_text(take)))
        self.assertEqual(sa.name_take(["x.", "y."], [[B], [A, B]], take), (["x.", "y. " + sa.take_text(take)], None))
        self.assertEqual(sa.name_take(["x."], [[A]], None), (["x."], None))

    def test_report_names_it_on_the_line_that_covers_the_wallet(self):
        d, kinds, total = self.load()
        out = CheckSolana.run_check(self, d["txs"], d["rows"], mint=d["mint"], kinds=kinds)
        named = [f for f in out["extra_flags"] if "with a Jito tip" in f]
        self.assertEqual(len(named), 1, out["extra_flags"])
        self.assertTrue(named[0].startswith("2 wallets took 46.7% of supply in the first 1 s of trading"), named)
        self.assertTrue(named[0].endswith(
            " 1 wallet took 30.0% of supply in the transaction right after the create, with a Jito tip."), named)
        self.assertEqual([c["code"] for c in out["flag_codes"]], ["BUNDLE"])
        self.assertNotIn("atomic_bundle", out["launch"])


class CheckSolana(unittest.TestCase):
    """check_solana end to end with the RPC and the other stages stubbed: the atomic line lands in the report, folds with
    the same-slot buyer line, and a run it can't read is a couldn't-check line with the rest of the report intact."""

    def run_check(self, txs, rows, mint=MINT, kinds=KINDS):
        import creator
        import creator_network
        import dump_explainer
        import launch_check as cc

        class Rpc:
            url = "https://mainnet.helius-rpc.com/?api-key=test"

            def __init__(self, *args, **kwargs):
                pass

            def call(self, method, params):
                if method == "getAccountInfo":
                    return {"value": {"data": {"parsed": {"info": {"supply": str(int(TOTAL * 10 ** DEC)), "decimals": DEC}}}}}
                if method == "getTransaction":
                    return txs[0]
                if method in ("getTokenLargestAccounts", "getMultipleAccounts"):
                    return {"value": []}
                if method == "getSignaturesForAddress":
                    return []
                raise AssertionError((method, params))

        kinds = dict(kinds)
        with mock.patch.object(cc, "Rpc", Rpc), \
                mock.patch.object(cc, "gt_holders", return_value=None), \
                mock.patch.object(sc, "launch_sigs", return_value=(rows, False)), \
                mock.patch.object(sc, "launch_txs", return_value=txs), \
                mock.patch.object(sc, "account_kinds", side_effect=lambda call, ws: {w: kinds.get(w, "program") for w in ws}), \
                mock.patch.object(sc, "holding", side_effect=lambda call, w, mint: ui(0.005) if w in KINDS else 0.0), \
                mock.patch.object(sc, "first_funders", return_value=([], 0, 0)), \
                mock.patch.object(sc.snipers, "solana_wallet_profiles", return_value={}), \
                mock.patch.object(sc.solana_traps, "mint_trap_findings", return_value=([], [], [])), \
                mock.patch.object(sc.solana_liquidity, "apply_solana_checks",
                                  return_value={"flags": [], "notes": [], "cant_check": []}), \
                mock.patch.object(sc.holder_patterns, "solana_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(creator, "add_solana_creator_checks", return_value=[]), \
                mock.patch.object(creator_network, "add_solana_creator_network"), \
                mock.patch.object(dump_explainer, "add_solana_dump_explainer"):
            return sc.check_solana(cc, mint, None)

    def lines(self, out, start):
        return [f for f in out["extra_flags"] if f.startswith(start)]

    def test_same_wallets_give_one_atomic_line(self):
        txs = [create(0.0), buy(A, 0.02, 1.0), buy(B, 0.02, 0.98), buy(C, 0.02, 0.96, tip=True)]
        out = self.run_check(txs, rows_for(txs, [7, 8, 9, 10]))
        self.assertEqual(self.lines(out, "Likely bundle:"), [])
        self.assertEqual(self.lines(out, "Atomic launch bundle:"), [
            "Atomic launch bundle: 3 wallets took 6.0% of supply in the create transaction and the 3 right after it, in "
            "the creation slot, with a Jito tip; they hold 1.5% now."])
        self.assertIn("ATOMIC_LAUNCH_BUNDLE", [c["code"] for c in out["flag_codes"]])
        self.assertEqual(out["launch"]["atomic_bundle"]["recipients"], 3)
        self.assertNotIn(sa.CANT_CHECK, out["cant_check"])

    def test_creator_buy_in_the_create_gives_one_line_with_the_creator_apart(self):
        # the same 3 wallets bought in the creation slot: one atomic line, the creator's 1.0% a separate clause
        txs = bundled_launch()
        out = self.run_check(txs, rows_for(txs, [7, 8, 9, 10]))
        self.assertEqual(self.lines(out, "Likely bundle:"), [])
        self.assertEqual(self.lines(out, "Atomic launch bundle:"), [
            "Atomic launch bundle: 3 wallets took 6.0% of supply in the create transaction and the 3 right after it, in "
            "the creation slot, with a Jito tip; they hold 1.5% now. The creator took 1.0% in the tipped run."])
        self.assertEqual(sum("6.0%" in f for f in out["extra_flags"]), 1, out["extra_flags"])
        self.assertTrue(out["verdict"].startswith("Main risk: a crowd of wallets"), out["verdict"])

    def test_a_tipped_creator_dev_buy_is_a_note(self):
        # early-buyer lines never count the buy inside the create, so no line covers the creator: it lands in notes
        txs = [create(0.06, tip=True), buy(A, 0.005, 0.94)]
        out = self.run_check(txs, rows_for(txs, [3, 4]))
        sentence = "The creator took 6.0% of supply inside the create transaction, with a Jito tip."
        self.assertIn(sentence, out["notes"])
        self.assertFalse(any(sentence in f for f in out["extra_flags"]), out["extra_flags"])

    def test_unreadable_run_is_a_cant_check_line_and_the_rest_stands(self):
        txs = bundled_launch()
        rows = [{"signature": f"s{i}", "slot": SLOT, "blockTime": 1_800_000_000, "err": None} for i in range(len(txs))]
        out = self.run_check(txs, rows)
        self.assertIn(sa.CANT_CHECK, out["cant_check"])
        self.assertEqual(self.lines(out, "Atomic launch bundle:"), [])
        self.assertEqual(len(self.lines(out, "Likely bundle: 3 wallets took 6.0% in the launch block")), 1)
        self.assertEqual(out["launch"]["early_buyers"], 3)


if __name__ == "__main__":
    unittest.main()
