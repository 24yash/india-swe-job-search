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
import hashlib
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
from urllib.parse import urlsplit

import requests

import pay_checks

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

    def __post_init__(self):
        # Some JobPosting feeds give a relative canonical URL even on the saved detail page.
        page = self.meta.get("page") or ""
        if self.url and self.url.startswith("/") and page.startswith("https://"):
            if not self.url.startswith("//") and self.url == urlsplit(page).path:
                self.url = page


# ---------------------------------------------------------------- fetchers

SESSION = requests.Session()  # some boards (Microsoft) rate-limit cookieless clients
SESSION.headers.update(UA)


def retry_delay(response, attempt):
    fallback = 3 * 2 ** attempt
    header = getattr(response, "headers", {}).get("Retry-After", "")
    if header.isdigit():
        return max(fallback, int(header))
    if header:
        from email.utils import parsedate_to_datetime
        try:
            return max(fallback, parsedate_to_datetime(header).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return fallback


def get(url, **kw):
    for attempt in range(5):
        r = SESSION.get(url, timeout=30, **kw)
        if r.status_code != 429:
            break
        if attempt < 4:
            time.sleep(retry_delay(r, attempt))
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
            time.sleep(retry_delay(r, attempt))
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
    if re.search(T["exclude"], t) or re.match(r"apm\s*/\s*pm\b", t):  # seniority, eligibility, non-developer role types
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
        screen_title = reviewed_title(c["name"], j["title"], loc, j["absolute_url"])
        if not (title_ok(screen_title) and (in_india(loc) or "remote" in loc.lower())):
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
                  text, remote=j.get("workplaceType") == "remote",
                  pay_posted=pay_checks.lever_salary(j.get("salaryRange")),
                  meta={"commitment": cat.get("commitment", ""), "workplaceType": j.get("workplaceType")})


def ashby_location(place):
    label = place.get("location") or ""
    address = (place.get("address") or {}).get("postalAddress") or {}
    if (address.get("addressCountry") or "").lower() in {"in", "india"} and not in_india(label):
        return ", ".join(filter(None, [address.get("addressLocality"), "India"]))
    return label


def ashby(c):
    d = get(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}?includeCompensation=true")
    for j in d["jobs"]:
        locs = [ashby_location(p) for p in [j, *(j.get("secondaryLocations") or [])]]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        workplace = (j.get("workplaceType") or "").lower()
        remote = workplace == "remote" if workplace else bool(j.get("isRemote"))
        yield Job(c["name"], j["title"], " / ".join(filter(None, locs)), j["jobUrl"],
                  parse_ts(j.get("publishedAt")), j.get("descriptionPlain", ""),
                  remote=remote, pay_posted=comp,
                  meta={"employmentType": j.get("employmentType", ""), "workplaceType": workplace})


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
            if LI_STATE["strikes"] >= 4:
                raise RateLimited("Stopping both LinkedIn passes after repeated 429s")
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
            time.sleep(max(30 * 2 ** (LI_STATE["strikes"] - 1), retry_delay(r, 0)))


def linkedin_cards(params, max_results):
    """One LinkedIn guest search, paged. Yields (job id, title, company, location, date, company LinkedIn page) per card."""
    for start in range(0, max_results, 25):
        r = li_get(f"{LI_API}/seeMoreJobPostings/search", **params, start=start)
        if r.status_code not in (200, 204):
            raise requests.HTTPError(f"LinkedIn search status {r.status_code}")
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


JUNIOR_TITLES = ("SDE I", "junior backend engineer", "associate software engineer")
JUNIOR_QUERIES = JUNIOR_TITLES + ("software engineer 1 year", "software engineer 2 years")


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
        searches += [({"keywords": q, "location": "India", "f_TPR": window},
                      cfg["max_results_per_query"], None) for q in JUNIOR_QUERIES]
        if DEEP:
            searches += [({"keywords": q, "location": loc, "f_TPR": window},
                          mode["max_results_per_city"], None)
                         for loc in mode["cities"] for q in JUNIOR_TITLES]
            searches += [({"keywords": q, "location": "India", "f_TPR": window, "f_WT": "2"},
                          cfg["max_results_per_query"], None) for q in JUNIOR_QUERIES]
            # Startup and remote postings often have no LinkedIn seniority tag.
            searches += [({"keywords": q, "location": "India", "f_TPR": window, **filters},
                          cfg["max_results_per_query"], None) for q, filters in (
                ("founding engineer", {}), ("product engineer", {}), ("SDE II", {}),
                ("backend developer", {}), ("software engineer", {"f_WT": "2"}),
                ("full stack developer", {"f_WT": "2"}), ("backend engineer", {"f_WT": "2"}),
                ("java developer", {"f_WT": "2"}))]
    else:  # one search per company: OR-batching lets the biggest poster crowd out the rest
        pages = cfg["company_sweep"]["deep_pages" if DEEP else "pages"]
        searches = [({"keywords": n, "location": "India", "f_TPR": window}, pages * 25, {norm(n)})
                    for n in c["sweep_companies"]]
    seen = LI_SEEN
    c["searched"] = []
    label = "company sweep" if c.get("sweep_companies") is not None else "role search"
    last_save = time.time()
    progress = c.get("query_progress")
    for n, (params, limit, only) in enumerate(searches, 1):
        if progress is not None and n <= progress["done"]:
            continue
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
        if progress is not None:
            c["save_query"](n, len(searches))


def description_key(job):
    text = html.unescape(job.text or "").lower()
    if job.meta.get("source", "").startswith("LinkedIn"):
        # Cached LinkedIn descriptions start inside the markup tag. Ignore that wrapper and pay header.
        text = re.sub(r"^(?:base pay range:[^\n]*\s+)?show-more-less-html__markup[^>]{0,400}>", "", text)
    text = re.sub(r"[^a-z0-9]+", "", text)
    return hashlib.md5(text[:1500].encode()).hexdigest() if len(text) >= 600 else None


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
            if i > 0 and (salary := pay_checks.linkedin_salary(strip_html(d.text[:i]))):
                text = f"Base pay range: {salary}\n\n{text}"
            if i > 0 or d.status_code in (404, 410):  # cache only a real answer: a failed or walled fetch is retried next run
                LI_DETAILS[jid] = text
        yield Job(comp, title, loc, f"https://www.linkedin.com/jobs/view/{jid}/", parse_ts(date),
                  text, remote="remote" in loc.lower(), meta={"source": "LinkedIn (aggregator)", "company_page": company_page})


FETCHERS = {f.__name__: f for f in (greenhouse, lever, ashby, smartrecruiters, workday, oracle, rippling, eightfold, recruitee, portal, amazon, microsoft, atlassian, google, linkedin)}


def title_key(title):
    return " ".join(re.findall(r"[a-z0-9]+", title.lower()))


def same_or_alias(n, k):
    """Normalised names of the same company: equal, or one the leading words of the other ('amazonwebservicesaws' /
    'amazon'). The shorter name must have 5+ characters, so 'cred' doesn't swallow 'credgenics', and must end where a
    word of the longer name ends: 'Optiv' is not 'Optiver', 'Intuitive' not 'Intuit', 'Simple Logic' not 'Simpl'
    (each had taken the other company's pay evidence). A name that never went through norm() has no known word
    ends and matches on the prefix alone."""
    if n == k:
        return True
    short, long_ = sorted((n, k), key=len)
    if len(short) < 5 or not long_.startswith(short):
        return False
    ends = WORD_ENDS.get(long_)
    return not ends or len(short) in ends


