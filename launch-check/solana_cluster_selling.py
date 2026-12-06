"""CREATOR_CLUSTER_SELLING on Solana: wallets the creator or a wallet that paid it paid SOL around launch that bought,
hold or sold the coin. Same rule and wording as the EVM check (cluster_selling.assess and flag_text) except who the
roots are (PAID_BY); only the data differs.

Trace: the creator and up to MAX_EXTRA_ROOTS wallets that paid it SOL, most-paid first: those that sent it plain
transfers inside the window up to launch (a later payer is a tip, donor or client, not its side) and the one that paid
it in its first transaction, which is always traced. A root with more than MAX_ROOT_WINDOW_TXS transactions inside the
window is not traced: serial deployers are busy for life, so the cap counts the window, not the wallet's whole
history. A send counts when it is a System-program transfer of MIN_LAMPORTS or more from the root, in a transaction
that calls nothing but the System, Compute Budget and Memo programs (so pump.fun creator rewards, fees, tips inside
swaps and migrations drop out) or in which the receiver co-signs and buys the coin (fund-and-buy in one transaction),
to an on-curve wallet that is empty or System-owned. Each paid wallet's trades come from the history of its associated
token account for the mint, counted by owner: a buy is the wallet gaining coin while an off-curve owner (a curve, pool
or route) loses it; a sell is the reverse. Every read is charged against a CREDIT_CAP-credit Helius budget; when it
runs out the check says so.
"""
import socket
import time

import cluster_selling
from cluster_selling import LABEL
import solana_check

MIN_LAMPORTS = 3_000_000  # 0.003 SOL, above a token account's rent (0.00203928 SOL): account-opening payments drop out
MAX_ROOT_WINDOW_TXS = 500
PAID_BY = "the creator or a wallet that paid it"  # roots are payers of the creator, not only its first-tx funder
MAX_EXTRA_ROOTS = 3  # wallets that paid the creator, most-paid first; Proxima-style creators are paid by 10+ at once
CREDIT_CAP = 600
TRACE_SECONDS = 120
SINGLE_READS_MAX = 10  # a token account with this many transactions or fewer is read one transaction at a time
MAX_WALLET_PAGES = 3   # 100 transactions a page: a drip seller's later sells are cut short
PAGE = 100
LAST_INDEX = 1 << 31
CREDITS = {"getTransactionsForAddress": 10, "getProgramAccounts": 10}  # everything else costs 1
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
PLAIN_PROGRAMS = {
    solana_check.SYSTEM,
    "ComputeBudget111111111111111111111111111111",
    "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
    "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
}
NO_HELIUS = f"{LABEL}: couldn't check: tracing the creator's sends on Solana needs a Helius RPC."
OUT_OF_CREDITS = (f"{LABEL}: couldn't finish: the {CREDIT_CAP}-credit Helius budget for this check ran out, so the "
                  "linked count is a floor.")
OUT_OF_TIME = f"{LABEL}: couldn't finish the creator/funder trace (time ran out), so the linked count is a floor."
NO_HISTORY_METHOD = (f"{LABEL}: couldn't check: tracing the creator's sends needs a Helius plan with "
                     "getTransactionsForAddress.")
REQUEST_TIMED_OUT = (f"{LABEL}: couldn't finish the creator/funder trace (an RPC request timed out before the "
                     f"{TRACE_SECONDS} s limit), so the linked count is a floor.")


def _no_history_method(error):
    message = str(error).lower()
    return message.startswith("gettransactionsforaddress") and any(
        term in message for term in ("-32601", "method not found", "not available", "does not exist", "plan"))


class BadReply(Exception):
    """An RPC reply that isn't the shape the method documents."""


def _page(method, reply):
    """A getTransactionsForAddress page: {"data": [objects], "paginationToken": ...}."""
    reply = {} if reply is None else reply
    if not isinstance(reply, dict):
        raise BadReply(method)
    data = reply.get("data") or []
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise BadReply(method)
    for tx in data:
        _check_tx(method, tx)
    return data, reply.get("paginationToken")


