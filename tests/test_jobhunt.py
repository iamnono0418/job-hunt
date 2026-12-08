"""Pytest wrapper around the built-in checks, so `pytest` works from a clone.

The same cases run via `python3 jobhunt.py selftest`, which needs no
dependencies at all.
"""
import os
import sys

import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jobhunt as J  # noqa: E402


@pytest.mark.parametrize("desc,expected", J.ASSESS_CASES)
def test_requirements_are_read_from_the_body(desc, expected):
    assert J.assess(desc) == expected


@pytest.mark.parametrize("ats", sorted(J.FIXTURES))
def test_normalizers_produce_the_common_shape(ats):
    jobs = J.NORMALIZERS[ats]("fixture", J.FIXTURES[ats])
    assert jobs
    for job in jobs:
        for field in ("job_id", "title", "location", "url", "desc"):
            assert field in job, f"{ats} normalizer dropped {field}"
        assert job["url"], f"{ats} produced an empty url for {job['title']!r}"


def _classify_fixtures():
    got = {}
    for ats, payload in J.FIXTURES.items():
        for job in J.NORMALIZERS[ats]("fixture", payload):
            lane, _ = J.classify(job)
            if lane:
                got[(ats, job["title"], job["location"])] = lane
    return got


@pytest.mark.parametrize("key,lane", sorted(J.EXPECTED.items()))
def test_expected_titles_land_in_the_right_lane(key, lane):
    assert _classify_fixtures().get(key) == lane


def test_no_unexpected_matches():
    assert set(_classify_fixtures()) == set(J.EXPECTED)


@pytest.mark.parametrize("title", [
    "Senior Trading Operations Analyst",
    "Head of Market Risk",
    "2027 Early Career Electrical Engineer",
    "Propulsion Integration Engineer",
    "Bastrop Campus Planning Coordinator",
    "Internal Audit Director",
    "Chef",
])
def test_out_of_reach_titles_are_filtered(title):
    lane, _ = J.classify({"title": title, "location": "New York, NY"})
    assert lane is None


@pytest.mark.parametrize("location", ["Singapore", "London, UK", "Bangalore"])
def test_non_us_locations_are_filtered(location):
    lane, _ = J.classify({"title": "Trade Support Analyst", "location": location})
    assert lane is None


@pytest.mark.parametrize("text,ats,token", [
    ("apply at https://boards.greenhouse.io/acme/jobs/1", "greenhouse", "acme"),
    ("https://job-boards.greenhouse.io/acme/jobs/1", "greenhouse", "acme"),
    ("https://boards.greenhouse.io/embed/job_board?for=acme", "greenhouse", "acme"),
    ("we&#x27;re at https://jobs.ashbyhq.com/bolt-finance/8a1f", "ashby", "bolt-finance"),
    ("see jobs.lever.co/northwind/abc", "lever", "northwind"),
])
def test_ats_tokens_are_extracted_from_links(text, ats, token):
    assert (ats, token) in J.extract_tokens([text])


def test_provider_paths_are_not_mistaken_for_companies():
    assert ("lever", "www") not in J.extract_tokens(["https://jobs.lever.co/www/x"])


def test_comment_trees_are_walked_at_any_depth():
    tree = {"text": "https://jobs.ashbyhq.com/alpha/1", "children": [
        {"text": "https://boards.greenhouse.io/beta/jobs/2", "children": [
            {"text": "jobs.lever.co/gamma/3", "children": []}]}]}
    out = []
    J.walk_text(tree, out)
    assert {t for _, t in J.extract_tokens(out)} == {"alpha", "beta", "gamma"}


@pytest.mark.parametrize("location,expected", [
    ("New York, NY", "us"),
    ("Remote, United States", "us-remote"),
    ("US-CA-Remote", "us-remote"),
    ("Remote", "us-remote"),
    ("Costa Mesa, California", "us"),
    ("GB-United Kingdom-Remote", "intl"),
    ("PL-Poland-Remote", "intl"),
    ("MY-Malaysia-Remote", "intl"),
    ("Remote - Australia", "intl"),
    ("Singapore (Remote)", "intl"),
    ("Brussels (Remote)", "intl"),
    ("Seoul, South Korea (Remote)", "intl"),
    ("Taipei, Taiwan", "taiwan"),
])
def test_remote_does_not_mean_us(location, expected):
    assert J.place(location) == expected


@pytest.mark.parametrize("salary_text,floor", [
    ("The base salary range for this role is $250,000 - $300,000.", 250000),
    ("$95,000 - $120,000 plus equity", 95000),
    ("Compensation: $180K-$250K", 180000),
    ("no salary listed here", None),
])
def test_salary_floor(salary_text, floor):
    assert J.salary_floor(salary_text) == floor


def _g(desc, location):
    return J.gates(desc, location, *J.assess(desc))


def test_remote_label_is_overridden_by_a_location_requirement():
    """Relocating is normal, so this is not a blocker -- but it is not remote."""
    desc = ("Location Requirement: Must be based in D.C., Maryland, or Virginia. "
            "Extensive experience with Database and Data Warehouse technology.")
    assert J.place("US-DE-Remote", desc) == "us"
    assert J.place("US-DE-Remote", "Fully remote role, work anywhere.") == "us-remote"


