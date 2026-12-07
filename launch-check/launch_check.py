#!/usr/bin/env python3
"""Launch check: who launched a token, who bought first, who funded them, and who holds it now.

Usage:  python3 launch_check.py <token address> [--chain ethereum|base|bsc|robinhood|elysium|hyperevm] [--json] [--timings] [--debug]
                                               [--quick] [--any-age] [--deep] [--no-serial]
        (Solana mints are detected by their address format)
        Older EVM coins run the launch, creator, funder and holder checks automatically (takes minutes)
        --quick skips those checks when DexScreener provides an older EVM coin's age; it does not change Solana
        --any-age remains accepted as a compatibility alias

Public RPCs by default. PUBLICNODE_TOKEN (free, allnodes.com/publicnode) unlocks archive data on Ethereum, Base, BNB and HyperEVM;
RPC_<CHAIN> (e.g. RPC_BASE) uses your own endpoint. Solana: HELIUS_API_KEY (free) or RPC_SOLANA.
Robinhood Chain funders: BLOCKSCOUT_API_KEY (free, dev.blockscout.com), optional.
Stdlib only. Reports what it found and what it could not check; it never says a coin is safe.
Known infrastructure labels are empty until an exchange hot wallet, bridge or multisend contract is verified per chain.
"""
import collections
import copy
import contextlib
import http.client
import json
import math
import os
import random
import re
import threading
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import atomic_bundle
import blockscout_funders
import cluster_selling
import copycat
import holder_patterns
import pool_wash
import snipers
import verdict

UA = {"User-Agent": "launch-check/0.1 (+https://github.com/Gkisokay/crypto-skills)", "Content-Type": "application/json"}
EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
SOLANA_ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
DEAD = "0x000000000000000000000000000000000000dead"
ZERO_TOPIC = "0x" + "0" * 64
DEAD_TOPIC = "0x" + "0" * 24 + DEAD[2:]
BURN_V2 = "0xdccd412f0b1252819cb1fd330b93224ca42612892bb3f4f789976e6d81936496"  # Uniswap v2 and forks (PancakeSwap)
BURN_V3 = "0x0c396cd989a39f4459b5fa1aed6a9a8dcdbc45908acfd67e028cd568da98982c"  # Uniswap v3 and forks
COLLECT_V3 = "0x70935338e69775456a85ddef226c395fb668b63fa0115f5f20610b388e6ca9c0"
MINT_V2 = "0x4c209b5fc8ad50758f13e2e1088ba56a560dff690a1c6fef26394f4c03821c4f"
MINT_V3 = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"
# Ramses-style v3 (Elysium, some Robinhood pools): Mint with a uint256 index after the sender; Burn/Collect are standard
MINT_RAMSES = "0xd78218c0d304e8893cb3200abe394bbc8d5b7804d9c51f236df9fdcf481d02d3"
INCREASE_V3 = "0x3067048beee31b25b2f1681f88dac838c8bba36af25bfb2b7cf7473a5847e35f"
DECREASE_V3 = "0x26f6a048ee9138f2c0ce266f322cb99228e8d619ae2bff30c67f8dcf9d2377b4"
COLLECT_NFT = "0x40d0efd1a53d60ecbf40971b9daf7dc90178c3aadc7aab1765632738fa8b8f01"  # position manager Collect
INITIALIZE_V4 = "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
MODIFY_V4 = "0xf208f4912782fd25c7f114ca3723a2d5dd6f3bcc3ac8db5af63baa85f711d5ec"
SWAP_V4 = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"
# a pool trading: Uniswap v2 Sync and Swap (and forks), v3 Swap, PancakeSwap v3 Swap (two extra protocol-fee fields)
POOL_TRADE = ["0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1",
              "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",
              "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",
              "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"]
MAX_PRE_POOL_SENDERS = 200
# Uniswap v4's PoolManager holds every v4 pool's tokens: the only Initialize emitter on each chain, read Nov 17 2026
# (Elysium's and Robinhood Chain's are v4-style managers too). HyperEVM showed none.
V4_POOL_MANAGERS = {"ethereum": "0x000000000004444c5dc75cb358380d2e3de08a90",
                    "base": "0x498581ff718922c3f8e6a244956af099b2652b2b",
                    "bsc": "0x28e2ea090877bf75740558f6bfb36a5ffee9e9df",
                    "robinhood": "0x8366a39cc670b4001a1121b8f6a443a643e40951",
                    "elysium": "0xe2e105d3f7209a9da11f83ccf3e7398a753823f1"}
V4_EXTSLOAD_MANAGERS = {V4_POOL_MANAGERS[chain] for chain in ("ethereum", "base", "elysium")}
MINIMUM_LIQUIDITY = 1000

# chunk = blocks per eth_getLogs call that the default RPC accepted in testing (Nov 10 2026)
CHAINS = {
    "ethereum": {"gt": "eth", "rpc": "https://ethereum-rpc.publicnode.com", "chunk": 10000,
                 "keyed_chunk": 50000, "keyed_workers": 6, "keyed_batch": 20},
    "base": {"gt": "base", "rpc": "https://base-rpc.publicnode.com", "chunk": 50000,
             "keyed_chunk": 100000, "keyed_workers": 6, "keyed_batch": 20},
    "bsc": {"gt": "bsc", "rpc": "https://bsc-rpc.publicnode.com", "chunk": 50000,
            "keyed_chunk": 100000, "keyed_workers": 6, "keyed_batch": 20},
    "robinhood": {"gt": "robinhood", "rpc": "https://rpc.mainnet.chain.robinhood.com", "chunk": 5000000,
                  "workers": 2, "batch": 5, "keyed_chunk": 5000000, "keyed_workers": 4, "keyed_batch": 10},
    "elysium": {"gt": None, "rpc": "https://rpc.elysium.kinetiq.xyz", "chunk": 5000, "workers": 2, "batch": 10,
                "rps": 8, "keyed_chunk": 150000, "keyed_workers": 6, "keyed_batch": 20},  # Kinetiq official, archive; Boxa's RPC closed to outside sites Nov 10
    "solana": {"gt": "solana", "rpc": None, "chunk": 0},  # handled by solana_check.py
    "hyperevm": {"gt": "hyperevm", "rpc": "https://hyperliquid-rpc.publicnode.com", "chunk": 1000,
                 "keyed_chunk": 20000, "keyed_workers": 6, "keyed_batch": 20},  # rpc.hyperliquid.xyz rate-limits too hard
}
KNOWN_INFRA = {chain: {} for chain in CHAINS if chain != "solana"}

LAUNCH_WINDOW_S = 180   # early buyers: transfers within this many seconds of the mint
FUNDING_LOOKBACK_DAYS = 7  # funders: first native-coin deposit into each early buyer, up to this far back
FUNDING_LOOKBACK_S = 3600  # fallback block scan when the RPC has pruned old balances
MAX_FUND_BLOCKS = 8000  # cap on blocks scanned for funders (fast chains get a shorter lookback)
MAX_LOGS = 150000       # holder replay gives up past this many transfers and falls back to summaries
KEYED_MAX_LOGS = 500000
WORKERS = 4            # parallel RPC requests (per-chain "workers" overrides); lower it if your RPC rate-limits
MIN_CLUSTER_SHARE = 0.005  # a funder cluster must have bought at least 0.5% of supply to be flagged
MIN_FDV_FLAG = 50000     # below this an FDV mismatch is noise (dead or rugged coins)
BUSY_NONCE = 1000       # a funder that has sent this many txs is likely an exchange, faucet or bot
EXCHANGE_NONCE = 20_000
MAX_AGE_DAYS = 7
MIN_POOL_USD = 1000
BUNDLE_WINDOW_S = 5
MAX_AIRDROP_WALLETS = 60  # launch.airdropped keeps the creator's biggest recipients, as many as rug watch reads
FUNDING_BUDGET_S = 60
MULTISEND_TRADE_BUDGET_S = 30  # the pool-trade read on multisend candidates; past it they stay unknown contracts
MAX_LOG_ADDRESSES = 10  # PublicNode refuses an eth_getLogs address list longer than this
MONO = time.monotonic
MAX_HUMAN_SPAN_S = 30 * 86400
INFLIGHT_RECOVERY_REPLIES = 20


def run_parallel_stages(stages, max_workers=4, on_complete=None, rpc=None, cancel_events=()):
    """Run isolated stage callables together and return outcomes in declared order."""
    completed = {}
    executor = ThreadPoolExecutor(max_workers=max_workers)
    futures = {}
    try:
        futures = {executor.submit(stage): name for name, stage in stages}
        for future in as_completed(futures):
            name = futures[future]
            try:
                completed[name] = future.result()
            except Exception as error:
                completed[name] = error
            if on_complete is not None:
                on_complete(name, completed[name])
    except BaseException:
        if rpc is not None and hasattr(rpc, "cancel_work"):
            rpc.cancel_work()
        for event in cancel_events:
            event.set()
        for future in futures:
            future.cancel()
        kwargs = {"wait": False}
        if sys.version_info >= (3, 9):
            kwargs["cancel_futures"] = True
        executor.shutdown(**kwargs)
        raise
    else:
        executor.shutdown(wait=True)
    return {name: completed[name] for name, _stage in stages}


def _rpc_settings(chain):
    cfg = CHAINS[chain]
    rpc_env = "RPC_" + chain.upper()
    custom_url = os.environ.get(rpc_env)
    token = os.environ.get("PUBLICNODE_TOKEN")
    publicnode_keyed = bool(token and "publicnode.com" in (cfg.get("rpc") or ""))
    keyed = bool(custom_url or publicnode_keyed)
    url = custom_url or cfg["rpc"]
    if publicnode_keyed and not custom_url:
        url = url.rstrip("/") + "/" + token
    chunk = cfg.get("keyed_chunk", cfg["chunk"]) if keyed else cfg["chunk"]
    workers = cfg.get("keyed_workers", cfg.get("workers", WORKERS)) if keyed else cfg.get("workers", WORKERS)
    batch = cfg.get("keyed_batch", cfg.get("batch", 20)) if keyed else cfg.get("batch", 20)
    chunk = max(int(os.environ.get("LAUNCH_CHECK_CHUNK", chunk)), 1)
    workers = max(int(os.environ.get("LAUNCH_CHECK_WORKERS", workers)), 1)
    default_inflight = 5 if keyed else workers
    max_inflight = max(int(os.environ.get("LAUNCH_CHECK_MAX_INFLIGHT", default_inflight)), 2)
    return {"url": url, "chunk": chunk, "workers": workers, "batch": batch,
            "rps": None if custom_url else cfg.get("rps"), "max_inflight": max_inflight,
            "replay_cap": KEYED_MAX_LOGS if keyed else MAX_LOGS}


def http_json(url, body=None, tries=7, deadline=None, retry_hook=None, rate_limit_hook=None,
              request_context=None, backoff_hook=None, cancel_event=None):
    data = json.dumps(body).encode() if body is not None else None
    for i in range(tries):
        if deadline is None:
            timeout = 60
        else:
            left = deadline - MONO()
            if left <= 0:
                raise TimeoutError("RPC deadline reached")
            timeout = max(min(left, 60), 0.05)
        if i and retry_hook is not None:
            retry_hook(1)
        try:
            context = request_context() if request_context is not None else contextlib.nullcontext()
            with context:
                with urllib.request.urlopen(urllib.request.Request(url, data, UA), timeout=timeout) as r:
                    return json.load(r)
        # OSError covers URLError, timeouts (socket.timeout is not TimeoutError on Python 3.9), resets and TLS errors
        # raised while the body is read; HTTPException covers truncated replies
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as e:
            if isinstance(e, http.client.InvalidURL):
                raise
            if isinstance(e, urllib.error.HTTPError) and e.code == 429 and rate_limit_hook is not None:
                rate_limit_hook(1)
            if isinstance(e, urllib.error.HTTPError) and e.code == 403:
                msg = e.read().decode(errors="replace")
                if "archive" in msg.lower():  # publicnode without a token: old state is refused, not throttled
                    raise RuntimeError(msg) from e
            if isinstance(e, urllib.error.HTTPError) and e.code == 400:
                # some RPCs send a JSON-RPC error (e.g. a refused log range) as HTTP 400; the caller decides what it means
                try:
                    reply = json.loads(e.read())
                except ValueError:
                    raise e from None
                if isinstance(reply, dict) and "error" in reply:
                    return reply
                raise
            # publicnode answers 403, not 429, when it throttles
            if i == tries - 1 or (isinstance(e, urllib.error.HTTPError) and e.code not in (403, 429, 500, 502, 503, 504)):
                raise
            wait = min(2 ** i, 30) * (0.5 + random.random())
            if deadline is not None:
                left = deadline - MONO()
                if left <= 0:
                    raise TimeoutError("RPC deadline reached")
                wait = min(wait, left)
            if wait > 0:
                if backoff_hook is None:
                    if cancel_event is not None and cancel_event.wait(wait):
                        raise RuntimeError("HTTP work cancelled")
                    if cancel_event is None:
                        time.sleep(wait)  # jitter so parallel workers don't retry in step
                else:
                    backoff_hook(wait)


_HTTP_JSON_IMPL = http_json


class Reverted(RuntimeError):
    """The contract call itself failed (not the RPC): don't retry it."""


class PrunedState(RuntimeError):
    """The RPC doesn't have historical state at that block."""


class StageTimer:
    def __init__(self, report, rpc=None, clock=None, start_time=None):
        self.report = report
        self.rpc = rpc
        self.clock = clock or MONO
        now = self.clock()
        self.wall_started = now if start_time is None else start_time
        self.total_rpc_started = self._rpc_count()
        self.total_rate_limited_started = self._rate_limited_count()
        self.active = None
        self.stage_started = now
        self.stage_rpc_started = self.total_rpc_started
        self.stage_rate_limited_started = self.total_rate_limited_started
        self.paused = False

    def _rpc_count(self):
        return getattr(self.rpc, "request_count", 0) if self.rpc is not None else 0

    def _rate_limited_count(self):
        return getattr(self.rpc, "rate_limited", 0) if self.rpc is not None else 0

    def stage(self, name):
        now = self.clock() if self.active is not None or self.paused else self.stage_started
        self._record(now)
        self.active = name
        self.paused = False
        self.stage_started = now
        self.stage_rpc_started = self._rpc_count()
        self.stage_rate_limited_started = self._rate_limited_count()

    def stop(self):
        if self.active is not None:
            self._record(self.clock())
            self.paused = True

    def _record(self, now):
        if self.active is None:
            return
        timings = self.report.setdefault("timings", {})
        previous = timings.get(self.active, {"seconds": 0.0, "rpc_calls": 0, "rate_limited": 0})
        timings[self.active] = {
            "seconds": round(previous["seconds"] + max(now - self.stage_started, 0.0), 3),
            "rpc_calls": previous["rpc_calls"] + max(self._rpc_count() - self.stage_rpc_started, 0),
            "rate_limited": previous.get("rate_limited", 0) + max(
                self._rate_limited_count() - self.stage_rate_limited_started, 0,
            ),
        }
        self.active = None

    def finish(self):
        now = self.clock()
        self._record(now)
        total = {
            "seconds": round(max(now - self.wall_started, 0.0), 3),
            "rpc_calls": max(self._rpc_count() - self.total_rpc_started, 0),
            "rate_limited": max(self._rate_limited_count() - self.total_rate_limited_started, 0),
        }
        if self.rpc is not None and hasattr(self.rpc, "max_inflight"):
            total["max_inflight"] = self.rpc.max_inflight
        self.report.setdefault("timings", {})["total"] = total


