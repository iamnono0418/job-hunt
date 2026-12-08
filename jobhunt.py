#!/usr/bin/env python3
"""
jobhunt.py - pull open roles from company ATS boards, report only what's new.

Reads the public JSON feeds that Greenhouse, Ashby and Lever serve to their own
careers pages. Those feeds contain only currently-open postings, which is why
this tool does not produce dead links. It deliberately does NOT touch job
aggregators (LinkedIn, Indeed, 99.market, cryptocurrencyjobs.co): they retain
expired postings, so including them would reintroduce the exact problem this
tool exists to solve.

Standard library only. No pip install.

  python3 jobhunt.py fetch              # fetch, store, report NEW roles
  python3 jobhunt.py fetch --all        # report every match, not just new
  python3 jobhunt.py try stripe         # which ATS hosts this token?
  python3 jobhunt.py raw kalshi         # dump one posting's raw JSON
  python3 jobhunt.py selftest           # verify parsing without network
  python3 jobhunt.py status             # per-company health from last run
"""

import argparse
import csv
import html
import json
import os
import re
import socket
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "jobhunt.db")
# Your applications live in their own file. jobhunt.db is a disposable cache of
# scraped roles that can be deleted and rebuilt at any time; this one is the
# only thing in the project that cannot be regenerated, so it is kept apart
# where a "start fresh" can never take it with it.
APPS_PATH = os.path.join(HERE, "applications.db")
COMPANIES_PATH = os.path.join(HERE, "companies.json")
OUT_DIR = os.path.join(HERE, "reports")

UA = "Mozilla/5.0 (compatible; personal-job-tracker/1.0)"
TIMEOUT = 25

# --------------------------------------------------------------------------
# What counts as a match.
#
# Lanes (see README): A trade support / middle office, B technical support /
# solutions, C forward-deployed / deployment, D exchange & crypto ops.
# --------------------------------------------------------------------------

TITLE_PATTERNS = {
    "A-trade-support": r"""
        trade\s*(support|operations|surveillance)|trading\s*(support|operations|analyst|systems)
      | middle\s*office | back\s*office | settlement | clearing\s*(operations|analyst)
      | margin\s*operations | corporate\s*actions | reconciliation
      | market\s*operations | post[-\s]?trade
    """,
    "B-technical-support": r"""
        technical\s*(support|account|services) | support\s*engineer
      | solutions?\s*(engineer|architect|consultant) | implementation\s*(engineer|specialist|consultant)
      | integration\s*engineer | developer\s*(support|advocate|experience)
      | production\s*support | application\s*support | platform\s*support
      | customer\s*engineer | sales\s*engineer
    """,
    "C-forward-deployed": r"""
        forward\s*deployed | deployment\s*(strategist|engineer)
      | field\s*engineer | technical\s*operations | site\s*operations
    """,
    "D-data-ops": r"""
        data\s*operations | business\s*operations\s*(analyst|associate)
      | operations\s*(analyst|associate|specialist)
      | analytics\s*(analyst|associate) | risk\s*(analyst|operations)
    """,
    # Postings that name a pipeline rather than a function. These are the ones
    # that gate on a graduation date instead of years of experience, so they
    # are reachable without a work history -- and they match none of the
    # function-shaped patterns above.
    "E-early-career": r"""
        early\s*career | new\s*grad | grad(uate)?\s*(program|scheme|analyst|rotation|rotational)
      | campus\s*(recruit\w*|hiring|program) | on-campus
      | university\s*(grad|program|recruiting|relations)
      | rotational | analyst\s*program | associate\s*program
      | trainee | apprentice | intern(ship)?\b
      | \b20(2[6-9]|3\d)\b
    """,
}

# Engineering disciplines that need a degree in that discipline. Without this,
# space and defense boards flood lane E with roles like "2027 Early Career
# Electrical Engineer" -- which carry no years requirement, so they render
# green and reachable when they are neither.
EXCLUDE_DISCIPLINE = re.compile(
    r"""
      \b(
        mechanical | electrical | aerospace | aeronautic\w* | astronautic\w*
      | propulsion | structural | structures | avionics | thermal | cryogenic
      | fluids? | hydraulic | pneumatic | weld\w* | machinist | composites
      | manufacturing | tooling | metrology | rf | radar | antenna | optical
      | photonics? | laser | chemical | civil | materials | metallurg\w*
      | firmware | embedded | asic | fpga | pcb | guidance | navigation
      | flight | launch | booster | propellant | battery | actuator | harness
      | cnc | fabrication | machining | hvacr?
      | industrial | gnc | aerodynamic\w* | reliability | nde
      | certification | mechanisms | autonomy | perception
      | computer\s*vision | deep\s*learning | robotics
      )\b
    """,
    re.I | re.X,
)

# Functions outside the lanes this list is built for. Lane E matches on the
# hiring pipeline, so without this it returns every intern a company posts --
# tax, design, EHS, recruiting -- none of which lead where the others do.
EXCLUDE_FUNCTION = re.compile(
    r"""
      \b(
        ux | ui\b | product\s*design\w* | industrial\s*design\w*
      | graphic | brand | marketing | communications | content
      | tax | accounting | audit\w* | treasury | payroll
      | compensation | total\s*rewards | benefits | recruit\w*
      | people\s*(operations|partner|analytics) | human\s*resources | \bhr\b
      | talent | ehs | safety | janitorial | facilities
      | supply\s*chain | procurement | sourcing | logistics | warehouse
      | library\s*science | paralegal | retail
      )\b
    """,
    re.I | re.X,
)

# A title's head is the role; whatever follows a comma, dash or bracket is
# usually the team, product or customer segment. "Field Engineer (Developer
# Platform), Retail" is a field engineering role, and "Forward Deployed
# Engineer - Communications, Media" is not a communications job, so function
# words are matched against the head alone. Shift-work words are matched
# against the whole title, because "Operations Associate, Starbucks Barista"
# names the actual work in the tail.
TITLE_HEAD_SPLIT = re.compile(r"\s*[,(\[]|\s+[-\u2013\u2014]\s+")


def title_head(title):
    return TITLE_HEAD_SPLIT.split(title or "", 1)[0].strip()


# Shift and hourly retail work. Delivery and convenience companies post these
# under "Operations Associate", which otherwise matches lane D.
EXCLUDE_SHIFT_WORK = re.compile(
    r"""
      \b(
        barista | forklift | driver | courier | picker | packer | stocker
      | cashier | store\s*associate | shift\s*(lead|supervisor)
      | distribution\s*cent(er|re) | fulfillment\s*cent(er|re)
      | seasonal | crew\s*member | dishwasher | server | bartender
      )\b
    """,
    re.I | re.X,
)

# Credentials above this candidate's reach, stated in the title.
EXCLUDE_DEGREE_TITLE = re.compile(
    r"\b(ph\.?d|mba|m\.?s\.?|masters?|doctoral|post\s*doc\w*)\b|\bMS/",
    re.I,
)

# Seniority above this candidate's reach. Checked before title match.
EXCLUDE_TITLE = re.compile(
    r"""
      \b(
        senior | sr\.? | staff | principal | lead | director | head\b
      | vp | vice\s*president | chief | manager | mgr | architect
      | ii+\b | 2\b | 3\b | iv\b
      )\b
    """,
    re.I | re.X,
)

# Signals the role is explicitly junior. Not required, but ranked higher.
JUNIOR_HINT = re.compile(
    r"\b(junior|jr\.?|entry[-\s]?level|associate|analyst\s*i|new\s*grad|graduate"
    r"|intern(ship)?|apprentice|trainee|early\s*career|campus|rotational"
    r"|20(2[6-9]|3\d))\b",
    re.I,
)

# Locations worth seeing. Everything else is dropped.
LOCATION_OK = re.compile(
    r"""
        remote | anywhere | united\s*states | \bus\b | \busa\b
      | new\s*york | \bnyc\b | \bny\b | manhattan | brooklyn
      | new\s*jersey | jersey\s*city | hoboken | newark | \bnj\b
      | los\s*angeles | \bla\b | california | \bca\b | santa\s*monica | el\s*segundo
      | san\s*francisco | \bsf\b | chicago | austin | boston | miami | greenwich | stamford
    """,
    re.I | re.X,
)

COMPILED = {
    lane: re.compile(pat, re.I | re.X) for lane, pat in TITLE_PATTERNS.items()
}


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

class NoTrustStore(Exception):
    """Python on this machine has no CA bundle, so HTTPS cannot be verified."""


_CTX = "unset"


def ssl_context():
    """A verifying context, using certifi if the interpreter has no CA bundle.

    Some Python builds (notably the python.org macOS installer) ship without an
    installed trust store: ssl.get_default_verify_paths().cafile is None and
    every HTTPS request dies with CERTIFICATE_VERIFY_FAILED. Rather than
    disable verification -- which would make this tool trust anything -- fall
    back to certifi's bundle, and if that is absent too, say so plainly.
    """
    global _CTX
    if _CTX != "unset":
        return _CTX
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath:
        _CTX = ssl.create_default_context()
        return _CTX
    try:
        import certifi
        _CTX = ssl.create_default_context(cafile=certifi.where())
        return _CTX
    except ImportError:
        _CTX = None
        return None


