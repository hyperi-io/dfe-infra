#  Project:      dfe-infra
#  File:         acceptance/deploy_repo.py
#  Purpose:      Change a file in the deploy repo for the length of a run, and
#                put it back as it was.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""acceptance.deploy_repo -- the deploy repo's files, changed for a run and restored.

Each edit is a round trip, so the deployer's comments and key order survive it,
and a file of another shape is left as it is rather than overwritten.
"""

import io
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from argo_sync import last_line
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

COMMON = "infra/common.yaml"

type Run = Callable[..., tuple[int, str, str]]


class DeployRepoError(RuntimeError):
    """The deploy repo could not be read or written, or holds a file of another shape."""


def edited(
    path: str, original: str | None, change: Callable[[CommentedMap], None]
) -> str:
    """Return *original* with *change* applied to its document, an absent file being an empty one.

    Raises:
        DeployRepoError: The file is not a mapping.
    """
    yaml = YAML()
    yaml.indent(mapping=2, sequence=4, offset=2)
    doc = yaml.load(original) if original else None
    if doc is None:
        doc = CommentedMap()
    if not isinstance(doc, dict):
        raise DeployRepoError(
            f"the deploy repo's {path} is not a mapping, so it is left as it is"
        )
    change(doc)
    buffer = io.StringIO()
    yaml.dump(doc, buffer)
    return buffer.getvalue()


def under(path: str, doc: CommentedMap, *keys: str) -> CommentedMap:
    """Return the mapping at *keys*, made where the file has none.

    Raises:
        DeployRepoError: A key on the way holds something other than a mapping.
    """
    for key in keys:
        if doc.get(key) is None:
            doc[key] = CommentedMap()
        if not isinstance(doc[key], dict):
            raise DeployRepoError(
                f"{path} sets {key} to a {type(doc[key]).__name__}, not a mapping, so it is left as it is"
            )
        doc = doc[key]
    return doc


def listed(path: str, node: CommentedMap, key: str) -> CommentedSeq:
    """Return the list at *key*, made where the file has none.

    Raises:
        DeployRepoError: The key holds something other than a list.
    """
    if node.get(key) is None:
        node[key] = CommentedSeq()
    if not isinstance(node[key], list):
        raise DeployRepoError(
            f"{path} sets {key} to a {type(node[key]).__name__}, not a list, so it is left as it is"
        )
    return node[key]


def admitting(
    original: str | None, cidrs: Sequence[str], doors: Sequence[str] = ()
) -> tuple[str, list[str]]:
    """Return infra/common.yaml admitting *cidrs* too and the allow list it now has.

    Args:
        original: The file as the deploy repo holds it, None when it holds none.
        cidrs: The networks to admit beside those listed.
        doors: The doors to open in place of those named, and the file's own when empty.

    Raises:
        DeployRepoError: The file, or a key on the path to the list, is another shape.
    """
    allow: list[str] = []

    def change(doc: CommentedMap) -> None:
        ingest = under(COMMON, doc, "exposure", "groups", "ingest")
        entries = listed(COMMON, ingest, "allow")
        have = {str(entry) for entry in entries}
        entries.extend(cidr for cidr in dict.fromkeys(cidrs) if cidr not in have)
        allow.extend(str(entry) for entry in entries)
        if doors:
            ingest["enabled"] = True
            ingest["door"] = CommentedSeq(doors)

    return edited(COMMON, original, change), allow


def run_text(
    argv: list[str], env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run a command and return (exit code, stdout, stderr)."""
    done = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
    )
    return done.returncode, done.stdout, done.stderr


class DeployRepo:
    """The deploy repo behind `dfe-ops deploy-values`, remembering each file it changes."""

    def __init__(
        self,
        argv: Sequence[str],
        run: Run = run_text,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._argv = list(argv)
        self._run = run
        self._env = env
        self._found: dict[str, str | None] = {}
        self._changed: list[str] = []

    @staticmethod
    def _refusal(code: int, out: str, err: str) -> str:
        return last_line(err or out) or f"exit {code}"

    def original(self, path: str) -> str | None:
        """Return the file as the run found it, None when the repo held none.

        Raises:
            DeployRepoError: The repo did not answer.
        """
        if path not in self._found:
            code, out, err = self._run([*self._argv, "get", path], env=self._env)
            if code == 0:
                # deploy-values prints the file, which adds one newline of its own.
                self._found[path] = out.removesuffix("\n")
            elif last_line(err).startswith("absent: "):
                self._found[path] = None
            else:
                raise DeployRepoError(
                    f"could not read the deploy repo's {path}: {self._refusal(code, out, err)}"
                )
        return self._found[path]

    def _put(self, path: str, text: str, message: str) -> str:
        with tempfile.TemporaryDirectory(prefix="dfe-acceptance-") as scratch:
            file = Path(scratch) / "values.yaml"
            file.write_text(text, encoding="utf-8", newline="\n")
            argv = [*self._argv, "put", path, "--file", str(file), "-m", message]
            code, out, err = self._run(argv, env=self._env)
        return self._refusal(code, out, err) if code else ""

    def change(self, path: str, text: str, message: str) -> None:
        """Write *text* at *path*, keeping what was there for ``restore``.

        Raises:
            DeployRepoError: The repo refused the read or the write.
        """
        self.original(path)
        # Listed before the write, because one whose answer is lost may still have landed.
        if path not in self._changed:
            self._changed.append(path)
        refused = self._put(path, text, message)
        if refused:
            raise DeployRepoError(
                f"could not write the deploy repo's {path}: {refused}"
            )

    def restore(self) -> tuple[bool, list[str]]:
        """Put every changed file back, last changed first, and say how each went."""
        restored, said = True, []
        for path in reversed(self._changed):
            text = self._found[path]
            if text is None:
                argv = [*self._argv, "delete", path, "-m", f"acceptance: remove {path}"]
                code, out, err = self._run(argv, env=self._env)
                refused = self._refusal(code, out, err) if code else ""
            else:
                refused = self._put(path, text, f"acceptance: restore {path}")
            restored = restored and not refused
            said.append(
                f"could NOT restore the deploy repo's {path}: {refused}. What the run opened "
                "stays open until it is"
                if refused
                else f"restored the deploy repo's {path} as the run found it"
            )
        return restored, said