class Rpc:
    def __init__(self, url, chunk, workers, batch_size=20, rps=None, max_inflight=None):
        self.url, self.workers, self.batch_size = url, workers, batch_size
        self._chunk, self._chunk_lock = chunk, threading.Lock()
        self.rps, self._next, self._lock = rps, 0.0, threading.Lock()
        self._request_count, self._rate_limited, self._count_lock = 0, 0, threading.Lock()
        self._inflight_condition = threading.Condition()
        self._inflight = 0
        self._inflight_ceiling = max(int(max_inflight or workers), 2)
        self._max_inflight = self._inflight_ceiling
        self._clean_replies = 0
        self._stage_local = threading.local()
        self._stage_counts = collections.defaultdict(lambda: [0, 0])
        self._cancelled = threading.Event()

    def cancel_work(self):
        self._cancelled.set()
        with self._inflight_condition:
            self._inflight_condition.notify_all()

    def _raise_if_cancelled(self):
        if self._cancelled.is_set():
            raise RuntimeError("RPC work cancelled")

    @property
    def chunk(self):
        with self._chunk_lock:
            return self._chunk

    @chunk.setter
    def chunk(self, value):
        with self._chunk_lock:
            self._chunk = value

    @property
    def request_count(self):
        with self._count_lock:
            return self._request_count

    @property
    def rate_limited(self):
        with self._count_lock:
            return self._rate_limited

    @property
    def max_inflight(self):
        with self._inflight_condition:
            return self._max_inflight

    def _count_requests(self, count):
        with self._count_lock:
            self._request_count += count
            stage = getattr(self._stage_local, "name", None)
            if stage is not None:
                self._stage_counts[stage][0] += count

    def _count_rate_limits(self, count):
        with self._count_lock:
            self._rate_limited += count
            stage = getattr(self._stage_local, "name", None)
            if stage is not None:
                self._stage_counts[stage][1] += count

    def _rate_limited_reply(self, count):
        self._count_rate_limits(count)
        with self._inflight_condition:
            self._max_inflight = max(self._max_inflight - count, 2)
            self._clean_replies = 0

    def _clean_reply(self):
        with self._inflight_condition:
            if self._max_inflight >= self._inflight_ceiling:
                return
            self._clean_replies += 1
            if self._clean_replies >= INFLIGHT_RECOVERY_REPLIES:
                self._max_inflight += 1
                self._clean_replies = 0
                self._inflight_condition.notify_all()

    @contextlib.contextmanager
    def _inflight_slot(self, deadline=None):
        with self._inflight_condition:
            while self._inflight >= self._max_inflight:
                self._raise_if_cancelled()
                timeout = None if deadline is None else deadline - MONO()
                if timeout is not None and timeout <= 0:
                    raise TimeoutError("RPC deadline reached")
                self._inflight_condition.wait(timeout=timeout)
            self._raise_if_cancelled()
            self._inflight += 1
        try:
            yield
        finally:
            with self._inflight_condition:
                self._inflight -= 1
                self._inflight_condition.notify_all()

    @contextlib.contextmanager
    def account_stage(self, name):
        previous = getattr(self._stage_local, "name", None)
        self._stage_local.name = name
        try:
            yield
        finally:
            self._stage_local.name = previous

    def stage_counts(self, name):
        with self._count_lock:
            return tuple(self._stage_counts[name])

    def _with_stage(self, name, function, *args, **kwargs):
        with self.account_stage(name):
            return function(*args, **kwargs)

    def _shrink_chunk(self, limit):
        with self._chunk_lock:
            self._chunk = min(self._chunk, limit)

    def _pace(self, n, deadline=None):
        """Hold requests to the RPC's published rate; a batch of n calls counts as n requests (Conduit, Helius)."""
        self._raise_if_cancelled()
        if not self.rps:
            return
        with self._lock:
            now = MONO()
            start = max(now, self._next)
            if deadline is not None and start >= deadline:
                raise TimeoutError("RPC deadline reached")
            self._next = start + n / self.rps
        if self._cancelled.wait(max(start - now, 0)):
            self._raise_if_cancelled()

    @staticmethod
    def _is_revert(err):
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
        return (isinstance(err, dict) and err.get("code") == 3) or "revert" in msg.lower()

    @staticmethod
    def _is_logs_range_error(msg):
        msg = msg.lower()
        return "block range" in msg or "narrow the block range" in msg or "query spans" in msg

    @staticmethod
    def _is_logs_max_results_error(msg):
        msg = msg.lower()
        return any(k in msg for k in ("max results", "more than", "too many results", "response size", "exceeds limit", "too big"))

    @staticmethod
    def _is_pruned_state(err):
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
        msg = msg.lower()
        return any(k in msg for k in ("historical state", "missing trie node", "header not found", "state not available"))

    def _request(self, url, body, deadline=None, retry_hook=None):
        slot = None
        slot_active = False

        def acquire_slot():
            nonlocal slot, slot_active
            self._raise_if_cancelled()
            slot = self._inflight_slot(deadline)
            slot.__enter__()
            slot_active = True

        def release_slot():
            nonlocal slot_active
            if slot_active:
                slot_active = False
                slot.__exit__(None, None, None)

        def backoff(wait):
            release_slot()
            try:
                if self._cancelled.wait(wait):
                    self._raise_if_cancelled()
            finally:
                if not self._cancelled.is_set():
                    acquire_slot()

        kwargs = {
            "deadline": deadline,
            "rate_limit_hook": self._rate_limited_reply,
        }
        if http_json is _HTTP_JSON_IMPL:
            kwargs["backoff_hook"] = backoff
            kwargs["cancel_event"] = self._cancelled
        if retry_hook is not None:
            kwargs["retry_hook"] = retry_hook
        acquire_slot()
        try:
            response = http_json(url, body, **kwargs)
        finally:
            release_slot()
        rows = response if isinstance(response, list) else [response]
        rate_limited = sum(
            1 for row in rows
            if isinstance(row, dict) and "error" in row and self._is_rate_limit(row["error"])
        )
        if rate_limited:
            self._rate_limited_reply(rate_limited)
        else:
            self._clean_reply()
        return response

    @staticmethod
    def _is_missing_method(err):
        """The RPC doesn't serve this method (JSON-RPC -32601): asking again gets the same answer."""
        if isinstance(err, dict) and err.get("code") == -32601:
            return True
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
        return "method not found" in msg.lower()

    @staticmethod
    def _is_rate_limit(err):
        if isinstance(err, dict) and err.get("code") in (429, -32005):
            return True
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
        msg = msg.lower()
        return any(term in msg for term in ("rate limit", "rate-limit", "too many requests", "throttl"))

    def _retry_sleep(self, i, deadline=None):
        wait = min(2 ** i, 30) * (0.5 + random.random())
        if deadline is not None:
            left = deadline - MONO()
            if left <= 0:
                raise TimeoutError("RPC deadline reached")
            wait = min(wait, left)
        if wait > 0:
            if self._cancelled.wait(wait):
                self._raise_if_cancelled()

    def call(self, method, params, deadline=None, request_hook=None, retry_hook=None):
        retry_hook = request_hook if retry_hook is None else retry_hook
        for i in range(6):
            self._raise_if_cancelled()
            if deadline is not None and MONO() >= deadline:
                raise TimeoutError("RPC deadline reached")
            hook = request_hook if i == 0 else retry_hook
            if hook is not None:
                hook(1)
            self._pace(1, deadline=deadline)
            self._count_requests(1)
            request_kwargs = {"deadline": deadline}
            if retry_hook is not None:
                request_kwargs["retry_hook"] = retry_hook
            d = self._request(
                self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                **request_kwargs,
            )
            if "error" not in d:
                return d["result"]
            err = d["error"]
            if self._is_revert(err):
                raise Reverted(f"{method}: {err}")
            if self._is_pruned_state(err):
                raise PrunedState(f"{method}: {err}")
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
            if method == "eth_getLogs" and (self._is_logs_range_error(msg) or self._is_logs_max_results_error(msg)):
                raise RuntimeError(f"{method}: {err}")
            if self._is_missing_method(err):
                raise RuntimeError(f"{method}: {err}")
            if i == 5:
                raise RuntimeError(f"{method}: {err}")
            self._retry_sleep(i, deadline)

    def call_once(self, method, params, deadline=None, retry_hook=None):
        self._raise_if_cancelled()
        self._pace(1, deadline=deadline)
        self._count_requests(1)
        request_kwargs = {"deadline": deadline}
        if retry_hook is not None:
            request_kwargs["retry_hook"] = retry_hook
        d = self._request(
            self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            **request_kwargs,
        )
        if "error" not in d:
            return d["result"]
        err = d["error"]
        if self._is_revert(err):
            raise Reverted(f"{method}: {err}")
        if self._is_pruned_state(err):
            raise PrunedState(f"{method}: {err}")
        raise RuntimeError(f"{method}: {err}")

    def _call_or_none(self, method, params, deadline=None, request_hook=None, retry_hook=None):
        try:
            kwargs = {"deadline": deadline}
            if request_hook is not None:
                kwargs["request_hook"] = request_hook
            if retry_hook is not None:
                kwargs["retry_hook"] = retry_hook
            return self.call(method, params, **kwargs)
        except Reverted:
            return None  # same contract as a batch item: a reverted call reads as None

    def _batch(self, part, deadline=None, retry_hook=None):
        body = [{"jsonrpc": "2.0", "id": j, "method": m, "params": p} for j, (m, p) in enumerate(part)]
        last = None
        for i in range(6):
            self._raise_if_cancelled()
            if i and retry_hook is not None:
                retry_hook(len(part))
            self._pace(len(part), deadline=deadline)
            self._count_requests(len(part))
            request_kwargs = {"deadline": deadline}
            if retry_hook is not None:
                request_kwargs["retry_hook"] = lambda _count: retry_hook(len(part))
            res = self._request(self.url, body, **request_kwargs)
            if not isinstance(res, list):  # some RPCs don't take batches
                return [self._call_or_none(
                    m, p, deadline=deadline, request_hook=retry_hook, retry_hook=retry_hook,
                ) for m, p in part]
            got = {}
            retry = False
            errs = []
            for x in res:
                idx = x.get("id")
                if idx is None:
                    continue
                if "error" not in x:
                    got[idx] = x.get("result")
                    continue
                err = x["error"]
                if self._is_revert(err):
                    got[idx] = None
                elif self._is_pruned_state(err):
                    raise PrunedState(f"{part[idx][0]}: {err}")
                else:
                    retry = True
                    errs.append(err)
            if len(got) == len(part) and not retry:
                return [got[j] for j in range(len(part))]
            last = errs or [x["error"] for x in res if "error" in x]
            # an item that errored (often a per-item rate limit) would otherwise read as an empty block
            self._retry_sleep(i, deadline)
        raise RuntimeError(f"batch kept failing: {last[:1]}")

    def batch(self, calls, size=None, deadline=None, retry_hook=None):
        self._raise_if_cancelled()
        size = size or self.batch_size
        parts = [calls[i:i + size] for i in range(0, len(calls), size)]
        stage = getattr(self._stage_local, "name", None)
        with ThreadPoolExecutor(self.workers) as ex:
            return [x for part in ex.map(
                lambda p: self._with_stage(
                    stage, self._batch, p, deadline=deadline, retry_hook=retry_hook,
                ), parts,
            ) for x in part]

    def _range(self, flt, a, b, seen=None, deadline=None, charge=None, retry_charge=None):
        self._raise_if_cancelled()
        if seen:
            with seen[2]:
                if seen[0] > seen[1]:
                    return []  # past the caller's cap: logs() reports the scan as incomplete, so the rest isn't read
        if deadline is not None and MONO() >= deadline:
            raise TimeoutError("RPC deadline reached")
        kwargs = {}
        if deadline is not None:
            kwargs["deadline"] = deadline
        if charge is not None:
            kwargs["request_hook"] = charge
        if retry_charge is not None:
            kwargs["retry_hook"] = retry_charge
        try:
            got = self.call("eth_getLogs", [dict(flt, fromBlock=hex(a), toBlock=hex(b))], **kwargs)
        except RuntimeError as e:
            if b - a < 10:
                raise
            mid = (a + b) // 2  # the RPC refused the range (too many results or too wide): split it
            msg = str(e)
            if self._is_logs_range_error(msg):
                self._shrink_chunk(max(mid - a + 1, 10))  # hard block-range caps should tune later spans
            return self._range(flt, a, mid, seen, deadline, charge, retry_charge) + self._range(
                flt, mid + 1, b, seen, deadline, charge, retry_charge
            )
        if seen:
            with seen[2]:
                seen[0] += len(got)
        return got

    def logs(self, flt, frm, to, cap=None, deadline=None, charge=None, retry_charge=None, chunk=None,
             on_chunk=None):
        """Logs from block frm to to, fetched in parallel waves; stops early once past cap."""
        chunk = max(int(chunk or self.chunk), 1)
        spans = [(b, min(b + chunk - 1, to)) for b in range(frm, to + 1, chunk)]
        got = []
        seen = [0, cap, threading.Lock()] if cap else None  # [logs read so far, cap, counter lock]
        stage = getattr(self._stage_local, "name", None)
        with ThreadPoolExecutor(self.workers) as ex:
            for i in range(0, len(spans), self.workers * 2):
                self._raise_if_cancelled()
                for part in ex.map(
                    lambda ab: self._with_stage(
                        stage, self._range, flt, *ab, seen, deadline, charge, retry_charge,
                    ),
                    spans[i:i + self.workers * 2],
                ):
                    if on_chunk is None:
                        got += part
                    else:
                        on_chunk(part)
                count = seen[0] if seen is not None else len(got)
                if cap and count > cap:
                    return got, False
        return got, True

    def block_ts(self, n):
        for i in range(4):  # a load-balanced public RPC can answer from a node that hasn't seen the newest block yet
            blk = self.call("eth_getBlockByNumber", [hex(n), False])
            if blk:
                return int(blk["timestamp"], 16)
            time.sleep(0.5 * (i + 1))
        raise RuntimeError(f"eth_getBlockByNumber: block {n} is not available from this RPC")

    def block_at(self, t, head, head_ts, bt):
        """First block at or after time t. Searches only near t: public RPCs refuse very old blocks."""
        lo = max(int(head - (head_ts - t) / bt * 1.5) - 1000, 0)
        hi = head
        while lo < hi:
            m = (lo + hi) // 2
            if self.block_ts(m) < t:
                lo = m + 1
            else:
                hi = m
        return lo

    def eth_call(self, to, data):
        return self.call("eth_call", [{"to": to, "data": data}, "latest"])


def word(addr):
    return "0" * 24 + addr.lower()[2:]


def word_u256(n):
    return hex(n)[2:].zfill(64)


