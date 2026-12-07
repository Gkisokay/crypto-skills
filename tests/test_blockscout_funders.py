"""Robinhood Chain funders from Blockscout: replies shaped like api.blockscout.com's account lists (Dec 7 2026 probes)."""
import io
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import blockscout_funders as bf  # noqa: E402
import launch_check as cc  # noqa: E402

KEY = "fake-blockscout-key-7f3a9c"
T0 = 50_000_000
END = T0 + 1_800
BT = 0.1
DAY = int(86400 / BT)


def addr(n):
    return "0x" + f"{n:040x}"


def ok(rows, status="1", message="OK"):
    return {"status": status, "message": message, "result": rows}


def row(frm, to, value, block, **extra):
    out = {"blockNumber": str(block), "from": frm, "to": to, "value": str(value), "isError": "0",
           "methodId": "0x", "input": "0x"}
    out.update(extra)
    return out


NONE_FOUND = {"status": "0", "message": "No transactions found", "result": []}


class FakeBlockscout:
    """fetch(url, timeout) like the source's default; replies[(action, wallet)] is a reply dict, an exception, or a list
    of those served in turn."""

    def __init__(self, replies=None, default=None):
        self.replies = replies or {}
        self.default = default if default is not None else NONE_FOUND
        self.urls = []
        self.lock = threading.Lock()

    def __call__(self, url, timeout):
        with self.lock:
            self.urls.append(url)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        got = self.replies.get((q["action"], q["address"]), self.default)
        if isinstance(got, list):
            got = got.pop(0) if len(got) > 1 else got[0]
        if isinstance(got, Exception):
            raise got
        return got

    def queries(self):
        return [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query)) for u in self.urls]


def http_error(code, body=b"{}"):
    return urllib.error.HTTPError(f"https://api.blockscout.com/v2/api?apikey={KEY}", code, "err", {},
                                  io.BytesIO(body))


def source(fake, key=KEY):
    return bf.Source("4663", key, fetch=fake, sleep=lambda s: None)


class PrunedRpc:
    """The public Robinhood RPC: no balances at old blocks; block reads are counted, never needed."""

    batch_size = 10

    def __init__(self, src=None):
        if src is not None:
            self.funder_source = src
        self.balance_batches = 0
        self.block_batches = 0

    def batch(self, calls, deadline=None):
        method = calls[0][0]
        if method == "eth_getBalance":
            self.balance_batches += 1
            raise cc.PrunedState("eth_getBalance: missing trie node")
        if method == "eth_getBlockByNumber":
            self.block_batches += 1
            return [{"transactions": []} for _ in calls]
        raise AssertionError(method)


