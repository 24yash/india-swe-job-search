"""New job sources and careers-site discovery, with fixtures (no network).

Usage: python3 tests/test_sources.py <path to the job-search folder>
Covers the Oracle, Rippling and Eightfold readers, the portals/ readers (generic links, Juspay, Goldman, Uber,
Apple, Urban Company, ShareChat, sitemap, Jibe, Keka, Zoho Recruit, Kula), board recognition in URLs/pages, and find_careers helpers (bounded link parsing,
company check for guessed domains, careers-page candidates).
"""
import dataclasses
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl  # noqa: E402
import discover_ats as da  # noqa: E402
import find_careers as fc  # noqa: E402
import portals  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


catalog = json.loads((crawl.ROOT / "companies.json").read_text())["companies"]
boards = [c for c in catalog if c["ats"] in {"ashby", "greenhouse", "lever"}]
check("each source owns a distinct cache file", len({crawl.raw_path(c["name"]) for c in catalog}) == len(catalog))
check("source names are unique after employer normalization", len({crawl.norm(c["name"]) for c in catalog}) == len(catalog))
check("no duplicate hosted boards under alternate names",
      len({(c["ats"], c.get("region", ""), c["slug"].casefold()) for c in boards}) == len(boards))
check("hosted boards have slugs, pay evidence fields and valid quality scores",
      all(c["slug"].strip() and c["pay"] in {"likely", "unclear", "below"}
          and (c["pay"] == "unclear" or c["pay_note"].strip()) and 0 <= c["quality"] <= 15 for c in boards))
abnormal = next(c for c in boards if c["name"] == "Abnormal AI")
check("Abnormal AI uses the new Ashby board and keeps its original cache key",
      (abnormal["ats"], abnormal["slug"]) == ("ashby", "Abnormal.ai"))


class FakeResponse:
    def __init__(self, text="", data=None):
        self.text, self._data, self.status_code, self.ok = text, data, 200, True

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


def route(table):
    """get/post replacement: the first table key contained in the URL (+ params) decides the response."""
    def call(url, *a, **kw):
        key = url + " " + json.dumps(kw.get("params") or {}) + " " + json.dumps(a[0] if a else kw.get("json") or {})
        for k, v in table.items():
            if k in key:
                v = v(key) if callable(v) else v
                if isinstance(v, Exception):
                    raise v
                return v
        raise crawl.requests.RequestException(f"no fixture for {url}")
    return call


def patched(table, raw=False):
    """Point crawl.get/post (JSON) and crawl.SESSION.get/post (responses) at fixtures."""
    j = route(table)
    crawl.get = lambda url, **kw: j(url, **kw)
    crawl.post = lambda url, body, **kw: j(url, body, **kw)
    crawl.SESSION = SimpleNamespace(get=lambda url, **kw: FakeResponse(text=j(url, **kw)) if raw else FakeResponse(data=j(url, **kw)),
                                    post=lambda url, **kw: FakeResponse(data=j(url, **kw)))


real_get, real_post, real_session = crawl.get, crawl.post, crawl.SESSION

# --- Oracle Recruiting Cloud ---------------------------------------------------------------------------
page = {"items": [{"requisitionList": [
    {"Id": "1", "Title": "Software Engineer II - Java", "PrimaryLocation": "Bengaluru, Karnataka, India", "PostedDate": "2026-11-01", "secondaryLocations": []},
    {"Id": "2", "Title": "Software Engineer II - Java", "PrimaryLocation": "Plano, TX, United States", "PostedDate": "2026-11-01", "secondaryLocations": []},
    {"Id": "3", "Title": "Lead Software Engineer", "PrimaryLocation": "Mumbai, India", "PostedDate": "2026-11-01", "secondaryLocations": []},
    {"Id": "4", "Title": "Software Engineer II - Python", "PrimaryLocation": "Plano, TX", "PostedDate": "2026-11-01",
     "secondaryLocations": [{"Name": "Hyderabad, Telangana, India"}]}]}]}
details = {"items": [{"ExternalDescriptionStr": "<p>2+ years of applied experience in Java</p>", "ExternalPostedStartDate": "2026-11-01T06:00:00+00:00"}]}
def _gone():
    r = crawl.requests.Response()
    r.status_code = 404
    return crawl.requests.HTTPError("404", response=r)


patched({"recruitingCEJobRequisitionDetails": lambda k: _gone() if 'Id=\\"4\\"' in k else details,
         "recruitingCEJobRequisitions": page})
jobs = list(crawl.oracle({"name": "JPMorgan", "host": "jpmc.fa.oraclecloud.com", "site": "CX_1001"}))
check("oracle: India + fitting title only, secondary locations count, a 404 detail skips just that job",
      [j.title for j in jobs] == ["Software Engineer II - Java"], [j.title for j in jobs])
patched({"recruitingCEJobRequisitionDetails": lambda k: crawl.requests.RequestException("reset") if 'Id=\\"4\\"' in k else details,
         "recruitingCEJobRequisitions": page})
got, oerr = [], None
try:
    for j in crawl.oracle({"name": "JPMorgan", "host": "jpmc.fa.oraclecloud.com", "site": "CX_1001"}):
        got.append(j)
except RuntimeError as e:
    oerr = e
check("oracle: a non-404 detail failure keeps the posting (unread) and marks the read failed",
      len(got) == 2 and got[1].meta.get("detail") == "unread" and "detail call failed" in str(oerr), ([j.title for j in got], repr(oerr)))
check("oracle: link is the company's own careers page", jobs and jobs[0].url.endswith("/sites/CX_1001/job/1"))

# --- Rippling ------------------------------------------------------------------------------------------
patched({"/jobs/u1": {"description": {"company": "<p>About</p>", "role": "<p>1-3 years of experience</p>"}, "workLocations": ["Bengaluru, India"],
                      "createdOn": "2026-10-30T10:00:00Z", "payRangeDetails": [{"currency": "INR", "rangeStart": 2500000, "rangeEnd": 3500000}],
                      "employmentType": {"label": "SALARIED_FT"}},
         "/jobs": [{"uuid": "u1", "name": "Software Engineer", "url": "https://ats.rippling.com/x/jobs/u1", "workLocation": {"label": "Bengaluru, India"}},
                   {"uuid": "u2", "name": "Software Engineer", "url": "https://ats.rippling.com/x/jobs/u2", "workLocation": {"label": "Austin, TX"}}]})
jobs = list(crawl.rippling({"name": "X", "slug": "x"}))
check("rippling: India only, description parts joined, INR range posted",
      len(jobs) == 1 and "1-3 years" in jobs[0].text and crawl.posted_pay(jobs[0].pay_posted) == (35, 25), jobs and (jobs[0].text, jobs[0].pay_posted))

# --- Eightfold (and Microsoft through it) ---------------------------------------------------------------
patched({"position_details": {"data": {"jobDescription": "<p>2+ years</p>", "publicUrl": "https://careers.qualcomm.com/careers/job/9"}},
         "/api/pcsx/search": lambda k: {"data": {"positions": [{"id": 9, "name": "Software Engineer", "locations": ["Bengaluru, India"], "postedTs": 1793000000}]
                                                  if '"start": 0' in k and '"software engineer"' in k else []}},
         "/careers?domain": {}})
crawl.time = SimpleNamespace(sleep=lambda s: None, time=time.time)
jobs = list(crawl.eightfold({"name": "Qualcomm", "host": "careers.qualcomm.com", "domain": "qualcomm.com"}))
check("eightfold: reads search + details for the given host/domain", len(jobs) == 1 and jobs[0].url.endswith("/job/9"))
patched({"/api/apply/v2/jobs/7": {"job_description": "<p>1-3 years of Java</p>"},
         "/api/apply/v2/jobs/8": _gone(),
         "/api/apply/v2/jobs": lambda k: {"positions": [
             {"id": 7, "name": "Software Engineer", "locations": ["Mumbai,India"], "t_create": 1793000000, "canonicalPositionUrl": "https://n.example/job/7"},
             {"id": 8, "name": "Software Engineer", "locations": ["Mumbai,India"], "t_create": 1793000000},
             {"id": 9, "name": "Publicity Manager - India", "locations": ["Mumbai,India"]}] if '"start": 0' in k else []}})
jobs = list(crawl.eightfold({"name": "Netflix", "host": "explore.jobs.netflix.net", "domain": "netflix.com", "api": "v2"}))
check("eightfold v2 (Netflix): India list, fitting titles only, description from the detail call, closed detail skipped",
      [(j.url, j.text.strip()) for j in jobs] == [("https://n.example/job/7", "1-3 years of Java")], [(j.url, j.text) for j in jobs])
check("microsoft still works through the eightfold reader", "microsoft" in crawl.FETCHERS and "eightfold" in crawl.FETCHERS and "portal" in crawl.FETCHERS)

# --- portals: generic links reader ----------------------------------------------------------------------
listing = ('<a class="job" href="/careers/software-engineer-7001"><svg><title>icon</title></svg><span class="job-display-name">Software Engineer</span>'
           '<span>: We are looking for a developer</span></a>'
           '<a href="/careers/senior-member-7002"><span class="job-name">Senior Staff Engineer</span></a>'
           '<a href="/careers/backend-developer-7003">Backend Developer   Multiple Locations</a>'
           '<a href="/careers/platform-engineer-7004"><svg viewBox="0 0 1 1"><title>icon</title></svg>Platform Engineer</a>')
patched({"/careers/software-engineer-7001": "<main>Location: Hyderabad. 1+ years of experience in Java.</main>",
         "/careers/platform-engineer-7004": "<main>Location: Pune. 2+ years.</main>",
         "/careers/backend-developer-7003": "<main>Location: London. 2+ years.</main>",
         "/careers": listing}, raw=True)
cfg = {"name": "Acme", "ats": "portal", "portal": "links", "list_urls": ["https://acme.com/careers"], "job_link": r"/careers/[a-z0-9-]+-\d+"}
jobs = list(crawl.portal(cfg))
check("links: title from the name element (svg icon ignored), senior skipped, non-India detail dropped",
      sorted((j.title, j.location) for j in jobs) == [("Platform Engineer", "Pune, India"), ("Software Engineer", "Hyderabad, India")],
      [(j.title, j.location) for j in jobs])
jobs = list(crawl.portal(cfg | {"location": "India"}))
check("links: configured location used only when the detail names no Indian city",
      sorted(j.location for j in jobs) == ["Hyderabad, India", "India", "Pune, India"], [j.location for j in jobs])
patched({"/careers": '<a href="/careers/x-1">x' * 20000 + "<div>" * 100000}, raw=True)
t = time.time()
list(crawl.portal(cfg))
check("links: an unclosed <a> on a huge page doesn't hang the reader", time.time() - t < 3, f"{time.time() - t:.1f}s")

# --- portals: Juspay, Goldman, Uber, Apple, Urban Company -----------------------------------------------
patched({"careerJobOpening": {"allJobs": [
    {"job_id": "BE1", "job_title": "Software Development Engineer Backend", "job_location": "Bangalore", "opening_status": "True", "experience_year": "1",
     "job_description_career": "Build payments", "job_type": "Full-Time"},
    {"job_id": "BE2", "job_title": "Software Development Engineer Backend", "job_location": "Bangalore", "opening_status": "False", "experience_year": "1"},
    {"job_id": "BR1", "job_title": "Software Development Engineer", "job_location": "São Paulo", "opening_status": "True", "experience_year": "1"}]}})
jobs = list(portals.fetch({"name": "Juspay", "portal": "juspay"}, crawl))
check("juspay: open India roles only, years asked readable by the experience parser",
      len(jobs) == 1 and crawl.min_experience(jobs[0].text)[0] == 1 and jobs[0].url.endswith("job=BE1"), [j.url for j in jobs])