def fetch_json(url, body=None):
    """GET, or POST when body is given. Workday's search endpoint needs POST."""
    ctx = ssl_context()
    if ctx is None:
        raise NoTrustStore(
            "no CA bundle: run `doctor` for the fix"
        )
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def board_url(ats, token):
    if ats == "greenhouse":
        # content=true returns the posting body, needed to read the real bar
        return f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    if ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{token}"
    if ats == "lever":
        return f"https://api.lever.co/v0/postings/{token}?mode=json"
    if ats == "workday":
        raise ValueError("workday has no single feed url; use fetch_workday")
    raise ValueError(f"unknown ats: {ats}")


# --------------------------------------------------------------------------
# Normalizers. Field names below were verified against live responses on
# 2026-12-07; see README for the exact shapes.
# --------------------------------------------------------------------------

TAG_RX = re.compile(r"<[^>]+>")


def detag(s):
    """Greenhouse returns the body as escaped HTML; Lever/Ashby as raw HTML."""
    if not s:
        return ""
    s = html.unescape(s)
    s = TAG_RX.sub(" ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def norm_greenhouse(company, payload):
    out = []
    for j in payload.get("jobs", []) or []:
        loc = j.get("location") or {}
        out.append({
            "company": company,
            "ats": "greenhouse",
            "job_id": f"gh:{j.get('id')}",
            "title": (j.get("title") or "").strip(),
            "location": (loc.get("name") or "").strip(),
            "department": "",
            "url": j.get("absolute_url") or "",
            "updated": j.get("updated_at") or j.get("first_published") or "",
            "desc": detag(j.get("content") or ""),
        })
    return out


def norm_ashby(company, payload):
    out = []
    for j in payload.get("jobs", []) or []:
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        out.append({
            "company": company,
            "ats": "ashby",
            "job_id": f"ab:{j.get('id')}",
            "title": (j.get("title") or "").strip(),
            "location": loc.strip(),
            "department": (j.get("department") or j.get("team") or "").strip(),
            "url": j.get("jobUrl") or j.get("applyUrl") or "",
            "updated": j.get("publishedAt") or "",
            "desc": (j.get("descriptionPlain") or detag(j.get("descriptionHtml") or ""))[:40000],
        })
    return out


def norm_lever(company, payload):
    out = []
    for j in payload or []:
        cats = j.get("categories") or {}
        created = j.get("createdAt")
        try:
            updated = datetime.fromtimestamp(created / 1000, timezone.utc).isoformat()
        except Exception:
            updated = ""
        out.append({
            "company": company,
            "ats": "lever",
            "job_id": f"lv:{j.get('id')}",
            "title": (j.get("text") or "").strip(),
            "location": (cats.get("location") or "").strip(),
            "department": (cats.get("team") or "").strip(),
            "url": j.get("hostedUrl") or j.get("applyUrl") or "",
            "updated": updated,
            "desc": " ".join(filter(None, [
                j.get("descriptionPlain") or "",
                j.get("additionalPlain") or "",
                " ".join(detag(x.get("content")) for x in (j.get("lists") or [])),
            ]))[:40000],
        })
    return out


NORMALIZERS = {
    "greenhouse": norm_greenhouse,
    "ashby": norm_ashby,
    "lever": norm_lever,
}


# --------------------------------------------------------------------------
# Workday. Exchanges, clearing houses and banks are mostly on Workday, and it
# does not work like the other three. There is no single feed: a POST returns
# twenty postings at a time with no description, and the description needs a
# second request per posting. Verified against cmegroup/cme_careers on
# 2026-12-08.
#
# To keep that affordable, titles are filtered first and a description is
# fetched only for the ones that survive. A board of 400 postings usually
# costs twenty list requests and a few dozen detail requests, not 400.
# --------------------------------------------------------------------------

WORKDAY_PAGE = 20          # the endpoint ignores anything larger
WORKDAY_MAX_LIST = 600     # stop paging a very large board
WORKDAY_MAX_DETAIL = 80    # stop fetching descriptions on one board per run
WORKDAY_DELAY = 0.3        # Workday answers 429 under a fast loop
WORKDAY_RETRIES = 3

# A list entry gives a count instead of a place when a job is posted to
# several: "4 Locations". The real places are only in the detail response, so
# the location filter cannot run on it and the title has to decide alone.
WORKDAY_MULTI_LOC = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)

# tenant/site, with an optional wd host number: "cmegroup/cme_careers/wd1"
WORKDAY_TOKEN_RX = re.compile(r"^([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)(?:/(wd\d))?$")


def workday_parts(token):
    m = WORKDAY_TOKEN_RX.match((token or "").strip())
    if not m:
        raise ValueError(
            f"workday token must be tenant/site or tenant/site/wdN, got {token!r}"
        )
    return m.group(1), m.group(2), m.group(3) or "wd1"


def workday_base(token):
    tenant, site, wd = workday_parts(token)
    return f"https://{tenant}.{wd}.myworkdayjobs.com", f"/wday/cxs/{tenant}/{site}", site


def workday_get(url, body=None, delay=WORKDAY_DELAY):
    """Workday rate-limits, so a 429 is retried rather than failing the board."""
    wait = delay
    for attempt in range(WORKDAY_RETRIES):
        try:
            return fetch_json(url, body=body)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == WORKDAY_RETRIES - 1:
                raise
            wait = max(wait, 1.0) * 2
            time.sleep(wait)
    raise RuntimeError("unreachable")


def fetch_workday(company, token, keep=None, delay=WORKDAY_DELAY):
    """Return normalized jobs. keep(title, location) decides which postings
    are worth a description request; without it, descriptions are skipped."""
    host, cxs, site = workday_base(token)
    postings, offset = [], 0
    while offset < WORKDAY_MAX_LIST:
        page = workday_get(f"{host}{cxs}/jobs", delay=delay,
                           body={"appliedFacets": {}, "limit": WORKDAY_PAGE,
                                 "offset": offset, "searchText": ""})
        batch = page.get("jobPostings") or []
        postings.extend(batch)
        offset += len(batch)
        if not batch or offset >= (page.get("total") or 0):
            break
        time.sleep(delay)

    out, spent = [], 0
    for jp in postings:
        title = (jp.get("title") or "").strip()
        loc = (jp.get("locationsText") or "").strip()
        path = jp.get("externalPath") or ""
        if not title or not path:
            continue
        # With a count in place of a place, let the title decide on its own:
        # dropping it here would hide every multi-city posting.
        probe_loc = "" if WORKDAY_MULTI_LOC.match(loc) else loc
        desc = ""
        if keep is not None and keep(title, probe_loc) and spent < WORKDAY_MAX_DETAIL:
            spent += 1
            try:
                info = (workday_get(f"{host}{cxs}{path}", delay=delay)
                        or {}).get("jobPostingInfo") or {}
                desc = detag(info.get("jobDescription") or "")[:40000]
                real = (info.get("location") or "").strip()
                if real and WORKDAY_MULTI_LOC.match(loc):
                    loc = real
                country = (info.get("country") or {}).get("descriptor") or ""
                if country and country not in loc:
                    loc = f"{loc}, {country}".strip(", ")
            except Exception:
                pass
            time.sleep(delay)
        out.append({
            "company": company,
            "ats": "workday",
            "job_id": f"wd:{token}:{path}",
            "title": title,
            "location": loc,
            "department": "",
            "url": f"{host}/en-US/{site}{path}",
            "updated": jp.get("postedOn") or "",
            "desc": desc,
        })
    return out


def pull_board(company, ats, token, keep=None, delay=0.0):
    """One entry point for every provider, so callers do not branch on ats."""
    if ats == "workday":
        return fetch_workday(company, token, keep=keep, delay=delay)
    return NORMALIZERS[ats](company, fetch_json(board_url(ats, token)))


def reachable_title(title, location):
    """Used as fetch_workday's keep(): spend a request only on a title that
    would survive the filters anyway. An empty location means the provider has
    not said yet, so only the title is judged and the location is checked
    later, once the detail response has supplied it."""
    if lane_of(title) is None:
        return False
    return not location or bool(LOCATION_OK.search(location))


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Reading the real bar out of the posting body.
#
# "N years" is matched only when an experience word sits nearby, so "unlimited
# PTO after 3 years" and "401(k)" do not register. A range ("3-5 years") takes
# the lower bound, and the lowest qualifying figure in the posting wins -- the
# charitable reading, since postings often list a hard minimum and a softer
# preference. Verify before you decide not to apply; this reads text, it does
# not understand it.
# --------------------------------------------------------------------------

YEARS_RX = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:[-–to]{1,2}\s*(\d{1,2})\s*\+?)?\s*(?:\+\s*)?year",
    re.I,
)
# Originally this required an experience word beside the figure, which threw
# away the very common "BASIC QUALIFICATIONS: 3+ years in a customer-facing
# technical role" -- no "experience" anywhere near the number. The test is now
# inverted: in a job posting almost every "N years" is a requirement, so count
# it unless it is plainly about benefits, tenure or company history.
EXP_WORD = re.compile(
    r"experien|background|working|industry|profession|track record|qualificat|"
    r"requirement|minimum|at least|years in|years of|years as|years building|"
    r"years supporting|you have|we.{0,3}re looking|must have|ideally",
    re.I,
)
NOT_EXP = re.compile(
    r"\bPTO\b|vacation|sabbatical|vest\w*|tenure|anniversary|401|parental|"
    r"maternity|paternity|over the (?:last|past)|in the (?:last|past)|"
    r"years ago|founded|has been|have been serving|our history|warrant\w*|"
    r"every \d{1,2} years|renew",
    re.I,
)

