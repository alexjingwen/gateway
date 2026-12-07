#!/usr/bin/env python3
"""tg_watchdog —— 上游模型服务的运行时看门狗（零依赖、可独立复用）

从 token-gateway.py 抽出来的独立实现。之所以值得单独成文件：这套逻辑的难点
不在"探测 + 重启"，而在**不把自己弄死**——冷加载、长 prefill、抖动重试
这三个场景各有一条反直觉的判断（见下方「判据」）。

判据（默认值，均可用环境变量覆盖）：

    连续失败 N 次才动手            默认 3。**有请求在飞时阈值翻倍**——正在服务
                                   用户的进程不该被巡检打断。
    重启后静默观察期              默认 150s。必须大于上游冷启动时间：111 GB
                                   权重约 75s 才 ready，宽限设 30s 会让它判
                                   服务已死、再重启一次，形成自杀循环。
    端口在听但不响应多久判卡死     默认 300s。要覆盖冷加载 + 长 prefill。
    连续重启退避                  150 → 300 → 600 → 1200 → 1800s（封顶）。
    恢复后连续健康多久才清零       默认 300s。避免抖动期反复全速重试。

独立用法：

    import tg_watchdog as wd
    wd.configure(config_dir="/path/to/cfg",          # 读 flash-runtime.json / 放日志
                 inflight_fn=lambda: my_inflight,     # 有多少请求在飞（可不给）
                 log_fn=print)
    wd.loop(wd.targets())                             # 阻塞；或自己调 tick()

不 configure 也能跑：日志走 print、在飞数恒为 0、重启脚本找不到就只记日志。

只依赖标准库。Python 3.9+。
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple


# ─────────────────────────── 参数（import 期解析一次） ───────────────────────────
def _env_num(name: str, default, *, cast=int, minimum=None):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = cast(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and val < minimum:
        return default
    return val


WD_ENABLED = os.environ.get("TG_WD_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
WD_INTERVAL_S = _env_num("TG_WD_INTERVAL", 20, minimum=5)
WD_FAIL_THRESHOLD = _env_num("TG_WD_FAIL_THRESHOLD", 3, minimum=1)
WD_PROBE_TIMEOUT_S = _env_num("TG_WD_PROBE_TIMEOUT", 5.0, cast=float, minimum=1.0)
WD_GRACE_S = _env_num("TG_WD_GRACE", 150, minimum=30)
WD_HUNG_TIMEOUT_S = _env_num("TG_WD_HUNG_TIMEOUT", 300, minimum=60)
WD_BACKOFF_BASE_S = _env_num("TG_WD_BACKOFF_BASE", 150, minimum=30)
WD_BACKOFF_MAX_S = _env_num("TG_WD_BACKOFF_MAX", 1800, minimum=60)
WD_STABLE_RESET_S = _env_num("TG_WD_STABLE_RESET", 300, minimum=60)
WD_RESTART_TIMEOUT_S = _env_num("TG_WD_RESTART_TIMEOUT", 300, minimum=60)

# 只观察不动手：网关进程内那份巡检用它 —— 一个系统里只允许一个"真正会停/起进程"的
# 决策者（由 supervisor.py 担任），网关这份只负责把状态喂给 /health。
# 两边都是 actor 时，它们会各自判死、各自拉起，互相打断对方的重启。
WD_READONLY = os.environ.get("TG_WD_READONLY", "0").strip().lower() in (
    "1", "true", "yes", "on")

_LOCK = threading.Lock()
STATES: Dict[str, dict] = {}

# 外部依赖，全部可注入；默认值让本模块能独立跑
_CONFIG_DIR: Optional[pathlib.Path] = None
_LOG_FN: Optional[Callable[[str], None]] = None
_INFLIGHT_FN: Optional[Callable[[], int]] = None
_RESTART_SCRIPT: Optional[pathlib.Path] = None
_DRAIN_FN: Optional[Callable[[], bool]] = None
# 每个巡检目标各自的拉起命令：8090 走 start-flash.py、3000 走 start-gateway.py。
# 早先只有一个 _RESTART_SCRIPT，多目标时会拿同一份命令去拉所有服务（拉错服务比不拉更糟）。
_RESTART_CMD: Dict[str, List[str]] = {}


def configure(*, config_dir=None, log_fn=None, inflight_fn=None,
              restart_script=None, drain_fn=None, restart_cmd=None) -> None:
    """接上宿主项目的外部依赖。不调用也能跑（退化模式）。

    drain_fn 回答「现在是不是有人按计划停着后端」。内存看门狗在内存触顶时会主动
    停掉 gmlx 放内存，那属于**计划内关机**；本看门狗若照常判死后拉起，等于把它刚
    放掉的内存又抢回来，两边互相打架，而且把 OOM 风险重新引回来。
    """
    global _CONFIG_DIR, _LOG_FN, _INFLIGHT_FN, _RESTART_SCRIPT, _DRAIN_FN
    if config_dir is not None:
        _CONFIG_DIR = pathlib.Path(config_dir).expanduser()
    if log_fn is not None:
        _LOG_FN = log_fn
    if inflight_fn is not None:
        _INFLIGHT_FN = inflight_fn
    if restart_script is not None:
        _RESTART_SCRIPT = pathlib.Path(restart_script).expanduser()
    if drain_fn is not None:
        _DRAIN_FN = drain_fn
    if restart_cmd:
        _RESTART_CMD.update({k: [str(x) for x in v] for k, v in restart_cmd.items()})


def log(msg: str) -> None:
    if _LOG_FN is not None:
        _LOG_FN(msg)
        return
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _log_dir() -> pathlib.Path:
    base = _CONFIG_DIR if _CONFIG_DIR is not None else pathlib.Path("/tmp")
    return base / "logs"


# ─────────────────────────────── 探测 ───────────────────────────────
def targets() -> List[str]:
    """巡检目标。显式 TG_WD_TARGETS 优先，否则跟随 <config_dir>/flash-runtime.json 的端口。

    跟随配置文件而不是硬编码端口：换端口只改一处，不会去巡一个空端口。
    """
    raw = (os.environ.get("TG_WD_TARGETS") or "").strip()
    if raw:
        return [t.strip().rstrip("/") for t in raw.split(",") if t.strip()]
    if _CONFIG_DIR is None:
        return []
    try:
        with open(_CONFIG_DIR / "flash-runtime.json", encoding="utf-8") as f:
            port = int(json.load(f).get("port") or 0)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    return [f"http://127.0.0.1:{port}"] if port else []


def split(base: str) -> Tuple[str, int]:
    try:
        u = urllib.parse.urlsplit(base if "//" in base else "http://" + base)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
        return host, port
    except ValueError:
        return "127.0.0.1", 80


def tcp_alive(host: str, port: int, timeout: float = 1.5) -> bool:
    """端口有没有人在听。用 TCP 连接判断而不是 lsof：不 fork 子进程。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_OPENER: Optional[urllib.request.OpenerDirector] = None


