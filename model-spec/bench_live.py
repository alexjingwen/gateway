"""维度零：真实负载下的 tok/s 与内存占用（全部自测，不采信静态推算）。

与 bench_speed / bench_memory 的区别：
  - bench_speed 的 decode_tps 优先取上游 timings（llama.cpp 自己报的数），
    Ollama/gmlx 没有该字段时用「总墙钟」估，被 prefill 稀释，低报。
    本脚本一律用**流式首/末 delta 的挂钟差**算纯 decode 段速度，上游数字只做交叉验证。
  - bench_memory 只在**空闲**时取一次 RSS 快照，且 gmlx/Ollama 的权重不在监听进程里。
    本脚本在请求**进行中**每 100ms 采样，取峰值增量，并把权重驻留与可回收部分分开报。

口径：
  decode_wall  = (completion_tokens - 1) / (t_末delta - t_首delta)
  prefill_wall = prompt_tokens / (t_首delta - t_发出)
  resident     = libproc PROC_PIDTASKINFO pti_resident_size（含 mmap 只读权重驻留）
  phys         = libproc proc_pid_rusage ri_phys_footprint（活动监视器口径：
                 含 Metal / wired / compressed，不含可回退的 clean file pages）
  归属          = 全程采样中 (峰值 - 基线) 最大的那个 llama-server/gmlx/ollama 进程

每次请求的 prompt 都加一个随机前缀，强制绕过 prompt cache，保证 prefill 是冷启动值。
"""
import json
import pathlib
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from spec_common import MODELS, NO_THINK, all_process_rss, _libproc

import ctypes

CHAR_TARGET = 10000          # 与 bench_speed 的 5k 档同规模
OUT_TOKENS = 200
WARMUP = 1
REPEAT = 2
SAMPLE_S = 0.1
BASE_S = 1.5                 # 请求前基线采样窗口
TAIL_S = 2.0                 # 请求后观察回落

_PROC_NAMES = ("llama-server", "gmlx", "ollama", "llama")


def phys_of(pid):
    """ri_phys_footprint；失败返回 None。"""
    lib = _libproc()
    buf = ctypes.create_string_buffer(512)
    if lib.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(4), buf) != 0:
        return None
    return int.from_bytes(buf.raw[16 + 8 * 7:16 + 8 * 8], "little")


def sys_avail_gib():
    """系统「可用」= Pages free + inactive，单位 GiB。"""
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return None
    vals = {}
    for line in out.splitlines():
        m = re.match(r"\s*(Pages [a-z ]+?):\s+([\d,]+)\.?", line)
        if m:
            vals[m.group(1)] = int(m.group(2).replace(",", ""))
    ps = re.search(r"page size of (\d+) bytes", out)
    page = int(ps.group(1)) if ps else 16384
    return round((vals.get("Pages free", 0) + vals.get("Pages inactive", 0)) * page / 2 ** 30, 2)


def ollama_native(key, max_tokens=OUT_TOKENS, chars=None):
    """Ollama 原生 /api/generate：拿 eval_count/eval_duration（真实生成计时）
    与 /api/ps 的 size / size_vram（Ollama 自报的实际内存占用）。"""
    spec = MODELS[key]
    body = {"model": spec["id"], "prompt": build_prompt(chars), "stream": False,
            "think": False, "options": {"num_predict": max_tokens, "temperature": 0.6}}
    req = urllib.request.Request(spec["host"] + "/api/generate",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=420) as r:
        d = json.load(r)
    el = time.perf_counter() - t0
    ec = d.get("eval_count") or 0
    ed = d.get("eval_duration") or 0          # ns
    pc = d.get("prompt_eval_count") or 0
    pd = d.get("prompt_eval_duration") or 0
    ps = {}
    try:
        with urllib.request.urlopen(spec["host"] + "/api/ps", timeout=10) as r:
            for m in (json.load(r).get("models") or []):
                if m.get("name") == spec["id"] or m.get("model") == spec["id"]:
                    ps = {"size_gib": round(m.get("size", 0) / 2 ** 30, 2),
                          "size_vram_gib": round(m.get("size_vram", 0) / 2 ** 30, 2)}
    except Exception:
        pass
    return {
        "elapsed_s": round(el, 3),
        "ttft_s": round(pd / 1e9, 3) if pd else None,
        "prompt_tokens": pc,
        "completion_tokens": ec,
        "decode_up": round(ec / (ed / 1e9), 1) if ed else None,
        "prefill_up": round(pc / (pd / 1e9), 1) if pd else None,
        "ollama_ps": ps,
    }


