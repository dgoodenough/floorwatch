"""The turn of the year: which Congress and session a day belongs to, and keeping their bills apart."""
import datetime as dt
import io
import json
import unittest
import unittest.mock
import urllib.error

from test_last_good_feed import MENU, Case, fw, house_url, house_xml, menu_xml

MENU_120_1 = fw.SENATE_MENU_URL.format(c=120, s=1)
MENU_120_2 = fw.SENATE_MENU_URL.format(c=120, s=2)


def status_url(congress, kind, n):
    return fw.BILLSTATUS_URL.format(c=congress, t=kind, n=n)


def status_xml(title):
    return (f"<billStatus><bill><title>{title}</title><titles><item><titleType>Display Title</titleType>"
            f"<title>{title}</title></item></titles></bill></billStatus>").encode()


class Calendar(unittest.TestCase):
    def check(self, day, expected):
        self.assertEqual(fw.congress_session(dt.date.fromisoformat(day)), expected, day)

    def test_new_congress_starts_jan_3_of_an_odd_year(self):
        for day in ("2026-12-31", "2027-01-01", "2027-01-02"):
            self.check(day, (119, 2))
        self.check("2027-01-03", (120, 1))

    def test_second_session_starts_jan_3_of_an_even_year(self):
        for day in ("2027-12-31", "2028-01-01", "2028-01-02"):
            self.check(day, (120, 1))
        self.check("2028-01-03", (120, 2))

    def test_names_and_start(self):
        self.assertEqual([fw.ordinal(n) for n in (111, 119, 120, 121, 122, 123)],
                         ["111th", "119th", "120th", "121st", "122nd", "123rd"])
        self.assertEqual(fw.congress_start(120), dt.date(2027, 1, 3))

    def test_new_years_day_vote_belongs_to_the_list_of_the_old_session(self):
        votes = fw.parse_senate_menu(menu_xml((9, "01-Jan", "H.R. 8"), (8, "31-Dec", "S. 5"), (1, "03-Jan", "S. 1")))
        self.assertEqual([v["day"] for v in votes], ["2027-01-01", "2026-12-31", "2026-01-03"])


