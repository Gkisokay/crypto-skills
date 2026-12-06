"""POOL_WASH_HANDOFF on Solana: sells in the first minutes whose coin ends up with other wallets the seller is tied to.

Two shapes, both in the first WINDOW_S seconds after trading opens (the first coin out of the curve or a pool to a
wallet), leaving out the create transaction and any transaction where a program owner the coin hadn't reached before
takes half or more of the coin that moved (seeding a pool or a migration; a fee to a new vault doesn't count):

Same transaction ("Same-transaction handoff:", the EVM rule, pool_wash.py): a transaction signed by the seller where the
seller's coin goes into the curve or a pool and the curve or pool hands coin to a different person (an on-curve,
System-owned wallet). Coin moves come from the parsed token instructions (outer and inner), per owner, so a route
through the seller's own token accounts isn't a handoff, and what a receiver got is capped at its balance change, so a
Token-2022 fee withheld on the way doesn't count.

Distinct transactions ("Paid handoff:", Solana only): the seller sells MIN_SELL of supply or more into the curve or a
pool, and other people buy from it in their own transactions within SLOTS slots of the sell, summed over the buyers: a
sell's buys count up to what it sold, and coin a counted buyer sells on to the next wallet counts once. A buy counts
when a launch-window transaction the seller signed, at or before the buy, paid that buyer: MIN_LAMPORTS (0.003 SOL) or
more, sent, wrapped, or in an account opened for or closed to the buyer, or any of the coin or of the token the curve or
pool trades it against. Opening an account for the buyer (its rent alone) isn't paying it. Only transactions touching
the coin are read, so a payment sent in one that doesn't (a plain SOL send before the buy) isn't seen. The payment is
usually inside the sell transaction itself, so it costs no reads. A buyer whose first funder is a seller it bought near,
the creator or the first funder of either counts too, unless that funder is a first funder that is busy (BUSY_SIGS
signatures or more); the seller or creator itself counts even when busy.

Same thresholds as the EVM check: MIN_PAIRS handoffs handing MIN_TOTAL of supply or more in all, or one of MIN_SINGLE or
more to a wallet sharing a funder with the seller or creator. The data is the launch window solana_check already reads;
the only reads are the injected funder and holding lookups, within a time and read budget.
"""
import collections
import time

import pool_wash
import solana_check
import solana_liquidity

WINDOW_S = 180  # launch_check.LAUNCH_WINDOW_S, the window solana_check reads (passed in as cc there, never imported)
SLOTS = 2
SECONDS = pool_wash.SECONDS
READ_CAP = 40
BUSY_SIGS = 500
SEED_SHARE = 0.5  # a new program owner taking this much of the coin moved makes a transaction a seeding
MIN_SELL = 0.01  # share of supply a sell needs before buys near it are looked at
MIN_LAMPORTS = 3_000_000  # 0.003 SOL, above a token account's rent: opening an account for a wallet isn't paying it
RENT_LAMPORTS = 2_039_280  # a token account's rent
WSOL = solana_liquidity.SOL_MINT
TOKEN_PROGRAMS = ("spl-token", "spl-token-2022")
TOKEN_MOVES = ("transfer", "transferChecked", "transferCheckedWithFee")
INIT_ACCOUNT = ("initializeAccount", "initializeAccount2", "initializeAccount3")
CANT = (f"Same-transaction handoff: ran out of time or RPC calls before the sells in the first {WINDOW_S} s were "
        "checked, so it wasn't checked.")
CANT_PAID = (f"Paid handoff: ran out of time or RPC calls before the buys near sells in the first {WINDOW_S} s were "
             "checked, so it wasn't checked.")
NO_OPEN = pool_wash.NO_OPEN
NOT_FOUND = pool_wash.NOT_FOUND
NO_FUNDER_SAME = ("Same-transaction handoff: a sell handed 2% of supply or more to another wallet in the same "
                  "transaction, but who funded that wallet wasn't checked.")
