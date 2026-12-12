#!/usr/bin/env python3
"""Website monitor for www.leteckezazitky.sk (GitHub Actions, Python stdlib only).

Modes:
  hourly  - 4 pages x 2 rounds, confirmation rerun after 180 s
  deep    - 3 pages x 5 rounds, every /_nuxt/ asset each round
  weekly  - send the weekly summary e-mail (manual test, counters untouched)

State lives in state.json on the orphan branch `state` of this repository.
Workflow logs of a public repository are public: never log addresses or
SMTP exception texts.
"""

import argparse
import collections
import copy
import datetime as dt
import hashlib
import json
import os
import random
import re
import smtplib
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from email.message import EmailMessage
from zoneinfo import ZoneInfo

BASE = "https://www.leteckezazitky.sk"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1")
TZ = ZoneInfo("Europe/Bratislava")
TIMEOUT = 30
ASSET_RE = re.compile(r"/_nuxt/[a-z0-9/]*\.(?:js|css)")
CART_TEXT = "Vložiť do košíka"
PRODUCT_PAGE = "/produkty/letecky-simulator-bratislava"
SIMULATE_DOWN_PAGE = "/lz-monitor-test-404"

HOURLY_PAGES = ["/", PRODUCT_PAGE, "/nakupny-kosik", "/vianocny-darcek"]
HOURLY_ROUNDS = 2
HOURLY_CONFIRM_SLEEP = 180
DEEP_PAGES = ["/", "/nakupny-kosik", "/kategorie/akrobaticke-lety"]
DEEP_ROUNDS = 5
DEEP_RERUN_SLEEP = 120

ASSET_BUDGET = 9 * 60    # per pass: stop requesting new assets after this
PAGE_BUDGET = 9 * 60     # per pass: stop requesting new pages after this
SLOW_SECONDS = 10
SLOW_COUNT = 3

ALERT_REPEAT = dt.timedelta(hours=3)
RECOVERY_MAIL_GAP = dt.timedelta(hours=3)
HOURLY_OK_TO_CLOSE = 2
ACTIVE_FROM_HOUR = 7     # hourly check runs 7:00-23:59 local
DEEP_FROM_HOUR, DEEP_TO_HOUR = 6, 9

CRON_HOURLY = "17 * * * *"
CRON_DEEP = "39 4,5,6,7 * * *"

STATE_BRANCH = "state"
STATE_FILE = "state.json"
MAX_RUN_TIMESTAMPS = 400

TYPE_LABELS = {
    "nedostupny": "web nedostupný",
    "verzie": "web beží vo viacerých verziách / chýbajú súbory",
    "obsah": "chýba obsah alebo tlačidlo košíka",
    "pomaly": "web je pomalý",
}
TYPE_IMPACT = {
    "nedostupny": "Zákazníci sa na web alebo na niektorú jeho stránku nedostanú.",
    "verzie": "Časti zákazníkov sa nemusí spustiť košík alebo krok objednávky.",
    "obsah": "Zákazníci nemusia vidieť obsah stránky alebo nemôžu vložiť produkt do košíka.",
    "pomaly": "Web sa načítava pomaly, časť zákazníkov môže odísť skôr, ako dokončí nákup.",
}


class Aborted(Exception):
    """The run started a check but could not finish it."""


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- HTTP

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _fetch_inner(url, want_body, timeout, out):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    deadline = time.monotonic() + timeout
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            chunks = []
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                if want_body:
                    chunks.append(chunk)
                if time.monotonic() > deadline:
                    return
            out.append((str(resp.status), b"".join(chunks)))
    except urllib.error.HTTPError as e:
        out.append((str(e.code), b""))
    except Exception:
        pass


def fetch(url, want_body=True, timeout=TIMEOUT):
    """Return (code, body, seconds). code is a 3-char string, '000' on
    timeout / connection error. Redirects are not followed. The timeout is a
    hard limit on the whole request (like curl -m), DNS included."""
    start = time.monotonic()
    out = []
    t = threading.Thread(target=_fetch_inner, args=(url, want_body, timeout, out),
                         daemon=True)
    t.start()
    t.join(timeout)
    secs = time.monotonic() - start
    if out and secs <= timeout:
        return out[0][0], out[0][1], secs
    return "000", b"", secs


