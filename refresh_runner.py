"""One detached refresh owner. The durable journal pins the run date, branch, task and progress."""
import argparse
from datetime import date, datetime
import fcntl
import csv
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
STATE = OUT / "refresh-run.json"
LOCK = OUT / ".refresh-run.lock"


def store(data):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, STATE)


def tasks(deep, publish):
    plan = ["tests", "boards", "discovery", "score-boards", "pay-boards", "rebuild-boards"]
    if publish:
        plan.insert(0, "prepare")
        plan.append("publish-boards")
    plan.extend(["linkedin", "score-normal", "pay-normal", "rebuild-normal"])
    if publish:
        plan.append("publish-normal")
    if deep:
        plan.extend(["deep-discovery", "deep-boards", "deep-linkedin", "score-deep", "pay-deep", "rebuild-deep"])
        if publish:
            plan.append("publish-deep")
    return plan


def runfolder(state):
    return OUT / "refresh-runs" / state["id"]


def progress(state):
    label = state.get("task", "")
    deep = label.startswith("deep-") or label.endswith("-deep")
    folder = runfolder(state) / ("deep" if deep else "normal")
    if "linkedin" in label:
        detail = []
        for key in ("roles", "sweep"):
            p = folder / (key + ".json")
            if p.exists():
                row = json.loads(p.read_text())
                done, total = row.get("done", 0), row.get("total")
                suffix = " finished" if row.get("finished") else " checking older jobs" if done == total else ""
                pct = f" ({done * 100 // total}%)" if total else ""
                detail.append(f"{key} {done}/{total or '?'}{pct}{suffix}")
        return " • ".join(detail)
    log = Path(state["log"])
    if label in ("boards", "discovery", "deep-discovery", "deep-boards") or label.startswith("pay-"):
        if log.exists():
            with log.open("rb") as f:
                f.seek(max(0, log.stat().st_size - 8192))
                for line in reversed(f.read().decode(errors="replace").splitlines()):
                    if re.match(r"^(Boards |Pay |Discovery |Portfolio |YC |Offline )", line):
                        m = re.search(r"(\d+)/(\d+)", line)
                        pct = f" ({int(m[1]) * 100 // int(m[2])}%)" if m and int(m[2]) else ""
                        return line[:118] + pct
                    if line.startswith("Starting "):
                        break
    return ""


def status(state, running):
    stage = state.get("task", "starting")
    if state["status"] != "done" and not running:
        stage = f"{stage} paused • use --resume"
    if list(runfolder(state).glob("*/partial-*.json")):
        stage += " (partial LinkedIn results)"
    return " • ".join(str(x) for x in [datetime.now().strftime("[%H:%M]"), state["date"], stage,
                   progress(state), state.get("counts"), state.get("pr")] if x)


def snapshot(day):
    target = OUT / f"pre-refresh-{day}"
    if target.exists():
        return
    folder = OUT / f".pre-refresh-{day}-{os.getpid()}"
    folder.mkdir()
    for name in ("raw", "job-archive.json", "seen.json", "bank-history.json", "sweep-state.json",
                 "source-counts.json", "pay-checks.json", "verified-boards.json", "yc-discovery.json"):
        src = OUT / name
        if src.is_dir():
            shutil.copytree(src, folder / name)
        elif src.exists():
            shutil.copy2(src, folder / name)
    shutil.copy2(ROOT / "tiers.json", folder)
    folder.rename(target)


def execute(cmd, state, lock):
    with subprocess.Popen(cmd, pass_fds=(lock.fileno(),)) as proc:
        while True:
            try:
                rc = proc.wait(timeout=60)
                if rc:
                    raise subprocess.CalledProcessError(rc, cmd)
                return
            except subprocess.TimeoutExpired:
                print(status(state, True), flush=True)