def on_own_board(board_titles, *names, title):
    """True if the company's own board lists this title. Matches aliases by prefix, e.g.
    'Amazon Web Services (AWS)' or 'Walmart Global Tech India' against the 'Amazon' / 'Walmart' boards."""
    key = title_key(title)
    for n in {norm(x) for x in names}:
        for k, titles in board_titles.items():
            if key in titles and same_or_alias(n, k):
                return True
    return False


def pending_yc_detail(job):
    return job.meta.get("source") == "Y Combinator" and job.meta.get("detail") == "unread"


def covers_india(job):
    """An unchecked YC card cannot replace a verified listing from another feed."""
    return not pending_yc_detail(job) and india_eligible(job)


def board_titles_now(companies):
    """Titles each company currently lists on its own board, from the latest raw files."""
    return {norm(c["name"]): {title_key(j.title) for j in load_raw(c["name"])[0] if covers_india(j)}
            for c in companies if c["ats"] != "linkedin"}


WORD_ENDS = {}  # normalised name -> offsets where one of its words ends (for same_or_alias)


def norm(name):
    parts = re.findall(r"[a-z0-9]+", re.sub(r"\b(pvt|private|ltd|limited|inc|llc|technologies|technology|india|solutions|labs|software|the)\b", "",
                                            name.lower()))
    out, end = "".join(parts), 0
    ends = WORD_ENDS.setdefault(out, set())
    for part in parts:
        end += len(part)
        ends.add(end)
    return out


TIERS = json.loads((ROOT / "tiers.json").read_text())
PUBLIC_PAY_FILE = ROOT / "pay-reviewed.json"
PUBLIC_PAY = json.loads(PUBLIC_PAY_FILE.read_text()) if PUBLIC_PAY_FILE.exists() else {}
REVIEW_PAY_FILE = OUT / "pay-reviewed.json"
REVIEW_PAY = json.loads(REVIEW_PAY_FILE.read_text()) if REVIEW_PAY_FILE.exists() else {}
PAY_FILE = OUT / "pay-checks.json"
PAY_CHECKS = json.loads(PAY_FILE.read_text()) if PAY_FILE.exists() else {}


def company_sources():
    sources = json.loads((ROOT / "companies.json").read_text())["companies"]
    registry = OUT / "verified-boards.json"
    if registry.exists():
        additions = json.loads(registry.read_text())
        sources = [additions.pop(c["name"], c) for c in sources]
        sources.extend(additions.values())
    return sources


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

# The experience word may sit at the end of a long skills list ("3+ years of big data technologies such as AWS, Hadoop,
# Spark, Pig, Hive … experience"), and "8+ years of strong expertise in C++" is experience too.
EXP_RE = re.compile(
    r"(?<![\d.])(\d{1,2})(?:\.\d+)?\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})(?:\.\d+)?\s*\+?)?\s*(?:years?|yrs?)(?:\s+of)?(?=[^.\n]{0,140}(?:exper\w+|exp\b|industry|software|engineering|development|programming|coding|professional|building))",
    re.I)

# Other ways JDs write the same figures, rewritten before any figure is read (29 Nov 2026 audits):
# "Five or more years" / "Two (2) years" -> digits; "4 or more years" -> "4+ years"; a ceiling or a span that starts in
# months is an ask from zero ("Up to 4 years", "6 months to 2 years" -> "0-4 years", "0-2 years"); "4 ~10 years" -> "4-10 years".
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_NUM = "|".join(NUM_WORDS)
WORD_YEARS = re.compile(rf"\b({_NUM})\b(?:\s*\(\s*\d{{1,2}}\s*\))?(?=\s*(?:\+|plus\b|or\s+more\b)?\s*(?:(?:-|–|to)\s*(?:{_NUM}|\d{{1,2}})\s*\+?\s*)?(?:or\s+more\s+)?(?:years?|yrs?)\b)", re.I)
YEARS_REWRITES = (
    (re.compile(r"\b(\d{1,2})\s+or\s+more\s+(years?|yrs?)\b", re.I), r"\1+ \2"),
    (re.compile(r"\bup\s*to\s+(\d{1,2})\s*\+?\s*(years?|yrs?)\b", re.I), r"0-\1 \2"),
    (re.compile(r"\b\d{1,2}\s*\+?\s*months?\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(years?|yrs?)\b", re.I), r"0-\1 \2"),
    (re.compile(r"\b(\d{1,2})\s*~\s*(\d{1,2})\s*(years?|yrs?)\b", re.I), r"\1-\2 \3"),
)


def years_text(text):
    """The JD with its years figures in the one form the figure regexes read. Idempotent."""
    if not text:
        return text or ""
    text = WORD_YEARS.sub(lambda m: str(NUM_WORDS[m.group(1).lower()]), text)
    for rx, to in YEARS_REWRITES:
        text = rx.sub(to, text)
    return text


# "Years of Experience: Minimum 6-8 years", "Experience: 2+ yrs", "Experience required - 3 to 5 years".
# A bare dash is not a label: in bulleted JDs "...development experience\n- 2+ years of..." is the next bullet.
EXP_LABEL_RE = re.compile(
    r"(?:years?\s+of\s+)?(?:experience|\bexp\b\.?)(?:\s*(?:required|needed|range)\s*[:\-–]?|\s*:|\s+of(?=\s+\d)|\s+is\s+(?:around\s+|about\s+|approximately\s+)?(?=\d))\s*(?:minimum|min\.?|at\s*least)?\s*(\d{1,2})(?:\.\d+)?\s*(?:\+|plus)?\s*"
    r"(?:(?:-|–|to)\s*\d{1,2}(?:\.\d+)?\s*)?(?:years?|yrs?)", re.I)


# A JD's required-qualifications list: every item in it is required, so its largest figure is the minimum asked
# (Amazon "Basic qualifications": 3+ years SDE and 2+ years design = 3; Google "Minimum qualifications": 5, 3 and 1 = 5).
# A heading followed by ':' or a line break wins over a mention in running text ("must meet the minimum qualifications below").
REQ_START_HEADING = re.compile(r"\b(?:basic|minimum|required)\s+qualifications?\b(?=\s*(?::|\.\.\.|…|\n|[-–]\s))", re.I)
REQ_START = re.compile(r"\b(?:basic|minimum|required)\s+qualifications?\b", re.I)
REQ_END = re.compile(r"\b(?:preferred|desired|desirable|additional|bonus)\s+(?:qualifications?|skills?|experience)\b"
                     r"|\b(?:preferred|desirable|bonus(?:\s+points)?|good[- ]to[- ]have|nice[- ]to[- ]haves?|plus)\s*:"
                     r"|\bnice[- ]to[- ]haves?\b|\bgood[- ]to[- ]have\b|\babout\s+(?:us|the\s+(?:team|company|role))\b"
                     r"|\bresponsibilities\b|\bwhat\s+you(?:'|’)?ll\s+do\b|\bwhat\s+we\s+offer\b|\bwhy\s+join\b|\bbenefits\b"
                     r"|\bperks\b|\bequal\s+(?:employment\s+)?opportunit", re.I)
REQ_MAX_CHARS = 2000  # a section with no closing heading must not run on into the company blurb or EEO text
# Degrees. Case matters for the bare abbreviations: 'be' and 'BS' in running text, 'MS SQL', 'Scrum Master', '10 ms'.
HIGHER_DEGREE = re.compile(r"\bmasters?(?:'s|’s)?\s+(?:degree|of|in)\b|\bmaster(?:'s|’s)|\bmasters\b|(?-i:\bM\.?\s?S\b\.?)(?!\s*(?:office|sql|excel|teams|azure|word|dynamics|access|project))"
                           r"|\bm\.?\s?tech\b|\bph\.?\s?d\b|\bmba\b|\bm\.?\s?sc\b|\b(?:advanced|graduate|post-?graduate)\s+degree", re.I)
