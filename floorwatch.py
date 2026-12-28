#!/usr/bin/env python3
"""
FloorWatch - a live, plain-English feed of the U.S. House and Senate floor.

Pulls the official feeds (House Clerk floor XML + roll-call XML, Senate
Periodical Press Gallery floor log + Senate roll-call XML), labels every
item as a REAL vote, PROCEDURAL vote, AMENDMENT, DEBATE, COMING UP or
ROUTINE, explains it in one line, and serves an auto-refreshing page.

    python3 floorwatch.py            # then open http://localhost:8765

Standard library only. """
from __future__ import annotations

import argparse
import hashlib
import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - very old Python / no tzdata
    EASTERN = dt.timezone(dt.timedelta(hours=-5))

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36 FloorWatch/1.0")

HOUSE_FLOOR_URL = "https://clerk.house.gov/floor/{ymd}.xml"
HOUSE_ROLL_URL = "https://clerk.house.gov/evs/{year}/roll{num:03d}.xml"
HOUSE_ROLL_PAGE = "https://clerk.house.gov/Votes/{year}{num}"
SENATE_LOG_URL = "https://www.periodicalpress.senate.gov/on-the-floor"
SENATE_MENU_URL = "https://www.senate.gov/legislative/LIS/roll_call_lists/vote_menu_{c}_{s}.xml"
SENATE_VOTE_URL = ("https://www.senate.gov/legislative/LIS/roll_call_votes/"
                   "vote{c}{s}/vote_{c}_{s}_{n:05d}.xml")
SENATE_VOTE_PAGE = ("https://www.senate.gov/legislative/LIS/roll_call_votes/"
                    "vote{c}{s}/vote_{c}_{s}_{n:05d}.htm")


def now_et() -> dt.datetime:
    return dt.datetime.now(EASTERN)


# Sessions of Congress start on Jan 3 (20th Amendment), so Jan 1-2 still belong to the year before.
# A law can move a session's first meeting a few days; nothing here depends on that, because until a new
# session has votes the last one's are shown. Whole days only: Jan 3 of an odd year counts as the new
# Congress even though the old one technically runs until noon.
def session_year(day: dt.date) -> int:
    return (day - dt.timedelta(days=2)).year


def congress_session(day: dt.date) -> tuple[int, int]:
    year = session_year(day)
    return (year - 1789) // 2 + 1, 1 if year % 2 == 1 else 2


def congress_start(congress: int) -> dt.date:
    return dt.date(1787 + 2 * congress, 1, 3)


def day_of(ts: str) -> dt.date:
    return dt.date.fromisoformat(ts[:10])


def congress_of(ts: str) -> int:
    return congress_session(day_of(ts))[0]


def ordinal(n: int) -> str:
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


class SourceDown(Exception):
    """An official source couldn't be loaded, so the last good copy of that part should stay up."""
    def __init__(self, url: str, why: str):
        super().__init__(why)
        self.url = url


def xml_root(data: bytes) -> ET.Element:
    """Parse XML, treating a web page (a block or error page sent as a normal answer) as unreadable."""
    root = ET.fromstring(data)
    if root.tag.rsplit("}", 1)[-1].lower() == "html":
        raise ET.ParseError("got a web page instead of data")
    return root


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(s or "")).strip()


# --------------------------------------------------------------------------
# Fetching (with an on-disk cache for things that never change)
# --------------------------------------------------------------------------
class Fetcher:
    QUIET = 10 * 60       # a failed fetch covered by a copy this fresh isn't worth reporting
    STALE = 3 * 3600      # how old a copy may be and still stand in for a failed fetch
    GIVE_UP = 3           # after this many network failures in a row, stop asking that host

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.errors: dict[str, str] = {}
        self.missing: set[str] = set()
        self.strikes: dict[str, int] = {}
        # When each expiring copy was downloaded. File times can't be trusted: on the live site
        # every run restores the cache from git, which makes every file look brand new.
        self.times_path = cache_dir / "_fetched.json"
        self.times: dict[str, float] = {}
        try:
            self.times = json.loads(self.times_path.read_text())
        except Exception:
            pass

    def start(self):
        """Begin a refresh: errors describe this refresh only, and every host gets a new chance."""
        self.errors.clear()
        self.strikes.clear()

    def save(self):
        self.times_path.write_text(json.dumps(self.times))

    def _path(self, url: str) -> Path:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", url.split("://", 1)[-1])
        if len(name) >= 180:  # cut long names, but keep two that end alike (same bill title) apart
            name = hashlib.sha1(url.encode()).hexdigest()[:12] + name[-160:]
        return self.cache_dir / name

    def bad(self, url: str, why: str):
        """The answer couldn't be read: report it, and don't keep it as if it were good."""
        self.errors[url] = why
        self._path(url).unlink(missing_ok=True)

    def get(self, url: str, immutable: bool = False, timeout: int = 20, ttl: int | None = None,
            stale: int = STALE) -> bytes | None:
        path = self._path(url)
        if immutable and path.exists():
            return path.read_bytes()
        age = None
        if ttl and path.exists():
            age = time.time() - self.times.setdefault(path.name, path.stat().st_mtime)
            if age < ttl:
                return path.read_bytes()
        if immutable and url in self.missing:
            return None
        host = urllib.parse.urlsplit(url).netloc
        missing = False
        if self.strikes.get(host, 0) >= self.GIVE_UP:
            why = "not responding"
        else:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = r.read()
                self.strikes.pop(host, None)
                self.errors.pop(url, None)
                if immutable or ttl:
                    path.write_bytes(data)
                    self.times[path.name] = time.time()
                return data
            except urllib.error.HTTPError as e:
                self.strikes.pop(host, None)
                why, missing = f"HTTP {e.code}", e.code == 404
            except Exception as e:  # network down, timeout, TLS...
                self.strikes[host] = self.strikes.get(host, 0) + 1
                why = f"{type(e).__name__}: {getattr(e, 'reason', None) or e}"[:140]
        if age is not None and age < stale:  # an older copy beats nothing
            if age > self.QUIET:
                self.errors[url] = why
            return path.read_bytes()
        if not missing:
            self.errors[url] = why
        elif immutable:
            self.missing.add(url)
        return None


# --------------------------------------------------------------------------
# The decoder: what kind of thing is this, and what does it mean?
# --------------------------------------------------------------------------
KINDS = {
    "final":      "REAL VOTE",
    "procedural": "PROCEDURAL",
    "amendment":  "AMENDMENT",
    "debate":     "ON THE FLOOR",
    "schedule":   "COMING UP",
    "routine":    "ROUTINE",
    "info":       "UPDATE",
}

# (regex, kind, label, explanation). First match wins, so order matters.
HOUSE_RULES = [
    (r"motion to reconsider (was )?laid on the table|motion to reconsider.*table", "routine",
     "Housekeeping", "Locks in the result so it can't be reopened. Automatic."),
    (r"previous question", "procedural", "Previous question on the rule",
     "Ends debate on the rule and blocks the minority from offering its own version. "
     "Nearly always party-line. Not a vote on the bill."),
    (r"motion to recommit", "procedural", "Motion to recommit",
     "The minority's last shot: send the bill back to committee. It almost always fails; "
     "final passage comes right after."),
    (r"motion to instruct", "procedural", "Motion to instruct negotiators",
     "Nonbinding advice to the House's negotiators. Mostly a messaging vote."),
    (r"motion to discharge|discharge petition", "procedural", "Discharge",
     "Forces a bill to the floor over leadership's objection. Rare and significant."),
    (r"motion to table|laid on the table", "procedural", "Motion to table",
     "Kills the motion or resolution without a direct vote on it. A 'yes' means kill it."),
    (r"motion to refer", "procedural", "Motion to refer",
     "Sends the matter off to a committee, often a way to avoid a direct vote."),
    (r"motion to adjourn", "procedural", "Motion to adjourn",
     "Usually a delay tactic or protest. Decides nothing about any bill."),
    (r"veto|objections of the president", "final", "Veto override",
     "The real vote: overrides the President's veto. Needs two-thirds."),
    (r"suspend the rules", "final", "Passage (fast-track)",
     "The real vote. Fast-track used for bills with broad support: no amendments, "
     "limited debate, needs two-thirds to pass."),
    (r"conference report", "final", "Conference report",
     "The real vote on the final House-Senate compromise."),
    (r"motion to concur|agree to the senate amendment|concur in the senate amendment", "final",
     "Accept the Senate's version", "The real vote: accepts the Senate's changes. If both "
     "chambers have now agreed, the bill heads to the President."),
    (r"(on agreeing to|amendment).{0,80}amendment|on agreeing to the .*amendment|"
     r"amendment (no\. ?\d+ )?(offered|agreed|failed|not agreed)", "amendment", "Amendment",
     "A vote on a proposed change to the bill, not on the bill itself."),
    (r"on passage|passed|on agreeing to the (resolution|concurrent resolution|joint resolution)|"
     r"motion to suspend", "final", "Passage",
     "The real vote on the measure itself."),
    (r"quorum", "routine", "Quorum call", "Checks that enough members are present."),
    (r"(the chair|speaker).{0,40}postponed|further proceedings.{0,40}postponed|"
     r"proceedings.{0,40}postponed", "schedule", "Vote postponed",
     "A recorded vote was requested but pushed back. It'll happen later, often in a batch."),
    (r"^debate\b|proceeded with (one hour|forty minutes|\d+ minutes|.*of debate)|general debate",
     "debate", "Debate", "Members are speaking for and against. No vote yet."),
    (r"providing for consideration|rule provides|rules committee", "debate", "The rule",
     "This resolution sets the ground rules (time, amendments) for debating another bill."),
    (r"considered under suspension|considered under the provisions of rule|considered as privileged|"
     r"considered as unfinished business|considered as (a )?privileged|"
     r"resolved (itself )?into the committee of the whole|considered by unanimous consent|"
     r"called up|took up|committee of the whole", "debate", "Now considering",
     "The House has taken this up."),
    (r"one minute speeches|one-minute|morning-hour|morning hour|special order|prayer|pledge of allegiance|"
     r"journal|pro tempore|convened|adjourn|recess|message from the senate|message from the president|"
     r"oath of office|chaplain|enrolled|signed by the speaker|executive communication",
     "routine", "Routine", ""),
]

