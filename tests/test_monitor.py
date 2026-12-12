"""Unit tests without network: python3 -m unittest discover -s tests"""

import collections
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import monitor as m  # noqa: E402

UTC = dt.timezone.utc


def T(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)


def page_html(files, cart=True):
    body = "".join(f'<script src="{f}"></script>' for f in files)
    return (body + (m.CART_TEXT if cart else "")).encode()


class FakeSite:
    """pages: path -> (code, files, cart, seconds); files: path -> code"""

    def __init__(self, pages, file_codes=None, variants=None):
        self.pages = pages
        self.file_codes = file_codes or {}
        self.variants = variants or {}
        self.calls = collections.Counter()

    def __call__(self, url, want_body=True, timeout=30):
        path = url[len(m.BASE):].split("?")[0]
        self.calls[path] += 1
        if path.startswith("/_nuxt/"):
            return self.file_codes.get(path, "200"), b"", 0.1
        code, files, cart, secs = self.pages.get(path, ("404", [], False, 0.1))
        if path in self.variants:  # alternate file sets between requests
            files = self.variants[path][self.calls[path] % len(self.variants[path])]
        return code, page_html(files, cart) if code == "200" else b"", secs


FILES = ["/_nuxt/app.js", "/_nuxt/entry.css"]


def healthy(pages):
    return {p: ("200", FILES, True, 0.5) for p in pages}


def no_sleep(_):
    pass


