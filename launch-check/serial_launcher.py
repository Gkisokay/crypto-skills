"""Always-on EVM serial-launcher discovery through Agora or trace_filter."""
import datetime
import json
import os
import tempfile
import time
import urllib.request
from pathlib import Path


SERIAL_MIN = 3
SERIAL_MAX_NEW_CREATORS = 150
SERIAL_MAX_SECONDS = 120
SERIAL_OUTGOING_CAP = 300
SERIAL_RECIPIENT_CAP = 50
SOURCE_FUNDING_SECONDS = 30
WINDOW_7D = 7 * 86400
WINDOW_30D = 30 * 86400
AGORA_LIST = "https://www.agoradex.app/api/tokens?sort={sort}&launchpad=all&limit=200&offset={offset}"
AGORA_TOKEN = "https://www.agoradex.app/api/tokens/{address}?range=1h"
UA = {"User-Agent": "launch-check/0.1 (+https://github.com/Gkisokay/crypto-skills)"}
NO_PROVIDER = ("Serial-launcher check: no launch index for this chain "
               "(needs Agora on Elysium or a trace_filter RPC); not checked.")
NO_SOURCES = "Serial-launcher check: couldn't trace an eligible funding source for this launch; not checked."
TOTAL_SUPPLY = "0x18160ddd"
SYMBOL = "0x95d89b41"
TOKEN0 = "0x0dfe1681"


def _blank(provider):
    return {
        "sources": [],
        "siblings_7d": 0,
        "siblings_30d": 0,
        "examples": [],
        "traced": 0,
        "total": 0,
        "partial": False,
        "provider": provider,
        "cached": 0,
        "malformed": 0,
    }


def _remaining(stop):
    left = stop - time.monotonic()
    if left <= 0:
        raise TimeoutError("serial-launcher deadline reached")
    return left


def cache_path(chain, cache_dir=None):
    root = cache_dir or os.environ.get("LAUNCH_CHECK_CACHE")
    base = Path(root).expanduser() if root else Path.home() / ".cache" / "launch-check"
    return base / f"serial-{chain}.json"


def _load_cache(path):
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("cache is not an object")
        return {
            "tokens": data.get("tokens") if isinstance(data.get("tokens"), dict) else {},
            "creators": data.get("creators") if isinstance(data.get("creators"), dict) else {},
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {"tokens": {}, "creators": {}}


def _save_cache(path, cache):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cache, f, separators=(",", ":"), sort_keys=True)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _http_json(url, deadline=None):
    timeout = min(30, _remaining(deadline)) if deadline is not None else 30
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as response:
        return json.load(response)


def _fetch(fetch_json, url, stop):
    _remaining(stop)
    try:
        return fetch_json(url, deadline=stop)
    except TypeError:
        return fetch_json(url)


def _created(value):
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 10_000_000_000 else float(value)
    if isinstance(value, str):
        try:
            return _created(float(value))
        except ValueError:
            try:
                return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
    return 0.0


def _rows(page):
    if isinstance(page, list):
        return page
    if not isinstance(page, dict):
        return []
    rows = page.get("tokens") or page.get("data") or page.get("results") or []
    if isinstance(rows, dict):
        rows = rows.get("tokens") or rows.get("data") or []
    return rows if isinstance(rows, list) else []


def _detail_creator(detail):
    if not isinstance(detail, dict):
        return ""
    for row in (detail, detail.get("data"), detail.get("token")):
        if isinstance(row, dict) and row.get("creator"):
            return str(row["creator"]).lower()
    return ""


def _source_candidates(r):
    out = []
    funding = r.get("creator_funding") or {}
    for source in (funding.get("funder"), funding.get("funder_of_funder")):
        if source and source.startswith("0x") and source.lower() not in out:
            out.append(source.lower())
    clusters = r.get("clusters") or []
    if clusters:
        busiest = max(clusters, key=lambda row: len(row.get("wallets") or []))
        source = (busiest.get("funder") or "").lower()
        if source.startswith("0x") and source not in out:
            out.append(source)
    return out


