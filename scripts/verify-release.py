"""Read-only preflight for a reviewed Marrow PR and its signed merge on main."""

import argparse
import json
import re
import subprocess

REPO = "tinashe-mundangepfupfu/marrow"
# Every job of ci.yml. test_verify_release.py fails when one is missing here.
JOBS = {"Find out what changed", "CI passed"} | {
    f"{job}{arch})" for arch in ("amd64", "arm64") for job in (
        "Build, Test, Lint & Audit (",
        "Kind end-to-end (installer, ",
        "Kind end-to-end (helm, ",
        "Kind end-to-end (webhook, ",
        "Webhook TLS and sanitizers (",
        "Scaffold end-to-end (",
    )
}


def api(path):
    return json.loads(subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", f"repos/{REPO}/{path}"]
    ))


def require(condition, message):
    if not condition:
        raise SystemExit(f"STOP: {message}")


def pr_checks(number):
    try:
        return json.loads(subprocess.check_output([
            "gh", "pr", "checks", str(number), "--repo", f"github.com/{REPO}",
            "--json", "name,link,state",
        ]))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        raise SystemExit("STOP: cannot verify PR checks") from None


def check_ci(sha, event, branch, number, merged=False):
    runs = api(f"actions/workflows/ci.yml/runs?event={event}&head_sha={sha}&per_page=100")
    for run in runs["workflow_runs"]:
        if run["head_branch"] != branch or run["head_repository"]["full_name"] != REPO:
            continue
        # GitHub can drop the run's PR association after merge.
        fallback = event == "pull_request" and run["pull_requests"] == []
        if fallback:
            require(merged, "missing PR association before merge")
        elif event == "pull_request":
            require(any(p["number"] == number for p in run["pull_requests"]),
                    "latest CI run belongs to another PR")
        require(run["head_sha"] == sha and run["conclusion"] == "success",
                f"latest {event} CI is incomplete or failed")
        jobs = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
        passed = {j["name"] for j in jobs["jobs"] if j["conclusion"] == "success"}
        require(JOBS <= passed, f"missing successful jobs in {run['html_url']}")
        if fallback:
            links = {(c["name"], c["link"]) for c in pr_checks(number)
                     if c["state"] == "SUCCESS" and c["link"]}
            matched = {j["name"] for j in jobs["jobs"] if j["conclusion"] == "success"
                       and (j["name"], j["html_url"]) in links}
            require(JOBS <= matched, "PR checks do not match the successful CI jobs")
        print(f"Verified {event} CI for {sha}")
        return
    raise SystemExit(f"STOP: no matching {event} CI run for {sha}")


def check_tag(name, commit):
    """The tag itself may be unsigned. Trust comes from the verified merge commit it points to."""
    ref = api(f"git/ref/tags/{name}")
    require(ref["object"]["type"] == "tag", "lightweight tag. Create an annotated one")
    tag = api(f"git/tags/{ref['object']['sha']}")
    require(tag["tag"] == name, "the tag object has another name")
    require(tag["object"] == {**tag["object"], "type": "commit", "sha": commit},
            "the tag is not on the verified merge commit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("reviewed_sha", help="full PR head SHA recorded during review")
    parser.add_argument("--pr-only", action="store_true", help="check the PR before merge")
    parser.add_argument("--tag", help="also require this annotated tag on the merge commit")
    args = parser.parse_args()
    sha = args.reviewed_sha
    require(re.fullmatch("[0-9a-f]{40}", sha), "provide a full lowercase commit SHA")
    pr = api(f"pulls/{args.pr}")
    require(pr["base"]["ref"] == "main" and pr["head"]["sha"] == sha,
            "PR base or reviewed head changed")
    check_ci(sha, "pull_request", pr["head"]["ref"], args.pr, merged=pr["merged"])
    if args.pr_only:
        require(api(f"pulls/{args.pr}")["head"]["sha"] == sha, "PR changed during verification")
        print("PR checks only. Merge and release checks have not run.")
        return
    require(pr["merged"], "PR has not been merged")
    merge = pr["merge_commit_sha"]
    commit = api(f"commits/{merge}")
    require(commit["commit"]["verification"]["verified"], "unverified merge signature")
    require(commit["commit"]["tree"]["sha"] == api(f"commits/{sha}")["commit"]["tree"]["sha"],
            "merged tree differs from the reviewed tree. Review the updated base and changes.")
    check_ci(merge, "push", "main", args.pr)
    require(api("git/ref/heads/main")["object"]["sha"] == merge, "main has moved")
    if args.tag:
        check_tag(args.tag, merge)
        print(f"Verified tag {args.tag} on {merge}.")
        return
    print(f"Verified release commit {merge}. No tag created.")


if __name__ == "__main__":
    main()
