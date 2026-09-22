"""定时监控：固定股票 + 定参策略，按 cron 判定买卖点并发邮件通知

模块划分：
    schemas   配置与结果模型
    store     SQLite 持久化（任务、执行记录、已通知信号台账）
    signals   跑回测读出最后一根 bar 的买卖动作
    notify    SMTP 发信
    runner    单次任务执行编排
    scheduler APScheduler 进程内单例
"""
