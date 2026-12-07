#!/usr/bin/env python3
"""测 Ollama 模型冷加载耗时（memory.load_s）。

口径：同一条最小请求，冷请求的 TTFT 减去紧接着的热请求 TTFT，差值就是
"把权重从磁盘搬进内存"这段时间。用 TTFT 而不是墙钟总量，是因为生成段
（num_predict=1）与加载无关，热态那一份正好把它消掉。

为什么需要这个数：网关的 t_est 原先只含 prefill+decode，冷模型因此显得比
实际快——实测请求要等 2~20 秒加载，路由却按"立刻能出字"来比。

用法：
  python3 bench_load.py                # 测 spec 里所有 Ollama 承载的模型
  python3 bench_load.py --models gpt-oss:20b --repeat 2
  python3 bench_load.py --write        # 结果回写 model-spec.json

只动 Ollama 侧（/api/ps 会列出、可被 keep_alive=0 卸载的模型）。常驻泳道
（gmlx 与 llama-server）不测：它们是常驻进程，端口一通权重就在内存里，
没有"冷加载"这条路径。
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SPEC = Path(__file__).with_name("model-spec.json")

# 本地直连，必须显式清空代理变量——否则 HTTP_PROXY 会把 127.0.0.1 也截走
# （代理对 localhost 回 502，看起来像 Ollama 挂了）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _post(url, payload, timeout):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    return _OPENER.open(req, timeout=timeout)


def ps(host):
    """当前真正驻留的模型名集合（/api/ps 只列已加载的）。"""
    try:
        with _OPENER.open(host.rstrip("/") + "/api/ps", timeout=5) as r:
            return {m.get("name") for m in (json.loads(r.read() or b"{}").get("models") or [])}
    except Exception:
        return set()


def unload(host, model, wait_s=120):
    """把模型踢出内存，返回是否确认已卸载。"""
    try:
        _post(host.rstrip("/") + "/api/generate",
              {"model": model, "prompt": "", "keep_alive": 0}, 30).read()
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if model not in ps(host):
            return True
        time.sleep(0.5)
    return False


def ttft(host, model, num_predict=8, keep_alive="5m", timeout=600):
    """发一条最小流式请求，返回 (首 token 秒数, 结束秒数)。

    num_predict 不能取 1：gpt-oss 这类思考模型会把唯一那个 token 花在
    reasoning 上、content 为空，甚至直接 done——那样测不到"加载完开始出字"
    的时刻。取 8 个 token 让 content 一定非空，对热态基线的影响 <0.2s。
    """
    body = {"model": model, "prompt": "hi", "stream": True,
            "keep_alive": keep_alive,
            "options": {"num_predict": num_predict, "temperature": 0, "num_ctx": 2048}}
    t0 = time.time()
    first = done = None
    with _post(host.rstrip("/") + "/api/generate", body, timeout) as r:
        for line in r:
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if first is None and (d.get("response") or d.get("thinking")):
                first = time.time() - t0
            if d.get("done"):
                done = time.time() - t0
                break
    # 全程没吐字（预算全花在别处）时用 done 兜底：冷热都取同一口径仍能相减
    return (first if first is not None else done), done


def load_time(host, model, keep_alive="5m"):
    """冷/热两连测，返回 (load_s, cold_ttft, warm_ttft)。"""
    if not unload(host, model):
        raise RuntimeError(f"{model} 无法卸载（/api/ps 仍列出），加载耗时会失真")
    cold, _ = ttft(host, model, keep_alive=keep_alive)
    warm, _ = ttft(host, model, keep_alive=keep_alive)
    if cold is None or warm is None:
        raise RuntimeError(f"{model} 没有产出首 token")
    return max(0.0, cold - warm), cold, warm


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="*", default=None)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--write", action="store_true", help="回写 model-spec.json")
    ap.add_argument("--keep", action="store_true", help="测完保留模型驻留（默认卸载回原状）")
    args = ap.parse_args()

    spec = json.loads(SPEC.read_text())

    # 只挑 Ollama 承载、且当前真的能在 /api/ps 里被卸载的模型
    targets = []
    for key, m in (spec.get("models") or {}).items():
        host = ((m.get("endpoint") or {}).get("host") or "").rstrip("/")
        mid = (m.get("capabilities") or {}).get("id") or m.get("id")
        if not host or ":11434" not in host and ":11436" not in host:
            continue
        if args.models and key not in args.models and mid not in args.models:
            continue
        targets.append((key, host, mid))
    if not targets:
        print("没有可测的 Ollama 模型", file=sys.stderr)
        return 1

    before = {(h, m) for _k, h, m in targets if m in ps(h)}
    rows = {}
    for key, host, mid in targets:
        vals, colds, warms = [], [], []
        for _ in range(max(1, args.repeat)):
            try:
                ls, c, w = load_time(host, mid)
            except Exception as e:                       # noqa: BLE001
                print(f"  {key:10s} 跳过：{e}", file=sys.stderr)
                vals = []
                break
            vals.append(ls)
            colds.append(c)
            warms.append(w)
        if not vals:
            continue
        vals.sort()
        med = vals[len(vals) // 2]
        rows[key] = {"model": mid, "host": host, "load_s": round(med, 2),
                     "samples": [round(v, 2) for v in vals],
                     "cold_ttft_s": round(max(colds), 2), "warm_ttft_s": round(max(warms), 2)}
        print(f"  {key:10s} {mid:20s} load={med:6.2f}s  "
              f"(cold_ttft={max(colds):.2f}s warm_ttft={max(warms):.2f}s)  n={len(vals)}")

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    out = Path(__file__).with_name("load-bench.json")
    out.write_text(json.dumps({"measured_at": stamp,
                               "method": "cold_ttft - warm_ttft, /api/generate stream, num_predict=1",
                               "models": rows}, ensure_ascii=False, indent=2))
    print(f"→ {out}")

    if args.write and rows:
        for key, r in rows.items():
            mem = spec["models"].setdefault(key, {}).setdefault("memory", {})
            mem["load_s"] = r["load_s"]
            mem["load_basis"] = ("Ollama 冷/热 TTFT 差（%s）；冷加载=%s"
                                 % (stamp, r["samples"]))
        # 常驻泳道显式记 0：端口一通就在内存里，没有冷加载路径
        for key, m in (spec.get("models") or {}).items():
            host = ((m.get("endpoint") or {}).get("host") or "")
            if ":11434" in host or ":11436" in host:
                continue
            mem = m.setdefault("memory", {})
            mem.setdefault("load_s", 0.0)
            mem.setdefault("load_basis", "常驻进程（gmlx/llama-server）：端口可用即权重已驻留，无冷加载路径")
        SPEC.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
        print("已回写 model-spec.json")

    # 复原：测试前没驻留的，测完卸载掉，别把内存占着影响线上
    if not args.keep:
        for key, host, mid in targets:
            if (host, mid) not in before and mid in ps(host):
                unload(host, mid, wait_s=60)
                print(f"  ↺ 已卸载 {mid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
