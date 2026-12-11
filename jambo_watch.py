#!/usr/bin/env python3
"""
Watch Yakiniku Jambo Hanare (TableCheck) for an open table:
  2 adults · Counter · "Course reservation" (Chateaubriand course) · Feb 1–7, 2027

Every 30 minutes it asks TableCheck the same question the booking page asks
when you pick a date + time, for every time slot on every date, and alerts you
the moment any slot comes back available.

Run:   python3 jambo_watch.py
Stop:  Ctrl+C

Optional phone alerts: install the free "ntfy" app, subscribe to a topic name
nobody would guess (e.g. ben-jambo-8x2k), then run:
       python3 jambo_watch.py --ntfy ben-jambo-8x2k

No extra packages needed (standard Python 3 only).
"""

import argparse
import datetime as dt
import http.cookiejar
import json
import os
import platform
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser

# ---- What we're looking for -------------------------------------------------
SHOP = "yakiniku-jambo-hanare"
# Feb 1–7, minus Feb 6 (Yokohama, Lunar New Year).
# Feb 2 is DisneySea day: still watched, but flagged with an asterisk.
DATES = [dt.date(2027, 2, d) for d in (1, 2, 3, 4, 5, 7)]
DATE_NOTES = {dt.date(2027, 2, 2): "* DisneySea day"}

def day_label(d):
    note = DATE_NOTES.get(d)
    return f"{d:%a %b %-d}" + (f" ({note})" if note else "")
ADULTS = 2
COUNTER_CATEGORY = "66761d96ee97d6a2169dce98"        # "Counter"
COURSE_ITEM = "640021363a0d11003c986773"             # "Course reservation" (¥20,000)
CHECK_EVERY_MIN = 30
BACKOFF_MIN = 45          # wait this long after TableCheck says "too many requests"
# Only these dinner start times (Tokyo time), inclusive.
EARLIEST, LATEST = (18, 0), (20, 0)      # 6:00 PM – 8:00 PM
# Send a phone update after every check, even when nothing is open.
REPORT_EVERY_CHECK = True
# -----------------------------------------------------------------------------

BASE = f"https://www.tablecheck.com/en/shops/{SHOP}"
RESERVE_URL = f"{BASE}/reserve"
JST = dt.timezone(dt.timedelta(hours=9))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.token = None

    def _get(self, url, json_mode=False):
        headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
        if json_mode:
            headers.update({
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": RESERVE_URL,
            })
        req = urllib.request.Request(url, headers=headers)
        with self.opener.open(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def start_session(self):
        """Load the booking page once to get a session cookie + form token."""
        html = self._get(RESERVE_URL)
        m = (re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
             or re.search(r'name="authenticity_token"[^>]*value="([^"]+)"', html))
        if not m:
            raise RuntimeError("Couldn't find the page's form token "
                               "(TableCheck may have changed or blocked the request).")
        self.token = m.group(1)

    def _params(self, extra):
        p = [("authenticity_token", self.token),
             ("reservation[num_people_adult]", str(ADULTS)),
             ("reservation[num_people_child]", ""),
             ("reservation[num_people_baby]", "")]
        p += extra
        p += [("reservation[orders_attributes][0][menu_item_id]", COURSE_ITEM),
              ("reservation[orders_attributes][0][is_group_order]", "true")]
        return urllib.parse.urlencode(p)

    def time_slots(self, date):
        """All bookable start times listed for that date: [(label, epoch), ...]."""
        q = self._params([("reservation[start_date]", date.isoformat())])
        data = json.loads(self._get(f"{BASE}/sheets?{q}", json_mode=True))
        return data.get("slots", [])

    def is_available(self, epoch):
        """The same check the page runs when you pick a time (the popup)."""
        q = self._params([("reservation[start_at_epoch]", str(epoch)),
                          ("reservation[service_category]", COUNTER_CATEGORY)])
        data = json.loads(self._get(f"{BASE}/available?{q}", json_mode=True))
        # A full slot replies {"status":"failure","data":null}. Treat anything
        # else as open, so an unfamiliar "yes" reply still triggers an alert.
        return data.get("status") != "failure", data


def notify(title, msg, ntfy_topic=None):
    print(f"\n🔔 {title}: {msg}\n", flush=True)
    system = platform.system()
    try:
        if system == "Darwin":
            safe = lambda s: s.replace('"', "'")
            subprocess.run(["osascript", "-e",
                            f'display notification "{safe(msg)}" with title "{safe(title)}" sound name "Glass"'],
                           check=False)
            subprocess.run(["say", "Jambo table available"], check=False)
        elif system == "Windows":
            import winsound
            for _ in range(3):
                winsound.Beep(1000, 400)
        else:
            subprocess.run(["notify-send", title, msg], check=False)
    except Exception:
        pass
    print("\a", end="", flush=True)
    if ntfy_topic:
        send_ntfy(ntfy_topic, title, msg)


def send_ntfy(topic, title, msg, priority="urgent", tags="meat_on_bone"):
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
            headers={"Title": title, "Priority": priority,
                     "Tags": tags, "Click": RESERVE_URL})
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        print(f"  (phone alert failed: {e})")


