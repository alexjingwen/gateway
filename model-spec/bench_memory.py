"""维度三：内存占用测量。

输出 memory.json，每个模型记录：
  weights_bytes  权重文件精确字节（GGUF 分片求和 / Ollama blob 求和）
  listener_rss   监听进程 RSS（llama-server 可据此归因；Ollama/gmlx 会低估）
  kv_bytes/token 从 GGUF 架构元数据推算（默认 f16）
  kv_at_ctx      KV(ctx_max) 的字节数
  top_rss        全机 Top RSS 进程快照，供 Ollama runner / Metal 缓冲归因
"""
import json
import os
import pathlib
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from spec_common import (MODELS, SPEC_PATH, all_process_rss, dir_size_bytes,
                         kv_bytes_per_token, listener_pid, read_gguf_meta,
                         rss_of_pid, selected)

CTX = {
    "flash": 131072,   # gmlx 配置；受实测限制，见 spec 备注
    "gptoss": 131072,
    "mid": 32768,
    "light": 32768,
    "gemma4": 131072,
    "qwen38": 262144,
    "qwen25vl": 128000,
}


def ollama_show(host, model):
    req = urllib.request.Request(
        host + "/api/show",
        data=json.dumps({"model": model}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def main():
    out = {}
    top = all_process_rss(40)
    top_rows = [{"pid": p, "name": n, "gib": round(b / 2 ** 30, 3)}
                for p, n, b in top]

    for key, spec in selected().items():
        rec = {"label": spec["label"], "id": spec["id"]}
        # --- 权重字节 ---
        # Ollama 泳道的权重在 blob 里、/api/show 无尺寸，走 /api/tags；
        # 多个实例同一端口段（11434/11436）都适用，不只 gptoss。
        if spec["host"].rstrip("/").endswith((":11434", ":11436")):
            try:
                d = ollama_show(spec["host"], spec["id"])
                # Ollama 的 /api/show 不含 blob size，用 /api/tags 的 size（精确字节）
                req = urllib.request.Request(spec["host"] + "/api/tags")
                with urllib.request.urlopen(req, timeout=15) as r:
                    tags = json.load(r)
                rec["weights_bytes"] = next(
                    (m["size"] for m in tags["models"] if m["name"] == spec["id"]), 0)
                rec["weights_source"] = "ollama /api/tags size"
                mi = d.get("model_info") or {}
                rec["ollama_arch"] = {
                    k: v for k, v in mi.items()
                    if any(x in k for x in ("block_count", "head_count_kv", "key_length",
                                            "context_length"))
                }
                rec["ollama_arch"]["kv_bytes_per_token"] = kv_bytes_per_token(mi)
            except Exception as e:
                rec["weights_bytes"] = 0
                rec["weights_error"] = str(e)
        else:
            paths = spec["gguf"]
            rec["weights_bytes"] = sum(dir_size_bytes(p) for p in paths
                                       if os.path.exists(p))
            rec["weights_source"] = "gguf files"

        # --- GGUF 架构 / KV ---
        kv = None
        meta_keys = {}
        for p in spec["gguf"]:
            if not os.path.exists(p):
                continue
            candidates = []
            if os.path.isdir(p):
                candidates = sorted(str(x) for x in pathlib.Path(p).glob("*.gguf"))
            else:
                candidates = [p]
            for c in candidates:
                m = read_gguf_meta(c)
                kv = kv_bytes_per_token(m)
                if kv:
                    meta_keys = m
                    break
            if kv:
                break
        if kv:
            rec["kv_bytes_per_token"] = kv
            rec["kv_source"] = "gguf metadata, f16 K+V"
            arch = meta_keys.get("general.architecture") or "llama"
            rec["arch"] = {
                "layers": meta_keys.get(arch + ".block_count"),
                "kv_heads": meta_keys.get(arch + ".attention.head_count_kv"),
                "head_dim": meta_keys.get(arch + ".attention.key_length"),
            }
        elif not spec["gguf"]:
            kv = rec.get("ollama_arch", {}).get("kv_bytes_per_token")
            rec["kv_bytes_per_token"] = kv
            rec["kv_source"] = "ollama /api/show model_info, f16 K+V"
        else:
            rec["kv_bytes_per_token"] = None
            rec["kv_source"] = "unavailable"
        rec["ctx_max"] = CTX[key]
        if kv:
            rec["kv_at_ctx_bytes"] = kv * CTX[key]

        # --- 监听进程 RSS ---
        port = int(spec["host"].rsplit(":", 1)[1])
        pid = listener_pid(port)
        rec["listener_pid"] = pid
        rec["listener_rss_bytes"] = rss_of_pid(pid) if pid else 0
        out[key] = rec
        print("%-7s weights=%7.2f GiB  kv/tok=%7s  kv@ctx=%6s GiB  listenerRSS=%5.2f GiB" % (
            key, rec["weights_bytes"] / 2 ** 30,
            kv if kv else "-",
            round(rec.get("kv_at_ctx_bytes", 0) / 2 ** 30, 2) if kv else "-",
            rec["listener_rss_bytes"] / 2 ** 30), flush=True)

    SPEC_PATH.parent.mkdir(parents=True, exist_ok=True)
    path = SPEC_PATH.parent / "memory.json"
    if path.exists() and len(out) < len(MODELS):
        try:
            prev = json.loads(path.read_text(encoding="utf-8")).get("models") or {}
        except Exception:
            prev = {}
        prev.update(out)
        out = prev
    json.dump({"schema": 1, "top_rss": top_rows, "models": out},
              open(path, "w"), indent=2, ensure_ascii=False)
    print("saved", path)


if __name__ == "__main__":
    main()
