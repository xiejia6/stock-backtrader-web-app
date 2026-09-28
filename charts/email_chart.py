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
    """画最近若干根 bar 的收盘价、叠加线，并标出买卖点

    叠加线有两种（见 monitor/schemas.Overlay）：按周期现算的日线均线，以及策略自己
    算出来、按日期交上来的序列（周布林带就是这一类，见 strategy/base.overlay_series）。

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

    fig = Figure(figsize=figsize, dpi=dpi)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    _plot_signal(ax, stock_df, view, result, title)

    fig.tight_layout()

    buf = BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()


def _plot_signal(ax, stock_df: pd.DataFrame, view: pd.DataFrame, result: SignalResult, title: str) -> None:
    """把收盘价、叠加线和买卖点画到 ax 上

    抽成独立函数是为了让测试能直接查线条数据 —— 渲染成 PNG 之后就只剩像素了。
    render_signal_chart 的行为不变。

    Args:
        ax: matplotlib 的 Axes
        stock_df (pd.DataFrame): 完整行情。均线要按完整历史算完再截到窗口
        view (pd.DataFrame): 窗口内的那一段（stock_df.tail(bars)）
        result (SignalResult): detect_signal 的结果
        title (str): 图标题，英文
    """
    x = list(range(len(view)))
    ax.plot(x, view["close"].to_numpy(), color=COLOR_CLOSE, linewidth=1.4, label="Close")

    # 日期 -> 窗口内下标。买卖点和策略自算的序列都按日期取，共用这一份映射
    positions = {ts.date().isoformat(): i for i, ts in enumerate(view.index)}

    for i, overlay in enumerate(result.overlays):
        color = OVERLAY_COLORS[i % len(OVERLAY_COLORS)]
        if overlay.values is not None:
            # 策略自己算出来的序列（周布林带）：按日期取值，窗口里没有值的日期留
            # NaN，matplotlib 会把那一段断开 —— 带子还没攒够样本、或那天在回测
            # 窗口之外时就是这样
            series = np.array([overlay.values.get(ts.date().isoformat(), np.nan) for ts in view.index])
            if np.isnan(series).all():
                # 整段都没值（比如监控窗口比攒够带子所需的时间还短）：画一条空线只会
                # 在图例里留个名字，不如不画
                continue
            ax.plot(x, series, linewidth=1.1, color=color, label=overlay.label)
            continue

        # 均线按完整历史算完再截尾，否则窗口最前面几根会缺值
        ma = stock_df["close"].rolling(overlay.period).mean().reindex(view.index)
        ax.plot(x, ma.to_numpy(), linewidth=1.1, color=color, label=overlay.label)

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