BACHELOR = re.compile(r"\bbachelor|\bb\.?\s?tech\b|\bb\.\s?[es]\.?|(?-i:\bB\.?\s?[ES]\b)|\bb\.?\s?sc\b|\bundergraduate\s+degree", re.I)
OPTION = re.compile(r"\boption\s*\d+\s*[:\-–)]", re.I)
# One requirement per sentence, line, bullet or ';' clause.
SEGMENT_SPLIT = re.compile(r"\n+|(?<=[.;!?])\s+(?=\S)|\s*[•·▪●◦]\s*|(?<!\d)\s+[-–*]\s+(?=\S)")  # '2 - 3 years' stays one range
# Alternatives inside a requirement: a capitalised OR, ', or' / '; or', or 'or' right before a degree or a figure.
# ('Computer Science, or related field' is not an alternative; ', or 4 years of …' is.)
ALT_SPLIT = re.compile(r"(?-i:\bOR\b)|\bor\s+(?=(?:an?\s+)?(?:bachelor|master|ph\.?\s?d|b\.?\s?tech|m\.?\s?tech|diploma|\d))", re.I)
# A clause that is only a preference, not a requirement.
PREFERENCE = re.compile(r"\bpreferred\b|\bis\s+a\s+(?:big\s+)?plus\b|\ba\s+plus\b|\bideally\b|\bnice[- ]to[- ]have\b|\bgood[- ]to[- ]have\b"
                        r"|\bbonus\b|\bdesir(?:ed|able)\b|\badvantage(?:ous)?\b|\brecommended\b", re.I)
# A heading that opens a list of preferences ("PREFERRED EXPERIENCE", "Nice to have:").
PREF_HEADING = re.compile(r"^(?:preferred|desired|desirable|nice[- ]to[- ]haves?|good[- ]to[- ]haves?|bonus)\b[^.]{0,40}$", re.I)
# Years offered in place of a degree are an alternative path, not a requirement on top of it.
IN_LIEU = re.compile(r"\bin\s+lieu\b|\bmay\s+be\s+(?:considered|substituted)\b|\bsubstitut\w+\s+for\b", re.I)
PREF_REACH = 12  # lines to look back for the heading a figure sits under


def _heading(line):
    """A line that looks like a section heading: short, no full stop, and either ending in ':' or written in
    capitals / Title Case ('Core Competencies', 'WHAT YOU BRING', 'About you:'). A bullet such as 'Strong skills in
    HTML' is not one."""
    t = re.sub(r"^[\s>*#•·▪●◦\-–]+", "", line).strip()
    if not 3 <= len(t) <= 60 or t.endswith(".") or len(t.split()) > 7 or re.search(r"\d", t):
        return ""
    body = t.rstrip(":").strip()
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’]*", body) if len(w) > 3]
    return body if t.endswith(":") or (words and all(w[0].isupper() for w in words)) else ""


def _preferred(text, pos, nxt=None):
    """True when the figure at `pos` is not a requirement: its own clause says it is a preference ('5-7 years of
    experience preferred', 'Recommended: 4-6 years') or an alternative to the degree ('4 years related experience may
    be considered in lieu of a degree'), or the nearest heading above it opens a preferences list ('PREFERRED
    EXPERIENCE / 8+ years of software development experience'). Citi, Honeywell and Insurity roles were dropped on
    such figures. The clause runs from the last sentence break or comma to the next sentence break or figure (`nxt`);
    past a comma only a closing word counts, so 'at least 4 years in software development, ideally in media' is a
    requirement and '5+ years of Java, Go or Rust experience preferred' is not."""
    back = text[max(0, pos - 300): pos]
    a = pos - len(back) + max((m.end() for m in re.finditer(r"[.;!?]\s|,|\n", back)), default=0)
    ends = [pos + m.start() for m in re.finditer(r"[.;!?](?:\s|$)|\n", text[pos: pos + 300])] + ([nxt] if nxt is not None and nxt > pos else [])
    end = min(ends) if ends else min(len(text), pos + 300)
    before, after = text[a: pos], text[pos: end]
    if PREFERENCE.search(before) or PREFERENCE.search(after.split(",")[0]) or IN_LIEU.search(after) \
            or re.search(r"(?:%s)\W*$" % PREFERENCE.pattern, after, re.I):
        return True
    for line in reversed(text[:max(text.rfind("\n", 0, pos), 0)].split("\n")[-PREF_REACH:]):  # the nearest heading above decides
        h = _heading(line)
        if h:
            return bool(PREF_HEADING.search(h))
    return False


def _raw_figures(text):
    out = []
    for m in list(EXP_RE.finditer(text)) + list(EXP_LABEL_RE.finditer(text)):
        lo = int(m.group(1))
        if lo <= 15 and not re.match(r"\s+vintage\b", text[m.end():], re.I):
            out.append((m.start(), lo, text[max(0, m.start() - 20): m.end() + 40].replace("\n", " ").strip()))
    return sorted(out)


def _figures(text, keep_preferred=False):
    """(position, years, snippet) for each years-of-experience figure a Bachelor's holder is required to have
    (`keep_preferred` adds the figures that are only preferences), leaving out the Master's/PhD branch of a
    degree alternative: 'Bachelor's with 8+ years or Master's with 6+ years or PhD and 3+' (the candidate holds a
    Bachelor's). A combined list ('Bachelors/Masters with 2-4 years', 'B.S., M.S., or PhD ... 3+ years') has no
    figure before its 'or', so it is not an alternative."""
    raw = _raw_figures(text)
    out = []
    for f in raw:
        w0 = max(0, f[0] - 200)
        pre = text[w0: f[0]]
        ends = [m.end() for m in re.finditer(r"[.!?]\s+(?=[A-Z])|\n\s*\n", pre)]  # 'M.Tech. with' is not a sentence end
        cut = ends[-1] - 1 if ends else -1  # same sentence only
        his = [x for x in HIGHER_DEGREE.finditer(pre) if x.start() > cut and re.search(r"\bor\s+(?:an?\s+)?$", pre[:x.start()], re.I)]
        if his and any(w0 + max(cut, 0) <= g[0] < w0 + his[-1].start() for g in raw if g is not f):
            continue  # an earlier figure in the sentence belongs to the Bachelor's (or first) branch
        out.append(f)
    out = out or raw
    if keep_preferred:
        return out
    starts = sorted(f[0] for f in raw)
    return [f for f in out if not _preferred(text, f[0], next((x for x in starts if x > f[0]), None))]


def _path_kind(body):
    return "bachelor" if BACHELOR.search(body) else "higher" if HIGHER_DEGREE.search(body) else "none"


