#!/bin/zsh
# dsh 开机自部署 + 自修复脚本
# 通过 launchd 守护运行，每 60s 巡检一次
# 日志: ~/.dsh/self-heal.log（可用 SELFHEAL_LOG 覆盖）
#
# 用法：
#   常驻   交给 launchd（KeepAlive），本脚本自带单实例锁，重复拉起会立即退出
#   手动   ./dsh-self-heal.sh --once    跑一轮巡检（含服务补齐 + E2E）
#   自检   ./dsh-self-heal.sh --lint    只读校验"判据里没有硬编码模型名"，可与守护并存
#   探测   ./dsh-self-heal.sh --probe   立即真打一次模型探测（无视当天已扫记录）
#
# 配置：网关地址与 API key 不放脚本里，放 ~/.dsh/env（chmod 600，不入库）：
#   TG_BASE="http://127.0.0.1:3000"
#   DSH_API_KEY="sk-..."
# 缺这个文件时退回 127.0.0.1:3000 + 空 key，E2E 会如实报鉴权失败。

set -o pipefail

DSH_HOME="${DSH_HOME:-$HOME/.dsh}"
LOG_FILE="${SELFHEAL_LOG:-$DSH_HOME/self-heal.log}"
LOCK_FILE="$DSH_HOME/self-heal.lock"
PROFILES_DIR="$DSH_HOME/profiles/web"
LAUNCH_AGENTS="$HOME/Library/LaunchAgents"

# 私有配置（网关地址 / API key）放在 $DSH_HOME/env，权限 600，不随仓库分发。
# 缺失时退回本机默认：127.0.0.1:3000 + 空 key —— E2E 会如实报鉴权失败，
# 而不是"读到空 key 却因为不校验而静默通过"。
if [ -r "$DSH_HOME/env" ]; then
  . "$DSH_HOME/env"
fi
TG_BASE="${TG_BASE:-http://127.0.0.1:3000}"
DSH_API_KEY="${DSH_API_KEY:-}"

EXPECTED_PKG_VERSION="0.2.1-rc.5"
CHECK_INTERVAL="${CHECK_INTERVAL:-60}"

# 本机 llama-server 泳道守护参数（见 check_local_lanes）
# SELFHEAL_LANE_STATE / SELFHEAL_LANE_STAMP 仅供测试覆盖，生产不需要设置。
LANE_STAMP="${SELFHEAL_LANE_STAMP:-$DSH_HOME/.lane-restart.stamp}"
LANE_STATE="${SELFHEAL_LANE_STATE:-$DSH_HOME/.lane-state}"
LANE_COOLDOWN_S="${SELFHEAL_LANE_COOLDOWN_S:-600}"   # 拉起失败后的冷却
LANE_MEM_LIMIT="${SELFHEAL_LANE_MEM_LIMIT:-80}"      # 内存已用百分比上限

# ============================================================
# 日志基础设施
# 必须定义在所有"早退分支"（--lint / --probe）之前：这两个分支只读网络或读自身，
# 不写 PID 锁，但同样要往日志里落结论。
# ============================================================
log() {
  local level="$1"; shift
  local ts
  ts=$(date '+%Y-%m-%d %H:%M:%S')
  echo "[$ts] [$level] $*" >> "$LOG_FILE"
}

info()  { log "INFO"  "$*"; }
warn()  { log "WARN"  "$*"; }
error() { log "ERROR" "$*"; }
fix()   { log "FIX"   "$*"; }

# ============================================================
# 自检：校验逻辑不得硬编码模型名（2026-11-22）
# 背景：verify_e2e 曾 grep "qwen3.5-122b"，模型下线后每轮失败，日志堆 3338 条假告警。
# 规则：verify_e2e 是"契约校验"，只能依赖稳定标识（auto / 配置声明的候选池），
#       不允许出现 qwen / gpt-oss / gemma 这类会随换代变化的字面量。
# 用法：dsh-self-heal.sh --lint   （只读，可与守护进程并存）
# 定义必须早于锁检查：该分支要在写锁之前退出，否则会覆盖运行中实例的 PID 文件。
# ============================================================
lint_contract() {
  local self="$1" fn body hits bad=0
  [ -f "$self" ] || { echo "LINT: 找不到脚本自身: $self"; return 1; }

  # 逐函数校验：凡是"拿模型名当判据"的函数都要覆盖，
  # 否则新增一个探测函数就等于新开一个硬编码温床。
  for fn in verify_e2e probe_models_daily; do
    body=$(sed -n "/^${fn}() {/,/^}/p" "$self")
    [ -n "$body" ] || { echo "LINT: 未找到 ${fn} 函数"; bad=1; continue; }

    # 过滤注释行（grep -n 输出形如 "12:  # ..."）；BSD grep 不认 \s，用 POSIX 类。
    hits=$(printf '%s\n' "$body" \
      | grep -nE '(qwen[0-9]|gpt-oss|gemma[0-9]|phi[0-9]|llama[0-9]|mistral[0-9])' \
      | grep -vE '^[0-9]+:[[:space:]]*#')

    if [ -n "$hits" ]; then
      echo "LINT: FAIL —— ${fn} 里出现硬编码模型名（应改读 config.json 的 auto_quality）:"
      printf '%s\n' "$hits" | sed 's/^/        /'
      bad=1
    fi
  done

  [ "$bad" -eq 0 ] || return 1
  echo "LINT: OK —— verify_e2e / probe_models_daily 只依赖稳定契约（auto + config.json 声明的候选池）"
  return 0
}

# --lint 在锁之前处理：只读自检，不与守护进程抢锁，也不写锁。
if [ "${1:-}" = "--lint" ]; then
  lint_contract "$0"
  exit $?
fi