def words(data):
    return [int(data[2 + 64 * i:66 + 64 * i], 16) for i in range((len(data) - 2) // 64)]


def signed(n, bits):
    return n - (1 << bits) if n >= (1 << (bits - 1)) else n


def i256(hexword):
    return signed(int(hexword, 16), 256)


def decode_string(hexdata):
    b = bytes.fromhex(hexdata[2:])
    if len(b) >= 64:
        n = int.from_bytes(b[32:64], "big")
        return b[64:64 + n].decode(errors="replace")
    return b.rstrip(b"\0").decode(errors="replace")


def wallet_kind(code):
    """EOA, EIP-7702 smart EOA (still a person), or contract."""
    if code in (None, "0x"):
        return "person"
    if code.startswith("0xef0100"):
        return "person (7702)"
    return "contract"


def atomic_launch_bundle(rpc, token, tx_hash, mint_tx, supply_raw, sources):
    """ATOMIC_LAUNCH_BUNDLE read from the mint transaction's receipt (see atomic_bundle.py), or None. sources: known swap
    sources; any address that logged a pool trade in the receipt is one too."""
    logs = (rpc.call("eth_getTransactionReceipt", [tx_hash]) or {}).get("logs") or []
    trades = set(POOL_TRADE) | {SWAP_V4}
    sources = set(sources) | {l["address"].lower() for l in logs if (l.get("topics") or [None])[0] in trades}
    held = sorted(atomic_bundle.large_receipts(token, logs, supply_raw, sources))
    if len(held) < atomic_bundle.MIN_RECIPIENTS:
        return None
    kinds = {}
    for a, code in zip(held, rpc.batch([("eth_getCode", [a, "latest"]) for a in held])):
        kind = wallet_kind(code)
        kinds[a] = kind if kind != "contract" else (len(code) - 2) // 2
    found = atomic_bundle.detect(token, logs, mint_tx, kinds, supply_raw, sources)
    if found:
        now = rpc.batch([("eth_call", [{"to": token, "data": "0x70a08231" + word(a)}, "latest"]) for a in found["wallets"]])
        found["held_now"] = sum(int(v or "0x0", 16) for v in now) / supply_raw
    return found


def real_fdv(price, total_supply, burned):
    return price * (total_supply - burned)


def funder_clusters(sends, creator, min_wallets=3):
    """sends: (funder, recipient) pairs. A cluster is a funder that paid 3+ early buyers, or the creator paying any."""
    by = collections.defaultdict(set)
    for f, r in sends:
        by[f].add(r)
    return {f: sorted(ws) for f, ws in by.items() if len(ws) >= min_wallets or f == creator}


def build_funder_clusters(chain, sends, creator, recv, total, held_all, nonces, early_buyers):
    rows = []
    for funder, wallets in funder_clusters(sends, creator).items():
        if funder in KNOWN_INFRA.get(chain, {}):
            continue
        bought = sum(recv.get(wallet, 0) for wallet in wallets) / total if total else 0.0
        if bought < MIN_CLUSTER_SHARE and funder != creator:
            continue
        nonce = nonces.get(funder, 0)
        rows.append({
            "funder": funder,
            "wallets": wallets,
            "bought_share": bought,
            "held_share": sum(held_all.get(wallet, 0) for wallet in wallets) / total if total else 0.0,
            "buyer_share": len(wallets) / early_buyers if early_buyers else 0.0,
            "busy": nonce >= BUSY_NONCE,
            "nonce": nonce,
        })
    return rows


def bundle_groups(open_ts, buys, total, held=None):
    """buys: wallet -> (amount bought, first-buy timestamp). held: the most the buyers held at once, when tokens
    resold inside the window would make the per-wallet sum overstate it (Solana)."""
    if not buys or total <= 0:
        return []
    rows = [(w, amt / total, ts) for w, (amt, ts) in buys.items() if amt > 0]
    if not rows:
        return []
    fast = [(w, sh, ts) for w, sh, ts in rows if ts - open_ts <= BUNDLE_WINDOW_S]
    if len(fast) >= 4:
        sizes = sorted(sh for _, sh, _ in fast)
        med = sizes[len(sizes) // 2] if len(sizes) % 2 else (sizes[len(sizes) // 2 - 1] + sizes[len(sizes) // 2]) / 2
        near = [(w, sh, ts) for w, sh, ts in fast if med > 0 and abs(sh - med) <= med * 0.10]
        took = sum(sh for _, sh, _ in near)
        if len(near) >= 4 and took >= 0.20:
            span = max(ts for _, _, ts in near) - open_ts
            s = f"{span:.2f}".rstrip("0").rstrip(".")
            return [{"wallets": [w for w, _, _ in near],
                     "text": f"Likely bundle: {len(near)} wallets bought {took:.1%} of supply within {s} s of trading opening, "
                             f"in near-identical sizes (~{med:.1%} each)."}]
    took_all = held / total if held is not None else sum(sh for _, sh, _ in rows)
    if took_all >= 0.30:
        span = max(ts for _, _, ts in rows) - open_ts
        when = "3 minutes" if span >= 170 else f"{max(1, math.ceil(span))} s"
        return [{"wallets": [w for w, _, _ in rows],
                 "text": f"{len(rows)} wallets took {took_all:.1%} of supply in the first {when} of trading."}]
    return []


def bundle_flags(open_ts, buys, total, wallet_profiles=None):
    groups = bundle_groups(open_ts, buys, total)
    groups = snipers.relabel_bundle_groups(groups, open_ts, buys, total, wallet_profiles or {})
    return [x["text"] for x in groups]


def wallet_flow_note(rpc, token, wallets, total, unit, complete, logs, replay_bal, pools, outflows=None,
                     outflow_first=None):
    wallets = sorted(set(wallets))
    if not wallets or total <= 0:
        return "; they hold 0.0% now."
    if replay_bal is None:
        res = rpc.batch([("eth_call", [{"to": token, "data": "0x70a08231" + word(w)}, "latest"]) for w in wallets])
        holds = {w: int(x or "0x0", 16) / unit for w, x in zip(wallets, res)}
    else:
        holds = {w: max(replay_bal.get(w, 0), 0) / unit for w in wallets}
    hold_share = sum(holds.values()) / total
    note = f"; they hold {hold_share:.1%} now"
    if not complete or replay_bal is None or (logs is None and outflows is None):
        return note + "."
    ws = set(wallets)
    out = collections.Counter()
    if outflows is not None:
        edges = [
            ((outflow_first or {}).get((wallet, to), 0), to, amount)
            for wallet in ws for to, amount in outflows.get(wallet, {}).items()
            if to not in ws
        ]
        for _order, to, amount in sorted(edges):
            out[to] += amount
    else:
        for l in logs:
            frm = "0x" + l["topics"][1][26:]
            if frm not in ws:
                continue
            to = "0x" + l["topics"][2][26:]
            if to in ws:
                continue
            out[to] += int(l["data"], 16) / unit
    sold = sum(amt for to, amt in out.items() if to in pools)
    moved = sum(amt for to, amt in out.items() if to not in pools)
    if sold > 0 and moved <= 0:
        return note + f" (sold {sold / total:.1%} into the pools)."
    if moved > 0:
        to, _ = max(((a, x) for a, x in out.items() if a not in pools), key=lambda x: x[1])
        k = "a plain wallet" if wallet_kind(rpc.batch([("eth_getCode", [to, "latest"])])[0]).startswith("person") else "a contract"
        to_hold = max(replay_bal.get(to, 0), 0) / unit / total
        sold_part = f" (sold {sold / total:.1%} into the pools);" if sold > 0 else ";"
        others = sum(1 for a in out if a not in pools)
        dest = f"to {to} ({k})" if others == 1 else f"to {others} other addresses, most of it to {to} ({k})"
        return note + f"{sold_part} {moved / total:.1%} moved {dest}, which holds {to_hold:.1%} now."
    return note + "."


def replay(logs):
    bal = collections.Counter()
    for l in logs:
        amt = int(l["data"], 16)
        bal["0x" + l["topics"][1][26:]] -= amt
        bal["0x" + l["topics"][2][26:]] += amt
    return bal


class TransferReplay:
    def __init__(self, cap, creator, token, swap_sources, launch_block, launch_window_blocks,
                 recent_from_block, unit=1, mint_tx_hash=None):
        self.cap = cap
        self.retention_limit = min(cap, MAX_LOGS)
        self.creator = creator
        self.token = token
        self.swap_sources = set(swap_sources)
        self.mint_tx_hash = (mint_tx_hash or "").lower()
        self.launch_block = launch_block
        self.launch_window_blocks = launch_window_blocks
        self.recent_from_block = recent_from_block
        self.unit = unit
        self.balances = collections.Counter()
        self.first_receive_block = {}
        self._source_pre_pairs = []
        self._source_pre_recipients = set()
        self._source_creator_pre_receipts = collections.Counter()
        self._source_pre_blocks = []
        self._source_pre_sends = []
        self._source_creator_pre_rows = []
        self._any_pre_pairs = []
        self._any_pre_recipients = set()
        self._any_creator_pre_receipts = collections.Counter()
        self._any_pre_blocks = []
        self._any_creator_pre_rows = []
        self._source_pre_snapshot = None
        self._any_pre_snapshot = None
        self.logs = []
        self.outflows = collections.defaultdict(collections.Counter)
        self.outflow_first = {}
        self.senders_seen = set()
        self.transfer_count = 0
        self.complete = True
        self.trimmed = False
        self.source_sale = None
        self.any_sale = None
        self.trades = cluster_selling.TradeStats(swap_sources, recent_from_block)

    def _snapshot_before(self, block, source):
        pairs = self._source_pre_pairs if source else self._any_pre_pairs
        blocks = self._source_pre_blocks if source else self._any_pre_blocks
        rows = self._source_creator_pre_rows if source else self._any_creator_pre_rows
        before = [pair for pair, pair_block in zip(pairs, blocks) if pair_block < block]
        receipts = collections.Counter()
        for row_block, recipient, amount in rows:
            if row_block < block:
                receipts[recipient] += amount
        return before, {to for _frm, to in before}, receipts

    def pre_state(self, source=True):
        snapshot = self._source_pre_snapshot if source else self._any_pre_snapshot
        if snapshot is not None:
            return snapshot
        if source:
            return self._source_pre_pairs, self._source_pre_recipients, self._source_creator_pre_receipts
        return self._any_pre_pairs, self._any_pre_recipients, self._any_creator_pre_receipts

    def pre_sends(self):
        """(from, to, tx hash, amount) of each transfer before the first source sale."""
        end = self.source_sale[0] if self.source_sale else None
        return [(frm, to, tx, amount) for (frm, to), block, (tx, amount)
                in zip(self._source_pre_pairs, self._source_pre_blocks, self._source_pre_sends)
                if end is None or block < end]

    @property
    def pre_pairs(self):
        return self.pre_state(source=True)[0]

    @property
    def pre_recipients(self):
        return self.pre_state(source=True)[1]

    @property
    def creator_pre_receipts(self):
        return self.pre_state(source=True)[2]

    def _keep_trimmed(self, log, block=None, frm=None, to=None):
        topics = log.get("topics") or []
        if len(topics) >= 3:
            frm = frm or "0x" + topics[1][26:]
            to = to or "0x" + topics[2][26:]
        block = int(log["blockNumber"], 16) if block is None else block
        start = (self.source_sale or self.any_sale or (None, None))[0]
        in_launch = start is not None and start <= block <= start + self.launch_window_blocks
        return (
            in_launch
            or block >= self.recent_from_block
            or frm == self.creator
            or to == self.creator
            or (log.get("transactionHash") or "").lower() == self.mint_tx_hash
        )

    def _trim_logs(self):
        self.logs = [log for log in self.logs if self._keep_trimmed(log)]

    def consume(self, logs):
        skip_to = {ZERO, DEAD, self.creator, self.token}
        for log in logs:
            self.transfer_count += 1
            if self.transfer_count > self.cap:
                self.complete = False
            keep_full = self.transfer_count <= self.retention_limit
            if keep_full:
                self.logs.append(log)
            elif not self.trimmed:
                self.trimmed = True
            topics = log.get("topics") or []
            if len(topics) < 3:
                if self.trimmed and self.transfer_count == self.retention_limit + 1:
                    self._trim_logs()
                continue
            block = int(log["blockNumber"], 16)
            frm = "0x" + topics[1][26:]
            to = "0x" + topics[2][26:]
            amount = int(log.get("data") or "0x0", 16)
            self.balances[frm] -= amount
            self.balances[to] += amount
            self.trades.add(block, frm, to, amount, log.get("transactionHash"))
            if to not in self.first_receive_block:
                self.first_receive_block[to] = block
            sale = frm not in (ZERO, self.creator, self.token) and to not in skip_to
            if sale and self.any_sale is None:
                self._any_pre_snapshot = self._snapshot_before(block, source=False)
                self.any_sale = (block, frm)
            source_sale = sale and (not self.swap_sources or frm in self.swap_sources)
            found_source_sale = source_sale and self.source_sale is None
            if found_source_sale:
                self._source_pre_snapshot = self._snapshot_before(block, source=True)
                self.source_sale = (block, frm)
                if self.trimmed:
                    self._trim_logs()
            if len(self.senders_seen) < MAX_PRE_POOL_SENDERS or frm in self.swap_sources or self.any_sale == (block, frm):
                self.senders_seen.add(frm)
            self.outflows[frm][to] += amount / self.unit
            self.outflow_first.setdefault((frm, to), self.transfer_count)

            if self.source_sale is None:
                self._source_pre_pairs.append((frm, to))
                self._source_pre_blocks.append(block)
                self._source_pre_sends.append((log.get("transactionHash"), amount / self.unit))
                self._source_pre_recipients.add(to)
                if frm == self.creator:
                    self._source_creator_pre_receipts[to] += amount / self.unit
                    self._source_creator_pre_rows.append((block, to, amount / self.unit))
            if self.any_sale is None:
                self._any_pre_pairs.append((frm, to))
                self._any_pre_blocks.append(block)
                self._any_pre_recipients.add(to)
                if frm == self.creator:
                    self._any_creator_pre_receipts[to] += amount / self.unit
                    self._any_creator_pre_rows.append((block, to, amount / self.unit))

            if self.trimmed and self.transfer_count == self.retention_limit + 1:
                self._trim_logs()
            if not keep_full and self._keep_trimmed(log, block, frm, to):
                self.logs.append(log)

    def early_logs(self, start, window_blocks):
        return [
            log for log in self.logs
            if start <= int(log["blockNumber"], 16) <= start + window_blocks
        ]

    def first_transaction_logs(self, limit=20):
        hashes = set()
        out = []
        for log in self.logs:
            tx_hash = log.get("transactionHash")
            if tx_hash and tx_hash not in hashes and len(hashes) >= limit:
                break
            out.append(log)
            if tx_hash:
                hashes.add(tx_hash)
        return out, len(hashes) >= limit


def holder_replay_advice(chain):
    if chain in ("ethereum", "base", "bsc", "hyperevm"):
        return "Set PUBLICNODE_TOKEN (free at allnodes.com/publicnode) for deeper history on supported EVM chains."
    name = chain.upper() if chain else "<CHAIN>"
    return f"Set RPC_{name} to a keyed archive RPC for deeper history on this chain."


def removal_time(rpc, last, first_add, start_ts):
    """When a removal happened, measured from that pool's own first liquidity add when the scan saw one.
    DexScreener's pool-creation times can be missing or late, which would otherwise give a negative time."""
    blk = int(last["blockNumber"], 16)
    ts = rpc.block_ts(blk)
    if first_add is not None and first_add <= blk:
        gap, since = ts - rpc.block_ts(first_add), "after liquidity was first added to that pool"
    else:
        gap, since = ts - start_ts, "after the first pool opened"
    span = human_span(gap)
    return f"{span} {since}" if span != "time unknown" else f"time unknown {since}"


def liquidity_pulls(rpc, pools, token, creator, frm, to, start_ts):
    """Wallets that took the bulk of a pool's liquidity out (Uniswap v2/v3-style Burn events), counted in the pool's
    other token and net of what the same wallet put back afterwards (Mint events), so a rebalance isn't a pull:
    flagged when one wallet's net removal is at least as much as the pool still holds."""
    if not pools:
        return []
    logs, _ = rpc.logs({"address": sorted(pools), "topics": [[BURN_V2, BURN_V3, MINT_V2, MINT_V3, MINT_RAMSES]]}, frm, to)
    moves = []  # (log, +1 added / -1 removed, amount0, amount1), in chain order
    for l in logs:
        ws = words(l["data"])
        if len(ws) < 2:
            continue
        kind = l["topics"][0]
        a0, a1 = ws[-2:] if kind in (BURN_V3, MINT_V3, MINT_RAMSES) else ws[:2]  # v3 data starts with the liquidity amount
        if a0 or a1:  # v3 positions poke fees with zero-amount burns
            moves.append((l, 1 if kind in (MINT_V2, MINT_V3, MINT_RAMSES) else -1, a0, a1))
    if not any(sign < 0 for _, sign, _, _ in moves):
        return []
    txs = sorted({l["transactionHash"] for l, _, _, _ in moves})
    senders = rpc.batch([("eth_getTransactionByHash", [h]) for h in txs])
    sender = {h: (tx or {}).get("from", "").lower() for h, tx in zip(txs, senders)}
    out = []
    for pool in sorted({l["address"].lower() for l, sign, _, _ in moves if sign < 0}):
        t0 = "0x" + rpc.eth_call(pool, "0x0dfe1681")[-40:]
        other = t0 if t0 != token else "0x" + rpc.eth_call(pool, "0xd21220a7")[-40:]
        unit = 10 ** int(rpc.eth_call(other, "0x313ce567"), 16)
        sym = decode_string(rpc.eth_call(other, "0x95d89b41"))
        left = int(rpc.eth_call(other, "0x70a08231" + word(pool)), 16) / unit
        took = collections.defaultdict(lambda: [0.0, None])  # wallet -> [net removed, last removal]
        first_add = None
        for l, sign, a0, a1 in moves:
            if l["address"].lower() != pool:
                continue
            if sign > 0 and first_add is None:
                first_add = int(l["blockNumber"], 16)
            w = took[sender[l["transactionHash"]]]
            amt = (a0 if t0 == other else a1) / unit
            if sign < 0:
                w[0] += amt
                w[1] = l
            else:
                w[0] = max(w[0] - amt, 0.0)
        out_total = sum(a for a, _ in took.values()) + left
        for who, (amt, last) in took.items():
            if not who or not last or amt <= 0 or amt < left:
                continue
            # once one wallet has emptied a pool, any later crumb is also "at least what's left": only the creator, or a
            # wallet that took most of what came out, is a pull
            if who != creator and amt < 0.5 * out_total:
                continue
            out.append(f"Liquidity pulled: {'The creator' if who == creator else 'Wallet'} {who} removed {amt:,.4g} {sym} "
                       f"from pool {pool}, {removal_time(rpc, last, first_add, start_ts)}; the pool has {left:,.4g} {sym} left. "
                       f"Last removal: tx {last['transactionHash']}")
    return out


def lp_findings(rpc, pool, creator, held, total, burned, kind):
    if total <= 0:
        return [], []
    rows = [(a, amt / total) for a, amt in held.items() if amt > 0 and a not in (ZERO, DEAD)]
    labels = {a: "creator" if a == creator else None for a, _ in rows}
    others = [a for a, _ in rows if labels[a] is None]
    codes = rpc.batch([("eth_getCode", [a, "latest"]) for a in others]) if others else []
    for a, c in zip(others, codes):
        labels[a] = wallet_kind(c)
    people = [(a, sh) for a, sh in rows if labels[a] == "creator" or labels[a].startswith("person")]
    contracts = [(a, sh) for a, sh in rows if labels[a] == "contract"]
    flags, notes = [], []
    if people:
        who, sh = max(people, key=lambda x: x[1])
        if sh >= 0.50:
            who = f"wallet {who}" + (" (the creator)" if who == creator else "")
            if kind == "v3":
                flags.append(f"Liquidity can be pulled: {who} controls {sh:.1%} of pool {pool}'s liquidity (v3 positions) "
                             "in a plain wallet (not burned or locked).")
            elif kind == "v4":
                flags.append(f"Liquidity can be pulled: {who} controls {sh:.1%} of pool {pool}'s liquidity (v4 positions) "
                             "in a plain wallet (not burned or locked).")
            else:
                flags.append(f"Liquidity can be pulled: {who} holds {sh:.1%} of pool {pool}'s LP tokens in a plain wallet "
                             "(not burned or locked).")
    if contracts and sum(sh for _, sh in contracts) >= 0.50:
        locker, _ = max(contracts, key=lambda x: x[1])
        sh = sum(x for _, x in contracts)
        if kind == "v3":
            notes.append(f"{sh:.1%} of pool {pool}'s liquidity (v3 positions) is controlled by contract {locker} "
                         "(may be a locker, or a multisig or smart wallet someone controls; check what it is and when it unlocks).")
        elif kind == "v4":
            notes.append(f"{sh:.1%} of pool {pool}'s liquidity is controlled by contract {locker} "
                         "(may be a launchpad, a locker, or a smart wallet someone controls; check whether it can withdraw).")
        else:
            notes.append(f"{sh:.1%} of pool {pool}'s LP tokens are in contract {locker} "
                         "(may be a locker, or a multisig or smart wallet someone controls; check what it is and when it unlocks).")
    if burned >= 0.95:
        if kind == "v3":
            notes.append(f"Pool {pool}'s liquidity (v3 positions) is burned ({burned:.1%}), so that liquidity can't be pulled.")
        elif kind == "v4":
            notes.append(f"Pool {pool}'s liquidity (v4 positions) is burned ({burned:.1%}), so that liquidity can't be pulled.")
        else:
            notes.append(f"Pool {pool}'s LP tokens are burned ({burned:.1%}), so that liquidity can't be pulled.")
    return flags, notes


def lp_v2_state(rpc, pool, frm, to):
    logs, _ = rpc.logs({"address": pool, "topics": [TRANSFER]}, frm, to)
    if not logs:
        return None
    bal = replay(logs)
    total = int(rpc.eth_call(pool, "0x18160ddd"), 16)
    min_liq = next((int(l["data"], 16) for l in logs
                    if l["topics"][1] == ZERO_TOPIC and l["topics"][2] == ZERO_TOPIC), 0)
    min_liq = min(min_liq, MINIMUM_LIQUIDITY)
    supply = total - min_liq
    fee_to = None
    try:
        factory = "0x" + rpc.eth_call(pool, "0xc45a0155")[-40:]
        fee_to = "0x" + rpc.eth_call(factory, "0x017e7e58")[-40:]
        if fee_to == ZERO:
            fee_to = None
    except RuntimeError:
        pass
    if fee_to:
        supply -= max(bal.get(fee_to, 0), 0)
    pair_topic = "0x" + "0" * 24 + pool[2:]
    burned_raw = sum(int(l["data"], 16) for l in logs
                     if l["topics"][2] in (ZERO_TOPIC, DEAD_TOPIC) and l["topics"][1] not in (ZERO_TOPIC, pair_topic))
    burned = min(burned_raw / supply, 1.0) if supply > 0 else 0.0
    held = {a: b for a, b in bal.items() if b > 0 and a != fee_to}
    return held, supply, burned


def lp_v3_state(rpc, pool, frm, to, unread=None):
    """(held, total units, burned share) of the pool's v3 positions; NFT positions whose positions() reply has an
    unknown layout aren't counted, and are appended to unread when it's given."""
    mints, _ = rpc.logs({"address": pool, "topics": [[MINT_V3, MINT_RAMSES]]}, frm, to)
    if not mints:
        return None
    burns, _ = rpc.logs({"address": pool, "topics": [BURN_V3]}, frm, to)
    txs = sorted({l["transactionHash"] for l in mints})
    recs = rpc.batch([("eth_getTransactionReceipt", [h]) for h in txs]) if txs else []
    token_ids = collections.defaultdict(list)
    for h, rc in zip(txs, recs):
        for l in (rc or {}).get("logs", []):
            t = l.get("topics") or []
            if len(t) > 1 and t[0] == INCREASE_V3:
                token_ids[(h, (l.get("address") or "").lower())].append(int(t[1], 16))
    direct = collections.Counter()
    nft = set()
    for l in mints:
        owner = "0x" + l["topics"][1][26:]
        ws = words(l["data"])
        at = 2 if l["topics"][0] == MINT_RAMSES else 1
        liq = ws[at] if len(ws) > at else 0
        if liq <= 0:
            continue
        ids = token_ids[(l["transactionHash"], owner)]
        if ids:
            nft.add((owner, ids.pop(0)))
        else:
            direct[(owner, l["topics"][2], l["topics"][3])] += liq
    for l in burns:
        owner = "0x" + l["topics"][1][26:]
        ws = words(l["data"])
        if ws:
            direct[(owner, l["topics"][2], l["topics"][3])] -= ws[0]
    held = collections.Counter()
    for (owner, _, _), liq in direct.items():
        if liq > 0:
            held[owner] += liq
    nft = sorted(nft)
    if nft:
        res = rpc.batch([("eth_call", [{"to": mgr, "data": "0x99fbab88" + word_u256(tid)}, "latest"]) for mgr, tid in nft])
        live = []
        for (mgr, tid), x in zip(nft, res):
            if x is None:
                continue
            ws = words(x)
            # positions() is 12 words on Uniswap's manager (liquidity at word 7) and 10 on the Ramses-style one (word 5);
            # any other reply is not read
            at = {12: 7, 10: 5}.get(len(ws))
            if at is None and unread is not None:
                unread.append((mgr, tid))
            if at is not None and ws[at] > 0:
                live.append((mgr, tid, ws[at]))
        if live:
            own = rpc.batch([("eth_call", [{"to": mgr, "data": "0x6352211e" + word_u256(tid)}, "latest"]) for mgr, tid, _ in live])
            for (_, _, liq), who in zip(live, own):
                if who is None:
                    continue
                held["0x" + who[-40:]] += liq
    total = sum(held.values())
    burned = (held.get(ZERO, 0) + held.get(DEAD, 0)) / total if total else 0.0
    return held, total, burned


def v4_manager(rpc, token, ids, frm, to, logs=None):
    if logs is None:  # only the token's first transactions are read, so stop after the first wave of logs
        logs, _ = rpc.logs({"address": token, "topics": [TRANSFER]}, frm, to, cap=20)
    ids = {x.lower() for x in ids}
    logs = sorted(logs, key=lambda l: (int(l.get("blockNumber", "0x0"), 16),
                                       int(l.get("transactionIndex", "0x0"), 16),
                                       int(l.get("logIndex", "0x0"), 16)))
    txs = []
    seen = set()
    for l in logs:
        h = l.get("transactionHash")
        if h and h not in seen:
            txs.append(h)
            seen.add(h)
            if len(txs) >= 20:
                break
    if not txs:
        return None
    recs = rpc.batch([("eth_getTransactionReceipt", [h]) for h in txs])
    for rc in recs:
        for l in (rc or {}).get("logs", []):
            ts = l.get("topics") or []
            if len(ts) > 1 and ts[0] in (SWAP_V4, INITIALIZE_V4, MODIFY_V4) and ts[1].lower() in ids and l.get("address"):
                return l["address"].lower()
    return None


def lp_control_v4(rpc, token, ids, creator, frm, to, start_ts, manager=None, ids_control=None, pool_liquidity=None):
    if not ids:
        return [], []
    ids = {x.lower() for x in ids}
    ids_control = {x.lower() for x in (ids if ids_control is None else ids_control)}
    manager = manager or v4_manager(rpc, token, ids, frm, to)
    if not manager:
        return [], ["Uniswap v4 pools couldn't be checked: couldn't find the PoolManager from recent token tx receipts."]
    logs, _ = rpc.logs({"address": manager, "topics": [[INITIALIZE_V4, MODIFY_V4], sorted(ids)]}, frm, to)
    if not logs:
        return [], []
    hooks = {}
    mods = []
    for l in logs:
        t = l["topics"]
        if t[0] == INITIALIZE_V4:
            ws = words(l["data"])
            if len(ws) > 2:
                h = "0x" + word_u256(ws[2])[-40:]
                if h != ZERO:
                    hooks[t[1].lower()] = h
            continue
        if t[0] != MODIFY_V4 or len(t) < 3:
            continue
        ws = words(l["data"])
        if len(ws) < 4:
            continue
        delta = i256("0x" + word_u256(ws[2]))
        pos = (t[1].lower(), "0x" + t[2][26:], signed(ws[0], 256), signed(ws[1], 256), ws[3])
        mods.append((l, pos, delta))
    live = collections.Counter()
    for _, pos, d in mods:
        live[pos] += d
    senders = sorted({sender for _, sender, _, _, _ in live})
    nft_managers = set()
    for s in senders:
        try:
            if "positions nft" in decode_string(rpc.eth_call(s, "0x06fdde03")).lower():
                nft_managers.add(s)
        except RuntimeError:
            pass
    held = collections.defaultdict(collections.Counter)
    nft = []
    for (pid, sender, _, _, salt), liq in live.items():
        if liq <= 0:
            continue
        if sender in nft_managers:
            nft.append((pid, sender, salt, liq))
        else:
            held[pid][sender] += liq
    if nft:
        own = rpc.batch([("eth_call", [{"to": mgr, "data": "0x6352211e" + word_u256(salt)}, "latest"])
                         for _, mgr, salt, _ in nft])
        for (pid, _, _, liq), who in zip(nft, own):
            if who is None:
                continue
            held[pid]["0x" + who[-40:]] += liq
    flags, notes = [], []
    for pid in sorted(ids):
        if pid in ids_control and pid in hooks:
            notes.append(f"Pool {pid} uses hook contract {hooks[pid]}; hooks can change how the pool trades or who can withdraw. "
                         "Check what it does.")
        total = sum(held[pid].values())
        burned = (held[pid].get(ZERO, 0) + held[pid].get(DEAD, 0)) / total if total else 0.0
        if pid in ids_control:
            f, n = lp_findings(rpc, pid, creator, held[pid], total, burned, "v4")
            flags += f
            notes += n
    if not mods:
        return flags, notes
    txs = sorted({l["transactionHash"] for l, _, _ in mods})
    send = rpc.batch([("eth_getTransactionByHash", [h]) for h in txs])
    tx_from = {h: (tx or {}).get("from", "").lower() for h, tx in zip(txs, send)}
    by_tx = collections.defaultdict(lambda: [0, None])  # (pool, tx) -> [net delta, any log from tx]
    for l, _, delta in mods:
        w = by_tx[(l["topics"][1].lower(), l["transactionHash"])]
        w[0] += delta
        w[1] = l
    by_pool = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, None]))  # pool -> wallet -> [sum removals, last removal log]
    for (pid, tx), (net, last) in by_tx.items():
        if net >= 0:
            continue
        who = tx_from.get(tx, "")
        if not who:
            continue
        w = by_pool[pid][who]
        w[0] += -net
        w[1] = last
    peak, running = collections.Counter(), collections.Counter()  # the most liquidity each pool ever had
    for _, pos, d in mods:
        running[pos[0]] += d
        peak[pos[0]] = max(peak[pos[0]], running[pos[0]])

    first_add = {}  # pool -> block of its first liquidity add
    for l, pos, d in mods:
        if d > 0:
            first_add.setdefault(pos[0], int(l["blockNumber"], 16))

    def when(pid, last):
        return removal_time(rpc, last, first_add.get(pid), start_ts)

    known_usd = sum((pool_liquidity or {}).values())
    others = []  # removals by wallets other than the creator while the coin still has liquidity elsewhere
    for pid, wallets in by_pool.items():
        left = sum(held[pid].values())
        for who, (removed, last) in wallets.items():
            if removed <= 0 or removed < left or not last:
                continue
            share = min(removed / peak[pid], 1.0) if peak[pid] > 0 else 0.0
            if share < 0.5:  # a small position leaving a pool that later emptied is not a pull
                continue
            liq = (pool_liquidity or {}).get(pid)
            if who != creator and known_usd >= MIN_POOL_USD:
                others.append((share, who, pid, last))
            elif liq is not None and liq >= MIN_POOL_USD:
                notes.append(f"The creator {who} removed {share:.1%} of pool {pid}'s peak "
                             f"liquidity positions {when(pid, last)}, but the pool still shows ${liq:,.0f} of liquidity "
                             "(likely held by its hook). Check where the liquidity sits.")
            else:
                flags.append(f"Liquidity pulled: {'The creator' if who == creator else 'Wallet'} {who} removed {share:.1%} "
                             f"of pool {pid}'s peak liquidity, {when(pid, last)}. "
                             f"Last removal: tx {last['transactionHash']}")
    if others:
        share, who, pid, last = max(others, key=lambda o: o[0])
        notes.append(f"{len({o[1] for o in others})} wallets other than the creator took liquidity positions out of "
                     f"{len({o[2] for o in others})} v4 pools, while the coin's pools still show ${known_usd:,.0f} of liquidity. "
                     "LPs removing their own positions is routine unless one of them is tied to the team. "
                     f"Largest: wallet {who}, {share:.1%} of pool {pid}'s peak liquidity, {when(pid, last)}, "
                     f"tx {last['transactionHash']}.")
    return flags, notes