def _check_tx(method, tx):
    """meta, when present, is an object; its innerInstructions a list of objects whose instructions are a list."""
    meta = tx.get("meta")
    if meta is None:
        return
    inner = meta.get("innerInstructions") if isinstance(meta, dict) else ()
    if inner is None:
        return
    if not isinstance(inner, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("instructions") or [], list) for x in inner):
        raise BadReply(method)


def _checked_accounts(call):
    """call, with each getMultipleAccounts reply checked: {"value": [object or null per address asked]}."""
    def checked(method, params):
        reply = call(method, params)
        value = reply.get("value") if isinstance(reply, dict) else None
        if (not isinstance(value, list) or len(value) != len(params[0])
                or any(a is not None and not isinstance(a, dict) for a in value)):
            raise BadReply(method)
        return reply
    return checked


def _rows(method, reply):
    """A list of objects (getSignaturesForAddress)."""
    reply = [] if reply is None else reply
    if not isinstance(reply, list) or any(not isinstance(x, dict) for x in reply):
        raise BadReply(method)
    return reply


class OutOfCredits(RuntimeError):
    pass


class Budget:
    def __init__(self, call, cap, deadline, clock):
        self._call, self.cap, self.deadline, self.clock = call, cap, deadline, clock
        self.credits = self.calls = 0

    def __call__(self, method, params):
        cost = CREDITS.get(method, 1)
        if self.credits + cost > self.cap:
            raise OutOfCredits(method)
        if self.clock() >= self.deadline:
            raise TimeoutError(method)
        self.credits += cost
        self.calls += 1
        return self._call(method, params, deadline=self.deadline)


def _instructions(tx):
    out = list(((tx.get("transaction") or {}).get("message") or {}).get("instructions") or [])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        out.extend(inner.get("instructions") or [])
    return [i for i in out if isinstance(i, dict)]


def _key(tx, missing):
    """(slot, index in the slot). A plain getTransaction reply has no index: a send reads it as the slot's first
    transaction and a receipt as its last, so a same-slot fund-then-buy bundle still counts as paid first."""
    index = tx.get("transactionIndex")
    return (tx.get("slot") or 0, missing if index is None else index)


def _is_program(address):
    try:
        return not solana_check.on_curve(solana_check.b58decode(address))
    except ValueError:
        return False


def _signers(tx):
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    return {k.get("pubkey") for k in keys if isinstance(k, dict) and k.get("signer")}


def _buys(deltas, wallet):
    """The wallet gained coin while an off-curve owner (a curve, pool or route) lost some."""
    return deltas.get(wallet, 0.0) > 0 and any(v < 0 for o, v in deltas.items() if o != wallet and _is_program(o))


def plain_sends(txs, root, mint=None):
    """SOL the root sent: rows of to, value (lamports), ts and block ((slot, index)). A transfer counts in a
    transaction that calls only plain programs, or, in one that calls others, when its receiver signs that transaction
    and buys the coin in it (fund-and-buy in one go; pump.fun rewards and fees have no such receiver)."""
    rows = []
    for tx in txs:
        instructions = _instructions(tx)
        plain = all(i.get("programId") in PLAIN_PROGRAMS for i in instructions)
        signers = deltas = None
        for i in instructions:
            parsed = i.get("parsed") if isinstance(i.get("parsed"), dict) else {}
            info = parsed.get("info") or {}
            to = info.get("destination")
            if not (i.get("programId") == solana_check.SYSTEM and parsed.get("type") == "transfer"
                    and info.get("source") == root and to):
                continue
            if not plain:
                if mint is None:
                    continue
                if signers is None:
                    signers, deltas = _signers(tx), solana_check.owner_deltas(tx, mint)
                if to not in signers or not _buys(deltas, to):
                    continue
            rows.append({"to": to, "value": int(info.get("lamports") or 0),
                         "ts": tx.get("blockTime") or 0, "block": _key(tx, -1)})
    return rows


