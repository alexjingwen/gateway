#!/usr/bin/env python3
"""拉起 oMLX 本地推理服务（Qwen4-35B-A3B oQ4e-mtp，:8000）。

为什么需要这个脚本：`~/.omlx/bin/omlx serve` 是前台进程，早先由一次性工具调用里
`Popen(start_new_session=True)` 拉起，进程没有守护 —— 一旦被回收，网关侧只表现为
"候选少一个"，自动路由照常工作、日志也不报错（与 11-23 本地泳道静默缺位 19.5h
同类）。现纳入 supervisor 作为活动巡检目标，本脚本就是它的重启入口。

与网关的分工：
  · 本脚本只负责"进程在不在、起来没起来"；
  · 网关只负责"怎么调度它"（TG_LANES 的 qwen4omlx=qwen4-35b-a3b-omlx|92|1@:8000）。
    别名由 oMLX 侧 model_settings.json 的 model_alias 决定，改别名要两边同步。

用法：
    python3 tools/start-omlx.py            # 确保在跑（健康则幂等退出）
    python3 tools/start-omlx.py --status   # 只看状态
    python3 tools/start-omlx.py --dry-run  # 打印将执行的命令
"""
from __future__ import annotations

import argparse
import fcntl
import os
import signal
import subprocess
import sys
import time
import urllib.request

OMLX_BIN = os.path.expanduser("~/.omlx/bin/omlx")
MODEL_DIR = os.path.expanduser("~/.omlx/models")
HOST = "127.0.0.1"
PORT = 8000
LOG_PATH = os.path.expanduser("~/.omlx/logs/omlx-serve.log")
LOCK_PATH = os.path.expanduser("~/.ollama-token-gateway/start-omlx.lock")
HEALTH_PATH = "/health"

# 探测必须绕开代理：默认 opener 每次请求读 HTTP_PROXY，而对象永远是本机。
# 与 tg_watchdog._opener 同一理由（代理会把健康的本地服务探成红）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def port_pids(port: int) -> list[int]:
    r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                       capture_output=True, text=True)
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def healthy(timeout: float = 3.0) -> bool:
    try:
        with _OPENER.open(f"http://{HOST}:{PORT}{HEALTH_PATH}", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def build_env() -> dict:
    """剥掉沙箱 shim 并显式声明本地直连。

    沙箱 shim 经 PYTHONPATH 注入 sitecustomize.py：服务进程一旦比发起它的工具调用
    活得久，shim 就报 "_BrokerProtocolError: execution attempt 不存在或已关闭"，
    权重读不出来。服务的生命周期与调用方无关，必须剥干净。
    """
    env = dict(os.environ)
    pp = [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
          if p and "sandbox-center-runtime-kit" not in p]
    if pp:
        env["PYTHONPATH"] = os.pathsep.join(pp)
    else:
        env.pop("PYTHONPATH", None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env.setdefault("HOME", os.path.expanduser("~"))
    return env


def build_cmd() -> list[str]:
    return [OMLX_BIN, "serve", "--model-dir", MODEL_DIR,
            "--host", HOST, "--port", str(PORT), "--headless"]


def stop(port: int, wait: float = 12.0) -> bool:
    pids = port_pids(port)
    if not pids:
        return True
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + wait
    while time.time() < deadline:
        if not port_pids(port):
            return True
        time.sleep(0.5)
    for pid in port_pids(port):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    time.sleep(1)
    return not port_pids(port)


def status() -> int:
    ok = healthy()
    print(f"端口 {PORT}: {'健康' if ok else '不可用'} | 进程 {port_pids(PORT) or '无'} "
          f"| 模型目录 {MODEL_DIR}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="确保 oMLX 服务在跑（:8000）")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=int, default=180, help="等待健康检查的秒数")
    args = ap.parse_args()

    if args.status:
        return status()

    cmd = build_cmd()
    if args.dry_run:
        print(" ".join(cmd))
        return 0

    # 单例锁：watchdog 重启与人工调用可能并发，不加锁会互相停掉对方刚起的进程。
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock_fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"已有 oMLX 启动在进行（{LOCK_PATH} 被占用），本次退出")
        return 0

    if not os.path.exists(OMLX_BIN):
        print(f"❌ 找不到 oMLX CLI: {OMLX_BIN}")
        return 1
    if not os.path.isdir(MODEL_DIR):
        print(f"❌ 模型目录不存在: {MODEL_DIR}")
        return 1

    # 幂等：已经在跑且健康 → 直接成功（保留已加载权重与 KV 缓存）
    if healthy():
        print(f"✅ oMLX 已在跑（:{PORT}，pid {port_pids(PORT)}）")
        return 0

    if port_pids(PORT):
        print(f"检测到 {PORT} 被占用但健康检查未过，先停止…")
        if not stop(PORT):
            print(f"❌ 无法停止 {PORT} 上的旧进程")
            return 1

    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    log = open(LOG_PATH, "a")
    env = build_env()
    print(f"启动: {' '.join(cmd)}")
    log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start oMLX :{PORT} =====\n")
    log.flush()
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True,
                            env=env, close_fds=True)
    log.close()

    deadline = time.time() + args.timeout
    while time.time() < deadline:
        if healthy():
            pids = port_pids(PORT)
            print(f"✅ 服务就绪 http://{HOST}:{PORT} (pid {pids}) 日志 {LOG_PATH}")
            return 0
        if proc.poll() is not None:
            print(f"❌ oMLX 进程退出，返回码 {proc.returncode}，日志尾部：")
            try:
                with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
                    print("".join(f.readlines()[-20:]))
            except OSError:
                pass
            return 1
        time.sleep(1.5)

    print(f"❌ {args.timeout}s 内未通过健康检查（:{PORT}），日志 {LOG_PATH}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
