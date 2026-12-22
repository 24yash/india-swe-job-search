"""Public India salary evidence. Only exact employer and engineering level matches can promote a lead."""
from datetime import date, datetime
import html
import json
import re
import time
from urllib.parse import urlsplit

import requests
from portals.sitemap import Robots


def key(name):
    return " ".join(re.findall("[a-z0-9]+", name.lower()))


def level(title):
    m = re.match(r"^(?:software(?: development)? engineer|sde|swe)\s*[-–:]?\s*(ii?|[12])\b"
                 r"(?!\s*(?:\+|years?\b|yrs?\b|yoe\b|[./–-]\s*\d|to\s+\d))", title, re.I)
    if not m:
        m = re.fullmatch(r"(?:backend|frontend|full[ -]?stack) (?:engineer|developer)\s*"
                         r"\((?:sde|swe)\s*[-–]?\s*(ii?|[12])\)", title, re.I)
    return (1 if m[1].lower() in ("1", "i") else 2) if m else None


def current(stamp, today, days):
    try:
        return 0 <= (date.fromisoformat(today) - date.fromisoformat(stamp[:10])).days <= days
    except (ValueError, TypeError):
        return False


def levels_page(text, name, today):
    scope = re.search(r"\*\*Scope:\*\* Software Engineer roles at (.+?) in India\s*$", text, re.M)
    updated = re.search(r"Last Updated: ([A-Za-z]+ \d+, \d{4})", text)
    if not scope or key(scope[1]) != key(name) or "**Currency:** INR" not in text or not updated:
        return []
    stamp = datetime.strptime(updated[1], "%B %d, %Y").date().isoformat()
    if not current(stamp, today, 180):
        return []
    table = text.partition("### Levels Breakdown")[2].split("\n\n")[0]
    if "| Level | Average First-Year Total Compensation |" not in table:
        return []
    return [dict(level=level(label), lpa=int(amount.replace(",", "")) / 100000,
                 basis="Levels.fyi India first-year total compensation average", asof=stamp)
            for label, amount in re.findall(r"^\| ([^|\n]+) \| ₹([\d,]+) \|\s*$", table, re.M)
            if level(label) and re.fullmatch(r"(?:software(?: development)? engineer|sde|swe)[ -]*(?:ii?|[12])", label, re.I)]


def weekday_page(text, name, today):
    updated = re.search(r'"dateModified"\s*:\s*"(\d{4}-\d\d-\d\d)', text)
    if not updated or not current(updated[1], today, 180):
        return []
    clean = re.sub(r"<(script|style)\b.*?</\1>", " ", text, flags=re.I | re.S)
    clean = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", clean)).split())
    if key(clean[:100].split(" Salary in India ")[0]) != key(name):
        return []
    pattern = (r"\b" + re.escape(name) + r" ((?:Software (?:Development )?Engineer|SDE|SWE)[ -]*(?:II?|[12]))"
               r" salary Median ₹[\d.]+ LPA · most earn ₹([\d.]+)[–-]([\d.]+) LPA · (\d+) salaries "
               r"Newest \1 salaries at " + re.escape(name) + r" Experience Fixed salary")
    return [dict(level=level(title), lpa=float(low), basis=f"Weekday India fixed pay, lower range ({n} reports)",
                 asof=updated[1]) for title, low, high, n in re.findall(pattern, clean, re.I)
            if int(n) >= 5 and 0 < float(low) <= float(high)]


def match(cache, name, title, floor, today):
    rank = level(title)
    if not rank:
        return None
    rows = [r for r in cache.get(key(name), {}).get("evidence", [])
            if r["level"] == rank and current(r["asof"], today, 180)]
    if not rows:
        return None
    low = min(rows, key=lambda r: r["lpa"])
    if floor <= low["lpa"] <= 500:
        return f"{low['basis']}, level {rank}, ₹{low['lpa']:g} LPA ({low['asof']}) {low['url']}"


def check(c, names, deep, wait=time.sleep, online=None):
    cache_file = c.OUT / "pay-checks.json"
    cache = json.loads(cache_file.read_text()) if cache_file.exists() else {}
    due = [n for n in names if not current(cache.get(key(n), {}).get("checked", ""), c.TODAY,
                                           29 if cache.get(key(n), {}).get("evidence") else 6)]
    rules = {}
    blocked = {host for r in cache.values() if r.get("attempted") == c.TODAY
               for host, value in r.get("status", {}).items() if value in (202, 403, 429)}
    total = len(due) if deep else min(18, len(due))
    for i, name in enumerate(due[:total], 1):
        if len(blocked) == 2:
            break
        slug = key(name).replace(" ", "-")
        if not slug or len(slug) > 90 or c.is_excluded_company(name):
            continue
        urls = [(f"https://www.levels.fyi/companies/{slug}/salaries/software-engineer/locations/india.md", levels_page),
                (f"https://www.weekday.works/salary/what-salary-does-{slug}-pay", weekday_page)]
        evidence, status = [], {}
        for url, parser in urls:
            host = urlsplit(url).netloc
            if host in blocked:
                status[host] = "paused"
                continue
            if host not in rules:
                rules[host] = Robots.load(c.SESSION.get, "https://" + host, c.UA["User-Agent"])
            if not rules[host].can_fetch(url):
                status[host] = "not allowed"
                continue
            if online:
                online()
            wait(3.2)
            try:
                response = c.SESSION.get(url, timeout=12, allow_redirects=False)
                status[host] = response.status_code
                if response.status_code in (202, 429, 403):
                    blocked.add(host)
                if response.status_code == 200:
                    evidence.extend(dict(r, url=url) for r in parser(response.text, name, c.TODAY))
            except (requests.RequestException, ValueError) as exc:
                status[host] = type(exc).__name__
        k = key(name)
        old = cache.get(k, {})
        if not evidence and not all(v in (200, 404) for v in status.values()):
            evidence = [r for r in old.get("evidence", []) if current(r["asof"], c.TODAY, 180)]
        complete = all(v in (200, 404) for v in status.values())
        cache[k] = dict(company=name, attempted=c.TODAY, checked=c.TODAY if complete or evidence else "",
                        evidence=evidence, status=status)
        c.write_atomic(cache_file, json.dumps(cache, ensure_ascii=False))
        print(f"Pay {i}/{total} • {name} • {len(evidence)} level rows • {status}", flush=True)
        if len(blocked) == 2:
            break
    return cache