role = {"descriptionHtml": "<p>1+ years</p>", "compensation": {}}
patched({"graphql": lambda k: {"role": role} if "GetRoleById" in k else {"roleSearch": {"items": [
    {"roleId": "1_GS", "corporateTitle": "Analyst", "jobTitle": "Tax - Tax Engineering - Analyst - Bengaluru", "jobFunction": "Software Engineering",
     "status": "POSTED", "locations": [{"city": "Bengaluru", "country": "India"}], "externalSource": {"sourceId": "1"}},
    {"roleId": "2_GS", "corporateTitle": "Vice President", "jobTitle": "Core-Bengaluru-Vice President-Software Engineering", "jobFunction": "Software Engineering",
     "status": "POSTED", "locations": [{"city": "Bengaluru", "country": "India"}], "externalSource": {"sourceId": "2"}},
    {"roleId": "3_GS", "corporateTitle": "Associate", "jobTitle": "HCM-Hyderabad-Associate-HRIS", "jobFunction": "HRIS",
     "status": "POSTED", "locations": [{"city": "Hyderabad", "country": "India"}], "externalSource": {"sourceId": "3"}}]}}})
crawl.SESSION = SimpleNamespace(post=lambda url, **kw: FakeResponse(data={"data": route({"graphql": lambda k: {"role": role} if "GetRoleById" in k else
                                                                                           crawl.get("graphql " + k)})(url, kw["json"])}))
jobs = list(portals.fetch({"name": "Goldman Sachs", "portal": "goldman"}, crawl))
check("goldman: analyst/associate software roles only; Goldman's title kept, function added when the title doesn't say it",
      [j.title for j in jobs] == ["Tax - Tax Engineering - Analyst - Bengaluru (Software Engineering)"] and crawl.title_ok(jobs[0].title),
      [j.title for j in jobs])

patched({"jobs.uber.com": lambda k: {"totalPages": 1, "jobs": [
    {"Id": 1, "Title": "Software Engineer II", "Locations": [{"City": "Bengaluru", "Region": "Karnataka", "Country": "India"}],
     "Urls": [{"Url": "/en/jobs/1/", "IsDefault": True}], "Description": "2+ years", "DisplayDate": "2026-11-01T00:00:00Z"},
    {"Id": 2, "Title": "Software Engineer II", "Locations": [{"City": "Seattle", "Country": "United States"}], "Urls": []}]}})
jobs = list(portals.fetch({"name": "Uber", "portal": "uber"}, crawl))
check("uber: India roles once across keywords", [j.url for j in jobs] == ["https://jobs.uber.com/en/jobs/1/"], [j.url for j in jobs])


def hydration(obj):
    return 'window.__staticRouterHydrationData = JSON.parse(' + json.dumps(json.dumps(obj)) + ');'


search = {"loaderData": {"search": {"searchResults": [{"positionId": "200", "postingTitle": "Software Engineer - Java", "transformedPostingTitle": "se-java",
                                                       "postDateInGMT": "2026-11-01T00:00:00Z", "locations": [{"countryName": "India"}]}]}}}
detail = {"loaderData": {"jobDetails": {"jobsData": {"description": "3+ years", "locations": [{"city": "Hyderabad", "stateProvince": "Telangana", "countryName": "India"}]}}}}
patched({"/details/200": hydration(detail), "page=1": hydration(search), "/search": hydration({"loaderData": {"search": {"searchResults": []}}})}, raw=True)
jobs = list(portals.fetch({"name": "Apple", "portal": "apple"}, crawl))
check("apple: embedded page data parsed; city from the job detail", [(j.title, j.location) for j in jobs] == [("Software Engineer - Java", "Hyderabad, Telangana, India")],
      [(j.title, j.location) for j in jobs])

patched({"getAllJobs": {"jobs": [{"job_id": "a", "job_title": "Backend Engineer", "location": ["Bangalore, Karnataka, India"], "job_description": "<p>2+ years</p>"},
                                 {"job_id": "b", "job_title": "Category Manager", "location": ["Bangalore, Karnataka, India"]}]}})
jobs = list(portals.fetch({"name": "Urban Company", "portal": "urbancompany"}, crawl))
check("urban company: fitting titles only", [j.url for j in jobs] == ["https://careers.urbancompany.com/jobDetail?id=a"])

patched({"careersList": {"data": {"hasNext": False, "careersList": [{"title": "Engineering", "data": [
    {"requisitionId": 7, "requisitionTitle": "Software Engineer - Backend", "officeLocationNames": ["Bangalore"], "yrsOfExpMin": 1, "yrsOfExpMax": 3,
     "createdDate": 1793000000000, "employmentType": "full time"},
    {"requisitionId": 8, "requisitionTitle": "AI Video Editor", "officeLocationNames": ["India"], "yrsOfExpMin": 0, "yrsOfExpMax": 2}]}]}}})
jobs = list(portals.fetch({"name": "ShareChat", "portal": "sharechat"}, crawl))
check("sharechat: fitting titles, years asked readable, link opens the MyNextHire job page",
      len(jobs) == 1 and crawl.min_experience(jobs[0].text)[0] == 1 and "mynexthire.com/employer/jobs" in jobs[0].url and jobs[0].posted is not None)

# --- sitemap + JobPosting, Jibe, Keka, Zoho Recruit, Kula -----------------------------------------------
def ld(title, city, country="India", posted="2026-11-01", until=None):
    jp = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "datePosted": posted, "description": "<p>2+ years of Java</p>",
          "jobLocation": {"@type": "Place", "address": {"addressLocality": city, "addressCountry": country}}}
    if until:
        jp["validThrough"] = until
    return f'<html><script type="application/ld+json">{json.dumps(jp)}</script></html>'


smap = ("<urlset>"
        "<url><loc>https://careers.acme.com/job/bengaluru/software-engineer-ii/1</loc><lastmod>2026-11-01</lastmod></url>"
        "<url><loc>https://careers.acme.com/job/bengaluru/senior-software-engineer/2</loc><lastmod>2026-11-02</lastmod></url>"
        "<url><loc>https://careers.acme.com/job/austin/software-engineer/3</loc><lastmod>2026-11-03</lastmod></url>"
        "<url><loc>https://careers.acme.com/job/pune/backend-developer/4</loc><lastmod>2026-11-04</lastmod></url>"
        "<url><loc>https://careers.acme.com/job/pune/sales-manager/5</loc><lastmod>2026-11-05</lastmod></url>"
        "<url><loc>https://careers.acme.com/about-us</loc></url></urlset>")
calls = []


def sm_route(k):
    calls.append(k)
    return None


patched({"robots.txt": "User-agent: *\nDisallow: /job/pune/backend-developer\nSitemap: https://careers.acme.com/jobs-sitemap.xml",
         "jobs-sitemap.xml": smap, "sitemap.xml": "", "sitemal.xml": "",
         "/job/bengaluru/software-engineer-ii/1": ld("Software Engineer II", "Bengaluru"),
         "/job/austin/software-engineer/3": ld("Software Engineer", "Austin", "United States"),
         "/job/bengaluru/senior-software-engineer/2": ld("Senior Software Engineer", "Bengaluru")}, raw=True)
crawl.SESSION.headers = {"User-Agent": "test"}
_sess_get = crawl.SESSION.get
crawl.SESSION.get = lambda url, **kw: (calls.append(url), SimpleNamespace(status_code=200, content=_sess_get(url).text.encode(), text=_sess_get(url).text))[1]
jobs = list(portals.fetch({"name": "Acme", "portal": "sitemap", "host": "careers.acme.com"}, crawl))
check("sitemap: software roles in India from JobPosting data; senior URLs, non-software URLs and other countries skipped",
      [(j.title, j.location) for j in jobs] == [("Software Engineer II", "Bengaluru, India")], [(j.title, j.location) for j in jobs])
check("sitemap: robots.txt-disallowed job pages are never fetched", not any("backend-developer" in u for u in calls))
check("sitemap: senior and non-software job pages aren't fetched at all (filtered by URL first)",
      not any("senior-software" in u or "sales-manager" in u for u in calls))
patched({"robots.txt": "", "jobs-sitemap.xml": smap.replace("<url><loc>https://careers.acme.com/job/austin/software-engineer/3</loc><lastmod>2026-11-03</lastmod></url>", ""),
         "sitemap.xml": "", "sitemal.xml": "", "/job/pune/backend-developer/4": ld("Backend Developer", "Pune", until="2026-01-01T00:00:00Z"),
         "/job/bengaluru/software-engineer-ii/1": ld("Software Engineer II", "Bengaluru")}, raw=True)
crawl.SESSION.headers = {"User-Agent": "test"}
_sess_get2 = crawl.SESSION.get
crawl.SESSION.get = lambda url, **kw: SimpleNamespace(status_code=200, content=_sess_get2(url).text.encode(), text=_sess_get2(url).text)
jobs = list(portals.fetch({"name": "Acme", "portal": "sitemap", "host": "careers.acme.com", "sitemaps": ["https://careers.acme.com/jobs-sitemap.xml"]}, crawl))
check("sitemap: a job whose closing date (validThrough) has passed is dropped", [j.title for j in jobs] == ["Software Engineer II"], [j.title for j in jobs])
# a job page that fails this run keeps the last read's posting (unread) and the read ends as DetailsUnread
prev_job = crawl.Job("Acme", "Software Engineer II", "Bengaluru, India", "https://careers.acme.com/job/bengaluru/software-engineer-ii/1", None, "2+ years of Java")
patched({"robots.txt": "", "jobs-sitemap.xml": smap, "sitemap.xml": "", "sitemal.xml": "",
         "/job/bengaluru/software-engineer-ii/1": crawl.requests.RequestException("reset")}, raw=True)
crawl.SESSION.headers = {"User-Agent": "test"}
_sess_get3 = crawl.SESSION.get
crawl.SESSION.get = lambda url, **kw: SimpleNamespace(status_code=200, content=_sess_get3(url).text.encode(), text=_sess_get3(url).text)
_load_raw = crawl.load_raw
crawl.load_raw = lambda name: ([prev_job], {}) if name == "Acme" else ([], None)
got, serr = [], None
try:
    for j in portals.fetch({"name": "Acme", "portal": "sitemap", "host": "careers.acme.com", "sitemaps": ["https://careers.acme.com/jobs-sitemap.xml"]}, crawl):
        got.append(j)
except crawl.DetailsUnread as e:
    serr = e
crawl.load_raw = _load_raw
check("sitemap: an unreadable job page keeps the last read's posting (unread) and the read ends as DetailsUnread",
      [j.url for j in got] == [prev_job.url] and got[0].meta.get("detail") == "unread" and got[0].text == prev_job.text and serr is not None,
      ([(j.url, j.meta) for j in got], repr(serr)))

from portals.sitemap import place
check("sitemap: addresses given as a list (Gartner) or missing don't crash",
      place({"jobLocation": [{"address": [{"addressLocality": "Gurugram", "addressCountry": "IN"}]}, None, {"address": None}]}) == ["Gurugram, IN"])

patched({"/api/jobs": lambda k: {"jobs": [{"data": {"req_id": "1", "slug": "1", "title": "Software Engineer", "country": "India", "city": "Bengaluru",
                                                    "posted_date": "2026-11-01T00:00:00+0000", "description": "1+ years"}},
                                          {"data": {"req_id": "2", "slug": "2", "title": "Software Engineer", "country": "Canada", "city": "Markham"}}]}
         if '"page": 1' in k else {"jobs": []}})
jobs = list(portals.fetch({"name": "AMD", "portal": "jibe", "host": "careers.amd.com"}, crawl))
check("jibe: India roles once across keywords, link to the job page", [j.url for j in jobs] == ["https://careers.amd.com/jobs/1?lang=en-us"], [j.url for j in jobs])

patched({"keka.com": [{"id": "9", "title": "Software Engineer", "description": "<p>Build</p>", "experience": "1 - 3 years",
                       "jobLocations": [{"city": "Bengaluru", "state": "Karnataka", "countryName": "India", "countryCode": "IN"}], "publishedOn": "2026-11-01T00:00:00Z"},
                      {"id": "10", "title": "Software Engineer", "jobLocations": [{"city": "Berlin", "countryName": "Germany", "countryCode": "DE"}]}]})
jobs = list(portals.fetch({"name": "Wingify", "portal": "keka", "slug": "wingify"}, crawl))
check("keka: India roles with years asked readable", len(jobs) == 1 and crawl.min_experience(jobs[0].text)[0] == 1 and jobs[0].url.endswith("/jobdetails/9"))

