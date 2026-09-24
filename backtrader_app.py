import streamlit as st
from streamlit_echarts import st_pyecharts

from charts import draw_pro_kline, draw_result_line
from frames import akshare_selector_ui, backtrader_selector_ui, params_selector_ui
from monitor.scheduler import start_scheduler
from utils.data import to_backtrader_df
from utils.labels import METRIC_PRECISION, N_METRICS, display_name, strategy_name
from utils.load import load_strategy
from utils.logs import logger
from utils.processing import clear_market_data, gen_market_data, run_backtrader
from utils.schemas import AkshareParams, StrategyBase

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

    # 标的名和 K 线来自同一个响应，捎带上它不额外发请求（见 utils.data.MarketData）。
    # 拉过 515080 又拉过 000001 之后，光看 K 线是分不出哪张是哪张的
    st.subheader(f"K 线图 · {market.name}" if market.name else "K 线图")
    kline = draw_pro_kline(stock_df)
    st_pyecharts(kline, height="500px")

    st.subheader("策略回测")
    name = st.selectbox("策略", list(strategy_dict.keys()), format_func=strategy_name)
    submitted, params = params_selector_ui(strategy_dict[name])
    if submitted:
        logger.info(f"market: {ak_params}")
        logger.info(f"backtrader: {bt_params}")
        strategy = StrategyBase(name=name, params=params)
        par_df = run_backtrader(to_backtrader_df(stock_df), strategy, bt_params)
        par_df_display = par_df.rename(columns=display_name)
        metric_cols = par_df_display.columns[-N_METRICS:]
        st.dataframe(
            par_df_display.style.format(f"{{:.{METRIC_PRECISION}f}}", subset=metric_cols).highlight_max(
                subset=metric_cols
            )
        )
        line = draw_result_line(par_df)
        st_pyecharts(line, height="500px")


strategy_dict = load_strategy("./config/strategy.yaml")

if __name__ == "__main__":
    main()
