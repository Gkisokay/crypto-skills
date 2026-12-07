"""ATOMIC_LAUNCH_BUNDLE on Solana: wallets that bought a large share in the create transaction and the transactions
right after it in the creation slot, when that run pays a Jito tip.

Jito bundles aren't marked on-chain. A run of the coin's transactions at consecutive transaction indices from the create
on, in the creation slot, with a SOL transfer to a Jito tip account in its first 5 transactions (a bundle's most), is
read as likely one bundle with the create; only those 5 count. The creator (the report's creator; by default the create's fee
payer) isn't one of the wallets: what it buys in the tipped run is reported on its own. The coin's migration (the curve's coin moving into a known pool, or the curve it launched on emptying into another program account) isn't a buy and ends the run. Buys are coin leaving the curve or a pool (program-owned accounts) to a wallet, measured per owner from
pre/post token balances; coin minted straight to a wallet (an allocation) or sent by another wallet isn't bought. Same
thresholds as the EVM check (atomic_bundle.py).
"""
import collections

import atomic_bundle
import solana_check
import verdict

# Jito's 8 mainnet tip accounts, as returned by the block engine's getTipAccounts method (Jito Labs docs, "Tips")
TIP_ACCOUNTS = frozenset({
    "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
    "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
    "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY",
    "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
    "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh",
    "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
    "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL",
    "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT",
})
BUNDLE_MAX_TXS = 5  # Jito bundles hold at most 5 transactions
CANT_CHECK = ("Atomic launch bundle: couldn't read the order of the creation slot's transactions, so it wasn't checked.")


def _keys(tx):
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def tipped(tx):
    """True when the transaction raised the SOL balance of a Jito tip account."""
    meta = tx["meta"]
    pre, post = meta.get("preBalances"), meta.get("postBalances")
    if not isinstance(pre, list) or not isinstance(post, list):
        raise ValueError("missing SOL balances")
    return any(k in TIP_ACCOUNTS and post[i] > pre[i] for i, k in enumerate(_keys(tx)) if i < len(pre) and i < len(post))


def minted_to(tx, mint):
    """owner -> coin minted to its token accounts in this transaction (mintTo / mintToChecked, outer or inner)."""
    meta = tx["meta"]
    keys = _keys(tx)
    owner_of, decimals = {}, None
    for b in (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or []):
        if b.get("mint") == mint and b.get("owner"):
            owner_of[keys[b["accountIndex"]]] = b["owner"]
            decimals = b["uiTokenAmount"]["decimals"]
    ixs = list(tx["transaction"]["message"].get("instructions") or [])
    for group in meta.get("innerInstructions") or []:
        ixs += group.get("instructions") or []
    out = collections.Counter()
    for ix in ixs:
        parsed = ix.get("parsed")
        if not isinstance(parsed, dict) or parsed.get("type") not in ("mintTo", "mintToChecked"):
            continue
        info = parsed.get("info") or {}
        if info.get("mint") != mint or decimals is None:
            continue
        raw = info["amount"] if "amount" in info else info["tokenAmount"]["amount"]
        out[owner_of.get(info.get("account"))] += int(raw) / 10 ** decimals
    return out


def _net(tx, mint):
    """owner -> coin change in this transaction, leaving out coin minted to it."""
    minted = minted_to(tx, mint)
    d = solana_check.owner_deltas(tx, mint)
    return {w: d.get(w, 0.0) - minted.get(w, 0.0) for w in set(d) | set(minted) if w}


def _held_after(tx, mint):
    held = collections.Counter()
    for b in tx["meta"].get("postTokenBalances") or []:
        if b.get("mint") == mint and b.get("owner"):
            held[b["owner"]] += float(b["uiTokenAmount"]["amount"])
    return held


def launch_curves(create_tx, mint, kinds):
    """The program-owned owners holding the coin after the create transaction: the curve (or pool) it launched on."""
    return {w for w, x in _held_after(create_tx, mint).items() if x > 0 and kinds.get(w, "program") != "person"}