def internet_ok(fetcher=fetch, sleeper=time.sleep):
    for attempt in range(2):
        code, _, _ = fetcher("https://www.google.com/", want_body=False)
        if code != "000":
            return True
        if attempt == 0:
            sleeper(30)
    return False


def extract_assets(html_bytes):
    text = html_bytes.decode("utf-8", errors="replace")
    return sorted(set(ASSET_RE.findall(text))), text


def fingerprint(files):
    return hashlib.sha1("\n".join(sorted(files)).encode()).hexdigest()[:10]


# ---------------------------------------------------------------- one pass

def run_pass(pages, rounds, cache_param, check_cart, fetcher=fetch,
             clock=time.monotonic):
    """One pass over pages x rounds. Returns raw observations."""
    start = clock()
    obs = {"pages": [], "files": [], "variants": collections.defaultdict(set),
           "html_errors": [], "budget_skipped_files": 0,
           "budget_skipped_pages": 0}
    for r in range(1, rounds + 1):
        for p in pages:
            if clock() - start > PAGE_BUDGET:
                obs["pages"].append((p, "000", 0.0, True))
                obs["budget_skipped_pages"] += 1
                continue
            url = f"{BASE}{p}?{cache_param}={r}{random.randint(0, 32767)}"
            code, body, secs = fetcher(url)
            obs["pages"].append((p, code, secs, False))
            if code != "200":
                continue
            files, text = extract_assets(body)
            if not files:
                obs["html_errors"].append(f"{p} nofiles")
                continue
            obs["variants"][p].add(fingerprint(files))
            if check_cart and p == PRODUCT_PAGE and CART_TEXT not in text:
                obs["html_errors"].append(f"{p} bez-tlacidla-kosik")
            for u in files:
                if clock() - start > ASSET_BUDGET:
                    obs["budget_skipped_files"] += 1
                    continue
                fcode, _, _ = fetcher(f"{BASE}{u}", want_body=False)
                obs["files"].append((fcode, u))
    return obs


def _common_result(obs):
    real_pages = [x for x in obs["pages"] if not x[3]]
    # Pages skipped by the time budget are reported, not counted as down.
    bad_pages = [f"{p} {c}" for p, c, t, skipped in obs["pages"]
                 if c != "200" and not skipped]
    bad_files = collections.Counter(u for c, u in obs["files"] if c != "200")
    res = {
        "pages_checked": len(real_pages),
        "bad_pages": bad_pages,
        "files_checked": len(obs["files"]),
        "budget_skipped_files": obs["budget_skipped_files"],
        "budget_skipped_pages": obs["budget_skipped_pages"],
        "variants_per_page": {p: len(h) for p, h in obs["variants"].items()},
        "html_errors": list(obs["html_errors"]),
    }
    # Assets skipped by the time budget count as failing only when no asset
    # at all could be checked; otherwise they are just reported.
    if obs["budget_skipped_files"] and not obs["files"]:
        bad_files["000 budget (no asset checked)"] = obs["budget_skipped_files"]
    return res, bad_files, real_pages


def classify_hourly(obs):
    res, bad_files, real_pages = _common_result(obs)
    slow = [f"{p} {t:.1f}s" for p, c, t, s in obs["pages"]
            if c == "200" and t > SLOW_SECONDS]
    res["slow_pages"] = slow
    res["failing_files"] = dict(bad_files.most_common(10))
    multi = any(v > 1 for v in res["variants_per_page"].values())
    if res["bad_pages"]:
        problem = "nedostupny"
    elif bad_files or multi:
        problem = "verzie"
    elif res["html_errors"]:
        problem = "obsah"
    elif len(slow) >= SLOW_COUNT:
        problem = "pomaly"
    else:
        problem = ""
    res["problem"] = problem
    res["ok"] = problem == ""
    res["_no_page_loaded"] = not real_pages
    return res


def classify_deep(obs, pages):
    res, bad_files, real_pages = _common_result(obs)
    codes = collections.Counter(c for c, u in obs["files"])
    res["requests"] = len(obs["files"])
    res["status_counts"] = dict(codes)
    res["failing_files"] = dict(bad_files.most_common(20))
    multi = any(v > 1 for v in res["variants_per_page"].values())
    all_fp = all(p in res["variants_per_page"] for p in pages)
    if res["bad_pages"]:
        problem = "nedostupny"
    elif bad_files or multi:
        problem = "verzie"
    elif res["html_errors"] or not all_fp:
        problem = "obsah"
    else:
        problem = ""
    res["problem"] = problem
    res["ok"] = problem == ""
    res["_no_page_loaded"] = not real_pages
    return res