class BillsAcrossCongresses(Case):
    def setUp(self):
        super().setUp()
        self.web.update({
            house_url("2026-12-31"): house_xml("2026-12-31", "DEBATE - The House proceeded with debate on H.R. 1."),
            house_url("2027-01-06"): house_xml("2027-01-06", "DEBATE - The House proceeded with debate on H.R. 1."),
            status_url(119, "hr", 1): status_xml("Old Act"),
            status_url(120, "hr", 1): status_xml("New Act"),
        })

    def bill(self, name):
        return json.loads((self.out / "bills" / f"{name}.json").read_text())

    def test_old_and_new_hr1_stay_apart(self):
        self.at("2026-12-31T18:00")
        feed = self.run_once()
        self.assertEqual(feed["bills"]["119HR1"], {"ref": "H.R. 1", "name": "Old Act"})
        self.at("2027-01-06T18:00")
        self.asked.clear()
        feed = self.run_once()
        self.assertEqual(feed["house"][0]["bill_keys"], ["120HR1"])
        self.assertEqual(feed["bills"]["120HR1"], {"ref": "H.R. 1", "name": "New Act"})
        self.assertEqual(feed["bills"]["119HR1"], {"ref": "H.R. 1 (119th)", "name": "Old Act"})
        self.assertIn(status_url(119, "hr", 1), self.asked)
        old, new = self.bill("119hr1"), self.bill("120hr1")
        for b, congress, day in ((old, 119, "2026-12-31"), (new, 120, "2027-01-06")):
            self.assertEqual((b["congress"], b["congress_name"], b["ref"]), (congress, f"{congress}th", "H.R. 1"))
            self.assertEqual([x["ts"][:10] for x in b["timeline"]], [day])
            urls = [x["url"] for x in b["links"]]
            self.assertIn(f"https://www.congress.gov/bill/{congress}th-congress/house-bill/1", urls)
            self.assertIn(f"https://www.govtrack.us/congress/bills/{congress}/hr1", urls)
        self.assertNotIn(status_url(120, "hr", 1234), self.asked)   # no 119th bill looked up in the 120th

    def test_jan_1_and_2_look_up_the_old_congress(self):
        for day in ("2027-01-01", "2027-01-02"):
            self.at(day + "T12:00")
            feed = self.run_once()
            self.assertEqual(feed["bills"]["119HR1"]["ref"], "H.R. 1")
        self.assertFalse([u for u in self.asked if "/120/" in u or "_120_" in u])

    def test_house_vote_on_new_years_day_uses_the_old_years_roll_calls(self):
        self.web[house_url("2027-01-01")] = house_xml(
            "2027-01-01", "On passage Passed by the Yeas and Nays: 257 - 167 (Roll no. 659). H.R. 8")
        self.at("2027-01-01T23:00")
        self.run_once()
        self.assertIn(fw.HOUSE_ROLL_URL.format(year=2026, num=659), self.asked)

    def test_rule_points_at_the_bill_of_its_own_congress(self):
        self.web[house_url("2027-01-06")] = house_xml(
            "2027-01-06", "Considered as unfinished business. H.Res. 5 - Providing for consideration of the bill (H.R. 1).")
        self.at("2027-01-06T18:00")
        self.run_once()
        rule = self.bill("120hres5")
        self.assertEqual((rule["rule_for"], rule["rule_for_key"]), ("H.R. 1", "120HR1"))
        self.assertIn("#bill-120hr1", [x["url"] for x in rule["links"]])

    def test_news_of_the_old_bill_is_not_shown_on_the_new_one(self):
        self.at("2027-01-06T18:00")
        rss = (b"<rss><channel><item><title>Old story</title><pubDate>Tue, 29 Dec 2026 10:00:00 GMT</pubDate></item>"
               b"<item><title>New story</title><pubDate>Tue, 05 Jan 2027 10:00:00 GMT</pubDate></item></channel></rss>")
        real = self.urlopen
        with unittest.mock.patch("urllib.request.urlopen", lambda req, timeout=None: (
                self.asked.append(req.full_url), io.BytesIO(rss))[1]
                if "news.google" in req.full_url else real(req, timeout)):
            self.run_once()
        self.assertEqual([n["title"] for n in self.bill("120hr1")["news"]], ["New story"])
        for url in (u for u in self.asked if "news.google" in u and "Old%20Act" in u):
            self.assertNotIn("H.R.%201%22", url)

    def test_state_saved_without_a_congress(self):
        """What the data branch holds from before: "HR1" keys, possibly for both Congresses."""
        def entry(i, day, text="Debate"):
            return {i: {"id": i, "chamber": "house", "ts": f"{day}T10:00:00-05:00", "text": text, "kind": "debate",
                        "badge": "", "label": "", "explain": "", "vote": None, "title": "", "refs": []}}
        state = self.out / "state"
        (state / "cache").mkdir(parents=True)
        (state / "bill_live.json").write_text(json.dumps({
            "HR1": {**entry("a", "2026-12-20"), **entry("b", "2027-01-05")}, "S7": entry("c", "2026-12-20"),
            "HR9": entry("d", "2027-01-02")}))
        (state / "state.json").write_text(json.dumps({"senate_seen": {}, "floor_names": {
            "S7": "Seven Act", "HR1": "Whose Act", "HR55": "Unknown Act"}}))
        (self.out / "bills").mkdir()
        for name in ("hr1", "s7"):
            (self.out / "bills" / f"{name}.json").write_text("{}")
        self.at("2027-01-10T12:00")
        for _ in range(2):   # and upgrading twice changes nothing
            self.run_once()
            live = json.loads((state / "bill_live.json").read_text())
            self.assertEqual({k: set(v) for k, v in live.items() if k in ("119HR1", "119S7", "119HR9")},
                             {"119HR1": {"a"} | (set(live["119HR1"]) - {"a", "b"}), "119S7": {"c"}, "119HR9": {"d"}})
            self.assertIn("b", live["120HR1"])
            self.assertFalse([k for k in live if fw.BILL_CANON.match(k)])
            names = json.loads((state / "state.json").read_text())["floor_names"]
            self.assertEqual(names, {"119S7": "Seven Act"})
            self.assertTrue({"119hr1", "119s7", "119hr9", "120hr1"} <= self.bill_files())
            self.assertFalse({"hr1", "s7"} & self.bill_files())
            self.assertEqual(self.bill("119s7")["name"], "Seven Act")
        self.assertIn(status_url(119, "s", 7), self.asked)
        self.assertNotIn(status_url(120, "s", 7), self.asked)

    def test_long_urls_that_end_alike_get_their_own_cache_file(self):
        f = fw.Fetcher(self.out / "cache")
        a, b = (f._path(fw.NEWS_URL.format(q=f"H.R.%20{n}%20OR%20" + "Same%20Long%20Name" * 12)) for n in (1, 2))
        self.assertNotEqual(a, b)
        self.assertLess(len(a.name), 200)


