"""POOL_WASH_HANDOFF: sells in the first minutes that hand the coin straight to another wallet in the same transaction.

A launch wallet can sell into the pool and, in the same transaction, buy the coin back to a different wallet: its own
balance reads zero, the pool shows a sell and a buy, and the coin sits in a new place. Seen on Elysium as EIP-7702
self-calls (sell, buy back, send to a waiting wallet) by every wallet that took supply in the launch transaction.

Rule: in each transaction in the first WINDOW_S seconds after trading opens (the first buy out of a pool), other than
the launch transaction itself, a seller is an address that ends the transaction with less of the coin and whose coin
reached a pool target (a pool, the v4 PoolManager or a router, directly or through addresses that pass it on); a
receiver is an address that ends it with more of the coin, received from a pool target the same way. Such a
transaction is a handoff when the seller is the transaction's sender and a receiver is a person (a plain or EIP-7702
wallet) other than the seller. It fires with MIN_PAIRS handoffs handing MIN_TOTAL of supply or more in all, or one
handoff of MIN_SINGLE or more whose receiver was first funded by the seller, the creator, or the first funder of
either. Transactions are read largest handoff first, CHUNK at a time, until the rest can't change whether it fires;
when some were never read, the flag's counts and shares are floors and it doesn't say how soon they came.
"""
import collections
import math
import time

import creator_network

WINDOW_S = 300
MIN_PAIRS = 2
MIN_TOTAL = 0.03
MIN_SINGLE = 0.02
SECONDS = 20
CALL_CAP = 200
CHUNK = 50  # candidates read at a time, largest first
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
DEAD = "0x000000000000000000000000000000000000dead"
CANT = ("Same-transaction handoff: ran out of time or RPC calls before the sells in the first 300 s were checked, "
        "so it wasn't checked.")

UNREAD = "Same-transaction handoff: couldn't read the first 300 s of trades, so it wasn't checked."
NO_OPEN = "Same-transaction handoff: couldn't tell when trading opened, so it wasn't checked."
NO_HISTORY = ("Same-transaction handoff: a sell handed 2% of supply or more to another wallet in the same transaction, "
              "but this RPC keeps no balance history, so who funded that wallet wasn't checked.")
NOT_FOUND = ("Same-transaction handoff: a sell handed 2% of supply or more to another wallet in the same transaction, "
             "but who funded that wallet couldn't be found, so it wasn't checked.")


class NoBalanceHistory(Exception):
    """A funder lookup found nothing because the RPC can't read old balances."""


class FunderNotFound(Exception):
    """A funder lookup found nothing, but the wallet was funded at some point (it sent a transaction) or the balance
    search failed."""


def _address(topic):
    return "0x" + topic[-40:].lower()


def _flow(moves, sources, sinks=()):
    """address -> raw tokens that came from sources and ended there, following each move in order. Tokens that reach a
    sink stay there."""
    credit = collections.Counter()
    for frm, to, raw in moves:
        if frm in sinks:
            continue
        moved = raw if frm in sources else min(raw, credit[frm])
        credit[frm] -= moved
        credit[to] += moved
    return credit


def first_pool_tx(logs, targets):
    """The transaction that first sent the coin to a pool target: the one that seeded the pool, or None. logs: the
    coin's Transfer logs from the mint."""
    targets = {a.lower() for a in targets}
    for log in sorted(logs, key=lambda log: (int(log["blockNumber"], 16), int(log.get("logIndex") or "0x0", 16))):
        topics = log.get("topics") or []
        if len(topics) == 3 and topics[0] == TRANSFER and _address(topics[2]) in targets:
            return log["transactionHash"]
    return None