def deep_has_html_errors(obs):
    return (any(c != "200" for p, c, t, s in obs["pages"] if not s)
            or bool(obs["html_errors"]))


def check_hourly(pages, fetcher=fetch, sleeper=time.sleep):
    first = classify_hourly(run_pass(pages, HOURLY_ROUNDS, "h", True, fetcher))
    log("hourly pass 1: " + json.dumps(_public(first), ensure_ascii=False))
    if first["_no_page_loaded"]:
        raise Aborted("budget exceeded before any page loaded")
    if first["ok"]:
        return first
    log(f"problem '{first['problem']}', confirming in {HOURLY_CONFIRM_SLEEP} s")
    sleeper(HOURLY_CONFIRM_SLEEP)
    second = classify_hourly(run_pass(pages, HOURLY_ROUNDS, "h", True, fetcher))
    log("hourly pass 2: " + json.dumps(_public(second), ensure_ascii=False))
    if second["_no_page_loaded"]:
        raise Aborted("budget exceeded before any page loaded")
    return second


def check_deep(pages, fetcher=fetch, sleeper=time.sleep):
    obs = run_pass(pages, DEEP_ROUNDS, "r", False, fetcher)
    res = classify_deep(obs, pages)
    log("deep pass 1: " + json.dumps(_public(res), ensure_ascii=False))
    if res["_no_page_loaded"]:
        raise Aborted("budget exceeded before any page loaded")
    if deep_has_html_errors(obs):
        log(f"html errors, rerunning deep check in {DEEP_RERUN_SLEEP} s")
        sleeper(DEEP_RERUN_SLEEP)
        obs = run_pass(pages, DEEP_ROUNDS, "r", False, fetcher)
        res = classify_deep(obs, pages)
        log("deep pass 2: " + json.dumps(_public(res), ensure_ascii=False))
        if res["_no_page_loaded"]:
            raise Aborted("budget exceeded before any page loaded")
    return res


def _public(res):
    return {k: v for k, v in res.items() if not k.startswith("_")}


# ---------------------------------------------------------------- time

def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def local(t):
    return t.astimezone(TZ)


def fmt_local(t):
    return local(t).strftime("%Y-%m-%d %H:%M")


def monday_of(t):
    lt = local(t)
    return (lt - dt.timedelta(days=lt.weekday())).date()


def hourly_active(now, hourly_until, ignore_hours=False):
    lt = local(now)
    if hourly_until and not ignore_hours:
        try:
            if lt.date() > dt.date.fromisoformat(hourly_until):
                return False
        except ValueError:
            log("HOURLY_UNTIL is not YYYY-MM-DD, ignoring it")
    return ignore_hours or lt.hour >= ACTIVE_FROM_HOUR


def deep_due(now, state):
    lt = local(now)
    return (DEEP_FROM_HOUR <= lt.hour <= DEEP_TO_HOUR
            and state.get("last_deep_date") != lt.date().isoformat())


def heartbeat_due(now, state):
    lt = local(now)
    monday = monday_of(now)
    if lt.date() == monday and lt.hour < 6:
        return False
    last = state.get("last_heartbeat_date")
    return last is None or dt.date.fromisoformat(last) < monday


def resolve_mode(event_schedule, input_mode):
    if event_schedule == CRON_HOURLY:
        return "hourly", True
    if event_schedule == CRON_DEEP:
        return "deep", True
    if event_schedule:
        raise SystemExit(f"unknown schedule '{event_schedule}'")
    return (input_mode or "hourly"), False


# ---------------------------------------------------------------- state

def default_state(now):
    return {
        "open_problem": None,
        "hourly_ok_streak": 0,
        "last_deep_date": None,
        "last_recovery_at": None,
        # First summary one week after the monitor starts.
        "last_heartbeat_date": monday_of(now).isoformat(),
        "week": new_week(now),
    }


def new_week(now):
    return {"week_start": iso(now), "hourly_runs": 0, "deep_runs": 0,
            "problems": 0, "alerts": 0, "aborted_runs": 0,
            "hourly_run_times": []}