SENATE_RULES = [
    (r"(asked|requested|sought) unanimous consent.{0,300}\bobject(ed|ion)", "debate", "Consent request blocked",
     "A senator tried to pass this instantly by unanimous consent; a single objection stops it. Often done to make a point."),
    (r"(asked|requested|sought) unanimous consent", "debate", "Consent request",
     "A senator asked to pass or schedule something without a vote; it goes through only if nobody objects."),
    (r"filed cloture", "schedule", "Cloture filed",
     "Sets up a test vote to end debate, by rule two days later unless they agree to go sooner."),
    (r"\bwill (convene|vote|resume|recess|proceed)|votes? (are|is) expected|roll ?call votes? (are )?expected|"
     r"no (roll call )?votes|unless an agreement|at a time to be determined|expected to vote",
     "schedule", "Coming up", "What the Senate has scheduled next."),
    (r"resumed consideration|resume consideration|began consideration|proceeded to (the )?consideration|"
     r"post-cloture|is (now )?considering|morning business", "debate", "On the floor",
     "What the Senate is working on. No vote yet."),
    (r"cloture.{0,80}motion to proceed|motion to proceed.{0,80}cloture", "procedural",
     "Cloture on starting debate",
     "Vote to break a filibuster on whether to even START debating. Needs 60. Passing only "
     "lets work begin."),
    (r"cloture.{0,60}(nomination|nominee|executive calendar|\bpn\d)|(nomination|\bpn\d).{0,80}cloture",
     "procedural", "Cloture on a nominee",
     "Ends debate on the nominee (simple majority). The confirmation vote follows, "
     "usually within two days."),
    (r"cloture.{0,60}(amdt|amendment)", "procedural", "Cloture on an amendment",
     "Ends debate on this amendment. Needs 60 for legislation, so it's a strong signal of "
     "whether the deal has the votes."),
    (r"cloture", "procedural", "Cloture on the bill",
     "The decisive test vote: ends debate on the bill. Needs 60. If it passes, final passage "
     "is very likely."),
    (r"motion to waive|waive .*budget|budget point of order", "procedural", "Waive budget rules",
     "Needs 60. If it fails, the bill or amendment dies on a budget technicality."),
    (r"point of order", "procedural", "Point of order", "A challenge that something breaks Senate rules."),
    (r"motion to table|tabled", "procedural", "Motion to table",
     "A 'yes' kills the amendment or motion without a direct vote on it."),
    (r"motion to discharge", "procedural", "Motion to discharge",
     "Pulls a measure out of committee to the floor. Often used for resolutions of disapproval."),
    (r"motion to instruct", "procedural", "Motion to instruct", "Nonbinding guidance to negotiators."),
    (r"motion to proceed", "procedural", "Motion to proceed",
     "Vote to begin debating the measure. Not passage."),
    (r"veto", "final", "Veto override", "The real vote: overrides the President's veto. Needs two-thirds."),
    (r"on the nomination|\bconfirm(ed|ation)\b|nomination.{0,40}(rejected|withdrawn)", "final",
     "Confirmation", "The real vote: confirms or rejects the nominee."),
    (r"concur", "final", "Accept the House's version",
     "The real vote: accepts the House's changes. If both chambers now agree, it goes to the President."),
    (r"\bamdt\b|amendment", "amendment", "Amendment",
     "A vote on a proposed change, not on the bill itself."),
    (r"on passage|\bpassed\b|on the (joint |concurrent )?resolution|conference report|"
     r"resolution of ratification|\badopted\b|agreed to the resolution", "final", "Passage",
     "The real vote on the measure itself."),
    (r"post-cloture|debate|morning business|speeches|resumed consideration|resume consideration|"
     r"began consideration|proceeded to", "debate", "Debate", "Senators are debating. No vote yet."),
    (r"convened|adjourned|recess|quorum|prayer|pledge|wrap ?up|in session", "routine", "Routine", ""),
]

UC_NOTE = " Done by unanimous consent: no recorded vote, because nobody objected."


def classify(chamber: str, text: str, hint: str = "") -> dict:
    t = norm(f"{text} {hint}").lower()
    rules = HOUSE_RULES if chamber == "house" else SENATE_RULES
    for pattern, kind, label, explain in rules:
        if re.search(pattern, t):
            if kind == "final" and ("unanimous consent" in t or "without objection" in t) \
                    and "roll" not in t and not re.search(r"\d+\s*-\s*\d+", t):
                explain += UC_NOTE
            return {"kind": kind, "badge": KINDS[kind], "label": label, "explain": explain}
    return {"kind": "info", "badge": KINDS["info"], "label": "Update", "explain": ""}


PENDING_BADGE = {"final": "PASSAGE QUESTION", "procedural": "PROCEDURAL MOTION",
                 "amendment": "AMENDMENT OFFERED"}


def mark_pending(it: dict):
    """A motion being *made* (no outcome yet) shouldn't wear a 'vote' badge."""
    if it["kind"] in PENDING_BADGE and not it.get("vote"):
        it["badge"] = PENDING_BADGE[it["kind"]]
        it["pending"] = True


BILL_RE = re.compile(
    r"\b(H\.\s?R\.|H\.\s?Res\.|H\.\s?J\.\s?Res\.|H\.\s?Con\.\s?Res\.|S\.\s?J\.\s?Res\.|"
    r"S\.\s?Con\.\s?Res\.|S\.\s?Res\.|S\.|PN)\s?(\d+)(-\d+)?", re.I)


def bill_refs(text: str) -> list[str]:
    out = []
    for m in BILL_RE.finditer(text or ""):
        p = re.sub(r"\s", "", m.group(1)).upper().replace("RES.", "Res.").replace("CON.", "Con.")
        p = p.replace("H.J.Res.", "H.J.Res.").replace("S.J.Res.", "S.J.Res.")
        ref = f"{p} {m.group(2)}"
        if p == "S." and not re.match(r"S\.\s?\d", m.group(0)):
            continue
        if ref not in out:
            out.append(ref)
    return out


FLOOR_NAME = re.compile(r"\b(H\.\s?R\.|S\.|H\.\s?J\.\s?Res\.|S\.\s?J\.\s?Res\.)\s?(\d+),\s+(?:the\s+)?"
                        r"([A-Z][A-Za-z0-9'’&\- ]{3,90}?\b(?:Act|Resolution)(?: of \d{4})?)")


def floor_names(text: str) -> dict:
    out = {}
    for m in FLOOR_NAME.finditer(text or ""):
        out[canon(m.group(1) + m.group(2))] = norm(m.group(3))
    return out


def canon(ref: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (ref or "").upper())


def bill_key(ref: str, congress: int) -> str:
    """ "H.R. 1" in the 119th Congress -> "119HR1". Every Congress starts again at H.R. 1, so anything that
    is stored or linked uses this key. Empty if `ref` isn't a bill (a nomination, say)."""
    c = canon(ref)
    return f"{congress}{c}" if BILL_CANON.match(c) else ""


def item_keys(it: dict) -> list[str]:
    """Keys of the bills an item is about. A floor action concerns bills of the Congress it happened in."""
    refs = [*it.get("refs", []), (it.get("vote") or {}).get("measure"), it.get("about")]
    return sorted({bill_key(r, congress_of(it["ts"])) for r in refs if r} - {""})


def rule_target(text: str) -> str | None:
    m = re.search(r"providing for (the )?consideration of (the )?(bill|joint resolution|resolution|"
                  r"concurrent resolution|senate amendment.{0,40}?)\s*\(([^)]+)\)", text or "", re.I)
    if m:
        return norm(m.group(4))
    m = re.search(r"providing for (the )?consideration of [^.;]{0,60}?((H\.\s?R\.|S\.|H\.\s?J\.\s?Res\.)\s?\d+)",
                  text or "", re.I)
    return norm(m.group(2)) if m else None


def vote_outcome(text: str) -> dict | None:
    t = norm(text)
    m = None
    for cand in re.finditer(r"(\d{1,3})\s*-\s*(\d{1,3})(?:\s*\((?:Roll|Record) no\.\s*(\d+)\))?", t, re.I):
        before = t[max(0, cand.start() - 12):cand.start()]
        if re.search(r"(Rept\.|Law|No\.|Res\.|Number:?|Calendar)\s*$", before, re.I):
            continue  # report / law / calendar numbers, not a tally
        m = cand
        break
    roll = re.search(r"Roll no\.\s*(\d+)", t, re.I)
    res = re.search(r"\b(Agreed to|Not Agreed to|Failed|Passed|Confirmed|Rejected|Adopted|Invoked|"
                    r"Not invoked|Sustained|Overridden)\b", t, re.I)
    if not (m or roll or res):
        return None
    out = {"result": res.group(1) if res else ""}
    if m:
        out["yeas"], out["nays"] = int(m.group(1)), int(m.group(2))
    if roll:
        out["roll"] = int(roll.group(1))
    if "by voice vote" in t.lower():
        out["voice"] = True
    return out


# --------------------------------------------------------------------------
# House
# --------------------------------------------------------------------------
def parse_house_time(el_time, day: dt.date) -> dt.datetime:
    fs = el_time.get("for-search") if el_time is not None else None
    if fs:
        try:
            return dt.datetime.strptime(fs[:15], "%Y%m%dT%H:%M:%S").replace(tzinfo=EASTERN)
        except ValueError:
            pass
    txt = norm(el_time.text if el_time is not None else "")
    m = re.match(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP])\.?M", txt, re.I)
    if m:
        h, mi, s = int(m.group(1)) % 12, int(m.group(2)), int(m.group(3) or 0)
        if m.group(4).upper() == "P":
            h += 12
        return dt.datetime(day.year, day.month, day.day, h, mi, s, tzinfo=EASTERN)
    return dt.datetime(day.year, day.month, day.day, tzinfo=EASTERN)


def parse_house_floor(xml_bytes: bytes, day: dt.date) -> list[dict]:
    root = xml_root(xml_bytes)
    items = []
    for fa in root.iter("floor_action"):
        desc_el = fa.find("action_description")
        desc = norm("".join(desc_el.itertext())) if desc_el is not None else ""
        bills = [norm("".join(x.itertext())) for x in fa.iter("action_item")]
        ts = parse_house_time(fa.find("action_time"), day)
        uid = fa.get("unique-id") or f"{day}{len(items)}"
        items.append({
            "id": f"h-{day:%Y%m%d}-{uid}",
            "chamber": "house",
            "ts": ts.isoformat(),
            "text": desc,
            "refs": [b for b in bills if b] or bill_refs(desc),
            "act_id": fa.get("act-id", ""),
        })
    return items


