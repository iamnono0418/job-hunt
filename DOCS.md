# jobhunt

Pulls open roles from company ATS boards and reports only what's new since the
last run. Standard library only — no `pip install`.

## Why it doesn't produce dead links

Greenhouse, Ashby and Lever each serve a public JSON feed — the same endpoint
their own careers page calls:

| ATS | Endpoint | Shape (verified 2026-12-07) |
|---|---|---|
| Greenhouse | `boards-api.greenhouse.io/v1/boards/<token>/jobs` | `{jobs:[{id, title, location:{name}, absolute_url, updated_at}], meta:{total}}` |
| Ashby | `api.ashbyhq.com/posting-api/job-board/<token>` | `{jobs:[{id, title, department, location, isRemote, isListed, jobUrl, applyUrl, publishedAt}]}` |
| Lever | `api.lever.co/v0/postings/<token>?mode=json` | `[{id, text, categories:{location, team}, hostedUrl, applyUrl, createdAt}]` |

Those feeds contain **only currently-open postings**. When a job closes it
disappears from the feed. That is the entire reason this tool is accurate and a
scraper of LinkedIn or an aggregator is not.

**Deliberately excluded:** LinkedIn, Indeed, ZipRecruiter, 99.market,
cryptocurrencyjobs.co, crypto-careers, sports-careers. They retain expired
postings for weeks or months, so including them would reintroduce the problem
this tool exists to solve. Use them to *discover* a company name, then add that
company here.

## The web UI (start here)

```bash
python3 jobhunt.py serve
```

Opens http://127.0.0.1:8765 in your browser and that is the whole tool:
Refresh / Discover / Fix as buttons with live output, roles grouped by lane
with the requirement bar on each row, filters for max years and
degree-not-hard-required, an **applied** button on every row, and an
Applications tab with statuses, ages, chase flags and your response rate.

Three tabs: **Roles**, **Applications**, and **Companies** — where you add to
the watchlist by pasting any job link you find anywhere. The token is read out
of the URL, the board is checked on the spot, and the company is added
verified. A bare company name works too; it probes all three providers.

Binds 127.0.0.1 only, so nothing is reachable from outside the machine.
Leave the terminal window open while you use it; Ctrl-C stops it.

The commands below all still work and do the same things.

## Commands

```bash
python3 jobhunt.py selftest      # verify parsing with no network (do this first)
python3 jobhunt.py fetch         # fetch all boards, report NEW roles only
python3 jobhunt.py fetch --all   # report every open match, not just new
python3 jobhunt.py fetch --max-years 2   # drop anything demanding 3+ years
python3 jobhunt.py fix           # probe all boards, repair companies.json
python3 jobhunt.py discover      # find companies not yet on the watchlist
python3 jobhunt.py doctor        # diagnose why fetching fails
python3 jobhunt.py status        # per-company health of the last run
python3 jobhunt.py try ramp      # which ATS hosts this token?
python3 jobhunt.py raw kalshi    # dump one raw posting
```

### If every board fails

`fetch` detects when all boards fail the same way and tells you it is the
machine, not the company list. Run `doctor`.

The usual cause on macOS is a Python with no root certificate store — the
python.org installer ships the certificates but does not install them, so
`ssl.get_default_verify_paths().cafile` is `None` and every HTTPS request dies
with `CERTIFICATE_VERIFY_FAILED`. Fix:

```bash
/Applications/Python\ 3.x/Install\ Certificates.command
```

`ls /Applications | grep -i python` shows your version. That fixes every Python
program on the machine, not just this one. Without admin rights,
`python3 -m pip install --user certifi` works instead — this tool picks certifi
up automatically.

It will not disable certificate verification to get around this.

Reports land in `reports/` as both CSV and a styled HTML page grouped by lane,
with junior/entry/associate/intern titles highlighted.

Two SQLite files, deliberately separate:

- `applications.db` — what you saved and applied to. **The only thing here that
  cannot be regenerated.** Keep it across updates.
- `jobhunt.db` — a disposable cache of scraped roles. Delete it whenever;
  a Refresh rebuilds and re-scores it. Deleting it does not touch your
  applications.

Opening an older single-file database moves its applications into
`applications.db` automatically, once.

## Fixing the company list

`companies.json` has 195 companies, every one probed against the live API
before being added. The list is weighted toward mid-size companies and
startups. A large company posts more roles overall but a smaller share of them
are entry level, and the applicant pool is far bigger. A 60-person company
posts fewer roles, more of which are generalist.

Tokens are guesswork until proven, and companies migrate between providers
(Kalshi moved Greenhouse → Ashby in 2026). Rather than maintain the list by
hand, run:

```bash
python3 jobhunt.py fix
```

That probes every company across all three ATSs, rewrites `companies.json`
with whichever one answers, marks it verified, and lists any token that
answers nowhere. Run it once now, then whenever a board starts failing.

To fix a dead one by hand:

```bash
python3 jobhunt.py try plaid
#   greenhouse  YES  61 open roles   https://boards-api.greenhouse.io/v1/boards/plaid/jobs
#   ashby       no   (HTTP 404)
#   lever       no   (HTTP 404)
```

