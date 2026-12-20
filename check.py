#!/usr/bin/env python3
"""
Babble Steam Frame release watcher.

Checks the Project Babble shop for the Steam Frame "Babble Mouth Tracker Pro"
and raises the alarm (loud ntfy push to phone + PC, and a Gmail email) as soon
as it looks orderable. Smaller changes to the page (new price, new date, new
items in the shop) send a quieter heads-up.

Runs on GitHub Actions every ~30 minutes at a random moment (see
.github/workflows/babble-watch.yml). Also runs on any computer with Python 3.8+;
no extra packages needed.

Settings come from environment variables (GitHub Secrets):
  NTFY_TOPIC          your private ntfy topic name (phone + PC alarm)
  NTFY_SERVER         optional, default https://ntfy.sh
  NTFY_TOKEN          optional, only if you use a protected ntfy server
  GMAIL_ADDRESS       the Gmail account that sends the email
  GMAIL_APP_PASSWORD  a Gmail "app password" for that account (NOT your normal password)
  ALERT_EMAIL_TO      optional, where the email goes (default: GMAIL_ADDRESS)

Usage:
  python3 check.py                     check once
  python3 check.py --max-delay 1500    wait a random 0-25 min first, then check
  python3 check.py --test              send a test alarm on every channel
  python3 check.py --dry-run           print alerts instead of sending them
"""

import argparse
import difflib
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from html.parser import HTMLParser

# --------------------------------------------------------------------------
# What to watch
# --------------------------------------------------------------------------
PRO_URL = "https://babble.diy/store/babble-tracker-pro/"
SHOP_URL = "https://babble.diy/store/"

# Words on a button or the page that mean "you can buy it now".
BUY_WORDS = r"\b(order now|add to cart|buy now|pre-?order now|checkout|in stock now)\b"

PAGES = [
    {
        "id": "pro",
        "name": "Babble Mouth Tracker Pro (Steam Frame)",
        "url": PRO_URL,
        # If these are missing, the page didn't load properly (or moved): don't trust it.
        "must_contain": ["Mouth Tracker Pro"],
        # Visible text that showing up = ALARM.
        "alarm_if_found": [
            BUY_WORDS,
            r"\$\s?\d+(?:[.,]\d\d)?",                         # a price, e.g. "$179"
            r"\b\d+(?:\.\d\d)?\s?USD\b",                      # "179 USD"
            r"checkout is handled|fulfil?ment partner",       # PiShock checkout box (on buyable pages)
            r"select (?:your )?headset|choose your headset",  # headset picker (on buyable pages)
            r"\bin the box\b",                                # box contents list (on buyable pages)
            r"\badd to (?:cart|bag|basket)\b",
        ],
        # Visible text that disappearing = ALARM. (Today the buy button says
        # "Orders opening soon · Est. December 2026" and is greyed out.)
        "alarm_if_missing": ["Orders opening soon", "Price TBA", "Coming Soon"],
        # Raw page code (incl. hidden data and page description) showing up = ALARM.
        "raw_alarm_if_found": [
            r'availableForSale\\?"\s*:\s*true',               # a store product record that's for sale
            r"pishock\.com|discord\.gg/pishock",              # checkout partner's links
            r"cartCreate|checkoutUrl",
        ],
        "raw_alarm_if_missing": [r'name="description" content="[^"]*Orders opening soon'],
        # A clickable (not greyed-out) buy/order button = ALARM.
        "watch_buttons": True,
        "watch_products": False,
    },
    {
        "id": "shop",
        "name": "Babble shop front page",
        "url": SHOP_URL,
        "must_contain": ["Mouth Tracker Pro"],
        "alarm_if_found": [],
        # The Pro's card in the shop says "Coming Soon", "Est. Dec 2026", "Orders opening soon".
        # (Not the date: it moves, e.g. Dec 2026 -> Feb-Mar 2027, without being a release.)
        "alarm_if_missing": ["Orders opening soon", "Coming Soon"],
        "raw_alarm_if_found": [],
        "raw_alarm_if_missing": [],
        "watch_buttons": False,
        # New store product records: name with Pro/Frame = ALARM, anything else = heads-up.
        "watch_products": True,
    },
]
PRODUCT_ALARM_WORDS = r"\bpro\b|frame"