DEGREE_RX = re.compile(
    r"bachelor|\bb\.?s\.?\b|\bb\.?a\.?\b|undergraduate degree|degree in|"
    r"master'?s|advanced degree|\bphd\b",
    re.I,
)
DEGREE_SOFT = re.compile(
    r"or equivalent|or relevant experience|or comparable|preferred but not required|"
    r"not required|in lieu of|or practical experience|equivalent experience|"
    r"degree preferred|preferred\b",
    re.I,
)
# Which fields the degree has to be in. "Bachelor's degree" is a formality a
# candidate finishes; "Bachelor's in computer science, physics, mathematics or
# an engineering discipline" is a closed list that an applicant from outside
# those fields cannot satisfy, and is usually wired into the ATS filter too.
# Both looked identical before this.
DEGREE_HARD_FIELD = re.compile(
    r"computer\s*science|\bcs\b|data\s*science|physics|mathematic\w*|\bmath\b|"
    r"statistic\w*|engineering|electrical|mechanical|aerospace",
    re.I,
)
DEGREE_OPEN_FIELD = re.compile(
    r"business|finance|accounting|economic\w*|management|marketing|"
    r"liberal arts|any (major|field|discipline)|related field|related discipline|"
    r"quantitative field|numerate",
    re.I,
)
SKILL_RX = {
    "SQL": re.compile(r"\bsql\b", re.I),
    "Python": re.compile(r"\bpython\b", re.I),
    "Excel": re.compile(r"\bexcel\b|spreadsheet|pivot table|vlookup", re.I),
}
# Two completely different requirements that both contain the word "clearance".
# "Eligible to obtain" is a US-person filter, which a citizen passes; it is not
# a blocker. Only an already-held clearance is. At one defense board, 2,035 of
# 2,077 clearance mentions were the first kind.
CLEARANCE_HELD_RX = re.compile(
    r"(?:active|current|existing)\s+(?:u\.?s\.?\s+)?"
    r"(?:ts/sci|top\s*secret|secret|dod|security)\s*(?:/\s*sci)?\s*clearance|"
    r"must\s+(?:possess|hold|have)\s+(?:an?\s+)?(?:active|current)|"
    r"holds?\s+an\s+active\s+\w*\s*clearance|"
    r"clearance\s+(?:is\s+)?required\s+(?:at\s+)?(?:time of|upon)\s+(?:hire|start)|"
    r"\(active clearance\)",
    re.I,
)
CLEARANCE_OBTAIN_RX = re.compile(
    r"able to obtain|eligible to obtain|ability to obtain|willing to obtain|"
    r"obtain and maintain|clearance eligib",
    re.I,
)
CLEARANCE_RX = re.compile(r"security clearance|\bts/sci\b|\bsecret\b.{0,20}clearance", re.I)
# Campus pipelines gate on a graduation date rather than a credential. Both
# of these are tags only, never blockers. A self-paced degree has no fixed
# graduation date, so a stated window may or may not rule you out, and the
# only way to know is to read the posting. Blockers are for requirements that
# can be checked without judgement.
GRAD_WINDOW_RX = re.compile(
    r"graduat\w*\s+(?:between|in|by|no later than)\s+"
    r"(?:\w+\s+)?(?:20\d\d|[A-Z][a-z]+)|"
    r"class of 20\d\d|graduating in 20\d\d|"
    r"expected graduation date (?:of |between )?\w|"
    r"(?:degree|graduation) (?:completion )?(?:date )?between",
    re.I,
)
ENROLLED_RX = re.compile(
    r"must be (?:pursuing|enrolled)|currently enrolled|"
    r"rising (?:junior|senior)|undergraduate students|actively enrolled",
    re.I,
)


def assess(desc):
    """Return (min_years_or_None, degree_flag, skills_string).

    degree_flag: "" none stated | "deg" hard requirement | "deg?" softened
    """
    if not desc:
        return None, "", ""

    years = []
    for m in YEARS_RX.finditer(desc):
        lo = max(0, m.start() - 140)
        hi = min(len(desc), m.end() + 140)
        window = desc[lo:hi]
        if NOT_EXP.search(window):
            continue
        # a nearby experience or requirement cue, or a qualifications heading
        # anywhere in the 400 characters before it
        if not EXP_WORD.search(window) and not EXP_WORD.search(
                desc[max(0, m.start() - 400):m.start()]):
            continue
        try:
            n = int(m.group(1))
        except (TypeError, ValueError):
            continue
        if 0 < n <= 20:
            years.append(n)
    min_years = min(years) if years else None

    degree = ""
    if DEGREE_RX.search(desc):
        degree = "deg:any"
        hard = False
        for m in DEGREE_RX.finditer(desc):
            window = desc[max(0, m.start() - 160):min(len(desc), m.end() + 220)]
            if DEGREE_SOFT.search(window):
                degree = "deg?"
                break
            # A field list that names only technical disciplines is a wall; one
            # that also names business, economics or "related field" is not.
            if DEGREE_HARD_FIELD.search(window) and not DEGREE_OPEN_FIELD.search(window):
                hard = True
            elif DEGREE_OPEN_FIELD.search(window):
                degree = "deg:quant"
        if degree != "deg?" and hard:
            degree = "deg:STEM"

    skills = [name for name, rx in SKILL_RX.items() if rx.search(desc)]
    if GRAD_WINDOW_RX.search(desc):
        skills.append("GRAD-WINDOW")
    elif ENROLLED_RX.search(desc):
        skills.append("enrolled")
    if CLEARANCE_RX.search(desc) or CLEARANCE_OBTAIN_RX.search(desc):
        if CLEARANCE_HELD_RX.search(desc) and not CLEARANCE_OBTAIN_RX.search(desc):
            skills.append("CLEARANCE-HELD")
        else:
            skills.append("clearance-eligible")
    return min_years, degree, " ".join(skills)


# --------------------------------------------------------------------------
# Where a role actually is.
#
# "Remote" alone means nothing: Ashby and Greenhouse both emit strings like
# "PL-Poland-Remote" and "GB-United Kingdom-Remote", which are remote *within
# that country* and need the right to work there. Matching the word "remote"
# anywhere let roughly half of one board's remote roles through wrongly.
# --------------------------------------------------------------------------

US_STATES = (
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|"
    r"florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|"
    r"louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|"
    r"missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|"
    r"new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|"
    r"rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|"
    r"virginia|washington|wisconsin|wyoming"
)
US_CITIES = (
    r"nyc|manhattan|brooklyn|jersey city|hoboken|newark|san francisco|\bsf\b|"
    r"los angeles|santa monica|el segundo|san mateo|menlo park|palo alto|"
    r"chicago|austin|boston|miami|seattle|denver|atlanta|dallas|houston|"
    r"greenwich|stamford|bastrop|starbase|mcgregor|hawthorne|redmond|costa mesa|"
    r"reston|arlington|bellevue|cambridge|philadelphia|phoenix|portland|"
    r"san diego|san jose|sunnyvale|mountain view|washington, ?d\.?c\.?"
)
NON_US_RX = re.compile(
    r"^\s*(?!US\b)[A-Z]{2}-|united kingdom|\bUK\b|ireland|dublin|london|germany|"
    r"berlin|munich|france|paris|netherlands|amsterdam|poland|warsaw|spain|"
    r"portugal|lisbon|italy|sweden|norway|denmark|finland|switzerland|zurich|"
    r"singapore|japan|tokyo|korea|seoul|china|shanghai|beijing|hong kong|india|"
    r"bengal|bangalore|mumbai|australia|sydney|melbourne|new zealand|canada|"
    r"toronto|vancouver|montreal|brazil|sao paulo|mexico|colombia|argentina|"
    r"israel|tel aviv|\buae\b|dubai|malaysia|kuala lumpur|philippines|vietnam|"
    r"brussels|belgium|vienna|austria|luxembourg|oslo|stockholm|copenhagen|"
    r"helsinki|madrid|barcelona|milan|rome|athens|tallinn|riga|vilnius|"
    r"bogota|lima|santiago|buenos aires|montevideo|cairo|lagos|nairobi|"
    r"indonesia|thailand|south africa|romania|bulgaria|czech|hungary|greece|"
    r"turkey|egypt|nigeria|kenya|emea\b|apac\b|latam\b",
    re.I,
)
TAIWAN_RX = re.compile(r"taiwan|taipei|\bTW-", re.I)
US_RX = re.compile(r"\bUS\b|\bU\.S\.|usa|united states|" + US_STATES + "|" + US_CITIES, re.I)

# A posting labelled remote that quietly restricts where you may live.
HIDDEN_LOCATION_RX = re.compile(
    r"must (?:be |reside |live )?(?:based|located|residing|reside|live)\s*(?:in|within)|"
    r"location requirement|must be a resident|residents? of|"
    r"required to (?:be )?(?:based|located|live)|within commuting distance|"
    r"relocat\w+ (?:to .{0,30} )?(?:is )?required",
    re.I,
)


