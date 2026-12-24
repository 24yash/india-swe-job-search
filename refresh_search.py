"""Resumable source, discovery and pay passes. State lives under the private output folder."""
import argparse
import collections
import concurrent.futures
import csv
import json
from pathlib import Path
import re
import socket
import time
from urllib.parse import urlencode, urlsplit

import requests
import crawl as c
import discover_ats as ats
import discover_yc as yc
import pay_checks as pay
from portals.sitemap import Robots


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    c.write_atomic(path, json.dumps(data, ensure_ascii=False))


def csv_rows(path):
    if path.exists():
        with path.open(encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    return []


_online_until = 0


def wait_online():
    global _online_until
    if time.monotonic() < _online_until:
        return
    while True:
        for host in ("github.com", "www.linkedin.com"):
            try:
                with socket.create_connection((host, 443), timeout=10):
                    _online_until = time.monotonic() + 45
                    return
            except OSError:
                pass
        print("Offline • waiting for network", flush=True)
        time.sleep(60)


def eligible(name):
    return bool(name and c.norm(name) and len(name) < 110 and name.isprintable()
                and not re.search(r"[<>@/\\]|^[=+\-]|\b(?:jobs|staffing|recruitment)\b", name, re.I)
                and not c.is_excluded_company(name))


def bank():
    return {c.norm(x["name"]): x for x in c.TIERS["known"]}


def board_id(x):
    return x.get("portal") or x["ats"], x.get("slug", "").lower()


def identity(name, platform, slug, board_name, linked):
    if board_name:
        return eligible(board_name) and pay.key(name) == pay.key(board_name)
    return (linked and platform in ("lever", "ashby") and len(c.norm(name)) >= 4
            and re.sub("[^a-z0-9]", "", slug.lower()) == c.norm(name))


def posting_date(value):
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    try:
        stamp = c.parse_ts(value)
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return ""
    return stamp.date().isoformat() if stamp else ""


def portfolio(folder, deep):
    found = {}
    listings = {}
    for network in (8672, 222):  # Accel and General Catalyst
        for query in (["software engineer", "backend", "developer", "sde", "founding engineer"]
                      if deep else ["software engineer"]):
            received, previous = 0, None
            for page in range(1000 if deep else 2):
                cache = folder / f"vc-{network}-{query}-{page}.json"
                if not cache.exists():
                    wait_online()
                    time.sleep(2)
                    try:
                        r = c.SESSION.post(f"https://api.getro.com/api/v2/collections/{network}/search/jobs",
                                           headers={"Accept": "application/json"},
                                           json={"hitsPerPage": 100, "page": page, "query": query,
                                                 "filters": {"searchable_locations": ["India"]}},
                                           timeout=20, allow_redirects=False)
                        if r.status_code in (403, 429):
                            print(f"Portfolio feed paused • HTTP {r.status_code}", flush=True)
                            c.write_atomic(c.OUT / "portfolio-openings.csv",
                                           c.csv_text(("company", "title", "location", "posted", "url"), listings.values()))
                            return found
                        r.raise_for_status()
                        result = r.json()["results"]
                        jobs = result["jobs"]
                        rows = [(j["organization"]["name"], j.get("url") or "") for j in jobs
                                if j.get("organization") and j["organization"].get("name")]
                        matches = []
                        for job in jobs:
                            company = (job.get("organization") or {}).get("name", "")
                            url = job.get("url") or ""
                            if not eligible(company) or not c.title_ok(job.get("title") or "") or not url.startswith("https://"):
                                continue
                            locations = job.get("locations") or job.get("searchable_locations") or ""
                            locations = ", ".join(map(str, locations)) if isinstance(locations, list) else str(locations)
                            if not c.in_india(locations):
                                continue
                            matches.append(dict(company=company, title=yc.csv_value(job["title"]), location=yc.csv_value(locations),
                                                posted=posting_date(job.get("created_at")), url=url))
                        save(cache, {"count": len(jobs), "total": result["count"], "rows": rows, "matches": matches})
                    except (requests.RequestException, KeyError, ValueError, TypeError) as e:
                        print(f"Portfolio {network} unavailable • {e}", flush=True)
                        break
                result = read(cache, {})
                for name, url in result["rows"]:
                    if eligible(name):
                        found.setdefault(name, set()).add(url)
                listings.update({row["url"]: row for row in result["matches"]})
                received += result["count"]
                print(f"Portfolio {network} {query} • {received}/{result['total']}", flush=True)
                if not result["count"] or received >= result["total"] or previous == result["rows"]:
                    break
                previous = result["rows"]
    c.write_atomic(c.OUT / "portfolio-openings.csv",
                   c.csv_text(("company", "title", "location", "posted", "url"), listings.values()))
    return found


REMOTE_NORMAL = ("software engineer", "backend", "junior developer", "associate software engineer")
REMOTE_DEEP = ("platform", "full stack", "developer", "founding engineer", "SDE", "Java", "product engineer")


def remote_openings(folder, deep):
    """Keep the source and original apply link. Descriptions stay in the private scoring cache."""
    output = c.OUT / "remote-india.csv"
    columns = ("company", "title", "posted", "expires", "pay", "salary", "source", "url")
    rows = {}
    candidates = c.OUT / "remote-candidates.json"
    prior = read(candidates, {})
    if deep and prior.get("date") == c.TODAY:
        rows.update({r["source"]: r for r in prior["jobs"]})

    def checkpoint():
        save(candidates, {"date": c.TODAY, "jobs": list(rows.values())})
        c.write_atomic(output, c.csv_text(columns, [{k: r[k] for k in columns} for r in rows.values()]))

    queries = REMOTE_NORMAL + (REMOTE_DEEP if deep else ())
    tracked = bank()
    for query in queries:
        previous = None
        for page in range(1, 1001 if deep else 3):
            cache = folder / f"remote-{query}-{page}.json"
            if not cache.exists():
                wait_online()
                time.sleep(4)
                try:
                    response = c.SESSION.get("https://himalayas.app/jobs/api/search", timeout=20,
                        params=dict(country="IN", exclude_worldwide="true", q=query, ai_training="hide",
                                    employment_type="Full Time", seniority="Entry-level,Mid-level", sort="recent", page=page))
                    response.raise_for_status()
                    jobs = response.json()["jobs"]
                except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                    print(f"Remote search paused • {exc}", flush=True)
                    checkpoint()
                    return
                batch = []
                for j in jobs:
                    name, title = j.get("companyName", ""), j.get("title", "")
                    guid, url = j.get("guid") or "", j.get("applicationLink") or ""
                    posted, expires = posting_date(j.get("pubDate")), posting_date(j.get("expiryDate"))
                    if (not eligible(name) or not c.title_ok(title) or j.get("employmentType") != "Full Time"
                            or "India" not in (j.get("locationRestrictions") or [])
                            or not guid.startswith("https://himalayas.app/") or not url.startswith("https://")
                            or not c.days_ago(c.PROFILE["max_age_days"]) <= posted <= c.TODAY
                            or expires <= c.TODAY or tracked.get(c.norm(name), {}).get("pay") == "below"):
                        continue
                    low, high = j.get("minSalary"), j.get("maxSalary")
                    salary, confidence = "", "Unverified"
                    months = {"annual": 1, "monthly": 12}.get(j.get("salaryPeriod"))
                    if j.get("currency") == "INR" and months:
                        salary = pay.inr_range(low, high, months)
                        floor = 100000 * c.PROFILE["min_pay_lpa"]
                        if salary and high * months < floor:
                            continue
                        if salary:
                            confidence = "Posted" if low * months >= floor else "Overlap"
                    batch.append(dict(company=name, title=yc.csv_value(title), posted=posted, expires=expires,
                                      pay=confidence, salary=salary, source=guid, url=url,
                                      text=c.strip_html(j.get("description") or "")))
                save(cache, dict(count=len(jobs), batch=batch, ids=[j.get("guid") for j in jobs]))
            result = read(cache, {})
            if not result["count"] or (result.get("ids") and previous == result["ids"]):
                break
            previous = result.get("ids")
            rows.update({item["source"]: item for item in result["batch"] if item["expires"] > c.TODAY})
            print(f"Remote India {query} page {page} • {len(rows)} review candidates", flush=True)
    checkpoint()


def yc_scan(folder, deep):
    known = {c.norm(x["name"]) for x in c.company_sources() + c.TIERS["known"]}
    rules = Robots.load(c.SESSION.get, yc.HOST, c.UA["User-Agent"])

    def fetch(path):
        url = yc.HOST + path
        if not rules.can_fetch(url):
            raise ValueError("YC robots policy")
        wait_online()
        time.sleep(1.5)
        response = c.SESSION.get(url, timeout=20, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"YC HTTP {response.status_code}")
        return response.text

    marker = folder / "yc-batch.json"
    if not marker.exists():
        save(marker, [k for k, v in read(c.OUT / "yc-discovery.json", {}).items() if v["checked"] == c.TODAY])
    prior = set(read(marker, []))
    finished = sum(v["checked"] == c.TODAY and k not in prior
                   for k, v in read(c.OUT / "yc-discovery.json", {}).items())
    try:
        yc.discover(fetch, c.OUT, known, max(0, (100000 if deep else 20) - finished), checkpoint=True)
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"YC incomplete • {exc}", flush=True)


