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
        self.assertIn("68.7 HYPE", fee_flag)
        self.assertTrue(any("holds 6.0%" in x for x in r["extra_flags"]), r["extra_flags"])
        line = creator_network.card_lines(r)[0]
        self.assertIn("Creator network", line)
        self.assertIn("looks like fee claims", line)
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
                    answers.append(role_hashes[name] if name else "0x" + "00" * 32)
                return answers

            def call(self, method, params, deadline=None):
                self.assert_method(method)
                return [{"topics": [
                    "0x2f878811" + "00" * 28,
                    role_hashes[name],
                    "0x" + "00" * 12 + addr(i + 20)[2:],
                ]} for i, name in enumerate(expected_selectors)]

            @staticmethod
            def assert_method(method):
                if method != "eth_getLogs":
                    raise AssertionError(method)

        self.assertEqual(creator_network.ROLE_GETTERS, expected_selectors)
        detail = creator_network._contract_details(
            RoleRpc(), self.CONTRACT, addr(40), 1_000, self.CREATOR, "the creator wallet",
            10, 100, self.CREATOR, self.HOP1, self.HOP2,
        )
        self.assertEqual(
            detail["roles"],
            {name: [addr(i + 20)] for i, name in enumerate(expected_selectors)},
        )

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

            def call(self, method, params, deadline=None):
                if method != "eth_getLogs":
                    raise AssertionError((method, params))
                return [{"topics": [
                    creator_network.ROLE_GRANTED_TOPIC,
                    role_hash,
                    "0x" + "00" * 12 + CreatorNetworkTests.HOP2[2:],
                ]}]

        rpc = OneBadCallRpc()
        detail = creator_network._contract_details(
            rpc, self.CONTRACT, addr(40), 1_000, self.CREATOR, "the creator wallet",
            10, 100, self.CREATOR, self.HOP1, self.HOP2,
        )

        self.assertIsNone(detail["owner"])
        self.assertEqual(detail["min_delay"], 48 * 3600)
        self.assertEqual(detail["roles"]["proposer"], [self.HOP2])
        self.assertEqual(detail["token_share"], 0.06)
        self.assertEqual(len(rpc.batches), 1 + 3 + len(creator_network.ROLE_GETTERS) + 1)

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
        self.assertEqual(r["creator_network"]["contract_histories_skipped"], 2)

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

            def call(self, method, params, deadline=None):
                if method != "eth_getLogs":
                    raise AssertionError((method, params))
                return [{
                    "address": timelock,
                    "topics": [
                        creator_network.ROLE_GRANTED_TOPIC,
                        proposer_role,
                        "0x" + "00" * 12 + CreatorNetworkTests.CREATOR[2:],
                    ],
                }]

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

    def test_related_contract_details_are_newest_first_and_capped_after_collection(self):
        contracts = [addr(100 + index) for index in range(creator_network.RELATED_DETAIL_CAP + 2)]
        histories = {
            self.CREATOR: [tx(index, 100 + index, creates=contract) for index, contract in enumerate(contracts)],
            self.HOP1: [],
            self.HOP2: [],
        }
        detailed = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            return histories.get(wallet, [])

        def details(rpc, contract, token, total_raw, deployer, deployer_label, block, head,
                    creator, hop1, hop2, network_labels=None):
            detailed.append(contract)
            return {
                "address": contract, "deployer": deployer, "deployer_label": deployer_label,
                "block": block, "owner": None, "owner_label": None, "owner_in_network": False,
                "pending_owner": None, "min_delay": None, "roles": {}, "token_share": 0.0,
            }

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history), \
                mock.patch.object(creator_network, "_contract_details", side_effect=details):
            r = self.report()
            creator_network.add_evm_creator_network(cc, rpc, r, addr(40), 1_000, 10**18, 1_000)

        self.assertEqual(detailed, list(reversed(contracts))[:creator_network.RELATED_DETAIL_CAP])
        self.assertEqual(r["creator_network"]["related_contracts_total"], len(contracts))
        self.assertEqual(len(r["creator_network"]["related_contracts"]), creator_network.RELATED_DETAIL_CAP)
        self.assertIn("2 more not read", creator_network.card_lines(r)[0])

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

    def test_card_states_shared_call_and_per_wallet_transaction_caps(self):
        self.assertEqual(creator_network.CREATOR_NETWORK_CALL_CAP, 6_000)
        self.assertEqual(creator_network.CREATOR_NETWORK_SECONDS, 150)
        line = creator_network.card_lines(self.report())[0]
        self.assertIn("150 s", line)
        self.assertIn("6000 calls", line)
        self.assertIn(f"newest {creator_network.wallet_history.WALLET_TX_CAP} sent txs per wallet", line)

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
            ["couldn't check related/controlled contracts: RuntimeError: bad contracts"],
        )

    def test_wallet_scans_get_at_most_sixty_percent_of_remaining_time(self):
        histories = self.histories()
        deadlines = []

        def history(rpc, wallet, head=None, deadline=None, state=None, cap=None, clock=None):
            deadlines.append(deadline)
            return histories.get(wallet, [])

        rpc = FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2)
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=history):
            creator_network.add_evm_creator_network(
                cc, rpc, self.report(), addr(40), 100, 10**18, 1_000,
                clock=mock.Mock(return_value=100.0),
            )

        self.assertTrue(deadlines)
        self.assertEqual(set(deadlines), {190.0})

    def test_exception_becomes_couldnt_check_without_escaping(self):
        r = self.report()
        with mock.patch.object(creator_network.wallet_history, "evm_sent_transactions", side_effect=ValueError("bad reply")):
            creator_network.add_evm_creator_network(
                cc, FakeRpc(self.CREATOR, self.CONTRACT, self.HOP1, self.HOP2), r, addr(40), 100, 10**18, 1_000,
            )
        self.assertEqual(
            r["creator_network"]["cant_check"],
            [
                "couldn't check fee claims: ValueError: bad reply",
                "couldn't check related/controlled contracts: ValueError: bad reply",
            ],
        )
        self.assertIn("couldn't check", creator_network.card_lines(r)[0])

    def test_solana_exception_and_call_cap_are_stated(self):
        r = {"chain": "solana", "creator": "Creator11111111111111111111111111111111111", "extra_flags": []}

        def broken(method, params):
            raise RuntimeError("rate limited")

        creator_network.add_solana_creator_network(cc, broken, r)
        self.assertIn("couldn't check: RuntimeError: rate limited", r["creator_network"]["cant_check"])
        line = creator_network.card_lines(r)[0]
        self.assertIn(f"{creator_network.SOLANA_CREATOR_NETWORK_CALL_CAP} calls", line)


if __name__ == "__main__":
    unittest.main()
