"""Unit tests for the pure logic in template/.services/ci_verify.py."""

import subprocess
from pathlib import Path

import ci_verify
import pytest

FIXTURES = Path(__file__).parent / "list_iocs"


# which ref each kind of CI run diffs against ("" means check everything)
@pytest.mark.parametrize(
    "env, ref",
    [
        pytest.param({}, "", id="local run"),
        pytest.param(
            {
                "CI_PIPELINE_SOURCE": "merge_request_event",
                "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "stacked-base",
                "CI_DEFAULT_BRANCH": "main",
            },
            "stacked-base",
            id="gitlab merge request",
        ),
        pytest.param(
            {
                "CI_PIPELINE_SOURCE": "push",
                "CI_COMMIT_BRANCH": "main",
                "CI_DEFAULT_BRANCH": "main",
                "CI_COMMIT_BEFORE_SHA": "abc123",
            },
            "abc123",
            id="gitlab push to default branch",
        ),
        pytest.param(
            {
                "CI_PIPELINE_SOURCE": "schedule",
                "CI_COMMIT_BRANCH": "main",
                "CI_DEFAULT_BRANCH": "main",
            },
            "",
            id="gitlab schedule on default branch",
        ),
        pytest.param(
            {
                "CI_PIPELINE_SOURCE": "web",
                "CI_COMMIT_BRANCH": "feature",
                "CI_DEFAULT_BRANCH": "main",
            },
            "",
            id="gitlab manual run",
        ),
        pytest.param(
            {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_REF_NAME": "12/merge",
                "GITHUB_BASE_REF": "main",
                "CI_DEFAULT_BRANCH": "main",
            },
            "main",
            id="github pull request",
        ),
        pytest.param(
            {
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_REF_NAME": "feature",
                "CI_DEFAULT_BRANCH": "main",
                "CI_COMMIT_BEFORE_SHA": "abc123",
            },
            "main",
            id="github push to a branch",
        ),
        pytest.param(
            {
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_REF_NAME": "main",
                "CI_DEFAULT_BRANCH": "main",
                "CI_COMMIT_BEFORE_SHA": "abc123",
            },
            "abc123",
            id="github push to default branch",
        ),
        pytest.param(
            {
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF_NAME": "feature",
                "CI_DEFAULT_BRANCH": "main",
            },
            "",
            id="github manual run",
        ),
    ],
)
def test_diff_ref(env, ref):
    assert ci_verify.diff_ref(env) == ref


@pytest.mark.parametrize(
    "path",
    [
        ".helm-shared/templates/ioc.yaml",
        "services/values.yaml",
        ".services/ci_verify.py",
        "requirements.txt",
        ".gitlab-ci.yml",
        ".github/workflows/verify.yml",
        ".pre-commit-config.yaml",
        ".copier-answers.yml",
    ],
)
def test_shared_file(path):
    assert ci_verify.shared_file_changed(
        ["services/bl01t-ea-test-01/values.yaml", path]
    )


@pytest.mark.parametrize(
    "path",
    [
        "services/bl01t-ea-test-01/values.yaml",
        "services/values.yaml.orig",
        ".ci_skip_checks",
        ".services/requirements.txt",
        ".services/update_checklist.py",
        "README.md",
        "synoptic/index.bob",
    ],
)
def test_not_shared_file(path):
    assert not ci_verify.shared_file_changed([path])


def test_services_in():
    changed = [
        "services/b/values.yaml",
        "services/a/config/ioc.yaml",
        "services/b/config/ioc.yaml",
        "services/.ioc_template/values.yaml",
        "synoptic/index.bob",
    ]
    assert ci_verify.services_in(changed) == ["a", "b"]


def test_shards_share_the_services():
    services = ["a", "b", "c", "d", "e"]
    shards = [ci_verify.take_shard(services, index, 2) for index in (1, 2)]
    assert shards == [["a", "c", "e"], ["b", "d"]]


def test_shard_with_no_services():
    assert ci_verify.take_shard(["a", "b"], 99, 99) == []