class SourceReplies(unittest.TestCase):
    def test_first_incoming_native_transfer_from_txlist(self):
        w, funder, other = addr(1), addr(2), addr(3)
        fake = FakeBlockscout({("txlist", w): ok([
            row(w, other, 5, T0 - 900),  # outgoing first in the list can't be the funder
            row(funder.upper().replace("0X", "0x"), w, 4 * 10**17, T0 - 800),
            row(other, w, 10**17, T0 - 700),
        ])})
        src = source(fake)
        self.assertEqual(src.first_deposit(w, END, time.monotonic() + 30), (T0 - 800, funder, "txlist"))
        q, q2 = fake.queries()
        self.assertEqual(q2["action"], "txlistinternal")  # a contract-call deposit could come earlier
        self.assertEqual(urllib.parse.urlsplit(fake.urls[0]).netloc, "api.blockscout.com")
        self.assertEqual((q["chain_id"], q["module"], q["action"], q["sort"], q["endblock"], q["apikey"]),
                         ("4663", "account", "txlist", "asc", str(END), KEY))
        self.assertLessEqual(int(q["offset"]), 25)
        self.assertEqual(src.calls, 2)

    def test_internal_list_only_when_txlist_has_no_incoming_native(self):
        w, contract = addr(1), addr(9)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(w, addr(5), 0, T0 - 50), row(addr(6), w, 0, T0 - 40)]),
            # status 2: Blockscout hasn't indexed every internal tx in range yet; the rows it has still count
            ("txlistinternal", w): ok([row(contract, w, 0, T0 - 30, type="call"),
                                        row(contract, w, 9 * 10**15, T0 - 20, type="call")],
                                       status="2", message="Some internal transactions within this block range have "
                                                           "not yet been processed"),
        })
        src = source(fake)
        self.assertEqual(src.first_deposit(w, END, time.monotonic() + 30), (T0 - 20, contract, "txlistinternal"))
        self.assertEqual([q["action"] for q in fake.queries()], ["txlist", "txlistinternal"])

    def test_contract_call_deposit_before_a_direct_send_is_the_first_funder(self):
        w, contract, later = addr(1), addr(9), addr(2)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(later, w, 10**17, T0 - 10)]),
            ("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 50, type="call")]),
        })
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30),
                         (T0 - 50, contract, "txlistinternal"))

    def test_direct_send_before_a_contract_call_deposit_is_the_first_funder(self):
        w, contract, first = addr(1), addr(9), addr(2)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(first, w, 10**17, T0 - 50)]),
            ("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 10, type="call")]),
        })
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30), (T0 - 50, first, "txlist"))

    def test_same_block_direct_and_contract_call_deposits_name_the_direct_sender(self):
        w, contract, direct = addr(1), addr(9), addr(2)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(direct, w, 10**17, T0 - 50)]),
            ("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 50, type="call")]),
        })
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30), (T0 - 50, direct, "txlist"))

    def test_full_page_without_a_deposit_is_unread_not_unfunded(self):
        w = addr(1)
        sends = [row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS)]
        fake = FakeBlockscout({("txlist", w): ok(sends), ("txlistinternal", w): ok(sends)})
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30), bf.UNREAD)

    def test_short_page_without_a_deposit_is_none(self):
        w = addr(1)
        fake = FakeBlockscout({("txlist", w): ok([row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS - 1)])})
        self.assertIsNone(source(fake).first_deposit(w, END, time.monotonic() + 30))

    def test_full_page_of_sends_after_a_contract_call_deposit_keeps_that_deposit(self):
        w, contract = addr(1), addr(9)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS)]),
            ("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 200, type="call")]),
        })
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30),
                         (T0 - 200, contract, "txlistinternal"))

    def test_deposit_after_a_full_page_of_the_other_list_is_unread(self):
        w, contract = addr(1), addr(9)
        fake = FakeBlockscout({
            ("txlist", w): ok([row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS)]),
            ("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 10, type="call")]),
        })
        self.assertEqual(source(fake).first_deposit(w, END, time.monotonic() + 30), bf.UNREAD)

    def test_malformed_row_makes_that_wallet_unread_without_stopping_the_rest(self):
        bad, good, f = addr(1), addr(2), addr(9)
        fake = FakeBlockscout({("txlist", bad): ok([row(f, bad, "0x", T0 - 5)]),
                               ("txlist", good): ok([row(f, good, 10**17, T0 - 5)])})
        src = source(fake)
        got = src.first_deposits([bad, good], END, time.monotonic() + 30)
        self.assertEqual(got, {bad: bf.UNREAD, good: (T0 - 5, f, "txlist")})
        self.assertIsNone(src.stopped)

    def test_failed_and_late_rows_are_skipped(self):
        w = addr(1)
        fake = FakeBlockscout({("txlist", w): ok([
            row(addr(2), w, 10**18, T0 - 10, isError="1"),
            row(addr(3), w, 10**18, END + 1),
        ])})
        self.assertIsNone(source(fake).first_deposit(w, END, time.monotonic() + 30))

    def test_no_transactions_is_no_funder(self):
        fake = FakeBlockscout()
        src = source(fake)
        self.assertIsNone(src.first_deposit(addr(1), END, time.monotonic() + 30))
        self.assertIsNone(src.stopped)

    def test_http_429_stops_every_later_lookup(self):
        fake = FakeBlockscout(default=http_error(429))
        src = source(fake)
        got = src.first_deposits([addr(i) for i in range(1, 6)], END, time.monotonic() + 30)
        self.assertEqual(got, {})
        self.assertEqual(src.stopped, bf.RATE_LIMITED)
        self.assertEqual(len(fake.urls), 1)  # no retry storm: one 429 ends Blockscout for the run
        src.first_deposits([addr(7)], END, time.monotonic() + 30)
        self.assertEqual(len(fake.urls), 1)

    def test_rate_limit_reply_body_stops_without_retry(self):
        for text in ("Max calls per sec rate limit reached (5/sec)", "API credits exhausted for today"):
            fake = FakeBlockscout(default={"status": "0", "message": "NOTOK", "result": text})
            src = source(fake)
            self.assertEqual(src.first_deposits([addr(1), addr(2)], END, time.monotonic() + 30), {})
            self.assertEqual(src.stopped, bf.RATE_LIMITED)
            self.assertEqual(len(fake.urls), 1)

    def test_transient_5xx_and_timeouts_are_retried_briefly(self):
        w, funder = addr(1), addr(2)
        sleeps = []
        fake = FakeBlockscout({("txlist", w): [http_error(503), TimeoutError("timed out"),
                                               ok([row(funder, w, 10**17, T0 - 5)])]})
        src = bf.Source("4663", KEY, fetch=fake, sleep=sleeps.append)
        self.assertEqual(src.first_deposit(w, END, time.monotonic() + 30), (T0 - 5, funder, "txlist"))
        self.assertEqual(src.calls, 4)
        self.assertTrue(sleeps and max(sleeps) <= 5, sleeps)

    def test_persistent_5xx_is_a_failure(self):
        fake = FakeBlockscout(default=http_error(502))
        src = bf.Source("4663", KEY, fetch=fake, sleep=lambda s: None, workers=1)
        self.assertEqual(src.first_deposits([addr(1), addr(2)], END, time.monotonic() + 30), {})
        self.assertEqual(src.stopped, bf.FAILED)
        self.assertEqual(len(fake.urls), bf.TRIES)

    def test_persistent_5xx_with_parallel_lookups_stays_bounded(self):
        # lookups already retrying when the first one gives up finish their own tries at most
        fake = FakeBlockscout(default=http_error(502))
        src = source(fake)
        self.assertEqual(src.first_deposits([addr(i) for i in range(1, 9)], END, time.monotonic() + 30), {})
        self.assertEqual(src.stopped, bf.FAILED)
        self.assertLessEqual(len(fake.urls), bf.WORKERS * bf.TRIES)

    def test_bad_key_is_a_failure_without_retry(self):
        fake = FakeBlockscout(default=http_error(401, b'{"error":"Unauthorized"}'))
        src = source(fake)
        src.first_deposits([addr(1)], END, time.monotonic() + 30)
        self.assertEqual(src.stopped, bf.REFUSED)
        self.assertIn("401", src.reason)
        self.assertEqual(len(fake.urls), 1)

    def test_key_never_reaches_error_text(self):
        body = json.dumps({"error": f"bad key {KEY}"}).encode()
        for exc in (http_error(401, body), http_error(503, body),
                    urllib.error.URLError(f"https://api.blockscout.com/v2/api?apikey={KEY}"),
                    ValueError(f"unknown url type: apikey={KEY}")):
            src = source(FakeBlockscout(default=exc))
            src.first_deposits([addr(1)], END, time.monotonic() + 30)
            self.assertIsNotNone(src.stopped)
            self.assertNotIn(KEY, src.reason)
            self.assertNotIn(KEY, repr(src))
            self.assertNotIn(KEY, str(vars(src).get("reason")))

    def test_no_key_makes_no_calls(self):
        fake = FakeBlockscout()
        src = source(fake, key="")
        self.assertEqual(src.stopped, bf.NO_KEY)
        self.assertFalse(src.usable)
        self.assertEqual(src.first_deposits([addr(1)], END, time.monotonic() + 30), {})
        self.assertEqual(fake.urls, [])

    def test_requests_are_paced_under_the_rate_cap(self):
        starts = []
        lock = threading.Lock()

        def fetch(url, timeout):
            with lock:
                starts.append(time.monotonic())
            return NONE_FOUND

        src = bf.Source("4663", KEY, fetch=fetch)
        src.first_deposits([addr(i) for i in range(1, 6)], END, time.monotonic() + 30)
        starts.sort()
        self.assertEqual(len(starts), 10)
        rate = (len(starts) - 1) / (starts[-1] - starts[0])
        self.assertLessEqual(rate, bf.RPS + 0.2)
        self.assertLessEqual(bf.RPS, 4.5)

    def test_late_wakeups_never_put_more_than_four_starts_in_one_second(self):
        starts, n, lock = [], [0], threading.Lock()

        def sleep(s):  # a loaded run oversleeps now and then, so the other threads' requests go out together
            with lock:
                n[0] += 1
                late = n[0] % 3 == 0
            time.sleep(s + (0.5 if late else 0.0))

        def fetch(url, timeout):
            with lock:
                starts.append(time.monotonic())
            return NONE_FOUND

        src = bf.Source("4663", KEY, fetch=fetch, sleep=sleep)
        src.first_deposits([addr(i) for i in range(1, 11)], END, time.monotonic() + 30)
        self.assertEqual(len(starts), 20)
        busiest = max(sum(1 for t in starts if a <= t < a + 1.0) for a in starts)
        self.assertLessEqual(busiest, bf.BURST)
        self.assertLess(bf.BURST, 5)  # Blockscout allows 5 per 1-second window on a free key

    def test_at_most_four_requests_in_flight(self):
        active = [0, 0]
        lock = threading.Lock()

        def fetch(url, timeout):
            with lock:
                active[0] += 1
                active[1] = max(active)
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return NONE_FOUND

        src = bf.Source("4663", KEY, fetch=fetch, rps=1000)
        src.first_deposits([addr(i) for i in range(1, 13)], END, time.monotonic() + 30)
        self.assertLessEqual(active[1], 4)
        self.assertLessEqual(bf.WORKERS, 4)

    def test_deadline_stops_lookups_in_the_order_given(self):
        seen = []

        def fetch(url, timeout):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            seen.append(q["address"])
            return NONE_FOUND

        clock = [0.0]

        def tick(s):
            clock[0] += s

        src = bf.Source("4663", KEY, fetch=fetch, clock=lambda: clock[0], sleep=tick, rps=1.0, workers=1)
        wallets = [addr(i) for i in (5, 1, 4, 2, 3)]  # biggest buyer first
        got = src.first_deposits(wallets, END, 3.5)
        self.assertEqual(list(got), wallets[:2])
        self.assertEqual(seen, [wallets[0], wallets[0], wallets[1], wallets[1]])

    def test_one_cache_per_run(self):
        w, funder = addr(1), addr(2)
        fake = FakeBlockscout({("txlist", w): ok([row(funder, w, 10**17, T0 - 5)])})
        src = source(fake)
        for _ in range(3):
            self.assertEqual(src.first_deposit(w, T0, time.monotonic() + 30)[1], funder)
        self.assertEqual(len(fake.urls), 2)


