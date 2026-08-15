"""特征工程基类"""
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd
from ..utils.logger import logger


class BaseFeatureEngine(ABC):
    """特征工程抽象基类"""

    def __init__(self, name: str):
        self.name = name
        self.logger = logger.bind(feature_engine=self.name)

    @abstractmethod
    def compute(self, data: Dict[str, Any]) -> Dict[str, float]:
        """计算特征向量"""
        pass

    @staticmethod
    def _safe_div(a: float, b: float, default: float = 0.0) -> float:
        """安全除法"""
        if b == 0:
            return default
        return a / b

    @staticmethod
    def _rolling_avg(values: List[float], window: int) -> float:
        """滚动平均值"""
        if not values:
            return 0.0
        recent = values[-window:]
        return float(np.mean(recent)) if recent else 0.0

    @staticmethod
    def _rolling_winrate(results: List[bool], window: int) -> float:
        """滚动胜率"""
        if not results:
            return 0.0
        recent = results[-window:]
        return float(sum(recent) / len(recent)) if recent else 0.0