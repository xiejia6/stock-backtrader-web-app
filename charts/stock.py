from typing import Dict, Optional, Sequence

import pandas as pd
import pyecharts.options as opts
from pyecharts.charts import Bar, Grid, Kline, Line

from utils.labels import display_name

# 策略自算序列（周布林带）的颜色：和 MA5/10/20/30 的默认色系错开
BAND_COLORS = ("#ff7f0e", "#9467bd")


def split_data(df: pd.DataFrame) -> tuple[list, list[list[float]], pd.Series, list[list]]:
    x_data = df["日期"].values.tolist()
    y_data = df[["开盘", "收盘", "最低", "最高"]].values.tolist()
    df_close = df["收盘"]

    # 不要再往调用方的 df 上写列：它是 st.cache_data 缓存住的那一份 market.df，
    # 塞进去的 index/rise 会跟着 to_backtrader_df 流进回测、改变 run_backtrader 的
    # 缓存键（K 线画在回测之前还是之后，会让缓存键不一样，白算一轮）
    rise = (df["开盘"] > df["收盘"]).map({True: 1, False: -1})
    y_vol = list(zip(df.index, df["成交量"], rise))
    return x_data, y_data, df_close, y_vol


def calculate_ma(day_count: int, df: pd.DataFrame) -> list[float]:
    df_ma = df.rolling(day_count).mean().round(2).fillna("-")
    return df_ma.values.tolist()


def _date_key(value) -> str:
    """x 轴上的日期 -> "YYYY-MM-DD"

    utils/data.py 把「日期」列转成了 datetime.date，pyecharts 的编码器再把它
    isoformat 成前端类目轴上的字符串；策略侧 overlay_series() 的键也是
    date.isoformat() —— 两边必须是同一个形状才对得上。
    """
    if isinstance(value, str):
        return value[:10]
    return pd.Timestamp(value).strftime("%Y-%m-%d")


def _align(keys: Sequence[str], values: Dict[str, float]) -> list:
    """把 {日期: 值} 对齐到 x 轴，取不到的日期填 None

    None 序列化成 JSON 的 null，ECharts 认为"这段没数据"、折线自动断开：带子还没
    攒够样本、或那一天在回测区间之外时就是这样。不用 NaN —— pyecharts 会把它写成
    裸 NaN，语义上 null 才是"无数据"。
    """
    return [values.get(key) for key in keys]


def _mark_points(trades: Optional[pd.DataFrame]) -> list:
    """买卖点 -> K 线上的 markPoint 数据

    用 markPoint 而不是再加两条 Scatter：markPoint 挂在"日K"这条 series 上，**不占
    series 位置**，成交量的 visualMap 就只需要跟着叠加线数一遍。

    coord 用 [ISO 日期, 价格]：日期的字符串形式正是前端类目轴上的值（见 _date_key）。
    """
    if trades is None or trades.empty:
        return []
    return [
        {
            "coord": [row.date, row.price],
            "symbol": "triangle",
            # 买是朝上的三角、卖是倒三角，颜色沿用 K 线的红涨绿跌
            "symbolRotate": 0 if row.action == "BUY" else 180,
            "symbolSize": 12,
            "itemStyle": {"color": "#ec0000" if row.action == "BUY" else "#00da3c"},
        }
        for row in trades.itertuples(index=False)
    ]


