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
* The long accounting walk holds no project lock. Locks are only taken at
  commit time, in a deterministic order, and the quota/conflict checks are
  recomputed against the state at commit time. This lets a small handover
  finish while another, large directory is still being accounted.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional


class HandoverError(Exception):
    """Raised when a handover is rejected or cannot be completed safely."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class TreeAccount:
    """Result of walking a directory tree."""

    inodes: dict  # {(st_dev, st_ino): logical size in bytes}
    file_entries: int  # number of regular file entries (links counted)

    @property
    def usage_bytes(self) -> int:
        return sum(self.inodes.values())

    @property
    def unique_inodes(self) -> int:
        return len(self.inodes)


def _walk_regular_files(root: str, per_file: Optional[Callable] = None):
    """Yield (dev, ino, size, path) for regular files only.

    Symlinks (to files or directories) are deliberately skipped: they do not
    own bytes on this volume and must not influence accounting. ``per_file``,
    when given, is invoked with the file path during the walk (test hook for
    simulating concurrent changes to a directory being accounted).
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                if per_file is not None:
                    per_file(path)
                yield st.st_dev, st.st_ino, st.st_size, path


def account_tree(root: str, per_file: Optional[Callable] = None) -> TreeAccount:
    """Account a tree, charging every inode only once."""
    inodes: dict = {}
    entries = 0
    if not os.path.isdir(root):
        return TreeAccount(inodes, entries)
    for dev, ino, size, _path in _walk_regular_files(root, per_file):
        entries += 1
        key = (dev, ino)
        # Same inode always has the same size; first occurrence wins.
        if key not in inodes:
            inodes[key] = size
    return TreeAccount(inodes, entries)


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


class Store:
    """Facade over the artifact volume."""

    def __init__(self, root: str, quota_file: Optional[str] = None):
        self.root = os.path.abspath(root)
        self.projects_root = os.path.join(self.root, "projects")
        self.quota_file = quota_file or os.path.join(self.root, "config", "quotas.json")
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
        with self._project_lock(project):
            account = account_tree(path)
            dirs = []
            for name in sorted(os.listdir(path)):
                child = os.path.join(path, name)
                if _is_real_dir(child):
                    sub = account_tree(child)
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

        On failure (quota, name conflict, vanished source) the source
        directory is left untouched in the source project.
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

        # Phase 1: the potentially long accounting walk. No project locks are
        # held here, so other handovers targeting other projects (including
        # the same target project) can commit concurrently.
        if self.accounting_callback is not None:
            self.accounting_callback(src_dir)
        planned = account_tree(src_dir, self.per_file_callback)

        # Phase 2: short, serialised commit section.
        with self._commit_lock:
            lock_names = sorted({source, target})
            with ExitStack() as stack:
                for name in lock_names:
                    stack.enter_context(self._project_lock(name))

                # Revalidate against commit-time state, not accounting-time.
                if not _is_real_dir(src_dir):
                    err = HandoverError(
                        "directory_not_found",
                        f"目录在移交前已被移走: {directory}",
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                current = account_tree(src_dir)
                revalidated = current.inodes != planned.inodes
                planned = current

                if os.path.lexists(dst_dir):
                    err = HandoverError(
                        "name_conflict",
                        f"目标项目已存在同名目录: {directory}",
                        {"conflict_path": dst_dir},
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                src_before = account_tree(src_root)
                dst_before = account_tree(dst_root)

                # Inodes the target already owns (possibly via hard links)
                # must not be billed again.
                union_inodes = dict(dst_before.inodes)
                shared_keys = set(union_inodes).intersection(planned.inodes)
                shared_bytes = sum(planned.inodes[k] for k in shared_keys)
                union_inodes.update(planned.inodes)
                projected_usage = sum(union_inodes.values())
                delta_bytes = projected_usage - dst_before.usage_bytes

                quota = self.quotas.get(target)
                if quota is not None and projected_usage > quota:
                    err = HandoverError(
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
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                # Same volume -> atomic rename, hard links survive intact.
                try:
                    os.rename(src_dir, dst_dir)
                except OSError as exc:
                    raise HandoverError(
                        "rename_failed",
                        f"目录移动失败: {exc}",
                    ) from exc

                # Verify the post-rename reality matches the prediction.
                dst_after = account_tree(dst_root)
                if dst_after.usage_bytes != projected_usage:
                    # Best-effort rollback so the source never silently loses
                    # a directory.
                    try:
                        os.rename(dst_dir, src_dir)
                        rolled_back = True
                    except OSError:
                        rolled_back = False
                    raise HandoverError(
                        "verification_failed",
                        "移交后用量与核算结果不一致，已中止"
                        if rolled_back
                        else "移交后用量异常且回滚失败，需要人工介入",
                        {
                            "rolled_back": rolled_back,
                            "expected_bytes": projected_usage,
                            "actual_bytes": dst_after.usage_bytes,
                        },
                    )

                src_after = account_tree(src_root)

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
            }
        )
        return result
