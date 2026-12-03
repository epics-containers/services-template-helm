#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""Print the environment of each IOC in a service's rendered helm chart.

ci_verify.sh validates config/ioc.yaml with the environment each IOC gets in
production, so that {{ env.NAME }} in ioc.yaml renders as it will when
deployed. That environment comes from the ioc-instance chart (IOC_NAME,
IOC_PREFIX, ...), the service's ioc-instance.env and, for an ioc-group, the
variables of each entry in iocs - so take it from the `helm template` output
rather than working it out again here.

Prints one line per IOC, ready for bash to eval into an array: the IOC name,
then a `-e NAME=VALUE` pair per variable, shell quoted. A chart with no IOC
container gets a single line with just IOC_NAME set to the service name.
"""

import shlex
import sys

import yaml


def ioc_envs(docs):
    """Yield the env of the first container setting IOC_NAME in each workload."""
    for doc in docs:
        spec = ((doc or {}).get("spec") or {}).get("template", {}).get("spec", {})
        for container in spec.get("containers") or []:
            env = {
                e["name"]: e.get("value") or ""
                for e in container.get("env") or []
                if "valueFrom" not in e
            }
            if "IOC_NAME" in env:
                yield env
                break


def main(rendered_path, service_name):
    with open(rendered_path) as f:
        envs = list(ioc_envs(yaml.safe_load_all(f)))
    for env in envs or [{"IOC_NAME": service_name}]:
        args = [env["IOC_NAME"]]
        for name, value in env.items():
            args += ["-e", f"{name}={value}"]
        print(shlex.join(args))


if __name__ == "__main__":
    main(*sys.argv[1:])
