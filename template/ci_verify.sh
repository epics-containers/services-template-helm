#!/bin/bash

# CI to verify all the instances specified in this repo have valid configs.
# The intention here is to verify that any mounted config folder will work
# with the container image specified in values.yaml
#
# At present this will only work with IOCs because it uses ibek. To support
# other future services that don't use ibek, we will need to add a standard
# entrypoint for validating the config folder mounted at /epics/ioc/config.

ROOT=$(realpath $(dirname ${0}))
set -xe

# Print a summary of every check when the script exits. set -e stops at the
# first failing command, so a failure is always the last step recorded in STEP.
RESULTS=()
STEP="setup"
summary() {
    local rc=$?
    { set +x; } 2>/dev/null
    echo
    echo "==================== ci_verify summary ===================="
    echo "  scope: ${SCOPE:-not reached}"
    local r
    for r in "${RESULTS[@]}"; do echo "  ${r}"; done
    if [[ ${rc} -ne 0 ]]; then
        echo "  FAIL  ${STEP} (exit ${rc})"
        echo "Stopped at the first failure: later checks did not run."
    else
        echo "All checks passed."
    fi
    echo "==========================================================="
}
trap summary EXIT

rm -rf ${ROOT}/.ci_work/
mkdir -p ${ROOT}/.ci_work

# Perform pre-commit checks to ensure techui-builder has validated the synoptic
# and that each instance's ioc.schema.json is up to date.
################################################################################


cd ${ROOT}
# techui-support is a submodule; initialise it for the synoptic checks.
# (runtime support is vendored per instance via 'ibek pattern', not a
#  submodule, so no further submodule init is required for it)
git submodule update --init

