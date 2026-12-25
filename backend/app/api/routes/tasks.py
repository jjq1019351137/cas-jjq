import json
import logging
import os
import queue
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
import re
from sqlalchemy import and_, func, or_, select, update as sa_update
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.errors import bad_request, not_found
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.core.settings import settings
from app.db.session import get_db
from app.db.session import SessionLocal
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.magic_rename import MagicRename
from app.services.start_episode_filter import (
    episode_key_from_renamed_name,
    format_episode_anchor,
    is_before_start_episode,
    resolve_start_episode_key,
)
from app.models.drive_account import DriveAccount
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.models.tmdb_media_cache import TMDBMediaCache
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.extensions.runtime.task_executor import TaskExecutor
from app.schemas.task_browse import (
    DriveBrowseIn,
    DriveBrowseOut,
    DriveMkdirIn,
    DriveMkdirOut,
    SharePreviewBatchIn,
    SharePreviewBatchItemOut,
    SharePreviewBatchOut,
    SharePreviewIn,
    SharePreviewItemOut,
    SharePreviewOut,
)
from app.schemas.task_magic_regex import MagicRegexOut, MagicRegexRuleOut
from app.schemas.task_scheduler import TaskSchedulerSettingOut, TaskSchedulerSettingUpdateIn
from app.schemas.task import (
    SavepathSnapshotSyncItemOut,
    SavepathSnapshotSyncOut,
    StopCompletedDramaTasksOut,
    TaskAutoRepairIn,
    TaskCreateIn,
    TaskExecutionOut,
    TaskOut,
    TaskShareUrlActivateIn,
    TaskShareUrlOut,
    TaskShareUrlsCheckIn,
    TaskShareUrlsCheckItemOut,
    TaskShareUrlsCheckOut,
    TaskStatusIn,
    TaskUpdateIn,
)
from app.schemas.resource_search import TaskSuggestionListOut, TaskSuggestionVerifyIn, TaskSuggestionVerifyOut
from app.schemas.task_repair import RepairBannedTasksOut
from app.services import audit
from app.services.notifications.sender import send_runtime
from app.services.notifications.task_notify import DRAMA_NOTIFY_TITLE, build_task_section
from app.services.drama_linked_pipeline import run_drama_linked_pipeline
from app.services.sync_task_triggers import should_trigger_linked_sync_for_drama_execution, trigger_sync_tasks_by_sync_uids
from app.services.share_preview_batch import cache_clear as _preview_batch_cache_clear
from app.services.share_preview_batch import preview_share_batch
from app.services.drive_browse import browse_drive_directory
from app.services.drama_update_progress import build_drama_update_progress
from app.services.drama_share_repair import repair_banned_drama_tasks
from app.services.task_scheduler import get_or_create_task_scheduler_setting, update_task_scheduler_setting
from app.services.task_share_links import check_task_share_links, load_share_links, promote_link
from app.services.resource_search import fetch_task_suggestions, verify_task_suggestions
from app.services.tasks import create_task, delete_task, get_task, list_tasks_recent_executions, set_task_auto_repair, set_task_enabled, update_task
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

router = APIRouter()
logger = logging.getLogger(__name__)


def _share_preview_batch_cache_clear() -> None:
    _preview_batch_cache_clear()


def _execution_out(item) -> TaskExecutionOut:
    return TaskExecutionOut(
        id=item.id,
        task_id=item.task_id,
        status=item.status,
        started_at=item.started_at,
        finished_at=item.finished_at,
        tree_summary=item.tree_summary,
        message=item.message,
        stage=getattr(item, "stage", None),
        run_log=getattr(item, "run_log", None),
        adapter_snapshot=json.loads(item.adapter_snapshot) if item.adapter_snapshot else {},
        plugins_snapshot=json.loads(item.plugins_snapshot) if item.plugins_snapshot else [],
    )


def _tmdb_lang_pair(db: Session) -> tuple[str, str]:
    cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    language = str(cfg.get("language") or "zh-CN").strip() or "zh-CN"
    poster_language = str(cfg.get("poster_language") or "zh-CN").strip() or "zh-CN"
    return language, poster_language


def _tmdb_cache_key(item) -> tuple[str, int] | None:
    tmdb_id = getattr(item, "tmdb_id", None)
    if tmdb_id is None:
        return None
    try:
        tid = int(tmdb_id)
    except Exception:
        return None
    if tid <= 0:
        return None
    mt = str(getattr(item, "tmdb_media_type", None) or "").strip().lower()
    if mt not in ("movie", "tv"):
        return None
    return mt, tid


def _load_tmdb_status_map(db: Session, items: list[object]) -> dict[tuple[str, int], str | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        key = _tmdb_cache_key(item)
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = _tmdb_lang_pair(db)
    tv_ids = [tid for mt, tid in keys if mt == "tv"]
    movie_ids = [tid for mt, tid in keys if mt == "movie"]
    conds = []
    if tv_ids:
        conds.append(and_(TMDBMediaCache.media_type == "tv", TMDBMediaCache.tmdb_id.in_(tv_ids)))
    if movie_ids:
        conds.append(and_(TMDBMediaCache.media_type == "movie", TMDBMediaCache.tmdb_id.in_(movie_ids)))
    if not conds:
        return {}

    rows = (
        db.execute(
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.status)
            .where(TMDBMediaCache.language == language, TMDBMediaCache.poster_language == poster_language, or_(*conds))
            .order_by(TMDBMediaCache.updated_at.desc())
        )
        .all()
    )
    out: dict[tuple[str, int], str | None] = {}
    for mt, tid, status in rows:
        key = (str(mt or "").strip().lower(), int(tid))
        if key not in out:
            out[key] = str(status or "").strip() or None
    return out