def run_check(client):
    """Return list of (date, label) that are open right now."""
    client.start_session()          # fresh token/cookie each round
    found = []
    dates = DATES[:]
    random.shuffle(dates)              # different order every check
    for d in dates:
        slots = client.time_slots(d)
        time.sleep(random.uniform(1.5, 5.0))
        if not slots:
            print(f"  {day_label(d)}: no times listed")
            continue
        open_here = []
        slots = [(lab, ep) for lab, ep in slots
                 if EARLIEST <= (dt.datetime.fromtimestamp(ep, JST).hour,
                                 dt.datetime.fromtimestamp(ep, JST).minute) <= LATEST]
        random.shuffle(slots)
        for label, epoch in slots:
            ok, raw = client.is_available(epoch)
            if ok:
                open_here.append(label)
                found.append((d, label))
                print(f"  {d:%b %d} {label}: reply {raw}")
            time.sleep(random.uniform(1.5, 5.0))
        status = ", ".join(open_here) if open_here else "full"
        print(f"  {day_label(d)}: {status}")
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ntfy", help="ntfy.sh topic for phone push alerts")
    ap.add_argument("--once", action="store_true", help="check one time and exit")
    ap.add_argument("--no-open", action="store_true",
                    help="don't open the booking page when something is found")
    args = ap.parse_args()
    args.ntfy = args.ntfy or os.environ.get("NTFY_TOPIC") or None
    in_actions = bool(os.environ.get("GITHUB_ACTIONS"))
    deadline = None
    if in_actions:
        args.no_open = True
        # Check every CHECK_EVERY_MIN inside this one run, then exit so the
        # workflow can start the next run itself (GitHub's cron is unreliable).
        deadline = time.time() + int(os.environ.get("LOOP_MINUTES", "330")) * 60

    print(f"Watching Jambo Hanare: {ADULTS} adults · Counter · Course · "
          f"{', '.join(f'{d:%b %-d}' + ('*' if d in DATE_NOTES else '') for d in DATES)}, every {CHECK_EVERY_MIN} min. Ctrl+C to stop.")
    client = Client()
    already_alerted = set()
    errors_in_a_row = 0

    while True:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        print(f"[{stamp}] checking…", flush=True)
        try:
            found = run_check(client)
            if errors_in_a_row >= 3 and args.ntfy:
                send_ntfy(args.ntfy, "Jambo watcher: working again",
                          "Checks are getting through again.", priority="high", tags="white_check_mark")
            errors_in_a_row = 0
            wait_min = CHECK_EVERY_MIN
            new = [f for f in found if f not in already_alerted]
            if new:
                msg = "; ".join(f"{day_label(d)} {t}" for d, t in new)
                notify("Jambo Hanare counter course OPEN", msg, args.ntfy)
                if not args.no_open:
                    webbrowser.open(RESERVE_URL)
                already_alerted.update(new)
            # forget slots that filled back up, so a re-opening alerts again
            already_alerted &= set(found)
            if not found:
                print("  nothing open yet.")
                if REPORT_EVERY_CHECK and args.ntfy:
                    send_ntfy(args.ntfy, "Jambo watcher: still looking",
                              f"Checked Feb 1, 2*, 3, 4, 5, 7 (6-8 PM) at {dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))):%-I:%M %p} ET - nothing open. Next check in ~{wait_min} min.",
                              priority="high", tags="hourglass")
        except Exception as e:
            errors_in_a_row += 1
            print(f"  check failed: {e}")
            wait_min = BACKOFF_MIN if "429" in str(e) else CHECK_EVERY_MIN
            blocked = "403" in str(e) or "429" in str(e) or "token" in str(e)
            why = ("TableCheck seems to be blocking the watcher"
                   if blocked else "Checks are failing")
            if REPORT_EVERY_CHECK and args.ntfy and errors_in_a_row != 3:
                send_ntfy(args.ntfy, "Jambo watcher: check didn't go through",
                          f"{why} ({str(e)[:80]}). Trying again in ~{wait_min} min.",
                          priority="high", tags="hourglass")
            # Alert after 3 failures in a row, then about once an hour while it lasts.
            if errors_in_a_row == 3 or (errors_in_a_row > 3 and errors_in_a_row % 6 == 0):
                if args.ntfy:
                    send_ntfy(args.ntfy, "Jambo watcher: possibly blocked",
                              f"{why}: {str(e)[:150]}. Alerts may not work until this clears.",
                              priority="high", tags="warning")
                if not in_actions:
                    notify("Jambo watcher having trouble",
                           f"3 checks in a row failed: {e}", None)

        if args.once:
            break
        if deadline and time.time() + wait_min * 60 > deadline:
            print("Loop time used up; handing off to the next run.")
            break
        print(f"  next check in about {wait_min} min (±4)", flush=True)
        time.sleep(wait_min * 60 + random.randint(-240, 240))   # ±4 min


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
#!/usr/bin/env python3
"""
Watch Yakiniku Jambo Hanare (TableCheck) for an open table:
  2 adults · Counter · "Course reservation" (Chateaubriand course) · Feb 1–7, 2027

Every 15 minutes it asks TableCheck the same question the booking page asks
when you pick a date + time, for every time slot on every date, and alerts you
the moment any slot comes back available.

Run:   python3 jambo_watch.py
Stop:  Ctrl+C

Optional phone alerts: install the free "ntfy" app, subscribe to a topic name
nobody would guess (e.g. ben-jambo-8x2k), then run:
       python3 jambo_watch.py --ntfy ben-jambo-8x2k

No extra packages needed (standard Python 3 only).
"""

