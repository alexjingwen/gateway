#!/usr/bin/env python3
"""下载 sentence-transformers/all-MiniLM-L6-v2（走 hf-mirror，绕开被 502 的 huggingface.co）。

默认只拉 sentence-transformers 正常运行所需的核心文件；onnx/openvino/tf 等衍生格式
可用 MINILM_EXTRAS=1 追加下载。文件带 Content-Length 校验，重复运行会跳过完整文件。
"""
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

MIRROR = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")
REPO = "sentence-transformers/all-MiniLM-L6-v2"
DEST = pathlib.Path(os.environ.get(
    "MINILM_DEST",
    str(pathlib.Path.home() / ".ollama-token-gateway" / "models" / "all-MiniLM-L6-v2")))
CORE = [
    "README.md",
    "config.json",
    "config_sentence_transformers.json",
    "data_config.json",
    "modules.json",
    "sentence_bert_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "vocab.txt",
    "model.safetensors",
    "1_Pooling/config.json",
]
EXTRAS = [
    "onnx/model.onnx",
    "onnx/model_O1.onnx",
    "onnx/model_O2.onnx",
    "onnx/model_O3.onnx",
    "onnx/model_O4.onnx",
    "onnx/model_qint8_arm64.onnx",
    "onnx/model_qint8_avx512.onnx",
    "onnx/model_qint8_avx512_vnni.onnx",
    "onnx/model_quint8_avx2.onnx",
    "openvino/openvino_model.bin",
    "openvino/openvino_model.xml",
    "pytorch_model.bin",
    "tf_model.h5",
]

# 显式禁用代理：本机 HTTP_PROXY 会把 huggingface.co 的 CONNECT 打回 502。
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "tg-minilm-downloader/1.0"})
    return OPENER.open(req, timeout=timeout)


def head_size(url):
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "tg-minilm-downloader/1.0"})
        with OPENER.open(req, timeout=60) as r:
            n = r.headers.get("Content-Length")
            return int(n) if n else None
    except Exception:
        return None


def download(rel):
    url = f"{MIRROR}/{REPO}/resolve/main/{rel}"
    out = DEST / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    expect = head_size(url)
    if out.exists() and (expect is None or out.stat().st_size == expect):
        print(f"[skip] {rel} ({out.stat().st_size} bytes)", flush=True)
        return True
    tmp = out.with_suffix(out.suffix + ".part")
    print(f"[down] {rel} expect={expect}", flush=True)
    t0 = time.time()
    last = 0
    try:
        with fetch(url) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done = f.tell()
                pct = int(done * 100 / expect) if expect else 0
                if pct >= last + 20:
                    last = pct
                    print(f"  {rel}: {done / 2**20:.1f} MiB / {pct}%", flush=True)
    except Exception as e:
        print(f"[FAIL] {rel}: {e}", flush=True)
        return False
    got = tmp.stat().st_size
    if expect is not None and got != expect:
        print(f"[FAIL] {rel}: size {got} != {expect}", flush=True)
        return False
    tmp.replace(out)
    print(f"[ok]   {rel} ({got} bytes, {time.time() - t0:.1f}s)", flush=True)
    return True


def main():
    wanted = list(CORE) + (list(EXTRAS) if os.environ.get("MINILM_EXTRAS") == "1" else [])
    DEST.mkdir(parents=True, exist_ok=True)
    ok = 0
    for rel in wanted:
        if download(rel):
            ok += 1
        else:
            print(f"[warn] 继续下载其余文件", flush=True)
    manifest = {
        "source": f"https://huggingface.co/{REPO}",
        "mirror": MIRROR,
        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "files": wanted,
        "ok": ok,
        "total": len(wanted),
    }
    (DEST / "download-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[done] {ok}/{len(wanted)} -> {DEST}", flush=True)
    return 0 if ok == len(wanted) else 1


if __name__ == "__main__":
    sys.exit(main())