def _opener() -> urllib.request.OpenerDirector:
    """探测专用的 opener：**显式空代理表**。

    为什么不能用裸 `urllib.request.urlopen`：默认 opener 在**每次请求时**读
    `HTTP_PROXY` / `HTTPS_PROXY`（macOS 上还会读系统代理），而被探对象永远是
    本机或内网的上游 —— 走代理必然失败。实测：一个完全健康的上游，只要进程环境里
    存在一个死代理，探测就报不健康；此后看门狗会重启一个没病的服务，重启完再探
    还是红，于是形成「健康时的自杀循环」。

    此前靠部署方在 plist 里写 `NO_PROXY=*` 规避，但那是**环境约定**，改一次 plist
    漏掉就复发（而且失败方向是最坏的：把健康判成死亡）。现在改成**代码保证**：
    `ProxyHandler({})` 让这条链路与代理配置彻底解耦。
    """
    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENER


# 探测路径：按"不枚举模型"优先排序。
#
# 为什么不再只用 /v1/models：Ollama 侧每次列举模型都会解析一遍元数据，对缺
# `tokenizer.chat_template` 的模型（本机 gemma4:latest）打一条 WARN。10s 一次巡检
# 即 7000 条/天，占 ollama-lane.log 的 48%，把真告警淹掉。
# `/health` 在 gmlx 与 llama-server 都有，Ollama 用 `/api/version`（都是轻量 liveness），
# 稳态命中第一个就返回，不再触碰模型枚举。
PROBE_PATHS = ("/health", "/api/version", "/v1/models")