def _eligible_sources(cc, rpc, r, stop):
    candidates = _source_candidates(r)
    known = cc.KNOWN_INFRA.get(r.get("chain"), {})
    eligible = []
    nonce_by = {
        row.get("funder"): row.get("nonce")
        for row in r.get("clusters") or []
        if row.get("funder") and row.get("nonce") is not None
    }
    need = [source for source in candidates if source not in known and source not in nonce_by]
    if need:
        values = rpc.batch(
            [("eth_getTransactionCount", [source, "latest"]) for source in need],
            deadline=stop,
        )
        nonce_by.update((source, int(value, 16)) for source, value in zip(need, values))
    for source in candidates:
        if source in known:
            r.setdefault("notes", []).append(
                f"Serial-launcher source {source} was excluded because it is known infrastructure ({known[source]})."
            )
            continue
        nonce = nonce_by.get(source, 0)
        if nonce >= cc.EXCHANGE_NONCE:
            r.setdefault("notes", []).append(
                f"Serial-launcher source {source} was excluded because it has {nonce:,} transactions "
                f"(exchange-scale is {cc.EXCHANGE_NONCE:,}+)."
            )
            continue
        eligible.append(source)
    return eligible


def _flag(serial):
    examples = ", ".join(serial.get("examples") or [])
    if serial.get("provider") == "trace_filter":
        text = (
            f"Serial launcher: a funding source sent funds to wallets that deployed "
            f"{serial['siblings_30d']} token contracts in 30 d ({serial['siblings_7d']} in 7 d)"
        )
    else:
        text = (
            f"Serial launcher: the creator's funding source also funded the creators of "
            f"{serial['siblings_30d']} other tokens in 30 d ({serial['siblings_7d']} in 7 d)"
        )
    return text + (f", e.g. {examples}" if examples else "")


def card_lines(r):
    serial = r.get("serial") or {}
    if serial.get("error"):
        return [f"Serial-launcher check: couldn't check: {serial['error']}"]
    suffix = f"; {serial.get('malformed', 0)} malformed skipped" if serial.get("malformed") else ""
    if serial.get("provider") == "trace_filter":
        status = (
            f"sampled {serial.get('traced', 0)} of {serial.get('total', 0)} funded wallets "
            f"from up to {SERIAL_OUTGOING_CAP} outgoing transfers{suffix}"
        )
    else:
        status = (
            f"checked {serial.get('traced', 0)} of {serial.get('total', 0)} active coins "
            f"(top 400 by volume and by trades, plus new coins with trades in 24 h); "
            f"{serial.get('cached', 0)} from cache; budget {SERIAL_MAX_NEW_CREATORS} new traces / "
            f"{SERIAL_MAX_SECONDS:g} s{suffix}"
        )
    if serial.get("partial") and serial.get("siblings_30d", 0) < SERIAL_MIN:
        return [
            f"Serial-launcher check (Elysium, Agora): partial: at least "
            f"{serial.get('siblings_30d', 0)} siblings found so far; {status}."
        ]
    lines = []
    if serial.get("siblings_30d", 0) >= SERIAL_MIN:
        lines.append(_flag(serial))
    prefix = "Serial-launcher check (Elysium, Agora): " if serial.get("provider") == "agora" else "Serial-launcher check: "
    lines.append(prefix + status + ("; partial." if serial.get("partial") else "."))
    return lines


def _block_times(rpc, blocks, stop):
    unique = sorted(set(blocks))
    if not unique:
        return {}
    rows = rpc.batch(
        [("eth_getBlockByNumber", [hex(block), False]) for block in unique],
        deadline=stop,
    )
    return {
        block: int((row or {}).get("timestamp", "0x0"), 16)
        for block, row in zip(unique, rows)
    }


def _block_at(rpc, target, head, head_ts, block_time_s, stop):
    lo = max(int(head - (head_ts - target) / block_time_s * 1.5) - 1000, 0)
    hi = head
    while lo < hi:
        middle = (lo + hi) // 2
        if _block_times(rpc, [middle], stop)[middle] < target:
            lo = middle + 1
        else:
            hi = middle
    return lo


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _activity(row):
    stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
    volume = stats.get("volume") if isinstance(stats.get("volume"), dict) else {}
    trades = stats.get("trades") if isinstance(stats.get("trades"), dict) else {}
    volume_24h = _number(volume.get("24h"))
    volume_7d = _number(volume.get("7d"))
    trades_24h = _number(stats.get("trades24h", row.get("trades24h", trades.get("24h"))))
    return max(volume_24h, volume_7d), trades_24h


def _candidate(row, now):
    if not isinstance(row, dict):
        return None
    token = str(row.get("address") or "").lower()
    created = _created(row.get("createdAt"))
    if not token or not created:
        return None
    if created < now - WINDOW_30D or created > now:
        return {}
    volume, trades = _activity(row)
    return {
        "address": token,
        "created": created,
        "symbol": str(row.get("symbol") or "?"),
        "volume": volume,
        "trades_24h": trades,
    }


