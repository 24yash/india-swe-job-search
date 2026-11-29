"""Crawl public job-board APIs, filter roles against profile.json, score and rank them.

Usage:
    python3 crawl.py                 # all companies in companies.json
    python3 crawl.py --only Stripe   # one or more company names (comma-separated)
    python3 crawl.py --max-age 30    # widen freshness window (days)

Writes output/jobs-<date>.csv, output/jobs-<date>.md and output/rejected-<date>.csv,
and keeps output/seen.json so each run flags roles that are new since the last run.
Read only: it calls public GET/search endpoints and never applies or signs in.
"""
import argparse
import collections
import contextlib
import dataclasses
import csv
import fcntl
import html
import io
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).parent
OUT = ROOT / "output"
UA = {"User-Agent": "Mozilla/5.0 (job-search research script; read-only)"}
NOW = datetime.now(timezone.utc)  # for posting ages
# Local date for file names and history, fixed when the run starts (report.py uses it too), so a run that crosses midnight
# writes one set of files. JOB_SEARCH_DATE pins it, e.g. to --rescore a refresh that started the day before.
TODAY = os.environ.get("JOB_SEARCH_DATE") or datetime.now().strftime("%Y-%m-%d")
os.environ["JOB_SEARCH_DATE"] = TODAY  # report/changes import `crawl` again while this file runs as __main__: same date

def write_atomic(path, text):
    """Write through a temp file and a rename, so a crash mid-write or a reader in another process
    (a LinkedIn run and a board re-crawl can overlap) never sees half a file."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def csv_text(cols, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, cols)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


@contextlib.contextmanager
def output_lock():
    """One output rebuild at a time across processes. Not re-entrant: take it once, at the outermost call."""
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / ".rebuild.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _rx(v):
    """A profile regex: a string, or a list of alternatives (each wrapped in a group, so an anchor or an inner '|'
    can't leak into its neighbours). Lists make the rules editable item by item instead of by string surgery."""
    return v if isinstance(v, str) else "|".join(f"(?:{a})" for a in v) if v else r"(?!)"


def _compile_rules(node):
    """Turn every list of regex alternatives in the profile's rule sections into one pattern string."""
    if isinstance(node, dict):
        return {k: (_rx(v) if isinstance(v, list) and all(isinstance(x, str) for x in v) and k not in ("families_enabled", "queries", "cities",
                                                                                                        "city_queries", "india_markers", "home_markers", "exclude_companies")
                    else _compile_rules(v)) for k, v in node.items()}
    return node


PROFILE = json.loads((ROOT / "profile.json").read_text())
PROFILE["title"] = _compile_rules(PROFILE["title"])
PROFILE["fit"] = _compile_rules(PROFILE.get("fit", {}))
INDIA = PROFILE["location"]["india_markers"]
HOME = PROFILE["location"]["home_markers"]


@dataclass
class Job:
    company: str
    title: str
    location: str
    url: str
    posted: datetime | None
    text: str
    remote: bool = False
    pay_posted: str = ""
    meta: dict = field(default_factory=dict)


# ---------------------------------------------------------------- fetchers

SESSION = requests.Session()  # some boards (Microsoft) rate-limit cookieless clients
SESSION.headers.update(UA)


def get(url, **kw):
    for attempt in range(5):
        r = SESSION.get(url, timeout=30, **kw)
        if r.status_code != 429:
            break
        time.sleep(2 ** attempt * 3)  # rate limited: back off and retry
    r.raise_for_status()
    return r.json()


def post(url, body, **kw):
    """POST with the same patience as get(): back off on 429 and 5xx, retry dropped connections."""
    for attempt in range(5):
        try:
            r = SESSION.post(url, json=body, timeout=30, **kw)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt * 3)
            continue
        if r.status_code != 429 and r.status_code < 500:
            break
        if attempt < 4:
            time.sleep(2 ** attempt * 3)
    r.raise_for_status()
    return r.json()


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", "\n", s, flags=re.I)
    return re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", s))


def posting_gone(e):
    """A detail call's failure means the posting closed only on 404/410; a 429, 5xx or dropped connection says nothing
    about the posting. Readers keep such a posting from the list data (meta detail=unread) and end with DetailsUnread,
    so the posting is not treated as closed (the listing itself was complete, so nothing else is carried)."""
    return getattr(getattr(e, "response", None), "status_code", None) in (404, 410)


def detail_failed(failed, reader, e):
    failed.append(f"{reader} detail call failed ({getattr(getattr(e, 'response', None), 'status_code', None) or type(e).__name__})")


class DetailsUnread(RuntimeError):
    """The board's listing was read completely; only some descriptions failed (kept as detail=unread stubs).
    Postings missing from such a read have closed, so nothing is carried, and the read still counts as good."""


def raise_if_failed(failed):
    if failed:  # a read with postings kept from the list only must not look complete
        raise DetailsUnread(f"{failed[0]} ({len(failed)} postings kept from the list)")


def parse_ts(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc)
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d", "%B %d, %Y", "%Y-%m-%d %I:%M %p"):
        try:
            d = datetime.strptime(v.replace("Z", "+00:00"), fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def workday_age(s):
    """'Posted 3 Days Ago' / 'Posted Today' / 'Posted 30+ Days Ago' -> datetime."""
    s = (s or "").lower()
    if "today" in s:
        return NOW
    if "yesterday" in s:
        return NOW - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*day", s)
    return NOW - timedelta(days=int(m.group(1))) if m else None


# Whole words only: substring matching took "North Dakota" for Kota (Rajasthan). Kota Kinabalu is in Malaysia.
INDIA_RE = re.compile("|".join(("(?<![a-z])" if k[:1].isalpha() else "") + re.escape(k) + ("(?![a-z])" if k[-1:].isalpha() else "")
                               for k in INDIA), re.I)


ONLY_IN_CODE = re.compile(r"(?:^|/)\s*[^,/]+,\s*in\s*(?:$|/)")  # "Greenwood, IN" = Indiana; "Pune, MH, IN" stays India


IND_PREFIX = re.compile(r"(?:^|[/|;]\s*)ind\s*[-–:]")  # Workday's "IND - Any Location (Remote)" (Teladoc)
US_IND = re.compile(r"indianapolis|indiana|plainfield|,\s*in\b|\busa?\b|united states")  # "IND" is also Indianapolis's code


def in_india(loc):
    l = (loc or "").lower()
    if IND_PREFIX.search(l) and not US_IND.search(l):
        return True
    if not INDIA_RE.search(l) or "kota kinabalu" in l:
        return False
    # ", in" alone is ambiguous: a two-part "City, IN" is the US state code, so it needs another India marker
    hits = {m.group(0).lower() for m in INDIA_RE.finditer(l)}
    return not (hits <= {", in"} and ONLY_IN_CODE.search(l))


def title_family(title):
    """'core', an enabled family from profile.json `title.families` (currently 'ai', 'generic'), or None if the title
    doesn't fit. Order: exclude (always) → exclude_client / exclude_domain (unless a developer marker or core title)
    → include (core) → exclude_unless_core → families (a disabled family keeps its titles out)."""
    T = PROFILE["title"]
    t = re.sub(r"\s+", " ", title.lower()).strip()  # "Software  Engineer" (double space) is still a software engineer
    if re.search(T["exclude"], t):  # seniority, eligibility, non-developer role types
        return None
    # words that also name teams or products ('Ads Manager', 'Security Engineering', 'Test Infrastructure'): when the
    # title's head (before ' - ', ',', '(' …) is a core development title, only the head can disqualify it
    head = re.split(r"\s+[-–—|:/]\s+|\s*[,(]\s*|\s*[–—]\s*", t, maxsplit=1)[0]
    scope = head if re.search(T["include"], head) else t
    if re.search(T.get("exclude_head", r"(?!)"), scope):
        return None
    if re.search(T.get("exclude_client", r"(?!)"), t) and not re.search(T.get("client_override", r"(?!)"), t):
        return None  # client-side stack words (empty by default: frontend and mobile roles are kept)
    if (re.search(T.get("exclude_domain", r"(?!)"), t) and not re.search(T.get("core_override", r"(?!)"), t)
            and not re.search(T["include"], t)):  # any core title wins: 'Software Development Engineer II, ... Workplace Support Tech'
        return None  # support / hardware-design titles out; 'ML Engineer II - Backend' kept by its marker
    if re.search(T["include"], t):
        return "core"
    if re.search(T.get("exclude_unless_core", r"(?!)"), t):  # 'Security Engineer' out, 'Software Engineer - Security' kept above
        return None
    for name, rx in T.get("families", {}).items():  # in order: a title in a disabled family stays out,
        if re.search(rx, t):                          # even if a later family ('generic') would match it
            return name if name in T.get("families_enabled", []) else None
    return None


def title_ok(title):
    """The cheap gate every reader applies before fetching a description."""
    return title_family(title) is not None


def needs_software_jd(title, family):
    """Titles that don't say 'software' by themselves: the description has to show software work."""
    return family != "core" or bool(re.search(PROFILE["title"].get("jd_check_titles", r"(?!)"), title.lower()))


def jd_terms(pattern, text, group=True):
    """Distinct terms a pattern finds, so 'api' and 'APIs' count once."""
    terms = {re.sub(r"(?<=\w{3})s$", "", m.group(0).lower()) for m in re.finditer(pattern, text or "", re.I)}
    if not group:
        return terms
    out = set(terms)
    for name, rx in (("sql/html/css", r"sql|html5?|css3?"),  # query/markup languages count once together
                     ("bus protocols", r"spi|i2c|uart|jtag"),  # so do hardware bus protocols
                     ("programming languages",  # and bare language names: 'C, C++, Java, Python' is one fact, not four
                      r"java|python|golang|go|c|c\+\+|c#|in c|javascript|typescript|kotlin|scala|rust|ruby|swift|dart|php|perl|elixir|\.net|dot ?net")):
        group = {t for t in out if re.fullmatch(rx, t)}
        if group:
            out = (out - group) | {name}
    return out


def dev_vocabulary():
    """The one development vocabulary: general terms plus the strong ones (strong is a subset by construction)."""
    cfg = PROFILE["title"]["software_jd"]
    return f"(?:{cfg['signals']})|(?:{cfg.get('strong_signals', r'$^')})"


def software_jd(text, strict=True, allow_empty=True):
    """Does the description show development work? Development terms come from one vocabulary (general + strong);
    penalty terms are hardware / plant / ops-admin / QA words. Judged by dominance, never by subtraction.
    strict (generic / ai titles): >= min_signals development terms, more development than penalty terms, and at
    least one strong term (one that means building software). Lenient (MTS, Programmer Analyst, titles that say
    developer): rejected only when penalty terms outnumber development terms; allow_empty=False also needs one term."""
    cfg = PROFILE["title"]["software_jd"]
    sw = len(jd_terms(dev_vocabulary(), text))
    hw = len(jd_terms(cfg.get("hardware_signals", r"(?!)"), text))
    if not strict:  # boilerplate JDs (Citi, Pure Storage MTS): only clear hardware/ops evidence rejects
        # no terms at all: give the benefit of the doubt only when there's barely any text (a truncated JD), not when a
        # full description says nothing about development (payments operations under a 'Team Developer' title)
        return (sw > 0 and sw >= hw) or (hw == 0 and sw == 0 and (allow_empty == "always" or (allow_empty and len((text or "").strip()) < 400)))
    strong = len(jd_terms(cfg.get("strong_signals", cfg["signals"]), text))
    # dominance, not subtraction (one stray word can't cancel the evidence), and at least one term that means building software
    return sw >= cfg["min_signals"] and sw > hw and strong >= 1


def off_profile_track(title, text, family, company=""):
    """The development track a role belongs to when it doesn't fit the profile (profile.json `fit`), else None.
    Title naming the track → that track; title silent → the JD needs jd_min track terms and more track terms than
    web/backend terms. A title that says backend / full stack / web / Java overrides both."""
    fit = PROFILE.get("fit", {})
    t = re.sub(r"\s+", " ", title.lower())
    if re.search(fit.get("track_override", r"(?!)"), t):
        return None
    # application-stack terms, one by one (not the whole development vocabulary: 'code review' or 'algorithms' appear in
    # embedded and web JDs alike, so they can't tell the tracks apart)
    dev = len(jd_terms(fit.get("app_terms", r"(?!)"), text, group=False))
    vendor = bool(re.search(fit.get("vendor_employers", r"(?!)"), company.lower())) if company else False
    for name, tr in fit.get("exclude_tracks", {}).items():
        if re.search(tr["title"], t) and not (vendor and name == "crm_platform" and family == "core"):
            return name  # (Workday's own 'Software Engineer, Workday Extend' builds the platform)
        if name == "crm_platform" and vendor:  # the vendor's own engineers build the platform: only a title can say otherwise
            continue
        need = tr["jd_min"] if family == "core" else tr.get("jd_min_non_core", tr["jd_min"])
        if re.search(tr.get("jd_role", r"(?!)"), text or "", re.I):  # the JD names the role itself: "The Quality Engineer supports…"
            return name
        if family == "core" and tr.get("core_needs_role"):  # developers also write tests: only "As a QA Engineer…" counts
            continue
        n = len(jd_terms(tr["jd"], text))
        if n >= need and (n > dev or not tr.get("dominance", True)):  # Apex/SOQL/LWC identify a CRM role outright
            return name
    return None


def greenhouse(c):
    """List first (no descriptions: ~12x smaller for big boards), then fetch descriptions only for
    India roles whose title fits."""
    base = f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs"
    failed = []  # detail calls that failed for a reason other than the posting being gone
    for j in get(base)["jobs"]:
        loc = j.get("location", {}).get("name", "")
        # some boards name only the work mode here ('Hybrid', 'In-Office': Cloudflare) and keep the city in a
        # metadata field such as 'Job Posting Location'
        meta = [str(v) for m in j.get("metadata") or [] if "location" in (m.get("name") or "").lower()
                for v in (m.get("value") if isinstance(m.get("value"), list) else [m.get("value")]) if v]
        loc = " / ".join(dict.fromkeys(filter(None, [loc, *meta])))
        if not (title_ok(j["title"]) and (in_india(loc) or "remote" in loc.lower())):
            continue
        try:
            detail = get(f"{base}/{j['id']}")
        except requests.RequestException as e:
            if posting_gone(e):
                continue  # closed between the list and the detail call
            detail_failed(failed, "Greenhouse", e)
            yield Job(c["name"], j["title"], loc, j["absolute_url"], parse_ts(j.get("first_published") or j.get("updated_at")), "",
                      remote="remote" in loc.lower(), meta={"detail": "unread"})
            continue
        yield Job(c["name"], j["title"], loc, j["absolute_url"],
                  parse_ts(j.get("first_published") or j.get("updated_at")),
                  strip_html(detail.get("content")), remote="remote" in loc.lower())
    raise_if_failed(failed)


def lever(c):
    """Lever's public postings API. Boards hosted on Lever's EU instance (companies.json "region": "eu") answer only
    on api.eu.lever.co (Employ's India roles, 21 Nov 2026)."""
    api = "api.eu.lever.co" if c.get("region") == "eu" else "api.lever.co"
    for j in get(f"https://{api}/v0/postings/{c['slug']}?mode=json"):
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location") or ""]
        text = j.get("descriptionPlain", "") + "\n" + "\n".join(
            l.get("text", "") + "\n" + strip_html(l.get("content")) for l in j.get("lists", [])
        ) + "\n" + (j.get("additionalPlain") or "")
        yield Job(c["name"], j["text"], " / ".join(locs), j["hostedUrl"], parse_ts(j.get("createdAt")),
                  text, remote=j.get("workplaceType") == "remote", meta={"commitment": cat.get("commitment", "")})


def ashby(c):
    d = get(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}?includeCompensation=true")
    for j in d["jobs"]:
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations", [])]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        yield Job(c["name"], j["title"], " / ".join(filter(None, locs)), j["jobUrl"],
                  parse_ts(j.get("publishedAt")), j.get("descriptionPlain", ""),
                  remote=bool(j.get("isRemote")), pay_posted=comp,
                  meta={"employmentType": j.get("employmentType", "")})


