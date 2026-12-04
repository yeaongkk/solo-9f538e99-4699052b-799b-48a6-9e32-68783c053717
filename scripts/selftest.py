"""Self-test suite for the shared artifact volume.

Run inside the container (or locally with the app on PYTHONPATH)::

    python scripts/selftest.py

The suite uses its own throw-away artifact root, so it never touches the
seeded demo data. It verifies:

  1. per-project inode de-duplication (one inode billed once per project)
  2. cross-project hard links bill independently but consume no extra inode
  3. a successful handover is a same-volume rename that preserves hard links
  4. quota rejection leaves the source directory exactly where it was
  5. name-conflict rejection leaves the source directory exactly where it was
  6. shared inodes are not double-billed on handover (shared-bytes delta)
  7. concurrency: a small handover completes while a large accounting walk is
     still running, and both projects end in a consistent state
  8. concurrency: two handovers racing for the same source directory, one
     wins and the other fails cleanly
  9. unsafe path components are rejected
 10. commit-time revalidation when the source tree changes mid-walk
 11. many single-link files: in-memory detail window capped at 1024, spill
     files live outside the artifact root and are cleaned after accounting
 12. handover receipt carries the peak in-memory detail count and peak spill
     bytes; cross-project shared inodes are exempted; links remaining in the
     source project keep being billed
 13. billing-temp-space abort (logical cap and mid-spill failure) leaves the
     source directory untouched and removes every temp file
 14. post-rename verification mismatch / temp failure triggers rollback so the
     directory returns to the source project
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import storage as storage_mod  # noqa: E402
from storage import HandoverError, Store, account_tree  # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label} {detail}")


def write(path: str, size: int, tag: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = f"t:{tag}\n".encode()
    with open(path, "wb") as fh:
        left = size
        while left:
            chunk = line[: min(left, len(line))]
            fh.write(chunk)
            left -= len(chunk)


def link(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.link(src, dst)


def new_store(root: str, quotas: dict | None = None, **kwargs) -> Store:
    os.makedirs(os.path.join(root, "projects"), exist_ok=True)
    cfg = os.path.join(root, "config")
    os.makedirs(cfg, exist_ok=True)
    import json

    with open(os.path.join(cfg, "quotas.json"), "w", encoding="utf-8") as fh:
        json.dump(quotas or {}, fh)
    return Store(root=root, **kwargs)


def billing_dir_for(root: str) -> str:
    """A spill directory sibling of the artifact root (therefore outside it)."""
    return os.path.join(os.path.dirname(root), f"billing-{os.path.basename(root)}")


def billing_leftovers(billing_dir: str) -> list[str]:
    if not os.path.isdir(billing_dir):
        return []
    return [n for n in os.listdir(billing_dir) if n.startswith("billing-")]


# --------------------------------------------------------------------- tests
def test_inode_dedup(root: str) -> None:
    print("\n[1] 项目内 inode 去重计费")
    store = new_store(root)
    p = os.path.join(root, "projects", "p1")
    write(os.path.join(p, "d", "a.bin"), 5_000, "a")
    write(os.path.join(p, "d", "b.bin"), 7_000, "b")
    link(os.path.join(p, "d", "a.bin"), os.path.join(p, "d", "a-link.bin"))
    write(os.path.join(p, "e", "c.bin"), 3_000, "c")
    link(os.path.join(p, "d", "b.bin"), os.path.join(p, "e", "b-link.bin"))

    detail = store.project_detail("p1")
    # inodes: a(5000), b(7000), c(3000) -> 15000 from 5 file entries
    check("项目用量按唯一 inode 计 = 15000", detail["usage_bytes"] == 15_000,
          f"got {detail['usage_bytes']}")
    check("唯一 inode 数 = 3", detail["unique_inodes"] == 3,
          f"got {detail['unique_inodes']}")
    check("文件条目仍为 5（硬链接各算一个条目）", detail["file_entries"] == 5,
          f"got {detail['file_entries']}")
    d = next(x for x in detail["directories"] if x["name"] == "d")
    check("子目录 d 同样去重 = 12000", d["usage_bytes"] == 12_000,
          f"got {d['usage_bytes']}")


def test_cross_project_links(root: str) -> None:
    print("\n[2] 跨项目硬链接：各项目独立计费")
    store = new_store(root)
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    write(os.path.join(pa, "data", "shared.bin"), 100_000, "s")
    write(os.path.join(pa, "data", "own.bin"), 40_000, "o")
    link(
        os.path.join(pa, "data", "shared.bin"),
        os.path.join(pb, "inbox", "shared.bin"),
    )
    a = store.project_detail("alpha")
    b = store.project_detail("beta")
    check("alpha 计费 140000", a["usage_bytes"] == 140_000, f"got {a['usage_bytes']}")
    check("beta 计费 100000", b["usage_bytes"] == 100_000, f"got {b['usage_bytes']}")
    ino_a = os.stat(os.path.join(pa, "data", "shared.bin")).st_ino
    ino_b = os.stat(os.path.join(pb, "inbox", "shared.bin")).st_ino
    check("两文件确为同一 inode", ino_a == ino_b, f"{ino_a} != {ino_b}")
    check("磁盘链接计数 = 2",
          os.stat(os.path.join(pb, "inbox", "shared.bin")).st_nlink == 2)


def test_successful_handover_preserves_links(root: str) -> None:
    print("\n[3] 成功移交：同卷 rename，硬链接保留")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9})
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    write(os.path.join(pa, "ship", "f1.bin"), 9_000, "f1")
    write(os.path.join(pa, "keep", "f2.bin"), 2_000, "f2")
    link(os.path.join(pa, "ship", "f1.bin"),
         os.path.join(pa, "keep", "f1-link.bin"))
    # External hard link into the moving directory must survive the rename.
    write(os.path.join(pb, "other", "anchor.bin"), 5_000, "anchor")
    link(os.path.join(pb, "other", "anchor.bin"),
         os.path.join(pa, "ship", "anchor-link.bin"))

    before_dev = os.stat(os.path.join(pa, "ship", "f1.bin")).st_dev
    before_ino = os.stat(os.path.join(pa, "ship", "f1.bin")).st_ino
    result = store.handover("alpha", "beta", "ship")

    check("接口返回成功", result["status"] == "ok")
    check("来源目录已消失", not os.path.exists(os.path.join(pa, "ship")))
    check("目标目录已存在", os.path.isdir(os.path.join(pb, "ship")))
    st = os.stat(os.path.join(pb, "ship", "f1.bin"))
    check("移动后 inode 不变（硬链接保留）", st.st_ino == before_ino)
    check("移动后仍在同一设备/卷", st.st_dev == before_dev)
    check("指向同 inode 的跨项目链接仍有效",
          os.path.exists(os.path.join(pa, "keep", "f1-link.bin"))
          and os.stat(os.path.join(pa, "keep", "f1-link.bin")).st_ino == before_ino)
    check("anchor 链接计数仍为 2",
          os.stat(os.path.join(pb, "ship", "anchor-link.bin")).st_nlink == 2)
    detail = store.project_detail("alpha")
    check("alpha 移走后用量 = 11000（f2 + f1 仍经 keep 链接计费一次）",
          detail["usage_bytes"] == 11_000, f"got {detail['usage_bytes']}")


def test_quota_rejection_keeps_source(root: str) -> None:
    print("\n[4] 超额拒绝：原目录留在来源项目")
    store = new_store(root, quotas={"small": 100_000, "big": 10 ** 9})
    ps = os.path.join(root, "projects", "small")
    pb = os.path.join(root, "projects", "big")
    write(os.path.join(pb, "bulk", "x.bin"), 80_000, "x")
    write(os.path.join(pb, "bulk", "y.bin"), 40_000, "y")
    # Target keeps unrelated content in a differently named directory so that
    # the rejection is purely the quota, not a name conflict.
    write(os.path.join(ps, "existing", "old.bin"), 10_000, "e")
    src_before = account_tree(os.path.join(pb, "bulk"))
    try:
        store.handover("big", "small", "bulk")
        check("应抛出 quota_exceeded", False)
    except HandoverError as exc:
        check("错误码 = quota_exceeded", exc.code == "quota_exceeded", exc.code)
        check("携带核算明细",
              exc.details.get("projected_usage_bytes") == 130_000
              and exc.details.get("quota_bytes") == 100_000
              and exc.details.get("current_usage_bytes") == 10_000
              and exc.details.get("delta_bytes") == 120_000,
              str(exc.details))
    check("来源 bulk 原样保留", os.path.isdir(os.path.join(pb, "bulk")))
    check("来源项目用量未变化",
          account_tree(os.path.join(pb, "bulk")).usage_bytes == src_before.usage_bytes)
    check("目标项目未新增 bulk 目录",
          not os.path.exists(os.path.join(ps, "bulk")))
    check("目标原有内容完好",
          os.path.exists(os.path.join(ps, "existing", "old.bin")))
    check("失败事件已记录",
          any(e["status"] == "failed" and e["code"] == "quota_exceeded"
              for e in store.events()))


def test_name_conflict_keeps_source(root: str) -> None:
    print("\n[5] 重名拒绝：原目录留在来源项目")
    store = new_store(root, quotas={"a": 10 ** 9, "b": 10 ** 9})
    pa = os.path.join(root, "projects", "a")
    pb = os.path.join(root, "projects", "b")
    write(os.path.join(pa, "dup", "src.bin"), 1_000, "s")
    write(os.path.join(pb, "dup", "dst.bin"), 2_000, "d")
    try:
        store.handover("a", "b", "dup")
        check("应抛出 name_conflict", False)
    except HandoverError as exc:
        check("错误码 = name_conflict", exc.code == "name_conflict", exc.code)
    check("来源 dup 原样保留",
          os.path.isdir(os.path.join(pa, "dup"))
          and os.path.exists(os.path.join(pa, "dup", "src.bin")))
    check("目标 dup 内容未被改动",
          os.path.exists(os.path.join(pb, "dup", "dst.bin"))
          and not os.path.exists(os.path.join(pb, "dup", "src.bin")))


def test_shared_inode_delta(root: str) -> None:
    print("\n[6] 共享 inode 移交时不重复计费")
    store = new_store(root, quotas={"a": 10 ** 9, "b": 10 ** 9})
    pa = os.path.join(root, "projects", "a")
    pb = os.path.join(root, "projects", "b")
    # Target already owns shared.bin via its own hard link.
    write(os.path.join(pa, "pack", "shared.bin"), 30_000, "sh")
    write(os.path.join(pa, "pack", "new.bin"), 12_000, "new")
    link(os.path.join(pa, "pack", "shared.bin"),
         os.path.join(pb, "cache", "shared.bin"))
    result = store.handover("a", "b", "pack")
    check("共享 inode 数 = 1", result["shared_inodes"] == 1,
          str(result["shared_inodes"]))
    check("共享免计字节 = 30000", result["shared_bytes"] == 30_000,
          str(result["shared_bytes"]))
    # Target had 30000, only the 12000 of genuinely new inode is added.
    check("实际增量 = 12000", result["delta_bytes"] == 12_000,
          str(result["delta_bytes"]))
    check("目标移交流量 = 42000",
          store.project_detail("b")["usage_bytes"] == 42_000)
    check("事件记录与实际一致",
          store.events()[-1]["delta_bytes"] == 12_000)


def test_concurrent_large_and_small(root: str) -> None:
    print("\n[7] 并发：大目录核算期间，小目录可先移入同一目标")
    store = new_store(
        root,
        quotas={"src": 10 ** 9, "dst": 10 ** 9, "other": 10 ** 9},
    )
    src = os.path.join(root, "projects", "src")
    dst = os.path.join(root, "projects", "dst")
    other = os.path.join(root, "projects", "other")

    # Large directory: enough files that the walk is still inside the
    # accounting callback when the small handover runs.
    big = os.path.join(src, "big")
    os.makedirs(big, exist_ok=True)
    for i in range(600):
        write(os.path.join(big, f"f{i:04d}.bin"), 4_096, f"big{i}")
    write(os.path.join(other, "small", "s.bin"), 7_000, "small")
    # Give the otherwise-empty target project a real directory entry.
    os.makedirs(os.path.join(dst, "placeholder"), exist_ok=True)

    large_entered = threading.Event()
    release_large = threading.Event()
    errors: list[BaseException] = []

    def gate(path: str) -> None:
        if os.path.basename(path.rstrip(os.sep)) == "big":
            large_entered.set()
            release_large.wait(timeout=10)

    store.accounting_callback = gate

    def large_job() -> None:
        try:
            store.handover("src", "dst", "big")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=large_job)
    t.start()
    check("大目录核算已开始且尚未提交", large_entered.wait(timeout=5))

    start = time.monotonic()
    small_result = store.handover("other", "dst", "small")
    elapsed = time.monotonic() - start
    check("小目录在大目录核算期间直接完成（未被阻塞）",
          small_result["status"] == "ok" and elapsed < 5,
          f"elapsed={elapsed:.2f}s")
    check("小目录已先落入同一目标 dst",
          os.path.isdir(os.path.join(dst, "small")))

    release_large.set()
    t.join(timeout=15)
    check("大目录核算线程正常结束", not t.is_alive())
    check("并发过程无异常", not errors, str(errors))

    # Reconcile post-handover state against a fresh full walk.
    dst_detail = store.project_detail("dst")
    expected = account_tree(dst)
    check("dst 接口用量与独立重算一致",
          dst_detail["usage_bytes"] == expected.usage_bytes,
          f"{dst_detail['usage_bytes']} != {expected.usage_bytes}")
    check("dst 同时包含 small 与 big",
          os.path.isdir(os.path.join(dst, "small"))
          and os.path.isdir(os.path.join(dst, "big")))
    check("src 中 big 已移走", not os.path.exists(os.path.join(src, "big")))
    check("other 中 small 已移走",
          not os.path.exists(os.path.join(other, "small")))
    big_account = account_tree(os.path.join(dst, "big"))
    check("big 600 个文件全部到达", big_account.file_entries == 600,
          str(big_account.file_entries))
    check("成功事件数 = 2",
          sum(1 for e in store.events() if e["status"] == "success") == 2)


def test_race_same_source(root: str) -> None:
    print("\n[8] 并发：同一来源目录竞争，一成一败且无丢失")
    store = new_store(root, quotas={"s": 10 ** 9, "x": 10 ** 9, "y": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    os.makedirs(os.path.join(root, "projects", "x", "placeholder"), exist_ok=True)
    os.makedirs(os.path.join(root, "projects", "y", "placeholder"), exist_ok=True)
    write(os.path.join(ps, "hot", "h.bin"), 4_242, "h")
    outcomes: list[str] = []
    lock = threading.Lock()

    def job(target: str) -> None:
        try:
            store.handover("s", target, "hot")
            with lock:
                outcomes.append(f"{target}:ok")
        except HandoverError as exc:
            with lock:
                outcomes.append(f"{target}:{exc.code}")

    threads = [threading.Thread(target=job, args=(t,)) for t in ("x", "y")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)
    check("恰好一个成功", outcomes.count("x:ok") + outcomes.count("y:ok") == 1,
          str(outcomes))
    check("另一个干净失败（directory_not_found）",
          "x:directory_not_found" in outcomes or "y:directory_not_found" in outcomes,
          str(outcomes))
    landed = [t for t in ("x", "y") if os.path.isdir(
        os.path.join(root, "projects", t, "hot"))]
    check("目录物理上只存在于一个项目", landed.__len__() == 1, str(landed))
    check("来源项目已无 hot", not os.path.exists(os.path.join(ps, "hot")))


def test_unsafe_names(root: str) -> None:
    print("\n[9] 非法路径组件拒绝")
    store = new_store(root)
    for bad in ("../etc", "a/b", "", ".", ".."):
        try:
            store.handover("s", "t", bad)
            check(f"拒绝 {bad!r}", False)
        except HandoverError as exc:
            check(f"拒绝 {bad!r}", exc.code == "invalid_name" or exc.code == "invalid_handover")
        except ValueError:
            check(f"拒绝 {bad!r}", True)


def test_concurrent_modification_revalidation(root: str) -> None:
    print("\n[10] 核算期间来源被改动：按提交时实际状态重新核算")
    store = new_store(root, quotas={"s": 10 ** 9, "t": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)
    drift = os.path.join(ps, "drift")
    os.makedirs(drift, exist_ok=True)
    for i in range(300):
        write(os.path.join(drift, f"f{i:04d}.bin"), 4_096, f"f{i}")
    write(os.path.join(drift, "old.bin"), 10_000, "old")
    seen = {"count": 0}

    def mutate_mid_walk(path: str) -> None:
        # Deterministic injection point: grow the tree while it is being walked.
        seen["count"] += 1
        if seen["count"] == 50:
            write(os.path.join(drift, "new.bin"), 4_000, "new")

    store.per_file_callback = mutate_mid_walk

    expected = 300 * 4_096 + 10_000 + 4_000  # 1242800
    result = store.handover("s", "t", "drift")
    check("注入点在遍历过程中触发", seen["count"] >= 50)
    check("标记了提交时重新核算", result["revalidated_at_commit"] is True)
    check("增量按提交时实际状态 = 1242800", result["delta_bytes"] == expected,
          str(result["delta_bytes"]))
    check("目标目录含新增文件 new.bin",
          os.path.exists(os.path.join(pt, "drift", "new.bin")))
    check("目标实际用量与重新核算一致",
          store.project_detail("t")["usage_bytes"] == expected)


def test_bounded_single_link_spill(root: str) -> None:
    print("\n[11] 大量单链接文件：内存明细 ≤1024，溢出临时文件在卷外且用后清理")
    billing_dir = billing_dir_for(root)
    store = new_store(
        root,
        quotas={"p": 10 ** 12},
        billing_tmp_dir=billing_dir,
        mem_detail_limit=1024,
    )
    p = os.path.join(root, "projects", "p")
    big = os.path.join(p, "lots")
    n = 5000
    for i in range(n):
        write(os.path.join(big, f"f{i:05d}.bin"), 128, f"f{i}")

    detail = store.project_detail("p")
    acc = detail["accounting"]
    check("内存单链接明细峰值恰好达到硬上限 1024",
          acc["single_link_detail_peak"] == 1024,
          f"got {acc['single_link_detail_peak']}")
    check("计费临时文件峰值字节 > 0（明细确实溢出）",
          acc["billing_temp_peak_bytes"] > 0,
          str(acc["billing_temp_peak_bytes"]))
    check("临时目录被判定在制品卷之外", acc["billing_tmp_outside_volume"] is True)
    check("刷新用量 = 5000 × 128 = 640000",
          detail["usage_bytes"] == n * 128, f"got {detail['usage_bytes']}")
    check("唯一 inode 数 = 5000", detail["unique_inodes"] == n)
    check("刷新接口返回核算峰值字段",
          detail["accounting"]["mem_detail_limit"] == 1024)
    leftover = billing_leftovers(billing_dir)
    check("刷新核算结束后无计费临时文件残留", leftover == [], str(leftover[:3]))

    # Direct walk with a tiny window: peak must equal the window, and the
    # spill file must be removed even though records overflow.
    direct_dir = os.path.join(os.path.dirname(root), f"direct-billing-{os.path.basename(root)}")
    account = account_tree(
        big, tmp_dir=direct_dir, mem_detail_limit=7,
    )
    check("小窗口下峰值 = 7", account.stats.mem_detail_peak == 7,
          str(account.stats.mem_detail_peak))
    check("小窗口下确实发生溢出", account.stats.spill_records > 0,
          str(account.stats.spill_records))
    check("直算用量仍正确", account.usage_bytes == n * 128)
    check("直算结束后临时文件已清理",
          billing_leftovers(direct_dir) == [],
          str(billing_leftovers(direct_dir)[:3]))


def test_handover_receipt_meters_and_residual(root: str) -> None:
    print("\n[12] 移交回执峰值字段、跨项目共享免计、来源残留链接继续计费")
    billing_dir = billing_dir_for(root)
    store = new_store(
        root,
        quotas={"a": 10 ** 12, "b": 10 ** 12},
        billing_tmp_dir=billing_dir,
        mem_detail_limit=256,
    )
    pa = os.path.join(root, "projects", "a")
    pb = os.path.join(root, "projects", "b")
    pack = os.path.join(pa, "pack")
    n = 2000
    for i in range(n):
        write(os.path.join(pack, f"f{i:05d}.bin"), 64, f"f{i}")
    # Shared inode S inside the moving directory, with one link already in
    # the target project and one residual link left in the source project.
    write(os.path.join(pack, "shared.bin"), 5_000, "shared")
    link(os.path.join(pack, "shared.bin"),
         os.path.join(pb, "cache", "shared.bin"))
    link(os.path.join(pack, "shared.bin"),
         os.path.join(pa, "keep", "shared-link.bin"))

    result = store.handover("a", "b", "pack")
    check("移交成功", result["status"] == "ok")
    check("回执顶层含内存明细峰值 = 256",
          result["single_link_detail_peak"] == 256,
          str(result.get("single_link_detail_peak")))
    check("回执顶层含临时文件峰值字节 > 0",
          result["billing_temp_peak_bytes"] > 0,
          str(result.get("billing_temp_peak_bytes")))
    check("回执 accounting 对象峰值一致",
          result["accounting"]["single_link_detail_peak"] == 256
          and result["accounting"]["billing_temp_peak_bytes"]
          == result["billing_temp_peak_bytes"])
    check("共享 inode 数 = 1", result["shared_inodes"] == 1,
          str(result["shared_inodes"]))
    check("共享免计字节 = 5000", result["shared_bytes"] == 5_000,
          str(result["shared_bytes"]))
    check("实际增量 = 2000×64 = 128000", result["delta_bytes"] == 128_000,
          str(result["delta_bytes"]))
    check("来源残留硬链接 inode = 1",
          result["source_residual_inodes"] == 1,
          str(result.get("source_residual_inodes")))
    check("来源残留继续计费字节 = 5000",
          result["source_residual_bytes"] == 5_000,
          str(result.get("source_residual_bytes")))
    check("来源移走后仍按残留链接计费 5000",
          result["after"]["a"]["usage_bytes"] == 5_000,
          str(result["after"]["a"]))
    check("目标移交后用量 = 133000（128000 新文件 + 共享 inode 一份）",
          result["after"]["b"]["usage_bytes"] == 133_000,
          str(result["after"]["b"]))
    ino_s = os.stat(os.path.join(pb, "pack", "shared.bin")).st_ino
    check("三个硬链接仍指向同一 inode",
          os.stat(os.path.join(pb, "cache", "shared.bin")).st_ino == ino_s
          and os.stat(os.path.join(pa, "keep", "shared-link.bin")).st_ino == ino_s
          and os.stat(os.path.join(pb, "pack", "shared.bin")).st_nlink == 3)
    check("移交后临时文件全部清理", billing_leftovers(billing_dir) == [],
          str(billing_leftovers(billing_dir)[:3]))
    last_event = store.events()[-1]
    check("成功事件记录峰值字段",
          last_event.get("single_link_detail_peak") == 256
          and last_event.get("billing_temp_peak_bytes", 0) > 0,
          str(last_event))


def test_temp_space_abort_keeps_source(root: str) -> None:
    print("\n[13] 临时计费空间不足：中止移交、目录留在来源、临时文件清理")
    billing_dir = billing_dir_for(root)
    store = new_store(
        root,
        quotas={"s": 10 ** 12, "t": 10 ** 12},
        billing_tmp_dir=billing_dir,
        mem_detail_limit=1024,
        max_temp_bytes=4096,  # first 1024-record batch is far larger -> abort
    )
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    big = os.path.join(ps, "big")
    n = 3000
    for i in range(n):
        write(os.path.join(big, f"f{i:05d}.bin"), 200, f"space{i}")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    try:
        store.handover("s", "t", "big")
        check("应抛出 billing_temp_space", False)
    except HandoverError as exc:
        check("错误码 = billing_temp_space", exc.code == "billing_temp_space", exc.code)
        check("details 标明逻辑预算上限",
              exc.details.get("reason") == "logical_cap"
              and exc.details.get("cap_bytes") == 4096,
              str(exc.details))
    check("来源 big 目录原样保留", os.path.isdir(big))
    check("来源 3000 个文件全部还在",
          len(os.listdir(big)) == n, str(len(os.listdir(big))))
    check("目标未出现 big", not os.path.exists(os.path.join(pt, "big")))
    check("失败事件已记录",
          any(e["status"] == "failed" and e["code"] == "billing_temp_space"
              for e in store.events()))
    check("中止后无计费临时文件残留",
          billing_leftovers(billing_dir) == [],
          str(billing_leftovers(billing_dir)[:3]))

    # Mid-spill failure: a cap that admits several batches then rejects the
    # next one must still delete the partially-written spill file.
    mid_dir = os.path.join(os.path.dirname(root), f"mid-billing-{os.path.basename(root)}")
    from billing import BillingTempSpace  # noqa: E402

    try:
        account_tree(
            big,
            tmp_dir=mid_dir,
            mem_detail_limit=100,
            max_temp_bytes=20_000,
        )
        check("中途空间不足应抛出 BillingTempSpace", False)
    except BillingTempSpace:
        check("直算抛出 BillingTempSpace", True)
    check("中途失败的溢出文件也已清理",
          billing_leftovers(mid_dir) == [],
          str(billing_leftovers(mid_dir)[:3]))


def test_verification_mismatch_rollback(root: str) -> None:
    print("\n[14a] 移动后复核用量不一致：自动回滚，目录回到来源")
    store = new_store(root, quotas={"s": 10 ** 12, "t": 10 ** 12})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    write(os.path.join(ps, "hot", "h.bin"), 4_242, "h")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    real_account = storage_mod.account_tree
    calls = {"n": 0}

    def corrupt_post_move(root_path, *args, **kwargs):
        calls["n"] += 1
        acc = real_account(root_path, *args, **kwargs)
        # Walk #5 is the post-rename target-root verification walk.
        if calls["n"] == 5:
            return storage_mod.TreeAccount(
                usage_bytes=acc.usage_bytes + 999,
                file_entries=acc.file_entries,
                unique_inodes=acc.unique_inodes,
                multi_inodes=dict(acc.multi_inodes),
                single_link_bytes=acc.single_link_bytes,
                stats=acc.stats,
            )
        return acc

    storage_mod.account_tree = corrupt_post_move
    try:
        try:
            store.handover("s", "t", "hot")
            check("应抛出 verification_failed", False)
        except HandoverError as exc:
            check("错误码 = verification_failed", exc.code == "verification_failed", exc.code)
            check("details 标记已回滚", exc.details.get("rolled_back") is True,
                  str(exc.details))
    finally:
        storage_mod.account_tree = real_account

    check("回滚后来源 hot 目录恢复",
          os.path.isdir(os.path.join(ps, "hot"))
          and os.path.exists(os.path.join(ps, "hot", "h.bin")))
    check("目标没有 hot 目录", not os.path.exists(os.path.join(pt, "hot")))


def test_post_move_temp_abort_rollback(root: str) -> None:
    print("\n[14b] 移动后复核遭遇临时空间不足：回滚并保留来源目录")
    store = new_store(root, quotas={"s": 10 ** 12, "t": 10 ** 12})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    write(os.path.join(ps, "warm", "w.bin"), 1_000, "w")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    real_account = storage_mod.account_tree
    calls = {"n": 0}

    def fail_post_move(root_path, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 5:
            raise HandoverError("billing_temp_space", "injected post-move spill failure")
        return real_account(root_path, *args, **kwargs)

    storage_mod.account_tree = fail_post_move
    try:
        try:
            store.handover("s", "t", "warm")
            check("应抛出 billing_temp_space", False)
        except HandoverError as exc:
            check("错误码保持 billing_temp_space",
                  exc.code == "billing_temp_space", exc.code)
            check("details 标记已回滚", exc.details.get("rolled_back") is True,
                  str(exc.details))
    finally:
        storage_mod.account_tree = real_account

    check("回滚后来源 warm 完整",
          os.path.isdir(os.path.join(ps, "warm"))
          and os.path.exists(os.path.join(ps, "warm", "w.bin")))
    check("目标没有 warm 目录", not os.path.exists(os.path.join(pt, "warm")))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="artifact-selftest-") as tmp:
        tests = [
            test_inode_dedup,
            test_cross_project_links,
            test_successful_handover_preserves_links,
            test_quota_rejection_keeps_source,
            test_name_conflict_keeps_source,
            test_shared_inode_delta,
            test_concurrent_large_and_small,
            test_race_same_source,
            test_unsafe_names,
            test_concurrent_modification_revalidation,
            test_bounded_single_link_spill,
            test_handover_receipt_meters_and_residual,
            test_temp_space_abort_keeps_source,
            test_verification_mismatch_rollback,
            test_post_move_temp_abort_rollback,
        ]
        for idx, fn in enumerate(tests):
            case_root = os.path.join(tmp, f"case{idx}")
            os.makedirs(case_root, exist_ok=True)
            fn(case_root)
    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
