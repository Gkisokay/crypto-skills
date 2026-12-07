import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import contract_traps as ct  # noqa: E402


TOKEN = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
POOL = "0xcccccccccccccccccccccccccccccccccccccccc"
POOL2 = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
ROUTER = "0x4752ba5dbc23f44d87826276bf6fd6b1c372ad24"
WETH = "0x4200000000000000000000000000000000000006"
OWNER = "0xdddddddddddddddddddddddddddddddddddddddd"
PROBE = "0x1111111111111111111111111111111111111111"
BASE_V2_FACTORY = "0x8909dc15e40173ff4699343b6eb8132c65e18ec6"
BASE_V3_FACTORY = "0x33128a8fc17869897dce68ed026d694621f6fdfd"
RH_V2_FACTORY = "0x8bceaa40b9acdfaedf85adf4ff01f5ad6517937f"
RH_V2_ROUTER = "0x89e5db8b5aa49aa85ac63f691524311aeb649eba"
RH_WETH = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
BEACON = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
ERC7201_ERC20 = 0x52c63247e1f47db19d5ce0460030c497f067ca4cebf71ba98eeadabe20bace00


def _word_addr(addr):
    return "0" * 24 + addr.lower()[2:]


def _word_u256(n):
    return hex(int(n))[2:].zfill(64)


def _slot_map(order, addr, slot):
    a = _word_addr(addr)
    s = _word_u256(slot)
    if order == "vyper":
        return "0x" + ct.keccak256(bytes.fromhex(s + a)).hex()
    return "0x" + ct.keccak256(bytes.fromhex(a + s)).hex()


def _slot_allowance(order, owner, spender, slot):
    o = _word_addr(owner)
    sp = _word_addr(spender)
    s = _word_u256(slot)
    if order == "vyper":
        inner = ct.keccak256(bytes.fromhex(s + o)).hex()
        return "0x" + ct.keccak256(bytes.fromhex(inner + sp)).hex()
    inner = ct.keccak256(bytes.fromhex(o + s)).hex()
    return "0x" + ct.keccak256(bytes.fromhex(sp + inner)).hex()


class Reverted(RuntimeError):
    """Same name as launch_check.Reverted, which Rpc.call raises for a JSON-RPC execution revert."""


