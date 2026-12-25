"""一次定时任务的完整执行：取数 -> 判信号 -> 落库 ->（满足条件时）发邮件

任何异常都只写进 runs 表，不向调度器抛：一个任务失败不该影响其它任务的排期。
"""

import threading
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

import pandas as pd

from charts.email_chart import render_signal_chart
from utils.data import fetch_market_data, to_backtrader_df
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
    # 失败发生在哪个环节要写进预警邮件：取数挂了和通知挂了，处理方式完全不同
    stage = notify.STAGE_FETCH
    try:
        stock_df, result = judge(job)
        record.signal = result.signal
        record.bar_date = result.bar_date
        record.price = result.price

        stage = notify.STAGE_NOTIFY
        record.notified, note = _maybe_notify(job, stock_df, result, started)
        record.message = note
        logger.info(f"[{trigger}] {job.name} {job.symbol} {result.signal} @ {result.bar_date} - {note}")
    except Exception as e:
        record.status = "error"
        record.message = f"{type(e).__name__}: {e}"
        logger.exception(f"[{trigger}] 任务 {job.name} 执行失败: {e}")
        # 预警必须在 save_run 之前发：_alert_failure 靠"上一条执行记录"判断是不是
        # 同一个错误，这会儿本条还没落库，读到的正好是上一次。
        if alert_note := _alert_failure(job, e, stage, trigger, datetime.now()):
            record.message = f"{record.message}｜{alert_note}"
    finally:
        record.finished_at = datetime.now().isoformat(timespec="seconds")
        store.save_run(record)
    return record


def _alert_failure(
    job: JobConfig,
    error: BaseException,
    stage: str,
    trigger: str,
    failed_at: datetime,
) -> str:
    """任务失败时给「邮件设置」里的默认收件人发一封预警，返回一句说明（没发则返回空串）

    收件人用 SmtpConfig.recipients（全局默认收件地址）而不是 job.recipients：
    任务自己那份配置正是可能坏掉的东西，预警不能再依赖它。

    连续同一种异常只发第一封 —— 接口整段时间不通时每个 cron tick 都会失败，一封封发出去
    只会把收件箱刷满。判据是上一条执行记录的异常类型：类型变了、或者中间成功过一次，
    都会重新发。

    本函数不抛异常：它跑在 _execute 的 except 分支里，抛出去就冲破了本模块
    "任何异常都只写进 runs 表，不向调度器抛" 的约定。
    """
    kind = type(error).__name__
    try:
        smtp = store.load_smtp()
        if not smtp.server_ready:
            return "SMTP 未配置完整，未发预警"
        if not smtp.recipients:
            return "没有默认收件地址，未发预警"

        previous = store.last_run(job.id)
        if previous is not None and previous.status == "error" and error_kind(previous.message) == kind:
            return f"上次失败也是 {kind}，未重复发预警"

        notify.send_mail(
            smtp,
            subject=notify.build_alert_subject(job, error),
            html_body=notify.render_alert_html(job, error, stage, trigger, failed_at),
            recipients=smtp.recipients,
        )
    except Exception as e:
        logger.exception(f"任务 {job.name} 发预警失败: {e}")
        return f"预警未发出：{type(e).__name__}: {e}"
    return f"已发预警至 {', '.join(smtp.recipients)}"


def error_kind(message: str) -> str:
    """ "ConnectionError: ('Connection aborted.', ...)" -> "ConnectionError"

    异常类型从 message 里反解，而不是单开一列存进 runs 表：这张表的 message 一直是
    f"{type(e).__name__}: {e}" 这个格式，历史记录也符合，为它加一次 ALTER TABLE 不划算。
    """
    return message.split(":", 1)[0].strip()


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

    market = fetch_market_data(ak_params)
    if market.df.empty:
        raise RuntimeError(f"{job.symbol} 未取到行情数据，检查代码是否正确或是否已退市")

    stock_df = to_backtrader_df(market.df)
    return stock_df, detect_signal(stock_df, job.strategy, job.params, job.strategy_version)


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
        # 通知失败就忽略：行情取到了、信号也判出来了，这次执行本身是成功的，不该因为
        # 信发不出去就标成 error，也不发失败预警 —— 预警走的是同一个 SMTP 配置，
        # 服务端挂了大概率一起挂，只会多一封同样发不出去的信，把收件箱和日志都搅浑。
        # 代价记一下：任务自己的收件地址填错时，预警本来是发得出去的，这里也一并忽略了；
        # 但原因会写进这条执行记录的「说明」，执行历史里查得到，不值得为它改语义。
        logger.exception(f"任务 {job.name} 邮件发送失败: {e}")
        return False, f"邮件发送失败: {e}"

    if result.signal != "NONE":
        store.mark_signal_sent(job.id, result.signal, result.bar_date, result.price)
    return True, f"已发送邮件至 {', '.join(recipients)}"