class ClassifierTests(unittest.TestCase):
    def hourly(self, site):
        return m.classify_hourly(m.run_pass(m.HOURLY_PAGES, 2, "h", True, site))

    def deep(self, site):
        return m.classify_deep(m.run_pass(m.DEEP_PAGES, 5, "r", False, site), m.DEEP_PAGES)

    def test_hourly_ok(self):
        r = self.hourly(FakeSite(healthy(m.HOURLY_PAGES)))
        self.assertTrue(r["ok"])
        self.assertEqual(r["pages_checked"], 8)
        self.assertEqual(r["files_checked"], 16)

    def test_hourly_types_and_precedence(self):
        base = healthy(m.HOURLY_PAGES)
        # nedostupny beats everything
        p = dict(base); p["/nakupny-kosik"] = ("500", [], False, 0.1)
        p["/"] = ("200", [], True, 12)
        r = self.hourly(FakeSite(p, {"/_nuxt/app.js": "404"}))
        self.assertEqual(r["problem"], "nedostupny")
        # redirect is a non-200 page
        p = dict(base); p["/vianocny-darcek"] = ("301", [], False, 0.1)
        self.assertEqual(self.hourly(FakeSite(p))["problem"], "nedostupny")
        # verzie (failing file) beats obsah and pomaly
        p = dict(base); p["/"] = ("200", [], True, 0.5)
        p[m.PRODUCT_PAGE] = ("200", FILES, True, 11)
        r = self.hourly(FakeSite(p, {"/_nuxt/app.js": "404"}))
        self.assertEqual(r["problem"], "verzie")
        # verzie by multiple fingerprints
        r = self.hourly(FakeSite(base, variants={"/": [FILES, ["/_nuxt/other.js"]]}))
        self.assertEqual(r["problem"], "verzie")
        self.assertEqual(r["variants_per_page"]["/"], 2)
        # obsah: no files, or no cart button
        p = dict(base); p["/"] = ("200", [], True, 0.5)
        self.assertEqual(self.hourly(FakeSite(p))["problem"], "obsah")
        p = dict(base); p[m.PRODUCT_PAGE] = ("200", FILES, False, 0.5)
        r = self.hourly(FakeSite(p))
        self.assertEqual(r["problem"], "obsah")
        self.assertIn(f"{m.PRODUCT_PAGE} bez-tlacidla-kosik", r["html_errors"])
        # obsah beats pomaly
        p = {k: ("200", FILES, True, 11) for k in m.HOURLY_PAGES}
        p["/"] = ("200", [], True, 11)
        self.assertEqual(self.hourly(FakeSite(p))["problem"], "obsah")
        # pomaly needs 3 slow loads
        p = dict(base); p["/"] = ("200", FILES, True, 10.5)
        self.assertTrue(self.hourly(FakeSite(p))["ok"])  # 2 slow loads
        p[m.PRODUCT_PAGE] = ("200", FILES, True, 10.5)
        self.assertEqual(self.hourly(FakeSite(p))["problem"], "pomaly")

    def test_timeout_is_000(self):
        p = healthy(m.HOURLY_PAGES); p["/"] = ("000", [], False, 30)
        r = self.hourly(FakeSite(p))
        self.assertIn("/ 000", r["bad_pages"])

    def test_deep_types(self):
        base = healthy(m.DEEP_PAGES)
        self.assertTrue(self.deep(FakeSite(base))["ok"])
        p = dict(base); p["/"] = ("503", [], False, 0.1)
        self.assertEqual(self.deep(FakeSite(p, {"/_nuxt/app.js": "404"}))["problem"], "nedostupny")
        self.assertEqual(self.deep(FakeSite(base, {"/_nuxt/app.js": "404"}))["problem"], "verzie")
        r = self.deep(FakeSite(base, variants={"/nakupny-kosik": [FILES, FILES[:1]]}))
        self.assertEqual(r["problem"], "verzie")
        p = dict(base); p["/"] = ("200", [], True, 0.5)
        self.assertEqual(self.deep(FakeSite(p))["problem"], "obsah")
        # deep check does not care about the cart button nor slowness
        p = {k: ("200", FILES, False, 20) for k in m.DEEP_PAGES}
        self.assertTrue(self.deep(FakeSite(p))["ok"])

    def test_deep_rerun_only_on_html_errors(self):
        site = FakeSite(healthy(m.DEEP_PAGES), {"/_nuxt/app.js": "404"})
        slept = []
        r = m.check_deep(m.DEEP_PAGES, site, slept.append)
        self.assertEqual(r["problem"], "verzie")
        self.assertEqual(slept, [])

        class Flaky(FakeSite):
            n = 0

            def __call__(self, url, want_body=True, timeout=30):
                if "/_nuxt/" not in url:
                    Flaky.n += 1
                    if Flaky.n <= 15 and "/nakupny-kosik" in url:
                        return "502", b"", 0.1
                return super().__call__(url, want_body, timeout)
        r = m.check_deep(m.DEEP_PAGES, Flaky(healthy(m.DEEP_PAGES)), slept.append)
        self.assertEqual(slept, [120])
        self.assertTrue(r["ok"])  # only the rerun is classified

    def test_hourly_confirmation(self):
        class Once(FakeSite):
            n = 0

            def __call__(self, url, want_body=True, timeout=30):
                if "/_nuxt/" not in url:
                    Once.n += 1
                    if Once.n <= 8:
                        return "500", b"", 0.1
                return super().__call__(url, want_body, timeout)
        slept = []
        r = m.check_hourly(m.HOURLY_PAGES, Once(healthy(m.HOURLY_PAGES)), slept.append)
        self.assertEqual(slept, [180])
        self.assertTrue(r["ok"])

    def test_budget(self):
        t = [0.0]

        def clock():
            return t[0]

        class Slow(FakeSite):
            def __call__(self, url, want_body=True, timeout=30):
                t[0] += 130
                return super().__call__(url, want_body, timeout)
        obs = m.run_pass(m.HOURLY_PAGES, 2, "h", True, Slow(healthy(m.HOURLY_PAGES)), clock)
        r = m.classify_hourly(obs)
        self.assertGreater(r["budget_skipped_files"], 0)
        self.assertGreater(r["files_checked"], 0)
        self.assertNotIn("000 budget (no asset checked)", r["failing_files"])
        # no asset at all checked -> failing
        obs = {"pages": [("/", "200", 1, False)], "files": [],
               "variants": {"/": {"x"}}, "html_errors": [],
               "budget_skipped_files": 5, "budget_skipped_pages": 0}
        r = m.classify_hourly(obs)
        self.assertEqual(r["problem"], "verzie")

    def test_budget_skipped_pages_not_down(self):
        obs = {"pages": [("/", "200", 1, False), ("/x", "000", 0, True)],
               "files": [("200", "/_nuxt/a.js")], "variants": {"/": {"x"}},
               "html_errors": [], "budget_skipped_files": 0, "budget_skipped_pages": 1}
        r = m.classify_hourly(obs)
        self.assertTrue(r["ok"])
        self.assertEqual(r["budget_skipped_pages"], 1)

    def test_fetch_hard_timeout(self):
        import threading
        orig = m._fetch_inner
        m._fetch_inner = lambda *a: threading.Event().wait(5)
        try:
            code, body, secs = m.fetch("https://example.invalid/", timeout=0.2)
        finally:
            m._fetch_inner = orig
        self.assertEqual(code, "000")
        self.assertLess(secs, 1)

    def test_aborted_when_no_page_loaded(self):
        obs = {"pages": [("/", "000", 0, True)], "files": [], "variants": {},
               "html_errors": [], "budget_skipped_files": 0, "budget_skipped_pages": 1}
        self.assertTrue(m.classify_hourly(obs)["_no_page_loaded"])

    def test_internet_check(self):
        calls = []

        def down(url, want_body=True, timeout=30):
            calls.append(url)
            return "000", b"", 30
        slept = []
        self.assertFalse(m.internet_ok(down, slept.append))
        self.assertEqual((len(calls), slept), (2, [30]))
        self.assertTrue(m.internet_ok(lambda *a, **k: ("200", b"", 0.1), no_sleep))