def worker(state, lock):
    os.environ["JOB_SEARCH_DATE"] = state["date"]
    for secret in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        os.environ.pop(secret, None)
    state.update(pid=os.getpid(), status="running")
    store(state)
    awake = subprocess.Popen(["caffeinate", "-ims", "-w", str(os.getpid())]) if shutil.which("caffeinate") else None
    try:
        import refresh_publish as publisher
        from refresh_results import record
        snapshot(state["date"])
        runfolder(state).mkdir(parents=True, exist_ok=True)
        for item in tasks(state["deep"], state["publish"]):
            if item in state["complete"]:
                continue
            state["task"] = item
            store(state)
            print("Starting", item, datetime.now().isoformat(timespec="seconds"), flush=True)
            if item == "prepare":
                publisher.online(lambda: publisher.prepare(state, lambda: store(state)))
            elif item == "tests":
                for test in sorted((ROOT / "tests").glob("test_*.py")):
                    execute([sys.executable, "-B", test, "."], state, lock)
                execute(["node", "--test", "tests/test_dashboard.js"], state, lock)
            elif item.startswith("publish-"):
                stage = item.split("-")[1]
                publisher.online(lambda: publisher.publish(state, lambda: store(state), stage))
                state.pop("publishing", None)
            elif item.startswith(("score-", "rebuild-")):
                execute([sys.executable, "-u", "crawl.py", "--rescore"], state, lock)
                prefix, stage = item.split("-")
                if prefix == "score":
                    shutil.copy2(OUT / f"leads-unverified-pay-{state['date']}.csv",
                                 runfolder(state) / f"before-{stage}.csv")
                else:
                    record(runfolder(state), stage, state["date"])

                def count(prefix):
                    with (OUT / f"{prefix}-{state['date']}.csv").open() as f:
                        return sum(1 for _ in csv.DictReader(f))
                state["counts"] = f"{count('jobs')} shortlist, {count('leads-unverified-pay')} leads"
            else:
                deep = item.startswith("deep-") or item.endswith("-deep")
                folder = runfolder(state) / ("deep" if deep else "normal")
                task = item.removeprefix("deep-")
                if item.startswith("pay-"):
                    folder, task = runfolder(state) / item, "pay"
                if task == "linkedin" and state.get("wait_pid"):
                    while True:
                        try:
                            os.kill(state["wait_pid"], 0)
                        except ProcessLookupError:
                            break
                        state["task"] = "waiting for prior LinkedIn pass"
                        store(state)
                        print(status(state, True), flush=True)
                        time.sleep(60)
                    state.pop("wait_pid")
                    state["task"] = item
                    store(state)
                execute([sys.executable, "-u", "refresh_search.py", task, folder] +
                        (["--deep"] if deep else []), state, lock)
            state["complete"].append(item)
            store(state)
        state.update(task="done", status="done")
        store(state)
        print(status(state, True), flush=True)
    except BaseException:
        state["status"] = "paused"
        store(state)
        traceback.print_exc()
        raise
    finally:
        if awake:
            awake.terminate()


def main():
    os.chdir(ROOT)
    OUT.mkdir(exist_ok=True)
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--normal", "--no-deep", action="store_true", help="full boards, standard LinkedIn and smaller discovery/pay batches")
    group.add_argument("--deep", action="store_true", help="normal plus full discovery, retries and expanded LinkedIn (default)")
    group.add_argument("--resume", action="store_true", help="resume the last run even after midnight")
    group.add_argument("--status", action="store_true")
    ap.add_argument("--pr", type=int, help="append only aggregate counts to this existing open PR")
    ap.add_argument("--wait-for-pid", type=int, help="delay LinkedIn until an older refresh process exits")
    ap.add_argument("--local", action="store_true", help="skip GitHub publication")
    ap.add_argument("--foreground", action="store_true")
    ap.add_argument("--worker-fd", type=int, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.pr is not None and (args.pr <= 0 or args.local or args.resume or args.status):
        ap.error("--pr requires a positive PR number and a new publishing run")
    if args.wait_for_pid is not None and (args.wait_for_pid <= 1 or args.resume or args.status):
        ap.error("--wait-for-pid requires an existing process ID and a new run")
    if args.worker_fd is not None:
        with os.fdopen(args.worker_fd, "r+") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            worker(json.loads(STATE.read_text()), fd)
        return
    if args.status and not LOCK.exists():
        print("No refresh yet.")
        return
    with LOCK.open("r" if args.status else "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            active = False
        except BlockingIOError:
            active = True
        existing = json.loads(STATE.read_text()) if STATE.exists() else None
        if args.status or active:
            if existing:
                print(status(existing, active))
                print("Log", existing["log"])
            else:
                print("No refresh yet.")
            if active and not args.status:
                raise SystemExit("Already running. No duplicate started.")
            return
        if args.resume:
            if not existing or existing["status"] == "done":
                raise SystemExit("No unfinished run.")
            state = existing
            if args.local and state["publish"]:
                raise SystemExit("This run publishes to GitHub. Resume using ./refresh-pr.sh --resume.")
        else:
            if existing and existing["status"] != "done":
                raise SystemExit("An unfinished run exists. Use --resume.")
            day = date.fromisoformat(os.environ.get("JOB_SEARCH_DATE") or date.today().isoformat()).isoformat()
            ident = day + "-" + datetime.now().strftime("%H%M%S-%f")
            state = dict(id=ident, date=day, deep=not args.normal, publish=not args.local,
                         wait_pid=args.wait_for_pid, pr_number=args.pr,
                         status="starting", complete=[], log=str(OUT / f"refresh-{ident}.log"))
        state["status"] = "starting"
        store(state)
        if args.foreground:
            worker(state, lock)
            return
        with open(state["log"], "a") as log:
            subprocess.Popen([sys.executable, "-u", __file__, "--worker-fd", str(lock.fileno())],
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, pass_fds=(lock.fileno(),))
        print(f"Started {'deep' if state['deep'] else 'normal'} refresh for {state['date']}.")
        print("Log", state["log"])
        print("Check with ./refresh-pr.sh --status")


if __name__ == "__main__":
    main()