def sample_procs():
    """快照所有推理进程 (pid -> (name, rss, phys))。"""
    out = {}
    for pid, name, rss in all_process_rss(500):
        low = name.lower()
        if any(t in low for t in _PROC_NAMES):
            out[pid] = {"name": name, "rss": rss, "phys": phys_of(pid)}
    return out


class MemSampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.frames = []          # [(t_rel, {pid: {...}}, sys_avail_gib)]
        self._sys_cache = None
        self._n = 0

    def run(self):
        while not self.stop.is_set():
            if self._n % 2 == 0:      # vm_stat 每 200ms 一次，spawn 有开销
                self._sys_cache = sys_avail_gib()
            self._n += 1
            self.frames.append((time.perf_counter(), sample_procs(), self._sys_cache))
            time.sleep(SAMPLE_S)

    def window(self, t_from, t_to):
        return [f for f in self.frames if t_from <= f[0] <= t_to]


def build_prompt(chars=None):
    chars = chars or CHAR_TARGET
    nonce = uuid.uuid4().hex[:12]
    body = "分布式系统的核心权衡是延迟与一致性。" * max(1, chars // 18)
    # 随机前缀放最前，破坏公共前缀，避免 prompt cache 命中
    return "[run-%s]\n%s" % (nonce, body)


def call(key, max_tokens=OUT_TOKENS, chars=None):
    spec = MODELS[key]
    body = {
        "model": spec["id"],
        "messages": [{"role": "user", "content": build_prompt(chars)}],
        "max_tokens": max_tokens,
        "temperature": 0.6,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    body.update(NO_THINK)
    req = urllib.request.Request(
        spec["host"] + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})

    t0 = time.perf_counter()
    resp = urllib.request.urlopen(req, timeout=420)
    t_first = None
    usage = None
    timings = None
    chunks = 0
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            d = json.loads(payload)
        except Exception:
            continue
        if d.get("usage"):
            usage = d["usage"]
        if d.get("timings"):
            timings = d["timings"]
        for ch in (d.get("choices") or []):
            dl = ch.get("delta") or {}
            if dl.get("content") or dl.get("reasoning_content") or dl.get("tool_calls"):
                chunks += 1
                if t_first is None:
                    t_first = time.perf_counter()
    t_end = time.perf_counter()

    u = usage or {}
    tm = timings or {}
    pt = u.get("prompt_tokens") or 0
    ct = u.get("completion_tokens") or 0
    if not ct:
        ct = chunks
    dec = None
    if ct > 1 and t_first and t_end - t_first > 0:
        dec = (ct - 1) / (t_end - t_first)
    pre = (pt / (t_first - t0)) if (pt and t_first and t_first > t0) else None
    return {
        "elapsed_s": round(t_end - t0, 3),
        "ttft_s": round(t_first - t0, 3) if t_first else None,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "chunks": chunks,
        "decode_wall": round(dec, 1) if dec else None,
        "prefill_wall": round(pre, 1) if pre else None,
        "decode_up": round(tm["predicted_per_second"], 1) if tm.get("predicted_per_second") else None,
        "prefill_up": round(tm["prompt_per_second"], 1) if tm.get("prompt_per_second") else None,
        # Ollama 流式按段批量推送，chunks << ct 时首末 delta 的挂钟差不能当 decode 时间
        "frame_batched": bool(ct and chunks and ct > 1.5 * chunks),
        "t0": t0,
        "t_end": t_end,
    }


def median(vals):
    vals = [v for v in vals if v is not None]
    return round(statistics.median(vals), 2) if vals else None


def main():
    result = {"schema": 1,
              "method": {"char_target": CHAR_TARGET, "out_tokens": OUT_TOKENS,
                         "warmup": WARMUP, "repeat": REPEAT, "sample_s": SAMPLE_S,
                         "cache_busting": "每请求随机前缀"},
              "models": {}}
    G = 2 ** 30

    for key in MODELS:
        print("=" * 72, flush=True)
        print("%s  %s" % (key, MODELS[key]["id"]), flush=True)
        for _ in range(WARMUP):
            try:
                r = call(key, max_tokens=32)
                print("  warmup pt=%s ct=%s ttft=%ss" % (
                    r["prompt_tokens"], r["completion_tokens"], r["ttft_s"]), flush=True)
            except Exception as e:
                print("  warmup ERROR %s" % e, flush=True)
                time.sleep(1)
        time.sleep(1.0)

        rows, mem_rows = [], []
        native = None
        for i in range(REPEAT):
            smp = MemSampler()
            smp.start()
            time.sleep(BASE_S)               # 基线窗口
            try:
                r = call(key)
            except Exception as e:
                smp.stop.set()
                smp.join()
                print("  run%d ERROR %s" % (i, e), flush=True)
                time.sleep(1)
                continue
            time.sleep(TAIL_S)               # 观察回落
            smp.stop.set()
            smp.join()
            rows.append(r)

            # 基线取请求前最后一个采样帧，峰值取请求全程
            pre_frames = [f for f in smp.frames if f[0] < r["t0"]]
            base = pre_frames[-1][1] if pre_frames else {}
            base_sys = pre_frames[-1][2] if pre_frames else None
            peak = {}
            for t, snap, _ in smp.frames:
                if not (r["t0"] - 0.2 <= t <= r["t_end"] + 0.3):
                    continue
                for pid, rec in snap.items():
                    cur = peak.get(pid)
                    if cur is None or (rec["rss"] or 0) > (cur["rss"] or 0):
                        peak[pid] = rec
            in_run_sys = [s for t, _, s in smp.frames
                          if r["t0"] <= t <= r["t_end"] and s is not None]
            min_sys = min(in_run_sys) if in_run_sys else None
            # 归属：rss 增量最大的 pid（同时给出该 pid 的 phys 峰值/基线）
            best = None
            for pid, rec in peak.items():
                b = base.get(pid) or {}
                d_rss = (rec["rss"] or 0) - (b.get("rss") or 0)
                if best is None or d_rss > best[1]:
                    best = (pid, d_rss, rec, b)
            if best:
                pid, d_rss, rec, b = best
                mem = {"pid": pid, "name": rec["name"],
                       "rss_base_gib": round((b.get("rss") or 0) / G, 2),
                       "rss_peak_gib": round((rec["rss"] or 0) / G, 2),
                       "d_rss_gib": round(d_rss / G, 2),
                       "phys_base_gib": round((b.get("phys") or 0) / G, 2),
                       "phys_peak_gib": round((rec.get("phys") or 0) / G, 2),
                       "sys_avail_base_gib": base_sys,
                       "sys_avail_min_gib": min_sys,
                       "sys_drop_gib": round(base_sys - min_sys, 2) if (base_sys and min_sys) else None}
                mem["d_phys_gib"] = round(mem["phys_peak_gib"] - mem["phys_base_gib"], 2)
            else:
                mem = None
            mem_rows.append(mem)
            print("  run%d pt=%5s ct=%3s/%3sch ttft=%5ss dec_wall=%6s dec_up=%6s "
                  "pre_wall=%6s | %s rss %s->%s phys %s->%s sys-avail %s->%s" % (
                      i, r["prompt_tokens"], r["completion_tokens"], r["chunks"],
                      r["ttft_s"], r["decode_wall"], r["decode_up"], r["prefill_wall"],
                      (mem or {}).get("name"), (mem or {}).get("rss_base_gib"),
                      (mem or {}).get("rss_peak_gib"), (mem or {}).get("phys_base_gib"),
                      (mem or {}).get("phys_peak_gib"), (mem or {}).get("sys_avail_base_gib"),
                      (mem or {}).get("sys_avail_min_gib")), flush=True)

        if key == "gptoss":
            # 流式帧批量推送会让墙钟法失真，改用 Ollama 原生 eval_duration / /api/ps
            try:
                native = ollama_native(key)
                print("  native eval %s tok in %s ms -> %s tok/s, ps=%s" % (
                    native["completion_tokens"],
                    round(native["completion_tokens"] / (native["decode_up"] or 1) * 1000),
                    native["decode_up"], native.get("ollama_ps")), flush=True)
            except Exception as e:
                print("  native ERROR %s" % e, flush=True)

        # 只采信「帧未被批量推送」且「输出跑满」的样本算 decode；短答/被截断的会虚高
        valid = [r for r in rows
                 if not r["frame_batched"] and r["completion_tokens"] >= 0.8 * OUT_TOKENS]
        cell = {
            "prompt_tokens": median([r["prompt_tokens"] for r in rows]),
            "completion_tokens": median([r["completion_tokens"] for r in rows]),
            "ttft_ms": median([r["ttft_s"] for r in valid]) and
                       median([r["ttft_s"] for r in valid]) * 1000,
            "decode_wall_tps": median([r["decode_wall"] for r in valid]),
            "decode_upstream_tps": median([r["decode_up"] for r in rows]),
            "prefill_wall_tps": median([r["prefill_wall"] for r in valid]),
            "prefill_upstream_tps": median([r["prefill_up"] for r in rows]),
            "valid_decode_samples": len(valid),
            "decode_source": "wall_clock_stream" if valid else "upstream_timings",
            "mem": {k: median([m[k] for m in mem_rows]) for k in
                    ("rss_base_gib", "rss_peak_gib", "d_rss_gib",
                     "phys_base_gib", "phys_peak_gib", "d_phys_gib",
                     "sys_avail_base_gib", "sys_avail_min_gib", "sys_drop_gib")}
                   if mem_rows and mem_rows[0] else None,
            "mem_pid": mem_rows[0]["pid"] if mem_rows and mem_rows[0] else None,
            "mem_name": mem_rows[0]["name"] if mem_rows and mem_rows[0] else None,
            "samples": len(rows),
        }
        if native:
            cell["decode_measured_tps"] = native["decode_up"]
            cell["prefill_measured_tps"] = native["prefill_up"]
            cell["decode_source"] = "ollama_eval_duration"
            cell["ollama_ps"] = native.get("ollama_ps")
            if native.get("ttft_s"):
                cell["ttft_ms"] = round(native["ttft_s"] * 1000, 1)
        else:
            cell["decode_measured_tps"] = cell["decode_wall_tps"]
            cell["prefill_measured_tps"] = cell["prefill_wall_tps"]
            if cell["decode_measured_tps"] is None:
                cell["decode_measured_tps"] = cell["decode_upstream_tps"]
                cell["decode_source"] = "upstream_timings_fallback"
        if cell["ttft_ms"]:
            cell["ttft_ms"] = round(cell["ttft_ms"], 1)
        result["models"][key] = cell
        time.sleep(2.0)

    path = pathlib.Path(__file__).parent / "live-perf.json"
    json.dump(result, open(path, "w"), indent=2, ensure_ascii=False)

    print("\n%-7s %6s %5s %8s %10s %10s %10s %9s %9s %9s %9s" % (
        "lane", "pt", "ct", "ttft_ms", "dec_meas", "dec_up", "pre_meas",
        "rss_GiB", "phys_GiB", "sysdrop", "src"), flush=True)
    for k, c in result["models"].items():
        m = c.get("mem") or {}
        print("%-7s %6s %5s %8s %10s %10s %10s %9s %9s %9s %9s" % (
            k, c["prompt_tokens"], c["completion_tokens"], c["ttft_ms"],
            c["decode_measured_tps"], c["decode_upstream_tps"], c["prefill_measured_tps"],
            m.get("rss_peak_gib"), m.get("phys_peak_gib"), m.get("sys_drop_gib"),
            c["decode_source"]), flush=True)
    print("\nsaved", path, flush=True)


if __name__ == "__main__":
    main()
