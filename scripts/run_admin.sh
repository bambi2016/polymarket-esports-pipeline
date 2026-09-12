#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
# Polymarket 电竞数据 — Web 后台管理系统启停脚本
# 用法:
#   ./scripts/run_admin.sh start         启动服务（后台）
#   ./scripts/run_admin.sh stop          停止服务
#   ./scripts/run_admin.sh restart       重启服务
#   ./scripts/run_admin.sh status        查看状态
#   ./scripts/run_admin.sh logs          查看日志
# ─────────────────────────────────────────────────────────────
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_MODULE="webapp.main:app"
PID_FILE="${PROJECT_DIR}/.admin.pid"
LOG_FILE="${PROJECT_DIR}/logs/admin.log"
PORT="${ADMIN_PORT:-8000}"
HOST="${ADMIN_HOST:-127.0.0.1}"

mkdir -p "$(dirname "$LOG_FILE")"

# ── 检查 Python 是否可用 ──
PYTHON=""
for cmd in python3 python; do
    if command -v "$cmd" &>/dev/null; then
        PYTHON="$cmd"
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "[ERROR] 未找到 Python 3"
    exit 1
fi

# ── 检查依赖 ──
if ! $PYTHON -c "import fastapi, uvicorn, jinja2" 2>/dev/null; then
    echo "[INFO] 安装 Web 依赖..."
    cd "$PROJECT_DIR" && $PYTHON -m pip install -r requirements-web.txt --break-system-packages
fi

# ── 确保环境变量载入 ──
if [ -f "${PROJECT_DIR}/.env" ]; then
    set -a
    source "${PROJECT_DIR}/.env"
    set +a
fi

start_service() {
    if [ -f "$PID_FILE" ]; then
        local pid
        pid=$(cat "$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "[INFO] 服务已在运行 (PID $pid)"
            return 0
        fi
        echo "[WARN] 发现残留 PID 文件，清理..."
        rm -f "$PID_FILE"
    fi

    echo "[INFO] 启动 Web 后台服务..."
    cd "$PROJECT_DIR"
    nohup $PYTHON -m uvicorn "$APP_MODULE" \
        --host "$HOST" \
        --port "$PORT" \
        --log-level info \
        >> "$LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$PID_FILE"
    echo "[OK] 服务已启动 (PID $pid, 端口 $PORT)"
    echo "     访问地址: http://${HOST}:${PORT}/dashboard"
    echo "     日志文件: ${LOG_FILE}"
}

stop_service() {
    if [ ! -f "$PID_FILE" ]; then
        echo "[INFO] 服务未运行"
        return 0
    fi
    local pid
    pid=$(cat "$PID_FILE")
    echo "[INFO] 停止服务 (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    # 等待优雅退出
    for i in $(seq 1 10); do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        sleep 0.5
    done
    # 强制 kill
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    echo "[OK] 服务已停止"
}

status_service() {
    if [ -f "$PID_FILE" ]; then
        local pid
        pid=$(cat "$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "[INFO] 服务运行中 (PID $pid, 端口 $PORT)"
            echo "     访问地址: http://${HOST}:${PORT}/dashboard"
            return 0
        fi
        echo "[INFO] 服务已停止 (残留 PID 文件)"
        return 1
    fi
    echo "[INFO] 服务未运行"
    return 1
}

logs_service() {
    if [ -f "$LOG_FILE" ]; then
        tail -f "$LOG_FILE"
    else
        echo "[INFO] 日志文件不存在"
    fi
}

case "${1:-help}" in
    start)
        start_service
        ;;
    stop)
        stop_service
        ;;
    restart)
        stop_service
        sleep 1
        start_service
        ;;
    status)
        status_service
        ;;
    logs)
        logs_service
        ;;
    *)
        echo "用法: $0 {start|stop|restart|status|logs}"
        exit 1
        ;;
esac