def parse_house_roll(xml_bytes: bytes) -> dict:
    root = xml_root(xml_bytes)
    md = root.find("vote-metadata")
    g = lambda tag: norm(md.findtext(tag) or "") if md is not None else ""
    party = {}
    for tp in root.iter("totals-by-party"):
        name = norm(tp.findtext("party") or "")
        key = {"Republican": "R", "Democratic": "D", "Independent": "I"}.get(name, name[:1])
        party[key] = {"y": int(tp.findtext("yea-total") or 0), "n": int(tp.findtext("nay-total") or 0),
                      "nv": int(tp.findtext("not-voting-total") or 0)}
    tv = root.find(".//totals-by-vote")
    yeas = int(tv.findtext("yea-total") or 0) if tv is not None else sum(p["y"] for p in party.values())
    nays = int(tv.findtext("nay-total") or 0) if tv is not None else sum(p["n"] for p in party.values())
    return {"roll": int(g("rollcall-num") or 0), "measure": g("legis-num"), "question": g("vote-question"),
            "vote_type": g("vote-type"), "result": g("vote-result"), "title": g("vote-desc"),
            "yeas": yeas, "nays": nays, "party": party,
            "date": g("action-date"), "time": g("action-time")}


# --------------------------------------------------------------------------
# Senate
# --------------------------------------------------------------------------
class _LogParser(HTMLParser):
    """Collects headings and paragraph/list text from the Periodical Press floor log."""
    BLOCKS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.blocks: list[tuple[str, str]] = []
        self._stack: list[str] = []
        self._buf: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer", "header"):
            self._skip += 1
        if tag in self.BLOCKS:
            self._flush()
            self._stack.append(tag)
        if tag == "br":
            self._buf.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "footer", "header"):
            self._skip = max(0, self._skip - 1)
        if tag in self.BLOCKS:
            self._flush(tag)

    def handle_data(self, data):
        if not self._skip:
            self._buf.append(data)

    def _flush(self, tag=None):
        text = norm("".join(self._buf))
        self._buf = []
        cur = tag or (self._stack[-1] if self._stack else "p")
        if tag and self._stack and self._stack[-1] == tag:
            self._stack.pop()
        if text:
            self.blocks.append((cur, text))


DATE_HEAD = re.compile(r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
                       r"([A-Z][a-z]+ \d{1,2}, \d{4})$")
SENATE_NOISE = re.compile(r"for reference purposes only|latest floor log|^on the floor$|"
                          r"^page \d|^(previous|next)$|congressional record|^\d+$|room s-\d|"
                          r"washington,? d\.?c\.? \d{5}|\(\d{3}\) ?\d{3}-\d{4}|\d{3}-\d{3}-\d{4}|"
                          r"^(follow us|contact|privacy|accessibility|home)\b", re.I)


def parse_senate_log(html_bytes: bytes) -> list[dict]:
    p = _LogParser()
    p.feed(html_bytes.decode("utf-8", "replace"))
    day, out = None, []
    for tag, text in p.blocks:
        m = DATE_HEAD.match(text)
        if m:
            if day is not None and out:
                break  # only the newest day on the page
            day = dt.datetime.strptime(m.group(2), "%B %d, %Y").date()
            continue
        if day is None or tag.startswith("h") or SENATE_NOISE.search(text) or len(text) < 12:
            continue
        out.append({"day": day.isoformat(), "text": text})
    return out


def senate_time_from_text(text: str, day: dt.date) -> dt.datetime | None:
    m = re.search(r"\b(?:at|convened at|adjourned at|recessed at)\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m", text, re.I)
    if not m or re.search(r"\bwill\b", text, re.I):
        return None
    h, mi = int(m.group(1)) % 12, int(m.group(2) or 0)
    if m.group(3).lower() == "p":
        h += 12
    return dt.datetime(day.year, day.month, day.day, h, mi, tzinfo=EASTERN)


# --------------------------------------------------------------------------
# More Senate context: Daily Press Gallery log, party floor staff, committees
# --------------------------------------------------------------------------
DAILYPRESS_URL = "https://www.dailypress.senate.gov/"
DEMS_FEED_URL = "https://www.democrats.senate.gov/feed"
CLOAKROOM_URL = ("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
                 "?actor=senatecloakroom.bsky.social&limit=40&filter=posts_no_replies")
HEARINGS_URL = "https://www.senate.gov/general/committee_schedules/hearings.xml"
SRC_DP = "Senate Daily Press Gallery"
SRC_DEMS = "Senate Democrats (party floor staff)"
SRC_GOP = "Senate Republican Cloakroom (party floor staff)"
TIME_LEAD = re.compile(r"^(\d{1,2}):(\d{2})\s*([ap])\.?\s?m\.?\s*[:\-–]?\s*(.*)$", re.I)


def parse_dailypress(html_bytes: bytes) -> tuple[str | None, list[dict], list[str]]:
    """Newest day on the page -> (day, timed/wrap-up entries in page order, schedule lines)."""
    p = _LogParser()
    p.feed(html_bytes.decode("utf-8", "replace"))
    day, entries, sched, section = None, [], [], "top"
    for tag, text in p.blocks:
        m = DATE_HEAD.match(text)
        if m:
            if day is not None and (entries or sched):
                break
            day = dt.datetime.strptime(m.group(2), "%B %d, %Y").date()
            section = "top"
            continue
        if day is None or SENATE_NOISE.search(text) or text.lower().startswith("senate floor archives"):
            continue
        if re.fullmatch(r"[*\s]{3,}", text):
            section = "schedule"
            continue
        if re.match(r"^during wrap[- ]?up:?$", text, re.I):
            section = "wrapup"
            continue
        tm = TIME_LEAD.match(text)
        if tm and section != "schedule":
            h, mi = int(tm.group(1)) % 12, int(tm.group(2))
            if tm.group(3).lower() == "p":
                h += 12
            entries.append({"time": (h, mi), "text": norm(tm.group(4)), "details": []})
            section = "log"
            continue
        if len(text) < 6 or re.fullmatch(r"[A-Z][a-z]{2}(Mon|Tue|Wed|Thu|Fri|Sat|Sun)?.*\d{4}", text):
            continue
        if section == "wrapup":
            entries.append({"time": None, "wrap": True, "text": text, "details": []})
        elif section == "log" and entries:
            entries[-1]["details"].append(text)
        else:
            sched.append(text)
    return (day.isoformat() if day else None), entries, sched


def html_lines(fragment: str) -> list[str]:
    p = _LogParser()
    p.feed(fragment or "")
    out = []
    for _, t in p.blocks:
        t = norm(t.replace("\xa0", " "))
        if t and t not in out:
            out.append(t)
    return out


def parse_dems_feed(rss: bytes) -> list[dict]:
    out = []
    try:
        root = ET.fromstring(rss)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        title = norm(it.findtext("title") or "")
        m = re.search(r"(?:for|for the week of)\s+(?:[A-Za-z]+,\s+)?([A-Z][a-z]+ \d{1,2}, \d{4})", title)
        try:
            day = dt.datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat() if m else None
        except ValueError:
            day = None
        pub = None
        try:
            pub = dt.datetime.strptime(norm(it.findtext("pubDate") or "")[:25].strip(), "%a, %d %b %Y %H:%M:%S")
            pub = pub.replace(tzinfo=EASTERN).isoformat()
        except ValueError:
            pass
        kind = "wrapup" if title.lower().startswith("wrap up") else "schedule" if title.lower().startswith("schedule") else ""
        out.append({"title": title, "day": day, "kind": kind, "pub": pub, "link": norm(it.findtext("link") or ""),
                    "lines": html_lines(it.findtext("description") or "")})
    return out


def parse_cloakroom(js: bytes) -> list[dict]:
    try:
        data = json.loads(js)
    except Exception:
        return []
    out = []
    for f in data.get("feed", []):
        post = f.get("post", {})
        rec = post.get("record", {})
        text, created = norm(rec.get("text", "")), rec.get("createdAt", "")
        if not text or f.get("reason"):  # skip reposts
            continue
        try:
            ts = dt.datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(EASTERN)
        except ValueError:
            continue
        rkey = post.get("uri", "").rsplit("/", 1)[-1]
        out.append({"ts": ts.isoformat(), "text": text, "id": rkey,
                    "url": f"https://bsky.app/profile/senatecloakroom.bsky.social/post/{rkey}"})
    return out


def parse_hearings(xml_bytes: bytes, today: dt.date, days: int = 7) -> list[dict]:
    root = xml_root(xml_bytes)
    out = []
    for m in root.iter("meeting"):
        g = lambda t: norm(m.findtext(t) or "")
        if not g("committee"):  # a quiet day is one placeholder: "No committee hearings scheduled"
            continue
        try:
            d = dt.date.fromisoformat(g("date_iso_8601")[:10]) if g("date_iso_8601") else \
                dt.datetime.strptime(g("date")[:11], "%d-%b-%Y").date()
        except ValueError:
            continue
        if not (today <= d <= today + dt.timedelta(days=days)):
            continue
        docs = []
        for a in m.iter("AssociatedDocument"):
            pre, num = a.get("document_prefix", ""), a.get("document_num", "")
            if pre and num:
                docs.append(f"{pre} {num}")
        matter = g("matter")
        out.append({"id": g("identifier"), "day": d.isoformat(), "time": g("time"), "committee": g("committee"),
                    "type": g("type"), "room": g("room"), "matter": matter, "docs": docs,
                    "refs": bill_refs(" ".join(docs) + " " + matter), "video": g("video_url"),
                    "nomination": bool(re.search(r"nominat", matter, re.I)),
                    "markup": bool(re.search(r"business meeting|markup|mark-up", matter + " " + g("type"), re.I))})

    def clock(t: str) -> dt.time:
        try:
            return dt.datetime.strptime(t, "%I:%M %p").time()
        except ValueError:
            return dt.time(0)
    out.sort(key=lambda x: (x["day"], clock(x["time"])))
    return out



