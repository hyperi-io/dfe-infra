#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         docs-site/scripts/build_site.py
#  Purpose:      Build every version aggregate.py assembled and merge them into the
#                one static tree the docs Worker serves.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""build_site -- one Docusaurus build per version, merged for a single deploy.

    python3 docs-site/scripts/build_site.py               # every build in content/site.json
    python3 docs-site/scripts/build_site.py --only 2.2.1  # one build, the others left as built

For each build content/site.json lists: generate the engine's API pages from its
spec (`docusaurus gen-api-docs`), then `docusaurus build` with DFE_DOCS_BUILD naming
the build, into build/<its base path>, and finish its markdown side for agents
(agent_layer.py). Then write build/_headers, and build/_redirects so /, /latest/ and every
dropped stack's paths reach the newest release, copy that release's 404 page to the root, and count the files
against the Workers static-asset limits. Each build also gets structured data on its
pages and a noindex 404 page, and the merged tree gets robots.txt and a root sitemap
index (page_meta.py). A build with a member section whose root URL serves no page fails.

Needs the site's npm dependencies installed (npm ci) and aggregate.py run first.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import agent_layer
import page_meta

SITE_ROOT = Path(__file__).resolve().parents[1]
CONTENT = SITE_ROOT / "content"
BUILD = SITE_ROOT / "build"
# The Workers _headers file: other sites read quickstart.json from a browser.
HEADERS = "".join(
    f"{path}\n  Access-Control-Allow-Origin: *\n"
    for path in ("/quickstart.json", "/v/*/quickstart.json")
)
DOCUSAURUS = SITE_ROOT / "node_modules" / ".bin" / "docusaurus"
# Node's default heap runs out once the API pages are generated.
HEAP_MB = 8192
# Workers static assets on the Paid plan: files per deployed version, and bytes per file.
# The Free plan takes 20,000 files.
FILE_LIMIT = 100_000
FILE_SIZE_LIMIT = 25 * 1024 * 1024
# Build output directories that hold assets, not pages, so they get no unversioned alias.
STATIC_DIRS = frozenset({"assets", "img"})


def docusaurus_env(build: str) -> dict[str, str]:
    """Return the environment that builds *build* with room for its API pages."""
    options = f"{os.environ.get('NODE_OPTIONS', '')} --max-old-space-size={HEAP_MB}"
    return {**os.environ, "DFE_DOCS_BUILD": build, "NODE_OPTIONS": options.strip()}


def docusaurus(*args: str, build: str) -> None:
    """Run one Docusaurus command for one build, streaming its output.

    Args:
        *args: The command and its arguments.
        build: The build's name, passed as DFE_DOCS_BUILD.

    Raises:
        SystemExit: The command failed.
    """
    env = docusaurus_env(build)
    done = subprocess.run([str(DOCUSAURUS), *args], cwd=SITE_ROOT, env=env, check=False)
    if done.returncode != 0:
        raise SystemExit(f"error: docusaurus {' '.join(args)} failed for {build}")


def build_one(entry: dict) -> Path:
    """Generate the API pages and build one version into its base path.

    Args:
        entry: The build's site.json entry.

    Returns:
        The build's output directory.
    """
    if entry.get("openapi"):
        docusaurus("gen-api-docs", "all", build=entry["name"])
    out = BUILD / entry["base_url"].strip("/")
    docusaurus("build", "--out-dir", str(out), build=entry["name"])
    return out


def redirects(
    newest: str, dropped: list[str] | None = None, sections: list[str] | None = None
) -> str:
    """The Workers _redirects file: the site root, /v/ and /latest/ go to the newest release.

    Each top-level section also answers unversioned (/quickstart/docker/), so other
    sites can link to the current release without naming it. A dropped stack's pages go
    permanently to the same path under the newest release, where the version menu's own
    switch would have sent the reader.

    Args:
        newest: The newest listed build.
        dropped: Stacks publish.yaml drops.
        sections: The newest build's top-level page directories.

    Returns:
        The file's text.
    """
    target = f"/v/{newest}/"
    lines = [
        f"{source} {target} 302" for source in ("/", "/v", "/v/", "/latest", "/latest/")
    ]
    lines.append(f"/latest/* {target}:splat 302")
    for section in sections or []:
        lines += [
            f"/{section} {target}{section}/ 302",
            f"/{section}/* {target}{section}/:splat 302",
        ]
    for stack in dropped or []:
        old = f"/v/{stack}"
        lines += [
            f"{old} {target} 301",
            f"{old}/ {target} 301",
            f"{old}/* {target}:splat 301",
        ]
    return "".join(f"{line}\n" for line in lines)


