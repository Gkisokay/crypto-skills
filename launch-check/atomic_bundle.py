"""ATOMIC_LAUNCH_BUNDLE: wallets that take a large share of supply inside the launch transaction itself.

Some launches hand most of the supply to a crowd in the same transaction that mints the token: an EIP-7702 smart EOA
calling itself to deploy and buy in one go, or a fleet of identical bundler contracts buying in the mint transaction.
Every bundle wallet can dump to zero within seconds, so later holder snapshots miss it; the launch transaction doesn't.

Rule: in the mint transaction's Transfer logs of the token, follow the tokens that leave a swap source (a pool, the v4
PoolManager, a router) hop by hop and take what each address keeps of them: a premine minted straight to team wallets or
an allocation sent by the creator isn't bought, so it doesn't count. Recipients are people (plain or EIP-7702 wallets) and bundler contracts (contracts sharing one code size with at least
two other recipients); a contract with a code size of its own is infrastructure (factory, pool manager, hook, vesting or
lock) and isn't counted. With at least MIN_RECIPIENTS recipients of MIN_SHARE or more each, together MIN_TOTAL or more,
it fires. Tag: "EIP-7702 self-call" when the mint transaction's sender is also its target, "custom bundler contracts"
when bundler contracts make up the recipients, else "same-transaction bundle".
"""
import collections

MIN_SHARE = 0.0025
MIN_RECIPIENTS = 3
MIN_TOTAL = 0.05
ZERO = "0x" + "0" * 40
DEAD = "0x000000000000000000000000000000000000dead"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _address(topic):
    return "0x" + topic[-40:].lower()


def large_receipts(token, logs, supply, sources):
    """address -> raw tokens bought from sources and still held at the end of these logs (in log order), for addresses
    that kept MIN_SHARE of supply or more. A sale back to a source or a pass-on to another address moves the credit."""
    token, sources = token.lower(), {a.lower() for a in sources}
    bought = collections.Counter()
    for log in logs:
        topics = log.get("topics") or []
        if (log.get("address") or "").lower() != token or len(topics) != 3 or topics[0] != TRANSFER:
            continue
        frm, to, raw = _address(topics[1]), _address(topics[2]), int(log.get("data") or "0x0", 16)
        if frm in sources:
            moved = raw
        else:
            moved = min(raw, bought[frm])
            bought[frm] -= moved
        bought[to] += moved
    return {a: v for a, v in bought.items()
            if a not in (ZERO, DEAD, token) and a not in sources and v >= MIN_SHARE * supply}


def detect(token, logs, mint_tx, kinds, supply, sources, balances=None):
    """The bundle found in the mint transaction, or None. logs: that transaction's token Transfer logs; kinds: address ->
    "person" | "person (7702)" | contract code size in bytes; sources: swap sources (pools, PoolManager, routers);
    balances (optional): address -> raw balance now."""
    if not supply:
        return None
    held = large_receipts(token, logs, supply, sources)
    sizes = collections.Counter(kinds[a] for a in held if isinstance(kinds.get(a), int))
    people = [a for a in held if str(kinds.get(a, "")).startswith("person")]
    bundlers = [a for a in held if isinstance(kinds.get(a), int) and sizes[kinds[a]] >= MIN_RECIPIENTS]
    recipients = people + bundlers
    share = sum(held[a] for a in recipients) / supply
    if len(recipients) < MIN_RECIPIENTS or share < MIN_TOTAL:
        return None
    sender, target = (mint_tx.get("from") or "").lower(), (mint_tx.get("to") or "").lower()
    tag = ("EIP-7702 self-call" if sender and sender == target else
           "custom bundler contracts" if len(bundlers) >= len(people) else "same-transaction bundle")
    held_now = (sum(int(balances.get(a, 0)) for a in recipients) / supply) if balances is not None else None
    return {"recipients": len(recipients), "people": len(people), "contracts": len(bundlers), "share": share,
            "tag": tag, "held_now": held_now, "wallets": sorted(recipients)}


def flag_text(found):
    noun = ("bundler contracts" if not found["people"] else
            "wallets" if not found["contracts"] else "wallets and bundler contracts")
    held = f"; they hold {found['held_now']:.1%} now" if found.get("held_now") is not None else ""
    return (f"Atomic launch bundle: {found['recipients']} {noun} took {found['share']:.1%} of supply in the launch "
            f"transaction ({found['tag']}){held}.")