def _requirement(text, a, b, figs):
    """Years one requirement (a span of `text`) asks a Bachelor's holder: (years, figure), ('alone', None) when a
    Bachelor's path needs no years, or None when it states nothing that applies. Alternatives ('… OR …') count by
    their cheapest Bachelor's or no-degree path; Master's/PhD-only paths are ignored."""
    mine = [f for f in figs if a <= f[0] < b]
    cuts = [m.start() for m in ALT_SPLIT.finditer(text, a, b) if m.start() > a]
    if not cuts:
        return (max(mine, key=lambda f: f[1])[1], max(mine, key=lambda f: f[1])) if mine else None
    bounds = [a] + cuts + [b]
    best, alone, only_higher = None, False, []
    for x, y in zip(bounds, bounds[1:]):
        part = [f for f in mine if x <= f[0] < y]
        kind = _path_kind(text[x:y])
        if kind == "higher":
            only_higher += part
            continue
        if part:
            top = max(part, key=lambda f: f[1])
            if best is None or top[1] < best[1]:
                best = top
        elif kind == "bachelor":
            alone = True  # 'Bachelor's degree OR 3+ years': the degree alone qualifies
    if alone and (best is None or best[1] > 0):
        return ("alone", None)
    if best:
        return (best[1], best)
    return (min(only_higher, key=lambda f: f[1])[1], min(only_higher, key=lambda f: f[1])) if only_higher else None


def _section_requirement(text, start, end, figs):
    """The required-qualifications section's minimum for a Bachelor's holder, or None if it states none.
    Each sentence / bullet is one requirement (a line starting with 'OR' joins the one before it as an alternative);
    preference clauses don't count; all requirements apply, so the largest counts; 'Option N:' blocks are
    alternative paths, so the cheapest applicable block counts."""
    spans, pos = [], start
    for m in SEGMENT_SPLIT.finditer(text, start, end):
        if m.start() > pos:
            spans.append([pos, m.start()])
        pos = m.end()
    if pos < end:
        spans.append([pos, end])
    groups, join_next = [], False
    for sp in spans:  # 'OR Master's degree and 2+ years …' continues the previous requirement, as does a line after a bare 'OR'
        seg = text[sp[0]:sp[1]]
        if groups and (join_next or re.match(r"\s*(?:OR\b|or\s)", seg)):
            groups[-1][1] = sp[1]
        else:
            groups.append(sp)
        join_next = bool(re.search(r"(?:^|\s)(?:OR|or)\s*$", seg))  # a bare 'OR' line, or a line ending in 'OR

    def block_req(a, b):
        reqs = []
        for ga, gb in groups:
            if ga >= b or gb <= a:
                continue
            ga, gb = max(ga, a), min(gb, b)
            if PREFERENCE.search(text[ga:gb]):
                continue
            r = _requirement(text, ga, gb, figs)
            if r:
                reqs.append(r)
        nums = [r for r in reqs if r[0] != "alone"]
        if nums:
            return max(nums, key=lambda r: r[0])
        return ("alone", None) if reqs else None

    marks = [m.start() for m in OPTION.finditer(text, start, end)]
    if len(marks) >= 2:  # Walmart: 'Option 1: Bachelor's + 2 years. Option 2: 4 years.'
        bounds = marks + [end]
        paths = []
        for x, y in zip(bounds, bounds[1:]):
            if _path_kind(text[x:y]) == "higher":
                continue
            r = block_req(x, y)
            if r:
                paths.append(r)
        nums = [r for r in paths if r[0] != "alone"]
        if any(r[0] == "alone" for r in paths):
            return ("alone", None)
        if nums:
            return min(nums, key=lambda r: r[0])
    return block_req(start, end)


def _gate(text):
    """(years, snippet, start of the required-qualifications section the answer came from, or None)."""
    raw = _raw_figures(text)
    if not raw:
        return None, "", None
    starts = list(REQ_START_HEADING.finditer(text)) or list(REQ_START.finditer(text))
    for s in starts:  # a heading whose list states no requirement ('ideally 2+ years …') gives way to the next one
        e = REQ_END.search(text, s.end())
        end = min(e.start() if e else len(text), s.end() + REQ_MAX_CHARS)
        r = _section_requirement(text, s.end(), end, raw)
        if r and r[0] != "alone":
            return r[1][1], r[1][2], s.start()
        if r:  # the degree alone qualifies: the smallest figure anywhere counts, a preferred one included
            best = min(_figures(text, keep_preferred=True), key=lambda f: f[1])
            return best[1], best[2], None
    found = _figures(text)
    if not found:
        return None, "", None  # every figure is a preference: no minimum is stated
    best = min(found, key=lambda f: f[1])
    return best[1], best[2], None


def min_experience(text):
    """Minimum years the JD asks a Bachelor's holder, plus the snippet it came from.
    Inside a required-qualifications section: every requirement applies, so the largest counts; alternatives within
    one ('Bachelor's + 2 years, or 4 years', 'Option 1 / Option 2') count by their cheapest Bachelor's or no-degree
    path; Master's/PhD-only paths and preference clauses ('… preferred', 'a plus') are ignored; a Bachelor's path
    with no years means the degree alone qualifies, and then the smallest figure anywhere counts.
    Elsewhere: the smallest required figure, so a role is never dropped for a figure it doesn't require; a figure
    that is only a preference ('5-7 years preferred', under a 'Preferred experience' heading) is not a minimum."""
    return _gate(years_text(text))[:2]


# The words after a figure say it is about experience overall ("3+ years of professional software development
# experience", "2-4 years of relevant experience"), not years with one tool or duty ("1+ year using AI tooling").
GENERAL_EXPERIENCE = re.compile(
    r"^\W*(?:of\s+)?(?:(?:non-internship|relevant|related|professional|industry|total|overall|full[- ]time|hands[- ]on|practical|work(?:ing)?|software|engineering|development|it)\W+){0,4}"
    r"experience\b(?!\s+(?:with an?\b|using|providing|leading|managing|deploying|designing|architecting|solving|collaborating))"
    r"(?:\s+(?:in|with|of|as an?|across)\s+(?:the\s+)?(?:software|it\b|engineering|programming|coding|application|full[- ]stack|back[- ]?end|web)|[\s.,;:)]*$|[.,;:)])"
    r"|^\W*(?:of\s+|in\s+|as an?\s+)?(?:(?:non-internship|professional|hands[- ]on|full[- ]stack|back[- ]?end)\s+)*(?:software|application|web|back[- ]?end|full[- ]stack)\s+(?:engineer\w*|develop\w+)"
    # Amazon: "3+ years of full software development life cycle, including coding standards … experience"; Walmart:
    # "5.5+ years of object-oriented programming experience in Java or Python" (programming experience is overall experience)
    r"|^\W*(?:of\s+)?(?:the\s+)?(?:full\s+)?software\s+development\s+life[- ]?cycle"
    r"|^\W*(?:of\s+)?(?:[\w-]+\s+){0,3}(?:programming|coding|software\s+development|software\s+engineering)\s+experience\b", re.I)


def typical_experience(text):
    """The years the role is pitched at, plus the snippet: for ranking and display only, never to drop a role.
    min_experience() stays lenient outside a required-qualifications section (the smallest figure anywhere), so
    'Software Developer 4 … 1+ year using AI tooling' reads as 1. Here, when the gate fell back to that smallest figure, an
    'Experience: N years' label wins, else the first figure about experience overall ('3+ years of professional
    software development': the main requirement comes first, later ones are side skills); with none of those, the
    first figure in the JD. When a required-qualifications section was read, its answer stands unless the role states
    a larger overall figure before it (Walmart: 'What you'll bring: 5-7 years of experience …' above the company-wide
    'Minimum Qualifications … Option 1: Bachelor's and 2 years'). When every figure is a preference, the first of
    them is what the role is pitched at ('5-7 years of experience preferred'). Never below min_experience()."""
    text = years_text(text)
    years, snippet, section = _gate(text)
    required = _figures(text)
    found = required or _figures(text, keep_preferred=True)
    if not found:
        return years, snippet

    def general(f):
        m = EXP_RE.match(text, f[0])
        return bool(m and GENERAL_EXPERIENCE.search(text[m.end(): m.end() + 90].split("\n")[0]))

    if section is not None:  # that answer is already the considered one, unless the role's own pitch above it asks more
        above = [f for f in required if f[0] < section and (EXP_LABEL_RE.match(text, f[0]) or general(f))]
        return (above[0][1], above[0][2]) if above and above[0][1] > years else (years, snippet)
    # a header label ("Experience: 5-8 years") is the role's own statement and beats figures in the body
    pick = [f for f in found if EXP_LABEL_RE.match(text, f[0])] or [f for f in found if general(f)] or found
    best = min(pick, key=lambda f: f[0])
    return (best[1], best[2]) if best[1] >= (years or 0) else (years, snippet)