SMARTRECRUITERS_INDIA_CAP = 3000  # India postings per board; Bosch lists ~670


def smartrecruiters(c):
    """SmartRecruiters' public postings API, filtered to India on the server (country=in): paging the whole board
    stopped at 1,000 of Bosch's 5,000+ postings and missed most of its India ones (21 Nov 2026)."""
    base = f"https://api.smartrecruiters.com/v1/companies/{c['slug']}/postings"
    offset, failed, streak = 0, [], 0
    while True:
        d = get(base, params={"limit": 100, "offset": offset, "country": "in"})
        if "content" not in d:  # an error body or a changed API must not read as an empty board
            raise RuntimeError("SmartRecruiters answer has no content list")
        for j in d["content"]:
            if (j.get("location") or {}).get("country", "").lower() != "in" or not title_ok(j["name"]):
                continue
            loc = j.get("location") or {}
            # same form as the postingUrl a detail read returns ("<id>-<title slug>"), so a stub keeps the posting's identity
            url = f"https://jobs.smartrecruiters.com/{c['slug']}/{j['id']}-{re.sub(r'[^a-z0-9]+', '-', j['name'].lower())}"
            if streak >= 3:  # throttled: stop calling (each failure waits ~90 s in get()); keep the rest from the list
                failed.append("SmartRecruiters detail calls stopped after 3 failures in a row")
                det = {"_unread": True}
            else:
                try:
                    det = get(f"{base}/{j['id']}")
                    streak = 0
                except requests.RequestException as e:
                    if posting_gone(e):
                        continue
                    detail_failed(failed, "SmartRecruiters", e)
                    streak += 1
                    det = {"_unread": True}
            sec = (det.get("jobAd") or {}).get("sections") or {}
            text = "\n".join(strip_html((sec.get(k) or {}).get("text")) for k in ("jobDescription", "qualifications", "additionalInformation"))
            yield Job(c["name"], j["name"], ", ".join(filter(None, [loc.get("city"), loc.get("country", "").upper()])),
                      det.get("postingUrl") or url, parse_ts(j.get("releasedDate")), text, remote=bool(loc.get("remote")),
                      meta={"detail": "unread"} if det.get("_unread") else {})
        offset += 100
        total = d.get("totalFound", 0)
        if offset >= total:
            break
        if offset >= SMARTRECRUITERS_INDIA_CAP:  # a partial listing must not look complete
            raise RuntimeError(f"SmartRecruiters lists {total} India postings; read the first {SMARTRECRUITERS_INDIA_CAP}")
    raise_if_failed(failed)


WORKDAY_INDIA_CAP = 3000  # postings per board through the India facet; larger boards are logged


def workday_india_facet(api):
    """The board's own India filter: a country facet ('India'), else every location value in India.
    Its values are listed in the response's facets; None if the board has neither."""
    d = post(f"{api}/jobs", {"limit": 1, "offset": 0, "searchText": "", "appliedFacets": {}})
    country, locations = None, []

    def walk(facets):
        nonlocal country
        for f in facets:
            values = f.get("values") or []
            if values and "facetParameter" in values[0]:  # a group (locationMainGroup) holding facets
                walk(values)
                continue
            param = f.get("facetParameter", "")
            if "country" in param.lower():
                ids = [v["id"] for v in values if (v.get("descriptor") or "").strip().lower() == "india"]
                if ids:
                    country = (param, ids)
            elif param == "locations":
                locations.extend(v["id"] for v in values if in_india(v.get("descriptor") or ""))

    walk(d.get("facets", []))
    return country or (("locations", locations) if locations else None)


def workday(c):
    host = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
    api = f"{host}/wday/cxs/{c['tenant']}/{c['site']}"
    seen, todo, failed, list_failed = set(), [], [], []

    def scan(query, facets, cap):
        offset, total = 0, None
        while offset < cap:
            try:
                d = post(f"{api}/jobs", {"limit": 20, "offset": offset, "searchText": query, "appliedFacets": facets})
            except requests.RequestException as e:  # keep the pages already read instead of losing the whole board
                if offset == 0:
                    raise
                list_failed.append(f"Workday page at offset {offset} failed ({type(e).__name__})")
                break
            posts = d.get("jobPostings", [])
            if total is None:
                total = d.get("total", 0)  # Workday reports the total on the first page only
            for j in posts:
                path = j.get("externalPath", "")
                if path in seen or not title_ok(j.get("title", "")):
                    continue
                seen.add(path)
                loc = j.get("locationsText", "")
                if in_india(loc) or "location" in loc.lower():  # "3 Locations" needs the detail call
                    todo.append(j)
            offset += 20
            if not posts or offset >= total:
                break
        return total

    try:
        india = workday_india_facet(api)
    except (requests.RequestException, ValueError) as e:  # facet list unreadable: fall back to keyword searches
        print(f"  {c['name']}: Workday facet list failed ({type(e).__name__}); using keyword searches", file=sys.stderr, flush=True)
        india = None
        # keyword searches are capped and can miss postings, so this read must not count as a complete listing
        list_failed.append(f"Workday India facet list failed ({type(e).__name__}); read by keyword search")
    if india:  # every India posting, whatever its title: the title filter runs here, not in Workday's search
        total = scan("", {india[0]: india[1]}, WORKDAY_INDIA_CAP)
        if total and total > WORKDAY_INDIA_CAP:
            print(f"  {c['name']}: {total} India postings, read the first {WORKDAY_INDIA_CAP}", file=sys.stderr, flush=True)
    else:  # no India filter on this board: search text, which caps results and only finds the words we type
        for query in ("software engineer", "software engineer Bangalore", "software engineer India", "backend engineer", "software developer India"):
            scan(query, {}, 200)

    def detail(j):  # one request per job: run a few at a time instead of one after another
        try:
            info = get(f"{api}{j['externalPath']}").get("jobPostingInfo", {})
        except requests.RequestException as e:
            code = getattr(e.response, "status_code", None)
            if code in (404, 410):
                return None  # closed between the search and the detail call; don't lose the rest of the board
            # throttled (429 / bot check) or a network error: the posting is still open, so a silent None would make
            # the board read as cleanly empty (Visa, 20 Nov). Keep it from the list data (a DetailsUnread read, not a failed one).
            loc = j.get("locationsText", "")
            if not in_india(loc):  # "3 Locations": no India location to keep a stub with, so the listing is incomplete
                list_failed.append(f"Workday detail call failed ({code or type(e).__name__}) for a multi-location posting")
                return None
            failed.append(f"Workday detail call failed ({code or type(e).__name__})")
            return Job(c["name"], j["title"], loc, f"{host}/{c['site']}{j['externalPath']}", workday_age(j.get("postedOn")), "",
                       meta={"detail": "unread"})
        locs = " / ".join([info.get("location", "")] + info.get("additionalLocations", []))
        return Job(c["name"], info.get("title", j["title"]), locs, info.get("externalUrl") or f"{host}/{c['site']}{j['externalPath']}",
                   parse_ts(info.get("startDate")) or workday_age(j.get("postedOn")),
                   strip_html(info.get("jobDescription")), remote="remote" in (info.get("remoteType") or "").lower())

    # 3 detail calls per board (x 3 boards in SHARED_HOST_SLOTS): 6 per board still drew 429s on 20-21 Nov 2026
    with ThreadPoolExecutor(3) as pool:
        yield from filter(None, pool.map(detail, todo))
    if list_failed:  # a partial listing must not look complete: crawl() then merges in the previous crawl's postings
        raise RuntimeError(f"{list_failed[0]}; kept the postings read before it")
    raise_if_failed(failed)


ORACLE_INDIA_CAP = 3000  # India requisitions per site; JPMorgan lists ~280, Oracle ~340
# Sites with more India requisitions than the cap (Kotak lists ~11,700, mostly branch banking) are read by these broad
# keywords instead; each keyword's results must fit under the cap, or the read is partial.
ORACLE_KEYWORDS = ("software", "engineer", "developer", "programmer", "SDE", "SWE", "technical staff", "full stack", "backend", "frontend")