zjobs = [{"id": "5", "Posting_Title": "SDE -1", "City": "Noida", "Country": "India", "Publish": "True", "Work_Experience": "1-3 year"},
         {"id": "6", "Posting_Title": "SDE -1", "City": "Noida", "Country": "India", "Publish": "False"}]
zpage = '<input type="hidden" value="' + json.dumps(zjobs).replace('"', "&#34;") + '" id="jobs">'
patched({"zohorecruit.in/careers": zpage}, raw=True)
jobs = list(portals.fetch({"name": "GfG", "portal": "zohorecruit", "slug": "geeksforgeeks", "tld": "in"}, crawl))
check("zoho recruit: published India roles from the embedded list, years readable",
      len(jobs) == 1 and crawl.min_experience(jobs[0].text)[0] == 1 and jobs[0].url.endswith("/jobs/Careers/5"), [(j.title, j.text) for j in jobs])
patched({"zohorecruit.in/careers": '<input type="hidden" value="[]" id="jobs">'}, raw=True)
empty_ok = list(portals.fetch({"name": "GfG", "portal": "zohorecruit", "slug": "geeksforgeeks", "tld": "in"}, crawl)) == []
patched({"zohorecruit.in/careers": "<html>Maintenance</html>"}, raw=True)
try:
    list(portals.fetch({"name": "GfG", "portal": "zohorecruit", "slug": "geeksforgeeks", "tld": "in"}, crawl))
    raised = False
except ValueError:
    raised = True
check("zoho recruit: an empty list is 'no openings', a page without the jobs field is a failed read", empty_ok and raised)

patched({"/slice/1-sde-2-data-platform": ld("SDE 2 - Data Platform", "Bengaluru"),
         "careers.kula.ai/slice?jobs=true": '<a href="/slice/1-sde-2-data-platform?jobs=true">Apply Now</a><a href="/slice/2-fraud-analyst?jobs=true">Apply Now</a>'}, raw=True)
jobs = list(portals.fetch({"name": "Slice", "portal": "kula", "slug": "slice"}, crawl))
patched({"/JobDetail/Software-Development-Engineer-II/216221": ld("Software Development Engineer II", "Bengaluru"),
         "SearchJobs": '<a href="https://careers.tesco.com/en_GB/careers/JobDetail/Software-Development-Engineer-II/216221">Read more</a>'
                       '<a href="https://careers.tesco.com/en_GB/careers/JobDetail/Store-Colleague/216222">Read more</a>'}, raw=True)
tesco = list(portals.fetch({"name": "Tesco", "portal": "links", "title_from_url": True, "job_link": r"https://careers\.tesco\.com/en_GB/careers/JobDetail/[^/\"]+/\d+",
                            "list_urls": ["https://careers.tesco.com/en_GB/careers/SearchJobs/software"]}, crawl))
check("links: URL titles skip a trailing numeric id (Avature: .../Title-Words/216221)", [j.title for j in tesco] == ["Software Development Engineer II"],
      [j.title for j in tesco])
check("kula: titles from the URL when links say 'Apply Now'; details from the job page's JobPosting data",
      [(j.title, j.location) for j in jobs] == [("SDE 2 - Data Platform", "Bengaluru, India")], [(j.title, j.location) for j in jobs])

crawl.get, crawl.post, crawl.SESSION = real_get, real_post, real_session

company = {"name": "Acme", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "Levels.fyi India SE1 25 LPA"}
nulls = crawl.Job("Acme", "Software Engineer", "Bengaluru, India", "u", None, "2+ years", meta={"commitment": None, "employmentType": None})
try:
    row, _ = crawl.evaluate(nulls, company, 30)
    check("evaluate copes with empty (null) schedule/employment-type fields from a feed", row is not None)
except TypeError as e:
    check("evaluate copes with empty (null) schedule/employment-type fields from a feed", False, str(e))

# --- board recognition and discovery helpers ------------------------------------------------------------
refs = da.boards_in("https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs "
                    "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/jobsearch "
                    "ats.rippling.com/thoughtspot/jobs/123 aexp.eightfold.ai/careers jobs.gem.com/promptql")
check("boards_in: Oracle (with and without region), Rippling, Eightfold, Gem",
      set(refs) == {("oracle", ("jpmc.fa.oraclecloud.com", "CX_1001")), ("oracle", ("eeho.fa.us2.oraclecloud.com", "jobsearch")),
                    ("rippling", "thoughtspot"), ("eightfold", "aexp"), ("gem", "promptql")}, refs)
blob = "a1b2c3d4" * 120000  # a long base64-like run, as embedded in many careers pages
t = time.time()
da.boards_in(blob + " https://acme.keka.com/careers")
check("boards_in: Oracle tenant hosts with hyphens (Akamai) are matched whole",
      ("oracle", ("fa-extu-saasfaprod1.fa.ocs.oraclecloud.com", "CX_1")) in da.boards_in(
          "https://fa-extu-saasfaprod1.fa.ocs.oraclecloud.com/hcmRestApi/CandidateExperience/en/siteSettings/CX_1"))
check("boards_in stays fast on long alphanumeric runs (unbounded subdomain patterns went quadratic)", time.time() - t < 2, f"{time.time() - t:.1f}s")
check("guessed domain accepted only when the page names the company",
      fc.names_company("Urban Company", "<title>Urban Company | Home services</title>") and not fc.names_company("Urban Company", "<title>Parked domain</title>"))
cands = fc.careers_candidates("https://www.acme.com/", '<a href="/about/careers">Careers</a><a href="https://www.linkedin.com/company/acme/jobs">Jobs</a>')
check("careers candidates: homepage careers link first, usual paths after, social/aggregator links dropped",
      cands[0] == "https://www.acme.com/about/careers" and "https://careers.acme.com" in cands and not any("linkedin" in c for c in cands), cands)
t = time.time()
slow_page = '<a href="x">x' * 20000 + "<div>" * 100000  # the old unbounded pattern took ~70 s on this
fc.job_links("https://x.com", slow_page)
fc.careers_candidates("https://x.com", slow_page)
check("find_careers: bounded link parsing on a pathological page", time.time() - t < 2, f"{time.time() - t:.1f}s")
check("VC portfolio pages and aggregators are not taken as a company's own careers page",
      fc.not_own("https://careers.peakxv.com/jobs/trell") and fc.not_own("https://cutshort.io/company/x") and fc.not_own("https://x.com/acme"))
check("domains merely ending in 'x.com' are not mistaken for x.com (netflix.com, dropbox.com, nutanix.com were rejected)",
      not any(fc.not_own(u) for u in ("https://jobs.netflix.com/", "https://www.dropbox.com/", "https://www.nutanix.com/", "https://careers.equinix.com/")))
check("a company's own domain on an aggregator list is its own site (careers.linkedin.com for LinkedIn)",
      not fc.not_own("https://careers.linkedin.com/", "LinkedIn") and fc.not_own("https://www.linkedin.com/company/acme/jobs", "Acme"))
check("boards_in: MyNextHire iframe boards and Rippling's embedded job board are detected",
      ("mynexthire", "amagi") in da.boards_in('<iframe src="https://amagi.mynexthire.com/employer/jobs/careers#?src=careers">')
      and ("rippling", "daloopa") in da.boards_in('<div id="rr-job-board" data-job-board-id="daloopa"></div>'))

# MyNextHire: board feed -> Job, with the board's own experience range carried into the text for the years parser
import base64
from types import SimpleNamespace
from portals import mynexthire as mnh


class _Resp:
    def __init__(self, data): self.data = data
    def raise_for_status(self): pass
    def json(self): return self.data


feed = {"reqDetailsBOList": [
    {"reqId": 459, "reqTitle": "Software Development Engineer II", "expMin": 2.0, "expMax": 5.0, "location": "Bangalore",
     "locationList": [{"office": "Bangalore"}], "jdDisplay": "Build playout services.", "approvedOn": "2026-10-23T05:04:12.345+0000"},
    {"reqId": 460, "reqTitle": "Head of Global Growth Marketing", "expMin": 10.0, "expMax": 15.0, "locationList": [{"office": "Bangalore"}]},
    {"reqId": 461, "reqTitle": "Software Engineer II", "expMin": 2.0, "expMax": 4.0, "locationList": [{"office": "United Kingdom"}]}]}
h = SimpleNamespace(**{k: getattr(crawl, k) for k in ("Job", "title_ok", "in_india", "parse_ts")},
                    SESSION=SimpleNamespace(post=lambda url, json, timeout: _Resp(feed)))
jobs = list(mnh.fetch({"name": "Amagi", "slug": "amagi", "jd_page": "https://www.amagi.com/job-description"}, h))
check("MyNextHire: only India roles with fitting titles", [j.title for j in jobs] == ["Software Development Engineer II"], [j.title for j in jobs])
check("MyNextHire: experience range carried into the text", jobs and jobs[0].text.startswith("Experience: 2-5 years"))
p = jobs[0].url.split("p%3D")[1] if jobs else ""
check("MyNextHire: job link is the company's JD page with the board's encoded request", '"reqId":459' in base64.b64decode(p).decode() if p else False, jobs and jobs[0].url)

# --- round five readers (fed canned responses; no network) ---
check("in_india: whole words (North Dakota is not Kota; Kota Kinabalu is Malaysia), city list widened",
      crawl.in_india("Kota") and crawl.in_india("Mysuru") and crawl.in_india("Bangalore, IN")
      and not crawl.in_india("North Dakota, US") and not crawl.in_india("Kota Kinabalu, Malaysia") and not crawl.in_india("Indianapolis"))

from portals import avature, xmlfeed
ea_page = ('<article class="article article--result x"><h3><a class="link link_result" href="https://jobs.example.com/en_US/careers/JobDetail/SE/1">'
           ' Software Engineer II </a></h3><div class="article__header__text__subtitle"><span class="list-item-location">Hyderabad, India</span></div></article>')
mq_page = ('<article class="article article--result clearfix "><h3><a class="link" href="https://r.example.com/en_US/careers/JobDetail?jobId=9">'
           ' Full Stack Developer </a></h3><div class="article__details__data"><img class="icon" src="x.svg" alt="Office Location:" /> <p> Gurugram Office </p></div></article>')
check("Avature: list items parsed from both theme layouts (span location / icon + <p> location)",
      avature.items(ea_page) == [("https://jobs.example.com/en_US/careers/JobDetail/SE/1", "Software Engineer II", "Hyderabad, India")]
      and avature.items(mq_page) == [("https://r.example.com/en_US/careers/JobDetail?jobId=9", "Full Stack Developer", "Gurugram Office")],
      (avature.items(ea_page), avature.items(mq_page)))
ts_page = ('<article class="article article--result" id="article--1"><h3 class="article__header__text__title"><a class="link" '
           'href="https://c.example.com/careers/JobDetail/Software-Engineer/1"> Software Engineer </a></h3>'
           '<div class="article__header__content__text"><span class="paragraph_inner-span">India - Bengaluru</span></div></article>')
check("Avature: bare paragraph_inner-span location (Two Sigma theme)",
      avature.items(ts_page) == [("https://c.example.com/careers/JobDetail/Software-Engineer/1", "Software Engineer", "India - Bengaluru")], avature.items(ts_page))
asked = []
_av = SimpleNamespace(SESSION=SimpleNamespace(get=lambda url, **k: (asked.append(url), SimpleNamespace(status_code=200, text="", raise_for_status=lambda: None))[1]),
                      title_ok=crawl.title_ok, in_india=crawl.in_india, strip_html=crawl.strip_html, Job=crawl.Job)
list(avature.fetch({"name": "T", "base": "https://c.example.com/careers", "list_path": "ExperiencedRoles", "searches": ["engineer"]}, _av))
list(avature.fetch({"name": "E", "base": "https://e.example.com/careers", "searches": ["engineer"]}, _av))
check("Avature: list_path picks the list page, SearchJobs by default",
      asked[0].startswith("https://c.example.com/careers/ExperiencedRoles/?") and asked[1].startswith("https://e.example.com/careers/SearchJobs/?"), asked)
check("XML feed: CDATA fields read", xmlfeed.field("<job><title><![CDATA[Software Engineer & Co]]></title></job>", "title") == "Software Engineer & Co")