# A rupee figure in a description counts as pay only next to salary wording, and never next to a benefit or a
# business number: "INR 10 Lakh medical insurance" (Brevo), "5 lakhs+ businesses" (PayU), "we fund up to INR 1L
# annually for your growth" (Vahan.ai) and "Mediclaim coverage of INR 500,000" (ABC Fitness) all dropped real roles.
PAY_CONTEXT = re.compile(r"salary|\bctc\b|compensation|\bpay\b|package|stipend|remuneration|\blpa\b|per annum|\bp\.?a\.?\b|per year|a year|annual", re.I)
NOT_PAY_CONTEXT = re.compile(r"insur|mediclaim|medical|health|\bcover|reimburs|allowance|budget|learning|upskill|growth|\bfund|bonus|referr|relocat"
                             r"|raised|revenue|turnover|valuation|customers|businesses|merchants|\busers\b|\bloans?\b|disburs|\baum\b|\bgmv\b|transactions"
                             r"|crore|students|learners|sellers|drivers|employees|members|partners|downloads|volume", re.I)
PAY_UNIT = r"(?:(?i:lakhs?|lacs?|lpa|crores?|cr)\b|[KkLM]\b)"
PAY_NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
PAY_AMOUNT = re.compile(
    rf"(?:(?P<currency>₹|(?i:INR))\s*)?(?P<first>{PAY_NUMBER})(?:\s*(?P<unit>{PAY_UNIT}))?"
    rf"(?:\s*(?:[-–—]|(?i:to))\s*(?:₹|(?i:INR))?\s*(?P<last>{PAY_NUMBER})(?:\s*(?P<last_unit>{PAY_UNIT}))?)?"
)
PAY_MONTHLY = re.compile(r"^\s*(?:per month|a month|monthly|/\s*month|p\.?\s?m\b)", re.I)
# one part of a package, not the package: "25 LPA (22 fixed + 3 variable)", "5 lakh joining bonus", "₹10L ESOPs"
PAY_PART = re.compile(r"^\s*(?:(?:lpa|lakhs?|lacs?)\s+)?(?:(?:in|of|as|worth of)\s+)?(?:variable|bonus|esops?|stocks?|equity|rsus?|joining|sign[- ]?on|retention|buy[- ]?out|relocation|notice)", re.I)


def posted_pay(s, free_text=False):
    """Return (upper LPA, lower LPA) for a range, (amount, None) for a single figure."""
    if not s or not re.search(r"₹|INR|LPA|lakh|lac", s, re.I):
        return None, None

    def lpa(number, unit):
        scale = {"k": 1_000, "m": 1_000_000, "": 1}.get(unit.lower(), 100_000)
        return float(number.replace(",", "")) * scale / 100_000

    found = []
    for m in PAY_AMOUNT.finditer(s):
        unit = m["unit"] or m["last_unit"] or ""
        last_unit = m["last_unit"] or unit
        if not m["currency"] and not re.fullmatch(r"lpa|lakhs?|lacs?", unit, re.I):
            continue
        if unit.lower().startswith("cr") or last_unit.lower().startswith("cr"):
            continue
        after = s[m.end(): m.end() + 45]
        if re.match(r"\s*(?:lakhs?\s*)?(?:crores?|cr\b)|\+\s*[a-z]", after, re.I) or PAY_PART.match(after):
            continue
        if free_text:
            if not PAY_CONTEXT.search(s[max(0, m.start() - 60): m.end() + 30]):
                continue
            before = s[max(0, m.start() - 50):m.start()].rsplit("\n\n", 1)[-1]
            if NOT_PAY_CONTEXT.search(before + s[m.start():m.end() + 14]):
                continue
            if re.search(r"insur|mediclaim", re.split(r"[.;\n]", after)[0], re.I):
                continue
        periods = 12 if PAY_MONTHLY.match(after) else 1
        low = round(lpa(m["first"], unit) * periods, 6)
        high = round(lpa(m["last"], last_unit) * periods, 6) if m["last"] else low
        if 1 <= low <= high <= 500:
            found.append((low, high))
    if not found:
        return None, None
    low, high = min(found)
    return high, low if low < high else None


WHOLE_LADDER = re.compile(r"overall|all[- ]levels|no level split|^\W*median\b|(?<!associate )(?<!senior )(?<!junior )\b(?:SW?E|software engineer)\s+(?:overall\s+)?(?:median|tc range)", re.I)
NO_SALARY_DATA = re.compile(r"\b(?:no|not on|absent from|without|not listed on|missing from)\s+(?:\w+\s+){0,3}levels\.fyi"
                            r"|levels\.fyi[^;.]{0,40}\b(?:has no|no data|none|no india|not listed|no entry)\b", re.I)


