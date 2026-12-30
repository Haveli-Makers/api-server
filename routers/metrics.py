"""
Bot monitoring: reads back what bots write to InfluxDB (heartbeats, prices, orders, PnL), what account monitors write
(balances, open orders, fills and order book samples of one exchange account), and what the bot health watcher writes
(bot_up, bot_status_change). Every endpoint except /metrics/health needs INFLUXDB_ENABLED=true; see "Bot monitoring"
in the README for the tables.

Windows are given in minutes, from 5 up to 4320 (72 hours: InfluxDB 3 Core reads at most about 72 hours of a table
in one query), and end at `end` (UTC) or now. The account endpoints that draw over time (/balances,
/account-order-history, /fills, /market) also take `seconds` instead, from 1 up: under 5 minutes they send every row
as written, starting with the value in effect at the window's start (see SHORT_WINDOW_S).
"""
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from config import settings
from deps import get_influxdb_client
from services.influxdb_client import InfluxDBClient, InfluxDBError, InfluxDBUnavailable, QueryTooLarge, parse_time
from utils.account_order_samples import account_order_samples
from utils.account_order_segments import OPEN_STATUSES, account_order_segments
from utils.order_segments import FILL_EVENTS, build_segments

router = APIRouter(tags=["Bot Monitoring"], prefix="/metrics")

MAX_MINUTES = 72 * 60
MAX_SECONDS = MAX_MINUTES * 60
# Account windows under 5 minutes send every row as written, so a line spans the window even where nothing changed:
# prices and balances start with the row in effect at the window's start (moved to it), and prices end with the row
# still in effect at its end. A row is in effect while it is at most this old: the account monitor writes each pair's
# order book at least every 10 s, and every balance at each REST read (every 60 s by default).
SHORT_WINDOW_S = 5 * 60
MARKET_HOLD_S = 30
BALANCE_HOLD_S = 180
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
# bot_up points further apart than this mean the watcher was not running in between.
GAP_S = 30
# From this window length, an account's order history is sampled (about this many steps per window) instead of sent
# change by change: a busy account changes its orders ~25,000 times an hour.
SAMPLE_ORDERS_FROM_MINUTES = 60
ORDER_SAMPLES_PER_WINDOW = 360


def _minutes(default: int):
    return Query(default=default, ge=5, le=MAX_MINUTES, description="Window length in minutes (up to 72 hours)")


SECONDS = Query(default=None, ge=1, le=MAX_SECONDS,
                description="Window length in seconds, for windows under 5 minutes (1 up); replaces minutes")
END = Query(default=None, description="End of the window (UTC); now if left out")
EXCHANGE = Query(default=None, description="Only this exchange (for a bot that trades several markets)")
PAIR = Query(default=None, description="Only this trading pair (for a bot that trades several markets)")


# ---------------------------------------------------------------------------------------------------- health


@router.get("/health")
async def get_health(request: Request):
    """Whether bot monitoring is on, whether InfluxDB answers, and how the bot health watcher is doing."""
    client: Optional[InfluxDBClient] = getattr(request.app.state, "influxdb_client", None)
    watcher = getattr(request.app.state, "bot_health_watcher", None)
    if client is None:
        return {"enabled": False}
    reachable, error = True, None
    try:
        await client.query("SELECT 1")
    except InfluxDBError as e:
        reachable, error = False, str(e)
    return {
        "enabled": True,
        "database": client.database,
        "influxdb_reachable": reachable,
        "influxdb_error": error,
        "watcher": None if watcher is None else {
            "running": watcher.running,
            "last_check": _iso_epoch(watcher.last_check) if watcher.last_check else None,
            "last_error": watcher.last_error,
            "bots_watched": watcher.bots_watched,
        },
    }


# ---------------------------------------------------------------------------------------------- bot health


@router.get("/uptime")
async def get_uptime(minutes: int = _minutes(360), end: Optional[datetime] = END,
                     client: InfluxDBClient = Depends(get_influxdb_client)):
    """Uptime % per bot and level (process, strategy) over the window. Time a bot was stopped on purpose is left
    out."""
    return await _query(client, "SELECT bot, level, avg(up) * 100 AS uptime_pct, count(*) AS samples FROM bot_up "
                                f"WHERE {_window(minutes, end)[0]} GROUP BY bot, level ORDER BY bot, level")


