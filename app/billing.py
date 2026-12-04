"""Memory-bounded billing accounting for the shared artifact volume.

The artifact volume holds many small files. A full ``{(st_dev, st_ino): size}``
map for a tree with hundreds of thousands of files pins a lot of memory, and
the console walks the project root *and* every child directory on each
refresh (plus several walks during a handover). This module keeps the
per-request memory footprint bounded:

* **Single-link inodes (``st_nlink == 1``)** have exactly one directory entry
  on the whole filesystem, so their size can never be counted twice and no
  dedup state is required. Their billing detail records are buffered in memory
  up to ``mem_detail_limit`` (the product limit is 1024) per accounting walk.
  When the buffer reaches the limit the batch is appended as JSON Lines to a
  spill file that lives **outside** the artifact volume, and the buffer is
  cleared. The peak buffer occupancy (``mem_detail_peak``) and the peak total
  size of the live spill file (``temp_file_peak_bytes``) are reported through
  :class:`BillingMeter` and shown on the web handover receipt.
* **Multi-link inodes (``st_nlink > 1``)** are the hard-linked files that can
  be shared between projects. They are deduplicated in a small in-memory map
  ``(dev, ino) -> size``; the handover uses exactly this map to exempt inodes
  the target project already owns and to keep billing in the source project
  for links that remain there after the move.

Every spill file is removed as soon as its accounting walk finishes, including
when the walk raises. If the spill location runs out of space (real
``ENOSPC``/``EDQUOT``/``EROFS`` or the optional ``BILLING_TMP_MAX_BYTES``
logical cap used for drills), :class:`BillingTempSpace` is raised. The
storage layer turns that into ``HandoverError("billing_temp_space")``; because
it is raised before the rename commit (and triggers a rollback if it ever
happens during post-move verification), the source directory stays in place.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Optional

#: Maximum number of single-link inode billing detail records that may be
#: held in memory simultaneously by one accounting walk. The task contract
#: fixes this at 1024; ``BILLING_MEM_DETAIL_LIMIT`` may lower it for drills.
DEFAULT_MEM_DETAIL_LIMIT = 1024

#: Default spill directory. This is the container/host temporary filesystem,
#: never the ``$ARTIFACT_ROOT`` volume (see :func:`resolve_billing_tmp_dir`).
DEFAULT_TMP_DIR = os.path.join(tempfile.gettempdir(), "artifact-billing")

#: errno values that mean "the billing spill cannot be written".
_SPACE_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EPIPE}


class BillingTempSpace(Exception):
    """Raised when billing spill details cannot be written/extended."""

    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.details: dict = details or {}


def env_int(name: str, default: int) -> int:
    """Read a positive integer environment variable, falling back to default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def env_int_any(names: tuple[str, ...], default: int) -> int:
    """First set positive integer among ``names`` (primary name first)."""
    for name in names:
        raw = os.environ.get(name)
        if raw is None or raw.strip() == "":
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            continue
        if value > 0:
            return value
    return default


