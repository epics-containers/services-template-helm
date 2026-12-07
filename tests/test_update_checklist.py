"""Tests for template/.services/update_checklist.py and the CODEOWNERS reader
it shares with ci_verify_team.py, on a small git repo."""

import subprocess

import ci_verify_team
import update_checklist

CODEOWNERS = """\
# [Controls]
/services/bl01t-*/
/services/values.yaml
# [Tech UI]
/services/bl01t-synoptic/
/synoptic/
"""

TEMPLATE_FILES = """\
# comment
.services/ci_verify.py
.helm-shared/
"""


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def write(repo, path, text):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


def commit(repo, message):
    git(repo, "add", "--all")
    git(
        repo,
        "-c",
        "user.name=ci",
        "-c",
        "user.email=ci@example.com",
        "commit",
        "-qm",
        message,
    )


def test_sections_read_github_comment_headers(tmp_path):
    write(tmp_path, ".github/CODEOWNERS", CODEOWNERS)
    codeowners = ci_verify_team.find_codeowners(tmp_path)
    assert codeowners == tmp_path / ".github" / "CODEOWNERS"
    assert ci_verify_team.sections(codeowners) == {
        "Controls": ["/services/bl01t-*/", "/services/values.yaml"],
        "Tech UI": ["/services/bl01t-synoptic/", "/synoptic/"],
    }


def test_checklist(tmp_path, monkeypatch):
    repo = tmp_path
    git(repo, "init", "-q")
    write(repo, ".gitlab/CODEOWNERS", CODEOWNERS.replace("# [", "["))
    write(repo, ".services/template_files", TEMPLATE_FILES)
    for path in [
        ".services/ci_verify.py",
        ".helm-shared/values.schema.json",
        "services/bl01t-ea-test-01/values.yaml",
        "services/bl01t-synoptic/values.yaml",
        "README.md",
    ]:
        write(repo, path, "before\n")
    commit(repo, "before")

    write(repo, ".services/ci_verify.py", "after\n")
    write(repo, ".helm-shared/values.schema.json", "<<<<<<< before updating\n")
    write(repo, "services/bl01t-ea-test-01/values.yaml", "after\n")
    write(repo, "services/bl01t-synoptic/values.yaml", "after\n")
    write(repo, "README.md", "after\n")
    commit(repo, "after")

    monkeypatch.setattr(update_checklist, "ROOT", repo)
    assert update_checklist.checklist("HEAD~1") == (
        "[Template's own files (keep the template's version)]\n"
        "  conflict  .helm-shared/values.schema.json\n"
        "  merged  .services/ci_verify.py\n"
        "\n"
        "[Controls]\n"
        "  merged  services/bl01t-ea-test-01/values.yaml\n"
        "  merged  services/bl01t-synoptic/values.yaml\n"
        "\n"
        "[Tech UI]\n"
        "  merged  services/bl01t-synoptic/values.yaml\n"
        "\n"
        "Not in any CODEOWNERS section (expected layout: '[Controls]', "
        "'[Data Acquisition]' and '[Tech UI]' sections, as the template's "
        "CODEOWNERS.jinja generates):\n"
        "  README.md\n"
    )


def test_checklist_no_changes(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    write(tmp_path, ".gitlab/CODEOWNERS", CODEOWNERS)
    write(tmp_path, ".services/template_files", TEMPLATE_FILES)
    commit(tmp_path, "only")
    monkeypatch.setattr(update_checklist, "ROOT", tmp_path)
    assert update_checklist.checklist("HEAD") == "No files changed since HEAD\n"
