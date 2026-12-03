"""Bounded price-drop seller and liquidity-removal explanation."""
import collections
import time
import urllib.parse

import creator_network


DROP_WINDOW_DAYS = 7
DROP_THRESHOLD = 0.30
DUMP_SECONDS = 90
DUMP_CALL_CAP = 1_200
DUMP_LOG_CAP = 150_000


def _blank():
    return {
        "status": "unavailable",
        "calls": 0,
        "retries": 0,
        "seconds": 0.0,
        "capped": False,
        "cant_check": [],
    }


def _point(row):
    if isinstance(row, (list, tuple)):
        return float(row[0]), float(row[1]), float(row[1]), float(row[0])
    timestamp = row.get("timestamp", row.get("ts"))
    peak = row.get("high", row.get("price", row.get("close")))
    trough = row.get("low", row.get("price", row.get("close")))
    return (
        float(row.get("peak_timestamp", timestamp)), float(peak), float(trough),
        float(row.get("trough_timestamp", timestamp)),
    )


def largest_drop(points, threshold=DROP_THRESHOLD):
    rows = sorted((_point(row) for row in points), key=lambda row: row[0])
    best = None
    peak_price = 0.0
    peak_ts = None
    for timestamp, high, low, trough_timestamp in rows:
        if high > peak_price:
            peak_price = high
            peak_ts = timestamp
        if peak_price <= 0 or low < 0:
            continue
        share = (peak_price - low) / peak_price
        if best is None or share > best["drop_share"]:
            best = {
                "drop_share": share,
                "peak_ts": peak_ts,
                "trough_ts": trough_timestamp,
                "peak_price": peak_price,
                "trough_price": low,
            }
    if best is None or best["drop_share"] + 1e-12 < threshold:
        return None
    return best


def _address(topic):
    return "0x" + topic[-40:].lower()


def _log_order(log):
    return (
        int(log.get("blockNumber", "0x0"), 16),
        int(log.get("transactionIndex", "0x0"), 16),
        int(log.get("logIndex", "0x0"), 16),
    )


def aggregate_sellers(logs, pools, routers, swap_transactions, unit):
    pools = {address.lower() for address in pools}
    routers = {address.lower() for address in routers}
    swap_transactions = set(swap_transactions)
    by_tx = collections.defaultdict(list)
    for log in sorted(logs or [], key=_log_order):
        topics = log.get("topics") or []
        tx = log.get("transactionHash")
        if len(topics) < 3 or tx not in swap_transactions:
            continue
        by_tx[tx].append((_address(topics[1]), _address(topics[2]), int(log.get("data") or "0x0", 16) / unit))

    sold = collections.Counter()
    targets = pools | routers
    for transfers in by_tx.values():
        routed = collections.defaultdict(list)
        for sender, receiver, amount in transfers:
            if receiver in routers and sender not in targets and amount > 0:
                routed[receiver].append((sender, amount))
        used_routers = {
            sender for sender, receiver, _ in transfers
            if sender in routers and receiver in pools
        }
        for router in used_routers:
            for sender, amount in routed.get(router, []):
                sold[sender] += amount
        for sender, receiver, amount in transfers:
            if receiver not in pools or sender in targets or amount <= 0:
                continue
            sold[sender] += amount
    return dict(sold)


def _wallet_sets(report):
    creator = (report.get("creator") or "").lower()
    funding = report.get("creator_funding") or {}
    creator_wallets = {
        address.lower() for address in (
            creator, funding.get("funder"), funding.get("funder_of_funder"),
        ) if address
    }
    for row in (report.get("creator_network") or {}).get("related_contracts") or []:
        if row.get("address"):
            creator_wallets.add(row["address"].lower())

    launch = report.get("launch") or {}
    early = {address.lower() for address in launch.get("early_buyer_wallets") or []}
    funded = {
        address.lower()
        for cluster in report.get("clusters") or []
        for address in cluster.get("wallets") or []
    }
    upstream = {address for address in (
        (funding.get("funder") or "").lower(),
        (funding.get("funder_of_funder") or "").lower(),
    ) if address}
    funded.update(
        wallet.lower()
        for wallet, detail in (launch.get("funding_details") or {}).items()
        if (detail.get("funder") or "").lower() in upstream
    )
    return creator_wallets, early, funded