# ============================================================
# 检查 8: 每日模型可用性探测（真打一次，不看名单）
# ------------------------------------------------------------
# 为什么要有：/v1/models 只证明"网关登记了这些 id"，不证明"后端真能出 token"。
#   MLX 进程 OOM、泳道 502、模型权重被换掉时，列表照样 200 —— 名单校验看不出来。
# 两层分工（都在，不互相替代）：
#   - verify_e2e：每 60s 扫一次列表 + 快照比对，负责"存在性"与"变化发现"；
#   - probe_models_daily：每天一次真打，负责"可用性"；同时把当日列表原样写进
#     报告（ids/count），这样每日留痕里既有名单也有可用性，可回溯"那天有哪些模型"。
# 频率：跨自然日触发一次，不用固定时刻。守护进程是 60s 轮询，机器休眠/重启会让
#   "凌晨 3 点"这类时刻漂移；日期戳是幂等的，睡醒后第一轮自动补扫。
# 范围：默认只探 config.json 的 auto_quality 候选（本地模型、免费）。
#   SELFHEAL_PROBE_ALL=1 才探 /v1/models 全量 —— 列表里有 nomic-embed-text 这类
#   embedding 模型和可能的计费云模型，无差别打 chat 会 400 或花钱。
# 不探 auto 别名：auto 请求会走分档并累加 RL bandit 的 arm 计数，每天一次等于
#   往真实使用统计里掺假样本；auto 是否可达已由 verify_e2e 的契约校验覆盖。
# 代价：网关 _min_max_tokens_for() 会把 max_tokens 抬到 1024/2048 下限，每次探测
#   占串行闸门 1~2s（122B 冷启动更久）。每天一次，可忽略。
# 失败不改 rc：探测曲线不该把主巡检判成"未通过"，只在日志里如实告警。
# ============================================================
probe_models_daily() {
  local force="${1:-0}" out line lvl msg
  export SELFHEAL_PROBE_FORCE="$force"
  export SELFHEAL_TG_BASE="$TG_BASE"
  export SELFHEAL_API_KEY="$DSH_API_KEY"

  out=$(/usr/bin/python3 - <<'PYEOF'
import json, os, sys, time, urllib.request, urllib.error

base = (os.environ.get("SELFHEAL_TG_BASE") or "").rstrip("/")
key = os.environ.get("SELFHEAL_API_KEY") or ""
force = (os.environ.get("SELFHEAL_PROBE_FORCE") or "") == "1"
today = time.strftime("%Y-%m-%d")

def path_of(env, default):
    return os.path.expanduser((os.environ.get(env) or "").strip() or default)

stamp_path = path_of("SELFHEAL_PROBE_STAMP", "~/.dsh/.probe-models.stamp")
report_path = path_of("SELFHEAL_PROBE_REPORT", "~/.dsh/.probe-models.json")

def out(lvl, msg):
    print("%s|%s" % (lvl, msg))

# ---- 幂等门：今天扫过就静默退出（零输出 = 零日志噪声）----
prev_stamp = ""
try:
    prev_stamp = open(stamp_path, encoding="utf-8").read().strip()
except Exception:
    pass
if (not force) and prev_stamp == today:
    raise SystemExit(0)

class ProbeErr(Exception):
    pass

def call(path, payload=None, timeout=120):
    headers = {"Authorization": "Bearer " + key}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:140].replace("\n", " ")
        except Exception:
            pass
        raise ProbeErr("HTTP %s %s" % (e.code, detail))
    except Exception as e:
        raise ProbeErr("%s: %s" % (type(e).__name__, str(e)[:100]))

try:
    st, body = call("/v1/models", timeout=20)
except ProbeErr as e:
    out("warn", "每日探测跳过（/v1/models 不可达）: %s" % e)
    raise SystemExit(0)

ids = [m.get("id") for m in body.get("data", []) if m.get("id")]
if not ids:
    out("warn", "每日探测跳过（/v1/models 返回空列表，网关在跑但没有可用模型）")
    raise SystemExit(0)

# ---- 探测范围：候选池来自配置，不写死 ----
pool, source = [], ""
override = (os.environ.get("SELFHEAL_CONFIG") or "").strip()
for p in ([override] if override else ["~/.ollama-token-gateway/config.json"]):
    try:
        cfg = json.load(open(os.path.expanduser(p)))
    except Exception:
        continue
    g = cfg.get("global", cfg) if isinstance(cfg, dict) else {}
    q = g.get("auto_quality") if isinstance(g, dict) else None
    source = p
    if isinstance(q, list):
        pool = q
    break

inject = (os.environ.get("SELFHEAL_PROBE_MODELS") or "").strip()
if inject:                                        # 测试钩子：指定名单
    targets = [x for x in inject.split(",") if x]
elif os.environ.get("SELFHEAL_PROBE_ALL") == "1":
    targets = ids
elif pool:
    # 池内取交集；若池与列表完全无交集，仍探池原样 —— 那正是配置指向了不存在的模型
    targets = [m for m in pool if m in ids] or list(pool)
else:
    targets = ["auto"] if "auto" in ids else ids[:3]

ok, fail, cost = [], [], 0.0
for m in targets:
    t0 = time.time()
    try:
        st, rsp = call("/v1/chat/completions", {
            "model": m,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8,
            "stream": False,
        })
        ch = rsp.get("choices") or []
        msg = (ch[0].get("message") or {}) if ch else {}
        text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
        fin = ch[0].get("finish_reason") if ch else None
        if st == 200 and ch and (text or fin):
            ok.append((m, time.time() - t0))
        else:
            fail.append((m, "HTTP %s 但无有效 choices/content" % st))
    except ProbeErr as e:
        fail.append((m, str(e)[:110]))
    cost += time.time() - t0

# ---- 与上次报告对比：状态变化才算事件，持续失败降级为 info ----
prev = None
try:
    prev = json.load(open(report_path, encoding="utf-8"))
except Exception:
    pass
first_run = not isinstance(prev, dict)
prev_fail = set(prev.get("fail") or []) if first_run is False else set()
cur_fail = set(m for m, _ in fail)

for m, why in fail:
    if first_run or m not in prev_fail:
        out("warn", "模型探测失败: %s（%s）" % (m, why))
    else:
        out("info", "模型仍不可用: %s（%s）" % (m, why))
for m in sorted(set(m for m, _ in ok) & prev_fail):
    out("info", "模型恢复可用: %s" % m)

if not fail:
    out("info", "每日模型探测通过: 列表 %d 个，候选 %d/%d 能出 token，总耗时 %.1fs（来源 %s）"
        % (len(ids), len(ok), len(targets), cost, source or "候选池"))
elif not ok:
    out("warn", "每日模型探测全部失败: 列表 %d 个仍可读，但候选 0/%d 能出 token（后端或泳道不可用）；确认修复后可手动 dsh-self-heal.sh --probe 重测"
        % (len(ids), len(targets)))
else:
    out("warn", "每日模型探测部分失败: 列表 %d 个，候选 %d/%d 能用，失败 %s（总耗时 %.1fs）"
        % (len(ids), len(ok), len(targets), [m for m, _ in fail], cost))

# ---- 落盘：report 供下次对比，stamp 保证当天不重复 ----
try:
    tmp = report_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   # 当日列表原样留痕：事后能回答"那天网关登记了哪些模型"，
                   # 不必去翻已被轮转掉的日志。
                   "count": len(ids),
                   "ids": sorted(ids),
                   "ok": [m for m, _ in ok],
                   "fail": [m for m, _ in fail],
                   "detail": {m: w for m, w in fail},
                   "targets": targets}, f, ensure_ascii=False)
    os.replace(tmp, report_path)