def recent_leads():
    rows = csv_rows(c.OUT / f"leads-unverified-pay-{c.TODAY}.csv")
    return [r for r in rows if c.days_ago(c.PROFILE["max_age_days"]) <= r["posted"] <= c.TODAY
            and eligible(r["company"])]


def candidates(portfolios, sources):
    tracked = bank()
    direct = {c.norm(x["name"]) for x in sources}
    activity = collections.Counter(r["company"] for r in recent_leads())
    names = set(activity) | set(portfolios)
    for row in csv_rows(c.OUT / f"company-bank-{c.TODAY}.csv"):
        names.add(row["company"])
        activity[row["company"]] += int(row["fitting_today"]) * 2
    for company in tracked.values():
        names.add(company["name"])
    for row in read(c.OUT / "yc-discovery.json", {}).values():
        if row["checked"] == c.TODAY:
            names.add(row["company"])
            activity[row["company"]] += int(bool(row["jobs"]))
    failures = {}
    missing = set()
    for x in sources:
        note = (c.load_raw(x["name"])[1] or {}).get("note", "")
        if note:
            failures[x["name"]] = note[:160]
            if re.search(r"\b404\b", note):
                missing.add(x["name"])
                names.add(x["name"])
    save(c.OUT / "board-health.json", failures)
    history = read(c.OUT / "probe-history.json", {})
    def rank(name):
        tier = tracked.get(c.norm(name), {})
        return (history.get(name, ""), name not in missing, name not in portfolios,
                -activity[name], tier.get("pay") != "likely", name.casefold())
    return sorted((n for n in names if eligible(n) and tracked.get(c.norm(n), {}).get("pay") != "below"
                   and (n in missing or not any(c.same_or_alias(c.norm(n), k) for k in direct))), key=rank)