def classify_sellers(sellers, report):
    creator_wallets, early, funded = _wallet_sets(report)
    totals = {
        name: {"sold": 0.0, "seller_count": 0, "share": 0.0}
        for name in ("creator_network", "early_buyers", "funded_clusters", "other")
    }
    for wallet, amount in sellers.items():
        wallet = wallet.lower()
        if wallet in creator_wallets:
            name = "creator_network"
        elif wallet in funded:
            name = "funded_clusters"
        elif wallet in early:
            name = "early_buyers"
        else:
            name = "other"
        totals[name]["sold"] += amount
        totals[name]["seller_count"] += 1
    total = sum(row["sold"] for row in totals.values())
    for row in totals.values():
        row["share"] = row["sold"] / total if total else 0.0
    return totals


def concentration(sellers):
    amounts = sorted((float(amount) for amount in sellers.values() if amount > 0), reverse=True)
    total = sum(amounts)
    top = amounts[0] / total if total else 0.0
    top5 = sum(amounts[:5]) / total if total else 0.0
    label = ("no sellers" if not amounts else "one seller" if top >= 0.50 else
             "a few" if top5 >= 0.80 else "many sellers")
    return {"top_seller_share": top, "top5_share": top5, "label": label}


def attribute_liquidity_removals(events, creator_wallets):
    creator_wallets = {wallet.lower() for wallet in creator_wallets}
    out = []
    for event in events:
        row = dict(event)
        row["creator_network"] = (row.get("remover") or "").lower() in creator_wallets
        out.append(row)
    return out


def explain_from_data(drop, sellers, report, liquidity_removals):
    classes = classify_sellers(sellers, report)
    concentrated = concentration(sellers)
    creator_wallets, _, _ = _wallet_sets(report)
    liquidity_removals = attribute_liquidity_removals(liquidity_removals, creator_wallets)
    insider_share = sum(classes[name]["share"] for name in (
        "creator_network", "early_buyers", "funded_clusters",
    ))
    flag = None
    if insider_share >= 0.50:
        flag = (
            f"Dump by insiders: creator-network, early-buyer and funded-cluster wallets accounted for "
            f"{insider_share:.1%} of gross token sold during the largest 7-day drop."
        )
    return {
        "status": "explained",
        "drop": drop,
        "sellers": dict(sellers),
        "seller_count": len([amount for amount in sellers.values() if amount > 0]),
        "sold_total": sum(max(float(amount), 0.0) for amount in sellers.values()),
        "classes": classes,
        "concentration": concentrated,
        "liquidity_removals": liquidity_removals,
        "insider_share": insider_share,
        "flag": flag,
        "cant_check": [],
    }


