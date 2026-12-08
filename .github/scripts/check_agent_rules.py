"""Check a pull request against the carousel core rules (agentic-carousel#12).

Checks what a machine can see: branch name, draft on opening, the issue the PR
closes, the rules version the author worked by, and that this version is not
older than the block in the base branch (a running session must pull main). A rule the platform does not
let the author follow is written down under "## Отклонения" in the PR body;
then that rule's failure is reported as a warning, not an error.

Not checkable here, left to the reviewer: one change per PR, independent review.

Run by .github/workflows/agent-rules.yml; locally:
    python check_agent_rules.py EVENT.json [AGENTS.md ...]
The extra files are read for the current block version; the first one with the
marker wins.
"""

import json
import re
import sys

BRANCH = re.compile(r"^(?P<agent>[a-z0-9-]+)/(?P<n>\d+)/(?P<issue>\d+)-(?P<what>[a-z0-9]+(?:-[a-z0-9]+)+)$")
# "Closes #12" for an issue here; "Part of owner/repo#12" for an issue in another repository
# (a rollout from the carousel), which must not be closed by this PR.
CLOSES = re.compile(
    r"\b(?:(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#|part of\s+[\w.-]+/[\w.-]+#)(\d+)",
    re.IGNORECASE,
)
VERSION = re.compile(r"carousel-core-rules\s+v(\d{4}-\d{2}-\d{2}[a-z]?)")
MARKER = re.compile(r"<!-- carousel-core-rules\s+v(\d{4}-\d{2}-\d{2}[a-z]?)")
DEVIATIONS = re.compile(r"^##\s*Отклонения\s*$\n(?P<text>.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL)


def deviations(body):
    match = DEVIATIONS.search(body)
    if not match:
        return ""
    text = re.sub(r"<!--.*?-->", "", match.group("text"), flags=re.DOTALL).strip()
    return "" if text.lower() in ("", "-", "нет", "none") else text


def current_version(paths):
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                match = MARKER.search(handle.read())
        except OSError:
            continue
        if match:
            return match.group(1)
    return None


def problems(event, current=None):
    pr = event["pull_request"]
    body = pr.get("body") or ""
    branch = pr["head"]["ref"]
    found = []
    match = BRANCH.match(branch)
    if not match:
        found.append(("branch", f"branch {branch!r} is not <agent>/<N>/<issue>-<what-changed>"))
    if event.get("action") == "opened" and not pr.get("draft"):
        found.append(("draft", "PR was opened as ready, not as draft"))
    closes = CLOSES.findall(body)
    if not closes:
        found.append(("closes", "PR body has no 'Closes #<issue>' (or 'Part of owner/repo#<issue>')"))
    elif match and match.group("issue") not in closes:
        found.append(("closes", f"branch issue #{match.group('issue')} is not the one the PR closes"))
    version = VERSION.search(body)
    if not version:
        found.append(("version", "PR body does not name the rules version: 'carousel-core-rules vYYYY-MM-DD'"))
    elif current and version.group(1) < current:
        found.append(
            (
                "version",
                f"rules v{version.group(1)} are older than v{current} in the base branch: "
                "merge origin/main, reread the carousel-core-rules block, update the line",
            )
        )
    return found


def main(event_path, *rule_files):
    with open(event_path, encoding="utf-8") as handle:
        event = json.load(handle)
    excused = deviations(event["pull_request"].get("body") or "")
    failed = False
    for rule, text in problems(event, current_version(rule_files)):
        # A written deviation excuses what the platform imposes; the version line never.
        if excused and rule in ("branch", "draft"):
            print(f"::warning::{text} (deviation stated in PR)")
        else:
            print(f"::error::{text}")
            failed = True
    if not failed:
        print("Carousel core rules: OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