def linked_refs(links):
    hosts = {"jobs.ashbyhq.com": "ashby", "jobs.lever.co": "lever",
             "job-boards.greenhouse.io": "greenhouse", "boards.greenhouse.io": "greenhouse",
             "jobs.smartrecruiters.com": "smartrecruiters", "apply.workable.com": "workable"}
    for link in links:
        try:
            url = urlsplit(link)
        except ValueError:
            continue
        platform = hosts.get(url.hostname)
        slug = url.path.split("/")[1] if "/" in url.path else ""
        if url.scheme == "https" and platform and re.fullmatch(r"[\w.-]{1,90}", slug, re.ASCII):
            yield platform, slug


def probe(slug, platform, paused):
    if platform in paused:
        return None
    url, parse = ats.PROBES[platform]
    def fetch(address):
        time.sleep(1.2)
        r = c.SESSION.get(address, timeout=12, allow_redirects=False)
        if r.status_code in (429, 403):
            paused.add(platform)
            print(f"Board discovery paused • {platform} HTTP {r.status_code}", flush=True)
        if r.status_code != 200:
            raise ValueError(r.status_code)
        return r.json()
    try:
        names, company = parse(fetch(url.format(s=slug)))
        india = sum(c.in_india(n) or str(n).lower() == "in" for n in names)
        if india and platform == "greenhouse":
            company = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}").get("name")
        return slug, platform, len(names), india, company
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
        return None


