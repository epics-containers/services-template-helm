#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""CI to verify that every service in this repo has a valid configuration.

usage: .services/ci_verify.py [-v|--verbose] [service ...]

The container checks show their output only when they fail; -v (or
CI_VERIFY_VERBOSE=1) shows it all as it comes, to see where a step hangs.

The checks run in this order, and the run stops at the first failure:
  1. choose the services to check, and this CI shard's share of them
  2. check the chosen services' links into .helm-shared/ resolve
  3. set up a venv with the tools in requirements.txt
  4. pre-commit (in shard 1 only)
  5. 'ibek pattern check' of each service's vendored runtime support
  6. helm template and lint of each service's chart, in a container
  7. each IOC's config, validated in its own image with its chart's env
A summary of every check is printed at the end.

At present step 7 only works with IOCs because it uses ibek. To support
future services that don't use ibek, we will need a standard entrypoint for
validating the config folder mounted at /epics/ioc/config.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import yaml

# this script lives in <repo>/.services/
ROOT = Path(__file__).resolve().parent.parent
SERVICES_DIR = ROOT / "services"
CI_WORK = ROOT / ".ci_work"
SKIP_LIST = ROOT / ".ci_skip_checks"

HELM_IMAGE = "alpine/helm:3.14.3"

# set from -v/--verbose or CI_VERIFY_VERBOSE=1 in main()
VERBOSE = False

# Files that are not any one service's own, so a change to one of them means
# every service is checked, the same as a manual full run:
#  - .helm-shared/ holds the charts and values.schema.json every service uses
#  - services/values.yaml holds the values every service is rendered with
#  - the files the template owns, since a template update changes what every
#    service's checks mean (e.g. the ibek pin in requirements.txt, or this
#    script's own checks). Keep this in step with .services/template_files;
#    it need not cover the files no check here uses (ci_verify_team.py,
#    update_checklist.py, template_files, the services/.*_template/ starters).
SHARED_FILES = re.compile(
    r"^(\.helm-shared/"
    r"|services/values\.yaml$"
    r"|\.services/ci_verify\.py$"
    r"|requirements\.txt$"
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
        # The check now running, so a failure can name it. Each check sets it
        # as it starts, including once per service inside the service loops.
        self.step = "setup"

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


def run(cmd: list[str], check=True, echo=True, **kwargs) -> subprocess.CompletedProcess:
    """Print a command, as 'set -x' would (unless echo=False), then run it.

    It fails the run if the command fails, unless check=False.
    """
    if echo:
        print("+ " + shlex.join(cmd))
    try:
        return subprocess.run(cmd, check=check, **kwargs)
    except FileNotFoundError:
        raise Failure(f"ERROR: {cmd[0]} is not installed") from None


def run_container(cmd: list[str], required_line: str | None = None) -> str:
    """Run a check in a container, and return what it printed to stdout.

    The command (a long shell script for helm) and its output are shown only
    if it fails, so a passing run stays short; with --verbose they are all
    shown as they come. stdout and stderr are always kept
    apart: kodman logs its progress to stderr line by line while a chart on
    stdout is block-buffered, so mixed together its messages would land
    mid-chart. If required_line is given and stdout lacks it, the step fails
    too: kodman can lose the end of the output and still exit 0.
    """
    if VERBOSE:
        # print stdout line by line as it comes, keeping a copy; stderr goes
        # straight to the terminal
        print("+ " + shlex.join(cmd))
        output = []
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as process:
            for line in process.stdout or []:
                print(line, end="")
                output.append(line)
        returncode, stdout, stderr = process.returncode, "".join(output), ""
    else:
        result = run(cmd, check=False, echo=False, capture_output=True, text=True)
        returncode, stdout, stderr = result.returncode, result.stdout, result.stderr

    missing = required_line is not None and required_line not in stdout.splitlines()
    if (returncode != 0 or missing) and not VERBOSE:
        print("+ " + shlex.join(cmd))
        print(stdout, end="")
        print(stderr, end="", file=sys.stderr)
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, cmd)
    if missing:
        raise Failure(
            f"ERROR: the output has no '{required_line}' line: it was cut short"
        )
    return stdout