def lp_control(rpc, pools, creator, frm, to):
    if not pools:
        return [], []
    flags, notes = [], []
    for pool in sorted(pools):
        pool = pool.lower()
        v2 = lp_v2_state(rpc, pool, frm, to)
        if v2:
            held, total, burned = v2
            f, n = lp_findings(rpc, pool, creator, held, total, burned, "v2")
        else:
            unread = []
            v3 = lp_v3_state(rpc, pool, frm, to, unread)
            if unread:
                notes.append(f"{len(unread)} liquidity position{'' if len(unread) == 1 else 's'} in pool {pool} "
                             "couldn't be read (unknown position-manager layout), so LP control may be understated.")
            if not v3:
                notes.append(f"Who controls pool {pool}'s liquidity wasn't checked: no LP-token transfers or v3 mints since launch "
                             "(not a Uniswap v2/v3-style pool, or its liquidity was added earlier).")
                continue
            held, total, burned = v3
            f, n = lp_findings(rpc, pool, creator, held, total, burned, "v3")
        flags += f
        notes += n
    return flags, notes


def flags(r):
    out = list(r.get("extra_flags", []))
    s = r["supply"]
    if r.get("creator_share") is not None and r["creator_share"] > 0.05:
        out.append(f"Creator wallet holds {r['creator_share']:.1%} of supply.")
    for c in r.get("clusters", []):
        who = ("The creator" if c["funder"] == r.get("creator") else
               f"One {c['funder']} (likely a multisend)" if c["funder"].startswith("contract call") else f"One wallet ({c['funder']})")
        if c.get("busy") and c["funder"] != r.get("creator"):
            n = len(c["wallets"])
            total = (r.get("launch") or {}).get("early_buyers") or n
            out.append(
                f"One busy wallet ({c['funder']}) funded {n} of {total} first-window buyers ({n / total:.1%}); "
                f"they bought {c['bought_share']:.1%} and hold {c['held_share']:.1%} now. It could be an exchange, "
                "faucet or bot hub, or one operator."
            )
            continue
        if c.get("flow_note"):
            out.append(f"{who} funded {len(c['wallets'])} first-minutes buyers; they bought {c['bought_share']:.1%}{c['flow_note']}")
        else:
            out.append(f"{who} funded {len(c['wallets'])} first-minutes buyers; they bought {c['bought_share']:.1%} "
                       f"and hold {c['held_share']:.1%} now.")
    m = r.get("market") or {}
    if (m.get("dex_fdv") or 0) > MIN_FDV_FLAG and (s.get("real_fdv") or 0) > 0 and max(m["dex_fdv"], s["real_fdv"]) > 1.5 * min(m["dex_fdv"], s["real_fdv"]):
        why = ("DexScreener looks to be counting supply that was burned or no longer exists." if m["dex_fdv"] > s["real_fdv"]
               else "DexScreener looks to be using a smaller supply (for example circulating supply only).")
        out.append(f"DexScreener FDV ${m['dex_fdv']:,.0f} vs real FDV ${s['real_fdv']:,.0f} "
                   f"(price × supply still in existence); {why}")
    h = r.get("holders") or {}
    if h.get("top10_people_share") is not None and h["top10_people_share"] > 0.30:
        out.append(f"Top 10 people (pools, burns, contracts excluded) hold {h['top10_people_share']:.1%}.")
    return out


def market(addr, chain):
    d = http_json(f"https://api.dexscreener.com/latest/dex/tokens/{addr}")
    evm = addr.startswith("0x")
    norm = (lambda a: a.lower()) if evm else (lambda a: a)  # Solana addresses are base58 and case-sensitive
    usd = lambda p: (p.get("liquidity") or {}).get("usd")  # None when DexScreener has no figure (common on v4 hook pools)
    pairs = [p for p in d.get("pairs") or [] if norm(p["baseToken"]["address"]) == norm(addr)]
    if not chain:
        known = [p for p in pairs if p["chainId"] in CHAINS]
        if not known:
            raise SystemExit(f"DexScreener lists no pools for {addr} on {', '.join(CHAINS)}. Check the address; if the coin "
                             "is only minutes old it may not be listed yet, so pass --chain <chain> to check it anyway.")
        chain = max(known, key=lambda p: usd(p) or 0)["chainId"]
    pairs = [p for p in pairs if p["chainId"] == chain]
    if not pairs:
        return chain, None
    top = max(pairs, key=lambda p: usd(p) or 0)
    pair_liquidity = {}  # only pools with a figure: a missing figure means unknown, not $0
    pair_quote_tokens = {}
    pair_quote_symbols = {}
    pair_price_native = {}
    for p in pairs:
        a = norm(p.get("pairAddress") or "")
        if a and usd(p) is not None:
            pair_liquidity[a] = pair_liquidity.get(a, 0.0) + float(usd(p))
        quote = norm((p.get("quoteToken") or {}).get("address") or "")
        if a and quote:
            pair_quote_tokens[a] = quote
        quote_symbol = (p.get("quoteToken") or {}).get("symbol")
        if a and quote_symbol:
            pair_quote_symbols[a] = quote_symbol
        if a and p.get("priceNative") is not None:
            pair_price_native[a] = float(p["priceNative"])
    # real money: the listed figure minus the coin's own tokens in the pool; None when DexScreener omits the coin side
    coin_side = lambda p: (float((p.get("liquidity") or {})["base"]) * float(p["priceUsd"])
                           if usd(p) is not None and (p.get("liquidity") or {}).get("base") is not None and p.get("priceUsd")
                           else None)
    pair_real_liquidity = {}
    for p in pairs:
        a = norm(p.get("pairAddress") or "")
        if a and coin_side(p) is not None:
            pair_real_liquidity[a] = pair_real_liquidity.get(a, 0.0) + max(float(usd(p)) - coin_side(p), 0.0)
    top_side = coin_side(top)
    created = [p["pairCreatedAt"] for p in pairs if p.get("pairCreatedAt")]
    return chain, {
        "symbol": top["baseToken"]["symbol"], "price": float(top.get("priceUsd") or 0), "dex_fdv": top.get("fdv"),
        "liquidity": sum(pair_liquidity.values()) if pair_liquidity else None,
        "pairs": sorted({norm(p["pairAddress"]) for p in pairs if evm and len(p.get("pairAddress") or "") == 42}),
        "pairs_any": sorted({norm(p["pairAddress"]) for p in pairs if p.get("pairAddress")}),
        "pair_liquidity": pair_liquidity,
        "pair_quote_tokens": pair_quote_tokens,
        "pair_quote_symbols": pair_quote_symbols,
        "pair_price_native": pair_price_native,
        "real_liquidity": (sum(pair_real_liquidity.values())
                           if pair_liquidity and pair_real_liquidity.keys() == pair_liquidity.keys() else None),
        "pair_real_liquidity": pair_real_liquidity,
        "main_pool": norm(top.get("pairAddress") or ""),
        "coin_side_share": top_side / float(usd(top)) if top_side is not None and float(usd(top)) > 0 else None,
        "first_pair_ts": min(created) / 1000 if created else None,
    }


def gt_holders(chain, addr):
    net = CHAINS[chain]["gt"]
    if not net:
        return None
    try:
        a = http_json(f"https://api.geckoterminal.com/api/v2/networks/{net}/tokens/{addr}/info")["data"]["attributes"]
    except (urllib.error.URLError, KeyError, TypeError):
        return None
    return a.get("holders")


def _stage_additions(before, after):
    remaining = collections.Counter(before)
    added = []
    for item in after:
        if remaining[item]:
            remaining[item] -= 1
        else:
            added.append(item)
    return added


def _isolated_stage_result(base_flags, base_notes, local, cant=None):
    return {
        "report": local,
        "flags": _stage_additions(base_flags, local.get("extra_flags") or []),
        "notes": _stage_additions(base_notes, local.get("notes") or []),
        "cant": list(cant or []),
    }


def _timed_stage(rpc, name, stage):
    started = MONO()
    before = rpc.stage_counts(name) if hasattr(rpc, "stage_counts") else (
        getattr(rpc, "request_count", 0), getattr(rpc, "rate_limited", 0),
    )
    accounting = rpc.account_stage(name) if hasattr(rpc, "account_stage") else contextlib.nullcontext()
    with accounting:
        try:
            value = stage()
            error = None
        except Exception as caught:
            value = None
            error = caught
    after = rpc.stage_counts(name) if hasattr(rpc, "stage_counts") else (
        getattr(rpc, "request_count", 0), getattr(rpc, "rate_limited", 0),
    )
    return {
        "value": value,
        "error": error,
        "timing": {
            "seconds": round(max(MONO() - started, 0.0), 3),
            "rpc_calls": max(after[0] - before[0], 0),
            "rate_limited": max(after[1] - before[1], 0),
        },
    }


def _creator_history_stage(rpc, report, addr, t0, launch_ts, head):
    import creator as creator_checks

    local = copy.deepcopy(report)
    cant = creator_checks.add_evm_creator_history(
        sys.modules[__name__], rpc, local, addr, t0, launch_ts, head,
    )
    return _isolated_stage_result(
        list(report.get("extra_flags") or []), list(report.get("notes") or []), local, cant,
    )


def _serial_stage(rpc, report, addr, t0, head, run_serial, deep):
    import serial_launcher as serial_checks

    local = copy.deepcopy(report)
    if not run_serial:
        local["serial"] = {
            "sources": [], "siblings_7d": 0, "siblings_30d": 0, "examples": [],
            "traced": 0, "total": 0, "partial": True, "provider": "skipped", "cached": 0,
            "malformed": 0, "error": "serial-launcher skipped (--no-serial)",
        }
        return _isolated_stage_result(
            list(report.get("extra_flags") or []), list(report.get("notes") or []), local,
            ["couldn't check: serial-launcher skipped (--no-serial)"],
        )
    cant = serial_checks.check(
        sys.modules[__name__], rpc, local, addr, t0, head, deep=deep,
    )
    return _isolated_stage_result(
        list(report.get("extra_flags") or []), list(report.get("notes") or []), local, cant,
    )


def _creator_network_stage(rpc, report, addr, head, unit, total):
    import creator_network as creator_network_checks

    local = copy.deepcopy(report)
    if "creator_network" not in local:
        creator_network_checks.add_evm_creator_network(
            sys.modules[__name__], rpc, local, addr, head, unit, total, native_unit=10**18,
        )
    return _isolated_stage_result(
        list(report.get("extra_flags") or []), list(report.get("notes") or []), local,
        (local.get("creator_network") or {}).get("cant_check") or [],
    )


def _contract_stage(rpc, report, addr, total_raw):
    import contract_traps

    local = copy.deepcopy(report)
    cant = []
    try:
        traps = contract_traps.check_contract_traps(
            rpc, addr, local.get("chain"), local.get("market") or {}, total_raw,
        )
        local.setdefault("extra_flags", []).extend(traps.get("flags") or [])
        cant = traps.get("cant_check") or []
    except RuntimeError as error:
        cant = [
            "Contract trap checks couldn't finish: this RPC refused one of the calls "
            f"({type(error).__name__})."
        ]
    return _isolated_stage_result(
        list(report.get("extra_flags") or []), list(report.get("notes") or []), local, cant,
    )


def _lp_stage(rpc, report, addr, creator, scan_from, head, lp_history, transfer_logs=None):
    local = copy.deepcopy(report)
    market_data = local.get("market") or {}
    pools_all = set(market_data.get("pairs") or [])
    pair_liq = {key.lower(): value for key, value in (market_data.get("pair_liquidity") or {}).items()}
    v4_ids_all = {pool.lower() for pool in (market_data.get("pairs_any") or []) if len(pool) == 66}
    v4_ids_control = {
        pool for pool in v4_ids_all if pair_liq.get(pool, MIN_POOL_USD) >= MIN_POOL_USD
    }
    pools = {
        pool for pool in pools_all if pair_liq.get(pool.lower(), MIN_POOL_USD) >= MIN_POOL_USD
    }
    manager = None
    if scan_from is not None and lp_history:
        start = market_data.get("first_pair_ts") or (local.get("launch") or {}).get("ts") or 0
        lp_flags, lp_notes = lp_control(rpc, pools, creator, scan_from, head)
        pull_flags = liquidity_pulls(rpc, pools_all, addr, creator, scan_from, head, start)
    if scan_from is not None and v4_ids_all:
        logs = transfer_logs() if callable(transfer_logs) else transfer_logs
        manager = v4_manager(rpc, addr, v4_ids_all, scan_from, head, logs)
    if scan_from is not None and lp_history:
        local.setdefault("extra_flags", []).extend(lp_flags)
        local.setdefault("notes", []).extend(lp_notes)
        v4_flags, v4_notes = lp_control_v4(
            rpc, addr, v4_ids_all, creator, scan_from, head, start,
            manager, v4_ids_control, pair_liq,
        )
        local.setdefault("extra_flags", []).extend(v4_flags)
        local.setdefault("notes", []).extend(v4_notes)
        local.setdefault("extra_flags", []).extend(pull_flags)
    return _isolated_stage_result(
        list(report.get("extra_flags") or []), list(report.get("notes") or []), local,
    ), manager


