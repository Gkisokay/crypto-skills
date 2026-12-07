import collections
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


def word(value):
    return f"{value & (2**256 - 1):064x}"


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
                        if block == 833:
                            out.append("0x")
                        elif block == 834:
                            out.append("0x" + "0" * (64 * 3))
                        else:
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
        self.assertEqual(len(points), 166)
        self.assertLessEqual(budget.calls, 510)
        self.assertEqual(points[-1]["price"], 0.5)

    def test_v4_mixed_decimals_currency1_order_uses_coin_unit_over_quote_unit(self):
        token, pool = addr(1), "0x" + "ab" * 32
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
        points = de._load_onchain_price_history(
            cc, budget,
            {"chain": "elysium", "market": {
                "main_pool": pool, "pairs_any": [pool],
                "pair_quote_tokens": {pool: addr(2)}, "pair_price_native": {pool: 2.5e-10},
            }},
            token, 1_000, 1_000_000, 3600, 10**9,
        )
        self.assertTrue(all(data.startswith("0x1e2eaeaf") for data in budget.calldata))
        self.assertEqual(points[-1]["price"], 0.25)

    def test_v4_native_quote_skips_empty_samples_and_never_calls_zero_decimals(self):
        import contract_traps

        token, pool = addr(99), "0x" + "cd" * 32
        sqrt = 2 * 2**96

        class Budget:
            state = {"calls": 0}

            def __init__(self):
                self.decimals_calls = 0

            def batch(self, calls):
                self.state["calls"] += len(calls)
                out = []
                for method, params in calls:
                    if method == "eth_getBlockByNumber":
                        block = int(params[0], 16)
                        out.append({"timestamp": hex(1_000_000 - (1_000 - block) * 3600)})
                    elif params[0]["data"] == "0x313ce567":
                        self.decimals_calls += 1
                        out.append("0x")
                    else:
                        block = int(params[1], 16)
                        out.append("0x" if block == 833 else
                                   "0x" + f"{0 if block == 834 else sqrt:064x}")
                return out

        budget = Budget()
        points = de._load_onchain_price_history(
            cc, budget,
            {"chain": "base", "market": {
                "main_pool": pool, "pairs_any": [pool],
                "pair_quote_tokens": {pool: contract_traps.WRAPPED_BY_CHAIN["base"]},
            }},
            token, 1_000, 1_000_000, 3600, 10**9,
        )
        self.assertEqual(len(points), 166)
        self.assertEqual(points[-1]["price"], 0.25)
        self.assertEqual(budget.decimals_calls, 0)

    def test_v4_ambiguous_coin_side_without_listed_price_is_not_guessed(self):
        token, pool = addr(1), "0x" + "ef" * 32
        budget = mock.Mock()
        budget.state = {"calls": 0}
        with mock.patch.object(de, "_hourly_blocks", return_value=[(1, 1)]):
            budget.batch.return_value = ["0x" + f"{2**96:064x}"]
            with self.assertRaisesRegex(RuntimeError, "coin side"):
                de._load_onchain_price_history(
                    cc, budget,
                    {"chain": "base", "market": {
                        "main_pool": pool, "pairs_any": [pool],
                        "pair_quote_tokens": {pool: token},
                    }},
                    token, 1, 1, 1, 10**9,
                )

    def test_v4_empty_quote_decimals_is_reported_without_hex_parse_failure(self):
        token, pool = addr(1), "0x" + "ac" * 32
        sqrt = 2 * 2**96
        budget = mock.Mock()
        budget.state = {"calls": 0}
        with mock.patch.object(de, "_hourly_blocks", return_value=[(1, 1)]):
            budget.batch.side_effect = [["0x" + f"{sqrt:064x}"], ["0x"]]
            with self.assertRaisesRegex(RuntimeError, "quote-token decimals"):
                de._load_onchain_price_history(
                    cc, budget,
                    {"chain": "base", "market": {
                        "main_pool": pool, "pairs_any": [pool],
                        "pair_quote_tokens": {pool: addr(2)},
                        "pair_price_native": {pool: 1.0},
                    }},
                    token, 1, 1, 1, 10**9,
                )

    def test_v4_fallback_rejects_unverified_manager_layout(self):
        with self.assertRaisesRegex(RuntimeError, "layout"):
            de._load_onchain_price_history(
                cc, mock.Mock(),
                {"chain": "robinhood", "market": {"main_pool": "0x" + "ab" * 32}},
                addr(1), 1, 1, 1, 1,
            )

    def test_v4_fallback_rejects_an_unverified_manager_on_an_allowed_chain(self):
        manager = cc.V4_POOL_MANAGERS["elysium"]
        cc.V4_POOL_MANAGERS["elysium"] = addr(90)
        try:
            with self.assertRaisesRegex(RuntimeError, "layout"):
                de._load_onchain_price_history(
                    cc, mock.Mock(),
                    {"chain": "elysium", "market": {"main_pool": "0x" + "ab" * 32}},
                    addr(1), 1, 1, 1, 1,
                )
        finally:
            cc.V4_POOL_MANAGERS["elysium"] = manager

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
            ["couldn't check dump sellers: drop window too long to scan on this RPC (~141 calls)"],
        )

    def test_onchain_drop_blocks_are_reused_without_timestamp_search(self):
        history = [
            {"timestamp": 1, "high": 100, "low": 100, "close": 100, "block": 10},
            {"timestamp": 3601, "high": 60, "low": 60, "close": 60, "block": 20},
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 100
        budget.rpc.chunk = 100
        budget.logs.return_value = ([], True)
        with mock.patch.object(de, "_block_timestamp", side_effect=[10_000, 9_000]), \
                mock.patch.object(de, "_load_price_history", side_effect=RuntimeError("offline")), \
                mock.patch.object(de, "_load_onchain_price_history", return_value=history), \
                mock.patch.object(de, "_block_at", side_effect=AssertionError("searched by time")), \
                mock.patch.object(de, "_estimated_scan_calls", return_value=1), \
                mock.patch.object(de, "_swap_transactions", return_value=(set(), set(), set(), None)), \
                mock.patch.object(de, "_liquidity_add_transactions", return_value=set()), \
                mock.patch.object(de, "_liquidity_removals", return_value=([], set())):
            result = de._run_evm(cc, {"chain": "base", "market": {}}, addr(99), 200, 10, budget)
        self.assertEqual(result["drop"]["peak_block"], 10)
        self.assertEqual(result["drop"]["trough_block"], 20)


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
        budget.batch.return_value = [hex(cc.BUSY_NONCE), "0x"]
        old = cc.KNOWN_INFRA["base"]
        cc.KNOWN_INFRA["base"] = {infra: "bridge"}
        try:
            self.assertEqual(de._excluded_upstream(cc, budget, report), {busy, infra})
        finally:
            cc.KNOWN_INFRA["base"] = old
        budget.batch.assert_called_once_with([
            ("eth_getTransactionCount", [busy, "latest"]),
            ("eth_getCode", [busy, "latest"]),
        ])

    def test_capped_creator_stage_still_uses_known_creator_and_safe_funding_hops(self):
        creator, funder, excluded, other = [addr(i) for i in range(1, 5)]
        report = {
            "creator": creator,
            "creator_funding": {"funder": funder, "funder_of_funder": excluded},
            "creator_network": {"capped": True},
        }
        classes = de.classify_sellers(
            {creator: 20, funder: 30, excluded: 10, other: 40},
            report, excluded_upstream={excluded},
        )
        self.assertTrue(classes["creator_network"]["checked"])
        self.assertEqual(classes["creator_network"]["sold"], 50)
        self.assertEqual(classes["other"]["sold"], 50)

    def test_unknown_nonce_and_contract_funding_hops_are_excluded_but_7702_is_an_eoa(self):
        unknown, contract, delegated = addr(10), addr(11), addr(12)

        class Budget:
            def batch(self, calls):
                answers = {
                    ("eth_getTransactionCount", unknown): None,
                    ("eth_getCode", unknown): "0x",
                    ("eth_getTransactionCount", contract): "0x1",
                    ("eth_getCode", contract): "0x6000",
                    ("eth_getTransactionCount", delegated): "0x1",
                    ("eth_getCode", delegated): "0xef0100" + "11" * 20,
                }
                return [answers[(method, params[0])] for method, params in calls]

        for hop, excluded in ((unknown, True), (contract, True), (delegated, False)):
            with self.subTest(hop=hop):
                report = {
                    "chain": "base", "creator_funding": {"funder": hop},
                    "creator_network": {"sends": []},
                }
                self.assertEqual(hop in de._excluded_upstream(cc, Budget(), report), excluded)

    def test_creator_network_contract_hop_is_kept_and_excluded_hop_does_not_grow_funded_class(self):
        contract, excluded, child = addr(20), addr(21), addr(22)

        class Budget:
            def batch(self, calls):
                values = {
                    ("eth_getTransactionCount", contract): "0x1",
                    ("eth_getCode", contract): "0x6000",
                    ("eth_getTransactionCount", excluded): None,
                    ("eth_getCode", excluded): "0x",
                }
                return [values[(method, params[0])] for method, params in calls]

        report = {
            "chain": "base",
            "creator_funding": {"funder": contract, "funder_of_funder": excluded},
            "creator_network": {"sends": [], "related_contracts": [{"address": contract}]},
            "launch": {"funding_details": {child: {"funder": excluded}}},
            "clusters": [],
        }
        excluded_hops = de._excluded_upstream(cc, Budget(), report)
        self.assertEqual(excluded_hops, {excluded})
        classes = de.classify_sellers({contract: 1, excluded: 1, child: 1}, report, excluded_hops)
        self.assertEqual(classes["creator_network"]["sold"], 1)
        self.assertEqual(classes["funded_clusters"]["sold"], 0)
        self.assertEqual(classes["other"]["sold"], 2)

    def test_pool_liquidity_add_transactions_are_found_for_seller_exclusion(self):
        pool = addr(90)
        tx = "0xadd"
        log = {"topics": [cc.MINT_V2], "transactionHash": tx}
        budget = mock.Mock()
        budget.logs.return_value = ([log], True)
        self.assertEqual(de._liquidity_add_transactions(cc, budget, {pool}, 1, 2), {tx})
        budget.logs.assert_called_once_with(
            {"address": [pool], "topics": [[cc.MINT_V2, cc.MINT_V3, "0xd78218c0d304e8893cb3200abe394bbc8d5b7804d9c51f236df9fdcf481d02d3"]]},
            1, 2, cap=de.DUMP_LOG_CAP,
        )

    def test_filtered_log_scans_request_four_times_the_chain_chunk(self):
        pool = addr(90)
        budget = mock.Mock()
        budget.logs.return_value = ([], True)
        de._swap_transactions(
            cc, budget, {"chain": "base", "market": {"pairs": [pool]}}, 1, 2,
            chunk=200_000,
        )
        budget.logs.assert_called_once_with(
            {"address": [pool], "topics": [[cc.POOL_TRADE[1], cc.POOL_TRADE[2], cc.POOL_TRADE[3]]]},
            1, 2, cap=de.DUMP_LOG_CAP, chunk=200_000,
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

    def test_card_includes_the_share_that_supports_the_concentration_label(self):
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 62, addr(2): 38},
            {"creator": addr(9), "creator_network": {},
             "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("one wallet dominates (62% of sold)", line)

        sellers = {addr(1): 25, addr(2): 15, addr(3): 15, addr(4): 15, addr(5): 15, addr(6): 15}
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000}, sellers,
            {"creator": addr(9), "creator_network": {},
             "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("a few wallets dominate (top 5: 85%)", line)


class LiquidityAndFlagging(unittest.TestCase):
    def test_liquidity_remover_is_attributed_to_creator_network(self):
        creator, other = addr(1), addr(2)
        events = de.attribute_liquidity_removals([
            {"remover": creator, "size": 12.5, "unit": "TOKEN"},
            {"remover": other, "size": 3.0, "unit": "TOKEN"},
        ], {creator})
        self.assertTrue(events[0]["creator_network"])
        self.assertFalse(events[1]["creator_network"])

    def test_v2_and_v3_removals_keep_both_human_token_amounts(self):
        token, quote, pool2, pool3 = addr(1), addr(2), addr(90), addr(91)
        burn2 = {
            "address": pool2, "topics": [cc.BURN_V2],
            "data": "0x" + word(1_200_000 * 10**9) + word(94 * 10**18),
            "transactionHash": "tx2", "blockNumber": "0x1", "logIndex": "0x0",
        }
        burn3 = {
            "address": pool3, "topics": [cc.BURN_V3, word(8), word(-10), word(10)],
            "data": "0x" + word(500) + word(7 * 10**9) + word(3 * 10**18),
            "transactionHash": "tx3", "blockNumber": "0x2", "logIndex": "0x0",
        }
        collect3 = {
            "address": pool3, "topics": [cc.COLLECT_V3, word(8), word(-10), word(10)],
            "data": "0x" + word(7) + word(8 * 10**9) + word(4 * 10**18),
            "transactionHash": "tx3", "blockNumber": "0x2", "logIndex": "0x1",
        }

        class Budget:
            def logs(self, *args, **kwargs):
                return [burn2, burn3, collect3], True

            def batch(self, calls):
                answers = []
                for method, params in calls:
                    if method == "eth_getTransactionByHash":
                        answers.append({"from": addr(8)})
                    elif params[0]["data"] == "0x0dfe1681":
                        answers.append("0x" + "0" * 24 + token[2:])
                    elif params[0]["data"] == "0x313ce567":
                        answers.append(hex(18))
                    else:
                        raise AssertionError((method, params))
                return answers

        report = {"symbol": "TOKOS", "market": {
            "pair_quote_tokens": {pool2: quote, pool3: quote},
            "pair_quote_symbols": {pool2: "WHYPE", pool3: "WHYPE"},
        }}
        events, _ = de._liquidity_removals(
            cc, Budget(), report, token, 1, 2, 10**9, {pool2, pool3}, set(), None,
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["amounts"], [
            {"amount": 1_200_000, "symbol": "TOKOS"},
            {"amount": 94, "symbol": "WHYPE"},
        ])
        self.assertEqual(events[1]["amounts"], [
            {"amount": 8, "symbol": "TOKOS"},
            {"amount": 4, "symbol": "WHYPE"},
        ])

    def test_v3_zero_liquidity_burn_plus_collect_is_not_a_creator_removal(self):
        creator, token, quote, pool = addr(8), addr(1), addr(2), addr(91)
        burn = {
            "address": pool, "topics": [cc.BURN_V3, word(8), word(-10), word(10)],
            "data": "0x" + word(0) + word(0) + word(0),
            "transactionHash": "tx", "blockNumber": "0x2", "logIndex": "0x0",
        }
        collect = {
            "address": pool, "topics": [cc.COLLECT_V3, word(8), word(-10), word(10)],
            "data": "0x" + word(7) + word(8 * 10**9) + word(4 * 10**18),
            "transactionHash": "tx", "blockNumber": "0x2", "logIndex": "0x1",
        }

        class Budget:
            def logs(self, *args, **kwargs):
                return [burn, collect], True

            def batch(self, calls):
                answers = []
                for method, params in calls:
                    if method == "eth_getTransactionByHash":
                        answers.append({"from": creator})
                    elif params[0]["data"] == "0x0dfe1681":
                        answers.append("0x" + "0" * 24 + token[2:])
                    elif params[0]["data"] == "0x313ce567":
                        answers.append(hex(18))
                    else:
                        raise AssertionError((method, params))
                return answers

        report = {
            "creator": creator, "symbol": "TOKOS",
            "market": {
                "pair_quote_tokens": {pool: quote},
                "pair_quote_symbols": {pool: "WHYPE"},
            },
        }
        events, _ = de._liquidity_removals(
            cc, Budget(), report, token, 1, 2, 10**9, {pool}, set(), None,
        )
        self.assertEqual(events, [])
        self.assertNotIn("liquidity removed by creator network", de._liquidity_text(events))

    def test_v4_amount_math_uses_sampled_price_and_position_ticks(self):
        amount0, amount1 = de._v4_token_amounts(100, 2**96, -6932, 6932)
        self.assertAlmostEqual(amount0, 29.29, places=2)
        self.assertAlmostEqual(amount1, 29.29, places=2)

    def test_v4_removal_uses_event_ticks_and_sqrt_price_sample(self):
        token = addr(1)
        pool = "0x" + word(90)
        manager = cc.V4_POOL_MANAGERS["elysium"]
        removal = {
            "address": manager, "topics": [cc.MODIFY_V4, pool, word(8)],
            "data": "0x" + word(-6932) + word(6932) + word(-100 * 10**18) + word(0),
            "transactionHash": "tx4", "blockNumber": "0x2", "logIndex": "0x0",
        }

        class Budget:
            def logs(self, *args, **kwargs):
                return [removal], True

            def batch(self, calls):
                answers = []
                for method, params in calls:
                    if method == "eth_getTransactionByHash":
                        answers.append({"from": addr(8)})
                    elif params[0]["data"].startswith("0x1e2eaeaf"):
                        answers.append("0x" + word(2**96))
                    else:
                        raise AssertionError((method, params))
                return answers

        report = {"chain": "elysium", "symbol": "TOKOS", "market": {
            "pair_quote_tokens": {pool: "0x0"},
            "pair_quote_symbols": {pool: "WHYPE"},
        }}
        events, _ = de._liquidity_removals(
            cc, Budget(), report, token, 1, 2, 10**18, set(), {pool}, manager,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual([row["symbol"] for row in events[0]["amounts"]], ["WHYPE", "TOKOS"])
        self.assertAlmostEqual(events[0]["amounts"][0]["amount"], 29.29, places=2)
        self.assertAlmostEqual(events[0]["amounts"][1]["amount"], 29.29, places=2)

    def test_v4_wrapped_quote_removal_reuses_listed_price_to_choose_coin_side(self):
        import contract_traps

        token = addr(1)
        pool = "0x" + word(90)
        manager = cc.V4_POOL_MANAGERS["base"]
        removal = {
            "address": manager, "topics": [cc.MODIFY_V4, pool, word(8)],
            "data": "0x" + word(-20000) + word(20000) + word(-100 * 10**18) + word(0),
            "transactionHash": "tx4", "blockNumber": "0x2", "logIndex": "0x0",
        }

        class Budget:
            def logs(self, *args, **kwargs):
                return [removal], True

            def batch(self, calls):
                answers = []
                for method, params in calls:
                    if method == "eth_getTransactionByHash":
                        answers.append({"from": addr(8)})
                    elif params[0]["data"] == "0x313ce567":
                        answers.append(hex(18))
                    elif params[0]["data"].startswith("0x1e2eaeaf"):
                        answers.append("0x" + word(2 * 2**96))
                    else:
                        raise AssertionError((method, params))
                return answers

        wrapped = contract_traps.WRAPPED_BY_CHAIN["base"]
        report = {"chain": "base", "symbol": "TOKOS", "market": {
            "pair_quote_tokens": {pool: wrapped},
            "pair_quote_symbols": {pool: "WETH"},
            "pair_price_native": {pool: 4.0},
        }}
        events, _ = de._liquidity_removals(
            cc, Budget(), report, token, 1, 2, 10**18, set(), {pool}, manager,
        )
        self.assertEqual([row["symbol"] for row in events[0]["amounts"]], ["TOKOS", "WETH"])

    def test_liquidity_copy_uses_human_amounts_or_omits_unreliable_size(self):
        events = [
            {"size": 10, "amounts": [
                {"amount": 94, "symbol": "WHYPE"},
                {"amount": 1_200_000, "symbol": "TOKOS"},
            ], "creator_network": False},
            {"size": 1, "creator_network": True},
        ]
        text = de._liquidity_text(events)
        self.assertIn("largest took 94 WHYPE + 1.2M TOKOS by another wallet", text)
        self.assertNotIn("liquidity units", text)
        self.assertEqual(
            de._liquidity_text([{"creator_network": False}]),
            "liquidity removed by another wallet",
        )
        self.assertEqual(de._liquidity_text([]), "no liquidity removed in those hours")
        self.assertTrue(de._liquidity_text(events).startswith("2 liquidity removals in those hours"))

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
            {addr(1): 50, addr(2): 50},
            {
                "creator": addr(1), "creator_funding": {}, "creator_network": {},
                "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": [],
            },
            [], coin_reserve_at_peak=100,
        )
        self.assertIsNone(result["flag"])
        self.assertIn("too few insider sells to attribute the drop", result["notes"])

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
        self.assertIn("too few insider sells to attribute the drop", result["notes"])

    def test_insider_flag_names_the_scanned_steepest_hours(self):
        result = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 20, addr(2): 20, addr(3): 20},
            {
                "creator": addr(1), "creator_network": {},
                "launch": {"early_buyers": 2, "early_buyer_wallets": [addr(2), addr(3)]},
                "clusters": [],
            },
            [], coin_reserve_at_peak=100, scan_hours=3,
        )
        self.assertIn("in the 3 steepest hours of the largest 7-day drop", result["flag"])

    def test_thin_data_note_distinguishes_seller_count_from_missing_benchmark(self):
        report = {
            "creator": addr(1), "creator_network": {},
            "launch": {"early_buyers": 2, "early_buyer_wallets": [addr(2), addr(3)]},
            "clusters": [],
        }
        no_benchmark = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 20, addr(2): 20, addr(3): 20}, report, [],
        )
        self.assertEqual(no_benchmark["notes"], ["no volume benchmark to judge the sells"])

        too_few = de.explain_from_data(
            {"drop_share": 0.60, "peak_ts": 1000, "trough_ts": 2000},
            {addr(1): 50, addr(2): 50}, report, [], coin_reserve_at_peak=100,
        )
        self.assertEqual(too_few["notes"], ["too few insider sells to attribute the drop"])

    def test_thin_note_is_only_for_majority_insiders_that_miss_another_gate(self):
        report = {
            "creator": addr(999), "creator_network": {},
            "launch": {"early_buyers": 0, "early_buyer_wallets": []}, "clusters": [],
        }
        others = {addr(i): 1 for i in range(1, 300)}
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            others, report, [], coin_reserve_at_peak=100,
        )
        self.assertEqual(result["notes"], [])
        empty = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            {}, report, [], coin_reserve_at_peak=100,
        )
        self.assertEqual(empty["notes"], [])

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

    def test_dump_budget_starts_after_slow_upstream_context(self):
        now = [0.0]

        class Rpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                return ["0x1"] * len(calls)

        def before_classify(report):
            now[0] += 200.0
            report["creator_network"] = {"status": "complete"}

        def run(_cc, report, _token, _head, _unit, budget, before_classify=None):
            if before_classify is not None:
                before_classify(report)
            self.assertIn("creator_network", report)
            budget.batch([("eth_getCode", [addr(1), "latest"])])
            return {"flag": "Dump sellers: fixture flag", "notes": [], "cant_check": []}

        report = self.report()
        with mock.patch.object(de, "_run_evm", side_effect=run):
            de.add_evm_dump_explainer(
                cc, Rpc(), report, addr(99), 200, 1,
                clock=lambda: now[0], before_classify=before_classify,
            )

        self.assertIn("Dump sellers: fixture flag", report["extra_flags"])
        self.assertEqual(report["dump_explainer"]["cant_check"], [])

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
                mock.patch.object(de, "_estimated_scan_calls", return_value=9):
            result = de._run_evm(cc, self.report(), addr(99), 200, 1, budget)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(len(result["cant_check"]), 1)
        budget.logs.assert_not_called()

    def test_block_at_returns_the_last_block_at_or_before_the_timestamp(self):
        budget = mock.Mock()
        budget.call.side_effect = lambda method, params: {
            "timestamp": hex(int(params[0], 16) * 10),
        }
        self.assertEqual(de._block_at(budget, 25, 10, 100, 10), 2)

    def test_merged_windows_only_resolve_their_outer_endpoints(self):
        drop = {
            "drop_share": 0.60, "peak_ts": 0, "trough_ts": 7200,
            "peak_price": 100, "trough_price": 40,
        }
        windows = [
            {"index": 1, "start_ts": 0, "end_ts": 3600,
             "start_block": None, "end_block": None, "fall": 30},
            {"index": 2, "start_ts": 3600, "end_ts": 7200,
             "start_block": None, "end_block": None, "fall": 30},
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 1_000
        budget.rpc.chunk = 100
        budget.logs.return_value = ([], True)
        with mock.patch.object(de, "_block_timestamp", side_effect=[10_000, 9_000]), \
                mock.patch.object(de, "_load_price_history", return_value=[(0, 100), (7200, 40)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_steepest_windows", return_value=(windows, 1.0)), \
                mock.patch.object(de, "_blocks_at", return_value={0: 10, 7200: 20}) as blocks_at, \
                mock.patch.object(de, "_estimated_scan_calls", return_value=1), \
                mock.patch.object(de, "_swap_transactions", return_value=(set(), set(), set(), None)) as swaps, \
                mock.patch.object(de, "_liquidity_add_transactions", return_value=set()), \
                mock.patch.object(de, "_liquidity_removals", return_value=([], set())):
            de._run_evm(cc, self.report(), addr(99), 500, 1, budget)
        self.assertEqual(sorted(blocks_at.call_args.args[1]), [0, 7200])
        self.assertEqual(swaps.call_args.kwargs["chunk"], 400)
        self.assertEqual(budget.logs.call_args.kwargs["chunk"], 400)

    def test_preflight_counts_pending_merged_endpoint_lookups(self):
        drop = {
            "drop_share": 0.60, "peak_ts": 0, "trough_ts": 7200,
            "peak_price": 100, "trough_price": 40,
        }
        windows = [
            {"index": 1, "start_ts": 0, "end_ts": 3600,
             "start_block": None, "end_block": None, "fall": 30},
            {"index": 2, "start_ts": 3600, "end_ts": 7200,
             "start_block": None, "end_block": None, "fall": 30},
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 10
        budget.rpc.chunk = 100
        with mock.patch.object(de, "_block_timestamp", side_effect=[10_000, 9_000]), \
                mock.patch.object(de, "_load_price_history", return_value=[(0, 100), (7200, 40)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_steepest_windows", return_value=(windows, 1.0)), \
                mock.patch.object(de, "_blocks_at") as blocks_at, \
                mock.patch.object(de, "_estimated_scan_calls", return_value=7):
            result = de._run_evm(cc, self.report(), addr(99), 500, 1, budget)
        self.assertEqual(result["status"], "unavailable")
        blocks_at.assert_not_called()
        budget.logs.assert_not_called()

    def test_steepest_hours_cover_the_target_and_prefer_large_falls(self):
        history = [
            {"timestamp": 0, "high": 100, "low": 100, "close": 100, "block": 0},
            {"timestamp": 3600, "high": 70, "low": 70, "close": 70, "block": 100},
            {"timestamp": 7200, "high": 69, "low": 69, "close": 69, "block": 200},
            {"timestamp": 10800, "high": 39, "low": 39, "close": 39, "block": 300},
            {"timestamp": 14400, "high": 38, "low": 38, "close": 38, "block": 400},
        ]
        drop = de.largest_drop(history)
        windows, share = de._steepest_windows(history, drop)
        self.assertEqual([(row["start_block"], row["end_block"]) for row in windows], [
            (0, 100), (200, 300),
        ])
        self.assertAlmostEqual(share, 60 / 62)

    def test_steepest_hour_share_uses_gross_positive_falls_across_rebounds(self):
        history = [
            {"timestamp": 0, "high": 100, "low": 100, "close": 100, "block": 0},
            {"timestamp": 3600, "high": 60, "low": 60, "close": 60, "block": 100},
            {"timestamp": 7200, "high": 90, "low": 90, "close": 90, "block": 200},
            {"timestamp": 10800, "high": 50, "low": 50, "close": 50, "block": 300},
        ]
        drop = de.largest_drop(history)
        windows, share = de._steepest_windows(history, drop)
        self.assertEqual(len(windows), 2)
        self.assertEqual(share, 1.0)

    def test_budget_reduces_steep_hours_and_reports_covered_share(self):
        history = [
            {"timestamp": 0, "high": 100, "low": 100, "close": 100, "block": 0},
            {"timestamp": 3600, "high": 70, "low": 70, "close": 70, "block": 100},
            {"timestamp": 7200, "high": 69, "low": 69, "close": 69, "block": 200},
            {"timestamp": 10800, "high": 39, "low": 39, "close": 39, "block": 300},
            {"timestamp": 14400, "high": 38, "low": 38, "close": 38, "block": 400},
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 10
        budget.rpc.chunk = 100
        budget.logs.return_value = ([], True)
        explained = {
            "status": "explained", "drop": {}, "seller_count": 1, "classes": {},
            "concentration": {"label": "one seller"}, "liquidity_removals": [],
            "cant_check": [], "notes": [], "flag": None,
        }
        with mock.patch.object(de, "_block_timestamp", side_effect=[20_000, 19_000]), \
                mock.patch.object(de, "_load_price_history", return_value=history), \
                mock.patch.object(de, "_estimated_scan_calls", return_value=5), \
                mock.patch.object(de, "_swap_transactions", return_value=(set(), set(), set(), None)) as swaps, \
                mock.patch.object(de, "_liquidity_add_transactions", return_value=set()), \
                mock.patch.object(de, "_liquidity_removals", return_value=([], set())), \
                mock.patch.object(de, "explain_from_data", return_value=explained):
            result = de._run_evm(cc, self.report(), addr(99), 500, 1, budget)
        self.assertEqual(result["scan_hours"], 1)
        self.assertAlmostEqual(result["scan_fall_share"], 30 / 62)
        self.assertEqual(
            [(call.args[3], call.args[4]) for call in swaps.call_args_list],
            [(0, 100)],
        )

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
            "notes": ["too few insider sells to attribute the drop"],
        }
        report = self.report()
        report["notes"] = []
        with mock.patch.object(de, "_run_evm", return_value=result):
            de.add_evm_dump_explainer(cc, Rpc(), report, addr(99), 200, 1, clock=lambda: 0)
        self.assertIn("too few insider sells to attribute the drop", report["notes"])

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
        self.assertIn("many sellers (top 5: 40%); no liquidity removed in those hours", lines[0])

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

    def test_explained_card_names_steep_hours_and_covered_fall(self):
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            {addr(8): 50},
            {"creator_network": {}, "launch": {"early_buyers": 0, "early_buyer_wallets": []},
             "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        result.update({"scan_hours": 7, "scan_fall_share": 0.68})
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("sellers in the 7 steepest hours, 68% of the gross fall", line)

    def test_whole_drop_fallback_card_does_not_call_it_one_steepest_hour(self):
        result = de.explain_from_data(
            {"drop_share": 0.40, "peak_ts": 1000, "trough_ts": 2000},
            {addr(8): 50},
            {"creator_network": {}, "launch": {"early_buyers": 0, "early_buyer_wallets": []},
             "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        result.update({"scan_hours": 1, "scan_fall_share": 1.0, "whole_drop_window": True})
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("sellers in the whole drop window", line)
        self.assertNotIn("1 steepest hour", line)

    def test_card_rounds_shares_and_keeps_existing_utc_time_format(self):
        self.assertEqual(de._pct(0), "0%")
        self.assertEqual(de._pct(0.004), "<1%")
        self.assertEqual(de._pct(0.01), "1%")
        self.assertEqual(de._pct(0.995), ">99%")
        self.assertEqual(de._pct(0.9999), ">99%")
        self.assertEqual(de._pct(1), "100%")
        result = de.explain_from_data(
            {"drop_share": 0.96, "peak_ts": 1795804140, "trough_ts": 1796256960},
            {addr(1): 0.4, addr(2): 99.6},
            {"creator": addr(9), "creator_network": {},
             "launch": {"early_buyers": 1, "early_buyer_wallets": [addr(1)]}, "clusters": []},
            [], coin_reserve_at_peak=100,
        )
        line = de.card_lines({"dump_explainer": result})[0]
        self.assertIn("from 2026-11-27 18:29Z to 2026-12-03 00:16Z", line)
        self.assertIn("early buyers <1% of sold", line)



class FakeChain:
    """eth_getBlockByNumber over a list of block timestamps, answered like a node (hex fields, null past the head)."""

    def __init__(self, timestamps):
        self.timestamps = timestamps
        self.single = 0
        self.batches = []

    def _block(self, method, params):
        if method != "eth_getBlockByNumber":
            raise AssertionError(method)
        number = int(params[0], 16)
        if number >= len(self.timestamps):
            return None
        return {
            "number": hex(number), "hash": "0x" + f"{number:064x}",
            "timestamp": hex(self.timestamps[number]), "transactions": [],
        }

    def call(self, method, params):
        self.single += 1
        return self._block(method, params)

    def batch(self, calls):
        self.batches.append(len(calls))
        return [self._block(method, params) for method, params in calls]


def uneven_timestamps():
    timestamps, now = [], 1_700_000_000
    for number in range(40_000):
        if number < 12_000:
            now += 2
        elif number < 20_000:
            now += 1 if number % 4 == 0 else 0
        elif number == 20_000:
            now += 5_400
        elif number < 30_000:
            now += 3 if number % 7 else 11
        else:
            now += 1 if number % 2 else 0
        timestamps.append(now)
    return timestamps


class BlockLookup(unittest.TestCase):
    def setUp(self):
        self.timestamps = uneven_timestamps()
        self.head = len(self.timestamps) - 1
        self.head_ts = self.timestamps[self.head]
        self.block_time = (self.head_ts - self.timestamps[self.head - 1000]) / 1000

    def targets(self):
        ts = self.timestamps
        return sorted({
            ts[30_000], ts[30_001], ts[25_000] + 1, ts[20_000] - 100, ts[19_999], ts[16_002],
            ts[12_500] + 0, ts[13_000] - 1, ts[11_000] + 1, ts[5_000], ts[self.head - 1],
            self.head_ts, self.head_ts + 50,
        })

    def test_batched_lookup_returns_the_same_blocks_as_the_binary_search(self):
        expected = {}
        for timestamp in self.targets():
            chain = FakeChain(self.timestamps)
            expected[timestamp] = de._block_at(chain, timestamp, self.head, self.head_ts, self.block_time)
        chain = FakeChain(self.timestamps)
        got = de._blocks_at(chain, self.targets(), self.head, self.head_ts, self.block_time)
        self.assertEqual(got, expected)
        self.assertEqual(chain.single, 0)
        self.assertLessEqual(len(chain.batches), de.BLOCK_LOOKUP_ROUNDS)

    def test_batched_lookup_bisects_to_the_same_blocks_when_rounds_run_out(self):
        targets = self.targets()
        chain = FakeChain(self.timestamps)
        expected = {
            timestamp: de._block_at(chain, timestamp, self.head, self.head_ts, self.block_time)
            for timestamp in targets
        }
        chain = FakeChain(self.timestamps)
        with mock.patch.object(de, "BLOCK_LOOKUP_ROUNDS", 1):
            got = de._blocks_at(chain, targets, self.head, self.head_ts, self.block_time)
        self.assertEqual(got, expected)
        self.assertEqual(chain.single, 0)

    def test_unfinished_lookups_bisect_inside_their_known_bracket(self):
        import random

        rng, now, timestamps = random.Random(5), 1_700_000_000, []
        for _ in range(300_000):
            now += 1 if rng.random() < 0.1 else 0
            timestamps.append(now)
        head, head_ts = len(timestamps) - 1, timestamps[-1]
        block_time = (head_ts - timestamps[head - 1000]) / 1000
        targets = [head_ts - hours * 3600 for hours in (1, 2, 5, 7)]
        restart = []
        for timestamp in targets:
            chain = FakeChain(timestamps)
            de._block_at(chain, timestamp, head, head_ts, block_time)
            restart.append(chain.single)
        chain = FakeChain(timestamps)
        with mock.patch.object(de, "BLOCK_LOOKUP_ROUNDS", 4):
            got = de._blocks_at(chain, targets, head, head_ts, block_time)
        self.assertEqual(got, {
            timestamp: de._block_at(FakeChain(timestamps), timestamp, head, head_ts, block_time)
            for timestamp in targets
        })
        self.assertGreater(min(restart), 15)
        self.assertEqual(chain.single, 0)
        self.assertLessEqual(len(chain.batches) - 4, 8)

    def test_scan_preflight_charges_each_pending_boundary_lookup(self):
        drop = {"drop_share": 0.60, "peak_ts": 0, "trough_ts": 7200, "peak_price": 100, "trough_price": 40}
        windows = [{"index": 1, "start_ts": 0, "end_ts": 7200, "start_block": None, "end_block": None, "fall": 60}]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 100
        budget.rpc.chunk = 100
        with mock.patch.object(de, "_block_timestamp", side_effect=[20_000, 19_000]), \
                mock.patch.object(de, "_load_price_history", return_value=[(0, 100), (7200, 40)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_steepest_windows", return_value=(windows, 1.0)), \
                mock.patch.object(de, "_blocks_at") as blocks_at, \
                mock.patch.object(de, "_estimated_scan_calls", return_value=50):
            result = de._run_evm(cc, BoundsAndCards.report(self), addr(99), 500, 1, budget)
        self.assertEqual(result["status"], "unavailable")
        self.assertRegex(result["cant_check"][0], r"^couldn't check dump sellers: drop window too long to scan "
                                                  r"on this RPC \(~\d+ calls\)$")
        blocks_at.assert_not_called()
        budget.logs.assert_not_called()

    def test_twelve_separate_steep_hours_on_a_fast_chain_are_not_trimmed(self):
        head, head_ts = 6_000_000, 1_800_000_000
        drop = {
            "drop_share": 0.60, "peak_ts": head_ts - 100 * 3600, "trough_ts": head_ts - 40 * 3600,
            "peak_price": 100, "trough_price": 40,
        }
        windows = [
            {"index": index, "start_ts": head_ts - (100 - index) * 3600, "end_ts": head_ts - (99 - index) * 3600,
             "start_block": None, "end_block": None, "fall": 5}
            for index in range(0, 24, 2)
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = de.DUMP_CALL_CAP
        budget.rpc.chunk = 10_000
        budget.logs.return_value = ([], True)

        def blocks_at(budget, timestamps, head, head_ts, block_time):
            return {timestamp: head - round((head_ts - timestamp) / block_time) for timestamp in timestamps}

        with mock.patch.object(de, "_block_timestamp", side_effect=[head_ts, head_ts - 100]), \
                mock.patch.object(de, "_load_price_history", return_value=[(0, 100), (7200, 40)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_steepest_windows", return_value=(windows, 0.6)), \
                mock.patch.object(de, "_blocks_at", side_effect=blocks_at) as lookup, \
                mock.patch.object(de, "_estimated_scan_calls", return_value=6), \
                mock.patch.object(de, "_swap_transactions", return_value=(set(), set(), set(), None)) as swaps, \
                mock.patch.object(de, "_liquidity_add_transactions", return_value=set()), \
                mock.patch.object(de, "_liquidity_removals", return_value=([], set())):
            result = de._run_evm(cc, BoundsAndCards.report(self), addr(99), head, 1, budget)
        self.assertEqual(len(lookup.call_args.args[1]), 24)
        self.assertEqual(swaps.call_count, 12)
        self.assertEqual(result["scan_hours"], 12)

    def test_run_resolves_every_window_boundary_in_one_lookup(self):
        drop = {
            "drop_share": 0.60, "peak_ts": 0, "trough_ts": 14400,
            "peak_price": 100, "trough_price": 40,
        }
        windows = [
            {"index": 1, "start_ts": 0, "end_ts": 3600, "start_block": None, "end_block": None, "fall": 30},
            {"index": 3, "start_ts": 7200, "end_ts": 10800, "start_block": None, "end_block": None, "fall": 30},
        ]
        budget = mock.Mock()
        budget.state = {"calls": 0}
        budget.call_cap = 1_000
        budget.rpc.chunk = 100
        budget.logs.return_value = ([], True)
        blocks = {0: 10, 3600: 20, 7200: 30, 10800: 40}
        with mock.patch.object(de, "_block_timestamp", side_effect=[20_000, 19_000]), \
                mock.patch.object(de, "_load_price_history", return_value=[(0, 100), (14400, 40)]), \
                mock.patch.object(de, "largest_drop", return_value=drop), \
                mock.patch.object(de, "_steepest_windows", return_value=(windows, 1.0)), \
                mock.patch.object(de, "_block_at", side_effect=AssertionError("searched one by one")), \
                mock.patch.object(de, "_blocks_at", return_value=blocks) as blocks_at, \
                mock.patch.object(de, "_estimated_scan_calls", return_value=1), \
                mock.patch.object(de, "_swap_transactions", return_value=(set(), set(), set(), None)) as swaps, \
                mock.patch.object(de, "_liquidity_add_transactions", return_value=set()), \
                mock.patch.object(de, "_liquidity_removals", return_value=([], set())) as removals:
            result = de._run_evm(cc, {**BoundsAndCards.report(self)}, addr(99), 500, 1, budget)
        caches = [call.kwargs["cache"] for call in removals.call_args_list]
        self.assertEqual(len(caches), 2)
        self.assertIs(caches[0], caches[1])
        blocks_at.assert_called_once()
        self.assertEqual(sorted(blocks_at.call_args.args[1]), [0, 3600, 7200, 10800])
        self.assertEqual([call.args[3:5] for call in swaps.call_args_list], [(10, 20), (30, 40)])
        self.assertEqual(result["drop"]["peak_block"], 10)


class RemovalLookups(unittest.TestCase):
    token, quote, pool2, pool3 = addr(1), addr(2), addr(90), addr(91)

    def tx(self, n):
        return "0x" + f"{n:064x}"

    def burn2(self, tx, block):
        return {
            "address": self.pool2, "topics": [cc.BURN_V2, "0x" + word(int(addr(70), 16)), "0x" + word(int(addr(70), 16))],
            "data": "0x" + word(5 * 10**9) + word(2 * 10**18),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": "0x1", "logIndex": "0x3",
        }

    def burn3(self, tx, block, liquidity, amounts):
        return {
            "address": self.pool3, "topics": [cc.BURN_V3, "0x" + word(8), "0x" + word(-10), "0x" + word(10)],
            "data": "0x" + word(liquidity) + word(amounts[0]) + word(amounts[1]),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": "0x2", "logIndex": "0x5",
        }

    def collect3(self, tx, block, amounts):
        return {
            "address": self.pool3, "topics": [cc.COLLECT_V3, "0x" + word(8), "0x" + word(-10), "0x" + word(10)],
            "data": "0x" + word(int(addr(71), 16)) + word(amounts[0]) + word(amounts[1]),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": "0x2", "logIndex": "0x6",
        }

    def budget(self, windows):
        test = self

        class Budget:
            requests = []

            def logs(self, flt, start, end, **kwargs):
                return windows[start], True

            def batch(self, calls):
                self.requests.extend(calls)
                answers = []
                for method, params in calls:
                    if method == "eth_getTransactionByHash":
                        answers.append({"hash": params[0], "from": addr(8), "nonce": "0x1", "blockNumber": "0x1"})
                    elif params[0]["data"] == "0x0dfe1681":
                        answers.append("0x" + "0" * 24 + test.token[2:])
                    elif params[0]["data"] == "0x313ce567":
                        answers.append("0x" + word(18))
                    else:
                        raise AssertionError((method, params))
                return answers

        return Budget()

    def report(self):
        return {"symbol": "TOKOS", "market": {
            "pair_quote_tokens": {self.pool2: self.quote, self.pool3: self.quote},
            "pair_quote_symbols": {self.pool2: "WETH", self.pool3: "WETH"},
        }}

    def test_fee_claims_need_no_sender_lookup_and_v3_removals_keep_collect_amounts(self):
        removal, fee_poke, fee_only, v2 = self.tx(1), self.tx(2), self.tx(3), self.tx(4)
        logs = [
            self.burn3(removal, 10, 500, (7 * 10**9, 3 * 10**18)),
            self.collect3(removal, 10, (8 * 10**9, 4 * 10**18)),
            self.burn3(fee_poke, 11, 0, (0, 0)),
            self.collect3(fee_poke, 11, (10**9, 10**17)),
            self.collect3(fee_only, 12, (10**9, 10**17)),
            self.burn2(v2, 13),
        ]
        budget = self.budget({1: logs})
        events, _ = de._liquidity_removals(
            cc, budget, self.report(), self.token, 1, 20, 10**9, {self.pool2, self.pool3}, set(), None,
        )
        looked_up = sorted(params[0] for method, params in budget.requests if method == "eth_getTransactionByHash")
        self.assertEqual(looked_up, [removal, v2])
        self.assertEqual([(event["transaction"], event["remover"]) for event in events],
                         [(removal, addr(8)), (v2, addr(8))])
        self.assertEqual(events[0]["amounts"], [
            {"amount": 8, "symbol": "TOKOS"}, {"amount": 4, "symbol": "WETH"},
        ])

    def test_token0_quote_decimals_and_senders_are_read_once_per_run(self):
        shared = self.tx(5)
        windows = {
            1: [self.burn2(shared, 10)],
            30: [self.burn2(shared, 10), self.burn2(self.tx(6), 31)],
        }
        budget = self.budget(windows)
        cache = {}
        for start in (1, 30):
            de._liquidity_removals(
                cc, budget, self.report(), self.token, start, start + 9, 10**9,
                {self.pool2, self.pool3}, set(), None, cache=cache,
            )
        methods = collections.Counter(
            params[0] if method == "eth_getTransactionByHash" else params[0]["data"]
            for method, params in budget.requests
        )
        self.assertEqual(methods["0x0dfe1681"], 2)
        self.assertEqual(methods["0x313ce567"], 1)
        self.assertEqual(methods[shared], 1)
        self.assertEqual(methods[self.tx(6)], 1)

    def test_a_failed_quote_decimals_reply_is_not_asked_again(self):
        budget = self.budget({1: [self.burn2(self.tx(8), 10)], 30: [self.burn2(self.tx(9), 31)]})
        answer = budget.batch

        def batch(calls):
            answers = answer(calls)
            return ["0x" if method == "eth_call" and params[0]["data"] == "0x313ce567" else value
                    for (method, params), value in zip(calls, answers)]

        budget.batch = batch
        cache = {}
        for start in (1, 30):
            events, _ = de._liquidity_removals(
                cc, budget, self.report(), self.token, start, start + 9, 10**9,
                {self.pool2, self.pool3}, set(), None, cache=cache,
            )
            self.assertNotIn("amounts", events[0])
        decimals = [params for method, params in budget.requests
                    if method == "eth_call" and params[0]["data"] == "0x313ce567"]
        self.assertEqual(len(decimals), 1)

    def test_a_window_with_only_fee_claims_makes_no_calls(self):
        budget = self.budget({1: [self.collect3(self.tx(7), 10, (10**9, 10**17))]})
        events, _ = de._liquidity_removals(
            cc, budget, self.report(), self.token, 1, 20, 10**9, {self.pool2, self.pool3}, set(), None,
        )
        self.assertEqual(events, [])
        self.assertEqual(budget.requests, [])


if __name__ == "__main__":
    unittest.main()
