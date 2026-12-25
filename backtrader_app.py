import streamlit as st
from streamlit_echarts import st_pyecharts

from charts import draw_equity_curve, draw_pro_kline
from frames import akshare_selector_ui, backtrader_selector_ui, params_selector_ui
from monitor.scheduler import start_scheduler
from strategy.catalog import active
from strategy.runtime import model_for
from utils.data import to_backtrader_df
from utils.labels import (
    METRIC_LABELS,
    METRIC_PRECISION,
    N_METRICS,
    combo_label,
)
from utils.logs import logger
from utils.processing import (
    CurveStats,
    clear_market_data,
    gen_market_data,
    run_backtrader,
    run_equity_curve,
)
from utils.schemas import AkshareParams

st.set_page_config(page_title="股票回测", page_icon=":chart_with_upwards_trend:", layout="wide")


def retry_button(ak_params: AkshareParams, key: str) -> None:
    """取数失败时给的「重试」按钮

    必须是 on_click 回调，不能写成 `if st.button("重试"): clear_market_data(...)`：
    内联那版里清缓存发生在本次 rerun 的**脚本体之后**，也就是这一轮该失败还是失败，
    点下去页面纹丝不动，看着像按钮坏了。回调在脚本体之前跑，同一轮就会重新发请求。

    清缓存本身其实不是必需的 —— 抛异常的函数根本没被 st.cache_data 记账
    （streamlit/runtime/caching/cache_utils.py 里 `computed_value = func(...)`
    外面没有 try，write_result 到不了），空表也已经在 gen_market_data 里清过。
    留着它是防止那条路上以后真缓存进一个坏值，把人永久困在错误页上。
    """
    st.button("重试", key=key, on_click=clear_market_data, args=(ak_params,))


def metric_cards(stats: CurveStats) -> None:
    """净值曲线下面那排补充卡片

    全部是**选中那组参数**的（和曲线、表格里那一行同源），换一组参数就跟着换。
    百分比一律照表格的精度（METRIC_PRECISION）显示 —— 年化收益率和最大回撤和表格里
    那一行是同一个数，位数不一样会显得像两个数；只有卡片上才有的胜率/持仓天数用一位
    小数就够。

    胜率和平均持仓天数在"一笔都没平仓"的行情上没有定义，显示成「—」（见 CurveStats）。
    """
    percent = f"{{:.{METRIC_PRECISION}f}}%"
    cards = [
        (
            "年化收益率",
            percent.format(stats.annual_return),
            "按回测区间折成年化的收益率，和表格里那一行是同一个数（backtrader 的 rnorm100）",
        ),
        ("总收益", percent.format(stats.total_return), "整个回测区间累计赚了多少，曲线的最后一点"),
        ("最大回撤", percent.format(stats.max_drawdown), "从净值最高点掉下来最多的一次"),
        ("最高收益", percent.format(stats.peak_return), "曲线的最高点：这段区间里最多赚到过多少"),
        ("交易次数", f"{stats.trade_count} 笔", "已平仓的笔数，还拿在手里的那笔不算"),
        (
            "平均持仓",
            "—" if stats.avg_hold_days is None else f"{stats.avg_hold_days:.1f} 天",
            "已平仓的每一笔，从买入那根bar到卖出那根bar的日历天数平均（不按bar数算，" "周线月线也一样）",
        ),
        (
            "胜率",
            "—" if stats.win_rate is None else f"{stats.win_rate:.1f}%",
            "赚钱的笔数占已平仓的比例，盈亏按含佣金的金额算",
        ),
    ]
    # 四个 + 三个两行：一张卡片太窄读不下「平均持仓」这种标签
    for row in (cards[:4], cards[4:]):
        for column, (label, value, help_text) in zip(st.columns(len(row)), row):
            column.metric(label, value, help=help_text)


