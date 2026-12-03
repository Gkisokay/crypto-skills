import sys
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import dump_explainer as de  # noqa: E402
import launch_check as cc  # noqa: E402
import verdict  # noqa: E402


def addr(n):
    return "0x" + f"{n:040x}"


def transfer(frm, to, amount, tx="0x01", block=100, index=0):
    return {
        "topics": [cc.TRANSFER, "0x" + "0" * 24 + frm[2:], "0x" + "0" * 24 + to[2:]],
        "data": hex(amount),
        "transactionHash": tx,
        "blockNumber": hex(block),
        "logIndex": hex(index),
    }


class DropDetection(unittest.TestCase):
    def test_threshold_is_inclusive_and_below_threshold_is_ignored(self):
        self.assertIsNone(de.largest_drop([(1, 100), (2, 71)]))
        drop = de.largest_drop([(1, 100), (2, 70)])
        self.assertAlmostEqual(drop["drop_share"], 0.30)
        self.assertEqual((drop["peak_ts"], drop["trough_ts"]), (1, 2))

    def test_largest_of_several_drops_is_selected(self):
        drop = de.largest_drop([
            (1, 100), (2, 60), (3, 90), (4, 72), (5, 120), (6, 42),
        ])
        self.assertEqual((drop["peak_ts"], drop["trough_ts"]), (5, 6))
        self.assertAlmostEqual(drop["drop_share"], 0.65)


class SellerReading(unittest.TestCase):
    def test_sellers_are_aggregated_from_direct_and_router_swaps(self):
        pool, router = addr(90), addr(91)
        direct, routed = addr(1), addr(2)
        logs = [
            transfer(direct, pool, 30, "0xa", index=0),
            transfer(direct, pool, 20, "0xb", index=0),
            transfer(routed, router, 40, "0xc", index=0),
            transfer(router, pool, 38, "0xc", index=1),
            transfer(addr(3), pool, 99, "0xd", index=0),
        ]
        sellers = de.aggregate_sellers(
            logs, {pool}, {router}, swap_transactions={"0xa", "0xb", "0xc"}, unit=1,
        )
        self.assertEqual(sellers, {direct: 50.0, routed: 40.0})

    def test_volume_classes_use_specific_wallet_sets_before_generic_early_buyers(self):
        creator, network, funded, early, other = [addr(i) for i in range(1, 6)]
        report = {
            "creator": creator,
            "creator_funding": {"funder": network},
            "creator_network": {"related_contracts": []},
            "launch": {
                "early_buyer_wallets": [funded, early],
                "funding_details": {},
            },
            "clusters": [{"funder": addr(20), "wallets": [funded]}],
        }
        classes = de.classify_sellers(
            {creator: 20, network: 10, funded: 30, early: 15, other: 25}, report,
        )
        self.assertEqual(classes["creator_network"]["sold"], 30)
        self.assertEqual(classes["funded_clusters"]["sold"], 30)
        self.assertEqual(classes["early_buyers"]["sold"], 15)
        self.assertEqual(classes["other"]["sold"], 25)
        self.assertEqual(classes["funded_clusters"]["seller_count"], 1)


class Concentration(unittest.TestCase):
    def test_labels_change_at_the_exact_thresholds(self):
        self.assertEqual(de.concentration({addr(1): 50, addr(2): 50})["label"], "one seller")
        few = {addr(1): 49, addr(2): 10, addr(3): 8, addr(4): 7, addr(5): 6, addr(6): 20}
        self.assertEqual(de.concentration(few)["label"], "a few")
        many = {
            addr(1): 30, addr(2): 12, addr(3): 12, addr(4): 12,
            addr(5): 12, addr(6): 11, addr(7): 11,
        }
        self.assertEqual(de.concentration(many)["label"], "many sellers")


class LiquidityAndFlagging(unittest.TestCase):
    def test_liquidity_remover_is_attributed_to_creator_network(self):
        creator, other = addr(1), addr(2)
        events = de.attribute_liquidity_removals([
            {"remover": creator, "size": 12.5, "unit": "TOKEN"},
            {"remover": other, "size": 3.0, "unit": "TOKEN"},
        ], {creator})
        self.assertTrue(events[0]["creator_network"])
        self.assertFalse(events[1]["creator_network"])

    def test_insider_flag_is_added_only_at_half_of_gross_sold_volume(self):
        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 50, addr(2): 50},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyer_wallets": []}, "clusters": [],
            },
            [],
        )
        self.assertEqual(result["flag"].split(":", 1)[0], "Dump by insiders")
        self.assertEqual(verdict.flag_codes([result["flag"]])[0]["code"], "DUMP_BY_INSIDERS")
        self.assertEqual(verdict.primary_flag([result["flag"]])["severity"], 3)

        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 49, addr(2): 51},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyer_wallets": []}, "clusters": [],
            },
            [],
        )
        self.assertIsNone(result["flag"])


