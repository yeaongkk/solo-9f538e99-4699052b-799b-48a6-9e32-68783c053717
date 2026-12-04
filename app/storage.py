"""Shared artifact volume storage layer.

Design rules
------------
* Every artifact project lives under ``$ARTIFACT_ROOT/projects/<name>`` on one
  data volume, so handing a directory over is a same-filesystem ``rename(2)``
  and existing hard links are preserved.
* Project usage is the sum of ``st_size`` of the distinct
  ``(st_dev, st_ino)`` pairs reachable inside the project. A hard-linked inode
  is therefore billed exactly once per project, regardless of how many links
  to it exist in that project.
* Accounting is memory-bounded (see :mod:`billing`): single-link file details
  are buffered at most 1024 records per walk and overflow into JSONL spill
  files kept **outside** the artifact volume and deleted when accounting
  ends; only the small multi-link (hard-linked) inode map stays in memory.
* The long accounting walk holds no project lock. Locks are only taken at
  commit time, in a deterministic order, and the quota/conflict checks are
  recomputed against the state at commit time. This lets a small handover
  finish while another, large directory is still being accounted.
* A quota rejection or a billing-temp-space abort happens before the rename
  (or triggers a rollback during post-move verification), so the directory
  always ends up back in the source project.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from collections import deque
from contextlib import ExitStack
from datetime import datetime, timezone
from typing import Callable, Optional

try:  # scripts/selftest.py and direct `python app/web.py`: app/ on sys.path
    from billing import (
        DEFAULT_MEM_DETAIL_LIMIT,
        BillingMeter,
        BillingTempSpace,
        TreeAccount,
        account_tree,
        env_int_any,
        env_int_optional_any,
        resolve_billing_tmp_dir,
        sweep_stale_spill_files,
    )
except ImportError:  # gunicorn `app.web:app`: imported as the app package
    from .billing import (  # type: ignore
        DEFAULT_MEM_DETAIL_LIMIT,
        BillingMeter,
        BillingTempSpace,
        TreeAccount,
        account_tree,
        env_int_any,
        env_int_optional_any,
        resolve_billing_tmp_dir,
        sweep_stale_spill_files,
    )


class HandoverError(Exception):
    """Raised when a handover is rejected or cannot be completed safely."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        #: Set by :meth:`Store._record_failure` when the event was already logged.
        self.event_recorded = False


def safe_component(name: str) -> str:
    """Reject anything that is not a single, safe path component."""
    if not name or not isinstance(name, str):
        raise HandoverError("invalid_name", "目录名不能为空")
    if name in (".", "..") or "/" in name or "\x00" in name or name != os.path.basename(name):
        raise HandoverError("invalid_name", f"非法目录名: {name!r}")
    return name


