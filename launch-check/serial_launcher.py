"""Always-on EVM serial-launcher discovery through Agora or trace_filter."""
import datetime
import json
import os
import tempfile
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import block_grid


SERIAL_MIN = 3
SERIAL_MAX_NEW_CREATORS = 150
SERIAL_MAX_SECONDS = 120
SERIAL_DEFAULT_SECONDS = 45
SERIAL_OUTGOING_CAP = 300
SERIAL_RECIPIENT_CAP = 50
SOURCE_FUNDING_SECONDS = 30
AGORA_CANDIDATE_CAP = 60
AGORA_NEW_PAGE_CAP = 30
AGORA_FETCH_SECONDS = 15
AGORA_FETCH_ATTEMPTS = 3
WINDOW_7D = 7 * 86400
WINDOW_30D = 30 * 86400
AGORA_LIST = "https://www.agoradex.app/api/tokens?sort={sort}&launchpad=all&limit=200&offset={offset}"
AGORA_TOKEN = "https://www.agoradex.app/api/tokens/{address}?range=1h"
NO_PROVIDER = ("Serial-launcher check: no launch index for this chain "
               "(needs Agora on Elysium or a trace_filter RPC); not checked.")
NO_SOURCES = "Serial-launcher check: couldn't trace an eligible funding source for this launch; not checked."
TOTAL_SUPPLY = "0x18160ddd"
SYMBOL = "0x95d89b41"
TOKEN0 = "0x0dfe1681"


def serial_seconds(deep=False):
    if deep:
        return SERIAL_MAX_SECONDS
    return max(float(os.environ.get("LAUNCH_CHECK_SERIAL_SECONDS", SERIAL_DEFAULT_SECONDS)), 1.0)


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


def _is_rate_limited(error):
    if isinstance(error, urllib.error.HTTPError) and error.code == 429:
        return True
    message = str(error).lower()
    return any(term in message for term in (
        "rate limit", "rate-limit", "too many requests", "throttl", "429", "-32005",
    ))


def _wait(wait, cancel_event=None):
    if cancel_event is not None:
        if cancel_event.wait(wait):
            raise RuntimeError("serial-launcher work cancelled")
    else:
        time.sleep(wait)


def _retry_rate_limited(operation, stop, cancel_event=None):
    attempt = 0
    while True:
        _remaining(stop)
        try:
            return operation()
        except (OSError, RuntimeError) as error:
            if not _is_rate_limited(error):
                raise
            left = _remaining(stop)
            wait = min(0.25 * (2 ** min(attempt, 3)), 2.0, left)
            attempt += 1
            if wait > 0:
                _wait(wait, cancel_event)


def _fetch(fetch_json, url, stop, cancel_event=None):
    attempt = 0
    while True:
        _remaining(stop)
        try:
            return fetch_json(url, deadline=stop)
        except TypeError:
            return fetch_json(url)
        except OSError as error:
            attempt += 1
            if attempt >= AGORA_FETCH_ATTEMPTS:
                raise
            left = _remaining(stop)
            wait = min(0.25 * (2 ** (attempt - 1)), left)
            if wait > 0:
                _wait(wait, cancel_event)


def _rpc_batch(rpc, calls, stop):
    return _retry_rate_limited(
        lambda: rpc.batch(calls, deadline=stop), stop, getattr(rpc, "_cancelled", None),
    )


def _rpc_call(rpc, method, params, stop):
    return _retry_rate_limited(
        lambda: rpc.call(method, params, deadline=stop), stop, getattr(rpc, "_cancelled", None),
    )


def _rpc_call_once(rpc, method, params, stop):
    return _retry_rate_limited(
        lambda: rpc.call_once(method, params, deadline=stop), stop, getattr(rpc, "_cancelled", None),
    )


def _first_funder(cc, rpc, wallet, block, block_time_s, stop):
    return _retry_rate_limited(
        lambda: cc.first_funder(
            rpc, wallet, block, block, block_time_s,
            budget_s=_remaining(stop), lookback_days=30,
        ),
        stop,
        getattr(rpc, "_cancelled", None),
    )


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


