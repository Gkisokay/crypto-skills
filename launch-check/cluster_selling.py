"""CREATOR_CLUSTER_SELLING: wallets the creator or its funder paid around launch that bought, hold or sold the coin.

A launch can spread its supply over many wallets that each stay small: a funder pays a crowd of fresh wallets a little
gas, they buy, then sell into the pool a bit at a time, each parked just under 1% so none shows on a holder list. The
backward funder check (who paid each early buyer) misses wallets funded long before or that bought later; this trace
goes forward from the payers instead.

Trace: the creator and its funder (each a plain wallet with at most MAX_ROOT_NONCE sent transactions; a busier one or
known infrastructure is never traced) and the plain-wallet recipients of their native-coin sends of MIN_NATIVE_RAW or
more between WINDOW_BEFORE_S before the mint and WINDOW_AFTER_S after it. A recipient is linked when it was paid no
later than the block it first got the coin (a payment after that is more likely a giveaway, a KOL payment or a wage)
and it was a launch buyer, holds more than MIN_HOLD_SHARE of supply now (from the full transfer replay, not a
top-holder cut) or sold into a pool. With at least MIN_WALLETS linked wallets that bought from
a pool or at launch, whose net take (per wallet, what it bought from the pools minus what it sold into them, floored
at 0) is MIN_SHARE of supply between them or who hold MIN_SHARE now, it fires. Gross buys and sells are context
only: day traders churn large gross volume.

Liquidity moves aren't trades: a linked wallet's pool transactions that add or remove liquidity (v2 Mint/Burn, v3
Mint/Burn, v4 ModifyLiquidity) are taken out of its buys and sells, and fee collects count as nothing. Each of its
positions is measured instead, coin and quote in against coin and quote out: a closed position that gave back less
coin than went in sold the difference through the pool (a filled range), one that gave back more coin for quote
bought it; same coin back, or a position still open, is neither. Its largest removal is a share of the pool's
liquidity units just before it, which for v3/v4 ranges is not a share of the pool's dollars.
"""
import collections
import re
import time

import creator_network
import wallet_history

MIN_NATIVE_RAW = 10 ** 15  # 0.001 of an 18-decimal native coin: gas dusts count
WINDOW_BEFORE_S = 48 * 3600
WINDOW_AFTER_S = 24 * 3600
MAX_ROOT_NONCE = 500
MIN_HOLD_SHARE = 0.00001  # 0.001% of supply
MIN_WALLETS = 3
MIN_SHARE = 0.05
ONE_WAY_MAX_BUYS = 2
ONE_WAY_MIN_SELLS = 10
PARK_CEILING = 0.01
PARK_BAND = 0.001  # +-0.05%
PARK_MIN_WALLETS = 10
TRACE_SECONDS = 120
TRACE_CALL_CAP = 5_000
LP_LOG_CAP = 20_000
ZERO = "0x" + "0" * 40
LP_SECONDS = 60
LP_CALL_CAP = 2_000
LP_SAME_COIN = 10_000  # a position giving back within 0.01% of the coin that went in gave back the same coin
BLOCK_MARGIN = 1.5  # block-time drift allowance when turning the time window into blocks; rows are filtered by time
LABEL = "Creator-linked wallets"
NO_REPLAY = f"{LABEL}: couldn't check: the transfer history was too long to replay."
NO_ROOT = f"{LABEL}: couldn't check: no traceable creator or funder."
NO_LAUNCH = f"{LABEL}: couldn't check: no launch block."
QUICK = f"{LABEL}: couldn't check: skipped by --quick."
NO_LP = (f"{LABEL}: couldn't read every liquidity add and remove in the coin's pools, so linked wallets' liquidity "
         "moves may count as buys and sells.")
NO_LP_BUDGET = (f"{LABEL}: the liquidity events in the coin's pools weren't all read (time or call budget ran out), so "
                "linked wallets' liquidity moves may count as buys and sells.")
ADDRESS = re.compile(r"0x[0-9a-fA-F]{8,}")  # copied RPC errors are cut at 160 chars, which can cut an address