class _PrestartedEvmStages:
    def __init__(self, report, rpc, addr, unit, total, t0, launch_ts, head, lp_history,
                 wall_started, early_callback, run_creator_history, run_serial, deep):
        self.report = report
        self.rpc = rpc
        self.addr = addr
        self.lp_history = lp_history
        self.wall_started = wall_started
        self.early_callback = early_callback
        self.base = copy.deepcopy(report)
        self.executor = ThreadPoolExecutor(max_workers=4)
        self.closed = False
        self.cancelled = threading.Event()
        self.cancel_events = []
        self._transfer_logs_ready = threading.Event()
        self._transfer_logs = []
        self._transfer_logs_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self.v4_pool_manager = None
        self.futures = {
            "contract_traps": self.executor.submit(
                _timed_stage, rpc, "contract_traps",
                lambda: _contract_stage(rpc, self.base, addr, int(total * unit)),
            ),
            "creator_history": self.executor.submit(
                _timed_stage, rpc, "creator_history",
                lambda: (
                    _creator_history_stage(rpc, self.base, addr, t0, launch_ts, head)
                    if run_creator_history else
                    _isolated_stage_result(
                        list(self.base.get("extra_flags") or []),
                        list(self.base.get("notes") or []), copy.deepcopy(self.base),
                    )
                ),
            ),
        }

        def lp():
            value, manager = _lp_stage(
                rpc, self.base, addr, report.get("creator"), t0, head, lp_history,
                self._wait_for_transfer_logs,
            )
            self.v4_pool_manager = manager
            return value

        self.futures["lp_control_liquidity_pulls"] = self.executor.submit(
            _timed_stage, rpc, "lp_control_liquidity_pulls", lp,
        )
        self.futures["early_verdict"] = self.executor.submit(self._early_verdict)

    def set_transfer_logs(self, logs):
        with self._transfer_logs_lock:
            if self._transfer_logs_ready.is_set():
                return
            self._transfer_logs = list(logs or [])
            self._transfer_logs_ready.set()

    def _wait_for_transfer_logs(self):
        self._transfer_logs_ready.wait()
        return self._transfer_logs

    def _early_verdict(self):
        early_flags = []
        early_notes = []
        for name in ("lp_control_liquidity_pulls", "contract_traps"):
            outcome = self.futures[name].result()
            value = outcome.get("value") if isinstance(outcome, dict) else None
            if value:
                early_flags.extend(value["flags"])
                early_notes.extend(value["notes"])
        finding = bool(early_flags or verdict.creator_pull(early_flags, early_notes))
        early_value = {
            "verdict": (
                verdict.main_verdict(early_flags, notes=early_notes)
                if finding else
                "No LP or contract trap found yet." if self.lp_history else
                "LP checks were skipped; no contract trap found yet."
            ),
            "seconds": round(max(MONO() - self.wall_started, 0.0), 3),
        }
        with self._publish_lock:
            if self.cancelled.is_set():
                return None
            self.report["early_verdict"] = early_value
            if self.early_callback is not None:
                self.early_callback(early_value)
        return early_value

    def cheap_outcomes(self):
        return {
            name: self.futures[name].result()
            for name in ("contract_traps", "lp_control_liquidity_pulls")
        }

    def early_value(self):
        return self.futures["early_verdict"].result()

    def creator_history_outcome(self):
        return self.futures["creator_history"].result()

    def shutdown(self, cancel_futures=False):
        if self.closed:
            return
        if cancel_futures:
            with self._publish_lock:
                self.cancelled.set()
            self._transfer_logs_ready.set()
            if hasattr(self.rpc, "cancel_work"):
                self.rpc.cancel_work()
            for event in self.cancel_events:
                event.set()
        kwargs = {"wait": not cancel_futures}
        if sys.version_info >= (3, 9):
            kwargs["cancel_futures"] = cancel_futures
        self.executor.shutdown(**kwargs)
        self.closed = True


def check(addr, chain=None, any_age=False, serial=True, deep=False, early_callback=None):
    prestarted = []
    try:
        return _check(addr, chain, any_age, serial, deep, early_callback, prestarted)
    finally:
        if prestarted and not prestarted[0].closed:
            prestarted[0].shutdown(cancel_futures=sys.exc_info()[0] is not None)


