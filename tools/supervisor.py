#!/usr/bin/env python3
"""supervisor —— 唯一的安全看门狗：一个进程、一个决策点、一份状态。

合并前是两套各自为政：
  · 网关进程内 tg_watchdog（线程）：每 20s 探 8090，判死就 start-flash 拉起；
  · mem-watchdog（独立进程）：内存触顶时停 8090 / 卸载 Ollama，回落后再拉起。
两者都能停/起**同一个**进程，而且都住在被守护的对端旁边：网关一挂，网关里那份
看门狗跟着消失 —— 最需要它的时候恰好没有。

合并原则（不重写已经调好的判断）：
  · 活性判定沿用 tg_watchdog 的状态机：宽限期、在飞请求翻倍、卡死 300s、指数退避，
    每一条都是踩坑调出来的；
  · 内存策略沿用 mem-watchdog 的 Policy：纯逻辑，可离线回归；
  · 二者只在一处会师 —— 内存策略 drain 时，活性判定让路（state=held），不跟它抢，
    否则刚放掉的 103GB 会被立刻抢回来，OOM 风险原样复发；
  · 全系统只有一个 actor：网关那份改成只读（TG_WD_READONLY=1），只喂 /health。

用法：
    python3 tools/supervisor.py --status
    python3 tools/supervisor.py --once            # 只判定，不动进程
    python3 tools/supervisor.py --once --apply
    python3 tools/supervisor.py --daemon --interval 10
    python3 tools/supervisor.py --selftest

状态文件仍叫 logs/mem-watchdog.state.json：网关读它判断 drain，改名要两边同时改，
换不来任何收益，只换来一次不同步的风险。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent      # .../.ollama-token-gateway/tools
BASE = HERE.parent
LOGS = BASE / "logs"
STATE = LOGS / "mem-watchdog.state.json"            # 兼容路径，见模块 docstring
LOG = LOGS / "supervisor.log"
LOCK = BASE / "supervisor.lock"

FLASH = "http://127.0.0.1:8090"                     # 大模型后端（内存大户）
GATEWAY = "http://127.0.0.1:3000"                   # 网关（前端入口）
LANE = "http://127.0.0.1:11436"                     # 泳道实例（gpt-oss）
# 本地 llama-server 泳道。2026-12-07 之前它们只由 start-local-lanes.py 拉起、没有任何进程
# 守着：进程一死，网关侧只表现为"候选少一个"，自动路由照常工作、日志也不报错，于是可以
# 静默缺位几小时（11-23 那次 19.5 小时就是这么来的）。补进来才有"死了会被拉起来"。
MID = "http://127.0.0.1:11437"                      # 本地泳道（qwen3-30b-a3b）
LIGHT = "http://127.0.0.1:11438"                    # 本地泳道（qwen3-4b）
# 2026-12-25：oMLX 引擎的 Qwen4 泳道（网关 qwen4omlx，rank 92，带图 auto 首选）。
# 此前由一次性工具调用拉起、无守护：进程被回收后自动路由只是少一个候选，日志不报错，
# 与 11-23 本地泳道静默缺位同类。纳入巡检后死了会被 start-omlx.py 拉起来。
OMLX = "http://127.0.0.1:8000"                      # oMLX 本地推理（Qwen4-35B-A3B oQ4e）

# 2026-11-22 变更：3000 不再由 launchd 守 —— `com.token-gateway.server` 的 plist 与 launchd 里的
# 缓存环境变量互相打架（改 plist 不生效；旧 job 在 `spawn scheduled` 状态每 ~10s 抢一次 3000，
# 一有重启窗口就抢先起来）。bootout 后 bootstrap 恒定 EIO，本机无法再纳管，于是 job 移除，
# 3000 改由本进程兜底。原来"把 3000 加进来 = 造第二个 actor"的结论只对**launchd 在托管**时成立。
#
# 仍然保留互斥：若发现 launchd 里的同名 job 又被加载（别人手工 bootstrap 回来），
# `resolve_targets()` 会自动把 3000 让出去，绝不两边同时抢监听。
DEFAULT_TARGETS = [FLASH, LANE, MID, LIGHT, OMLX, GATEWAY]


# ─────────────────────────── 载入两个引擎 ───────────────────────────
def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _import_wd():
    """tg_watchdog 优先取 tools/ 下那份；公开仓库里它只在根目录，故回退到上一级。

    两份都存在时以 tools/ 为准（运行时的真实副本，带 drain_fn / WD_READONLY）。
    """
    for cand in (HERE / "tg_watchdog.py", BASE / "tg_watchdog.py"):
        if cand.exists():
            return _load("tg_watchdog", cand)
    raise SystemExit(f"找不到 tg_watchdog.py（试过 {HERE} 与 {BASE}）")


def _import_mw():
    return _load("mem_watchdog", HERE / "mem-watchdog.py")


# 引擎只加载一次：每拍重载既慢，又会让模块级状态（如源选择）反复重置。
_MW = None
_WD = None


def mw():
    global _MW
    if _MW is None:
        _MW = _import_mw()
    return _MW


def wd_engine():
    global _WD
    if _WD is None:
        _WD = _import_wd()
    return _WD


# ─────────────────────────────── 日志 ───────────────────────────────
_WRITE_FAIL = {"n": 0, "last": 0.0, "err": ""}


def _report_write_failure(where: str, err: OSError) -> None:
    """文件写入失败必须可见。

    为什么不能静默：2026-11-22 实测，supervisor 在沙箱内被拉起时 `open()` 被 broker 拒绝，
    `log()` 与 `write_state()` 双双走 `except OSError: pass` —— 进程照常打 stdout、照常读内存、
    照常做判定，但日志与心跳停在启动那一秒，18 分钟没人发现（`--status` 报 heartbeat 1051s，
    而 stdout 还在每秒输出）。看门狗最危险的失效不是崩溃，而是"看起来活着、实际写不了、
    也拉不起进程"。

    这里只做一件事：每分钟最多一次打到 stdout（fd 已继承，不经过 broker），并累计次数。
    """
    _WRITE_FAIL["n"] += 1
    _WRITE_FAIL["err"] = f"{type(err).__name__}: {err}"
    now = time.time()
    if now - _WRITE_FAIL["last"] < 60:
        return
    _WRITE_FAIL["last"] = now
    print(json.dumps({
        "t": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "level": "write_failed", "where": where,
        "err": _WRITE_FAIL["err"], "suppressed": _WRITE_FAIL["n"] - 1,
        "hint": "文件写入被拒（常见于在沙箱内启动）：判定仍在跑，但日志/心跳不会更新",
    }, ensure_ascii=False), flush=True)


def log(rec: dict, echo: bool = True) -> None:
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}
    line = json.dumps(rec, ensure_ascii=False)
    if echo:
        print(line, flush=True)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 5 * 1024 * 1024:
            os.replace(LOG, LOG.with_suffix(".log.1"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        _report_write_failure("log", e)


def write_state(rec: dict) -> None:
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        body = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "heartbeat": time.time(),
                **{k: v for k, v in rec.items() if k != "t"}}
        tmp = str(STATE) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False)
        os.replace(tmp, STATE)
    except OSError as e:
        # 心跳写不进去 = `--ensure` 会认为我死了；必须让它可见（见 _report_write_failure）。
        _report_write_failure("state", e)


# ───────────────────────── 目标 → 拉起命令 ─────────────────────────
def restart_cmd_map() -> dict:
    """每个目标各用各自的启动脚本。

    早先只有一个 restart_script，多目标时会拿同一份命令去拉所有服务 ——
    拉错服务比不拉更糟（会把 3000 的启动参数套到 8090 上）。
    """
    py = sys.executable
    out = {
        FLASH: [py, str(HERE / "start-flash.py"), "--timeout", "300"],
        GATEWAY: [py, str(HERE / "start-gateway.py")],
        # 无条件登记：没登记时 tg_watchdog.restart() 会回退到 start-flash.py，
        # 拿 8090 的启动命令去拉 8000 —— 比明确失败更糟。
        OMLX: [py, str(HERE / "start-omlx.py")],
    }
    lane = HERE / "start-ollama-lane.py"
    if lane.exists():
        out[LANE] = [py, str(lane)]
    # 本地 llama-server 泳道共用一个启动脚本，按泳道名而不是端口指定——
    # 脚本里的 LANES 才是模型/二进制/mmproj 的唯一事实来源。
    sl = HERE / "start-local-lanes.py"
    if sl.exists():
        out[MID] = [py, str(sl), "--lane", "mid"]
        out[LIGHT] = [py, str(sl), "--lane", "light"]
    return out


def _launchd_owns_gateway() -> bool:
    """launchd 里是否还挂着一个管 3000 的 job。

    为什么要查：`bootstrap` 在本机恒定 EIO，但 `bootout` 之后仍可能被别的脚本/手工加载回来。
    真出现那种情况，两边都以为自己在守 3000，重启窗口就是互相抢监听。宁可让出去。
    只读查询，失败（launchctl 不存在 / 非 macOS）一律当作"没人管"。
    """
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/com.token-gateway.server"],
                           capture_output=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_targets(arg: str | None) -> list[str]:
    if arg:
        ts = [t.strip().rstrip("/") for t in arg.split(",") if t.strip()]
    else:
        env = (os.environ.get("SUP_TARGETS") or "").strip()
        ts = ([t.strip().rstrip("/") for t in env.split(",") if t.strip()]
              if env else list(DEFAULT_TARGETS))
    # 只让出"确实有人守"的目标。
    #
    # 现状（2026-11-23 起）：`com.token-gateway.server` 的 plist 一直在
    # ~/Library/LaunchAgents，登录/重启会被自动加载回来（`bootout` 只活到下次重启），
    # 所以"让出 3000"已是稳态而非异常 —— 这里降级为 info，不再每轮/每次启动报 warn。
    # 让路仍然保留：万一 job 被 bootout，`_launchd_owns_gateway()` 变 False，
    # supervisor 会自动把 3000 收回来守，不会出现无人管。
    if GATEWAY in ts and _launchd_owns_gateway():
        log({"level": "info",
             "msg": f"{GATEWAY} 由 launchd job com.token-gateway.server 托管（稳态），supervisor 不接管"})
        ts = [t for t in ts if t != GATEWAY]
    return ts


def _mark_starting(wd, base: str, grace_s: float | None = None) -> None:
    """我们自己刚拉起某个目标 → 把它的状态机置于宽限期。

    不这么做的话，下一拍巡检会立刻探测失败，接着按"连续 3 次"判死再重启一次，
    形成"自己打自己"的重启循环。
    """
    st = wd.STATES.get(base)
    if st is None:
        return
    st["state"] = "starting"
    st["fails"] = 0
    st["grace_fails"] = 0
    st["first_fail"] = 0.0
    st["next_attempt"] = time.time() + (grace_s or wd.WD_GRACE_S)


# ─────────────────────────────── 一拍 ───────────────────────────────
def tick(pol, wd, targets, dry: bool, echo: bool = True) -> dict:
    rec: dict = {"dry": dry, "targets": targets}
    # dry-run 必须真的不动手：活性判定本身会拉起进程，光靠"内存动作传 dry"不够。
    if dry:
        wd.WD_READONLY = True

    # ① 内存读数。采不到或读数不合理 → 这一拍**不做任何破坏性动作**。
    #    本机 vm_stat 会间歇性抽风（wired 133GiB → 3GiB 持续数秒），
    #    拿坏读数去停进程就是把一次采样噪声变成一次停服。
    try:
        mem = mw().probe()
        pct = _smooth(mem["pct"])
    except Exception as e:  # noqa: BLE001
        rec.update({"level": "unknown", "err": f"{type(e).__name__}: {e}",
                    "action": "sample"})
        log(rec, echo)
        write_state(rec)
        return rec

    up = mw().backend_up()
    loaded = mw().ollama_loaded()
    acts = pol.observe(pct, time.time(), up, len(loaded))

    results: dict = {}
    for a in acts:
        if a == "unload_ollama":
            results[a] = mw().unload_ollama(dry)
        elif a == "stop_backend":
            results[a] = mw().stop_backend(dry)
        elif a == "start_backend":
            # 走看门狗自己的 detached 拉起（它已带 flock、日志、超时），
            # 不用 mem-watchdog 里那个同步 subprocess.run —— 那个会阻塞巡检最长 420s。
            st = wd.STATES.setdefault(FLASH, {"restarts": 0, "last_error": "mem-resume"})
            ok = False if dry else wd.restart(FLASH, st)
            results[a] = "[dry] 会拉起 8090" if dry else ("已拉起 8090" if ok else "拉起失败")
            _mark_starting(wd, FLASH)

    # ② 活性巡检。drain 时 tg_watchdog 自己会让路（drain_fn 由我们注入），
    #    所以这里不需要额外的 if。
    states = {}
    for base in targets:
        try:
            wd.tick(base)
            states[base] = wd.STATES[base]["state"]
        except Exception as e:  # noqa: BLE001 —— 单目标异常不该带崩整拍
            states[base] = "error"
            log({"level": "error", "target": base, "err": f"{type(e).__name__}: {e}"}, echo)

    lvl = pol.level(pct)
    rec.update({
        "level": lvl,
        "pct": round(pct, 4),
        "raw_pct": round(mem["pct"], 4),
        "used_gib": round(mem["used"] / (1024 ** 3), 1),
        "temp": round(pol.temp, 3),          # 内存温度：越低越倾向于回收
        "temp_p": round(pol.temp_p, 3),
        "src": mem.get("src"),
        "srcs": mem.get("srcs"),
        "draining": pol.draining,
        "drain_reason": pol.drain_reason,
        "backend_up": up,
        "ollama_loaded": loaded,
        "states": states,
    })
    if acts:
        rec["actions"] = acts
        rec["results"] = results
    log(rec, echo)
    write_state(rec)
    return rec


def _smooth(pct: float) -> float:
    """三样本中位数（只用于判定；原始值照样写进日志）。"""
    _RECENT.append(pct)
    del _RECENT[:-3]
    vals = sorted(_RECENT)
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


_RECENT: list[float] = []


# ─────────────────────────────── 守护 ───────────────────────────────
def daemon(pol, targets, interval: float, dry: bool) -> int:
    import fcntl
    LOGS.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK, "a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log({"level": "error", "err": f"已有 supervisor 在跑（{LOCK} 被占用），本次退出"})
        return 1

    wd = wd_engine()
    wd.configure(config_dir=BASE, log_fn=lambda m: log({"level": "wd", "msg": m}),
                 inflight_fn=_gw_inflight,
                 drain_fn=lambda: pol.draining,
                 restart_cmd=restart_cmd_map())
    wd.init_states(targets)
    log({"level": "start", "pid": os.getpid(), "interval": interval,
         "targets": targets, "dry": dry,
         "readonly": bool(getattr(wd, "WD_READONLY", False))})
    while True:
        try:
            tick(pol, wd, targets, dry)
        except Exception as e:  # noqa: BLE001 —— 主循环绝不因单拍异常退出
            log({"level": "error", "err": f"{type(e).__name__}: {e}"})
        time.sleep(interval)


def _gw_inflight() -> int:
    """网关在飞请求数（决定判死阈值要不要翻倍）。读不到就当 0。"""
    import urllib.request
    try:
        with urllib.request.urlopen(GATEWAY + "/api/admin/status", timeout=2) as r:
            d = json.load(r)
        return int(d.get("active_concurrency") or 0)
    except Exception:  # noqa: BLE001
        return 0


def ensure(max_age_s: float = 60.0, interval: float = 10.0) -> int:
    """心跳过期就重新拉起自己（给外层兜底任务调用）。

    存在的原因：本机 `launchctl bootstrap/load` 对新 job 一律 EIO（老 job 不受影响），
    supervisor 上不了 launchd，所以只能由"每 30 分钟跑一次的维护任务"来保证它还活着。
    粒度是 30min —— 这是"能恢复"而不是"秒级恢复"，但比单点无人管强，且不新增基础设施。
    """
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
        age = time.time() - float(st.get("heartbeat") or 0)
    except (OSError, ValueError):
        age = float("inf")
    if age <= max_age_s:
        print(f"✅ supervisor 心跳 {age:.0f}s，无需拉起")
        return 0
    print(f"⚠️ supervisor 心跳 {age:.0f}s（或缺失），重新拉起")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)      # 剥沙箱 shim，常驻进程不能继承
    env["NO_PROXY"] = env["no_proxy"] = "*"
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        fh = open(LOGS / "supervisor.out", "a")
        p = subprocess.Popen(
            [sys.executable, str(HERE / "supervisor.py"), "--daemon",
             "--interval", str(interval)],
            cwd=str(BASE), stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
            start_new_session=True, env=env)
        fh.close()
        print(f"   launched pid={p.pid}")
        return 0
    except OSError as e:
        print(f"❌ 拉起失败: {e}")
        return 1


def status() -> int:
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(json.dumps({"alive": False, "err": f"没有状态文件 {STATE}"}, ensure_ascii=False))
        return 1
    st["heartbeat_age_s"] = round(time.time() - float(st.get("heartbeat") or 0), 1)
    st["alive"] = st["heartbeat_age_s"] <= 60
    st["log"] = str(LOG)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0 if st["alive"] else 1


# ─────────────────────────────── 自测 ───────────────────────────────
def selftest() -> int:
    """离线回归。

    注意：本函数会调 tick()，而 tick() 会写日志与状态文件。早期版本直接写进了
    **生产** logs/supervisor.log 与 logs/mem-watchdog.state.json —— 结果是排查
    "为什么 11:07 有一条 88% 的假记录"时被自己骗。所以先重定向到临时目录，
    结束后再还原；状态文件不给 selftest 碰。
    """
    global LOG, STATE
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="sup-selftest-"))
    saved = (LOG, STATE)
    LOG, STATE = tmpdir / "supervisor.log", tmpdir / "state.json"
    try:
        return _selftest_body()
    finally:
        LOG, STATE = saved
        shutil.rmtree(tmpdir, ignore_errors=True)


def _selftest_body() -> int:
    ok = True

    def check(name, got, want):
        nonlocal ok
        good = got == want
        ok = ok and good
        print(f"{'PASS' if good else 'FAIL'}  {name}: got={got!r} want={want!r}")

    MWM = mw()          # 别叫 mw：会遮住同名函数
    wd = wd_engine()

    # 1) 内存策略：crit 连续 3 次才停，resume 连续 2 次才起
    pol = MWM.Policy()
    now = 1000.0
    acts = []
    for i in range(2):
        acts += pol.observe(0.95, now + i, True, 0)
    check("crit 仅 2 次不停后端", "stop_backend" in acts, False)
    acts += pol.observe(0.95, now + 2, True, 0)
    check("crit 第 3 次停后端", "stop_backend" in acts, True)
    check("draining 已置位", pol.draining, True)
    acts = pol.observe(0.60, now + 2000, False, 0)
    check("resume 1 次不拉起", "start_backend" in acts, False)
    acts = pol.observe(0.60, now + 3000, False, 0)
    check("resume 2 次拉起", "start_backend" in acts, True)

    # 2) drain 时活性判定让路：判死也不重启
    calls = []
    wd.restart = lambda base, st: (calls.append(base), True)[1]
    wd.configure(drain_fn=lambda: True)
    wd.STATES.clear()
    wd.init_states(["http://127.0.0.1:9"], grace=0)
    st = wd.STATES["http://127.0.0.1:9"]
    for _ in range(wd.WD_FAIL_THRESHOLD + 1):
        st["next_attempt"] = 0
        wd.tick("http://127.0.0.1:9")
    check("drain 中不重启", calls, [])
    check("drain 中状态 held", st["state"], "held")

    # 3) 非 drain 时正常重启，且用对应目标的命令
    calls.clear()
    wd.configure(drain_fn=lambda: False)
    wd.STATES.clear()
    wd.init_states(["http://127.0.0.1:9"], grace=0)
    st = wd.STATES["http://127.0.0.1:9"]
    for _ in range(wd.WD_FAIL_THRESHOLD + 1):
        st["next_attempt"] = 0
        wd.tick("http://127.0.0.1:9")
    check("非 drain 会重启", len(calls) >= 1, True)

    # 4) 每个目标的重启命令指向自己的脚本，且脚本存在
    cm = restart_cmd_map()
    check("8090 用 start-flash", pathlib.Path(cm[FLASH][1]).name, "start-flash.py")
    check("3000 用 start-gateway", pathlib.Path(cm[GATEWAY][1]).name, "start-gateway.py")
    check("8000 用 start-omlx", pathlib.Path(cm[OMLX][1]).name, "start-omlx.py")
    check("8000 在默认巡检目标中", OMLX in DEFAULT_TARGETS, True)
    missing = [c[1] for c in cm.values() if not pathlib.Path(c[1]).exists()]
    check("重启脚本都存在", missing, [])

    # 5) 坏读数（异常）→ 不动手
    orig = globals().get("_MW")
    try:
        class Boom:
            Policy = MWM.Policy

            @staticmethod
            def probe():
                raise RuntimeError("vm_stat 截断")

        globals()["_MW"] = Boom
        pol2 = MWM.Policy()
        rec = tick(pol2, wd, [], dry=True, echo=False)
        check("坏读数判 unknown", rec.get("level"), "unknown")
        check("坏读数无动作", rec.get("actions"), None)
    finally:
        globals()["_MW"] = orig

    # 6) 温度接线：判定用得上，日志/状态看得见
    check("τ 单调", [round(MWM.temperature(v), 2) for v in (0.72, 0.85, 0.94)],
          [1.0, 0.41, 0.0])
    GB = 1024 ** 3

    class FakeMW:
        Policy = MWM.Policy

        @staticmethod
        def probe():
            return {"total": 100 * GB, "used": 88 * GB, "pct": 0.88, "src": "fake"}

        @staticmethod
        def backend_up():
            return True

        @staticmethod
        def ollama_loaded():
            return ["qwen2.5vl:3b"]

        @staticmethod
        def unload_ollama(dry):
            return "[dry] fake unload"

        @staticmethod
        def stop_backend(dry):
            return "[dry] fake stop"

        @staticmethod
        def run_start_flash(dry):
            return "[dry] fake start"

    try:
        globals()["_MW"] = FakeMW
        _RECENT.clear()
        pol3 = MWM.Policy(rng=lambda: 0.0)      # 必过退火门
        rec = tick(pol3, wd, [], dry=True, echo=False)
        check("退火带内会提前卸载", rec.get("actions"), ["unload_ollama"])
        check("日志带温度", round(rec.get("temp") or -1, 2), 0.27)
        check("状态带温度", round(json.loads(STATE.read_text())["temp"], 2), 0.27)
        _RECENT.clear()
        pol4 = MWM.Policy(rng=lambda: 0.999)    # 同读数没抽中
        rec = tick(pol4, wd, [], dry=True, echo=False)
        check("热端不动作", rec.get("actions"), None)
    finally:
        globals()["_MW"] = orig
        _RECENT.clear()

    print("RESULT:", "ALL PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="唯一的安全看门狗（活性 + 内存）")
    ap.add_argument("--daemon", action="store_true", help="常驻巡检")
    ap.add_argument("--once", action="store_true", help="只跑一拍")
    ap.add_argument("--status", action="store_true", help="看状态与心跳")
    ap.add_argument("--ensure", action="store_true",
                    help="心跳过期就拉起（给外层兜底任务用）")
    ap.add_argument("--ensure-max-age", type=float, default=60.0,
                    help="--ensure 判活阈值秒（手动重启时可调小）")
    ap.add_argument("--selftest", action="store_true", help="离线回归")
    ap.add_argument("--apply", action="store_true",
                    help="--once 时真的动进程（默认只判定）")
    ap.add_argument("--dry-run", action="store_true",
                    help="--daemon 时只判定不动作（默认会动手）")
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--targets", default=None, help="逗号分隔，如 " + ",".join(DEFAULT_TARGETS))
    ap.add_argument("--warn", type=float, default=0.85)
    ap.add_argument("--high", type=float, default=0.90)
    ap.add_argument("--crit", type=float, default=0.94)
    ap.add_argument("--resume", type=float, default=0.72)
    ap.add_argument("--temp-gamma", type=float, default=1.0,
                    help="内存温度曲线：>1 更早变冷（更早回收）")
    ap.add_argument("--temp-sharp", type=float, default=2.0,
                    help="退火带意愿 p=(1-τ)**sharp，越大越谨慎")
    ap.add_argument("--no-temp", action="store_true",
                    help="关掉温度（退回纯阈值，温度仍记录）")
    a = ap.parse_args()

    if a.status:
        return status()
    if a.ensure:
        return ensure(max_age_s=a.ensure_max_age, interval=a.interval)
    if a.selftest:
        return selftest()

    pol = mw().Policy(warn=a.warn, high=a.high, crit=a.crit, resume=a.resume,
                      temp_gamma=a.temp_gamma, temp_sharp=a.temp_sharp,
                      temp_enabled=not a.no_temp)
    targets = resolve_targets(a.targets)

    if a.once:
        wd = wd_engine()
        wd.configure(config_dir=BASE, log_fn=lambda m: log({"level": "wd", "msg": m}),
                     inflight_fn=_gw_inflight,
                     drain_fn=lambda: pol.draining,
                     restart_cmd=restart_cmd_map())
        wd.init_states(targets)
        rec = tick(pol, wd, targets, dry=not a.apply, echo=False)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0

    if a.daemon:
        # 常驻的默认语义就是"会动手"，要观察请显式 --dry-run。
        # 反过来（默认 dry）会得到一个看起来在跑、其实从不处置的守护进程 —— 最坏的失败模式。
        return daemon(pol, targets, a.interval, dry=a.dry_run)

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