# Choose the services to check
################################################################################
# An explicit list of service names on the command line checks only those,
# skipping the diff against the target branch entirely: used by anyone
# auditing a subset of services by hand, and by ci_verify_team.py for
# CODEOWNERS-based per-team verification, on either platform. A CI pipeline
# always calls this script with no arguments, so this only ever happens on
# a manual, local run.
#
# With no arguments: a manually-run pipeline always checks every service, so
# it can be used to sweep the whole repo on demand. A push to the default
# branch checks only what that push changed, so a green run means that push
# is good, not that every service still is. A GitLab merge request pipeline
# (CI_PIPELINE_SOURCE=merge_request_event, which has no CI_COMMIT_BRANCH) or
# a GitHub pull request from a fork checks what has changed since the MR/PR
# target, so on GitLab a branch stacked on another branch checks only its own
# changes. A GitHub push to any other branch checks what has changed since
# the default branch. Outside CI, or when the base commit cannot be fetched
# (a first or force push, or a schedule, API or trigger run on the default
# branch, which has no previous commit), every service is checked, since
# there is nothing to safely diff against.
STEP="choose the services to check"
if [[ $# -gt 0 ]]; then
    for svc in "$@"; do
        [[ -d "${ROOT}/services/${svc}" ]] || {
            echo "ERROR: services/${svc} does not exist" >&2
            exit 1
        }
    done
    echo "Checking the services given on the command line: $*"
    SCOPE="explicit selection: $*"
    SERVICES="$*"
else
    # CI_MERGE_REQUEST_TARGET_BRANCH_NAME (GitLab MR target) and GITHUB_BASE_REF
    # (GitHub PR target) are each set only on their own platform, so this picks
    # up whichever CI produced the run. CI_DEFAULT_BRANCH and CI_COMMIT_BEFORE_SHA
    # are GitLab predefined variables; the GitHub workflow sets them itself.
    target=${CI_MERGE_REQUEST_TARGET_BRANCH_NAME:-${GITHUB_BASE_REF:-${CI_DEFAULT_BRANCH:-}}}
    branch=${CI_COMMIT_BRANCH:-${GITHUB_REF_NAME:-}}
    default=${CI_DEFAULT_BRANCH:-}
    case ${CI_PIPELINE_SOURCE:-}${GITHUB_EVENT_NAME:-}/$branch/$default/$target in
        web*|*workflow_dispatch*)  REF= ;;                       # manual full run: no base to diff from
        */"$default"/"$default"/*) REF=$CI_COMMIT_BEFORE_SHA ;;  # default-branch push: diff from just before this push
        */*/*/?*)                  REF=$target ;;                # branch or MR/PR: diff from its target
        *)                         REF= ;;                       # fallback: nothing to compare against
    esac

    if [[ -n "${REF}" ]] &&
        git fetch --quiet origin "${REF}" &&
        DIFF_BASE=$(git merge-base HEAD FETCH_HEAD); then
        CHANGED=$(git diff --name-only "${DIFF_BASE}" HEAD)
        # .helm-shared/ (the ioc-instance/ioc-group charts and values.schema.json
        # every service's chart depends on) and services/values.yaml (the values
        # every service's helm template/lint is rendered with) are not any one
        # service's own files. Neither are the files the template itself owns
        # -- listed in .template_files; keep this pattern in step with that
        # list (it need not cover ci_verify_team.py, update_checklist.sh,
        # .template_files or the services/.*_template/ starters, which no
        # check here uses) -- since a template
        # update changes what every service's checks mean (e.g. the ibek pin
        # in requirements.txt, or ci_verify.sh's own checks). A change to any
        # of these is treated the same as a manual full run.
        SHARED_FILES='^(\.helm-shared/|services/values\.yaml$|ci_verify\.sh$|list_iocs\.py$|\.gitlab-ci\.yml$|\.github/workflows/|\.pre-commit-config\.yaml$|requirements\.txt$|\.copier-answers\.yml$)'
        if echo "${CHANGED}" | grep -qE "${SHARED_FILES}"; then
            echo "Shared file changed since ${REF} (${DIFF_BASE}): checking all services"
            SCOPE="all services (shared file changed since ${REF} (${DIFF_BASE:0:8}))"
            SERVICES=$(ls "${ROOT}/services")
        else
            echo "Checking services changed since ${REF} (${DIFF_BASE})"
            SCOPE="services changed since ${REF} (${DIFF_BASE:0:8})"
            SERVICES=$(echo "${CHANGED}" | grep '^services/' | cut -d/ -f2 | sort -u)
        fi
    else
        echo "Checking all services"
        SCOPE="all services"
        SERVICES=$(ls "${ROOT}/services")
    fi
fi

# Split the chosen services across parallel CI jobs: GitLab's 'parallel:'
# keyword sets CI_NODE_INDEX (1-based) and CI_NODE_TOTAL, and the GitHub
# workflow's matrix sets the same two variables. Each job keeps every
# CI_NODE_TOTAL-th existing service, starting at its own index, so the jobs
# share the services between them and a job left with none passes. Unset (a
# local run) or a total of 1 checks every chosen service, as before.
if [[ ${CI_NODE_TOTAL:-1} -gt 1 ]]; then
    shard=()
    count=0
    for svc in ${SERVICES}; do
        [[ -d "${ROOT}/services/${svc}" ]] || continue
        if (( count % CI_NODE_TOTAL == CI_NODE_INDEX - 1 )); then
            shard+=("${svc}")
        fi
        count=$((count + 1))
    done
    SERVICES="${shard[*]}"
    SCOPE="${SCOPE}; shard ${CI_NODE_INDEX}/${CI_NODE_TOTAL}: ${#shard[@]} of ${count} services"
    echo "Shard ${CI_NODE_INDEX}/${CI_NODE_TOTAL} checks: ${SERVICES:-no services}"
fi

# true if $1 is one of the chosen SERVICES (space/newline separated)
in_services() {
    local s
    for s in ${SERVICES}; do [[ "${s}" == "$1" ]] && return 0; done
    return 1
}

# Check the chosen services' shared chart links resolve
################################################################################
# Most services link templates/ and Chart.yaml into .helm-shared/. A link to a
# missing or empty folder renders a chart with no templates, or fails later
# with a confusing error, so report every broken link up front. Git does not
# keep empty folders, so a link that works in your checkout can still be broken
# in CI's fresh clone.
#
# Scoped to the services chosen above (see "Choose the services to check"):
# a targeted run must not fail over a broken link in an unrelated service.
STEP="shared chart links"
broken=()
while IFS= read -r link; do
    instance_name=$(basename "$(dirname "${link}")")
    in_services "${instance_name}" || continue
    if [[ ! -e ${link} ]] || { [[ -d ${link} ]] && [[ -z $(ls -A "${link}/") ]]; }; then
        broken+=("${link#${ROOT}/} -> $(readlink "${link}")")
    fi
done < <(find "${ROOT}/services" -mindepth 2 -maxdepth 2 -type l \( -name templates -o -name Chart.yaml \) | sort)
if [[ ${#broken[@]} -gt 0 ]]; then
    { set +x; } 2>/dev/null
    echo "ERROR: these links point at a missing or empty target:" >&2
    printf '  %s\n' "${broken[@]}" >&2
    echo "If .helm-shared/ lost files in a template update, restore them from the" >&2
    echo "commit before it: git checkout <commit> -- .helm-shared" >&2
    exit 1
fi
RESULTS+=("PASS  shared chart links")

# install uv only if it is missing: a local pip may be unable to install it
if ! command -v uv >/dev/null; then
    pip install uv || {
        echo "ERROR: uv not found and pip could not install it." >&2
        echo "Install uv from https://docs.astral.sh/uv/ and re-run." >&2
        exit 1
    }
fi
# a pre-installed uv is reused as-is: >= 0.5.6 is needed (uvx --constraints)
uv --version
# use python 3.13 to ensure latest pydantic
uv venv --python 3.13 --clear
source .venv/bin/activate
uv pip install -r requirements.txt

# run pre-commit checking which tool versions will be used.
uvx pre-commit install
uvx ibek --version
uvx techui-builder --version
STEP="pre-commit"
# CI_VERIFY_TEAM_FILES (set by ci_verify_team.py -- a newline-separated
# list of every tracked file the calling team's CODEOWNERS section matches)
# scopes pre-commit to just those files, so an unresolved problem in a file
# another team owns does not fail this run. Set but empty means the team owns
# no files, so there is nothing to check. Unset -- a plain ci_verify.sh call,
# with or without an explicit service list, on either platform -- runs
# pre-commit over the whole repository. pre-commit checks the repository as a
# whole, not one service, so in a CI job split into shards only the first
# shard runs it.
if [[ ${CI_NODE_INDEX:-1} -ne 1 ]]; then
    RESULTS+=("SKIP  pre-commit (runs in shard 1)")
elif [[ -n "${CI_VERIFY_TEAM_FILES+set}" ]]; then
    if [[ -z "${CI_VERIFY_TEAM_FILES}" ]]; then
        RESULTS+=("PASS  pre-commit (team-scoped: no files)")
    else
        readarray -t team_files <<<"${CI_VERIFY_TEAM_FILES}"
        uvx pre-commit run --show-diff-on-failure --files "${team_files[@]}"
        RESULTS+=("PASS  pre-commit (team-scoped)")
    fi
else
    uvx pre-commit run --all-files --show-diff-on-failure
    RESULTS+=("PASS  pre-commit")
fi

# Verify vendored runtime-support integrity for every instance
################################################################################
# Each instance that has vendored patterns carries a runtime-lock.yaml at its
# root recording the sha256 of every vendored file. 'ibek pattern check'
# verifies the on-disk files still match the lock.
#
# A hash mismatch is ALWAYS a hard failure, on every branch: vendored files are
# DO-NOT-EDIT. To deliberately diverge from a pristine vendored file, mark its
# entry in runtime-lock.yaml as 'DIRTY # <reason>' -- a visible, committed opt-in
# that 'ibek pattern check' tolerates. To merely try a throwaway edit, bypass with
# 'git commit --no-verify' and tolerate the red branch CI (a red check does not
# block deploying the branch to a cluster).

shopt -s nullglob
for lock in ${ROOT}/services/*/runtime-lock.yaml; do
    instance_dir=$(dirname "${lock}")
    instance_name=$(basename "${instance_dir}")

    # restrict to the chosen services (see "Choose the services to check" above)
    in_services "${instance_name}" || continue

    # honour .ci_skip_checks
    checks=${ROOT}/.ci_skip_checks
    if [[ -f "${checks}" ]] && grep -Fxq -- "${instance_name}" "${checks}"; then
        echo "Skipping pattern check for ${instance_name}"
        RESULTS+=("SKIP  pattern check ${instance_name}")
        continue
    fi

    echo "Checking vendored runtime-support for ${instance_name}"
    STEP="pattern check ${instance_name}"
    ibek pattern check "services/${instance_name}"
    RESULTS+=("PASS  pattern check ${instance_name}")
done
shopt -u nullglob

# Verify the IOC instance definitions
################################################################################
STEP="prepare the services to check"
# if a docker provider is specified, use it
if [[ $DOCKER_PROVIDER ]]; then
    docker=$DOCKER_PROVIDER
# Otherwise use docker if available else use podman
else
    if ! docker version &>/dev/null; then docker=podman; else docker=docker; fi
fi

# On CI runners the working tree is on local disk so :z SELinux relabelling
# works fine. On developer workstations the tree may sit on NFS which does not
# support xattr; disable SELinux labelling instead.
if [[ -n "${CI:-}" ]]; then
    vol_z=":z"
    selinux_opt=""
elif [[ $(basename "${docker}") != "kodman" ]]; then
    vol_z=""
    selinux_opt="--security-opt label=disable"
else
    vol_z=""
    selinux_opt=""
fi

# Need to make sure values.yaml is included in the ci
cp -L "${ROOT}/services/values.yaml" "${ROOT}/.ci_work/"

# copy the services to check to a temporary location to avoid dirtying the repo
for svc in $SERVICES; do
  # skip values.yaml and deleted services
  [[ -d "${ROOT}/services/$svc" ]] || continue
  echo "Preparing service: $svc"
  cp -Lr "${ROOT}/services/$svc" "${ROOT}/.ci_work/"
done

# Two passes: every chart is linted before any IOC image is pulled, so a chart
# or values error (seconds to find) is not held up behind the IOC launches of
# the services before it.
# enable nullglob so * is not taken literally if no services are changed
shopt -s nullglob
for service in ${ROOT}/.ci_work/*/  # */ to skip files
do
    ### Lint each service chart and validate if schema given ###
    service_name=$(basename $service)

    # skip services appearing in .ci_skip_checks
    checks=${ROOT}/.ci_skip_checks
    if [[ -f "${checks}" ]] && grep -Fxq -- "${service_name}" "${checks}"; then
        echo "Skipping ${service_name}"
        RESULTS+=("SKIP  ${service_name}")
        continue
    fi

    # The rendered chart is kept in .ci_work for list_iocs.py in the IOC pass;
    # it is named after the service, which is the release name in production.
    # kodman copies volumes into its pod rather than mounting them, so nothing
    # written there comes back: the chart is printed between two marker lines
    # instead, and picked out of the output. tee keeps the output in the log, and PIPESTATUS
    # still fails the step if helm does. stderr is not piped to tee: kodman logs
    # its progress there line by line while the chart on stdout is
    # block-buffered, so it would land mid-chart.
    echo "Validating helm chart for ${service_name}"
    STEP="helm chart ${service_name}"
    $docker run --rm --entrypoint bash \
        $selinux_opt \
        -v "${ROOT}/.ci_work:/services${vol_z}" \
        -v "${ROOT}/.helm-shared:/.helm-shared${vol_z}" \
        alpine/helm:3.14.3 \
        -c "
           helm dependency update /services/$service_name &&
           helm template $service_name /services/$service_name \\
             --values /services/values.yaml \\
             --values /services/$service_name/values.yaml \\
             > /tmp/rendered.yaml &&
           helm lint /services/$service_name --values /services/values.yaml \\
             --values /services/$service_name/values.yaml &&
           rm -rf /services/$service_name/charts &&
           echo '### rendered chart' &&
           cat /tmp/rendered.yaml &&
           echo '### end of rendered chart'
        " | tee "${ROOT}/.ci_work/${service_name}.helm.log"
    [[ ${PIPESTATUS[0]} -eq 0 ]]
    # fail rather than skip the IOC checks if the chart did not come back whole
    grep -qx '### end of rendered chart' "${ROOT}/.ci_work/${service_name}.helm.log"
    sed -n '/^### rendered chart$/,/^### end of rendered chart$/{//!p}' \
        "${ROOT}/.ci_work/${service_name}.helm.log" \
        > "${ROOT}/.ci_work/${service_name}.rendered.yaml"
    RESULTS+=("PASS  helm chart ${service_name}")
done

for service in ${ROOT}/.ci_work/*/
do
    service_name=$(basename $service)

    # already reported as SKIP in the helm chart pass
    if [[ -f "${checks}" ]] && grep -Fxq -- "${service_name}" "${checks}"; then
        continue
    fi

    ### Validate each ioc config ###
    # Skip if subfolder has no config to validate
    if [ ! -f "${service}/config/ioc.yaml" ]; then
        continue
    fi

    # list_iocs.py prints a line per IOC in the rendered chart - one for an
    # ioc-instance, one per iocs entry for an ioc-group - holding its name, its
    # image and the -e options for the environment the chart gives it, so that
    # {{ env.NAME }} in ioc.yaml renders here as it will when deployed.
    STEP="list IOCs ${service_name}"
    iocs=$("${ROOT}/list_iocs.py" "${ROOT}/.ci_work/${service_name}.rendered.yaml")

    if [ -n "${iocs}" ]; then
        mapfile -t iocs <<< "${iocs}"

        for ioc in "${iocs[@]}"; do
            eval "ioc=(${ioc})"
            ioc_name=${ioc[0]}
            image=${ioc[1]}
            echo "Validating ${ioc_name} with ${image}"
            STEP="IOC config ${ioc_name} (${image})"

            # Prefer start.sh --test (generates all runtime assets - st.cmd, db,
            # pvi - exactly as in production, but skips hardware connections and
            # the IOC binary launch).
            # For released images without this test feature, fall back to a plain
            # 'ibek runtime generate2' which only renders the config and
            # never touches start.sh or the IOC binary.
            # Either way, the validation runs under 'timeout' inside the container,
            # so a start.sh that blocks (e.g. 'ibek ioc do-wait' with an unreachable
            # IP) fails fast instead of hanging the job. The timeout does not
            # include the image pull, and when it fires the container's main
            # process exits, so the container stops with it.
            # The probe looks for any mention of --test in start.sh, however
            # start.sh parses its arguments.
            $docker run --rm --entrypoint bash \
                $selinux_opt \
                "${ioc[@]:2}" \
                -v "${service}/config:/epics/ioc/config${vol_z}" \
                "${image}" \
                -c "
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
                "
            RESULTS+=("PASS  IOC config ${ioc_name}")
        done
    else
        RESULTS+=("SKIP  IOC config ${service_name} (no IOC container in the chart)")
    fi
done

rm -r ${ROOT}/.ci_work
