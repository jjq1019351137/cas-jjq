"""追剧运行后延时触发：系统空闲时为「仅主链」任务补充备用分享链接（约 5 条总量）。"""
from __future__ import annotations

import logging
import random
import time

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.task import Task
from app.schemas.task_browse import SharePreviewBatchIn
from app.services.drama_share_repair import (
    _pick_drive_type,
    _pick_match_names,
    _pick_search_keywords,
    _rewrite_shareurl_with_fid,
    _REPAIR_KEEP_CANDIDATES,
)
from app.services.resource_search import fetch_task_suggestions
from app.services.share_preview_batch import preview_share_batch
from app.services.task_share_links import (
    STATUS_INVALID,
    append_backup_share_urls,
    load_share_links,
    purge_invalid_share_links,
)
from app.services.title_match import title_matches_names
from app.extensions.runtime.adapter_registry import AdapterRegistry

logger = logging.getLogger(__name__)


def _is_system_busy() -> bool:
    """粗略判断是否有追剧/同步执行占用。"""
    try:
        from app.models.task_execution import TaskExecution
        from app.models.sync_execution import SyncExecution
        from sqlalchemy import func

        with SessionLocal() as db:
            drama_running = (
                db.execute(
                    select(func.count())
                    .select_from(TaskExecution)
                    .where(TaskExecution.status == "running", TaskExecution.finished_at.is_(None))
                ).scalar()
                or 0
            )
            sync_running = (
                db.execute(
                    select(func.count())
                    .select_from(SyncExecution)
                    .where(SyncExecution.status == "running", SyncExecution.finished_at.is_(None))
                ).scalar()
                or 0
            )
            return int(drama_running) + int(sync_running) > 0
    except Exception:
        return False


def append_backups_for_single_link_tasks(*, max_tasks: int = 20) -> dict:
    """为仅有一条有效分享链接的追剧任务搜索并追加备选（约 5 条总量）。"""
    if _is_system_busy():
        logger.info("[idle-backup] skip: system busy")
        return {"checked": 0, "updated": 0, "skipped_busy": True}

    updated = 0
    checked = 0
    with SessionLocal() as db:
        rows = (
            db.execute(
                select(Task).where(Task.enabled.is_(True), Task.task_type == "drama").order_by(Task.id.asc())
            )
            .scalars()
            .all()
        )
        targets: list[Task] = []
        for task in rows:
            purge_invalid_share_links(db, task)
            links = [x for x in load_share_links(task) if x["status"] != STATUS_INVALID]
            if len(links) == 1 and str(getattr(task, "shareurl", "") or "").strip():
                targets.append(task)
            if len(targets) >= max_tasks:
                break

        for task in targets:
            checked += 1
            try:
                drive_type = _pick_drive_type(db, task)
                if not drive_type:
                    continue
                old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
                match_names = _pick_match_names(db, task)
                candidate_urls: list[str] = []
                seen: set[str] = {old_shareurl} if old_shareurl else set()
                for kw in _pick_search_keywords(db, task):
                    suggestions, _changed, _msg = fetch_task_suggestions(
                        db, keyword=kw, deep=1, drive_type=drive_type
                    )
                    for item in suggestions or []:
                        url = str((item or {}).get("shareurl") or "").strip()
                        if not url or url in seen:
                            continue
                        if AdapterRegistry.detect_drive_type(url) != drive_type:
                            continue
                        title = str((item or {}).get("taskname") or (item or {}).get("content") or "").strip()
                        if match_names and not title_matches_names(title, match_names):
                            continue
                        seen.add(url)
                        candidate_urls.append(url)
                        if len(candidate_urls) >= 20:
                            break
                    if candidate_urls:
                        break
                if not candidate_urls:
                    continue
                batch_out, _ = preview_share_batch(
                    db, SharePreviewBatchIn(shareurls=candidate_urls, account_name=None)
                )
                ok_urls: list[str] = []
                for row in batch_out.items or []:
                    if not bool(getattr(row, "ok", False)):
                        continue
                    raw_url = str(getattr(row, "shareurl", "") or "").strip()
                    rewritten = _rewrite_shareurl_with_fid(
                        raw_url, str(getattr(row, "resolved_pdir_fid", None) or "")
                    )
                    ok_urls.append(rewritten or raw_url)
                    if len(ok_urls) >= max(0, _REPAIR_KEEP_CANDIDATES - 1):
                        break
                added = append_backup_share_urls(
                    db,
                    task,
                    ok_urls,
                    source="idle_backup",
                    max_total=_REPAIR_KEEP_CANDIDATES,
                )
                if added:
                    updated += 1
                    logger.info(
                        "[idle-backup] task_id=%s name=%s added=%s",
                        int(getattr(task, "id", 0) or 0),
                        str(getattr(task, "taskname", "") or ""),
                        len(added),
                    )
            except Exception as e:
                logger.warning(
                    "[idle-backup] task_id=%s err=%s",
                    int(getattr(task, "id", 0) or 0),
                    str(e),
                )
            time.sleep(random.uniform(0.2, 0.5))

        db.commit()
    logger.info("[idle-backup] done checked=%s updated=%s", checked, updated)
    return {"checked": checked, "updated": updated, "skipped_busy": False}