class Recorder:
    """Wraps the state dict and records every change as an operation, so the
    same changes can be re-applied to a freshly fetched state after a push
    race."""

    def __init__(self, state):
        self.state = state
        self.ops = []

    def get(self, key, default=None):
        return self.state.get(key, default)

    def set(self, key, value):
        self.ops.append(("set", key, copy.deepcopy(value)))
        apply_op(self.state, ("set", key, value))

    def inc(self, key, n=1):
        self.ops.append(("inc", key, n))
        apply_op(self.state, ("inc", key, n))

    def append_time(self, t):
        self.ops.append(("append_time", None, t))
        apply_op(self.state, ("append_time", None, t))


def apply_op(state, op):
    kind, key, value = op
    if kind == "set":
        state[key] = copy.deepcopy(value)
    elif kind == "inc":
        state.setdefault("week", {})[key] = state.get("week", {}).get(key, 0) + value
    elif kind == "append_time":
        times = state.setdefault("week", {}).setdefault("hourly_run_times", [])
        times.append(value)
        del times[:-MAX_RUN_TIMESTAMPS]


def apply_ops(state, ops):
    for op in ops:
        apply_op(state, op)
    return state


# ---------------------------------------------------------------- decisions

def decide(rec, mode, problem, now):
    """Update state for a completed check and return the mails to send as
    (kind, subject, body, commit_ops) tuples. commit_ops are applied only
    after the mail was sent successfully."""
    mails = []
    op = rec.get("open_problem")
    if problem:
        rec.inc("problems")
        rec.set("hourly_ok_streak", 0)
        same = bool(op and op["type"] == problem["problem"])
        # A problem confirmed by the deep check needs a deep OK to close.
        opener = ("deep" if mode == "deep" else op["mode"]) if same else mode
        if same and now - parse_iso(op["last_alert_at"]) < ALERT_REPEAT:
            log(f"problem '{problem['problem']}' already alerted at "
                f"{op['last_alert_at']}, no e-mail")
            if opener != op["mode"]:
                rec.set("open_problem", dict(op, mode=opener))
            return mails
        first_seen = op["first_seen"] if op else iso(now)
        new_op = {"type": problem["problem"], "mode": opener,
                  "first_seen": first_seen, "last_alert_at": iso(now)}
        subject, body = problem_mail(problem, mode, now)
        mails.append(("problem", subject, body,
                      [("set", "open_problem", new_op), ("inc", "alerts", 1)]))
        return mails

    # OK
    if mode == "hourly":
        rec.set("hourly_ok_streak", rec.get("hourly_ok_streak", 0) + 1)
    if not op:
        return mails
    closes = ((op["mode"] == "hourly" and mode == "hourly"
               and rec.get("hourly_ok_streak", 0) >= HOURLY_OK_TO_CLOSE)
              or (op["mode"] == "deep" and mode == "deep"))
    if not closes:
        return mails
    last_rec = rec.get("last_recovery_at")
    if last_rec and now - parse_iso(last_rec) < RECOVERY_MAIL_GAP:
        log("problem closed, OK e-mail already sent within 3 h, no e-mail")
        rec.set("open_problem", None)
        return mails
    subject, body = recovery_mail(op, mode, now)
    mails.append(("recovery", subject, body,
                  [("set", "open_problem", None),
                   ("set", "last_recovery_at", iso(now)),
                   ("inc", "alerts", 1)]))
    return mails


