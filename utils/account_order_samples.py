"""
Samples an account's orders on a fixed time step, for long windows of the account's orders-vs-price chart.

A busy account changes its orders far too often to send every change over hours: the CoinDCX market maker we watch
re-prices about a dozen orders every few seconds and re-places them often, about 25,000 order rows an hour. So over a
long window each order appears once per time step while it is open, at its last price in that step. InfluxDB does the
per-step part (date_bin with last_value per order); this carries each open order from one step to the next, because an
order that didn't change during a step has no row in it.
"""
from collections import defaultdict
from typing import Dict, List

from utils.account_order_segments import OPEN_STATUSES


def account_order_samples(before: List[Dict], steps: List[Dict], window_start: float, window_end: float,
                          every: int) -> List[Dict]:
    """
    before: each order's last row before the window: {"order_id", "side", "price", "amount", "status"}.
    steps: each order's last row in each time step, the same fields plus "step" (epoch s, the step's start, a
        multiple of `every`, as InfluxDB's date_bin gives it).
    Returns one entry per order that was open at the end of some step in the window:
        {"order_id", "side", "points": [[time, price, amount], ...]}
    with one point per step while it was open (time in epoch s: the step's start, or the window's start for the
    first step), so a missing step means the order had closed.
    """
    state: Dict[str, Dict] = {}
    for row in before:
        _apply(state, row)
    by_step: Dict[int, List[Dict]] = defaultdict(list)
    for row in steps:
        by_step[int(round(row["step"]))].append(row)

    points: Dict[str, List[List]] = defaultdict(list)
    sides: Dict[str, str] = {}
    step = int(window_start // every) * every
    while step < window_end:
        for row in by_step.get(step, []):
            _apply(state, row)
        when = max(step, int(window_start))
        for order_id, row in state.items():
            points[order_id].append([when, row["price"], row.get("amount")])
            sides[order_id] = row.get("side")
        step += every
    return [{"order_id": order_id, "side": sides[order_id], "points": order_points}
            for order_id, order_points in points.items()]


def _apply(state: Dict[str, Dict], row: Dict):
    """An order's latest row: open with a price keeps it (at that price), anything else ends it."""
    order_id = row.get("order_id")
    if not order_id:
        return
    if row.get("status") in OPEN_STATUSES and row.get("price") is not None:
        state[order_id] = row
    else:
        state.pop(order_id, None)