class TradeStats:
    """Per-wallet pool trades, fed one transfer at a time. rows: wallet -> [buys, bought raw, sells, sold raw,
    sells since recent_from_block, sold raw since then, last sell block]; first_receive: wallet -> block of its first
    non-zero incoming transfer of the coin. Within one tx, a wallet's send to a non-source that forwards it to a source
    is the wallet's sell (up to what it sent), not the intermediary's."""

    def __init__(self, sources, recent_from_block):
        self.sources = set(sources)
        self.recent_from_block = recent_from_block
        self.rows = {}
        self.first_receive = {}
        self.txs = {}  # wallet -> {tx: [block, buys, bought, sells, sold]}, to take liquidity moves back out
        self._tx = None
        self._sent = {}

    def _note(self, wallet, block, col, raw):
        if self._tx is not None:
            entry = self.txs.setdefault(wallet, {}).setdefault(self._tx, [block, 0, 0, 0, 0])
            entry[col] += 1
            entry[col + 1] += raw

    def rows_without(self, drop):
        """rows with each wallet's transactions in drop (wallet -> {tx: the entry to count instead, or None})."""
        rows = dict(self.rows)
        for wallet, txs in drop.items():
            kept = [txs[tx] if tx in txs else e for tx, e in self.txs.get(wallet, {}).items()]
            kept = [e for e in kept if e]
            sells = [e for e in kept if e[3]]
            recent = [e for e in sells if e[0] >= self.recent_from_block]
            rows[wallet] = [sum(e[1] for e in kept), sum(e[2] for e in kept), sum(e[3] for e in sells),
                            sum(e[4] for e in sells), sum(e[3] for e in recent), sum(e[4] for e in recent),
                            max((e[0] for e in sells), default=None)]
        return rows

    def _row(self, wallet):
        row = self.rows.get(wallet)
        if row is None:
            row = self.rows[wallet] = [0, 0, 0, 0, 0, 0, None]
        return row

    def _sell(self, wallet, block, raw):
        row = self._row(wallet)
        row[2] += 1
        row[3] += raw
        if block >= self.recent_from_block:
            row[4] += 1
            row[5] += raw
        row[6] = block if row[6] is None else max(row[6], block)
        self._note(wallet, block, 3, raw)

    def add(self, block, frm, to, raw, tx=None):
        if not raw:
            return
        self.first_receive.setdefault(to, block)
        if tx != self._tx:
            self._tx, self._sent = tx, {}
        if frm in self.sources and to not in self.sources:
            row = self._row(to)
            row[0] += 1
            row[1] += raw
            self._note(to, block, 1, raw)
        elif to in self.sources and frm not in self.sources:
            for sender in self._sent.get(frm, []):
                part = min(sender[1], raw)
                if part:
                    self._sell(sender[0], block, part)
                    sender[1] -= part
                    raw -= part
            if raw:
                self._sell(frm, block, raw)
        elif tx is not None and frm not in self.sources:
            self._sent.setdefault(to, []).append([frm, raw])

    @classmethod
    def from_logs(cls, logs, sources, recent_from_block):
        stats = cls(sources, recent_from_block)
        for log in logs:
            topics = log.get("topics") or []
            if len(topics) >= 3:
                stats.add(int(log["blockNumber"], 16), "0x" + topics[1][26:], "0x" + topics[2][26:],
                          int(log.get("data") or "0x0", 16), log.get("transactionHash"))
        return stats


def funded_recipients(sent, lo_ts, hi_ts, roots, min_value=MIN_NATIVE_RAW):
    """Recipient -> block of its first native send of min_value or more between lo_ts and hi_ts; roots excluded."""
    out = {}
    for row in sorted(sent, key=lambda row: row.get("block", 0)):
        to = row.get("to")
        if (to and to not in roots and to not in out and row.get("value", 0) >= min_value
                and lo_ts <= row.get("ts", 0) <= hi_ts):
            out[to] = row.get("block", 0)
    return out


def _lp_events(cc, logs):
    """(log, position key, liquidity delta or None for v2, the pool's summed liquidity units before it) in chain
    order. A v4 key is (manager and pool id, sender, ticks, salt); a v3 key is (pool, owner, ticks); a v2 key the pair."""
    units = collections.Counter()
    out = []
    for l in sorted(logs, key=lambda l: (int(l["blockNumber"], 16), int(l.get("logIndex") or "0x0", 16))):
        t, ws, pool = l["topics"], cc.words(l["data"]), l["address"].lower()
        if t[0] == cc.MODIFY_V4 and len(t) > 2 and len(ws) > 3:
            pool = (pool, t[1].lower())
            delta = cc.signed(ws[2], 256)
            key = (pool, t[2].lower(), cc.signed(ws[0], 256), cc.signed(ws[1], 256), ws[3])
        elif t[0] in (cc.MINT_V3, cc.MINT_RAMSES, cc.BURN_V3) and len(t) > 3 and len(ws) > 2:
            delta = {cc.MINT_V3: ws[1], cc.MINT_RAMSES: ws[2]}.get(t[0], -ws[0])  # a Ramses Mint has an index first
            key = (pool, t[1].lower(), t[2], t[3])
        elif t[0] in (cc.MINT_V2, cc.BURN_V2) and len(ws) > 1:
            delta, key = None, (pool,)
        else:
            continue
        out.append((l, key, delta, units[pool]))
        units[pool] += delta or 0
    return out


def _flows(cc, rc, pool, party=None):
    """token -> net raw amount the pool (or v4 manager) received in this receipt, from and to party only if given."""
    net = collections.Counter()
    for l in (rc or {}).get("logs") or []:
        t = l.get("topics") or []
        if len(t) == 3 and t[0] == cc.TRANSFER and l["address"].lower() != pool:
            frm, to, raw = "0x" + t[1][26:], "0x" + t[2][26:], int(l.get("data") or "0x0", 16)
            if party is None or party in (frm, to):
                net[l["address"].lower()] += raw * ((to == pool) - (frm == pool))
    return net


class _TooMany(Exception):
    pass


def lp_positions(cc, rpc, wallets, trades, coin, symbol, pools, manager, v4_ids, frm, to, launch_ts):
    """For each wallet with pool trades, its own liquidity positions: a v4 or v3 position NFT while it held it, a v3
    position it owns directly, or v2 pair tokens minted to or sent from it. Returns per wallet: txs (its pool
    transactions that moved its own liquidity -> what's left of them as a trade, or None), what its closed positions
    sold and bought (coin raw and units, quote by symbol), and its largest removal (a share of the pool's liquidity
    units; on v2 of its coin reserve), with the pool and the day since launch. Amounts come from the pool's Mint/Burn
    events (v2, v3: principal, no fees) or the receipt's transfers with the v4 manager (fees taken on a remove are
    in them). Other people's liquidity events in the same transaction (a hook, another LP) change nothing."""
    out = {"wallets": {}, "cant_check": [], "symbol": symbol}
    try:
        out["wallets"] = _lp_measure(cc, rpc, wallets, trades, coin.lower(), symbol, pools, manager, v4_ids, frm, to,
                                     launch_ts)
    except _TooMany:
        out["cant_check"].append(NO_LP)
    return out


