# InfluxDB monitoring: api-server

The api-server runs InfluxDB 3, watches bot health, and serves the monitoring data under `/metrics` for the
dashboard. Bots and account monitors write the data; hummingbot's `docs/INFLUXDB_MONITORING.md` covers that side, and
the dashboard repo's `INFLUXDB_MONITORING.md` covers the pages.

## Why InfluxDB

Before, a bot's data reached the api-server over MQTT, and the api-server kept only the latest values: the last
heartbeat and the latest performance. Market data was sampled into Postgres every 15 minutes. Nothing could answer
"was the bot up all night?", "when did it hang?" or "where were its orders against the price?".

A proof of concept in November 2026 tried InfluxDB 3 Core (free, open source, queried with SQL). Four days of three
bots came to 2.7 million rows in 78 MB, queries took 23–65 ms, and InfluxDB used about 0.5 GB of memory. The team
then decided:

- InfluxDB 3 Core lives in this repo's Docker compose, one per environment, only reachable from this machine. Data is
  kept 14 days.
- Bots write to it directly; MQTT stays for bot commands only.
- This API reads it; the dashboard draws the charts (no Grafana). Long-range reports stay in Postgres.

## What the api-server does

- **Runs InfluxDB 3 Core.** It's the `influxdb` service in `docker-compose.yml`: profile `monitoring`, container
  `hummingbot-influxdb`, port `127.0.0.1:8181` only. Its admin token is created inside its volume on the first start.
- **Creates the database.** At startup it creates `hbot` with 14-day retention. If `hbot` exists, it sets its
  retention: a bot's first write may have created the database, and InfluxDB then keeps data forever.
- **Hands bots the settings.** Every bot it deploys gets `INFLUXDB_URL` (from `INFLUXDB_BOT_URL`), `INFLUXDB_TOKEN`
  (from `INFLUXDB_BOT_TOKEN`, or the admin token) and `INFLUXDB_DATABASE`, so it writes without extra setup.
- **Watches bot health** every 5 seconds (see below).
- **Serves `/metrics`**, with the same login as the rest of the API.

All of this is off unless `INFLUXDB_ENABLED=true`.

## Setup

1. Start InfluxDB:
   ```bash
   make monitoring
   ```
   It starts InfluxDB and prints three lines: `INFLUXDB_ENABLED=true`, `INFLUXDB_TOKEN=apiv3_...` and
   `COMPOSE_PROFILES=monitoring`.
2. Add those lines to `.env` and restart the API. The log says `Bot monitoring on: InfluxDB <url>, database hbot`,
   with `http://influxdb:8181` in Docker or `http://localhost:8181` outside it.
3. Check it:
   ```bash
   curl -u admin:admin http://localhost:8000/metrics/health
   ```
   It should answer with `enabled: true` and `influxdb_reachable: true`.

`make stop` stops everything, InfluxDB included. The data lives in the compose volume `influxdb-data` (Docker names it
after the folder, e.g. `api-server_influxdb-data`). Removing it deletes the data and the token, and the next start
makes a new token.

To run the API outside Docker, export the same variables instead of using `.env`:

```bash
export INFLUXDB_ENABLED=true INFLUXDB_TOKEN=$(docker exec hummingbot-influxdb sh -c 'cat "$INFLUXDB3_ADMIN_TOKEN_FILE"' | python -c "import json,sys; print(json.load(sys.stdin)['token'])")
```

### A token for the bots

Optional. By default the bots get the API's own admin token. With a token of their own, you can revoke or replace it
without touching the API's:

1. Create it. It's shown only once:
   ```bash
   docker exec hummingbot-influxdb sh -c 'INFLUXDB3_AUTH_TOKEN=$(sed -nE "s/.*\"token\": *\"([^\"]+)\".*/\1/p" "$INFLUXDB3_ADMIN_TOKEN_FILE") influxdb3 create token --admin --name bots'
   ```
2. Add it to `.env` as `INFLUXDB_BOT_TOKEN=apiv3_...` and restart the API. Bots deployed from then on use it.

To revoke it, run the same command with `influxdb3 delete token --token-name bots --yes` at the end. Bots that use it
can't write any more; the API goes on.

It has the same rights as the API's token: InfluxDB 3 Core has only admin tokens (see Limits and security).

## Settings

| Variable | Default | What it does |
|---|---|---|
| `INFLUXDB_ENABLED` | `false` | Turns monitoring on |
| `INFLUXDB_URL` | `http://localhost:8181` | InfluxDB as this API reaches it (Docker Compose sets `http://influxdb:8181`) |
| `INFLUXDB_BOT_URL` | `http://localhost:8181` | InfluxDB as deployed bots reach it (they use host networking) |
| `INFLUXDB_TOKEN` | – | The admin token, printed by `make monitoring` |
| `INFLUXDB_BOT_TOKEN` | – | The token deployed bots get; the admin token if it is left out |
| `INFLUXDB_DATABASE` | `hbot` | Database name |
| `INFLUXDB_RETENTION` | `14d` | How long data is kept; applied each time the API starts |
| `INFLUXDB_WATCHER_INTERVAL` | `5` | Seconds between health checks |
| `INFLUXDB_PROCESS_TIMEOUT` | `20` | Seconds without a process heartbeat before a bot is down |
| `INFLUXDB_STRATEGY_TIMEOUT` | `10` | Seconds without a strategy heartbeat before its loop is down |

## Endpoints

