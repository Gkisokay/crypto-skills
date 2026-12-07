"""Who first sent a wallet native coin, from Blockscout's account lists (api.blockscout.com, BLOCKSCOUT_API_KEY).

The public Robinhood Chain RPC keeps no balances older than about a day of blocks, so the balance search in
launch_check.first_funders can't run there, and its fallback block scan covers minutes at 0.1 s blocks. Blockscout lists a
wallet's transactions oldest first, any distance back.

The key goes only to api.blockscout.com and never into report text: failures are described by HTTP code or error class.
"""
import json
import re
import collections
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "https://api.blockscout.com/v2/api"
CHAIN_IDS = {"robinhood": "4663"}
KEY_ENV = "BLOCKSCOUT_API_KEY"
USER_AGENT = "launch-check/0.1 (+https://github.com/Gkisokay/crypto-skills)"
RPS = 4.5  # free keys allow 5 requests a second
BURST = 4  # most requests started in any 1 s: Blockscout counts 5 per fixed 1 s window, so leave one spare
WORKERS = 4
ROWS = 10  # a wallet's first incoming transfer comes before its first send, so the first rows hold it; a full page
# without one leaves the wallet unread, not unfunded
TRIES = 3
TIMEOUT_S = 20
NO_KEY, RATE_LIMITED, REFUSED, FAILED = "no key", "rate limited", "refused", "failed"
UNREAD = "unread"  # first_deposit: no deposit in a full page (or a row it couldn't read), so the funder is unknown
KEY_TEXT = re.compile(r"api key|unauthori[sz]ed|forbidden", re.I)
LIMIT_TEXT = re.compile(r"rate limit|max calls|credit|quota|too many", re.I)
EMPTY_TEXT = re.compile(r"no (transactions|records|internal transactions) found", re.I)


class _Halt(Exception):
    """Blockscout is off for the rest of the run (Source.stopped says why)."""