# Ollama 根本没有 /health：对 11434/11436 先探它就是每 10s 白打一个 404。
# 实测 ollama-lane.log 74 万行里 31.9% 是这类心跳（23.6 万行），真告警被淹。
# 所以按后端类型决定顺序；另外记住"上次哪个端点成功过"，命中过的排最前面。
OLLAMA_PROBE_PATHS = ("/api/version", "/v1/models", "/health")
_GOOD_PATH: dict = {}


def _paths_for(base: str):
    b = base.rstrip("/")
    paths = (OLLAMA_PROBE_PATHS if (":11434" in b or ":11436" in b)
             else PROBE_PATHS)
    good = _GOOD_PATH.get(b)
    if good:
        return (good,) + tuple(p for p in paths if p != good)
    return paths


def probe(base: str) -> Tuple[bool, Optional[str]]:
    """按后端类型依次探端点，**任一 2xx 视为健康**。

    判据刻意取"任一"而不是"全部"：这是对旧判据（只看 /v1/models）的严格超集，
    不会因为换端点而把本来健康的实例判死 —— 那种误判会让看门狗重启一个没病的服务，
    重启完再判还是红，形成自杀式循环（2026-11-12 已踩过一次同类）。
    4xx/5xx 只代表"该后端没这个端点"或"暂时不适"，继续试下一个；连接层失败
    （拒绝/超时/DNS）换端点无意义，直接返回。
    """
    last_err: Optional[str] = None
    for path in _paths_for(base):
        try:
            req = urllib.request.Request(
                base + path, headers={"User-Agent": "tg-watchdog"})
            with _opener().open(req, timeout=WD_PROBE_TIMEOUT_S) as r:
                if 200 <= r.status < 300:
                    _GOOD_PATH[base.rstrip("/")] = path
                    return True, None
                last_err = f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 —— 连接层失败，换端点也救不回来
            return False, f"{type(e).__name__}: {e}"
    return False, last_err or "无可用探测端点"


def inflight_total() -> int:
    if _INFLIGHT_FN is None:
        return 0
    try:
        return int(_INFLIGHT_FN())
    except Exception:  # noqa: BLE001 —— 宿主计数坏了不该带崩巡检
        return 0


# ─────────────────────────────── 重启 ───────────────────────────────
def restart(base: str, st: dict) -> bool:
    """拉起上游。默认调 <config_dir>/tools/start-flash.py。

    刻意不在这里重建命令行：启动参数的事实来源是 flash-runtime.json，
    复制一份进看门狗迟早会漂移（症状是「手工起得动、自愈起不动」）。
    """
    cmd = _RESTART_CMD.get(base)
    if cmd:
        script = pathlib.Path(cmd[1]) if len(cmd) > 1 else None
    else:
        script = _RESTART_SCRIPT or (
            (_CONFIG_DIR / "tools" / "start-flash.py") if _CONFIG_DIR is not None else None)
        if script is not None:
            cmd = [sys.executable, str(script), "--timeout", str(WD_RESTART_TIMEOUT_S)]
    if not cmd or script is None or not script.exists():
        log(f"🚑 看门狗想重启 {base}，但找不到启动脚本 {script}")
        return False
    env = dict(os.environ)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    attempt = st["restarts"]
    try:
        log_dir = _log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "watchdog-restart.log"
        fh = open(log_path, "a", encoding="utf-8")
        fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 重启 {base}"
                 f"（第 {attempt} 次，原因：{st.get('last_error')}）=====\n")
        fh.flush()
        proc = subprocess.Popen(
            cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, env=env, close_fds=True)
        fh.close()  # 子进程已继承 fd，父进程这份关掉免得每次重启漏一个句柄
        log(f"🚑 {base} 不可用（{st.get('last_error')}），已拉起重启脚本 pid {proc.pid}"
            f"（第 {attempt} 次，日志 {log_path}）")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"🚑 重启 {base} 失败: {type(e).__name__}: {e}")
        return False


