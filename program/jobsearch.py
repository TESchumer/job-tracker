#!/usr/bin/env python3
"""
Job search: pulls openings from company job boards and remote-job sites,
scores them against profile.toml, and writes a ranked report.

Usage:   python jobsearch.py            (needs Python 3.11+, no extra installs)
Output:  output/report.html, output/jobs.csv, output/seen.json
"""
from __future__ import annotations

import csv
import hashlib
import html
import json
import re
import sys
import time
try:
    import tomllib
except ImportError:  # Python 3.9 or 3.10 (a Mac's built-in python3)
    import toml39 as tomllib
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = "personal-job-search-script/1.0"
NOW = datetime.now(timezone.utc)


# --------------------------------------------------------------------------- helpers

def http_json(url, data=None, timeout=30):
    body = None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503) and attempt < 2:
                time.sleep(6 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(2)
                continue
            raise


def strip_html(s):
    if not s:
        return ""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t\r\f\v]+", " ", s).strip()


def kw_regex(kw):
    """Short keywords must match a whole word; longer ones only need a word start
    (so 'merchandis' matches 'merchandising')."""
    k = re.escape(kw.lower())
    if len(kw) <= 3:
        return re.compile(rf"(?<![a-z0-9]){k}(?![a-z0-9])")
    return re.compile(rf"(?<![a-z0-9]){k}")


_rx_cache = {}


def has(text, kw):
    rx = _rx_cache.get(kw)
    if rx is None:
        rx = _rx_cache[kw] = kw_regex(kw)
    return rx.search(text) is not None


def parse_date(v):
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
            n = float(v)
            if n > 1e11:  # milliseconds
                n /= 1000
            return datetime.fromtimestamp(n, timezone.utc)
        s = str(v).replace("Z", "+00:00")
        d = datetime.fromisoformat(s[:32]) if "T" in s else datetime.fromisoformat(s[:10])
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


_PAY_NUM = r"(\d{2,3}(?:,\d{3})+(?:\.\d{2})?|\d{2,3}(?:\.\d+)?\s?[kK])"
_PAY_RX = re.compile(r"\$\s?" + _PAY_NUM + r"\s*(?:USD)?\s*(?:-|–|—|to)\s*(?:USD\s*)?\$?\s?" + _PAY_NUM)


def parse_salary(text):
    """Yearly pay range from a posting (NYC law requires one). Returns {"min","max","text"} or None."""
    if not text:
        return None
    def num(v):
        v = v.replace(",", "").strip()
        return float(v[:-1].strip()) * 1000 if v[-1] in "kK" else float(v)
    best = None
    for m in _PAY_RX.finditer(text):
        lo, hi = num(m.group(1)), num(m.group(2))
        after = text[m.end():m.end() + 25].lower()
        if "hour" in after or "/hr" in after or "month" in after:
            continue
        if not (20000 <= lo <= hi <= 1000000):
            continue
        if best is None:
            best = (lo, hi)
    if not best:
        return None
    k = lambda v: f"${round(v / 1000)}k"
    return {"min": int(best[0]), "max": int(best[1]), "text": k(best[0]) + ("–" + k(best[1]) if best[1] != best[0] else "")}


def workday_posted(s):
    """'Posted Today' / 'Posted Yesterday' / 'Posted 14 Days Ago' / 'Posted 30+ Days Ago'."""
    if not s:
        return None
    s = s.lower()
    if "today" in s:
        return NOW
    if "yesterday" in s:
        return NOW - timedelta(days=1)
    m = re.search(r"(\d+)", s)
    return NOW - timedelta(days=int(m.group(1))) if m else None


def job(**kw):
    base = dict(source="", company="", title="", location="", remote=None, workplace="",
                url="", posted=None, text="", employment="", tags=[], department="")
    base.update(kw)
    return base


# --------------------------------------------------------------------------- sources

def fetch_greenhouse(c):
    d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs?content=true")
    out = []
    for j in d.get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        offices = ", ".join(o.get("name", "") for o in j.get("offices") or [])
        out.append(job(
            source="greenhouse", company=c["name"], title=j.get("title", ""),
            location=loc + (f" ({offices})" if offices and offices not in loc else ""),
            remote="remote" in loc.lower() or None,
            url=j.get("absolute_url", ""), posted=parse_date(j.get("first_published") or j.get("updated_at")),
            text=strip_html(html.unescape(j.get("content", ""))),
            department=", ".join(x.get("name", "") for x in j.get("departments") or []),
        ))
    return out


def fetch_lever(c):
    d = http_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(c['slug'])}?mode=json")
    out = []
    for j in d:
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location", "")]
        text = " ".join([j.get("descriptionPlain") or strip_html(j.get("description", "")),
                         " ".join(strip_html(l.get("content", "")) + " " + l.get("text", "") for l in j.get("lists") or []),
                         j.get("additionalPlain") or ""])
        sr = j.get("salaryRange") or {}
        if sr.get("min") and sr.get("max") and str(sr.get("interval", "")).startswith("per-year"):
            text += f"\nCompensation: ${sr['min']:,} - ${sr['max']:,}"
        out.append(job(
            source="lever", company=c["name"], title=j.get("text", ""),
            location="; ".join(x for x in locs if x), workplace=j.get("workplaceType", ""),
            remote=(j.get("workplaceType") == "remote") or None,
            url=j.get("hostedUrl", ""), posted=parse_date(j.get("createdAt")), text=text,
            employment=cat.get("commitment", ""), department=cat.get("department", "") or cat.get("team", ""),
        ))
    return out


def fetch_ashby(c):
    d = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}?includeCompensation=true")
    out = []
    for j in d.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        out.append(job(
            source="ashby", company=c["name"], title=j.get("title", ""),
            location="; ".join(x for x in locs if x), workplace=j.get("workplaceType") or "",
            remote=bool(j.get("isRemote")) or None,
            url=j.get("jobUrl", ""), posted=parse_date(j.get("publishedAt")),
            text=(j.get("descriptionPlain") or "") + (f"\nCompensation: {comp}" if comp else ""),
            employment=j.get("employmentType", ""), department=j.get("department", "") or "",
        ))
    return out


