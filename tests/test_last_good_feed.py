"""A source that fails must never blank the page: the last good copy stays up, labeled as old.

Runs `floorwatch.py --once` the way the workflow does (a new Engine each time, sharing a folder),
against a fake internet. No network use: python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import floorwatch as fw  # noqa: E402

MENU = fw.SENATE_MENU_URL.format(c=119, s=2)
HOUSE_NOTE = "showing House data from Tue, Nov 17, 2:00 PM ET"
SENATE_NOTE = "showing Senate data from Tue, Nov 17, 2:00 PM ET"


def house_url(day):
    return fw.HOUSE_FLOOR_URL.format(ymd=day.replace("-", ""))


def house_xml(day, *texts):
    ymd = day.replace("-", "")
    acts = "".join(f'<floor_action unique-id="{i}"><action_time for-search="{ymd}T{10 + i}:00:00"/>'
                   f"<action_description>{t}</action_description></floor_action>" for i, t in enumerate(texts))
    return f"<legislative_activity>{acts}</legislative_activity>".encode()


def menu_xml(*votes):
    rows = "".join(f"<vote><vote_number>{n:05d}</vote_number><vote_date>{day}</vote_date><issue>{issue}</issue>"
                   "<question>On Passage of the Bill</question><result>Passed</result>"
                   "<vote_tally><yeas>60</yeas><nays>40</nays></vote_tally><title>A bill</title></vote>"
                   for n, day, issue in votes)
    return f"<vote_summary><congress_year>2026</congress_year><votes>{rows}</votes></vote_summary>".encode()


def hearings_xml(day="2026-11-19", committee="Finance", time="10:00 AM", matter="Hearings on taxes"):
    return (f"<css_meetings_scheduled><meeting><committee>{committee}</committee><date_iso_8601>{day}</date_iso_8601>"
            f"<time>{time}</time><matter>{matter}</matter></meeting></css_meetings_scheduled>").encode()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.web = {   # url -> bytes, or an exception to raise; anything else is a 404
            house_url("2026-11-17"): house_xml("2026-11-17", "The House convened, starting a new legislative day.",
                                               "DEBATE - The House proceeded with debate on H.R. 1234."),
            MENU: menu_xml((7, "17-Nov", "S. 99"), (6, "10-Nov", "S. 88")),
            fw.HEARINGS_URL: hearings_xml(),
        }
        self.down = set()   # hosts that don't answer at all
        self.asked = []
        self.at("2026-11-17T14:00")
        for target, new in (("now_et", lambda: self.now), ("urllib.request.urlopen", self.urlopen)):
            p = mock.patch.object(fw, target, new) if target == "now_et" else mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)

    def at(self, when):
        self.now = dt.datetime.fromisoformat(when).replace(tzinfo=fw.EASTERN)

    def urlopen(self, req, timeout=None):
        url = req.full_url
        self.asked.append(url)
        if urlsplit(url).netloc in self.down:
            raise urllib.error.URLError("timed out")
        got = self.web.get(url)
        if got is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if isinstance(got, Exception):
            raise got
        return io.BytesIO(got)

    def run_once(self, *broken, age_cache=True):
        """One workflow refresh. `broken` names Engine methods that raise."""
        times = self.out / "state" / "cache" / "_fetched.json"
        if age_cache and times.exists():   # pretend the last run was days ago
            times.write_text(json.dumps({k: 0 for k in json.loads(times.read_text())}))
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            for name in broken:
                stack.enter_context(mock.patch.object(fw.Engine, name, side_effect=RuntimeError("boom")))
            self.assertEqual(fw.main(["--once", "--data", str(self.out / "state"), "--out", str(self.out)]), 0)
        feed = json.loads((self.out / "feed.json").read_text())
        for url, why in feed["status"]["errors"]:   # what the page's note is built from
            self.assertTrue(urlsplit(url).netloc, url)
            self.assertTrue(why)
        return feed

    def bill_files(self):
        return {p.stem for p in (self.out / "bills").glob("*.json")}

    def senate_votes(self, feed):
        return [v["id"] for v in feed["votes"] if v["chamber"] == "senate"]

    def good_run(self):
        feed = self.run_once()
        self.assertEqual((len(feed["house"]), len(feed["senate"]), len(feed["committees"])), (2, 1, 1))
        self.assertEqual(len(self.senate_votes(feed)), 2)
        self.assertEqual(feed["status"]["errors"], [])
        self.assertEqual(self.bill_files(), {"119hr1234", "119s88", "119s99"})
        return feed


class PartRaises(Case):
    def test_house(self):
        old = self.good_run()
        self.at("2026-11-18T09:00")
        new = self.run_once("house")
        self.assertEqual([i["id"] for i in new["house"]], [i["id"] for i in old["house"]])
        self.assertEqual(new["status"]["house_day"], "2026-11-17")   # not relabeled as today
        self.assertEqual(new["status"]["now"]["house"], old["status"]["now"]["house"])
        (url, why), = new["status"]["errors"]
        self.assertIn("clerk.house.gov", url)
        self.assertIn(HOUSE_NOTE, why)
        self.assertEqual(new["status"]["updated"], self.now.isoformat())   # the Senate is up to date

    def test_senate(self):
        old = self.good_run()
        self.at("2026-11-18T09:00")
        new = self.run_once("senate")
        self.assertEqual(new["senate"], old["senate"])
        self.assertEqual(self.senate_votes(new), self.senate_votes(old))
        self.assertEqual(new["status"]["senate_day"], "2026-11-17")
        self.assertIn(SENATE_NOTE, new["status"]["errors"][0][1])
        self.assertEqual(self.bill_files(), {"119hr1234", "119s88", "119s99"})

    def test_committees_keeps_only_days_still_ahead(self):
        self.good_run()
        self.at("2026-11-18T09:00")
        new = self.run_once("committees")
        self.assertEqual(len(new["committees"]), 1)
        self.assertIn("showing the committee schedule from", new["status"]["errors"][0][1])
        self.at("2026-11-20T09:00")
        self.assertEqual(self.run_once("committees")["committees"], [])

    def test_bills(self):
        old = self.good_run()
        new = self.run_once("build_bills")
        self.assertEqual(new["bills"], old["bills"])
        self.assertEqual(self.bill_files(), {"119hr1234", "119s88", "119s99"})
        self.assertEqual(len(new["status"]["errors"]), 1)

    def test_everything(self):
        old = self.good_run()
        for when in ("2026-11-18T09:00", "2026-11-18T09:01"):   # the original date survives repeat failures
            self.at(when)
            new = self.run_once("house", "senate", "committees", "build_bills")
            for part in ("house", "senate", "votes", "committees", "bills"):
                self.assertEqual(new[part], old[part], part)
            self.assertEqual(new["status"]["updated"], old["status"]["updated"])   # so the page says Stale
            whys = " ".join(why for _, why in new["status"]["errors"])
            self.assertIn(HOUSE_NOTE, whys)
            self.assertIn(SENATE_NOTE, whys)
        self.assertEqual(self.run_once()["status"]["errors"], [])   # and it recovers

    def test_no_previous_feed(self):
        new = self.run_once("house", "senate", "committees")
        self.assertEqual((new["house"], new["senate"], new["votes"], new["committees"]), ([], [], [], []))
        self.assertEqual(len(new["status"]["errors"]), 3)
        self.assertNotIn("showing", json.dumps(new["status"]["errors"]))

    def test_no_previous_feed_and_nothing_answers(self):
        self.down = {"clerk.house.gov", "www.senate.gov", "www.periodicalpress.senate.gov", "www.dailypress.senate.gov"}
        for _ in range(2):   # an empty feed must not become the "last good copy"
            new = self.run_once()
            self.assertEqual((new["house"], new["senate"], new["votes"]), ([], [], []))
            self.assertFalse({"house", "senate"} & set(new["status"]["good"]))
            self.assertIn("clerk.house.gov", new["status"]["errors"][0][0])
            self.assertNotIn("showing", json.dumps(new["status"]["errors"]))

    def test_unreadable_previous_feed(self):
        (self.out / "feed.json").write_text("{cut off")
        self.assertEqual(len(self.run_once()["house"]), 2)


class SourceFails(Case):
    """The fetch fails without anything raising."""

    def test_house_never_goes_back_to_an_older_cached_day(self):
        self.web[house_url("2026-11-12")] = house_xml("2026-11-12", "An older day.")
        old = self.good_run_two_days()
        self.down = {"clerk.house.gov"}
        new = self.run_once()
        self.assertEqual(new["house"], old["house"])
        self.assertEqual(new["status"]["house_day"], "2026-11-17")
        self.assertIn(HOUSE_NOTE, new["status"]["errors"][0][1])

    def good_run_two_days(self):
        feed = self.run_once()
        self.assertEqual(feed["status"]["house_day"], "2026-11-17")
        self.assertTrue(any("floor_20261112" in p.name for p in (self.out / "state" / "cache").iterdir()))
        return feed

    def test_house_page_instead_of_data(self):
        old = self.good_run()
        self.web[house_url("2026-11-17")] = b"<html><body>Down for maintenance</body></html>"
        new = self.run_once()
        self.assertEqual(new["house"], old["house"])
        self.assertIn("web page", new["status"]["errors"][0][1])

    def test_todays_house_log_missing_is_reported(self):
        self.good_run()
        self.at("2026-11-18T12:00")
        self.web[house_url("2026-11-18")] = urllib.error.HTTPError("", 503, "", {}, None)
        new = self.run_once()
        self.assertEqual(new["status"]["house_day"], "2026-11-17")
        self.assertIn("HTTP 503; " + HOUSE_NOTE, new["status"]["errors"][0][1])

    def test_senate_vote_list(self):
        for broken in (urllib.error.HTTPError("", 403, "", {}, None), None, b"not xml", b"<html/>", menu_xml()):
            with self.subTest(broken=broken):
                self.setUp()
                old = self.good_run()
                self.web[MENU] = broken
                new = self.run_once()
                self.assertEqual([i["id"] for i in new["senate"]], [i["id"] for i in old["senate"]])
                self.assertEqual(self.senate_votes(new), self.senate_votes(old))
                self.assertEqual(self.bill_files(), {"119hr1234", "119s88", "119s99"})
                self.assertIn("www.senate.gov", new["status"]["errors"][0][0])

    def test_senate_log_still_updates_without_the_vote_list(self):
        self.good_run()
        self.at("2026-11-18T11:00")
        self.web[MENU] = urllib.error.HTTPError("", 403, "", {}, None)
        self.web[fw.SENATE_LOG_URL] = (b"<h2>Wednesday, November 18, 2026</h2>"
                                       b"<p>The Senate convened at 10:00 a.m. and resumed S. 99.</p>")
        new = self.run_once()
        self.assertEqual(new["status"]["senate_day"], "2026-11-18")
        self.assertEqual(len(self.senate_votes(new)), 2)
        self.assertIn("showing Senate votes from Tue, Nov 17", new["status"]["errors"][0][1])

    def test_whole_internet_down(self):
        old = self.good_run()
        self.at("2026-11-18T09:00")
        self.down = {urlsplit(u).netloc for u in self.asked}
        self.asked.clear()
        new = self.run_once()
        for part in ("house", "senate", "votes", "committees", "bills"):
            self.assertEqual(new[part], old[part], part)
        self.assertEqual(new["status"]["updated"], old["status"]["updated"])
        clerk = [u for u in self.asked if "clerk.house.gov" in u]
        self.assertEqual(len(clerk), fw.Fetcher.GIVE_UP)   # a dead host isn't asked over and over


class QuietDay(Case):
    def test_empty_chambers_are_shown_empty(self):
        self.good_run()
        self.at("2026-12-20T12:00")
        self.web[fw.HEARINGS_URL] = hearings_xml("2026-12-20", "", "04:00:00", "No committee hearings scheduled")
        with mock.patch.object(fw.Engine, "senate", return_value=([], [], None)):
            new = self.run_once()
        self.assertEqual((new["house"], new["senate"], new["committees"]), ([], [], []))
        self.assertEqual(new["status"]["errors"], [])
        self.assertIsNone(new["status"]["house_day"])
        self.assertEqual(new["status"]["updated"], self.now.isoformat())

    def test_unused_bill_pages_are_removed_only_after_a_clean_run(self):
        self.good_run()
        (self.out / "bills" / "hr1.json").write_text("{}")
        self.run_once("house")
        self.assertIn("hr1", self.bill_files())
        self.run_once()
        self.assertNotIn("hr1", self.bill_files())


class CacheAge(Case):
    def test_restoring_the_cache_does_not_make_it_look_new(self):
        """git gives restored files a new time, so age comes from _fetched.json instead."""
        self.good_run()
        self.asked.clear()
        self.run_once(age_cache=False)
        self.assertNotIn(MENU, self.asked)
        self.run_once(age_cache=True)
        self.assertIn(MENU, self.asked)


if __name__ == "__main__":
    unittest.main()
