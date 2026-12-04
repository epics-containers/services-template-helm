#!/bin/bash
# Check template/list_iocs.py against rendered `helm template` output in
# tests/list_iocs/: ioc-instance.yaml and ioc-group.yaml were rendered from
# ec-helm-charts' ioc-instance and ioc-group charts; no-ioc.yaml has no IOC.
# Each output line is eval'ed the way ci_verify.sh does it.
#
# usage: tests/test_list_iocs.sh

set -e

here=$(realpath "$(dirname "${0}")")
list_iocs=${here}/../template/list_iocs.py
failed=0

# expect <fixture> <expected IOC line>... - each expected line is the joined
# words the eval of one output line should give
expect() {
    local fixture=$1 out ioc got bad=0
    shift
    out=$("${list_iocs}" "${here}/list_iocs/${fixture}")
    local -a lines=()
    [ -n "${out}" ] && mapfile -t lines <<< "${out}"
    if [ "${#lines[@]}" -ne "$#" ]; then
        echo "FAIL ${fixture}: expected $# IOCs, got ${#lines[@]}:"
        echo "${out}"
        failed=1
        return
    fi
    for ioc in "${lines[@]}"; do
        eval "ioc=(${ioc})"
        got=$(printf '%s|' "${ioc[@]}")
        if [ "${got}" != "$1" ]; then
            echo "FAIL ${fixture}:"
            echo "  expected: $1"
            echo "  got:      ${got}"
            bad=1
        fi
        shift
    done
    if [ "${bad}" -ne 0 ]; then failed=1; else echo "ok   ${fixture}"; fi
}

common='-e|ARGOCD_SOURCE_REPO=|-e|ARGOCD_SOURCE_Path=|'

# the IOC container, not the extraContainer that shares its env; the value
# with quotes and spaces comes back whole
expect ioc-instance.yaml \
    "bl01t-ea-test-01|ghcr.io/epics-containers/ioc-adsimdetector-runtime:2025.5.1|${common}-e|IOCSH_PS1=bl01t-ea-test-01 > |-e|IOC_NAME=bl01t-ea-test-01|-e|IOC_PREFIX=bl01t-ea-test-01|-e|IOC_LOCATION=bl01t|-e|IOC_DOMAIN=bl01t|-e|HOME=/tmp|-e|TERM=xterm-256color|-e|GREETING=it's a \"quoted\" value with spaces|"

# one line per group member, each with its own variables
expect ioc-group.yaml \
    "bl01t-ea-cams-01|ghcr.io/epics-containers/ioc-adaravis-runtime:2025.5.1|${common}-e|IOCSH_PS1=bl01t-ea-cams-01 > |-e|IOC_NAME=bl01t-ea-cams-01|-e|IOC_PREFIX=bl01t-ea-cams-01|-e|IOC_LOCATION=bl01t|-e|IOC_DOMAIN=bl01t|-e|HOME=/tmp|-e|TERM=xterm-256color|-e|CAMERA_IP=172.23.0.1|-e|NAME=01|" \
    "bl01t-ea-cams-02|ghcr.io/epics-containers/ioc-adaravis-runtime:2025.5.1|${common}-e|IOCSH_PS1=bl01t-ea-cams-02 > |-e|IOC_NAME=bl01t-ea-cams-02|-e|IOC_PREFIX=bl01t-ea-cams-02|-e|IOC_LOCATION=bl01t|-e|IOC_DOMAIN=bl01t|-e|HOME=/tmp|-e|TERM=xterm-256color|-e|CAMERA_IP=172.23.0.2|-e|NAME=02|"

# a chart with no IOC prints nothing
expect no-ioc.yaml

exit "${failed}"