def place(location, desc=""):
    """Classify a posting's geography: us | us-remote | taiwan | intl | ?"""
    loc = location or ""
    remote = bool(re.search(r"remote|anywhere|distributed", loc, re.I))
    if TAIWAN_RX.search(loc):
        return "taiwan"
    # a country prefix or name wins over the word "remote"
    if NON_US_RX.search(loc) and not US_RX.search(loc):
        return "intl"
    # A posting labelled remote that then says you must live somewhere specific
    # is not remote. Relocating is normal, so this is not a blocker -- but it
    # should stop claiming to be remote.
    if remote and HIDDEN_LOCATION_RX.search(desc or ""):
        remote = False
    if US_RX.search(loc) or re.search(r"^\s*US-", loc, re.I):
        return "us-remote" if remote else "us"
    if remote:
        return "us-remote"
    return "us" if US_RX.search(desc or "") else "?"


# --------------------------------------------------------------------------
# How far out of reach a role is: one number instead of five separate flags.
# --------------------------------------------------------------------------

SALARY_RX = re.compile(r"\$\s?(\d{2,3})[,.]?(\d{3})?\s?([kK])?\b")
# A long modern data/infra stack in the requirements means a real engineering
# background, whatever the stated years say.
STACK_RX = re.compile(
    r"\bdbt\b|\bspark\b|kubernetes|\bk8s\b|terraform|airflow|kafka|snowflake sql|"
    r"docker|containers?\b|microservices|\bci/cd\b|devops|orchestration|"
    r"golang|\brust\b|\bc\+\+|scala|"
    r"distributed systems|system design",
    re.I,
)


def salary_floor(desc):
    """Lowest plausible annual figure in the posting, or None."""
    vals = []
    for m in SALARY_RX.finditer(desc or ""):
        whole, thousands, k = m.group(1), m.group(2), m.group(3)
        try:
            n = int(whole) * 1000 if (k and not thousands) else int(whole + (thousands or ""))
        except ValueError:
            continue
        if 30_000 <= n <= 1_000_000:
            vals.append(n)
    return min(vals) if vals else None


def gates(desc, location, years, degree, skills, max_years=1):
    """Count the blockers this posting states, and name them."""
    desc = desc or ""
    reasons = []

    if years is not None and years > max_years:
        reasons.append(f"{years}y exp")
    if degree == "deg:STEM":
        reasons.append("STEM degree")
    if "CLEARANCE-HELD" in (skills or ""):
        reasons.append("needs held clearance")

    where = place(location, desc)
    if where == "intl":
        reasons.append("non-US")

    # No gate on seniority wording. "extensive", "proven", "demonstrated" and
    # "deep" appear in junior postings too ("demonstrated interest in",
    # "proven ability to learn"), so gating on them blocked reachable roles.

    floor = salary_floor(desc)
    if floor and floor >= 150_000:
        reasons.append(f"${floor // 1000}k floor")

    if len(STACK_RX.findall(desc)) >= 6:
        reasons.append("deep stack")

    return len(reasons), ", ".join(reasons)


def bar_label(years, degree):
    parts = []
    parts.append("0y" if years is None else f"{years}y")
    if degree:
        parts.append(degree)
    return " ".join(parts)


def lane_of(title):
    """The lane a title falls in, or None. Location is not considered, so this
    can run before a provider has told us where the job is."""
    if not title:
        return None
    if EXCLUDE_TITLE.search(title):
        return None
    if EXCLUDE_DISCIPLINE.search(title):
        return None
    if EXCLUDE_FUNCTION.search(title_head(title)):
        return None
    if EXCLUDE_SHIFT_WORK.search(title):
        return None
    if EXCLUDE_DEGREE_TITLE.search(title):
        return None
    for lane, rx in COMPILED.items():
        if rx.search(title):
            return lane
    return None


def classify(job):
    """Return (lane, junior_flag) or (None, _) if the job is not a match."""
    title = job["title"]
    lane = lane_of(title)
    if lane is None:
        return None, False
    if not LOCATION_OK.search(job["location"] or ""):
        return None, False
    return lane, bool(JUNIOR_HINT.search(title))


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id     TEXT PRIMARY KEY,
    company    TEXT NOT NULL,
    ats        TEXT NOT NULL,
    title      TEXT NOT NULL,
    location   TEXT,
    department TEXT,
    url        TEXT,
    lane       TEXT,
    junior     INTEGER DEFAULT 0,
    min_years  INTEGER,
    degree     TEXT,
    skills     TEXT,
    place      TEXT,
    n_gates    INTEGER,
    gate_why   TEXT,
    updated    TEXT,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at    TEXT NOT NULL,
    company   TEXT NOT NULL,
    ats       TEXT NOT NULL,
    status    TEXT NOT NULL,
    n_total   INTEGER DEFAULT 0,
    n_matched INTEGER DEFAULT 0,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_lane ON jobs(lane);
CREATE INDEX IF NOT EXISTS idx_runs_ran  ON runs(ran_at);
"""

APPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    job_id     TEXT PRIMARY KEY,
    company    TEXT NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT,
    applied_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'applied',
    changed_at TEXT NOT NULL,
    notes      TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_app_status ON applications(status);
"""

STATUSES = ["saved", "applied", "responded", "screen", "interview", "onsite",
            "offer", "rejected", "ghosted", "closed", "withdrawn"]
# "saved" is a shortlist, not an application: it is excluded from the response
# rate, so it measures only roles actually sent.


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # applications live in a separate file, attached so queries read naturally
    conn.execute("ATTACH DATABASE ? AS appsdb", (APPS_PATH,))
    conn.executescript(APPS_SCHEMA.replace("TABLE IF NOT EXISTS applications",
                                           "TABLE IF NOT EXISTS appsdb.applications")
                       .replace("INDEX IF NOT EXISTS idx_app_status ON applications",
                                "INDEX IF NOT EXISTS appsdb.idx_app_status ON applications"))
    conn.execute("CREATE TEMP VIEW IF NOT EXISTS applications AS "
                 "SELECT * FROM appsdb.applications")
    _rescue_applications(conn)
    # migrate databases created before the requirement columns existed
    have = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    for col, decl in (("min_years", "INTEGER"), ("degree", "TEXT"), ("skills", "TEXT"),
                      ("place", "TEXT"), ("n_gates", "INTEGER"), ("gate_why", "TEXT")):
        if col not in have:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
    conn.commit()
    return conn


def _rescue_applications(conn):
    """Carry applications out of an old single-file database, once."""
    row = conn.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' AND name='applications'"
    ).fetchone()
    if not row:
        return
    moved = conn.execute("""INSERT OR IGNORE INTO appsdb.applications
                            SELECT * FROM main.applications""").rowcount
    conn.execute("DROP TABLE main.applications")
    conn.commit()
    if moved:
        print(f"  moved {moved} application(s) into applications.db")