def register_yc_boards():
    """Promote screened YC companies only after reading their actual role pages."""
    from portals import ycjobs
    registry = c.OUT / "verified-boards.json"
    verified = read(registry, {})
    sources = c.company_sources()
    taken = {c.norm(s["name"]) for s in sources}
    slugs = {s["slug"] for s in sources if s.get("portal") == "ycjobs"}
    for slug, entry in read(c.OUT / "yc-discovery.json", {}).items():
        name = entry["company"]
        if (entry["checked"] != c.TODAY or slug in slugs or not eligible(name)
                or c.norm(name) in taken or c.raw_path(name).exists()
                or not any(ycjobs.eligible(slug, j) for j in entry["jobs"])):
            continue
        spec = dict(name=name, ats="portal", portal="ycjobs", slug=slug, type="YC startup",
                    quality=9, pay="unclear", pay_note="Verify compensation")
        jobs, unread = [], ""
        try:
            jobs.extend(ycjobs.fetch(spec, c))
        except c.DetailsUnread as exc:
            unread = f"DetailsUnread: {exc}"
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"YC board incomplete • {name} • {type(exc).__name__}", flush=True)
            if getattr(getattr(exc, "response", None), "status_code", None) in (403, 429):
                break
            continue
        if any(c.india_eligible(j) and j.text for j in jobs):
            verified[name] = spec
            save(registry, verified)
            c.save_board(name, jobs, None, unread)
            taken.add(c.norm(name))
            print(f"Verified YC board • {name} • {len(jobs)} postings", flush=True)