def oracle(c):
    """Oracle Recruiting Cloud (JPMorgan, Oracle…): the public REST API behind the company's own careers site.
    Lists every India requisition (no keyword) and filters titles here: keyword searches missed titles such as
    "Engineer II, Software Dev." (Liquidity Services, 21 Nov 2026)."""
    api = f"https://{c['host']}/hcmRestApi/resources/latest"
    seen, todo, failed, page_size = set(), [], [], 200
    capped = []

    def scan(keyword):
        """Read one search to the end (or the cap); returns the site's total for it."""
        offset, total = 0, None
        while True:
            finder = (f'findReqs;siteNumber={c["site"]},' + (f'keyword="{keyword}",' if keyword else "")
                      + f'location=India,limit={page_size},offset={offset},sortBy=POSTING_DATES_DESC')
            d = get(f"{api}/recruitingCEJobRequisitions", params={"onlyData": "true", "finder": finder,
                                                                  "expand": "requisitionList.secondaryLocations"})
            item = (d.get("items") or [{}])[0]
            if "requisitionList" not in item:  # a changed or broken answer must not read as "no openings"
                raise RuntimeError("Oracle search answer has no requisitionList")
            page = item.get("requisitionList") or []
            total = item.get("TotalJobsCount", total)
            if offset == 0 and not keyword and (total or 0) > ORACLE_INDIA_CAP:
                return total  # too many to list: the caller switches to keyword searches
            for j in page:
                locs = [j.get("PrimaryLocation") or ""] + [s.get("Name", "") for s in j.get("secondaryLocations") or []]
                if j["Id"] in seen or not title_ok(j.get("Title", "")) or not any(in_india(l) for l in locs):
                    continue
                seen.add(j["Id"])
                todo.append((j, locs))
            offset += page_size
            # the reported total decides the end; a short page alone (postings closing mid-read) doesn't
            if not page or (total is not None and offset >= total) or (total is None and len(page) < page_size):
                return total
            if offset >= ORACLE_INDIA_CAP:
                capped.append(f"Oracle search {keyword or 'India'!r} lists {total}; read the first {ORACLE_INDIA_CAP}")
                return total

    total = scan("")
    if (total or 0) > ORACLE_INDIA_CAP:
        print(f"  {c['name']}: {total} India requisitions; reading by keyword", file=sys.stderr, flush=True)
        for keyword in ORACLE_KEYWORDS:
            scan(keyword)
    capped = capped[0] if capped else ""

    def detail(item):
        j, locs = item
        try:
            finder = f'ById;Id="{j["Id"]}",siteNumber={c["site"]}'
            info = (get(f"{api}/recruitingCEJobRequisitionDetails", params={"expand": "all", "onlyData": "true", "finder": finder})
                    .get("items") or [{}])[0]
        except requests.RequestException as e:
            if posting_gone(e):
                return None
            detail_failed(failed, "Oracle", e)
            info = {"_unread": True}
        text = "\n".join(strip_html(info.get(k)) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"))
        return Job(c["name"], j["Title"], " / ".join(filter(None, locs)),
                   f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}/job/{j['Id']}",
                   parse_ts(info.get("ExternalPostedStartDate") or j.get("PostedDate")), text,
                   remote="remote" in (info.get("WorkplaceType") or "").lower(),
                   meta={"commitment": info.get("JobSchedule") or ""} | ({"detail": "unread"} if info.get("_unread") else {}))

    with ThreadPoolExecutor(6) as pool:
        yield from filter(None, pool.map(detail, todo))
    if capped:  # a partial listing must not look complete
        raise RuntimeError(capped)
    raise_if_failed(failed)


def rippling(c):
    """Rippling ATS public board (ats.rippling.com/<slug>)."""
    base = f"https://api.rippling.com/platform/api/ats/v1/board/{c['slug']}/jobs"
    failed = []
    for j in get(base):
        loc = (j.get("workLocation") or {}).get("label", "")
        if not title_ok(j.get("name", "")) or not (in_india(loc) or "remote" in loc.lower()):
            continue
        try:
            d = get(f"{base}/{j['uuid']}")
        except requests.RequestException as e:
            if posting_gone(e):
                continue
            detail_failed(failed, "Rippling", e)
            yield Job(c["name"], j["name"], loc, j["url"], None, "", remote="remote" in loc.lower(), meta={"detail": "unread"})
            continue
        desc = d.get("description") or {}
        text = "\n".join(strip_html(v) for v in (desc.values() if isinstance(desc, dict) else [desc]) if isinstance(v, str))
        inr = [p for p in d.get("payRangeDetails") or [] if p.get("currency") == "INR"]
        pay = f"INR {inr[0]['rangeStart']:,.0f}–{inr[0]['rangeEnd']:,.0f}" if inr else ""
        yield Job(c["name"], j["name"], " / ".join(d.get("workLocations") or [loc]), j["url"], parse_ts(d.get("createdOn")),
                  text, remote="remote" in loc.lower(), pay_posted=pay,
                  meta={"employmentType": (d.get("employmentType") or {}).get("label", "")})
    raise_if_failed(failed)


def amazon(c):
    for q in ("software development engineer", "backend engineer"):
        for offset in range(0, 300, 100):
            d = get("https://www.amazon.jobs/en/search.json", params={
                "base_query": q, "country": "IND", "result_limit": 100, "offset": offset, "sort": "recent"})
            for j in d.get("jobs", []):
                yield Job(c["name"], j["title"], j.get("normalized_location") or j.get("location", ""),
                          "https://www.amazon.jobs" + j["job_path"], parse_ts(j.get("posted_date")),
                          "\n".join(strip_html(j.get(k)) for k in ("description", "basic_qualifications", "preferred_qualifications")))
            if len(d.get("jobs", [])) < 100:
                break


def recruitee(c):
    """Recruitee careers sites (<slug>.recruitee.com): the public offers feed the careers page uses."""
    d = get(f"https://{c['slug']}.recruitee.com/api/offers/")
    for o in d.get("offers") or []:
        locs = [", ".join(x for x in (l.get("city"), l.get("state"), l.get("country")) if x) for l in o.get("locations") or []] \
            or [", ".join(x for x in (o.get("city"), o.get("country")) if x)]
        india = [l for l in locs if in_india(l) or "india" in l.lower()]
        if not title_ok(o.get("title", "")) or not (india or (o.get("country_code") or "").upper() == "IN"):
            continue
        text = strip_html((o.get("description") or "") + "\n" + (o.get("requirements") or ""))
        yield Job(c["name"], o["title"], " / ".join(india) or "India", o.get("careers_url") or f"https://{c['slug']}.recruitee.com/o/{o['slug']}",
                  parse_ts(o.get("published_at") or o.get("created_at")), text, remote=bool(o.get("remote")),
                  meta={"employmentType": o.get("employment_type_code") or ""})


def eightfold(c):
    """Eightfold PCSX careers sites (Microsoft, Qualcomm, Autodesk…): the public search API behind the site."""
    host, domain = c["host"], c["domain"]
    failed = []
    if c.get("api") == "v2":  # older Eightfold sites (Netflix): public list API, description from the detail call
        v2 = f"https://{host}/api/apply/v2/jobs"
        for start in range(0, 500, 10):
            pos = get(v2, params={"domain": domain, "location": "India", "start": start, "num": 10}).get("positions", [])
            for p in pos:
                if not title_ok(p["name"]):
                    continue
                try:
                    text = strip_html(get(f"{v2}/{p['id']}", params={"domain": domain}).get("job_description"))
                except requests.RequestException as e:
                    if posting_gone(e):
                        continue  # closed between the list and the detail call
                    detail_failed(failed, "Eightfold", e)
                    text, p = "", p | {"_unread": True}
                yield Job(c["name"], p["name"], " / ".join(p.get("locations") or [p.get("location", "")]),
                          p.get("canonicalPositionUrl") or f"https://{host}/careers/job/{p['id']}",
                          parse_ts(p.get("t_create")), text, remote=(p.get("work_location_option") or "") == "remote",
                          meta={"detail": "unread"} if p.get("_unread") else {})
            if len(pos) < 10:
                break
        raise_if_failed(failed)
        return
    api = f"https://{host}/api/pcsx"
    SESSION.get(f"https://{host}/careers?domain={domain}")  # sets the cookies the API expects
    seen = set()
    for q in ("software engineer", "backend"):
        for start in range(0, 200, 10):
            d = get(f"{api}/search", params={"domain": domain, "query": q, "location": "India", "start": start, "num": 10})
            pos = d.get("data", {}).get("positions", [])
            for p in pos:
                if p["id"] in seen or not title_ok(p["name"]):
                    continue
                seen.add(p["id"])
                time.sleep(0.5)
                try:
                    det = get(f"{api}/position_details", params={"position_id": p["id"], "domain": domain, "hl": "en"})["data"]
                except (requests.RequestException, KeyError) as e:
                    if isinstance(e, KeyError) or posting_gone(e):
                        continue  # closed between the search and the detail call
                    detail_failed(failed, "Eightfold", e)
                    det = {"_unread": True}
                yield Job(c["name"], p["name"], " / ".join(p.get("standardizedLocations") or p.get("locations", [])),
                          det.get("publicUrl") or f"https://{host}/careers/job/{p['id']}",
                          parse_ts(p.get("postedTs")), strip_html(det.get("jobDescription")),
                          remote=(p.get("workLocationOption") or "") == "remote", meta={"detail": "unread"} if det.get("_unread") else {})
            if len(pos) < 10:
                break
    raise_if_failed(failed)


def portal(c):
    """A company's own careers portal: see portals/."""
    import portals
    yield from portals.fetch(c, sys.modules[__name__])


def microsoft(c):
    yield from eightfold(c | {"host": "apply.careers.microsoft.com", "domain": "microsoft.com"})


def atlassian(c):
    for j in get("https://www.atlassian.com/endpoint/careers/listings"):
        url = (j.get("portalJobPost") or {}).get("portalUrl", "")
        yield Job(c["name"], j["title"], " / ".join(j.get("locations", [])), url,
                  parse_ts((j.get("portalJobPost") or {}).get("updatedDate")),
                  "\n".join(strip_html(j.get(k)) for k in ("overview", "responsibilities", "qualifications")),
                  remote="remote" in " ".join(j.get("locations", [])).lower())


