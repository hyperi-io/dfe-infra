#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         check_signing_keys.py
#  Purpose:      Fail while there is still time to act on a signing key that
#                will otherwise break a build on its date.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Watch the signing keys the toolbox pins.

    python3 scripts/check_signing_keys.py            # vendored keys, offline
    python3 scripts/check_signing_keys.py --online   # plus pkgs.k8s.io and the AWS docs

The toolbox image and instance verify kubectl, the AWS CLI and the Session
Manager plugin against keys pinned by fingerprint. A key that expires, or rotates
to a new fingerprint, fails the image build or the instance boot closed on the
day. This fails WARN_DAYS before that day.

Offline: every vendored key under docker/dfe-toolbox and terraform/modules/toolbox
must be valid for more than WARN_DAYS. Online: pkgs.k8s.io's deb key must be the
one vendored as base/kubernetes.asc with no later expiry, the rpm key the
instance fetches at boot must carry main.tf's pinned fingerprint and be valid for
more than WARN_DAYS, and the AWS CLI key on the install docs page must be the one
vendored.

A finding in HELD prints as HELD and does not fail until its date.

Needs gpg. --online also needs network.
"""

import argparse
import datetime
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLBOX = REPO_ROOT / "docker" / "dfe-toolbox"
TOOLBOX_MODULE = REPO_ROOT / "terraform" / "modules" / "toolbox"
VENDORED_ROOTS = (TOOLBOX, TOOLBOX_MODULE)
KUBERNETES_KEY = TOOLBOX / "base" / "kubernetes.asc"
INSTANCE_MAIN_TF = TOOLBOX_MODULE / "aws" / "main.tf"
WARN_DAYS = 60
AWS_DOCS = (
    "https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html"
)
# A finding already in hand: text it contains, the day it fails again, and why.
type Held = tuple[tuple[str, datetime.date, str], ...]
HELD: Held = ()
PGP_BLOCK = re.compile(
    r"-----BEGIN PGP PUBLIC KEY BLOCK-----.*?-----END PGP PUBLIC KEY BLOCK-----", re.S
)
TAG = re.compile(r"<[^>]+>")


def show_keys(armoured: str) -> list[dict]:
    """Each primary key in an armoured block: fingerprint and expiry (None when it never expires)."""
    out = subprocess.run(
        ["gpg", "--show-keys", "--with-colons", "--batch"],
        input=armoured,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    keys: list[dict] = []
    want_fpr = False
    for line in out.splitlines():
        cols = line.split(":")
        if cols[0] == "pub":
            expires = int(cols[6]) if cols[6] else None
            keys.append({"expires": expires, "fingerprint": ""})
            want_fpr = True
        elif cols[0] == "fpr" and want_fpr:
            keys[-1]["fingerprint"] = cols[9]
            want_fpr = False
    return keys


def days_left(expires: int | None, now: datetime.datetime) -> float:
    if expires is None:
        return float("inf")
    return (
        datetime.datetime.fromtimestamp(expires, datetime.UTC) - now
    ).total_seconds() / 86400


def expiry_findings(label: str, keys: list[dict], now: datetime.datetime) -> list[str]:
    return [
        f"{label}: key {k['fingerprint']} {'has expired' if days_left(k['expires'], now) < 0 else 'expires'} "
        f"{datetime.datetime.fromtimestamp(k['expires'], datetime.UTC):%Y-%m-%d}, inside {WARN_DAYS} days"
        for k in keys
        if days_left(k["expires"], now) < WARN_DAYS
    ]


def vendored_findings(now: datetime.datetime) -> list[str]:
    """Return expiry findings for every key vendored for the toolbox image or instance."""
    findings: list[str] = []
    for root in VENDORED_ROOTS:
        for asc in sorted(root.rglob("*.asc")):
            findings += expiry_findings(
                str(asc.relative_to(REPO_ROOT)),
                show_keys(asc.read_text(encoding="utf-8")),
                now,
            )
    return findings


def vendored_keys(path: Path) -> dict[str, dict]:
    """Return the primary keys in a vendored key file, by fingerprint."""
    return {k["fingerprint"]: k for k in show_keys(path.read_text(encoding="utf-8"))}


def refresh_findings(
    source: str, published: list[dict], vendored: dict[str, dict], file: str
) -> list[str]:
    """Flag a published key the vendored file lacks, or holds at an earlier expiry.

    Args:
        source: Where the published keys came from, as the finding names it.
        published: The keys the source publishes, as show_keys returns them.
        vendored: The vendored file's keys, by fingerprint.
        file: The vendored file, as the finding names it.

    Returns:
        One finding per published key that is missing or carries a later expiry.
    """
    findings = []
    for key in published:
        known = vendored.get(key["fingerprint"])
        if known is None:
            findings.append(
                f"{source} publishes key {key['fingerprint']}, which {file} does not hold"
            )
        elif _expiry(key) > _expiry(known):
            findings.append(
                f"{source} publishes a later expiry for {key['fingerprint']}: merge it into {file}"
            )
    return findings


def _expiry(key: dict) -> float:
    return float("inf") if key["expires"] is None else key["expires"]


def served_findings(
    source: str,
    served: list[dict],
    pinned: str,
    pin_site: str,
    now: datetime.datetime,
) -> list[str]:
    """Flag a key fetched at install time that lacks the pin or expires inside WARN_DAYS.

    Args:
        source: Where the served keys came from, as the finding names it.
        served: The keys the source serves, as show_keys returns them.
        pinned: The primary fingerprint the installer accepts.
        pin_site: The file that holds the pin, as the finding names it.
        now: The time the expiry window is measured from.

    Returns:
        A rotation finding when no served key carries the pin, else expiry findings.
    """
    ours = [k for k in served if k["fingerprint"] == pinned]
    if not ours:
        names = ", ".join(k["fingerprint"] for k in served) or "none"
        return [
            f"{source}: serves {names}, not the pinned {pinned}. Move the pin in {pin_site}"
        ]
    return expiry_findings(source, ours, now)


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def pinned_kubernetes() -> tuple[str, str]:
    """The Dockerfile's kubectl minor (v1.35) and the fingerprint it pins pkgs.k8s.io's key to."""
    text = (TOOLBOX / "base" / "Dockerfile").read_text(encoding="utf-8")
    version = re.search(r'^ARG KUBECTL_VERSION="(v\d+\.\d+)\.\d+"', text, re.M)
    pin = re.search(r"kubernetes\.gpg\s*\\\s*\n\s*([0-9A-F]{40})", text)
    if not version or not pin:
        raise SystemExit(
            "base/Dockerfile no longer names KUBECTL_VERSION and the kubernetes.gpg fingerprint"
        )
    return version.group(1), pin.group(1)


def pinned_instance_kubernetes() -> str:
    """Return the fingerprint main.tf pins pkgs.k8s.io's rpm key to."""
    text = INSTANCE_MAIN_TF.read_text(encoding="utf-8")
    pin = re.search(r'^\s*kubernetes\s*=\s*"([0-9A-F]{40})"', text, re.M)
    if not pin:
        raise SystemExit("toolbox/aws/main.tf no longer names signing_keys.kubernetes")
    return pin.group(1)