def upsert(conn, job, lane, junior, assessment, now):
    years, degree, skills = assessment
    where = place(job.get("location", ""), job.get("desc", ""))
    ngates, why = gates(job.get("desc", ""), job.get("location", ""), years, degree, skills)
    cur = conn.execute("SELECT job_id FROM jobs WHERE job_id = ?", (job["job_id"],))
    exists = cur.fetchone() is not None
    if exists:
        conn.execute(
            """UPDATE jobs SET last_seen = ?, title = ?, location = ?, url = ?,
                               min_years = ?, degree = ?, skills = ?,
                               place = ?, n_gates = ?, gate_why = ?
               WHERE job_id = ?""",
            (now, job["title"], job["location"], job["url"],
             years, degree, skills, where, ngates, why, job["job_id"]),
        )
        return False
    conn.execute(
        """INSERT INTO jobs (job_id, company, ats, title, location, department, url,
                             lane, junior, min_years, degree, skills,
                             place, n_gates, gate_why,
                             updated, first_seen, last_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (job["job_id"], job["company"], job["ats"], job["title"], job["location"],
         job["department"], job["url"], lane, int(junior), years, degree, skills,
         where, ngates, why, job["updated"], now, now),
    )
    return True


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

LANE_LABEL = {
    "A-trade-support": "A - Trade support / middle office (-> trading desk)",
    "B-technical-support": "B - Technical support / solutions (-> SWE)",
    "C-forward-deployed": "C - Forward deployed / deployment",
    "D-data-ops": "D - Data / business / risk operations",
    "E-early-career": "E - Early career / new grad / internship programs",
}


def write_reports(rows, label, applied=None):
    applied = applied or {}
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d")
    csv_path = os.path.join(OUT_DIR, f"{label}_{stamp}.csv")
    html_path = os.path.join(OUT_DIR, f"{label}_{stamp}.html")

    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["lane", "min_years", "degree", "skills", "junior",
                    "company", "title", "location", "url"])
        for r in rows:
            w.writerow([r["lane"], r["min_years"] if r["min_years"] is not None else 0,
                        r["degree"] or "", r["skills"] or "",
                        "yes" if r["junior"] else "", r["company"],
                        r["title"], r["location"], r["url"]])

    by_lane = {}
    for r in rows:
        by_lane.setdefault(r["lane"], []).append(r)

    def yrs(r):
        return r["min_years"] if r["min_years"] is not None else 0

    reach = sum(1 for r in rows if yrs(r) <= 1)
    stretch = sum(1 for r in rows if yrs(r) == 2)
    far = sum(1 for r in rows if yrs(r) >= 3)

    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>Job hunt - {label} {stamp}</title>",
        "<style>body{font:15px/1.5 -apple-system,Segoe UI,sans-serif;max-width:60rem;"
        "margin:2rem auto;padding:0 1rem;color:#111}h1{font-size:1.4rem}"
        "h2{font-size:1.05rem;margin-top:2rem;border-bottom:1px solid #ddd;padding-bottom:.3rem}"
        "table{border-collapse:collapse;width:100%}td{padding:.45rem .5rem;"
        "border-bottom:1px solid #eee;vertical-align:top}"
        "td.c{white-space:nowrap;color:#555;font-size:.85rem}"
        "td.bar{white-space:nowrap;font-variant-numeric:tabular-nums;font-size:.8rem;"
        "font-weight:600;width:5.5rem}"
        ".y0 td.bar{color:#1a7f37}.y2 td.bar{color:#9a6700}.y3 td.bar{color:#b42318}"
        ".y3{opacity:.62}.sk{color:#777;font-size:.75rem}"
        "a{color:#1a5fb4}.k{font-size:.9rem;color:#444;margin:.2rem 0 1.2rem}"
        ".done{opacity:.4}.done a{color:#555}"
        ".ap{background:#dbeafe;color:#1e40af;font-size:.7rem;padding:.05rem .35rem;"
        "border-radius:3px;text-transform:uppercase;letter-spacing:.03em}"
        "</style></head><body>",
        f"<h1>{len(rows)} roles - {label} - {stamp}</h1>",
        f"<p class='k'><b style='color:#1a7f37'>{reach} need 0-1 years</b> &nbsp;·&nbsp; "
        f"<b style='color:#9a6700'>{stretch} need 2</b> &nbsp;·&nbsp; "
        f"<span style='color:#b42318'>{far} need 3+</span><br>"
        "Years and degree are read out of the posting body, not the title. "
        "<code>deg</code> = degree required, <code>deg?</code> = softened with "
        "\"or equivalent\". Verify before ruling anything out.</p>",
    ]
    for lane in sorted(by_lane):
        items = sorted(by_lane[lane], key=lambda r: (yrs(r), not r["junior"], r["company"]))
        parts.append(f"<h2>{html.escape(LANE_LABEL.get(lane, lane))} ({len(items)})</h2><table>")
        for r in items:
            y = yrs(r)
            cls = "y0" if y <= 1 else ("y2" if y == 2 else "y3")
            st = applied.get(r["job_id"])
            if st:
                cls += " done"
            skills = f"<div class='sk'>{html.escape(r['skills'])}</div>" if r["skills"] else ""
            badge = f" <span class='ap'>{html.escape(st)}</span>" if st else ""
            parts.append(
                f"<tr class='{cls}'>"
                f"<td class='bar'>{html.escape(bar_label(r['min_years'], r['degree'] or ''))}</td>"
                f"<td class='c'>{html.escape(r['company'])}</td>"
                f"<td><a href='{html.escape(r['url'])}'>{html.escape(r['title'])}</a>"
                f"{badge}{skills}</td>"
                f"<td class='c'>{html.escape(r['location'])}</td></tr>"
            )
        parts.append("</table>")
    parts.append("<p class='k' style='margin-top:2rem'>Role data from company "
                 "Greenhouse / Ashby / Lever boards. Some companies discovered via "
                 "<a href='https://remoteok.com'>Remote OK</a> and Hacker News.</p>")
    parts.append("</body></html>")

    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))

    return csv_path, html_path


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def load_companies():
    with open(COMPANIES_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def cmd_fetch(args):
    companies = load_companies()
    conn = connect()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new_ids, ok, failed = [], 0, []

    for entry in companies:
        name, ats, token = entry["name"], entry["ats"], entry["token"]
        try:
            jobs = pull_board(name, ats, token, keep=reachable_title,
                              delay=getattr(args, "delay", 0.0) or 0.0)
        except urllib.error.HTTPError as e:
            failed.append((name, ats, f"HTTP {e.code}"))
            conn.execute("INSERT INTO runs (ran_at,company,ats,status,detail) VALUES (?,?,?,?,?)",
                         (now, name, ats, "error", f"HTTP {e.code}"))
            continue
        except Exception as e:
            why = getattr(e, "reason", None) or e
            failed.append((name, ats, f"{type(e).__name__}: {why}"))
            conn.execute("INSERT INTO runs (ran_at,company,ats,status,detail) VALUES (?,?,?,?,?)",
                         (now, name, ats, "error", f"{type(e).__name__}: {why}"))
            # print failures too, so a run in progress never looks frozen
            print(f"  {name:<22} {ats:<10} failed: {str(why)[:60]}")
            continue

        matched = 0
        for job in jobs:
            lane, junior = classify(job)
            if not lane:
                continue
            a = assess(job.get("desc", ""))
            if args.max_years is not None and a[0] is not None and a[0] > args.max_years:
                continue
            matched += 1
            if upsert(conn, job, lane, junior, a, now):
                new_ids.append(job["job_id"])
        ok += 1
        conn.execute(
            "INSERT INTO runs (ran_at,company,ats,status,n_total,n_matched) VALUES (?,?,?,?,?,?)",
            (now, name, ats, "ok", len(jobs), matched))
        print(f"  {name:<22} {ats:<10} {len(jobs):>4} open  {matched:>3} match")
        conn.commit()
        time.sleep(args.delay)

    conn.commit()

    if args.all:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE last_seen = ? ORDER BY lane, company", (now,)).fetchall()
        label = "all-open"
    else:
        if not new_ids:
            print(f"\n{ok} boards read, {len(failed)} failed. No new roles since last run.")
            _print_failures(failed)
            return
        qs = ",".join("?" * len(new_ids))
        rows = conn.execute(
            f"SELECT * FROM jobs WHERE job_id IN ({qs}) ORDER BY lane, company", new_ids).fetchall()
        label = "new"

    applied = {r["job_id"]: r["status"]
               for r in conn.execute("SELECT job_id, status FROM applications")}
    csv_path, html_path = write_reports(rows, label, applied)
    print(f"\n{ok} boards read, {len(failed)} failed. {len(rows)} roles in report.")
    print(f"  {csv_path}\n  {html_path}")
    _print_failures(failed)


def _print_failures(failed):
    if not failed:
        return
    reasons = {}
    for name, ats, why in failed:
        reasons.setdefault(why.split(":")[0], 0)
        reasons[why.split(":")[0]] += 1

    # One identical failure across every board is a machine problem, not tokens.
    if len(reasons) == 1 and sum(reasons.values()) > 5:
        kind = next(iter(reasons))
        print(f"\nAll {sum(reasons.values())} boards failed the same way ({kind}).")
        print("That is this machine, not the company list. Run: python3 jobhunt.py doctor")
        print(f"  first failure: {failed[0][2]}")
        return

    print("\nBoards that did not answer:")
    for name, ats, why in failed:
        print(f"  {name:<22} {ats:<10} {why}")
    print("\nA 404 means the token is wrong - find the right one with `try <name>`.")


def cmd_try(args):
    """Find which ATS hosts a given token. Turns guessing into a 2-second check."""
    token = args.token
    providers = ("workday",) if "/" in token else ("greenhouse", "ashby", "lever")
    for ats in providers:
        try:
            jobs = pull_board(token, ats, token)
        except Exception as e:
            code = getattr(e, "code", type(e).__name__)
            print(f"  {ats:<11} no   ({code})")
            continue
        where = "POST .../jobs" if ats == "workday" else board_url(ats, token)
        print(f"  {ats:<11} YES  {len(jobs)} open roles   {where}")
        if jobs:
            for j in jobs[:5]:
                print(f"               - {j['title']}  [{j['location']}]")


# --------------------------------------------------------------------------
# Discovery: find companies the watchlist does not know about.
#
# The three ATS providers have no cross-company search, so there is no feed of
# "every company on Greenhouse". What works instead is mining places where
# people post job links, and pulling the token straight out of the URL -- an
# extracted token is known-good, unlike a guessed one.
#
# Sources, both public documented APIs, no scraping and no login:
#   - Hacker News "Ask HN: Who is hiring?" (monthly, startup-heavy)
#     via the Algolia HN API
#   - Remote OK's public JSON feed
# --------------------------------------------------------------------------

HN_THREADS = "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=8"
HN_ITEM = "https://hn.algolia.com/api/v1/items/{}"
REMOTEOK = "https://remoteok.com/api"

ATS_URL_RX = {
    "greenhouse": re.compile(
        r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9_-]{2,40})", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_.-]{2,40})", re.I),
    "lever": re.compile(r"jobs\.lever\.co/([a-z0-9_-]{2,40})", re.I),
}
# Tokens that are the provider's own pages, not a company.
TOKEN_STOPLIST = {
    "embed", "jobs", "job", "boards", "www", "api", "search", "static",
    "assets", "images", "favicon", "robots", "sitemap",
}


def walk_text(node, out):
    """Collect every 'text' field from an arbitrarily nested HN item tree.

    Written shape-agnostically on purpose: the API's nesting can change, and a
    recursive walk cannot break on it the way a fixed path would.
    """
    if isinstance(node, dict):
        t = node.get("text")
        if isinstance(t, str) and t:
            out.append(t)
        for v in node.values():
            walk_text(v, out)
    elif isinstance(node, list):
        for v in node:
            walk_text(v, out)


def extract_tokens(texts):
    """Map (ats, token) -> number of times it appeared."""
    found = {}
    for t in texts:
        blob = html.unescape(t)
        for ats, rx in ATS_URL_RX.items():
            for m in rx.finditer(blob):
                tok = m.group(1).lower().strip("-_.")
                if not tok or tok in TOKEN_STOPLIST or len(tok) < 3:
                    continue
                found[(ats, tok)] = found.get((ats, tok), 0) + 1
    return found


def cmd_discover(args):
    companies = load_companies()
    known = {(e["ats"], e["token"].lower()) for e in companies}
    known_names = {e["name"].lower() for e in companies}
    texts = []

    print("Hacker News 'Who is hiring?':")
    try:
        threads = fetch_json(HN_THREADS).get("hits", [])
    except Exception as e:
        print(f"  failed: {type(e).__name__}: {getattr(e, 'reason', e)}")
        threads = []
    hiring = [h for h in threads if "who is hiring" in (h.get("title") or "").lower()]
    for h in hiring[: args.months]:
        sid = h.get("objectID")
        try:
            item = fetch_json(HN_ITEM.format(sid))
        except Exception as e:
            print(f"  {h.get('title')}: failed ({type(e).__name__})")
            continue
        before = len(texts)
        walk_text(item, texts)
        print(f"  {h.get('title')}  ({len(texts) - before} comments)")
        time.sleep(args.delay)

    print("\nRemote OK:")
    remoteok_rows = []
    try:
        feed = fetch_json(REMOTEOK)
        remoteok_rows = [r for r in feed if isinstance(r, dict) and r.get("company")]
        for r in remoteok_rows:
            texts.append((r.get("description") or "") + " " + (r.get("apply_url") or ""))
        print(f"  {len(remoteok_rows)} postings scanned")
    except Exception as e:
        print(f"  failed: {type(e).__name__}: {getattr(e, 'reason', e)}")

    found = extract_tokens(texts)
    fresh = {k: v for k, v in found.items() if k not in known
             and k[1] not in known_names}

    print(f"\n{len(found)} ATS tokens seen, {len(fresh)} not already on the watchlist.")
    if not fresh:
        return

    ranked = sorted(fresh.items(), key=lambda kv: (-kv[1], kv[0][1]))
    for (ats, tok), n in ranked:
        print(f"  {tok:<28} {ats:<10} seen {n}x")

    if not args.add:
        print(f"\nRe-run with --add to append these {len(fresh)} to companies.json,")
        print("then `fix` to confirm each one answers and `fetch --all` to see roles.")
        return

    for (ats, tok), n in ranked:
        companies.append({"name": tok, "ats": ats, "token": tok,
                          "lane": "?", "verified": False})
    with open(COMPANIES_PATH, "w", encoding="utf-8") as fh:
        json.dump(companies, fh, indent=2)
        fh.write("\n")
    print(f"\nAdded {len(fresh)}. Watchlist is now {len(companies)} companies.")
    print("Next: python3 jobhunt.py fix")


def cmd_fix(args):
    """Probe every company across all three ATSs and repair companies.json.

    Company ATS tokens are guesswork until proven, and a company can migrate
    between providers (Kalshi moved Greenhouse -> Ashby in 2026). Rather than
    hand-maintain the list, try each token everywhere and keep what answers.
    """
    companies = load_companies()
    fixed, confirmed, dead = [], [], []

    for entry in companies:
        name, cur_ats, token = entry["name"], entry["ats"], entry["token"]
        working = None
        counts = {}
        # Try the recorded ATS first: if it answers, keep it. A company that
        # has migrated often leaves a stale board behind on the old provider
        # that still serves old postings, so "first provider that answers"
        # would silently downgrade a correct entry.
        # A workday token names a tenant and site, so it cannot be tried
        # against the other three, and their tokens cannot be tried on workday.
        order = ["workday"] if "/" in token else (
            [cur_ats] + [a for a in ("greenhouse", "ashby", "lever") if a != cur_ats])
        for ats in order:
            try:
                n = len(pull_board(name, ats, token))
            except Exception:
                continue
            counts[ats] = n
            if n > 0:
                working = ats
                break
            time.sleep(args.delay)

        if working is None:
            dead.append((name, token))
            print(f"  DEAD      {name:<22} token '{token}' answers nowhere")
        elif working == cur_ats:
            confirmed.append(name)
            entry["verified"] = True
            print(f"  ok        {name:<22} {working:<10} {counts[working]:>4} roles")
        else:
            fixed.append((name, cur_ats, working))
            entry["ats"] = working
            entry["verified"] = True
            print(f"  FIXED     {name:<22} {cur_ats} -> {working}  ({counts[working]} roles)")
        time.sleep(args.delay)

    with open(COMPANIES_PATH, "w", encoding="utf-8") as fh:
        json.dump(companies, fh, indent=2)
        fh.write("\n")

    print(f"\n{len(confirmed)} confirmed, {len(fixed)} repaired, {len(dead)} dead.")
    if dead:
        print("\nFor each dead one, find the real token from any job link on the")
        print("company's careers page, then edit companies.json:")
        print("  job-boards.greenhouse.io/TOKEN/jobs/123   ->  ats greenhouse, token TOKEN")
        print("  jobs.ashbyhq.com/TOKEN/uuid               ->  ats ashby,      token TOKEN")
        print("  jobs.lever.co/TOKEN/uuid                  ->  ats lever,      token TOKEN")
        for name, token in dead:
            print(f"  - {name} (tried '{token}')")
    print("\ncompanies.json updated. Now run: python3 jobhunt.py fetch --all")


def cmd_raw(args):
    entry = next((e for e in load_companies() if e["name"] == args.company), None)
    if not entry:
        print(f"'{args.company}' not in companies.json")
        return
    if entry["ats"] == "workday":
        host, cxs, _ = workday_base(entry["token"])
        payload = fetch_json(f"{host}{cxs}/jobs",
                             body={"appliedFacets": {}, "limit": WORKDAY_PAGE,
                                   "offset": 0, "searchText": ""})
        jobs = payload.get("jobPostings") or []
    else:
        payload = fetch_json(board_url(entry["ats"], entry["token"]))
        jobs = payload.get("jobs", payload) if isinstance(payload, dict) else payload
    print(json.dumps(jobs[0] if jobs else payload, indent=2)[:4000])


# --------------------------------------------------------------------------
# Application tracking
# --------------------------------------------------------------------------

def find_jobs(conn, terms):
    """Fuzzy-match tracked jobs on company + title. All terms must appear."""
    words = [w.lower() for w in terms if w.strip()]
    if not words:
        return []
    rows = conn.execute("SELECT * FROM jobs ORDER BY company, title").fetchall()
    hits = []
    for r in rows:
        hay = f"{r['company']} {r['title']} {r['location']}".lower()
        if all(w in hay for w in words):
            hits.append(r)
    return hits


def cmd_apply(args):
    conn = connect()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    status = SHORTLIST if getattr(args, "save", False) else "applied"

    if args.manual:
        parts = [p.strip() for p in args.manual.split("|")]
        if len(parts) < 2:
            print('Use: apply --manual "Company | Title | https://url"')
            return
        company, title = parts[0], parts[1]
        url = parts[2] if len(parts) > 2 else ""
        job_id = "manual:" + re.sub(r"[^a-z0-9]+", "-", f"{company} {title}".lower())[:60]
        conn.execute(
            """INSERT OR REPLACE INTO appsdb.applications
               (job_id, company, title, url, applied_at, status, changed_at, notes)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, company, title, url, now, "applied", now, args.note or ""))
        conn.commit()
        print(f"logged: {company} - {title}")
        return

    hits = find_jobs(conn, args.terms)
    if not hits:
        print(f"No tracked job matches {' '.join(args.terms)!r}.")
        print("Run `fetch` first, or use: apply --manual \"Company | Title | url\"")
        return
    if len(hits) > 1:
        print(f"{len(hits)} matches - narrow it down:")
        for r in hits[:15]:
            print(f"  {r['company']:<20} {r['title'][:52]:<52} [{r['location'][:22]}]")
        return

    r = hits[0]
    already = conn.execute("SELECT status, applied_at FROM applications WHERE job_id = ?",
                           (r["job_id"],)).fetchone()
    if already:
        print(f"Already logged {already['applied_at'][:10]} as '{already['status']}':")
        print(f"  {r['company']} - {r['title']}")
        return
    conn.execute(
        """INSERT INTO appsdb.applications
           (job_id, company, title, url, applied_at, status, changed_at, notes)
           VALUES (?,?,?,?,?,?,?,?)""",
        (r["job_id"], r["company"], r["title"], r["url"], now, status, now,
         args.note or ""))
    conn.commit()
    print(f"{status}: {r['company']} - {r['title']}")
    print(f"  {r['url']}")


