"""backtrader 数据源的性能补丁

原生 ``PandasData._load`` 每根 bar、每个字段都要做一次标量索引：

    # backtrader/feeds/pandafeed.py:255
    line[0] = self.p.dataname.iloc[self._idx, colindex]

pandas 2.x 上这种 ``df.iloc[标量, 标量]`` 要走
``_getitem_tuple`` → ``check_dict_or_set_indexers`` → ``iget`` → ``__finalize__``
一整条链路，单次约 100µs。回测的绝大部分时间都花在这里：6 个字段 × 6586 根 bar
× 22 组参数 ≈ 87 万次索引。

``FastPandasData`` 在 ``start()`` 时把各列取成 numpy 数组，``_load`` 里直接按下标读，
语义与原版一致。
"""

import backtrader as bt
import numpy as np
from backtrader import date2num


class FastPandasData(bt.feeds.PandasData):
    """PandasData 的等价快速实现

    读数语义与原版保持一致：datetime 仍取索引列（或 ``datetime`` 参数指定的列），
    其余字段按下标写入对应 line。
    """

    def start(self) -> None:
        # 父类 start() 负责把 _colmapping 里的列名解析成整数下标，并把 _idx 重置为 -1
        super().start()

        df = self.p.dataname

        # start() 在每轮优化里都可能被重新调用，数组只在换数据集时重算一次
        if getattr(self, "_cached_for", None) is df:
            return

        self._nrows = len(df)
        self._columns = {
            field: (None if idx is None else df.iloc[:, idx].to_numpy())
            for field, idx in self._colmapping.items()
        }

        # datetime 可能是索引列，也可能是普通列
        dtindex = self._colmapping.get("datetime")
        tstamps = df.index if dtindex is None else df.iloc[:, dtindex]
        self._datetimes = np.array([date2num(ts.to_pydatetime()) for ts in tstamps])

        self._cached_for = df

    def _load(self) -> bool:
        self._idx += 1
        if self._idx >= self._nrows:
            # exhausted all rows
            return False

        i = self._idx
        for datafield, column in self._columns.items():
            if datafield == "datetime" or column is None:
                # datetime 单独处理；column is None 即原版的"该字段缺失"
                continue
            getattr(self.lines, datafield)[0] = column[i]

        self.lines.datetime[0] = self._datetimes[i]
        return True