class FirstFundersOnRobinhood(unittest.TestCase):
    def run_funders(self, src, wallets, lookback_days=None, end=END):
        rpc = PrunedRpc(src)
        r = {"launch": {}, "notes": []}
        kwargs = {} if lookback_days is None else {"lookback_days": lookback_days}
        sends, unresolved = cc.first_funders(rpc, wallets, T0, end, BT, r, **kwargs)
        return rpc, r, sends, unresolved

    def test_direct_funders_need_no_rpc_reads(self):
        a, b, f = addr(1), addr(2), addr(9)
        fake = FakeBlockscout({("txlist", a): ok([row(f, a, 10**17, T0 - 3 * DAY)]),
                               ("txlist", b): ok([row(f, b, 10**17, T0 - 100)])})
        rpc, r, sends, unresolved = self.run_funders(source(fake), [a, b])
        self.assertEqual((sorted(sends), unresolved), ([(f, a), (f, b)], 0))
        self.assertEqual(r["launch"]["funding_details"][a],
                         {"funder": f, "how": "direct native transfer", "block": T0 - 3 * DAY})
        self.assertTrue(r["launch"]["funding_method"].startswith("first-funded block"), r["launch"]["funding_method"])
        self.assertIn("Blockscout", r["launch"]["funding_method"])
        self.assertEqual(r["launch"]["funding_timing"]["blockscout_calls"], 4)
        self.assertEqual((rpc.balance_batches, rpc.block_batches), (0, 0))
        self.assertNotIn("cant_check", r)

    def test_seven_day_window_kept_for_early_buyers_and_thirty_for_creator(self):
        w, f = addr(1), addr(9)
        fake = FakeBlockscout({("txlist", w): ok([row(f, w, 10**17, T0 - 10 * DAY)])})
        src = source(fake)
        _, r, sends, unresolved = self.run_funders(src, [w])
        self.assertEqual((sends, unresolved), ([], 1))
        self.assertEqual(r["launch"]["funding_unresolved"]["older"], 1)
        _, r, sends, unresolved = self.run_funders(src, [w], lookback_days=30)
        self.assertEqual((sends, unresolved), ([(f, w)], 0))

    def test_internal_funding_keeps_the_contract_call_grouping(self):
        group = [addr(i) for i in range(1, 4)]
        lone, contract = addr(7), addr(9)
        replies = {("txlistinternal", w): ok([row(contract, w, 10**16, T0 - 40, type="call")]) for w in group}
        replies[("txlistinternal", lone)] = ok([row(contract, lone, 10**16, T0 - 60, type="call")])
        _, r, sends, unresolved = self.run_funders(source(FakeBlockscout(replies)), group + [lone])
        self.assertEqual(sorted(sends), [(f"contract call in block {T0 - 40}", w) for w in group])
        self.assertEqual(unresolved, 1)

    def test_no_deposit_is_unfunded(self):
        _, r, sends, unresolved = self.run_funders(source(FakeBlockscout()), [addr(1)])
        self.assertEqual((sends, unresolved), ([], 1))
        self.assertEqual(r["launch"]["funding_unresolved"]["unfunded"], 1)

    def test_sends_come_back_in_wallet_order_whatever_order_was_asked(self):
        ws, f = [addr(i) for i in (3, 1, 2)], addr(9)
        fake = FakeBlockscout({("txlist", w): ok([row(f, w, 10**17, T0 - 5)]) for w in ws})
        _, _, sends, _ = self.run_funders(source(fake), ws)
        self.assertEqual(sends, [(f, w) for w in sorted(ws)])

    def test_rate_limit_stops_and_names_untraced_buyers(self):
        ws, f = [addr(i) for i in range(1, 5)], addr(9)
        fake = FakeBlockscout({("txlist", ws[0]): ok([row(f, ws[0], 10**17, T0 - 5)]),
                               ("txlistinternal", ws[0]): NONE_FOUND}, default=http_error(429))
        src = bf.Source("4663", KEY, fetch=fake, sleep=lambda s: None, workers=1)
        rpc, r, sends, unresolved = self.run_funders(src, ws)
        self.assertEqual((sends, unresolved), ([(f, ws[0])], 3))
        self.assertEqual(len(fake.urls), 3)
        self.assertEqual(rpc.block_batches, 0)
        (line,) = r["cant_check"]
        self.assertIn("3 of 4 early buyers", line)
        self.assertIn("rate limit", line)
        self.assertFalse(any("faster RPC" in n for n in r["notes"]), r["notes"])
        self.assertNotIn(KEY, json.dumps(r, default=str))

    def test_no_key_skips_the_short_block_scan_and_says_how_to_fix_it(self):
        rpc, r, sends, unresolved = self.run_funders(source(FakeBlockscout(), key=""), [addr(1), addr(2)])
        self.assertEqual((sends, unresolved), ([], 2))
        self.assertEqual(rpc.block_batches, 0)  # 8,000 blocks at 0.1 s is 13 min: no funder lands there
        (line,) = r["cant_check"]
        self.assertIn("2 of 2 early buyers", line)
        self.assertIn("set BLOCKSCOUT_API_KEY to trace Robinhood funders", line)
        self.assertFalse(any("faster RPC" in n for n in r["notes"]), r["notes"])

    def test_blockscout_refusal_names_the_key_setting(self):
        for reply in (http_error(401, f'{{"error":"bad {KEY}"}}'.encode()), http_error(403),
                      {"status": "0", "message": "NOTOK", "result": "Invalid API Key"}):
            with self.subTest(reply=type(reply).__name__):
                rpc, r, sends, unresolved = self.run_funders(source(FakeBlockscout(default=reply)), [addr(1)])
                self.assertEqual((sends, unresolved, rpc.block_batches), ([], 1, 0))
                (line,) = r["cant_check"]
                self.assertIn("Blockscout refused the request", line)
                self.assertIn("check BLOCKSCOUT_API_KEY", line)
                self.assertNotIn("couldn't reach", line)
                self.assertNotIn(KEY, json.dumps(r, default=str))

    def test_full_pages_count_as_unread_in_a_couldnt_check_line(self):
        w, ok_w, f = addr(1), addr(2), addr(9)
        sends = [row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS)]
        fake = FakeBlockscout({("txlist", w): ok(sends), ("txlistinternal", w): ok(sends),
                               ("txlist", ok_w): ok([row(f, ok_w, 10**17, T0 - 5)])})
        _, r, sends_, unresolved = self.run_funders(source(fake), [w, ok_w])
        self.assertEqual((sends_, unresolved), ([(f, ok_w)], 1))
        self.assertEqual(r["launch"]["funding_unresolved"]["unread"], 1)
        self.assertNotIn("unfunded", r["launch"]["funding_unresolved"])
        (line,) = r["cant_check"]
        self.assertIn("1 of 2 early buyers", line)
        self.assertIn("so the first funder may lie further back than this check reads.", line)

    def test_blockscout_failure_skips_the_scan_and_says_it_couldnt_reach_blockscout(self):
        fake = FakeBlockscout(default=http_error(503, f'{{"error":"bad {KEY}"}}'.encode()))
        rpc, r, sends, unresolved = self.run_funders(source(fake), [addr(1)])
        self.assertEqual((sends, unresolved, rpc.block_batches), ([], 1, 0))
        (line,) = r["cant_check"]
        self.assertIn("couldn't reach Blockscout", line)
        self.assertNotIn(KEY, json.dumps(r, default=str))

    def test_archive_rpc_still_traces_when_blockscout_has_no_key(self):
        w, f = addr(1), addr(9)

        class ArchiveRpc:
            batch_size = 10
            funder_source = source(FakeBlockscout(), key="")

            def batch(self, calls, deadline=None):
                if calls[0][0] == "eth_getBalance":
                    return ["0x1" if int(p[1], 16) >= T0 - 7 else "0x0" for _, p in calls]
                return [{"transactions": [{"from": f, "to": w, "value": "0x1"}]} for _ in calls]

        r = {"launch": {}, "notes": []}
        sends, unresolved = cc.first_funders(ArchiveRpc(), [w], T0, END, BT, r)
        self.assertEqual((sends, unresolved), ([(f, w)], 0))
        self.assertNotIn("cant_check", r)


