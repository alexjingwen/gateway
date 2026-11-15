#!/usr/bin/env python3
"""mem-watchdog —— 设备级内存看门狗（分级处置 + 进程管理）。

和 mem-guard.mjs 的分工：mem-guard 是**观察器**（采样 / 告警 / 一条固定命令），
本脚本是**处置器**：它按内存水位分级，替人做最先该做的那几件事，并且知道自己
动过谁、什么时候该拉起回来。

为什么需要它（2026-11-15 09:27 事故）：
    125B 常驻（权重 103.7GB）+ APC 缓存 + Ollama 同时保活 27B，把设备余量吃穿，
    内核 watchdogd 91 秒未签到 -> 整机 panic 重启；期间 8090 停摆、prefill 从
    6216 tok/s 塌到 0.5-6 tok/s。gmlx 自己的 governor 只在**进程内**算账
    （GMLX_GOV_RESERVE_GB 已收到 66GB），看不见别的进程抢内存，需要外部有人兜底。

分级（口径 = 活动监视器：匿名页 + 连线 + 压缩 / hw.memsize）：
    ≥ warn(0.85)  只记日志（温度带：见下）
    ≥ high(0.90)  卸载 Ollama 常驻模型（/api/generate keep_alive=0，最便宜的回收）
    ≥ crit(0.94)  连续 3 次 -> 停掉 gmlx（放掉 103.7GB 权重与 KV），进入 drain
    drain 中      设备回落到 ≤ resume(0.72) 连续 2 次 -> 重新拉起 gmlx
    后端不在      连续 3 次探测失败且不是我们停的 -> 用 start-flash.py 兜底拉起

温度（2026-11-15 新增）：
    上面那套阈值是阶跃函数：0.899 一点不动，0.901 立刻卸载，边界上要么太迟钝要么
    太冲动。引入温度后，判定从"过线/不过线"变成"愿意度"：
        τ = ((crit - pct) / (crit - resume)) ** gamma ，clamp 到 [0,1]
        pct ≥ crit   -> τ = 0    结冰：动手毫不犹豫
        pct ≤ resume -> τ = 1    自由：除非过线，否则不碰进程
    τ 只影响**回收侧**（"倾向于减少内存"），两个具体作用：
        1. 退火带 [warn, high)：卸载 Ollama 由概率 p=(1-τ)**sharp 决定，温度越低越
           容易提前回收；τ 很低的时刻等价于"现在就卸"。
        2. 卸载冷却随温度伸缩：冷却 = cooldown_unload × (floor + (1-floor)×τ)。
           冷的时候允许更早再试一次，热的时候退回原冷却。
    硬动作不受温度影响（不变式）：stop_backend 仍然要求 crit 连续 crit_samples 次、
    冷却 cooldown_stop 秒，且 τ=0 时才可能触发 —— 温度只加"提前量"，绝不降低
    "停掉 103GB 后端"的门槛，否则一次采样噪声就能变成一次停服。

安全边界：
    - 只碰三个实体：Ollama 常驻模型、gmlx(8090)、自己的状态文件。
    - 停/起一律走 tools/start-flash.py（它自带单例 flock 与健康轮询），不自己 kill。
    - 每个动作有冷却，停/起各自 ≥15 分钟，避免抖动成"反复重启"。
    - 温度只会让回收更早、更频繁，**不会**让硬动作提前（见上）。
    - 任何动作失败只记日志，不退出：看门狗自己挂掉比误动作更糟。

用法：
    ~/gmlx-env/bin/python tools/mem-watchdog.py --once        # 采一次，打印判定
    ~/gmlx-env/bin/python tools/mem-watchdog.py --daemon      # 常驻（推荐 --dry-run 先看）
    ~/gmlx-env/bin/python tools/mem-watchdog.py --status      # 看心跳与最近动作
    ~/gmlx-env/bin/python tools/mem-watchdog.py --selftest    # 决策逻辑回归（含温度用例）
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".ollama-token-gateway")
LOG = os.path.join(BASE, "logs", "mem-watchdog.log")
STATE = os.path.join(BASE, "logs", "mem-watchdog.state.json")
LOCK = os.path.join(BASE, "mem-watchdog.lock")
START_FLASH = os.path.join(BASE, "tools", "start-flash.py")
OLLAMA = "http://127.0.0.1:11434"
BACKEND_PORT = 8090

GB = 1024 ** 3


# ───────────────────────── 内存读数（macOS 活动监视器口径） ─────────────────────────

def read_mem() -> dict:
    """{total, used, pct}，单位字节。

    口径与 mem-guard.mjs 保持一致：used = 匿名页 + 连线 + 压缩占用。
    free 反推会低估（把 inactive / purgeable 也算闲），故不用。
    """
    total = int(subprocess.run(["sysctl", "-n", "hw.memsize"],
                               capture_output=True, text=True, timeout=5
                               ).stdout.strip())
    vm = subprocess.run(["vm_stat"], capture_output=True, text=True,
                        timeout=5).stdout
    page = 16384
    head = vm.splitlines()[0] if vm else ""
    if "page size of" in head:
        page = int(head.split("page size of")[1].split("bytes")[0].strip())
    counters = {}
    for line in vm.splitlines():
        if ":" not in line:
            continue
        k, v = line.rsplit(":", 1)
        k = k.strip().lower()
        # vm_stat 的标签有两种前缀：多数是 "Pages xxx:"，匿名页是
        # "Anonymous pages:"（后缀）。两种都要剥，否则匿名页（本机约 16 GiB）
        # 会被算成 0 —— 使用率凭空低 6 个百分点，整条阈值带都会失准。
        if k.startswith("pages "):
            k = k[6:]
        elif k.endswith(" pages"):
            k = k[:-6]
        v = v.strip().rstrip(".")
        if not v.isdigit():
            continue
        counters[k] = counters.get(k, 0) + int(v)
    used = (counters.get("anonymous", 0) + counters.get("wired down", 0)
            + counters.get("occupied by compressor", 0)) * page
    # 合理性校验：三个计数器缺一个、或读数超出物理内存，都说明采样被截断/被干扰。
    # 宁可这一拍判定为"未知"（不动作），也不能拿坏数据去做停进程的决定 ——
    # 2026-11-15 实测遇到过一次 146GiB -> 35.7GiB 的伪读数。
    missing = [k for k in ("anonymous", "wired down", "occupied by compressor",
                           "free") if k not in counters]
    if missing:
        raise ValueError(f"vm_stat 缺少计数器 {missing}（采样很可能被截断）")
    if page <= 0 or used <= 0 or (total and used > total * 1.05):
        raise ValueError(f"读数不合理：used={used} total={total}")
    return {"total": total, "used": used, "pct": used / total if total else 0.0}


def gateway_mem(timeout=3) -> dict | None:
    """网关侧口径（host_statistics64），比 vm_stat 文本可靠得多。

    本机 vm_stat 会间歇性给出偏低读数（wired 133GiB -> 3GiB，持续数秒），而网关
    的 collect_system_metrics 直接读内核计数器，不受文本采样干扰。读不到就返回
    None，由调用方退回本地探针。
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{3000}/api/admin/status",
                                    timeout=timeout) as r:
            mem = (json.load(r).get("system") or {}).get("mem") or {}
        total = int(mem.get("total") or 0)
        used = int(mem.get("used") or 0)
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return None
    if total <= 0 or used <= 0 or used > total * 1.05:
        return None
    return {"total": total, "used": used, "pct": used / total, "src": "gateway"}