def _agora_candidates(fetch_json, now, stop):
    candidates = {}
    malformed = 0
    for sort in ("volume", "trades"):
        for offset in (0, 200):
            rows = _rows(_fetch(fetch_json, AGORA_LIST.format(sort=sort, offset=offset), stop))
            for row in rows:
                candidate = _candidate(row, now)
                if candidate is None:
                    malformed += 1
                    continue
                if not candidate:
                    continue
                old = candidates.get(candidate["address"])
                if old is None or candidate["volume"] > old["volume"]:
                    candidates[candidate["address"]] = candidate

    offset = 0
    cutoff_24h = now - 86400
    while True:
        rows = _rows(_fetch(fetch_json, AGORA_LIST.format(sort="new", offset=offset), stop))
        if not rows:
            break
        oldest = now
        for row in rows:
            created = _created(row.get("createdAt")) if isinstance(row, dict) else 0
            if created:
                oldest = min(oldest, created)
            candidate = _candidate(row, now)
            if candidate is None:
                malformed += 1
                continue
            if not candidate:
                continue
            if candidate["created"] >= cutoff_24h and candidate["volume"] > 0 and candidate["trades_24h"] >= 20:
                old = candidates.get(candidate["address"])
                if old is None or candidate["volume"] > old["volume"]:
                    candidates[candidate["address"]] = candidate
        if oldest <= cutoff_24h:
            break
        offset += 200
    return list(candidates.values()), malformed


def _creator_funding(cc, rpc, creator, created, head, head_ts, block_time_s, stop):
    block = _block_at(rpc, created, head, head_ts, block_time_s, stop)
    first = cc.first_funder(
        rpc, creator, block, block, block_time_s,
        budget_s=_remaining(stop), lookback_days=30,
    )
    hop1 = (first or {}).get("funder")
    hop2 = None
    if hop1 and hop1.startswith("0x"):
        second_block = max(((first or {}).get("block") or block) - 1, 1)
        second = cc.first_funder(
            rpc, hop1, second_block, second_block, block_time_s,
            budget_s=_remaining(stop), lookback_days=30,
        )
        hop2 = (second or {}).get("funder")
    return {"hop1": hop1, "hop2": hop2, "how": (first or {}).get("how")}


def _ensure_source_hops(cc, rpc, r, launch_block, stop):
    funding = r.setdefault(
        "creator_funding",
        {"funder": None, "funder_of_funder": None, "how": None, "block": None},
    )
    creator = (r.get("creator") or "").lower()
    block = funding.get("block") or launch_block or (r.get("launch") or {}).get("block")
    if not creator or block is None:
        return
    source_stop = min(stop, time.monotonic() + SOURCE_FUNDING_SECONDS)
    block_time_s = (r.get("launch") or {}).get("block_time_s") or 1.0
    lookups = int(r.pop("_creator_funding_lookups", 0) or 0)
    try:
        if not funding.get("funder") and lookups < 2:
            first = cc.first_funder(
                rpc, creator, block, block, block_time_s,
                budget_s=_remaining(source_stop), lookback_days=30,
            )
            lookups += 1
            if first:
                funding.update({
                    "funder": first.get("funder"),
                    "how": first.get("how"),
                    "block": first.get("block"),
                })
        hop1 = funding.get("funder")
        if hop1 and hop1.startswith("0x") and not funding.get("funder_of_funder") and lookups < 2:
            second_block = max((funding.get("block") or block) - 1, 1)
            second = cc.first_funder(
                rpc, hop1, second_block, second_block, block_time_s,
                budget_s=_remaining(source_stop), lookback_days=30,
            )
            if second:
                funding["funder_of_funder"] = second.get("funder")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, TimeoutError) as error:
        r.setdefault("notes", []).append(
            f"Creator funding source trace stopped before hop 2 ({type(error).__name__})."
        )


def _finish(r, serial, siblings):
    siblings = sorted(siblings.values(), key=lambda row: row["created"], reverse=True)
    serial["siblings_30d"] = len(siblings)
    serial["siblings_7d"] = sum(row["created"] >= row["now"] - WINDOW_7D for row in siblings)
    serial["examples"] = [row["symbol"] for row in siblings[:3]]
    r["serial"] = serial
    if serial["siblings_30d"] >= SERIAL_MIN:
        r.setdefault("extra_flags", []).insert(0, _flag(serial))


