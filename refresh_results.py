"""Only aggregate counts leave the local discovery caches."""
import csv
import json

import crawl as c


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def rows(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def report(folder, stage, day, out=None):
    out = out or c.OUT
    normal = folder / "normal"
    work = folder / ("deep" if stage == "deep" else "normal")
    boards = read(normal / "boards.json", {})
    retry = read(folder / "deep" / "boards.json", {})
    remote = rows(out / "remote-india.csv")
    yc = read(out / "yc-discovery.json", {})
    review = rows(out / "yc-openings.csv")
    portfolio = rows(out / "portfolio-openings.csv")
    checks = [entry for entry in read(out / "pay-checks.json", {}).values() if entry.get("attempted") == day]
    result = {
        "boards_attempted": len(boards),
        "boards_with_errors": sum(value != "read" for value in boards.values()),
        "boards_retried": len(retry),
        "employers_probed": sum(d == day for d in read(out / "probe-history.json", {}).values()),
        "verified_board_registry_size": len(read(out / "verified-boards.json", {})),
        "yc_checked": sum(company["checked"] == day for company in yc.values()),
        "yc_for_review": sum(row["checked"] == day for row in review),
        "portfolio_for_review": len(portfolio),
        "remote_for_review": len(remote),
        "remote_posted_above_floor": sum(row["pay"] == "Posted" for row in remote),
        "pay_lookups": len(checks),
        "employers_with_level_evidence": sum(bool(row["evidence"]) for row in checks),
    }
    if stage in ("boards", "normal", "deep"):
        jobs = rows(out / f"jobs-{day}.csv")
        leads = rows(out / f"leads-unverified-pay-{day}.csv")
        before = rows(folder / f"before-{stage}.csv")
        promoted = {row["url"] for row in before} & {row["url"] for row in jobs}
        result.update(shortlist=len(jobs), unverified=len(leads), pay_promotions=len(promoted),
                      reviewed_pay_matches=sum("• reviewed " in r.get("pay", "") for r in jobs),
                      remote_shortlisted=sum(r.get("source") == "Himalayas" for r in jobs),
                      remote_leads=sum(r.get("source") == "Himalayas" for r in leads))
    if stage in ("normal", "deep"):
        for name in ("roles", "sweep"):
            data = read(work / f"{name}.json", {})
            result[f"linkedin_{name}_completed"] = data.get("done", 0)
            result[f"linkedin_{name}_planned"] = data.get("total")
            result[f"linkedin_{name}_finished"] = bool(data.get("finished"))
    return result


def record(folder, stage, day):
    path = folder / "results.json"
    data = read(path, {})
    data[stage] = report(folder, stage, day)
    c.write_atomic(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    return data