def candidates(token, logs, targets, launch_tx, t0, block_time, seed_tx=None):
    """Transactions in the window with a seller into the pool targets and a receiver out of them, from the coin's
    Transfer logs alone: [{"tx", "block", "sellers": {address: raw sold}, "receivers": {address: raw received}}].
    seed_tx: the transaction that seeded the pool (liquidity going in is not a sell)."""
    token, targets = token.lower(), {a.lower() for a in targets}
    last = t0 + int(WINDOW_S / block_time)
    by_tx = collections.defaultdict(list)
    for log in logs:
        topics = log.get("topics") or []
        if (log.get("address") or "").lower() != token or len(topics) != 3 or topics[0] != TRANSFER:
            continue
        block = int(log["blockNumber"], 16)
        if log["transactionHash"] in (launch_tx, seed_tx) or not t0 <= block <= last:
            continue
        by_tx[log["transactionHash"]].append(log)
    out = []
    for tx, tx_logs in by_tx.items():
        tx_logs.sort(key=lambda log: int(log.get("logIndex") or "0x0", 16))
        moves = [(_address(log["topics"][1]), _address(log["topics"][2]), int(log.get("data") or "0x0", 16))
                 for log in tx_logs]
        net = collections.Counter()
        for frm, to, raw in moves:
            net[frm] -= raw
            net[to] += raw
        out_of_pool = _flow(moves, targets)
        receivers = {a: min(v, net[a]) for a, v in out_of_pool.items()
                     if v > 0 and net[a] > 0 and a not in targets and a not in (ZERO, DEAD, token)}
        sellers = {}
        for a in {frm for frm, _to, _raw in moves if net[frm] < 0 and frm not in targets}:
            into_pool = sum(v for b, v in _flow(moves, {a}, targets).items() if b in targets)
            if into_pool > 0:
                sellers[a] = min(into_pool, -net[a])
        if sellers and set(receivers) - set(sellers):
            out.append({"tx": tx, "block": int(tx_logs[0]["blockNumber"], 16), "sellers": sellers,
                        "receivers": {a: v for a, v in receivers.items() if a not in sellers}})
    return out


def _person(code):
    return code is not None and (code in ("", "0x", "0x0") or code.lower().startswith("0xef0100"))


def confirmed_pairs(rpc, found):
    """(pairs, loose, unread). pairs: the candidates sold by the transaction's own sender and handed to people, [{"tx",
    "block", "seller", "sold", "receivers"}]. loose: what each pair would hand ({tx: raw}) if every wallet and sender
    that couldn't be read counted. unread: {"receivers", "senders"}, how many of those there were. A seller who isn't
    the sender is a smart account in a bundle, a solver's or relayer's customer."""
    txs = rpc.batch([("eth_getTransactionByHash", [c["tx"]]) for c in found])
    senders = [None if tx is None else tx["from"].lower() for tx in txs]
    found = [(c, sender) for c, sender in zip(found, senders) if sender is None or sender in c["sellers"]]
    receivers = sorted({a for c, _sender in found for a in c["receivers"]})
    codes = dict(zip(receivers, rpc.batch([("eth_getCode", [a, "latest"]) for a in receivers]) if receivers else []))
    unread = {"receivers": len({a for c, sender in found if sender for a in c["receivers"] if codes[a] is None}),
              "senders": sum(sender is None for sender in senders)}
    pairs, loose = [], {}
    for c, sender in found:
        handed = {a: v for a, v in c["receivers"].items() if _person(codes[a])}
        maybe = sum(v for a, v in c["receivers"].items() if codes[a] is None or _person(codes[a]))
        if maybe:
            loose[c["tx"]] = maybe
        if sender and handed:
            pairs.append({"tx": c["tx"], "block": c["block"], "seller": sender, "sold": c["sellers"][sender],
                          "receivers": handed})
    return pairs, loose, unread


def _unread_line(pairs, loose, unread, supply):
    """The couldn't-check line when counting the wallets and senders that couldn't be read could make it fire."""
    strict = {p["tx"]: sum(p["receivers"].values()) for p in pairs}
    could = (len(loose) >= MIN_PAIRS and sum(loose.values()) >= MIN_TOTAL * supply
             or any(v >= MIN_SINGLE * supply > strict.get(tx, 0) for tx, v in loose.items()))
    parts = [f"{n} {what}{'' if n == 1 else 's'}" for what, n in (("receiving wallet", unread["receivers"]),
                                                                   ("sell transaction", unread["senders"])) if n]
    if not could or not parts:
        return None
    one = unread["receivers"] + unread["senders"] == 1
    return (f"Same-transaction handoff: couldn't read {' and '.join(parts)}, so "
            f"{'it was' if one else 'they were'}n't counted.")


def _open(pairs, rest, supply):
    """Whether reading the rest of the candidates (largest first) can still change whether it fires: not once it
    fires, nor when they hand too little to make it fire."""
    handed = sum(sum(p["receivers"].values()) for p in pairs)
    if len(pairs) >= MIN_PAIRS and handed >= MIN_TOTAL * supply:
        return False
    most = [sum(c["receivers"].values()) for c in rest]
    return (len(pairs) + len(most) >= MIN_PAIRS and handed + sum(most) >= MIN_TOTAL * supply
            or most[0] >= MIN_SINGLE * supply)


