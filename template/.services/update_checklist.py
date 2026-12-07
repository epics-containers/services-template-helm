#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pathspec>=0.12"]
# ///
"""Group the files a 'copier update' touched by the team that owns them.

Teams come from CODEOWNERS' sections, read the same way ci_verify_team.py
reads them. Each file is marked 'conflict' (it still has copier's
'--conflict inline' markers) or 'merged'. Run this once, straight after
committing the update, so its output can be pasted into the merge request
and each team ticks off its own files. The files the template itself owns
(listed in .services/template_files) come first, as their own group, and
only there, even if a CODEOWNERS section also claims one. A file more than
one section claims is listed under each of them.

usage: .services/update_checklist.py <base>
  <base>  the ref to diff against: the branch the update was made from,
          before the update commit, e.g. 'main'.
"""

import subprocess
import sys
from pathlib import Path

import pathspec
from ci_verify_team import sections

# this script lives in <repo>/.services/
ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_FILES = ".services/template_files"
TEMPLATE_GROUP = "Template's own files (keep the template's version)"


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


def template_files(base: str) -> list[str]:
    """The template's own files: one path per line, a trailing '/' for a folder.

    '#' comments and blank lines are skipped. <base>'s copy is read too, so a
    file the new template version no longer ships still counts.
    """
    text = (ROOT / TEMPLATE_FILES).read_text()
    text += git("show", f"{base}:{TEMPLATE_FILES}").stdout
    paths = []
    for line in text.splitlines():
        line = line.split("#")[0].strip()
        if line:
            paths.append(line)
    return paths


def is_template_file(file: str, paths: list[str]) -> bool:
    for path in paths:
        if file == path or (path.endswith("/") and file.startswith(path)):
            return True
    return False


def status(file: str) -> str:
    """'conflict' if the file still has copier's conflict markers."""
    path = ROOT / file
    if path.is_file():
        for line in path.read_bytes().splitlines():
            if line.startswith(b"<<<<<<<"):
                return "conflict"
    return "merged"


def checklist(base: str) -> str:
    # --no-renames: a moved file is listed at both its old and new paths
    diff = git("diff", "--name-only", "--no-renames", base, "--", ".")
    if diff.returncode != 0:
        sys.exit(diff.stderr.strip())
    changed = diff.stdout.splitlines()
    if not changed:
        return f"No files changed since {base}\n"

    own_files = template_files(base)
    teams = {
        name: pathspec.PathSpec.from_lines("gitignore", patterns)
        for name, patterns in sections(ROOT / "CODEOWNERS").items()
    }
    groups: dict[str, list[str]] = {}
    unclaimed = []
    for file in changed:
        line = f"  {status(file)}  {file}"
        if is_template_file(file, own_files):
            groups.setdefault(TEMPLATE_GROUP, []).append(line)
            continue
        owners = [name for name, spec in teams.items() if spec.match_file(file)]
        if not owners:
            unclaimed.append(file)
        for name in owners:
            groups.setdefault(name, []).append(line)

    out = []
    if not groups:
        out.append("No team-owned files changed")
    # the template's group first, then the teams in name order
    for name in sorted(groups, key=lambda name: (name != TEMPLATE_GROUP, name)):
        out.append(f"[{name}]")
        out += sorted(groups[name])
        out.append("")
    if unclaimed:
        out.append(
            "Not in any CODEOWNERS section (expected layout: '[Controls]', "
            "'[Data Acquisition]' and '[Tech UI]' sections, as the template's "
            "CODEOWNERS.jinja generates):"
        )
        out += [f"  {file}" for file in unclaimed]
    return "\n".join(out) + "\n"


def main():
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <base>")
    print(checklist(sys.argv[1]), end="")


if __name__ == "__main__":
    main()
