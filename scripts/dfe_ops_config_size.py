#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/dfe_ops_config_size.py
#  Purpose:      `dfe-ops config-size` -- fail when an app's ConfigMap passes half
#                the size the Kubernetes API accepts.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""How close each app's ConfigMap is to the API server's limit.

An app's sources and routes all sit in its one config ConfigMap. Past the limit the
API server refuses it, Argo's sync fails, and the app keeps its old config.
"""

import argparse
import base64
import json
import os
import threading

from dfe_ops_engine_kube import kubectl
from dfe_ops_readiness_report import kubectl_prefix

# Kubernetes' own cap on a ConfigMap's decoded data (MaxSecretSize in core/v1).
CAP_KIB = 1024
GATE_KIB = CAP_KIB // 2
SAMPLE_SECONDS = 15.0


def data_bytes(config_map: dict) -> int:
    """Return the bytes the API server counts: every value, binary ones decoded."""
    text = (config_map.get("data") or {}).values()
    binary = (config_map.get("binaryData") or {}).values()
    return sum(len(v.encode()) for v in text) + sum(
        len(base64.b64decode(v)) for v in binary
    )


class Sizes:
    """The largest each ConfigMap in one namespace has been seen at."""

    def __init__(self, kube: list[str], namespace: str) -> None:
        self._get = [*kube, "-n", namespace]
        self.namespace = namespace
        self.peaks: dict[str, int] = {}
        self.error = "never read"

    def sample(self) -> None:
        """Read every ConfigMap once, keeping the reason when the read fails."""
        code, out, err = kubectl(self._get, "get", "configmaps", "-o", "json")
        if code:
            self.error = err or f"exit {code}"
            return
        try:
            sizes = {
                item["metadata"]["name"]: data_bytes(item)
                for item in json.loads(out)["items"]
            }
        except (KeyError, TypeError, ValueError) as error:
            self.error = f"kubectl's answer is no ConfigMap list: {error!r}"
            return
        self.error = ""
        for name, size in sizes.items():
            self.peaks[name] = max(self.peaks.get(name, 0), size)

    def watch(self, stop: threading.Event) -> None:
        """Sample until *stop* and once after it, because a suite deletes the sources it deploys."""
        while not stop.is_set():
            self.sample()
            stop.wait(SAMPLE_SECONDS)
        self.sample()

    def report(self) -> int:
        """Print the verdict, and return 1 for a ConfigMap over the gate or a last read that failed.

        Call it once `watch` has returned.
        """
        if not self.peaks and not self.error:
            print(f"  [skip] {self.namespace} holds no ConfigMap")
            return 0
        over = {n: b for n, b in self.peaks.items() if b > GATE_KIB * 1024}
        for name, size in sorted(over.items()):
            print(
                f"  [FAIL] ConfigMap {name} holds {size / 1024:.0f} KiB, over {GATE_KIB}. "
                f"Kubernetes refuses it past {CAP_KIB}, and the app then keeps its old config"
            )
        if self.error:
            print(f"  [FAIL] cannot read {self.namespace}'s ConfigMaps: {self.error}")
        elif not over:
            name, size = max(self.peaks.items(), key=lambda peak: peak[1])
            print(
                f"  [pass] the largest ConfigMap in {self.namespace} is {name}, "
                f"{size / 1024:.0f} KiB of the {CAP_KIB} Kubernetes takes"
            )
        return int(bool(over or self.error))


def cmd_config_size(args: argparse.Namespace) -> int:
    """Fail when a ConfigMap in the app namespace is over the gate."""
    sizes = Sizes(["kubectl", *kubectl_prefix(args)], args.namespace)
    sizes.sample()
    return sizes.report()


def add_config_size_subparser(sub: argparse._SubParsersAction) -> None:
    """Register `config-size` on dfe-ops."""
    parser = sub.add_parser(
        "config-size",
        help=f"fail when an app's ConfigMap holds more than {GATE_KIB} KiB",
        description="Reads every ConfigMap in the app namespace. The readiness gate "
        "runs it, and an acceptance run samples it throughout.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--kubeconfig",
        default=os.environ.get("KUBECONFIG"),
        help="kubeconfig for the target cluster (default: $KUBECONFIG / current context)",
    )
    parser.add_argument("--context", default=None, help="kubeconfig context")
    parser.add_argument("--namespace", required=True, help="the app namespace (DFE_NS)")
    parser.set_defaults(func=cmd_config_size)