def wallet_trades(txs, wallet, mint, recent_from_ts):
    """The wallet's row for cluster_selling.assess ([buys, bought, sells, sold, sells and sold since recent_from_ts,
    last sell time]) and the (slot, index) it first got the coin, from transactions touching its token account."""
    row, first = [0, 0.0, 0, 0.0, 0, 0.0, None], None
    for tx in sorted(txs, key=lambda tx: _key(tx, LAST_INDEX)):
        d = solana_check.owner_deltas(tx, mint)
        x = d.get(wallet, 0.0)
        if not x:
            continue
        ts = tx.get("blockTime") or 0
        if x > 0:
            first = first or _key(tx, LAST_INDEX)
            if _buys(d, wallet):
                row[0] += 1
                row[1] += x
        elif any(v > 0 for o, v in d.items() if o != wallet and _is_program(o)):
            row[2] += 1
            row[3] += -x
            if ts >= recent_from_ts:
                row[4] += 1
                row[5] += -x
            row[6] = ts if row[6] is None else max(row[6], ts)
    return row, first


def _first_funder(call, creator):
    """(wallet, lamports) of the System transfer that paid the creator in its first transaction, or None."""
    data, _ = _page("getTransactionsForAddress", call("getTransactionsForAddress", [creator, {
        "transactionDetails": "full", "sortOrder": "asc", "limit": 1, "encoding": "jsonParsed",
        "maxSupportedTransactionVersion": 1, "filters": {"status": "succeeded"}}]))
    if not data:
        return None
    for i in _instructions(data[0]):
        info = (i.get("parsed") or {}).get("info") or {} if isinstance(i.get("parsed"), dict) else {}
        source = info.get("source")
        if (i.get("programId") == solana_check.SYSTEM and info.get("destination") == creator and source
                and source != creator and not _is_program(source)):
            return source, int(info.get("lamports") or 0)
    return None


def paid_in(txs, wallet):
    """Wallet -> lamports it sent `wallet` in plain System transfers of MIN_LAMPORTS or more."""
    out = {}
    for tx in txs:
        instructions = _instructions(tx)
        if any(i.get("programId") not in PLAIN_PROGRAMS for i in instructions):
            continue
        for i in instructions:
            parsed = i.get("parsed") if isinstance(i.get("parsed"), dict) else {}
            info = parsed.get("info") or {}
            source, lamports = info.get("source"), int(info.get("lamports") or 0)
            if (i.get("programId") == solana_check.SYSTEM and parsed.get("type") == "transfer"
                    and info.get("destination") == wallet and source and source != wallet
                    and lamports >= MIN_LAMPORTS and not _is_program(source)):
                out[source] = out.get(source, 0) + lamports
    return out


def pick_roots(payers, funded_by):
    """Up to MAX_EXTRA_ROOTS wallets that paid the creator, most-paid first, the first-transaction funder always among
    them, ranked by the most it paid (in that first transaction or before launch)."""
    amounts = dict(payers)
    if funded_by:
        amounts[funded_by[0]] = max(amounts.get(funded_by[0], 0), funded_by[1])
    ranked = sorted(amounts, key=lambda w: (-amounts[w], w))
    if not funded_by or funded_by[0] in ranked[:MAX_EXTRA_ROOTS]:
        return ranked[:MAX_EXTRA_ROOTS]
    return ranked[:MAX_EXTRA_ROOTS - 1] + [funded_by[0]]


