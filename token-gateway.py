#!/usr/bin/env python3
"""
Ollama Token Gateway - 多设备 Token 服务网关
功能：
  ✅ API Key 鉴权（多 Key 管理）
  ✅ 每个 Key 独立 Token 额度限制（日/月限额）
  ✅ 全请求 Token 用量记录（JSONL 日志）
  ✅ 速率限流（QPS/并发限制）
  ✅ OpenAI 兼容格式，支持流式 SSE
  ✅ CORS + 局域网访问
  ✅ 健康检查接口
"""

import http.server
import http.client
import socket
import socketserver
import subprocess
import urllib.parse
import urllib.request
import urllib.error
import json
import math
import os
import re
import random
import itertools
import sys
import time
import traceback
import threading
import socket
import select
import signal
import ssl
import base64
import hashlib
import pathlib
import struct
import ctypes
import ctypes.util
from pathlib import Path
from collections import defaultdict, deque, OrderedDict
from typing import Any, Dict, List, Optional, Tuple


# ========= 上游一律直连，永不经过 HTTP_PROXY =========
# 网关的所有上游（Ollama / llama-server / mlx_vlm）都在本机。urllib 默认会读
# HTTP_PROXY / HTTPS_PROXY / ALL_PROXY，于是连 `http://127.0.0.1:11434` 也会被
# 交给代理。2026-11-08 现网故障就是这么来的：进程从带
# `HTTP_PROXY=http://127.0.0.1:65388` 的环境里被拉起（沙箱给子进程注入的出口代理），
# 代理只在工具调用期间存活，停掉之后网关所有上游请求都变成
# `[Errno 61] Connection refused`：
#   · `/api/tags` 与上游 `/v1/models` 失败 → 模型缓存被清空
#   · `/v1/models` 只剩 `auto` → 用户看到的现象是「122B 不见了」
#   · 所有推理请求 502，而同一台机器上 curl 一切正常（curl 常带 --noproxy）
# 极难自查：/health 仍 200、进程还在跑，日志只有一句 Connection refused。
# 这里装一个空 ProxyHandler 的 opener，把这条隐式依赖从代码层断掉；
# plist 里的 NO_PROXY=* 只是双保险，不能作为唯一防线。
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({}))
)


def _env_num(name: str, default, cast=int, minimum=None, maximum=None):
    """读取数值型环境变量；非法值退回默认值，**绝不在请求路径抛异常**。

    为什么必须兜底：`do_POST` 里会实时读取 TG_READ_TIMEOUT / TG_MIN_MAX_TOKENS
    等变量。若部署脚本写成 `TG_READ_TIMEOUT=600s`，或在 plist 里留成空字符串，
    裸 `int()` 会抛 ValueError，被最外层兜底捕获后变成**每个请求 500**
    ——服务看着是 up 的（/health 正常），但所有对话全挂，且日志只有一句
    internal_error，极难定位。启动期的同名错误更糟：进程直接起不来，launchd 反复重启。

    这里用直接 print 而不是 log()：本函数在模块导入期就会被调用，
    而 log() 定义在文件更后面的位置。
    """
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        v = cast(str(raw).strip())
    except (TypeError, ValueError):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] ⚠️ 环境变量 {name}={raw!r} 非法，已回退默认值 {default}", flush=True)
        return default
    if minimum is not None and v < minimum:
        return minimum
    if maximum is not None and v > maximum:
        return maximum
    return v


# ========== 配置 ==========
CONFIG_DIR = Path(os.environ.get("TG_CONFIG_DIR", Path.home() / ".ollama-token-gateway"))
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_DIR = Path(os.environ.get("TG_LOG_DIR", CONFIG_DIR / "logs"))
USAGE_LOG = LOG_DIR / "usage.jsonl"
# 账本轮转阈值：到点就把 usage.jsonl 改名成 usage-<ts>.jsonl（历史一律保留，只换文件）。
# 负载分析脚本与额度统计都按 `usage*.jsonl` 通读，所以轮转不丢历史。
USAGE_ROTATE_BYTES = _env_num("TG_USAGE_ROTATE_MB", 64, minimum=1) * 1048576

# usage 图表缓存（2026-12-16）：usage.jsonl 已涨到 42MB / 16 万行，面板每 5s
# 轮询都会走一次 /api/admin/usage?days=7，逐行 json.loads 全量 → 单次 ~390ms，
# 是页面加载/刷新卡顿的唯一来源。缓存键=(days,key_filter,文件指纹)；账本每追加
# 一行 mtime/size 都会变，所以缓存天然随写入失效，另有 TTL 兜底防陈旧。
# 只缓存"按天聚合结果"（几十行），不缓存原始行，内存占用可忽略。
USAGE_CACHE_TTL = _env_num("TG_USAGE_CACHE_TTL", 30, minimum=1)
_USAGE_CACHE: dict = {}   # key -> (fingerprint, expire_ts, records)
_USAGE_CACHE_LOCK = threading.Lock()


def _usage_fingerprint() -> tuple:
    """账本指纹：(mtime_ns, size)。轮转会换文件，mtime/size 同步变化。"""
    try:
        st = USAGE_LOG.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)

OLLAMA_HOST = os.environ.get("TG_OLLAMA_HOST", "http://127.0.0.1:11434")
RAPID_MLX_HOSTS = [h.strip() for h in os.environ.get(
    "TG_RAPID_MLX_HOSTS",
    os.environ.get("TG_RAPID_MLX_HOST", "http://127.0.0.1:8002,http://127.0.0.1:8088")
).split(",") if h.strip()]

# VLM hosts — 多模态模型，不过滤图片
RAPID_MLX_VLM_HOSTS = set(h.strip() for h in os.environ.get(
    "TG_RAPID_MLX_VLM_HOSTS",
    "http://127.0.0.1:8088"
).split(",") if h.strip())

# mlx-vlm server API Key
MLX_VLM_API_KEY = os.environ.get("TG_MLX_VLM_API_KEY", "sk-test")
def _parse_model_aliases(env_val: str) -> dict:
    out = {}
    for pair in env_val.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip()] = v.strip()
    return out


MODEL_ALIASES = _parse_model_aliases(
    os.environ.get("TG_MODEL_ALIASES", "") or
    "qwen3.8-flash=qwen3.8-flash-125b,qwen3.8-27b=qwen3.8:27b"
)
_MODEL_REVERSE_ALIAS = {v: k for k, v in MODEL_ALIASES.items()}

# ========== auto 模型（自动分配） ==========
# 虚拟模型名 "auto"：请求到达后由网关从"本地可用模型池"里自动挑一个真实模型，
# 客户端不必为试不同模型而反复改 model 名。选中结果通过响应头 X-Gateway-Model 回传。
AUTO_MODEL_NAME = "auto"
AUTO_ENABLED = os.environ.get("TG_AUTO_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
# 分配策略：
#   balanced（默认）：先给请求分档（轻量/常规/深度），再把"分档适配"与"绝对质量"按**等权**
#                    和其他因子（显式偏好/量化保真）加权求和选模型。短问答给小模型
#                    （快、省），长上下文/工具调用上大模型。负载是硬约束（先排除繁忙者）
#   quality：纯质量降序（参数量 → 量化精度），忽略请求体量，一律用最强模型
#   least-busy：优先选网关侧 in-flight 最少的模型；全部繁忙时退化为"选负载最低者"，
#               全部空闲时行为与 round-robin 完全一致
#   round-robin：纯轮流，忽略负载与质量
#   random：随机
AUTO_STRATEGY = (os.environ.get("TG_AUTO_STRATEGY", "balanced") or "balanced").strip().lower()
# 显式质量优先顺序（从高到低，逗号分隔）。列出的模型优先于任何启发式，未列出的按参数量排在后面。
# 也可在 config.json 的 global.auto_quality（数组）里配置，两者会合并（env 在前）。允许写别名。
AUTO_QUALITY = [m.strip() for m in os.environ.get("TG_AUTO_QUALITY", "").split(",") if m.strip()]
# 量化精度档位（同参数量时的次级排序，值越大越精确）
AUTO_QUANT_RANK = (
    ("F32", 6), ("BF16", 5), ("FP16", 5), ("F16", 5),
    ("Q8", 4), ("Q6", 3), ("Q5", 2), ("Q4", 1), ("Q3", 0), ("Q2", 0), ("IQ", 0),
)
# 繁忙阈值：某模型在飞请求数 >= 此值即视为繁忙，least-busy 会跳过它（默认 1 = 已经有人用就换）
AUTO_BUSY_THRESHOLD = _env_num("TG_AUTO_BUSY_THRESHOLD", 1, minimum=1)

# ---- 内存预算门控 ----
# macOS 的统一内存被超卖时不会像 CUDA 那样报 OOM，而是压缩内存 + 写 swap，
# 表现是整机卡顿、页面掉帧、bot 动作延迟飙升——"没报错但已经不可用"。
# 所以必须在**选模型之前**按预算排除，而不是等看门狗在 94% 时停后端。
# 预留比例默认 10%（256GiB 机器 = 25.6GiB），可用 TG_MEMORY_RESERVE_RATIO
# 或 config global.memory_reserve_ratio 覆盖；设 0 关闭门控。
MEMORY_RESERVE_RATIO = _env_num("TG_MEMORY_RESERVE_RATIO", 0.10, cast=float,
                                minimum=0.0)
# 估算"加载一个模型要占多少"时按这个上下文规模折算 KV：8k token。
# 不用模型的 max_ctx——262144 的 KV 是 65GB，按它算会把所有模型都判成超限；
# 也不用 footprint_theoretical（同为 max_ctx），同样失真。
MEMORY_KV_BASIS_TOKENS = _env_num("TG_MEMORY_KV_BASIS_TOKENS", 8192, minimum=1024)

# ---- 驻留（是否已在内存里）----
# 选模型时"要不要把它加载进内存"是一条独立成本，和"它跑得快不快"不是一回事：
#   · 冷加载是**这一次**要多等的时间（gpt-oss 1.8s、qwen3.8:27b 页缓存冷时 12.6s），
#     这段等待加进 t_est，speed 因子自然就会把它当成本算；
#   · 但加载还会**挤掉别人**（Ollama 按 LRU 换出，被换出的会话下一轮又变冷），
#     这笔账不落在本次等待上，所以单独作为 resident 因子：
#       已在内存           1.00
#       冷加载但内存装得下 0.75（只是多一步，不伤别人）
#       冷加载且要换出别的 0.35（别人下次也得重加载）
# 常驻上游（gmlx / llama-server）端口一通权重就在内存里，永远算"已在内存"。
RESIDENT_SCORE = {"hot": 1.0, "cold": 0.75, "evict": 0.35}
# 未知加载耗时时的粗估：固定开销 + 权重按磁盘读速折算（实测 qwen3-30b 18.6GB/4.7s≈4GB/s
# 是页缓存热的数字，冷盘约 1.5GB/s，取后者以免低估）
RESIDENT_LOAD_FIXED_S = _env_num("TG_RESIDENT_LOAD_FIXED_S", 1.0, cast=float, minimum=0.0)
RESIDENT_LOAD_GBPS = _env_num("TG_RESIDENT_LOAD_GBPS", 1.5, cast=float, minimum=0.1)

# 带 tools 的请求最小参数量（B）。工具调用是"格式敏感 + 多步"的任务，4B 级模型错一次
# 要重跑整轮，比等 20 秒贵。实测 2026-12-06 一条 14k 带工具请求退到 qwen3-4b：
# 18.9s、speed 0.46、latency 0.05，agent_text 0.77 比 flash 0.92 低 15 个点。
# 没有替代候选时仍放行（宁可能力不足有个兜底，也不在这里谎报无候选）。
TOOL_MIN_PARAMS_B = _env_num("TG_TOOL_MIN_PARAMS_B", 7.0, cast=float, minimum=0.0)

# 额外排除的模型（逗号分隔），与 config.json 的 global.deny_models / global.auto_exclude 叠加生效
AUTO_EXCLUDE = {m.strip() for m in os.environ.get("TG_AUTO_EXCLUDE", "").split(",") if m.strip()}

# ---- 分档优先（balanced 策略） ----
# 把请求按"体量/复杂度"归为三档，每档有理想参数量：轻量档用 8B 级模型够用且快，
# 常规档 30B 级均衡，深度档（长上下文/工具调用/带图）才上 122B 级。
AUTO_TIER_ENABLED = os.environ.get("TG_AUTO_TIER", "1").strip().lower() not in ("0", "false", "no", "off")
AUTO_TIER_NAMES = ("light", "standard", "deep")
AUTO_TIER_LABELS = {"light": "轻量", "standard": "常规", "deep": "深度"}

# 仅深度档可用的大模型（逗号分隔，允许写别名）。轻量/常规档把它们从候选池里摘掉。
#
# 为什么需要它：balanced 打分的 quality 因子按参数量对数归一，同一候选池里 125B
# 恒得 1.00。当大模型比小模型快很多时（例如 122B 对 8B），让 quality 说话是对的；
# 但反过来——本机 125B 解码约 40 t/s、27B 约 90 t/s——一句"1+1"也会被判给 125B，
# 把 111 GB 的权重和 3 倍延迟花在不需要的地方。速度因子是实测的，会部分抵消，
# 但分数差往往只有 0.03~0.05，扛不住负载波动。
# 这里用显式声明把"贵模型只服务难请求"从概率事件变成硬约束：默认空集（不改变
# 既有行为），由部署方按机器实际情况配置。
AUTO_DEEP_ONLY = {
    m.strip() for m in os.environ.get("TG_AUTO_DEEP_ONLY", "").split(",") if m.strip()
}

# 参数量覆写（逗号分隔的 model=params_b，例如 "qwen3.8-flash-next=125"）。
#
# 为什么需要：_auto_param_b 对非 Ollama 上游只能从**模型名**推断参数量。换到
# 不提供 /api/show 元数据、名字里又没数字的运行时（gmlx 的 `qwen3.8-flash-next`）
# 后，推断结果是 None，于是 tier_fit 与 quality 双双落到 0.35 的中性低分，
# 排在有参数量的模型（如 qwen3.8:27b）之后——实测表现为 auto 的深度档不再选
# 125B，而退回 27B。此表让部署方直接声明真实参数量，不再依赖名字约定。
MODEL_PARAM_OVERRIDES: Dict[str, float] = {}
for _item in os.environ.get("TG_MODEL_PARAMS", "").split(","):
    _k, _sep, _v = _item.partition("=")
    _k, _v = _k.strip(), _v.strip()
    if not _k or not _sep:
        continue
    try:
        MODEL_PARAM_OVERRIDES[_k] = float(_v)
    except ValueError:
        continue


def _parse_model_extra(env_val: str) -> Dict[str, dict]:
    """解析 TG_MODEL_EXTRA：按模型注入**缺省**请求体字段（JSON）。

    用途：有些上游能力只能靠请求体字段控制，而客户端不会传。最典型的是
    gpt-oss 的 `reasoning_effort` —— 同一个问题，默认（medium）300 个 token、
    3.35s；`low` 只要 119 个 token、1.51s（实测，见 README）。
    它既影响时延也影响额度（网关按上游 usage 记账），所以做成部署方可调的开关。

    语义刻意保守：**只补客户端没给的字段**。客户端显式设了就不动，
    免得"服务端偷偷改采样参数"这种最难排查的问题。非法 JSON 整体忽略。
    """
    if not env_val or not env_val.strip():
        return {}
    try:
        raw = json.loads(env_val)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, dict] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, dict) and k.strip():
            out[k.strip()] = {kk: vv for kk, vv in v.items()
                              if isinstance(kk, str) and kk.strip()}
    return out


MODEL_EXTRA: Dict[str, dict] = _parse_model_extra(os.environ.get("TG_MODEL_EXTRA", ""))


def _apply_model_extra(req: dict, model: str) -> dict:
    """把 MODEL_EXTRA[model] 中**客户端没给**的字段补进 req，返回实际补上的部分。

    拆成独立函数只为可测：这条语义（"只补缺省、绝不覆盖"）是它唯一的价值，
    放在 handler 中间就没人能验证了。
    """
    extra = MODEL_EXTRA.get(model) if model else None
    if not extra or not isinstance(req, dict):
        return {}
    added = {k: v for k, v in extra.items() if k not in req}
    if added:
        req.update(added)
    return added


def _parse_float_list(raw, default: List[float]) -> List[float]:
    """解析 '8,30,122' / [8, 30, 122] 为浮点列表；非法项忽略，空结果返回 default。"""
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = str(raw or "").split(",")
    out: List[float] = []
    for x in items:
        try:
            v = float(str(x).strip())
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.append(v)
    return out or list(default)


def _parse_weight_map(raw, default: Dict[str, float]) -> Dict[str, float]:
    """解析权重：支持 dict 或 'tier=0.3,quality=0.3' 字符串；只覆盖已知键。"""
    out = dict(default)
    if not raw:
        return out
    if isinstance(raw, dict):
        pairs = raw.items()
    else:
        pairs = []
        for part in str(raw).split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                pairs.append((k, v))
    for k, v in pairs:
        key = str(k).strip().lower()
        if key not in out:
            continue
        try:
            w = float(v)
        except (TypeError, ValueError):
            continue
        if w >= 0:
            out[key] = w
    return out


# 各档理想参数量（B），可用 TG_AUTO_TIER_IDEALS / config global.auto_tier_ideals 覆盖
AUTO_TIER_IDEALS = _parse_float_list(os.environ.get("TG_AUTO_TIER_IDEALS", ""), [8.0, 30.0, 122.0])
# 分档阈值：短于 light 字符数视为轻量；长于 deep 字符数视为深度
AUTO_TIER_LIGHT_CHARS = _env_num("TG_AUTO_TIER_LIGHT_CHARS", 400, minimum=1)
AUTO_TIER_DEEP_CHARS = _env_num("TG_AUTO_TIER_DEEP_CHARS", 3000, minimum=1)
# 综合打分权重（balanced）：
#   tier    分档适配（prompt 规模 → 合适参数量）  默认 0.30
#   quality 绝对质量（参数量/量化）                默认 0.30
#   pref    显式优先表内排序                       默认 0.15
#   quant   量化保真                               默认 0.10
#   speed   速度收益（长上下文吞吐，实测耗时越短越高）默认 0.30
#   latency 响应时间（首 token + 短输出，实时场景）  默认 0（常驻但不加权）
#   resident 是否已在内存：冷加载/是否要换出别的模型   默认 0.10
#   cache   会话粘性（前缀复用省下的秒数）            默认 0（见下）
# **分档、质量、速度三者等权**：没有任何一项是隐含前提，最终按加权求和决定。
# speed 用实测耗时而非参数量——实测 122B 在 3k~20k 上下文比 8B 快，参数量反推会给出反向结论。
# 未启用的因子（权重 0 或未配置偏好表）从分母中剔除，不会拉低分数。
#
# cache 为什么默认 0（2026-12-07）：前缀复用的收益**已经**通过 t_eff = t_full − saved
# 进到 speed 里，再单独给一个 0.15 的因子等于同一件事计两遍。实测后果是正反馈锁定：
# ≥32k 的 95 次请求里 93 次给了 flash——不是因为它更快（15k 档 flash 46 tps，是五条
# 泳道里最慢的），而是因为"上次也给了 flash，前缀还在它那儿"。缓存省 14s 在 cache
# 因子上值 0.82×0.15，在 speed 上只值 0.019，量级差 6 倍，慢模型靠存量缓存就能自我加固。
# 关掉后仍保留 prefix cache 索引与观测（日志里照写"前缀命中 N tok，省 X s"）。
#
# latency 与 speed 是两个不同口径：speed 是 5k 上下文、200 token 输出的 decode 吞吐；
# latency 是 ~60 字符 prompt、24 token 输出的 TTFT 与端到端时间。实测两者排序不一致
# （flash decode 与 gptoss 接近，但 TTFT 慢一个数量级），实时场景只能用 latency。
AUTO_WEIGHTS = _parse_weight_map(
    os.environ.get("TG_AUTO_WEIGHTS", ""),
    {"tier": 0.30, "quality": 0.30, "speed": 0.30, "latency": 0.0,
     "pref": 0.15, "quant": 0.10, "memory": 0.0, "cache": 0.0, "resident": 0.10},
)

# 急需档权重：请求显式标记为实时/急需时启用（见 _req_urgent_mark）。
# 实时场景的核心矛盾是"等不起"，所以 latency 占主导，分档与吞吐让位；
# 质量仍保留一定权重——延迟再低，乱点也是错的（网页操控/游戏都是结果导向）。
AUTO_WEIGHTS_URGENT = _parse_weight_map(
    os.environ.get("TG_AUTO_WEIGHTS_URGENT", ""),
    {"tier": 0.15, "quality": 0.15, "speed": 0.10, "latency": 0.45,
     "pref": 0.10, "quant": 0.05, "memory": 0.0, "cache": 0.0, "resident": 0.05},
)

# 急需标记：请求头优先（零副作用），其次请求体字段（转发前会剥离）。
# 允许的取值都归一化成 True；"0/false/no/off" 等显式否定视作未标记。
AUTO_URGENT_HEADERS = ("X-Gateway-Urgent", "X-TG-Urgent", "X-Gateway-Priority")
AUTO_URGENT_BODY_KEYS = ("urgent", "latency_priority", "tg_urgent", "priority")
AUTO_URGENT_TRUE = ("1", "true", "yes", "on", "urgent", "latency", "realtime",
                    "real-time", "high", "fast", "interactive")
AUTO_URGENT_FALSE = ("0", "false", "no", "off", "none", "normal", "")


def _req_urgent_mark(headers, req: dict) -> bool:
    """请求是否被显式标记为"急需/实时"（决定是否启用 latency 主导的权重档）。

    协议（由调用方打标，网关不猜）：
      请求头优先：X-Gateway-Urgent: 1 / X-Gateway-Priority: latency
      请求体次之：{"urgent": true} / {"priority": "latency"} / {"latency_priority": true}
    显式否定（0/false/off/normal）一律不算，避免"传了字段但不是这个意思"。
    """
    for h in AUTO_URGENT_HEADERS:
        try:
            v = headers.get(h) if headers is not None else None
        except Exception:
            v = None
        if v is None:
            continue
        s = str(v).strip().lower()
        if s in AUTO_URGENT_FALSE:
            continue
        if s in AUTO_URGENT_TRUE:
            return True
    if not isinstance(req, dict):
        return False
    for k in AUTO_URGENT_BODY_KEYS:
        if k not in req:
            continue
        v = req.get(k)
        if isinstance(v, bool):
            if v:
                return True
            continue
        if str(v).strip().lower() in AUTO_URGENT_TRUE:
            return True
    return False


def _strip_urgent_fields(req: dict) -> None:
    """转发前剥离网关私有标记，避免上游因未知字段报错。

    tg_urgent / latency_priority 是网关私有键，总是剥离；urgent / priority 只在
    取值确实是急需标记时剥离，避免误删上游自定义字段。
    """
    if not isinstance(req, dict):
        return
    for k in AUTO_URGENT_BODY_KEYS:
        if k not in req:
            continue
        v = req.get(k)
        if k in ("tg_urgent", "latency_priority"):
            req.pop(k, None)
            continue
        if isinstance(v, bool):
            if v:
                req.pop(k, None)
        elif str(v).strip().lower() in AUTO_URGENT_TRUE:
            req.pop(k, None)

# ---- 实测模型规格（三维性能：token/s、token 质量、内存占用；外加能力维度）----
# capability（vision / tools / modality）是硬约束，不做 0~1 归一化、不进加权；
# 由 ~/.ollama-token-gateway/model-spec/ 下的脚本受控实测生成。
# 缺失或解析失败时所有实测因子回退到原有启发式，不影响网关可用。
MODEL_SPEC_PATH = pathlib.Path(os.environ.get(
    "TG_MODEL_SPEC",
    str(pathlib.Path.home() / ".ollama-token-gateway/model-spec/model-spec.json")))
_MODEL_SPEC_CACHE = {"mtime": -1.0, "data": {}}


def load_model_spec():
    """读取实测规格，按 mtime 缓存（避免每请求读盘）。"""
    try:
        st = MODEL_SPEC_PATH.stat()
    except OSError:
        return {}
    if _MODEL_SPEC_CACHE["mtime"] == st.st_mtime:
        return _MODEL_SPEC_CACHE["data"]
    try:
        payload = json.loads(MODEL_SPEC_PATH.read_text(encoding="utf-8"))
        raw = payload.get("models") or {}
    except Exception:
        return {}
    # spec 以短名（light/mid/flash/gptoss）为 key，打分侧传的是完整模型 ID。
    # 双向索引，两种写法都能命中。
    data = {}
    for key, rec in raw.items():
        mid = rec.get("id") if isinstance(rec, dict) else None
        data[key] = rec
        if mid:
            data[mid] = rec
    _MODEL_SPEC_CACHE["mtime"] = st.st_mtime
    _MODEL_SPEC_CACHE["data"] = data
    return data


def model_spec_summary():
    """面板用：性能三维 + 能力 + 响应时间摘要（按模型 ID 去重，双向索引只取一次）。"""
    out, seen = [], set()
    for rec in load_model_spec().values():
        if not isinstance(rec, dict) or "decision" not in rec:
            continue
        mid = rec.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        q, s, mem = rec.get("quality") or {}, rec.get("speed") or {}, rec.get("memory") or {}
        lat = rec.get("latency") or {}
        out.append({
            "id": mid,
            "label": rec.get("label") or mid,
            "params_b": rec.get("params_b"),
            "capabilities": rec.get("capabilities") or {},
            "quality": {
                "score": q.get("score"),
                "by_task": q.get("by_task") or {},
                "objective": q.get("objective_accuracy"),
                "judge": q.get("judge_norm"),
                "correct": q.get("objective_correct"),
                "total": q.get("objective_total"),
            },
            "speed": {
                "score": s.get("score"),
                "decode_5k_tps": s.get("decode_5k_tps"),
                "by_concurrency": s.get("by_concurrency"),
            },
            # 响应时间与 speed 是两个口径，分列展示，避免被误读成同一个「快」
            "latency": {
                "score": lat.get("score"),
                "ttft_ms": lat.get("ttft_ms"),
                "ttft_p95_ms": lat.get("ttft_p95_ms"),
                "e2e_short_ms": lat.get("e2e_short_ms"),
                "index_ms": lat.get("index_ms"),
                "concurrency": lat.get("concurrency") or {},
            },
            "memory": {
                "score": mem.get("score"),
                "weights_gib": round((mem.get("weights_bytes") or 0) / 2 ** 30, 2),
                "rss_gib": round((mem.get("listener_rss_bytes") or 0) / 2 ** 30, 2),
                "kv_kib_per_tok": round((mem.get("kv_bytes_per_token") or 0) / 1024),
                "footprint_gib": round((mem.get("footprint_bytes") or 0) / 2 ** 30, 2),
            },
            "decision": rec.get("decision"),
        })
    return sorted(out, key=lambda x: -(x["decision"].get("quality") or 0))


# 网关侧「每模型在飞请求数」：只在经过本网关的请求上计数，用于 least-busy 选择。
# 注意：外部客户端直连上游（如直接打 :11434）造成的占用，网关无法感知。
_model_inflight: Dict[str, int] = {}
_model_inflight_lock = threading.Lock()


def model_inflight_inc(model: str) -> None:
    if not model:
        return
    with _model_inflight_lock:
        _model_inflight[model] = _model_inflight.get(model, 0) + 1


def model_inflight_dec(model: str) -> None:
    if not model:
        return
    with _model_inflight_lock:
        left = _model_inflight.get(model, 0) - 1
        if left <= 0:
            _model_inflight.pop(model, None)
        else:
            _model_inflight[model] = left


def model_inflight_get(model: str) -> int:
    with _model_inflight_lock:
        return _model_inflight.get(model, 0)
# 非对话模型（嵌入/重排）名字特征：不参与 chat 分配，只服务 /v1/embeddings
AUTO_EMBED_HINTS = ("embed", "bge", "mxbai", "gte-", "e5-", "rerank")
# 视觉模型名字特征：带图请求优先选它们（其余候选会被网关按既有逻辑过滤图片）
AUTO_VLM_HINTS = ("vl", "vision", "llava", "minicpm-v")


LISTEN_HOST = os.environ.get("TG_HOST", "0.0.0.0")
LISTEN_PORT = _env_num("TG_PORT", 3000, minimum=1, maximum=65535)

# HTTPS 配置
CERT_DIR = CONFIG_DIR / "certs"
CERT_FILE = CERT_DIR / "server.crt"
KEY_FILE = CERT_DIR / "server.key"
HTTP_REDIRECT_PORT = _env_num("TG_HTTP_PORT", 3001, minimum=1, maximum=65535)  # HTTP 端口（重定向到 HTTPS）
# 强制禁用 HTTPS（设为任意非空值即禁用，回退到 HTTP 单端口，方便不支持自签证书的客户端）
DISABLE_HTTPS = bool(os.environ.get("TG_DISABLE_HTTPS"))


def _https_enabled() -> bool:
    """是否启用 HTTPS（受环境变量 TG_DISABLE_HTTPS 控制）"""
    return (not DISABLE_HTTPS) and CERT_FILE.exists() and KEY_FILE.exists()

# 限流配置
DEFAULT_QPS = _env_num("TG_QPS", 5, minimum=1)     # 每个 Key 每秒请求数
DEFAULT_MAX_CONCURRENCY = _env_num("TG_CONCURRENCY", 10, minimum=1)  # 全局最大并发

# ── 上游连接重试的指数退避 + full jitter ─────────────────────────────────────
# 借鉴 LiteLLM / AWS 建行指南的成熟实践（2026-12-17）。此前连接失败固定 sleep(1)，
# 多个请求同时遇到上游抖动会在同一毫秒整队重发（重试风暴）；full jitter 把重发时刻
# 散布在 [0, ceil] 内，打散同步。仅作用于「连接类错误的那一次重试」，超时/HTTP 错误
# 的既有分支不动，熔断/降级语义不变。
RETRY_BACKOFF_BASE_S = _env_num("TG_RETRY_BACKOFF_BASE", 1.0, cast=float, minimum=0.0)
RETRY_BACKOFF_CAP_S = _env_num("TG_RETRY_BACKOFF_CAP", 2.0, cast=float, minimum=0.0)


def _retry_backoff_delay(attempt: int, rng=None) -> float:
    """full jitter：uniform(0, min(cap, base * 2**attempt))。

    当前连接重试只重试一次（attempt=0），ceil=min(2, 1*1)=1s，与旧的固定 1s
    上界一致——改变的是"散布"而非"最长等待"，因此对总时延无回归。
    用独立 rng 参数便于单测注入确定性随机源。
    """
    ceil_s = min(RETRY_BACKOFF_CAP_S, RETRY_BACKOFF_BASE_S * (2 ** max(0, int(attempt))))
    if ceil_s <= 0:
        return 0.0
    r = rng if rng is not None else random
    return r.uniform(0.0, ceil_s)

# ── Rapid-MLX 上游串行化 ─────────────────────────────────────────────────────
# 踩过的坑（真实事故，2026-11-11）：gmlx 的 mid-flight 注入路径有形状缺陷 —— 当一个
# 请求正在 decode、另一个请求被塞进同一个 batch 时，qwen4_exp/vlm_model.py 的 mrope
# 位置张量算出 (1,B,L) 而目标要 (3,B,L) 且末维不等，整批 ValueError：
#     Cannot broadcast array of shape (1,2,2) into shape (3,2,1)
# 实测：两个并发请求 100% 双双 500（2 并发 3 轮 ×2 全中）；串行 6/6 全 200。
# 先试过 --speculative-width-cap 1（限制投机行数），**无效** —— 错误与投机宽度无关，
# 是注入本身。修在 gmlx 内部要改 site-packages（升级即丢），因此在网关这一层排队：
# 同一时刻只放一个生成请求进 8090。代价是并发吞吐退化为串行，收益是 0 个 500。
# /v1/models 之类的元数据 GET 不排队（不触发 batch 注入，排队只会让客户端卡住）。
MLX_SERIAL = os.environ.get("TG_MLX_SERIAL", "1") not in ("0", "false", "no", "off")
MLX_SERIAL_WAIT = _env_num("TG_MLX_SERIAL_WAIT", 300, minimum=1)

# 串行的**范围**（2026-11-11 晚补测后收窄）：
#   spec  —— 只串行带投机解码（MTP）的上游模型（默认）
#   model —— 每个上游模型各一把锁（上一版行为，一键回退用）
#   host  —— 整个 host 一把锁（最早的行为）
# 为什么可以这么收：缺陷发生在 speculative 的 mid-flight 注入路径（draft 张量宽度与
# 目标 batch 不符），**不带投机的模型走不到那段代码**。实测（gmlx 单进程驻留
# gemma4-9B + qwen3.8-27B，cache 关闭，200 token/请求）：
#   模型      n=1      n=2      n=4      同模型并发 4×4 轮输出
#   gemma4   109 t/s  156 t/s  216 t/s   与串行基准**逐字节一致**，0 错误
#   qwen27B   32 t/s   42 t/s   53 t/s   同上
# 而带 MTP 的 125B 两并发仍 100% 500。所以锁跟着 speculative 走，而不是跟着 host 走。
MLX_SERIAL_MODE = (os.environ.get("TG_MLX_SERIAL_MODE", "spec") or "spec").strip().lower()
if MLX_SERIAL_MODE not in ("spec", "model", "host"):
    MLX_SERIAL_MODE = "spec"

# 锁键的两层退化：
#   · 不同 host 是不同进程，各有自己的 BatchGenerator，互不干扰 —— 绝不能串在一起。
#     （初版用一把全局锁，多 host 时会互相阻塞，是真实的粒度错误。）
#   · 同一 host 内不同**模型**各有自己的 BatchGenerator，本来就并行；真正的串行需求来自
#     "某一个模型自己不能混批"，也就是带投机的那个。所以键按模型分，而不是按 host 分。
#   · 但不能按**请求里的模型名**分：网关看到的是别名（qwen3.8-flash →
#     qwen3.8-flash-125b → 上游 id qwen3.8-flash-next），按名字分会让同一个上游
#     模型拿到两把锁、照样混批。所以键必须用**上游 /v1/models 返回的真实 id**。
#   · 上游拿不到清单 / 名字对不上 → 退回 host 级锁（保守：不知道是谁就不放行）。
#     单模型 host 下 host 锁与旧行为完全等价，所以这条退化路径是 no-op。
_MLX_UPSTREAM_IDS_TTL = 60.0                       # 上游模型清单缓存秒数
_mlx_upstream_ids: Dict[str, tuple] = {}           # host -> (ts, {id: speculative} | None)
_mlx_upstream_ids_lock = threading.Lock()
_mlx_probe_lock = threading.Lock()                 # 防惊群：同一时刻只让一个线程去探测
_mlx_gates: Dict[str, "_PrioSerialGate"] = {}
_mlx_gates_lock = threading.Lock()


def _mlx_upstream_models(host: str):
    """上游真实模型 → 是否带投机解码（`{id: bool}`）；拿不到返回 None。

    带 TTL；**失败结果也缓存**，否则上游挂掉时每个请求都要吃一次 5s 超时。
    """
    now = time.time()
    with _mlx_upstream_ids_lock:
        hit = _mlx_upstream_ids.get(host)
        if hit and now - hit[0] < _MLX_UPSTREAM_IDS_TTL:
            return hit[1]
    with _mlx_probe_lock:
        # 拿到探测权后先复查：别的线程可能刚探完
        with _mlx_upstream_ids_lock:
            hit = _mlx_upstream_ids.get(host)
            if hit and time.time() - hit[0] < _MLX_UPSTREAM_IDS_TTL:
                return hit[1]
        models = None
        try:
            status, resp = _rapid_mlx_request(host, "GET", "/v1/models", timeout=5)
            if status == 200:
                data = json.loads(resp)
                got = {}
                for m in (data.get("data") or []):
                    mid = str(m.get("id") or "")
                    if not mid:
                        continue
                    # 字段缺失按 True 处理（保守）：宁可多排一次队，也不放进来混批
                    got[mid] = bool(m.get("speculative", True))
                models = got or None
        except Exception:
            models = None
        with _mlx_upstream_ids_lock:
            _mlx_upstream_ids[host] = (time.time(), models)
        return models


def _mlx_lock_key(host: str, model: str = "") -> str:
    """串行锁的键。返回**空串**表示该上游模型不需要排队（可安全批处理）。

    分档见 MLX_SERIAL_MODE；默认 `spec`：
      · 探测失败 → `host`（保守，等价于最早的行为）
      · 命中真实 id 且 speculative=False → `""`（不排队）
      · 命中真实 id 且 speculative=True  → `host|model`
      · 名字对不上（别名 / 未知名）→ `host`（保守：不知道是谁，就不敢放行）
    """
    if MLX_SERIAL_MODE == "host":
        return host
    models = _mlx_upstream_models(host)
    if not models:
        return host                      # 探测失败 → host 级锁（= 最早的行为）
    if model in models:
        if MLX_SERIAL_MODE == "model" or models[model]:
            return f"{host}|{model}"
        return ""                        # 不带投机 → 放行并发
    # 名字对不上（别名 / 未知名）→ 保守退 host 锁：不知道是谁就不放行
    return host


class _PrioSerialGate:
    """按 lock_key 串行，但**等待顺序按 API key 优先级**（替代 threading.Semaphore）。

    为什么换掉 Semaphore：它的唤醒顺序由解释器/内核决定，没有"谁更重要"的概念。
    于是 VIP 在 8090 的串行锁前与普通请求完全同权 —— 实测这就是 dsh 主路径
    （auto → qwen3.8-flash-next @ 8090）插不了队的真正原因：auto 解析出真实模型后
    不走 LanePool，`_acquire_conc_slot` 又因为槽位（默认 10）通常不满而不排队，
    真正那 74s / 300s 的等待全落在这把锁上。

    实现刻意与 `_acquire_conc_slot` **同构**（ticket + Condition + `_prio_turn`），
    因为"排队纪律只能有一个判定点"这条不变式比少写几行更重要：插队语义只在
    `_prio_turn` 定义一次，泳道队列、并发槽、串行锁三处共用，不会各自漂移。

    与 Semaphore 的语义差异（都是刻意的）：
      · 高优先级可以越过先到的低优先级（这是本次要的行为）；
      · 让路有窗口（LANE_PRIO_HOLD_S），过后恢复先来后到 → 不会饿死低优先级；
      · release() 用 notify_all 而不是 notify(1)：醒来后由 `_prio_turn` 判定谁该上，
        叫醒一个注定要让路的线程只是白转一圈（还容易漏掉真正该上的那个）。
    """

    __slots__ = ("_cv", "_waiters", "_seq", "_held")

    def __init__(self):
        self._cv = threading.Condition()
        self._waiters: List[dict] = []
        self._seq = itertools.count(1)
        self._held = False

    def acquire_ex(self, priority: int = 0, timeout: Optional[float] = None,
                   blocking: bool = True):
        """取锁。返回 (ok, how, waited_s, skipped)。

        how ∈ direct|queued|timeout；skipped = 我到达时排在队里、优先级比我低的
        等待者个数（>0 说明这次是插队拿到的，仅用于日志与观测）。
        """
        prio = _norm_prio(priority)
        t0 = time.monotonic()
        with self._cv:
            if not self._held:
                self._held = True
                return True, "direct", 0.0, 0
            if not blocking:
                return False, "timeout", 0.0, 0
            budget = float("inf") if timeout is None else max(0.0, float(timeout))
            now = time.time()
            skipped = sum(1 for t in self._waiters if t.get("prio", 0) < prio)
            ticket = {"prio": prio, "seq": next(self._seq), "since": now,
                      "expire_at": (now + budget) if budget != float("inf") else float("inf")}
            self._waiters.append(ticket)
            try:
                while True:
                    # strict_tie：串行锁资源唯一，同级也按到场顺序（见 _prio_turn）
                    if not self._held and _prio_turn(self._waiters, ticket,
                                                     LANE_PRIO_HOLD_S,
                                                     strict_tie=True):
                        self._held = True
                        waited = time.monotonic() - t0
                        return True, ("queued" if waited > 0.05 else "direct"), waited, skipped
                    remain = budget - (time.monotonic() - t0)
                    if remain <= 0:
                        return False, "timeout", time.monotonic() - t0, skipped
                    # 0.1s 只是兜底：让路窗口过期不会被 notify 触发，必须自己能醒
                    self._cv.wait(min(remain, 0.1))
            finally:
                try:
                    self._waiters.remove(ticket)
                except ValueError:
                    pass

    def acquire(self, priority: int = 0, timeout: Optional[float] = None,
                blocking: bool = True) -> bool:
        """Semaphore 风格的窄接口（只要成败时用它，测试也按这个语义断言）。"""
        return self.acquire_ex(priority=priority, timeout=timeout, blocking=blocking)[0]

    def release(self):
        with self._cv:
            self._held = False
            self._cv.notify_all()

    def snapshot(self) -> dict:
        now = time.time()
        with self._cv:
            return {"held": self._held, "waiting": len(self._waiters),
                    "top_prio": max((t.get("prio", 0) for t in self._waiters), default=0),
                    "max_wait_s": round(max((now - t.get("since", now)
                                             for t in self._waiters), default=0.0), 1)}


def _mlx_gate_for(key: str) -> "_PrioSerialGate":
    """取该键专属的串行闸门（懒创建）。"""
    with _mlx_gates_lock:
        gate = _mlx_gates.get(key)
        if gate is None:
            gate = _PrioSerialGate()
            _mlx_gates[key] = gate
        return gate


def _serial_gates_snapshot() -> dict:
    """串行闸门的实时视图：谁占着、几个在等、最高优先级多少、等最久的等了多久。

    只列"有动静"的键：闸门是懒创建的、永不回收，把空闲的全列出来会让这个接口
    随运行时间越长越吵（每个 host|model 组合一条）。
    """
    with _mlx_gates_lock:
        items = list(_mlx_gates.items())
    active = []
    for key, gate in items:
        s = gate.snapshot()
        if s["held"] or s["waiting"]:
            active.append({"key": key, **s})
    return {"total": len(items), "active": active}



# ── 多模型泳道（lane pool）───────────────────────────────────────────────────
# 需求（2026-11-11 晚，用户表述）：让**不同模型同时干活**，每个模型专门负责一个
# 上下文，新上下文排队等空闲模型 —— 也就是把并发做在「模型之间」，而不是「模型之内」。
#
# 为什么这样才是对的方向（前面三步实测的结论）：
#   · 125B 带 MTP：同一模型两个并发 100% 双双 500（mid-flight 注入缺陷），只能串行；
#   · 27B / 9B 不带投机：同模型 4 并发**安全**，但吞吐只有 1.65x / 1.99x（同模型
#     共享一个 BatchGenerator，解码步长被最慢的那条拖着走）；
#   · 不同模型各有自己的 BatchGenerator —— 一条在 decode、另一条在 prefill 时是真并行。
# 所以"一个模型一个上下文"能拿到的并行，是任何单模型并发都拿不到的。
#
# 三条不变量（实现和测试都围着它们转）：
#   1) **粘性**：同一上下文固定用同一个模型。否则多轮对话每次换模型，APC 前缀缓存
#      全部落空（冷 25s vs 热 0.2s，差两个数量级），而且不同模型的口吻/能力会跳变。
#   2) **独占**：一个模型同一时刻只服务一个上下文（cap 默认 1）。带投机的模型靠这条
#      避开上面那个 500；不带投机的模型也保持独占，语义才和"专门负责一个上下文"一致。
#   3) **排队而非拒绝**：模型全忙时新上下文进队列等，不直接 429。排队只在超时
#      (TG_LANE_WAIT) 或队列满 (TG_LANE_QUEUE_MAX) 时才拒绝。
#
# ── 第二步（2026-11-12 晚）：cap>1 之后，"并发"到底赚在哪里 ────────────────────
# 实测把并发收益拆成三个来源，机制必须按这三条分开算，不能笼统地"都并行就好"：
#
#   A. **跨后端并行（免费）**：不同端口/不同进程/不同模型各有自己的批处理循环。
#      gpt-oss:20b 单跑 104 tok/s，与 125B 同跑 83 / 71 —— 两边合计 154 tok/s，
#      是单跑 1.5 倍。这条只要**选不同 host** 就能拿到，代价为 0。
#   B. **同后端合批（有折扣）**：同一 Ollama 实例开 OLLAMA_NUM_PARALLEL=2 后，两个请求
#      合成一批，吞吐 1.44x，但**单个请求变慢到 1.44x 时长**（83/71 vs 单跑 104）。
#      净赚，只是赚得比 A 少。
#   C. **超过上游并行度的排队（净亏）**：NUM_PARALLEL=1 却把 cap 设成 2，两个请求在
#      Ollama 内部串行 —— 网关以为在并行，实际单请求时长直接翻倍（2.0x），吞吐一点没涨。
#      这是最危险的配置错误：**cap 是网关的意愿，NUM_PARALLEL 才是上游的能力**。
#
# 于是分派不再用"单请求速度"一把尺子，而是**并发感知的速度画像**：
#   · 每条泳道按并发档位（conc=1,2,3…）分别学 spb（每生成 token 秒数）；
#   · 预测"我要加入的那一档"（busy+1），所以往忙泳道里塞第二单会被如实定价成 1.44x；
#   · 同一时刻优先选**所在 host 最闲**的那条（把 A 类收益先吃满，再谈 B 类）；
#   · 自动降档：某档实测膨胀到 1.75x 以上（= 落在 C 类），把该泳道的有效容量压回去，
#     冷却后自动试探一次恢复。判据就是 B/C 的分界线（1.44 vs 2.0），不是拍脑袋。
#
# 配置（TG_LANES），两种写法都支持：
#   紧凑：flash=qwen3.8-flash-next|100|1,mid=qwen3.8-27b-mlx|50|1
#         名字=模型[|优先级[|容量]][@http://host:port]
#   JSON：[{"name":"flash","model":"qwen3.8-flash-next","rank":100,"cap":1}]
# 模型名允许带 `:`（Ollama tag 如 gemma4:latest），所以分隔符用 `|` 而不是 `:`。
# 这里的 `cap` 是**网关允许的并发**；上游真能跑几路由自动降档（TG_LANE_AUTOCAP）校准。
LANE_POOL_MODEL = (os.environ.get("TG_POOL_MODEL", "pool") or "pool").strip()
LANE_WAIT_S = _env_num("TG_LANE_WAIT", 600, minimum=1)
LANE_QUEUE_MAX = _env_num("TG_LANE_QUEUE_MAX", 64, minimum=1)
LANE_STICKY = os.environ.get("TG_LANE_STICKY", "1") not in ("0", "false", "no", "off")
LANE_STICKY_TTL_S = _env_num("TG_LANE_STICKY_TTL", 1800, minimum=0)
LANE_CTX_MAX = _env_num("TG_LANE_CTX_MAX", 512, minimum=1)
LANE_FAIL_LIMIT = _env_num("TG_LANE_FAIL_LIMIT", 3, minimum=1)
LANE_DOWN_COOLDOWN_S = _env_num("TG_LANE_DOWN_COOLDOWN", 60, minimum=1)
# 新上下文挑泳道时的"看一眼"预算（秒）：最高优先级的模型正在收尾时，新上下文宁可等
# 半秒也要落在好模型上。为什么需要：客户端收到最后一个字节时，服务端线程的 finally
# 可能还没跑完（还泳道），紧接着串行发出的下一个请求就会看到"最好的模型忙"而降级到
# 慢模型 —— 而这个上下文会被粘住半小时。只在**存在空闲泳道**时才等，绝不无谓阻塞。
LANE_PREFER_WAIT_S = _env_num("TG_LANE_PREFER_WAIT", 400, minimum=0) / 1000.0
# 粘性上下文的"改派预算"（秒）。默认 0 = 严格粘性：认了哪个模型就一直等它，哪怕别的
# 模型闲着 —— 这是"一个模型专门负责一个上下文"的字面语义，也是 APC 命中率最高的做法。
# 代价是队头阻塞：某上下文排在 flash 后面，mid 却空转。把它设成 >0（例如 5）就在
# 等满这个时长后**改派**到空闲模型（放弃缓存换时延）。默认关，因为改派的代价
# （一次冷 prefill，20k 上下文实测 25s）通常比多等几秒更贵。
LANE_STICKY_WAIT_S = _env_num("TG_LANE_STICKY_WAIT", 0, minimum=0)
# 冷启动时的"每 token 秒数"种子：还没测过任何一单时，所有泳道按同一个速度假设，
# 选道退化为按优先级（rank）。默认 30 tok/s（实测 125B 热缓存 ~55、27B ~15）。
LANE_DEFAULT_SPB_S = 1.0 / max(1.0, _env_num("TG_LANE_SEED_TPS", 30, minimum=1))
# 上下文标识的请求头优先级：客户端能显式给就给，给不了就靠指纹
LANE_CTX_HEADERS = ("x-tg-context", "x-context-id", "x-session-id", "x-conversation-id")
LANE_CTX_BODY_KEYS = ("conversation_id", "session_id", "context_id", "user")

# Ollama 类上游的保活间隔（秒，0=关闭）。Ollama 默认 5 分钟无请求就卸载模型，而它的
# OpenAI 兼容接口**不认**请求体里的 keep_alive（只有 /api/generate 与 /api/chat 认），
# 所以由网关自己定时发一个空 prompt 的 /api/generate 续命（实测 0.28s、不生成 token）。
# 只管"用过的泳道"：没用过的模型不该为了一条可能永远不来的请求占 13GB 内存。
LANE_KEEPALIVE_S = _env_num("TG_LANE_KEEPALIVE", 240, minimum=0)
LANE_KEEPALIVE_TTL = (os.environ.get("TG_LANE_KEEPALIVE_TTL", "15m") or "15m").strip()
# 不需要保活的上游（逗号分隔 host）。/api/generate 是 Ollama 专有端点：llama-server 类
# 上游（如直接跑 GGUF 的 :11437/:11438）收到它必然 404，而它们本就常驻内存、没有卸载
# 策略，保活既无收益又刷一片假告警，所以按 host 显式排除。
LANE_NO_KEEPALIVE_HOSTS = [h.strip().rstrip("/") for h in
                           (os.environ.get("TG_LANE_NO_KEEPALIVE", "") or "").split(",")
                           if h.strip()]

# ── DSH（DeepSeek harness）远程操控：同源反向代理 ─────────────────────────────
# DSH 自带的 webchat 只监听 127.0.0.1:8790，而本面板对外暴露在 0.0.0.0:3000。
# 直接 iframe 到 127.0.0.1 在远程设备上解析成"那台设备自己"，必然打不开；跨源也会
# 撞 CORS。所以由网关转发：面板用 /dsh/ 同源嵌入，远程与本地行为一致。
DSH_BASE = (os.environ.get("TG_DSH_BASE", "http://127.0.0.1:8790") or "").rstrip("/")
# DSH 页面内部固定请求这两个**绝对路径**，iframe 同源后它们会打到本网关，必须一并转发。
# 白名单而非前缀匹配：/api/admin/* 属于本网关，绝不能漏进 DSH。
DSH_PROXY_API = ("/api/chat/stream", "/api/health")
# SSE 是长连接（一次深度任务可能跑十几分钟），超时按最坏情况给足。
DSH_PROXY_TIMEOUT = _env_num("TG_DSH_TIMEOUT", 1800, minimum=10)
DSH_TOKEN_FILE = os.path.expanduser("~/.dsh/data/dsh-gateway/token")
# florr dashboard 页面内部固定请求这两个绝对路径，iframe 同源后打到本网关，一并转发。
FLORR_PROXY_API = ("/api/state", "/shot")


# ── 自动降档：把"cap 意愿"校准到"上游并行能力" ────────────────────────────────
# 判断依据来自实测的两个数：上游开 NUM_PARALLEL=2 时，同批两个请求各自变成 1.44x 时长
# （合批，净赚）；NUM_PARALLEL=1 时第二个请求排在第一个后面，各自 2.0x 时长（净亏）。
# 所以阈值取 1.75 —— 卡在 1.44 与 2.0 之间，且要求连续多个样本（EWMA 后）才动手，
# 避免被一次冷 prefill 噪声触发。降档后冷却期内不再降；冷却到期自动试探恢复一次，
# 因此"上游后来开了 NUM_PARALLEL"这种变化不需要重启网关。
LANE_AUTOCAP = os.environ.get("TG_LANE_AUTOCAP", "1") not in ("0", "false", "no", "off")
LANE_AUTOCAP_RATIO = _env_num("TG_LANE_AUTOCAP_RATIO", 175, minimum=120) / 100.0
LANE_AUTOCAP_SAMPLES = _env_num("TG_LANE_AUTOCAP_SAMPLES", 3, minimum=1)
LANE_AUTOCAP_COOLDOWN_S = _env_num("TG_LANE_AUTOCAP_COOLDOWN", 120, minimum=1)
# 单请求样本门槛（token 数）：与速度画像同一条底线，短样本的 prefill 占比太高，
# 用它算"并发膨胀倍数"会把 20 token 的工具调用读成 3 倍慢。见 release() 的注释。
LANE_SAMPLE_MIN_TOKENS = _env_num("TG_LANE_SAMPLE_MIN", 32, minimum=1)

# ── API key 优先级（插队）────────────────────────────────────────────────────
# 优先级只有一个来源：**key 配置里的 `priority` 字段**（整数，缺省 0）。刻意不支持
# 请求头自报 —— 能自报就等于人人 VIP，优先级本身就没有意义了。改它只有两条路：
# 改 config.json，或走 /api/admin/keys（要 admin token）。
#
# 三个语义，各自对应一个真实场景：
#   · priority > 0：可以插队。泳道全忙时排在队首；全局并发槽满时有界等待而不是 429。
#   · priority = 0：默认值，行为与没有这个功能时**一致**：泳道按先来后到，槽满立即 429。
#   · priority < 0：主动让路。排队排到后面，用于"后台批处理不要挡住交互流量"。
KEY_PRIORITY_MAX = _env_num("TG_KEY_PRIORITY_MAX", 100, minimum=1)
# 高优先级请求在全局并发槽满时最多等多久（秒）。注意这不是"排队时长"而是"插队窗口"：
# 槽数（默认 10）通常远大于泳道容量（3），正常根本用不到；它只在有人把 TG_CONCURRENCY
# 压得很低时才有意义。普通 key 仍是立刻 429 —— 把所有 429 都改成排队，等于把"快速
# 失败让客户端退避"换成"一片连接挂在那里等"，那是雪崩的写法。
KEY_PRIO_SLOT_WAIT_S = _env_num("TG_KEY_PRIO_WAIT", 6, cast=float, minimum=0)
# 让路窗口（秒）：低优先级最多为更高优先级让这么久，过后恢复先来后到。没有它，持续的
# 高优先级流量会把低优先级饿死（长尾请求永远排不上），这在共享网关上比慢更糟。
LANE_PRIO_HOLD_S = _env_num("TG_LANE_PRIO_HOLD", 10, cast=float, minimum=0)
# 普通 key 遇到"有 VIP 在等空位"时最多让路这么久。它比 VIP 的等待窗口短得多：
# 让路是礼貌，不该让普通请求也变成排队。
KEY_PRIO_YIELD_S = 0.25


def _norm_prio(value) -> int:
    """把配置里的 priority 归一成整数：非法/缺失 → 0，越界夹到 ±KEY_PRIORITY_MAX。

    为什么不抛：这几行在请求路径上跑。一个写成 `"priority": "high"` 的配置不该让整个
    key 变成 500，安静地降级成"普通优先级"是唯一合理的降级方向。
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 0
    return max(-KEY_PRIORITY_MAX, min(KEY_PRIORITY_MAX, v))


def _key_priority(key_cfg: Optional[dict]) -> int:
    """这条 API key 的调度优先级（只读配置，不看请求头）。"""
    return _norm_prio((key_cfg or {}).get("priority", 0))


def _prio_turn(waiters: List[dict], ticket: dict, hold_s: float,
               now: Optional[float] = None, strict_tie: bool = False) -> bool:
    """排队纪律：轮到我了吗？高优先级先上，同级按到场顺序，让路窗口过后恢复先来后到。

    这是整套"插队"唯一的判定点（泳道队列、全局并发槽、串行闸门共用），语义因此只有一处：
      · 我是排头 → 可以；
      · 排头优先级比我高、且它到场还没超过 hold_s → 我让一轮（这就是插队）；
      · 否则（排头优先级不高于我，或它已经等太久）→ 我也可以，避免饿死。

    `strict_tie`（2026-11-14 新增）：同级也要求"我是排头"。默认关闭，因为泳道池里
    排头可能用不上那条刚空出来的 lane（不同上下文绑定不同模型），强行让它会把可用
    资源空转。串行闸门则相反 —— 那把锁对谁都一样，资源唯一 ⇒ 排头一定能用上，于是
    可以也**应该**严格 FIFO。这一层差异源自资源性质，而不是两套纪律。
    """
    if not waiters or ticket not in waiters:
        return True
    now = time.time() if now is None else now
    alive = [t for t in waiters if t.get("expire_at", float("inf")) > now]
    head = min(alive or list(waiters), key=lambda t: (-t.get("prio", 0), t.get("seq", 0)))
    if head is ticket:
        return True
    hp, tp = head.get("prio", 0), ticket.get("prio", 0)
    if hp > tp and (now - head.get("since", now)) <= hold_s:
        return False
    # 同级也让路，但只让给"还没过期"的排头：过期的排头已经不会再来拿了，
    # 还让给它就等于把队列停在一张废票上。
    if strict_tie and hp == tp and head.get("expire_at", float("inf")) > now:
        return False
    return True


def _parse_lanes(raw: str) -> List[dict]:
    """解析 TG_LANES → [{name, model, host, rank, cap}]。非法条目跳过（不抛）。"""
    raw = (raw or "").strip()
    if not raw:
        return []
    lanes: List[dict] = []
    if raw[:1] in "[{":
        try:
            data = json.loads(raw)
        except Exception as e:
            # 这里在模块导入期执行，log() 还没定义 → 只能直接写 stderr
            print(f"⚠️ TG_LANES JSON 解析失败（{e}），泳道池不启用", file=sys.stderr)
            return []
        if isinstance(data, dict):
            data = data.get("lanes") or []
        for i, item in enumerate(data if isinstance(data, list) else []):
            if not isinstance(item, dict) or not item.get("model"):
                continue
            lanes.append({
                "name": str(item.get("name") or item["model"]),
                "model": str(item["model"]),
                "host": str(item.get("host") or "").rstrip("/"),
                "rank": int(item.get("rank") or 100 - i),
                "cap": max(1, int(item.get("cap") or 1)),
            })
        return lanes
    for i, item in enumerate(re.split(r"[,;]", raw)):
        item = item.strip()
        if not item:
            continue
        named = "=" in item
        name, spec = item.split("=", 1) if named else ("", item)
        host = ""
        if "@" in spec:
            spec, host = spec.rsplit("@", 1)
            host = host.strip().rstrip("/")
        parts = [p.strip() for p in spec.split("|")]
        model = parts[0]
        rank = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else 100 - i
        cap = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
        if not model:
            continue
        lanes.append({"name": (name.strip() or model), "model": model,
                      "host": host, "rank": rank, "cap": max(1, cap)})
    return lanes


def _lane_context_key(headers, req: dict) -> str:
    """一个上下文的稳定标识：显式头 > 请求体字段 > 内容指纹。

    指纹取**前两条消息**（system + 首条用户消息）：多轮对话里这两条不变，
    而后续每轮追加的历史会变，所以不能拿整段 messages 去算。
    """
    for h in LANE_CTX_HEADERS:
        v = (headers.get(h) or "").strip() if headers else ""
        if v:
            return "h:" + v[:96]
    for k in LANE_CTX_BODY_KEYS:
        v = req.get(k)
        if isinstance(v, str) and v.strip():
            return f"b:{k}:{v.strip()[:96]}"
    msgs = req.get("messages") or []
    parts = []
    for m in msgs[:2]:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = "".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
        parts.append(f"{m.get('role', '')}\x1f{str(c or '')[:4000]}")
    if not parts:
        parts = [str(req.get("prompt", ""))[:4000]]
    return "fp-" + hashlib.sha1("\x1e".join(parts).encode("utf-8", "replace")).hexdigest()[:12]


class LaneTimeout(Exception):
    """排队等空闲模型超时。"""


class LaneQueueFull(Exception):
    """等待中的上下文已达队列上限。"""


class LanePool:
    """把上下文分派到互不干扰的模型上（一个模型 = 一条泳道）。

    线程安全：所有状态在 `self._cv` 里。典型的"资源池 + 粘性亲和 + FIFO 唤醒"。
    刻意不用每泳道一把 Semaphore：粘性 + 队列上限 + 优先级挑空闲这三件事需要
    在同一把锁里原子地决定，拆成多把锁会造出"两边都以为对方会接"的死角。
    """

    def __init__(self, lanes: List[dict], *, name: str = "", wait_s: int = 0,
                 queue_max: int = 0, sticky: bool = True, sticky_ttl_s: int = 0,
                 ctx_max: int = 0, fail_limit: int = 0, cooldown_s: int = 0,
                 prefer_wait_s: Optional[float] = None, sticky_wait_s: Optional[float] = None,
                 default_spb_s: Optional[float] = None, prio_hold_s: Optional[float] = None):
        self.name = name or LANE_POOL_MODEL
        self.wait_s = float(wait_s) if wait_s else float(LANE_WAIT_S)
        self.queue_max = int(queue_max or LANE_QUEUE_MAX)
        self.sticky = sticky
        self.sticky_ttl_s = int(sticky_ttl_s if sticky_ttl_s is not None else LANE_STICKY_TTL_S)
        self.ctx_max = int(ctx_max or LANE_CTX_MAX)
        self.fail_limit = int(fail_limit or LANE_FAIL_LIMIT)
        self.cooldown_s = float(cooldown_s or LANE_DOWN_COOLDOWN_S)
        self.prefer_wait = (LANE_PREFER_WAIT_S if prefer_wait_s is None
                            else max(0.0, float(prefer_wait_s)))
        self.sticky_wait = (LANE_STICKY_WAIT_S if sticky_wait_s is None
                            else max(0.0, float(sticky_wait_s)))
        self.default_spb = (LANE_DEFAULT_SPB_S if default_spb_s is None
                            else max(1e-5, float(default_spb_s)))
        # 让路窗口：低优先级最多为高优先级让这么久（秒，见 _prio_turn）
        self.prio_hold_s = (LANE_PRIO_HOLD_S if prio_hold_s is None
                            else max(0.0, float(prio_hold_s)))
        self._cv = threading.Condition(threading.Lock())
        self._lanes: List[dict] = []
        self._by_name: Dict[str, dict] = {}
        for spec in lanes or []:
            cap = max(1, int(spec.get("cap", 1)))
            lane = {
                "name": spec["name"], "model": spec["model"], "host": spec.get("host", ""),
                "rank": int(spec.get("rank", 0)), "cap": cap,
                "busy": 0, "served": 0, "failed": 0, "fail_streak": 0,
                "down_until": 0.0, "ctx": None, "wait_sum": 0.0, "wait_max": 0.0,
                "last_used": 0.0,
                # 速度画像：spb = 每生成 token 的实测秒数（EWMA）；未知时用默认值，
                # 于是所有泳道"看起来一样快"，选道退化成按 rank —— 首单的代价。
                # spb_by_conc 是**按并发档位分开**的画像：同一条泳道上，1 个请求和
                # 2 个合批请求的每 token 成本不是一回事（1.44x），混在一起学出来的
                # 是一个谁都不准的平均值。
                "spb": spec.get("spb"), "spb_n": 0,
                "spb_by_conc": {}, "spb_conc_n": {},
                # 并发膨胀倍数（同档实测 spb / 单档 spb）的 EWMA，自动降档的依据
                "ratio_by_conc": {}, "ratio_n": {},
                # eff_cap = 当前**有效**容量（自动降档会把它压到 cap 以下，冷却后试探恢复）
                "eff_cap": cap, "cap_down_until": 0.0, "cap_down_strikes": 0,
                "cap_reason": "",
                "job_ends": [],
                # Ollama 类上游的保活记账（见 keepalive_targets）
                "last_ping": 0.0, "ping_ok": 0, "ping_fail": 0,
            }
            self._lanes.append(lane)
            self._by_name[lane["name"]] = lane
        self._ctx: "OrderedDict[str, tuple]" = OrderedDict()   # ctx -> (lane_name, ts)
        self._waiting = 0
        self._tickets = itertools.count(1)
        # 排队登记簿：{prio, seq, since, expire_at, held}。与 _waiting 的分工 ——
        # _waiting 是"此刻卡在 wait() 里的线程数"（队列上限用它），这里记的是"谁在等、
        # 优先级多高、什么时候来的"，插队判定要用全局视野，所以不等到真阻塞就要登记。
        self._waiters: List[dict] = []
        # 取道时的并发档位（thread-local）：acquire 在请求线程里决定 conc，release 也在
        # 同一个线程里归还，所以不需要把它塞进返回值（返回值是给调用方的 2 元组契约）。
        self._tls = threading.local()
        self._metrics = {"assigns": 0, "queued": 0, "timeouts": 0,
                         "queue_full": 0, "failures": 0, "quarantines": 0,
                         "migrations": 0, "autocap_down": 0, "autocap_trials": 0,
                         # 插队：prio_inserts=高优先级拿到本来该给别人的位置；
                         # prio_holds=有人为更高优先级让路过（含被让的那个自己）
                         "prio_inserts": 0, "prio_holds": 0}

    # ---- 内部：选泳道 ----
    @property
    def enabled(self) -> bool:
        return bool(self._lanes)

    def model_hosts(self) -> List[Tuple[str, str]]:
        """泳道池里可被 auto 直接寻址的 (model, host) 列表（去重，保持配置顺序）。

        为什么要它：auto 的候选池原本只枚举 Ollama(/api/tags) 与 RAPID_MLX_HOSTS，
        于是**通过 TG_LANES 接入的上游完全缺席 auto**——例如 llama-server 直挂的
        GGUF 模型、以及跑在第二个 Ollama 实例上的 gpt-oss。它们能被显式点名，
        却永远进不了自动路由。泳道配置本身就是这些上游的事实来源，这里把它接上。
        host 为空的泳道（默认走 OLLAMA_HOST）不在此列，由 Ollama 列举覆盖。
        """
        out: List[Tuple[str, str]] = []
        seen = set()
        for lane in self._lanes:
            host = (lane.get("host") or "").rstrip("/")
            model = lane.get("model") or ""
            if not host or not model:
                continue
            key = (model, host)
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
        return out

    def _free(self, lane: dict, now: float) -> bool:
        return lane["busy"] < self._cap_of(lane, now) and lane["down_until"] <= now

    # ---- 有效容量：配置容量 → 被实测校准后的容量 ----
    def _cap_of(self, lane: dict, now: float) -> int:
        """当前这条泳道真正能接几路（≤ 配置 cap）。**必须在 self._cv 里调用**。

        冷却到期就试探性恢复：把 eff_cap 还给 cap，记住 reason="trial"。如果上游其实
        一直在排队，接下来的样本会重新把它压下去（strikes 翻倍，冷却变长）；如果上游
        真开了并行，就自然留在高档。这样"上游能力变了"不需要重启网关。
        """
        if lane["cap_down_until"] and now >= lane["cap_down_until"]:
            if lane["eff_cap"] < lane["cap"]:
                lane["eff_cap"] = lane["cap"]
                lane["cap_reason"] = "trial"
                self._metrics["autocap_trials"] += 1
            lane["cap_down_until"] = 0.0
        return lane["eff_cap"]

    def _host_load(self) -> Dict[str, int]:
        """每个 host 上正在跑的请求总数。同一 host = 同一个批处理循环 = 会互相拖慢；
        不同 host 才是 A 类"免费并行"。**必须在 self._cv 里调用**。"""
        load: Dict[str, int] = {}
        for l in self._lanes:
            h = l["host"] or "local"
            load[h] = load.get(h, 0) + l["busy"]
        return load

    def _pick_free(self, now: float):
        """空闲泳道里挑一条：并发档位预测最快者优先，其次 host 最闲的，再其次优先级。"""
        free = [l for l in self._lanes if self._free(l, now)]
        if not free:
            return None
        load = self._host_load()
        return min(free, key=lambda l: (self.spb_at(l, l["busy"] + 1),
                                        load.get(l["host"] or "local", 0), -l["rank"]))

    # ---- 速度画像：一条泳道"每个生成 token 要多少秒"（含 prefill，实测 EWMA）----
    # 为什么需要它：不同模型的速度差可以到 4 倍（125B+MTP 热缓存 ~0.018 s/tok，
    # 27B ~0.065 s/tok）。如果只按优先级分派，把一个请求丢给慢模型，它自己就要多花
    # 3~4 倍时间 —— 实测 3 个上下文并行反而比串行慢（0.96x）。正确的判据是
    # **"在谁那儿先做完"**：等快模型 t 秒 vs 立刻上慢模型，比的是预计完成时间。
    def spb_of(self, lane: dict) -> float:
        """单请求（conc=1）的每 token 秒数 —— 兼容旧语义与外部观测。"""
        return self.spb_at(lane, 1)

    def spb_at(self, lane: dict, conc: int) -> float:
        """**并发档位 conc 下**的每 token 秒数。

        为什么不直接复用单请求画像：往一条已经在跑 1 单的泳道塞第 2 单，那一路的真实
        成本是 1.44x（合批）或 2.0x（排队），不是 1.0x。用 1.0x 去比"等它 vs 上别的
        模型"，会系统性地高估这条泳道 —— 表现就是"两个请求都堆到最快的那条上，把它的
        批处理塞满，而另一台后端在空转"。
        """
        conc = max(1, int(conc or 1))
        table = lane["spb_by_conc"]
        if conc in table:
            return table[conc]
        if conc == 1 or not table:
            base = lane.get("spb")
            return base if base else self.default_spb
        # 没测过这一档：用已知最高档兜底（并发只会更慢，用更低的档会低估成本）。
        known = max(table)
        return table[known]

    def _wait_of(self, lane: dict, now: float) -> float:
        """这条泳道最早什么时候能接下一单（秒）。

        忙着的泳道永远给一个下限（0.05s），不返回 0：预测已经过期（实际比估算更久）
        时 ends[0]-now 会是负数，若就此返回 0，会和"真的空闲"混淆，导致排队逻辑
        一直挑这条其实拿不到的泳道。
        """
        if lane["busy"] < self._cap_of(lane, now):
            return 0.0
        ends = lane["job_ends"]
        if not ends:
            return 0.05
        return max(0.05, ends[0] - now)

    def _pred(self, lane: dict, now: float, est_tokens: int) -> float:
        """预计这条泳道把我的请求做完要多久（秒）。

        速度按"我要加入的那一档并发"取：空泳道 → conc=1（全速）；已经在跑 1 单的
        cap=2 泳道 → conc=2（合批/排队后的真实速率）。这是整套分派的核心等式。
        """
        return (self._wait_of(lane, now)
                + self.spb_at(lane, lane["busy"] + 1) * max(1, est_tokens))

    def _overdue(self, lane: dict, now: float) -> bool:
        """忙着的泳道是否已经超过预计完成时间（= 估算不准，别再为它等）。"""
        if lane["busy"] < self._cap_of(lane, now):
            return False
        ends = lane["job_ends"]
        return (not ends) or ends[0] <= now

    def _select(self, ctx: str, forced: str, now: float, est_tokens: int,
                allow_top_wait: bool = True):
        """选一条泳道，返回 (lane, reason)。lane=None 表示当前没有任何可用泳道。"""
        if forced:
            return self._by_name.get(forced), "forced"
        if self.sticky:
            rec = self._ctx.get(ctx)
            if rec and (self.sticky_ttl_s <= 0 or now - rec[1] <= self.sticky_ttl_s):
                lane = self._by_name.get(rec[0])
                if lane is not None and lane["down_until"] <= now:
                    return lane, "sticky"      # 粘性优先：忙也等它
            elif rec:
                self._ctx.pop(ctx, None)        # 粘性过期 → 当新上下文
        usable = [l for l in self._lanes if l["down_until"] <= now]
        if not usable:
            return None, "down"
        # 优先级最高的那条马上（prefer_wait 内）就空出来 → 等它，别急着降级。
        # 注意这里要求它**确实满了**（_wait_of > 0）：如果它本来就还能接（cap>1 且
        # busy<cap），就不该走"等它"的捷径 —— 那样会绕开并发档位成本，把第二个请求
        # 又塞进同一条泳道，而另一台后端在空转。空闲的情况交给下面的预测比较。
        top = max(usable, key=lambda l: (l["rank"], -l["busy"]))
        if (allow_top_wait and self._wait_of(top, now) > 0
                and not self._overdue(top, now)
                and self._wait_of(top, now) <= self.prefer_wait):
            return top, "top"
        load = self._host_load()
        return min(usable, key=lambda l: (self._pred(l, now, est_tokens),
                                          load.get(l["host"] or "local", 0),
                                          -l["rank"])), "pred"

    def _bind(self, ctx: str, lane_name: str):
        if not self.sticky:
            return
        self._ctx[ctx] = (lane_name, time.time())
        self._ctx.move_to_end(ctx)
        while len(self._ctx) > self.ctx_max:
            self._ctx.popitem(last=False)

    # ---- Ollama 类上游保活 ----
    def keepalive_targets(self, now: float, interval_s: float):
        """挑出这次该"拍一下"的泳道：只含用过、当前空闲、非 MLX 上游的。

        MLX 侧（gmlx）靠 `pin: true` 常驻，不需要也不该被 /api/generate 打扰。
        返回的是副本，调用方在锁外发 HTTP，不会拖住取道。
        """
        if interval_s <= 0:
            return []
        out = []
        with self._cv:
            for lane in self._lanes:
                if lane["busy"] >= self._cap_of(lane, now) or lane["down_until"] > now:
                    continue                       # 正在跑/隔离中：本来就热，或别添乱
                if lane["last_used"] <= 0:
                    continue                       # 从没接过单：不值得为它预占内存
                host = (lane["host"] or "").rstrip("/")
                if host and host in RAPID_MLX_HOSTS:
                    continue                       # MLX 上游：pin 常驻，跳过
                if host and host in LANE_NO_KEEPALIVE_HOSTS:
                    continue                       # llama-server 类：无 /api/generate，且本就常驻
                if now - lane["last_ping"] < interval_s:
                    continue
                lane["last_ping"] = now
                out.append(dict(lane))
        return out

    def note_ping(self, lane_name: str, ok: bool):
        with self._cv:
            lane = self._by_name.get(lane_name)
            if lane is None:
                return
            if ok:
                lane["ping_ok"] += 1
            else:
                lane["ping_fail"] += 1

    # ---- 对外 ----
    def admit_conc(self) -> int:
        """本线程刚取到那一单"加入时的并发档位"（acquire 写在 thread-local 里）。

        为什么不是让 acquire 返回三元组：调用方和 76 个既有断言都按 2 元组解包，
        为了一个只给画像用的标签去破坏这个契约不值得。
        """
        return max(1, int(getattr(self._tls, "conc", 1) or 1))

    def acquire(self, ctx: str, *, lane: str = "", timeout: Optional[float] = None,
                est_tokens: int = 0, priority: int = 0):
        """取一条泳道。返回 (lane_dict, 等待秒数)；超时/队满抛异常。

        `priority > 0` 时**可以插队**：允许越过先到的低优先级等待者，去拿刚空出来的
        泳道。这个判定只发生在 `_prio_turn` 一处，所以不存在"某条支路绕过优先级"。
        普通（0）与低优先级（<0）的语义不变：先来后到，超时/队满照旧。
        """
        limit = self.wait_s if timeout is None else float(timeout)
        deadline = time.monotonic() + limit
        t0 = time.monotonic()
        t_pref = None
        t_sticky = None
        with self._cv:
            # 一进来就登记，而不是等真要 wait() 时才登记：插队判定需要"谁在等"的全局
            # 视野，晚登记等于两只手同时摸最后一块，优先级来不及生效。
            # expire_at 用 wall clock，和 _prio_turn 的比较基准保持一致。
            ticket = {"prio": _norm_prio(priority), "seq": next(self._tickets),
                      "since": time.time(), "expire_at": time.time() + limit,
                      "held": False}
            self._waiters.append(ticket)
            try:
                while True:
                    now = time.time()
                    # 插队：有更高优先级的请求在等，且它还没等过头 → 我先让一轮。
                    # 只让"抢"这一步，不停表：deadline 照走，该超时还是超时。
                    if not _prio_turn(self._waiters, ticket, self.prio_hold_s, now):
                        if not ticket["held"]:
                            ticket["held"] = True
                            self._metrics["prio_holds"] += 1
                        if time.monotonic() >= deadline:
                            self._metrics["timeouts"] += 1
                            raise LaneTimeout(
                                f"等待空闲模型超过 {limit:g}s（{len(self._lanes)} 条泳道全忙，"
                                f"队列 {self._waiting}，优先级 {ticket['prio']}）")
                        # 20ms：足够让被让路的那个线程在同一轮 notify 里拿到资源，
                        # 又不至于把让路变成"空转吃 CPU"。
                        self._cv.wait(min(max(deadline - time.monotonic(), 0.01), 0.02))
                        continue
                    # 粘性上下文等太久 + 别的模型空着 → 允许改派（默认关，见 LANE_STICKY_WAIT_S）
                    if self.sticky_wait > 0 and not lane:
                        _rec = self._ctx.get(ctx)
                        _bl = self._by_name.get(_rec[0]) if _rec else None
                        if _bl is not None and _bl["busy"] >= self._cap_of(_bl, now) and self._pick_free(now) is not None:
                            if t_sticky is None:
                                t_sticky = now + self.sticky_wait
                            if now >= t_sticky:
                                self._ctx.pop(ctx, None)
                                self._metrics["migrations"] += 1
                                log(f"↔️ 上下文 {ctx} 等 {_bl['name']} 超过 {self.sticky_wait:g}s，改派")
                            else:
                                self._cv.wait(min(0.2, max(t_sticky - now, 0.01)))
                                continue
                    chosen, why = self._select(ctx, lane, now, est_tokens,
                                               allow_top_wait=(t_pref is None or now < t_pref))
                    if why == "top" and chosen is not None and chosen["busy"] >= self._cap_of(chosen, now) and t_pref is None:
                        # 开始等"最好的那条"，等满 prefer_wait 还没空出来就改看预测
                        t_pref = now + self.prefer_wait
                    if chosen is not None and chosen["busy"] < self._cap_of(chosen, now):
                        chosen["busy"] += 1
                        chosen["last_used"] = now
                        chosen["ctx"] = ctx
                        # 记下预计占用时长：队列里的后来者据此算"在谁那儿先做完"。
                        # 用**加入后这一档**的速率（合批后每 token 更慢），否则一条 cap=2 的
                        # 泳道会被算成两单都能全速跑完，排队者会误以为它马上就空。
                        chosen["job_ends"].append(
                            now + max(0.05, self.spb_at(chosen, chosen["busy"]) * max(1, est_tokens)))
                        chosen["job_ends"].sort()
                        self._bind(ctx, chosen["name"])
                        self._tls.conc = chosen["busy"]      # release 里学"这一档"的画像
                        waited = time.monotonic() - t0
                        chosen["wait_sum"] += waited
                        chosen["wait_max"] = max(chosen["wait_max"], waited)
                        self._metrics["assigns"] += 1
                        if waited > 0.05:
                            self._metrics["queued"] += 1
                        if ticket["prio"] > 0 and waited > 0.05:
                            # 只统计"等了才拿到"的高优先级：没等就拿到不算插队，
                            # 否则这个计数会随流量线性涨，看不出插队是否真的发生。
                            self._metrics["prio_inserts"] += 1
                            log(f"⏩ 优先级 {ticket['prio']} 插队拿到泳道 {chosen['name']}"
                                f"（等 {waited:.2f}s，队列 {len(self._waiters)}）")
                        return chosen, waited
                    if time.monotonic() >= deadline:
                        self._metrics["timeouts"] += 1
                        raise LaneTimeout(
                            f"等待空闲模型超过 {limit:g}s（{len(self._lanes)} 条泳道全忙，"
                            f"队列 {self._waiting}）")
                    # 队满只挡普通请求：VIP 的等待窗口本来就短，被"队满"拒掉等于插队
                    # 功能在最需要的时候失效。代价是队列上界对 VIP 不严格，可接受。
                    if self._waiting >= self.queue_max and ticket["prio"] <= 0:
                        self._metrics["queue_full"] += 1
                        raise LaneQueueFull(f"等待队列已满（{self.queue_max}），请稍后重试")
                    self._waiting += 1
                    try:
                        # 短轮询：任何一次 release 都会 notify，这里只是防丢通知的兜底
                        self._cv.wait(min(max(deadline - time.monotonic(), 0.01), 0.05))
                    finally:
                        self._waiting -= 1
            finally:
                try:
                    self._waiters.remove(ticket)
                except ValueError:
                    pass

    def release(self, lane: dict, *, error: bool = False, tokens: int = 0,
                elapsed: float = 0.0, conc: int = 0):
        _conc_hint = int(conc or getattr(self._tls, "conc", 0) or 0)
        self._tls.conc = 0          # 用掉即清：同一线程连着归还两单时，第二单不能沿用第一单的档位
        with self._cv:
            lane["busy"] = max(0, lane["busy"] - 1)
            lane["ctx"] = None
            lane["served"] += 1
            if lane["job_ends"]:
                lane["job_ends"].pop(0)
            # 更新速度画像。为什么门槛是 32 token 而不是 8：
            # elapsed 里含 prefill，工具调用那种"长 schema + 20 token 正文"的请求，
            # 实测给 125B 学出 0.0948 s/tok（≈10 tok/s，真值 98）—— 单样本把这条
            # 泳道的画像拉垮 10 倍，要 5 个正常样本才纠回来。样本长一些，prefill 占比
            # 就摊薄了。上下限再兜一道：冷 prefill 的 20k 上下文会算出 0.5 s/tok。
            if tokens >= LANE_SAMPLE_MIN_TOKENS and elapsed > 0:
                k = max(1, _conc_hint or 1)
                s = min(0.2, max(0.002, elapsed / tokens))
                prev = lane["spb_by_conc"].get(k)
                lane["spb_by_conc"][k] = s if prev is None else (0.7 * prev + 0.3 * s)
                lane["spb_conc_n"][k] = lane["spb_conc_n"].get(k, 0) + 1
                if k == 1:
                    # 单请求画像仍是"最快能多快"的基准，兼容旧的 spb/spb_n 观测
                    lane["spb"] = lane["spb_by_conc"][1]
                    lane["spb_n"] += 1
                else:
                    self._maybe_downshift(lane, k, s)
            if error:
                lane["failed"] += 1
                lane["fail_streak"] += 1
                self._metrics["failures"] += 1
                if lane["fail_streak"] >= self.fail_limit:
                    lane["down_until"] = time.time() + self.cooldown_s
                    lane["fail_streak"] = 0
                    self._metrics["quarantines"] += 1
                    dropped = [c for c, (n, _t) in self._ctx.items() if n == lane["name"]]
                    for c in dropped:
                        self._ctx.pop(c, None)
                    log(f"🚧 泳道 {lane['name']} 连续失败，隔离 {self.cooldown_s}s"
                        f"（{len(dropped)} 个上下文改派）")
            else:
                lane["fail_streak"] = 0
            self._cv.notify_all()

    def _maybe_downshift(self, lane: dict, conc: int, s: float):
        """并发档位实测比单档慢太多 → 判定"上游其实在排队"，把有效容量压回去。

        判据：ratio = 本档 spb / 单档 spb。实测边界很干净 ——
          合批（NUM_PARALLEL>=conc）：1.44x；排队（NUM_PARALLEL=1）：2.0x。
        所以默认阈值 1.75 两边都留了余量，还要 EWMA + 连续 N 个样本才动手。
        **必须在 self._cv 里调用**（由 release 持有）。
        """
        if not LANE_AUTOCAP:
            return
        base = lane["spb_by_conc"].get(1)
        if not base or lane["spb_conc_n"].get(1, 0) < 1:
            return                     # 单档还没测过，比不出倍数，先别动容量
        ratio = min(4.0, max(0.2, s / base))
        prev = lane["ratio_by_conc"].get(conc)
        lane["ratio_by_conc"][conc] = ratio if prev is None else (0.6 * prev + 0.4 * ratio)
        lane["ratio_n"][conc] = lane["ratio_n"].get(conc, 0) + 1
        if lane["ratio_n"][conc] < LANE_AUTOCAP_SAMPLES:
            return
        if lane["ratio_by_conc"][conc] < LANE_AUTOCAP_RATIO:
            return
        if lane["eff_cap"] < conc:
            return                     # 已经压到更低档了，别再重复降
        lane["eff_cap"] = max(1, conc - 1)
        lane["cap_down_strikes"] += 1
        cool = LANE_AUTOCAP_COOLDOWN_S * (2 ** min(3, lane["cap_down_strikes"] - 1))
        lane["cap_down_until"] = time.time() + cool
        lane["cap_reason"] = f"conc{conc} x{lane['ratio_by_conc'][conc]:.2f}"
        lane["ratio_n"][conc] = 0       # 降档后重新计数，避免同一批证据连着触发
        self._metrics["autocap_down"] += 1
        log(f"🔽 泳道 {lane['name']} 并发 {conc} 档实测慢 {lane['ratio_by_conc'][conc]:.2f}x"
            f"（上游并行度可能只有 {lane['eff_cap']}），有效容量 {lane['cap']}→{lane['eff_cap']}，"
            f"{cool:.0f}s 后试探恢复")

    def snapshot(self) -> dict:
        now = time.time()
        with self._cv:
            lanes = []
            for lane in self._lanes:
                lanes.append({
                    "name": lane["name"], "model": lane["model"], "host": lane["host"],
                    "rank": lane["rank"], "cap": lane["cap"], "busy": lane["busy"],
                    # eff_cap < cap 说明自动降档在起作用（上游并行度不够）；cap_reason
                    # 直接写着证据（例如 "conc2 x2.04"），排障时不用翻日志。
                    "eff_cap": self._cap_of(lane, now), "cap_reason": lane["cap_reason"],
                    "cap_down_for_s": round(max(0.0, lane["cap_down_until"] - now), 1),
                    "served": lane["served"], "failed": lane["failed"],
                    "current_context": lane["ctx"],
                    "avg_wait_s": round(lane["wait_sum"] / lane["served"], 3) if lane["served"] else 0,
                    "max_wait_s": round(lane["wait_max"], 3),
                    "spb_s_per_tok": round(self.spb_of(lane), 4),
                    "spb_by_conc": {str(k): round(v, 4) for k, v in sorted(lane["spb_by_conc"].items())},
                    "conc_ratio": {str(k): round(v, 2) for k, v in sorted(lane["ratio_by_conc"].items())},
                    "spb_samples": lane["spb_n"],
                    "est_wait_s": round(self._wait_of(lane, now), 2),
                    "down_for_s": round(max(0.0, lane["down_until"] - now), 1),
                    "idle_for_s": round(now - lane["last_used"], 1) if lane["last_used"] else None,
                    "ping_ok": lane["ping_ok"], "ping_fail": lane["ping_fail"],
                    "last_ping_for_s": (round(now - lane["last_ping"], 1)
                                        if lane["last_ping"] else None),
                })
            return {
                "pool_model": self.name, "enabled": self.enabled,
                "wait_s": self.wait_s, "queue_max": self.queue_max,
                "sticky": self.sticky, "sticky_ttl_s": self.sticky_ttl_s,
                "prefer_wait_s": round(self.prefer_wait, 3),
                "keepalive_s": LANE_KEEPALIVE_S,
                "autocap": {"on": bool(LANE_AUTOCAP), "ratio": LANE_AUTOCAP_RATIO,
                            "samples": LANE_AUTOCAP_SAMPLES,
                            "cooldown_s": LANE_AUTOCAP_COOLDOWN_S},
                "waiting": self._waiting, "contexts": len(self._ctx),
                # 优先级（插队）观测：让路窗口 + 当前队列里各优先级的人数。
                # 只有"高优先级是否真的插到了队"这个问题需要看 metrics.prio_inserts，
                # 其余（谁在等、多高、等多久）看这里。
                "priority": {
                    "hold_s": self.prio_hold_s,
                    "waiters": [{"prio": t["prio"], "seq": t["seq"],
                                 "age_s": round(now - t["since"], 2)}
                                for t in sorted(self._waiters,
                                                key=lambda t: (-t["prio"], t["seq"]))][:8],
                },
                "lanes": lanes, "metrics": dict(self._metrics),
            }


LANE_POOL = LanePool(_parse_lanes(os.environ.get("TG_LANES", "")),
                     name=LANE_POOL_MODEL, sticky=LANE_STICKY,
                     sticky_ttl_s=LANE_STICKY_TTL_S)


# ==========================

# 全局运行时状态
# state_lock 同时是 Condition：并发槽被占满时，高优先级请求要在这里**等**一个空位，
# 释放侧必须能唤醒它。`with state_lock:` 的写法与原来的 Lock 完全兼容。
state_lock = threading.Condition(threading.Lock())
key_qps_bucket: Dict[str, List[float]] = defaultdict(list)  # 每个 key 的请求时间戳
active_concurrency = 0
# 并发槽的等位登记簿（结构与泳道队列一致，插队判定共用 _prio_turn）
_conc_waiters: List[dict] = []
_conc_seq = itertools.count(1)

# ── 并发槽位回收 ─────────────────────────────────────────────────────────────
# 踩过的坑（真实事故）：客户端（挂机 bot）自己有步进预算，超时就断开重来；而网关这边
# 一旦上游还没回完，处理线程会一直阻塞到 read_timeout 才走 finally 释放槽位。
# 结果：一批"客户端已经走了"的请求把 active_concurrency 长期顶在 max_concurrency 上，
# 之后所有请求（包括健康的客户端）都拿到瞬时 429 —— 全局假死，且重启前无法自愈。
# 这里的做法：登记每个在飞请求的客户端 socket，后台每分钟巡检一次，发现对端已读关闭
# （select 可读 + MSG_PEEK 得到 b""）就立刻回收槽位，不再等上游。
# 这与"改小 read_timeout"是互补的两件事：reaper 处理"人早走了"，read_timeout 兜底"真卡住"。
_active_reqs: Dict[int, dict] = {}
_req_seq = itertools.count(1)
REAPER_INTERVAL_S = 5

# ── 上游模型清单巡检 ─────────────────────────────────────────────────────────
# 踩过的坑：模型被删掉（或被 `ollama rm` / 磁盘清理带走）之后，网关的缓存只在
# 有请求进来时才顺便刷新；而刷新失败时又"保留上一次非空结果"，于是**删掉的模型
# 会长期赖在候选池里**，auto 一直选中它、每次都被上游 404，再靠熔断挡 120s，
# 120s 后又重来一遍 —— 用户侧看到的就是"每两分钟白等一轮"。
# 这里起一个独立的巡检线程：按固定间隔无条件下拉一次清单，
#   · 上游**明确答复**（哪怕空集）→ 直接覆盖缓存，删掉的模型立刻消失；
#   · 网络失败（未知）→ 保留旧缓存，不能因为一次抖动就把候选池清空；
#   · 清单变化时顺带清理熔断表 / 能力缓存里对已经不存在的模型的记录。
MODEL_REFRESH_INTERVAL_S = _env_num("TG_MODEL_REFRESH_INTERVAL", 60, minimum=0)

# `/v1/models` 与 `/api/tags` 直接读缓存的陈旧容忍度（秒）。
# 旧实现每次列举都现场向上游发 1 + len(RAPID_MLX_HOSTS) 个同步请求（各 timeout=3s），
# 有两个后果：① 客户端轮询列表时每次可能阻塞数秒；② 任一上游抖动，`except: pass`
# 就会让列表**静默少几个模型**（甚至只剩 auto）——客户端据此缓存的结果也会跟着错。
# 现在列举只读缓存：超过这个陈旧度就**后台**触发一次刷新（不阻塞本次响应），
# 因此删掉的模型最多在一个 TTL + 一次探测耗时内从列表消失，而在的模型不会因抖动请假。
MODEL_LIST_TTL_S = _env_num("TG_MODEL_LIST_TTL", 5, minimum=0)


def _conc_limit() -> int:
    """当前全局并发上限（配置文件热改后立刻生效，不必算缓存）。"""
    try:
        return max(1, int(_cfg["global"]["max_concurrency"]))
    except Exception:
        return max(1, int(DEFAULT_MAX_CONCURRENCY))


def _acquire_conc_slot(priority: int = 0, wait_s: float = 0.0):
    """取一个全局并发槽，返回 (ok, how, waited_s)；how ∈ direct|queued|busy|timeout。

    与泳道队列的分工：泳道队列等的是"某个模型空出来"（可能几十秒），这里等的是网关
    自己的并发上限（默认 10，远大于泳道容量 3）。所以这个等待窗口很短 —— 它存在的
    意义只是别让高优先级请求被一个瞬时打满的槽位直接 429 掉。

    普通请求维持原语义：槽满就 busy，让客户端快速失败并退避。唯一例外是"槽里其实有
    空位、但队列里有 VIP 在等"时让 0.25s —— 否则刚空出来的槽会被恰好路过的普通请求
    抢走，插队就成了摆设。
    """
    global active_concurrency
    prio = _norm_prio(priority)
    t0 = time.monotonic()
    with state_lock:
        if prio <= 0 and active_concurrency >= _conc_limit():
            return False, "busy", 0.0
        budget = max(0.0, wait_s) if prio > 0 else min(KEY_PRIO_YIELD_S, max(0.0, wait_s))
        ticket = {"prio": prio, "seq": next(_conc_seq), "since": time.time(),
                  "expire_at": time.time() + budget}
        _conc_waiters.append(ticket)
        try:
            while True:
                if (active_concurrency < _conc_limit()
                        and _prio_turn(_conc_waiters, ticket, LANE_PRIO_HOLD_S)):
                    active_concurrency += 1
                    waited = time.monotonic() - t0
                    return True, ("queued" if waited > 0.05 else "direct"), waited
                remain = budget - (time.monotonic() - t0)
                if remain <= 0:
                    return False, ("timeout" if prio > 0 else "busy"), time.monotonic() - t0
                state_lock.wait(min(remain, 0.1))
        finally:
            try:
                _conc_waiters.remove(ticket)
            except ValueError:
                pass


def _drop_active_req(rid: int):
    """归还一个并发槽并唤醒等位者（请求 finally 与 reaper 共用）。

    用 notify_all 而不是 notify：等位者里普通请求和 VIP 混在一起，谁该先上由
    `_prio_turn` 在醒来之后判定；notify(1) 可能刚好叫醒一个注定要让路的线程，
    白白多转一圈（还顺手把真正该上的那个漏掉）。
    """
    global active_concurrency
    with state_lock:
        e = _active_reqs.pop(rid, None)
        if e is None or not e.get("freed"):
            active_concurrency = max(0, active_concurrency - 1)
        state_lock.notify_all()


def _slots_free_by_client_gone() -> int:
    """回收所有"客户端已断开"的在飞请求槽位，返回回收个数。"""
    global active_concurrency
    freed = 0
    with state_lock:
        for rid, e in list(_active_reqs.items()):
            sock = e.get("sock")
            gone = False
            if sock is None:
                gone = True
            else:
                try:
                    if sock.fileno() < 0:
                        gone = True
                    else:
                        r, _, _ = select.select([sock], [], [], 0)
                        if r:
                            try:
                                if sock.recv(1, socket.MSG_PEEK) == b"":
                                    gone = True
                            except (BlockingIOError, InterruptedError):
                                pass
                            except Exception:
                                gone = True
                except Exception:
                    gone = True
            if gone:
                e = _active_reqs.pop(rid, None)
                if e and not e.get("freed"):
                    e["freed"] = True
                    active_concurrency = max(0, active_concurrency - 1)
                    freed += 1
        if freed:
            # 回收出来的槽位必须唤醒等位者，否则"客户端走了"这件事对 VIP 仍然不可见，
            # 它要等到下一个请求自己结束才可能拿到位置。
            state_lock.notify_all()
    return freed


def _reaper_loop():
    while True:
        time.sleep(REAPER_INTERVAL_S)
        try:
            n = _slots_free_by_client_gone()
            if n:
                log(f"♻️  回收 {n} 个「客户端已断开」的并发槽位（客户端早走了，上游还在跑）")
        except Exception as e:
            log(f"⚠️ 槽位回收巡检异常: {type(e).__name__}: {e}")

# Rapid-MLX 熔断状态：连续 OOM 错误计数 + 最后错误时间
# 连续 >= 3 次 OOM → 下一次 Rapid-MLX 请求自动延迟 500-1500ms 给服务喘息
_mlx_circuit_lock = threading.Lock()
_mlx_oom_count: Dict[str, int] = defaultdict(int)       # {host: 连续 OOM 次数}
_mlx_last_oom_ts: Dict[str, float] = {}                  # {host: 最后 OOM 时间戳}
MLX_CIRCUIT_THRESHOLD = 3                                 # 连续 OOM 多少次触发半熔断
MLX_CIRCUIT_DELAY_BASE = 0.5                              # 半熔断基础延迟秒数
MLX_CIRCUIT_COOLDOWN = 30                                 # OOM 后 30s 内持续计数，超过则归零

_MODEL_CONTEXT_WINDOWS: Dict[str, int] = {
    "*": 262144,
    # Qwen3.8 两档（当前架构）。值必须与上游实际开的窗口一致：给大了网关不会提前截断，
    # 客户端发超长上下文时上游才报 400；给小了则每次长上下文都被无谓截掉。
    "qwen3.8:27b": 262144,          # Ollama，原生 262144
    "qwen3.8-flash-125b": 131072,   # llama-server --ctx-size 131072
    # flash-next（gmlx :8090，MTP 投机）：上游物理窗口 262144，但这里放的是**操作上限**，
    # 不是物理窗口。二者故意不同，原因见 2026-11-15 的实测：
    #   prefill 实测 ~796 tok/s（79872-34816=45156 tok / 56s），
    #   139332 token 的上下文纯 prefill 就要 175s，
    #   而 dsh 客户端 122.7s 就断开 → 客户端永远拿不到回复，
    #   同时该请求还占住串行锁 104~214s（日志里那些「串行排队 N 秒后放行」）。
    #
    # 口径修正（2026-11-15 二次）：这个上限现在约束的是**发出的总 prompt**，
    # 即 messages + tools + max_tokens + safety，而不再只约束 messages。
    #   旧口径的漏洞：tools 数组（dsh 带 235 个工具，约 2 万 token）完全不计，
    #   于是"设 48k 实际发 72k"（实测 65020~72648），上限形同虚设。
    # 因此默认值从 49152 提到 73728，理由是这个数**恰好等于一直在跑、且延迟可接受
    # 的实际总量**（实测 p=65020~72648，缓存命中 88~96%，ttft 5~12s），
    # 提上去等于"把已经验证过的行为用真正的闸门锁住"，不引入延迟回归。
    #
    # 历史预算的算式（部署时按 T=20000 估算）：
    #   avail = C - T = 53728
    #   截短水位 = 0.7 × avail ≈ 37610
    #   留给历史 ≈ 37610 - max_tokens(8192) - safety(4096) ≈ 25300 token
    # 想留更多历史就直接调大 C，代价是最坏情况冷启动 prefill ≈ C/796 秒：
    #   C=73728 → 93s（安全，客户端耐心 122s）
    #   C=98304 → 123s（已越过客户端耐心，截短后那一轮必然超时，别这么配）
    "qwen3.8-flash-next": _env_num("TG_FLASH_CTX_CAP", 73728, minimum=16384, maximum=262144),
}


# 触发截短后删到 context 的百分之多少（滞回水位）。见 _fit_messages_to_budget 里的说明：
# APC 前缀缓存只在**前缀不变**时命中，删一次就删到位才能让接下来若干轮都命中。
# 1.0 = 关闭滞回（删到刚好装下，每轮都重新 prefill，别这么配）。
_CTX_TRUNC_TARGET = _env_num("TG_CTX_TRUNC_TARGET", 0.7, cast=float,
                             minimum=0.3, maximum=1.0)

# 是否把 tools/functions 的固定开销计入上下文预算（默认开）。
# 关掉它就退回 2026-11-15 之前的行为：上限只约束 messages，实际发出的 prompt
# 会比上限多出一个工具表的大小（dsh 场景约 2 万）。留这个开关是为了在
# "工具表异常巨大、把历史挤没了" 时可以立刻退回，而不必回滚代码。
_CTX_COUNT_TOOLS = _env_num("TG_CTX_COUNT_TOOLS", 1, minimum=0, maximum=1)


# ========== 上下文预算：token 估算 / 按轮裁剪 / 装进窗口 ==========
# 这三个函数刻意放在模块级而不是内联进 do_POST：内联版本无法单测，
# 而这段逻辑一旦算错就是「要么截过头丢上下文，要么压爆输出预算」，
# 只能靠 tests/test_context_truncation.py 兜住。

def _est_text_tokens(s: str) -> int:
    """估算一段纯文本的 token 数（与 _est_msg_tokens 共用同一套标定常数）。

    独立成函数是为了给 tools 数组复用：工具 schema 是 JSON，全 ASCII 为主，
    若沿用旧的 len*1.1 会被高估近 4 倍，直接把历史砍光。
    """
    if not s:
        return 0
    # len(utf8) - len(str) = 多字节字符带来的额外字节；3 字节 CJK 每个贡献 2。
    # 用 C 层编码替代逐字符 Python 循环，25 万字符的长上下文也不会拖慢请求。
    _extra = len(s.encode("utf-8", "ignore")) - len(s)
    _wide = _extra / 2.0                 # ≈ 非 ASCII 字符数（CJK / 全角）
    _ascii = max(0.0, len(s) - _wide)
    return max(1, int(_wide / 1.7 + _ascii / 3.8) + 1)


def _est_tools_tokens(tools) -> int:
    """估算 tools（或旧式 functions）数组占用的 token。

    为什么必须计：这个开销是**每轮都发**的固定成本。dsh 挂了 235 个工具，
    schema 约 2 万 token；2026-11-15 实测 TG_FLASH_CTX_CAP=49152 生效时，
    上游真实 prompt 仍是 65020~72648 —— 差额就是这个数组。
    不计入的后果是上限形同虚设：设 48k 实际发 72k，prefill 时间按 72k 算。

    实现取舍：直接 json.dumps 后按文本估。逐字段递归统计也能做，但 dumps 会把
    引号、逗号、括号这些结构字符一并计上（上游确实要为它们付 token），更准。
    235 个工具 dumps 约 1~3ms，相对 10 秒量级的 prefill 可忽略。
    """
    if not tools:
        return 0
    if isinstance(tools, dict):          # 极少数客户端把 tools 传成映射
        try:
            tools = list(tools.values())
        except Exception:
            return 0
    if not isinstance(tools, list):
        return 0
    try:
        raw = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return 0
    return _est_text_tokens(raw)


def _est_msg_tokens(m: dict) -> int:
    """估算单条消息的 token 数。

    常数来自实测标定，不是拍脑袋：
      · 中文（Qwen3 分词器）≈ 1.7 char/token
          - 2026-11-15 08:02 线上会话：234291 字符 → 上游 139332 token（1.68）
          - 2026-11-15 08:15 验证请求：26448 字符 → 上游 13227 token（2.00）
      · ASCII（英文/代码/JSON）≈ 3.8 char/token
    历史教训：旧版统一 `len(c)*1.1`（假设 0.91 char/token）对这两种内容都高估
    1.85~2.1 倍。高估的后果不是"更安全"，而是判断失真——2026-11-15 08:15 实测
    一次请求被估成 27771，真实只有 13227，白丢了 4 轮可用上下文。
    """
    c = m.get("content", "")
    _img_tokens = 0
    if isinstance(c, list):
        # 图片块单独计费：VLM 一张图在 prefill 里通常是几百到上千 token，
        # 旧版把整个 list join 成文本后按 0 计（空串 → 1 token），
        # 于是"纯图片请求"在预算里等于不存在，48k 上限对它形同虚设。
        _img_tokens = 1024 * sum(
            1 for p in c
            if isinstance(p, dict) and p.get("type") in ("image", "image_url", "input_image")
        )
        c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
    if not isinstance(c, str):
        return 4          # 未知结构，按固定开销计
    if not c:
        return max(1, _img_tokens)
    return max(1, _est_text_tokens(c) + _img_tokens)


def _drop_oldest_turn(msgs: list) -> int:
    """删掉最老的一整轮（index 1 → 下一条 user 之前），返回被删的 token 估算。

    为什么按"轮"删而不是逐条 pop：assistant.tool_calls 与紧随其后的 role=tool 结果
    是一对，被切开后上游直接 400（tool message must follow assistant with
    tool_calls）。逐条删在工具型会话里必然踩这个坑，而 dsh 恰好全是工具调用。
    返回 0 表示已无可删（只剩当前轮），由调用方转为压输出预算。
    """
    if len(msgs) <= 2:
        return 0
    j = 2
    while j < len(msgs) - 1 and msgs[j].get("role") != "user":
        j += 1
    if j >= len(msgs) - 1:
        return 0
    dropped = msgs[1:j]
    del msgs[1:j]
    return sum(_est_msg_tokens(m) for m in dropped)


def _fit_messages_to_budget(msgs: list, context: int, max_tokens: int,
                            min_max_tokens: int = 0, safety: int = 4096,
                            target_ratio: float = 0.7, tool_tokens: int = 0) -> dict:
    """把 messages 按预算裁剪到能装进 context，返回决策结果（不改 max_tokens 之外的字段）。

    两条顺序都是踩过坑才定下来的：

    1) **先删历史，再压输出**。
       2026-11-15 08:02 实例：工具请求已把 max_tokens 提到 8192，旧逻辑又把它压到 328，
       结果工具调用参数被截成半截 JSON（客户端只看到解析失败）。
       所以输出预算有下限 _out_floor；实在装不下才降到 256。

    2) **删就删到 target_ratio 以下，不要"刚刚装得下"**（滞回）。
       上游 gmlx 的 APC 是前缀缓存，而**追加消息不改变前缀、删消息才会**。
       若每轮只删到刚好装下，下一轮多一条消息就又要再删一轮 → 前缀每轮都变 →
       cached_tokens 恒为 0。实测证据（2026-11-15）：
         · 未截短的同会话：p=142474 cached=141942（99.6%），ttft 2.15s
         · 截短后的请求：p=16402 / p=32542，两条 cached 全是 0，ttft 20~41s
       删到 70% 之后，接下来若干轮只是追加，前缀逐字节一致 → 命中率回到 99%，
       ttft 从 40s 量级回到 2s 量级。

    返回 dict：{max_tokens, truncated, dropped_turns, prompt_tokens, squeezed,
                tool_tokens, avail}

    tool_tokens（2026-11-15 补）：
      上下文预算必须扣掉 **每轮固定开销** 才算得对。dsh 带 235 个工具，schema 约
      2 万 token，旧版完全没计——于是 TG_FLASH_CTX_CAP=49152 生效时，上游真实
      prompt 仍是 65020~72648，上限形同虚设（prefill 按 72k 而不是 48k 计）。
      扣掉之后 avail = context - tool_tokens，才是真正留给 messages 的空间。
    """
    fixed = max(0, int(tool_tokens or 0))
    # 固定开销吃掉整窗口的极端情形（工具表比上限还大）也要保住一个可用的窗口，
    # 否则 hard_max 会变成负数，max_tokens 直接被算成 0，请求必然失败。
    avail = max(safety + 512, context - fixed)
    hard_max = avail - safety
    truncated = False
    dropped_turns = 0

    if max_tokens > hard_max:
        max_tokens = int(hard_max)
        truncated = True

    # _out_floor 取 min(工具预算, context//6)：工具预算默认 8192，
    # context//6 在 C=73728 时是 12288，min 之后仍是 8192，不会挤压工具调用。
    # 用 context 而不是 avail 计算是有意的：输出预算是"客户端要多少"的语义，
    # 不该因为工具表变大就跟着缩水（缩水的责任在删历史，不在压输出）。
    _out_floor = min(min_max_tokens or 1024, max(512, context // 6))
    budget = max(_out_floor, min(max_tokens, hard_max))
    prompt_tokens = sum(_est_msg_tokens(m) for m in msgs)
    squeezed = False

    # 触发仍看硬上限；一旦触发就删到滞回水位，且水位不能被压到"装不下输出预算"
    target = max(int(avail * target_ratio), budget + safety + 2048)
    target = min(target, avail)

    if prompt_tokens + budget + safety > avail:
        while len(msgs) > 2 and prompt_tokens + budget + safety > target:
            n = _drop_oldest_turn(msgs)
            if n <= 0:
                break
            prompt_tokens -= n
            dropped_turns += 1
            truncated = True
        if prompt_tokens + budget + safety > avail:
            max_tokens = max(256, int(avail - prompt_tokens - safety))
            squeezed = True
            truncated = True

    return {
        "max_tokens": max_tokens,
        "truncated": truncated,
        "dropped_turns": dropped_turns,
        "prompt_tokens": int(prompt_tokens),
        "squeezed": squeezed,
        "tool_tokens": fixed,
        "avail": int(avail),
    }

def _spawn_client_watch(conn, on_gone, stop_evt, interval=0.5):
    """旁路探测客户端是否已断开，断开就回调 on_gone()。返回线程对象（daemon）。

    为什么必须有这个东西：HTTP 只有在**写**客户端时才会暴露断连（写失败才抛
    _CLIENT_GONE_ERRORS）。而上游 gmlx 做长 prefill 时不产生任何字节，主线程会
    一直阻塞在 `resp.read(8192)` 里，直到 read_timeout（VLM 150s / 通用 600s）。
    这段时间**串行锁一直被占着**，后续请求只能排队——2026-11-15 08:07 线上日志里的
    「串行排队 104.4s 后放行」「串行排队 214.1s 后放行」就是这条路径，
    而当时客户端 122.7s 就已经走了，gmlx 还在把剩下的 prefill 跑完（空转）。

    用 select + MSG_PEEK 只探 EOF、不消费字节，不影响正常读取。
    HTTPS（SSLSocket）不允许带 flags 的 recv，直接放弃探测——TG_DISABLE_HTTPS=1
    时走的就是明文，这条降级路径只影响启用了 HTTPS 的部署。
    """
    def _loop():
        while not stop_evt.is_set():
            try:
                r, _, _ = select.select([conn], [], [], interval)
                if not r:
                    continue
                if conn.recv(1, socket.MSG_PEEK) == b"":
                    on_gone()
                    return
                # 有可读数据但没有 EOF：客户端可能在发下一个请求，不能动它
                stop_evt.wait(interval)
            except ConnectionResetError:
                # 客户端关闭时仍有未读响应会产生 RST，同样需要释放上游。
                if not stop_evt.is_set():
                    on_gone()
                return
            except (ValueError, OSError):
                return

    t = threading.Thread(target=_loop, name="client-watch", daemon=True)
    t.start()
    return t


def _force_close_upstream(resp) -> bool:
    """真正关掉与上游的 TCP 连接，让上游立刻收到 FIN。

    为什么不能只调 resp.close()：`http.client.HTTPResponse.close()` 只关掉
    `self.fp`（socket.makefile 的缓冲层），**不关 socket 本身**——socket 对象还被
    HTTPConnection 的内部引用持着，要等 GC 才释放。于是上游收不到 FIN，会继续把
    这个 batch 算完。2026-11-15 的实测就是这条路径：客户端 122.7s 已经走了，
    gmlx 一路把 139k 的 prefill 跑到 175s 才结束，期间串行锁一直被占着，
    后面的请求只能排队（日志里「串行排队 104.4s / 214.1s 后放行」）。

    `shutdown(SHUT_RDWR)` 会立刻发 FIN，与引用计数无关，是唯一可靠的做法。

    **故意不在这里调 resp.close()**：本函数由旁路线程调用，而主线程此刻可能正阻塞在
    resp.read() 上、结束时还会走 `with resp:` 的 __exit__ → resp.close()。
    `HTTPResponse._close_conn()` 的实现是「取 self.fp → 置 None → 关它」，不是原子的，
    两个线程同时进来就会拿到 None 再 .close()，实测报
    `AttributeError: 'NoneType' object has no attribute 'close'`（2026-11-15 08:26 复现）。
    只关裸 socket 不碰 HTTPResponse 状态，主线程自己会安全收尾。
    """
    ok = False
    sock = None
    try:
        sock = resp.fp.raw._sock          # HTTPResponse → BufferedReader → SocketIO
    except Exception:
        sock = None
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
            ok = True
        except OSError:
            pass
        try:
            sock.close()
            ok = True
        except OSError:
            pass
    return ok


# 模型拉取任务状态
pull_tasks: Dict[str, dict] = {}  # {task_id: {name, status, progress, completed, total, error, started, finished}}
pull_lock = threading.Lock()


def _ollama_request(method: str, api_path: str, body: bytes = None, timeout: int = 30):
    """向本地 Ollama 发送请求，返回 (status_code, response_bytes)。OLLAMA_HOST 为空则返回 (0, b'')"""
    if not OLLAMA_HOST:
        return 0, b""
    url = OLLAMA_HOST.rstrip("/") + api_path
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def _rapid_mlx_request(host: str, method: str, api_path: str, body: bytes = None, timeout: int = 30):
    """向指定 Rapid-MLX host 发送 OpenAI 兼容请求，返回 (status_code, response_bytes)"""
    url = host.rstrip("/") + api_path
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Content-Type", "application/json")
    if host in RAPID_MLX_VLM_HOSTS:
        _k = os.environ.get("TG_MLX_VLM_API_KEY", "").strip()
        if _k:
            req.add_header("Authorization", f"Bearer {_k}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def _pull_worker(task_id: str, model_name: str):
    """后台线程：流式拉取 Ollama 模型"""
    url = OLLAMA_HOST.rstrip("/") + "/api/pull"
    body = json.dumps({"name": model_name, "stream": True}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=None) as resp:
            for line in resp:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    with pull_lock:
                        if task_id not in pull_tasks:
                            return  # 任务被取消
                        t = pull_tasks[task_id]
                        if data.get("status") == "success":
                            t["status"] = "done"
                            t["progress"] = 100
                            t["finished"] = time.time()
                        else:
                            t["status"] = data.get("status", "running")
                            if data.get("total"):
                                t["total"] = data["total"]
                                t["completed"] = data.get("completed", 0)
                                t["progress"] = round(data["completed"] / data["total"] * 100, 1) if data["total"] else 0
                            elif data.get("completed"):
                                t["completed"] = data["completed"]
                except Exception:
                    continue
    except Exception as e:
        with pull_lock:
            if task_id in pull_tasks:
                pull_tasks[task_id]["status"] = "failed"
                pull_tasks[task_id]["error"] = str(e)
                pull_tasks[task_id]["finished"] = time.time()

# ========== 系统资源采集（面板实时内存 / 显存） ==========
# Apple Silicon 是统一内存架构，"显存"与"内存"同池，没有独立的 VRAM。因此这里报告三组数据：
#   1) 整机内存：vm_stat + hw.memsize，口径 = active + wired + compressed（对齐活动监视器"已用内存"）
#   2) GPU 侧：ioreg IOAccelerator 上报的 Metal 占用（In use system memory）与利用率
#   3) 进程常驻内存 Top N：libproc proc_pidinfo（等价 ps 的 RSS），不依赖 ps 命令
# 之所以不按监听端口归因：Ollama 的权重在 runner 子进程里、gmlx 的缓冲由 Metal 驱动持有，
# 监听进程自身 RSS 只有 0.2–1.1 GB，按端口归因会严重失真（实测 8181 的权重在一个独立
# llama-server 进程里占 80 GB）。枚举全部进程按 RSS 排序才反映真实占用。
SYS_CACHE_TTL = 2.0
_SYS_CACHE = {"ts": 0.0, "data": None}
_SYS_CACHE_LOCK = threading.Lock()

# ── florr.io 挂机监控（面板原生卡片 + 同源 iframe 复用）─────────────────────
# 挂机路的数据分散在几个候选目录（base / rsi / WorkBuddy 默认），且任意时刻只有一条路
# 在跑（硬约束：单实例）。这里按顺序探测，取"日志指针存在且日志 mtime 最新"的那条路——
# 绝不写死某一个目录，否则 base 路 STOP 后会一直监控一个死掉的数据源。
# 可用 EGO_RUNS_DIR 显式覆盖（与 dashboard.py / daemon 的环境口径一致）。
FLORR_RUNS_DIRS = tuple(
    dict.fromkeys(
        [os.environ.get("EGO_RUNS_DIR", ""),
         os.path.expanduser("~/.dsh/florr-runs-rsi"),
         os.path.expanduser("~/.dsh/florr-runs"),
         os.path.expanduser("~/.workbuddy/ego-game-runs")]
    )
)  # tuple(str)，去重去空在下方过滤
FLORR_CACHE_TTL = 2.0
_FLORR_CACHE = {"ts": 0.0, "data": None}
_FLORR_CACHE_LOCK = threading.Lock()
# iframe 复用：dashboard.py 默认 :8787，远程设备由网关同源转发（同 DSH 桥的理由）
FLORR_DASH_BASE = (os.environ.get("TG_FLORR_DASH_BASE", "") or "").rstrip("/")
FLORR_PROXY_TIMEOUT = _env_num("TG_FLORR_TIMEOUT", 30, minimum=5)


def _sh_text(argv, timeout=4.0):
    """执行命令并返回 stdout；失败返回空串（面板不得因采集失败而报错）。"""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


class _ProcTaskInfo(ctypes.Structure):
    """对应 macOS <libproc.h> 的 struct proc_taskinfo（96 字节）。"""
    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


def _libproc_init():
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                     ctypes.c_void_p, ctypes.c_int]
        lib.proc_name.restype = ctypes.c_int
        lib.proc_name.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        return lib
    except Exception:
        return None


_LIBPROC = _libproc_init()
PROC_ALL_PIDS = 1
PROC_PIDTASKINFO = 4


def _top_process_rss(limit=8):
    """枚举全部进程按 RSS 倒序返回 [{'pid','name','rss'}]。非 macOS 或库不可用时返回空。"""
    if _LIBPROC is None:
        return []
    try:
        n = _LIBPROC.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
        if n <= 0:
            return []
        cnt = n // ctypes.sizeof(ctypes.c_int)
        buf = (ctypes.c_int * (cnt * 2))()
        got = _LIBPROC.proc_listpids(PROC_ALL_PIDS, 0, buf, ctypes.sizeof(buf))
        if got <= 0:
            return []
        pids = [buf[i] for i in range(got // ctypes.sizeof(ctypes.c_int)) if buf[i] > 0]
        rows = []
        for pid in pids:
            info = _ProcTaskInfo()
            if _LIBPROC.proc_pidinfo(pid, PROC_PIDTASKINFO, 0,
                                     ctypes.byref(info), ctypes.sizeof(info)) > 0:
                if info.pti_resident_size > 0:
                    rows.append([info.pti_resident_size, pid])
        rows.sort(reverse=True)
        out = []
        for rss, pid in rows[:limit]:
            namebuf = ctypes.create_string_buffer(64)
            nm = "?"
            if _LIBPROC.proc_name(pid, namebuf, 64) > 0:
                nm = namebuf.value.decode("utf-8", "replace")
            out.append({"pid": pid, "name": nm, "rss": rss})
        return out
    except Exception:
        return []


def _mem_stats():
    """整机内存（字节）。解析失败时返回 None。"""
    out = _sh_text(["/usr/bin/vm_stat"])
    if not out:
        return None
    m = re.search(r"page size of (\d+) bytes", out)
    if not m:
        return None
    page = int(m.group(1))
    pages = {}
    for line in out.splitlines():
        mm = re.match(r'"?([A-Za-z][^:"]*)"?:\s+(\d+)\.?\s*$', line.strip())
        if mm:
            pages[mm.group(1).strip().lower()] = int(mm.group(2))
    if "pages active" not in pages:
        return None
    total = 0
    raw = _sh_text(["/usr/sbin/sysctl", "-n", "hw.memsize"]).strip()
    if raw.isdigit():
        total = int(raw)
    if total <= 0:
        total = int(_sh_text(["/usr/sbin/sysctl", "-n", "hw.memsize"]).strip() or 0)
    active = pages.get("pages active", 0) * page
    wired = pages.get("pages wired down", 0) * page
    compressed = pages.get("pages occupied by compressor", 0) * page
    free = pages.get("pages free", 0) * page
    inactive = pages.get("pages inactive", 0) * page
    used = active + wired + compressed
    return {
        "total": total, "used": used, "active": active, "wired": wired,
        "compressed": compressed, "free": free, "inactive": inactive,
        "used_pct": round(used / total * 100, 1) if total else 0,
    }


_MEM_CACHE = {"t": 0.0, "v": None}
_MEM_LOADED = {"t": 0.0, "v": set(), "key": frozenset()}
# 哪些上游是"会把模型卸出去"的（Ollama：/api/ps 可列可卸）。只有这类上游才有
# 冷加载这条路径；gmlx / llama-server 是常驻进程，端口一通权重就在内存里。
_MEM_OLLAMA_HOSTS = {"t": 0.0, "v": set()}


def _mem_stats_cached(ttl: float = 10.0):
    """_mem_stats 的短缓存版：auto 每个请求都要判预算，不能每次都跑 vm_stat。"""
    now = time.time()
    if _MEM_CACHE["v"] and (now - _MEM_CACHE["t"]) < ttl:
        return _MEM_CACHE["v"]
    st = _mem_stats()
    if st:
        _MEM_CACHE.update({"t": now, "v": st})
    return st or _MEM_CACHE["v"]


def _port_open(host: str, timeout: float = 0.25) -> bool:
    hp = _backend_hostport(host)
    if not hp:
        return False
    try:
        with socket.create_connection(hp, timeout=timeout):
            return True
    except OSError:
        return False


def _loaded_models_cached(hosts, ttl: float = 8.0):
    """当前真的驻留在内存里的模型名集合。

    Ollama 用 /api/ps（只列已加载）；llama-server / gmlx 泳道是常驻进程，
    端口能连就说明权重已经在内存里。判断错方向的代价不对称：漏判会让已在
    跑的模型被算一次增量（可能误杀），误判成"已加载"则低估占用（可能放行超限）。

    缓存**按 host 集合分键**：候选池每轮可能不同（比如显式点名只在某个泳道上的
    模型），拿另一批 host 的结果当答案会把常驻泳道的模型误判成"没加载"，
    于是给它算一次整份权重的增量，内存门控会把它直接摘掉。
    """
    now = time.time()
    key = frozenset((h or "").rstrip("/") for h in hosts)
    if _MEM_LOADED["key"] == key and _MEM_LOADED["t"] > 0 and (now - _MEM_LOADED["t"]) < ttl:
        return _MEM_LOADED["v"]
    names, ollama = set(), set()
    degraded = False          # 有上游探测失败（超时/连不上），本轮结果不完整
    for host in key:
        if not host or not _port_open(host):
            continue
        # 两条探测必须分清，否则判断会反向：
        #   Ollama 的 /v1/models 返回**全部已安装**模型（不是已加载），拿它当驻留
        #   会把每个候选都算成 need=0，门控形同虚设（实测 0.35 预留都拦不住任何模型）。
        #   所以 Ollama 只信 /api/ps。
        #   llama-server / gmlx 没有 /api/ps，/v1/models 返回的就是它当前加载的那一个。
        #
        # 关键：**只有 404 才能判"不是 Ollama"**。以前把任何异常都当成"不是 Ollama"，
        # 于是 Ollama 正在生成、/api/ps 超过 2s 时就会回落到 /v1/models——那返回的是
        # 全部已安装模型，一次超时就能把整池候选都标成"已驻留"，内存门控静默失效。
        # 现在超时归为 degraded：不回落、不写缓存，下次重试。
        state = "error"
        try:
            req = urllib.request.Request(host.rstrip("/") + "/api/ps")
            with urllib.request.urlopen(req, timeout=3.0) as r:
                for m in (json.loads(r.read() or b"{}").get("models") or []):
                    if m.get("name"):
                        names.add(m["name"])
            state = "ollama"
            ollama.add(host)
        except urllib.error.HTTPError as e:
            state = "not_ollama" if e.code in (404, 405) else "error"
        except Exception:
            state = "error"
        if state == "error":
            degraded = True
            continue
        if state == "not_ollama":
            try:
                req = urllib.request.Request(host.rstrip("/") + "/v1/models")
                with urllib.request.urlopen(req, timeout=3.0) as r:
                    for m in (json.loads(r.read() or b"{}").get("data") or []):
                        if m.get("id"):
                            names.add(m["id"])
            except Exception:
                degraded = True
    if degraded:
        # 探测不完整：保留上一轮（同 host 集合）已知的答案，尤其是 _mark_model_loaded
        # 刚补进来的那条。否则一次生成中的 3s 超时就会让驻留模型被打回 cold，
        # 白算 1.8s 冷加载（实测出现过：连发两条，第二条墙钟 0.59s 却记 cold）。
        if _MEM_LOADED["key"] == key and _MEM_LOADED["v"]:
            names |= set(_MEM_LOADED["v"])
        # 缩短 TTL 让下次立刻重试，而不是把一个残缺答案钉住 8 秒
        _MEM_LOADED.update({"t": now - ttl + 3.0, "v": names, "key": key})
    else:
        _MEM_LOADED.update({"t": now, "v": names, "key": key})
    _MEM_OLLAMA_HOSTS.update({"t": now, "v": ollama})
    return names


def _model_in_loaded(model: str, loaded) -> bool:
    """model 是否在"已驻留"集合里（容忍 tag 省略）。

    候选池里的名字可能不带 tag（qwen3-4b）而 /api/ps 报全名（qwen3.5:4b），
    只做精确匹配会把真正在跑的模型判成冷的。反向不做：带 tag 的候选不靠前缀猜，
    同族不同尺寸（qwen3-4b / qwen3-30b）前缀相同，猜错就是"放行一个要冷加载的"。
    """
    if not model or not loaded:
        return False
    if model in loaded:
        return True
    if ":" in model:
        return False
    return any(str(x).split(":", 1)[0] == model for x in loaded)


def _res_state(res: Optional[dict]) -> str:
    """把驻留状态压成一个可比较的字符串（用于判断池内是否恒定/日志标记）。"""
    if not res:
        return "?"
    if res.get("hot"):
        return "hot"
    return "evict" if res.get("evict") else "cold"


def _mark_model_loaded(model: str) -> None:
    """请求成功后把该模型记成已驻留。

    驻留集合有 8s 探测缓存，而一次成功返回正好证明"它现在就在内存里"。
    不补这一笔，紧接着的下一个请求会继续把它算成 1.8s 冷加载，于是可能被判给
    一个质量更低的常驻模型——实测同一 prompt 连发两条：第二条墙钟 0.59s，
    日志却仍写"需冷加载 1.8s"，就是这条缓存陈旧造成的。
    """
    if not model:
        return
    v = _MEM_LOADED["v"]
    if v is not None:
        v.add(model)



def _gpu_stats():
    """Metal/GPU 侧占用（统一内存中由 GPU 驱动持有的部分）。"""
    out = _sh_text(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], timeout=5.0)
    if not out:
        return None

    def grab(key):
        mm = re.search(r'"%s"=(\d+)' % re.escape(key), out)
        return int(mm.group(1)) if mm else None

    in_use = grab("In use system memory")
    pool = grab("Alloc system memory")
    if in_use is None and pool is None:
        return None
    return {
        "in_use": in_use or 0,
        "pool": pool or 0,
        "device_util": grab("Device Utilization %"),
        "renderer_util": grab("Renderer Utilization %"),
        "tiler_util": grab("Tiler Utilization %"),
    }


def _swap_stats():
    out = _sh_text(["/usr/sbin/sysctl", "-n", "vm.swapusage"]).strip()
    if not out:
        return None

    def parse(tag):
        mm = re.search(r"%s = ([\d.]+)([MG])" % tag, out)
        if not mm:
            return 0
        val = float(mm.group(1))
        return int(val * (1073741824 if mm.group(2) == "G" else 1048576))

    total, used = parse("total"), parse("used")
    if total <= 0:
        return None
    return {"total": total, "used": used}


def collect_system_metrics():
    """面板用的系统资源快照（带 2s 缓存，避免多标签页反复触发子进程）。"""
    now = time.time()
    with _SYS_CACHE_LOCK:
        cached = _SYS_CACHE["data"]
        if cached is not None and now - _SYS_CACHE["ts"] < SYS_CACHE_TTL:
            return cached
    mem = _mem_stats()
    if mem is None:
        data = {"ok": False, "error": "unavailable", "ts": now}
    else:
        data = {
            "ok": True,
            "ts": now,
            "platform": sys.platform,
            "mem": mem,
            "gpu": _gpu_stats(),
            "swap": _swap_stats(),
            "procs": _top_process_rss(8),
        }
    with _SYS_CACHE_LOCK:
        _SYS_CACHE["data"] = data
        _SYS_CACHE["ts"] = now
    return data


def _florr_active_runs_dir():
    """选出当前真正在跑（或最后在跑）的挂机路目录。

    判据：daemon.log.path 指向的日志文件 mtime 最新者。base 路 STOP 后日志停在
    10 月，rsi 路停在 12 月——取最新者即"最近活跃路"。全部缺失时返回 None。
    """
    best = None
    best_mt = 0.0
    for d in FLORR_RUNS_DIRS:
        if not d or not os.path.isdir(d):
            continue
        ptr = os.path.join(d, "daemon.log.path")
        try:
            with open(ptr, encoding="utf-8") as f:
                log = f.read().strip()
        except OSError:
            continue
        if not log or not os.path.isfile(log):
            continue
        mt = os.path.getmtime(log)
        if mt > best_mt:
            best_mt, best = mt, {"dir": d, "log": log, "mtime": mt}
    return best


def collect_florr_status():
    """面板用的 florr 挂机状态快照（fail-soft + 2s 缓存）。

    口径与 auto-florr 的 dashboard.py::snapshot 对齐：读 daemon.log.path → 事件流，
    只取面板需要的摘要字段（状态/等级/步数/死亡/换装/策略/最后决策），不整帧搬运。
    任何一步失败都返回 {"ok": false}，绝不因一个坏日志让管理面板整页崩。
    """
    now = time.time()
    with _FLORR_CACHE_LOCK:
        cached = _FLORR_CACHE["data"]
        if cached is not None and now - _FLORR_CACHE["ts"] < FLORR_CACHE_TTL:
            return cached

    def _fail(reason):
        data = {"ok": False, "error": reason, "ts": now}
        with _FLORR_CACHE_LOCK:
            _FLORR_CACHE["data"], _FLORR_CACHE["ts"] = data, now
        return data

    active = _florr_active_runs_dir()
    if not active:
        return _fail("no_active_run")

    log = active["log"]
    events = []
    try:
        with open(log, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except (ValueError, TypeError):
                    continue  # 正在写入的末尾半行是正常的
    except OSError:
        return _fail("log_unreadable")
    if not events:
        return _fail("empty_log")

    age = int(now - active["mtime"])
    ended = next((e for e in reversed(events) if e.get("event") == "end"), None)
    if ended:
        status = {"code": "ended", "label": "已结束",
                  "detail": str(ended.get("stopReason") or "")}
    elif age < 90:
        status = {"code": "running", "label": "正在跑",
                  "detail": "日志 %d 秒前更新" % age}
    else:
        status = {"code": "idle", "label": "没在跑",
                  "detail": "最后更新于 %d 秒前" % age}

    decisions = [e for e in events if e.get("event") == "decision"]
    levels = [(e.get("stats") or {}).get("level") for e in decisions]
    levels = [lv for lv in levels if isinstance(lv, int)]

    def _count(ev_name, key=None):
        return sum(1 for e in events if e.get("event") == ev_name)

    rnd = {
        "steps": len(decisions),
        "level": levels[-1] if levels else None,
        "bestLevel": max(levels) if levels else None,
        "deaths": _count("death"),
        "respawns": _count("respawn"),
        "levelUps": _count("level_up"),
        "vlmFails": _count("vlm_fail"),
        "stepErrors": _count("step_error"),
        "deckChanges": _count("petal_change"),
    }
    xps = [e for e in events if e.get("event") == "xp"]
    if xps and isinstance(xps[-1].get("pct"), (int, float)):
        rnd["xpPct"] = xps[-1]["pct"]
    scs = [e for e in events if e.get("event") == "strategy_change"]
    strategy = None
    if scs:
        last = scs[-1]
        strategy = {"mode": last.get("to"),
                    "reason": " ".join(str(last.get("reason") or "").split())[:120]}
    last_note = ""
    if decisions:
        last_note = " ".join(str(decisions[-1].get("note") or "").split())[:120]

    # RL bandit 摘要（用户关注的三轨之一）：最后一次 rl_reward 的 arm 计数 + Q 值。
    rl = None
    rls = [e for e in events if e.get("event") == "rl_reward"]
    if rls:
        last = rls[-1]
        q, n = last.get("q") or {}, last.get("n") or {}
        rl = {"kind": last.get("kind"), "mode": last.get("mode"),
              "reward": last.get("reward"), "q": q, "n": n,
              "count": len(rls)}
    # 当前生效的策略旋钮（RSI 路的 adaptive epsilon 等参数都在这里留痕）
    knobs = None
    kns = [e for e in events if e.get("event") == "rsi_knobs" and e.get("ok")]
    if kns:
        knobs = kns[-1].get("applied")

    data = {
        "ok": True,
        "ts": now,
        "sourceDir": active["dir"],
        "log": log,
        "status": status,
        "round": rnd,
        "strategy": strategy,
        "rl": rl,
        "knobs": knobs,
        "lastNote": last_note,
        "ageSec": age,
    }
    with _FLORR_CACHE_LOCK:
        _FLORR_CACHE["data"], _FLORR_CACHE["ts"] = data, now
    return data


# ========== 管理 UI HTML ==========
ADMIN_UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ollama Token Gateway 管理</title>
<style>
:root{--bg:#0b0e14;--surface:#141824;--surface2:#1c2030;--border:#262b3d;--text:#e2e8f0;--dim:#64748b;--accent:#6366f1;--accent2:#8b5cf6;--green:#22c55e;--red:#ef4444;--yellow:#eab308;--blue:#3b82f6}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:var(--bg);color:var(--text);min-height:100vh}
a{color:var(--accent);text-decoration:none}
button{cursor:pointer;font-family:inherit}
::-webkit-scrollbar{width:7px;height:7px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:4px}
::-webkit-scrollbar-thumb:hover{background:var(--dim)}
/* 登录 */
.login-wrap{display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px}
.login-card{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:40px;width:100%;max-width:420px}
.login-card h1{font-size:22px;margin-bottom:6px;background:linear-gradient(135deg,var(--accent),var(--accent2));-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.login-card p{color:var(--dim);font-size:14px;margin-bottom:24px}
.login-card input{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:10px;color:var(--text);padding:12px 16px;font-size:14px;margin-bottom:12px}
.login-card input:focus{outline:none;border-color:var(--accent)}
.login-card button{width:100%;background:var(--accent);color:#fff;border:none;padding:12px;border-radius:10px;font-size:15px;font-weight:600;transition:background .2s}
.login-card button:hover{background:var(--accent2)}
.login-error{color:var(--red);font-size:13px;margin-top:8px;display:none}
/* 布局 */
.app{display:none}
.app.show{display:block}
header{background:var(--surface);border-bottom:1px solid var(--border);padding:0 24px;height:56px;display:flex;align-items:center;gap:16px;position:sticky;top:0;z-index:10}
header .logo{font-size:17px;font-weight:700;background:linear-gradient(135deg,var(--accent),var(--accent2));-webkit-background-clip:text;-webkit-text-fill-color:transparent}
header .live{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--dim)}
header .live .dot{width:7px;height:7px;border-radius:50%;background:var(--green);animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}
header nav{display:flex;gap:4px;margin-left:auto}
header nav button{background:none;border:none;color:var(--dim);padding:8px 14px;border-radius:8px;font-size:13px;transition:all .15s}
header nav button:hover{background:var(--surface2);color:var(--text)}
header nav button.active{background:var(--accent);color:#fff}
header .logout{background:none;border:1px solid var(--border);color:var(--dim);padding:6px 12px;border-radius:8px;font-size:12px}
header .logout:hover{border-color:var(--red);color:var(--red)}
.view{display:none;padding:24px;max-width:1200px;margin:0 auto}
.view.active{display:block}
/* 卡片 */
.card{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:20px;margin-bottom:16px}
.card h2{font-size:15px;margin-bottom:16px;display:flex;align-items:center;gap:8px}
/* 统计卡 */
.stats-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:16px;margin-bottom:16px}
.stat{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:18px}
.stat .label{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:1px;margin-bottom:6px}
.stat .value{font-size:22px;font-weight:700}
.stat .sub{font-size:12px;color:var(--dim);margin-top:3px}
/* 进度条 */
.bar-wrap{height:6px;background:var(--bg);border-radius:3px;overflow:hidden;margin-top:8px}
.bar-fill{height:100%;border-radius:3px;transition:width .6s}
/* 系统资源（内存/显存） */
.res-head{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px}
.res-big{font-size:21px;font-weight:700;letter-spacing:-.3px}
.res-big small{font-size:13px;font-weight:500;color:var(--dim);margin-left:4px}
.res-stamp{font-size:11px;color:var(--dim)}
.res-bar{display:flex;height:11px;background:var(--bg);border-radius:6px;overflow:hidden;margin:10px 0}
.res-seg{height:100%;transition:width .6s ease}
.res-legend{display:flex;flex-wrap:wrap;gap:14px;font-size:12px;color:var(--dim);margin-bottom:14px}
.res-legend span{display:flex;align-items:center;gap:5px}
.res-legend i{width:8px;height:8px;border-radius:2px;display:inline-block;border:1px solid rgba(255,255,255,.14)}
.res-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:760px){.res-grid{grid-template-columns:1fr}}
.res-box{background:var(--surface2);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.res-box h3{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.8px;margin-bottom:8px;font-weight:600}
.res-row{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:12px;color:var(--dim);padding:3px 0}
.res-row b{color:var(--text);font-weight:600;font-variant-numeric:tabular-nums}
.res-mini{height:4px;background:var(--bg);border-radius:2px;overflow:hidden;margin-top:5px}
.res-mini div{height:100%;border-radius:2px;transition:width .6s}
/* Key 表格 */
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;color:var(--dim);padding:10px 12px;border-bottom:1px solid var(--border);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.5px;white-space:nowrap}
td{padding:10px 12px;border-bottom:1px solid var(--border);vertical-align:middle}
tr:hover td{background:var(--surface2)}
.pill{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:5px;font-size:11px;font-weight:600}
.pill.on{background:rgba(34,197,94,.15);color:var(--green)}
.pill.off{background:rgba(239,68,68,.15);color:var(--red)}
.key-cell{font-family:'SF Mono',monospace;font-size:12px;color:var(--accent);cursor:pointer;white-space:nowrap}
.key-cell:hover{text-decoration:underline}
.icon-btn{background:var(--surface2);border:1px solid var(--border);color:var(--dim);padding:5px 10px;border-radius:6px;font-size:12px;transition:all .15s}
.icon-btn:hover{border-color:var(--accent);color:var(--text)}
.icon-btn.danger:hover{border-color:var(--red);color:var(--red)}
/* 按钮 */
.btn{background:var(--accent);color:#fff;border:none;padding:8px 18px;border-radius:8px;font-size:13px;font-weight:600;transition:background .2s}
.btn:hover{background:var(--accent2)}
.btn.ghost{background:var(--surface2);border:1px solid var(--border);color:var(--text)}
.btn.ghost:hover{border-color:var(--accent)}
/* 弹窗 */
.modal-bg{display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:100;align-items:center;justify-content:center;padding:20px}
.modal-bg.show{display:flex}
.modal{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:28px;width:100%;max-width:500px}
.modal h3{font-size:17px;margin-bottom:20px}
.modal .field{margin-bottom:14px}
.modal .field label{display:block;font-size:12px;color:var(--dim);margin-bottom:5px}
.modal .field input,.modal .field select{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--text);padding:9px 12px;font-size:13px}
.modal .field input:focus{outline:none;border-color:var(--accent)}
.modal .row2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.modal .actions{display:flex;gap:10px;margin-top:20px;justify-content:flex-end}
/* Toast */
.toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:var(--accent);color:#fff;padding:10px 24px;border-radius:10px;font-size:14px;z-index:200;animation:fadeUp .3s}
.toast.err{background:var(--red)}
@keyframes fadeUp{from{opacity:0;transform:translate(-50%,20px)}to{opacity:1;transform:translate(-50%,0)}}
/* 日志 */
.log-row{font-size:12px;font-family:'SF Mono',monospace;padding:8px 12px;border-bottom:1px solid var(--border);display:grid;grid-template-columns:80px 1fr 80px 70px 60px;gap:8px;align-items:center}
.log-row:hover{background:var(--surface2)}
.log-time{color:var(--dim)}
.log-key{color:var(--accent);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.log-tokens{color:var(--green);text-align:right}
.log-model{color:var(--yellow);font-size:11px}
.log-ip{color:var(--dim);font-size:11px}
/* 图表 */
.chart-wrap{position:relative;height:200px;margin-top:12px}
.chart-bar{display:flex;align-items:flex-end;gap:3px;height:180px}
.chart-col{flex:1;background:linear-gradient(180deg,var(--accent),var(--accent2));border-radius:3px 3px 0 0;min-height:2px;position:relative;transition:height .5s}
.chart-col:hover{opacity:.8}
.chart-col::after{content:attr(data-val);position:absolute;bottom:-20px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--dim);white-space:nowrap}
.chart-x{display:flex;gap:3px;margin-top:24px}
.chart-x span{flex:1;text-align:center;font-size:10px;color:var(--dim)}
.empty{text-align:center;color:var(--dim);padding:40px;font-size:14px}
</style>
</head>
<body>
<!-- 登录 -->
<div class="login-wrap" id="loginWrap" style="display:none">
<div class="login-card">
<h1>Ollama Token Gateway</h1>
<p>输入管理 Token 登录管理面板</p>
<input type="password" id="adminTokenInput" placeholder="Admin Token" autofocus>
<button onclick="doLogin()">登录</button>
<div class="login-error" id="loginErr">Token 错误，请重试</div>
<div style="margin-top:14px;padding-top:14px;border-top:1px solid var(--border);font-size:11px;color:var(--dim);line-height:1.6">
💡 提示：若已通过 Tailscale 等网络层鉴权，可将 config.json 中 <code style="color:var(--accent)">admin.token</code> 设为空字符串以跳过此登录页
</div>
</div>
</div>

<!-- 应用 -->
<div class="app" id="app">
<header>
<div class="logo">Token Gateway</div>
<div class="live"><span class="dot"></span><span id="liveStatus">在线</span></div>
<nav>
<button class="active" onclick="showView('dashboard',this)">仪表盘</button>
<button onclick="showView('keys',this)">API Keys</button>
<button onclick="showView('models',this)">模型管理</button>
<button onclick="showView('spec',this)">模型规格</button>
<button onclick="showView('usage',this)">用量统计</button>
<button onclick="showView('logs',this)">请求日志</button>
<button onclick="showView('florr',this)">挂机监控</button>
<button onclick="showView('dsh',this)">DSH 远程操控</button>
</nav>
<button class="logout" onclick="logout()">退出</button>
</header>

<!-- 仪表盘 -->
<div class="view active" id="v-dashboard">
<div class="stats-grid" id="dashStats"></div>
<div class="card" id="sysCard">
<h2>💾 系统资源 <span class="res-stamp" id="sysStamp"></span></h2>
<div id="sysRes"><div class="empty">读取中…</div></div>
</div>
<div class="card" id="florrCard">
<h2>🎮 florr.io 挂机 <span class="res-stamp" id="florrStamp"></span></h2>
<div id="florrRes"><div class="empty">读取中…</div></div>
</div>
<div class="card">
<h2>📈 近 7 天 Token 用量</h2>
<div class="chart-wrap"><div class="chart-bar" id="chart7d"></div><div class="chart-x" id="chart7x"></div></div>
</div>
<div class="card">
<h2>🔌 连接信息（给其他设备使用）</h2>
<div style="font-size:13px;line-height:2.2;color:var(--dim)">
<div id="tsUrlRow" style="display:none">Base URL (Tailscale): <b style="color:var(--green)" id="tsUrl">-</b> <button class="icon-btn" onclick="copyText(document.getElementById('tsUrl').textContent)">复制</button></div>
<div>Base URL (局域网): <b style="color:var(--text)" id="lanUrl">-</b> <button class="icon-btn" onclick="copyText(document.getElementById('lanUrl').textContent)">复制</button></div>
<div>Base URL (本机): <b style="color:var(--text)" id="localUrl">https://localhost:3000/v1</b></div>
<div>管理面板: <b style="color:var(--text)" id="adminUrl">-</b> <button class="icon-btn" onclick="copyText(document.getElementById('adminUrl').textContent)">复制</button></div>
<div>健康检查: <b style="color:var(--text)">GET /health</b></div>
<div>兼容协议: <b style="color:var(--text)">OpenAI API (chat/completions, models, stream)</b></div>
</div>
</div>
</div>

<!-- API Keys -->
<div class="view" id="v-keys">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
<h2 style="font-size:18px">🔐 API Key 管理</h2>
<button class="btn" onclick="openKeyModal()">+ 新建 Key</button>
</div>
<div class="card" style="padding:0">
<div class="table-wrap">
<table id="keysTable">
<thead><tr><th>Key</th><th>名称</th><th>状态</th><th>今日用量</th><th>本月用量</th><th>QPS</th><th>优先级</th><th>创建</th><th>操作</th></tr></thead>
<tbody id="keysBody"><tr><td colspan="9" class="empty">加载中...</td></tr></tbody>
</table>
</div>
</div>
</div>

<!-- 用量统计 -->
<div class="view" id="v-usage">
<div class="stats-grid" id="usageStats"></div>
<div class="card">
<h2>📊 每日 Token 用量明细</h2>
<div class="table-wrap">
<table>
<thead><tr><th>日期</th><th>请求数</th><th>Prompt Tokens</th><th>Completion Tokens</th><th>总 Tokens</th></tr></thead>
<tbody id="usageBody"><tr><td colspan="5" class="empty">加载中...</td></tr></tbody>
</table>
</div>
</div>
</div>

<!-- 模型规格：三维度实测 -->
<div class="view" id="v-spec">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
<h2 style="font-size:18px">📐 模型规格 · 质量 / 速度 / 响应时间 / 内存 + 能力实测</h2>
<div style="display:flex;gap:8px;align-items:center">
<span id="specMeta" style="font-size:12px;color:var(--dim)"></span>
<button class="icon-btn" onclick="loadSpec()">🔄 刷新</button>
</div>
</div>
<div class="card" style="padding:0;overflow:auto">
<table style="width:100%;border-collapse:collapse;font-size:13px;white-space:nowrap" id="specTable">
<thead><tr style="background:var(--surface2);color:var(--dim);text-align:left">
<th style="padding:10px 14px">模型</th>
<th style="padding:10px 14px">模态 / 能力</th>
<th style="padding:10px 14px">质量 (总分 · 分任务)</th>
<th style="padding:10px 14px">速度 (0-1)</th>
<th style="padding:10px 14px">响应时间 (TTFT)</th>
<th style="padding:10px 14px">内存 (0-1)</th>
<th style="padding:10px 14px">5k decode</th>
<th style="padding:10px 14px">权重 / KV</th>
<th style="padding:10px 14px">并发因子</th>
</tr></thead>
<tbody id="specBody"><tr><td colspan="9" class="empty">加载中...</td></tr></tbody>
</table>
</div>
<div style="margin-top:12px;font-size:12px;color:var(--dim);line-height:1.7">
💡 四项性能分数均在候选池内归一化到 0~1，越大越好，直接进入 auto 打分。
<br>质量总分 = 客观题正确率 0.75 + flash 盲评 0.25；括号内为分族客观题正确率（正确/有效样本）：
竞赛 50 题、代码 50 题、网页文本 50 题（HTML/DOM/文字操作）、网页视觉 24 题（从截图读信息，仅 vision 模型可测，N/A = 无视觉能力）。
auto 按请求内容判族取对应一列，带图请求归网页视觉，缺失才回退总分。
速度 = 受控独占 5k 上下文 decode tok/s 的相对值；
内存 = max(权重, RSS+KV) 越小分越高。<br>
⏱ 响应时间 = 首 token 延迟（TTFT，约 60 字符 prompt）与短输出端到端时间的合成，越快分越高。
它与"速度"是两个口径：速度衡量长上下文吞吐，响应时间衡量"多久开始出字"——实测两者排序并不一致
（122B 的 decode 与 20B 接近，但 TTFT 慢一个数量级）。默认不参与加权；
请求显式标记急需（<code style="color:var(--accent)">X-Gateway-Urgent: 1</code> 或
<code style="color:var(--accent)">X-Gateway-Priority: latency</code> 或 body
<code style="color:var(--accent)">{"urgent": true}</code>）时切到 latency 主导的权重档。<br>
🖼 模态 / 能力是硬约束，不参与加权：带图请求只选 vision=true 的模型；tools=false 的模型不接带 tools 的请求。
能力证据来自 gmlx mmproj 挂载、Ollama /api/show、llama-server 启动参数，见 capability.json。
<br>⚠️ 这些是 <code style="color:var(--accent)">~/.ollama-token-gateway/model-spec/model-spec.json</code> 的实测快照；
重测运行 <code style="color:var(--accent)">model-spec/run_spec.py</code>（先跑 <code style="color:var(--accent)">bench_capability.py</code>）后网关按文件 mtime 自动重载。
</div>
</div>

<!-- 请求日志 -->
<div class="view" id="v-logs">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
<h2 style="font-size:18px">📜 最近请求日志</h2>
<div style="display:flex;gap:8px">
<select id="logLimit" onchange="loadLogs()" style="background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--text);padding:6px 10px;font-size:13px">
<option value="20">最近 20 条</option>
<option value="50" selected>最近 50 条</option>
<option value="100">最近 100 条</option>
<option value="200">最近 200 条</option>
</select>
<button class="icon-btn" onclick="loadLogs()">🔄 刷新</button>
</div>
</div>
<div class="card" style="padding:0">
<div id="logsList"><div class="empty">加载中...</div></div>
</div>
</div>

<!-- florr.io 挂机监控：同源 iframe 复用 dashboard.py 面板 -->
<div class="view" id="v-florr">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
<h2 style="font-size:18px">🎮 florr.io 挂机面板</h2>
<div style="display:flex;gap:8px;align-items:center">
<span id="florrFrameStatus" style="font-size:12px;color:var(--dim)">检测中…</span>
<button class="icon-btn" onclick="reloadFlorrFrame()">🔄 重载</button>
<button class="icon-btn" onclick="openFlorrWindow()">↗ 新窗口</button>
</div>
</div>
<div class="card" style="padding:0;overflow:hidden;position:relative">
<iframe id="florrFrame" src="about:blank" style="width:100%;height:calc(100vh - 200px);border:0;background:var(--bg)"></iframe>
</div>
<div style="margin-top:10px;font-size:12px;color:var(--dim);line-height:1.6">
💡 面板进程来自 auto-florr 的 <code style="color:var(--accent)">dashboard.py</code>（默认 127.0.0.1:8787），经本网关<b>同源转发</b>，远程设备也能看。
<br>若显示「未运行」，说明挂机面板进程没起——本机当前所有挂机路处于停用状态属正常（单实例约束）。仪表盘上的原生卡片读的是磁盘事件流，不依赖此进程。
</div>
</div>

<!-- DSH（DeepSeek harness）远程操控 -->
<div class="view" id="v-dsh">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
<h2 style="font-size:18px">🧩 DSH 远程操控</h2>
<div style="display:flex;gap:8px;align-items:center">
<span id="dshStatus" style="font-size:12px;color:var(--dim)">未连接</span>
<button class="icon-btn" onclick="reloadDsh()">🔄 重载</button>
<button class="icon-btn" onclick="openDshWindow()">↗ 新窗口</button>
</div>
</div>
<div class="card" style="padding:0;overflow:hidden;position:relative">
<iframe id="dshFrame" src="about:blank" style="width:100%;height:calc(100vh - 200px);border:0;background:var(--bg)" allow="clipboard-read;clipboard-write"></iframe>
</div>
<div style="margin-top:10px;font-size:12px;color:var(--dim);line-height:1.6">
💡 DSH 是本机的 DeepSeek harness（webchat 监听 127.0.0.1:8790）。此处经本网关<b>同源转发</b>，因此远程设备（Tailscale）也能直接派活，不依赖本机浏览器。
<br>Enter 发送 / Shift+Enter 换行。长任务建议「新会话」单独开一个，避免与既有上下文混在一起。
<br>访问 token 取自 <code style="color:var(--accent)">~/.dsh/data/dsh-gateway/token</code>，自动载入并存于本页 localStorage。
</div>
</div>
</div>

<!-- 模型管理 -->
<div class="view" id="v-models">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
<h2 style="font-size:18px">🧠 模型管理</h2>
<div style="display:flex;gap:8px">
<button class="icon-btn" onclick="loadModels()">🔄 刷新</button>
<button class="btn" onclick="openPullModal()">📥 拉取模型</button>
</div>
</div>
<div id="pullTasks" style="margin-bottom:16px"></div>
<div class="card" style="padding:0">
<div class="table-wrap">
<table>
<thead><tr><th>模型名称</th><th>大小</th><th>量化</th><th>参数量</th><th>修改时间</th><th>操作</th></tr></thead>
<tbody id="modelsBody"><tr><td colspan="6" class="empty">加载中...</td></tr></tbody>
</table>
</div>
</div>
</div>

<!-- 新建/编辑 Key 弹窗 -->
<div class="modal-bg" id="keyModal">
<div class="modal">
<h3 id="keyModalTitle">新建 API Key</h3>
<div class="field"><label>名称（标注用途，如"我的iPhone"）</label><input id="kName" placeholder="设备/用户名称"></div>
<div class="row2">
<div class="field"><label>每日 Token 上限 (0=无限)</label><input id="kDaily" type="number" value="1000000"></div>
<div class="field"><label>每月 Token 上限 (0=无限)</label><input id="kMonthly" type="number" value="30000000"></div>
</div>
<div class="row2">
<div class="field"><label>QPS 限制 (次/秒)</label><input id="kQps" type="number" value="5"></div>
<div class="field"><label>启用限流</label><select id="kLimited" style="width:100%"><option value="1">是</option><option value="0">否</option></select></div>
</div>
<div class="field"><label>调度优先级（&gt;0 可插队，0 普通，&lt;0 让路）</label><input id="kPriority" type="number" value="0" min="-100" max="100"></div>
<div class="field"><label>状态</label><select id="kActive" style="width:100%"><option value="1">启用</option><option value="0">停用</option></select></div>
<div class="actions">
<button class="btn ghost" onclick="closeKeyModal()">取消</button>
<button class="btn" onclick="saveKey()">保存</button>
</div>
</div>
</div>

<!-- 拉取模型弹窗 -->
<div class="modal-bg" id="pullModal">
<div class="modal">
<h3>📥 拉取模型</h3>
<div class="field"><label>模型名称（Ollama 库标签，如 qwen3.5:122b）</label><input id="pullName" placeholder="qwen3.5:122b" list="modelSuggestions"></div>
<datalist id="modelSuggestions">
<option value="qwen3.5:latest"><option value="qwen3.5:0.8b"><option value="qwen3.5:2b"><option value="qwen3.5:4b"><option value="qwen3.5:9b"><option value="qwen3.5:27b"><option value="qwen3.5:35b"><option value="qwen3.5:122b">
<option value="gemma4:latest"><option value="gemma4:9b"><option value="gemma4:27b"><option value="gemma4:26b">
<option value="llama3.3:70b"><option value="deepseek-r1:70b"><option value="qwen2.5-coder:32b">
</datalist>
<div style="font-size:11px;color:var(--dim);margin-top:4px;line-height:1.6">
💡 浏览 <a href="https://ollama.com/library" target="_blank">ollama.com/library</a> 查看可用模型<br>
大型模型拉取需要较长时间，可在后台运行，关闭页面不影响
</div>
<div class="actions">
<button class="btn ghost" onclick="closePullModal()">取消</button>
<button class="btn" onclick="startPull()">开始拉取</button>
</div>
</div>
</div>

<script>
let ADMIN_TOKEN=localStorage.getItem('tg_admin_token')||'';
let refreshTimer=null;

// 模型三维度规格（来自 model-spec.json 实测快照）
async function loadSpec(){
try{
const r=await fetch('/api/admin/status',{headers:{'X-Admin-Token':ADMIN_TOKEN}});
const d=await r.json();
const rows=d.model_spec||[];
const body=document.getElementById('specBody');
if(!rows.length){body.innerHTML='<tr><td colspan="9" class="empty">无实测规格（model-spec.json 缺失）</td></tr>';return;}
const pct=v=>((v||0)*100).toFixed(0)+'%';
const ms=v=>(v==null?'--':(v>=1000?(v/1000).toFixed(2)+'s':v.toFixed(0)+'ms'));
body.innerHTML=rows.map(m=>{
const q=m.quality||{},s=m.speed||{},mm=m.memory||{},cap=m.capabilities||{},bt=q.by_task||{},lt=m.latency||{};
const x4=((s.by_concurrency||{}).x4_plus_flash||{}).factor;
const modal=cap.vision===true?'图像+文本':cap.vision===false?'文本':(cap.modality||'未知');
const tools=cap.tools===true?'tools 支持':cap.tools===false?'tools 不支持':'tools 未知';
const ta=Object.assign({},bt); if(!ta.agent_text||!ta.agent_text.total){ta.agent_text=bt.agent||ta.agent_text;}
const taskPct=t=>{const c=ta[t]||{};if(c.skipped||c.accuracy==null)return 'N/A';return pct(c.accuracy)+(c.total!=null?' ('+c.correct+'/'+c.total+(c.errors?(' ⚠'+c.errors+' 上游错'):'')+')':'');};
return '<tr style="border-top:1px solid var(--border)">'
+'<td style="padding:10px 14px"><b>'+m.id+'</b><br><span style="color:var(--dim);font-size:11px">'+(m.label||'')+'</span></td>'
+'<td style="padding:10px 14px;color:var(--blue)">'+modal+'<br><span style="color:var(--dim);font-size:11px">'+tools+'</span></td>'
+'<td style="padding:10px 14px;color:var(--accent)">'+pct(q.score)+'<br><span style="color:var(--dim);font-size:11px">竞赛 '+taskPct('contest')+' · 代码 '+taskPct('code')+'</span>'+'<br><span style="color:var(--dim);font-size:11px">网页文本 '+taskPct('agent_text')+' · 网页视觉 '+taskPct('agent_ocr')+'</span></td>'
+'<td style="padding:10px 14px;color:var(--green)">'+pct(s.score)+'<br><span style="color:var(--dim);font-size:11px">'+(s.decode_5k_tps||0)+' tok/s</span></td>'
+'<td style="padding:10px 14px;color:var(--yellow)">'+ms(lt.ttft_ms)+'<br><span style="color:var(--dim);font-size:11px">首 token · 端到端 '+ms(lt.e2e_short_ms)+'</span></td>'
+'<td style="padding:10px 14px;color:var(--blue)">'+pct(mm.score)+'<br><span style="color:var(--dim);font-size:11px">'+(mm.footprint_gib||0)+' GiB</span></td>'
+'<td style="padding:10px 14px">'+(s.decode_5k_tps||0)+' tok/s</td>'
+'<td style="padding:10px 14px">'+(mm.weights_gib||0)+' / '+(mm.kv_kib_per_tok||0)+' KiB</td>'
+'<td style="padding:10px 14px">'+(x4!=null?x4.toFixed(2):'-')+'</td>'
+'</tr>';
}).join('');
document.getElementById('specMeta').textContent=rows.length+' 个模型 · 实测快照';
}catch(e){document.getElementById('specBody').innerHTML='<tr><td colspan="9" class="empty">加载失败: '+e+'</td></tr>';}
}

// 登录
async function doLogin(){
const t=document.getElementById('adminTokenInput').value.trim();
if(!t)return;
try{
const r=await fetch('/api/admin/status',{headers:{'X-Admin-Token':t}});
if(r.ok){ADMIN_TOKEN=t;localStorage.setItem('tg_admin_token',t);showApp();}
else{document.getElementById('loginErr').style.display='block';}
}catch{document.getElementById('loginErr').style.display='block';}
}
document.getElementById('adminTokenInput').addEventListener('keydown',e=>{if(e.key==='Enter')doLogin();});
function logout(){localStorage.removeItem('tg_admin_token');ADMIN_TOKEN='';location.reload();}
function showApp(){document.getElementById('loginWrap').style.display='none';document.getElementById('app').classList.add('show');refreshAll();startRefresh();}
function ah(){return{'X-Admin-Token':ADMIN_TOKEN,'Content-Type':'application/json'}}

// 视图切换
function showView(name,btn){
document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
document.querySelectorAll('header nav button').forEach(b=>b.classList.remove('active'));
document.getElementById('v-'+name).classList.add('active');
btn.classList.add('active');
if(name==='dashboard')loadDashboard();
if(name==='keys')loadKeys();
if(name==='models')loadModels();
if(name==='spec')loadSpec();
if(name==='usage')loadUsage();
if(name==='logs')loadLogs();
if(name==='florr'){loadFlorrFrame();}
if(name==='dsh'){loadDsh();}
}

// florr.io 挂机面板：同源 iframe（不鉴权，页面自身无敏感数据）
var florrFrameLoaded=false, florrProxyEnabled=false;
function florrFrameUrl(extra){var u='/florr/';if(extra)u+='?t='+encodeURIComponent(extra);return u;}
function loadFlorrFrame(){
var f=document.getElementById('florrFrame');var st=document.getElementById('florrFrameStatus');
if(!florrProxyEnabled){st.textContent='未启用代理，请配置 TG_FLORR_DASH_BASE';return;}
if(!florrFrameLoaded){f.src=florrFrameUrl();florrFrameLoaded=true;}
st.textContent='已请求加载面板';
}
function reloadFlorrFrame(){
if(!florrProxyEnabled)return loadFlorrFrame();
var f=document.getElementById('florrFrame');f.src=florrFrameUrl(Date.now());florrFrameLoaded=true;
}
function openFlorrWindow(){if(!florrProxyEnabled)return loadFlorrFrame();window.open(florrFrameUrl(Date.now()),'_blank');}

// DSH（DeepSeek harness）远程操控：同源 iframe + 自动载入 token
var dshToken='';
var dshLoaded=false;
function loadDshToken(cb){
if(dshToken){cb&&cb();return;}
fetch('/api/admin/dsh-token',{cache:'no-store'})
.then(r=>r.json())
.then(d=>{dshToken=(d&&d.token)||'';})
.catch(()=>{dshToken='';})
.then(()=>{cb&&cb();});
}
function dshUrl(extra){
var u='/dsh/';
if(dshToken)u+='?token='+encodeURIComponent(dshToken);
if(extra)u+=(dshToken?'&':'?')+extra;
return u;
}
function loadDsh(){
var f=document.getElementById('dshFrame');
if(!dshLoaded){
loadDshToken(function(){
if(!dshToken){
var st=document.getElementById('dshStatus');
st.textContent='● 未取到 token（见 ~/.dsh/data/dsh-gateway/token）';
st.style.color='var(--yellow)';
return;
}
f.src=dshUrl();dshLoaded=true;checkDsh();
});
}else{checkDsh();}
}
function reloadDsh(){
var f=document.getElementById('dshFrame');
loadDshToken(function(){f.src=dshUrl('t='+Date.now());dshLoaded=true;checkDsh();});
}
function openDshWindow(){
loadDshToken(function(){window.open(dshUrl('t='+Date.now()),'_blank');});
}
function checkDsh(){
var st=document.getElementById('dshStatus');
loadDshToken(function(){
if(!dshToken){st.textContent='● 未连接';st.style.color='var(--dim)';return;}
fetch('/api/health?token='+encodeURIComponent(dshToken),{cache:'no-store'})
.then(r=>r.ok?r.json():Promise.reject(r.status))
.then(d=>{st.textContent='● 在线 · '+(d.chats||0)+' 个会话';st.style.color='var(--green)';})
.catch(()=>{st.textContent='● 离线（DSH 未运行？）';st.style.color='var(--red)';});
});
}

// 自动刷新
function startRefresh(){clearInterval(refreshTimer);refreshTimer=setInterval(()=>{const a=document.querySelector('.view.active');if(a){const id=a.id;if(id==='v-dashboard')loadDashboard();if(id==='v-keys')loadKeys();if(id==='v-models')loadPullStatus();}},5000);}
function refreshAll(){loadDashboard();}

// 工具
function fmt(n){return n?n.toLocaleString():'0';}
function fmtDur(s){if(s<60)return s+'秒';if(s<3600)return Math.floor(s/60)+'分';return Math.floor(s/3600)+'时'+Math.floor((s%3600)/60)+'分';}
function pct(used,limit){if(!limit)return 0;return Math.min(100,(used/limit*100)).toFixed(1);}
function barColor(p){if(p>90)return 'var(--red)';if(p>70)return 'var(--yellow)';return 'var(--green)';}
function copyText(t){
if(!t)return;
// 优先使用 Clipboard API（需安全上下文：HTTPS 或 localhost）
if(navigator.clipboard&&window.isSecureContext){
navigator.clipboard.writeText(t).then(()=>toast('已复制')).catch(()=>fallbackCopy(t));
}else{
fallbackCopy(t);
}
}
// 降级方案：临时 textarea + execCommand（兼容 HTTP 局域网/Tailscale 访问）
function fallbackCopy(t){
const ta=document.createElement('textarea');
ta.value=t;
ta.style.position='fixed';ta.style.top='-9999px';ta.style.left='-9999px';
document.body.appendChild(ta);
ta.focus();ta.select();
try{document.execCommand('copy');toast('已复制');}catch(e){toast('复制失败，请手动复制',true);}
document.body.removeChild(ta);
}
function toast(msg,err){const d=document.createElement('div');d.className='toast'+(err?' err':'');d.textContent=msg;document.body.appendChild(d);setTimeout(()=>d.remove(),2500);}

// 仪表盘
async function loadDashboard(){
try{
const r=await fetch('/api/admin/status',{headers:ah()});
if(!r.ok){if(r.status===401){logout();return;}return;}
const d=await r.json();
const ks=Object.values(d.keys);
const totalDaily=ks.reduce((s,k)=>s+k.daily_used,0);
const totalReq=ks.reduce((s,k)=>s+k.daily_requests,0);
const totalKeys=ks.length;
const activeKeys=ks.filter(k=>k.active).length;
let lanUrl=location.hostname==='localhost'?'http://'+location.hostname+':3000/v1':location.origin+'/v1';
document.getElementById('lanUrl').textContent=lanUrl;
// Tailscale 地址（后端返回，跨网络设备用此地址）
const tsIp=d.tailscale_ip||'', tsDns=d.tailscale_dns||'';
if(tsIp||tsDns){
  const host=tsDns||tsIp;
  const tsBase='http://'+host+':3000/v1';
  document.getElementById('tsUrl').textContent=tsBase;
  document.getElementById('tsUrlRow').style.display='block';
  document.getElementById('adminUrl').textContent='http://'+host+':3000/admin';
}else{
  document.getElementById('adminUrl').textContent=location.origin+'/admin';
}
document.getElementById('liveStatus').textContent='在线 '+fmtDur(d.uptime);
document.getElementById('dashStats').innerHTML=`
<div class="stat"><div class="label">服务器状态</div><div class="value" style="color:var(--green)">${d.status}</div><div class="sub">运行 ${fmtDur(d.uptime)}</div></div>
<div class="stat"><div class="label">今日总 Token</div><div class="value" style="color:var(--accent)">${fmt(totalDaily)}</div><div class="sub">${totalReq} 次请求</div></div>
<div class="stat"><div class="label">API Keys</div><div class="value">${activeKeys}/${totalKeys}</div><div class="sub">启用/总数</div></div>
<div class="stat"><div class="label">并发</div><div class="value">${d.active_concurrency}/${d.max_concurrency}</div><div class="sub">${d.ollama}</div></div>
<div class="stat"><div class="label">日志大小</div><div class="value">${d.log_size_mb}MB</div><div class="sub">${d.listen}</div></div>
`;
renderSys(d.system);
florrProxyEnabled=!!d.florr_proxy_enabled;
renderFlorr(d.florr);
load7dChart();
}catch(e){console.error(e);}
}

// florr 挂机卡片——数据来自后端 collect_florr_status()（磁盘事件流，不依赖面板进程）
function renderFlorr(f){
var box=document.getElementById('florrRes');if(!box)return;
var stamp=document.getElementById('florrStamp');
if(stamp&&f&&f.ts)stamp.textContent='更新于 '+new Date(f.ts*1000).toLocaleTimeString('zh-CN',{hour12:false});
if(!f||!f.ok){
var err=(f&&f.error)||'unavailable';
var hint=err==='no_active_run'?'（没有任何挂机路数据目录）':(err==='log_unreadable'||err==='empty_log'?'（日志未就绪）':'');
box.innerHTML='<div class="res-row"><span>挂机状态</span><b style="color:var(--dim)">未运行 '+hint+'</b></div>';
return;
}
var s=f.status||{},r=f.round||{};
var code=s.code||'idle';
var col=code==='running'?'var(--green)':(code==='ended'?'var(--yellow)':'var(--dim)');
var st=r.strategy||{};
var rows=[
['状态','<b style="color:'+col+'">'+(s.label||code)+'</b> <span style="color:var(--dim)">'+(s.detail||'')+'</span>'],
['等级','<b>'+(r.level!=null?r.level:'-')+'</b> <span style="color:var(--dim)">最高 '+(r.bestLevel!=null?r.bestLevel:'-')+' · 升级 '+(r.levelUps||0)+'</span>'],
['本轮步数','<b>'+(r.steps||0)+'</b> <span style="color:var(--dim)">死亡 '+(r.deaths||0)+' · 复活 '+(r.respawns||0)+'</span>'],
['卡组变化','<b>'+(r.deckChanges||0)+'</b> <span style="color:var(--dim)">换装/认名 '+(r.deckChanges||0)+' 次</span>'],
['异常','<b>'+((r.vlmFails||0)+(r.stepErrors||0))+'</b> <span style="color:var(--dim)">模型失败 '+(r.vlmFails||0)+' · 单步异常 '+(r.stepErrors||0)+'</span>'],
['当前打法','<b>'+(st.mode||'-')+'</b> <span style="color:var(--dim)">'+(st.reason||'')+'</span>'],
];
if(typeof r.xpPct==='number')rows.push(['经验进度','<b>'+(r.xpPct*100).toFixed(0)+'%</b>']);
var rl=f.rl;
if(rl&&rl.n){
var arms=Object.keys(rl.n).map(k=>k+' '+(rl.n[k]!=null?rl.n[k]:'-')).join(' · ');
rows.push(['RL arm 计数','<span style="color:var(--dim)">'+arms+'</span>']);
rows.push(['RL 最近奖励','<b>'+(rl.reward!=null?rl.reward:'-')+'</b> <span style="color:var(--dim)">'+(rl.mode||'')+' · '+(rl.count||0)+' 次更新</span>']);
}
if(f.lastNote)rows.push(['最近决策','<span style="color:var(--dim)">'+f.lastNote+'</span>']);
box.innerHTML='<div class="res-grid"><div class="res-box">'+rows.map(x=>'<div class="res-row"><span>'+x[0]+'</span><span>'+x[1]+'</span></div>').join('')+'</div></div>';
}

// 系统资源（内存 / 显存）——数据来自后端 collect_system_metrics()，随仪表盘 5s 轮询刷新
function gb(b){return ((b||0)/1073741824).toFixed(1);}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function resSeg(v,total,color){
const w=total?Math.min(100,Math.max(0,v/total*100)):0;
return `<div class="res-seg" style="width:${w}%;background:${color}"></div>`;
}
function renderSys(s){
const el=document.getElementById('sysRes');
if(!el)return;
if(!s||!s.ok||!s.mem){
el.innerHTML='<div class="empty">系统资源采集不可用（该能力依赖 macOS 的 vm_stat / ioreg）</div>';
return;
}
const m=s.mem,g=s.gpu||{},sw=s.swap||{},procs=s.procs||[];
const cActive='var(--accent)',cWired='var(--accent2)',cComp='var(--yellow)',cFree='#0d1220';
const avail=Math.max(0,m.total-m.used);
const pressure=m.used_pct>90?'var(--red)':(m.used_pct>75?'var(--yellow)':'var(--text)');
const bar=resSeg(m.active,m.total,cActive)+resSeg(m.wired,m.total,cWired)
+resSeg(m.compressed,m.total,cComp)+resSeg(avail,m.total,cFree);
let gpuBox='';
if(g&&(g.in_use||g.pool)){
const util=g.device_util;
// GPU 利用率高是 MLX 满载的常态，不是告警项，用主色而非红色
gpuBox=`<div class="res-box">
<h3>GPU · Metal（统一内存）</h3>
<div class="res-row"><span>驱动占用</span><b>${gb(g.in_use)} GB</b></div>
<div class="res-mini"><div style="width:${g.pool?Math.min(100,g.in_use/g.pool*100).toFixed(1):0}%;background:var(--accent)"></div></div>
<div class="res-row" style="margin-top:8px"><span>可分配池</span><b>${gb(g.pool)} GB</b></div>
<div class="res-row"><span>GPU 利用率</span><b style="color:var(--accent)">${util==null?'n/a':util+'%'}</b></div>
<div class="res-row" style="margin-top:8px;font-size:11px;opacity:.75"><span>Apple Silicon 显存与内存同池，此处为其中被 GPU 驱动持有的部分</span></div>
</div>`;
}else{
gpuBox=`<div class="res-box"><h3>GPU · Metal（统一内存）</h3><div class="res-row"><span>未采集到 GPU 数据</span></div></div>`;
}
const maxRss=procs.length?procs[0].rss:1;
const procRows=procs.map(p=>`<div class="res-row"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p.name)} <span style="opacity:.6">· ${p.pid}</span></span><b>${gb(p.rss)} GB</b></div>
<div class="res-mini"><div style="width:${Math.max(1.5,p.rss/maxRss*100)}%;background:var(--accent)"></div></div>`).join('');
el.innerHTML=`
<div class="res-head">
<div class="res-big" style="color:${pressure}">${gb(m.used)}<small>/ ${gb(m.total)} GB · ${m.used_pct}% 已用</small></div>
<div class="res-stamp">可用 ${gb(avail)} GB</div>
</div>
<div class="res-bar">${bar}</div>
<div class="res-legend">
<span><i style="background:${cActive}"></i>活跃 ${gb(m.active)}G</span>
<span><i style="background:${cWired}"></i>固定 ${gb(m.wired)}G</span>
<span><i style="background:${cComp}"></i>压缩 ${gb(m.compressed)}G</span>
<span><i style="background:${cFree}"></i>空闲 ${gb(avail)}G</span>
</div>
<div class="res-grid">
${gpuBox}
<div class="res-box">
<h3>交换 / 余量</h3>
<div class="res-row"><span>Swap 已用</span><b>${sw.total?gb(sw.used)+' / '+gb(sw.total)+' GB':'未启用'}</b></div>
<div class="res-row"><span>进程常驻合计</span><b>${gb(procs.reduce((s,p)=>s+p.rss,0))} GB</b></div>
<div class="res-row"><span>压缩内存</span><b>${gb(m.compressed)} GB</b></div>
<div class="res-row"><span>缓存(inactive)</span><b>${gb(m.inactive)} GB</b></div>
</div>
</div>
<div class="res-box" style="margin-top:12px">
<h3>常驻内存 Top ${procs.length} 进程（RSS）</h3>
${procRows||'<div class="res-row"><span>无数据</span></div>'}
</div>`;
const t=new Date((s.ts||Date.now()/1000)*1000);
document.getElementById('sysStamp').textContent='更新于 '+t.toLocaleTimeString('zh-CN',{hour12:false});
}

// 7 天图表
async function load7dChart(){
try{
const r=await fetch('/api/admin/usage?days=7',{headers:ah()});
if(!r.ok)return;
const d=await r.json();
const records=d.records||[];
const max=Math.max(...records.map(r=>r.total||0),1);
document.getElementById('chart7d').innerHTML=records.map(r=>{
const h=(r.total/max*100).toFixed(0);
return `<div class="chart-col" style="height:${h}%" data-val="${fmt(r.total)}" title="${r.date}: ${fmt(r.total)} tokens, ${r.reqs}次"></div>`;
}).join('')||'<div class="empty">暂无数据</div>';
document.getElementById('chart7x').innerHTML=records.map(r=>`<span>${r.date.slice(5)}</span>`).join('');
}catch(e){console.error(e);}
}

// Keys 列表
async function loadKeys(){
try{
const r=await fetch('/api/admin/keys/list',{headers:ah()});
if(!r.ok){if(r.status===401){logout();return;}return;}
const d=await r.json();
const keys=d.keys||[];
if(!keys.length){document.getElementById('keysBody').innerHTML='<tr><td colspan="9" class="empty">暂无 Key，点击右上角新建</td></tr>';return;}
document.getElementById('keysBody').innerHTML=keys.map(k=>{
const dp=pct(k.daily_used,k.daily_tokens);
const mp=pct(k.monthly_used,k.monthly_tokens);
return `<tr>
<td class="key-cell" onclick="copyText('${k.key}')" title="点击复制完整Key">${k.key}</td>
<td>${k.name||'-'}</td>
<td><span class="pill ${k.active?'on':'off'}">${k.active?'启用':'停用'}</span></td>
<td>${fmt(k.daily_used)}<div class="bar-wrap"><div class="bar-fill" style="width:${dp}%;background:${barColor(dp)}"></div></div><div style="font-size:10px;color:var(--dim)">${dp}% / ${fmt(k.daily_tokens)}</div></td>
<td>${fmt(k.monthly_used)}<div class="bar-wrap"><div class="bar-fill" style="width:${mp}%;background:${barColor(mp)}"></div></div><div style="font-size:10px;color:var(--dim)">${mp}% / ${fmt(k.monthly_tokens)}</div></td>
<td>${k.qps}/s</td>
<td>${k.priority>0?'<span class="pill on">'+k.priority+'</span>':(k.priority<0?k.priority:0)}</td>
<td style="font-size:11px;color:var(--dim)">${k.created||'-'}</td>
<td><button class="icon-btn" onclick="editKey('${k.key}')">编辑</button> <button class="icon-btn danger" onclick="delKey('${k.key}','${k.name}')">删除</button></td>
</tr>`;}).join('');
}catch(e){console.error(e);}
}

// Key 弹窗
let editingKey=null;
function openKeyModal(){editingKey=null;document.getElementById('keyModalTitle').textContent='新建 API Key';document.getElementById('kName').value='';document.getElementById('kDaily').value=1000000;document.getElementById('kMonthly').value=30000000;document.getElementById('kQps').value=5;document.getElementById('kPriority').value=0;document.getElementById('kLimited').value='1';document.getElementById('kActive').value='1';document.getElementById('keyModal').classList.add('show');}
async function editKey(key){
try{
const r=await fetch('/api/admin/keys/list',{headers:ah()});
const d=await r.json();
const k=d.keys.find(x=>x.key===key);
if(!k)return;
editingKey=key;
document.getElementById('keyModalTitle').textContent='编辑 Key: '+(k.name||key);
document.getElementById('kName').value=k.name||'';
document.getElementById('kDaily').value=k.daily_tokens;
document.getElementById('kMonthly').value=k.monthly_tokens;
document.getElementById('kQps').value=k.qps;
document.getElementById('kPriority').value=k.priority||0;
document.getElementById('kLimited').value=k.rate_limited?'1':'0';
document.getElementById('kActive').value=k.active?'1':'0';
document.getElementById('keyModal').classList.add('show');
}catch(e){console.error(e);}
}
function closeKeyModal(){document.getElementById('keyModal').classList.remove('show');}
async function saveKey(){
const data={name:document.getElementById('kName').value.trim()||'未命名',daily_tokens:parseInt(document.getElementById('kDaily').value)||0,monthly_tokens:parseInt(document.getElementById('kMonthly').value)||0,qps:parseInt(document.getElementById('kQps').value)||5,priority:parseInt(document.getElementById('kPriority').value)||0,rate_limited:document.getElementById('kLimited').value==='1',active:document.getElementById('kActive').value==='1'};
if(editingKey)data.key=editingKey;
try{
const r=await fetch('/api/admin/keys',{method:'POST',headers:ah(),body:JSON.stringify(data)});
const d=await r.json();
if(r.ok){closeKeyModal();toast(editingKey?'已更新':'已创建: '+d.key);loadKeys();if(!editingKey)copyText(d.key);}
else{toast(d.error?.message||'保存失败',true);}
}catch(e){toast('网络错误',true);}
}
async function delKey(prefix,name){
if(!confirm('确定删除 Key "'+name+'"？此操作不可恢复。'))return;
try{
const r=await fetch('/api/admin/keys/'+prefix,{method:'DELETE',headers:ah()});
if(r.ok){toast('已删除');loadKeys();}else{toast('删除失败',true);}
}catch(e){toast('网络错误',true);}
}

// ===== 模型管理 =====
let modelRefreshTimer=null;
async function loadModels(){
try{
const r=await fetch('/api/admin/models',{headers:ah()});
if(!r.ok){if(r.status===401){logout();return;}document.getElementById('modelsBody').innerHTML='<tr><td colspan="5" class="empty">加载失败</td></tr>';return;}
const d=await r.json();
const models=d.models||[];
if(!models.length){document.getElementById('modelsBody').innerHTML='<tr><td colspan="5" class="empty">暂无模型，点击右上角拉取</td></tr>';return;}
document.getElementById('modelsBody').innerHTML=models.map(m=>{
const det=m.details||{};
const q=det.quantization_level||'-';
const fam=(det.family||det.families||'-');
const param=det.parameter_size||'-';
const ts=!m.modified?null:(typeof m.modified==='number'?(m.modified<1e12?m.modified*1000:m.modified):new Date(m.modified).getTime());
const mod=ts?new Date(ts).toLocaleDateString('zh-CN'):'-';
const isMLX=m.upstream==='rapid-mlx';
const isVirtual=m.upstream==='gateway';
const srcPill=isVirtual
  ?`<span class="pill" style="background:rgba(168,85,247,0.15);color:#a855f7;border:1px solid rgba(168,85,247,0.35)">🎲 auto</span>`
  :(isMLX
  ?`<span class="pill" style="background:rgba(34,197,94,0.15);color:#22c55e;border:1px solid rgba(34,197,94,0.3)">🟢 MLX</span>`
  :`<span class="pill" style="background:rgba(148,163,184,0.15);color:#94a3b8;border:1px solid rgba(148,163,184,0.25)">⚪ Ollama</span>`);
const sizeCell=isVirtual?'—':(m.size_gb+' GB');
return `<tr>
<td style="font-family:'SF Mono',monospace;color:var(--accent);font-size:12px">${m.name} ${srcPill}</td>
<td>${sizeCell}</td>
<td><span class="pill on">${q}</span></td>
<td>${param} <span style="color:var(--dim);font-size:11px">${fam}</span></td>
<td style="font-size:11px;color:var(--dim)">${mod}</td>
</tr>`;}).join('');
loadPullStatus();
}catch(e){console.error(e);document.getElementById('modelsBody').innerHTML='<tr><td colspan="6" class="empty">加载失败</td></tr>';}
}

async function loadPullStatus(){
try{
const r=await fetch('/api/admin/models/pull/status',{headers:ah()});
if(!r.ok)return;
const d=await r.json();
const tasks=d.tasks||[];
const active=tasks.filter(t=>t.status!=='done'&&t.status!=='cancelled'&&t.status!=='failed');
if(!tasks.length){document.getElementById('pullTasks').innerHTML='';return;}
document.getElementById('pullTasks').innerHTML=tasks.map(t=>{
const isDone=t.status==='done';
const isFailed=t.status==='failed';
const isCancelled=t.status==='cancelled';
const isRunning=!isDone&&!isFailed&&!isCancelled;
const color=isDone?'var(--green)':(isFailed?'var(--red)':(isCancelled?'var(--dim)':'var(--accent)'));
const pctVal=t.progress||0;
const doneMB=t.completed?(t.completed/1e6).toFixed(0):0;
const totalMB=t.total?(t.total/1e6).toFixed(0):0;
const sizeInfo=t.total?`${doneMB}/${totalMB} MB`:'';
const statusText=isDone?'✅ 完成':(isFailed?'❌ 失败':(isCancelled?'⊘ 已取消':'⏳ '+t.status));
return `<div class="card" style="padding:14px;margin-bottom:8px">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
<div style="font-size:13px;font-weight:600">${t.name} <span style="color:${color};font-size:12px;font-weight:400">${statusText}</span></div>
${isRunning?`<button class="icon-btn danger" onclick="cancelPull('${t.id}')">取消</button>`:''}
</div>
${isRunning?`<div class="bar-wrap"><div class="bar-fill" style="width:${pctVal}%;background:${color}"></div></div><div style="font-size:11px;color:var(--dim);margin-top:4px">${pctVal}% ${sizeInfo}</div>`:''}
${isFailed&&t.error?`<div style="font-size:11px;color:var(--red);margin-top:4px">${t.error}</div>`:''}
</div>`;}).join('');
// 如果有运行中的任务，刷新模型列表
if(active.length&&modelRefreshTimer===null){modelRefreshTimer=setTimeout(()=>{modelRefreshTimer=null;loadModels();},3000);}
}catch(e){console.error(e);}
}

function openPullModal(){document.getElementById('pullName').value='';document.getElementById('pullModal').classList.add('show');}
function closePullModal(){document.getElementById('pullModal').classList.remove('show');}
async function startPull(){
const name=document.getElementById('pullName').value.trim();
if(!name){toast('请输入模型名称',true);return;}
try{
const r=await fetch('/api/admin/models/pull',{method:'POST',headers:ah(),body:JSON.stringify({name})});
const d=await r.json();
if(r.ok){closePullModal();toast('开始拉取: '+name);loadPullStatus();}
else{toast(d.error?.message||'拉取失败',true);}
}catch(e){toast('网络错误',true);}
}
async function cancelPull(taskId){
if(!confirm('确定取消拉取任务？'))return;
try{
const r=await fetch('/api/admin/models/pull/'+taskId,{method:'DELETE',headers:ah()});
if(r.ok){toast('已取消');loadPullStatus();}else{toast('取消失败',true);}
}catch(e){toast('网络错误',true);}
}
async function delModel(name){
if(!confirm('确定删除模型 "'+name+'"？此操作不可恢复，模型文件将被永久删除。'))return;
try{
const r=await fetch('/api/admin/models/'+encodeURIComponent(name),{method:'DELETE',headers:ah()});
if(r.ok){toast('已删除');loadModels();}else{const d=await r.json().catch(()=>{});toast(d?.error?.message||'删除失败',true);}
}catch(e){toast('网络错误',true);}
}

// 用量统计
async function loadUsage(){
try{
const r=await fetch('/api/admin/usage?days=30',{headers:ah()});
if(!r.ok)return;
const d=await r.json();
const records=d.records||[];
const totalT=records.reduce((s,r)=>s+r.total,0);
const totalP=records.reduce((s,r)=>s+r.prompt,0);
const totalC=records.reduce((s,r)=>s+r.completion,0);
const totalR=records.reduce((s,r)=>s+r.reqs,0);
document.getElementById('usageStats').innerHTML=`
<div class="stat"><div class="label">30天总 Token</div><div class="value" style="color:var(--accent)">${fmt(totalT)}</div></div>
<div class="stat"><div class="label">30天 Prompt</div><div class="value" style="color:var(--blue)">${fmt(totalP)}</div></div>
<div class="stat"><div class="label">30天 Completion</div><div class="value" style="color:var(--green)">${fmt(totalC)}</div></div>
<div class="stat"><div class="label">30天请求数</div><div class="value">${fmt(totalR)}</div></div>`;
document.getElementById('usageBody').innerHTML=records.length?records.map(r=>`<tr><td>${r.date}</td><td>${r.reqs}</td><td>${fmt(r.prompt)}</td><td>${fmt(r.completion)}</td><td><b>${fmt(r.total)}</b></td></tr>`).reverse().join(''):'<tr><td colspan="5" class="empty">暂无数据</td></tr>';
}catch(e){console.error(e);}
}

// 请求日志
async function loadLogs(){
try{
const limit=document.getElementById('logLimit').value;
const r=await fetch('/api/admin/recent-logs?limit='+limit,{headers:ah()});
if(!r.ok)return;
const d=await r.json();
const logs=d.logs||[];
document.getElementById('logsList').innerHTML=logs.length?logs.map(l=>`<div class="log-row"><span class="log-time">${l.time||''}</span><span class="log-key">${l.api_key||'-'}</span><span class="log-model">${l.model||''}</span><span class="log-tokens">${fmt(l.total_tokens)}</span><span class="log-ip">${l.client_ip||''}</span></div>`).join(''):'<div class="empty">暂无日志记录</div>';
}catch(e){console.error(e);}
}

// 启动 - 自动尝试登录（admin token 为空时也可直接进入）
async function init(){
  // 先尝试已保存的 token
  if(ADMIN_TOKEN){
    try{
      const r=await fetch('/api/admin/status',{headers:{'X-Admin-Token':ADMIN_TOKEN}});
      if(r.ok){showApp();return;}
    }catch(e){}
  }
  // 尝试空 token（后端禁用 token 时直接通过）
  try{
    const r=await fetch('/api/admin/status',{headers:{'X-Admin-Token':''}});
    if(r.ok){
      ADMIN_TOKEN='';
      localStorage.setItem('tg_admin_token','');
      showApp();
      return;
    }
  }catch(e){}
  // 都失败则显示登录页
  document.getElementById('loginWrap').style.display='flex';
  document.getElementById('adminTokenInput').focus();
}
init();
</script>
</body>
</html>"""


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# ---------- gmlx batch 残留的即时重启（网关层兜底） ----------
# 2026-11-14 故障复盘：gmlx 上游在「同模型并发」时触发 mid-flight 注入缺陷，
# 报 `Generation failed: Cannot broadcast array of shape (1,2,2) into shape (3,2,1)`。
# 该错误会污染 gmlx 的 batch 状态：即使后续请求排到队首，也会继续 500，且串行锁
# 被「客户端已断开但上游还在跑」的残留请求占死 300s+（等 read_timeout 才释放）。
#
# dsh-gateway 侧的 backend-watch 已经能对真实轮次的这个特征做事件驱动重启，但它
# 只能看见「轮次失败」这一层；网关这层才是第一个撞上 broadcast 的地方，而且它同时
# 握有串行锁 —— 在这里立刻重启，比等 dsh 那层更快、更直接，也顺带把锁释放掉。
#
# 为什么用「特征 + 冷却」而不是无条件重启：broadcast 是确定性故障（响应体里出现
# 固定字符串），但同一时刻可能有多条请求同时撞上，每条都触发重启会形成重启风暴。
# 冷却窗内只重启一次，其余请求的报错直接透传（反正重启脚本已经在跑）。
_GB_RESTART_SCRIPT = os.path.expanduser("~/.ollama-token-gateway/tools/start-flash.py")
_GB_RESTART_COOLDOWN_S = _env_num("TG_GB_RESTART_COOLDOWN", 120, minimum=5)
_GB_RESTART_MAX_PER_HOUR = _env_num("TG_GB_RESTART_MAX_PER_HOUR", 6, minimum=1)
_GB_RESTART_LOCK = threading.Lock()
_GB_RESTART_TIMES: List[float] = []


def _looks_broadcast_wedge(err_text: str) -> bool:
    """上游是否报 gmlx 的 batch 残留（确定性故障特征）。"""
    if not err_text:
        return False
    return ("Cannot broadcast" in err_text) or ("Generation failed" in err_text)


# ---------- 维护窗口识别（计划内重启 / 预热 / 内存保护） ----------
# 为什么需要这一层：8090 的重启窗口约 40–60s，期间端口是关闭的，连接必然被拒。
# 网关若把这种「自己人造成的短暂不可用」报成 502 bad_gateway，客户端看到的就是一条
# 长得像故障的报错——查下去只会发现 Ollama 一直是好的、gmlx 只是刚重启完，白折腾。
# 判定依据不靠猜：复用重启脚本自己的 flock 与内存看门狗的状态文件，这两个信号
# 本来就是"谁正在动后端"的唯一真源。
_START_FLASH_LOCK = os.path.expanduser("~/.ollama-token-gateway/start-flash.lock")
_MEM_WD_STATE = os.path.expanduser("~/.ollama-token-gateway/logs/mem-watchdog.state.json")


def _restart_in_progress() -> bool:
    """start-flash.py 全程持有 flock：抢不到锁 = 正在重启/预热，抢得到 = 没人在动。

    注意锁的"存在"不代表占用 —— flock 是随进程退出释放的咨询锁，锁文件常年存在。
    必须真的去 try-lock 才能判定，不能看文件在不在。
    """
    try:
        import fcntl
        with open(_START_FLASH_LOCK, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass
    except OSError:
        return False
    return False


def _mem_guard_draining(max_age_s: float = 120.0) -> bool:
    """内存看门狗是否正按策略停着后端。心跳过期说明看门狗自己挂了 → 不下结论。"""
    try:
        with open(_MEM_WD_STATE, "r", encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        return False
    if not st.get("draining"):
        return False
    try:
        return (time.time() - float(st.get("heartbeat") or 0)) <= max_age_s
    except (TypeError, ValueError):
        return False


def _backend_hostport(host: str):
    try:
        p = urllib.parse.urlparse(host)
        return (p.hostname or "127.0.0.1", p.port or 80)
    except ValueError:
        return None


def _wait_backend_ready(host: str, cap_s: float = 60.0) -> bool:
    """在重启窗口内等后端端口重新可连。

    只等"能 accept"，不等"模型已加载"——加载是后台预热的，端口起来就能接请求，
    让它在网关这层阻塞 60s，比回一个 502 让客户端整轮失败要划算。
    等待过程中一旦发现重启已结束却仍连不上（= 真故障），立刻放弃，不无谓拖延。
    """
    hp = _backend_hostport(host)
    if not hp:
        return False
    deadline = time.time() + max(0.0, cap_s)
    while time.time() < deadline:
        try:
            with socket.create_connection(hp, timeout=1.0):
                return True
        except OSError:
            if not _restart_in_progress():
                return False
            time.sleep(0.5)
    return False


def _maybe_restart_gmlx_for_wedge(err_text: str, host: str = ""):
    """检测到 broadcast 残留时，冷却窗内 fire-and-forget 重启 gmlx。

    返回 True 表示本次确实触发了重启（仅用于日志，调用方无需据此改变行为）。
    只对 Rapid-MLX 上游（gmlx）生效；Ollama 的 host 不该被误重启。
    """
    if not _looks_broadcast_wedge(err_text):
        return False
    if host and host not in RAPID_MLX_HOSTS:
        return False
    now = time.time()
    with _GB_RESTART_LOCK:
        # 清理一小时窗口外的历史
        _GB_RESTART_TIMES[:] = [t for t in _GB_RESTART_TIMES if now - t < 3600]
        if _GB_RESTART_TIMES and now - _GB_RESTART_TIMES[-1] < _GB_RESTART_COOLDOWN_S:
            return False
        if len(_GB_RESTART_TIMES) >= _GB_RESTART_MAX_PER_HOUR:
            log(f"⚠️ gmlx 重启已到每小时上限 {_GB_RESTART_MAX_PER_HOUR} 次，不再重启，请人工介入")
            return False
        _GB_RESTART_TIMES.append(now)
    if not os.path.isfile(_GB_RESTART_SCRIPT):
        log(f"⚠️ gmlx 重启脚本不存在：{_GB_RESTART_SCRIPT}，跳过自动重启")
        return False
    log(f"🔄 检测到 gmlx batch 残留（{err_text[:120]}），触发重启 {_GB_RESTART_SCRIPT}")
    try:
        # 脱离会话 + 忽略输出，重启脚本自己会停旧进程、拉新进程、轮询健康
        subprocess.Popen(
            ["python3", "-u", _GB_RESTART_SCRIPT],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={**os.environ, "NO_PROXY": "*", "no_proxy": "*"},
        )
        return True
    except Exception as e:
        log(f"⚠️ 拉起 gmlx 重启脚本失败: {type(e).__name__}: {e}")
        return False


# ---------- Tailscale 信息（带 60s 缓存） ----------
_ts_cache = {"ts": 0.0, "ip": "", "dns": ""}
_ts_cache_lock = threading.Lock()


def _find_tailscale_bin() -> str:
    """查找 tailscale 可执行文件绝对路径（launchd 环境 PATH 通常不含 /usr/local/bin）。"""
    for p in (
        "/usr/local/bin/tailscale",
        "/opt/homebrew/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def get_tailscale_info() -> Tuple[str, str]:
    """返回 (tailscale_ip, tailscale_dns)，失败返回 ("", "")。带 60 秒缓存。"""
    with _ts_cache_lock:
        now = time.time()
        if now - _ts_cache["ts"] < 60 and (_ts_cache["ip"] or _ts_cache["dns"]):
            return _ts_cache["ip"], _ts_cache["dns"]
        ip, dns = "", ""
        import subprocess
        bin_path = _find_tailscale_bin()
        if bin_path:
            try:
                r = subprocess.run([bin_path, "ip", "-4"], capture_output=True, text=True, timeout=3)
                if r.returncode == 0:
                    ip = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
            except Exception:
                pass
            try:
                r = subprocess.run(
                    [bin_path, "status", "--json"],
                    capture_output=True, text=True, timeout=3,
                )
                if r.returncode == 0:
                    d = json.loads(r.stdout)
                    dns = (d.get("Self", {}) or {}).get("DNSName", "").rstrip(".")
            except Exception:
                pass
        _ts_cache["ts"] = now
        _ts_cache["ip"] = ip
        _ts_cache["dns"] = dns
        return ip, dns


# ---------- 配置加载与默认值 ----------
DEFAULT_CONFIG = {
    "keys": {
        # 安全：默认不内置任何真实 key。正式 key 由 config.json（gitignored，不入库）提供。
        # 首次运行若缺失 config.json 会写出本默认配置，故此处必须为空，避免把密钥写进磁盘。
    },
    "global": {
        "max_concurrency": DEFAULT_MAX_CONCURRENCY,
        "allow_models": ["*"],          # 允许的模型，*=全部
        "deny_models": [],
        "listen_host": LISTEN_HOST,
        "listen_port": LISTEN_PORT,
    },
    "admin": {
        "token": "",  # 留空 = 依赖 Tailscale 等网络层鉴权（admin 接口开放）；暴露于不可信网络时必须设强口令
    }
}


def load_config() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False))
        log(f"✅ 生成默认配置文件: {CONFIG_FILE}")
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        # 合并默认值
        for k, v in DEFAULT_CONFIG["global"].items():
            cfg.setdefault("global", {})
            cfg["global"].setdefault(k, v)
        for k, v in DEFAULT_CONFIG["admin"].items():
            cfg.setdefault("admin", {})
            cfg["admin"].setdefault(k, v)
        return cfg
    except Exception as e:
        log(f"⚠️ 配置文件解析失败，使用默认配置: {e}")
        return DEFAULT_CONFIG


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))


# ---------- 用量统计 ----------
def get_today() -> str:
    return time.strftime("%Y-%m-%d")

def get_month() -> str:
    return time.strftime("%Y-%m")


# ---------- 实测耗时统计（balanced 的 speed 因子数据源） ----------
# 速度必须用**实测耗时**度量，不能用参数量反推：实测 122B（MLX + APC）在 3k~20k
# 上下文区间比 gemma4 8B（Ollama，无前缀缓存）快约 2.7 倍，"小模型一定更快"在这里不成立。
# 按 prompt 规模分桶记录真实耗时取中位数；样本不足时返回 None，由调用方给中性分，
# 避免用两三条样本决定路由。
SPEED_BUCKET_EDGES = (3000, 20000)          # prompt token 分桶边界
SPEED_BUCKET_N = len(SPEED_BUCKET_EDGES) + 1
SPEED_WINDOW = _env_num("TG_SPEED_WINDOW", 200, minimum=10)
SPEED_MIN_SAMPLES = _env_num("TG_SPEED_MIN_SAMPLES", 12, minimum=2)
# 字符→token 的粗略换算（中英混排实测约 0.5），只用于选桶，不参与计费。
# 下限定 0.01：设成 0 会让所有请求都映射到 0 token（全都落进最小桶），速度因子退化为单一桶。
TOKENS_PER_CHAR = _env_num("TG_TOKENS_PER_CHAR", 0.5, cast=float, minimum=0.01)
# 速度软映射的参考耗时：speed = tau/(tau+t)。用绝对值而非"相对最快者"，
# 否则池内一个极快的微模型（如 0.2s 的视觉微调用）会把其余候选统一压到 0.05 下限。
SPEED_TAU = _env_num("TG_SPEED_TAU", 10.0, cast=float, minimum=0.5)


# 图片占用的 prompt token：实测本机 VLM 上游按面积线性计费，约 980 tok / 百万像素
# （384²=146、768²=578、1536²=2306，三点一致）。拿不到宽高时按一张 768² 的名义值计。
IMG_TOKENS_PER_MPIX = _env_num("TG_IMG_TOKENS_PER_MPIX", 980, cast=float, minimum=1)
IMG_TOKENS_NOMINAL = _env_num("TG_IMG_TOKENS_NOMINAL", 600, minimum=1)
# 只解前 256KB base64 就够读到图头（PNG 的 IHDR / JPEG 的 SOF 都在文件前部）
_IMG_HEADER_B64 = 262144


def _min_max_tokens_for(is_rapid: bool, is_vlm: bool, has_image: bool, has_tools: bool) -> int:
    """本次请求应强制的最小 max_tokens；返回 0 表示不强制（保持客户端原值）。

    按**请求类型**而非主机判定：122B 同时挂在 RAPID_MLX_HOSTS 与 RAPID_MLX_VLM_HOSTS
    上，纯文本的 agent 请求同样会命中 VLM 豁免；而视觉调用要的是"短结构化输出 +
    低延迟"，把 200 抬到 32768 会让模型长篇胡写，单次请求从 ~30s 涨到 10 分钟，
    期间一直占着 global 并发额度（实测 10 个槽位被占满 → 所有客户端瞬时 429）。

    非 Rapid-MLX（Ollama）侧必须有**纯文本下限**：gemma4 这类会"思考"的模型先把预算
    烧在思维链上，预算耗尽时 content 为空、finish_reason=length，客户端只看到一条空
    回复（实测 max_tokens=64 → content 0 字符 / reasoning 233 字符 / completion=64）。
    """
    if is_rapid:
        if not is_vlm:
            return _env_num("TG_MIN_MAX_TOKENS", 32768, minimum=0)
        if has_image:
            return 0
        if has_tools:
            return _env_num("TG_MIN_MAX_TOKENS_TOOLS", 8192, minimum=0)
        return 0
    # Ollama 等非 Rapid-MLX 上游
    if has_image:
        return 0                      # 视觉调用要短输出，维持原语义
    if has_tools:
        return _env_num("TG_MIN_MAX_TOKENS_TOOLS", 8192, minimum=0)
    return _env_num("TG_MIN_MAX_TOKENS_TEXT", 2048, minimum=0)


def _data_uri_megapixels(url) -> Optional[float]:
    """从 base64 data URI 读出图像面积（百万像素）；非 data URI 或解析失败返回 None。

    只解 PNG 与 JPEG 的图头，不解码像素：目的是估算 prompt token，不需要图像内容。
    不支持远程 http(s) URL —— 那里取宽高要额外发一次请求，不值得放在请求路径上。
    """
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    head, _, b64 = url.partition(",")
    if "base64" not in head or not b64:
        return None
    try:
        # 截断后长度必须是 4 的倍数，否则 b64decode 会因填充错误抛异常
        raw = base64.b64decode(b64[:_IMG_HEADER_B64][: (_IMG_HEADER_B64 // 4) * 4])
    except Exception:
        return None
    w = h = 0
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        try:
            w, h = struct.unpack(">II", raw[16:24])
        except struct.error:
            return None
    elif raw[:2] == b"\xff\xd8":
        sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
               0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
        i = 2
        while i + 9 <= len(raw):
            if raw[i] != 0xFF:
                i += 1
                continue
            marker = raw[i + 1]
            if marker == 0xFF:          # 填充字节
                i += 1
                continue
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2                  # 无载荷段
                continue
            seg = struct.unpack(">H", raw[i + 2:i + 4])[0]
            if seg < 2:
                return None
            if marker in sof:
                h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                break
            i += 2 + seg
    if not w or not h or w * h > 50_000_000:   # 超过 50MP 视为异常数据，不采信
        return None
    return w * h / 1e6


def _latency_names(model: str) -> Tuple[str, ...]:
    """把模型名展开成「上游 id + 别名」两种记账键。

    必须两个方向都覆盖：auto 候选池里的模型名可能是上游 id（快照内取到的名字），
    而用量日志里记的可能是别名（客户端调用时写的那一侧）。只记一边就会出现
    「实时跑过的请求能查到速度样本，重启后同一模型却查不到」的错位。
    """
    if not model:
        return ()
    names = [model]
    alt = _MODEL_REVERSE_ALIAS.get(model) or MODEL_ALIASES.get(model)
    if alt and alt != model:
        names.append(alt)
    return tuple(names)


class LatencyStats:
    """按 (模型, prompt 桶) 记录真实耗时，供 speed 因子取中位数。"""

    def __init__(self):
        self._data: Dict[str, List[deque]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def bucket_of(prompt_tokens: int) -> int:
        pt = max(0, int(prompt_tokens or 0))
        for i, edge in enumerate(SPEED_BUCKET_EDGES):
            if pt < edge:
                return i
        return SPEED_BUCKET_N - 1

    def record(self, model: str, prompt_tokens: int, elapsed_s: float) -> bool:
        """写入一条实测耗时；模型名会按「id + 别名」双记。返回是否真的记了。"""
        if not model or elapsed_s is None or elapsed_s <= 0:
            return False
        names = _latency_names(model)
        if not names:
            return False
        b = self.bucket_of(prompt_tokens)
        val = float(elapsed_s)
        with self._lock:
            for name in names:
                buckets = self._data.get(name)
                if buckets is None:
                    buckets = [deque(maxlen=SPEED_WINDOW) for _ in range(SPEED_BUCKET_N)]
                    self._data[name] = buckets
                buckets[b].append(val)
        return True

    def estimate(self, model: str, prompt_tokens: int) -> Optional[float]:
        """该模型在给定 prompt 规模下的典型耗时（秒）；该桶样本不足返回 None。

        不做跨桶回退：不同规模量级的耗时不可互换，用别的桶顶替等于编造一个数字
        （实测 8B 在 3k~20k 桶无样本时曾被 0.5s 的短请求样本"冒充"成 1.24s）。
        宁可返回 None 让上游给中性分，也不拿不可比的样本充数。
        """
        if not model:
            return None
        b = self.bucket_of(prompt_tokens)
        with self._lock:
            buckets = self._data.get(model)
            if not buckets:
                return None
            samples = list(buckets[b])
        if len(samples) < SPEED_MIN_SAMPLES:
            return None
        samples.sort()
        return samples[len(samples) // 2]

    def seed_from_usage(self, path: Path, max_rows: int = 20000) -> int:
        """启动时用最近的用量日志预热，避免重启后 speed 因子失明。"""
        if not path.exists():
            return 0
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                block = min(size, 8 * 1024 * 1024)
                f.seek(max(0, size - block))
                tail = f.read().decode("utf-8", "replace").splitlines()[-max_rows:]
        except Exception:
            return 0
        n = 0
        for line in tail:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if self.record(r.get("model", ""), r.get("prompt_tokens", 0), r.get("elapsed_s") or 0):
                n += 1
        return n

    def snapshot(self) -> Dict[str, List[int]]:
        """每个模型的样本数，供 /stats 与排查用。"""
        out: Dict[str, List[int]] = {}
        with self._lock:
            for m, buckets in self._data.items():
                out[m] = [len(q) for q in buckets]
        return out


MODEL_LATENCY = LatencyStats()


# ---------------- 前缀缓存亲和（会话粘性） ----------------
# 上游（llama.cpp / Ollama / gmlx）都按 **token 前缀** 复用 KV：同一段上下文命中时
# prefill≈0，换一个模型就等于把整段上下文重算一遍。实测 15k 上下文冷 prefill 耗时
# flash 15.5s / mid 7.4s / light 7.6s / gptoss 7.1s（由 speed.json 相邻桶差分得出），
# 而命中后只剩 decode。所以"这段前缀谁已经看过"是真实成本，必须在路由时参与比较，
# 不能每轮都从零挑一个当轮最优。
PREFIX_IDX_MAX = _env_num("TG_PREFIX_IDX_MAX", 4096, minimum=64)
PREFIX_IDX_TTL = _env_num("TG_PREFIX_IDX_TTL", 3600, minimum=30)
# 命中可信度衰减：上游可能因为换 slot / 卸载 / 显存压力丢掉 KV。半衰期 15 分钟，
# 比"命中即全额抵扣"保守，也比"只认上一条请求"实用。
PREFIX_CREDIT_HALFLIFE = _env_num("TG_PREFIX_CREDIT_HALFLIFE", 900, cast=float, minimum=10)
# 短请求不值得为缓存改变路由（省下的 prefill 不足 1s，却要多背一次模型偏差）
PREFIX_MIN_TOKENS = _env_num("TG_PREFIX_MIN_TOKENS", 800, minimum=0)
# 单次最多抵扣 90% 的耗时：剩下的是 decode + 首个 token 的固定开销，命中也不能抹掉
PREFIX_MAX_CREDIT = _env_num("TG_PREFIX_MAX_CREDIT", 0.9, cast=float, minimum=0.0)
PREFIX_MAX_BOUNDARIES = _env_num("TG_PREFIX_MAX_BOUNDARIES", 256, minimum=4)
# 每个模型没测到 prefill 速率时的保守缺省（ms/token，约 700 tok/s）
PREFIX_DEFAULT_MS = _env_num("TG_PREFIX_DEFAULT_MS", 0.6, cast=float, minimum=0.01)
# 请求感知的 TTFT 软映射参考值：τ=0.5s（人对首字延迟的敏感门限附近）
LAT_TAU = _env_num("TG_LAT_TAU", 0.5, cast=float, minimum=0.02)
# 把 spec 的 decode 速率折算成固定开销时的名义输出长度
NOMINAL_OUT_TOKENS = _env_num("TG_NOMINAL_OUT_TOKENS", 200, minimum=1)
# "省下 N 秒"折算成 cache 因子的参考尺度：saved/(saved+τ)
PREFIX_SAVED_TAU = _env_num("TG_PREFIX_SAVED_TAU", 3.0, cast=float, minimum=0.2)
# 会话粘性的容忍度：留在原模型最多可以多花几秒（换模型 = 整段 prefill 重算，
# 而重算的代价已经算在 t_eff 里，这里留的只是"估算噪声 + 抖动"的余量）
PREFIX_STICKY_EXTRA_S = _env_num("TG_PREFIX_STICKY_EXTRA_S", 2.0, cast=float, minimum=0.0)
# 忙模型被前缀缓存"抢回来"的门限：省下的时间必须大于排队代价
PREFIX_BYPASS_MIN_S = _env_num("TG_PREFIX_BYPASS_MIN_S", 2.0, cast=float, minimum=0.0)
PREFIX_BYPASS_MAX_LOAD = _env_num("TG_PREFIX_BYPASS_MAX_LOAD", 1, minimum=0)


def _auto_decision(req_model: str, picked: str, host: str, why: str) -> dict:
    """把 auto 的一次决策落成结构化字段，随用量账本一起持久化。

    为什么从 why 里反解而不是直接在 _auto_pick_model 里塞字典：why 已经是该函数
    唯一的对外产物（日志、admin 状态、模拟器都在用同一句话），改它的签名会连带
    影响三处调用与既有文档；而这里的解析只在"每条 auto 请求写账本"时跑一次，
    正则失败也只是少几个字段，不会影响路由。
    """
    d = {"req_model": req_model, "picked": picked, "upstream": host, "why": why}
    w = why or ""
    m = re.search(r"综合 ([\d.]+)", w)
    if m:
        try:
            d["score_total"] = round(float(m.group(1)), 4)
        except ValueError:
            pass
    m = re.search(r"任务族 (\S+?)[；;）)]", w) or re.search(r"任务族 (\w+)", w)
    if m:
        d["task"] = m.group(1)
    m = re.search(r"（(\d+) 个候选）", w) or re.search(r"候选 (\d+) 个", w)
    if m:
        d["cands"] = int(m.group(1))
    sc = {}
    for k, v in re.findall(r"([A-Za-z_]+)=([\d.]+)", w):
        try:
            sc[k] = round(float(v), 4)
        except ValueError:
            continue
    if sc:
        d["scores"] = sc
    # 驻留：本次选中的模型是否要冷加载、加载多少秒。单独成字段而不是只留在 why 里，
    # 才能回答"这台机器一天有几次请求在等权重读盘"——那是可优化的延迟，而不是噪声。
    m = re.search(r"resident=[\d.]+\[(hot|cold\+evict|cold)", w)
    if m:
        d["resident"] = m.group(1)
    m = re.search(r"需冷加载 ([\d.]+)s", w)
    if m:
        try:
            d["load_s"] = round(float(m.group(1)), 2)
        except ValueError:
            pass
    return d


class PrefixCacheIndex:
    """前缀指纹 → 哪个 (模型, 上游) 真的算过它，用于会话粘性。

    指纹按 message 边界累积：h_k = H(h_{k-1} ‖ H(msg_k))，并用 tools 定义做盐。
    用累积哈希而不是整段哈希，是因为 agent 续写一轮时请求 = 上一轮请求 + 新消息，
    整段哈希必然不命中，而 h_{N-1} 正好等于上一次的末端边界 —— 这样"同一会话第二
    轮"也能识别为前缀命中。

    条目值 (时间戳, 该边界对应的 token 数)，token 数优先用上游回报的真实
    prompt_tokens 按字符占比切分，拿不到时按当前请求的估算比例折算。
    查找从最长边界往回走，第一个含有该模型的边界就是它缓存住的前缀长度。
    """

    def __init__(self):
        self._idx: "OrderedDict[str, Dict[str, Tuple[float, float]]]" = OrderedDict()
        self._lock = threading.Lock()
        self._stat = {"lookups": 0, "hit_reqs": 0, "hit_tokens": 0.0,
                      "notes": 0, "evicted": 0}

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).hexdigest()

    @classmethod
    def _msg_src(cls, msg: dict) -> str:
        """把一条 message 归一化成参与指纹的字符串。

        图片部分只取尾部指纹，不解 base64 全量哈希：一张 768² PNG 的 data URI 上百万
        字符，整段哈希会让每个请求多花几十毫秒，而尾部 256 字符已足以区分不同截图。
        """
        if not isinstance(msg, dict):
            return str(msg)
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for p in content:
                if not isinstance(p, dict):
                    parts.append(str(p))
                    continue
                if p.get("type") in ("image_url", "image", "input_image"):
                    u = p.get("image_url")
                    u = u.get("url") if isinstance(u, dict) else u
                    parts.append("img:" + (cls._digest(u[-256:]) if isinstance(u, str) else "?"))
                else:
                    parts.append(json.dumps(p, sort_keys=True, ensure_ascii=False, default=str))
            body = "|".join(parts)
        elif isinstance(content, str):
            body = content
        else:
            body = json.dumps(content, sort_keys=True, ensure_ascii=False, default=str)
        return f"{msg.get('role') or ''}|{msg.get('name') or ''}|{body}"

    @staticmethod
    def _msg_tokens(msg: dict) -> float:
        """这条 message 在 prompt 里占的 token 估算（正文 + 图片），只用于算比例。"""
        if not isinstance(msg, dict):
            return 1.0
        tok = 0.0
        content = msg.get("content")
        if isinstance(content, str):
            tok += len(content) * TOKENS_PER_CHAR
        elif isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") in ("image_url", "image", "input_image"):
                    tok += IMG_TOKENS_NOMINAL
                elif isinstance(p.get("text"), str):
                    tok += len(p["text"]) * TOKENS_PER_CHAR
        for u in (msg.get("images") or []) if isinstance(msg.get("images"), list) else []:
            if isinstance(u, str):
                tok += IMG_TOKENS_NOMINAL
        return tok + 4.0     # role/分隔符的固定开销

    def boundaries(self, req: dict) -> List[Tuple[str, float]]:
        """返回 [(前缀指纹, 累计 token 占比)]；占比用于把真实 prompt_tokens 切到各边界。"""
        if not isinstance(req, dict):
            return []
        msgs = req.get("messages")
        if not isinstance(msgs, list) or not msgs:
            p = req.get("prompt")
            if isinstance(p, str) and p:
                msgs = [{"role": "prompt", "content": p}]
            else:
                return []
        msgs = msgs[:PREFIX_MAX_BOUNDARIES]
        # tools 定义在 chat template 里排在 messages 之前：它一变，整段前缀作废
        try:
            salt = self._digest(json.dumps(
                {"tools": req.get("tools"), "functions": req.get("functions"),
                 "response_format": req.get("response_format")},
                sort_keys=True, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            salt = "nosalt"
        chain = salt
        spans: List[Tuple[str, float]] = []
        acc = 0.0
        toks: List[float] = []
        for m in msgs:
            chain = self._digest(chain + self._msg_src(m))
            acc += self._msg_tokens(m)
            toks.append(acc)
            spans.append((chain, acc))
        if acc <= 0:
            return []
        return [(h, t / acc) for h, t in spans]

    def hits(self, req: dict) -> Dict[str, Tuple[float, float]]:
        """{模型键: (可复用的 token 数, 距上次计算过的秒数)}；取各模型命中的最长前缀。

        模型键是 "模型|上游"，因为同名模型可能挂在两个上游上（本机 gpt-oss 就同时
        在 11434 与 11436），KV 是 per 实例的，混在一起会把"命中"记到没有缓存的那个。
        """
        spans = self.boundaries(req)
        if not spans:
            return {}
        now = time.time()
        out: Dict[str, Tuple[float, float]] = {}
        with self._lock:
            self._stat["lookups"] += 1
            for h, frac in reversed(spans):
                rec = self._idx.get(h)
                if not rec:
                    continue
                self._idx.move_to_end(h)
                for key, (ts, tok) in rec.items():
                    if key in out:
                        continue                    # 已经记过更长的前缀
                    age = now - ts
                    if age > PREFIX_IDX_TTL:
                        continue
                    out[key] = (max(0.0, tok if tok > 0 else 0.0), age)
                if len(out) >= 8:
                    break
            if out:
                self._stat["hit_reqs"] += 1
                self._stat["hit_tokens"] += max(t for t, _ in out.values())
        return out

    def note(self, req: dict, model: str, host: str, prompt_tokens: int) -> int:
        """登记"这个 (模型, 上游) 已经算过这条前缀"，返回登记的边界数。"""
        spans = self.boundaries(req)
        if not spans or not model:
            return 0
        key = f"{model}|{host}"
        now = time.time()
        total = float(prompt_tokens or 0)
        with self._lock:
            for h, frac in spans:
                rec = self._idx.get(h)
                if rec is None:
                    rec = {}
                    self._idx[h] = rec
                rec[key] = (now, total * frac)
                self._idx.move_to_end(h)
            while len(self._idx) > PREFIX_IDX_MAX:
                self._idx.popitem(last=False)
                self._stat["evicted"] += 1
            self._stat["notes"] += 1
        return len(spans)

    @staticmethod
    def credit(tokens: float, age_s: float) -> float:
        """按年龄衰减后可抵扣的 token 数（KV 可能已被上游淘汰，不能全额记）。"""
        if tokens <= 0:
            return 0.0
        if age_s <= 0:
            return tokens
        return tokens * (0.5 ** (age_s / max(1.0, PREFIX_CREDIT_HALFLIFE)))

    def stats(self) -> dict:
        with self._lock:
            models: Dict[str, int] = {}
            for rec in self._idx.values():
                for key in rec:
                    models[key] = models.get(key, 0) + 1
            top = sorted(models.items(), key=lambda kv: -kv[1])[:8]
            return {"entries": len(self._idx), "max": PREFIX_IDX_MAX,
                    "ttl_s": PREFIX_IDX_TTL, "halflife_s": PREFIX_CREDIT_HALFLIFE,
                    "lookups": self._stat["lookups"],
                    "hit_reqs": self._stat["hit_reqs"],
                    "hit_tokens": round(self._stat["hit_tokens"], 1),
                    "notes": self._stat["notes"],
                    "evicted": self._stat["evicted"],
                    "by_model": dict(top)}


PREFIX_CACHE = PrefixCacheIndex()


def _key_id(api_key: str) -> str:
    """把 API key 归一成"可落盘的标识"：前 12 位 + 6 位 sha256。

    原样写进 usage.jsonl 等于把一把能直接调用的钥匙摊在磁盘上：127 天、15.7 万行
    全是 `sk-ollama-<32 hex>` 明文，日志被分享/打包/上传就跟着泄露。改成本地可逆
    的形式不可能，所以保留前 12 位（够人认、够现有 `startswith(key[:8])` 过滤）
    再加 6 位哈希（区分前缀相同的不同 key）。

    配额计数、账本、/stats 都用这个 id——**必须是同一个函数**，否则恢复历史时
    键对不上，重启后日额度会从 0 开始，限额形同虚设。
    """
    s = (api_key or "").strip()
    if not s:
        return "anon"
    if "…" in s:                       # 已经归一过（幂等）
        return s
    h = hashlib.sha256(s.encode()).hexdigest()[:6]
    return (s[:12] if len(s) > 12 else s[:4]) + "…" + h


class UsageTracker:
    """跟踪每个 Key 的用量，内存统计 + JSONL 持久化"""

    def __init__(self):
        self.daily: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))    # {key: {date: tokens}}
        self.monthly: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))  # {key: {month: tokens}}
        self.req_count: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._load_from_log()

    def _load_from_log(self):
        # 并行读当前账本 + 所有轮转出来的历史分片：`usage.jsonl`、`usage-20261205-1200.jsonl`
        # 都算。只读当前文件会让"轮转即丢历史"，额度统计也会在轮转后突然归零。
        files = sorted(LOG_DIR.glob("usage*.jsonl"))
        if not files:
            return
        loaded = 0
        seen = set()
        for fp in files:
            if fp.resolve() in seen:
                continue
            seen.add(fp.resolve())
            try:
                with open(fp, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                            k = _key_id(r.get("api_key") or "unknown")
                            d = r.get("date", get_today())
                            m = d[:7]
                            t = r.get("total_tokens", 0)
                            self.daily[k][d] += t
                            self.monthly[k][m] += t
                            self.req_count[k][d] += 1
                            loaded += 1
                        except Exception:
                            continue
            except Exception as e:
                log(f"⚠️ 读取历史日志 {fp.name} 失败: {e}")
        if loaded:
            log(f"📊 已从历史日志恢复 {loaded} 条用量记录")

    def _rotate_if_needed(self) -> None:
        try:
            if USAGE_LOG.exists() and USAGE_LOG.stat().st_size >= USAGE_ROTATE_BYTES:
                dst = USAGE_LOG.parent / f"usage-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
                os.replace(USAGE_LOG, dst)
                log(f"📊 用量账本轮转 {dst.name}（{dst.stat().st_size / 1048576:.1f} MB）")
        except OSError as e:
            log(f"⚠️ 用量账本轮转失败: {e}")

    def record(self, api_key: str, model: str, prompt_tokens: int,
               completion_tokens: int, total_tokens: int, elapsed_s: float,
               client_ip: str, stream: bool, extra: Dict[str, Any] | None = None):
        today = get_today()
        month = today[:7]
        # 归一成落盘标识：内存字典、账本、/stats 用同一个 id，恢复历史才对得上
        api_key = _key_id(api_key)

        # 速度因子数据源：record 内部会按「上游 id + 别名」双记，这里只需调一次
        MODEL_LATENCY.record(model, prompt_tokens, elapsed_s)

        with state_lock:
            self.daily[api_key][today] += total_tokens
            self.monthly[api_key][month] += total_tokens
            self.req_count[api_key][today] += 1

        # JSONL 持久化
        rec = {
            "v": 2,                     # schema 版本：v1=只有 token 账；v2=增加路由/延迟/缓存
            "ts": int(time.time()),
            "date": today,
            "time": time.strftime("%H:%M:%S"),
            "api_key": api_key,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "elapsed_s": round(elapsed_s, 2),
            "client_ip": client_ip,
            "stream": stream,
        }
        # 负载画像字段（路由决策 / 延迟分段 / 缓存收益）：老记录没有这些键，
        # 分析脚本按 .get 读，所以新旧混在一个文件里也能算。
        if isinstance(extra, dict):
            rec.update({k: v for k, v in extra.items() if v is not None})
        try:
            self._rotate_if_needed()
            with open(USAGE_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            log(f"⚠️ 写入用量日志失败: {e}")

        log(f"📊 [{client_ip}] Key:{api_key} Model:{model} Tokens:{total_tokens} (P:{prompt_tokens}+C:{completion_tokens}) 用时:{elapsed_s:.1f}s")

    def check_quota(self, api_key: str, key_cfg: dict, est_tokens: int) -> Tuple[bool, str]:
        """检查额度是否超限，返回(是否允许, 原因)"""
        api_key = _key_id(api_key)          # 与 record/restore 同一口径
        today = get_today()
        month = today[:7]
        with state_lock:
            used_d = self.daily[api_key].get(today, 0)
            used_m = self.monthly[api_key].get(month, 0)

        limit_d = key_cfg.get("daily_tokens", 0)
        limit_m = key_cfg.get("monthly_tokens", 0)

        if limit_d > 0 and used_d + est_tokens > limit_d:
            return False, f"日额度超限: 已用 {used_d}/{limit_d} tokens"
        if limit_m > 0 and used_m + est_tokens > limit_m:
            return False, f"月额度超限: 已用 {used_m}/{limit_m} tokens"
        return True, "ok"

    def usage_summary(self, api_key: Optional[str] = None) -> dict:
        today = get_today()
        month = today[:7]
        result = {"today": today, "month": month, "keys": {}}

        keys = [api_key] if api_key else list(tracker.daily.keys())
        with state_lock:
            for k in keys:
                result["keys"][k] = {
                    "daily_tokens": self.daily[k].get(today, 0),
                    "monthly_tokens": self.monthly[k].get(month, 0),
                    "daily_requests": self.req_count[k].get(today, 0),
                }
        return result


tracker = UsageTracker()


# ---------- 限流 ----------
def check_qps(api_key: str, limit: int) -> bool:
    """简单滑动窗口 QPS 限制。返回 True=允许"""
    if limit <= 0:
        return True
    now = time.time()
    with state_lock:
        bucket = [t for t in key_qps_bucket[api_key] if now - t < 1.0]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        key_qps_bucket[api_key] = bucket
        return True


# ---------- 优雅停机（重启不再掐断在飞请求）----------
# 历史行为：daemon_threads=True 且没有 SIGTERM 处理，进程一收到信号就没了，
# 正在生成的流被硬切。客户端看到的是 "network request failed / WebSocket error"，
# 而网关日志里什么都没有 —— 排查时会被引到网络上去。重启必须排队收尾。
_REQ_INFLIGHT = 0
_REQ_INFLIGHT_LOCK = threading.Lock()


def _req_inflight_inc() -> None:
    global _REQ_INFLIGHT
    with _REQ_INFLIGHT_LOCK:
        _REQ_INFLIGHT += 1


def _req_inflight_dec() -> None:
    global _REQ_INFLIGHT
    with _REQ_INFLIGHT_LOCK:
        _REQ_INFLIGHT = max(0, _REQ_INFLIGHT - 1)


def _req_inflight() -> int:
    with _REQ_INFLIGHT_LOCK:
        return _REQ_INFLIGHT


def _drain_on_exit_s() -> float:
    """等多久让在飞请求自然结束。

    默认 10s：覆盖大多数生成时长，同时把"只收到 SIGTERM、没人接手端口"这种
    极端情形的停机窗口压到 10s 以内（kickstart -k 会立刻拉起新实例，端口秒级接管，
    这条预算只是留给在飞请求收尾，不影响可用性）。
    """
    # 必须走 _env_num：这里是**停机路径**，写坏的 env（如 TG_DRAIN_ON_EXIT_S=10s）
    # 若抛异常会让 SIGTERM 处理函数炸掉，进程既不退出也不收尾 —— 比不优雅更难查。
    return _env_num("TG_DRAIN_ON_EXIT_S", 10.0, cast=float, minimum=0.0)


def _install_graceful_stop(server) -> None:
    """SIGTERM/SIGINT → 先关监听（端口立刻可被新实例接管），再等在飞请求收尾。

    关键点：shutdown() 必须从另一个线程调用（主线程正卡在 serve_forever 里），
    否则会自锁。真正的等待放在主线程 serve_forever 返回之后，避免两个线程抢着退出。
    """
    def _stop(signum, _frame):
        name = signal.Signals(signum).name
        def _shutdown():
            try:
                log(f"🛑 收到 {name}：停止接收新连接（端口立即释放），"
                    f"等待在飞请求 {_req_inflight()} 个，上限 {_drain_on_exit_s():.0f}s")
            except Exception:
                pass
            try:
                server.shutdown()
            except Exception:
                pass
            # 立刻放掉监听套接字：否则旧进程还占着 3000，新实例 bind 失败，
            # 就会退化成"端口被占用 → 谁也没在服务"的死循环。
            try:
                server.server_close()
            except Exception:
                pass
        threading.Thread(target=_shutdown, daemon=True, name="graceful-stop").start()

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _stop)
        except (ValueError, OSError):
            pass


def _wait_inflight_drain() -> None:
    """serve_forever 返回后调用：有界等待，超时就明确记账再走。"""
    budget = _drain_on_exit_s()
    if budget <= 0:
        return
    deadline = time.time() + budget
    while time.time() < deadline and _req_inflight() > 0:
        time.sleep(0.1)
    left = _req_inflight()
    try:
        if left:
            log(f"⚠️ 停机时有 {left} 个请求未完成，超出 {budget:.0f}s 等待预算，强制退出"
                f"（极少数客户端会看到连接中断）")
        else:
            log("✅ 在飞请求已清空，正常退出")
    except Exception:
        pass


# ---------- HTTP 请求处理器 ----------
class GatewayHandler(http.server.BaseHTTPRequestHandler):

    # do_POST 会在入口重置这三个；do_GET 走共享代理路径（/v1/models 之类）时
    # 到不了那行，于是 `self._auto_resolved` 自证不存在 → AttributeError 500
    # （2026-12-06 实测 3 次，客户端只看到 500，日志才有一行 traceback）。
    # 给类默认值，让任何入口都安全；实例赋值仍然覆盖它。
    _auto_resolved = None
    _auto_tier_label = ""
    _auto_dec = None

    def log_message(self, format, *args):
        return  # 禁用默认 HTTP 日志

    # ---- 工具方法 ----
    def _real_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def handle_one_request(self):
        """全局兜底：捕获所有未处理异常，防止单个请求异常导致线程崩溃。

        同时充当在飞计数的唯一挂接点：一次调用 = 一次完整的请求-响应，停机时
        靠它判断"还能不能安全退出"。
        """
        _req_inflight_inc()
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # 客户端断开，静默处理
        except Exception as e:
            log(f"❌ handle_one_request 未捕获异常: {type(e).__name__}: {e}")
            try:
                self._send_error(500, "internal_error", "服务器内部错误")
            except Exception:
                pass
        finally:
            _req_inflight_dec()

    def _send_json(self, data, status: int = 200, extra_headers: Optional[dict] = None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # 客户端已断开，静默处理

    def _send_error(self, status: int, code: str, message: str):
        self._resp_status = status      # 供泳道归还时判断这条是不是上游故障
        self._send_json({
            "error": {
                "message": message,
                "type": code,
                "code": code,
            }
        }, status=status)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization,Content-Type,Accept,X-Admin-Token")
        self.send_header("Access-Control-Expose-Headers",
                         "X-Token-Usage,X-Quota-Remaining,X-RateLimit-Limit,"
                         "X-TG-Priority,X-Gateway-Lane,X-Gateway-Model")

    # ---- 鉴权提取 ----
    def _extract_api_key(self) -> Optional[str]:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        # 兼容 query 参数 ?api_key=xxx
        if "api_key=" in self.path:
            try:
                q = self.path.split("?", 1)[1]
                for p in q.split("&"):
                    if p.startswith("api_key="):
                        from urllib.parse import unquote
                        return unquote(p[8:])
            except Exception:
                pass
        return None

    def _check_model_allowed(self, model: str, cfg: dict) -> bool:
        allow = cfg["global"].get("allow_models", ["*"])
        deny = cfg["global"].get("deny_models", [])
        if model in deny:
            return False
        if "*" in allow or model in allow:
            return True
        return False

    # 多上游模型列表缓存（30 秒）
    _ollama_models_cache = {"ts": 0.0, "models": set()}
    _rapid_mlx_models_cache = {"ts": 0.0, "models": {}}  # {model_id: host}
    # ollama 模型元数据（parameter_size / quantization_level），供 auto 质量排序使用
    _ollama_meta_cache = {"ts": 0.0, "meta": {}}
    _models_cache_lock = threading.Lock()

    # 已失效模型熔断表 {model: 到期时间戳}。
    # 背景：`/api/tags` 只报告"manifest 在不在",不保证权重可加载。当模型被删除、
    # 权重损坏、或拉取中途中断时，它仍可能留在列表里，直到上游自己判定失败。
    # 此时 auto 会反复选中它，把上游的 404 原样打回客户端——用户侧表现为
    # "明明有别的模型可用，却每次都报错"。命中一次不可用就熔断一段时间，
    # 让候选池自动跳过它，而不是靠人工删配置。
    _bad_models: dict = {}
    _bad_models_lock = threading.Lock()
    # 连续失败计数 {model: n}：熔断时长按指数退避递增（120s → 240s → 480s …），
    # 上限 TG_BAD_MODEL_TTL_MAX。这样"真坏掉"的模型不会每 2 分钟就骗走一次上游往返，
    # 而偶然抖动一次的模型仍能很快回到候选池（第 1 次只有 120s）。
    _fail_counts: dict = {}
    _fail_counts_lock = threading.Lock()
    # 上一次"上游确实答复过"的模型清单，用于识别新增/消失（见 _sync_model_registry）
    _known_models: set = set()
    # 单飞标记：同一时刻只让一个线程去探测上游模型列表，其余请求直接用现有缓存。
    # 否则缓存一过期，N 个并发请求会各自等满 timeout（每主机 3s）——表现为整体卡顿。
    _ollama_refreshing = False
    _rapid_refreshing = False
    # 上游**原始**条目，供 /v1/models 与 /api/tags 原样透出（保留 details / size 等字段，
    # 避免客户端因字段缺失而认不出模型）。与上面的 set/dict 缓存同源同寿命。
    _ollama_raw_models: list = []
    _rapid_raw_models: list = []   # [{"id": 原始 id, "host": host}]
    # 列举接口的后台刷新单飞标记（与巡检线程的标记分开，互不干扰）
    _list_refreshing = False

    @classmethod
    def _mark_model_bad(cls, model: str, reason: str = "") -> None:
        """把模型记为不可用并按**连续失败次数**指数退避熔断。

        404（模型加载失败 / 权重缺失）与拥堵走同一套"从候选池里摘掉"的逻辑，
        区别只在恢复条件：拥堵看实时的在飞计数，这里看退避计时器 + 清单巡检。
        """
        if not model:
            return
        base = _env_num("TG_BAD_MODEL_TTL", 120, minimum=0)
        if base <= 0:
            return
        cap = _env_num("TG_BAD_MODEL_TTL_MAX", 3600, minimum=0)
        with cls._fail_counts_lock:
            n = cls._fail_counts.get(model, 0) + 1
            cls._fail_counts[model] = n
        ttl = base * (2 ** (n - 1))
        if cap > 0:
            ttl = min(ttl, cap)
        with cls._bad_models_lock:
            cls._bad_models[model] = time.time() + ttl
        log(f"🚫 模型熔断 {ttl:.0f}s（连续第 {n} 次失败）：{model}"
            + (f"（{reason}）" if reason else ""))

    @classmethod
    def _is_model_bad(cls, model: str) -> bool:
        if not model:
            return False
        with cls._bad_models_lock:
            exp = cls._bad_models.get(model)
            if exp is None:
                return False
            if exp <= time.time():
                cls._bad_models.pop(model, None)
                return False
            return True

    @classmethod
    def _mark_model_good(cls, model: str) -> None:
        if not model:
            return
        with cls._fail_counts_lock:
            n = cls._fail_counts.pop(model, 0)
        with cls._bad_models_lock:
            if cls._bad_models.pop(model, None) is not None:
                log(f"✅ 模型恢复：{model}" + (f"（此前连续失败 {n} 次）" if n else ""))

    # ---- 工具能力缓存 {model: (supports: bool, 到期时间戳)} ----
    # 背景（2026-11-08）：Ollama 的视觉/嵌入模型（如 qwen2.5vl:3b）对话完全正常，
    # 但**不接受 tools**，上游会回
    #   400 {"message":"registry.ollama.ai/library/qwen2.5vl:3b does not support tools"}
    # auto 的分档只看请求体量（工具清单不计入 chars），一条带 tools 的短请求会被判成
    # 「短问答」轻量档，于是正好选中这类小 VLM —— 表现就是"开了工具调用，每个请求都 400"。
    # 这里把能力探测结果缓存起来，候选池在带 tools 时按需过滤；同时把上游 400 当作
    # 能力信息（而不是模型损坏）记下来，**不能进熔断表**——它对普通对话仍然可用。
    _tool_caps: dict = {}
    _tool_caps_lock = threading.Lock()

    @classmethod
    def _tool_cap_get(cls, model: str) -> Optional[bool]:
        with cls._tool_caps_lock:
            entry = cls._tool_caps.get(model)
            if entry is None:
                return None
            supports, exp = entry
            if exp <= time.time():
                cls._tool_caps.pop(model, None)
                return None
            return supports

    @classmethod
    def _tool_cap_set(cls, model: str, supports: bool, ttl: Optional[float] = None) -> None:
        if not model:
            return
        if ttl is None:
            ttl = _env_num("TG_TOOL_CAP_TTL", 600, minimum=0)
        if ttl <= 0:
            return
        with cls._tool_caps_lock:
            cls._tool_caps[model] = (bool(supports), time.time() + ttl)

    @classmethod
    def _mark_model_no_tools(cls, model: str) -> None:
        """上游明确回「不支持 tools」：这是能力边界，不是模型坏了，别写进熔断表。"""
        if not model:
            return
        cls._tool_cap_set(model, False)
        log(f"🧰 记下能力边界：{model} 不支持工具调用（后续带 tools 的请求会跳过它）")

    @classmethod
    def _fetch_ollama_models(cls) -> Optional[set]:
        """拉取 ollama 模型名集合；顺带缓存 details（参数量/量化）供 auto 质量排序使用。

        返回值语义（**关键**，曾因混用而出过问题）：
          · `set`（可以是空集）—— 上游确实答复了，这就是它当前的清单。
            空集是合法状态（模型被全部删除），调用方应当用它覆盖缓存。
          · `None` —— 网络/解析失败，**未知**。调用方必须保留上一次缓存，
            否则一次 3 秒抖动就会把候选池清空，所有 auto 请求变 503。

        旧实现两种情况都返回 `set()`，调用方用 `if models or not 旧缓存` 兜底，
        结果"上游答复空清单"被当成失败丢弃 → 已删除的模型长期留在列表里。
        """
        try:
            r = urllib.request.urlopen(f"{OLLAMA_HOST}/api/tags", timeout=3)
            if r.status != 200:
                return None
            data = json.loads(r.read())
            models = set()
            meta = {}
            raw = []
            for m in data.get("models", []) or []:
                name = m.get("name")
                if not name:
                    continue
                models.add(name)
                raw.append(m)
                det = m.get("details") or {}
                meta[name] = {
                    "param": det.get("parameter_size") or "",
                    "quant": det.get("quantization_level") or "",
                    "family": det.get("family") or "",
                    "size_gb": round((m.get("size") or 0) / 1e9, 2),
                }
            # 成功答复即覆盖元数据（空清单也要覆盖，否则被删模型的参数量会一直留着）
            cls._ollama_meta_cache["meta"] = meta
            cls._ollama_meta_cache["ts"] = time.time()
            cls._ollama_raw_models = raw
            return models
        except Exception:
            return None

    @classmethod
    def _fetch_rapid_mlx_models(cls) -> Optional[dict]:
        """返回 {model: host}；全部主机都探测失败时返回 None（未知），否则返回字典。"""
        result = {}
        raw = []
        answered = 0
        for host in RAPID_MLX_HOSTS:
            try:
                _headers = {}
                if host in RAPID_MLX_VLM_HOSTS:
                    _headers["Authorization"] = f"Bearer {MLX_VLM_API_KEY}"
                _req = urllib.request.Request(f"{host}/v1/models", headers=_headers)
                r = urllib.request.urlopen(_req, timeout=3)
                if r.status == 200:
                    answered += 1
                    data = json.loads(r.read())
                    for m in data.get("data", []):
                        mid = m["id"]
                        if "/" not in mid or "/" not in result:
                            result[mid] = host
                        raw.append({"id": mid, "host": host})
            except Exception:
                continue
        if answered:
            cls._rapid_raw_models = raw
            return result
        return None

    @classmethod
    def _wait_inflight_refresh(cls) -> None:
        """force 路径专用：若有刷新正在飞，等它落地（有界），别让"强刷"拿到旧值。

        为什么需要：单飞标记会让后来者直接跳过探测。对后台刷新这是对的（本来就
        不想排队），但对 `?refresh=1` 是错的 —— 用户明确要最新，却可能正好撞上
        巡检线程在飞，于是拿回一份旧清单，表现为"刚删掉的模型还在"。
        """
        wait = _env_num("TG_LIST_REFRESH_WAIT", 5, minimum=0)
        if wait <= 0:
            return
        deadline = time.time() + wait
        while time.time() < deadline:
            with cls._models_cache_lock:
                busy = cls._ollama_refreshing or cls._rapid_refreshing
            if not busy:
                return
            time.sleep(0.02)

    @classmethod
    def _refresh_model_caches(cls, force: bool = False) -> Tuple[set, dict]:
        """刷新并返回 (ollama 模型集合, {rapid-mlx 模型: host})。

        30 秒缓存（`force=True` 立即探测，供巡检线程用）。

        「探测」与「写回」严格分离：探测是同步网络调用（每主机 timeout=3s），
        必须在锁**外**做，否则缓存过期瞬间的并发请求会排成一队等同一个探测。
        锁内只做三件事：判定要不要刷、置单飞标记、写回结果。

        写回规则：拿到 `None`（未知）时保留旧值；拿到集合（含空集）时无条件覆盖，
        并在清单变化后清理熔断表 / 能力缓存里已经不存在的模型。
        """
        now = time.time()
        if force:
            # 先等掉在飞的刷新：否则单飞标记会让本次"强刷"直接跳过探测、返回旧值
            cls._wait_inflight_refresh()
            now = time.time()
        ttl = 0 if force else 30
        with cls._models_cache_lock:
            need_ollama = now - cls._ollama_models_cache["ts"] > ttl
            need_rapid = now - cls._rapid_mlx_models_cache["ts"] > ttl
            if need_ollama and cls._ollama_refreshing:
                need_ollama = False
            if need_rapid and cls._rapid_refreshing:
                need_rapid = False
            if need_ollama:
                cls._ollama_refreshing = True
            if need_rapid:
                cls._rapid_refreshing = True

        changed = False
        if need_ollama:
            try:
                models = cls._fetch_ollama_models()
                if models is not None:
                    with cls._models_cache_lock:
                        old = set(cls._ollama_models_cache["models"])
                        cls._ollama_models_cache["models"] = models
                        cls._ollama_models_cache["ts"] = time.time()
                    changed = changed or (old != models)
            finally:
                with cls._models_cache_lock:
                    cls._ollama_refreshing = False

        if need_rapid:
            try:
                models = cls._fetch_rapid_mlx_models()
                if models is not None:
                    with cls._models_cache_lock:
                        old = dict(cls._rapid_mlx_models_cache["models"])
                        cls._rapid_mlx_models_cache["models"] = models
                        cls._rapid_mlx_models_cache["ts"] = time.time()
                    changed = changed or (old != models)
            finally:
                with cls._models_cache_lock:
                    cls._rapid_refreshing = False

        with cls._models_cache_lock:
            ollama_now = set(cls._ollama_models_cache["models"])
            rapid_now = dict(cls._rapid_mlx_models_cache["models"])
        if changed:
            cls._sync_model_registry(ollama_now, rapid_now)
        return ollama_now, rapid_now

    @classmethod
    def _ensure_list_fresh(cls, force: bool = False) -> None:
        """列举接口（/v1/models、/api/tags）用：**不阻塞**地保证清单大致新鲜。

        三种情形：
          · `force=True` 或 `TG_MODEL_LIST_TTL=0` → 同步刷新（调用方明确要最新，且
            这是唯一会等网络的情形）；
          · 缓存年龄 ≤ TTL → 直接返回，本次用缓存；
          · 缓存已过期 → 起一个**单飞**后台线程去刷，本次仍返回旧缓存。
            这样客户端轮询列表不会被上游超时拖住，也不会因某台上游抖动而少几个模型。

        与巡检线程（`_model_refresh_loop`）的分工：巡检只负责闲时保活与对账；
        这里负责"有人在看列表"时尽快让删除/新增可见。两者都走同一把
        `_refresh_model_caches`，锁与单飞标记一致，不会重复探测。
        """
        if force or MODEL_LIST_TTL_S <= 0:
            cls._refresh_model_caches(force=True)
            return
        with cls._models_cache_lock:
            cold = not cls._known_models
            age = time.time() - max(cls._ollama_models_cache["ts"],
                                   cls._rapid_mlx_models_cache["ts"])
            busy = cls._list_refreshing
        if cold:
            # 冷启动没有旧数据可给，宁可等一次也别返回空列表（客户端会把空列表当真）
            cls._refresh_model_caches(force=True)
            return
        if age <= MODEL_LIST_TTL_S or busy:
            return
        with cls._models_cache_lock:
            if cls._list_refreshing:
                return
            cls._list_refreshing = True

        def _bg() -> None:
            try:
                cls._refresh_model_caches(force=True)
            except Exception as e:
                log(f"⚠️  后台刷新模型清单失败：{type(e).__name__}: {e}")
            finally:
                with cls._models_cache_lock:
                    cls._list_refreshing = False

        threading.Thread(target=_bg, daemon=True, name="model-list-refresh").start()

    @classmethod
    def _sync_model_registry(cls, ollama: set, rapid: dict) -> None:
        """按最新模型清单清理失效记录，并处理"重新出现"的模型。

        为什么需要：熔断表与能力缓存都以模型名为键，模型被删掉后这些条目不会自己消失。
        留着它们有两个后果：① 名字复用（删了又 pull 同名/同 tag）时，新模型一上来就带着
        旧的熔断/「不支持 tools」判定；② 长期累积、无从回收。清单变化时按名字做一次
        对账，最省事也最不容易错。
        """
        live = set(ollama) | set(rapid.keys())
        prev = set(cls._known_models)
        added = live - prev
        removed = prev - live
        cls._known_models = set(live)
        if not prev:
            # 首次观测（进程刚起）：把当前清单记下来，别把它当成"变化"刷一条误导日志
            log(f"📋 已同步上游模型清单：{len(live)} 个"
                + (f"（{', '.join(sorted(live)[:6])}{' …' if len(live) > 6 else ''}）" if live else ""))
            return
        if not (added or removed):
            return

        # 1) 已经不存在的模型：连同熔断 / 失败计数 / 能力缓存一起清掉
        gone_bad = 0
        with cls._bad_models_lock:
            for m in list(cls._bad_models):
                if m not in live:
                    cls._bad_models.pop(m, None)
                    gone_bad += 1
        with cls._fail_counts_lock:
            for m in list(cls._fail_counts):
                if m not in live:
                    cls._fail_counts.pop(m, None)
        with cls._tool_caps_lock:
            for m in list(cls._tool_caps):
                if m not in live:
                    cls._tool_caps.pop(m, None)

        # 2) 重新出现的模型：很可能是重新 pull 过，清掉旧的熔断与能力判定
        revived = []
        with cls._bad_models_lock:
            for m in added:
                if cls._bad_models.pop(m, None) is not None:
                    revived.append(m)
        with cls._fail_counts_lock:
            for m in added:
                cls._fail_counts.pop(m, None)
        with cls._tool_caps_lock:
            for m in added:
                cls._tool_caps.pop(m, None)

        def _brief(xs):
            xs = sorted(xs)
            head = ", ".join(xs[:4])
            return head + (f" 等 {len(xs)} 个" if len(xs) > 4 else "")

        parts = []
        if added:
            parts.append(f"+{_brief(added)}")
        if removed:
            parts.append(f"-{_brief(removed)}")
        log(f"📋 模型清单变化：{' '.join(parts)}"
            + (f"；清理 {gone_bad} 条失效熔断" if gone_bad else "")
            + (f"；解除 {len(revived)} 个重新出现的模型的熔断" if revived else ""))

    def _ollama_model_exists(self, model: str) -> bool:
        """检查模型是否在任一上游存在。"""
        if not model:
            return True
        # 熔断中的模型视为不存在：让客户端立刻拿到 404 + 可用列表，
        # 而不是把请求发出去、等上游自己拒绝。
        if self._is_model_bad(model):
            return False
        ollama_models, rapid_models = self._refresh_model_caches()
        all_models = ollama_models | set(rapid_models.keys())
        # TG_LANES 直连的上游（llama-server 挂的 GGUF、第二个 Ollama 实例）不在上面
        # 两处枚举里，但它们确实是存在的上游。不并进来会出现"auto 刚选中 → 立刻被
        # 自己的存在性检查 404 拦掉"的自相矛盾。
        all_models |= {m for m, _ in LANE_POOL.model_hosts()}
        if all_models:
            return model in all_models
        return True

    # ---------- auto 虚拟模型：自动分配 ----------
    # 轮询游标（类级，跨请求共享）；用 itertools.count() 取模保证线程安全递增
    _auto_cursor = itertools.count()

    @staticmethod
    def _auto_is_embed(model: str) -> bool:
        """是否为非对话模型（嵌入/重排），这类模型不能用于 chat。"""
        m = model.lower()
        return any(h in m for h in AUTO_EMBED_HINTS)

    @staticmethod
    def _auto_is_vlm(model: str, host: str) -> bool:
        """是否具备多模态能力：实测规格优先，再回退上游标记 / 模型名特征。

        实测来源 capability.json（bench_capability.py）：gmlx 挂载 mmproj、
        Ollama /api/show capabilities、llama-server 启动参数 --mmproj。
        本机 flash 的名字里没有 vl/vision，但挂着 mmproj-F16.gguf —— 只靠名字猜
        会把带图请求判给文本模型，所以规格里已实测的能力必须优先。
        spec 标 unknown 时才用旧启发式，避免把没测过的模型误排除。
        """
        spec = load_model_spec().get(model) or {}
        vision = (spec.get("capabilities") or {}).get("vision")
        if vision is True:
            return True
        if vision is False:
            return False
        if host in RAPID_MLX_VLM_HOSTS:
            return True
        m = model.lower()
        return any(h in m for h in AUTO_VLM_HINTS)

    @staticmethod
    def _auto_req_has_tools(req: dict) -> bool:
        """请求是否携带工具定义（OpenAI 的 tools / 旧版 functions）。"""
        if not isinstance(req, dict):
            return False
        return bool(req.get("tools") or req.get("functions"))

    @staticmethod
    def _auto_req_task(req: dict) -> str:
        """按请求内容判任务族：agent_ocr / agent_text > code > contest。

        网页操控拆成两个质量口径：
          agent_ocr  视觉接地：请求带图片，模型必须从像素读信息（验证码/按钮/数值）；
          agent_text 文本接地：HTML/DOM/文字/工具输出已被文本化，模型不接触像素。
        质量分来自 model-spec.json 的 quality.by_task 四族实测。判错族只会让质量
        因子取错列，不会改变候选池或造成上游错误；工具名优先级高于正文关键词。
        """
        if not isinstance(req, dict):
            return "contest"
        chunks = []
        has_image = False
        for msg in req.get("messages", []) or []:
            if not isinstance(msg, dict):
                continue
            c = msg.get("content")
            if isinstance(c, str):
                chunks.append(c)
            elif isinstance(c, list):
                for p in c:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") in ("image_url", "image"):
                        has_image = True
                    if isinstance(p.get("text"), str):
                        chunks.append(p["text"])
        if isinstance(req.get("prompt"), str):
            chunks.append(req["prompt"])
        text = " ".join(chunks).lower()
        names = []
        for t in req.get("tools", []) or []:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") or {}
            names.append(str(fn.get("name") or t.get("name") or ""))
        tool_text = " ".join(names).lower()

        agent_tools = ("browser", "click", "playwright", "computer", "screenshot",
                       "navigate", "scroll", "fill_form", "captcha")
        agent_text = ("captcha", "验证码", "人机验证", "网页", "浏览器", "页面", "点击",
                      "滑块", "表单", "截图", "玩游戏", "游戏", "dom", "selector",
                      "waitforselector", "playwright", "puppeteer", "selenium",
                      "click", "button", "browser", "webpage", "scroll", "screenshot")
        code_tools = ("code", "shell", "exec", "bash", "python", "file", "git")
        code_text = ("```", "python", "javascript", "typescript", "git ", "sql ",
                     "debug", "bug", "compile", "refactor", "代码", "函数", "调试",
                     "编译", "报错", "重构", "脚本", "正则", "异常", "源代码")
        agent_task = "agent_ocr" if has_image else "agent_text"
        if any(h in tool_text for h in agent_tools):
            return agent_task
        if any(h in text for h in agent_text):
            return agent_task
        if any(h in tool_text for h in code_tools):
            return "code"
        if any(h in text for h in code_text):
            return "code"
        return "contest"

    def _probe_ollama_tool_cap(self, model: str) -> Optional[bool]:
        """向 Ollama `/api/show` 询问模型能力，返回 True/False/None（未知）。

        只用于"带 tools 的 auto 请求"，按模型懒探测并缓存 `TG_TOOL_CAP_TTL` 秒。
        老版本 Ollama 不返回 `capabilities` 字段，此时一律返回 None —— **未知即放行**，
        绝不能因为探测不到就把模型从候选池里踢掉（那会把可用模型越筛越少）。
        """
        try:
            payload = json.dumps({"name": model}).encode("utf-8")
            req = urllib.request.Request(
                f"{OLLAMA_HOST}/api/show", data=payload, method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=2) as r:
                if r.status != 200:
                    return None
                data = json.loads(r.read() or b"{}")
        except Exception:
            return None
        caps = data.get("capabilities")
        if not isinstance(caps, list) or not caps:
            return None
        return "tools" in [str(c).lower() for c in caps]

    def _auto_supports_tools(self, model: str, host: str) -> Optional[bool]:
        """模型是否支持工具调用；None 表示未知（按支持处理）。

        只有 Ollama 有可查的能力接口；Rapid-MLX / vLLM 这类上游没有，返回 None
        由上游 400 反向学习（见 `_mark_model_no_tools`）。
        """
        cap = self._tool_cap_get(model)
        if cap is not None:
            return cap
        if host == OLLAMA_HOST:
            cap = self._probe_ollama_tool_cap(model)
            if cap is not None:
                self._tool_cap_set(model, cap)
            return cap
        return None

    @staticmethod
    def _auto_req_has_image(req: dict) -> bool:
        """请求是否携带图片（与 _proxy 中的判定口径保持一致）。"""
        if not isinstance(req, dict):
            return False
        for msg in req.get("messages", []) or []:
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") in ("image_url", "image", "input_image")
                for p in content
            ):
                return True
        return bool(req.get("images") or req.get("image"))

    # ---- 请求分档：轻量 / 常规 / 深度 ----
    @staticmethod
    def _auto_req_text_len(req: dict) -> int:
        """请求文本总字符数（含 system/user/assistant 与多段 content 的 text 部分）。"""
        if not isinstance(req, dict):
            return 0
        total = 0
        for msg in req.get("messages", []) or []:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        total += len(p["text"])
        if isinstance(req.get("prompt"), str):
            total += len(req["prompt"])
        return total

    @staticmethod
    def _auto_req_prompt_chars(req: dict) -> int:
        """估算真实 prompt 规模：正文 + 工具清单等结构化字段的序列化长度。

        与 `_auto_req_text_len` 的区别是用途不同：后者回答"用户输入有多长"（分档阈值用），
        这个回答"上游会看到多少 token"（速度分桶用）。

        工具清单在真实 prompt 里占的 token 不可忽略：实测 12 个工具、5,066 字符 JSON
        ≈ 1,967 prompt token（0.39 tok/char）。漏掉它会让带工具的长会话被估进偏小的桶，
        取到偏小的耗时样本，speed 因子随之失真。
        """
        total = GatewayHandler._auto_req_text_len(req)
        if not isinstance(req, dict):
            return total
        for key in ("tools", "functions", "response_format"):
            val = req.get(key)
            if not val:
                continue
            try:
                total += len(json.dumps(val, ensure_ascii=False))
            except (TypeError, ValueError):
                # 极端情况下（含不可序列化对象）给保守估计，避免整个估算失效
                total += 2048
        return total

    @staticmethod
    def _auto_req_image_urls(req: dict) -> List[str]:
        """收集请求里所有图片地址（data URI 或 http URL）。"""
        if not isinstance(req, dict):
            return []
        urls: List[str] = []
        for msg in req.get("messages", []) or []:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") not in ("image_url", "image", "input_image"):
                        continue
                    iu = p.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else iu
                    if isinstance(url, str) and url:
                        urls.append(url)
            if isinstance(msg.get("images"), list):
                urls.extend(u for u in msg["images"] if isinstance(u, str))
        for key in ("images", "image"):
            val = req.get(key)
            if isinstance(val, str):
                urls.append(val)
            elif isinstance(val, list):
                urls.extend(u for u in val if isinstance(u, str))
        return urls

    @staticmethod
    def _auto_req_image_tokens(req: dict) -> int:
        """图片占用的 prompt token 估算。

        图片在真实 prompt 里按面积计费（实测约 980 tok / 百万像素），与正文无关。
        漏算它会让带图请求的 p_hat 偏小、取到偏小的速度桶（那里全是纯文本样本，
        明显更快），speed 因子因此系统性偏高。拿不到宽高（远程 URL）时按名义值计。
        """
        total = 0
        for url in GatewayHandler._auto_req_image_urls(req):
            mp = _data_uri_megapixels(url)
            total += IMG_TOKENS_NOMINAL if mp is None else int(mp * IMG_TOKENS_PER_MPIX)
        return total

    @staticmethod
    def _auto_prefill_ms(model: str) -> Optional[float]:
        """该模型每 token 的 prefill 毫秒数（来自 speed.json 相邻桶差分，由 run_spec 写入）。

        用"相邻桶差分"而不是 elapsed/prompt_tokens：后者把固定的首 token 开销与 decode
        摊进了分母，gptoss 那样走原生 eval 计数的上游会算出 2400 tok/s 这种假值。
        """
        spec = load_model_spec().get(model) or {}
        sp = spec.get("speed") or {}
        v = sp.get("prefill_ms_per_token")
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = None
        if v and v > 0:
            return v
        return PREFIX_DEFAULT_MS

    def _auto_spec_seconds(self, model: str, prompt_tokens: int) -> Optional[float]:
        """没有运行时耗时样本时，用实测规格估一个冷启动耗时（秒）。

        只在该桶样本不足、`LatencyStats.estimate` 返回 None 时才用：此时原先取的是
        spec 的 speed 相对分（0~1），和别的候选的绝对秒数不可比。改成秒之后，
        "命中缓存"才有统一的扣减口径。
        """
        spec = load_model_spec().get(model) or {}
        sp = spec.get("speed") or {}
        dec = sp.get("decode_5k_tps") or sp.get("decode_tps")
        try:
            dec = float(dec)
        except (TypeError, ValueError):
            return None
        if dec <= 0:
            return None
        ms = self._auto_prefill_ms(model) or PREFIX_DEFAULT_MS
        return max(0.0, prompt_tokens) * ms / 1000.0 + NOMINAL_OUT_TOKENS / dec

    def _auto_cache_saved(self, model: str, t_full: float, credit_tokens: float) -> float:
        """命中前缀能省下的秒数，上限是 t_full 的 PREFIX_MAX_CREDIT。"""
        if t_full is None or credit_tokens <= 0:
            return 0.0
        ms = self._auto_prefill_ms(model) or PREFIX_DEFAULT_MS
        return min(credit_tokens * ms / 1000.0, max(0.0, t_full) * PREFIX_MAX_CREDIT)

    @staticmethod
    def _auto_cache_score(saved_s: float) -> float:
        """把"这次能省多少秒"压成 0~1 的因子：saved/(saved+τ)。

        用绝对秒数而不是"占自身比例"：省 2 秒和 省 14 秒对用户的差别是量级上的，
        而一个本来就要 60 秒的慢模型"省 50%"仍然比快模型慢。τ=3s：省 3 秒得 0.5，
        省 14 秒得 0.82，没命中得 0。
        """
        if saved_s is None or saved_s <= 0:
            return 0.0
        return saved_s / (saved_s + PREFIX_SAVED_TAU)

    def _auto_lat_score(self, model: str, prompt_tokens: int, credit_tokens: float) -> Optional[float]:
        """请求感知的 TTFT 分：ttft_ms + 未命中部分的 prefill，再软映射到 0~1。

        静态的 latency.score 只反映"短请求首字延迟"，对 15k 上下文差 7 秒这件事完全
        无感。急需（实时游戏/人机验证）场景下这条误差足以让路由选错模型。
        """
        spec = load_model_spec().get(model) or {}
        ttft = (spec.get("latency") or {}).get("ttft_ms")
        try:
            ttft = float(ttft)
        except (TypeError, ValueError):
            return None
        if ttft <= 0:
            ttft = 1.0
        ms = self._auto_prefill_ms(model) or PREFIX_DEFAULT_MS
        p_eff = max(0.0, float(prompt_tokens) - max(0.0, credit_tokens))
        ttft_s = ttft / 1000.0 + p_eff * ms / 1000.0
        return LAT_TAU / (LAT_TAU + ttft_s)

    def _auto_policy(self, cfg: dict) -> dict:
        """读取分档/权重策略：env 默认值 + config.json global 覆盖（可运行时调整）。"""
        g = cfg.get("global") or {}

        tier_on = g.get("auto_tier", AUTO_TIER_ENABLED)
        if isinstance(tier_on, str):
            tier_on = tier_on.strip().lower() not in ("0", "false", "no", "off")
        else:
            tier_on = bool(tier_on)

        ideals = _parse_float_list(g.get("auto_tier_ideals"), AUTO_TIER_IDEALS)
        while len(ideals) < 3:  # 补足三档，避免下标越界
            ideals.append(AUTO_TIER_IDEALS[len(ideals) % len(AUTO_TIER_IDEALS)])

        def _int_opt(key: str, default: int) -> int:
            try:
                v = int(g.get(key) or default)
            except (TypeError, ValueError):
                return default
            return v if v > 0 else default

        # 每个模型可用的上下文长度（tokens）。未声明的模型不做限制（交给上游如实报错），
        # 因为"猜"一个偏小的值会让本来能跑的长上下文请求被无谓排除。
        ctx_map = {}
        for _k, _v in (g.get("model_ctx") or {}).items():
            try:
                _n = int(_v)
            except (TypeError, ValueError):
                continue
            if _n > 0:
                ctx_map[str(_k)] = _n

        return {
            "tier": tier_on,
            "ideals": ideals[:3],
            "weights": _parse_weight_map(g.get("auto_weights"), AUTO_WEIGHTS),
            # 急需档：请求标记 urgent 时替换 weights（latency 主导）
            "urgent_weights": _parse_weight_map(g.get("auto_weights_urgent"),
                                                AUTO_WEIGHTS_URGENT),
            "light_chars": _int_opt("auto_tier_light_chars", AUTO_TIER_LIGHT_CHARS),
            "deep_chars": _int_opt("auto_tier_deep_chars", AUTO_TIER_DEEP_CHARS),
            "ctx": ctx_map,
            # 可关闭实测规格回退到参数量代理（排障用）
            "use_spec": (str(g.get("auto_use_spec", True)).strip().lower()
                         not in ("0", "false", "no", "off")),
        }

    def _auto_req_tier(self, path: str, req: dict, policy: dict) -> Tuple[int, str]:
        """给请求分档，返回 (0=轻量 | 1=常规 | 2=深度, 判定依据)。

        深度信号（任一命中即深度）：带图、工具调用、长输入、要求长输出、多轮长会话。
        轻量信号（全部满足）：短输入 + 短输出 + 轮次少。
        两者都不满足归为常规档。
        """
        if not policy.get("tier", True):
            return 1, "分档已关闭"
        if path.endswith("/embeddings"):
            return 1, "嵌入请求，不参与分档"
        if not isinstance(req, dict):
            return 1, "无请求体"

        n_msgs = len(req.get("messages", []) or [])
        chars = self._auto_req_text_len(req)
        try:
            max_tokens = int(req.get("max_tokens") or req.get("max_completion_tokens") or 0)
        except (TypeError, ValueError):
            max_tokens = 0

        if self._auto_req_has_image(req):
            return 2, "带图请求"
        if req.get("tools") or req.get("functions"):
            return 2, "工具调用"
        if chars >= policy["deep_chars"]:
            return 2, f"长输入 {chars} 字符"
        if max_tokens >= 2048:
            return 2, f"长输出 max_tokens={max_tokens}"
        if n_msgs >= 8:
            return 2, f"多轮会话 {n_msgs} 条消息"
        if chars <= policy["light_chars"] and n_msgs <= 3 and (max_tokens == 0 or max_tokens <= 1024):
            return 0, f"短问答 {chars} 字符"
        return 1, f"{chars} 字符 / {n_msgs} 条消息"

    # ---- 质量排序：给候选算一个"精度分"，越大越优质 ----
    @staticmethod
    def _parse_size_to_b(s: str) -> Optional[float]:
        """把 '8.0B' / '137M' / '1.2T' 解析成以 B 为单位的浮点数。"""
        if not s:
            return None
        m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMBT])?$", str(s).strip().upper())
        if not m:
            return None
        unit = m.group(2) or "B"
        return float(m.group(1)) * {"K": 1e-6, "M": 1e-3, "B": 1.0, "T": 1e3}[unit]

    @staticmethod
    def _param_b_from_name(model: str) -> Optional[float]:
        """从模型名解析参数量（B），取最大的一处。

        取最大值可把 'Qwen3.5-122B-A10B' 定位到总参 122B，而 'A10B'（激活参数）
        因前面紧邻字母被负向前瞻排除，不会误判成 10B。
        """
        best = None
        for m in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z])", model):
            try:
                v = float(m.group(1))
            except ValueError:
                continue
            if best is None or v > best:
                best = v
        return best

    def _auto_param_b(self, model: str, host: str) -> Optional[float]:
        """模型参数量（B）：显式覆写 > 上游元数据 > 从名字推断。"""
        override = MODEL_PARAM_OVERRIDES.get(model)
        if override is not None:
            return override
        if host == OLLAMA_HOST:
            info = (self._ollama_meta_cache.get("meta") or {}).get(model)
            if info:
                v = self._parse_size_to_b(info.get("param", ""))
                if v is not None:
                    return v
        return self._param_b_from_name(model)

    def _auto_quant_rank(self, model: str, host: str) -> int:
        """量化精度档位（越大越精确），参数量相同时用它做次级排序。"""
        q = ""
        if host == OLLAMA_HOST:
            info = (self._ollama_meta_cache.get("meta") or {}).get(model)
            if info:
                q = (info.get("quant") or "").upper()
        if not q:
            q = model.upper()
        for token, rank in AUTO_QUANT_RANK:
            if token in q:
                return rank
        return 1  # 未知按 Q4 档处理

    def _auto_priority_list(self, cfg: dict) -> List[str]:
        """显式质量优先顺序（高→低）：env TG_AUTO_QUALITY 在前，config global.auto_quality 在后。"""
        raw: List[str] = list(AUTO_QUALITY)
        cfg_list = (cfg.get("global") or {}).get("auto_quality") or []
        if isinstance(cfg_list, str):
            cfg_list = [x.strip() for x in cfg_list.split(",")]
        for x in cfg_list:
            if isinstance(x, str) and x.strip():
                raw.append(x.strip())
        out: List[str] = []
        for m in raw:
            real = MODEL_ALIASES.get(m, m)  # 允许用别名书写
            if real not in out:
                out.append(real)
        return out

    def _auto_quality_key(self, model: str, host: str, prio: List[str]) -> Tuple[int, float, int]:
        """(tier, rank, quant)，降序排序即"越优质越靠前"。

        tier 2 = 在显式优先表内（rank 越大越靠前）
        tier 1 = 有参数量（rank = 参数量 B）
        tier 0 = 参数量未知，排最后（同 tier 再比量化）
        """
        quant = self._auto_quant_rank(model, host)
        if model in prio:
            return (2, float(len(prio) - prio.index(model)), quant)
        pb = self._auto_param_b(model, host)
        if pb is not None:
            return (1, pb, quant)
        return (0, 0.0, quant)

    def _auto_quality_desc(self, model: str, host: str, prio: List[str]) -> str:
        """人类可读的选择理由，写进日志。"""
        if model in prio:
            return f"显式优先 #{prio.index(model) + 1}"
        pb = self._auto_param_b(model, host)
        if pb is None:
            return "参数量未知"
        info = (self._ollama_meta_cache.get("meta") or {}).get(model) or {}
        quant = info.get("quant") or ""
        return f"{pb:g}B" + (f" {quant}" if quant else "")

    # ---- 分档适配与综合打分 ----
    @staticmethod
    def _auto_tier_fit(pb: Optional[float], tier: int, ideals: List[float]) -> float:
        """模型参数量与该档"理想参数量"的贴合度，1.0 = 正好，0 = 差一个数量级以上。

        在对数尺度上用高斯衰减：8B vs 122B 相差约 1.18 个数量级，单档 sigma 取
        0.35（轻量，贴合更严格）/ 0.55（常规）/ 0.70（深度），保证跨档能拉开差距。
        深度档只惩罚"偏小"，比理想值更大的模型同样算贴合（1.0）。
        """
        if not pb or pb <= 0:
            return 0.35  # 参数量未知：给中性偏低分，避免它靠别的因子冒头
        tier = max(0, min(2, int(tier)))
        ideal = ideals[tier] if tier < len(ideals) else ideals[-1]
        x, target = math.log10(pb), math.log10(max(1e-3, ideal))
        d = (target - x) if tier == 2 else abs(x - target)
        d = max(0.0, d)
        sigma = (0.35, 0.55, 0.70)[tier]
        return math.exp(-(d * d) / (2.0 * sigma * sigma))

    def _auto_balanced_score(self, model: str, host: str, pb: Optional[float], tier: int,
                             policy: dict, prio: List[str],
                             ctx: dict, speed: Optional[float] = None,
                             lat: Optional[float] = None,
                             cache: Optional[float] = None,
                             drop: Optional[set] = None,
                             res: Optional[dict] = None) -> Tuple[float, str]:
        """多维加权综合打分（0~1，越大越好），返回 (分数, 各因子明细)。

        因子（默认权重见 AUTO_WEIGHTS）：
          tier    分档适配：模型大小是否符合本档理想值（轻量档偏好小模型）   0.30
          quality 绝对质量：按请求任务族取实测正确率（竞赛/代码/网页文本/
                    网页视觉，model-spec.json quality.by_task）；缺失回退混合
                    总分，再缺失回退候选池内参数量的对数位置                    0.30
          speed   速度收益：实测耗时归一化（LatencyStats）/长上下文吞吐基准      0.30
          latency 响应时间：实测 TTFT+短输出（长上下文下含未命中的 prefill）      0.00
          cache   会话粘性：这段前缀在本模型上还能复用多少 prefill（省下的秒数） 0.00
          pref    显式偏好：config global.auto_quality 表内位置（越靠前越高）0.15
          quant   量化保真：F32/BF16 > Q8 > Q6 > Q5 > Q4 > Q3/Q2            0.10
          memory  内存占用：权重+RSS+KV 实测占用，越大越好（可选，默认关闭）  0.00
          resident 是否已在内存：已在 1.0 / 冷加载 0.75 / 冷加载且要换出别人 0.35  0.10

        冷加载**等的秒数**不进这个因子（它在 t_eff 里，由 speed 体现），这里只计价
        "要不要搬权重、搬了会不会挤掉别人"——两件事口径不同，混在一个数里会重复扣分。

        **三项主因子等权**：分档、质量、速度各自独立打分、按权重求和，不存在"先按档位
        筛选再按质量选"的硬顺序。权重可由 config global.auto_weights / TG_AUTO_WEIGHTS 调整。
        speed 由调用方按实测耗时做绝对软映射（tau/(tau+t)）后传入；缺测时给中性分，
        不用参数量猜——实测 122B 在 3k~20k 上下文比 8B 快，"小模型更快"并不成立。
        未启用的因子（权重 0 或未配置偏好表）从分母中剔除，不会拉低分数。
        """
        fit = self._auto_tier_fit(pb, tier, policy["ideals"])

        # 实测规格优先（model-spec.json）：
        #   quality 按请求任务族取该族正确率（by_task），缺失才用混合总分，
        #   两者都缺失才回退"参数量对数位置"这个代理；
        #   speed 无请求样本时用受控实测基准分，取代固定的 0.40 中性值；
        #   memory 由权重/RSS/KV 实测得出，仅在 auto_weights.memory > 0 时参与。
        # 任何一项缺失都逐级回退到原有启发式，spec 文件不存在时整体回退。
        spec_m = (load_model_spec().get(model) or {}) if policy.get("use_spec", True) else {}
        q_all = spec_m.get("quality") or {}
        q_spec = q_all.get("score")
        # 分任务质量优先：请求是写代码/操控网页/竞赛解题时，用该族实测正确率，
        # 而不是把三个场景混在一起的总分。缺失时逐级回退到总分 → 参数量代理。
        task = ctx.get("task")
        q_task = None
        if task:
            bt = q_all.get("by_task") or {}
            cell = bt.get(task) or {}
            # 兼容 schema 1：agent_text 当时名为 agent
            if not cell and task == "agent_text":
                cell = bt.get("agent") or {}
            try:
                q_task = float(cell.get("accuracy"))
            except (TypeError, ValueError):
                q_task = None

        lo, hi = ctx.get("lo"), ctx.get("hi")
        if q_task is not None:
            qual = max(0.0, min(1.0, q_task))
        elif q_spec is not None:
            qual = max(0.0, min(1.0, float(q_spec)))
        elif not pb or pb <= 0 or lo is None or hi is None:
            qual = 0.35
        elif hi - lo < 1e-9:
            qual = 0.75  # 候选只有一个尺寸：中性值
        else:
            qual = max(0.0, min(1.0, (math.log10(pb) - lo) / (hi - lo)))

        if speed is None:
            s_spec = (spec_m.get("speed") or {}).get("score")
            speed_v = (max(0.0, min(1.0, float(s_spec)))
                       if s_spec is not None else 0.40)
        else:
            speed_v = max(0.0, min(1.0, speed))

        quant = min(1.0, max(0.0, self._auto_quant_rank(model, host)) / 6.0)

        # latency 与 speed 分开取：speed 是长上下文吞吐（5k/200token），
        # latency 是首 token + 短输出（实时场景）。只有在权重 > 0 时才进入因子集，
        # 否则不改变任何现有行为。缺失规格给中性 0.5，保证各候选因子集合一致。
        weights = policy.get("weights") or AUTO_WEIGHTS

        factors = {"tier": fit, "quality": qual, "speed": speed_v, "quant": quant}
        if float(weights.get("latency", 0) or 0) > 0:
            if lat is not None:
                # 调用方已按本请求的 prompt 规模算过 TTFT（含未命中的 prefill），
                # 比静态的 latency.score 更贴近"这一次要等多久"。
                factors["latency"] = max(0.0, min(1.0, lat))
            else:
                l_spec = (spec_m.get("latency") or {}).get("score")
                factors["latency"] = (max(0.0, min(1.0, float(l_spec)))
                                      if l_spec is not None else 0.5)
        if float(weights.get("cache", 0) or 0) > 0:
            # 只有当次真的能命中时才进因子集；没命中给 0（不是中性 0.5），
            # 否则"没有上下文可复用"的小请求也会被扣掉一部分分母，反而压低了它的分。
            factors["cache"] = max(0.0, min(1.0, cache if cache is not None else 0.0))
        if float(weights.get("memory", 0) or 0) > 0:
            # 缺失规格的模型给中性 0.5，保证所有候选的因子集合一致（否则分母不同不可比）
            m_spec = (spec_m.get("memory") or {}).get("score")
            factors["memory"] = (max(0.0, min(1.0, float(m_spec)))
                                 if m_spec is not None else 0.5)
        if prio:
            factors["pref"] = (0.85 ** prio.index(model)) if model in prio else 0.0
        _res_tag = ""
        if float(weights.get("resident", 0) or 0) > 0:
            # 状态未知（探测失败/没传）时不罚：给 1.0 让它在池内恒定、被 _const 剔除，
            # 而不是凭"探测不到"把整池候选无差别压低——那等于用一个故障做决策。
            if not res:
                factors["resident"] = RESIDENT_SCORE["hot"]
                _res_tag = "?"
            elif res.get("hot"):
                factors["resident"] = RESIDENT_SCORE["hot"]
                _res_tag = "hot"
            elif res.get("evict"):
                factors["resident"] = RESIDENT_SCORE["evict"]
                _res_tag = "cold+evict"
            else:
                factors["resident"] = RESIDENT_SCORE["cold"]
                _res_tag = "cold"
        # 候选池内恒定的因子对排序毫无贡献（每个候选加的是同一个常数），却按权重把
        # 总分的量纲往该常数上压：5 个候选全是 4bit 时 quant 恒为 0.17，score_total
        # 于是被压到 0.71 一带，和"质量差"看起来一样。池内恒定的维度直接移出分子
        # 分母——argmax 不变，但分数恢复成可读、可跨请求比较的绝对量。
        for _k in (drop or ()):
            factors.pop(_k, None)
        total_w = sum(max(0.0, weights.get(k, 0.0)) for k in factors)
        if total_w <= 0:
            total_w = float(len(factors)) or 1.0
            weights = {k: 1.0 for k in factors}
        score = sum(max(0.0, weights.get(k, 0.0)) * v for k, v in factors.items()) / total_w
        def _fmt(k: str, v: float) -> str:
            s = f"{k}={v:.2f}"
            if k == "resident" and _res_tag:
                tail = ""
                if _res_tag.startswith("cold") and res and res.get("load_s"):
                    tail = f" {res['load_s']:.1f}s"
                s += f"[{_res_tag}{tail}]"
            return s

        detail = " ".join(_fmt(k, v) for k, v in factors.items()
                          if weights.get(k, 0.0) > 0)
        if task and q_task is not None:
            detail += f" [{task}={q_task:.2f}]"
        return max(0.0, min(1.0, score)), detail

    def _auto_mem_need(self, model: str, host: str = "") -> int:
        """加载该模型需要额外占用多少字节。

        有实测规格就用 weights + kv@8k；没有规格时按参数量粗估（1.1 GiB/B，
        取偏大的系数）——宁可高估把候选挡在门外，也不能因为"没测过"就放它进来
        吃 swap。无参数量也不认识的名字才返回 0（不参与门控）。
        """
        mem = ((load_model_spec().get(model) or {}).get("memory") or {})
        w = int(mem.get("weights_bytes") or 0)
        kv = int(mem.get("kv_bytes_per_token") or 0)
        if w > 0:
            return w + kv * MEMORY_KV_BASIS_TOKENS
        pb = self._auto_param_b(model, host)
        if pb and pb > 0:
            return int(pb * 1.1 * 2 ** 30)
        return 0

    def _auto_load_s(self, model: str, host: str = "") -> float:
        """把该模型搬进内存要多少秒（0 表示本来就在内存里/不需要加载）。

        spec 里的 `memory.load_s` 是实测值（bench_load.py）。没有实测时只对
        "会把模型卸出去的上游"（Ollama）按权重大小粗估：常驻上游（gmlx /
        llama-server）端口一通权重就在内存里，硬给它编一个加载耗时会把它
        无端压到冷模型之下——实测最慢的那档反而是 122B 的 flash（50 tps），
        它恰恰是唯一"永不冷加载"的。
        """
        mem = ((load_model_spec().get(model) or {}).get("memory") or {})
        v = mem.get("load_s")
        if v is not None:
            try:
                return max(0.0, float(v))
            except (TypeError, ValueError):
                pass
        if (host or "").rstrip("/") not in _MEM_OLLAMA_HOSTS["v"]:
            return 0.0
        need = self._auto_mem_need(model, host)
        if need <= 0:
            return 0.0
        return RESIDENT_LOAD_FIXED_S + need / (RESIDENT_LOAD_GBPS * 2 ** 30)

    def _auto_mem_cap(self, cfg: dict):
        """返回 (total, used, cap, reserve)；数据缺失或门控关闭时返回 None。"""
        st = _mem_stats_cached()
        reserve = cfg.get("global", {}).get("memory_reserve_ratio", MEMORY_RESERVE_RATIO)
        try:
            reserve = float(reserve)
        except (TypeError, ValueError):
            reserve = MEMORY_RESERVE_RATIO
        if not st or not st.get("total") or reserve <= 0:
            return None
        total, used = st["total"], st["used"]
        cap = total * (1.0 - max(0.0, min(0.9, reserve)))
        return total, used, cap, reserve

    def _auto_residency(self, cands, cfg: dict) -> Dict[str, dict]:
        """每个候选的驻留状态：{model: {hot, load_s, need, evict}}。

        hot     已在内存里（/api/ps 列出，或常驻上游端口可用）
        load_s  冷加载要等多少秒（hot 恒 0）
        evict   这次加载会不会把**别人的**模型挤出去（Ollama 按 LRU 换出）

        两个成本分开记：load_s 落在"这一次要等多久"（进 t_eff，speed 因子据此比较）；
        evict 落在"这次让系统付出什么"（resident 因子）。合成一个数会重复计价——
        换出的代价不是本次等待，而是下一个请求的冷启动。
        """
        loaded = _loaded_models_cached({h for _m, h in cands})
        cap_info = self._auto_mem_cap(cfg)
        out = {}
        for m, h in cands:
            hot = _model_in_loaded(m, loaded)
            need = 0 if hot else self._auto_mem_need(m, h)
            evict = bool(cap_info and need > 0
                         and cap_info[1] + need > cap_info[2])
            out[m] = {"hot": hot, "need": need, "evict": evict,
                      "load_s": 0.0 if hot else self._auto_load_s(m, h)}
        return out

    def _auto_mem_filter(self, cands, cfg: dict):
        """按"总量 − 预留"排除会被迫吃 swap 的候选，返回 (保留的候选, 说明)。

        已驻留的模型不计增量：它的占用已经在 used 里，再算一次会把它自己判超限，
        表现为"内存一紧就把正在服务的模型踢掉"，比 OOM 更难查。
        """
        cap_info = self._auto_mem_cap(cfg)
        if not cap_info:
            return cands, ""
        total, used, cap, reserve = cap_info
        loaded = _loaded_models_cached({h for _m, h in cands})
        keep, drop = [], []
        for m, h in cands:
            need = 0 if _model_in_loaded(m, loaded) else self._auto_mem_need(m, h)
            if need <= 0 or used + need <= cap:
                keep.append((m, h))
            else:
                drop.append((m, need))
        note = ""
        if drop:
            note = ("；内存 %.0f%% 已用（预留 %.0f%%），排除 %d 个超限模型: %s"
                    % (used / total * 100, reserve * 100, len(drop),
                       ", ".join("%s(+%.1fG)" % (m, n / 2 ** 30) for m, n in drop)))
        if not keep and cands:
            # 全超预算时不能返回空池——那等于"因为怕卡死，所以彻底不可用"。
            # 退化为增量最小的一个，并在日志里写明是被降级选中的。
            best = min(cands, key=lambda c: self._auto_mem_need(c[0], c[1]))
            return [best], note + "；预算内无候选，降级为增量最小的 %s" % best[0]
        return keep, note

    def _auto_candidates(self, path: str, req: dict, cfg: dict) -> Tuple[List[Tuple[str, str]], str]:
        """构造 auto 候选池，返回 ([(model, upstream_host)], 说明)。

        过滤链：上游可用 → deny/auto 排除 → allow 白名单 → 能力匹配（chat / embeddings / 带图）。
        候选池按模型名排序，保证轮询顺序稳定、可复现。
        """
        ollama_models, rapid_models = self._refresh_model_caches()
        pool: List[Tuple[str, str]] = [(m, OLLAMA_HOST) for m in sorted(ollama_models)]
        pool += [(m, h) for m, h in sorted(rapid_models.items())]
        # 泳道池里的上游一并参与 auto（llama-server 直挂的 GGUF、第二实例等），
        # 否则它们只能被显式点名，自动路由永远看不到它们。
        _seen = set(pool)
        for m, h in LANE_POOL.model_hosts():
            if (m, h) not in _seen:
                pool.append((m, h))
                _seen.add((m, h))
        # 同名模型挂在两个上游时只保留一个：真正转发走 _resolve_upstream，另一个是
        # 永远发不到的"幻影候选"。它不只是多一行噪声——前缀缓存按 (模型, 上游) 记账，
        # 选中幻影就等于把命中算在一个没跑过这份 KV 的实例上（本机 gpt-oss 同时挂在
        # 11434 与 11436，实测每条 auto 日志报的 host 都和真正用的 host 不一致）。
        _by_name = {}
        for m, h in pool:
            _by_name.setdefault(m, []).append(h)
        if any(len(v) > 1 for v in _by_name.values()):
            _keep = []
            for m, hs in _by_name.items():
                if len(hs) == 1:
                    _keep.append((m, hs[0]))
                    continue
                _real = self._resolve_upstream(m, path)
                _keep.append((m, _real if _real in hs else hs[0]))
            pool = _keep

        allow = cfg["global"].get("allow_models", ["*"]) or []
        deny = set(cfg["global"].get("deny_models", []) or [])
        # auto 专用排除：config.json 的 global.auto_exclude（可运行时调整，不影响直接调用该模型）
        auto_excl = set(cfg["global"].get("auto_exclude", []) or [])
        # allow 里出现 auto 本身即视为"放行 auto 入口"，候选池不受 allow 明细约束（仍受 deny 约束）
        wide_allow = ("*" in allow) or (AUTO_MODEL_NAME in allow)

        allowed: List[Tuple[str, str]] = []
        skipped_bad = 0
        skipped_bad_names: List[str] = []
        for m, h in pool:
            if m in deny or m in AUTO_EXCLUDE or m in auto_excl:
                continue
            if not wide_allow and m not in allow:
                continue
            # 熔断中的模型不进候选池：它可能仍在 /api/tags 里，但实际加载不了。
            if self._is_model_bad(m):
                skipped_bad += 1
                skipped_bad_names.append(m)
                continue
            allowed.append((m, h))
        allowed, mem_note = self._auto_mem_filter(allowed, cfg)
        note_bad = mem_note
        if skipped_bad:
            note_bad = f"；跳过 {skipped_bad} 个失效模型"
            if skipped_bad <= 3:
                note_bad += ": " + ", ".join(skipped_bad_names)

        if path.endswith("/embeddings"):
            embed = [(m, h) for m, h in allowed if self._auto_is_embed(m)]
            if embed:
                return embed, "嵌入端点，仅限嵌入模型" + note_bad
            return [], "嵌入端点但候选池内没有嵌入模型" + note_bad

        chat = [(m, h) for m, h in allowed if not self._auto_is_embed(m)]
        if self._auto_req_has_image(req):
            vlm = [(m, h) for m, h in chat if self._auto_is_vlm(m, h)]
            if vlm:
                base, note = vlm, "带图请求，硬性限定多模态模型（按实测 capability）"
            else:
                base, note = chat, "带图请求但无多模态候选，回退文本模型（图片将被过滤）"
        else:
            base, note = chat, "文本请求"

        # 工具调用是硬能力要求：视觉模型常常只能对话、不接受 tools，
        # 选中它们的下场是上游 400（而且原文带 registry 路径，客户端看不懂）。
        if self._auto_req_has_tools(req):
            tooled = [(m, h) for m, h in base if self._auto_supports_tools(m, h) is not False]
            dropped = len(base) - len(tooled)
            if dropped:
                note += f"；带工具请求，已排除 {dropped} 个不支持 tools 的模型"
            if tooled:
                # 工具调用再叠一道"参数量下限"：支持 tools 不等于能可靠调用。
                # 小模型在长上下文里更容易漏字段/编参数，重跑一轮的代价远大于等一会儿。
                big = [(m, h) for m, h in tooled
                       if (self._auto_param_b(m, h) or 0) >= TOOL_MIN_PARAMS_B]
                if big and len(big) < len(tooled):
                    note += ("；带工具请求排除 %d 个 <%.0fB 模型（工具调用格式易错）"
                             % (len(tooled) - len(big), TOOL_MIN_PARAMS_B))
                    return big, note + note_bad
                return tooled, note + note_bad
            # 全部未知/不支持：仍把原池交出去，让上游给出确切原因，别在这里谎报"无候选"
            return base, note + "；带工具请求但候选均未声明支持 tools" + note_bad
        return base, note + note_bad

    def _auto_pick_model(self, path: str, req: dict, cfg: dict) -> Tuple[str, str, str]:
        """从候选池挑一个模型，返回 (model, upstream_host, 说明)；无候选时 model 为空串。

        balanced（默认）：先给请求分档（轻量/常规/深度），再按多维综合打分择优。
          - 短问答给 8B 级模型（快、省），长上下文/工具调用/带图才上大模型
          - 显式优先表权重最高，其次分档适配与绝对质量，速度/量化用于细分
          - 最贴合的模型被占用：让位给次优的空闲模型，而不是降级到弱模型
          - 全部繁忙：在负载最低的候选里取综合分最高者，避免直接 503
        quality：纯质量降序（tier → 参数量/表内位次 → 量化），忽略请求体量。
        least-busy：按网关侧 in-flight 过滤出空闲候选，在空闲集合内轮询。
        """
        cands, note = self._auto_candidates(path, req, cfg)
        if not cands:
            return "", "", note
        # 任务族决定 quality 因子取哪一列实测分（contest/code/agent）
        task = self._auto_req_task(req)
        note += f"；任务族 {task}"

        if AUTO_STRATEGY == "random":
            import random
            idx = random.randrange(len(cands))
            model, host = cands[idx]
            return model, host, note

        if AUTO_STRATEGY in ("balanced", "quality"):
            prio = self._auto_priority_list(cfg)
            # 显式优先表是"用户指定的强偏好"：表内模型只要在候选池里，就只在表内挑，
            # 避免被分档/质量分反超；表内模型全部不可用时才回落到全量候选。
            if prio:
                in_prio = [(m, h) for m, h in cands if m in prio]
                if in_prio:
                    cands = in_prio
                    note += f"；命中显式优先表（{len(in_prio)} 个候选）"
            policy = self._auto_policy(cfg)
            # 急需档：请求显式打标后把权重换成 latency 主导的一档。
            # 不改候选池、不改分档判定，只改"怎么在候选之间比较"，所以不会引入
            # 新的失败路径（最坏情况是选了个不理想的模型，而不是选不出来）。
            _urgent = bool(getattr(self, "_auto_urgent", False))
            if _urgent:
                policy = dict(policy, weights=policy.get("urgent_weights")
                              or AUTO_WEIGHTS_URGENT)
                note += "；急需档（latency 主导）"
            tier, tier_why = self._auto_req_tier(path, req, policy)
            self._auto_tier_label = AUTO_TIER_NAMES[tier]

            # 仅深度档可用的大模型（env TG_AUTO_DEEP_ONLY + config global.auto_deep_only）
            deep_only = {MODEL_ALIASES.get(m, m) for m in AUTO_DEEP_ONLY}
            _cfg_deep = (cfg.get("global") or {}).get("auto_deep_only") or []
            if isinstance(_cfg_deep, str):
                _cfg_deep = _cfg_deep.split(",")
            for _m in _cfg_deep:
                if isinstance(_m, str) and _m.strip():
                    deep_only.add(MODEL_ALIASES.get(_m.strip(), _m.strip()))
            if deep_only and tier != len(AUTO_TIER_NAMES) - 1:
                gated = [(m, h) for m, h in cands if m not in deep_only]
                # 全被摘掉时不生效：宁可给贵模型，也不能因为策略配置而 503
                if gated and len(gated) != len(cands):
                    note += (f"；{len(cands) - len(gated)} 个模型仅限深度档，"
                             f"本档（{AUTO_TIER_LABELS[AUTO_TIER_NAMES[tier]]}）不参与")
                    cands = gated
            # 上下文容量是**硬约束**，不是偏好：让位（首选繁忙 → 次优空闲）只在装得下的
            # 模型之间才成立。漏了这一步，深档请求会在 flash 忙时"让位"给 32k 的泳道，
            # 结果不是慢一点，而是上游必然 400 —— 实测 DSH 的 harness 上下文 65k~127k，
            # 被塞进 n_ctx=32768 后每一轮都失败（2026-11-24 起）。
            _need = (int(self._auto_req_prompt_chars(req) * TOKENS_PER_CHAR)
                     + self._auto_req_image_tokens(req)
                     + int(req.get("max_tokens") or req.get("max_completion_tokens") or 0))
            _ctxmap = policy.get("ctx") or {}
            if _ctxmap:
                def _ctx_fits(_m: str) -> bool:
                    _cap = _ctxmap.get(_m) or _ctxmap.get(MODEL_ALIASES.get(_m, _m))
                    return True if not _cap else _need <= _cap
                _fits = [(m, h) for m, h in cands if _ctx_fits(m)]
                # 全被摘掉时不生效：宁可让上游如实报错，也不能在这里凭空 503
                if _fits and len(_fits) != len(cands):
                    note += (f"；{len(cands) - len(_fits)} 个候选上下文不足 "
                             f"{_need} tokens，已排除")
                    cands = _fits
            loads = {m: model_inflight_get(m) for m, _ in cands}

            entries = []
            if AUTO_STRATEGY == "balanced":
                sizes = [self._auto_param_b(m, h) for m, h in cands]
                logs = [math.log10(s) for s in sizes if s and s > 0]
                ctx = {"lo": min(logs) if logs else None,
                       "hi": max(logs) if logs else None, "task": task}
                # 速度因子：按本请求预估的 prompt 规模取各候选的实测中位耗时，
                # 再用软映射 tau/(tau+t) 转成 0~1（越快越高），与候选池构成无关。
                # 用 _auto_req_prompt_chars 而非 _auto_req_text_len：工具清单同样占 token，
                # 只数正文会把带工具的长会话估进偏小的桶；图片另按面积折算 token 再加。
                p_hat = (int(self._auto_req_prompt_chars(req) * TOKENS_PER_CHAR)
                         + self._auto_req_image_tokens(req))
                # 前缀缓存亲和：同一个会话续写时，请求 = 上一轮请求 + 新消息。
                # 若这段前缀已经在某个 (模型, 上游) 上算过，那一份 prefill 可以直接省掉；
                # 换模型则等于整段重算（15k 上下文差 7~15 秒）。所以这里把命中量从
                # 各候选的耗时里扣掉，而不是把"当轮最优"独立地重新算一遍。
                hits = PREFIX_CACHE.hits(req) if p_hat >= PREFIX_MIN_TOKENS else {}
                lat_w = float((policy.get("weights") or {}).get("latency", 0) or 0)
                # 驻留状态：谁已经在内存里、谁要冷加载多少秒、谁的加载会挤掉别人。
                # 这是"选模型"与"读磁盘"之间唯一的连接点——没有它，一个刚被 Ollama
                # 换出的 27B 在打分上和常驻的 30B 一模一样。
                res_map = self._auto_residency(cands, cfg)
                t_est = {}
                for (m, _h) in cands:
                    t = MODEL_LATENCY.estimate(m, p_hat)
                    if t is None:
                        # 该桶样本不足时不再回落到"相对分"，改用实测规格估绝对秒数，
                        # 否则有的候选是秒、有的是 0~1 分，缓存抵扣无从比较。
                        t = self._auto_spec_seconds(m, p_hat)
                    if t is not None:
                        t_est[m] = t
                # 先算一遍各候选的"有效耗时"，再据此定最佳基准，最后才打分：
                # cache 因子必须知道"它相对最快候选还差多少"——否则一个已经缓存了
                # 巨量上下文、但本身慢 5 倍的模型会靠省下的绝对秒数拿到高分。
                pre = []
                for (m, h), pb in zip(cands, sizes):
                    t_full = t_est.get(m)
                    credit = saved = 0.0
                    if t_full is not None:
                        c_tok, c_age = hits.get(f"{m}|{h}", (0.0, 0.0))
                        credit = PREFIX_CACHE.credit(c_tok, c_age)
                        saved = self._auto_cache_saved(m, t_full, credit)
                    # 冷加载的秒数是**这一次真的要等**的时间，必须进 t_eff：
                    # 否则一个要等 12.6s 加载、然后快 10% 的模型会被判成比常驻的更快。
                    # 但它是常数、不是 prefill，所以只在"有效耗时"上加，不进 t_full
                    # （t_full 参与缓存省秒数的比例上限，混进加载时间会虚增抵扣）。
                    _ls = (res_map.get(m) or {}).get("load_s") or 0.0
                    t_eff = (max(0.05, t_full - saved) + _ls) if t_full is not None else None
                    pre.append({"m": m, "h": h, "pb": pb, "t_full": t_full,
                                "credit": credit, "saved": saved, "t_eff": t_eff,
                                "load_s": _ls})
                t_min = min((e["t_eff"] for e in pre if e["t_eff"]), default=None)
                # 池内恒定的维度：所有候选同档量化时 quant 对选择零贡献，只稀释分数。
                # 只在"整池一致"时才剔除，混合量化的池子里它仍然是有效区分项。
                # resident 同理：全池都在内存里（或全都要冷加载）时它不区分任何候选。
                _const = set()
                if len({self._auto_quant_rank(e["m"], e["h"]) for e in pre}) <= 1:
                    _const.add("quant")
                if len({_res_state(res_map.get(e["m"])) for e in pre}) <= 1:
                    _const.add("resident")
                # 整池都没命中前缀缓存时，cache 对"选哪个"零贡献，却按 0.15 权重把
                # 总分整体压掉一截（日志实测 cache 近零占比 100%，分数上限被压到 0.77）。
                # 与 quant 同样的处理：只在整池一致时剔除，有任何一个候选能复用就保留。
                if not any((e.get("saved") or 0.0) > 0 for e in pre):
                    _const.add("cache")
                for e in pre:
                    m, h, t_full, saved, t_eff = e["m"], e["h"], e["t_full"], e["saved"], e["t_eff"]
                    speed_v = lat_v = None
                    if t_eff is not None:
                        speed_v = SPEED_TAU / (SPEED_TAU + t_eff)
                        if lat_w > 0:
                            lat_v = self._auto_lat_score(m, p_hat, e["credit"])
                    # "仍具竞争力"才给粘性分：t_min/t_eff ∈ (0,1]，慢得越多折扣越大
                    cache_v = self._auto_cache_score(saved)
                    if cache_v > 0 and t_min and t_eff:
                        cache_v *= min(1.0, t_min / t_eff)
                    score, brk = self._auto_balanced_score(
                        m, h, e["pb"], tier, policy, prio, ctx, speed_v, lat=lat_v,
                        cache=cache_v, drop=_const, res=res_map.get(m))
                    entries.append({"m": m, "h": h, "score": score, "desc": brk,
                                    "t_est": t_full, "cache": e["credit"], "saved": saved,
                                    "t_eff": t_eff, "load_s": e["load_s"],
                                    "hot": (res_map.get(m) or {}).get("hot", True),
                                    "evict": (res_map.get(m) or {}).get("evict", False)})
                entries.sort(key=lambda e: (-e["score"], e["m"]))
            else:
                for m, h in cands:
                    entries.append({"m": m, "h": h,
                                    "rank": self._auto_quality_key(m, h, prio),
                                    "desc": self._auto_quality_desc(m, h, prio)})
                entries.sort(key=lambda e: (-e["rank"][0], -e["rank"][1], -e["rank"][2], e["m"]))

            idle = [e for e in entries if loads[e["m"]] < AUTO_BUSY_THRESHOLD]
            busy = [e for e in entries if loads[e["m"]] >= AUTO_BUSY_THRESHOLD]
            # 会话粘性：找出"这段上下文缓存得最多"的候选，它就是这个会话的家。
            # 换模型 = 整段重算，所以除非另一个候选明显更好（分差 > 迟滞带），
            # 否则留在原模型上；它只是被别的会话占着时，也宁可短排队。
            # 急需请求不参与：实时场景等不起，宁可换一个冷的。
            _warm = None
            if AUTO_STRATEGY == "balanced" and hits and not _urgent:
                _cand = [e for e in entries
                         if (hits.get(f"{e['m']}|{e['h']}", (0, 0))[0]) >= PREFIX_MIN_TOKENS]
                if _cand:
                    _warm = max(_cand, key=lambda e: e.get("cache") or 0)
                    self._auto_warm = _warm["m"]
            if busy:
                busy_desc = ", ".join(f"{e['m']}({loads[e['m']]})" for e in busy)
                note += f"；跳过 {len(busy)} 个繁忙候选: {busy_desc}"
                if _warm is not None and not idle and _warm in busy:
                    _w = _warm
                    if ((_w.get("saved") or 0) >= PREFIX_BYPASS_MIN_S
                            and loads[_w["m"]] <= PREFIX_BYPASS_MAX_LOAD):
                        note += (f"；会话粘性：{_w['m']} 忙（{loads[_w['m']]}）但前缀已缓存，"
                                 f"省 {_w['saved']:.1f}s > 短排队，等它")
                        idle = [_w]
                        busy = [e for e in busy if e is not _w]

            if policy.get("tier"):
                tag = f"分档 {AUTO_TIER_LABELS.get(AUTO_TIER_NAMES[tier], tier_why)}（{tier_why}）"
            else:
                tag = tier_why

            if idle:
                pick = idle[0]
                # 迟滞：留在原模型最多多花 PREFIX_STICKY_EXTRA_S 秒。
                # 用秒而不是分数：分数差 0.06 可能来自"慢 8 秒"，也可能来自"质量略低"，
                # 前者不该被容忍，后者可以。t_eff 里已经含了换模型要重付的 prefill。
                if (AUTO_STRATEGY == "balanced" and _warm is not None
                        and _warm["m"] != pick["m"] and _warm in idle
                        and _warm.get("t_eff") and pick.get("t_eff")
                        and _warm["t_eff"] <= pick["t_eff"] + PREFIX_STICKY_EXTRA_S):
                    note += (f"；会话粘性：留在 {_warm['m']}（有效耗时 "
                             f"{_warm['t_eff']:.1f}s vs 最优 {pick['t_eff']:.1f}s，"
                             f"多付 {_warm['t_eff'] - pick['t_eff']:.1f}s ≤ {PREFIX_STICKY_EXTRA_S}s）")
                    pick = _warm
                if AUTO_STRATEGY == "balanced":
                    note += (f"；{tag} 综合 {pick['score']:.3f} 择优 "
                             f"{self._auto_quality_desc(pick['m'], pick['h'], prio)}"
                             f"（{pick['desc']}）")
                    _c = pick.get("cache") or 0
                    if _c > 0:
                        _ls = pick.get("load_s") or 0
                        note += (f"；前缀命中 {_c:.0f}tok，省 {pick['saved']:.1f}s"
                                 f"（估 {pick['t_eff']:.1f}s"
                                 + (f"，其中冷加载 {_ls:.1f}s" if _ls > 0 else "")
                                 + f"；纯推理 {pick['t_est']:.1f}s）")
                        # 供用量日志/统计侧观测：这条请求靠会话粘性省了多少
                        self._auto_cache_hint = {"tokens": round(_c), "saved_s": round(pick["saved"], 2),
                                                 "t_eff": round(pick["t_eff"], 2),
                                                 "t_cold": round(pick["t_est"], 2),
                                                 "load_s": round(pick.get("load_s") or 0.0, 2)}
                else:
                    note += f"；{tag}；质量优先 {pick['desc']}"
                # 冷加载是用户能直接感知的等待，必须写进日志：否则"为什么这次慢了 12 秒"
                # 只能靠翻 /api/ps 才知道是模型被换出去了。
                _ls = pick.get("load_s") or 0
                if _ls > 0:
                    note += (f"；{pick['m']} 需冷加载 {_ls:.1f}s"
                             + ("，且本次会换出其它模型" if pick.get("evict") else ""))
                return pick["m"], pick["h"], note

            lowest = min(loads[e["m"]] for e in entries)
            pick = [e for e in entries if loads[e["m"]] == lowest][0]
            if AUTO_STRATEGY == "balanced":
                note += (f"；全部候选繁忙，在最低负载 {lowest} 中取综合分最高者 "
                         f"{self._auto_quality_desc(pick['m'], pick['h'], prio)}"
                         f"（{pick['score']:.3f}）")
            else:
                note += f"；全部候选繁忙，在最低负载 {lowest} 中取质量最高者 {pick['desc']}"
            _ls = pick.get("load_s") or 0
            if _ls > 0:
                note += (f"；{pick['m']} 需冷加载 {_ls:.1f}s"
                         + ("，且本次会换出其它模型" if pick.get("evict") else ""))
            return pick["m"], pick["h"], note

        pool = cands
        if AUTO_STRATEGY == "least-busy":
            loads = {m: model_inflight_get(m) for m, _ in cands}
            idle = [(m, h) for m, h in cands if loads[m] < AUTO_BUSY_THRESHOLD]
            if idle:
                skipped = len(cands) - len(idle)
                if skipped:
                    busy_names = ", ".join(f"{m}({loads[m]})" for m, _ in cands if loads[m] >= AUTO_BUSY_THRESHOLD)
                    note += f"；跳过 {skipped} 个繁忙候选: {busy_names}"
                pool = idle
            else:
                lowest = min(loads[m] for m, _ in cands)
                pool = [(m, h) for m, h in cands if loads[m] == lowest]
                note += f"；全部候选繁忙，选最低负载 {lowest}"

        idx = next(self._auto_cursor) % len(pool)
        model, host = pool[idx]
        return model, host, note

    def _resolve_upstream(self, model: str, path: str = "") -> str:
        """根据模型名决定请求发往哪个上游。"""
        if path.startswith("/api/tags") or path.startswith("/api/pull") or path.startswith("/api/delete"):
            return OLLAMA_HOST
        # 先查 Rapid-MLX 缓存（带 host）
        rapid_cache = self._rapid_mlx_models_cache.get("models", {})
        if model and model in rapid_cache:
            return rapid_cache[model]
        # TG_LANES 直连的上游：这个"模型 → host"映射只存在于泳道配置里。
        # 少了这一步，显式点名一个 llama-server 上的模型会被 fallback 到 OLLAMA_HOST，
        # 然后由 Ollama 回一个"model not found"——看起来像模型没部署，实际是发错了地方。
        # 排在 Ollama 缓存之前：泳道是运维显式指定，同名时应以它为准。
        if model:
            for _m, _h in LANE_POOL.model_hosts():
                if _m == model:
                    return _h
        # 也查 Ollama 缓存
        ollama_cache = self._ollama_models_cache.get("models", set())
        if model and model in ollama_cache:
            return OLLAMA_HOST
        # Ollama 专有路径或 fallback
        return OLLAMA_HOST

    # ---- 路由分发 ----
    # 无 /v1 前缀的 OpenAI 兼容路径（客户端 Base URL 未带 /v1 时兼容）
    _PATH_REWRITE = {
        "/models": "/v1/models",
        "/chat/completions": "/v1/chat/completions",
        "/completions": "/v1/completions",
        "/embeddings": "/v1/embeddings",
    }

    def _normalize_path(self):
        """规范化路径：URL 解码、去除空格、兼容无 /v1 前缀、去除末尾斜杠。

        修复客户端 Base URL 末尾带空格导致路径变成 /v1%20/v1/... 的 404 问题。
        """
        import urllib.parse as _up
        qs = ""
        if "?" in self.path:
            self.path, qs = self.path.split("?", 1)
            qs = "?" + qs
        # URL 解码后去除所有空白字符（修复 Base URL 末尾带空格的问题）
        self.path = _up.unquote(self.path).replace(" ", "").replace("\t", "")
        # 末尾斜杠去除（除了根 /）
        if len(self.path) > 1 and self.path.endswith("/"):
            self.path = self.path.rstrip("/")
        # 处理重复的 /v1 前缀（如 /v1/v1/chat/completions → /v1/chat/completions）
        while "/v1/v1/" in self.path:
            self.path = self.path.replace("/v1/v1/", "/v1/", 1)
        # 无 /v1 前缀的 OpenAI 路径重写
        if self.path in self._PATH_REWRITE:
            self.path = self._PATH_REWRITE[self.path]
        self.path = self.path + qs

    _DSH_HOP_HEADERS = frozenset((
        "connection", "keep-alive", "transfer-encoding", "content-length",
        "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade",
    ))

    def _proxy_loopback(self, base, prefix, api_whitelist, timeout, tag, err_label):
        """同源反向代理的通用实现：DSH webchat 与 florr dashboard 共用。

        · /<prefix>、/<prefix>/**  → 去掉前缀后交给 base（页面本身）
        · api_whitelist 里的绝对路径 → 原样转发（iframe 里页面固定请求的那些）
        白名单而非前缀匹配：/api/admin/* 属于本网关，绝不能漏进上游。
        SSE 必须按行即时转发：read(n) 会等凑满 n 才返回，首个字节会被憋住数秒。
        """
        if not base:
            return False
        path = self.path.split("?", 1)[0]
        query = self.path[len(path):]
        if path == prefix or path.startswith(prefix + "/"):
            target = path[len(prefix):] or "/"
            if not target.startswith("/"):
                target = "/" + target
        elif path in api_whitelist:
            target = path
        else:
            return False

        import urllib.error as _ue
        body = None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            body = self.rfile.read(n)

        req = urllib.request.Request(base + target + query, data=body,
                                     method=self.command)
        for h in ("Content-Type", "Accept", "Authorization", "Cache-Control"):
            v = self.headers.get(h)
            if v:
                req.add_header(h, v)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except _ue.HTTPError as e:          # 上游的业务错误要原样透传，不能吞成 502
            resp = e
        except Exception as e:              # noqa: BLE001
            self._send_error(502, tag + "_unreachable",
                             f"{err_label} 不可达（{base}）：{type(e).__name__}: {e}")
            return True

        with resp:
            code = getattr(resp, "status", None) or getattr(resp, "code", 502)
            self.send_response(code)
            for k, v in resp.headers.items():
                if k.lower() in self._DSH_HOP_HEADERS:
                    continue
                self.send_header(k, v)
            self.send_header("X-TG-Proxy", tag)
            self.end_headers()
            try:
                if "event-stream" in (resp.headers.get("Content-Type") or "").lower():
                    for line in resp:
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                else:
                    while True:
                        chunk = resp.read(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass                        # 客户端关页面/断网：正常收尾，别刷错误日志
        return True

    def _proxy_dsh(self) -> bool:
        """把 DSH harness 的 webchat 同源转发出去（/dsh/** + 两个固定 API）。"""
        return self._proxy_loopback(
            DSH_BASE, "/dsh", DSH_PROXY_API, DSH_PROXY_TIMEOUT, "dsh", "DSH gateway")

    def _proxy_florr(self) -> bool:
        """把 florr 挂机面板同源转发出去（/florr/** + /api/state + /shot）。

        dashboard.py 页面里固定请求绝对路径 /api/state 与 /shot；同源后打到本网关，
        必须一并转发。白名单保证 /api/admin/* 不会被误送进面板进程。
        """
        return self._proxy_loopback(
            FLORR_DASH_BASE, "/florr", FLORR_PROXY_API, FLORR_PROXY_TIMEOUT,
            "florr", "florr dashboard")

    def do_OPTIONS(self):
        self._normalize_path()
        if self._is_dsh_path() or self._is_florr_path():
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _is_dsh_path(self) -> bool:
        p = self.path.split("?", 1)[0]
        return bool(DSH_BASE) and (p == "/dsh" or p.startswith("/dsh/") or p in DSH_PROXY_API)

    def _is_florr_path(self) -> bool:
        p = self.path.split("?", 1)[0]
        return bool(FLORR_DASH_BASE) and (
            p == "/florr" or p.startswith("/florr/") or p in FLORR_PROXY_API)

    def do_GET(self):
        global active_concurrency
        self._normalize_path()
        path = self.path.split("?", 1)[0]

        # DSH / florr 同源代理：必须在鉴权之前，iframe 里不会带本网关的 API key
        if self._proxy_dsh():
            return
        if self._proxy_florr():
            return

        # 健康检查（无需鉴权）
        if path == "/health" or path == "/healthz":
            # watchdog 只暴露状态摘要（状态/次数/最近错误），不含权重路径等敏感信息
            self._send_json({"status": "ok", "version": "1.0.0",
                             "uptime": int(time.time() - _start_ts),
                             "watchdog": _wd_snapshot()})
            return

        # ── 分层健康端点（借鉴 K8s 探针 / agentgateway，2026-12-17）────────────────
        # 关键：liveness 只回答"进程有没有卡死"，绝不能查依赖——否则上游抖一下
        # 外部编排器就会把整个网关判死重启，局部故障放大成全网故障。
        if path == "/livez":
            self._send_json({"status": "alive",
                             "uptime": int(time.time() - _start_ts),
                             "version": "1.0.0"})
            return

        # readiness 只看本地容量（在飞数 / 并发上限），不查上游/下游依赖。
        # 满负荷时返回 503 让调用方暂停派活，而非让进程重启。
        if path == "/readyz":
            _active = active_concurrency
            _max = _conc_limit()
            _ready = _active < _max
            self._send_json({"status": "ready" if _ready else "saturated",
                             "active": _active, "max": _max,
                             "uptime": int(time.time() - _start_ts)},
                            status=200 if _ready else 503)
            return

        # 管理面板 UI（无需鉴权，页面内输入 Admin Token）
        if path == "/" or path == "/admin" or path == "/admin/":
            html = ADMIN_UI_HTML
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/admin/"):
            self._handle_admin("GET", path)
            return

        # ---- 免鉴权的只读模型发现接口 ----

        # /v1/models — 合并 Ollama + Rapid-MLX
        if path == "/v1/models":
            try:
                # 列表一律读缓存：旧实现每次现场探测 1+N 个上游（各 timeout=3s），
                # 客户端轮询时会阻塞数秒，且任一上游抖动就静默少几个模型。
                # 缓存过期则后台刷新，本次照常返回旧值；?refresh=1 才同步等更新。
                _force = "_refresh=1" in self.path or "refresh=1" in self.path
                self._ensure_list_fresh(force=_force)
                with self._models_cache_lock:
                    ollama_raw = list(self._ollama_raw_models)
                    ollama_names = set(self._ollama_models_cache["models"])
                    rapid_raw = list(self._rapid_raw_models)
                all_models = []
                seen = set()
                for m in ollama_raw:
                    mid = m.get("name")
                    if mid and mid not in seen:
                        seen.add(mid)
                        all_models.append({"id": mid, "object": "model", "created": 0, "owned_by": "ollama"})
                # 兜底：原始条目为空但集合非空（例如从旧缓存恢复）时至少把名字列出来
                for mid in sorted(ollama_names - seen):
                    seen.add(mid)
                    all_models.append({"id": mid, "object": "model", "created": 0, "owned_by": "ollama"})
                for e in rapid_raw:
                    raw_id = e.get("id", "")
                    if not raw_id:
                        continue
                    mid = _MODEL_REVERSE_ALIAS.get(raw_id, raw_id)
                    if mid in seen:
                        continue
                    seen.add(mid)
                    all_models.append({"id": mid, "object": "model", "created": 0, "owned_by": "rapid-mlx"})
                # 泳道池直挂的上游模型（llama-server 等）：不在 Ollama / Rapid-MLX 枚举里，
                # 不列出来客户端就发现不了，只能靠猜名字调用。
                for _m, _h in LANE_POOL.model_hosts():
                    if _m in seen:
                        continue
                    seen.add(_m)
                    all_models.append({"id": _m, "object": "model", "created": 0, "owned_by": "lane"})
                # auto 虚拟模型放在列表末尾：避免改变"客户端默认取第一个模型"的既有行为
                if AUTO_ENABLED and AUTO_MODEL_NAME not in seen:
                    all_models.append({"id": AUTO_MODEL_NAME, "object": "model",
                                       "created": 0, "owned_by": "gateway"})
                    seen.add(AUTO_MODEL_NAME)
                # 泳道池虚拟模型：客户端把 model 填成它，网关按上下文分派到空闲模型
                if LANE_POOL.enabled and LANE_POOL.name not in seen:
                    all_models.append({"id": LANE_POOL.name, "object": "model",
                                       "created": 0, "owned_by": "gateway"})
                    seen.add(LANE_POOL.name)
                body = json.dumps({"object": "list", "data": all_models}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self._send_error(500, "internal_error", f"获取模型列表失败: {e}")
            return

        # /api/tags — 合并 Ollama + Rapid-MLX（含 VLM）
        if path == "/api/tags":
            try:
                # 与 /v1/models 同源：读同一份缓存，保留上游原始字段（details / size / modified_at）
                _force = "_refresh=1" in self.path or "refresh=1" in self.path
                self._ensure_list_fresh(force=_force)
                with self._models_cache_lock:
                    ollama_models = list(self._ollama_raw_models)
                    ollama_names = set(self._ollama_models_cache["models"])
                    rapid_raw = list(self._rapid_raw_models)
                # 兜底：集合里有但原始条目缺失的名字，合成最小可用条目
                _have = {m.get("name") for m in ollama_models}
                for mid in sorted(ollama_names - _have):
                    ollama_models.append({"name": mid, "model": mid, "size": 0,
                                          "modified_at": "", "details": {}})
                vlm_models = []
                seen = {m.get("name") for m in ollama_models}
                for e in rapid_raw:
                    mid = e.get("id", "")
                    host = e.get("host", "")
                    if not mid:
                        continue
                    mid = _MODEL_REVERSE_ALIAS.get(mid, mid)
                    if mid in seen:
                        continue
                    seen.add(mid)
                    vlm_models.append({
                        "name": mid, "model": mid, "size": 0, "modified_at": "",
                        "details": {
                            "family": "rapid-mlx", "families": None,
                            "parameter_size": "unknown", "quantization_level": "",
                            "input": ["text", "image"] if host in RAPID_MLX_VLM_HOSTS else ["text"],
                        },
                    })
                merged = ollama_models + vlm_models
                _have2 = {m.get("name") for m in merged}
                for _m, _h in LANE_POOL.model_hosts():
                    if _m in _have2:
                        continue
                    _have2.add(_m)
                    merged.append({"name": _m, "model": _m, "size": 0, "modified_at": "",
                                   "details": {"family": "llama-server", "families": None,
                                               "parameter_size": "unknown",
                                               "quantization_level": "Q4_K_M"}})
                body = json.dumps({"models": merged}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self._send_error(500, "internal_error", f"获取模型列表失败: {e}")
            return

        # 鉴权
        auth_result = self._authenticate()
        if auth_result:
            return
        api_key, key_cfg = auth_result_ok
        cfg = _cfg

        

        

        # OpenAI 兼容 /v1/* GET
        if path.startswith("/v1/") or path.startswith("/api/"):
            client_ip = self._real_ip()
            _ok, _how, _ = _acquire_conc_slot(_key_priority(key_cfg), KEY_PRIO_SLOT_WAIT_S)
            if not _ok:
                self._send_error(429, "too_many_requests", "服务器忙")
                return
            with state_lock:
                _rid = next(_req_seq)
                _active_reqs[_rid] = {"ts": time.time(), "sock": self.connection, "freed": False}
            try:
                self._proxy("GET", client_ip, api_key, key_cfg, cfg)
            except Exception as e:
                log(f"❌ do_GET 未捕获异常: {type(e).__name__}: {e}")
                try:
                    self._send_error(500, "internal_error", "服务器内部错误")
                except Exception:
                    pass
            finally:
                _drop_active_req(_rid)
            return

        self._send_error(404, "not_found", "Not Found")

    def do_POST(self):
        global active_concurrency
        self._auto_resolved = None  # 每个请求重置，避免 keep-alive 复用 handler 时残留上次的 auto 结果
        self._auto_tier_label = ""  # 同上：本次 auto 选择使用的请求分档（light/standard/deep）
        self._normalize_path()
        path = self.path.split("?", 1)[0]

        # DSH 派活走 POST /api/chat/stream（SSE）；同样必须在鉴权与 body 解析之前
        if self._proxy_dsh():
            return
        if self._proxy_florr():
            return

        if path.startswith("/api/admin/"):
            self._handle_admin("POST", path)
            return

        # 读取 body（带大小限制，防止超大请求导致 OOM）
        MAX_BODY = 50 * 1024 * 1024  # 50MB 上限
        content_length = int(self.headers.get("Content-Length", 0) or 0)
        if content_length > MAX_BODY:
            self._send_error(413, "payload_too_large",
                             f"请求体过大 ({content_length} bytes)，上限 {MAX_BODY // 1024 // 1024}MB")
            return
        try:
            body_bytes = self.rfile.read(content_length) if content_length > 0 else b""
        except (ConnectionError, TimeoutError) as e:
            log(f"⚠️ 读取请求体失败: {e}")
            return

        # 鉴权
        auth_err = self._authenticate()
        if auth_err:
            return
        api_key, key_cfg = auth_result_ok
        cfg = _cfg
        # 这条 key 的调度优先级（只来自配置）。后面两处排队都用它：
        #   ① 全局并发槽（短窗口：槽满时 VIP 可以等一个空位，而不是立刻 429）；
        #   ② 泳道队列（长窗口：VIP 排到队首，资源一空出来先给它）。
        _prio = _key_priority(key_cfg)

        # 解析请求体（容错 BOM 和空白）
        try:
            req = json.loads(body_bytes.decode("utf-8").lstrip("\ufeff").strip()) if body_bytes else {}
        except Exception:
            self._send_error(400, "bad_request", "无效的 JSON 请求体")
            return

        model = req.get("model", "")

        # 急需标记（实时场景）：只认调用方显式打标，不根据 max_tokens 猜——
        # 猜错会悄悄改变所有短请求的路由。标了才启用 latency 主导的权重档。
        # body 里的私有字段在这里剥离，后续所有转发路径都用干净的 req。
        self._auto_urgent = _req_urgent_mark(self.headers, req)
        self._auto_cache_hint = None        # 每条请求重置：同连接复用 handler，别串味
        self._auto_warm = None
        # 负载画像用的三个一次性状态（同连接复用 handler，必须每请求重置）
        self._auto_dec = None               # auto 决策：{req_model, picked, host, why, ...}
        self._t_hdr = None                  # 上游响应头到手时刻（含排队 + 上游 prefill）
        self._t_first = None                # 流式首字节时刻（≈ TTFT）
        self._resp_status = None            # 每请求重置：handler 复用会把上一条的 200 串进来
        if self._auto_urgent:
            _strip_urgent_fields(req)
            if body_bytes:
                body_bytes = json.dumps(req, ensure_ascii=False).encode("utf-8")

        # 模型别名解析：短名 → 真实 ID（必须在存在性检查和白名单之前）
        if model and model in MODEL_ALIASES:
            model = MODEL_ALIASES[model]
            req["model"] = model
            body_bytes = json.dumps(req, ensure_ascii=False).encode("utf-8")

        # 兼容"完整 URL"模式：POST 到 /v1 或 / 且请求体像聊天/完成请求时自动路由
        if path in ("/", "/v1"):
            if "messages" in req:
                path = "/v1/chat/completions"
                self.path = path + ("?" + self.path.split("?", 1)[1] if "?" in self.path else "")
            elif "prompt" in req:
                path = "/v1/completions"
                self.path = path + ("?" + self.path.split("?", 1)[1] if "?" in self.path else "")

        # ---- 泳道池虚拟模型：把上下文分派到空闲的模型上 ----
        # 解析必须在白名单/存在性检查之前：`pool` 不是真模型名。
        # 这里只**定型**（是不是泳道请求、上下文是谁），真正的取泳道放在额度检查之后，
        # 因为排队可能要等几十秒，不该在排队前就把额度/并发账算掉。
        _lane_hint = (self.headers.get("X-TG-Lane") or "").strip()
        _pool_req = bool(model == LANE_POOL_MODEL or _lane_hint) and LANE_POOL.enabled
        _lane_ctx = ""
        if model == LANE_POOL_MODEL and not LANE_POOL.enabled:
            self._send_error(503, "lane_pool_disabled",
                             f"模型 '{LANE_POOL_MODEL}' 是泳道池虚拟模型，但网关没配 TG_LANES。"
                             f"示例：TG_LANES='flash=qwen3.8-flash-next|100|1,light=gemma4-9b|10|1'")
            return
        if _pool_req:
            _lane_ctx = _lane_context_key(self.headers, req)

        # ---- auto 虚拟模型：从本地可用模型池自动分配 ----
        # 必须在白名单/存在性检查之前解析成真实模型名：后续上下文窗口、图片过滤、
        # 上游路由、用量记录全部按真实模型处理，行为与直接指定该模型完全一致。
        # deny_models 中显式写入 auto 视为禁用：此时不解析，落到后面的白名单检查返回 403。
        _auto_denied = AUTO_MODEL_NAME in (cfg["global"].get("deny_models", []) or [])
        if AUTO_ENABLED and model == AUTO_MODEL_NAME and not _auto_denied:
            picked, picked_host, why = self._auto_pick_model(path, req, cfg)
            if not picked:
                self._send_error(503, "auto_no_candidate",
                                 f"auto 暂无可分配模型（{why}）。请确认上游已加载模型，"
                                 f"或检查 allow_models / deny_models / TG_AUTO_EXCLUDE。")
                return
            self._auto_resolved = picked
            model = picked
            req["model"] = picked
            body_bytes = json.dumps(req, ensure_ascii=False).encode("utf-8")
            log(f"🎲 auto → {picked} @ {picked_host}（{why}）→ {self._real_ip()}")
            self._auto_dec = _auto_decision(AUTO_MODEL_NAME, picked, picked_host, why)

        # 模型白名单（auto 的候选池已在 _auto_candidates 内按 allow/deny 过滤，此处跳过重复校验）
        # 泳道池请求同样跳过：真实模型由泳道配置决定，白名单在配置侧把关。
        if model and not self._auto_resolved and not _pool_req and not self._check_model_allowed(model, cfg):
            self._send_error(403, "model_not_allowed", f"模型 '{model}' 不在白名单中")
            return

        # 模型存在性预检查（避免 Ollama 返回不明确的 404）
        if model and not _pool_req and not self._ollama_model_exists(model):
            # 可用列表要排除熔断中的模型：否则会出现"模型 X 不存在，可用模型: X, Y"
            # 这种自相矛盾的话（X 仍在 /api/tags 里，但已判定加载不了）。
            ollama_models, rapid_models = self._refresh_model_caches()
            avail = sorted(set(ollama_models) | set(rapid_models.keys())
                           | {m for m, _ in LANE_POOL.model_hosts()})
            avail = [m for m in avail if not self._is_model_bad(m)]
            available = ", ".join(avail) or "无"
            if self._is_model_bad(model):
                ttl = _env_num("TG_BAD_MODEL_TTL", 120, minimum=0)
                self._send_error(404, "model_unavailable",
                                 f"模型 '{model}' 暂不可用（上游加载失败，已熔断 {ttl}s 后自动重试）。"
                                 f"可用模型: {available}")
            else:
                self._send_error(404, "model_not_found",
                                 f"模型 '{model}' 不存在。可用模型: {available}")
            return

        # 工具能力预检查：已知不支持 tools 的模型（如 qwen2.5vl:3b）不必再浪费一次上游往返，
        # 也不该让客户端收到带 registry 路径的原始 400。auto 已在上面的候选池里过滤过。
        if (model and not self._auto_resolved and not _pool_req and self._auto_req_has_tools(req)
                and self._auto_supports_tools(model, self._resolve_upstream(model, path)) is False):
            self._send_error(400, "model_no_tools",
                             f"模型 '{model}' 不支持工具调用（tools）。"
                             f"请改用支持 tools 的模型（选 auto 时网关会自动挑），"
                             f"或把该模型加入 deny_models / TG_AUTO_EXCLUDE。")
            return

        # 估算 tokens (prompt_tokens + max_tokens) 用于额度预检查
        est = 1000
        try:
            est = req.get("max_tokens", 1024)
            msgs = req.get("messages", [])
            prompt_est = sum(len(m.get("content", "")) // 4 + 1 for m in msgs)
            est += prompt_est
        except Exception:
            pass

        # QPS 检查
        if key_cfg.get("rate_limited", True):
            if not check_qps(api_key, key_cfg.get("qps", DEFAULT_QPS)):
                self._send_error(429, "rate_limit_exceeded",
                                 f"请求过于频繁，QPS 限制: {key_cfg.get('qps', DEFAULT_QPS)}/秒")
                return

        # 额度检查
        ok, reason = tracker.check_quota(api_key, key_cfg, est)
        if not ok:
            self._send_error(429, "quota_exceeded", reason)
            return

        # ---- 取泳道（一个模型一个上下文；全忙则在此排队）----
        # 位置很关键：在**额度检查之后、并发槽位之前**。放在前面会让排队中的请求先吃掉
        # 额度（还没跑就记账），放在后面会让排队中的请求长期占着 max_concurrency 槽，
        # 第 4 个上下文就被 429 挡掉 —— 而需求正是"排队等空闲模型"，不是拒绝。
        _pool_lane = None
        if _pool_req:
            if _lane_hint and _lane_hint not in LANE_POOL._by_name:
                self._send_error(400, "lane_unknown",
                                 f"没有名为 '{_lane_hint}' 的泳道。现有："
                                 f"{', '.join(l['name'] for l in LANE_POOL._lanes)}")
                return
            try:
                # est_tokens 用**生成长度**而不是 prompt+max：spb 是"每个生成 token 的
                # 秒数"，把 prompt tokens 也算进去会把一单的预计时长放大十几倍，
                # 队列预测随之失真（实测表现为"明明该等快模型，却跑去慢模型"）。
                _gen_est = int(req.get("max_tokens") or req.get("max_completion_tokens") or 512)
                _pool_lane, _lane_wait = LANE_POOL.acquire(_lane_ctx, lane=_lane_hint,
                                                           est_tokens=_gen_est,
                                                           priority=_prio)
            except LaneQueueFull as e:
                self._send_error(429, "lane_queue_full", str(e))
                return
            except LaneTimeout as e:
                self._send_error(429, "lane_wait_timeout", str(e))
                return
            self._lane = _pool_lane
            self._lane_ctx_key = _lane_ctx
            self._lane_wait_s = _lane_wait
            self._lane_t0 = time.time()
            # 加入时的并发档位（1=独占独占档，2=与另一单共享上游）：归还时要按这一档
            # 记速度画像，否则合批/排队带来的单请求变慢会被算进"单请求速度"里。
            self._lane_conc = LANE_POOL.admit_conc()
            model = _pool_lane["model"]
            req["model"] = model
            body_bytes = json.dumps(req, ensure_ascii=False).encode("utf-8")
            log(f"🚦 泳道 {_pool_lane['name']} ← {_lane_ctx}"
                f"{' ×%d' % self._lane_conc if self._lane_conc > 1 else ''}"
                f"{' p%d' % _prio if _prio else ''}"
                f"{'（等 %.2fs）' % _lane_wait if _lane_wait > 0.05 else ''} → {model}")

        # 并发检查（优先级在这里起作用：VIP 槽满时有界等待，普通请求仍快速 429）
        _slot_ok, _slot_how, _slot_wait = _acquire_conc_slot(_prio, KEY_PRIO_SLOT_WAIT_S)
        if not _slot_ok:
            # 先把泳道还回去：等槽位的这段时间它一直被占着，超时后必须释放
            self._release_lane()
            if _slot_how == "timeout":
                self._send_error(429, "priority_wait_timeout",
                                 f"高优先级请求等待并发槽超过 {KEY_PRIO_SLOT_WAIT_S:g}s"
                                 f"（并发上限 {_conc_limit()}）")
            else:
                self._send_error(429, "too_many_requests", "服务器忙，请稍后再试")
            return
        with state_lock:
            _rid = next(_req_seq)
            _active_reqs[_rid] = {"ts": time.time(), "sock": self.connection, "freed": False}
        if _slot_wait > 0.05:
            log(f"⏳ 优先级 {_prio} 等并发槽 {_slot_wait:.2f}s 后拿到"
                f"（{active_concurrency}/{_conc_limit()}）")

        client_ip = self._real_ip()
        # 记录该模型在飞请求数：auto 的 least-busy 策略据此判断哪个模型繁忙
        _inflight_model = model
        model_inflight_inc(_inflight_model)
        self._inflight_model = _inflight_model
        self._inflight_released = False
        _lane_err = False
        try:
            self._proxy_serialized("POST", client_ip, api_key, key_cfg, cfg,
                                   body_bytes=body_bytes, original_req=req, model=model,
                                   upstream_host=(_pool_lane or {}).get("host", ""))
        except Exception as e:
            # 兜底：所有未预期异常都不应让并发计数泄漏
            # 记录完整堆栈：仅打 type+message 时（如 KeyError: 'max_tokens'）无法定位到行号，
            # 曾因此多花一轮排查。堆栈只写本地日志，不返回给客户端。
            log(f"❌ do_POST 未捕获异常: {type(e).__name__}: {e}\n"
                f"{traceback.format_exc()}")
            _lane_err = True
            try:
                self._send_error(500, "internal_error", "服务器内部错误")
            except Exception:
                pass
        finally:
            # 泳道必须先还回去：漏还等于这个模型永久消失，比丢一个请求严重得多。
            self._release_lane(error=_lane_err or (getattr(self, "_resp_status", 0) or 0) >= 500)
            # _proxy 通常已经在上游读完时释放过；这里只兜底真正漏掉的情况
            if not getattr(self, "_inflight_released", False):
                model_inflight_dec(_inflight_model)
            # 释放槽位；reaper 若已因"客户端走了"提前回收过，这里就不要再减
            _drop_active_req(_rid)

    def _release_lane(self, error: bool = False):
        """归还泳道（幂等：多次调用只生效一次）。"""
        lane = getattr(self, "_lane", None)
        if lane is None:
            return
        self._lane = None
        try:
            # tokens/elapsed 用于更新该泳道的速度画像（决定以后"在谁那儿先做完"）；
            # conc 让画像分档记（1 档 vs 合批档），也是自动降档的输入。
            LANE_POOL.release(lane, error=bool(error),
                              tokens=int(getattr(self, "_lane_ct", 0) or 0),
                              elapsed=max(0.0, time.time() - getattr(self, "_lane_t0", time.time())),
                              conc=int(getattr(self, "_lane_conc", 0) or 0))
        except Exception as e:      # 归还路径绝不抛：抛了会盖住真正的错误
            log(f"⚠️ 泳道归还失败 {lane.get('name')}: {type(e).__name__}: {e}")

    def do_PUT(self):
        self._normalize_path()
        if self.path.startswith("/api/admin/"):
            self._handle_admin("PUT", self.path.split("?", 1)[0])
        else:
            self._send_error(404, "not_found", "Not Found")

    def do_DELETE(self):
        self._normalize_path()
        if self.path.startswith("/api/admin/"):
            self._handle_admin("DELETE", self.path.split("?", 1)[0])
        else:
            self._send_error(404, "not_found", "Not Found")

    # ---- 鉴权 ----
    def _authenticate(self) -> Optional[str]:
        """设置 auth_result_ok 或返回错误响应"""
        global auth_result_ok
        api_key = self._extract_api_key()
        if not api_key:
            self._send_error(401, "invalid_api_key",
                "缺少 API Key。请在 Authorization: Bearer YOUR_KEY 请求头中提供。")
            return "err"
        cfg = _cfg
        key_cfg = cfg["keys"].get(api_key)
        if not key_cfg:
            self._send_error(401, "invalid_api_key", "无效的 API Key")
            return "err"
        if not key_cfg.get("active", True):
            self._send_error(403, "api_key_disabled", "该 API Key 已被停用")
            return "err"
        auth_result_ok = (api_key, key_cfg)
        return None

    # ---- 代理转发 ----
    # 客户端断开类异常：捕获后静默退出，避免污染日志和堆栈
    _CLIENT_GONE_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)

    def _proxy_serialized(self, method: str, client_ip: str, api_key: str,
                          key_cfg: dict, cfg: dict, upstream_host: str = "", **kw):
        """把发往 Rapid-MLX(gmlx) 的**生成**请求按需串行化。

        粒度：**只串行带投机解码（MTP）的上游模型**。缺陷在 speculative 的 mid-flight
        注入路径上：当一个请求正在 decode、另一个被塞进同一 batch 时，draft 张量宽度与
        目标 batch 不符，整批 ValueError（两个并发请求 100% 双双 500）。
        **不带投机的模型走不到那段代码** —— 实测 gemma4-9B / qwen3.8-27B 同模型 4 并发
        ×4 轮，输出与串行基准逐字节一致、0 错误，且 n=4 时吞吐 216 / 53 tok/s（1.99x / 1.65x）。
        不同上游模型各有自己的 BatchGenerator，本来就互不干扰。
        锁键的取法见 _mlx_lock_key；`TG_MLX_SERIAL_MODE=model` 可回退到"每模型都串行"，
        `=host` 回退到最早的全 host 串行。

        排队纪律：等待者是 `_PrioSerialGate`（见其文档），按 API key 的 priority 插队，
        判定点仍只有 `_prio_turn` 一处，让路窗口 LANE_PRIO_HOLD_S 过后恢复先来后到。
        这条很重要 —— `auto` 解析出真实模型后不走 LanePool，并发槽（默认 10）通常也
        不满，所以**这条锁是 VIP 与普通请求唯一的相遇点**：它是裸 Semaphore 的时候，
        Alex 的 priority=100 在 dsh 主路径上完完全全是空转。
        """
        path = self.path.split("?", 1)[0]
        is_gen = path.startswith("/v1/chat") or path.startswith("/v1/completions")
        model = kw.get("model", "")
        # 泳道池会把上游 host 显式传进来（同 host 多模型时也能指定），否则按模型名解析
        host = upstream_host or self._resolve_upstream(model, self.path)
        if not (is_gen and MLX_SERIAL and host in RAPID_MLX_HOSTS):
            return self._proxy(method, client_ip, api_key, key_cfg, cfg,
                               upstream_host=host, **kw)
        # 键的粒度见 _mlx_lock_key；空串 = 该上游模型不带投机解码，可以安全并发
        lock_key = _mlx_lock_key(host, model)
        if not lock_key:
            return self._proxy(method, client_ip, api_key, key_cfg, cfg,
                               upstream_host=host, **kw)
        # 优先级：与泳道队列/并发槽同一个来源（key 配置的 priority），也同一个判定点
        # （_prio_turn）。这条锁是 auto → gmlx 带投机模型的必经之路，之前不给优先级，
        # 于是 VIP 的插队在 dsh 主路径上是空转的。
        prio = _key_priority(key_cfg)
        gate = _mlx_gate_for(lock_key)
        t0 = time.time()
        got, _how, _wait, _skipped = gate.acquire_ex(priority=prio, timeout=MLX_SERIAL_WAIT)
        _wait = time.time() - t0          # 只记"等锁"的时长，不含生成耗时
        if not got:
            log(f"⏳ {lock_key} 串行队列等待 {MLX_SERIAL_WAIT}s 仍未空出，拒绝本次请求")
            self._send_error(
                429, "too_many_requests",
                f"上游模型正在处理其他请求，排队超过 {MLX_SERIAL_WAIT:g}s，请重试")
            return
        if _skipped:
            log(f"⏩ 优先级 {prio} 插队拿到串行锁 {lock_key}"
                f"（等 {_wait:.2f}s，跳过 {_skipped} 个等待者）")
        try:
            return self._proxy(method, client_ip, api_key, key_cfg, cfg,
                               upstream_host=host, **kw)
        finally:
            gate.release()
            if _wait > 1.0:
                log(f"⏳ {lock_key} 串行排队 {_wait:.1f}s 后放行")

    def _proxy(self, method: str, client_ip: str, api_key: str, key_cfg: dict, cfg: dict,
               body_bytes: bytes = b"", original_req: dict = None, model: str = "",
               upstream_host: str = ""):

        upstream_host = upstream_host or self._resolve_upstream(model, self.path)
        url = f"{upstream_host}{self.path}"
        stream = bool(original_req and original_req.get("stream", False)) if original_req else False
        _up_attempts = 0    # 上游连接尝试总数（模型降级 × 每轮连接重试）；0 = 未走到上游
        _reasoning_retry = False  # 推理空正文重发过（reasoning 预算耗尽兜底）

        # ========= 流式请求索取 usage（配额记账精度，默认关闭） =========
        # Ollama / llama-server / mlx_vlm 的 SSE 默认**不带 usage**，网关只能估算；而旧的
        # 估算是「原始字节 // 3」，把 SSE 每帧约 230 字节的 `data: {...}` 框架也算进去：
        # 实测一个真实 64 token 的流式回复被记成 4,389 token（约 68 倍），配额被吃光。
        # 估算本身已改为按增量文本字符折算（见下方解析段），这条注入是"要精确值"的开关。
        #
        # 为什么默认关闭：索取 usage 后上游会在 [DONE] 前多发一个 `choices: []` 的帧，
        # 这是 OpenAI 的标准行为，但**手写** SSE 解析器常写成 `chunk["choices"][0]`，
        # 遇到空数组会崩。网关自己转发的是字节流、不重写分片，无法只对该帧做过滤，
        # 所以不把这个行为默认强加给客户端。确认客户端能耐受时再开：TG_STREAM_INCLUDE_USAGE=1。
        _want_usage = os.environ.get("TG_STREAM_INCLUDE_USAGE", "0") not in ("0", "false", "no", "off")
        if (_want_usage and stream and original_req is not None
                and self.path.startswith("/v1/chat") and "stream_options" not in original_req):
            original_req["stream_options"] = {"include_usage": True}
            body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")

        # ========= Rapid-MLX 图片过滤（纯文本模型不支持多模态） =========
        if upstream_host in RAPID_MLX_HOSTS and upstream_host not in RAPID_MLX_VLM_HOSTS and original_req and self.path.startswith("/v1/chat"):
            _msgs = original_req.get("messages", [])
            _stripped = False
            for _msg in _msgs:
                _content = _msg.get("content")
                if isinstance(_content, list):
                    _filtered = []
                    for _part in _content:
                        if isinstance(_part, dict) and _part.get("type") in ("image_url", "image", "input_image"):
                            _stripped = True
                            continue
                        _filtered.append(_part)
                    _msg["content"] = _filtered
            if _stripped:
                original_req.pop("images", None)
                original_req.pop("image", None)
                body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")
                log(f"🖼️  已过滤图片请求（{model} 不支持多模态）→ 来自:{client_ip}")

        # ========= 按模型的缺省请求体字段（TG_MODEL_EXTRA） =========
        # 只补客户端没给的字段；客户端显式设了就一律不动。
        if original_req is not None and self.path.startswith("/v1/chat"):
            _added = _apply_model_extra(original_req, model)
            if _added:
                body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")
                log(f"🎛️  补默认请求字段 {_added} → {model}")

        # ========= 输出预算下限（Ollama 等非 Rapid-MLX 上游） =========
        # 下方"Context Window 自动截断降级"整块嵌在 `upstream_host in RAPID_MLX_HOSTS`
        # 里，所以 Ollama 侧原本**完全没有** max_tokens 下限：gemma4 这类会"思考"的模型
        # 先把预算烧在思维链上，预算耗尽时 content 为空、finish_reason=length，
        # 客户端只看到一条空回复。这不是理论风险，已实测复现：
        #   max_tokens=64  → content 0 字符 / reasoning 233 字符 / completion_tokens=64
        #   max_tokens=192 → 同样为空；4096 时 reasoning 可到 1960 字符才出正文
        # 且 gemma4 是否触发思维链是概率性的（同一句提示另一次直接 34 token 出结果），
        # 所以下限只能降低概率，真正兜底的是后面的"推理模型空正文修复"。
        # 注：gemma4 确实忽略 think / reasoning_effort（已实测），但 gpt-oss **认**
        # reasoning_effort（low 让同题从 300 token/3.35s 降到 119 token/1.51s），
        # 想压低它的思考量请用 TG_MODEL_EXTRA 显式配置，不要指望全局开关。
        if (original_req and self.path.startswith("/v1/chat")
                and upstream_host not in RAPID_MLX_HOSTS):
            try:
                _o_max_tokens = int(original_req.get("max_tokens") or 4096)
            except (TypeError, ValueError):
                _o_max_tokens = 4096
            _o_tools = bool(original_req.get("tools") or original_req.get("functions"))
            _o_img = self._auto_req_has_image(original_req)
            _o_floor = _min_max_tokens_for(False, False, _o_img, _o_tools)
            if _o_floor and _o_max_tokens < _o_floor:
                _o_why = "工具调用预算" if _o_tools else "文本输出下限"
                log(f"⬆️  提升 max_tokens: {_o_max_tokens} → {_o_floor} ({_o_why}) → {client_ip}")
                original_req["max_tokens"] = _o_floor
                body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")

        # ========= Context Window 自动截断降级 =========
        if upstream_host in RAPID_MLX_HOSTS and original_req and self.path.startswith("/v1/chat"):
            _cw = _MODEL_CONTEXT_WINDOWS.get(model, _MODEL_CONTEXT_WINDOWS.get("*", 262144))
            _msgs = original_req.get("messages", [])
            # 统一用局部变量 `_max_tokens` 表示"本次实际生效的输出上限"。
            # 早期版本在下述几处日志里直接读 original_req['max_tokens']，一旦客户端未传该
            # 字段（IDE 类客户端常见）且本轮又没有写过它，就会抛 KeyError: 'max_tokens'
            # ——表现为 500 internal_error。此处同时做类型兜底，避免字符串型值参与比较。
            try:
                _max_tokens = int(original_req.get("max_tokens") or 4096)
            except (TypeError, ValueError):
                _max_tokens = 4096
            # 强制最小 max_tokens，防止 dsh 等客户端发送过小的 max_tokens 导致回复被截断。
            # 决策统一收口在 _min_max_tokens_for()，两个上游分支共用同一套规则。
            # 本分支（Rapid-MLX）的结论是：带图 → 0（维持原语义）；
            # 纯文本 + 工具 → TG_MIN_MAX_TOKENS_TOOLS；纯文本无工具 → 0。
            _has_tools = bool(original_req.get("tools") or original_req.get("functions"))
            _MIN_MAX_TOKENS = _min_max_tokens_for(
                True,
                upstream_host in RAPID_MLX_VLM_HOSTS,
                self._auto_req_has_image(original_req),
                _has_tools,
            )
            if _MIN_MAX_TOKENS and _max_tokens < _MIN_MAX_TOKENS:
                _why = "工具调用预算" if _has_tools else "强制最小值"
                log(f"⬆️  提升 max_tokens: {_max_tokens} → {_MIN_MAX_TOKENS} ({_why}) → {client_ip}")
                original_req["max_tokens"] = _MIN_MAX_TOKENS
                _max_tokens = _MIN_MAX_TOKENS
                body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")
            # 裁剪决策统一收口在 _fit_messages_to_budget()（模块级，可单测）：
            # 先按轮删历史，实在装不下才压输出预算。这里只负责改请求 + 打日志。
            # 工具表是每轮都发的固定开销，必须先从预算里扣掉，否则上限只约束 messages。
            _tool_tokens = 0
            if _CTX_COUNT_TOOLS:
                _tool_tokens = _est_tools_tokens(
                    original_req.get("tools") or original_req.get("functions")
                )
            _fit = _fit_messages_to_budget(
                _msgs, _cw, _max_tokens, _MIN_MAX_TOKENS or 0, safety=4096,
                target_ratio=_CTX_TRUNC_TARGET, tool_tokens=_tool_tokens,
            )
            _prompt_tokens = _fit["prompt_tokens"]
            # 日志统一带上 msgs/tools 拆分：以后核对"上限是否生效"时，
            # 直接看 prompt~X + tools~Y 是否落在 _cw 之内，不用再翻上游日志。
            _split = (f"msgs~{_prompt_tokens}+tools~{_fit['tool_tokens']}"
                      f"={_prompt_tokens + _fit['tool_tokens']}/{_cw}")
            if _fit["max_tokens"] != _max_tokens:
                _max_tokens = _fit["max_tokens"]
                original_req["max_tokens"] = _max_tokens
            if _fit["truncated"]:
                body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")
                if _fit["dropped_turns"]:
                    log(f"✂️  截短历史消息：删 {_fit['dropped_turns']} 轮 → {_split}, "
                        f"max_tokens={_max_tokens} → {client_ip}")
                    original_req["messages"] = _msgs
                if _fit["squeezed"]:
                    log(f"⚠️  历史已删无可删仍超限，压输出预算 → max_tokens={_max_tokens} "
                        f"({_split}) → {client_ip}")


        # ========= Rapid-MLX 半熔断延迟 =========
        # 如果上游是 Rapid-MLX 且连续 OOM 达到阈值，先延迟几秒给服务喘息
        _circuit_delay = 0.0
        if upstream_host in RAPID_MLX_HOSTS:
            with _mlx_circuit_lock:
                count = _mlx_oom_count.get(upstream_host, 0)
                last_ts = _mlx_last_oom_ts.get(upstream_host, 0)
                if count >= MLX_CIRCUIT_THRESHOLD and (time.time() - last_ts) < 120:
                    # 半熔断状态：延迟随错误次数递增（最多 1.5s）
                    _circuit_delay = min(MLX_CIRCUIT_DELAY_BASE * (count - MLX_CIRCUIT_THRESHOLD + 1), 1.5)
                    log(f"⚡ Rapid-MLX 半熔断（连续 {count} 次 OOM），延迟 {_circuit_delay:.1f}s")
                    time.sleep(_circuit_delay)

        # 构造上游请求（去掉可能的 Authorization header）
        upstream_headers = {}
        for h in ("Content-Type", "Accept", "Accept-Encoding"):
            v = self.headers.get(h)
            if v:
                upstream_headers[h] = v
        upstream_headers["X-Forwarded-For"] = client_ip
        upstream_headers["X-Forwarded-Proto"] = "http"

        # VLM 上游需要 Authorization
        if upstream_host in RAPID_MLX_VLM_HOSTS:
            upstream_headers["Authorization"] = f"Bearer {MLX_VLM_API_KEY}"

        # 超时语义：TG_READ_TIMEOUT 是**单次静默上限**，不是整段耗时上限。
        # 5 万 token 上下文的预填充本身就要 100~150s，旧版把 240s 当整段上限，
        # 时间一到就砍连接，客户端只看到"用户已取消"（连接被截断）。
        # 现在它同时作用于两处：等上游响应头、以及每次读取响应体（阻塞读的内部计时）。
        # 注意：http.client 的响应对象在**一次 socket 超时后不可复用**
        # （报 "cannot read from timed out object"），所以不能把读切成小段轮询，
        # 一旦超时只能整条放弃——这也正是这里必须给足预算的原因。
        # 多模态（带图）请求单独用更短的 TG_VLM_READ_TIMEOUT：视觉决策正常 10~30s 就回。
        connect_timeout = _env_num("TG_CONNECT_TIMEOUT", 10, minimum=1)
        read_timeout = _env_num("TG_READ_TIMEOUT", 900, minimum=1)
        _req_has_image = False
        if isinstance(original_req, dict):
            for _m in original_req.get("messages", []) or []:
                _c = _m.get("content") if isinstance(_m, dict) else None
                if isinstance(_c, list) and any(
                    isinstance(_p, dict) and _p.get("type") in ("image_url", "image", "input_image")
                    for _p in _c
                ):
                    _req_has_image = True
                    break
            if not _req_has_image and (original_req.get("images") or original_req.get("image")):
                _req_has_image = True
        if _req_has_image:
            read_timeout = _env_num("TG_VLM_READ_TIMEOUT", 120, minimum=1)

        t0 = time.time()
        resp = None
        last_exc = None
        _err_body = b""

        # ---- auto 模型可用性降级 ----
        # `/api/tags` 只说明 manifest 在不在，不代表权重能加载（被删/损坏/拉取中断都算）。
        # auto 选中的模型一旦在上游被判定不可用，这里自动换下一个候选重试，
        # 而不是把上游的 404 原样打回客户端 —— 那会让"池子里还有别的可用模型"
        # 这件事完全失效，用户侧看起来就是"模型没了，网关也跟着废了"。
        # 显式点名某个模型的请求**不降级**：用户要的就是它，拿不到应当明确报错。
        _max_switch = _env_num("TG_AUTO_MODEL_FALLBACK", 2, minimum=0)
        _switched = 0

        def _looks_model_unavailable(code: int, text: str) -> bool:
            """上游错误是否属于"模型本身不可用"（而非参数错/内容错）。"""
            if code not in (400, 404, 422, 500):
                return False
            t = (text or "").lower()
            if not t:
                return code == 404
            for kw in ("not found", "no such model", "not exist", "unknown model",
                       "failed to load", "unable to load", "model not loaded",
                       "does not exist", "error loading model"):
                if kw in t:
                    return True
            return False

        _req_has_tools = bool(isinstance(original_req, dict)
                              and (original_req.get("tools") or original_req.get("functions")))

        def _looks_tools_unsupported(code: int, text: str) -> bool:
            """上游是否在说"这个模型不支持 tools"。

            与"模型不可用"必须分开处理：模型本身是好的，只是没有工具调用能力，
            把它写进熔断表会让普通对话也跟着被拒 120 秒。
            """
            if code not in (400, 422):
                return False
            t = (text or "").lower()
            if "tool" not in t:
                return False
            return ("not support" in t) or ("unsupported" in t) or ("cannot use tool" in t)

        # 维护窗口：正在重启/预热的后端会拒绝连接。与其立刻回 502 让客户端以为坏了，
        # 不如把这段时间等过去再发请求（上限 TG_RESTART_WAIT_S，默认 60s）。
        # 只在"有人正在动后端"时才等，正常故障（真崩了）不等，避免把故障拖成超时。
        if upstream_host in RAPID_MLX_HOSTS and _restart_in_progress():
            _wait_cap = _env_num("TG_RESTART_WAIT_S", 60, minimum=0)
            _wait_t0 = time.time()
            if _wait_backend_ready(upstream_host, _wait_cap):
                log(f"🛠️ 后端重启窗口内等待 {time.time() - _wait_t0:.1f}s 后继续 | 来自:{client_ip}")
            else:
                log(f"⚠️ 后端重启窗口等待 {_wait_cap}s 仍未就绪 | {upstream_host} | 来自:{client_ip}")

        while True:
            resp = None
            last_exc = None
            _err_body = b""
            # 上游重试：对连接类错误重试 1 次（Ollama 偶发抖动）
            for attempt in range(2):
                try:
                    req = urllib.request.Request(url, data=body_bytes or None, method=method, headers=upstream_headers)
                    resp = urllib.request.urlopen(req, timeout=read_timeout)
                    self._t_hdr = time.time()   # 响应头到手：= 网关排队 + 上游 prefill
                    break
                except urllib.error.HTTPError as e:
                    # HTTP 错误（如 404/500）不重试，但要留住响应体：
                    # 判断"模型不可用"和最终透传都要用它，而 HTTPError 的流只能读一次。
                    last_exc = e
                    try:
                        _err_body = e.read() or b""
                    except Exception:
                        _err_body = b""
                    break
                except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
                    last_exc = e
                    # 超时 ≠ 连接抖动：重试只会把已经等过的预算再翻一倍，
                    # 5 万 token 的生成也没必要跑两遍。直接判定超时。
                    if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                        break
                    if attempt == 0 and resp is None:
                        # 首次连接失败：指数退避 + full jitter 后重试一次。
                        # 与旧的固定 1s 上界一致，但把重发时刻散布开，避免重试风暴。
                        _delay = _retry_backoff_delay(attempt)
                        log(f"⚠️ 上游连接失败，{_delay:.2f}s 后重试（退避+抖动）: {e}")
                        time.sleep(_delay)
                        continue
                    break

            _up_attempts += attempt + 1   # 连接重试可见性：本轮实际尝试数（成功/HTTP错/超时都会走这）

            if resp is not None:
                # 成功一次即解除熔断（同一模型下次还能被选）
                self._mark_model_good(model)
                break

            _is_http = isinstance(last_exc, urllib.error.HTTPError)
            _err_text = _err_body.decode("utf-8", errors="replace")
            _tools_unsup = _is_http and _req_has_tools and _looks_tools_unsupported(last_exc.code, _err_text)
            _unavail = _is_http and _looks_model_unavailable(last_exc.code, _err_text)
            if ((_unavail or _tools_unsup) and self._auto_resolved and _switched < _max_switch):
                # 两条路径的记账方式不同：不可用→熔断；不支持 tools→只记能力边界
                if _tools_unsup:
                    self._mark_model_no_tools(model)
                else:
                    self._mark_model_bad(model, f"HTTP {last_exc.code}")
                _nm, _nh, _nwhy = self._auto_pick_model(self.path, original_req or {}, cfg)
                if _nm and _nm != model:
                    _why_switch = "不支持 tools" if _tools_unsup else "不可用"
                    log(f"🔁 auto 降级：{model} {_why_switch} → 换 {_nm} @ {_nh}（{_nwhy}）")
                    self._auto_dec = _auto_decision(AUTO_MODEL_NAME, _nm, _nh, _nwhy)
                    if self._auto_dec is not None:
                        self._auto_dec["switched_from"] = model
                        self._auto_dec["switch_reason"] = _why_switch
                    model = _nm
                    self._auto_resolved = _nm
                    if isinstance(original_req, dict):
                        original_req["model"] = _nm
                        body_bytes = json.dumps(original_req, ensure_ascii=False).encode("utf-8")
                    upstream_host = _nh
                    url = f"{upstream_host}{self.path}"
                    upstream_headers = {}
                    for h in ("Content-Type", "Accept", "Accept-Encoding"):
                        v = self.headers.get(h)
                        if v:
                            upstream_headers[h] = v
                    upstream_headers["X-Forwarded-For"] = client_ip
                    upstream_headers["X-Forwarded-Proto"] = "http"
                    if upstream_host in RAPID_MLX_VLM_HOSTS:
                        upstream_headers["Authorization"] = f"Bearer {MLX_VLM_API_KEY}"
                    _switched += 1
                    continue
            break

        # 处理连接失败（重试后仍失败）
        if resp is None:
            elapsed = time.time() - t0
            if isinstance(last_exc, urllib.error.HTTPError):
                e = last_exc
                # 响应体已在上面读取并缓存（HTTPError 的流只能读一次）
                err_body = _err_body
                if _req_has_tools and _looks_tools_unsupported(
                        e.code, err_body.decode("utf-8", errors="replace")):
                    # 上游原话带 `registry.ollama.ai/library/...` 前缀，客户端只会把它当成
                    # 莫名其妙的 400 弹出来。换成人能看懂的原因 + 可执行的处置建议。
                    self._mark_model_no_tools(model)
                    log(f"🧰 上游拒绝工具调用：{model} 不支持 tools | 来自:{client_ip}")
                    try:
                        self._send_error(
                            400, "model_no_tools",
                            f"模型 '{model}' 不支持工具调用（tools）。"
                            f"请改用支持 tools 的模型（选 auto 时网关会自动挑），"
                            f"或把该模型加入 deny_models / TG_AUTO_EXCLUDE。")
                    except self._CLIENT_GONE_ERRORS:
                        pass
                    return
                try:
                    self.send_response(e.code)
                    for k, v in e.headers.items():
                        kl = k.lower()
                        if kl in ("content-length", "transfer-encoding", "connection"):
                            continue
                        self.send_header(k, v)
                    self._cors()
                    self.end_headers()
                    if err_body:
                        self.wfile.write(err_body)
                except self._CLIENT_GONE_ERRORS:
                    pass  # 客户端已断开
                err_preview = err_body.decode("utf-8", errors="replace")[:300] if err_body else ""
                # 确定性故障（gmlx batch 残留）→ 网关层即时重启，避免串行锁被占死 300s+
                _err_full = err_body.decode("utf-8", errors="replace")
                if _looks_broadcast_wedge(_err_full):
                    _maybe_restart_gmlx_for_wedge(_err_full, upstream_host)
                log(f"⚠️ 上游 Ollama 错误 {e.code}: {e.reason} | 路径:{self.path} | 来自:{client_ip} | 响应:{err_preview}")
            else:
                _to = (isinstance(last_exc, TimeoutError)
                       or isinstance(getattr(last_exc, "reason", None), TimeoutError))
                if _to:
                    # 上游连响应头都没给：明确 504，别让客户端当成"自己取消的"
                    log(f"⏱️ 上游超时 {elapsed:.1f}s（静默预算 {read_timeout}s）"
                        f" | 路径:{self.path} | 来自:{client_ip}")
                    try:
                        self._send_error(
                            504, "upstream_timeout",
                            f"上游 {elapsed:.0f}s 未返回任何响应（静默预算 {read_timeout}s）；"
                            f"可重试，或改用更小的模型 / 更短的上下文")
                    except self._CLIENT_GONE_ERRORS:
                        pass
                    return
                # 文案必须指向**真实的上游**：以前这里写死 OLLAMA_HOST，于是最常见的
                # "gmlx 刚重启完、Ollama 一直好着"被报成"无法连接 Ollama (11434)"，
                # 所有人（包括排查的人）都会被带到错的方向去查 11434。
                _conn_reason = str(getattr(last_exc, "reason", "") or "")
                _refused = ("refused" in _conn_reason.lower()
                            or "ConnectionRefused" in _conn_reason)
                _is_mlx = upstream_host in RAPID_MLX_HOSTS
                _where = "推理后端 gmlx" if _is_mlx else "Ollama"
                log(f"❌ {_where} 连接失败 ({elapsed:.1f}s) @ {upstream_host}: {last_exc}")
                # gmlx 真崩了的兜底重启不在这里做：tg_watchdog.py 已经在盯端口，
                # 两边同时重启会互相打断。网关只负责把"维护窗口"和"真故障"区分开。
                if _is_mlx and _refused and _mem_guard_draining():
                    log("🧊 内存看门狗处于 drain（后端按策略停止），不代它重启")
                    try:
                        self._send_error(
                            503, "memory_guard",
                            f"内存保护中：看门狗已按策略停止 {upstream_host}，"
                            f"内存回落后自动恢复，请稍后重试")
                    except self._CLIENT_GONE_ERRORS:
                        pass
                    return
                if _is_mlx and _refused and _restart_in_progress():
                    log("🛠️ 重启窗口超时仍未就绪，按 503 告知（而非 502 故障）")
                    try:
                        self._send_error(
                            503, "backend_restarting",
                            f"推理后端正在重启/预热（{upstream_host}），请稍后重试")
                    except self._CLIENT_GONE_ERRORS:
                        pass
                    return
                try:
                    self._send_error(502, "bad_gateway",
                                     f"无法连接{_where} ({upstream_host}): {str(last_exc)}")
                except self._CLIENT_GONE_ERRORS:
                    pass
            return

        # socket 轮询：把大块阻塞读切成 poll_s 小段，用于实现"静默预算"和流式心跳。
        # 注意：这里刻意**不**改动已建立连接的 socket 超时。http.client 的响应对象
        # 一旦发生 socket 超时就会被标记为不可读，改造超时会让我们失去重试/继续读取的可能，
        # 因此读取策略是"一次阻塞读到数据或超时"，超时即整条放弃。
        _up_clen = resp.headers.get("Content-Length")

        # 成功连接，处理响应
        client_gone = False
        upstream_fault = ""          # 非空 = 上游读取失败，用于对外返回明确错误
        _timed_out = False           # True = 静默预算耗尽（504），否则按连接故障（502）
        response_data = bytearray()
        last_data_at = time.time()

        def _send_upstream_headers(content_length=None):
            self._resp_status = resp.status
            self.send_response(resp.status)
            # 透传响应头
            for k, v in resp.headers.items():
                kl = k.lower()
                if kl in ("content-length", "transfer-encoding", "connection"):
                    continue
                self.send_header(k, v)
            self._cors()

            # 用量头
            today = get_today()
            month = today[:7]
            used_d = tracker.daily[api_key].get(today, 0)
            used_m = tracker.monthly[api_key].get(month, 0)
            limit_d = key_cfg.get("daily_tokens", 0)
            limit_m = key_cfg.get("monthly_tokens", 0)
            self.send_header("X-Quota-Remaining-Daily",
                           str(max(0, limit_d - used_d) if limit_d else "unlimited"))
            self.send_header("X-Quota-Remaining-Monthly",
                           str(max(0, limit_m - used_m) if limit_m else "unlimited"))
            self.send_header("X-RateLimit-Limit", str(key_cfg.get("qps", DEFAULT_QPS)))
            # 回显这条 key 的调度优先级（0 也发，客户端据此确认自己没配错）
            self.send_header("X-TG-Priority", str(_key_priority(key_cfg)))
            # auto 命中时回传实际选中的模型，便于客户端确认与问题定位
            _auto_hit = getattr(self, "_auto_resolved", None)
            if _auto_hit:
                self.send_header("X-Gateway-Model", _auto_hit)
                _tier = getattr(self, "_auto_tier_label", "")
                if _tier:
                    self.send_header("X-Gateway-Auto-Tier", _tier)
            # 泳道池命中：告诉客户端这次落在哪条泳道、等了多久。客户端据此可以自己
            # 观测"上下文是否粘在同一模型上"，不必翻服务端日志。
            _lane_hit = getattr(self, "_lane", None)
            if _lane_hit:
                self.send_header("X-Gateway-Lane", str(_lane_hit.get("name", "")))
                self.send_header("X-Gateway-Model", str(_lane_hit.get("model", "")))
                self.send_header("X-Gateway-Lane-Wait",
                                 f"{getattr(self, '_lane_wait_s', 0.0):.2f}")
                self.send_header("X-Gateway-Context", str(getattr(self, "_lane_ctx_key", "")))
            # 推理空正文修复命中时回传实际生效的预算，便于客户端/日志侧对齐
            _rrm = getattr(self, "_reasoning_retry_mt", 0)
            if _rrm:
                self.send_header("X-Gateway-Reasoning-Retry", str(_rrm))
            # 非流式补 Content-Length：客户端可据此判断响应是否收全（截断会直接报错，
            # 而不是悄悄当成一次"被取消"的请求）
            if content_length is not None:
                self.send_header("Content-Length", str(content_length))
            self.end_headers()

        try:
            with resp:
                # 流式：头必须先发，客户端才能尽早拿到首个 token；
                # 非流式默认（TG_BUFFER_NONSTREAM=1）等读完再发：上游失败时才能给出
                # 真实的 5xx 和 Content-Length，而不是"截断的 200"。
                # 若某客户端对首字节延迟极敏感，可设 TG_BUFFER_NONSTREAM=0 退回旧行为。
                _buffer_ns = os.environ.get("TG_BUFFER_NONSTREAM", "1") not in ("0", "false", "no", "off")
                _early = stream or not _buffer_ns
                if _early:
                    _send_upstream_headers()
                    try:
                        self.wfile.flush()
                    except self._CLIENT_GONE_ERRORS:
                        client_gone = True

                # 读取响应（流式/早发头：边读边转发；缓冲模式：只累积）
                # 旁路监视客户端连接：主线程会阻塞在 resp.read() 里，无法自己发现断连。
                # 一旦客户端走了就立刻关上游 resp，让阻塞的 read 抛错返回、尽快放掉串行锁。
                _watch_stop = threading.Event()

                def _on_client_gone():
                    nonlocal client_gone
                    if client_gone:
                        return
                    client_gone = True
                    closed = _force_close_upstream(resp)
                    log(f"🛑 旁路探测到客户端已断开 → 主动关闭上游连接"
                        f"（FIN {'已发' if closed else '未确认'}，已收 "
                        f"{len(response_data)} bytes，用时 {time.time() - t0:.1f}s）")

                if _early:
                    _spawn_client_watch(self.connection, _on_client_gone, _watch_stop)

                # `resp.read(8192)` 会**阻塞到凑满 8192 字节或 EOF**。响应体不足 8 KiB 时
                # 第一次读就等到流结束，于是 _t_first ≈ 响应结束时刻，TTFT 被抹成总时长
                # （实测 927 条账本里 96 条流式请求因此算不出首字时间）。
                # read1 只要求"至少 1 字节"，既拿到真首块，也降低向客户端转发的粒度延迟。
                _read_some = getattr(resp, "read1", None) or resp.read

                while not client_gone:
                    try:
                        chunk = _read_some(8192)
                    except (TimeoutError, ConnectionError, OSError,
                            http.client.HTTPException) as e:
                        silent = time.time() - last_data_at
                        if isinstance(e, TimeoutError):
                            _timed_out = True
                            upstream_fault = (f"上游 {silent:.0f}s 无新数据"
                                              f"（静默预算 {read_timeout}s）")
                        else:
                            upstream_fault = f"{type(e).__name__}: {e}"
                        log(f"⚠️ 读取上游响应中断: {upstream_fault} | 已收 "
                            f"{len(response_data)} bytes | 用时 {time.time() - t0:.1f}s")
                        break
                    if not chunk:
                        break
                    if self._t_first is None:
                        self._t_first = time.time()   # 流式首块：≈ 客户端看到的 TTFT
                    last_data_at = time.time()
                    response_data.extend(chunk)
                    if _early:
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except self._CLIENT_GONE_ERRORS:
                            client_gone = True
                            break

                _watch_stop.set()      # 读循环已结束，停掉旁路探测

                # 完整性校验：上游声明了 Content-Length 却没收全 → 连接被截断，按故障处理
                if not upstream_fault and not _early and _up_clen:
                    try:
                        if int(_up_clen) != len(response_data):
                            upstream_fault = (f"上游响应不完整（收到 {len(response_data)} / "
                                              f"声明 {_up_clen} bytes）")
                            log(f"⚠️ {upstream_fault}")
                    except ValueError:
                        pass

                # ========= 推理模型空正文修复（仅缓冲的非流式） =========
                # 已知现象：gemma4 / r1 这类"会思考"的模型把预算先花在 reasoning 上，
                # 预算耗尽时 message.content 为空、finish_reason=length —— 客户端看到的是
                # 一条"成功但空"的回复（IDE 里表现为模型没说话）。首次实测：
                #   max_tokens=64 → content 0 字符 / reasoning 233 字符 / completion=64
                # 预算下限只能降低概率（是否触发思维链本身是概率性的），这里做确定性兜底：
                # 已读完、还没往客户端写任何字节时，用更大的预算重发**一次**。
                # 流式响应无法回滚已发出的 SSE 分片，故只对缓冲的非流式请求生效。
                if (not _early and not client_gone and not upstream_fault
                        and response_data and original_req):
                    try:
                        _pj = json.loads(bytes(response_data).decode("utf-8", errors="replace"))
                        _pc = (_pj.get("choices") or [{}])[0] if isinstance(_pj, dict) else {}
                        _pmsg = (_pc.get("message") or {}) if isinstance(_pc, dict) else {}
                        _ptext = _pmsg.get("content")
                        _preason = _pmsg.get("reasoning") or _pmsg.get("reasoning_content") or ""
                        _pempty = (not _ptext) or (isinstance(_ptext, str) and not _ptext.strip())
                        if (_pempty and _preason
                                and _pc.get("finish_reason") == "length"):
                            _old_mt = int(original_req.get("max_tokens") or 0)
                            _new_mt = max(
                                _env_num("TG_REASONING_RETRY_TOKENS", 4096, minimum=1),
                                _old_mt * 4,
                            )
                            log(f"🔁 推理模型空正文（reasoning {len(_preason)} 字符，"
                                f"预算 {_old_mt} 已耗尽）→ 以 max_tokens={_new_mt} 重发一次"
                                f" → {client_ip}")
                            _rreq = dict(original_req)
                            _rreq["max_tokens"] = _new_mt
                            _rbody = json.dumps(_rreq, ensure_ascii=False).encode("utf-8")
                            _up_attempts += 1          # 这是一次真实的上游发送：计入尝试总数
                            _reasoning_retry = True    # 并单独立标：与连接抖动区分开
                            try:
                                _r = urllib.request.Request(
                                    url, data=_rbody, method=method, headers=upstream_headers)
                                with urllib.request.urlopen(_r, timeout=read_timeout) as _rr:
                                    _rdata = _rr.read()
                                _rj = json.loads(_rdata.decode("utf-8", errors="replace"))
                                _rc = ((_rj.get("choices") or [{}])[0].get("message") or {})
                                _rtext = _rc.get("content")
                                if _rtext and str(_rtext).strip():
                                    response_data = bytearray(_rdata)
                                    original_req["max_tokens"] = _new_mt
                                    self._reasoning_retry_mt = _new_mt
                                    log(f"✅ 重发成功：正文 {len(str(_rtext))} 字符"
                                        f"（原为空） → {client_ip}")
                                else:
                                    log(f"⚠️ 重发仍未产出正文，透传原响应 → {client_ip}")
                            except Exception as _re:
                                log(f"⚠️ 重发失败（{type(_re).__name__}: {_re}），透传原响应")
                    except Exception:
                        pass          # 响应不是可解析的 JSON：按原样透传

                if not _early and not client_gone:
                    if upstream_fault:
                        # 明确告知是网关侧上游故障，避免客户端把它显示成"用户已取消"
                        _status = 504 if _timed_out else 502
                        _code = "upstream_timeout" if _timed_out else "upstream_broken"
                        try:
                            self._send_error(
                                _status, _code,
                                upstream_fault + "；可重试，或改用更小的模型 / 更短的上下文")
                        except self._CLIENT_GONE_ERRORS:
                            client_gone = True
                    else:
                        _send_upstream_headers(content_length=len(response_data))
                        self.wfile.write(bytes(response_data))
                elif _early and upstream_fault and not client_gone:
                    if stream:
                        # 已发出部分内容：补一个错误事件（不发 [DONE]，避免被当成正常结束）
                        try:
                            evt = {"error": {"message": upstream_fault,
                                             "type": "upstream_timeout",
                                             "code": "upstream_timeout"}}
                            self.wfile.write(("data: " + json.dumps(evt, ensure_ascii=False)
                                              + "\n\n").encode("utf-8"))
                            self.wfile.flush()
                        except self._CLIENT_GONE_ERRORS:
                            client_gone = True

        except self._CLIENT_GONE_ERRORS:
            client_gone = True
        except Exception as e:
            log(f"⚠️ 转发过程异常: {type(e).__name__}: {e}")

        # 上游已经读完（或已放弃），模型不再被占用 —— 在这里就释放 auto 的繁忙计数，
        # 而不是等客户端把响应体收完。否则"客户端刚收到响应、立刻发下一条"的瞬间会被
        # 误判为该模型繁忙，auto 会跳到更弱的模型（同名同输入却不稳定）。
        _im = getattr(self, "_inflight_model", None)
        if _im and not getattr(self, "_inflight_released", False):
            model_inflight_dec(_im)
            self._inflight_released = True

        # ========= Rapid-MLX 熔断状态更新 =========
        if upstream_host in RAPID_MLX_HOSTS and not client_gone:
            raw_check = bytes(response_data)
            resp_text = raw_check.decode("utf-8", errors="replace")
            # 检测 Rapid-MLX OOM 错误模式
            # 注意：排除 Backpressure / D-METAL-CAP — 那是临时 admission 拒绝，不是真 OOM
            _is_backpressure = (
                "BackpressureError" in resp_text
                or "D-METAL-CAP" in resp_text
                or "would exceed gpu_memory_utilization" in resp_text
            )
            _is_oom = (
                not _is_backpressure
                and (
                    "Internal error during streaming" in resp_text
                    or "metal::malloc" in resp_text
                    or "Resource limit" in resp_text
                    or "Inference aborted" in resp_text
                )
            )
            # 检测成功模式：流式有 finish_reason 或 DONE，非流式有 completion 字段
            _is_success = (
                ("finish_reason" in resp_text or "\"[DONE]\"" in resp_text or "[DONE]" in resp_text)
                or (not stream and "\"choices\"" in resp_text and "\"content\"" in resp_text and "error" not in resp_text[:200])
            )
            with _mlx_circuit_lock:
                if _is_oom:
                    _mlx_oom_count[upstream_host] += 1
                    _mlx_last_oom_ts[upstream_host] = time.time()
                    cnt = _mlx_oom_count[upstream_host]
                    if cnt == MLX_CIRCUIT_THRESHOLD:
                        log(f"⚡ Rapid-MLX 触发半熔断（连续 {cnt} 次 OOM），后续请求将自动延迟")
                    elif cnt > MLX_CIRCUIT_THRESHOLD:
                        log(f"⚡ Rapid-MLX 半熔断中（连续 {cnt} 次 OOM）")
                elif _is_success and _mlx_oom_count.get(upstream_host, 0) > 0:
                    _mlx_oom_count[upstream_host] = 0
                    _mlx_last_oom_ts.pop(upstream_host, None)
                    log(f"✅ Rapid-MLX 恢复正常，熔断计数已重置")

        elapsed = time.time() - t0
        raw_resp = bytes(response_data)

        if client_gone:
            log(f"⚠️ 客户端提前断开: {client_ip} | 已传 {len(raw_resp)} bytes | {elapsed:.1f}s")

        # 解析 token 用量
        total_prompt = 0
        total_completion = 0
        total = 0
        try:
            if stream:
                # SSE: 每行 data: {...}，最后一条带 usage
                lines = raw_resp.decode("utf-8", errors="replace").split("\n")
                _sse_chars = 0        # 增量文本字符数（正文 + 思维链），供无 usage 时估算
                for line in lines:
                    if not line.startswith("data: "):
                        continue
                    d = line[6:].strip()
                    if d == "[DONE]":
                        continue
                    try:
                        chunk_obj = json.loads(d)
                        if chunk_obj.get("usage"):
                            u = chunk_obj["usage"]
                            total_prompt = u.get("prompt_tokens", total_prompt)
                            total_completion = u.get("completion_tokens", total_completion)
                            total = u.get("total_tokens", total)
                        for _ch in (chunk_obj.get("choices") or []):
                            _dl = (_ch or {}).get("delta") or {}
                            for _k in ("content", "reasoning", "reasoning_content"):
                                _v = _dl.get(_k)
                                if isinstance(_v, str):
                                    _sse_chars += len(_v)
                    except Exception:
                        pass
                # 无 usage 时才估算。**不要用原始字节**：SSE 每帧的 `data: {...}` 框架
                # 约 230 字节，按 bytes//3 算出来的"token"里九成是 JSON 与换行——实测
                # 一个真实 64 token 的流式回复被记成 4,389 token（约 68 倍），配额被吃光。
                # 改为按**增量文本字符**折算（TOKENS_PER_CHAR 与速度分桶共用同一系数）。
                if total == 0:
                    if _sse_chars > 0:
                        total_completion = max(1, int(_sse_chars * TOKENS_PER_CHAR))
                    else:
                        total_completion = len(raw_resp) // 3   # 非 SSE 的流：退回旧估算
                    # 从请求估算 prompt（content 可能是 str，也可能是分段 list）
                    if original_req:
                        _pchars = 0
                        for _m in (original_req.get("messages") or []):
                            _c = _m.get("content") if isinstance(_m, dict) else None
                            if isinstance(_c, str):
                                _pchars += len(_c)
                            elif isinstance(_c, list):
                                _pchars += sum(len(_p.get("text", ""))
                                               for _p in _c if isinstance(_p, dict))
                        total_prompt = max(1, int(_pchars * TOKENS_PER_CHAR))
                    total = total_prompt + total_completion
            else:
                # 非流式，整个 JSON
                resp_obj = json.loads(raw_resp.decode("utf-8", errors="replace"))
                u = resp_obj.get("usage", {})
                total_prompt = u.get("prompt_tokens", 0)
                total_completion = u.get("completion_tokens", 0)
                total = u.get("total_tokens", total_prompt + total_completion)
                # 若 response 有 model，覆盖
                if resp_obj.get("model") and not model:
                    model = resp_obj["model"]
        except Exception:
            # 解析失败，粗略估算
            total_completion = len(raw_resp) // 3
            if original_req:
                msgs = original_req.get("messages", [])
                total_prompt = sum(len(m.get("content", "")) // 4 + 1 for m in msgs)
            total = total_prompt + total_completion

        # 记录用量
        model_name = model or (original_req or {}).get("model", "unknown")
        self._lane_ct = total_completion      # 供泳道归还时更新速度画像

        # 负载画像：路由决策 + 延迟分段 + 缓存收益，随同一条账本落盘。
        # 全部 getattr 取值，缺字段就不写（老 handler 复用、异常路径都不会炸）。
        # 成功返回即证明权重已在内存：补进驻留集合，免得 8s 探测缓存内的下一个
        # 请求还把它算成冷加载（见 _mark_model_loaded）。
        if getattr(self, "_resp_status", 200) == 200:
            _mark_model_loaded(model_name)
        _dec = getattr(self, "_auto_dec", None) or {}
        _extra = {
            "req_model": _dec.get("req_model") or (original_req or {}).get("model") or model_name,
            "route": "auto" if getattr(self, "_auto_resolved", None) else "explicit",
            "upstream": upstream_host,
            "status": getattr(self, "_resp_status", None),
            "hdr_s": round(self._t_hdr - t0, 3) if getattr(self, "_t_hdr", None) else None,
            # 非流式请求没有"首 token"这个概念：整段响应是一个块，_t_first 必然等于
            # 结束时刻。以前照写进 ttft_s，账本里 798 条假 TTFT 就是这么来的。
            # 现在显式记 None，让下游一眼能区分"没测"和"测得快"。
            "ttft_s": (round(self._t_first - t0, 3)
                       if (stream and getattr(self, "_t_first", None)) else None),
            "task": _dec.get("task"),
            "score_total": _dec.get("score_total"),
            "scores": _dec.get("scores"),
            "cands": _dec.get("cands"),
            "why": _dec.get("why"),
            # 驻留：这次选中 hot 还是冷加载、加载了几秒。单独落字段而不是只留在 why，
            # 才能统计"一天有多少请求在等权重读盘"（tools/log-audit.py 第 7 节）。
            "resident": _dec.get("resident"),
            "load_s": _dec.get("load_s"),
            "switched_from": _dec.get("switched_from"),
            "switch_reason": _dec.get("switch_reason"),
            # 上游连接尝试数：>1 即发生过连接级重试（Ollama 抖动）或 auto 降级换模。
            # 之前这类成本被静默吸收（账本只看 elapsed 无法区分"慢"和"重试过"），
            # 是在线质量修正 / bandit reward 的数据盲区（2026-12-05 精读 ADP-HT 后补）。
            "up_attempts": _up_attempts or None,
            # 推理空正文重发：reasoning 预算耗尽后 max_tokens×4 重发一次的成本标记
            # （elapsed 会翻倍但状态仍是 200，没有这个标记就无法与"真慢"区分）
            "reasoning_retry": _reasoning_retry or None,
        }
        _hint = getattr(self, "_auto_cache_hint", None)
        if _hint:
            _extra["cache_hit_tokens"] = _hint.get("tokens")
            _extra["cache_saved_s"] = _hint.get("saved_s")
        tracker.record(api_key, model_name, total_prompt, total_completion, total,
                       elapsed, client_ip, stream, extra=_extra)

        # 前缀 → 模型 登记：只有真正成功、且上游回报了 prompt_tokens 的请求，才能证明
        # 这段 KV 确实建在了这个 (模型, 上游) 上。登记后同一会话的下一轮才会被认成
        # "前缀命中"，从而倾向于继续留在同一个模型上，避免整段上下文重算。
        if (original_req and model and total_prompt > 0 and not client_gone
                and getattr(self, "_resp_status", 200) == 200):
            try:
                _nb = PREFIX_CACHE.note(original_req, model, upstream_host, total_prompt)
                _hint = getattr(self, "_auto_cache_hint", None)
                if _nb and (total_prompt >= 4000 or _hint):
                    _c = f"，本次命中省 {_hint['saved_s']:.1f}s" if _hint else ""
                    log(f"🧠 前缀缓存登记 {model} · {_nb} 个边界 · {total_prompt} tok{_c}")
            except Exception as e:
                log(f"⚠️ 前缀缓存登记失败: {e}")

    # ---- 管理接口 ----
    def _handle_admin(self, method: str, path: str):
        global _cfg
        token = self.headers.get("X-Admin-Token", "")
        cfg = _cfg
        # admin token 为空时跳过校验（依赖 Tailscale 网络层鉴权）
        configured_token = cfg["admin"].get("token", "")
        if configured_token and token != configured_token:
            self._send_error(401, "admin_auth_failed", "管理接口需要正确的 X-Admin-Token")
            return

        # GET /api/admin/dsh-token — 供面板自动载入 DSH webchat 的访问 token
        #
        # 注意：这里返回的是 DSH 侧的凭据明文，安全性完全依赖本 admin 面的既有边界
        # （admin.token 为空 ⇒ 任何能访问 :3000 的人都能拿到，与 /api/admin/status
        # 回显 API Key 明文是同一档风险）。仅在 Tailscale 内网使用；若要收紧，先把
        # admin.token 配上，本端点会自动跟随该校验。
        if path == "/api/admin/dsh-token" and method == "GET":
            try:
                with open(DSH_TOKEN_FILE, "r", encoding="utf-8") as f:
                    _tok = f.read().strip()
            except OSError as e:
                self._send_json({"ok": False, "token": "",
                                 "error": f"{type(e).__name__}: {e}"})
                return
            self._send_json({"ok": bool(_tok), "token": _tok,
                             "base": DSH_BASE, "file": DSH_TOKEN_FILE})
            return

        # GET /api/admin/status
        if path == "/api/admin/status" and method == "GET":
            keys_summary = {}
            for k, kc in cfg["keys"].items():
                today = get_today()
                month = today[:7]
                with state_lock:
                    ud = tracker.daily[k].get(today, 0)
                    um = tracker.monthly[k].get(month, 0)
                    reqs = tracker.req_count[k].get(today, 0)
                keys_summary[k] = {
                    "name": kc.get("name", ""),
                    "active": kc.get("active", True),
                    "daily_used": ud,
                    "daily_limit": kc.get("daily_tokens", 0),
                    "monthly_used": um,
                    "monthly_limit": kc.get("monthly_tokens", 0),
                    "daily_requests": reqs,
                }
            ts_ip, ts_dns = get_tailscale_info()
            self._send_json({
                "status": "ok",
                "uptime": int(time.time() - _start_ts),
                "ollama": OLLAMA_HOST,
                "rapid_mlx_hosts": RAPID_MLX_HOSTS,
                "active_concurrency": active_concurrency,
                "max_concurrency": cfg["global"]["max_concurrency"],
                "listen": f"{cfg['global']['listen_host']}:{cfg['global']['listen_port']}",
                "keys": keys_summary,
                "log_file": str(USAGE_LOG),
                "log_size_mb": round(USAGE_LOG.stat().st_size / 1048576, 2) if USAGE_LOG.exists() else 0,
                "tailscale_ip": ts_ip,
                "tailscale_dns": ts_dns,
                "lane_pool": LANE_POOL.snapshot(),
                "prefix_cache": PREFIX_CACHE.stats(),
                "model_spec": model_spec_summary(),
                "system": collect_system_metrics(),
                "florr": collect_florr_status(),
                "florr_proxy_enabled": bool(FLORR_DASH_BASE),
            })
            return

        # GET /api/admin/lanes — 泳道池实时视图（谁在跑、谁在等、各模型服务了几个上下文）
        if path == "/api/admin/lanes" and method == "GET":
            snap = LANE_POOL.snapshot()
            # auto 路径的等待不经过泳道池，而在串行闸门上 —— 这一块不带上就等于
            # "最忙的时候看不到到底谁在排队、排了多久"。
            snap["serial_gates"] = _serial_gates_snapshot()
            self._send_json(snap)
            return

        # GET /api/admin/usage?key=xxx&days=7
        if path == "/api/admin/usage" and method == "GET":
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            days = int(qs.get("days", ["7"])[0])
            key_filter = qs.get("key", [None])[0]
            fp = _usage_fingerprint()
            ck = (days, key_filter or "", fp)
            now = time.time()
            with _USAGE_CACHE_LOCK:
                hit = _USAGE_CACHE.get(ck)
                if hit and hit[1] > now and hit[0] == fp:
                    result = hit[2]                       # 命中：跳过 42MB 全量重读
                else:
                    result = []
                    # 从 JSONL 日志里聚合
                    if USAGE_LOG.exists():
                        cutoff = now - days * 86400
                        agg = defaultdict(lambda: {"total": 0, "prompt": 0, "completion": 0, "reqs": 0})
                        with open(USAGE_LOG) as f:
                            for line in f:
                                try:
                                    r = json.loads(line)
                                    if r.get("ts", 0) < cutoff:
                                        continue
                                    if key_filter and not r.get("api_key", "").startswith(key_filter[:8]):
                                        continue
                                    d = r.get("date")
                                    agg[d]["total"] += r.get("total_tokens", 0)
                                    agg[d]["prompt"] += r.get("prompt_tokens", 0)
                                    agg[d]["completion"] += r.get("completion_tokens", 0)
                                    agg[d]["reqs"] += 1
                                except Exception:
                                    continue
                        for d in sorted(agg.keys()):
                            row = {"date": d}
                            row.update(agg[d])
                            result.append(row)
                    # 只保留最近若干 key 组合，防缓存无界增长
                    if len(_USAGE_CACHE) > 32:
                        _USAGE_CACHE.clear()
                    _USAGE_CACHE[ck] = (fp, now + USAGE_CACHE_TTL, result)
            self._send_json({"days": days, "records": result})
            return

        # POST /api/admin/keys (创建或更新 key)
        if path == "/api/admin/keys" and method == "POST":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body)
            except Exception:
                self._send_error(400, "bad_request", "无效 JSON")
                return
            key = data.get("key")
            if not key:
                import secrets
                key = "sk-ollama-" + secrets.token_hex(24)
            cfg["keys"][key] = {
                "name": data.get("name", f"Key {key[:8]}.."),
                "daily_tokens": int(data.get("daily_tokens", 1_000_000)),
                "monthly_tokens": int(data.get("monthly_tokens", 30_000_000)),
                "qps": int(data.get("qps", DEFAULT_QPS)),
                "rate_limited": bool(data.get("rate_limited", True)),
                # 调度优先级：高的能插队（见 KEY_PRIORITY_MAX 那段）。缺省 0 = 老行为；
                # 存的是夹紧后的整数，避免配置里出现 "high"/9999 这类让调度器失智的值。
                "priority": _norm_prio(data.get("priority", 0)),
                "active": bool(data.get("active", True)),
                "created": time.strftime("%Y-%m-%d"),
            }
            save_config(cfg)
            _cfg = load_config()
            self._send_json({"message": "Key 已保存", "key": key, **cfg["keys"][key]})
            return

        # DELETE /api/admin/keys/{prefix} (按前缀删除)
        if path.startswith("/api/admin/keys/") and method == "DELETE":
            prefix = path.rsplit("/", 1)[-1]
            removed = []
            for k in list(cfg["keys"].keys()):
                if k == prefix or k.startswith(prefix):
                    del cfg["keys"][k]
                    removed.append(k)
            if removed:
                save_config(cfg)
                _cfg = load_config()
                self._send_json({"message": f"已删除 {len(removed)} 个 Key", "removed": removed})
            else:
                self._send_error(404, "key_not_found", "没有匹配的 Key")
            return

        # GET /api/admin/keys/list - 完整 Key 列表（含完整 Key 值，用于管理 UI）
        if path == "/api/admin/keys/list" and method == "GET":
            keys_list = []
            for k, kc in cfg["keys"].items():
                today = get_today()
                month = today[:7]
                with state_lock:
                    ud = tracker.daily[k].get(today, 0)
                    um = tracker.monthly[k].get(month, 0)
                    reqs = tracker.req_count[k].get(today, 0)
                keys_list.append({
                    "key": k,
                    "name": kc.get("name", ""),
                    "active": kc.get("active", True),
                    "daily_tokens": kc.get("daily_tokens", 0),
                    "monthly_tokens": kc.get("monthly_tokens", 0),
                    "qps": kc.get("qps", DEFAULT_QPS),
                    "rate_limited": kc.get("rate_limited", True),
                    "priority": _key_priority(kc),
                    "created": kc.get("created", ""),
                    "daily_used": ud,
                    "monthly_used": um,
                    "daily_requests": reqs,
                })
            self._send_json({"keys": keys_list})
            return

        # GET /api/admin/recent-logs?limit=50 - 最近 N 条请求日志
        if path == "/api/admin/recent-logs" and method == "GET":
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            limit = int(qs.get("limit", ["50"])[0])
            logs = []
            if USAGE_LOG.exists():
                # 读取最后 limit 行
                try:
                    with open(USAGE_LOG, "rb") as f:
                        f.seek(0, 2)
                        size = f.tell()
                        block = 4096
                        data = b""
                        while size > 0 and data.count(b"\n") <= limit + 1:
                            step = min(block, size)
                            size -= step
                            f.seek(size)
                            data = f.read(step) + data
                        lines = data.decode("utf-8", errors="replace").strip().split("\n")[-limit:]
                        for line in reversed(lines):
                            if not line.strip():
                                continue
                            try:
                                logs.append(json.loads(line))
                            except Exception:
                                continue
                except Exception as e:
                    log(f"⚠️ 读取最近日志失败: {e}")
            self._send_json({"count": len(logs), "logs": logs})
            return

        # ===== 模型管理 =====

        # GET /api/admin/models - 列出所有已安装模型（合并 Ollama + 多 Rapid-MLX）
        if path == "/api/admin/models" and method == "GET":
            models = []
            seen_names = set()
            # Ollama 模型
            if OLLAMA_HOST:
                status, resp = _ollama_request("GET", "/api/tags")
                if status == 200:
                    try:
                        data = json.loads(resp)
                        for m in data.get("models", []):
                            name = m.get("name", "")
                            seen_names.add(name)
                            models.append({
                                "name": name,
                                "size": m.get("size", 0),
                                "size_gb": round(m.get("size", 0) / 1e9, 2),
                                "modified": m.get("modified_at", ""),
                                "digest": m.get("digest", "")[:12],
                                "details": m.get("details", {}),
                                "upstream": "ollama",
                            })
                    except Exception:
                        pass
            # Rapid-MLX 模型（遍历所有 host，短名优先，去掉长名别名）
            for host in RAPID_MLX_HOSTS:
                status2, resp2 = _rapid_mlx_request(host, "GET", "/v1/models")
                if status2 != 200:
                    continue
                try:
                    data2 = json.loads(resp2)
                    for m in data2.get("data", []):
                        mid = m.get("id", "")
                        if not mid:
                            continue
                        mid = _MODEL_REVERSE_ALIAS.get(mid, mid)
                        if mid in seen_names:
                            continue
                        seen_names.add(mid)
                        # 推断家族和量化
                        mid_lower = mid.lower()
                        family = "-"
                        if "qwen" in mid_lower: family = "qwen3.5"
                        elif "gpt-oss" in mid_lower: family = "gpt-oss"
                        elif "gemma" in mid_lower: family = "gemma4"
                        elif "deepseek" in mid_lower: family = "deepseek"
                        quantization = "-"
                        if "mxfp4" in mid_lower: quantization = "MXFP4"
                        elif "mxfp6" in mid_lower: quantization = "MXFP6"
                        elif "int4" in mid_lower or "q4" in mid_lower: quantization = "INT4"
                        elif "int8" in mid_lower or "q8" in mid_lower: quantization = "INT8"
                        # 参数规模（从名字推断）
                        parameter_size = "-"
                        import re as _re
                        mm = _re.search(r"(\d+b)", mid_lower)
                        if mm: parameter_size = mm.group(1).upper()
                        # 从 HF 缓存目录算文件大小（如果有）
                        size_gb = 0
                        try:
                            import subprocess as _sp
                            hf_name = mid  # 短名不行就跳过长名
                            # 找 HF cache 里对应的目录
                            result = _sp.run(
                                ["du", "-sb", f"{os.path.expanduser('~')}/.cache/huggingface/hub/models--*/blobs"],
                                capture_output=True, text=True, timeout=5
                            )
                        except Exception:
                            pass
                        # 直接算：根据模型 ID 映射已知大小
                        known_sizes = {
                            "qwen3.5-122b-mxfp4": 60.0,
                            "gpt-oss-120b-mxfp4-q4": 96.0,
                        }
                        size_gb = known_sizes.get(mid, 0)

                        models.append({
                            "name": mid,
                            "size": int(size_gb * 1e9),
                            "size_gb": size_gb,
                            "modified": m.get("created", ""),
                            "digest": "",
                            "details": {
                                "provider": "rapid-mlx",
                                "family": family,
                                "parameter_size": parameter_size,
                                "quantization_level": quantization,
                                "is_moe": m.get("is_moe"),
                                "is_hybrid": m.get("is_hybrid"),
                                "context_window": m.get("context_window"),
                                "tool_call_parser": m.get("tool_call_parser"),
                                "reasoning_parser": m.get("reasoning_parser"),
                                "capabilities": m.get("capabilities", []),
                            },
                            "upstream": "rapid-mlx",
                        })
                except Exception:
                    continue
            # 虚拟模型 auto：不属于任何上游，不占磁盘，大小/量化无意义。
            # 追加在末尾，仅用于管理台可见性，不参与拉取/删除。
            if AUTO_ENABLED:
                models.append({
                    "name": AUTO_MODEL_NAME,
                    "size": 0,
                    "size_gb": 0,
                    "modified": "",
                    "digest": "",
                    "details": {
                        "family": "虚拟模型（自动分配）",
                        "parameter_size": "—",
                        "quantization_level": "—",
                        "virtual": True,
                    },
                    "upstream": "gateway",
                })
            self._send_json({"models": models, "count": len(models)})
            return

        # POST /api/admin/models/pull - 拉取模型（后台流式）
        if path == "/api/admin/models/pull" and method == "POST":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body)
            except Exception:
                self._send_error(400, "bad_request", "无效 JSON")
                return
            model_name = data.get("name", "").strip()
            if not model_name:
                self._send_error(400, "bad_request", "缺少模型名称")
                return
            import secrets as _sec
            task_id = _sec.token_hex(8)
            with pull_lock:
                # 检查是否已有同名拉取任务在运行
                for tid, t in pull_tasks.items():
                    if t["name"] == model_name and t["status"] not in ("done", "failed", "cancelled"):
                        self._send_error(409, "already_running", f"模型 {model_name} 正在拉取中 (task: {tid})")
                        return
                pull_tasks[task_id] = {
                    "id": task_id,
                    "name": model_name,
                    "status": "starting",
                    "progress": 0,
                    "completed": 0,
                    "total": 0,
                    "error": "",
                    "started": time.time(),
                    "finished": 0,
                }
            th = threading.Thread(target=_pull_worker, args=(task_id, model_name), daemon=True)
            th.start()
            log(f"📥 开始拉取模型: {model_name} (task: {task_id})")
            self._send_json({"message": "拉取已开始", "task_id": task_id, "name": model_name})
            return

        # GET /api/admin/models/pull/status - 查询拉取任务状态
        if path == "/api/admin/models/pull/status" and method == "GET":
            with pull_lock:
                tasks = list(pull_tasks.values())
            # 清理超过 1 小时的已完成任务
            now = time.time()
            keep = []
            for t in tasks:
                if t["status"] in ("done", "failed", "cancelled") and t.get("finished", 0) and now - t["finished"] > 3600:
                    with pull_lock:
                        pull_tasks.pop(t["id"], None)
                    continue
                keep.append(t)
            self._send_json({"tasks": keep})
            return

        # DELETE /api/admin/models/pull/{task_id} - 取消拉取任务
        if path.startswith("/api/admin/models/pull/") and method == "DELETE":
            task_id = path.rsplit("/", 1)[-1]
            with pull_lock:
                if task_id in pull_tasks:
                    pull_tasks[task_id]["status"] = "cancelled"
                    pull_tasks[task_id]["finished"] = time.time()
                    self._send_json({"message": "已取消", "task_id": task_id})
                else:
                    self._send_error(404, "task_not_found", "任务不存在")
            return

        # DELETE /api/admin/models/{name} - 已禁用（防 OOM 误删）
        if path.startswith("/api/admin/models/") and method == "DELETE" and "/pull/" not in path:
            self._send_error(403, "disabled", "模型删除功能已禁用，避免误删导致 OOM")
            return

        self._send_error(404, "not_found", f"未知管理接口: {method} {path}")


# ---------- 服务器 ----------
class DualStackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """支持 IPv4 + IPv6 双栈监听的服务器"""
    address_family = socket.AF_INET6  # 使用 IPv6 socket
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def server_bind(self):
        # 允许 IPv4 客户端通过 IPv4-mapped IPv6 地址连接
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except (AttributeError, socket.error):
            pass
        super().server_bind()


class HTTPSServer(DualStackServer):
    """HTTPS 服务器：自动包装 SSL 上下文"""
    def __init__(self, server_address, RequestHandlerClass, certfile, keyfile):
        super().__init__(server_address, RequestHandlerClass)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
        self.socket = ctx.wrap_socket(self.socket, server_side=True)


class HTTPRedirectHandler(http.server.BaseHTTPRequestHandler):
    """HTTP 处理器：将所有请求 301 重定向到 HTTPS"""
    def do_GET(self):
        self._redirect()
    def do_POST(self):
        self._redirect()
    def do_PUT(self):
        self._redirect()
    def do_DELETE(self):
        self._redirect()
    def do_HEAD(self):
        self._redirect()

    def _redirect(self):
        host = self.headers.get("Host", "")
        # 去掉原端口，使用 HTTPS 端口
        if ":" in host:
            host = host.rsplit(":", 1)[0]
        new_url = f"https://{host}:{LISTEN_PORT}{self.path}"
        self.send_response(301)
        self.send_header("Location", new_url)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass  # 静默重定向日志


# 兼容旧名称
ThreadedServer = DualStackServer


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return socket.gethostbyname(socket.gethostname())


def print_banner():
    lan_ip = get_lan_ip()
    port = _cfg["global"]["listen_port"]
    host = _cfg["global"]["listen_host"]
    key_count = len(_cfg["keys"])
    use_https = _https_enabled()
    scheme = "https" if use_https else "http"
    print("")
    print("╔══════════════════════════════════════════════════════════════════╗")
    print("║           Ollama Token Gateway - Token 服务网关                 ║")
    print("╚══════════════════════════════════════════════════════════════════╝")
    print("")
    if use_https:
        print(f"  🔒 HTTPS 主服务: {scheme}://localhost:{port}")
        print(f"  📡 局域网:      {scheme}://{lan_ip}:{port}")
        print(f"  ↩️  HTTP 重定向: http://localhost:{HTTP_REDIRECT_PORT} → {scheme}://...:{port}")
    else:
        print(f"  📡 本地访问:    http://localhost:{port}")
        print(f"  🌐 局域网:      http://{lan_ip}:{port}")
    if host == "0.0.0.0":
        print(f"  ☁️  外网映射:    {YOUR_DOMAIN_HINT}")
    print(f"  🎯 Ollama 上游: {OLLAMA_HOST}")
    print(f"  🔐 API Key 数:  {key_count}")
    print(f"  📊 日志文件:    {USAGE_LOG}")
    print(f"  ⚙️  配置文件:    {CONFIG_FILE}")
    # 把实际生效的超时/转发模式打出来：这些值来自 launchd 注入的 env，
    # 改 plist 后若只做 kickstart，launchd 会沿用**加载时**的旧值，
    # 打印出来才能一眼看出"配置改没生效"。
    # 横幅必须显示**实际生效值**而不是原始环境变量：写错（如 "600s"）时若照原样打印，
    # 会让人以为预算是 600s 而实际回退成了 900s，排查方向直接跑偏。
    _rt = _env_num("TG_READ_TIMEOUT", 900, minimum=1)
    _vt = _env_num("TG_VLM_READ_TIMEOUT", 120, minimum=1)
    _bn = "缓冲" if os.environ.get("TG_BUFFER_NONSTREAM", "1") not in ("0", "false", "no", "off") else "直通"
    print(f"  ⏱️  静默预算:    文本 {_rt}s / 带图 {_vt}s   非流式转发: {_bn}")
    _lat = MODEL_LATENCY.snapshot()
    print(f"  🚀 速度因子:    窗口内样本 {sum(sum(v) for v in _lat.values())} 条 / {len(_lat)} 个模型"
          f"（window={SPEED_WINDOW}, min={SPEED_MIN_SAMPLES}, 权重 {AUTO_WEIGHTS.get('speed', 0):.2f}, tau={SPEED_TAU:g}s）")
    print(f"  🧠 会话粘性:    前缀亲和 {'开' if AUTO_WEIGHTS.get('cache', 0) > 0 else '关'}"
          f"（cache 权重 {AUTO_WEIGHTS.get('cache', 0):.2f}，"
          f"最小 {PREFIX_MIN_TOKENS} tok，表 {PREFIX_IDX_MAX} 条 / TTL {PREFIX_IDX_TTL}s）")
    _rw = AUTO_WEIGHTS.get("resident", 0)
    print(f"  💾 驻留因子:    {'开' if _rw > 0 else '关'}"
          f"（resident 权重 {_rw:.2f}，"
          f"已在内存 {RESIDENT_SCORE['hot']:.2f} / 冷加载 {RESIDENT_SCORE['cold']:.2f}"
          f" / 需换出 {RESIDENT_SCORE['evict']:.2f}；冷加载秒数并入耗时估计）")
    if use_https:
        print(f"  📜 证书文件:    {CERT_FILE}")
    print("")
    print("  ── 可用 API Key（从 config.json 管理）──")
    for k, v in _cfg["keys"].items():
        mask = k[:12] + "..." + k[-4:] if len(k) > 16 else k
        status = "✅" if v.get("active", True) else "🚫"
        daily = f"{v.get('daily_tokens', 0) / 1e6:.1f}M/天" if v.get('daily_tokens', 0) else "无限制/天"
        monthly = f"{v.get('monthly_tokens', 0) / 1e6:.1f}M/月" if v.get('monthly_tokens', 0) else "无限制/月"
        print(f"  {status} {mask}  [{v.get('name','')}] {daily} {monthly}")
    print("")
    print("  ── 管理接口（X-Admin-Token）──")
    print(f"  GET  /api/admin/status     服务器状态 + 各 Key 用量")
    print(f"  GET  /api/admin/usage      历史用量统计 (days=7)")
    print(f"  POST /api/admin/keys       新增/更新 API Key")
    print(f"  DEL  /api/admin/keys/<pfx> 删除 Key")
    _at = _cfg['admin'].get('token', '')
    print(f"  Admin Token: {'已设置' if _at else '未设置（admin 接口开放，须置于受信任网络/Tailscale）'}")
    if not _at:
        print("  \u26a0\ufe0f  安全警告：admin.token 为空，/api/admin/* 管理接口无鉴权。")
        print("       仅当网关位于受信任内网 / Tailscale 网络层鉴权之后才安全；")
        print("       若暴露到不可信网络，请在 config.json 设置强 admin.token。")

    print("")
    print("  ── OpenAI 兼容端点 ──")
    print(f"  GET  /v1/models            列出模型")
    print(f"  POST /v1/chat/completions  聊天（支持 stream=true 流式）")
    print(f"  POST /v1/completions       完成")
    print(f"  GET  /health               健康检查")
    print("")
    print("=" * 68)
    print("  提示：编辑 config.json 修改 Key/额度，重启服务生效")
    print("       或使用 /api/admin/keys 接口动态管理（无需重启）")
    print("=" * 68)
    print("")


YOUR_DOMAIN_HINT = "路由器端口转发此机 IP 的 3000 端口 → 公网即可访问"
_start_ts = time.time()
_cfg = load_config()
auth_result_ok = None


def _lane_keepalive_loop():
    """给 Ollama 类泳道续命（间隔 TG_LANE_KEEPALIVE，0 关闭）。

    不这么做的话：Ollama 空闲 5 分钟就把模型卸了，下一次请求要重新读 13GB
    （gpt-oss:20b 实测冷加载 1.8s）。而 /v1/chat/completions 不认 keep_alive，
    所以只能走 /api/generate 的空 prompt —— 实测 0.28s、done_reason=load、不生成 token。
    """
    sleep_s = max(5.0, LANE_KEEPALIVE_S / 2.0)
    while True:
        time.sleep(sleep_s)
        try:
            for lane in LANE_POOL.keepalive_targets(time.time(), LANE_KEEPALIVE_S):
                host = (lane.get("host") or OLLAMA_HOST).rstrip("/")
                body = json.dumps({"model": lane["model"],
                                   "keep_alive": LANE_KEEPALIVE_TTL}).encode()
                req = urllib.request.Request(host + "/api/generate", data=body,
                                             headers={"Content-Type": "application/json"})
                t0 = time.time()
                ok = False
                try:
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        resp.read()
                    ok = True
                    log(f"💓 泳道保活 {lane['name']}（{lane['model']}，"
                        f"{time.time()-t0:.2f}s）")
                except Exception as e:      # noqa: BLE001
                    log(f"⚠️ 泳道保活失败 {lane['name']}（{lane['model']}）: "
                        f"{type(e).__name__}: {e}")
                finally:
                    LANE_POOL.note_ping(lane["name"], ok)
        except Exception as e:              # noqa: BLE001
            log(f"⚠️ 保活巡检异常: {type(e).__name__}: {e}")


def _model_refresh_loop():
    """定期刷新上游模型清单（间隔 TG_MODEL_REFRESH_INTERVAL，0 关闭）。

    解决两个只在长跑里才暴露的问题：
      ① 被删掉的模型长期留在候选池里 —— 请求驱动的 30s 缓存只有在"有请求进来"时
         才刷新，而刷新失败又保留旧值，于是删掉的模型可以一直赖着；
      ② 熔断时长只有 120s，坏掉的模型每 2 分钟就骗走一次上游往返。
         巡检把清单变化（新增/消失）交给 `_sync_model_registry` 对账：
         消失的清掉熔断记录，新出现的解除旧熔断，配合指数退避即可收敛。
    """
    while True:
        time.sleep(MODEL_REFRESH_INTERVAL_S)
        try:
            GatewayHandler._refresh_model_caches(force=True)
        except Exception as e:
            log(f"⚠️ 上游模型清单巡检异常: {type(e).__name__}: {e}")


# ========== Flash 运行时看门狗（实现抽到 tg_watchdog.py） ==========
# 为什么抽出去：这套逻辑的难点不在"探测 + 重启"，而在**不把自己弄死**——
# 冷加载、长 prefill、抖动重试各有一条反直觉的判断，正好是别人最想直接复用的部分。
# 埋在 4200 行网关里，想抄的人得先读 200 行无关代码。
#
# 单文件运行的兼容性：本模块可选。tg_watchdog.py 不在同目录时网关照常工作，
# 只是失去自愈能力——/health 会明确报 reason，不静默降级。
#
# 实现在 <config_dir>/tools/ 下才是唯一一份：独立进程 supervisor.py 也用它。
# 两份副本迟早漂移（症状是"手工起得动、自愈起不动"），所以这里显式把 tools
# 放到 sys.path 最前面，而不是依赖"恰好同目录"。
_TOOLS_DIR = str(CONFIG_DIR / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
try:
    import tg_watchdog as wd
except Exception as _wd_import_err:  # noqa: BLE001
    wd = None
    _WD_IMPORT_ERR = f"{type(_wd_import_err).__name__}: {_wd_import_err}"


def _wd_gw_inflight() -> int:
    """把网关自己的在飞计数接给看门狗（决定阈值要不要翻倍）。"""
    with _model_inflight_lock:
        return sum(_model_inflight.values())


if wd is not None:
    wd.configure(config_dir=CONFIG_DIR, log_fn=log, inflight_fn=_wd_gw_inflight,
                 drain_fn=_mem_guard_draining)
    WD_ENABLED = wd.WD_ENABLED
else:
    WD_ENABLED = False


def _wd_targets() -> List[str]:
    return wd.targets() if wd is not None else []


def _wd_snapshot() -> dict:
    """给 /health 用的巡检快照。"""
    if wd is None:
        return {"enabled": False,
                "reason": f"tg_watchdog.py 未加载（{_WD_IMPORT_ERR}），自愈能力不可用"}
    snap = wd.snapshot()
    # readonly=True 表示这份只观察、不动作（停/起由 supervisor 负责）。
    # 必须显式暴露：否则运维看到 /health 里 "state=would_restart" 会以为自愈坏了。
    if isinstance(snap, dict):
        snap["readonly"] = bool(getattr(wd, "WD_READONLY", False))
    return snap


def _watchdog_loop(targets: List[str]) -> None:
    wd.loop(targets)


def main():
    # 速度因子预热：用最近的用量日志回填实测耗时，避免重启后 speed 因子失明
    _seeded = MODEL_LATENCY.seed_from_usage(USAGE_LOG)
    if _seeded:
        log(f"🚀 速度因子已预热 {_seeded} 条实测耗时（{len(MODEL_LATENCY.snapshot())} 个模型）")
    port = _cfg["global"]["listen_port"]
    host = _cfg["global"]["listen_host"]
    # 双栈监听：IPv4 的 0.0.0.0 转成 IPv6 的 :: （配合 IPV6_V6ONLY=0 可同时收 IPv4/IPv6）
    if host in ("0.0.0.0", "::", "::0"):
        bind_host = "::"
    else:
        bind_host = host

    # 检查证书是否存在
    use_https = _https_enabled()

    if use_https:
        # HTTPS 服务器（主端口）
        try:
            server = HTTPSServer((bind_host, port), GatewayHandler, str(CERT_FILE), str(KEY_FILE))
        except OSError as e:
            print(f"❌ HTTPS 端口 {port} 被占用: {e}")
            sys.exit(1)

        # HTTP 重定向服务器（辅助端口）
        try:
            redirect_server = DualStackServer((bind_host, HTTP_REDIRECT_PORT), HTTPRedirectHandler)
            redirect_thread = threading.Thread(target=redirect_server.serve_forever, daemon=True)
            redirect_thread.start()
        except OSError as e:
            print(f"⚠️  HTTP 重定向端口 {HTTP_REDIRECT_PORT} 启动失败（不影响 HTTPS）: {e}")
            redirect_server = None
    else:
        try:
            server = ThreadedServer((bind_host, port), GatewayHandler)
        except OSError as e:
            print(f"❌ 端口 {port} 被占用: {e}")
            print("   修改 TG_PORT 环境变量或 config.json 换一个端口")
            sys.exit(1)

    print_banner()
    # 并发槽位回收巡检：把"客户端已经走了但上游还在跑"的槽位及时收回，
    # 避免 active_concurrency 被卡死在 max_concurrency（全局 429 假死）
    threading.Thread(target=_reaper_loop, daemon=True).start()
    print(f"♻️  槽位回收巡检已启动（每 {REAPER_INTERVAL_S}s 一次）")
    # 上游模型清单巡检：删掉的模型要及时消失，坏掉的模型不要每 2 分钟骗一次往返
    if MODEL_REFRESH_INTERVAL_S > 0:
        threading.Thread(target=_model_refresh_loop, daemon=True).start()
        print(f"🔍 上游模型清单巡检已启动（每 {MODEL_REFRESH_INTERVAL_S}s 一次）")
    # 泳道保活：Ollama 类上游空闲 5 分钟就卸载模型，而它的 OpenAI 兼容接口不认
    # keep_alive，只能由网关定时拍 /api/generate 续命（MLX 侧靠 pin，自动跳过）
    if LANE_POOL.enabled and LANE_KEEPALIVE_S > 0:
        threading.Thread(target=_lane_keepalive_loop, daemon=True,
                         name="lane-keepalive").start()
        print(f"💓 泳道保活已启动（每 {LANE_KEEPALIVE_S}s 一次，keep_alive={LANE_KEEPALIVE_TTL}）")
    # Flash 运行时看门狗：上游是我们自己拉起的进程，崩了没有别的托管方管；
    # 而"有没有请求在飞"只有网关知道，所以巡检挂在这里（实现见 tg_watchdog.py）
    if WD_ENABLED:
        _wd_targets_resolved = _wd_targets()
        if _wd_targets_resolved:
            threading.Thread(target=_watchdog_loop, args=(_wd_targets_resolved,),
                             daemon=True, name="flash-watchdog").start()
        else:
            print("🐕 看门狗已启用但没有巡检目标（TG_WD_TARGETS 为空且无 flash-runtime.json），跳过")
    elif wd is None:
        print(f"⚠️ 看门狗不可用：tg_watchdog.py 未加载（{_WD_IMPORT_ERR}），上游崩了不会自动恢复")
    else:
        print("🐕 看门狗已关闭（TG_WD_ENABLED=0）")
    # 启动即拉一次清单：别等第一个请求来才发现模型已经变了
    try:
        GatewayHandler._refresh_model_caches(force=True)
    except Exception as e:
        log(f"⚠️ 启动时刷新模型清单失败: {type(e).__name__}: {e}")
    _install_graceful_stop(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        # 走和 SIGTERM 同一条收尾路径：先放端口，再等在飞请求
        print("\n🛑 收到停止信号，退出中...")
        threading.Thread(target=server.shutdown, daemon=True).start()
    finally:
        _wait_inflight_drain()


if __name__ == "__main__":
    main()
