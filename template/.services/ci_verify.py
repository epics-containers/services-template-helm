#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""CI to verify that every service in this repo has a valid configuration.

The intention is to verify that each service's helm chart renders and lints,
and that each IOC's mounted config folder works with the container image the
chart gives it.

At present the config check only works with IOCs because it uses ibek. To
support future services that don't use ibek, we will need a standard
entrypoint for validating the config folder mounted at /epics/ioc/config.

usage: .services/ci_verify.py [service ...]

The checks run in this order, and the run stops at the first failure:
  1. choose the services to check (all of them, the ones a change touched,
     or the ones named on the command line), and take this CI shard's share
  2. check the chosen services' links into .helm-shared/ resolve
  3. set up a venv with the tools in .services/requirements.txt
  4. pre-commit (in shard 1 only)
  5. 'ibek pattern check' of each chosen service's vendored runtime support
  6. helm template and lint of each chosen service's chart, in a container
  7. each IOC's config, validated in its own image with its chart's env

A summary of every check is printed at the end.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

# this script lives in <repo>/.services/
ROOT = Path(__file__).resolve().parent.parent
SERVICES_DIR = ROOT / "services"
CI_WORK = ROOT / ".ci_work"
SKIP_LIST = ROOT / ".services" / "ci_skip_checks"
REQUIREMENTS = ROOT / ".services" / "requirements.txt"

HELM_IMAGE = "alpine/helm:3.14.3"

# Files that are not any one service's own, so a change to one of them means
# every service is checked, the same as a manual full run:
#  - .helm-shared/ holds the ioc-instance/ioc-group charts and the
#    values.schema.json that every service's chart depends on
#  - services/values.yaml holds the values every service's helm template and
#    lint are rendered with
#  - the files the template itself owns, since a template update changes what
#    every service's checks mean (e.g. the ibek pin in requirements.txt, or
#    this script's own checks). Keep this in step with .services/template_files;
#    it need not cover ci_verify_team.py, update_checklist.py, template_files
#    or the services/.*_template/ starters, which no check here uses.
SHARED_FILES = re.compile(
    r"^(\.helm-shared/"
    r"|services/values\.yaml$"
    r"|\.services/ci_verify\.py$"
    r"|\.services/requirements\.txt$"
    r"|\.gitlab-ci\.yml$"
    r"|\.github/workflows/"
    r"|\.pre-commit-config\.yaml$"
    r"|\.copier-answers\.yml$)"
)


class Failure(Exception):
    """A check failed: the message says why."""