def draw_pro_kline(
    df: pd.DataFrame,
    overlays: Optional[Dict[str, Dict[str, float]]] = None,
    trades: Optional[pd.DataFrame] = None,
) -> Grid:
    """画 K 线 + 成交量，叠加均线与策略自算的线，并标出买卖点

    Args:
        df (pd.DataFrame): 中文列名的行情（见 utils/data.py 的 BT_COLUMNS）
        overlays (Optional[Dict[str, Dict[str, float]]]): 策略自算的叠加线
            {图例名: {ISO 日期: 值}}，来自 utils.processing.run_equity_curve。
            日期只覆盖**回测区间**，区间之外画成断线
        trades (Optional[pd.DataFrame]): date / action / price 三列，来源同上

    Returns:
        Grid: pyecharts 组合图
    """
    x_data, y_data, df_close, y_vol = split_data(df)

    # 策略自算的线按日期对齐到类目轴，取不到的日期是 None（ECharts 画成断线）
    keys = [_date_key(d) for d in x_data]
    overlays = overlays or {}

    line = (
        Line()
        .add_xaxis(xaxis_data=x_data)
        .add_yaxis(
            series_name="MA5",
            y_axis=calculate_ma(5, df_close),
            is_smooth=True,
            is_hover_animation=False,
            linestyle_opts=opts.LineStyleOpts(width=3, opacity=0.5),
            label_opts=opts.LabelOpts(is_show=False),
        )
        .add_yaxis(
            series_name="MA10",
            y_axis=calculate_ma(10, df_close),
            is_smooth=True,
            is_hover_animation=False,
            linestyle_opts=opts.LineStyleOpts(width=3, opacity=0.5),
            label_opts=opts.LabelOpts(is_show=False),
        )
        .add_yaxis(
            series_name="MA20",
            y_axis=calculate_ma(20, df_close),
            is_smooth=True,
            is_hover_animation=False,
            linestyle_opts=opts.LineStyleOpts(width=3, opacity=0.5),
            label_opts=opts.LabelOpts(is_show=False),
        )
        .add_yaxis(
            series_name="MA30",
            y_axis=calculate_ma(30, df_close),
            is_smooth=True,
            is_hover_animation=False,
            linestyle_opts=opts.LineStyleOpts(width=3, opacity=0.5),
            label_opts=opts.LabelOpts(is_show=False),
        )
        .set_global_opts(xaxis_opts=opts.AxisOpts(type_="category"))
    )

    for i, (label, values) in enumerate(overlays.items()):
        line.add_yaxis(
            # 这张图是浏览器渲染的，有中文字体，可以用中文图例名；邮件图那条路
            # 不行（见 charts/email_chart.py 的模块说明）
            series_name=display_name(label),
            y_axis=_align(keys, values),
            is_smooth=True,
            is_hover_animation=False,
            is_symbol_show=False,
            # 颜色得走 linestyle_opts：pyecharts 的 Line 有个已知的 color 参数
            # 顺序问题（pyecharts/charts/chart.py 的 add_yaxis）
            linestyle_opts=opts.LineStyleOpts(width=1.5, type_="dashed", color=BAND_COLORS[i % len(BAND_COLORS)]),
            label_opts=opts.LabelOpts(is_show=False),
        )

    # 成交量那条 Bar 是 Grid 最后加进去的，它的 series 下标 = 1(日K) + K 线上叠的
    # 所有线。seriesIndex 认的是位置不是名字 —— 往 K 线那张图上再加线时这个下标
    # 必须跟着数，写死就会指到新加的线上（成交量失去涨跌配色，而且不报错）。
    volume_series_index = 1 + len(line.options["series"])

    kline = (
        Kline()
        .add_xaxis(xaxis_data=x_data)
        .add_yaxis(
            series_name="日K",
            y_axis=y_data,
            itemstyle_opts=opts.ItemStyleOpts(color="#ec0000", color0="#00da3c"),
            markpoint_opts=opts.MarkPointOpts(
                data=_mark_points(trades),
                # 默认标签会糊在图上；买卖点靠三角的方向和颜色区分就够了
                label_opts=opts.LabelOpts(is_show=False),
            ),
        )
        .set_global_opts(
            legend_opts=opts.LegendOpts(is_show=False, pos_bottom=10, pos_left="center"),
            datazoom_opts=[
                opts.DataZoomOpts(
                    is_show=False,
                    type_="inside",
                    xaxis_index=[0, 1],
                    range_start=80,
                    range_end=100,
                ),
                opts.DataZoomOpts(
                    is_show=True,
                    xaxis_index=[0, 1],
                    type_="slider",
                    pos_top="85%",
                    range_start=80,
                    range_end=100,
                ),
            ],
            yaxis_opts=opts.AxisOpts(
                is_scale=True,
                splitarea_opts=opts.SplitAreaOpts(is_show=True, areastyle_opts=opts.AreaStyleOpts(opacity=1)),
            ),
            tooltip_opts=opts.TooltipOpts(
                trigger="axis",
                axis_pointer_type="cross",
                background_color="rgba(245, 245, 245, 0.8)",
                border_width=1,
                border_color="#ccc",
                textstyle_opts=opts.TextStyleOpts(color="#000"),
            ),
            visualmap_opts=opts.VisualMapOpts(
                is_show=False,
                dimension=2,
                series_index=volume_series_index,
                is_piecewise=True,
                pieces=[
                    {"value": 1, "color": "#00da3c"},
                    {"value": -1, "color": "#ec0000"},
                ],
            ),
            axispointer_opts=opts.AxisPointerOpts(
                is_show=True,
                link=[{"xAxisIndex": "all"}],
                label=opts.LabelOpts(background_color="#777"),
            ),
            brush_opts=opts.BrushOpts(
                x_axis_index="all",
                brush_link="all",
                out_of_brush={"colorAlpha": 0.1},
                brush_type="lineX",
            ),
        )
    )

    bar = (
        Bar()
        .add_xaxis(xaxis_data=x_data)
        .add_yaxis(
            series_name="成交量",
            y_axis=y_vol,
            xaxis_index=1,
            yaxis_index=1,
            label_opts=opts.LabelOpts(is_show=False),
        )
        .set_global_opts(
            xaxis_opts=opts.AxisOpts(
                type_="category",
                is_scale=True,
                grid_index=1,
                boundary_gap=True,
                axisline_opts=opts.AxisLineOpts(is_on_zero=False),
                axistick_opts=opts.AxisTickOpts(is_show=False),
                splitline_opts=opts.SplitLineOpts(is_show=False),
                axislabel_opts=opts.LabelOpts(is_show=False),
                split_number=20,
                min_="dataMin",
                max_="dataMax",
            ),
            yaxis_opts=opts.AxisOpts(
                grid_index=1,
                is_scale=True,
                split_number=2,
                axislabel_opts=opts.LabelOpts(is_show=False),
                axisline_opts=opts.AxisLineOpts(is_show=False),
                axistick_opts=opts.AxisTickOpts(is_show=False),
                splitline_opts=opts.SplitLineOpts(is_show=False),
            ),
            legend_opts=opts.LegendOpts(is_show=False),
        )
    )

    # Kline And Line
    overlap_kline_line = kline.overlap(line)

    # Grid Overlap + Bar
    grid_chart = Grid(
        init_opts=opts.InitOpts(
            animation_opts=opts.AnimationOpts(animation=False),
        )
    )
    grid_chart.add(
        overlap_kline_line,
        grid_opts=opts.GridOpts(pos_left="10%", pos_right="8%", height="50%"),
    )
    grid_chart.add(
        bar,
        grid_opts=opts.GridOpts(pos_left="10%", pos_right="8%", pos_top="63%", height="16%"),
    )

    return grid_chart