except Exception as e:
    out("warn", "探测报告写入失败（下次对比失效，判定不受影响）: %s" % str(e)[:60])
try:
    with open(stamp_path, "w", encoding="utf-8") as f:
        f.write(today + "\n")
except Exception as e:
    out("warn", "探测日期戳写入失败（今天会重复探测）: %s" % str(e)[:60])
PYEOF
)

  # 空输出 = 今天已扫过（幂等静默）。不当作失败。
  [ -z "$out" ] && return 0

  while IFS= read -r line; do
    [ -z "$line" ] && continue
    lvl="${line%%|*}"; msg="${line#*|}"
    case "$lvl" in
      info)  info  "$msg" ;;
      warn)  warn  "$msg" ;;
      error) error "$msg" ;;
    esac
  done <<< "$out"
  return 0
}

# --probe 在锁之前处理：只读网络 + 写自己的 stamp/report，不碰守护进程的 PID 锁，
# 也不跑全量巡检 —— 用于"今天已扫过但想立刻重测"。
if [ "${1:-}" = "--probe" ]; then
  probe_models_daily 1
  exit 0
fi

# 防止并发运行（macOS 兼容的 PID 文件锁）
LOCK_FILE="$DSH_HOME/self-heal.lock"
if [ -f "$LOCK_FILE" ]; then
  OLD_PID=$(cat "$LOCK_FILE" 2>/dev/null)
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WARN] 已有实例运行中 (PID=$OLD_PID)，退出" >> "$LOG_FILE"
    exit 0
  fi
fi
echo $$ > "$LOCK_FILE"
# 退出时清理锁
trap 'rm -f "$LOCK_FILE"' EXIT

# 颜色输出（日志文件中保留）—— log/info/warn/error/fix 已前移到文件顶部，
# 以便 --lint / --probe 这类不取锁的早退分支也能记日志。

# 轮转日志（超过 10MB）
rotate_log() {
  if [ -f "$LOG_FILE" ] && [ "$(stat -f%z "$LOG_FILE" 2>/dev/null)" -gt 10485760 ]; then
    mv "$LOG_FILE" "$LOG_FILE.1"
    info "日志轮转完成"
  fi
}

# ============================================================
# 检查 1: 禁用端口 3000 劫持服务 (port-forward / openclaw gateway)
# ============================================================
check_disable_port_hijackers() {
  local changed=0

  # port-forward
  if [ -f "$LAUNCH_AGENTS/com.rapid-mlx.port-forward.plist" ]; then
    launchctl unload "$LAUNCH_AGENTS/com.rapid-mlx.port-forward.plist" 2>/dev/null
    mv "$LAUNCH_AGENTS/com.rapid-mlx.port-forward.plist" \
       "$LAUNCH_AGENTS/com.rapid-mlx.port-forward.plist.disabled"
    fix "禁用 com.rapid-mlx.port-forward（防止劫持 3000 端口）"
    changed=1
  fi

  # openclaw gateway
  if [ -f "$LAUNCH_AGENTS/ai.openclaw.gateway.plist" ]; then
    launchctl unload "$LAUNCH_AGENTS/ai.openclaw.gateway.plist" 2>/dev/null
    mv "$LAUNCH_AGENTS/ai.openclaw.gateway.plist" \
       "$LAUNCH_AGENTS/ai.openclaw.gateway.plist.disabled"
    fix "禁用 ai.openclaw.gateway（防止劫持 3000 端口）"
    changed=1
  fi

  # 确保没有进程占用 3000 且不是 token-gateway（用完整命令行判断）
  local pid_3000
  pid_3000=$(lsof -nP -iTCP:3000 -sTCP:LISTEN -t 2>/dev/null | head -1)
  if [ -n "$pid_3000" ]; then
    local proc_cmd
    proc_cmd=$(ps -p "$pid_3000" -o command= 2>/dev/null | head -1)
    if echo "$proc_cmd" | grep -qv "token-gateway"; then
      warn "端口 3000 被非 token-gateway 进程占用: PID=$pid_3000 ($proc_cmd)，尝试终止"
      kill -9 "$pid_3000" 2>/dev/null
      sleep 2
      changed=1
    fi
  fi

  return $changed
}

# ============================================================
# 检查 2: dsh-web plist 不包含缺失的 hook require
# ============================================================
check_dsh_web_plist() {
  local plist="$LAUNCH_AGENTS/com.deepseek.dsh-web.plist"
  [ -f "$plist" ] || { warn "dsh-web plist 不存在"; return 0; }

  if grep -q "dsh-hook" "$plist" 2>/dev/null; then
    fix "dsh-web plist 包含 hook require，移除之"
    # 备份
    cp "$plist" "$plist.bak.$(date +%s)"
    # 移除包含 hook 的行及其后续关联行（--require 和 hook 路径）
    python3 - "$plist" <<'PYEOF'
import sys, re
p = sys.argv[1]
with open(p) as f:
    lines = f.readlines()
out = []
skip_next = False
for i, line in enumerate(lines):
    if skip_next:
        skip_next = False
        continue
    if 'dsh-hook' in line or 'hook4' in line:
        continue
    if '--require' in line:
        # 跳过 --require 行及其下一行（路径参数）
        skip_next = True
        continue
    out.append(line)
with open(p, 'w') as f:
    f.writelines(out)
PYEOF
    launchctl kickstart -k "gui/$(id -u)/com.deepseek.dsh-web" 2>/dev/null
    return 1
  fi
  return 0
}

# ============================================================
# 设置来源解析：0.1 用 settings.yaml；0.2 取消了该文件，
# 设置迁移为 profile 的 cordis.patch.yml 中的条目 config。
# ============================================================
settings_source() {
  if [ -f "$DSH_HOME/settings.yaml" ]; then
    echo "$DSH_HOME/settings.yaml"; return 0
  fi
  local patch="$PROFILES_DIR/cordis.patch.yml"
  if [ -f "$patch" ] && /usr/bin/grep -q "settings-migration-0.2" "$patch" 2>/dev/null; then
    echo "$patch"; return 0
  fi
  echo ""
  return 0
}