def fake(get=None, post=None):
    class R:
        def __init__(self, d): self.d, self.status_code, self.text = d, 200, ""
        def raise_for_status(self): pass
        def json(self): return self.d
    return SimpleNamespace(**{k: getattr(crawl, k) for k in ("Job", "title_ok", "in_india", "parse_ts", "strip_html")},
                           get=lambda url, *a, **k: get(url), SESSION=SimpleNamespace(post=lambda url, **k: R(post(url)), get=lambda url, **k: R(get(url))))


rb = {"meta": {"total": 2}, "objects": [
    {"title": "Full Stack Developer", "location": {"city": "Kota", "state": None, "country": None}, "hosted_url": "u1", "description": "<p>x</p>"},
    {"title": "Software Engineer", "location": {"city": "Austin", "state": "TX", "country": "United States"}, "hosted_url": "u2"}]}
from portals import recruiterbox, peoplestrong, pinpoint
got = list(recruiterbox.fetch({"name": "ALLEN Digital", "slug": "allendigital"}, fake(get=lambda u: rb)))
check("Trakstar/Recruiterbox: India roles by city even without a country", [(j.title, j.location) for j in got] == [("Full Stack Developer", "Kota")], got)
ps = {"totalRecords": 2, "response": [
    {"jobTitle": "Software Engineer", "locationHierarchyComplete": "India>Karnataka>Bengaluru", "expRange": "2-4 years", "jobPostedDate": "2026-10-07", "jobDetailUrl": "u"},
    {"jobTitle": "Site Manager", "locationHierarchyComplete": "India>Gujarat>Hazira"}]}
got = list(peoplestrong.fetch({"name": "L&T", "host": "x.peoplestrong.com"}, fake(post=lambda u: ps)))
check("PeopleStrong: fitting India roles, experience range kept for the years parser",
      len(got) == 1 and got[0].location == "India, Karnataka, Bengaluru" and got[0].text.startswith("Experience: 2-4 years"), got)
pp = {"data": [{"title": "Software Developer 2", "location": {"city": "Pune", "province": "Maharashtra", "name": "India - Pune"}, "url": "u",
                "description": "d", "compensation_visible": True, "compensation": "Rs3,334,976 - Rs4,512,026 / year"}]}
got = list(pinpoint.fetch({"name": "Vena", "slug": "vena"}, fake(get=lambda u: pp)))
check("Pinpoint: India role with posted pay carried into the text", len(got) == 1 and "Rs3,334,976" in got[0].text, got)

# --- readers added 10 Nov 2026: Jobvite, Zappyhire, PyjamaHR, Zwayam, SuccessFactors, Avature labelled location ------
from portals import jobvite, zappyhire, pyjamahr, zwayam, successfactors


def page_h(pages=None, json_by_url=None, post=None):
    """h for readers that read pages (SESSION.get -> .text) and JSON (h.get); the first matching key wins."""
    def pick(table, url):
        for k, v in (table or {}).items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return v
        raise crawl.requests.RequestException(f"no fixture for {url}")
    resp = lambda text: SimpleNamespace(text=text, status_code=200, raise_for_status=lambda: None)  # noqa: E731
    return SimpleNamespace(Job=crawl.Job, title_ok=crawl.title_ok, in_india=crawl.in_india, strip_html=crawl.strip_html, parse_ts=crawl.parse_ts,
                           get=lambda url, params=None, **k: pick(json_by_url, url + " " + json.dumps(params or {})),
                           SESSION=SimpleNamespace(get=lambda url, **k: resp(pick(pages, url)),
                                                   post=lambda url, **k: SimpleNamespace(json=lambda: post(k), raise_for_status=lambda: None)))


ld_jobvite = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer","datePosted":"2026-11-01",'
              '"description":"<p>2+ years Java</p>","jobLocation":[{"address":{"addressLocality":"Pune","addressCountry":"India"}},'
              '{"address":{"addressLocality":"Pune","addressCountry":"India"}}]}</script>')
table_theme = ('<tr><td class="jv-job-list-name"><a href="/acme/job/oA1">Software Engineer</a></td><td class="jv-job-list-location"> Bengaluru, Karnataka </td></tr>'
               '<tr><td class="jv-job-list-name"><a href="/acme/job/oB2">Software Engineer</a></td><td class="jv-job-list-location"> <div class="jv-meta"> 2 Locations </div> </td></tr>'
               '<tr><td class="jv-job-list-name"><a href="/acme/job/oC3">Software Engineer</a></td><td class="jv-job-list-location"> Austin, Texas </td></tr>'
               '<tr><td class="jv-job-list-name"><a href="/acme/job/oD4">Software Engineer</a></td><td class="jv-job-list-location"> Pune, India </td></tr>')
list_theme = ('<li><a class="flex-row" href="/acme/job/oE5"> <div class="flex-col"> <div class="jv-job-list-name"> Backend Engineer </div>'
              ' <div class="jv-job-list-location"> Hyderabad, Telangana </div> </div></a></li>')
check("Jobvite: both themes parsed; a '2 Locations' cell becomes an empty location",
      jobvite.items(table_theme + list_theme) == [("/acme/job/oA1", "Software Engineer", "Bengaluru, Karnataka"), ("/acme/job/oB2", "Software Engineer", ""),
                                                  ("/acme/job/oC3", "Software Engineer", "Austin, Texas"), ("/acme/job/oD4", "Software Engineer", "Pune, India"),
                                                  ("/acme/job/oE5", "Backend Engineer", "Hyderabad, Telangana")], jobvite.items(table_theme + list_theme))
got = list(jobvite.fetch({"name": "Acme", "slug": "acme"},
                         page_h(pages={"/jobs/viewall": table_theme, "/job/oA1": ld_jobvite, "/job/oB2": ld_jobvite,
                                       "/job/oD4": crawl.requests.RequestException("closed")})))
check("Jobvite: India rows read, multi-location job kept via its JobPosting places (deduped), US row skipped, failed detail skips one job",
      [(j.url.rsplit("/", 1)[1], j.location, j.text.strip(), str(j.posted)[:10]) for j in got]
      == [("oA1", "Bengaluru, Karnataka", "2+ years Java", "2026-11-01"), ("oB2", "Pune, India", "2+ years Java", "2026-11-01")],
      [(j.url, j.location, j.text) for j in got])

zh_page = lambda n, total: {"results": {"total": {"value": total}, "hits": [  # noqa: E731
    {"_source": {"job": i, "title": "Software Engineer" if i % 2 else "Sales Manager", "location": "Noida,Chennai"}, "sort": [1793000000000]}
    for i in range(n)]}}
got = list(zappyhire.fetch({"name": "Cg", "slug": "cg"}, page_h(json_by_url={
    '"page": 1': zh_page(12, 13), '"page": 2': {"results": {"total": {"value": 13}, "hits": [{"_source": {"job": 99, "title": "Backend Engineer", "location": "Pune"}}]}},
    "/careers/jobs/3/": crawl.requests.RequestException("closed"),
    "/careers/jobs/": {"results": {"description": "<p>Build APIs</p>", "experience": "1.0", "max_experience": "3.0", "job_publish_date": "2026-10-16T10:24:40Z"}}})))
check("Zappyhire: pages until the total, fitting India titles only, years asked in the text, closed detail skipped",
      len(got) == 6 and got[-1].title == "Backend Engineer" and got[0].text.startswith("Experience: 1.0-3.0 years") and "apply?job=1" in got[0].url
      and got[0].location == "Noida / Chennai" and str(got[0].posted)[:10] == "2026-10-16", [(j.title, j.url, j.text[:30]) for j in got])

pj = {"count": 3, "next": None, "results": [
    {"id": 1, "slug": "se", "title": "Software Engineer", "location": "Remote", "country": "", "other_locations": '[{"location": "Noida, India"}]',
     "min_experience": "2.0", "max_experience": "4.0", "workplace_type": "REMOTE"},
    {"id": 2, "slug": "be", "title": "Backend Engineer", "location": "Dubai, UAE", "other_locations": "[]"},
    {"id": 3, "slug": "bd", "title": "Business Development Associate", "location": "Noida, India", "other_locations": "[]"}]}
got = list(pyjamahr.fetch({"name": "Z", "slug": "z"}, page_h(json_by_url={"company_slug": pj},
                                                            pages={"/z/se": '<script type="application/ld+json">{"@type":"JobPosting","description":"Go","datePosted":"2026-10-23"}</script>'})))
check("PyjamaHR: India found in other_locations, non-India and non-fitting titles skipped, years asked in the text",
      [(j.title, j.location, j.text.split("\n")[0], j.remote) for j in got] == [("Software Engineer", "Noida, India", "Experience: 2-4 years", True)], got)

zw_rows = lambda start: [{"_source": {"jobTitle": t, "location": loc, "minYearOfExperience": 1, "maxYearOfExperience": 3, "jobUrl": f"j{start + i}",  # noqa: E731
                                      "mediumDescription": "<p>Java</p>", "jobCreatedDate": 1793000000000, "showSal": sal, "minJobSalary": "2500000",
                                      "maxJobSalary": "4000000", "currencyType": "INR"}}
                         for i, (t, loc, sal) in enumerate([("Backend SDE 1", "Bengaluru, Karnataka, India", True),
                                                            ("Backend SDE 2", "Dubai, UAE;Gurugram, Haryana, India", False)])]
sent = []
def zw_post(k):  # noqa: E302
    crit = json.loads(k["files"]["filterCri"][1]); sent.append((crit["paginationStartNo"], k["files"]["companyId"][1]))
    return {"data": {"data": zw_rows(crit["paginationStartNo"]), "totalCount": 4, "hasMoreData": crit["paginationStartNo"] == 0}}
got = list(zwayam.fetch({"name": "S", "base": "https://careers.s.com/s/", "domain": "careers.s.com", "company_id": "MTE="}, page_h(post=zw_post)))
check("Zwayam: pages by offset until hasMoreData ends, India part of multi-locations kept, salary only when the site shows it",
      sent == [(0, "MTE="), (2, "MTE=")] and [(j.location, j.url, bool(j.pay_posted)) for j in got][:2]
      == [("Bengaluru, Karnataka, India", "https://careers.s.com/s/job/j0", True), ("Gurugram, Haryana, India", "https://careers.s.com/s/job/j1", False)]
      and crawl.posted_pay(got[0].pay_posted) == (40, 25) and got[0].text.startswith("Experience: 1-3 years"), (sent, [(j.location, j.url, j.pay_posted) for j in got]))

sf_feed = ('<rss><channel>'
           '<item><title>Java Developer (Bangalore, IN)</title><description>&lt;p&gt;2+ years&lt;/p&gt;</description><link>https://x/job/1/</link>'
           '<g:expiration_date>2099-01-01</g:expiration_date><g:location>Bangalore, IN</g:location></item>'
           '<item><title>Java Developer (Bangalore, IN)</title><description>old</description><link>https://x/job/2/</link>'
           '<g:expiration_date>2020-01-01</g:expiration_date><g:location>Bangalore, IN</g:location></item>'
           '<item><title>Java Developer (London, GB)</title><description>x</description><link>https://x/job/3/</link><g:location>London, GB</g:location></item>'
           '<item><title><![CDATA[Software Engineer & Co (Pune, MH, IN)]]></title><description>y</description><link>https://x/job/4/</link><g:location>Pune, MH, IN</g:location></item>'
           '</channel></rss>')
got = list(successfactors.fetch({"name": "SC", "host": "x"}, page_h(pages={"/sitemal.xml": sf_feed})))
check("SuccessFactors feed: India only, expired jobs dropped, '(City, CC)' cut from titles, CDATA read",
      [(j.title, j.url) for j in got] == [("Java Developer", "https://x/job/1/"), ("Software Engineer & Co", "https://x/job/4/")] and "2+ years" in got[0].text,
      [(j.title, j.url) for j in got])
check("SuccessFactors feed: country code IN spelled out, so the scorer's India check keeps small cities",
      [j.location for j in got] == ["Bangalore, India", "Pune, MH, India"] and crawl.in_india(got[0].location), [j.location for j in got])
