#!/bin/bash
# Render the template from this checkout with one answers file, then run the
# generated repo's own CI script (pre-commit plus helm lint/template of every
# service) on the result.
#
# usage: tests/test_template.sh tests/answers/<name>.yml [output dir]

set -xe

answers=$(realpath "${1:?usage: $0 <answers file> [output dir]}")
template=$(realpath "$(dirname "${0}")/..")
out=${2:-$(mktemp -d)}

uvx copier copy --defaults --vcs-ref HEAD \
    --data-file "${answers}" "${template}" "${out}"

cd "${out}"

[[ "$(git config --file .gitmodules submodule.synoptic/techui-support.url)" == \
    "https://github.com/DiamondLightSource/techui-support.git" ]]

git init --quiet
git add --all
git -c user.name=ci -c user.email=ci@example.com commit --quiet -m "rendered from template"

# the rendered repo is standalone with no remote: do not let the outer CI's
# PR variables make ci_verify.py look for a base branch that does not exist
unset GITHUB_BASE_REF CI_MERGE_REQUEST_TARGET_BRANCH_NAME
.services/ci_verify.py

# a CI shard left with no services passes, and its summary names the shard
CI_NODE_INDEX=99 CI_NODE_TOTAL=99 .services/ci_verify.py > shard.log 2>&1 || {
    cat shard.log
    exit 1
}
grep -q "scope: .*; shard 99/99: 0 of [0-9]* services" shard.log

# a service whose templates link points at an empty folder must fail the
# shared chart links check, before any of the slower checks run
rm .helm-shared/templates/*
if .services/ci_verify.py > broken.log 2>&1; then
    echo "ci_verify.py passed with an empty .helm-shared/templates" >&2
    exit 1
fi
grep -q "FAIL  shared chart links" broken.log

# update_checklist.py lists the template's own files (template_files) as
# their own first group, and a service under its CODEOWNERS team
git checkout --quiet -- .
echo "# changed" >> .services/ci_verify.py
echo "# changed" >> "$(ls -d services/*-epics-pvcs)/values.yaml"
git -c user.name=ci -c user.email=ci@example.com commit --quiet -am "fake update"
.services/update_checklist.py HEAD~1 > checklist.log
cat checklist.log
head -1 checklist.log | grep -qxF "[Template's own files (keep the template's version)]"
sed -n 2p checklist.log | grep -qx "  merged  .services/ci_verify.py"
grep -qx "  merged  services/.*-epics-pvcs/values.yaml" checklist.log
if grep -q "Not in any CODEOWNERS" checklist.log; then
    echo "update_checklist.py reported a file as in no CODEOWNERS section" >&2
    exit 1
fi
