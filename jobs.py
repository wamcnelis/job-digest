#!/usr/bin/env python3
"""Pull LinkedIn job listings (public, logged-out feed) and build a clean HTML report.

Usage: python3 jobs.py            # fetch, update history, write report.html
       python3 jobs.py --open     # same, then open the report in the browser
"""
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
HISTORY = HERE / "seen.json"
PRIORITY_SEEN = HERE / "priority.json"
REPORT = HERE / "index.html"
KEEP_DAYS = 21
# LinkedIn throttles GitHub's servers unpredictably. Stay inside these budgets (minutes from start) so a slow day
# still publishes; postings not read in time are read on the next run.
SEARCH_BUDGET_MIN = 45
READ_BUDGET_MIN = 75
START = time.monotonic()


def minutes():
    return (time.monotonic() - START) / 60
TZ = ZoneInfo("America/Los_Angeles")  # her time zone, not the server's
DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/"  # how long a job stays in the report after first being seen

API = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")
POSTED = {"day": "r86400", "week": "r604800", "month": "r2592000"}
LEVELS = {"internship": "1", "entry": "2", "associate": "3",
          "mid-senior": "4", "director": "5", "executive": "6"}


def fetch(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                body, start = b"", time.monotonic()
                while chunk := r.read(16384):  # LinkedIn sometimes trickles a response out for minutes
                    body += chunk
                    if time.monotonic() - start > 45:
                        raise TimeoutError("response too slow")
                return body.decode("utf-8", "replace")
        except Exception as e:  # 429 = LinkedIn rate limit: back off properly before retrying
            if i == tries - 1:
                print(f"  ! giving up on {url}: {e}", file=sys.stderr)
                return ""
            if "429" in str(e):
                print(f"  (rate limited, waiting {30 * (i + 1)}s)")
            time.sleep((30 if "429" in str(e) else 5) * (i + 1))


def text(pattern, chunk):
    m = re.search(pattern, chunk, re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""


def parse(page):
    jobs = []
    for chunk in page.split("<li>")[1:]:
        jid = re.search(r"jobPosting:(\d+)", chunk)
        if not jid:
            continue
        logo = re.search(r'data-delayed-url="(https://media\.licdn\.com/[^"]+)"', chunk)
        posted = re.search(r'<time[^>]*datetime="([\d-]+)"', chunk)
        jobs.append({
            "id": jid.group(1),
            "title": text(r'base-search-card__title">(.*?)</h3>', chunk),
            "company": text(r'base-search-card__subtitle">(.*?)</h4>', chunk),
            "location": text(r'job-search-card__location">(.*?)</span>', chunk),
            "salary": text(r'job-search-card__salary-info">(.*?)</span>', chunk),
            "posted": posted.group(1) if posted else "",
            "logo": html.unescape(logo.group(1)) if logo else "",
            "url": f"https://www.linkedin.com/jobs/view/{jid.group(1)}/",
        })
    return jobs


def search_page(s, loc, cfg, page):
    params = {"keywords": s["keywords"], "location": loc["location"],
              "f_TPR": cfg["_window"], "sortBy": "R",  # relevance, same default ordering LinkedIn shows
              "start": page * 10}
    levels = [LEVELS[l] for l in s.get("experience_levels", cfg.get("experience_levels", [])) if l in LEVELS]
    if levels:
        params["f_E"] = ",".join(levels)
    if loc.get("remote"):
        params["f_WT"] = "2"
    elif loc.get("onsite_or_hybrid"):
        params["f_WT"] = "1,3"
    batch = parse(fetch(API + "?" + urllib.parse.urlencode(params)))
    for rank, j in enumerate(batch):
        j["rank"] = page * 10 + rank  # LinkedIn's own relevance position
        j["search"], j["label"], j["where"] = s["keywords"], s.get("label", s["keywords"]), loc["name"]
    return batch


def has(words, txt):
    """How many of `words` appear in txt. Whole words (plural s/es allowed); a trailing * means prefix,
    e.g. "brand*" also matches "branding". So "pr" matches "PR" but not "product"."""
    def pat(w):
        w = w.lower()
        if w.endswith("*"):
            return r"(?<![a-z0-9])" + re.escape(w[:-1])
        return r"(?<![a-z0-9])" + re.escape(w) + r"(?:s|es)?(?![a-z0-9])"
    txt = txt.lower()
    return sum(bool(re.search(pat(w), txt)) for w in words)


def keep(j, cfg):
    must = cfg.get("title_must_include_any", [])
    if must and not has(must, j["title"]):
        return False
    if has(cfg.get("title_exclude", []), j["title"]):
        return False
    return not has(cfg.get("company_exclude", []), j["company"])


def salary_in(desc):
    m = re.search(r"\$\s?\d[\d,.]*\s?[kK]?(?:\s*(?:-|–|—|to)\s*\$?\s?\d[\d,.]*\s?[kK]?)?(?:\s*(?:per|/|an)\s*(?:year|yr|hour|hr|annually))?", desc)
    return m.group(0).strip() if m and re.search(r"\d{2}", m.group(0)) else ""


def details(jid):
    """Read the full posting once: industry, seniority, applicants, salary, years required, description."""
    page = fetch(DETAIL + jid)
    if not page:
        return None
    crit = dict(re.findall(r'criteria-subheader">\s*(.*?)\s*</h3>\s*<span[^>]*>\s*(.*?)\s*</span>', page, re.S))
    desc = text(r'show-more-less-html__markup[^>]*>(.*?)</div>', page)
    years = [int(y) for y in re.findall(r"(\d{1,2})\+?\s*(?:-|–|to)?\s*(?:\d{1,2}\s*)?\+?\s*years", desc) if 0 < int(y) < 25]
    apps = re.search(r"([\d,]+|Over \d+)\s+applicants", page)
    return {"industry": html.unescape(crit.get("Industries", "")), "seniority": crit.get("Seniority level", ""),
            "salary": salary_in(desc),
            "years": min(years) if years else None, "applicants": apps.group(1) if apps else "",
            "desc": desc.lower()}


def interests(d, j, cfg):
    return [name for name, rule in cfg["interests"].items()
            if has(rule["industries"], d["industry"])
            or has(rule["description"], d["desc"] + " " + j["company"].lower()) >= rule.get("min_hits", 1)]


def score(j, d, cfg):
    s = 60 - j["rank"]                                  # LinkedIn's own relevance position
    s += 15 * len(j["roles"]) + 25 * len(j["interests"])
    s += 8 * len(j["searches"])                         # surfaced by several searches
    if d:
        s += 4 * min(d["skills"], 10)
        if d["seniority"] in ("Director", "Executive"):
            s -= 30
        if d["years"] and d["years"] >= 8:              # she has ~5 years
            s -= 40
        elif d["years"] and d["years"] <= 2:
            s -= 15
    if has(["coordinator", "assistant", "principal", "intern"], j["title"]):
        s -= 30
    if j["wheres"] == ["Other US cities"]:              # outside her main targets: needs to be a strong fit
        s -= 25
    return s


def get_json(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept": "application/json",
                                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def ashby(co, wanted):
    board = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{co['board']}?includeCompensation=true")
    for x in board["jobs"]:
        if not x.get("isListed", True) or not wanted(x["title"]):
            continue
        pay = ((x.get("compensation") or {}).get("compensationTierSummary") or "").split("•")[0].strip()
        yield {"id": "ashby:" + x["id"], "title": x["title"], "url": x["jobUrl"],
               "location": x.get("location", "") + (" · Remote" if x.get("isRemote") else ""),
               "posted": (x.get("publishedAt") or "")[:10], "salary": pay,
               "desc": (x.get("descriptionPlain") or "").lower()}


def workday(co, wanted):
    base = f"https://{co['host']}/wday/cxs/{co['tenant']}/{co['site']}"
    offset, total = 0, 1
    while offset < total:
        page = get_json(base + "/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""})
        total = page.get("total", 0) if offset == 0 else total
        offset += 20
        for x in page.get("jobPostings", []):
            if not wanted(x["title"]):
                continue
            info = get_json(base + x["externalPath"]).get("jobPostingInfo", {})
            desc = html.unescape(re.sub(r"<[^>]+>", " ", info.get("jobDescription", "")))
            days = re.search(r"(\d+)\+? Days? Ago", x.get("postedOn", ""))
            ago = int(days.group(1)) if days else 1 if "Yesterday" in x.get("postedOn", "") else 0
            yield {"id": "wd:" + x["externalPath"], "title": x["title"], "url": f"https://{co['host']}/{co['site']}{x['externalPath']}",
                   "location": x.get("locationsText", ""), "salary": salary_in(desc),
                   "posted": (dt.datetime.now(TZ).date() - dt.timedelta(days=ago)).isoformat(),
                   "desc": desc.lower()}


def same_job_key(j):
    """Rough identity across sources: company + title + first word of the city."""
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    company = re.sub(r"\b(inc|llc|ltd|corp|co|the)\b", "", norm(j["company"])).strip()
    city = (norm(j["location"]).split() or [""])[0]
    return f"{company}|{norm(j['title'])}|{city}"


def adzuna_jobs(cfg):
    """Search Adzuna (an aggregator of many job boards) with the same keywords. Needs ADZUNA_APP_ID/ADZUNA_APP_KEY."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    az = cfg.get("adzuna", {})
    if not (app_id and app_key) or not az.get("enabled", True):
        print("Adzuna: no API keys set, skipping")
        return []
    days = int(cfg["_window"][1:]) // 86400
    out = []
    for loc in az["locations"]:
        for s in cfg["searches"]:
            if "only_labels" in loc and s.get("label") not in loc["only_labels"]:
                continue
            params = {"app_id": app_id, "app_key": app_key, "results_per_page": 50, "max_days_old": days,
                      "sort_by": "relevance", "what": s["keywords"] + (" remote" if loc.get("remote") else "")}
            if loc.get("where"):
                params.update(where=loc["where"], distance=loc.get("distance_km", 40))
            print(f"Adzuna: {s['keywords']} ({loc['name']})")
            try:
                results = get_json(f"https://api.adzuna.com/v1/api/jobs/us/search/1?{urllib.parse.urlencode(params)}")["results"]
            except Exception as e:
                print(f"  ! Adzuna request failed: {e}", file=sys.stderr)
                if "401" in str(e) or "403" in str(e) or "429" in str(e):
                    print("  ! stopping Adzuna for this run (bad keys or daily limit reached)", file=sys.stderr)
                    return out
                continue
            for rank, x in enumerate(results):
                desc = html.unescape(re.sub(r"<[^>]+>", "", x.get("description", "")))
                lo, hi = x.get("salary_min"), x.get("salary_max")
                pay = "" if str(x.get("salary_is_predicted")) == "1" or not lo else (
                    f"${lo:,.0f}" + (f" – ${hi:,.0f}" if hi and hi != lo else ""))
                years = [int(y) for y in re.findall(r"(\d{1,2})\+?\s*(?:-|–|to)?\s*(?:\d{1,2}\s*)?\+?\s*years", desc) if 0 < int(y) < 25]
                out.append({
                    "id": "adz:" + str(x["id"]), "source": "adzuna", "logo": "",
                    "title": html.unescape(re.sub(r"<[^>]+>", "", x.get("title", ""))).strip(),
                    "company": (x.get("company") or {}).get("display_name", ""),
                    "location": (x.get("location") or {}).get("display_name", ""),
                    "posted": (x.get("created") or "")[:10], "url": x.get("redirect_url", ""),
                    "rank": rank, "search": s["keywords"], "label": s.get("label", s["keywords"]), "where": loc["name"],
                    "detail": {"industry": "", "seniority": "", "applicants": "", "salary": pay,
                               "years": min(years) if years else None, "desc": desc.lower()},
                })
            time.sleep(1)
    return out


def priority_jobs(cfg, today):
    """Brand/comms roles at companies where she has contacts, read from their own job sites."""
    saved = json.loads(PRIORITY_SEEN.read_text()) if PRIORITY_SEEN.exists() else {}
    if "seen" not in saved:  # older format was just {id: first_seen}
        saved = {"seen": saved, "jobs": []}
    wanted = lambda title: has(cfg.get("priority_title_any", []), title) > 0 and not has(["engineer", "developer"], title)
    out = []
    for co in cfg.get("priority_companies", []):
        print(f"Checking {co['name']} careers site")
        try:
            found = list({"ashby": ashby, "workday": workday}[co["ats"]](co, wanted))
        except Exception as e:  # site down or throttled: keep showing what we knew yesterday
            print(f"  ! couldn't read {co['name']}, keeping last known roles: {e}", file=sys.stderr)
            out += [j for j in saved["jobs"] if j["company"] == co["name"]]
            continue
        for j in found:
            d = {"industry": "", "desc": j.pop("desc")}
            j["company"] = co["name"]
            j.update(logo="", priority=True, first_seen=saved["seen"].get(j["id"], today),
                     roles=[r for r, words in cfg["roles"].items() if has(words, j["title"])],
                     interests=interests(d, j, cfg), detail={"salary": j.pop("salary")})
            out.append(j)
    PRIORITY_SEEN.write_text(json.dumps({"seen": {j["id"]: j["first_seen"] for j in out}, "jobs": out}, indent=1))
    return out


def main():
    cfg = json.loads(CONFIG.read_text())
    today = dt.datetime.now(TZ).date().isoformat()
    history = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}

    # Only look back to the last successful run (min 2 days, max a week): re-fetching the whole week
    # every day mostly re-downloads jobs we already have, and LinkedIn now throttles heavily.
    last = max((j["first_seen"] for j in history.values()), default=None)
    days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(last)).days + 1 if last else 7
    cfg["_window"] = f"r{86400 * min(7, max(2, days))}"
    print(f"Looking back {min(7, max(2, days))} days")

    # Breadth first: page 1 of every search, then page 2 of those that had more, and so on.
    # If LinkedIn is slow and time runs out, we lose deep pages rather than whole cities.
    tasks = [(loc, s) for loc in cfg["locations"] for s in cfg["searches"]
             if "only_labels" not in loc or s.get("label") in loc["only_labels"]]
    found, skipped, by_key = {}, 0, {}

    def add(j, loc):
        if not keep(j, cfg):
            return
        if loc.get("strong_match_only") and not has(["communication*", "brand*", "public relations", "pr", "media"], j["title"]):
            return
        jid = by_key.setdefault(same_job_key(j), j["id"])  # same job seen on another source: merge into it
        f = found.setdefault(jid, {**j, "searches": set(), "labels": set(), "wheres": set()})
        f["searches"].add(j["search"]); f["labels"].add(j["label"]); f["wheres"].add(j["where"])
        f["rank"] = min(f["rank"], j["rank"])

    az_locs = {l["name"]: l for l in cfg.get("adzuna", {}).get("locations", [])}
    for j in adzuna_jobs(cfg):
        add(j, az_locs[j["where"]])
    print(f"Adzuna: {len(found)} matching jobs")

    for page in range(cfg.get("max_pages_per_search", 3)):
        more = []
        for loc, s in tasks:
            if page >= loc.get("max_pages", cfg.get("max_pages_per_search", 3)):
                continue
            if minutes() > SEARCH_BUDGET_MIN:
                skipped += 1
                continue
            print(f"Searching: {s['keywords']} ({loc['name']}) page {page + 1}")
            batch = search_page(s, loc, cfg, page)
            for j in batch:
                add(j, loc)
            if len(batch) == 10:
                more.append((loc, s))
            time.sleep(3)
        tasks = more
    if skipped:
        print(f"Out of search time: skipped {skipped} search pages")

    known = {same_job_key(j): k for k, j in history.items()}
    for jid, j in found.items():
        for k in ("searches", "labels", "wheres"):
            j[k] = sorted(j[k])
        for k in ("search", "label", "where"):
            j.pop(k, None)
        if jid not in history and known.get(same_job_key(j), jid) != jid:
            continue  # already on the page from an earlier run under the other source's id
        old = history.get(jid, {})
        j["first_seen"] = old.get("first_seen", today)
        j["detail"] = old.get("detail") or j.get("detail")
        history[jid] = j

    # Unread postings, including any left over from earlier runs; her main cities and LinkedIn's top results first.
    # Newest first, then her main cities, then LinkedIn's ranking. Postings left unread for more than
    # 4 days are skipped: they still show on the page, just without industry/salary details.
    oldest = (dt.date.fromisoformat(today) - dt.timedelta(days=4)).isoformat()
    todo = [j for j in history.values() if not j.get("detail") and keep(j, cfg) and j["first_seen"] >= oldest
            and not j["id"].startswith(("adz:", "ashby:", "wd:"))]
    todo.sort(key=lambda j: (j["first_seen"] != today, not {"Seattle", "Chicago"} & set(j["wheres"]), j["rank"]))
    read = 0
    for i, j in enumerate(todo, 1):
        if minutes() > READ_BUDGET_MIN:
            print(f"\nOut of time: {len(todo) - read} postings left for the next run")
            break
        print(f"Reading new postings: {i}/{len(todo)}")
        d = details(j["id"])
        if d:
            j["detail"] = d
            read += 1
        if i % 25 == 0:  # save progress so an interrupted run doesn't redo work
            HISTORY.write_text(json.dumps(history, indent=1))
        time.sleep(2)  # steady pacing trips LinkedIn's rate limit less than bursts + long backoffs
    print(f"Read {read} postings in {minutes():.0f} min")
    # Tag and score every job from its stored description, so config edits apply on the next run.
    for j in history.values():
        d = j.get("detail")
        if d:
            d["skills"] = has(cfg["her_skills"], d["desc"])
        j["roles"] = [r for r, words in cfg["roles"].items() if has(words, j["title"])]
        j["interests"] = interests(d, j, cfg) if d else []
        j["score"] = score(j, d, cfg)

    history = {k: v for k, v in history.items() if keep(v, cfg)}
    cutoff = (dt.datetime.now(TZ).date() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    history = {k: v for k, v in history.items() if v["first_seen"] >= cutoff}
    HISTORY.write_text(json.dumps(history, indent=1))

    # Outside Seattle/Chicago/remote, only show roles that hit one of her interest areas.
    jobs = [j for j in history.values() if j["wheres"] != ["Other US cities"] or j.get("interests")]
    jobs.sort(key=lambda j: (j["first_seen"], j["score"]), reverse=True)
    new = sum(j["first_seen"] == today for j in jobs)
    priority = priority_jobs(cfg, today)
    REPORT.write_text(render(jobs, priority, today, cfg))
    print(f"\n{len(found)} matching jobs this run, {new} new today, {len(jobs)} in report -> {REPORT}")
    if "--open" in sys.argv:
        subprocess.run(["open", str(REPORT)])


def render(jobs, priority, today, cfg):
    slim = [{**j, "detail": {k: v for k, v in (j.get("detail") or {}).items() if k != "desc"}} for j in jobs]
    data = json.dumps(slim).replace("</", "<\\/")
    tpl = (HERE / "template.html").read_text()
    stamp = dt.datetime.now(TZ).strftime("%a %b %-d, %-I:%M %p Pacific")
    return (tpl.replace("__JOBS__", data).replace("__PRIORITY__", json.dumps(priority).replace("</", "<\\/"))
               .replace("__TODAY__", today)
               .replace("__UPDATED__", stamp))


if __name__ == "__main__":
    main()