# ============================================================
# 检查 3: settings.yaml 使用 apiKeyEnv 而非 apiKey
# ⚠️ 已停用（2026-11-07，run_checks 里已注释）—— 本函数内含已下线模型名 qwen3.5-122b。
#    恢复前务必先把模型名改成从 config.json / /v1/models 推导，否则会重现"每轮假告警"。
# ============================================================
check_settings_yaml() {
  local settings; settings="$(settings_source)"
  if [ -z "$settings" ]; then
    warn "未找到设置来源：settings.yaml 缺失且 profile 无 0.2 迁移块"
    return 0
  fi

  # 0.2：条目式配置，只校验关键项存在性（apiKey 在第三方插件里是合法的，
  #      此处不做全局明文扫描，避免误报）
  if [ "$settings" = "$PROFILES_DIR/cordis.patch.yml" ]; then
    /usr/bin/grep -q "id: llm-pi-ai" "$settings" 2>/dev/null \
      || { warn "补丁层缺少 llm-pi-ai 条目（模型网关未配置）"; return 0; }
    /usr/bin/grep -q "apiKeyEnv:" "$settings" 2>/dev/null \
      || { warn "llm-pi-ai 未使用 apiKeyEnv（密钥可能明文写入）"; return 0; }
    return 0
  fi

  # 检查 local provider 下是否有直接的 apiKey 值
  if python3 - "$settings" <<'PYEOF' 2>/dev/null
import sys
p = sys.argv[1]
with open(p) as f:
    content = f.read()
import re
# 匹配 local: 段落下的 apiKey: （非 apiKeyEnv）
# 简单检测：如果有 apiKey: sk- 但没有 apiKeyEnv
if 'apiKey: sk-' in content and 'apiKeyEnv:' not in content:
    sys.exit(1)
sys.exit(0)
PYEOF
  then
    return 0
  fi

  fix "settings.yaml 使用 apiKey 而非 apiKeyEnv，修复中"
  cp "$settings" "$settings.bak.$(date +%s)"
  export SELFHEAL_TG_BASE="$TG_BASE"
  python3 - "$settings" <<'PYEOF'
import sys, re
p = sys.argv[1]
with open(p) as f:
    lines = f.readlines()

in_local = False
out = []
for line in lines:
    stripped = line.strip()
    # 检测 provider local 段落
    if re.match(r'^\s+local:\s*$', line):
        in_local = True
    elif in_local and re.match(r'^\s{4}\w', line) and not line.startswith('      '):
        # 离开 local 段落（同级或更高级别的 key）
        in_local = False

    if in_local and re.match(r'^\s+apiKey:\s+sk-', line):
        indent = line[:len(line) - len(line.lstrip())]
        out.append(f"{indent}apiKeyEnv: LOCAL_API_KEY\n")
    else:
        out.append(line)

with open(p, 'w') as f:
    f.writelines(out)
PYEOF
  return 1
}

# ============================================================
# 检查 3b: settings.yaml context window / maxTokens 配置
# ============================================================
check_context_config() {
  local settings; settings="$(settings_source)"
  if [ -z "$settings" ]; then
    warn "未找到设置来源：settings.yaml 缺失且 profile 无 0.2 迁移块"
    return 0
  fi

  # 0.2：只体检不自动改写（补丁层结构复杂，自动插入风险高于收益）
  if [ "$settings" = "$PROFILES_DIR/cordis.patch.yml" ]; then
    local ok=1 kv
    for kv in "defaultContextWindow: 262144" "defaultMaxTokens: 32768" "contextWindow: 262144" "maxTokens: 32768"; do
      /usr/bin/grep -q "$kv" "$settings" 2>/dev/null || ok=0
    done
    [ "$ok" -eq 1 ] || warn "0.2 补丁层 context 配置不完整，请核对 llm-pi-ai 条目"
    return 0
  fi

  local need_fix=0

  # 检查 provider 级别是否有 defaultContextWindow 和 defaultMaxTokens
  if ! grep -q "defaultContextWindow: 262144" "$settings" 2>/dev/null; then
    need_fix=1
  fi
  if ! grep -q "defaultMaxTokens: 32768" "$settings" 2>/dev/null; then
    need_fix=1
  fi

  # 检查模型级别是否有 contextWindow 和 maxTokens
  if ! grep -q "contextWindow: 262144" "$settings" 2>/dev/null; then
    need_fix=1
  fi
  if ! grep -q "maxTokens: 32768" "$settings" 2>/dev/null; then
    need_fix=1
  fi

  if [ "$need_fix" -eq 0 ]; then
    return 0
  fi

  fix "settings.yaml context 配置不完整，补充 contextWindow/maxTokens"
  cp "$settings" "$settings.bak.$(date +%s)"
  python3 - "$settings" <<'PYEOF'
import sys, re, os
p = sys.argv[1]
# 网关地址从环境取，不写死私有域名（该函数已停用，保留仅供回退参考）。
base = (os.environ.get("SELFHEAL_TG_BASE") or "http://127.0.0.1:3000").rstrip("/")
url_line = "      baseURL: " + base + "/v1\n"
with open(p) as f:
    lines = f.readlines()

out = []
in_local = False
in_models = False
model_has_ctx = False
model_has_max = False
provider_has_ctx = False
provider_has_max = False

for i, line in enumerate(lines):
    stripped = line.strip()

    # 检测进入 local provider 段落
    if re.match(r'^\s+local:\s*$', line):
        in_local = True
        in_models = False
    elif in_local and re.match(r'^\s{4}[a-zA-Z]', line) and not line.startswith('      '):
        in_local = False
        in_models = False

    # 在 local 段落内，检查 models 数组
    if in_local and stripped == 'models:':
        in_models = True

    out.append(line)

    # 在 baseURL 行后插入 provider 级别的 context 配置（如果缺失）
    if in_local and 'baseURL:' in line and not provider_has_ctx:
        indent = '      '  # 6 spaces for provider-level keys
        # 检查后续是否已有配置
        rest = ''.join(lines[i+1:])
        if 'defaultContextWindow' not in rest.split('permission:')[0] if 'permission:' in rest else 'defaultContextWindow' not in rest:
            pass

# 简化方案：直接用文本替换确保配置存在
with open(p) as f:
    content = f.read()

# provider 级别：在 baseURL 行后添加
if 'defaultContextWindow:' not in content:
    content = content.replace(
        url_line,
        url_line + '      defaultContextWindow: 262144\n      defaultMaxTokens: 32768\n'
    )
else:
    # 确保值正确
    content = re.sub(r'defaultContextWindow:\s*\d+', 'defaultContextWindow: 262144', content)
    content = re.sub(r'defaultMaxTokens:\s*\d+', 'defaultMaxTokens: 32768', content)

# 模型级别：在 qwen3.5-122b 的 name 行后添加
if 'contextWindow: 262144' not in content:
    content = content.replace(
        '          name: qwen3.5-122b\n',
        '          name: qwen3.5-122b\n          contextWindow: 262144\n          maxTokens: 32768\n'
    )
else:
    content = re.sub(r'contextWindow:\s*\d+', 'contextWindow: 262144', content)
    content = re.sub(r'maxTokens:\s*\d+', 'maxTokens: 32768', content)

with open(p, 'w') as f:
    f.write(content)
PYEOF
  return 1
}

