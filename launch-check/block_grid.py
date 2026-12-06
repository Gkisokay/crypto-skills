"""A fixed grid for block-by-time bisection, so runs started at different heads probe (and cache) the same blocks."""


def bracket(lo, head):
    """(a, b) with a <= lo and b >= head, b - a a power of two and a a multiple of it. Every interval a bisection of
    [a, b] visits is a node of one fixed binary tree, so its midpoints don't depend on the exact lo or head."""
    size = 1
    while (lo // size) * size + size < head:
        size *= 2
    a = (lo // size) * size
    return a, a + size