NO_FUNDER = (f"Paid handoff: other wallets bought 2% of supply or more within {SLOTS} slots of a sell, but who "
             "funded them wasn't checked.")
NOT_FOUND_BUYERS = (f"Paid handoff: other wallets bought 2% of supply or more within {SLOTS} slots of a sell, but who "
                    "funded them couldn't be found, so it wasn't checked.")


def _person(kinds, owner):
    return kinds.get(owner) == "person"


def _program(kinds, owner):
    return owner is not None and kinds.get(owner, "program") != "person"


def _instructions(tx):
    """Outer and inner instructions in execution order, or None when the transaction was read without them."""
    message = tx["transaction"]["message"]
    if "instructions" not in message:
        return None
    inner = {g.get("index"): g.get("instructions") or [] for g in (tx.get("meta") or {}).get("innerInstructions") or []}
    out = []
    for n, ix in enumerate(message["instructions"]):
        out.append(ix)
        out += inner.get(n, [])
    return out


def _parsed(ix):
    p = ix.get("parsed")
    return (p.get("type"), p.get("info") or {}) if isinstance(p, dict) else (None, {})


def _token_accounts(tx, keys, ixs):
    """token account -> (owner, mint), from the token balances and the accounts created in the transaction."""
    out = {}
    meta = tx.get("meta") or {}
    for b in (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or []):
        if b.get("owner") and isinstance(b.get("accountIndex"), int) and b["accountIndex"] < len(keys):
            out[keys[b["accountIndex"]]] = (b["owner"], b.get("mint"))
    for ix in ixs or []:
        kind, info = _parsed(ix)
        if ix.get("program") in TOKEN_PROGRAMS and kind in INIT_ACCOUNT:
            out.setdefault(info.get("account"), (info.get("owner"), info.get("mint")))
        elif ix.get("program") == "spl-associated-token-account" and kind in ("create", "createIdempotent"):
            out.setdefault(info.get("account"), (info.get("wallet"), info.get("mint")))
    return out


def _raw(info):
    amount = info["tokenAmount"].get("amount") if isinstance(info.get("tokenAmount"), dict) else info.get("amount")
    return int(amount or 0)


def _coin_moves(tx, mint, ixs, accounts):
    """[(from owner, to owner, ui amount)] for the coin, in execution order; None stands for minting or burning."""
    meta = tx.get("meta") or {}
    decimals = next((b["uiTokenAmount"]["decimals"] for b in (meta.get("preTokenBalances") or [])
                     + (meta.get("postTokenBalances") or []) if b.get("mint") == mint), None)
    if decimals is None:
        return []

    def owner(account):
        return accounts.get(account, (account, None))[0]

    moves = []
    for ix in ixs:
        kind, info = _parsed(ix)
        if ix.get("program") not in TOKEN_PROGRAMS:
            continue
        if kind in TOKEN_MOVES:
            src, dst = info.get("source"), info.get("destination")
            if (info.get("mint") or accounts.get(src, accounts.get(dst, (None, None)))[1]) == mint:
                moves.append((owner(src), owner(dst), _raw(info) / 10 ** decimals))
        elif kind in ("mintTo", "mintToChecked") and info.get("mint") == mint:
            moves.append((None, owner(info.get("account")), _raw(info) / 10 ** decimals))
        elif kind in ("burn", "burnChecked") and info.get("mint") == mint:
            moves.append((owner(info.get("account")), None, _raw(info) / 10 ** decimals))
    return moves