class FakeRpc:
    def __init__(self, *,
                 code_selectors=(),
                 owner_mode="renounced",
                 balance_layout=("solidity", 3),
                 allowance_layout=("solidity", 3),
                 tax_percent=0.0,
                 honeypot=False,
                 state_override_supported=True,
                 router=ROUTER,
                 wrapped=WETH,
                 factory=BASE_V2_FACTORY,
                 pool_fee=None,
                 preapproved=False,
                 reverting_selectors=(),
                 beacon=None,
                 pool_reverts=False,
                 swap_error=None,
                 swap_error_from=0,
                 other_pools=None):
        self.other_pools = dict(other_pools or {})  # pool -> factory; each is a token/wrapped pair with no fee()
        self.swap_error = swap_error
        self.swap_error_from = swap_error_from
        self.swap_calls = 0
        self.code_selectors = tuple(code_selectors)
        self.owner_mode = owner_mode
        self.balance_layout = balance_layout
        self.allowance_layout = allowance_layout
        self.tax_percent = tax_percent
        self.honeypot = honeypot
        self.state_override_supported = state_override_supported
        self.router = router
        self.wrapped = wrapped
        self.factory = factory
        self.pool_fee = pool_fee
        self.preapproved = preapproved
        self.reverting_selectors = tuple(reverting_selectors)
        self.beacon = beacon
        self.pool_reverts = pool_reverts
        self.calls = []
        self.expected_out = 700_000_000_000_000

    @staticmethod
    def _enc_uint_array(values):
        return "0x" + _word_u256(32) + _word_u256(len(values)) + "".join(_word_u256(v) for v in values)

    @staticmethod
    def _bal_of_data(addr):
        return "0x70a08231" + _word_addr(addr)

    @staticmethod
    def _allowance_data(owner, spender):
        return "0xdd62ed3e" + _word_addr(owner) + _word_addr(spender)

    @staticmethod
    def _owner_word(owner):
        return "0x" + "0" * 24 + owner[2:]

    def _code(self):
        raw = "".join("63" + s[2:] + "00" for s in self.code_selectors)
        return "0x" + raw

    def _state_diff(self, params):
        if len(params) < 3:
            return {}
        override = params[2] or {}
        token_override = override.get(TOKEN.lower()) or {}
        return {k.lower(): v for k, v in (token_override.get("stateDiff") or {}).items()}

    def _balance_from_override(self, params):
        if not self.balance_layout:
            return 0
        slot = _slot_map(self.balance_layout[0], PROBE, self.balance_layout[1]).lower()
        val = self._state_diff(params).get(slot)
        return int(val, 16) if val else 0

    def _allowance_from_override(self, params):
        if self.preapproved:
            return 2**256 - 1
        if not self.allowance_layout:
            return 0
        slot = _slot_allowance(self.allowance_layout[0], PROBE, self.router, self.allowance_layout[1]).lower()
        val = self._state_diff(params).get(slot)
        return int(val, 16) if val else 0

    def _swap_amount_out_min(self, data):
        return int(data[74:138], 16)

    def _amount_in(self, data):
        return int(data[10:74], 16)

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "eth_getStorageAt":
            if self.beacon and params[1] == ct.EIP1967_BEACON_SLOT:
                return "0x" + _word_addr(self.beacon)
            return "0x" + "0" * 64
        if method == "eth_getCode":
            return self._code() if params[0].lower() == TOKEN else "0x"
        if method != "eth_call":
            raise AssertionError((method, params))

        if len(params) > 2 and not self.state_override_supported:
            raise RuntimeError("invalid arguments; expected 2")

        call = params[0]
        to = (call.get("to") or "").lower()
        data = (call.get("data") or "0x").lower()
        sel = data[:10]

        if to == BEACON:
            raise RuntimeError("eth_call: execution reverted")

        if to == TOKEN:
            if sel in self.reverting_selectors:
                raise RuntimeError("eth_call: execution reverted")
            if sel == "0x8da5cb5b":
                if self.owner_mode == "missing":
                    raise RuntimeError("execution reverted")
                if self.owner_mode == "renounced":
                    return "0x" + "0" * 64
                return self._owner_word(OWNER)
            if sel == "0x70a08231":
                return hex(self._balance_from_override(params))
            if sel == "0xdd62ed3e":
                return hex(self._allowance_from_override(params))
            return "0x"

        if to in self.other_pools:
            if sel == "0x0dfe1681":
                return self._owner_word(TOKEN)
            if sel == "0xd21220a7":
                return self._owner_word(self.wrapped)
            if sel == "0xc45a0155":
                return self._owner_word(self.other_pools[to])
            raise RuntimeError("eth_call: execution reverted")

        if to == POOL:
            if self.pool_reverts:
                raise RuntimeError("eth_call: execution reverted")
            if sel == "0x0dfe1681":
                return self._owner_word(TOKEN)
            if sel == "0xd21220a7":
                return self._owner_word(self.wrapped)
            if sel == "0xc45a0155":
                return self._owner_word(self.factory)
            if sel == "0xddca3f43":
                if self.pool_fee is None:
                    raise RuntimeError("eth_call: execution reverted")
                return "0x" + _word_u256(self.pool_fee)
            raise AssertionError((to, data))

        if to in ct.ROUTER_BY_CHAIN.values() and to != self.router:
            # a Uniswap v2 router pricing a pair its own factory didn't make reverts, as on chain
            raise RuntimeError("eth_call: execution reverted")

        if to == self.router:
            if sel == "0xd06ca61f":
                amount_in = self._amount_in(data)
                return self._enc_uint_array([amount_in, self.expected_out])
            if sel == "0x791ac947":
                amount_out_min = self._swap_amount_out_min(data)
                self.swap_calls += 1
                if self.swap_error is not None and self.swap_calls > self.swap_error_from:
                    raise self.swap_error
                if self.honeypot:
                    raise RuntimeError("execution reverted: TOKEN_TRANSFER_BLOCKED")
                floor = int(self.expected_out * (100.0 - self.tax_percent) / 100.0)
                if amount_out_min > floor:
                    raise RuntimeError("execution reverted: INSUFFICIENT_OUTPUT_AMOUNT")
                return "0x"
            raise AssertionError((to, data))
        raise AssertionError((to, data))