def fetch_workable(c):
    d = http_json(f"https://apply.workable.com/api/v1/widget/accounts/{c['slug']}?details=true")
    out = []
    for j in d.get("jobs", []):
        locs = j.get("locations") or [{"city": j.get("city"), "region": j.get("state"), "country": j.get("country")}]
        loc = "; ".join(", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x) for l in locs)
        remote = str(j.get("telecommuting")).lower() == "true"
        out.append(job(
            source="workable", company=c["name"] if not j.get("department") else f"{c['name'].split(' (')[0]} / {j['department']}",
            title=j.get("title", ""), location=loc + (" (remote)" if remote else ""), remote=remote or None,
            url=j.get("url") or j.get("shortlink", ""), posted=parse_date(j.get("published_on")),
            text=strip_html(j.get("description", "")) + " " + (j.get("experience") or ""),
            employment=j.get("employment_type", ""), department=j.get("department", ""),
        ))
    return out


def fetch_smartrecruiters(c, prefilter):
    out, offset = [], 0
    while True:
        d = http_json(f"https://api.smartrecruiters.com/v1/companies/{c['slug']}/postings?country=us&limit=100&offset={offset}")
        for j in d.get("content", []):
            l = j.get("location") or {}
            out.append(job(
                source="smartrecruiters", company=(j.get("company") or {}).get("name") or c["name"],
                title=j.get("name", ""), location=l.get("fullLocation", ""),
                remote=bool(l.get("remote")) or None, workplace="hybrid" if l.get("hybrid") else "",
                url=f"https://jobs.smartrecruiters.com/{c['slug']}/{j.get('id')}",
                posted=parse_date(j.get("releasedDate")),
                employment=(j.get("typeOfEmployment") or {}).get("label", ""),
                department=(j.get("department") or {}).get("label", ""), _id=j.get("id"),
            ))
        offset += 100
        if offset >= d.get("totalFound", 0) or offset > 1000:
            break
    # descriptions only for jobs that survive the cheap filters
    for jb in out:
        if prefilter(jb):
            try:
                det = http_json(f"https://api.smartrecruiters.com/v1/companies/{c['slug']}/postings/{jb['_id']}")
                secs = ((det.get("jobAd") or {}).get("sections") or {})
                jb["text"] = " ".join(strip_html((s or {}).get("text", "")) for s in secs.values())
                jb["url"] = det.get("postingUrl") or jb["url"]
            except Exception:
                pass
    return out


def fetch_workday(c, prefilter, search_terms):
    # slug format: "<host-prefix>/<tenant>/<site>", e.g. "vfc.wd5/vfc/vfc_careers"
    host_prefix, tenant, site = c["slug"].split("/")
    base = f"https://{host_prefix}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    seen, out = set(), []
    for term in search_terms:
        offset = 0
        while offset < 400:
            d = http_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term})
            posts = d.get("jobPostings") or []
            for p in posts:
                path = p.get("externalPath", "")
                if not path or path in seen:
                    continue
                seen.add(path)
                out.append(job(
                    source="workday", company=c["name"], title=p.get("title", ""),
                    location=p.get("locationsText", ""), url=f"{base}/en-US/{site}{path}",
                    posted=workday_posted(p.get("postedOn")),
                    remote=("remote" in (p.get("locationsText") or "").lower()) or None, _path=path,
                ))
            offset += 20
            time.sleep(0.7)
            if offset >= (d.get("total") or 0) or not posts:
                break
    for jb in out:
        if prefilter(jb):
            time.sleep(0.5)
            try:
                det = http_json(f"{api}{jb['_path']}").get("jobPostingInfo", {})
                jb["text"] = strip_html(det.get("jobDescription", ""))
                jb["location"] = det.get("location", jb["location"]) + " " + " ".join(det.get("additionalLocations") or [])
                jb["employment"] = det.get("timeType", "")
                if det.get("remoteType"):
                    jb["workplace"] = det["remoteType"]
                    jb["remote"] = "remote" in det["remoteType"].lower() or jb["remote"]
                jb["posted"] = parse_date(det.get("startDate")) or jb["posted"]
            except Exception:
                pass
    return out


def fetch_adp(c):
    cid, ccid = c["slug"].split("/")
    base = "https://workforcenow.adp.com/mascsr/default"
    out, skip = [], 0
    while True:
        d = http_json(f"{base}/careercenter/public/events/staffing/v1/job-requisitions"
                      f"?cid={cid}&ccId={ccid}&lang=en_US&locale=en_US&$top=50&$skip={skip}")
        reqs = d.get("jobRequisitions") or []
        for j in reqs:
            locs = []
            for l in j.get("requisitionLocations") or []:
                a = l.get("address") or {}
                city = a.get("cityName", "")
                st = (a.get("countrySubdivisionLevel1") or {}).get("codeValue", "")
                locs.append(", ".join(x for x in (city, st) if x) or (l.get("nameCode") or {}).get("shortName", ""))
            loc = "; ".join(x for x in locs if x)
            jid = j.get("itemID", "")
            fields = {f.get("nameCode", {}).get("codeValue", ""): f.get("stringValue", "") for f in j.get("customFieldGroup", {}).get("stringFields", []) or []}
            out.append(job(
                source="adp", company=c["name"], title=j.get("requisitionTitle") or j.get("publishedJobTitle", ""),
                location=loc, remote=("remote" in loc.lower()) or None,
                url=f"{base}/mdf/recruitment/recruitment.html?cid={cid}&ccId={ccid}&jobId={jid}&lang=en_US",
                posted=parse_date(j.get("postDate")),
                employment=(j.get("workLevelCode") or {}).get("shortName", ""),
                text=" ".join(str(v) for v in fields.values()),
            ))
        skip += 50
        if not reqs or skip >= (d.get("meta") or {}).get("totalNumber", 0):
            break
    return out


def fetch_jibe(c):
    """Jibe career sites (e.g. rei.jobs): slug = the site's host."""
    out, page = [], 1
    while page <= 10:
        d = http_json(f"https://{c['slug']}/api/jobs?limit=100&page={page}")
        js = d.get("jobs") or []
        for x in js:
            j = x.get("data", {})
            text = " ".join(strip_html(j.get(k, "")) for k in ("description", "responsibilities", "qualifications"))
            out.append(job(
                source="jibe", company=c["name"], title=j.get("title", ""),
                location=j.get("full_location") or j.get("location_name", ""),
                remote=("remote" in (j.get("full_location", "") + j.get("title", "")).lower()) or None,
                url=f"https://{c['slug']}/jobs/{j.get('slug')}", posted=parse_date(j.get("posted_date", "")[:19]),
                text=text, employment=" ".join(j.get("tags2") or []) + " " + (j.get("employment_type") or ""),
                department=" ".join(cc.get("name", "") for cc in j.get("categories") or []),
            ))
        if len(out) >= (d.get("totalCount") or 0) or not js:
            break
        page += 1
    return out


def http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (" + UA + ")", "Accept": "text/html,application/xhtml+xml"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")


def jsonld_postings(page):
    """Every schema.org JobPosting in a page's <script type="application/ld+json"> blocks."""
    out = []
    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, flags=re.S | re.I):
        try:
            d = json.loads(html.unescape(raw.strip()) if raw.strip().startswith("&") else raw.strip())
        except Exception:
            try:
                d = json.loads(re.sub(r"[\x00-\x1f]", " ", raw.strip()))
            except Exception:
                continue
        stack = [d]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack += x
            elif isinstance(x, dict):
                t = x.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    out.append(x)
                else:
                    stack += [v for k, v in x.items() if k in ("@graph", "itemListElement", "item", "mainEntity")]
    return out


def _ld_location(x):
    locs = x.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    parts = []
    for l in locs:
        a = (l or {}).get("address") or {}
        if isinstance(a, str):
            parts.append(a); continue
        country = a.get("addressCountry")
        country = country.get("name", "") if isinstance(country, dict) else (country or "")
        parts.append(", ".join(v for v in (a.get("addressLocality"), a.get("addressRegion"), country) if v))
    remote = "TELECOMMUTE" in str(x.get("jobLocationType", "")).upper()
    if remote:
        req = x.get("applicantLocationRequirements") or []
        req = req if isinstance(req, list) else [req]
        names = [r.get("name", "") for r in req if isinstance(r, dict)]
        parts.insert(0, "Remote" + (f" ({', '.join(n for n in names if n)})" if any(names) else ""))
    return "; ".join(p for p in parts if p), remote


