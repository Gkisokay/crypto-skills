"""Block-by-time searches probe a fixed grid of blocks, so two runs minutes apart hit the same cached blocks.

Each search keeps its old answer and its old window (no probe below its lower bound or past the head); only the
probe blocks change: they are midpoints of a power-of-two-aligned bracket instead of midpoints of [lo, head]. That
holds while block timestamps never decrease (a missing block read as time 0 made either answer arbitrary).
"""
import random
import time
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "launch-check"))
import block_grid  # noqa: E402
import dump_explainer as de  # noqa: E402
import serial_launcher as sl  # noqa: E402

BT = 2.0


def chain_ts(block):
    return 1_000_000 + int(block // 3 * 3 * BT)  # never falls; runs of three equal timestamps


def old_first_at_or_after(target, head, head_ts):
    lo, hi = max(min(int(head - (head_ts - target) / BT * 1.5) - 1000, head), 0), head
    while lo < hi:
        m = (lo + hi) // 2
        lo, hi = (m + 1, hi) if chain_ts(m) < target else (lo, m)
    return lo


def old_last_at_or_before(target, head, head_ts):
    if target >= head_ts:
        return head
    lo, hi = max(int(head - (head_ts - target) / BT * 1.5) - 1000, 0), head
    while lo < hi:
        m = (lo + hi + 1) // 2
        lo, hi = (m, hi) if chain_ts(m) <= target else (lo, m - 1)
    return lo


class Probes:
    def __init__(self):
        self.seen = []

    def times(self, rpc, blocks, stop):
        self.seen += list(blocks)
        return {b: chain_ts(b) for b in blocks}

    def stamp(self, budget, block):
        self.seen.append(block)
        return chain_ts(block)


def serial_one(target, head):
    p = Probes()
    with mock.patch.object(sl, "_block_times", side_effect=p.times):
        got = sl._block_at(None, target, head, chain_ts(head), BT, time.monotonic() + 60)
    return got, p.seen


def serial_many(targets, head):
    p = Probes()
    with mock.patch.object(sl, "_block_times", side_effect=p.times):
        got = sl._blocks_at(None, targets, head, chain_ts(head), BT, time.monotonic() + 60)
    return got, p.seen


def dump_one(target, head):
    p = Probes()
    with mock.patch.object(de, "_block_timestamp", side_effect=p.stamp):
        got = de._block_at(None, target, head, chain_ts(head), BT)
    return got, p.seen


class Bracket(unittest.TestCase):
    def test_aligned_power_of_two_covering_lo_to_head(self):
        for lo, head in [(0, 0), (0, 1), (5, 5), (1000, 1001), (12_345, 99_999), (2 ** 20 - 1, 2 ** 20 + 1)]:
            a, b = block_grid.bracket(lo, head)
            size = b - a
            self.assertTrue(a <= lo and b >= head, (lo, head))
            self.assertEqual(size & (size - 1), 0)
            self.assertEqual(a % size, 0)


class SameAnswers(unittest.TestCase):
    def test_every_search_matches_the_old_answer(self):
        rnd = random.Random(7)
        for _ in range(400):
            head = rnd.randint(0, 3_000_000)
            target = chain_ts(head) - rnd.choice([0, 1, 5, 300, 86_400, 30 * 86_400, 10 ** 9]) + rnd.choice([0, 0, 3])
            self.assertEqual(serial_one(target, head)[0], old_first_at_or_after(target, head, chain_ts(head)))
            self.assertEqual(dump_one(target, head)[0], old_last_at_or_before(target, head, chain_ts(head)))
            others = [target - rnd.randint(0, 86_400) for _ in range(3)]
            self.assertEqual(serial_many([target] + others, head)[0],
                             {t: old_first_at_or_after(t, head, chain_ts(head)) for t in [target] + others})


    def test_edges(self):
        for head in (0, 1, 2, 1_000, 1_001):
            for target in (chain_ts(head) + 10 ** 6, chain_ts(head), chain_ts(0) - 10 ** 6):  # floor == head included
                ts = chain_ts(head)
                self.assertEqual(serial_one(target, head)[0], old_first_at_or_after(target, head, ts), (head, target))
                self.assertEqual(dump_one(target, head)[0], old_last_at_or_before(target, head, ts), (head, target))


class FixedGrid(unittest.TestCase):
    HEAD = 2_000_000

    def test_no_probe_leaves_the_old_window(self):
        for search in (serial_one, dump_one):
            for back in (10, 3_600, 7 * 86_400):
                target = chain_ts(self.HEAD) - back
                lo = max(int(self.HEAD - back / BT * 1.5) - 1000, 0)
                _, seen = search(target, self.HEAD)
                self.assertTrue(seen and all(lo <= b <= self.HEAD for b in seen), (search.__name__, back))

    def test_the_head_is_never_probed(self):
        """Fable, Dec 6: a lagging node can return null for the head; the callers already know head_ts."""
        rnd = random.Random(11)
        for _ in range(300):
            head = rnd.randint(1, 3_000_000)
            target = chain_ts(head) - rnd.choice([0, 1, 5, 300, 86_400]) + rnd.choice([0, 3, 10 ** 6])
            for search in (serial_one, dump_one, lambda t, h: serial_many([t, t - 600], h)):
                self.assertNotIn(head, search(target, head)[1])

    def test_runs_minutes_apart_probe_the_same_blocks(self):
        target = chain_ts(self.HEAD) - 3 * 86_400
        for search in (serial_one, dump_one, lambda t, h: serial_many([t], h)):
            first, later = search(target, self.HEAD)[1], search(target, self.HEAD + 150)[1]
            self.assertEqual(set(later) - set(first), set())


if __name__ == "__main__":
    unittest.main()
