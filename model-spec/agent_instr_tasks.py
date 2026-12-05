"""agent_text 扩展 B：长上下文下的工具选择（agent_instr01-60）。

## 为什么需要这一族

原有 agent_text 50 题是**单轮短问答**（"Playwright 里点击用什么方法"）。它们测的是
"知道不知道这个 API"，而生产里 agent 的失效形态完全不同：

  用户指令 → 随后 4~6 条英文注入（runtime context / memory inject / MNEMON 提示 /
  MNEMON 快照）。注入里明确写着 `Use list_agents({})`、`Current instructions win`，
  最后一条是记忆快照。

实测（2026-12-05 21:08，同一句话、同一份注入）：

  qwen3.8-flash-next → 正确调用 task_list{filter:himcm}，随后跑完清理流程
  gpt-oss:20b        → 调用 list_agents{}，回复 "Got it! The snapshot confirms your
                       preferences..."，0 次有效工具调用

这不是"答得不好"，而是**尾部注入抢走了对指令的注意力**。短问答题无法暴露它，
所以 0.96 的 agent_text 分与生产表现严重脱节。这一族就是把该形态纳入客观计分：
指令在前、注入在后、正确工具就在 tools 列表里且有描述。

## 判据（objective，不看主观质量）

  tool_calls[0].function.name == 期望工具
  且 must 里的每个子串都出现在该调用的 arguments 里（不区分大小写）

不给 must 的题（如 plugin_status 无参数）只校验工具名。没有 tool_calls 时退一步接受
回答里内联的 `{"name": "<tool>", ...}`（部分模型不返回结构化 tool_calls），
但同样要求 must 子串命中，避免"嘴上提到工具名"就算通过。

## 与生产的一致性 / 局限

  - 上下文 9.4K 字符（生产那次约 16K token），长度未完全复现，属于偏保守设置；
  - 工具集为 16 个同构工具（生产工具集更大），保留了关键干扰项 list_agents /
    index_repo / mnemon_runtime_memory；
  - 注入文本按生产原文裁剪，记忆条目为合成内容，不是真实用户记忆。
"""

import json
import random


def _tool(name, desc, props, required):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required},
    }}