class OtherChainsUnchanged(unittest.TestCase):
    def test_a_pruned_rpc_without_a_funder_source_still_scans_blocks(self):
        rpc = PrunedRpc()
        r = {"launch": {}, "notes": []}
        sends, unresolved = cc.first_funders(rpc, [addr(1)], T0, T0 + 50, 0.25, r)
        self.assertEqual((sends, unresolved), ([], 1))
        self.assertGreater(rpc.block_batches, 0)
        self.assertIn("block scan", r["launch"]["funding_method"])
        self.assertNotIn("cant_check", r)

    def test_only_robinhood_gets_a_blockscout_source(self):
        saved = cc.os.environ.get(bf.KEY_ENV)
        cc.os.environ[bf.KEY_ENV] = KEY
        try:
            self.assertIsNone(cc.funder_source("base"))
            src = cc.funder_source("robinhood")
            self.assertTrue(src.usable)
            self.assertEqual(src.chain_id, "4663")
            del cc.os.environ[bf.KEY_ENV]
            self.assertEqual(cc.funder_source("robinhood").stopped, bf.NO_KEY)
        finally:
            cc.os.environ.pop(bf.KEY_ENV, None)
            if saved is not None:
                cc.os.environ[bf.KEY_ENV] = saved

    def test_funding_order_is_biggest_buyer_first_only_with_a_source(self):
        recv = {addr(1): 5, addr(2): 50, addr(3): 20}

        class Plain:
            pass

        with_src = Plain()
        with_src.funder_source = source(FakeBlockscout())
        self.assertEqual(cc.funding_order(with_src, set(recv), recv), [addr(2), addr(3), addr(1)])
        self.assertEqual(cc.funding_order(Plain(), set(recv), recv), sorted(recv))