# ============================================================
# 检查 4: profiles/web 包版本正确且已安装
# ⚠️ 已停用（2026-11-07，run_checks 里已注释）—— 内含写死的 EXPECTED_PKG_VERSION。
#    恢复前先确认该版本仍是目标版本，否则会把包反复"修"到错误版本。
# ============================================================
check_profiles_packages() {
  local pkg_json="$PROFILES_DIR/package.json"
  [ -f "$pkg_json" ] || { warn "profiles/web/package.json 不存在"; return 0; }

  # 检查版本是否需要更新
  local need_update=0
  if grep -q '"0.0.1-rc' "$pkg_json" 2>/dev/null; then
    need_update=1
  fi

  # 检查关键包是否存在且版本正确
  for pkg in dsh-tool-bash dsh-tool-web; do
    local installed="$(cat "$PROFILES_DIR/node_modules/@deepseek-ai/$pkg/package.json" 2>/dev/null \
      | python3 -c "import sys,json; print(json.load(sys.stdin).get('version',''))" 2>/dev/null)"
    if [ "$installed" != "$EXPECTED_PKG_VERSION" ]; then
      need_update=1
      break
    fi
  done

  if [ "$need_update" -eq 1 ]; then
    fix "profiles/web 包版本不正确，更新到 $EXPECTED_PKG_VERSION"
    cp "$pkg_json" "$pkg_json.bak.$(date +%s)"
    # 替换所有 deepseek-ai/dsh-* 版本为 EXPECTED_PKG_VERSION
    python3 - "$pkg_json" "$EXPECTED_PKG_VERSION" <<'PYEOF'
import sys, re
p, ver = sys.argv[1], sys.argv[2]
with open(p) as f:
    content = f.read()
# 替换 "@deepseek-ai/dsh-xxx": "0.0.1-rc.x" → 目标版本
content = re.sub(
    r'("@deepseek-ai/dsh-[a-z-]+":\s*)"[^"]*"',
    lambda m: f'{m.group(1)}"{ver}"',
    content
)
with open(p, 'w') as f:
    f.write(content)
PYEOF
    # 必须用 npm：pnpm 会把 npm 装的第三方插件移入 node_modules/.ignored，
    # 导致 26 个 plugin bundle 全部无法解析（2026-11-03 事故根因）。
    (cd "$PROFILES_DIR" && NODE_OPTIONS= /opt/homebrew/bin/npm install \
      --legacy-peer-deps --no-audit --no-fund >> "$LOG_FILE" 2>&1)
    # 重启 dsh-web 以加载新包
    launchctl kickstart -k "gui/$(id -u)/com.deepseek.dsh-web" 2>/dev/null
    return 1
  fi
  return 0
}

# ============================================================
# 检查 4b: 第三方插件的 0.2 兼容补丁（幂等）
# ============================================================
# 覆盖两类必须每次安装后重打的改动：
#   - memory 工具重名（0.2 tools 注册表拒绝同名）
#   - 0.1 客户端 API 残留引用（client-modules 严格解析）
check_plugin_patches() {
  local scripts_dir="$PROFILES_DIR/scripts"
  [ -d "$scripts_dir" ] || { warn "补丁目录不存在: $scripts_dir"; return 0; }

  local patched=0 s out name
  for s in "$scripts_dir"/patch-*.py; do
    [ -f "$s" ] || continue
    out=$(python3 "$s" 2>&1)
    if echo "$out" | /usr/bin/grep -q "CHANGED"; then
      name=$(basename "$s")
      echo "$out" | /usr/bin/grep "CHANGED" | while IFS= read -r line; do
        info "补丁生效 [$name]: ${line#CHANGED }"
      done
      patched=1
    fi
  done

  if [ "$patched" -eq 1 ]; then
    fix "第三方插件兼容补丁已应用，重启以生效"
    launchctl kickstart -k "gui/$(id -u)/com.deepseek.dsh-web" 2>/dev/null
    return 1
  fi
  return 0
}

# ============================================================
# 检查 5: 记忆化插件完整性检查
# ============================================================
check_memory_plugins() {
  local patch_yml="$PROFILES_DIR/cordis.patch.yml"
  [ -f "$patch_yml" ] || { warn "cordis.patch.yml 不存在"; return 0; }

  local changed=0

  # 以 package.json 的 bundle 列表为准，检查每个 bundle 是否可解析。
  # 硬编码包名会随版本演进失效（0.1 的 dsh-memory-vault / dsh-project-memory
  # 在 0.2 已换成 dsh-memento / @yolk_vat-y/dsh-project-memory）。
  local pkg_json="$PROFILES_DIR/package.json"
  if [ -f "$pkg_json" ]; then
    local missing
    missing=$(python3 - "$PROFILES_DIR" <<'PYEOF'
import json, os, sys
prof = sys.argv[1]
try:
    d = json.load(open(os.path.join(prof, 'package.json')))
except Exception:
    sys.exit(0)
bundles = (d.get('dsh') or {}).get('profile', {}).get('bundles', [])
miss = [b for b in bundles
        if not os.path.exists(os.path.join(prof, 'node_modules', b, 'package.json'))]
print('\n'.join(miss))
PYEOF
)
    if [ -n "$missing" ]; then
      while IFS= read -r line; do
        [ -n "$line" ] && { warn "bundle 无法解析: $line"; changed=1; }
      done <<< "$missing"
    fi
  fi

  # 检查存储目录是否存在
  local storage_dirs=(
    "$DSH_HOME/noema"
    "$DSH_HOME/living-memory"
    "$DSH_HOME/mneme"
    "$DSH_HOME/project-memory"
    "$DSH_HOME/light-memory"
    "$DSH_HOME/knowledge"
    "$DSH_HOME/dswm"
    "$DSH_HOME/persona-memory"
    "$DSH_HOME/memory-forget"
    "$DSH_HOME/argp"
  )

  for dir in "${storage_dirs[@]}"; do
    if [ ! -d "$dir" ]; then
      fix "创建记忆化存储目录: $dir"
      mkdir -p "$dir"
      changed=1
    fi
  done

  # （包声明检查已合并到上方基于 bundle 列表的可解析性校验）

  return $changed
}

