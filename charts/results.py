"""回测结果图：净值曲线

这里原来画的是「参数对比图」—— x 轴是参数组合、y 轴是收益率/回撤/夏普三条线。换成
净值曲线（x 轴是回测时间）是因为参数组合之间的横向比较看表格就够了，而"这个收益率是
怎么走出来的"表格给不了：同样是 +20%，一路平稳和中间腰斩过一半是两回事。

累计收益率，不是表格里那个**年化**收益率（年化由 backtrader 的 Returns 分析器给出，
两者数值不等，见 utils/labels.py）。
"""

from typing import Optional

import pandas as pd
from pyecharts import options as opts
from pyecharts.charts import Line

from utils.labels import METRIC_PRECISION, display_name

from .markers import trade_markers


def draw_equity_curve(curve: pd.DataFrame, trades: Optional[pd.DataFrame] = None) -> Line:
    """净值曲线：x 轴是回测时间，y 轴是累计收益率(%)，三角是买卖点

    Args:
        curve (pd.DataFrame): run_equity_curve(...).curve（DatetimeIndex + value /
            cum_return 两列）
        trades (Optional[pd.DataFrame]): date / action / price 三列，来源同上。
            三角标在**那天的累计收益率**上，不是成交价：这条曲线的纵轴是收益率，把
            价格画上去得再叠一根坐标轴，而且"这笔买在曲线的哪个位置、后面是赚是亏"
            正是要看的东西。符号和 K 线图共用一套（charts/markers.py）

    Returns:
        Line: pyecharts 折线图
    """
    x_data = [d.strftime("%Y-%m-%d") for d in curve.index]
    # 原始值是 float64，不截断的话 tooltip 会显示成 -17.470363289467
    values = [round(v, METRIC_PRECISION) for v in curve["cum_return"].tolist()]
    y_name = display_name("cum_return")
    # 委托日期 -> 那天的累计收益率。用**四舍五入后**那份去取：折线画的就是这些点，
    # 三角才不会浮在线外一格
    cum_of = dict(zip(x_data, values))

    return (
        Line()
        .add_xaxis(x_data)
        .add_yaxis(
            y_name,
            values,
            is_symbol_show=False,
            label_opts=opts.LabelOpts(is_show=False),
            markpoint_opts=opts.MarkPointOpts(
                data=trade_markers(trades, cum_of.get),
                # 默认标签会糊在图上；买卖点靠三角的方向和颜色区分就够了
                label_opts=opts.LabelOpts(is_show=False),
            ),
            markline_opts=opts.MarkLineOpts(
                # 0% 那条分界线：曲线在上面就是赚的、下面就是亏的
                data=[opts.MarkLineItem(y=0, name="盈亏分界")],
                linestyle_opts=opts.LineStyleOpts(type_="dashed", width=1),
                label_opts=opts.LabelOpts(is_show=False),
            ),
        )
        .set_global_opts(
            tooltip_opts=opts.TooltipOpts(trigger="axis"),
            # 只有一条线，图例占地方
            legend_opts=opts.LegendOpts(is_show=False),
            xaxis_opts=opts.AxisOpts(type_="category", axislabel_opts=opts.LabelOpts(font_size=10)),
            yaxis_opts=opts.AxisOpts(
                name=y_name,
                is_scale=True,
                axislabel_opts=opts.LabelOpts(formatter="{value}%"),
                splitline_opts=opts.SplitLineOpts(is_show=True, linestyle_opts=opts.LineStyleOpts(opacity=0.3)),
            ),
            # 三年日线有 700 多个点，不给缩放就是糊成一片
            datazoom_opts=[
                opts.DataZoomOpts(type_="inside", range_start=0, range_end=100),
                opts.DataZoomOpts(type_="slider", pos_top="92%", range_start=0, range_end=100),
            ],
        )
    )
