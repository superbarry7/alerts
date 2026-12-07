#!/usr/bin/env python3
"""
Mercari Japan -> Telegram new-listing alerts.

No Mercari account needed. Reads Mercari search URLs, checks them for listings
it has not seen before, and sends each new one to a Telegram chat.

Usage:
  python mercari_bot.py                 # check once (used by GitHub Actions)
  python mercari_bot.py --loop 120      # keep running, check every 120 s (server / Pi)
  python mercari_bot.py --get-chat-id   # print your Telegram chat ID (setup helper)
  python mercari_bot.py --test          # send a test message to Telegram

Settings (environment variables):
  TELEGRAM_BOT_TOKEN   token from @BotFather                       (required)
  TELEGRAM_CHAT_ID     chat to send alerts to                      (required)
  SEARCHES             optional: search URLs, one per line. If set, it is used
                       instead of searches.txt (handy for keeping them private).
  STATE_FILE           optional: where seen IDs are kept (default seen.json)
  MAX_ALERTS_PER_RUN   optional: cap per search per check (default 15)
  SEARCH_DELAY         optional: seconds to wait between searches (default 3)
"""

import argparse
import asyncio
import hashlib
import html
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from mercapi import Mercapi
from mercapi.requests.search import SearchRequestData as SRD

HERE = Path(__file__).resolve().parent
SEARCHES_FILE = HERE / "searches.txt"
STATE_FILE = Path(os.environ.get("STATE_FILE", HERE / "seen.json"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS_PER_RUN", "15"))
SEEN_CAP = 500             # IDs remembered per search (each check reads the newest 120)
ALERTED_CAP = 3000         # recently alerted IDs, to avoid repeats across overlapping searches
SEARCH_DELAY = float(os.environ.get("SEARCH_DELAY", "3"))  # seconds between searches, to stay polite
FAIL_ALERT_AFTER = 6       # consecutive failed checks before a warning is sent

CONDITIONS = {
    1: "New / unused",
    2: "Like new",
    3: "No visible wear",
    4: "Some wear",
    5: "Worn / marked",
    6: "Poor",
}


# ---------------------------------------------------------------- searches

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
        if not label:
            q = parse_qs(urlparse(url).query)
            label = q.get("keyword", ["(no keyword)"])[0] or "(no keyword)"
        out.append((label, url))
    return out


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
    is looking for new listings.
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


# ---------------------------------------------------------------- state

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            print("! seen.json was unreadable, starting fresh", file=sys.stderr)
    return {"searches": {}, "failures": 0, "warned": False}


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


def item_url(item):
    if getattr(item, "item_type", "") == "ITEM_TYPE_BEYOND":
        return f"https://jp.mercari.com/shops/product/{item.id_}"
    return f"https://jp.mercari.com/item/{item.id_}"


def format_item(label, item):
    price = getattr(item, "real_price", item.price)
    price_txt = f"¥{price:,}" if price is not None else "No price"
    cond = CONDITIONS.get(getattr(item, "item_condition_id", None), "")
    created = getattr(item, "created", None)
    when = ""
    if isinstance(created, datetime):
        mins = int((datetime.now(timezone.utc) - created.astimezone(timezone.utc)).total_seconds() // 60)
        when = f" · listed {mins} min ago" if 0 <= mins < 180 else ""
    lines = [
        f"🆕 <b>{html.escape(label)}</b>",
        html.escape(item.name),
        f"<b>{price_txt}</b>" + (f" · {cond}" if cond else "") + when,
        f'<a href="{item_url(item)}">Open on Mercari</a>',
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- core

async def fetch(mercapi, url):
    res = await mercapi.search(**url_to_search_args(url))
    return res.items


async def check_once(tg, state):
    searches = load_searches()
    if not searches:
        print("No searches found. Add URLs to searches.txt or the SEARCHES variable.")
        return
    mercapi = Mercapi()
    any_ok = False
    alerted = state.setdefault("alerted", [])
    alerted_set = set(alerted)
    newly_watched = []
    for n, (label, url) in enumerate(searches):
        if n:
            time.sleep(SEARCH_DELAY)
        key = search_key(url)
        try:
            items = await fetch(mercapi, url)
        except Exception as e:  # network error, Mercari change, block, etc.
            print(f"! {label}: search failed: {e!r}", file=sys.stderr)
            continue
        any_ok = True
        entry = state["searches"].setdefault(key, {"seen": []})
        seen = set(entry["seen"])
        first_run = not entry["seen"]
        new = [it for it in items if it.id_ not in seen]

        if first_run:
            print(f"- {label}: first run, remembering {len(items)} current listings (no alerts)")
            newly_watched.append(label)
        else:
            # Skip items already sent for another search that overlaps this one.
            dupes = [it for it in new if it.id_ in alerted_set]
            new = [it for it in new if it.id_ not in alerted_set]
            print(f"- {label}: {len(items)} listings, {len(new)} new"
                  + (f" ({len(dupes)} already sent via another search)" if dupes else ""))
            for it in new:
                alerted.insert(0, it.id_)
                alerted_set.add(it.id_)
            to_send = list(reversed(new[:MAX_ALERTS]))  # oldest first, newest last
            for it in to_send:
                thumb = it.thumbnails[0] if getattr(it, "thumbnails", None) else None
                cap = format_item(label, it)
                tg.photo(thumb, cap) if thumb else tg.text(cap, preview=True)
                time.sleep(1.1)
            if len(new) > MAX_ALERTS:
                tg.text(f"…and {len(new) - MAX_ALERTS} more new in <b>{html.escape(label)}</b>.\n"
                        f'<a href="{html.escape(url)}">Open the search</a>')

        # Newest IDs first, capped so the file doesn't grow forever.
        current = [it.id_ for it in items]
        current_set = set(current)
        merged = current + [i for i in entry["seen"] if i not in current_set]
        entry["seen"] = merged[:SEEN_CAP]

    del alerted[ALERTED_CAP:]
    if newly_watched:
        names = "\n".join(f"• {html.escape(l)}" for l in newly_watched)
        tg.text(f"✅ Now watching {len(newly_watched)} new search"
                f"{'es' if len(newly_watched) > 1 else ''}:\n{names}\n"
                "Current listings noted. You'll get a message for each new one.")

    # Warn once if Mercari keeps failing (e.g. site change or IP block), and on recovery.
    if any_ok:
        if state.get("warned"):
            tg.text("✅ Mercari checks are working again.")
        state["failures"], state["warned"] = 0, False
    else:
        state["failures"] = state.get("failures", 0) + 1
        if state["failures"] >= FAIL_ALERT_AFTER and not state.get("warned"):
            tg.text(f"⚠️ Mercari checks have failed {state['failures']} times in a row. "
                    "Mercari may have changed something or be blocking this server. "
                    "Try updating mercapi: pip install -U mercapi")
            state["warned"] = True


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


def main():
    ap = argparse.ArgumentParser(description="Mercari Japan -> Telegram new listing alerts")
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
        tg.text("👋 Mercari alert bot is connected.")
        print("Test message sent.")
        return

    while True:
        state = load_state()
        asyncio.run(check_once(tg, state))
        save_state(state)
        if not a.loop:
            break
        time.sleep(max(60, a.loop))  # never faster than once a minute


if __name__ == "__main__":
    main()
