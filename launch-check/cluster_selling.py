"""CREATOR_CLUSTER_SELLING: wallets the creator or its funder paid around launch that bought, hold or sold the coin.

A launch can spread its supply over many wallets that each stay small: a funder pays a crowd of fresh wallets a little
gas, they buy, then sell into the pool a bit at a time, each parked just under 1% so none shows on a holder list. The
backward funder check (who paid each early buyer) misses wallets funded long before or that bought later; this trace
goes forward from the payers instead.

Trace: the creator and its funder (each a plain wallet with at most MAX_ROOT_NONCE sent transactions; a busier one or
known infrastructure is never traced) and the plain-wallet recipients of their native-coin sends of MIN_NATIVE_RAW or
more between WINDOW_BEFORE_S before the mint and WINDOW_AFTER_S after it. A recipient is linked when it was a launch
buyer, holds more than MIN_HOLD_SHARE of supply now (from the full transfer replay, not a top-holder cut) or sold into a
pool. With at least MIN_WALLETS linked wallets that bought MIN_SHARE of supply between them (counting re-buys) or hold
MIN_SHARE now, it fires.
"""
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


class TradeStats:
    """Per-wallet pool trades, fed one transfer at a time. rows: wallet -> [buys, bought raw, sells, sold raw,
    sells since recent_from_block, sold raw since then, last sell block]."""

    def __init__(self, sources, recent_from_block):
        self.sources = set(sources)
        self.recent_from_block = recent_from_block
        self.rows = {}

    def _row(self, wallet):
        row = self.rows.get(wallet)
        if row is None:
            row = self.rows[wallet] = [0, 0, 0, 0, 0, 0, None]
        return row

    def add(self, block, frm, to, raw):
        if frm in self.sources and to not in self.sources:
            row = self._row(to)
            row[0] += 1
            row[1] += raw
        elif to in self.sources and frm not in self.sources:
            row = self._row(frm)
            row[2] += 1
            row[3] += raw
            if block >= self.recent_from_block:
                row[4] += 1
                row[5] += raw
            row[6] = block if row[6] is None else max(row[6], block)

    @classmethod
    def from_logs(cls, logs, sources, recent_from_block):
        stats = cls(sources, recent_from_block)
        for log in logs:
            topics = log.get("topics") or []
            if len(topics) >= 3:
                stats.add(int(log["blockNumber"], 16), "0x" + topics[1][26:], "0x" + topics[2][26:],
                          int(log.get("data") or "0x0", 16))
        return stats


def funded_recipients(sent, lo_ts, hi_ts, roots):
    """Recipients, in order, of native sends of MIN_NATIVE_RAW or more between lo_ts and hi_ts; roots excluded."""
    out = []
    for row in sent:
        to = row.get("to")
        if (to and to not in roots and to not in out and row.get("value", 0) >= MIN_NATIVE_RAW
                and lo_ts <= row.get("ts", 0) <= hi_ts):
            out.append(to)
    return out


def _parked(shares):
    shares = sorted(s for s in shares if 0 < s < PARK_CEILING)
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
    """The linked cluster among the funded plain wallets, with its trade and holding totals, and whether it fires."""
    rows = trades.rows if trades is not None else {}
    empty = [0, 0, 0, 0, 0, 0, None]
    linked = [w for w in funded
              if w in early_buyers or balances.get(w, 0) > MIN_HOLD_SHARE * supply or rows.get(w, empty)[2] > 0]
    stats = {w: rows.get(w, empty) for w in linked}
    held = {w: max(balances.get(w, 0), 0) for w in linked}
    recent = [w for w in linked if stats[w][4]]
    found = {
        "wallets": len(linked),
        "bought": sum(s[1] for s in stats.values()) / supply,
        "buys": sum(s[0] for s in stats.values()),
        "sellers": sum(1 for s in stats.values() if s[2]),
        "sold": sum(s[3] for s in stats.values()) / supply,
        "sells": sum(s[2] for s in stats.values()),
        "one_way": sum(1 for s in stats.values() if s[0] <= ONE_WAY_MAX_BUYS and s[2] >= ONE_WAY_MIN_SELLS),
        "held": sum(held.values()) / supply,
        "holding": sum(1 for v in held.values() if v > MIN_HOLD_SHARE * supply),
        "parked": _parked([v / supply for v in held.values()]),
        "recent": {"sellers": len(recent), "sold": sum(stats[w][5] for w in recent) / supply,
                   "sells": sum(stats[w][4] for w in recent),
                   "last_block": max((s[6] for s in stats.values() if s[6] is not None), default=None)},
        "linked_wallets": sorted(linked),
    }
    found["fires"] = found["wallets"] >= MIN_WALLETS and max(found["bought"], found["held"]) >= MIN_SHARE
    return found


def _age(seconds):
    if seconds < 3600:
        return f"{max(int(seconds // 60), 1)} min"
    if seconds < 3 * 86400:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} days"