def parse_senate_menu(xml_bytes: bytes) -> list[dict]:
    root = xml_root(xml_bytes)
    year = int(root.findtext("congress_year") or now_et().year)
    out = []
    for v in root.iter("vote"):
        num = int((v.findtext("vote_number") or "0").lstrip("0") or 0)
        q = v.find("question")
        question = norm("".join(q.itertext())) if q is not None else ""
        issue, result = norm(v.findtext("issue") or ""), norm(v.findtext("result") or "")
        eb = v.find("en_bloc")
        if eb is not None:
            ms = list(eb.iter("matter"))
            issue = ", ".join(norm(m.findtext("issue") or "") for m in ms)[:120]
            question = "En bloc: " + (norm(ms[0].findtext("question") or "") if ms else "")
            result = norm(ms[0].findtext("result") or "") if ms else ""
        try:
            day = dt.datetime.strptime(f"{norm(v.findtext('vote_date'))}-{year}", "%d-%b-%Y").date()
        except ValueError:
            continue
        if session_year(day) < year:  # the list's year is the session's; it can run into Jan 1-2 of the next
            day = day.replace(year=year + 1)
        out.append({"num": num, "day": day.isoformat(), "issue": issue, "question": question,
                    "result": result, "title": norm(v.findtext("title") or ""),
                    "yeas": int(v.findtext("vote_tally/yeas") or 0),
                    "nays": int(v.findtext("vote_tally/nays") or 0)})
    return out


def parse_senate_vote(xml_bytes: bytes) -> dict:
    root = xml_root(xml_bytes)
    g = lambda tag: norm(root.findtext(tag) or "")
    party: dict[str, dict] = {}
    for m in root.iter("member"):
        p = norm(m.findtext("party") or "?")
        cast = norm(m.findtext("vote_cast") or "").lower()
        d = party.setdefault(p, {"y": 0, "n": 0, "nv": 0})
        if cast in ("yea", "guilty"):
            d["y"] += 1
        elif cast in ("nay", "not guilty"):
            d["n"] += 1
        else:
            d["nv"] += 1
    ts = None
    m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4}),?\s+(\d{1,2}:\d{2}\s*[AP]M)", g("vote_date"))
    if m:
        try:
            ts = dt.datetime.strptime(f"{m.group(1)} {m.group(2)}", "%B %d, %Y %I:%M %p").replace(
                tzinfo=EASTERN).isoformat()
        except ValueError:
            ts = None
    return {"question_text": g("vote_question_text"), "doc_text": g("vote_document_text"),
            "majority": g("majority_requirement"), "result_text": g("vote_result_text"),
            "party": party, "ts": ts}


