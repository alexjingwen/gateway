#!/usr/bin/env python3
"""按 plist 里的环境变量把 token-gateway 拉起来（脱离当前会话）。

为什么需要它：本机 launchd 的 bootstrap/load 一律返回
`5: Input/output error`（连最小 plist 也失败），所以 com.token-gateway.server
和 com.llama.flash-next 这两个 LaunchAgent 实际都用不上。为了不把环境变量
散落在命令行历史里（漏一个就换了一套行为），启动参数一律从 plist 读取，
plist 仍是唯一事实来源；真到 launchd 可用的机器上，直接 bootstrap 即可。

用法：
  python3 ~/.ollama-token-gateway/tools/start-gateway.py            # 起或重启
  python3 ~/.ollama-token-gateway/tools/start-gateway.py --status   # 只看状态
  python3 ~/.ollama-token-gateway/tools/start-gateway.py --dry-run  # 只打印环境

行为：
  · 先从监听端口上找出旧进程并 SIGTERM（优雅退出，等在飞请求落地）
  · 用 plist 的 EnvironmentVariables + ProgramArguments 启动新进程
  · 轮询 /health 直到就绪，打印 PID 与端口
"""
import json
import os
import plistlib
import signal
import socket
import subprocess
import sys
import time
import urllib.request

PLIST = os.path.expanduser("~/Library/LaunchAgents/com.token-gateway.server.plist")
LOG = "/tmp/token-gateway.log"
ERR = "/tmp/token-gateway.err.log"


def load_plist():
    with open(PLIST, "rb") as f:
        return plistlib.load(f)


def pids_on(port: int):
    """找出监听该端口的 pid（lsof 比 ps 更准，且本机 ps 被限制）。"""
    out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                         capture_output=True, text=True).stdout.split()
    return [int(x) for x in out if x.strip().isdigit()]


def health_ok(port: int, timeout=2.0) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def port_free(port: int, host: str = "0.0.0.0") -> bool:
    """端口是否真的能 bind。

    lsof 看不到监听 ≠ 能 bind：旧进程刚 SIGTERM、socket 尚在退出路径时，
    lsof 可能已返回空而内核仍拒绝 bind（EADDRINUSE），于是新进程起来就死，
    而 health 探测打到还没退干净的旧进程上，报出一个假的"启动成功"。
    所以判定必须落在 bind 本身。
    """
    wildcard = host in ("0.0.0.0", "::", "", "*")
    fam = socket.AF_INET6 if (":" in host or host == "::") else socket.AF_INET
    bind_host = "::" if wildcard and fam == socket.AF_INET6 else ("" if wildcard else host)
    s = socket.socket(fam, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((bind_host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    pl = load_plist()
    env = dict(os.environ)
    # 与 start-flash.py 同一个坑：沙箱 shim 经 PYTHONPATH 注入 sitecustomize.py，
    # 网关活得比发起它的工具调用更久，shim 随后失效（_BrokerProtocolError）。
    # 网关的生命周期与调用方无关，所以这里剥掉 shim 路径。
    _pp = [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
           if p and "sandbox-center-runtime-kit" not in p]
    if _pp:
        env["PYTHONPATH"] = os.pathsep.join(_pp)
    else:
        env.pop("PYTHONPATH", None)
    env.update({k: str(v) for k, v in (pl.get("EnvironmentVariables") or {}).items()})
    args = pl["ProgramArguments"]
    port = int(env.get("TG_PORT", "3000"))
    host = env.get("TG_HOST", "0.0.0.0")

    if "--dry-run" in sys.argv:
        for k in sorted(k for k in env if k.startswith(("TG_", "NO_PROXY", "no_proxy"))):
            print(f"  {k}={env[k]}")
        print("  argv:", " ".join(args))
        return 0

    old = pids_on(port)
    if "--status" in sys.argv:
        print(f"端口 {port}: pid {old or '无'}｜健康 {'ok' if health_ok(port) else 'unreachable'}")
        return 0

    for pid in old:
        print(f"停止旧进程 {pid} …")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    # 等的条件从"lsof 看不到 pid"改成"端口真的能 bind"：前者会在旧进程
    # 尚未释放 socket 时提前放行，导致新进程 bind 失败、health 命中旧进程假成功。
    deadline = time.time() + 30
    while time.time() < deadline and not port_free(port, host):
        time.sleep(0.3)
    if not port_free(port, host):
        leftover = pids_on(port)
        print(f"⚠️ 端口 {port} 仍不可用（pid={leftover or '无'}），未启动新进程")
        return 1

    log = open(LOG, "a")
    err = open(ERR, "a")
    p = subprocess.Popen(args, cwd=pl.get("WorkingDirectory") or None, env=env,
                         stdout=log, stderr=err, start_new_session=True)
    for _ in range(60):
        if health_ok(port):
            print(f"✅ 已启动 pid={p.pid} 监听 {host}:{port}")
            return 0
        if p.poll() is not None:
            print(f"❌ 进程退出 code={p.returncode}，看 {ERR}")
            return 1
        time.sleep(0.5)
    print(f"⚠️ 30s 内 /health 未就绪，pid={p.pid} 仍在跑，请查 {LOG}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