def _fetch(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _int(value):
    if isinstance(value, int):
        return value
    text = str(value or "0")
    return int(text, 16) if text.startswith("0x") else int(text)


class Source:
    """One per run: shared by the early-buyer, creator, serial-launcher and pool-wash funder lookups, with one cache."""

    def __init__(self, chain_id, key, fetch=None, clock=time.monotonic, sleep=time.sleep, rps=RPS, workers=WORKERS):
        self.chain_id = chain_id
        self._key = key or ""
        self._fetch = fetch or _fetch
        self._clock, self._sleep = clock, sleep
        self._interval = 1.0 / rps
        self.workers = min(workers, WORKERS)
        self.calls = 0
        self.stopped = None if self._key else NO_KEY
        self.reason = ""
        self._cache = {}
        self._lock = threading.Lock()
        self._next = 0.0
        self._started = collections.deque(maxlen=BURST)

    def __repr__(self):
        return f"<blockscout_funders.Source chain {self.chain_id}, {self.calls} calls, stopped={self.stopped!r}>"

    @property
    def usable(self):
        return self.stopped is None

    def _halt(self, why, reason):
        with self._lock:
            if self.stopped is None:
                self.stopped, self.reason = why, reason
        raise _Halt()

    def _slot(self, stop):
        """Wait for a send slot. A request is counted when it is sent, not when its slot was planned, so a thread that
        wakes late can't go out together with the next ones."""
        while True:
            with self._lock:
                if self.stopped is not None:
                    raise _Halt()
                now = self._clock()
                wait = self._next - now
                if len(self._started) == BURST:
                    wait = max(wait, self._started[0] + 1.0 - now)
                if now + max(wait, 0.0) >= stop:
                    raise TimeoutError("funder lookup deadline reached")
                if wait <= 0:
                    self._started.append(now)
                    self._next = now + self._interval
                    self.calls += 1
                    return max(stop - now, 0.05)
            self._sleep(wait)

    def _rows(self, params, stop):
        query = {"chain_id": self.chain_id, **params, "apikey": self._key}
        url = BASE + "?" + urllib.parse.urlencode(query)
        for attempt in range(TRIES):
            left = self._slot(stop)
            last = attempt == TRIES - 1
            try:
                payload = self._fetch(url, min(TIMEOUT_S, left))
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self._halt(RATE_LIMITED, "HTTP 429")
                if 400 <= e.code < 500:
                    self._halt(REFUSED, f"HTTP {e.code}")
                if e.code >= 500 and not last:
                    self._backoff(attempt, stop)
                    continue
                self._halt(FAILED, f"HTTP {e.code}")
            except Exception as e:  # timeouts, resets, bad JSON; only the class name is kept, as messages can hold the URL
                if not last:
                    self._backoff(attempt, stop)
                    continue
                self._halt(FAILED, type(e).__name__)
            if not isinstance(payload, dict):
                self._halt(FAILED, "unexpected reply")
            result = payload.get("result")
            if isinstance(result, list):  # status 1, or 2 when some internal txs aren't indexed yet: the rows stand
                return result
            text = f"{payload.get('message') or ''} {result if isinstance(result, str) else ''}"
            if LIMIT_TEXT.search(text):
                self._halt(RATE_LIMITED, "rate limit reply")
            if EMPTY_TEXT.search(text):
                return []
            if KEY_TEXT.search(text):
                self._halt(REFUSED, "invalid key reply")
            self._halt(FAILED, "error reply")

    def _backoff(self, attempt, stop):
        wait = min(1.0 * 2 ** attempt, max(stop - self._clock(), 0.0))
        if wait > 0:
            self._sleep(wait)

    def first_deposit(self, wallet, end, stop):
        """(block, sender, list) of the wallet's first incoming native transfer at or before block end, None when
        there is none, or UNREAD when a full page held none and the deposit could lie past it. Both lists are read, as
        a wallet paid inside a contract call (multisend) may get a direct send later; the earlier block wins, and in
        the same block the direct sender. Raises TimeoutError past stop and _Halt once Blockscout is off."""
        wallet = wallet.lower()
        key = (wallet, end)
        if key in self._cache:
            return self._cache[key]
        hit, horizon = None, None
        for action in ("txlist", "txlistinternal"):
            rows = self._rows({"module": "account", "action": action, "address": wallet, "sort": "asc",
                               "page": 1, "offset": ROWS, "startblock": 0, "endblock": end}, stop)
            for t in rows:
                if (isinstance(t, dict) and (t.get("to") or "").lower() == wallet and str(t.get("isError", "0")) == "0"
                        and _int(t.get("value")) > 0 and _int(t.get("blockNumber")) <= end):
                    if hit is None or _int(t["blockNumber"]) < hit[0]:
                        hit = (_int(t["blockNumber"]), (t.get("from") or "").lower(), action)
                    break
            else:
                if len(rows) >= ROWS:  # rows come oldest first: an unread deposit is at or after the last one
                    last = _int(rows[-1].get("blockNumber"))
                    horizon = last if horizon is None else min(horizon, last)
        if horizon is not None and (hit is None or hit[0] >= horizon):
            hit = UNREAD
        self._cache[key] = hit
        return hit

    def first_deposits(self, wallets, end, stop):
        """{wallet: first_deposit} for the wallets looked up before stop or a halt, taken in the order given."""
        out = {}

        def one(wallet):
            try:
                out[wallet] = self.first_deposit(wallet, end, stop)
            except (TimeoutError, _Halt):
                pass
            except (ValueError, TypeError, KeyError, AttributeError):  # a malformed row: this wallet's funder is unknown
                out[wallet] = UNREAD

        if not self.usable or not wallets:
            return out
        with ThreadPoolExecutor(max(min(self.workers, len(wallets)), 1)) as ex:
            list(ex.map(one, wallets))
        return {w: out[w] for w in wallets if w in out}