@pytest.mark.parametrize("desc,blocks", [
    ("Eligible to obtain and maintain an active U.S. security clearance.", False),
    ("Must be able to obtain and maintain a Secret security clearance.", False),
    ("U.S. clearance eligibility may be required depending on program.", False),
    ("Must maintain a U.S. Secret security clearance.", False),
    ("Currently holds an Active Secret Clearance.", True),
    ("Must possess an active TS/SCI clearance.", True),
])
def test_only_a_held_clearance_blocks(desc, blocks):
    """A US citizen clears "eligible to obtain"; at one defense board that was
    2,035 of 2,077 clearance mentions."""
    _, why = _g(desc, "Costa Mesa, California")
    assert ("held clearance" in why) is blocks


def test_non_us_remote_is_a_blocker():
    n, why = _g("Hands on experience with SQL and Python.", "GB-United Kingdom-Remote")
    assert "non-US" in why


@pytest.mark.parametrize("desc", [
    "Demonstrated interest in data. Proven ability to learn quickly.",
    "A deep curiosity about markets. 1 year of experience. SQL a plus.",
    "Extensive experience and proven expertise in data warehousing.",
])
def test_seniority_wording_alone_never_blocks(desc):
    """These phrases appear in junior postings too, so gating on them
    blocked reachable roles."""
    _, why = _g(desc, "New York, NY")
    assert "senior" not in why


@pytest.mark.parametrize("desc,location", [
    ("Bachelor's degree in a quantitative field preferred (Business, Finance, and "
     "Economics preferred). Strong experience with SQL and Python required.", "New York"),
    ("1+ years experience. Bachelor's degree or equivalent practical experience. "
     "SQL required.", "Remote"),
    ("Bachelor's degree required. 1 year of experience.", "New York, New York"),
    ("No degree required. Experience with Linux and APIs preferred.", "Remote - US"),
])
def test_reachable_roles_have_no_blockers(desc, location):
    n, why = _g(desc, location)
    assert n == 0, why


def test_blockers_stack_up():
    desc = ("Bachelor's degree in computer science or engineering discipline. "
            "3+ years of experience. Currently holds an Active Secret Clearance.")
    n, why = _g(desc, "Costa Mesa, California")
    assert n >= 3, why


# --------------------------------------------------------------------------
# A graduation window is tagged, never blocked. A self-paced degree has no
# fixed date, so the posting has to be read.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("desc,tag", [
    ("Pursuing a bachelor's with an expected graduation date between "
     "December 2027 and June 2028.", "GRAD-WINDOW"),
    ("Undergraduate students graduating in 2027. SQL a plus.", "GRAD-WINDOW"),
    ("Open to the class of 2027.", "GRAD-WINDOW"),
    ("Must be currently enrolled in an accredited degree program.", "enrolled"),
    ("Must be pursuing a bachelor's degree. SQL a plus.", "enrolled"),
    ("Rising senior preferred.", "enrolled"),
])
def test_graduation_timing_is_tagged_not_blocked(desc, tag):
    _, _, skills = J.assess(desc)
    assert tag in skills
    _, why = J.gates(desc, "New York, NY", *J.assess(desc))
    assert "grad" not in why.lower()


# --------------------------------------------------------------------------
# A title's head is the role. What follows is usually the team, product or
# customer segment, so function words are matched against the head alone.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Operations Associate, Starbucks Barista, Queens, #1025",
    "Forklift Operations Associate, Richmond, CA",
    "Seasonal Operations Associate - Distribution Center, Cherry Hill",
    "Product Design Intern (Summer 2027)",
    "2027 Tax Intern, New York City",
    "Supply Chain Intern Summer 2027",
    "EHS Intern (Summer 2027)",
    "PhD GenAI Research Scientist Intern",
    "2027 Summer Intern, MS/PhD, Software Engineer",
    "Investment Analyst MBA Intern",
    "2027 Early Career Industrial Engineer",
    "New Grad 2027 - Aerodynamics Engineer I",
    "Autonomy Engineer Intern, Computer Vision / Deep Learning",
])
def test_shift_work_wrong_function_and_higher_degrees_are_filtered(title):
    lane, _ = J.classify({"title": title, "location": "New York, NY"})
    assert lane is None


@pytest.mark.parametrize("title", [
    "Field Engineer (Developer Platform), Retail",
    "Forward Deployed Engineer (FDE) - Communications, Media & Games",
    "Solutions Engineer - Highway, Safety, and Transit",
    "Forward Deployed Engineer Intern (HR Technology)",
    "Trading Operations Analyst",
    "Associate, Global Trading Operations",
    "Technical Support Engineer, Triage & Discovery",
    "Specialist, Market Operations",
])
def test_a_segment_in_the_tail_does_not_filter_the_role(title):
    lane, _ = J.classify({"title": title, "location": "New York, NY"})
    assert lane is not None, f"{title!r} was filtered but is reachable"


