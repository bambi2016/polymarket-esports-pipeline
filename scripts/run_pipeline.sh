#!/bin/bash
# Polymarket 电竞赛事数据管线启动脚本
# 用法: ./scripts/run_pipeline.sh [mode]
# export TACHIO_API_KEY=ac3c3e58f37eea0052c0f35766146386cc383b06594457510411b1d2e3b1ffe4
# export PANDASCORE_API_KEY=Q5ztpEGysVJUx2vz6MFXNhmmP0kSUAoH9NUWgVNOt1GEuWXV8rE
# source ~/.zshrc
# python -m scripts.collect_data --all

# cd /Users/bambi/Documents/ChatGPT/赚钱/polymarket-esports-pipeline && python -m scripts.collect_data --all

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$SCRIPT_DIR"

# 检查虚拟环境
if [ -d "venv" ]; then
    source venv/bin/activate
fi

# 检查环境变量
if [ -z "$TACHIO_API_KEY" ]; then
    echo "WARNING: TACHIO_API_KEY not set. Tachio Sports API will not work."
fi
if [ -z "$PANDASCORE_API_KEY" ]; then
    echo "WARNING: PANDASCORE_API_KEY not set. PandaScore API will not work."
fi

MODE="${1:-full}"

echo "=== Polymarket Esports Pipeline ==="
echo "Mode: $MODE"
echo "Time: $(date)"
echo ""

python src/main.py --mode "$MODE"