def _count(n, noun):
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def flag_text(found, last_sell_age_s=None):
    parts = [f"{LABEL}: {found['wallets']} wallets paid by the creator or its funder around launch bought "
             f"{found['bought']:.1%} of supply between them (counting re-buys)"]
    if found["sells"]:
        one_way = (f", {found['one_way']} one-way sellers ({ONE_WAY_MAX_BUYS} buys or fewer, "
                   f"{ONE_WAY_MIN_SELLS}+ sells)" if found["one_way"] else "")
        parts.append(f" and sold {found['sold']:.1%} into the pools over {found['sells']:,} sells{one_way}")
    parts.append(f"; they hold {found['held']:.1%} now")
    if found.get("parked"):
        p = found["parked"]
        parts.append(f", {p['count']} of them parked at {p['low']:.2%}-{p['high']:.2%} each, just under 1%")
    recent = found["recent"]
    if found["sells"]:
        parts.append(f". Last 24 h: {_count(recent['sellers'], 'wallet')} sold {recent['sold']:.2%} over "
                     f"{_count(recent['sells'], 'sell')}" if recent["sells"] else ". No sells in the last 24 h")
        if last_sell_age_s is not None:
            parts.append(f"; last sell {_age(last_sell_age_s)} ago")
    parts.append(". This looks like one operator spreading supply over many wallets.")
    return "".join(parts)


def _int(value):
    return int(value, 16) if isinstance(value, str) else int(value or 0)


def _is_person(code):
    return code in (None, "", "0x", "0x0") or code.lower().startswith("0xef0100")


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
        result["cant_check"].append(f"{LABEL}: couldn't check: the transfer history was too long to replay.")
        return result
    if not creator or launch.get("ts") is None or launch.get("block") is None:
        result["cant_check"].append(f"{LABEL}: couldn't check: no launch block or creator.")
        return result
    budget = creator_network.BudgetRpc(rpc, started + TRACE_SECONDS, TRACE_CALL_CAP, result, clock)
    funder = ((r.get("creator_funding") or {}).get("funder") or "").lower()
    chain = r.get("chain")
    skip = set(cc.KNOWN_INFRA.get(chain, {})) | creator_network._router_addresses(cc, chain)
    roots = [w for w in (funder, creator) if w.startswith("0x") and w not in skip]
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
        for i, wallet in enumerate(roots):
            nonce, code = _int(answers[2 * i]), answers[2 * i + 1]
            if not _is_person(code):
                continue
            if nonce > MAX_ROOT_NONCE:
                who = "funder" if wallet == funder else "creator"
                result["notes"].append(f"{LABEL}: the {who} has sent {nonce:,} transactions (over {MAX_ROOT_NONCE}), "
                                      "so its sends weren't traced.")
                continue
            sent += wallet_history.evm_sent_transactions(
                budget, wallet, head=head, deadline=budget.deadline, state=history, cap=MAX_ROOT_NONCE,
                clock=clock, since_block=since, until_block=until,
            )
        funded = [w for w in funded_recipients(sent, lo_ts, hi_ts, set(roots) | {creator})
                  if w not in skip and w != r.get("address")]
        kinds = {}
        size = max(getattr(rpc, "batch_size", 20), 1)
        for offset in range(0, len(funded), size):
            part = funded[offset:offset + size]
            got = budget.batch([q for w in part for q in (("eth_getTransactionCount", [w, "latest"]),
                                                          ("eth_getCode", [w, "latest"]))])
            for i, wallet in enumerate(part):
                kinds[wallet] = (_int(got[2 * i]), got[2 * i + 1])
        people = [w for w in funded if _is_person(kinds[w][1]) and kinds[w][0] < cc.EXCHANGE_NONCE]
        result["funded"] = len(people)
        found = assess(people, trades, balances, supply_raw, set(launch.get("early_buyer_wallets") or []))
        result.update(found)
        if found["fires"]:
            age = None
            last = found["recent"]["last_block"]
            if last is not None:
                head_row, last_row = budget.batch([("eth_getBlockByNumber", [hex(head), False]),
                                                   ("eth_getBlockByNumber", [hex(last), False])])
                age = _int((head_row or {}).get("timestamp")) - _int((last_row or {}).get("timestamp"))
            r.setdefault("extra_flags", []).append(flag_text(found, age))
    except (RuntimeError, TimeoutError, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        reason = "time or call budget ran out" if isinstance(error, TimeoutError) else type(error).__name__
        result["cant_check"].append(f"{LABEL}: couldn't finish the creator/funder trace ({reason}).")
    finally:
        if history["capped"]:
            result["capped"] = True
            note = f"{LABEL}: the creator/funder send history was cut short, so the linked count is a floor."
            if note not in result["cant_check"]:
                result["cant_check"].append(note)
        result["seconds"] = round(max(clock() - started, 0.0), 3)
    return result