# ─────────────────────────── 状态机（核心） ───────────────────────────
def tick(base: str) -> None:
    st = STATES[base]
    now = time.time()
    host, port = split(base)
    ok, err = probe(base)
    st["last_check"] = now
    if ok:
        if st["state"] not in ("healthy", "init"):
            log(f"✅ {base} 已恢复（{st['state']} → healthy，累计重启 {st['restarts']} 次）")
        st["state"] = "healthy"
        st["fails"] = 0
        st["grace_fails"] = 0
        st["first_fail"] = 0.0
        st["last_ok"] = now
        st["last_error"] = None
        if not st["healthy_since"]:
            st["healthy_since"] = now
        if st["restarts"] and now - st["healthy_since"] >= WD_STABLE_RESET_S:
            log(f"🐕 {base} 已稳定 {int(now - st['healthy_since'])}s，重启退避计数归零")
            st["restarts"] = 0
        return

    st["last_error"] = err
    # 宽限期 / 退避期：只观察，**不计数**。冷加载期间健康检查本来就是红的。
    # 这里曾经是先 `fails += 1` 再 return，于是宽限期内每 20s 累加一次，
    # 150s 攒出 7~8 次「失败」，到点一次性判死 —— 告警时刻恒等于宽限期到期
    # 那一刻，看起来像「又崩了」，其实端口从未真的被连续判失败过。
    # 同理 first_fail 也不能在宽限期内落笔，否则卡死判定的计时起点是假的。
    if now < st["next_attempt"]:
        st["state"] = "starting"
        st["grace_fails"] = st.get("grace_fails", 0) + 1
        return
    st["fails"] += 1
    if not st["first_fail"]:
        st["first_fail"] = now

    alive = tcp_alive(host, port)
    # 有请求在飞时不轻易判死：131k 上下文的 prefill 可能把服务堵住几十秒，
    # 这时候杀掉它等于自杀。阈值翻倍，给它把手上活干完的机会
    need = WD_FAIL_THRESHOLD * (2 if inflight_total() else 1)
    if alive:
        if now - st["first_fail"] < WD_HUNG_TIMEOUT_S:
            st["state"] = "degraded"
            return
        reason = f"端口在监听但 {int(now - st['first_fail'])}s 无响应"
    else:
        if st["fails"] < need:
            st["state"] = "down"
            return
        reason = f"端口无监听（连续 {st['fails']} 次探测失败）"

    st["last_error"] = reason

    # 计划内停机优先：内存看门狗正在 drain 时，后端"死"是它主动造成的。
    # 这里只记账不动手（也不动 next_attempt），等 drain 结束后下一拍自然会重启。
    if _DRAIN_FN is not None:
        try:
            held = bool(_DRAIN_FN())
        except Exception:                      # 判定函数自己出错不该拖垮看门狗
            held = False
        if held:
            st["state"] = "held"
            st["last_error"] = f"{reason}（内存保护中，暂不重启）"
            return

    if WD_READONLY:
        # 只观察：把"本应重启"记进状态，绝不动进程。日志只在状态跃迁时打一次，
        # 否则每 20s 一条会把真正的告警淹掉。
        if st["state"] != "would_restart":
            log(f"👀 {base} 应重启（{reason}），只观察不动作"
                f"（TG_WD_READONLY=1，停/起归 supervisor）")
        st["state"] = "would_restart"
        st["fails"] = 0
        st["next_attempt"] = now + WD_GRACE_S
        return

    st["restarts"] += 1
    delay = min(WD_BACKOFF_BASE_S * (2 ** (st["restarts"] - 1)), WD_BACKOFF_MAX_S)
    st["next_attempt"] = now + max(delay, WD_GRACE_S)
    st["fails"] = 0
    st["grace_fails"] = 0
    st["first_fail"] = 0.0
    # `healthy_since` 的语义是「自**这一次**连续健康起」，不是「自上次重启起」。
    # 判死时必须清零：否则长跑数小时后再崩，恢复的第一探会拿几小时前的起点去比
    # STABLE_RESET_S，瞬间判定「已稳定」并把 restarts 归零 —— 退避 300/600/1200/1800
    # 与封顶全部失效，抖动期退化成每 150s 捅一次上游。线上留痕：
    #   [16:36:58] 🚑 8090 不可用（连续 3 次探测失败），已拉起重启脚本
    #   [16:37:18] 🐕 8090 已稳定 149972s，重启退避计数归零   ← 20 秒后判「已稳定 41.6 小时」
    st["healthy_since"] = 0.0
    st["state"] = "restarting"
    if not restart(base, st):
        st["state"] = "failed"