def _item(n, tx, row, mint, kinds):
    message = tx["transaction"]["message"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in message["accountKeys"]]
    signers = {k["pubkey"] for k in message["accountKeys"] if isinstance(k, dict) and k.get("signer")} | set(keys[:1])
    index = tx["transactionIndex"] if "transactionIndex" in tx else row.get("transactionIndex")
    ixs = _instructions(tx)
    accounts = _token_accounts(tx, keys, ixs)
    net = solana_check.owner_deltas(tx, mint)
    moves = None if ixs is None else _coin_moves(tx, mint, ixs, accounts)
    people = {w: x for w, x in net.items() if _person(kinds, w)}
    prog_in = sum(x for w, x in net.items() if _program(kinds, w) and x > 0)
    prog_out = sum(-x for w, x in net.items() if _program(kinds, w) and x < 0)
    out = {w: -x for w, x in people.items() if x < 0 and w in signers}
    if moves is not None:
        targets = {o for f, t, _v in moves for o in (f, t) if _program(kinds, o)}
        into = {w: sum(v for b, v in pool_wash._flow(moves, {w}, targets).items() if b in targets) for w in out}
        sells = {w: min(into[w], x) for w, x in out.items() if into[w] > 0}
    else:
        sells = {w: x * min(1.0, prog_in / sum(out.values())) for w, x in out.items()} if prog_in > 0 else {}
    gains = {w: x for w, x in people.items() if x > 0}
    source = prog_out + sum(-x for x in people.values() if x < 0)
    buys = {}
    if prog_out > 0 and gains:
        matched = min(sum(gains.values()), source)
        buys = {w: matched * x / sum(gains.values()) * prog_out / source for w, x in gains.items()}
    meta = tx.get("meta") or {}
    quotes = {b.get("mint") for b in (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or [])
              if _program(kinds, b.get("owner"))}
    opened = bool(buys) or any(_program(kinds, f) and _person(kinds, t) for f, t, _v in moves or [])
    return {"n": n, "slot": tx.get("slot", row.get("slot")), "index": index if isinstance(index, int) else None,
            "time": tx.get("blockTime"), "keys": keys, "signers": signers, "ixs": ixs, "accounts": accounts,
            "net": net, "quotes": quotes, "moves": moves, "sells": sells, "buys": buys, "opened": opened, "tx": tx}


def _seeds(items, mint, kinds):
    """Seedings and migrations: transactions where a program owner the coin hadn't reached before takes half or more
    of the coin that moved (a fee to a new vault doesn't count). The create is left out by its position."""
    seen, out = set(), set()
    for it in items:
        net = it["net"]
        moved = sum(x for x in net.values() if x > 0)
        held = collections.Counter()
        for b in (it["tx"].get("meta") or {}).get("postTokenBalances") or []:
            if b.get("mint") == mint and b.get("owner"):
                held[b["owner"]] += float(b["uiTokenAmount"].get("uiAmount") or 0)
        new = {o for o, v in held.items() if v > 0 and _program(kinds, o) and o not in seen}
        if moved > 0 and any(net.get(o, 0.0) >= SEED_SHARE * moved for o in new):
            out.add(it["n"])
        seen |= new
    return out


def _same_tx(it, kinds):
    """(seller, sold, {receiver: handed}) when the seller signed and the curve or pool handed coin to other people."""
    moves, net = it["moves"], it["net"]
    targets = {o for f, t, _v in moves for o in (f, t) if _program(kinds, o)}
    receivers = {a: min(v, net.get(a, 0.0)) for a, v in pool_wash._flow(moves, targets).items()
                 if v > 0 and net.get(a, 0.0) > 0 and _person(kinds, a)}
    sellers = {}
    for a in {f for f, _t, _v in moves if _person(kinds, f) and net.get(f, 0.0) < 0}:
        into = sum(v for b, v in pool_wash._flow(moves, {a}, targets).items() if b in targets)
        if into > 0:
            sellers[a] = min(into, -net[a])
    seller = next((s for s in sorted(sellers) if s in it["signers"]), None)
    handed = {a: v for a, v in receivers.items() if a not in sellers}
    return (seller, sellers[seller], handed) if seller and handed else (None, 0.0, {})


def _maybe_same_tx(it, kinds):
    """What a transaction read without instructions could have handed, from its balance changes alone."""
    net = it["net"]
    sellers = {w for w, x in net.items() if _person(kinds, w) and x < 0 and w in it["signers"]}
    if not sellers or not any(_program(kinds, w) for w in net):
        return 0.0
    return sum(x for w, x in net.items() if _person(kinds, w) and x > 0 and w not in sellers)


