# jobhunt

Reads company job boards and reports new openings, with each posting's stated
requirements extracted from its description.

## Why

Job boards and aggregators keep expired postings listed for weeks after the
role has closed, so a search result is often already dead.

Greenhouse, Ashby and Lever each publish a JSON feed — the same one their
customers' careers pages call. These feeds contain only currently-open
postings; a role disappears from the feed when it closes. jobhunt reads these
feeds directly and does not use aggregators.

| Provider | Endpoint |
|---|---|
| Greenhouse | `boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true` |
| Ashby | `api.ashbyhq.com/posting-api/job-board/<token>` |
| Lever | `api.lever.co/v0/postings/<token>?mode=json` |

## Run it

Python 3.9+, no dependencies.

```bash
python3 jobhunt.py serve
```

Serves a UI at `http://127.0.0.1:8765`, bound to localhost.

There is also a CLI: `fetch`, `discover`, `fix`, `apply`, `log`, `doctor`.
See [DOCS.md](DOCS.md).

## What it does

**Blocker scoring.** Each role carries a count of the things standing between
you and it: years beyond your ceiling, a closed STEM degree list, a clearance
you must already hold, a non-US location, a salary floor above $150k, or six or
more deep-infrastructure technologies. Zero means apply, one means stretch, two
or more means skip. Rows sort by blockers first.

Every blocker is something objective. Softer signals — "extensive experience",
"proven track record" — are deliberately not counted, because they appear in
junior postings too and blocked reachable roles. A hidden role is invisible; a
bad one costs a glance.

**Requirement extraction.** Each description is parsed for the minimum years of
experience it asks for, what kind of degree it demands, and whether it mentions
SQL, Python, Excel, a security clearance or a graduation-year requirement.
Degrees are classified by field, because "Bachelor's degree" and "Bachelor's in
computer science, physics or an engineering discipline" are different
requirements: `deg?` softened by "or equivalent", `any deg` for no named field,
`quant` where the list includes business or economics, and `STEM` for a closed
technical list. Rows sort by years ascending and are
coloured by tier.

**Incremental reporting.** State is kept in SQLite, split in two: `applications.db` holds what you saved
and applied to and is never regenerated; `jobhunt.db` is a disposable cache of
roles that a Refresh rebuilds. A run reports only postings that were not
present in previous runs.

**Company discovery.** `discover` reads the monthly Hacker News "Who is
hiring?" thread and the Remote OK feed, and takes ATS tokens from the job
links in the text rather than guessing them. Pasting a job link into the UI
adds that company to the watchlist.

**Application tracking.** **save** shortlists a role to come back to;
**applied** records that you sent it. Shortlisted rows stay bright and survive
"hide applied", and are excluded from the response rate so the denominator
stays honest. Applications with no reply after 10 days get flagged.

## Configuring

`companies.json` is the watchlist. 195 companies ship with it, each one probed
against the live API before being added. Edit it directly, add companies from
the UI, or run `fix` to re-probe every entry and repair it; companies migrate
between providers and leave stale boards behind.

Filters are at the top of `jobhunt.py`: `TITLE_PATTERNS` selects roles,
`EXCLUDE_TITLE` and `EXCLUDE_DISCIPLINE` drop them, `LOCATION_OK` sets the
geography. They are configured for operations, support and early-career roles
in the US.

## Tests

```bash
python3 jobhunt.py selftest     # no dependencies
pytest                          # same cases, plus more
```

Covers requirement parsing, the three normalizers, lane assignment, the
exclusion filters, and ATS token extraction.

## Limitations

- Requirement extraction is regex over prose. It is accurate on most postings
  and wrong on unusually worded ones. Check a posting before ruling it out.
- A role at a company not listed in `companies.json` will not be seen. None of
  the three providers offers cross-company search, so the watchlist has to be
  maintained. `discover` and the UI's add box exist for this.
- Only Greenhouse, Ashby and Lever are supported. Workday and iCIMS, which
  most large banks and enterprises use, do not publish comparable feeds.
