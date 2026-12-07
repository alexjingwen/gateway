#!/usr/bin/env python3
"""bench_truth.py —— 可复现的在线实测：decode / prefill / ttft + 真实驻留内存。

为什么重写（而不是继续用 bench_live）：
  bench_live 的 5k 结果是「先 flash 后 gptoss」的单轮顺序测量，每格仅 2 个样本，
  无法区分「模型性能」与「测量顺序 / 内存压力 / 预热状态」。本脚本要的是可复现：

  1. 交替轮次：每个档位的每一轮，五条泳道按轮转顺序各跑一次。谁先谁后逐轮轮换，
     系统性漂移（page cache、内存压力）被均摊，不再出现"谁排在 flash 后面谁变慢"。
  2. 每档先丢 1 次预热：权重 page-in / kernel 编译不计入统计。
  3. 一轮一 prompt：同一轮内所有泳道收到**完全相同**的随机前缀文本，输入可比。
  4. 全部走流式，单次请求同时拿到三份真值：
       TTFT    首 token 到达的墙钟
       decode  引擎自报（llama.cpp timings.predicted_per_second /
               Ollama eval_duration）+ 逐 token 墙钟做交叉验证
       prefill 引擎自报 prompt_per_second + 墙钟交叉验证
     墙钟与自报偏差 >10% 会逐格标出，不静默取一。
  5. 内存：请求窗口内每 100ms 采 RSS 与 phys_footprint，报 idle / peak 两组。
  6. 自检：每格输出 n / min / max / CV，CV>15% 标 UNSTABLE。

用法：
    python3 bench_truth.py                 # 完整（约 12–15 分钟）
    python3 bench_truth.py --quick         # 每档 2 次，冒烟
    python3 bench_truth.py --lanes=flash,mid
"""
import ctypes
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

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS, NO_THINK, all_process_rss, rss_of_pid, listener_pid  # noqa: E402

G = 2 ** 30
LANES = ["flash", "gptoss", "mid", "light", "qwen4"]
OLLAMA_LANES = ("gptoss",)   # qwen4 是 Ollama 包里的 llama-server，走 OpenAI 方言
# 名义档位 → (填充字符数≈tokens×1.68, 输出 token 上限)
SIZES = [("1k", 1680, 200), ("5k", 8400, 200), ("15k", 25200, 120)]
REPS = {"1k": 4, "5k": 4, "15k": 3}
LAT_CHARS, LAT_TOKENS, LAT_REPS = 26, 24, 5
KEEP_ALIVE = "30m"
QUICK = "--quick" in sys.argv
BLOCKED = "--blocked" in sys.argv      # 分块：每条泳道连续跑，块间静置；避免跨泳道残留
GAP_S = 8


def _libproc():
    return ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")


def phys_of(pid):
    buf = ctypes.create_string_buffer(512)
    if _libproc().proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(4), buf) != 0:
        return None
    return int.from_bytes(buf.raw[16 + 8 * 7:16 + 8 * 8], "little")


def sys_avail_gib():
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    vals = {}
    for line in out.splitlines():
        m = re.match(r"\s*(Pages [a-z ]+?):\s+([\d,]+)\.?", line)
        if m:
            vals[m.group(1)] = int(m.group(2).replace(",", ""))
    ps = re.search(r"page size of (\d+) bytes", out)
    page = int(ps.group(1)) if ps else 16384
    return round((vals.get("Pages free", 0) + vals.get("Pages inactive", 0)) * page / G, 2)


