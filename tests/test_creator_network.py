import collections
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import creator_network  # noqa: E402
import launch_check as cc  # noqa: E402


def addr(byte):
    return "0x" + f"{byte:02x}" * 20


def tx(nonce, block, to=None, value=0, creates=None, input4="0x12345678"):
    return {
        "nonce": nonce, "block": block, "ts": 1_700_000_000 + block, "to": to, "value": value,
        "input4": input4, "hash": "0x" + f"{nonce + 1:02x}" * 32, "creates": creates,
    }


class FakeRpc:
    batch_size = 20

    def __init__(self, creator, contract, owner, role_account, nonces=None):
        self.creator, self.contract, self.owner, self.role_account = creator, contract, owner, role_account
        self.nonces = nonces or {}

    def call(self, method, params, deadline=None):
        if method == "eth_getBalance":
            block = int(params[1], 16)
            balances = {9: 100 * 10**18, 10: 110 * 10**18, 19: 110 * 10**18, 20: 130 * 10**18}
            return hex(balances[block])
        if method == "eth_getLogs":
            role = "0x" + "11" * 32
            return [{"topics": ["0x2f878811" + "00" * 28, role, "0x" + "00" * 12 + self.role_account[2:]]}]
        if method == "eth_getTransactionReceipt":
            return {"logs": []}
        raise AssertionError((method, params))

    def batch(self, calls, deadline=None):
        out = []
        for method, params in calls:
            if method == "eth_getTransactionCount":
                nonces = {addr(2): 7, addr(3): 8, addr(4): 1, addr(5): cc.EXCHANGE_NONCE, addr(6): 2}
                nonces.update(self.nonces)
                out.append(hex(nonces.get(params[0], 1)))
            elif method == "eth_getCode":
                out.append("0x6000" if params[0] in (addr(5), self.contract) else "0x")
            elif method == "eth_call":
                call = params[0]
                if call.get("gas") != "0x1c9c380":
                    raise AssertionError((method, params))
                data = call["data"]
                if call["to"] == self.contract and data == creator_network.OWNER:
                    out.append("0x" + "00" * 12 + self.owner[2:])
                elif call["to"] == self.contract and data == creator_network.PENDING_OWNER:
                    out.append("0x" + "00" * 32)
                elif call["to"] == self.contract and data == creator_network.GET_MIN_DELAY:
                    out.append(hex(48 * 3600))
                elif call["to"] == self.contract and data in creator_network.ROLE_GETTERS.values():
                    out.append("0x" + "11" * 32 if data == creator_network.ROLE_GETTERS["proposer"] else None)
                elif data.startswith("0x70a08231"):
                    out.append(hex(60 * 10**18))
                else:
                    out.append(None)
            else:
                out.append(self.call(method, params, deadline=deadline))
        return out

    def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
        return self.call("eth_getLogs", [dict(flt, fromBlock=hex(frm), toBlock=hex(to))]), True