def _at_or_before(a, b):
    """True when a is b or ran before it, False when after, None when their order isn't known (a slot or, in one slot,
    an index missing)."""
    if a is not b and None in (a["slot"], b["slot"]):
        return None
    if a is b or a["slot"] != b["slot"]:
        return a is b or a["slot"] < b["slot"]
    if a["index"] is None or b["index"] is None:
        return None
    return a["index"] <= b["index"]


def _pays(it, payer, wallet, mint):
    """True when this transaction moved MIN_LAMPORTS of SOL or wrapped SOL, or any of the coin or of a token the curve
    or a pool holds in it (the quote), from payer to wallet. Opening an account for the wallet pays only when it holds
    more than rent; closing the payer's account to the wallet pays when the wallet's SOL rose by MIN_LAMPORTS."""
    def owner(account):
        return it["accounts"].get(account, (account, None))[0]

    for ix in it["ixs"]:
        kind, info = _parsed(ix)
        if ix.get("program") == "system":
            if (kind in ("transfer", "transferWithSeed") and info.get("source") == payer
                    and info.get("destination") == wallet and int(info.get("lamports") or 0) >= MIN_LAMPORTS):
                return True
            if (kind in ("createAccount", "createAccountWithSeed") and info.get("source") == payer
                    and wallet in (info.get("newAccount"), owner(info.get("newAccount")))
                    and int(info.get("lamports") or 0) >= MIN_LAMPORTS + RENT_LAMPORTS):
                return True
        elif ix.get("program") in TOKEN_PROGRAMS and kind in TOKEN_MOVES:
            by = {info.get("authority"), info.get("multisigAuthority"), owner(info.get("source"))}
            src, dst = info.get("source"), info.get("destination")
            moved = info.get("mint") or it["accounts"].get(src, it["accounts"].get(dst, (None, None)))[1]
            least = {mint: 1, WSOL: MIN_LAMPORTS}.get(moved, 1 if moved in it["quotes"] else None)
            if payer in by and owner(dst) == wallet and least is not None and _raw(info) >= least:
                return True
        elif (ix.get("program") in TOKEN_PROGRAMS and kind == "closeAccount" and info.get("destination") == wallet
              and payer in (info.get("owner"), info.get("multisigOwner"), owner(info.get("account")))
              and _sol_gain(it, wallet) >= MIN_LAMPORTS):
            return True
    return False


def _sol_gain(it, wallet):
    meta = it["tx"].get("meta") or {}
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    gains = [post[n] - pre[n] for n, k in enumerate(it["keys"]) if k == wallet and n < min(len(pre), len(post))]
    return max(gains, default=0)


def _paid(items, seller, buy, wallet, mint):
    """(True, paying transaction, ()) when a transaction the seller signed, at or before the buy, paid the wallet;
    (None, "read" | "order", the n of the transactions that couldn't be read) when one couldn't be read or placed in its
    slot; (False, None, ()) otherwise."""
    unsure, unread = None, set()
    for it in items:
        if seller not in it["signers"]:
            continue
        before = _at_or_before(it, buy)
        if before is False:
            continue
        if it["ixs"] is None:
            unsure = unsure or "read"
            unread.add(it["n"])
        elif _pays(it, seller, wallet, mint):
            if before:
                return True, it, ()
            unsure = "order"
    return (None, unsure, unread) if unsure else (False, None, ())


class _Budget:
    def __init__(self, seconds, cap, clock):
        self.clock, self.cap, self.reads = clock, cap, 0
        self.deadline = clock() + seconds

    def __call__(self, fn, *args):
        if self.clock() >= self.deadline or self.reads >= self.cap:
            raise TimeoutError("pool wash read budget reached")
        self.reads += 1
        return fn(*args)


def _order(it):
    return it["slot"] or 0, it["index"] is None, it["index"] or 0, it["n"]