def google(c):
    """Google careers embeds results as JSON in AF_initDataCallback('ds:1'); 20 per page."""
    base = "https://www.google.com/about/careers/applications/jobs/results/"
    seen = set()
    for q in ("software engineer", "backend", "software developer"):
        for page in range(1, 11):
            r = SESSION.get(base, timeout=30, params={"location": "India", "q": q, "page": page,
                                                      "target_level": ["EARLY", "MID"]})
            m = re.search(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel", r.text, re.S)
            jobs = json.loads(m.group(1))[0] if m else None
            if not jobs:
                break
            for j in jobs:
                if j[0] in seen:
                    continue
                seen.add(j[0])
                locs = " / ".join(l[0] for l in (j[9] or []))
                text = "\n".join(strip_html((j[k] or [None, ""])[1]) for k in (10, 3, 4, 19) if isinstance(j[k], list))
                yield Job(c["name"], j[1], locs, f"{base}{j[0]}", parse_ts(j[12][0]) if j[12] else None, text,
                          remote="remote" in locs.lower())


LI_API = "https://www.linkedin.com/jobs-guest/jobs/api"
LI_DETAILS_FILE = ROOT / "output" / "linkedin-details.json"
LI_DETAILS = json.loads(LI_DETAILS_FILE.read_text()) if LI_DETAILS_FILE.exists() else {}  # job id -> description
LI_LOCK = threading.Lock()
LI_STATE = {"last": 0.0, "strikes": 0}
LI_SEEN = set()  # job ids already handled this run, shared by both LinkedIn passes
DEEP = False  # --deep: add per-city role searches and a much bigger company sweep (slow; LinkedIn rate-limits)


class RateLimited(Exception):
    pass


LI_NET_RETRY_WAITS = (15, 30, 60, 120, 240, 480)  # ~16 min in all: rides out sleep/wake, Wi-Fi changes, brief outages


def li_request(url, params):
    """One LinkedIn GET that waits out network drops (the laptop sleeping, Wi-Fi switching) instead of ending
    the whole pass; only a network that stays down for ~16 min raises. HTTP errors are returned as usual."""
    for wait in LI_NET_RETRY_WAITS + (None,):
        try:
            return SESSION.get(url, timeout=30, params=params)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as e:
            if wait is None:
                raise
            print(f"  LinkedIn: network error ({type(e).__name__}); retrying in {wait}s", file=sys.stderr, flush=True)
            time.sleep(wait)


def li_get(url, **params):
    """Every LinkedIn request goes through here: one request per LI_GAP seconds across both LinkedIn
    passes, and a growing back-off on 429. After 4 consecutive 429s, LinkedIn has blocked us for now,
    so stop instead of waiting on it for hours; the caller keeps what it already has."""
    while True:
        with LI_LOCK:
            wait = LI_STATE["last"] + PROFILE["linkedin"]["seconds_between_requests"] - time.time()
            if wait > 0:
                time.sleep(wait)
            r = li_request(url, params)
            LI_STATE["last"] = time.time()
            if r.status_code != 429:
                LI_STATE["strikes"] = 0
                return r
            LI_STATE["strikes"] += 1
            if LI_STATE["strikes"] >= 4:
                raise RateLimited("LinkedIn returned 429 four times in a row; stopping LinkedIn for this run")
            time.sleep(30 * 2 ** (LI_STATE["strikes"] - 1))  # 30s, 60s, 120s


def linkedin_cards(params, max_results):
    """One LinkedIn guest search, paged. Yields (job id, title, company, location, date, company LinkedIn page) per card."""
    for start in range(0, max_results, 25):
        r = li_get(f"{LI_API}/seeMoreJobPostings/search", **params, start=start)
        if r.status_code != 200 or "base-card" not in r.text:
            return
        for card in r.text.split("<li>")[1:]:
            jid = re.search(r"jobPosting:(\d+)", card)
            title = re.search(r'base-search-card__title">\s*(.*?)\s*</h3>', card, re.S)
            sub = re.search(r'base-search-card__subtitle">(.{0,600}?)</h4>', card, re.S)  # company is usually a link, sometimes plain text
            link = re.search(r'href="(https://[a-z]{2,3}\.linkedin\.com/company/[^"?]+)', sub.group(1)) if sub else None
            name = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>|<!--.*?-->", " ", sub.group(1)))).strip() if sub else ""
            comp = re.search(r"\S.*\S|\S", name) if name and "<" not in name and len(name) <= 120 else None  # never an HTML fragment
            loc = re.search(r'job-search-card__location">\s*(.*?)\s*</span>', card, re.S)
            date = re.search(r'datetime="([\d-]+)"', card)
            if jid and title and comp:
                yield (jid.group(1), html.unescape(title.group(1)), comp.group(0),
                       loc.group(1) if loc else "India", date.group(1) if date else None, link.group(1) if link else "")


def linkedin(c):
    """LinkedIn's public guest job search (no sign-in). The role pass searches role keywords across
    India and per city (LinkedIn returns different sets per location). The sweep pass searches the
    company bank by name, several companies per query ("A" OR "B" ...), keeping only their cards.
    Descriptions are cached across runs, and companies we read directly are skipped.
    main() looks each company up in companies.json / tiers.json afterwards."""
    cfg = PROFILE["linkedin"]
    window = f"r{PROFILE['max_age_days'] * 86400}"
    mode = cfg["deep"] if DEEP else {}
    if c.get("sweep_companies") is None:
        searches = [({"keywords": q, "location": "India", "f_TPR": window, "f_E": "2,3,4"}, cfg["max_results_per_query"], None)
                    for q in cfg["queries"]]
        searches += [({"keywords": q, "location": loc, "f_TPR": window, "f_E": "2,3,4"}, mode["max_results_per_city"], None)
                     for loc in mode.get("cities", []) for q in mode["city_queries"]]
    else:  # one search per company: OR-batching lets the biggest poster crowd out the rest
        pages = cfg["company_sweep"]["deep_pages" if DEEP else "pages"]
        searches = [({"keywords": n, "location": "India", "f_TPR": window}, pages * 25, {norm(n)})
                    for n in c["sweep_companies"]]
    seen = LI_SEEN
    c["searched"] = []
    label = "company sweep" if c.get("sweep_companies") is not None else "role search"
    last_save = time.time()
    for n, (params, limit, only) in enumerate(searches, 1):
        if n % 20 == 0 or n == len(searches):  # the LinkedIn passes are the slow part, so show where they are
            print(f"  LinkedIn {label}: {n}/{len(searches)} searches, {len(seen)} postings so far", file=sys.stderr, flush=True)
        if n > 1 and c.get("checkpoint") and time.time() - last_save >= cfg.get("checkpoint_seconds", 120):
            # Save on a timer too: a company sweep can go many searches without a fitting posting,
            # and a crash, sleep or kill would otherwise lose every search since the last save.
            c["checkpoint"]()
            last_save = time.time()
        yield from linkedin_search(c, params, limit, only, seen)
        if only:  # mark a company searched only once its search has finished, so an interrupted one is redone
            c["searched"].extend(only)


def linkedin_search(c, params, limit, only, seen):
    """The postings from one LinkedIn guest search that pass the cheap filters, with their descriptions."""
    skip = c.get("skip_companies", set())
    for jid, title, comp, loc, date, company_page in linkedin_cards(params, limit):
        nc = norm(comp)
        if jid in seen or (only and not any(nc.startswith(o) or o.startswith(nc) for o in only)):
            continue
        seen.add(jid)
        if not title_ok(title) or is_excluded_company(comp) or nc in skip \
                or on_own_board(c["boards"]["titles"], comp, title=title):
            continue
        text = LI_DETAILS.get(jid)
        if text is None:
            d = li_get(f"{LI_API}/jobPosting/{jid}")
            i = d.text.find("show-more-less-html__markup") if d.ok else -1
            text = strip_html(d.text[i:i + 20000]) if i > 0 else ""
            if i > 0 or d.status_code in (404, 410):  # cache only a real answer: a failed or walled fetch is retried next run
                LI_DETAILS[jid] = text
        yield Job(comp, title, loc, f"https://www.linkedin.com/jobs/view/{jid}/", parse_ts(date),
                  text, remote="remote" in loc.lower(), meta={"source": "LinkedIn (aggregator)", "company_page": company_page})


FETCHERS = {f.__name__: f for f in (greenhouse, lever, ashby, smartrecruiters, workday, oracle, rippling, eightfold, recruitee, portal, amazon, microsoft, atlassian, google, linkedin)}


def title_key(title):
    return " ".join(re.findall(r"[a-z0-9]+", title.lower()))


def same_or_alias(n, k):
    """Normalised names of the same company: equal, or one a prefix of the other ('amazonwebservicesaws' / 'amazon').
    The shorter name must have 5+ characters, so 'cred' doesn't swallow 'credgenics'."""
    return n == k or (min(len(n), len(k)) >= 5 and (n.startswith(k) or k.startswith(n)))


def on_own_board(board_titles, *names, title):
    """True if the company's own board lists this title. Matches aliases by prefix, e.g.
    'Amazon Web Services (AWS)' or 'Walmart Global Tech India' against the 'Amazon' / 'Walmart' boards."""
    key = title_key(title)
    for n in {norm(x) for x in names}:
        for k, titles in board_titles.items():
            if key in titles and same_or_alias(n, k):
                return True
    return False


def board_titles_now(companies):
    """Titles each company currently lists on its own board, from the latest raw files."""
    return {norm(c["name"]): {title_key(j.title) for j in load_raw(c["name"])[0]}
            for c in companies if c["ats"] != "linkedin"}


def norm(name):
    return re.sub(r"\b(pvt|private|ltd|limited|inc|llc|technologies|technology|india|solutions|labs|software|the)\b|[^a-z0-9]", "",
                  name.lower())


TIERS = json.loads((ROOT / "tiers.json").read_text())


def words(name):
    return re.findall(r"[a-z0-9]+", name.lower())


EXCLUDED_NAMES = [w for w in (words(x) for x in PROFILE["exclude_companies"] + TIERS["services_and_staffing"]) if w]
STAFFING_WORDS = [w for w in (words(x) for x in TIERS.get("staffing_keywords", [])) if w]


def is_excluded_company(name):
    """Services/staffing firms and the user's own exclusions. A listed name must be the company name's
    leading words ('EY' matches 'EY GDS' but not 'Honeywell'; 'UST' not 'Northern Trust'); staffing
    keywords ('Recruitment', 'Staffing'...) match as whole words anywhere in the name."""
    w = words(name)
    if any(w[:len(x)] == x for x in EXCLUDED_NAMES):
        return True
    padded = f" {' '.join(w)} "
    return any(f" {' '.join(k)} " in padded for k in STAFFING_WORDS)


# ---------------------------------------------------------------- evaluation

EXP_RE = re.compile(
    r"(?<![\d.])(\d{1,2})(?:\.\d+)?\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})(?:\.\d+)?\s*\+?)?\s*(?:years?|yrs?)(?:\s+of)?(?=[^.\n]{0,80}(?:experience|exp\b|industry|software|engineering|development|professional|building))",
    re.I)


# "Years of Experience: Minimum 6-8 years", "Experience: 2+ yrs", "Experience required - 3 to 5 years".
# A bare dash is not a label: in bulleted JDs "...development experience\n- 2+ years of..." is the next bullet.
EXP_LABEL_RE = re.compile(
    r"(?:years?\s+of\s+)?(?:experience|\bexp\b\.?)(?:\s*(?:required|needed)\s*[:\-–]?|\s*:)\s*(?:minimum|min\.?|at\s*least)?\s*(\d{1,2})(?:\.\d+)?\s*(?:\+|plus)?\s*"
    r"(?:(?:-|–|to)\s*\d{1,2}(?:\.\d+)?\s*)?(?:years?|yrs?)", re.I)


# A JD's required-qualifications list: every item in it is required, so its largest figure is the minimum asked
# (Amazon "Basic qualifications": 3+ years SDE and 2+ years design = 3; Google "Minimum qualifications": 5, 3 and 1 = 5).
REQ_START = re.compile(r"\b(?:basic|minimum|required)\s+qualifications?\b", re.I)
REQ_END = re.compile(r"\b(?:preferred|desired|additional|bonus)\s+(?:qualifications?|skills?)\b|\bnice[- ]to[- ]have\b"
                     r"|\babout\s+(?:us|the\s+(?:team|company|role))\b|\bresponsibilities\b|\bwhat\s+you(?:'|’)?ll\s+do\b", re.I)
HIGHER_DEGREE = re.compile(r"master|\bm\.?\s?s\.?\b|m\.?\s?tech|ph\.?\s?d|\bmba\b", re.I)
BACHELOR = re.compile(r"bachelor|b\.?\s?tech|\bb\.?\s?e\.?\b|\bb\.?\s?s\.?\b", re.I)
OPTION = re.compile(r"\boption\s*\d+\s*[:\-–)]", re.I)


def _raw_figures(text):
    out = []
    for m in list(EXP_RE.finditer(text)) + list(EXP_LABEL_RE.finditer(text)):
        lo = int(m.group(1))
        if lo <= 15:
            out.append((m.start(), lo, text[max(0, m.start() - 20): m.end() + 40].replace("\n", " ").strip()))
    return sorted(out)


def _figures(text):
    """(position, years, snippet) for each years-of-experience figure, leaving out the Master's/PhD branch of a
    degree alternative: 'Bachelors 4+ years ... or Masters 2+ years' (the candidate holds a Bachelor's). A combined
    list ('Bachelors/Masters with 2-4 years', 'B.S., M.S., or PhD ... 3+ years') is not an alternative."""
    raw = _raw_figures(text)
    out = []
    for f in raw:
        w0 = max(0, f[0] - 80)
        pre = text[w0: f[0]]
        his = [x for x in HIGHER_DEGREE.finditer(pre) if re.search(r"\bor\s+(?:an?\s+)?$", pre[:x.start()], re.I)]
        bas = list(BACHELOR.finditer(pre))
        if his and bas and bas[-1].start() < his[-1].start():
            between = [g for g in raw if w0 + bas[-1].start() < g[0] < w0 + his[-1].start()]
            if between:  # the Bachelor's clause carries its own figure: this one belongs to the Master's branch
                continue
        out.append(f)
    return out or raw


def _path_kind(body):
    return "bachelor" if BACHELOR.search(body) else "higher" if HIGHER_DEGREE.search(body) else "none"


def min_experience(text):
    """Minimum years the JD asks a Bachelor's holder, plus the snippet it came from.
    In a required-qualifications section every item is required, so its largest figure counts; when the section
    lists alternative paths ('Option 1: … Option 2: …', or clauses joined by a capitalised 'OR'), the cheapest
    Bachelor's path counts, else the cheapest path without a degree; Master's/PhD-only paths are ignored
    (Walmart: Bachelor's + 2 years, or 4 years = 2; Visa: Bachelor's + 1 year, OR 3+ years = 1).
    Elsewhere: the smallest figure, so a role is never dropped for a figure it doesn't require."""
    found = _figures(text)
    if not found:
        return None, ""
    s = REQ_START.search(text)
    if s:
        e = REQ_END.search(text, s.end())
        end = e.start() if e else len(text)
        sec = [f for f in found if s.end() <= f[0] < end]
        if sec:
            cuts = sorted({m.start() for m in OPTION.finditer(text, s.end(), end)}
                          | {s.end() + m.start() for m in re.finditer(r"\bOR\b", text[s.end():end])})
            if cuts:
                bounds = [s.end()] + cuts + [end]
                paths, degree_alone = {"bachelor": [], "none": []}, False
                for a, b in zip(bounds, bounds[1:]):
                    part = [f for f in sec if a <= f[0] < b]
                    kind = _path_kind(text[a:b])
                    if part and kind in paths:
                        paths[kind].append(max(part, key=lambda f: f[1]))
                    degree_alone |= kind == "bachelor" and not part
                pick = paths["bachelor"] or ([] if degree_alone else paths["none"])
                if degree_alone and not paths["bachelor"]:  # 'Bachelor's degree, OR 3+ years': the degree alone qualifies
                    best = min(found, key=lambda f: f[1])
                    return best[1], best[2]
                if pick:
                    best = min(pick, key=lambda f: f[1])
                    return best[1], best[2]
            best = max(sec, key=lambda f: f[1])
            return best[1], best[2]
    best = min(found, key=lambda f: f[1])
    return best[1], best[2]


# The words after a figure say it is about experience overall ("3+ years of professional software development
# experience", "2-4 years of relevant experience"), not years with one tool or duty ("1+ year using AI tooling").
GENERAL_EXPERIENCE = re.compile(
    r"^\W*(?:of\s+)?(?:(?:non-internship|relevant|related|professional|industry|total|overall|full[- ]time|hands[- ]on|practical|work(?:ing)?|software|engineering|development|it)\W+){0,4}"
    r"experience\b(?!\s+(?:with an?\b|using|providing|leading|managing|deploying|designing|architecting|solving|collaborating))"
    r"(?:\s+(?:in|with|of|as an?|across)\s+(?:the\s+)?(?:software|it\b|engineering|programming|coding|application|full[- ]stack|back[- ]?end|web)|[\s.,;:)]*$|[.,;:)])"
    r"|^\W*(?:of\s+|in\s+|as an?\s+)?(?:(?:non-internship|professional|hands[- ]on|full[- ]stack|back[- ]?end)\s+)*(?:software|application|web|back[- ]?end|full[- ]stack)\s+(?:engineer\w*|develop\w+)", re.I)


def typical_experience(text):
    """The years the role is pitched at, plus the snippet: for ranking and display only, never to drop a role.
    min_experience() stays lenient outside a required-qualifications section (the smallest figure anywhere), so
    'Software Developer 4 … 1+ year using AI tooling' reads as 1. Here, when there is no such section, an
    'Experience: N years' label wins, else the smallest figure about experience overall ('3+ years of professional
    software development'); with none of those, the first figure in the JD, where the main requirement nearly always sits. Never below min_experience()."""
    gate = min_experience(text)
    found = _figures(text)
    s = REQ_START.search(text)
    if s:
        e = REQ_END.search(text, s.end())
        if any(s.end() <= f[0] < (e.start() if e else len(text)) for f in found):
            return gate  # a required-qualifications section was read: that answer is already the considered one

    def general(f):
        m = EXP_RE.match(text, f[0])
        return bool(m and GENERAL_EXPERIENCE.search(text[m.end(): m.end() + 90].split("\n")[0]))

    if not found:
        return gate
    # a header label ("Experience: 5-8 years") is the role's own statement and beats figures in the body
    pick = [f for f in found if EXP_LABEL_RE.match(text, f[0])] or [f for f in found if general(f)]
    best = min(pick, key=lambda f: (f[1], f[0])) if pick else found[0]
    return best[1], best[2]


# A rupee figure in a description counts as pay only next to salary wording, and never next to a benefit or a
# business number: "INR 10 Lakh medical insurance" (Brevo), "5 lakhs+ businesses" (PayU), "we fund up to INR 1L
# annually for your growth" (Vahan.ai) and "Mediclaim coverage of INR 500,000" (ABC Fitness) all dropped real roles.
PAY_CONTEXT = re.compile(r"salary|\bctc\b|compensation|\bpay\b|package|stipend|remuneration|\blpa\b|per annum|\bp\.?a\.?\b|per year|a year|annual", re.I)
NOT_PAY_CONTEXT = re.compile(r"insur|mediclaim|medical|health|\bcover|reimburs|allowance|budget|learning|upskill|growth|\bfund|bonus|referr|relocat"
                             r"|raised|revenue|turnover|valuation|customers|businesses|merchants|\busers\b|\bloans?\b|disburs|\baum\b|\bgmv\b|transactions"
                             r"|crore|students|learners|sellers|drivers|employees|members|partners|downloads|volume", re.I)


def posted_pay_lpa(s, free_text=False):
    """Lowest INR figure in a posted range, as LPA. None if no INR amount.
    free_text=True is for a whole job description rather than a pay field: only figures in a pay context count."""
    if not s or not re.search(r"₹|INR|LPA|lakh", s, re.I):
        return None
    found = []  # (LPA, start, end)

    def add(value, m):
        after = s[m.end(): m.end() + 18]
        if re.match(r"\s*(?:lakhs?\s*)?(?:crores?|cr\b)|\s*\+\s*[a-z]", after, re.I):
            return  # "₹3 lakh crore" is a business volume; "5 lakhs+ businesses" is a count
        if re.match(r"\s*(?:per month|a month|monthly|/\s*month|p\.?\s?m\b)", after, re.I):
            value *= 12  # "INR 2,00,000 per month"
        found.append((value, m.start(), m.end()))
    for m in re.finditer(r"(?:₹|INR)\s*([\d,.]+)\s*([KkLM]|lakhs?|lpa)?", s):
        try:
            n = float(m.group(1).replace(",", "").rstrip("."))
        except ValueError:
            continue
        unit = (m.group(2) or "").lower()
        n *= {"k": 1e3, "m": 1e6, "l": 1e5, "lakh": 1e5, "lakhs": 1e5, "lpa": 1e5}.get(unit, 1)
        add(n / 1e5, m)
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:LPA|lakhs?)", s, re.I):
        add(float(m.group(1)), m)
    if free_text:  # benefit wording counts before the figure or right after it: "₹28 LPA + joining bonus" is still pay
        found = [f for f in found if PAY_CONTEXT.search(s[max(0, f[1] - 60): f[2] + 30])
                 and not NOT_PAY_CONTEXT.search(s[max(0, f[1] - 50): f[2] + 14])]
    vals = [v for v, _, _ in found if 1 <= v <= 500]
    return min(vals) if vals else None


