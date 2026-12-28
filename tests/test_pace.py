"""How update-feed.yml paces itself, at made-up times."""
import datetime as dt
import subprocess
import sys
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

PACE = Path(__file__).resolve().parents[1] / ".github" / "pace.sh"


@unittest.skipUnless(sys.platform.startswith("linux"), "pace.sh needs GNU date, as on GitHub's runners")
class Pace(unittest.TestCase):
    def check(self, when, expected):
        at = dt.datetime.fromisoformat(when).replace(tzinfo=ZoneInfo("America/New_York"))
        out = subprocess.run(["bash", str(PACE), str(int(at.timestamp()))], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), expected, when)

    def test_session_hours(self):
        for when in ("2026-12-28T08:00:00", "2026-12-28T14:18:00", "2026-07-10T23:59:59"):
            self.check(when, "session 0")

    def test_nights_and_weekends(self):
        for when in ("2026-12-29T00:00:00", "2026-07-10T03:09:08", "2026-12-26T00:01:00",
                     "2026-12-26T12:00:00", "2026-12-27T23:59:00", "2026-12-28T07:48:00"):
            self.check(when, "quiet 720")

    def test_wakes_up_for_8am_on_weekdays_only(self):
        self.check("2026-12-28T07:55:00", "quiet 300")
        self.check("2026-07-10T07:59:59", "quiet 1")
        self.check("2026-12-27T07:55:00", "quiet 720")


if __name__ == "__main__":
    unittest.main()
