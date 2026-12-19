"""追剧转存历史：查询与删除。"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.task import Task

logger = logging.getLogger(__name__)


def _parse_entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        data = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return []
        data = parsed if isinstance(parsed, list) else []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        origin = str(item.get("origin_name") or "").strip() or None
        target = str(item.get("target_name") or "").strip() or None
        if not origin and not target:
            continue
        entry: dict[str, Any] = {
            "origin_name": origin,
            "target_name": target,
            "saved_fid": str(item.get("saved_fid") or "").strip() or None,
            "saved_at": str(item.get("saved_at") or "").strip() or None,
        }
        size = item.get("size")
        try:
            entry["size"] = int(size) if size is not None and str(size).strip() != "" else None
        except Exception:
            entry["size"] = None
        out.append(entry)
    return out


def list_transferred_history(db: Session) -> list[dict[str, Any]]:
    """按追剧任务聚合转存历史；无历史的任务不返回。"""
    rows = db.execute(
        select(Task).where(Task.task_type == "drama").order_by(Task.id.asc())
    ).scalars().all()
    result: list[dict[str, Any]] = []
    for task in rows:
        entries = _parse_entries(getattr(task, "transferred_history_json", None))
        if not entries:
            continue
        items = []
        for idx, entry in enumerate(entries):
            items.append(
                {
                    "index": idx,
                    "display_name": entry.get("target_name") or entry.get("origin_name") or "",
                    "origin_name": entry.get("origin_name"),
                    "target_name": entry.get("target_name"),
                    "saved_at": entry.get("saved_at"),
                    "saved_fid": entry.get("saved_fid"),
                    "size": entry.get("size"),
                }
            )
        result.append(
            {
                "task_id": int(getattr(task, "id", 0) or 0),
                "task_uid": str(getattr(task, "task_uid", "") or ""),
                "taskname": str(getattr(task, "taskname", "") or ""),
                "entries": items,
                "count": len(items),
            }
        )
    return result


def delete_transferred_history_entries(
    db: Session,
    *,
    task_id: int,
    indexes: list[int] | None = None,
    clear_all: bool = False,
) -> dict[str, Any]:
    """删除指定任务的转存历史条目；clear_all 或 indexes。"""
    task = db.get(Task, int(task_id))
    if task is None:
        return {"task_id": int(task_id), "deleted": 0, "remaining": 0}
    entries = _parse_entries(getattr(task, "transferred_history_json", None))
    if not entries:
        task.transferred_history_json = None
        db.flush()
        return {"task_id": int(task_id), "deleted": 0, "remaining": 0}
    if clear_all:
        deleted = len(entries)
        task.transferred_history_json = None
        db.flush()
        return {"task_id": int(task_id), "deleted": deleted, "remaining": 0}
    drop = {int(i) for i in (indexes or []) if int(i) >= 0}
    kept = [e for idx, e in enumerate(entries) if idx not in drop]
    deleted = len(entries) - len(kept)
    task.transferred_history_json = json.dumps(kept, ensure_ascii=False) if kept else None
    db.flush()
    return {"task_id": int(task_id), "deleted": deleted, "remaining": len(kept)}