# --------------------------------------------------------------------------
# The engine: refresh everything, build the feed
# --------------------------------------------------------------------------
class Engine:
    def __init__(self, data_dir: Path, days_back: int, fixed_date: dt.date | None):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.f = Fetcher(data_dir / "cache")
        self.state_path = data_dir / "state.json"
        self.state = {"senate_seen": {}}
        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text())
            except Exception:
                pass
        self.days_back = days_back
        self.fixed_date = fixed_date
        self.feed: dict = {"house": [], "senate": [], "votes": [], "status": {}}
        self.good: dict[str, str] = {}     # part -> when it was last loaded successfully
        self.notes: dict[str, str] = {}    # source url -> what failed, for the page's red note
        self.failed: set[str] = set()      # parts showing their last good copy after this refresh
        self.lost_days: set[str] = set()   # House days whose log couldn't be loaded this refresh
        self.lock = threading.Lock()
        self.titles: dict[str, str] = {}   # "119HR1234" -> title
        self.rules: dict[str, str] = {}    # "119HRES900" -> "H.R. 1234"
        self.bills: dict[str, dict] = {}   # "119HR1234" -> full bill page data
        self.live_path = data_dir / "bill_live.json"
        self.bill_live: dict[str, dict] = {}
        if self.live_path.exists():
            try:
                self.bill_live = json.loads(self.live_path.read_text())
            except Exception:
                self.bill_live = {}
        self.upgrade_saved_keys()

    def upgrade_saved_keys(self):
        """Older versions saved bills as "HR1", with no Congress. File each entry under the Congress of its date."""
        moved: dict[str, set] = {}
        for old in [k for k in self.bill_live if BILL_CANON.match(k)]:
            for i, it in self.bill_live.pop(old).items():
                new = bill_key(old, congress_of(it["ts"]))
                self.bill_live.setdefault(new, {}).setdefault(i, it)
                moved.setdefault(old, set()).add(new)
        names = self.state.get("floor_names", {})
        for old in [k for k in names if BILL_CANON.match(k)]:
            name = names.pop(old)
            if len(moved.get(old, ())) == 1:  # otherwise there's no telling whose name it was
                names.setdefault(*moved[old], name)

    # ---- House ------------------------------------------------------------
    def learn_rules(self, items: list[dict]):
        """Learn which H.Res. are "rules" and for what."""
        for it in items:
            tgt = rule_target(it["text"])
            if tgt:
                for r in bill_refs(it["text"]):
                    if canon(r).startswith("HRES"):
                        self.rules[bill_key(r, congress_of(it["ts"]))] = tgt

    def house(self) -> tuple[list[dict], str | None]:
        today = self.fixed_date or now_et().date()
        days_found, items = [], []
        lost: dict[dt.date, str] = {}
        for back in range(0, 21):
            d = today - dt.timedelta(days=back)
            url = HOUSE_FLOOR_URL.format(ymd=f"{d:%Y%m%d}")
            data = self.f.get(url, immutable=(back > 1))
            if not data:
                if url in self.f.errors:  # a day without a session is a plain 404, not an error
                    lost[d] = url
                continue
            try:
                day_items = parse_house_floor(data, d)
            except ET.ParseError as e:
                self.f.bad(url, f"unreadable: {e}")
                lost[d] = url
                continue
            if not day_items:
                continue
            days_found.append(d)
            items.extend(day_items)
            if len(days_found) >= self.days_back:
                break
        latest = max(days_found).isoformat() if days_found else None
        self.lost_days = {d.isoformat() for d in lost}
        # The newest log couldn't be loaded: say so, and never go back to an older day than we already show.
        if lost and (not latest or max(lost).isoformat() > latest):
            url = lost[max(lost)]
            shown = (self.feed.get("status") or {}).get("house_day")
            if self.feed.get("house") and shown and (latest or "") < shown:
                raise SourceDown(url, self.f.errors[url])
            self.keep("house", "House data", url, self.f.errors[url])
        self.learn_rules(items)

        # Fetch the roll calls referenced in the log (in parallel, cached forever).
        rolls = {}
        wanted = []
        for it in items:
            out = vote_outcome(it["text"])
            it["vote"] = out
            if out and out.get("roll"):
                wanted.append((session_year(day_of(it["ts"])), out["roll"]))
        with cf.ThreadPoolExecutor(6) as ex:
            futs = {ex.submit(self.f.get, HOUSE_ROLL_URL.format(year=y, num=n), True): (y, n)
                    for y, n in set(wanted)}
            for fu in futs:
                data = fu.result()
                if data:
                    try:
                        rolls[futs[fu]] = parse_house_roll(data)
                    except ET.ParseError as e:
                        y, n = futs[fu]
                        self.f.bad(HOUSE_ROLL_URL.format(year=y, num=n), f"unreadable: {e}")

        for it in items:
            hint = ""
            v = it.get("vote")
            year, congress = session_year(day_of(it["ts"])), congress_of(it["ts"])
            roll = rolls.get((year, v["roll"])) if v and v.get("roll") else None
            if roll:
                v.update({k: roll[k] for k in ("party", "question", "title", "measure", "yeas", "nays")})
                v["result"] = roll["result"] or v.get("result", "")
                v["url"] = HOUSE_ROLL_PAGE.format(year=year, num=roll["roll"])
                if roll["measure"]:
                    it["refs"] = [roll["measure"]] + [r for r in it["refs"] if r != roll["measure"]]
                    # Only the bill's own votes carry the bill's title (not amendments or rules).
                    if roll["title"] and not re.search(r"amendment|providing for consideration",
                                                       roll["title"] + roll["question"], re.I):
                        self.titles.setdefault(bill_key(roll["measure"], congress), roll["title"])
                hint = roll["question"]
            it.update(classify("house", it["text"], hint))
            # A vote "on agreeing to the resolution" about a RULE is procedural, not final.
            target = None
            for r in it["refs"]:
                target = self.rules.get(bill_key(r, congress), target)
            if not target and roll:
                target = rule_target(roll["title"])
            if target and it["kind"] == "final":
                it.update({"kind": "procedural", "badge": KINDS["procedural"], "label": "Adopting the rule",
                           "explain": f"Approves the ground rules for debating {target}. Not the vote on "
                                      f"{target} itself; that comes later."})
            if target and it["kind"] in ("procedural", "debate") and "previous question" in it["text"].lower():
                it["explain"] = it["explain"].replace("Not a vote on the bill.",
                                                      f"Not a vote on {target} itself.")
            if target:
                it["about"] = target
            mark_pending(it)
        items.sort(key=lambda x: x["ts"], reverse=True)
        return items, latest

    # ---- Senate -----------------------------------------------------------
    FIRST_VOTE_BY = 45  # days into a session after which a missing vote list is a failure

    def vote_list(self, c: int, s: int) -> tuple[str, list[dict] | None, list[dict]]:
        """One session's roll calls -> (url, the votes or None if there's no list, its rows in the previous feed)."""
        url = SENATE_MENU_URL.format(c=c, s=s)
        data = self.f.get(url, ttl=45)
        votes = None
        if data:
            try:
                votes = parse_senate_menu(data)
            except ET.ParseError as e:
                self.f.bad(url, f"unreadable: {e}")
        # The list only ever grows during a session, so losing it means the source failed.
        old = [v for v in self.feed.get("votes", []) if v["id"].startswith(f"s-vote-{c}-{s}-")]
        if not votes and old:
            self.f.errors.setdefault(url, "the vote list is missing")
            votes = None
        return url, votes, old

    def senate(self) -> tuple[list[dict], list[dict], str | None]:
        today = self.fixed_date or now_et().date()
        c, s = congress_session(today)
        items: list[dict] = []
        seen = self.state.setdefault("senate_seen", {})
        log_day = None

        # The press gallery page sometimes serves an older day, and senate.gov sometimes refuses
        # requests. So keep every entry ever seen, per day, and never move backwards.
        store = self.state.setdefault("senate_log", {})
        data = self.f.get(SENATE_LOG_URL, ttl=45)
        if data:
            for e in parse_senate_log(data):
                lst = store.setdefault(e["day"], [])
                if e["text"] not in lst:
                    lst.append(e["text"])
        for old in sorted(store)[:-10]:
            del store[old]
        if store:
            log_day = max(store)
            entries = [{"day": log_day, "text": t} for t in store[log_day]]
            prior = [d for d in sorted(store) if d < log_day]
            if prior and not any(classify("senate", t)["kind"] == "schedule" for t in store[log_day]):
                carry = []
                for t in store[prior[-1]]:
                    if classify("senate", t)["kind"] == "schedule" and "will convene" not in t.lower() \
                            or (carry and re.match(r"^(Motion|Adoption|Passage|Confirmation|Cloture)", t)):
                        carry.append(t)
                self.carryover = [{"day": prior[-1], "text": t} for t in carry]
                self.carry_source = "previous day's Senate press gallery log"
            else:
                self.carryover = []
            first_poll = self.state.setdefault("senate_first_poll", {})
            prev = None
            for i, e in enumerate(entries):
                d = dt.date.fromisoformat(e["day"])
                first_poll.setdefault(e["day"], now_et().isoformat())
                key = f"s-log-{e['day']}-" + hashlib.sha1(e["text"].encode()).hexdigest()[:10]
                if key not in seen:
                    seen[key] = now_et().isoformat()
                ts = senate_time_from_text(e["text"], d)
                approx = ts is None
                if ts is None:
                    # The log has no timestamps. Entries already there when we first looked get
                    # slotted in page order; later ones get the time we first saw them.
                    first = dt.datetime.fromisoformat(seen[key])
                    backfill = first <= dt.datetime.fromisoformat(first_poll[e["day"]]) + dt.timedelta(seconds=90)
                    base = prev or dt.datetime(d.year, d.month, d.day, 9, 30, tzinfo=EASTERN)
                    ts = base + dt.timedelta(minutes=1) if (backfill or first.date() != d) else \
                        max(first, base + dt.timedelta(seconds=1))
                prev = ts
                it = {"id": key, "chamber": "senate", "ts": ts.isoformat(), "approx": approx,
                      "text": e["text"], "refs": bill_refs(e["text"]), "vote": vote_outcome(e["text"])}
                it.update(classify("senate", e["text"]))
                mark_pending(it)
                items.append(it)

        # The Daily Press Gallery log is timestamped and more complete: prefer it when it's current.
        dp_sched: list[str] = []
        dp_store = self.state.setdefault("dp_log", {})
        dp_data = self.f.get(DAILYPRESS_URL, ttl=45)
        if dp_data:
            try:
                dday, dentries, dsched = parse_dailypress(dp_data)
            except Exception:
                dday, dentries, dsched = None, [], []
            if dday and dentries:
                dp_store[dday] = {"entries": dentries, "sched": dsched}
        for old in sorted(dp_store)[:-5]:
            del dp_store[old]
        if dp_store and (not log_day or max(dp_store) >= log_day):
            dday = max(dp_store)
            d = dt.date.fromisoformat(dday)
            dentries, dp_sched = dp_store[dday]["entries"], dp_store[dday]["sched"]
            items, last_ts = [], None
            for i, e in enumerate(dentries):
                if e["time"]:
                    ts = dt.datetime(d.year, d.month, d.day, *e["time"], tzinfo=EASTERN)
                    last_ts = ts
                else:  # wrap-up lines: just before the timed entry above them
                    nxt = next((x for x in dentries[i:] if x["time"]), None)
                    base = last_ts or (dt.datetime(d.year, d.month, d.day, *nxt["time"], tzinfo=EASTERN) if nxt
                                       else dt.datetime(d.year, d.month, d.day, 18, tzinfo=EASTERN))
                    ts = base - dt.timedelta(seconds=30 + i)
                key = f"s-dp-{dday}-" + hashlib.sha1(e["text"].encode()).hexdigest()[:10]
                it = {"id": key, "chamber": "senate", "ts": ts.isoformat(), "text": e["text"], "source": SRC_DP,
                      "notes": e["details"], "refs": bill_refs(e["text"]), "vote": vote_outcome(e["text"])}
                it.update(classify("senate", e["text"]))
                if e.get("wrap"):
                    it["wrap"] = True
                    if it["kind"] in ("routine", "info", "schedule"):
                        it.update({"kind": "info", "badge": KINDS["info"], "label": "Wrap-up"})
                    it["explain"] = (it["explain"] + " Done during the end-of-day wrap-up, usually by unanimous consent.").strip()
                mark_pending(it)
                items.append(it)
            log_day = dday

        # Roll-call votes for the whole session (one file), detail for recent ones.
        votes = []
        menu_url, menu_votes, old_votes = self.vote_list(c, s)
        start = dt.date(session_year(today), 1, 3)
        if not menu_votes and not old_votes:
            if (today - start).days < self.FIRST_VOTE_BY:
                # A new session has no list, or an empty one, until its first vote. That's no failure:
                # show the last session's votes, the newest there are, until then.
                if self.f.errors.get(menu_url, "").startswith("unreadable"):
                    self.f.errors.pop(menu_url)
                c, s = congress_session(start - dt.timedelta(days=1))
                menu_url, menu_votes, old_votes = self.vote_list(c, s)
            elif menu_votes is None:
                self.f.errors.setdefault(menu_url, "HTTP 404")
        recent_cut = (today - dt.timedelta(days=max(7, self.days_back * 2))).isoformat()
        # With every Senate source down there is nothing new to show: keep the whole Senate feed as it was.
        sources = {SENATE_LOG_URL: data, DAILYPRESS_URL: dp_data, menu_url: menu_votes}
        down = [u for u in sources if u in self.f.errors]
        if down and not any(got for u, got in sources.items() if u not in down):
            if self.feed.get("senate"):
                raise SourceDown(down[-1], self.f.errors[down[-1]])
            self.keep("senate", "Senate data", down[-1], self.f.errors[down[-1]])
        if menu_votes is None and old_votes:
            self.keep("senate_votes", "Senate votes", menu_url, self.f.errors[menu_url])
            votes = [{k: v for k, v in row.items() if k != "notes"} for row in old_votes]  # notes are re-added below
            show_day = max([d for d in (log_day, max(v["ts"][:10] for v in votes)) if d])
            if log_day and show_day > log_day:
                items = []
            items += [v for v in votes if v["ts"][:10] >= show_day]
            log_day = show_day
        elif menu_votes is not None:
            self.good["senate_votes"] = now_et().isoformat()
            detail = {}
            recent = [v for v in menu_votes if v["day"] >= recent_cut]
            with cf.ThreadPoolExecutor(6) as ex:
                # A recorded vote never changes, so each one is downloaded once.
                futs = {ex.submit(self.f.get, SENATE_VOTE_URL.format(c=c, s=s, n=v["num"]), True): v["num"]
                        for v in recent}
                for fu in futs:
                    d = fu.result()
                    if d:
                        try:
                            detail[futs[fu]] = parse_senate_vote(d)
                        except ET.ParseError as e:
                            self.f.bad(SENATE_VOTE_URL.format(c=c, s=s, n=futs[fu]), f"unreadable: {e}")
            vote_days = [v["day"] for v in menu_votes if v["day"] <= today.isoformat()]
            show_day = max([d for d in (log_day, max(vote_days, default=None)) if d], default=today.isoformat())
            if log_day and show_day > log_day:
                items = []  # the log hasn't caught up to today's votes yet
            # Votes whose detail file hasn't come through yet get slotted just after the previous vote.
            known = {v["num"]: detail[v["num"]]["ts"] for v in menu_votes if detail.get(v["num"], {}).get("ts")}
            for v in sorted(menu_votes, key=lambda x: x["num"]):
                if v["num"] not in known:
                    prev = [known[n] for n in known if n < v["num"] and known[n][:10] == v["day"]]
                    if prev:
                        t = dt.datetime.fromisoformat(max(prev)) + dt.timedelta(minutes=1)
                        detail.setdefault(v["num"], {})["ts_guess"] = t.isoformat()
            for v in menu_votes:
                det = detail.get(v["num"], {})
                text = v["title"] or v["question"]
                cls = classify("senate", f"{v['question']} {v['issue']}", det.get("question_text", ""))
                ts = det.get("ts") or det.get("ts_guess") or f"{v['day']}T12:00:{v['num'] % 60:02d}-05:00"
                vote = {"result": v["result"], "yeas": v["yeas"], "nays": v["nays"], "num": v["num"],
                        "question": v["question"], "title": v["title"], "measure": v["issue"],
                        "party": det.get("party", {}), "majority": det.get("majority", ""),
                        "url": SENATE_VOTE_PAGE.format(c=c, s=s, n=v["num"])}
                row = {"id": f"s-vote-{c}-{s}-{v['num']}", "chamber": "senate", "ts": ts,
                       "approx": not det.get("ts"), "text": text, "refs": bill_refs(v["issue"]) or [v["issue"]],
                       "vote": vote, "is_roll": True, **cls}
                if det.get("majority") and det["majority"] not in ("1/2",) \
                        and not re.search(r"60|two-thirds", row["explain"]):
                    row["explain"] = (row["explain"] + f" Needs {det['majority']}.").strip()
                votes.append(row)
                if v["day"] >= show_day:
                    items.append(row)
            log_day = show_day
        self.state_path.write_text(json.dumps(self.state))
        by_tally = {(r["ts"][:10], r["vote"]["yeas"], r["vote"]["nays"]): r for r in votes}
        kept = []
        for i in items:
            key = (i["ts"][:10], (i.get("vote") or {}).get("yeas"), (i.get("vote") or {}).get("nays"))
            if not i.get("is_roll") and i.get("vote") and key in by_tally:
                roll = by_tally[key]
                if i.get("notes"):
                    roll["notes"] = i["notes"]
                if i.get("source") == SRC_DP and roll.get("approx", True):
                    roll["ts"], roll["approx"] = i["ts"], False   # the press log has the real time
                continue
            kept.append(i)
        items = kept
        rolls_today = [r for r in items if r.get("is_roll")]
        kept = []
        for i in items:
            if not i.get("is_roll") and re.search(r"\bbegan (a )?(roll call )?vot(e|ing)\b|\bnow voting\b", i["text"], re.I):
                t = dt.datetime.fromisoformat(i["ts"])
                match = [r for r in rolls_today if dt.timedelta(0) <= dt.datetime.fromisoformat(r["ts"]) - t <= dt.timedelta(minutes=120)]
                if match:
                    r = min(match, key=lambda r: r["ts"])
                    r.setdefault("notes", []).insert(0, f"Voting began {t.strftime('%-I:%M %p')}.")
                    continue
                i.update({"kind": "debate", "badge": KINDS["debate"], "label": "Vote under way",
                          "explain": "A roll call vote is open; the result will appear here when it's announced."})
                i.pop("pending", None)
            kept.append(i)
        items = kept
        show = log_day or today.isoformat()
        items += self.party_items(show, items, votes)
        sched_lines = self.dem_schedule(show) or dp_sched
        if sched_lines:
            self.carryover = [{"day": show, "text": t} for t in sched_lines]
            self.carry_source = SRC_DEMS if self.dem_schedule(show) else SRC_DP
        done_items = [((i.get("text", "") + " " + ((i.get("vote") or {}).get("question") or "")).lower(),
                       {canon(r) for r in i.get("refs", [])}) for i in items if i.get("vote")]
        steps = [("waive", r"waive"), ("adoption", r"adoption of|on the amendment|amdt"), ("cloture", r"cloture"),
                 ("passage", r"passage|on passage"), ("confirmation", r"confirm")]
        for i, e in enumerate(getattr(self, "carryover", [])):
            d = dt.date.fromisoformat(log_day) if log_day else today
            low = e["text"].lower()
            line_refs = {canon(r) for r in bill_refs(e["text"])}
            done = not low.startswith("at ") and any(
                k in low[:40] and re.search(p, t) and (not line_refs or line_refs & refs)
                for k, p in steps for t, refs in done_items)
            it = {"id": "s-carry-" + hashlib.sha1(e["text"].encode()).hexdigest()[:10], "chamber": "senate",
                  "ts": dt.datetime(d.year, d.month, d.day, 0, 0, i, tzinfo=EASTERN).isoformat(),
                  "approx": True, "carry": True, "done": done, "text": e["text"], "refs": bill_refs(e["text"]), "vote": None,
                  "kind": "schedule", "badge": KINDS["schedule"], "label": "Expected today",
                  "explain": "", "source": getattr(self, "carry_source", "Senate press gallery log")}
            items.append(it)
        items.sort(key=lambda x: x["ts"], reverse=True)
        return items, votes, log_day



    # ---- Party floor staff + committees -----------------------------------
    def _dems(self) -> list[dict]:
        if not hasattr(self, "_dems_cache"):
            data = self.f.get(DEMS_FEED_URL, ttl=240)
            self.f.errors.pop(DEMS_FEED_URL, None)
            self._dems_cache = parse_dems_feed(data) if data else []
        return self._dems_cache

    def dem_schedule(self, day: str) -> list[str]:
        for it in self._dems():
            if it["kind"] == "schedule" and it["day"] == day:
                lines = [l for l in it["lines"] if not re.match(r"^(schedule for|senate schedule)", l, re.I)]
                return lines[:25]
        return []

    def party_items(self, day: str, existing: list[dict], votes: list[dict]) -> list[dict]:
        out = []
        tallies = {(r["ts"][:10], r["vote"]["yeas"], r["vote"]["nays"]) for r in votes}
        tallies |= {(i["ts"][:10], i["vote"].get("yeas"), i["vote"].get("nays")) for i in existing
                    if i.get("vote") and i["vote"].get("yeas") is not None}
        seen_text = " ".join(i.get("text", "") + " " + " ".join(i.get("notes", [])) for i in existing).lower()
        seen_refs = {canon(r) for i in existing for r in bill_refs(i.get("text", ""))}
        seen_cal = set(re.findall(r"#\s?(\d+)", seen_text))

        def covered(text):
            refs = {canon(r) for r in bill_refs(text)}
            cals = set(re.findall(r"#\s?(\d+)", text))
            return (refs and refs <= seen_refs) or (cals and cals <= seen_cal) or text.lower()[:60] in seen_text

        # Senate Democrats' end-of-day wrap-up: voice votes and consent agreements
        for it in self._dems():
            if it["kind"] != "wrapup" or it["day"] != day:
                continue
            section = ""
            for i, line in enumerate(it["lines"]):
                low = line.lower()
                if len(line) < 40 and not bill_refs(line) and not re.search(r"\d", line):
                    section = low
                    continue
                if "roll call" in section or low.startswith("wrap up for"):
                    continue
                v = vote_outcome(line)
                if v and (day, v.get("yeas"), v.get("nays")) in tallies:
                    continue
                if covered(line):
                    continue
                row = {"id": "s-dem-" + hashlib.sha1(line.encode()).hexdigest()[:10], "chamber": "senate",
                       "ts": (dt.datetime.fromisoformat(it["pub"]) - dt.timedelta(seconds=i)).isoformat() if it["pub"]
                       else f"{day}T18:00:00-05:00", "approx": True, "text": line, "source": SRC_DEMS,
                       "link": it["link"], "refs": bill_refs(line), "vote": v, "wrap": True}
                row.update(classify("senate", line + " " + section))
                row["explain"] = (row["explain"] + " Done during the end-of-day wrap-up, usually by unanimous consent.").strip()
                if row["kind"] in ("routine", "info"):
                    row.update({"kind": "info", "badge": KINDS["info"], "label": "Wrap-up"})
                mark_pending(row)
                out.append(row)

        # Republican cloakroom posts on Bluesky
        data = self.f.get(CLOAKROOM_URL, ttl=90)
        self.f.errors.pop(CLOAKROOM_URL, None)
        for p in (parse_cloakroom(data) if data else []):
            if p["ts"][:10] != day:
                continue
            v = vote_outcome(p["text"])
            if v and (day, v.get("yeas"), v.get("nays")) in tallies:
                continue
            if covered(p["text"]):
                continue
            row = {"id": "s-gop-" + p["id"], "chamber": "senate", "ts": p["ts"], "text": p["text"],
                   "source": SRC_GOP, "link": p["url"], "refs": bill_refs(p["text"]), "vote": v}
            row.update(classify("senate", p["text"]))
            mark_pending(row)
            out.append(row)
        return out

    def committees(self) -> list[dict]:
        today = self.fixed_date or now_et().date()
        data = self.f.get(HEARINGS_URL, ttl=1800)
        if not data:
            raise SourceDown(HEARINGS_URL, self.f.errors.get(HEARINGS_URL, "HTTP 404"))
        try:
            return parse_hearings(data, today)
        except ET.ParseError as e:
            self.f.bad(HEARINGS_URL, f"unreadable: {e}")
            raise SourceDown(HEARINGS_URL, f"unreadable: {e}")

    # ---- Bills ------------------------------------------------------------
    def build_bills(self, items: list[dict]) -> dict:
        today = self.fixed_date or now_et().date()
        c, _ = congress_session(today)
        recent_cut = (today - dt.timedelta(days=14)).isoformat()
        targets: set[str] = set()
        for it in items:
            it["bill_keys"] = item_keys(it)
            for k in it["bill_keys"]:
                targets.add(k)
                # Only floor items go into the bill's live timeline (the votes table has the whole session).
                if it["ts"][:10] >= recent_cut:
                    slim = {f: it[f] for f in SLIM if f in it}
                    self.bill_live.setdefault(k, {})[it["id"]] = slim
        for k in list(self.bill_live):
            if len(self.bill_live[k]) > 400:
                keep = sorted(self.bill_live[k].values(), key=lambda x: x["ts"])[-400:]
                self.bill_live[k] = {x["id"]: x for x in keep}
        self.live_path.write_text(json.dumps(self.bill_live))

        wanted = targets | set(self.bill_live)
        infos: dict[str, dict] = {}

        def load(k):
            bc, t, n = BILL_KEY.match(k).groups()
            # Little happens to a bill once its Congress is over (it may still be signed), so check daily.
            data = self.f.get(BILLSTATUS_URL.format(c=bc, t=t.lower(), n=n), ttl=(3 if int(bc) == c else 24) * 3600,
                              stale=30 * 86400)  # an old history beats a blank bill page
            if not data:
                return k, {}
            try:
                return k, parse_billstatus(data)
            except ET.ParseError:
                return k, {}
        with cf.ThreadPoolExecutor(8) as ex:
            for k, info in ex.map(load, sorted(wanted)):
                infos[k] = info
        # A few bills GovInfo can't serve yet aren't worth showing; most of them failing is.
        down = [u for u in self.f.errors if "govinfo.gov" in u]
        for url in down[1:] if len(down) * 2 > len(wanted) else down:
            self.f.errors.pop(url, None)

        # Rules (H.Res.) point at the bill they set up; fold their history into that bill.
        rule_of: dict[str, str] = {}
        for k, info in infos.items():
            tgt = rule_target(info.get("official", "") or info.get("display", ""))
            bc, t, _ = BILL_KEY.match(k).groups()
            if t == "HRES" and tgt:
                rule_of[k] = bill_key(tgt, bc)
        for k, tgt in list(self.rules.items()):
            rule_of.setdefault(k, bill_key(tgt, BILL_KEY.match(k).group(1)))
        rule_of = {k: tgt for k, tgt in rule_of.items() if tgt}

        fnames = self.state.setdefault("floor_names", {})
        for it in items:
            for k, n in floor_names(it.get("text", "")).items():
                fnames[bill_key(k, congress_of(it["ts"]))] = n
        names, aka = {}, {}
        for k in wanted:
            info = infos.get(k, {})
            name = info.get("short") or plain_name(info.get("display") or info.get("official") or "")
            if fnames.get(k) and fnames[k].lower() != (name or "").lower():
                # The floor uses the name the bill goes by now (e.g. a shell bill carrying a new text).
                if name:
                    aka[k] = name
                name = fnames[k]
            if not name:
                live_titles = [x.get("title") for x in self.bill_live.get(k, {}).values() if x.get("title")]
                name = live_titles[-1] if live_titles else ""
            names[k] = name
        for k, tgt in rule_of.items():
            if k in names:
                names[k] = f"Rule for {bill_display(tgt)}" + (f" ({names[tgt]})" if names.get(tgt) else "")

        bills = {}
        for k in wanted:
            info = infos.get(k, {})
            live = list(self.bill_live.get(k, {}).values())
            for rk, tgt in rule_of.items():
                if tgt == k:
                    live += list(self.bill_live.get(rk, {}).values())
            live_keys = set()
            for x in live:
                v = x.get("vote") or {}
                if v.get("roll"):
                    live_keys.add(("H", v["roll"]))
                if v.get("num"):
                    live_keys.add(("S", v["num"]))
                if x["chamber"] == "house":
                    live_keys.add(("T", x["ts"][:19]))
            hist = billstatus_items(k, info)
            for rk, tgt in rule_of.items():
                if tgt == k and rk in infos:
                    hist += [dict(h, about=bill_display(rk) + " (the rule for this bill)")
                             for h in billstatus_items(rk, infos[rk]) if h["kind"] not in ("stage",)]
            for h in hist:
                if h.get("vote_key") in live_keys or ("T", h["ts"][:19]) in live_keys:
                    continue
                live.append(h)
            uniq = {x["id"]: x for x in live}
            timeline = sorted(uniq.values(), key=lambda x: x["ts"], reverse=True)
            for x in timeline:
                x.pop("vote_key", None)

            bc, t, n = BILL_KEY.match(k).groups()
            bc = int(bc)
            cg = f"https://www.congress.gov/bill/{ordinal(bc)}-congress/{CG_TYPE[t]}/{n}"
            links = [{"title": "Congress.gov: status, text, cosponsors", "url": cg, "kind": "Official"},
                     {"title": "Bill text", "url": cg + "/text", "kind": "Official"},
                     {"title": "GovTrack: plain-language overview and prognosis",
                      "url": f"https://www.govtrack.us/congress/bills/{bc}/{t.lower()}{n}", "kind": "Analysis"}]
            links += [dict(x) for x in info.get("cbo", [])]
            links += [r for r in (report_link(x) for x in info.get("reports", [])) if r]
            if t == "HRES" and k in rule_of:
                links.append({"title": f"This is the rule for {bill_display(rule_of[k])}", "url": f"#bill-{rule_of[k].lower()}",
                              "kind": "Related"})

            news = []
            active = any(x["ts"][:10] >= recent_cut for x in timeline)
            # Once the next Congress starts, "H.R. 1" in the news is a different bill: search by name only.
            search = [bill_display(k)] if bc == c else []
            if names[k] and len(names[k]) < 90 and not names[k].lower().startswith(("to ", "a bill", "providing")):
                search.append(names[k])
            if active and search and t != "HRES":
                q = " OR ".join(f'"{x}"' for x in search)
                url = NEWS_URL.format(q=urllib.parse.quote(q + " when:30d"))
                rss = self.f.get(url, ttl=2 * 3600, stale=2 * 86400)
                news = [x for x in (parse_news(rss) if rss else [])
                        if not x["date"] or x["date"] >= congress_start(bc).isoformat()]
                self.f.errors.pop(url, None)

            bills[k] = {"key": k, "ref": bill_display(k), "name": names[k], "aka": aka.get(k, ""),
                        "congress": bc, "congress_name": ordinal(bc),
                        "official": info.get("official", ""), "sponsor": info.get("sponsor", ""),
                        "policy": info.get("policy", ""), "introduced": info.get("introduced", ""),
                        "summary": info.get("summary", "")[:1500], "links": links, "news": news,
                        "rule_for": bill_display(rule_of[k]) if k in rule_of else "",
                        "rule_for_key": rule_of.get(k, ""),
                        "timeline": timeline, "history_loaded": bool(info)}
        self.bills = bills
        return {k: {"ref": b["ref"] + ("" if b["congress"] == c else f" ({b['congress_name']})"),
                    "name": b["name"]} for k, b in bills.items()}

    # ---- Assemble ---------------------------------------------------------
    def now_line(self, items: list[dict]) -> dict:
        out = self._now(items)
        nxt = next((i for i in items[:12] if i["kind"] == "schedule"), None)
        if nxt and nxt["text"] not in out["text"] and nxt["ts"] >= out.get("ts", ""):
            out["next"] = nxt["text"]
        return out

    def _now(self, items: list[dict]) -> dict:
        if not items:
            return {"text": "No floor activity found yet.", "kind": "routine"}
        latest = items[0]
        low = latest["text"].lower()
        if re.search(r"do now recess|\brecessed\b|stands in recess", low):
            return {"text": "In recess. " + latest["text"], "kind": "routine", "ts": latest["ts"]}
        if re.search(r"\badjourn(ed)?\b", low) and "motion to adjourn" not in low:
            sched = next((i for i in items if i["kind"] == "schedule"), None)
            return {"text": "Adjourned. " + (sched["text"] if sched else latest["text"]), "kind": "routine"}
        for it in items[:25]:
            if it.get("wrap") or "party floor staff" in it.get("source", ""):
                continue
            if it["kind"] in ("debate", "final", "procedural", "amendment"):
                return {"text": it["text"], "kind": it["kind"], "label": it["label"], "explain": it["explain"],
                        "about": it.get("about", ""), "ts": it["ts"], "bill_keys": it.get("bill_keys", []),
                        "vote": it.get("vote"), "pending": it.get("pending", False)}
        return {"text": latest["text"], "kind": latest["kind"]}

    def keep(self, part: str, what: str, url: str, why: str):
        """Record that `part` failed and its last good copy (if any) is staying up."""
        status = self.feed.get("status") or {}
        as_of = status["good"].get(part) if "good" in status else status.get("updated")
        self.failed.add(part)
        if as_of:
            self.good[part] = as_of
            t = dt.datetime.fromisoformat(as_of)
            why += f"; showing {what} from {t:%a, %b} {t.day}, {t.strftime('%I:%M %p').lstrip('0')} ET"
        self.notes[url] = why

    def refresh(self):
        """Rebuild the feed. Any part that fails keeps its copy from the previous feed (self.feed)."""
        started = time.time()
        prev, prev_status = self.feed, self.feed.get("status") or {}
        now = now_et().isoformat()
        self.failed, self.lost_days = set(), set()
        self.good, self.notes = {}, {}
        self.f.start()

        def attempt(part, what, url, fn):
            try:
                out = fn()
                if part not in self.failed:
                    self.good[part] = now
                return out
            except Exception as e:
                if not isinstance(e, SourceDown):
                    traceback.print_exc()
                self.keep(part, what, getattr(e, "url", url),
                          str(e) if isinstance(e, SourceDown) else f"{type(e).__name__}: {str(e)[:120]}")
                return None

        prev_votes = {ch: [v for v in prev.get("votes", []) if v["chamber"] == ch] for ch in ("house", "senate")}
        got = attempt("house", "House data", HOUSE_FLOOR_URL.rsplit("/", 1)[0], self.house)
        if got:
            house, h_day = got
            h_feed = [i for i in house if i["ts"][:10] == h_day] if h_day else []
            house_votes = [dict(i, is_roll=True) for i in house if i.get("vote") and i["vote"].get("roll")]
            have = {v["id"] for v in house_votes}
            house_votes += [v for v in prev_votes["house"] if v["ts"][:10] in self.lost_days and v["id"] not in have]
        else:
            house = h_feed = prev.get("house", [])
            h_day, house_votes = prev_status.get("house_day"), prev_votes["house"]
            self.learn_rules(house)

        if hasattr(self, "_dems_cache"):
            del self._dems_cache
        got_s = attempt("senate", "Senate data", SENATE_LOG_URL, self.senate)
        if got_s:
            senate, s_votes, s_day = got_s
        else:
            senate, s_votes, s_day = prev.get("senate", []), prev_votes["senate"], prev_status.get("senate_day")

        for it in (house if got else []) + (senate + s_votes if got_s else []):
            it["title"] = ((it.get("vote") or {}).get("title", "") or "") if it["chamber"] == "house" else ""
            for r in ([] if it["title"] else it.get("refs", [])):
                t = self.titles.get(bill_key(r, congress_of(it["ts"])))
                if t:
                    it["title"] = t
                    break

        committees = attempt("committees", "the committee schedule", HEARINGS_URL, self.committees)
        if committees is None:  # keep the last good schedule, minus the days that have passed
            today = (self.fixed_date or now_et().date()).isoformat()
            committees = [m for m in prev.get("committees", []) if m["day"] >= today]
        for m in committees:
            m["bill_keys"] = [k for k in (bill_key(r, congress_of(m["day"])) for r in m["refs"]) if k]
        votes = sorted(house_votes + s_votes, key=lambda x: x["ts"], reverse=True)
        bill_index = attempt("bills", "bill pages", BILLSTATUS_URL.rsplit("/", 3)[0],
                             lambda: self.build_bills(house + senate + votes))
        if bill_index is None:
            bill_index = prev.get("bills", {})
        for it in votes:
            it.setdefault("bill_keys", item_keys(it))

        # Parts showing an old copy first, then one line for each other source that had trouble.
        errors = dict(self.notes)
        hosts = {urllib.parse.urlsplit(u).netloc for u in errors}
        for u, why in self.f.errors.items():
            host = urllib.parse.urlsplit(u).netloc
            if host not in hosts:
                hosts.add(host)
                errors[u] = why
        for part, when in (prev_status.get("good") or {}).items():
            self.good.setdefault(part, when)
        # The feed is only as fresh as its newest chamber, so when both failed the page goes stale.
        updated = max(self.good.get("house", ""), self.good.get("senate", "")) or now
        status = {
            "updated": updated, "took": round(time.time() - started, 1),
            "house_day": h_day, "senate_day": s_day, "good": self.good,
            "errors": list(errors.items())[:6],
            "now": {"house": self.now_line(h_feed), "senate": self.now_line(senate)},
        }
        self.f.save()
        with self.lock:
            self.feed = {"house": h_feed, "senate": senate, "votes": votes, "bills": bill_index,
                         "committees": committees, "status": status}

    def loop(self, every: int):
        while True:
            self.refresh()
            time.sleep(every)