class Summary:
    """The result of each check, printed when the run ends."""

    def __init__(self):
        self.scope = "not reached"
        self.results: list[str] = []
        # the check now running: if the run fails, this is the one that failed
        self.step = "setup"

    def passed(self, name: str):
        self.results.append(f"PASS  {name}")

    def skipped(self, name: str):
        self.results.append(f"SKIP  {name}")

    def print(self, exit_code: int):
        print()
        print("==================== ci_verify summary ====================")
        print(f"  scope: {self.scope}")
        for result in self.results:
            print(f"  {result}")
        if exit_code != 0:
            print(f"  FAIL  {self.step} (exit {exit_code})")
            print("Stopped at the first failure: later checks did not run.")
        else:
            print("All checks passed.")
        print("===========================================================")


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Print a command, as 'set -x' would, then run it. Fails if it fails."""
    print("+ " + shlex.join(cmd))
    return subprocess.run(cmd, check=True, **kwargs)


def output_of(cmd: list[str]) -> str | None:
    """Run a command quietly and return its output, or None if it failed."""
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def read_skip_list() -> set[str]:
    """The services named in .services/ci_skip_checks, one per line."""
    if not SKIP_LIST.exists():
        return set()
    return set(SKIP_LIST.read_text().splitlines())


# 1. Choose the services to check
################################################################################


def all_services() -> list[str]:
    """Every service folder (and the values.yaml file) under services/.

    Hidden folders are the .*_template starters, not services.
    """
    return sorted(p.name for p in SERVICES_DIR.iterdir() if not p.name.startswith("."))


def diff_ref(env: dict[str, str]) -> str:
    """The ref to diff against to find what changed, or "" to check everything.

    CI_MERGE_REQUEST_TARGET_BRANCH_NAME (GitLab MR target) and GITHUB_BASE_REF
    (GitHub PR target) are each set only on their own platform, so this picks
    up whichever CI produced the run. CI_DEFAULT_BRANCH and CI_COMMIT_BEFORE_SHA
    are GitLab predefined variables; the GitHub workflow sets them itself.
    """
    trigger = env.get("CI_PIPELINE_SOURCE") or env.get("GITHUB_EVENT_NAME") or ""
    branch = env.get("CI_COMMIT_BRANCH") or env.get("GITHUB_REF_NAME") or ""
    default = env.get("CI_DEFAULT_BRANCH") or ""
    target = (
        env.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")
        or env.get("GITHUB_BASE_REF")
        or default
    )

    # a manual run (GitLab's Run pipeline button, or GitHub's
    # workflow_dispatch) checks everything, so it can sweep the whole repo
    if trigger.startswith("web") or trigger == "workflow_dispatch":
        return ""
    # a push to the default branch: diff from just before this push. This is
    # empty, so everything is checked, for a schedule, API or trigger run on
    # the default branch, which has no previous commit. Outside CI the branch
    # and default are both empty, so it lands here too.
    if branch == default:
        return env.get("CI_COMMIT_BEFORE_SHA") or ""
    # a branch or an MR/PR: diff from its target. A GitLab MR pipeline has no
    # CI_COMMIT_BRANCH, so it always lands here.
    return target


def changed_files(ref: str) -> tuple[str, list[str]]:
    """The merge base with ref, and the files changed since it.

    Returns ("", []) if ref is empty or its commit cannot be fetched (a first
    or force push), since there is then nothing safe to diff against.
    """
    if not ref:
        return "", []
    print(f"+ git fetch --quiet origin {ref}")
    fetch = subprocess.run(["git", "fetch", "--quiet", "origin", ref], check=False)
    if fetch.returncode != 0:
        return "", []
    base = output_of(["git", "merge-base", "HEAD", "FETCH_HEAD"])
    if not base:
        return "", []
    changed = output_of(["git", "diff", "--name-only", base, "HEAD"]) or ""
    return base, changed.splitlines()


def shared_file_changed(changed: list[str]) -> bool:
    return any(SHARED_FILES.match(path) for path in changed)


def services_in(changed: list[str]) -> list[str]:
    """The services/<name>/ folders the changed files are in."""
    names = {path.split("/")[1] for path in changed if path.startswith("services/")}
    return sorted(name for name in names if not name.startswith("."))


def choose_services(args: list[str], env: dict[str, str]) -> tuple[list[str], str]:
    """The services to check and a one-line description of why.

    An explicit list of service names on the command line checks only those,
    skipping the diff against the target branch entirely: used by anyone
    auditing a subset of services by hand, and by ci_verify_team.py for
    CODEOWNERS-based per-team verification, on either platform. A CI pipeline
    always calls this script with no arguments, so this only ever happens on
    a manual, local run.

    With no arguments: a manually-run pipeline always checks every service. A
    push to the default branch checks only what that push changed, so a green
    run means that push is good, not that every service still is. A GitLab
    merge request pipeline or a GitHub pull request from a fork checks what
    has changed since the MR/PR target, so on GitLab a branch stacked on
    another branch checks only its own changes. A GitHub push to any other
    branch checks what has changed since the default branch. Outside CI, or
    when the base commit cannot be fetched, every service is checked.
    """
    if args:
        for name in args:
            if not (SERVICES_DIR / name).is_dir():
                raise Failure(f"ERROR: services/{name} does not exist")
        print(f"Checking the services given on the command line: {' '.join(args)}")
        return args, f"explicit selection: {' '.join(args)}"

    ref = diff_ref(env)
    base, changed = changed_files(ref)
    if not base:
        print("Checking all services")
        return all_services(), "all services"
    if shared_file_changed(changed):
        print(f"Shared file changed since {ref} ({base}): checking all services")
        return (
            all_services(),
            f"all services (shared file changed since {ref} ({base[:8]}))",
        )
    print(f"Checking services changed since {ref} ({base})")
    return services_in(changed), f"services changed since {ref} ({base[:8]})"


def take_shard(services: list[str], index: int, total: int) -> list[str]:
    """This CI job's share of the services.

    GitLab's 'parallel:' keyword sets CI_NODE_INDEX (1-based) and
    CI_NODE_TOTAL, and the GitHub workflow's matrix sets the same two
    variables. Each job keeps every total-th service, starting at its own
    index, so the jobs share the services between them and a job left with
    none passes.
    """
    return services[index - 1 :: total]


# 2. Check the chosen services' shared chart links resolve
################################################################################


def broken_chart_links(services: list[str]) -> list[str]:
    """Links to .helm-shared/ that point at a missing or empty target.

    Most services link templates/ and Chart.yaml into .helm-shared/. A link to
    a missing or empty folder renders a chart with no templates, or fails
    later with a confusing error, so report every broken link up front. Git
    does not keep empty folders, so a link that works in your checkout can
    still be broken in CI's fresh clone.

    Only the chosen services are checked: a targeted run must not fail over a
    broken link in an unrelated service.
    """
    broken = []
    for service in services:
        for name in ("Chart.yaml", "templates"):
            link = SERVICES_DIR / service / name
            if not link.is_symlink():
                continue
            empty_folder = link.is_dir() and not any(link.iterdir())
            if not link.exists() or empty_folder:
                broken.append(f"{link.relative_to(ROOT)} -> {os.readlink(link)}")
    return sorted(broken)


def check_chart_links(services: list[str]):
    broken = broken_chart_links(services)
    if broken:
        lines = ["ERROR: these links point at a missing or empty target:"]
        lines += [f"  {link}" for link in broken]
        lines.append(
            "If .helm-shared/ lost files in a template update, restore them from the"
        )
        lines.append("commit before it: git checkout <commit> -- .helm-shared")
        raise Failure("\n".join(lines))


# 3. and 4. Tools and pre-commit
################################################################################


def set_up_tools():
    """Make a venv holding the tools in requirements.txt, and put it on PATH.

    The venv's ibek runs 'ibek pattern check' below. uv itself is already
    here, as it runs this script; uv >= 0.5.6 is needed (uvx --constraints).
    """
    run(["uv", "--version"])
    venv = ROOT / ".venv"
    # python 3.13 to ensure the latest pydantic
    run(["uv", "venv", "--python", "3.13", "--clear", str(venv)])
    # the same as 'source .venv/bin/activate', for every command run from here
    os.environ["VIRTUAL_ENV"] = str(venv)
    os.environ["PATH"] = f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}"
    run(["uv", "pip", "install", "-r", str(REQUIREMENTS)])
    # install the hooks, and show which tool versions pre-commit will use
    run(["uvx", "pre-commit", "install"])
    run(["uvx", "ibek", "--version"])
    run(["uvx", "techui-builder", "--version"])


def run_pre_commit(summary: Summary, env: dict[str, str]):
    """Run pre-commit over the whole repo, or over one team's files.

    CI_VERIFY_TEAM_FILES (set by ci_verify_team.py: a newline-separated list
    of every tracked file the calling team's CODEOWNERS section matches)
    scopes pre-commit to just those files, so an unresolved problem in a file
    another team owns does not fail this run. Set but empty means the team
    owns no files, so there is nothing to check. Unset (a plain ci_verify.py
    call, with or without an explicit service list) runs pre-commit over the
    whole repository. pre-commit checks the repository as a whole, not one
    service, so in a CI job split into shards only the first shard runs it.
    """
    summary.step = "pre-commit"
    if env.get("CI_NODE_INDEX", "1") != "1":
        summary.skipped("pre-commit (runs in shard 1)")
    elif "CI_VERIFY_TEAM_FILES" in env:
        team_files = env["CI_VERIFY_TEAM_FILES"].splitlines()
        if not team_files:
            summary.passed("pre-commit (team-scoped: no files)")
        else:
            run(
                [
                    "uvx",
                    "pre-commit",
                    "run",
                    "--show-diff-on-failure",
                    "--files",
                    *team_files,
                ]
            )
            summary.passed("pre-commit (team-scoped)")
    else:
        run(["uvx", "pre-commit", "run", "--all-files", "--show-diff-on-failure"])
        summary.passed("pre-commit")


# 5. Verify vendored runtime-support integrity
################################################################################


def check_patterns(summary: Summary, services: list[str], skip: set[str]):
    """Run 'ibek pattern check' on each chosen service with a runtime-lock.yaml.

    Each instance that has vendored patterns carries a runtime-lock.yaml at its
    root recording the sha256 of every vendored file. 'ibek pattern check'
    verifies the on-disk files still match the lock.

    A hash mismatch is ALWAYS a hard failure, on every branch: vendored files
    are DO-NOT-EDIT. To deliberately diverge from a pristine vendored file,
    mark its entry in runtime-lock.yaml as 'DIRTY # <reason>' -- a visible,
    committed opt-in that 'ibek pattern check' tolerates. To merely try a
    throwaway edit, bypass with 'git commit --no-verify' and tolerate the red
    branch CI (a red check does not block deploying the branch to a cluster).
    """
    for service in services:
        if not (SERVICES_DIR / service / "runtime-lock.yaml").exists():
            continue
        if service in skip:
            print(f"Skipping pattern check for {service}")
            summary.skipped(f"pattern check {service}")
            continue
        print(f"Checking vendored runtime-support for {service}")
        summary.step = f"pattern check {service}"
        run(["ibek", "pattern", "check", f"services/{service}"])
        summary.passed(f"pattern check {service}")


# 6. and 7. Check each service in containers
################################################################################


def container_tool(env: dict[str, str]) -> str:
    """DOCKER_PROVIDER if set, else docker if it works, else podman."""
    if env.get("DOCKER_PROVIDER"):
        return env["DOCKER_PROVIDER"]
    if shutil.which("docker"):
        version = subprocess.run(
            ["docker", "version"], capture_output=True, check=False
        )
        if version.returncode == 0:
            return "docker"
    return "podman"


def volume_options(docker: str, env: dict[str, str]) -> tuple[str, list[str]]:
    """The suffix for each -v volume, and the options for SELinux labelling.

    On CI runners the working tree is on local disk, so :z SELinux relabelling
    works fine. On developer workstations the tree may sit on NFS, which does
    not support xattr, so SELinux labelling is disabled instead, except under
    kodman, which does not take --security-opt.
    """
    if env.get("CI"):
        return ":z", []
    if Path(docker).name != "kodman":
        return "", ["--security-opt", "label=disable"]
    return "", []


def prepare_work_folder(services: list[str]):
    """Copy the chosen services to .ci_work, so the checks don't dirty the repo.

    Links are followed, so each copy is a whole chart; services/values.yaml
    goes too, as every chart is rendered with it.
    """
    shutil.copy(SERVICES_DIR / "values.yaml", CI_WORK)
    for service in services:
        print(f"Preparing service: {service}")
        shutil.copytree(SERVICES_DIR / service, CI_WORK / service)


# Runs inside the helm container. The rendered chart goes to stdout between two
# marker lines: kodman copies volumes into its pod rather than mounting them,
# so nothing written to a volume comes back.
HELM_SCRIPT = """
helm dependency update /services/{name} &&
helm template {name} /services/{name} \\
  --values /services/values.yaml \\
  --values /services/{name}/values.yaml \\
  > /tmp/rendered.yaml &&
helm lint /services/{name} --values /services/values.yaml \\
  --values /services/{name}/values.yaml &&
rm -rf /services/{name}/charts &&
echo '### rendered chart' &&
cat /tmp/rendered.yaml &&
echo '### end of rendered chart'
"""


def rendered_chart(output: str) -> str:
    """The chart between the marker lines in the helm container's output."""
    lines = output.splitlines()
    # fail rather than skip the IOC checks if the chart did not come back whole
    if "### end of rendered chart" not in lines:
        raise Failure("ERROR: the rendered chart did not come back whole")
    start = lines.index("### rendered chart") + 1
    end = lines.index("### end of rendered chart")
    return "\n".join(lines[start:end])


def check_helm_chart(docker: str, vol_z: str, selinux: list[str], service: str) -> str:
    """Template and lint a service's chart, and return the rendered chart.

    The release is named after the service, as it is in production. stdout is
    captured to pick out the chart, and printed so it stays in the log. stderr
    is NOT captured with it: kodman logs its progress there line by line while
    the chart on stdout is block-buffered, so its messages would land
    mid-chart.
    """
    cmd = [
        docker, "run", "--rm", "--entrypoint", "bash", *selinux,
        "-v", f"{CI_WORK}:/services{vol_z}",
        "-v", f"{ROOT / '.helm-shared'}:/.helm-shared{vol_z}",
        HELM_IMAGE,
        "-c", HELM_SCRIPT.format(name=service),
    ]  # fmt: skip
    print("+ " + shlex.join(cmd))
    result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=False)
    print(result.stdout, end="")
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, cmd)
    return rendered_chart(result.stdout)


