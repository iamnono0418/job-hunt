# jobhunt

Reads company job boards and reports new openings, with each posting's stated
requirements extracted from its description.

## Why

Job boards and aggregators keep expired postings listed for weeks after the
role has closed, so a search result is often no longer live.

Greenhouse, Ashby and Lever each publish a JSON feed — the same one their
customers' careers pages call. These feeds contain only currently-open
postings, and a role disappears from the feed when it closes. jobhunt reads
these feeds directly and does not use aggregators.

| Provider | Endpoint |
|---|---|
| Greenhouse | `boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true` |
| Ashby | `api.ashbyhq.com/posting-api/job-board/<token>` |
| Lever | `api.lever.co/v0/postings/<token>?mode=json` |
| Workday | `POST <tenant>.<wd>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` |

Workday works differently from the other three. There is no single feed: a POST
returns twenty postings at a time with no description, and each description
needs a second request. Titles are filtered first, so a description is fetched
only for the postings that survive, and a board of 300 costs fifteen list
requests and a few dozen detail requests rather than 300. A Workday token names
a tenant and a site instead of a company, as in `cmegroup/cme_careers`, with an
optional host number for tenants not on `wd1`.

Workday matters because exchanges, clearing houses and brokers are mostly on it,
and those are the employers that post trade support and settlement roles.

## Run it

Python 3.9+, no dependencies.

```bash
python3 jobhunt.py serve
```

Serves a UI at `http://127.0.0.1:8765`, bound to localhost.

There is also a CLI: `fetch`, `discover`, `fix`, `apply`, `log`, `doctor`.
See [DOCS.md](DOCS.md).

## What it does

**Blocker scoring.** Each role carries a count of the requirements it states
that you do not meet: years above the ceiling you set, a degree restricted to
technical fields, a clearance you must already hold, a location outside the
US, a salary floor above $150k, or six or more deep-infrastructure
technologies. Rows sort by that count.

Only requirements that can be read directly off the posting are counted.
Phrases like "extensive experience" and "proven track record" are not, because
they appear in junior postings as often as senior ones.

**Requirement extraction.** Each description is parsed for the minimum years
of experience it asks for, what kind of degree it requires, and whether it
mentions SQL, Python, Excel, a security clearance or a graduation year.

Degrees are classified by field, since "Bachelor's degree" and "Bachelor's in
computer science, physics or an engineering discipline" are different
requirements. The classes are `deg?` when softened by "or equivalent",
`any deg` when no field is named, `quant` when the field list includes
business or economics, and `STEM` when the list is closed to technical fields.

**Incremental reporting.** A run reports only postings that were not present
in previous runs. State is kept in two SQLite files. `applications.db` holds
what you saved and applied to. `jobhunt.db` is a cache of scraped roles that a
refresh rebuilds, and deleting it does not affect your applications.

**Company discovery.** `discover` reads the monthly Hacker News "Who is
hiring?" thread and the Remote OK feed, and takes ATS tokens from the job
links found in the text rather than guessing them. Pasting a job link into the
UI adds that company to the watchlist.

**Application tracking.** `save` shortlists a role to come back to. `applied`
records that you sent it. Shortlisted roles are not counted in the response
rate. Applications with no reply after 10 days are flagged.

## Configuring

`companies.json` is the watchlist. 195 companies ship with it, each one probed
against the live API before being added. Edit it directly, add companies from
the UI, or run `fix` to re-probe every entry and repair it. Companies migrate
between providers and leave stale boards behind, so `fix` keeps a confirmed
entry rather than replacing it with whichever provider answers first.

Filters are at the top of `jobhunt.py`. `TITLE_PATTERNS` selects roles,
`EXCLUDE_TITLE` and `EXCLUDE_DISCIPLINE` drop them, and `LOCATION_OK` sets the
geography. They are written for operations, support and early-career roles in
the US.

## Tests

```bash
python3 jobhunt.py selftest     # no dependencies
pytest                          # same cases, plus more
```

Covers requirement parsing, the three normalizers, lane assignment, the
exclusion filters, location classification and ATS token extraction.

## Limitations

- Requirement extraction is regex over prose. It is accurate on most postings
  and wrong on unusually worded ones. Check a posting before ruling it out.
- A role at a company not listed in `companies.json` will not be seen. None of
  the three providers offers cross-company search, so the watchlist has to be
  maintained. `discover` and the UI's add box exist for this.
- Greenhouse, Ashby, Lever and Workday are supported. iCIMS is not, and
  publishes no comparable feed.
- A Workday tenant and site cannot be guessed from a company name. Find them in
  the link from the company's own careers page, then check the pair with
  `try <tenant>/<site>`.
- `LOCATION_OK` is written for US roles, so coverage of other countries is
  incidental.
