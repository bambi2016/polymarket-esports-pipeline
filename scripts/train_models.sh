#!/bin/bash
# 模型训练脚本
# 用法: ./scripts/train_models.sh [game]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$SCRIPT_DIR"

if [ -d "venv" ]; then
    source venv/bin/activate
fi

GAME="${1:-all}"

echo "=== 模型训练 ==="
echo "Game: $GAME"
echo "Time: $(date)"
echo ""

python -c "
from src.models import ModelTrainer, XGBModel, LGBMModel
from src.utils.logger import logger

logger.info('training models', game='$GAME')

# TODO: 实现完整的模型训练管线
# 1. 从数据库加载历史比赛数据
# 2. 计算特征向量
# 3. 分割训练/验证/测试集
# 4. 训练 XGBoost 和 LightGBM 模型
# 5. 评估模型性能
# 6. 保存模型

logger.info('model training completed')
"