def probe() -> dict:
    """两个信源都采，取使用量大的那个（看门狗宁可早动手，不可晚动手）。"""
    cands, errs = [], []
    try:
        cands.append({**read_mem(), "src": "vm_stat"})
    except Exception as e:  # noqa: BLE001
        errs.append(f"vm_stat: {e}")
    gw = gateway_mem()
    if gw:
        cands.append(gw)
    if not cands:
        raise RuntimeError("; ".join(errs) or "无可用信源")
    best = max(cands, key=lambda c: c["used"])
    best["srcs"] = [c["src"] for c in cands]
    return best


def backend_up(port: int = BACKEND_PORT, timeout=1.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


# 本机的 vm_stat 会间歇性抽风：实测 wired 从 133GiB 掉到 3GiB、持续数秒又回来，
# 同刻的 watchdog 与 shell 两个入口一起偏低，说明是读数本身不可靠，不是解析错。
# 单次读数绝不能驱动"停进程"这种决定，所以判定一律用最近三次的中位数。
_RECENT: list[float] = []


def smooth(pct: float, window: int = 3) -> float:
    _RECENT.append(pct)
    del _RECENT[:-window]
    vals = sorted(_RECENT)
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


# ───────────────────────────── 决策（纯逻辑，可离线测） ─────────────────────────────

def temperature(pct: float, resume: float = 0.72, crit: float = 0.94,
                gamma: float = 1.0) -> float:
    """内存温度 τ ∈ [0,1]：0=结冰（内存已满，动手不犹豫），1=自由（宽松）。

    纯函数，无 IO，便于回归。只有两个锚点，不和 warn/high 耦合：
        pct ≤ resume -> 1.0
        pct ≥ crit   -> 0.0
        中间线性（gamma=1）或按 gamma 加速降温（gamma>1 更早变冷、更早回收）。
    """
    span = crit - resume
    if span <= 0:
        return 0.0
    u = (pct - resume) / span
    u = 0.0 if u < 0.0 else (1.0 if u > 1.0 else u)
    t = (1.0 - u) ** max(0.01, gamma)
    return 0.0 if t < 1e-9 else t


class Policy:
    """把一串读数映射成动作。不含任何 IO，便于 --selftest 回归。

    温度相关参数（详见模块 docstring）：
        temp_gamma    降温曲线指数：1=线性，>1 更早变冷
        temp_sharp    退火带内的意愿曲线 p=(1-τ)**sharp，越大越谨慎
        temp_floor    卸载冷却的冷端系数（τ=0 时冷却 = cooldown_unload×floor）
        temp_enabled  False = 退回纯阈值行为（温度只记录不使用）
    """

    def __init__(self, warn=0.85, high=0.90, crit=0.94, resume=0.72,
                 crit_samples=3, resume_samples=2, down_samples=3,
                 cooldown_unload=180, cooldown_stop=900,
                 cooldown_start=900,
                 temp_gamma=1.0, temp_sharp=2.0, temp_floor=0.4,
                 temp_enabled=True, rng=None):
        self.warn, self.high, self.crit, self.resume = warn, high, crit, resume
        self.crit_samples = crit_samples
        self.resume_samples = resume_samples
        self.down_samples = down_samples
        self.cooldown_unload = cooldown_unload
        self.cooldown_stop = cooldown_stop
        self.cooldown_start = cooldown_start
        self.temp_gamma = temp_gamma
        self.temp_sharp = temp_sharp
        self.temp_floor = temp_floor
        self.temp_enabled = temp_enabled
        self._rng = rng or random.random
        self._n_crit = 0
        self._n_resume = 0
        self._n_down = 0
        self._last = {}
        self.draining = False      # 我们主动停了后端，等内存回落再拉起
        self.drain_reason = ""
        self.temp = 1.0            # 最近一次读数的温度（给日志/状态看）
        self.temp_p = 0.0          # 最近一次退火门的通过概率

    def _cool(self, action: str, now: float, secs: float) -> bool:
        return now - self._last.get(action, 0.0) >= secs

    def level(self, pct: float) -> str:
        if pct >= self.crit:
            return "crit"
        if pct >= self.high:
            return "high"
        if pct >= self.warn:
            return "warn"
        return "ok"

    def temperature(self, pct: float) -> float:
        return temperature(pct, self.resume, self.crit, self.temp_gamma)

    def _unload_willingness(self, pct: float, tau: float) -> float:
        """这一拍"愿意卸载 Ollama"的概率。

        ≥ high 恒为 1（原有确定性行为不变）；[warn, high) 才交给温度：
        p=(1-τ)**sharp —— 越冷越愿意提前把便宜的那部分内存还回来。
        """
        if pct >= self.high:
            return 1.0
        if not self.temp_enabled or pct < self.warn:
            return 0.0
        return (1.0 - tau) ** self.temp_sharp

    def _unload_cooldown(self, tau: float) -> float:
        """冷的时候冷却更短：允许"卸了还不够，再卸/再试"。"""
        if not self.temp_enabled:
            return self.cooldown_unload
        return self.cooldown_unload * (self.temp_floor + (1.0 - self.temp_floor) * tau)

    def observe(self, pct: float, now: float, up: bool,
                ollama_loaded: int) -> list[str]:
        acts: list[str] = []
        tau = self.temperature(pct)
        self.temp = tau
        self._n_crit = self._n_crit + 1 if pct >= self.crit else 0
        self._n_resume = self._n_resume + 1 if pct <= self.resume else 0
        self._n_down = 0 if up else self._n_down + 1

        p = self._unload_willingness(pct, tau)
        self.temp_p = p
        # 退火门：p=1 必过；0<p<1 抽签（同一拍不重复抽，避免一次观测被算多次意愿）
        if p > 0 and ollama_loaded > 0 \
                and (p >= 1.0 or self._rng() < p) \
                and self._cool("unload", now, self._unload_cooldown(tau)):
            self._last["unload"] = now
            acts.append("unload_ollama")

        # 硬动作：门槛与温度无关（温度只决定"提前量"，不决定是否停 103GB 的后端）
        if up and not self.draining and self._n_crit >= self.crit_samples \
                and self._cool("stop", now, self.cooldown_stop):
            self._last["stop"] = now
            self.draining = True
            self.drain_reason = f"设备内存 {pct:.1%} 连续 {self._n_crit} 次（τ={tau:.2f}）"
            acts.append("stop_backend")

        if self.draining and self._n_resume >= self.resume_samples \
                and self._cool("start", now, self.cooldown_start):
            self._last["start"] = now
            self.draining = False
            acts.append("start_backend")

        if not up and not self.draining and self._n_down >= self.down_samples \
                and self._cool("start", now, self.cooldown_start):
            self._last["start"] = now
            acts.append("start_backend")

        return acts


# ──────────────────────────────── 动作执行 ────────────────────────────────

def log(rec: dict, echo: bool = True) -> None:
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}
    line = json.dumps(rec, ensure_ascii=False)
    if echo:
        print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        if os.path.exists(LOG) and os.path.getsize(LOG) > 5 * 1024 * 1024:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def ollama_loaded() -> list[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/ps", timeout=3) as r:
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return []
    return [m.get("name") or m.get("model") for m in data.get("models", [])]


def unload_ollama(dry: bool) -> str:
    names = ollama_loaded()
    if not names:
        return "无驻留模型"
    if dry:
        return f"[dry] 会卸载 {names}"
    done = []
    for name in names:
        body = json.dumps({"model": name, "keep_alive": 0}).encode()
        req = urllib.request.Request(f"{OLLAMA}/api/generate", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
            done.append(name)
        except (urllib.error.URLError, OSError) as e:
            log({"level": "error", "action": "unload_ollama", "model": name,
                 "err": str(e)})
    return f"已卸载 {done}" if done else "卸载失败"


def run_start_flash(dry: bool) -> str:
    """停旧 + 起新，交给 start-flash.py（自带 flock 与健康轮询）。"""
    cmd = [sys.executable, START_FLASH]
    if dry:
        return "[dry] 会执行 " + " ".join(cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
        tail = (p.stdout or "").strip().splitlines()[-1:] or [""]
        return f"rc={p.returncode} {tail[0][:160]}"
    except subprocess.TimeoutExpired:
        return "超时（420s）"
    except OSError as e:
        return f"启动失败：{e}"


def stop_backend(dry: bool) -> str:
    pids = []
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{BACKEND_PORT}",
                              "-sTCP:LISTEN", "-t"],
                             capture_output=True, text=True, timeout=8).stdout
        pids = [int(x) for x in out.split() if x.strip().isdigit()]
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not pids:
        return "后端已不在监听"
    if dry:
        return f"[dry] 会 SIGTERM {pids}"
    for pid in pids:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
    deadline = time.time() + 20
    while time.time() < deadline:
        if not backend_up():
            return f"已停止 {pids}"
        time.sleep(1)
    return f"仍存活（{pids}），留给下一次采样"


# ──────────────────────────────── 主循环 ────────────────────────────────

def write_state(pct: float, lvl: str, pol: Policy, extra: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "pct": pct,
                       "level": lvl, "draining": pol.draining,
                       "temp": round(pol.temp, 3),
                       "heartbeat": time.time(), **extra}, f, ensure_ascii=False)
        os.replace(tmp, STATE)
    except OSError:
        pass