class CreatorAndSerialHops(unittest.TestCase):
    def test_creator_hops_use_blockscout_and_serial_reuses_the_cache(self):
        import creator  # noqa: F401
        import serial_launcher

        creator_addr, hop1, hop2 = addr(1), addr(2), addr(3)
        fake = FakeBlockscout({
            ("txlist", creator_addr): ok([row(hop1, creator_addr, 10**18, T0 - 20 * DAY)]),
            ("txlist", hop1): ok([row(hop2, hop1, 10**18, T0 - 25 * DAY)]),
        })
        rpc = PrunedRpc(source(fake))
        first = cc.first_funder(rpc, creator_addr, T0, T0, BT, budget_s=30, lookback_days=30)
        self.assertEqual(first, {"funder": hop1, "how": "direct native transfer", "block": T0 - 20 * DAY})
        second = cc.first_funder(rpc, hop1, first["block"] - 1, first["block"] - 1, BT, budget_s=30, lookback_days=30)
        self.assertEqual(second["funder"], hop2)
        calls = len(fake.urls)
        got = serial_launcher._creator_funding(cc, rpc, creator_addr, T0, BT, time.monotonic() + 30)
        self.assertEqual(got, {"hop1": hop1, "hop2": hop2, "how": "direct native transfer"})
        self.assertEqual(len(fake.urls), calls)
        self.assertEqual((rpc.balance_batches, rpc.block_batches), (0, 0))

    def test_creator_funded_before_thirty_days_stays_untraced(self):
        creator_addr = addr(1)
        fake = FakeBlockscout({("txlist", creator_addr): ok([row(addr(2), creator_addr, 10**18, T0 - 40 * DAY)])})
        rpc = PrunedRpc(source(fake))
        self.assertIsNone(cc.first_funder(rpc, creator_addr, T0, T0, BT, budget_s=30, lookback_days=30))


