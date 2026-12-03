#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""List the IOCs in a service's rendered helm chart, for ci_verify.sh.

ci_verify.sh validates config/ioc.yaml in each IOC's own image and with the
environment that IOC gets in production, so that {{ env.NAME }} in ioc.yaml
renders as it will when deployed. Both come from the `helm template` output:
an IOC is a container that sets IOC_NAME, which the ioc-instance chart sets
for every IOC it renders - once for an ioc-instance, once per iocs entry for
an ioc-group, and inside sub-charts too.

Prints one line per IOC, ready for bash to eval into an array: the IOC name,
its image, then a `-e NAME=VALUE` pair per variable, all shell quoted. Prints
nothing if the chart has no IOC.
"""

import shlex
import sys

import yaml


def iocs(docs):
    """Yield the first container setting IOC_NAME in each workload."""
    for doc in docs:
        spec = ((doc or {}).get("spec") or {}).get("template", {}).get("spec", {})
        for container in spec.get("containers") or []:
            env = {
                e["name"]: e.get("value") or ""
                for e in container.get("env") or []
                if "valueFrom" not in e
            }
            if "IOC_NAME" in env:
                yield container["image"], env
                break


def main(rendered_path):
    with open(rendered_path) as f:
        for image, env in iocs(yaml.safe_load_all(f)):
            args = [env["IOC_NAME"], image]
            for name, value in env.items():
                args += ["-e", f"{name}={value}"]
            print(shlex.join(args))


if __name__ == "__main__":
    main(sys.argv[1])