def discover(folder, deep):
    yc_scan(folder, deep)
    register_yc_boards()
    links = portfolio(folder, deep)
    portfolio_names = list(links)
    remote_openings(folder, deep)
    remote_names = [row["company"] for row in csv_rows(c.OUT / "remote-india.csv")]
    reviewed_names = list(dict.fromkeys(row["company"] for row in c.manual_records()
                                        if eligible(row.get("company"))))
    for name in remote_names + reviewed_names:
        links.setdefault(name, set())
    sources = [x for x in c.company_sources() if x["ats"] != "linkedin"]
    known = bank()
    registry = c.OUT / "verified-boards.json"
    verified = read(registry, {})
    history = read(c.OUT / "probe-history.json", {})
    existing = {board_id(x) for x in sources}
    named = {c.norm(x["name"]): x["name"] for x in sources}
    owners = {c.raw_path(x["name"]): x for x in c.company_sources()}
    plan = folder / "prospects.json"
    if not plan.exists():
        queue = [n for n in candidates(links, sources) if history.get(n) != c.TODAY]
        save(plan, queue if deep else queue[:18])
    queue = read(plan, [])
    startup = [v["company"] for v in read(c.OUT / "yc-discovery.json", {}).values()
               if v["checked"] == c.TODAY and v["jobs"]]
    save(folder / "extra-searches.json", {
        "portfolio": portfolio_names,
        "remote": remote_names,
        "reviewed": reviewed_names,
        "startup": startup,
        "fallback": list(read(c.OUT / "board-health.json", {})),
    })
    paused = set()
    for i, name in enumerate(queue, 1):
        if history.get(name) == c.TODAY:
            continue
        wait_online()
        tier = known.get(c.norm(name), {})
        urls = links.get(name, set()) | {tier.get("careers_url") or ""}
        refs = set(linked_refs(urls))
        variants = ats.slug_variants(name)[:2 if deep else 1]
        # Lever and Ashby do not identify the employer in their responses. Only follow sourced links there.
        probes = sorted(refs) + [(a, s) for s in variants for a in ("greenhouse", "smartrecruiters", "workable")]
        owner = owners.get(c.raw_path(name))
        if named.get(c.norm(name), name) != name:
            continue
        if owner and (owner["name"] != name or owner["ats"] == "linkedin"):
            continue
        for platform, slug in dict.fromkeys(probes):
            if (platform, slug.lower()) in existing:
                continue
            hit = probe(slug, platform, paused)
            if not hit or not hit[3]:
                continue
            if not identity(name, platform, slug, hit[4], (platform, slug) in refs):
                print(f"Review board identity • {name} {platform}/{slug}", flush=True)
                continue
            proposed = dict(name=name, ats=platform, slug=slug, quality=tier.get("quality", 8),
                            type=tier.get("type", "Discovered product company"), pay="unclear",
                            pay_note="Verify compensation")
            if platform == "workable":
                proposed.update(ats="portal", portal="workable")
            try:
                jobs = list(c.FETCHERS[proposed["ats"]](proposed))
            except Exception as e:
                print(f"Could not validate {name} • {type(e).__name__}", flush=True)
                continue
            if not any(c.india_eligible(j) and c.title_ok(j.title) and j.text for j in jobs):
                continue
            if owner and not re.search(r"\b404\b", (c.load_raw(name)[1] or {}).get("note", "")):
                continue
            verified[name] = proposed
            save(registry, verified)
            existing.add(board_id(proposed))
            named[c.norm(name)] = name
            owners[c.raw_path(name)] = proposed
            c.save_board(name, jobs, None)
            print(f"Verified board • {name} {platform}/{slug}", flush=True)
            break
        history[name] = c.TODAY
        save(c.OUT / "probe-history.json", history)
        print(f"Discovery {i}/{len(queue)} • {name}", flush=True)


def write_pay_queue(leads, cache):
    groups = collections.defaultdict(list)
    for row in leads:
        if pay.match(cache, row["company"], row["title"], c.PROFILE["min_pay_lpa"], c.TODAY):
            continue
        groups[row["company"], row["title"], row["location"]].append(row)
    rows = []
    for (company, title, location), group in groups.items():
        best = max(group, key=lambda r: (r.get("new") == "NEW", r["posted"]))
        history = cache.get(pay.key(company), {})
        status = history.get("status", {})
        query = urlencode({"q": f'"{company}" "{title}" India salary {location}'})
        rows.append(dict(company=yc.csv_value(company), role=yc.csv_value(title), location=yc.csv_value(location),
                         leads=len(group), new=sum(r.get("new") == "NEW" for r in group),
                         level=pay.level(title) or "", posted=best["posted"], job=yc.csv_value(best["url"]),
                         attempted=history.get("attempted", ""),
                         sources=", ".join(f"{k} {v}" for k, v in status.items()),
                         search="https://www.google.com/search?" + query))
    rows.sort(key=lambda r: (-r["new"], -r["leads"], not r["level"], r["company"], r["role"]))
    fields = ("company", "role", "location", "leads", "new", "level", "posted", "job", "attempted", "sources", "search")
    c.write_atomic(c.OUT / f"pay-priority-{c.TODAY}.csv", c.csv_text(fields, rows))