def _owners(cc, logs):
    """(NFT contract, tokenId topic) -> [(wallet, first block, last block or None)] from ERC-721 Transfer logs."""
    held = collections.defaultdict(list)
    for l in sorted(logs, key=lambda l: (int(l["blockNumber"], 16), int(l.get("logIndex") or "0x0", 16))):
        t = l["topics"]
        if len(t) != 4:
            continue
        key, block = (l["address"].lower(), t[3]), int(l["blockNumber"], 16)
        frm, to = "0x" + t[1][26:], "0x" + t[2][26:]
        spans = held[key]
        if spans and spans[-1][0] == frm and spans[-1][2] is None:
            spans[-1][2] = block
        spans.append([to, block, None])
    return held


def _owner_at(held, contract, token, block):
    for wallet, start, end in held.get((contract, token), []):
        if start <= block and (end is None or block <= end):
            return wallet
    return None


def _lp_measure(cc, rpc, wallets, trades, coin, symbol, pools, manager, v4_ids, frm, to, launch_ts):
    mine = {w: trades.txs[w] for w in wallets if trades.txs.get(w)}
    if not mine:
        return {}

    def read(flt):
        got, complete = rpc.logs(flt, frm, to, cap=LP_LOG_CAP)
        if not complete:
            raise _TooMany()
        return got

    pairs = sorted(p for p in pools if len(p) == 42)
    logs = []
    if pairs:
        logs += read({"address": pairs, "topics": [[cc.MINT_V2, cc.BURN_V2, cc.MINT_V3, cc.MINT_RAMSES, cc.BURN_V3]]})
    if manager and v4_ids:
        logs += read({"address": manager, "topics": [cc.MODIFY_V4, sorted(v4_ids)]})
    events = _lp_events(cc, logs)
    if not events:
        return {}
    by_tx = collections.defaultdict(list)
    for e in events:
        by_tx[e[0]["transactionHash"]].append(e)
    word = {w: "0x" + "0" * 24 + w[2:] for w in mine}
    v4_senders = {"0x" + e[1][1][26:] for e in events if len(e[1]) == 5}
    v3_owners = {"0x" + e[1][1][26:] for e in events if len(e[1]) == 4}
    holders = sorted((set(pairs) | v4_senders | v3_owners) - set(mine))
    moves = []
    if holders:
        moves = (read({"address": holders, "topics": [cc.TRANSFER, None, sorted(word.values())]})
                 + read({"address": holders, "topics": [cc.TRANSFER, sorted(word.values())]}))
    held = _owners(cc, moves)
    v2_txs = collections.defaultdict(lambda: collections.defaultdict(set))  # wallet -> tx -> pairs
    for l in moves:
        t = l["topics"]
        if len(t) == 3 and l["address"].lower() in pairs:
            for w in {"0x" + t[1][26:], "0x" + t[2][26:]} & set(mine):
                v2_txs[w][l["transactionHash"]].add(l["address"].lower())
    v3_txs = collections.defaultdict(lambda: collections.defaultdict(set))  # wallet -> tx -> position managers
    nft_v3 = sorted({k for k in held if k[0] in v3_owners})
    if nft_v3:
        for l in read({"address": sorted({m for m, _ in nft_v3}),
                       "topics": [[cc.INCREASE_V3, cc.DECREASE_V3, cc.COLLECT_NFT], sorted({i for _, i in nft_v3})]}):
            w = _owner_at(held, l["address"].lower(), l["topics"][1], int(l["blockNumber"], 16))
            if w in mine:
                v3_txs[w][l["transactionHash"]].add("0x" + "0" * 24 + l["address"].lower()[2:])

    def owns(w, e):
        l, k = e[0], e[1]
        block, tx = int(l["blockNumber"], 16), l["transactionHash"]
        if len(k) == 5:
            return k[1] == word[w] or _owner_at(held, "0x" + k[1][26:], "0x" + format(k[4], "064x"), block) == w
        if len(k) == 4:
            return k[1] == word[w] or k[1] in v3_txs[w].get(tx, ())
        return k[0] in v2_txs[w].get(tx, ())

    own = {}
    for w in mine:
        evs = [e for e in events if owns(w, e)]
        if evs or v3_txs[w]:
            own[w] = evs
    need = set()
    for w, evs in own.items():
        for l, k, delta, _before in evs:
            tx = l["transactionHash"]
            if (len(k) == 5 and delta) or len(k) == 1 or (len(k) == 4 and tx in mine[w]):
                need.add(tx)
        need |= set(v3_txs[w]) & set(mine[w])
    hashes = sorted(need)
    receipts = dict(zip(hashes, rpc.batch([("eth_getTransactionReceipt", [h]) for h in hashes]))) if hashes else {}
    pair_pools = sorted({e[1][0] for evs in own.values() for e in evs if len(e[1]) != 5})
    got = rpc.batch([("eth_call", [{"to": p, "data": sel}, "latest"]) for p in pair_pools
                     for sel in ("0x0dfe1681", "0xd21220a7")]) if pair_pools else []
    tokens = {p: ("0x" + got[2 * i][-40:], "0x" + got[2 * i + 1][-40:]) for i, p in enumerate(pair_pools)}

    def coin_of(pool, a0, a1):
        return a0 if tokens[pool][0] == coin else a1

    ids = {i.lower() for i in v4_ids}
    swaps = {h: [l for l in (rc or {}).get("logs") or [] if len(l.get("topics") or []) > 1
                 and l["topics"][0] == cc.SWAP_V4 and l["topics"][1].lower() in ids
                 and l["address"].lower() == (manager or "").lower()] for h, rc in receipts.items()}
    currencies = {}
    if any(swaps.values()):
        for l in read({"address": manager, "topics": [cc.INITIALIZE_V4, sorted(ids)]}):
            currencies[l["topics"][1].lower()] = ("0x" + l["topics"][2][26:], "0x" + l["topics"][3][26:])

    def swapped(tx, w):
        """token -> what w got (+) or paid (-) in this transaction's v4 swaps on the coin's pools: only in a
        transaction w sent, and no more coin than w itself moved with the pools there, the same way."""
        got = collections.Counter()
        if ((receipts.get(tx) or {}).get("from") or "").lower() != w:
            return got
        for l in swaps.get(tx, ()):
            pair = currencies.get(l["topics"][1].lower())
            if pair:
                ws = cc.words(l["data"])
                got[pair[0]] += cc.signed(ws[0], 256)
                got[pair[1]] += cc.signed(ws[1], 256)
        entry = mine[w].get(tx)
        own, d = (entry[2] - entry[4] if entry else 0), got.get(coin, 0)
        if d * own <= 0:
            return collections.Counter()
        cap = min(abs(own), abs(d))
        return collections.Counter({t: raw * cap // abs(d) if raw >= 0 else -(-raw * cap // abs(d))
                                    for t, raw in got.items()})

    found = {}
    for w, evs in own.items():
        txs = {}
        per_tx = collections.defaultdict(list)
        for e in evs:
            per_tx[e[0]["transactionHash"]].append(e)
        for tx in (set(per_tx) | set(v3_txs[w])) & set(mine[w]):
            own_v4 = [e for e in per_tx.get(tx, ()) if len(e[1]) == 5]
            if own_v4:
                block, _buys, bought, _sells, sold = mine[w][tx]
                if any(e[2] for e in own_v4):  # the swap legs are the transaction's v4 Swap events
                    rest = -swapped(tx, w).get(coin, 0)
                else:  # a fee collect: what it got is fees, not a buy; what it sent beyond them is a sell
                    rest = max(sold - bought, 0)
                txs[tx] = [block, 0, 0, 1, rest] if rest > 0 else [block, 1, -rest, 0, 0] if rest < 0 else None
                continue
            lp_in = lp_out = 0
            for l, k, _delta, _before in per_tx.get(tx, ()):
                ws, kind = cc.words(l["data"]), l["topics"][0]
                if kind in (cc.MINT_V2, cc.MINT_V3, cc.MINT_RAMSES):
                    lp_in += coin_of(k[0], *(ws[-2:] if kind != cc.MINT_V2 else ws[:2]))
                elif kind == cc.BURN_V2:
                    lp_out += coin_of(k[0], *ws[:2])
            v3_mine = {e[1][1] for e in per_tx.get(tx, ()) if len(e[1]) == 4} | v3_txs[w].get(tx, set())
            for l in (receipts.get(tx) or {}).get("logs") or []:
                t = l.get("topics") or []
                if len(t) > 1 and t[0] == cc.COLLECT_V3 and t[1] in v3_mine and l["address"].lower() in tokens:
                    lp_out += coin_of(l["address"].lower(), *cc.words(l["data"])[1:3])
            block, _buys, bought, _sells, sold = mine[w][tx]
            rest = (sold - lp_in) - (bought - lp_out)  # what the wallet swapped in the same transaction
            txs[tx] = [block, 0, 0, 1, rest] if rest > 0 else [block, 1, -rest, 0, 0] if rest < 0 else None
        pos, alias, removals = {}, {}, []

        def position(key):
            while key in alias:
                key = alias[key]
            return key, pos.setdefault(key, {"liq": 0, "add": False, "in": collections.Counter(),
                                             "out": collections.Counter()})

        for tx in sorted(per_tx, key=lambda h: int(per_tx[h][0][0]["blockNumber"], 16)):
            rc, moved = receipts.get(tx), [e for e in per_tx[tx] if e[2] is None or e[2]]
            v4 = [e for e in moved if len(e[1]) == 5]
            if v4:
                key, p = position(v4[0][1])
                for e in v4[1:]:  # one transaction moving several positions: they are measured as one
                    other, q = position(e[1])
                    if other != key:
                        alias[other] = key
                        p["liq"] += q["liq"]
                        p["add"] = p["add"] or q["add"]
                        p["in"].update(q["in"])
                        p["out"].update(q["out"])
                        del pos[other]
                flows = _flows(cc, rc, v4[0][0]["address"].lower(), w)
                for token, raw in swapped(tx, w).items():  # a swap's legs in the same transaction aren't the position's
                    if token != "0x" + "0" * 40:
                        flows[token] += raw
                flows = {t: raw for t, raw in flows.items() if raw}
                for token, raw in flows.items():
                    p["in" if raw > 0 else "out"][token] += abs(raw)
                quote = next((t for t in flows if t != coin), None)
                for l, _k, delta, before in v4:
                    p["liq"] += delta
                    p["add"] = p["add"] or delta > 0
                    if delta < 0 and before > 0:
                        removals.append((-delta / before, int(l["blockNumber"], 16), quote, "units"))
            for l, k, delta, before in moved:
                if len(k) == 5:
                    continue
                pool = k[0]
                ws = cc.words(l["data"])
                kind = l["topics"][0]
                a0, a1 = ws[-2:] if kind in (cc.MINT_V3, cc.MINT_RAMSES, cc.BURN_V3) else ws[:2]
                t0, t1 = tokens[pool]
                side = "in" if kind in (cc.MINT_V2, cc.MINT_V3, cc.MINT_RAMSES) else "out"
                _key, p = position(k)
                p[side][t0] += a0
                p[side][t1] += a1
                quote = t1 if t0 == coin else t0
                coin_moved = a0 if t0 == coin else a1
                if delta is not None:
                    p["liq"] += delta
                    p["add"] = p["add"] or delta > 0
                    if delta < 0 and before > 0:
                        removals.append((-delta / before, int(l["blockNumber"], 16), quote, "units"))
                    continue
                for x in (rc or {}).get("logs") or []:  # the wallet's pair tokens: minted to it, less sent to be burned
                    t = x.get("topics") or []
                    if len(t) == 3 and t[0] == cc.TRANSFER and x["address"].lower() == pool:
                        frm, to, raw = "0x" + t[1][26:], "0x" + t[2][26:], int(x.get("data") or "0x0", 16)
                        if frm == ZERO and to == w:
                            p["liq"] += raw
                        elif frm == w and to in (pool, ZERO):
                            p["liq"] -= raw
                p["add"] = p["add"] or side == "in"
                sync = [cc.words(x["data"]) for x in (rc or {}).get("logs") or []
                        if x.get("address", "").lower() == pool and (x.get("topics") or [None])[0] == cc.POOL_TRADE[0]]
                if side == "out" and sync and coin_moved:
                    left = sync[-1][0 if t0 == coin else 1]
                    removals.append((coin_moved / (left + coin_moved), int(l["blockNumber"], 16), quote, "reserve"))
        sold = bought = count = 0
        sold_quote, bought_quote = collections.Counter(), collections.Counter()
        for p in pos.values():
            if not p["add"] or p["liq"] > 0:
                continue
            coin_in, coin_out = p["in"].pop(coin, 0), p["out"].pop(coin, 0)
            quotes = set(p["out"]) | set(p["in"])
            if coin_in - coin_out > coin_in // LP_SAME_COIN:  # removes round down by a few raw units
                sold += coin_in - coin_out
                count += 1
                for token in quotes:
                    if p["out"][token] > p["in"][token]:
                        sold_quote[token] += p["out"][token] - p["in"][token]
            elif (coin_out - coin_in > coin_in // LP_SAME_COIN
                  and any(p["in"][t] > p["out"][t] for t in quotes)):
                bought += coin_out - coin_in
                for token in quotes:
                    if p["in"][token] > p["out"][token]:
                        bought_quote[token] += p["in"][token] - p["out"][token]
        found[w] = {"txs": txs, "sold": sold, "bought": bought, "positions_sold": count, "sold_quote": sold_quote,
                    "bought_quote": bought_quote, "removed": max(removals) if removals else None}
    if not found:
        return {}
    names = sorted({coin} | {t for x in found.values() for t in set(x["sold_quote"]) | set(x["bought_quote"])}
                   | {x["removed"][2] for x in found.values() if x["removed"] and x["removed"][2]})
    meta = rpc.batch([("eth_call", [{"to": t, "data": sel}, "latest"]) for t in names
                      for sel in ("0x313ce567", "0x95d89b41")])
    unit = {t: 10 ** int(meta[2 * i], 16) for i, t in enumerate(names)}
    sym = {t: cc.decode_string(meta[2 * i + 1]) for i, t in enumerate(names)}
    sym[coin] = symbol
    best = [x["removed"] for x in found.values() if x["removed"]]
    stamps = rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for _s, b, _q, _o in best]) if best else []
    ts = {b: _block_ts(row) for (_s, b, _q, _o), row in zip(best, stamps)}
    for x in found.values():
        x["sold_coin"] = x["sold"] / unit[coin]
        x["bought_coin"] = x["bought"] / unit[coin]
        x["sold_quote"] = {sym[t]: raw / unit[t] for t, raw in x["sold_quote"].items()}
        x["bought_quote"] = {sym[t]: raw / unit[t] for t, raw in x["bought_quote"].items()}
        if x["removed"]:
            share, block, quote, of = x["removed"]
            day = None if ts.get(block) is None else round((ts[block] - launch_ts) / 86400, 1)
            x["removed"] = {"share": round(share, 6), "pool": f"{symbol}/{sym[quote]}" if quote else f"a {symbol} pool",
                            "day": day}
            if of == "reserve":
                x["removed"]["of"] = "coin reserve"
    return found