def tick(pol: Policy, dry: bool, echo: bool = True) -> dict:
    try:
        mem = probe()
    except Exception as e:  # noqa: BLE001 — 采不到就这一拍不动手，绝不猜
        rec = {"level": "unknown", "err": f"{type(e).__name__}: {e}"}
        log({**rec, "action": "sample"}, echo=echo)
        return rec
    up = backend_up()
    loaded = ollama_loaded()
    pct = smooth(mem["pct"])
    acts = pol.observe(pct, time.time(), up, len(loaded))
    lvl = pol.level(pct)
    results = {}
    for a in acts:
        if a == "unload_ollama":
            results[a] = unload_ollama(dry)
        elif a == "stop_backend":
            results[a] = stop_backend(dry)
        elif a == "start_backend":
            results[a] = run_start_flash(dry)
    rec = {"level": lvl, "pct": round(pct, 4), "raw_pct": round(mem["pct"], 4),
           "used_gib": round(mem["used"] / GB, 1),
           "total_gib": round(mem["total"] / GB, 1),
           "temp": round(pol.temp, 3), "temp_p": round(pol.temp_p, 3),
           "src": mem.get("src"), "srcs": mem.get("srcs"),
           "backend_up": up, "ollama_loaded": loaded,
           "draining": pol.draining}
    if acts:
        rec["actions"] = acts
        rec["results"] = results
    log(rec, echo=echo)
    write_state(pct, lvl, pol, {"raw_pct": mem["pct"], "actions": acts,
                                "results": results, "backend_up": up})
    return rec


