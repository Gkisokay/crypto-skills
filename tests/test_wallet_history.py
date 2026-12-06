import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import wallet_history  # noqa: E402


def addr(byte):
    return "0x" + f"{byte:02x}" * 20


class EvmWalletHistory(unittest.TestCase):
    WALLET = addr(1)

    class Rpc:
        batch_size = 20

        def __init__(self, tx_blocks, archive=True, head=100):
            self.tx_blocks = tx_blocks
            self.archive = archive
            self.head = max([head] + tx_blocks)
            self.batch_calls = []
            self.single_calls = []
            self._in_batch = False

        def call(self, method, params, deadline=None):
            if not self._in_batch:
                self.single_calls.append((method, params))
            if method == "eth_blockNumber":
                return hex(self.head)
            if method == "eth_getTransactionCount":
                if params[1] == "latest":
                    return hex(len(self.tx_blocks))
                if not self.archive:
                    raise RuntimeError("historical state unavailable")
                block = int(params[1], 16)
                return hex(sum(tx_block <= block for tx_block in self.tx_blocks))
            if method == "eth_getBlockByNumber":
                block = int(params[0], 16)
                txs = []
                for nonce, tx_block in enumerate(self.tx_blocks):
                    if tx_block == block:
                        txs.append({
                            "from": EvmWalletHistory.WALLET,
                            "to": None if nonce == 1 else addr(9),
                            "nonce": hex(nonce),
                            "value": hex(nonce + 1),
                            "input": "0x12345678abcdef",
                            "hash": "0x" + f"{nonce + 1:02x}" * 32,
                        })
                return {"timestamp": hex(1_700_000_000 + block), "transactions": txs}
            if method == "eth_getTransactionReceipt":
                return {"contractAddress": addr(8)}
            raise AssertionError((method, params))

        def batch(self, calls, deadline=None):
            self.batch_calls.append(calls)
            self._in_batch = True
            try:
                return [self.call(method, params, deadline=deadline) for method, params in calls]
            finally:
                self._in_batch = False

    def test_batched_nonce_search_finds_exact_blocks_with_shared_blocks_and_long_gaps(self):
        state = {}
        rpc = self.Rpc([2, 2, 5_000_000, 9_999_999], head=10_000_000)
        got = wallet_history.evm_sent_transactions(rpc, self.WALLET, state=state)
        self.assertEqual([row["block"] for row in got], [2, 2, 5_000_000, 9_999_999])
        self.assertEqual([row["nonce"] for row in got], [0, 1, 2, 3])
        self.assertEqual(got[1]["creates"], addr(8))
        self.assertEqual(got[0]["input4"], "0x12345678")
        self.assertFalse(any(method == "eth_getTransactionCount" and params[1] != "latest"
                             for method, params in rpc.single_calls))
        self.assertEqual(
            sum(any(method == "eth_getBlockByNumber" for method, _ in calls) for calls in rpc.batch_calls),
            1,
        )
        self.assertFalse(state["capped"])

    def test_nonce_search_batch_round_trips_are_logarithmic_in_block_span(self):
        tx_blocks = [250_000 * (nonce + 1) for nonce in range(40)]
        rpc = self.Rpc(tx_blocks, head=10_000_000)
        got = wallet_history.evm_sent_transactions(rpc, self.WALLET)
        nonce_rounds = [
            calls for calls in rpc.batch_calls
            if any(method == "eth_getTransactionCount" and params[1] != "latest"
                   for method, params in calls)
        ]
        self.assertEqual([row["block"] for row in got], tx_blocks)
        self.assertLess(len(nonce_rounds), 15)
        self.assertFalse(any(method == "eth_getTransactionCount" and params[1] != "latest"
                             for method, params in rpc.single_calls))

    def test_newest_40_are_returned_and_cap_is_stated(self):
        state = {}
        got = wallet_history.evm_sent_transactions(self.Rpc(list(range(1, 46))), self.WALLET, state=state)
        self.assertEqual(len(got), wallet_history.WALLET_TX_CAP)
        self.assertEqual((got[0]["nonce"], got[-1]["nonce"]), (5, 44))
        self.assertTrue(state["capped"])

    def test_deadline_stops_without_an_rpc_call(self):
        state = {}
        got = wallet_history.evm_sent_transactions(
            self.Rpc([10]), self.WALLET, deadline=0, state=state, clock=lambda: 1,
        )
        self.assertEqual(got, [])
        self.assertIn("deadline", state["cant_check"][0])

    def test_no_archive_nonce_history_is_reported_plainly(self):
        import launch_check

        class PrunedRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] != "latest":
                    raise launch_check.PrunedState("historical state unavailable")
                return super().call(method, params, deadline=deadline)

        state = {}
        rpc = PrunedRpc([10])
        got = wallet_history.evm_sent_transactions(rpc, self.WALLET, state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["cant_check"], [wallet_history.NO_ARCHIVE])
        self.assertEqual(
            sum(any(method == "eth_getTransactionCount" and params[1] != "latest"
                    for method, params in calls) for calls in rpc.batch_calls),
            1,
        )
        self.assertFalse(any(method == "eth_getTransactionCount" and params[1] != "latest"
                             for method, params in rpc.single_calls))

    def test_runtime_nonce_history_failure_is_not_called_pruned(self):
        state = {}
        got = wallet_history.evm_sent_transactions(self.Rpc([10], archive=False), self.WALLET, state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["cant_check"], ["couldn't check: nonce history read failed: historical state unavailable"])

    def test_head_pinned_nonce_failure_returns_a_note(self):
        class FailedHeadRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount":
                    raise RuntimeError("head nonce unavailable")
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(FailedHeadRpc([10]), self.WALLET, head=100, state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["cant_check"], ["couldn't check: nonce history read failed: head nonce unavailable"])

    def test_deadline_mid_refinement_returns_already_pinned_transaction(self):
        class DeadlineRpc(self.Rpc):
            def __init__(self):
                super().__init__([1, 10], head=10)
                self.historical_batches = 0

            def batch(self, calls, deadline=None):
                if any(method == "eth_getTransactionCount" and params[1] != "latest"
                       for method, params in calls):
                    self.historical_batches += 1
                    if self.historical_batches == 2:
                        raise TimeoutError("wallet history deadline reached")
                return super().batch(calls, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(DeadlineRpc(), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertTrue(state["capped"])
        self.assertIn("deadline reached", state["cant_check"][0])

    def test_call_cap_fetching_receipt_keeps_known_deployment_row(self):
        class CappedReceiptRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    raise TimeoutError("wallet history call cap reached")
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(CappedReceiptRpc([99, 100]), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [1])
        self.assertIsNone(got[0]["creates"])
        self.assertTrue(state["capped"])

    def test_runtime_error_fetching_receipt_keeps_known_deployment_row(self):
        class FailedReceiptRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    raise RuntimeError("receipt unavailable")
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(FailedReceiptRpc([99, 100]), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [1])
        self.assertIsNone(got[0]["creates"])
        self.assertTrue(any("receipt unavailable" in note for note in state["cant_check"]))

    def test_runtime_error_fetching_blocks_returns_rows_from_prior_batch(self):
        class PartialBlockRpc(self.Rpc):
            batch_size = 1

            def call(self, method, params, deadline=None):
                if method == "eth_getBlockByNumber" and int(params[0], 16) == 10:
                    raise RuntimeError("block unavailable")
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(PartialBlockRpc([1, 10], head=10), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertTrue(any("block unavailable" in note for note in state["cant_check"]))

    def test_supplied_head_uses_nonce_at_that_head_not_newer_latest_state(self):
        class AdvancedHeadRpc(self.Rpc):
            def __init__(self):
                super().__init__([10, 101], head=101)

        state = {}
        got = wallet_history.evm_sent_transactions(AdvancedHeadRpc(), self.WALLET, head=100, state=state)
        self.assertEqual([(row["nonce"], row["block"]) for row in got], [(0, 10)])
        self.assertFalse(any("pinned nonce" in note for note in state["cant_check"]))

    def test_missing_transaction_for_pinned_nonce_is_reported(self):
        class MissingRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getBlockByNumber":
                    block = int(params[0], 16)
                    return {"timestamp": hex(block), "transactions": []}
                return super().call(method, params, deadline=deadline)

        state = {}
        self.assertEqual(wallet_history.evm_sent_transactions(MissingRpc([10]), self.WALLET, state=state), [])
        self.assertTrue(any("pinned nonce" in note for note in state["cant_check"]))

    def test_type_4_authorization_nonce_is_silently_consumed(self):
        class AuthorizationRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getBlockByNumber":
                    block = int(params[0], 16)
                    return {"timestamp": hex(block), "transactions": [{
                        "from": EvmWalletHistory.WALLET,
                        "to": addr(9),
                        "nonce": "0x0",
                        "value": "0x1",
                        "input": "0x",
                        "hash": "0x" + "01" * 32,
                        "type": "0x4",
                        "authorizationList": [{"nonce": "0x1"}],
                    }]}
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(
            AuthorizationRpc([10, 10]), self.WALLET, state=state,
        )
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertEqual(state["cant_check"], [])

    def test_null_authorization_list_does_not_crash_resolution(self):
        class NullAuthorizationRpc(self.Rpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getBlockByNumber":
                    block = int(params[0], 16)
                    return {"timestamp": hex(block), "transactions": [{
                        "from": EvmWalletHistory.WALLET,
                        "to": addr(9),
                        "nonce": "0x0",
                        "value": "0x1",
                        "input": "0x",
                        "hash": "0x" + "01" * 32,
                        "type": "0x4",
                        "authorizationList": None,
                    }]}
                return super().call(method, params, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(
            NullAuthorizationRpc([10, 10]), self.WALLET, state=state,
        )
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertTrue(any("pinned nonce" in note for note in state["cant_check"]))

    def test_later_pruned_round_returns_pinned_rows_with_note(self):
        import launch_check

        class PrunedRpc(self.Rpc):
            def __init__(self):
                super().__init__([1, 10], head=10)
                self.historical_batches = 0

            def batch(self, calls, deadline=None):
                if any(method == "eth_getTransactionCount" and params[1] != "latest"
                       for method, params in calls):
                    self.historical_batches += 1
                    if self.historical_batches == 2:
                        raise launch_check.PrunedState("historical state unavailable")
                return super().batch(calls, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(PrunedRpc(), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertEqual(state["cant_check"], [wallet_history.NO_ARCHIVE])

    def test_later_runtime_nonce_failure_keeps_rows_with_generic_note(self):
        class FailedRpc(self.Rpc):
            def __init__(self):
                super().__init__([1, 10], head=10)
                self.historical_batches = 0

            def batch(self, calls, deadline=None):
                if any(method == "eth_getTransactionCount" and params[1] != "latest"
                       for method, params in calls):
                    self.historical_batches += 1
                    if self.historical_batches == 2:
                        raise RuntimeError("nonce backend failed")
                return super().batch(calls, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(FailedRpc(), self.WALLET, state=state)
        self.assertEqual([row["nonce"] for row in got], [0])
        self.assertEqual(state["cant_check"], ["couldn't check: nonce history read failed: nonce backend failed"])
        self.assertTrue(state["capped"])

    def test_later_nonce_failure_is_capped_even_before_any_nonce_is_pinned(self):
        class FailedRpc(self.Rpc):
            def __init__(self):
                super().__init__([99], head=100)
                self.historical_batches = 0

            def batch(self, calls, deadline=None):
                if any(method == "eth_getTransactionCount" and params[1] != "latest"
                       for method, params in calls):
                    self.historical_batches += 1
                    if self.historical_batches == 2:
                        raise RuntimeError("nonce backend failed")
                return super().batch(calls, deadline=deadline)

        state = {}
        got = wallet_history.evm_sent_transactions(FailedRpc(), self.WALLET, state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["cant_check"], ["couldn't check: nonce history read failed: nonce backend failed"])
        self.assertTrue(state["capped"])

    class NullProbeRpc(Rpc):
        def __init__(self, tx_blocks, null_blocks, head=100):
            super().__init__(tx_blocks, head=head)
            self.null_blocks = null_blocks

        def call(self, method, params, deadline=None):
            if method == "eth_getTransactionCount" and params[1] != "latest" and (
                    self.null_blocks is None or int(params[1], 16) in self.null_blocks):
                return None
            return super().call(method, params, deadline=deadline)

    def test_null_nonce_probe_is_not_read_as_zero(self):
        state = {}
        rpc = self.NullProbeRpc([2, 50], null_blocks={11})
        got = wallet_history.evm_sent_transactions(rpc, self.WALLET, state=state)
        truth = {0: 2, 1: 50}
        self.assertTrue(all(truth[row["nonce"]] == row["block"] for row in got))
        self.assertEqual(state["cant_check"],
                         [f"couldn't check: nonce history read failed: {wallet_history.NO_NONCE}"])

    def test_all_null_nonce_probes_return_a_note(self):
        state = {}
        rpc = self.NullProbeRpc([2, 50], null_blocks=None)
        got = wallet_history.evm_sent_transactions(rpc, self.WALLET, state=state)
        self.assertEqual(got, [])
        self.assertEqual(state["cant_check"],
                         [f"couldn't check: nonce history read failed: {wallet_history.NO_NONCE}"])
        self.assertFalse(state["capped"])

    def test_type_error_is_not_retried_without_deadline(self):
        class TypeErrorRpc(self.Rpc):
            def __init__(self):
                super().__init__([10])
                self.latest_calls = 0

            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount" and params[1] == hex(100):
                    self.latest_calls += 1
                    raise TypeError("bad params")
                return super().call(method, params, deadline=deadline)

        rpc = TypeErrorRpc()
        with self.assertRaises(TypeError):
            wallet_history.evm_sent_transactions(rpc, self.WALLET, head=100)
        self.assertEqual(rpc.latest_calls, 1)


class SolanaWalletHistory(unittest.TestCase):
    WALLET = "Creator11111111111111111111111111111111111"

    def test_newest_40_transfers_and_program_invocations_are_bounded_and_counted(self):
        calls = []

        def call(method, params):
            calls.append((method, params))
            if method == "getSignaturesForAddress":
                return [{"signature": f"sig{i}", "slot": 100 - i, "blockTime": 2_000 - i} for i in range(41)]
            if method == "getTransaction":
                i = int(params[0][3:])
                return {
                    "slot": 100 - i,
                    "blockTime": 2_000 - i,
                    "transaction": {"message": {"accountKeys": [
                        {"pubkey": self.WALLET, "signer": True},
                    ], "instructions": [
                        {"program": "system", "programId": "11111111111111111111111111111111",
                         "parsed": {"type": "transfer", "info": {
                             "source": self.WALLET, "destination": "Receiver111111111111111111111111111111111", "lamports": 5,
                         }}},
                        {"programId": "Program1111111111111111111111111111111111"},
                    ]}},
                    "meta": {"preBalances": [100], "postBalances": [95]},
                }
            raise AssertionError((method, params))

        state = {}
        got = wallet_history.solana_sent_transactions(call, self.WALLET, state=state)
        self.assertEqual(len(got), wallet_history.WALLET_TX_CAP)
        self.assertEqual(got[0]["transfers"][0]["lamports"], 5)
        self.assertIn("Program1111111111111111111111111111111111", got[0]["programs"])
        self.assertTrue(state["capped"])
        self.assertFalse(state["budget_capped"])
        self.assertEqual(state["calls"], 41)
        self.assertEqual(len(calls), 41)

    def test_timeout_returns_rows_already_read_with_note(self):
        def call(method, params):
            if method == "getSignaturesForAddress":
                return [{"signature": "sig1"}, {"signature": "sig2"}]
            if params[0] == "sig2":
                raise TimeoutError("deadline reached")
            return {
                "slot": 1,
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": self.WALLET, "signer": True},
                ], "instructions": []}},
                "meta": {"preBalances": [10], "postBalances": [9]},
            }

        state = {}
        got = wallet_history.solana_sent_transactions(call, self.WALLET, state=state)
        self.assertEqual([row["signature"] for row in got], ["sig1"])
        self.assertTrue(any("deadline reached" in note for note in state["cant_check"]))

    def test_runtime_error_returns_rows_already_read_with_note(self):
        def call(method, params):
            if method == "getSignaturesForAddress":
                return [{"signature": "sig1"}, {"signature": "sig2"}]
            if params[0] == "sig2":
                raise RuntimeError("rate limited")
            return {
                "slot": 1,
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": self.WALLET, "signer": True},
                ], "instructions": []}},
                "meta": {"preBalances": [10], "postBalances": [9]},
            }

        state = {}
        got = wallet_history.solana_sent_transactions(call, self.WALLET, state=state)
        self.assertEqual([row["signature"] for row in got], ["sig1"])
        self.assertTrue(any("rate limited" in note for note in state["cant_check"]))


if __name__ == "__main__":
    unittest.main()