def salaries(folder, deep):
    leads = recent_leads()
    counts = collections.Counter(r["company"] for r in leads)
    ranked = {r["company"] for r in leads if pay.level(r["title"])}
    for row in csv_rows(c.OUT / "portfolio-openings.csv"):
        if c.days_ago(c.PROFILE["max_age_days"]) <= row["posted"] <= c.TODAY and eligible(row["company"]):
            counts[row["company"]] += 1
            if pay.level(row["title"]):
                ranked.add(row["company"])
    for row in csv_rows(c.OUT / "remote-india.csv"):
        if row["pay"] == "Unverified" and eligible(row["company"]):
            counts[row["company"]] += 1
            if pay.level(row["title"]):
                ranked.add(row["company"])
    for row in csv_rows(c.OUT / "yc-openings.csv"):
        if row["checked"] == c.TODAY and eligible(row["company"]) and row["pay"] == "Unverified":
            counts[row["company"]] += 1
    path = folder / "pay-plan.json"
    if not path.exists():
        history = read(c.OUT / "pay-checks.json", {})
        new = collections.Counter(r["company"] for r in leads if r.get("new") == "NEW")
        names = sorted(counts, key=lambda n: (not new[n], n not in ranked, -new[n],
                                             history.get(pay.key(n), {}).get("attempted", ""), -counts[n], n))
        names = [n for n in names if history.get(pay.key(n), {}).get("attempted") != c.TODAY
                 and not pay.current(history.get(pay.key(n), {}).get("checked", ""), c.TODAY,
                                     29 if history.get(pay.key(n), {}).get("evidence") else 6)]
        save(path, names if deep else names[:18])
    names = read(path, [])
    pending = [n for n in names if c.PAY_CHECKS.get(pay.key(n), {}).get("attempted") != c.TODAY]
    wait_online()
    cache = pay.check(c, pending, deep, online=wait_online)
    write_pay_queue(leads, cache)
    rows = []
    for row in leads:
        name = row["company"]
        evidence = pay.match(cache, name, row["title"], c.PROFILE["min_pay_lpa"], c.TODAY)
        rows.append({"company": yc.csv_value(name), "role": yc.csv_value(row["title"]),
                     "result": evidence or "Unverified", "checked": cache.get(pay.key(name), {}).get("attempted", ""),
                     "url": yc.csv_value(row["url"])})
    for filename in ("portfolio-openings.csv", "yc-openings.csv", "remote-india.csv"):
        for row in csv_rows(c.OUT / filename):
            name = row["company"]
            evidence = pay.match(cache, name, row["title"], c.PROFILE["min_pay_lpa"], c.TODAY)
            rows.append({"company": yc.csv_value(name), "role": yc.csv_value(row["title"]),
                         "result": row.get("salary") or evidence or "Unverified",
                         "checked": cache.get(pay.key(name), {}).get("attempted", ""), "url": yc.csv_value(row["url"])})
    review = c.OUT / f"pay-review-{c.TODAY}.csv"
    merged = {row["url"]: row for row in csv_rows(review) if not row["url"].startswith("https://himalayas.app/")}
    merged.update({row["url"]: row for row in rows})
    c.write_atomic(review, c.csv_text(("company", "role", "result", "checked", "url"), merged.values()))
    print(f"Pay • {len(names)} planned • {sum(r['result'] != 'Unverified' for r in rows)} rows with evidence or posted ranges", flush=True)


