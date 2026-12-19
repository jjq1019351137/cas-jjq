from __future__ import annotations

import inspect
import logging
import re
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, TypeVar
from zoneinfo import ZoneInfo

from natsort import natsorted
from treelib import Tree

from app.core.errors import bad_request
from app.core.settings import settings
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.magic_rename import MagicRename
from app.extensions.runtime.retry_utils import RetryResult, retry_call, summarize_payload
from app.services.start_episode_filter import (
    episode_key_from_renamed_name,
    format_episode_anchor,
    is_before_start_episode,
    resolve_start_episode_key,
)


logger = logging.getLogger(__name__)

_FILE_DETAIL_LOG_LIMIT = 500


_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso",
    ".ios",  # 分享侧别名
    ".cas",
    ".zip",
}



class SkipTask(Exception):
    pass


T = TypeVar("T")


def _validate_code_status(action: str, resp: Any) -> RetryResult:
    if not isinstance(resp, dict):
        return RetryResult(value=resp, ok=True)
    status = resp.get("status")
    if status is not None and status not in (200, "200"):
        return RetryResult(
            value=resp,
            ok=False,
            error_message=f"{action} status={status} message={resp.get('message') or ''} resp={summarize_payload(resp)}",
        )
    code = resp.get("code")
    if code is not None and code not in (0, "0"):
        return RetryResult(
            value=resp,
            ok=False,
            error_message=f"{action} code={code} message={resp.get('message') or ''} resp={summarize_payload(resp)}",
        )
    return RetryResult(value=resp, ok=True)