def problem(t):
    return {"problem": t, "ok": False, "bad_pages": [], "failing_files": {},
            "variants_per_page": {}, "html_errors": [], "slow_pages": []}


def run(state, mode, prob, now):
    """decide() + pretend every mail was sent."""
    rec = m.Recorder(state)
    mails = m.decide(rec, mode, prob, now)
    for kind, s, b, ops in mails:
        for op in ops:
            m.apply_op(state, op)
    return [k for k, *_ in mails]


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.s = m.default_state(T("2026-12-14 08:00"))

    def test_dedupe_within_3h_and_repeat_after(self):
        self.assertEqual(run(self.s, "hourly", problem("verzie"), T("2026-12-14 08:17")), ["problem"])
        self.assertEqual(run(self.s, "hourly", problem("verzie"), T("2026-12-14 09:17")), [])
        self.assertEqual(run(self.s, "deep", problem("verzie"), T("2026-12-14 10:00")), [])
        self.assertEqual(run(self.s, "hourly", problem("verzie"), T("2026-12-14 11:17")), ["problem"])
        self.assertEqual(self.s["open_problem"]["first_seen"], "2026-12-14T08:17:00Z")
        self.assertEqual(self.s["week"]["problems"], 4)
        self.assertEqual(self.s["week"]["alerts"], 2)

    def test_type_change_alerts(self):
        run(self.s, "hourly", problem("verzie"), T("2026-12-14 08:17"))
        self.assertEqual(run(self.s, "hourly", problem("nedostupny"), T("2026-12-14 09:17")), ["problem"])
        self.assertEqual(self.s["open_problem"]["type"], "nedostupny")

    def test_hourly_problem_needs_two_ok(self):
        run(self.s, "hourly", problem("pomaly"), T("2026-12-14 08:17"))
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 09:17")), [])
        self.assertIsNotNone(self.s["open_problem"])
        # a problem in between resets the streak
        run(self.s, "hourly", problem("pomaly"), T("2026-12-14 10:17"))
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 11:17")), [])
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 12:17")), ["recovery"])
        self.assertIsNone(self.s["open_problem"])
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 13:17")), [])

    def test_deep_problem_not_closed_by_hourly(self):
        run(self.s, "deep", problem("verzie"), T("2026-12-14 05:39"))
        for h in range(6, 12):
            self.assertEqual(run(self.s, "hourly", None, T(f"2026-12-14 {h:02d}:17")), [])
        self.assertEqual(self.s["open_problem"]["mode"], "deep")
        self.assertEqual(run(self.s, "deep", None, T("2026-12-15 05:39")), ["recovery"])
        self.assertIsNone(self.s["open_problem"])

    def test_hourly_problem_not_closed_by_deep(self):
        run(self.s, "hourly", problem("nedostupny"), T("2026-12-14 04:17"))
        self.assertEqual(run(self.s, "deep", None, T("2026-12-14 05:39")), [])
        self.assertIsNotNone(self.s["open_problem"])

    def test_recovery_mail_limit(self):
        run(self.s, "hourly", problem("pomaly"), T("2026-12-14 08:17"))
        run(self.s, "hourly", None, T("2026-12-14 09:17"))
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 10:17")), ["recovery"])
        # new problem within 3 h is alerted normally, OK mail suppressed
        self.assertEqual(run(self.s, "hourly", problem("obsah"), T("2026-12-14 11:17")), ["problem"])
        run(self.s, "hourly", None, T("2026-12-14 11:47"))
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 12:17")), [])
        self.assertIsNone(self.s["open_problem"])

    def test_deep_confirmation_resets_streak_and_takes_over(self):
        run(self.s, "hourly", problem("verzie"), T("2026-12-14 04:17"))
        run(self.s, "hourly", None, T("2026-12-14 05:17"))            # streak 1
        self.assertEqual(run(self.s, "deep", problem("verzie"), T("2026-12-14 05:39")), [])
        self.assertEqual(self.s["hourly_ok_streak"], 0)
        self.assertEqual(self.s["open_problem"]["mode"], "deep")
        run(self.s, "hourly", None, T("2026-12-14 06:17"))
        self.assertEqual(run(self.s, "hourly", None, T("2026-12-14 07:17")), [])
        self.assertIsNotNone(self.s["open_problem"])

    def test_ops_reapply_no_double_count(self):
        rec = m.Recorder(self.s)
        rec.set("week", m.new_week(T("2026-12-14 05:39")))
        rec.inc("hourly_runs")
        rec.append_time("2026-12-14T05:39:00Z")
        fresh = m.default_state(T("2026-12-07 05:39"))
        m.apply_ops(fresh, rec.ops)
        self.assertEqual(fresh["week"]["hourly_runs"], 1)
        self.assertEqual(fresh["week"]["hourly_run_times"], ["2026-12-14T05:39:00Z"])

    def test_unsent_mail_not_recorded(self):
        rec = m.Recorder(self.s)
        mails = m.decide(rec, "hourly", problem("verzie"), T("2026-12-14 08:17"))
        self.assertEqual(len(mails), 1)
        # mail failed -> commit_ops not applied
        self.assertIsNone(self.s["open_problem"])
        self.assertEqual(self.s["week"]["alerts"], 0)
        self.assertEqual(run(self.s, "hourly", problem("verzie"), T("2026-12-14 09:17")), ["problem"])

    def test_ops_reapply(self):
        rec = m.Recorder(self.s)
        rec.inc("hourly_runs"); rec.set("last_deep_date", "2026-12-14")
        rec.append_time("2026-12-14T08:17:00Z")
        fresh = m.default_state(T("2026-12-14 08:00"))
        fresh["week"]["hourly_runs"] = 5
        m.apply_ops(fresh, rec.ops)
        self.assertEqual(fresh["week"]["hourly_runs"], 6)
        self.assertEqual(fresh["last_deep_date"], "2026-12-14")
        self.assertEqual(fresh["week"]["hourly_run_times"], ["2026-12-14T08:17:00Z"])


