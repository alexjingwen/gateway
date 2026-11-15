#!/bin/bash
# Ollama Token Gateway - 自动维护脚本
# 功能：健康检查、自动重启、日志轮转、用量备份
# 用法：手动执行，或由 launchd/cron 定期调用

set -euo pipefail

GATEWAY_DIR="$HOME/.ollama-token-gateway"
LOG_DIR="$GATEWAY_DIR/logs"
USAGE_LOG="$LOG_DIR/usage.jsonl"
BACKUP_DIR="$LOG_DIR/backup"
GW_HOST="127.0.0.1"
GW_PORT="3000"
LAUNCHD_LABEL="com.token-gateway.server"
MAX_LOG_MB=100

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log_msg() { echo "[$(ts)] $1"; }

mkdir -p "$BACKUP_DIR"

echo ""
echo "=========================================================="
echo " Ollama Token Gateway 自动维护脚本"
echo " 运行时间: $(ts)"
echo "=========================================================="
echo ""

# ===== 1. 健康检查 =====
echo "【1/5】健康检查..."
HEALTH=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://${GW_HOST}:${GW_PORT}/health" 2>/dev/null || echo "000")
if [ "$HEALTH" = "200" ]; then
    log_msg "✅ 网关服务正常 (HTTP 200)"
else
    log_msg "⚠️  网关服务异常 (HTTP $HEALTH)，尝试重启..."
    # 网关由 launchd 托管（com.token-gateway.server，KeepAlive Crashed，死亡约 10s 自动拉起）。
    # 这里若再手工跑 start-gateway.py，会**多起一个进程抢同一个端口** ——
    # 实测症状：日志里的 "❌ 端口 3000 被占用"，以及启动脚本报的 pid 与真实监听者不一致。
    # 正确做法是让 launchd 重起它：kickstart -k = 杀掉再拉起，仍走同一份 job 配置。
    if launchctl print "gui/$(id -u)/${LAUNCHD_LABEL}" >/dev/null 2>&1; then
        launchctl kickstart -k "gui/$(id -u)/${LAUNCHD_LABEL}" >>"$LOG_DIR/maintain-restart.log" 2>&1 || true
    else
        # 没被 launchd 托管时才手工起（此时不存在第二个 actor）
        /opt/homebrew/bin/python3 "$GATEWAY_DIR/tools/start-gateway.py" >>"$LOG_DIR/maintain-restart.log" 2>&1 || true
    fi
    HEALTH2=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://${GW_HOST}:${GW_PORT}/health" 2>/dev/null || echo "000")
    if [ "$HEALTH2" = "200" ]; then
        log_msg "✅ 重启后网关已恢复"
    else
        log_msg "❌ 重启后仍不可用，请检查 launchctl 日志"
    fi
fi

# ===== 1b. 看门狗自己的心跳 =====
# 8090 与 11436 由 tools/supervisor.py 独占守护（它是唯一 actor）。
# 它自己没被 launchd 托管：本机 launchctl bootstrap/load 对新 job 一律返回 EIO
# （老 job 不受影响，所以网关还能被 launchd 守着）。于是用这个每 30min 跑一次的任务
# 做外层兜底 —— 粒度是 30min，属于"能恢复"而非"秒级恢复"，但不再是无人在管。
/opt/homebrew/bin/python3 "$GATEWAY_DIR/tools/supervisor.py" --ensure >>"$LOG_DIR/maintain-restart.log" 2>&1 || true

# ===== 2. 检查 Ollama 上游 =====
echo ""
echo "【2/5】Ollama 上游检查..."
OLLAMA_HEALTH=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:11434/api/tags" 2>/dev/null || echo "000")
if [ "$OLLAMA_HEALTH" = "200" ]; then
    MODEL_COUNT=$(curl -s "http://127.0.0.1:11434/v1/models" --max-time 5 | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null || echo "?")
    log_msg "✅ Ollama 上游正常 (${MODEL_COUNT} models)"
else
    log_msg "⚠️  Ollama 不可用 (HTTP $OLLAMA_HEALTH)，网关将返回 502 给调用方"
fi

