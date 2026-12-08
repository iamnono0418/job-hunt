"""Local web UI for jobhunt. Standard library only.

Started with `python3 jobhunt.py serve`. Binds 127.0.0.1 so nothing is exposed
off the machine. Long tasks (fetch / discover / fix) run on a worker thread and
stream their output to the page, so the browser never hangs on a request.
"""

import argparse
import json
import re
import socket
import sqlite3
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO

import jobhunt as J

# ---------------------------------------------------------------- task runner

TASK = {"name": None, "running": False, "lines": [], "started": None, "done": None}
TASK_LOCK = threading.Lock()


class Tee(StringIO):
    """Captures print() from the cmd_* functions and appends it to TASK."""

    def write(self, s):
        if s and s.strip():
            with TASK_LOCK:
                TASK["lines"].append(s.rstrip("\n"))
                del TASK["lines"][:-400]
        return len(s)

    def flush(self):
        pass


def run_task(name, fn, args):
    import contextlib
    with TASK_LOCK:
        TASK.update(name=name, running=True, lines=[], started=time.time(), done=None)
    try:
        with contextlib.redirect_stdout(Tee()):
            fn(args)
    except SystemExit:
        pass
    except Exception as e:
        with TASK_LOCK:
            TASK["lines"].append(f"ERROR {type(e).__name__}: {e}")
    finally:
        with TASK_LOCK:
            TASK.update(running=False, done=time.time())


def start_task(name):
    with TASK_LOCK:
        if TASK["running"]:
            return False, f"{TASK['name']} is still running"
    ns = argparse.Namespace
    if name == "fetch":
        fn, args = J.cmd_fetch, ns(all=True, delay=0.4, max_years=None)
    elif name == "fetch-new":
        fn, args = J.cmd_fetch, ns(all=False, delay=0.4, max_years=None)
    elif name == "discover":
        fn, args = J.cmd_discover, ns(add=True, months=3, delay=0.5)
    elif name == "fix":
        fn, args = J.cmd_fix, ns(delay=0.3)
    else:
        return False, f"unknown task {name}"
    threading.Thread(target=run_task, args=(name, fn, args), daemon=True).start()
    return True, "started"


# ------------------------------------------------------------------- data api

def db():
    conn = sqlite3.connect(J.DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.executescript(J.SCHEMA)
    conn.execute("ATTACH DATABASE ? AS appsdb", (J.APPS_PATH,))
    conn.executescript(
        J.APPS_SCHEMA.replace("TABLE IF NOT EXISTS applications",
                              "TABLE IF NOT EXISTS appsdb.applications")
        .replace("INDEX IF NOT EXISTS idx_app_status ON applications",
                 "INDEX IF NOT EXISTS appsdb.idx_app_status ON applications"))
    conn.execute("CREATE TEMP VIEW IF NOT EXISTS applications AS "
                 "SELECT * FROM appsdb.applications")
    J._rescue_applications(conn)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    for col, decl in (("min_years", "INTEGER"), ("degree", "TEXT"), ("skills", "TEXT")):
        if col not in have:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
    conn.commit()
    return conn


# Companies post one role in many cities as many postings. Collapsing them
# keeps one row and counts the rest, so a board with fifteen cities does not
# push everything else off the screen. A store or requisition number is
# removed first, since it makes otherwise identical titles unique.
REQ_NUM = re.compile(r"\s*#\s*\d+")


def dupe_key(company, title):
    return company, REQ_NUM.sub("", title or "").strip(" ,-").lower()


def collapse(rows):
    """One row per (company, title). Counts the rest as extra locations."""
    groups = {}
    for r in rows:
        groups.setdefault(dupe_key(r["company"], r["title"]), []).append(r)
    out = []
    for group in groups.values():
        # A row the user saved or applied to has to be the one that survives,
        # or their own record disappears from the list.
        group.sort(key=lambda r: (r["status"] is None, r["gates"], r["first_seen"]))
        head = dict(group[0])
        others = [r["location"] for r in group[1:] if r["location"]]
        head["also"] = sorted(set(others) - {head["location"]})
        head["dupes"] = len(group) - 1
        out.append(head)
    return out


def roles_payload():
    conn = db()
    applied = {r["job_id"]: r["status"]
               for r in conn.execute("SELECT job_id, status FROM applications")}
    out = []
    for r in conn.execute("SELECT * FROM jobs"):
        out.append({
            "job_id": r["job_id"], "company": r["company"], "title": r["title"],
            "location": r["location"] or "", "url": r["url"] or "",
            "lane": r["lane"] or "?", "years": r["min_years"],
            "degree": r["degree"] or "", "skills": r["skills"] or "",
            "junior": bool(r["junior"]), "first_seen": (r["first_seen"] or "")[:10],
            "place": r["place"] or "?", "gates": r["n_gates"] if r["n_gates"] is not None else 0,
            "why": r["gate_why"] or "",
            "last_seen": (r["last_seen"] or "")[:10],
            "status": applied.get(r["job_id"]),
        })
    out = collapse(out)
    last = conn.execute("SELECT MAX(ran_at) AS t FROM runs").fetchone()["t"]
    nboards = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE ran_at = ? AND status='ok'", (last,)
    ).fetchone()["c"] if last else 0
    nfail = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE ran_at = ? AND status='error'", (last,)
    ).fetchone()["c"] if last else 0
    conn.close()
    return {"roles": out, "last_run": last, "boards_ok": nboards, "boards_failed": nfail,
            "lane_labels": J.LANE_LABEL, "statuses": J.STATUSES}