def _check(addr, chain=None, any_age=False, serial=True, deep=False, early_callback=None,
           prestarted_out=None):
    r = {"timings": {}}
    timer = StageTimer(r)
    timer.stage("market_lookup")
    if not addr.startswith("0x"):  # Solana addresses are base58 and case-sensitive
        chain, m = market(addr, "solana")
        if m:
            cflag, ccant, cnote = copycat.find_copycat_flag(addr, "solana", m, http_json)
            if cflag:
                m["copycat_flag"] = cflag
            if ccant:
                m["copycat_cant_check"] = ccant
            if cnote:
                m["copycat_note"] = cnote
        import solana_check
        timer.stop()
        return solana_check.check_solana(
            sys.modules[__name__], addr, m, timings=r["timings"], wall_started=timer.wall_started,
        )
    addr = addr.lower()
    chain, m = market(addr, chain)
    if m:
        cflag, ccant, cnote = copycat.find_copycat_flag(addr, chain, m, http_json)
        if cflag:
            m["copycat_flag"] = cflag
        if ccant:
            m["copycat_cant_check"] = ccant
        if cnote:
            m["copycat_note"] = cnote
    settings = _rpc_settings(chain)
    rpc = Rpc(
        settings["url"], settings["chunk"], settings["workers"], settings["batch"],
        settings["rps"], settings["max_inflight"],
    )
    source = funder_source(chain)
    if source is not None:
        rpc.funder_source = source
    r.update({"address": addr, "chain": chain, "market": m, "notes": []})
    timer.rpc = rpc
    timer.stage("token_info")

    try:
        dec = int(rpc.eth_call(addr, "0x313ce567"), 16)
        unit = 10 ** dec
        total_raw = int(rpc.eth_call(addr, "0x18160ddd"), 16)
        total = total_raw / unit
    except (ValueError, Reverted):  # "0x" or a revert: there is no token contract at this address on this chain
        raise SystemExit(f"{addr} isn't a token contract on {chain}. Check the address and the chain.")
    if total <= 0:
        raise SystemExit(f"{addr} reports a total supply of 0 on {chain}; there is nothing to check.")
    burned = sum(int(x or "0x0", 16) for x in rpc.batch([("eth_call", [{"to": addr, "data": "0x70a08231" + word(a)}, "latest"])
                                                  for a in (ZERO, DEAD)])) / unit
    r["symbol"] = m["symbol"] if m else decode_string(rpc.eth_call(addr, "0x95d89b41"))
    r["supply"] = {"total": total, "burned": burned,
                   "real_fdv": real_fdv(m["price"], total, burned) if m and m["price"] else None}

    timer.stage("launch_history")
    head = int(rpc.call("eth_blockNumber", []), 16)
    head_ts = rpc.block_ts(head)
    bt = (head_ts - rpc.block_ts(head - 1000)) / 1000 or 1.0
    head_bt = bt
    old = False
    automatic_old_age = None
    if m and m.get("first_pair_ts"):
        age_s = head_ts - m["first_pair_ts"]
        if age_s > MAX_AGE_DAYS * 86400:
            age_d = int(age_s / 86400)
            if any_age is False:
                r["notes"].append(f"This coin is {age_d} days old. launch-check is built for new launches (first {MAX_AGE_DAYS} days), "
                                  "so the launch, bundle and liquidity checks were skipped. The full run is the default "
                                  "for older coins; this run used --quick.")
                r["dump_explainer"] = {
                    "status": "unavailable", "calls": 0, "retries": 0, "seconds": 0.0,
                    "capped": False,
                    "cant_check": ["couldn't check dump sellers: skipped by --quick"],
                }
                return finish(
                    r, rpc, addr, unit, total, burned, None, head, timer=timer,
                    run_serial=serial, deep=deep, early_callback=early_callback,
                    cluster_cant=cluster_selling.QUICK,
                )
            old = True
            if any_age is None:
                automatic_old_age = age_d
            else:
                r["notes"].append(f"This coin is {age_d} days old. launch-check is built for new launches (first {MAX_AGE_DAYS} days); "
                                  "--any-age ran the launch, creator, funder and holder checks anyway. The liquidity checks (who "
                                  "controls it, whether it was pulled) were skipped: on an old coin they take many minutes.")
    out_of_history = False
    try:
        anchor = (rpc.block_at(m["first_pair_ts"], head, head_ts, bt)
                  if m and m.get("first_pair_ts") and m["first_pair_ts"] < head_ts else head)
    except RuntimeError as e:  # the first pool is older than a no-token RPC's recent state
        if "archive" not in str(e).lower():
            raise
        anchor, out_of_history = head, True
    # the mint comes before the first pool; walk back from the pool up to 7 days to find it
    mint = None
    lookback = int(7 * 86400 / bt)
    b = anchor
    while not out_of_history and b > max(anchor - lookback, 0) and not mint:
        frm = max(b - rpc.chunk, anchor - lookback, 0)
        try:
            found, _ = rpc.logs({"address": addr, "topics": [TRANSFER, ZERO_TOPIC]}, frm, min(b + 50, head))
        except RuntimeError as e:  # public RPCs stop serving logs past their recent window
            if not any(k in str(e).lower() for k in ("archive", "pruned", "not available", "history")):
                raise
            out_of_history = True
            break
        if found:
            mint = found[0]
        b = frm - 1
    if not mint:
        if automatic_old_age is not None:
            r["notes"].append(f"This coin is {automatic_old_age} days old. The launch, creator, funder and holder checks "
                              "were attempted automatically but couldn't run.")
        r["notes"].append("Couldn't find the mint, so the launch and liquidity checks were skipped: the RPC doesn't serve history that far back. "
                          + ("Set PUBLICNODE_TOKEN (free at allnodes.com/publicnode) and run it again."
                             if "publicnode.com" in rpc.url else
                             "Set RPC_" + chain.upper() + " to an archive RPC (most providers' free tiers have one).")
                          if out_of_history else
                          "Couldn't find the mint within 7 days before the first pool, so launch checks were skipped.")
        return finish(
            r, rpc, addr, unit, total, burned, None, head,
            rug_from=None if out_of_history else anchor, lp_history=not old, timer=timer,
            run_serial=serial, deep=deep, early_callback=early_callback, cluster_cant=cluster_selling.NO_LAUNCH,
        )

    t0 = int(mint["blockNumber"], 16)
    t0_ts = rpc.block_ts(t0)
    ref = min(t0 + 1000, head)  # block time around the launch, not today's: Elysium went from ~0.32s to ~0.11s at mainnet
    bt = (rpc.block_ts(ref) - t0_ts) / (ref - t0) if ref > t0 else bt
    mint_tx = rpc.call("eth_getTransactionByHash", [mint["transactionHash"]])
    creator = mint_tx["from"].lower()
    r["launch"] = {"block": t0, "ts": t0_ts, "creator": creator, "block_time_s": round(bt, 3)}
    r["creator"] = creator
    import contract_traps
    # a buy is the coin leaving one of its pools, the v4 PoolManager or a known router; airdrops and wallet-to-wallet
    # sends (and Transfer events a token emits from any address it likes) aren't
    swap_from = set((m or {}).get("pairs") or []) | {a for a in (V4_POOL_MANAGERS.get(chain),
                                                                 contract_traps.ROUTER_BY_CHAIN.get(chain)) if a}
    launch_cant = []
    try:
        atomic = atomic_launch_bundle(rpc, addr, mint["transactionHash"], mint_tx, total_raw, swap_from)
    # an RPC failure or a malformed receipt: the rest of the report still stands
    except (RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        atomic = None
        launch_cant.append("Atomic launch bundle: couldn't read the launch transaction, so it wasn't checked.")
    if atomic:
        r["launch"]["atomic_bundle"] = atomic
        r.setdefault("extra_flags", []).append(atomic_bundle.flag_text(atomic))
    if automatic_old_age is not None:
        r["notes"].append(f"This coin is {automatic_old_age} days old. The launch, creator, funder and holder checks ran "
                          f"automatically because the coin is {automatic_old_age} days old; this takes minutes. The liquidity "
                          "checks (who controls it, whether it was pulled) were skipped: on an old coin they take many minutes.")

    prestarted = _PrestartedEvmStages(
        r, rpc, addr, unit, total, t0, t0_ts, head, not old,
        timer.wall_started, early_callback, True, serial, deep,
    )
    if prestarted_out is not None:
        prestarted_out.append(prestarted)
    win = int(LAUNCH_WINDOW_S / bt)
    timer.stage("transfer_log_fetch")
    streaming = getattr(type(rpc).logs, "__qualname__", "") == "Rpc.logs"
    transfer_replay = None
    # pool trades are classified against the swap sources as they are now, whichever path reads the transfers
    trade_sources = set(swap_from)
    recent_from_block = max(head - int(24 * 3600 / head_bt), t0)
    if streaming:
        transfer_replay = TransferReplay(
            settings["replay_cap"], creator, addr, swap_from, t0,
            max(int((LAUNCH_WINDOW_S + 300) / bt), 1),
            recent_from_block, unit=unit,
            mint_tx_hash=mint["transactionHash"],
        )

        def consume_transfer_chunk(rows):
            transfer_replay.consume(rows)
            first_logs, ready = transfer_replay.first_transaction_logs()
            if ready:
                prestarted.set_transfer_logs(first_logs)

        _unused, complete = rpc.logs(
            {"address": addr, "topics": [TRANSFER]}, t0, head,
            cap=settings["replay_cap"], on_chunk=consume_transfer_chunk,
        )
        transfer_replay.complete = transfer_replay.complete and complete
        first_logs, _ready = transfer_replay.first_transaction_logs()
        prestarted.set_transfer_logs(first_logs)
        all_logs = transfer_replay.logs
        holder_logs = transfer_replay.logs if transfer_replay.complete else None
    else:
        all_logs, complete = rpc.logs({"address": addr, "topics": [TRANSFER]}, t0, head, cap=MAX_LOGS)
        prestarted.set_transfer_logs(all_logs)
        holder_logs = all_logs if complete else None
    timer.stage("launch_window_early_buyers")
    replay_for_launch = transfer_replay if transfer_replay is not None and transfer_replay.complete else None
    pre_from_source = True
    if replay_for_launch is not None:
        start, log_pool = replay_for_launch.source_sale or (None, None)
    else:
        start, log_pool = (first_sale(all_logs, creator, addr, swap_from) or (None, None)) if complete else (None, None)
    buyers_cant = []
    multisent, forwarded, multisend_funders = collections.Counter(), collections.Counter(), []
    if start is not None:
        # a contract that sent the coin out before the listed pool (a bonding curve, an earlier pool, a distributor):
        # its buyers aren't counted, so say so; adding liquidity to a pool isn't sending it out. A multisend isn't
        # one: in every tx it sent from, team wallets (the creator, or a person the creator paid that sent the coin
        # only to that contract) paid it at least what it sent out, and it never logged a pool trade, so its sends
        # are airdrops
        sends = (replay_for_launch.pre_sends() if replay_for_launch is not None else
                 [("0x" + l["topics"][1][26:], "0x" + l["topics"][2][26:], l.get("transactionHash"),
                   int(l.get("data") or "0x0", 16) / unit) for l in all_logs
                  if len(l.get("topics") or []) >= 3 and int(l["blockNumber"], 16) < start])
        out = collections.defaultdict(list)
        for row in sends:
            if (row[0] not in (ZERO, creator, addr) and row[0] not in swap_from
                    and row[1] not in (ZERO, DEAD, creator, addr) and row[1] not in swap_from):
                out[row[0]].append(row)
        senders = list(out)
        if len(senders) > MAX_PRE_POOL_SENDERS:
            buyers_cant.append(f"Early buyers: {len(senders)} wallets sent the coin before the listed pool opened; only "
                               f"the first {MAX_PRE_POOL_SENDERS} were checked for a contract sending it out.")
        codes = rpc.batch([("eth_getCode", [a, "latest"]) for a in senders[:MAX_PRE_POOL_SENDERS]]) if senders else []
        sender_kind = {a: wallet_kind(c) for a, c in zip(senders, codes)}
        creator_paid = {to for f, to, _tx, _amount in sends if f == creator}
        paid_in = collections.defaultdict(collections.Counter)
        for f, to, tx, amount in sends:
            if tx and f not in (ZERO, addr):
                paid_in[(to, tx)][f] += amount

        sent_to = {f: {to for _f, to, _tx, _amount in rows} for f, rows in out.items()}

        def team(f, a):
            return f == creator or (sender_kind.get(f, "").startswith("person") and f in creator_paid
                                    and sent_to[f] <= {a})

        def team_paid(a):
            sent = collections.Counter()
            for _f, _to, tx, amount in out[a]:
                if not tx:
                    return False
                sent[tx] += amount
            return all(sum(v for f, v in paid_in[(a, tx)].items() if team(f, a)) >= amount * (1 - 1e-9)
                       for tx, amount in sent.items())

        contracts = [a for a in senders if sender_kind.get(a) == "contract"]
        multisends = {a for a in contracts if team_paid(a)}
        stop = MONO() + MULTISEND_TRADE_BUDGET_S
        candidates = sorted(multisends)
        for i in range(0, len(candidates), MAX_LOG_ADDRESSES):
            group = candidates[i:i + MAX_LOG_ADDRESSES]
            try:
                traded = rpc.logs({"address": group, "topics": [POOL_TRADE + [SWAP_V4]]}, t0, start - 1,
                                  deadline=stop)[0]
            # unread: they stay contracts that sent the coin out, so the cant_check line below says so
            except (RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
                multisends -= set(group)
                continue
            multisends -= {l["address"].lower() for l in traded}
        for a in multisends:
            for _f, to, tx, amount in out[a]:
                multisent[to] += amount
            funders = set()
            for tx in {tx for _f, _to, tx, _amount in out[a]}:
                for f, amount in paid_in[(a, tx)].items():
                    if f != creator and team(f, a):
                        forwarded[f] += amount
                        funders.add(f)
            multisend_funders.append((funders, {to for _f, to, _tx, _amount in out[a]}))
        if set(contracts) - multisends:
            buyers_cant.append("Early buyers: a contract sent the coin out before the listed pool opened (a bonding curve, "
                               "an earlier pool or a distributor); buyers there aren't counted.")
    if complete and start is None:  # DexScreener doesn't list the pool (new, or delisted): the first seller may be it
        if replay_for_launch is not None:
            start, log_pool = replay_for_launch.any_sale or (None, None)
            pre_from_source = False
        else:
            start, log_pool = first_sale(all_logs, creator, addr) or (None, None)
    fallback_to_t0 = start is None
    never_sold = fallback_to_t0 and complete
    if fallback_to_t0:  # too many transfers to replay: fall back to the minutes after the mint
        start = t0
        all_logs, complete = None, False
    r["launch"]["first_buy_block"] = start
    if start != t0:
        r["launch"]["first_buy_ts"] = rpc.block_ts(start)
    if replay_for_launch is not None:
        early_logs = replay_for_launch.early_logs(start, win)
    elif complete:
        early_logs = [l for l in all_logs if start <= int(l["blockNumber"], 16) <= start + win]
    else:
        early_logs, _ = rpc.logs({"address": addr, "topics": [TRANSFER]}, start, min(start + win, head))
    skip = (ZERO, DEAD, creator, addr)
    pre_logs = ([l for l in all_logs if int(l["blockNumber"], 16) < start]
                if complete and transfer_replay is None else [])
    replay_pre = (
        replay_for_launch.pre_state(source=pre_from_source)
        if replay_for_launch is not None and not fallback_to_t0 else
        ([], set(), {})
    )
    pre_recipients = replay_pre[1]
    cand = sorted((pre_recipients | {"0x" + l["topics"][2][26:] for l in pre_logs + early_logs})
                  - set(skip) | ({log_pool} if log_pool else set()))
    kinds = dict(zip(cand, (wallet_kind(c) for c in rpc.batch([("eth_getCode", [a, "latest"]) for a in cand]))))
    if (log_pool and log_pool not in swap_from and kinds.get(log_pool) == "contract"
            and rpc.logs({"address": log_pool, "topics": [POOL_TRADE]}, start, min(start + win, head))[0]):
        swap_from.add(log_pool)
    # a contract paid by a swap source (a router, an aggregator) passes the coin on in the same tx: still a buy
    hops, bought = set(), []
    for l in early_logs:
        frm, to = "0x" + l["topics"][1][26:], "0x" + l["topics"][2][26:]
        swap = frm in swap_from or (l["transactionHash"], frm) in hops
        if swap and kinds.get(to) == "contract":
            hops.add((l["transactionHash"], to))
        bought.append(swap)
    recv = collections.Counter()
    first_block = {}
    for l, swap in zip(early_logs, bought):
        blk = int(l["blockNumber"], 16)
        to = "0x" + l["topics"][2][26:]
        if swap and to not in skip:
            recv[to] += int(l["data"], 16) / unit
            first_block[to] = min(first_block.get(to, blk), blk) if to in first_block else blk
    people = {a for a in recv if kinds.get(a, "").startswith("person")}
    dropped = collections.Counter({
        wallet: amount
        for wallet, amount in replay_pre[2].items()
        if kinds.get(wallet, "").startswith("person")
    })
    for l in pre_logs + early_logs:
        to = "0x" + l["topics"][2][26:]
        if "0x" + l["topics"][1][26:] == creator and kinds.get(to, "").startswith("person"):
            dropped[to] += int(l["data"], 16) / unit
    for wallet, amount in multisent.items():
        if kinds.get(wallet, "").startswith("person"):
            dropped[wallet] += amount
    for wallet, amount in forwarded.items():
        dropped[wallet] -= amount
        if dropped[wallet] <= 0:
            del dropped[wallet]
    multisend_paid = [(fs, {to for to in recipients if kinds.get(to, "").startswith("person")})
                      for fs, recipients in multisend_funders]
    multisend_paid = [(fs, people_paid) for fs, people_paid in multisend_paid if people_paid]
    funders = sorted({f for fs, _people_paid in multisend_paid for f in fs})
    multisend_people = set().union(*(people_paid for _fs, people_paid in multisend_paid))
    if dropped:
        r["launch"]["airdropped"] = {"count": len(dropped), "share": sum(dropped.values()) / total,
                                     "wallets": [w for w, _ in dropped.most_common(MAX_AIRDROP_WALLETS)]}
        if funders:
            r["launch"]["airdropped"]["funders_not_creator"] = funders
        if multisend_people:
            r["launch"]["airdropped"]["multisend"] = {
                "contracts": len(multisend_paid), "count": len(multisend_people),
                "share": sum(multisent[w] for w in multisend_people) / total,
            }
    saw_swap = (bool(replay_for_launch.senders_seen & swap_from) if replay_for_launch is not None else
                any("0x" + l["topics"][1][26:] in swap_from for l in (all_logs if complete else early_logs)))
    if not saw_swap:
        people = set()
        r["launch"]["early_buyers"] = r["launch"]["early_bought_share"] = None
        buyers_cant.append("Early buyers: no listed pool, v4 PoolManager or router was seen sending the coin (DexScreener "
                           "doesn't list its pool, and the first wallet that sent it isn't a contract that logged a pool "
                           "trade), so who bought in the first minutes couldn't be told from airdrops and wallet-to-wallet "
                           "sends.")
    else:
        r["launch"]["early_buyers"] = len(people)
        # the most early buyers held at once: summing receipts double-counts tokens sold and bought again in the window
        running, live, peak_held = collections.Counter(), 0.0, 0.0
        for l, swap in zip(early_logs, bought):
            frm, to, amt = "0x" + l["topics"][1][26:], "0x" + l["topics"][2][26:], int(l["data"], 16) / unit
            if frm in people:
                out = min(amt, running[frm])
                running[frm] -= out
                live -= out
            if to in people and swap:
                running[to] += amt
                live += amt
            peak_held = max(peak_held, live)
        r["launch"]["early_bought_share"] = peak_held / total if total else 0
    r["launch"]["early_buyer_wallets"] = sorted(people)
    timer.stage("pool_wash")
    wash_end = min(start + int(pool_wash.WINDOW_S / bt), head)
    try:
        if fallback_to_t0:
            wash, wash_cant = None, None if never_sold else pool_wash.NO_OPEN
        else:
            if complete and all_logs is not None and not (transfer_replay is not None and transfer_replay.trimmed):
                wash_logs, wash_read = all_logs, True
            else:
                wash_logs, wash_read = rpc.logs({"address": addr, "topics": [TRANSFER]}, t0, wash_end, cap=MAX_LOGS)
            wash, wash_cant = (pool_wash.check(rpc, addr, wash_logs, swap_from, mint["transactionHash"], total_raw,
                                               start, bt, creator=creator,
                                               funder=pool_wash_funder(t0, wash_end, head, bt),
                                               seed_tx=pool_wash.first_pool_tx(wash_logs, swap_from))
                               if wash_read else (None, pool_wash.UNREAD))
    except (RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        wash, wash_cant = None, pool_wash.UNREAD
    if wash:
        r["launch"]["pool_wash"] = wash
        r.setdefault("extra_flags", []).append(pool_wash.flag_text(wash))
    if wash_cant:
        launch_cant.append(wash_cant)
    timer.stage("bundles")
    if people:
        open_ts = t0_ts if start == t0 else r["launch"]["first_buy_ts"]
        blocks = sorted({first_block[a] for a in people if a in first_block})
        ts = {}
        if blocks:
            got = rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for b in blocks])
            ts = {b: int((g or {}).get("timestamp", "0x0"), 16) for b, g in zip(blocks, got)}
        buys = {a: (recv[a], ts.get(first_block[a], open_ts)) for a in people if a in first_block}
        r["bundles"] = bundle_groups(open_ts, buys, total, peak_held)
        profiles = snipers.evm_wallet_profiles(rpc, list(buys))
        r["bundles"] = snipers.relabel_bundle_groups(r["bundles"], open_ts, buys, total, profiles, held=peak_held)

    import creator as creator_checks

    def funder_and_creator_context(local):
        cant_before = list(local.get("cant_check") or [])
        sends, unresolved = first_funders(
            rpc, funding_order(rpc, people, recv), start, min(start + win, head), bt, local,
        )
        funding_cant = _stage_additions(cant_before, local.get("cant_check") or [])
        local.pop("cant_check", None)
        if cant_before:
            local["cant_check"] = cant_before
        local["launch"]["funding_unresolved_count"] = unresolved
        local["launch"]["funding_unresolved_share"] = unresolved / len(people) if people else None
        clusters = funder_clusters(sends, creator)
        nonces = {}
        if clusters:
            real = [f for f in clusters if f.startswith("0x") and f not in KNOWN_INFRA.get(chain, {})]
            values = rpc.batch([("eth_getTransactionCount", [f, "latest"]) for f in real])
            nonces = {f: int(value, 16) for f, value in zip(real, values)}
        held_all = {}
        wallets = sorted({wallet for cluster in clusters.values() for wallet in cluster})
        if wallets:
            values = rpc.batch([
                ("eth_call", [{"to": addr, "data": "0x70a08231" + word(wallet)}, "latest"])
                for wallet in wallets
            ])
            held_all = {wallet: int(value or "0x0", 16) / unit for wallet, value in zip(wallets, values)}
        local["clusters"] = build_funder_clusters(
            chain, sends, creator, recv, total, held_all, nonces, len(people),
        )
        return funding_cant + creator_checks.add_evm_creator_context(
            sys.modules[__name__], rpc, local, addr, mint["transactionHash"], t0, t0_ts, head, unit, total,
            holder_logs, early_funders=sends, early_buys=recv,
        )

    out = finish(r, rpc, addr, unit, total, burned, t0, head, holder_logs, too_many=holder_logs is None,
                 lp_history=not old, timer=timer, launch_ts=t0_ts, run_creator_history=True,
                 run_serial=serial, deep=deep, early_callback=early_callback, prestarted=prestarted,
                 post_early_stage=funder_and_creator_context, replay_state=transfer_replay,
                 trade_sources=trade_sources, recent_from_block=recent_from_block)
    out["cant_check"] += [x for x in launch_cant + buyers_cant if x not in out["cant_check"]]
    return out


def first_sale(logs, creator, token, sources=None):
    """(block, sender) of the first transfer out of a pool or curve to someone other than the creator: when trading
    opened. With sources, only those senders count, so an airdrop before the first swap doesn't open the window.
    On Ethereum a token is often minted hours before liquidity is added, so the mint block is the wrong start."""
    skip_to = {ZERO, DEAD, creator, token}
    for l in logs:
        frm, to = "0x" + l["topics"][1][26:], "0x" + l["topics"][2][26:]
        if frm not in (ZERO, creator, token) and to not in skip_to and (sources is None or frm in sources):
            return int(l["blockNumber"], 16), frm
    return None


def first_buy_block(logs, creator, token):
    hit = first_sale(logs, creator, token)
    return hit[0] if hit else None


def funder_source(chain):
    """The run's Blockscout funder source on chains Blockscout covers (Robinhood), keyed or not; None elsewhere."""
    chain_id = blockscout_funders.CHAIN_IDS.get(chain)
    if chain_id is None:
        return None
    return blockscout_funders.Source(chain_id, os.environ.get(blockscout_funders.KEY_ENV, "").strip())


def _funder_source(rpc):
    while rpc is not None:  # pool wash and other budgets wrap the run's RPC
        source = getattr(rpc, "funder_source", None)
        if source is not None:
            return source
        rpc = getattr(rpc, "rpc", None)
    return None


def funding_order(rpc, wallets, recv):
    """Biggest buyers first where lookups go one wallet at a time (Blockscout), so a deadline drops the smallest."""
    if _funder_source(rpc) is None:
        return sorted(wallets)
    return sorted(wallets, key=lambda w: (-recv.get(w, 0), w))


def _untraced_line(source, untraced, asked):
    head = f"couldn't check: who funded {untraced} of {asked} early buyers: "
    if source.stopped == blockscout_funders.NO_KEY:
        return head + "the Robinhood RPC keeps no old balances; set BLOCKSCOUT_API_KEY to trace Robinhood funders."
    if source.stopped == blockscout_funders.RATE_LIMITED:
        return head + f"Blockscout's rate limit or daily quota was reached ({source.reason}), so funder lookups stopped."
    if source.stopped == blockscout_funders.REFUSED:
        return head + f"Blockscout refused the request ({source.reason}); check BLOCKSCOUT_API_KEY."
    return head + f"couldn't reach Blockscout ({source.reason}) and the Robinhood RPC keeps no old balances."


def first_funders(rpc, wallets, t0, end, bt, r, budget_s=None, lookback_days=None):
    """Who first sent each wallet native coin. On chains with a Blockscout source and key, each wallet's first incoming
    native transfer from Blockscout; otherwise, or for the wallets left when Blockscout stops, the RPC lookup."""
    source = _funder_source(rpc)
    if source is None or not source.usable:
        return _rpc_first_funders(rpc, wallets, t0, end, bt, r, budget_s, lookback_days, source, len(wallets))
    budget = FUNDING_BUDGET_S if budget_s is None else min(FUNDING_BUDGET_S, max(float(budget_s), 0.0))
    stop = MONO() + budget
    days = FUNDING_LOOKBACK_DAYS if lookback_days is None else max(float(lookback_days), 0.0)
    lo0 = max(t0 - int(days * 86400 / bt), 1)
    started, calls_before = MONO(), source.calls
    found = source.first_deposits(wallets, end, stop)
    launch = r.setdefault("launch", {})
    why = launch.setdefault("funding_unresolved", collections.Counter())
    details = launch.setdefault("funding_details", {})
    sends, unresolved, by_block = [], 0, collections.defaultdict(list)
    unread = 0
    for w in sorted(found):
        hit = found[w]
        if hit is None:
            why["unfunded"] += 1
            unresolved += 1
        elif hit == blockscout_funders.UNREAD:
            why["unread"] += 1
            unresolved += 1
            unread += 1
        elif hit[0] < lo0:
            why["older"] += 1
            unresolved += 1
        elif hit[2] == "txlist":
            sends.append((hit[1], w))
            details[w] = {"funder": hit[1], "how": "direct native transfer", "block": hit[0]}
        else:  # funded inside a contract call (multisend/disperse): group by block, as the RPC lookup does
            by_block[hit[0]].append(w)
    for b, ws in sorted(by_block.items()):
        if len(ws) >= 3:
            sends += [(f"contract call in block {b}", w) for w in ws]
            for w in ws:
                details[w] = {"funder": f"contract call in block {b}", "how": "contract call", "block": b}
        else:
            unresolved += len(ws)
    method = f"first-funded block per wallet from Blockscout, up to {days:g} days back"
    timing = {"balance_search_s": 0.0, "block_scan_s": 0.0, "calls": 0,
              "blockscout_s": round(MONO() - started, 3), "blockscout_calls": source.calls - calls_before}
    launch["funding_method"], launch["funding_timing"] = method, timing
    if unread:
        r.setdefault("cant_check", []).append(
            f"couldn't check: who funded {unread} of {len(wallets)} early buyers: Blockscout's first page of their "
            f"transactions showed no readable deposit, so the first funder may lie further back than this check reads.")
    rest = [w for w in wallets if w not in found]
    if not rest:
        return sends, unresolved
    if source.usable:  # out of time, Blockscout still fine
        r.setdefault("notes", []).append(f"Funding lookups stopped after {budget:g} s; {len(wallets) - len(rest)} of "
                                         f"{len(wallets)} early buyers looked up through Blockscout.")
        return sends, unresolved + len(rest)
    more, left = _rpc_first_funders(rpc, rest, t0, end, bt, r, max(stop - MONO(), 0.0), lookback_days, source,
                                    len(wallets))
    launch["funding_method"] = f"{method}; after Blockscout stopped, {launch['funding_method']}"
    launch["funding_timing"] = {k: round(timing.get(k, 0) + launch["funding_timing"].get(k, 0), 3)
                                for k in dict.fromkeys(list(timing) + list(launch["funding_timing"]))}
    return sends + more, unresolved + left


def _rpc_first_funders(rpc, wallets, t0, end, bt, r, budget_s=None, lookback_days=None, source=None, asked=None):
    """Binary-searches each wallet's first funded block using old balances (any distance back, same cost on fast and
    slow chains); where the RPC has pruned that history, falls back to scanning blocks in the FUNDING_LOOKBACK_S before
    the launch. With a Blockscout source (stopped or keyless), a scan that can't cover that hour is skipped and a
    couldn't-check line says why: at 0.1 s blocks it reads minutes, and real funders came hours to months earlier."""
    budget = FUNDING_BUDGET_S if budget_s is None else min(FUNDING_BUDGET_S, max(float(budget_s), 0.0))
    stop = MONO() + budget
    timed_out = False
    call_count = 0
    balance_search_s = 0.0
    block_scan_s = 0.0

    def out_of_time():
        return MONO() >= stop

    def timeout_note(traced):
        r.setdefault("notes", []).append(f"Funding lookups stopped after {budget:g} s (slow RPC); {traced} of {len(wallets)} early buyers traced. "
                                         "A faster RPC (RPC_<CHAIN>) traces the rest.")

    def set_timing():
        r.setdefault("launch", {})["funding_timing"] = {"balance_search_s": round(balance_search_s, 3),
                                                        "block_scan_s": round(block_scan_s, 3),
                                                        "calls": call_count}

    def batch_with_retry(reqs):
        """Keep binary search on the fast path if one large batch fails transiently."""
        nonlocal call_count

        def batch_once(part):
            nonlocal call_count
            call_count += 1
            return rpc.batch(part, deadline=stop)

        try:
            return batch_once(reqs)
        except PrunedState:
            raise
        except TimeoutError:
            raise
        except RuntimeError:
            if len(reqs) <= 1:
                raise
            out = []
            step = max((getattr(rpc, "batch_size", 20) or 20) // 2, 1)
            for i in range(0, len(reqs), step):
                part = reqs[i:i + step]
                try:
                    out += batch_once(part)
                except PrunedState:
                    raise
                except TimeoutError:
                    raise
                except RuntimeError:
                    if not hasattr(rpc, "call"):
                        raise
                    for method, params in part:
                        call_count += 1
                        out.append(rpc.call(method, params, deadline=stop))
            return out

    days = FUNDING_LOOKBACK_DAYS if lookback_days is None else max(float(lookback_days), 0.0)
    lo0 = max(t0 - int(days * 86400 / bt), 1)
    lo = {w: lo0 for w in wallets}
    hi = {w: end for w in wallets}  # buyers still hold gas money at the end of the launch window
    found = None
    if not getattr(rpc, "_funding_balance_pruned", False):
        bal_started = MONO()
        try:
            try:
                while any(lo[w] < hi[w] for w in wallets):
                    if out_of_time():
                        timed_out = True
                        break
                    todo = [w for w in wallets if lo[w] < hi[w]]
                    mids = {w: (lo[w] + hi[w]) // 2 for w in todo}
                    try:
                        res = batch_with_retry([("eth_getBalance", [w, hex(mids[w])]) for w in todo])
                    except TimeoutError:
                        timed_out = True
                        break
                    for w, x in zip(todo, res):
                        if int(x, 16) > 0:
                            hi[w] = mids[w]
                        else:
                            lo[w] = mids[w] + 1
                found = {w: lo[w] for w in wallets if lo[w] == hi[w]}
                r["launch"]["funding_method"] = f"first-funded block per wallet, up to {days:g} days back"
            except PrunedState:  # no archive state at old blocks: switch to block scans for this RPC
                rpc._funding_balance_pruned = True
                found = None
            except RuntimeError:
                found = None
        finally:
            balance_search_s += max(MONO() - bal_started, 0.0)
    sends, unresolved, traced = [], 0, set()
    why = r["launch"].setdefault("funding_unresolved", collections.Counter())
    details = r["launch"].setdefault("funding_details", {})
    if found:
        blocks = sorted(set(found.values()))
        txs = {}
        step = max(getattr(rpc, "batch_size", 20) or 20, 1)
        for i in range(0, len(blocks), step):
            if out_of_time():
                timed_out = True
                break
            part = blocks[i:i + step]
            try:
                got = batch_with_retry([("eth_getBlockByNumber", [hex(b), True]) for b in part])
            except TimeoutError:
                timed_out = True
                break
            txs.update(zip(part, got))
        by_block = collections.defaultdict(list)
        for w, b in found.items():
            if b not in txs:
                unresolved += 1
                continue
            hits = [t["from"].lower() for t in (txs[b] or {}).get("transactions", [])
                    if (t.get("to") or "").lower() == w and int(t["value"], 16) > 0]
            if hits:
                sends.append((hits[0], w))
                traced.add(w)
                details[w] = {"funder": hits[0], "how": "direct native transfer", "block": b}
            elif lo0 < b < end:  # funded inside a contract call (multisend/disperse): group by the block it happened in
                by_block[b].append(w)
            else:  # b == lo0: funded before the lookback; b == end: no native coin at any point in the window
                why["older" if b <= lo0 else "unfunded"] += 1
                unresolved += 1
        for b, ws in by_block.items():
            if len(ws) >= 3:
                sends += [(f"contract call in block {b}", w) for w in ws]
                traced.update(ws)
                for w in ws:
                    details[w] = {"funder": f"contract call in block {b}", "how": "contract call", "block": b}
            else:
                unresolved += len(ws)
        unresolved += len(set(wallets) - set(found))
        if timed_out:
            timeout_note(len(traced))
        set_timing()
        return sends, unresolved
    pre = int(FUNDING_LOOKBACK_S / bt)
    span = list(range(max(t0 - pre, 0), t0 + 1))[-MAX_FUND_BLOCKS:]
    if source is not None and len(span) * bt < FUNDING_LOOKBACK_S:
        r["launch"]["funding_method"] = "not traced: the RPC keeps no old balances"
        r.setdefault("cant_check", []).append(_untraced_line(source, len(wallets), asked or len(wallets)))
        set_timing()
        return [], len(wallets)
    r["launch"]["funding_method"] = f"block scan of the {len(span)} blocks (~{len(span) * bt / 60:.0f} min) before launch"
    seen = set()
    wallet_set = set(wallets)
    step = max(getattr(rpc, "batch_size", 20) or 20, 1)
    scan_started = MONO()
    try:
        for i in range(0, len(span), step):
            if out_of_time():
                timed_out = True
                break
            part = span[i:i + step]
            try:
                got = batch_with_retry([("eth_getBlockByNumber", [hex(n), True]) for n in part])
            except TimeoutError:
                timed_out = True
                break
            for blk in got:
                for tx in (blk or {}).get("transactions", []):
                    to = (tx.get("to") or "").lower()
                    if to in wallet_set and int(tx["value"], 16) > 0:
                        sends.append((tx["from"].lower(), to))
                        seen.add(to)
                        details.setdefault(to, {"funder": tx["from"].lower(), "how": "direct native transfer",
                                                "block": int(tx.get("blockNumber", "0x0"), 16) or None})
    finally:
        block_scan_s += max(MONO() - scan_started, 0.0)
    if timed_out:
        timeout_note(len(seen))
    set_timing()
    return sends, len(set(wallets) - seen)


def first_funder(rpc, wallet, t0, end, bt, budget_s=None, lookback_days=None):
    scratch = {"launch": {}, "notes": []}
    kwargs = {}
    if budget_s is not None:
        kwargs["budget_s"] = budget_s
    if lookback_days is not None:
        kwargs["lookback_days"] = lookback_days
    sends, _ = first_funders(rpc, [wallet], t0, end, bt, scratch, **kwargs)
    detail = scratch["launch"].get("funding_details", {}).get(wallet)
    if detail:
        return detail
    if sends:
        return {"funder": sends[0][0], "how": "native transfer", "block": None}
    return None


def pool_wash_funder(t0, end, head, bt):
    """funder(rpc, wallet, receiver=False) for pool_wash.check: the wallet's first native funder or None, searched up
    to end, or up to head for a receiving wallet (a waiting wallet is often funded later). first_funder reads a lookup
    that ran out of budget, found nothing on an RPC without old balances, whose balance search failed, or whose wallet
    was funded before the lookback or inside a contract call, as no funder; this raises instead, so the check says it
    wasn't checked.

    The balance search assumes the wallet still holds native coin at the end of its range. When it holds none there,
    only a wallet that never sent a transaction is unfunded (native coin leaves a wallet only by a transaction it
    signed or authorized); one that sent some is searched again up to the block before its last one, when it last
    held coin for gas, and if that finds nothing either, its funder couldn't be found."""
    lo0 = max(t0 - int(FUNDING_LOOKBACK_DAYS * 86400 / bt), 1)

    def lookup(rpc, wallet, stop):
        """(funder or None, whether it held no native coin at stop)."""
        scratch = {"launch": {}, "notes": []}
        sends, _ = first_funders(rpc, [wallet], t0, stop, bt, scratch, budget_s=pool_wash.SECONDS)
        detail = scratch["launch"].get("funding_details", {}).get(wallet)
        hit = detail["funder"] if detail else (sends[0][0] if sends else None)
        method = scratch["launch"]["funding_method"]
        searched = method.startswith("first-funded block")
        if hit is None and not searched and getattr(rpc, "_funding_balance_pruned", False):
            raise pool_wash.NoBalanceHistory(wallet)
        if hit is None and (rpc.state["capped"] or MONO() >= rpc.deadline):
            raise TimeoutError("pool wash funder lookups ran out of budget")
        if hit is None and not searched:
            raise pool_wash.FunderNotFound(wallet)  # the balance search failed and the block scan found nothing
        empty = bool(scratch["launch"].get("funding_unresolved", {}).get("unfunded"))
        if hit is None and not empty:  # funded before the lookback, inside a contract call it can't attribute, or unread
            raise pool_wash.FunderNotFound(wallet)
        # a short Blockscout page with no deposit means unfunded; a full one is unread. The RPC lookup that runs after
        # Blockscout stopped has its own unfunded reading, so that one passes through.
        if "from Blockscout" in method and "after Blockscout stopped" not in method:
            return hit, False
        return hit, empty

    def nonce(rpc, wallet, block):
        return int(rpc.call("eth_getTransactionCount", [wallet, hex(block)]), 16)

    def funder(rpc, wallet, receiver=False):
        stop = head if receiver else end
        hit, empty = lookup(rpc, wallet, stop)
        if hit or not empty:
            return hit
        sent = nonce(rpc, wallet, stop)
        if not sent:
            return None
        lo, hi = lo0, stop  # the block of its last transaction: the first where its nonce is already sent
        while lo < hi:
            mid = (lo + hi) // 2
            if nonce(rpc, wallet, mid) >= sent:
                hi = mid
            else:
                lo = mid + 1
        hit = lookup(rpc, wallet, lo - 1)[0] if lo > lo0 else None
        if hit is None:
            raise pool_wash.FunderNotFound(wallet)
        return hit
    return funder


def finish(r, rpc, addr, unit, total, burned, t0, head, logs=None, rug_from=None, too_many=False, lp_history=True,
           timer=None, launch_ts=None, run_creator_history=False, run_serial=True, deep=False,
           early_callback=None, post_early_stage=None, prestarted=None, replay_state=None, trade_sources=None,
           recent_from_block=None, cluster_cant=None):
    import dump_explainer as dump_checks
    import serial_launcher as serial_checks

    timer = timer or StageTimer(r, rpc)
    timer.stage("holder_replay")
    initial_flags = list(r.get("extra_flags") or [])
    initial_notes = list(r.get("notes") or [])
    creator = r.get("creator")
    m = r.get("market") or {}
    pools_all = set(m.get("pairs") or [])
    pair_liq = {k.lower(): v for k, v in (m.get("pair_liquidity") or {}).items()}
    v4_ids_all = {p.lower() for p in (m.get("pairs_any") or []) if len(p) == 66}
    # control checks skip dust pools; a pool DexScreener gives no liquidity figure for is unknown, not dust, so it stays in
    v4_ids_control = {p for p in v4_ids_all if pair_liq.get(p, MIN_POOL_USD) >= MIN_POOL_USD}
    pools = {p for p in pools_all if pair_liq.get(p.lower(), MIN_POOL_USD) >= MIN_POOL_USD}
    scan_from = t0 if t0 is not None else rug_from
    prestarted_cheap = None
    h = {}
    replay_bal = None
    if replay_state is not None:
        complete = replay_state.complete
        logs = replay_state.logs if complete else None
        replay_bal = replay_state.balances if complete else None
    elif logs is not None:
        complete = True
    elif t0 is not None and not too_many:
        logs, complete = rpc.logs({"address": addr, "topics": [TRANSFER]}, t0, head, cap=MAX_LOGS)
    else:
        complete = False
    if prestarted is not None:
        prestarted.set_transfer_logs(replay_state.logs if replay_state is not None else logs)
        prestarted_cheap = prestarted.cheap_outcomes()
        prestarted.early_value()
    v4_pool_manager = (
        prestarted.v4_pool_manager if prestarted is not None else
        v4_manager(rpc, addr, v4_ids_all, scan_from, head, logs if complete else None)
        if scan_from is not None and v4_ids_all else None
    )
    if scan_from is not None and not pools_all and not v4_ids_all:
        r["notes"].append("DexScreener lists no pools for this coin on this chain yet, so the liquidity checks (who controls it, "
                          "whether it was pulled) had nothing to check, and pools show as 'contract' in the holder list. "
                          "New pools can take a few minutes to be listed; run it again later.")
    if complete:
        if replay_bal is None:
            replay_bal = replay(logs)
        top = [(a, b / unit) for a, b in replay_bal.most_common(25) if a not in (ZERO,) and b > 0]
        codes = rpc.batch([("eth_getCode", [a, "latest"]) for a, _ in top])
        rows, people = [], 0.0
        pool_like = set(pools_all)
        if v4_pool_manager:
            pool_like.add(v4_pool_manager)
        for (a, amt), c in zip(top, codes):
            kind = ("burn" if a == DEAD else "creator" if a == creator else "pool" if a in pool_like else wallet_kind(c))
            rows.append({"address": a, "share": amt / total, "kind": kind})
        h["top"] = rows[:20]
        h["top10_people_share"] = sum(x["share"] for x in [x for x in rows if x["kind"].startswith("person")][:10])
        h["transfers"] = replay_state.transfer_count if replay_state is not None else len(logs)
    elif t0 is None:
        h["note"] = "No launch block to replay from; holder list from GeckoTerminal's summary only."
    else:
        h["note"] = "Too many transfers to replay; holder list from GeckoTerminal's summary only."
    if creator:
        r["creator_share"] = int(rpc.eth_call(addr, "0x70a08231" + word(creator)), 16) / unit / total
    gt = gt_holders(r["chain"], addr)
    if gt:
        h["count"] = gt.get("count")
        h["distribution"] = gt.get("distribution_percentage")
    r["holders"] = h
    pool_targets = set(pools_all)
    if v4_pool_manager:
        pool_targets.add(v4_pool_manager)
    replay_outflows = replay_state.outflows if replay_state is not None and replay_state.trimmed else None
    replay_outflow_first = replay_state.outflow_first if replay_state is not None and replay_state.trimmed else None
    for b in r.get("bundles", []):
        r.setdefault("extra_flags", []).append(b["text"].rstrip(".") + wallet_flow_note(rpc, addr, b["wallets"], total, unit,
                                                                                         complete, logs, replay_bal, pool_targets,
                                                                                         replay_outflows, replay_outflow_first))
    bundle_flags = _stage_additions(initial_flags, r.get("extra_flags") or [])
    for c in r.get("clusters", []):
        c["flow_note"] = wallet_flow_note(rpc, addr, c["wallets"], total, unit,
                                          complete, logs, replay_bal, pool_targets, replay_outflows,
                                          replay_outflow_first)
        c["held_share"] = sum(max((replay_bal or {}).get(w, 0), 0) for w in c["wallets"]) / unit / total if complete and replay_bal else c.get("held_share", 0)
    timer.stage("holder_patterns")
    extra_cant = []
    try:
        hp_flags, hp_cant = holder_patterns.evm_holder_pattern_flags(
            rpc, addr, total, unit, m, logs if complete else None, replay_bal, pools_all,
            (r.get("launch") or {}).get("block_time_s"),
            first_receive_block=(replay_state.first_receive_block if replay_state is not None else None),
            replay_advice=holder_replay_advice(r.get("chain")),
        )
        r.setdefault("extra_flags", []).extend(hp_flags)
        extra_cant.extend(hp_cant)
    except (RuntimeError, OSError, urllib.error.HTTPError, urllib.error.URLError) as e:
        advice = (
            "set PUBLICNODE_TOKEN (free at allnodes.com/publicnode)."
            if r.get("chain") in ("ethereum", "base", "bsc", "hyperevm") else
            f"set RPC_{(r.get('chain') or '<CHAIN>').upper()} to a keyed archive RPC."
        )
        extra_cant.append("Wallet-farm and fake-volume checks couldn't complete on this RPC "
                          f"({type(e).__name__}); {advice}")
    holder_flags = _stage_additions(initial_flags + bundle_flags, r.get("extra_flags") or [])
    if m.get("copycat_flag"):
        r.setdefault("extra_flags", []).append(m["copycat_flag"])
    if m.get("copycat_note"):
        r["notes"].append(m["copycat_note"])
    if m.get("copycat_cant_check"):
        extra_cant.append(m["copycat_cant_check"])
    copycat_flags = _stage_additions(
        initial_flags + bundle_flags + holder_flags, r.get("extra_flags") or [],
    )
    timer.stop()
    base_flags = list(r.get("extra_flags") or [])
    base_notes = list(r.get("notes") or [])
    finish_notes = _stage_additions(initial_notes, base_notes)

    def stage_result(local, cant=None):
        return _isolated_stage_result(base_flags, base_notes, local, cant)

    def timed_stage(name, stage):
        return _timed_stage(rpc, name, stage)

    def wait_until_ready(event):
        event.wait()
        if hasattr(rpc, "_raise_if_cancelled"):
            rpc._raise_if_cancelled()

    def creator_history_stage():
        if run_creator_history:
            return _creator_history_stage(rpc, r, addr, t0, launch_ts, head)
        return stage_result(copy.deepcopy(r))

    def serial_stage():
        wait_until_ready(post_early_ready)
        serial_report = copy.deepcopy(r)
        funding = post_early_value.get("result")
        if funding:
            funding_report = funding["report"]
            for key in (
                "launch", "clusters", "creator_funding", "_creator_funding_lookups",
                "_creator_funding_hops_checked", "_creator_funding_hops_cant",
                "_creator_funding_hops_notes",
            ):
                if key in funding_report:
                    serial_report[key] = copy.deepcopy(funding_report[key])
        return _serial_stage(rpc, serial_report, addr, t0, head, run_serial, deep)

    network_ready = threading.Event()
    network_value = {}
    post_early_ready = threading.Event()
    post_early_value = {}
    if prestarted is not None:
        prestarted.cancel_events.extend((post_early_ready, network_ready))
    if post_early_stage is None:
        post_early_ready.set()

    def funder_stage():
        try:
            local = copy.deepcopy(r)
            cant = post_early_stage(local) if post_early_stage is not None else []
            if run_serial and "_creator_funding_lookups" in local:
                notes_before = list(local.get("notes") or [])
                hop_cant = serial_checks._ensure_source_hops(
                    sys.modules[__name__], rpc, local, t0,
                    MONO() + serial_checks.serial_seconds(deep=deep),
                )
                hop_notes = _stage_additions(notes_before, local.get("notes") or [])
                local["notes"] = notes_before
                local["_creator_funding_hops_cant"] = hop_cant
                local["_creator_funding_hops_notes"] = hop_notes
                local["_creator_funding_hops_checked"] = True
            value = stage_result(local, cant)
            post_early_value["result"] = value
            return value
        finally:
            post_early_ready.set()

    def creator_network_stage():
        try:
            wait_until_ready(post_early_ready)
            network_report = copy.deepcopy(r)
            funding = post_early_value.get("result")
            if funding:
                funding_report = funding["report"]
                for key in ("launch", "clusters", "creator_funding", "_creator_funding_lookups"):
                    if key in funding_report:
                        network_report[key] = copy.deepcopy(funding_report[key])
            value = _creator_network_stage(rpc, network_report, addr, head, unit, total)
            network_value["result"] = value
            return value
        finally:
            network_ready.set()

    def cluster_stage():
        wait_until_ready(post_early_ready)
        local = copy.deepcopy(r)
        funding = post_early_value.get("result")
        if funding and "creator_funding" in funding["report"]:
            local["creator_funding"] = copy.deepcopy(funding["report"]["creator_funding"])
        trades = (replay_state.trades if replay_state is not None else
                  cluster_selling.TradeStats.from_logs(logs, trade_sources, recent_from_block))
        result = cluster_selling.add_evm_cluster_selling(
            sys.modules[__name__], rpc, local, head, int(round(total * unit)), replay_bal, trades,
        )
        local.setdefault("notes", []).extend(result.get("notes") or [])
        return stage_result(local, result.get("cant_check") or [])

    def dump_stage():
        local = copy.deepcopy(r)

        def add_deep_context(report):
            wait_until_ready(network_ready)
            network = network_value.get("result")
            wait_until_ready(post_early_ready)
            if network:
                report["creator_network"] = copy.deepcopy(
                    network["report"].get("creator_network")
                )
            funding = post_early_value.get("result")
            if funding:
                funding_report = funding["report"]
                for key in ("clusters", "creator_funding"):
                    if key in funding_report:
                        report[key] = copy.deepcopy(funding_report[key])
                if "launch" in funding_report:
                    report["launch"] = copy.deepcopy(funding_report["launch"])

        if "dump_explainer" not in local:
            dump_checks.add_evm_dump_explainer(
                sys.modules[__name__], rpc, local, addr, head, unit,
                before_classify=add_deep_context,
            )
        return stage_result(local, (local.get("dump_explainer") or {}).get("cant_check") or [])

    def lp_stage():
        local = copy.deepcopy(r)
        if scan_from is not None and lp_history:
            start = m.get("first_pair_ts") or (local.get("launch") or {}).get("ts") or 0
            lp_flags, lp_notes = lp_control(rpc, pools, creator, scan_from, head)
            local.setdefault("extra_flags", []).extend(lp_flags)
            local["notes"].extend(lp_notes)
            v4_flags, v4_notes = lp_control_v4(
                rpc, addr, v4_ids_all, creator, scan_from, head, start,
                v4_pool_manager, v4_ids_control, pair_liq,
            )
            local.setdefault("extra_flags", []).extend(v4_flags)
            local["notes"].extend(v4_notes)
            local.setdefault("extra_flags", []).extend(
                liquidity_pulls(rpc, pools_all, addr, creator, scan_from, head, start)
            )
        return stage_result(local)

    def contract_stage():
        import contract_traps

        local = copy.deepcopy(r)
        cant = []
        try:
            traps = contract_traps.check_contract_traps(
                rpc, addr, local.get("chain"), m, int(total * unit),
            )
            local.setdefault("extra_flags", []).extend(traps.get("flags") or [])
            cant = traps.get("cant_check") or []
        except RuntimeError as error:
            cant = [
                "Contract trap checks couldn't finish: this RPC refused one of the calls "
                f"({type(error).__name__})."
            ]
        return stage_result(local, cant)

    if prestarted_cheap is not None:
        cheap_outcomes = prestarted_cheap
    else:
        cheap_stages = [
            ("contract_traps", lambda: timed_stage("contract_traps", contract_stage)),
            ("lp_control_liquidity_pulls", lambda: timed_stage("lp_control_liquidity_pulls", lp_stage)),
        ]
        cheap_outcomes = run_parallel_stages(cheap_stages, max_workers=2, rpc=rpc)
        early_flags = []
        early_notes = []
        for stage_name in ("lp_control_liquidity_pulls", "contract_traps"):
            wrapped = cheap_outcomes[stage_name]
            value = wrapped.get("value") if isinstance(wrapped, dict) else None
            if value:
                early_flags.extend(value["flags"])
                early_notes.extend(value["notes"])
        finding = bool(early_flags or verdict.creator_pull(early_flags, early_notes))
        early_value = {
            "verdict": (
                verdict.main_verdict(early_flags, notes=early_notes)
                if finding else
                "No LP or contract trap found yet." if scan_from is not None and lp_history else
                "LP checks were skipped; no contract trap found yet."
            ),
            "seconds": round(max(MONO() - timer.wall_started, 0.0), 3),
        }
        r["early_verdict"] = early_value
        if early_callback is not None:
            early_callback(early_value)

    deep_stages = []
    if post_early_stage is not None:
        deep_stages.append(("funder_tracing", lambda: timed_stage("funder_tracing", funder_stage)))
    if prestarted is None:
        deep_stages.append(("creator_history", lambda: timed_stage("creator_history", creator_history_stage)))
    deep_stages.append(("serial_launcher", lambda: timed_stage("serial_launcher", serial_stage)))
    deep_stages.append(("creator_network", lambda: timed_stage("creator_network", creator_network_stage)))
    deep_stages.append(("dump_explainer", lambda: timed_stage("dump_explainer", dump_stage)))
    if post_early_stage is not None and trade_sources is not None:
        if complete and creator:
            deep_stages.append(("cluster_selling", lambda: timed_stage("cluster_selling", cluster_stage)))
        else:
            extra_cant.append(cluster_selling.NO_REPLAY if not complete else cluster_selling.NO_ROOT)
    if cluster_cant:
        extra_cant.append(cluster_cant)
    deep_outcomes = run_parallel_stages(
        deep_stages, max_workers=len(deep_stages), rpc=rpc,
        cancel_events=(post_early_ready, network_ready),
    )
    if prestarted is not None:
        deep_outcomes["creator_history"] = prestarted.creator_history_outcome()
        prestarted.shutdown()
    stage_outcomes = {
        "creator_history": deep_outcomes["creator_history"],
        "contract_traps": cheap_outcomes["contract_traps"],
        "lp_control_liquidity_pulls": cheap_outcomes["lp_control_liquidity_pulls"],
        "serial_launcher": deep_outcomes["serial_launcher"],
        "creator_network": deep_outcomes["creator_network"],
        "dump_explainer": deep_outcomes["dump_explainer"],
    }
    for name in ("funder_tracing", "cluster_selling"):
        if name in deep_outcomes:
            stage_outcomes[name] = deep_outcomes[name]
    stage_values = {}
    for name, outcome in stage_outcomes.items():
        if isinstance(outcome, dict):
            r.setdefault("timings", {})[name] = outcome["timing"]
            if outcome.get("value") is not None:
                stage_values[name] = outcome["value"]
            elif outcome.get("error") is not None:
                stage_values[name] = {"error": outcome["error"], "flags": [], "notes": [], "cant": []}

    failures = {
        "funder_tracing": "Funder tracing and creator-context checks couldn't finish",
        "creator_history": "Creator history check couldn't finish",
        "serial_launcher": "Serial-launcher check couldn't finish",
        "creator_network": "Creator-network check couldn't finish",
        "dump_explainer": "Dump-explainer check couldn't finish",
        "cluster_selling": "Creator-linked wallets check couldn't finish",
        "lp_control_liquidity_pulls": "LP control and liquidity-pull checks couldn't finish",
        "contract_traps": "Contract trap checks couldn't finish",
    }
    for name, value in stage_values.items():
        if value.get("error") is not None:
            error = value["error"]
            value["cant"] = [f"{failures[name]} ({type(error).__name__})."]

    funder_value = stage_values.get("funder_tracing") or {}
    creator_value = stage_values.get("creator_history") or {}
    serial_value = stage_values.get("serial_launcher") or {}
    network_result = stage_values.get("creator_network") or {}
    dump_value = stage_values.get("dump_explainer") or {}
    cluster_value = stage_values.get("cluster_selling") or {}
    lp_value = stage_values.get("lp_control_liquidity_pulls") or {}
    contract_value = stage_values.get("contract_traps") or {}

    funding_report = funder_value.get("report") or {}
    for key in (
        "launch", "clusters", "creator_funding", "_creator_funding_lookups",
        "_creator_funding_hops_checked",
    ):
        if key in funding_report:
            r[key] = funding_report[key]
    r.pop("_creator_funding_lookups", None)
    r.pop("_creator_funding_hops_checked", None)
    r.pop("_creator_funding_hops_cant", None)
    r.pop("_creator_funding_hops_notes", None)
    for c in r.get("clusters", []):
        c["flow_note"] = wallet_flow_note(
            rpc, addr, c["wallets"], total, unit, complete, logs, replay_bal, pool_targets,
            replay_outflows, replay_outflow_first,
        )
        if complete and replay_bal:
            c["held_share"] = sum(max(replay_bal.get(w, 0), 0) for w in c["wallets"]) / unit / total
    serial_flags = serial_value.get("flags") or []
    r["extra_flags"] = (
        list(serial_flags)
        + initial_flags
        + list(funder_value.get("flags") or [])
        + list(creator_value.get("flags") or [])
        + list(network_result.get("flags") or [])
        + list(cluster_value.get("flags") or [])
        + list(dump_value.get("flags") or [])
        + bundle_flags
        + list(lp_value.get("flags") or [])
        + holder_flags
        + copycat_flags
        + list(contract_value.get("flags") or [])
    )
    r["notes"] = list(initial_notes)
    for value in (funder_value, creator_value, serial_value, network_result, cluster_value, dump_value):
        r.setdefault("notes", []).extend(value.get("notes") or [])
    copycat_note = m.get("copycat_note")
    if copycat_note in finish_notes:
        finish_notes.remove(copycat_note)
    r["notes"].extend(finish_notes)
    r["notes"].extend(lp_value.get("notes") or [])
    if copycat_note:
        r["notes"].append(copycat_note)
    r["notes"].extend(contract_value.get("notes") or [])
    for name, key in (
        ("serial_launcher", "serial"),
        ("creator_network", "creator_network"),
        ("cluster_selling", "cluster_selling"),
        ("dump_explainer", "dump_explainer"),
    ):
        value = stage_values.get(name) or {}
        report = value.get("report") or {}
        if key in report:
            r[key] = report[key]

    contract_traps_cant = contract_value.get("cant") or []
    creator_network_cant = network_result.get("cant") or []
    dump_cant = dump_value.get("cant") or []
    stage_cant = []
    for value in (funder_value, creator_value, serial_value, cluster_value, lp_value):
        stage_cant.extend(value.get("cant") or [])
    timer.stage("verdict")
    r["flags"] = flags(r)
    r["flag_codes"] = verdict.flag_codes(r["flags"])
    unresolved_share = (r.get("launch") or {}).get("funding_unresolved_share", 0.0)
    serial_result = r.get("serial")
    serial_complete = (
        None if serial_result is None else
        not serial_result.get("error")
        and not (serial_result.get("partial")
                 and serial_result.get("siblings_30d", 0) < serial_checks.SERIAL_MIN)
    )
    r["verdict"] = verdict.main_verdict(
        r["flags"], launch_checks_ran=bool(r.get("launch")), notes=r["notes"],
        unresolved_funder_share=unresolved_share, serial_complete=serial_complete,
    )
    r["cant_check"] = list(dict.fromkeys([
        "Funding sent as tokens (USDC/USDT) rather than the native coin.",
        "Funding through a bridge or an exchange withdrawal (the funder can look like a busy wallet).",
        "Who controls the creator wallet, or whether its tokens are promised to an airdrop or vesting.",
        "Contract functions found only by name (a renamed mint or blacklist function is missed); sell simulation needs a v2-style pool.",
        "LP control and liquidity pulls cover Uniswap v2/v3/v4-style pools; Aerodrome and other non-Uniswap designs are not covered yet.",
        "Pools DexScreener doesn't list. Pool addresses, pool age and liquidity figures come from DexScreener, not from the chain.",
        "On v3/v4 pools, shares are of liquidity units; positions in different price ranges aren't directly comparable.",
        "Smart-contract wallets (Safe multisigs, Coinbase Smart Wallet and similar) are labeled 'contract', so a person using "
        "one isn't counted among early buyers, funders or 'person' holders. 'person' means a plain wallet, which can also be a bot or an exchange.",
        "'Creator' means the wallet that sent the transaction that first minted the token. On launchpads that can be the "
        "launchpad's own wallet, not the person behind the coin.",
    ] + extra_cant + contract_traps_cant + creator_network_cant + dump_cant + stage_cant))
    timer.finish()
    return r


def human_span(seconds):
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "time unknown"
    if not math.isfinite(seconds) or seconds < 0 or seconds > MAX_HUMAN_SPAN_S:
        return "time unknown"
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f}h"


def fmt(r):
    import creator_network as creator_network_checks
    import dump_explainer as dump_checks
    import serial_launcher as serial_checks

    m = r.get("market") or {}
    s = r["supply"]
    lines = [f"Launch check: {r['symbol']} on {r['chain']} · {r['address']}"]
    unresolved_share = (r.get("launch") or {}).get("funding_unresolved_share", 0.0)
    serial_result = r.get("serial")
    serial_complete = (
        None if serial_result is None else
        not serial_result.get("error")
        and not (serial_result.get("partial")
                 and serial_result.get("siblings_30d", 0) < serial_checks.SERIAL_MIN)
    )
    final_verdict = r.get("verdict") or verdict.main_verdict(
        r.get("flags", []), launch_checks_ran=bool(r.get("launch")), notes=r.get("notes"),
        unresolved_funder_share=unresolved_share, serial_complete=serial_complete,
    )
    lines.append(final_verdict)
    early = (r.get("early_verdict") or {}).get("verdict")
    if early and early != final_verdict:
        lines.append(f"Early LP/contract look: {early}")
    if r.get("serial"):
        lines += serial_checks.card_lines(r)
    if r.get("creator_network"):
        lines += creator_network_checks.card_lines(r)
    if r.get("dump_explainer"):
        lines += dump_checks.card_lines(r)
    if m:
        liq = "unknown (DexScreener gives no figure)" if m.get("liquidity") is None else f"${m['liquidity']:,.0f}"
        lines.append(f"Price ${m['price']:.8g} · liquidity {liq} · DexScreener FDV ${m['dex_fdv'] or 0:,.0f}"
                     + (f" · real FDV ${s['real_fdv']:,.0f}" if s.get("real_fdv") else ""))
    lines.append(f"Supply {s['total']:,.0f} · burned {s['burned']:,.0f}")
    L = r.get("launch")
    if L:
        lines.append(f"{'Created in slot' if r['chain'] == 'solana' else 'Minted block'} {L['block']} ({time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(L['ts']))}) by {L['creator']}"
                     f" · creator holds {r.get('creator_share', 0):.1%} now")
        if L.get("first_buy_ts"):
            lines.append(f"Trading opened {time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(L['first_buy_ts']))} "
                         f"(block {L['first_buy_block']}), {human_span(L['first_buy_ts'] - L['ts'])} after the mint")
        if L.get("early_buyers") is not None and L.get("early_bought_share") is not None:
            lines.append(f"First {L.get('window_s', LAUNCH_WINDOW_S)}s of trading: {L['early_buyers']} wallets took {L['early_bought_share']:.1%} of supply")
        multisend = (L.get("airdropped") or {}).get("multisend")
        if multisend:
            funders = len(L["airdropped"].get("funders_not_creator") or [])
            lines.append(f"Before the pool, the team's multisend{'s' if multisend['contracts'] > 1 else ''} sent "
                         f"{multisend['share']:.1%} of supply to {multisend['count']} wallets (airdrop-style; "
                         "same-transaction presale payouts look the same)"
                         + (f"; {funders} team wallet{'s' if funders > 1 else ''} other than the creator paid it"
                            if funders else "") + ".")
        unresolved = L.get("funding_unresolved_count")
        if unresolved is None and isinstance(L.get("funding_unresolved"), int):
            unresolved = L["funding_unresolved"]
        if unresolved and L.get("early_buyers"):
            lines.append(
                f"Couldn't trace the funder of {unresolved} of {L['early_buyers']} early buyers "
                f"({unresolved / L['early_buyers']:.1%})"
            )
    display_flags = [
        item["text"] for item in verdict.flag_codes(r["flags"]) if item["code"] != "SERIAL_NET"
    ]
    lines.append("")
    lines.append("Red flags:" if display_flags else
                 "Red flags: none beyond the serial-launcher finding above." if len(display_flags) < len(r["flags"]) else
                 "Red flags: none (see the verdict above).")
    lines += [f"- {flag}" for flag in display_flags]
    h = r["holders"]
    if h.get("top"):
        lines.append("")
        lines.append(f"Top holders (replayed {h['transfers']:,} transfers):" if "transfers" in h
                     else "Top holders (largest 20 token accounts):")
        lines += [f"  {x['address']}  {x['share']:6.2%}  {x['kind']}" for x in h["top"][:12]]
    if h.get("count"):
        dist = ", ".join(f"{k.replace('_', '-')} {float(v):.1f}%" for k, v in (h.get("distribution") or {}).items() if v is not None)
        lines.append(f"Holders {h['count']:,}" + (f" · share by rank: {dist}" if dist else "") + " (GeckoTerminal, pools included)")
    if h.get("note"):
        lines.append(h["note"])
    for n in r["notes"]:
        lines.append(f"Note: {n}")
    lines.append("")
    lines.append("Couldn't check:")
    lines += [f"- {c}" for c in r["cant_check"]]
    return "\n".join(lines)


def fmt_timings(r):
    timings = r.get("timings") or {}
    rows = sorted(((stage, values) for stage, values in timings.items() if stage != "total"),
                  key=lambda row: row[1]["seconds"], reverse=True)
    width = max([len("Stage")] + [len(stage) for stage, _ in rows])
    lines = ["Timings:", f"{'Stage':<{width}}  {'Seconds':>7}  {'Calls':>5}  {'Rate limited':>12}"]
    lines += [f"{stage:<{width}}  {values['seconds']:7.3f}  {values['rpc_calls']:5d}  "
              f"{values.get('rate_limited', 0):12d}" for stage, values in rows]
    total = timings.get("total") or {"seconds": sum(values["seconds"] for _, values in rows),
                                      "rpc_calls": sum(values["rpc_calls"] for _, values in rows),
                                      "rate_limited": sum(values.get("rate_limited", 0) for _, values in rows)}
    lines.append(f"Total wall time: {total['seconds']:.3f}s · {total['rpc_calls']} calls · "
                 f"{total.get('rate_limited', 0)} rate limited"
                 + (f" · final in-flight cap {total['max_inflight']}" if "max_inflight" in total else ""))
    return "\n".join(lines)


FREE_KEYS = ("Free keys fix this: PUBLICNODE_TOKEN from allnodes.com/publicnode (Ethereum, Base, BNB, HyperEVM) "
             "or HELIUS_API_KEY from helius.dev (Solana). Or set RPC_<CHAIN> to your own endpoint.")


def main(argv):
    try:
        run(argv)
    except urllib.error.HTTPError as e:
        host = urllib.parse.urlparse(e.filename or "").netloc or "the server"  # host only: the full URL can carry a key
        if e.code in (401, 404) and ("publicnode.com" in host or "helius" in host):  # 403 is how publicnode throttles
            raise SystemExit(f"{host} rejected the request (HTTP {e.code}). If you set PUBLICNODE_TOKEN, HELIUS_API_KEY "
                             "or RPC_<CHAIN>, check the value is right.")
        raise SystemExit(f"{host} kept refusing requests (HTTP {e.code}), usually rate limiting on a public endpoint. "
                         + FREE_KEYS)
    except http.client.InvalidURL:
        raise SystemExit("That address or RPC URL has characters that can't go in a web address. Check it and try again.")
    except (OSError, http.client.HTTPException) as e:
        if "--debug" in argv:
            raise
        raise SystemExit(f"Network problem: {type(e).__name__}: {getattr(e, 'reason', e)}. Check your connection and run it again.")
    except RuntimeError as e:
        if "--debug" in argv:
            raise
        if "rate" in str(e).lower():
            raise SystemExit(f"The RPC kept rate-limiting ({e}). " + FREE_KEYS)
        raise SystemExit(f"The RPC returned an error this check can't work around: {e}. Run it again, "
                         "or set RPC_<CHAIN> to another endpoint. " + FREE_KEYS)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, ZeroDivisionError) as e:
        if "--debug" in argv:
            raise
        raise SystemExit(f"launch-check hit data it didn't expect ({type(e).__name__}: {e}), so there is no result. "
                         "Nothing was found either way. Run it again with --debug for details.")


def run(argv):
    chain = None
    if "--chain" in argv:
        i = argv.index("--chain")
        if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
            raise SystemExit("--chain needs a value: " + ", ".join(CHAINS))
        chain = argv[i + 1].lower()
        argv = argv[:i] + argv[i + 2:]
        if chain not in CHAINS:
            raise SystemExit(f"Unknown chain '{chain}'. Use one of: " + ", ".join(CHAINS))
    args = [a for a in argv if not a.startswith("--")]
    if not args or not args[0].strip():
        raise SystemExit(__doc__)
    addr = args[0].strip()
    if EVM_ADDRESS.fullmatch(addr):
        if chain == "solana":
            raise SystemExit(f"{addr} is an EVM address, not a Solana one. Drop --chain solana or pass the Solana mint address.")
    elif SOLANA_ADDRESS.fullmatch(addr):
        if chain and chain != "solana":
            raise SystemExit(f"{addr} looks like a Solana address, but --chain is {chain}.")
    else:
        raise SystemExit(f"'{addr}' isn't a token address. Pass the contract address: 0x followed by 40 hex characters, "
                         "or a Solana mint address (32 to 44 base58 characters).")
    any_age = False if "--quick" in argv else True if "--any-age" in argv else None
    json_output = "--json" in argv

    def show_early(result):
        print(f"Early look (LP + contract only): {result['verdict']}", flush=True)

    r = check(
        addr,
        chain,
        any_age=any_age,
        serial="--no-serial" not in argv,
        deep="--deep" in argv,
        early_callback=None if json_output else show_early,
    )
    print(json.dumps(r, indent=1) if json_output else fmt(r))
    if "--timings" in argv:
        print(fmt_timings(r))


if __name__ == "__main__":
    main(sys.argv[1:])
