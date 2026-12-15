"""PCPartPicker price tracker — fetcher + REST API + Discord drop alerts.

Run:  python app.py            (serve API + poll loop)
      python app.py search <q> (resolve a search query to product URLs)
      python app.py fetch-once (single fetch pass, no server)
"""
from __future__ import annotations

import asyncio
from html import unescape
import json
from contextlib import asynccontextmanager
import os
import re
import sqlite3
import time
from pathlib import Path

import yaml
from curl_cffi import requests as cfrequests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------- config

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
DB_PATH = DATA_DIR / "prices.db"
ITEMS_FILE = Path(os.environ.get("ITEMS_FILE", Path(__file__).resolve().parent / "items.yaml"))
PORT = int(os.environ.get("PORT", "8017"))
POLL_MINUTES = int(os.environ.get("POLL_MINUTES", "180"))
ALERT_COOLDOWN_HOURS = float(os.environ.get("ALERT_COOLDOWN_HOURS", "6"))
DEFAULT_ALERT_PCT = float(os.environ.get("DEFAULT_ALERT_PCT", "5"))
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

BASE = "https://pcpartpicker.com"


# ---------------------------------------------------------------- pcpartpicker client

class PCPPClient:
    """Minimal PCPartPicker client: Chrome TLS impersonation + CSRF token."""

    def __init__(self) -> None:
        self.s = cfrequests.Session(impersonate="chrome")
        self.token: str | None = None

    def _warm(self) -> None:
        if self.token:
            return
        r = self.s.get(BASE + "/", timeout=30)
        r.raise_for_status()
        self.token = self.s.cookies.get("xcsrftoken") or ""

    def _scr(self) -> dict:
        return {
            "scr": "1", "scr_vw": "1920", "scr_vh": "1080",
            "scr_dw": "1920", "scr_dh": "1080",
            "scr_daw": "1920", "scr_dah": "1040",
            "scr_ddw": "1920", "scr_ddh": "1080",
            "scr_ms": str(int(time.time() * 1000)), "scr_wd": "0",
            "href": BASE + "/",
        }

    def _headers(self) -> dict:
        return {
            "Referer": BASE + "/",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRFToken": self.token or "",
        }

    def _retry(self, do) -> cfrequests.Response:
        """Retry on 429/5xx with exponential backoff (PCPartPicker rate-limits bursts)."""
        r = do()
        for attempt in range(4):
            if r.status_code == 429 or r.status_code >= 500:
                wait = 5 * (2**attempt)
                print(f"[http] {r.status_code}, retrying in {wait}s")
                time.sleep(wait)
                r = do()
            else:
                break
        r.raise_for_status()
        return r

    def search(self, q: str, limit: int = 10) -> list[dict]:
        self._warm()
        r = self._retry(lambda: self.s.post(
            BASE + "/qapi/product/search/live/",
            data={**self._scr(), "q": q, "qid": "1"},
            headers=self._headers(),
            timeout=30,
        ))
        content = r.json().get("content", "")
        out: list[dict] = []
        seen: set[str] = set()
        for m in re.finditer(
            r'href="(/product/[^"]+)"[^>]*class="search_results--link">\s*'
            r'<p class="search_results--category">([^<]+)</p>\s*<p>\s*([^<]+)',
            content,
        ):
            url, category, name = m.group(1), m.group(2).strip(), m.group(3).strip()
            if url in seen:
                continue
            seen.add(url)
            out.append({"url": BASE + url, "category": category, "name": name})
            if len(out) >= limit:
                break
        return out

    def get_product(self, url_or_id: str) -> dict:
        """Fetch a product page; return chart_data (per-retailer history) + title."""
        self._warm()
        url = url_or_id if url_or_id.startswith("http") else f"{BASE}/product/{url_or_id}"
        r = self._retry(lambda: self.s.get(url, timeout=30))
        html = r.text
        charts = _extract_js_array(html, "chart_data") or []
        title = ""
        m = re.search(r"<h1[^>]*>\s*([^<]+?)\s*</h1>", html)
        if m:
            title = m.group(1).strip()
        else:
            m = re.search(r"<title>([^<|]+)", html)
            title = m.group(1).strip() if m else ""
        return {"url": r.url, "title": title, "charts": charts, "offers": _extract_offers(html)}


