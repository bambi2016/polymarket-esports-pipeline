"""结构化日志模块"""
import logging

import structlog


def setup_logger(log_level: str = "INFO"):
    """配置结构化日志（使用 FilteringBoundLogger，避免与 PrintLogger 冲突）"""
    level_num = int(getattr(logging, log_level.upper(), logging.INFO))
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.dev.ConsoleRenderer(),
        ],
        context_class=dict,
        wrapper_class=structlog.make_filtering_bound_logger(level_num),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    return structlog.get_logger()


logger = setup_logger()