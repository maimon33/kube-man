#!/usr/bin/env python3
"""kubectl stand-in for tests (no kubectl binary in CI): supports
`[--kubeconfig F] [--context C] [--request-timeout Ns] get --raw /version`.
Uses the official Kubernetes Python client, which loads kubeconfig (merged
KUBECONFIG lists, CA data, tls-server-name, exec credential plugins) like kubectl.
"""
import argparse
import json
import sys

from kubernetes import client, config

parser = argparse.ArgumentParser()
parser.add_argument("--kubeconfig")
parser.add_argument("--context")
parser.add_argument("--request-timeout", default="20s")
parser.add_argument("verb")
parser.add_argument("--raw")
args = parser.parse_args()
if args.verb != "get" or args.raw != "/version":
    sys.exit("only `get --raw /version` is supported")
try:
    config.load_kube_config(config_file=args.kubeconfig, context=args.context)
    info = client.VersionApi().get_code(_request_timeout=float(args.request_timeout.rstrip("s")))
except Exception as error:  # Mirror kubectl: one error line on stderr, exit 1.
    print(f"error: {str(error).splitlines()[0] if str(error) else type(error).__name__}", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"gitVersion": info.git_version, "platform": info.platform}))