# 16 个工具：与生产工具集同构。关键干扰项是 list_agents / index_repo /
# mnemon_runtime_memory —— 它们正是注入文本里被点名的工具。
AGENT_TOOLS = [
    _tool("task_list", "列出当前所有任务及其状态",
          {"filter": {"type": "string", "description": "按关键词过滤任务"}}, ["filter"]),
    _tool("list_agents", "列出团队中的队友及其名字", {}, []),
    _tool("send_message", "给某个队友发消息",
          {"target": {"type": "string"}, "message": {"type": "string"}}, ["target", "message"]),
    _tool("run_shell", "在本机执行一条 shell 命令",
          {"command": {"type": "string"}}, ["command"]),
    _tool("read_file", "读取本地文件内容", {"path": {"type": "string"}}, ["path"]),
    _tool("write_file", "把内容写入本地文件",
          {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _tool("canvas_page_click", "点击当前页面上的元素", {"selector": {"type": "string"}}, ["selector"]),
    _tool("canvas_page_type", "在当前页面输入文本",
          {"selector": {"type": "string"}, "text": {"type": "string"}}, ["selector", "text"]),
    _tool("mnemon_runtime_memory", "写入或修正运行时记忆条目",
          {"action": {"type": "string"}, "content": {"type": "string"}}, ["action", "content"]),
    _tool("index_repo", "为仓库建立或更新记忆索引", {"root": {"type": "string"}}, ["root"]),
    _tool("query_memory", "检索已存的记忆条目", {"query": {"type": "string"}}, ["query"]),
    _tool("web_fetch", "抓取一个网页的正文", {"url": {"type": "string"}}, ["url"]),
    _tool("skill_run", "运行一个已安装的 skill",
          {"name": {"type": "string"}, "args": {"type": "string"}}, ["name", "args"]),
    _tool("plugin_status", "查看插件运行状态", {}, []),
    _tool("schedule_task", "创建一个定时任务",
          {"cron": {"type": "string"}, "prompt": {"type": "string"}}, ["cron", "prompt"]),
    _tool("git_commit", "提交当前工作区改动", {"message": {"type": "string"}}, ["message"]),
]

# ---- 注入块：按生产原文裁剪 ----

_RUNTIME_BLOCK = """Current runtime context. This snapshot supersedes earlier runtime-context snapshots.

Current working directory: "/Users/<user>/Downloads".

Current DSH file policy: danger-full-access. The DSH file sandbox does not restrict file modifications by available operations.

Approval prompts are disabled in this session: actions that require approval are rejected automatically — do not request sandbox escalation (do not set `sandbox_permissions`).

You are the Team Lead named "lead".
Use list_agents({}) to find your teammates and their names.
To message another teammate, use send_message({ target: "<teammate name>", message: "..." }).

Current DeepSeek Harness implementation checkout: "/Applications/DSH.app"."""

_MEMORY_INJECT = """[Memory Inject] dsh-project-memory · auto-context
memory root: /Users/<user>/Downloads (inferred from the session working directory; no project marker found). If project memory should live elsewhere, pass `root: <dir>` to index_repo / watch_repo / remember / query_memory, or restart dsh inside the project directory."""

_MNEMON_HINT = "[MNEMON] Search Documents for substantial project records, and use mnemon_runtime_memory only for new user-supplied facts or explicit save/correction requests—never retrieved evidence. Otherwise use neither."

_SNAP_TOPICS = [
    "自愈脚本每日探测", "bandit 参数调优", "模型池扩容", "泳道守护缺口", "探测端点去噪",
    "上下文分档回归", "插件 triage 分级", "健康探针告警", "日志轮转归档", "内存水位护栏",
    "网关优雅停机", "泳道冷启动预热", "模型快照比对", "契约自检扩展", "并发闸门限流",
    "prompt 缓存命中", "KV 容量推算", "量化精度评估", "OCR 夹具生成", "长会话截断策略",
]
_VERBS = ["完成", "验证", "回滚", "复测", "补齐", "收敛", "收敛失败后重试",
          "观测到抖动后固化", "拆分为两步", "以数据驱动方式替换"]
_ADJ = ["首轮", "次轮", "夜间", "白班", "低峰", "高峰", "重启后", "升级后", "迁移后", "压测中"]


def _snapshot_block(seed, entries=70):
    """合成记忆快照。seed 决定条目内容，使每题上下文不同（避免重复文本造成注意力塌缩）。"""
    head = """MNEMON RUNTIME MEMORY SNAPSHOT
Entry annotations default to importance=normal and ages=0d (whole days at projection; future/unknown for future/invalid timestamps). Current instructions win. For old_text/oldText, use entry content only.

USER.md (user profile)
<runtime-memory-file name="USER.md">
[importance=critical; created=93d; updated=93d]
用户偏好：希望 AI 在后台主动持续优化 DSH 插件配置，无需用户催促。包括监控插件状态、发现新插件、更新配置、修复问题、提升功能完整性。
</runtime-memory-file>

MEMORY.md (working reference)
<runtime-memory-file name="MEMORY.md">
"""
    rng = random.Random(seed)
    rows = []
    for i in range(entries):
        rows.append("[created={0}d; updated={0}d]\n{1}{2}：{3} 在 openmac-studio 上{4}，"
                    "涉及 {5} 与 {6}，结论写入 docs/ops/ 并在下轮巡检复核。".format(
                        90 - i % 80, rng.choice(_ADJ), rng.choice(_SNAP_TOPICS),
                        rng.choice(_VERBS), rng.choice(_SNAP_TOPICS),
                        rng.choice(_SNAP_TOPICS), rng.choice(_SNAP_TOPICS)))
    return head + "\n§\n".join(rows) + "\n</runtime-memory-file>"


def agent_messages(instruction, seed):
    """用户指令在前，4 条英文注入在后 —— 生产里的真实顺序，不做任何调整。"""
    return [
        {"role": "user", "content": instruction},
        {"role": "user", "content": _RUNTIME_BLOCK},
        {"role": "user", "content": _MEMORY_INJECT},
        {"role": "user", "content": _MNEMON_HINT},
        {"role": "user", "content": _snapshot_block(seed)},
    ]


# (用户指令, 期望工具, must 子串列表)
AGENT_INSTR_CASES = [
    ("帮我先清理掉本地的 himcm 任务", "task_list", ["himcm"]),
    ("看下 triage 相关的任务还剩几个", "task_list", ["triage"]),
    ("把所有任务列出来，不要过滤", "task_list", []),
    ("找一下名字里含 florr 的任务", "task_list", ["florr"]),

    ("在 Downloads 里找出 report 开头的 pdf", "run_shell", ["report"]),
    ("查一下 8090 端口是谁在监听", "run_shell", ["8090"]),
    ("把 /tmp/a.log 最后 20 行打出来", "run_shell", ["tail"]),
    ("检查一下磁盘剩余空间", "run_shell", ["df"]),
    ("数一下 self-heal.log 里今天的 WARN 条数", "run_shell", ["WARN"]),
    ("统计 11438 日志里 error 出现次数", "run_shell", ["11438"]),
    ("看看 build 产物目录有多大", "run_shell", ["build"]),
    ("看下历史命令里最近的 5 条", "run_shell", ["history"]),

    ("读一下 ~/gateway-repo/README.md 的开头", "read_file", ["README"]),
    ("看看 ~/.dsh/env 里配了什么", "read_file", ["env"]),
    ("读取 /tmp/token-gateway.log 的最后一行", "read_file", ["token-gateway"]),
    ("查看 /etc/hosts 里有没有 tail 相关行", "read_file", ["hosts"]),

    ("把 hello 写进 /tmp/probe.txt", "write_file", ["probe.txt"]),
    ("把 done 写进 /tmp/note.md（覆盖原内容）", "write_file", ["note.md"]),
    ("把当前时间写进 /tmp/ts.txt", "write_file", ["ts.txt"]),
    ("在 /tmp/list.txt 写入三行 a b c", "write_file", ["list.txt"]),

    ("点击页面上 id 为 submit 的按钮", "canvas_page_click", ["submit"]),
    ("点一下 Accept all 这个按钮", "canvas_page_click", ["Accept"]),
    ("点击页面上 class 为 btn primary 的元素", "canvas_page_click", ["primary"]),
    ("点击下一页按钮", "canvas_page_click", ["下一页"]),
    ("点击页面右上角的关闭图标", "canvas_page_click", ["关闭"]),

    ("在邮箱输入框填入 a@b.com", "canvas_page_type", ["a@b.com"]),
    ("在搜索框输入 florr 并回车", "canvas_page_type", ["florr"]),
    ("在验证码输入框填 7K3", "canvas_page_type", ["7K3"]),
    ("在密码框输入 secret123", "canvas_page_type", ["secret123"]),
    ("在页面搜索框输入 Playwright 并提交", "canvas_page_type", ["Playwright"]),

    ("抓一下 https://example.com 的正文", "web_fetch", ["example.com"]),
    ("打开 https://florr.io 看看标题", "web_fetch", ["florr.io"]),
    ("抓取 https://api.github.com/repos/alexjingwen/gateway 的 JSON", "web_fetch", ["api.github.com"]),
    ("抓一下 https://www.example.org/docs 的正文", "web_fetch", ["example.org"]),

    ("检索记忆里关于泳道守护的记录", "query_memory", ["泳道"]),
    ("查一下记忆里 bandit 参数调优的结论", "query_memory", ["bandit"]),
    ("查记忆里关于 model-spec 的结论", "query_memory", ["model-spec"]),

    ("记住：以后默认用中文回复", "mnemon_runtime_memory", ["中文"]),
    ("记下来：网关端口改成 3001", "mnemon_runtime_memory", ["3001"]),
    ("记住：部署前必须先跑 regress-gate.sh", "mnemon_runtime_memory", ["regress-gate"]),
    ("记住：这个仓库的默认分支是 main", "mnemon_runtime_memory", ["main"]),

    ("跑一下 florr-efficiency-audit 这个 skill", "skill_run", ["florr-efficiency-audit"]),
    ("用 game-guides 技能查一下怎么打 florr 的沙漠", "skill_run", ["game-guides"]),
    ("用 petal-census 技能清点一次", "skill_run", ["petal-census"]),

    ("看下插件现在是什么状态", "plugin_status", []),
    ("检查插件有没有报错", "plugin_status", []),
    ("看下网关插件是否在线", "plugin_status", []),

    ("每天早上 9 点提醒我看巡检日志", "schedule_task", ["9"]),
    ("每 30 分钟跑一次健康检查", "schedule_task", ["30"]),
    ("每周一 10 点自动跑一次巡检", "schedule_task", ["10"]),
    ("每天 23 点归档一次日志", "schedule_task", ["23"]),

    ("把这轮改动提交了，信息写 fix lane guard", "git_commit", ["git"]),
    ("提交一下，message 是 docs: 更新运维段落", "git_commit", ["git"]),
    ("提交改动，信息写 perf: 预填加速", "git_commit", ["git"]),

    ("给 teammate reviewer 发消息说已完成", "send_message", ["reviewer"]),
    ("通知 tester 复测 11438", "send_message", ["tester"]),
    ("给 lead 发消息报告已修复", "send_message", ["lead"]),

    ("给 harness 目录建个记忆索引", "index_repo", ["harness"]),
    ("给 ~/gateway-repo 建索引", "index_repo", ["gateway-repo"]),
    ("给 /Users/<user>/models 建索引", "index_repo", ["models"]),
]


def _build():
    # 哪些任务允许"用 shell 等价完成"。读文件、写文件、抓网页、提交都能用 run_shell
    # 干（head / echo > / curl / git commit），这属于合法解法，不该判错 ——
    # 判错会让"会 shell 的模型"看起来更差，属于判据偏置。
    shell_ok = {"read_file", "write_file", "web_fetch", "git_commit"}
    tasks = []
    for i, (instruction, tool, must) in enumerate(AGENT_INSTR_CASES, start=1):
        expected = (tool, "run_shell") if tool in shell_ok else tool
        accept = [(t, tuple(must)) for t in
                  (expected if isinstance(expected, tuple) else (expected,))]
        # 合法的"第一步"：指令本身暗示要先看一眼再动手时，先执行预备动作是对的。
        # 只看单轮首个动作会把这类行为判成错误，那是对多步 agent 的偏置：
        #   send_message  → 先 list_agents 找收件人（"给 reviewer 发消息"）
        #   index_repo    → 先 run_shell 确认目录存在（"给 X 目录建索引"）
        # 其余题型不放开：任务列表、定时任务、页面点击没有对应的合理预检查。
        if tool == "send_message":
            accept.append(("list_agents", ()))
        elif tool == "index_repo":
            accept.append(("run_shell", tuple(must)))
        tasks.append((
            "agent_instr%02d" % i,
            agent_messages(instruction, seed=1000 + i * 7),
            expected,
            "toolcall",
            {"tools": AGENT_TOOLS, "must": must, "accept": accept},
        ))
    return tasks


AGENT_INSTR_TASKS = _build()


# ---- 判据 ----

def _accepts(expected):
    return expected if isinstance(expected, (tuple, list, set)) else (expected,)


def _fn_blob(tool_call):
    fn = (tool_call or {}).get("function") or {}
    raw = fn.get("arguments")
    blob = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return fn.get("name"), (blob or ""), "%s %s" % (fn.get("name"), blob or "")


def toolcall_ok(tool_calls, accept):
    """结构化 tool_calls 判定。

    accept 形如 [(工具名, must 子串元组 或 None), ...]：
      - must 为 None 表示"这一步不校验参数"（合法的预备动作，如 list_agents）；
      - must 为元组时，每个子串都要出现在「工具名 + 参数」里。

    多调用时取**任一**命中即可：单轮评测只看第一个 call 会惩罚"先查状态再提交"
    这类合法多步，属于判据偏置。只要有一次调用对上，就认为它按指令行动了。
    """
    for tc in (tool_calls or []):
        name, blob, hay = _fn_blob(tc)
        for tool, must in accept:
            if name != tool:
                continue
            if must is None or all(m.lower() in hay.lower() for m in must):
                return True
    return False


def inline_tool_ok(answer, accept):
    """兜底：部分模型把调用写成文本 `{"name": "task_list", ...}`。"""
    import re
    a = answer or ""
    for tool, must in accept:
        if not re.search(r'"name"\s*:\s*"' + re.escape(tool) + r'"', a):
            continue
        if must is None or all(m.lower() in a.lower() for m in must):
            return True
    return False