def build_prompt(n_chars):
    """随机前缀在前，破坏 prompt cache；同一轮内所有泳道共用同一串。"""
    nonce = uuid.uuid4().hex[:10]
    body = "在分布式系统里延迟与一致性始终需要权衡，缓存、批量与并行各自解决一部分问题。" * (
        n_chars // 39 + 1)
    return "[seed-%s]%s" % (nonce, body[:n_chars])


def stream_call(key, prompt, out_tokens, timeout=300):
    """统一流式测量。返回 TTFT/e2e + 上游自报 decode/prefill + 逐 token 墙钟。"""
    spec = MODELS[key]
    lane = MODELS[key]["lane"]
    ollama = key in OLLAMA_LANES
    if ollama:
        url = spec["host"] + "/api/chat"
        body = {"model": spec["id"], "messages": [{"role": "user", "content": prompt}],
                "stream": True, "think": False, "keep_alive": KEEP_ALIVE,
                "options": {"num_predict": out_tokens, "temperature": 0.6}}
        headers = {"Content-Type": "application/json"}
    else:
        url = spec["host"] + "/v1/chat/completions"
        body = {"model": spec["id"], "messages": [{"role": "user", "content": prompt}],
                "max_tokens": out_tokens, "temperature": 0.6, "stream": True,
                "stream_options": {"include_usage": True}}
        body.update(NO_THINK)
        headers = {"Content-Type": "application/json"}

    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    t0 = time.perf_counter()
    t_first, t_last = None, None
    chunks, usage, timings, final = 0, None, None, {}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if ollama:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                msg = d.get("message") or {}
                if msg.get("content") or msg.get("thinking"):
                    chunks += 1
                    t_last = time.perf_counter()
                    if t_first is None:
                        t_first = t_last
                if d.get("done"):
                    final = d
            else:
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
                    if dl.get("content") or dl.get("reasoning_content"):
                        chunks += 1
                        t_last = time.perf_counter()
                        if t_first is None:
                            t_first = t_last
    t_end = time.perf_counter()

    if ollama:
        ct = final.get("eval_count") or chunks
        pt = final.get("prompt_eval_count") or 0
        ed, pd = final.get("eval_duration") or 0, final.get("prompt_eval_duration") or 0
        decode_up = round(ct / (ed / 1e9), 2) if ed else None
        prefill_up = round(pt / (pd / 1e9), 2) if pd else None
        source = "ollama_eval_duration"
        pt_total = pt
    else:
        u, tm = usage or {}, timings or {}
        ct = u.get("completion_tokens") or tm.get("predicted_n") or chunks
        pt = u.get("prompt_tokens") or ((tm.get("prompt_n") or 0) + (tm.get("cache_n") or 0))
        decode_up = round(tm["predicted_per_second"], 2) if tm.get("predicted_per_second") else None
        prefill_up = round(tm["prompt_per_second"], 2) if tm.get("prompt_per_second") else None
        source = "llamacpp_timings" if tm else "gmlx_stream_wall"
        pt_total = pt

    wall_dec = None
    if ct > 1 and t_first and t_last and t_last > t_first:
        wall_dec = round((ct - 1) / (t_last - t_first), 2)
    wall_pre = round(pt_total / (t_first - t0), 2) if pt_total and t_first and t_first > t0 else None
    batched = bool(ct and chunks and ct > 1.5 * chunks)

    return {
        "prompt_tokens": pt_total, "completion_tokens": ct, "chunks": chunks,
        "ttft_ms": round((t_first - t0) * 1000, 1) if t_first else None,
        "e2e_ms": round((t_end - t0) * 1000, 1),
        "decode_tps": decode_up or wall_dec,
        "prefill_tps": prefill_up or wall_pre,
        "decode_up": decode_up, "prefill_up": prefill_up,
        "decode_wall": wall_dec, "prefill_wall": wall_pre,
        "frame_batched": batched, "source": source,
    }


class Sampler(threading.Thread):
    """只采样已归因的 pid，避免 10Hz 扫全表造成 CPU 干扰。"""

    def __init__(self, pids):
        super().__init__(daemon=True)
        self.pids = set(pids)
        self.stop_ev = threading.Event()
        self.frames = []
        self._last_sys = None
        self._n = 0

    def run(self):
        while not self.stop_ev.is_set():
            if self._n % 10 == 0:
                self._last_sys = sys_avail_gib()
            self._n += 1
            snap = {}
            for pid in list(self.pids):
                rss = rss_of_pid(pid)
                if not rss:
                    continue
                snap[pid] = {"rss": rss, "phys": phys_of(pid)}
            self.frames.append((time.perf_counter(), snap, self._last_sys))
            time.sleep(0.1)

    def peak(self, t0, t1):
        best = {}
        for t, snap, _ in self.frames:
            if not (t0 <= t <= t1):
                continue
            for pid, rec in snap.items():
                cur = best.get(pid)
                if cur is None or (rec["rss"] or 0) > (cur["rss"] or 0):
                    best[pid] = rec
        return best

    def idle(self, t0, t1):
        acc = {}
        for t, snap, _ in self.frames:
            if not (t0 <= t <= t1):
                continue
            for pid, rec in snap.items():
                acc.setdefault(pid, []).append(rec)
        return {pid: {"rss": statistics.median([r["rss"] for r in v]),
                      "phys": (statistics.median([r["phys"] for r in v if r["phys"]])
                               if any(r["phys"] for r in v) else None)}
                for pid, v in acc.items()}

    def sys_min(self, t0, t1):
        vals = [s for t, _, s in self.frames if t0 <= t <= t1 and s is not None]
        return min(vals) if vals else None


def attribute(keys):
    """按监听端口定位权重宿主；Ollama 的监听进程不含权重，改用请求时 RSS 增量找 runner。

    llama-server 的权重是 mmap，请求前后 RSS 不变，ΔRSS 法对它无效（会归因成 0），
    所以优先用 listener_pid()；只有 gptoss（Ollama：server 监听、runner 持权重）用增量。
    """
    pids, names = {}, {}
    for key in keys:
        if key == "gptoss":
            continue                       # Ollama 的权重在 runner 子进程，见下
        port = int(MODELS[key]["host"].rsplit(":", 1)[1])
        pid = listener_pid(port)
        names.update({p: n for p, n, _ in all_process_rss(400)})
        print("  归因 %-7s pid=%-6d %-18s rss=%5.2f GiB" % (
            key, pid or -1, names.get(pid, "?"), (rss_of_pid(pid) or 0) / G), flush=True)
        if pid and rss_of_pid(pid):
            pids[key] = pid

    if "gptoss" in keys:
        # Ollama：监听进程(ollama)不含权重，runner 是独立的 llama-server 进程。
        # 取「不属于其它泳道监听端口、且 RSS 最大的 llama-server」作为 gptoss runner。
        used = set(pids.values())
        cand = sorted(((rss, pid) for pid, name, rss in all_process_rss(400)
                       if "llama" in name.lower() and pid not in used), reverse=True)
        if cand:
            pids["gptoss"] = cand[0][1]
        try:
            r = stream_call("gptoss", build_prompt(1680), 32)
            print("  归因 %-7s server=%-6s runner=%-6s %-18s rss=%5.2f dec=%s(%s)" % (
                "gptoss", listener_pid(11436), pids.get("gptoss"), 
                {p: n for p, n, _ in all_process_rss(400)}.get(pids.get("gptoss"), "?"),
                (rss_of_pid(pids.get("gptoss") or 0) or 0) / G,
                r["decode_tps"], r["source"]), flush=True)
        except Exception as e:
            print("  归因 gptoss 请求失败 %s" % e, flush=True)
    return pids, names


def wait_avail(need_gib, tries=3, pause=12.0):
    """内存保护预检：supervisor 在设备内存 94.7% 时会主动杀 backend，不能等它动手。"""
    for _ in range(tries):
        a = sys_avail_gib()
        if a is not None and a >= need_gib:
            return a
        print("  …可用内存 %.1f GiB < %.0f，等待 %.0fs（避免触发内存保护）"
              % (a or 0, need_gib, pause), flush=True)
        time.sleep(pause)
    return sys_avail_gib()


def stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    med = statistics.median(vals)
    cv = (statistics.pstdev(vals) / med * 100) if len(vals) > 1 and med else 0.0
    return {"n": len(vals), "median": round(med, 2), "min": round(min(vals), 2),
            "max": round(max(vals), 2), "cv_pct": round(cv, 1),
            "unstable": bool(cv > 15),
            "spread_pct": round((max(vals) - min(vals)) / med * 100, 1) if med else None}


def run_seq(keys, rep):
    return keys[rep % len(keys):] + keys[:rep % len(keys)]


def main():
    keys = LANES
    for a in sys.argv[1:]:
        if a.startswith("--lanes"):
            keys = a.split("=", 1)[1].split(",") if "=" in a else LANES
    keys = [k for k in keys if k in MODELS]

    print("=" * 80, flush=True)
    print("归因阶段：确定每条泳道的权重宿主进程", flush=True)
    pids, names = attribute(keys)
    smp = Sampler(pids.values())
    smp.start()
    time.sleep(2.0)

    result = {"schema": 1, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "method": {
                  "design": "交替轮次 + 每档丢 1 次预热 + 全流式 + 引擎自报与墙钟双计",
                  "sizes_nominal": {t: {"chars": c, "out_tokens": o} for t, c, o in SIZES},
                  "reps": dict(REPS, latency=LAT_REPS),
                  "latency_probe": {"chars": LAT_CHARS, "out_tokens": LAT_TOKENS},
                  "same_prompt_within_round": True,
                  "cache_busting": "每轮随机前缀（破坏 prompt cache）",
                  "thinking": "disabled",
                  "host_ram_gib": 256.0,
              }, "models": {}}

    # ---- 1) 延迟探针：短 prompt、流式 ----
    print("\n" + "=" * 80 + "\n延迟探针 %d chars ×%d（第 1 轮丢弃）\n"
          % (LAT_CHARS, LAT_REPS), flush=True)
    lat = {}
    for rep in range(LAT_REPS):
        for key in run_seq(keys, rep):
            prompt = build_prompt(LAT_CHARS)
            try:
                r = stream_call(key, prompt, LAT_TOKENS, timeout=120)
            except Exception as e:
                print("  lat %-7s rep%d ERROR %s" % (key, rep, e), flush=True)
                continue
            if rep == 0:
                continue
            lat.setdefault(key, []).append(r)
            print("  lat %-7s rep%d ttft=%6.1f e2e=%6.1f ct=%-3s" % (
                key, rep, r["ttft_ms"] or 0, r["e2e_ms"], r["completion_tokens"]), flush=True)

    # ---- 2) 速度档位 ----
    for tag, n_chars, out_tokens in SIZES:
        reps = 2 if QUICK else REPS[tag]
        if BLOCKED:
            jobs = [(k, r) for k in keys for r in range(reps)]
            print("\n" + "=" * 80 + "\nsize=%s (~%d chars, out=%d) ×%d，分块：每条泳道连续跑，块间静置 %ds"
                  % (tag, n_chars, out_tokens, reps, GAP_S), flush=True)
        else:
            jobs = [(k, r) for r in range(reps) for k in run_seq(keys, r)]
            print("\n" + "=" * 80 + "\nsize=%s (~%d chars, out=%d) ×%d（第 1 轮预热，丢弃）"
                  % (tag, n_chars, out_tokens, reps), flush=True)
        prompts, prev_key = {}, None
        for key, rep in jobs:
            if BLOCKED and prev_key and key != prev_key:
                time.sleep(GAP_S)
            prev_key = key
            prompt = prompts.setdefault(rep, build_prompt(n_chars))   # 同一轮共用，输入可比
            if True:  # 内存预检 → 执行 → 归属采样
                need = {"1k": 12, "5k": 15, "15k": 22}[tag]
                avail = wait_avail(need)
                if avail is not None and avail < need - 6:
                    print("  %-7s %-4s rep%d SKIP：可用内存仅 %.1f GiB（保护阈值 %.0f）"
                          % (key, tag, rep, avail, need), flush=True)
                    result["models"].setdefault(key, {}).setdefault("skipped", {})[tag] = {
                        "reason": "sys_avail_too_low", "avail_gib": avail, "need_gib": need}
                    continue
                t0 = time.perf_counter()
                try:
                    r = stream_call(key, prompt, out_tokens)
                except Exception as e:
                    print("  %-7s %-4s rep%d ERROR %s" % (key, tag, rep, e), flush=True)
                    continue
                t1 = time.perf_counter()
                r.update({"discarded": rep == 0})
                peak = smp.peak(t0, t1).get(pids.get(key)) or {}
                r["mem_peak"] = {"rss_gib": round((peak.get("rss") or 0) / G, 2),
                                 "phys_gib": round((peak.get("phys") or 0) / G, 2)}
                r["sys_min_gib"] = smp.sys_min(t0, t1)
                result["models"].setdefault(key, {}).setdefault("runs", {}).setdefault(
                    tag, []).append(r)
                print("  %-7s %-4s rep%d pt=%6s ct=%-3s ttft=%8s dec=%7s/%7s pre=%7s "
                      "| e2e=%8s | rss=%5s phys=%5s%s" % (
                          key, tag, rep, r["prompt_tokens"], r["completion_tokens"],
                          r["ttft_ms"], r["decode_tps"], r["decode_wall"],
                          r["prefill_tps"], r["e2e_ms"],
                          r["mem_peak"]["rss_gib"], r["mem_peak"]["phys_gib"],
                          " [batched]" if r["frame_batched"] else ""), flush=True)

    # ---- 3) 静置内存 ----
    time.sleep(2.0)
    t_a = time.perf_counter()
    time.sleep(3.0)
    t_b = time.perf_counter()
    idle = smp.idle(t_a, t_b)
    smp.stop_ev.set()
    smp.join()

    # ---- 4) 汇总 ----
    for key in keys:
        rec = result["models"].setdefault(key, {})
        pid = pids.get(key)
        ir = idle.get(pid) or {}
        ollama_ps = None
        if key in OLLAMA_LANES:
            try:
                with urllib.request.urlopen(MODELS[key]["host"] + "/api/ps", timeout=10) as x:
                    for m in (json.load(x).get("models") or []):
                        if m.get("name") == MODELS[key]["id"]:
                            ollama_ps = {"size_gib": round(m.get("size", 0) / G, 2),
                                         "size_vram_gib": round(m.get("size_vram", 0) / G, 2),
                                         "context_length": m.get("context_length")}
            except Exception:
                pass
        rec["mem"] = {"pid": pid, "proc_name": names.get(pid),
                      "idle_rss_gib": round((ir.get("rss") or 0) / G, 2),
                      "idle_phys_gib": round((ir.get("phys") or 0) / G, 2),
                      "idle_max_gib": round(max(ir.get("rss") or 0, ir.get("phys") or 0) / G, 2),
                      "ollama_ps": ollama_ps}
        for tag in ("1k", "5k", "15k"):
            runs = [r for r in rec.get("runs", {}).get(tag, []) if not r["discarded"]]
            if not runs:
                continue
            rec.setdefault("summary", {})[tag] = {
                "prompt_tokens": stats([r["prompt_tokens"] for r in runs]),
                "completion_tokens": stats([r["completion_tokens"] for r in runs]),
                "decode_tps": stats([r["decode_tps"] for r in runs]),
                "decode_wall_tps": stats([r["decode_wall"] for r in runs]),
                "prefill_tps": stats([r["prefill_tps"] for r in runs]),
                "prefill_wall_tps": stats([r["prefill_wall"] for r in runs]),
                "ttft_ms": stats([r["ttft_ms"] for r in runs]),
                "e2e_ms": stats([r["e2e_ms"] for r in runs]),
                "mem_peak_rss_gib": stats([r["mem_peak"]["rss_gib"] for r in runs]),
                "mem_peak_phys_gib": stats([r["mem_peak"]["phys_gib"] for r in runs]),
                "sys_min_gib": stats([r["sys_min_gib"] for r in runs]),
                "source": runs[0]["source"],
                "frame_batched": any(r["frame_batched"] for r in runs),
            }
            rec["runs"][tag] = [{k: v for k, v in r.items()} for r in rec["runs"][tag]]
        lr = lat.get(key, [])
        rec["latency"] = {"ttft_ms": stats([r["ttft_ms"] for r in lr]),
                          "e2e_ms": stats([r["e2e_ms"] for r in lr]),
                          "runs": lr}

    # ---- 5) 交叉验证 ----
    print("\n" + "=" * 80 + "\n交叉验证 decode：自报 vs 逐 token 墙钟（|偏差|>10% 标 !）", flush=True)
    for key in keys:
        for tag in ("5k", "15k"):
            c = result["models"][key].get("summary", {}).get(tag) or {}
            up = (c.get("decode_tps") or {}).get("median")
            wl = (c.get("decode_wall_tps") or {}).get("median")
            if up and wl:
                dev = (wl - up) / up * 100
                print("  %-7s %-4s 自报=%7.1f 墙钟=%7.1f 偏差=%+6.1f%% %s%s" % (
                    key, tag, up, wl, dev, "!" if abs(dev) > 10 else "",
                    " [batched frames]" if c.get("frame_batched") else ""), flush=True)

    out = HERE / "truth-perf.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("\n%-7s %-5s %8s %9s %8s %8s %7s %7s %8s" % (
        "lane", "size", "pt", "decode", "prefill", "ttft_ms", "cv%", "rss", "phys"), flush=True)
    for key in keys:
        for tag in ("1k", "5k", "15k"):
            c = result["models"][key].get("summary", {}).get(tag) or {}
            if not c.get("decode_tps"):
                continue
            print("%-7s %-5s %8s %9s %8s %8s %7s %7s %8s%s" % (
                key, tag, c["prompt_tokens"]["median"], c["decode_tps"]["median"],
                c["prefill_tps"]["median"], c["ttft_ms"]["median"], c["decode_tps"]["cv_pct"],
                c["mem_peak_rss_gib"]["median"], c["mem_peak_phys_gib"]["median"],
                "  UNSTABLE" if c["decode_tps"]["unstable"] else ""), flush=True)
    print("\nsaved %s" % out, flush=True)


if __name__ == "__main__":
    main()