check("PyjamaHR: other_locations read from JSON, Python-literal or broken strings without crashing",
      pyjamahr.parse_list('[{"location": "Pune"}]') == [{"location": "Pune"}] and pyjamahr.parse_list("[{'location': 'Pune'}]") == [{"location": "Pune"}]
      and pyjamahr.parse_list("[broken") == [] and pyjamahr.parse_list(None) == [] and pyjamahr.parse_list([1]) == [1])

koch = ('<article class="article article--result"><h3><a href="https://k.example/careers/JobDetail/SE/1"> Software Engineer </a></h3>'
        '<div class="article__content__field__label"> Location: </div> <div class="article__content__field__value"> Bengaluru, Karnataka </div></article>')
check("Avature: labelled 'Location:' field (Koch theme)", avature.items(koch) == [("https://k.example/careers/JobDetail/SE/1", "Software Engineer", "Bengaluru, Karnataka")],
      avature.items(koch))

from portals import ripplehire
rh_jobs = {"*:*": [("1", "Software Engineer", "Gurgaon"), ("2", "Software Engineer", "Remote"), ("3", "Branch:Teller", "Pune"),
                   ("4", "Software Engineer", "Dubai"), ("5", "Software Engineer", "Mumbai")],
           "engineer": [("1", "Software Engineer", "Gurgaon"), ("6", "Backend Engineer", "Pune")]}
rh_calls = []
def rh_post(url, data=None, **k):  # noqa: E302
    p = json.loads(data["careerSiteUrlParams"]); rh_calls.append((p["search"], p["page"], p["token"]))
    rows = rh_jobs[p["search"]][p["page"] * 2:p["page"] * 2 + 2]  # pages of 2 to exercise paging
    body = "".join(f"<jobVoList><jobSeq>{s}</jobSeq><jobTitle>{t}</jobTitle><locations>{l}</locations><jobMinExp>1</jobMinExp><jobMaxExp>3</jobMaxExp></jobVoList>"
                   for s, t, l in rows)
    return SimpleNamespace(text=f"<JobPageVO><totalJobCount>{len(rh_jobs[p['search']])}</totalJobCount><jobVoList>{body}</jobVoList></JobPageVO>",
                           raise_for_status=lambda: None)
def rh_get(url, params=None, **k):  # noqa: E302
    if "candidatejobdetail" not in url:  # the published careers link redirects to the tokened list page
        return SimpleNamespace(url="https://x.ripplehire.com/candidate/?token=TOK1&source=CAREERSITE#list", text="", raise_for_status=lambda: None)
    seq = params["jobSeq"]
    status = "CLOSED" if seq == "5" else "ACTIVE"
    desc = "&lt;p&gt;Remote, India. Java&lt;/p&gt;" if seq == "2" else "&lt;p&gt;Java&lt;/p&gt;"
    return SimpleNamespace(text=f"<x><jobDesc>{desc}</jobDesc><jobPostingDate>03-Sep-2026</jobPostingDate><jobStatus>{status}</jobStatus></x>")
rh_h = SimpleNamespace(Job=crawl.Job, title_ok=crawl.title_ok, in_india=crawl.in_india, strip_html=crawl.strip_html,
                       SESSION=SimpleNamespace(get=rh_get, post=rh_post))
got = list(ripplehire.fetch({"name": "Bank", "slug": "x", "careers_link": "https://x.ripplehire.com/candidate/careers", "searches": ["*:*", "engineer"]}, rh_h))
check("RippleHire: token read from the published link's redirect, every page of every search, duplicates across searches once, "
      "India/remote only, closed jobs skipped, years and posting date read",
      [(j.url.rsplit("/", 1)[1], j.location, j.remote) for j in got] == [("1", "Gurgaon", False), ("2", "India (remote)", True), ("6", "Pune", False)]
      and {t for _, _, t in rh_calls} == {"TOK1"} and [(s, p) for s, p, _ in rh_calls] == [("*:*", 0), ("*:*", 1), ("*:*", 2), ("engineer", 0)]
      and got[0].text.startswith("Experience: 1-3 years") and str(got[0].posted)[:10] == "2026-09-03",
      ([(j.url, j.location) for j in got], rh_calls))

# --- hand-built readers round: TurboHire pass-through feed, MediaTek tRPC, Indiana vs India --------------------------
check("in_india: two-part 'City, IN' is Indiana unless another India marker is present; 'City, ST, IN' stays India",
      not crawl.in_india("Greenwood, IN") and not crawl.in_india("Greenwood, IN / Savannah, GA") and crawl.in_india("Hubli, KA, IN")
      and crawl.in_india("Bengaluru, IN") and crawl.in_india("India"))

from portals import turbohire_feed, mediatek
th = {"data": {"FilteredCount": 3, "Jobs": [
    {"JobTitle": "Full Stack Developer - SDE - I", "Location": '[{"Address":"Bengaluru, Karnataka, India"}]', "Experience": "{'MinExp': 1, 'MaxExp': 2}",
     "JobDescription": "<p>Java</p>", "ApplyUrl": "https://k.turbohire.co/job/1", "PublishedDate": "2026-11-07T11:12:29.3555867Z"},
    {"JobTitle": "Product Manager", "Location": '[{"Address":"Bengaluru, Karnataka, India"}]'},
    {"JobTitle": "Backend Engineer", "Location": '[{"Address":"Dubai, UAE"}]'}]}}
got = list(turbohire_feed.fetch({"name": "K", "feed": "https://k.com/list?category=Technology"}, page_h(json_by_url={"k.com/list": th})))
check("TurboHire feed: JSON and Python-literal fields parsed, India + fitting titles only, years in the text",
      [(j.title, j.url, j.text.split("\n")[0], str(j.posted)[:10]) for j in got]
      == [("Full Stack Developer - SDE - I", "https://k.turbohire.co/job/1", "Experience: 1-2 years", "2026-11-07")], got)
try:
    list(turbohire_feed.fetch({"name": "K", "feed": "https://k.com/list"}, page_h(json_by_url={"k.com/list": {"data": {"FilteredCount": 17, "Jobs": th["data"]["Jobs"]}}})))
    truncated = False
except ValueError:
    truncated = True
check("TurboHire feed: fewer jobs than FilteredCount raises (truncated feed is visible, not silent)", truncated)

mt_pages = {1: {"pagination": {"total_pages": 2}, "jobs": [
                {"id": "MIN1", "title": "Software Engineer", "jobPostStatus": "posted", "publishedDate": "2026-11-09T16:00:00.000+00:00", "description": "<p>C++</p>",
                 "properties": {"location": {"code": "Bangalore\t"}, "workExperience": {"code": "1~3 Years"}}},
                {"id": "MUS1", "title": "Software Engineer", "jobPostStatus": "posted", "properties": {"location": {"code": "West Lafayette, IN"}}}]},
            2: {"pagination": {"total_pages": 2}, "jobs": [
                {"id": "MIN2", "title": "Software Engineer", "jobPostStatus": "closed", "properties": {"location": {"code": "Noida"}}},
                {"id": "MIN3", "title": "Backend Engineer", "jobPostStatus": "posted", "properties": {"location": {"code": "Noida"}}}]}}
mt_h = page_h(); mt_h.get = lambda url, params=None, **k: [{"result": {"data": {"json": mt_pages[json.loads(params["input"])["0"]["json"]["page"]]}}}]
got = list(mediatek.fetch({"name": "MediaTek"}, mt_h))
check("MediaTek: every page read, Indiana ('City, IN') and closed jobs skipped, city trimmed, experience band in the text",
      [(j.url.rsplit("/", 1)[1], j.location) for j in got] == [("MIN1", "Bangalore"), ("MIN3", "Noida")] and got[0].text.startswith("Experience: 1~3 Years"),
      [(j.url, j.location) for j in got])

# --- robots.txt rules, cached sitemap pages (Meta), saved pages ------------------------------------------
from portals.sitemap import Robots  # noqa: E402
eightfold = Robots("User-agent: *\nDisallow: /\nAllow: /$\nAllow: /careers\nAllow: /api/pcsx\n", "test")
check("robots: longest rule wins (Eightfold's 'Disallow: /' + 'Allow: /careers' allows job pages; first-match parsers blocked them)",
      eightfold.can_fetch("https://x.eightfold.ai/careers/job/1-dev?domain=x.com") and not eightfold.can_fetch("https://x.eightfold.ai/admin")
      and eightfold.can_fetch("https://x.eightfold.ai/"))
rb = Robots("User-agent: other\nDisallow: /\n\nUser-agent: *\nDisallow: /search$\nDisallow: /*.pdf\nDisallow: /private/\nAllow: /private/jobs/\n", "test")
check("robots: '*' group used when no group names us; '*' and '$' patterns; Allow inside a disallowed folder",
      rb.can_fetch("https://a.com/searching/x") and not rb.can_fetch("https://a.com/search") and not rb.can_fetch("https://a.com/x/y.pdf") and not rb.can_fetch("https://a.com/private/a")
      and rb.can_fetch("https://a.com/private/jobs/1"))

import tempfile  # noqa: E402
from pathlib import Path as _P  # noqa: E402
tmp = _P(tempfile.mkdtemp())
real_out, real_root = crawl.OUT, crawl.ROOT
crawl.OUT, crawl.ROOT = tmp / "output", tmp
meta_map = "<urlset>" + "".join(f"<url><loc>https://careers.meta.test/profile/job_details/{i}/</loc></url>" for i in (1, 2, 3)) + "</urlset>"
fetched = []


def meta_get(url, **kw):
    fetched.append(url)
    pages = {"/1/": ld("Software Engineer, Product", "Bangalore", "IN"), "/2/": ld("Software Engineer", "Menlo Park", "US"),
             "/3/": ld("Data Center Technician", "Bangalore", "IN")}
    body = {"robots.txt": "", "sitemap.xml": meta_map}
    hit = next((v for k, v in {**pages, **body}.items() if url.endswith(k) or k in url), None)
    return SimpleNamespace(status_code=200 if hit is not None else 404, content=(hit or "").encode(), text=hit or "")


crawl.SESSION = SimpleNamespace(get=meta_get, headers={"User-Agent": "test"})
mc = {"name": "Meta", "portal": "sitemap", "host": "careers.meta.test", "sitemaps": ["https://careers.meta.test/sitemap.xml"], "cache_pages": True}
first = [(j.title, j.location) for j in portals.fetch(mc, crawl)]
pages_first = sum("/job_details/" in u for u in fetched)
fetched.clear()
meta_map = meta_map.replace("<url><loc>https://careers.meta.test/profile/job_details/1/</loc></url>", "") \
    .replace("</urlset>", "<url><loc>https://careers.meta.test/profile/job_details/4/</loc></url></urlset>")
second = [j.title for j in portals.fetch(mc, crawl)]
check("sitemap cache: bare-ID job URLs are all read once, India + title filter applied after reading",
      first == [("Software Engineer, Product", "Bangalore, IN")] and pages_first == 3, (first, pages_first))
check("sitemap cache: the next run reads only new URLs; a job gone from the sitemap is dropped (closed)",
      [u for u in fetched if "/job_details/" in u] == ["https://careers.meta.test/profile/job_details/4/"] and second == [], (fetched, second))
cache = json.loads((tmp / "output" / "sitemap-cache" / "meta.json").read_text())
check("sitemap cache: non-India roles keep no description", cache["https://careers.meta.test/profile/job_details/2/"][0]["text"] == "")
before = (tmp / "output" / "sitemap-cache" / "meta.json").read_text()
crawl.SESSION = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(status_code=503, content=b"", text=""), headers={"User-Agent": "test"})
try:
    list(portals.fetch(mc, crawl))
    raised = False
except RuntimeError:
    raised = True
check("sitemap: no readable sitemap (5xx, network) raises, so the crawl keeps the previous jobs instead of closing them all",
      raised and (tmp / "output" / "sitemap-cache" / "meta.json").read_text() == before)
ef_map = ("<urlset><url><loc>https://x.eightfold.ai/careers/job/1-software-engineer-bangalore-karnataka-india</loc></url>"
          "<url><loc>https://x.eightfold.ai/careers/job/2-software-engineer-london-united-kingdom</loc></url></urlset>")
read_pages = []