COMMON_ENV = {"ARGOCD_SOURCE_REPO": "", "ARGOCD_SOURCE_Path": ""}


def ioc_env(name, **extra):
    return {
        **COMMON_ENV,
        "IOCSH_PS1": f"{name} > ",
        "IOC_NAME": name,
        "IOC_PREFIX": name,
        "IOC_LOCATION": "bl01t",
        "IOC_DOMAIN": "bl01t",
        "HOME": "/tmp",
        "TERM": "xterm-256color",
        **extra,
    }


def iocs_in(fixture):
    return ci_verify.iocs_in_chart((FIXTURES / fixture).read_text())


def test_ioc_instance():
    # the IOC container, not the extraContainer that shares its env; the value
    # with quotes and spaces comes back whole
    name = "bl01t-ea-test-01"
    assert iocs_in("ioc-instance.yaml") == [
        (
            name,
            "ghcr.io/epics-containers/ioc-adsimdetector-runtime:2025.5.1",
            ioc_env(name, GREETING='it\'s a "quoted" value with spaces'),
        )
    ]


def test_ioc_group():
    # one IOC per group member, each with its own variables
    image = "ghcr.io/epics-containers/ioc-adaravis-runtime:2025.5.1"
    assert iocs_in("ioc-group.yaml") == [
        (
            f"bl01t-ea-cams-{n}",
            image,
            ioc_env(f"bl01t-ea-cams-{n}", CAMERA_IP=f"172.23.0.{int(n)}", NAME=n),
        )
        for n in ("01", "02")
    ]


def test_no_ioc():
    assert iocs_in("no-ioc.yaml") == []


def test_summary_printed_on_unexpected_error(monkeypatch, capsys, tmp_path):
    def broken_verify(summary, args):
        summary.step = "helm chart broken"
        raise ValueError("something nobody expected")

    monkeypatch.chdir(tmp_path)  # main() changes directory; undo it afterwards
    monkeypatch.setattr(ci_verify, "verify", broken_verify)
    with pytest.raises(SystemExit) as exit_info:
        ci_verify.main()
    assert exit_info.value.code == 1
    out = capsys.readouterr()
    assert "ValueError: something nobody expected" in out.err
    assert "FAIL  helm chart broken (exit 1)" in out.out


HELM_STUB = str(Path(__file__).parent / "helm_stub.sh")


def test_helm_chart_quiet_on_success(capfd):
    chart = ci_verify.check_helm_chart(HELM_STUB, [], "", "svc")
    # stderr stays out of the chart, and nothing the container printed shows
    assert chart == "kind: Pod\nmetadata: {name: test}"
    out, err = capfd.readouterr()
    assert "kind: Pod" not in out
    assert "progress message" not in out + err
    assert "+ " not in out


def test_helm_chart_verbose_streams_its_output(monkeypatch, capfd):
    monkeypatch.setattr(ci_verify, "VERBOSE", True)
    chart = ci_verify.check_helm_chart(HELM_STUB, [], "", "svc")
    assert chart == "kind: Pod\nmetadata: {name: test}"
    out, err = capfd.readouterr()
    assert "kind: Pod" in out
    assert "progress message" in err


def test_helm_chart_failure_shows_its_output(monkeypatch, capfd):
    monkeypatch.setenv("HELM_STUB", "fail")
    with pytest.raises(subprocess.CalledProcessError):
        ci_verify.check_helm_chart(HELM_STUB, [], "", "svc")
    out, err = capfd.readouterr()
    assert f"+ {HELM_STUB} run" in out
    assert "kind: Pod" in out
    assert "progress message" in err


def test_helm_chart_fails_when_cut_short(monkeypatch, capfd):
    monkeypatch.setenv("HELM_STUB", "cut")
    with pytest.raises(ci_verify.Failure):
        ci_verify.check_helm_chart(HELM_STUB, [], "", "svc")
    out, err = capfd.readouterr()
    assert "kind: Pod" in out
    assert "progress message" in err