def _distinct(links):
    """(coin bought, coin sold), each coin counted once: a sell's buys count up to what it sold, and coin a counted
    buyer sells on (to a wallet its sell paid) isn't counted again, bought or sold."""
    groups = collections.defaultdict(list)
    for k in links:
        groups[(k["sell"]["n"], k["seller"])].append(k)
    events = []
    for ks in groups.values():
        events.append((_order(ks[0]["sell"]), ks))
        scale = min(1.0, ks[0]["sold"] / sum(k["amount"] for k in ks))
        events += [(_order(k["buy"]), (k["wallet"], k["amount"] * scale)) for k in ks]
    held = collections.Counter()
    bought = sold = 0.0
    for _o, e in sorted(events, key=lambda e: e[0]):
        if isinstance(e, tuple):
            held[e[0]] += e[1]
            continue
        seller, amount = e[0]["seller"], e[0]["sold"]
        again = min(amount, held[seller])
        held[seller] -= again
        sold += amount - again
        bought += max(min(sum(k["amount"] for k in e), amount) - again, 0.0)
    return bought, sold


def _total(cands):
    links = [c["link"] for c in cands if "link" in c]
    return sum(c["amount"] for c in cands if "link" not in c) + (_distinct(links)[0] if links else 0.0)


def _fires(cands, supply):
    counted = [c for c in cands if c["base"] or c["shared"] is True]
    total = _total(counted)
    return (len(counted) >= pool_wash.MIN_PAIRS and total >= pool_wash.MIN_TOTAL * supply
            or any(c["shared"] is True and c["amount"] >= pool_wash.MIN_SINGLE * supply for c in counted))


def _could(cands, supply, open_states):
    """Whether it would fire if every candidate whose funder check is in open_states shared a funder."""
    return _fires([dict(c, shared=True) if c["shared"] in open_states and _matters(c, supply) else c for c in cands],
                  supply)


def _matters(c, supply):
    """A funder check can change the outcome: the candidate doesn't count yet, or it is large enough to fire alone."""
    return not c["base"] or c["amount"] >= pool_wash.MIN_SINGLE * supply


def _settle(cands, supply, shared):
    """Funder checks, largest candidate first, until the outcome is settled. shared(candidate) -> True, False, or None
    when a funder couldn't be found. Leaves "unchecked" on candidates never looked up."""
    for c in sorted(cands, key=lambda c: -c["amount"]):
        if _fires(cands, supply) or not _could(cands, supply, ("unchecked",)):
            return
        if c["shared"] == "unchecked" and _matters(c, supply):
            found = shared(c)
            c["shared"] = "missing" if found is None else found


def _loose_line(loose, n, cands, supply, what, rule):
    """The couldn't-check line for candidates that couldn't be read, when counting them could make it fire. n: how many
    transactions that is; rule: the line's prefix."""
    if not loose or not _fires(cands + [{"amount": v, "base": True, "shared": True} for v in loose.values()], supply):
        return None
    txs = f"{n} transaction{'' if n == 1 else 's'}"
    it = "it was" if n == 1 else "they were"
    if what == "order":
        slot = "its slot" if n == 1 else "their slot"
        return f"{rule}: couldn't tell the order of {txs} in {slot}, so {it}n't counted."
    return f"{rule}: couldn't read {txs} in full, so {it}n't counted."