def boards(folder, deep):
    ctx = c.build_context(argparse.Namespace(max_age=c.PROFILE["max_age_days"]))
    done = read(folder / "boards.json", {})
    sources = [x for x in ctx["companies"] if x["ats"] != "linkedin"]
    if deep:
        failures = read(c.OUT / "board-health.json", {})
        sources = [x for x in sources if x["name"] in failures and
                   not re.search(r"\b(403|404|401)\b", failures[x["name"]])]
    pending = [x for x in sources if x["name"] not in done]

    wait_online()

    def run(x):
        wait_online()
        if x["ats"] == "workday":
            time.sleep(3)
        name, err = c.crawl(x, ctx)
        if err and re.search("ConnectionError|Timeout|ChunkedEncoding", err):
            wait_online()
            time.sleep(12)
            name, err = c.crawl(x, ctx)
        return name, err

    with concurrent.futures.ThreadPoolExecutor(12) as pool, concurrent.futures.ThreadPoolExecutor(2) as wd:
        futures = [(wd if x["ats"] == "workday" else pool).submit(run, x) for x in pending]
        for f in concurrent.futures.as_completed(futures):
            name, err = f.result()
            done[name] = err or "read"
            save(folder / "boards.json", done)
            print(f"Boards {len(done)}/{len(sources)} • {name}", flush=True)


def extra_companies(groups, baseline, below, state, deep):
    """Share normal search slots across feeds, rotating least recently searched employers first."""
    if isinstance(groups, list):  # A refresh started before grouped checkpoints.
        groups = {"saved": groups}
    taken = {c.norm(n) for n in baseline} | below

    def candidates_for(names):
        for name in sorted(dict.fromkeys(names), key=lambda n: state.get(c.norm(n), "")):
            key = c.norm(name)
            if not eligible(name) or state.get(key) == c.TODAY:
                continue
            if any(c.same_or_alias(key, k) for k in taken) or c.board_returns_postings(name):
                continue
            taken.add(key)
            yield name

    feeds = collections.deque(candidates_for(names) for names in groups.values())
    selected = []
    while feeds and (deep or len(selected) < 8):
        feed = feeds.popleft()
        name = next(feed, None)
        if name:
            selected.append(name)
            feeds.append(feed)
    return selected


def linkedin(folder, deep):
    ctx = c.build_context(argparse.Namespace(max_age=c.PROFILE["max_age_days"]))
    sources = [x for x in ctx["companies"] if x["ats"] == "linkedin"]
    if deep:
        c.PROFILE["linkedin"]["queries"] = list(dict.fromkeys(c.PROFILE["linkedin"]["queries"] + [
            "founding engineer", "product engineer", "remote backend engineer India", "distributed systems engineer",
            "startup software engineer", "remote software engineer India", "platform developer"]))
    extra = read(folder / "extra-searches.json", [])
    for x in sources:
        sweep = "sweep_companies" in x
        path = folder / ("sweep.json" if sweep else "roles.json")
        progress = read(path, {"done": 0})
        if sweep:
            if "companies" not in progress:
                base = x["sweep_companies"]
                progress["companies"] = base + extra_companies(
                    extra, base, x["skip_companies"], ctx["sweep_state"], deep)
            x["sweep_companies"] = progress["companies"]
        x.update(query_progress=progress, progress_path=path)
        save(path, progress)
    def run(x):
        if x["query_progress"].get("finished"):
            return
        wait_online()
        _, error = c.crawl(x, ctx)
        if error and re.search("ConnectionError|Timeout|ChunkedEncoding", error):
            wait_online()
            time.sleep(30)
            _, error = c.crawl(x, ctx)
        if error:
            if re.search("ConnectionError|Timeout|ChunkedEncoding", error):
                raise RuntimeError(f"Network still unavailable. Resume from {x['progress_path']}")
            save(folder / ("partial-" + x["progress_path"].name), {"reason": error})
            print(f"Partial LinkedIn pass • {error}", flush=True)
        else:
            x["query_progress"]["finished"] = True
            save(x["progress_path"], x["query_progress"])
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(run, sources))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task", choices=["boards", "discovery", "linkedin", "pay"])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--deep", action="store_true")
    a = ap.parse_args()
    a.folder.mkdir(parents=True, exist_ok=True)
    c.DEEP = a.deep
    {"boards": boards, "discovery": discover, "linkedin": linkedin, "pay": salaries}[a.task](a.folder, a.deep)


if __name__ == "__main__":
    main()