# --------------------------------------------------------------------------
# Bills: names, history (GovInfo BILLSTATUS), links, news
# --------------------------------------------------------------------------
BILLSTATUS_URL = "https://www.govinfo.gov/bulkdata/BILLSTATUS/{c}/{t}/BILLSTATUS-{c}{t}{n}.xml"
NEWS_URL = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
BILL_CANON = re.compile(r"^(HR|S|HRES|SRES|HJRES|SJRES|HCONRES|SCONRES)(\d+)$")
BILL_KEY = re.compile(r"^(\d+)" + BILL_CANON.pattern[1:])
CG_TYPE = {"HR": "house-bill", "S": "senate-bill", "HRES": "house-resolution", "SRES": "senate-resolution",
           "HJRES": "house-joint-resolution", "SJRES": "senate-joint-resolution",
           "HCONRES": "house-concurrent-resolution", "SCONRES": "senate-concurrent-resolution"}
DISPLAY = {"HR": "H.R.", "S": "S.", "HRES": "H.Res.", "SRES": "S.Res.", "HJRES": "H.J.Res.",
           "SJRES": "S.J.Res.", "HCONRES": "H.Con.Res.", "SCONRES": "S.Con.Res."}
STAGE = {"IntroReferral": ("INTRODUCED", "Introduced / sent to committee"),
         "Committee": ("COMMITTEE", "Committee action"),
         "Calendars": ("CALENDAR", "Placed on the calendar"),
         "President": ("PRESIDENT", "President"),
         "BecameLaw": ("LAW", "Became law")}