def ef_get(url, **kw):
    if "/careers/job/" in url:
        read_pages.append(url)
    body = ef_map if url.endswith("sitemap.xml") else "" if url.endswith("robots.txt") else ld("Software Engineer", "Bengaluru")
    return SimpleNamespace(status_code=200, content=body.encode(), text=body)


crawl.SESSION = SimpleNamespace(get=ef_get, headers={"User-Agent": "test"})
got = list(portals.fetch({"name": "EF", "portal": "sitemap", "host": "x.eightfold.ai", "sitemaps": ["https://x.eightfold.ai/sitemap.xml"],
                          "india_in_url": True}, crawl))
check("sitemap: india_in_url reads only job pages whose URL names an Indian city",
      len(got) == 1 and read_pages == ["https://x.eightfold.ai/careers/job/1-software-engineer-bangalore-karnataka-india"], read_pages)

# --- review fixes (PR #6): robots rules and status codes, partial sitemap failures, rechecked empty pages --------
from portals import sitemap as sm  # noqa: E402
UA_T = "Mozilla/5.0 (job-search research script; read-only)"
check("robots: Allow wins a tie between rules of the same length",
      Robots("User-agent: *\nDisallow: /jobs\nAllow: /jobs\n", UA_T).can_fetch("https://a.com/jobs/1"))
named = Robots("User-agent: Mozilla\nDisallow: /x\n\nUser-agent: *\nDisallow: /\n", UA_T)
check("robots: the group naming our product token is used and the '*' group ignored",
      named.can_fetch("https://a.com/y") and not named.can_fetch("https://a.com/x/1"))
check("robots: a group only containing a word of our User-Agent ('search') doesn't apply to us",
      Robots("User-agent: search\nDisallow: /\n\nUser-agent: *\nAllow: /\n", UA_T).can_fetch("https://a.com/jobs"))


def resp(status, text=""):
    return SimpleNamespace(status_code=status, text=text, content=text.encode(), ok=status < 400)


def boom(url, **kw):
    raise crawl.requests.ConnectionError("down")


check("robots: missing robots.txt (404) allows everything; a 5xx or an unreachable host disallows everything",
      Robots.load(lambda u, **k: resp(404), "https://a.com", UA_T).can_fetch("https://a.com/x")
      and not Robots.load(lambda u, **k: resp(503), "https://a.com", UA_T).can_fetch("https://a.com/x")
      and not Robots.load(boom, "https://a.com", UA_T).can_fetch("https://a.com/x"))
real_fc_s = fc.S
fc.S, fc.ROBOTS = SimpleNamespace(get=lambda u, **k: resp(200, "User-agent: *\nDisallow: /private\n")), {}
check("find_careers: page loads honour robots.txt (longest-match rules)",
      not fc.allowed("https://z.com/private/x") and fc.allowed("https://z.com/careers"))
fc.S, fc.ROBOTS = SimpleNamespace(get=lambda u, **k: resp(503)), {}
check("find_careers: a robots.txt server error means nothing is loaded from that host", not fc.allowed("https://z.com/careers"))
fc.S, fc.ROBOTS = real_fc_s, {}


def site(table):
    """SESSION whose get answers from {url suffix: (status, body)}; anything else is a 404."""
    def get(url, **kw):
        for k, (st, body) in table.items():
            if url.endswith(k):
                return resp(st, body)
        return resp(404)
    return SimpleNamespace(get=get, headers={"User-Agent": UA_T})


urlset = lambda *ids: "<urlset>" + "".join(f"<url><loc>https://m.test/job_details/{i}/</loc></url>" for i in ids) + "</urlset>"  # noqa: E731
crawl.SESSION = site({"/robots.txt": (200, ""), "/jobs.xml": (503, ""), "/sitemap.xml": (200, "<urlset><url><loc>https://m.test/about</loc></url></urlset>")})
try:
    list(portals.fetch({"name": "M", "portal": "sitemap", "host": "m.test", "sitemaps": ["https://m.test/jobs.xml"], "cache_pages": True}, crawl))
    raised = False
except RuntimeError:
    raised = True
check("sitemap: the configured job sitemap failing raises even when the guessed /sitemap.xml loads (no silent 'all closed')", raised)
crawl.SESSION = site({"/robots.txt": (200, "Sitemap: https://m.test/index.xml"), "/index.xml": (200, "<sitemapindex><sitemap><loc>https://m.test/job-sitemap.xml</loc></sitemap></sitemapindex>"),
                      "/job-sitemap.xml": (500, "")})
try:
    list(portals.fetch({"name": "M", "portal": "sitemap", "host": "m.test"}, crawl))
    raised = False
except RuntimeError:
    raised = True
check("sitemap: a job sitemap that an index points to failing raises", raised)
crawl.SESSION = site({"/robots.txt": (200, ""), "/jobs.xml": (200, "<urlset></urlset>")})
try:
    empty = list(portals.fetch({"name": "M", "portal": "sitemap", "host": "m.test", "sitemaps": ["https://m.test/jobs.xml"]}, crawl))
except RuntimeError as e:
    empty = e
check("sitemap: a sitemap that loads and lists no jobs means no openings (no error)", empty == [], empty)

mc2 = {"name": "M2", "portal": "sitemap", "host": "m.test", "sitemaps": ["https://m.test/jobs.xml"], "cache_pages": True}
hits = []
pages = {"/robots.txt": (200, ""), "/jobs.xml": (200, urlset(1, 2)), "/job_details/1/": (200, "<html>Please verify you are human</html>"),
         "/job_details/2/": (200, ld("Software Engineer", "Pune"))}


def counted(table):
    s = site(table)
    inner = s.get
    s.get = lambda url, **kw: (hits.append(url), inner(url, **kw))[1]
    return s


crawl.SESSION = counted(pages)
first = [j.title for j in portals.fetch(mc2, crawl)]
pages["/job_details/1/"] = (200, ld("Backend Engineer", "Pune"))
hits.clear()
crawl.SESSION = counted(pages)
second = [j.title for j in portals.fetch(mc2, crawl)]
check("sitemap cache: a page with no JobPosting (block page) is stored as empty and not re-read within a week",
      first == ["Software Engineer"] and second == ["Software Engineer"] and not any("/job_details/" in u for u in hits), (first, second, hits))
cpath = sm.cache_path(crawl, mc2)
cdata = json.loads(cpath.read_text())
cdata["https://m.test/job_details/1/"] = {"empty": "2026-01-01"}
cpath.write_text(json.dumps(cdata))
crawl.SESSION = counted(pages)
third = sorted(j.title for j in portals.fetch(mc2, crawl))
check("sitemap cache: an empty page is read again after EMPTY_RECHECK_DAYS and its job appears", third == ["Backend Engineer", "Software Engineer"], third)
old_cache = json.loads(cpath.read_text())
old_cache["https://m.test/job_details/2/"] = []  # the format before this fix
cpath.write_text(json.dumps(old_cache))
crawl.SESSION = counted(pages)
check("sitemap cache: entries in the old empty-list format are rechecked, not trusted",
      sorted(j.title for j in portals.fetch(mc2, crawl)) == ["Backend Engineer", "Software Engineer"])

mc3 = {"name": "M3", "portal": "sitemap", "host": "m.test", "sitemaps": ["https://m.test/jobs.xml"], "cache_pages": True}
odd = ('<script type="application/ld+json">{"@type":"JobPosting","title":["Software Engineer II"],"datePosted":20261101,'
       '"jobLocation":{"address":{"addressLocality":"Pune","addressCountry":"India"}}}</script>')
crawl.SESSION = site({"/robots.txt": (200, ""), "/jobs.xml": (200, urlset(1, 2, 3)), "/job_details/1/": (200, odd),
                      "/job_details/2/": (200, ld("Software Engineer", "Pune")), "/job_details/3/": (200, ld("Backend Engineer", "Pune"))})
real_summary = sm.summary
sm.summary = lambda jp, url: (_ for _ in ()).throw(ValueError("bad page")) if url.endswith("/3/") else real_summary(jp, url)
try:
    got = sorted(j.title for j in portals.fetch(mc3, crawl))
except ValueError as e:
    got = e
sm.summary = real_summary
check("sitemap cache: odd field types (a list title) are read, and one page that fails to parse doesn't lose the others",
      got == ["Software Engineer", "Software Engineer II"] and "https://m.test/job_details/3/" not in json.loads(sm.cache_path(crawl, mc3).read_text()), got)

crawl.OUT, crawl.ROOT, crawl.SESSION = real_out, real_root, real_session

# --- Navi (TurboHire list without the "data" wrapper), Zerodha ------------------------------------------
navi = {"Total": 2, "FilteredCount": 2, "Jobs": [
    {"JobTitle": "CloudOps Engineer - I", "Location": '[{"Address":"Bangalore, Karnataka, India"}]', "Experience": "{'MinExp': 0, 'MaxExp': 2}",
     "JobDescription": "<p>AWS</p>", "ApplyUrl": "https://navi.turbohire.co/job/publicjobs/1", "PublishedDate": "2026-11-11T10:00:59.38198Z"},
    {"JobTitle": "Senior Associate - HR", "Location": '[{"Address":"Hyderabad, Telangana, India"}]'}]}
got = [(j.title, j.url, j.text.split("\n")[0]) for j in turbohire_feed.fetch({"name": "Navi", "feed": "https://navi.com/api/careers/jobs"},
                                                                              page_h(json_by_url={"navi.com/api/careers/jobs": navi}))]
check("TurboHire feed: Navi's own API (list at the top level, no 'data' wrapper) is read completely",
      got == [("CloudOps Engineer - I", "https://navi.turbohire.co/job/publicjobs/1", "Experience: 0-2 years")], got)
from portals import zerodha  # noqa: E402
zd = {"count": 3, "data": [{"job_title": "Backend Developer", "location": "Bangalore", "location_type": "Onsite", "name": "backend-developer",
                            "description": "<p>2+ years of Go</p>"},
                           {"job_title": "Legal Manager", "location": "Bangalore", "name": "legal-manager"},
                           {"job_title": "Backend Developer", "location": "Singapore", "name": "backend-sg"}]}
got = [(j.title, j.location, j.url) for j in zerodha.fetch({"name": "Zerodha"}, page_h(json_by_url={"careers.zerodha.com/api/jobs": zd}))]
check("Zerodha: its careers page's /api/jobs list; India + title filter; link names the opening",
      got == [("Backend Developer", "Bangalore, India", "https://careers.zerodha.com/#backend-developer")], got)

# --- 21 Nov 2026 round: jsonlist reader, sitemap job_path / Avature fields / MTS, links inner_max -----------
from portals import jsonlist, links  # noqa: E402


def json_h(by_url=None, pages=None, posts=None):
    """h for jsonlist: h.get / h.post answer JSON, SESSION.get answers page text; first key contained in the URL wins."""
    def pick(table, url):
        for k, v in (table or {}).items():
            if k in url:
                return v
        raise crawl.requests.RequestException(f"no fixture for {url}")
    page = lambda text: SimpleNamespace(text=text, status_code=200, raise_for_status=lambda: None)  # noqa: E731
    return SimpleNamespace(Job=crawl.Job, title_ok=crawl.title_ok, in_india=crawl.in_india, strip_html=crawl.strip_html, parse_ts=crawl.parse_ts,
                           get=lambda url, params=None, **k: pick(by_url, url + " " + json.dumps(params or {})),
                           post=lambda url, body, **k: pick(posts, url + " " + json.dumps(body)),
                           SESSION=SimpleNamespace(get=lambda url, **k: page(pick(pages, url)), post=lambda url, **k: page(pick(pages, url))))


gnani = {"success": True, "data": {"jobs": [
    {"title": "Full Stack+AI Engineer", "code": "Fil 159", "location": None, "minExperience": 1, "maxExperience": 3, "positionPublishDate": "2026-11-02 10:00:00"},
    {"title": "Software Engineer", "code": "S1", "location": ["Austin"], "minExperience": 2},
    {"title": "Sales Manager", "code": "M1", "location": ["Bengaluru"]},
    {"title": "<script>alert(1)</script>Backend Developer", "code": "B1", "location": ["Pune"], "status": "active"}]}}
