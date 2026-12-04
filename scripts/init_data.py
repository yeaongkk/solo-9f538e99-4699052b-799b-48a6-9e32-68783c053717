"""Idempotently seed three sample projects on one data volume.

Layout created under ``$ARTIFACT_ROOT`` (default ``/data``)::

    projects/
      project-a/  blueprints/   shared-assets/
      project-b/  builds/      shared-assets/
      project-c/  releases/
    config/quotas.json

Some files are hard links to the *same inode* across projects, so the same
logical bytes can be billed to several projects without consuming extra disk.
Re-running the script never overwrites existing data.
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.environ.get("ARTIFACT_ROOT", "/data")

# Project quotas in bytes (MiB). project-c is intentionally tight so that the
# demo can show a quota rejection that leaves the source directory in place.
QUOTAS = {
    "project-a": 8 * 1024 * 1024,
    "project-b": 6 * 1024 * 1024,
    "project-c": 3 * 1024 * 1024,
}


def write_file(path: str, size: int, marker: str) -> None:
    if os.path.lexists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Deterministic, sparse-free content so logical bytes equal disk bytes.
    line = f"seed:{marker}\n".encode()
    with open(path, "wb") as fh:
        remaining = size
        while remaining > 0:
            chunk = line[: min(remaining, len(line))]
            fh.write(chunk)
            remaining -= len(chunk)


def hardlink(src: str, dst: str) -> None:
    if os.path.lexists(dst):
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.link(src, dst)


def seed(root: str) -> dict:
    projects = os.path.join(root, "projects")
    os.makedirs(projects, exist_ok=True)
    os.makedirs(os.path.join(root, "config"), exist_ok=True)

    # --- project-a -----------------------------------------------------------
    a_blue = os.path.join(projects, "project-a", "blueprints")
    a_assets = os.path.join(projects, "project-a", "shared-assets")
    write_file(os.path.join(a_blue, "design.dwg"), 400_000, "a-design")
    write_file(os.path.join(a_blue, "spec.md"), 12_000, "a-spec")
    write_file(os.path.join(a_assets, "logo.bin"), 200_000, "logo")
    write_file(os.path.join(a_assets, "font.ttf"), 500_000, "font")
    # Two links inside one project to the same inode: counted once.
    hardlink(
        os.path.join(a_assets, "logo.bin"),
        os.path.join(a_blue, "logo-copy.bin"),
    )

    # --- project-b -----------------------------------------------------------
    b_builds = os.path.join(projects, "project-b", "builds")
    b_assets = os.path.join(projects, "project-b", "shared-assets")
    write_file(os.path.join(b_builds, "app.tar"), 1_200_000, "b-app")
    write_file(os.path.join(b_builds, "test-report.txt"), 60_000, "b-report")
    # Cross-project hard links: same inodes as project-a's assets.
    hardlink(
        os.path.join(a_assets, "logo.bin"),
        os.path.join(b_assets, "logo.bin"),
    )
    hardlink(
        os.path.join(a_assets, "font.ttf"),
        os.path.join(b_assets, "font.ttf"),
    )

    # --- project-c -----------------------------------------------------------
    c_rel = os.path.join(projects, "project-c", "releases")
    write_file(os.path.join(c_rel, "release-notes.md"), 20_000, "c-notes")
    write_file(os.path.join(c_rel, "manifest.json"), 8_000, "c-manifest")
    # A third hard link to the logo inode, living in project-c's release.
    hardlink(
        os.path.join(a_assets, "logo.bin"),
        os.path.join(c_rel, "vendor-logo.bin"),
    )

    quota_path = os.path.join(root, "config", "quotas.json")
    if not os.path.lexists(quota_path):
        with open(quota_path, "w", encoding="utf-8") as fh:
            json.dump(QUOTAS, fh, ensure_ascii=False, indent=2)

    return {"root": root, "quotas": QUOTAS}


def main() -> int:
    info = seed(ROOT)
    print(f"[init_data] artifact root: {info['root']}")
    for name, quota in info["quotas"].items():
        print(f"[init_data]   {name}: quota {quota} bytes")
    print("[init_data] seed complete (existing data left untouched)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
