"""买卖点的画法：K 线图和净值曲线共用一套符号

同一笔委托会出现在两张图上 —— K 线上标在**成交价**、净值曲线上标在**那天的累计收益率**。
两处必须是同一套符号：同一笔委托在两张图上长得不一样，只会让人怀疑有一张标错了，
所以颜色/大小/朝向只在这里定义一次，调用方只决定"画在多高"。

用 markPoint 而不是再加两条 Scatter：markPoint 挂在**已有的** series 上，不占 series
位置 —— K 线图的成交量配色按 seriesIndex 认位置（见 charts/stock.py），多两条 series
就会把它挤到别的线上，而且不报错。
"""

from typing import Callable, Optional

import pandas as pd

# 沿用 K 线的红涨绿跌：买是红的、卖是绿的
BUY_COLOR = "#ec0000"
SELL_COLOR = "#00da3c"
MARKER_SIZE = 12


def trade_markers(trades: Optional[pd.DataFrame], y_of: Callable[[str], Optional[float]]) -> list:
    """买卖点 -> markPoint 的 data

    Args:
        trades (Optional[pd.DataFrame]): date / action / price 三列，来自
            utils.processing.run_equity_curve 的 EquityResult.trades。date 是
            ISO 字符串（"2024-02-05"），正是前端类目轴上的那个值
        y_of (Callable[[str], Optional[float]]): 日期 -> 纵轴上的值。两张图的纵轴
            量纲不一样（K 线是成交价，净值曲线是那天的累计收益率），一笔委托画在多高
            只能由调用方决定，所以按日期回调出去。返回 None 表示那天不在纵轴上

    Returns:
        list: markPoint 的 data。取不到 y 的委托直接丢掉 —— 顺手画在 0 上会被读成
            "这天的收益率是 0"，那是个假信号。注意判断的是 None 而不是真假：某天的
            累计收益率**正好是 0.0** 是合法的（窗口第一根 bar 就是），要留下来
    """
    if trades is None or trades.empty:
        return []

    markers = []
    for row in trades.itertuples(index=False):
        y = y_of(row.date)
        if y is None:
            continue
        markers.append(
            {
                # coord 用 [ISO 日期, 值]：日期的字符串形式正是前端类目轴上的值
                "coord": [row.date, y],
                "symbol": "triangle",
                # 买是朝上的三角、卖是倒三角
                "symbolRotate": 0 if row.action == "BUY" else 180,
                "symbolSize": MARKER_SIZE,
                "itemStyle": {"color": BUY_COLOR if row.action == "BUY" else SELL_COLOR},
            }
        )
    return markers
