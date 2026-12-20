from __future__ import annotations

import os
import random
import time
import logging
from typing import Any

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.settings import settings
from app.db.session import SessionLocal, is_lock_error
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services.notifications.sender import send_runtime
from app.services import audit
from app.services.notifications.task_notify import DRAMA_NOTIFY_TITLE, build_task_section
from app.services.task_scheduler import get_or_create_task_scheduler_setting
from app.services.drama_share_repair import repair_banned_drama_tasks
from app.services.tmdb_cache import purge_cold_cache, refresh_expired_cache, refresh_linked_tasks
from app.services.tmdb_cache_scheduler import get_or_create_tmdb_cache_scheduler_setting
from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting
from app.services.drive_accounts import is_transient_probe_error, probe_drive_account, sign_in_drive_account
from app.services.drama_linked_pipeline import DramaLinkedBatchItem, run_drama_linked_batch_pipeline
from app.services.sync_execution_cleanup import purge_old_sync_executions
from app.services.sync_execution_recovery import abort_stale_running_sync_executions
from app.services.sync_task_triggers import should_trigger_linked_sync_for_drama_execution
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.task_executor import TaskExecutor
from app.extensions.runtime.execution_log import ExecutionLog
from app.core.errors import ApiError


logger = logging.getLogger(__name__)

def _extract_execution_log_section_lines(run_log: str, title: str) -> list[str]:
    target = f"==============={str(title or '').strip()}==============="
    lines = [str(line or "") for line in str(run_log or "").splitlines()]
    collected: list[str] = []
    in_section = False
    for raw in lines:
        line = str(raw or "")
        if line.startswith("==============="):
            if line == target:
                in_section = True
                continue
            if in_section:
                break
        if in_section:
            collected.append(line)
    return collected


