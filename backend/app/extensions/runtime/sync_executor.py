from __future__ import annotations

import json
import logging
import os
import posixpath
import secrets
import shutil
import threading
import time
import zipfile
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from treelib import Tree

from app.core.errors import ApiError, bad_request
from app.db.session import SessionLocal
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner
from app.extensions.runtime.sync_plugin_loader import sync_sync_plugin_definitions
from app.extensions.runtime.sync_plugin_registry import SyncPluginRegistry
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_file_snapshot import SyncFileSnapshot
from app.models.sync_task import SyncTask
from app.models.sync_task_lock import SyncTaskLock
from app.services import audit
from app.services.notifications.sync_notify import send_sync_execution_notification
from app.services.openlist_client_factory import get_openlist_client

logger = logging.getLogger(__name__)


def audit_sync_run_exception(
    exc: Exception,
    *,
    task_name: str,
    task_id: int | None = None,
    actor: Any = None,
    source: str = audit.SOURCE_MANUAL,
    ip: str | None = None,
) -> None:
    """同步任务运行异常的审计兜底。

    若异常已由执行器内部审计过（打了 _sync_run_audited 标记）则不重复记录。
    """
    if bool(getattr(exc, "_sync_run_audited", False)):
        return
    try:
        message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
        audit.audit_log_standalone(
            actor=audit.actor_for_source(actor, source),
            action="sync_task.run",
            summary=f"运行同步任务「{task_name}」：失败——{message}",
            target_type="sync_task",
            target_id=task_id,
            target_name=task_name,
            source=source,
            success=False,
            error_message=message,
            ip=ip,
        )
    except Exception as e:
        logger.debug("[audit] sync_task.run 异常审计写入失败: %s", e)


EndpointType = Literal["local", "openlist", "netdisk"]


@dataclass(frozen=True, slots=True)
class FileMeta:
    is_dir: bool
    size: int
    modified_at: float


@dataclass(frozen=True, slots=True)
class Endpoint:
    type: EndpointType
    path: str


@dataclass(frozen=True, slots=True)
class Strategy:
    overwrite: bool
    one_way_delete_extras: bool
    one_way_delete_extras_delay_minutes: int
    force_refresh: bool
    concurrency: int
    request_interval_seconds: float
    openlist_copy_batch_size: int
    unzip_zip_after_sync: bool


class SyncCancelled(Exception):
    def __init__(self, message: str = "cancelled"):
        super().__init__(message)
        self.message = message


class _CancelChecker:
    def __init__(self, sync_execution_id: int):
        self.sync_execution_id = int(sync_execution_id)
        self._cancelled = False
        self._message: str | None = None
        self._last_check_ts = 0.0

    @property
    def message(self) -> str | None:
        return self._message

    def is_cancelled(self) -> bool:
        if self._cancelled:
            return True
        now_ts = _now_ts()
        if now_ts - self._last_check_ts < 0.8:
            return False
        self._last_check_ts = now_ts
        with SessionLocal() as rdb:
            row = (
                rdb.execute(
                    select(SyncExecution.cancel_requested_at, SyncExecution.cancel_message).where(SyncExecution.id == self.sync_execution_id)
                )
                .first()
            )
        if not row:
            return False
        cancel_requested_at, cancel_message = row
        if cancel_requested_at is None:
            return False
        self._cancelled = True
        self._message = str(cancel_message).strip() if cancel_message else None
        return True

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise SyncCancelled(self._message or "cancelled")


def _now_ts() -> float:
    return time.time()


def _parse_iso_ts(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _norm_rel(p: str) -> str:
    p = str(p or "").replace("\\", "/").strip()
    p = p.lstrip("/")
    if not p:
        return ""
    p = posixpath.normpath(p)
    if p == ".":
        return ""
    return p


def _join_openlist(root: str, rel: str) -> str:
    root = str(root or "").strip() or "/"
    if not root.startswith("/"):
        root = "/" + root
    root = posixpath.normpath(root)
    rel = _norm_rel(rel)
    if not rel:
        return root
    return posixpath.normpath(posixpath.join(root, rel))


def _local_sync_root() -> Path:
    backend_dir = Path(__file__).resolve().parents[3]
    return backend_dir / "data" / "sync"


def _resolve_local_path(base: Path, rel: str) -> Path:
    rel = _norm_rel(rel)
    full = (base / rel).resolve()
    base_resolved = base.resolve()
    try:
        full.relative_to(base_resolved)
    except Exception:
        raise bad_request("SYNC_LOCAL_PATH_FORBIDDEN", "本地路径不允许")
    return full


def _same_meta(a: FileMeta | None, b: FileMeta | None) -> bool:
    if a is None or b is None:
        return False
    if a.is_dir != b.is_dir:
        return False
    if a.is_dir:
        return True
    return int(a.size) == int(b.size) and int(a.modified_at) == int(b.modified_at)


def _tmp_name(name: str) -> str:
    token = secrets.token_hex(4)
    return f".{str(name)}.sync_tmp_{token}"


def _conflict_path(rel: str, ts: str) -> str:
    rel = _norm_rel(rel)
    base, ext = posixpath.splitext(rel)
    return f"{base}(conflict-{ts}){ext}"


# .iso/.ios 视为视频别名，同步到目标后统一成 .mp4
_ALIAS_VIDEO_EXTS = {".iso", ".ios"}
_ARCHIVE_EXTS_SKIP_IF_MEDIA = {".zip", ".iso", ".ios"}
_MEDIA_EXTS_FOR_ARCHIVE_SKIP = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".m4v",
    ".ts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".rmvb",
    ".rm",
    ".cas",
    ".mp3",
    ".flac",
    ".m4a",
}


def _rel_parent(rel: str) -> str:
    return posixpath.dirname(_norm_rel(rel))


def _rel_stem(rel: str) -> str:
    name = posixpath.basename(_norm_rel(rel))
    return posixpath.splitext(name)[0].strip().lower()


def _normalize_alias_video_ext(ext: str) -> str:
    e = str(ext or "").lower()
    if not e.startswith("."):
        e = f".{e}" if e else ""
    if e in _ALIAS_VIDEO_EXTS:
        return ".mp4"
    return e or ""


def _alias_media_rel(rel: str) -> str:
    """源为 .iso/.ios 时，目标相对路径改为同名 .mp4。"""
    rel = _norm_rel(rel)
    parent = posixpath.dirname(rel)
    name = posixpath.basename(rel)
    stem, ext = posixpath.splitext(name)
    new_ext = _normalize_alias_video_ext(ext)
    if new_ext == ext.lower() or not stem:
        return rel
    new_name = f"{stem}{new_ext}"
    return _norm_rel(posixpath.join(parent, new_name) if parent else new_name)


def _should_skip_archive_when_media_exists(src_rel: str, target_map: dict[str, FileMeta]) -> bool:
    """源为 .zip/.iso/.ios 且目标同目录已有同 stem 媒体时跳过。"""
    name = posixpath.basename(_norm_rel(src_rel))
    ext = posixpath.splitext(name)[1].lower()
    if ext not in _ARCHIVE_EXTS_SKIP_IF_MEDIA:
        return False
    stem = _rel_stem(src_rel)
    if not stem:
        return False
    parent = _rel_parent(src_rel)
    # 目标已有同名 .mp4（别名改写后的路径）也视为已存在
    alias_rel = _alias_media_rel(src_rel)
    if alias_rel != _norm_rel(src_rel):
        t = target_map.get(alias_rel)
        if t is not None and not t.is_dir:
            return True
    for trel, tmeta in target_map.items():
        if tmeta.is_dir:
            continue
        if _rel_parent(trel) != parent:
            continue
        if _rel_stem(trel) != stem:
            continue
        t_ext = posixpath.splitext(posixpath.basename(trel))[1].lower()
        if t_ext in _MEDIA_EXTS_FOR_ARCHIVE_SKIP or t_ext == ".mp4":
            return True
    return False