def scan(txs, mint, kinds, rows=None, min_sell=0.0):
    """Everything the rule reads from the launch window, with no reads: {"open": the transaction trading opened in or
    None, "pairs": same-transaction handoffs, "loose": {transaction: what one read without instructions could have
    handed}, "links": distinct-transaction buys near a sell, "window": the transactions in the window}. txs: the coin's
    launch-window transactions (jsonParsed), the create first; rows: signature rows with slot and transactionIndex in
    the same order, for transactions read without an index; kinds: owner -> "person" | "program" (unknown owners are
    programs, as in solana_check); min_sell: the smallest sell (ui) buys near it are looked at for."""
    items = [_item(n, tx, (rows or [{}] * len(txs))[n] or {}, mint, kinds) for n, tx in enumerate(txs)]
    items.sort(key=_order)
    skip = {0} | _seeds(items, mint, kinds)
    out = {"open": next((it for it in items if it["opened"]), None), "pairs": [], "loose": {}, "links": [],
           "window": []}
    if out["open"] is None or out["open"]["time"] is None:
        return out
    end = out["open"]["time"] + WINDOW_S
    window = [it for it in items if it["n"] not in skip and (it["time"] is None or it["time"] <= end)]
    out["window"] = window
    for it in window:
        if it["ixs"] is None:
            maybe = _maybe_same_tx(it, kinds)
            if maybe > 0:
                out["loose"][it["n"]] = maybe
            continue
        seller, sold, handed = _same_tx(it, kinds)
        if seller:
            out["pairs"].append({"item": it, "seller": seller, "sold": sold, "receivers": handed})
    buys = [it for it in items if it["n"] not in skip and it["buys"] and it["slot"] is not None]
    links, nearby = {}, {}
    rank = {True: 2, None: 1, False: 0}
    for it in window:
        for seller, sold in it["sells"].items() if it["slot"] is not None else ():
            if sold < min_sell:
                continue
            for b in buys:
                if b is it or abs(b["slot"] - it["slot"]) > SLOTS:
                    continue
                for wallet, amount in b["buys"].items():
                    if wallet == seller or not _person(kinds, wallet) or amount <= 0:
                        continue
                    paid, how, unread = _paid(items, seller, b, wallet, mint)
                    nearby.setdefault((b["n"], wallet), {}).setdefault(seller, (it, sold))
                    old = links.get((b["n"], wallet))
                    if old is None or rank[paid] > rank[old["paid"]]:
                        links[(b["n"], wallet)] = {"sell": it, "seller": seller, "sold": sold, "buy": b,
                                                   "wallet": wallet, "bought": amount, "amount": min(amount, sold),
                                                   "paid": paid,
                                                   "how": how if paid is None else None, "unread": unread,
                                                   "payer": how if paid is True else None}
    out["links"] = [dict(k, sells_near=nearby[key]) for key, k in links.items()]
    return out


def _shared_funder(find, is_busy, c, creator):
    """The seller, of the candidate's sellers in order, when a receiver's first funder is that seller or the creator,
    or the first funder of either that isn't busy; None when none, but a funder that could have matched couldn't be
    found; False otherwise."""
    missing = []

    def first(wallet):
        try:
            return find(wallet)
        except pool_wash.FunderNotFound:
            missing.append(wallet)
            return None

    for seller in c["sellers"]:
        direct = {seller, creator} - {None}
        linked = direct | {first(a) for a in direct} - {None}
        for wallet in c["receivers"]:
            f = first(wallet)
            if f in direct or f in linked and not is_busy(f):
                return seller
    return None if missing else False