def kubernetes_findings(now: datetime.datetime) -> list[str]:
    """Check the image's vendored deb key and the instance's boot-time rpm key against pkgs.k8s.io.

    The instance installs the same kubectl minor as the image (toolbox.kubectl).
    """
    minor, _ = pinned_kubernetes()
    repo = f"https://pkgs.k8s.io/core:/stable:/{minor}"
    deb = show_keys(fetch(f"{repo}/deb/Release.key"))
    rpm = show_keys(fetch(f"{repo}/rpm/repodata/repomd.xml.key"))
    return refresh_findings(
        f"pkgs.k8s.io {minor} deb",
        deb,
        vendored_keys(KUBERNETES_KEY),
        "base/kubernetes.asc",
    ) + served_findings(
        f"pkgs.k8s.io {minor} rpm",
        rpm,
        pinned_instance_kubernetes(),
        "toolbox/aws/main.tf",
        now,
    )


def aws_findings(now: datetime.datetime) -> list[str]:
    """Check aws-cli.asc against the keys the AWS CLI install docs publish."""
    published = [
        k
        for block in PGP_BLOCK.findall(fetch(AWS_DOCS))
        for k in show_keys(_unescape(block))
    ]
    return refresh_findings(
        "AWS docs",
        published,
        vendored_keys(TOOLBOX / "aws" / "aws-cli.asc"),
        "aws-cli.asc",
    )


def _unescape(block: str) -> str:
    import html

    return html.unescape(TAG.sub("", block)).strip() + "\n"


def held(finding: str, today: datetime.date, table: Held = HELD) -> str | None:
    """Return why a finding does not fail yet, or None once its held date has passed."""
    for text, until, reason in table:
        if text in finding and today <= until:
            return f"until {until}: {reason}"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--online",
        action="store_true",
        help="also check pkgs.k8s.io and the AWS docs",
    )
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)
    findings = vendored_findings(now)
    if args.online:
        findings += kubernetes_findings(now) + aws_findings(now)
    failing = 0
    for finding in findings:
        reason = held(finding, now.date())
        if reason:
            print(f"HELD {finding} ({reason})")
        else:
            print(f"FAIL {finding}")
            failing += 1
    if not findings:
        print("ok: signing keys valid past the warning window")
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