def _parse_enddate(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def evaluate_drama_schedule_skip_reason(task_data: dict[str, Any], *, line: Callable[[str], Any] | None = None) -> str | None:
    """校验追剧任务调度条件（截止日期/运行星期），返回跳过原因；None 表示允许运行。"""

    def _emit(text: str) -> None:
        if line is not None:
            line(text)

    extra = task_data.get("extra") or {}
    allow_once = bool(extra.get("allow_once"))
    runweek_mode = str(extra.get("runweek_mode") or "manual").strip().lower()
    runweek = extra.get("runweek") or []
    enddate = _parse_enddate(task_data.get("enddate"))
    now = datetime.now()
    _emit(f"执行时间: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    if enddate and now.date() > enddate:
        _emit(f"跳过: 已超过截止日期 {enddate.isoformat()}")
        return "已超过截止日期"
    if allow_once:
        _emit("运行一次: 忽略按星期运行限制")
        return None
    if runweek_mode == "auto":
        tmdb_id = int(task_data.get("tmdb_id") or 0)
        tmdb_media_type = str(task_data.get("tmdb_media_type") or "").strip().lower()
        if tmdb_id <= 0 or tmdb_media_type != "tv":
            _emit("跳过: 自动识别运行星期需要绑定 TMDB TV")
            return "未绑定 TMDB TV"
        if not bool(task_data.get("tmdb_configured")):
            _emit("跳过: TMDB 未配置，无法自动识别运行星期")
            return "TMDB 未配置"
        days = task_data.get("tmdb_episode_weekdays") or task_data.get("tmdb_update_weekdays") or []
        try:
            week = set(int(x) for x in (days or []))
        except Exception:
            week = set()
        week = {int(x) for x in week if 1 <= int(x) <= 7}
        if not week:
            _emit("跳过: 无法自动识别运行星期")
            return "无法自动识别运行星期"
        if now.isoweekday() not in week:
            _emit(f"跳过: 星期 {now.isoweekday()} 不在 {sorted(list(week))}")
            return "不在允许运行的星期范围内"
        return None
    if not runweek:
        _emit("未配置运行星期: 默认允许运行")
        return None
    try:
        week = set(int(x) for x in runweek)
    except Exception:
        week = set()
    week = {int(x) for x in week if 1 <= int(x) <= 7}
    if not week:
        _emit("跳过: 未配置运行星期")
        return "未配置运行星期"
    if now.isoweekday() not in week:
        _emit(f"跳过: 星期 {now.isoweekday()} 不在 {sorted(list(week))}")
        return "不在允许运行的星期范围内"
    return None


def _normalize_name(name: str, ignore_extension: bool) -> str:
    normalized = name.strip().lower()
    if not ignore_extension:
        return normalized
    if "." in normalized:
        return normalized.rsplit(".", 1)[0]
    return normalized


def _has_file_extension(name: str) -> bool:
    _base, ext = os.path.splitext(str(name or "").strip())
    return len(str(ext or "")) > 1


def _is_video_name(name: str) -> bool:
    try:
        _base, ext = os.path.splitext(str(name or "").strip())
    except Exception:
        return False
    return bool(ext) and ext.lower() in _VIDEO_EXTS


def _is_dir(payload: dict[str, Any]) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _get_name(payload: dict[str, Any]) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def _get_fid(payload: dict[str, Any]) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _get_fid_token(payload: dict[str, Any]) -> str | None:
    value = payload.get("fid_token") or payload.get("share_fid_token") or payload.get("token")
    if value is None:
        return None
    return str(value)


def _get_updated_at(payload: dict[str, Any]):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


@dataclass(slots=True)
class DramaPlanItem:
    fid: str
    fid_token: str | None
    origin_name: str
    target_name: str
    size: int | None = None


class DramaTaskExecutor:
    def __init__(self, *, adapter: Any, task_data: dict[str, Any], log: ExecutionLog | None = None):
        self.adapter = adapter
        self.task_data = task_data
        self.log = log
        self.transfer_count = 0
        self.changed_relative_dirs: set[str] = set()
        self.saved_history_entries: list[dict[str, str | None]] = []
        self._subdir_sync_failures = 0
        history_entries = self._load_transfer_history()
        self.history_name_set, self.history_size_by_key = self._build_history_indexes(history_entries)

    def _set_stage(self, stage: str | None) -> None:
        if self.log:
            self.log.set_stage(stage)

    def _section(self, title: str) -> None:
        if self.log:
            self.log.section(title)

    def _line(self, text: str = "") -> None:
        if self.log:
            self.log.line(text)

    def _line_file_details(self, entries: list[tuple[str, str]]) -> None:
        for idx, (origin, target) in enumerate(entries[:_FILE_DETAIL_LOG_LIMIT], start=1):
            origin_name = str(origin or "").strip()
            target_name = str(target or "").strip()
            if origin_name and target_name and origin_name != target_name:
                self._line(f"  {idx}. {origin_name} → {target_name}")
            else:
                self._line(f"  {idx}. {target_name or origin_name}")
        overflow = len(entries) - _FILE_DETAIL_LOG_LIMIT
        if overflow > 0:
            self._line(f"  ...（还有 {overflow} 个文件未列出）")

    def _normalize_relative_dir(self, relative_path: str | None) -> str:
        text = str(relative_path or "").strip().strip("/")
        return text

    def _join_relative_dir(self, parent_relative_path: str | None, child_name: str | None) -> str:
        parent = self._normalize_relative_dir(parent_relative_path)
        child = str(child_name or "").strip().strip("/")
        if not parent:
            return child
        if not child:
            return parent
        return f"{parent}/{child}"

    def _mark_changed_dir(self, relative_path: str | None) -> None:
        self.changed_relative_dirs.add(self._normalize_relative_dir(relative_path))

    def _load_transfer_history(self) -> list[dict[str, str | None]]:
        raw = self.task_data.get("transferred_history")
        if not isinstance(raw, list):
            return []
        result: list[dict[str, str | None]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            origin_name = str(item.get("origin_name") or "").strip() or None
            target_name = str(item.get("target_name") or "").strip() or None
            saved_fid = str(item.get("saved_fid") or "").strip() or None
            saved_at = str(item.get("saved_at") or "").strip() or None
            size_raw = item.get("size")
            size: int | None
            try:
                size = int(size_raw) if size_raw is not None and str(size_raw).strip() != "" else None
            except Exception:
                size = None
            if not origin_name and not target_name:
                continue
            result.append(
                {
                    "origin_name": origin_name,
                    "target_name": target_name,
                    "saved_fid": saved_fid,
                    "saved_at": saved_at,
                    "size": size,
                }
            )
        return result

    def _history_name_key(self, name: str | None) -> str:
        """历史去重键：始终忽略后缀（遮天S1E156.mp4/.mkv/.zip 视为同一集）。"""
        text = str(name or "").strip()
        if not text:
            return ""
        return _normalize_name(text, True)

    def _build_history_indexes(
        self, entries: list[dict[str, str | None]]
    ) -> tuple[set[str], dict[str, int]]:
        names: set[str] = set()
        sizes: dict[str, int] = {}
        for item in entries:
            entry_size = None
            try:
                raw_size = item.get("size")  # type: ignore[attr-defined]
                if raw_size is not None and str(raw_size).strip() != "":
                    entry_size = int(raw_size)  # type: ignore[arg-type]
            except Exception:
                entry_size = None
            for key in ("origin_name", "target_name"):
                normalized = self._history_name_key(item.get(key))
                if not normalized:
                    continue
                names.add(normalized)
                if entry_size is not None:
                    prev = sizes.get(normalized)
                    if prev is None or entry_size > prev:
                        sizes[normalized] = entry_size
        return names, sizes

    def _is_history_transferred(
        self,
        *,
        origin_name: str,
        target_name: str,
        size: int | None = None,
    ) -> bool:
        if not bool(self.task_data.get("skip_transferred_history_enabled")):
            return False
        candidates = {
            self._history_name_key(origin_name),
            self._history_name_key(target_name),
        }
        candidates.discard("")
        if not candidates:
            return False
        matched = [item for item in candidates if item in self.history_name_set]
        if not matched:
            return False
        # 同剧集已转存时：若当前候选体积明确更大，则不跳过（多链接择优更大文件）
        if size is not None:
            try:
                size_i = int(size)
            except Exception:
                size_i = None
            if size_i is not None:
                known = [self.history_size_by_key[k] for k in matched if k in self.history_size_by_key]
                if known and size_i > max(known):
                    return False
        return True

    def _remember_saved_history(self, *, saved_fids: list[str], plan: list[DramaPlanItem]) -> None:
        if not saved_fids or not plan:
            return
        saved_at = datetime.now(timezone.utc).isoformat()
        limit = min(len(saved_fids), len(plan))
        for idx in range(limit):
            saved_fid = str(saved_fids[idx] or "").strip() or None
            item = plan[idx]
            origin_name = str(item.origin_name or "").strip() or None
            target_name = str(item.target_name or "").strip() or None
            if not origin_name and not target_name:
                continue
            size = item.size
            try:
                size = int(size) if size is not None else None
            except Exception:
                size = None
            entry = {
                "origin_name": origin_name,
                "target_name": target_name,
                "saved_fid": saved_fid,
                "saved_at": saved_at,
                "size": size,
            }
            self.saved_history_entries.append(entry)
            for value in (origin_name, target_name):
                normalized = self._history_name_key(value)
                if not normalized:
                    continue
                self.history_name_set.add(normalized)
                if size is not None:
                    prev = self.history_size_by_key.get(normalized)
                    if prev is None or size > prev:
                        self.history_size_by_key[normalized] = size

    def _retry(
        self,
        *,
        action: str,
        fn: Callable[[], T],
        validate: Callable[[T], RetryResult] | None = None,
    ) -> T:
        return retry_call(
            action=action,
            fn=fn,
            validate=validate,
            attempts=int(getattr(settings, "drama_runtime_retry_max_attempts", 3) or 3),
            backoff_seconds=float(getattr(settings, "drama_runtime_retry_backoff_seconds", 1.0) or 1.0),
            max_backoff_seconds=float(getattr(settings, "drama_runtime_retry_max_backoff_seconds", 8.0) or 8.0),
            jitter_ratio=float(getattr(settings, "drama_runtime_retry_jitter_ratio", 0.2) or 0.2),
            emit=self._line,
            log=logger,
        )

    def _ls_dir(self, pdir_fid: str) -> dict[str, Any]:
        return self._retry(
            action="ls_dir",
            fn=lambda: self.adapter.ls_dir(pdir_fid, max_items=0) or {},
            validate=lambda r: _validate_code_status("ls_dir", r),
        )

    def _mkdir(self, savepath: str) -> dict[str, Any]:
        return self._retry(
            action="mkdir",
            fn=lambda: self.adapter.mkdir(savepath),
            validate=lambda r: _validate_code_status("mkdir", r),
        )

    def _query_task(self, job_id: str) -> dict[str, Any]:
        return self._retry(
            action="query_task",
            fn=lambda: self.adapter.query_task(str(job_id)) or {},
            validate=lambda r: _validate_code_status("query_task", r),
        )

    def _try_get_dir_fid(self, dir_path: str) -> str | None:
        fids = self._retry(action="get_fids", fn=lambda: self.adapter.get_fids([dir_path]) or [])
        for item in fids:
            if (item.get("file_path") or item.get("path")) == dir_path and item.get("fid"):
                return str(item["fid"])
        if fids and fids[0].get("fid"):
            return str(fids[0]["fid"])
        return None

    def _ensure_dest_dir_fid(self, savepath: str) -> str:
        existing = self._try_get_dir_fid(savepath)
        if existing:
            return existing
        response = self._mkdir(savepath)
        if not response:
            raise RuntimeError("创建目录失败")
        created = self._try_get_dir_fid(savepath)
        if created:
            return created
        raise RuntimeError("创建目录失败")

    def _create_dest_subdir_fid(self, relative_path: str) -> str | None:
        """在保存目录下创建（或获取）子目录 fid，用于首次转存时按规则过滤子目录内容"""
        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        relative = self._normalize_relative_dir(relative_path)
        full_path = re.sub(r"/{2,}", "/", f"/{savepath}/{relative}")
        try:
            return self._ensure_dest_dir_fid(full_path)
        except Exception as exc:
            self._line(f"FAIL: 创建目录失败 {full_path} err={str(exc).strip() or type(exc).__name__}")
            return None

    def _list_dest_names(self, dest_fid: str, ignore_extension: bool) -> set[str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        names: set[str] = set()
        for raw in raw_items:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if not name:
                continue
            names.add(_normalize_name(name, ignore_extension))
        return names

    def _fetch_share_items(self, *, pwd_id: str, stoken: str, pdir_fid: str) -> list[dict[str, Any]]:
        def _validate(detail: dict[str, Any]) -> RetryResult:
            if not isinstance(detail, dict):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail invalid response: {summarize_payload(detail)}")
            status = detail.get("status")
            if status is not None and status not in (200, "200"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail status={status} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            code = detail.get("code")
            if code is not None and code not in (0, "0"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail code={code} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            data = detail.get("data")
            if not isinstance(data, dict) or data.get("list") is None:
                return RetryResult(value=detail, ok=False, error_message=f"get_detail missing list: {summarize_payload(detail)}")
            return RetryResult(value=detail, ok=True)

        detail = self._retry(action="get_detail", fn=lambda: self.adapter.get_detail(pwd_id, stoken, pdir_fid or ""), validate=_validate)
        return (((detail or {}).get("data") or {}).get("list")) or []

    def _list_dest_dir_map(self, dest_fid: str) -> dict[str, str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        result: dict[str, str] = {}
        for raw in raw_items:
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if name and fid:
                result[name] = fid
        return result

    def _save_items(self, *, pwd_id: str, stoken: str, to_pdir_fid: str, items: list[dict[str, Any]]) -> None:
        plan: list[DramaPlanItem] = []
        all_dirs = True
        for raw in items:
            fid = str(_get_fid(raw)).strip()
            token = _get_fid_token(raw)
            name = _get_name(raw)
            if not _is_dir(raw):
                all_dirs = False
            if not fid:
                continue
            if not token:
                raise RuntimeError("分享列表缺少 fid_token，无法转存")
            item_size = None
            try:
                if raw.get("size") is not None and str(raw.get("size")).strip() != "":
                    item_size = int(raw.get("size"))
            except Exception:
                item_size = None
            plan.append(
                DramaPlanItem(
                    fid=fid,
                    fid_token=str(token),
                    origin_name=str(name),
                    target_name=str(name),
                    size=item_size,
                )
            )
        if not plan:
            return
        saved_fids = self._save_with_saved_fids(
            pwd_id=pwd_id,
            stoken=stoken,
            dest_root_fid=to_pdir_fid,
            plan=plan,
            allow_empty_result=all_dirs,
        )
        self._remember_saved_history(saved_fids=saved_fids, plan=plan)

    def _save_items_tolerant(self, *, pwd_id: str, stoken: str, to_pdir_fid: str, items: list[dict[str, Any]], context: str) -> bool:
        """子目录同步中的容错转存：单项失败记日志并计数，不中断整个任务。"""
        try:
            self._save_items(pwd_id=pwd_id, stoken=stoken, to_pdir_fid=to_pdir_fid, items=items)
            return True
        except Exception as exc:
            self._subdir_sync_failures += 1
            self._line(f"FAIL: 转存失败 {context} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _call_save_file(
        self,
        *,
        fid_list: list[str],
        fid_token_list: list[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: list[str],
    ) -> dict[str, Any]:
        try:
            params = inspect.signature(self.adapter.save_file).parameters
            if "file_names" in params:
                return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except Exception:
            pass
        try:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except TypeError:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken)

    def _extract_saved_fids(
        self,
        *,
        save_file_return: dict[str, Any] | None,
        query_task_return: dict[str, Any] | None,
    ) -> tuple[list[str], str]:
        def _normalize_saved_fids(values: Any) -> list[str]:
            if not isinstance(values, list):
                return []
            return [str(x).strip() for x in values]

        data = (save_file_return or {}).get("data") or {}
        if data.get("_sync") and data.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(data.get("save_as_top_fids"))
            return fids, "save_file.data.save_as_top_fids"

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        qdata = (query_task_return or {}).get("data") or {}
        save_as = (qdata.get("save_as") or {}) if isinstance(qdata, dict) else {}
        if drive_type == "uc":
            if save_as.get("save_as_select_top_fids") is not None:
                fids = _normalize_saved_fids(save_as.get("save_as_select_top_fids"))
                return fids, "query_task.data.save_as.save_as_select_top_fids"
        if save_as.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(save_as.get("save_as_top_fids"))
            return fids, "query_task.data.save_as.save_as_top_fids"
        return [], "missing"

    def _recover_saved_fids_from_dir(
        self,
        *,
        dest_fid: str,
        file_names: list[str],
    ) -> tuple[list[str], str]:
        align = getattr(self.adapter, "align_saved_fids_from_dir", None)
        if not callable(align) or not file_names:
            return [], "missing"
        try:
            aligned = align(
                str(dest_fid),
                file_names,
                before_items={},
                max_items=1000,
                timeout_seconds=8,
                interval_seconds=0.5,
                accept_partial_best=True,
            )
        except Exception:
            return [], "missing"
        if not isinstance(aligned, list):
            return [], "missing"
        return [str(x).strip() for x in aligned], "adapter.align_saved_fids_from_dir"

    def _save_with_saved_fids(
        self,
        *,
        pwd_id: str,
        stoken: str,
        dest_root_fid: str,
        plan: list[DramaPlanItem],
        allow_empty_result: bool = False,
    ) -> list[str]:
        fid_list = [item.fid for item in plan]
        fid_token_list = [item.fid_token or "" for item in plan]
        file_names = [item.origin_name for item in plan]
        if any(not token for token in fid_token_list):
            raise RuntimeError("分享列表缺少 fid_token，无法转存")

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        actual_save_fid = str(dest_root_fid)
        share_folder_fid = None
        if drive_type == "uc" and hasattr(self.adapter, "get_or_create_share_folder") and hasattr(self.adapter, "move_files_to_target"):
            share_folder_fid = self.adapter.get_or_create_share_folder()
            if share_folder_fid:
                actual_save_fid = str(share_folder_fid)
                self._line("使用中转目录: 来自：分享")
            else:
                self._line("获取中转目录失败，直接转存到目标目录")

        saved_fids: list[str] = []
        err_msg: str | None = None
        idx = 0
        while idx < len(fid_list):
            batch_fids = fid_list[idx : idx + 100]
            batch_tokens = fid_token_list[idx : idx + 100]
            batch_names = file_names[idx : idx + 100]
            idx += 100

            save_ret = self._call_save_file(
                fid_list=batch_fids,
                fid_token_list=batch_tokens,
                to_pdir_fid=actual_save_fid,
                pwd_id=str(pwd_id),
                stoken=str(stoken),
                file_names=batch_names,
            ) or {}
            if (save_ret.get("code") not in (0, "0", None)) or (save_ret.get("status") not in (200, "200", None)):
                err_msg = str(save_ret.get("message") or "转存失败")
                break

            qret = None
            job_id = (
                (save_ret.get("data") or {}).get("task_id")
                or (save_ret.get("data") or {}).get("taskId")
                or save_ret.get("task_id")
                or save_ret.get("taskId")
                or ""
            ).strip()
            if job_id:
                self._line(f"转存任务 id: {job_id}")
                qret = self._query_task(str(job_id))
                status = ((qret.get("data") or {}).get("status"))
                if status not in (2, "2", None):
                    err_msg = str((qret.get("data") or {}).get("message") or qret.get("message") or "转存任务失败")
                    break

            batch_saved, source = self._extract_saved_fids(save_file_return=save_ret, query_task_return=qret)
            matched_saved = sum(1 for fid in batch_saved if str(fid or "").strip())
            if matched_saved < len(batch_names):
                recovered, recovered_source = self._recover_saved_fids_from_dir(dest_fid=actual_save_fid, file_names=batch_names)
                recovered_matched = sum(1 for fid in recovered if str(fid or "").strip())
                if recovered_matched > matched_saved:
                    batch_saved = recovered
                    source = recovered_source
                    matched_saved = recovered_matched
            if batch_saved:
                self._line(f"saved_fids: {matched_saved}/{len(batch_saved)}（来源={source}）")
            else:
                self._line(f"saved_fids: 0（来源={source}）")
            saved_fids.extend(batch_saved)

        if err_msg:
            raise RuntimeError(err_msg)
        matched_total = sum(1 for fid in saved_fids if str(fid or "").strip())
        if matched_total <= 0:
            if allow_empty_result:
                self._line("提示: 转存任务完成但未返回转存后 fid 列表，当前按目录转存兜底继续")
                return []
            raise RuntimeError("转存任务完成但未返回转存后 fid 列表")

        if share_folder_fid and drive_type == "uc":
            self._set_stage("move_files")
            self._section("移动到目标目录")
            move_fids = [fid for fid in saved_fids if str(fid or "").strip()]
            self._line(f"移动文件数: {len(move_fids)}")
            move_ret = self.adapter.move_files_to_target(move_fids, str(dest_root_fid)) or {}
            if move_ret.get("code") not in (0, "0", None):
                raise RuntimeError(str(move_ret.get("message") or "移动失败"))

        if len(saved_fids) != len(plan):
            self._line(f"提示: saved_fids={len(saved_fids)} 与计划数={len(plan)} 不一致，将仅对齐前 {min(len(saved_fids), len(plan))} 项")
        elif matched_total != len(plan):
            self._line(f"提示: 已识别转存结果 {matched_total}/{len(plan)}，未识别项将跳过按 fid 后处理")
        self.transfer_count += matched_total
        return saved_fids

    def _sync_share_dir(
        self,
        *,
        pwd_id: str,
        stoken: str,
        share_dir_fid: str,
        share_dir_name: str,
        dest_dir_fid: str,
        dest_dir_name: str,
        ignore_extension: bool,
        tree: Tree,
        parent_node: str,
        depth: int,
        dest_relative_path: str,
        file_pattern: re.Pattern[str] | None = None,
        subdir_pattern: re.Pattern[str] | None = None,
    ) -> None:
        if depth > 3:
            return
        share_items = self._fetch_share_items(pwd_id=pwd_id, stoken=stoken, pdir_fid=share_dir_fid)
        dest_dir_map = self._list_dest_dir_map(dest_dir_fid)
        # 文件去重始终按去后缀剧名（含 .iso/.zip/.ios 等）
        dest_file_names = self._list_dest_names(dest_dir_fid, True)

        for raw in natsorted(share_items, key=lambda x: _get_name(x)):
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid:
                continue
            if _is_dir(raw):
                # 嵌套目录需命中 update_subdir 才继续递归/转存
                if subdir_pattern and not subdir_pattern.search(name):
                    self._line(f"跳过: 子目录未命中 update_subdir {share_dir_name}/{name}")
                    continue
                existing_dest_fid = dest_dir_map.get(name)
                if existing_dest_fid:
                    node_id = f"dir-{dest_dir_name}-{fid}"
                    tree.create_node(f"📁{name}", node_id, parent=parent_node)
                    self._sync_share_dir(
                        pwd_id=pwd_id,
                        stoken=stoken,
                        share_dir_fid=fid,
                        share_dir_name=name,
                        dest_dir_fid=existing_dest_fid,
                        dest_dir_name=name,
                        ignore_extension=ignore_extension,
                        tree=tree,
                        parent_node=node_id,
                        depth=depth + 1,
                        dest_relative_path=self._join_relative_dir(dest_relative_path, name),
                        file_pattern=file_pattern,
                        subdir_pattern=subdir_pattern,
                    )
                    continue
                child_relative = self._join_relative_dir(dest_relative_path, name)
                self._mark_changed_dir(dest_relative_path)
                self._mark_changed_dir(child_relative)
                if file_pattern is not None or subdir_pattern is not None:
                    # 首次转存也按规则过滤：先创建目标子目录，再递归筛选转存
                    new_dest_fid = self._create_dest_subdir_fid(child_relative)
                    if new_dest_fid:
                        node_id = f"dir-new-{dest_dir_name}-{fid}"
                        tree.create_node(f"📁{name}", node_id, parent=parent_node)
                        self._sync_share_dir(
                            pwd_id=pwd_id,
                            stoken=stoken,
                            share_dir_fid=fid,
                            share_dir_name=name,
                            dest_dir_fid=new_dest_fid,
                            dest_dir_name=name,
                            ignore_extension=ignore_extension,
                            tree=tree,
                            parent_node=node_id,
                            depth=depth + 1,
                            dest_relative_path=child_relative,
                            file_pattern=file_pattern,
                            subdir_pattern=subdir_pattern,
                        )
                        continue
                    self._line(f"提示: 创建目录失败，回退整目录转存 {share_dir_name}/{name}")
                if not self._save_items_tolerant(
                    pwd_id=pwd_id, stoken=stoken, to_pdir_fid=dest_dir_fid, items=[raw],
                    context=f"{share_dir_name}/{name}",
                ):
                    continue
                self._line(f"转存目录: {share_dir_name}/{name}")
                tree.create_node(f"📁{name}", f"dir-new-{dest_dir_name}-{fid}", parent=parent_node)
                continue
            # 子目录内文件仍按 pattern 过滤（仅过滤，不重命名）
            if file_pattern and not file_pattern.search(name):
                self._line(f"跳过: 未命中过滤规则 {share_dir_name}/{name}")
                continue
            if _normalize_name(name, True) in dest_file_names:
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            cand_size = None
            try:
                if raw.get("size") is not None and str(raw.get("size")).strip() != "":
                    cand_size = int(raw.get("size"))
            except Exception:
                cand_size = None
            if self._is_history_transferred(origin_name=name, target_name=name, size=cand_size):
                self._line(f"跳过: 历史已转存 origin={name} target={name}")
                continue
            self._mark_changed_dir(dest_relative_path)
            if not self._save_items_tolerant(
                pwd_id=pwd_id, stoken=stoken, to_pdir_fid=dest_dir_fid, items=[raw],
                context=f"{share_dir_name}/{name}",
            ):
                continue
            self._line(f"转存: {share_dir_name}/{name}")
            tree.create_node(f"{name} -> {name}", f"file-{dest_dir_name}-{fid}", parent=parent_node)

    def _compile_subdir_file_pattern(self) -> re.Pattern[str] | None:
        """子目录内容过滤规则：子目录内文件沿用任务 pattern（含魔法正则转换）过滤"""
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        pattern, _replace = mr.magic_regex_conv(pattern, replace)
        if not str(pattern or "").strip():
            return None
        try:
            return re.compile(pattern)
        except re.error:
            self._line(f"提示: pattern 正则不合法，子目录内容不做过滤 pattern={pattern}")
            return None

    def _iter_files(self, items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for raw in items:
            if _is_dir(raw):
                continue
            fid = _get_fid(raw)
            name = _get_name(raw)
            if not fid or not name:
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            result.append(raw)
        return result

    def _plan_transfer(self, *, share_files: list[dict[str, Any]], dest_file_list: list[dict[str, Any]]) -> list[DramaPlanItem]:
        taskname = str(self.task_data.get("taskname") or "")
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        ignore_extension = bool(self.task_data.get("ignore_extension"))
        update_subdir = str(self.task_data.get("update_subdir") or "").strip()
        startfid = str(self.task_data.get("startfid") or "").strip()
        try:
            start_index = int(self.task_data.get("sort_index") or 1)
        except (TypeError, ValueError):
            start_index = 1

        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(taskname)
        pattern, replace = mr.magic_regex_conv(pattern, replace)
        filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
        compiled_search = re.compile(pattern) if pattern else None
        compiled_subdir = re.compile(update_subdir) if update_subdir else None
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        tmdb_tv_seasons = self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None
        tmdb_year = int(self.task_data.get("tmdb_year")) if isinstance(self.task_data.get("tmdb_year"), int) else None
        tmdb_media_type = str(self.task_data.get("tmdb_media_type") or "").strip().lower()

        def _to_ts(v):
            try:
                return float(v)
            except Exception:
                return None

        def _rename_preview(origin_name: str) -> str:
            if filter_only_mode:
                return origin_name
            if (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
                if not _is_video_name(origin_name):
                    return origin_name
                try:
                    from app.extensions.runtime.guessit_fallback import guessit_media_target

                    target = guessit_media_target(
                        origin_name,
                        media_type=tmdb_media_type,
                        tmdb_title=tmdb_series_title,
                        tmdb_year=tmdb_year,
                        tv_seasons=tmdb_tv_seasons,
                        tv_rename_template=str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                        movie_rename_template=str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                        trace_tag="drama_plan",
                    )
                    return target or mr.sub(pattern, replace, origin_name)
                except Exception:
                    return mr.sub(pattern, replace, origin_name)
            return mr.sub(pattern, replace, origin_name)

        start_episode_key = resolve_start_episode_key(
            startfid,
            share_files=share_files,
            rename_name=_rename_preview,
            get_fid=_get_fid,
            get_name=_get_name,
        )
        if startfid and start_episode_key is None:
            self._line(f"提示: 起始锚点无法解析为集数，已忽略 start={startfid}")
        elif start_episode_key is not None:
            self._line(
                f"起始集数过滤: >= {format_episode_anchor(start_episode_key[0], start_episode_key[1])} "
                f"(原始={startfid})"
            )

        dest_filename_list = []
        for raw in dest_file_list:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if name:
                dest_filename_list.append(name)

        candidates: list[dict[str, Any]] = []
        for raw in share_files:
            fid = _get_fid(raw)
            origin_name = _get_name(raw)
            fid_token = _get_fid_token(raw)
            updated_at = _get_updated_at(raw)
            if not fid or not origin_name:
                continue
            search_re = compiled_subdir if (compiled_subdir and _is_dir(raw)) else compiled_search
            if search_re and not search_re.search(origin_name):
                continue
            file_name_re = origin_name
            if not _is_dir(raw):
                if filter_only_mode:
                    file_name_re = origin_name
                elif (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
                    if not _is_video_name(origin_name):
                        self._line(f"跳过: guessit 兜底仅处理视频文件 {origin_name}")
                        continue
                    file_name_re = _rename_preview(origin_name)
                else:
                    file_name_re = _rename_preview(origin_name)
                if start_episode_key is not None:
                    file_key = episode_key_from_renamed_name(file_name_re)
                    if is_before_start_episode(file_key, start_episode_key):
                        continue
            cand_size = None
            try:
                if raw.get("size") is not None and str(raw.get("size")).strip() != "":
                    cand_size = int(raw.get("size"))
            except Exception:
                cand_size = None
            if self._is_history_transferred(
                origin_name=origin_name,
                target_name=file_name_re,
                size=cand_size,
            ):
                self._line(f"跳过: 历史已转存 origin={origin_name} target={file_name_re}")
                continue
            # 转存前去重：以「重命名后的文件名去后缀」为准（单链/多链一致）
            if not _is_dir(raw):
                renamed_stem = _normalize_name(file_name_re, True)
                if renamed_stem and any(
                    _normalize_name(str(x or ""), True) == renamed_stem for x in dest_filename_list
                ):
                    self._line(f"跳过: 目标已存在同名剧集（去后缀） {file_name_re}")
                    continue
                if mr.is_exists(file_name_re, dest_filename_list, True):
                    self._line(f"跳过: 目标已存在同名剧集 {file_name_re}")
                    continue
            elif mr.is_exists(file_name_re, dest_filename_list, ignore_extension):
                continue
            candidates.append(
                {
                    "fid": fid,
                    "fid_token": fid_token,
                    "file_name": origin_name,
                    "file_name_re": file_name_re,
                    "updated_at": updated_at,
                    "size": cand_size if cand_size is not None else raw.get("size"),
                    "dir": False,
                }
            )

        def _to_size(v):
            try:
                return int(v)
            except Exception:
                return None

        # 多链接/多后缀：同 stem 只保留体积/时间最优的一份
        best: dict[str, tuple[tuple[float, float], int]] = {}
        for idx, f in enumerate(candidates):
            target = str(f.get("file_name_re") or "")
            if not target:
                continue
            key = os.path.splitext(target)[0].strip().lower() or target.strip().lower()
            sz = _to_size(f.get("size"))
            ts = _to_ts(f.get("updated_at"))
            score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
            prev = best.get(key)
            if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
                best[key] = (score, idx)
        keep_idx = set(v[1] for v in best.values())
        dropped = len(candidates) - len(keep_idx)
        if dropped > 0:
            self._line(f"同名不同后缀去重: 跳过 {dropped} 个重复剧集文件")
        candidates = [f for idx, f in enumerate(candidates) if idx in keep_idx]

        if re.search(r"\{I+\}", replace or ""):
            dest_for_index = [{"file_name": _get_name(raw), "dir": _is_dir(raw)} for raw in dest_file_list if _get_name(raw)]
            mr.set_dir_file_list(dest_for_index, replace, start_index=start_index)
            mr.sort_file_list(candidates, start_index=start_index)

        plan: list[DramaPlanItem] = []
        for f in candidates:
            plan_size = None
            try:
                if f.get("size") is not None and str(f.get("size")).strip() != "":
                    plan_size = int(f.get("size"))
            except Exception:
                plan_size = None
            plan.append(
                DramaPlanItem(
                    fid=str(f["fid"]),
                    fid_token=(str(f.get("fid_token")) if f.get("fid_token") is not None else None),
                    origin_name=str(f["file_name"]),
                    target_name=str(f["file_name_re"]),
                    size=plan_size,
                )
            )
        return plan

    def _rename_one(self, *, fid: str, origin: str, target: str) -> bool:
        fid = str(fid or "").strip()
        origin = str(origin or "")
        target = str(target or "")
        if not fid or not origin or not target or origin == target:
            return True
        try:
            self._retry(
                action="rename",
                fn=lambda: self.adapter.rename(fid, target),
                validate=lambda r: _validate_code_status("rename", r),
            )
            return True
        except Exception as exc:
            self._line(f"FAIL: 重命名失败 {origin} → {target} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _rename_by_fids(self, *, saved_fids: list[str], plan: list[DramaPlanItem], dest_root_fid: str) -> None:
        dest_root_fid = str(dest_root_fid or "").strip()
        if not dest_root_fid:
            return

        def _snapshot_dest() -> tuple[dict[str, str], dict[str, str]]:
            by_fid: dict[str, str] = {}
            by_name: dict[str, str] = {}
            listing = self._ls_dir(dest_root_fid)
            items = (((listing or {}).get("data") or {}).get("list")) or []
            for raw in items:
                if _is_dir(raw):
                    continue
                fid = str(_get_fid(raw) or "").strip()
                if not fid:
                    continue
                name = str(_get_name(raw) or "")
                by_fid[fid] = name
                if name:
                    by_name.setdefault(name, fid)
            return by_fid, by_name

        def _is_renamed(fid: str, origin: str, target: str, by_fid: dict[str, str], by_name: dict[str, str]) -> bool:
            # 必须以目录实名为准：目标名存在，且源名已不在目录中（或该 fid 已是目标名）
            if by_fid.get(fid) == target:
                return origin not in by_name or origin == target
            if target in by_name and origin not in by_name:
                return True
            return False

        # 转存后稍等再列目录，按「原文件名」对齐 fid，避免 save_as_top_fids 顺序/缓存导致改错文件
        import time as _time

        _time.sleep(0.4)
        try:
            fid_name, name_fid = _snapshot_dest()
        except Exception as exc:
            self._line(f"INFO: 重命名前无法读取目标目录 err={str(exc).strip() or type(exc).__name__}")
            fid_name, name_fid = {}, {}

        attempted: list[tuple[str, str, str]] = []
        limit = min(len(saved_fids), len(plan))
        for i in range(limit):
            origin = str(plan[i].origin_name or "")
            target = str(plan[i].target_name or "")
            if not origin or not target or origin == target:
                continue
            # 优先用目录里仍叫 origin 的 fid；其次才用转存返回的 fid
            fid = str(name_fid.get(origin) or saved_fids[i] or "").strip()
            if not fid:
                self._line(f"WARN: 找不到待重命名文件 {origin}，跳过")
                continue
            # 目标名已存在且源名不在：视为已完成（可能网盘侧自动处理过）
            if target in name_fid and origin not in name_fid:
                self._line(f"跳过重命名：目录已是目标名 {target}")
                attempted.append((fid, origin, target))
                continue
            attempted.append((fid, origin, target))
            self._line(f"重命名：{origin} → {target}")
            self._rename_one(fid=fid, origin=origin, target=target)

        if not attempted:
            return

        _time.sleep(0.3)
        try:
            fid_name, name_fid = _snapshot_dest()
        except Exception as exc:
            self._line(f"INFO: 重命名校验失败，无法读取目标目录 err={str(exc).strip() or type(exc).__name__}")
            fid_name, name_fid = {}, {}

        need_retry: list[tuple[str, str, str]] = []
        for fid, origin, target in attempted:
            actual = fid_name.get(fid) or ("已是目标名" if target in name_fid and origin not in name_fid else "未找到")
            if _is_renamed(fid, origin, target, fid_name, name_fid):
                self._line(f"校验通过：{origin} → {target}（目录实名={actual if actual != '已是目标名' else target}）")
                continue
            self._line(f"校验未通过：{origin} → {target}（目录实名={actual}）")
            need_retry.append((fid, origin, target))

        retry_success = 0
        retry_failed = 0
        if need_retry:
            self._line(f"二次校验：待重试 {len(need_retry)}/{len(attempted)}")
            for fid, origin, target in need_retry:
                self._line(f"重试重命名：{origin} → {target}")
                retry_fid = name_fid.get(origin) or fid
                if self._rename_one(fid=retry_fid, origin=origin, target=target):
                    retry_success += 1
                else:
                    retry_failed += 1
            _time.sleep(0.3)
            try:
                fid_name, name_fid = _snapshot_dest()
            except Exception:
                pass

        final_ok = 0
        final_failed = 0
        for fid, origin, target in attempted:
            if _is_renamed(fid, origin, target, fid_name, name_fid):
                final_ok += 1
            else:
                final_failed += 1
                still = fid_name.get(fid) or (origin if origin in name_fid else "?")
                self._line(f"FAIL: 重命名最终未生效 {origin} → {target}（目录仍为 {still}）")

        self._line(
            f"重命名摘要: 成功 {final_ok}/{len(attempted)}"
            + (f"，失败 {final_failed}" if final_failed else "")
            + (f"，重试成功 {retry_success}" if retry_success else "")
            + (f"，重试失败 {retry_failed}" if retry_failed else "")
        )



    def execute(self) -> Tree:
        self._set_stage("validate_schedule")
        self._section("验证调度条件")
        if bool(self.task_data.get("schedule_prechecked")):
            self._line("已通过前置调度检查")
        else:
            skip_reason = evaluate_drama_schedule_skip_reason(self.task_data, line=self._line)
            if skip_reason:
                raise SkipTask(skip_reason)

        self._set_stage("share_parse")
        self._section("解析分享链接")
        pwd_id, passcode, extracted_pdir_fid, _ = self.adapter.extract_url(self.task_data.get("shareurl") or "")
        if not pwd_id:
            raise bad_request("TASK_SHAREURL_INVALID", "无法解析分享链接")
        self._line(f"pwd_id: {pwd_id}")
        self._line(f"pdir_fid: {extracted_pdir_fid or ''}")

        self._set_stage("get_stoken")
        self._section("获取分享 token")
        def _validate_stoken(resp: dict[str, Any]) -> RetryResult:
            st = ((resp or {}).get("data") or {}).get("stoken")
            if st:
                return RetryResult(value=resp, ok=True)
            msg = (resp or {}).get("message") or "获取分享 token 失败"
            return RetryResult(value=resp, ok=False, error_message=f"{msg} resp={summarize_payload(resp)}")

        token_response = self._retry(action="get_stoken", fn=lambda: self.adapter.get_stoken(pwd_id, passcode or ""), validate=_validate_stoken)
        stoken = ((token_response or {}).get("data") or {}).get("stoken")
        if not stoken:
            message = (token_response or {}).get("message") or "获取分享 token 失败"
            raise RuntimeError(str(message))
        self._line("OK: stoken 获取成功")

        pdir_fid = str(extracted_pdir_fid or "")

        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        self._set_stage("ensure_dest_dir")
        self._section("准备保存目录")
        self._line(f"保存路径: {savepath}")
        dest_root_fid = self._ensure_dest_dir_fid(savepath)
        self._line(f"目标目录 fid: {dest_root_fid}")
        try:
            normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
            if not hasattr(self.adapter, "savepath_fid") or not isinstance(getattr(self.adapter, "savepath_fid"), dict):
                setattr(self.adapter, "savepath_fid", {"/": "0"})
            self.adapter.savepath_fid[normalized_savepath] = str(dest_root_fid)
            if str(savepath).strip() and savepath != normalized_savepath:
                self.adapter.savepath_fid[str(savepath)] = str(dest_root_fid)
        except Exception:
            pass
        ignore_extension = bool(self.task_data.get("ignore_extension"))
        dest_listing = self._ls_dir(dest_root_fid)
        dest_file_list = (((dest_listing or {}).get("data") or {}).get("list")) or []
        dest_dir_map = {}
        dest_names = set()
        for raw in dest_file_list:
            name = _get_name(raw)
            if not name:
                continue
            if _is_dir(raw):
                fid = _get_fid(raw)
                if fid:
                    dest_dir_map[name] = fid
                continue
            dest_names.add(_normalize_name(name, ignore_extension))

        self._set_stage("fetch_share_items")
        self._section("读取分享列表")
        share_items = self._fetch_share_items(pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=pdir_fid)
        self._line(f"分享列表项数: {len(share_items)}")

        tree = Tree()
        tree.create_node(str(self.task_data.get("taskname") or ""), "root")

        update_subdir = (self.task_data.get("update_subdir") or "").strip()
        extra = self.task_data.get("extra") or {}
        mode = str((extra.get("update_subdir_resave_mode") or "none")).strip()
        compiled_subdir = re.compile(update_subdir) if update_subdir else None

        root_files = [raw for raw in share_items if not _is_dir(raw)]
        self._set_stage("plan_transfer")
        self._section("生成转存计划")
        plan = self._plan_transfer(share_files=self._iter_files(root_files), dest_file_list=dest_file_list)
        self._line(f"待转存文件数: {len(plan)}")
        if plan:
            self._line_file_details([(item.origin_name, item.target_name) for item in plan])
            self._mark_changed_dir("")
            self._set_stage("save_file")
            self._section("执行转存")
            saved_fids = self._save_with_saved_fids(pwd_id=str(pwd_id), stoken=str(stoken), dest_root_fid=dest_root_fid, plan=plan)
            self._remember_saved_history(saved_fids=saved_fids, plan=plan)
            self._set_stage("rename")
            self._section("重命名")
            self._rename_by_fids(saved_fids=saved_fids, plan=plan, dest_root_fid=dest_root_fid)
            limit = min(len(plan), len(saved_fids))
            for i in range(limit):
                item = plan[i]
                saved_fid = str(saved_fids[i] or "").strip()
                data = {
                    "fid": saved_fid,
                    "file_name": item.origin_name,
                    "file_name_re": item.target_name,
                    "is_dir": False,
                }
                tree.create_node(f"{i + 1}. {item.origin_name} -> {item.target_name}", f"item-{i + 1}", parent="root", data=data)

        if compiled_subdir:
            self._set_stage("subdir_sync")
            self._section("子目录转存")
            subdir_file_pattern = self._compile_subdir_file_pattern()
            if subdir_file_pattern is not None:
                self._line(f"子目录内容过滤规则: {subdir_file_pattern.pattern}")
            for raw in natsorted(share_items, key=lambda x: _get_name(x)):
                if not _is_dir(raw):
                    continue
                name = _get_name(raw)
                fid = _get_fid(raw)
                if not name or not fid:
                    continue
                if not compiled_subdir.search(name):
                    continue
                if mode == "delete_then_resave":
                    existing_dest_fid = dest_dir_map.get(name)
                    if existing_dest_fid:
                        self.adapter.delete([existing_dest_fid])
                    self._mark_changed_dir("")
                    self._mark_changed_dir(name)
                    # 重存同样按规则过滤：先建目标子目录，再递归筛选转存
                    new_dest_fid = self._create_dest_subdir_fid(name)
                    if new_dest_fid:
                        node_id = f"dir-resave-{fid}"
                        tree.create_node(f"📁{name}（重存）", node_id, parent="root")
                        self._sync_share_dir(
                            pwd_id=str(pwd_id),
                            stoken=str(stoken),
                            share_dir_fid=fid,
                            share_dir_name=name,
                            dest_dir_fid=new_dest_fid,
                            dest_dir_name=name,
                            ignore_extension=ignore_extension,
                            tree=tree,
                            parent_node=node_id,
                            depth=0,
                            dest_relative_path=name,
                            file_pattern=subdir_file_pattern,
                            subdir_pattern=compiled_subdir,
                        )
                        continue
                    self._line(f"提示: 创建目录失败，回退整目录转存 {name}")
                    if not self._save_items_tolerant(pwd_id=str(pwd_id), stoken=str(stoken), to_pdir_fid=dest_root_fid, items=[raw], context=name):
                        continue
                    self._line(f"转存目录: {name}（重存）")
                    tree.create_node(f"📁{name}（重存）", f"dir-resave-{fid}", parent="root")
                    continue
                existing_dest_fid = dest_dir_map.get(name)
                if existing_dest_fid:
                    node_id = f"dir-sync-{fid}"
                    tree.create_node(f"📁{name}（检查）", node_id, parent="root")
                    self._sync_share_dir(
                        pwd_id=str(pwd_id),
                        stoken=str(stoken),
                        share_dir_fid=fid,
                        share_dir_name=name,
                        dest_dir_fid=existing_dest_fid,
                        dest_dir_name=name,
                        ignore_extension=ignore_extension,
                        tree=tree,
                        parent_node=node_id,
                        depth=0,
                        dest_relative_path=name,
                        file_pattern=subdir_file_pattern,
                        subdir_pattern=compiled_subdir,
                    )
                    continue
                self._mark_changed_dir("")
                self._mark_changed_dir(name)
                # 首次转存也按规则过滤：先创建目标子目录，再递归筛选转存
                new_dest_fid = self._create_dest_subdir_fid(name)
                if new_dest_fid:
                    node_id = f"dir-new-{fid}"
                    tree.create_node(f"📁{name}", node_id, parent="root")
                    self._sync_share_dir(
                        pwd_id=str(pwd_id),
                        stoken=str(stoken),
                        share_dir_fid=fid,
                        share_dir_name=name,
                        dest_dir_fid=new_dest_fid,
                        dest_dir_name=name,
                        ignore_extension=ignore_extension,
                        tree=tree,
                        parent_node=node_id,
                        depth=0,
                        dest_relative_path=name,
                        file_pattern=subdir_file_pattern,
                        subdir_pattern=compiled_subdir,
                    )
                    continue
                self._line(f"提示: 创建目录失败，回退整目录转存 {name}")
                if not self._save_items_tolerant(pwd_id=str(pwd_id), stoken=str(stoken), to_pdir_fid=dest_root_fid, items=[raw], context=name):
                    continue
                self._line(f"转存目录: {name}")
                tree.create_node(f"📁{name}", f"dir-new-{fid}", parent="root")

            if self._subdir_sync_failures:
                self._line(f"提示: 子目录转存存在 {self._subdir_sync_failures} 项失败，已跳过，下次运行将自动重试")

        if tree.size() <= 1:
            tree.create_node("无可转存文件", "empty", parent="root")
            self._line("无可转存文件")
        else:
            self._section("转存结果")
            self._line(f"本次新增文件数: {self.transfer_count}")
            if self.saved_history_entries:
                self._line_file_details(
                    [
                        (str(entry.get("origin_name") or ""), str(entry.get("target_name") or ""))
                        for entry in self.saved_history_entries
                    ]
                )
        setattr(tree, "_changed_relative_dirs", sorted(self.changed_relative_dirs))
        setattr(tree, "_transferred_history_entries", list(self.saved_history_entries))
        self._set_stage("end")
        return tree