SLIM = ("id", "chamber", "ts", "approx", "text", "kind", "badge", "label", "explain", "vote", "title",
        "refs", "about", "pending", "is_roll", "dateonly", "source", "notes", "link", "wrap")


def bill_display(key: str) -> str:
    """ "119HR1" -> "H.R. 1" """
    m = BILL_KEY.match(key)
    return f"{DISPLAY[m.group(2)]} {m.group(3)}" if m else key


def plain_name(title: str) -> str:
    """Turn long formal titles into something readable."""
    t = norm(title).rstrip(".")
    m = re.search(r"congressional disapproval .*?of the rule submitted by (the )?(.+?) relating to [\"“]?(.+?)[\"”]?$", t, re.I)
    if m:
        agency = re.sub(r"^(Department|Bureau|Office) of (the )?", "", m.group(2)).strip()
        return f"Overturn {agency} rule: " + re.sub(r'["“”]', "", m.group(3)).strip()
    t = re.sub(r",? and for other purposes$", "", t, flags=re.I)
    t = re.sub(r"^(A bill|A joint resolution|A resolution|A concurrent resolution)\s+(to\s+)?", "", t, flags=re.I)
    t = re.sub(r"^To\s+", "", t)
    t = t.replace("United States", "U.S.")
    return t[:1].upper() + t[1:] if t else t


