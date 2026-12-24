"""Compare staged dashboard inputs to the source run before publishing."""
import argparse
import csv
from pathlib import Path


def listings(folder, day):
    rows = {}
    for kind in ("jobs", "leads-unverified-pay"):
        with (folder / f"{kind}-{day}.csv").open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                key = row["url"]
                if not key or key in rows:
                    raise ValueError(f"{kind}: empty or repeated listing URL")
                if (kind == "jobs") == (row["pay_conf"] == "Unverified"):
                    raise ValueError(f"{kind}: wrong pay category")
                rows[key] = (kind, row["company"], row["title"], row["pay_conf"], row["pay"], row["source"])
    return rows


def verify(original, staged, day):
    expected = listings(original, day)
    actual = listings(staged, day)
    missing = len(expected.keys() - actual.keys())
    extra = len(actual.keys() - expected.keys())
    changed = sum(expected[k] != actual[k] for k in expected.keys() & actual.keys())
    if missing or extra or changed:
        raise ValueError(f"Listing mismatch: {missing} missing, {extra} extra, {changed} changed")
    print(f"Verified {len(actual)} listing URLs, sources and pay classifications")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("original", type=Path)
    parser.add_argument("staged", type=Path)
    parser.add_argument("day")
    args = parser.parse_args()
    verify(args.original, args.staged, args.day)
