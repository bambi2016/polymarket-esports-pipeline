"""模型测试"""
import sys
import os
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.models import XGBModel, LGBMModel, EnsembleModel


def test_xgb_model():
    """测试 XGBoost 模型训练和预测"""
    print("=== Testing XGBModel ===")
    model = XGBModel("test_xgb")

    # 生成测试数据
    np.random.seed(42)
    X = np.random.rand(100, 10)
    y = np.random.randint(0, 2, 100)

    # 训练
    model.train(X[:80], y[:80], X[80:], y[80:])
    print("  Model trained")

    # 评估
    metrics = model.evaluate(X[80:], y[80:])
    print(f"  Metrics: {metrics}")

    # 预测
    result = model.predict(X[0])
    print(f"  Prediction: probability={result['probability']:.3f}, "
          f"confidence={result['confidence']:.3f}")

    # 保存和加载
    model.save()
    model.load()
    print("  Save/Load: OK")

    print("  PASS: XGBModel works")


def test_lgbm_model():
    """测试 LightGBM 模型"""
    print("\n=== Testing LGBMModel ===")
    model = LGBMModel("test_lgbm")

    np.random.seed(42)
    X = np.random.rand(100, 10)
    y = np.random.randint(0, 2, 100)

    model.train(X[:80], y[:80], X[80:], y[80:])
    metrics = model.evaluate(X[80:], y[80:])
    print(f"  Metrics: {metrics}")
    print("  PASS: LGBMModel works")


def test_ensemble():
    """测试集成模型"""
    print("\n=== Testing EnsembleModel ===")
    # 先训练两个独立模型
    xgb = XGBModel("test_xgb_ensemble")
    lgbm = LGBMModel("test_lgbm_ensemble")

    np.random.seed(42)
    X = np.random.rand(100, 10)
    y = np.random.randint(0, 2, 100)

    xgb.train(X[:80], y[:80], X[80:], y[80:])
    xgb.save()

    lgbm.train(X[:80], y[:80], X[80:], y[80:])
    lgbm.save()

    # 创建集成模型
    ensemble = EnsembleModel([
        {"name": "xgb", "path": "./data/models/test_xgb_ensemble.pkl", "weight": 0.5},
        {"name": "lgbm", "path": "./data/models/test_lgbm_ensemble.pkl", "weight": 0.5},
    ])

    result = ensemble.predict(X[0])
    print(f"  Ensemble prediction: probability={result['probability']:.3f}")
    print(f"  Individual: {result['individual_predictions']}")
    print("  PASS: EnsembleModel works")


if __name__ == "__main__":
    test_xgb_model()
    test_lgbm_model()
    test_ensemble()