def problem_mail(res, mode, now):
    t = res["problem"]
    subject = f"[LZ web] PROBLÉM: {TYPE_LABELS[t]} – {fmt_local(now)}"
    lines = [f"Kontrola ({'hodinová' if mode == 'hourly' else 'denná kontrola verzií'}) "
             f"našla problém: {TYPE_LABELS[t]}.", ""]
    if res.get("bad_pages"):
        lines.append("Stránky s chybou (stránka kód): " + ", ".join(res["bad_pages"]))
    if res.get("failing_files"):
        lines.append("Súbory /_nuxt/ s chybou (súbor: počet):")
        lines += [f"  {u}: {n}" for u, n in res["failing_files"].items()]
    multi = {p: n for p, n in res.get("variants_per_page", {}).items() if n > 1}
    if multi:
        lines.append("Viac verzií webu na stránke: "
                     + ", ".join(f"{p} ({n} verzie)" for p, n in multi.items()))
    if res.get("html_errors"):
        lines.append("Chýbajúci obsah: " + ", ".join(res["html_errors"]))
    if res.get("slow_pages"):
        lines.append("Pomalé načítanie (nad 10 s): " + ", ".join(res["slow_pages"]))
    if res.get("budget_skipped_files") or res.get("budget_skipped_pages"):
        lines.append("Pre časový limit nekontrolované: "
                     f"{res.get('budget_skipped_pages', 0)} stránok, "
                     f"{res.get('budget_skipped_files', 0)} súborov.")
    lines += ["", TYPE_IMPACT[t], "Over web v mobile a ak sa to potvrdí, volaj IT.",
              "", json.dumps(_public(res), ensure_ascii=False, indent=1)]
    return subject, "\n".join(lines) + "\n"


