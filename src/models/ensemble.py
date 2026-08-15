"""集成模型"""
from typing import Any, Dict, List, Optional
import numpy as np
from .trainer import ModelTrainer
from .predictor import ModelPredictor


class EnsembleModel:
    """集成模型 - 组合多个模型的预测结果"""

    def __init__(self, models: List[Dict] = None, model_dir: str = "./data/models"):
        self.models = models or []
        self.model_dir = model_dir
        self.predictors = []
        self._load_predictors()

    def _load_predictors(self):
        """加载所有子模型"""
        for m in self.models:
            predictor = ModelPredictor()
            predictor.load(m["path"])
            self.predictors.append({
                "predictor": predictor,
                "weight": m.get("weight", 1.0),
                "name": m.get("name", "unknown"),
            })

    def predict(self, features: np.ndarray) -> Dict[str, float]:
        """集成预测"""
        if not self.predictors:
            raise ValueError("No models loaded")

        probs = []
        for p in self.predictors:
            result = p["predictor"].predict(features)
            weighted_prob = result["probability"] * p["weight"]
            probs.append(weighted_prob)

        total_weight = sum(p["weight"] for p in self.predictors)
        ensemble_prob = sum(probs) / total_weight

        return {
            "probability": float(ensemble_prob),
            "prediction": 1 if ensemble_prob >= 0.5 else 0,
            "confidence": float(abs(ensemble_prob - 0.5) * 2),
            "individual_predictions": [
                {
                    "name": p["name"],
                    "probability": p["predictor"].predict(features)["probability"],
                }
                for p in self.predictors
            ],
        }

    def predict_batch(self, features: np.ndarray) -> List[Dict[str, float]]:
        """批量集成预测"""
        return [self.predict(features[i:i+1]) for i in range(len(features))]