def check(txs, mint, kinds, supply, rows=None, creator=None, funder=None, busy=None, holding=None, read_until=None,
          seconds=SECONDS, read_cap=READ_CAP, clock=time.monotonic):
    """(found or None, couldn't-check lines). supply: the launch denominator (solana_check.launch_supply).
    funder(wallet) -> its first funder or None, raising pool_wash.FunderNotFound when it can't be found;
    busy(wallet) -> True when it has BUSY_SIGS signatures or more (an exchange, a faucet, a bot), required with
    funder: a busy funder never links; holding(wallet) -> the coin it holds now (ui). read_until: the time up to
    which the launch window was read in full; earlier than WINDOW_S after trading opened makes the counts floors."""
    if funder is not None and busy is None:
        raise TypeError("funder needs busy: a busy funder must never link")
    s = scan(txs, mint, kinds, rows, min_sell=MIN_SELL * (supply or 0))
    if not supply or s["open"] is None:
        return None, []
    if s["open"]["time"] is None:
        return None, [NO_OPEN]
    start = s["open"]["time"]
    complete = read_until is None or read_until >= start + WINDOW_S
    budget = _Budget(seconds, read_cap, clock)
    cache, busy_cache = {}, {}

    def first_funder(wallet):
        if wallet not in cache:
            cache[wallet] = budget(funder, wallet)
        return cache[wallet]

    def is_busy(wallet):
        if wallet not in busy_cache:
            busy_cache[wallet] = budget(busy, wallet)
        return busy_cache[wallet]

    def shared(c):
        seller = _shared_funder(first_funder, is_busy, c, creator)
        if not seller:
            return seller
        if "link" in c and not c["base"] and seller != c["link"]["seller"]:
            it, sold = c["link"]["sells_near"][seller]
            c["link"] = dict(c["link"], seller=seller, sell=it, sold=sold, amount=min(c["link"]["bought"], sold))
            c["amount"] = c["link"]["amount"]
        return True

    same = [{"sellers": [p["seller"]], "receivers": p["receivers"], "amount": sum(p["receivers"].values()),
             "base": True, "shared": "unchecked", "pair": p} for p in s["pairs"]]
    near = [{"sellers": [k["seller"]] + [w for w in k["sells_near"] if w != k["seller"]],
             "receivers": {k["wallet"]: k["amount"]}, "amount": k["amount"], "base": k["paid"] is True,
             "shared": "unchecked", "link": k} for k in s["links"] if k["paid"] is not None]
    lines, out_of_reads = [], False
    for cands, no_funder, not_found, cant in ((same, NO_FUNDER_SAME, NOT_FOUND, CANT),
                                              (near, NO_FUNDER, NOT_FOUND_BUYERS, CANT_PAID)):
        if funder is not None and not out_of_reads:
            try:
                _settle(cands, supply, shared)
            except TimeoutError:
                out_of_reads = True
        if _fires(cands, supply):
            if cands is same:
                return _found_same(s, cands, supply, start, complete, holding, budget), []
            return _found_near(s, cands, supply, start, complete, holding, budget), []
        if out_of_reads and _could(cands, supply, ("unchecked",)):
            lines.append(cant)
        elif funder is None and _could(cands, supply, ("unchecked",)):
            lines.append(no_funder)
        elif _could(cands, supply, ("missing",)):
            lines.append(not_found)
    unread = {(k["buy"]["n"], k["wallet"]): k["amount"] for k in s["links"] if k["how"] == "read"}
    unordered = {(k["buy"]["n"], k["wallet"]): k["amount"] for k in s["links"] if k["how"] == "order"}
    unread_txs = {n for k in s["links"] if k["how"] == "read" for n in k["unread"]}
    unordered_txs = {k["buy"]["n"] for k in s["links"] if k["how"] == "order"}
    for loose, n, cands, what, rule in ((s["loose"], len(s["loose"]), same, "read", "Same-transaction handoff"),
                                        (unread, len(unread_txs), near, "read", "Paid handoff"),
                                        (unordered, len(unordered_txs), near, "order", "Paid handoff")):
        line = _loose_line(loose, n, cands, supply, what, rule)
        if line:
            lines.append(line)
    if not complete:
        read_s = int(read_until - start)
        read = f"the first {read_s} s after trading opened were" if read_s > 0 else "the creation slot was"
        lines += [f"{rule}: only {read} read, so later sells weren't checked."
                  for rule in ("Same-transaction handoff", "Paid handoff")]
    return None, lines


def _held(wallets, holding, budget, supply):
    if holding is None:
        return None
    try:
        return sum(budget(holding, w) for w in wallets) / supply
    except (RuntimeError, OSError, TimeoutError):
        return None


def _found_same(s, cands, supply, start, complete, holding, budget):
    pairs = [c["pair"] for c in cands]
    wallets = sorted({a for p in pairs for a in p["receivers"]})
    handed = sum(c["amount"] for c in cands)
    return {"rule": "same_tx", "handoffs": len(pairs), "sells": len(pairs),
            "sellers": len({p["seller"] for p in pairs}),
            "receivers": len(wallets), "sold_share": min(sum(p["sold"] for p in pairs) / supply, 1.0),
            "handed_share": min(handed / supply, 1.0),
            "seconds": max(0, max((p["item"]["time"] or start) - start for p in pairs)),
            "opening_slot": all(p["item"]["slot"] == s["open"]["slot"] for p in pairs),
            "shared_funder": any(c["shared"] is True for c in cands), "exact": complete and not s["loose"],
            "held_now": _held(wallets, holding, budget, supply), "wallets": wallets, "reads": budget.reads}


