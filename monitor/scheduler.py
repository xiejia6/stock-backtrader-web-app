"""APScheduler 调度器（进程内单例）

调度器不能只在 Streamlit 页面里懒启动：Streamlit 只在有浏览器会话连上来时才
执行页面脚本，容器起来后如果没人打开网页，页面里的调度器就永远不会启动，
定时任务也就永远不会触发。所以 Docker 里由 serve.py 在拉起 Streamlit 之前
先调 start_scheduler()；本地 `streamlit run` 时则由首个页面加载兜底启动。
"""

import threading
from typing import Optional

from apscheduler.job import Job
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from utils.logs import logger

from . import runner, store

# cron 表达式按这个时区解释。A 股行情是北京时间，服务器在哪儿都按沪市来。
TIMEZONE = "Asia/Shanghai"

# 调度器里 job 的 id 前缀，用来跟 APScheduler 内部 job 区分
JOB_ID_PREFIX = "job_"

_scheduler: Optional[BackgroundScheduler] = None
_guard = threading.Lock()


def get_scheduler() -> BackgroundScheduler:
    """返回进程内唯一的调度器，首次调用时启动"""
    global _scheduler
    with _guard:
        if _scheduler is None:
            _scheduler = BackgroundScheduler(
                timezone=TIMEZONE,
                job_defaults={
                    # 容器重启错过了触发点就在 5 分钟内补跑一次；再久就跳过等下一个周期，
                    # 免得一次补跑一堆过期任务
                    "coalesce": True,
                    "misfire_grace_time": 300,
                    "max_instances": 1,
                },
            )
            _scheduler.start()
            logger.info("定时监控调度器已启动")
    return _scheduler


def start_scheduler() -> BackgroundScheduler:
    """启动调度器并同步一遍任务，进程启动时调一次"""
    scheduler = get_scheduler()
    sync_jobs()
    return scheduler


def shutdown_scheduler() -> None:
    """停止调度器，测试与优雅退出用"""
    global _scheduler
    with _guard:
        if _scheduler is not None:
            _scheduler.shutdown(wait=False)
            _scheduler = None


def sync_jobs() -> int:
    """把 SQLite 里的任务定义同步到调度器，返回实际注册的任务数

    配置页每次增删改后都要调一次，让改动立刻生效。
    以库里为准：库里有而调度器里没有的注册上，库里停用/删除的摘掉。

    Returns:
        int: 已注册的任务数
    """
    scheduler = get_scheduler()
    jobs = {job.id: job for job in store.list_jobs() if job.id is not None}
    registered = {_parse_job_id(j.id) for j in scheduler.get_jobs() if j.id and j.id.startswith(JOB_ID_PREFIX)}

    for stale in registered - jobs.keys():
        scheduler.remove_job(f"{JOB_ID_PREFIX}{stale}")

    count = 0
    for job_id, job in jobs.items():
        if not job.enabled:
            if job_id in registered:
                scheduler.remove_job(f"{JOB_ID_PREFIX}{job_id}")
            continue

        try:
            trigger = CronTrigger.from_crontab(job.cron, timezone=TIMEZONE)
        except ValueError as e:
            # 单个任务的 cron 写错不该拖垮其它任务，跳过并记日志
            logger.error(f"任务 {job.name} 的 cron 表达式无效（{job.cron}）: {e}")
            continue

        scheduler.add_job(
            runner.execute_job,
            trigger=trigger,
            args=[job_id],
            id=f"{JOB_ID_PREFIX}{job_id}",
            name=job.name,
            replace_existing=True,
        )
        count += 1

    logger.info(f"已同步定时任务，启用中 {count} 个")
    return count


def next_run_time(job_id: int) -> Optional[str]:
    """任务的下次触发时间，未注册时返回 None"""
    job: Optional[Job] = get_scheduler().get_job(f"{JOB_ID_PREFIX}{job_id}")
    if job is None or job.next_run_time is None:
        return None
    return job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")


def validate_cron(expression: str) -> Optional[str]:
    """校验 cron 表达式

    Args:
        expression (str): 5 段式 cron

    Returns:
        Optional[str]: 合法时返回 None，否则返回错误说明
    """
    try:
        CronTrigger.from_crontab(expression.strip(), timezone=TIMEZONE)
    except ValueError as e:
        return str(e)
    return None


def _parse_job_id(raw_id: str) -> int:
    return int(raw_id[len(JOB_ID_PREFIX) :])
