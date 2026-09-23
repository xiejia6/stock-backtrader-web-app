"""邮件通知

正文是 HTML，内嵌一张 cid 引用的 PNG（见 charts.email_chart）。
样式全部写成行内 style：邮件客户端会剥掉 <style> 和 class。
"""

import html
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import List, Optional, Tuple

from utils.data import FETCH_ATTEMPTS, RETRYABLE_ERRORS, retry_delay

from .schemas import JobConfig, SignalResult, SmtpConfig

SIGNAL_LABELS = {"BUY": "买入信号", "SELL": "卖出信号", "NONE": "无操作"}
SIGNAL_COLORS = {"BUY": "#d62728", "SELL": "#2ca02c", "NONE": "#666666"}
# 预警邮件的标题色。和"买入"那个红是同一个色值，但含义无关 —— 这里只是"出事了"。
ALERT_COLOR = "#d62728"

# 任务可能失败的环节。预警邮件和 runs 表的 message 都用这套说法，所以定义在这里，
# runner 直接引用，免得同一句中文在两处各写一遍、日后改一处漏一处。
STAGE_FETCH = "取数并判定信号"
STAGE_NOTIFY = "发送通知"

# 取数失败后的退避节奏，形如 "1 / 2 / 4"。从 utils/data.py 的常量算出来而不是写死，
# 免得那边调了退避、邮件里还说着旧数字。
RETRY_SCHEDULE = " / ".join(f"{retry_delay(n) / 60:g}" for n in range(1, FETCH_ATTEMPTS))

IMAGE_CID = "signal-chart.png"

# 连 SMTP 服务器的超时时间，别让一次卡住的发送拖死整个调度线程
SMTP_TIMEOUT = 30


def resolve_password(smtp: SmtpConfig) -> str:
    """取 SMTP 密码，环境变量 SMTP_PASSWORD 优先

    容器部署时用 env 注入，密码就不必落到 SQLite 里。
    """
    return os.environ.get("SMTP_PASSWORD") or smtp.password


def resolve_recipients(job: JobConfig, smtp: SmtpConfig) -> List[str]:
    """这次该发给谁：任务自己的收件人优先，任务没配才用全局默认

    收件人跟着任务走 —— 不同股票的通知可能要给不同的人，而发件账号是全局的。
    """
    return job.recipients or smtp.recipients


def send_mail(
    smtp: SmtpConfig,
    subject: str,
    html_body: str,
    image: Optional[bytes] = None,
    recipients: Optional[List[str]] = None,
) -> None:
    """发送一封 HTML 邮件

    Args:
        smtp (SmtpConfig): SMTP 配置
        subject (str): 邮件主题
        html_body (str): 邮件正文，图片用 <img src="cid:{IMAGE_CID}"> 引用
        image (Optional[bytes]): 内嵌 PNG，None 表示不带图
        recipients (Optional[List[str]]): 收件地址，None 表示用全局默认

    Raises:
        smtplib.SMTPException: 发送失败
        OSError: 连不上服务器
    """
    to_addrs = smtp.recipients if recipients is None else recipients
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Stock Monitor", smtp.from_addr))
    msg["To"] = ", ".join(to_addrs)
    msg["Date"] = formatdate(localtime=True)
    # 纯文本兜底，客户端不渲染 HTML 时至少能看到一句话
    msg.set_content("本邮件为 HTML 格式，请用支持 HTML 的邮件客户端查看。")
    msg.add_alternative(html_body, subtype="html")

    if image is not None:
        # add_alternative 之后正文是 multipart/alternative 的最后一个 part
        html_part = msg.get_payload()[-1]
        html_part.add_related(image, maintype="image", subtype="png", cid=f"<{IMAGE_CID}>", filename=IMAGE_CID)

    server: smtplib.SMTP
    if smtp.use_ssl:
        server = smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=SMTP_TIMEOUT)
    else:
        server = smtplib.SMTP(smtp.host, smtp.port, timeout=SMTP_TIMEOUT)

    try:
        if not smtp.use_ssl:
            server.starttls()
        if smtp.username:
            server.login(smtp.username, resolve_password(smtp))
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            server.close()


def build_subject(job: JobConfig, result: SignalResult) -> str:
    """邮件主题，形如 [股票监控] 600070 Ma 买入信号 2026-09-22"""
    label = SIGNAL_LABELS.get(result.signal, result.signal)
    return f"[股票监控] {job.symbol} {job.strategy} {label} {result.bar_date or ''}".strip()


def build_chart_title(job: JobConfig, result: SignalResult) -> str:
    """图表标题。必须全英文：图是 matplotlib 画的，环境里没有中文字体。"""
    params = ", ".join(f"{k}={v}" for k, v in job.params.items())
    suffix = f"({params})" if params else ""
    return f"{job.symbol}  {job.strategy}{suffix}  {result.signal} @ {result.bar_date or '-'}"