WHOLE_LADDER = re.compile(r"overall|all[- ]levels|no level split|(?<!associate )(?<!senior )(?<!junior )\b(?:SW?E|software engineer)\s+(?:overall\s+)?(?:median|tc range)", re.I)


def note_pay_lpa(note):
    """Entry-level pay (LPA) in a company's pay note: the lowest level figure at or above the bar, or None.
    'Levels.fyi India L3 44.8, L4 71.8 LPA median TC' -> 44.8; 'L1 18.6, L2 32.3 LPA' -> 32.3 (L1 is below the bar).
    A median across all levels overstates entry pay: it is used only when the note has no level figure, at 60%
    (a rough judgement, floored at the bar). Senior-level figures and 'above 20 LPA' style remarks are not pay figures."""
    levels, medians = [], []
    for seg in re.split(r"[;(]", note):
        cut = [m.end() for m in re.finditer(r"LPA", seg)]
        if not cut:
            continue
        figs = []
        for m in re.finditer(r"(?<![\w.,\-–])(₹\s*)?(\d{1,3}(?:\.\d+)?)(?![\w.])(\s*LPA)?", seg[:cut[-1]]):
            if not (m.group(1) or m.group(3) or "." in m.group(2)):
                continue  # a bare whole number is a level or a count ('Grade 5', '602'), not pay
            clause = seg[seg.rfind(",", 0, m.start()) + 1: m.start()]
            if re.search(r"(?:above|over|below|under|at least|>=?|≥|<=?)\s*(?:₹\s*)?$", clause, re.I) or re.search(r"\b(?:senior|sr|staff|lead|principal)\b", clause, re.I):
                continue
            figs.append((float(m.group(2)), clause))
        for v, clause in figs:
            if not PROFILE["min_pay_lpa"] <= v <= 300:
                continue
            if WHOLE_LADDER.search(clause) or (len(figs) == 1 and WHOLE_LADDER.search(seg)):
                medians.append(max(v * 0.6, PROFILE["min_pay_lpa"]))
            else:
                levels.append(v)
    vals = levels or medians
    return round(min(vals), 1) if vals else None


def pay_fraction(conf, lpa):
    """Share of the pay points (0-1). By amount when there is one: the bar earns half, 30 LPA above the bar earns all.
    Posted pay is fixed and certain, so it gets 0.1 more than the same figure from salary data (total comp).
    Salary data with no usable figure 0.5, as at the bar; a tier judgement 0.45, below any evidenced figure; unverified 0."""
    if conf == "Unverified":
        return 0.0
    if conf == "Likely":
        return 0.45
    if lpa is None:
        return 0.5  # same as a figure at the bar: an unreadable note must not outrank a known one
    f = 0.5 + 0.5 * min(1.0, max(0.0, (lpa - PROFILE["min_pay_lpa"]) / 30))
    return min(1.0, f + 0.1) if conf == "Posted" else f


def location_mode(job, company):
    loc = job.location.lower()
    text = job.text.lower()
    mode = "remote" if job.remote or "remote" in loc else "hybrid" if "hybrid" in text or "hybrid" in loc else "on-site/hybrid (check JD)"
    if any(k in loc for k in HOME):
        return True, f"Bengaluru, {mode}"
    if not in_india(job.location):
        return False, "outside India"
    if mode == "remote":
        return True, "Remote (India)"
    if company["quality"] >= PROFILE["location"]["other_city_min_quality"]:
        return True, f"{job.location.split('/')[0].strip()} ({mode})"
    return False, "other Indian city, not remote"


def stack_score(text):
    t = text.lower()
    hits = [(label, w) for label, pat, w in PROFILE["stack"] if re.search(pat, t)]
    score = sum(w for _, w in hits)
    gaps = [g for g, pat in PROFILE["gaps"].items() if re.search(pat, t)]
    # A JD built around a language I don't use gets capped even if infra words match.
    if any(g in gaps for g in ("Go", "C++", "Rust", "Scala", "C#/.NET", "Kotlin")) and not re.search(r"\bjava\b", t):
        score = min(score, 20)
    return min(score, 35), [label for label, _ in hits], gaps


# Level 3/4 titles (SDE III, Software Developer 4): never a sweet spot, and a stretch when the JD states no years.
STRETCH_TITLE = re.compile(PROFILE["title"].get("exclude_level", r"(?!)") + r"|(?:sde|engineer|developer)[- ]?(?:3|4|iii|iv)\b")
LEVEL_2_TITLE = re.compile(r"\b(?:sde|engineer|developer)[- ]?(?:1|2|i|ii)\b")  # "SDE 2 / SDE 3" is also an SDE 2 opening


def stretch_title(title):
    t = re.sub(r"\s+", " ", title.lower())
    return bool(STRETCH_TITLE.search(t)) and not LEVEL_2_TITLE.search(t)


