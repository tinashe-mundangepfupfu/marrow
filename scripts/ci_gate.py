"""Two decisions of ci.yml: whether the long jobs must run, and whether the whole run passed.

scope   prints code=true or code=false for the checked-out revision
result  fails unless every needed job passed (reads the `needs` context from NEEDS)
"""
import json
import os
import re
import subprocess
import sys

# Only text that no long job reads. Everything else counts as code, also what is added later.
DOCS = re.compile(r"docs/.+|[^/]+\.md")
ALWAYS = {"scope", "verify"}


def docs_only(paths):
    return bool(paths) and all(DOCS.fullmatch(path) for path in paths)


def scope(event):
    # A release needs every job on main, so only pull requests can skip any.
    if event != "pull_request":
        return False
    # GitHub checks out the merge of the pull request. Its first parent is the target branch.
    changed = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD"], text=True)
    return docs_only([path for path in changed.split("\0") if path])


def problems(needs):
    """The jobs that stop a merge. GitHub itself would take a skipped job for a passed one."""
    found = sorted(ALWAYS - needs.keys())
    may_skip = needs.get("scope", {}).get("outputs", {}).get("code") == "false"
    for name, job in sorted(needs.items()):
        skipped = job["result"] == "skipped" and may_skip and name not in ALWAYS
        if job["result"] != "success" and not skipped:
            found.append(f"{name}: {job['result']}")
    return found


if __name__ == "__main__":
    if sys.argv[1:] == ["scope"]:
        print("code=" + ("false" if scope(os.environ["GITHUB_EVENT_NAME"]) else "true"))
    elif sys.argv[1:] == ["result"]:
        if failed := problems(json.loads(os.environ["NEEDS"])):
            sys.exit("Not passed: " + ", ".join(failed))
        print("Every needed job passed")
    else:
        sys.exit(__doc__)