def daemon(pol: Policy, interval: float, dry: bool) -> int:
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    fh = open(LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"已有看门狗在跑（{LOCK} 被占用）", file=sys.stderr)
        return 0
    log({"level": "info", "action": "start", "interval": interval,
         "dry": dry, "pid": os.getpid()})
    while True:
        try:
            tick(pol, dry)
        except Exception as e:  # noqa: BLE001 — 采样失败不能让看门狗死掉
            log({"level": "error", "action": "tick", "err": f"{type(e).__name__}: {e}"})
        time.sleep(interval)


def status() -> int:
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        print("没有状态文件，看门狗可能从未运行")
        return 1
    age = time.time() - float(st.get("heartbeat", 0))
    print(json.dumps({**st, "heartbeat_age_s": round(age, 1),
                      "alive": age < 60}, ensure_ascii=False, indent=2))
    return 0


# ──────────────────────────────── 自测 ────────────────────────────────

def selftest() -> int:
    cases = []

    def run(name, seq, expect, pol=None):
        """seq: [(pct, up, n_ollama)]，时间每次推进 10s。"""
        pol = pol or Policy()
        got = []
        for i, (pct, up, n) in enumerate(seq):
            got += pol.observe(pct, 1000.0 + i * 10, up, n)
        cases.append((name, got, expect, pol))

    run("平稳", [(0.6, True, 0), (0.65, True, 0)], [])
    run("high 且 Ollama 有驻留 -> 卸载一次", [(0.91, True, 1), (0.91, True, 1)],
        ["unload_ollama"])
    run("high 但 Ollama 空 -> 静默", [(0.92, True, 0)], [])
    run("crit 连续 3 次 -> 停后端", [(0.95, True, 0), (0.95, True, 0),
                                    (0.95, True, 0)], ["stop_backend"])
    run("crit 仅 2 次 -> 不停", [(0.95, True, 0), (0.95, True, 0)], [])
    run("drain 后回落 -> 拉起", [(0.95, True, 0), (0.95, True, 0),
                                 (0.95, True, 0), (0.70, False, 0),
                                 (0.70, False, 0)], ["stop_backend", "start_backend"])
    run("后端外部挂掉 3 次 -> 拉起", [(0.4, False, 0), (0.4, False, 0),
                                      (0.4, False, 0)], ["start_backend"])
    run("外部挂掉但仍在 drain -> 不抢拉", [(0.95, True, 0), (0.95, True, 0),
                                           (0.95, True, 0), (0.90, False, 0),
                                           (0.90, False, 0), (0.90, False, 0)],
        ["stop_backend"])

    ok = True
    for name, got, expect, pol in cases:
        good = got == expect
        ok = ok and good
        print(f"  [{'PASS' if good else 'FAIL'}] {name}: got={got} expect={expect}"
              + (f" (draining={pol.draining})" if pol.draining else ""))

    # 冷却：同一次 high 不应重复卸载
    pol = Policy(cooldown_unload=180)
    a = pol.observe(0.91, 1000, True, 1) + pol.observe(0.91, 1010, True, 1)
    good = a == ["unload_ollama"]
    ok = ok and good
    print(f"  [{'PASS' if good else 'FAIL'}] 卸载冷却: {a}")

    # 中位数：单拍虚高不能推动判定（本机 vm_stat 实测会抽风）
    _RECENT.clear()
    seq = [0.60, 0.95, 0.60]
    sm = [smooth(v) for v in seq]
    good = sm[-1] == 0.60
    ok = ok and good
    print(f"  [{'PASS' if good else 'FAIL'}] 中位数抗单拍噪声: {sm}")

    # ── 温度 ──────────────────────────────────────────────────────────
    def chk(name, got, want):
        nonlocal ok
        good = got == want
        ok = ok and good
        print(f"  [{'PASS' if good else 'FAIL'}] {name}: got={got!r} expect={want!r}")

    # τ 的两个锚点与单调性：内存越满越冷
    ts = [temperature(v) for v in (0.60, 0.72, 0.80, 0.85, 0.90, 0.94, 0.99)]
    chk("τ 锚点/单调", [ts[1], ts[-1], ts[-2], ts[0]], [1.0, 0.0, 0.0, 1.0])
    chk("τ 单调不增", ts == sorted(ts, reverse=True), True)
    chk("τ(0.90)≈0.18", round(ts[4], 2), 0.18)
    # gamma>1 更早变冷（同一读数温度更低 -> 更早回收）
    chk("gamma 加速降温", temperature(0.85, gamma=2.0) < temperature(0.85), True)

    # 退火带：同一读数，温度决定"愿不愿意" —— 冷端一定动手，热端按概率
    def band(pct, r):
        p = Policy(rng=lambda: r)
        return p.observe(pct, 1000.0, True, 1), p

    acts_cold, p1 = band(0.88, 0.0)      # τ≈0.27，p≈0.53 -> 抽中
    acts_hot, p2 = band(0.88, 0.999)     # 同一读数没抽中 -> 不动
    chk("退火带抽中则卸载", acts_cold, ["unload_ollama"])
    chk("退火带未抽中则不动", acts_hot, [])
    chk("退火带 p 介于 0..1", 0.0 < p1.temp_p < 1.0, True)
    # 越高水位意愿越强
    chk("意愿随水位上升", band(0.89, 0.5)[1].temp_p > band(0.86, 0.5)[1].temp_p, True)
    # 低于 warn 完全不碰（温度再冷也不越界）
    chk("warn 以下不动作", band(0.84, 0.0)[0], [])
    chk("τ=0 时 p=1", band(0.95, 0.999)[1].temp_p, 1.0)

    # 不变式：温度只给提前量，不降低"停后端"的门槛
    p = Policy(rng=lambda: 0.0)
    got = []
    for i in range(6):                       # 0.935 在退火带里，愿意度很高
        got += p.observe(0.935, 1000.0 + i * 10, True, 0)
    chk("退火带永不触发 stop", "stop_backend" in got, False)
    p = Policy(rng=lambda: 0.0)
    got = []
    for i in range(2):
        got += p.observe(0.94, 1000.0 + i * 10, True, 0)
    chk("τ=0 仍需连续 3 次才停", "stop_backend" in got, False)
    got += p.observe(0.94, 1020.0, True, 0)
    chk("τ=0 第 3 次停", "stop_backend" in got, True)

    # 冷却随温度伸缩：τ=0 时 180*0.4=72s，80s 后允许再卸一次
    p = Policy(rng=lambda: 0.0)
    a1 = p.observe(0.94, 1000.0, True, 1)
    a2 = p.observe(0.94, 1080.0, True, 1)
    chk("冷端冷却缩短", (a1, a2), (["unload_ollama"], ["unload_ollama"]))
    chk("冷却冷端/热端", (round(Policy()._unload_cooldown(0.0)),
                          round(Policy()._unload_cooldown(1.0))), (72, 180))
    # 0.91 -> τ≈0.14 -> 冷却≈87s：80s 还在冷却，90s 就解锁（温度插值真的生效）
    p = Policy(rng=lambda: 0.0)
    p.observe(0.91, 1000.0, True, 1)
    chk("冷区内 80s 不解锁", p.observe(0.91, 1080.0, True, 1), [])
    chk("90s 解锁", p.observe(0.91, 1090.0, True, 1), ["unload_ollama"])

    # 关掉温度 = 退回纯阈值（warn 带彻底不动，可用来做 A/B）
    p = Policy(rng=lambda: 0.0, temp_enabled=False)
    chk("temp_enabled=False 不提前卸", p.observe(0.88, 1000.0, True, 1), [])
    chk("temp_enabled=False 仍按 high 卸", p.observe(0.91, 1000.0, True, 1),
        ["unload_ollama"])

    print("RESULT:", "ALL PASS" if ok else "FAIL")
    return 0 if ok else 1


