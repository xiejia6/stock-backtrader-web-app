import pandas as pd
from pyecharts import options as opts
from pyecharts.charts import Bar

from utils.labels import METRIC_PRECISION, N_METRICS, display_name


def draw_result_bar(df: pd.DataFrame, n_scors: int = N_METRICS) -> Bar:
    params_columns = df.columns[:-n_scors]
    scores_columns = df.columns[-n_scors:]
    x_data = (
        df[params_columns]
        .apply(
            lambda x: "\n".join([f"{display_name(name)}={value}" for name, value in zip(params_columns, x)]),
            axis=1,
        )
        .values.tolist()
    )
    bar = (
        Bar()
        .add_xaxis(x_data)
        .set_global_opts(
            tooltip_opts=opts.TooltipOpts(trigger="axis"),
            legend_opts=opts.LegendOpts(selected_mode="single"),
        )
    )
    for col in scores_columns:
        # 原始值是 float64，不截断的话 tooltip / 标签会显示成 0.03303148642689645
        values = [None if v is None else round(v, METRIC_PRECISION) for v in df[col].values.tolist()]
        bar.add_yaxis(display_name(col), values)
    bar.set_series_opts(
        label_opts=opts.LabelOpts(is_show=False),
        markpoint_opts=opts.MarkPointOpts(
            data=[
                opts.MarkPointItem(type_="max", name="最大值"),
                opts.MarkPointItem(type_="min", name="最小值"),
            ]
        ),
    )

    return bar