def _parked(shares):
    shares = sorted(s for s in shares if MIN_HOLD_SHARE < s < PARK_CEILING)
    best, j = None, 0
    for i, low in enumerate(shares):
        j = max(j, i)
        while j + 1 < len(shares) and shares[j + 1] - low <= PARK_BAND + 1e-12:
            j += 1
        count = j - i + 1
        if count >= PARK_MIN_WALLETS and (best is None or count > best["count"]):
            best = {"count": count, "low": low, "high": shares[j]}
    return best


def _amount(value):
    return f"{value:,.0f}" if value >= 1000 else f"{value:.4g}"


def assess(funded, trades, balances, supply, early_buyers, lp=None):
    """The linked cluster among the funded plain wallets (wallet -> block it was first paid), with its trade and
    holding totals, and whether it fires. Only wallets that bought from a pool or at launch count toward the
    held share; coin a wallet only got directly and holds (a team allocation) is held_direct, context only.
    lp is lp_positions' result: those wallets' liquidity transactions leave their trades and their positions'
    measured sales and buys count toward the net take."""
    by_wallet = (lp or {}).get("wallets") or {}
    rows = trades.rows if trades is not None else {}
    if by_wallet and trades is not None:
        rows = trades.rows_without({w: x["txs"] for w, x in by_wallet.items()})
    first = trades.first_receive if trades is not None else {}
    empty = [0, 0, 0, 0, 0, 0, None]
    no_lp = {"sold": 0, "bought": 0}
    touched = [w for w in funded
               if w in early_buyers or balances.get(w, 0) > MIN_HOLD_SHARE * supply or rows.get(w, empty)[2] > 0
               or by_wallet.get(w, no_lp)["sold"] > 0]
    linked = [w for w in touched if first.get(w) is None or funded[w] <= first[w]]
    stats = {w: rows.get(w, empty) for w in linked}
    lps = {w: by_wallet.get(w, no_lp) for w in linked}
    held = {w: max(balances.get(w, 0), 0) for w in linked}
    market = {w for w in linked if w in early_buyers or stats[w][0] or lps[w]["bought"]}
    recent = [w for w in linked if stats[w][4]]
    coin = (lp or {}).get("symbol") or "coin"
    sold_coin = bought_coin = 0.0
    sold_for, bought_with = collections.Counter(), collections.Counter()
    for x in lps.values():
        sold_coin += x.get("sold_coin", 0)
        bought_coin += x.get("bought_coin", 0)
        sold_for.update(x.get("sold_quote") or {})
        bought_with.update(x.get("bought_quote") or {})
    removals = [x["removed"] for x in lps.values() if x.get("removed")]
    lp_sold = sum(x["sold"] for x in lps.values())
    lp_bought = sum(x["bought"] for x in lps.values())

    def quotes(amounts):
        return (" and ".join(f"{_amount(v)} {sym}" for sym, v in sorted(amounts.items()) if v > 0)
                or "the pool's other coin, not measured")

    label = f"{_amount(sold_coin)} {coin} out for {quotes(sold_for)}" if lp_sold else None
    bought_label = f"{quotes(bought_with)} in for {_amount(bought_coin)} {coin}" if lp_bought else None
    found = {
        "wallets": len(linked),
        "market_wallets": len(market),
        "paid_after": len(touched) - len(linked),
        "net": sum(max(stats[w][1] + lps[w]["bought"] - stats[w][3] - lps[w]["sold"], 0) for w in linked) / supply,
        "bought": sum(s[1] for s in stats.values()) / supply,
        "buys": sum(s[0] for s in stats.values()),
        "sellers": sum(1 for s in stats.values() if s[2]),
        "sold": sum(s[3] for s in stats.values()) / supply,
        "sells": sum(s[2] for s in stats.values()),
        "one_way": sum(1 for s in stats.values() if s[0] <= ONE_WAY_MAX_BUYS and s[2] >= ONE_WAY_MIN_SELLS),
        "held": sum(held[w] for w in market) / supply,
        "held_direct": sum(held[w] for w in linked if w not in market) / supply,
        "holding": sum(1 for w in market if held[w] > MIN_HOLD_SHARE * supply),
        "holding_direct": sum(1 for w in linked if w not in market and held[w] > 0),
        "parked": _parked([held[w] / supply for w in market]),
        "recent": {"sellers": len(recent), "sold": sum(stats[w][5] for w in recent) / supply,
                   "sells": sum(stats[w][4] for w in recent),
                   "last_block": max((s[6] for s in stats.values() if s[6] is not None), default=None)},
        "lp_sold": lp_sold / supply,
        "lp_sold_for": label,
        "lp_positions_sold": sum(x.get("positions_sold", 0) for x in lps.values()),
        "lp_bought": lp_bought / supply,
        "lp_bought_for": bought_label,
        "lp_removed": max(removals, key=lambda x: x["share"]) if removals else None,
        "linked_wallets": sorted(linked),
    }
    found["fires"] = found["market_wallets"] >= MIN_WALLETS and max(found["net"], found["held"]) >= MIN_SHARE
    return found


