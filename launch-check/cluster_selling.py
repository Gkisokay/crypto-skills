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
"""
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
BLOCK_MARGIN = 1.5  # block-time drift allowance when turning the time window into blocks; rows are filtered by time
LABEL = "Creator-linked wallets"
NO_REPLAY = f"{LABEL}: couldn't check: the transfer history was too long to replay."
NO_ROOT = f"{LABEL}: couldn't check: no traceable creator or funder."
NO_LAUNCH = f"{LABEL}: couldn't check: no launch block."
QUICK = f"{LABEL}: couldn't check: skipped by --quick."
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
        self._tx = None
        self._sent = {}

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


def assess(funded, trades, balances, supply, early_buyers):
    """The linked cluster among the funded plain wallets (wallet -> block it was first paid), with its trade and
    holding totals, and whether it fires. Only wallets that bought from a pool or at launch count toward the
    held share; coin a wallet only got directly and holds (a team allocation) is held_direct, context only."""
    rows = trades.rows if trades is not None else {}
    first = trades.first_receive if trades is not None else {}
    empty = [0, 0, 0, 0, 0, 0, None]
    touched = [w for w in funded
               if w in early_buyers or balances.get(w, 0) > MIN_HOLD_SHARE * supply or rows.get(w, empty)[2] > 0]
    linked = [w for w in touched if first.get(w) is None or funded[w] <= first[w]]
    stats = {w: rows.get(w, empty) for w in linked}
    held = {w: max(balances.get(w, 0), 0) for w in linked}
    market = {w for w in linked if w in early_buyers or stats[w][0]}
    recent = [w for w in linked if stats[w][4]]
    found = {
        "wallets": len(linked),
        "market_wallets": len(market),
        "paid_after": len(touched) - len(linked),
        "net": sum(max(s[1] - s[3], 0) for s in stats.values()) / supply,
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
        found = assess(people, trades, balances, supply_raw, set(launch.get("early_buyer_wallets") or []))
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
