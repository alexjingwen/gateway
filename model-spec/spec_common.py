"""模型规格评测的公共工具：HTTP 调用、RSS、GGUF 元数据、KV 容量推算。

口径说明（写进最终 spec，避免虚假精确）：
- weights: GGUF 文件字节 / Ollama blob 字节，精确值。
- rss: 用 libproc proc_pidinfo 读"监听进程"驻留内存。llama-server 直接进程准确；
  Ollama 的权重在 runner 子进程、gmlx 的缓冲由 Metal 持有，监听进程 RSS 会低估，
  故同时记录 top-N 进程 RSS 供归因。
- kv: 从 GGUF 元数据按 K/V 双份 × 层 × KV 头 × head_dim × 2B(f16) 推算；
  默认 KV 为 f16（未指定 -ctk/-ctv 时 llama.cpp 的行为）。
"""
import ctypes
import ctypes.util
import json
import os
import pathlib
import struct
import time
import urllib.request

ROOT = pathlib.Path.home() / ".ollama-token-gateway" / "model-spec"
SPEC_PATH = ROOT / "model-spec.json"


def _load_gateway_key() -> str:
    """网关 API key 只从运行环境读取，绝不写进源码。

    查找顺序：TG_API_KEY 环境变量 → 本机 ~/.ollama-token-gateway/model-spec/.key
    （单行，600 权限，被 .gitignore 的 *.key 挡住）。都没有时返回空串——
    直连上游（via_gateway=False）不需要鉴权，评测照常可跑；
    只有经网关（:3000）请求时才必须提供。
    """
    env = (os.environ.get("TG_API_KEY") or "").strip()
    if env:
        return env
    key_file = ROOT / ".key"
    try:
        return key_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


GATEWAY_KEY = _load_gateway_key()

# 被测模型：都是当前 auto 候选池成员
MODELS = {
    "flash": {
        "id": "qwen3.8-flash-next",
        "label": "Qwen3.8-Flash-Next UD-Q4_K_XL",
        "host": "http://127.0.0.1:8090",
        "lane": "flash",
        "params_b": 122,
        "quant": "Q4_K_XL",
        "gguf": [str(pathlib.Path.home() / "models/qwen3.8-flash-next")],
        "note": "4 分片 + mtp drafter；Metal 缓冲不计入 RSS",
    },
    "gptoss": {
        "id": "gpt-oss:20b",
        "label": "gpt-oss:20b",
        "host": "http://127.0.0.1:11436",
        "lane": "gptoss",
        "params_b": 20,
        "quant": "MXFP4",
        "gguf": [],
        "note": "Ollama 第二实例；权重在 runner 子进程",
    },
    "mid": {
        "id": "qwen3-30b-a3b",
        "label": "Qwen3-30B-A3B Q4_K_M (MoE 3.3B active)",
        "host": "http://127.0.0.1:11437",
        "lane": "mid",
        "params_b": 30,
        "quant": "Q4_K_M",
        "gguf": [str(pathlib.Path.home() / "models/bench/Qwen3-30B-A3B-Q4_K_M.gguf")],
        "note": "llama-server 原生；-fa on -b 512 -ub 512",
    },
    "light": {
        "id": "qwen3-4b",
        "label": "Qwen3-4B Q4_K_M",
        "host": "http://127.0.0.1:11438",
        "lane": "light",
        "params_b": 4,
        "quant": "Q4_K_M",
        "gguf": [str(pathlib.Path.home() / "models/bench/Qwen3-4B-Q4_K_M.gguf")],
        "note": "llama-server 原生；-fa on -b 512 -ub 512",
    },
    # ---- 通用型候选：本机 Ollama 原生，均带视觉 ----
    "gemma4": {
        "id": "gemma4:latest",
        "label": "Gemma4 8B Q4_K_M (vision+audio)",
        "host": "http://127.0.0.1:11434",
        "lane": "gemma4",
        "params_b": 8,
        "quant": "Q4_K_M",
        "gguf": [],
        "note": "Ollama；caps=completion/vision/audio；131072 ctx",
    },
    "qwen38": {
        "id": "qwen3.8:27b",
        "label": "Qwen3.8-27B Q4_K_M (vision+tools)",
        "host": "http://127.0.0.1:11434",
        "lane": "qwen38",
        "params_b": 27.3,
        "quant": "Q4_K_M",
        "gguf": [],
        "note": "Ollama；caps=completion/vision/tools/thinking；262144 ctx",
    },
    "qwen25vl": {
        "id": "qwen2.5vl:3b",
        "label": "Qwen2.5-VL-3B Q4_K_M",
        "host": "http://127.0.0.1:11434",
        "lane": "qwen25vl",
        "params_b": 3.8,
        "quant": "Q4_K_M",
        "gguf": [],
        "note": "Ollama；128000 ctx；上一代视觉模型，作低价对照",
    },
}

