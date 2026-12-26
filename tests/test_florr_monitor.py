#!/usr/bin/env python3
"""回归：管理面板的 florr 挂机监控（原生卡片 + 同源 iframe）不能静默消失。

与 test_system_metrics.py 同一类事故：面板功能只活在生产副本、没进仓库，
一次正常部署就整块蒸发，且不报错。所以这里钉住链路的每一段：

  ① 采集端 collect_florr_status() + _florr_active_runs_dir()
  ② 注入端 /api/admin/status 顶层 "florr" 字段
  ③ 面板 DOM：nav 按钮 / florrCard / v-florr view / iframe
  ④ 渲染端：showView 分支 / renderFlorr 定义与调用 / loadFlorrFrame
  ⑤ 代理端：_proxy_florr + _is_florr_path + do_GET/do_POST 两处调用 + 白名单隔离

另外钉住两条口径：active run 取"日志 mtime 最新"的路（不能写死某一条），
采集失败时 fail-soft 返回 {"ok": false} 而不是抛异常。

用法：
  python3 tests/test_florr_monitor.py
环境变量：
  TG_SRC  被测网关文件，默认仓库根的 token-gateway.py
"""
import ast
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("TG_SRC") or os.path.join(os.path.dirname(HERE), "token-gateway.py")

PASS = FAIL = 0


def check(label, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \u2705 {label}")
    else:
        FAIL += 1
        print(f"  \u274c {label}  {detail}")


def load_module(src_path):
    tree = ast.parse(open(src_path, encoding="utf-8").read())
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return tree, funcs


def main():
    src = open(SRC, encoding="utf-8").read()
    tree, funcs = load_module(SRC)

    print("\n[1] 采集端函数存在")
    for name in ("collect_florr_status", "_florr_active_runs_dir"):
        check(name, name in funcs)

    print("\n[2] /api/admin/status 注入 florr 字段")
    check('status 顶层含 "florr": collect_florr_status()',
          '"florr": collect_florr_status()' in src)

    print("\n[3] 面板 DOM 四件套")
    m = re.search(r'ADMIN_UI_HTML = r"""(.*?)"""', src, re.S)
    html = m.group(1) if m else ""
    check("nav 有挂机监控按钮", "showView('florr',this)" in html)
    check("仪表盘有 florrCard", 'id="florrCard"' in html)
    check("仪表盘有 florrRes", 'id="florrRes"' in html)
    check("有 v-florr view", 'id="v-florr"' in html)
    check("有 florrFrame iframe", 'id="florrFrame"' in html)

    print("\n[4] 渲染与切换链路")
    check("showView 有 florr 分支", "if(name==='florr')" in html)
    check("renderFlorr 定义", "function renderFlorr(f)" in html)
    check("renderFlorr 被 loadDashboard 调用", "renderFlorr(d.florr);" in html)
    check("loadFlorrFrame 定义", "function loadFlorrFrame()" in html)

    print("\n[5] 同源代理链路")
    for name in ("_proxy_loopback", "_proxy_florr", "_is_florr_path"):
        check(name, name in funcs)
    check("do_GET/do_POST 各一处 _proxy_florr 调用",
          src.count("if self._proxy_florr():") == 2)
    check("FLORR_PROXY_API 常量", "FLORR_PROXY_API = " in src)
    check("白名单含 /api/state 与 /shot（且不含 /api/admin）",
          'FLORR_PROXY_API = ("/api/state", "/shot")' in src)
    check("_proxy_dsh 改为复用通用代理（未丢失）",
          "def _proxy_dsh" in src and "_proxy_loopback" in src)

    print("\n[6] 口径：active run 取 mtime 最新，不写死单条路")
    fn = ast.get_source_segment(src, funcs["_florr_active_runs_dir"]) or ""
    check("遍历多个候选目录", "for d in FLORR_RUNS_DIRS" in fn)
    check("按日志 mtime 比较", "getmtime" in fn and "best_mt" in fn)
    check("候选含 rsi 与 base 两路", "florr-runs-rsi" in src and "florr-runs" in src)

    print("\n[7] fail-soft：采集失败返回 dict 而非抛异常")
    fn = ast.get_source_segment(src, funcs["collect_florr_status"]) or ""
    check("有 _fail 分支", "def _fail" in fn)
    check("无 active run 时 fail", "_fail(\"no_active_run\")" in fn)
    check("日志不可读时 fail", "_fail(\"log_unreadable\")" in fn)
    check("JSON 半行被跳过", "except (ValueError, TypeError):" in fn)
    check("带 2s 缓存", "FLORR_CACHE_TTL" in fn)

    print(f"\n{'=' * 50}\nPASS {PASS}  FAIL {FAIL}\n{'=' * 50}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
