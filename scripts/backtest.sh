#!/bin/bash
# Polymarket 回测脚本
# 用法: ./scripts/backtest.sh [--threshold 0.70]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$SCRIPT_DIR"

if [ -d "venv" ]; then
    source venv/bin/activate
fi

echo "=== Polymarket 回测 ==="
echo "Time: $(date)"
echo ""

python3 scripts/backtest_esports_strategy.py "$@"