def _agora_check(cc, rpc, r, token, head, now, stop, fetch_json, path):
    serial = _blank("agora")
    cache = _load_cache(path)
    siblings = {}
    cant = []
    try:
        current_creator = (r.get("creator") or "").lower()
        current_funding = r.get("creator_funding") or {}
        if current_creator:
            cache["tokens"][token] = {
                "creator": current_creator,
                "created": (r.get("launch") or {}).get("ts") or now,
                "symbol": r.get("symbol") or "?",
            }
            if current_funding.get("funder"):
                cache["creators"][current_creator] = {
                    "hop1": current_funding.get("funder"),
                    "hop2": current_funding.get("funder_of_funder"),
                    "how": current_funding.get("how"),
                }
        serial["sources"] = _eligible_sources(cc, rpc, r, stop)
        if not serial["sources"]:
            serial["partial"] = True
            serial["error"] = "no eligible creator or early-buyer funding source was traced"
            r["serial"] = serial
            return [NO_SOURCES]
        launches, malformed = _agora_candidates(fetch_json, now, stop)
        serial["malformed"] += malformed
        launches = [row for row in launches if row["address"] != token]
        launch_ts = (r.get("launch") or {}).get("ts") or now
        launches.sort(key=lambda row: (abs(row["created"] - launch_ts), -row["volume"], -row["created"]))
        serial["total"] = len(launches)
        head_ts = _block_times(rpc, [head], stop)[head]
        block_time_s = (r.get("launch") or {}).get("block_time_s") or 1.0
        new_creators = 0
        for row in launches:
            if time.monotonic() >= stop or new_creators >= SERIAL_MAX_NEW_CREATORS:
                serial["partial"] = True
                break
            try:
                token_cached = cache["tokens"].get(row["address"]) or {}
                creator = (token_cached.get("creator") or "").lower()
                if not creator:
                    detail = _fetch(fetch_json, AGORA_TOKEN.format(address=row["address"]), stop)
                    creator = _detail_creator(detail)
                    if not creator:
                        serial["malformed"] += 1
                        serial["partial"] = True
                        continue
                creator_cached = cache["creators"].get(creator)
                fully_cached = bool(token_cached.get("creator")) and creator_cached is not None
                if creator_cached is None:
                    new_creators += 1
                    creator_cached = _creator_funding(
                        cc, rpc, creator, row["created"], head, head_ts, block_time_s, stop
                    )
                    cache["creators"][creator] = creator_cached
                elif fully_cached:
                    serial["cached"] += 1
                cache["tokens"][row["address"]] = {
                    "creator": creator,
                    "created": row["created"],
                    "symbol": row["symbol"],
                }
                serial["traced"] += 1
                if {creator_cached.get("hop1"), creator_cached.get("hop2")} & set(serial["sources"]):
                    siblings[row["address"]] = dict(row, now=now)
            except TimeoutError:
                serial["partial"] = True
                break
        if serial["traced"] < serial["total"] or serial["malformed"]:
            serial["partial"] = True
    except TimeoutError:
        serial["partial"] = True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as e:
        serial["partial"] = True
        serial["error"] = f"Agora or RPC failed ({type(e).__name__})"
        r["serial"] = serial
        cant = ["Serial-launcher check: Agora or RPC request failed; not checked."]
    finally:
        try:
            _save_cache(path, cache)
        except OSError:
            pass
    if not serial.get("error"):
        _finish(r, serial, siblings)
    return cant


