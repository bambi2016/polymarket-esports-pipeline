"""LightGBM 模型封装"""
from typing import Any, Dict, List, Optional
import numpy as np
from .trainer import ModelTrainer
from .predictor import ModelPredictor
from .contracts import ModelPrediction


class LGBMModel:
    """LightGBM 模型封装"""

    def __init__(self, name: str = "lgbm_model", model_dir: str = "./data/models"):
        self.name = name
        self.trainer = ModelTrainer(model_dir)
        self.predictor = ModelPredictor()
        self.model = None

    def train(self, X_train, y_train, X_val=None, y_val=None, params: Dict = None):
        """训练模型"""
        self.model = self.trainer.train_lgbm(X_train, y_train, X_val, y_val, params)
        self.predictor.model = self.model
        return self.model

    def evaluate(self, X_test, y_test) -> Dict[str, float]:
        """评估模型"""
        return self.trainer.evaluate(self.model, X_test, y_test)

    def predict(self, features: np.ndarray) -> ModelPrediction:
        """预测"""
        return self.predictor.predict(features)

    def save(self):
        """保存模型"""
        self.trainer.save_model(self.model, self.name)

    def load(self, model_path: str = None):
        """加载模型"""
        if model_path:
            self.predictor.load(model_path)
        else:
            self.predictor.load(f"{self.trainer.model_dir}/{self.name}.pkl")
        self.model = self.predictor.model