def companies_payload():
    companies = J.load_companies()
    conn = db()
    last = conn.execute("SELECT MAX(ran_at) AS t FROM runs").fetchone()["t"]
    health, counts = {}, {}
    if last:
        for r in conn.execute("SELECT * FROM runs WHERE ran_at = ?", (last,)):
            health[r["company"]] = r["status"]
            counts[r["company"]] = r["n_matched"]
    for r in conn.execute("SELECT company, COUNT(*) AS c FROM jobs GROUP BY company"):
        counts.setdefault(r["company"], r["c"])
    conn.close()
    out = []
    for e in companies:
        out.append({**e, "health": health.get(e["name"], "unknown"),
                    "matches": counts.get(e["name"], 0)})
    return {"companies": out, "lanes": ["A", "B", "C", "D", "AD", "?"]}


def add_company(text, lane):
    """Accept a bare token, a careers URL, or any job link; work out the ATS."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "message": "Paste a company name or any job link."}

    companies = J.load_companies()
    known = {(e["ats"], e["token"].lower()) for e in companies}
    names = {e["name"].lower() for e in companies}

    found = J.extract_tokens([text])
    candidates = [(ats, tok) for (ats, tok) in found]
    if not candidates:
        # not a URL: treat the text as a token and probe each provider
        tok = J.re.sub(r"[^a-z0-9_-]+", "", text.lower())
        if not tok:
            return {"ok": False, "message": "Could not read a company name from that."}
        candidates = [(ats, tok) for ats in ("greenhouse", "ashby", "lever")]

    # Probe every provider and keep the one with the MOST roles, not the first
    # that answers: companies migrate and leave a stale board behind that still
    # serves old postings (Kalshi's abandoned Greenhouse board returns 28 while
    # its live Ashby board has 41).
    best = None
    for ats, tok in candidates:
        if (ats, tok) in known or tok in names:
            return {"ok": False, "message": f"{tok} is already on the watchlist."}
        try:
            payload = J.fetch_json(J.board_url(ats, tok))
        except Exception:
            continue
        n = len(J.NORMALIZERS[ats](tok, payload))
        if n and (best is None or n > best[2]):
            best = (ats, tok, n)

    if best:
        ats, tok, n = best
        companies.append({"name": tok, "ats": ats, "token": tok,
                          "lane": lane or "?", "verified": True})
        with open(J.COMPANIES_PATH, "w", encoding="utf-8") as fh:
            json.dump(companies, fh, indent=2)
            fh.write("\n")
        return {"ok": True, "message": f"Added {tok} ({ats}) - {n} open roles. "
                                       f"Hit Refresh roles to pull them in.",
                "name": tok, "ats": ats, "roles": n}

    tried = ", ".join(sorted({t for _, t in candidates}))
    return {"ok": False, "message":
            f"No Greenhouse, Ashby or Lever board answers for '{tried}'. "
            f"Open the company's careers page, click any job, and paste that link instead."}


def remove_company(name):
    companies = J.load_companies()
    keep = [e for e in companies if e["name"] != name]
    if len(keep) == len(companies):
        return {"ok": False, "message": "not found"}
    with open(J.COMPANIES_PATH, "w", encoding="utf-8") as fh:
        json.dump(keep, fh, indent=2)
        fh.write("\n")
    return {"ok": True}


def apps_payload():
    conn = db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM applications ORDER BY applied_at DESC")]
    conn.close()
    now = datetime.now(timezone.utc)
    for r in rows:
        try:
            r["age_days"] = max(0, (now - datetime.fromisoformat(r["applied_at"])).days)
        except Exception:
            r["age_days"] = None
    applied = [r for r in rows if r["status"] != J.SHORTLIST]
    total = len(applied)
    replied = sum(1 for r in applied if r["status"] not in ("applied", "ghosted"))
    return {"apps": rows, "total": total, "replied": replied,
            "saved": len(rows) - total,
            "rate": (100.0 * replied / total) if total else None,
            "open_statuses": list(J.OPEN_STATUSES), "shortlist": J.SHORTLIST,
            "statuses": J.STATUSES}


# ---------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    server_version = "jobhunt"

    def log_message(self, *a):
        pass  # keep the terminal clean

    def _send(self, obj, code=200, ctype="application/json"):
        body = (obj if isinstance(obj, bytes)
                else json.dumps(obj).encode() if ctype == "application/json"
                else obj.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/":
            return self._send(PAGE, ctype="text/html")
        if p == "/api/roles":
            return self._send(roles_payload())
        if p == "/api/apps":
            return self._send(apps_payload())
        if p == "/api/companies":
            return self._send(companies_payload())
        if p == "/api/task":
            with TASK_LOCK:
                return self._send({
                    "name": TASK["name"], "running": TASK["running"],
                    "lines": TASK["lines"][-120:],
                    "elapsed": round(time.time() - TASK["started"], 1) if TASK["started"] else None,
                    "finished": TASK["done"] is not None and not TASK["running"],
                })
        return self._send({"error": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send({"error": "bad json"}, 400)
        p = self.path.split("?")[0]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        if p == "/api/run":
            ok, msg = start_task(data.get("task", ""))
            return self._send({"ok": ok, "message": msg}, 200 if ok else 409)

        if p == "/api/company/add":
            return self._send(add_company(data.get("text"), data.get("lane")))

        if p == "/api/company/remove":
            return self._send(remove_company(data.get("name")))

        if p == "/api/apply":
            conn = db()
            jid = data.get("job_id")
            if jid:
                r = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                if not r:
                    conn.close()
                    return self._send({"error": "unknown job"}, 404)
                st = data.get("status") or "applied"
                conn.execute(
                    """INSERT OR IGNORE INTO appsdb.applications
                       (job_id, company, title, url, applied_at, status, changed_at, notes)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (jid, r["company"], r["title"], r["url"], now, st, now,
                     data.get("note", "")))
            else:
                company = (data.get("company") or "").strip()
                title = (data.get("title") or "").strip()
                if not company or not title:
                    conn.close()
                    return self._send({"error": "company and title required"}, 400)
                jid = "manual:" + J.re.sub(r"[^a-z0-9]+", "-",
                                           f"{company} {title}".lower())[:60]
                conn.execute(
                    """INSERT OR REPLACE INTO appsdb.applications
                       (job_id, company, title, url, applied_at, status, changed_at, notes)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (jid, company, title, data.get("url", ""), now, "applied", now,
                     data.get("note", "")))
            conn.commit()
            conn.close()
            return self._send({"ok": True, "job_id": jid})

        if p == "/api/status":
            st = data.get("status")
            if st not in J.STATUSES:
                return self._send({"error": "bad status"}, 400)
            conn = db()
            if st == "__delete__":
                conn.execute("DELETE FROM appsdb.applications WHERE job_id = ?", (data.get("job_id"),))
            else:
                conn.execute(
                    "UPDATE appsdb.applications SET status=?, changed_at=? WHERE job_id=?",
                    (st, now, data.get("job_id")))
            conn.commit()
            conn.close()
            return self._send({"ok": True})

        if p == "/api/unapply":
            conn = db()
            conn.execute("DELETE FROM appsdb.applications WHERE job_id = ?", (data.get("job_id"),))
            conn.commit()
            conn.close()
            return self._send({"ok": True})

        if p == "/api/note":
            conn = db()
            conn.execute("UPDATE appsdb.applications SET notes=?, changed_at=? WHERE job_id=?",
                         (data.get("note", ""), now, data.get("job_id")))
            conn.commit()
            conn.close()
            return self._send({"ok": True})

        return self._send({"error": "not found"}, 404)


def free_port(preferred):
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return preferred


def serve(port=8765, open_browser=True):
    port = free_port(port)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"jobhunt UI -> {url}")
    print("Leave this window open. Ctrl-C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


PAGE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>jobhunt</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  color:#111;background:#fafafa}
header{position:sticky;top:0;z-index:10;background:#fff;border-bottom:1px solid #e3e3e3;
  padding:.7rem 1rem;display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}
h1{font-size:1rem;margin:0 .6rem 0 0;font-weight:700;letter-spacing:-.01em}
button{font:inherit;padding:.32rem .7rem;border:1px solid #ccc;background:#fff;
  border-radius:6px;cursor:pointer}
button:hover{background:#f2f2f2}button:disabled{opacity:.45;cursor:default}
button.p{background:#111;color:#fff;border-color:#111}button.p:hover{background:#333}
.tab{border:none;background:none;padding:.3rem .6rem;border-radius:6px;color:#666}
.tab.on{background:#eef2ff;color:#1e40af;font-weight:600}
main{padding:1rem;max-width:1200px;margin:0 auto}
.bar{display:flex;gap:.6rem;align-items:center;flex-wrap:wrap;margin-bottom:.8rem;
  font-size:.85rem;color:#444}
input[type=search],input[type=text]{font:inherit;padding:.3rem .5rem;border:1px solid #ccc;
  border-radius:6px}
input[type=search]{min-width:200px}
label{display:inline-flex;gap:.25rem;align-items:center;cursor:pointer;white-space:nowrap}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e3e3e3;
  border-radius:8px;overflow:hidden}
th{text-align:left;font-size:.72rem;text-transform:uppercase;letter-spacing:.04em;
  color:#777;padding:.5rem;border-bottom:1px solid #e3e3e3;background:#fcfcfc}
td{padding:.45rem .5rem;border-bottom:1px solid #f0f0f0;vertical-align:top}
tr:last-child td{border-bottom:none}
td.yr{white-space:nowrap;font-weight:700;font-size:.8rem;width:7rem;
  font-variant-numeric:tabular-nums}
.dg{font-size:.65rem;font-weight:600;padding:.05rem .25rem;border-radius:3px;
  background:#f1f1f1;vertical-align:1px}
.dg.r{background:#fee4e2;color:#b42318}.dg.a{background:#fef0c7;color:#9a6700}
.dg.g{background:#dcfce7;color:#166534}
.g{color:#1a7f37}.a{color:#9a6700}.r{color:#b42318}
tr.dim{opacity:.42}
td.co{white-space:nowrap;color:#555;font-size:.85rem;width:9rem;overflow:hidden;
  text-overflow:ellipsis;max-width:9rem}
span.dupe{background:#eceff4;color:#555;border-radius:3px;padding:0 .25rem;font-size:.72rem}
td.lo{white-space:nowrap;color:#777;font-size:.8rem;width:11rem;overflow:hidden;
  text-overflow:ellipsis;max-width:11rem}
a{color:#1a5fb4;text-decoration:none}a:hover{text-decoration:underline}
.sk{font-size:.7rem;color:#888;margin-top:.1rem}.sk.wy{color:#b42318}
.pill{display:inline-block;background:#eef2ff;color:#1e40af;font-size:.65rem;
  padding:.05rem .3rem;border-radius:3px;text-transform:uppercase;margin-left:.3rem;
  letter-spacing:.03em;vertical-align:1px}
.lane{font-size:.8rem;font-weight:700;color:#444;margin:1.4rem 0 .4rem}
.empty{padding:2.5rem 1rem;text-align:center;color:#888;background:#fff;
  border:1px solid #e3e3e3;border-radius:8px}
#console{background:#111;color:#d6d6d6;font:12px/1.45 ui-monospace,Menlo,monospace;
  padding:.6rem .8rem;border-radius:8px;max-height:16rem;overflow:auto;
  white-space:pre-wrap;margin-bottom:1rem;display:none}
.stat{font-size:.8rem;color:#666;margin-left:auto;white-space:nowrap}
select{font:inherit;font-size:.8rem;padding:.15rem .3rem;border:1px solid #ccc;border-radius:5px}
td.act{white-space:nowrap;width:7.5rem;text-align:right}
.mini{font-size:.78rem;padding:.2rem .5rem}
.note{font-size:.78rem;color:#666;margin-top:.2rem;font-style:italic}
.k{font-size:.8rem;color:#666;margin:.3rem 0 1rem}
</style></head><body>

<header>
  <h1>jobhunt</h1>
  <button class="tab on" id="tabRoles">Roles</button>
  <button class="tab" id="tabApps">Applications</button>
  <button class="tab" id="tabCos">Companies</button>
  <span style="width:1rem"></span>
  <button class="p" id="bFetch">Refresh roles</button>
  <button id="bDiscover">Discover companies</button>
  <button id="bFix">Fix tokens</button>
  <span class="stat" id="stat"></span>
</header>

<main>
  <div id="console"></div>

  <section id="viewRoles">
    <div class="bar">
      <input type="search" id="q" placeholder="search title, company, location">
      <label><input type="checkbox" id="hideApplied" checked> hide applied</label>
      <label><input type="checkbox" id="onlySaved"> saved only</label>
      <label>max years
        <select id="maxY">
          <option value="99">any</option><option value="0">0</option>
          <option value="1" selected>1</option><option value="2">2</option>
          <option value="3">3</option>
        </select>
      </label>
      <label>blockers
        <select id="gateF">
          <option value="0">none — apply</option>
          <option value="1" selected>at most 1 — stretch</option>
          <option value="2">at most 2</option>
          <option value="9">show all</option>
        </select>
      </label>
      <label>where
        <select id="placeF">
          <option value="us" selected>US + US-remote</option>
          <option value="usplus">US + Taiwan</option>
          <option value="all">anywhere</option>
        </select>
      </label>
      <span id="counts" style="margin-left:auto"></span>
    </div>
    <div id="roles"></div>
  </section>

  <section id="viewApps" style="display:none">
    <div class="k" id="appStat"></div>
    <div class="bar">
      <input type="text" id="mCo" placeholder="Company" style="width:11rem">
      <input type="text" id="mTi" placeholder="Title" style="width:16rem">
      <input type="text" id="mUrl" placeholder="URL (optional)" style="width:14rem">
      <button id="bManual">Log manually</button>
    </div>
    <div id="apps"></div>
  </section>

  <section id="viewCos" style="display:none">
    <div class="k">Paste <b>any job link</b> you find anywhere — the company's
      careers page, a post on HN or LinkedIn, a link a friend sent — and the
      company gets added with its token read straight out of the URL. A bare
      company name works too; it will try all three providers.</div>
    <div class="bar">
      <input type="text" id="cIn" placeholder="https://job-boards.greenhouse.io/acme/jobs/123  or  acme"
             style="flex:1;min-width:22rem">
      <label>lane
        <select id="cLane">
          <option value="?">?</option><option value="A">A trade support</option>
          <option value="B">B technical support</option>
          <option value="C">C forward deployed</option>
          <option value="D">D crypto / data ops</option>
          <option value="AD">AD both</option>
        </select>
      </label>
      <button class="p" id="bAdd">Add company</button>
    </div>
    <div class="k" id="addMsg"></div>
    <div class="bar">
      <input type="search" id="cq" placeholder="filter companies">
      <span id="cCount" style="margin-left:auto"></span>
    </div>
    <div id="cos"></div>
  </section>
</main>

<script>
const $ = s => document.querySelector(s);
let ROLES = [], LANES = {}, STATUSES = [], APPS = [];

const api = (p, body) => fetch(p, body ? {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  } : undefined).then(r => r.json());

const yrs = r => r.years === null ? 0 : r.years;
const esc = s => (s || '').replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function barLabel(r) {
  return (r.years === null ? '0y' : r.years + 'y');
}
function degTag(r) {
  if (!r.degree) return '';
  const cls = r.degree === 'deg:STEM' ? 'r' : (r.degree === 'deg?' ? 'g' : 'a');
  const txt = {'deg:STEM': 'STEM', 'deg:quant': 'quant', 'deg:any': 'any deg',
               'deg?': 'deg?'}[r.degree] || r.degree;
  return ` <span class="dg ${cls}">${txt}</span>`;
}

function visible() {
  const q = $('#q').value.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const maxY = +$('#maxY').value, hide = $('#hideApplied').checked,
        gateF = +$('#gateF').value, placeF = $('#placeF').value;
  return ROLES.filter(r => {
    if ($('#onlySaved').checked) return r.status === 'saved';
    if (hide && r.status && r.status !== 'saved') return false;
    if (yrs(r) > maxY) return false;
    if ((r.gates || 0) > gateF) return false;
    if (placeF === 'us' && !['us', 'us-remote'].includes(r.place)) return false;
    if (placeF === 'usplus' && !['us', 'us-remote', 'taiwan'].includes(r.place)) return false;
    if (q.length) {
      const hay = (r.company + ' ' + r.title + ' ' + r.location + ' '
                   + (r.also || []).join(' ') + ' ' + r.skills).toLowerCase();
      if (!q.every(w => hay.includes(w))) return false;
    }
    return true;
  });
}

function renderRoles() {
  const rows = visible();
  const g = rows.filter(r => yrs(r) <= 1).length,
        a = rows.filter(r => yrs(r) === 2).length,
        b = rows.filter(r => yrs(r) >= 3).length;
  const n0 = rows.filter(r => (r.gates || 0) === 0).length;
  const n1 = rows.filter(r => (r.gates || 0) === 1).length;
  $('#counts').innerHTML = `<b class="g">${n0} with no blockers</b> &middot; ` +
    `<b class="a">${n1} with one</b> &middot; <span style="color:#777">${g} at 0-1y</span>`;

  if (!rows.length) {
    $('#roles').innerHTML = '<div class="empty">Nothing matches. Loosen the filters, ' +
      'or hit <b>Refresh roles</b>.</div>';
    return;
  }
  const byLane = {};
  rows.forEach(r => (byLane[r.lane] = byLane[r.lane] || []).push(r));
  let h = '';
  Object.keys(byLane).sort().forEach(lane => {
    const items = byLane[lane].sort((x, y) =>
      (x.gates || 0) - (y.gates || 0) || yrs(x) - yrs(y) ||
      (y.junior - x.junior) || x.company.localeCompare(y.company));
    h += `<div class="lane">${esc(LANES[lane] || lane)} &middot; ${items.length}</div>`;
    h += '<table><tr><th>bar</th><th>company</th><th>role</th><th>location</th><th></th></tr>';
    items.forEach(r => {
      const y = yrs(r), cl = y <= 1 ? 'g' : (y === 2 ? 'a' : 'r');
      h += `<tr class="${r.status && r.status !== 'saved' ? 'dim' : ''}">
        <td class="yr ${cl}">${esc(barLabel(r))}${degTag(r)}</td>
        <td class="co" title="${esc(r.company)}">${esc(r.company)}</td>
        <td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>
          ${r.status ? `<span class="pill${r.status === 'saved' ? ' sv' : ''}">${esc(r.status)}</span>` : ''}
          ${r.why ? `<div class="sk wy">blocked by: ${esc(r.why)}</div>` : ''}
          ${r.skills ? `<div class="sk">${esc(r.skills)}</div>` : ''}</td>
        <td class="lo" title="${esc([r.location].concat(r.also||[]).join(' / '))}">${esc(r.location)}${r.dupes ? ` <span class="dupe">+${r.dupes}</span>` : ''}</td>
        <td class="act">${r.status
          ? `<button class="mini" data-un="${esc(r.job_id)}">undo</button>`
          : `<button class="mini" data-sv="${esc(r.job_id)}">save</button>
             <button class="mini" data-ap="${esc(r.job_id)}">applied</button>`}</td></tr>`;
    });
    h += '</table>';
  });
  $('#roles').innerHTML = h;
}

function renderApps() {
  const shortlist = APPS.filter(r => r.status === 'saved');
  const open = APPS.filter(r => OPEN.includes(r.status));
  const closed = APPS.filter(r => !OPEN.includes(r.status) && r.status !== 'saved');
  let h = '';
  const tbl = (list, head) => {
    if (!list.length) return '';
    let s = `<div class="lane">${head} &middot; ${list.length}</div><table>
      <tr><th>age</th><th>status</th><th>company</th><th>role</th><th></th></tr>`;
    list.forEach(r => {
      const chase = (r.status === 'applied' && r.age_days >= 10);
      s += `<tr><td class="yr ${chase ? 'a' : ''}">${r.age_days === null ? '?' : r.age_days + 'd'}</td>
        <td><select data-st="${esc(r.job_id)}">${STATUSES.map(s2 =>
          `<option ${s2 === r.status ? 'selected' : ''}>${s2}</option>`).join('')}</select></td>
        <td class="co">${esc(r.company)}</td>
        <td>${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>`
          : esc(r.title)}
          ${chase ? '<span class="pill" style="background:#fef3c7;color:#92400e">chase</span>' : ''}
          ${r.notes ? `<div class="note">${esc(r.notes)}</div>` : ''}</td>
        <td class="act"><button class="mini" data-un="${esc(r.job_id)}">remove</button></td></tr>`;
    });
    return s + '</table>';
  };
  h += tbl(shortlist, 'Shortlist - not applied yet');
  h += tbl(open, 'Open');
  h += tbl(closed, 'Closed');
  $('#apps').innerHTML = h || '<div class="empty">Nothing here yet. Use ' +
    '<b>save</b> on the Roles tab to shortlist something, or <b>applied</b> ' +
    'once you have sent it.</div>';
}

let OPEN = [];
function loadRoles() {
  return api('/api/roles').then(d => {
    ROLES = d.roles; LANES = d.lane_labels; STATUSES = d.statuses;
    $('#stat').textContent = d.last_run
      ? `${d.roles.length} roles · ${d.boards_ok} boards ok, ${d.boards_failed} failed · ${d.last_run.slice(0,16).replace('T',' ')}`
      : 'never run - hit Refresh roles';
    renderRoles();
  });
}
function loadApps() {
  return api('/api/apps').then(d => {
    APPS = d.apps; OPEN = d.open_statuses; STATUSES = d.statuses;
    $('#appStat').innerHTML = (d.total || d.saved)
      ? `${d.saved || 0} saved · ${d.total} applied · ${d.replied} replied` +
        (d.total >= 10 ? ` · <b>response rate ${d.rate.toFixed(0)}%</b>`
                       : ` · response rate shows at 10`)
      : '';
    renderApps();
  });
}

// task polling
let poll = null;
function watchTask() {
  if (poll) return;
  $('#console').style.display = 'block';
  poll = setInterval(() => api('/api/task').then(t => {
    $('#console').textContent = t.lines.join('\n') +
      (t.running ? `\n\n[${t.name} running ${t.elapsed}s]` : '');
    $('#console').scrollTop = $('#console').scrollHeight;
    document.querySelectorAll('header button').forEach(b => b.disabled = t.running);
    if (!t.running) {
      clearInterval(poll); poll = null;
      loadRoles(); loadApps();
    }
  }), 900);
}
const run = task => api('/api/run', {task}).then(r => {
  if (!r.ok) alert(r.message); else watchTask();
});

$('#bFetch').onclick = () => run('fetch');
$('#bDiscover').onclick = () => run('discover');
$('#bFix').onclick = () => run('fix');
['#q', '#maxY', '#hideApplied', '#onlySaved', '#gateF', '#placeF'].forEach(s => {
  $(s).addEventListener('input', renderRoles);
  $(s).addEventListener('change', renderRoles);
});

document.addEventListener('click', e => {
  const ap = e.target.dataset && e.target.dataset.ap;
  const un = e.target.dataset && e.target.dataset.un;
  if (ap) api('/api/apply', {job_id: ap}).then(() => { loadRoles(); loadApps(); });
  const sv = e.target.dataset && e.target.dataset.sv;
  if (sv) api('/api/apply', {job_id: sv, status: 'saved'})
    .then(() => { loadRoles(); loadApps(); });
  if (un) api('/api/unapply', {job_id: un}).then(() => { loadRoles(); loadApps(); });
});
document.addEventListener('change', e => {
  const st = e.target.dataset && e.target.dataset.st;
  if (st) api('/api/status', {job_id: st, status: e.target.value})
    .then(() => { loadApps(); loadRoles(); });
});

$('#bManual').onclick = () => {
  const company = $('#mCo').value.trim(), title = $('#mTi').value.trim();
  if (!company || !title) return alert('Company and title are required.');
  api('/api/apply', {company, title, url: $('#mUrl').value.trim()}).then(() => {
    $('#mCo').value = $('#mTi').value = $('#mUrl').value = '';
    loadApps(); loadRoles();
  });
};

let COS = [];
function renderCos() {
  const q = $('#cq').value.toLowerCase().trim();
  const rows = COS.filter(c => !q || c.name.includes(q) || (c.lane || '').toLowerCase() === q);
  const bad = COS.filter(c => c.health === 'error').length;
  $('#cCount').innerHTML = `${COS.length} on the watchlist` +
    (bad ? ` · <span class="r">${bad} not answering — hit Fix tokens</span>` : '');
  let h = '<table><tr><th>company</th><th>lane</th><th>provider</th><th>status</th>' +
          '<th>matches</th><th></th></tr>';
  rows.sort((a, b) => (a.lane || '?').localeCompare(b.lane || '?') ||
                      a.name.localeCompare(b.name));
  rows.forEach(c => {
    const st = c.health === 'ok' ? '<span class="g">ok</span>'
      : c.health === 'error' ? '<span class="r">not answering</span>'
      : '<span style="color:#999">not checked</span>';
    h += `<tr><td>${esc(c.name)}</td><td class="lo">${esc(c.lane || '?')}</td>
      <td class="lo">${esc(c.ats)}</td><td class="lo">${st}</td>
      <td class="yr">${c.matches || ''}</td>
      <td class="act"><button class="mini" data-rm="${esc(c.name)}">remove</button></td></tr>`;
  });
  $('#cos').innerHTML = h + '</table>';
}
function loadCos() {
  return api('/api/companies').then(d => { COS = d.companies; renderCos(); });
}
$('#bAdd').onclick = () => {
  const text = $('#cIn').value.trim();
  if (!text) return;
  $('#addMsg').textContent = 'checking…';
  $('#bAdd').disabled = true;
  api('/api/company/add', {text, lane: $('#cLane').value}).then(r => {
    $('#bAdd').disabled = false;
    $('#addMsg').innerHTML = r.ok
      ? `<span class="g">${esc(r.message)}</span>`
      : `<span class="r">${esc(r.message)}</span>`;
    if (r.ok) { $('#cIn').value = ''; loadCos(); }
  });
};
$('#cIn').addEventListener('keydown', e => { if (e.key === 'Enter') $('#bAdd').click(); });
$('#cq').addEventListener('input', renderCos);
document.addEventListener('click', e => {
  const rm = e.target.dataset && e.target.dataset.rm;
  if (rm && confirm('Remove ' + rm + ' from the watchlist?'))
    api('/api/company/remove', {name: rm}).then(loadCos);
});

function tab(which) {
  const views = {roles: '#viewRoles', apps: '#viewApps', cos: '#viewCos'};
  const tabs = {roles: '#tabRoles', apps: '#tabApps', cos: '#tabCos'};
  Object.keys(views).forEach(k => {
    $(views[k]).style.display = k === which ? '' : 'none';
    $(tabs[k]).classList.toggle('on', k === which);
  });
  if (which === 'cos') loadCos();
}
$('#tabRoles').onclick = () => tab('roles');
$('#tabApps').onclick = () => tab('apps');
$('#tabCos').onclick = () => tab('cos');

loadRoles(); loadApps();
api('/api/task').then(t => { if (t.running) watchTask(); });
</script></body></html>
"""