def _random_sleep(max_seconds: int, label: str) -> float:
    """自动调度随机休眠：随机取 0~max_seconds 秒，打散周期内的固定运行时间点"""
    if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
        return 0.0
    try:
        limit = int(max_seconds or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return 0.0
    seconds = random.uniform(0, limit)
    logger.info("追剧任务调度随机休眠: %s %.1f 秒（上限 %s 秒）", label, seconds, limit)
    time.sleep(seconds)
    return seconds


class TaskSchedulerManager:
    def __init__(self):
        self.scheduler: BackgroundScheduler | None = None

    def start(self) -> None:
        if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if self.scheduler is not None:
            return
        self.scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
        self.scheduler.start()
        self.reload()
        try:
            self.scheduler.add_job(
                run_sync_execution_recovery,
                trigger=CronTrigger(minute="*/10", timezone="Asia/Shanghai"),
                id="sync_execution_recovery",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.error(f"同步执行兜底调度加载失败: {e}")
        try:
            from apscheduler.triggers.interval import IntervalTrigger

            from app.services.deferred_sync_delete import process_due_deferred_sync_deletes

            # 与同步任务联动的延时删除兜底轮询（不依赖 OpenList 清理）
            self.scheduler.add_job(
                process_due_deferred_sync_deletes,
                trigger=IntervalTrigger(seconds=30, timezone="Asia/Shanghai"),
                id="deferred_sync_delete_poll",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.error(f"延时删除轮询调度加载失败: {e}")
    def shutdown(self) -> None:
        if self.scheduler is None:
            return
        self.scheduler.shutdown(wait=False)
        self.scheduler = None

    def reload(self) -> None:
        if self.scheduler is None:
            return
        with SessionLocal() as db:
            try:
                setting = get_or_create_task_scheduler_setting(db)
                db.commit()
                db.refresh(setting)
                self._apply_setting(setting)
            except OperationalError as e:
                logger.error(f"任务调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"任务调度配置应用失败: {e}")

            try:
                tmdb_cache_setting = get_or_create_tmdb_cache_scheduler_setting(db)
                db.commit()
                db.refresh(tmdb_cache_setting)
                self._apply_tmdb_cache_setting(tmdb_cache_setting)
            except OperationalError as e:
                logger.error(f"TMDB 缓存调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"TMDB 缓存调度配置应用失败: {e}")

            try:
                drive_probe_setting = get_or_create_drive_account_probe_scheduler_setting(db)
                db.commit()
                db.refresh(drive_probe_setting)
                self._apply_drive_account_probe_setting(drive_probe_setting)
            except OperationalError as e:
                logger.error(f"驱动账号探测调度配置加载失败: {e}")
                return
            except Exception as e:
                logger.error(f"驱动账号探测调度配置应用失败: {e}")

    def _apply_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "drama_tasks"
        if not bool(setting.enabled):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
        else:
            try:
                trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
                self.scheduler.add_job(
                    run_drama_tasks,
                    trigger=trigger,
                    id=job_id,
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=60,
                )
            except Exception as e:
                logger.error(f"任务调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
                if self.scheduler.get_job(job_id):
                    self.scheduler.remove_job(job_id)

        self._apply_openlist_cleanup_setting(setting)

    def _apply_openlist_cleanup_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "openlist_media_cleanup"
        enabled = bool(getattr(setting, "openlist_cleanup_enabled", False))
        path = str(getattr(setting, "openlist_cleanup_path", "") or "").strip()
        if not enabled or not path:
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info("已移除 OpenList 媒体清理调度")
            return
        crontab = str(getattr(setting, "openlist_cleanup_crontab", "") or "").strip() or "0 3 * * *"
        timezone = str(getattr(setting, "timezone", "") or "Asia/Shanghai")
        try:
            trigger = CronTrigger.from_crontab(crontab, timezone=timezone)
            self.scheduler.add_job(
                run_openlist_media_cleanup,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.error("OpenList 清理调度 crontab 无效 job_id=%s crontab=%s: %s", job_id, crontab, e)
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        job = self.scheduler.get_job(job_id)
        logger.info(
            "已加载 OpenList 媒体清理调度 path=%s crontab=%s timezone=%s next_run=%s",
            path,
            crontab,
            timezone,
            getattr(job, "next_run_time", None),
        )

    def _apply_tmdb_cache_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "tmdb_cache_refresh"
        if not bool(getattr(setting, "enabled", False)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info("已移除 TMDB 缓存定时刷新调度")
            return
        try:
            trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
            self.scheduler.add_job(
                run_tmdb_cache_refresh,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.error(f"TMDB 缓存调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        job = self.scheduler.get_job(job_id)
        logger.info(
            "已加载 TMDB 缓存定时刷新调度 only_refresh_linked_tasks=%s max_items_per_run=%s crontab=%s timezone=%s next_run=%s",
            bool(getattr(setting, "only_refresh_linked_tasks", True)),
            int(getattr(setting, "max_items_per_run", 200) or 200),
            str(getattr(setting, "crontab", "")),
            str(getattr(setting, "timezone", "")),
            getattr(job, "next_run_time", None),
        )


    def _apply_drive_account_probe_setting(self, setting: Any) -> None:
        if self.scheduler is None:
            return
        job_id = "drive_account_probe"
        if not bool(getattr(setting, "enabled", False)):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info("已移除驱动账号探测调度")
            return
        try:
            trigger = CronTrigger.from_crontab(str(setting.crontab), timezone=str(setting.timezone or "Asia/Shanghai"))
            self.scheduler.add_job(
                run_drive_account_probe,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.error(f"驱动账号探测调度 crontab 无效 job_id={job_id} crontab={getattr(setting, 'crontab', '')}: {e}")
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
            return
        job = self.scheduler.get_job(job_id)
        logger.info(
            "已加载驱动账号探测调度 enabled_only=%s crontab=%s timezone=%s next_run=%s",
            bool(getattr(setting, "enabled_only", True)),
            str(getattr(setting, "crontab", "")),
            str(getattr(setting, "timezone", "")),
            getattr(job, "next_run_time", None),
        )


def run_drama_tasks() -> None:
    # 整批开始前随机延迟，避免每个调度周期都在同一时间点运行
    _random_sleep(settings.drama_schedule_random_delay_max_seconds, "整批延迟")
    task_ids: list[int] = []
    task_payloads: list[dict[str, Any]] = []
    with SessionLocal() as db:
        try:
            from app.extensions.runtime.plugin_loader import sync_plugin_definitions

            sync_plugin_definitions(db)
            db.commit()
        except Exception:
            db.rollback()
        rows = (
            db.execute(select(Task.id, Task.task_uid, Task.account_name, Task.shareurl).where(Task.enabled.is_(True), Task.task_type == "drama").order_by(Task.id.asc()))
            .all()
        )
        for tid, uid, account_name, shareurl in rows:
            if tid is None:
                continue
            task_ids.append(int(tid))
            task_payloads.append({"task_uid": uid, "account_name": account_name, "shareurl": shareurl})

    account_manager = None
    if task_payloads:
        try:
            with SessionLocal() as adb:
                account_manager = DatabaseAccountManager(adb)
            if account_manager is not None:
                account_manager.init_for_tasks(task_payloads)
        except Exception:
            account_manager = None

    sections: list[str] = []
    linked_candidates: list[DramaLinkedBatchItem] = []

    for index, task_id in enumerate(task_ids):
        if index > 0:
            # 任务之间随机间隔，避免连续请求过于密集
            _random_sleep(settings.drama_schedule_task_interval_max_seconds, "任务间隔")
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                with SessionLocal() as db:
                    task = db.get(Task, int(task_id))
                if task is None:
                    break
                execution = TaskExecutor(db=None).run_task(
                    task,
                    account_manager=account_manager,
                    init_account_for_task=False,
                    defer_plugins=False,
                    allow_drama_plugins=True,
                    keep_runtime_tree=True,
                    audit_source=audit.SOURCE_SCHEDULER,
                )
                try:
                    auto_update_lines = _extract_execution_log_section_lines(
                        str(getattr(execution, "run_log", "") or ""),
                        "自动换链",
                    )
                    if auto_update_lines:
                        logger.info(
                            "追剧任务调度阶段: 自动换链 task_id=%s task_uid=%s",
                            int(getattr(task, "id", 0) or 0),
                            str(getattr(task, "task_uid", "") or "").strip(),
                        )
                        for line in auto_update_lines:
                            if not str(line or "").strip():
                                continue
                            logger.info("追剧自动换链: %s", line)
                except Exception:
                    pass
                should_notify = False
                try:
                    section, should_notify = build_task_section(task, execution)
                    if should_notify and section:
                        sections.append(section)
                except Exception:
                    pass
                try:
                    if should_trigger_linked_sync_for_drama_execution(execution):
                        uid = str(getattr(task, "task_uid", "") or "").strip()
                        task_data = getattr(execution, "_runtime_task_data", None)
                        adapter = getattr(execution, "_runtime_adapter", None)
                        tree = getattr(execution, "_runtime_tree", None)
                        account_name = str(
                            (task_data or {}).get("account_name") or getattr(adapter, "account_name", "") or ""
                        ).strip()
                        savepath = str((task_data or {}).get("savepath") or getattr(task, "savepath", "") or "").strip()
                        changed_dirs = getattr(tree, "_changed_relative_dirs", None)
                        normalized_changed_dirs = [
                            str(item or "").strip() for item in (changed_dirs or []) if str(item or "").strip()
                        ]
                        account_id = 0
                        if account_name:
                            with SessionLocal() as ldb:
                                found_id = (
                                    ldb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                                )
                            account_id = int(found_id or 0)
                        if uid and account_id > 0 and savepath:
                            linked_candidates.append(
                                DramaLinkedBatchItem(
                                    task_uid=uid,
                                    task_id=int(getattr(task, "id", 0) or 0) or None,
                                    account_id=account_id,
                                    savepath=savepath,
                                    changed_relative_dirs=normalized_changed_dirs or None,
                                )
                            )
                except Exception:
                    pass
                break
            except OperationalError as exc:
                if attempt < max_attempts and is_lock_error(exc):
                    time.sleep(0.2 * attempt)
                    continue
                logger.warning("追剧任务调度执行异常 task_id=%s err=%s", task_id, str(exc))
                break
            except Exception as exc:
                logger.warning("追剧任务调度执行失败 task_id=%s err=%s", task_id, str(exc))
                break

    with SessionLocal() as db:
        if sections:
            try:
                send_runtime(db, DRAMA_NOTIFY_TITLE, "\n\n".join(sections))
                db.commit()
            except Exception:
                db.rollback()
        try:
            logger.info("追剧任务调度阶段: 封禁修复")
            repair_result = repair_banned_drama_tasks(db)
            db.commit()
            logger.info(
                "追剧封禁修复: checked=%s repaired=%s",
                int((repair_result or {}).get("checked") or 0),
                int((repair_result or {}).get("repaired") or 0),
            )
        except Exception:
            db.rollback()
    if linked_candidates:
        logger.info("追剧任务调度联动后置阶段: 候选任务数=%d", len(linked_candidates))
        elog = ExecutionLog(emit_line=lambda s: logger.info("追剧联动后置: %s", s))
        try:
            run_drama_linked_batch_pipeline(
                items=linked_candidates,
                source="scheduler.run_drama_tasks",
                log=elog,
            )
        except Exception as exc:
            logger.exception("追剧联动后置阶段异常 err=%s", str(exc).strip() or type(exc).__name__)

    # 定时追剧（含联动）结束后延时 3 分钟，空闲时为「仅主链」任务追加备用链接
    schedule_drama_backup_append(delay_minutes=3)


def schedule_drama_backup_append(*, delay_minutes: float = 3) -> None:
    """追剧定时/手动运行后预约：延时补充主链任务的备用分享链接。"""
    try:
        mgr = task_scheduler_manager
        if mgr is None or getattr(mgr, "scheduler", None) is None:
            logger.warning("预约空闲补备选失败: scheduler 未启动")
            return
        tz_name = "Asia/Shanghai"
        try:
            with SessionLocal() as db:
                setting = get_or_create_task_scheduler_setting(db)
                tz_name = str(getattr(setting, "timezone", "") or "Asia/Shanghai")
        except Exception:
            pass
        minutes = max(0.5, float(delay_minutes))
        run_at = datetime.now(ZoneInfo(tz_name)) + timedelta(minutes=minutes)
        mgr.scheduler.add_job(
            run_idle_backup_append,
            trigger=DateTrigger(run_date=run_at),
            id="drama_idle_backup_append",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        logger.info("已预约空闲补备选任务 delay_minutes=%s run_at=%s", minutes, run_at.isoformat())
    except Exception as e:
        logger.warning("预约空闲补备选失败: %s", e)


# 兼容旧名
def _schedule_idle_backup_append(*, delay_hours: float = 0.05, delay_minutes: float | None = None) -> None:
    if delay_minutes is None:
        delay_minutes = float(delay_hours) * 60.0
    schedule_drama_backup_append(delay_minutes=float(delay_minutes))


def run_idle_backup_append() -> None:
    from app.services.drama_backup_idle import _is_system_busy, append_backups_for_single_link_tasks

    # 若仍忙（追剧/同步进行中），延后 3 分钟再试
    try:
        if _is_system_busy():
            logger.info("空闲补备选：系统仍忙，3 分钟后重试")
            schedule_drama_backup_append(delay_minutes=3)
            return
    except Exception:
        pass
    try:
        result = append_backups_for_single_link_tasks()
        logger.info("空闲补备选完成: %s", result)
    except Exception as e:
        logger.warning("空闲补备选执行失败: %s", e)


def run_sync_execution_recovery() -> None:
    with SessionLocal() as db:
        try:
            n = abort_stale_running_sync_executions(db, threshold_seconds=2 * 60 * 60)
            cleanup = purge_old_sync_executions(db, keep_per_task=1)
            if n or int(cleanup.get("deleted_executions") or 0) or int(cleanup.get("deleted_files") or 0):
                db.commit()
                if cleanup.get("deleted_executions") or cleanup.get("deleted_files"):
                    logger.info(
                        "同步执行历史清理完成 sync_tasks=%s deleted_executions=%s deleted_files=%s",
                        int(cleanup.get("sync_tasks") or 0),
                        int(cleanup.get("deleted_executions") or 0),
                        int(cleanup.get("deleted_files") or 0),
                    )
            else:
                db.rollback()
        except OperationalError as e:
            logger.error(f"同步执行兜底调度失败: {e}")
            db.rollback()
        except Exception as e:
            logger.error(f"同步执行兜底调度异常: {e}")
            db.rollback()


def run_tmdb_cache_refresh() -> None:
    with SessionLocal() as db:
        setting = get_or_create_tmdb_cache_scheduler_setting(db)
        db.commit()
        db.refresh(setting)

        max_items = int(getattr(setting, "max_items_per_run", 200) or 200)
        only_linked = bool(getattr(setting, "only_refresh_linked_tasks", True))
        retention_days = int(getattr(setting, "retention_days", 60) or 60)

        try:
            if only_linked:
                result = refresh_linked_tasks(db, enabled_only=True, max_items=max_items, force=True)
            else:
                result = refresh_expired_cache(db, max_items=max_items, force=True)
            deleted = purge_cold_cache(db, retention_days=retention_days)
            db.commit()
            logger.info(
                "TMDB 缓存定时刷新执行完成 only_refresh_linked_tasks=%s max_items_per_run=%s refreshed=%s targets=%s configured=%s purged=%s",
                only_linked,
                max_items,
                int(result.get("refreshed") or 0),
                int(result.get("targets") or 0),
                int(result.get("configured") or 0),
                int(deleted),
            )
        except Exception as e:
            db.rollback()
            logger.warning(
                "TMDB 缓存定时刷新执行失败 only_refresh_linked_tasks=%s max_items_per_run=%s retention_days=%s err=%s",
                only_linked,
                max_items,
                retention_days,
                str(e),
            )


def run_drive_account_probe() -> None:
    def _is_sqlite_locked(exc: Exception) -> bool:
        if not isinstance(exc, OperationalError):
            return False
        return is_lock_error(exc)

    with SessionLocal() as db:
        setting = get_or_create_drive_account_probe_scheduler_setting(db)
        db.commit()
        db.refresh(setting)
        enabled_only = bool(getattr(setting, "enabled_only", True))
        accounts = (
            db.execute(select(DriveAccount).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
            .scalars()
            .all()
        )
        account_ids = []
        skipped = 0
        for account in accounts:
            if enabled_only and not bool(getattr(account, "enabled", False)):
                skipped += 1
                continue
            account_id = int(getattr(account, "id", 0) or 0)
            if account_id > 0:
                account_ids.append(account_id)

    logger.info("开始执行驱动账号自动探测 enabled_only=%s accounts=%s", enabled_only, len(account_ids) + skipped)
    ok = 0
    failed = 0

    for account_id in account_ids:
        probed_status: str | None = None
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                with SessionLocal() as rdb:
                    account = rdb.get(DriveAccount, account_id)
                    prev_status = getattr(account, "runtime_status", None) if account is not None else None
                    prev_enabled = bool(getattr(account, "enabled", True)) if account is not None else True
                with SessionLocal() as db:
                    probed = probe_drive_account(db, account_id)
                    new_status = getattr(probed, "runtime_status", None)
                    new_enabled = bool(getattr(probed, "enabled", True))
                    last_error = str(getattr(probed, "last_error", "") or "").strip()
                    notify_content = None
                    if (prev_enabled and not new_enabled) or (
                        prev_status == "active" and new_status in {"inactive", "error"} and new_status != prev_status
                    ):
                        lines = [
                            "驱动账号状态异常",
                            "触发: 自动探测",
                            f"账号: {getattr(probed, 'name', '')} (id={account_id})",
                            f"类型: {getattr(probed, 'drive_type', '')}",
                            f"状态: {prev_status or '-'} -> {new_status or '-'}",
                            f"启用: {prev_enabled} -> {new_enabled}",
                        ]
                        if last_error:
                            lines.append(f"错误: {last_error}")
                        notify_content = "\n".join(lines)
                    if notify_content:
                        send_runtime(db, DRAMA_NOTIFY_TITLE, notify_content)
                        db.commit()
                    probed_status = str(new_status or "").strip() or None
                    ok += 1
                    break
            except OperationalError as exc:
                if attempt < max_attempts and _is_sqlite_locked(exc):
                    time.sleep(0.2 * attempt)
                    continue
                logger.warning("驱动账号自动探测异常 account_id=%s err=%s", account_id, str(exc))
                failed += 1
                break
            except Exception as exc:
                try:
                    with SessionLocal() as db:
                        account = db.get(DriveAccount, account_id)
                        prev_status = getattr(account, "runtime_status", None) if account is not None else None
                        prev_enabled = bool(getattr(account, "enabled", True)) if account is not None else True
                        if account is not None:
                            # 网络/服务端抖动不降级状态，否则一次探测异常就使账号在各选号链路不可用，
                            # 绕过了 probe 里「累计多次才禁用」的阈值语义
                            transient = is_transient_probe_error(exc)
                            if not transient:
                                account.runtime_status = "inactive"
                            account.last_error = (
                                f"网络或接口暂时异常（未降级状态）：{exc}" if transient else str(exc)
                            )
                            db.commit()
                            if not transient and (prev_enabled or prev_status == "active"):
                                lines = [
                                    "驱动账号状态异常",
                                    "触发: 自动探测",
                                    f"账号: {getattr(account, 'name', '')} (id={account_id})",
                                    f"类型: {getattr(account, 'drive_type', '')}",
                                    f"状态: {prev_status or '-'} -> inactive",
                                    f"启用: {prev_enabled} -> {bool(getattr(account, 'enabled', True))}",
                                    f"错误: {str(exc)}",
                                ]
                                send_runtime(db, DRAMA_NOTIFY_TITLE, "\n".join(lines))
                                db.commit()
                except Exception:
                    logger.exception("驱动账号自动探测失败后的状态回写异常 account_id=%s", account_id)
                logger.warning("驱动账号自动探测失败 account_id=%s err=%s", account_id, str(exc))
                failed += 1
                break

        if probed_status != "active":
            continue

        max_signin_attempts = 3
        for attempt in range(1, max_signin_attempts + 1):
            with SessionLocal() as sdb:
                try:
                    sign_in_drive_account(sdb, account_id)
                    sdb.commit()
                    break
                except ApiError as exc:
                    sdb.rollback()
                    if exc.code in {"DRIVE_SIGNIN_UNSUPPORTED"}:
                        logger.info("驱动账号自动签到不支持 account_id=%s", account_id)
                    else:
                        logger.warning(
                            "驱动账号自动签到失败 account_id=%s code=%s msg=%s",
                            account_id,
                            exc.code,
                            exc.message,
                        )
                    break
                except OperationalError as exc:
                    sdb.rollback()
                    if attempt < max_signin_attempts and _is_sqlite_locked(exc):
                        time.sleep(0.2 * attempt)
                        continue
                    logger.warning("驱动账号自动签到异常 account_id=%s err=%s", account_id, str(exc))
                    break
                except Exception as exc:
                    sdb.rollback()
                    logger.warning("驱动账号自动签到异常 account_id=%s err=%s", account_id, str(exc))
                    break

    logger.info("驱动账号自动探测完成 ok=%s skipped=%s failed=%s", ok, skipped, failed)


def run_openlist_media_cleanup() -> None:
    """定时清理 OpenList 指定目录下的 .mp4/.zip/.mkv/.iso/.ios。"""
    from app.services.openlist_cleanup import cleanup_openlist_media_files

    with SessionLocal() as db:
        try:
            setting = get_or_create_task_scheduler_setting(db)
            db.commit()
            if not bool(getattr(setting, "openlist_cleanup_enabled", False)):
                return
            path = str(getattr(setting, "openlist_cleanup_path", "") or "").strip()
            if not path:
                logger.info("OpenList 媒体清理跳过: 未配置路径")
                return
            result = cleanup_openlist_media_files(db, dir_path=path)
            logger.info(
                "OpenList 媒体清理完成 path=%s listed=%s matched=%s deleted=%s failed=%s",
                result.get("path"),
                result.get("listed"),
                result.get("matched"),
                result.get("deleted"),
                result.get("failed"),
            )
        except Exception as e:
            logger.exception("OpenList 媒体清理失败: %s", e)


task_scheduler_manager = TaskSchedulerManager()
