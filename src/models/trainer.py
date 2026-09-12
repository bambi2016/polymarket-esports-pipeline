"""模型训练器"""
import os
import json
import pickle
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split, cross_val_score
from sklearn.metrics import accuracy_score, roc_auc_score, log_loss, brier_score_loss
from ..utils.logger import logger


class ModelTrainer:
    """模型训练器 - 训练和评估预测模型"""

    def __init__(self, model_dir: str = "./data/models"):
        self.model_dir = model_dir
        os.makedirs(model_dir, exist_ok=True)
        self.logger = logger.bind(component="model_trainer")

    def prepare_data(self, df: pd.DataFrame, target_col: str = "home_win",
                     feature_cols: List[str] = None) -> Tuple:
        """从历史比赛样本中拆出特征与胜负标签，为模型学习赛果概率准备训练集和验证集。"""
        if feature_cols is None:
            feature_cols = [c for c in df.columns
                           if c not in ["home_win", "match_id", "game", "date"]]

        X = df[feature_cols].values
        y = df[target_col].values

        return train_test_split(X, y, test_size=0.2, random_state=42)

    def train_xgb(self, X_train, y_train, X_val=None, y_val=None,
                  params: Dict = None) -> Any:
        """训练用于估计电竞比赛胜负概率的 XGBoost 分类器。"""
        import xgboost as xgb

        if params is None:
            params = {
                "objective": "binary:logistic",
                "eval_metric": "logloss",
                "max_depth": 6,
                "learning_rate": 0.05,
                "n_estimators": 500,
                "subsample": 0.8,
                "colsample_bytree": 0.8,
                "random_state": 42,
                "early_stopping_rounds": 50,
            }

        if X_val is not None and y_val is not None:
            model = xgb.XGBClassifier(**params)
            model.fit(
                X_train, y_train,
                eval_set=[(X_val, y_val)],
                verbose=False
            )
        else:
            model = xgb.XGBClassifier(**params)
            model.fit(X_train, y_train)

        self.logger.info("xgb model trained",
                        params=params,
                        features=X_train.shape[1])
        return model

    def train_lgbm(self, X_train, y_train, X_val=None, y_val=None,
                   params: Dict = None) -> Any:
        """训练用于估计电竞比赛胜负概率的 LightGBM 分类器。"""
        import lightgbm as lgb

        if params is None:
            params = {
                "objective": "binary",
                "metric": "binary_logloss",
                "boosting_type": "gbdt",
                "num_leaves": 31,
                "learning_rate": 0.05,
                "n_estimators": 500,
                "subsample": 0.8,
                "colsample_bytree": 0.8,
                "random_state": 42,
                "early_stopping_rounds": 50,
            }

        if X_val is not None and y_val is not None:
            model = lgb.LGBMClassifier(**params)
            model.fit(
                X_train, y_train,
                eval_set=[(X_val, y_val)],
                verbose=False
            )
        else:
            model = lgb.LGBMClassifier(**params)
            model.fit(X_train, y_train)

        self.logger.info("lgbm model trained",
                        params=params,
                        features=X_train.shape[1])
        return model

    def evaluate(self, model, X_test, y_test) -> Dict[str, float]:
        """用留出比赛样本评估概率预测质量，结果用于比较模型是否适合进入赛事预测管线。"""
        y_pred = model.predict(X_test)
        y_prob = model.predict_proba(X_test)[:, 1]

        metrics = {
            "accuracy": float(accuracy_score(y_test, y_pred)),
            "auc_roc": float(roc_auc_score(y_test, y_prob)),
            "log_loss": float(log_loss(y_test, y_prob)),
            "brier_score": float(brier_score_loss(y_test, y_prob)),
        }

        self.logger.info("model evaluation", metrics=metrics)
        return metrics

    def save_model(self, model, name: str, metrics: Dict = None):
        """保存可复用的比赛胜率模型及评估指标，供调度器后续按阶段加载。"""
        model_path = os.path.join(self.model_dir, f"{name}.pkl")
        with open(model_path, "wb") as f:
            pickle.dump(model, f)

        # 保存元数据
        meta = {
            "model_name": name,
            "saved_at": datetime.now().isoformat(),
            "metrics": metrics or {},
        }
        meta_path = os.path.join(self.model_dir, f"{name}_meta.json")
        with open(meta_path, "w") as f:
            json.dump(meta, f, indent=2)

        self.logger.info("model saved", path=model_path)
        return model_path

    def load_model(self, name: str) -> Any:
        """读取已训练的比赛胜率模型，供离线回测或在线预测复用。"""
        model_path = os.path.join(self.model_dir, f"{name}.pkl")
        with open(model_path, "rb") as f:
            model = pickle.load(f)
        self.logger.info("model loaded", path=model_path)
        return model