import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import verdict  # noqa: E402


class VerdictRules(unittest.TestCase):
    FIX = Path(__file__).parent / "fixtures" / "verdict_cases.json"

    def load_cases(self):
        return json.loads(self.FIX.read_text())

    def test_primary_rule_order_and_sentence(self):
        for case in self.load_cases():
            with self.subTest(case=case["name"]):
                primary = verdict.primary_flag(case["flags"])
                self.assertEqual(primary["code"], case["expected_code"])
                self.assertIn(case["verdict_contains"], primary["verdict"])

    def test_no_flags_with_and_without_launch_checks(self):
        self.assertEqual(
            verdict.main_verdict([], launch_checks_ran=True),
            "No red flags found by these checks; that isn't the same as safe.",
        )
        self.assertEqual(
            verdict.main_verdict([], launch_checks_ran=False),
            "No red flags found by these checks, but the launch checks didn't run; this says little.",
        )

    def test_each_flag_gets_a_stable_code(self):
        flags = [
            "Liquidity pulled: Wallet 0x1111111111111111111111111111111111111111 removed 8.0 WETH from pool 0x2222222222222222222222222222222222222222, 11 min after the first pool opened; the pool has 0.00 WETH left. Last removal: tx 0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "Top 10 people (pools, burns, contracts excluded) hold 41.0%.",
            "Unmapped new flag text from another module.",
        ]
        got = verdict.flag_codes(flags)
        self.assertEqual([x["code"] for x in got], ["LP_PULLED", "TOP10_PEOPLE", "FLAG_OTHER"])
        self.assertEqual([x["text"] for x in got], flags)

    def test_real_money_flags_get_codes(self):
        got = verdict.flag_codes([
            "The pool is mostly this coin's own tokens; real money in it is about $5,417.",
            "FDV is $1,000,000 while real money in its pools is $5,417 (185x); that gap is far larger than this liquidity can support.",
        ])
        self.assertEqual([x["code"] for x in got], ["COIN_SIDE_POOL", "FAKE_MARKET_CAP"])

    def test_new_funder_risks_get_stable_codes_and_can_lead(self):
        flags = [
            "The creator's funder also funded 8 of 12 first-window buyers (self-seeding: the launch crowd was paid by the creator's side).",
            "Serial launcher: the creator's funding source also funded the creators of 4 other tokens in 30 d (3 in 7 d), e.g. ONE, TWO, THREE",
            "One busy wallet (0x" + "ab" * 20 + ") funded 9 of 12 first-window buyers (75.0%); it could be an exchange, faucet or bot hub, or one operator.",
        ]
        self.assertEqual([x["code"] for x in verdict.flag_codes(flags)],
                         ["SELF_SEED", "SERIAL_NET", "BUSY_CLUSTER"])
        for flag, code in zip(flags, ("SELF_SEED", "SERIAL_NET", "BUSY_CLUSTER")):
            with self.subTest(code=code):
                self.assertEqual(verdict.primary_flag([flag])["code"], code)

    def test_self_seed_stays_the_main_risk_when_bundle_was_found_first(self):
        bundle = "Likely bundle: 6 wallets bought 43.0% of supply within 4 s of trading opening."
        self_seed = (
            "The creator's funder also funded 8 of 12 first-window buyers "
            "(self-seeding: the launch crowd was paid by the creator's side)."
        )
        self.assertEqual(verdict.primary_flag([bundle, self_seed])["code"], "SELF_SEED")

    def test_creator_pull_stays_ahead_of_serial_launcher(self):
        serial_flag = ("Serial launcher: the creator's funding source also funded the creators of 4 other tokens "
                       "in 30 d (3 in 7 d), e.g. ONE, TWO, THREE")
        liquidity = (f"Liquidity pulled: The creator 0x{'a' * 40} removed 95.0% of pool 0x{'e' * 64}'s peak "
                     "liquidity, 3 min after liquidity was first added to that pool. Last removal: tx 0x01")
        got = verdict.main_verdict([liquidity, serial_flag])
        self.assertIn("creator pulled 95% of the pool's liquidity", got)

    def test_honeypot_and_bundle_stay_ahead_of_serial(self):
        serial_flag = ("Serial launcher: a funding source sent funds to wallets that deployed 4 token contracts "
                       "in 30 d (3 in 7 d), e.g. ONE, TWO, THREE")
        honeypot = "Selling reverts in simulation; this token may be a honeypot."
        bundle = "Likely bundle: 6 wallets bought 43.0% of supply within 4 s of trading opening, funded together."
        self.assertEqual(verdict.primary_flag([serial_flag, honeypot])["code"], "HONEYPOT_OR_SELL_BLOCKED")
        self.assertEqual(verdict.primary_flag([serial_flag, bundle])["code"], "BUNDLE")
        self.assertEqual(verdict.primary_flag([serial_flag])["severity"], 3)

    def test_fee_return_is_severity_three_after_bundle_and_serial(self):
        creator_fees = (
            "The creator sent 66.7 HYPE to its funding wallets after claiming 30 HYPE in fees "
            "(60 HYPE to 0x" + "ab" * 20 + ", 6.7 HYPE to 0x" + "cd" * 20 + ")."
        )
        serial = "Serial launcher: a funding source sent funds to wallets that deployed 4 token contracts in 30 d (3 in 7 d)"
        bundle = "Likely bundle: 6 wallets bought 43.0% of supply within 4 s of trading opening."
        self.assertEqual(verdict.primary_flag([creator_fees])["code"], "CREATOR_FEES_TO_FUNDERS")
        self.assertEqual(verdict.primary_flag([creator_fees])["severity"], 3)
        self.assertEqual(verdict.primary_flag([creator_fees, serial])["code"], "SERIAL_NET")
        self.assertEqual(verdict.primary_flag([creator_fees, bundle])["code"], "BUNDLE")

    def test_cluster_matched_serial_verdict_does_not_call_it_creator_funding(self):
        serial_flag = (
            "Serial launcher: the wallet that funded 4 early buyers also funded the creators of "
            "4 other tokens in 30 d (3 in 7 d), e.g. ONE, TWO, THREE"
        )
        got = verdict.main_verdict([serial_flag])
        self.assertIn("a launch funding source is linked", got)
        self.assertNotIn("creator's funding source", got)

    def test_half_unresolved_funders_is_incomplete_not_clean(self):
        got = verdict.main_verdict([], launch_checks_ran=True, unresolved_funder_share=0.5)
        self.assertIn("at least half of early-buyer funders couldn't be traced", got)
        self.assertNotIn("No red flags found", got)

    def test_incomplete_serial_check_does_not_replace_clean_headline(self):
        got = verdict.main_verdict([], launch_checks_ran=True, serial_complete=False)
        self.assertEqual(got, "No red flags found by these checks; that isn't the same as safe.")

    def test_unresolved_funder_headline_survives_incomplete_serial_check(self):
        got = verdict.main_verdict(
            [], launch_checks_ran=True, unresolved_funder_share=0.6, serial_complete=False
        )
        self.assertIn("at least half of early-buyer funders couldn't be traced", got)

    def test_no_early_buyers_is_not_clean(self):
        got = verdict.main_verdict([], launch_checks_ran=True, unresolved_funder_share=None)
        self.assertIn("funder-cluster check", got.lower())
        self.assertNotIn("No red flags found", got)


