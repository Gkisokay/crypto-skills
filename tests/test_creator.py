import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import creator  # noqa: E402
import launch_check as cc  # noqa: E402


class CallOnceRpc:
    def call_once(self, method, params, deadline=None):
        return self.call(method, params, deadline=deadline)


class CreatorChecks(unittest.TestCase):
    FIX = Path(__file__).parent / "fixtures"

    def load(self, name):
        return json.loads((self.FIX / name).read_text())

    def test_dex_metrics_request_uses_the_stage_deadline(self):
        seen = []

        class FakeCc:
            CHAINS = {"base": {"gt": "base"}}

            @staticmethod
            def http_json(url, body=None, **kwargs):
                seen.append(kwargs.get("deadline"))
                return []

        self.assertEqual(
            creator.fetch_dex_metrics(
                FakeCc, "base", ["0x" + "1" * 40], deadline=123.0,
            ),
            {},
        )
        self.assertEqual(seen, [123.0])

    def test_solana_history_metrics_get_a_fresh_budget_after_scan_deadline(self):
        seen = []

        class FakeCc:
            CHAINS = {}

            @staticmethod
            def http_json(url, body=None, **kwargs):
                seen.append(kwargs.get("deadline"))
                return []

        clock = mock.Mock()
        clock.monotonic.side_effect = [100.0, 145.0]
        launch = {"address": "Mint" + "1" * 40, "ts": 1_700_000_000}
        with mock.patch.object(creator, "time", clock), \
                mock.patch.object(creator, "creator_exit_solana", return_value=(None, None)), \
                mock.patch.object(creator, "_solana_history_launches", return_value=([launch], None)):
            creator.add_solana_creator_checks(
                FakeCc, object(), "https://rpc.invalid", {"notes": [], "extra_flags": []},
                "Mint" + "9" * 40, "Creator" + "1" * 37, 1_700_000_100, 1_000, [],
            )

        self.assertEqual(seen, [160.0])

    def test_evm_history_metrics_get_a_fresh_budget_after_scan_deadline(self):
        seen = []

        class FakeCc:
            CHAINS = {"base": {"gt": "base"}}

            @staticmethod
            def http_json(url, body=None, **kwargs):
                seen.append(kwargs.get("deadline"))
                return []

        clock = mock.Mock()
        clock.monotonic.side_effect = [100.0, 145.0]
        launch = {"address": "0x" + "2" * 40, "ts": 1_700_000_000}
        report = {
            "creator": "0x" + "1" * 40,
            "chain": "base",
            "launch": {"block_time_s": 1.0},
            "notes": [],
            "extra_flags": [],
        }
        with mock.patch.object(creator, "time", clock), \
                mock.patch.object(creator, "_evm_history_launches", return_value=([launch], None)):
            creator.add_evm_creator_history(
                FakeCc, object(), report, "0x" + "9" * 40, 100, 1_700_000_100, 200,
            )

        self.assertEqual(seen, [160.0])

    def test_solana_creator_exit_3_seconds(self):
        d = self.load("creator_exit_solana.json")
        line, _ = creator.creator_exit_solana(
            cc,
            d["txs"],
            d["mint"],
            d["creator"],
            d["launch_total"],
            d["launch_ts"],
            {"Curve111111111111111111111111111111111111111"},
        )
        self.assertIn("4.79%", line)
        self.assertIn("sold", line)
        self.assertIn("back to the curve/pool", line)
        self.assertIn("3 s later", line)
        self.assertIn("3CLgGkc15K7RnfaCSpyTKnVJqvGkVSB1Jji2MjVosLhyvE8KEfo5jiFJJsXJ6v9gxxSLzsFJZVhM8ZBeuZXyB4kA", line)

    def test_solana_creator_exit_non_pool_is_moved(self):
        d = self.load("creator_exit_solana.json")
        moved = dict(d["txs"][1])
        moved["meta"] = {
            "preTokenBalances": [
                {"mint": d["mint"], "owner": "OtherWallet111111111111111111111111111111111", "uiTokenAmount": {"uiAmount": 0.0}},
                {"mint": d["mint"], "owner": d["creator"], "uiTokenAmount": {"uiAmount": 47900.0}},
            ],
            "postTokenBalances": [
                {"mint": d["mint"], "owner": "OtherWallet111111111111111111111111111111111", "uiTokenAmount": {"uiAmount": 47900.0}},
                {"mint": d["mint"], "owner": d["creator"], "uiTokenAmount": {"uiAmount": 0.0}},
            ],
        }
        line, _ = creator.creator_exit_solana(
            cc,
            [d["txs"][0], moved],
            d["mint"],
            d["creator"],
            d["launch_total"],
            d["launch_ts"],
            {"Curve111111111111111111111111111111111111111"},
        )
        self.assertIn("moved", line)
        self.assertNotIn("sold", line)

    def solana_creator_move(self, amount):
        mint, dev, other, curve = "Mint" + "1" * 40, "Dev" + "1" * 41, "Other" + "1" * 39, "Curve" + "1" * 39

        def tx(slot, ts, before, after):
            bal = lambda rows: [{"mint": mint, "owner": o, "uiTokenAmount": {"uiAmount": a}} for o, a in rows.items()]
            return {"slot": slot, "blockTime": ts, "transaction": {"signatures": ["Sig%d" % slot]},
                    "meta": {"preTokenBalances": bal(before), "postTokenBalances": bal(after)}}

        txs = [tx(10, 1700000000, {curve: 1_000_000.0}, {curve: 1_000_000.0 - amount, dev: amount}),
               tx(11, 1700000060, {dev: amount, other: 0.0}, {dev: 0.0, other: amount})]
        r = {"notes": [], "extra_flags": []}
        creator.add_solana_creator_checks(cc, lambda m, p: {"data": [], "paginationToken": None},
                                          "https://mainnet.helius-rpc.com/?api-key=x", r, mint, dev, 1700000000,
                                          1_000_000.0, txs, {curve})
        return r, cc.verdict.main_verdict(r["extra_flags"] + ["Top 10 people (pools, burns, contracts excluded) hold 40.0%."])

    def test_solana_creator_move_under_1_percent_is_a_note_not_the_main_risk(self):
        r, verdict = self.solana_creator_move(100.0)  # 0.01% of supply
        self.assertFalse(verdict.startswith("Main risk: the creator sold or moved"), verdict)
        self.assertFalse(any("moved" in x for x in r["extra_flags"]), r["extra_flags"])
        self.assertTrue(any("moved 0.01%" in x and "isn't a flag" in x for x in r["notes"]), r["notes"])

    def test_solana_creator_move_of_5_percent_still_leads(self):
        r, verdict = self.solana_creator_move(50_000.0)  # 5% of supply
        self.assertTrue(verdict.startswith("Main risk: the creator sold or moved"), verdict)
        self.assertTrue(any("moved 5.00%" in x for x in r["extra_flags"]), r["extra_flags"])

    def test_solana_creator_with_no_other_launches_says_so(self):
        # KOSMIK (Nov 14): the creator had no other launches and the report printed nothing about history
        def fake_call(method, params):
            return {"data": [], "paginationToken": None}

        r = {}
        cant = creator.add_solana_creator_checks(cc, fake_call, "https://mainnet.helius-rpc.com/?api-key=x", r,
                                                 "Mint1111111111111111111111111111111111111111", "Creator11111111111111111111111111111111111", 1000, 1e9, [])
        self.assertEqual(cant, [])
        self.assertTrue(any("no other launches found" in n for n in r.get("notes", [])), r)

    def test_solana_creator_history_flag_from_fixture(self):
        d = self.load("creator_history_solana.json")
        saved_http = cc.http_json
        pages = list(d["pages"])
        seen_opts = []

        def fake_call(method, params):
            if method != "getTransactionsForAddress":
                raise AssertionError((method, params))
            seen_opts.append(params[1])
            token = params[1].get("paginationToken")
            if token is None:
                return {"data": pages[0], "paginationToken": "p2"}
            if token == "p2":
                return {"data": pages[1], "paginationToken": None}
            raise AssertionError(token)

        cc.http_json = lambda url, body=None, tries=7, **kwargs: d["dex_pairs"]
        try:
            r = {"notes": [], "extra_flags": []}
            cant = creator.add_solana_creator_checks(
                cc, fake_call, "https://mainnet.helius-rpc.com/?api-key=test", r,
                d["current_mint"], d["creator"], d["launch_ts"], 1_000_000.0, []
            )
        finally:
            cc.http_json = saved_http
        self.assertEqual(cant, [])
        self.assertTrue(seen_opts, "expected getTransactionsForAddress options")
        self.assertEqual(seen_opts[0]["encoding"], "jsonParsed")
        # Helius rejects version-1 transactions unless the client accepts them (live error -32015, Nov 14 2026)
        self.assertEqual(seen_opts[0]["maxSupportedTransactionVersion"], 1)
        self.assertEqual(seen_opts[0]["filters"]["blockTime"]["lte"], d["launch_ts"] + 86400)
        flag = next(x for x in r["extra_flags"] if x.startswith("This creator wallet"))
        self.assertIn("launched 20+ other coins", flag)
        self.assertRegex(flag, r"\(\d{4}-\d{2}-\d{2}( to \d{4}-\d{2}-\d{2})?\)")
        self.assertRegex(flag, r"of the 10 checked, \d+ are under \$5K FDV now")
        self.assertTrue(any("HighNow724k11111111111111111111111111111111" in n for n in r["notes"]), r["notes"])

    def test_solana_history_extracts_pumpfun_from_inner_instructions(self):
        tx = {
            "transaction": {
                "message": {
                    "instructions": [
                        {
                            "programId": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
                            "accounts": ["MintInner1111111111111111111111111111111111", "CurveInner111111111111111111111111111111111"]
                        }
                    ]
                }
            },
            "meta": {
                "innerInstructions": [
                    {"instructions": [{"parsed": {"type": "initializeMint2", "info": {"mint": "MintInner1111111111111111111111111111111111"}}}]}
                ],
                "preTokenBalances": [],
                "postTokenBalances": [
                    {"mint": "MintInner1111111111111111111111111111111111", "owner": "CurveInner111111111111111111111111111111111", "uiTokenAmount": {"uiAmount": 1}}
                ]
            }
        }
        got = creator._extract_created_mints(tx)
        self.assertIn("MintInner1111111111111111111111111111111111", got)

    def test_evm_history_batches_created_contract_block_times(self):
        current = "0x" + "ff" * 20
        made = ["0x" + f"{i:040x}" for i in range(1, 61)]

        class FakeRpc(CallOnceRpc):
            def __init__(self):
                self.block_ts_calls = 0
                self.batches = []

            def call(self, method, params, deadline=None):
                self.assert_deadline = deadline
                if method != "trace_filter":
                    raise AssertionError((method, params))
                return [
                    {"type": "create", "blockNumber": hex(100 + i), "result": {"address": address}}
                    for i, address in enumerate(made)
                ]

            def block_ts(self, block):
                self.block_ts_calls += 1
                return block

            def batch(self, calls, deadline=None):
                self.batches.append(calls)
                out = []
                for method, params in calls:
                    if method == "eth_getBlockByNumber":
                        out.append({"timestamp": params[0]})
                    elif method == "eth_call":
                        out.append("0x1")
                    else:
                        raise AssertionError((method, params))
                return out

        rpc = FakeRpc()
        launches, partial = creator._evm_history_launches(
            cc, rpc, "0x" + "aa" * 20, current, 100, 1_000, 1_000, 1.0, 10**12,
        )
        self.assertIsNone(partial)
        self.assertEqual(len(launches), len(made))
        self.assertEqual(rpc.block_ts_calls, 0)
        self.assertEqual(
            [calls[0][0] for calls in rpc.batches],
            ["eth_getBlockByNumber", "eth_call"],
        )

    def test_evm_round_trip_back_to_creator_is_netted_not_summed(self):
        creator_addr = "0x" + "11" * 20
        helper = "0x" + "33" * 20
        create_tx = "0x" + "aa" * 32

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        def log(block, frm, to, amt, tx):
            return {"blockNumber": hex(block), "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": tx,
                    "topics": [cc.TRANSFER, topic(frm), topic(to)], "data": hex(amt)}

        zero = "0x" + "00" * 20
        logs = [
            log(100, zero, creator_addr, 1000, create_tx),
            log(101, creator_addr, helper, 1000, "0x" + "b1" * 32),
            log(102, "0x" + "44" * 20, creator_addr, 700, "0x" + "b2" * 32),
            log(103, creator_addr, helper, 700, "0x" + "b3" * 32),
        ]

        class FakeRpc(CallOnceRpc):
            def block_ts(self, n):
                return 1700000000 + n

        _, move_line, move_pct, _ = creator.creator_exit_evm(
            cc, FakeRpc(), logs, creator_addr, create_tx, 1000.0, 1, 1700000000, "0x" + "99" * 20, set()
        )
        self.assertAlmostEqual(move_pct, 100.0)
        self.assertIn("moved 100.00%", move_line)

    def _evm_moved(self, steps):
        creator_addr = "0x" + "11" * 20
        helper = "0x" + "33" * 20
        pool = "0x" + "22" * 20
        create_tx = "0x" + "aa" * 32
        addrs = {"creator": creator_addr, "helper": helper, "pool": pool, "zero": "0x" + "00" * 20, "other": "0x" + "44" * 20}

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [{"blockNumber": hex(100 + i), "transactionIndex": "0x0", "logIndex": "0x0",
                 "transactionHash": create_tx if i == 0 else "0x" + format(i, "02x") * 32,
                 "topics": [cc.TRANSFER, topic(addrs[f]), topic(addrs[t])], "data": hex(a)}
                for i, (f, t, a) in enumerate(steps)]

        class FakeRpc(CallOnceRpc):
            def block_ts(self, n):
                return 1700000000 + n

        return creator.creator_exit_evm(cc, FakeRpc(), logs, creator_addr, create_tx, 1000.0, 1, 1700000000, "0x" + "99" * 20, {pool})

    def test_evm_buyback_from_pool_is_not_netted(self):
        _, _, move_pct, _ = self._evm_moved([("zero", "creator", 1000), ("creator", "helper", 500), ("pool", "creator", 300)])
        self.assertAlmostEqual(move_pct, 50.0)

    def test_evm_return_larger_than_moved_floors_at_zero(self):
        _, _, move_pct, _ = self._evm_moved([("zero", "creator", 1000), ("creator", "helper", 100), ("other", "creator", 400)])
        self.assertEqual(move_pct, 0.0)

    def test_single_sided_add_on_a_ramses_v3_pool_is_an_lp_add(self):
        creator_addr, pool, token = "0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20
        receipt = {"logs": [
            {"address": token, "topics": [cc.TRANSFER, "0x" + "0" * 24 + creator_addr[2:], "0x" + "0" * 24 + pool[2:]]},
            {"address": pool, "topics": ["0xd78218c0d304e8893cb3200abe394bbc8d5b7804d9c51f236df9fdcf481d02d3",
                                         "0x" + "0" * 24 + creator_addr[2:], "0x" + "0" * 64, "0x" + "0" * 64]},
        ]}
        self.assertTrue(creator._is_lp_add_like_receipt(cc, receipt, creator_addr, pool, token))

    def test_evm_lp_add_then_hold_has_no_exit_line(self):
        d = self.load("creator_exit_evm.json")
        creator_addr = d["creator"]
        pool = d["pool"]
        token = "0x9999999999999999999999999999999999999999"
        create_tx = d["create_tx"]
        lp_tx = "0xcccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [
            {"blockNumber": "0x64", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": create_tx,
             "topics": [cc.TRANSFER, topic(pool), topic(creator_addr)], "data": "0xbb80"},
            {"blockNumber": "0x65", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": lp_tx,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)], "data": "0xbb80"},
        ]

        class FakeRpc(CallOnceRpc):
            def logs(self, flt, frm, to, cap=None):
                return logs, True

            def block_ts(self, n):
                return {100: 1700000000, 101: 1700000060}[n]

            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    return {
                        "logs": [
                            {"address": pool, "topics": [cc.MINT_V2]},
                            {"address": "0x7777777777777777777777777777777777777777",
                             "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)]},
                        ]
                    }
                if method == "trace_filter":
                    return []
                raise AssertionError((method, params))

            def batch(self, calls):
                return []

        r = {
            "creator": creator_addr,
            "chain": "base",
            "launch": {"block_time_s": 1.0},
            "market": {"pairs": [pool], "pairs_any": [pool]},
            "notes": [],
            "extra_flags": [],
        }
        creator.add_evm_creator_checks(cc, FakeRpc(), r, token, create_tx, 100, 1700000000, 200, 1, 1_000_000.0, logs)
        self.assertFalse(any("sold" in x for x in r["extra_flags"]), r["extra_flags"])

    def test_evm_lp_add_then_sell_has_20_min_exit_line(self):
        d = self.load("creator_exit_evm.json")
        creator_addr = d["creator"]
        pool = d["pool"]
        token = "0x9999999999999999999999999999999999999999"
        create_tx = d["create_tx"]
        lp_tx = "0xcccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
        sell_tx = d["exit_tx"]

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [
            {"blockNumber": "0x64", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": create_tx,
             "topics": [cc.TRANSFER, topic(pool), topic(creator_addr)], "data": "0xbb80"},
            {"blockNumber": "0x65", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": lp_tx,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)], "data": "0x5dc0"},
            {"blockNumber": "0x66", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": sell_tx,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)], "data": "0xbb80"},
        ]

        class FakeRpc(CallOnceRpc):
            def logs(self, flt, frm, to, cap=None):
                return logs, True

            def block_ts(self, n):
                return {100: 1700000000, 101: 1700000060, 102: 1700001200}[n]

            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    txh = params[0]
                    if txh == lp_tx:
                        return {
                            "logs": [
                                {"address": pool, "topics": [cc.MINT_V2]},
                                {"address": "0x7777777777777777777777777777777777777777",
                                 "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)]},
                            ]
                        }
                    return {"logs": [{"address": token, "topics": [cc.TRANSFER, topic(creator_addr), topic(pool)]}]}
                if method == "trace_filter":
                    return []
                raise AssertionError((method, params))

            def batch(self, calls):
                return []

        r = {
            "creator": creator_addr,
            "chain": "base",
            "launch": {"block_time_s": 1.0},
            "market": {"pairs": [pool], "pairs_any": [pool]},
            "notes": [],
            "extra_flags": [],
        }
        creator.add_evm_creator_checks(cc, FakeRpc(), r, token, create_tx, 100, 1700000000, 200, 1, 1_000_000.0, logs)
        line = next(x for x in r["extra_flags"] if "20 min later" in x)
        self.assertIn("sold", line)
        self.assertIn(sell_tx, line)

    def test_evm_plain_transfer_reports_moved_not_sold(self):
        creator_addr = "0x1111111111111111111111111111111111111111"
        pool = "0x2222222222222222222222222222222222222222"
        other = "0x3333333333333333333333333333333333333333"
        token = "0x9999999999999999999999999999999999999999"
        create_tx = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        move_tx = "0xdddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [
            {"blockNumber": "0x64", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": create_tx,
             "topics": [cc.TRANSFER, topic(pool), topic(creator_addr)], "data": "0xbb80"},
            {"blockNumber": "0x65", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": move_tx,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(other)], "data": "0xbb80"},
        ]

        class FakeRpc(CallOnceRpc):
            def logs(self, flt, frm, to, cap=None):
                return logs, True

            def block_ts(self, n):
                return {100: 1700000000, 101: 1700000100}[n]

            def call(self, method, params, deadline=None):
                if method == "trace_filter":
                    return []
                if method == "eth_getTransactionReceipt":
                    return {"logs": []}
                raise AssertionError((method, params))

            def batch(self, calls):
                return []

        r = {"creator": creator_addr, "chain": "base", "launch": {"block_time_s": 1.0},
             "market": {"pairs": [pool], "pairs_any": [pool]}, "notes": [], "extra_flags": []}
        creator.add_evm_creator_checks(cc, FakeRpc(), r, token, create_tx, 100, 1700000000, 200, 1, 1_000_000.0, logs)
        self.assertTrue(any("moved" in x and other in x for x in r["extra_flags"]), r["extra_flags"])
        self.assertFalse(any("sold" in x for x in r["extra_flags"]), r["extra_flags"])

    def v4_exit(self, pool_event):
        # Base coin with no DexScreener pools: the creator sent 40% to Uniswap v4's PoolManager 5 s after launch (Nov 16 audit)
        creator_addr = "0x1111111111111111111111111111111111111111"
        manager = cc.V4_POOL_MANAGERS["base"]
        token = "0x9999999999999999999999999999999999999999"
        create_tx = "0x" + "a" * 64
        add_tx = "0x" + "d" * 64

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [
            {"blockNumber": "0x64", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": create_tx,
             "topics": [cc.TRANSFER, topic(cc.ZERO), topic(creator_addr)], "data": hex(1_000_000)},
            {"blockNumber": "0x65", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": add_tx,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(manager)], "data": hex(400_000)},
        ]
        receipt = {"logs": [logs[1], {"address": manager, "topics": [pool_event, "0x" + "e" * 64], "data": "0x"}]}

        class FakeRpc(CallOnceRpc):
            def block_ts(self, n):
                return {100: 1700000000, 101: 1700000005}[n]

            def call(self, method, params, deadline=None):
                if method == "trace_filter":  # the creator-history step that follows
                    return []
                assert method == "eth_getTransactionReceipt" and params == [add_tx]
                return receipt

            def batch(self, calls):
                return []

        r = {"creator": creator_addr, "chain": "base", "market": None, "notes": [], "extra_flags": []}
        creator.add_evm_creator_checks(cc, FakeRpc(), r, token, create_tx, 100, 1700000000, 200, 1, 1_000_000.0, logs)
        return r["extra_flags"]

    def test_evm_v4_liquidity_add_is_not_a_creator_exit(self):
        self.assertEqual(self.v4_exit(cc.MODIFY_V4), [])

    def test_evm_v4_swap_into_the_pool_manager_is_still_a_sale(self):
        flags = self.v4_exit(cc.SWAP_V4)
        self.assertFalse(any("moved" in x for x in flags), flags)

    def creator_move(self, moved):
        # Base coin, Nov 17: the creator kept 40% and moved 0.01% to another wallet; the verdict led with it
        creator_addr = "0x1111111111111111111111111111111111111111"
        other = "0x3333333333333333333333333333333333333333"
        create_tx = "0x" + "a" * 64

        def topic(addr):
            return "0x" + "0" * 24 + addr[2:]

        logs = [
            {"blockNumber": "0x64", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": create_tx,
             "topics": [cc.TRANSFER, topic(cc.ZERO), topic(creator_addr)], "data": hex(400_000)},
            {"blockNumber": "0x65", "transactionIndex": "0x0", "logIndex": "0x0", "transactionHash": "0x" + "d" * 64,
             "topics": [cc.TRANSFER, topic(creator_addr), topic(other)], "data": hex(moved)},
        ]

        class FakeRpc(CallOnceRpc):
            def block_ts(self, n):
                return {100: 1700000000, 101: 1700006300}[n]

            def call(self, method, params, deadline=None):
                if method == "trace_filter":
                    return []
                raise AssertionError((method, params))

            def batch(self, calls):
                return []

        r = {"creator": creator_addr, "chain": "base", "market": None, "notes": [], "extra_flags": [],
             "launch": {"block_time_s": 1.0}}
        creator.add_evm_creator_checks(cc, FakeRpc(), r, "0x" + "9" * 40, create_tx, 100, 1700000000, 200, 1,
                                       1_000_000.0, logs)
        return r, cc.verdict.main_verdict(r["extra_flags"] + ["Creator wallet holds 40.0% of supply."])

    def test_creator_move_under_1_percent_is_a_note_not_the_main_risk(self):
        r, verdict = self.creator_move(100)  # 0.01% of supply
        self.assertFalse(verdict.startswith("Main risk: the creator sold or moved"), verdict)
        self.assertFalse(any("moved" in x for x in r["extra_flags"]), r["extra_flags"])
        self.assertTrue(any("moved 0.01%" in x and "isn't a flag" in x for x in r["notes"]), r["notes"])

    def test_creator_move_of_5_percent_still_leads(self):
        r, verdict = self.creator_move(50_000)  # 5% of supply
        self.assertTrue(verdict.startswith("Main risk: the creator sold or moved"), verdict)
        self.assertTrue(any("moved 5.00%" in x for x in r["extra_flags"]), r["extra_flags"])

    def test_solana_history_public_rpc_tells_how_to_fix(self):
        def failing_call(method, params):
            raise RuntimeError("method not found")

        cant = creator.add_solana_creator_checks(
            cc, failing_call, "https://api.mainnet-beta.solana.com", {"notes": [], "extra_flags": []},
            "mint", "creator", 1700000000, 1000.0, []
        )
        self.assertTrue(any("HELIUS_API_KEY" in x for x in cant), cant)

    def test_exit_errors_are_reported_not_silent(self):
        saved = creator.creator_exit_solana
        creator.creator_exit_solana = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
        try:
            cant = creator.add_solana_creator_checks(
                cc,
                lambda m, p: {"data": [], "paginationToken": None},
                "https://mainnet.helius-rpc.com/?api-key=test",
                {"notes": [], "extra_flags": []},
                "mint",
                "creator",
                1700000000,
                1000.0,
                [],
            )
        finally:
            creator.creator_exit_solana = saved
        self.assertTrue(any("Creator exit check couldn't finish: RuntimeError" in x for x in cant), cant)

    def test_evm_exit_errors_are_reported_not_silent(self):
        saved = creator.creator_exit_evm
        creator.creator_exit_evm = lambda *a, **k: (_ for _ in ()).throw(ValueError("bad"))

        class FakeRpc(CallOnceRpc):
            def call(self, method, params, deadline=None):
                if method == "trace_filter":
                    return []
                raise AssertionError((method, params))

            def batch(self, calls):
                return []

        try:
            r = {"creator": "0x1111111111111111111111111111111111111111", "chain": "base",
                 "launch": {"block_time_s": 1.0}, "market": {"pairs": []}, "notes": [], "extra_flags": []}
            cant = creator.add_evm_creator_checks(
                cc, FakeRpc(), r, "0x9999999999999999999999999999999999999999",
                "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                100, 1700000000, 200, 1, 1000.0, []
            )
        finally:
            creator.creator_exit_evm = saved
        self.assertTrue(any("Creator exit check couldn't finish: ValueError" in x for x in cant), cant)

    def history_cant(self, trace_error):
        class FakeRpc(CallOnceRpc):
            def call(self, method, params, deadline=None):
                if method == "trace_filter":
                    raise RuntimeError(trace_error)
                raise AssertionError((method, params))

        r = {"creator": "0x1111111111111111111111111111111111111111", "chain": "base",
             "launch": {"block_time_s": 1.0}, "market": {"pairs": []}, "notes": [], "extra_flags": []}
        cant = creator.add_evm_creator_checks(
            cc, FakeRpc(), r, "0x9999999999999999999999999999999999999999",
            "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            100, 1700000000, 200, 1, 1000.0, []
        )
        return [x for x in cant if x.startswith("Creator history")]

    def test_history_without_publicnode_token_names_the_variable(self):
        cant = self.history_cant('{"code":403,"message":"Archive requests require a personal token. Get one free"}')
        self.assertEqual(cant, ["Creator history wasn't checked: it needs archive data; "
                                "set PUBLICNODE_TOKEN (free at allnodes.com/publicnode)."])

    def test_history_block_range_limit_is_plain(self):
        cant = self.history_cant("trace_filter: {'code': -32000, 'message': "
                                 "'Block range too large; currently limited to 100 blocks'}")
        self.assertEqual(cant, ["Creator history wasn't read: the provider limits this lookup to 100 blocks at a time."])

    def test_unsupported_trace_filter_is_classified_before_retry_deadline(self):
        rpc = cc.Rpc("unused", 1_000, 1)
        rpc._request = lambda url, body, **kwargs: {
            "error": {"code": -32601, "message": "method not found"},
        }
        r = {"creator": "creator", "chain": "base", "launch": {"block_time_s": 1.0},
             "market": {"pairs": []}, "notes": [], "extra_flags": []}

        with mock.patch.object(creator, "MAX_HISTORY_SECONDS", 0.01):
            cant = creator.add_evm_creator_history(
                cc, rpc, r, "token", 100, 1700000000, 200,
            )

        self.assertEqual(cant, [
            "Creator history on this EVM chain wasn't checked because this RPC has no trace API; "
            "set RPC_<CHAIN> to a tracing endpoint.",
        ])
        self.assertEqual(rpc.request_count, 1)

    def test_evm_history_trace_range_is_bounded_and_has_a_deadline(self):
        seen = {}

        class FakeRpc(CallOnceRpc):
            def call(self, method, params, deadline=None):
                seen.update(method=method, params=params, deadline=deadline)
                return []

        stop = 10**12
        launches, partial = creator._evm_history_launches(
            cc, FakeRpc(), "0x" + "11" * 20, "0x" + "99" * 20,
            3_000_000, 5_000_000, 1700000000, 2.0, stop,
        )
        trace_filter = seen["params"][0]
        span = int(creator.HISTORY_WINDOW_DAYS * 86400 / 2.0)
        self.assertEqual((trace_filter["fromBlock"], trace_filter["toBlock"]),
                         (hex(3_000_000 - span), hex(3_000_000 + span)))
        self.assertEqual(seen["deadline"], stop)
        self.assertEqual((launches, partial), ([], None))

    def test_evm_history_timeout_is_a_couldnt_check_note(self):
        class FakeRpc(CallOnceRpc):
            def call(self, method, params, deadline=None):
                raise TimeoutError("RPC deadline reached")

        r = {"creator": "0x" + "11" * 20, "chain": "base", "launch": {"block_time_s": 1.0},
             "market": {"pairs": []}, "notes": [], "extra_flags": []}
        cant = creator.add_evm_creator_history(
            cc, FakeRpc(), r, "0x" + "99" * 20, 100, 1700000000, 200,
        )
        self.assertEqual(cant, ["Creator history check couldn't finish: timed out after 45 seconds."])

    def test_evm_creator_funding_self_seed_and_throwaway(self):
        creator_addr = "0x" + "11" * 20
        funder = "0x" + "22" * 20
        funder_funder = "0x" + "33" * 20
        buyers = ["0x" + f"{i:040x}" for i in range(1, 5)]
        saved = cc.first_funders

        def fake_first_funders(rpc, wallets, t0, end, bt, r, budget_s=None, lookback_days=None):
            wallet = wallets[0]
            if wallet == creator_addr:
                r.setdefault("launch", {}).setdefault("funding_details", {})[wallet] = {
                    "funder": funder, "how": "direct native transfer", "block": 90,
                }
                return [(funder, wallet)], 0
            if wallet == funder:
                r.setdefault("launch", {}).setdefault("funding_details", {})[wallet] = {
                    "funder": funder_funder, "how": "direct native transfer", "block": 80,
                }
                return [(funder_funder, wallet)], 0
            raise AssertionError(wallet)

        class FakeRpc(CallOnceRpc):
            def block_ts(self, block):
                return 1700000000 - (100 - block) * 600

            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount":
                    return "0x5"
                if method == "trace_filter":
                    source = params[0]["fromAddress"][0]
                    if source == creator_addr:
                        return []
                    raise AssertionError(source)
                raise AssertionError((method, params))

            def batch(self, calls, deadline=None):
                return ["0x1" for method, params in calls]

        cc.first_funders = fake_first_funders
        try:
            r = {"creator": creator_addr, "chain": "base", "launch": {"block_time_s": 600},
                 "market": {"pairs": []}, "notes": [], "extra_flags": []}
            cant = creator.add_evm_creator_checks(
                cc, FakeRpc(), r, "0x" + "99" * 20, "0x" + "aa" * 32,
                100, 1700000000, 200, 1, 1_000_000.0, [],
                early_funders=[(funder, buyers[0]), (funder, buyers[1]),
                               (funder_funder, buyers[2]), ("0x" + "44" * 20, buyers[3])],
            )
        finally:
            cc.first_funders = saved

        self.assertEqual(r["creator_funding"], {
            "funder": funder,
            "funder_of_funder": funder_funder,
            "how": "direct native transfer",
            "block": 90,
        })
        self.assertTrue(any(x.startswith("The creator's funder and its funder also funded 3 of 4 first-window buyers")
                            and "self-seeding" in x for x in r["extra_flags"]), r["extra_flags"])
        self.assertTrue(any("Throwaway creator: funded 1.7 h before launch, 5 txs total" in x
                            for x in r["notes"]), r["notes"])
        self.assertEqual(cant, [])


class SelfSeedThresholds(unittest.TestCase):
    CREATOR = "0x" + "10" * 20
    HOP1 = "0x" + "20" * 20
    HOP2 = "0x" + "30" * 20
    BUYERS = ["0x" + f"{i:040x}" for i in range(1, 5)]

    def report(self):
        return {
            "chain": "base",
            "creator": self.CREATOR,
            "creator_funding": {
                "funder": self.HOP1,
                "funder_of_funder": self.HOP2,
                "how": "direct native transfer",
                "block": 100,
            },
            "launch": {"early_buyers": 4},
            "notes": [],
            "extra_flags": [],
        }

    def run_check(self, sends, buys=None, nonces=None):
        nonces = nonces or {}

        class FakeRpc(CallOnceRpc):
            def batch(inner, calls, deadline=None):
                return [hex(nonces.get(params[0], 10)) for method, params in calls]

        r = self.report()
        creator.add_self_seed_check(
            cc, FakeRpc(), r, sends, buys or {wallet: 1.0 for funder, wallet in sends}, 1_000.0
        )
        return r

    def test_one_hop2_overlap_is_note_not_flag(self):
        r = self.run_check([(self.HOP2, self.BUYERS[0])])
        self.assertEqual(r["extra_flags"], [])
        self.assertTrue(any("funder's funder" in note and "1 of 4" in note for note in r["notes"]), r["notes"])

    def test_three_hop2_overlaps_flag_with_correct_attribution(self):
        r = self.run_check([(self.HOP2, wallet) for wallet in self.BUYERS[:3]])
        self.assertTrue(r["extra_flags"][0].startswith(
            "The creator's funder's funder also funded 3 of 4 first-window buyers"
        ), r["extra_flags"])
        self.assertEqual(cc.verdict.flag_codes(r["extra_flags"])[0]["code"], "SELF_SEED")

    def test_one_overlap_can_flag_at_cluster_share(self):
        r = self.run_check([(self.HOP1, self.BUYERS[0])], {self.BUYERS[0]: 6.0})
        self.assertTrue(any("self-seeding" in flag for flag in r["extra_flags"]), r)

    def test_exchange_scale_and_known_infra_sources_are_notes_not_self_seed(self):
        cc.KNOWN_INFRA["base"][self.HOP2] = "Known bridge"
        try:
            sends = [(self.HOP1, wallet) for wallet in self.BUYERS[:3]]
            sends += [(self.HOP2, wallet) for wallet in self.BUYERS[:3]]
            r = self.run_check(sends, nonces={self.HOP1: cc.EXCHANGE_NONCE, self.HOP2: 10})
        finally:
            cc.KNOWN_INFRA["base"].pop(self.HOP2)
        self.assertEqual(r["extra_flags"], [])
        self.assertTrue(any(self.HOP1 in note and "20,000" in note for note in r["notes"]), r["notes"])
        self.assertTrue(any(self.HOP2 in note and "Known bridge" in note for note in r["notes"]), r["notes"])


if __name__ == "__main__":
    unittest.main()