class ScheduleTests(unittest.TestCase):
    def test_mode_by_cron(self):
        self.assertEqual(m.resolve_mode("17 * * * *", None), ("hourly", True))
        self.assertEqual(m.resolve_mode("39 4,5,6,7 * * *", "hourly"), ("deep", True))
        self.assertEqual(m.resolve_mode("", "weekly"), ("weekly", False))
        self.assertEqual(m.resolve_mode("", None), ("hourly", False))
        with self.assertRaises(SystemExit):
            m.resolve_mode("0 0 * * *", None)

    def test_dst_hourly(self):
        # winter: UTC+1
        self.assertFalse(m.hourly_active(T("2026-01-15 05:17"), ""))   # 06:17
        self.assertTrue(m.hourly_active(T("2026-01-15 06:17"), ""))    # 07:17
        self.assertTrue(m.hourly_active(T("2026-01-15 22:17"), ""))    # 23:17
        self.assertFalse(m.hourly_active(T("2026-01-15 23:17"), ""))   # 00:17
        # summer: UTC+2
        self.assertFalse(m.hourly_active(T("2026-07-15 04:17"), ""))   # 06:17
        self.assertTrue(m.hourly_active(T("2026-07-15 05:17"), ""))    # 07:17
        self.assertTrue(m.hourly_active(T("2026-07-15 21:17"), ""))    # 23:17
        self.assertFalse(m.hourly_active(T("2026-07-15 22:17"), ""))   # 00:17
        self.assertTrue(m.hourly_active(T("2026-01-15 02:17"), "", ignore_hours=True))

    def test_hourly_until(self):
        self.assertTrue(m.hourly_active(T("2026-12-27 10:17"), "2026-12-27"))
        self.assertFalse(m.hourly_active(T("2026-12-28 10:17"), "2026-12-27"))
        # manual tests with ignore_hours are not limited by HOURLY_UNTIL
        self.assertTrue(m.hourly_active(T("2026-12-28 10:17"), "2026-12-27", ignore_hours=True))

    def test_dst_deep(self):
        s = {"last_deep_date": None}
        # winter: fires 05:39, 06:39, 07:39, 08:39 local
        self.assertFalse(m.deep_due(T("2026-01-15 04:39"), s))
        self.assertTrue(m.deep_due(T("2026-01-15 05:39"), s))
        self.assertTrue(m.deep_due(T("2026-01-15 07:39"), s))   # retry 8:39
        # summer: fires 06:39, 07:39, 08:39, 09:39 local
        self.assertTrue(m.deep_due(T("2026-07-15 04:39"), s))
        self.assertTrue(m.deep_due(T("2026-07-15 07:39"), s))   # retry 9:39
        # already done today
        self.assertFalse(m.deep_due(T("2026-01-15 06:39"), {"last_deep_date": "2026-01-15"}))
        self.assertTrue(m.deep_due(T("2026-01-16 05:39"), {"last_deep_date": "2026-01-15"}))

    def test_heartbeat(self):
        s = {"last_heartbeat_date": "2026-12-07"}
        # Monday 14. 12. before 6:00 local -> not yet
        self.assertFalse(m.heartbeat_due(T("2026-12-14 04:17"), s))
        self.assertTrue(m.heartbeat_due(T("2026-12-14 05:39"), s))   # 6:39 local
        # Monday dropped entirely -> Tuesday catches up
        self.assertTrue(m.heartbeat_due(T("2026-12-15 10:17"), s))
        # already sent this week
        self.assertFalse(m.heartbeat_due(T("2026-12-16 10:17"), {"last_heartbeat_date": "2026-12-14"}))
        # fresh state: first summary one week later
        fresh = m.default_state(T("2026-12-12 17:00"))
        self.assertFalse(m.heartbeat_due(T("2026-12-13 10:00"), fresh))
        self.assertTrue(m.heartbeat_due(T("2026-12-14 06:17"), fresh))

    def test_weekly_numbers(self):
        start, end = T("2026-12-07 05:39"), T("2026-12-14 05:39")   # Mon 6:39 -> Mon 6:39
        self.assertEqual(m.expected_hourly(start, end, ""), 17 * 7)
        self.assertEqual(m.expected_hourly(start, end, "2026-12-09"), 17 * 3)
        self.assertEqual(m._slots(start, end, 6, 39), 7)
        # night gap is not counted: 23:17 -> 7:17 = 1 h
        self.assertEqual(m.longest_gap(["2026-12-07T22:17:00Z", "2026-12-08T06:17:00Z"]),
                         dt.timedelta(hours=1))
        self.assertEqual(m.longest_gap(["2026-12-08T08:17:00Z", "2026-12-08T11:17:00Z"]),
                         dt.timedelta(hours=3))
        # runs stopping mid-week show up as a gap to the period end
        self.assertEqual(m.longest_gap(["2026-12-08T08:17:00Z"], T("2026-12-08 07:17"),
                                       T("2026-12-08 12:17")), dt.timedelta(hours=4))
        s = m.default_state(start)
        subj, body = m.weekly_mail(s, end, "", "https://example.invalid/repo")
        self.assertIn("týždenný súhrn – 2026-12-14", subj)
        self.assertIn("z očakávaných 119", body)