def _is_real_dir(path: str) -> bool:
    """True only for a real directory (not a symlink)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _accounts_equivalent(a: TreeAccount, b: TreeAccount) -> bool:
    """Whether two walks describe the same billed tree state.

    The full inode maps are no longer retained, so drift is detected through
    the totals plus the hard-linked inode map (the only map kept in memory).
    """
    return (
        a.usage_bytes == b.usage_bytes
        and a.file_entries == b.file_entries
        and a.unique_inodes == b.unique_inodes
        and a.multi_inodes == b.multi_inodes
    )


def _rename_back(dst_dir: str, src_dir: str) -> bool:
    """Best-effort rollback of a rename; returns True when the move was undone."""
    try:
        os.rename(dst_dir, src_dir)
        return True
    except OSError:
        return False


class Store:
    """Facade over the artifact volume."""

    def __init__(
        self,
        root: str,
        quota_file: Optional[str] = None,
        billing_tmp_dir: Optional[str] = None,
        mem_detail_limit: Optional[int] = None,
        max_temp_bytes: Optional[int] = None,
    ):
        self.root = os.path.abspath(root)
        self.projects_root = os.path.join(self.root, "projects")
        self.quota_file = quota_file or os.path.join(self.root, "config", "quotas.json")

        # Bounded-accounting configuration. Explicit constructor arguments win
        # (test hooks); otherwise the documented environment variables apply.
        self.billing_tmp_dir = (
            resolve_billing_tmp_dir(self.root)
            if billing_tmp_dir is None
            else os.path.abspath(billing_tmp_dir)
        )
        self.mem_detail_limit = (
            mem_detail_limit
            if mem_detail_limit is not None
            else env_int_any(
                (
                    "BILLING_MEM_DETAIL_LIMIT",
                    "BILLING_DETAIL_MEM_LIMIT",
                    "SINGLE_LINK_DETAIL_LIMIT",
                ),
                DEFAULT_MEM_DETAIL_LIMIT,
            )
        )
        self.billing_max_temp_bytes = (
            max_temp_bytes
            if max_temp_bytes is not None
            else env_int_optional_any(
                (
                    "BILLING_TMP_MAX_BYTES",
                    "BILLING_TEMP_MAX_BYTES",
                    "BILLING_SPILL_MAX_BYTES",
                )
            )
        )
        try:
            self.billing_tmp_outside_volume = (
                os.path.commonpath([self.root, self.billing_tmp_dir]) != self.root
            )
        except ValueError:
            self.billing_tmp_outside_volume = True
        # Remove spill files left by a killed previous process/container run.
        self._stale_spill_removed = sweep_stale_spill_files(self.billing_tmp_dir)

        self._project_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # Serialises the short commit sections; never held during accounting.
        self._commit_lock = threading.Lock()
        self._events: deque = deque(maxlen=100)
        self._events_lock = threading.Lock()
        # Test/extension hooks:
        #   accounting_callback: invoked once before the walk starts;
        #   per_file_callback:   invoked with each file path *during* the walk,
        #                        e.g. to simulate concurrent tree mutations.
        self.accounting_callback: Optional[Callable[[str], None]] = None
        self.per_file_callback: Optional[Callable[[str], None]] = None
        self.quotas = self._load_quotas()

    # ------------------------------------------------------------------ setup
    def _load_quotas(self) -> dict:
        try:
            with open(self.quota_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return {str(k): int(v) for k, v in data.items()}
        except FileNotFoundError:
            return {}

    def _project_lock(self, name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._project_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[name] = lock
            return lock

    def _project_path(self, project: str) -> str:
        safe_component(project)
        path = os.path.join(self.projects_root, project)
        if not _is_real_dir(path):
            raise HandoverError("unknown_project", f"项目不存在: {project}")
        return path

    def _new_meter(self) -> BillingMeter:
        return BillingMeter(
            tmp_dir=self.billing_tmp_dir,
            mem_limit=self.mem_detail_limit,
            max_temp_bytes=self.billing_max_temp_bytes,
            tmp_outside_volume=self.billing_tmp_outside_volume,
        )

    def _account(
        self,
        root: str,
        per_file: Optional[Callable[[str], None]] = None,
        meter: Optional[BillingMeter] = None,
    ) -> TreeAccount:
        """Run a bounded accounting walk, translating spill-space failures."""
        try:
            return account_tree(
                root,
                per_file=per_file,
                meter=meter,
                tmp_dir=self.billing_tmp_dir,
                mem_detail_limit=self.mem_detail_limit,
                max_temp_bytes=self.billing_max_temp_bytes,
            )
        except BillingTempSpace as exc:
            details = dict(exc.details)
            details.setdefault("tmp_dir", self.billing_tmp_dir)
            raise HandoverError(
                "billing_temp_space",
                "计费临时空间不足，核算已中止；目录保留在来源项目",
                details,
            ) from exc

    def _record_failure(
        self,
        code: str,
        message: str,
        details: Optional[dict],
        source: str,
        target: str,
        directory: str,
    ) -> HandoverError:
        err = HandoverError(code, message, details)
        err.event_recorded = True
        self._record(
            {
                "type": "handover",
                "status": "failed",
                "from": source,
                "to": target,
                "directory": directory,
                "code": code,
                "message": message,
            }
        )
        return err

    # ------------------------------------------------------------------ reads
    def list_projects(self) -> list[str]:
        if not os.path.isdir(self.projects_root):
            return []
        return sorted(
            name
            for name in os.listdir(self.projects_root)
            if _is_real_dir(os.path.join(self.projects_root, name))
        )

    def project_detail(self, project: str) -> dict:
        path = self._project_path(project)
        meter = self._new_meter()
        with self._project_lock(project):
            account = self._account(path, meter=meter)
            dirs = []
            for name in sorted(os.listdir(path)):
                child = os.path.join(path, name)
                if _is_real_dir(child):
                    sub = self._account(child, meter=meter)
                    dirs.append(
                        {
                            "name": name,
                            "usage_bytes": sub.usage_bytes,
                            "file_entries": sub.file_entries,
                            "unique_inodes": sub.unique_inodes,
                        }
                    )
        return {
            "name": project,
            "quota_bytes": self.quotas.get(project),
            "usage_bytes": account.usage_bytes,
            "available_bytes": (
                self.quotas[project] - account.usage_bytes
                if project in self.quotas
                else None
            ),
            "unique_inodes": account.unique_inodes,
            "file_entries": account.file_entries,
            "directories": dirs,
            # Bounded-accounting peaks for this refresh (root + child walks).
            "accounting": meter.as_dict(),
        }

    def overview(self) -> list[dict]:
        return [self.project_detail(name) for name in self.list_projects()]

    def events(self) -> list[dict]:
        with self._events_lock:
            return list(self._events)

    def _record(self, event: dict) -> None:
        event.setdefault(
            "timestamp",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        with self._events_lock:
            event["id"] = len(self._events) + 1
            self._events.append(event)

    # ---------------------------------------------------------------- handover
    def handover(self, source: str, target: str, directory: str) -> dict:
        """Move artifact ``directory`` from ``source`` project to ``target``.

        On failure (quota, temp billing space, name conflict, vanished source,
        verification mismatch) the source directory is left in (or rolled back
        to) the source project.
        """
        safe_component(source)
        safe_component(target)
        safe_component(directory)
        if source == target:
            raise HandoverError(
                "invalid_handover", "接手项目必须与来源项目不同"
            )

        src_root = self._project_path(source)
        dst_root = self._project_path(target)
        src_dir = os.path.join(src_root, directory)
        dst_dir = os.path.join(dst_root, directory)
        if not _is_real_dir(src_dir):
            raise HandoverError(
                "directory_not_found",
                f"来源项目中不存在目录: {directory}",
            )

        meter = self._new_meter()
        try:
            return self._handover_locked(
                source=source,
                target=target,
                directory=directory,
                src_root=src_root,
                dst_root=dst_root,
                src_dir=src_dir,
                dst_dir=dst_dir,
                meter=meter,
            )
        except HandoverError as exc:
            if not getattr(exc, "event_recorded", False):
                self._record(
                    {
                        "type": "handover",
                        "status": "failed",
                        "from": source,
                        "to": target,
                        "directory": directory,
                        "code": exc.code,
                        "message": exc.message,
                    }
                )
            raise

    def _handover_locked(
        self,
        *,
        source: str,
        target: str,
        directory: str,
        src_root: str,
        dst_root: str,
        src_dir: str,
        dst_dir: str,
        meter: BillingMeter,
    ) -> dict:
        # Phase 1: the potentially long accounting walk. No project locks are
        # held here, so other handovers targeting other projects (including
        # the same target project) can commit concurrently.
        if self.accounting_callback is not None:
            self.accounting_callback(src_dir)
        planned = self._account(src_dir, self.per_file_callback, meter)

        # Phase 2: short, serialised commit section.
        with self._commit_lock:
            lock_names = sorted({source, target})
            with ExitStack() as stack:
                for name in lock_names:
                    stack.enter_context(self._project_lock(name))

                # Revalidate against commit-time state, not accounting-time.
                if not _is_real_dir(src_dir):
                    raise self._record_failure(
                        "directory_not_found",
                        f"目录在移交前已被移走: {directory}",
                        None,
                        source,
                        target,
                        directory,
                    )

                current = self._account(src_dir, meter=meter)
                revalidated = not _accounts_equivalent(planned, current)
                planned = current

                if os.path.lexists(dst_dir):
                    raise self._record_failure(
                        "name_conflict",
                        f"目标项目已存在同名目录: {directory}",
                        {"conflict_path": dst_dir},
                        source,
                        target,
                        directory,
                    )

                src_before = self._account(src_root, meter=meter)
                dst_before = self._account(dst_root, meter=meter)

                # Inodes the target already owns (possibly via hard links)
                # must not be billed again. Only multi-link inodes can be
                # shared, so the bounded multi-inode map suffices here.
                shared_keys = set(dst_before.multi_inodes).intersection(
                    planned.multi_inodes
                )
                shared_bytes = sum(planned.multi_inodes[k] for k in shared_keys)
                projected_usage = (
                    dst_before.usage_bytes + planned.usage_bytes - shared_bytes
                )
                delta_bytes = projected_usage - dst_before.usage_bytes

                quota = self.quotas.get(target)
                if quota is not None and projected_usage > quota:
                    raise self._record_failure(
                        "quota_exceeded",
                        (
                            f"移交后 {target} 用量 {projected_usage} 字节 "
                            f"超过配额 {quota} 字节"
                        ),
                        {
                            "quota_bytes": quota,
                            "current_usage_bytes": dst_before.usage_bytes,
                            "projected_usage_bytes": projected_usage,
                            "delta_bytes": delta_bytes,
                        },
                        source,
                        target,
                        directory,
                    )

                # Same volume -> atomic rename, hard links survive intact.
                try:
                    os.rename(src_dir, dst_dir)
                except OSError as exc:
                    # Rename failure happens before any move; source is intact.
                    raise HandoverError(
                        "rename_failed",
                        f"目录移动失败: {exc}",
                    ) from exc

                # Verify the post-rename reality against the prediction. Any
                # accounting/temp-space failure here or a usage mismatch
                # triggers a rollback so the directory returns to source.
                dst_after: Optional[TreeAccount] = None
                src_after: Optional[TreeAccount] = None
                post_error: Optional[HandoverError] = None
                try:
                    dst_after = self._account(dst_root, meter=meter)
                    if dst_after.usage_bytes != projected_usage:
                        raise HandoverError(
                            "verification_failed",
                            "移交后用量与核算结果不一致，已中止",
                            {
                                "expected_bytes": projected_usage,
                                "actual_bytes": dst_after.usage_bytes,
                            },
                        )
                    src_after = self._account(src_root, meter=meter)
                except HandoverError as exc:
                    rolled_back = _rename_back(dst_dir, src_dir)
                    post_error = HandoverError(
                        exc.code,
                        (
                            "移交后复核异常，目录已回滚到来源项目："
                            if rolled_back
                            else "移交后复核异常且回滚失败，需要人工介入："
                        )
                        + exc.message,
                        {**exc.details, "rolled_back": rolled_back,
                         "phase": "post_move_verify"},
                    )
                if post_error is not None:
                    raise post_error

        # The move is committed and verified. Hard links to moved inodes that
        # still have entries in the source project keep being billed there;
        # report that residual source-side billing explicitly.
        assert dst_after is not None and src_after is not None
        residual_keys = set(src_after.multi_inodes).intersection(
            planned.multi_inodes
        )
        source_residual_inodes = len(residual_keys)
        source_residual_bytes = sum(
            src_after.multi_inodes[k] for k in residual_keys
        )

        result = {
            "status": "ok",
            "from": source,
            "to": target,
            "directory": directory,
            "moved_path": dst_dir,
            "revalidated_at_commit": revalidated,
            "moved_file_entries": planned.file_entries,
            "moved_unique_inodes": planned.unique_inodes,
            "shared_inodes": len(shared_keys),
            "shared_bytes": shared_bytes,
            "delta_bytes": delta_bytes,
            "source_residual_inodes": source_residual_inodes,
            "source_residual_bytes": source_residual_bytes,
            # Bounded-memory accounting receipts (the two headline peaks the
            # web page must render; aliases cover alternate field naming).
            "single_link_detail_peak": meter.mem_detail_peak,
            "single_link_mem_peak": meter.mem_detail_peak,
            "memory_detail_peak": meter.mem_detail_peak,
            "billing_temp_peak_bytes": meter.temp_peak_bytes,
            "temp_file_peak_bytes": meter.temp_peak_bytes,
            "temp_bytes_peak": meter.temp_peak_bytes,
            "accounting": meter.as_dict(),
            "before": {
                source: {"usage_bytes": src_before.usage_bytes},
                target: {"usage_bytes": dst_before.usage_bytes},
            },
            "after": {
                source: {"usage_bytes": src_after.usage_bytes},
                target: {"usage_bytes": dst_after.usage_bytes},
            },
        }
        self._record(
            {
                "type": "handover",
                "status": "success",
                "from": source,
                "to": target,
                "directory": directory,
                "delta_bytes": delta_bytes,
                "shared_bytes": shared_bytes,
                "source_residual_bytes": source_residual_bytes,
                "single_link_detail_peak": meter.mem_detail_peak,
                "billing_temp_peak_bytes": meter.temp_peak_bytes,
            }
        )
        return result
