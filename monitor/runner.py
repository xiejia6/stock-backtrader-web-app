"""一次定时任务的完整执行：取数 -> 判信号 -> 落库 ->（满足条件时）发邮件

任何异常都只写进 runs 表，不向调度器抛：一个任务失败不该影响其它任务的排期。
"""

import threading
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

import pandas as pd

from charts.email_chart import render_signal_chart
from utils.data import fetch_stock_df, to_backtrader_df
from utils.logs import logger

from . import notify, store
from .schemas import JobConfig, RunRecord, SignalResult
from .signals import detect_signal

# 手动"立即运行"和 cron 触发可能撞在一起，按任务串行。
# 任务数量是个位数，锁不回收也无所谓。
_locks: Dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _job_lock(job_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(job_id, threading.Lock())


def execute_job(job_id: int, trigger: str = "cron") -> Optional[RunRecord]:
    """执行一个任务

    Args:
        job_id (int): 任务 id
        trigger (str): cron / manual，只用于日志和错误信息

    Returns:
        Optional[RunRecord]: 执行记录；任务不存在时返回 None
    """
    job = store.get_job(job_id)
    if job is None:
        logger.warning(f"任务 {job_id} 不存在，跳过执行")
        return None

    with _job_lock(job_id):
        return _execute(job, trigger)


def _execute(job: JobConfig, trigger: str) -> RunRecord:
    started = datetime.now()
    record = RunRecord(job_id=job.id, job_name=job.name, started_at=started.isoformat(timespec="seconds"))
    try:
        stock_df, result = judge(job)
        record.signal = result.signal
        record.bar_date = result.bar_date
        record.price = result.price

        record.notified, note = _maybe_notify(job, stock_df, result, started)
        record.message = note
        logger.info(f"[{trigger}] {job.name} {job.symbol} {result.signal} @ {result.bar_date} - {note}")
    except Exception as e:
        record.status = "error"
        record.message = f"{type(e).__name__}: {e}"
        logger.exception(f"[{trigger}] 任务 {job.name} 执行失败: {e}")
    finally:
        record.finished_at = datetime.now().isoformat(timespec="seconds")
        store.save_run(record)
    return record


def judge(job: JobConfig) -> Tuple[pd.DataFrame, SignalResult]:
    """取行情并判定信号，不发邮件

    拆出来是为了让"只看看现在什么信号"不产生邮件副作用。

    Args:
        job (JobConfig): 任务配置

    Returns:
        Tuple[pd.DataFrame, SignalResult]: 规范化后的行情 + 判定结果
    """
    end = datetime.now().date()
    start = end - timedelta(days=job.lookback_days)
    ak_params = job.to_akshare(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))

    raw_df = fetch_stock_df(ak_params)
    if raw_df.empty:
        raise RuntimeError(f"{job.symbol} 未取到行情数据，检查代码是否正确或是否已退市")

    stock_df = to_backtrader_df(raw_df)
    return stock_df, detect_signal(stock_df, job.strategy, job.params)


def _maybe_notify(
    job: JobConfig,
    stock_df: pd.DataFrame,
    result: SignalResult,
    triggered_at: datetime,
) -> Tuple[bool, str]:
    """按任务配置决定要不要发信，要发就顺手登记信号台账

    Returns:
        Tuple[bool, str]: 是否已发送 + 说明
    """
    if job.notify_mode == "signal" and result.signal == "NONE":
        return False, "无买卖信号，未发送邮件"

    if result.signal != "NONE" and store.signal_sent(job.id, result.signal, result.bar_date):
        return False, f"{result.bar_date} 的 {result.signal} 信号已通知过，跳过"

    smtp = store.load_smtp()
    if not smtp.server_ready:
        return False, "SMTP 未配置完整（服务器 / 发件人），未发送邮件"

    recipients = notify.resolve_recipients(job, smtp)
    if not recipients:
        return False, "任务和全局配置都没有收件地址，未发送邮件"

    image = render_signal_chart(stock_df, result, title=notify.build_chart_title(job, result))
    subject = notify.build_subject(job, result)
    html_body = notify.render_signal_html(job, result, triggered_at)

    try:
        notify.send_mail(smtp, subject=subject, html_body=html_body, image=image, recipients=recipients)
    except Exception as e:
        # 已经画好图、拼好信了，发送失败只记账，别把整次执行标成 error
        logger.exception(f"任务 {job.name} 邮件发送失败: {e}")
        return False, f"邮件发送失败: {e}"

    if result.signal != "NONE":
        store.mark_signal_sent(job.id, result.signal, result.bar_date, result.price)
    return True, f"已发送邮件至 {', '.join(recipients)}"