# --------------------------------------------------------------------------
# Workday. The shapes below were captured from cmegroup/cme_careers on
# 2026-12-08. The list endpoint returns twenty at a time with no description;
# the description needs one request per posting.
# --------------------------------------------------------------------------

def _wd_stub(total=25, record=None):
    """Stands in for fetch_json. Records every call so the test can assert how
    many requests a board actually costs."""
    def post(path, i):
        return {"title": f"Trade Support Analyst {i}" if i % 2 == 0
                         else f"Senior Propulsion Engineer {i}",
                "externalPath": f"/job/Chicago---20-S-Wacker/role-{i}_{1000 + i}",
                "locationsText": "Chicago - 20 S. Wacker",
                "postedOn": "Posted Yesterday",
                "bulletFields": []}

    def fake(url, body=None):
        if record is not None:
            record.append((url, "POST" if body else "GET"))
        if body is not None:
            off, lim = body["offset"], body["limit"]
            return {"total": total,
                    "jobPostings": [post(url, i) for i in range(off, min(off + lim, total))]}
        return {"jobPostingInfo": {
            "jobDescription": "<p>2+ years of experience. SQL required.</p>",
            "country": {"descriptor": "United States of America"},
        }}
    return fake


@pytest.mark.parametrize("token,expected", [
    ("cmegroup/cme_careers", ("cmegroup", "cme_careers", "wd1")),
    ("cmegroup/cme_careers/wd5", ("cmegroup", "cme_careers", "wd5")),
])
def test_workday_token_names_a_tenant_and_site(token, expected):
    assert J.workday_parts(token) == expected


@pytest.mark.parametrize("token", ["cmegroup", "", "a/b/c/d", "a/b/xx1"])
def test_a_bare_token_is_not_a_workday_token(token):
    with pytest.raises(ValueError):
        J.workday_parts(token)


def test_workday_pages_until_the_total_is_reached(monkeypatch):
    calls = []
    monkeypatch.setattr(J, "fetch_json", _wd_stub(total=25, record=calls))
    jobs = J.fetch_workday("cme", "cmegroup/cme_careers")
    assert len(jobs) == 25
    assert [m for _, m in calls] == ["POST", "POST"]   # 20 + 5, no detail calls
    assert all(j["desc"] == "" for j in jobs)


def test_workday_fetches_a_description_only_for_titles_that_survive(monkeypatch):
    calls = []
    monkeypatch.setattr(J, "fetch_json", _wd_stub(total=10, record=calls))
    jobs = J.fetch_workday("cme", "cmegroup/cme_careers", keep=J.reachable_title)
    gets = [u for u, m in calls if m == "GET"]
    # half the stub titles are propulsion roles, which the filters drop
    assert 0 < len(gets) < 10
    with_desc = [j for j in jobs if j["desc"]]
    assert all("Trade Support" in j["title"] for j in with_desc)
    assert all("SQL" in j["desc"] for j in with_desc)


def test_workday_rows_carry_a_usable_url_and_country(monkeypatch):
    monkeypatch.setattr(J, "fetch_json", _wd_stub(total=2))
    jobs = J.fetch_workday("cme", "cmegroup/cme_careers", keep=lambda t, l: True)
    j = jobs[0]
    assert j["ats"] == "workday"
    assert j["url"].startswith("https://cmegroup.wd1.myworkdayjobs.com/en-US/cme_careers/job/")
    assert "United States" in j["location"]
    assert j["job_id"].startswith("wd:cmegroup/cme_careers:")


def test_workday_has_no_single_feed_url():
    with pytest.raises(ValueError):
        J.board_url("workday", "cmegroup/cme_careers")


def test_a_location_count_does_not_hide_a_multi_city_posting(monkeypatch):
    """A list entry can say "4 Locations" instead of naming one. Filtering on
    that would drop every posting open in more than one city."""
    seen = []

    def fake(url, body=None):
        if body is not None:
            return {"total": 1, "jobPostings": [{
                "title": "Trade Support Analyst",
                "externalPath": "/job/x/role_1",
                "locationsText": "4 Locations", "postedOn": "Posted Today"}]}
        seen.append(url)
        return {"jobPostingInfo": {
            "jobDescription": "<p>SQL required.</p>",
            "location": "New York, NY",
            "country": {"descriptor": "United States of America"}}}

    monkeypatch.setattr(J, "fetch_json", fake)
    monkeypatch.setattr(J, "WORKDAY_DELAY", 0)
    jobs = J.fetch_workday("x", "t/s", keep=J.reachable_title, delay=0)
    assert len(seen) == 1, "the posting was dropped before its location was known"
    assert "New York" in jobs[0]["location"]
    assert J.classify(jobs[0])[0] is not None


def test_workday_retries_a_rate_limit(monkeypatch):
    tries = []

    def fake(url, body=None):
        tries.append(url)
        if len(tries) < 3:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        return {"total": 0, "jobPostings": []}

    monkeypatch.setattr(J, "fetch_json", fake)
    monkeypatch.setattr(J, "time", type("t", (), {"sleep": staticmethod(lambda _: None)}))
    assert J.workday_get("u", body={}, delay=0) == {"total": 0, "jobPostings": []}
    assert len(tries) == 3
