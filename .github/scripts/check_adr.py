"""ADR check for the carousel core rules (bezvozni/agentic-carousel#30).

Every ADR in docs/adr is listed in docs/adr/README.md, and every file named
in backticks in its "## Verification" section exists. An Accepted ADR names
at least one such file. Pure standard library; run from the repository root.
"""

import re
import sys
from pathlib import Path

ADR_DIR = Path("docs/adr")
NAME = re.compile(r"^\d{4}-[a-z0-9-]+\.md$")
TOKEN = re.compile(r"`([^`\s]+)`")
STATUS = re.compile(r"\*\*Status:\*\*\s*([A-Za-z]+)")


def section(text, title):
    match = re.search(rf"^## {title}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return match.group(1) if match else None


def is_path(token):
    path = token.split("::")[0].rstrip(":,.")
    return path if ("/" in path or re.search(r"\.[A-Za-z0-9]+$", path)) else None


def check(root):
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        return [], ["no docs/adr: nothing to check"]
    errors = []
    index_path = adr_dir / "README.md"
    index = index_path.read_text(encoding="utf-8") if index_path.exists() else ""
    if not index:
        errors.append("docs/adr/README.md is missing")
    for adr in sorted(adr_dir.glob("*.md")):
        if adr.name == "README.md" or adr.name.startswith("0000-"):
            continue
        if not NAME.match(adr.name):
            errors.append(f"{adr.name}: name must be NNNN-short-title.md")
            continue
        text = adr.read_text(encoding="utf-8")
        if index and f"({adr.name})" not in index:
            errors.append(f"{adr.name}: not listed in docs/adr/README.md")
        verification = section(text, "Verification")
        if verification is None:
            errors.append(f"{adr.name}: no '## Verification' section")
            continue
        paths = [p for p in (is_path(t) for t in TOKEN.findall(verification)) if p]
        for path in paths:
            if not (root / path).exists():
                errors.append(f"{adr.name}: Verification names missing file {path}")
        status = STATUS.search(text)
        if status and status.group(1) == "Accepted" and not paths:
            errors.append(f"{adr.name}: Accepted, but Verification names no test or check file")
    return errors, []


def main():
    errors, notes = check(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("."))
    for note in notes:
        print(note)
    for error in errors:
        print(f"::error::{error}")
    if not errors and not notes:
        print("ADR: index and Verification links are consistent")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