class CreatorPullLeads(unittest.TestCase):
    CLUSTER = "Likely bundle: 6 wallets bought 43.0% of supply within 4 s of trading opening, funded together."

    def note(self, pct):
        return (f"The creator 0x{'c' * 40} removed {pct:.1%} of pool 0x{'e' * 64}'s peak liquidity positions 26.0h after "
                "liquidity was first added to that pool, but the pool still shows $2,400 of liquidity (likely held by its "
                "hook). Check where the liquidity sits.")

    def test_a_creator_full_pull_note_leads_ahead_of_a_cluster_share(self):
        got = verdict.main_verdict([self.CLUSTER], notes=[self.note(1.0)])
        self.assertTrue(got.startswith(
            "Main risk: the creator removed 100% of its liquidity position 26.0h after that pool opened; the pool still shows $2,400 "
            "(launch-check: likely held by its hook). Next: a group of wallets took a large share at launch"), got)

    def test_a_creator_pull_flag_is_worded_plainly(self):
        flag = (f"Liquidity pulled: The creator 0x{'c' * 40} removed 95.0% of pool 0x{'e' * 64}'s peak liquidity, 3 min after "
                "liquidity was first added to that pool. Last removal: tx 0x01")
        self.assertEqual(verdict.main_verdict([flag]), "Main risk: the creator pulled 95% of the pool's liquidity 3 min after that pool opened.")

    def test_cluster_only_and_a_half_pull_keep_the_old_verdict(self):
        old = verdict.primary_flag([self.CLUSTER])["verdict"]
        self.assertEqual(verdict.main_verdict([self.CLUSTER]), old)
        self.assertEqual(verdict.main_verdict([self.CLUSTER], notes=[self.note(0.5)]), old)


if __name__ == "__main__":
    unittest.main()