class SyncExecutor:
    def __init__(self, db: Session | None):
        self.db = db
        self._openlist_client = None

    @staticmethod
    def _read_with_session(loader):
        with SessionLocal() as db:
            return loader(db)

    @staticmethod
    def _write_with_session(writer):
        with SessionLocal() as db:
            result = writer(db)
            db.commit()
            return result

    def _get_openlist_client(self):
        if self._openlist_client is None:
            self._openlist_client = self._read_with_session(lambda db: get_openlist_client(db))
        return self._openlist_client

    def run_sync_task(
        self,
        task: SyncTask,
        *,
        log: ExecutionLog | None = None,
        strategy_override: dict[str, Any] | None = None,
        audit_actor: Any = None,
        audit_source: str = audit.SOURCE_MANUAL,
        audit_ip: str | None = None,
        audit_enabled: bool = True,
    ) -> SyncExecution:
        """运行同步任务入口：统一在成功/异常出口写入运行审计。"""
        try:
            execution = self._run_sync_task_body(
                task, log=log, strategy_override=strategy_override
            )
        except Exception as exc:
            if audit_enabled:
                try:
                    audit_sync_run_exception(
                        exc,
                        task_name=str(getattr(task, "name", "") or ""),
                        task_id=getattr(task, "id", None),
                        actor=audit_actor,
                        source=audit_source,
                        ip=audit_ip,
                    )
                    setattr(exc, "_sync_run_audited", True)
                except Exception:
                    pass
            raise
        if audit_enabled:
            self._audit_sync_run(
                task=task, execution=execution, actor=audit_actor,
                source=audit_source, ip=audit_ip,
            )
        return execution

    def _audit_sync_run(
        self,
        *,
        task: SyncTask,
        execution: SyncExecution,
        actor: Any = None,
        source: str = audit.SOURCE_MANUAL,
        ip: str | None = None,
    ) -> None:
        """写入一条同步任务运行审计（成功/中止/失败）。"""
        try:
            name = str(getattr(task, "name", "") or "")
            target_id = getattr(task, "id", None)
            act = audit.actor_for_source(actor, source)
            status = str(getattr(execution, "status", "") or "")
            message = str(getattr(execution, "message", "") or "").strip()
            run_log = getattr(execution, "run_log", None)
            success = status == "success"

            copied = deleted = failed = 0
            try:
                stats = json.loads(getattr(execution, "stats_json", None) or "{}")
                copied = int(stats.get("copied_files", 0) or 0)
                deleted = int(stats.get("deleted_files", 0) or 0)
                failed = int(stats.get("failed_files", 0) or 0)
            except Exception:
                pass

            if success:
                parts: list[str] = []
                if copied:
                    parts.append(f"复制 {copied} 个文件")
                if deleted:
                    parts.append(f"删除 {deleted} 个文件")
                if failed:
                    parts.append(f"{failed} 个失败")
                tail = ("，" + "，".join(parts)) if parts else "，无变更"
                summary = f"运行同步任务「{name}」：成功{tail}"
                error_message = None
            elif status in ("cancelled", "aborted", "stopped"):
                summary = f"运行同步任务「{name}」：已中止" + (f"——{message}" if message else "")
                error_message = None
            else:
                summary = f"运行同步任务「{name}」：失败——{message}"
                error_message = message or None

            audit.audit_log_standalone(
                actor=act,
                action="sync_task.run",
                summary=summary,
                target_type="sync_task",
                target_id=target_id,
                target_name=name,
                source=source,
                detail=run_log,
                success=success,
                error_message=error_message,
                ip=ip,
            )
        except Exception as e:  # 审计绝不影响主流程
            logger.debug("[audit] sync_task.run 审计写入失败: %s", e)

    def _run_sync_task_body(
        self,
        task: SyncTask,
        *,
        log: ExecutionLog | None = None,
        strategy_override: dict[str, Any] | None = None,
    ) -> SyncExecution:
        if not bool(getattr(task, "enabled", True)):
            raise bad_request("SYNC_TASK_DISABLED", "同步任务已禁用")

        log = log or ExecutionLog()
        log.set_stage("start")
        log.section("同步开始")
        log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
        log.line(f"任务名称: {str(getattr(task, 'name', '') or '')}")
        log.line("")

        source = Endpoint(type=str(task.source_type or "").strip(), path=str(task.source_path or "").strip())
        target = Endpoint(type=str(task.target_type or "").strip(), path=str(task.target_path or "").strip())
        if "netdisk" in {source.type, target.type}:
            # 已移除 dl302：网盘直连同步不可用，请改用 OpenList / 本地
            raise bad_request(
                "SYNC_NETDISK_UNSUPPORTED",
                "当前版本已移除 302/网盘直连同步引擎，请将源或目标改为 OpenList 或本地路径",
            )
        mode = str(getattr(task, "mode", "") or "one_way").strip() or "one_way"
        if source.type == "openlist" or target.type == "openlist":
            self._get_openlist_client()

        strategy = self._load_strategy(task, override=strategy_override)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "sync start sync_task_id=%s mode=%s source=%s:%s target=%s:%s strategy=%s override=%s",
                int(getattr(task, "id", 0) or 0),
                mode,
                source.type,
                source.path,
                target.type,
                target.path,
                json.dumps(
                    {
                        "overwrite": bool(strategy.overwrite),
                        "one_way_delete_extras": bool(strategy.one_way_delete_extras),
                        "one_way_delete_extras_delay_minutes": int(strategy.one_way_delete_extras_delay_minutes),
                        "force_refresh": bool(strategy.force_refresh),
                        "concurrency": int(strategy.concurrency),
                        "request_interval_seconds": float(strategy.request_interval_seconds),
                        "openlist_copy_batch_size": int(strategy.openlist_copy_batch_size),
                        "unzip_zip_after_sync": bool(strategy.unzip_zip_after_sync),
                    },
                    ensure_ascii=False,
                ),
                json.dumps(strategy_override or {}, ensure_ascii=False) if strategy_override else None,
            )

        task_id = int(getattr(task, "id", 0) or 0)
        lock_owner = f"{os.getpid()}:{threading.get_ident()}"
        try:
            lock_now = datetime.now()
            self._write_with_session(lambda db: db.add(SyncTaskLock(sync_task_id=task_id, locked_at=lock_now, owner=lock_owner)))
        except IntegrityError:
            raise ApiError(code="SYNC_TASK_RUNNING", message="同步任务正在执行", http_status=409, detail=str(task_id))

        def _release_lock() -> None:
            try:
                with SessionLocal() as ldb:
                    ldb.execute(delete(SyncTaskLock).where(SyncTaskLock.sync_task_id == task_id))
                    ldb.commit()
            except Exception:
                pass

        now = datetime.now()
        initial_stats: dict[str, Any] = {
            "sync_task_id": int(task_id),
            "total_files": 0,
            "done_files": 0,
            "copied_files": 0,
            "deleted_files": 0,
            "skipped_files": 0,
            "failed_files": 0,
            "recent_events": [],
        }
        execution = SyncExecution(
            sync_task_id=task_id,
            status="running",
            stage=log.stage,
            started_at=now,
            created_at=now,
            heartbeat_at=now,
        )
        execution.stats_json = json.dumps(initial_stats, ensure_ascii=False)
        try:
            def _create_execution(db: Session) -> None:
                db.add(execution)
                db.flush()
                db.expunge(execution)

            self._write_with_session(_create_execution)
        except Exception:
            _release_lock()
            raise
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("sync execution created sync_task_id=%s sync_execution_id=%s", int(task.id), int(execution.id))

        cancel_checker = _CancelChecker(int(execution.id))

        def persist_execution_state(*, stats_payload: dict[str, Any] | None = None, message: str | None = None) -> None:
            values: dict[str, Any] = {
                "stage": log.stage,
                "heartbeat_at": datetime.now(),
                "run_log": log.render(),
            }
            if stats_payload is not None:
                values["stats_json"] = json.dumps(stats_payload, ensure_ascii=False)
            if message is not None:
                values["message"] = str(message)
            with SessionLocal() as w:
                w.execute(update(SyncExecution).where(SyncExecution.id == int(execution.id)).values(**values))
                w.commit()

        try:
            persist_execution_state(stats_payload=initial_stats)
            cancel_checker.raise_if_cancelled()
            log.set_stage("scan")
            log.section("扫描文件")
            persist_execution_state(stats_payload=initial_stats)

            if target.type == "openlist":
                try:
                    client = self._get_openlist_client()
                    log.line(f"确保目标目录存在: {_join_openlist(target.path, '')}")
                    self._ensure_openlist_abs_dir(client, target.path, log=log)
                    persist_execution_state(stats_payload=initial_stats)
                except Exception as e:
                    log.line(f"目标目录创建失败: type=openlist path={target.path} err={str(e).strip() or type(e).__name__}")
                    persist_execution_state(stats_payload=initial_stats)
            if mode == "two_way" and source.type == "openlist":
                try:
                    client = self._get_openlist_client()
                    log.line(f"确保源目录存在: {_join_openlist(source.path, '')}")
                    self._ensure_openlist_abs_dir(client, source.path, log=log)
                    persist_execution_state(stats_payload=initial_stats)
                except Exception as e:
                    log.line(f"源目录创建失败: type=openlist path={source.path} err={str(e).strip() or type(e).__name__}")
                    persist_execution_state(stats_payload=initial_stats)

            try:
                log.line(f"扫描源端: type={source.type} path={source.path}")
                persist_execution_state(stats_payload=initial_stats)
                source_map = self._scan_endpoint(source, strategy=strategy, cancel_checker=cancel_checker)
            except Exception as e:
                log.line(f"扫描源端失败: type={source.type} path={source.path} err={str(e).strip() or type(e).__name__}")
                persist_execution_state(stats_payload=initial_stats)
                raise
            try:
                log.line(f"扫描目标端: type={target.type} path={target.path}")
                persist_execution_state(stats_payload=initial_stats)
                target_map = self._scan_endpoint(target, strategy=strategy, cancel_checker=cancel_checker)
            except Exception as e:
                log.line(f"扫描目标端失败: type={target.type} path={target.path} err={str(e).strip() or type(e).__name__}")
                persist_execution_state(stats_payload=initial_stats)
                raise

            log.line(f"源: {len(source_map)} 项")
            log.line(f"目标: {len(target_map)} 项")
            persist_execution_state(stats_payload=initial_stats)

            log.set_stage("diff")
            log.section("生成差异")
            persist_execution_state(stats_payload=initial_stats)

            actions = self._build_actions(
                source=source,
                target=target,
                mode=mode,
                strategy=strategy,
                source_map=source_map,
                target_map=target_map,
                sync_task_id=int(task.id),
            )

            log.line(f"动作数: {len(actions)}")
            persist_execution_state(stats_payload=initial_stats)
            for a in actions:
                try:
                    if str(a.get("kind") or "") != "copy":
                        continue
                    src_ep = a.get("src")
                    if not isinstance(src_ep, Endpoint):
                        continue
                    src_rel = _norm_rel(str(a.get("src_rel") or ""))
                    meta = None
                    if src_ep == source:
                        meta = source_map.get(src_rel)
                    elif src_ep == target:
                        meta = target_map.get(src_rel)
                    if meta is None or meta.is_dir:
                        continue
                    a["_size"] = int(meta.size)
                except Exception:
                    continue
            if logger.isEnabledFor(logging.DEBUG):
                head = []
                for a in actions[:10]:
                    try:
                        src: Endpoint | None = a.get("src") if isinstance(a.get("src"), Endpoint) else None
                        dst: Endpoint | None = a.get("dst") if isinstance(a.get("dst"), Endpoint) else None
                        head.append(
                            {
                                "kind": str(a.get("kind") or ""),
                                "src": f"{src.type}:{src.path}" if src else None,
                                "dst": f"{dst.type}:{dst.path}" if dst else None,
                                "src_rel": str(a.get("src_rel") or ""),
                                "dst_rel": str(a.get("dst_rel") or ""),
                                "dst_exists": bool(a.get("dst_exists")) if a.get("dst_exists") is not None else None,
                                "conflict": bool(a.get("conflict")) if a.get("conflict") is not None else None,
                            }
                        )
                    except Exception:
                        continue
                logger.debug(
                    "sync actions built sync_execution_id=%s total=%s head=%s",
                    int(execution.id),
                    len(actions),
                    json.dumps(head, ensure_ascii=False),
                )

            log.set_stage("apply")
            log.section("执行同步")

            max_events = 500
            def display_path(ep: Endpoint, rel: str) -> str:
                rel = _norm_rel(rel)
                if ep.type == "openlist":
                    return _join_openlist(ep.path, rel)
                base = _norm_rel(ep.path)
                if base:
                    return posixpath.normpath(posixpath.join("data/sync", base, rel))
                return posixpath.normpath(posixpath.join("data/sync", rel))

            file_rows: dict[str, dict[str, Any]] = {}
            if mode == "one_way":
                for rel, meta in source_map.items():
                    if meta.is_dir:
                        continue
                    p = display_path(target, rel)
                    if not p:
                        continue
                    tmeta = target_map.get(rel)
                    status = "pending"
                    message = None
                    if tmeta is not None and not tmeta.is_dir:
                        if not strategy.overwrite:
                            status = "skipped"
                            message = "exists"
                        elif _same_meta(meta, tmeta):
                            status = "skipped"
                            message = "up_to_date"
                    file_rows[p] = {"action": "copy", "size": int(meta.size), "status": status, "message": message}

                if strategy.one_way_delete_extras:
                    for rel, meta in target_map.items():
                        if meta.is_dir:
                            continue
                        if rel in source_map:
                            continue
                        p = display_path(target, rel)
                        if not p:
                            continue
                        file_rows[p] = {"action": "delete", "size": int(meta.size), "status": "pending", "message": None}
            else:
                for a in actions:
                    kind = str(a.get("kind") or "")
                    if kind not in {"copy", "delete"}:
                        continue
                    dst: Endpoint = a["dst"]
                    dst_rel = str(a.get("dst_rel") or "")
                    p = display_path(dst, dst_rel)
                    if not p:
                        continue
                    action = "copy" if kind == "copy" else "delete"
                    size = None
                    if kind == "copy":
                        src: Endpoint = a["src"]
                        src_rel = _norm_rel(str(a.get("src_rel") or ""))
                        meta = None
                        if src == source:
                            meta = source_map.get(src_rel)
                        elif src == target:
                            meta = target_map.get(src_rel)
                        if meta and not meta.is_dir:
                            size = int(meta.size)
                    if p not in file_rows:
                        file_rows[p] = {"action": action, "size": size, "status": "pending", "message": None}

            init_done = int(sum(1 for v in file_rows.values() if str(v.get("status")) in {"success", "skipped", "failed"}))
            init_skipped = int(sum(1 for v in file_rows.values() if str(v.get("status")) == "skipped"))
            stats: dict[str, Any] = {
                "total_files": int(len(file_rows)),
                "done_files": init_done,
                "copied_files": 0,
                "deleted_files": 0,
                "skipped_files": init_skipped,
                "failed_files": 0,
                "recent_events": [],
            }

            if file_rows and execution.id:
                now = datetime.now()
                def _persist_initial_rows(db: Session) -> None:
                    db.execute(delete(SyncExecutionFile).where(SyncExecutionFile.sync_execution_id == int(execution.id)))
                    db.add_all(
                        [
                            SyncExecutionFile(
                                sync_execution_id=int(execution.id),
                                path=str(p),
                                action=str(v.get("action") or "copy"),
                                status=str(v.get("status") or "pending"),
                                size=v.get("size"),
                                message=v.get("message"),
                                created_at=now,
                                updated_at=now,
                            )
                            for p, v in file_rows.items()
                        ]
                    )

                self._write_with_session(_persist_initial_rows)

            last_persist = 0.0
            pending_file_updates: dict[str, dict[str, Any]] = {}

            def persist(force: bool = False) -> None:
                nonlocal last_persist
                now_ts = _now_ts()
                if not force and now_ts - last_persist < 0.8:
                    return
                last_persist = now_ts
                updates = list(pending_file_updates.items())
                pending_file_updates.clear()
                if len(updates) > 200:
                    keep = updates[200:]
                    for k, v in keep:
                        pending_file_updates[k] = v
                    updates = updates[:200]
                with SessionLocal() as w:
                    w.execute(
                        update(SyncExecution)
                        .where(SyncExecution.id == int(execution.id))
                        .values(
                            stage=log.stage,
                            heartbeat_at=datetime.now(),
                            stats_json=json.dumps(stats, ensure_ascii=False),
                            run_log=log.render(),
                        )
                    )
                    for p, payload in updates:
                        w.execute(
                            update(SyncExecutionFile)
                            .where(SyncExecutionFile.sync_execution_id == int(execution.id), SyncExecutionFile.path == str(p))
                            .values(**payload)
                        )
                    w.commit()

            def update_file_row(path: str, *, action: str, status: str, size: int | None = None, message: str | None = None) -> None:
                if not path:
                    return
                payload: dict[str, Any] = {"action": str(action), "status": str(status), "updated_at": datetime.now()}
                if size is not None:
                    payload["size"] = int(size)
                if message is not None:
                    payload["message"] = str(message)
                pending_file_updates[str(path)] = payload

            def emit_progress(event: dict[str, Any] | None = None) -> None:
                payload: dict[str, Any] = {
                    "execution_id": int(execution.id),
                    "total_files": int(stats.get("total_files") or 0),
                    "done_files": int(stats.get("done_files") or 0),
                    "copied_files": int(stats.get("copied_files") or 0),
                    "deleted_files": int(stats.get("deleted_files") or 0),
                    "skipped_files": int(stats.get("skipped_files") or 0),
                    "failed_files": int(stats.get("failed_files") or 0),
                }
                if event is not None:
                    payload["event"] = event
                log.progress(payload)

            persist(True)
            emit_progress(None)

            self._apply_actions(
                actions,
                strategy=strategy,
                log=log,
                sync_execution_id=int(execution.id),
                on_event=emit_progress,
                on_persist=persist,
                max_events=max_events,
                stats=stats,
                display_path=display_path,
                on_file_update=update_file_row,
                cancel_checker=cancel_checker,
            )

            if mode == "two_way":
                log.set_stage("rescan")
                log.section("刷新快照")
                cancel_checker.raise_if_cancelled()
                source_map = self._scan_endpoint(source, strategy=strategy, cancel_checker=cancel_checker)
                target_map = self._scan_endpoint(target, strategy=strategy, cancel_checker=cancel_checker)

            self._persist_snapshots(int(task.id), source_map, target_map)

            copied_files = int(stats.get("copied_files") or 0)
            if copied_files <= 0:
                log.set_stage("sync_plugin_run")
                log.section("插件执行")
                log.line("跳过: 本次无新增同步文件")
            else:
                try:
                    def _load_plugins(db: Session):
                        sync_sync_plugin_definitions(db)
                        return SyncPluginRegistry(db).load_active_plugins()

                    plugins = self._write_with_session(_load_plugins)
                    if plugins:
                        addition = {}
                        raw_addition = getattr(task, "addition_json", None)
                        if raw_addition:
                            try:
                                parsed = json.loads(raw_addition)
                            except Exception:
                                parsed = None
                            if isinstance(parsed, dict):
                                addition = parsed

                        sync_task_data: dict[str, Any] = {
                            "uid": str(getattr(task, "uid", "") or ""),
                            "name": str(getattr(task, "name", "") or ""),
                            "enabled": bool(getattr(task, "enabled", True)),
                            "source": {"type": source.type, "path": source.path},
                            "target": {"type": target.type, "path": target.path},
                            "mode": str(mode),
                            "strategy": {
                                "overwrite": bool(strategy.overwrite),
                                "one_way_delete_extras": bool(strategy.one_way_delete_extras),
                                "one_way_delete_extras_delay_minutes": int(strategy.one_way_delete_extras_delay_minutes),
                                "force_refresh": bool(strategy.force_refresh),
                                "concurrency": int(strategy.concurrency),
                                "request_interval_seconds": float(strategy.request_interval_seconds),
                                "openlist_copy_batch_size": int(strategy.openlist_copy_batch_size),
                                "unzip_zip_after_sync": bool(strategy.unzip_zip_after_sync),
                            },
                            "addition": addition,
                            "execution_id": int(getattr(execution, "id", 0) or 0),
                            "stats": stats,
                        }

                        sync_tree = Tree()
                        sync_tree.create_node(
                            str(sync_task_data.get("name") or "sync"),
                            "root",
                            data={"type": "sync_task", "uid": sync_task_data.get("uid")},
                        )
                        file_rows_for_tree = self._read_with_session(
                            lambda db: (
                                db.execute(
                                    select(SyncExecutionFile)
                                    .where(SyncExecutionFile.sync_execution_id == int(execution.id))
                                    .order_by(SyncExecutionFile.path.asc())
                                )
                                .scalars()
                                .all()
                            )
                        )
                        for row in file_rows_for_tree[:5000]:
                            p = str(getattr(row, "path", "") or "").strip()
                            if not p:
                                continue
                            segments = [s for s in p.strip("/").split("/") if s]
                            parent = "root"
                            cur = ""
                            for seg in segments[:-1]:
                                cur = f"{cur}/{seg}" if cur else seg
                                if not sync_tree.contains(cur):
                                    sync_tree.create_node(seg, cur, parent=parent, data={"is_dir": True, "path": cur})
                                parent = cur
                            leaf_id = f"{cur}/{segments[-1]}" if segments else p
                            if not sync_tree.contains(leaf_id):
                                sync_tree.create_node(
                                    segments[-1] if segments else p,
                                    leaf_id,
                                    parent=parent,
                                    data={
                                        "path": p,
                                        "action": getattr(row, "action", None),
                                        "status": getattr(row, "status", None),
                                        "size": getattr(row, "size", None),
                                        "message": getattr(row, "message", None),
                                        "is_dir": False,
                                    },
                                )

                        log.set_stage("sync_plugin_task_before")
                        log.section("插件前置")
                        updated_list = PluginHookRunner.task_before(plugins, [sync_task_data], None, emit_line=log.line)
                        sync_task_data = updated_list[0] if updated_list else sync_task_data

                        log.set_stage("sync_plugin_run")
                        log.section("插件执行")
                        sync_task_data = PluginHookRunner.run(plugins, sync_task_data, None, sync_tree, emit_line=log.line)

                        log.set_stage("sync_plugin_task_after")
                        log.section("插件收尾")
                        PluginHookRunner.task_after(plugins, [sync_task_data], None, emit_line=log.line)
                except Exception as e:
                    log.set_stage("sync_plugin_error")
                    log.section("插件异常")
                    log.line(str(e).strip() or type(e).__name__)

            execution.status = "success"
            execution.finished_at = datetime.now()
            execution.stage = log.stage
            execution.stats_json = json.dumps(stats, ensure_ascii=False)
            execution.run_log = log.render()
            execution.message = "success"
            execution.heartbeat_at = datetime.now()
            self._write_with_session(lambda db: db.merge(execution))
            _release_lock()
            self._write_with_session(lambda db: send_sync_execution_notification(db, db.get(SyncTask, task_id), db.get(SyncExecution, int(execution.id))))
            log.section("同步完成")
            return execution
        except SyncCancelled as exc:
            message = str(getattr(exc, "message", None) or str(exc) or "cancelled").strip() or "cancelled"
            log.set_stage("aborted")
            log.section("已停止")
            log.line(message)

            with SessionLocal() as w:
                w.execute(
                    update(SyncExecutionFile)
                    .where(
                        SyncExecutionFile.sync_execution_id == int(execution.id),
                        SyncExecutionFile.status.in_(["pending", "syncing"]),
                    )
                    .values(status="aborted", message="aborted", updated_at=datetime.now())
                )
                w.commit()

            execution.status = "aborted"
            execution.finished_at = datetime.now()
            execution.stage = log.stage
            execution.run_log = log.render()
            execution.message = f"aborted: {message}"
            execution.heartbeat_at = datetime.now()
            self._write_with_session(lambda db: db.merge(execution))
            _release_lock()
            return execution
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.set_stage("error")
            log.section("异常")
            log.line(message)

            execution.status = "failed"
            execution.finished_at = datetime.now()
            execution.stage = log.stage
            execution.stats_json = json.dumps({}, ensure_ascii=False)
            execution.run_log = log.render()
            execution.message = message
            execution.heartbeat_at = datetime.now()
            self._write_with_session(lambda db: db.merge(execution))
            _release_lock()
            self._write_with_session(lambda db: send_sync_execution_notification(db, db.get(SyncTask, task_id), db.get(SyncExecution, int(execution.id))))
            raise

    def _load_strategy(self, task: SyncTask, *, override: dict[str, Any] | None) -> Strategy:
        base: dict[str, Any] = {}
        raw = getattr(task, "strategy_json", None)
        if raw:
            try:
                base = json.loads(raw)
            except Exception:
                base = {}
        if override:
            base = {**base, **override}

        def _b(name: str, default: bool) -> bool:
            return bool(base.get(name, default))

        def _i(name: str, default: int, lo: int, hi: int) -> int:
            v = base.get(name, default)
            try:
                v = int(v)
            except Exception:
                v = default
            return max(lo, min(hi, v))

        def _f(name: str, default: float, lo: float, hi: float) -> float:
            v = base.get(name, default)
            try:
                v = float(v)
            except Exception:
                v = default
            return max(lo, min(hi, v))

        delay_raw = _i("one_way_delete_extras_delay_minutes", 5, 0, 30)
        # 仅允许 0 或 5 的倍数，非法值向下取整到合法档位；开启删除且未显式配置时默认 5 分钟
        delay_minutes = 0 if delay_raw <= 0 else min(30, max(5, (delay_raw // 5) * 5))
        if _b("one_way_delete_extras", False) and "one_way_delete_extras_delay_minutes" not in base:
            delay_minutes = 5
        return Strategy(
            overwrite=_b("overwrite", False),
            one_way_delete_extras=_b("one_way_delete_extras", False),
            one_way_delete_extras_delay_minutes=delay_minutes,
            force_refresh=_b("force_refresh", False),
            concurrency=_i("concurrency", 4, 1, 32),
            request_interval_seconds=_f("request_interval_seconds", 0.0, 0.0, 5.0),
            openlist_copy_batch_size=_i("openlist_copy_batch_size", 200, 1, 5000),
            unzip_zip_after_sync=_b("unzip_zip_after_sync", True),
        )

    def _scan_endpoint(self, endpoint: Endpoint, *, strategy: Strategy, cancel_checker: _CancelChecker | None = None) -> dict[str, FileMeta]:
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()
        if endpoint.type == "openlist":
            client = self._get_openlist_client()
            return self._scan_openlist(
                client,
                endpoint.path,
                refresh=strategy.force_refresh,
                interval=strategy.request_interval_seconds,
                cancel_checker=cancel_checker,
            )
        if endpoint.type == "local":
            root = _local_sync_root()
            root.mkdir(parents=True, exist_ok=True)
            base = _resolve_local_path(root, endpoint.path)
            return self._scan_local(base, cancel_checker=cancel_checker)
        raise bad_request("SYNC_ENDPOINT_INVALID", "无效的同步端点类型")

    def _scan_openlist(
        self,
        client,
        root_path: str,
        *,
        refresh: bool,
        interval: float,
        cancel_checker: _CancelChecker | None,
    ) -> dict[str, FileMeta]:
        root_path = str(root_path or "").strip() or "/"
        root_path = "/" + root_path.lstrip("/")
        root_path = posixpath.normpath(root_path)

        out: dict[str, FileMeta] = {"": FileMeta(is_dir=True, size=0, modified_at=0.0)}
        stack: list[tuple[str, str]] = [(root_path, "")]
        while stack:
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            abs_dir, rel_dir = stack.pop()
            page = 1
            per_page = 100
            total = None
            while True:
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                if interval > 0:
                    time.sleep(interval)
                try:
                    resp = client.fs_list(abs_dir, refresh=refresh, page=page, per_page=per_page)
                except Exception as exc:
                    api_code = getattr(exc, "api_code", None)
                    api_message = str(getattr(exc, "api_message", "") or "").strip()
                    text = (api_message or str(exc) or "").lower()
                    if str(api_code) in {"404", "500"} and ("object not found" in text or "failed get dir" in text):
                        raise bad_request("SYNC_OPENLIST_DIR_NOT_FOUND", f"OpenList 目录不存在: {abs_dir}") from exc
                    raise
                data = resp.get("data") if isinstance(resp, dict) else None
                content = []
                if isinstance(data, dict):
                    content = data.get("content") or data.get("items") or []
                    total = data.get("total") if total is None else total
                if not isinstance(content, list):
                    content = []
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "sync scan(openlist) dir=%s rel=%s page=%s per_page=%s refresh=%s items=%s total=%s",
                        abs_dir,
                        rel_dir,
                        page,
                        per_page,
                        bool(refresh),
                        len(content),
                        total,
                    )
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "").strip()
                    if not name:
                        continue
                    is_dir = bool(item.get("is_dir") or item.get("isDir") or False)
                    size = int(item.get("size") or 0)
                    modified_at = _parse_iso_ts(
                        item.get("modified")
                        or item.get("updated")
                        or item.get("updated_at")
                        or item.get("updatedAt")
                        or item.get("created")
                        or item.get("created_at")
                        or item.get("createdAt")
                    )
                    rel = _norm_rel(posixpath.join(rel_dir, name))
                    out[rel] = FileMeta(is_dir=is_dir, size=size, modified_at=modified_at)
                    if is_dir:
                        stack.append((_join_openlist(abs_dir, name), rel))
                if total is None:
                    break
                try:
                    if page * per_page >= int(total):
                        break
                except Exception:
                    break
                page += 1
        return out

    def _scan_local(self, base: Path, *, cancel_checker: _CancelChecker | None) -> dict[str, FileMeta]:
        if not base.exists():
            return {"": FileMeta(is_dir=True, size=0, modified_at=0.0)}
        if not base.is_dir():
            raise bad_request("SYNC_LOCAL_PATH_INVALID", "本地路径必须是目录")
        out: dict[str, FileMeta] = {"": FileMeta(is_dir=True, size=0, modified_at=base.stat().st_mtime)}
        for root, dirs, files in os.walk(base):
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            root_p = Path(root)
            rel_root = _norm_rel(root_p.relative_to(base).as_posix())
            for d in dirs:
                p = root_p / d
                rel = _norm_rel(posixpath.join(rel_root, d))
                try:
                    st = p.stat()
                    out[rel] = FileMeta(is_dir=True, size=0, modified_at=st.st_mtime)
                except Exception:
                    out[rel] = FileMeta(is_dir=True, size=0, modified_at=0.0)
            for f in files:
                p = root_p / f
                rel = _norm_rel(posixpath.join(rel_root, f))
                try:
                    st = p.stat()
                    out[rel] = FileMeta(is_dir=False, size=int(st.st_size), modified_at=float(st.st_mtime))
                except Exception:
                    out[rel] = FileMeta(is_dir=False, size=0, modified_at=0.0)
        return out

    def _load_baseline(self, sync_task_id: int) -> tuple[dict[str, FileMeta], dict[str, FileMeta]]:
        rows = self._read_with_session(
            lambda db: db.execute(select(SyncFileSnapshot).where(SyncFileSnapshot.sync_task_id == sync_task_id)).scalars().all()
        )
        src: dict[str, FileMeta] = {}
        dst: dict[str, FileMeta] = {}
        for row in rows:
            side = str(getattr(row, "side", "") or "").strip()
            rel = _norm_rel(getattr(row, "rel_path", "") or "")
            meta = FileMeta(
                is_dir=bool(getattr(row, "is_dir", False)),
                size=int(getattr(row, "size", 0) or 0),
                modified_at=float(getattr(row, "modified_at", 0.0) or 0.0),
            )
            if side == "source":
                src[rel] = meta
            elif side == "target":
                dst[rel] = meta
        return src, dst

    def _build_actions(
        self,
        *,
        source: Endpoint,
        target: Endpoint,
        mode: str,
        strategy: Strategy,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
        sync_task_id: int,
    ) -> list[dict[str, Any]]:
        mode = str(mode or "one_way").strip() or "one_way"
        if mode not in ("one_way", "two_way"):
            raise bad_request("SYNC_MODE_INVALID", "无效的同步模式")

        if mode == "one_way":
            return self._build_one_way_actions(source, target, strategy, source_map, target_map)
        return self._build_two_way_actions(sync_task_id, source, target, source_map, target_map)

    def _build_one_way_actions(
        self,
        source: Endpoint,
        target: Endpoint,
        strategy: Strategy,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
    ) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        for rel, meta in source_map.items():
            if meta.is_dir:
                continue
            # zip/iso：目标已有同名媒体则跳过；iso/ios 目标路径改写为 .mp4
            dst_rel = _alias_media_rel(rel)
            if _should_skip_archive_when_media_exists(rel, target_map):
                # 已有 mp4 时仍清理目标残留的 .iso/.ios
                if str(rel).lower().endswith((".iso", ".ios")):
                    actions.append(
                        {
                            "kind": "alias_rename",
                            "dst": target,
                            "src_rel": rel,
                            "dst_rel": dst_rel,
                        }
                    )
                continue
            tmeta = target_map.get(dst_rel)
            # 目标已有同名 .iso 但还没有 .mp4：优先本地改后缀，避免重复下载
            tmeta_iso = target_map.get(rel)
            if (
                (tmeta is None or tmeta.is_dir)
                and tmeta_iso is not None
                and not tmeta_iso.is_dir
                and str(rel).lower().endswith((".iso", ".ios"))
                and dst_rel != rel
            ):
                actions.append(
                    {
                        "kind": "alias_rename",
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": dst_rel,
                    }
                )
                continue
            if tmeta is None or tmeta.is_dir:
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": dst_rel,
                        "dst_exists": False,
                    }
                )
                continue
            if not strategy.overwrite:
                if str(rel).lower().endswith((".iso", ".ios")):
                    actions.append(
                        {
                            "kind": "alias_rename",
                            "dst": target,
                            "src_rel": rel,
                            "dst_rel": dst_rel,
                        }
                    )
                continue
            if not _same_meta(meta, tmeta):
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": dst_rel,
                        "dst_exists": True,
                    }
                )
        if strategy.one_way_delete_extras:
            # 源侧 iso 对应目标 mp4 时，不要把目标 mp4 当成多余删除
            source_covered: set[str] = set()
            for srel in source_map.keys():
                if source_map[srel].is_dir:
                    continue
                source_covered.add(_norm_rel(srel))
                source_covered.add(_alias_media_rel(srel))
            for rel, meta in target_map.items():
                if meta.is_dir:
                    continue
                if _norm_rel(rel) not in source_covered:
                    actions.append({"kind": "delete", "dst": target, "dst_rel": rel})
        return actions

    def _build_two_way_actions(
        self,
        sync_task_id: int,
        source: Endpoint,
        target: Endpoint,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
    ) -> list[dict[str, Any]]:
        base_src, base_dst = self._load_baseline(int(sync_task_id))
        actions: list[dict[str, Any]] = []
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        if not base_src and not base_dst:
            rels = {rel for rel, meta in source_map.items() if not meta.is_dir} | {
                rel for rel, meta in target_map.items() if not meta.is_dir
            }
            for rel in sorted(rels):
                s_meta = source_map.get(rel)
                t_meta = target_map.get(rel)
                if s_meta is None and t_meta is None:
                    continue
                if s_meta is not None and (t_meta is None or t_meta.is_dir):
                    actions.append(
                        {
                            "kind": "copy",
                            "src": source,
                            "dst": target,
                            "src_rel": rel,
                            "dst_rel": rel,
                            "dst_exists": False,
                        }
                    )
                    continue
                if t_meta is not None and (s_meta is None or s_meta.is_dir):
                    actions.append(
                        {
                            "kind": "copy",
                            "src": target,
                            "dst": source,
                            "src_rel": rel,
                            "dst_rel": rel,
                            "dst_exists": False,
                        }
                    )
                    continue
                if _same_meta(s_meta, t_meta):
                    continue
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": _conflict_path(rel, ts),
                        "conflict": True,
                        "dst_exists": bool(target_map.get(_conflict_path(rel, ts)) and not target_map.get(_conflict_path(rel, ts)).is_dir),
                    }
                )
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": _conflict_path(rel, ts),
                        "conflict": True,
                        "dst_exists": bool(source_map.get(_conflict_path(rel, ts)) and not source_map.get(_conflict_path(rel, ts)).is_dir),
                    }
                )
            return actions

        changed_src = {
            rel for rel, meta in source_map.items() if not meta.is_dir and not _same_meta(meta, base_src.get(rel))
        }
        changed_dst = {
            rel for rel, meta in target_map.items() if not meta.is_dir and not _same_meta(meta, base_dst.get(rel))
        }

        for rel in sorted(changed_src | changed_dst):
            in_src = rel in changed_src
            in_dst = rel in changed_dst
            if in_src and in_dst:
                conflict_rel = _conflict_path(rel, ts)
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": conflict_rel,
                        "conflict": True,
                        "dst_exists": bool(target_map.get(conflict_rel) and not target_map.get(conflict_rel).is_dir),
                    }
                )
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": conflict_rel,
                        "conflict": True,
                        "dst_exists": bool(source_map.get(conflict_rel) and not source_map.get(conflict_rel).is_dir),
                    }
                )
                continue
            if in_src:
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": rel,
                        "dst_exists": bool(target_map.get(rel) and not target_map.get(rel).is_dir),
                    }
                )
            if in_dst:
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": rel,
                        "dst_exists": bool(source_map.get(rel) and not source_map.get(rel).is_dir),
                    }
                )
        return actions

    def _apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        sync_execution_id: int,
        stats: dict[str, Any],
        max_events: int,
        on_event: Callable[[dict[str, Any] | None], None],
        on_persist: Callable[[bool], None],
        display_path: Callable[[Endpoint, str], str],
        on_file_update: Callable[..., None],
        cancel_checker: _CancelChecker | None,
        force_immediate_delete: bool = False,
    ) -> None:
        if not actions:
            return

        copy_actions = [a for a in actions if a.get("kind") == "copy"]
        delete_actions = [a for a in actions if a.get("kind") == "delete"]
        alias_rename_actions = [a for a in actions if a.get("kind") == "alias_rename"]
        other_actions = [a for a in actions if a.get("kind") not in {"copy", "delete", "alias_rename"}]

        finished: set[str] = set()

        def _append_event(action: str, status: str, path: str, *, size: int | None = None, message: str | None = None) -> dict[str, Any]:
            evt: dict[str, Any] = {
                "ts": datetime.now().isoformat(),
                "action": str(action),
                "status": str(status),
                "path": str(path),
            }
            if size is not None:
                evt["size"] = int(size)
            if message:
                evt["message"] = str(message)

            if sync_execution_id and path:
                on_file_update(path, action=str(action), status=str(status), size=size, message=(str(message) if message else None))

            terminal = status in {"success", "skipped", "failed"}
            if terminal and path and path not in finished:
                finished.add(path)
                stats["done_files"] = int(stats.get("done_files") or 0) + 1
                if status == "success":
                    if action == "copy":
                        stats["copied_files"] = int(stats.get("copied_files") or 0) + 1
                    elif action == "delete":
                        stats["deleted_files"] = int(stats.get("deleted_files") or 0) + 1
                    elif action == "unzip":
                        stats["unzipped_files"] = int(stats.get("unzipped_files") or 0) + 1
                elif status == "skipped":
                    stats["skipped_files"] = int(stats.get("skipped_files") or 0) + 1
                else:
                    stats["failed_files"] = int(stats.get("failed_files") or 0) + 1

            recent = stats.get("recent_events")
            if not isinstance(recent, list):
                recent = []
                stats["recent_events"] = recent
            recent.append(evt)
            if len(recent) > int(max_events):
                del recent[: len(recent) - int(max_events)]

            if terminal:
                if status == "success":
                    log.line(f"[ok] {action} {path}")
                elif status == "skipped":
                    log.line(f"[skip] {action} {path}")
                else:
                    log.line(f"[fail] {action} {path}{(': ' + message) if message else ''}")

            on_event(evt)
            on_persist(False)
            return evt

        def flush_now() -> None:
            on_persist(True)

        def _dispatch(batch: list[dict[str, Any]]) -> None:
            if not batch:
                return
            local_actions: list[dict[str, Any]] = []
            server_actions: list[dict[str, Any]] = []
            for a in batch:
                src = a.get("src")
                dst = a.get("dst")
                if a.get("kind") == "delete":
                    if isinstance(dst, Endpoint) and dst.type == "openlist":
                        server_actions.append(a)
                    else:
                        local_actions.append(a)
                    continue
                if a.get("kind") == "copy":
                    src_rel = str(a.get("src_rel") or "")
                    dst_rel = str(a.get("dst_rel") or "")
                    if (
                        isinstance(src, Endpoint)
                        and isinstance(dst, Endpoint)
                        and src.type == "openlist"
                        and dst.type == "openlist"
                        and _norm_rel(src_rel) == _norm_rel(dst_rel)
                    ):
                        server_actions.append(a)
                    else:
                        local_actions.append(a)
                    continue
            if server_actions:
                self._apply_server_actions(
                    server_actions,
                    strategy=strategy,
                    log=log,
                    push_event=_append_event,
                    flush_now=flush_now,
                    cancel_checker=cancel_checker,
                )
            if local_actions:
                self._apply_local_actions(
                    local_actions,
                    strategy=strategy,
                    log=log,
                    push_event=_append_event,
                    display_path=display_path,
                    flush_now=flush_now,
                    cancel_checker=cancel_checker,
                )

        cancelled_exc: SyncCancelled | None = None

        try:
            # 1) 先复制
            _dispatch(copy_actions + other_actions)

            # 2) 单向删除多余：延时>0 时落盘并由独立调度触发，避免占用同步进程。
            # force_immediate_delete=True 用于延时任务到期执行，禁止再次进入调度分支。
            if delete_actions:
                delay_min = 0 if force_immediate_delete else int(getattr(strategy, "one_way_delete_extras_delay_minutes", 5) or 0)
                if delay_min > 0:
                    from app.services.deferred_sync_delete import schedule_deferred_sync_deletes

                    log.set_stage("delete_scheduled")
                    log.section("删除多余文件延时（独立任务）")
                    log.line(f"已调度：{delay_min} 分钟后删除 {len(delete_actions)} 项多余文件")
                    job = schedule_deferred_sync_deletes(
                        sync_task_id=int(stats.get("sync_task_id") or 0),
                        execution_id=int(sync_execution_id or 0),
                        delay_minutes=delay_min,
                        actions=delete_actions,
                        strategy={
                            "overwrite": bool(strategy.overwrite),
                            "one_way_delete_extras": True,
                            "one_way_delete_extras_delay_minutes": int(delay_min),
                            "force_refresh": bool(strategy.force_refresh),
                            "concurrency": int(strategy.concurrency),
                            "request_interval_seconds": float(strategy.request_interval_seconds),
                            "openlist_copy_batch_size": int(strategy.openlist_copy_batch_size),
                            "unzip_zip_after_sync": bool(strategy.unzip_zip_after_sync),
                        },
                    )
                    if job:
                        stats["deferred_delete_job_id"] = str(job.get("id") or "")
                        stats["deferred_delete_run_at"] = str(job.get("run_at") or "")
                        stats["deferred_delete_status"] = "scheduled"
                        stats["deferred_delete_count"] = len(delete_actions)
                    on_persist(True)
                else:
                    _dispatch(delete_actions)
        except SyncCancelled as exc:
            cancelled_exc = exc
            log.line(f"复制阶段已取消，继续收尾 ZIP：{exc.message or 'cancelled'}")

        # 3) 本次已下载 + 目标目录已存在的 zip：解压 → 按前缀重命名 → 删 zip
        # 即使中途取消也必须执行（收尾阶段不再响应取消）
        if bool(getattr(strategy, "unzip_zip_after_sync", True)):
            zip_targets = self._collect_zip_targets_for_unzip(copy_actions)
            if zip_targets:
                log.set_stage("unzip_zip")
                log.section("解压同步的 ZIP" + ("（取消后收尾）" if cancelled_exc is not None else ""))
                self._unzip_synced_zips(
                    zip_targets,
                    strategy=strategy,
                    log=log,
                    push_event=_append_event,
                    display_path=display_path,
                    cancel_checker=None if cancelled_exc is not None else cancel_checker,
                )

        # 4) .iso/.ios → .mp4（含本次复制 + 历史残留改名；取消后同样收尾）
        alias_targets = [
            a
            for a in copy_actions
            if isinstance(a.get("dst"), Endpoint)
            and (
                str(a.get("src_rel") or "").lower().endswith((".iso", ".ios"))
                or str(a.get("dst_rel") or "").lower().endswith((".iso", ".ios"))
            )
        ]
        alias_targets.extend(alias_rename_actions)
        if alias_targets:
            log.set_stage("rename_alias_ext")
            log.section("规范化 .iso/.ios → .mp4" + ("（取消后收尾）" if cancelled_exc is not None else ""))
            self._rename_alias_video_exts(
                alias_targets,
                strategy=strategy,
                log=log,
                push_event=_append_event,
                display_path=display_path,
            )

        on_persist(True)
        if cancelled_exc is not None:
            raise cancelled_exc

    def _apply_server_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[[str, str, str], dict[str, Any]],
        flush_now: Callable[[], None],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        client = self._get_openlist_client()

        copy_groups: dict[str, dict[str, Any]] = {}
        delete_groups: dict[str, list[str]] = {}

        for a in actions:
            kind = a.get("kind")
            if kind == "copy":
                src: Endpoint = a["src"]
                dst: Endpoint = a["dst"]
                src_rel = str(a.get("src_rel") or "")
                dst_rel = str(a.get("dst_rel") or "")
                src_abs = _join_openlist(src.path, src_rel)
                dst_abs = _join_openlist(dst.path, dst_rel)
                src_dir = posixpath.dirname(src_abs) or "/"
                name = posixpath.basename(src_abs)
                dst_dir = posixpath.dirname(dst_abs) or "/"
                key = f"{src_dir} -> {dst_dir}"
                group = copy_groups.get(key)
                if group is None:
                    group = {"src_dir": src_dir, "dst_dir": dst_dir, "names": []}
                    copy_groups[key] = group
                group["names"].append(name)
            elif kind == "delete":
                dst: Endpoint = a["dst"]
                dst_rel = str(a.get("dst_rel") or "")
                dst_abs = _join_openlist(dst.path, dst_rel)
                dst_dir = posixpath.dirname(dst_abs) or "/"
                name = posixpath.basename(dst_abs)
                delete_groups.setdefault(dst_dir, []).append(name)

        for group in copy_groups.values():
            names: list[str] = list(group["names"])
            for i in range(0, len(names), strategy.openlist_copy_batch_size):
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                batch = names[i : i + strategy.openlist_copy_batch_size]
                batch_paths = [posixpath.normpath(posixpath.join(group["dst_dir"], str(name))) for name in batch]
                if strategy.request_interval_seconds > 0:
                    time.sleep(strategy.request_interval_seconds)
                self._ensure_openlist_abs_dir(client, str(group["dst_dir"]), log=log)
                for p in batch_paths:
                    push_event("copy", "syncing", p)
                flush_now()
                try:
                    log.line(f"openlist fs_copy: src_dir={group['src_dir']} dst_dir={group['dst_dir']} count={len(batch)}")
                    resp = client.fs_copy(
                        group["src_dir"],
                        group["dst_dir"],
                        batch,
                        overwrite=strategy.overwrite,
                        skip_existing=not strategy.overwrite,
                        merge=False,
                    )
                    tasks = []
                    data = resp.get("data") if isinstance(resp, dict) else None
                    if isinstance(data, dict):
                        tasks = data.get("tasks") or []
                    if isinstance(tasks, list) and tasks:
                        tid_to_path: dict[str, str] = {}
                        done_paths: set[str] = set()
                        name_to_paths: dict[str, list[str]] = {}
                        for bp in batch_paths:
                            name_to_paths.setdefault(posixpath.basename(bp), []).append(bp)
                        for idx, t in enumerate(tasks):
                            if not isinstance(t, dict):
                                continue
                            tid = str(t.get("id") or "").strip()
                            if not tid:
                                continue
                            mapped = None
                            if len(tasks) == len(batch_paths) and idx < len(batch_paths):
                                mapped = batch_paths[idx]
                            else:
                                tname = str(t.get("name") or "").strip()
                                cand = posixpath.basename(tname) if tname else ""
                                options = name_to_paths.get(cand) if cand else None
                                if options and len(options) == 1:
                                    mapped = options[0]
                            if mapped:
                                tid_to_path[tid] = mapped

                        def _emit_terminal(tid: str, data: dict[str, Any]) -> None:
                            path = tid_to_path.get(str(tid))
                            if not path or path in done_paths:
                                return
                            done_paths.add(path)
                            state_raw: Any = data.get("state") if "state" in data else data.get("State")
                            state = str(state_raw or "").strip().lower()
                            status_raw: Any = data.get("status") if "status" in data else data.get("Status")
                            status_text = str(status_raw or "").strip().lower()
                            err_raw: Any = data.get("error") if "error" in data else data.get("Error")
                            err = str(err_raw or "").strip()
                            failed = False
                            if err:
                                failed = True
                            if not failed and ("fail" in status_text or "error" in status_text):
                                failed = True
                            if not failed:
                                try:
                                    sv = int(state) if state.isdigit() else None
                                except Exception:
                                    sv = None
                                if sv is not None and sv in {4, 5}:
                                    failed = True
                            push_event("copy", "failed" if failed else "success", path, message=(err if failed else None))
                            flush_now()

                        self._wait_openlist_tasks(
                            client,
                            "copy",
                            tasks,
                            log=log,
                            flush_now=flush_now,
                            on_item_progress=lambda tid, p: (push_event("copy", "syncing", tid_to_path.get(str(tid)) or "", message=f"{float(p):.1f}%") if tid_to_path.get(str(tid)) and (tid_to_path.get(str(tid)) not in done_paths) else None),
                            on_terminal=_emit_terminal,
                            cancel_checker=cancel_checker,
                        )
                    for p in batch_paths:
                        if p in done_paths:
                            continue
                        push_event("copy", "success", p)
                except Exception as e:
                    log.line(
                        "openlist fs_copy failed: "
                        f"src_dir={group.get('src_dir')} dst_dir={group.get('dst_dir')} "
                        f"batch={batch[:10]}{'...' if len(batch) > 10 else ''} "
                        f"err={str(e).strip() or type(e).__name__} "
                        f"http_status={getattr(e, 'http_status', None)} api_code={getattr(e, 'api_code', None)} api_message={getattr(e, 'api_message', None)}"
                    )
                    for p in batch_paths:
                        push_event("copy", "failed", p, message=str(e))

        for dst_dir, names in delete_groups.items():
            for i in range(0, len(names), 200):
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                batch = names[i : i + 200]
                try:
                    if strategy.request_interval_seconds > 0:
                        time.sleep(strategy.request_interval_seconds)
                    for name in batch:
                        push_event("delete", "syncing", posixpath.normpath(posixpath.join(dst_dir, str(name))))
                    flush_now()
                    client.fs_remove(dst_dir, batch)
                    for name in batch:
                        push_event("delete", "success", posixpath.normpath(posixpath.join(dst_dir, str(name))))
                except Exception as e:
                    for name in batch:
                        push_event("delete", "failed", posixpath.normpath(posixpath.join(dst_dir, str(name))), message=str(e))
        return

    def _wait_openlist_tasks(
        self,
        client,
        task_type: str,
        tasks: list[Any],
        *,
        log: ExecutionLog,
        flush_now: Callable[[], None] | None = None,
        on_progress: Callable[[float | None], None] | None = None,
        on_item_progress: Callable[[str, float], None] | None = None,
        on_terminal: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_checker: _CancelChecker | None,
    ) -> None:
        tids: list[str] = []
        for t in tasks:
            if isinstance(t, dict):
                tid = str(t.get("id") or "").strip()
                if tid:
                    tids.append(tid)
        if not tids:
            return
        pending = set(tids)
        last_print = 0.0
        start_ts = _now_ts()
        fail_counts: dict[str, int] = {tid: 0 for tid in tids}
        progresses: dict[str, float | None] = {tid: None for tid in tids}
        states: dict[str, str] = {tid: "" for tid in tids}
        terminal_sent: set[str] = set()
        progress_last_emit: dict[str, float] = {tid: 0.0 for tid in tids}
        progress_last_val: dict[str, float | None] = {tid: None for tid in tids}
        while pending:
            if cancel_checker is not None and cancel_checker.is_cancelled():
                try:
                    client.task_cancel_some(task_type, list(pending))
                except Exception:
                    pass
                if flush_now is not None:
                    flush_now()
                raise SyncCancelled(cancel_checker.message or "cancelled")
            done: set[str] = set()
            for tid in list(pending):
                try:
                    info = client.task_info(task_type, tid)
                    data = info.get("data") if isinstance(info, dict) else None
                    state_raw: Any = ""
                    state = ""
                    progress = None
                    if isinstance(data, dict):
                        state_raw = data.get("state") if "state" in data else data.get("State")
                        state = str(state_raw or "").strip().lower()
                        progress = data.get("progress")
                    prev_state = states.get(tid) or ""
                    prev_progress = progresses.get(tid)
                    try:
                        progresses[tid] = float(progress) if progress is not None and str(progress).strip() != "" else None
                    except Exception:
                        progresses[tid] = None
                    if on_item_progress is not None:
                        pv = progresses.get(tid)
                        if pv is not None:
                            now_ts = _now_ts()
                            last_ts = float(progress_last_emit.get(tid) or 0.0)
                            last_val = progress_last_val.get(tid)
                            if now_ts - last_ts >= 2.0:
                                if last_val is None or abs(float(pv) - float(last_val)) >= 0.5 or now_ts - last_ts >= 6.0:
                                    try:
                                        on_item_progress(tid, float(pv))
                                    except Exception:
                                        pass
                                    progress_last_emit[tid] = now_ts
                                    progress_last_val[tid] = float(pv)
                    if logger.isEnabledFor(logging.DEBUG):
                        states[tid] = state
                        cur_progress = progresses.get(tid)
                        changed = (state != prev_state) or (
                            (cur_progress is not None and prev_progress is not None and abs(float(cur_progress) - float(prev_progress)) >= 5.0)
                            or (cur_progress is not None and prev_progress is None)
                            or (cur_progress is None and prev_progress is not None)
                        )
                        if changed:
                            logger.debug(
                                "sync openlist task progress type=%s tid=%s state=%s raw_state=%s progress=%s pending=%s",
                                task_type,
                                tid,
                                state,
                                state_raw,
                                progress,
                                len(pending),
                            )

                    terminal = False
                    if state in {"succeeded", "success", "finished", "done", "completed", "failed", "error", "canceled", "cancelled"}:
                        terminal = True
                    if not terminal:
                        try:
                            sv = int(state) if state.isdigit() else None
                        except Exception:
                            sv = None
                        if sv is not None:
                            if sv in {2, 3, 4, 5}:
                                terminal = True
                        if not terminal and progress is not None:
                            try:
                                if float(progress) >= 100.0:
                                    terminal = True
                            except Exception:
                                pass

                    if terminal:
                        if on_terminal is not None and tid not in terminal_sent and isinstance(data, dict):
                            try:
                                on_terminal(tid, dict(data))
                            except Exception:
                                pass
                            terminal_sent.add(tid)
                        done.add(tid)
                    if _now_ts() - last_print > 2:
                        log.line(f"openlist task {tid}: state={state} raw_state={state_raw} progress={progress}")
                        if flush_now is not None:
                            flush_now()
                except Exception as e:
                    fail_counts[tid] = int(fail_counts.get(tid) or 0) + 1
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "sync openlist task_info failed type=%s tid=%s fail_count=%s err=%s http_status=%s api_code=%s api_message=%s",
                            task_type,
                            tid,
                            fail_counts[tid],
                            str(e).strip() or type(e).__name__,
                            getattr(e, "http_status", None),
                            getattr(e, "api_code", None),
                            getattr(e, "api_message", None),
                        )
                    if fail_counts[tid] >= 3:
                        try:
                            d = client.task_done(task_type)
                            dd = d.get("data") if isinstance(d, dict) else None
                            items = []
                            if isinstance(dd, dict):
                                items = dd.get("tasks") or dd.get("items") or dd.get("content") or []
                            if isinstance(items, list):
                                for it in items:
                                    if isinstance(it, dict) and str(it.get("id") or "").strip() == tid:
                                        log.line(f"openlist task {tid}: found in done list, treat as done")
                                        done.add(tid)
                                        raise StopIteration()
                        except StopIteration:
                            pass
                        except Exception:
                            pass
                    if _now_ts() - last_print > 2:
                        log.line(
                            f"openlist task {tid}: info failed err={str(e).strip() or type(e).__name__} "
                            f"http_status={getattr(e, 'http_status', None)} api_code={getattr(e, 'api_code', None)} api_message={getattr(e, 'api_message', None)}"
                        )
                        if flush_now is not None:
                            flush_now()
                    continue
            if done:
                pending -= done
            if on_progress is not None:
                vals = [v for v in progresses.values() if isinstance(v, (int, float))]
                on_progress((sum(vals) / len(vals)) if vals else None)
            if not pending:
                break
            if _now_ts() - start_ts > 6 * 3600:
                raise RuntimeError(f"openlist tasks timeout: {sorted(pending)[:5]}{'...' if len(pending) > 5 else ''}")
            if _now_ts() - last_print > 2:
                last_print = _now_ts()
            time.sleep(1.0)

    def _apply_local_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[..., dict[str, Any]],
        display_path: Callable[[Endpoint, str], str],
        flush_now: Callable[[], None],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()

        def run_one(a: dict[str, Any]) -> dict[str, Any]:
            kind = str(a.get("kind") or "")
            if kind == "copy":
                src: Endpoint = a["src"]
                dst: Endpoint = a["dst"]
                src_rel = str(a.get("src_rel") or "")
                dst_rel = str(a.get("dst_rel") or "")
                path = display_path(dst, dst_rel)
                size = a.get("_size")
                try:
                    on_chunk = None
                    try:
                        total = int(size) if size is not None else 0
                    except Exception:
                        total = 0
                    if total > 0:
                        bytes_done = 0
                        last_emit_ts = 0.0
                        last_pct: float | None = None

                        def _on_chunk(n: int) -> None:
                            nonlocal bytes_done, last_emit_ts, last_pct
                            try:
                                bytes_done += int(n or 0)
                            except Exception:
                                return
                            if bytes_done < 0:
                                bytes_done = 0
                            now = _now_ts()
                            pct = (float(bytes_done) * 100.0) / float(total) if total > 0 else 0.0
                            if pct < 0:
                                pct = 0.0
                            if pct > 100.0:
                                pct = 100.0
                            if last_pct is not None:
                                if (now - last_emit_ts) < 0.8 and abs(float(pct) - float(last_pct)) < 1.0:
                                    return
                            last_emit_ts = now
                            last_pct = float(pct)
                            push_event("copy", "syncing", path, size=total, message=f"{pct:.1f}%")

                        on_chunk = _on_chunk
                    st = self._copy_between(
                        src,
                        dst,
                        src_rel,
                        dst_rel,
                        strategy=strategy,
                        dst_exists=bool(a.get("dst_exists")) if a.get("dst_exists") is not None else None,
                        on_chunk=on_chunk,
                    )
                    return {"action": "copy", "status": st, "path": path, "size": size, "message": None}
                except Exception as e:
                    msg = str(e).strip() or type(e).__name__
                    return {"action": "copy", "status": "failed", "path": path, "size": size, "message": msg}

            if kind == "delete":
                dst: Endpoint = a["dst"]
                dst_rel = str(a.get("dst_rel") or "")
                path = display_path(dst, dst_rel)
                try:
                    st = self._delete_at(dst, dst_rel)
                    return {"action": "delete", "status": st, "path": path, "size": None, "message": None}
                except Exception as e:
                    msg = str(e).strip() or type(e).__name__
                    return {"action": "delete", "status": "failed", "path": path, "size": None, "message": msg}

            return {"action": "unknown", "status": "skipped", "path": "", "size": None, "message": None}

        workers = int(getattr(strategy, "concurrency", 1) or 1)
        uses_openlist = False
        for a in actions:
            src = a.get("src")
            dst = a.get("dst")
            if isinstance(src, Endpoint) and src.type == "openlist":
                uses_openlist = True
                break
            if isinstance(dst, Endpoint) and dst.type == "openlist":
                uses_openlist = True
                break
        if uses_openlist:
            workers = 1

        normalized: list[dict[str, Any]] = []
        for a in actions:
            kind = str(a.get("kind") or "")
            if kind == "copy":
                src: Endpoint = a["src"]
                dst: Endpoint = a["dst"]
                src_rel = str(a.get("src_rel") or "")
                dst_rel = str(a.get("dst_rel") or "")
                size = a.get("_size")
                if size is None and src.type == "local":
                    try:
                        root = _local_sync_root()
                        base = _resolve_local_path(root, src.path)
                        p = _resolve_local_path(base, src_rel)
                        if p.exists() and p.is_file():
                            size = int(p.stat().st_size)
                    except Exception:
                        size = None
                a2 = dict(a)
                a2["_size"] = size
                push_event("copy", "syncing", display_path(dst, dst_rel), size=size)
                flush_now()
                normalized.append(a2)
            elif kind == "delete":
                dst: Endpoint = a["dst"]
                dst_rel = str(a.get("dst_rel") or "")
                push_event("delete", "syncing", display_path(dst, dst_rel))
                flush_now()
                normalized.append(a)
            else:
                normalized.append(a)

        cancelled = False
        with ThreadPoolExecutor(max_workers=workers) as ex:
            it = iter(normalized)
            inflight: set[Any] = set()

            def submit_next() -> bool:
                nonlocal cancelled
                if cancelled:
                    return False
                if cancel_checker is not None and cancel_checker.is_cancelled():
                    cancelled = True
                    return False
                try:
                    a = next(it)
                except StopIteration:
                    return False
                inflight.add(ex.submit(run_one, a))
                return True

            for _ in range(max(0, int(workers))):
                if not submit_next():
                    break

            while inflight:
                done, pending = wait(inflight, return_when=FIRST_COMPLETED)
                inflight = pending
                for fut in done:
                    r = fut.result()
                    push_event(
                        r.get("action") or "",
                        r.get("status") or "",
                        r.get("path") or "",
                        size=r.get("size"),
                        message=r.get("message"),
                    )
                while len(inflight) < int(workers):
                    if not submit_next():
                        break

            if cancel_checker is not None and cancel_checker.is_cancelled():
                cancelled = True

        if cancelled:
            flush_now()
            raise SyncCancelled(cancel_checker.message if cancel_checker is not None else "cancelled")
        return

    def _copy_between(
        self,
        src: Endpoint,
        dst: Endpoint,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        src_rel = _norm_rel(src_rel)
        dst_rel = _norm_rel(dst_rel)
        if src.type == "local" and dst.type == "openlist":
            return self._copy_local_to_openlist(
                src.path,
                dst.path,
                src_rel,
                dst_rel,
                strategy=strategy,
                dst_exists=dst_exists,
                on_chunk=on_chunk,
            )
        if src.type == "openlist" and dst.type == "local":
            return self._copy_openlist_to_local(src.path, dst.path, src_rel, dst_rel, strategy=strategy, on_chunk=on_chunk)
        if src.type == "local" and dst.type == "local":
            return self._copy_local_to_local(src.path, dst.path, src_rel, dst_rel, strategy=strategy, on_chunk=on_chunk)
        if src.type == "openlist" and dst.type == "openlist":
            return self._copy_openlist_to_openlist(
                src.path,
                dst.path,
                src_rel,
                dst_rel,
                strategy=strategy,
                dst_exists=dst_exists,
                on_chunk=on_chunk,
            )
        raise bad_request("SYNC_COPY_UNSUPPORTED", "不支持的复制方向")

    def _copy_local_to_openlist(
        self,
        local_base: str,
        openlist_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        base = _resolve_local_path(root, local_base)
        src_path = _resolve_local_path(base, src_rel)
        if not src_path.exists() or not src_path.is_file():
            return "skipped"
        client = self._get_openlist_client()
        self._ensure_openlist_dirs(client, openlist_base, dst_rel)
        dst_abs = _join_openlist(openlist_base, dst_rel)
        dst_dir = posixpath.dirname(dst_abs) or "/"
        dst_name = posixpath.basename(dst_abs)
        use_tmp = bool(strategy.overwrite and dst_exists)
        tmp_abs = ""
        if use_tmp:
            tmp_abs = posixpath.normpath(posixpath.join(dst_dir, _tmp_name(dst_name)))
        upload_abs = tmp_abs if use_tmp else dst_abs
        with src_path.open("rb") as f:
            if on_chunk:
                class _CountingReader:
                    def __init__(self, fp):
                        self._fp = fp

                    def read(self, n: int = -1):
                        data = self._fp.read(n)
                        if data:
                            on_chunk(len(data))
                        return data

                    def __getattr__(self, name: str):
                        return getattr(self._fp, name)

                client.fs_put(upload_abs, _CountingReader(f), content_length=int(src_path.stat().st_size))
            else:
                client.fs_put(upload_abs, f, content_length=int(src_path.stat().st_size))
        if use_tmp and tmp_abs:
            try:
                client.fs_remove(dst_dir, [dst_name])
            except Exception:
                pass
            try:
                client.fs_rename(tmp_abs, dst_name, overwrite=False)
            except Exception:
                try:
                    client.fs_remove(dst_dir, [posixpath.basename(tmp_abs)])
                except Exception:
                    pass
                raise
        if strategy.request_interval_seconds > 0:
            time.sleep(strategy.request_interval_seconds)
        return "success"

    def _copy_openlist_to_local(
        self,
        openlist_base: str,
        local_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        base = _resolve_local_path(root, local_base)
        dst_path = _resolve_local_path(base, dst_rel)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        use_tmp = bool(strategy.overwrite and dst_path.exists())
        tmp_path = dst_path
        if use_tmp:
            tmp_path = dst_path.with_name(_tmp_name(dst_path.name))
        client = self._get_openlist_client()
        src_abs = _join_openlist(openlist_base, src_rel)
        try:
            client.download_by_path(src_abs, dst_path=tmp_path, on_chunk=on_chunk)
            if use_tmp:
                try:
                    if dst_path.exists():
                        dst_path.unlink()
                except Exception:
                    pass
                os.replace(tmp_path, dst_path)
        except Exception:
            if use_tmp:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
            raise
        if strategy.request_interval_seconds > 0:
            time.sleep(strategy.request_interval_seconds)
        return "success"

    def _copy_local_to_local(
        self,
        src_base: str,
        dst_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        src_root = _resolve_local_path(root, src_base)
        dst_root = _resolve_local_path(root, dst_base)
        src_path = _resolve_local_path(src_root, src_rel)
        dst_path = _resolve_local_path(dst_root, dst_rel)
        if not src_path.exists() or not src_path.is_file():
            return "skipped"
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if dst_path.exists() and not strategy.overwrite:
            return "skipped"
        use_tmp = bool(strategy.overwrite and dst_path.exists())
        tmp_path = dst_path
        if use_tmp:
            tmp_path = dst_path.with_name(_tmp_name(dst_path.name))
        try:
            with src_path.open("rb") as rf, tmp_path.open("wb") as wf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    wf.write(chunk)
                    if on_chunk:
                        on_chunk(len(chunk))
            if use_tmp:
                try:
                    if dst_path.exists():
                        dst_path.unlink()
                except Exception:
                    pass
                os.replace(tmp_path, dst_path)
            shutil.copystat(src_path, dst_path)
        except Exception:
            if use_tmp:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
            raise
        return "success"

    def _copy_openlist_to_openlist(
        self,
        src_base: str,
        dst_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        client = self._get_openlist_client()
        if src_rel == dst_rel:
            src_abs = _join_openlist(src_base, src_rel)
            dst_dir = posixpath.dirname(_join_openlist(dst_base, dst_rel)) or "/"
            src_dir = posixpath.dirname(src_abs) or "/"
            name = posixpath.basename(src_abs)
            self._ensure_openlist_abs_dir(client, dst_dir)
            client.fs_copy(src_dir, dst_dir, [name], overwrite=strategy.overwrite, skip_existing=not strategy.overwrite, merge=False)
            return "success"

        root = _local_sync_root()
        tmp_dir = root / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = (tmp_dir / f"{int(time.time() * 1000)}-{threading.get_ident()}").with_suffix(".bin")
        try:
            src_abs = _join_openlist(src_base, src_rel)
            client.download_by_path(src_abs, dst_path=tmp_path, on_chunk=on_chunk)
            self._ensure_openlist_dirs(client, dst_base, dst_rel)
            dst_abs = _join_openlist(dst_base, dst_rel)
            dst_dir = posixpath.dirname(dst_abs) or "/"
            dst_name = posixpath.basename(dst_abs)
            use_tmp = bool(strategy.overwrite and dst_exists)
            tmp_abs = ""
            if use_tmp:
                tmp_abs = posixpath.normpath(posixpath.join(dst_dir, _tmp_name(dst_name)))
            upload_abs = tmp_abs if use_tmp else dst_abs
            with tmp_path.open("rb") as f:
                client.fs_put(upload_abs, f, content_length=int(tmp_path.stat().st_size))
            if use_tmp and tmp_abs:
                try:
                    client.fs_remove(dst_dir, [dst_name])
                except Exception:
                    pass
                try:
                    client.fs_rename(tmp_abs, dst_name, overwrite=False)
                except Exception:
                    try:
                        client.fs_remove(dst_dir, [posixpath.basename(tmp_abs)])
                    except Exception:
                        pass
                    raise
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
        return "success"

    def _rename_alias_video_exts(
        self,
        alias_actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[..., dict[str, Any]],
        display_path: Callable[[Endpoint, str], str],
    ) -> None:
        """把目标侧 .iso/.ios 规范成 .mp4，并清理改名后的残留。"""
        seen: set[tuple[str, str, str]] = set()
        for a in alias_actions:
            dst = a.get("dst")
            if not isinstance(dst, Endpoint):
                continue
            src_rel = _norm_rel(str(a.get("src_rel") or ""))
            dst_rel = _norm_rel(str(a.get("dst_rel") or ""))
            cand_rels: list[str] = []
            for rel in (src_rel, dst_rel):
                if rel and rel.lower().endswith((".iso", ".ios")):
                    cand_rels.append(rel)
            if dst_rel.lower().endswith(".mp4") and src_rel.lower().endswith((".iso", ".ios")):
                cand_rels.append(src_rel)
            for iso_rel in cand_rels:
                mp4_rel = _alias_media_rel(iso_rel)
                if mp4_rel == iso_rel:
                    continue
                key = (dst.type, dst.path, iso_rel)
                if key in seen:
                    continue
                seen.add(key)
                path_show = display_path(dst, iso_rel)
                try:
                    if dst.type == "local":
                        self._rename_local_alias_ext(dst, iso_rel, mp4_rel, strategy=strategy, log=log)
                    elif dst.type == "openlist":
                        self._rename_openlist_alias_ext(dst, iso_rel, mp4_rel, strategy=strategy, log=log)
                    else:
                        log.line(f"alias rename skip unsupported dst: {dst.type} {path_show}")
                        continue
                    push_event("rename", "success", display_path(dst, mp4_rel), message=f"{iso_rel} -> {mp4_rel}")
                except Exception as e:
                    msg = str(e)
                    log.line(f"[fail] alias rename {path_show}: {msg}")
                    push_event("rename", "failed", path_show, message=msg)

    def _rename_local_alias_ext(
        self,
        dst: Endpoint,
        iso_rel: str,
        mp4_rel: str,
        *,
        strategy: Strategy,
        log: ExecutionLog,
    ) -> None:
        root = _local_sync_root()
        base = _resolve_local_path(root, dst.path)
        iso_path = _resolve_local_path(base, iso_rel)
        mp4_path = _resolve_local_path(base, mp4_rel)
        if not iso_path.exists() or not iso_path.is_file():
            if mp4_path.exists():
                log.line(f"alias ok exists: {mp4_rel}")
            return
        if mp4_path.exists():
            if mp4_path.resolve() != iso_path.resolve():
                # 已有 mp4：删除残留 iso
                iso_path.unlink()
                log.line(f"alias removed leftover: {iso_rel}")
            return
        mp4_path.parent.mkdir(parents=True, exist_ok=True)
        iso_path.rename(mp4_path)
        log.line(f"alias rename: {iso_rel} -> {mp4_rel}")

    def _rename_openlist_alias_ext(
        self,
        dst: Endpoint,
        iso_rel: str,
        mp4_rel: str,
        *,
        strategy: Strategy,
        log: ExecutionLog,
    ) -> None:
        client = self._get_openlist_client()
        abs_iso = _join_openlist(dst.path, iso_rel)
        abs_mp4 = _join_openlist(dst.path, mp4_rel)
        dir_path = posixpath.dirname(abs_iso) or "/"
        iso_name = posixpath.basename(abs_iso)
        mp4_name = posixpath.basename(abs_mp4)
        names = self._list_openlist_names(client, dir_path)
        name_set = {str(n) for n in names}
        if iso_name not in name_set:
            if mp4_name in name_set:
                log.line(f"alias ok exists: {mp4_rel}")
            return
        if mp4_name in name_set:
            client.fs_remove(dir_path, [iso_name])
            log.line(f"alias removed leftover: {iso_rel}")
            return
        client.fs_rename(abs_iso, mp4_name)
        log.line(f"alias rename: {iso_rel} -> {mp4_rel}")

    def _collect_zip_targets_for_unzip(self, copy_actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """收集需解压的 zip：本次复制目标 + 同目录已存在的 .zip。"""
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        dirs_by_ep: dict[tuple[str, str], set[str]] = {}

        def _add(dst: Endpoint, dst_rel: str) -> None:
            rel = _norm_rel(dst_rel)
            if not rel.lower().endswith(".zip"):
                return
            key = (dst.type, dst.path, rel)
            if key in seen:
                return
            seen.add(key)
            result.append({"dst": dst, "dst_rel": rel})

        for a in copy_actions:
            dst = a.get("dst")
            if not isinstance(dst, Endpoint):
                continue
            dst_rel = _norm_rel(str(a.get("dst_rel") or ""))
            if not dst_rel:
                continue
            if dst_rel.lower().endswith(".zip"):
                _add(dst, dst_rel)
            dir_rel = posixpath.dirname(dst_rel) or ""
            dirs_by_ep.setdefault((dst.type, dst.path), set()).add(dir_rel)

        for (ep_type, ep_path), dirs in dirs_by_ep.items():
            ep = Endpoint(type=ep_type, path=ep_path)  # type: ignore[arg-type]  # ep_type 来自 Endpoint.type
            for dir_rel in dirs:
                try:
                    for zip_rel in self._list_zip_rels_in_dir(ep, dir_rel):
                        _add(ep, zip_rel)
                except Exception:
                    continue
        return result

    def _list_zip_rels_in_dir(self, dst: Endpoint, dir_rel: str) -> list[str]:
        """列出目标端某相对目录下的 .zip 文件（非递归）。"""
        dir_rel = _norm_rel(dir_rel)
        out: list[str] = []
        if dst.type == "local":
            root = _local_sync_root()
            base = _resolve_local_path(root, dst.path)
            folder = _resolve_local_path(base, dir_rel) if dir_rel else base
            if not folder.exists() or not folder.is_dir():
                return out
            for p in folder.iterdir():
                if p.is_file() and p.suffix.lower() == ".zip":
                    rel = p.name if not dir_rel else f"{dir_rel}/{p.name}"
                    out.append(_norm_rel(rel))
            return out
        if dst.type == "openlist":
            client = self._get_openlist_client()
            abs_dir = _join_openlist(dst.path, dir_rel) if dir_rel else (dst.path or "/")
            for name in self._list_openlist_file_names(client, abs_dir):
                if str(name).lower().endswith(".zip"):
                    rel = name if not dir_rel else f"{dir_rel}/{name}"
                    out.append(_norm_rel(rel))
            return out
        return out

    def _unzip_synced_zips(
        self,
        zip_actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[..., dict[str, Any]],
        display_path: Callable[[Endpoint, str], str],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        seen: set[tuple[str, str, str]] = set()
        for a in zip_actions:
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            dst = a.get("dst")
            dst_rel = _norm_rel(str(a.get("dst_rel") or ""))
            if not isinstance(dst, Endpoint) or not dst_rel.lower().endswith(".zip"):
                continue
            key = (dst.type, dst.path, dst_rel)
            if key in seen:
                continue
            seen.add(key)
            path = display_path(dst, dst_rel)
            if not self._zip_exists_at(dst, dst_rel):
                push_event("unzip", "skipped", path, message="not_found")
                continue
            push_event("unzip", "syncing", path)
            try:
                if dst.type == "local":
                    self._unzip_local_zip(dst, dst_rel, strategy=strategy, log=log)
                elif dst.type == "openlist":
                    self._unzip_openlist_zip(
                        dst,
                        dst_rel,
                        strategy=strategy,
                        log=log,
                        cancel_checker=cancel_checker,
                    )
                else:
                    # netdisk：暂不支持服务端解压，跳过
                    push_event("unzip", "skipped", path, message="netdisk_unsupported")
                    continue
                push_event("unzip", "success", path)
            except SyncCancelled:
                raise
            except Exception as e:
                msg = str(e).strip() or type(e).__name__
                log.line(f"[fail] unzip {path}: {msg}")
                push_event("unzip", "failed", path, message=msg)

    def _zip_exists_at(self, dst: Endpoint, dst_rel: str) -> bool:
        dst_rel = _norm_rel(dst_rel)
        try:
            if dst.type == "local":
                root = _local_sync_root()
                base = _resolve_local_path(root, dst.path)
                zip_path = _resolve_local_path(base, dst_rel)
                return zip_path.exists() and zip_path.is_file()
            if dst.type == "openlist":
                client = self._get_openlist_client()
                abs_zip = _join_openlist(dst.path, dst_rel)
                dir_path = posixpath.dirname(abs_zip) or "/"
                zip_name = posixpath.basename(abs_zip)
                names = self._list_openlist_file_names(client, dir_path)
                return zip_name in names
        except Exception:
            return False
        return False

    def _unzip_local_zip(self, dst: Endpoint, dst_rel: str, *, strategy: Strategy, log: ExecutionLog) -> None:
        root = _local_sync_root()
        base = _resolve_local_path(root, dst.path)
        zip_path = _resolve_local_path(base, dst_rel)
        if not zip_path.exists() or not zip_path.is_file():
            raise FileNotFoundError(f"zip not found: {zip_path}")
        stem = zip_path.stem
        parent = zip_path.parent
        with tempfile.TemporaryDirectory(prefix="casx-unzip-") as tmp:
            tmp_dir = Path(tmp)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(tmp_dir)
            extracted_files = [p for p in tmp_dir.rglob("*") if p.is_file()]
            if not extracted_files:
                log.line(f"unzip: {zip_path.name} 内无文件")
            elif len(extracted_files) == 1:
                src_file = extracted_files[0]
                out_ext = _normalize_alias_video_ext(src_file.suffix) or src_file.suffix
                target_name = f"{stem}{out_ext}"
                target_path = parent / target_name
                if target_path.exists() and not strategy.overwrite:
                    log.line(f"unzip skip exists: {target_name}")
                else:
                    if target_path.exists():
                        target_path.unlink()
                    shutil.move(str(src_file), str(target_path))
                    log.line(f"unzip rename: {src_file.name} -> {target_name}")
            else:
                for idx, src_file in enumerate(extracted_files, start=1):
                    # 多文件：{zip前缀}_{原名}；.iso/.ios 统一成 .mp4
                    base_name = src_file.name
                    stem2, ext2 = os.path.splitext(base_name)
                    out_ext = _normalize_alias_video_ext(ext2) or ext2
                    if out_ext.lower() != ext2.lower():
                        base_name = f"{stem2}{out_ext}"
                    target_name = f"{stem}_{base_name}"
                    target_path = parent / target_name
                    if target_path.exists() and not strategy.overwrite:
                        log.line(f"unzip skip exists: {target_name}")
                        continue
                    if target_path.exists():
                        target_path.unlink()
                    shutil.move(str(src_file), str(target_path))
                    log.line(f"unzip rename[{idx}]: {src_file.name} -> {target_name}")
        zip_path.unlink()
        log.line(f"unzip removed zip: {zip_path.name}")

    def _unzip_openlist_zip(
        self,
        dst: Endpoint,
        dst_rel: str,
        *,
        strategy: Strategy,
        log: ExecutionLog,
        cancel_checker: _CancelChecker | None = None,
    ) -> None:
        client = self._get_openlist_client()
        abs_zip = _join_openlist(dst.path, dst_rel)
        dir_path = posixpath.dirname(abs_zip) or "/"
        zip_name = posixpath.basename(abs_zip)
        stem = os.path.splitext(zip_name)[0]

        # 解压前先列目录，便于对比新增文件
        before_names = self._list_openlist_names(client, dir_path)

        payload = {
            "src_dir": dir_path,
            "dst_dir": dir_path,
            "name": [zip_name],
            "password": "",
            "cache_full": False,
            "put_into_new_dir": False,
        }
        log.line(f"openlist decompress: {abs_zip}")
        resp = client.fs_archive_decompress(payload)
        # 等待 decompress 任务（若返回 tasks）
        data = resp.get("data") if isinstance(resp, dict) else None
        tasks = []
        if isinstance(data, dict):
            tasks = data.get("tasks") or []
        elif isinstance(data, list):
            tasks = data
        if isinstance(tasks, list) and tasks:
            wait_tasks = [t for t in tasks if isinstance(t, dict) and str(t.get("id") or t.get("tid") or "").strip()]
            if wait_tasks:
                self._wait_openlist_tasks(
                    client,
                    "decompress",
                    wait_tasks,
                    log=log,
                    cancel_checker=cancel_checker,
                )

        after_names = self._list_openlist_names(client, dir_path)
        new_names = [n for n in after_names if n not in before_names and n != zip_name and not n.startswith(".")]
        # 若 put_into_new_dir=false 仍可能解压到同名目录
        if not new_names and stem in after_names:
            # 目录场景：列出 stem/ 下文件并上移重命名
            sub_dir = posixpath.normpath(posixpath.join(dir_path, stem))
            sub_names = self._list_openlist_file_names(client, sub_dir)
            if len(sub_names) == 1:
                old = sub_names[0]
                ext = os.path.splitext(old)[1]
                new_name = f"{stem}{ext}"
                try:
                    client.fs_move(sub_dir, dir_path, [old])
                except Exception:
                    pass
                moved_abs = posixpath.normpath(posixpath.join(dir_path, old))
                if old != new_name:
                    try:
                        client.fs_rename(moved_abs, new_name, overwrite=bool(strategy.overwrite))
                    except Exception as e:
                        log.line(f"openlist rename warn: {old} -> {new_name} err={e}")
                try:
                    client.fs_remove(dir_path, [stem])
                except Exception:
                    pass
                log.line(f"unzip rename: {old} -> {new_name}")
            else:
                for old in sub_names:
                    new_name = f"{stem}_{old}"
                    try:
                        client.fs_move(sub_dir, dir_path, [old])
                        moved_abs = posixpath.normpath(posixpath.join(dir_path, old))
                        if old != new_name:
                            client.fs_rename(moved_abs, new_name, overwrite=bool(strategy.overwrite))
                        log.line(f"unzip rename: {old} -> {new_name}")
                    except Exception as e:
                        log.line(f"openlist rename fail: {old} err={e}")
                try:
                    client.fs_remove(dir_path, [stem])
                except Exception:
                    pass
        elif len(new_names) == 1:
            old = new_names[0]
            ext = os.path.splitext(old)[1]
            new_name = f"{stem}{ext}"
            if old != new_name:
                old_abs = posixpath.normpath(posixpath.join(dir_path, old))
                client.fs_rename(old_abs, new_name, overwrite=bool(strategy.overwrite))
                log.line(f"unzip rename: {old} -> {new_name}")
        else:
            for old in new_names:
                if old.startswith(stem):
                    continue
                new_name = f"{stem}_{old}"
                if old == new_name:
                    continue
                old_abs = posixpath.normpath(posixpath.join(dir_path, old))
                try:
                    client.fs_rename(old_abs, new_name, overwrite=bool(strategy.overwrite))
                    log.line(f"unzip rename: {old} -> {new_name}")
                except Exception as e:
                    log.line(f"openlist rename fail: {old} err={e}")

        try:
            client.fs_remove(dir_path, [zip_name])
            log.line(f"unzip removed zip: {zip_name}")
        except Exception as e:
            log.line(f"unzip remove zip warn: {zip_name} err={e}")

    def _list_openlist_names(self, client: Any, dir_path: str) -> set[str]:
        names: set[str] = set()
        page = 1
        while True:
            resp = client.fs_list(dir_path, refresh=(page == 1), page=page, per_page=200)
            data = resp.get("data") if isinstance(resp, dict) else None
            content = []
            if isinstance(data, dict):
                content = data.get("content") or data.get("items") or data.get("list") or data.get("files") or []
            if not isinstance(content, list):
                content = []
            for item in content:
                if isinstance(item, dict):
                    n = str(item.get("name") or "").strip()
                    if n:
                        names.add(n)
            if len(content) < 200:
                break
            page += 1
            if page > 50:
                break
        return names

    def _list_openlist_file_names(self, client: Any, dir_path: str) -> list[str]:
        files: list[str] = []
        page = 1
        while True:
            resp = client.fs_list(dir_path, refresh=(page == 1), page=page, per_page=200)
            data = resp.get("data") if isinstance(resp, dict) else None
            content = []
            if isinstance(data, dict):
                content = data.get("content") or data.get("items") or data.get("list") or data.get("files") or []
            if not isinstance(content, list):
                content = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                if bool(item.get("is_dir")):
                    continue
                n = str(item.get("name") or "").strip()
                if n:
                    files.append(n)
            if len(content) < 200:
                break
            page += 1
            if page > 50:
                break
        return files

    def _delete_at(self, dst: Endpoint, dst_rel: str) -> str:
        dst_rel = _norm_rel(dst_rel)
        if dst.type == "openlist":
            client = self._get_openlist_client()
            abs_path = _join_openlist(dst.path, dst_rel)
            dir_path = posixpath.dirname(abs_path) or "/"
            name = posixpath.basename(abs_path)
            client.fs_remove(dir_path, [name])
            return "success"
        if dst.type == "local":
            root = _local_sync_root()
            base = _resolve_local_path(root, dst.path)
            p = _resolve_local_path(base, dst_rel)
            if p.exists() and p.is_file():
                p.unlink()
                return "success"
            return "skipped"
        raise bad_request("SYNC_DELETE_UNSUPPORTED", "不支持的删除方向")

    def _ensure_openlist_dirs(self, client, openlist_base: str, rel: str) -> None:
        rel = _norm_rel(rel)
        parent = posixpath.dirname(rel)
        if not parent or parent == ".":
            return
        parts = [p for p in parent.split("/") if p]
        cur = str(openlist_base or "").strip() or "/"
        cur = "/" + cur.lstrip("/")
        cur = posixpath.normpath(cur)
        for p in parts:
            cur = posixpath.normpath(posixpath.join(cur, p))
            try:
                client.request_json("POST", "/api/fs/mkdir", json={"path": cur}, ensure_success=False)
            except Exception:
                pass

    def _ensure_openlist_abs_dir(self, client, abs_dir: str, *, log: ExecutionLog | None = None) -> None:
        abs_dir = str(abs_dir or "").strip() or "/"
        abs_dir = "/" + abs_dir.lstrip("/")
        abs_dir = posixpath.normpath(abs_dir)
        if abs_dir in {"/", "."}:
            return
        parts = [p for p in abs_dir.split("/") if p]
        cur = "/"
        for p in parts:
            cur = posixpath.normpath(posixpath.join(cur, p))
            try:
                resp = client.request_json("POST", "/api/fs/mkdir", json={"path": cur}, ensure_success=False)
                code = resp.get("code") if isinstance(resp, dict) else None
                if code is not None and str(code) != "200" and log is not None:
                    log.line(f"openlist mkdir non-200: path={cur} code={code} message={str(resp.get('message') or '')}")
            except Exception as e:
                if log is not None:
                    log.line(
                        f"openlist mkdir exception: path={cur} err={str(e).strip() or type(e).__name__} "
                        f"http_status={getattr(e, 'http_status', None)} api_code={getattr(e, 'api_code', None)} api_message={getattr(e, 'api_message', None)}"
                    )

    def _persist_snapshots(self, sync_task_id: int, source_map: dict[str, FileMeta], target_map: dict[str, FileMeta]) -> None:
        now = datetime.now()
        rows: list[SyncFileSnapshot] = []
        for side, mp in (("source", source_map), ("target", target_map)):
            for rel, meta in mp.items():
                rows.append(
                    SyncFileSnapshot(
                        sync_task_id=sync_task_id,
                        side=side,
                        rel_path=_norm_rel(rel),
                        is_dir=bool(meta.is_dir),
                        size=int(meta.size),
                        modified_at=float(meta.modified_at),
                        hash=None,
                        created_at=now,
                    )
                )

        def _persist(db: Session) -> None:
            db.execute(delete(SyncFileSnapshot).where(SyncFileSnapshot.sync_task_id == sync_task_id))
            db.add_all(rows)
            db.flush()

        self._write_with_session(_persist)