cfg = {"name": "G", "portal": "jsonlist", "url": "https://g.test/api/jobs", "items": "data.jobs", "title": "title", "location": "location",
       "default_location": "India", "link": "https://g.test/apply/{code}", "posted": "positionPublishDate",
       "min_exp": "minExperience", "max_exp": "maxExperience"}
got = list(jsonlist.fetch(cfg, json_h({"g.test/api/jobs": gnani})))
check("jsonlist: dot-path list, default location, foreign and non-dev roles dropped, link template (URL-quoted), years asked, date",
      [(j.title, j.location, j.url) for j in got] == [("Full Stack+AI Engineer", "India", "https://g.test/apply/Fil%20159"),
                                                       ("Backend Developer", "Pune", "https://g.test/apply/B1")]
      and got[0].text.startswith("Experience: 1-3 years") and got[0].posted and got[0].posted.day == 2,
      [(j.title, j.location, j.url, j.text[:30], j.posted) for j in got])
check("jsonlist: HTML in a title (a script tag) is stripped, not passed through", all("<" not in j.title and "alert" not in j.title for j in got))
got = list(jsonlist.fetch(cfg | {"where": {"status": ["active", "open"]}}, json_h({"g.test/api/jobs": gnani})))
check("jsonlist: 'where' keeps only matching items", [j.title for j in got] == ["Backend Developer"], [j.title for j in got])
grouped = {"data": [{"department": {"name": "Eng"}, "jobs": [{"uuid": "u1", "title": "Software Engineer - Front end", "location": {"name": "Hyderabad, Telangana, India"}}]},
                    {"department": None, "jobs": [{"uuid": "u2", "title": "Ruby on Rails developer", "location": {"name": "Chennai, Tamil Nadu, India"}}]}]}
got = list(jsonlist.fetch({"name": "A", "url": "https://a.test/careers", "items": "data.*.jobs", "location": "location.name",
                           "link": "https://a.test/careers/{uuid}"}, json_h({"a.test/careers": grouped})))
check("jsonlist: '*' flattens jobs grouped by department; nested location field", [j.url for j in got] == ["https://a.test/careers/u1", "https://a.test/careers/u2"],
      [j.url for j in got])
rows = {"data": {"rows": [{"id": 7, "job_title": "Java Software developer", "location": "Hyderabad", "date_posted": "05-11-2026", "jd": "<p>Spring</p>"}]}}
got = list(jsonlist.fetch({"name": "Mo", "url": "https://mo.test/list", "method": "POST", "body": {"take": 500}, "items": "data.rows", "title": "job_title",
                           "location": "location", "description": "jd", "posted": "date_posted", "date_format": "%d-%m-%Y",
                           "link": "https://mo.test/jobs?job={id}"}, json_h(posts={'mo.test/list {"take": 500}': rows})))
check("jsonlist: POST body sent; custom date format; a bare Indian city counts as India",
      [(j.title, j.location, j.url, j.posted.month, j.text) for j in got] == [("Java Software developer", "Hyderabad", "https://mo.test/jobs?job=7", 11, "Spring")],
      [(j.title, j.location, j.url, j.posted, j.text) for j in got])
nd = '<html><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"roles":[{"Role":"Backend Engineer","Location":"Whitefield, Bengaluru","IsOpen":true,"id":28},{"Role":"Frontend Engineer","Location":"Bengaluru","IsOpen":false,"id":29}]}}}</script></html>'
got = list(jsonlist.fetch({"name": "S", "url": "https://s.test/career", "html_json": "__NEXT_DATA__", "items": "props.pageProps.roles", "where": {"IsOpen": True},
                           "title": "Role", "location": "Location"}, json_h(pages={"s.test/career": nd})))
check("jsonlist: list read from a page's __NEXT_DATA__; closed roles skipped; link falls back to page#id",
      [(j.title, j.url) for j in got] == [("Backend Engineer", "https://s.test/career#28")], [(j.title, j.url) for j in got])
jp = 'cb({"searchResults":[{"job":{"title":"Associate Software Engineer","primary_city":"Bengaluru","primary_country":"IN","url":"https://d.test/job/1/x/"}}]});'
got = list(jsonlist.fetch({"name": "D", "url": "https://d.test/api/job/search", "jsonp": True, "items": "searchResults", "title": "job.title",
                           "location": ["job.primary_city", "job.primary_country"], "url_field": "job.url"}, json_h(pages={"d.test/api": jp})))
check("jsonlist: JSONP wrapper stripped; location joined from two fields; url field used",
      [(j.location, j.url) for j in got] == [("Bengaluru, IN", "https://d.test/job/1/x/")], [(j.location, j.url) for j in got])
try:
    list(jsonlist.fetch({"name": "S", "url": "https://s.test/career", "html_json": "__NEXT_DATA__", "items": "x"}, json_h(pages={"s.test/career": "<html></html>"})))
    raised = False
except ValueError:
    raised = True
check("jsonlist: a page without its data script raises (a failed read, not 'no openings')", raised)

check("sitemap: 'Member of Technical Staff' URLs are not dropped as senior; 'Staff Engineer' still is",
      not sm.SENIOR_SLUG.search("/job/R1/Member-of-Technical-Staff-Backend") and sm.SENIOR_SLUG.search("/job/R2/Staff-Engineer"))
avat = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer","datePosted":"2026-11-20"}</script>'
        '<div class="article__content__view__field__label" > Country/Region </div> <div class="article__content__view__field__value"> India </div>'
        '<div class="article__content__view__field__label" > City </div> <div class="article__content__view__field__value"> Bengaluru </div>')
avat_my = avat.replace("India", "Malaysia").replace("Bengaluru", "Penang").replace("Software Engineer", "Software Engineer II")
crawl.SESSION = site({"/robots.txt": (200, ""), "/sitemap.xml": (200, "<urlset>" + "".join(f"<url><loc>https://av.test/Careers/JobDetail/{s}</loc><lastmod>2026-11-20</lastmod></url>"
                                                                                           for s in ("Software-Engineer/1", "Software-Engineer-II/2", "About/3")) + "</urlset>"),
                      "/JobDetail/Software-Engineer/1": (200, avat), "/JobDetail/Software-Engineer-II/2": (200, avat_my)})
got = [(j.title, j.location) for j in portals.fetch({"name": "Av", "portal": "sitemap", "host": "av.test", "job_path": "/JobDetail/"}, crawl)]
check("sitemap: 'job_path' picks the site's job URLs; Avature labelled fields give the location when JobPosting has none",
      got == [("Software Engineer", "Bengaluru, India")], got)
crawl.SESSION = site({"/robots.txt": (200, ""), "/sitemap.xml": (200, "<urlset><url><loc>https://dt.test//index.php?ac=jobad&amp;id=9</loc></url>"
                                                                       "<url><loc>https://dt.test/index.php?ac=search</loc></url></urlset>")})
check("sitemap: 'job_path' matches query-string job URLs and unescapes &amp;",
      [u for u, _ in sm.job_urls(crawl, {"host": "dt.test", "job_path": "ac=jobad"}, {})] == ["https://dt.test//index.php?ac=jobad&id=9"])
long_card = '<a href="/company/careers/full-stack-developer"><div class="card">' + "x" * 3200 + '</div></a>'
pages = {"/careers": long_card, "/company/careers/full-stack-developer": "<main>Full stack developer, Bengaluru</main>"}
crawl.SESSION = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(text=next(v for k, v in pages.items() if url.endswith(k)), raise_for_status=lambda: None))
lc = {"name": "Co", "portal": "links", "list_urls": ["https://co.test/careers"], "job_link": "/company/careers/[a-z0-9-]+", "title_from_url": True,
      "location": "Bengaluru, India"}
check("links: 'inner_max' reads job cards longer than the default 3000 characters",
      not list(links.fetch(lc, crawl)) and [j.title for j in links.fetch(lc | {"inner_max": 5000}, crawl)] == ["full stack developer"])
pages = {"/careers": '<a href="/careers/3"><div>Gen AI Developer  Gurgaon  March 23, 2026  Apply</div></a>', "/careers/3": "<main>Gen AI Developer, Gurgaon</main>"}
bc = {"name": "B", "portal": "links", "list_urls": ["https://b.test/careers"], "job_link": r"/careers/\d+", "location": "Gurgaon, India"}
check("links: 'title_split' cuts link text that runs on into the city and date",
      [j.title for j in links.fetch(bc | {"title_split": r"\s{2,}"}, crawl)] == ["Gen AI Developer"]
      and [j.title for j in links.fetch(bc, crawl)] == ["Gen AI Developer  Gurgaon  March 23, 2026  Apply"])
ld = lambda loc: ('<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer"' + (f',"jobLocation":{{"address":{{"addressLocality":"{loc}"}}}}' if loc else "")  # noqa: E731
                  + '}</script><main>This role is Remote (US only). Office in Sunnyvale.</main>')
pages = {"/careers": '<a href="/careers/1">Software Engineer</a><a href="/careers/2">Software Engineer</a><a href="/careers/3">Software Engineer</a>',
         "/careers/1": ld("Sunnyvale, CA, US"), "/careers/2": ld(""), "/careers/3": ld("Pune, India")}
lc2 = {"name": "L", "portal": "links", "list_urls": ["https://l.test/careers"], "job_link": r"/careers/\d+"}
got_plain = sorted((j.url[-1], j.location) for j in links.fetch(lc2, crawl))
got_loc = sorted((j.url[-1], j.location) for j in links.fetch(lc2 | {"location": "Chennai, India"}, crawl))
check("links (review): a posting placed outside India is dropped, 'Remote' in page text isn't India, the configured location only fills an unplaced posting",
      got_plain == [("3", "Pune, India")] and got_loc == [("2", "Chennai, India"), ("3", "Pune, India")], (got_plain, got_loc))
crawl.SESSION = site({"/robots.txt": (200, ""), "/sitemap.xml": (200, "<urlset><url><loc>https://dt.test//index.php?ac=jobad&amp;id=9</loc></url></urlset>")})
check("sitemap (review): job_path is matched after &amp; is decoded",
      [u for u, _ in sm.job_urls(crawl, {"host": "dt.test", "job_path": r"ac=jobad&id=\d+"}, {})] == ["https://dt.test//index.php?ac=jobad&id=9"])
crawl.SESSION = site({"/robots.txt": (200, ""), "/sitemap.xml": (200, "<sitemapindex><sitemap><loc>https://dt.test/talent-sitemap.xml</loc></sitemap></sitemapindex>"),
                      "/talent-sitemap.xml": (503, "")})
try:
    sm.job_urls(crawl, {"host": "dt.test", "job_path": "/talent/"}, {})
    raised = False
except RuntimeError:
    raised = True
check("sitemap (review): with job_path, a failed sub-sitemap fails the read even when its name doesn't say 'job'", raised)
check("sitemap (review): MTS spelled with underscores or run together is kept; 'Consulting Member of Technical Staff' is senior",
      not any(sm.SENIOR_SLUG.search(u) for u in ("/job/Member_of_Technical_Staff", "/job/MemberOfTechnicalStaff"))
      and sm.SENIOR_SLUG.search("/job/consulting-member-of-technical-staff"))
crawl.SESSION = real_session
for name, cfg_, reply in (("missing list", {"items": "data.jobs"}, {"success": False}),
                          ("renamed title field", {"items": "jobs", "title": "title"}, {"jobs": [{"name": "Software Engineer", "location": "Pune"}]}),
                          ("page size too small", {"items": "jobs", "total": "total"}, {"total": 120, "jobs": [{"title": "Software Engineer", "location": "Pune"}]})):
    try:
        list(jsonlist.fetch({"name": "X", "url": "https://x.test/api", "location": "location"} | cfg_, json_h({"x.test/api": reply})))
        raised = False
    except ValueError:
        raised = True
    check(f"jsonlist (review): a {name} raises instead of reading as 'no openings'", raised)
got = list(jsonlist.fetch({"name": "X", "url": "https://x.test/api", "items": "jobs", "location": "loc", "url_field": "u", "max_exp": "hi"},
                          json_h({"x.test/api": {"jobs": [{"id": 1, "title": "&amp;lt;img src=x onerror=alert(1)&amp;gt;Software Engineer", "loc": "Pune",
                                                           "u": "javascript:alert(1)", "hi": 3},
                                                          {"id": 2, "title": "Backend Engineer", "loc": {"name": ["Austin", "Pune"]}, "u": "/jobs/2"}]}})))