# ===== 2b. 泳道实例（:11436） =====
# 网关的 gptoss 泳道指向这个**专属** Ollama 实例（NUM_PARALLEL=2，一条泳道两个槽）。
# 它由 tools/start-ollama-lane.py 启动；这里只做"掉了就拉起来"。
# 为什么单独一个：系统那个 :11434 由 Ollama.app 托管，没有可靠的写环境变量位置，
# 重启还会掐掉用户自己的会话。
LANE_HEALTH=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 "http://127.0.0.1:11436/api/version" 2>/dev/null || echo "000")
if [ "$LANE_HEALTH" = "200" ]; then
    PAR=$(curl -s "http://127.0.0.1:11436/api/ps" --max-time 3 | python3 -c "import sys,json; print(len(json.load(sys.stdin).get('models',[])))" 2>/dev/null || echo "?")
    log_msg "✅ 泳道实例 :11436 正常（驻留 ${PAR} 个模型）"
else
    log_msg "⚠️  泳道实例 :11436 不可用 (HTTP $LANE_HEALTH)，尝试拉起..."
    if python3 "$GATEWAY_DIR/tools/start-ollama-lane.py" >>"$LOG_DIR/maintain-restart.log" 2>&1; then
        log_msg "✅ 泳道实例已拉起"
    else
        log_msg "❌ 泳道实例拉起失败，看 $LOG_DIR/maintain-restart.log（gptoss 泳道会连续失败后自动隔离 60s）"
    fi
fi

# ===== 3. 日志轮转 =====
echo ""
echo "【3/5】日志轮转..."
if [ -f "$USAGE_LOG" ]; then
    SIZE_KB=$(du -sk "$USAGE_LOG" 2>/dev/null | awk '{print $1}' || echo 0)
    SIZE_MB=$((SIZE_KB / 1024))
    if [ "$SIZE_MB" -ge "$MAX_LOG_MB" ]; then
        TS=$(date '+%Y%m%d-%H%M%S')
        BACKUP_FILE="$BACKUP_DIR/usage-${TS}.jsonl.bz2"
        log_msg "📦 用量日志 ${SIZE_MB}MB ≥ ${MAX_LOG_MB}MB，压缩备份..."
        bzip2 -c "$USAGE_LOG" > "$BACKUP_FILE"
        > "$USAGE_LOG"  # 清空当前日志
        BACKUP_SIZE=$(du -sh "$BACKUP_FILE" 2>/dev/null | awk '{print $1}')
        log_msg "✅ 已备份: $BACKUP_FILE ($BACKUP_SIZE)"
    else
        log_msg "📊 用量日志 ${SIZE_MB}MB / ${MAX_LOG_MB}MB，无需轮转"
    fi
else
    log_msg "ℹ️ 用量日志不存在，跳过轮转"
fi

# ===== 4. 用量报告 =====
echo ""
echo "【4/5】用量日报汇总..."
if [ -f "$USAGE_LOG" ]; then
    TODAY=$(date '+%Y-%m-%d')
    REPORT=$(python3 << PYEOF
import json
from pathlib import Path
from collections import defaultdict
f = Path("$USAGE_LOG")
today = "$TODAY"
daily = defaultdict(lambda: {"total":0,"prompt":0,"completion":0,"reqs":0})
per_key = defaultdict(lambda: defaultdict(int))
if f.exists():
    for line in f.read_text().splitlines():
        try:
            r = json.loads(line)
            if r.get("date") == today:
                k = r.get("api_key","unknown")
                daily[k]["total"] += r.get("total_tokens",0)
                daily[k]["prompt"] += r.get("prompt_tokens",0)
                daily[k]["completion"] += r.get("completion_tokens",0)
                daily[k]["reqs"] += 1
        except: pass
    for k,v in daily.items():
        print(f"  Key {k}: {v['reqs']} 次请求, {v['total']:,} tokens (P:{v['prompt']} + C:{v['completion']})")
if not daily:
    print("  今日暂无调用记录")
PYEOF
)
    echo "📅 今日 ($TODAY):"
    echo "$REPORT"
fi

# ===== 5. 清理 7 天前的备份 =====
echo ""
echo "【5/5】清理旧备份..."
CLEANED_COUNT=$(find "$BACKUP_DIR" -name "*.jsonl.bz2" -mtime +7 -type f -print -delete 2>/dev/null | wc -l | tr -d ' ')
if [ "$CLEANED_COUNT" -gt 0 ]; then
    log_msg "🧹 已清理 ${CLEANED_COUNT} 个 7 天前的备份"
else
    log_msg "ℹ️ 无需清理（7 天内无过期备份）"
fi

echo ""
echo "=========================================================="
echo " 维护完成 @ $(ts)"
echo "=========================================================="
echo ""