def source_labels(r):
    labels = {}
    funding = r.get("creator_funding") or {}
    for source, label in (
        (funding.get("funder"), "the creator's funder"),
        (funding.get("funder_of_funder"), "the creator's funder's funder"),
    ):
        if source and source.startswith("0x"):
            labels.setdefault(source.lower(), label)
    clusters = r.get("clusters") or []
    if clusters:
        busiest = max(clusters, key=lambda row: len(row.get("wallets") or []))
        source = (busiest.get("funder") or "").lower()
        if source.startswith("0x"):
            labels.setdefault(
                source,
                f"the wallet that funded {len(busiest.get('wallets') or [])} early buyers",
            )
    return labels


def _source_candidates(r):
    return list(source_labels(r))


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
        values = _rpc_batch(
            rpc,
            [("eth_getTransactionCount", [source, "latest"]) for source in need],
            stop,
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
    label = serial.get("match_label") or "a funding source"
    if serial.get("provider") == "trace_filter":
        text = (
            f"Serial launcher: {label} sent funds to wallets that deployed "
            f"{serial['siblings_30d']} token contracts in 30 d ({serial['siblings_7d']} in 7 d)"
        )
    else:
        text = (
            f"Serial launcher: {label} also funded the creators of "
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
            f"checked {serial.get('traced', 0)} of {serial.get('total', 0)} nearest active coins "
            f"(selected from the top 400 by volume and by trades, plus new coins with trades in 24 h); "
            f"{serial.get('cached', 0)} from cache; budget {SERIAL_MAX_NEW_CREATORS} new traces / "
            f"{serial.get('budget_seconds', SERIAL_DEFAULT_SECONDS):g} s{suffix}"
        )
    lines = []
    if serial.get("siblings_30d", 0) >= SERIAL_MIN:
        lines.append(_flag(serial))
    prefix = {
        "agora": "Serial-launcher check (Elysium, Agora): ",
        "trace_filter": "Serial-launcher check (trace_filter): ",
    }.get(serial.get("provider"), "Serial-launcher check: ")
    if serial.get("partial"):
        lines.append(
            f"{prefix}partial: {serial.get('siblings_30d', 0)} siblings found in "
            f"{serial.get('traced', 0)} of {serial.get('total', 0)} checked; {status}."
        )
    else:
        lines.append(prefix + status + ".")
    return lines


def _block_times(rpc, blocks, stop):
    unique = sorted(set(blocks))
    if not unique:
        return {}
    rows = _rpc_batch(
        rpc,
        [("eth_getBlockByNumber", [hex(block), False]) for block in unique],
        stop,
    )
    return {
        block: int((row or {}).get("timestamp", "0x0"), 16)
        for block, row in zip(unique, rows)
    }


def _block_at(rpc, target, head, head_ts, block_time_s, stop):
    return _blocks_at(rpc, [target], head, head_ts, block_time_s, stop)[target]


def _blocks_at(rpc, targets, head, head_ts, block_time_s, stop):
    """First block at or after each target time, searched in [floor, head]. Probes sit on block_grid's fixed grid; one
    below the floor counts as before the target and one past the head as after it, without a call."""
    floors = {target: max(min(int(head - (head_ts - target) / block_time_s * 1.5) - 1000, head), 0)
              for target in set(targets)}
    states = {target: list(block_grid.bracket(floor, head)) for target, floor in floors.items()}
    block_times = {head: head_ts}  # never probed: a lagging node can return null for the head

    def before(target, block):
        return block < floors[target] or (block <= head and block_times[block] < target)

    while any(lo < hi for lo, hi in states.values()):
        _remaining(stop)
        needed = {(lo + hi) // 2 for target, (lo, hi) in states.items()
                  if lo < hi and floors[target] <= (lo + hi) // 2 <= head}
        missing = [block for block in needed if block not in block_times]
        if missing:
            block_times.update(_block_times(rpc, missing, stop))
        for target, bounds in states.items():
            lo, hi = bounds
            if lo >= hi:
                continue
            middle = (lo + hi) // 2
            if before(target, middle):
                bounds[0] = middle + 1
            else:
                bounds[1] = middle
    return {target: min(max(bounds[0], floors[target]), head) for target, bounds in states.items()}


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def is_pair_token0(value):
    if not isinstance(value, str) or not value.startswith("0x") or len(value) != 66:
        return False
    try:
        int(value[2:], 16)
    except ValueError:
        return False
    return True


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


def _agora_candidates(fetch_json, now, stop, cancel_event=None):
    candidates = {}
    malformed = 0
    partial = False
    for sort in ("volume", "trades"):
        for offset in (0, 200):
            try:
                page = _fetch(
                    fetch_json, AGORA_LIST.format(sort=sort, offset=offset), stop, cancel_event,
                )
            except TimeoutError:
                partial = True
                break
            rows = _rows(page)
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
        if partial:
            break

    offset = 0
    cutoff_24h = now - 86400
    pages = 0
    while not partial and pages < AGORA_NEW_PAGE_CAP:
        try:
            page = _fetch(
                fetch_json, AGORA_LIST.format(sort="new", offset=offset), stop, cancel_event,
            )
        except TimeoutError:
            partial = True
            break
        rows = _rows(page)
        pages += 1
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
    return list(candidates.values()), malformed, partial


def _creator_funding(cc, rpc, creator, block, block_time_s, stop):
    first = _first_funder(cc, rpc, creator, block, block_time_s, stop)
    hop1 = ((first or {}).get("funder") or "").lower() or None
    hop2 = None
    if hop1 and hop1.startswith("0x"):
        second_block = max(((first or {}).get("block") or block) - 1, 1)
        second = _first_funder(cc, rpc, hop1, second_block, block_time_s, stop)
        hop2 = ((second or {}).get("funder") or "").lower() or None
    return {"hop1": hop1, "hop2": hop2, "how": (first or {}).get("how")}


def _ensure_source_hops(cc, rpc, r, launch_block, stop):
    if r.pop("_creator_funding_hops_checked", False):
        for note in r.pop("_creator_funding_hops_notes", []):
            if note not in r.setdefault("notes", []):
                r["notes"].append(note)
        return list(r.pop("_creator_funding_hops_cant", []))
    funding = r.setdefault(
        "creator_funding",
        {"funder": None, "funder_of_funder": None, "how": None, "block": None},
    )
    creator = (r.get("creator") or "").lower()
    block = funding.get("block") or launch_block or (r.get("launch") or {}).get("block")
    if not creator or block is None:
        lookups = 2
    else:
        source_stop = min(stop, time.monotonic() + SOURCE_FUNDING_SECONDS)
        block_time_s = (r.get("launch") or {}).get("block_time_s") or 1.0
        lookups = int(r.pop("_creator_funding_lookups", 0) or 0)
        try:
            if not funding.get("funder") and lookups < 2:
                first = _first_funder(
                    cc, rpc, creator, block, block_time_s, source_stop,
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
                second = _first_funder(
                    cc, rpc, hop1, second_block, block_time_s, source_stop,
                )
                if second:
                    funding["funder_of_funder"] = second.get("funder")
        except Exception as error:
            r.setdefault("notes", []).append(
                f"Creator funding source trace stopped before hop 2 ({type(error).__name__})."
            )
    cant = []
    for key, name in (("funder", "creator funder hop 1"), ("funder_of_funder", "creator funder hop 2")):
        if funding.get(key):
            continue
        note = f"Serial-launcher check: {name} couldn't be traced; that source wasn't checked."
        if note not in r.setdefault("notes", []):
            r["notes"].append(note)
        cant.append(note)
    return cant


def _finish(r, serial, siblings):
    siblings = sorted(siblings.values(), key=lambda row: row["created"], reverse=True)
    serial["siblings_30d"] = len(siblings)
    serial["siblings_7d"] = sum(row["created"] >= row["now"] - WINDOW_7D for row in siblings)
    serial["examples"] = [row["symbol"] for row in siblings[:3]]
    serial["siblings"] = [
        {key: row.get(key) for key in ("address", "symbol", "created", "source", "source_label")}
        for row in siblings
    ]
    labels = [row.get("source_label") for row in siblings if row.get("source_label")]
    if labels:
        serial["match_label"] = max(dict.fromkeys(labels), key=labels.count)
    r["serial"] = serial
    if serial["siblings_30d"] >= SERIAL_MIN:
        r.setdefault("extra_flags", []).insert(0, _flag(serial))


def _agora_check(cc, rpc, r, token, launch_block, head, now, stop, fetch_json, path):
    serial = _blank("agora")
    cache = _load_cache(path)
    siblings = {}
    cant = []
    launches = []
    cancel_event = getattr(rpc, "_cancelled", None)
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
        candidate_stop = min(stop, time.monotonic() + AGORA_FETCH_SECONDS)
        launches, malformed, candidate_partial = _agora_candidates(
            fetch_json, now, candidate_stop, cancel_event,
        )
        serial["malformed"] += malformed
        serial["partial"] = candidate_partial
        launches = [row for row in launches if row["address"] != token]
        launch_ts = (r.get("launch") or {}).get("ts") or now
        launches.sort(key=lambda row: (abs(row["created"] - launch_ts), -row["volume"], -row["created"]))
        launches = launches[:AGORA_CANDIDATE_CAP]

        serial["sources"] = _eligible_sources(cc, rpc, r, stop)
        if not serial["sources"]:
            serial["partial"] = True
            serial["error"] = "no eligible creator or early-buyer funding source was traced"
            r["serial"] = serial
            return [NO_SOURCES]
        serial["total"] = len(launches)
        head_ts = _block_times(rpc, [head], stop)[head]
        block_time_s = (r.get("launch") or {}).get("block_time_s") or 1.0
        workers = 4 if getattr(rpc, "rps", None) is None else 1

        def find_creator(row):
            token_cached = cache["tokens"].get(row["address"]) or {}
            creator = (token_cached.get("creator") or "").lower()
            detail_failed = False
            if not creator:
                try:
                    detail = _fetch(
                        fetch_json, AGORA_TOKEN.format(address=row["address"]), stop, cancel_event,
                    )
                    creator = _detail_creator(detail)
                except (TimeoutError, OSError):
                    creator = ""
                    detail_failed = True
            return row, token_cached, creator, detail_failed

        with ThreadPoolExecutor(max_workers=workers) as executor:
            creator_rows = list(executor.map(find_creator, launches))

        new_creators = 0
        prepared = []
        for row, token_cached, creator, detail_failed in creator_rows:
            if not creator:
                if not detail_failed:
                    serial["malformed"] += 1
                serial["partial"] = True
                continue
            creator_cached = cache["creators"].get(creator)
            fully_cached = bool(token_cached.get("creator")) and creator_cached is not None
            if creator_cached is None:
                if new_creators >= SERIAL_MAX_NEW_CREATORS:
                    serial["partial"] = True
                    break
                new_creators += 1
            cache["tokens"][row["address"]] = {
                "creator": creator,
                "created": row["created"],
                "symbol": row["symbol"],
            }
            prepared.append((row, creator, creator_cached, fully_cached))
        uncached = [row["created"] for row, creator, funding, fully_cached in prepared if funding is None]
        blocks = _blocks_at(rpc, uncached, head, head_ts, block_time_s, stop) if uncached else {}
        labels = source_labels(r)
        sources = set(serial["sources"])
        uncached_rows = [item for item in prepared if item[2] is None]

        def trace_creator(item):
            row, creator, _creator_cached, _fully_cached = item
            return creator, _creator_funding(
                cc, rpc, creator, blocks[row["created"]], block_time_s, stop,
            )

        traced = {}
        if uncached_rows:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(trace_creator, item) for item in uncached_rows]
                for future in futures:
                    try:
                        creator, funding = future.result()
                    except TimeoutError:
                        serial["partial"] = True
                        break
                    traced[creator] = funding

        for row, creator, creator_cached, fully_cached in prepared:
            if creator_cached is None:
                creator_cached = traced.get(creator)
                if creator_cached is None:
                    serial["partial"] = True
                    continue
                cache["creators"][creator] = creator_cached
            elif fully_cached:
                serial["cached"] += 1
            serial["traced"] += 1
            matched = next(
                (source for source in (creator_cached.get("hop1"), creator_cached.get("hop2"))
                 if source in sources),
                None,
            )
            if matched:
                siblings[row["address"]] = dict(
                    row, now=now, source=matched, source_label=labels.get(matched, "a funding source")
                )
        if serial["traced"] < serial["total"] or serial["malformed"]:
            serial["partial"] = True
    except TimeoutError:
        serial["partial"] = True
        serial["total"] = len(launches)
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
        traces = _rpc_call_once(
            rpc, "trace_filter",
            [dict(window, fromAddress=[first_source], count=remaining)], stop,
        )
        traces = list(traces or [])[:SERIAL_OUTGOING_CAP]
        source_pages = [(first_source, traces)]
        outgoing_count = len(traces)
        for source in serial["sources"][1:]:
            remaining = SERIAL_OUTGOING_CAP - outgoing_count
            if remaining <= 0:
                serial["partial"] = True
                break
            rows = _rpc_call(
                rpc, "trace_filter",
                [dict(window, fromAddress=[source], count=remaining)], stop,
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
            rows = _rpc_call(
                rpc, "trace_filter",
                [dict(window, fromAddress=[recipient], count=SERIAL_OUTGOING_CAP)], stop,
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
        answers = _rpc_batch(rpc, calls, stop) if calls else []
        block_times = _block_times(rpc, [row["block"] for row in created.values() if row["block"]], stop)
        for i, address in enumerate(addresses):
            total_supply, symbol_data, token0 = answers[i * 3:i * 3 + 3]
            if total_supply in (None, "0x", "0x0") or symbol_data in (None, "0x", "0x0") or is_pair_token0(token0):
                continue
            row = created[address]
            try:
                symbol = cc.decode_string(symbol_data) or "?"
            except (TypeError, ValueError):
                continue
            created_at = block_times.get(row["block"], now)
            siblings[address] = dict(
                row,
                symbol=symbol,
                created=created_at,
                now=now,
                source_label=source_labels(r).get(row["source"], "a funding source"),
            )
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


def check(cc, rpc, r, token, launch_block, head, now=None, fetch_json=None, cache_dir=None,
          deep=False, max_seconds=None):
    started = time.monotonic()
    now = float(now if now is not None else time.time())
    budget_seconds = serial_seconds(deep=deep) if max_seconds is None else max(float(max_seconds), 1.0)
    stop = started + budget_seconds
    token = token.lower()
    path = cache_path(r.get("chain"), cache_dir)
    provider = "agora" if r.get("chain") == "elysium" else "trace_filter"
    source_cant = []
    try:
        source_cant = _ensure_source_hops(cc, rpc, r, launch_block, stop)
        if r.get("chain") == "elysium":
            fetch = fetch_json or (
                lambda url, deadline=None: cc.http_json(url, tries=1, deadline=deadline)
            )
            cant = _agora_check(cc, rpc, r, token, launch_block, head, now, stop, fetch, path)
        else:
            cant = _trace_check(cc, rpc, r, token, head, now, stop, path)
        return source_cant + [line for line in cant if line not in source_cant]
    except Exception as error:
        serial = r.get("serial") or _blank(provider)
        serial["partial"] = True
        serial["error"] = f"{type(error).__name__}: {error}"
        r["serial"] = serial
        line = f"Serial-launcher check: couldn't check ({type(error).__name__}); not checked."
        return source_cant + [line]
    finally:
        if r.get("serial") is not None:
            r["serial"]["seconds"] = round(max(time.monotonic() - started, 0.0), 3)
            r["serial"]["budget_seconds"] = budget_seconds
