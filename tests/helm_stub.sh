#!/bin/bash
# Stands in for docker in test_ci_verify.py: prints a chart the way the helm
# container does, with a progress message on stderr in the middle (as kodman
# does). HELM_STUB=fail exits non-zero; HELM_STUB=cut drops the end marker.
echo "### rendered chart"
echo "kind: Pod"
echo "kodman: progress message" >&2
echo "metadata: {name: test}"
[[ ${HELM_STUB} == fail ]] && exit 3
[[ ${HELM_STUB} == cut ]] && exit 0
echo "### end of rendered chart"