def render_signal_html(job: JobConfig, result: SignalResult, triggered_at: datetime, note: str = "") -> str:
    """拼邮件正文 HTML

    Args:
        job (JobConfig): 任务配置
        result (SignalResult): 信号判定结果
        triggered_at (datetime): 本次判定时间
        note (str): 附加说明，例如未配置 SMTP 的原因

    Returns:
        str: HTML 正文
    """
    label = SIGNAL_LABELS.get(result.signal, result.signal)
    color = SIGNAL_COLORS.get(result.signal, "#666666")

    # 每行的 value 都是"已定稿的 HTML"：来自任务配置的字符串在这里转义，
    # 数值和信号标签是代码生成的，可以放心拼标签
    params_text = ", ".join(f"{k}={v}" for k, v in job.params.items())
    rows = [
        ("股票代码", html.escape(job.symbol)),
        ("策略", html.escape(f"{job.strategy} {params_text}".strip())),
        ("信号", f'<b style="color:{color}">{html.escape(label)}</b>'),
        ("信号价", _fmt_price(result.price)),
        ("最新收盘", f"{result.close} （{_fmt_pct(result.change_pct)}）"),
        ("数据截止", html.escape(result.bar_date or "-")),
        ("当前持仓", f"{result.position} 股" if result.position else "空仓"),
    ]
    for key, value in result.context.items():
        rows.append((f"指标 {key}", str(value)))
    if note:
        rows.append(("说明", html.escape(note)))

    table_rows = _render_table(rows)

    return f"""<html><body style="font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#222;">
  <h2 style="margin:0 0 4px;color:{color};">{html.escape(job.symbol)} {html.escape(label)}</h2>
  <p style="margin:0 0 16px;color:#888;font-size:13px;">
    任务 {html.escape(job.name)} · 判定时间 {triggered_at:%Y-%m-%d %H:%M:%S} · cron <code>{html.escape(job.cron)}</code>
  </p>
  <table style="border-collapse:collapse;font-size:14px;min-width:360px;">{table_rows}</table>
  <p style="margin:18px 0 6px;color:#888;font-size:13px;">最近 120 根 bar 走势与历史买卖点：</p>
  <img src="cid:{IMAGE_CID}" alt="signal chart" style="max-width:100%;border:1px solid #eee;border-radius:4px;"/>
  <p style="margin:18px 0 0;color:#aaa;font-size:12px;">
    信号价是触发信号那根 bar 的收盘价；backtrader 的市价单在下一根 bar 开盘成交，
    实际成交价会落在次日开盘附近。本邮件由回测逻辑自动生成，不构成投资建议。
  </p>
</body></html>"""


def build_alert_subject(job: JobConfig, error: BaseException) -> str:
    """预警邮件主题，形如 [股票监控] 任务失败 600519 Ma ConnectionError

    带上异常类型：收件箱列表里就能看出是"接口连不上"还是"代码出了问题"。
    """
    return f"[股票监控] 任务失败 {job.symbol} {job.strategy} {type(error).__name__}"


def retry_note(error: BaseException, stage: str) -> str:
    """这次失败之前到底重试没重试

    只有取数那一层有重试（utils/data.py::fetch_market_data），而且只重试连接类和解析类
    异常。所以"重试过但仍然失败"= 失败在取数阶段 + 异常属于可重试类型；其余都是没
    重试过的意外异常。邮件里必须分清楚，否则看到失败会以为程序压根没做重试。
    """
    if stage != STAGE_FETCH or not isinstance(error, RETRYABLE_ERRORS):
        return "不属于可重试类型（连接/解析类），未做重试，重试也不会好转"
    return f"连接/解析类错误，取数已尝试 {FETCH_ATTEMPTS} 次（退避 {RETRY_SCHEDULE} 分钟）后仍失败"


def render_alert_html(
    job: JobConfig,
    error: BaseException,
    stage: str,
    trigger: str,
    failed_at: datetime,
) -> str:
    """拼失败预警邮件的正文

    和信号邮件不同：**不带图、不带策略信息**。预警要的是尽快送到并说清哪儿坏了，
    画一张 matplotlib 图要几百毫秒，而出问题时策略参数是什么并不重要。

    Args:
        job (JobConfig): 任务配置
        error (BaseException): 导致失败的异常
        stage (str): 失败发生在哪个环节，见 STAGE_FETCH / STAGE_NOTIFY
        trigger (str): cron / manual
        failed_at (datetime): 失败时间

    Returns:
        str: HTML 正文
    """
    rows = [
        ("任务", html.escape(job.name)),
        ("股票代码", html.escape(job.symbol)),
        ("失败阶段", html.escape(stage)),
        ("异常", html.escape(f"{type(error).__name__}: {error}")),
        ("重试情况", html.escape(retry_note(error, stage))),
        ("触发方式", html.escape("定时" if trigger == "cron" else trigger)),
        ("cron", f"<code>{html.escape(job.cron)}</code>"),
    ]

    return f"""<html><body style="font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#222;">
  <h2 style="margin:0 0 4px;color:{ALERT_COLOR};">任务执行失败 · {html.escape(job.symbol)}</h2>
  <p style="margin:0 0 16px;color:#888;font-size:13px;">
    任务 {html.escape(job.name)} · 失败时间 {failed_at:%Y-%m-%d %H:%M:%S}
  </p>
  <table style="border-collapse:collapse;font-size:14px;min-width:360px;">{_render_table(rows)}</table>
  <p style="margin:18px 0 0;color:#aaa;font-size:12px;">
    这条预警只发给「邮件设置」里的默认收件地址，不受任务自己的收件人影响 ——
    出问题的很可能正是任务那份配置。连续出现同一种异常只发第一封，
    任务恢复正常后再失败会重新提醒。
  </p>
</body></html>"""


def _render_table(rows: List[Tuple[str, str]]) -> str:
    """把 (标签, 已转义的 HTML 值) 列表渲染成表格行

    样式全部写成行内 style：邮件客户端会剥掉 <style> 和 class。
    调用方负责把值转义好 —— 标签是从代码里写死的，值才可能是外部输入。
    """
    return "".join(
        f'<tr><td style="padding:6px 12px;border-bottom:1px solid #eee;color:#666;">{html.escape(k)}</td>'
        f'<td style="padding:6px 12px;border-bottom:1px solid #eee;">{v}</td></tr>'
        for k, v in rows
    )


def _fmt_price(price: Optional[float]) -> str:
    return f"{price:.3f}" if price is not None else "-"


def _fmt_pct(pct: Optional[float]) -> str:
    if pct is None:
        return "-"
    return f"{pct:+.2f}%"