def human_duration(delta):
    mins = max(0, int(delta.total_seconds() // 60))
    h, m = divmod(mins, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d} d {h} h {m} min"
    return f"{h} h {m} min" if h else f"{m} min"


def recovery_mail(op, mode, now):
    subject = f"[LZ web] OK – web opäť funguje – {fmt_local(now)}"
    start = parse_iso(op["first_seen"])
    body = (f"Web opäť funguje: problém „{TYPE_LABELS[op['type']]}“ trval približne "
            f"{human_duration(now - start)} (od {fmt_local(start)}, overené "
            f"{'hodinovou kontrolou' if mode == 'hourly' else 'dennou kontrolou verzií'}).\n")
    return subject, body


# ---------------------------------------------------------------- weekly

def _slots(start, end, hour, minute):
    """Local times hh:mm (each day) within [start, end)."""
    n = 0
    d = local(start).date()
    while d <= local(end).date():
        t = dt.datetime(d.year, d.month, d.day, hour, minute, tzinfo=TZ)
        if start <= t < end:
            n += 1
        d += dt.timedelta(days=1)
    return n


def expected_hourly(start, end, hourly_until):
    until = None
    if hourly_until:
        try:
            until = dt.date.fromisoformat(hourly_until)
        except ValueError:
            pass
    n = 0
    d = local(start).date()
    while d <= local(end).date():
        if until is None or d <= until:
            for h in range(ACTIVE_FROM_HOUR, 24):
                t = dt.datetime(d.year, d.month, d.day, h, 17, tzinfo=TZ)
                if start <= t < end:
                    n += 1
        d += dt.timedelta(days=1)
    return n


def night_overlap(a, b):
    """Seconds of [a, b] that fall into the local night 00:00-07:00."""
    total = 0.0
    d = local(a).date()
    while d <= local(b).date():
        n0 = dt.datetime(d.year, d.month, d.day, 0, 0, tzinfo=TZ)
        n1 = dt.datetime(d.year, d.month, d.day, ACTIVE_FROM_HOUR, 0, tzinfo=TZ)
        lo, hi = max(a, n0), min(b, n1)
        if hi > lo:
            total += (hi - lo).total_seconds()
        d += dt.timedelta(days=1)
    return total


def longest_gap(times, start=None, end=None):
    """Longest gap between hourly runs (and from the period start / to the
    period end), night 00:00-07:00 local not counted."""
    ts = sorted(parse_iso(t) for t in times)
    if ts:
        ts = ([start] if start and start < ts[0] else []) + ts + \
             ([end] if end and end > ts[-1] else [])
    best = dt.timedelta(0)
    for a, b in zip(ts, ts[1:]):
        g = (b - a) - dt.timedelta(seconds=night_overlap(a, b))
        best = max(best, g)
    return best


def weekly_mail(state, now, hourly_until, repo_url):
    w = state.get("week") or new_week(now)
    start = parse_iso(w["week_start"])
    exp_h = expected_hourly(start, now, hourly_until)
    exp_d = _slots(start, now, 6, 39)
    gap = longest_gap(w.get("hourly_run_times", []), start, now)
    subject = f"[LZ web monitor] týždenný súhrn – {local(now).date().isoformat()}"
    open_p = state.get("open_problem")
    body = "\n".join([
        f"Obdobie: {fmt_local(start)} – {fmt_local(now)}",
        f"Hodinové kontroly: {w.get('hourly_runs', 0)} z očakávaných {exp_h}",
        f"Denné kontroly verzií: {w.get('deep_runs', 0)} z očakávaných {exp_d}",
        f"Zistené problémy (potvrdené behy): {w.get('problems', 0)}",
        f"Odoslané upozornenia (problém + OK): {w.get('alerts', 0)}",
        f"Prerušené behy: {w.get('aborted_runs', 0)}",
        f"Najdlhšia medzera medzi hodinovými kontrolami (7:00–23:59): "
        f"{human_duration(gap) if w.get('hourly_run_times') else '–'}",
        "Otvorený problém: " + (f"{TYPE_LABELS[open_p['type']]} od "
                                f"{fmt_local(parse_iso(open_p['first_seen']))}"
                                if open_p else "žiadny"),
        "",
        f"Behy: {repo_url}/actions",
    ]) + "\n"
    return subject, body


# ---------------------------------------------------------------- git state

def _git(*args, check=True, input_=None):
    return subprocess.run(["git", *args], check=check, capture_output=True,
                          text=True, input=input_)


BOT_ENV = {
    "GIT_AUTHOR_NAME": "github-actions[bot]",
    "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "github-actions[bot]",
    "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
}


def load_state(now):
    """Return (state, parent_commit or None)."""
    r = _git("fetch", "--quiet", "--depth=1", "origin",
             f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}",
             check=False)
    if r.returncode != 0:
        if "couldn't find remote ref" in (r.stderr or ""):
            log("no state branch yet, starting with a fresh state")
            return default_state(now), None
        raise RuntimeError("git fetch of state branch failed")
    parent = _git("rev-parse", f"refs/remotes/origin/{STATE_BRANCH}").stdout.strip()
    raw = _git("show", f"{parent}:{STATE_FILE}").stdout
    return json.loads(raw), parent


def save_state(state, parent, message):
    blob = _git("hash-object", "-w", "--stdin",
                input_=json.dumps(state, ensure_ascii=False, indent=1) + "\n").stdout.strip()
    tree = _git("mktree", input_=f"100644 blob {blob}\t{STATE_FILE}\n").stdout.strip()
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    env = dict(os.environ, **BOT_ENV)
    commit = subprocess.run(["git", *args], check=True, capture_output=True,
                            text=True, env=env).stdout.strip()
    r = _git("push", "--quiet", "origin", f"{commit}:refs/heads/{STATE_BRANCH}",
             check=False)
    return r.returncode == 0


def persist(state, parent, ops, message, now):
    if save_state(state, parent, message):
        log("state saved")
        return
    log("state push rejected, re-fetching and re-applying once")
    fresh, parent2 = load_state(now)
    apply_ops(fresh, ops)
    if not save_state(fresh, parent2, message):
        raise RuntimeError("state push failed twice")
    log("state saved after retry")


# ---------------------------------------------------------------- mail

def send_mail(subject, body, cfg, dry_run, sleeper=time.sleep):
    if dry_run:
        log(f"[dry-run] would send: {subject}\n{body}")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["user"]
    msg["To"] = cfg["to"]
    msg.set_content(body, charset="utf-8")
    for attempt in range(2):
        try:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=30) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(cfg["user"], cfg["password"])
                s.send_message(msg)
            log(f"e-mail sent: {subject}")
            return
        except Exception as e:  # never log the exception text
            log(f"SMTP send failed ({type(e).__name__})")
            if attempt == 0:
                sleeper(30)
    raise RuntimeError("SMTP send failed twice")