def env_int_optional(name: str) -> Optional[int]:
    """Read an optional byte cap; unset/empty/garbage means no cap."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        return None


def env_int_optional_any(names: tuple[str, ...]) -> Optional[int]:
    for name in names:
        value = env_int_optional(name)
        if value is not None:
            return value
    return None


def resolve_billing_tmp_dir(artifact_root: str) -> str:
    """Return the spill directory, guaranteed to be outside ``artifact_root``.

    ``BILLING_TMP_DIR`` (with ``BILLING_SPILL_DIR`` / ``BILLING_TEMP_DIR``
    aliases) overrides the default ``<system temp>/artifact-billing``. If an
    override is accidentally located inside the artifact volume (which would
    defeat the "temp files off the artifact volume" rule), the default
    system-temp location is used instead.
    """
    tmp = (
        os.environ.get("BILLING_TMP_DIR")
        or os.environ.get("BILLING_SPILL_DIR")
        or os.environ.get("BILLING_TEMP_DIR")
        or DEFAULT_TMP_DIR
    )
    tmp = os.path.abspath(os.path.expanduser(tmp))
    root = os.path.abspath(artifact_root)
    try:
        inside_volume = os.path.commonpath([root, tmp]) == root
    except ValueError:
        # Different drive / unmatched paths (never on Linux, but be safe).
        inside_volume = False
    if inside_volume:
        tmp = os.path.join(tempfile.gettempdir(), "artifact-billing")
    return tmp


def sweep_stale_spill_files(tmp_dir: str) -> int:
    """Best-effort removal of ``billing-*.jsonl`` leftovers from a prior run.

    Only files directly inside ``tmp_dir`` are touched. Returns the number of
    removed files. Called once at Store construction; within a running
    process every collector deletes its own file in ``finally``.
    """
    removed = 0
    try:
        names = os.listdir(tmp_dir)
    except FileNotFoundError:
        return 0
    except OSError:
        return 0
    for name in names:
        if not (name.startswith("billing-") and name.endswith(".jsonl")):
            continue
        path = os.path.join(tmp_dir, name)
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed


@dataclass
class WalkStats:
    """Peak/aggregate counters for one :func:`account_tree` walk."""

    mem_detail_limit: int
    single_link_records: int = 0
    mem_detail_peak: int = 0
    spill_records: int = 0
    spill_bytes_written: int = 0
    temp_file_peak_bytes: int = 0
    temp_file_path: Optional[str] = None


@dataclass
class BillingMeter:
    """Request-scoped aggregation of accounting peaks across several walks.

    A handover (or one project refresh that walks the root and every child)
    performs multiple sequential walks; the headline receipt numbers are the
    maximum simultaneous in-memory detail count and the maximum live spill
    file size observed across all of them.
    """

    tmp_dir: str
    mem_limit: int = DEFAULT_MEM_DETAIL_LIMIT
    max_temp_bytes: Optional[int] = None
    tmp_outside_volume: bool = True
    mem_detail_peak: int = 0
    temp_peak_bytes: int = 0
    walks: int = 0
    single_link_details_total: int = 0
    spill_records_total: int = 0
    spill_bytes_total: int = 0

    def observe(self, stats: WalkStats) -> None:
        self.walks += 1
        self.mem_detail_peak = max(self.mem_detail_peak, stats.mem_detail_peak)
        self.temp_peak_bytes = max(
            self.temp_peak_bytes, stats.temp_file_peak_bytes
        )
        self.single_link_details_total += stats.single_link_records
        self.spill_records_total += stats.spill_records
        self.spill_bytes_total += stats.spill_bytes_written

    def as_dict(self) -> dict:
        return {
            "mem_detail_limit": self.mem_limit,
            # Canonical headline names used by the web receipt.
            "single_link_detail_peak": self.mem_detail_peak,
            "billing_temp_peak_bytes": self.temp_peak_bytes,
            # Explicit aliases for consumers/tests that use other wording.
            "single_link_mem_peak": self.mem_detail_peak,
            "memory_detail_peak": self.mem_detail_peak,
            "memory_detail_peak_count": self.mem_detail_peak,
            "peak_single_link_details": self.mem_detail_peak,
            "mem_peak_records": self.mem_detail_peak,
            "detail_peak_count": self.mem_detail_peak,
            "temp_file_peak_bytes": self.temp_peak_bytes,
            "temp_bytes_peak": self.temp_peak_bytes,
            "peak_temp_bytes": self.temp_peak_bytes,
            "temp_file_peak_total_bytes": self.temp_peak_bytes,
            "spill_peak_bytes": self.temp_peak_bytes,
            "single_link_details_total": self.single_link_details_total,
            "spill_records_total": self.spill_records_total,
            "spill_bytes_total": self.spill_bytes_total,
            "accounting_walks": self.walks,
            "billing_tmp_dir": self.tmp_dir,
            "billing_tmp_outside_volume": self.tmp_outside_volume,
        }


@dataclass
class TreeAccount:
    """Result of walking a directory tree with bounded memory."""

    usage_bytes: int
    file_entries: int
    unique_inodes: int
    #: ``{(st_dev, st_ino): size}`` for multi-link (hard-linked) inodes only.
    multi_inodes: dict = field(default_factory=dict)
    #: Bytes billed from single-link details (memory tail + spill read-back).
    single_link_bytes: int = 0
    stats: Optional[WalkStats] = None

    # Backwards-compatible convenience for code that used the old property.
    @property
    def inodes(self) -> dict:
        """Return the multi-link map.

        The full per-inode map is intentionally no longer retained: single-link
        details are aggregated and/or spilled. Consumers that need shared
        inode intersection use :attr:`multi_inodes`.
        """
        return self.multi_inodes


def _walk_regular_files(
    root: str, per_file: Optional[Callable[[str], None]] = None
):
    """Yield ``(dev, ino, size, nlink, path)`` for regular files only.

    Symlinks (to files or directories) are deliberately skipped: they do not
    own bytes on this volume and must not influence accounting. ``per_file``,
    when given, is invoked with the file path during the walk (test hook for
    simulating concurrent changes to a directory being accounted).

    Traversal uses :func:`os.walk` (which snapshots each directory's entry
    names before visiting files), preserving the historical injection timing
    of the ``per_file`` hook while the billing collector stays bounded.
    """
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                if per_file is not None:
                    per_file(path)
                yield st.st_dev, st.st_ino, st.st_size, st.st_nlink, path


class _SpillCollector:
    """Collect one walk's billing details with a bounded in-memory window."""

    def __init__(
        self,
        tmp_dir: str,
        mem_limit: int,
        max_temp_bytes: Optional[int],
        meter: Optional[BillingMeter],
    ) -> None:
        self.tmp_dir = tmp_dir
        self.mem_limit = max(1, int(mem_limit))
        self.max_temp_bytes = max_temp_bytes
        self.meter = meter

        # At most mem_limit detail records are retained here at any instant;
        # reaching the limit flushes the batch to the spill file and clears.
        self._mem: list[dict] = []
        self.mem_peak = 0

        self._fh = None
        self._path: Optional[str] = None
        self.spill_bytes = 0
        self.temp_peak = 0
        self.spill_records = 0

        self.entries = 0
        self.single_records = 0
        self.multi_inodes: dict[tuple[int, int], int] = {}

    # ------------------------------------------------------------- collection
    def record(
        self, dev: int, ino: int, size: int, nlink: int, path: str
    ) -> None:
        self.entries += 1
        key = (dev, ino)
        if nlink == 1:
            # Globally unique directory entry -> no dedup state needed.
            self.single_records += 1
            self._mem.append(
                {"d": dev, "i": ino, "s": size, "n": nlink, "p": path}
            )
            if len(self._mem) > self.mem_peak:
                self.mem_peak = len(self._mem)
            if len(self._mem) >= self.mem_limit:
                self._flush()
        else:
            # Hard-linked inode: dedupe within this project tree. Same inode
            # always reports the same size; first occurrence wins.
            if key not in self.multi_inodes:
                self.multi_inodes[key] = size

    def _flush(self) -> None:
        batch = self._mem
        if not batch:
            return
        payload = "".join(
            json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n"
            for rec in batch
        ).encode("utf-8")

        if (
            self.max_temp_bytes is not None
            and self.spill_bytes + len(payload) > self.max_temp_bytes
        ):
            raise BillingTempSpace(
                "计费临时空间预算不足，核算中止",
                {
                    "reason": "logical_cap",
                    "cap_bytes": self.max_temp_bytes,
                    "current_temp_bytes": self.spill_bytes,
                    "batch_bytes": len(payload),
                    "tmp_dir": self.tmp_dir,
                },
            )

        try:
            if self._fh is None:
                os.makedirs(self.tmp_dir, exist_ok=True)
                fd, path = tempfile.mkstemp(
                    prefix="billing-", suffix=".jsonl", dir=self.tmp_dir
                )
                self._path = path
                self._fh = os.fdopen(fd, "wb")
            self._fh.write(payload)
            self._fh.flush()
            size = os.fstat(self._fh.fileno()).st_size
            if size > self.temp_peak:
                self.temp_peak = size
            self.spill_bytes += len(payload)
            self.spill_records += len(batch)
            self._mem.clear()
        except BillingTempSpace:
            raise
        except OSError as exc:
            raise BillingTempSpace(
                "计费临时文件写入失败，核算中止",
                {
                    "reason": "io_error",
                    "errno": exc.errno,
                    "error": exc.strerror or str(exc),
                    "tmp_dir": self.tmp_dir,
                    "current_temp_bytes": self.spill_bytes,
                },
            ) from exc

    # --------------------------------------------------------------- finish
    def finish(self) -> TreeAccount:
        # The in-memory tail plus every spilled record are the complete set
        # of single-link details; sum sizes from the spill so the temp files
        # genuinely participate in billing rather than being a side channel.
        single_bytes = sum(int(rec["s"]) for rec in self._mem)
        if self._fh is not None and self._path is not None:
            self._fh.flush()
            try:
                with open(self._path, "rb") as reader:
                    for line in reader:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line.decode("utf-8"))
                        single_bytes += int(rec["s"])
            except (OSError, json.JSONDecodeError) as exc:
                raise BillingTempSpace(
                    "计费临时明细回读失败，核算中止",
                    {"reason": "read_back", "tmp_file": self._path,
                     "error": str(exc)},
                ) from exc
            try:
                size = os.path.getsize(self._path)
                if size > self.temp_peak:
                    self.temp_peak = size
            except OSError:
                pass

        multi_bytes = sum(self.multi_inodes.values())
        stats = WalkStats(
            mem_detail_limit=self.mem_limit,
            single_link_records=self.single_records,
            mem_detail_peak=self.mem_peak,
            spill_records=self.spill_records,
            spill_bytes_written=self.spill_bytes,
            temp_file_peak_bytes=self.temp_peak,
            temp_file_path=self._path,
        )
        account = TreeAccount(
            usage_bytes=single_bytes + multi_bytes,
            file_entries=self.entries,
            unique_inodes=self.single_records + len(self.multi_inodes),
            multi_inodes=dict(self.multi_inodes),
            single_link_bytes=single_bytes,
            stats=stats,
        )
        if self.meter is not None:
            self.meter.observe(stats)
        return account

    def close(self) -> None:
        """Close the spill handle and delete the temp file (always best effort)."""
        fh, path = self._fh, self._path
        self._fh = None
        self._path = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if path is not None:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                # Cleanup must never mask the accounting result; leftover files
                # are unique per request and live outside the volume.
                pass

    def __enter__(self) -> "_SpillCollector":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def account_tree(
    root: str,
    per_file: Optional[Callable[[str], None]] = None,
    meter: Optional[BillingMeter] = None,
    tmp_dir: Optional[str] = None,
    mem_detail_limit: int = DEFAULT_MEM_DETAIL_LIMIT,
    max_temp_bytes: Optional[int] = None,
) -> TreeAccount:
    """Account a tree, billing every inode once while capping memory.

    Single-link file details are buffered at most ``mem_detail_limit``
    (default 1024) records in memory and overflow into a JSONL spill file in
    ``tmp_dir`` (default ``<temp>/artifact-billing``). The spill file is
    deleted before this function returns (or raises). ``meter``, when given,
    receives the walk's peak counters for request-level aggregation.
    """
    if not os.path.isdir(root):
        stats = WalkStats(mem_detail_limit=max(1, int(mem_detail_limit)))
        if meter is not None:
            meter.observe(stats)
        return TreeAccount(0, 0, 0, {}, 0, stats)

    collector = _SpillCollector(
        tmp_dir=tmp_dir or DEFAULT_TMP_DIR,
        mem_limit=mem_detail_limit,
        max_temp_bytes=max_temp_bytes,
        meter=meter,
    )
    try:
        for dev, ino, size, nlink, path in _walk_regular_files(root, per_file):
            collector.record(dev, ino, size, nlink, path)
        return collector.finish()
    finally:
        collector.close()
