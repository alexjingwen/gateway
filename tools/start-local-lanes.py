#!/usr/bin/env python3
"""拉起在本机直挂 GGUF 的 llama-server 泳道（mid / light）。

为什么不是把 GGUF 导入 Ollama：Ollama 的 OpenAI 兼容层不接受 `-fa on -b 512`
这类 llama.cpp 原生采样/批参数，且 Qwen3 在 Ollama 侧默认走 MTP draft + thinking，
实测 27B 因此从 30.0 tok/s 掉到 12.5 tok/s。原生 llama-server 能保留全部参数，
实测 Qwen3-30B-A3B 107 tok/s、Qwen3-4B 130 tok/s。

与网关的分工：
  · 本脚本只负责"进程在不在、参数对不对"；
  · 网关只负责"怎么调度它"（TG_LANES 里的 name|rank|cap@host）。
  LANES 里的 host/alias 必须与 TG_LANES 一致，两处对不上时网关会 404。

用法：
    python3 tools/start-local-lanes.py            # 两条都确保在跑（幂等）
    python3 tools/start-local-lanes.py --lane mid
    python3 tools/start-local-lanes.py --status
    python3 tools/start-local-lanes.py --stop
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request

BASE = pathlib.Path.home() / "models" / "bench"
LOGS = BASE / "logs"

LLAMA_SERVER = "/opt/homebrew/bin/llama-server"
# Qwen4 需要 0.40.21 及以后的 llama.cpp（Gated DeltaNet + QSA），
# /opt/homebrew 里的是 b10360（2026-08），加载会报 unknown architecture。
QWEN4_SERVER = str(pathlib.Path.home() / ".local/ollama-qwen4/bin/llama-server")

# 与 TG_LANES 中 mid=qwen3-30b-a3b|90|1@:11437 / light=qwen3-4b|85|1@:11438 对应。
# -fa on -b 512 -ub 512 是实测基准条件；-np 1 与泳道 cap=1 一致，避免上游排队翻倍。
COMMON = ["-c", "32768", "-np", "1", "-fa", "on", "-b", "512", "-ub", "512", "--jinja"]
LANES = {
    "mid": {"model": "Qwen3-30B-A3B-Q4_K_M.gguf", "alias": "qwen3-30b-a3b", "port": 11437},
    "light": {"model": "Qwen3-4B-Q4_K_M.gguf", "alias": "qwen3-4b", "port": 11438},
    "qwen4": {
        "path": str(pathlib.Path.home() /
                    "models/qwen4-35b-a3b/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"),
        "mmproj": str(pathlib.Path.home() / "models/qwen4-35b-a3b/mmproj-F16.gguf"),
        "alias": "qwen4-35b-a3b",
        "port": 11439,
        "binary": QWEN4_SERVER,
    },
}


def listening(port: int) -> bool:
    out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                         capture_output=True, text=True).stdout.split()
    return any(x.strip().isdigit() for x in out)


def healthy(port: int, timeout=2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def pids(port: int) -> list[int]:
    out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                         capture_output=True, text=True).stdout.split()
    return [int(x) for x in out if x.strip().isdigit()]


def start(name: str) -> int:
    lane = LANES[name]
    port = lane["port"]
    gguf = pathlib.Path(lane.get("path") or (BASE / lane["model"]))
    if not gguf.exists():
        print(f"❌ {name}: 模型文件缺失 {gguf}")
        return 1
    if listening(port):
        print(f"✅ {name}: 已在跑（:{port}）")
        return 0
    LOGS.mkdir(parents=True, exist_ok=True)
    # 刻意不加 --no-warmup：这两条泳道是常驻的，启动期多花几秒做预处理，
    # 换掉的是"重启后第一个真实用户吃下 Metal kernel 编译"的 6s 首请求。
    cmd = [lane.get("binary") or LLAMA_SERVER, "-m", str(gguf), "--alias", lane["alias"],
           "--host", "127.0.0.1", "--port", str(port)]
    if lane.get("mmproj"):
        cmd += ["--mmproj", lane["mmproj"]]
    cmd += COMMON
    fh = open(LOGS / f"{name}.log", "a", encoding="utf-8")
    # 必须 start_new_session：调用方的进程组退出时会连带杀掉它起的子进程，
    # 常驻服务不能挂在调用方的生命周期上。
    p = subprocess.Popen(cmd, cwd=str(BASE), stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    fh.close()
    deadline = time.time() + 180
    while time.time() < deadline:
        if healthy(port):
            print(f"✅ {name}: 已启动 pid={p.pid} :{port} alias={lane['alias']}")
            return 0
        if p.poll() is not None:
            print(f"❌ {name}: 进程退出 code={p.returncode}，见 {LOGS / (name + '.log')}")
            return 1
        time.sleep(1.0)
    print(f"⚠️ {name}: 180s 未就绪，pid={p.pid} 仍在跑")
    return 1


def status() -> int:
    for name, lane in LANES.items():
        port = lane["port"]
        print(f"{name:6s} :{port} listen={listening(port)!s:5s} health={healthy(port)!s:5s} "
              f"alias={lane['alias']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lane", choices=sorted(LANES), action="append")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop", action="store_true")
    a = ap.parse_args()
    if a.status:
        return status()
    targets = a.lane or sorted(LANES)
    if a.stop:
        for name in targets:
            for pid in pids(LANES[name]["port"]):
                try:
                    os.kill(pid, 15)
                    print(f"已停止 {name} pid={pid}")
                except ProcessLookupError:
                    pass
        return 0
    rc = 0
    for name in targets:
        rc |= start(name)
    return rc


if __name__ == "__main__":
    sys.exit(main())