class CreatorCantCheckKeepsTheKeyOut(unittest.TestCase):
    def test_failing_blockscout_leaves_no_key_in_creator_lines(self):
        url = f"https://api.blockscout.com/v2/api?apikey={KEY}"
        for exc in (urllib.error.URLError(url), OSError(url), ValueError(url), TimeoutError(url), http_error(429),
                    http_error(500, url.encode()), RuntimeError(url)):
            with self.subTest(type(exc).__name__):
                self.check_creator_lines(exc)

    def check_creator_lines(self, exc):
        import creator

        class Rpc:
            funder_source = source(FakeBlockscout(default=exc))

            def call_once(self, method, params, deadline=None):
                return self.call(method, params, deadline)

            def call(self, method, params, deadline=None):
                if method == "eth_getTransactionCount":
                    return "0x5"
                return []

            def batch(self, calls, deadline=None):
                if calls[0][0] == "eth_getBalance":
                    raise cc.PrunedState("eth_getBalance: missing trie node")
                return ["0x0" for _ in calls]

            def logs(self, *a, **k):
                return [], False

        r = {"creator": addr(1), "chain": "robinhood", "launch": {"block_time_s": BT},
             "market": {"pairs": []}, "notes": [], "extra_flags": []}
        cant = creator.add_evm_creator_checks(cc, Rpc(), r, addr(99), "0x" + "aa" * 32, T0, 1700000000, T0 + 100,
                                              1, 1_000_000.0, [], early_funders=[])
        self.assertIsNotNone(Rpc.funder_source.stopped)
        buyers = {"launch": {}, "notes": []}
        cc.first_funders(PrunedRpc(source(FakeBlockscout(default=exc))), [addr(2), addr(3)], T0, END, BT, buyers)
        self.assertTrue(buyers["cant_check"])
        self.assertNotIn(KEY, json.dumps([cant, r, buyers], default=str))