class KeccakAndSelectors(unittest.TestCase):
    def test_keccak_vectors(self):
        self.assertEqual(
            ct.keccak256(b"").hex(),
            "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470",
        )

    def test_selector_vectors(self):
        self.assertEqual(ct.selector("transfer(address,uint256)"), "0xa9059cbb")
        self.assertEqual(ct.selector("balanceOf(address)"), "0x70a08231")
        self.assertEqual(ct.selector("approve(address,uint256)"), "0x095ea7b3")
        self.assertEqual(ct.selector("owner()"), "0x8da5cb5b")
        self.assertEqual(ct.selector("version()"), "0x54fd4d50")
        self.assertEqual(ct.selector("openTrading()"), "0xc9567bf9")


class ContractTraps(unittest.TestCase):
    def check(self, rpc, chain="base", market=None):
        return ct.check_contract_traps(
            rpc,
            TOKEN,
            chain,
            market or {"pairs": [POOL], "pair_liquidity": {POOL: 42000.0}},
            1_000_000_000_000_000_000_000_000,
        )

    def test_detects_solidity_slot_layout(self):
        out = self.check(FakeRpc(balance_layout=("solidity", 3), allowance_layout=("solidity", 3)))
        self.assertFalse(any("layout not found" in x for x in out["cant_check"]), out["cant_check"])
        self.assertFalse(any("Selling reverts in simulation" in x for x in out["flags"]), out["flags"])

    def test_detects_vyper_slot_layout(self):
        out = self.check(FakeRpc(balance_layout=("vyper", 3), allowance_layout=("vyper", 3)))
        self.assertFalse(any("layout not found" in x for x in out["cant_check"]), out["cant_check"])

    def test_unknown_layout_adds_cant_check_and_no_honeypot_flag(self):
        out = self.check(FakeRpc(balance_layout=None, allowance_layout=None, honeypot=True))
        self.assertTrue(any("balance storage layout not found" in x for x in out["cant_check"]), out["cant_check"])
        self.assertFalse(any("Selling reverts in simulation" in x for x in out["flags"]), out["flags"])

    def test_measures_35pct_tax_within_2pct(self):
        out = self.check(FakeRpc(tax_percent=35.0))
        msg = next(x for x in out["flags"] if "Selling loses about" in x)
        pct = float(re.search(r"about ([0-9.]+)%", msg).group(1))
        self.assertLessEqual(abs(pct - 35.0), 2.0, msg)

    def test_zero_tax_has_no_tax_flag(self):
        out = self.check(FakeRpc(tax_percent=0.0))
        self.assertFalse(any("Selling loses about" in x for x in out["flags"]), out["flags"])

    def test_honeypot_only_when_override_confirmed(self):
        flagged = self.check(FakeRpc(honeypot=True, balance_layout=("solidity", 3), allowance_layout=("solidity", 3)))
        self.assertTrue(any("Selling reverts in simulation" in x for x in flagged["flags"]), flagged["flags"])
        blocked = self.check(FakeRpc(honeypot=True, balance_layout=None, allowance_layout=None))
        self.assertFalse(any("Selling reverts in simulation" in x for x in blocked["flags"]), blocked["flags"])

    def test_renounced_owner_plus_mint_fn_no_flag(self):
        out = self.check(FakeRpc(code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="renounced"))
        self.assertFalse(any("can call mint(address,uint256)" in x for x in out["flags"]), out["flags"])

    def test_live_owner_plus_mint_fn_flags(self):
        out = self.check(FakeRpc(code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="live"))
        self.assertTrue(any("Owner " + OWNER in x and "mint(address,uint256)" in x for x in out["flags"]), out["flags"])

    def test_no_owner_function_with_mint_fn_adds_unknown_control_line(self):
        out = self.check(FakeRpc(code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="missing"))
        self.assertTrue(any("who can call them wasn't checked" in x for x in out["flags"]), out["flags"])

    def test_unknown_router_chain_adds_cant_check(self):
        out = self.check(FakeRpc(), chain="hyperevm")
        self.assertTrue(any("hyperevm" in x.lower() for x in out["cant_check"]), out["cant_check"])

    def test_v3_main_pool_is_named_and_keeps_owner_checks(self):
        rpc = FakeRpc(factory=BASE_V3_FACTORY, pool_fee=10000, honeypot=True,
                      code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="live")
        out = self.check(rpc)
        self.assertTrue(any("Owner " + OWNER in x for x in out["flags"]), out["flags"])
        self.assertFalse(any("Selling reverts" in x for x in out["flags"]), out["flags"])
        self.assertTrue(any("v3-style pool" in x for x in out["cant_check"]), out["cant_check"])
        self.assertFalse(any(p[0].get("to") == ROUTER for m, p in rpc.calls if m == "eth_call"))

    def test_unknown_factory_pair_is_not_sent_to_the_v2_router(self):
        rpc = FakeRpc(factory="0x420dd381b31aef6683db6b902084cb0ffece40da", honeypot=True)
        out = self.check(rpc)
        self.assertFalse(any("Selling reverts" in x for x in out["flags"]), out["flags"])
        self.assertTrue(any("0x420dd381b31aef6683db6b902084cb0ffece40da" in x for x in out["cant_check"]), out["cant_check"])

    def test_v3_main_pool_falls_back_to_the_largest_known_v2_pair(self):
        rpc = FakeRpc(factory=BASE_V3_FACTORY, pool_fee=10000, tax_percent=35.0,
                      other_pools={"0x9999999999999999999999999999999999999999": "0x420dd381b31aef6683db6b902084cb0ffece40da",
                                   POOL2: BASE_V2_FACTORY})
        market = {"pairs": [POOL, POOL2, "0x9999999999999999999999999999999999999999"],
                  "pair_liquidity": {POOL: 42000.0, "0x9999999999999999999999999999999999999999": 9000.0, POOL2: 5000.0}}
        out = self.check(rpc, market=market)
        self.assertTrue(any("Selling loses about" in x and POOL2 in x for x in out["flags"]), out["flags"])
        self.assertIn(f"Sell simulated on the Uniswap v2 pool {POOL2}, not the main pool.", out["cant_check"])
        self.assertFalse(any("only v2-style pairs are simulated" in x for x in out["cant_check"]), out["cant_check"])

    def test_fallback_skips_pairs_quoted_in_other_coins_and_finds_a_small_v2_pair(self):
        others = {f"0x{i:040x}": "0x420dd381b31aef6683db6b902084cb0ffece40da" for i in range(1, 7)}
        rpc = FakeRpc(factory=BASE_V3_FACTORY, pool_fee=10000, tax_percent=35.0, other_pools={**others, POOL2: BASE_V2_FACTORY})
        usdc = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
        market = {"pairs": [POOL, POOL2, *others],
                  "pair_liquidity": {POOL: 42000.0, POOL2: 5000.0, **{a: 9000.0 for a in others}},
                  "pair_quote_tokens": {POOL: WETH, POOL2: WETH, **{a: usdc for a in others}}}
        out = self.check(rpc, market=market)
        self.assertIn(f"Sell simulated on the Uniswap v2 pool {POOL2}, not the main pool.", out["cant_check"])
        self.assertFalse(any(p[0].get("to") in others for m, p in rpc.calls if m == "eth_call"))

    def test_unknown_main_pool_without_a_known_v2_pair_keeps_the_couldnt_run_line(self):
        rpc = FakeRpc(factory=BASE_V3_FACTORY, pool_fee=10000, honeypot=True,
                      other_pools={POOL2: "0x420dd381b31aef6683db6b902084cb0ffece40da"})
        out = self.check(rpc, market={"pairs": [POOL, POOL2], "pair_liquidity": {POOL: 42000.0, POOL2: 5000.0}})
        self.assertFalse(any("Selling" in x for x in out["flags"]), out["flags"])
        self.assertTrue(any(f"main pool {POOL}" in x and "v3-style pool" in x for x in out["cant_check"]), out["cant_check"])
        self.assertFalse(any(x.startswith("Sell simulated on") for x in out["cant_check"]), out["cant_check"])
        self.assertFalse(any(p[0].get("to") == ROUTER for m, p in rpc.calls if m == "eth_call"))

    def test_known_v2_fallback_pair_under_100_real_is_an_empty_pool(self):
        rpc = FakeRpc(factory=BASE_V3_FACTORY, pool_fee=10000, honeypot=True, other_pools={POOL2: BASE_V2_FACTORY})
        market = {"pairs": [POOL, POOL2], "pair_liquidity": {POOL: 42000.0, POOL2: 150.0},
                  "pair_real_liquidity": {POOL: 21000.0, POOL2: 40.0}}
        out = self.check(rpc, market=market)
        self.assertFalse(any("Selling" in x for x in out["flags"]), out["flags"])
        self.assertTrue(any(POOL2 in x and "sell not simulated" in x and "under $100" in x for x in out["cant_check"]),
                        out["cant_check"])
        self.assertFalse(any(p[0].get("to") == ROUTER for m, p in rpc.calls if m == "eth_call"))

    def test_reverting_tax_getter_leaves_the_sell_simulation_intact(self):
        sel = ct.selector("sellTax()")
        out = self.check(FakeRpc(code_selectors=[sel], reverting_selectors=[sel], tax_percent=35.0))
        self.assertTrue(any("Selling loses about" in x for x in out["flags"]), out["flags"])

    def test_reverting_beacon_falls_back_to_token_code(self):
        out = self.check(FakeRpc(beacon=BEACON, code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="live"))
        self.assertTrue(any("Owner " + OWNER in x for x in out["flags"]), out["flags"])

    def test_sell_simulation_failure_keeps_other_trap_results(self):
        out = self.check(FakeRpc(pool_reverts=True, code_selectors=[ct.selector("mint(address,uint256)")], owner_mode="live"))
        self.assertTrue(any("Owner " + OWNER in x for x in out["flags"]), out["flags"])
        self.assertTrue(any(x.startswith("Sell simulation couldn't finish") for x in out["cant_check"]), out["cant_check"])

    def test_robinhood_uniswap_v2_pair_is_simulated(self):
        rpc = FakeRpc(router=RH_V2_ROUTER, wrapped=RH_WETH, factory=RH_V2_FACTORY, tax_percent=35.0)
        out = self.check(rpc, chain="robinhood")
        self.assertTrue(any("Selling loses about" in x and RH_V2_ROUTER in x for x in out["flags"]), out)

    def test_robinhood_constants(self):
        self.assertEqual(ct.ROUTER_BY_CHAIN["robinhood"], RH_V2_ROUTER)
        self.assertEqual(ct.WRAPPED_BY_CHAIN["robinhood"], RH_WETH)
        self.assertEqual(ct.FACTORY_TO_ROUTER[RH_V2_FACTORY], RH_V2_ROUTER)

    def test_erc7201_base_slot(self):
        self.assertEqual(ct.ERC7201_ERC20_SLOT, ERC7201_ERC20)
        h = int(ct.keccak256(b"openzeppelin.storage.ERC20").hex(), 16) - 1
        self.assertEqual(int(ct.keccak256(h.to_bytes(32, "big")).hex(), 16) & ~0xFF, ERC7201_ERC20)

    def test_detects_oz5_namespaced_storage(self):
        out = self.check(FakeRpc(balance_layout=("solidity", ERC7201_ERC20), allowance_layout=("solidity", ERC7201_ERC20 + 1),
                                 tax_percent=35.0))
        self.assertFalse(any("layout not found" in x for x in out["cant_check"]), out["cant_check"])
        self.assertTrue(any("Selling loses about" in x for x in out["flags"]), out["flags"])

    def test_preapproved_router_skips_the_allowance_probe(self):
        rpc = FakeRpc(preapproved=True, allowance_layout=None, tax_percent=35.0)
        out = self.check(rpc)
        self.assertFalse(any("layout not found" in x for x in out["cant_check"]), out["cant_check"])
        self.assertTrue(any("Selling loses about" in x for x in out["flags"]), out["flags"])

    def test_empty_pool_is_not_called_a_failed_sell(self):
        for market in ({"pairs": [POOL], "pair_liquidity": {POOL: 180.0}, "pair_real_liquidity": {POOL: 40.0}},
                       {"pairs": [POOL], "pair_liquidity": {POOL: 0.0}}):
            rpc = FakeRpc(honeypot=True)
            out = self.check(rpc, market=market)
            self.assertFalse(any("Selling reverts" in x for x in out["flags"]), out["flags"])
            self.assertTrue(any("sell not simulated" in x for x in out["cant_check"]), out["cant_check"])
            self.assertFalse(any(p[0].get("to") == ROUTER for m, p in rpc.calls if m == "eth_call"))

    def test_rpc_failure_during_sell_is_not_a_failed_sell(self):
        for err in (RuntimeError("eth_call: HTTP 429 Too Many Requests"), TimeoutError("RPC deadline reached"),
                    RuntimeError("eth_call: {'code': -32000, 'message': 'header not found'}")):
            for start in (0, 1):
                out = self.check(FakeRpc(swap_error=err, swap_error_from=start, tax_percent=1.0))
                self.assertFalse(any("Selling" in x for x in out["flags"]), (err, start, out["flags"]))
                self.assertTrue(any("the RPC failed during the sell simulation" in x for x in out["cant_check"]),
                                (err, start, out["cant_check"]))

    def test_execution_revert_during_sell_is_a_failed_sell(self):
        for err in (Reverted("eth_call: {'code': 3, 'message': 'execution reverted', 'data': '0x08c379a0'}"),
                    Reverted("eth_call: {'code': 3, 'message': 'TRANSFER_FAILED'}"),
                    RuntimeError("execution reverted: TRANSFER_FROM_FAILED")):
            out = self.check(FakeRpc(swap_error=err))
            self.assertTrue(any("Selling reverts in simulation" in x for x in out["flags"]), (err, out["flags"]))

    def test_invalid_opcode_during_sell_is_a_failed_sell(self):
        for err in (RuntimeError("eth_call: {'code': -32000, 'message': 'invalid opcode: INVALID'}"),
                    RuntimeError("invalid opcode 0xfe")):
            out = self.check(FakeRpc(swap_error=err))
            self.assertTrue(any("Selling reverts in simulation" in x for x in out["flags"]), (err, out["flags"]))

    def test_out_of_gas_during_sell_is_named_not_flagged(self):
        line = "Sell simulation couldn't run: the sell ran out of gas, which some honeypots do; sell not simulated."
        for err in (RuntimeError("eth_call: {'code': -32000, 'message': 'out of gas'}"), RuntimeError("Out of gas")):
            out = self.check(FakeRpc(swap_error=err))
            self.assertFalse(any("Selling" in x for x in out["flags"]), (err, out["flags"]))
            self.assertIn(line, out["cant_check"])
        out = self.check(FakeRpc(swap_error=RuntimeError("eth_call: HTTP 429 Too Many Requests")))
        self.assertNotIn(line, out["cant_check"])
        self.assertTrue(any("the RPC failed during the sell simulation" in x for x in out["cant_check"]), out["cant_check"])

    def test_live_pool_with_unknown_liquidity_is_still_simulated(self):
        out = self.check(FakeRpc(honeypot=True), market={"pairs": [POOL], "pair_liquidity": {}})
        self.assertTrue(any("Selling reverts in simulation" in x for x in out["flags"]), out["flags"])

    def test_every_eth_call_sends_even_length_hex(self):
        rpc = FakeRpc(tax_percent=35.0)
        self.check(rpc)
        even = re.compile(r"0x([0-9a-f]{2})*")
        for method, params in rpc.calls:
            if method != "eth_call":
                continue
            self.assertTrue(even.fullmatch(params[0]["data"]), params[0]["data"])
            for cfg in (params[2] if len(params) > 2 else {}).values():
                for slot, val in (cfg.get("stateDiff") or {}).items():
                    self.assertTrue(even.fullmatch(slot) and even.fullmatch(val), (slot, val))

    def test_router_and_wrapped_addresses_are_20_bytes(self):
        for table in (ct.ROUTER_BY_CHAIN, ct.WRAPPED_BY_CHAIN):
            for chain, address in table.items():
                self.assertEqual(len(address), 42, chain)


if __name__ == "__main__":
    unittest.main()