# ============================================================
# 检查 6: 确保关键服务已加载并运行
# ============================================================
# 缺失 plist 的服务只提示一次（stamp 文件去重），避免每 60s 刷一行 WARN 掩盖真问题。
# 2026-11-22：com.mlx-vlm.qwen3.5-122b 与 com.rapid-mlx.watchdog 的 plist 早已不存在，
# 旧实现每轮各写一条 WARN，日志里累计 6678 条 —— 真正的问题反而被淹掉。
notice_once() {
  local key="$1"; shift
  local stampdir="$DSH_HOME/.notified"
  local stamp="$stampdir/$(echo "$key" | tr '/ .' '___')"
  mkdir -p "$stampdir" 2>/dev/null
  [ -f "$stamp" ] && return 0
  info "$*"
  touch "$stamp" 2>/dev/null
}

ensure_service() {
  local label="$1"
  local required="${2:-required}"      # required | optional
  local plist="$LAUNCH_AGENTS/${label}.plist"

  if [ ! -f "$plist" ]; then
    # 可选服务（plist 从未安装过 / 已下线）不算故障，不参与 changed 计数。
    if [ "$required" = "optional" ]; then
      notice_once "plist-missing-$label" "$label 未安装（plist 不存在），按可选服务跳过"
      return 0
    fi
    error "$label 的 plist 不存在（必需服务）: $plist"
    return 1
  fi

  local running
  running=$(launchctl list 2>/dev/null | grep -c "$label")
  if [ "$running" -eq 0 ]; then
    fix "加载服务 $label"
    launchctl load "$plist" 2>/dev/null
    sleep 3
    return 1
  fi

  # 检查是否有 PID（运行中）
  local pid
  pid=$(launchctl list 2>/dev/null | grep "$label" | awk '{print $1}')
  if [ "$pid" = "-" ]; then
    warn "$label 已加载但未运行（可能在启动中），等待..."
    sleep 5
    return 1
  fi
  return 0
}

check_services() {
  local changed=0
  # 2026-11-22：3000 改由 ~/.ollama-token-gateway/tools/supervisor.py 独占守护。
  # 原来这行 ensure_service 会在 job 被 bootout 后用 `launchctl load` 把它拉回来；
  # 而该 job 的环境变量是 launchd 缓存里的旧副本（本机 bootstrap 恒定 EIO，改 plist 不生效），
  # 一旦它抢先占住 3000，新泳道 mid/light 就会从 /v1/models 里消失 —— 症状是"模型明明部署了却 404"。
  # 两个 actor 只能留一个：留心跳可观测、日志可查的 supervisor。
  # 回退成 launchd 托管的方法：取消下面一行注释，并去掉 supervisor 的 GATEWAY 目标。
  # ensure_service "com.token-gateway.server" || changed=1
  # 2026-11-07：dsh 已迁移到官方桌面端（Electron + profiles/desktop）。
  # 若这里继续 ensure dsh-web，会把 3080 的 web 栈重新拉起并与桌面端形成双环境，
  # 因此显式停用；如需回退 web 形态，把下面一行的注释放开即可。
  # ensure_service "com.deepseek.dsh-web" || changed=1
  # 2026-11-22：这两个 label 的 plist 都已不在本机，标成 optional —— 缺失只提示一次，
  # 不再每轮写 WARN。若将来重新部署，把 plist 放回 ~/Library/LaunchAgents 即自动恢复托管；
  # 想让缺失变成硬错误，把 optional 改成 required。
  ensure_service "com.mlx-vlm.qwen3.5-122b" optional || changed=1
  ensure_service "com.rapid-mlx.watchdog" optional || changed=1

  # 检查 Tailscale 是否运行（GUI 应用）
  if ! pgrep -f "/Applications/Tailscale.app" >/dev/null 2>&1; then
    fix "启动 Tailscale"
    open -a Tailscale 2>/dev/null
    changed=1
  fi

  # 2026-11-23：停用 Docker Desktop 检查。本机只有一个 7 周前就 Exited 的 qdrant
  # 容器，网关栈（homebrew llama-server / gmlx / Ollama / MLX）完全不用 Docker；
  # 而 Docker Desktop 每次启动吃 8–16G 内存并重配 vmnet，会干扰 Tailscale 路由
  # （11-23 00:54 实测到一次 HTTP 000）。如需回退，放开下面 5 行。
  # if ! pgrep -f "Docker Desktop" >/dev/null 2>&1; then
  #   fix "启动 Docker Desktop"
  #   open -a Docker 2>/dev/null
  #   changed=1
  # fi

  return $changed
}

