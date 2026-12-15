# Price Tracker

Self-hosted price tracker for PC parts (GPUs, RAM, SSDs, ...). Data from
PCPartPicker, alerts via Discord webhook, dashboard via a Homarr custom widget.

```
docker-compose.yml   # repo root (Portainer-friendly default path)
fetcher/
  app.py             # fetcher + REST API + Discord alerts (single file)
  items.yaml         # tracked items + poll interval  <-- edit this (or use ITEMS_JSON)
  requirements.txt
  Dockerfile
homarr-widget.json   # validated Homarr custom widget definition
fetcher/data/prices.db  # SQLite (created at runtime, gitignored)
```

## How it works

- Polls each tracked item's PCPartPicker product page every `poll_minutes`
  (default 180). Retries with backoff on rate limits (429).
- Backfills ~120 days of per-retailer price history on first run, then keeps
  appending. History is stored at day granularity (PCPartPicker anchors chart
  timestamps to request time, so exact-timestamp dedupe is impossible).
- On each poll, parses the retailer offer table: the current price is the
  lowest **in-stock** offer. If nothing is in stock, the lowest listed price is
  shown flagged out-of-stock. A drop of >= `alert_pct` (default 5%) **in an
  in-stock offer** fires a Discord alert, with a 6h cooldown unless the new
  price is lower than the last alerted price.
- Adding/editing items in `items.yaml` is picked up on the next poll — no restart.

## Run locally

```
pip install -r requirements.txt
python app.py               # serve API + poll loop on :8017
python app.py search "rtx 5090"   # find product URLs to put in items.yaml
python app.py fetch-once    # one fetch pass, no server
```

## Run with Docker

From the repo root (the compose file builds `./fetcher`):

```
docker compose up -d --build
```

## Configuration

`items.yaml`:

```yaml
poll_minutes: 180
items:
  - name: "GeForce RTX 5090 (Example Model)"
    url: "https://pcpartpicker.com/product/<id>/<slug>"   # any /product/<id>/... URL works
    category: gpu          # freeform label shown on the widget
    alert_pct: 5           # drop % that triggers a Discord alert
```

The shipped `items.yaml` is an empty sample. For a private watchlist, set the
`ITEMS_JSON` environment variable instead (it overrides the file entirely) —
e.g. in Portainer's stack environment, so your items never live in the repo.

Environment (docker-compose passes these through):

| Var | Default | Meaning |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | empty | Discord webhook; empty = alerts logged only |
| `ITEMS_JSON` | empty | JSON array of tracked items; overrides items.yaml |
| `POLL_MINUTES` | 180 | fallback if `poll_minutes` not in items.yaml |
| `ALERT_COOLDOWN_HOURS` | 6 | min gap between alerts for same item |
| `DEFAULT_ALERT_PCT` | 5 | drop % threshold when item has none |
| `PORT` | 8017 | API port (host mapping in compose) |

## API

- `GET /api/items` — all items: current price/retailer/in_stock, 24h/7d/30d change %,
  90d low/high, daily-min sparkline (90 pts), last alert.
- `GET /api/history/<id>?days=180` — daily low series for one item.
- `GET /health`

## Discord webhook

Discord server -> Server Settings -> Integrations -> Webhooks -> New Webhook ->
Copy URL -> set as `DISCORD_WEBHOOK_URL`.

## Homarr widget

`homarr-widget.json` is a validated Homarr custom widget definition (v2 schema).
In Homarr: Management -> Custom Widgets -> Import -> paste the definition. Set
the source **baseUrl** to wherever this service runs (e.g.
`http://YOUR-NAS-IP:8017`). Then edit a board -> Add widget -> **Custom API** ->
pick Price Tracker. Renders: price + in/out-of-stock badge, retailer,
24h/7d/30d drop badges, 90-day sparkline, low price, last-alert line, link.

## Notes / limits

- PCPartPicker does not list prebuilt NAS devices (Synology/UGREEN/etc.) —
  for those, a different source (eBay/Amazon) would be needed.
- ~120 days of retro history comes from PCPartPicker's product-page chart;
  anything older accumulates from your own polling.
- Some products have empty price charts on PCPartPicker (skipped gracefully).
- Gray-market retailers (e.g. MemoryC) can show 2x outlier prices — they only
  affect the current price if they are the cheapest in-stock offer.