def level_score(title, years):
    """0-20. The user has ~1.5 years (29 Nov 2026: "i can also apply to 2 yrs jobs but 3 is a stretch"): a role asking
    1 year ('1+', '1-2', '1-3') fits best, 2 years nearly as well, 3 is a stretch; more than 3 (kept only because a
    smaller figure passed the gate) scores 0. Stated years decide; a level-3/4 title only matters when none are stated."""
    t = re.sub(r"\s+", " ", title.lower())
    if years is None:
        score = 17 if re.search(r"\b(i|1|associate|junior)\b", t) else 14 if re.search(r"\b(ii|2)\b", t) else 12
        return min(score, 9) if stretch_title(title) else score
    return {0: 16, 1: 20, 2: 17, 3: 9}.get(years, 0)


def exp_band(years):
    return "not stated" if years is None else "0–1 yrs" if years <= 1 else f"{years} yrs"


def fresh_score(posted):
    if posted is None:
        return 3 + 3
    age = (NOW - posted).days
    base = 7 if age <= 7 else 6 if age <= 14 else 5 if age <= 21 else 2
    return base + 3  # +3 for a company careers/ATS link; main() takes it back for aggregator links


# Points per part of the 0-100 score (profile.json "score_weights"). Pay and level come first: they decide whether a
# role is worth applying to at all. Stack weighs less than company quality, because a stack can be learned. Pay is
# scored by amount (pay_fraction): the bar earns half the pay points and 50 LPA all of them, a wider range than stack.
WEIGHTS = {"pay": 35, "level": 30, "company": 15, "stack": 10, "fresh": 10} | PROFILE.get("score_weights", {})
RAW_MAX = {"stack": 35, "level": 20, "company": 15, "fresh": 10}  # the scales stack_score, level_score etc. return


def score_parts(stack, level, pay_frac, quality, fresh):
    """Each raw part scaled to its weight (pay_frac is already 0-1: see pay_fraction)."""
    raw = {"pay": pay_frac, "level": level / RAW_MAX["level"], "company": quality / RAW_MAX["company"],
           "stack": stack / RAW_MAX["stack"], "fresh": fresh / RAW_MAX["fresh"]}
    return {k: WEIGHTS[k] * raw[k] for k in ("pay", "level", "company", "stack", "fresh")}


def evaluate(job, company, max_age):
    if "<" in job.company or len(job.company) > 120:
        return None, "malformed company name (parser)"
    family = title_family(job.title)
    if family is None:
        return None, "title/level"
    says_developer = bool(re.search(r"\bdevelopers?\b|\bprogrammers?\b", job.title.lower()))
    # an unread description (detail call failed) is no evidence either way: development titles (core, ai, "developer") keep the
    # benefit of the doubt; a generic title waits for a run that reads its description (an engineering title alone is not enough)
    lenient = (family == "core" or says_developer
               or (family == "ai" and (job.meta.get("detail") == "unread" or len((job.text or "").strip()) < 400)))
    # core titles (MTS, Programmer Analyst) carry their own evidence: a boilerplate JD with no tech words keeps them (Citi);
    # a generic title that merely says 'developer' gets that benefit only when the JD is too short to tell (truncated)
    if needs_software_jd(job.title, family) and not software_jd(job.text, strict=not lenient, allow_empty="always" if family == "core" else lenient):
        return None, f"title doesn't say software ({family}) and the JD doesn't show software work"
    track = off_profile_track(job.title, job.text, family, job.company)
    if track:
        return None, f"{track.replace('_', ' ')} role (outside the profile's development track)"
    ok, mode = location_mode(job, company)
    if not ok:
        return None, mode
    if re.search(PROFILE["exclude_text"], job.text, re.I) or re.search(r"intern|contract|temporary", (job.meta.get("commitment") or "") + (job.meta.get("employmentType") or ""), re.I):
        return None, "contract/intern/temporary"
    years, snippet = min_experience(job.text)
    asked, snippet = typical_experience(job.text)  # for ranking and display; `years` alone decides keep/drop
    m = re.search(r"(\d{1,2})\s*(?:\+|-|–|to)\s*(?:\d{1,2}\s*)?(?:years?|yrs?)|(\d{1,2})\s*(?:-|–|to)\s*\d{1,2}\s*y\b", job.title, re.I)
    if m:  # "4 to 8 years" (or the range "3-6 Y") in the title beats boilerplate in the body
        years = asked = int(m.group(1) or m.group(2))
        snippet = job.title
    if years is not None and years > PROFILE["max_min_years"]:
        return None, f"{years}+ yrs asked"
    if re.search(PROFILE["title"].get("exclude_level", r"(?!)"), re.sub(r"\s+", " ", job.title.lower())) and years is None:
        return None, "title level (III / 3) with no years stated"  # Google's 'Software Engineer III' asking 1-2 yrs stays
    if company.get("below_title") and re.search(company["below_title"], job.title, re.I):
        return None, f"pay below bar at this level ({company['pay_note']})"
    if company["pay"] == "below":
        return None, f"pay below bar ({company['pay_note']})"
    pay_lpa = posted_pay_lpa(job.pay_posted) if job.pay_posted else posted_pay_lpa(job.text, free_text=True)
    if pay_lpa is not None and pay_lpa < PROFILE["min_pay_lpa"]:
        return None, f"posted pay {pay_lpa:.0f} LPA below bar"
    if pay_lpa is not None:
        pay_conf, pay_txt = "Posted", f"≥{pay_lpa:.0f} (Posted: {job.pay_posted[:60] or 'JD'})"
    elif company["pay"] == "likely" and "levels.fyi" in company["pay_note"].lower():
        pay_conf, pay_txt = "Strong evidence", f"Strong — {company['pay_note']} (total comp, not fixed CTC)"
        pay_lpa = note_pay_lpa(company["pay_note"])
    elif company["pay"] == "likely":
        pay_conf, pay_txt = "Likely", f"Likely ≥20 — {company['pay_note']} (tier judgement, no direct data)"
    else:  # no evidence either way: goes to the leads file, not the shortlist
        pay_conf, pay_txt = "Unverified", f"Unverified — {company['pay_note']}"
    pay_frac = pay_fraction(pay_conf, pay_lpa)
    stale = job.posted is not None and (NOW - job.posted).days > max_age
    s_stack, hits, gaps = stack_score(job.text)
    parts = score_parts(s_stack, level_score(job.title, asked), pay_frac, company["quality"], fresh_score(job.posted))
    score = round(sum(parts.values()))
    return {
        "score": score,
        "company": job.company,
        "type": company["type"] + (f"; {company['funding']}" if company.get("funding") else ""),
        "title": job.title.strip(),
        "role_family": family,  # core = explicit development titles; generic / ai = no role word, JD-checked
        "location": mode,
        "exp_asked": f"{asked}+ yrs" if asked is not None else "not stated",
        "exp_band": exp_band(asked),
        # Sweet spot: asks at most 1 year as its minimum ("1+", "1-2", "1-3"; campus hiring is already excluded), the title
        # is not a level-3/4 one, and pay is evidenced, not guessed. "2+ years" is reachable at ~1.5 years but not the best fit.
        "sweet_spot": "yes" if asked is not None and asked <= 1 and not stretch_title(job.title)
                      and pay_conf in ("Posted", "Strong evidence") else "",
        "exp_snippet": snippet,
        "pay": pay_txt,
        "pay_lpa": pay_lpa if pay_lpa is not None and pay_conf != "Likely" else "",  # posted minimum, or entry-level estimate from salary data
        "source": job.meta.get("source", "company careers/ATS"),
        "pay_conf": pay_conf,
        "stack": ", ".join(hits[:8]),
        "gaps": ", ".join(gaps) or "none obvious",
        "url": job.url,
        "posted": job.posted.date().isoformat() if job.posted else "unknown",
        "listed_open": job.meta.get("liveness", "yes (listed in the latest read)")
                       + ("; description not read (detail call failed)" if job.meta.get("detail") == "unread" else ""),
        "older_than_window": "yes" if stale else "",
        "breakdown": ", ".join(f"{k} {v:.0f}/{WEIGHTS[k]}" for k, v in parts.items()),
    }, ""


# ---------------------------------------------------------------- main

RAW = OUT / "raw"  # one file per source, so a slow or failed source never blocks or empties the others
EVAL_LOCK = threading.Lock()


def raw_path(name):
    return RAW / (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".json")


def load_raw(name):
    p = raw_path(name)
    if not p.exists():
        return [], None
    d = json.loads(p.read_text())
    return [Job(**j | {"posted": parse_ts(j["posted"])}) for j in d["jobs"]], d


def save_raw(name, jobs, note="", **extra):
    """extra: bookkeeping kept with the source (last_ok, fresh_count, suspect_since; see crawl())."""
    RAW.mkdir(parents=True, exist_ok=True)
    write_atomic(raw_path(name), json.dumps({"source": name, "fetched_at": NOW.isoformat(timespec="seconds"), "note": note,
                                          **{k: v for k, v in extra.items() if v is not None},
                                          "jobs": [asdict(j) | {"posted": j.posted.isoformat() if j.posted else None} for j in jobs]}))


def fill_unread(fresh, old):
    """A posting whose detail call failed this time (meta detail=unread): its last full read beats the list-data stub.
    Matched by URL, else by the URL's last segment (Workday's externalUrl can be on another host than the stub's URL),
    else by a leading numeric id in that segment (a SmartRecruiters stub vs its postingUrl with the title slug)."""
    by_url = {j.url: j for j in old if j.text}
    tails = collections.Counter(j.url.rstrip("/").rsplit("/", 1)[-1] for j in old)
    by_tail = {j.url.rstrip("/").rsplit("/", 1)[-1]: j for j in old if j.text}
    def lead_id(u):  # SmartRecruiters' "<id>-<title-slug>": the id alone identifies the posting
        m = re.match(r"\d{6,}", u.rstrip("/").rsplit("/", 1)[-1])
        return m.group(0) if m else None
    ids = collections.Counter(lead_id(j.url) for j in old)
    by_id = {lead_id(j.url): j for j in old if j.text and lead_id(j.url)}

    def prev(j):
        t = j.url.rstrip("/").rsplit("/", 1)[-1]
        i = lead_id(j.url)
        return (by_url.get(j.url) or (by_tail.get(t) if tails[t] == 1 else None)
                or (by_id.get(i) if i and ids[i] == 1 else None))
    def restore(j):  # the earlier read may have been carried: drop its stale liveness label, this read listed it
        p = prev(j)
        return dataclasses.replace(p, meta={k: v for k, v in p.meta.items() if k != "liveness"}) if p else j
    return [restore(j) if j.meta.get("detail") == "unread" else j for j in fresh]


def with_previous(name, fresh, liveness=None):
    """Fresh jobs topped up with the source's previous jobs that weren't seen again (yet).
    liveness: a label for the carried postings, shown in the shortlist's listed_open column."""
    old, _ = load_raw(name)
    fresh = fill_unread(fresh, old)
    have = {j.url for j in fresh}
    carried = [j for j in old if j.url not in have]
    if liveness:
        for j in carried:
            j.meta = j.meta | {"liveness": liveness}
    return fresh + carried


# A board's own listing is authoritative: a posting missing from a clean read has closed. Two exceptions guard
# against losing open roles to a bad read: a failed read carries the last good postings (for up to BOARD_CARRY_DAYS),
# and a read that suddenly returns almost nothing without an error (a changed API, an empty page served to scripts)
# is treated as failed until the drop has lasted COLLAPSE_CONFIRM_DAYS, then accepted as real.
BOARD_CARRY_DAYS = 21
COLLAPSE_MIN_PREVIOUS, COLLAPSE_RATIO, COLLAPSE_CONFIRM_DAYS = 10, 0.2, 7  # also: a board of 3+ going to 0


def days_ago(n):
    """n days before the run's date (TODAY, which JOB_SEARCH_DATE can pin), as YYYY-MM-DD."""
    return (datetime.strptime(TODAY, "%Y-%m-%d") - timedelta(days=n)).strftime("%Y-%m-%d")


