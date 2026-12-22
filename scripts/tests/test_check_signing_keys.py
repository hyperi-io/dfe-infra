#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_check_signing_keys.py
#  Purpose:      Prove the signing-key watch fails inside its window and passes outside it.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""scripts/check_signing_keys.py: the expiry window, the refresh and pin checks, and the vendored keys as they stand.

    python3 -m pytest scripts/tests/test_check_signing_keys.py

Needs `gpg` on PATH.
"""

import datetime
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_signing_keys as watch

NOW = datetime.datetime(2026, 10, 29, tzinfo=datetime.UTC)


def at(days: float) -> int:
    return int((NOW + datetime.timedelta(days=days)).timestamp())


@pytest.mark.parametrize(
    ("expires", "flagged"),
    [
        (at(-1), True),
        (at(10), True),
        (at(watch.WARN_DAYS - 1), True),
        (at(watch.WARN_DAYS + 1), False),
        (None, False),
    ],
)
def test_a_key_is_flagged_only_inside_the_window(
    expires: int | None, flagged: bool
) -> None:
    findings = watch.expiry_findings(
        "k", [{"expires": expires, "fingerprint": "AB" * 20}], NOW
    )
    assert bool(findings) is flagged


def test_an_expired_key_says_so() -> None:
    (finding,) = watch.expiry_findings(
        "k", [{"expires": at(-1), "fingerprint": "AB" * 20}], NOW
    )
    assert "has expired" in finding


def _short_lived_key() -> str:
    """Return an armoured ed25519 key that expires in 10 days."""
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "GNUPGHOME": home}
        home_dir = Path(home)
        home_dir.chmod(0o700)
        run = lambda *args: subprocess.run(  # noqa: E731
            [
                "gpg",
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        run("--quick-generate-key", "watch@example.invalid", "ed25519", "sign", "10d")
        return run("--armor", "--export", "watch@example.invalid").stdout


def test_gpg_expiry_round_trips_into_a_finding() -> None:
    (key,) = watch.show_keys(_short_lived_key())
    assert len(key["fingerprint"]) == 40
    assert watch.expiry_findings("k", [key], datetime.datetime.now(datetime.UTC))


def test_the_vendored_keys_are_valid_past_the_window() -> None:
    assert watch.vendored_findings(datetime.datetime.now(datetime.UTC)) == []


def test_a_short_lived_key_is_found_under_either_vendored_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = (tmp_path / "docker", tmp_path / "terraform" / "keys")
    armoured = _short_lived_key()
    for root in roots:
        root.mkdir(parents=True)
        (root / "short.asc").write_text(armoured, encoding="utf-8", newline="\n")
    monkeypatch.setattr(watch, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(watch, "VENDORED_ROOTS", roots)
    findings = watch.vendored_findings(datetime.datetime.now(datetime.UTC))
    assert [f.split(":")[0] for f in findings] == [
        "docker/short.asc",
        "terraform/keys/short.asc",
    ]


def test_every_key_the_instance_embeds_is_watched() -> None:
    main_tf = watch.INSTANCE_MAIN_TF.read_text(encoding="utf-8")
    embedded = re.findall(r'file\("\$\{path\.module\}/(keys/[^"]+\.asc)"\)', main_tf)
    assert embedded
    for name in embedded:
        path = watch.INSTANCE_MAIN_TF.parent / name
        assert any(path.is_relative_to(root) for root in watch.VENDORED_ROOTS), name


def test_the_dockerfile_still_names_the_kubernetes_pin() -> None:
    minor, fingerprint = watch.pinned_kubernetes()
    assert minor.startswith("v1.")
    assert len(fingerprint) == 40


def test_the_vendored_kubernetes_key_is_the_one_both_paths_pin() -> None:
    _, image_pin = watch.pinned_kubernetes()
    assert set(watch.vendored_keys(watch.KUBERNETES_KEY)) == {image_pin}
    assert watch.pinned_instance_kubernetes() == image_pin


def test_the_vendored_kubernetes_key_keeps_its_older_self_signature() -> None:
    # sqv checks a Release signature against the self-signature in force when it
    # was made, so a copy holding only the newest one rejects an older Release.
    _, pin = watch.pinned_kubernetes()
    packets = subprocess.run(
        ["gpg", "--batch", "--list-packets"],
        input=watch.KUBERNETES_KEY.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    self_sigs = re.findall(
        rf"^:signature packet: algo \d+, keyid {pin[-16:]}$", packets, re.M
    )
    assert len(self_sigs) >= 2


def key(fingerprint: str, expires: int | None) -> dict:
    return {"fingerprint": fingerprint, "expires": expires}


PIN = "DE15B14486CD377B9E876E1A234654DA9A296436"
OTHER = "AB" * 20


@pytest.mark.parametrize(
    ("published", "vendored", "expected"),
    [
        ([key(PIN, at(900))], [key(PIN, at(900))], []),
        ([key(PIN, at(10))], [key(PIN, at(900))], []),
        ([key(PIN, None)], [key(PIN, None)], []),
        ([key(PIN, at(900))], [key(PIN, None)], []),
        ([], [key(PIN, at(900))], []),
        ([key(PIN, at(901))], [key(PIN, at(900))], ["a later expiry"]),
        ([key(PIN, None)], [key(PIN, at(900))], ["a later expiry"]),
        ([key(OTHER, at(900))], [key(PIN, at(900))], ["does not hold"]),
        (
            [key(PIN, at(901)), key(OTHER, None)],
            [key(PIN, at(900))],
            ["a later expiry", "does not hold"],
        ),
    ],
    ids=[
        "same-expiry",
        "served-older",
        "both-never-expire",
        "vendored-never-expires",
        "nothing-published",
        "served-later",
        "served-never-expires",
        "served-other-key",
        "both-findings",
    ],
)
def test_a_published_key_newer_than_the_vendored_copy_is_flagged(
    published: list[dict], vendored: list[dict], expected: list[str]
) -> None:
    findings = watch.refresh_findings(
        "src", published, {k["fingerprint"]: k for k in vendored}, "v.asc"
    )
    assert len(findings) == len(expected)
    for finding, text in zip(findings, expected, strict=True):
        assert text in finding


@pytest.mark.parametrize(
    ("served", "expected"),
    [
        ([key(PIN, at(watch.WARN_DAYS + 1))], None),
        ([key(PIN, None)], None),
        ([key(OTHER, at(900)), key(PIN, at(900))], None),
        ([key(PIN, at(watch.WARN_DAYS - 1))], "expires"),
        ([key(PIN, at(-1))], "has expired"),
        ([key(OTHER, at(900))], f"serves {OTHER}, not the pinned {PIN}"),
        ([], f"serves none, not the pinned {PIN}"),
    ],
    ids=[
        "outside-window",
        "never-expires",
        "pin-among-others",
        "inside-window",
        "expired",
        "rotated",
        "nothing-served",
    ],
)
def test_a_served_key_must_carry_the_pin_and_outlive_the_window(
    served: list[dict], expected: str | None
) -> None:
    findings = watch.served_findings("src", served, PIN, "main.tf", NOW)
    if expected is None:
        assert findings == []
    else:
        (finding,) = findings
        assert expected in finding


KUBE = "pkgs.k8s.io v1.35 rpm: key DE15B14486CD377B9E876E1A234654DA9A296436 expires 2026-12-29, inside 60 days"
TABLE: watch.Held = (
    (
        "key DE15B14486CD377B9E876E1A234654DA9A296436 expires",
        datetime.date(2026, 12, 15),
        "upstream issue",
    ),
)


@pytest.mark.parametrize(
    ("finding", "today", "table", "is_held"),
    [
        (KUBE, datetime.date(2026, 11, 15), TABLE, True),
        (KUBE, datetime.date(2026, 12, 15), TABLE, True),
        (KUBE, datetime.date(2026, 12, 16), TABLE, False),
        (
            KUBE.replace("DE15B144", "AB15B144"),
            datetime.date(2026, 11, 15),
            TABLE,
            False,
        ),
        (
            f"pkgs.k8s.io v1.35 rpm: serves X, not the pinned {PIN}",
            datetime.date(2026, 11, 15),
            TABLE,
            False,
        ),
        (
            "tools/vendored.asc: key AB has expired",
            datetime.date(2026, 11, 15),
            TABLE,
            False,
        ),
        (KUBE, datetime.date(2026, 11, 15), watch.HELD, False),
    ],
    ids=[
        "key-held",
        "key-on-its-date",
        "key-past-date",
        "other-fingerprint",
        "rotated-key",
        "unrelated",
        "nothing-held-now",
    ],
)
def test_a_held_finding_fails_again_after_its_date(
    finding: str, today: datetime.date, table: watch.Held, is_held: bool
) -> None:
    assert (watch.held(finding, today, table) is not None) is is_held