def has_salary_data(note):
    """The pay note cites levels.fyi figures, rather than saying levels.fyi has none ('no Levels.fyi India data')."""
    return "levels.fyi" in note.lower() and not NO_SALARY_DATA.search(note)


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
    Salary data with no usable figure 0.5, as at the bar; a tier judgement 0.45, up to 0.7 when its note quotes a figure
    (always below the same figure from salary data); unverified 0."""
    if conf == "Unverified":
        return 0.0
    if conf == "Likely":  # a tier judgement; a figure from a thin source (one offer report) lifts it, but never to salary-data level
        return 0.45 if lpa is None else 0.45 + 0.25 * min(1.0, max(0.0, (lpa - PROFILE["min_pay_lpa"]) / 30))
    if lpa is None:
        return 0.5  # same as a figure at the bar: an unreadable note must not outrank a known one
    f = 0.5 + 0.5 * min(1.0, max(0.0, (lpa - PROFILE["min_pay_lpa"]) / 30))
    return min(1.0, f + 0.1) if conf == "Posted" else f


REMOTE_REGIONS = {"remote", "worldwide", "global", "anywhere", "apac", "asia", "pacific"}
REMOTE_INDIA = re.compile(
    r"\b(?:candidates?|applicants?|you) must (?:already )?be (?:based|located|resident) in India\b"
    r"|\b(?:this (?:role|position) is |location:\s*)remote (?:within|in|from) India\b", re.I)
EXCLUDES_INDIA = re.compile(
    r"\b(?:excluding|except|not (?:available|open|eligible) (?:in|to|from)"
    r"|(?:cannot|can't|do not) hire (?:in|from)) India\b", re.I)


def india_eligible(job):
    if EXCLUDES_INDIA.search(job.location) or re.search(r"\boutside(?: of)? India\b", job.location, re.I):
        return False
    if in_india(job.location):
        return not EXCLUDES_INDIA.search(job.text or "")
    if job.meta.get("workplaceType") in ("hybrid", "onsite"):
        return False
    regions = set(re.findall(r"\w+", job.location.lower()))
    if not regions or not regions <= REMOTE_REGIONS or not (job.remote or "remote" in regions):
        return False
    text = " ".join((job.text or "").split())
    return bool(REMOTE_INDIA.search(text) and not EXCLUDES_INDIA.search(text))


def location_mode(job, company):
    if not india_eligible(job):
        return False, "outside India"
    loc = job.location.lower()
    workplace = job.meta.get("workplaceType")
    if workplace in ("onsite", "hybrid", "remote"):
        mode = "on-site" if workplace == "onsite" else workplace
    elif "hybrid" in loc:
        mode = "hybrid"
    elif job.remote or "remote" in loc:
        mode = "remote"
    else:
        mode = "hybrid" if "hybrid" in job.text.lower() else "on-site/hybrid (check JD)"
    if any(k in loc for k in HOME):
        return True, f"Bengaluru, {mode}"
    if mode == "remote":
        return True, "Remote (India)"
    if company["quality"] >= PROFILE["location"]["other_city_min_quality"]:
        place = next((p.strip() for p in job.location.split("/") if in_india(p)), "India")
        place = re.sub(r"\bremote\b", "", place, flags=re.I).strip(" ,-()") or "India"
        return True, f"{place} ({mode})"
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
    """0-20. Tuned for a candidate with between one and two years: a role asking
    1 year ('1+', '1-2', '1-3') fits best, 2 years nearly as well, 3 is a stretch; more than 3 (kept only because a
    smaller figure passed the gate) scores 0. Stated years decide; a level-3/4 title only matters when none are stated."""
    t = re.sub(r"\s+", " ", title.lower())
    if years is None:
        # 'Associate Software Engineer' is a junior title; '…-Associate-Software Engineering' (Goldman Sachs, MSCI, BlackRock) is
        # the bank rank above Analyst, whose roles ask 3+ years when they say
        junior = re.search(r"\b(?:i|1|junior)\b|\bassociate\s+(?:software|sde|swe|engineer|developer|programmer|member)", t)
        score = 17 if junior else 14 if re.search(r"\b(ii|2)\b", t) else 12
        return min(score, 9) if stretch_title(title) else score
    return {0: 16, 1: 20, 2: 17, 3: 9}.get(years, 0)


def exp_band(years):
    return "not stated" if years is None else "0–1 yrs" if years <= 1 else f"{years} yrs"


STALE_LISTING_DAYS = 180  # open this long on a company's board: an always-open posting, not a current opening


def fresh_score(posted, own_link=True):
    """0-10: up to 7 for a recent posting, plus 3 when the link is the company's own careers page (not an aggregator's).
    A date years back (Lendingkart 2015, Squarepoint 2019) is an always-open posting and earns nothing for freshness."""
    link = 3 if own_link else 0
    if posted is None:
        return 3 + link
    age = (NOW - posted).days
    return (7 if age <= 7 else 6 if age <= 14 else 5 if age <= 21 else 2 if age <= STALE_LISTING_DAYS else 0) + link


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


def experience_requirements(job):
    reviewed = REVIEWED.get(job.url, {})
    years, _ = min_experience(job.text)
    asked, snippet = typical_experience(job.text)  # for ranking and display; `years` alone decides keep/drop
    m = re.search(r"(\d{1,2})\s*(?:\+|-|–|to)\s*(?:\d{1,2}\s*)?(?:years?|yrs?)|(\d{1,2})\s*(?:-|–|to)\s*\d{1,2}\s*y\b", job.title, re.I)
    if m:  # "4 to 8 years" (or the range "3-6 Y") in the title beats boilerplate in the body
        years = asked = int(m.group(1) or m.group(2))
        snippet = job.title
    if reviewed.get("years") is not None:
        years = asked = reviewed["years"]
        snippet = reviewed.get("evidence", snippet)
    minimum = job.meta.get("min_years")
    if minimum is not None:
        if years is None or years < minimum:
            years = minimum
        if asked is None or asked < minimum:
            asked, snippet = minimum, f"Minimum experience: {minimum}+ years"
    return years, asked, snippet


def evaluate(job, company, max_age):
    if "<" in job.company or len(job.company) > 120:
        return None, "malformed company name (parser)"
    if pending_yc_detail(job):
        return None, "YC description and posting date not verified"
    family = title_family(reviewed_title(job.company, job.title, job.location, job.url))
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
    reviewed = REVIEWED.get(job.url, {})
    if reviewed.get("drop"):
        return None, f"read by hand: {reviewed['drop']}"
    track = off_profile_track(job.title, job.text, family, job.company)
    if track:
        return None, f"{track.replace('_', ' ')} role (outside the profile's development track)"
    ok, mode = location_mode(job, company)
    if not ok:
        return None, mode
    if re.search(PROFILE["exclude_text"], job.text, re.I) or re.search(r"intern|contract|temporary", (job.meta.get("commitment") or "") + (job.meta.get("employmentType") or ""), re.I):
        return None, "contract/intern/temporary"
    years, asked, snippet = experience_requirements(job)
    if years is not None and years > PROFILE["max_min_years"]:
        return None, f"{years}+ yrs asked"
    if stretch_title(job.title) and re.search(PROFILE["title"].get("exclude_level", r"(?!)"), re.sub(r"\s+", " ", job.title.lower())) \
            and years is None and asked is None:  # 'Software Engineer II–III' is also a level-II opening
        return None, "title level (III / 3) with no years stated"  # Google's 'Software Engineer III' asking 1-2 yrs stays
    if company.get("below_title") and re.search(company["below_title"], job.title, re.I):
        return None, f"pay below bar at this level ({company['pay_note']})"
    if company["pay"] == "below":
        return None, f"pay below bar ({company['pay_note']})"
    pay_lpa, pay_low = posted_pay(job.pay_posted) if job.pay_posted else posted_pay(job.text, free_text=True)
    if pay_lpa is not None and pay_lpa < PROFILE["min_pay_lpa"]:
        return None, f"posted pay {pay_lpa:.0f} LPA below bar"
    if pay_lpa is not None:
        pay_conf = "Overlap" if pay_low is not None and pay_low < PROFILE["min_pay_lpa"] else "Posted"
        amount = f"{pay_low:g}–{pay_lpa:g}" if pay_low else f"≥{pay_lpa:g}"
        pay_txt = f"{amount} ({pay_conf}: {job.pay_posted[:60] or 'JD'})"
        pay_lpa = pay_low or pay_lpa
    elif (manual := pay_checks.reviewed_salary(
            REVIEW_PAY if job.url in REVIEW_PAY.get("listings", {}) else PUBLIC_PAY,
            job, TODAY, PROFILE["min_pay_lpa"])):
        pay_conf, pay_lpa, upper, pay_txt = manual
        if upper < PROFILE["min_pay_lpa"]:
            return None, f"posted pay below bar ({pay_txt})"
    elif (role_pay := next((entry for entry in company.get("role_pay", [])
                            if entry["lower_lpa"] >= PROFILE["min_pay_lpa"]
                            and re.search(entry["title"], job.title, re.I)
                            and re.search(entry["location"], job.location, re.I)), None)) is not None:
        pay_conf, pay_txt = "Likely", f"Likely ≥{PROFILE['min_pay_lpa']:g} — {role_pay['note']}"
        pay_lpa = role_pay["lower_lpa"]
    elif company["pay"] == "unclear" and (verified := pay_checks.match(
            PAY_CHECKS, job.company, job.title, PROFILE["min_pay_lpa"], TODAY)):
        pay_conf, pay_txt = "Likely", "Likely — " + verified
    elif company["pay"] == "likely" and has_salary_data(company["pay_note"]):
        pay_conf, pay_txt = "Strong evidence", f"Strong — {company['pay_note']} (total comp, not fixed CTC)"
        pay_lpa = note_pay_lpa(company["pay_note"])
    elif company["pay"] == "likely":
        pay_conf, pay_txt = "Likely", f"Likely ≥20 — {company['pay_note']} (tier judgement, no direct data)"
        pay_lpa = note_pay_lpa(company["pay_note"])  # scored at a discount (pay_fraction); not shown as an estimate
    else:  # no evidence either way: goes to the leads file, not the shortlist
        pay_conf, pay_txt = "Unverified", f"Unverified — {company['pay_note']}"
    pay_frac = pay_fraction(pay_conf, pay_lpa)
    stale = job.posted is not None and (NOW - job.posted).days > max_age
    s_stack, hits, gaps = stack_score(job.text)
    parts = score_parts(s_stack, level_score(job.title, asked), pay_frac, company["quality"], fresh_score(job.posted, own_link=not job.meta.get("source", "").startswith("LinkedIn")))
    score = round(sum(parts.values()))
    return {
        "score": score,
        "company": job.company,
        "type": company["type"] + (f"; {company['funding']}" if company.get("funding") else ""),
        "title": TITLE_ID.sub("", job.title.strip()),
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


# Roles someone read in full where no rule can judge them (reviewed.json): the years really asked, or why the role is
# not development work, each with the sentence it rests on. Like pay evidence in tiers.json: looked up once, reused every run.
REVIEWED_FILE = ROOT / "reviewed.json"
REVIEWED = {r["url"]: r for r in json.loads(REVIEWED_FILE.read_text())["roles"]} if REVIEWED_FILE.exists() else {}
TITLE_ID = re.compile(r"\s*\|\s*[A-Z]{1,4}-\d{4}-\d{2,}\s*$|(?:_\d{3,}){2,}\s*$")  # 'SDE|NR-2026-0261' (Media.net), '…Kotak 811_0434_8147_1100743'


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
        if not p:
            return j
        meta = {k: v for k, v in p.meta.items() if k != "liveness"}
        if "min_years" in j.meta:
            meta["min_years"] = max(j.meta["min_years"], meta.get("min_years", 0))
        return dataclasses.replace(p, meta=meta)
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
    if is_li and "query_progress" in company:
        progress = company["query_progress"]
        jobs = [j for j in load_raw(company["name"])[0] if j.url in progress.get("urls", [])]
        def save_query(n, total):
            checkpoint(company, jobs, ctx)
            progress.update(done=n, total=total, urls=[j.url for j in jobs])
            write_atomic(company["progress_path"], json.dumps(progress))
        company["save_query"] = save_query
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
    if is_li and err and "query_progress" in company:
        checkpoint(company, jobs, ctx)
        print(f"{company['name']}: paused {err}", flush=True)
        return company["name"], err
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
        if len(updates) % 20 == 0:
            with LIVENESS_LOCK:
                saved = json.loads(LIVENESS_FILE.read_text()) if LIVENESS_FILE.exists() else {}
                saved.update(updates)
                write_atomic(LIVENESS_FILE, json.dumps(saved))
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
        if "query_progress" not in company:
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
    active = [n for n, act in activity.items() if act["leads"] or act["fitting"]]
    for name in active + sweep:
        if norm(name) not in tracked:
            tracked[norm(name)] = {"name": name, "type": "Discovered employer — add to tiers.json", "quality": 0,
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
    """Only a successful board with India coverage can replace a LinkedIn company search."""
    jobs, meta = load_raw(name)
    note = (meta or {}).get("note", "")
    return (not note or note.startswith("DetailsUnread")) and any(covers_india(j) for j in jobs)


def discovery_searches(known, state, max_age, slots):
    """Rotate recent LinkedIn employers without adding unreviewed names to the pay bank."""
    archive = OUT / "job-archive.json"
    if not slots or not archive.exists():
        return []
    cutoff = days_ago(max_age)
    titles = collections.defaultdict(set)
    best = {}
    for url, job in json.loads(archive.read_text()).items():
        if job.get("kind") not in ("lead", "shortlist") or job.get("source") != "LinkedIn (aggregator)":
            continue
        if not re.fullmatch(r"https://www\.linkedin\.com/jobs/view/\d+/?", url):
            continue
        seen = job.get("lastSeen", "")
        if not cutoff <= seen <= TODAY or not title_ok(job.get("title", "")):
            continue
        name = job.get("company", "").strip()
        key = norm(name)
        if not key or key in known or state.get(key) == TODAY:
            continue
        if len(name) > 120 or not name.isprintable() or re.search(r"[<>@]|://", name) or is_excluded_company(name):
            continue
        # A reposting agency can dominate the archive without representing a hiring team.
        if re.search(r"\b(?:talent|jobs|hire|recruit|staffing|test company\b)", name, re.I):
            continue
        titles[key].add(title_key(job["title"]))
        best[key] = max(best.get(key, ()), (job.get("score", 0), seen, -len(name), name))

    # Unsearched employers come first. Prefer high-scoring roles and distinct titles over repost volume.
    candidates = sorted(best, key=lambda k: (state.get(k, ""), -best[k][0], -len(titles[k]), k))
    result = []
    for key in candidates:
        if any(same_or_alias(key, k) for k in known):
            continue
        result.append(best[key][-1])
        if len(result) == slots:
            break
    return result


def build_context(args):
    companies = company_sources()
    excluded = [x.lower() for x in PROFILE["exclude_companies"]]
    companies = [c for c in companies if c["name"].lower() not in excluded]

    # Pay evidence gathered into tiers.json also applies to companies crawled from their own boards.
    evidence = {norm(c["name"]): c for c in TIERS["known"]}  # the bank is the record of pay research
    for c in companies:
        e = evidence.get(norm(c["name"]))
        if e:
            c.update({k: e[k] for k in ("pay", "pay_note", "below_title", "role_pay") if k in e})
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
    settings = PROFILE["linkedin"]["company_sweep"]
    budget = settings["deep_companies_per_run" if DEEP else "companies_per_run"]
    percent = max(0, min(100, settings.get("discovery_percent", 10)))
    discoveries = discovery_searches(direct | evidence.keys(), state, args.max_age, int(budget * percent / 100))
    pinned = [n for n in sweep if norm(n) in every]
    rotating = [n for n in sweep if norm(n) not in every]
    sweep = pinned + discoveries + rotating[:budget - len(discoveries)]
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


def reviewed_title(company, title, location, url):
    """Only waive the campus shorthand for an individually checked professional opening."""
    suffix = " (Early Careers)"
    if title.endswith(suffix):
        review = REVIEW_PAY.get("listings", {}).get(url, PUBLIC_PAY.get("listings", {}).get(url, {}))
        if (review.get("professional_entry") and review.get("company") == company
                and review.get("title") == title and review.get("location") == location
                and pay_checks.current(review.get("checked"), TODAY, 30)):
            return title.removesuffix(suffix)
    return title


def manual_records():
    records = {}
    for path in (ROOT / "manual-openings.json", OUT / "manual-openings.json"):
        if path.is_file():
            for row in json.loads(path.read_text()):
                if row.get("url"):
                    records[row["url"]] = row
    return records.values()


def manual_jobs(loaded, max_age):
    """Short-lived Wellfound reviews. Prefer live feeds for the same employer and role."""
    existing = {(pay_checks.key(j.company), title_key(j.title)) for _, jobs, _ in loaded
                for j in jobs if covers_india(j)}
    for r in manual_records():
        checked = r.get("checked")
        age = r.get("age_at_check")
        if (not pay_checks.current(checked, TODAY, 13) or type(age) is not int or age < 0
                or r.get("employment") != "Full Time" or not r.get("summary")
                or not re.fullmatch(r"https://wellfound\.com/jobs/[0-9]+-[a-z0-9-]+", r.get("url", ""))
                or not in_india(r.get("location", "")) or is_excluded_company(r["company"])
                or r.get("mode") not in ("remote", "hybrid", "onsite")):
            continue
        elapsed = (datetime.fromisoformat(TODAY) - datetime.fromisoformat(checked)).days
        if age + elapsed > max_age:
            continue
        key = pay_checks.key(r["company"]), title_key(r["title"])
        if key in existing:
            continue
        existing.add(key)
        salary = ""
        if r.get("low_lpa") is not None and r.get("high_lpa") is not None:
            low, high = r["low_lpa"], r["high_lpa"]
            if all(type(x) in (int, float) for x in (low, high)) and 1 <= low <= high <= 500:
                salary = f"₹{low:g}–{high:g} LPA"
        yield Job(r["company"], r["title"], r["location"], r["url"], parse_ts(days_ago(age + elapsed)),
                  r["summary"], remote=r["mode"] == "remote", pay_posted=salary,
                  meta={"source": "Wellfound (manual)", "workplaceType": r["mode"],
                        "liveness": f"Checked {checked}. Posting or repost date estimated from displayed age."})


def remote_jobs(loaded, max_age):
    """Add fresh, described India roles only when an existing feed does not already cover the title."""
    path = OUT / "remote-candidates.json"
    if not path.exists():
        return
    data = json.loads(path.read_text())
    if data["date"] != TODAY:
        return
    existing = {(norm(j.company), title_key(j.title)) for _, jobs, _ in loaded
                for j in jobs if covers_india(j)}
    for r in data["jobs"]:
        if (not r.get("text", "").strip() or not days_ago(max_age) <= r["posted"] <= TODAY < r["expires"]
                or not r["url"].startswith("https://") or not r["source"].startswith("https://himalayas.app/")
                or is_excluded_company(r["company"]) or re.search(r"\b(?:China|USA|UK only|US only)\b", r["title"], re.I)
                or (norm(r["company"]), title_key(r["title"])) in existing):
            continue
        yield Job(r["company"], r["title"], "India (Remote)", r["url"], parse_ts(r["posted"]),
                  r["text"], remote=True, pay_posted=r["salary"], meta={"source": "Himalayas"})


def _evaluate_all(ctx, quiet=False):
    companies, lookup, direct = ctx["companies"], ctx["lookup"], ctx["direct"]

    def resolve(name):
        n = norm(name)
        hit = lookup.get(n) or next((v for k, v in lookup.items() if same_or_alias(n, k)), None)
        if hit and hit.get("alias_of"):  # the same employer under another name (tiers.json: Everpure = Pure Storage)
            hit = lookup.get(norm(hit["alias_of"]), hit)
        return hit or {"name": name, "type": "Unknown — check stage/funding", "quality": 8, "pay": "unclear",
                       "pay_note": "company not in tiers.json"}

    ctx["boards"]["titles"] = titles = board_titles_now(companies)  # boards may have just been re-crawled
    keep, leads, rejected, errors, seen_urls = [], [], [], [], set()
    title_rejects = []  # kept apart: title drops are many, but an audit must be able to see them
    activity = collections.defaultdict(lambda: {"seen": 0, "fitting": 0, "leads": 0})
    raw_counts, raw_urls, notes = {}, set(), {}  # for the changes report
    loaded = [(source, *load_raw(source["name"])) for source in companies]
    supplemental = list(remote_jobs(loaded, ctx["max_age"]))
    if supplemental:
        loaded.append(({"name": "Himalayas India", "ats": "himalayas"}, supplemental, None))
    manual = list(manual_jobs(loaded, ctx["max_age"]))
    if manual:
        loaded.append(({"name": "Wellfound reviews", "ats": "manual"}, manual, None))
    # A LinkedIn posting can be in both LinkedIn files, once with its description and once without (the search pass
    # was rate-limited): the fuller copy is the one judged, whichever file comes first.
    best = {}
    for _, jobs, _ in loaded:
        for job in jobs:
            if job.url not in best or len(job.text or "") > len(best[job.url].text or ""):
                best[job.url] = job
    for source, jobs, meta in loaded:
        raw_counts[source["name"]] = len(jobs)
        raw_urls.update(j.url for j in jobs)
        notes[source["name"]] = (meta or {}).get("note", "")
        if meta and meta.get("note"):
            errors.append(f"{source['name']}: {meta['note']} (fetched {meta['fetched_at']})")
        for job in jobs:
            if job.url in seen_urls or best[job.url] is not job or not india_eligible(job):
                continue
            seen_urls.add(job.url)
            company = source
            if source["ats"] in ("himalayas", "manual"):
                company = lookup.get(norm(job.company))
                if not company or pay_checks.key(company["name"]) != pay_checks.key(job.company):
                    company = dict(name=job.company, type="Remote" if source["ats"] == "himalayas" else "Startup",
                                   quality=8, pay="unclear", pay_note="Verify compensation")
            elif source["ats"] == "linkedin":
                company = resolve(job.company)
                if on_own_board(titles, company["name"], job.company, title=job.title) or is_excluded_company(job.company):
                    continue  # the company's own board lists this role, or a services/staffing firm
            row, why = evaluate(job, company, ctx["max_age"])
            if row and source["ats"] == "linkedin" and (norm(job.company) == norm(company["name"]) or lookup.get(norm(job.company), {}).get("alias_of")):
                row["company"] = company["name"]  # one spelling per employer ('JPMorganChase', 'apna'); a sub-brand keeps its own name
            act = activity[company["name"] if company.get("pay") != "unclear" or norm(company["name"]) in lookup else job.company]
            act["seen"] += 1
            act["fitting"] += bool(row) and row["pay_conf"] != "Unverified"
            act["leads"] += bool(row) and row["pay_conf"] == "Unverified"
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
    # One row per requisition text. Postings merge when the same description sits under the same title in the same place,
    # whatever company name is on it (a repost, HPE / Juniper listing one req twice, a LinkedIn copy). Until 30 Nov 2026
    # the key was company + title + place, which folded 27 different Cisco 'Software Engineer' jobs (asks from 0 to 3
    # years) into one row. Without a readable description: same company, title, place and years asked.
    groups = {}
    for r in keep:
        title, fp = re.sub(r"\W+", " ", r["title"].lower()).strip(), description_key(best[r["url"]])
        key = (title, r["location"], fp) if fp else (r["company"], title, r["location"], r["exp_asked"])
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
    for r in keep + leads:  # a row is new when none of its links was seen before today (the head of a group can change)
        links = [r["url"], *r.get("other_links", "").split()]
        for u in links:
            first_seen.setdefault(u, stamp)
        r["new"] = "NEW" if min(first_seen[u] for u in links) == stamp and len(set(first_seen.values())) > 1 else ""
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
        md.append(f"| {i} | {r['company']} | {r['type']} | {r['title'].replace('|', '/')}{f" ({r['reqs']} reqs)" if r['reqs'] > 1 else ""} {r['new']} | {r['location']} | {r['exp_asked']} | {r['pay']} | {r['stack']} | {r['score']} | {r['gaps']} | [link]({r['url']}) | {r['posted']} |")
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
    build_dashboard.main(postings=best)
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