def cmd_set(args):
    if args.status not in STATUSES:
        print(f"Status must be one of: {', '.join(STATUSES)}")
        return
    conn = connect()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = conn.execute("SELECT * FROM applications").fetchall()
    words = [w.lower() for w in args.terms]
    hits = [r for r in rows
            if all(w in f"{r['company']} {r['title']}".lower() for w in words)]
    if not hits:
        print(f"No application matches {' '.join(args.terms)!r}. See `log`.")
        return
    if len(hits) > 1:
        print(f"{len(hits)} matches - narrow it down:")
        for r in hits:
            print(f"  {r['company']:<20} {r['title'][:55]}")
        return
    r = hits[0]
    conn.execute("UPDATE appsdb.applications SET status = ?, changed_at = ?, "
                 "notes = CASE WHEN ? = '' THEN notes ELSE ? END WHERE job_id = ?",
                 (args.status, now, args.note or "", args.note or "", r["job_id"]))
    conn.commit()
    print(f"{r['company']} - {r['title']}\n  {r['status']} -> {args.status}")


OPEN_STATUSES = ("applied", "responded", "screen", "interview", "onsite")
SHORTLIST = "saved"


def cmd_log(args):
    conn = connect()
    rows = conn.execute("SELECT * FROM applications ORDER BY applied_at DESC").fetchall()
    if not rows:
        print("Nothing logged yet. After you apply:")
        print('  python3 jobhunt.py apply kalshi margin')
        print('  python3 jobhunt.py apply --manual "PrizePicks | Trading Analyst | https://..."')
        return

    today = datetime.now(timezone.utc)
    saved = [r for r in rows if r["status"] == SHORTLIST]
    live = [r for r in rows if r["status"] in OPEN_STATUSES]
    done = [r for r in rows if r["status"] not in OPEN_STATUSES
            and r["status"] != SHORTLIST]

    def show(group, heading):
        if not group:
            return
        print(f"\n{heading}")
        for r in group:
            try:
                age = max(0, (today - datetime.fromisoformat(r["applied_at"])).days)
            except Exception:
                age = "?"
            chase = ""
            if r["status"] == "applied" and isinstance(age, int) and age >= 10:
                chase = "  <- no reply in 10+ days"
            note = f"\n      {r['notes']}" if r["notes"] else ""
            print(f"  {str(age) + 'd':>5}  {r['status']:<10} {r['company']:<18} "
                  f"{r['title'][:46]}{chase}{note}")

    show(saved, f"SHORTLIST - not applied yet ({len(saved)})")
    show(live, f"OPEN ({len(live)})")
    if args.all:
        show(done, f"CLOSED ({len(done)})")
    elif done:
        print(f"\n{len(done)} closed - `log --all` to see them")

    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("\n" + "  ".join(f"{k}:{v}" for k, v in sorted(counts.items())))
    applied = len(rows) - len(saved)
    replied = sum(v for k, v in counts.items()
                  if k not in ("applied", "ghosted", SHORTLIST))
    if applied >= 10:
        print(f"response rate: {replied}/{applied} = {100 * replied / applied:.0f}%")


