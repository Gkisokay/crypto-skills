import sys
import http.client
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

    def test_same_candle_uses_close_instead_of_an_unordered_low(self):
        drop = de.largest_drop([
            {"timestamp": 1, "high": 100, "low": 40, "close": 95,
             "peak_timestamp": 1, "trough_timestamp": 3599},
            {"timestamp": 3600, "high": 96, "low": 60, "close": 65,
             "peak_timestamp": 3600, "trough_timestamp": 7199},
        ])
        self.assertEqual((drop["peak_ts"], drop["trough_ts"]), (1, 7199))
        self.assertEqual(drop["trough_price"], 60)


class PriceHistory(unittest.TestCase):
    def test_geckoterminal_requests_the_coin_and_charges_retries(self):
        token = addr(99)
        seen = {}

        class Budget:
            deadline = 10

            def __init__(self):
                self.calls = self.retries = 0

            def _take(self, count, retry=False):
                self.calls += count
                self.retries += count if retry else 0

            def _retry(self, count):
                self._take(count, retry=True)

        class Cc:
            CHAINS = {"base": {"gt": "base"}}

            @staticmethod
            def http_json(url, deadline=None, retry_hook=None):
                seen.update(url=url, deadline=deadline, retry_hook=retry_hook)
                retry_hook(1)
                return {"data": {"attributes": {"ohlcv_list": []}}}

        budget = Budget()
        de._load_price_history(
            Cc, budget, {"chain": "base", "market": {"main_pool": addr(90)}}, token, 20_000,
        )
        self.assertIn("&token=" + token, seen["url"])
        self.assertEqual((budget.calls, budget.retries), (2, 1))

    def test_v2_v3_and_v4_state_decoding_respects_coin_order(self):
        reserve_data = "0x" + f"{100:064x}{25:064x}{0:064x}"
        v2_token0 = de._decode_pool_sample("v2", reserve_data, True, 1)
        v2_token1 = de._decode_pool_sample("v2", reserve_data, False, 1)
        self.assertEqual((v2_token0["price"], v2_token1["price"]), (0.25, 4.0))
        self.assertEqual((v2_token0["coin_reserve"], v2_token1["coin_reserve"]), (100, 25))

        sqrt = 2 * 2**96
        slot0 = "0x" + f"{sqrt:064x}" + "0" * (64 * 6)
        self.assertEqual(de._decode_pool_sample("v3", slot0, True, 1)["price"], 4.0)
        self.assertEqual(de._decode_pool_sample("v3", slot0, False, 1)["price"], 0.25)

        packed = (123 << 160) | sqrt
        state = "0x" + f"{packed:064x}"
        self.assertEqual(de._decode_pool_sample("v4", state, False, 1)["price"], 0.25)

    def test_onchain_history_batches_hourly_state_reads_without_event_logs(self):
        token, pool = addr(99), addr(90)

        class Budget:
            def __init__(self):
                self.calls = 0
                self.state = {"calls": 0}

            def logs(self, *args, **kwargs):
                raise AssertionError("event logs must not be used for price history")

            def batch(self, calls):
                self.calls += len(calls)
                self.state["calls"] += len(calls)
                out = []
                for method, params in calls:
                    if method == "eth_getBlockByNumber":
                        block = int(params[0], 16)
                        out.append({"timestamp": hex(1_000_000 - (1_000 - block) * 3600)})
                    elif params[0]["data"] == "0x0902f1ac":
                        block = int(params[1], 16)
                        quote = 50 if block >= 950 else 100
                        out.append("0x" + f"{100:064x}{quote:064x}{0:064x}")
                    elif params[0]["data"] == "0x3850c7bd":
                        out.append(None)
                    elif params[0]["data"] == "0x0dfe1681":
                        out.append("0x" + "0" * 24 + token[2:])
                    else:
                        raise AssertionError((method, params))
                return out

        budget = Budget()
        points = de._load_onchain_price_history(
            cc, budget,
            {"chain": "elysium", "market": {"main_pool": pool, "pairs": [pool]}},
            token, 1_000, 1_000_000, 3600, 1,
        )
        self.assertEqual(len(points), 168)
        self.assertLessEqual(budget.calls, 510)
        self.assertEqual(points[-1]["price"], 0.5)

    def test_v4_uses_extsload_and_native_currency_order_from_current_price(self):
        token, pool, manager = addr(1), "0x" + "ab" * 32, addr(90)
        sqrt = 2 * 2**96

        class Budget:
            state = {"calls": 0}

            def __init__(self):
                self.calldata = []

            def batch(self, calls):
                self.state["calls"] += len(calls)
                out = []
                for method, params in calls:
                    if method == "eth_getBlockByNumber":
                        block = int(params[0], 16)
                        out.append({"timestamp": hex(1_000_000 - (1_000 - block) * 3600)})
                    elif params[0]["data"] == "0x313ce567":
                        out.append(hex(18))
                    else:
                        self.calldata.append(params[0]["data"])
                        out.append("0x" + f"{sqrt:064x}")
                return out

        budget = Budget()
        old = cc.V4_POOL_MANAGERS.get("elysium")
        cc.V4_POOL_MANAGERS["elysium"] = manager
        try:
            points = de._load_onchain_price_history(
                cc, budget,
                {"chain": "elysium", "market": {
                    "main_pool": pool, "pairs_any": [pool],
                    "pair_quote_tokens": {pool: addr(2)}, "pair_price_native": {pool: 2.5e11},
                }},
                token, 1_000, 1_000_000, 3600, 10**6,
            )
        finally:
            cc.V4_POOL_MANAGERS["elysium"] = old
        self.assertTrue(all(data.startswith("0x1e2eaeaf") for data in budget.calldata))
        self.assertEqual(points[-1]["price"], 0.25)

    def test_geckoterminal_http_failure_falls_back_to_onchain_and_names_source(self):
        drop = {"drop_share": 0.31, "peak_ts": 1, "trough_ts": 2}
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 100
        with mock.patch.object(de, "_block_timestamp", side_effect=[10_000, 9_000]), \
                mock.patch.object(de, "_load_price_history", side_effect=http.client.HTTPException("bad")), \
                mock.patch.object(de, "_load_onchain_price_history", return_value=[(1, 100), (2, 69)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_block_at", side_effect=[1, 2]), \
                mock.patch.object(de, "_estimated_scan_calls", return_value=101):
            result = de._run_evm(cc, {"chain": "base", "market": {}}, addr(99), 200, 10, budget)
        self.assertEqual(result["price_source"], "on-chain hourly samples")
        self.assertEqual(
            result["cant_check"],
            ["couldn't check dump sellers: drop window too long to scan on this RPC (~101 calls)"],
        )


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

    def test_transactions_that_add_liquidity_are_not_sellers(self):
        pool = addr(90)
        seller = addr(1)
        sellers = de.aggregate_sellers(
            [transfer(seller, pool, 30, "0xa"), transfer(seller, pool, 20, "0xb")],
            {pool}, set(), {"0xa", "0xb"}, 1, excluded_transactions={"0xb"},
        )
        self.assertEqual(sellers, {seller: 30.0})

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

    def test_token_tax_and_busy_clusters_are_separate_and_upstream_exclusions_apply(self):
        creator, funder, busy_wallet, token = addr(1), addr(2), addr(3), addr(99)
        report = {
            "address": token, "creator": creator,
            "creator_funding": {"funder": funder}, "creator_network": {},
            "launch": {"early_buyers": 1, "early_buyer_wallets": [busy_wallet], "funding_details": {}},
            "clusters": [{"funder": funder, "wallets": [busy_wallet], "busy": True}],
        }
        classes = de.classify_sellers(
            {funder: 10, busy_wallet: 20, token: 30}, report, excluded_upstream={funder},
        )
        self.assertEqual(classes["creator_network"]["sold"], 0)
        self.assertEqual(classes["busy_clusters"]["sold"], 20)
        self.assertEqual(classes["token_contract_tax"]["sold"], 30)
        self.assertEqual(classes["other"]["sold"], 10)

    def test_busy_and_known_infrastructure_upstream_funders_are_excluded_automatically(self):
        busy, infra = addr(2), addr(3)
        report = {
            "chain": "base", "creator_funding": {"funder": busy, "funder_of_funder": infra},
            "creator_network": {"sends": []},
        }
        budget = mock.Mock()
        budget.batch.return_value = [hex(cc.BUSY_NONCE)]
        old = cc.KNOWN_INFRA["base"]
        cc.KNOWN_INFRA["base"] = {infra: "bridge"}
        try:
            self.assertEqual(de._excluded_upstream(cc, budget, report), {busy, infra})
        finally:
            cc.KNOWN_INFRA["base"] = old
        budget.batch.assert_called_once_with([("eth_getTransactionCount", [busy, "latest"])])

    def test_pool_liquidity_add_transactions_are_found_for_seller_exclusion(self):
        pool = addr(90)
        tx = "0xadd"
        log = {"topics": [cc.MINT_V2], "transactionHash": tx}
        budget = mock.Mock()
        budget.logs.return_value = ([log], True)
        self.assertEqual(de._liquidity_add_transactions(cc, budget, {pool}, 1, 2), {tx})
        budget.logs.assert_called_once_with(
            {"address": [pool], "topics": [[cc.MINT_V2, cc.MINT_V3]]},
            1, 2, cap=de.DUMP_LOG_CAP,
        )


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

    def test_insider_flag_needs_three_insider_sellers_half_the_volume_and_meaningful_sales(self):
        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 20, addr(2): 20, addr(3): 20, addr(4): 40},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyers": 2, "early_buyer_wallets": [addr(2), addr(3)]}, "clusters": [],
            },
            [], coin_reserve_at_peak=300,
        )
        self.assertEqual(result["flag"].split(":", 1)[0], "Dump by insiders")
        self.assertEqual(verdict.flag_codes([result["flag"]])[0]["code"], "DUMP_BY_INSIDERS")
        self.assertEqual(verdict.primary_flag([result["flag"]])["severity"], 3)

        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 49, addr(2): 51},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": [],
            },
            [], coin_reserve_at_peak=100,
        )
        self.assertIsNone(result["flag"])
        self.assertIn("too few sells seen to attribute the drop", result["notes"])

        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 5, addr(2): 5, addr(3): 5},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyers": 2, "early_buyer_wallets": [addr(2), addr(3)]},
                "clusters": [],
            },
            [], coin_reserve_at_peak=100,
        )
        self.assertIsNone(result["flag"])
        self.assertIn("too few sells seen to attribute the drop", result["notes"])

    def test_zero_sellers_on_a_drop_is_not_a_clean_explanation(self):
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000}, {},
            {"creator_network": {}, "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["cant_check"], ["couldn't check dump sellers: no sells seen in the listed pools"])

    def test_unrun_or_capped_attribution_classes_are_not_zero_percent(self):
        report = {"creator_network": {"capped": True}, "launch": {"early_buyers": None}}
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000}, {addr(8): 10}, report, [],
            coin_reserve_at_peak=20,
        )
        for name in ("creator_network", "early_buyers", "funded_clusters"):
            self.assertFalse(result["classes"][name]["checked"])
        self.assertTrue(any("couldn't check dump seller classes" in note for note in result["cant_check"]))
        report["dump_explainer"] = result
        line = de.card_lines(report)[0]
        self.assertIn("early buyers not checked", line)
        self.assertIn("creator network not checked", line)
        self.assertNotIn("early buyers 0%", line)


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
            ["couldn't check dump sellers: Solana not supported yet"],
        )
        self.assertEqual(de.card_lines(report), [])

    def test_no_drop_is_exactly_one_line(self):
        report = {"dump_explainer": {
            "status": "no_drop", "cant_check": [], "price_source": "GeckoTerminal hourly",
        }}
        self.assertEqual(
            de.card_lines(report),
            ["Dump explained: no drop of 30%+ in the last 7 days (price source: GeckoTerminal hourly)"],
        )

    def test_scan_preflight_counts_all_seller_and_lp_log_ranges(self):
        report = {"chain": "hyperevm", "market": {"pairs": [addr(90)], "pairs_any": [addr(90)]}}
        self.assertEqual(de._estimated_scan_calls(cc, report, 1, 2_500), 12)

    def test_scan_preflight_returns_one_note_without_reading_logs(self):
        budget = mock.Mock()
        budget.state = {"calls": 90}
        budget.call_cap = 100
        with mock.patch.object(de, "_block_timestamp", side_effect=[10_000, 9_000]), \
                mock.patch.object(de, "_load_price_history", return_value=[(1, 100), (2, 60)]), \
                mock.patch.object(de, "_block_at", side_effect=[1, 2_500]), \
                mock.patch.object(de, "_estimated_scan_calls", return_value=12):
            result = de._run_evm(cc, self.report(), addr(99), 200, 1, budget)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(len(result["cant_check"]), 1)
        budget.logs.assert_not_called()

    def test_outer_boundary_catches_non_network_runtime_failures(self):
        class Rpc:
            batch_size = 20

        for error in (http.client.HTTPException("bad reply"), ArithmeticError("bad math"), IndexError("bad row")):
            with self.subTest(error=type(error).__name__), mock.patch.object(de, "_run_evm", side_effect=error):
                report = self.report()
                de.add_evm_dump_explainer(cc, Rpc(), report, addr(99), 200, 1, clock=lambda: 0)
                self.assertEqual(len(report["dump_explainer"]["cant_check"]), 1)

    def test_thin_data_note_is_added_to_the_report(self):
        class Rpc:
            batch_size = 20

        result = {
            "status": "explained", "cant_check": [], "flag": None,
            "notes": ["too few sells seen to attribute the drop"],
        }
        report = self.report()
        report["notes"] = []
        with mock.patch.object(de, "_run_evm", return_value=result):
            de.add_evm_dump_explainer(cc, Rpc(), report, addr(99), 200, 1, clock=lambda: 0)
        self.assertIn("too few sells seen to attribute the drop", report["notes"])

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
                    "launch": {"early_buyers": 1, "early_buyer_wallets": [addr(1)]}, "clusters": [],
                },
                [], coin_reserve_at_peak=100,
            )
        }
        lines = de.card_lines(report)
        self.assertEqual(len(lines), 1)
        self.assertIn("13 sellers; early buyers 4% of sold", lines[0])
        self.assertIn("many sellers; no liquidity removed", lines[0])

    def test_explained_card_names_source_and_non_other_special_classes(self):
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            {addr(3): 20, addr(99): 30, addr(8): 50},
            {
                "address": addr(99), "creator_network": {},
                "launch": {"early_buyers": 1, "early_buyer_wallets": [addr(3)]},
                "clusters": [{"wallets": [addr(3)], "busy": True}],
            }, [], coin_reserve_at_peak=100,
        )
        result["price_source"] = "GeckoTerminal hourly"
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("busy clusters 20%", line)
        self.assertIn("token contract (tax) 30%", line)
        self.assertIn("price source: GeckoTerminal hourly", line)


if __name__ == "__main__":
    unittest.main()