import argparse
import datetime as dt
import http.cookiejar
import json
import os
import platform
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser

# ---- What we're looking for -------------------------------------------------
SHOP = "yakiniku-jambo-hanare"
# Feb 1–7, minus Feb 6 (Yokohama, Lunar New Year).
# Feb 2 is DisneySea day: still watched, but flagged with an asterisk.
DATES = [dt.date(2027, 2, d) for d in (1, 2, 3, 4, 5, 7)]
DATE_NOTES = {dt.date(2027, 2, 2): "* DisneySea day"}

def day_label(d):
    note = DATE_NOTES.get(d)
    return f"{d:%a %b %-d}" + (f" ({note})" if note else "")
ADULTS = 2
COUNTER_CATEGORY = "66761d96ee97d6a2169dce98"        # "Counter"
COURSE_ITEM = "640021363a0d11003c986773"             # "Course reservation" (¥20,000)
CHECK_EVERY_MIN = 15
BACKOFF_MIN = 30          # wait this long after TableCheck says "too many requests"
# Until this time (unix seconds) also send a quiet "nothing open yet" ping each check.
STATUS_PINGS_UNTIL = 1797012600   # 1:10 PM ET Dec 11
# -----------------------------------------------------------------------------

BASE = f"https://www.tablecheck.com/en/shops/{SHOP}"
RESERVE_URL = f"{BASE}/reserve"
JST = dt.timezone(dt.timedelta(hours=9))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.token = None

    def _get(self, url, json_mode=False):
        headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
        if json_mode:
            headers.update({
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": RESERVE_URL,
            })
        req = urllib.request.Request(url, headers=headers)
        with self.opener.open(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def start_session(self):
        """Load the booking page once to get a session cookie + form token."""
        html = self._get(RESERVE_URL)
        m = (re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
             or re.search(r'name="authenticity_token"[^>]*value="([^"]+)"', html))
        if not m:
            raise RuntimeError("Couldn't find the page's form token "
                               "(TableCheck may have changed or blocked the request).")
        self.token = m.group(1)

    def _params(self, extra):
        p = [("authenticity_token", self.token),
             ("reservation[num_people_adult]", str(ADULTS)),
             ("reservation[num_people_child]", ""),
             ("reservation[num_people_baby]", "")]
        p += extra
        p += [("reservation[orders_attributes][0][menu_item_id]", COURSE_ITEM),
              ("reservation[orders_attributes][0][is_group_order]", "true")]
        return urllib.parse.urlencode(p)

    def time_slots(self, date):
        """All bookable start times listed for that date: [(label, epoch), ...]."""
        q = self._params([("reservation[start_date]", date.isoformat())])
        data = json.loads(self._get(f"{BASE}/sheets?{q}", json_mode=True))
        return data.get("slots", [])

    def is_available(self, epoch):
        """The same check the page runs when you pick a time (the popup)."""
        q = self._params([("reservation[start_at_epoch]", str(epoch)),
                          ("reservation[service_category]", COUNTER_CATEGORY)])
        data = json.loads(self._get(f"{BASE}/available?{q}", json_mode=True))
        # A full slot replies {"status":"failure","data":null}. Treat anything
        # else as open, so an unfamiliar "yes" reply still triggers an alert.
        return data.get("status") != "failure", data


def notify(title, msg, ntfy_topic=None):
    print(f"\n🔔 {title}: {msg}\n", flush=True)
    system = platform.system()
    try:
        if system == "Darwin":
            safe = lambda s: s.replace('"', "'")
            subprocess.run(["osascript", "-e",
                            f'display notification "{safe(msg)}" with title "{safe(title)}" sound name "Glass"'],
                           check=False)
            subprocess.run(["say", "Jambo table available"], check=False)
        elif system == "Windows":
            import winsound
            for _ in range(3):
                winsound.Beep(1000, 400)
        else:
            subprocess.run(["notify-send", title, msg], check=False)
    except Exception:
        pass
    print("\a", end="", flush=True)
    if ntfy_topic:
        send_ntfy(ntfy_topic, title, msg)


def send_ntfy(topic, title, msg, priority="urgent", tags="meat_on_bone"):
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
            headers={"Title": title, "Priority": priority,
                     "Tags": tags, "Click": RESERVE_URL})
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        print(f"  (phone alert failed: {e})")


