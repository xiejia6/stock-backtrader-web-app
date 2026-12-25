"""任务配置与执行记录的持久化

单用户、数据量小，标准库 sqlite3 足够，不引 ORM。

每次操作开关一次连接：Streamlit 的页面重跑和 APScheduler 的工作线程在不同线程里，
长连接得处理 check_same_thread，短连接天然没这个问题。
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional, Set

from utils.logs import logger

from .schemas import JobConfig, RunRecord, SmtpConfig

DEFAULT_DB_PATH = Path(os.environ.get("MONITOR_DB", "data/monitor.db"))

# 执行记录只用来回看，不归档；超过这个条数就裁掉最老的
MAX_RUNS = 500

# jobs 表里由 JobConfig 直接映射的列，顺序与 save_job 的 values 一一对应
JOB_FIELDS = (
    "name",
    "enabled",
    "symbol",
    "period",
    "adjust",
    "strategy",
    "strategy_version",
    "params",
    "cron",
    "notify_mode",
    "recipients",
    "lookback_days",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL UNIQUE,
    enabled         INTEGER NOT NULL DEFAULT 1,
    symbol          TEXT    NOT NULL,
    period          TEXT    NOT NULL,
    adjust          TEXT    NOT NULL,
    strategy        TEXT    NOT NULL,
    strategy_version INTEGER NOT NULL DEFAULT 1,
    params          TEXT    NOT NULL,
    cron            TEXT    NOT NULL,
    notify_mode     TEXT    NOT NULL,
    recipients      TEXT    NOT NULL DEFAULT '[]',
    lookback_days   INTEGER NOT NULL,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL,
    job_name    TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    status      TEXT    NOT NULL,
    signal      TEXT,
    bar_date    TEXT,
    price       REAL,
    notified    INTEGER NOT NULL DEFAULT 0,
    message     TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_job ON runs(job_id, id DESC);

-- 已通知过的信号台账。同一个 (任务, 信号, 信号日) 只应发一次邮件：
-- 容器重启后补跑、手动重复点"立即运行"都可能撞上同一个信号。
CREATE TABLE IF NOT EXISTS signals (
    job_id    INTEGER NOT NULL,
    signal    TEXT    NOT NULL,
    bar_date  TEXT    NOT NULL,
    price     REAL,
    sent_at   TEXT    NOT NULL,
    PRIMARY KEY (job_id, signal, bar_date)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

SMTP_KEY = "smtp"

# 建表之后才加的列：老库必须显式 ALTER TABLE 补上。
# CREATE TABLE IF NOT EXISTS 只在表不存在时动手，已有的表不会因为 SCHEMA 里
# 多了一列就多出这一列，所以迁移得单独做一趟。
ADDED_COLUMNS = {
    "strategy_version": "INTEGER NOT NULL DEFAULT 1",
    "recipients": "TEXT NOT NULL DEFAULT '[]'",
}


_initialized: Set[Path] = set()


def _ensure_schema(conn: sqlite3.Connection, path: Path) -> None:
    """首次碰到这个库文件时建表，用模块级标记挡掉重复执行

    兜在 connect() 里，调用方的顺序就不必成为正确性的前提。库文件不存在时
    任何一条 SQL 都会抛 "no such table"，而读到库的第一条路未必是 init_db()：
    `streamlit run backtrader_app.py` 和 serve.py 都是先经调度器的 sync_jobs()
    读任务表的，主页面又比 pages/1_Monitor.py 先跑。
    """
    if path in _initialized:
        return
    from strategy.catalog import initialize

    conn.executescript(SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    for column, ddl in ADDED_COLUMNS.items():
        if column not in {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {ddl}")
            logger.info(f"监控库已补列: jobs.{column}")
    initialize(conn)
    conn.commit()
    _initialized.add(path)


@contextmanager
def connect(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """打开一个连接，退出时提交并关闭。首次连接会顺带建表"""
    path = Path(db_path or DEFAULT_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        # WAL 让读（页面渲染）和写（后台任务落库）不互相阻塞
        conn.execute("PRAGMA journal_mode=WAL")
        _ensure_schema(conn, path)
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> None:
    """确保库文件与表结构就绪，可重复执行

    建表已由 connect() 兜底，这里只是给进程一个明确的初始化点：把库路径写进
    日志，出问题时好定位。
    """
    path = Path(db_path or DEFAULT_DB_PATH)
    known = path in _initialized
    with connect(path):
        pass
    if not known:
        logger.info(f"监控库已就绪: {path}")


# ---------------------------------------------------------------- jobs


def _row_to_job(row: sqlite3.Row) -> JobConfig:
    return JobConfig(
        id=row["id"],
        name=row["name"],
        enabled=bool(row["enabled"]),
        symbol=row["symbol"],
        period=row["period"],
        adjust=row["adjust"],
        strategy=row["strategy"],
        strategy_version=row["strategy_version"],
        params=json.loads(row["params"]),
        cron=row["cron"],
        notify_mode=row["notify_mode"],
        recipients=json.loads(row["recipients"] or "[]"),
        lookback_days=row["lookback_days"],
    )


def list_jobs() -> List[JobConfig]:
    """全部任务，按名字排序"""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY name").fetchall()
    return [_row_to_job(r) for r in rows]


def get_job(job_id: int) -> Optional[JobConfig]:
    """按 id 取任务，不存在返回 None"""
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def get_job_by_name(name: str) -> Optional[JobConfig]:
    """按名字取任务，用于新建时查重"""
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE name = ?", (name,)).fetchone()
    return _row_to_job(row) if row else None


def save_job(job: JobConfig) -> int:
    """新增或更新任务，返回任务 id

    Args:
        job (JobConfig): id 为空或不存在时新增，否则更新

    Raises:
        ValueError: 任务名与其它任务重复
    """
    clash = get_job_by_name(job.name)
    if clash is not None and clash.id != job.id:
        raise ValueError(f"任务名 {job.name} 已存在")

    now = _now()
    values = (
        job.name,
        int(job.enabled),
        job.symbol,
        job.period,
        job.adjust,
        job.strategy,
        job.strategy_version,
        json.dumps(job.params, ensure_ascii=False),
        job.cron,
        job.notify_mode,
        json.dumps(job.recipients, ensure_ascii=False),
        job.lookback_days,
    )

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        available = conn.execute(
            """SELECT 1 FROM strategy_versions v JOIN strategies s USING(code)
            WHERE v.code=? AND v.version=? AND ((s.enabled=1 AND v.version=(
                SELECT MAX(version) FROM strategy_versions WHERE code=v.code))
                OR EXISTS (SELECT 1 FROM jobs WHERE id=? AND strategy=v.code AND strategy_version=v.version))""",
            (job.strategy, job.strategy_version, job.id),
        ).fetchone()
        if not available:
            raise ValueError("策略版本已变化或停用，请重新选择")
        if job.id is None:
            placeholders = ", ".join("?" * (len(JOB_FIELDS) + 2))
            cur = conn.execute(
                f"INSERT INTO jobs ({', '.join(JOB_FIELDS)}, created_at, updated_at) " f"VALUES ({placeholders})",
                values + (now, now),
            )
            return int(cur.lastrowid)

        assignments = ", ".join(f"{f} = ?" for f in JOB_FIELDS)
        cur = conn.execute(
            f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?",
            values + (now, job.id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"任务 {job.id} 不存在")
    return int(job.id)


def set_job_enabled(job_id: int, enabled: bool) -> None:
    """启停任务"""
    with connect() as conn:
        conn.execute(
            "UPDATE jobs SET enabled = ?, updated_at = ? WHERE id = ?",
            (int(enabled), _now(), job_id),
        )


def delete_job(job_id: int) -> None:
    """删除任务及其执行记录、信号台账"""
    with connect() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        conn.execute("DELETE FROM runs WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM signals WHERE job_id = ?", (job_id,))


# ---------------------------------------------------------------- smtp


def load_smtp() -> SmtpConfig:
    """读取 SMTP 配置，未配置过则返回空配置"""
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (SMTP_KEY,)).fetchone()
    if row is None:
        return SmtpConfig()
    return SmtpConfig(**json.loads(row["value"]))


def save_smtp(smtp: SmtpConfig) -> None:
    """保存 SMTP 配置"""
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) " "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (SMTP_KEY, json.dumps(smtp.model_dump(), ensure_ascii=False)),
        )


# ---------------------------------------------------------------- runs / signals


def save_run(record: RunRecord) -> int:
    """写入一条执行记录，顺带裁掉超出 MAX_RUNS 的老记录"""
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO runs (job_id, job_name, started_at, finished_at, status, signal, bar_date, price, "
            "notified, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.job_id,
                record.job_name,
                record.started_at,
                record.finished_at,
                record.status,
                record.signal,
                record.bar_date,
                record.price,
                int(record.notified),
                record.message,
            ),
        )
        conn.execute(
            "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)",
            (MAX_RUNS,),
        )
    return int(cur.lastrowid)


def list_runs(limit: int = 200, job_id: Optional[int] = None) -> List[RunRecord]:
    """最近的执行记录，最新的在前"""
    sql = "SELECT * FROM runs"
    args: tuple = ()
    if job_id is not None:
        sql += " WHERE job_id = ?"
        args = (job_id,)
    sql += " ORDER BY id DESC LIMIT ?"
    with connect() as conn:
        rows = conn.execute(sql, args + (limit,)).fetchall()
    return [
        RunRecord(
            id=r["id"],
            job_id=r["job_id"],
            job_name=r["job_name"],
            started_at=r["started_at"],
            finished_at=r["finished_at"],
            status=r["status"],
            signal=r["signal"],
            bar_date=r["bar_date"],
            price=r["price"],
            notified=bool(r["notified"]),
            message=r["message"] or "",
        )
        for r in rows
    ]


def last_run(job_id: int) -> Optional[RunRecord]:
    """某个任务最近一次执行记录"""
    runs = list_runs(limit=1, job_id=job_id)
    return runs[0] if runs else None


def signal_sent(job_id: int, signal: str, bar_date: str) -> bool:
    """该信号是否已经发过邮件"""
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM signals WHERE job_id = ? AND signal = ? AND bar_date = ?",
            (job_id, signal, bar_date),
        ).fetchone()
    return row is not None


def mark_signal_sent(job_id: int, signal: str, bar_date: str, price: Optional[float]) -> None:
    """登记已通知的信号，重复登记直接忽略"""
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO signals (job_id, signal, bar_date, price, sent_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, signal, bar_date, price, _now()),
        )


def recent_signals(job_id: int, limit: int = 10) -> List[sqlite3.Row]:
    """某个任务最近通知过的信号"""
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM signals WHERE job_id = ? ORDER BY bar_date DESC LIMIT ?",
            (job_id, limit),
        ).fetchall()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