Then edit that company's `ats` and `token` in `companies.json`.

To add a company, find its token from any job link on its careers page:
`job-boards.greenhouse.io/<token>/jobs/123` → token is `<token>`.

## How the 89 were chosen, and how to grow the list

There is no master list to filter. None of the three providers offers
cross-company search, so nothing can enumerate "every company on Greenhouse"
— which is why this tool is company-first (watch N companies, see all their
roles) rather than role-first.

The 153 were picked by hand against three tests, then each token was probed
against the live board (roughly half of a first pass of guesses were wrong,
so none were taken on trust):

1. **Does the business imply the lane?** Lane A needs a trading desk, exchange,
   brokerage, clearing or fund-admin operation. Lane B needs a product
   technical enough that customers file hard tickets.
2. **US, weighted to NYC / NJ / LA.**
3. **Size mix.** Smaller firms have a much higher entry-level share and a
   fraction of the applicants, so roughly a third of the list is deliberately
   30-400 person companies.

Three ways to grow it, in order of effort:

- **Companies tab** — paste any job link you come across. Instant, verified.
- **`discover`** — mines HN and Remote OK monthly for tokens (below).
- **Targeted search** — in Google, `site:job-boards.greenhouse.io "trade
  support analyst" "New York"` surfaces companies you have never heard of,
  searching by *role* rather than by company. Paste any hit into the
  Companies tab.

## Adding a Workday board

Exchanges, clearing houses and brokers are mostly on Workday. Its token names a
tenant and a site rather than a company:

```json
{"name": "cmegroup", "ats": "workday", "token": "cmegroup/cme_careers"}
```

A tenant not on the `wd1` host takes a third part: `theocc/careers/wd5`.

Workday answers 429 under a fast loop, so requests are spaced and a 429 is
retried with a widening wait rather than failing the board. A list entry gives
a count rather than a place when a job is open in several cities ("4
Locations"); the title alone decides whether to fetch that one, and the real
location comes from the detail response.

The pair cannot be guessed. Open the company's careers page, find the link to
`<tenant>.<wd>.myworkdayjobs.com/en-US/<site>`, and check it:

```bash
python3 jobhunt.py try cmegroup/cme_careers
```

A token containing a slash is only tried against Workday, and a token without
one is never tried against it.

## Growing the watchlist: `discover`

A role at a company not listed in `companies.json` will not be seen.
`discover` adds companies without scraping anything:

```bash
python3 jobhunt.py discover            # show what it finds
python3 jobhunt.py discover --add      # append them, then run `fix`
```

It mines two public documented APIs for **ATS links**, then pulls the token
from the job links in the text rather than guessing them, which is why these
entries almost always survive `fix`:

- **Hacker News "Ask HN: Who is hiring?"** via the Algolia HN API. Posted
  monthly, several hundred comments, heavily startup and devtools — exactly
  the Lane B companies the curated list is thin on. `--months 3` reads the
  last three threads.
- **Remote OK's** public JSON feed.

Neither needs a login. LinkedIn and Indeed are not used: both prohibit
scraping, and neither gives up an ATS token anyway.

Run `discover --add` monthly, right after a new HN thread appears, then `fix`.

## Tracking what you applied to

The database remembers your applications, and the report dims and badges
anything already logged so you never apply twice.

```bash
# shortlist something to come back to
python3 jobhunt.py apply --save virtu trading

# log an application by matching words against a tracked role
python3 jobhunt.py apply kalshi margin --note "cover note cited Brier 0.2133"

# log something the tool never saw
python3 jobhunt.py apply --manual "PrizePicks | Trading Analyst | https://..."

# move it along
python3 jobhunt.py set responded prizepicks --note "recruiter emailed"
python3 jobhunt.py set interview kalshi

# see everything, with age and your real response rate
python3 jobhunt.py log
python3 jobhunt.py log --all
```

Statuses: `saved applied responded screen interview onsite offer rejected
ghosted closed withdrawn`. `saved` is a shortlist, not an application.

`log` splits open from closed, shows days since applying, and flags anything
sitting at `applied` for 10+ days as worth chasing. Once you pass ten
applications it prints your actual response rate — which is the only number
that tells you whether the résumé or the targeting needs work.

## Reading the bar

Each row carries what the posting body actually demands, pulled from the
description rather than the title:

| Shown | Means |
|---|---|
| `0y` | no years-of-experience figure anywhere in the posting |
| `2y` | the lowest experience figure in the body is 2 years |
| `deg?` | softened nearby by "or equivalent", "preferred", "in lieu of" |
| `any deg` | a degree in no particular field |
| `quant` | a field list that includes business, finance, economics or "related field" |
| `STEM` | a closed list of technical fields only — CS, data science, physics, maths, engineering |
| `SQL` `Python` `Excel` | named in the posting |
| `GRAD-WINDOW` | states a graduation window. A tag, not a blocker |
| `enrolled` | requires current enrolment but names no window. Not a blocker |
| `clearance-eligible` | must be *able to obtain* one — a US-person filter, not a blocker |
| `CLEARANCE-HELD` | must already hold an active clearance — a blocker |

Each row also carries a **blocker count**: years above your ceiling, a closed
STEM degree list, a clearance you already hold, a non-US location, a salary
floor above $150k, or four or more deep-infrastructure technologies. The UI's
**blockers** selector defaults to "at most 1". A role with zero is one you can
apply to today.

"Remote" on its own is not a location: boards emit `PL-Poland-Remote` and
`GB-United Kingdom-Remote`, which mean remote *within that country*. The
**where** selector defaults to US and US-remote.

Rows are sorted easiest-first inside each lane and colour-coded: green for
0–1 years, amber for 2, faded red for 3+. The header counts each tier.

A range takes its lower bound ("3-5 years" → `3y`), and the lowest qualifying
figure in the posting wins, since postings often state a hard minimum and a
softer preference. Years only register when an experience word sits nearby, so
"unlimited PTO after 3 years" does not count.

## The lanes

| Lane | What | Leads to |
|---|---|---|
| A | Trade support, middle office, settlement, clearing, margin ops | A trading desk |
| B | Technical support, solutions, implementation, production support | SWE |
| C | Forward deployed, deployment strategist, technical operations | Either |
| D | Data / business / risk operations | Either |
| E | Early career, new grad, rotational, analyst programs, internships | Either |

Lane E matches on the hiring pipeline rather than the function, because those
postings gate on a graduation window instead of years of experience. It also
surfaces early-career roles in unrelated fields, so an "Early Career
Electrical Engineer" will appear. No other lane catches graduate programmes.

## Why the list looks senior-heavy

Entry-level postings close within days. Senior postings stay open for months.
The set of currently-open roles is therefore skewed senior regardless of the
filters, while the set of newly-posted roles is more balanced.

Plain `fetch` reports only what appeared since the last run. `--all` shows the
accumulated backlog, which is useful once. Running daily also means applying
in the first few days a role is open.

Title patterns live in `TITLE_PATTERNS` at the top of `jobhunt.py`. Edit them
freely — `selftest` will tell you if you break the matcher.

## Filters

- **Seniority excluded:** senior, staff, principal, lead, director, head, VP,
  chief, manager, architect, II/III/IV. Checked before the title match.
- **Engineering disciplines excluded:** mechanical, electrical, aerospace,
  propulsion, avionics, firmware, embedded, manufacturing, RF, materials and
  the rest. Without this, space and defense boards flood lane E with roles
  like "2027 Early Career Electrical Engineer" -- which state no years
  requirement, so they render green and reachable when they are neither.
- **Wrong function excluded:** design, UX, tax, accounting, audit, treasury,
  compensation, recruiting, HR, EHS, supply chain, procurement, marketing,
  legal, retail. Lane E matches on the hiring pipeline, so without this it
  returns every intern a company posts. Matched against the title's head only
  -- the part before the first comma, dash or bracket -- because what follows
  is usually the team or customer segment. "Field Engineer (Developer
  Platform), Retail" is a field engineering role.