def cmd_doctor(args):
    """Diagnose why fetching fails, and name the fix."""
    print(f"python      {sys.version.split()[0]}  {sys.executable}")
    print(f"openssl     {ssl.OPENSSL_VERSION}")
    paths = ssl.get_default_verify_paths()
    print(f"cafile      {paths.cafile}")
    print(f"capath      {paths.capath}")

    try:
        import certifi
        print(f"certifi     installed -> {certifi.where()}")
        have_certifi = True
    except ImportError:
        print("certifi     not installed")
        have_certifi = False

    host = "boards-api.greenhouse.io"
    try:
        print(f"dns         {host} -> {socket.gethostbyname(host)}")
        dns_ok = True
    except Exception as e:
        print(f"dns         FAIL {e}")
        dns_ok = False

    url = f"https://{host}/v1/boards/stripe/jobs"
    verified_ok = unverified_ok = False
    try:
        fetch_json(url)
        verified_ok = True
        print("https       OK (certificate verified)")
    except NoTrustStore as e:
        print(f"https       FAIL {e}")
    except Exception as e:
        print(f"https       FAIL {type(e).__name__}: {getattr(e, 'reason', e)}")

    if not verified_ok:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            urllib.request.urlopen(req, timeout=TIMEOUT,
                                   context=ssl._create_unverified_context())
            unverified_ok = True
            print("https       OK only with verification disabled")
        except Exception as e:
            print(f"unverified  FAIL {type(e).__name__}: {getattr(e, 'reason', e)}")

    print("\n--- diagnosis ---")
    if verified_ok:
        print("Everything works. Run: python3 jobhunt.py fetch")
        return
    if not dns_ok:
        print("Name resolution is failing. Check your VPN or DNS settings.")
        return
    if unverified_ok and not have_certifi:
        print("HTTPS works but the certificate will not verify, and certifi is absent.")
        print("Almost always this Python has no usable root certificate store.")
        print("On macOS, the python.org installer ships a script that installs it:")
        print("\n  /Applications/Python\\ 3.x/Install\\ Certificates.command")
        print("\n(replace 3.x with your version; `ls /Applications | grep -i python` shows it)")
        print("\nOr, without admin rights:")
        print("\n  python3 -m pip install --user certifi")
        print("\nThis tool picks up certifi automatically once installed.")
        print("\nIt will not disable certificate verification to work around this.")
        return
    if unverified_ok:
        print("A trust store exists but the chain still fails to verify.")
        print("Something is intercepting HTTPS - a VPN, Little Snitch, or a proxy.")
        return
    print("Outbound HTTPS is blocked entirely. Check VPN, firewall or network.")


def cmd_status(args):
    conn = connect()
    last = conn.execute("SELECT MAX(ran_at) AS t FROM runs").fetchone()["t"]
    if not last:
        print("No runs recorded yet.")
        return
    print(f"Last run: {last}\n")
    for r in conn.execute(
            "SELECT * FROM runs WHERE ran_at = ? ORDER BY status, company", (last,)):
        if r["status"] == "ok":
            print(f"  ok     {r['company']:<22} {r['n_total']:>4} open  {r['n_matched']:>3} match")
        else:
            print(f"  ERROR  {r['company']:<22} {r['detail']}")
    tot = conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()["c"]
    print(f"\n{tot} roles tracked in total.")


# --------------------------------------------------------------------------
# Self-test: verifies parsing and matching with no network access.
# Fixtures copy the real response shapes field-for-field.
# --------------------------------------------------------------------------