class BoundsAndCards(unittest.TestCase):
    def report(self):
        return {
            "chain": "base", "market": {"main_pool": addr(90), "pairs_any": [addr(90)]},
            "creator": addr(1), "creator_funding": {}, "creator_network": {},
            "launch": {"early_buyer_wallets": []}, "clusters": [], "extra_flags": [],
        }

    def test_deadline_and_call_cap_each_become_one_couldnt_check_note(self):
        class Rpc:
            batch_size = 20

        for name, clock, cap in (
            ("deadline", mock.Mock(side_effect=[0, de.DUMP_SECONDS + 1, de.DUMP_SECONDS + 1]), 10),
            ("call cap", lambda: 0, 0),
        ):
            with self.subTest(name=name), mock.patch.object(de, "DUMP_CALL_CAP", cap), \
                    mock.patch.object(cc, "http_json", side_effect=AssertionError("network called")):
                report = self.report()
                de.add_evm_dump_explainer(cc, Rpc(), report, addr(99), 200, 1, clock=clock)
                self.assertEqual(len(report["dump_explainer"]["cant_check"]), 1)
                self.assertTrue(report["dump_explainer"]["cant_check"][0].startswith(
                    "couldn't check dump sellers:"
                ))
                self.assertEqual(de.card_lines(report), [])

    def test_solana_fallback_is_honest_and_has_no_clean_card(self):
        report = {"chain": "solana"}
        de.add_solana_dump_explainer(report)
        self.assertEqual(
            report["dump_explainer"]["cant_check"],
            ["couldn't check on Solana: dump sellers"],
        )
        self.assertEqual(de.card_lines(report), [])

    def test_no_drop_is_exactly_one_line(self):
        report = {"dump_explainer": {"status": "no_drop", "cant_check": []}}
        self.assertEqual(
            de.card_lines(report),
            ["Dump explained: no drop of 30%+ in the last 7 days"],
        )

    def test_no_drop_stage_stops_before_log_reads(self):
        class Rpc:
            batch_size = 20

            def __init__(self):
                self.methods = []

            def call(self, method, params, deadline=None, retry_hook=None):
                self.methods.append(method)
                if method != "eth_getBlockByNumber":
                    raise AssertionError((method, params))
                block = int(params[0], 16)
                return {"timestamp": hex(10_000 + block * 10)}

        rpc = Rpc()
        report = self.report()
        candles = {"data": {"attributes": {"ohlcv_list": [
            [11_000, 100, 100, 90, 95, 1],
            [12_000, 95, 98, 80, 85, 1],
        ]}}}
        with mock.patch.object(cc, "http_json", return_value=candles):
            de.add_evm_dump_explainer(cc, rpc, report, addr(99), 200, 1, clock=lambda: 0)
        self.assertEqual(report["dump_explainer"]["status"], "no_drop")
        self.assertEqual(rpc.methods, ["eth_getBlockByNumber", "eth_getBlockByNumber"])
        self.assertEqual(len(de.card_lines(report)), 1)

    def test_explained_card_is_one_short_block(self):
        report = {
            "dump_explainer": de.explain_from_data(
                {"drop_share": 0.62, "peak_ts": 1000, "trough_ts": 2000},
                {**{addr(1): 4}, **{addr(i): 8 for i in range(2, 14)}},
                {
                    "creator": addr(99), "creator_funding": {}, "creator_network": {},
                    "launch": {"early_buyer_wallets": [addr(1)]}, "clusters": [],
                },
                [],
            )
        }
        lines = de.card_lines(report)
        self.assertEqual(len(lines), 1)
        self.assertIn("13 sellers; early buyers 4% of sold", lines[0])
        self.assertIn("many sellers; no liquidity removed", lines[0])


if __name__ == "__main__":
    unittest.main()