def _age(seconds):
    if seconds < 3600:
        return f"{max(int(seconds // 60), 1)} min"
    if seconds < 3 * 86400:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} days"


def _count(n, noun):
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def _pct(value, places):
    if 0 < value < 0.5 * 10 ** -(places + 2):
        return f"under {10 ** -places:g}%"
    return f"{value:.{places}%}"


def flag_text(found, last_sell_age_s=None, sell_span_s=None, paid_by="the creator or its funder"):
    """Measured facts only, and one soft judgment at the end. A selling clause appears only when they sold."""
    parts = [f"{LABEL}: {_count(found['market_wallets'], 'linked wallet')} (paid by {paid_by} before they "
             "first got the coin)"]
    if found["net"] >= MIN_SHARE:
        parts.append(f" took {_pct(found['net'], 1)} of supply "
                     f"{'net of their sells' if found['sells'] else 'from the pools'}")
    if found["sells"]:
        joint = " and" if found["net"] >= MIN_SHARE else ""
        within = f" within {_age(sell_span_s)} of launch" if sell_span_s is not None else ""
        sold = (f"{_pct(found['sold'] / found['bought'], 0)} of their take"
                if 0 < found["bought"] and found["sold"] <= found["bought"] else f"{_pct(found['sold'], 1)} of supply")
        parts.append(f"{joint} sold {sold}{within}; they hold {_pct(found['held'], 1)} now")
    elif found["net"] >= MIN_SHARE:
        parts.append(f"; they hold {_pct(found['held'], 1)} now")
    else:
        parts.append(f" hold {_pct(found['held'], 1)} of supply now")
    if found.get("lp_sold", 0) > 0:
        parts.append(f"; they sold {_pct(found['lp_sold'], 1)} of supply through liquidity positions "
                     f"({found['lp_sold_for']})")
    if found.get("lp_bought", 0) > 0:
        parts.append(f"; they bought {_pct(found['lp_bought'], 1)} of supply through liquidity positions "
                     f"({found['lp_bought_for']})")
    if found.get("lp_removed"):
        x = found["lp_removed"]
        day = f" on day {x['day']:.1f}" if x["day"] is not None else ""
        of = ("as a share of the pool's coin reserve" if x.get("of") == "coin reserve"
              else "in liquidity units, not dollars")
        parts.append(f"; they removed {x['share']:.1%} of pool liquidity in one withdrawal ({x['pool']}{day}, counted "
                     f"{of})")
    if found.get("parked"):
        p = found["parked"]
        parts.append(f"; {p['count']} of them are parked at {p['low']:.2%}-{p['high']:.2%} each, just under 1%")
    if found.get("held_direct", 0) > 0:
        n = found["holding_direct"]
        parts.append(f"; {_count(n, 'more linked wallet')} hold{'s' if n == 1 else ''} {_pct(found['held_direct'], 1)} "
                     f"{'it' if n == 1 else 'they'} got directly")
    recent = found["recent"]
    if found["sells"]:
        parts.append(f". Last 24 h: {_count(recent['sellers'], 'wallet')} sold {_pct(recent['sold'], 2)} of supply "
                     f"over {_count(recent['sells'], 'sell')}" if recent["sells"] else ". No sells in the last 24 h")
        if last_sell_age_s is not None:
            parts.append(f"; last sell {_age(last_sell_age_s)} ago")
    crowd = "many" if found["market_wallets"] >= 10 else "several"
    parts.append(f". This looks like one operator spreading supply over {crowd} wallets.")
    return "".join(parts)