FIXTURES = {
    "greenhouse": {
        "jobs": [
            {"id": 1, "title": "Trade Support Analyst", "absolute_url": "https://x/1",
             "location": {"name": "New York, NY"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 2, "title": "Senior Trading Operations Analyst", "absolute_url": "https://x/2",
             "location": {"name": "New York, NY"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 3, "title": "Technical Support Engineer", "absolute_url": "https://x/3",
             "location": {"name": "Remote - US"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 4, "title": "Trade Support Analyst", "absolute_url": "https://x/4",
             "location": {"name": "Singapore"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 5, "title": "Chef", "absolute_url": "https://x/5",
             "location": {"name": "New York, NY"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 6, "title": "2027 Sales and Trading Internships - NYC",
             "absolute_url": "https://x/6", "location": {"name": "New York"},
             "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 7, "title": "Early Career Rotational Program",
             "absolute_url": "https://x/7", "location": {"name": "Remote - US"},
             "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 8, "title": "Internal Audit Director", "absolute_url": "https://x/8",
             "location": {"name": "New York, NY"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 9, "title": "2027 Early Career Electrical Engineer",
             "absolute_url": "https://x/9", "location": {"name": "Costa Mesa, California"},
             "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 10, "title": "Propulsion Integration Engineer", "absolute_url": "https://x/10",
             "location": {"name": "Costa Mesa, California"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"id": 11, "title": "Bastrop Campus Planning Coordinator",
             "absolute_url": "https://x/11", "location": {"name": "Bastrop, TX"},
             "updated_at": "2026-12-01T00:00:00Z"},
        ],
        "meta": {"total": 11},
    },
    "ashby": {
        "jobs": [
            {"id": "a1", "title": "Margin Operations (Overnight)", "department": "Risk",
             "team": "Risk", "employmentType": "FullTime", "location": "New York Office",
             "secondaryLocations": [], "publishedAt": "2026-11-01", "isListed": True,
             "isRemote": False, "workplaceType": "OnSite",
             "jobUrl": "https://y/a1", "applyUrl": "https://y/a1/application"},
            {"id": "a2", "title": "Operations Associate", "department": "Ops", "team": "Ops",
             "employmentType": "FullTime", "location": "New York", "secondaryLocations": [],
             "publishedAt": "2026-11-02", "isListed": True, "isRemote": True,
             "workplaceType": "Remote", "jobUrl": "https://y/a2", "applyUrl": "https://y/a2/a"},
            {"id": "a3", "title": "Head of Market Risk", "department": "Risk", "team": "Risk",
             "employmentType": "FullTime", "location": "New York", "secondaryLocations": [],
             "publishedAt": "2026-11-03", "isListed": True, "isRemote": False,
             "workplaceType": "OnSite", "jobUrl": "https://y/a3", "applyUrl": "https://y/a3/a"},
            {"id": "a4", "title": "Support Operations", "department": "Support", "team": "Support",
             "employmentType": "FullTime", "location": "New York", "secondaryLocations": [],
             "publishedAt": "2026-11-04", "isListed": False, "isRemote": False,
             "workplaceType": "OnSite", "jobUrl": "https://y/a4", "applyUrl": "https://y/a4/a"},
        ]
    },
    "lever": [
        {"id": "l1", "text": "Deployment Strategist, New Grad",
         "categories": {"commitment": "Full-time", "location": "New York, NY",
                        "team": "Echo", "allLocations": ["New York, NY"]},
         "createdAt": 1764000000000, "hostedUrl": "https://z/l1", "applyUrl": "https://z/l1/apply"},
        {"id": "l2", "text": "Staff Forward Deployed Engineer",
         "categories": {"commitment": "Full-time", "location": "New York, NY",
                        "team": "Echo", "allLocations": ["New York, NY"]},
         "createdAt": 1764000000000, "hostedUrl": "https://z/l2", "applyUrl": "https://z/l2/apply"},
    ],
}

EXPECTED = {
    ("greenhouse", "Trade Support Analyst", "New York, NY"): "A-trade-support",
    ("greenhouse", "Technical Support Engineer", "Remote - US"): "B-technical-support",
    ("greenhouse", "2027 Sales and Trading Internships - NYC", "New York"): "E-early-career",
    ("greenhouse", "Early Career Rotational Program", "Remote - US"): "E-early-career",
    ("ashby", "Margin Operations (Overnight)", "New York Office"): "A-trade-support",
    ("ashby", "Operations Associate", "New York (Remote)"): "D-data-ops",
    ("lever", "Deployment Strategist, New Grad", "New York, NY"): "C-forward-deployed",
}


ASSESS_CASES = [
    ("At least 3 years of experience in a trading environment.", (3, "", "")),
    ("1 to 2 years of experience in listed derivatives. Bachelor's degree in "
     "finance. Pivot tables, VLOOKUPs.", (1, "deg:quant", "Excel")),
    ("Bachelor's degree or equivalent in a numerate field. Minimum 1 year of "
     "professional experience. SQL, Excel, Python.", (1, "deg?", "SQL Python Excel")),
    ("A bachelor's degree preferred but not required. One to three years of "
     "experience in DFS preferred but not required.", (None, "deg?", "")),
    ("Knowledge of Python/SQL/Excel. Undergraduate students graduating between "
     "December 2027 and June 2028.", (None, "", "SQL Python Excel GRAD-WINDOW")),
    ("Unlimited PTO. After 5 years you get a sabbatical. 401(k) matching.", (None, "", "")),
    # "maintain" without "active/current" is eligibility, which a US citizen clears
    ("Must maintain a U.S. Secret security clearance. 3+ years of experience in "
     "field operations.", (3, "", "clearance-eligible")),
    ("Currently holds an Active Secret Clearance. 2 years of experience.",
     (2, "", "CLEARANCE-HELD")),
    ("2+ years of experience in exchange operations or an ATS.", (2, "", "")),
    ("No prior experience necessary. We will train you.", (None, "", "")),
    ("Bachelor's degree in computer science, data science, physics, mathematics, "
     "or engineering discipline.", (None, "deg:STEM", "")),
    ("Bachelor's degree required. 2 years of experience in operations.",
     (2, "deg:any", "")),
    ("Bachelor's degree in Mechanical Engineering. 3 years of experience.",
     (3, "deg:STEM", "")),
    # real posting text: the figure sits under a qualifications heading with no
    # experience word anywhere near it
    ("turning recurring themes from the field into specific asks that shape the "
     "roadmap BASIC QUALIFICATIONS: 3+ years in a customer-facing technical role "
     "(Field Engineering, Solutions Engineering or Architecture, pre-sales)",
     (3, "", "")),
    ("Equity vests over 4 years with a 1 year cliff.", (None, "", "")),
    ("Founded 12 years ago, we are the market leader.", (None, "", "")),
    ("You have 4+ years building distributed systems.", (4, "", "")),
]


def cmd_selftest(args):
    failures = []
    got = {}

    # escaped-HTML bodies must survive detag
    sample = "&lt;p&gt;1+ year of experience. Bachelor&#39;s degree or equivalent.&lt;/p&gt;"
    if "<p>" in detag(sample) or "&#39;" in detag(sample):
        failures.append("detag left markup or entities behind")

    for desc, expected in ASSESS_CASES:
        actual = assess(desc)
        if actual != expected:
            failures.append(f"ASSESS {desc[:40]!r} -> {actual}, expected {expected}")
    for ats, payload in FIXTURES.items():
        jobs = NORMALIZERS[ats]("fixture", payload)
        for job in jobs:
            lane, junior = classify(job)
            if lane:
                got[(ats, job["title"], job["location"])] = lane
            # structural checks
            for field in ("job_id", "title", "url", "location"):
                if field not in job:
                    failures.append(f"{ats}: normalizer dropped field '{field}'")
            if not job["url"]:
                failures.append(f"{ats}: empty url for {job['title']!r}")

    for key, lane in EXPECTED.items():
        if key not in got:
            failures.append(f"MISS  expected match not found: {key}")
        elif got[key] != lane:
            failures.append(f"LANE  {key} -> {got[key]}, expected {lane}")

    extra = set(got) - set(EXPECTED)
    for key in sorted(extra):
        failures.append(f"EXTRA unexpected match: {key} -> {got[key]}")

    # junior detection
    gh = NORMALIZERS["greenhouse"]("fixture", FIXTURES["greenhouse"])
    lv = NORMALIZERS["lever"]("fixture", FIXTURES["lever"])
    _, jr = classify(lv[0])
    if not jr:
        failures.append("JUNIOR 'New Grad' not flagged as junior")
    _, jr2 = classify(gh[0])
    if jr2:
        failures.append("JUNIOR plain 'Trade Support Analyst' wrongly flagged junior")

    print(f"requirement parsing: {len(ASSESS_CASES) - sum(1 for f in failures if f.startswith('ASSESS'))}"
          f"/{len(ASSESS_CASES)} cases")
    print(f"title matching:      {len(got)}/{len(EXPECTED)} cases")
    for key in sorted(got):
        print(f"  ok  {key[1]:<36} [{key[2]}] -> {got[key]}")
    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(f"  {f}")
        sys.exit(1)
    print("\nselftest passed - parsing, filtering and lane assignment all correct")


def cmd_serve(args):
    import webui
    webui.serve(port=args.port, open_browser=not args.no_browser)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="fetch all boards, report new roles")
    f.add_argument("--all", action="store_true", help="report every open match, not just new")
    f.add_argument("--delay", type=float, default=0.5, help="seconds between boards")
    f.add_argument("--max-years", type=int, default=None, metavar="N",
                   help="drop roles whose body demands more than N years (try 2)")
    f.set_defaults(func=cmd_fetch)

    t = sub.add_parser("try", help="find which ATS hosts a token")
    t.add_argument("token")
    t.set_defaults(func=cmd_try)

    r = sub.add_parser("raw", help="dump one raw posting")
    r.add_argument("company")
    r.set_defaults(func=cmd_raw)

    d = sub.add_parser("doctor", help="diagnose why fetching fails")
    d.set_defaults(func=cmd_doctor)

    fx = sub.add_parser("fix", help="probe every company and repair companies.json")
    fx.add_argument("--delay", type=float, default=0.3, help="seconds between requests")
    fx.set_defaults(func=cmd_fix)

    dc = sub.add_parser("discover", help="find companies not yet on the watchlist")
    dc.add_argument("--add", action="store_true", help="append what it finds to companies.json")
    dc.add_argument("--months", type=int, default=3, help="how many HN hiring threads to mine")
    dc.add_argument("--delay", type=float, default=0.5)
    dc.set_defaults(func=cmd_discover)

    ap = sub.add_parser("apply", help="log an application")
    ap.add_argument("terms", nargs="*", help="words matching a tracked role, e.g. kalshi margin")
    ap.add_argument("--manual", metavar='"Co | Title | url"',
                    help="log a role the tool never saw")
    ap.add_argument("--note", default="", help="free-text note")
    ap.add_argument("--save", action="store_true",
                    help="shortlist it instead of recording an application")
    ap.set_defaults(func=cmd_apply)

    se = sub.add_parser("set", help="change an application's status")
    se.add_argument("status", help=" | ".join(STATUSES))
    se.add_argument("terms", nargs="+", help="words matching a logged application")
    se.add_argument("--note", default="")
    se.set_defaults(func=cmd_set)

    lg = sub.add_parser("log", help="show your applications and response rate")
    lg.add_argument("--all", action="store_true", help="include closed ones")
    lg.set_defaults(func=cmd_log)

    sv = sub.add_parser("serve", help="open the web UI (everything in one place)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--no-browser", action="store_true")
    sv.set_defaults(func=cmd_serve)

    s = sub.add_parser("status", help="per-company health of the last run")
    s.set_defaults(func=cmd_status)

    st = sub.add_parser("selftest", help="verify parsing with no network")
    st.set_defaults(func=cmd_selftest)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