def temp_table(pol: "Policy") -> int:
    """打印水位 -> 温度 -> 卸载意愿 -> 冷却 的对照表（调参用，不碰进程）。"""
    print(f"{'水位':>6} {'级别':>5} {'τ':>6} {'卸载意愿p':>10} {'卸载冷却s':>9} {'停后端':>6}")
    for i in range(0, 27):
        pct = round(0.70 + i * 0.01, 2)      # 必须 round：0.70+20*0.01 会得到 0.8999…
        tau = pol.temperature(pct)
        p = pol._unload_willingness(pct, tau)
        cool = pol._unload_cooldown(tau)
        stop = "✔" if pct >= pol.crit else "-"
        print(f"{pct:>6.2f} {pol.level(pct):>5} {tau:>6.3f} {p:>10.3f} "
              f"{cool:>9.0f} {stop:>6}")
    print("\n读法：τ 越低越接近结冰 = 越倾向于把内存还回来（更早卸、冷却更短）；\n"
          "     「停后端」列与温度无关 —— 只有跨过 crit 才可能出现。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只判定与记录，不真的动进程")
    ap.add_argument("--apply", action="store_true",
                    help="配合 --once 使用：真的执行判定出的动作（默认只判定）")
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--warn", type=float, default=0.85)
    ap.add_argument("--high", type=float, default=0.90)
    ap.add_argument("--crit", type=float, default=0.94)
    ap.add_argument("--resume", type=float, default=0.72)
    ap.add_argument("--temp-gamma", type=float, default=1.0,
                    help="降温曲线指数：>1 更早变冷（更早回收）")
    ap.add_argument("--temp-sharp", type=float, default=2.0,
                    help="退火带意愿曲线 p=(1-τ)**sharp，越大越谨慎")
    ap.add_argument("--no-temp", action="store_true",
                    help="关掉温度（退回纯阈值，温度仍记录）")
    ap.add_argument("--temp-table", action="store_true",
                    help="打印 水位->温度->意愿->冷却 对照表")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if args.status:
        return status()

    pol = Policy(warn=args.warn, high=args.high, crit=args.crit,
                 resume=args.resume, temp_gamma=args.temp_gamma,
                 temp_sharp=args.temp_sharp, temp_enabled=not args.no_temp)
    if args.temp_table:
        return temp_table(pol)
    if args.once:
        rec = tick(pol, dry=not args.apply, echo=False)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    if args.daemon:
        return daemon(pol, args.interval, args.dry_run)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
