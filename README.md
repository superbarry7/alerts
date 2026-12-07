# Mercari Japan → Telegram new-listing alerts

Sends you a Telegram message, with a photo, price, condition and link, whenever a new
listing appears in any of your saved Mercari Japan searches. No Mercari account needed.

The first time a search is checked, the bot only records what's already listed and sends
one "✅ Now watching…" message listing the new searches. After that, you get one message per new listing.

---

## 1. Create the Telegram bot (5 min)

1. In Telegram, open a chat with **@BotFather** (the official one, with the blue tick).
2. Send `/newbot`. Pick a name, then a username ending in `bot` (e.g. `tolohra_mercari_bot`).
3. BotFather replies with a **token** like `7123456789:AAH...`. Keep it private.
4. Open a chat with your new bot and send it any message, e.g. `hi`.
   *(A bot can't message you until you've messaged it first.)*

**Want alerts in a shared group** (e.g. with your partner)? Create a Telegram group, add the
bot to it, and send a message in the group. Use the group's chat ID below
(it starts with `-`).

## 2. Find your chat ID

Easiest: open this in a browser, with your token in place of `<TOKEN>`:

```
https://api.telegram.org/bot<TOKEN>/getUpdates
```

Look for `"chat":{"id":123456789` — that number is your chat ID.

Or, on a computer with Python:

```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN="7123456789:AAH..."
python mercari_bot.py --get-chat-id
```

## 3. Add your searches

On jp.mercari.com, set up a search with the filters you want (keyword, brand, category,
size, price, condition…), then copy the URL from the address bar into `searches.txt`, one per line.
You can add a label after `|`:

```
https://jp.mercari.com/en/search?keyword=...&brand_id=658&status=on_sale | Brand 658 surf
```

The bot always checks newest-first, whatever sort the URL uses.

**How many searches?** Dozens is fine. The bot waits 3 seconds between searches, so
20 searches take about a minute per check and 50 take about 3 minutes. If a listing matches
more than one of your searches, you only get one alert for it. Each check reads the newest
120 listings per search, so very broad searches (a whole big brand with no keyword) can
miss items if more than 120 new ones appear between checks. Narrow searches avoid that,
and they're more useful anyway. If you go past about 50–60 searches, run it on a server
(option 5) with a longer gap between checks, e.g. `--loop 300`.

## 4. Run it free on GitHub (every ~5 minutes)

1. Create a GitHub account if you don't have one, then a **new public repository**
   (public repos get free unlimited Actions minutes; see the note below on private ones).
2. Upload all the files from this folder, **including the hidden `.github` folder**.
   Easiest: on the repo page, click **Add file → Upload files** and drag the whole folder in.
   Check that `.github/workflows/mercari-alerts.yml` appears in the repo.
3. Go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `TELEGRAM_BOT_TOKEN` — your bot token
   - `TELEGRAM_CHAT_ID` — your chat ID
   - `SEARCHES` *(optional but recommended for a public repo)* — paste your search lines
     here instead of in `searches.txt`, so nobody can see what you're sourcing. If you
     do this, delete the example line from `searches.txt`.
4. Go to the **Actions** tab. If it asks, enable workflows. Open **Mercari alerts** and press
   **Run workflow** to test it. You should get the "✅ Now watching…" message in Telegram.

After that it runs on its own. It saves the listings it has already seen in `seen.json`. Your
searches are stored there only as scrambled codes, so the file doesn't reveal them.

**About timing:** GitHub's minimum is every 5 minutes, and scheduled runs are often
5–15 minutes late at busy times. If you need faster alerts for pieces that sell quickly,
use option 5.

**Private repo instead?** Free private repos get 2,000 Actions minutes a month, and every
run counts as at least 1 minute. Every 5 minutes would use about 8,600, so change the
cron line in the workflow file to `"*/30 * * * *"` (every 30 minutes).

## 5. Faster alternative: run it on a small server or Raspberry Pi

Any always-on Linux machine (a ~£4/month VPS, a Raspberry Pi, an old laptop):

```bash
git clone <your repo>   # or copy the folder over
cd mercari-telegram-bot
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN="..." TELEGRAM_CHAT_ID="..."
python mercari_bot.py --test          # should send "Mercari alert bot is connected"
python mercari_bot.py --loop 120      # check every 2 minutes, forever
```

To keep it running after you log out, run it in `tmux`/`screen`, or as a systemd service.
If you use this option, turn off the GitHub workflow (Actions → Mercari alerts → ⋯ → Disable)
so you don't get every alert twice.

---

## Settings

| Variable | What it does | Default |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather | required |
| `TELEGRAM_CHAT_ID` | Where alerts go | required |
| `SEARCHES` | Search URLs, one per line (replaces `searches.txt`) | — |
| `MAX_ALERTS_PER_RUN` | Max alerts per search per check; extras are summed up in one message | 15 |
| `SEARCH_DELAY` | Seconds to wait between searches | 3 |
| `STATE_FILE` | Where seen listings are stored | `seen.json` |

## If it stops working

- The bot sends a **⚠️ warning** to Telegram after 6 failed checks in a row, and a ✅ when
  it recovers.
- The usual cause is Mercari changing how its site works. Update the library with
  `pip install -U mercapi` (on GitHub this happens automatically on the next run, unless the
  library itself hasn't been updated yet).
- If GitHub runs keep failing but the bot works from your own computer, Mercari may be
  blocking GitHub's servers. Switch to option 5.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The bot's own
  commits to `seen.json` normally keep it active. If it does pause, re-enable it in the Actions tab.

This uses Mercari's public, logged-out search, the same data the website shows anyone.
It's unofficial, so keep it modest: a handful of searches, checked every few minutes.
