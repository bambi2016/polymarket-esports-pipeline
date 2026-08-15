"""模型推理器"""
import pickle
import numpy as np
from typing import Any, Dict, List, Optional
from ..utils.logger import logger


class ModelPredictor:
    """模型推理器 - 加载模型进行预测"""

    def __init__(self, model_path: str = None):
        self.model = None
        self.model_path = model_path
        self.model_name = ""
        self.logger = logger.bind(component="model_predictor")

    def load(self, model_path: str):
        """加载模型"""
        with open(model_path, "rb") as f:
            self.model = pickle.load(f)
        self.model_path = model_path
        self.logger.info("model loaded", path=model_path)

    def predict(self, features: np.ndarray) -> Dict[str, float]:
        """进行预测"""
        if self.model is None:
            raise ValueError("Model not loaded. Call load() first.")

        prob = self.model.predict_proba(features.reshape(1, -1))[0, 1]
        pred = int(self.model.predict(features.reshape(1, -1))[0])

        return {
            "probability": float(prob),
            "prediction": pred,
            "confidence": float(abs(prob - 0.5) * 2),  # 0-1 置信度
        }

    def predict_batch(self, features: np.ndarray) -> List[Dict[str, float]]:
        """批量预测"""
        if self.model is None:
            raise ValueError("Model not loaded. Call load() first.")

        probs = self.model.predict_proba(features)[:, 1]
        preds = self.model.predict(features)

        results = []
        for prob, pred in zip(probs, preds):
            results.append({
                "probability": float(prob),
                "prediction": int(pred),
                "confidence": float(abs(prob - 0.5) * 2),
            })
        return results