class CreatorNetworkTests(unittest.TestCase):
    CREATOR = addr(1)
    HOP1 = addr(2)
    HOP2 = addr(3)
    FRESH = addr(4)
    RELAY = addr(5)
    EARLY = addr(6)
    CONTRACT = addr(7)
    BUSY_FUNDED = addr(8)

    def histories(self):
        return {
            self.CREATOR: [
                tx(0, 10, addr(20)), tx(1, 20, addr(20)),
                tx(2, 21, self.HOP1, 60 * 10**18), tx(3, 22, self.HOP2, 67 * 10**17),
                tx(4, 23, self.FRESH, 164 * 10**18), tx(5, 24, self.EARLY, 2 * 10**18),
            ],
            self.HOP1: [tx(0, 30, creates=self.CONTRACT)], self.HOP2: [],
            self.FRESH: [tx(0, 25, self.RELAY, 164 * 10**18)], self.EARLY: [],
        }

    def report(self):
        return {
            "chain": "elysium", "creator": self.CREATOR,
            "creator_funding": {"funder": self.HOP1, "funder_of_funder": self.HOP2},
            "clusters": [{"funder": self.EARLY, "wallets": [addr(30), addr(31), addr(32)]}],
            "market": {"pairs": []}, "extra_flags": [], "notes": [],
        }

    def test_claims_sends_labels_fresh_hop_and_related_contract_roles(self):
        histories = self.histories()

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)
        network = r["creator_network"]
        self.assertEqual(len(network["claims"]), 2)
        self.assertEqual(network["fees_claimed"], 30.0)
        labels = {row["to"]: row["label"] for row in network["sends"]}
        self.assertEqual(labels[self.HOP1], "creator's funder (hop1)")
        self.assertEqual(labels[self.HOP2], "funder's funder (hop2)")
        self.assertEqual(labels[self.EARLY], "early-buyer funder")
        fresh = next(row for row in network["sends"] if row["to"] == self.FRESH)
        self.assertEqual(fresh["label"], "fresh wallet")
        self.assertEqual(fresh["next_hop"][0]["label"], "likely a bridge, relay or exchange")
        related = network["related_contracts"][0]
        self.assertEqual(related["address"], self.CONTRACT)
        self.assertEqual(related["owner"], self.HOP1)
        self.assertEqual(related["min_delay"], 48 * 3600)
        self.assertEqual(related["roles"]["proposer"], [self.HOP2])
        fee_flag = next(x for x in r["extra_flags"] if x.startswith("The creator sent"))
        self.assertIn("sent 68.7 HYPE to its funding wallets after claiming 30 HYPE in fees", fee_flag)
        self.assertNotIn("68.7 HYPE of claimed fees", fee_flag)
        self.assertTrue(any("holds 6.0%" in x for x in r["extra_flags"]), r["extra_flags"])
        self.assertEqual(sum(network["calls_by_step"].values()), network["calls"])
        self.assertIn("wallet_histories", network["calls_by_step"])
        self.assertIn("role_logs", network["calls_by_step"])
        line = creator_network.card_lines(r)[0]
        self.assertIn("Creator network", line)
        self.assertIn("looks like fee claims", line)
        self.assertIn("calls by step:", line)
        self.assertIn("wallet_profiles=", line)
        self.assertIn("role_logs=", line)
        self.assertIn("150 s", line)
        self.assertIn("calls", line)

    def test_openzeppelin_role_getters_map_every_granted_role(self):
        expected_selectors = {
            "proposer": "0x8f61f4f5",
            "canceller": "0xb08e51c0",
            "executor": "0x07bd0265",
            "admin": "0x75b238fc",
            "default admin": "0xa217fddf",
        }
        role_hashes = {name: "0x" + f"{i:02x}" * 32 for i, name in enumerate(expected_selectors, 1)}

        class RoleRpc:
            def batch(self, calls, deadline=None):
                answers = []
                for _, params in calls:
                    data = params[0]["data"]
                    name = next((name for name, selector in expected_selectors.items() if selector == data), None)
                    answers.append(
                        role_hashes[name] if name else "0x1" if data == creator_network.GET_MIN_DELAY else None
                    )
                return answers

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                return [{"address": CreatorNetworkTests.CONTRACT, "topics": [
                    "0x2f878811" + "00" * 28,
                    role_hashes[name],
                    "0x" + "00" * 12 + addr(i + 20)[2:],
                ]} for i, name in enumerate(expected_selectors)], True

        self.assertEqual(creator_network.ROLE_GETTERS, expected_selectors)
        details, error = creator_network._read_contracts(
            RoleRpc(),
            {self.CONTRACT: {
                "block": 10, "deployment_block": 10,
                "deployer": self.CREATOR, "callers": [],
            }},
            {addr(i + 20): "wallet" for i in range(len(expected_selectors))}, 100,
        )
        self.assertIsNone(error)
        self.assertEqual(
            details[self.CONTRACT]["roles"],
            {name: [addr(i + 20)] for i, name in enumerate(expected_selectors)},
        )

    def test_sparse_role_log_scan_keeps_contract_findings_with_fewer_calls(self):
        role = "0x" + "11" * 32
        candidates = {
            self.CONTRACT: {
                "block": 10, "deployment_block": 10,
                "deployer": self.CREATOR, "callers": [],
            },
        }
        labels = {self.HOP2: "funder's funder"}

        class SparseRoleRpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                answers = []
                for _, params in calls:
                    data = params[0]["data"]
                    if data == creator_network.OWNER:
                        answers.append("0x" + "00" * 32)
                    elif data == creator_network.PENDING_OWNER:
                        answers.append("0x" + "00" * 32)
                    elif data == creator_network.GET_MIN_DELAY:
                        answers.append("0x1")
                    elif data == creator_network.ROLE_GETTERS["proposer"]:
                        answers.append(role)
                    else:
                        answers.append(None)
                return answers

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None,
                     retry_charge=None, chunk=None):
                span = to - frm + 1
                calls = (span + (chunk or 10) - 1) // (chunk or 10)
                if charge is not None:
                    charge(calls)
                return [{
                    "address": CreatorNetworkTests.CONTRACT,
                    "topics": [
                        creator_network.ROLE_GRANTED_TOPIC, role,
                        "0x" + "00" * 12 + CreatorNetworkTests.HOP2[2:],
                    ],
                }], True

        class LegacyBudgetRpc(creator_network.BudgetRpc):
            def logs(self, flt, frm, to, cap=None):
                return self.rpc.logs(
                    flt, frm, to, cap=cap, deadline=self.deadline, charge=self._take,
                )

        baseline_state = creator_network._blank()
        baseline_rpc = LegacyBudgetRpc(
            SparseRoleRpc(), 1_000, 1_000, baseline_state, clock=lambda: 0,
        )
        baseline, baseline_error = creator_network._read_contracts(
            baseline_rpc, candidates, labels, 100,
        )
        optimized_state = creator_network._blank()
        optimized_rpc = creator_network.BudgetRpc(
            SparseRoleRpc(), 1_000, 1_000, optimized_state, clock=lambda: 0,
        )
        optimized, optimized_error = creator_network._read_contracts(
            optimized_rpc, candidates, labels, 100,
        )

        self.assertIsNone(baseline_error)
        self.assertIsNone(optimized_error)
        self.assertEqual(optimized, baseline)
        self.assertEqual(set(optimized), {self.CONTRACT})
        self.assertEqual(optimized_state["calls_by_step"]["role_logs"], 1)
        self.assertEqual(baseline_state["calls_by_step"]["role_logs"], 10)
        self.assertLess(optimized_state["calls"], baseline_state["calls"])

    def test_failed_eth_call_batch_retries_items_and_keeps_successes(self):
        role_hash = "0x" + "11" * 32

        class OneBadCallRpc:
            def __init__(self):
                self.batches = []

            def batch(self, calls, deadline=None):
                self.batches.append(calls)
                for method, params in calls:
                    if method != "eth_call" or params[0].get("gas") != "0x1c9c380":
                        raise AssertionError((method, params))
                if len(calls) > 1:
                    raise RuntimeError("one item poisoned the batch")
                call = calls[0][1][0]
                if call["data"] == creator_network.OWNER:
                    raise RuntimeError("owner read failed")
                if call["data"] == creator_network.GET_MIN_DELAY:
                    return [hex(48 * 3600)]
                if call["data"] == creator_network.ROLE_GETTERS["proposer"]:
                    return [role_hash]
                if call["data"].startswith("0x70a08231"):
                    return [hex(60)]
                return [None]

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                return [{"address": CreatorNetworkTests.CONTRACT, "topics": [
                    creator_network.ROLE_GRANTED_TOPIC,
                    role_hash,
                    "0x" + "00" * 12 + CreatorNetworkTests.HOP2[2:],
                ]}], True

        rpc = OneBadCallRpc()
        details, error = creator_network._read_contracts(
            rpc, {self.CONTRACT: {"block": 10, "deployer": self.CREATOR, "callers": []}},
            {self.HOP2: "funder's funder"}, 100,
        )
        detail = details[self.CONTRACT]
        self.assertIsNone(detail["owner"])
        self.assertEqual(detail["min_delay"], 48 * 3600)
        self.assertEqual(detail["roles"]["proposer"], [self.HOP2])
        self.assertRegex(str(error), "1 contract reads failed")

    def test_role_failure_keeps_owner_control_and_logs_start_at_earliest_candidate(self):
        first, second = addr(70), addr(71)

        class RoleFailureRpc:
            batch_size = 20

            def __init__(self):
                self.selectors = []
                self.log_range = None

            def batch(self, calls, deadline=None):
                selectors = [params[0]["data"] for _, params in calls]
                self.selectors.extend(selectors)
                if any(selector in creator_network.ROLE_GETTERS.values() for selector in selectors):
                    raise RuntimeError("roles unavailable")
                answers = []
                for _, params in calls:
                    target, selector = params[0]["to"], params[0]["data"]
                    if selector == creator_network.OWNER and target == first:
                        answers.append("0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:])
                    elif selector == creator_network.GET_MIN_DELAY:
                        answers.append("0x1")
                    else:
                        answers.append(None)
                return answers

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                self.log_range = (frm, to)
                raise RuntimeError("logs unavailable")

        rpc = RoleFailureRpc()
        details, error = creator_network._read_contracts(
            rpc,
            {
                first: {"block": 30, "deployment_block": 20, "deployer": self.CREATOR, "callers": []},
                second: {"block": 10, "deployment_block": 10, "deployer": self.HOP1, "callers": []},
            },
            {self.CREATOR: "the creator wallet"}, 100,
        )

        self.assertIn("controlled by", details[first]["found_by"])
        self.assertIsNotNone(error)
        owner_end = max(i for i, selector in enumerate(rpc.selectors)
                        if selector in (creator_network.OWNER, creator_network.PENDING_OWNER))
        delay_start = min(i for i, selector in enumerate(rpc.selectors)
                          if selector == creator_network.GET_MIN_DELAY)
        self.assertLess(owner_end, delay_start)
        self.assertEqual(rpc.log_range, (10, 100))

    def test_role_logs_use_deployment_block_not_later_call_block(self):
        ranges = []

        class Rpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                return ["0x1" if params[0]["data"] == creator_network.GET_MIN_DELAY else None
                        for _, params in calls]

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                ranges.append((frm, to))
                return [], True

        details, error = creator_network._read_contracts(
            Rpc(),
            {self.CONTRACT: {
                "block": 80, "deployment_block": 10, "deployer": self.CREATOR,
                "callers": [self.CREATOR],
            }},
            {self.CREATOR: "the creator wallet"}, 100,
        )
        self.assertIsNone(error)
        self.assertEqual(details[self.CONTRACT]["deployment_block"], 10)
        self.assertEqual(ranges, [(10, 100)])

    def test_role_logs_scan_all_timelocks_once_from_earliest_start(self):
        first, second = addr(72), addr(73)
        scans = []

        class Rpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                return ["0x1" if params[0]["data"] == creator_network.GET_MIN_DELAY else None
                        for _, params in calls]

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                scans.append((flt, frm, to))
                return [], True

        details, error = creator_network._read_contracts(
            Rpc(),
            {
                first: {"block": 40, "deployment_block": 30, "deployer": self.CREATOR, "callers": []},
                second: {"block": 20, "deployment_block": 10, "deployer": self.HOP1, "callers": []},
            },
            {self.CREATOR: "the creator wallet"}, 100,
        )
        self.assertIsNone(error)
        self.assertEqual(set(details), {first, second})
        self.assertEqual(len(scans), 1)
        self.assertEqual(scans[0][0]["address"], [first, second])
        self.assertEqual(scans[0][1:], (10, 100))

    def test_role_log_oserror_keeps_contract_details(self):
        class Rpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                answers = []
                for _, params in calls:
                    data = params[0]["data"]
                    if data == creator_network.OWNER:
                        answers.append("0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:])
                    elif data == creator_network.GET_MIN_DELAY:
                        answers.append("0x1")
                    else:
                        answers.append(None)
                return answers

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                raise OSError("connection reset")

        details, error = creator_network._read_contracts(
            Rpc(),
            {self.CONTRACT: {
                "block": 10, "deployment_block": 10, "deployer": self.CREATOR, "callers": [],
            }},
            {self.CREATOR: "the creator wallet"}, 100,
        )
        self.assertEqual(details[self.CONTRACT]["owner"], self.CREATOR)
        self.assertIn("controlled by", details[self.CONTRACT]["found_by"])
        self.assertIsInstance(error, OSError)

    def test_call_only_timelock_reports_actual_role_scan_start(self):
        deployed = addr(78)
        scans = []

        class Rpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                return ["0x1" if params[0]["data"] == creator_network.GET_MIN_DELAY else None
                        for _, params in calls]

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                scans.append((frm, to))
                return [], True

        _, error = creator_network._read_contracts(
            Rpc(), {
                deployed: {
                    "block": 20, "deployment_block": 20,
                    "deployer": self.CREATOR, "callers": [],
                },
                self.CONTRACT: {"block": 80, "deployer": None, "callers": [self.CREATOR]},
            },
            {self.CREATOR: "the creator wallet"}, 100,
        )
        self.assertEqual(scans, [(20, 100)])
        self.assertIn("roles granted before block 20 not checked", str(error))
        self.assertNotIn("roles granted before block 80 not checked", str(error))

    def test_related_contract_follows_funded_wallet_with_134_transactions(self):
        histories = {
            self.CREATOR: [tx(0, 50, self.BUSY_FUNDED, 10**18)],
            self.HOP1: [],
            self.HOP2: [],
            self.BUSY_FUNDED: [tx(133, 60, creates=self.CONTRACT)],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        rpc = FakeRpc(
            self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2,
            nonces={self.BUSY_FUNDED: 134},
        )
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)
        self.assertEqual(r["creator_network"]["related_contracts"][0]["deployer"], self.BUSY_FUNDED)

    def test_code_addresses_are_never_scanned_as_wallet_history(self):
        histories = {
            self.CREATOR: [
                tx(0, 50, self.HOP1, 10**18),
                tx(1, 51, self.RELAY, 10**18),
            ],
            self.HOP2: [],
        }
        scanned = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            scanned.append(wallet)
            if wallet in (self.HOP1, self.RELAY):
                raise AssertionError(f"contract history scanned: {wallet}")
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.HOP1, self.CREATOR, self.CREATOR)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            r = self.report()
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)

        self.assertNotIn(self.HOP1, scanned)
        self.assertNotIn(self.RELAY, scanned)
        self.assertEqual(r["creator_network"]["contract_histories_skipped"], 0)

    def test_delegated_eoa_is_not_treated_as_a_contract(self):
        self.assertFalse(creator_network._has_code("0xef0100" + "11" * 20))

    def test_contract_creator_skip_is_counted_and_reported(self):
        class ContractCreatorRpc(FakeRpc):
            def batch(self, calls, deadline=None):
                answers = super().batch(calls, deadline=deadline)
                for index, (method, params) in enumerate(calls):
                    if method == "eth_getCode" and params[0] == CreatorNetworkTests.CREATOR:
                        answers[index] = "0x6000"
                return answers

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions") as history:
            creator_network.add_evm_creator_network(
                cc, ContractCreatorRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertFalse(any(call.args[1] == self.CREATOR for call in history.call_args_list))
        self.assertEqual(r["creator_network"]["contract_histories_skipped"], 1)
        self.assertTrue(any("creator is a contract" in note for note in r["creator_network"]["cant_check"]))

    def test_called_vault_and_timelock_are_listed_as_controlled_contracts(self):
        vault, timelock = addr(41), addr(42)
        proposer_role = "0x" + "11" * 32
        histories = {
            self.CREATOR: [tx(0, 50, vault), tx(1, 51, timelock)],
            self.HOP1: [],
            self.HOP2: [],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class ControlRpc:
            batch_size = 20

            def batch(self, calls, deadline=None):
                answers = []
                for method, params in calls:
                    if method == "eth_getCode":
                        answers.append("0x6000" if params[0] in (vault, timelock) else "0x")
                    elif method == "eth_getTransactionCount":
                        answers.append("0x1")
                    elif method == "eth_call":
                        call = params[0]
                        target, data = call["to"], call["data"]
                        if target == vault and data == creator_network.OWNER:
                            answers.append("0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:])
                        elif target == vault and data == creator_network.PENDING_OWNER:
                            answers.append("0x" + "00" * 12 + timelock[2:])
                        elif target == timelock and data == creator_network.GET_MIN_DELAY:
                            answers.append(hex(48 * 3600))
                        elif target == timelock and data == creator_network.ROLE_GETTERS["proposer"]:
                            answers.append(proposer_role)
                        elif data.startswith("0x70a08231"):
                            answers.append("0x0")
                        else:
                            answers.append(None)
                    else:
                        raise AssertionError((method, params))
                return answers

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                return [{
                    "address": timelock,
                    "topics": [
                        creator_network.ROLE_GRANTED_TOPIC,
                        proposer_role,
                        "0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:],
                    ],
                }], True

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, ControlRpc(), r, addr(40), 100, 10**18, 1_000)

        network = r["creator_network"]
        self.assertEqual(network["related_contracts_total"], 2)
        self.assertEqual(network["related_contracts_deployed"], 0)
        self.assertEqual(network["related_contracts_controlled"], 2)
        self.assertEqual([row["address"] for row in network["related_contracts"]], [timelock, vault])
        by_address = {row["address"]: row for row in network["related_contracts"]}
        self.assertEqual(by_address[vault]["found_by"], ["controlled by"])
        self.assertEqual(by_address[vault]["owner"], self.CREATOR)
        self.assertEqual(by_address[vault]["pending_owner"], timelock)
        self.assertEqual(by_address[timelock]["roles"]["proposer"], [self.CREATOR])
        line = creator_network.card_lines(r)[0]
        self.assertIn("Related contracts: 2 (0 deployed, 2 controlled) by the creator's funding network", line)

    def test_most_recently_funded_wallet_across_roots_is_scanned_first(self):
        old_wallets = [addr(50 + index) for index in range(creator_network.RELATED_WALLETS_CAP)]
        newest_wallet = addr(90)
        histories = {
            self.CREATOR: [tx(index, 100 + index, wallet, 10**18) for index, wallet in enumerate(old_wallets)],
            self.HOP1: [tx(0, 500, newest_wallet, 10**18)],
            self.HOP2: [],
        }
        scanned = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            if wallet not in (self.CREATOR, self.HOP1, self.HOP2):
                scanned.append(wallet)
            return histories.get(wallet, [])

        nonces = {wallet: 1 for wallet in old_wallets + [newest_wallet]}
        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2, nonces=nonces)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, rpc, self.report(), addr(40), 1_000, 10**18, 1_000)

        self.assertEqual(scanned[0], newest_wallet)
        related_scans = scanned[:creator_network.RELATED_WALLETS_CAP]
        self.assertEqual(len(related_scans), creator_network.RELATED_WALLETS_CAP)
        self.assertNotIn(old_wallets[0], related_scans)

    def test_funded_wallet_count_and_history_caps_are_smaller_than_root_caps(self):
        funded = [addr(50 + index) for index in range(8)]
        histories = {
            self.CREATOR: [tx(index, 100 + index, wallet, 10**18) for index, wallet in enumerate(funded)],
            self.HOP1: [], self.HOP2: [],
        }
        calls = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            calls.append((wallet, cap))
            return histories.get(wallet, [])

        rpc = FakeRpc(
            self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2,
            nonces={wallet: 1 for wallet in funded},
        )
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, rpc, self.report(), addr(40), 1_000, 10**18, 1_000)

        self.assertEqual(creator_network.RELATED_WALLETS_CAP, 6)
        self.assertEqual([wallet for wallet, _ in calls if wallet in funded], funded[::-1][:6])
        self.assertTrue(all(cap == 20 for wallet, cap in calls if wallet in funded))
        self.assertTrue(all(cap == 40 for wallet, cap in calls if wallet in (self.CREATOR, self.HOP1, self.HOP2)))

    def test_related_contract_details_are_newest_first_and_capped_after_collection(self):
        contracts = [addr(100 + index) for index in range(creator_network.RELATED_DETAIL_CAP + 2)]
        histories = {
            self.CREATOR: [tx(index, 100 + index, creates=contract) for index, contract in enumerate(contracts)],
            self.HOP1: [],
            self.HOP2: [],
        }
        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            r = self.report()
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 1_000, 10**18, 1_000)

        self.assertEqual(
            [row["address"] for row in r["creator_network"]["related_contracts"]],
            list(reversed(contracts))[:creator_network.RELATED_DETAIL_CAP],
        )
        self.assertEqual(r["creator_network"]["related_contracts_total"], len(contracts))
        self.assertEqual(len(r["creator_network"]["related_contracts"]), creator_network.RELATED_DETAIL_CAP)
        self.assertIn("showing 12 of 14", creator_network.card_lines(r)[0])

    def test_card_prefers_timelock_roles_and_prints_governance_details(self):
        any_contract, owned_contract, timelock = addr(110), addr(111), addr(112)
        proposer, canceller, pending = addr(113), addr(114), addr(115)
        r = self.report()
        r["creator_network"] = {
            "claims": [], "fees_claimed": 0.0, "sends": [], "calls": 20, "seconds": 1.0,
            "capped": False, "cant_check": [], "related_contracts_total": 3,
            "related_contracts": [
                {"address": any_contract, "owner": addr(120), "owner_label": "wallet",
                 "owner_in_network": False, "pending_owner": None, "min_delay": None, "roles": {}},
                {"address": owned_contract, "owner": self.HOP1, "owner_label": "the creator's funder's wallet",
                 "owner_in_network": True, "pending_owner": None, "min_delay": None, "roles": {}},
                {"address": timelock, "owner": self.CREATOR, "owner_label": "the creator wallet",
                 "owner_in_network": True, "pending_owner": pending, "min_delay": 48 * 3600,
                 "roles": {"proposer": [proposer], "canceller": [canceller]}},
            ],
        }

        line = creator_network.card_lines(r)[0]
        self.assertIn(f"e.g. {timelock}", line)
        self.assertIn(f"owner = {self.CREATOR} (the creator wallet)", line)
        self.assertIn(f"pending owner = {pending}", line)
        self.assertIn("timelock 48 h", line)
        self.assertIn(f"proposer = {proposer}", line)
        self.assertIn(f"canceller = {canceller}", line)
        self.assertNotIn(f"e.g. {owned_contract}", line)

    def test_card_prefers_network_owner_when_no_timelock_roles_exist(self):
        r = self.report()
        r["creator_network"] = {
            "claims": [], "fees_claimed": 0.0, "sends": [], "calls": 0, "seconds": 0.0,
            "capped": False, "cant_check": [], "related_contracts_total": 2,
            "related_contracts": [
                {"address": addr(121), "owner": addr(122), "owner_label": "wallet",
                 "owner_in_network": False, "pending_owner": None, "min_delay": None, "roles": {}},
                {"address": addr(123), "owner": self.HOP2, "owner_label": "the creator's funder's funder",
                 "owner_in_network": True, "pending_owner": None, "min_delay": None, "roles": {}},
            ],
        }

        self.assertIn(f"e.g. {addr(123)}", creator_network.card_lines(r)[0])

    def test_known_router_send_is_labelled_swap_and_excluded_from_fee_destination_sum(self):
        import contract_traps

        router = contract_traps.ROUTER_BY_CHAIN["base"]
        histories = self.histories()
        histories[self.CREATOR].insert(4, tx(6, 22, router, 200 * 10**18))

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        r = self.report()
        r["chain"] = "base"
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)

        router_send = next(row for row in r["creator_network"]["sends"] if row["to"] == router)
        self.assertEqual(router_send["label"], "swap via router")
        fee_flag = next(x for x in r["extra_flags"] if x.startswith("The creator sent"))
        self.assertIn("68.7 ETH", fee_flag)
        self.assertNotIn("268.7 ETH", fee_flag)

    def test_token_sells_are_not_fee_claims_or_fee_return_flags(self):
        token = addr(40)
        other_token = addr(42)
        sell_router = addr(41)
        histories = {
            self.CREATOR: [
                tx(0, 10, sell_router), tx(1, 20, sell_router),
                tx(2, 21, self.HOP1, 5 * 10**18),
            ],
            self.HOP1: [], self.HOP2: [],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class SellRpc(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    return {"logs": [{
                        "address": other_token,
                        "topics": [
                            creator_network.TRANSFER_TOPIC,
                            "0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:],
                            "0x" + "00" * 12 + addr(99)[2:],
                        ],
                    }]}
                return super().call(method, params, deadline=deadline)

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, SellRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, token, 100, 10**18, 1_000,
            )

        self.assertEqual(r["creator_network"]["claims"], [])
        self.assertFalse(any("funding wallets" in flag for flag in r["extra_flags"]))

    def test_creator_weth_withdrawal_is_not_a_fee_claim(self):
        histories = {self.CREATOR: [tx(0, 10, addr(20)), tx(1, 20, addr(20))]}

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class WithdrawalRpc(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    return {"logs": [{"topics": [
                        creator_network.WETH_WITHDRAWAL_TOPIC,
                        "0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:],
                    ]}]}
                return super().call(method, params, deadline=deadline)

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, WithdrawalRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertEqual(r["creator_network"]["claims"], [])

    def test_fee_locker_weth_withdrawal_keeps_fee_claim(self):
        locker = addr(21)
        histories = {self.CREATOR: [tx(0, 10, addr(20)), tx(1, 20, addr(20))]}

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class WithdrawalRpc(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    return {"logs": [{"topics": [
                        creator_network.WETH_WITHDRAWAL_TOPIC,
                        "0x" + "00" * 12 + locker[2:],
                    ]}]}
                return super().call(method, params, deadline=deadline)

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, WithdrawalRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertEqual(len(r["creator_network"]["claims"]), 2)
        self.assertEqual(r["creator_network"]["fees_claimed"], 30.0)

    def test_missing_receipt_drops_fee_candidate_and_reports_count(self):
        histories = {self.CREATOR: [tx(0, 10, addr(20)), tx(1, 20, addr(20))]}

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class MissingReceiptRpc(FakeRpc):
            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionReceipt":
                    return None
                return super().call(method, params, deadline=deadline)

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, MissingReceiptRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertEqual(r["creator_network"]["claims"], [])
        self.assertTrue(any("2 fee-claim candidate receipts were unavailable" in note
                            for note in r["creator_network"]["cant_check"]))

    def test_contract_hop_without_trace_support_cannot_trigger_fee_return_flag(self):
        histories = {
            self.CREATOR: [
                tx(0, 10, addr(20)), tx(1, 20, addr(20)),
                tx(2, 21, self.HOP1, 5 * 10**18),
            ],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class NoTraceRpc(FakeRpc):
            def batch(self, calls, deadline=None):
                answers = super().batch(calls, deadline=deadline)
                for index, (method, params) in enumerate(calls):
                    if method == "eth_getCode" and params[0] == CreatorNetworkTests.HOP1:
                        answers[index] = "0x6000"
                return answers

            def call_once(self, method, params, deadline=None):
                raise RuntimeError("trace_filter: -32601 method not found")

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, NoTraceRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )

        self.assertFalse(any("funding wallets" in flag for flag in r["extra_flags"]))
        self.assertEqual(
            [note for note in r["creator_network"]["cant_check"] if "no trace_filter" in note],
            ["couldn't check whether 1 contract destination is a busy contract (no trace_filter)"],
        )

    def test_trace_read_failure_is_not_reported_as_missing_method(self):
        histories = {self.CREATOR: [tx(0, 10, self.HOP1, 10**18)]}

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class FailedTraceRpc(FakeRpc):
            def batch(self, calls, deadline=None):
                answers = super().batch(calls, deadline=deadline)
                for index, (method, params) in enumerate(calls):
                    if method == "eth_getCode" and params[0] == CreatorNetworkTests.HOP1:
                        answers[index] = "0x6000"
                return answers

            def call_once(self, method, params, deadline=None):
                raise RuntimeError("trace backend reset")

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, FailedTraceRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertIn(
            "couldn't check whether 1 contract destination is a busy contract (trace reads failed)",
            r["creator_network"]["cant_check"],
        )
        self.assertFalse(any("no trace_filter" in note for note in r["creator_network"]["cant_check"]))

    def test_trace_unavailable_only_matches_method_not_found_errors(self):
        destination = addr(79)

        class Rpc:
            def __init__(self, message):
                self.message = message

            def batch(self, calls):
                return ["0x1", "0x6000"]

            def call_once(self, method, params):
                raise RuntimeError(self.message)

        cases = {
            "error -32601": True,
            "method not found": True,
            "trace_filter does not exist": True,
            "trace_filter is not available": True,
            "trace backend reset": False,
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                unavailable = {}
                creator_network._profile_labels(
                    cc, Rpc(message), [destination], self.HOP1, self.HOP2, set(),
                    trace_unavailable=unavailable,
                )
                self.assertEqual(unavailable, {destination: expected})

    def test_all_known_universal_routers_are_excluded_from_claims(self):
        expected = {
            "ethereum": "0x66a9893cc07d91d95644aedd05d03f95e1dba8af",
            "base": "0x6ff5693b99212da76ad316178a184ab56d299b43",
            "bsc": "0x1906c1d672b88cd1b9ac7593301ca990f94eae07",
            "robinhood": "0x8876789976decbfcbbbe364623c63652db8c0904",
            "elysium": "0x1b341fdd55d56f8e08409a2c25ddfad93eb03c1a",
            "hyperevm": "0x9afe3c497e19501db228f28cdbdd29bc98f65dba",
        }
        for chain, router in expected.items():
            with self.subTest(chain=chain):
                self.assertIn(router, creator_network._router_addresses(cc, chain))

    def test_busy_or_known_infrastructure_funders_cannot_trigger_fee_flag_or_history_reads(self):
        histories = {
            self.CREATOR: [
                tx(0, 10, addr(20)), tx(1, 20, addr(20)),
                tx(2, 21, self.HOP1, 5 * 10**18), tx(3, 22, self.HOP2, 5 * 10**18),
            ],
        }
        scanned = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            scanned.append(wallet)
            return histories.get(wallet, [])

        old_known = cc.KNOWN_INFRA["elysium"]
        cc.KNOWN_INFRA["elysium"] = {self.HOP2: {"kind": "bridge", "label": "bridge"}}
        try:
            rpc = FakeRpc(
                self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2,
                nonces={self.HOP1: cc.BUSY_NONCE, self.HOP2: 1},
            )
            r = self.report()
            with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
                creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)
        finally:
            cc.KNOWN_INFRA["elysium"] = old_known

        self.assertFalse(any("funding wallets" in flag for flag in r["extra_flags"]))
        self.assertNotIn(self.HOP1, scanned)
        self.assertNotIn(self.HOP2, scanned)

    def test_card_states_shared_call_and_per_wallet_transaction_caps(self):
        self.assertEqual(creator_network.CREATOR_NETWORK_CALL_CAP, 6_000)
        self.assertEqual(creator_network.CREATOR_NETWORK_SECONDS, 150)
        line = creator_network.card_lines(self.report())[0]
        self.assertIn("150 s", line)
        self.assertIn("6000 calls", line)
        self.assertIn(
            f"newest {creator_network.wallet_history.WALLET_TX_CAP} creator/funder and "
            f"{creator_network.FUNDED_WALLET_TX_CAP} funded-wallet sent txs",
            line,
        )

    def test_contract_stage_exception_keeps_sends_and_fee_flag(self):
        histories = self.histories()

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        r = self.report()
        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history), \
                mock.patch.object(creator_network, "_called_contracts", side_effect=RuntimeError("bad contracts")):
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 100, 10**18, 1_000)

        self.assertTrue(r["creator_network"]["sends"])
        self.assertTrue(any(
            flag.startswith("The creator sent") for flag in r["extra_flags"]
        ))
        self.assertEqual(
            r["creator_network"]["cant_check"],
            ["couldn't check related/controlled contracts fully: bad contracts"],
        )

    def test_duplicate_contract_stage_errors_are_reported_once(self):
        histories = {
            self.CREATOR: [tx(0, 50, creates=self.CONTRACT)],
            self.HOP1: [], self.HOP2: [],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        detail = {
            "address": self.CONTRACT, "deployer": self.CREATOR,
            "deployer_label": "the creator wallet", "block": 50,
            "owner": None, "owner_label": None, "owner_in_network": False,
            "pending_owner": None, "min_delay": None, "roles": {}, "token_share": 0.0,
            "called_by": [], "found_by": ["deployed by"],
        }
        error = TimeoutError("creator-network deadline reached")
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history), \
                mock.patch.object(creator_network, "_read_contracts", return_value=({self.CONTRACT: detail}, error)), \
                mock.patch.object(creator_network, "_eth_calls", side_effect=error):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )

        notes = [note for note in r["creator_network"]["cant_check"]
                 if "related/controlled contracts" in note]
        self.assertEqual(notes, [
            "couldn't check related/controlled contracts fully: deadline reached",
        ])

    def test_contract_read_and_deadline_failures_share_one_stage_note(self):
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", return_value=[]), \
                mock.patch.object(
                    creator_network, "_read_contracts",
                    return_value=({}, RuntimeError("1 contract reads failed; creator-network deadline reached")),
                ), mock.patch.object(creator_network, "_called_contracts", return_value={addr(90): {
                    "block": 10, "callers": [self.CREATOR],
                }}), mock.patch.object(creator_network, "_eth_calls", side_effect=TimeoutError(
                    "creator-network deadline reached"
                )):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )

        notes = [note for note in r["creator_network"]["cant_check"]
                 if "related/controlled contracts" in note]
        self.assertEqual(notes, [
            "couldn't check related/controlled contracts fully: 1 contract read failed; deadline reached",
        ])

    def test_each_stage_gets_its_reserve_and_unused_time_rolls_forward(self):
        histories = self.histories()
        history_deadlines = {}
        batch_deadlines = []
        test_clock = mock.Mock(return_value=100.0)

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            history_deadlines.setdefault(wallet, deadline)
            self.assertIs(clock, test_clock)
            self.assertEqual(
                rpc.call_cap,
                creator_network.CREATOR_NETWORK_CALL_CAP * (1 - creator_network.CONTRACT_BUDGET_FRACTION),
            )
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        original_batch = rpc.batch

        def batch(calls, deadline=None):
            if any(method == "eth_call" for method, _ in calls):
                batch_deadlines.append(deadline)
            return original_batch(calls, deadline=deadline)

        rpc.batch = batch
        original_called_contracts = creator_network._called_contracts

        def called_contracts(budget, *args):
            self.assertEqual(budget.call_cap, creator_network.CREATOR_NETWORK_CALL_CAP)
            return original_called_contracts(budget, *args)

        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history), \
                mock.patch.object(creator_network, "_called_contracts", side_effect=called_contracts):
            creator_network.add_evm_creator_network(
                cc, rpc, self.report(), addr(40), 100, 10**18, 1_000,
                clock=test_clock,
            )

        self.assertEqual(history_deadlines[self.CREATOR], 152.5)
        self.assertEqual(history_deadlines[self.HOP1], 205.0)
        self.assertEqual(history_deadlines[self.HOP2], 205.0)
        self.assertTrue(batch_deadlines)
        self.assertEqual(set(batch_deadlines), {250.0})

    def test_contract_getters_are_batched_and_role_logs_only_read_for_timelocks(self):
        contracts = [addr(100 + index) for index in range(8)]
        histories = {
            self.CREATOR: [tx(index, 100 + index, creates=contract) for index, contract in enumerate(contracts)],
            self.HOP1: [], self.HOP2: [],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class BatchRpc(FakeRpc):
            def __init__(self):
                super().__init__(CreatorNetworkTests.CREATOR, contracts[0], CreatorNetworkTests.HOP1,
                                 CreatorNetworkTests.HOP2)
                self.getter_batches = []
                self.log_calls = 0

            def batch(self, calls, deadline=None):
                getter_calls = [call for call in calls if call[0] == "eth_call"
                                and call[1][0]["data"] in (
                                    creator_network.OWNER, creator_network.PENDING_OWNER,
                                    creator_network.GET_MIN_DELAY,
                                )]
                if getter_calls:
                    self.getter_batches.append(getter_calls)
                out = []
                for method, params in calls:
                    if method == "eth_call":
                        out.append(None if params[0]["data"] != creator_network.GET_MIN_DELAY else None)
                    elif method == "eth_getCode":
                        out.append("0x6000" if params[0] in contracts else "0x")
                    elif method == "eth_getTransactionCount":
                        out.append("0x1")
                    else:
                        out.append(super().call(method, params, deadline=deadline))
                return out

            def logs(self, flt, frm, to, cap=None, deadline=None, charge=None):
                self.log_calls += 1
                return [], True

        rpc = BatchRpc()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            r = self.report()
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 1_000, 10**18, 1_000)

        self.assertEqual(len(rpc.getter_batches), 2)
        self.assertTrue(all(len(batch) <= rpc.batch_size for batch in rpc.getter_batches))
        self.assertEqual(sum(map(len, rpc.getter_batches)), len(contracts) * 3)
        self.assertEqual(rpc.log_calls, 0)

    def test_cut_short_contract_stage_reports_read_count(self):
        r = self.report()
        r["creator_network"] = creator_network._blank()
        r["creator_network"].update({
            "related_contracts_total": 5,
            "related_contracts_deployed": 5,
            "related_contracts": [{
                "address": addr(100 + index), "owner": None, "owner_in_network": False,
                "pending_owner": None, "min_delay": None, "roles": {},
            } for index in range(2)],
            "cant_check": ["couldn't check related/controlled contracts: TimeoutError: deadline"],
        })
        self.assertIn("read 2 of 5 found", creator_network.card_lines(r)[0])

    def test_failed_token_balance_is_unknown_and_reported(self):
        histories = {
            self.CREATOR: [tx(0, 50, creates=self.CONTRACT)],
            self.HOP1: [], self.HOP2: [],
        }

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        class FailedBalanceRpc(FakeRpc):
            def batch(self, calls, deadline=None):
                if len(calls) == 1 and calls[0][0] == "eth_call" \
                        and calls[0][1][0]["data"].startswith("0x70a08231"):
                    raise RuntimeError("balance unavailable")
                return super().batch(calls, deadline=deadline)

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, FailedBalanceRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertIsNone(r["creator_network"]["related_contracts"][0]["token_share"])
        self.assertTrue(any("1 token balance read failed" in note
                            for note in r["creator_network"]["cant_check"]))

    def test_trace_caller_count_propagates_timeout_and_handles_runtime_error(self):
        destination = addr(80)

        class TraceRpc:
            def batch(self, calls):
                return ["0x1", "0x6000"]

            def call_once(self, method, params):
                return [{"action": {"from": addr(index + 100)}} for index in range(20)]

        profile = creator_network._profile_labels(
            cc, TraceRpc(), [destination], self.HOP1, self.HOP2, set(),
        )[destination]
        self.assertEqual(profile["label"], "likely a bridge, relay or exchange")

        class TimeoutTraceRpc(TraceRpc):
            def call_once(self, method, params):
                raise TimeoutError("slow trace")

        with self.assertRaisesRegex(TimeoutError, "slow trace"):
            creator_network._profile_labels(
                cc, TimeoutTraceRpc(), [destination], self.HOP1, self.HOP2, set(),
            )

        class UnsupportedTraceRpc(TraceRpc):
            def call_once(self, method, params):
                raise RuntimeError("unsupported")

        profile = creator_network._profile_labels(
            cc, UnsupportedTraceRpc(), [destination], self.HOP1, self.HOP2, set(),
        )[destination]
        self.assertEqual(profile["label"], "contract")

        class FailedTraceRpc(TraceRpc):
            def call_once(self, method, params):
                raise OSError("connection reset")

        unavailable = {}
        profile = creator_network._profile_labels(
            cc, FailedTraceRpc(), [destination], self.HOP1, self.HOP2, set(),
            trace_unavailable=unavailable,
        )[destination]
        self.assertEqual(profile["label"], "contract")
        self.assertEqual(unavailable, {destination: False})

    def test_solana_repeated_swap_program_is_not_called_a_fee_claim(self):
        creator = "Creator11111111111111111111111111111111111"

        def call(method, params):
            if method == "getSignaturesForAddress":
                return [{"signature": "sig1"}, {"signature": "sig2"}]
            return {
                "slot": 1,
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": creator, "signer": True},
                ], "instructions": [{"programId": "RaydiumSwapProgram"}]}},
                "meta": {"preBalances": [1], "postBalances": [10]},
            }

        r = {"chain": "solana", "creator": creator, "extra_flags": []}
        creator_network.add_solana_creator_network(cc, call, r)
        self.assertEqual(r["creator_network"]["claims"], [])
        line = creator_network.card_lines(r)[0]
        self.assertNotIn("couldn't check on Solana: related contracts, funder hops", line)
        self.assertIn("no fee-flow or related-contract pattern found", line)

    def test_card_leaves_couldnt_check_notes_for_the_report(self):
        r = self.report()
        r["creator_network"] = creator_network._blank()
        r["creator_network"]["cant_check"] = ["couldn't check a creator-network stage"]
        self.assertNotIn("couldn't check a creator-network stage", creator_network.card_lines(r)[0])

    def test_budget_rpc_charges_each_split_log_request(self):
        raw = cc.Rpc("u", 100, 1)

        def request(url, body, deadline=None, retry_hook=None):
            flt = body["params"][0]
            a, b = int(flt["fromBlock"], 16), int(flt["toBlock"], 16)
            return ({"error": {"code": -32000, "message": "block range too large"}}
                    if b - a + 1 > 10 else {"result": []})

        raw._request = request
        state = {"calls": 0, "capped": False}
        budget = creator_network.BudgetRpc(raw, 10**12, 3, state, clock=lambda: 0)
        with self.assertRaises(creator_network.CallCapReached):
            budget.logs({}, 0, 99)
        self.assertEqual(state, {"calls": 3, "capped": True})

    def test_budget_rpc_counts_log_transport_retries_separately(self):
        raw = cc.Rpc("u", 100, 1)

        def request(url, body, deadline=None, retry_hook=None):
            retry_hook(1)
            return {"result": []}

        raw._request = request
        state = {"calls": 0, "retries": 0, "capped": False}
        budget = creator_network.BudgetRpc(raw, 10**12, 3, state, clock=lambda: 0)
        self.assertEqual(budget.logs({}, 0, 99), ([], True))
        self.assertEqual(state, {"calls": 2, "retries": 1, "capped": False})

    def test_budget_rpc_charges_call_batch_and_call_once_retries(self):
        raw = cc.Rpc("u", 100, 1)
        attempts = collections.Counter()

        def request(url, body, deadline=None, retry_hook=None):
            method = body[0]["method"] if isinstance(body, list) else body["method"]
            attempts[method] += 1
            if method == "eth_blockNumber" and attempts[method] == 1:
                return {"error": {"code": -32000, "message": "throttled"}}
            if method == "trace_filter":
                retry_hook(1)
                return {"result": []}
            if method == "eth_getCode" and attempts[method] == 1:
                return [{"id": 0, "error": {"code": -32000, "message": "throttled"}}]
            if isinstance(body, list):
                return [{"id": index, "result": "0x"} for index in range(len(body))]
            return {"result": "0x1"}

        raw._request = request
        state = {"calls": 0, "retries": 0, "capped": False}
        budget = creator_network.BudgetRpc(raw, 10**12, 20, state, clock=lambda: 0)
        with mock.patch.object(raw, "_retry_sleep"):
            self.assertEqual(budget.call("eth_blockNumber", []), "0x1")
            self.assertEqual(budget.call_once("trace_filter", [{}]), [])
            self.assertEqual(budget.batch([
                ("eth_getCode", [self.CREATOR, "latest"]),
                ("eth_getCode", [self.HOP1, "latest"]),
            ]), ["0x", "0x"])
        self.assertEqual(state, {"calls": 8, "retries": 4, "capped": False})

    def test_budget_rpc_does_not_retry_type_error_without_deadline(self):
        class Rpc:
            batch_size = 20

            def __init__(self):
                self.calls = 0

            def call(self, method, params, deadline=None):
                self.calls += 1
                raise TypeError("bad params")

        raw = Rpc()
        budget = creator_network.BudgetRpc(raw, 10, 10, {"calls": 0, "capped": False}, clock=lambda: 0)
        with self.assertRaises(TypeError):
            budget.call("eth_blockNumber", [])
        self.assertEqual(raw.calls, 1)

    def test_retry_heavy_call_cap_reports_rpc_throttling(self):
        raw = cc.Rpc("u", 100, 1)
        requests = []

        def request(url, body, deadline=None, retry_hook=None):
            requests.append(body)
            return {"error": {"code": -32000, "message": "throttled"}}

        raw._request = request
        r = self.report()
        with mock.patch.object(raw, "_retry_sleep"), \
                mock.patch.object(creator_network, "CREATOR_NETWORK_CALL_CAP", 3), \
                mock.patch.object(creator_network, "CONTRACT_BUDGET_FRACTION", 0):
            creator_network.add_evm_creator_network(
                cc, raw, r, addr(40), 100, 10**18, 1_000, clock=lambda: 0,
            )
        self.assertEqual(r["creator_network"]["calls"], 3)
        self.assertEqual(r["creator_network"]["retries"], 2)
        self.assertEqual(len(requests), 3)
        self.assertIn(
            "couldn't check fee flow cut short: RPC throttling (2 retries)",
            r["creator_network"]["cant_check"],
        )

    def test_exception_becomes_couldnt_check_without_escaping(self):
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=ValueError("bad reply")):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2), r, addr(40), 100, 10**18, 1_000,
            )
        self.assertEqual(
            r["creator_network"]["cant_check"],
            [
                "couldn't check fee flow: ValueError: bad reply",
                "couldn't check funded-wallet scans: ValueError: bad reply",
            ],
        )
        self.assertNotIn("couldn't check", creator_network.card_lines(r)[0])

    def test_unexpected_contract_stage_error_includes_exception_type(self):
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", return_value=[]), \
                mock.patch.object(creator_network, "_called_contracts", side_effect=KeyError("block")):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )
        self.assertIn(
            "couldn't check related/controlled contracts fully: KeyError: 'block'",
            r["creator_network"]["cant_check"],
        )

    def test_capped_contract_stage_with_no_contracts_read_is_disclosed(self):
        def capped_read(budget, candidates, network_labels, head):
            budget.state["capped"] = True
            return {}, None

        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", return_value=[]), \
                mock.patch.object(creator_network, "_called_contracts", return_value={}), \
                mock.patch.object(creator_network, "_read_contracts", side_effect=capped_read):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2),
                r, addr(40), 100, 10**18, 1_000,
            )

        self.assertTrue(any(
            note.startswith("couldn't check related/controlled contracts fully:")
            for note in r["creator_network"]["cant_check"]
        ), r["creator_network"]["cant_check"])

    def test_solana_exception_and_call_cap_are_stated(self):
        r = {"chain": "solana", "creator": "Creator11111111111111111111111111111111111", "extra_flags": []}

        def broken(method, params):
            raise RuntimeError("rate limited")

        creator_network.add_solana_creator_network(cc, broken, r)
        self.assertIn("couldn't check: RuntimeError: rate limited", r["creator_network"]["cant_check"])
        line = creator_network.card_lines(r)[0]
        self.assertIn(f"{creator_network.SOLANA_CREATOR_NETWORK_CALL_CAP} calls", line)

    def test_solana_history_truncation_is_not_a_budget_cap(self):
        creator = "Creator11111111111111111111111111111111111"

        def call(method, params):
            if method == "getSignaturesForAddress":
                return [{"signature": f"sig{i}"} for i in range(41)]
            return {
                "slot": 1,
                "transaction": {"message": {"accountKeys": [{"pubkey": creator, "signer": True}],
                                                "instructions": []}},
                "meta": {"preBalances": [1], "postBalances": [1]},
            }

        r = {"chain": "solana", "creator": creator, "extra_flags": []}
        creator_network.add_solana_creator_network(cc, call, r, clock=lambda: 0)
        self.assertEqual(r["creator_network"]["calls"], 41)
        self.assertFalse(r["creator_network"]["capped"])


if __name__ == "__main__":
    unittest.main()