def save_board(name, jobs, err, unread=""):
    """Save a company board's read (see BOARD_CARRY_DAYS above). Returns a short note for the log.
    unread: the listing was complete but some descriptions failed; a good read, noted, nothing carried."""
    prev, meta = load_raw(name)
    meta = meta or {}
    jobs = fill_unread(jobs, prev)
    last_ok = meta.get("last_ok") or (meta["fetched_at"][:10] if meta else None)  # older files: the last fetch
    good_count = meta.get("fresh_count", len(prev))  # the last clean read's size, not counting carried postings
    if err:
        if last_ok and last_ok >= days_ago(BOARD_CARRY_DAYS):
            merged = with_previous(name, jobs, f"carried from the last good read ({last_ok}); this read failed")
            note = f"{err} — {len(jobs)} fresh + {len(merged) - len(jobs)} carried from the last good read ({last_ok})"
        else:
            merged, note = jobs, f"{err} — last good read {last_ok or 'never'} is over {BOARD_CARRY_DAYS} days old, nothing carried"
        save_raw(name, merged, note, last_ok=last_ok, fresh_count=good_count, suspect_since=meta.get("suspect_since"))
        return note
    collapsed = (good_count >= COLLAPSE_MIN_PREVIOUS and len(jobs) < COLLAPSE_RATIO * good_count) or (good_count >= 3 and not jobs)
    if collapsed:
        since = meta.get("suspect_since") or TODAY
        if since > days_ago(COLLAPSE_CONFIRM_DAYS) and (last_ok or TODAY) >= days_ago(BOARD_CARRY_DAYS):
            merged = with_previous(name, jobs, f"carried: this read returned {len(jobs)} of {good_count} postings")
            note = (f"suspect read: {len(jobs)} postings vs {good_count} on {last_ok}; kept the previous postings "
                    f"(accepted as real if it lasts {COLLAPSE_CONFIRM_DAYS} days, since {since})")
            save_raw(name, merged, note, last_ok=last_ok, fresh_count=good_count, suspect_since=since)
            return note
    save_raw(name, jobs, unread, last_ok=TODAY, fresh_count=len(jobs))
    return unread


# Readers whose boards share one front end, so parallel boards add up to one client: every *.myworkdayjobs.com tenant sits
# behind the same Cloudflare edge, and 16 boards x 6 detail calls at once drew 429s and challenges (20 Nov 2026).
SHARED_HOST_SLOTS = {"workday": threading.Semaphore(3)}


def crawl(company, ctx):
    """Fetch one source and save its raw file. LinkedIn sources checkpoint every few dozen postings:
    the raw file (fresh + not-yet-refreshed previous jobs) is saved and the shortlist and dashboard
    are rebuilt, so results appear while LinkedIn is still running."""
    started = time.time()
    jobs, err, unread = [], None, ""
    is_li = company["ats"] == "linkedin"
    if is_li:  # lets the LinkedIn fetcher save progress on a timer, between searches
        company["checkpoint"] = lambda: checkpoint(company, jobs, ctx)
    try:
        with SHARED_HOST_SLOTS.get(company["ats"], contextlib.nullcontext()):
            for job in FETCHERS[company["ats"]](company):
                jobs.append(job)
                if is_li and len(jobs) % PROFILE["linkedin"]["checkpoint_every"] == 0:
                    checkpoint(company, jobs, ctx)
    except DetailsUnread as e:  # complete listing, some descriptions unread: not a failed read
        unread = f"{type(e).__name__}: {str(e)[:120]}"
    except Exception as e:  # one broken board should not kill the run; keep what it fetched before failing
        err = f"{type(e).__name__}: {str(e)[:120]}"
    board_note = ""
    if is_li:
        kept, st = keep_open_earlier(company["name"], jobs, ctx["max_age"])
        note = (f"{len(jobs)} fresh + {len(kept)} earlier kept ({st['unchecked']} past the window awaiting a check); "
                f"{st['closed']} closed, {st['aged_out']} aged out unchecked")
        save_raw(company["name"], jobs + kept, f"{err} — {note}" if err else "", liveness=st)
        print(f"  {company['name']}: {note}", file=sys.stderr, flush=True)
    else:
        board_note = save_board(company["name"], jobs, err, unread)
    if is_li:
        checkpoint(company, None, ctx)
    print(f"{company['name']:<22} {len(jobs):>4} fetched  {time.time() - started:5.1f}s"
          f"{'  ERROR ' + err if err else ''}{'  ' + board_note if board_note and not err else ''}",
          file=sys.stderr, flush=True)
    return company["name"], err


LIVENESS_FILE = OUT / "linkedin-liveness.json"
LIVENESS_LOCK = threading.Lock()  # both LinkedIn passes update the same state file


def li_job_id(url):
    m = re.search(r"/view/(\d+)", url)
    return m.group(1) if m else url


def li_status(job_id):
    """'open' or 'closed' from LinkedIn's public job page (removed postings return 404; closed ones say
    'No longer accepting applications'). None if LinkedIn rate-limits (stop checking), "error" if this one
    posting's page failed (skip it, keep checking the rest)."""
    try:
        r = li_get(f"{LI_API}/jobPosting/{job_id}")
    except RateLimited:
        return None
    except requests.RequestException:
        return "error"
    if r.status_code in (404, 410) or (r.ok and "no longer accepting applications" in r.text.lower()):
        return "closed"
    return "open" if r.ok else "error"


def keep_open_earlier(name, fresh, max_age):
    """Earlier LinkedIn postings that this run didn't see again: keep the ones still open, drop the closed.
    The company sweep rotates and searches only cover the last max_age days, so not seeing a posting
    doesn't mean it closed. Each run checks a budget of them on LinkedIn, the ones about to age out first.
    Unchecked postings are kept while younger than max_age, and past it until a check answers (up to
    linkedin.unchecked_max_age_days); confirmed-open ones stay at any age, confirmed-closed ones go.
    Returns (kept postings, counts for the log and the changes report)."""
    seen = {j.url for j in fresh}
    earlier = [j for j in load_raw(name)[0] if j.url not in seen]
    with LIVENESS_LOCK:
        state = json.loads(LIVENESS_FILE.read_text()) if LIVENESS_FILE.exists() else {}
    cutoff = NOW - timedelta(days=max_age)
    recheck_after = (NOW - timedelta(days=PROFILE["linkedin"]["liveness_recheck_days"])).strftime("%Y-%m-%d")
    last = lambda j: state.get(li_job_id(j.url), {}).get("checked", "")  # noqa: E731
    due = sorted((j for j in earlier if last(j) < recheck_after),
                 key=lambda j: (bool(j.posted and j.posted >= cutoff), last(j)))  # about to age out first
    updates = {}
    for j in due[:PROFILE["linkedin"]["liveness_checks_per_run"]]:
        status = li_status(li_job_id(j.url))
        if status is None:
            break  # rate-limited: stop; the rest keep their previous state
        if status == "error":
            continue  # this posting's page failed; don't let one stuck posting block every later check
        updates[li_job_id(j.url)] = {"status": status, "checked": TODAY}
    with LIVENESS_LOCK:  # merge only our changes: the other pass may have saved in the meantime
        current = json.loads(LIVENESS_FILE.read_text()) if LIVENESS_FILE.exists() else {}
        current.update(updates)
        write_atomic(LIVENESS_FILE, json.dumps(current))
    state.update(updates)
    # Past the window and not checked yet (the check budget ran out, or LinkedIn rate-limited us): keep it until a
    # check says closed rather than dropping a possibly open role unseen; it is first in line for the next run's checks.
    # Only postings far past the window that were never confirmed open age out.
    hard_cutoff = NOW - timedelta(days=PROFILE["linkedin"].get("unchecked_max_age_days", 90))
    stale_open = days_ago(PROFILE["linkedin"].get("unchecked_max_age_days", 90))  # an "open" answer this old needs a fresh one
    kept, st = [], {"closed": 0, "unchecked": 0, "aged_out": 0, "checked_now": len(updates)}
    for j in earlier:
        s = state.get(li_job_id(j.url), {})
        if s.get("status") == "closed":
            st["closed"] += 1
            continue
        if s.get("status") == "open" and (s["checked"] >= stale_open or (j.posted and j.posted >= hard_cutoff)):
            label = f"open on LinkedIn (checked {s['checked']})"
        elif j.posted and j.posted >= cutoff:
            label = "seen in an earlier LinkedIn search; not rechecked yet"
        elif j.posted and j.posted >= hard_cutoff:
            label = "past the search window; open/closed not checked yet"
            st["unchecked"] += 1
        else:
            st["aged_out"] += 1
            continue
        j.meta = j.meta | {"liveness": label}
        kept.append(j)
    return kept, st


def checkpoint(company, jobs, ctx):
    with EVAL_LOCK:
        if jobs is not None:
            save_raw(company["name"], with_previous(company["name"], jobs), "in progress")
        write_atomic(LI_DETAILS_FILE, json.dumps(dict(LI_DETAILS)))  # copy: the other LinkedIn pass keeps adding
        state = ctx["sweep_state"]
        state.update({norm(n): TODAY for n in company.get("searched", [])})
        write_atomic(OUT / "sweep-state.json", json.dumps(state, indent=0))
        evaluate_all(ctx, quiet=jobs is not None)


def write_bank(companies, activity, direct, sweep):
    """The company bank: every company we track, whether or not it is hiring today, with run history,
    so quiet companies stay on the watchlist and a company that starts hiring again stands out."""
    stamp = TODAY
    hist_file = OUT / "bank-history.json"
    hist = json.loads(hist_file.read_text()) if hist_file.exists() else {}
    swept = {norm(n) for n in sweep}
    tracked = {norm(c["name"]): c for c in TIERS["known"]}
    tracked.update({norm(c["name"]): c for c in companies if c["ats"] != "linkedin"})
    for name, act in activity.items():  # companies discovered this run (not yet in tiers.json)
        if norm(name) not in tracked and act["leads"]:
            tracked[norm(name)] = {"name": name, "type": "Discovered via LinkedIn — add to tiers.json", "quality": 0,
                                   "pay": "unclear", "pay_note": "not yet checked"}
    rows = []
    for key, c in tracked.items():
        act = activity.get(c["name"], {"seen": 0, "fitting": 0, "leads": 0})
        h = hist.setdefault(key, {"name": c["name"], "runs": {}})
        h["runs"][stamp] = [act["seen"], act["fitting"]]
        fit_dates = sorted(d for d, (_, f) in h["runs"].items() if f)
        before = [d for d in fit_dates if d < stamp]
        status = ("hiring now (new since last run)" if act["fitting"] and not before and len(h["runs"]) > 1 else
                  "hiring now" if act["fitting"] else
                  "pay unverified — check levels.fyi" if act["leads"] else
                  "quiet — keep watching" if c.get("pay") != "below" else "pay below bar")
        rows.append({"company": c["name"], "type": c.get("type", ""), "pay": c.get("pay", ""), "pay_note": c.get("pay_note", ""),
                     "covered_by": ("own job board + LinkedIn company sweep" if key in direct and key in swept else "own job board" if key in direct
                                      else "LinkedIn company sweep" if key in swept else "LinkedIn generic search only"),
                     "eng_postings_seen_today": act["seen"], "fitting_today": act["fitting"], "leads_today": act["leads"],
                     "last_date_with_fitting_role": fit_dates[-1] if fit_dates else "never (so far)", "status": status})
    write_atomic(hist_file, json.dumps(hist, indent=0))
    rows.sort(key=lambda r: (-r["fitting_today"], -r["leads_today"], r["company"].lower()))
    write_atomic(OUT / f"company-bank-{stamp}.csv", csv_text(list(rows[0].keys()), rows))


def board_returns_postings(name):
    """The board's last read was clean and kept at least one posting (raw files hold only India, title-matching ones)."""
    jobs, meta = load_raw(name)
    note = (meta or {}).get("note", "")
    return bool(jobs) and (not note or note.startswith("DetailsUnread"))  # some descriptions unread is still a good read


