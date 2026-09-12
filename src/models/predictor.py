"""模型推理器。"""
import pickle
import numpy as np
from ..utils.logger import logger
from .contracts import ModelPrediction


class ModelPredictor:
    """加载模型并生成类型化预测。"""

    def __init__(self, model_path: str = None):
        self.model = None
        self.model_path = model_path
        self.model_name = ""
        self.logger = logger.bind(component="model_predictor")

    def load(self, model_path: str):
        """加载用于把比赛特征转换为胜率预测的已训练模型。"""
        with open(model_path, "rb") as f:
            self.model = pickle.load(f)
        self.model_path = model_path
        self.logger.info("model loaded", path=model_path)

    def predict(self, features: np.ndarray) -> ModelPrediction:
        """把单场比赛特征转成胜率、标签和置信度。"""
        if self.model is None:
            raise ValueError("Model not loaded. Call load() first.")
        prob = self.model.predict_proba(features.reshape(1, -1))[0, 1]
        pred = int(self.model.predict(features.reshape(1, -1))[0])
        return ModelPrediction(float(prob), pred, float(abs(prob - 0.5) * 2))

    def predict_batch(self, features: np.ndarray) -> list[ModelPrediction]:
        """批量生成比赛胜率结果。"""
        if self.model is None:
            raise ValueError("Model not loaded. Call load() first.")
        probs = self.model.predict_proba(features)[:, 1]
        preds = self.model.predict(features)
        return [ModelPrediction(float(prob), int(pred), float(abs(prob - 0.5) * 2))
                for prob, pred in zip(probs, preds)]