# The separate Google backup checker publishes its result here. If it says "on sale",
# GitHub relays the alarm (Google itself can't get through ntfy's shared-address limit).
GOOGLE_STATUS_URL = ("https://script.google.com/macros/s/"
                     "AKfycbyyXUuPcUpP_wy-AUlCgoz2ELiYV8sW8CakV3NkIogx7Xfa5Hkxnw65UtkzlHWOzQV3/exec")

# Babble's announcement feeds. A new post = heads-up; a new post about the Pro/Frame that
# talks about ordering/launch = ALARM.
FEEDS = [
    {"id": "blog", "name": "Babble blog", "url": "https://docs.babble.diy/blog/rss.xml"},
    {"id": "youtube", "name": "Babble YouTube",
     "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCv2iNebcgy9gCKPTRxejQew"},
    {"id": "github", "name": "Babble GitHub releases",
     "url": "https://github.com/Project-Babble/ProjectBabble/releases.atom"},
]
FEED_TOPIC_WORDS = r"\bpro\b|steam ?frame"
FEED_ALARM_WORDS = r"\border|pre-?order|on sale|available|in stock|launch|out now|released?\b|shop"

ALARM_REMINDERS = 2          # after the first alarm, ring again on the next N checks
FAIL_ALERT_AFTER = 6         # tell you if the shop can't be read this many checks in a row (~3 h)
HEARTBEAT_DAYS = 20          # touch state.json this often so GitHub keeps the schedule alive
USER_AGENT = "Mozilla/5.0 (compatible; babble-release-watcher/1.0; personal stock check ~every 30 min)"

HERE = os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------
# Reading the page
# --------------------------------------------------------------------------
class PageText(HTMLParser):
    """Collects the visible text lines and the <button>s of a page."""

    SKIP = {"script", "style", "svg", "noscript", "template", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.main_depth = 0
        self.saw_main = False
        self.all_lines = []
        self.main_lines = []
        self.buttons = []
        self._button = None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "main":
            self.main_depth += 1
            self.saw_main = True
        elif tag == "button":
            self._button = {
                "text": [],
                "disabled": any(k == "disabled" for k, _ in attrs)
                or any(k == "aria-disabled" and v == "true" for k, v in attrs),
                "in_main": self.main_depth > 0,
            }

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            if self.skip:
                self.skip -= 1
        elif tag == "main":
            if self.main_depth:
                self.main_depth -= 1
        elif tag == "button" and self._button is not None:
            self._button["text"] = " ".join(self._button["text"]).strip()
            self.buttons.append(self._button)
            self._button = None

    def handle_data(self, data):
        if self.skip:
            return
        text = " ".join(data.split())
        if not text:
            return
        self.all_lines.append(text)
        if self.main_depth:
            self.main_lines.append(text)
        if self._button is not None:
            self._button["text"].append(text)


def fetch(url, attempts=3):
    last_error = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    "Cache-Control": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, "replace")
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"could not download {url}: {last_error}")


def evaluate(page, html):
    """Returns what the page says: ok?, its text lines, released?, and why."""
    parser = PageText()
    parser.feed(html)
    parser.close()
    lines = parser.main_lines if (parser.saw_main and parser.main_lines) else parser.all_lines
    text = "\n".join(lines)
    low = text.lower()

    missing = [m for m in page["must_contain"] if m.lower() not in low]
    if missing:
        return {"ok": False, "why": f"page didn't contain {missing!r} (site changed, URL moved, or an error page)"}

    reasons = []
    for pattern in page.get("alarm_if_found", []):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            reasons.append(f'the page now says "{match.group(0)}"')
    for phrase in page.get("alarm_if_missing", []):
        if phrase.lower() not in low:
            reasons.append(f'"{phrase}" is no longer on the page')
    for pattern in page.get("raw_alarm_if_found", []):
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            reasons.append(f'the page code now contains "{match.group(0)}"')
    for pattern in page.get("raw_alarm_if_missing", []):
        if not re.search(pattern, html, re.IGNORECASE):
            reasons.append(f"the page code no longer matches {pattern!r}")
    buttons = [b for b in parser.buttons if b["in_main"] or not parser.saw_main]
    if page.get("watch_buttons"):
        for b in buttons:
            if not b["disabled"] and re.search(BUY_WORDS + r"|\b(order|buy)\b", b["text"], re.IGNORECASE):
                reasons.append(f'the "{b["text"]}" button is now clickable')

    # Unique, in order.
    reasons = list(dict.fromkeys(reasons))
    status_buttons = [f'{b["text"]} ({"greyed out" if b["disabled"] else "CLICKABLE"})' for b in buttons if b["text"]]
    products = extract_products(html) if page.get("watch_products") else []
    return {"ok": True, "lines": lines, "released": bool(reasons), "reasons": reasons,
            "buttons": status_buttons, "products": products}