def migrates(tx, mint, kinds, pools=(), curves=()):
    """True when the coin moves mostly from program-owned accounts to other program-owned accounts and either goes into a
    known pool or empties the curve it launched on (into an AMM pool when it graduates): not a buy, and the end of the
    creation run. pools: the coin's known pool owners; curves: launch_curves() of the create transaction."""
    net = _net(tx, mint)
    prog_out = sum(-x for w, x in net.items() if kinds.get(w, "program") != "person" and x < 0)
    prog_in = sum(x for w, x in net.items() if kinds.get(w, "program") != "person" and x > 0)
    people_in = sum(x for w, x in net.items() if kinds.get(w, "program") == "person" and x > 0)
    if not (prog_out > 0 and prog_in > people_in):
        return False
    held = _held_after(tx, mint)
    emptied = any(x < 0 and w in curves and held[w] == 0 for w, x in net.items())
    return emptied or any(net.get(p, 0.0) > 0 for p in pools)


def run_buys(run, mint, kinds):
    """owner -> coin bought from program-owned accounts (curve, pools) in these transactions and still held at the end of
    them. kinds: owner -> "person" | "program"; unknown owners are programs, as in solana_check.early_flows."""
    kept = collections.Counter()
    for tx in run:
        net = _net(tx, mint)
        people = {w: x for w, x in net.items() if kinds.get(w, "program") == "person"}
        gains = {w: x for w, x in people.items() if x > 0}
        prog_out = sum(-x for w, x in net.items() if kinds.get(w, "program") != "person" and x < 0)
        people_out = sum(-x for x in people.values() if x < 0)
        source, gained = prog_out + people_out, sum(gains.values())
        if source > 0 and gained > 0:
            matched = min(gained, source)
            for w, x in gains.items():
                kept[w] += matched * x / gained * prog_out / source
        for w, x in people.items():
            if x < 0 and w in kept:
                kept[w] = max(kept[w] + x, 0.0)
    return collections.Counter({w: v for w, v in kept.items() if v > 0})


def creation_run(rows, txs, mint, kinds, pools=()):
    """The create transaction (rows[0]) and the transactions at the next consecutive indices in its slot, up to the
    coin's migration. rows: signature rows with slot and transactionIndex, in the same order as txs."""
    slot0, i = rows[0]["slot"], rows[0]["transactionIndex"]
    if not isinstance(i, int):
        raise ValueError("no transaction index")
    by_index = {r["transactionIndex"]: tx for r, tx in zip(rows, txs) if r["slot"] == slot0}
    if not all(isinstance(tx, dict) and isinstance(tx.get("meta"), dict) and isinstance(tx.get("transaction"), dict)
               for tx in by_index.values()):
        raise ValueError("missing or malformed transaction")
    curves = launch_curves(by_index[i], mint, kinds) if i in by_index else set()
    run = []
    while i in by_index and not (run and migrates(by_index[i], mint, kinds, pools, curves)):
        run.append(by_index[i])
        i += 1
    return run


def detect(rows, txs, mint, kinds, total, pools=(), creator=None):
    """The bundle in the first BUNDLE_MAX_TXS transactions of the creation run, up to the last tipped one, or None. The
    creator (default: the create's fee payer) never counts toward the wallets; creator_share is what it bought in those
    transactions."""
    run = creation_run(rows, txs, mint, kinds, pools)[:BUNDLE_MAX_TXS]
    tips = [k for k, tx in enumerate(run) if tipped(tx)]
    if not total or not tips:
        return None
    # a bundle's tip sits in its last transaction, so untipped ones after the last tip aren't evidence of it
    run = run[:tips[-1] + 1]
    # a bundle pays one tip: tips from different signers are separate bundles (snipers), not the create's
    if len({solana_check.fee_payer(run[k]) for k in tips}) > 1:
        return None
    creator = creator or solana_check.fee_payer(run[0])
    kept = run_buys(run, mint, kinds)
    held = {w: v for w, v in kept.items() if w != creator and v >= atomic_bundle.MIN_SHARE * total}
    share = sum(held.values()) / total
    if len(held) < atomic_bundle.MIN_RECIPIENTS or share < atomic_bundle.MIN_TOTAL:
        return None
    return {"recipients": len(held), "share": share, "txs": len(run), "wallets": sorted(held), "held_now": None,
            "creator_share": kept.get(creator, 0.0) / total}