def init_states(targets_list: List[str], *, grace: Optional[float] = None) -> None:
    now = time.time()
    g = WD_GRACE_S if grace is None else grace
    with _LOCK:
        for base in targets_list:
            STATES[base] = {
                "state": "init", "fails": 0, "first_fail": 0.0, "restarts": 0,
                "last_check": 0.0, "last_ok": 0.0, "last_error": None,
                # 启动后先给一个宽限期：看门狗可能比运行时先起来，此时健康检查本来就红
                "next_attempt": now + g, "healthy_since": 0.0,
                # 宽限期内的失败单独记，不参与判死；有它才能区分
                # 「真的连续失败」和「只是启动还没好」
                "grace_fails": 0,
            }


def loop(targets_list: List[str], stop_event: Optional[threading.Event] = None) -> None:
    """阻塞巡检。stop_event 便于测试与优雅退出。"""
    init_states(targets_list)
    log(f"🐕 看门狗已启动（每 {WD_INTERVAL_S}s 巡检 {', '.join(targets_list)}，"
        f"失败 {WD_FAIL_THRESHOLD} 次判死 / 卡死 {WD_HUNG_TIMEOUT_S}s）")
    while True:
        if stop_event is not None:
            if stop_event.wait(WD_INTERVAL_S):
                return
        else:
            time.sleep(WD_INTERVAL_S)
        for base in targets_list:
            try:
                tick(base)
            except Exception as e:  # noqa: BLE001 —— 单点异常不该终止整轮巡检
                log(f"⚠️ 看门狗巡检 {base} 异常: {type(e).__name__}: {e}")


def snapshot() -> dict:
    """给 /health 用的巡检快照。不带敏感信息，可在无鉴权路径暴露。"""
    if not WD_ENABLED:
        return {"enabled": False}
    now = time.time()
    with _LOCK:
        items = {b: st for b, st in STATES.items()}
    out = {}
    for base, st in items.items():
        out[base] = {
            "state": st["state"],
            "fails": st["fails"],
            # 宽限期内的失败不参与判死，但要能看见 —— 否则「它在启动」和
            # 「它挂了」在 /health 里长得一样
            "grace_fails": st.get("grace_fails", 0),
            "restarts": st["restarts"],
            "last_check_ago_s": int(now - st["last_check"]) if st["last_check"] else None,
            "last_error": st["last_error"],
            "next_attempt_in_s": int(st["next_attempt"] - now) if st["next_attempt"] > now else 0,
        }
    return {"enabled": True, "interval_s": WD_INTERVAL_S, "targets": out}


if __name__ == "__main__":
    # 独立试用：python3 tg_watchdog.py [http://127.0.0.1:8090]
    tg = sys.argv[1:] or targets()
    if not tg:
        print("没有巡检目标：给一个地址，或设 TG_WD_TARGETS / 提供 config_dir")
        raise SystemExit(2)
    configure(config_dir=os.environ.get("TG_CONFIG_DIR"))
    try:
        loop(tg)
    except KeyboardInterrupt:
        print("\n已停止")
