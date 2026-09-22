"""行情数据的获取与列名规范化

刻意不依赖 streamlit：定时任务跑在 APScheduler 的后台线程里，
走不了 st.cache_data。utils.processing 里的 gen_stock_df 只是这里的带缓存包装。
"""

import akshare as ak
import pandas as pd

from .schemas import AkshareParams

# akshare 返回中文列名，回测侧要的是英文列名。
# 顺序与 akshare 返回一致，draw_pro_kline 按列名取数，不依赖这个顺序。
BT_COLUMNS = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
}


def fetch_stock_df(ak_params: AkshareParams) -> pd.DataFrame:
    """从 akshare 拉取股票历史行情（不带缓存）

    Args:
        ak_params (AkshareParams): akshare 参数

    Returns:
        pd.DataFrame: 中文列名的行情数据，取不到时返回空 DataFrame
    """
    df = ak.stock_zh_a_hist(**ak_params.model_dump())
    if df.empty:
        return pd.DataFrame()
    # 显式 copy：draw_pro_kline 会往这个 DataFrame 上写 index / rise 列
    return df[list(BT_COLUMNS)].copy()


def to_backtrader_df(stock_df: pd.DataFrame) -> pd.DataFrame:
    """中文列名转英文，并把日期设为索引

    Args:
        stock_df (pd.DataFrame): fetch_stock_df 的返回值

    Returns:
        pd.DataFrame: 可直接喂给 FastPandasData 的 DataFrame
    """
    df = stock_df.rename(columns=BT_COLUMNS)
    df.index = pd.to_datetime(df["date"])
    return df