# ============================================================
# 检查 6b: 本机 llama-server 泳道（mid :11437 / light :11438 / qwen4 :11439）
# ------------------------------------------------------------
# 背景（2026-11-23）：系统 00:52 重启后这两条泳道没有恢复，静默缺位 19.5 小时。
#   supervisor 的目标只有 8090 / 11436 / 3000，也没有 launchd job —— 它们是
#   start-local-lanes.py 手工起的，进程一退就没人管；而 /v1/models 仍静态登记
#   这两个模型名，verify_e2e 于是每轮都报"通过"，实际请求是 502。
# 判据：TCP 可连（HTTP 返回任意码都算活；llama-server 根路径 GET 回 415）。
#   只探端口，不发推理请求 —— 不占串行闸门、不触发模型加载。
# 两条护栏：
#   · 冷却（默认 10 分钟）：30B 加载吃约 14G，失败重试不能每 60s 一次；
#   · 内存水位（默认已用 ≥80% 不动手）：重启根因未查证，压力下再加载等于加码。
# 稳态零输出，只在状态变化时出声（与模型快照同一原则）。
# ============================================================
check_local_lanes() {
  local lane port code bad="" state prev now last free_pct used_pct

  for lane in mid:11437 light:11438 qwen4:11439; do
    port="${lane#*:}"
    # --noproxy 必加：本机代理会拦 127.0.0.1 并回 502，让死端口看起来像活的。
    code=$(curl -s -o /dev/null -w "%{http_code}" --noproxy '*' \
      --connect-timeout 2 --max-time 3 "http://127.0.0.1:$port/" 2>/dev/null)
    [ "$code" = "000" ] && bad="$bad ${lane%%:*}"
  done

  if [ -z "$bad" ]; then state="ok"; else state="bad"; fi

  # 状态变化才出声：恢复给 info，失联给 warn
  prev=""
  [ -f "$LANE_STATE" ] && prev=$(cat "$LANE_STATE" 2>/dev/null)
  if [ "$state" != "$prev" ]; then
    case "$state" in
      ok)  [ -n "$prev" ] && info "本机泳道已恢复监听: mid :11437 / light :11438 / qwen4 :11439" ;;
      bad) warn "本机泳道未监听:$bad（/v1/models 仍会列出模型名，实际请求 502）" ;;
    esac
    printf '%s\n' "$state" > "$LANE_STATE" 2>/dev/null \
      || warn "泳道状态文件写入失败（下轮会重复告警）: $LANE_STATE"
  fi

  [ "$state" = "ok" ] && return 0

  # 护栏一：冷却
  now=$(date +%s); last=0
  [ -f "$LANE_STAMP" ] && last=$(cat "$LANE_STAMP" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now - last)) -lt "$LANE_COOLDOWN_S" ]; then
    info "跳过泳道拉起：距上次尝试 $(( (now - last) / 60 )) 分钟（冷却 $((LANE_COOLDOWN_S / 60)) 分钟）"
    return 0
  fi

  # 护栏二：内存水位
  free_pct=$(memory_pressure 2>/dev/null \
    | awk -F': ' '/System-wide memory free percentage/{gsub(/%/,"",$2); print $2}' \
    | tr -d ' ' | head -1)
  if [ -n "$free_pct" ]; then
    used_pct=$((100 - free_pct))
    if [ "$used_pct" -ge "$LANE_MEM_LIMIT" ]; then
      warn "暂不拉起泳道：内存已用 ${used_pct}%（阈值 ${LANE_MEM_LIMIT}%），避免压力下再加载 14G"
      return 0
    fi
  fi

  fix "拉起本机泳道:$bad（start-local-lanes.py）"
  date +%s > "$LANE_STAMP" 2>/dev/null \
    || warn "泳道冷却戳写入失败（可能重复拉起）: $LANE_STAMP"
  if /usr/bin/python3 "$HOME/.ollama-token-gateway/tools/start-local-lanes.py" \
       >> "$DSH_HOME/lane-start.log" 2>&1; then
    info "本机泳道拉起完成（日志: $DSH_HOME/lane-start.log）"
  else
    error "本机泳道拉起失败，见 $DSH_HOME/lane-start.log"
  fi
  return 0
}

# ============================================================
# 检查 7: 端到端 API 验证
# ============================================================
verify_e2e() {
  # 检查 token-gateway health
  local code
  code=$(curl -sS -o /dev/null -w "%{http_code}" --connect-timeout 5 --max-time 15 "$TG_BASE/health" 2>/dev/null)
  if [ "$code" != "200" ]; then
    # 2026-11-22：不再 `launchctl kickstart` —— 3000 的 job 已移除，重启归 supervisor
    # （它每 10s 探一次，连续 3 次失败后按 start-gateway.py 拉起）。这里只报告。
    error "token-gateway health 检查失败: HTTP $code（重启交给 supervisor，不再用 launchctl kickstart）"
    return 1
  fi

  # 2026-11-22：断言不再绑定具体模型名，并把"扫描"与"判断"分成两件事：
  #   - 每轮都扫 /v1/models（扫描只回答"现在有什么"，无法自证对不对）；
  #   - 期望值来自 config.json 的 auto_quality（判断"这些是不是我要的"）；
  #   - 列表与上一轮快照比对，只在集合变化时输出（扫描负责"发现变了什么"，
  #     配置只负责"这个变化要不要紧"）—— 这样模型换代时会明确报一条，
  #     而不是每轮拿一份可能过期的名单反复喊。
  local body out rc=1 saw=0 line lvl msg
  body=$(curl -sS -H "Authorization: Bearer $DSH_API_KEY" --connect-timeout 5 --max-time 20 \
    "$TG_BASE/v1/models" 2>/dev/null)
  out=$(printf '%s' "$body" | /usr/bin/python3 -c '
import json, os, sys, time

changes, summary, rc = [], "", 0

def emit(lst, lvl, msg):
    lst.append("%s|%s" % (lvl, msg))

try:
    ids = [m.get("id") for m in json.loads(sys.stdin.read()).get("data", []) if m.get("id")]
except Exception as e:
    print("RC|1"); print("error|/v1/models 不可解析: %s" % str(e)[:80]); raise SystemExit(0)
if not ids:
    print("RC|1"); print("error|/v1/models 返回空列表（网关在跑但没有可用模型）"); raise SystemExit(0)

pool, source, has_key = [], "", False
# SELFHEAL_CONFIG 仅供测试覆盖（模拟"配置漂移"分支），生产不需要设置。
# 显式给出时不回退到生产配置 —— 否则"被测配置读不到"会被默认配置掩盖成假通过。
override = (os.environ.get("SELFHEAL_CONFIG") or "").strip()
paths = [override] if override else ["~/.ollama-token-gateway/config.json"]
for p in paths:
    try:
        cfg = json.load(open(os.path.expanduser(p)))
    except Exception:
        continue
    g = cfg.get("global", cfg) if isinstance(cfg, dict) else {}
    q = g.get("auto_quality") if isinstance(g, dict) else None
    source = p
    if isinstance(q, list):
        pool, has_key = q, True      # 可读即采信，哪怕为空（空要报 warn，不静默回退）
    break

has_auto = "auto" in ids
hit = [m for m in pool if m in ids]
missing = [m for m in pool if m not in ids]
shown = ", ".join(ids[:8]) + (" …" if len(ids) > 8 else "")

# ---- 快照对比：只在集合变化的那一轮输出，稳态零噪声 ----
snap = (os.environ.get("SELFHEAL_SNAPSHOT") or "").strip() or os.path.expanduser("~/.dsh/.model-snapshot.json")
cur = sorted(ids)
prev = None
try:
    prev = json.load(open(snap))
except Exception:
    pass

if isinstance(prev, dict) and isinstance(prev.get("ids"), list) and prev["ids"]:
    old = prev["ids"]
    for m in [x for x in old if x not in cur]:
        if m in pool:
            emit(changes, "warn", "模型已下线且仍在 auto_quality 里: %s（配置漂移，请更新 config.json）" % m)
        else:
            emit(changes, "info", "模型已下线: %s（不在 auto_quality，不影响分档）" % m)
    for m in [x for x in cur if x not in old]:
        if m in pool:
            emit(changes, "info", "模型已恢复上线: %s（在 auto_quality 中，分档可再次命中）" % m)
        else:
            emit(changes, "info", "发现新模型: %s（不在 auto_quality，需要参与分档就手动加入）" % m)

# 集合变化或首次才写盘，避免每轮 IO；写失败不影响判定，只提示。
if (not isinstance(prev, dict)) or prev.get("ids") != cur:
    try:
        tmp = snap + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "ids": cur}, f, ensure_ascii=False)
        os.replace(tmp, snap)
    except Exception as e:
        emit(changes, "warn", "模型快照写入失败（判定不受影响）: %s" % str(e)[:60])