- **Shift work excluded:** barista, forklift, driver, courier, picker, packer,
  cashier, store associate, distribution centre, seasonal. Matched against the
  whole title, because "Operations Associate, Starbucks Barista" names the work
  in the tail.
- **Higher degrees in the title excluded:** PhD, MBA, MS, master's, post-doc.
- **Locations kept:** remote, US, NY, NJ, LA, CA, SF, Chicago, Austin, Boston,
  Miami, Greenwich, Stamford. Everything else dropped.
- **Duplicates collapsed:** one row per company and title, with the rest
  counted as extra locations. A requisition number is stripped first. A row you
  saved or applied to is the one kept, so your own record cannot vanish into a
  collapsed group.
- **Junior flag:** titles containing junior, entry level, associate, analyst I,
  new grad, graduate, intern, apprentice, 2027, 2028 get highlighted.

## Daily cron

On a Linux VPS:

```bash
crontab -e
# 07:00 daily, log everything
0 7 * * * cd /path/to/jobhunt && /usr/bin/python3 jobhunt.py fetch >> cron.log 2>&1
```

On macOS, `cron` works but only while the machine is awake. Use
`launchd` with `StartCalendarInterval` if you want it to fire after a wake, or
just run it by hand each morning — it takes about thirty seconds.

To get the report emailed, append to the cron line:

```bash
&& mail -s "new roles" you@example.com < reports/new_$(date +%F).html
```

## Known limits

- **No Workday or iCIMS.** ICE (283 open reqs), Nasdaq, Cboe, DTCC and most
  banks run those, and they need session handling rather than a clean JSON
  feed. Check those boards by hand.
- **No gambling domains.** PrizePicks, FanDuel and DraftKings are reachable
  from a normal browser but may be blocked on some networks.
- **Requirement extraction is approximate.** The bar column comes from regex
  over the posting body. It is accurate on most postings and wrong on
  unusually worded ones. Check a posting before ruling it out.
- **One-item overlap is deliberate.** A role you miss by exactly one
  requirement still shows up, unless you pass `--max-years`. Apply to those.