def tipped_take(rows, txs, mint, kinds, total, pools=(), creator=None):
    """When the creation run isn't a bundle: the wallets that bought in its tipped transactions, when they took the EVM
    thresholds' total (each 0.25%+, 5%+ in all), or None. An unreadable run is None; check() says it couldn't check."""
    try:
        run = creation_run(rows, txs, mint, kinds, pools)
        positions = [k for k, tx in enumerate(run) if tipped(tx)]
        kept = run_buys([run[k] for k in positions], mint, kinds)
        creator = creator or (solana_check.fee_payer(run[0]) if run else None)
    except (ValueError, KeyError, IndexError):
        return None
    held = {w: v for w, v in kept.items() if total and v >= atomic_bundle.MIN_SHARE * total}
    if not held or sum(held.values()) < atomic_bundle.MIN_TOTAL * total:
        return None
    return {"wallets": sorted(held), "share": sum(held.values()) / total, "positions": positions,
            "by_creator": sorted(held) == [creator]}


def take_text(take):
    n, pos = len(take["wallets"]), take["positions"]
    if take.get("by_creator") and pos == [0]:
        return f"The creator took {take['share']:.1%} of supply inside the create transaction, with a Jito tip."
    who = "The creator" if take.get("by_creator") else "1 wallet" if n == 1 else f"{n} wallets"
    if len(pos) > 1:
        where = f"{len(pos)} tipped transactions from the create on"
    elif pos[0] == 0:
        where = "the create transaction"
    elif pos[0] == 1:
        where = "the transaction right after the create"
    else:
        where = f"the transaction {pos[0]} after the create"
    return f"{who} took {take['share']:.1%} of supply in {where}, with a Jito tip."


def name_take(lines, wallet_sets, take):
    """(lines, unplaced): the tipped take's sentence added to the first line whose wallets cover it; when no line covers
    them, the sentence comes back on its own."""
    if not take:
        return lines, None
    for i, ws in enumerate(wallet_sets):
        if set(take["wallets"]) <= set(ws):
            return lines[:i] + [f"{lines[i]} {take_text(take)}"] + lines[i + 1:], None
    return lines, take_text(take)


def check(rows, txs, mint, kinds, total, pools=(), creator=None):
    """(bundle or None, cant_check lines): rows without transaction indices or a malformed creation run is a
    couldn't-check line, and the rest of the report stands."""
    try:
        return detect(rows, txs, mint, kinds, total, pools, creator), []
    except (ValueError, KeyError, IndexError):
        return None, [CANT_CHECK]


def _where(found):
    after = found["txs"] - 1
    return f"the create transaction and the {after} right after it" if after else "the create transaction"


def flag_text(found, of_same_slot=False):
    held = f"; they hold {found['held_now']:.1%} now" if found.get("held_now") is not None else ""
    dev = found.get("creator_share") or 0.0
    dev = f" The creator took {dev:.1%} in the tipped run." if dev >= atomic_bundle.MIN_SHARE else ""
    if of_same_slot:
        return (f"Atomic launch bundle: {found['recipients']} of the creation-slot buyers took {found['share']:.1%} of "
                f"supply in {_where(found)}, with a Jito tip{held}.{dev}")
    return (f"Atomic launch bundle: {found['recipients']} wallets took {found['share']:.1%} of supply in {_where(found)}, "
            f"in the creation slot, with a Jito tip{held}.{dev}")


def report_lines(found, same_slot, same_slot_line, suffix):
    """The lines for the atomic bundle and the same-slot buyer flag; the atomic line comes first, so it leads the verdict
    over a same-severity same-slot line. Same wallets: one atomic line carrying the same-slot line's wallet profile
    (suffix), unless that line says snipers, which is never folded away. The bundle a part of the same-slot buyers: both, the atomic line without the same-slot numbers. Otherwise
    each line as it is."""
    if not found:
        return [same_slot_line] if same_slot_line else []
    if not same_slot_line:
        return [flag_text(found)]
    wallets, same = set(found["wallets"]), set(same_slot)
    snipers = any(c["code"] == "SNIPER_CLUSTER" for c in verdict.flag_codes([same_slot_line + suffix]))
    if wallets == same and not snipers:
        return [flag_text(found) + suffix]
    if wallets < same:
        return [flag_text(found, of_same_slot=True), same_slot_line]
    return [flag_text(found), same_slot_line]
