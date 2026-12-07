#!/usr/bin/env python3
"""
Mercari Japan / Yahoo -> Telegram new-listing alerts.

No account needed anywhere. Reads a list of links, checks each for listings it
has not seen before, and sends each new one to a Telegram chat.

Supported links (one per line in SEARCHES or searches.txt):
  - Mercari search        https://jp.mercari.com/search?keyword=...&brand_id=...
  - Mercari seller        https://jp.mercari.com/user/profile/123456789
  - Mercari Shops store   https://jp.mercari.com/shops/profile/AbCdEf...
  - Yahoo Shopping store  https://store.shopping.yahoo.co.jp/<store>/search.html?p=...
  - Yahoo Auctions search https://auctions.yahoo.co.jp/search/search?...

Usage:
  python mercari_bot.py                 # check once (used by GitHub Actions)
  python mercari_bot.py --loop 120      # keep running, check every 120 s (server / Pi)
  python mercari_bot.py --get-chat-id   # print your Telegram chat ID (setup helper)
  python mercari_bot.py --test          # send a test message to Telegram

Settings (environment variables):
  TELEGRAM_BOT_TOKEN   token from @BotFather                       (required)
  TELEGRAM_CHAT_ID     chat to send alerts to                      (required)
  SEARCHES             optional: links, one per line. If set, it is used
                       instead of searches.txt (handy for keeping them private).
  STATE_FILE           optional: where seen IDs are kept (default seen.json)
  MAX_ALERTS_PER_RUN   optional: cap per search per check (default 15)
  SEARCH_DELAY         optional: seconds to wait between searches (default 3)
  LOG_DETAILS          optional: set to 1 to show search names and errors in the
                       log. Off by default, because GitHub Actions logs of public
                       repos can be read by anyone.
"""

import argparse
import asyncio
import hashlib
import html
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx
from mercapi import Mercapi
from mercapi.requests.search import SearchRequestData as SRD