def iocs_in_chart(chart: str) -> list[tuple[str, str, dict[str, str]]]:
    """The (name, image, env) of each IOC in a rendered chart.

    An IOC is a container that sets IOC_NAME, which the ioc-instance chart sets
    for every IOC it renders: once for an ioc-instance, once per iocs entry for
    an ioc-group, and inside sub-charts too. The first such container in each
    workload is the IOC (an extraContainer may share its env). env holds the
    variables with a plain value, so that {{ env.NAME }} in ioc.yaml renders
    here as it will when deployed.
    """
    iocs = []
    for doc in yaml.safe_load_all(chart):
        pod = ((doc or {}).get("spec") or {}).get("template", {}).get("spec", {})
        for container in pod.get("containers") or []:
            env = {
                var["name"]: var.get("value") or ""
                for var in container.get("env") or []
                if "valueFrom" not in var
            }
            if "IOC_NAME" in env:
                iocs.append((env["IOC_NAME"], container["image"], env))
                break
    return iocs


# Runs inside the IOC's own image.
# Prefer start.sh --test: it generates all runtime assets (st.cmd, db, pvi)
# exactly as in production, but skips hardware connections and the IOC binary
# launch. For released images without this test feature, fall back to a plain
# 'ibek runtime generate2', which only renders the config and never touches
# start.sh or the IOC binary.
# Either way, the validation runs under 'timeout' inside the container, so a
# start.sh that blocks (e.g. 'ibek ioc do-wait' with an unreachable IP) fails
# fast instead of hanging the job. The timeout does not include the image
# pull, and when it fires the container's main process exits, so the container
# stops with it.
# The probe looks for any mention of --test in start.sh, however start.sh
# parses its arguments.
IOC_SCRIPT = """
if grep -q -- '--test' /epics/ioc/start.sh; then
    timeout --kill-after=10s 60s /epics/ioc/start.sh --test
else
    echo 'start.sh has no --test support; falling back to ibek runtime generate2'
    # avoid issues with auto-gen genicam pvi files on the fallback
    # path (ioc-adaravis only) -- start.sh --test handles this itself
    sed -i s/AutoADGenICam/ADGenICam/ /epics/ioc/config/ioc.yaml
    timeout --kill-after=10s 60s ibek runtime generate2 /epics/ioc/config
fi &&
cat /epics/runtime/st.cmd
"""