check("jsonlist (review): double-escaped HTML can't come back as a tag; javascript: links replaced; relative links joined; every place in a list kept",
      [(j.title, j.url) for j in got] == [("Software Engineer", "https://x.test/api#1"), ("Backend Engineer", "https://x.test/jobs/2")]
      and got[1].location == "Austin, Pune", [(j.title, j.url, j.location) for j in got])
check("jsonlist (review): a maximum alone doesn't invent an 'Experience: 0-N years' line", got and not got[0].text.startswith("Experience"))
got = list(jsonlist.fetch({"name": "X", "url": "https://x.test/api", "items": "jobs", "location": "loc", "link": "https://x.test/apply/{code}"},
                          json_h({"x.test/api": {"jobs": [{"id": 5, "title": "Software Engineer", "loc": "Pune", "code": None}]}})))
check("jsonlist (review): a link template with a missing field falls back to page#id, not '/apply/None'", [j.url for j in got] == ["https://x.test/api#5"])
pages_seen = []


def paged(url, params=None, **k):
    pages_seen.append(params["offset"])
    rows = [{"id": i, "title": "Software Engineer", "loc": "Pune"} for i in range(params["offset"], min(params["offset"] + 2, 3))]
    return {"total": 3, "jobs": rows}


hp = json_h()
hp.get = paged
got = list(jsonlist.fetch({"name": "X", "url": "https://x.test/api", "items": "jobs", "location": "loc", "total": "total", "params": {"offset": 0},
                           "page_param": "offset", "page_step": 2}, hp))
check("jsonlist: offset paging reads until a short page, and the total check counts every page", len(got) == 3 and pages_seen == [0, 2], (len(got), pages_seen))

# --- Round eleven reader fixes (21 Nov 2026) -----------------------------------------------------------
finders = []


def or_search(k):
    finders.append(k)
    return {"items": [{"TotalJobsCount": 2, "requisitionList": [
        {"Id": "7", "Title": "Engineer II, Software Dev.", "PrimaryLocation": "Chennai, India", "PostedDate": "2026-11-01"},
        {"Id": "8", "Title": "HR Business Partner", "PrimaryLocation": "Chennai, India", "PostedDate": "2026-11-01"}]}]}


patched({"recruitingCEJobRequisitionDetails": details, "recruitingCEJobRequisitions": or_search})
got = list(crawl.oracle({"name": "Liquidity Services", "host": "x.oraclecloud.com", "site": "CX_1"}))
check("oracle: one India listing with no keyword, titles filtered here ('Engineer II, Software Dev.' found)",
      [j.title for j in got] == ["Engineer II, Software Dev."] and len(finders) == 1 and "keyword" not in finders[0], ([j.title for j in got], finders))
patched({"recruitingCEJobRequisitions": {"items": [{"TotalJobsCount": 0}]}})
try:
    list(crawl.oracle({"name": "X", "host": "x.oraclecloud.com", "site": "CX_1"}))
    oerr = None
except RuntimeError as e:
    oerr = e
check("oracle: an answer without requisitionList fails the read instead of reading as no openings", oerr is not None)
patched({"recruitingCEJobRequisitions": {"items": [{"TotalJobsCount": 0, "requisitionList": []}]}})
check("oracle: an empty requisitionList is a clean empty read", list(crawl.oracle({"name": "X", "host": "x.oraclecloud.com", "site": "CX_1"})) == [])
finders = []


def or_big(k):  # 11,666 India requisitions in all; the keyword searches are small
    finders.append(k)
    if "keyword" not in k:
        return {"items": [{"TotalJobsCount": 11666, "requisitionList": [{"Id": "x", "Title": "Branch Manager", "PrimaryLocation": "Pune, India"}] * 200}]}
    return {"items": [{"TotalJobsCount": 1, "requisitionList": [
        {"Id": "9", "Title": "Software Engineering II_CTO_Bangalore", "PrimaryLocation": "Bengaluru, India", "PostedDate": "2026-11-01"}]}]}


patched({"recruitingCEJobRequisitionDetails": details, "recruitingCEJobRequisitions": or_big})
got = list(crawl.oracle({"name": "Kotak", "host": "x.oraclecloud.com", "site": "CX"}))
check("oracle: a site over the cap is read by broad keywords, as a complete read (no error), one posting once",
      [j.title for j in got] == ["Software Engineering II_CTO_Bangalore"] and len(finders) == 1 + len(crawl.ORACLE_KEYWORDS), ([j.title for j in got], len(finders)))

sr_params = []


def sr_list(k):
    sr_params.append(k)
    return {"totalFound": 3, "content": [
        {"id": "a", "name": "Software Engineer", "location": {"city": "Bangalore", "country": "in"}, "releasedDate": "2026-11-01T00:00:00Z"},
        {"id": "b", "name": "Software Engineer", "location": {"city": "Pune", "country": "in"}, "releasedDate": "2026-11-01T00:00:00Z"},
        {"id": "c", "name": "Software Engineer", "location": {"city": "Hyderabad", "country": "in"}, "releasedDate": "2026-11-01T00:00:00Z"}]}


patched({"/postings/a": {"jobAd": {"sections": {"jobDescription": {"text": "<p>2+ years</p>"}}}, "postingUrl": "https://jobs.smartrecruiters.com/B/a"},
         "/postings/b": _gone(), "/postings/c": crawl.requests.RequestException("reset"), "/postings": sr_list})
got, serr = [], None
try:
    for j in crawl.smartrecruiters({"name": "Bosch", "slug": "BoschGroup"}):
        got.append(j)
except crawl.DetailsUnread as e:
    serr = e
check("smartrecruiters: India filtered on the server (country=in), 404 detail skips the job, other failures keep it unread",
      '"country": "in"' in sr_params[0] and [j.url.rsplit("/", 1)[1] for j in got] == ["a", "c-software-engineer"]
      and got[1].meta.get("detail") == "unread" and serr is not None, (sr_params, [j.url for j in got], repr(serr)))
patched({"/postings/": {"jobAd": {}}, "/postings": lambda k: {"totalFound": 5000, "content": []}})
try:
    list(crawl.smartrecruiters({"name": "Big", "slug": "Big"}))
    serr = None
except RuntimeError as e:
    serr = e
check("smartrecruiters: more India postings than the cap fails the read (partial listing)",
      serr is not None and not isinstance(serr, crawl.DetailsUnread) and "India postings" in str(serr), repr(serr))

# a stub keeps the posting's identity: same "<id>-<title slug>" URL as a full read, and its earlier text comes back
full = crawl.Job("Bosch", "VM Brakes BSW CAN Developer (Indian OEM)", "Bangalore, IN",
                 "https://jobs.smartrecruiters.com/BoschGroup/744000162443389-vm-brakes-bsw-can-developer-indian-oem-", None, "2+ years of C++")
patched({"/postings/744000162443389": crawl.requests.RequestException("429"), "/postings": {"totalFound": 1, "content": [
    {"id": "744000162443389", "name": "VM Brakes BSW CAN Developer (Indian OEM)", "location": {"city": "Bangalore", "country": "in"}}]}})
got = []
try:
    for j in crawl.smartrecruiters({"name": "Bosch", "slug": "BoschGroup"}):
        got.append(j)
except crawl.DetailsUnread:
    pass
filled = crawl.fill_unread(got, [full])
check("smartrecruiters: an unread stub has the same URL as the full read, and fill_unread restores its text",
      got and got[0].url == full.url and filled[0].text == full.text, ([j.url for j in got], [j.text for j in filled]))
stub = dataclasses.replace(full, url="https://jobs.smartrecruiters.com/BoschGroup/744000162443389", text="", meta={"detail": "unread"})
check("fill_unread: matches a stub to the earlier read by the leading numeric id", crawl.fill_unread([stub], [full])[0].text == full.text)
patched({"/postings": {"message": "error"}})
try:
    list(crawl.smartrecruiters({"name": "X", "slug": "X"}))
    serr = None
except RuntimeError as e:
    serr = e
check("smartrecruiters: an answer without a content list fails the read", serr is not None and not isinstance(serr, crawl.DetailsUnread), repr(serr))
calls = []


def sr_429(k):
    calls.append(k)
    return crawl.requests.RequestException("429")


patched({"/postings/": sr_429, "/postings": {"totalFound": 6, "content": [
    {"id": str(i), "name": "Software Engineer", "location": {"city": "Pune", "country": "in"}} for i in range(6)]}})
got = []
try:
    for j in crawl.smartrecruiters({"name": "X", "slug": "X"}):
        got.append(j)
except crawl.DetailsUnread:
    pass
check("smartrecruiters: after 3 failed detail calls in a row it stops calling and keeps the rest from the list",
      len(calls) == 3 and len(got) == 6 and all(j.meta.get("detail") == "unread" for j in got), (len(calls), len(got)))

finders = []


def or_two_pages(k):
    finders.append(k)
    rows = [{"Id": f"p{i}", "Title": "Software Engineer", "PrimaryLocation": "Pune, India"} for i in range(200)] if "offset=0," in k else \
        [{"Id": "q1", "Title": "Software Engineer II", "PrimaryLocation": "Pune, India"}]
    return {"items": [{"TotalJobsCount": 201, "requisitionList": rows}]}


patched({"recruitingCEJobRequisitionDetails": details, "recruitingCEJobRequisitions": or_two_pages})
got = list(crawl.oracle({"name": "X", "host": "x.oraclecloud.com", "site": "CX_1"}))
check("oracle: pages until the reported total (two pages of 200)", len(got) == 201 and len(finders) == 2, (len(got), len(finders)))


def or_big_keyword(k):
    if "keyword" not in k:
        return {"items": [{"TotalJobsCount": 11666, "requisitionList": []}]}
    return {"items": [{"TotalJobsCount": 5000, "requisitionList": [
        {"Id": f"{k[-40:]}{i}", "Title": "Branch Officer", "PrimaryLocation": "Pune, India"} for i in range(200)]}]}


patched({"recruitingCEJobRequisitionDetails": details, "recruitingCEJobRequisitions": or_big_keyword})
try:
    list(crawl.oracle({"name": "Kotak", "host": "x.oraclecloud.com", "site": "CX"}))
    oerr = None
except RuntimeError as e:
    oerr = e
check("oracle: a keyword search that hits the cap fails the read (partial listing)", oerr is not None and "read the first" in str(oerr), repr(oerr))

import coverage  # noqa: E402
check("coverage.failed_read: any '<ExceptionName>:' note and suspect reads fail; DetailsUnread and LinkedIn notes don't",
      all(coverage.failed_read(n) for n in ("TooManyRedirects: x", "error: zlib", "HTTPError: 429 — 3 fresh + 2 carried", "suspect read: 0 vs 12"))
      and not any(coverage.failed_read(n) for n in ("", "DetailsUnread: Workday detail call failed (429)", "12 fresh + 3 earlier kept (0 past the window)")))

lever_urls = []
crawl.get = lambda url, **kw: lever_urls.append(url) or []
list(crawl.lever({"name": "Employ", "slug": "employ", "region": "eu"}))
list(crawl.lever({"name": "X", "slug": "x"}))
check("lever: EU-hosted boards use api.eu.lever.co, others api.lever.co",
      lever_urls[0].startswith("https://api.eu.lever.co/") and lever_urls[1].startswith("https://api.lever.co/"), lever_urls)
crawl.get, crawl.post, crawl.SESSION = real_get, real_post, real_session

check("in_india: Workday's 'IND - Any Location (Remote)' is India; Indiana and 'City, IN' still are not",
      crawl.in_india("IND - Any Location (Remote)") and crawl.in_india("US - Remote / IND - Hyderabad")
      and not crawl.in_india("Indianapolis, IN") and not crawl.in_india("Greenwood, IN") and not crawl.in_india("Industry City, NY")
      and not crawl.in_india("IND - Indianapolis, IN") and not crawl.in_india("USA | IND - Indianapolis") and not crawl.in_india("IND: Plainfield, Indiana"))

print(f"\n{'ALL PASSED' if not failures else str(len(failures)) + ' FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