# 只测指定模型（逗号分隔的 key），空 = 全量。配合各 bench 的 merge 逻辑，
# 加新模型时不必重跑已有四个（quality 全量一轮要一个多小时）。
def selected():
    raw = (os.environ.get("BENCH_ONLY") or "").strip()
    if not raw:
        return dict(MODELS)
    want = [x.strip() for x in raw.split(",") if x.strip()]
    bad = [x for x in want if x not in MODELS]
    if bad:
        raise SystemExit("BENCH_ONLY 含未知模型: %s（可选: %s）"
                         % (", ".join(bad), ", ".join(MODELS)))
    return {k: MODELS[k] for k in want}

NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}


# ---------------- HTTP ----------------

def chat(host, model, messages, max_tokens=64, temperature=0.2, extra=None,
         timeout=300, via_gateway=False):
    """OpenAI 兼容 chat；返回 (payload, elapsed_s)。"""
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    body.update(NO_THINK)
    if extra:
        body.update(extra)
    url = ("http://127.0.0.1:3000" if via_gateway else host) + "/v1/chat/completions"
    headers = {"Content-Type": "application/json"}
    if via_gateway:
        if not GATEWAY_KEY:
            raise RuntimeError(
                "经网关请求需要 API key：设置 TG_API_KEY 或写入 "
                + str(ROOT / ".key"))
        headers["Authorization"] = "Bearer " + GATEWAY_KEY
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    return data, time.time() - t0


def text_of(payload):
    try:
        return payload["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        return ""


def timing_of(payload):
    t = payload.get("timings") or {}
    u = payload.get("usage") or {}
    return {
        "prompt_tokens": u.get("prompt_tokens"),
        "completion_tokens": u.get("completion_tokens"),
        "prefill_tps": t.get("prompt_per_second"),
        "decode_tps": t.get("predicted_per_second"),
    }


# ---------------- RSS (libproc) ----------------

class _ProcTaskInfo(ctypes.Structure):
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


def _libproc():
    lib = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    lib.proc_listpids.restype = ctypes.c_int
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32,
                                  ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                 ctypes.c_void_p, ctypes.c_int]
    lib.proc_name.restype = ctypes.c_int
    lib.proc_name.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    return lib


