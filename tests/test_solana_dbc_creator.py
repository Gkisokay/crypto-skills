"""Solana creator on a Meteora DBC create: the create is found by its instruction, and the creator is the pool's
`creator` account, or the one other signer when a launchpad's wallet (Bags) both paid and is named creator.
Real B00B5 (Bags) transactions: a fee-config tx paid by Bags' admin wallet ~5 s before the pool, the DBC create
paid by Bags' launch wallet with the dev's buy inside it, and the dev's sell."""
import copy
import gzip
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "launch-check"))

import creator  # noqa: E402
import creator_network  # noqa: E402
import dump_explainer  # noqa: E402
import launch_check  # noqa: E402
import solana_check  # noqa: E402
import solana_cluster_selling  # noqa: E402


def load(name):
    with gzip.open(os.path.join(HERE, "fixtures", name), "rt", encoding="utf-8") as f:
        return json.load(f)


def signers(tx):
    return [k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"] if k["signer"]]


class DbcCreator(unittest.TestCase):
    def run_check(self, d, history):
        """check_solana with the RPC and unrelated stages stubbed; creator history answers from `history`."""
        txs = d["txs"]
        by_sig = {t["transaction"]["signatures"][0]: t for t in txs}
        rows = [{"signature": t["transaction"]["signatures"][0], "slot": t["slot"], "blockTime": t["blockTime"],
                 "transactionIndex": t["transactionIndex"], "err": None} for t in txs]
        dec, supply = d["decimals"], d["supply_ui"]

        class Rpc:
            url = "https://mainnet.helius-rpc.com/?api-key=test"

            def __init__(self, *args, **kwargs):
                pass

            def call(self, method, params, **kwargs):
                if method == "getAccountInfo":
                    return {"value": {"data": {"parsed": {"info": {"supply": str(int(supply * 10 ** dec)),
                                                                   "decimals": dec}}}}}
                if method == "getTransaction":
                    return by_sig[params[0]]
                if method in ("getTokenLargestAccounts", "getMultipleAccounts"):
                    return {"value": []}
                if method == "getSignaturesForAddress":
                    return []
                raise AssertionError((method, params))

        kinds = d["owner_kinds"]
        with mock.patch.object(launch_check, "Rpc", Rpc), \
                mock.patch.object(launch_check, "gt_holders", return_value=None), \
                mock.patch.object(solana_check, "launch_sigs", return_value=(rows, False)), \
                mock.patch.object(solana_check, "launch_txs", side_effect=lambda call, url, mint, early, notes: [
                    by_sig[r["signature"]] for r in early]), \
                mock.patch.object(solana_check, "account_kinds",
                                  side_effect=lambda call, ws: {w: kinds.get(w, "program") for w in ws}), \
                mock.patch.object(solana_check, "holding", return_value=0.0), \
                mock.patch.object(solana_check, "first_funders", return_value=([], 0, 0)), \
                mock.patch.object(solana_check.snipers, "solana_wallet_profiles", return_value={}), \
                mock.patch.object(solana_check.solana_traps, "mint_trap_findings", return_value=([], [], [])), \
                mock.patch.object(solana_check.solana_liquidity, "apply_solana_checks",
                                  return_value={"flags": [], "notes": [], "cant_check": []}), \
                mock.patch.object(solana_check.holder_patterns, "solana_holder_pattern_flags", return_value=([], [])), \
                mock.patch.object(solana_cluster_selling, "add_solana_cluster_selling", return_value={}), \
                mock.patch.object(creator, "_solana_history_launches",
                                  side_effect=lambda call, wallet, mint, ts, stop: (history.get(wallet, []), None)), \
                mock.patch.object(creator, "fetch_dex_metrics", return_value={}), \
                mock.patch.object(creator_network, "add_solana_creator_network"), \
                mock.patch.object(dump_explainer, "add_solana_dump_explainer"):
            return solana_check.check_solana(launch_check, d["mint"], None)

    def b00b5(self):
        d = load("solana_dbc_creator.json.gz")["b00b5"]
        fee_config, create, _ = d["txs"]
        admin = solana_check.fee_payer(fee_config)
        # Bags' admin wallet pays every Bags coin's fee-config tx, so its history shows other Bags launches
        history = {admin: [{"address": f"OtherBagsCoin{i}", "ts": fee_config["blockTime"] - 3600 * i} for i in range(1, 6)]}
        return d, admin, fee_config, create, history

    def test_b00b5_creator_is_the_dev_not_bags_admin_wallet(self):
        d, admin, _, create, history = self.b00b5()
        launch_wallet, dev = solana_check.fee_payer(create), signers(create)[2]
        out = self.run_check(d, history)
        self.assertEqual(out["creator"], dev)
        self.assertNotIn(out["creator"], (admin, launch_wallet))
        self.assertEqual((out["launch"]["block"], out["launch"]["ts"]), (create["slot"], create["blockTime"]))
        self.assertNotIn("serial launcher", out["verdict"])
        self.assertNotIn("CREATOR_HISTORY", [c["code"] for c in out["flag_codes"]])
        # the dev's 0.12% bought inside the create and its sale are the creator's
        sale = [x for x in out["notes"] + out["extra_flags"] if x.startswith(f"The creator wallet {dev} ")]
        self.assertEqual(len(sale), 1, out["notes"])
        self.assertIn("0.12%", sale[0])
        self.assertIn("2hzxScMejksfyRxZ", sale[0])

    def test_non_bags_dbc_create_keeps_the_fee_payer(self):
        # account 2 is the fee payer and the only other signer is the mint
        d = load("solana_dbc_creator.json.gz")["dbc_plain"]
        create = d["txs"][0]
        self.assertEqual(sorted(signers(create)), sorted([solana_check.fee_payer(create), d["mint"]]))
        out = self.run_check(d, {})
        self.assertEqual(out["creator"], solana_check.fee_payer(create))
        self.assertFalse([n for n in out["notes"] if "besides its fee payer" in n], out["notes"])

    def test_pump_fun_create_keeps_the_fee_payer(self):
        with gzip.open(os.path.join(HERE, "fixtures", "solana_pool_wash_ninu.json.gz"), "rt", encoding="utf-8") as f:
            d = dict(json.load(f), decimals=6)
        first = min(d["txs"], key=lambda t: (t["slot"], t["transactionIndex"]))
        d["txs"] = sorted(d["txs"], key=lambda t: (t["slot"], t["transactionIndex"]))
        out = self.run_check(d, {})
        self.assertEqual(out["creator"], solana_check.fee_payer(first))
        self.assertFalse([n for n in out["notes"] if "besides its fee payer" in n], out["notes"])

    def test_unknown_program_create_with_another_signer_gets_a_note(self):
        # the B00B5 create as if from a launchpad program the check doesn't read: the fee payer stays the creator
        d, _, _, create, _ = self.b00b5()
        create = copy.deepcopy(create)
        for ix in create["transaction"]["message"]["instructions"]:
            if ix.get("programId") == solana_check.DBC:
                ix["programId"] = "UnknownLaunchpad1111111111111111111111111"
        d = dict(d, txs=[create])
        out = self.run_check(d, {})
        self.assertEqual(out["creator"], solana_check.fee_payer(create))
        self.assertIn("The create transaction had 1 signer besides its fee payer and the mint; the fee payer, read as "
                      "the creator, may be a launchpad or relayer paying for someone else's coin.", out["notes"])


if __name__ == "__main__":
    unittest.main()