def missing_roots(entry: dict, out: Path) -> list[str]:
    """The member sections in one build whose own URL serves no page.

    Args:
        entry: The build's site.json entry.
        out: The build's output directory.

    Returns:
        Each section path, such as ``dfe-engine``, with no index.html at its root.
    """
    return [
        member["path"]
        for member in entry.get("members", [])
        if not (out / member["path"] / "index.html").is_file()
    ]


def count(tree: Path) -> tuple[int, int, int]:
    """Count the pages, the files and the largest file's bytes under `tree`.

    Args:
        tree: A build output directory.

    Returns:
        (HTML pages, files, the largest file's size in bytes).
    """
    files = [path for path in tree.rglob("*") if path.is_file()]
    pages = sum(1 for path in files if path.suffix == ".html")
    largest = max((path.stat().st_size for path in files), default=0)
    return pages, len(files), largest


def main(argv: list[str] | None = None) -> int:
    """Build, merge and count.

    Args:
        argv: The command-line arguments, less the program name.

    Returns:
        The exit status: 1 when the merged tree passes a Workers limit.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--only", help="build this one version and keep the others as built"
    )
    parser.add_argument(
        "--file-limit",
        type=int,
        default=FILE_LIMIT,
        help=f"files allowed per deployed Worker version (default {FILE_LIMIT})",
    )
    args = parser.parse_args(argv)

    site_file = CONTENT / "site.json"
    if not site_file.is_file():
        raise SystemExit(
            f"error: {site_file} is missing: run scripts/aggregate.py first"
        )
    site = json.loads(site_file.read_text(encoding="utf-8"))
    entries = [
        entry for entry in site["builds"] if not args.only or entry["name"] == args.only
    ]
    if not entries:
        raise SystemExit(f"error: content/site.json lists no build named {args.only}")
    if not DOCUSAURUS.is_file():
        raise SystemExit(
            f"error: {DOCUSAURUS} is missing: run npm ci in docs-site first"
        )
    if not args.only and BUILD.exists():
        shutil.rmtree(BUILD)

    for entry in entries:
        out = build_one(entry)
        if missing := missing_roots(entry, out):
            raise SystemExit(f"error: {entry['name']}: no page at {', '.join(missing)}")
        copies = agent_layer.finish(entry, site, build_dir=BUILD)
        print(f"{entry['name']}: {copies} markdown copies linked for agents")
        described = page_meta.add_structured_data(entry, site, build_dir=BUILD)
        print(f"{entry['name']}: structured data on {described} pages")
        page_meta.mark_not_found(out / "404.html")
        pages, files, largest = count(out)
        print(f"{entry['name']}: {pages} pages, {files} files, largest {largest} bytes")

    if site["newest"]:
        newest_404 = BUILD / "v" / site["newest"] / "404.html"
        if newest_404.is_file():
            shutil.copyfile(newest_404, BUILD / "404.html")
        newest_quickstart = BUILD / "v" / site["newest"] / "quickstart.json"
        if newest_quickstart.is_file():
            shutil.copyfile(newest_quickstart, BUILD / "quickstart.json")
        newest_tree = BUILD / "v" / site["newest"]
        sections = sorted(
            path.name
            for path in newest_tree.iterdir()
            if path.is_dir() and path.name not in STATIC_DIRS
        )
        text = redirects(site["newest"], site.get("dropped", []), sections)
        (BUILD / "_redirects").write_text(text, encoding="utf-8", newline="\n")
        (BUILD / "_headers").write_text(HEADERS, encoding="utf-8", newline="\n")
    page_meta.write_root_files(site, BUILD)

    pages, files, largest = count(BUILD)
    print(f"build/: {pages} pages, {files} files, largest {largest} bytes")
    print(
        f"Workers limits: {args.file_limit} files per version, {FILE_SIZE_LIMIT} bytes per file"
    )
    if files > args.file_limit or largest > FILE_SIZE_LIMIT:
        print("error: build/ passes a Workers static-asset limit", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