def all_process_rss(limit=40):
    """枚举全部进程 RSS，按字节倒序。返回 [(pid, name, rss_bytes)]。"""
    lib = _libproc()
    PROC_ALL_PIDS, PROC_PIDTASKINFO = 1, 4
    n = lib.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
    if n <= 0:
        return []
    cnt = n // ctypes.sizeof(ctypes.c_int)
    buf = (ctypes.c_int * (cnt * 2))()
    got = lib.proc_listpids(PROC_ALL_PIDS, 0, buf, ctypes.sizeof(buf))
    if got <= 0:
        return []
    pids = [buf[i] for i in range(got // ctypes.sizeof(ctypes.c_int)) if buf[i] > 0]
    rows = []
    for pid in pids:
        info = _ProcTaskInfo()
        if lib.proc_pidinfo(pid, PROC_PIDTASKINFO, 0, ctypes.byref(info),
                            ctypes.sizeof(info)) > 0 and info.pti_resident_size > 0:
            rows.append((pid, "", info.pti_resident_size))
    rows.sort(key=lambda r: -r[2])
    out = []
    for pid, _, rss in rows[:limit]:
        nb = ctypes.create_string_buffer(64)
        name = ""
        if lib.proc_name(pid, nb, 64) > 0:
            name = nb.value.decode("utf-8", "replace")
        out.append((pid, name, rss))
    return out


def listener_pid(port):
    """从 lsof 取监听 PID（本沙箱可用；ps 受限）。"""
    import subprocess
    r = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-t"],
                       capture_output=True, text=True, timeout=10)
    ids = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
    return ids[0] if ids else None


def rss_of_pid(pid):
    lib = _libproc()
    info = _ProcTaskInfo()
    if lib.proc_pidinfo(pid, 4, 0, ctypes.byref(info), ctypes.sizeof(info)) > 0:
        return info.pti_resident_size
    return 0


# ---------------- GGUF 元数据 ----------------

def read_gguf_meta(path):
    """读 GGUF metadata KV（只处理标量与 string；array 按类型跳过）。"""
    out = {}
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic != b"GGUF":
            return out
        f.read(4)  # version
        f.read(8)  # tensor_count
        kv_count = struct.unpack("<Q", f.read(8))[0]

        def rd_str():
            n = struct.unpack("<Q", f.read(8))[0]
            return f.read(n).decode("utf-8", "replace")

        def rd_val(vtype):
            if vtype == 8:
                return rd_str()
            if vtype == 7:
                return bool(f.read(1)[0])
            if vtype in (0, 1):
                return struct.unpack("<B" if vtype == 0 else "<b", f.read(1))[0]
            if vtype in (2, 3):
                return struct.unpack("<H" if vtype == 2 else "<h", f.read(2))[0]
            if vtype in (4, 5, 6):
                fmt = {4: "<I", 5: "<i", 6: "<f"}[vtype]
                return struct.unpack(fmt, f.read(4))[0]
            if vtype in (10, 11, 12):
                fmt = {10: "<Q", 11: "<q", 12: "<d"}[vtype]
                return struct.unpack(fmt, f.read(8))[0]
            if vtype == 9:  # array: 跳过，不用于 KV 计算
                et = struct.unpack("<I", f.read(4))[0]
                n = struct.unpack("<Q", f.read(8))[0]
                sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4,
                         7: 1, 8: 0, 10: 8, 11: 8, 12: 8}
                if et == 8:
                    for _ in range(n):
                        rd_str()
                elif et in sizes:
                    f.read(sizes[et] * n)
                return None
            return None

        for _ in range(kv_count):
            key = rd_str()
            out[key] = rd_val(struct.unpack("<I", f.read(4))[0])
    return out


def kv_bytes_per_token(meta, element_bytes=2):
    """KV cache 字节/token = 2(K+V) × layers × kv_heads × head_dim × elem。

    GGUF 的架构键前缀随模型族变化（llama / qwen3 / gpt-oss / ...），
    必须从 general.architecture 动态取，不能硬编码 llama.*。
    """
    arch = meta.get("general.architecture")
    prefix = (str(arch) + ".") if arch else ""
    layers = meta.get(prefix + "block_count") or meta.get("llama.block_count")
    kv_heads = (meta.get(prefix + "attention.head_count_kv")
                or meta.get("llama.attention.head_count_kv"))
    dim = (meta.get(prefix + "attention.key_length")
           or meta.get(prefix + "attention.value_length")
           or meta.get("llama.attention.key_length"))
    if not (layers and kv_heads and dim):
        return None
    return int(2 * int(layers) * int(kv_heads) * int(dim) * element_bytes)


def dir_size_bytes(path):
    """目录内全部文件字节数；文件则直接返回其字节数。"""
    if not os.path.isdir(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total