def build_context(args):
    companies = json.loads((ROOT / "companies.json").read_text())["companies"]
    excluded = [x.lower() for x in PROFILE["exclude_companies"]]
    companies = [c for c in companies if c["name"].lower() not in excluded]

    # Pay evidence gathered into tiers.json also applies to companies crawled from their own boards.
    evidence = {norm(c["name"]): c for c in TIERS["known"]}  # the bank is the record of pay research
    for c in companies:
        e = evidence.get(norm(c["name"]))
        if e:
            c.update({k: e[k] for k in ("pay", "pay_note", "below_title") if k in e})
    direct = {norm(c["name"]) for c in companies if c["ats"] != "linkedin"}
    # A board that is failing or reads no postings at all may be a broken read (a changed API, a 403), not an empty
    # board, so its company stays in the LinkedIn sweep pool; only boards that actually return postings replace it.
    readable = {norm(c["name"]) for c in companies if c["ats"] != "linkedin" and board_returns_postings(c["name"])}
    sweep = sorted({c["name"] for c in TIERS["known"]
                    if not any(same_or_alias(norm(c["name"]), d) for d in readable) and c.get("pay") in ("likely", "unclear")
                    and (c.get("pay") == "likely" or c.get("linkedin_every_run")
                         or c.get("quality", 0) >= PROFILE["linkedin"]["company_sweep"]["min_quality"])},
                   key=norm)
    sweep = list({norm(n): n for n in sweep}.values())  # one search per company, not per alias
    # Rotating sweep: LinkedIn rate-limits unsigned clients, so each run searches a budget of companies.
    # Companies active last run come first, then never-searched ones, then the least recently searched,
    # higher quality first within each group, so the whole bank is covered every couple of runs.
    state_file = OUT / "sweep-state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    hist_file = OUT / "bank-history.json"
    hist = json.loads(hist_file.read_text()) if hist_file.exists() else {}
    def active(n):
        runs = hist.get(norm(n), {}).get("runs", {})
        return bool(runs) and runs[max(runs)][1] > 0
    quality = {norm(c["name"]): c.get("quality", 0) for c in TIERS["known"]}
    # Light runs: companies active last run, then top-tier ones (quality >= 13: the big employers with no
    # readable job board), each group least-recently-searched first; deep runs rotate through the whole bank.
    tier = PROFILE["linkedin"]["company_sweep"]["top_tier_quality"]
    # Companies already searched today go last, so re-running after an interrupted run resumes where it stopped.
    # a board that read cleanly but has no India role now is probably right: LinkedIn-only companies come before it
    clean_empty = {norm(c["name"]) for c in companies if c["ats"] != "linkedin" and not load_raw(c["name"])[0]
                   and not (load_raw(c["name"])[1] or {}).get("note")}
    sweep.sort(key=lambda n: (state.get(norm(n)) == TODAY, norm(n) in clean_empty, not active(n), not DEEP and quality.get(norm(n), 0) < tier,
                              norm(n) in state, state.get(norm(n), ""), -quality.get(norm(n), 0)))
    # Companies whose own board no script can read (bot walls, robots.txt, sign-in, token-gated search) are searched
    # every run, on top of the rotating budget: LinkedIn is the only way the pipeline reads them (tiers.json "linkedin_every_run").
    # They are sweep candidates whatever their quality; one that gains a direct source or turns out to pay below the bar drops out.
    every = {norm(c["name"]) for c in TIERS["known"] if c.get("linkedin_every_run")}
    budget = PROFILE["linkedin"]["company_sweep"]["deep_companies_per_run" if DEEP else "companies_per_run"]
    sweep = [n for n in sweep if norm(n) in every] + [n for n in sweep if norm(n) not in every][:budget]
    below = {norm(c["name"]) for c in TIERS["known"] if c.get("pay") == "below"}
    # Titles each company lists on its own board: a LinkedIn posting is a duplicate only if its title is
    # there too (some companies post roles on LinkedIn that their board doesn't show).
    # Shared holder: evaluation swaps in a fresh table with one assignment while the LinkedIn passes read
    # it from other threads, so readers always see a complete table.
    boards = {"titles": board_titles_now(companies)}
    for c in companies:
        if c["ats"] == "linkedin":
            c["skip_companies"] = below  # their LinkedIn postings would be dropped anyway
            c["boards"] = boards
            if c.get("mode") == "sweep":
                c["sweep_companies"] = sweep
    lookup = {norm(c["name"]): c for c in TIERS["known"]}
    lookup.update({norm(c["name"]): c for c in companies})
    return {"companies": companies, "direct": direct, "boards": boards, "sweep": sweep, "lookup": lookup, "sweep_state": state,
            "max_age": args.max_age}


def evaluate_all(ctx, quiet=False):
    """Score every source's latest raw file and write the shortlist, leads, rejected, company bank,
    report table and dashboard. Fast: no network, so it can run after every LinkedIn checkpoint.
    Holds the cross-process output lock, so an overlapping crawl waits instead of interleaving writes."""
    with output_lock():
        _evaluate_all(ctx, quiet)


def _evaluate_all(ctx, quiet=False):
    companies, lookup, direct = ctx["companies"], ctx["lookup"], ctx["direct"]

    def resolve(name):
        n = norm(name)
        if n in lookup:
            return lookup[n]
        hit = next((v for k, v in lookup.items() if same_or_alias(n, k)), None)
        return hit or {"name": name, "type": "Unknown — check stage/funding", "quality": 8, "pay": "unclear",
                       "pay_note": "company not in tiers.json"}

    ctx["boards"]["titles"] = titles = board_titles_now(companies)  # boards may have just been re-crawled
    keep, leads, rejected, errors, seen_urls = [], [], [], [], set()
    title_rejects = []  # kept apart: title drops are many, but an audit must be able to see them
    activity = collections.defaultdict(lambda: {"seen": 0, "fitting": 0, "leads": 0})
    raw_counts, raw_urls, notes = {}, set(), {}  # for the changes report
    for source in companies:
        jobs, meta = load_raw(source["name"])
        raw_counts[source["name"]] = len(jobs)
        raw_urls.update(j.url for j in jobs)
        notes[source["name"]] = (meta or {}).get("note", "")
        if meta and meta.get("note"):
            errors.append(f"{source['name']}: {meta['note']} (fetched {meta['fetched_at']})")
        for job in jobs:
            if job.url in seen_urls or not in_india(job.location + (" india" if job.remote and "india" in job.text.lower()[:400] else "")):
                continue
            seen_urls.add(job.url)
            company = source
            if source["ats"] == "linkedin":
                company = resolve(job.company)
                if on_own_board(titles, company["name"], job.company, title=job.title) or is_excluded_company(job.company):
                    continue  # the company's own board lists this role, or a services/staffing firm
            row, why = evaluate(job, company, ctx["max_age"])
            act = activity[company["name"] if company.get("pay") != "unclear" or norm(company["name"]) in lookup else job.company]
            act["seen"] += 1
            act["fitting"] += bool(row) and row["pay_conf"] != "Unverified"
            act["leads"] += bool(row) and row["pay_conf"] == "Unverified"
            if row and source["ats"] == "linkedin":  # both LinkedIn passes
                row["score"] -= round(WEIGHTS["fresh"] * 3 / RAW_MAX["fresh"])  # aggregator link, not the company's own page
                row["company"] = job.company
            if row and row["pay_conf"] == "Unverified":
                leads.append(row)
            elif row:
                keep.append(row)
            elif why == "title/level":
                title_rejects.append({"company": job.company, "title": job.title, "location": job.location, "url": job.url})
            else:
                rejected.append({"company": job.company, "title": job.title, "location": job.location, "reason": why, "url": job.url})

    write_bank(companies, activity, direct, ctx["sweep"])
    keep.sort(key=lambda r: "" if r["posted"] == "unknown" else r["posted"], reverse=True)  # ties: newest first, unknown dates last
    keep.sort(key=lambda r: -r["score"])
    groups = {}
    for r in keep:
        key = (r["company"], re.sub(r"\W+", " ", r["title"].lower()).strip(), r["location"])
        if key in groups:
            groups[key]["reqs"] += 1
            groups[key]["other_links"] += " " + r["url"]
        else:
            groups[key] = r | {"reqs": 1, "other_links": ""}
    keep = list(groups.values())

    # NEW = first seen today. Stored per URL with its first-seen date, so rebuilding several times
    # in one day (LinkedIn checkpoints, --rescore) doesn't reset the flag.
    stamp = TODAY
    seen_file = OUT / "seen.json"
    first_seen = json.loads(seen_file.read_text()) if seen_file.exists() else {}
    if isinstance(first_seen, list):  # older format: plain list of URLs
        first_seen = {u: "2026-11-05" for u in first_seen}
    for r in keep + leads:
        first_seen.setdefault(r["url"], stamp)
        r["new"] = "NEW" if first_seen[r["url"]] == stamp and len(set(first_seen.values())) > 1 else ""
    write_atomic(seen_file, json.dumps(first_seen, indent=0))

    write_atomic(OUT / f"jobs-{stamp}.csv", csv_text(list(keep[0].keys()) if keep else [], keep))
    leads.sort(key=lambda r: -r["score"])
    write_atomic(OUT / f"leads-unverified-pay-{stamp}.csv", csv_text(list(leads[0].keys()) if leads else ["company"], leads))
    write_atomic(OUT / f"rejected-{stamp}.csv", csv_text(["company", "title", "location", "reason", "url"], rejected))
    write_atomic(OUT / f"rejected-titles-{stamp}.csv", csv_text(["company", "title", "location", "url"], title_rejects))

    md = [f"# Job crawl {stamp}", "", f"{len(keep)} roles kept, {len(leads)} leads with unverified pay (see leads CSV), {len(rejected)} rejected after title filter.", "",
          "| # | Company | Type / stage | Role | Location / mode | Exp asked | Pay + confidence | Key stack | Score | Gaps | Link | Posted |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(keep, 1):
        md.append(f"| {i} | {r['company']} | {r['type']} | {r['title']}{f" ({r['reqs']} reqs)" if r['reqs'] > 1 else ""} {r['new']} | {r['location']} | {r['exp_asked']} | {r['pay']} | {r['stack']} | {r['score']} | {r['gaps']} | [link]({r['url']}) | {r['posted']} |")
    if errors:
        md += ["", "## Sources with problems", ""] + [f"- {e}" for e in errors]
    write_atomic(OUT / f"jobs-{stamp}.md", "\n".join(md) + "\n")

    import build_dashboard, changes, report  # local modules; imported here to keep crawl.py usable on its own
    try:  # a report, not the pipeline: it must never stop a LinkedIn pass or a board crawl
        changes.build(stamp, keep, leads, rejected, title_rejects, raw_counts, raw_urls, notes, first_seen,
                      json.loads((OUT / "bank-history.json").read_text()), out=OUT)
    except Exception as e:  # noqa: BLE001
        print(f"changes report skipped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    report.main([])
    build_dashboard.main()
    if not quiet:
        print(f"\n{len(keep)} roles, {len(leads)} leads, {len(rejected)} rejected, {len(errors)} sources with problems "
              f"-> dashboard.html rebuilt", file=sys.stderr, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", choices=("fast", "linkedin", "all"), default="all",
                    help="fast = company job boards (~3 min); linkedin = LinkedIn passes (slow, rebuilds as it goes); all = fast then linkedin")
    ap.add_argument("--only", help="comma-separated company names to re-crawl")
    ap.add_argument("--max-age", type=int, default=PROFILE["max_age_days"])
    ap.add_argument("--deep", action="store_true",
                    help="LinkedIn deep mode: per-city searches + big company sweep (hours; occasional use)")
    ap.add_argument("--rescore", action="store_true", help="re-score the saved raw data (after editing tiers.json/profile.json) without fetching")
    args = ap.parse_args()
    global DEEP
    DEEP = args.deep
    ctx = build_context(args)
    if not args.rescore:
        sources = [c for c in ctx["companies"] if c["name"].lower() in {x.strip().lower() for x in args.only.split(",")}] \
            if args.only else ctx["companies"]
        fast = [c for c in sources if c["ats"] != "linkedin"]
        slow = [c for c in sources if c["ats"] == "linkedin"]
        if args.sources in ("fast", "all") and fast:
            shared = [c for c in fast if c["ats"] in SHARED_HOST_SLOTS]
            with ThreadPoolExecutor(16) as pool, ThreadPoolExecutor(3) as shared_pool:  # boards are on different hosts
                futures = [shared_pool.submit(crawl, c, ctx) for c in shared] + \
                          [pool.submit(crawl, c, ctx) for c in fast if c["ats"] not in SHARED_HOST_SLOTS]
                for f in futures:
                    f.result()
            evaluate_all(ctx)  # results from company boards are usable now; LinkedIn data is the previous crawl's
        if args.sources in ("linkedin", "all") and slow:
            with ThreadPoolExecutor(len(slow)) as pool:  # both passes share one throttle, so this stays polite
                list(pool.map(lambda c: crawl(c, ctx), slow))
        return
    evaluate_all(ctx)


if __name__ == "__main__":
    main()
