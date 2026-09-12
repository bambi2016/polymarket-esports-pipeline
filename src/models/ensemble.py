"""集成模型。"""
from dataclasses import dataclass
from collections.abc import Mapping
import numpy as np
from .predictor import ModelPredictor
from .contracts import EnsemblePrediction, IndividualPrediction


@dataclass
class ModelSpec:
    """集成模型成员的加载配置。"""
    path: str  # 模型文件路径
    weight: float = 1.0  # 集成权重
    name: str = "unknown"  # 展示名称


@dataclass
class WeightedPredictor:
    """已加载的集成成员。"""
    predictor: ModelPredictor  # 模型推理器
    weight: float  # 集成权重
    name: str  # 展示名称


class EnsembleModel:
    """组合多个模型的预测结果。"""

    def __init__(self, models: list[ModelSpec | Mapping] | None = None,
                 model_dir: str = "./data/models"):
        self.models = [m if isinstance(m, ModelSpec) else ModelSpec(
            path=m["path"], weight=m.get("weight", 1.0), name=m.get("name", "unknown")
        ) for m in models or []]
        self.model_dir = model_dir
        self.predictors: list[WeightedPredictor] = []
        self._load_predictors()

    def _load_predictors(self):
        for m in self.models:
            predictor = ModelPredictor()
            predictor.load(m.path)
            self.predictors.append(WeightedPredictor(predictor, m.weight, m.name))

    def predict(self, features: np.ndarray) -> EnsemblePrediction:
        """按原有权重计算胜率，并保留子模型预测。"""
        if not self.predictors:
            raise ValueError("No models loaded")
        probs = []
        for p in self.predictors:
            result = p.predictor.predict(features)
            probs.append(result.probability * p.weight)
        total_weight = sum(p.weight for p in self.predictors)
        ensemble_prob = sum(probs) / total_weight
        return EnsemblePrediction(
            probability=float(ensemble_prob), prediction=1 if ensemble_prob >= 0.5 else 0,
            confidence=float(abs(ensemble_prob - 0.5) * 2),
            individual_predictions=[IndividualPrediction(
                p.name, p.predictor.predict(features).probability
            ) for p in self.predictors],
        )

    def predict_batch(self, features: np.ndarray) -> list[EnsemblePrediction]:
        """批量集成预测。"""
        return [self.predict(features[i:i+1]) for i in range(len(features))]
