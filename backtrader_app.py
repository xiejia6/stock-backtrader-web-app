import streamlit as st
from streamlit_echarts import st_pyecharts

from charts import draw_pro_kline, draw_result_line
from frames import akshare_selector_ui, backtrader_selector_ui, params_selector_ui
from monitor.scheduler import start_scheduler
from utils.data import to_backtrader_df
from utils.labels import METRIC_PRECISION, N_METRICS, display_name, strategy_name
from utils.load import load_strategy
from utils.logs import logger
from utils.processing import gen_stock_df, run_backtrader
from utils.schemas import StrategyBase

st.set_page_config(page_title="股票回测", page_icon=":chart_with_upwards_trend:", layout="wide")


def main():
    # 定时监控调度器：Docker 里由 serve.py 提前启动，这里是本地 `streamlit run`
    # 的兜底入口（Streamlit 要有人打开页面才会执行脚本）。
    start_scheduler()

    ak_params = akshare_selector_ui()
    bt_params = backtrader_selector_ui()
    if not ak_params.symbol:
        st.info("在左侧「数据源配置」里填一个 6 位股票代码（如 000001），这里会显示行情和回测结果。")
        return

    try:
        stock_df = gen_stock_df(ak_params)
    except Exception as e:
        # 取数是纯网络调用，超时/连接被掐断都往这里冒。以前会直接弹 Streamlit 的
        # traceback 页面，现在换成看得懂的提示 —— 见 utils/data.py 里的重试与超时。
        logger.exception(f"取数失败: {e}")
        st.error(f"取行情失败：{type(e).__name__}: {e}")
        st.caption("一般是行情接口瞬时限流或网络抖动，等几秒再试；重试仍失败可以换股票或改时间段。")
        return

    if stock_df.empty:
        st.error(f"没取到 {ak_params.symbol} 的行情数据：确认代码是否正确、所选区间内是否有交易日。")
        return

    st.subheader("K 线图")
    kline = draw_pro_kline(stock_df)
    st_pyecharts(kline, height="500px")

    st.subheader("策略回测")
    name = st.selectbox("策略", list(strategy_dict.keys()), format_func=strategy_name)
    submitted, params = params_selector_ui(strategy_dict[name])
    if submitted:
        logger.info(f"akshare: {ak_params}")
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
