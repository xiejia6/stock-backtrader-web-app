"""邮件正文里的静态行情图

pyecharts 是浏览器端渲染的，邮件客户端不执行 JS，所以邮件另画一张静态 PNG。

不走 pyplot，直接用 Figure + FigureCanvasAgg：定时任务跑在 APScheduler 的工作
线程里，pyplot 的全局状态不是线程安全的。

图上文字一律英文：Docker 基础镜像和多数 Linux 环境没有中文字体，中文会渲染成
方块。中文说明放在邮件正文（HTML）里。
"""

from io import BytesIO
from typing import Tuple

import numpy as np
import pandas as pd
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from monitor.schemas import SignalResult

# A 股习惯：红涨绿跌
COLOR_BUY = "#d62728"
COLOR_SELL = "#2ca02c"
COLOR_CLOSE = "#1f77b4"
OVERLAY_COLORS = ("#ff7f0e", "#9467bd", "#8c564b", "#17becf")


def render_signal_chart(
    stock_df: pd.DataFrame,
    result: SignalResult,
    title: str,
    bars: int = 120,
    figsize: Tuple[float, float] = (9.0, 4.2),
    dpi: int = 110,
) -> bytes:
    """画最近若干根 bar 的收盘价、叠加均线，并标出买卖点

    Args:
        stock_df (pd.DataFrame): 已规范化的行情（英文列名 + DatetimeIndex）
        result (SignalResult): detect_signal 的结果
        title (str): 图标题，英文
        bars (int): 只画最近多少根 bar
        figsize (Tuple[float, float]): 图尺寸（英寸）
        dpi (int): 分辨率

    Returns:
        bytes: PNG 字节流
    """
    view = stock_df.tail(bars)
    x = list(range(len(view)))

    fig = Figure(figsize=figsize, dpi=dpi)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    ax.plot(x, view["close"].to_numpy(), color=COLOR_CLOSE, linewidth=1.4, label="Close")

    # 均线按完整历史算完再截尾，否则窗口最前面几根会缺值
    for i, overlay in enumerate(result.overlays):
        ma = stock_df["close"].rolling(overlay.period).mean().tail(bars)
        ax.plot(
            x,
            ma.to_numpy(),
            linewidth=1.1,
            color=OVERLAY_COLORS[i % len(OVERLAY_COLORS)],
            label=overlay.label,
        )

    # 买卖点：委托日期 -> 窗口内下标，落在窗口外的直接跳过
    positions = {ts.date().isoformat(): i for i, ts in enumerate(view.index)}
    for trade in result.trades:
        idx = positions.get(trade.date)
        if idx is None:
            continue
        is_buy = trade.action == "BUY"
        ax.scatter(
            [idx],
            [trade.price],
            marker="^" if is_buy else "v",
            s=70,
            color=COLOR_BUY if is_buy else COLOR_SELL,
            edgecolors="white",
            linewidths=0.8,
            zorder=5,
        )
        ax.annotate(
            trade.action,
            (idx, trade.price),
            textcoords="offset points",
            xytext=(0, 11 if is_buy else -17),
            ha="center",
            fontsize=8,
            color=COLOR_BUY if is_buy else COLOR_SELL,
        )

    # x 轴只留 6 个刻度，多了会糊成一片
    step = max(1, len(view) // 6)
    ticks = list(range(0, len(view), step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.index[i].strftime("%Y-%m-%d") for i in ticks], fontsize=8)

    ax.set_title(title, fontsize=11)
    ax.grid(alpha=0.25, linewidth=0.6)
    ax.legend(loc="upper left", fontsize=8, framealpha=0.85)
    ax.margins(x=0.01)
    fig.tight_layout()

    buf = BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()


def render_test_chart(text: str = "SMTP test") -> bytes:
    """发测试邮件用的小图

    存在的意义是让"内嵌图片"这条链路（cid 引用 + multipart/related）
    能在没有真实信号的时候也被验证一遍 —— 这是邮件里最容易出问题的部分。
    """
    fig = Figure(figsize=(6.0, 2.4), dpi=100)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    x = np.linspace(0, 4 * np.pi, 200)
    ax.plot(x, np.sin(x), color=COLOR_CLOSE, linewidth=1.4)
    ax.set_title(text, fontsize=11)
    ax.set_xticks([])
    ax.grid(alpha=0.25, linewidth=0.6)
    fig.tight_layout()

    buf = BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()