Every endpoint except `/metrics/health` answers 503 while monitoring is off. Windows are given in minutes, from 5 up
to 4320 (3 days), with an optional `end` time (UTC).

The account endpoints that draw over time (`/metrics/balances`, `/metrics/account-order-history`, `/metrics/fills`,
`/metrics/market`) also take `seconds=` instead, from 1, for windows under 5 minutes. These send every row as written.
Prices and balances start with the value in effect at the window's start, and a price also runs on to the window's
end, so a line spans even a 1-second window while the account monitor is running. `/metrics/fills` and the fills in
`/metrics/account-order-history` list each trade once (see Limits).

| Group | Endpoints |
|---|---|
| Status | `GET /metrics/health`: monitoring on, InfluxDB reachable, the watcher's last check |
| Accounts | `/metrics/accounts`, `/metrics/balances`, `/metrics/account-orders` (open orders now, whoever placed them), `/metrics/account-order-history` (one pair's orders and fills on its price, for the chart; takes `pair=`; from an hour up the orders are sampled on a fixed step, about 360 a window), `/metrics/fills`. Each takes `account=` and `exchange=`, except `/accounts`, which lists them. |
| Bots | `/metrics/uptime`, `/metrics/uptime/timeline`, `/metrics/incidents`, `/metrics/status-changes`, `/metrics/bots`, `/metrics/pnl`, `/metrics/orders?bot=`, `/metrics/ladder?bot=` |
| Markets | `/metrics/markets`, `/metrics/feeds`, `/metrics/market?exchange=&pair=` (bid, ask, mid, spread, depth, book age) |

The README section "Bot Monitoring (InfluxDB)" lists every table and its fields.

## Bot health watcher

`services/bot_health_watcher.py` checks every bot's heartbeats every 5 seconds:

- **hung:** the strategy loop has been silent for 10 s while the process still beats.
- **down:** the process has been silent for 20 s.
- **stopped:** the bot wrote a clean stop. It isn't an incident, and the time doesn't count against uptime.

It writes `bot_up` (up or down per check) and `bot_status_change` (each change), and logs each change as
`Bot status: <bot>: ...`. The first check after the API starts is silent. Account monitors are bots too, so they show
up here.

## Limits and security

- **3 days per query.** InfluxDB 3 Core reads about 72 hours of a table in one query; longer windows get HTTP 422.
- **A trade written again can come back twice.** An account monitor writes the last day's trades again each time it
  starts. InfluxDB keeps one copy on disk, but InfluxDB 3 Core 3.12.2 can return both until it has saved the newer
  one, usually within minutes. The fills queries keep one row per trade (pair, side, trade id); a new query on
  `account_fill` needs to do the same.
- **A shorter retention loses data.** `INFLUXDB_RETENTION` is applied each time the API starts, and it replaces a period
  set by hand in InfluxDB. Data older than the new period can't be read any more.
- **Admin tokens only.** InfluxDB 3 Core (3.12.2) has no scoped tokens, such as write-only or one database: only InfluxDB
  3 Enterprise does. So a bot's token can also read and delete everything in InfluxDB, even one from
  `INFLUXDB_BOT_TOKEN`. InfluxDB listens on `127.0.0.1` only: never publish port 8181, and keep the tokens out of
  shared files.
- **Fields appear on their first write.** InfluxDB rejects a query that names a field nobody has written yet, and leaves
  an empty field out of a row. `level`, for example, comes only from bots that run a grid, and a market order has no
  `price`. A new query on such a field needs `_fields_written()` in `routers/metrics.py`, or `SELECT *`.
- **Names are checked.** Names that go into SQL (bot, account, exchange, pair) may only contain letters, digits and
  `. _ -`; anything else gets HTTP 400.
- **No automated tests in this repo.** It was checked end to end against a real InfluxDB and the real dashboard pages,
  with scripts kept outside the repo.
- **No alerts yet.** Sending alerts (for example to Google Chat) is on hold.

## Files

- `services/influxdb_client.py`: queries and writes; creates the database and sets its retention.
- `services/bot_health_watcher.py`: hung, down and stopped detection.
- `routers/metrics.py`: the `/metrics` endpoints.
- `utils/line_protocol.py`, `utils/order_segments.py`: writing rows, and turning a bot's order events into lines on
  the chart.
- `utils/account_order_segments.py`, `utils/account_order_samples.py`: an account's order rows as lines on the chart,
  exact under an hour and sampled from an hour up.
- `config.py` (`InfluxDBSettings`), `main.py` (startup), `services/docker_service.py` (bot settings),
  `docker-compose.yml` and `Makefile` (`monitoring`, `stop`).

## Troubleshooting

| You see | Why, and what to do |
|---|---|
| 503 "Bot monitoring is off" | `INFLUXDB_ENABLED` isn't `true`; set it and restart |
| `/metrics/health`: `influxdb_reachable: false` | InfluxDB isn't running (`make monitoring`), or `INFLUXDB_URL` is wrong |
| 401 from InfluxDB in the log | Wrong token. Wiping the volume makes a new one: run `make monitoring` again and update `.env`. |
| 422 "Window too large" | Use a window of 3 days or less |
| A bot never shows up | It wasn't started with the `INFLUXDB_*` settings (bots deployed before monitoring was on), or it hasn't run a strategy yet |
| No `Bot status` lines in the log | Normal for the first check. If none ever appear, the watcher isn't running: see `/metrics/health`. |
