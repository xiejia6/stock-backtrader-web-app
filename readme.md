# 股票回测Web应用

## 项目概述

这是一个基于Python的股票回测Web应用，集成了多个强大的开源库，为量化交易研究提供了一站式解决方案。通过直观的界面，用户可以获取市场数据、执行策略回测并可视化分析结果。

![demo](demo.gif)

### 核心特性

- **数据获取** - 通过AkShare实时获取A股与沪市ETF行情
- **策略回测** - 利用Backtrader框架测试交易策略表现
- **结果可视化** - 使用Pyecharts生成专业图表展示
- **交互界面** - 基于Streamlit构建友好的Web操作环境
- **定时监控** - 按cron表达式定时对固定股票跑定参策略，判断当前是否达到买卖点
- **邮件通知** - 达到买卖点时发送含策略结果、走势图与目标买卖价的邮件，收件人可按任务分别配置
- **容器部署** - Docker一条命令起服务，任务配置与执行记录随数据卷持久化

## 技术架构

| 组件 | 功能 | 链接 |
|------|------|------|
| **Streamlit** | 构建交互式数据应用界面 | [官方仓库](https://github.com/streamlit/streamlit) |
| **AkShare** | 获取金融市场数据 | [官方仓库](https://github.com/akfamily/akshare) |
| **Backtrader** | 执行量化交易策略回测 | [官方仓库](https://github.com/mementum/backtrader) |
| **Pyecharts** | 生成专业金融数据图表 | [官方仓库](https://github.com/pyecharts/pyecharts) |
| **APScheduler** | 按cron表达式调度定时监控任务 | [官方仓库](https://github.com/agronholm/apscheduler) |
| **Matplotlib** | 渲染邮件内嵌的信号走势图 | [官方仓库](https://github.com/matplotlib/matplotlib) |

## 快速开始

### 环境准备

确保已安装所有依赖包：

```bash
pip install -r requirements.txt
```

如果还要跑代码检查（pre-commit），装开发依赖那份 —— 它在运行时依赖之上多了`pre-commit`：

```bash
pip install -r requirements-dev.txt
```

### 启动应用

执行以下命令启动Web界面：

```bash
streamlit run backtrader_app.py
```

这个方式适合本地开发：定时监控的调度器随第一个页面加载才启动，浏览器关了任务就不会跑。
想让它常驻（不依赖浏览器），改用：

```bash
python serve.py
```

`serve.py`先起调度器再起Streamlit。注意它会覆写`sys.argv`，所以端口和监听地址要改用环境变量：
`STREAMLIT_PORT`（默认8501）、`STREAMLIT_ADDRESS`（默认0.0.0.0）。

### Docker 部署

```bash
# 构建并启动（首次构建要装依赖，需要几分钟）
docker compose up -d --build

# 查看日志
docker compose logs -f
```

打开 <http://localhost:8501> 即可。

| 挂载/变量 | 说明 |
|------|------|
| `./data:/app/data` | 任务配置、执行记录（SQLite）、信号台账，容器重建不丢 |
| `./logs:/app/logs` | 应用日志 |
| `TZ=Asia/Shanghai` | 容器时区，cron按此时区解释 |
| `SMTP_PASSWORD` | SMTP密码/授权码。建议在同目录建`.env`写入，这样密码不必落到数据库里 |

构建相关的几个细节：

- **两段式构建**。依赖装在带编译器的builder阶段，运行时镜像只拷贝`/opt/venv`。
  基础镜像`slim`里没有gcc，而AkShare的依赖树大半没锁版本（lxml、aiohttp），
  只要有一个包当天只发了源码包，单段构建就会卡在`gcc: not found`上。
- **默认走国内镜像源**（阿里apt + 清华pip）。网络在墙外的话在`docker-compose.yml`的
  `build.args`里把`APT_MIRROR`/`PIP_INDEX`换成官方源，或直接注释掉这两行。
- **容器里以非root的`appuser`(uid 1000)运行**。Linux宿主机上要保证挂载目录能被它写：

  ```bash
  mkdir -p data logs && sudo chown -R 1000:1000 data logs
  ```

  Windows / Docker Desktop 上不涉及（bind mount不看宿主属主）。

> 已知限制：镜像基于`python:3.14-slim`，只能构建**amd64**架构。AkShare在Linux上依赖
> `py-mini-racer`，而它只发布了`manylinux1_x86_64`的wheel，ARM上装不起来。

### 策略测试

运行内置策略的单元测试：

```bash
python -m unittest tests.MaStrategyTest

# 定时监控模块（用合成行情，不联网）
python -m unittest tests.monitor_test

# 取数重试/超时、收件人解析、老库补列（把akshare和sleep都换成假的，不联网）
python -m unittest tests.data_test
```

## 支持的策略

本项目实现了以下量化交易策略：

- **MA策略** - 基于单一移动平均线的趋势跟踪策略
- **MACross策略** - 基于快慢双均线交叉的信号策略

## 参数配置指南

### AkShare数据参数

| 参数 | 说明 |
|------|------|
| **symbol** | 6位代码。股票如 `600519`/`000001`，沪市ETF如 `515080`/`510300`，见下方[标的范围](#标的范围) |
| **period** | 数据周期（日线、周线、月线） |
| **start date** | 数据起始日期 |
| **end date** | 数据结束日期 |
| **adjust** | 复权方式（qfq：前复权，hfq：后复权） |

### Backtrader回测参数

| 参数 | 说明 |
|------|------|
| **start date** | 回测开始日期 |
| **end date** | 回测结束日期 |
| **start cash** | 初始资金 |
| **commission fee** | 交易佣金比例 |
| **stake** | 每次交易股数 |

## 标的范围

支持**A股**和**沪市ETF/LOF/货币基金**，填代码即可，不用选类型。

| 代码段 | 标的 | 走的接口 |
|------|------|------|
| `6xxxxx` | 沪市股票（含科创板688） | `stock_zh_a_hist` |
| `0xxxxx` / `3xxxxx` | 深市股票（含创业板300） | `stock_zh_a_hist` |
| `5xxxxx` | **沪市基金**（ETF/LOF/货币/黄金，如515080、510300、511880） | `fund_etf_hist_em` |
| `15xxxx` / `16xxxx` / `18xxxx` | 深市基金 | `stock_zh_a_hist` |

为什么要分两条路：`stock_zh_a_hist`内部的市场号是

```python
market_code = 1 if symbol.startswith("6") else 0
```

只认`6`开头的沪市。`5`开头的沪市基金会被当成深市，secid拼成`0.515080`（不存在），
接口此时**正常返回、只是klines为空** —— 表现就是"这只ETF没数据"。所以`5`开头的
改走`fund_etf_hist_em`（它靠一份基金代码表解析市场号，见`utils/data.py::_resolve_fetcher`）。

`5`开头在A股里没有股票代码（沪市6xx、深市0xx/3xx、北交所4xx/8xx），按首字符分流是安全的。

> 反过来**不能**拿`fund_etf_hist_em`给股票兜底：它查不到代码时会退到`market_code=1`，
> `000001`会被解析成**上证指数**而不是平安银行。拿到的是另一个标的，而且非空 ——
> 比返回空表更危险。所以这里是按代码分流，不是"失败了换个接口再试"。

## 界面与默认值

打开页面就会用 **000001（平安银行）+ 近三年** 拉一次行情，省得每次先填参数。
想换成别的标的，改左侧「数据源配置」里的代码即可（ETF 直接填代码，如 515080），日期也跟着默认成近三年。

界面上能看到的都是中文，但**内部的数据值保持英文**（`daily`/`qfq`/`Ma`）：
这些值要传给AkShare、要拼成`MaStrategy`这样的类名，翻译了就会报错。
所以周期、复权、策略这类下拉用的是`format_func` —— 只换显示的文字，返回值不变。

## 行情接口与常见报错

### `ConnectionError: ('Connection aborted.', RemoteDisconnected(...))`

取数时偶尔会撞上这个。**跟收盘没有关系**：收盘只影响返回的数据更不更新，
连接本身照样建得起来，接口在收盘后是正常服务的。

`RemoteDisconnected('Remote end closed connection without response')`的字面意思是
**对端在发出任何HTTP响应之前就把TCP连接关了**。常见原因是接口侧限流（请求太密被掐）、
服务端节点被摘掉、接口自身瞬时故障，或中间网络设备切连接。单发一枪很容易正好撞上。

项目里对此做了两层处理：

- **重试**：见`utils/data.py`的`FETCH_ATTEMPTS`/`FETCH_BACKOFF`，默认失败后等1.5s、3s再试，
  共3次。退避是递增的，不是固定间隔猛敲接口。只有连接类和解析类异常会重试，
  `KeyError`这种（比如接口改了列名）立刻抛出 —— 重试三次只是把同一个错误拖慢三倍。
- **超时**：`AkshareParams.timeout`默认10秒。AkShare自己的默认是`None`，而`requests`
  收到`None`会一直等下去，一次卡住的连接就能把调度器的工作线程永久钉住。

重试到顶仍失败会抛出异常，页面上显示成一句看得懂的提示，而不是Streamlit的traceback。

> 重试必须放在`utils/data.py`里，不能放在页面上：`utils.processing.gen_stock_df`是
> `@st.cache_data`包起来的，缓存会把外面那层重试挡住。

### `no such table: jobs`

只可能出现在升级到定时监控之前的旧库上，现在建表兜在`monitor/store.py`的`connect()`里，
读到库的第一条路就会补上表结构，不依赖页面加载顺序。后加的列（如`recipients`）走
`ADDED_COLUMNS`里的`ALTER TABLE`补齐 —— `CREATE TABLE IF NOT EXISTS`不会给已存在的表加列。

## 定时监控

回测页回答的是"这套参数过去表现如何"，定时监控回答的是"**现在**该不该动手"。
配置页在侧边栏的 **Monitor**（`pages/1_Monitor.py`），分三个标签页。

### 任务

一个任务 = 固定股票 + 一组**定参**（不是寻优区间）+ 一条cron表达式。

| 配置项 | 说明 |
|------|------|
| **任务名** | 唯一标识，用于日志、邮件和历史记录里区分任务 |
| **股票代码** | 6位代码，股票如 600519，沪市ETF如 515080 |
| **数据周期 / 复权方式** | 传给AkShare，见上方数据参数 |
| **触发时间** | 5段式cron（分 时 日 月 周），按`Asia/Shanghai`解释；下拉里有几个常用预设，选「自定义」直接改表达式 |
| **发信时机** | `signal`：只在出现新买卖信号时发（默认）；`always`：每次执行都发，相当于日报 |
| **回看天数** | 喂给回测的历史长度，默认 500 天 |
| **收件地址** | 这个任务的通知发给谁，多个用逗号分隔（中英文逗号都认）。**留空则用「邮件设置」里的默认收件人** |
| **策略参数** | 跟着所选策略变，填的是定参 |

收件人跟着任务走而不是全局一个：不同股票的通知常常要给不同的人，而发件账号是全局的。
老任务不用逐个补配置 —— 没填就回退到全局默认。

保存后立即生效，不用重启。启用/停用、编辑、删除都在任务列表下面；删除会连带清掉它的执行记录和信号台账。

### 买卖点是怎么判定的

到点拉一次行情，用**整段历史**跑一遍定参回测，然后看最后一根 bar 上策略会不会动手：

- 策略的`next()`依赖持仓状态（`not self.position`才买），只有把历史完整跑一遍，最后一根bar上的动作才等价于"当下该不该动手"
- 这样做顺带得到天然去重：买入后策略进入持仓态，后续bar不会再报买入，只有状态翻转才会产生新动作
- `BaseStrategy.signal_context()` / `overlay_periods()`提供邮件里要展示的指标快照和图上要叠加的均线

信号有三种：🔴买入 / 🟢卖出 / ⚪无操作。

> **信号价**是触发信号那根bar的收盘价，也就是判断依据价。Backtrader的市价单在下一根bar
> 开盘才成交，所以实际成交价会落在次日开盘附近。

> **盘中跑会用到当天没走完的bar**：行情接口返回的当天bar在收盘前是实时变动的，所以把cron设在
> 交易时段（比如预设里的09:35）判出来的信号可能在当天反复翻转。默认预设15:30在收盘后跑，
> 用的是当天已定稿的收盘价。

### 邮件

正文包含策略结果（代码、策略与参数、信号、信号价、最新收盘与涨跌幅、当前持仓、指标快照），
内嵌一张最近120根bar的走势图，图上标出历史买卖点并叠加策略用到的均线。

几点实现上的取舍：

- **图用matplotlib画成PNG，以`cid`内嵌**（`multipart/related`），而不是挂pyecharts的HTML —— 邮件客户端不执行JS
- **图表内的文字全是英文**：slim镜像里没有中文字体，中文会画成方块；邮件正文的中文不受影响
- **同一个（任务, 信号, 信号日）只发一次**：容器重启后补跑、或重复点「立即运行」撞上同一个信号都会被跳过，台账落在 SQLite 里
- 邮件发送失败不会把这次执行标成失败，只记在说明里 —— 图和信都已经拼好了，失败原因通常是网络

### 邮件设置

| 配置项 | 说明 |
|------|------|
| **邮箱服务商** | 下拉预设，选中后自动填好服务器和端口；用别的服务商选「自定义」 |
| **SMTP服务器 / 端口 / SSL** | 如 `smtp.qq.com:465` 勾选SSL；`587` 端口走 STARTTLS 则不勾 |
| **登录用户名 / 密码** | 密码优先读环境变量 `SMTP_PASSWORD`，容器部署时用它注入更安全 |
| **发件地址** | 留空则用登录用户名 |
| **默认收件地址** | 任务没配收件人时用这里；只在页面里判断「能不能发测试邮件」时算数 |

页面里的「发送测试邮件」会带一张小图，用来验证内嵌图片这条链路 —— 邮件里最容易出问题的就是它。

> **没有公用的发件服务**：发信必须有一个自己的SMTP出口，两类可选。
> 一是拿自己的邮箱，QQ/163等要在网页端开启SMTP服务并生成**授权码**（不是登录密码，
> 填登录密码会认证失败）；二是用事务性邮件服务商（SendGrid、阿里云邮件推送等）给的
> SMTP端点，好处是发信量和送达率有保障，但要单独注册并按量计费。
> 本项目的定位是发给自己，前者就够，也是预设下拉里那几项。

### 执行历史

每次执行都落一条记录（成功/失败、信号、信号日、信号价、是否发信、说明），可以按任务筛选。
失败只影响这一个任务，不会中断其它任务的排期。

## 相关推荐

- [**FinVizAI**](https://github.com/chenwr727/FinVizAI.git) - 一键生成股票与期货分析视频
- [**akshare-gpt**](https://github.com/chenwr727/akshare-gpt.git) - 将AkShare集成到GPT中实现自然语言金融数据查询