@router.get("/uptime/timeline")
async def get_uptime_timeline(minutes: int = _minutes(360), end: Optional[datetime] = END,
                              client: InfluxDBClient = Depends(get_influxdb_client)):
    """Up and down runs per bot and level, ready to draw as a timeline."""
    return [{**segment, "start": _iso(segment["start"]), "end": _iso(segment["end"])}
            for segment in await _uptime_segments(client, minutes, end)]


@router.get("/incidents")
async def get_incidents(minutes: int = _minutes(1440), end: Optional[datetime] = END,
                        client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    Down periods per bot, newest first. kind is "hang" when the strategy loop stopped while the process kept
    beating, "crash" when the process stopped too, and "no heartbeat" when only the process heartbeat stopped.
    """
    down = [segment for segment in await _uptime_segments(client, minutes, end) if segment["state"] == "down"]
    strategy = [segment for segment in down if segment["level"] == "strategy"]
    process = [segment for segment in down if segment["level"] == "process"]

    def overlapping(segment: Dict, others: List[Dict]) -> List[Dict]:
        return [other for other in others if other["bot"] == segment["bot"]
                and other["start"] < segment["end"] and segment["start"] < other["end"]]

    incidents = []
    for segment in strategy:
        crashed = overlapping(segment, process)
        parts = [segment] + crashed
        incidents.append({"bot": segment["bot"], "kind": "crash" if crashed else "hang",
                          "start": min(part["start"] for part in parts), "end": max(part["end"] for part in parts),
                          "ongoing": any(part["ongoing"] for part in parts)})
    for segment in process:
        if not overlapping(segment, strategy):
            incidents.append({"bot": segment["bot"], "kind": "no heartbeat", "start": segment["start"],
                              "end": segment["end"], "ongoing": segment["ongoing"]})
    incidents.sort(key=lambda incident: incident["start"], reverse=True)
    return [{**incident, "duration_s": round((incident["end"] - incident["start"]).total_seconds()),
             "start": _iso(incident["start"]), "end": _iso(incident["end"])} for incident in incidents]


@router.get("/status-changes")
async def get_status_changes(minutes: int = _minutes(1440), end: Optional[datetime] = END,
                             bot: Optional[str] = Query(default=None),
                             limit: int = Query(default=50, ge=1, le=500),
                             client: InfluxDBClient = Depends(get_influxdb_client)):
    """What the bot health watcher noticed, newest first: down, up again, stopped, started."""
    bot_filter = f" AND bot = '{_name(bot, 'bot')}'" if bot else ""
    return await _query(client, "SELECT time, bot, level, state, message FROM bot_status_change "
                                f"WHERE {_window(minutes, end)[0]}{bot_filter} ORDER BY time DESC LIMIT {limit}")


# --------------------------------------------------------------------------------------------- bots and PnL


@router.get("/bots")
async def get_bots(client: InfluxDBClient = Depends(get_influxdb_client)):
    """Bots that reported a price in the last day, with the exchange and pair they trade."""
    return await _query(client, "SELECT DISTINCT bot, exchange, pair FROM bot_price "
                                "WHERE time > now() - INTERVAL '1 day' ORDER BY bot, exchange, pair")


@router.get("/pnl")
async def get_pnl(minutes: int = _minutes(360), end: Optional[datetime] = END, bot: Optional[str] = Query(default=None),
                  client: InfluxDBClient = Depends(get_influxdb_client)):
    """PnL per bot and controller, averaged per time bucket (10 seconds to 15 minutes, by window length)."""
    bot_filter = f" AND bot = '{_name(bot, 'bot')}'" if bot else ""
    return await _query(
        client,
        f"SELECT date_bin(INTERVAL '{_pnl_bucket(minutes)}', time) AS time, bot, controller, "
        "avg(global_pnl_quote) AS global_pnl_quote, avg(realized_pnl_quote) AS realized_pnl_quote, "
        "avg(unrealized_pnl_quote) AS unrealized_pnl_quote, max(volume_traded) AS volume_traded "
        f"FROM controller_performance WHERE {_window(minutes, end)[0]}{bot_filter} GROUP BY 1, 2, 3 ORDER BY 1")


@router.get("/orders")
async def get_orders(bot: str, minutes: int = _minutes(60), end: Optional[datetime] = END,
                     exchange: Optional[str] = EXCHANGE, pair: Optional[str] = PAIR,
                     client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    Everything the orders-vs-price chart needs for one bot: its price, one segment per order (placed until filled,
    cancelled or now), its fills (partial and final), and the grid's reference price. exchange and pair narrow it
    to one market, for a bot that trades several.
    """
    bot = _name(bot, "bot")
    window, start, stop = _window(minutes, end)
    bot_window = f"bot = '{bot}' AND {window}"
    where = bot_window + _market_filter(exchange, pair)
    bucket = _price_bucket_seconds(minutes)
    if bucket is None:
        price = await _query(client, f"SELECT time, best_bid, best_ask, mid_price FROM bot_price WHERE {where} "
                                     "ORDER BY time")
    else:
        price = await _query(client, f"SELECT date_bin(INTERVAL '{bucket} seconds', time) AS time, "
                                     "avg(best_bid) AS best_bid, avg(best_ask) AS best_ask, avg(mid_price) AS mid_price "
                                     f"FROM bot_price WHERE {where} GROUP BY 1 ORDER BY 1")
    events = await _query(client, f"SELECT * FROM order_event WHERE {where} ORDER BY time")
    written = await _fields_written(client, "open_order", "grid_state")
    values = "".join(f", {function}({field}) AS {field}" for function, field in
                     (("avg", "price"), ("max", "amount"), ("max", "level")) if ("open_order", field) in written)
    snapshots = await _query(client, "SELECT order_id, side, min(time) AS first_seen, max(time) AS last_seen"
                                     f"{values} FROM open_order WHERE {where} GROUP BY order_id, side")
    # One snapshot lists the open orders of every market the bot trades, so the latest one is looked up across all
    # of them: a market with nothing open writes no rows, and its last order must still count as gone.
    latest = await _query(client, f"SELECT max(time) AS t FROM open_order WHERE {bot_window}")
    reference = []
    if ("grid_state", "reference_price") in written:
        reference = await _query(client, f"SELECT time, reference_price FROM grid_state WHERE {where} ORDER BY time")

    segments = build_segments(
        events=[{**event, "time": _epoch(event["time"])} for event in events],
        snapshots=[{**snapshot, "first_seen": _epoch(snapshot["first_seen"]),
                    "last_seen": _epoch(snapshot["last_seen"])} for snapshot in snapshots],
        window_start=start, window_end=stop,
        latest_snapshot=_epoch(latest[0]["t"]) if latest and latest[0].get("t") else None)
    for segment in segments:
        segment["start"] = _iso_epoch(segment["start"])
        segment["end"] = _iso_epoch(segment["end"])
    fills = [{"time": event["time"], "order_id": event["order_id"], "side": event.get("side"),
              "price": event.get("price"), "amount": event.get("amount"),
              "partial": event["event"] == "partially_filled", "level": event.get("level"),
              "realized_pnl": event.get("realized_pnl")}
             for event in events if event.get("event") in FILL_EVENTS]
    return {"bot": bot, "exchange": exchange, "pair": pair, "price": price, "segments": segments, "fills": fills,
            "reference": reference}


@router.get("/ladder")
async def get_ladder(bot: str, exchange: Optional[str] = EXCHANGE, pair: Optional[str] = PAIR,
                     client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    One bot right now: the orders in its latest open-order snapshot (highest price first, those without a price last),
    its price, grid state and PnL. exchange and pair narrow it to one market, for a bot that trades several.
    """
    bot = _name(bot, "bot")
    market = _market_filter(exchange, pair)
    rows = await _query(client, f"SELECT * FROM open_order WHERE bot = '{bot}' "
                                "AND time > now() - INTERVAL '1 minute' ORDER BY time DESC")
    orders, snapshot_age = [], None
    if rows:
        newest = _epoch(rows[0]["time"])  # the latest snapshot, which covers every market the bot trades
        mine = [row for row in rows if (not exchange or row.get("exchange") == exchange)
                and (not pair or row.get("pair") == pair)]
        if mine:
            snapshot_age = time.time() - _epoch(mine[0]["time"])
        if time.time() - newest <= 15:  # a bot that stopped writes no snapshots, so an old one means "nothing open"
            # InfluxDB leaves an empty field out of the row: a market order has no price.
            orders = [{"price": None, **row} for row in mine if newest - _epoch(row["time"]) < 1]
            orders.sort(key=lambda order: -(order["price"] or 0))

    async def latest(table: str, condition: str = "") -> Optional[Dict]:
        found = await _query(client, f"SELECT * FROM {table} WHERE bot = '{bot}'{condition} "
                                     "AND time > now() - INTERVAL '5 minutes' ORDER BY time DESC LIMIT 1")
        return found[0] if found else None

    state = await latest("grid_state", market)
    # PnL rows carry no market, only the controller: with a market picked, use the controller whose grid trades it.
    controller = (state or {}).get("controller")
    by_controller = f" AND controller = '{controller}'" if market and controller and SAFE_NAME.match(controller) else ""
    return {"bot": bot, "exchange": exchange, "pair": pair, "orders": orders, "snapshot_age_s": snapshot_age,
            "price": await latest("bot_price", market), "state": state,
            "performance": await latest("controller_performance", by_controller)}


# ------------------------------------------------------------------------------------------------- accounts

ACCOUNT = Query(description="The account's name, as its account monitor writes it")
ACCOUNT_EXCHANGE = Query(description="The exchange of that account")


@router.get("/accounts")
async def get_accounts(client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    Accounts an account monitor wrote about in the last day, each with its latest update: when (age_s), what it
    could read (balances_ok, orders_ok, fills_ok), counts, and any error.
    """
    rows = await _query(
        client,
        "SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY account, exchange ORDER BY time DESC) AS newest "
        "FROM account_update WHERE time > now() - INTERVAL '1 day') WHERE newest = 1 ORDER BY account, exchange")
    now = time.time()
    return [{**{key: value for key, value in row.items() if key != "newest"}, "age_s": now - _epoch(row["time"])}
            for row in rows]


@router.get("/balances")
async def get_balances(account: str = ACCOUNT, exchange: str = ACCOUNT_EXCHANGE, minutes: int = _minutes(360),
                       seconds: Optional[int] = SECONDS, end: Optional[datetime] = END,
                       client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    One account's balances: `latest`, what it holds now per asset (assets at zero left out), and `history`, total and
    available per asset over the window: the last value in each time bucket, since a balance is a level (an average
    would hide a balance that dropped to zero mid-bucket). Under 5 minutes, every row as written instead, starting
    with each asset's balance at the window's start.
    """
    where = _account_filter(account, exchange)
    length = _length(minutes, seconds)
    latest = await _query(
        client,
        "SELECT asset, total, available, time FROM (SELECT asset, total, available, time, "
        "row_number() OVER (PARTITION BY asset ORDER BY time DESC) AS newest "
        f"FROM account_balance WHERE {where} AND time > now() - INTERVAL '1 day') "
        "WHERE newest = 1 AND total > 0 ORDER BY asset")
    window, start, _ = _window_seconds(length, end)
    if length < SHORT_WINDOW_S:
        before = await _query(
            client,
            "SELECT asset, total, available FROM (SELECT asset, total, available, "
            "row_number() OVER (PARTITION BY asset ORDER BY time DESC) AS newest FROM account_balance "
            f"WHERE {where} AND {_span_seconds(length + BALANCE_HOLD_S, length, end)}) WHERE newest = 1 ORDER BY asset")
        rows = await _query(client, "SELECT time, asset, total, available FROM account_balance "
                                    f"WHERE {where} AND {window} ORDER BY time, asset")
        history = [{**row, "time": _row_time(start)} for row in before] + rows
    else:
        history = await _query(
            client,
            f"SELECT date_bin(INTERVAL '{_pnl_bucket(length / 60)}', time) AS time, asset, "
            "last_value(total ORDER BY time) AS total, last_value(available ORDER BY time) AS available "
            f"FROM account_balance WHERE {where} AND {window} GROUP BY 1, 2 ORDER BY 1, 2")
    return {"account": account, "exchange": exchange, "latest": latest, "history": history}


@router.get("/account-orders")
async def get_account_orders(account: str = ACCOUNT, exchange: str = ACCOUNT_EXCHANGE,
                             client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    The account's open orders now, whoever placed them (any bot, or a person), highest price first.
    `mode` is how its account monitor reads the account: "stream" (every change as it happens, checked over REST every
    minute) or "rest" (a read every few seconds). checked_age_s is how old its latest REST read of the open orders is,
    and `error` the latest read's error.
    """
    where = _account_filter(account, exchange)
    latest = await _query(client, f"SELECT * FROM account_update WHERE {where} "
                                  "AND time > now() - INTERVAL '1 day' ORDER BY time DESC LIMIT 1")
    read = await _query(client, f"SELECT time FROM account_update WHERE {where} AND orders_ok = true "
                                "AND time > now() - INTERVAL '1 day' ORDER BY time DESC LIMIT 1")
    answer = {"account": account, "exchange": exchange, "orders": [],
              "mode": latest[0].get("mode") if latest else None, "checked_age_s": None,
              "error": (latest[0].get("error") or None) if latest else None}
    if not read:
        return answer
    answer["checked_age_s"] = time.time() - _epoch(str(read[0]["time"]))
    # The monitor writes a row per order change, and every open order at least every 30 minutes.
    statuses = ", ".join(f"'{status}'" for status in sorted(OPEN_STATUSES))
    orders = await _query(
        client,
        "SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY order_id ORDER BY time DESC) AS newest "
        f"FROM account_order WHERE {where} AND time > now() - INTERVAL '2 hours') "
        f"WHERE newest = 1 AND status IN ({statuses})")
    answer["orders"] = sorted(({key: value for key, value in order.items() if key != "newest"} for order in orders),
                              key=lambda order: -(order.get("price") or 0))
    return answer


@router.get("/account-order-history")
async def get_account_order_history(account: str = ACCOUNT, exchange: str = ACCOUNT_EXCHANGE,
                                    pair: str = Query(description="The trading pair, e.g. ETH-INR"),
                                    minutes: int = _minutes(60), seconds: Optional[int] = SECONDS,
                                    end: Optional[datetime] = END,
                                    client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    Everything the account's orders-vs-price chart needs for one pair: the price (best bid, best ask, mid), the
    orders, and the fills. Orders placed by anyone on the account are included.

    Windows under an hour give `segments`: one per order and price, from when it was seen open until it closed, its
    price changed or now, with how it ended. From an hour up, `sampled_every_s` is set and `orders` holds each order
    sampled on that step instead (about 360 steps a window): {"order_id", "side", "points": [[epoch s, price, amount],
    ...]}, one point per step while it was open. A busy account changes its orders far too often to send each change
    over hours. Under 5 minutes the price spans the window (see SHORT_WINDOW_S).
    """
    pair = _name(pair, "pair")
    where = f"{_account_filter(account, exchange)} AND pair = '{pair}'"
    length = _length(minutes, seconds)
    window, start, stop = _window_seconds(length, end)
    # An order open before the window has a row from at most 30 minutes before it (its refresh row).
    lookback = min(length + 35 * 60, MAX_SECONDS)
    every = _order_step_seconds(length)
    segments: List[Dict] = []
    orders: List[Dict] = []
    if every is None:
        rows = await _query(client, "SELECT time, order_id, client_order_id, side, price, amount, filled, status "
                                    f"FROM account_order WHERE {where} AND {_window_seconds(lookback, end)[0]} "
                                    "ORDER BY time")
        segments = account_order_segments([{**row, "time": _epoch(row["time"])} for row in rows], start, stop)
        for segment in segments:  # to the millisecond: a window can be a second long
            segment["start"], segment["end"] = _row_time(segment["start"]), _row_time(segment["end"])
    else:
        last = ", ".join(f"last_value({field} ORDER BY time) AS {field}" for field in ("price", "amount", "status"))
        # At the longest window there is no room for a lookback, and InfluxDB rejects an empty time span.
        before = (await _query(client, f"SELECT order_id, side, {last} FROM account_order WHERE {where} AND "
                                       f"{_span_seconds(lookback, length, end)} GROUP BY order_id, side")
                  if lookback > length else [])
        steps = await _query(client, f"SELECT date_bin(INTERVAL '{every} seconds', time) AS step, order_id, side, "
                                     f"{last} FROM account_order WHERE {where} AND {window} GROUP BY 1, 2, 3 ORDER BY 1")
        orders = account_order_samples(before, [{**row, "step": _epoch(row["step"])} for row in steps], start, stop,
                                       every)
    market = f"exchange = '{_name(exchange, 'exchange')}' AND pair = '{pair}'"
    bucket = _price_bucket_seconds(length / 60)
    if length < SHORT_WINDOW_S:
        price = await _market_rows(client, "best_bid, best_ask, mid_price", market, length, end)
    elif bucket is None:
        price = await _query(client, f"SELECT time, best_bid, best_ask, mid_price FROM market WHERE {market} AND "
                                     f"{window} ORDER BY time")
    else:
        price = await _query(client, f"SELECT date_bin(INTERVAL '{bucket} seconds', time) AS time, "
                                     "avg(best_bid) AS best_bid, avg(best_ask) AS best_ask, avg(mid_price) AS mid_price "
                                     f"FROM market WHERE {market} AND {window} GROUP BY 1 ORDER BY 1")
    fills = [{key: row.get(key) for key in ("time", "trade_id", "order_id", "side", "price", "amount", "fee")}
             for row in await _query(client, f"SELECT * FROM ({_each_trade_once(where, window)}) ORDER BY time")]
    return {"account": account, "exchange": exchange, "pair": pair, "price": price, "segments": segments,
            "orders": orders, "sampled_every_s": every, "until": _iso_epoch(stop), "fills": fills}


@router.get("/fills")
async def get_fills(account: str = ACCOUNT, exchange: str = ACCOUNT_EXCHANGE, minutes: int = _minutes(1440),
                    seconds: Optional[int] = SECONDS, end: Optional[datetime] = END,
                    pair: Optional[str] = Query(default=None, description="Only this pair"),
                    limit: int = Query(default=500, ge=1, le=5000),
                    client: InfluxDBClient = Depends(get_influxdb_client)):
    """The account's fills in the window, newest first: price, amount, quote amount and fee of each trade, once each."""
    where = _account_filter(account, exchange) + (f" AND pair = '{_name(pair, 'pair')}'" if pair else "")
    window = _window_seconds(_length(minutes, seconds), end)[0]
    rows = await _query(client, f"SELECT * FROM ({_each_trade_once(where, window)}) ORDER BY time DESC LIMIT {limit}")
    return [{key: value for key, value in row.items() if key != "copy"} for row in rows]


# ------------------------------------------------------------------------------------------------- markets


@router.get("/markets")
async def get_markets(client: InfluxDBClient = Depends(get_influxdb_client)):
    """Markets with order book samples in the last day."""
    return await _query(client, "SELECT DISTINCT exchange, pair FROM market WHERE time > now() - INTERVAL '1 day' "
                                "ORDER BY exchange, pair")


@router.get("/feeds")
async def get_feeds(client: InfluxDBClient = Depends(get_influxdb_client)):
    """Per market: the latest sample, and book_age_s, the seconds since its order book last changed."""
    rows = await _query(client, "SELECT exchange, pair, time, book_age_s, mid_price, spread_pct FROM market "
                                "WHERE time > now() - INTERVAL '2 minutes' ORDER BY time DESC")
    latest: Dict[Tuple[str, str], Dict] = {}
    for row in rows:
        latest.setdefault((row["exchange"], row["pair"]), row)
    return [{**row, "sample_age_s": time.time() - _epoch(row["time"])} for row in latest.values()]


@router.get("/market")
async def get_market(exchange: str, pair: str, minutes: int = _minutes(60), seconds: Optional[int] = SECONDS,
                     end: Optional[datetime] = END, client: InfluxDBClient = Depends(get_influxdb_client)):
    """
    One market over time: best bid and ask, mid price, spread %, quote depth within 1% on each side, book age. Under 5
    minutes, every row as written, spanning the window (see SHORT_WINDOW_S).
    """
    exchange, pair = _name(exchange, "exchange"), _name(pair, "pair")
    market = f"exchange = '{exchange}' AND pair = '{pair}'"
    length = _length(minutes, seconds)
    if length < SHORT_WINDOW_S:
        return await _market_rows(client, "best_bid, best_ask, mid_price, spread_pct, bid_depth_quote_1_0 AS "
                                          "bid_depth_1pct, ask_depth_quote_1_0 AS ask_depth_1pct, book_age_s",
                                  market, length, end)
    bucket = _price_bucket_seconds(length / 60) or 1
    return await _query(
        client,
        f"SELECT date_bin(INTERVAL '{bucket} seconds', time) AS time, avg(best_bid) AS best_bid, "
        "avg(best_ask) AS best_ask, avg(mid_price) AS mid_price, "
        "avg(spread_pct) AS spread_pct, avg(bid_depth_quote_1_0) AS bid_depth_1pct, "
        "avg(ask_depth_quote_1_0) AS ask_depth_1pct, max(book_age_s) AS book_age_s "
        f"FROM market WHERE {market} AND {_window_seconds(length, end)[0]} GROUP BY 1 ORDER BY 1")


# ------------------------------------------------------------------------------------------------- helpers


async def _query(client: InfluxDBClient, sql: str) -> List[Dict]:
    """Run a query; a table nobody has written to yet gives no rows. InfluxDB problems become HTTP errors."""
    try:
        return await client.query(sql, missing_table_ok=True)
    except QueryTooLarge as e:
        raise HTTPException(status_code=422, detail=f"Window too large for InfluxDB; use a shorter one. {e}")
    except InfluxDBUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    except InfluxDBError as e:
        raise HTTPException(status_code=502, detail=str(e))


async def _fields_written(client: InfluxDBClient, *tables: str) -> Set[Tuple[str, str]]:
    """
    The (table, field) pairs written at least once. InfluxDB adds a field to a table on the first write that has it,
    and rejects a query that names one before that: `level`, for example, comes only from bots that run a grid.
    """
    names = ", ".join(f"'{table}'" for table in tables)
    rows = await _query(client, "SELECT table_name, column_name FROM information_schema.columns "
                                f"WHERE table_name IN ({names})")
    return {(row["table_name"], row["column_name"]) for row in rows}


async def _uptime_segments(client: InfluxDBClient, minutes: int, end: Optional[datetime]) -> List[Dict]:
    """
    Up and down runs per bot and level. InfluxDB finds the changes itself (a window function), so a 3-day window
    costs a few dozen rows instead of every point the watcher wrote. A bot's last run is ongoing only if the watcher
    still wrote about it at the window's end: it stops for a bot that stopped on purpose or has been silent for hours.
    """
    window, _, stop = _window(minutes, end)
    step = timedelta(seconds=settings.influxdb.watcher_interval)
    changes = await _query(
        client,
        "SELECT bot, level, time, up, prev_time FROM ("
        " SELECT bot, level, time, up,"
        "  lag(up) OVER (PARTITION BY bot, level ORDER BY time) AS prev_up,"
        "  lag(time) OVER (PARTITION BY bot, level ORDER BY time) AS prev_time"
        f" FROM bot_up WHERE {window})"
        f" WHERE prev_up IS NULL OR up <> prev_up OR time - prev_time > INTERVAL '{GAP_S} seconds'"
        " ORDER BY bot, level, time")
    last_seen = {(row["bot"], row["level"]): parse_time(row["last"]) for row in await _query(
        client, f"SELECT bot, level, max(time) AS last FROM bot_up WHERE {window} GROUP BY bot, level")}

    segments: List[Dict] = []
    open_segments: Dict[Tuple[str, str], Dict] = {}
    for row in changes:
        key = (row["bot"], row["level"])
        at = parse_time(row["time"])
        current = open_segments.get(key)
        if current is not None:
            previous = parse_time(row["prev_time"]) if row.get("prev_time") else None
            after_gap = previous is not None and (at - previous).total_seconds() > GAP_S
            current["end"] = previous + step if after_gap else at
            segments.append(current)
        open_segments[key] = {"bot": key[0], "level": key[1], "state": "up" if row["up"] else "down", "start": at}
    for key, current in open_segments.items():
        last = last_seen.get(key, current["start"])
        current["end"] = last + step
        current["ongoing"] = stop - last.timestamp() <= max(GAP_S, 2 * step.total_seconds())
        segments.append(current)
    for segment in segments:
        segment.setdefault("ongoing", False)
        segment["duration_s"] = round((segment["end"] - segment["start"]).total_seconds())
    return segments


def _account_filter(account: str, exchange: str) -> str:
    return f"account = '{_name(account, 'account')}' AND exchange = '{_name(exchange, 'exchange')}'"


def _name(value: str, what: str) -> str:
    """Names go into SQL, so only letters, digits and . _ - are allowed."""
    if not SAFE_NAME.match(value):
        raise HTTPException(status_code=400, detail=f"Invalid {what}: {value!r}")
    return value


def _market_filter(exchange: Optional[str], pair: Optional[str]) -> str:
    """The SQL for the optional exchange and pair filters; empty when neither is given."""
    return ((f" AND exchange = '{_name(exchange, 'exchange')}'" if exchange else "")
            + (f" AND pair = '{_name(pair, 'pair')}'" if pair else ""))


def _length(minutes: int, seconds: Optional[int]) -> int:
    """A window's length in seconds: `seconds` when given, otherwise `minutes`."""
    return seconds if seconds is not None else minutes * 60


def _interval(seconds: int) -> str:
    """An SQL interval, in minutes when it is whole minutes."""
    return f"INTERVAL '{seconds // 60} minutes'" if seconds % 60 == 0 else f"INTERVAL '{seconds} seconds'"


def _window(minutes: int, end: Optional[datetime]) -> Tuple[str, float, float]:
    """The SQL time filter, and the window's start and end as epoch seconds."""
    return _window_seconds(minutes * 60, end)


def _window_seconds(seconds: int, end: Optional[datetime]) -> Tuple[str, float, float]:
    """_window for a length in seconds."""
    if end is None:
        stop = time.time()
        return f"time > now() - {_interval(seconds)}", stop - seconds, stop
    end = _utc(end).replace(microsecond=0)  # whole seconds, as in the SQL: a window can be one second long
    stamp = end.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (f"time > to_timestamp('{stamp}') - {_interval(seconds)} AND time <= to_timestamp('{stamp}')",
            end.timestamp() - seconds, end.timestamp())


def _pnl_bucket(minutes: float) -> str:
    return ("10 seconds" if minutes <= 60 else "1 minute" if minutes <= 360
            else "5 minutes" if minutes <= 1440 else "15 minutes")


def _span_seconds(older: int, newer: int, end: Optional[datetime]) -> str:
    """The SQL time filter from `older` up to `newer` seconds before the window's end."""
    if end is None:
        return f"time > now() - {_interval(older)} AND time <= now() - {_interval(newer)}"
    stamp = _utc(end).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (f"time > to_timestamp('{stamp}') - {_interval(older)} AND "
            f"time <= to_timestamp('{stamp}') - {_interval(newer)}")


def _order_step_seconds(seconds: int) -> Optional[int]:
    """None: every order change (windows under an hour). Otherwise the sampling step: 10 s for an hour, 1 minute for
    6 hours, 4 minutes for 24 hours, 12 minutes for 3 days."""
    if seconds < SAMPLE_ORDERS_FROM_MINUTES * 60:
        return None
    return max(5, round(seconds / ORDER_SAMPLES_PER_WINDOW))


def _each_trade_once(where: str, window: str) -> str:
    """
    SQL for an account's fills in a window, each trade once, with a `copy` column (always 1). An account monitor
    writes the last day's trades again each time it starts. InfluxDB keeps one copy, but InfluxDB 3 Core (3.12.2) can
    return both until it has saved the newer one to disk, so a trade would show twice for a few minutes.
    """
    return ("SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY pair, side, trade_id ORDER BY time DESC) AS copy "
            f"FROM account_fill WHERE {where} AND {window}) WHERE copy = 1")


async def _market_rows(client: InfluxDBClient, columns: str, market: str, seconds: int,
                       end: Optional[datetime]) -> List[Dict]:
    """
    A market's rows over a short window, as written, spanning it: the row in effect at the window's start moved to the
    start, then the rows inside it, then the last one carried on to the window's end (see SHORT_WINDOW_S). The book
    age grows by the time a row is moved.
    """
    window, start, stop = _window_seconds(seconds, end)
    before = await _query(client, f"SELECT time, {columns} FROM market WHERE {market} AND "
                                  f"{_span_seconds(seconds + MARKET_HOLD_S, seconds, end)} ORDER BY time DESC LIMIT 1")
    rows = await _query(client, f"SELECT time, {columns} FROM market WHERE {market} AND {window} ORDER BY time")
    framed = [_moved(before[0], start)] if before else []
    framed += rows
    last = rows[-1] if rows else (before[0] if before else None)
    if last is not None and 0 < stop - _epoch(last["time"]) <= MARKET_HOLD_S:
        framed.append(_moved(last, stop))
    return framed


def _moved(row: Dict, to: float) -> Dict:
    """A copy of a row at another time (epoch s); its book age, if it has one, grows by the move."""
    moved = {**row, "time": _row_time(to)}
    if row.get("book_age_s") is not None:
        moved["book_age_s"] = row["book_age_s"] + to - _epoch(row["time"])
    return moved


def _row_time(value: float) -> str:
    """Epoch seconds as InfluxDB writes a row's time (UTC, no zone), to the microsecond."""
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def _price_bucket_seconds(minutes: int) -> Optional[int]:
    """None means every point (short windows)."""
    return None if minutes <= 30 else 5 if minutes <= 120 else 30 if minutes <= 720 else 120


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_epoch(value: float) -> str:
    return _iso(datetime.fromtimestamp(value, tz=timezone.utc))


def _epoch(value: str) -> float:
    return parse_time(value).timestamp()