HERE = Path(__file__).resolve().parent
SEARCHES_FILE = HERE / "searches.txt"
STATE_FILE = Path(os.environ.get("STATE_FILE", HERE / "seen.json"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS_PER_RUN", "15"))
SEEN_CAP = 500             # IDs remembered per search
ALERTED_CAP = 3000         # recently alerted IDs, to avoid repeats across overlapping searches
SEARCH_DELAY = float(os.environ.get("SEARCH_DELAY", "3"))  # seconds between searches, to stay polite
LOG_DETAILS = os.environ.get("LOG_DETAILS", "") == "1"
FAIL_ALERT_AFTER = 6       # consecutive failed checks of one search before a warning is sent

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept-Language": "ja,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

CONDITIONS = {
    1: "New / unused",
    2: "Like new",
    3: "No visible wear",
    4: "Some wear",
    5: "Worn / marked",
    6: "Poor",
}


@dataclass
class Listing:
    id: str
    url: str
    name: str = ""
    price: Optional[int] = None
    thumb: Optional[str] = None
    condition: str = ""
    created: Optional[datetime] = None


class LayoutError(Exception):
    """A page loaded but no listings could be read from it."""


# ---------------------------------------------------------------- link list

def load_searches():
    """Return a list of (label, url). Lines: 'URL' or 'URL | label'. # = comment."""
    raw = os.environ.get("SEARCHES") or (
        SEARCHES_FILE.read_text(encoding="utf-8") if SEARCHES_FILE.exists() else ""
    )
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, label = line.partition("|")
        url, label = url.strip(), label.strip()
        out.append((label or default_label(url), url))
    return out


def default_label(url):
    u = urlparse(url)
    q = parse_qs(u.query)
    kind = source_of(url)
    if kind == "mercari_seller":
        return f"Mercari seller {u.path.rstrip('/').split('/')[-1]}"
    if kind == "mercari_shop":
        return f"Mercari shop {u.path.rstrip('/').split('/')[-1][:8]}"
    if kind == "yahoo_shopping":
        return f"Yahoo store {u.path.strip('/').split('/')[0]}: {q.get('p', [''])[0]}"
    if kind == "yahoo_auctions":
        return f"Yahoo Auctions: {q.get('va', q.get('p', ['']))[0]}"
    return q.get("keyword", [""])[0] or "Mercari search"


def source_of(url):
    u = urlparse(url)
    host, path = u.netloc.lower(), u.path
    if host.endswith("mercari.com"):
        if re.search(r"/user/profile/\d+", path):
            return "mercari_seller"
        if "/shops/profile/" in path:
            return "mercari_shop"
        return "mercari_search"
    if host == "store.shopping.yahoo.co.jp":
        return "yahoo_shopping"
    if host.endswith("auctions.yahoo.co.jp"):
        return "yahoo_auctions"
    return "unknown"


def _ints(q, key):
    vals = []
    for v in q.get(key, []):
        for part in v.replace("|", ",").split(","):
            part = part.strip()
            if part.isdigit():
                vals.append(int(part))
    return vals


def _int(q, key):
    v = q.get(key, [""])[0]
    return int(v) if v.isdigit() else None


def url_to_search_args(url):
    """Translate a jp.mercari.com search URL into mercapi search() arguments.

    The sort is always 'newest first', whatever the URL says, because the bot
    is looking for new listings. Unknown URL parameters are ignored.
    """
    q = parse_qs(urlparse(url).query)
    status_raw = ",".join(q.get("status", ["on_sale"]))
    status = []
    if "on_sale" in status_raw:
        status.append(SRD.Status.STATUS_ON_SALE)
    if "sold_out" in status_raw or "trading" in status_raw:
        status.append(SRD.Status.STATUS_SOLD_OUT)

    args = dict(
        query=q.get("keyword", [""])[0],
        categories=_ints(q, "category_id"),
        brands=_ints(q, "brand_id"),
        sizes=_ints(q, "size_id"),
        item_conditions=_ints(q, "item_condition_id"),
        shipping_payer=_ints(q, "shipping_payer_id"),
        colors=_ints(q, "color_id"),
        status=status or [SRD.Status.STATUS_ON_SALE],
        sort_by=SRD.SortBy.SORT_CREATED_TIME,
        sort_order=SRD.SortOrder.ORDER_DESC,
    )
    if _int(q, "price_min") is not None:
        args["price_min"] = _int(q, "price_min")
    if _int(q, "price_max") is not None:
        args["price_max"] = _int(q, "price_max")
    exclude = q.get("exclude_keyword", [""])[0]
    if exclude:
        args["exclude"] = exclude
    return args


def search_key(url):
    # Hashed so seen.json doesn't reveal what you search for (public repos).
    return hashlib.sha256(url.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- fetchers

def _mercari_listing(it):
    item_type = getattr(it, "item_type", "") or ""
    url = (f"https://jp.mercari.com/shops/product/{it.id_}" if item_type == "ITEM_TYPE_BEYOND"
           else f"https://jp.mercari.com/item/{it.id_}")
    price = getattr(it, "real_price", it.price) if hasattr(it, "real_price") else it.price
    thumbs = getattr(it, "thumbnails", None) or []
    return Listing(
        id=it.id_, url=url, name=it.name, price=price,
        thumb=thumbs[0] if thumbs else None,
        condition=CONDITIONS.get(getattr(it, "item_condition_id", None), ""),
        created=getattr(it, "created", None),
    )


async def fetch_mercari_search(m, url):
    res = await m.search(**url_to_search_args(url))
    return [_mercari_listing(it) for it in res.items]


async def fetch_mercari_seller(m, url):
    seller_id = re.search(r"/user/profile/(\d+)", urlparse(url).path).group(1)
    res = await m.items(seller_id)
    if res is None:
        raise LayoutError(f"seller {seller_id} not found")
    items = [it for it in res.items if "on_sale" in str(it.status).lower()]
    items.sort(key=lambda it: it.created or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return [_mercari_listing(it) for it in items]


@dataclass
class _ShopSearch(SRD):
    shop_ids: List[str] = field(default_factory=list)

    @property
    def data(self):
        d = super().data
        d["searchCondition"]["shopIds"] = self.shop_ids
        return d


async def fetch_mercari_shop(m, url):
    shop_id = urlparse(url).path.rstrip("/").split("/")[-1]
    req = _ShopSearch(
        SRD.SearchConditions(
            query="", status=[SRD.Status.STATUS_ON_SALE],
            sort_by=SRD.SortBy.SORT_CREATED_TIME, sort_order=SRD.SortOrder.ORDER_DESC,
        ),
        None,
        shop_ids=[shop_id],
    )
    res = await m._search_impl(req)
    return [_mercari_listing(it) for it in res.items]


def _get_html(url):
    r = httpx.get(url, headers=BROWSER_HEADERS, timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text


def _with_param(url, key, value):
    u = urlparse(url)
    q = parse_qs(u.query, keep_blank_values=True)
    q[key] = [value]
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))


def fetch_yahoo_shopping(url):
    store = urlparse(url).path.strip("/").split("/")[0]
    page = _get_html(_with_param(url, "X", "99"))  # X=99: newest arrivals first
    pat = re.compile(
        r'(?:https?://store\.shopping\.yahoo\.co\.jp)?/' + re.escape(store) +
        r'/([A-Za-z0-9_-]+)\.html')
    ids = []
    for code in pat.findall(page):
        if code not in ids and code not in ("search", "index", "info", "guide"):
            ids.append(code)
    if not ids:
        raise LayoutError("no products found on the Yahoo Shopping page")
    return [Listing(id=f"ys:{store}:{c}",
                    url=f"https://store.shopping.yahoo.co.jp/{store}/{c}.html") for c in ids]


def fetch_yahoo_auctions(url):
    page = _get_html(url)
    ids = []
    for aid in re.findall(r'/jp/auction/([a-z]?\d{6,})', page) + \
            re.findall(r'"auctionId"\s*:\s*"([a-z]?\d{6,})"', page):
        if aid not in ids:
            ids.append(aid)
    if not ids:
        raise LayoutError("no auctions found on the Yahoo Auctions page")
    out = []
    for aid in ids:
        lst = Listing(id=f"ya:{aid}", url=f"https://auctions.yahoo.co.jp/jp/auction/{aid}")
        tag = re.search(r'<a[^>]*data-auction-id="' + aid + r'"[^>]*>', page)
        if tag:
            t = tag.group(0)
            title = re.search(r'data-auction-title="([^"]*)"', t)
            price = re.search(r'data-auction-price="(\d+)"', t)
            img = re.search(r'data-auction-img="([^"]*)"', t)
            lst.name = html.unescape(title.group(1)) if title else ""
            lst.price = int(price.group(1)) if price else None
            lst.thumb = img.group(1) if img else None
        out.append(lst)
    return out


async def fetch(m, url):
    kind = source_of(url)
    if kind == "mercari_search":
        return await fetch_mercari_search(m, url)
    if kind == "mercari_seller":
        return await fetch_mercari_seller(m, url)
    if kind == "mercari_shop":
        return await fetch_mercari_shop(m, url)
    if kind == "yahoo_shopping":
        return await asyncio.to_thread(fetch_yahoo_shopping, url)
    if kind == "yahoo_auctions":
        return await asyncio.to_thread(fetch_yahoo_auctions, url)
    raise LayoutError("this kind of link isn't supported")


# ---------------------------------------------------------------- state

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            print("! seen.json was unreadable, starting fresh", file=sys.stderr)
    return {"searches": {}}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- telegram

class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.http = httpx.Client(timeout=30)

    def _post(self, method, data):
        for attempt in range(4):
            r = self.http.post(f"{self.base}/{method}", data=data)
            if r.status_code == 429:  # Telegram rate limit: wait as told
                wait = r.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(wait + 1)
                continue
            return r
        return r

    def text(self, msg, preview=False):
        r = self._post("sendMessage", {
            "chat_id": self.chat_id, "text": msg, "parse_mode": "HTML",
            "disable_web_page_preview": "false" if preview else "true",
        })
        if not r.is_success:
            raise RuntimeError(f"Telegram error {r.status_code}: {r.text}")

    def photo(self, photo_url, caption):
        r = self._post("sendPhoto", {
            "chat_id": self.chat_id, "photo": photo_url,
            "caption": caption, "parse_mode": "HTML",
        })
        if not r.is_success:  # e.g. Telegram couldn't fetch the image
            self.text(caption, preview=True)


def format_listing(label, it):
    lines = [f"🆕 <b>{html.escape(label)}</b>"]
    if it.name:
        lines.append(html.escape(it.name))
    details = []
    if it.price is not None:
        details.append(f"<b>¥{it.price:,}</b>")
    if it.condition:
        details.append(it.condition)
    if isinstance(it.created, datetime):
        mins = int((datetime.now(timezone.utc) - it.created.astimezone(timezone.utc)).total_seconds() // 60)
        if 0 <= mins < 180:
            details.append(f"listed {mins} min ago")
    if details:
        lines.append(" · ".join(details))
    site = "Yahoo" if "yahoo" in it.url else "Mercari"
    lines.append(f'<a href="{it.url}">Open on {site}</a>')
    return "\n".join(lines)


def send_listing(tg, label, it):
    cap = format_listing(label, it)
    if it.thumb:
        tg.photo(it.thumb, cap)
    else:
        tg.text(cap, preview=True)  # Telegram's link preview shows the photo and title


# ---------------------------------------------------------------- core

async def check_once(tg, state):
    searches = load_searches()
    if not searches:
        print("No searches found. Add links to searches.txt or the SEARCHES variable.")
        return
    m = Mercapi()
    alerted = state.setdefault("alerted", [])
    alerted_set = set(alerted)
    newly_watched, broken, recovered = [], [], []

    for n, (label, url) in enumerate(searches):
        if n:
            time.sleep(SEARCH_DELAY)
        name = label if LOG_DETAILS else f"search #{n + 1}"
        entry = state["searches"].setdefault(search_key(url), {"seen": []})
        try:
            items = await fetch(m, url)
        except Exception as e:  # network error, site change, block, etc.
            print(f"! {name}: failed: " + (repr(e) if LOG_DETAILS else type(e).__name__), file=sys.stderr)
            entry["fails"] = entry.get("fails", 0) + 1
            if entry["fails"] >= FAIL_ALERT_AFTER and not entry.get("warned"):
                broken.append((label, str(e)[:150]))
                entry["warned"] = True
            continue
        if entry.get("warned"):
            recovered.append(label)
        entry["fails"], entry["warned"] = 0, False

        seen = set(entry["seen"])
        if not entry.get("init"):
            print(f"- {name}: first run, remembering {len(items)} current listings (no alerts)")
            newly_watched.append((label, len(items)))
            entry["init"] = True
        else:
            new = [it for it in items if it.id not in seen]
            dupes = [it for it in new if it.id in alerted_set]
            new = [it for it in new if it.id not in alerted_set]
            print(f"- {name}: {len(items)} listings, {len(new)} new"
                  + (f" ({len(dupes)} already sent via another search)" if dupes else ""))
            for it in new:
                alerted.insert(0, it.id)
                alerted_set.add(it.id)
            for it in reversed(new[:MAX_ALERTS]):  # oldest first, newest last
                send_listing(tg, label, it)
                time.sleep(1.1)
            if len(new) > MAX_ALERTS:
                tg.text(f"…and {len(new) - MAX_ALERTS} more new in <b>{html.escape(label)}</b>.\n"
                        f'<a href="{html.escape(url)}">Open the search</a>')

        current = [it.id for it in items]
        current_set = set(current)
        entry["seen"] = (current + [i for i in entry["seen"] if i not in current_set])[:SEEN_CAP]

    del alerted[ALERTED_CAP:]

    if newly_watched:
        names = "\n".join(f"• {html.escape(l)} ({c} now)" for l, c in newly_watched)
        tg.text(f"✅ Now watching {len(newly_watched)} new search"
                f"{'es' if len(newly_watched) > 1 else ''}:\n{names}\n"
                "You'll get a message for each new listing.")
    if broken:
        names = "\n".join(f"• {html.escape(l)}: {html.escape(e)}" for l, e in broken)
        tg.text(f"⚠️ These searches have failed {FAIL_ALERT_AFTER} checks in a row:\n{names}\n"
                "The site may have changed or be blocking the bot. Other searches keep running.")
    if recovered:
        tg.text("✅ Working again:\n" + "\n".join(f"• {html.escape(l)}" for l in recovered))


def get_chat_id(token):
    r = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30).json()
    if not r.get("ok"):
        sys.exit(f"Telegram said: {r}")
    chats = {}
    for u in r.get("result", []):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username")
    if not chats:
        sys.exit("No chats found. Send your bot a message (e.g. 'hi') in Telegram, then run this again.")
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}   ({name})")


def migrate(state):
    # Searches saved by the first version: mark as already set up.
    for entry in state.get("searches", {}).values():
        if entry.get("seen") and "init" not in entry:
            entry["init"] = True
    state.pop("failures", None)
    state.pop("warned", None)


def main():
    ap = argparse.ArgumentParser(description="Mercari / Yahoo -> Telegram new listing alerts")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep running, checking every N seconds")
    ap.add_argument("--get-chat-id", action="store_true", help="print your Telegram chat ID")
    ap.add_argument("--test", action="store_true", help="send a test message")
    a = ap.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        sys.exit("Set TELEGRAM_BOT_TOKEN first (see README).")
    if a.get_chat_id:
        return get_chat_id(token)

    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        sys.exit("Set TELEGRAM_CHAT_ID first. Run with --get-chat-id to find it.")
    tg = Telegram(token, chat_id)

    if a.test:
        tg.text("👋 Alert bot is connected.")
        print("Test message sent.")
        return

    while True:
        state = load_state()
        migrate(state)
        asyncio.run(check_once(tg, state))
        save_state(state)
        if not a.loop:
            break
        time.sleep(max(60, a.loop))  # never faster than once a minute


if __name__ == "__main__":
    main()