class PoolWashOnBlockscout(unittest.TestCase):
    def wrapped(self, src):
        inner = PrunedRpc(src)
        inner._funding_balance_pruned = True  # an earlier lookup already met the pruned RPC
        inner.state = {"capped": False}
        inner.deadline = time.monotonic() + 60

        class Budget:
            rpc = inner
            batch_size = 10
            state = inner.state
            deadline = inner.deadline

            def batch(self, calls, deadline=None):
                return inner.batch(calls, deadline)

            def call(self, method, params, deadline=None):
                raise AssertionError((method, params))

        return Budget()

    def test_funder_found_through_the_budget_wrapper(self):
        w, f = addr(1), addr(9)
        fake = FakeBlockscout({("txlist", w): ok([row(f, w, 10**17, T0 - 5)])})
        funder = cc.pool_wash_funder(T0, T0 + 3000, T0 + 50_000, BT)
        self.assertEqual(funder(self.wrapped(source(fake)), w), f)

    def test_wallet_never_funded_is_none_not_no_history(self):
        funder = cc.pool_wash_funder(T0, T0 + 3000, T0 + 50_000, BT)
        self.assertIsNone(funder(self.wrapped(source(FakeBlockscout())), addr(1), receiver=True))


    def test_wallet_behind_a_full_page_is_not_found_not_unfunded(self):
        w = addr(1)
        sends = [row(w, addr(5), 1, T0 - 100 + i) for i in range(bf.ROWS)]
        fake = FakeBlockscout({("txlist", w): ok(sends), ("txlistinternal", w): ok(sends)})
        funder = cc.pool_wash_funder(T0, T0 + 3000, T0 + 50_000, BT)
        for receiver in (False, True):
            with self.assertRaises(cc.pool_wash.FunderNotFound):
                funder(self.wrapped(source(fake)), w, receiver=receiver)

    def test_blockscout_halting_mid_lookup_is_not_found_not_unfunded(self):
        w = addr(1)
        fake = FakeBlockscout({("txlist", w): NONE_FOUND}, default=http_error(429))
        src = source(fake)
        funder = cc.pool_wash_funder(T0, T0 + 3000, T0 + 50_000, BT)
        with self.assertRaises(cc.pool_wash.FunderNotFound):  # the lookup Blockscout stopped in
            funder(self.wrapped(src), w)
        self.assertEqual(src.stopped, bf.RATE_LIMITED)
        with self.assertRaises(cc.pool_wash.NoBalanceHistory):  # later lookups: no source left that can say
            funder(self.wrapped(src), addr(2), receiver=True)

    def test_rpc_fallback_after_blockscout_halts_keeps_its_unfunded_reading(self):
        w, f = addr(1), addr(9)
        funded, last_tx, end = T0 + 500, T0 + 510, T0 + 3000  # spent it all: the search to `end` reads unfunded
        src = source(FakeBlockscout(default=http_error(429)))

        class ArchiveBudget:
            """An RPC that keeps old balances: w holds coin from `funded` until its one transaction at `last_tx`."""
            batch_size = 10
            funder_source = src
            state = {"capped": False}
            deadline = time.monotonic() + 60

            def batch(self, calls, deadline=None):
                if calls[0][0] == "eth_getBalance":
                    return ["0x1" if funded <= int(p[1], 16) < last_tx else "0x0" for _, p in calls]
                return [{"transactions": [{"from": f, "to": w, "value": "0x1"}] if int(p[0], 16) == funded else []}
                        for _, p in calls]

            def call(self, method, params, deadline=None):
                assert method == "eth_getTransactionCount", method
                return "0x1" if int(params[1], 16) >= last_tx else "0x0"

        funder = cc.pool_wash_funder(T0, end, T0 + 50_000, BT)
        self.assertEqual(funder(ArchiveBudget(), w), f)
        self.assertEqual(src.stopped, bf.RATE_LIMITED)

if __name__ == "__main__":
    unittest.main()
