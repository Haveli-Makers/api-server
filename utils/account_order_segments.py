"""
Turns an account's order rows into one segment per order and price, for the account's orders-vs-price chart: a line
at the order's price from when it was seen open until it closed, its price changed, or the window ends.

The account monitor writes an account_order row each time it sees an order change (seen open, filled in part, price
changed, closed), and writes an open order again at least every 30 minutes (a refresh row), so rows from 35 minutes
before a window tell which orders were already open when it began.
"""
from collections import defaultdict
from typing import Dict, List

# CoinDCX's names for an order that is still live; "open" is also what REST reads give.
OPEN_STATUSES = {"init", "open", "partially_filled", "untriggered"}
SEGMENT_FIELDS = ("order_id", "client_order_id", "side", "price", "amount", "filled")


def account_order_segments(rows: List[Dict], window_start: float, window_end: float) -> List[Dict]:
    """
    rows: {"time" (epoch s), "order_id", "client_order_id", "side", "price", "amount", "filled", "status"}.
    Returns segments sorted by start, each with "start" and "end" (epoch s, inside the window) and an "outcome":
    "open" when the order was still open at the window's end, "repriced" when it moved to another price (the next
    segment goes on from there), otherwise the status it ended with (filled, cancelled, closed, rejected, ...).
    """
    by_order: Dict[str, List[Dict]] = defaultdict(list)
    for row in sorted(rows, key=lambda row: row["time"]):
        if row.get("order_id"):
            by_order[row["order_id"]].append(row)

    segments = []
    for order_rows in by_order.values():
        current = None
        for row in order_rows:
            is_open = row.get("status") in OPEN_STATUSES and row.get("price") is not None
            if current is not None and (not is_open or row["price"] != current["price"]):
                current["end"] = row["time"]
                current["outcome"] = "repriced" if is_open else (row.get("status") or "closed")
                segments.append(current)
                current = None
            if is_open and current is None:
                current = {**{key: row.get(key) for key in SEGMENT_FIELDS}, "start": row["time"]}
            elif is_open:
                current.update(amount=row.get("amount"), filled=row.get("filled"))
        if current is not None:
            current.update(end=window_end, outcome="open")
            segments.append(current)

    clipped = []
    for segment in segments:
        start, end = max(segment["start"], window_start), min(segment["end"], window_end)
        if end >= start:
            clipped.append({**segment, "start": start, "end": end})
    clipped.sort(key=lambda segment: segment["start"])
    return clipped