def check_ioc_config(docker, vol_z, selinux, service, image, env):
    """Validate a service's config/ioc.yaml in the IOC's image, with its env."""
    env_options = []
    for name, value in env.items():
        env_options += ["-e", f"{name}={value}"]
    run([
        docker, "run", "--rm", "--entrypoint", "bash", *selinux, *env_options,
        "-v", f"{CI_WORK / service / 'config'}:/epics/ioc/config{vol_z}",
        image,
        "-c", IOC_SCRIPT,
    ])  # fmt: skip


def check_services(summary: Summary, services: list[str], skip: set[str], env):
    """Helm-check every chosen service, then check every IOC's config.

    Two passes: every chart is linted before any IOC image is pulled, so a
    chart or values error (seconds to find) is not held up behind the IOC
    launches of the services before it.
    """
    summary.step = "prepare the services to check"
    docker = container_tool(env)
    vol_z, selinux = volume_options(docker, env)
    prepare_work_folder(services)
    to_check = []
    for service in services:
        if service in skip:
            print(f"Skipping {service}")
            summary.skipped(service)
        else:
            to_check.append(service)

    charts = {}
    for service in to_check:
        print(f"Validating helm chart for {service}")
        summary.step = f"helm chart {service}"
        charts[service] = check_helm_chart(docker, vol_z, selinux, service)
        summary.passed(f"helm chart {service}")

    for service in to_check:
        # skip a service with no IOC config to validate
        if not (CI_WORK / service / "config" / "ioc.yaml").is_file():
            continue
        summary.step = f"list IOCs {service}"
        iocs = iocs_in_chart(charts[service])
        if not iocs:
            summary.skipped(f"IOC config {service} (no IOC container in the chart)")
        for name, image, ioc_env in iocs:
            print(f"Validating {name} with {image}")
            summary.step = f"IOC config {name} ({image})"
            check_ioc_config(docker, vol_z, selinux, service, image, ioc_env)
            summary.passed(f"IOC config {name}")