def run_check(client):
    """Return list of (date, label) that are open right now."""
    client.start_session()          # fresh token/cookie each round
    found = []
    dates = DATES[:]
    random.shuffle(dates)              # different order every check
    for d in dates:
        slots = client.time_slots(d)
        time.sleep(random.uniform(1.5, 5.0))
        if not slots:
            print(f"  {day_label(d)}: no times listed")
            continue
        open_here = []
        slots = list(slots)
        random.shuffle(slots)
        for label, epoch in slots:
            ok, raw = client.is_available(epoch)
            if ok:
                open_here.append(label)
                found.append((d, label))
                print(f"  {d:%b %d} {label}: reply {raw}")
            time.sleep(random.uniform(1.5, 5.0))
        status = ", ".join(open_here) if open_here else "full"
        print(f"  {day_label(d)}: {status}")
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ntfy", help="ntfy.sh topic for phone push alerts")
    ap.add_argument("--once", action="store_true", help="check one time and exit")
    ap.add_argument("--no-open", action="store_true",
                    help="don't open the booking page when something is found")
    args = ap.parse_args()
    args.ntfy = args.ntfy or os.environ.get("NTFY_TOPIC") or None
    in_actions = bool(os.environ.get("GITHUB_ACTIONS"))
    deadline = None
    if in_actions:
        args.no_open = True
        # Check every CHECK_EVERY_MIN inside this one run, then exit so the
        # workflow can start the next run itself (GitHub's cron is unreliable).
        deadline = time.time() + int(os.environ.get("LOOP_MINUTES", "330")) * 60

    print(f"Watching Jambo Hanare: {ADULTS} adults · Counter · Course · "
          f"{', '.join(f'{d:%b %-d}' + ('*' if d in DATE_NOTES else '') for d in DATES)}, every {CHECK_EVERY_MIN} min. Ctrl+C to stop.")
    client = Client()
    already_alerted = set()
    errors_in_a_row = 0

    while True:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        print(f"[{stamp}] checking…", flush=True)
        try:
            found = run_check(client)
            if errors_in_a_row >= 3 and args.ntfy:
                send_ntfy(args.ntfy, "Jambo watcher: working again",
                          "Checks are getting through again.", priority="high", tags="white_check_mark")
            errors_in_a_row = 0
            wait_min = CHECK_EVERY_MIN
            new = [f for f in found if f not in already_alerted]
            if new:
                msg = "; ".join(f"{day_label(d)} {t}" for d, t in new)
                notify("Jambo Hanare counter course OPEN", msg, args.ntfy)
                if not args.no_open:
                    webbrowser.open(RESERVE_URL)
                already_alerted.update(new)
            # forget slots that filled back up, so a re-opening alerts again
            already_alerted &= set(found)
            if not found:
                print("  nothing open yet.")
                if time.time() < STATUS_PINGS_UNTIL and args.ntfy:
                    send_ntfy(args.ntfy, "Jambo watcher: still looking",
                              f"Checked {len(DATES)} dates at {dt.datetime.now(JST):%H:%M} Tokyo time - nothing open yet.",
                              priority="high", tags="hourglass")
        except Exception as e:
            errors_in_a_row += 1
            print(f"  check failed: {e}")
            wait_min = BACKOFF_MIN if "429" in str(e) else CHECK_EVERY_MIN
            blocked = "403" in str(e) or "429" in str(e) or "token" in str(e)
            why = ("TableCheck seems to be blocking the watcher"
                   if blocked else "Checks are failing")
            # Alert after 3 failures in a row, then about once an hour while it lasts.
            if errors_in_a_row == 3 or (errors_in_a_row > 3 and errors_in_a_row % 6 == 0):
                if args.ntfy:
                    send_ntfy(args.ntfy, "Jambo watcher: possibly blocked",
                              f"{why}: {str(e)[:150]}. Alerts may not work until this clears.",
                              priority="high", tags="warning")
                if not in_actions:
                    notify("Jambo watcher having trouble",
                           f"3 checks in a row failed: {e}", None)

        if args.once:
            break
        if deadline and time.time() + wait_min * 60 > deadline:
            print("Loop time used up; handing off to the next run.")
            break
        print(f"  next check in about {wait_min} min (±3)", flush=True)
        time.sleep(wait_min * 60 + random.randint(-180, 180))   # ±3 min


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