def smtp_config():
    cfg = {
        "host": os.environ.get("SMTP_HOST") or "smtp.gmail.com",
        "port": int(os.environ.get("SMTP_PORT") or 587),
        "user": os.environ.get("SMTP_USER", ""),
        "password": os.environ.get("SMTP_PASS", ""),
        "to": os.environ.get("ALERT_TO", ""),
    }
    missing = [k for k, v in (("ALERT_TO", cfg["to"]), ("SMTP_USER", cfg["user"]),
                              ("SMTP_PASS", cfg["password"])) if not v]
    if missing:
        raise RuntimeError("missing secrets: " + ", ".join(missing))
    return cfg


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["hourly", "deep", "weekly"])
    ap.add_argument("--schedule", default=os.environ.get("EVENT_SCHEDULE", ""))
    ap.add_argument("--simulate", choices=["none", "down"], default="none")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ignore-hours", action="store_true")
    a = ap.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    mode, scheduled = resolve_mode(a.schedule, a.mode)
    hourly_until = os.environ.get("HOURLY_UNTIL", "").strip()
    repo_url = os.environ.get("REPO_URL", "")
    log(f"mode={mode} scheduled={scheduled} dry_run={a.dry_run} "
        f"simulate={a.simulate} local={fmt_local(now)}")

    if a.dry_run:
        try:
            state, parent = load_state(now)
        except Exception:
            state, parent = default_state(now), None
    else:
        state, parent = load_state(now)
    rec = Recorder(state)

    if mode == "weekly":  # manual test: same mail, counters untouched
        subject, body = weekly_mail(state, now, hourly_until, repo_url)
        send_mail(subject, body, None if a.dry_run else smtp_config(), a.dry_run)
        return 0

    hb = scheduled and heartbeat_due(now, state)
    if mode == "hourly":
        # HOURLY_UNTIL limits scheduled runs only; manual tests always work.
        run_check = hourly_active(now, hourly_until if scheduled else "",
                                  a.ignore_hours)
    else:
        run_check = (not scheduled) or deep_due(now, state)
    if not run_check and not hb:
        log("outside the active window, nothing to do")
        return 0

    cfg = None if a.dry_run else smtp_config()
    pending_ops = []   # ops of mails already sent
    exit_code = 0

    if hb:
        subject, body = weekly_mail(state, now, hourly_until, repo_url)
        try:
            send_mail(subject, body, cfg, a.dry_run)
        except RuntimeError:
            exit_code = 1
            log("weekly summary not sent, will retry on the next run")
        else:
            rec.set("last_heartbeat_date", local(now).date().isoformat())
            rec.set("week", new_week(now))

    if run_check:
        pages = (HOURLY_PAGES if mode == "hourly" else DEEP_PAGES)[:]
        if a.simulate == "down":
            pages.append(SIMULATE_DOWN_PAGE)
        try:
            res = check_hourly(pages) if mode == "hourly" else check_deep(pages)
            if not res["ok"] and not internet_ok():
                raise Aborted("runner has no internet")
        except Exception as e:  # Aborted, or a crash inside the check
            log(f"run aborted: {e}" if isinstance(e, Aborted)
                else f"run aborted, check crashed ({type(e).__name__} at "
                f"line {traceback.extract_tb(e.__traceback__)[-1].lineno})")
            if scheduled:
                rec.inc("aborted_runs")
            exit_code = 1
        else:
            log("result: " + json.dumps(_public(res), ensure_ascii=False))
            if scheduled and mode == "hourly":
                rec.inc("hourly_runs")
                rec.append_time(iso(now))
            mail_failed = False
            for kind, subject, body, commit_ops in decide(
                    rec, mode, None if res["ok"] else res, now):
                try:
                    send_mail(subject, body, cfg, a.dry_run)
                except RuntimeError:
                    exit_code = 1
                    mail_failed = True
                    log(f"{kind} e-mail not sent, not recording it as sent")
                    continue
                for op in commit_ops:
                    rec.ops.append(op)
                    apply_op(state, op)
            # Only a scheduled deep check that completed (and whose mails went
            # out) marks the day as done; otherwise the later fires retry.
            if mode == "deep" and scheduled and not mail_failed:
                rec.inc("deep_runs")
                rec.set("last_deep_date", local(now).date().isoformat())

    if a.dry_run:
        log("[dry-run] state not written:\n"
            + json.dumps(state, ensure_ascii=False, indent=1))
        return exit_code
    if rec.ops:
        persist(state, parent, rec.ops, f"state: {mode} {iso(now)}", now)
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        # Never print foreign exception texts: they could contain SMTP server
        # replies. RuntimeErrors are raised by this script with safe texts.
        log(f"run failed ({type(e).__name__}"
            + (f": {e})" if type(e) is RuntimeError else ")"))
        tb = traceback.extract_tb(e.__traceback__)
        if tb:
            log(f"at {tb[-1].name}:{tb[-1].lineno}")
        sys.exit(1)