def _extract_js_array(html: str, var_name: str) -> list | None:
    """Locate `var <name> = [...]` and bracket-match the JSON array."""
    key = f"var {var_name} = "
    i = html.find(key)
    if i < 0:
        return None
    i += len(key)
    if i >= len(html) or html[i] != "[":
        return None
    depth = 0
    in_str = False
    esc = False
    j = i
    while j < len(html):
        c = html[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    return json.loads(html[i : j + 1])
        j += 1
    return None


def _extract_offers(html: str) -> list[dict]:
    """Parse the retailer offer table -> [{retailer, price_cents, in_stock: bool|None}]."""
    i = html.find("th__availability")
    if i < 0:
        return []
    tstart = html.rfind("<table", 0, i)
    tend = html.find("</table>", i)
    if tstart < 0 or tend < 0:
        return []
    offers: list[dict] = []
    for row in re.findall(r"<tr>.*?</tr>", html[tstart:tend], re.S):
        m_price = re.search(r'td__base[^>]*>\s*\$([\d,]+(?:\.\d+)?)', row)
        if not m_price:
            continue
        m_name = re.search(r'alt="([^"]+)"', row) or re.search(r'data-merchant-tag="([^"]+)"', row)
        if not m_name:
            continue
        m_av = re.search(r"td__availability--(\w+)", row)
        m_txt = re.search(r'td__availability[^>]*>\s*([^<]*)', row)
        cls = (m_av.group(1) if m_av else "").lower()
        txt = (m_txt.group(1) if m_txt else "").strip().lower()
        if "outofstock" in cls or "out of stock" in txt:
            in_stock = False
        elif "instock" in cls or "in stock" in txt:
            in_stock = True
        else:
            in_stock = None
        offers.append({
            "retailer": unescape(m_name.group(1)).strip(),
            "price_cents": int(round(float(m_price.group(1).replace(",", "")) * 100)),
            "in_stock": in_stock,
        })
    return offers


def latest_per_retailer(charts: list) -> dict[str, tuple[int, int]]:
    """{retailer: (ts_ms, price_cents)} from the newest non-null point of each series."""
    out: dict[str, tuple[int, int]] = {}
    for plot in charts:
        label = plot.get("label")
        best: tuple[int, int] | None = None
        for point in plot.get("data", []):
            ts, price = point[0], point[1] if len(point) > 1 else None
            if price is None:
                continue
            if best is None or ts >= best[0]:
                best = (ts, price)
        if best:
            out[label] = best
    return out


# ---------------------------------------------------------------- database

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                product_id TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                category TEXT DEFAULT '',
                alert_pct REAL,
                added_ms INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY,
                item_id INTEGER NOT NULL REFERENCES items(id),
                day INTEGER NOT NULL,
                retailer TEXT NOT NULL,
                price_cents INTEGER NOT NULL,
                UNIQUE(item_id, retailer, day)
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY,
                item_id INTEGER NOT NULL REFERENCES items(id),
                ts_ms INTEGER NOT NULL,
                min_cents INTEGER NOT NULL,
                min_retailer TEXT NOT NULL,
                retailers_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY,
                item_id INTEGER NOT NULL REFERENCES items(id),
                ts_ms INTEGER NOT NULL,
                min_cents INTEGER NOT NULL,
                prev_cents INTEGER NOT NULL,
                drop_pct REAL NOT NULL,
                retailer TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_history_item ON history(item_id, day);
            CREATE INDEX IF NOT EXISTS idx_snapshots_item ON snapshots(item_id, ts_ms);
            """
        )
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(snapshots)")}
        if "in_stock" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN in_stock INTEGER")


def product_id_from(url_or_id: str) -> str:
    m = re.search(r"/product/([A-Za-z0-9]+)", url_or_id)
    return m.group(1) if m else url_or_id.strip()


def load_items_config() -> list[dict]:
    raw = os.environ.get("ITEMS_JSON", "").strip()
    if raw:
        data = json.loads(raw)
        return data if isinstance(data, list) else data.get("items", [])
    if not ITEMS_FILE.exists():
        return []
    data = yaml.safe_load(ITEMS_FILE.read_text(encoding="utf-8")) or {}
    return data.get("items", [])


def sync_items_from_config() -> None:
    """Reconcile the DB with config — config is the source of truth when non-empty.

    Add = new entry, remove = entry gone, edit = fields updated. An empty config
    (unset ITEMS_JSON + empty items.yaml) is a deliberate no-op: never wipe the DB.
    """
    entries = load_items_config()
    if not entries:
        return
    now_ms = int(time.time() * 1000)
    with db() as conn:
        existing = {r["product_id"]: r["id"] for r in conn.execute("SELECT id, product_id FROM items")}
        wanted: set[str] = set()
        for entry in entries:
            url = entry.get("url") or ""
            pid = product_id_from(url)
            if not pid:
                continue
            wanted.add(pid)
            if pid in existing:
                conn.execute(
                    "UPDATE items SET name=?, url=?, category=?, alert_pct=? WHERE id=?",
                    (entry.get("name", pid), url, entry.get("category", ""),
                     entry.get("alert_pct"), existing[pid]),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO items(name, product_id, url, category, alert_pct, added_ms) VALUES(?,?,?,?,?,?)",
                    (entry.get("name", pid), pid, url, entry.get("category", ""),
                     entry.get("alert_pct"), now_ms),
                )
                existing[pid] = cur.lastrowid
        if not wanted:
            print("[config] no valid entries (missing url?) — leaving DB untouched")
            return
        for pid, item_id in existing.items():
            if pid in wanted:
                continue
            for table in ("history", "snapshots", "alerts"):
                conn.execute(f"DELETE FROM {table} WHERE item_id=?", (item_id,))
            conn.execute("DELETE FROM items WHERE id=?", (item_id,))
            print(f"[config] removed stale item {pid}")


# ---------------------------------------------------------------- fetching

def fetch_item(client: PCPPClient, item: sqlite3.Row) -> dict | None:
    """Fetch one item: backfill history, write snapshot, detect drops, alert."""
    try:
        product = client.get_product(item["url"])
    except Exception as exc:  # noqa: BLE001 - keep the loop alive
        print(f"[fetch] {item['name']}: ERROR {exc}")
        return None
    charts = product["charts"]
    if not charts:
        print(f"[fetch] {item['name']}: no chart data")
        return None

    now_ms = int(time.time() * 1000)
    with db() as conn:
        # PCPartPicker anchors chart timestamps to request time, so dedupe by UTC day
        # and keep the latest price of each day per retailer.
        for plot in charts:
            rows = [
                (item["id"], p[0] // 86_400_000, plot["label"], p[1])
                for p in plot.get("data", [])
                if len(p) > 1 and p[1] is not None
            ]
            conn.executemany(
                """INSERT INTO history(item_id, day, retailer, price_cents) VALUES(?,?,?,?)
                   ON CONFLICT(item_id, retailer, day) DO UPDATE SET price_cents=excluded.price_cents""",
                rows,
            )

    offers = product.get("offers") or []
    in_stock_offers = [o for o in offers if o["in_stock"] is True]
    latest = latest_per_retailer(charts)
    if in_stock_offers:
        best = min(in_stock_offers, key=lambda o: o["price_cents"])
        price, retailer, stock, ts_ms = best["price_cents"], best["retailer"], 1, now_ms
    elif offers:
        best = min(offers, key=lambda o: o["price_cents"])
        price, retailer, stock, ts_ms = best["price_cents"], best["retailer"], 0, now_ms
    elif latest:
        retailer, (ts_ms, price) = min(latest.items(), key=lambda kv: kv[1][1])
        stock = None
    else:
        print(f"[fetch] {item['name']}: no price data")
        return None
    if offers:
        retailers_json = json.dumps(
            {o["retailer"]: {"price": o["price_cents"], "in_stock": o["in_stock"]} for o in offers}
        )
    else:
        retailers_json = json.dumps({r: {"ts": t, "price": p} for r, (t, p) in latest.items()})

    with db() as conn:
        prev = conn.execute(
            "SELECT min_cents, min_retailer, ts_ms FROM snapshots WHERE item_id=? ORDER BY ts_ms DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
        conn.execute(
            "INSERT INTO snapshots(item_id, ts_ms, min_cents, min_retailer, retailers_json, in_stock) VALUES(?,?,?,?,?,?)",
            (item["id"], now_ms, price, retailer, retailers_json, stock),
        )

    result = {
        "item_id": item["id"], "name": item["name"], "price": price,
        "retailer": retailer, "ts_ms": ts_ms, "prev": dict(prev) if prev else None,
    }

    if stock == 1 and prev is not None and price < prev["min_cents"]:
        drop_pct = (prev["min_cents"] - price) / prev["min_cents"] * 100
        threshold = item["alert_pct"] if item["alert_pct"] is not None else DEFAULT_ALERT_PCT
        if drop_pct >= threshold and _alert_allowed(item["id"], price):
            msg = (
                f"{item['name']}: ${prev['min_cents']/100:,.2f} -> ${price/100:,.2f} "
                f"(-{drop_pct:.1f}%) at {retailer}"
            )
            _record_alert(item["id"], price, prev["min_cents"], drop_pct, retailer, msg)
            _send_discord(item, price, prev["min_cents"], drop_pct, retailer)
            result["alert"] = msg
            print(f"[alert] {msg}")
    return result


def _alert_allowed(item_id: int, price: int) -> bool:
    with db() as conn:
        last = conn.execute(
            "SELECT ts_ms, min_cents FROM alerts WHERE item_id=? ORDER BY ts_ms DESC LIMIT 1",
            (item_id,),
        ).fetchone()
    if last is None:
        return True
    cooled = (time.time() * 1000 - last["ts_ms"]) >= ALERT_COOLDOWN_HOURS * 3600_000
    return cooled or price < last["min_cents"]


def _record_alert(item_id: int, price: int, prev: int, drop_pct: float, retailer: str, message: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO alerts(item_id, ts_ms, min_cents, prev_cents, drop_pct, retailer, message) VALUES(?,?,?,?,?,?,?)",
            (item_id, int(time.time() * 1000), price, prev, drop_pct, retailer, message),
        )


def _send_discord(item: sqlite3.Row, price: int, prev: int, drop_pct: float, retailer: str) -> None:
    if not DISCORD_WEBHOOK_URL:
        return
    embed = {
        "title": f"Price drop: {item['name']}",
        "description": f"**${prev/100:,.2f} → ${price/100:,.2f}** (-{drop_pct:.1f}%) at {retailer}",
        "url": item["url"],
        "color": 0x2ECC71,
        "fields": [
            {"name": "Previous", "value": f"${prev/100:,.2f}", "inline": True},
            {"name": "Now", "value": f"${price/100:,.2f}", "inline": True},
            {"name": "Retailer", "value": retailer, "inline": True},
        ],
    }
    try:
        r = cfrequests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=20)
        if r.status_code >= 300:
            print(f"[discord] webhook returned {r.status_code}: {r.text[:200]}")
    except Exception as exc:  # noqa: BLE001
        print(f"[discord] send failed: {exc}")


async def run_once() -> None:
    init_db()
    sync_items_from_config()
    client = PCPPClient()
    with db() as conn:
        items = conn.execute("SELECT * FROM items ORDER BY id").fetchall()
    if not items:
        print("[config] no items configured — set ITEMS_JSON env var or add entries to items.yaml")
    for item in items:
        await asyncio.to_thread(fetch_item, client, item)
        await asyncio.sleep(2)  # be polite between fetches


def _poll_minutes() -> int:
    try:
        data = yaml.safe_load(ITEMS_FILE.read_text(encoding="utf-8")) or {}
        return int(data.get("poll_minutes", POLL_MINUTES))
    except Exception:  # noqa: BLE001
        return POLL_MINUTES


async def poll_loop() -> None:
    while True:
        try:
            await run_once()
        except Exception as exc:  # noqa: BLE001
            print(f"[loop] error: {exc}")
        await asyncio.sleep(_poll_minutes() * 60)


# ---------------------------------------------------------------- API

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    sync_items_from_config()
    task = asyncio.create_task(poll_loop())
    yield
    task.cancel()


app = FastAPI(title="Price Tracker", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _daily_series(item_id: int, days: int) -> list[list]:
    cutoff_day = int(time.time() * 1000) // 86_400_000 - days
    with db() as conn:
        rows = conn.execute(
            """
            SELECT day, MIN(price_cents) AS p
            FROM history WHERE item_id=? AND day>=?
            GROUP BY day ORDER BY day
            """,
            (item_id, cutoff_day),
        ).fetchall()
    return [[r["day"] * 86_400_000, r["p"]] for r in rows]


def _price_as_of(item_id: int, days: int) -> int | None:
    """Lowest price across retailers on the last day with data at least `days` ago."""
    cutoff_day = int(time.time() * 1000) // 86_400_000 - days
    with db() as conn:
        row = conn.execute(
            """SELECT MIN(price_cents) AS p FROM history
               WHERE item_id=? AND day<=?
               GROUP BY day ORDER BY day DESC LIMIT 1""",
            (item_id, cutoff_day),
        ).fetchone()
    return row["p"] if row and row["p"] is not None else None


def _change_pct(item_id: int, days: int, current: int) -> float | None:
    past = _price_as_of(item_id, days)
    if past is None or past == 0:
        return None
    return round((current - past) / past * 100, 2)


@app.get("/api/items")
def api_items() -> list[dict]:
    now_ms = int(time.time() * 1000)
    with db() as conn:
        items = conn.execute("SELECT * FROM items ORDER BY id").fetchall()
        out = []
        for item in items:
            snap = conn.execute(
                "SELECT ts_ms, min_cents, min_retailer, retailers_json, in_stock FROM snapshots "
                "WHERE item_id=? ORDER BY ts_ms DESC LIMIT 1",
                (item["id"],),
            ).fetchone()
            if not snap:
                continue
            current = snap["min_cents"]
            lo = conn.execute(
                "SELECT MIN(price_cents) AS m FROM history WHERE item_id=?", (item["id"],)
            ).fetchone()["m"]
            hi = conn.execute(
                "SELECT MAX(price_cents) AS m FROM history WHERE item_id=?", (item["id"],)
            ).fetchone()["m"]
            alert = conn.execute(
                "SELECT ts_ms, message FROM alerts WHERE item_id=? ORDER BY ts_ms DESC LIMIT 1",
                (item["id"],),
            ).fetchone()
            out.append({
                "id": item["id"],
                "name": item["name"],
                "category": item["category"],
                "url": item["url"],
                "current": {
                    "price": current, "retailer": snap["min_retailer"], "ts": snap["ts_ms"],
                    "in_stock": None if snap["in_stock"] is None else bool(snap["in_stock"]),
                },
                "change_24h": _change_pct(item["id"], 1, current),
                "change_7d": _change_pct(item["id"], 7, current),
                "change_30d": _change_pct(item["id"], 30, current),
                "low": lo,
                "high": hi,
                "spark": _daily_series(item["id"], 90),
                "last_alert": {"ts": alert["ts_ms"], "message": alert["message"]} if alert else None,
                "stale": now_ms - snap["ts_ms"] > 2 * 3600_000,
            })
    return out


@app.get("/api/history/{item_id}")
def api_history(item_id: int, days: int = 180) -> dict:
    with db() as conn:
        item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not item:
        raise HTTPException(404, "item not found")
    return {
        "item_id": item_id,
        "name": item["name"],
        "days": days,
        "points": _daily_series(item_id, days),
    }


@app.get("/")
def root() -> dict:
    return {"service": "price-tracker", "endpoints": ["/api/items", "/api/history/{item_id}", "/health"]}


@app.get("/health")
def health() -> dict:
    return {"ok": True, "items": len(load_items_config())}


# ---------------------------------------------------------------- CLI

if __name__ == "__main__":
    import sys
    import uvicorn

    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "search":
        query = " ".join(sys.argv[2:]) or "rtx 5090"
        for res in PCPPClient().search(query):
            print(f"{res['category']:<14} {res['name'][:60]:<60} {res['url']}")
    elif cmd == "fetch-once":
        asyncio.run(run_once())
    else:
        uvicorn.run(app, host="0.0.0.0", port=PORT)