def read_skip_list() -> set[str]:
    """The services named in .ci_skip_checks, one per line."""
    if not SKIP_LIST.exists():
        return set()
    return set(SKIP_LIST.read_text().splitlines())


# Choose the services to check
################################################################################


def all_services() -> list[str]:
    """Every service under services/ (hidden folders are template starters)."""
    return sorted(
        p.name
        for p in SERVICES_DIR.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def diff_ref(env) -> str:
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

    # A manual run (GitLab's Run pipeline button, GitHub's workflow_dispatch)
    # checks everything, so it can sweep the whole repo on demand.
    if trigger.startswith("web") or trigger == "workflow_dispatch":
        return ""
    # A push to the default branch checks only what that push changed, so a
    # green run means that push is good, not that every service still is.
    # A schedule, API or trigger run there has no previous commit, so it
    # checks everything; so does a run outside CI, where both are empty.
    if branch == default:
        return env.get("CI_COMMIT_BEFORE_SHA") or ""
    # A branch push, or an MR/PR, checks what changed since its target. A
    # GitLab MR pipeline has no CI_COMMIT_BRANCH, so it always lands here, and
    # a branch stacked on another branch checks only its own changes.
    return target


def changed_files(ref: str) -> tuple[str, list[str]]:
    """The merge base with ref, and the files changed since it.

    Gives ("", []) when ref is empty or cannot be fetched (a first or force
    push): there is then nothing safe to diff against.
    """
    if not ref:
        return "", []
    if run(["git", "fetch", "--quiet", "origin", ref], check=False).returncode != 0:
        return "", []
    merge_base = run(
        ["git", "merge-base", "HEAD", "FETCH_HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if merge_base.returncode != 0:
        return "", []
    base = merge_base.stdout.strip()
    # --no-renames: a moved file is listed at both its old and new paths
    diff = run(
        ["git", "diff", "--name-only", "--no-renames", base, "HEAD"],
        capture_output=True,
        text=True,
    )
    return base, diff.stdout.splitlines()


def shared_file_changed(changed: list[str]) -> bool:
    return any(SHARED_FILES.match(path) for path in changed)


def services_in(changed: list[str]) -> list[str]:
    """The services/<name>/ folders the changed files are in."""
    names = {path.split("/")[1] for path in changed if path.startswith("services/")}
    return sorted(name for name in names if not name.startswith("."))


def choose_services(args: list[str]) -> tuple[list[str], str]:
    """The services to check and a one-line description of why.

    Services named on the command line are checked with no diff at all: for
    anyone auditing a few services by hand, and for ci_verify_team.py. A CI
    pipeline never passes any. Otherwise diff_ref() says what to diff against.
    """
    if args:
        for name in args:
            if not (SERVICES_DIR / name).is_dir():
                raise Failure(f"ERROR: services/{name} does not exist")
        print(f"Checking the services given on the command line: {' '.join(args)}")
        return args, f"explicit selection: {' '.join(args)}"

    ref = diff_ref(os.environ)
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
    # a deleted service is in the diff but has nothing left to check
    services = [s for s in services_in(changed) if (SERVICES_DIR / s).is_dir()]
    return services, f"services changed since {ref} ({base[:8]})"


def take_shard(services: list[str], index: int, total: int) -> list[str]:
    """This CI job's share of the services: every total-th, from index (1-based).

    GitLab's 'parallel:' keyword sets CI_NODE_INDEX and CI_NODE_TOTAL, and the
    GitHub workflow's matrix sets the same two. A job left with none passes.
    """
    return services[index - 1 :: total]


# Shared chart links
################################################################################


def check_chart_links(services: list[str]):
    """Fail if a service's Chart.yaml or templates link is missing or empty.

    Most services link these into .helm-shared/. A link to a missing or empty
    folder renders a chart with no templates, or fails later with a confusing
    error, so report every broken link up front. Git does not keep empty
    folders, so a link that works in your checkout can be broken in CI's fresh
    clone. Only the chosen services are checked: a targeted run must not fail
    over a broken link in an unrelated service.
    """
    broken = []
    for service in services:
        for name in ("Chart.yaml", "templates"):
            link = SERVICES_DIR / service / name
            if not link.is_symlink():
                continue
            empty_folder = link.is_dir() and not any(link.iterdir())
            if not link.exists() or empty_folder:
                broken.append(f"  {link.relative_to(ROOT)} -> {os.readlink(link)}")
    if broken:
        raise Failure(
            "ERROR: these links point at a missing or empty target:\n"
            + "\n".join(sorted(broken))
            + "\nIf .helm-shared/ lost files in a template update, restore them from"
            + "\nthe commit before it: git checkout <commit> -- .helm-shared"
        )


# Tools, pre-commit and pattern check
################################################################################


def set_up_tools():
    """Make a venv with the tools in requirements.txt, and put it on PATH.

    uv itself is already here, as it runs this script; uv >= 0.5.6 is needed
    (uvx --constraints).
    """
    run(["uv", "--version"])
    venv = ROOT / ".venv"
    # python 3.13 to ensure the latest pydantic
    run(["uv", "venv", "--python", "3.13", "--clear", str(venv)])
    # the same as 'source .venv/bin/activate', for every command run from here
    os.environ["VIRTUAL_ENV"] = str(venv)
    os.environ["PATH"] = f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}"
    run(["uv", "pip", "install", "-r", "requirements.txt"])
    # install the hooks, and show which tool versions pre-commit will use
    run(["uvx", "pre-commit", "install"])
    run(["uvx", "ibek", "--version"])
    run(["uvx", "techui-builder", "--version"])


def run_pre_commit(summary: Summary):
    """Run pre-commit over the whole repo, or over one team's files.

    pre-commit checks the repository as a whole, not one service, so in a CI
    job split into shards only the first shard runs it.
    CI_VERIFY_TEAM_FILES is set by ci_verify_team.py to the tracked files the
    calling team's CODEOWNERS section matches (one per line), so a problem in
    a file another team owns does not fail this run. Set but empty means the
    team owns no files.
    """
    summary.step = "pre-commit"
    if os.environ.get("CI_NODE_INDEX", "1") != "1":
        summary.results.append("SKIP  pre-commit (runs in shard 1)")
    elif "CI_VERIFY_TEAM_FILES" in os.environ:
        team_files = os.environ["CI_VERIFY_TEAM_FILES"].splitlines()
        if team_files:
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
            summary.results.append("PASS  pre-commit (team-scoped)")
        else:
            summary.results.append("PASS  pre-commit (team-scoped: no files)")
    else:
        run(["uvx", "pre-commit", "run", "--all-files", "--show-diff-on-failure"])
        summary.results.append("PASS  pre-commit")


def check_patterns(summary: Summary, services: list[str], skip: set[str]):
    """Run 'ibek pattern check' on each service with a runtime-lock.yaml.

    The lock records the sha256 of every vendored file, and the check verifies
    the files still match it. A mismatch is ALWAYS a hard failure, on every
    branch: vendored files are DO-NOT-EDIT. To deliberately diverge from a
    vendored file, mark its lock entry 'DIRTY # <reason>' -- a visible,
    committed opt-in that the check tolerates. To merely try a throwaway edit,
    bypass with 'git commit --no-verify' and tolerate the red branch CI (a red
    check does not block deploying the branch to a cluster).
    """
    for service in services:
        if not (SERVICES_DIR / service / "runtime-lock.yaml").exists():
            continue
        if service in skip:
            print(f"Skipping pattern check for {service}")
            summary.results.append(f"SKIP  pattern check {service}")
            continue
        print(f"Checking vendored runtime-support for {service}")
        summary.step = f"pattern check {service}"
        run(["ibek", "pattern", "check", f"services/{service}"])
        summary.results.append(f"PASS  pattern check {service}")


# Helm charts and IOC configs, in containers
################################################################################


def container_tool() -> str:
    """DOCKER_PROVIDER if set, else docker if it works, else podman."""
    if os.environ.get("DOCKER_PROVIDER"):
        return os.environ["DOCKER_PROVIDER"]
    if (
        shutil.which("docker")
        and run(["docker", "version"], check=False, capture_output=True).returncode == 0
    ):
        return "docker"
    return "podman"


def container_options(docker: str) -> tuple[list[str], str]:
    """The SELinux options for 'docker run', and the suffix for each -v volume.

    On CI runners the working tree is on local disk, so :z relabelling works.
    On developer workstations it may sit on NFS, which does not support xattr,
    so labelling is disabled instead, except under kodman, which does not
    take --security-opt.
    """
    if os.environ.get("CI"):
        return [], ":z"
    if Path(docker).name == "kodman":
        return [], ""
    return ["--security-opt", "label=disable"], ""


# Runs in the helm container. kodman copies volumes into its pod rather than
# mounting them, so nothing written to a volume comes back: the rendered chart
# is printed to stdout between two marker lines instead.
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


def check_helm_chart(docker: str, options: list[str], vol: str, service: str) -> str:
    """Template and lint a service's chart, and return the rendered chart.

    The release is named after the service, as it is in production.
    """
    cmd = [
        docker, "run", "--rm", "--entrypoint", "bash", *options,
        "-v", f"{CI_WORK}:/services{vol}",
        "-v", f"{ROOT / '.helm-shared'}:/.helm-shared{vol}",
        HELM_IMAGE,
        "-c", HELM_SCRIPT.format(name=service),
    ]  # fmt: skip
    # fail rather than skip the IOC checks if the chart did not come back whole
    lines = run_container(cmd, required_line="### end of rendered chart").splitlines()
    start = lines.index("### rendered chart") + 1
    end = lines.index("### end of rendered chart")
    return "\n".join(lines[start:end])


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
        if not doc:
            continue
        workload_spec = doc.get("spec") or {}
        pod_spec = workload_spec.get("template", {}).get("spec", {})
        for container in pod_spec.get("containers") or []:
            env = {}
            for var in container.get("env") or []:
                if "valueFrom" not in var:
                    env[var["name"]] = var.get("value") or ""
            if "IOC_NAME" in env:
                iocs.append((env["IOC_NAME"], container["image"], env))
                break
    return iocs


# Runs in the IOC's own image.
# Prefer start.sh --test: it generates all runtime assets (st.cmd, db, pvi)
# exactly as in production, but skips hardware connections and the IOC binary
# launch. Released images without it fall back to a plain 'ibek runtime
# generate2', which only renders the config. The probe looks for any mention
# of --test in start.sh, however start.sh parses its arguments.
# Either way, 'timeout' inside the container makes a start.sh that blocks
# (e.g. 'ibek ioc do-wait' with an unreachable IP) fail fast instead of
# hanging the job. The timeout does not include the image pull, and when it
# fires the container's main process exits, so the container stops with it.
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


def check_ioc_config(docker, options, vol, service, image, env):
    """Validate a service's config/ioc.yaml in the IOC's image, with its env."""
    env_options = []
    for name, value in env.items():
        env_options += ["-e", f"{name}={value}"]
    run_container([
        docker, "run", "--rm", "--entrypoint", "bash", *options, *env_options,
        "-v", f"{CI_WORK / service / 'config'}:/epics/ioc/config{vol}",
        image,
        "-c", IOC_SCRIPT,
    ])  # fmt: skip


def check_services(summary: Summary, services: list[str], skip: set[str]):
    """Check every chosen service's chart, then every IOC's config.

    The services are copied (following links) to .ci_work, so the checks
    don't dirty the repo. Two passes: every chart is linted before any IOC
    image is pulled, so a chart or values error (seconds to find) is not held
    up behind the IOC launches of the services before it.
    """
    summary.step = "prepare the services to check"
    docker = container_tool()
    options, vol = container_options(docker)
    shutil.copy(SERVICES_DIR / "values.yaml", CI_WORK)
    for service in services:
        print(f"Preparing service: {service}")
        shutil.copytree(SERVICES_DIR / service, CI_WORK / service)

    to_check = []
    for service in services:
        if service in skip:
            print(f"Skipping {service}")
            summary.results.append(f"SKIP  {service}")
        else:
            to_check.append(service)

    charts = {}
    for service in to_check:
        print(f"Validating helm chart for {service}")
        summary.step = f"helm chart {service}"
        charts[service] = check_helm_chart(docker, options, vol, service)
        summary.results.append(f"PASS  helm chart {service}")

    for service in to_check:
        if not (CI_WORK / service / "config" / "ioc.yaml").is_file():
            continue  # no IOC config to validate
        summary.step = f"list IOCs {service}"
        iocs = iocs_in_chart(charts[service])
        if not iocs:
            summary.results.append(
                f"SKIP  IOC config {service} (no IOC container in the chart)"
            )
        for name, image, env in iocs:
            print(f"Validating {name} with {image}")
            summary.step = f"IOC config {name} ({image})"
            check_ioc_config(docker, options, vol, service, image, env)
            summary.results.append(f"PASS  IOC config {name}")


# The whole run
################################################################################


def verify(summary: Summary, args: list[str]):
    shutil.rmtree(CI_WORK, ignore_errors=True)
    CI_WORK.mkdir()

    # techui-support is a submodule; initialise it for the synoptic checks.
    # (runtime support is vendored per instance via 'ibek pattern', not a
    # submodule, so no further submodule init is required for it)
    run(["git", "submodule", "update", "--init"])

    summary.step = "choose the services to check"
    services, summary.scope = choose_services(args)
    total = int(os.environ.get("CI_NODE_TOTAL") or 1)
    if total > 1:
        index = int(os.environ["CI_NODE_INDEX"])
        shard = take_shard(services, index, total)
        summary.scope += (
            f"; shard {index}/{total}: {len(shard)} of {len(services)} services"
        )
        print(f"Shard {index}/{total} checks: {' '.join(shard) or 'no services'}")
        services = shard

    summary.step = "shared chart links"
    check_chart_links(services)
    summary.results.append("PASS  shared chart links")

    summary.step = "tool setup"
    set_up_tools()
    run_pre_commit(summary)

    skip = read_skip_list()
    check_patterns(summary, services, skip)
    check_services(summary, services, skip)

    shutil.rmtree(CI_WORK)


def main():
    global VERBOSE
    args = sys.argv[1:]
    VERBOSE = (
        os.environ.get("CI_VERIFY_VERBOSE") == "1"
        or "-v" in args
        or "--verbose" in args
    )
    args = [arg for arg in args if arg not in ("-v", "--verbose")]
    # print each line as it comes, so this script's output and that of the
    # commands it runs appear in order in a CI log
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    os.chdir(ROOT)
    summary = Summary()
    exit_code = 0
    try:
        verify(summary, args)
    except Failure as error:
        print(error, file=sys.stderr)
        exit_code = 1
    except subprocess.CalledProcessError as error:
        exit_code = error.returncode
    except Exception:  # noqa: BLE001
        # anything unexpected: show where, and still print the summary
        traceback.print_exc()
        exit_code = 1
    summary.print(exit_code)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