# The whole run
################################################################################


def verify(summary: Summary, args: list[str], env: dict[str, str]):
    shutil.rmtree(CI_WORK, ignore_errors=True)
    CI_WORK.mkdir()

    # techui-support is a submodule; initialise it for the synoptic checks.
    # (runtime support is vendored per instance via 'ibek pattern', not a
    # submodule, so no further submodule init is required for it)
    run(["git", "submodule", "update", "--init"])

    summary.step = "choose the services to check"
    services, summary.scope = choose_services(args, env)
    # drop values.yaml and deleted services
    services = [s for s in services if (SERVICES_DIR / s).is_dir()]
    total = int(env.get("CI_NODE_TOTAL") or 1)
    if total > 1:
        index = int(env["CI_NODE_INDEX"])
        shard = take_shard(services, index, total)
        summary.scope += (
            f"; shard {index}/{total}: {len(shard)} of {len(services)} services"
        )
        print(f"Shard {index}/{total} checks: {' '.join(shard) or 'no services'}")
        services = shard

    summary.step = "shared chart links"
    check_chart_links(services)
    summary.passed("shared chart links")

    summary.step = "tool setup"
    set_up_tools()
    run_pre_commit(summary, env)

    skip = read_skip_list()
    check_patterns(summary, services, skip)
    check_services(summary, services, skip, env)

    shutil.rmtree(CI_WORK)


def main():
    # print each line as it comes, so this script's output and that of the
    # commands it runs appear in order in a CI log
    sys.stdout.reconfigure(line_buffering=True)
    os.chdir(ROOT)
    summary = Summary()
    exit_code = 0
    try:
        verify(summary, sys.argv[1:], dict(os.environ))
    except Failure as error:
        print(error, file=sys.stderr)
        exit_code = 1
    except subprocess.CalledProcessError as error:
        exit_code = error.returncode
    except FileNotFoundError as error:  # a command that is not installed
        print(f"ERROR: {error}", file=sys.stderr)
        exit_code = 127
    summary.print(exit_code)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
