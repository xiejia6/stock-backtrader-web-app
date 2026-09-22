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
from typing import List, Optional

from .schemas import JobConfig, SignalResult, SmtpConfig

SIGNAL_LABELS = {"BUY": "买入信号", "SELL": "卖出信号", "NONE": "无操作"}
SIGNAL_COLORS = {"BUY": "#d62728", "SELL": "#2ca02c", "NONE": "#666666"}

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

    table_rows = "".join(
        f'<tr><td style="padding:6px 12px;border-bottom:1px solid #eee;color:#666;">{html.escape(k)}</td>'
        f'<td style="padding:6px 12px;border-bottom:1px solid #eee;">{v}</td></tr>'
        for k, v in rows
    )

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


def _fmt_price(price: Optional[float]) -> str:
    return f"{price:.3f}" if price is not None else "-"


def _fmt_pct(pct: Optional[float]) -> str:
    if pct is None:
        return "-"
    return f"{pct:+.2f}%"
