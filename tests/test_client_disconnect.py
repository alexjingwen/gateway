#!/usr/bin/env python3
"""回归：客户端断开后，网关必须**秒级**放掉上游连接，而不是等满 read_timeout。

历史故障（2026-11-15 08:04~08:07 线上）：
  dsh 在 122.7s 放弃请求并断开，但上游 gmlx 还在跑 175s 的 prefill。
  网关主线程阻塞在 `resp.read(8192)`（上游不吐字节），既没写客户端也就发现不了断连，
  于是一路等到 read_timeout 才返回 —— 期间**串行锁一直被占着**：
    「串行排队 104.4s 后放行」「串行排队 214.1s 后放行」
  也就是客户端明明走了，后面的请求还在替它排队。

本用例用一个"只吐一个 chunk 就静默"的 stub 上游复现：
  · read_timeout 设成 120s（远大于测试窗口），保证"超时"不可能是通过原因
  · 客户端收完第一个 chunk 后主动 close()
  · 断言：stub 侧在几秒内观测到 EOF，且网关日志出现旁路探测记录

用法：python3 tests/test_client_disconnect.py
"""
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

urllib.request.getproxies = lambda: {}

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.environ.get("TG_SRC") or os.path.join(ROOT, "token-gateway.py")
PY = os.environ.get("TG_PY") or sys.executable
KEY = "sk-ollama-TEST-GONE-001"
MODEL = "test/gone-model"
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", name, ("  -- " + str(detail)) if detail else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ---------- stub：GET /v1/models 正常应答；POST 吐一个 chunk 后长时间静默 ----------
class Stub:
    def __init__(self):
        self.t_eof = None          # 聊天连接上观测到 EOF 的时刻
        self.t_chunk = None        # 吐出第一个 chunk 的时刻
        self.port = free_port()
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", self.port))
        self._srv.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        # 必须区分 GET /v1/models：网关要靠它同步模型清单，
        # 少了这一步请求会被判 404 model_not_found，测试就测不到断连逻辑。
        try:
            req = conn.recv(65536)
            if req.startswith(b"GET"):
                body = json.dumps({"data": [{"id": MODEL}],
                                   "models": [{"name": MODEL}]}).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                return
            body = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         b"Transfer-Encoding: chunked\r\n\r\n"
                         + b"%x\r\n" % len(body) + body + b"\r\n")
            self.t_chunk = time.time()
            # 之后静默：不再产生任何字节，模拟 gmlx 在长 prefill 里不出数据
            deadline = time.time() + 60
            while time.time() < deadline:
                r, _, _ = select.select([conn], [], [], 0.2)
                if r:
                    try:
                        if not conn.recv(65536):  # 消费分包到达的剩余请求体，才能观测 EOF
                            self.t_eof = time.time()
                            return
                    except OSError:
                        self.t_eof = time.time()
                        return
        except OSError:
            if self.t_chunk:
                self.t_eof = time.time()
        finally:
            try:
                conn.close()
            except OSError:
                pass


# ---------- 网关 ----------
def mk_cfg(port):
    d = tempfile.mkdtemp(prefix="gw-gone-%d-" % port)
    os.makedirs(d + "/logs", exist_ok=True)
    cfg = {
        "keys": {KEY: {"name": "t", "daily_tokens": 0, "monthly_tokens": 0, "qps": 100,
                       "rate_limited": False, "active": True, "created": "2026-11-15"}},
        "global": {"max_concurrency": 8, "allow_models": ["*"], "deny_models": [],
                   "listen_host": "127.0.0.1", "listen_port": port},
        "admin": {"token": ""},
    }
    json.dump(cfg, open(d + "/config.json", "w", encoding="utf-8"), ensure_ascii=False)
    return d


def start_gw(port, stub_port):
    d = mk_cfg(port)
    env = dict(os.environ)
    env.update({
        "TG_DISABLE_HTTPS": "1", "NO_PROXY": "*",
        "TG_CONFIG_DIR": d, "TG_LOG_DIR": d + "/logs",
        "TG_RAPID_MLX_HOSTS": "http://127.0.0.1:%d" % stub_port,
        "TG_RAPID_MLX_VLM_HOSTS": "http://127.0.0.1:%d" % stub_port,
        # 关键：超时远大于测试窗口，"通过"不可能来自超时
        "TG_READ_TIMEOUT": "120", "TG_VLM_READ_TIMEOUT": "120",
    })
    logf = open(d + "/srv.log", "wb")
    p = subprocess.Popen([PY, "-u", SRC], env=env, stdout=logf, stderr=subprocess.STDOUT)
    for _ in range(80):
        time.sleep(0.25)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return p, d
        except OSError:
            if p.poll() is not None:
                break
    raise RuntimeError("网关未启动:\n" + open(d + "/srv.log", errors="replace").read()[-800:])


def main():
    if not os.path.exists(SRC):
        print("找不到被测文件:", SRC)
        return 2
    stub = Stub()
    port = free_port()
    p, d = start_gw(port, stub.port)
    try:
        body = json.dumps({"model": MODEL, "stream": True,
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = (b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Authorization: Bearer " + KEY.encode() + b"\r\n"
               b"Content-Type: application/json\r\nContent-Length: "
               + str(len(body)).encode() + b"\r\n\r\n" + body)
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(req)
        got = b""
        while b'data: ' not in got and len(got) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            got += chunk
        check("收到首个 chunk", b"data: " in got, got[:60])
        # 等 stub 确实吐过 chunk，再断开客户端（此时网关上没有后续写，只能靠旁路探测）
        for _ in range(50):
            if stub.t_chunk:
                break
            time.sleep(0.1)
        check("stub 已吐 chunk", stub.t_chunk is not None)
        t_close = time.time()
        s.close()

        # 给旁路探测线程一点时间（轮询 0.5s）+ 关连接
        for _ in range(80):
            if stub.t_eof:
                break
            time.sleep(0.1)
        waited = (stub.t_eof - t_close) if stub.t_eof else None
        check("上游连接已被主动关闭", stub.t_eof is not None, "t_eof=%s" % stub.t_eof)
        check("关闭延迟 < 6s（而非等满 120s 超时）", waited is not None and waited < 6,
              "%.1fs" % waited if waited is not None else "未观测到 EOF")

        log = open(d + "/srv.log", errors="replace").read()
        check("日志记录旁路探测", "旁路探测到客户端已断开" in log,
              [l.strip() for l in log.splitlines() if "旁路探测" in l][:1])
        # 竞态回归：旁路线程若也去调 resp.close()，会和主线程的 `with resp:` 抢
        # HTTPResponse._close_conn()，实测报 'NoneType' object has no attribute 'close'
        bad = [l.strip() for l in log.splitlines()
               if "转发过程异常" in l or "NoneType" in l]
        check("无「转发过程异常 / NoneType」竞态", not bad, bad[:2])
    finally:
        p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()
        shutil.rmtree(d, ignore_errors=True)

    print("\n== 汇总 ==")
    ok = sum(1 for _, o in RESULTS if o)
    print("%d/%d 通过" % (ok, len(RESULTS)))
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