def main():
    # 定时监控调度器：Docker 里由 serve.py 提前启动，这里是本地 `streamlit run`
    # 的兜底入口（Streamlit 要有人打开页面才会执行脚本）。
    start_scheduler()

    ak_params = akshare_selector_ui()
    bt_params = backtrader_selector_ui()
    if not ak_params.symbol:
        st.info("在左侧「数据源配置」里填一个 6 位代码（股票如 000001，沪市 ETF 如 515080）。")
        return

    try:
        market = gen_market_data(ak_params)
    except Exception as e:
        # 取数是纯网络调用，超时/连接被掐断都往这里冒。以前会直接弹 Streamlit 的
        # traceback 页面，现在换成看得懂的提示。
        # 这里不重试：重试是定时任务那条路的事（utils/data.py 的 FETCH_ATTEMPTS），
        # 页面上让人盯着转圈等上几分钟，不如让他自己再点一次。
        logger.exception(f"取数失败: {e}")
        st.error(f"取行情失败：{type(e).__name__}: {e}。点下面的「重试」重新拉一次，仍失败就换个代码或改时间段。")
        retry_button(ak_params, key="retry_fetch_error")
        return

    stock_df = market.df
    if stock_df.empty:
        # 空表不会被缓存（见 utils.processing.gen_market_data），所以再点一下是真的重新问接口，
        # 不会一直端出上一次那份空表
        st.error(
            f"没取到 {ak_params.symbol} 的行情数据：确认代码是否正确、所选区间内是否有交易日。"
            "（ETF 的历史只到 2026-01-05，区间更早的话会被夹到那天。）"
        )
        retry_button(ak_params, key="retry_fetch_empty")
        return

    # K 线的位置留在「策略回测」之前：选完代码就该看到走势，不该等回测。
    # 但带子和买卖点来自下面那次单组回测（要哪组参数得等表格出来才定得下来），所以这里
    # 先建一个占位符把位置占住，脚本末尾再把图填进去 —— st.empty() 的内容渲染在**建它
    # 的位置**，和写它的位置无关，脚本体顺序反着来也不会把它挤到页面下面去。
    kline_slot = st.empty()

    st.subheader("策略回测")
    available = active()
    selection = (
        st.selectbox("策略", list(available), format_func=lambda k: f"{available[k].title} · {k[0]} V{k[1]}")
        if available
        else None
    )
    if selection:
        name, version = selection
        definition = available[selection]
        if definition.description:
            st.caption(definition.description)
        param_labels = {p["name"]: p["label"] for p in definition.params}
        submitted, params = params_selector_ui(definition.params, f"{name}_{version}")
    else:
        st.info("暂无启用的策略，请在策略管理中发布或启用。")
        submitted = False
    # 表单提交过就把那组参数记下来。下面多了「净值曲线看哪一组」下拉之后必须这么做：
    # 改那个下拉会触发一次 rerun，而 rerun 里 submitted 又是 False —— 不留住的话，
    # 点一下下拉，表格和曲线会一起消失。
    if submitted:
        st.session_state["backtest"] = (name, version, params)
    run = st.session_state.get("backtest")
    # 换了策略但没点「开始回测」时不显示：记下的那组参数是给上一个策略的，套到新策略上
    # 要么报未知参数，要么算出个没意义的结果
    equity = None
    labels, picked = [], 0
    if selection and run is not None and run[:2] == selection:
        params = run[2]
        logger.info(f"market: {ak_params}")
        logger.info(f"backtrader: {bt_params}")
        strategy = model_for(name, version, params, definition)
        stock_bt_df = to_backtrader_df(stock_df)
        try:
            par_df = run_backtrader(stock_bt_df, strategy, bt_params)
        except ValueError as e:
            # 回测区间和行情没有重叠时 backtrader 会抛一个看不懂的 IndexError，这里已经
            # 换成一句人话（见 utils.processing._build_cerebro），原样转给用户。
            # 注意不能 return：上面那个 K 线占位符还没回填，建了不写就是页面上的一块空白
            st.warning(str(e))
            par_df = None

        if par_df is not None:
            par_df_display = par_df.rename(columns={**param_labels, **METRIC_LABELS})
            metric_cols = par_df_display.columns[-N_METRICS:]
            st.dataframe(
                par_df_display.style.format(f"{{:.{METRIC_PRECISION}f}}", subset=metric_cols).highlight_max(
                    subset=metric_cols
                )
            )

            # 净值曲线画哪一组参数。默认选表格里年化收益率最高的那组 —— 二十来行里挑一行
            # 不该让人自己找。默认值只在首次渲染时生效，之后跟着用户的选择走。
            # 它同时也是**K 线**上叠哪一组带子的依据：两张图看的是同一组参数
            param_cols = list(par_df.columns[:-N_METRICS])
            labels = [combo_label(row, param_cols, param_labels) or "默认参数" for _, row in par_df.iterrows()]
            picked = st.selectbox(
                "净值曲线参数组",
                range(len(labels)),
                index=int(par_df["return"].idxmax()),
                format_func=lambda i: labels[i],
            )
            # 单组参数再跑一遍拿逐 bar 净值（见 run_equity_curve）；标签是中文的，参数值要
            # 转回 int 喂给 backtrader
            one = strategy.model_copy(update={"params": {col: int(par_df.loc[picked, col]) for col in param_cols}})
            try:
                equity = run_equity_curve(stock_bt_df, one, bt_params)
            except ValueError as exc:
                st.warning(str(exc))

    # 回填 K 线。没跑过回测（或刚换了策略）就是一张裸 K 线：带子是策略按**某一组**参数
    # 算出来的，那一组还没定就没得叠
    with kline_slot.container():
        # 标的名和行情来自同一个响应，捎带上它不额外发请求（见 utils.data.MarketData）：
        # 拉过 515080 又拉过 000001 之后，光看 K 线是分不出哪张是哪张的
        st.subheader(f"K 线图 · {market.name}" if market.name else "K 线图")
        st_pyecharts(
            draw_pro_kline(
                stock_df,
                overlays=equity.overlays if equity is not None else {},
                trades=equity.trades if equity is not None else None,
            ),
            height="500px",
        )
        if equity is not None:
            st.caption(
                "虚线是策略自己算出来的叠加线（周布林带的「周」由策略按 ISO 周聚合），只覆盖左侧回测区间；"
                "三角是这段区间里的历史买卖点，买红卖绿。换「净值曲线参数组」会跟着换一组线。"
            )
        else:
            st.caption("点上面的「开始回测」，这张图上会叠出策略自己算的线（比如周布林带）和回测区间内的历史买卖点。")

    if equity is not None:
        st.subheader(f"净值曲线 · {labels[picked]}")
        # 买卖点用的是上面那次**同一次**回测的委托（equity.trades），和 K 线上的三角
        # 是同一批；纵轴量纲不一样，所以各画各的高度（见 charts/markers.py）
        st_pyecharts(draw_equity_curve(equity.curve, equity.trades), height="420px")
        st.caption(
            "三角和上面 K 线图上的买卖点是同一批，买红卖绿。纵轴是**累计**收益率（相对窗口第一根 bar 的本金），"
            "不是表格里那个年化收益率 —— 同一组参数这两个数不相等。"
        )
        metric_cards(equity.stats)


if __name__ == "__main__":
    main()