def _load_tmdb_payload_map(db: Session, items: list[object]) -> dict[tuple[str, int], dict[str, object] | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        key = _tmdb_cache_key(item)
        if key is None or key in seen:
            continue
        if key[0] != "tv":
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = _tmdb_lang_pair(db)
    tv_ids = [tid for mt, tid in keys if mt == "tv"]
    if not tv_ids:
        return {}

    rows = (
        db.execute(
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.payload_json)
            .where(
                TMDBMediaCache.media_type == "tv",
                TMDBMediaCache.tmdb_id.in_(tv_ids),
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
            .order_by(TMDBMediaCache.updated_at.desc())
        )
        .all()
    )
    out: dict[tuple[str, int], dict[str, object] | None] = {}
    for mt, tid, payload in rows:
        key = (str(mt or "").strip().lower(), int(tid))
        if key in out:
            continue
        if not payload:
            out[key] = None
            continue
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = None
        out[key] = parsed if isinstance(parsed, dict) else None
    return out


def _load_tmdb_weekdays_map(
    db: Session,
    items: list[object],
    *,
    tmdb_payload_map: dict[tuple[str, int], dict[str, object] | None] | None = None,
) -> dict[tuple[str, int], tuple[list[int], list[int]]]:
    """返回 (episode_weekdays, update_weekdays)，与追剧调度规则一致。"""
    from app.services.tmdb_cache import infer_tv_episode_weekdays_from_details

    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        key = _tmdb_cache_key(item)
        if key is None or key in seen or key[0] != "tv":
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = _tmdb_lang_pair(db)
    tv_ids = [tid for _, tid in keys]
    rows = (
        db.execute(
            select(TMDBMediaCache.tmdb_id, TMDBMediaCache.update_weekdays_json, TMDBMediaCache.payload_json)
            .where(
                TMDBMediaCache.media_type == "tv",
                TMDBMediaCache.tmdb_id.in_(tv_ids),
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
            .order_by(TMDBMediaCache.updated_at.desc())
        )
        .all()
    )
    out: dict[tuple[str, int], tuple[list[int], list[int]]] = {}
    for tid, weekdays_json, payload_json in rows:
        key = ("tv", int(tid))
        if key in out:
            continue
        update_weekdays: list[int] = []
        if weekdays_json:
            try:
                parsed = json.loads(weekdays_json)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                update_weekdays = [int(x) for x in parsed if str(x).strip().lstrip("-").isdigit() and 1 <= int(x) <= 7]
        payload = None
        if isinstance(tmdb_payload_map, dict) and key in tmdb_payload_map:
            payload = tmdb_payload_map.get(key)
        elif payload_json:
            try:
                raw = json.loads(payload_json)
            except Exception:
                raw = None
            payload = raw if isinstance(raw, dict) else None
        episode_weekdays: list[int] = []
        if isinstance(payload, dict):
            try:
                episode_weekdays = [
                    int(x)
                    for x in (infer_tv_episode_weekdays_from_details(payload) or [])
                    if 1 <= int(x) <= 7
                ]
            except Exception:
                episode_weekdays = []
        out[key] = (episode_weekdays, update_weekdays)
    return out


def _normalize_weekdays(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for raw in value:
        try:
            day = int(raw)
        except Exception:
            continue
        if 1 <= day <= 7 and day not in out:
            out.append(day)
    return out


def _compute_would_run_today(
    item,
    *,
    tmdb_is_ended: bool | None,
    episode_weekdays: list[int],
    update_weekdays: list[int],
) -> bool:
    """与 drama_executor 调度规则对齐：今日是否会触发追剧任务。"""
    if not bool(getattr(item, "enabled", False)):
        return False
    if tmdb_is_ended is True:
        return False
    try:
        extra = json.loads(getattr(item, "extra_json", None) or "{}")
    except Exception:
        extra = {}
    if not isinstance(extra, dict):
        extra = {}
    if bool(extra.get("ended")):
        return False

    enddate_raw = str(getattr(item, "enddate", "") or "").strip()
    if enddate_raw:
        try:
            end_d = datetime.strptime(enddate_raw[:10], "%Y-%m-%d").date()
            if datetime.now().date() > end_d:
                return False
        except Exception:
            pass

    today = datetime.now().isoweekday()
    mode = str(extra.get("runweek_mode") or "manual").strip().lower()
    if mode == "auto":
        tmdb_id = int(getattr(item, "tmdb_id", 0) or 0)
        media_type = str(getattr(item, "tmdb_media_type", "") or "").strip().lower()
        if tmdb_id <= 0 or media_type != "tv":
            return False
        week = set(episode_weekdays or update_weekdays or [])
        if not week:
            return False
        return today in week

    runweek = _normalize_weekdays(extra.get("runweek"))
    # 未配置星期：默认每天可跑
    if not runweek:
        return True
    return today in set(runweek)


def _load_savepath_snapshot_map(db: Session, items: list[object]) -> dict[str, TaskSavepathSnapshot]:
    task_uids: list[str] = []
    seen: set[str] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        uid = str(getattr(item, "task_uid", "") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        task_uids.append(uid)
    if not task_uids:
        return {}
    try:
        rows = (
            db.execute(select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid.in_(task_uids)))
            .scalars()
            .all()
        )
    except Exception:
        return {}
    return {str(r.task_uid): r for r in rows if getattr(r, "task_uid", None)}


def _get_tmdb_status(db: Session, mt: str, tid: int) -> str | None:
    language, poster_language = _tmdb_lang_pair(db)
    row = (
        db.execute(
            select(TMDBMediaCache.status)
            .where(
                TMDBMediaCache.media_type == mt,
                TMDBMediaCache.tmdb_id == tid,
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
            .order_by(TMDBMediaCache.updated_at.desc())
            .limit(1)
        )
        .first()
    )
    if row is None:
        return None
    status = str(row[0] or "").strip()
    return status or None


def _load_sync_task_uids_map(db: Session, items: list[object]) -> dict[str, list[str]]:
    task_uids = [str(getattr(item, "task_uid", "") or "").strip() for item in items]
    task_uids = [uid for uid in task_uids if uid]
    if not task_uids:
        return {}
    rows = (
        db.execute(
            select(SyncTaskDramaLink.task_uid, SyncTaskDramaLink.sync_task_uid)
            .where(SyncTaskDramaLink.task_uid.in_(task_uids))
            .order_by(SyncTaskDramaLink.task_uid.asc(), SyncTaskDramaLink.sort_order.asc(), SyncTaskDramaLink.sync_task_uid.asc())
        )
        .all()
    )
    result: dict[str, list[str]] = {uid: [] for uid in task_uids}
    for task_uid, sync_task_uid in rows:
        uid = str(task_uid or "").strip()
        sync_uid = str(sync_task_uid or "").strip()
        if not uid or not sync_uid:
            continue
        result.setdefault(uid, []).append(sync_uid)
    return result


def _task_out(
    db: Session,
    item,
    *,
    tmdb_status_map: dict[tuple[str, int], str | None] | None = None,
    tmdb_payload_map: dict[tuple[str, int], dict[str, object] | None] | None = None,
    tmdb_weekdays_map: dict[tuple[str, int], tuple[list[int], list[int]]] | None = None,
    snapshot_map: dict[str, TaskSavepathSnapshot] | None = None,
    sync_task_uids_map: dict[str, list[str]] | None = None,
) -> TaskOut:
    raw_executions = list(getattr(item, "executions", None) or [])
    raw_executions.sort(key=lambda x: x.started_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    task_uid = str(getattr(item, "task_uid", "") or "").strip()
    sync_task_uids = list((sync_task_uids_map or {}).get(task_uid, []))
    if sync_task_uids_map is None and task_uid:
        sync_task_uids = [
            str(x)
            for x in db.execute(
                select(SyncTaskDramaLink.sync_task_uid)
                .where(SyncTaskDramaLink.task_uid == task_uid)
                .order_by(SyncTaskDramaLink.sort_order.asc())
            ).scalars().all()
            if str(x or "").strip()
        ]

    tmdb_status: str | None = None
    tmdb_is_ended: bool | None = None
    drama_update_progress = None
    episode_weekdays: list[int] = []
    update_weekdays: list[int] = []
    key = _tmdb_cache_key(item)
    if key is not None:
        tmdb_status = tmdb_status_map.get(key) if isinstance(tmdb_status_map, dict) else _get_tmdb_status(db, key[0], key[1])
        if key[0] == "tv" and tmdb_status is not None:
            tmdb_is_ended = tmdb_status in ("Ended", "Canceled")
        if (
            key[0] == "tv"
            and str(getattr(item, "task_type", "") or "") == "drama"
            and isinstance(tmdb_payload_map, dict)
            and isinstance(snapshot_map, dict)
        ):
            snapshot = snapshot_map.get(str(getattr(item, "task_uid", "") or "").strip())
            if snapshot:
                drama_update_progress = build_drama_update_progress(
                    tmdb_details=tmdb_payload_map.get(key),
                    snapshot=snapshot,
                )
        if isinstance(tmdb_weekdays_map, dict) and key in tmdb_weekdays_map:
            episode_weekdays, update_weekdays = tmdb_weekdays_map.get(key) or ([], [])
        elif key[0] == "tv" and str(getattr(item, "task_type", "") or "") == "drama":
            solo = _load_tmdb_weekdays_map(
                db,
                [item],
                tmdb_payload_map=tmdb_payload_map if isinstance(tmdb_payload_map, dict) else None,
            )
            episode_weekdays, update_weekdays = solo.get(key) or ([], [])

    would_run_today = _compute_would_run_today(
        item,
        tmdb_is_ended=tmdb_is_ended,
        episode_weekdays=episode_weekdays,
        update_weekdays=update_weekdays,
    )

    return TaskOut(
        id=item.id,
        task_uid=item.task_uid,
        task_type=item.task_type,
        taskname=item.taskname,
        shareurl=item.shareurl,
        savepath=item.savepath,
        sync_task_uids=sync_task_uids,
        pattern=item.pattern,
        replace=item.replace,
        enddate=item.enddate,
        ignore_extension=item.ignore_extension,
        sort_index=item.sort_index,
        startfid=item.startfid,
        account_name=item.account_name,
        update_subdir=item.update_subdir,
        shareurl_ban=getattr(item, "shareurl_ban", None),
        shareurls=[
            TaskShareUrlOut(
                url=link["url"],
                status=str(link.get("status") or "unknown"),
                reason=link.get("reason"),
                last_checked_at=link.get("last_checked_at"),
                added_at=link.get("added_at"),
                source=link.get("source"),
                is_active=link["url"] == str(item.shareurl or "").strip(),
            )
            for link in load_share_links(item)
        ],
        tmdb_id=getattr(item, "tmdb_id", None),
        tmdb_media_type=getattr(item, "tmdb_media_type", None),
        tmdb_status=tmdb_status,
        tmdb_is_ended=tmdb_is_ended,
        drama_update_progress=drama_update_progress,
        tmdb_episode_weekdays=list(episode_weekdays or []),
        tmdb_update_weekdays=list(update_weekdays or []),
        would_run_today=bool(would_run_today),
        enabled=item.enabled,
        addition=json.loads(item.addition_json) if item.addition_json else {},
        extra=json.loads(item.extra_json) if item.extra_json else {},
        executions=[_execution_out(x) for x in raw_executions[:3]],
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _scheduler_out(item) -> TaskSchedulerSettingOut:
    return TaskSchedulerSettingOut(
        enabled=item.enabled,
        crontab=item.crontab,
        timezone=item.timezone,
        openlist_cleanup_enabled=bool(getattr(item, "openlist_cleanup_enabled", False)),
        openlist_cleanup_path=str(getattr(item, "openlist_cleanup_path", "") or ""),
        openlist_cleanup_crontab=str(getattr(item, "openlist_cleanup_crontab", "") or "0 3 * * *"),
    )


def _pick_default_account_name(db: Session, drive_type: str) -> str | None:
    active = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type, DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active.name
    fallback = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type)
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    return None if fallback is None else fallback.name


def _pick_any_default_account(db: Session) -> DriveAccount | None:
    active = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active
    return (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
        .scalars()
        .first()
    )


def _get_active_account(db: Session, account_name: str) -> DriveAccount | None:
    name = str(account_name or "").strip()
    if not name:
        return None
    active = (
        db.execute(
            select(DriveAccount).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.name == name,
                DriveAccount.runtime_status == "active",
            )
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active
    return (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.name == name))
        .scalars()
        .first()
    )


@router.get('/magic-regex', response_model=MagicRegexOut, dependencies=[Depends(require_permissions(TASK_READ))])
def list_magic_regex(db: Session = Depends(get_db)) -> MagicRegexOut:
    from app.services.magic_regex import list_enabled_effective_rules_for_picker

    rules = [
        MagicRegexRuleOut(key=item["key"], label=item.get("label"), pattern=item.get("pattern") or "", replace=item.get("replace") or "")
        for item in list_enabled_effective_rules_for_picker(db)
    ]
    return MagicRegexOut(rules=rules)


@router.get("/suggestions", response_model=TaskSuggestionListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_suggestions(
    q: str = "",
    d: int = 0,
    drive_type: str = "",
    drive_types: str = "",
    sources: str = "",
    db: Session = Depends(get_db),
) -> TaskSuggestionListOut:
    try:
        dt = str(drive_type or "").strip() or None
        dts = str(drive_types or "").strip() or None
        src = str(sources or "").strip() or None
        items, changed, msg = fetch_task_suggestions(db, keyword=q, deep=d, drive_type=dt, drive_types=dts, sources=src)
        if changed:
            db.commit()
        return TaskSuggestionListOut(success=True, data=items, message=msg)
    except Exception as e:
        return TaskSuggestionListOut(success=True, message=f"error: {str(e)}", data=[])


@router.post("/suggestions/verify", response_model=TaskSuggestionVerifyOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_verify_task_suggestions(payload: TaskSuggestionVerifyIn, db: Session = Depends(get_db)) -> TaskSuggestionVerifyOut:
    result, changed = verify_task_suggestions(db, payload.shareurls, account_name=payload.account_name)
    if changed:
        db.commit()
    return TaskSuggestionVerifyOut(**result)


def _bool_is_dir(payload: dict) -> bool:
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


def _pick_name(payload: dict) -> str:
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


def _pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_fid_token(payload: dict) -> str | None:
    value = payload.get("fid_token") or payload.get("share_fid_token") or payload.get("token")
    if value is None:
        return None
    return str(value)


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError):
        return None


def _pick_children_count(payload: dict) -> int | None:
    if payload.get("include_items") is not None:
        try:
            return int(payload.get("include_items"))
        except (TypeError, ValueError):
            pass
    for key in ("children_count", "child_count", "child_cnt", "count", "cnt", "total"):
        if payload.get(key) is not None:
            try:
                return int(payload.get(key))
            except (TypeError, ValueError):
                pass
    file_count = None
    dir_count = None
    for key in ("file_count", "file_cnt", "files", "fileCount", "fileCnt", "sub_file_cnt", "subFileCount"):
        if payload.get(key) is not None:
            try:
                file_count = int(payload.get(key))
                break
            except (TypeError, ValueError):
                pass
    for key in ("dir_count", "dir_cnt", "dirs", "dirCount", "dirCnt", "sub_dir_cnt", "subDirCount"):
        if payload.get(key) is not None:
            try:
                dir_count = int(payload.get(key))
                break
            except (TypeError, ValueError):
                pass
    if file_count is None and dir_count is None:
        return None
    return int((file_count or 0) + (dir_count or 0))


@router.get('/export', dependencies=[Depends(require_permissions(TASK_READ))])
def export_drama_tasks_json(db: Session = Depends(get_db)):
    from app.services.task_bundle_migration import export_drama_tasks

    return export_drama_tasks(db)


@router.post('/import', dependencies=[Depends(require_permissions(TASK_WRITE))])
def import_drama_tasks_json(
    request: Request,
    payload: dict,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.schemas.task_bundle import TaskImportResultOut
    from app.services import audit
    from app.services.task_bundle_migration import import_drama_tasks

    raw = payload if isinstance(payload, dict) else {}
    mode = str(raw.get("mode") or "skip")
    # 支持 {mode, payload:{format,tasks}} 或直接上传导出 JSON
    if isinstance(raw.get("payload"), dict) and (
        "tasks" in raw["payload"] or "drama_tasks" in raw["payload"] or raw["payload"].get("format")
    ):
        data = raw["payload"]
    else:
        data = raw
    result = import_drama_tasks(db, data, mode=mode)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="tasks.import",
        target_type="task",
        target_id="*",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=json.dumps(
            {"created": result.get("created"), "updated": result.get("updated"), "skipped": result.get("skipped")},
            ensure_ascii=False,
        ),
    )
    db.commit()
    return TaskImportResultOut(**result)


@router.get('', response_model=list[TaskOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_tasks(db: Session = Depends(get_db)):
    items = list_tasks_recent_executions(db, limit=3)
    tmdb_status_map = _load_tmdb_status_map(db, items)
    tmdb_payload_map = _load_tmdb_payload_map(db, items)
    tmdb_weekdays_map = _load_tmdb_weekdays_map(db, items, tmdb_payload_map=tmdb_payload_map)
    snapshot_map = _load_savepath_snapshot_map(db, items)
    sync_task_uids_map = _load_sync_task_uids_map(db, items)
    return [
        _task_out(
            db,
            item,
            tmdb_status_map=tmdb_status_map,
            tmdb_payload_map=tmdb_payload_map,
            tmdb_weekdays_map=tmdb_weekdays_map,
            snapshot_map=snapshot_map,
            sync_task_uids_map=sync_task_uids_map,
        )
        for item in items
    ]


@router.post("/drama/stop-completed", response_model=StopCompletedDramaTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_stop_completed_drama_tasks(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    language, poster_language = _tmdb_lang_pair(db)

    checked = (
        db.execute(
            select(func.count(Task.id)).where(
                Task.task_type == "drama",
                Task.enabled.is_(True),
                Task.tmdb_id.is_not(None),
                Task.tmdb_media_type == "tv",
            )
        )
        .scalar_one()
    )
    ended_statuses = ["Ended", "Canceled"]
    matched_ids = (
        db.execute(
            select(Task.id)
            .join(
                TMDBMediaCache,
                and_(
                    TMDBMediaCache.media_type == Task.tmdb_media_type,
                    TMDBMediaCache.tmdb_id == Task.tmdb_id,
                    TMDBMediaCache.language == language,
                    TMDBMediaCache.poster_language == poster_language,
                ),
            )
            .where(
                Task.task_type == "drama",
                Task.enabled.is_(True),
                Task.tmdb_id.is_not(None),
                Task.tmdb_media_type == "tv",
                TMDBMediaCache.status.in_(ended_statuses),
            )
            .order_by(Task.id.desc())
        )
        .scalars()
        .all()
    )

    stopped = 0
    if matched_ids:
        db.execute(sa_update(Task).where(Task.id.in_(matched_ids)).values(enabled=False))
        stopped = len(matched_ids)

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.drama.stop_completed",
        target_type="task",
        target_id="drama",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"checked={checked}, matched={len(matched_ids)}, stopped={stopped}",
    )
    db.commit()

    return StopCompletedDramaTasksOut(checked=int(checked or 0), matched=len(matched_ids), stopped=stopped, task_ids=matched_ids[:50])


@router.post("/drama/savepath-snapshots/sync", response_model=SavepathSnapshotSyncOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_sync_drama_savepath_snapshots(
    request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)
):
    items = (
        db.execute(select(Task).where(Task.task_type == "drama").order_by(Task.id.desc()))
        .scalars()
        .all()
    )
    checked = len(items)
    if not items:
        return SavepathSnapshotSyncOut(checked=0, synced=0, skipped=0, failed=0, items=[])

    manager = DatabaseAccountManager(db)
    task_payloads = [{"shareurl": str(t.shareurl or ""), "account_name": getattr(t, "account_name", None)} for t in items]
    manager.init_for_tasks(task_payloads)

    synced = 0
    skipped = 0
    failed = 0
    out_items: list[SavepathSnapshotSyncItemOut] = []
    for task in items:
        ok = False
        msg = None
        try:
            payload = {"shareurl": str(task.shareurl or ""), "account_name": getattr(task, "account_name", None)}
            adapter = manager.get_adapter_for_task(payload)
            if adapter is None:
                msg = "没有可用的驱动账号"
                failed += 1
            else:
                if not getattr(adapter, "is_active", False):
                    adapter.init()
                from app.services.task_savepath_snapshot import capture_and_upsert_snapshot

                account_name = str(getattr(adapter, "account_name", "") or getattr(task, "account_name", "") or "").strip()
                row = capture_and_upsert_snapshot(
                    db,
                    task_uid=str(getattr(task, "task_uid", "") or "").strip(),
                    savepath=str(getattr(task, "savepath", "") or "").strip(),
                    adapter=adapter,
                    account_name=account_name,
                    emit_line=None,
                )
                if row is None:
                    msg = "快照生成失败"
                    skipped += 1
                else:
                    ok = True
                    synced += 1
        except Exception as e:
            msg = str(e) or type(e).__name__
            failed += 1

        if len(out_items) < 50:
            out_items.append(
                SavepathSnapshotSyncItemOut(
                    task_id=int(getattr(task, "id", 0) or 0),
                    task_uid=str(getattr(task, "task_uid", "") or ""),
                    taskname=str(getattr(task, "taskname", "") or ""),
                    ok=ok,
                    message=msg,
                )
            )

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.drama.sync_savepath_snapshots",
        target_type="task",
        target_id="drama",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"checked={checked}, synced={synced}, skipped={skipped}, failed={failed}",
    )
    db.commit()
    return SavepathSnapshotSyncOut(checked=checked, synced=synced, skipped=skipped, failed=failed, items=out_items)


@router.post('', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_task(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = create_task(db, **payload.model_dump())
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.create', target_type='task', target_id=str(task.id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.patch('/{task_id:int}', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task(request: Request, task_id: int, payload: TaskUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = update_task(db, task_id, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.update', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.patch('/{task_id:int}/status', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_status(request: Request, task_id: int, payload: TaskStatusIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = set_task_enabled(db, task_id, payload.enabled)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.status', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True, detail=f'enabled={payload.enabled}')
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.patch('/{task_id:int}/auto-repair', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_auto_repair(request: Request, task_id: int, payload: TaskAutoRepairIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = set_task_auto_repair(db, task_id, payload.enabled)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.auto_repair',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f'auto_repair_shareurl={payload.enabled}',
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.delete('/{task_id:int}', dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_task_by_id(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    delete_task(db, task_id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.delete', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    return {'ok': True}


@router.post('/{task_id:int}/run', response_model=TaskExecutionOut, dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = get_task(db, task_id)
    db.close()
    keep_tree = str(getattr(task, "task_type", "") or "") == "drama"
    execution = TaskExecutor(db).run_task(
        task,
        keep_runtime_tree=keep_tree,
        repair_banned_after=True,
        audit_actor=current.user,
        audit_source=audit.SOURCE_MANUAL,
        audit_ip=request.client.host if request.client else None,
    )
    with SessionLocal() as adb:
        if str(getattr(task, "task_type", "") or "") == "drama":
            try:
                section, should_notify = build_task_section(task, execution)
                if should_notify:
                    send_runtime(adb, DRAMA_NOTIFY_TITLE, section)
            except Exception:
                pass
        adb.commit()
    if str(getattr(task, "task_type", "") or "") == "drama" and should_trigger_linked_sync_for_drama_execution(execution):
        drama_uid = str(getattr(task, "task_uid", "") or "").strip()
        account_name = str(getattr(task, "account_name", "") or "").strip() or str(
            getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
        ).strip()
        savepath = str(getattr(task, "savepath", "") or "").strip() or str(
            (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
        ).strip()
        tree = getattr(execution, "_runtime_tree", None)
        changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
        changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
        with SessionLocal() as tdb:
            account_id = (
                tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                if account_name
                else None
            )
        if drama_uid and account_id and savepath:
            def _linked_worker() -> None:
                log = ExecutionLog()
                try:
                    result = run_drama_linked_pipeline(
                        drama_task_uid=drama_uid,
                        drama_task_id=int(getattr(task, "id", 0) or 0) or None,
                        drama_account_id=int(account_id),
                        drama_savepath=savepath,
                        changed_relative_dirs=changed_relative_dirs,
                        source="api.tasks.run",
                        log=log,
                    )
                    summary_lines = [
                        "追剧联动后置流程完成",
                        f"drama_uid={drama_uid}",
                        f"sync_tasks={len(result.get('sync_results') or [])}",
                        f"cas_tasks={len(result.get('cas_tasks') or [])}",
                        f"strm_ok={bool((result.get('strm') or {}).get('ok'))}",
                    ]
                    with SessionLocal() as ndb:
                        send_runtime(ndb, DRAMA_NOTIFY_TITLE, "\n".join(summary_lines))
                        ndb.commit()
                except Exception as exc:
                    message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
                    with SessionLocal() as ndb:
                        send_runtime(ndb, DRAMA_NOTIFY_TITLE, f"追剧联动后置流程失败 drama_uid={drama_uid}\nerr={message}")
                        ndb.commit()

            threading.Thread(target=_linked_worker, daemon=True).start()
    return _execution_out(execution)


@router.post('/{task_id:int}/run/stream', dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user_scoped)):
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = request.client.host if request.client else None
    with SessionLocal() as adb:
        task = get_task(adb, task_id)
        init_payload = {
            "task_id": int(task.id),
            "taskname": str(task.taskname),
            "started_at": datetime.now().isoformat(),
        }

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def worker() -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            with SessionLocal() as wdb:
                wtask = get_task(wdb, task_id)
            keep_tree = str(getattr(wtask, "task_type", "") or "") == "drama"
            execution = TaskExecutor(db=None).run_task(
                wtask,
                log=log,
                keep_runtime_tree=keep_tree,
                repair_banned_after=True,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=audit_ip,
            )
            snapshot_row_id = int(getattr(execution, "_snapshot_row_id", 0) or 0) or None
            if snapshot_row_id and int(getattr(execution, "id", 0) or 0) > 0:
                try:
                    TaskExecutor(db=None)._attach_snapshot_execution(
                        snapshot_id=snapshot_row_id,
                        execution_id=int(getattr(execution, "id", 0) or 0),
                    )
                except Exception as exc:
                    logger.warning(
                        "快照执行关联回填失败 task_id=%s execution_id=%s snapshot_id=%s err=%s",
                        task_id,
                        int(getattr(execution, "id", 0) or 0),
                        snapshot_row_id,
                        str(exc).strip() or type(exc).__name__,
                    )
            if str(getattr(wtask, "task_type", "") or "") == "drama":
                with SessionLocal() as ndb:
                    try:
                        section, should_notify = build_task_section(wtask, execution)
                        if should_notify:
                            send_runtime(ndb, DRAMA_NOTIFY_TITLE, section)
                            ndb.commit()
                    except Exception:
                        ndb.rollback()
                tree_sum = str(getattr(execution, "tree_summary", "") or "")
                logger.info(
                    "追剧任务流式执行完成，准备同步判定: execution.status=%s tree_summary=%s",
                    str(getattr(execution, "status", "") or ""),
                    tree_sum[:100],
                )
                if should_trigger_linked_sync_for_drama_execution(execution):
                    uid = str(getattr(wtask, "task_uid", "") or "").strip()
                    logger.info("追剧同步判定为 True，准备执行联动后置流程 uid=%s", uid)
                    account_name = str(getattr(wtask, "account_name", "") or "").strip() or str(
                        getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
                    ).strip()
                    savepath = str(getattr(wtask, "savepath", "") or "").strip() or str(
                        (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
                    ).strip()
                    tree = getattr(execution, "_runtime_tree", None)
                    changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
                    changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
                    with SessionLocal() as tdb:
                        account_id = (
                            tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                            if account_name
                            else None
                        )
                    if uid and account_id and savepath:
                        run_drama_linked_pipeline(
                            drama_task_uid=uid,
                            drama_task_id=int(getattr(wtask, "id", 0) or 0) or None,
                            drama_account_id=int(account_id),
                            drama_savepath=savepath,
                            changed_relative_dirs=changed_relative_dirs,
                            source="api.tasks.run.stream",
                            log=log,
                        )
                else:
                    logger.warning(
                        "追剧同步判定为 False，不触发同步任务 execution.status=%s tree_summary=%s run_log 前100=%s",
                        str(getattr(execution, "status", "") or ""),
                        tree_sum[:100],
                        str(getattr(execution, "run_log", "") or "")[:100],
                    )
            q.put(
                (
                    "done",
                    {
                        "status": execution.status,
                        "message": execution.message,
                        "execution": _execution_out(execution).model_dump(mode="json"),
                    },
                )
            )
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.section("异常")
            log.line(message)
            q.put(
                (
                    "done",
                    {
                        "status": "failed",
                        "message": message,
                        "execution": {
                            "id": 0,
                            "task_id": task_id,
                            "status": "failed",
                            "started_at": log.started_at.isoformat(),
                            "finished_at": datetime.now().isoformat(),
                            "tree_summary": None,
                            "message": message,
                            "stage": log.stage,
                            "run_log": log.render(),
                            "adapter_snapshot": {},
                            "plugins_snapshot": [],
                        },
                    },
                )
            )
        finally:
            q.put(("done_sentinel", done_sentinel))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def sse(event: str, data: object) -> bytes:
        payload = json.dumps(data, ensure_ascii=False)
        return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")

    def gen():
        yield sse("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield sse("log", {"line": str(value)})
                continue
            if kind == "stage":
                yield sse("stage", {"stage": str(value)})
                continue
            if kind == "done":
                yield sse("done", value)
                continue
            if kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post('/run/stream', dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream_by_payload(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user_scoped)):
    import uuid

    is_run_once = bool(str(payload.task_uid or "").strip())
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = request.client.host if request.client else None

    init_payload = {
        "task_id": 0,
        "taskname": str(payload.taskname),
        "started_at": datetime.now().isoformat(),
        "preview": True,
    }
    if not is_run_once:
        with SessionLocal() as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=current.user.id,
                action='task.run.preview_stream',
                target_type='task',
                target_id='0',
                ip=audit_ip,
                user_agent=request.headers.get('user-agent'),
                success=True,
                detail=str(payload.taskname or ""),
            )
            adb.commit()

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def worker() -> None:
        with SessionLocal() as wdb:
            log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
            try:
                from app.models.task import Task
                from app.extensions.runtime.task_executor import TaskExecutor

                task_uid = (str(payload.task_uid or "").strip() or f"preview-{uuid.uuid4().hex}")
                # 带 task_uid 且已存在的任务：用真实任务行（持久化执行记录），以便失败时写封禁+触发自动修复、
                # 成功时触发115自动换链；无 task_uid（新建任务试跑）仍走临时任务不落库
                existing_task_id = 0
                existing_shareurl_list_json: str | None = None
                if str(payload.task_uid or "").strip():
                    row = wdb.execute(select(Task).where(Task.task_uid == task_uid)).scalars().first()
                    existing_task_id = int(getattr(row, "id", 0) or 0)
                    existing_shareurl_list_json = getattr(row, "shareurl_list_json", None) if row is not None else None
                wtask = Task(
                    task_uid=task_uid,
                    task_type=str(payload.task_type or "generic"),
                    taskname=str(payload.taskname or ""),
                    shareurl=str(payload.shareurl or ""),
                    savepath=str(payload.savepath or ""),
                    pattern=(str(payload.pattern) if payload.pattern is not None else None),
                    replace=(str(payload.replace) if payload.replace is not None else None),
                    enddate=(str(payload.enddate) if payload.enddate is not None else None),
                    ignore_extension=bool(payload.ignore_extension),
                    sort_index=(int(payload.sort_index) if payload.sort_index is not None else None),
                    startfid=(str(payload.startfid) if payload.startfid is not None else None),
                    account_name=(str(payload.account_name) if payload.account_name is not None else None),
                    update_subdir=(str(payload.update_subdir) if payload.update_subdir is not None else None),
                    tmdb_id=(int(payload.tmdb_id) if payload.tmdb_id is not None else None),
                    tmdb_media_type=(str(payload.tmdb_media_type) if payload.tmdb_media_type is not None else None),
                    enabled=True,
                    addition_json=json.dumps(payload.addition or {}, ensure_ascii=False),
                    extra_json=json.dumps(payload.extra or {}, ensure_ascii=False),
                )
                # 多源链接来源优先级：payload 显式传入 > 已保存任务的链接列表。
                # 卡片“运行一次”等调用方的 payload 不带 shareurls，必须从库里取，否则会退化为只跑主链接
                payload_shareurls = [str(x or "").strip() for x in (getattr(payload, "shareurls", None) or []) if str(x or "").strip()]
                if payload_shareurls:
                    from app.services.task_share_links import new_link as _new_share_link

                    if not str(wtask.shareurl or "").strip():
                        wtask.shareurl = payload_shareurls[0]
                    wtask.shareurl_list_json = json.dumps(
                        [_new_share_link(u) for u in payload_shareurls], ensure_ascii=False
                    )
                elif existing_shareurl_list_json:
                    wtask.shareurl_list_json = existing_shareurl_list_json
                wtask.id = existing_task_id
                wdb.close()
                execution = TaskExecutor(db=None).run_task(
                    wtask,
                    log=log,
                    persist_execution=bool(existing_task_id > 0),
                    repair_banned_after=bool(existing_task_id > 0),
                    # 运行一次记 task.run 审计（以意图为准，即使任务行已不存在也留痕）；纯预览不记，避免试跑刷屏
                    audit_enabled=is_run_once,
                    audit_actor=audit.user_actor(actor_user_id, actor_username),
                    audit_source=audit.SOURCE_MANUAL,
                    audit_ip=audit_ip,
                )
                if str(getattr(wtask, "task_type", "") or "") == "drama":
                    # 与定时调度 /tasks/{id}/run 一致：手动「运行一次」也要推送追剧通知
                    with SessionLocal() as ndb:
                        try:
                            section, should_notify = build_task_section(wtask, execution)
                            if should_notify and section:
                                send_runtime(ndb, DRAMA_NOTIFY_TITLE, section)
                                ndb.commit()
                        except Exception:
                            ndb.rollback()
                            logger.exception(
                                "手动运行追剧通知失败 task_uid=%s",
                                str(getattr(wtask, "task_uid", "") or "").strip(),
                            )
                    if should_trigger_linked_sync_for_drama_execution(execution):
                        drama_uid = str(getattr(wtask, "task_uid", "") or "").strip()
                        account_name = str(getattr(wtask, "account_name", "") or "").strip() or str(
                            getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
                        ).strip()
                        savepath = str(getattr(wtask, "savepath", "") or "").strip() or str(
                            (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
                        ).strip()
                        tree = getattr(execution, "_runtime_tree", None)
                        changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
                        changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
                        with SessionLocal() as tdb:
                            account_id = (
                                tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                                if account_name
                                else None
                            )
                        if drama_uid and account_id and savepath:
                            payload_sync_uids = [str(u) for u in (getattr(payload, "sync_task_uids", None) or []) if str(u or "").strip()]
                            run_drama_linked_pipeline(
                                drama_task_uid=drama_uid,
                                drama_task_id=int(getattr(wtask, "id", 0) or 0) or None,
                                drama_account_id=int(account_id),
                                drama_savepath=savepath,
                                changed_relative_dirs=changed_relative_dirs,
                                source="api.tasks.run.stream.preview",
                                log=log,
                                sync_task_uids=payload_sync_uids or None,
                            )
                        else:
                            # Fallback: trigger sync tasks from payload if full pipeline cannot run
                            payload_sync_uids = getattr(payload, "sync_task_uids", None) or []
                            if payload_sync_uids:
                                trigger_sync_tasks_by_sync_uids(list(payload_sync_uids), source="api.tasks.run.stream.preview")
                q.put(
                    (
                        "done",
                        {
                            "status": execution.status,
                            "message": execution.message,
                            "execution": _execution_out(execution).model_dump(mode="json"),
                        },
                    )
                )
            except Exception as exc:
                wdb.rollback()
                message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
                log.section("异常")
                log.line(message)
                q.put(
                    (
                        "done",
                        {
                            "status": "failed",
                            "message": message,
                            "execution": {
                                "id": 0,
                                "task_id": 0,
                                "status": "failed",
                                "started_at": log.started_at.isoformat(),
                                "finished_at": datetime.now().isoformat(),
                                "tree_summary": None,
                                "message": message,
                                "stage": log.stage,
                                "run_log": log.render(),
                                "adapter_snapshot": {},
                                "plugins_snapshot": [],
                            },
                        },
                    )
                )
            finally:
                q.put(("done_sentinel", done_sentinel))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def sse(event: str, data: object) -> bytes:
        payload_s = json.dumps(data, ensure_ascii=False)
        return f"event: {event}\ndata: {payload_s}\n\n".encode("utf-8")

    def gen():
        yield sse("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield sse("log", {"line": str(value)})
                continue
            if kind == "stage":
                yield sse("stage", {"stage": str(value)})
                continue
            if kind == "done":
                yield sse("done", value)
                continue
            if kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get('/scheduler', response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_scheduler_setting(db: Session = Depends(get_db)):
    setting = get_or_create_task_scheduler_setting(db)
    db.commit()
    db.refresh(setting)
    return _scheduler_out(setting)


@router.patch('/scheduler', response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_scheduler_setting(request: Request, payload: TaskSchedulerSettingUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    setting = update_task_scheduler_setting(db, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.scheduler.update', target_type='task_scheduler_setting', target_id=str(setting.id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(setting)
    task_scheduler_manager.reload()
    return _scheduler_out(setting)


@router.post("/repair-banned", response_model=RepairBannedTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_repair_banned_tasks(db: Session = Depends(get_db)) -> RepairBannedTasksOut:
    result = repair_banned_drama_tasks(db, respect_toggle=False)
    return RepairBannedTasksOut(**(result or {}))


@router.get("/transferred-history", dependencies=[Depends(require_permissions(TASK_READ))])
def get_transferred_history(db: Session = Depends(get_db)):
    from app.services.transferred_history import list_transferred_history

    return {"items": list_transferred_history(db)}


@router.post("/transferred-history/delete", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_delete_transferred_history(
    request: Request,
    payload: dict,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除转存历史。payload: {task_id, indexes?: number[], clear_all?: bool} 或 {items: [...]}"""
    from app.services.transferred_history import delete_transferred_history_entries

    items = payload.get("items") if isinstance(payload, dict) else None
    results = []
    if isinstance(items, list) and items:
        for row in items:
            if not isinstance(row, dict):
                continue
            tid = int(row.get("task_id") or 0)
            if tid <= 0:
                continue
            results.append(
                delete_transferred_history_entries(
                    db,
                    task_id=tid,
                    indexes=[int(x) for x in (row.get("indexes") or [])],
                    clear_all=bool(row.get("clear_all")),
                )
            )
    else:
        tid = int((payload or {}).get("task_id") or 0)
        if tid <= 0:
            raise bad_request("TASK_ID_REQUIRED", "缺少 task_id")
        results.append(
            delete_transferred_history_entries(
                db,
                task_id=tid,
                indexes=[int(x) for x in ((payload or {}).get("indexes") or [])],
                clear_all=bool((payload or {}).get("clear_all")),
            )
        )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.transferred_history.delete",
        target_type="task",
        target_id=str(results[0]["task_id"]) if results else None,
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"deleted={sum(int(x.get('deleted') or 0) for x in results)}",
    )
    db.commit()
    return {"items": results}


@router.post('/{task_id:int}/shareurls/check', response_model=TaskShareUrlsCheckOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_check_task_shareurls(
    request: Request,
    task_id: int,
    payload: TaskShareUrlsCheckIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = get_task(db, task_id)
    results = check_task_share_links(db, task, shareurls=(payload.shareurls if payload is not None else None))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.shareurls_check',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"checked={len(results)}, valid={sum(1 for x in results if x['ok'])}",
    )
    db.commit()
    return TaskShareUrlsCheckOut(items=[TaskShareUrlsCheckItemOut(**x) for x in results])


@router.post('/{task_id:int}/shareurls/activate', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_activate_task_shareurl(request: Request, task_id: int, payload: TaskShareUrlActivateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = get_task(db, task_id)
    url = str(payload.shareurl or "").strip()
    known = {x["url"] for x in load_share_links(task)}
    if url not in known:
        raise bad_request('TASK_SHAREURL_NOT_IN_LIST', '指定链接不在任务的分享链接列表中')
    promote_link(db, task_id, url)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.shareurl_switch',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"手动切换主链接：{url}",
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.post('/share/preview', response_model=SharePreviewOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview(payload: SharePreviewIn, db: Session = Depends(get_db)):
    drive_type = AdapterRegistry.detect_drive_type(payload.shareurl)
    if drive_type is None:
        raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
    account_name = payload.account_name or _pick_default_account_name(db, drive_type)
    if payload.account_name and _get_active_account(db, payload.account_name) is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '指定账号不存在或不可用')
    manager = DatabaseAccountManager(db, no_login=True)
    task_payload = {"shareurl": payload.shareurl, "account_name": account_name}
    adapter = manager.get_adapter_for_task(task_payload, allow_inactive=True)
    if adapter is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    pwd_id, passcode, extracted_pdir_fid, _ = adapter.extract_url(payload.shareurl)
    if not pwd_id:
        raise bad_request('TASK_SHAREURL_INVALID', '无法解析分享链接')
    token_response = adapter.get_stoken(pwd_id, passcode or '')
    stoken = ((token_response or {}).get("data") or {}).get("stoken")
    if not stoken:
        message = (token_response or {}).get("message") or "获取分享 token 失败"
        raise bad_request('TASK_SHARE_TOKEN_FAILED', str(message))
    pdir_fid = payload.pdir_fid if payload.pdir_fid is not None else (extracted_pdir_fid or "")
    detail = adapter.get_detail(pwd_id, stoken, pdir_fid or "")
    data = (detail or {}).get("data") or {}
    if isinstance(data, dict):
        resolved = str(data.get("resolved_pdir_fid") or "").strip()
        if resolved:
            pdir_fid = resolved
    raw_items = (data.get("list") if isinstance(data, dict) else None) or []
    taskname = str(payload.taskname or "")
    pattern = str(payload.pattern or "")
    replace = str(payload.replace or "")
    savepath = str(payload.savepath or "").strip().rstrip("/")
    update_subdir = str(payload.update_subdir or "").strip()
    startfid = str(payload.startfid or "").strip()
    ignore_ext = bool(payload.ignore_extension)

    from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

    tmdb_cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    disable_guessit_fallback = bool(tmdb_cfg.get("disable_guessit_tmdb_fallback_rename") or False)
    tv_tpl = str(tmdb_cfg.get("guessit_tmdb_tv_rename_template") or "").strip()
    movie_tpl = str(tmdb_cfg.get("guessit_tmdb_movie_rename_template") or "").strip()
    tmdb_series_title = None
    tmdb_tv_seasons = None
    tmdb_year = None
    tmdb_id = int(payload.tmdb_id) if payload.tmdb_id is not None else 0
    tmdb_media_type = str(payload.tmdb_media_type or "").strip().lower()
    if not disable_guessit_fallback and tmdb_id > 0 and tmdb_media_type in ("movie", "tv"):
        try:
            from app.services.tmdb_cache import get_tmdb_detail_cached

            configured, detail, _, _episode_weekdays, _row = get_tmdb_detail_cached(db, media_type=tmdb_media_type, tmdb_id=tmdb_id)
            if configured and isinstance(detail, dict):
                tmdb_series_title = detail.get("name") if tmdb_media_type == "tv" else detail.get("title")
                if tmdb_media_type == "tv":
                    raw_seasons = detail.get("seasons")
                    tmdb_tv_seasons = raw_seasons if isinstance(raw_seasons, list) else None
                if tmdb_media_type == "movie":
                    rd = str(detail.get("release_date") or "").strip()
                    if len(rd) >= 4 and rd[:4].isdigit():
                        tmdb_year = int(rd[:4])
        except Exception:
            tmdb_series_title = None

    dir_file_list: list[dict] = []
    dir_filename_list: list[str] = []
    if savepath:
        dest_adapter = None
        account_row = _get_active_account(db, account_name) if account_name else None
        if account_row is not None:
            cfg = AdapterRegistry.parse_config_json(account_row.drive_type, account_row.config_json, account_row.cookie)
            cookie = AdapterRegistry.serialize_config(account_row.drive_type, cfg)
            dest_adapter = AdapterFactory.create_adapter(
                account_row.drive_type,
                cookie,
                0,
                config=cfg,
                account_name=account_row.name,
                no_login=False,
            )
            if dest_adapter is not None:
                try:
                    ok = dest_adapter.init()
                except Exception:
                    ok = None
                if not ok:
                    dest_adapter = None
        normalized = re.sub(r"/+", "/", savepath)
        dest_fid = None
        try:
            fid_list = (dest_adapter.get_fids([normalized]) if dest_adapter is not None else []) or []
            match = None
            for item in fid_list:
                item_path = item.get("file_path") or item.get("path") or item.get("filePath")
                if item_path == normalized:
                    match = item
                    break
            if match is None and fid_list:
                match = fid_list[0]
            if match and match.get("fid"):
                dest_fid = str(match.get("fid"))
        except Exception:
            dest_fid = None
        if dest_fid:
            listing = (dest_adapter.ls_dir(dest_fid, max_items=2000) if dest_adapter is not None else {}) or {}
            dir_file_list = (((listing or {}).get("data") or {}).get("list")) or []
            for raw in dir_file_list:
                if _bool_is_dir(raw):
                    continue
                name = _pick_name(raw)
                if name:
                    dir_filename_list.append(name)

    from app.services.magic_regex import get_enabled_magic_regex_map

    mr = MagicRename(magic_regex=get_enabled_magic_regex_map(db))
    mr.set_taskname(taskname)
    pattern, replace = mr.magic_regex_conv(pattern, replace)
    filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
    default_transfer_all_mode = (not pattern.strip()) and (not replace.strip()) and (not bool(tmdb_series_title))
    try:
        compiled_search = re.compile(pattern) if pattern else None
    except re.error as e:
        raise bad_request("TASK_REGEX_INVALID", f"pattern 正则不合法: {e}")
    try:
        compiled_subdir = re.compile(update_subdir) if update_subdir else None
    except re.error as e:
        raise bad_request("TASK_REGEX_INVALID", f"update_subdir 正则不合法: {e}")
    video_exts = {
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
        ".ios",
        ".cas",
        ".zip",
    }

    def _is_video_name(name: str) -> bool:
        try:
            _base, _ext = os.path.splitext(str(name or ""))
        except Exception:
            return False
        return bool(_ext) and _ext.lower() in video_exts

    def _to_ts(v):
        try:
            return float(v)
        except Exception:
            return None

    def _preview_rename(file_name: str) -> str:
        if filter_only_mode or default_transfer_all_mode:
            return file_name
        if not disable_guessit_fallback and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
            try:
                from app.extensions.runtime.guessit_fallback import guessit_media_target

                return (
                    guessit_media_target(
                        file_name,
                        media_type=tmdb_media_type,
                        tmdb_title=(str(tmdb_series_title) if tmdb_series_title else None),
                        tmdb_year=tmdb_year,
                        tv_seasons=tmdb_tv_seasons,
                        tv_rename_template=tv_tpl or None,
                        movie_rename_template=movie_tpl or None,
                        trace_tag="preview",
                    )
                    or file_name
                )
            except Exception:
                return file_name
        try:
            return mr.sub(pattern, replace, file_name)
        except re.error as e:
            detail = str(e)
            if "invalid group reference" in detail:
                raise bad_request(
                    "TASK_REGEX_INVALID",
                    "replace 规则不合法: 引用了不存在的捕获分组",
                    detail=detail,
                ) from e
            raise bad_request(
                "TASK_REGEX_INVALID",
                f"replace 规则不合法: {detail}",
            ) from e

    start_episode_key = resolve_start_episode_key(
        startfid,
        share_files=raw_items,
        rename_name=_preview_rename,
        get_fid=_pick_fid,
        get_name=_pick_name,
    )
    start_skip_label = (
        f"起始集数之前(< {format_episode_anchor(start_episode_key[0], start_episode_key[1])})"
        if start_episode_key is not None
        else "起始集数之前"
    )

    def _mark_if_before_start(item: dict, renamed_name: str) -> bool:
        if start_episode_key is None:
            return False
        file_key = episode_key_from_renamed_name(renamed_name)
        if is_before_start_episode(file_key, start_episode_key):
            item["file_name_saved"] = start_skip_label
            return True
        return False

    preview_list: list[dict] = []
    for raw in raw_items[: payload.max_items]:
        fid = _pick_fid(raw)
        file_name = _pick_name(raw)
        if not fid or not file_name:
            continue
        is_dir = _bool_is_dir(raw)
        updated_at = _pick_updated_at(raw)
        size = _pick_size(raw)
        include_items = _pick_children_count(raw) if is_dir else None

        item: dict = {
            "fid": fid,
            "fid_token": _pick_fid_token(raw),
            "file_name": file_name,
            "dir": is_dir,
            "updated_at": updated_at,
            "size": size,
            "include_items": include_items,
            "file_name_re": None,
            "file_name_saved": None,
        }

        if is_dir:
            if compiled_subdir:
                if compiled_subdir.search(file_name):
                    item["file_name_re"] = file_name
                else:
                    item["file_name_saved"] = "目录未命中 update_subdir"
            else:
                item["file_name_saved"] = "未启用目录转存"
            preview_list.append(item)
            continue

        if filter_only_mode:
            matched = (not compiled_search) or bool(compiled_search.search(file_name))
            if not matched:
                item["file_name_saved"] = "未命中过滤规则"
                preview_list.append(item)
                continue

            if _mark_if_before_start(item, file_name):
                preview_list.append(item)
                continue

            saved = mr.is_exists(file_name, dir_filename_list, ignore_ext) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name
            preview_list.append(item)
            continue

        if default_transfer_all_mode:
            if _mark_if_before_start(item, file_name):
                preview_list.append(item)
                continue

            saved = mr.is_exists(file_name, dir_filename_list, ignore_ext) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name
            preview_list.append(item)
            continue

        if not _is_video_name(file_name):
            preview_list.append(item)
            continue

        search_re = compiled_subdir if (is_dir and compiled_subdir) else compiled_search
        matched = (not search_re) or bool(search_re.search(file_name))
        if matched:
            file_name_re = file_name
            if not is_dir:
                file_name_re = _preview_rename(file_name)
                if _mark_if_before_start(item, file_name_re):
                    preview_list.append(item)
                    continue
            saved = mr.is_exists(file_name_re, dir_filename_list, ignore_ext and not is_dir) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name_re
        preview_list.append(item)

    best: dict[str, tuple[tuple[float, float], int]] = {}
    for idx, f in enumerate(preview_list):
        if f.get("file_name_saved"):
            continue
        if f.get("dir"):
            continue
        target = f.get("file_name_re")
        if not target:
            continue
        key = os.path.splitext(target)[0] if ignore_ext else target
        sz = _pick_size(f)
        ts = _to_ts(f.get("updated_at"))
        score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
        prev = best.get(key)
        if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
            best[key] = (score, idx)
    if best:
        keep_idx = set(v[1] for v in best.values())
        for idx, f in enumerate(preview_list):
            if idx in keep_idx:
                continue
            if f.get("file_name_saved") or f.get("dir"):
                continue
            if f.get("file_name_re"):
                f["file_name_saved"] = "重命名冲突（保留最大）"
                f["file_name_re"] = None

    if re.search(r"\{I+\}", replace or ""):
        try:
            start_index = int(payload.sort_index or 1)
        except (TypeError, ValueError):
            start_index = 1
        dest_file_list_for_index = []
        for raw in dir_file_list:
            dest_file_list_for_index.append({"file_name": _pick_name(raw), "dir": _bool_is_dir(raw)})
        mr.set_dir_file_list(dest_file_list_for_index, replace, start_index=start_index)
        mr.sort_file_list(preview_list, start_index=start_index)

    items: list[SharePreviewItemOut] = []
    for it in preview_list:
        items.append(
            SharePreviewItemOut(
                fid=str(it["fid"]),
                fid_token=it.get("fid_token"),
                name=str(it["file_name"]),
                name_re=it.get("file_name_re"),
                is_dir=bool(it.get("dir")),
                updated_at=it.get("updated_at"),
                size=it.get("size"),
                children_count=it.get("include_items") if it.get("dir") else None,
                file_name=str(it["file_name"]),
                file_name_re=it.get("file_name_re"),
                file_name_saved=it.get("file_name_saved"),
                dir=bool(it.get("dir")),
                include_items=it.get("include_items") if it.get("dir") else None,
            )
        )
    return SharePreviewOut(
        drive_type=str(drive_type),
        suggested_account_name=account_name,
        pwd_id=str(pwd_id),
        pdir_fid=str(pdir_fid or ""),
        items=items,
    )


@router.post("/share/preview-batch", response_model=SharePreviewBatchOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview_batch(payload: SharePreviewBatchIn, db: Session = Depends(get_db)):
    out, changed = preview_share_batch(db, payload)
    if changed:
        db.commit()
    return out


@router.post('/drive/browse', response_model=DriveBrowseOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_drive_browse(payload: DriveBrowseIn, db: Session = Depends(get_db)):
    return browse_drive_directory(db, payload)


@router.post('/drive/mkdir', response_model=DriveMkdirOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_drive_mkdir(payload: DriveMkdirIn, db: Session = Depends(get_db)):
    if payload.account_name and _get_active_account(db, payload.account_name) is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用")
    if not payload.account_name:
        if not payload.shareurl:
            raise bad_request('TASK_ACCOUNT_REQUIRED', '缺少 account_name 或 shareurl')
        drive_type = AdapterRegistry.detect_drive_type(payload.shareurl)
        if drive_type is None:
            raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
        payload.account_name = _pick_default_account_name(db, drive_type)
    if not payload.account_name:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    manager = DatabaseAccountManager(db)
    task_payload = {"shareurl": payload.shareurl or "", "account_name": payload.account_name}
    manager.init_for_tasks([task_payload])
    adapter = manager.get_adapter_for_task(task_payload)
    if adapter is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    response = adapter.mkdir(payload.dir_path)
    return DriveMkdirOut(account_name=str(payload.account_name), dir_path=payload.dir_path, response=response or {})