def _int(value):
    return int(value, 16) if isinstance(value, str) else int(value or 0)


def _nonce(value):
    return None if value is None else _int(value)


def _block_ts(row):
    value = row.get("timestamp") if isinstance(row, dict) else None
    if value is None:
        return None
    try:
        return _int(value)
    except (TypeError, ValueError):
        return None


def _is_person(code):
    return code is not None and (code in ("", "0x", "0x0") or code.lower().startswith("0xef0100"))


def add_evm_cluster_selling(cc, rpc, r, head, supply_raw, balances, trades, clock=time.monotonic):
    """Trace, assess and (when it fires) add the flag to r["extra_flags"]. Returns r["cluster_selling"]; every failure
    is a cant_check line."""
    started = clock()
    result = {"funded": 0, "fires": False, "calls": 0, "seconds": 0.0, "capped": False, "notes": [],
              "cant_check": []}
    r["cluster_selling"] = result
    launch = r.get("launch") or {}
    creator = (r.get("creator") or "").lower()
    if balances is None or trades is None or not supply_raw:
        result["cant_check"].append(NO_REPLAY)
        return result
    if not creator:
        result["cant_check"].append(NO_ROOT)
        return result
    if launch.get("ts") is None or launch.get("block") is None:
        result["cant_check"].append(NO_LAUNCH)
        return result
    budget = creator_network.BudgetRpc(rpc, started + TRACE_SECONDS, TRACE_CALL_CAP, result, clock)
    funder = ((r.get("creator_funding") or {}).get("funder") or "").lower()
    chain = r.get("chain")
    skip = set(cc.KNOWN_INFRA.get(chain, {})) | creator_network._router_addresses(cc, chain)
    roots = [w for w in (funder, creator) if w.startswith("0x") and w not in skip]
    if not funder.startswith("0x"):
        result["notes"].append(f"{LABEL}: the creator's funder is unknown, so only the creator was traced.")
    t0, t0_ts = launch["block"], launch["ts"]
    bt = launch.get("block_time_s") or 1.0
    lo_ts, hi_ts = t0_ts - WINDOW_BEFORE_S, t0_ts + WINDOW_AFTER_S
    since = max(int(t0 - BLOCK_MARGIN * WINDOW_BEFORE_S / bt), 0)
    until = min(int(t0 + BLOCK_MARGIN * WINDOW_AFTER_S / bt), head)
    history = {"calls": 0, "capped": False, "cant_check": []}
    try:
        answers = budget.batch([q for w in roots for q in (("eth_getTransactionCount", [w, "latest"]),
                                                            ("eth_getCode", [w, "latest"]))])
        sent = []
        traced = 0
        for i, wallet in enumerate(roots):
            nonce, code = _nonce(answers[2 * i]), answers[2 * i + 1]
            who = "funder" if wallet == funder else "creator"
            if code is not None and not _is_person(code):
                continue
            if code is None or nonce is None:
                what = "code" if code is None else "transaction count"
                result["cant_check"].append(f"{LABEL}: couldn't read the {who}'s {what}, so its sends weren't traced.")
                continue
            if nonce > MAX_ROOT_NONCE:
                result["notes"].append(f"{LABEL}: the {who} has sent {nonce:,} transactions (over {MAX_ROOT_NONCE}), "
                                      "so its sends weren't traced.")
                continue
            sent += wallet_history.evm_sent_transactions(
                budget, wallet, head=head, deadline=budget.deadline, state=history, cap=MAX_ROOT_NONCE,
                clock=clock, since_block=since, until_block=until,
            )
            traced += 1
        if not traced:
            result["cant_check"].append(NO_ROOT)
        funded = {w: block for w, block in funded_recipients(sent, lo_ts, hi_ts, set(roots) | {creator}).items()
                  if w not in skip and w != r.get("address")}
        order = list(funded)
        kinds = {}
        size = max(getattr(rpc, "batch_size", 20), 1)
        for offset in range(0, len(order), size):
            part = order[offset:offset + size]
            got = budget.batch([q for w in part for q in (("eth_getTransactionCount", [w, "latest"]),
                                                          ("eth_getCode", [w, "latest"]))])
            for i, wallet in enumerate(part):
                kinds[wallet] = (_nonce(got[2 * i]), got[2 * i + 1])
        unknown = {w for w in funded if None in kinds[w]}
        people = {w: b for w, b in funded.items()
                  if w not in unknown and _is_person(kinds[w][1]) and kinds[w][0] < cc.EXCHANGE_NONCE}
        if unknown:
            result["cant_check"].append(f"{LABEL}: couldn't read {_count(len(unknown), 'paid wallet')}, so "
                                        f"{'it was' if len(unknown) == 1 else 'they were'} skipped.")
        result["funded"] = len(people)
        market = r.get("market") or {}
        early = set(launch.get("early_buyer_wallets") or [])
        # only wallets that are linked counting LP adds as sells can be linked once they aren't; on its own budget, so
        # running out never reads as a cut-short send history
        linked = assess(people, trades, balances, supply_raw, early)["linked_wallets"]
        lp_state = {"calls": 0, "capped": False}
        lp_budget = creator_network.BudgetRpc(rpc, clock() + LP_SECONDS, LP_CALL_CAP, lp_state, clock)
        try:
            lp = lp_positions(cc, lp_budget, linked, trades, r.get("address") or "", r.get("symbol") or "coin",
                              set(market.get("pairs") or []), cc.V4_POOL_MANAGERS.get(chain),
                              {p.lower() for p in market.get("pairs_any") or [] if len(p) == 66}, t0, head, t0_ts)
        # the cluster is still measured without them; its liquidity moves then count as trades, and the line says so
        except TimeoutError:
            lp = {"cant_check": [NO_LP_BUDGET]}
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, IndexError):
            lp = {"cant_check": [NO_LP]}
        result["lp_calls"] = lp_state["calls"]
        result["cant_check"] += lp["cant_check"]
        found = assess(people, trades, balances, supply_raw, early, lp)
        result.update(found)
        if found["paid_after"]:
            result["notes"].append(f"{LABEL}: {_count(found['paid_after'], 'more wallet')} got the coin before the "
                                   "creator's side paid them (a giveaway, KOL payment or wage looks like this), so "
                                   "they aren't counted.")
        if found["fires"]:
            age = span = None
            last = found["recent"]["last_block"]
            if last is not None:
                try:
                    head_row, last_row = budget.batch([("eth_getBlockByNumber", [hex(head), False]),
                                                       ("eth_getBlockByNumber", [hex(last), False])])
                except (RuntimeError, TimeoutError, OSError, ValueError, KeyError, TypeError, IndexError):
                    head_row = last_row = None
                last_ts, head_ts = _block_ts(last_row), _block_ts(head_row)
                if last_ts is not None:
                    span = max(last_ts - t0_ts, 0)
                    if head_ts is not None:
                        age = max(head_ts - last_ts, 0)
            r.setdefault("extra_flags", []).append(flag_text(found, age, span))
    except (RuntimeError, TimeoutError, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        reason = "time or call budget ran out" if isinstance(error, TimeoutError) else type(error).__name__
        result["cant_check"].append(f"{LABEL}: couldn't finish the creator/funder trace ({reason}).")
    finally:
        for line in history["cant_check"]:
            line = ADDRESS.sub("a wallet", line).replace("creator-network deadline reached", "time ran out")
            line = f"{LABEL}: {line}"
            if line not in result["cant_check"]:
                result["cant_check"].append(line)
        if history["capped"]:
            result["capped"] = True
            note = f"{LABEL}: the creator/funder send history was cut short, so the linked count is a floor."
            if note not in result["cant_check"]:
                result["cant_check"].append(note)
        result["seconds"] = round(max(clock() - started, 0.0), 3)
    return result