def _window_txs(call, root, lo, hi):
    """The root's transactions between lo and hi (None when there are more than MAX_ROOT_WINDOW_TXS) and how many
    there are."""
    filters = {"blockTime": {"gte": lo, "lte": hi}, "status": "succeeded"}
    sigs, _ = _page("getTransactionsForAddress", call("getTransactionsForAddress", [root, {
        "transactionDetails": "signatures", "sortOrder": "asc", "limit": 1000, "filters": filters}]))
    count = len(sigs)
    if count > MAX_ROOT_WINDOW_TXS:
        return None, count
    out, token = [], None
    for _ in range(-(-count // PAGE)):
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": PAGE, "encoding": "jsonParsed",
                "maxSupportedTransactionVersion": 1, "filters": filters}
        if token:
            opts["paginationToken"] = token
        data, token = _page("getTransactionsForAddress", call("getTransactionsForAddress", [root, opts]))
        out += data
        if not token:
            break
    return out, count


def _token_account_txs(call, account):
    """Transactions touching a token account, oldest first, and whether the read was cut short."""
    sigs = [s for s in _rows("getSignaturesForAddress", call("getSignaturesForAddress", [account, {"limit": 1000}]))
            if not s.get("err")]
    if not sigs:
        return [], False
    opts = {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
    if len(sigs) <= SINGLE_READS_MAX:
        out = []
        for s in reversed(sigs):
            tx = call("getTransaction", [s["signature"], opts])
            if tx is not None and not isinstance(tx, dict):
                raise BadReply("getTransaction")
            if tx:
                _check_tx("getTransaction", tx)
            out += [tx] if tx else []
        return out, False
    out, token = [], None
    for _ in range(MAX_WALLET_PAGES):
        page_opts = dict(opts, transactionDetails="full", sortOrder="asc", limit=PAGE,
                         filters={"status": "succeeded"})
        if token:
            page_opts["paginationToken"] = token
        data, token = _page("getTransactionsForAddress", call("getTransactionsForAddress", [account, page_opts]))
        out += data
        if not token:
            return out, False
    return out, True


def _say_short(result, whose, txs, count):
    """Pages can come back short while a pagination token remains; the window is then only partly read."""
    if txs is not None and len(txs) < count:
        result["cant_check"].append(f"{LABEL}: couldn't check all of {whose} window pages came back short "
                                    f"({len(txs):,} of {count:,} transactions read), so the linked count is a floor.")


def _busy(count):
    more = "+" if count >= 1000 else ""
    return f"{count:,}{more} transactions between 48 h before launch and 24 h after (over {MAX_ROOT_WINDOW_TXS})"


def _count(n, noun):
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def add_solana_cluster_selling(call, url, r, mint, token_program, supply, now=None, clock=time.monotonic):
    """Trace, assess and (when it fires) add the flag to r["extra_flags"]. Returns r["cluster_selling"]; a failure or
    a spent budget is a cant_check line, never silence."""
    started = clock()
    now = time.time() if now is None else now
    result = {"funded": 0, "fires": False, "calls": 0, "credits": 0, "seconds": 0.0, "capped": False, "notes": [],
              "cant_check": []}
    r["cluster_selling"] = result
    launch = r.get("launch") or {}
    creator = r.get("creator")
    if not creator:
        result["cant_check"].append(cluster_selling.NO_ROOT)
        return result
    if launch.get("ts") is None:
        result["cant_check"].append(cluster_selling.NO_LAUNCH)
        return result
    if "helius" not in (url or "").lower():
        result["cant_check"].append(NO_HELIUS)
        return result
    budget = Budget(call, CREDIT_CAP, started + TRACE_SECONDS, clock)
    t0 = launch["ts"]
    lo, hi = t0 - cluster_selling.WINDOW_BEFORE_S, t0 + cluster_selling.WINDOW_AFTER_S
    early = set(launch.get("early_buyer_wallets") or [])
    people, rows, first, balances = {}, {}, {}, {}
    cut_short = 0
    try:
        funded_by = _first_funder(budget, creator)
        sent, traced, payers = [], 0, {}
        txs, count = _window_txs(budget, creator, lo, hi)
        _say_short(result, "the creator's sends: its", txs, count)
        if txs is None:
            result["cant_check"].append(f"{LABEL}: couldn't check: the creator's own sends weren't traced: "
                                        f"{_busy(count)}.")
        else:
            sent += plain_sends(txs, creator, mint)
            traced += 1
            payers = paid_in([tx for tx in txs if (tx.get("blockTime") or 0) <= t0], creator)
        roots = pick_roots(payers, funded_by)
        if not roots and traced:
            result["notes"].append(f"{LABEL}: the creator's funder is unknown, so only the creator was traced.")
        for root in roots:
            txs, count = _window_txs(budget, root, lo, hi)
            _say_short(result, "the sends of a wallet that paid the creator: its", txs, count)
            if txs is None:
                result["notes"].append(f"{LABEL}: a wallet that paid the creator has {_busy(count)}, so its sends "
                                       "weren't traced.")
                continue
            sent += plain_sends(txs, root, mint)
            traced += 1
        if not traced and not result["cant_check"]:
            result["cant_check"].append(cluster_selling.NO_ROOT)
        roots = {creator, *roots}
        paid = {w: b for w, b in cluster_selling.funded_recipients(sent, lo, hi, roots, MIN_LAMPORTS).items()
                if w != mint and not _is_program(w)}
        kinds = solana_check.account_kinds(_checked_accounts(budget), sorted(paid))
        people = {w: b for w, b in paid.items() if kinds.get(w) == "person"}
        result["funded"] = len(people)
        mint_ata = solana_check.b58decode(mint)
        program = solana_check.b58decode(token_program or "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
        for wallet in sorted(people, key=lambda w: people[w]):
            ata = solana_check.pda([solana_check.b58decode(wallet), program, mint_ata], ATA_PROGRAM)
            txs, capped = _token_account_txs(budget, ata)
            if not txs:
                continue
            rows[wallet], got = wallet_trades(txs, wallet, mint, now - 86400)
            if got is not None:
                first[wallet] = got
            cut_short += capped
            balances[wallet] = solana_check.holding(budget, wallet, mint)
    except OutOfCredits:
        result["capped"] = True
        result["cant_check"].append(OUT_OF_CREDITS)
    except BadReply as error:
        result["cant_check"].append(f"{LABEL}: couldn't finish the creator/funder trace (a {error} reply had an "
                                    "unexpected shape), so the linked count is a floor.")
    except (TimeoutError, socket.timeout):  # socket.timeout isn't TimeoutError on Python 3.9
        result["capped"] = True
        result["cant_check"].append(OUT_OF_TIME if clock() >= budget.deadline else REQUEST_TIMED_OUT)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        if _no_history_method(error):
            result["cant_check"].append(NO_HISTORY_METHOD)
        else:
            result["cant_check"].append(f"{LABEL}: couldn't finish the creator/funder trace ({type(error).__name__}).")
    trades = cluster_selling.TradeStats(set(), 0)
    trades.rows, trades.first_receive = rows, first
    found = cluster_selling.assess(people, trades, balances, supply, early)
    result.update(found)
    if cut_short:
        result["notes"].append(f"{LABEL}: {_count(cut_short, 'linked wallet')} had more than "
                               f"{MAX_WALLET_PAGES * PAGE} coin transactions; only the first {MAX_WALLET_PAGES * PAGE} "
                               "were read, so their sells are a floor.")
    if found["paid_after"]:
        result["notes"].append(f"{LABEL}: {_count(found['paid_after'], 'more wallet')} got the coin before the "
                               "creator's side paid them (a giveaway, KOL payment or wage looks like this), so they "
                               "aren't counted.")
    if found["fires"]:
        last = found["recent"]["last_block"]
        age = max(now - last, 0) if last is not None else None
        span = max(last - t0, 0) if last is not None else None
        r.setdefault("extra_flags", []).append(cluster_selling.flag_text(found, age, span, PAID_BY))
    result["calls"], result["credits"] = budget.calls, budget.credits
    result["seconds"] = round(max(clock() - started, 0.0), 3)
    return result