# ---- 结论 ----
# 注意：missing 是"持续性状态"，不能每轮都报 warn（那就是另一种刷屏）。
# 事件性的告警交给上面的快照对比（只在模型刚消失的那一轮出 warn）；
# 这里稳态一律 info，只如实给出命中比例，避免"警告挂一整天"。
if not has_auto:
    rc, summary = 1, "error|auto 别名缺失（网关入口契约），实际列表=[%s]" % shown
elif pool and not hit:
    rc, summary = 1, "error|auto_quality 声明的候选全都不在列表: %s；实际=[%s]" % (pool, shown)
elif missing:
    rc, summary = 0, "info|端到端通过但 auto_quality 未全命中: %d/%d，缺 %s（已知配置漂移，换代后请更新 config.json）；实际=[%s]" % (len(hit), len(pool), missing, shown)
elif pool:
    rc, summary = 0, "info|端到端验证通过: 网关 200，模型 %d 个，auto✓，auto_quality 命中 %d/%d（%s）" % (len(ids), len(hit), len(pool), source)
elif has_key:
    rc, summary = 0, "info|端到端通过: 网关 200，模型 %d 个，auto✓（auto_quality 为空，分档无候选约束）" % len(ids)
else:
    rc, summary = 0, "warn|端到端通过但无法校验候选: %s（本轮跳过配置校验）" % (("%s 缺 auto_quality" % source) if source else "未读到 config.json")

print("RC|%d" % rc)
print(summary)
for c in changes:
    print(c)
' 2>/dev/null)

  if [ -z "$out" ]; then
    error "端到端验证失败: /v1/models 校验脚本无输出"
    return 1
  fi
  # 逐行解析：RC 行给退出码，info/warn/error 行直接进日志（结论在前，变化明细在后）。
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    lvl="${line%%|*}"; msg="${line#*|}"
    case "$lvl" in
      RC)    rc="$msg" ;;
      info)  info  "$msg"; saw=1 ;;
      warn)  warn  "$msg"; saw=1 ;;
      error) error "$msg"; saw=1 ;;
    esac
  done <<< "$out"
  if [ "$saw" -eq 0 ]; then
    error "端到端验证失败: 校验脚本只回了退出码，没有可读结论"
    return 1
  fi
  [ "$rc" = "0" ]
}

# ============================================================
# 主巡检循环
# ============================================================
run_checks() {
  rotate_log
  info "========== 开始巡检 =========="

  local total_changes=0

  check_disable_port_hijackers || total_changes=$((total_changes + 1))
  # 2026-11-07：dsh 已迁移到官方桌面端，以下 6 项全部只服务于 profiles/web（3080 那套）。
  # 继续运行会在 web profile 里跑 npm install / patch-*.py，从而重建 node_modules，
  # 而桌面端 desktop/node_modules 的 30 个软链正指向 web/node_modules/.pnpm —— 会把桌面端一起弄坏。
  # 如需回退 web 形态，取消以下 6 行注释即可。
  # check_dsh_web_plist || total_changes=$((total_changes + 1))
  # check_settings_yaml || total_changes=$((total_changes + 1))
  # check_context_config || total_changes=$((total_changes + 1))
  # check_profiles_packages || total_changes=$((total_changes + 1))
  # check_plugin_patches || total_changes=$((total_changes + 1))
  # check_memory_plugins || total_changes=$((total_changes + 1))
  check_services || total_changes=$((total_changes + 1))
  # 本机泳道：每轮 TCP 探活（毫秒级），失联时按冷却 + 内存护栏拉起。
  check_local_lanes

  # 等待服务启动
  sleep 3

  if verify_e2e; then
    info "========== 巡检完成（修复 $total_changes 项，E2E 通过）=========="
  else
    warn "========== 巡检完成（修复 $total_changes 项，E2E 未通过，下轮重试）=========="
  fi

  # 每天一次的真打探测：跨自然日才真正发请求，同日其余轮次静默返回。
  # 放在 E2E 之后——先确认网关入口活着，再逐个验证后端真能出 token。
  probe_models_daily
}

# 支持 --once 参数只运行一次（调试用）
if [ "${1:-}" = "--once" ]; then
  run_checks
  exit 0
fi

# 启动时自检一次：校验逻辑一旦退回硬编码，日志里立刻有据可查（不进循环，避免每轮刷屏）。
# 细节写进日志文件 —— 守护模式下 stdout 可能被 launchd 丢弃。
if ! _lint_out=$(lint_contract "$0" 2>&1); then
  error "契约自检未通过（verify_e2e 可能又写死了模型名）"
  printf '%s\n' "$_lint_out" | while read -r _l; do error "  $_l"; done
fi

# 守护模式：先立即跑一次，然后循环
run_checks
while true; do
  sleep "$CHECK_INTERVAL"
  run_checks
done
