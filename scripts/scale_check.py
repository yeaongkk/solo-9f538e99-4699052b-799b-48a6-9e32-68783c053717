#!/usr/bin/env python3
"""Large-scale drill for the memory-bounded artifact accounting.

Creates a throw-away artifact root with *many* single-link files plus
cross-project hard links, then exercises the real ``Store`` (the same code the
Flask/gunicorn service uses) to verify:

  * refresh usage and the handover both keep the in-memory single-link detail
    window at the 1024 record cap while spilling overflow to a temp dir
    outside the artifact root;
  * spilled temp files are removed after accounting;
  * cross-project hard-linked inodes are exempted from the target delta;
  * hard links left in the source project keep being billed there;
  * billing correctness (bytes / inode counts) and wall-clock time / RSS.

Usage:

    python scripts/scale_check.py --files 20000
    python scripts/scale_check.py --files 100000 --file-size 4096 --root /tmp/scale-root

Stdlib only. The default root is a temporary directory under the system temp
directory and is removed on exit (pass ``--keep`` to retain it for inspection).
"""

from __future__ import annotations

import argparse
import os
import resource
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from storage import HandoverError, Store  # noqa: E402

MEM_LIMIT = 1024
LOGO_SIZE = 64 * 1024


def write_file(path: str, size: int, tag: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = f"scale:{tag}\n".encode()
    with open(path, "wb") as fh:
        left = size
        while left > 0:
            chunk = line[: min(left, len(line))]
            fh.write(chunk)
            left -= len(chunk)


def rss_mb() -> float:
    try:
        with open(f"/proc/{os.getpid()}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=20_000,
                        help="number of single-link files in the moved directory")
    parser.add_argument("--file-size", type=int, default=256,
                        help="logical size in bytes of each single-link file")
    parser.add_argument("--root", default=None, help="artifact root (default: temp dir)")
    parser.add_argument("--keep", action="store_true", help="keep the drill root")
    args = parser.parse_args()

    if args.files < MEM_LIMIT + 1:
        print(f"[scale] --files should exceed {MEM_LIMIT} to exercise spilling")

    owned_root = args.root is None
    root = os.path.abspath(args.root or tempfile.mkdtemp(prefix="artifact-scale-"))
    billing_dir = os.path.join(os.path.dirname(root), f"scale-billing-{os.path.basename(root)}")
    os.makedirs(os.path.join(root, "projects"), exist_ok=True)
    os.makedirs(os.path.join(root, "config"), exist_ok=True)
    import json

    with open(os.path.join(root, "config", "quotas.json"), "w", encoding="utf-8") as fh:
        json.dump({"src": 10 ** 12, "dst": 10 ** 12}, fh)

    src = os.path.join(root, "projects", "src")
    dst = os.path.join(root, "projects", "dst")
    bulk = os.path.join(src, "bulk")
    print(f"[scale] artifact root : {root}")
    print(f"[scale] billing tmp   : {billing_dir} (outside root: "
          f"{os.path.commonpath([root, billing_dir]) != root})")
    print(f"[scale] seeding {args.files} single-link files x {args.file_size} B ...")
    t0 = time.monotonic()
    for i in range(args.files):
        write_file(os.path.join(bulk, f"f{i:06d}.bin"), args.file_size, f"f{i}")
    # Shared logo inode inside the moved directory; one link in the target
    # already and one residual link that stays in the source project.
    write_file(os.path.join(bulk, "logo.bin"), LOGO_SIZE, "logo")
    os.makedirs(os.path.join(dst, "anchor"), exist_ok=True)
    os.link(os.path.join(bulk, "logo.bin"), os.path.join(dst, "anchor", "logo.bin"))
    os.makedirs(os.path.join(src, "keep"), exist_ok=True)
    os.link(os.path.join(bulk, "logo.bin"), os.path.join(src, "keep", "logo-link.bin"))
    seed_seconds = time.monotonic() - t0
    print(f"[scale] seed done in {seed_seconds:.1f}s, RSS={rss_mb():.1f} MiB")

    store = Store(root=root, billing_tmp_dir=billing_dir,
                  mem_detail_limit=MEM_LIMIT)

    t0 = time.monotonic()
    detail = store.project_detail("src")
    refresh_seconds = time.monotonic() - t0
    acc = detail["accounting"]
    print(f"[scale] refresh src in {refresh_seconds:.2f}s, RSS={rss_mb():.1f} MiB")
    print(f"[scale]   usage={detail['usage_bytes']} "
          f"unique_inodes={detail['unique_inodes']} entries={detail['file_entries']}")
    print(f"[scale]   refresh peak mem details={acc['single_link_detail_peak']} "
          f"(limit {acc['mem_detail_limit']}), "
          f"temp peak={acc['billing_temp_peak_bytes']} B, walks={acc['accounting_walks']}")

    t0 = time.monotonic()
    result = store.handover("src", "dst", "bulk")
    handover_seconds = time.monotonic() - t0
    print(f"[scale] handover in {handover_seconds:.2f}s, RSS={rss_mb():.1f} MiB")
    print(f"[scale]   receipt peak mem details={result['single_link_detail_peak']}, "
          f"temp peak={result['billing_temp_peak_bytes']} B")
    print(f"[scale]   delta={result['delta_bytes']} shared={result['shared_bytes']} "
          f"({result['shared_inodes']} inodes), "
          f"source residual={result['source_residual_bytes']} B "
          f"({result['source_residual_inodes']} inodes)")
    print(f"[scale]   after src={result['after']['src']['usage_bytes']} "
          f"dst={result['after']['dst']['usage_bytes']}")

    failures: list[str] = []

    def expect(label: str, ok: bool, got) -> None:
        print(f"[scale] {'PASS' if ok else 'FAIL'}  {label} (got {got})")
        if not ok:
            failures.append(label)

    expected_single_bytes = args.files * args.file_size
    expect("refresh usage = N*size + logo",
           detail["usage_bytes"] == expected_single_bytes + LOGO_SIZE,
           detail["usage_bytes"])
    expect("refresh mem peak capped at 1024",
           acc["single_link_detail_peak"] == MEM_LIMIT,
           acc["single_link_detail_peak"])
    expect("refresh spilled (temp peak > 0)", acc["billing_temp_peak_bytes"] > 0,
           acc["billing_temp_peak_bytes"])
    expect("handover mem peak capped at 1024",
           result["single_link_detail_peak"] == MEM_LIMIT,
           result["single_link_detail_peak"])
    expect("handover temp peak > 0", result["billing_temp_peak_bytes"] > 0,
           result["billing_temp_peak_bytes"])
    expect("delta excludes shared logo = N*size",
           result["delta_bytes"] == expected_single_bytes, result["delta_bytes"])
    expect("shared bytes = logo", result["shared_bytes"] == LOGO_SIZE,
           result["shared_bytes"])
    expect("source residual keeps logo billed",
           result["source_residual_bytes"] == LOGO_SIZE
           and result["after"]["src"]["usage_bytes"] == LOGO_SIZE,
           (result["source_residual_bytes"], result["after"]["src"]))
    expect("target after = N*size + logo",
           result["after"]["dst"]["usage_bytes"] == expected_single_bytes + LOGO_SIZE,
           result["after"]["dst"]["usage_bytes"])
    leftovers = [n for n in os.listdir(billing_dir) if n.startswith("billing-")] if os.path.isdir(billing_dir) else []
    expect("no spill files left after drill", leftovers == [], leftovers[:3])
    expect("directory physically moved",
           os.path.isdir(os.path.join(dst, "bulk"))
           and not os.path.isdir(os.path.join(src, "bulk")), True)
    expect("cross-project links intact (nlink=3)",
           os.stat(os.path.join(dst, "bulk", "logo.bin")).st_nlink == 3
           and os.stat(os.path.join(dst, "anchor", "logo.bin")).st_ino
           == os.stat(os.path.join(src, "keep", "logo-link.bin")).st_ino, True)

    if not args.keep and owned_root:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(billing_dir, ignore_errors=True)
        print("[scale] temporary drill root removed")
    elif args.keep:
        print(f"[scale] drill root retained at {root}")

    print(f"[scale] 结果: {len(failures)} 项失败；"
          f"refresh {refresh_seconds:.2f}s / handover {handover_seconds:.2f}s / "
          f"peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.1f} MiB")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