class MailTests(unittest.TestCase):
    def test_subjects(self):
        now = T("2026-12-14 08:17")
        s, b = m.problem_mail(problem("verzie"), "hourly", now)
        self.assertEqual(s, "[LZ web] PROBLÉM: web beží vo viacerých verziách / chýbajú súbory – 2026-12-14 09:17")
        self.assertIn("Časti zákazníkov sa nemusí spustiť košík", b)
        self.assertIn("Over web v mobile a ak sa to potvrdí, volaj IT.", b)
        op = {"type": "nedostupny", "mode": "hourly", "first_seen": "2026-12-14T06:00:00Z",
              "last_alert_at": "2026-12-14T06:00:00Z"}
        s, b = m.recovery_mail(op, "hourly", now)
        self.assertEqual(s, "[LZ web] OK – web opäť funguje – 2026-12-14 09:17")
        self.assertIn("2 h 17 min", b)

    def test_smtp_failure_logs_only_class(self):
        import io
        import contextlib
        import smtplib

        class Boom(smtplib.SMTP):
            def __init__(self, *a, **k):
                raise smtplib.SMTPAuthenticationError(535, b"secret@example.com bad")
        orig = m.smtplib.SMTP
        m.smtplib.SMTP = Boom
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), self.assertRaises(RuntimeError):
                m.send_mail("s", "b", {"host": "h", "port": 587, "user": "u",
                                       "password": "p", "to": "t"}, False, no_sleep)
        finally:
            m.smtplib.SMTP = orig
        self.assertNotIn("secret@example.com", out.getvalue())
        self.assertEqual(out.getvalue().count("SMTP send failed (SMTPAuthenticationError)"), 2)


if __name__ == "__main__":
    unittest.main()