def _trace_check(cc, rpc, r, token, head, now, stop, path):
    serial = _blank("trace_filter")
    try:
        serial["sources"] = _eligible_sources(cc, rpc, r, stop)
        if not serial["sources"]:
            serial["partial"] = True
            serial["error"] = "no eligible creator or early-buyer funding source was traced"
            r["serial"] = serial
            return [NO_SOURCES]
        head_ts = _block_times(rpc, [head], stop)[head]
        block_time_s = (r.get("launch") or {}).get("block_time_s") or 1.0
        frm = _block_at(rpc, now - WINDOW_30D, head, head_ts, block_time_s, stop)
        window = {"fromBlock": hex(frm), "toBlock": hex(head), "after": 0}
        recipients = {}
        outgoing_count = 0
        first_source = serial["sources"][0]
        remaining = SERIAL_OUTGOING_CAP
        traces = rpc.call_once(
            "trace_filter",
            [dict(window, fromAddress=[first_source], count=remaining)],
            deadline=stop,
        )
        traces = list(traces or [])[:SERIAL_OUTGOING_CAP]
        source_pages = [(first_source, traces)]
        outgoing_count = len(traces)
        for source in serial["sources"][1:]:
            remaining = SERIAL_OUTGOING_CAP - outgoing_count
            if remaining <= 0:
                serial["partial"] = True
                break
            rows = rpc.call(
                "trace_filter",
                [dict(window, fromAddress=[source], count=remaining)],
                deadline=stop,
            )
            rows = list(rows or [])[:remaining]
            outgoing_count += len(rows)
            source_pages.append((source, rows))
        outgoing_count = 0
        for source, rows in source_pages:
            outgoing_count += len(rows or [])
            if outgoing_count >= SERIAL_OUTGOING_CAP:
                serial["partial"] = True
            for trace in rows or []:
                action = trace.get("action") or {}
                recipient = (action.get("to") or "").lower()
                try:
                    value = int(action.get("value", "0x0"), 16)
                except (TypeError, ValueError):
                    value = 0
                if value > 0 and recipient and recipient not in recipients:
                    recipients[recipient] = source
        selected = list(recipients)[:SERIAL_RECIPIENT_CAP]
        serial["total"] = len(recipients)
        if len(recipients) > SERIAL_RECIPIENT_CAP:
            serial["partial"] = True
        created = {}
        for recipient in selected:
            if time.monotonic() >= stop:
                serial["partial"] = True
                break
            rows = rpc.call(
                "trace_filter",
                [dict(window, fromAddress=[recipient], count=SERIAL_OUTGOING_CAP)],
                deadline=stop,
            )
            serial["traced"] += 1
            for trace in rows or []:
                if (trace.get("type") or "").lower() != "create":
                    continue
                address = ((trace.get("result") or {}).get("address") or "").lower()
                if not address or address == token:
                    continue
                block = int(trace.get("blockNumber", "0x0"), 16)
                created[address] = {
                    "address": address,
                    "creator": recipient,
                    "source": recipients[recipient],
                    "block": block,
                }
        if serial["traced"] < len(selected):
            serial["partial"] = True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, TimeoutError) as e:
        serial["partial"] = True
        serial["error"] = f"trace_filter unavailable ({type(e).__name__})"
        r["serial"] = serial
        return [NO_PROVIDER]

    cache = _load_cache(path)
    siblings = {}
    try:
        addresses = list(created)
        calls = []
        for address in addresses:
            calls.extend([
                ("eth_call", [{"to": address, "data": TOTAL_SUPPLY}, "latest"]),
                ("eth_call", [{"to": address, "data": SYMBOL}, "latest"]),
                ("eth_call", [{"to": address, "data": TOKEN0}, "latest"]),
            ])
        answers = rpc.batch(calls, deadline=stop) if calls else []
        block_times = _block_times(rpc, [row["block"] for row in created.values() if row["block"]], stop)
        for i, address in enumerate(addresses):
            total_supply, symbol_data, token0 = answers[i * 3:i * 3 + 3]
            if total_supply in (None, "0x", "0x0") or symbol_data in (None, "0x", "0x0") or token0 is not None:
                continue
            row = created[address]
            try:
                symbol = cc.decode_string(symbol_data) or "?"
            except (TypeError, ValueError):
                continue
            created_at = block_times.get(row["block"], now)
            siblings[address] = dict(row, symbol=symbol, created=created_at, now=now)
            cache["tokens"][address] = {
                "creator": row["creator"],
                "created": created_at,
                "symbol": symbol,
            }
        try:
            _save_cache(path, cache)
        except OSError:
            pass
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, TimeoutError) as e:
        serial["partial"] = True
        serial["error"] = f"trace_filter follow-up failed ({type(e).__name__})"
        r["serial"] = serial
        return ["Serial-launcher check: trace_filter RPC failed; not checked."]
    _finish(r, serial, siblings)
    return []


def check(cc, rpc, r, token, launch_block, head, now=None, fetch_json=None, cache_dir=None):
    started = time.monotonic()
    now = float(now if now is not None else time.time())
    stop = started + SERIAL_MAX_SECONDS
    token = token.lower()
    path = cache_path(r.get("chain"), cache_dir)
    try:
        _ensure_source_hops(cc, rpc, r, launch_block, stop)
        if r.get("chain") == "elysium":
            return _agora_check(cc, rpc, r, token, head, now, stop, fetch_json or _http_json, path)
        return _trace_check(cc, rpc, r, token, head, now, stop, path)
    finally:
        if r.get("serial") is not None:
            r["serial"]["seconds"] = round(max(time.monotonic() - started, 0.0), 3)
