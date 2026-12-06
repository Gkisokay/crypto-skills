"""ATOMIC_LAUNCH_BUNDLE: wallets or bundler contracts that take a large share inside the launch transaction itself.

Fixtures are real Elysium launches read from chain on Dec 6 2026: ICE, UNSEEN and Troy (EIP-7702 self-call launches),
LONGCAT (a fleet of identical bundler contracts), and two clean launches that must not fire, POCKET (pool seed plus
one team allocation) and EVERMOR.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import atomic_bundle as ab  # noqa: E402
import launch_check as cc  # noqa: E402
import verdict  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def fixture(name):
    return json.loads((FIX / f"atomic_bundle_{name}.json").read_text())


def found(name):
    d = fixture(name)
    balances = {a: int(v) for a, v in d["balances"].items()}
    return ab.detect(d["token"], d["logs"], d["mint_tx"], d["kinds"], d["supply"], sources(d), balances)


def sources(d):
    return {cc.V4_POOL_MANAGERS[d["chain"]]}


def topic(address):
    return "0x" + "0" * 24 + address[2:]


def move(token, frm, to, raw):
    return {"address": token, "topics": [TRANSFER, topic(frm), topic(to)], "data": hex(raw)}


class RealLaunches(unittest.TestCase):
    def test_ice_seven_seven_oh_two_self_call(self):
        f = found("ice")
        self.assertEqual((f["recipients"], f["tag"]), (15, "EIP-7702 self-call"))
        self.assertAlmostEqual(f["share"], 0.6514, places=4)
        self.assertAlmostEqual(f["held_now"], 0.0082, places=4)  # measured Dec 6 (the creator kept a sliver)

    def test_unseen_seven_seven_oh_two_self_call(self):
        f = found("unseen")
        self.assertEqual((f["recipients"], f["tag"]), (32, "EIP-7702 self-call"))
        self.assertAlmostEqual(f["share"], 0.4012, places=4)

    def test_longcat_bundler_contract_fleet(self):
        f = found("longcat")
        self.assertEqual((f["recipients"], f["tag"], f["contracts"]), (40, "custom bundler contracts", 40))
        self.assertGreater(f["share"], 0.80)
        self.assertEqual(f["held_now"], 0.0)

    def test_troy(self):
        f = found("troy")
        self.assertEqual((f["recipients"], f["tag"]), (5, "EIP-7702 self-call"))
        self.assertAlmostEqual(f["share"], 0.2716, places=4)

    def test_clean_launches_never_fire(self):
        self.assertIsNone(found("pocket"))  # pool seed + one 45% team allocation
        self.assertIsNone(found("evermor"))


class Rules(unittest.TestCase):
    TOKEN = "0x" + "70" * 20
    CREATOR = "0x" + "71" * 20
    PEOPLE = ["0x" + f"{i:02x}" * 20 for i in range(0x80, 0x90)]
    INFRA = ["0x" + "e1" * 20, "0x" + "e2" * 20]
    SUPPLY = 10 ** 27

    POOL = INFRA[0]  # the pool (or v4 PoolManager) the launch transaction buys from

    def run_case(self, shares, kinds=None, tx_to=None, extra=(), sender=None):
        logs = [move(self.TOKEN, "0x" + "0" * 40, self.POOL, self.SUPPLY)]
        logs += [move(self.TOKEN, sender or self.POOL, a, int(s * self.SUPPLY)) for a, s in shares] + list(extra)
        kinds = {self.INFRA[0]: 24009, self.INFRA[1]: 22085, **{a: "person" for a, _ in shares}, **(kinds or {})}
        tx = {"from": self.CREATOR, "to": tx_to or self.INFRA[1], "type": "0x2"}
        return ab.detect(self.TOKEN, logs, tx, kinds, self.SUPPLY, {self.POOL})

    def test_three_recipients_and_five_percent_fire(self):
        f = self.run_case([(a, 0.02) for a in self.PEOPLE[:3]])
        self.assertEqual((f["recipients"], round(f["share"], 4), f["tag"]), (3, 0.06, "same-transaction bundle"))

    def test_two_recipients_or_under_five_percent_dont(self):
        self.assertIsNone(self.run_case([(a, 0.10) for a in self.PEOPLE[:2]]))
        self.assertIsNone(self.run_case([(a, 0.01) for a in self.PEOPLE[:4]]))

    def test_dust_recipients_are_not_counted(self):
        f = self.run_case([(a, 0.02) for a in self.PEOPLE[:3]] + [(a, 0.001) for a in self.PEOPLE[3:9]])
        self.assertEqual(f["recipients"], 3)

    def test_one_off_contracts_are_infrastructure_and_seven_seven_oh_two_are_people(self):
        shares = [(a, 0.02) for a in self.PEOPLE[:3]]
        kinds = {self.PEOPLE[0]: 4592, self.PEOPLE[1]: "person (7702)"}  # a lone contract: a vesting or lock
        self.assertIsNone(self.run_case(shares, kinds))
        f = self.run_case(shares + [(self.PEOPLE[3], 0.02)], kinds)
        self.assertEqual((f["recipients"], f["people"]), (3, 3))

    def test_a_pass_through_contract_counts_only_what_it_keeps(self):
        relay = self.PEOPLE[5]
        extra = [move(self.TOKEN, relay, self.INFRA[1], int(0.02 * self.SUPPLY))]
        shares = [(a, 0.02) for a in self.PEOPLE[:2]] + [(relay, 0.02)]
        self.assertIsNone(self.run_case(shares, extra=extra))  # the relay passed all of it on: 2 left

    def test_a_premine_to_team_wallets_is_not_a_bundle(self):
        zero = "0x" + "0" * 40
        logs = [move(self.TOKEN, zero, a, int(0.10 * self.SUPPLY)) for a in self.PEOPLE[:3]]
        logs.append(move(self.TOKEN, zero, self.CREATOR, int(0.70 * self.SUPPLY)))
        kinds = {a: "person" for a in self.PEOPLE[:3] + [self.CREATOR]}
        tx = {"from": self.CREATOR, "to": None, "type": "0x2"}
        self.assertIsNone(ab.detect(self.TOKEN, logs, tx, kinds, self.SUPPLY, {self.POOL}))

    def test_allocations_to_identical_safes_are_not_a_bundle(self):
        safes = self.PEOPLE[:3]
        kinds = {a: 171 for a in safes}  # every Safe proxy has the same code
        self.assertIsNone(self.run_case([(a, 0.10) for a in safes], kinds, sender=self.CREATOR))
        f = self.run_case([(a, 0.10) for a in safes], kinds)  # the same contracts buying from the pool are a fleet
        self.assertEqual((f["contracts"], f["tag"]), (3, "custom bundler contracts"))

    def test_a_buy_routed_through_a_contract_follows_the_tokens(self):
        router, buyers = self.INFRA[1], self.PEOPLE[:3]
        extra = [move(self.TOKEN, self.POOL, router, int(0.06 * self.SUPPLY))]
        extra += [move(self.TOKEN, router, a, int(0.02 * self.SUPPLY)) for a in buyers]
        f = self.run_case([], {a: "person" for a in buyers}, extra=extra)
        self.assertEqual((f["recipients"], round(f["share"], 4)), (3, 0.06))

    def test_a_self_call_launch_is_tagged(self):
        f = self.run_case([(a, 0.02) for a in self.PEOPLE[:3]], tx_to=self.CREATOR)
        self.assertEqual(f["tag"], "EIP-7702 self-call")

    def test_the_flag_text_leads_the_verdict(self):
        f = found("ice")
        text = ab.flag_text(f)
        self.assertTrue(text.startswith("Atomic launch bundle: 15 wallets took 65.1% of supply"))
        self.assertIn("EIP-7702 self-call", text)
        self.assertIn("they hold 0.8% now", text)
        primary = verdict.primary_flag([text, "Likely bundle: 9 wallets bought 30% of supply within 5 s of trading opening"])
        self.assertEqual((primary["code"], primary["severity"]), ("ATOMIC_LAUNCH_BUNDLE", 3))  # BUNDLE's tier
        self.assertEqual(verdict.flag_codes([text])[0]["code"], "ATOMIC_LAUNCH_BUNDLE")



class FixtureRpc:
    """Serves one fixture: the mint receipt, code by kind (7702 delegation or N bytes) and balances now."""

    def __init__(self, d):
        self.d, self.calls = d, []

    def code(self, address):
        kind = self.d["kinds"].get(address, "person")
        return {"person": "0x", "person (7702)": "0xef0100" + "ab" * 20}.get(kind) or "0x" + "60" * int(kind)

    def call(self, method, params):
        self.calls.append(method)
        assert (method, params) == ("eth_getTransactionReceipt", [self.d["mint_tx"]["hash"]]), (method, params)
        return {"logs": self.d["logs"]}

    def batch(self, calls, deadline=None):
        out = []
        for method, params in calls:
            self.calls.append(method)
            if method == "eth_getCode":
                out.append(self.code(params[0]))
            elif method == "eth_call" and params[0]["data"].startswith("0x70a08231"):
                out.append(hex(int(self.d["balances"].get("0x" + params[0]["data"][-40:], 0))))
            else:
                raise AssertionError((method, params))
        return out


class Wiring(unittest.TestCase):
    def test_launch_check_reads_the_mint_receipt(self):
        for name in ("ice", "longcat", "unseen", "troy"):
            d = fixture(name)
            rpc = FixtureRpc(d)
            got = cc.atomic_launch_bundle(rpc, d["token"], d["mint_tx"]["hash"], d["mint_tx"], d["supply"], sources(d))
            self.assertEqual(ab.flag_text(got), ab.flag_text(found(name)), name)
            self.assertEqual(rpc.calls.count("eth_getTransactionReceipt"), 1)
        for name in ("pocket", "evermor"):
            d = fixture(name)
            self.assertIsNone(cc.atomic_launch_bundle(FixtureRpc(d), d["token"], d["mint_tx"]["hash"], d["mint_tx"],
                                                      d["supply"], sources(d)), name)

    def test_a_malformed_receipt_log_is_an_error_the_check_reports(self):
        d = fixture("ice")
        d["logs"] = d["logs"] + [{"topics": [cc.SWAP_V4]}]  # no address
        with self.assertRaises((KeyError, TypeError)):
            cc.atomic_launch_bundle(FixtureRpc(d), d["token"], d["mint_tx"]["hash"], d["mint_tx"], d["supply"], set())

    def test_a_pool_that_logged_a_swap_in_the_receipt_is_a_source(self):
        d = fixture("ice")
        manager = cc.V4_POOL_MANAGERS[d["chain"]]
        d["logs"] = d["logs"] + [{"address": manager, "topics": [cc.SWAP_V4, "0x" + "00" * 32], "data": "0x"}]
        got = cc.atomic_launch_bundle(FixtureRpc(d), d["token"], d["mint_tx"]["hash"], d["mint_tx"], d["supply"], set())
        self.assertEqual(got["recipients"], 15)

    def test_the_flag_reaches_the_report(self):
        sys.path.insert(0, str(Path(__file__).parent))
        import test_launch_check as tlc
        harness = tlc.RealRpcReplayParity("run_check")
        f = found("ice")
        with mock.patch.object(cc, "atomic_launch_bundle", return_value=f) as called:
            report, _ = harness.run_check(0, streaming=True)
        self.assertEqual(called.call_args.args[2], harness.MINT_TX)
        self.assertIn(ab.flag_text(f), report["flags"])
        self.assertEqual(report["launch"]["atomic_bundle"]["recipients"], 15)
        self.assertIn("ATOMIC_LAUNCH_BUNDLE", [c["code"] for c in report["flag_codes"]])
        self.assertIn(harness.POOL, called.call_args.args[5])

    def test_an_unreadable_launch_transaction_is_said_not_fatal(self):
        sys.path.insert(0, str(Path(__file__).parent))
        import test_launch_check as tlc
        harness = tlc.RealRpcReplayParity("run_check")
        for error in (RuntimeError("eth_getTransactionReceipt: busy"), TimeoutError("read timed out"),
                      cc.urllib.error.HTTPError("https://rpc.invalid", 413, "too large", None, None),
                      KeyError("address"), TypeError("'NoneType' object is not subscriptable")):
            with mock.patch.object(cc, "atomic_launch_bundle", side_effect=error):
                report, _ = harness.run_check(0, streaming=True)
            self.assertIn("Atomic launch bundle: couldn't read the launch transaction, so it wasn't checked.",
                          report["cant_check"])


if __name__ == "__main__":
    unittest.main()