def strip_html(h: str) -> str:
    return norm(re.sub(r"<[^>]+>", " ", h or ""))


def parse_billstatus(xml_bytes: bytes) -> dict:
    root = ET.fromstring(xml_bytes)
    b = root.find("bill")
    if b is None:
        return {}
    g = lambda path: norm(b.findtext(path) or "")
    titles = []
    for it in b.findall("titles/item"):
        titles.append((norm(it.findtext("titleType") or ""), norm(it.findtext("title") or "")))
    short = ""
    for pref in ("Short Title(s) as Enacted", "Short Title(s) as Passed", "Short Title(s) as Reported",
                 "Short Title(s) as Introduced", "Short Title"):
        short = next((t for tt, t in titles if tt.startswith(pref) and t), "")
        if short:
            break
    display = next((t for tt, t in titles if tt == "Display Title" and t), "")
    official = g("title") or next((t for tt, t in titles if tt.startswith("Official Title") and t), "")
    sp = b.find("sponsors/item")
    sponsor = norm(sp.findtext("fullName") or "") if sp is not None else ""
    sums = b.findall("summaries/summary") or b.findall("summaries/item")
    summary = ""
    if sums:
        latest = max(sums, key=lambda x: x.findtext("actionDate") or "")
        summary = strip_html(latest.findtext("text") or "")
    actions = []
    for it in b.findall("actions/item"):
        src = it.find("sourceSystem")
        rv = []
        for v in it.findall("recordedVotes/recordedVote"):
            rv.append({"roll": int(v.findtext("rollNumber") or 0), "url": norm(v.findtext("url") or ""),
                       "chamber": norm(v.findtext("chamber") or "")})
        actions.append({"date": norm(it.findtext("actionDate") or ""), "time": norm(it.findtext("actionTime") or ""),
                        "text": norm(it.findtext("text") or ""), "type": norm(it.findtext("type") or ""),
                        "code": norm(it.findtext("actionCode") or ""),
                        "src_code": norm(src.findtext("code") or "") if src is not None else "",
                        "src": norm(src.findtext("name") or "") if src is not None else "", "votes": rv})
    cbo = [{"title": norm(c.findtext("title") or "CBO cost estimate"), "url": norm(c.findtext("url") or ""),
            "date": norm(c.findtext("pubDate") or "")[:10], "kind": "CBO cost estimate"}
           for c in b.findall("cboCostEstimates/item") if c.findtext("url")]
    reports = [norm(r.findtext("citation") or "") for r in b.findall("committeeReports/item")]
    return {"congress": g("congress"), "type": (g("type") or g("billType")).upper(), "number": g("number"),
            "short": short, "display": display, "official": official, "sponsor": sponsor,
            "policy": norm(b.findtext("policyArea/name") or ""), "introduced": g("introducedDate"),
            "summary": summary, "actions": actions, "cbo": cbo, "reports": [r for r in reports if r]}


def report_link(citation: str) -> dict | None:
    m = re.match(r"([HS])\. ?Rept\. ?(\d+)-(\d+)", citation)
    if not m:
        return None
    kind = "house-report" if m.group(1) == "H" else "senate-report"
    return {"title": f"Committee report: {citation}", "kind": "Committee report",
            "url": f"https://www.congress.gov/congressional-report/{m.group(2)}th-congress/{kind}/{m.group(3)}"}


def parse_news(rss: bytes, limit: int = 8) -> list[dict]:
    out = []
    try:
        root = ET.fromstring(rss)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        title = norm(it.findtext("title") or "")
        source = norm(it.findtext("source") or "")
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3]
        date = ""
        try:
            date = dt.datetime.strptime(norm(it.findtext("pubDate") or ""), "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
        except ValueError:
            pass
        out.append({"title": title, "url": norm(it.findtext("link") or ""), "source": source, "date": date})
        if len(out) >= limit:
            break
    return out


def billstatus_items(key: str, info: dict, about: str = "") -> list[dict]:
    acts = info.get("actions", [])
    nonloc_floor_days = {a["date"] for a in acts if a["type"] in ("Floor", "ResolvingDifferences", "Veto")
                         and a["src_code"] != "9" and a["src"] != "Library of Congress"}
    seen, out = set(), []
    for i, a in enumerate(acts):
        loc = a["src_code"] == "9" or a["src"] == "Library of Congress"
        if loc and a["type"] in ("Floor", "ResolvingDifferences", "Veto") and a["date"] in nonloc_floor_days:
            continue
        if loc and a["type"] == "IntroReferral" and any(
                x["type"] == "IntroReferral" and x["date"] == a["date"] and x is not a for x in acts):
            continue
        same = (a["date"], a["text"][:80].lower())
        if same in seen or not a["date"]:
            continue
        seen.add(same)
        chamber = "house" if "House" in a["src"] or a["code"].startswith("H") else \
            "senate" if "Senate" in a["src"] else "congress"
        ts = f"{a['date']}T{a['time'] or '12:00:00'}-05:00"
        it = {"id": f"bs-{key}-{i}", "chamber": chamber, "ts": ts, "dateonly": not a["time"],
              "text": a["text"], "refs": [], "source": "Congress.gov"}
        if a["type"] in STAGE:
            badge, label = STAGE[a["type"]]
            kind = "final" if a["type"] == "BecameLaw" or "became public law" in a["text"].lower() else "stage"
            it.update({"kind": kind, "badge": "LAW" if kind == "final" else badge, "label": label, "explain": ""})
        else:
            it.update(classify("house" if chamber == "house" else "senate", a["text"]))
        out_v = vote_outcome(a["text"])
        if a["votes"]:
            v0 = a["votes"][0]
            out_v = out_v or {}
            out_v.update({"url": v0["url"], ("roll" if v0["chamber"] == "House" else "num"): v0["roll"]})
            it["vote_key"] = ("H" if v0["chamber"] == "House" else "S", v0["roll"])
        it["vote"] = out_v
        if about:
            it["about"] = about
        mark_pending(it)
        out.append(it)
    return out


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------
def make_handler(engine: Engine, page: bytes):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/bill/"):
                key = self.path.rsplit("/", 1)[-1].split("?")[0].upper()
                b = engine.bills.get(key)
                self._send(200 if b else 404, json.dumps(b or {}).encode(), "application/json")
            elif self.path.startswith("/api/feed"):
                with engine.lock:
                    body = json.dumps(engine.feed).encode()
                self._send(200, body, "application/json")
            elif self.path in ("/", "/index.html"):
                self._send(200, page, "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")
    return H


def main(argv=None):
    ap = argparse.ArgumentParser(description="Live plain-English feed of the House and Senate floor.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open it from your phone on the same Wi-Fi")
    ap.add_argument("--every", type=int, default=60, help="seconds between refreshes (default 60)")
    ap.add_argument("--days", type=int, default=3, help="House legislative days to load for the votes table")
    ap.add_argument("--date", help="pretend today is YYYY-MM-DD (replay a past day)")
    ap.add_argument("--data", default=str(Path(__file__).with_name("floorwatch_data")))
    ap.add_argument("--once", action="store_true", help="refresh once, write feed.json to --out, exit")
    ap.add_argument("--out", default=".", help="folder for feed.json in --once mode")
    args = ap.parse_args(argv)

    fixed = dt.date.fromisoformat(args.date) if args.date else None
    engine = Engine(Path(args.data), args.days, fixed)
    if args.once:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        feed_path = out / "feed.json"
        if feed_path.exists() and not fixed:  # the last good feed, for any part that fails this time
            try:
                engine.feed = json.loads(feed_path.read_text())
            except ValueError:
                print("The previous feed.json can't be read; starting fresh.", file=sys.stderr)
        engine.refresh()
        tmp = out / "feed.json.tmp"
        tmp.write_text(json.dumps(engine.feed))
        os.replace(tmp, feed_path)
        bdir = out / "bills"
        bdir.mkdir(exist_ok=True)
        if not engine.failed:  # after a failure a bill may only look unused, so leave its page alone
            for old in bdir.glob("*.json"):
                if old.stem.upper() not in engine.bills:
                    old.unlink()
        for k, b in engine.bills.items():
            (bdir / f"{k.lower()}.json").write_text(json.dumps(b))
        st = engine.feed["status"]
        print(f"house={st['house_day']} senate={st['senate_day']} items={len(engine.feed['house'])}+"
              f"{len(engine.feed['senate'])} votes={len(engine.feed['votes'])} errors={st['errors']}")
        return 0
    here = Path(__file__).parent
    page_path = here / "docs" / "index.html"
    page = (page_path if page_path.exists() else here / "floorwatch.html").read_bytes()
    print("FloorWatch: loading the House and Senate feeds (first load takes ~10-30s)...")
    engine.refresh()
    threading.Thread(target=engine.loop, args=(args.every,), daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(engine, page))
    st = engine.feed["status"]
    print(f"  House day: {st['house_day']}   Senate day: {st['senate_day']}")
    for url, err in st["errors"]:
        print(f"  ! {err}  {url}")
    print(f"Open http://localhost:{args.port}   (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    sys.exit(main())
