"""Opt-in publication of counts to one PR. No local staging or pushing the working tree."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import time

from refresh_results import report

MUTATION = """mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""


def insist(condition, message):
    if not condition:
        raise RuntimeError(message)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def gh(env, *args, payload=None):
    text = subprocess.run(["gh", *args], text=True, env=env, stdout=subprocess.PIPE,
                          input=json.dumps(payload) if payload is not None else None,
                          timeout=90, check=True).stdout
    return json.loads(text) if text.strip() else None


def authenticate():
    remote = git("remote", "get-url", "--all", "origin")
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)\.git", remote)
    insist(match and git("remote", "get-url", "--push", "--all", "origin") == remote,
           "Expected one matching GitHub HTTPS remote for fetch and push")
    owner, name = match.groups()
    for role in ("AUTHOR", "COMMITTER"):
        ident = git("var", f"GIT_{role}_IDENT")
        insist(re.fullmatch(rf"{re.escape(owner)} <(?:\d+\+)?{re.escape(owner)}@users\.noreply\.github\.com> \d+ [+-]\d+",
                            ident), f"Set the repository {role} to the owner's GitHub name and noreply address")
    token = subprocess.check_output(["gh", "auth", "token", "--hostname", "github.com", "--user", owner],
                                    text=True).strip()
    insist(token, "No credential for the repository owner")
    env = dict(os.environ, GH_HOST="github.com", GH_TOKEN=token)
    insist(gh(env, "api", "user")["login"] == owner, "Wrong GitHub login")
    return f"{owner}/{name}", env


def online(call):
    for delay in (15, 60, 180, 300, None):
        try:
            return call()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if delay is None:
                raise
            time.sleep(delay)


def pull(env, repo, number):
    pr = gh(env, "api", f"repos/{repo}/pulls/{int(number)}")
    insist(pr["state"] == "open" and pr["user"]["login"] == repo.split("/")[0]
           and pr["head"]["repo"]["full_name"] == repo and pr["base"]["ref"] == "main"
           and pr["head"]["ref"] != "main", "The refresh needs an open, owner-authored PR from this repository")
    return pr


def prepare(state, save):
    repo, env = authenticate()
    insist(not git("status", "--porcelain"), "Start with a clean checkout for publication")
    if state.get("pr_number"):
        pr = pull(env, repo, state["pr_number"])
        head, branch = pr["head"]["sha"], pr["head"]["ref"]
        insist(head == git("rev-parse", "HEAD"), "Checkout the PR revision before attaching a run")
        state["pr"] = pr["html_url"]
    else:
        head = gh(env, "api", f"repos/{repo}/git/ref/heads/main")["object"]["sha"]
        insist(head == git("rev-parse", "HEAD"), "Start a new refresh PR from the latest main")
        branch = "refresh-" + state["id"]
    state.update(repo=repo, head=head, branch=branch)
    save()


def visible_counts(data):
    """Only known stages and numeric fields are publishable, even if a local cache was edited."""
    for name, row in data.items():
        insist(name in ("boards", "normal", "deep") and
               all(re.fullmatch(r"[a-z_]+", key) and type(v) in (bool, int, type(None)) for key, v in row.items()),
               "Unexpected refresh result")
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def publish(state, save, stage):
    repo, env = authenticate()
    insist(repo == state["repo"], "Repository changed during refresh")
    branch, expected = state["branch"], state["head"]
    path = f"output/refresh-metrics/{state['id']}.json"
    insist(re.fullmatch(r"output/refresh-metrics/[\d-]+\.json", path), "Invalid run ID")
    if state.get("pr_number"):
        pr = pull(env, repo, state["pr_number"])
        insist(pr["head"]["ref"] == branch, "PR branch changed")
    else:
        insist(branch == "refresh-" + state["id"], "Unexpected target branch")
        refs = gh(env, "api", f"repos/{repo}/git/matching-refs/heads/{branch}")
        if not any(r["ref"] == f"refs/heads/{branch}" for r in refs):
            gh(env, "api", f"repos/{repo}/git/refs", "--input", "-",
               payload={"ref": f"refs/heads/{branch}", "sha": expected})
    folder = Path("output/refresh-runs") / state["id"]
    previous = state.get("metrics", {})
    data = {**previous, stage: report(folder, stage, state["date"])}
    content = visible_counts(data)
    actual = gh(env, "api", f"repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
    if actual == expected and previous != data:
        item = {"branch": {"repositoryNameWithOwner": repo, "branchName": branch},
                "expectedHeadOid": expected, "message": {"headline": f"{state['date']} {stage} refresh counts"},
                "fileChanges": {"additions": [{"path": path, "contents": base64.b64encode(content.encode()).decode()}]}}
        response = gh(env, "api", "graphql", "--input", "-", payload={"query": MUTATION, "variables": {"input": item}})
        actual = response["data"]["createCommitOnBranch"]["commit"]["oid"]
    elif actual != expected:
        # A lost reply after GitHub accepted the mutation must not duplicate the commit.
        last = gh(env, "api", f"repos/{repo}/commits/{actual}")
        blob = gh(env, "api", f"repos/{repo}/contents/{path}?ref={actual}")
        insist([p["sha"] for p in last["parents"]] == [expected] and [x["filename"] for x in last["files"]] == [path]
               and base64.b64decode(blob["content"]).decode() == content, "PR advanced outside this run")
    state.update(head=actual, metrics=data)
    save()
    if not state.get("pr_number"):
        records = gh(env, "api", f"repos/{repo}/pulls?head={repo.split('/')[0]}:{branch}&state=all")
        if not records:
            records = [gh(env, "api", f"repos/{repo}/pulls", "--input", "-",
                          payload={"head": branch, "base": "main", "title": f"{state['date']} India SWE refresh",
                                   "body": f"Aggregate results are in `{path}`. Review candidates can overlap."})]
        state["pr_number"] = records[0]["number"]
        save()
    pr = pull(env, repo, state["pr_number"])
    if pr["head"]["sha"] != actual:
        raise subprocess.CalledProcessError(1, ["gh", "api", "verify-published-head"])
    state["pr"] = pr["html_url"]
    save()