class NewSession(Case):
    """Until a session's first vote, its list doesn't exist (404) or is empty. That isn't an outage."""
    NOT_YET = (None, b"<html><body>Page not found</body></html>", menu_xml())

    def test_new_congress(self):
        for missing in self.NOT_YET:
            with self.subTest(missing=missing):
                self.setUp()
                self.good_run()
                self.web[MENU_120_1] = missing
                for day in ("2026-12-31", "2027-01-02", "2027-01-03", "2027-01-15"):
                    self.at(day + "T12:00")
                    feed = self.run_once()
                    self.assertEqual(feed["status"]["errors"], [], day)
                    self.assertEqual(self.senate_votes(feed), ["s-vote-119-2-7", "s-vote-119-2-6"], day)
                    self.assertEqual(feed["status"]["senate_day"], "2026-11-17", day)
                # The first vote replaces the old session's list...
                self.web[MENU_120_1] = menu_xml((1, "20-Jan", "S. 1")).replace(b"2026", b"2027")
                self.at("2027-01-20T18:00")
                feed = self.run_once()
                self.assertEqual(self.senate_votes(feed), ["s-vote-120-1-1"])
                self.assertEqual(feed["senate"][0]["bill_keys"], ["120S1"])
                self.assertEqual(feed["status"]["errors"], [])
                # ...and from then on a missing list is a failure, which doesn't bring the old votes back.
                self.web[MENU_120_1] = missing
                feed = self.run_once()
                self.assertEqual(self.senate_votes(feed), ["s-vote-120-1-1"])
                self.assertIn("showing Senate", feed["status"]["errors"][0][1])

    def test_second_session(self):
        self.web = {MENU_120_1: menu_xml((300, "18-Dec", "S. 9")).replace(b"2026", b"2027"), fw.HEARINGS_URL: menu_xml()}
        for day in ("2027-12-31", "2028-01-01", "2028-01-02", "2028-01-03", "2028-01-10"):
            self.at(day + "T12:00")
            feed = self.run_once()
            self.assertEqual(self.senate_votes(feed), ["s-vote-120-1-300"], day)
            self.assertEqual(feed["bills"]["120S9"]["ref"], "S. 9")   # same Congress, so no "(119th)"-style label
            self.assertEqual(feed["status"]["errors"], [], day)
        self.assertIn(MENU_120_2, self.asked)

    def test_old_votes_do_not_stay_forever(self):
        self.good_run()
        self.web[fw.SENATE_LOG_URL] = b"<h2>Monday, March 1, 2027</h2><p>The Senate convened at 10:00 a.m. today.</p>"
        self.at("2027-03-01T12:00")
        feed = self.run_once()
        self.assertEqual(self.senate_votes(feed), [])
        self.assertEqual(feed["status"]["errors"], [[MENU_120_1, "HTTP 404"]])

    def test_a_real_outage_in_the_first_days_is_still_reported(self):
        self.good_run()
        self.at("2027-01-05T12:00")
        self.web[MENU_120_1] = self.web[MENU] = urllib.error.HTTPError("", 503, "", {}, None)
        feed = self.run_once()
        self.assertEqual(self.senate_votes(feed), ["s-vote-119-2-7", "s-vote-119-2-6"])
        self.assertIn("HTTP 503; showing Senate", feed["status"]["errors"][0][1])


if __name__ == "__main__":
    unittest.main()