def _found_near(s, cands, supply, start, complete, holding, budget):
    counted = [c for c in cands if c["base"] or c["shared"] is True]
    links = [c["link"] for c in counted]
    wallets = sorted({k["wallet"] for k in links})
    sells = {(k["sell"]["n"], k["seller"]) for k in links}
    bought, sold = _distinct(links)
    paid = [k for k in links if k["paid"] is True]
    return {"rule": "paid", "handoffs": len(links), "sells": len(sells), "sellers": len({k["seller"] for k in links}),
            "receivers": len(wallets), "sold_share": min(sold / supply, 1.0), "handed_share": min(bought / supply, 1.0),
            "seconds": max(0, max(max(k["sell"]["time"] or start, k["buy"]["time"] or start) - start for k in links)),
            "opening_slot": all(k["sell"]["slot"] == k["buy"]["slot"] == s["open"]["slot"] for k in links),
            "paid_all": len(paid) == len(links),
            "from_sell_tx": all(k["payer"] is k["sell"] for k in paid),
            "shared_funder": any(c["shared"] is True for c in counted),
            "exact": complete and not any(k["how"] for k in s["links"])
            and not (any(c["shared"] is True for c in cands) and any(c["shared"] == "unchecked" and not c["base"]
                                                                     for c in cands)),
            "held_now": _held(wallets, holding, budget, supply), "wallets": wallets, "reads": budget.reads}


def _when(found):
    return "in the opening slot" if found["opening_slot"] else f"within {max(found['seconds'], 1)} s of launch"


def _held_text(found):
    if found["held_now"] is None:
        return ""
    return (f"; {'that wallet holds' if found['receivers'] == 1 else 'those wallets hold'} "
            f"{found['held_now']:.1%} now")


def flag_text(found):
    floor = "" if found["exact"] else "at least "
    wallets = "wallet" if found["receivers"] == 1 else "wallets"
    if found["rule"] == "same_tx":
        sells = "sell" if found["handoffs"] == 1 else "sells"
        funder = "; a receiving wallet shares a funder with the seller or creator" if found["shared_funder"] else ""
        return (f"Same-transaction handoff: {floor}{found['handoffs']} {sells} handed "
                f"{floor}{found['handed_share']:.1%} of supply to {floor}{found['receivers']} other {wallets} in the "
                f"same transaction {_when(found)}{funder}{_held_text(found)}.")
    one = found["sellers"] == 1
    sold = f"{'sell' if found['sells'] == 1 else 'sells'} of {found['sold_share']:.1%}"
    bought = f"{floor}{found['receivers']} {wallets}"
    if found["paid_all"]:
        where = "" if found["from_sell_tx"] else " in this coin"
        who = (f"the seller's own transaction{'' if found['from_sell_tx'] else 's'}" if one
               else f"{found['sellers']} sellers' own transactions") + where
        head = (f"{who} paid {bought} that bought {floor}{found['handed_share']:.1%} of supply within {SLOTS} slots of "
                f"{'its' if one else 'their'} {sold}")
    else:
        seller = "the seller" if one else "the sellers"
        head = (f"{bought} paid by {seller} or sharing a funder with {seller} or creator bought "
                f"{floor}{found['handed_share']:.1%} of supply within {SLOTS} slots of {seller}'{'s' if one else ''} "
                f"{sold}")
    funder = ""
    if found["paid_all"] and found["shared_funder"]:
        funder = "; a buying wallet shares a funder with the seller or creator"
    return f"Paid handoff: {head}, {_when(found)}{funder}{_held_text(found)}."