def _shared_funder(rpc, funder, pair, creator):
    """True when a receiver was first funded by the seller, the creator or the first funder of either; None when not,
    but a funder that could have matched couldn't be found."""
    missing = []

    def find(wallet, receiver=False):
        try:
            return funder(rpc, wallet, receiver=receiver)
        except FunderNotFound:
            missing.append(wallet)
            return None

    linked = {pair["seller"], creator} - {None}
    linked |= {find(a) for a in list(linked)} - {None}
    if any(find(a, receiver=True) in linked for a in pair["receivers"]):
        return True
    return None if missing else False


def check(rpc, token, logs, targets, launch_tx, supply, t0, block_time, creator=None, funder=None, seed_tx=None,
          seconds=SECONDS, call_cap=CALL_CAP, clock=time.monotonic):
    """(found, couldn't-check line): found is None when nothing fires. t0: the block trading opened. logs: the coin's
    Transfer logs from the mint; targets: its pools, the v4 PoolManager and routers; funder(rpc, address,
    receiver=False) -> first native funder or None; seed_tx: see candidates."""
    found = sorted(candidates(token, logs, targets, launch_tx, t0, block_time, seed_tx),
                   key=lambda c: -sum(c["receivers"].values()))
    if not found or not supply:
        return None, None
    state = {"calls": 0, "capped": False}
    budget = creator_network.BudgetRpc(rpc, clock() + seconds, call_cap, state, clock=clock)
    try:
        pairs, loose, unread, read = [], {}, {"receivers": 0, "senders": 0}, 0
        while read < len(found) and _open(pairs, found[read:], supply):
            more = confirmed_pairs(budget, found[read:read + CHUNK])
            pairs += more[0]
            loose.update(more[1])
            unread = {k: unread[k] + more[2][k] for k in unread}
            read += CHUNK
        skipped = unread["receivers"] + unread["senders"]
        unread = _unread_line(pairs, loose, unread, supply)
        handed = sum(sum(p["receivers"].values()) for p in pairs)
        shared = False
        if not (len(pairs) >= MIN_PAIRS and handed >= MIN_TOTAL * supply):
            large = [p for p in pairs if sum(p["receivers"].values()) >= MIN_SINGLE * supply]
            if not large:
                return None, unread
            if funder is None:
                return None, ("Same-transaction handoff: a sell handed 2% of supply or more to another wallet in the "
                              "same transaction, but who funded that wallet wasn't checked.")
            seen = []
            try:
                for p in large:
                    seen.append(_shared_funder(budget, funder, p, (creator or "").lower() or None))
                    if seen[-1]:
                        break
            except NoBalanceHistory:
                return None, NO_HISTORY
            shared = any(seen)
            if not shared:
                return None, NOT_FOUND if None in seen else unread
    except TimeoutError:
        return None, CANT
    wallets = sorted({a for p in pairs for a in p["receivers"]})
    try:  # it fires either way; holdings that can't be read are left out of the flag
        now = budget.batch([("eth_call", [{"to": token, "data": "0x70a08231" + "0" * 24 + a[2:]}, "latest"])
                            for a in wallets])
    except (OSError, RuntimeError):
        now = [None]
    return {"pairs": len(pairs), "receivers": len(wallets),
            "sold_share": min(sum(p["sold"] for p in pairs) / supply, 1.0),
            "candidates": len(found), "candidates_read": min(read, len(found)), "read_all": read >= len(found),
            "exact": read >= len(found) and not skipped,
            "handed_share": min(handed / supply, 1.0),
            "seconds": math.ceil(max(p["block"] - t0 for p in pairs) * block_time),
            "held_now": None if None in now else sum(int(v or "0x0", 16) for v in now) / supply,
            "shared_funder": shared, "wallets": wallets, "calls": state["calls"]}, None


def flag_text(found):
    floor = "" if found["exact"] else "at least "
    sells = "sell" if found["pairs"] == 1 else "sells"
    wallets = "wallet" if found["receivers"] == 1 else "wallets"
    seconds = found["seconds"] if found["read_all"] else WINDOW_S
    when = "in the opening block" if seconds == 0 else f"within {seconds} s of launch"
    funder = "; a receiving wallet shares a funder with the seller or creator" if found["shared_funder"] else ""
    return (f"Same-transaction handoff: {floor}{found['pairs']} {sells} handed {floor}{found['handed_share']:.1%} of "
            f"supply to {floor}{found['receivers']} other {wallets} in the same transaction {when}"
            f"{funder}{_held(found, floor)}.")


def _held(found, floor):
    if found["held_now"] is None:
        return ""
    return (f"; {'that wallet holds' if found['receivers'] == 1 else 'those wallets hold'} "
            f"{floor}{found['held_now']:.1%} now")