def _load_price_history(cc, budget, report, head_ts):
    market = report.get("market") or {}
    pool = market.get("main_pool")
    if not pool:
        pool = next(iter(market.get("pairs_any") or []), None)
    network = (cc.CHAINS.get(report.get("chain")) or {}).get("gt")
    if not network or not pool:
        raise RuntimeError("price history is unavailable for the listed pools")
    budget._take(1)
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/{urllib.parse.quote(network)}/pools/"
        f"{urllib.parse.quote(pool)}/ohlcv/hour?aggregate=1&before_timestamp={int(head_ts) + 1}&limit=168"
    )
    data = cc.http_json(url, deadline=budget.deadline)
    rows = (((data or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    cutoff = head_ts - DROP_WINDOW_DAYS * 86400
    return [
        {
            "timestamp": row[0], "peak_timestamp": row[0],
            "trough_timestamp": min(float(row[0]) + 3599, head_ts),
            "open": row[1], "high": row[2], "low": row[3], "close": row[4],
        }
        for row in rows if len(row) >= 5 and cutoff <= float(row[0]) <= head_ts
    ]


def _block_timestamp(budget, block):
    value = budget.call("eth_getBlockByNumber", [hex(block), False])
    if not value:
        raise RuntimeError(f"block {block} was unavailable")
    return int(value["timestamp"], 16)


def _block_at(budget, timestamp, head, head_ts, block_time):
    if timestamp >= head_ts:
        return head
    lo = max(int(head - (head_ts - timestamp) / block_time * 1.5) - 1000, 0)
    hi = head
    while lo < hi:
        middle = (lo + hi) // 2
        if _block_timestamp(budget, middle) < timestamp:
            lo = middle + 1
        else:
            hi = middle
    return lo


def _logs_to_price_points(cc, logs, token, token0, head, head_ts, block_time):
    decoded = []
    for log in sorted(logs, key=_log_order):
        values = cc.words(log.get("data") or "0x")
        if log["topics"][0] == cc.POOL_TRADE[0]:
            if len(values) < 2 or not values[0] or not values[1]:
                continue
            ratio = values[1] / values[0]
        else:
            if len(values) < 3 or not values[2]:
                continue
            ratio = (values[2] / 2**96) ** 2
        price = ratio if token0 == token else 1 / ratio if ratio else 0.0
        if price > 0:
            block = int(log["blockNumber"], 16)
            timestamp = head_ts - max(head - block, 0) * block_time
            decoded.append({"timestamp": timestamp, "price": price})
    return decoded


def _load_onchain_price_history(cc, budget, report, token, head, head_ts, block_time):
    market = report.get("market") or {}
    pool = (market.get("main_pool") or "").lower()
    if not pool:
        raise RuntimeError("no listed pool was available for on-chain price history")
    start = max(head - int(DROP_WINDOW_DAYS * 86400 / block_time * 1.2) - 1000, 0)
    if len(pool) == 42:
        logs, complete = budget.logs(
            {"address": pool, "topics": [[cc.POOL_TRADE[0], cc.POOL_TRADE[2], cc.POOL_TRADE[3]]]},
            start, head, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("price-event log cap reached")
        token0_value = budget.call("eth_call", [{"to": pool, "data": "0x0dfe1681"}, "latest"])
        token0 = "0x" + token0_value[-40:].lower()
        points = _logs_to_price_points(cc, logs, token, token0, head, head_ts, block_time)
    elif len(pool) == 66:
        manager = cc.V4_POOL_MANAGERS.get(report.get("chain"))
        quote = ((market.get("pair_quote_tokens") or {}).get(pool) or "").lower()
        if not manager or not quote.startswith("0x"):
            raise RuntimeError("the v4 pool currencies were unavailable for on-chain price history")
        token0 = token if int(token, 16) < int(quote, 16) else quote
        logs, complete = budget.logs(
            {"address": manager, "topics": [cc.SWAP_V4, pool]},
            start, head, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("price-event log cap reached")
        points = _logs_to_price_points(cc, logs, token, token0, head, head_ts, block_time)
    else:
        raise RuntimeError("the main pool identifier was not an EVM pool")
    if not points:
        raise RuntimeError("on-chain price events were unavailable for the last 7 days")
    return [point for point in points if point["timestamp"] >= head_ts - DROP_WINDOW_DAYS * 86400]


def _swap_transactions(cc, budget, report, start, end):
    market = report.get("market") or {}
    pools = {address.lower() for address in market.get("pairs") or []}
    v4_ids = {address.lower() for address in market.get("pairs_any") or [] if len(address) == 66}
    hashes = set()
    if pools:
        logs, complete = budget.logs(
            {"address": sorted(pools), "topics": [[cc.POOL_TRADE[1], cc.POOL_TRADE[2], cc.POOL_TRADE[3]]]},
            start, end, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("swap log cap reached")
        hashes.update(log.get("transactionHash") for log in logs if log.get("transactionHash"))
    manager = cc.V4_POOL_MANAGERS.get(report.get("chain"))
    if manager and v4_ids:
        logs, complete = budget.logs(
            {"address": manager, "topics": [cc.SWAP_V4, sorted(v4_ids)]},
            start, end, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("swap log cap reached")
        hashes.update(log.get("transactionHash") for log in logs if log.get("transactionHash"))
    return hashes, pools, v4_ids, manager


def _tx_senders(budget, hashes):
    hashes = sorted(set(hashes))
    txs = budget.batch([("eth_getTransactionByHash", [tx]) for tx in hashes]) if hashes else []
    return {tx: ((row or {}).get("from") or "").lower() for tx, row in zip(hashes, txs)}


def _liquidity_removals(cc, budget, report, token, start, end, unit, pools, v4_ids, manager):
    events = []
    if pools:
        logs, complete = budget.logs(
            {"address": sorted(pools), "topics": [[cc.BURN_V2, cc.BURN_V3]]},
            start, end, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("liquidity-removal log cap reached")
        senders = _tx_senders(budget, [log.get("transactionHash") for log in logs])
        token0_values = budget.batch([
            ("eth_call", [{"to": pool, "data": "0x0dfe1681"}, "latest"])
            for pool in sorted(pools)
        ]) if pools else []
        token0 = {
            pool: "0x" + value[-40:].lower()
            for pool, value in zip(sorted(pools), token0_values) if value
        }
        for log in logs:
            values = cc.words(log.get("data") or "0x")
            if len(values) < 2:
                continue
            amount0, amount1 = values[-2:] if log["topics"][0] == cc.BURN_V3 else values[:2]
            size = (amount0 if token0.get(log["address"].lower()) == token else amount1) / unit
            if size <= 0:
                continue
            tx = log.get("transactionHash")
            events.append({
                "pool": log["address"].lower(), "remover": senders.get(tx, ""),
                "size": size, "unit": report.get("symbol") or "tokens", "transaction": tx,
            })
    if manager and v4_ids:
        logs, complete = budget.logs(
            {"address": manager, "topics": [cc.MODIFY_V4, sorted(v4_ids)]},
            start, end, cap=DUMP_LOG_CAP,
        )
        if not complete:
            raise RuntimeError("liquidity-removal log cap reached")
        removed = [log for log in logs if len(cc.words(log.get("data") or "0x")) >= 3
                   and cc.i256("0x" + cc.word_u256(cc.words(log["data"])[2])) < 0]
        senders = _tx_senders(budget, [log.get("transactionHash") for log in removed])
        for log in removed:
            delta = cc.i256("0x" + cc.word_u256(cc.words(log["data"])[2]))
            tx = log.get("transactionHash")
            events.append({
                "pool": log["topics"][1].lower(), "remover": senders.get(tx, ""),
                "size": -delta, "unit": "liquidity units", "transaction": tx,
            })
    return events


def _run_evm(cc, report, token, head, unit, budget):
    head_ts = _block_timestamp(budget, head)
    reference = max(head - 1000, 0)
    reference_ts = _block_timestamp(budget, reference) if reference < head else head_ts
    block_time = (head_ts - reference_ts) / max(head - reference, 1)
    block_time = block_time if block_time > 0 else 1.0
    history = []
    try:
        history = _load_price_history(cc, budget, report, head_ts)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        history = _load_onchain_price_history(
            cc, budget, report, token, head, head_ts, block_time,
        )
    if not history:
        raise RuntimeError("price history returned no prices for the last 7 days")
    drop = largest_drop(history)
    if drop is None:
        return {"status": "no_drop", "cant_check": []}

    start = _block_at(budget, drop["peak_ts"], head, head_ts, block_time)
    end = _block_at(budget, drop["trough_ts"], head, head_ts, block_time)
    end = max(end, start)
    swaps, pools, v4_ids, manager = _swap_transactions(cc, budget, report, start, end)
    token_logs, complete = budget.logs(
        {"address": token, "topics": [cc.TRANSFER]}, start, end, cap=DUMP_LOG_CAP,
    )
    if not complete:
        raise RuntimeError("token transfer log cap reached")
    routers = creator_network._router_addresses(cc, report.get("chain"))
    pool_targets = set(pools) | ({manager.lower()} if manager and v4_ids else set())
    sellers = aggregate_sellers(token_logs, pool_targets, routers, swaps, unit)
    removals = _liquidity_removals(
        cc, budget, report, token, start, end, unit, pools, v4_ids, manager,
    )
    drop.update({"peak_block": start, "trough_block": end})
    return explain_from_data(drop, sellers, report, removals)


def _failure_reason(error):
    if isinstance(error, creator_network.CallCapReached):
        return "call cap reached"
    if isinstance(error, TimeoutError):
        return "deadline reached"
    text = str(error).strip()
    return text[:160] if text else type(error).__name__


def add_evm_dump_explainer(cc, rpc, report, token, head, unit, clock=time.monotonic):
    started = clock()
    state = _blank()
    report["dump_explainer"] = state
    budget = creator_network.BudgetRpc(
        rpc, started + DUMP_SECONDS, DUMP_CALL_CAP, state, clock=clock,
    )
    try:
        result = _run_evm(cc, report, token, head, unit, budget)
        result.update({
            "calls": state["calls"], "retries": state["retries"], "capped": state["capped"],
        })
        report["dump_explainer"] = result
        if result.get("flag"):
            report.setdefault("extra_flags", []).append(result["flag"])
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError, TimeoutError) as error:
        state["cant_check"] = [f"couldn't check dump sellers: {_failure_reason(error)}"]
    finally:
        result = report["dump_explainer"]
        result["seconds"] = round(max(clock() - started, 0.0), 3)
        result.setdefault("calls", state["calls"])
        result.setdefault("retries", state["retries"])
        result["capped"] = result.get("capped", False) or state["capped"]
    return report["dump_explainer"]


def add_solana_dump_explainer(report):
    report["dump_explainer"] = {
        "status": "unavailable",
        "cant_check": ["couldn't check on Solana: dump sellers"],
        "calls": 0,
        "retries": 0,
        "seconds": 0.0,
        "capped": False,
    }
    return report["dump_explainer"]


def _pct(value):
    return f"{value:.0%}"


def _when(timestamp):
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(timestamp))


def _liquidity_text(events):
    if not events:
        return "no liquidity removed"
    if len(events) == 1:
        event = events[0]
        who = "creator network" if event.get("creator_network") else "another wallet"
        return f"liquidity removed: {event['size']:,.4g} {event['unit']} by {who}"
    network = sum(1 for event in events if event.get("creator_network"))
    largest = max(events, key=lambda event: event.get("size", 0))
    who = "creator network" if largest.get("creator_network") else "another wallet"
    return (f"{len(events)} liquidity removals ({network} by creator network); largest "
            f"{largest['size']:,.4g} {largest['unit']} by {who}")


def card_lines(report):
    result = report.get("dump_explainer") or {}
    if result.get("cant_check"):
        return []
    if result.get("status") == "no_drop":
        return ["Dump explained: no drop of 30%+ in the last 7 days"]
    if result.get("status") != "explained":
        return []
    drop = result["drop"]
    classes = result["classes"]
    count = result["seller_count"]
    return [
        f"Dump explained: -{drop['drop_share']:.0%} from {_when(drop['peak_ts'])} to "
        f"{_when(drop['trough_ts'])}; {count} seller{'s' if count != 1 else ''}; "
        f"early buyers {_pct(classes['early_buyers']['share'])} of sold, creator network "
        f"{_pct(classes['creator_network']['share'])}, funded clusters "
        f"{_pct(classes['funded_clusters']['share'])}, others {_pct(classes['other']['share'])}; "
        f"{result['concentration']['label']}; {_liquidity_text(result['liquidity_removals'])}."
    ]