def extract_products(html):
    """Store product records embedded in the page: [[handle, title], ...]."""
    raw = html.replace('\\"', '"')
    found = {}
    for m in re.finditer(r'"handle"\s*:\s*"([^"]+)"', raw):
        title = re.search(r'"title"\s*:\s*"([^"]+)"', raw[m.end():m.end() + 400])
        found.setdefault(m.group(1), title.group(1) if title else m.group(1))
    return sorted([h, t] for h, t in found.items())


def read_feed(xml_text):
    """RSS or Atom -> [{"id","title","link","text"}] (newest first as published)."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_text)
    items = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        fields = {}
        for child in el.iter():
            name = child.tag.split("}")[-1]
            if name == "link" and child.get("href"):
                fields.setdefault("link", child.get("href"))
            elif child.text and child.text.strip():
                fields.setdefault(name, child.text.strip())
        ident = fields.get("guid") or fields.get("id") or fields.get("link") or fields.get("title")
        if not ident:
            continue
        text = " ".join(fields.get(k, "") for k in ("title", "description", "summary", "content"))
        text = re.sub(r"<[^>]+>", " ", text)
        items.append({"id": ident, "title": fields.get("title", "(no title)"),
                      "link": fields.get("link", ""), "text": text})
    return items


def check_feeds(state_feeds, html_dir=None):
    """Returns (new_state_feeds, alarm_reasons, notices, problems)."""
    new_state, alarms, notices, problems = dict(state_feeds), [], [], []
    for feed in FEEDS:
        try:
            if html_dir:
                path = os.path.join(html_dir, feed["id"] + ".xml")
                if not os.path.exists(path):
                    continue
                with open(path, encoding="utf-8") as f:
                    xml_text = f.read()
            else:
                xml_text = fetch(feed["url"])
            items = read_feed(xml_text)
        except Exception as exc:
            problems.append(f"{feed['name']}: {exc}")
            print(f"[{feed['id']}] PROBLEM: {exc}")
            continue
        seen = state_feeds.get(feed["id"])
        ids = [i["id"] for i in items]
        print(f"[{feed['id']}] {len(items)} posts" + (f", newest: {items[0]['title']}" if items else ""))
        if seen is not None:
            for item in items:
                if item["id"] in seen:
                    continue
                line = f'{feed["name"]}: new post "{item["title"]}" {item["link"]}'
                about_pro = re.search(FEED_TOPIC_WORDS, item["text"], re.IGNORECASE)
                buying = re.search(FEED_ALARM_WORDS, item["text"], re.IGNORECASE)
                (alarms if (about_pro and buying) else notices).append(line)
            ids = list(dict.fromkeys(ids + seen))[:200]
        new_state[feed["id"]] = ids
    return new_state, alarms, notices, problems


def describe_diff(old_lines, new_lines, limit=30):
    out = []
    for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0):
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("+"):
            out.append("NEW:     " + line[1:])
        elif line.startswith("-"):
            out.append("REMOVED: " + line[1:])
    if len(out) > limit:
        out = out[:limit] + [f"... and {len(out) - limit} more changed lines"]
    return out


# --------------------------------------------------------------------------
# Sending alerts
# --------------------------------------------------------------------------
class Alert:
    def __init__(self, kind, title, body, url, priority, tags, email_subject):
        self.kind, self.title, self.body, self.url = kind, title, body, url
        self.priority, self.tags, self.email_subject = priority, tags, email_subject


def settings():
    env = os.environ.get
    gmail = (env("GMAIL_ADDRESS") or "").strip()
    return {
        "ntfy_topic": (env("NTFY_TOPIC") or "").strip(),
        "ntfy_server": (env("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/"),
        "ntfy_token": (env("NTFY_TOKEN") or "").strip(),
        "gmail": gmail,
        "gmail_password": (env("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip(),
        "email_to": (env("ALERT_EMAIL_TO") or "").strip() or gmail,
    }


def send_ntfy(cfg, alert):
    payload = {
        "topic": cfg["ntfy_topic"],
        "title": alert.title,
        "message": alert.body[:3900],
        "priority": alert.priority,
        "tags": alert.tags,
    }
    if alert.url:
        payload["click"] = alert.url
        payload["actions"] = [{"action": "view", "label": "Open store page", "url": alert.url}]
    req = urllib.request.Request(
        cfg["ntfy_server"] + "/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    if cfg["ntfy_token"]:
        req.add_header("Authorization", "Bearer " + cfg["ntfy_token"])
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def send_email(cfg, alert):
    msg = EmailMessage()
    msg["Subject"] = alert.email_subject
    msg["From"] = f"Babble watcher <{cfg['gmail']}>"
    msg["To"] = cfg["email_to"]
    if alert.priority >= 5:
        msg["X-Priority"] = "1"
        msg["Importance"] = "high"
    body = alert.body
    if alert.url:
        body += f"\n\nStore page: {alert.url}"
    body += "\n\n-- sent by your Babble watcher (GitHub Actions)"
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(cfg["gmail"], cfg["gmail_password"])
        smtp.send_message(msg)


def send_github_issue(cfg, alert):
    """Opens an issue in this repo that @mentions the owner -> GitHub emails them."""
    repo = os.environ["GITHUB_REPOSITORY"]
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER") or repo.split("/")[0]
    body = f"@{owner}\n\n{alert.body}"
    if alert.url:
        body += f"\n\n**Store page:** {alert.url}"
    payload = {"title": alert.email_subject, "body": body}
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def deliver(cfg, alert, dry_run=False):
    """Sends on every configured channel. Returns True if at least one worked."""
    if dry_run:
        print(f"\n[dry-run] would send {alert.kind.upper()} (priority {alert.priority})")
        print(f"  title  : {alert.title}")
        print(f"  email  : {alert.email_subject}")
        print("  body   : " + alert.body.replace("\n", "\n           "))
        return True
    channels = []
    if cfg["ntfy_topic"]:
        channels.append(("ntfy (phone + PC alarm)", send_ntfy))
    if cfg["gmail"] and cfg["gmail_password"]:
        channels.append(("Gmail", send_email))
    if os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPOSITORY"):
        channels.append(("GitHub issue (emails you)", send_github_issue))
    if not channels:
        print("ERROR: no alert channel is set up. Add the NTFY_TOPIC and/or GMAIL_* secrets.")
        return False
    worked = False
    for name, send in channels:
        try:
            send(cfg, alert)
            print(f"  sent via {name}")
            worked = True
        except Exception as exc:  # keep going with the other channel
            print(f"  FAILED to send via {name}: {exc}")
    return worked


def alarm_alert(reasons, reminder=False):
    title = ("Reminder: " if reminder else "") + "Babble Steam Frame tracker looks AVAILABLE - go order!"
    body = (
        "The Babble Mouth Tracker Pro (made for Steam Frame) looks like it can be ordered now.\n\n"
        "Why I think so:\n- " + "\n- ".join(reasons)
    )
    return Alert(
        "alarm", title, body, PRO_URL, 5, ["rotating_light", "shopping_cart"],
        ("[REMINDER] " if reminder else "") + "BABBLE ALERT: Steam Frame tracker (Pro) looks available!",
    )


# --------------------------------------------------------------------------
# State (what the shop looked like last time)
# --------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(path, state):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def run_check(args, cfg):
    state = load_state(args.state)
    old_pages = state.get("pages", {})
    new_pages = dict(old_pages)
    alarm_reasons, notices, problems = [], [], []

    pages = [p for p in PAGES if p["id"] == "pro"] if args.pro_only else PAGES
    for page in pages:
        try:
            if args.html_dir:
                with open(os.path.join(args.html_dir, page["id"] + ".html"), encoding="utf-8") as f:
                    html = f.read()
            else:
                html = fetch(page["url"])
            result = evaluate(page, html)
        except Exception as exc:
            problems.append(f"{page['name']}: {exc}")
            print(f"[{page['id']}] PROBLEM: {exc}")
            continue
        if not result["ok"]:
            problems.append(f"{page['name']}: {result['why']}")
            print(f"[{page['id']}] PROBLEM: {result['why']}")
            continue

        old = old_pages.get(page["id"], {})
        was_released = old.get("released", False)
        print(f"[{page['id']}] {'LOOKS AVAILABLE' if result['released'] else 'still coming soon'}"
              + (f"  | buttons: {'; '.join(result['buttons'])}" if result["buttons"] else ""))

        if result["released"] and not was_released:
            alarm_reasons += [f"{page['name']}: {r}" for r in result["reasons"]]
        elif not result["released"] and was_released:
            notices.append(f"{page['name']}: no longer looks orderable (sold out or paused?). "
                           "I'll ring again if it comes back.")
        if old.get("lines") and old["lines"] != result["lines"]:
            changes = describe_diff(old["lines"], result["lines"])
            if changes:
                notices.append(f"{page['name']} changed:\n" + "\n".join(changes))
        if page.get("watch_products") and "products" in old:
            known = {h for h, _ in old["products"]}
            for handle, title in result["products"]:
                if handle in known:
                    continue
                if re.search(PRODUCT_ALARM_WORDS, f"{handle} {title}", re.IGNORECASE):
                    alarm_reasons.append(f'{page["name"]}: new store product "{title}" ({handle})')
                else:
                    notices.append(f'{page["name"]}: new store product "{title}" ({handle})')
        entry = {"released": result["released"], "lines": result["lines"]}
        if page.get("watch_products"):
            entry["products"] = result["products"]
        new_pages[page["id"]] = entry

    if args.pro_only:   # quick check: Pro page only, feeds untouched
        feeds_state, feed_alarms, feed_notices, feed_problems = state.get("feeds", {}), [], [], []
    else:
        feeds_state, feed_alarms, feed_notices, feed_problems = check_feeds(state.get("feeds", {}), args.html_dir)
    alarm_reasons += feed_alarms
    notices += feed_notices
    if feed_problems and len(feed_problems) == len(FEEDS):
        problems += feed_problems

    google_relayed = state.get("google_relayed")
    google_test = None
    if not args.html_dir:
        try:
            g = json.loads(fetch(GOOGLE_STATUS_URL, attempts=1))
            key = None
            if g.get("test"):
                key = "test:" + g["test"]
            elif g.get("released") and g.get("releasedAt"):
                at = datetime.fromisoformat(g["releasedAt"].replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - at).total_seconds() < 6 * 3600:
                    key = "release:" + g["releasedAt"]
            print(f"[google] backup says {'ON SALE' if g.get('released') else 'still coming soon'}"
                  + (" (test signal)" if g.get("test") else ""))
            if key and key != google_relayed:
                if key.startswith("test:"):
                    google_test = key
                else:
                    alarm_reasons += ["Google backup checker: " + r for r in (g.get("reasons") or ["says it's on sale"])]
                google_relayed = key
        except Exception as exc:
            print(f"[google] could not read the backup's status: {exc}")

    first_run = not old_pages
    alerts = []
    if google_test:
        alerts.append(Alert("test", "TEST: Google backup alarm (relayed by GitHub)",
                            "Test of the Google backup checker. Relayed by GitHub.", PRO_URL, 5,
                            ["test_tube", "rotating_light"], "BABBLE ALERT TEST: Google backup relay (not real)"))
    reminders_left = state.get("reminders_left", 0)
    any_released = any(p.get("released") for p in new_pages.values())

    if alarm_reasons:
        alarm = alarm_alert(alarm_reasons)
        if notices:
            alarm.body += "\n\nWhat changed on the pages:\n\n" + "\n\n".join(notices)
        alerts.append(alarm)
        reminders_left = ALARM_REMINDERS
    else:
        if any_released and reminders_left > 0:
            alerts.append(alarm_alert(["it still looks available (this is a reminder)"], reminder=True))
            reminders_left -= 1
        if notices and not first_run:
            alerts.append(Alert(
                "notice", "Babble shop page changed (not on sale yet)",
                "Something changed on the Babble shop, but it doesn't look orderable yet.\n\n"
                + "\n\n".join(notices),
                PRO_URL, 4, ["eyes"], "Babble watcher: the shop page changed",
            ))
    if not any_released:
        reminders_left = 0

    fail_streak = state.get("fail_streak", 0)
    fail_notified = state.get("fail_notified", False)
    if problems:
        fail_streak += 1
        if fail_streak >= FAIL_ALERT_AFTER and not fail_notified:
            alerts.append(Alert(
                "problem", "Babble watcher can't read the shop",
                f"The last {fail_streak} checks couldn't read the Babble shop properly:\n- "
                + "\n- ".join(problems)
                + "\n\nThe site may be down or redesigned. Please look at the store yourself.",
                PRO_URL, 3, ["warning"], "Babble watcher: can't read the shop",
            ))
            fail_notified = True
    else:
        fail_streak, fail_notified = 0, False

    if first_run and not alarm_reasons:
        print("First run: saved what the shop looks like now. You'll hear from me when it changes.")

    delivered_all = True
    for alert in alerts:
        print(f"Sending {alert.kind}: {alert.title}")
        if not deliver(cfg, alert, args.dry_run):
            delivered_all = False

    if not delivered_all:
        # Don't save, so the next check notices the same thing and tries again.
        print("ERROR: at least one alert could not be delivered; state not saved, will retry next run.")
        return 1

    today = datetime.now(timezone.utc).date()
    heartbeat = state.get("heartbeat")
    try:
        stale = (today - datetime.strptime(heartbeat, "%Y-%m-%d").date()).days >= HEARTBEAT_DAYS
    except (TypeError, ValueError):
        stale = True
    new_state = {
        "pages": new_pages,
        "feeds": feeds_state,
        "google_relayed": google_relayed,
        "reminders_left": reminders_left,
        "fail_streak": fail_streak,
        "fail_notified": fail_notified,
        "heartbeat": today.isoformat() if stale else heartbeat,
    }
    if new_state != state:
        save_state(args.state, new_state)
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Watch the Babble shop for the Steam Frame tracker.")
    ap.add_argument("--state", default=os.path.join(HERE, "state.json"), help="where to remember the last check")
    ap.add_argument("--max-delay", type=int, default=0, help="wait a random 0..N seconds before checking")
    ap.add_argument("--test", action="store_true", help="send a test alarm on every channel and exit")
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending them")
    ap.add_argument("--html-dir", help="(testing) read <page id>.html files from here instead of the web")
    ap.add_argument("--pro-only", action="store_true", help="quick check of only the Pro product page")
    args = ap.parse_args()
    cfg = settings()

    if args.test:
        alert = Alert(
            "test", "TEST: Babble watcher alarm",
            "This is a test. If your phone rang, your PC showed a red alarm window, and you got this "
            "email, everything is set up. The real alarm looks exactly like this.",
            PRO_URL, 5, ["test_tube", "rotating_light"], "BABBLE ALERT TEST: Babble watcher alarm (not real)",
        )
        return 0 if deliver(cfg, alert, args.dry_run) else 1

    if args.max_delay > 0:
        wait = random.randint(0, args.max_delay)
        print(f"Waiting a random {wait // 60} min {wait % 60} s before checking...")
        sys.stdout.flush()
        time.sleep(wait)

    print(f"Checking at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    return run_check(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