def _ld_salary(x):
    b = x.get("baseSalary") or {}
    if not isinstance(b, dict):
        return ""
    v = b.get("value") or {}
    unit = str((v.get("unitText") if isinstance(v, dict) else "") or b.get("unitText") or "").upper()
    lo, hi = (v.get("minValue"), v.get("maxValue")) if isinstance(v, dict) else (v, v)
    if unit == "YEAR" and lo and hi:
        try:
            return f"\nCompensation: ${float(lo):,.0f} - ${float(hi):,.0f}"
        except (TypeError, ValueError):
            return ""
    return ""


def ld_job(x, c, page_url):
    loc, remote = _ld_location(x)
    emp = x.get("employmentType") or ""
    return job(source="jsonld", company=c["name"], title=html.unescape(str(x.get("title") or "")).strip(),
               location=loc, remote=remote or None, url=x.get("url") or page_url,
               posted=parse_date(str(x.get("datePosted") or "")[:19]),
               text=strip_html(html.unescape(str(x.get("description") or ""))) + _ld_salary(x),
               employment=" ".join(emp) if isinstance(emp, list) else str(emp))


def fetch_jsonld(c, title_ok):
    """Career sites without a public feed (Jobvite, iCIMS, SuccessFactors, custom pages) that put
    schema.org JobPosting data in their job pages, as most do for Google search.
    slug = the job list page; optional link = regex a job page's link must match (default: /job/ or /jobs/<something>);
    optional max = most job pages to open per run (default 150); optional suffix = added to each job link
    (iCIMS needs "?in_iframe=1" to serve the page itself)."""
    listing = c["slug"]
    page = http_text(listing)
    out = [ld_job(x, c, listing) for x in jsonld_postings(page)]
    host = urllib.parse.urlparse(listing).netloc
    pat = re.compile(c.get("link") or r"/jobs?/[^/?#]+")
    links, seen = [], set()
    for href, text in re.findall(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', page, flags=re.S | re.I):
        u = urllib.parse.urljoin(listing, html.unescape(href))
        if urllib.parse.urlparse(u).netloc != host or not pat.search(u) or u in seen or u.rstrip("/") == listing.rstrip("/"):
            continue
        seen.add(u)
        title = strip_html(text)
        if title and not title_ok(title):
            continue  # a title your settings rule out anyway (too senior, skipped words), so don't open it
        links.append(u)
    for u in links[: int(c.get("max", 150))]:
        try:
            for x in jsonld_postings(http_text(u + c.get("suffix", ""))):
                out.append(ld_job(x, c, u))
        except Exception as e:
            print(f"  ! {c['name']} page {u}: {e}", file=sys.stderr)
        time.sleep(0.3)
    return out


def fetch_himalayas(queries):
    out, seen = [], set()
    for q in queries:
        try:
            d = http_json(f"https://himalayas.app/jobs/api/search?q={urllib.parse.quote(q)}&country=US")
        except Exception as e:
            print(f"  ! himalayas '{q}': {e}", file=sys.stderr)
            continue
        for j in d.get("jobs", []):
            url = j.get("applicationLink") or j.get("guid", "")
            if url in seen:
                continue
            seen.add(url)
            restr = j.get("locationRestrictions") or []
            sal = ""
            if j.get("minSalary"):
                sal = f"\nPay: {j.get('minSalary')}-{j.get('maxSalary')} {j.get('currency') or ''} {j.get('salaryPeriod') or ''}"
            out.append(job(
                source="himalayas", company=j.get("companyName", ""), title=j.get("title", ""),
                location="Remote" + (f" ({', '.join(restr)})" if restr else " (no country limit)"),
                remote=True, url=url, posted=parse_date(j.get("pubDate")),
                text=strip_html(j.get("description", "")) + " " + " ".join(j.get("categories") or []) + sal
                     + " seniority: " + " ".join(j.get("seniority") or []),
                employment=j.get("employmentType", ""),
            ))
        time.sleep(2)
    return out


# --------------------------------------------------------------------------- scoring

DEFAULT_PLACE_POINTS = {"remote": 5, "nyc_hybrid": 5, "nyc_unknown": 3, "nyc_onsite": 1,
                        "nearby_hybrid": 3, "nearby_unknown": 1, "nearby_onsite": -1, "other": -2}


# Related job titles: when a kind of job looks for the word on the left, titles with the words on the
# right count too (at 60% of its weight, title only), so good jobs with unexpected names aren't missed.
RELATED_TITLES = {
    "production": ["operations coordinator", "operations associate", "operations analyst", "operations specialist",
                   "production coordinator", "manufacturing coordinator", "process improvement", "continuous improvement",
                   "plant operations", "launch coordinator"],
    "manufacturing": ["operations coordinator", "process engineer", "industrial engineer", "plant operations"],
    "supply chain": ["logistics coordinator", "logistics analyst", "inventory analyst", "inventory planner", "procurement",
                     "purchasing", "vendor management", "fulfillment", "materials planner"],
    "sourcing": ["procurement", "purchasing", "vendor management", "supplier"],
    "planning": ["allocation analyst", "replenishment", "forecasting", "forecast analyst"],
    "product development": ["product coordinator", "product specialist", "development coordinator", "line planner",
                            "product operations", "product line manager"],
    "product manager": ["product owner", "product operations", "associate product manager"],
    "operations": ["business operations", "program coordinator", "project coordinator", "strategy and operations",
                   "bizops", "chief of staff"],
    "quality": ["quality control", "quality assurance", "qa specialist", "quality coordinator"],
    "merchandis": ["assortment", "category analyst", "buyer"],
    "analyst": ["business analyst", "insights analyst", "reporting analyst", "operations analyst"],
    "ai trainer": ["ai writer", "ai content", "model trainer", "ai data specialist", "content evaluator", "search quality",
                   "response evaluator", "ai specialist", "expert contributor"],
    "ai tutor": ["ai writer", "model trainer", "subject matter expert", "expert contributor"],
    "annotation": ["data curation", "data quality", "data collection", "transcription", "content review", "labeler"],
    "evaluation": ["red team", "red teaming", "model evaluation", "safety evaluation", "benchmark"],
    "data analyst": ["analytics associate", "bi analyst", "reporting analyst", "data associate", "data specialist",
                     "data coordinator"],
    "machine learning": ["mlops", "ml ops", "ai operations", "model operations"],
    "rlhf": ["human feedback", "preference data"],
    "data operations": ["data ops", "ai operations", "data program"],
}


def related_titles(keywords):
    """{related title: weight} for a kind of job's keywords, leaving out anything it already lists."""
    have = {k.lower() for k in keywords}
    out = {}
    for kw, w in keywords.items():
        for r in RELATED_TITLES.get(kw.lower(), []):
            if r not in have:
                out[r] = max(out.get(r, 0), round(float(w) * 0.6, 1))
    return out


class Scorer:
    def __init__(self, p):
        self.p = p
        L, V, F = p["location"], p["level"], p["filters"]
        self.city = [k.lower() for k in L["city_keywords"]]
        self.nearby = [k.lower() for k in L.get("nearby_keywords", [])]
        self.city_exclude = [k.lower() for k in L.get("city_exclude", [])]
        self.city_label = L.get("label", "NYC")
        self.is_nyc = any("new york" in k or k == "nyc" for k in self.city)
        self.skip_kinds = set(L.get("skip_kinds", []))
        self.remote_regions = [k.lower() for k in L["remote_ok_regions"]]
        self.excl_level = [k.lower() for k in V["exclude_title_words"]]
        self.pen_level = [k.lower() for k in V["penalize_title_words"]]
        self.entry = [k.lower() for k in V["entry_title_words"]]
        self.excl_title = [k.lower() for k in F["exclude_title_words"]]
        self.max_age = F.get("max_age_days", 60)
        self.skills = [s.lower() for s in p.get("skills", {}).get("list", [])]
        resume = HERE / "resume.txt"
        rtext = p.get("person", {}).get("resume", "") or (resume.read_text(errors="ignore") if resume.exists() else "")
        self.resume_words = set(re.findall(r"[a-z][a-z+#.]{2,}", rtext.lower()))

    # --- location -------------------------------------------------------------
    @staticmethod
    def work_mode(j):
        wp = (j["workplace"] or "").lower().replace("-", "").replace(" ", "")
        d = (j["text"] or "")[:6000].lower()
        if "hybrid" in wp or re.search(r"\bhybrid\b", d):
            return "hybrid"
        if wp in ("onsite", "inoffice", "office") or re.search(r"fully (on[- ]?site|in[- ]office|in[- ]person)|"
                                                               r"(5|five) days (a|per) week in (the )?office|"
                                                               r"this (role|position) is (fully )?(on[- ]?site|in[- ]person)", d):
            return "onsite"
        return "unknown"

    def where(self, j):
        kind, label = self._where(j)
        if kind and (kind in self.skip_kinds or kind.split("_")[-1] in self.skip_kinds):
            return None, ""
        return kind, label

    def _where(self, j):
        loc = j["location"].lower()
        wp = (j["workplace"] or "").lower()
        is_remote = bool(j["remote"]) or "remote" in loc or "remote" in wp
        in_city = (any(has(loc, k) or k in loc for k in self.city)
                   or (self.is_nyc and (re.search(r"(^|[;(/]\s*)new york\s*($|[;)/])", loc)
                                        or re.search(r"new york > new york|> new york$", loc))))  # last one: workday style
        if any(k in loc for k in self.city_exclude):
            in_city = False
        nearby = any(k in loc for k in self.nearby)
        if (in_city or nearby) and is_remote and self.p["location"]["allow_remote"] and "hybrid" not in wp:
            return "remote", f"Remote (or {self.city_label} office)"
        if in_city or nearby:
            mode = self.work_mode(j)
            place = self.city_label if in_city else f"commutable from {self.city_label}"
            label = {"hybrid": f"Hybrid, {place}", "onsite": f"In person, {place}", "unknown": f"{place} (in person or hybrid, not stated)"}[mode]
            return ("nyc_" if in_city else "nearby_") + mode, label
        if is_remote and self.p["location"]["allow_remote"]:
            # reject remote roles limited to other countries
            foreign = re.search(r"\b(uk|united kingdom|canada|germany|france|india|europe|emea|apac|australia|brazil|"
                                r"mexico|spain|poland|netherlands|ireland|japan|singapore|philippines|argentina|"
                                r"colombia|portugal|italy|sweden|switzerland|austria|latam|china|korea|israel|"
                                r"south africa|nigeria|kenya|egypt|pakistan|bangladesh|vietnam|indonesia|turkey|"
                                r"romania|ukraine|greece|chile|peru|new zealand|iraq|norway|denmark|finland|malaysia|kuala lumpur|london|"
                                r"toronto|vancouver|montreal|berlin|paris|tokyo|sydney|dubai|amsterdam|dublin|munich|zurich|seoul|bangalore|bengaluru|"
                                r"asia|vietnam|idn|vnm|chn|hkg|twn|khm|tha|bgd|lka|mys|phl|jpn|kor|deu|fra|gbr|ita|esp|che|nld|can|mex|bra)\b", loc)
            us = any(has(loc, k) for k in self.remote_regions if k != "remote") or "no country limit" in loc
            anywhere = self.p["location"].get("remote_anywhere")
            if foreign and not anywhere and not re.search(r"\b(us|usa|united states|north america|americas)\b", loc):
                return None, ""
            # a title naming another country or region (e.g. "Sales Rep - Canada", "EMEA") is not a US role
            if not anywhere and re.search(r"[-–(,]\s*(canada|emea|apac|latam|uk|europe|australia|mexico|brazil|india|japan|germany)\b", j["title"].lower()):
                return None, ""
            return "remote", "Remote" + (" (US)" if us else "")
        if self.p["location"].get("include_other_us_locations") and re.search(r"united states|\b[A-Z]{2}\b|usa", j["location"]):
            return "other", "Elsewhere in US"
        return None, ""

    # --- cheap pre-filter (title + location only) -------------------------------
    def title_ok(self, title):
        t = title.lower()
        return not (any(has(t, k) for k in self.excl_title) or any(has(t, k) for k in self.excl_level))

    def prefilter(self, j):
        t = j["title"].lower()
        if any(has(t, k) for k in self.excl_title):
            return False
        if any(has(t, k) for k in self.excl_level):
            return False
        if not self.p["level"].get("include_internships") and re.search(r"\bintern(ship)?\b", t):
            return False
        return self.where(j)[0] is not None

    # --- companies where you know someone: show every opening, flagged ---------
    def score_connection(self, j):
        kind, wlabel = self.where(j)
        reasons = ["You have a connection here", wlabel or (j["location"] or "location not listed")]
        if j["employment"]:
            reasons.append(j["employment"])
        return dict(score=50.0, track="Connections", track_key="connection", where=wlabel or j["location"], reasons=reasons)

    # --- full score ---------------------------------------------------------------
    def score(self, j, tags):
        if j.get("connection") == "places" and self.where(j)[0] is None:
            return None
        if j.get("connection"):
            return self.score_connection(j)
        if not self.prefilter(j):
            return None
        t, d = j["title"].lower(), (j["text"] or "").lower()
        emp = (j["employment"] or "").lower()
        if not self.p["level"].get("include_contract"):
            if re.search(r"contract|freelance|temporary|\btemp\b|part[- ]?time|intern|seasonal|per[- ]?diem", emp + " " + t):
                return None
            if re.search(r"paid tasks|\bgig\b|project-based", t):
                return None
            if re.search(r"independent contractor|\b1099\b|contract (role|position|basis|engagement)|freelance|"
                         r"this is a (temporary|contract)|fixed[- ]term|hourly (rate|pay)|per hour|/\s?(hr|hour)\b|pay: [\d.]+-[\d.]+ \w* hourly", d):
                return None
        if j["posted"] and (NOW - j["posted"]).days > self.max_age:
            return None
        reasons, score = [], 0.0

        # years of experience
        yrs = [int(a) for a in re.findall(r"(\d{1,2})\s*\+?\s*(?:-|–|to)?\s*\d{0,2}\s*\+?\s*years?(?:\s+of)?(?:\s+\w+){0,4}\s+experience", d)]
        yrs = [y for y in yrs if y <= 20]
        if yrs:
            need = min(yrs)
            if need > self.p["level"]["max_years_required"]:
                return None
            if need <= 2:
                score += 2; reasons.append(f"asks for {need}+ yrs experience")
            elif need >= 3:
                score -= 1; reasons.append(f"asks for {need}+ yrs (a stretch)")
        if re.search(r"entry[- ]level|new grad|recent graduate|early career|no experience required", d + " " + t):
            score += 2; reasons.append("described as entry level")

        # where
        kind, wlabel = self.where(j)
        # remote and hybrid are your ideal; in-person jobs are kept but ranked lower
        score += self.p["location"].get("points", {}).get(kind, DEFAULT_PLACE_POINTS.get(kind, 0))
        reasons.insert(0, wlabel)

        # management experience
        mx = self.p.get("experience", {})
        my = mx.get("management_years", 0)
        if my:
            mreq = re.findall(r"(\d{1,2})\s*\+?\s*(?:-|–|to)?\s*\d{0,2}\s*\+?\s*years?(?:\s+of)?(?:\s+\w+){0,3}\s+(?:management|managerial|leadership|supervisory|people management)", d)
            mreq = [int(x) for x in mreq if int(x) <= 20]
            mt = [k for k in mx.get("manager_title_words", []) if has(t, k.lower())]
            if mreq and min(mreq) <= my:
                score += 3; reasons.append(f"wants {min(mreq)}+ yrs management (you have {my})")
            elif mt:
                score += 2; reasons.append(f"manager-level role (you have {my} yrs managing)")

        # level in title
        ent = [k for k in self.entry if has(t, k)]
        if ent:
            score += 2; reasons.append(f"entry-type title ({ent[0]})")
        if any(has(t, k) for k in self.pen_level):
            score -= 2

        # tracks
        best = None
        for key, tr in self.p["tracks"].items():
            s, hits = 0.0, []
            for kw, w in tr["keywords"].items():
                kl = kw.lower()
                if has(t, kl):
                    s += 2 * w; hits.append(kw)
                elif has(d, kl):
                    s += min(w, 2) * 0.5
            if not hits:  # no direct title match: try related titles
                for rt, w in tr.setdefault("_related", related_titles(tr["keywords"])).items():
                    if has(t, rt):
                        s += 2 * w; hits.append(rt + " (related)")
                        break
            if key in tags:
                s += tr.get("company_bonus", 0)
            elif tr.get("require_any") and not any(has(t + " " + d, r.lower()) for r in tr["require_any"]):
                continue  # e.g. a generic supply-chain job is not an outdoor-industry job
            if best is None or s > best[1]:
                best = (key, s, hits)
        if best is None:
            best = ("other", 0.0, [])
        key, ts, hits = best
        score += min(ts, 18)
        label = self.p["tracks"][key]["label"] if key in self.p["tracks"] else "Other"
        reasons.append(f"{label}" + (f": title matches {', '.join(hits[:3])}" if hits else ""))

        # background
        bg = [k for k in self.p["background"]["keywords"] if has(t + " " + d, k.lower())]
        if bg:
            score += self.p["background"]["bonus"]; reasons.append(f"uses your background ({', '.join(bg[:2])})")

        # skills
        sk = [s for s in self.skills if has(d, s)]
        if self.resume_words:
            sk += [w for w in ("python", "sql", "java", "excel", "cad") if w in self.resume_words and has(d, w) and w not in sk]
        if sk:
            score += min(len(sk), 4); reasons.append(f"skills: {', '.join(sk[:4])}")

        if re.search(r"contract|freelance|contractor", emp + " " + t):
            reasons.append("contract/freelance")
        if j["posted"] and (NOW - j["posted"]).days <= 7:
            score += 1; reasons.append("posted this week")
        return dict(score=round(score, 1), track=label, track_key=key, where=wlabel, reasons=reasons)


# --------------------------------------------------------------------------- report

CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a65;--card:#fff;--line:#e6e3dc;--accent:#1f6f5c;--new:#c2410c}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe6;--muted:#a3a29c;--card:#1f1f1d;--line:#33322f;--accent:#5cc3a5;--new:#fb923c}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}
.meta{color:var(--muted);font-size:13px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:16px 0}
.tabs button{border:1px solid var(--line);background:var(--card);color:var(--fg);padding:6px 12px;border-radius:999px;cursor:pointer}
.tabs button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.job{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:8px 0;display:grid;grid-template-columns:44px 1fr;gap:12px}
.sc{font-weight:700;font-size:18px;color:var(--accent);text-align:center}
.t a{color:var(--fg);font-weight:600;text-decoration:none}.t a:hover{text-decoration:underline}
.co{color:var(--muted);font-size:13px}.why{font-size:13px;margin-top:4px}
.new{color:var(--new);font-size:11px;font-weight:700;margin-left:6px}
.job{position:relative}.x{position:absolute;top:10px;right:10px;border:1px solid var(--line);background:transparent;color:var(--muted);
 border-radius:6px;font-size:12px;padding:2px 8px;cursor:pointer}.x:hover{color:var(--fg);border-color:var(--muted)}
.job .t{padding-right:110px}.job.hidden{display:none}body.showhidden .job.hidden{display:grid;opacity:.45}
.tools{display:flex;gap:12px;flex-wrap:wrap;font-size:13px;color:var(--muted);margin:-4px 0 8px}
.tools button{border:none;background:none;color:var(--accent);cursor:pointer;padding:0;font-size:13px;text-decoration:underline}
"""


# Claude's fit reviews (written by the daily run into fits.json, keyed by job id)
try:
    FITS = json.loads((HERE / "fits.json").read_text(encoding="utf-8"))
except Exception:
    FITS = {}


CO_DROP = r"\b(inc|llc|ltd|co|corp|corporation|company|technologies|technology|labs|hq|the|group|brands)\b"
TITLE_DROP = r"\b(remote|hybrid|on[- ]?site|us|usa|united states|new york|nyc|ny|brooklyn|manhattan|full[- ]time)\b"


def dup_key(company, title):
    """Same company + same title (ignoring "Inc", "(NYC office)", "- Remote", req numbers...) = same job."""
    c = re.sub(r"\(.*?\)", " ", company.lower())
    c = re.sub(r"\W", "", re.sub(CO_DROP, " ", c))[:20]
    t = re.sub(r"\(.*?\)|\[.*?\]|\b[a-z]*\d{4,}\w*", " ", title.lower())
    t = re.sub(r"\W", "", re.sub(TITLE_DROP, " ", t))
    return c, t


def merge_dup(r, other_url, other_loc, other_pay):
    """Fold a duplicate listing into the one kept: add its location and pay if missing, note the extra listing."""
    if other_loc and other_loc.strip() and other_loc.strip().lower() not in r["location"].lower() and len(r["location"]) < 200:
        r["location"] = (r["location"] + "; " + other_loc.strip()).strip("; ")
    if other_pay and not r.get("salary"):
        r["salary"] = other_pay
    if other_url and other_url != r["url"]:
        r.setdefault("also", [])
        if other_url not in r["also"]:
            r["also"].append(other_url)


def job_data(rows, stats):
    return {"runAt": NOW.isoformat(), "stats": stats, "jobs": [
        {"id": hashlib.sha1(r["url"].encode()).hexdigest()[:16], "title": r["title"], "company": r["company"],
         "location": r["location"][:160], "where": r["where"], "score": r["score"], "track": r["track"],
         "trackKey": r["track_key"], "reasons": r["reasons"], "url": r["url"], "posted": r["posted"], "new": r["new"],
         "desc": r.get("desc", ""), "fit": FITS.get(hashlib.sha1(r["url"].encode()).hexdigest()[:16]),
         "salary": r.get("salary"), "postedAt": r.get("postedAt", ""), "also": r.get("also", [])}
        for r in rows], **ALIVE}


# Every opening seen on this run (not just matches), so the tracker can tag a saved job "Closed"
# when its posting is gone from a company board that was checked.
ALIVE = {"alive": [], "checked": []}


# --lean (used on your own computer): write only output/jobs.json, which the Job Tracker app and the
# morning cloud run read. Everything else lives in Claude, so no report or spreadsheet is kept here.
LEAN = "--lean" in sys.argv
OBSOLETE_IN_LEAN = ["output/report.html", "output/jobs.csv", "output/last_run.txt", "tracker_template.html", "tracker_state.json"]


def write_report(rows, folder, stats):
    folder.mkdir(parents=True, exist_ok=True)
    if LEAN:
        (folder / "jobs.json").write_text(json.dumps(job_data(rows, stats), ensure_ascii=False), encoding="utf-8")
        for name in OBSOLETE_IN_LEAN:
            try:
                (HERE / name).unlink()
            except OSError:
                pass
        return
    with open(folder / "jobs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["score", "new", "track", "title", "company", "where", "location", "posted", "why", "url"])
        for r in rows:
            w.writerow([r["score"], "yes" if r["new"] else "", r["track"], r["title"], r["company"], r["where"],
                        r["location"], r["posted"], "; ".join(r["reasons"]), r["url"]])

    def card(r):
        e = html.escape
        return (f'<div class="job" data-track="{e(r["track_key"])}" data-url="{e(r["url"])}"><button class="x" title="Hide this job">Not interested</button><div class="sc">{r["score"]:.0f}</div><div>'
                f'<div class="t"><a href="{e(r["url"])}" target="_blank" rel="noopener">{e(r["title"])}</a>'
                f'{"<span class=new>NEW</span>" if r["new"] else ""}</div>'
                f'<div class="co">{e(r["company"])} · {e(r["location"][:120])}{" · posted " + e(r["posted"]) if r["posted"] else ""}</div>'
                f'<div class="why">{e(" · ".join(r["reasons"]))}</div></div></div>')

    tracks = sorted({(r["track_key"], r["track"]) for r in rows})
    buttons = '<button class="on" data-f="all">All</button>' + "".join(
        f'<button data-f="{k}">{html.escape(l)}</button>' for k, l in tracks) + '<button data-f="new">New only</button>'
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Job Matches</title><style>{CSS}</style></head><body><main>
<h1>Job matches</h1>
<div class="meta">Run {NOW.astimezone().strftime('%b %d, %Y %I:%M %p')} · {stats}</div>
<div class="tabs">{buttons}</div>
<div class="tools"><span id="hc"></span><button id="sh">Show hidden</button><button id="cp">Copy hidden links (to make it permanent, paste into not_interested.txt)</button></div>
<div id="list">{''.join(card(r) for r in rows)}</div>
</main><script>
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{{
 document.querySelectorAll('.tabs button').forEach(x=>x.classList.toggle('on',x===b));
 const f=b.dataset.f;document.querySelectorAll('.job').forEach(j=>{{
  j.style.display=(f==='all'||j.dataset.track===f||(f==='new'&&j.querySelector('.new')))?'':'none'}});}});
// "Not interested": remembered in this browser, so the same jobs stay hidden on later runs.
let hid=[];try{{hid=JSON.parse(localStorage.getItem('jobsearch-hidden')||'[]')}}catch(e){{}}
const save=()=>{{try{{localStorage.setItem('jobsearch-hidden',JSON.stringify(hid))}}catch(e){{}}}};
const paint=()=>{{let n=0;document.querySelectorAll('.job').forEach(j=>{{const h=hid.includes(j.dataset.url);j.classList.toggle('hidden',h);
 j.querySelector('.x').textContent=h?'Undo':'Not interested';if(h)n++}});document.getElementById('hc').textContent=n+' hidden'}};
document.querySelectorAll('.job .x').forEach(b=>b.onclick=()=>{{const u=b.closest('.job').dataset.url;
 hid=hid.includes(u)?hid.filter(x=>x!==u):hid.concat(u);save();paint()}});
document.getElementById('sh').onclick=e=>{{document.body.classList.toggle('showhidden');
 e.target.textContent=document.body.classList.contains('showhidden')?'Hide hidden':'Show hidden'}};
document.getElementById('cp').onclick=e=>{{navigator.clipboard.writeText(hid.join('\\n')).then(()=>{{e.target.textContent='Copied '+hid.length+' links'}})}};
paint();
</script></body></html>"""
    (folder / "report.html").write_text(page, encoding="utf-8")
    # data for the Job Tracker web page
    data = job_data(rows, stats)
    (folder / "jobs.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    # report.html = the same Job Tracker app as the Claude version, with the job list built in.
    # tracker_state.json (saved/applied jobs, notes, connections from the Claude tracker) is copied
    # here each morning so this page starts from the same state.
    tpl = HERE / "tracker_template.html"
    if tpl.exists():
        seed = {}
        st = HERE / "tracker_state.json"
        if st.exists():
            try:
                seed = json.loads(st.read_text(encoding="utf-8"))
            except Exception:
                pass
        js = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
        inject = f"<script>window.JOBS_DATA={js(data)};window.TRACKER_SEED={js(seed)};</script>\n"
        page = tpl.read_text(encoding="utf-8")
        i = page.find("<script")
        page = page[:i] + inject + page[i:] if i >= 0 else page + inject
        (folder / "report.html").write_text(page, encoding="utf-8")


# --------------------------------------------------------------------------- main

def load_not_interested():
    """not_interested.txt: one entry per line. A job link hides that job,
    'company: Name' hides a whole company, 'title: word' hides titles containing the word."""
    urls, comps, words = set(), [], []
    f = HERE / "not_interested.txt"
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if low.startswith("company:"):
                comps.append(low.split(":", 1)[1].strip())
            elif low.startswith("title:"):
                words.append(low.split(":", 1)[1].strip())
            else:
                urls.add(line)
    return urls, comps, words


def apply_settings(p, s):
    """settings.json comes from the Job Tracker's Settings page and overrides profile.toml."""
    L, V = p["location"], p["level"]
    loc = s.get("location") or {}
    # A place word must name a place: drop country-only words ("us", "united states")
    # and bits under 3 letters ("ny") that would match almost any location.
    TOO_BROAD = {"us", "usa", "u.s.", "united states", "united states of america", "america", "remote"}
    def places(v):
        return [k.strip().lower() for k in v if len(k.strip()) >= 3 and k.strip().lower() not in TOO_BROAD]
    if places(loc.get("keywords") or []):
        L["city_keywords"] = places(loc["keywords"])
    for a, b in (("exclude", "city_exclude"), ("nearby", "nearby_keywords")):
        if a in loc:
            L[b] = places(loc[a])
    if loc.get("label"):
        L["label"] = loc["label"]
    p["add_companies"] = [{"name": c["name"], "ats": c["ats"], "slug": c["slug"], "tags": c.get("tags") or []}
                          for c in s.get("addCompanies") or [] if c.get("name") and c.get("slug")
                          and c.get("ats") in ("greenhouse", "lever", "ashby")]
    # companies where you know someone (the Job Tracker's Connections tab): every opening is shown, flagged
    p["connections"] = [re.sub(r"\W", "", c.lower()) for c in s.get("connections") or [] if len(re.sub(r"\W", "", c)) > 2]
    p["skip_companies"] = [c.strip().lower() for c in s.get("skipCompanies") or [] if c.strip()]
    setup = s.get("setup") or {}
    L["allow_remote"] = setup.get("remote", True)
    skip = []
    if not setup.get("hybrid", True):
        skip.append("hybrid")
    if not setup.get("inperson", True):
        skip += ["onsite", "unknown"]
    L["skip_kinds"] = skip
    if setup.get("remoteAnywhere"):
        L["remote_anywhere"] = True
    if setup.get("searchTerms"):
        p.setdefault("workday", {})["search_terms"] = setup["searchTerms"]
    lv = s.get("level") or {}
    if lv.get("maxYears") is not None:
        V["max_years_required"] = int(lv["maxYears"])
    for a, b in (("includeContract", "include_contract"), ("includeInternships", "include_internships")):
        if a in lv:
            V[b] = bool(lv[a])
    for a, b in (("excludeWords", "exclude_title_words"), ("entryWords", "entry_title_words")):
        if lv.get(a) is not None:
            V[b] = lv[a]
    if lv.get("managementYears") is not None:
        p.setdefault("experience", {})["management_years"] = int(lv["managementYears"])
    if s.get("skills") is not None:
        p.setdefault("skills", {})["list"] = s["skills"]
    if s.get("tracks"):
        p["tracks"] = {t["key"]: {"label": t["label"], "keywords": {k: float(w) for k, w in t["keywords"].items()},
                                  "require_any": t.get("requireAny", []), "company_bonus": t.get("companyBonus", 3)}
                       for t in s["tracks"] if t.get("key") and t.get("keywords")}
    if s.get("backgroundWords") is not None:
        p["background"]["keywords"] = s["backgroundWords"]
    if s.get("remoteSearches") is not None:
        p["himalayas"]["queries"] = s["remoteSearches"]
    if s.get("excludeTitleWords") is not None:
        p["filters"]["exclude_title_words"] = s["excludeTitleWords"]
    if s.get("maxAgeDays"):
        p["filters"]["max_age_days"] = int(s["maxAgeDays"])
    if s.get("minPay"):
        p["output"]["min_pay"] = int(s["minPay"])
    if s.get("resumeText"):
        p.setdefault("person", {})["resume"] = s["resumeText"]
    if s.get("summary"):
        p.setdefault("person", {})["summary"] = s["summary"]
    return p


def main():
    p = tomllib.loads((HERE / "profile.toml").read_text(encoding="utf-8"))
    sf = HERE / "settings.json"
    if sf.exists():
        try:
            apply_settings(p, json.loads(sf.read_text(encoding="utf-8")))
            print("Using your settings from the Job Tracker app")
        except Exception as e:
            print(f"  ! couldn't read settings.json, using profile.toml: {e}", file=sys.stderr)
    companies = tomllib.loads((HERE / "companies.toml").read_text(encoding="utf-8"))["companies"]
    # companies you approved from "Suggested companies" in the Job Tracker
    have = {(c["ats"], c["slug"].lower()) for c in companies}
    companies += [c for c in p.get("add_companies", []) if (c["ats"], c["slug"].lower()) not in have]
    skip_cos = p.get("skip_companies", [])  # "Not interested in this company" from the Job Tracker
    if skip_cos:
        companies = [c for c in companies if c["name"].strip().lower() not in skip_cos]
    sc = Scorer(p)
    conn_keys = p.get("connections", [])
    wd_terms = p.get("workday", {}).get("search_terms", ["Remote"])

    def run(c):
        try:
            ats = c["ats"]
            if ats == "greenhouse":
                js = fetch_greenhouse(c)
            elif ats == "lever":
                js = fetch_lever(c)
            elif ats == "ashby":
                js = fetch_ashby(c)
            elif ats == "workable":
                js = fetch_workable(c)
            elif ats == "smartrecruiters":
                js = fetch_smartrecruiters(c, sc.prefilter)
            elif ats == "jibe":
                js = fetch_jibe(c)
            elif ats == "adp":
                js = fetch_adp(c)
            elif ats == "workday":
                js = fetch_workday(c, sc.prefilter, wd_terms)
            elif ats == "jsonld":
                js = fetch_jsonld(c, sc.title_ok)
            else:
                raise ValueError(f"unknown ats '{ats}'")
            for j in js:
                j["tags"] = c.get("tags", [])
                # connection=true in companies.toml: every opening; a connection from the app: openings in places you'd work
                j["connection"] = True if c.get("connection") else ("places" if any(k in re.sub(r"\W", "", c["name"].lower()) for k in conn_keys) else False)
            print(f"  {c['name']}: {len(js)} openings")
            print(f"PROGRESS done {c['name']}", flush=True)
            return js
        except Exception as e:
            print(f"  ! {c['name']} ({c['ats']}/{c['slug']}): {e}", file=sys.stderr)
            print(f"PROGRESS done {c['name']}", flush=True)
            return []

    print(f"PROGRESS total {len(companies) + (1 if p.get('himalayas', {}).get('enabled') else 0)}", flush=True)
    print("Fetching company job boards...")
    all_jobs = []
    with ThreadPoolExecutor(8) as ex:
        for js in ex.map(run, [c for c in companies if c["ats"] != "workday"]):
            all_jobs += js
    for c in companies:  # Workday rate-limits, so go one at a time
        if c["ats"] == "workday":
            all_jobs += run(c)
    if p.get("himalayas", {}).get("enabled"):
        print("Searching Himalayas remote jobs...")
        qs = list(p["himalayas"]["queries"])
        extra = [r for q in qs for r in RELATED_TITLES.get(q.lower(), [])[:2] if r not in qs]
        hj = fetch_himalayas(qs + list(dict.fromkeys(extra))[:6])
        print(f"  {len(hj)} openings")
        print("PROGRESS done remote-jobs site", flush=True)
        all_jobs += hj

    ALIVE["alive"] = sorted({hashlib.sha1(j["url"].encode()).hexdigest()[:16] for j in all_jobs if j.get("url")})
    ALIVE["checked"] = sorted({j["company"] for j in all_jobs if j.get("source") != "himalayas"})
    out_dir = HERE / p["output"]["folder"]
    seen_file = out_dir / "seen.json"
    seen = json.loads(seen_file.read_text()) if seen_file.exists() else {}

    first_run = not seen
    ni_urls, ni_companies, ni_words = load_not_interested()
    all_jobs = [j for j in all_jobs if j["company"].strip().lower() not in skip_cos]
    rows, dedup = [], {}
    # company job boards first, so when a job is on both, the company's own listing is the one kept
    all_jobs.sort(key=lambda j: j.get("source") in ("himalayas", "jsonld"))
    for j in all_jobs:
        if (j["url"] in ni_urls or any(c in j["company"].lower() for c in ni_companies)
                or any(has(j["title"].lower(), w) for w in ni_words)):
            continue
        key = dup_key(j["company"], j["title"])
        if key in dedup:
            if dedup[key] is not None:
                merge_dup(dedup[key], j["url"], j["location"], parse_salary(j["text"]))
            continue
        s = sc.score(j, j.get("tags", []))
        if not s or s["score"] < p["output"].get("min_score", 10):
            continue
        pay = parse_salary(j["text"])
        if pay and p["output"].get("min_pay") and pay["max"] < p["output"]["min_pay"]:
            continue
        uid = j["url"]
        rows.append(dict(**s, title=j["title"], company=j["company"], location=j["location"].strip(),
                         url=j["url"], posted=j["posted"].strftime("%b %d") if j["posted"] else "",
                         desc=re.sub(r"\s+", " ", j["text"] or "")[:5000],
                         salary=pay, postedAt=j["posted"].strftime("%Y-%m-%d") if j["posted"] else "",
                         new=(not first_run) and uid not in seen))
        dedup[key] = rows[-1]
        seen.setdefault(uid, NOW.strftime("%Y-%m-%d"))
    # Jobs found by a run on your own computer (home_jobs.json, copied in by the daily cloud run).
    # Some job sites block servers but not home connections; this adds what only the home run could see.
    home = HERE / "home_jobs.json"
    if home.exists():
        try:
            hd = json.loads(home.read_text(encoding="utf-8"))
            age = NOW - datetime.fromisoformat(hd["runAt"])
            if age < timedelta(days=4):
                have = {r["url"] for r in rows}
                added = 0
                for h in hd["jobs"]:
                    if not h["where"].lower().startswith("remote") and (
                            "commutable" in h["where"].lower() or any(k in h["location"].lower() for k in sc.city_exclude)):
                        continue  # a place your current settings leave out
                    if h["url"] in have or h["url"] in ni_urls or any(c in h["company"].lower() for c in ni_companies):
                        continue
                    k = dup_key(h["company"], h["title"])
                    if dedup.get(k) is not None:
                        merge_dup(dedup[k], h["url"], h["location"], h.get("salary"))
                        continue
                    rows.append(dict(score=h["score"], track=h["track"], track_key=h["trackKey"], reasons=h["reasons"],
                                     where=h["where"], title=h["title"], company=h["company"], location=h["location"],
                                     url=h["url"], posted=h["posted"], desc=h.get("desc", ""),
                                     salary=h.get("salary"), postedAt=h.get("postedAt", ""),
                                     new=(not first_run) and h["url"] not in seen))
                    dedup[k] = rows[-1]
                    seen.setdefault(h["url"], NOW.strftime("%Y-%m-%d"))
                    added += 1
                ALIVE["alive"] = sorted(set(ALIVE["alive"]) | set(hd.get("alive", [])))
                ALIVE["checked"] = sorted(set(ALIVE["checked"]) | set(hd.get("checked", [])))
                print(f"Added {added} jobs from your home computer's run ({age.days} days old)")
            else:
                print(f"Skipped home_jobs.json: it is {age.days} days old")
        except Exception as e:
            print(f"  ! could not read home_jobs.json: {e}", file=sys.stderr)
    rows.sort(key=lambda r: -r["score"])
    cap, per = p["output"].get("max_per_company", 0), {}
    if cap:
        kept = []
        for r in rows:
            per[r["company"]] = per.get(r["company"], 0) + 1
            if per[r["company"]] <= cap:
                kept.append(r)
        rows = kept

    stats = f"{len(all_jobs)} openings scanned, {len(rows)} matches"
    write_report(rows, out_dir, stats)
    seen_file.write_text(json.dumps(seen, indent=0))

    print(f"\n{stats}. Top {p['output']['top_n_console']}:\n")
    for r in rows[: p["output"]["top_n_console"]]:
        print(f"{r['score']:5.1f}  {r['title'][:60]:60}  {r['company'][:28]:28}  {r['where']}")
    if not LEAN:
        print(f"\nFull report: {out_dir / 'report.html'}\nSpreadsheet: {out_dir / 'jobs.csv'}")
    print("DONE " + str(out_dir / "jobs.json"))


# ---- Updates from GitHub: a copy of the Job Tracker made in someone else's Claude gets the newest program
# (and the newest app screen, which the app installs itself) from the public repository named in update_from.txt.
UPDATE_PROGRAM = ["jobsearch.py", "toml39.py", "profile.toml", "companies.toml", "README.md", "run_job_search.sh"]


def self_update():
    src = HERE / "update_from.txt"
    if "--no-update" in sys.argv or not src.exists():
        return
    repo = src.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return
    base = f"https://raw.githubusercontent.com/{repo}/main/"

    def get(path):
        req = urllib.request.Request(base + path, headers={"User-Agent": "job-tracker-update"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()

    changed_self = False
    try:
        want = get("program/version.txt").decode().strip()
        have = (HERE / "version.txt").read_text(encoding="utf-8").strip() if (HERE / "version.txt").exists() else ""
        if want and want != have:
            got = {f: get("program/" + f) for f in UPDATE_PROGRAM}  # all or nothing
            for f, data in got.items():
                changed_self |= f == "jobsearch.py" and data != (HERE / f).read_bytes()
                (HERE / f).write_bytes(data)
            (HERE / "version.txt").write_text(want, encoding="utf-8")
            print("UPDATED program", want, flush=True)
    except Exception as e:
        print("update check skipped:", e, flush=True)
    try:
        want = get("app/version.txt").decode().strip()
        app = HERE / "app"
        have = (app / "version.txt").read_text(encoding="utf-8").strip() if (app / "version.txt").exists() else ""
        if want and want != have:
            page, news = get("app/index.html"), get("app/whatsnew.txt")
            app.mkdir(exist_ok=True)
            (app / "index.html").write_bytes(page)
            (app / "whatsnew.txt").write_bytes(news)
            (app / "version.txt").write_text(want, encoding="utf-8")
            print("UPDATED app", want, flush=True)
    except Exception as e:
        print("app update check skipped:", e, flush=True)
    if changed_self:  # run the new version of this program
        import subprocess
        sys.exit(subprocess.call([sys.executable, str(HERE / "jobsearch.py")] + sys.argv[1:] + ["--no-update"]))


if __name__ == "__main__":
    self_update()
    if "--update-only" in sys.argv:
        sys.exit(0)
    main()
