# gateway —— 本地局域网 OpenAI 兼容 token 网关

`gateway` 是一个**单文件主程序 + 一个可选模块、纯 Python 标准库**实现的 OpenAI 兼容 token 网关，面向**本地局域网 / Tailscale 内网**使用：统一代理 Ollama 与 Rapid-MLX 上游，做 per-key 配额 / QPS / 限流，并提供 Web 管理台与 `/api/admin/*` 管理接口。附带 `mem-guard.mjs` 设备内存守卫。

- **服务端**：`token-gateway.py`（无第三方依赖，Python 3.10+）；看门狗实现独立在 `tg_watchdog.py`（413 行，零依赖，可直接搬到别的项目）
- **auto 虚拟模型**：客户端把 `model` 设为 `auto`，由网关按**请求分档 + 多维加权**从本地池里挑最合适的模型（短问答走小模型、复杂任务上大模型，被占用时自动让位），免去手动切换。两个可用硬约束：`TG_AUTO_DEEP_ONLY` 让贵模型只在深度档参与、`TG_MODEL_PARAMS` 覆写参数量（详见 [auto 虚拟模型](#auto-虚拟模型自动分配)）
- **运行时负载画像**：用量账本 v2 保留路由决策、延迟分段（prefill/TTFT）与前缀缓存收益，自动按 64MB 轮转、历史分片通读；`tools/access-report.py` 出模型画像表、漂移检查（实测 vs 离线基准）、迭代建议与机器可读 JSON，供自动调参/跑分复盘（详见 [运行时负载画像](#运行时负载画像账本-v2-与-access-report)）
- **模型路由 bandit 算法件**：`tools/bandit_linucb.py`（纯 Python dLinUCB，折扣更新 + 伪观测 warm-start + off-policy 权重，论文依据见 README）与 `tools/routability_audit.py`（RAP 式可路由性审计，裁定 bandit 接线时机）；账本 v2 带 `up_attempts`/`reasoning_retry` 上游成本标记（详见[模型路由 bandit：论文依据与算法件](#模型路由-bandit论文依据与算法件2026-12-05-精读落地)）
- **内存预算门控**：auto 在选模型**之前**按 `total×(1−reserve)`（默认预留 10%）排除会把统一内存逼进 swap 的候选，已驻留不计增量，全超限降级放行最小者——防的是 macOS"没报错但整机已经卡死"（详见 [内存预算门控](#内存预算门控在选模型之前排除而不是在-94-时熔断)）
- **内置运行时看门狗**：上游模型服务（Ollama / gmlx）挂了由网关自己拉起，**不需要第二个守护进程**；判据是连续 N 次探测失败而非单次超时，有在飞请求时阈值自动翻倍（详见 [运行时看门狗](#运行时看门狗内置自愈)）
- **配置样例**：`config.example.json`（真实 `config.json` 含密钥，被 `.gitignore` 排除）
- **运维工具**：`mem-guard.mjs` + `com.user.memguard.plist`；`tools/` 下有 `rollback.py`（回滚到历史版本）、`fix-launchd.sh`（launchd 加作业 EIO 诊断）、`verify-watchdog.py`（真 kill 上游验证自愈）、`start-{gateway,flash}.py`（手动拉起）、`tools/start-{gateway,flash}.py`、`tools/fix-launchd.sh`；`deploy/dsh-self-heal.sh`（launchd 常驻巡检：服务补齐 + E2E 契约校验 + 每日真打探测，密钥从 `~/.dsh/env` 读，脚本内无 key）
- **推送工具**：`tools/push-via-api.py`（Git Data API，绕过被拦的 `github.com:443`）

> 仅用于**可信内网**，不要直接暴露到公网。安全细则见 [安全加固](#安全加固)。

## 目录

- [范围 / Scope](#范围--scope)
- [部署 / Deploy](#部署--deploy)
- [API 参考](#api-参考)
- [auto 虚拟模型（自动分配）](#auto-虚拟模型自动分配)
- [会话粘性：别让同一段上下文重算一遍](#会话粘性别让同一段上下文重算一遍)
- [上游模型服务（gmlx config 模式）](#上游模型服务gmlx-config-模式)
- [上游加速：前缀缓存（APC）与 prefill 调优](#上游加速前缀缓存apc与-prefill-调优)
- [小模型并行实测（两模型 × 四个并发）](#小模型并行实测两模型--四个并发)
- [为什么"不同请求并联"在这台机器上做不到](#为什么不同请求并联在这台机器上做不到)
- [多模型泳道（一个模型一个上下文）](#多模型泳道一个模型一个上下文)
- [配置字段速查](#配置字段速查)
- [安全加固](#安全加固)
- [管理面板：💾 系统资源（内存 / 显存 / 进程 RSS）](#管理面板-系统资源内存--显存--进程-rss)
- [mem-guard.mjs —— 设备级内存守卫](#mem-guardmjs--设备级内存守卫)
- [运行时看门狗（内置自愈）](#运行时看门狗内置自愈)
- [内存处置看门狗（mem-watchdog 与 supervisor）](#内存处置看门狗mem-watchdog-与-supervisor)
- [重启与维护窗口：不再掐断在飞的流](#重启与维护窗口不再掐断在飞的流)
- [故障排查 / 常见问题](#故障排查--常见问题)
- [运维细节（日志 / 权限 / 轮转）](#运维细节日志--权限--轮转)
- [自测 / Tests](#自测--tests)
- [运行时负载画像：账本 v2 与 access-report](#运行时负载画像账本-v2-与-access-report)
- [内存预算门控：在选模型之前排除，而不是在 94% 时熔断](#内存预算门控在选模型之前排除而不是在-94-时熔断)
- [变更记录](#变更记录)
- [推送到 GitHub](#推送到-github)
- [模型路由 bandit：论文依据与算法件（2026-12-05 精读落地）](#模型路由-bandit论文依据与算法件2026-12-05-精读落地)
- [仓库来源 / Provenance](#仓库来源--provenance)

## 范围 / Scope

- 本仓库是**本地局域网（LAN）**使用的 OpenAI 兼容 token 网关的「配置 + 运维 + 服务端源码」家目录：含网关服务端 `token-gateway.py`（单文件、纯标准库）、看门狗模块 `tg_watchdog.py`（可选、零依赖）、脱敏配置样例、设备内存守卫 `mem-guard.mjs`、LaunchAgent 模板与 Git Data API 推送工具。
- 网关服务端的**源码 `token-gateway.py` 已纳入本仓库**（单文件、纯 Python 标准库，`git clone` 后可直接运行）；
  自愈能力在同目录的 `tg_watchdog.py` 里，**缺了它网关照常工作、只是不自动重启上游**（`/health` 会报 reason）；但运行期密钥 `config.json`、TLS 证书 `certs/`、`clients/`、`logs/` 仍由 `.gitignore` 排除、不随仓库分发。
- 仅用于可信的内网环境，不要直接暴露到公网。

## 部署 / Deploy

本仓库自带网关服务端 `token-gateway.py`：**单文件、纯 Python 标准库、无第三方依赖**（无需 `pip install`）。
同目录的 `tg_watchdog.py` 是可选模块，**要自愈就一起放上去**；只放主程序也能跑，但上游崩了不会自动恢复。

### 前置条件
- Python 3.10+（仅标准库）
- 上游推理服务（按需）：
  - Ollama，默认 `http://127.0.0.1:11434`
  - Rapid-MLX（多模态 VLM 上游），默认 `http://127.0.0.1:8090` 与 `http://127.0.0.1:8088`

### 快速开始（命令行）
```bash
git clone https://github.com/alexjingwen/gateway
cd gateway
# 1) 准备配置（config.json 含真实 key，已被 .gitignore 排除，不入库）
mkdir -p ~/.ollama-token-gateway
cp config.example.json ~/.ollama-token-gateway/config.json
#    编辑 config.json：填写 keys.* 与 admin.token（字段含义见「配置字段速查」，安全要求见「安全加固」）
# 2) 启动（默认监听 0.0.0.0:3000；局域网/内网用 TG_DISABLE_HTTPS=1 关闭 HTTPS）
TG_DISABLE_HTTPS=1 TG_PORT=3000 python3 token-gateway.py
```
验证：`curl localhost:3000/health`、`curl localhost:3000/v1/models`。

### 环境变量（TG_*）
| 变量 | 默认 | 说明 |
|---|---|---|
| TG_HOST | 0.0.0.0 | 监听地址 |
| TG_PORT | 3000 | 监听端口（`config.json` 的 `listen_port` 优先） |
| TG_DISABLE_HTTPS | (空) | 设为 1 关闭 HTTPS（走明文 HTTP） |
| TG_HTTP_PORT | 3001 | 启用 HTTPS 时，此端口做 HTTP→HTTPS 重定向 |
| TG_OLLAMA_HOST | http://127.0.0.1:11434 | Ollama 上游 |
| TG_RAPID_MLX_HOSTS | http://127.0.0.1:8002,http://127.0.0.1:8088 | Rapid-MLX 上游（多节点逗号分隔） |
| TG_RAPID_MLX_VLM_HOSTS | http://127.0.0.1:8088 | 多模态 VLM 专用上游 |
| TG_MLX_VLM_API_KEY | sk-test | 访问 VLM 上游所需的 key |
| TG_MODEL_ALIASES | (空) | 模型别名，如 qwen3.5-122b=mlx-community/Qwen3.5-122B-A10B-4bit |
| TG_AUTO_ENABLED | 1 | `auto` 虚拟模型开关；设 0/false/no/off 关闭 |
| TG_AUTO_STRATEGY | balanced | `auto` 分配策略：`balanced`（默认，分档+加权综合）\| `quality`（纯精度选最强）\| `least-busy`（繁忙规避轮询）\| `round-robin` \| `random` |
| TG_AUTO_TIER | 1 | `balanced` 的请求分档开关；设 0/false/no/off 关闭后等价于纯加权质量排序 |
| TG_AUTO_TIER_IDEALS | 8,30,122 | 轻量/常规/深度三档的理想参数量（B），用于计算分档适配度 |
| TG_AUTO_TIER_LIGHT_CHARS | 400 | 轻量档的输入字符上限（小于此值且轮次少 → 轻量档） |
| TG_AUTO_TIER_DEEP_CHARS | 3000 | 深度档的输入字符阈值（大于此值 → 深度档） |
| TG_AUTO_WEIGHTS | tier=0.30,quality=0.30,speed=0.30,pref=0.15,quant=0.10,cache=0.15 | 综合打分权重；代码默认 `tier/quality/speed` 等权，本机部署值见下表 |
| TG_SPEED_WINDOW | 200 | 速度统计的滑动窗口：每个模型每个 prompt 桶保留的样本数 |
| TG_SPEED_MIN_SAMPLES | 12 | 速度统计的最小样本数；桶内不足此值视为「无实测」，该因子给中性分 0.40 |
| TG_SPEED_TAU | 10 | 速度软映射的时间常数（秒）：`speed = tau/(tau+耗时)`，越大越宽容 |
| TG_TOKENS_PER_CHAR | 0.5 | 字符→token 的粗略换算，仅用于把请求映射到速度桶，不参与计费 |
| TG_IMG_TOKENS_PER_MPIX | 980 | 图片折算 token 的系数（token / 百万像素）。实测本机 VLM 上游按面积线性计费：384²=146、768²=578、1536²=2306 |
| TG_IMG_TOKENS_NOMINAL | 600 | 拿不到图片宽高时（如远程 http URL）按此名义值计，对应一张 768² 的图 |
| TG_AUTO_QUALITY | (空) | 显式优先顺序（逗号分隔，从高到低）；表内模型优先于表外，表内再按加权排序；允许写别名 |
| TG_AUTO_BUSY_THRESHOLD | 1 | 繁忙阈值：在飞请求数 ≥ 此值即跳过该模型（默认 1 = 有人正在用就换）。例外见「会话粘性」：会话的原模型只是忙着时，宁可短排队 |
| TG_PREFIX_MIN_TOKENS | 800 | 前缀缓存亲和的最小规模：本次可达的命中不足这么多 token 就完全不做粘性判断（省的 prefill < 1s，不值得为它改变路由） |
| TG_PREFIX_STICKY_EXTRA_S | 2.0 | 会话粘性的容忍度：留在原模型最多允许多花几秒（有效耗时对比，不是分数差） |
| TG_PREFIX_BYPASS_MIN_S | 2.0 | 原模型繁忙时，"省下的 prefill"至少多少秒才值得排队等它 |
| TG_PREFIX_BYPASS_MAX_LOAD | 1 | 等它的前提：该模型在飞请求数不超过此值（默认 1 = 只排一个） |
| TG_PREFIX_SAVED_TAU | 3.0 | "省下 N 秒"折算成 `cache` 因子的尺度：`saved/(saved+τ)`。省 3s 得 0.5，省 14s 得 0.82 |
| TG_PREFIX_CREDIT_HALFLIFE | 900 | 命中可信度的半衰期（秒）。上游可能已把 KV 换掉，命中量按 `0.5^(年龄/半衰期)` 折扣 |
| TG_PREFIX_MAX_CREDIT | 0.9 | 单次最多抵扣 90% 的耗时（剩下是 decode 与首 token 的固定开销，命中也不能抹） |
| TG_PREFIX_IDX_MAX | 4096 | 前缀指纹表的条目上限（LRU 淘汰） |
| TG_PREFIX_IDX_TTL | 3600 | 前缀条目的有效期（秒），超龄不再计入命中 |
| TG_LAT_TAU | 0.5 | 请求感知 TTFT 的软映射常数（秒）：`τ/(τ+TTFT+未命中prefill)`，仅在 `latency` 权重大于 0 时生效 |
| TG_AUTO_EXCLUDE | (空) | `auto` 额外排除的模型（逗号分隔，叠加在 `deny_models` 与 `global.auto_exclude` 之上） |
| TG_AUTO_DEEP_ONLY | (空) | **只允许深度档使用**的大模型（逗号分隔，允许写别名）。轻量档与常规档把它们从候选池里摘掉，深度档不受限；也可写 `global.auto_deep_only`。摘空是关键：小请求不会因为"大模型质量分更高"而落到百 GB 权重上 |
| TG_MODEL_PARAMS | (空) | 参数量覆写，格式 `模型=参数量B`（逗号分隔，如 `qwen3.8-flash-next=125`）。优先级 **覆写 > 上游元数据 > 名字推断**；给不提供 `/api/show` 元数据、名字里又没数字的运行时（gmlx 的 `qwen3.8-flash-next`）用 |
| TG_QPS | 5 | 每 key 每秒请求数 |
| TG_CONCURRENCY | 10 | 全局最大并发 |
| TG_MLX_SERIAL | 1 | 总开关：是否对发往 Rapid-MLX 上游的生成请求做串行保护。原因：gmlx 的 mid-flight 注入路径有形状缺陷 —— 一个请求正在 decode、另一个被塞进同一 batch 时，mrope 位置张量形状不符，整批 `Cannot broadcast array of shape (1,2,2) into shape (3,2,1)`，**同一个模型的两个并发请求 100% 双双 500**。设 0 关闭（回到会 500 的行为） |
| TG_MLX_SERIAL_MODE | spec | 串行**范围**。`spec`：只串行 `/v1/models` 里 `speculative=true` 的模型（默认；不带投机的模型实测 4 并发输出逐字节一致，放行可拿 2× 吞吐）；`model`：每个上游模型各一把锁；`host`：整个 host 一把锁。详见[小模型并行实测](#小模型并行实测两模型--四个并发) |
| TG_MLX_SERIAL_WAIT | 300 | 串行队列的最长等待（秒），超时返回 429（而非 500）。客户端侧表现是"排队"，不是"报错" |
| TG_READ_TIMEOUT | 900 | **单次静默上限**（秒），不是整段耗时上限：等上游响应头、以及每次读取响应体，连续这么久没有任何字节才判超时。5 万 token 上下文的预填充本身就要 100~150s，生产建议 ≥600 |
| TG_VLM_READ_TIMEOUT | 120 | 多模态（带图）请求的单次静默上限（秒） |
| TG_BUFFER_NONSTREAM | 1 | 非流式请求**先缓冲完整响应再回给客户端**：上游失败时能返回真实 5xx 与 `Content-Length`，而不是"截断的 200"。设 0 退回旧行为（立即发头、边读边转发，失败即断流） |
| TG_CONNECT_TIMEOUT | 10 | 上游连接超时（秒） |
| TG_MIN_MAX_TOKENS | 32768 | **Rapid-MLX 非 VLM 上游**的 `max_tokens` 强制下限（防止客户端给小值被截断）；VLM 上游的带图请求与纯文本请求都不生效，设 0 关闭 |
| TG_MIN_MAX_TOKENS_TOOLS | 8192 | **纯文本 + 工具调用**请求的 `max_tokens` 下限（两个上游组都生效）。工具调用是整块下发的，预算不足时上游只回半截 `tool_call` + `finish_reason=length`，客户端会报 `Empty stream`；设 0 关闭该下限 |
| TG_MIN_MAX_TOKENS_TEXT | 2048 | **Ollama 等非 Rapid-MLX 上游的纯文本**请求 `max_tokens` 下限（带图请求不受限）。gemma4 这类"会思考"的模型先把预算烧在思维链上，预算不足时 `content` 为空、`finish_reason=length`，客户端只看到一条空回复；设 0 关闭 |
| TG_REASONING_RETRY_TOKENS | 4096 | 命中「空正文 + 有 `reasoning` + `finish_reason=length`」时的重发预算，实际取 `max(本值, 本次生效预算×4)`。仅对非流式、且响应尚未发往客户端的请求生效，**最多重发一次** |
| TG_STREAM_INCLUDE_USAGE | 0 | 流式请求是否向上游索取 `stream_options.include_usage` 以获得**精确** usage。三家上游都支持，但会在 `[DONE]` 前多发一个 `choices: []` 的帧，手写 SSE 解析器（`chunk["choices"][0]`）会崩，故默认关闭；关闭时按增量文本字符折算 |
| TG_BAD_MODEL_TTL | 120 | 上游判定某模型不可用后，把它从 auto 候选池与存在性检查里熔断多久（秒，**首次**失败）。`/api/tags` 只说明 manifest 在不在，权重损坏 / 拉取中断时模型仍会留在列表里，靠这个开关避免反复选中它；设 0 关闭熔断 |
| TG_BAD_MODEL_TTL_MAX | 3600 | 熔断时长按**连续失败次数**指数退避的上限（秒）：第 n 次失败熔断 `TTL × 2^(n-1)`，到顶后不再增长。没有上界时，一个"早上删掉、晚上才补"的模型会每两小时才试一次；有上界才能让长期坏模型彻底让路 |
| TG_MODEL_REFRESH_INTERVAL | 60 | 上游模型清单巡检间隔（秒）。巡检无条件下拉 `/api/tags` 与各 Rapid-MLX 的 `/v1/models`，**删掉的模型会立刻从候选池与存在性检查里消失**；清单变化时顺带清理熔断表 / 能力缓存。设 0 关闭巡检（退化为"有请求才刷新"的旧行为） |
| TG_MODEL_LIST_TTL | 5 | `/v1/models` 与 `/api/tags` 允许的缓存陈旧度（秒）。列举只读缓存，超过该值就后台刷新（不阻塞响应）；设 0 则每次列举同步探测上游（旧行为，客户端会感到卡顿） |
| TG_LIST_REFRESH_WAIT | 5 | `?refresh=1` 撞上正在飞的刷新时，最多等多久让它落地（秒）。不等待会拿到旧清单，表现为"刚删掉的模型还在" |
| TG_TOOL_CAP_TTL | 600 | 模型「是否支持 tools」这层能力判定的缓存秒数（来源：Ollama `/api/show` 的 `capabilities`，以及上游 400 的反向学习）。带 tools 的请求会跳过已判定不支持的模型；设 0 关闭缓存（每次重新探测） |
| TG_AUTO_MODEL_FALLBACK | 2 | auto 选中的模型在上游被判定不可用时，自动换下一个候选重试的次数。**显式点名模型的请求不降级**（要的就是它，拿不到应当明确报错）；设 0 关闭降级 |
| TG_WD_ENABLED | 1 | 内置运行时看门狗开关（巡检上游模型服务，挂了自动拉起）。设 0/false/no/off 关闭；详见「运行时看门狗（内置自愈）」 |
| TG_WD_TARGETS | (空) | 看门狗巡检目标（逗号分隔的 base URL）。空则由 `$TG_CONFIG_DIR/flash-runtime.json` 的 `port` 推出 `http://127.0.0.1:<port>` |
| TG_CONFIG_DIR | ~/.ollama-token-gateway | config.json / certs / logs 所在目录 |
| TG_LOG_DIR | `$TG_CONFIG_DIR/logs` | 用量日志 `usage.jsonl` 所在目录 |

> **数值型变量写错不会让服务挂掉**：端口、并发、超时、预算、速度参数统一走 `_env_num()` 解析。
> 空串、带单位（`TG_READ_TIMEOUT=600s`）、非数字（`TG_MIN_MAX_TOKENS=32k`）一律**回退内置默认值**并打印
> `⚠️ 环境变量 XXX='600s' 非法，已回退默认值 900`；超出安全区间的值（如 `TG_SPEED_TAU=0`）夹到下限。
> 启动横幅打印的是**实际生效值**，不是原始字符串——所以看到 `文本 900s` 就说明 `600s` 没被采信。

### macOS 后台运行（launchd）

> **2026-11-22 变更：3000 不再由 launchd 托管。** 本机 `bootstrap` 对新 job 恒定 EIO，改 plist
> 后 env 也刷不进去（launchd 沿用加载时的快照），而旧 job 停在 `spawn scheduled` 状态，
> 每 ~10s 试一次、一有重启窗口就抢先占住 3000 —— 症状是"模型明明部署了却 404"（新泳道不在旧 env 里）。
> 现在 job 已 `bootout`，3000 由 `tools/supervisor.py` 守护（连续 3 次探测失败 → 调
> `start-gateway.py` 拉起，实测 50s 恢复）；plist **保留在磁盘上只作 `start-gateway.py` 的
> 环境变量来源**，不再 `launchctl load`。`~/.dsh/dsh-self-heal.sh` 里对应的
> `ensure_service "com.token-gateway.server"` 与 `kickstart` 两处已注释 —— 否则它每 5 分钟会
> 用 `launchctl load` 把 job 装回来，两个 actor 又开始抢端口。
> 下面的内容保留为**回退方案**：若要让 launchd 重新接管，先取消那两处注释、关掉 supervisor 的
> GATEWAY 目标，再按以下步骤装载。

仓库内含 `com.token-gateway.server.plist` 模板：
```bash
cp com.token-gateway.server.plist ~/Library/LaunchAgents/
# 编辑 plist：把 WorkingDirectory 与 ProgramArguments 的路径改为你的实际 clone 位置，
# 并按本机环境修改 TG_RAPID_MLX_HOSTS 等上游地址
launchctl load ~/Library/LaunchAgents/com.token-gateway.server.plist
launchctl start com.token-gateway.server
# 查看状态 / 日志
launchctl list | grep token-gateway
tail -f /tmp/token-gateway.log
```

> 模板里带了 `NO_PROXY=*`：launchd 会把登录 shell 的 `HTTP_PROXY` 一并带进进程，
> 代理停掉后 urllib 连 `127.0.0.1` 也会被转出去（见故障排查「模型列表只剩 auto」）。
> 代码层已固定直连，这个变量是第二道保险。

**改了 plist 里的环境变量后，只做 `kickstart -k` 是不够的**——launchd 会沿用**加载时**记录的那份作业定义，进程重启了但 env 还是旧值（本仓库曾因此出现"把 `TG_READ_TIMEOUT` 改成 600 却仍报 240s"）。必须重新装载：

```bash
launchctl bootout gui/$(id -u)/com.token-gateway.server 2>/dev/null
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.token-gateway.server.plist
```

> 注：`bootstrap` **偶尔**会返回 `Bootstrap failed: 5: Input/output error` 但作业其实已经起来了——先 `curl :3000/health` 确认，别急着重试成两个实例。
> 但若**每次**都报 EIO、`launchctl print` 也查不到该 label，那就是真的没起来：本机实测这种情况下加 `sudo` 就能成功（根因是执行上下文对该 GUI 域没有新增作业的权限，被泛化成 EIO），见故障排查「launchd 加作业报 `5: Input/output error`」。
>
> 验证是否真的生效：看启动横幅里的 `⏱️ 静默预算: 文本 600s / 带图 150s  非流式转发: 缓冲`，或 `launchctl print gui/$(id -u)/com.token-gateway.server | grep TG_`。只改 Python 代码不需要重新装载，`kickstart -k` 即可。

> 仓库里的 `com.llama.flash-next.plist` 是**旧的 llama.cpp 运行时**（alias `qwen3.8-flash-125b`），
> 当前 `:8090` 由 gmlx 提供并由网关看门狗托管，两者抢同一端口，**故本机把它改名成
> `.plist.disabled` 并 `launchctl disable` 掉**。保留文件只为记录回退参数（与 `flash-runtime.json`
> 的 `fallback` 段一致）。

## API 参考

所有 `/v1/*` 接口兼容 OpenAI 客户端。鉴权方式：
- **模型发现端点**（`/v1/models`、`/api/tags`）：**免鉴权**，无需 key。
- **推理端点**（`/v1/chat/completions`、`/v1/completions`、`/v1/embeddings`、`/api/pull`、`/api/delete`）：`Authorization: Bearer <key>`（也支持 `?api_key=<key>`）；`<key>` 必须是 `config.json` 的 `keys` 中存在且 `active: true` 的 key。
- **管理端点**：`X-Admin-Token: <admin.token>`；当 `admin.token` 为空时**跳过校验**（依赖网络层鉴权，见 [安全加固](#安全加固)）。

> ⚠️ **鉴权头区分**：管理接口用 **`X-Admin-Token`** 头，**不是** `Authorization: Bearer`；后者只用于 `/v1/*` 推理端点。

### 公开端点（无需鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` `/admin` `/admin/` | Web 管理台（浏览器打开） |
| GET | `/admin/chat` | 管理台内置聊天页 |
| GET | `/health` `/healthz` | 健康检查 |
| GET | `/v1/models` | 模型列表（合并 Ollama + Rapid-MLX，末尾附虚拟模型 `auto`）；**免鉴权** |
| GET | `/api/tags` | Ollama 兼容模型列表；**免鉴权** |

**`GET /health` 响应**
```json
{"status": "ok", "version": "1.0.0", "uptime": 2506690}
```
`uptime` 为服务已运行秒数。

### auto 虚拟模型（自动分配）

网关内置一个虚拟模型名 **`auto`**：客户端不必在多个本地模型之间手动切换，网关会在**每次请求**时从「本地可用模型池」自动挑一个真实模型，然后完全按该模型正常路由（上下文窗口、图片过滤、上游选择、用量记录均按真实模型处理，与直接指定该模型等价）。

**启用**：默认开启。`TG_AUTO_ENABLED=0` 关闭后，`auto` 不再出现在 `/v1/models`，传入 `model: "auto"` 会走常规的存在性检查并返回 404。另外，在 `global.deny_models` 中写入 `"auto"` 等效于禁用 `auto`，请求直接返回 `403 model_not_allowed`。

**候选池规则**（每次请求实时计算；上游模型列表有 30 秒缓存）：

| 请求类型 | 候选池 |
|---|---|
| `/v1/chat/completions`、`/v1/completions` | 全部**对话**模型；自动排除名字含 `embed` / `bge` / `mxbai` / `gte-` / `e5-` / `rerank` 的嵌入、重排模型 |
| 带图请求（`content` 内含 `image_url` / `image` / `input_image`，或顶层 `images`） | 仅**多模态**模型：部署在 `TG_RAPID_MLX_VLM_HOSTS` 上的模型，或名字含 `vl` / `vision` / `llava` / `minicpm-v` 的模型；若无多模态候选，回退文本模型（图片会被网关按既有逻辑过滤） |
| `/v1/embeddings` | 仅**嵌入**模型；池内没有嵌入模型时返回 `503 auto_no_candidate` |

候选池的过滤顺序是：上游已加载 → `global.deny_models` / `global.auto_exclude` / `TG_AUTO_EXCLUDE` → `global.allow_models` → 能力匹配。若 `allow_models` 中**只写了 `auto`**，视为放行整个池子（仍受 `deny_models` 约束）；否则 `auto` 只能在 `allow_models` 列出的模型中选择。

> `global.auto_exclude` 与 `deny_models` 的区别：前者**只影响 `auto` 的候选池**，被排除的模型仍可被客户端显式调用；后者是全局白名单，显式调用也会 403。想「让 auto 别用某个模型」用前者。

**分配策略**：

| 策略 | 行为 |
|---|---|
| `balanced`（默认） | 先按 prompt 规模给请求**分档**（轻量/常规/深度），再把「分档适配」「绝对质量」「实测速度」按**等权**加权，加上显式偏好、量化保真算出综合分，取最高分。结果稳定可预期，短问答走小模型、复杂任务上大模型 |
| `quality` | 纯**模型精度**降序（参数量 → 量化），忽略请求体量，一律用最强模型；最优质的被占用时让位给次优的空闲模型 |
| `least-busy` | 先按网关侧在飞请求数筛出**空闲**候选，在空闲集合内轮询；全部繁忙时退化为「选负载最低者」，不会直接失败 |
| `round-robin` | 忽略负载与质量，纯轮流（候选按模型名排序，顺序可复现） |
| `random` | 随机挑选 |

繁忙判定基于**网关侧每模型的在飞请求数**（`TG_AUTO_BUSY_THRESHOLD`，默认 1）。含义是「已经有一个请求在使用该模型，就先换一个」，避免多个请求挤在同一模型上排队。这个计数只统计经过本网关的请求——**外部客户端直连上游（例如直接请求 `:11434`）造成的占用，网关无法感知**。

#### 分档与加权打分（`balanced` 策略）

**第一步：给请求分档**（只看请求体，不调用模型）：

| 档位 | 判定条件（任一深度信号命中即深度；否则满足全部轻量条件即轻量；其余常规） | 理想参数量 |
|---|---|---|
| `light` 轻量 | 文本 ≤ `auto_tier_light_chars`（默认 400 字符）且消息 ≤ 3 条且 `max_tokens` ≤ 1024（或不填） | 4B |
| `standard` 常规 | 不满足轻量，也没有深度信号 | 30B |
| `deep` 深度 | 带图、带 `tools`/`functions`、文本 ≥ `auto_tier_deep_chars`（默认 3000 字符）、`max_tokens` ≥ 2048、消息 ≥ 8 条 | 122B |

**第二步：加权求和**，取综合分最高的空闲模型：

```
score = Σ (wᵢ × fᵢ) / Σ wᵢ
```

| 因子 | 含义 | 本机部署权重 | 打分方式（0~1） |
|---|---|---|---|
| `tier` | **分档适配** | **0.00**（关闭） | 模型参数量与本档理想值的**对数距离高斯衰减** `exp(-d²/2σ²)`，σ = 0.35/0.55/0.70（轻/常/深）；深度档只惩罚「偏小」。代码默认 0.30 |
| `quality` | **分任务实测质量** | **0.25** | 取 `model-spec.json` 中**该请求任务族**的客观题正确率（竞赛 / 代码 / 网页文本 / 网页视觉）；规格缺失才回退参数量对数位置 |
| `speed` | **实测吞吐** | **0.25** | `tau/(tau+t)`，t 为该模型在**同 prompt 规模桶**内的实测耗时中位数（`tau` 默认 10s）；桶内不足 12 条样本时改用实测规格估绝对秒数，仍缺则给中性 0.40 |
| `latency` | **响应时间** | **0.25** | 请求感知：`τ/(τ + TTFT + 未命中的 prefill)`（τ=`TG_LAT_TAU`）。长上下文下这条才有分辨力，见「会话粘性」。急需档升到 0.45 |
| `cache` | **会话粘性** | **0.15** | 这段前缀在本模型上还能省下几秒：`saved/(saved+3s)`，再乘「竞争力折扣」`min(1, 最快候选耗时/自身耗时)`。没命中记 0 |
| `pref` | 显式优先 | 0.00 | `global.auto_quality` 表内第 1 位 1.0，之后 `0.85^i`；未配置该表时此因子整体剔除 |
| `quant` | 量化保真 | 0.10 | `F32/BF16/F16 = 1.0 → Q8 ≈ 0.67 → Q4 ≈ 0.17 → Q3/Q2 = 0` |
| `memory` | 内存占用 | 0.10 | `max(权重, RSS+KV)` 在候选池内反向归一化；规格缺失给中性 0.5 |

代码内置默认是 `tier/quality/speed` 各 0.30、`latency/memory` 为 0、`cache` 0.15；上表是**本机部署值**（`config.json` 覆盖），两者不一致时以 config 为准。急需档（`auto_weights_urgent`）为 `tier .15 / quality .15 / speed .10 / latency .45 / pref .10 / quant .05 / cache .08`。

要点：

- **分档、质量、速度三项严格等权**，不存在「先按档位筛掉一批、再按质量挑」的硬顺序，三者各自独立打分后加权求和。权重只影响结果，不改变流程。
- **速度必须用实测，不能用参数量反推**：实测 122B（MLX + 前缀缓存）在 3k~20k 上下文区间比 8B（Ollama，无前缀缓存）快约 2.7 倍（12.1s vs 32.6s），「小模型一定更快」在本机并不成立。旧的 `speed = 1 − quality` 写法与质量完全共线，等价于把质量权重抵消掉一半。
- 速度按 prompt 规模分桶（<3k / 3k~20k / ≥20k token），**不做跨桶回退**：不同量级的耗时不可互换，拿短请求样本顶替长请求等于编造数字。
- 桶号由**上游真实会看到的 token 规模**估算，而不只是用户正文：工具清单与图片同样占 prompt token。实测 12 个工具、5,066 字符的 JSON ≈ 1,967 token，一张 768² 的图 ≈ 578 token。只数正文会把带工具/带图的长会话估进偏小的桶（那里全是纯文本样本，明显更快），使 speed 因子系统性偏高。图片宽高从 data URI 的图头解析（PNG/JPEG），拿不到时按 `TG_IMG_TOKENS_NOMINAL` 计。
- 速度软映射用**绝对时间**而非「相对最快者」：池内一个 0.2s 的微模型会把其余候选统一压到下限，使速度因子失去分辨力。
- 权重为 0 的因子、未配置的因子会从分母里剔除，不会拉低总分（所以配了 `pref` 表时其余因子会等比例放大）。
- **负载是硬约束**：先排除在飞请求数 ≥ `TG_AUTO_BUSY_THRESHOLD` 的候选，再在空闲集合内比综合分；全部繁忙时在负载最低的一撮里比综合分，不会直接 503。
- 参数量的对数尺度让 8B 与 122B 相差约 1.18 个数量级，跨档能拉开足够差距；`tier` 与 `quality` 同权时，**轻量档由分档项主导选小模型，常规/深度档由质量项主导选大模型**。

按 prompt 规模会实际发生什么（以 `gemma4:latest` 8B、`qwen3.5-122b` 122B 为例）：

| 请求 | 档位 | 选中 | 实测耗时 |
|---|---|---|---|
| 「只回复两个字：收到」（6 字符，`max_tokens=16`） | light | `gemma4:latest` | 0.46s |
| 约 500 字符的常规提问 | standard | `qwen3.5-122b` | ~1.3s |
| 4000+ 字符长文总结 / 带 tools / 带图 | deep | `qwen3.5-122b` | ~4s |

想调整倾向，直接改权重即可（env 与 config 二选一，config 优先且无需改 plist）：

```json
{
  "global": {
    "auto_weights": {"tier": 0.5, "quality": 0.3, "quant": 0.1, "pref": 0.1},
    "auto_tier_ideals": [8, 30, 122],
    "auto_tier_light_chars": 600,
    "auto_tier_deep_chars": 3000
  }
}
```

```bash
# 等价的环境变量写法（适合写进 launchd plist）
TG_AUTO_WEIGHTS="tier=0.5,quality=0.3,quant=0.1,pref=0.1"
TG_AUTO_TIER_LIGHT_CHARS=600
```

- 想更省时间：调高 `speed`（默认已与质量等权），或调大 `auto_tier_light_chars` 让更多请求落进轻量档。
- 想一律用最强：`quality` 调到 0.8 以上并把 `speed` 降到 0，或直接 `TG_AUTO_STRATEGY=quality`。
- 想更偏向实测最快的模型：把 `speed` 提到 0.5 以上；反过来把 `speed` 设为 0 即完全忽略实测耗时。
- 速度样本冷启动（新部署、新模型）：窗口内不足 `TG_SPEED_MIN_SAMPLES` 条时该因子给中性 0.40，运行 `TG_SPEED_MIN_SAMPLES` 次后会自然校准；也可调大 `TG_SPEED_TAU` 让速度分更平缓。

#### 实测规格 `model-spec/`：四个维度 + 能力硬约束

`quality` / `speed` / `latency` / `memory` 四个因子不再靠参数量或名字猜，而是由 `model-spec/` 里的脚本**实测**产出快照 `model-spec.json`，网关按文件 mtime 自动重载（路径由 `TG_MODEL_SPEC` 指定，默认 `~/.ollama-token-gateway/model-spec/model-spec.json`）。`auto_use_spec`（默认 true）可整体回退到旧的启发式。

| 脚本 | 产出 | 口径 |
|---|---|---|
| `bench_speed.py` | `speed.json` | 受控独占下按 prompt 规模（1k/5k/20k）测 prefill 与 decode tok/s，另测并发降速因子 |
| `bench_latency.py` | `latency.json` | 流式首 token（TTFT）中位数与 p95、短输出端到端耗时、并发下 TTFT |
| `bench_quality.py` | `quality.json` | 混合题库客观正确率 0.75 + flash 盲评 0.25，仅作总质量与回退 |
| `bench_quality_tasks.py` | `quality_tasks.json` | **按任务族分测**，见下表；客观题程序化核对，错误样本（上游 5xx）重试后仍失败则不进分母 |
| `bench_capability.py` | `capability.json` | 实测模态与工具能力：`mmproj` 挂载证据、`/api/show` 的 capabilities、真实带图请求探测 |
| `bench_memory.py` | `memory.json` | GGUF 权重字节 + `proc_pidinfo` RSS + KV 推算，取 `max(权重, RSS+KV)` |
| `run_spec.py` | `model-spec.json` | 合并上述结果，在候选池内归一化出 `decision.{quality,speed,latency,memory}` |

任务族（`quality.by_task`，全部为 0~1 正确率，括号内为有效样本）：

| 任务族 | 题量 | 输入形态 | 说明 |
|---|---|---|---|
| `contest` | 120 | 纯文本 | 竞赛解题：数论（模幂/模逆/CRT/欧拉函数）、组合（Catalan/错排/容斥/隔板）、概率与期望、图论（Cayley/正则/二分图）、DP（背包/爬楼梯/LIS/LCS/编辑距离）、字符串（KMP/最小周期）、算法计数 |
| `code` | 100 | 纯文本 | 代码工程：语言语义、调试、复杂度、SQL/Docker/Git/HTTP、异步与异常 |
| `agent_text` | 150 | 纯文本 | 网页操控的**文本场景**：90 题 DOM/CSS/XPath、shadow DOM、无障碍树、表单、遮罩拦截、坐标决策 + 60 题 `agent_instr`（指令在前、4 条注入在后、须选对工具） |
| `agent_ocr` | 48 | **真实图片**（合成截图） | 视觉接地的网页操控：验证码、按钮、勾选态、图表读数；后 24 题专测**精确读数**（小数位、负号、千分位、欧洲小数逗号、前导零、包围盒几何、多列定位） |

判据在 `precise_check.py`：结论行优先（写出"答案是 X"就只认 X）、choice 需作答标记（复述选项算未作答）、exact 带词边界并识别 markdown 代码块里成行的答案、contains 的纯数字必须独立出现且支持 LaTeX 分数（`\dfrac{3}{8}` → `3/8`）。改判据后用 `replay_judge.py` 对已落盘明细重判，不必重跑模型——前提是 detail 存得上完整 answer（当前 1200 字上限，实测无一条触顶）。

两个关键约束：

- **能力是硬约束，不是分数**：`capabilities.vision=false` 的模型在带图请求里直接出局，不会因为质量分高而被选中；`agent_ocr` 对它们记 `N/A`（`skipped`），既不是 0 也不是满分。旧实现只按模型名里的 `vl/vision` 判断，导致名字不含视觉关键字的视觉模型（本机 flash 挂了 `mmproj`）被当成文本模型、图片在网关侧被丢掉。
- **任务族判定**：`_auto_req_task()` 先看工具名，再看正文关键词，优先级 `agent > code > contest`；消息里出现 `image_url` 时网页类请求升级为 `agent_ocr`。判错族只影响取哪一列质量分，不改变候选池。

#### 增量复测与离线校验

`BENCH_ONLY` 用逗号分隔模型键名，`--only` 用逗号分隔题组。只设前者会重测所选模型的全部适用题目，其他模型的明细保持原样。只设后者会重测所有模型的对应题组。两个筛选条件同时使用时取交集。题组可选 `contest`、`code`、`agent_short`、`agent_instr` 和 `agent_ocr`，其中 `agent_text` 同时选择 `agent_short` 和 `agent_instr`。移除两个筛选条件才会按当前模型清单全量重建。

以下命令使用本地快照和模拟答复，不需要运行中的网关或模型。

```bash
python3 tests/test_quality_snapshot.py
```

以下示例会向配置的模型发送评测请求，并更新 `model-spec/quality_tasks.json`。合并规格前可以先看差异。

```bash
BENCH_ONLY=qwen4omlx python3 model-spec/bench_quality_tasks.py --only agent_instr
git diff --stat -- model-spec/quality_tasks.json
python3 model-spec/merge_quality_tasks.py
```

全量重建或选择含 `agent_ocr` 的题组时，脚本会先检查 `capability.json`。每个所选模型都需要明确的布尔值 `vision`。能力记录缺失，或已有 OCR 成绩与 `vision=false` 冲突时，评测在发送请求前停止。仅补测文本题时可以沿用旧的 OCR 记录。首次只跑文本题的视觉模型需要补测 `--only agent_ocr` 后才能合并。仅确认不支持视觉的模型会将 OCR 标为 `skipped`。

旧快照无法读取、模型或题组未知、任一模型的任一实测题组全部请求失败，都会阻止写入。短问答和工具题分别检查。个别请求失败仍从分母剔除，答错的题照常计分。合并时也会检查历史明细中的整组失败，并拒绝用跳过的 OCR 覆盖已有成绩。

脚本先写同目录临时文件，检查原文件是否已变化，再原子替换。请串行执行写入同一快照的命令。文件的 `generated_at` 表示生成时间。每个模型的 `updated_at` 和 `updated_groups` 表示最近一次更新的时间与范围。未重测的旧记录可以没有这两个字段。首次只测部分题组可以保存明细，合并前需补齐适用题目。合并脚本会先备份规格文件，保留其余模型、综合分、速度、时延和内存数据。

#### 急需标记（实时场景）

`latency` 常驻但默认权重为 0，因此**现有路由行为不变**。是否抬高它完全由请求侧显式打标决定，网关不从 `max_tokens` 反推意图：

| 通道 | 写法 |
|---|---|
| 请求头 | `X-Gateway-Urgent: 1` 或 `X-Gateway-Priority: latency` |
| 请求体 | `"urgent": true` / `"priority": "latency"` / `"latency_priority": true` |

标记命中后切到 `auto_weights_urgent`（`latency` 0.45 主导、`tier` 与 `speed` 让位），请求体里的私有字段在转发前剥离，不会传到上游。显式否定（`0/false/off/normal`）同样生效。实测效果：21k 字符的深度请求在无标记时走 122B（TTFT 619ms），标记后改走 30B-A3B（TTFT 22ms）；带图请求仍受视觉能力硬约束，无法被标记绕过。

#### 会话粘性：别让同一段上下文重算一遍

上游（llama.cpp / Ollama / gmlx）都按 **token 前缀** 复用 KV。同一段上下文换个模型，
等于把整段重算一遍；留在原模型上则 prefill≈0，只剩 decode。差价用实测斜率算得出来
（`model-spec` 的 `speed.prefill_ms_per_token`，由相邻桶差分得出，见下表）：

| 模型 | prefill 斜率 | 15k 上下文的 prefill | 命中后 |
|---|---|---|---|
| `qwen3.8-flash-next` (flash) | 0.949 ms/token | **14.2s** | ~5.0s（只剩 decode） |
| `qwen3-30b-a3b` (mid) | 0.434 ms/token | 6.5s | ~3.3s |
| `qwen3-4b` (light) | 0.451 ms/token | 6.8s | ~2.8s |
| `gpt-oss:20b` (gptoss) | 0.401 ms/token | 6.0s | ~4.3s |

实测证据（本机，真实请求）：

```
turn1  prompt=3693  cached=74      el=1.81s   ← 冷启
turn2  prompt=3708  cached=3694    el=0.40s   ← 命中 99.6%，快 4.5 倍
turn3  prompt=3711  cached=3697    el=0.10s
```

同一现象在 gmlx 的长会话上有更极端的记录（2026-11-15）：未截短的同会话
`p=142474 / cached=141942`（99.6%）、`ttft 2.15s`；而把历史删出前缀后
`cached=0`、`ttft 20~41s`。

**做法**：网关维护一张"前缀 → 哪个 (模型, 上游) 真的算过它"的表。

- 指纹按 message 边界累积：`h_k = H(h_{k-1} ‖ H(msg_k))`，并用 `tools` 定义做盐。
  累积而不是整段哈希 —— agent 续写时请求 = 上一轮请求 + 新消息，整段哈希必然不命中，
  而 `h_{N-1}` 正好等于上一轮的末端边界。
- 记账粒度是 `(模型, 上游)`：同名模型挂在两个实例上时 KV 不通用（本机 gpt-oss 就同时在
  `11434` 与 `11436`）。
- 只有**成功**且上游回报了 `prompt_tokens` 的请求才登记。命中量按年龄打折
  （半衰期 15 分钟），因为上游可能已经换掉 KV。
- 每条请求把命中量折算成"省下的秒数"，同时进入两个地方：`speed` 用**有效耗时**
  （冷启耗时 − 抵扣）、`cache` 因子用绝对秒数。`latency` 也换成请求感知口径
  `τ/(τ+TTFT+未命中的 prefill)`——15k 上下文冷启的 TTFT 是 6~14 秒，静态 TTFT 分对这件事
  完全无感，实时场景会选错模型。
- 三条决策规则（都只在命中 ≥ `TG_PREFIX_MIN_TOKENS` 时生效）：
  1. **迟滞**：与最优候选的有效耗时相差 ≤ `TG_PREFIX_STICKY_EXTRA_S`（2s）时，留在原模型；
  2. **短排队**：原模型只是被别的会话占着（在飞 ≤ `TG_PREFIX_BYPASS_MAX_LOAD`）且能省
     ≥ `TG_PREFIX_BYPASS_MIN_S`（2s）时，宁可排队等它，也不换模型重算；
  3. **急需请求不参与**：实时游戏等不起，宁可换一个冷的。

**效果**（`~/.ollama-token-gateway/auto-sim/sim_cache.py`，会话制负载：每轮上下文增长、
上一轮结束才发下一轮；KV 按单槽模型只保留最近一个会话的前缀；8 种子平均）：

| 并发会话 | 指标 | 现行（无亲和） | 会话粘性 | 变化 |
|---|---|---|---|---|
| 4 | 实际 prefill | 59k tok | 42k tok | **−29%** |
| 4 | 平均时延 | 9.99s | 9.66s | −3.3% |
| 4 | 会话内换模型 | 4.5 次 | 1.5 次 | −67% |
| 8 | 实际 prefill | 200k tok | 169k tok | **−16%** |
| 8 | 平均时延 | 19.38s | 17.84s | **−8.0%** |
| 8 | p95 时延 | 39.8s | 36.6s | −8.0% |
| 8 | 最坏时延 | 58.6s | 50.6s | −13.7% |
| 8 | 质量（分族正确率） | 0.862 | 0.868 | +0.6pp |

单会话（就是最典型的 agent 循环）本来就不会乱跳模型，所以没有差别；并发越高、
模型越少，"被别的会话挤走 → 整段重算"越常见，收益越大。

观测：`GET /api/admin/status` 新增 `prefix_cache`（条目数、命中请求数、命中 token 数、
按模型的条目分布），路由日志里会直接写出抵扣量：

```
🎲 auto → gpt-oss:20b @ http://127.0.0.1:11436（… cap=0.33 …）；前缀命中 3691tok，省 1.5s（估 1.5s 而冷启 3.0s）
🧠 前缀缓存登记 gpt-oss:20b · 4 个边界 · 3708 tok，本次命中省 1.5s
```

不想用可以整体关掉：`TG_AUTO_WEIGHTS="cache=0"`（回到每轮独立选择）。

#### 质量排序规则（`quality` 策略）

评分按三级比较，越靠前越优先：

| 优先级 | 依据 | 说明 |
|---|---|---|
| 1 | **显式优先表** | `global.auto_quality` / `TG_AUTO_QUALITY` 列出的模型按列表顺序优先，可覆盖任何启发式 |
| 2 | **参数量** | 优先取上游元数据（Ollama `/api/tags` 的 `details.parameter_size`，如 `8.0B`）；取不到时从模型名解析（`122B`）。名字里 `A10B` 这类**激活参数**会被忽略，只认总参 |
| 3 | **量化精度** | 参数量相同时比较量化档位：`F32 > BF16/F16 > Q8 > Q6 > Q5 > Q4 > Q3/Q2` |

选择逻辑：

1. 候选按上述三项**降序**排序；
2. 跳过在飞请求数 ≥ `TG_AUTO_BUSY_THRESHOLD` 的模型；
3. 取剩余里的**第一个**，即最强的空闲模型；
4. 全部繁忙时，在**负载最低**的候选里取质量最高者——不会因为繁忙直接返回 503，也不会无脑降级到最弱模型。

`balanced` 策略同样尊重这张表：**表内模型只要在候选池里，就只在表内挑**（表内再按综合分排序），避免被分档或质量分反超；表内模型全部不可用时才回落全量候选。如果你认为参数量不能代表实际效果，可以直接指定顺序（别名会被自动展开）：

```json
{
  "global": {
    "auto_quality": ["qwen3.5-122b", "gemma4:latest", "qwen2.5vl:3b"]
  }
}
```

**如何确认选中了谁**：
- 响应头 **`X-Gateway-Model: <真实模型名>`**
- 响应头 **`X-Gateway-Auto-Tier: light|standard|deep`**（本次决策使用的请求档位）
- 响应体的 `model` 字段（上游回显的真实模型名）
- 服务日志：`🎲 auto → <模型> @ <上游>（<选择理由：档位 + 综合分 + 各因子得分>）→ <客户端IP>`

**示例**
```bash
curl -s http://localhost:3000/v1/chat/completions -D - \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"你好"}],"stream":false}'
# 响应头会带：X-Gateway-Model: <实际选中的模型>、X-Gateway-Auto-Tier: light
```

**注意**
- 默认 `balanced` 策略下，**同一条件下（同样的 prompt 规模与能力要求）连续请求会稳定命中同一个模型**（不会一会儿一个）。只有跨档（输入变长变短）、能力变化（带图 / tools / embeddings）或最优候选被占用时才会切换，切换原因与各因子得分都会写进服务日志。需要绝对固定的输出风格时，仍建议显式指定模型。
- 分档只看**请求特征**（字符数、消息条数、`max_tokens`、是否带图/工具），不做语义理解：一段 300 字的深奥问题仍会归入轻量档。如果任务对精度敏感，把 `auto_tier_light_chars` 调小（例如 120），或直接显式指定模型。
- 「繁忙」是**网关视角**的并发，不是上游的真实队列深度。若某模型被外部进程占满，网关仍会把它当作空闲模型选中，此时表现为该请求变慢而非被跳过。想更保守，可把 `TG_AUTO_BUSY_THRESHOLD` 调大。
- 被 `auto_exclude` 排除的模型**不会**从 `/v1/models` 或管理台消失——它们仍然可用，只是 `auto` 不再分配。这样既避免 `auto` 命中不合适的模型，又不影响显式调用。
- `auto` 只出现在 `/v1/models`，且排在列表**末尾**——不改变「客户端默认取第一个模型」的既有行为；`/api/tags`（Ollama 兼容端点）不含 `auto`。
- Web 管理台的「模型管理」页会额外显示一条 `auto`（紫色 `🎲 auto` 徽章、大小显示为 `—`），它来自 `/api/admin/models` 的虚拟条目，**不可拉取、不可删除**。

#### 贵模型只服务难请求（`TG_AUTO_DEEP_ONLY`）

`balanced` 的 quality 因子按参数量对数归一，同一候选池里最大的那个**恒得 1.00**。大模型比小模型快时这没关系，反过来就灾难：本机 125B 解码约 40 t/s、27B 约 90 t/s，一句「1+1」也会被判给 125B，把 111 GB 权重的加载和 3 倍延迟花在不需要的地方。速度因子是实测的，会部分抵消，但两者分差往往只有 0.03~0.05，扛不住负载波动。

`TG_AUTO_DEEP_ONLY` 把「贵模型只服务难请求」从**概率事件**变成**硬约束**：

```bash
TG_AUTO_DEEP_ONLY=qwen3.8-flash-next        # 或写别名 qwen3.8-flash
```

- 只在**轻量档 / 常规档**把名单里的模型摘出候选池，**深度档不受影响**——所以大模型仍然服务长请求、带图、带 tools 的请求。
- 「摘空」是刻意的：如果摘完候选池一个不剩，该档**不生效**（回退到全池），否则小机器上一个档位会直接 502。
- 默认空集，不改变既有行为；等价配置项 `global.auto_deep_only`（数组）。

#### 参数量覆写（`TG_MODEL_PARAMS`）

`auto` 判断模型强弱要靠参数量。对 Ollama 上游能读 `/api/show` 的元数据，对其他运行时就只能**从模型名里猜数字**。换到 gmlx 之后名字是 `qwen3.8-flash-next`，猜不出 → `tier_fit` 与 `quality` 双双落到 0.35 的中性低分，排在有参数量的 `qwen3.8:27b` 之后，**表现为深度档不再选 125B 而退回 27B**（本仓库切运行时踩过的坑）。

```bash
TG_MODEL_PARAMS=qwen3.8-flash-next=125        # 逗号分隔可写多个：a=8,b=27
```

优先级：**`TG_MODEL_PARAMS` 覆写 > 上游元数据 > 名字推断**。覆写值同样参与 `TG_AUTO_TIER_IDEALS` 的分档适配度计算。

### OpenAI 兼容端点

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | 聊天补全，支持 `stream=true` |
| POST | `/v1/completions` | 文本补全 |
| POST | `/v1/embeddings` | 向量（代理上游） |
| — | `/models`(免鉴权) `/chat/completions` `/completions` `/embeddings` | 上述 `/v1/*` 的别名（`/models` 同 `/v1/models` 免鉴权） |
| — | `/api/pull` `/api/delete` | Ollama 兼容写操作，代理到 Ollama 上游（需 Bearer） |

**`GET /v1/models` 响应（免鉴权）**
```json
{
  "object": "list",
  "data": [
    {"id": "qwen2.5vl:3b", "object": "model", "created": 0, "owned_by": "ollama"},
    {"id": "gemma4:latest", "object": "model", "created": 0, "owned_by": "ollama"},
    {"id": "muse-glimmer", "object": "model", "created": 0, "owned_by": "rapid-mlx"}
  ]
}
```

**`POST /v1/chat/completions` 请求**
```bash
curl http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-ollama-xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"gemma4:latest","messages":[{"role":"user","content":"你好"}],"stream":false}'
```
**非流式响应**（标准 OpenAI 格式，字段以上游为准）
```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1730000000,
  "model": "gemma4:latest",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "你好！"}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 8, "completion_tokens": 5, "total_tokens": 13}
}
```
**流式响应**（`stream: true`，SSE，每行 `data: {...}`，最后 `data: [DONE]`）
```
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"你"}}]}
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"好"}}]}
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":5,"total_tokens":13}}
data: [DONE]
```

**`POST /v1/embeddings` 请求/响应**（代理上游，字段以上游为准）
```bash
curl http://127.0.0.1:3000/v1/embeddings \
  -H "Authorization: Bearer sk-ollama-xxxxxxxx" -H "Content-Type: application/json" \
  -d '{"model":"nomic-embed-text:latest","input":"hello"}'
```
```json
{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.013,-0.007]}],"model":"nomic-embed-text:latest","usage":{"prompt_tokens":1,"total_tokens":1}}
```

**错误响应格式**（所有错误统一）
```json
{"error": {"message": "无效的 API Key", "type": "invalid_api_key", "code": "invalid_api_key"}}
```
| HTTP | code | 含义 |
|---|---|---|
| 400 | `bad_request` | 请求体不是合法 JSON |
| 401 | `invalid_api_key` | 缺少或无效的 API Key |
| 401 | `admin_auth_failed` | 管理接口 token 错误 |
| 403 | `api_key_disabled` | 该 key 已停用（`active:false`） |
| 429 | `rate_limit_exceeded` | 超出该 key 的 QPS 限制 |
| 429 | `quota_exceeded` | 超出每日/每月 token 配额 |
| 429 | `too_many_requests` | 全局并发已满，或 Rapid-MLX 上游串行队列等待超时（`TG_MLX_SERIAL_WAIT`），请稍后重试 |
| 404 | `key_not_found` | 删除 key 时无匹配 |
| **504** | `upstream_timeout` | 上游在静默预算（`TG_READ_TIMEOUT`）内没返回任何字节 |
| **502** | `upstream_broken` | 上游中途断连，或声明了 `Content-Length` 却没发全 |
| **500** | `internal_error` | 网关内部未捕获异常；日志会带完整堆栈（`❌ do_POST 未捕获异常`） |

> 响应头会暴露用量（CORS `Expose-Headers`）：`X-Token-Usage`、`X-Quota-Remaining`、`X-RateLimit-Limit`。

#### 转发与超时语义（长上下文为什么会"被取消"）

网关对上游的读取**不是整段计时**：`TG_READ_TIMEOUT` 是"连续多久没有任何字节"的静默上限。理解这一点对排查长上下文失败很关键。

| 场景 | 网关行为 |
|---|---|
| 流式（`stream: true`） | 收到上游响应头就立即转发，正文边读边发；上游失败时补一条 `data: {"error":...}` 事件（**不发 `[DONE]`**，避免被当成正常结束） |
| 非流式（默认） | **先缓冲完整正文，读完再发**，并带上 `Content-Length`。成功 = 完整 JSON；失败 = 明确的 5xx，而不是一个"看起来正常但内容不完整"的 200 |
| 上游声明 `Content-Length` 但没收全 | 判为 `upstream_broken`（502），不会把半截内容当成功返回 |
| 上游在预算内一个字节都没给 | `upstream_timeout`（504），日志记 `⏱️ 上游超时 Ns（静默预算 Xs）` |
| 读取超时 | **不重试**：重试只会把已经等过的预算再翻一倍，5 万 token 的生成也没必要跑两遍 |

> 为什么要缓冲：旧版连上上游就先把 200 响应头发给客户端，之后若读取超时只能断流——客户端收到的是"截断的 200"，多数客户端会把它显示成"用户已取消 / 请求被取消"。缓冲后同样的故障会变成明确的 504，客户端能正确提示并重试。
>
> 代价是**首字节时间 = 上游完整生成时间**（非流式请求本来就拿不到增量）。若某个客户端对首字节延迟敏感（例如自带 300s 首包超时），可设 `TG_BUFFER_NONSTREAM=0` 退回旧行为。

**容量参考**（本机 122B 4-bit，M 系列 256GB）：5 万 token 上下文的预填充约 100~150s，加生成约 2~4 分钟；两条大请求排队时会成倍增长。这就是生产环境把 `TG_READ_TIMEOUT` 设为 **600** 的原因。


### 管理端点（`/api/admin/*`）

> 所有 `/api/admin/*` 均需 `X-Admin-Token: <admin.token>`；`admin.token` 为空时无需该头（依赖网络层鉴权）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/admin/status` | 服务器状态 + 各 key 用量 |
| GET | `/api/admin/usage?days=7` | 历史用量统计 |
| POST | `/api/admin/keys` | 新增 / 更新 key |
| GET | `/api/admin/keys/list` | 完整 key 列表（含明文 key，慎用） |
| DELETE | `/api/admin/keys/<prefix>` | 按前缀删除 key |
| GET | `/api/admin/models` | 已安装模型（合并 Ollama + Rapid-MLX） |
| POST | `/api/admin/models/pull` | 拉取模型（异步任务） |
| GET | `/api/admin/models/pull/status` | 拉取进度 |
| DELETE | `/api/admin/models/pull/<taskId>` | 取消拉取 |
| DELETE | `/api/admin/models/<name>` | 删除模型 |
| GET | `/api/admin/recent-logs?limit=50` | 最近请求日志 |

**`GET /api/admin/status` 响应（节选）**
```json
{
  "status": "ok", "uptime": 3600,
  "ollama": "http://127.0.0.1:11434",
  "rapid_mlx_hosts": ["http://127.0.0.1:8090", "http://127.0.0.1:8088"],
  "active_concurrency": 0, "max_concurrency": 256,
  "listen": "0.0.0.0:3000",
  "keys": {
    "sk-ollama-abc...": {"name": "alice", "active": true,
      "daily_used": 1234, "daily_limit": 1000000,
      "monthly_used": 5678, "monthly_limit": 30000000, "daily_requests": 12}
  },
  "log_file": "/Users/you/.ollama-token-gateway/logs/usage.jsonl", "log_size_mb": 0.02
}
```

**`POST /api/admin/keys` 请求**（`key` 省略时服务端自动生成 `sk-ollama-<48hex>`）
```json
{"name": "alice-laptop", "daily_tokens": 1000000, "monthly_tokens": 30000000,
 "qps": 5, "rate_limited": true, "active": true}
```
响应：`{"message":"Key 已保存","key":"sk-ollama-...","name":...,"daily_tokens":...,...}`

**`DELETE /api/admin/keys/<prefix>`** 响应：`{"message":"已删除 1 个 Key","removed":["sk-ollama-..."]}`

```bash
ADMIN_TOKEN=...   # 若 config.json 的 admin.token 为空，可省略此头
curl http://127.0.0.1:3000/api/admin/status -H "X-Admin-Token: $ADMIN_TOKEN"
curl -X POST http://127.0.0.1:3000/api/admin/keys -H "X-Admin-Token: $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"alice","daily_tokens":1000000,"monthly_tokens":30000000,"qps":5,"rate_limited":true,"active":true}'
```

## 上游模型服务（gmlx config 模式）

`gmlx` 支持同时驻留多个模型，每个模型有自己的 `BatchGenerator`。

网关要不要串行化，取决于**这个上游模型自己能不能混批**，而判据是 `/v1/models` 里的
`speculative` 字段 —— 缺陷发生在投机解码的 mid-flight 注入路径上（draft 张量宽度与目标
batch 不符），不带投机的模型走不到那段代码：

| 上游模型 | speculative | 同模型并发 | 网关行为 |
|---|---|---|---|
| qwen3.8-flash-next（MTP drafter） | `true` | 2 并发 3 轮 **6/6 全 500** | `host\|model` 排队 |
| gemma4-9B / qwen3.8-27B | `false` | 4 并发 ×4 轮 **输出逐字节一致、0 错误** | 不排队，直接放行 |

所以 `_mlx_lock_key()` 返回空串就表示「不用等」，`_proxy_serialized` 直接转发。实测数据见
[小模型并行实测](#小模型并行实测两模型--四个并发)。回退开关：

```bash
TG_MLX_SERIAL_MODE=spec    # 默认：只串行带投机的模型
TG_MLX_SERIAL_MODE=model   # 上一版：每个模型各一把锁（都排队）
TG_MLX_SERIAL_MODE=host    # 最早：整个 host 一把锁
```

### 配置

`flash-runtime.json` 的 `config` 字段指向 `gmlx-serve.yaml`，由 `tools/start-flash.py`
以 `gmlx serve --config` 启动；`host`/`port`/`no_auth` 仍由 `flash-runtime.json` 给出并作为
命令行覆盖。不设 `config` 时退回原来的单模型命令行（llama.cpp 回退路径不受影响）。

当前生产配置（**单模型 + 前缀缓存**，2026-11-11 起）：

```yaml
server:
  max_models: 1
  prefill_step_size: 2048        # 决定 APC 检查点网格，见下节
  cache:
    enabled: true                # 前缀缓存，默认关闭
    exact_entries: 8
profiles:
  nothink: {thinking: off}       # 等价于原来命令行的 --thinking off
models:
  qwen3.8-flash-next:
    path: ~/models/qwen3.8-flash-next/....gguf
    mmproj: ~/models/qwen3.8-flash-next/mmproj-F16.gguf
    profile: nothink
    speculative: true
    draft_gguf: ~/models/flash-drafter/....gguf
    speculative_width_cap: 1
    pin: true                    # 主力模型常驻，绝不换出
```

`flash-runtime.json` 的 `env` 段负责注入只有 env 入口的开关（`GMLX_APC_CKPT_*`），
不走调用者的 shell —— 否则换个终端重启，缓存行为会静默改变。

### 为什么把 27B 副本下线

曾经挂过 `qwen3.8-27b-mlx`，想让「轻量请求走 27B、长上下文走 125B」分摊排队。实测不值：

| 指标 | 125B（MTP 投机） | 27B |
|---|---|---|
| 干净环境 decode | **60 ~ 135 tok/s**（服务端 `[spec] rate=1.000`） | 34.6 tok/s |
| 与 13 万 token prefill 并存 | prefill 713→、decode 77.8 | decode 34.6 → **2.2** tok/s |
| 常驻内存 | 119.5 GB（单模型） | +27B 权重与 KV |

即**轻量请求走 27B 反而更慢**，而它带来的并行只在「另一个请求正在 prefill」时才体现，
收益小于它挤占的内存与加载时间。配置留在 git 历史里，恢复只需把 `qwen3.8-27b-mlx` 段加回来
并把 `max_models` 提到 2。

### 三个必须知道的坑

1. **不要用 gmlx 的 `aliases:`**。它会把别名也当成独立 id 返回给 `/v1/models`，且
   `resident`/`pinned`/`family` 字段与真实模型完全一样 —— 网关无法分辨，于是同一个
   上游模型会因为别名拿到两把串行锁，照样混批。别名统一交给网关的 `TG_MODEL_ALIASES`，
   且**必须映射到上游真实 id**。
2. **模型 id 不能与网关已有别名冲突**。`TG_MODEL_ALIASES` 里有
   `qwen3.8-27b=qwen3.8:27b`（指向 Ollama），所以若要在 gmlx 上也挂一份，必须叫
   `qwen3.8-27b-mlx`；否则网关发出的名字会被改写成 Ollama 名字，这个副本永远路由不到。
3. **Ollama 的 blob 可以直接喂给 gmlx**：`ln` 硬链接成 `.gguf` 即可，不额外占盘。已实测
   `gemma4`、`qwen3.8:27b` 可加载；`qwen2.5vl` 的 arch 不被支持
   （`[discover] skip (unsupported arch 'qwen25vl')`）。

### 实测（本机，M3 Ultra 256 GB）

| 场景 | 结果 |
|---|---|
| 同模型 2 并发（APC 关闭时） | 3 轮 **6/6 全 500**（`Cannot broadcast`） |
| 同模型 2 并发（串行锁 + APC 开启） | 3 轮 **6/6 全 200**，单请求 0.36~0.73s |
| 异模型并发（隔离实例 gemma4 + 27B） | **4/4 全 200**，并发 5.72s < 串行 7.78s |
| 27B 有 13 万 token prefill 并存时 | prefill 226→17 t/s、decode 34.6→2.2 t/s |
| 27B 下线后独立内存占用 | active 140.1 G → **119.5 G** |

最后两行是多模型并行的真实代价：**共享 GPU/内存带宽，大 prefill 会把邻居拖慢**。
并行是"同时进行"，不等于"互不影响"。要真正的隔离只能拆到不同物理机。

### 排错

- `/health` 与网关日志里锁键形如 `http://127.0.0.1:8090|qwen3.8-flash-next`；若只看到
  裸 host，说明该 host 被判定为单模型（探测失败或 `/v1/models` 只返回一个 id），此时
  行为等同串行化首个版本。
- 27B 返回空正文且耗时异常长：多半是触发了「推理模型空正文 → 以 max_tokens=4096 重发」
  逻辑，不是慢。看网关日志里有没有 `🔁 推理模型空正文`。
- `APC enabled (..., disk=False)` 里的 `block_size`/`num_blocks` 是 APC 自己的块参数，
  与本机调优用的 `prefill_step_size` 不是一回事。

## 小模型并行实测（两模型 × 四个并发）

问题：把请求分给两个**小模型**能不能换来吞吐？还是只是把同一块内存带宽分给两拨人？

环境：隔离实例 `gmlx serve --config gmlx-small.yaml`（:8091，`max_models: 2`，**cache 关闭**，
`prefill_step_size: 2048`），同一进程驻留 gemma4-9B（9.6 GB）与 qwen3.8-27B（16.8 GB）。
每条请求 200 token，prompt 极短（把 prefill 压到可忽略），先跑一遍串行做基线，再用同一批
请求同时发起。工具：`tools/bench-parallel.py`。

| 模型 | n | 串行 agg | 并发 agg | speedup | 并发度 | 单请求 decode |
|---|---|---|---|---|---|---|
| gemma4-9B | 1 | 108.9 t/s | 109.0 t/s | 1.00 | 1.00 | 112 → 112 |
| gemma4-9B | 2 | 108.9 t/s | **156.4 t/s** | 1.44 | 2.00 | 112 → 81 |
| gemma4-9B | 4 | 108.9 t/s | **216.4 t/s** | **1.99** | 3.98 | 112 → 57 |
| qwen3.8-27B | 1 | 32.0 t/s | 31.9 t/s | 1.00 | 1.00 | 56 → 56 |
| qwen3.8-27B | 2 | 32.0 t/s | **41.6 t/s** | 1.30 | 2.00 | 56 → 38 |
| qwen3.8-27B | 4 | 31.9 t/s | **52.7 t/s** | 1.65 | 3.95 | 56 → 25 |
| gemma + 27B（各 1） | 2 | 50.7 t/s | 58.5 t/s | 1.15 | 1.76 | — |
| gemma×2 + 27B×2 | 4 | 50.8 t/s | 77.6 t/s | 1.53 | 3.36 | — |

读法：

1. **小模型批处理近乎线性**：9B 在 n=4 时聚合吞吐 1.99×（109 → 216 t/s）。decode 阶段每个
   token 都要把全部权重读一遍，4 条请求共享一次读 → 省下的正好是权重带宽。
2. **越大越不线性**：27B 同样 n=4 只有 1.65×（32 → 53 t/s）。它本身已经贴着带宽上限
   （单请求 56 t/s），批处理只能摊薄一部分，注意力与 KV 的开销随 batch 线性上涨。
3. **异模型并发不是"双倍"**：`speedup` 由最慢那条请求决定。gemma 1.8s 就跑完、27B 要 5.7s，
   所以 2 并发的 speedup 只有 1.15 —— 收益体现在 agg（50.7 → 58.5），不是墙钟。
4. **并发度是"平均同时在飞"**，`Σ(单请求墙钟) / 墙钟跨度`。2 请求完全重叠 ≈ 2.0，纯串行 ≈ 1.0。
   异模型那行只有 1.76/3.36，就是因为快模型提前退场，后半程只有慢模型在跑。
5. **跨进程没有额外魔法**：gemma 走 Ollama(:11434)、27B 走 gmlx(:8091) 时 speedup 1.19，
   与同进程内异模型（1.15）一致 —— 决定收益的是同一块 GPU/内存，不是进程边界。

### 并行 ≠ 互不影响

逐条请求的 decode 从 112 → 57 t/s（gemma n=4）、56 → 25（27B n=4）。**总吞吐涨了，但每条
请求都慢了一倍**。所以：

- 交互式使用（一个人问一句等一句）开并发只会更慢；
- 批量/多用户场景才吃得到聚合吞吐；
- 要真正隔离只能拆物理机。

### 两个测量陷阱

1. **Ollama 默认不批处理**：同一台机上 `gemma4:latest` 4 并发时，单请求 decode 稳在 93 t/s
   不降、聚合只从 73.7 涨到 85.5 —— 说明请求在排队而不是合批（`OLLAMA_NUM_PARALLEL` 默认 1）。
   拿它当"gmlx 不行"的证据会得出反向结论。
2. **同一台机器跨时间窗的数字不能直接比**：本机在连续压测约 40 分钟后出现过一轮所有模型
   一起掉 30~50%（27B 56 → 29 t/s，gemma 112 → 78 t/s）的窗口，停止 Ollama 常驻后恢复。
   A/B 复测（`ollama stop` → 起 → 停）三次数值完全一致，说明不是 Ollama 造成的，更像是
   系统级的内存压缩/带宽抖动。**结论：只比同一个窗口内的 seq 与 par**，别拿上午的 n=1
   去比下午的 n=4。

### 复现

```bash
# 1) 起隔离实例（生产 :8090 不受影响，256 GB 机器上共存无压力）
NO_PROXY='*' ~/gmlx-env/bin/gmlx serve --config gmlx-small.yaml     # 端口 8091

# 2) 矩阵
python3 tools/bench-parallel.py --url http://127.0.0.1:8091 --models gemma4-9b --n 4 --gen 200
python3 tools/bench-parallel.py --url http://127.0.0.1:8091 --models qwen3.8-27b-mlx --n 4 --gen 200
python3 tools/bench-parallel.py --url http://127.0.0.1:8091 \
        --models gemma4-9b,qwen3.8-27b-mlx --n 4 --gen 200
# 3) 跨引擎（模型名后加 @url）
python3 tools/bench-parallel.py \
        --models gemma4:latest@http://127.0.0.1:11434,qwen3.8-27b-mlx@http://127.0.0.1:8091 --n 2
```

`gmlx-small.yaml` 里两个模型都是 Ollama blob 硬链接出来的 `.gguf`（`ln`，不额外占盘）：
`~/.ollama/models/blobs/sha256-4c27e0f5…` → `~/models/extra/gemma4-9b.gguf`。

> 注意 `gemma4:latest` 这个 blob 是**基座模型**，Ollama 的模板块就是 `{{ .Prompt }}`，
> 所以它对 chat 提示词只会做续写（长前缀还会直接吐 EOS）。上表把它当**算力负载**用，
> 不评质量 —— 要测质量得换 instruct 权重。

## 为什么"不同请求并联"在这台机器上做不到

一个很自然的想法：**同一个上下文的请求串行（保住 KV 复用和顺序），不同上下文的请求并联**。
本机实测否证了这个方案 —— 三条路都堵死了，只有一条通。

### 判据：崩溃与上下文无关，只与"同模型同批"有关

先摆事实。同一个上游模型、两个**完全不同**的提示词，同时发（直连上游，绕开网关的串行锁）：

| 场景 | 解码长度 | 2 并发结果 |
|---|---|---|
| 两个不同上下文 | 输出 1 token 就 EOS | 6/6 **200** |
| 两个不同上下文 | 输出 230 token | 3/3 轮 **全部 500** |
| 两个相同上下文 | 输出 230 token | 3/3 轮 **全部 500** |

短请求那一行极具误导性：它"通过了"，不是因为不同上下文安全，而是因为请求只解码 1 个 token 就结束，
mid-flight 注入根本来不及撞上。**把解码拉长到 230 token，相同前缀和不同前缀一样 100% 崩**：

```
Cannot broadcast array of shape (1,2,2) into shape (3,2,1)
```

形状拆开看：目标 `(3, B=2, L=1)` 是这一步真正要算的 batch（2 条请求 × 1 个新位置），
源 `(1, 2, 2)` 是注入方携带的 mrope 位置块（B=2 × draft 的 2 个位置）。
**L 对不上** —— 新行带进来的是投机 draft 的位置数，目标 batch 这一步只要 1 个。

所以：这不是"共享上下文导致状态冲突"，而是 batch 组装时 position 块没按目标步长对齐。
按上下文分锁**没有意义**，因为不同上下文走的是同一条 batch 组装路径。

代码位置（`gmlx` 内置）：`spec/admission.py` 的 `_next_with_injection` 把 pending 请求塞进
正在跑的 `SpecBatch`，携带自己的 `rope_deltas`；到 `models/qwen4_exp/vlm_model.py` 的
`_resolve_positions()` 里 `mx.broadcast_to(pos[None], (3, B, L))` 时两边 L 不一致即整批失败
（一个异常毁掉批里所有请求，所以是"双双 500"而不是"一半成功"）。

### 路一：双实例同模型 —— 内存直接否掉

既然同进程同模型不能混批，那起两个进程各跑一份 125B 呢？先看**权重能不能共享**。

用 9.6 GB 的模型做预实验，结论是"看起来共享"：加载第二份后 `wired` 只从 16.6 GB 变到 15.7 GB。
**这个结论是错的** —— 9.6 × 2 远小于可用内存，两份都塞得下，物理页根本不会被驱逐，
共享与不共享在数字上看不出区别。换成 105 GB 的 125B，真实代价立刻暴露：

| 指标 | 只有 8090 | 起第二个 125B（8092）后 |
|---|---|---|
| `wired` | 6.8 GB | **125.0 GB** |
| file-backed pages | 157.4 GB | **44.3 GB**（页缓存被挤掉） |
| 8092 自己的 `active` | — | **117.4 GB**（真实分配，不是共享） |
| 8092 decode | — | **0.7 tok/s**（343 s 出 231 token） |
| 8090 decode | 90 ~ 98 tok/s | **0.4 ~ 0.9 tok/s**（被一起拖下水） |
| 恢复所需 | — | ~15 分钟（约 3 次请求把 105 GB 读回页缓存） |

推理一下量级：0.7 tok/s ≈ 每 token 1.4 s，105 GB / 1.4 s ≈ **75 GB/s** —— 这不是算力，
是 NVMe 顺序读带宽。两个实例各占 117 GB 私有内存，合计 234 GB 超过 256 GB 物理内存，
于是互相驱逐权重页，**双方都在从盘上读权重**。

结论：**这台机器只装得下一个 125B 实例**。想拆两个，得把模型压到单实例 ~110 GB 以下
（换更小的量化，或换更小的模型），不是配置问题。

> 一个容易踩的坑：`vm_stat` 的 `wired` 会在加载瞬间暴涨然后回落，别用单次采样下结论；
> 要看 `file-backed` / `anonymous` 的分配，以及**实测 decode 速率**。真共享的判据是
> "第二份加载后 decode 速率不变"，不是"内存数字没翻倍"。

### 路二：让网关按上下文分锁 —— 不成立

已在上面证否：不同上下文照样 500。网关现在的锁键是 `host|上游模型 id`，已经是这件事故下
的正确粒度 —— 再细到上下文，只是把同一个 batch 拆给两个线程，照样崩。

### 路三：跨模型并行 —— 唯一通的一条

不同模型各有自己的 `BatchGenerator`，走不到投机注入那段代码，所以能真并行。
实测见[小模型并行实测](#小模型并行实测两模型--四个并发)：gemma4-9B 4 并发 agg **1.99×**、
27B **1.65×**、异模型组合 **1.53×**，0 错误、输出逐字节一致。

代价是第二条 lane 必须换模型，而本机没有"又快又能聊天"的小模型：

| 候选 | decode | 能不能当第二条 lane |
|---|---|---|
| qwen3.8-flash-next（125B） | 60 ~ 135 tok/s | 主力；但**不能**和第二份自己并行 |
| qwen3.8:27b（Ollama） | 34.6 tok/s | 能聊天，但比主力慢 3 倍 |
| gemma4-9B | 112 tok/s | **基座模型**（模板只有 `{{ .Prompt }}`），不会聊天 |
| qwen2.5vl:3b | — | gmlx 不支持该 arch；Ollama 下默认不批处理 |

所以"两条 lane 真并行"的净收益取决于能不能接受 27B 的质量/速度。把它当**并行轨道**用
（一个上下文走 125B、另一个走 27B）与把它当**主力替代**（上一版下线它的理由）是两回事：
前者 agg 能从 50.8 涨到 77.6 tok/s，后者只会让每条请求都变慢。

### 一句话总结

> 同一个上下文串行、不同上下文并联 —— **前提不存在**：崩溃的边界是"同一个模型的批"，
> 不是"同一个上下文"。这台机器上 125B 只有一份内存预算，所以并发只能靠**换模型**，
> 不能靠多开实例，也不能靠把锁拆细。

### 复现

```bash
# 判据一：不同上下文并发（长解码）——必须看到 3/3 轮全 500
python3 tools/probe-prefix-concurrency.py --gen 256 --count 80 --conc 2 --rounds 3

# 判据一的反例：把解码压到 1 token，会"通过"，不要据此下结论
python3 tools/probe-prefix-concurrency.py --gen 32 --fill 12 --count 5 --rounds 2

# 判据二：双实例（会拖慢生产，务必在无人使用时跑，跑完 kill）
NO_PROXY='*' ~/gmlx-env/bin/gmlx serve --config lane-8092.yaml   # 同 gguf、换端口、关 cache
python3 tools/bench-lanes.py --lanes http://127.0.0.1:8090,http://127.0.0.1:8092
```

## 多模型泳道（一个模型一个上下文）

需求一句话：**让不同模型同时干活，每个模型专门负责一个上下文，新上下文排队等空闲的模型。**

上一章已经证明"同一模型内并发"这条路走不通（带 MTP 的 125B 两并发 100% 500），
而"多开实例"在这台机器上也不成立（两份 125B 权重超物理内存）。剩下唯一安全的并发层
就是**模型之间**：每个模型有自己的 `BatchGenerator`，一条在 decode、另一条在 prefill
时是真并行。这个能力由网关的 `pool` 虚拟模型提供。

### 第二条泳道：换成 gpt-oss:20b（2026-11-12）

第一版用 27B 当第二条泳道，实测只有 1.26~1.39x —— 卡在"第二条泳道慢 1.7~3.5 倍"。
换成 Ollama 上的 **gpt-oss:20b**（MoE，21B 总参 / 3.6B 激活，MXFP4，13.6 GB）后接近线性：

| 模型 | 单独 decode | 与 125B 同时跑 | 备注 |
|---|---|---|---|
| qwen3.8-flash-next（125B，MTP） | 98 tok/s | **80~83 tok/s**（-15%） | 主力，质量最好 |
| gpt-oss:20b（Ollama） | **104 tok/s** | **69~77 tok/s**（-30%） | 免费拿到一条同速泳道 |
| qwen3.8-27b-mlx | 34 tok/s | 三者同时时 26 tok/s | 已从泳道撤下 |

墙钟对照（`tools/bench-gptoss.py`：两个请求单独跑 6.5s，同时跑 4.0s = **1.5~1.65×**）。
端到端走泳道池（`tools/bench-pool.py`，3 / 5 个上下文 × 120 token）：

| 场景 | 串行 | 27B 当第二条 | **gpt-oss 当第二条** |
|---|---|---|---|
| 3 个上下文 | 10.6s | 7.6s（1.39x） | **5.7s（1.83x）** |
| 5 个上下文 | 14.8s | 11.7s（1.26x） | **9.8s（1.77x）** |

**为什么不是三条泳道**：三条同时跑，125B 98→52、gpt-oss 105→48、27B 只有 26，
三个请求墙钟 10.6s —— 反而**慢于**"两条泳道跑完前两个（5.7s）+ 第三个排队（约 3.7s）"
的 9.4s。一条慢 3 倍的泳道不仅自己慢，还在抢另外两条的显存带宽。所以 27B 从
`gmlx-serve.yaml` 与 `TG_LANES` 里都撤掉了（配置以注释保留，加回来即可）。

**两个必须知道的代价**（选型时先看这两条）：

1. **提示词 token 膨胀**：同一句中文，125B 报 18~24 prompt tokens，gpt-oss 报 75~82。
   原因有二：gpt-oss 走 harmony 模板（自带一段 system prompt），且 o200k 分词器对
   中文比 Qwen 的分词器低效。生成长度上它也更容易"思考"（同题 145 vs 45 tokens）。
   结果是**额度消耗约 3.5 倍**（网关按上游 `usage` 记账）。
2. **中文表达弱于 125B**：同一道"用三句话解释前缀缓存"，125B 会用贴切的比喻，
   gpt-oss 更平铺直叙，个别地方概念跑偏。它的强项在代码与工具调用
   （工具调用实测 `finish_reason=tool_calls`、参数 JSON 与 125B 一致，1.0s vs 2.5s）。

想压低它的思考量就用 `TG_MODEL_EXTRA`（只补客户端没给的字段）：

```bash
# 同一道题：默认 300 completion tokens / 3.35s → reasoning_effort=low 119 / 1.51s
TG_MODEL_EXTRA='{"gpt-oss:20b":{"reasoning_effort":"low"}}'
```

> 注意 `think: false` 与 `reasoning_effort: none` 都**无效**（前者被忽略，后者直接
> 把预算烧在思维链上、正文为空）。gemma4 这类模型则连 `reasoning_effort` 都不认。

### 只跑这两个模型：再挤出一个槽（cap=2，2026-11-12）

27B 撤下后，本机就是**只跑 `qwen3.8-flash-next` + `gpt-oss:20b`** 两个模型。
在这个前提下还能再挤一档，靠的是"一条泳道当两个槽用"。

**为什么合批划算**：gpt-oss 是 MoE（21B 总参 / 3.6B 激活），两条序列进同一批
几乎不涨计算量。但 Ollama 的 `OLLAMA_NUM_PARALLEL` 默认是 **1**，此时两个请求是
**排队**而不是合批 —— 实测两并发 2.36s + 4.33s（墙钟 4.33s ≈ 串行 2.38×2，等于没并行)。
设成 2 之后两条各 3.30s（墙钟 3.30s，**同一条泳道 1.44×**）。

A/B 对照（同一批提示、`temperature=0`、串行基线同为 9.3s，只改 `TG_LANES` 里的 cap）：

| gptoss 的 cap | 3 个上下文 | speedup |
|---|---|---|
| 1（一单一份） | 7.2s / 6.9s | 1.29× / 1.34× |
| **2（一单两份）** | **5.2s / 5.5s** | **1.78× / 1.70×** |

5 个上下文（flash 1 槽 + gpt-oss 2 槽 = 3 槽，第二轮接着上）：10.2s vs 串行 14.9s = **1.44~1.46×**。
所以这台机器现在的能力面是：**同时 3 个上下文，3 上下文约 1.7~1.8×，5 上下文约 1.45×**。

**部署方式**：单独起一个 Ollama 实例（`:11436`），不动 App 托管的 `:11434`——
后者 `launchctl list` 里没有对应作业、没有可靠写环境变量的位置，重启还会掐掉用户会话。

```bash
python3 tools/start-ollama-lane.py            # 起（已起则只报告）/ --restart / --status
# 网关侧：cap 写在 TG_LANES 的第三段
TG_LANES='flash=qwen3.8-flash-next|100|1@http://127.0.0.1:8090,gptoss=gpt-oss:20b|95|2@http://127.0.0.1:11436'
```

`maintain-gateway.sh` 加了「2b. 泳道实例」段：`/api/version` 不通就调上面这个脚本拉起来。

**一个必须知道的账**：网关对 Ollama 上游有"输出预算下限"，会把 `max_tokens: 120`
抬到 2048（初衷是防 gemma4 这类模型把预算全烧在思维链上、正文返回空）。于是 gpt-oss
即便配了 `reasoning_effort=low` 也会生成 ~263 token 才收尾 —— 一句"数到 120"的请求
实际按 260+ token 记账，耗时也翻倍。**这不是并发变慢**：直连同一实例、同一 payload，
两并发只要 2.69s；同一 payload 走网关单条反而要 3.2s（因为它在生成 263 而不是 120）。

### 并发档位：cap>1 之后，"并行"要按三种收益分开算（2026-11-12）

cap=2 一落地就冒出个新问题：既然一条泳道能接两单，调度器怎么判断"再塞一单进去"是赚还是亏？
把并发收益拆开实测，来源有三条，量级完全不同：

| 来源 | 机制 | 实测 | 结论 |
|---|---|---|---|
| **A 跨后端** | 不同 host 各有自己的批处理循环 | gpt-oss 单跑 104 tok/s；与 125B 同跑 83 / 71（合计 154） | **免费**，优先吃满 |
| **B 同后端合批** | `OLLAMA_NUM_PARALLEL` ≥ 2，两条进同一批 | 吞吐 1.44×，但**单请求变成 1.44× 时长** | **净赚，但打折扣** |
| **C 超过上游并行度** | `NUM_PARALLEL=1` 却配 `cap=2` | 两并发 1.96s / 3.59s，第二单纯排队 | **净亏**（最危险的配置错误） |

老的分派公式拿"单请求的 spb"给所有泳道定价，等于默认 B、C 都免费 —— 结果是两个请求
都往最快那条上堆，另一台后端空转。机制改成四件事：

1. **分档速度画像**：每条泳道按"加入时的并发档位"（1 / 2 / 3…）分别学 EWMA，不再只有一个数；
2. **按"我要加入的那一档"预测**：`pred = 最早空出 + spb[busy+1] × 生成长度`。
   往跑着 1 单的 cap=2 泳道塞第二单，会被如实定价成 1.44×，于是"去另一条独占泳道"就自然赢了；
3. **同分时优先空闲 host**：`pred` 相同时比该 host 上在飞的请求数 —— A 类免费收益先吃满；
4. **自动降档**：某档实测膨胀 ≥1.75×（B/C 的分界线是 1.44 与 2.0，阈值卡在中间）且连续
   3 个样本，就把**有效容量** `eff_cap` 压回去；冷却 120s 后自动试探恢复一次，仍挤就再降、
   冷却翻倍。所以"后来给上游开了 `NUM_PARALLEL`"不需要重启网关。

两类真实结果（都在本机跑出来的）：

```text
# B 类：生产池 gptoss（:11436，NUM_PARALLEL=2）—— 合批甚至比单跑更快，不该降档
spb_by_conc={'1': 0.021, '2': 0.0193}   conc_ratio={'2': 0.86}   eff_cap=2

# C 类：故意给 NUM_PARALLEL=1 的 :11434 配 cap=2（qwen2.5vl:3b）
两路 1.96s / 3.59s（第二单在排队，网关却以为在并行）
🔽 泳道 small 并发 2 档实测慢 1.77x（上游并行度可能只有 1），有效容量 2→1，120s 后试探恢复
之后新请求「等 2.69s」——排队等，而不是假并行
```

`/api/admin/lanes` 因此多出 `eff_cap`（当前真能接几路）、`cap_reason`（直接写证据，如
`conc2 x1.77`）、`cap_down_for_s`、`spb_by_conc`、`conc_ratio`，顶层多一个 `autocap`
配置块（on / ratio / samples / cooldown_s）。开关与阈值见下面「配置项」表的最后五行。

**已知限制（实测踩到，不是猜的）**：`elapsed` 含 prefill，短样本会高估 spb —— 一个 43 token
的冷请求把 125B 的画像从 0.029 拉到 0.064 s/tok（真值约 0.034），要 5 个正常样本才纠回来。
所以样本门槛是 32 token，且**画像只影响"去哪条泳道"，不影响正确性**；急着把某类请求钉在
某个模型上就用 `X-TG-Lane`，别指望画像立刻准。

### 三条不变量

| 不变量 | 实现 | 为什么 |
|---|---|---|
| **粘性**：同一上下文永远用同一个模型 | `X-TG-Context` 头 → 请求体 `conversation_id`/`user` → 前两条消息的指纹，映射到泳道，TTL 30 min / 512 条 LRU | 换模型 = APC 前缀缓存全落空（20k 上下文冷 25s vs 热 0.2s），而且回答风格会跳变 |
| **独占**：一个模型同时只服务一个上下文 | 每条泳道 `cap`（默认 1）+ `job_ends` 记账 | 带投机的模型靠这条避开 mid-flight 注入缺陷；不带投机的也保持"专门负责"的语义 |
| **排队**：全忙时等，不拒绝 | 条件变量 + 队列上限（默认 64）+ 超时（默认 600s） | 客户端要的是"等一会出结果"，不是"立刻 429" |

### 分派不是按优先级，而是按"在谁那儿先做完"

第一版按 `rank` 分派（新上下文永远先给 125B，忙了就给 27B）。**实测这是错的**：

| 场景 | 串行（全走 125B） | 按 rank 并行 | 结论 |
|---|---|---|---|
| 3 个上下文 × 120 token | 10.6s | 8.1s → **0.96x** | 27B 单请求要 8s，它成了拖后腿的那条 |
| 5 个上下文 × 120 token | 11.9s | 14.7s → **0.81x** | 比串行还慢 |

原因很简单：把一单交给慢 4 倍的模型，这一单自己就晚了 6s，而它只给快模型省下 2.1s 的排队。
正确的判据是**预计完成时间**：

```
pred(lane) = 该泳道最早空出时间 + 每 token 秒数(spb) × 本次生成长度
```

`spb` 不是常量，而是**每条泳道、每个并发档位**的实测 EWMA（`elapsed / completion_tokens`，
只收 ≥32 token 的样本，0.7/0.3 衰减；分档与自动降档见上一节）。实测：125B 热缓存约
0.018~0.034 s/tok，gpt-oss:20b 约 0.0095~0.021 s/tok，27B 约 0.065 s/tok。于是：

- 125B 只忙 2s 时，新上下文**等它**（`pred=4.2s`）而不是去 27B（`pred=8s`）；
- 125B 前面排了 6 单时，新上下文**改派** 27B（`pred` 反超）；
- 老请求已经被粘住时，为了速度换模型的收益抵不上一次冷 prefill，所以**不换**
  （想换就设 `TG_LANE_STICKY_WAIT`）。

修正后的实测（同一台机器、同一批请求；第二列为"27B 当第二条泳道"的历史值，作为对照）：

| 场景 | 串行 | 27B 当第二条 | gpt-oss 当第二条 |
|---|---|---|---|
| 3 个上下文 × 120 token | 10.6s | 7.6s / 1.39x | 5.7s / **1.83x** |
| 5 个上下文 × 120 token | 14.8s | 11.7s / 1.26x | 9.8s / **1.77x** |

> 上限是泳道数（2.0x），而能不能逼近它只取决于一件事：**两条泳道速度是否接近**。
> 27B 每 token 0.065s vs 125B 0.018s，只跑出 1.26~1.39x；换成同速的 gpt-oss 就
> 到 1.77~1.83x（剩下的差距来自两条泳道抢同一块 GPU：125B 掉 15%、gpt-oss 掉 33%）。
> 这就是"第二/第三条泳道该选谁"的唯一判据 —— 本机 gemma4-9B 是基座模型、qwen2.5vl:3b
> 只有 33 tok/s，都不合格。

### API key 优先级：谁可以插队（2026-11-14）

泳道只有 3 个位置（flash cap=1 + gptoss cap=2），第 4 个上下文开始排队。排队本身是对的，
但**顺序**之前只有先来后到：一个后台批处理任务先到，就能让交互请求排在它后面——哪怕它
要跑十分钟。这一节给 key 加一个整数优先级，让"重要的请求先上"变成配置而不是运气。

配置（只认配置，**不接受请求头自报**——能自报就等于人人 VIP）：

```jsonc
// config.json
"keys": {
  "sk-interactive-xxx": { "name": "交互", "priority": 10,  ... },
  "sk-batch-xxx":       { "name": "批处理", "priority": -5, ... }
}
```

```bash
# 或者走管理接口（需要 admin token；不传 key 就是新建）
curl -s -X POST http://127.0.0.1:3000/api/admin/keys \
  -H "X-Admin-Token: $ADMIN" -H 'Content-Type: application/json' \
  -d '{"key":"sk-xxx","name":"交互","priority":10,"qps":20}'
```

三个取值，对应三种真实场景：

| `priority` | 语义 | 实现 |
|---|---|---|
| `> 0` | 可以插队 | 泳道队列排到队首；全局并发槽满时有界等待（`TG_KEY_PRIO_WAIT`，默认 6s）而不是 429；Rapid-MLX 串行锁也能越过排队的普通请求 |
| `0` | 默认，**行为与没这个功能时一致** | 泳道先来后到；槽满立刻 429（快速失败让客户端退避）；串行锁先来后到 |
| `< 0` | 主动让路 | 排队排到后面，用于"后台任务不要挡住交互流量" |

**插队发生在"抢资源"这一步，不是"抢正在跑的请求"。** 已经在生成的那一单不可能被中断
（除非取消上游连接，那会把已经算了几万 token 的 prefill 一起丢掉），所以插队的含义是：
资源一空出来，先给队首。落点是三处排队：

1. **泳道队列**（长窗口，通常几十秒）：`LanePool.acquire(priority=...)` 把 key 的优先级
   写进排队登记簿；判定只在一处 `_prio_turn` —— 排头优先级更高、且它到场没超过
   `TG_LANE_PRIO_HOLD`（默认 10s）时，其他人让一轮。
2. **全局并发槽**（短窗口）：`_acquire_conc_slot` 让 VIP 在槽满时等一个空位；普通请求
   仍是立刻 429，唯一例外是"槽有空位但有 VIP 在等"时让 0.25s，否则刚空出来的位置
   会被恰好路过的普通请求抢走，插队就成了摆设。
3. **Rapid-MLX 串行锁**（`_proxy_serialized`，`_PrioSerialGate`）：带投机解码的上游模型
   一次只能跑一单，其余在这里排队。**这一条是最容易被漏掉的** —— `auto` 解析出真实模型后
   不走泳道池，并发槽（默认 10）通常也不满，于是 VIP 与普通请求**只在这一把锁上相遇**。
   它在 2026-11-14 之前是裸 `threading.Semaphore`（唤醒顺序不可控、不认优先级），
   所以给 key 配了 `priority: 100` 却在 dsh 主路径上完全空转 —— 线上表现就是
   `⏳ ... 串行排队 74.1s 后放行` 那条日志，等的全是同一把不认人的锁。
   换成的闸门复用同一个 `_prio_turn`（`strict_tie=True`：锁只有一把、排头必然用得上，
   所以同级也严格按到场顺序，这一点与泳道队列不同 —— 泳道里排头可能用不上那条 lane）。

**防饿死**：让路有窗口（`TG_LANE_PRIO_HOLD`，默认 10s）。没有它，持续的高优先级流量
会让低优先级的长尾请求永远排不上；窗口过后恢复先来后到——慢一点可以，饿死不行。

**为什么不在请求头上**：`X-TG-Priority` 只是**响应**头（回显这条 key 的优先级，方便
客户端确认自己没配错）。如果允许请求头抬优先级，任何人加一行 header 就绕过整套调度，
那这个字段等于没有。

实测（隔离实例 + 假上游，单泳道 cap=1、每个请求固定 0.9s）：

```
A(low, prio=0)  0.91s
C(VIP, prio=10) 1.52s   ← 比 B 晚到 0.15s，但插到 B 前面
B(low, prio=0)  2.57s
metrics: {"prio_inserts": 1, "prio_holds": 1}
```

实测（2026-11-14 晚，走**非泳道路径**的串行锁，每请求 1.5s）：

```
A Open(0)   占锁 0.00s 起  1.51s 完成
B Open(0)   排队 0.50s 起  4.54s 完成
C Alex(100) 排队 1.01s 起  3.02s 完成   ← 后到 0.5s，先完成
日志：⏩ 优先级 100 插队拿到串行锁 http://127.0.0.1:18082|gpt-oss:20b（等 0.50s，跳过 1 个等待者）
```

观测：

- 响应头 `X-TG-Priority`；
- `/api/admin/lanes` 顶层 `priority.hold_s` 与 `priority.waiters`（谁在等、多高、等了多久），
  以及 `serial_gates`（串行锁视角：哪个 `host|model` 被占、几个在等、最高优先级多少、
  等最久的等了多久 —— `auto` 路径的等待只在这里可见）；每条泳道的
  `metrics.prio_inserts` / `prio_holds`；
- 日志：`⏩ 优先级 10 插队拿到泳道 flash（等 0.61s，队列 2）`、
  `⏩ 优先级 100 插队拿到串行锁 <key>（等 0.50s，跳过 N 个等待者）`、
  `⏳ 优先级 10 等并发槽 1.20s 后拿到（9/10）`。

### 怎么用

```bash
# 1) 网关按 TG_LANES 建池（plist 里一行，见下）
#    紧凑写法：名字=模型[|优先级[|容量]][@上游]
#    上游可以不是 gmlx：这一行里第二条就走的是 Ollama（模型名带冒号也能解析）
TG_LANES='flash=qwen3.8-flash-next|100|1@http://127.0.0.1:8090,gptoss=gpt-oss:20b|95|1@http://127.0.0.1:11434'

# 2) 客户端把 model 填成 pool（虚拟模型，会出现在 /v1/models 里）
curl -s http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-TG-Context: my-session-42" \
  -d '{"model":"pool","messages":[{"role":"user","content":"你好"}]}'

# 3) 看池子现状（谁在跑、谁在等、各泳道速度画像）
curl -s http://127.0.0.1:3000/api/admin/lanes | python3 -m json.tool

# 4) 端到端基准：串行 vs 并行，验证不 500、不粘错、真排队
python3 tools/bench-pool.py --key "$KEY" --n 3 --gen 120 --fill 20 --rounds 2
```

响应头会带上这次落在哪、等了多久：`X-Gateway-Lane` / `X-Gateway-Model` /
`X-Gateway-Lane-Wait` / `X-Gateway-Context`。客户端读这几个头就能自己核对粘性，
不用翻服务端日志。

`X-TG-Lane: <名字>` 可以强制指定泳道（例如把重活钉在 125B 上），未知名返回 400 并列出
现有泳道。JSON 写法也支持（适合复杂配置）：

```bash
TG_LANES='[{"name":"flash","model":"qwen3.8-flash-next","rank":100,"cap":1}]'
```

### 配置项

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `TG_LANES` | 空 | 泳道定义；空 = 不启用（`pool` 返回 503 并提示写法） |
| `TG_POOL_MODEL` | `pool` | 虚拟模型名 |
| `TG_LANE_WAIT` | 600 | 排队等模型的上限（秒），超时回 429 `lane_wait_timeout` |
| `TG_LANE_QUEUE_MAX` | 64 | 等待队列上限，满了回 429 `lane_queue_full` |
| `TG_LANE_STICKY` | 1 | 粘性开关（0 = 每次按预测重挑） |
| `TG_LANE_STICKY_TTL` | 1800 | 粘性记忆时长（秒） |
| `TG_LANE_STICKY_WAIT` | 0 | 0 = 严格粘性；>0 = 等自己的模型超过这个秒数就改派（放弃缓存换时延） |
| `TG_LANE_PREFER_WAIT` | 400 | 毫秒；最高优先级泳道马上要空出时，愿意为它多等的预算 |
| `TG_LANE_SEED_TPS` | 30 | 冷启动的速度假设（还没测过任何一单时用它，所有泳道等价 → 退化为按 rank） |
| `TG_LANE_FAIL_LIMIT` | 3 | 连续失败多少次隔离该泳道（默认隔离 60s 并把它的上下文改派） |
| `TG_LANE_KEEPALIVE` | 240 | Ollama 类泳道的保活间隔（秒，0 关闭）；只管"用过且空闲"的泳道 |
| `TG_LANE_KEEPALIVE_TTL` | `15m` | 保活请求里的 `keep_alive` 值 |
| `TG_LANE_AUTOCAP` | 1 | 自动降档开关（0 = 只学分档画像，不动有效容量） |
| `TG_LANE_AUTOCAP_RATIO` | 175 | 判定"上游其实在排队"的膨胀百分比（1.75×；合批 1.44、排队 2.0） |
| `TG_LANE_AUTOCAP_SAMPLES` | 3 | 连续几个样本才降档 |
| `TG_LANE_AUTOCAP_COOLDOWN` | 120 | 降档冷却（秒）；每多降一次翻倍，到期自动试探恢复 |
| `TG_LANE_SAMPLE_MIN` | 32 | 参与学习的样本最短生成 token 数（短样本被 prefill 主导） |
| `TG_KEY_PRIORITY_MAX` | 100 | key 优先级的绝对值上限（超出会被夹紧；非法值退回 0） |
| `TG_KEY_PRIO_WAIT` | 6 | 高优先级请求在全局并发槽满时最多等多久（秒）；普通请求仍立刻 429 |
| `TG_LANE_PRIO_HOLD` | 10 | 低优先级为高优先级让路的窗口（秒）；过后恢复先来后到，防饿死。三处排队共用：泳道队列 / 全局并发槽 / Rapid-MLX 串行锁 |
| `TG_MODEL_EXTRA` | 空 | 按模型补**缺省**请求体字段（JSON），只补客户端没给的 |

### 为什么需要保活（Ollama 类上游）

Ollama 默认 5 分钟没有请求就把模型卸掉，而它的 OpenAI 兼容端点**不认请求体里的
`keep_alive`**（实测：带 `keep_alive:-1` 请求后 `expires_at` 仍只延到 5 分钟后）。
只有 `/api/generate` 与 `/api/chat` 认。所以网关自己起一个巡检线程，对"用过且当前空闲"
的 Ollama 泳道发空 prompt 的 `/api/generate` 续命：

```bash
# 实测：0.28s 返回、done_reason=load、不生成任何 token
curl -s -X POST http://127.0.0.1:11434/api/generate \
  -d '{"model":"gpt-oss:20b","keep_alive":"15m"}'
```

冷加载 13.6 GB 约 1.8s，不算灾难，但对"每分钟来一单"的节奏就是每次白付 1.8s。
只对**用过的**泳道保活，是为了不让一条可能永远不来的请求先把 13.6 GB 占住。

### 踩过的坑

1. **launchd 里的环境变量快照会过期**（这一条最坑）。改完 plist 再 `launchctl kickstart`
   或让自愈脚本重启，跑起来的进程**还是旧环境**——`/api/admin/lanes` 一直是
   `enabled: false`，而 plist 里明明有 `TG_LANES`。必须
   `launchctl bootout gui/$(id -u)/com.token-gateway.server` 之后再用
   `tools/start-gateway.py` 拉起（本机 `bootstrap` 仍然 EIO），否则 launchd 还会抢端口，
   你启动的进程连 `Address already in use` 都只是它自己日志里的一行。
2. **`est_tokens` 必须用生成长度**，不能把 prompt tokens 加进去：`spb` 是"每个生成
   token 的秒数"，混进 1.6k prompt 会把一单的预计时长放大到 50s，队列预测直接失真，
   表现就是"该等快模型却跑去了慢模型"（0.96x 那次的另一半原因）。
3. **忙着的泳道不能返回"0 秒后就空"**：预测过期时 `end - now` 是负数，若按 0 处理，
   调度会一直挑这条其实拿不到的泳道，最终排队超时。现在忙泳道有 0.05s 下限，
   并且"预计完成时间已过"= 估算不可信 → 不再为它等。
4. **`wait_s` 别用 `int()` 截断**：`wait_s=0.2` 会被截成 0，直接变成"零等待超时"。
5. **Ollama 模型会被"忘记"**：它的过期时间和 `gmlx` 的 `pin` 不是一回事，空闲 5 分钟就
   卸载；而 `/v1/chat/completions` 里的 `keep_alive` 字段被静默忽略（不报错，只是不生效）。
   必须走 `/api/generate`（见上一节）。判断有没有生效看 `/api/ps` 的 `expires_at`，
   **不要**看请求是否 200。
6. **三思再加第三条泳道**：泳道数不是越多越好。实测第三条慢泳道会把另外两条一起拖慢
   （125B 98→52、gpt-oss 105→48），总墙钟反而比"两条 + 排队"更长。加之前先跑
   `tools/bench-pool.py --n 3` 和 `--n 5` 对比。

### 三档路由：llama-server 直挂两条泳道（2026-11-22）

`auto` 现在真正有三个可落点：**4B（轻量）/ 30B-A3B（常规）/ 125B（深度）**。前两个不再走 Ollama，
而是由 `llama-server` 直接挂 GGUF —— 这不是"省事"的选择，是实测唯一能保住吞吐的路径。

| 泳道 | 模型 | 别名 | 端口 | 体积 |
|---|---|---|---|---|
| `mid` | Qwen3-30B-A3B Q4_K_M | `qwen3-30b-a3b` | 11437 | 18.56 GB |
| `light` | Qwen3-4B Q4_K_M | `qwen3-4b` | 11438 | 2.50 GB |
| `qwen4` | Qwen4-35B-A3B UD-Q4_K_XL（视觉） | `qwen4-35b-a3b` | 11439 | 36.24 GB |

> `qwen4` 泳道必须用**新版 llama.cpp**：Homebrew 的 b10360（2026-08）不认 Qwen4 的
> Gated DeltaNet + QSA 架构，加载直接报 unknown architecture。现用的是 Ollama 0.40.21
> 官方包里的 `llama-server`（commit 59b716523），解到 `~/.local/ollama-qwen4/bin/`，
> 由 `tools/start-local-lanes.py` 按泳道指定二进制。

启动参数：`-c 32768 -np 1 -fa on -b 512 -ub 512 --jinja`。**刻意不加 `--no-warmup`**：
首请求会吃 6.10s 的 Metal kernel 编译，改为启动期预热后降到 0.41s。

为什么不用 Ollama 托管：它的兼容层不接受 `-fa on -b 512`，且 Qwen3 在其下默认开 MTP draft 与
thinking —— 27B 从 30.0 tok/s 掉到 12.5 tok/s。原生 `llama-server` 保留全部参数，A3B 实测
107–109 tok/s（Q4_K_M、24 token 短答）。

#### 五泳道可复现实测（2026-12-06 18:00，分块设计 / 三档上下文）

`model-spec/bench_truth.py`：每条泳道连续跑一个块（块间静置 8 s，块内首轮作预热丢弃），
1k/5k/15k 三档各 3 个有效样本；每次请求带随机前缀破坏 prompt cache。
decode/prefill 以引擎自报为准（llama.cpp `timings` / Ollama `eval_duration`），
同时用逐 token 流式墙钟交叉验证 —— 五条泳道偏差全部 **≤1.9%**，说明计时本身无系统性误差。

| 泳道 | decode 1k / 5k / 15k (tok/s) | prefill 1k / 5k / 15k | TTFT 短/5k/15k | 峰值驻留 | 权重文件 |
|---|---|---|---|---|---|
| `light` (4B) | **138.9 / 119.3 / 90.9** | 1836 / 1593 / 977 | 82 ms / 3.34 s / 16.0 s | 15.27 GiB | 2.33 |
| `gptoss` (20B MoE) | **119.1 / 113.3 / 104.1** | 2328 / 2180 / 1779 | 133 ms / 3.06 s / 11.1 s | 23.16 GiB | 12.85 |
| `mid` (30B MoE) | 97.8 / 87.2 / 69.8 | 1662 / 1518 / 966 | 113 ms / 3.46 s / 16.2 s | 12.95 GiB | 17.28 |
| `qwen4` (35B MoE) | 71.7 / 72.8 / 70.0 | 1471 / 1459 / 1239 | 163 ms / 3.14 s / 11.0 s | 35.63 GiB | 33.75 |
| `flash` (122B dense) | 50.4 / 49.8 / 42.4 | 858 / 922 / 921 | 325 ms / 5.03 s / 14.9 s | 17.0（实测） | 104.53 |

五条读法（每一条都踩过坑）：

1. **不要用"交错轮转"测 tok/s**。原设计是五条泳道逐轮轮转，结果 15k 档出现单调下降
   （gptoss 84 → 55.6 → 50.9）。专设探针（`probe_drift.py`）证明不是热节流：
   单泳道连续 8 次 5k 是**越跑越快**（88.8 → 104），静置 4 min 后达到 113.5。
   改成"按泳道分块 + 块间静置"后，同一档位的 CV 全部落到 3% 以内。
   交错测得 15k gptoss 只有 53，分块测得 104 —— **跨泳道切换会额外吃掉最多 2 倍**，
   这是真实存在的代价（权重/KV 在 unified memory 里互相挤），但它属于"调度开销"，
   不该混进模型能力值。`bench_truth.py --blocked` 是能力值，交错值留作切换代价参考。
2. **长上下文排名会翻转**。5k 档 light(119) > gptoss(113) > mid(87) > qwen4(73) > flash(50)；
   15k 档 gptoss(104) 反超 light(91)。只按 5k 排序会把长上下文最快的模型排到第二。
3. **TTFT 必须用"全新 prompt"测**。旧 `latency.json` 里 mid 的 22.1 ms 是 prompt cache
   命中后的值：同一短 prompt 连发三次是 271 → 22.5 → 20.8 ms，换成三个不同 prompt 则是
   107/107/109 ms。线上请求互不相同，正确值是 **113 ms**。该表已按冷 prompt 重写。
4. **gptoss 的 53.3 至此可以定案**：它是"交错/孤立单次 + 仅 2 个样本"的产物，
   同一目录下还同时存在 `speed.log` 的 38.9、`speed.json` 的 65.65（墙钟含 prefill）
   和 spec 的 53.3 三个互不一致的数。现行可复现值 **113（5k）/104（15k）**。
5. **内存峰值必须实测，且口径分开**：`max(RSS, phys_footprint)` 三档取最大。
   - MoE 用实测：`mid` 权重 17.28 GiB 但峰值只驻留 12.95（未路由的专家不 touch）；
     `gptoss` 峰值 23.16 高于 `/api/ps` 的 12.35（后者只算 VRAM，不含 mmap 权重页）；
   - dense 取权重：`flash` 的 104.53 GiB 是容量需求，进程只报 17 GiB 是因为权重按需 page-in；
   - `flash` 跑 15k 时整机可用内存会掉到 36.8 GiB。今天 17:31 就是在这个状态下
     触发 supervisor 内存保护（94.7%），backend 被 `stop_backend` 杀掉 —— 不是模型崩溃。
     `bench_truth.py` 现在每次请求前做可用内存预检，低于阈值直接跳过并记录，不再让进程被杀。

**只加泳道不会生效**：`TG_LANES` 里的上游原先根本没进 `auto`，四处同源缺陷，漏一处就前功尽弃：

1. 候选池只枚举 Ollama 与 MLX 主机 → 新增 `LanePool.model_hosts()`；
2. `_ollama_model_exists` 白名单同源缺失 → auto 刚选中就被自己的 404 拦掉；
3. `_resolve_upstream` 无泳道映射 → 显式点名被发往 `:11434`，上游回 "model not found"，看起来像没部署；
4. `/v1/models`、`/api/tags` 不列举泳道模型 → 客户端只能猜名字。

**分档参数**（`global.auto_*`，本机取值）：

```json
"auto_quality": ["qwen3.8-flash-next", "qwen3-30b-a3b", "qwen3-4b", "gpt-oss:20b"],
"auto_tier_ideals": [4, 30, 122],
"auto_weights": {"tier": 0.35, "quality": 0.20, "speed": 0.30,
                 "latency": 0.0, "pref": 0.15, "quant": 0.10, "memory": 0.10}
```

三处调整各有原因：`auto_quality` 非空时候选池被**硬收窄到表内**（原先只有 flash，日志恒为
"1 个候选"，分档再好也只能选 125B）；轻量档理想值 8 → 4，否则 4B 永远差一个对数距离；
`quality` 在旧实现里是「候选池内参数量的对数位置」，**无条件奖励最大模型**、与轻量档语义直接冲突，
故一度压到 0.05。改为 `model-spec.json` 的分任务实测正确率后，质量分不再与参数量共线
（本机 4B 的竞赛分 0.72、20B 的代码分 1.00），才回升到 0.20。

**实测（本机）**：轻量命中 `qwen3-4b` 综合 0.677–0.752；459 字符以上进常规命中 `qwen3-30b-a3b` 0.721；
带工具的深档命中 `qwen3.8-flash-next` 0.893。27B 已进 `auto_exclude`，显式调用仍 200（回退路径保留）。

运维命令：

```bash
python3 ~/.ollama-token-gateway/tools/start-local-lanes.py --status   # 两条泳道健康
python3 ~/.ollama-token-gateway/tools/start-gateway.py               # 重启网关
```

三个坑：

- **`max_tokens` 会被抬到下限**：`_min_max_tokens_for()` 对推理模型给 1024/2048 的预算，
  传 `max_tokens: 8` 实际仍生成上百 token（Qwen3 默认 thinking）。量吞吐时用上游返回的
  `timings.predicted_per_second`，别看墙钟。
- **分档按字符算，中文 1 字 = 1 char**：`auto_tier_light_chars=400` 对应约 400 个汉字，
  凭"看起来很长"估会低估档位。
- **`speed` 因子冷启动按 0.40 中性计权**：新泳道约需一周实测样本才校准到真实值；
  这段时间里分档（0.50）与偏好（0.15）才是主导项。


## 配置字段速查

`config.json` 顶层三块：`keys` / `global` / `admin`（以 `_comment` 开头的键为自由备注，服务端忽略）。完整样例见 [`config.example.json`](config.example.json)。

### `keys` —— 键为 API key 明文，值为该 key 的配置
| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `name` | string | `""` | 备注名（仅展示） |
| `daily_tokens` | int | `0` | 每日 token 上限；`0` = 不限 |
| `monthly_tokens` | int | `0` | 每月 token 上限；`0` = 不限 |
| `qps` | int | `5` | 该 key 每秒请求数上限 |
| `rate_limited` | bool | `true` | 是否启用速率限制（新建接口默认 `true`；手写配置不填时也按 `true` 处理） |
| `priority` | int | `0` | 调度优先级：`>0` 可插队、`0` 普通、`<0` 让路；见「API key 优先级」 |
| `active` | bool | `true` | 是否启用该 key（`false` 时请求返回 403） |
| `created` | string | 今天 | 创建日期（仅展示） |

> 注：通过 `POST /api/admin/keys` 新建时，服务端默认 `daily_tokens=1000000`、`monthly_tokens=30000000`、`rate_limited=true`；与直接在 `config.json` 手写（默认 `0` / `false`）不同，注意区分。

### `global` —— 全局运行参数
| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `max_concurrency` | int | `10`（`TG_CONCURRENCY`） | 全局最大并发请求数 |
| `allow_models` | string[] | `["*"]` | 允许的模型；`*` = 全部 |
| `deny_models` | string[] | `[]` | 拒绝的模型（全局生效，显式调用也 403） |
| `auto_exclude` | string[] | `[]` | 仅从 `auto` 候选池排除；不影响显式调用（需重启或 admin 操作后重载生效） |
| `auto_quality` | string[] | `[]` | `auto` 的显式优先顺序（从高到低）；表内模型优先于表外，表内再按综合分排序；允许写别名 |
| `auto_tier` | bool | `true` | `balanced` 的请求分档开关；`false` 时不做分档，退化为纯加权质量排序 |
| `auto_tier_ideals` | number[] | `[8, 30, 122]` | 轻量/常规/深度三档的理想参数量（B） |
| `auto_tier_light_chars` | int | `400` | 轻量档输入字符上限 |
| `auto_tier_deep_chars` | int | `3000` | 深度档输入字符阈值 |
| `auto_weights` | object \| string | `{tier:0.30, quality:0.30, speed:0.30, latency:0.0, pref:0.15, quant:0.10, memory:0.0}` | 综合打分权重，可写对象或 `"tier=0.35,quality=0.2"` 字符串；分档/质量/速度默认等权，`latency` 与 `memory` 默认 0（常驻但不加权） |
| `auto_weights_urgent` | object \| string | `{tier:0.15, quality:0.15, speed:0.10, latency:0.45, pref:0.10, quant:0.05}` | 请求被标记为急需（`X-Gateway-Urgent: 1` 等）时替代上表，`latency` 主导 |
| `auto_use_spec` | bool | `true` | 是否用 `model-spec.json` 的实测结果替代启发式；设 false 整体回退到参数量代理 |
| `listen_host` | string | `0.0.0.0` | 监听地址 |
| `listen_port` | int | `3000` | 监听端口（优先于 `TG_PORT`） |

### `admin`
| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `token` | string | `""` | `/api/admin/*` 鉴权 token；空 = 跳过（走网络层鉴权） |

### 关于 upstream（上游地址）
`config.json` **不含** upstream 字段——上游地址通过环境变量配置：
- `TG_OLLAMA_HOST`（默认 `http://127.0.0.1:11434`）
- `TG_RAPID_MLX_HOSTS`（默认 `http://127.0.0.1:8002,http://127.0.0.1:8088`，逗号分隔多节点）
- `TG_RAPID_MLX_VLM_HOSTS`（多模态 VLM 专用）
- `TG_MODEL_ALIASES`（模型别名，如 `qwen3.5-122b=mlx-community/Qwen3.5-122B-A10B-4bit`）

### 最小可用示例
```json
{
  "keys": {
    "sk-ollama-please-change-me": { "name": "my-laptop" }
  },
  "global": { "listen_host": "127.0.0.1", "listen_port": 3000, "allow_models": ["*"] },
  "admin": { "token": "" }
}
```
> 未写出的字段使用默认值（如 `active: true`、`daily_tokens: 0`、`qps: 5`）。生产环境请把 key 换成长随机串，并按 [安全加固](#安全加固) 设置 `admin.token`。

### 环境变量 vs config.json：冲突时的行为
- **优先级**：`config.json` 的 `global.listen_host` / `global.listen_port` **高于** `TG_HOST` / `TG_PORT`。
- `load_config` 只对 `global` / `admin` 用 `setdefault` 填充**缺失**字段；`keys` **不**从默认值合并。
- 示例：

| `config.json` | 环境变量 | 实际生效 |
|---|---|---|
| `listen_port: 3000` | `TG_PORT=8000` | **3000**（config 胜出） |
| 无 `listen_port` | `TG_PORT=8000` | **8000**（用 env 默认） |
| `admin.token: "s3cret"` | — | 管理接口要求 `X-Admin-Token: s3cret` |
| 无 `admin.token` 字段 | — | 默认空 → 管理接口**开放**（依赖网络鉴权） |

## 安全加固

本仓库面向**可信内网**。公开部署前请逐条确认：

### 1. 管理接口鉴权（admin.token）
- `admin.token` 为空时，`/api/admin/*` **无鉴权**——仅当你已用 Tailscale / VPN / 内网隔离做网络层鉴权时才安全。
- 若网关会暴露到不可信网络，**必须**设置强 `admin.token`（建议 32+ 位随机串）：
  ```bash
  # 生成一个强 token 填入 config.json 的 admin.token
  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
  ```

### 2. 启用 HTTPS（证书放置与自签名）
HTTPS 的判定：**未设 `TG_DISABLE_HTTPS` 且 `certs/server.crt` 与 `certs/server.key` 均存在**时自动启用；否则退回明文 HTTP。

```bash
# 证书目录（默认 ~/.ollama-token-gateway/certs/）
mkdir -p ~/.ollama-token-gateway/certs

# 生成自签名证书（内网用；CN 换成你的主机名/IP）
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout ~/.ollama-token-gateway/certs/server.key \
  -out    ~/.ollama-token-gateway/certs/server.crt \
  -subj "/CN=openmac-studio.taila46635.ts.net"

# 启动时不设 TG_DISABLE_HTTPS 即走 HTTPS（主端口 3000）
python3 token-gateway.py
```
- 启用 HTTPS 时，另起 `TG_HTTP_PORT`（默认 **3001**）做 HTTP→HTTPS 重定向。
- 自签证书需客户端信任（或 `curl -k`）后才能校验通过。

### 3. `TG_DISABLE_HTTPS=1` 的风险
- 关闭 HTTPS 后所有请求（含 `Authorization` 头、API key、对话内容）**明文传输**。
- 仅在**受信任的局域网 / Tailscale / 本机回环**下可接受；跨不可信网络**禁止**使用。

### 4. 内网 vs 外网部署差异
| 场景 | HTTPS | admin.token | 监听地址 | 备注 |
|---|---|---|---|---|
| 本机 / 局域网 | 可用明文（`TG_DISABLE_HTTPS=1`） | 可留空（若已有网络隔离） | `127.0.0.1` 或内网 IP | 最简单 |
| Tailscale 内网 | 建议启用 | 可留空（Tailscale 已鉴权） | `0.0.0.0` | 当前生产形态 |
| 公网 / 不可信网络 | **必须启用** | **必须强 token** | 建议前置反向代理 | 另加防火墙 / 限流 |

### 5. 其他
- **密钥隔离**：真实 `config.json`（含 `sk-ollama-*`）、`certs/`（TLS 私钥）、`logs/` 均被 `.gitignore` 排除，**切勿提交**。
- **源码无内置密钥**：`token-gateway.py` 的 `DEFAULT_CONFIG.keys` 为空（fail-closed），首次运行不写入任何真实 key。
- **令牌不入日志**：启动横幅与日志不打印 admin token / API key 明文。
- **最小权限**：为每个调用方分配独立 key，设 `qps` / `daily_tokens` / `monthly_tokens`，便于审计与止损。

## 管理面板：💾 系统资源（内存 / 显存 / 进程 RSS）

打开 `http://<host>:3000/` 的仪表盘，第三张卡片就是实时资源视图，随仪表盘 5s 轮询刷新。
macOS / Apple Silicon 是统一内存架构，"显存"与"内存"同池，所以卡片报告的是三组数据：

| 区块 | 内容 | 数据来源 |
|---|---|---|
| 整机内存 | 已用 / 总量、占比条（active/wired/compressed 分段）、free / inactive | `vm_stat` + `sysctl hw.memsize` |
| GPU | Metal 占用（In use system memory）、device / renderer / tiler 利用率 | `ioreg -r -d 1 IOAccelerator` |
| 进程 Top 8 | 按 RSS 倒序的进程名与占用，可直接看出是谁在吃内存 | `libproc` 的 `proc_listpids` / `proc_pidinfo` |

- 接口：`GET /api/admin/status` 的顶层 `system` 字段（`ok` / `ts` / `mem` / `gpu` / `swap` / `procs`）；
- 口径与 [mem-guard](#mem-guardmjs--设备级内存守卫) 一致（活动监视器，不是 free 反推）；
- 带 2s 缓存，多标签页同时打开不会反复起子进程；
- **fail-soft**：读不到就返回 `{"ok": false, "error": "unavailable"}`，面板降级显示，绝不让整页崩；
- 进程枚举走 `libproc` 而不是 `ps`：沙箱/受限环境下 `ps` 常被禁，`libproc` 是同一份内核数据。

> ⚠️ **这块功能丢过一次**（2026-11-14）。它当初只加在生产副本上没有回推仓库，于是
> "从仓库部署"（一次正常的升级）就把 300 行整块覆盖了，而且**不报任何错** —— 面板少一张卡片，
> 接口少一个字段，其它一切正常。现在 `tests/test_system_metrics.py` 盯的是**链路四段**
> （采集函数 → `status` 注入 → `sysCard` DOM → `renderSys` 调用），少一段就红。
> 教训很直接：**生产副本不是真相，仓库才是**；任何"只在机器上改过"的功能都会在下次部署时蒸发。

## mem-guard.mjs —— 设备级内存守卫

监控**整台设备**的物理内存使用率，在触及上限前报警 / 采取行动，把"事后 OOM 救火"变成"事前预警"。

### 监控口径（macOS，对齐活动监视器「内存」）

```
使用量 = 匿名页(Anonymous) + 连线内存(Wired) + 压缩占用(Compressor occupied)
上限   = hw.memsize（整台设备物理内存）
使用率 = 使用量 / 上限
```

> 用的是「活动监视器口径」，不是 free 反推——free 把 inactive / purgeable 也算闲，会低估占用。

### 用法

```bash
node mem-guard.mjs --sample                     # 一次性采样，打印 JSON
node mem-guard.mjs --watch 30 --at 0.9 --log mem-guard.log
node mem-guard.mjs --watch 30 --at 0.9 --cmd "your-restart-command"
node mem-guard.mjs --watch 30 --at 0.9 --webhook https://your-endpoint/alert
node mem-guard.mjs --selftest                   # 合成 vm_stat 回归自测
```

### 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--at` | `0.9` | 触发阈值（占上限比例） |
| `--watch N` | 关 | 每 N 秒采样一次（不填则只采样一次） |
| `--cmd "..."` | 无 | 越线时执行的命令 |
| `--webhook URL` | 无 | 越线时 POST JSON 告警 |
| `--log PATH` | 无 | 越线 JSONL 追加路径 |
| `--fail-open` / `--no-fail-open` | fail-open | 读不到内存时是否静默放行（后者显式报错） |

### `--fail-open` 在 CI / 非 macOS 环境的行为
- mem-guard 的读数是 **macOS 专属**（`sysctl` + `vm_stat`）。在 **Linux / 容器 / 沙箱 / 非 macOS** 上探针不可用。
- 默认 `--fail-open`：探针失败时**静默放行、退出码 0**，不会误报、也不会让调用方崩溃——适合把 mem-guard 作为"可选旁路"挂在生产脚本里。
- 若你希望"探针不可用即视为失败"（例如 **CI 校验**），用 `--no-fail-open`，此时会显式报错并以非 0 退出。
- 注意：`--fail-open` 不等于"在非 macOS 上也能监控"——它只是不报错；真实内存监控仅在 macOS 生效。

### 设计取舍

- **只依赖 node 内置**（`child_process` / `fs`），macOS 用 `sysctl` + `vm_stat` 原生读数，零安装。
- **fail-soft**：探针不可用（非 macOS / 沙箱）时默认静默放行，绝不把调用方搞崩；`--no-fail-open` 可反转。
- **只观察 + 可选动作**：越线保护不替网关决定业务策略（网关自己的限流在网关侧）；这里负责"看见 + 喊一声"。

### 安装为 LaunchAgent（`com.user.memguard.plist`）

```bash
# 1) 复制模板到用户级 LaunchAgents
cp com.user.memguard.plist ~/Library/LaunchAgents/

# 2) 编辑 plist：把 ProgramArguments 里的 node 路径与 mem-guard.mjs 路径改成本机真实路径，
#    并确认 --log 与 WorkingDirectory 指向你希望的工作目录（默认 ~/.ollama-token-gateway）
#    例：<string>/opt/homebrew/bin/node</string>
#        <string>/Users/你的用户名/.ollama-token-gateway/mem-guard.mjs</string>

# 3) 加载并启动
launchctl load  ~/Library/LaunchAgents/com.user.memguard.plist
launchctl start com.user.memguard

# 4) 查看状态 / 日志
launchctl list | grep memguard
tail -f ~/.ollama-token-gateway/mem-guard.log

# 卸载
launchctl unload ~/Library/LaunchAgents/com.user.memguard.plist
```

> 想让"越线就重启网关"，在 `ProgramArguments` 里补 `--cmd "重启命令"` 即可（注意幂等，别写成会自杀的循环）。

### 与网关的关系

网关本身监听 `:3000`、按 `config.json` 做 token 配额与限流。mem-guard 是**旁路守卫**：它看的是整台设备内存，越线时通过日志 / webhook / 命令提醒人或触发既定动作，**不直接改动网关进程**。

## 运行时看门狗（内置自愈）

网关起一个后台线程 `flash-watchdog`，巡检上游模型服务（默认是 `flash-runtime.json` 里那个 gmlx 端口），**挂了就自己拉起来**。实现独立在同目录的 `tg_watchdog.py` 里，网关只负责把它挂到线程上并告诉它三件事：配置目录、日志函数、当前有多少请求在飞。

### 为什么不做成第二个守护进程 / cron

1. **网关自己是唯一知道"有没有请求在飞"的地方**——这个信息决定巡检该不该动手（正在服务用户的进程不该被巡检打断）。外部脚本只能靠猜，或者去读网关的指标做间接推断，反而多一层耦合；
2. 少一个进程就少一个「守护者自己也挂了」的失效面。本机最初的动机更直接：模型服务当时是脚本强制拉起的，崩了没有任何进程管（当时 launchd 加作业还坏着，见故障排查）——但即使 launchd 修好之后，这条设计仍然成立，因为第 1 条；
3. 两个托管方会打架：如果模型服务也挂 launchd，两者抢同一端口，症状是"起来了又被打下去"。

**分工不变**：launchd 管网关进程（`KeepAlive`），看门狗管上游（`start-flash.py`），`start-gateway.py` 只是 launchd 不可用时的兜底。

### 实现与复用：`tg_watchdog.py` 可以直接拿走

看门狗的实现是**独立文件 `tg_watchdog.py`**（413 行，纯标准库，Python 3.9+），网关只是把它挂在一个后台线程上。它有自己的状态机、自己的测试，**不 import 网关的任何东西**——所以想复用时不需要理解这个 4000 行的网关。

最小的复用路径：

```bash
cp tg_watchdog.py /your/project/
```

```python
import tg_watchdog as wd

wd.configure(
    config_dir="/path/to/cfg",        # 读 flash-runtime.json 的端口；不传就只认 TG_WD_TARGETS
    inflight_fn=lambda: my_inflight,  # 有多少请求在飞 → 决定阈值要不要翻倍（不给则恒为 0）
    log_fn=print,                     # 不传则自带时间戳打 stdout
    restart_script="/path/to/start.sh",  # 不传则用 <config_dir>/tools/start-flash.py
)
wd.loop(wd.targets())                 # 阻塞；只想要单次判断就调 wd.tick(base)
```

也可以直接当脚本试用，一行看它怎么判：

```bash
python3 tg_watchdog.py http://127.0.0.1:8090     # Ctrl-C 退出
```

`tg_watchdog.py` 的测试在前 4 节里**完全不加载网关**，这本身就是"能独立跑"的证据（见 `tests/test_watchdog.py`）。

搬到别的项目时真正要注意的只有三处：

1. **重启命令别复制一份启动参数进来**——网关这边刻意只调 `tools/start-flash.py`，让"启动参数的事实来源"唯一（`flash-runtime.json`）。把参数抄进看门狗，两处迟早漂移，症状是「手工起得动、自愈起不动」；
2. **在飞计数接上**——不接就退化成固定阈值，长 prefill 期间更容易被误打断；
3. **`TG_WD_GRACE` 必须大于上游冷启动时间**。这是最容易抄错的一个数：本机 111 GB 权重要约 75s 才 ready，宽限设成 30s 会让看门狗在服务还在加载时判它死、再重启一次，形成自杀循环。

> **模块是可选依赖**：`tg_watchdog.py` 不在同目录时网关照常启动，只是失去自愈能力。
> 这种情况下启动日志会打 `⚠️ 看门狗不可用：tg_watchdog.py 未加载（...）`，`/health` 的
> `watchdog` 字段返回 `{"enabled": false, "reason": "..."}`，**不会静默降级**。


### 判据（不是"ping 一下不通就重启"）

| 变量 | 默认 | 说明 |
|---|---|---|
| TG_WD_ENABLED | 1 | 总开关 |
| TG_WD_INTERVAL | 20 | 探测间隔（秒），下限 5 |
| TG_WD_PROBE_TIMEOUT | 5 | 单次探测超时（秒） |
| TG_WD_FAIL_THRESHOLD | 3 | **连续**失败多少次才动手。有在飞请求时阈值自动翻倍——正在服务用户的进程不该被巡检打断 |
| TG_WD_GRACE | 150 | 重启后静默观察期（秒）。111 GB 权重冷加载约 75s，太短会把它自己打断 |
| TG_WD_HUNG_TIMEOUT | 300 | 「端口还在听但一直不回」多久判为卡死。要覆盖冷加载 + 长 prefill |
| TG_WD_BACKOFF_BASE | 150 | 连续重启的退避基数（秒） |
| TG_WD_BACKOFF_MAX | 1800 | 退避上限（秒） |
| TG_WD_STABLE_RESET | 300 | 恢复后连续健康多久才把「连续重启次数」清零，避免抖动时反复全速重试 |
| TG_WD_RESTART_TIMEOUT | 300 | 拉起命令的整体超时（秒） |
| TG_WD_TARGETS | (空) | 显式目标，逗号分隔；空则跟随 `flash-runtime.json` 的 `port` |

退避序列：`150 → 300 → 600 → 1200 → 1800`（封顶）。

### 两条踩过的判据（v2026.11.14.1 修）

这两条都属于「实现看起来对、只在特定时序下错」，而且**错的方向都是误杀健康服务**，所以单独记下来：

1. **判死时必须把 `healthy_since` 清零。**
   它的语义是「自**这一次**连续健康起」，不是「自上次重启起」。不清零时，长跑数小时后再崩，恢复的第一探会拿几小时前的起点去比 `TG_WD_STABLE_RESET`，瞬间判定「已稳定」并把 `restarts` 归零 —— 于是 `300/600/1200/1800` 与封顶全部失效，抖动期退化成每 150s 捅一次上游。线上留痕：

   ```
   [2026-11-11 16:36:58] 🚑 8090 不可用（连续 3 次探测失败），已拉起重启脚本
   [2026-11-11 16:37:18] 🐕 8090 已稳定 149972s，重启退避计数归零   ← 20 秒后判「已稳定 41.6 小时」
   ```

2. **探测必须与代理配置解耦。**
   裸 `urlopen` 的默认 opener 在**首次使用**时读 `HTTP_PROXY` 并缓存；进程启动时若环境里有死代理，一个完全健康的上游会被判不健康 → 重启一个没病的服务 → 重启完再探还是红 → 「健康时的自杀循环」。现在 `probe()` 用 `build_opener(ProxyHandler({}))`，不再依赖 `NO_PROXY=*`（plist 里那条保留，作为第二道保险）。

   > 这条的回归测试**必须用子进程**：默认 opener 的代理表在第一次 `urlopen` 时就缓存了，同进程里改环境变量根本不生效（第一版测试因此是空断言，旧代码也能过）。测试里"先设 env 再加载模块"，正是复刻 launchd 的注入顺序。

### 怎么看它干了什么

`GET /health`（免鉴权）多了一个 `watchdog` 字段：

```json
"watchdog": {
  "enabled": true,
  "interval_s": 20,
  "targets": {
    "http://127.0.0.1:8090": {
      "state": "healthy",          // init|healthy|starting|degraded|down|restarting|failed
      "fails": 0,                  // 连续失败次数（宽限期内恒为 0）
      "grace_fails": 0,            // 宽限期内的失败，单记但不判死
      "restarts": 0,               // 本次连续故障里重启了几次
      "last_check_ago_s": 7,
      "next_attempt_in_s": 0
    }
  }
}
```

日志里对应 `🐕 看门狗: 目标 X 连续 N 次探测失败 → 重启`、`🐕 看门狗: 重启后恢复健康`、`🐕 看门狗: 进入退避，N 秒后再试`。

> 真实自愈验证：`kill -9` 掉 gmlx（pid 30166）后，20:20:44 日志出现 `restarting`（当时已连续 8 次探测失败），20:21:04 转为 `healthy`，新 pid 35091；重启后跑 400 token 用 6.12s（65.4 tok/s）——证明权重是真加载了，不是"端口通了就算活"。
>
> 这套验证已固化成 `tools/verify-watchdog.py`。**默认只读**（只检查基线并告诉你它会做什么），要真跑加 `--yes`：
>
> ```bash
> python3 tools/verify-watchdog.py           # 只读：基线是否健康、目标 pid 是哪个 → exit 3
> python3 tools/verify-watchdog.py --yes     # 真 kill -9 上游并等它自愈（服务会中断 20–80s）
> ```
>
> 加门禁的原因很实际：这脚本会 SIGKILL 一个正在服务的推理进程，不该"顺手跑一下就跑了"。
> 它测的是**重启链路**，而 `/health` 变绿只说明端口通——两者不是一回事。

### 与 launchd 的分工

launchd 负责**网关自己**的存活（`KeepAlive`），看门狗负责**上游模型服务**的存活。两者不重叠，也不要重叠：

| 谁 | 管谁 | 判据 | 恢复方式 |
|---|---|---|---|
| launchd（`com.token-gateway.server`） | 网关进程 | 进程退出 | `KeepAlive` 立即重拉（实测 `kill -9` 后 2s 内回到 200） |
| 网关看门狗（`flash-watchdog`） | gmlx / Ollama | 连续 3 次探测 `/v1/models` 失败 | 调 `tools/start-flash.py` 重启 |

**别给 gmlx 也挂 launchd**——两个托管方会抢同一个 `:8090`，症状是"起来了又被打下去"。模型服务的启动参数唯一事实来源是 `flash-runtime.json`，只有看门狗读它。

本机若 launchd 的加作业路径又出问题，用 `tools/start-gateway.py` 兜底（见下方「launchd 加作业报 EIO」）。

## 内存处置看门狗（mem-watchdog 与 supervisor）

`mem-guard.mjs` 只看不动（采样 + 告警），`tg_watchdog.py` 只管上游活不活。**内存真要被吃穿时，
没人敢停那个占 103.7GB 的进程** —— 这就是这两个文件的缺口。

事故背景（2026-11-15 09:27）：125B 常驻（权重 103.7GB）+ APC 缓存 + Ollama 同时保活 27B，设备余量被吃穿，
内核 `watchdogd` 91 秒未签到 → **整机 panic 重启**；期间 8090 停摆、prefill 从 6216 tok/s 塌到 0.5–6 tok/s。
gmlx 自己的 governor 只在**进程内**算账（`GMLX_GOV_RESERVE_GB` 已收到 85），看不见别的进程抢内存，
必须有人在进程外兜底。

### 分级处置

| 水位（活动监视器口径） | 动作 |
|---|---|
| ≥ 0.85 `warn` | 退火带：按温度决定是否提前卸载 Ollama（见下节） |
| ≥ 0.90 `high` | 卸载 Ollama 常驻模型（`/api/generate keep_alive=0`，最便宜的回收），冷却 72–180s（随温度） |
| ≥ 0.94 `crit` | **连续 3 次** → SIGTERM 停 gmlx（放掉 103.7GB 权重与 KV），进入 drain，冷却 15 分钟 |
| drain 中 ≤ 0.72 `resume` | 连续 2 次 → 走 `tools/start-flash.py` 拉起，冷却 15 分钟 |
| 8090 连续 3 次不在监听 | 不是自己停的 → 走 `tools/start-flash.py` 兜底拉起 |

两个读数上的硬要求（都是踩出来的）：

- **双信源取大者**：本机 `vm_stat` 会间歇性抽风（实测 wired 从 133GiB 掉到 3GiB、持续数秒又回来，
  同一时刻 shell 与脚本一起偏低）。所以每拍同时读本地 `vm_stat` 与网关 `/api/admin/status` 的
  `system.mem`（`host_statistics64` 口径），取使用量大的那个 —— 看门狗宁可早动手，不可晚动手。
  三个计数器缺一个、或读数越过物理内存，直接判 `unknown` 不动手。
- **判定用三样本中位数**：单拍噪声推不动判定；`raw_pct` 与平滑后的 `pct` 都写进日志。

### 温度：把"过线/不过线"变成"愿意度"

上表原本是阶跃函数：0.899 一点不动，0.901 立刻卸载 —— 边界上要么迟钝、要么冲动。加一个温度 τ ∈ [0,1]：

```
τ = ((crit - pct) / (crit - resume)) ** gamma        # clamp 到 [0,1]
     pct ≥ crit   → τ = 0    结冰：动手不犹豫
     pct ≤ resume → τ = 1    自由：不过线就不碰进程
```

τ 越低（内存越满），越倾向于把内存还回来，落在两个具体作用上：

| 作用 | 规则 |
|---|---|
| 退火带 `[warn, high)` 提前回收 | 卸载 Ollama 的概率 `p = (1-τ)**sharp`（默认 sharp=2）。0.85 时 p≈0.35，0.89 时 p≈0.60，0.90 起恒为 1 |
| 卸载冷却随温度伸缩 | `冷却 = 180 × (0.4 + 0.6×τ)`，τ=0 时 72s，τ=1 时 180s |

**不变式（改这条就是拆安全网）**：温度只给"提前量"，**不降低硬动作门槛**。`stop_backend` 仍然要求
crit 连续 3 次 + 15 分钟冷却；退火带内无论多愿意都不会停 103GB 的后端 —— 否则一次采样噪声就能变成
一次停服。温度也**不参与** resume 侧拉起，起进程只认滞回条件。

```bash
tools/mem-watchdog.py --temp-table                    # 水位 -> τ -> 意愿 -> 冷却 对照表（不动进程）
tools/mem-watchdog.py --temp-table --temp-gamma 2.0   # gamma>1：更早变冷、更早回收
tools/supervisor.py --daemon --no-temp                # 关掉温度做 A/B（退回纯阈值，仍记录 τ）
```

日志与状态文件都带 `temp`（当前 τ）与 `temp_p`（这一拍的卸载意愿），可以直接看它为什么动/不动。

真机对照（同一水位 0.42–0.43、同一个 `qwen2.5vl:3b` 驻留，只挪动锚点）：

| 实验 | 参数 | τ | 意愿 p | 结果 |
|---|---|---|---|---|
| 热端 | `--crit 0.995 --resume 0.60` | 1.0 | 0.00 | 无动作，模型仍在 `/api/ps` |
| 冷端 | `--crit 0.40 --resume 0.10` | 0.0 | 1.00 | 卸载 `qwen2.5vl:3b`，`/api/ps` 变空 |

### 为什么合并成一个 actor

原先两套各自为政：网关进程内的 `tg_watchdog`（线程，每 20s 探 8090）+ 独立的 `mem-watchdog`（内存触顶停
8090）。两者都能停/起**同一个**进程，而且都住在被守护的对端旁边 —— 网关一挂，网关里那份看门狗跟着消失，
**最需要它的时候恰好没有**。

现在只有一个 `tools/supervisor.py`：一个进程、每 10s 一拍、一份状态文件（`logs/mem-watchdog.state.json`，
名字保留是因为网关读它判 drain）。会师点只有一处 —— 内存策略 drain 时 `tg_watchdog` 让路（`state=held`），
不跟它抢，否则刚放掉的 103GB 会被立刻抢回来。

- 目标：**8090**、**11436**、**3000**。3000 原先归 launchd，2026-11-22 job 移除后（原因见
  「macOS 后台运行」）改由这里兜底：连续 3 次探测失败 → 调 `tools/start-gateway.py` 拉起，
  实测 50s 恢复，恢复后 `/v1/models` 里 `qwen3-30b-a3b` / `qwen3-4b` 仍在（env 来自 plist，未丢泳道）。
  `resolve_targets()` 保留互斥：一旦发现 launchd 里又出现同名 job，就把 3000 让出去，绝不两边抢监听。
- `stop/start` 一律走 `tools/start-flash.py`（自带单例 flock 与健康轮询），不自己 `kill`。
- 每个动作有冷却，停/起各自 ≥15 分钟；`supervisor` 自己上不了 launchd（本机 `bootstrap` 对新 job 一律 EIO），
  兜底是维护任务每 30min 跑一次 `supervisor.py --ensure`（心跳 >60s 就重拉）。
- **写文件失败必须可见**：`log()` / `write_state()` 的 `except OSError` 原先静默放过。实测在沙箱内
  被拉起时 `open()` 会被 broker 拒绝，进程照常打 stdout、照常判定，但日志与心跳停在启动那一秒，
  18 分钟没人发现。现在失败会每分钟往 stdout 打一条 `level=write_failed`（fd 已继承，不经 broker）。

```bash
tools/supervisor.py --status          # 心跳、水位、温度、各目标状态机
tools/supervisor.py --once            # 只判定不动手（加 --apply 才动）
tools/supervisor.py --daemon          # 常驻（默认会动手；要观察用 --dry-run）
tools/supervisor.py --selftest        # 离线回归（日志/状态重定向到临时目录，不污染生产）
```

> 自测**不再**写生产 `logs/supervisor.log` 与状态文件：早期版本会留下 `"src": "fake"` 的假记录，
> 排查时被自己骗过一次。

## 重启与维护窗口：不再掐断在飞的流

`HTTPServer` 是 `daemon_threads=True`：收到 SIGTERM 直接 `sys.exit` 会把正在生成的那条流**硬切**在
半路 —— 客户端看到的是一个"莫名其妙断掉"的 stream，而服务端日志里只有一行重启横幅，看不出有人在
为中断买单。现在停机分两步：

1. `_install_graceful_stop(server)` 接管 SIGTERM/SIGINT：先在**另一个线程**里 `shutdown()` +
   `server_close()`（端口立刻可被新实例接管，重启的空窗从"权重冷启动"缩到"毫秒级"），
   再等 `_req_inflight()` 归零，预算 `TG_DRAIN_ON_EXIT_S`（默认 10s，走 `_env_num` 校验）。
2. 预算用完仍未归零就照常退出 —— 卡住的请求不该无限期挡住重启。

重启**只走 `launchctl kickstart -k`**，不要手工 `kill -TERM`：kickstart 会立刻拉起新实例（同一份
job 配置、同一份环境快照），而裸 kill 之后端口空着、**没有任何人接手**，等于把优雅停机的 10s 变成
真实的 10s 停机。

维护窗口内（后端正在重启 / 内存看门狗在 drain）网关返回 503 而不是硬着头皮转发：

| 状态 | 判据 | 行为 |
|---|---|---|
| 后端重启中 | `start-flash.lock` 被占（flock **try-lock**，非阻塞） | `503 backend_restarting`，或短等至多 60s 后继续 |
| 内存看门狗 drain 中 | `logs/mem-watchdog.state.json` 的 `draining` 且心跳新鲜 | `503 memory_guard`，且**不代看门狗重启** |

502 的文案也改成指向真实上游（`推理后端 gmlx (…:8090)` / `Ollama (…:11434)`）—— 原先一律写
"Ollama"，一次 8090 崩溃会让人去查错的进程。

> 实测（`:3000` 上跑一条长流，同时 `kickstart -k`）：请求完整送达 246 chunks / 440 字，
> 旧进程日志 `✅ 在飞请求已清空，正常退出`，新实例接管后 `launchctl runs` 只 +1（无 churn）。

## 故障排查 / 常见问题

### 模型列表只剩 `auto`，所有请求 502 `Connection refused`

先看错误文案：如果是 `无法连接 Ollama (http://127.0.0.1:11434): [Errno 61] Connection refused`，
**而同一台机器上 `curl --noproxy '*' http://127.0.0.1:11434/api/tags` 是通的**，那就是代理劫持，不是上游挂了。

原因：`urllib` 默认读 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`，连 `127.0.0.1` 也会被送去代理。
从带代理的环境里（IDE 沙箱 shell、某些 CI）手工拉起网关时，代理进程一退出，网关的每个上游
请求都失败 → 模型发现拿不到列表 → 缓存被清空 → `/v1/models` 只剩 `auto`（即「122B 不见了」），
推理全部 502。这个故障特别难自查：`/health` 仍 200、进程还在、日志只有一句 Connection refused。

网关已在代码层固定直连（模块加载时 `install_opener(build_opener(ProxyHandler({})))`），
不再依赖环境变量；plist 里的 `NO_PROXY=*` 只是双保险。若仍复现，检查是否有别的东西改写了
`sys.modules` 里的 opener，或上游真的挂了（此时 `curl` 也会失败）。

### 模型在 `/v1/models` 里，但请求它必报 404

`/api/tags` 反映的是 manifest 是否存在，不代表权重能加载。权重 blob 缺失、下载中断、
config blob 损坏时，模型**仍会出现在列表里**，但上游一律回 `model 'x' not found`。

网关的处理：命中一次就熔断该模型 `TG_BAD_MODEL_TTL`（默认 120s）——期间 auto 候选池
跳过它、显式请求立即 404 并附可用列表；auto 请求会自动换下一个候选重试（最多
`TG_AUTO_MODEL_FALLBACK` 次）。日志里对应 `🚫 模型熔断` 与 `🔁 auto 降级`。

熔断与「拥堵」走同一套**从候选池里摘掉**的逻辑，区别只在恢复条件：拥堵看实时的在飞计数，
不可用看计时器与清单巡检。并且：

- **时长按连续失败次数指数退避**：`120s → 240s → 480s …`，上限 `TG_BAD_MODEL_TTL_MAX`。
  以前是定值 120s，一个真正坏掉的模型每两分钟就骗走一次上游往返：日志里能反复看到
  `🚫 模型熔断 120s` → `🔁 auto 降级`，客户端每次都白等一轮。失败一次即成功的模型不受影响
  （第 1 次仍然只有 120s，成功一次 `_mark_model_good` 就把计数清零）。
- **清单巡检**（`TG_MODEL_REFRESH_INTERVAL`，默认 60s）会无条件下拉一次上游清单：
  模型被删掉后**立刻**从候选池和存在性检查里消失，不再依赖"下一个请求顺便刷新"；
  清单变化时还会清理熔断表 / 能力缓存里已经消失的条目（`📋 模型清单变化：-xxx；清理 N 条失效熔断`），
  并在同名模型重新出现时解除旧熔断——删了又拉回来的模型不该一上来就被判死缓。

> 探测失败（网络不通）**不会**清空缓存：上游"明确答复空清单"才是删除，超时 / 5xx 只是"未知"。
> 两者混用会让一次 3 秒抖动把候选池清空，所有 auto 请求变 503。

**列表接口本身也读缓存**（`TG_MODEL_LIST_TTL`，默认 5s）。以前 `/v1/models` 与 `/api/tags`
每次列举都现场向上游发 1 + N 个同步请求（各 `timeout=3s`），有两个副作用：客户端轮询列表
时每次可能卡几秒；任一上游抖动，`except: pass` 就让列表**静默少几个模型**（最差只剩 `auto`），
客户端把这个残缺清单缓存下来之后，看起来就像"模型丢了"。现在列举只读缓存，过期则由
**后台**线程刷新（不阻塞本次响应）：

| 情形 | 表现 |
|---|---|
| 模型被删掉 | 最多 `TG_MODEL_LIST_TTL` + 一次探测耗时后从列表消失；`GET /v1/models?refresh=1` 立即拉到最新 |
| 上游超时 / 5xx | 沿用手里清单，不会退化成只剩 `auto` |
| 上游明确答复空清单 | 照实清空（这是真删除，不是"未知"） |
| 上游响应很慢 | 列举仍是毫秒级，不被拖住 |

核查：对比每个 manifest 的 `config.digest` 与 `layers[].digest` 是否都在 `blobs/` 下；
修复只需 `ollama pull <模型名>`（已存在的层会跳过，只补缺口）。彻底不想让它参与 auto，
把它写进 `deny_models` / `TG_AUTO_EXCLUDE`。

### 客户端报 `400 ... does not support tools`

原始报文长这样，前缀是上游给模型打的规范化名，看着像"模型不存在"，其实与模型是否可用无关：

```
400 {"message":"registry.ollama.ai/library/qwen2.5vl:3b does not support tools",
     "type":"invalid_request_error","param":null,"code":null}
```

含义是**这个模型没有工具调用能力**。Ollama 的视觉模型（`qwen2.5vl:3b` 的 `capabilities`
是 `["completion","vision"]`）对话完全正常，但不接受 `tools`。auto 的分档只看请求体量
（工具清单不计入字符数），一条带 tools 的短请求会被判成「短问答」轻量档，于是正好选中
这类小 VLM —— 表现为"一开工具调用，每个请求都 400"。

网关的处理（2026-11-08 起）：

1. **带 tools 的 auto 请求**先按 `capabilities` 过滤候选（来源 `POST /api/show`，缓存
   `TG_TOOL_CAP_TTL` 秒），日志会出现 `已排除 N 个不支持 tools 的模型`；
2. 上游仍回这句 400 时，把它当作**能力信息**记下（`🧰 记下能力边界`），auto 换下一个候选重试。
   它**不会**进熔断表——该模型对普通对话仍然可用；
3. 显式点名时返回干净的 `400 model_no_tools`，明确写出原因与处置建议，而不是把上游
   带 `registry.` 前缀的原文丢给客户端。

自查：`curl -s -X POST 127.0.0.1:11434/api/show -d '{"name":"<模型>"}'` 看 `capabilities`
里有没有 `tools`。想彻底不让 auto 碰它，把它写进 `deny_models` 或 `TG_AUTO_EXCLUDE`。

### `curl localhost:3000/health` 异常
| 现象 | 可能原因 | 排查 / 处理 |
|---|---|---|
| `Connection refused` | 服务未启动 / 端口不对 | `lsof -nP -iTCP:3000 -sTCP:LISTEN`；确认 `config.json` 的 `listen_port`（它优先于 `TG_PORT`） |
| 进程在但 `/health` 超时 | 绑定地址不对（如只绑 `127.0.0.1` 却从别机访问） | 改 `listen_host` 为 `0.0.0.0` 或内网 IP |
| `/health` 正常但 `/v1/models` 为空 | 上游不可达 | `curl 127.0.0.1:11434/api/tags`；检查 `TG_RAPID_MLX_HOSTS` |
| 请求返回 500 | 上游异常 / 代码异常 | 看 `/tmp/token-gateway.log` 与 `/tmp/token-gateway.err.log` |
| 端口被占用（启动报 `Address already in use`） | 旧实例仍占用 3000 | 停旧实例，或改 `config.json` 的 `listen_port` |
| **长上下文请求"用到一半"变`用户已取消` / 请求被取消** | `TG_READ_TIMEOUT` 太小，上游还在预填充就被判超时，连接被截断；旧版先发 200 头再断流，客户端只能理解为"被取消" | 确认日志有 `⏱️ 上游超时` 或 `读取上游响应中断`；把 `TG_READ_TIMEOUT` 调大（生产用 600）。5 万 token 在 122B 上预填充约 100~150s，排队时更久。现版本超时会返回 **504 `upstream_timeout`**，不再是无提示断流 |
| 响应头到了、正文迟迟不来 | 非流式请求在等上游完整生成（缓冲模式），属预期 | 看日志 `⏱️ 上游超时` 与 `📊 ... 用时`；对首字节敏感可设 `TG_BUFFER_NONSTREAM=0` |
| `504 upstream_timeout` | 上游在静默预算内没给任何字节 | 重试；或换更小的模型 / 缩短上下文；确认 122B 未被其他客户端占满 |
| `502 upstream_broken` | 上游中途断连或声明了 `Content-Length` 却没收全 | 看 `⚠️ 读取上游响应中断` 后的具体异常；通常是上游 OOM 或进程重启 |
| `500 internal_error`（无堆栈、无上游错误）且**每个请求都 500** | 环境变量写法非法（如 `TG_READ_TIMEOUT=600s`、plist 里留空串），旧版在请求路径上裸 `int()` 解析抛 `ValueError` | 已修复（统一 `_env_num()` 兜底）：日志会出现 `⚠️ 环境变量 XXX=... 非法，已回退默认值`；确认版本 ≥ `4ce1cc0f` |
| `500 internal_error`（日志 `KeyError: 'max_tokens'`） | 请求超过上下文窗口、走"截短历史"分支时，客户端未传 `max_tokens`，旧版日志语句直接下标读取该字段 | 已在 2026-11-05 修复（改用局部变量）。确认版本 ≥ `144dbf9a`；升级后同样场景返回 200 并在日志留下 `✂️ 截短历史消息` |

### auto 分配相关
| 现象 | 可能原因 | 排查 / 处理 |
|---|---|---|
| `503 auto_no_candidate` | 候选池为空：上游没加载模型、全被 `deny_models` / `auto_exclude` 排除、或 `allow_models` 里没有可用模型 | `curl 127.0.0.1:11434/api/tags` 确认上游；检查 `global.allow_models`、`global.deny_models`、`global.auto_exclude`、`TG_AUTO_EXCLUDE` |
| `403 model_not_allowed`（请求 `auto`） | `global.deny_models` 里写了 `"auto"` | 删除该项即恢复；这是显式禁用 `auto` 的开关 |
| `404` 且提示模型不存在（请求 `auto`） | `auto` 被关闭：`TG_AUTO_ENABLED=0`，或 `allow_models` 不含 `auto`/`*` | 打开 `TG_AUTO_ENABLED`；把 `auto` 加进允许列表 |
| auto 老是选同一个模型 | 属预期：`balanced` / `quality` 都是确定性策略，同条件下不切换 | 看响应头 `X-Gateway-Auto-Tier` 与日志里的综合分；想分散请用 `TG_AUTO_STRATEGY=round-robin` |
| 短问题也走了 122B | 轻量档判定没命中：字符数超过 `auto_tier_light_chars`（默认 400）、消息数 > 3，或 `max_tokens` > 1024 | 调大 light 阈值、调高 `tier` 权重，或把 `quality` 降权（见[分档与加权打分](#分档与加权打分balanced-策略)） |
| 明明空闲却选了较弱的模型 | `TG_AUTO_BUSY_THRESHOLD` 判定为该模型繁忙（网关侧在飞计数 ≥ 阈值） | 日志里搜「跳过 N 个繁忙候选」；需要允许同模型排队就把阈值调大 |
| 切模型后输出风格变化大 | `auto` 本来就可能落到不同模型 | 需要稳定输出请显式指定 `model`；或用 `global.auto_quality` 收窄候选 |
| 调整了 `auto_weights` / `auto_tier_*` 但没变化 | 这些配置在**服务启动时**读入内存（`_cfg`），改文件不会热加载；且 plist 里的同名 env 会覆盖 config | 改完 `config.json` 或 plist 后重启：`launchctl kickstart -k gui/$(id -u)/com.token-gateway.server` |

### 客户端报 `Empty stream ... finish_reason=length`

| 现象 | 原因 | 处理 |
|---|---|---|
| IDE 报 `Empty stream: upstream ended the turn with finish_reason=length before emitting any model token (chunks=1, bytes=…)` | **工具调用被输出预算截断**：上游把整个 `tool_call` 放在**一个 chunk** 里下发，预算耗尽时该 chunk 只有半截 JSON，客户端解析不出完整调用，于是判定「没有任何模型 token」 | 网关默认把「纯文本 + `tools`」请求的 `max_tokens` 抬到 `TG_MIN_MAX_TOKENS_TOOLS`（8192），日志可见 `⬆️ 提升 max_tokens: 2048 → 8192 (工具调用预算)`。若仍复现，说明单次工具调用的载荷本身超过 8192，需在客户端调大输出上限或减少单次写入量 |

> 复现方式：带 `tools` 的请求传 `max_tokens=48`，会看到一个 chunk（约 444 bytes）、`finish_reason=length`、既无 `content` 也无完整 `tool_calls` —— 与客户端报错的 `chunks=1, bytes=1139` 同形。
> 注意这不是网关丢包：网关是逐帧转发的，截断发生在上游的 `max_tokens` 边界上。

### 回复"成功但为空"（模型没说话）

| 现象 | 原因 | 处理 |
|---|---|---|
| 客户端收到 200、`finish_reason=length`，但 `message.content` 是空字符串；同一句提示换一次请求又正常了 | **推理模型把输出预算全花在思维链上**：gemma4 / r1 这类模型先产出 `reasoning` 再产出 `content`，预算在 reasoning 阶段就耗尽了。而"是否触发思维链"本身是**概率性**的，所以表现为偶发空回复。实测 `max_tokens=64` → `content` 0 字符 / `reasoning` 233 字符 / `completion_tokens` 恰好等于预算；`max_tokens=4096` 时 reasoning 可长到 1,960 字符才出正文 | ① 预算下限：Ollama 侧纯文本请求抬到 `TG_MIN_MAX_TOKENS_TEXT`（默认 2048），日志 `⬆️ 提升 max_tokens: 64 → 2048 (文本输出下限)`；② 确定性兜底：非流式请求若「content 空 + reasoning 非空 + `finish_reason=length`」，网关以 `max(4096, 生效预算×4)` **重发一次**，日志 `🔁 推理模型空正文 … ✅ 重发成功`，响应头带 `X-Gateway-Reasoning-Retry: 4096`；③ 流式请求无法回滚已发出的分片，只能靠 ① 的下限预防 |

> Ollama 的 OpenAI 兼容端点**不支持**关闭思维链：`think: false` 与 `reasoning_effort: low` 均被忽略（已实测）。
> 想彻底避开这类模型的思考开销，只能换非推理模型，或把 `TG_REASONING_RETRY_TOKENS` 调大以覆盖更长的思维链。

### 配额掉得比预期快 / 用量数字大得离谱

| 现象 | 原因 | 处理 |
|---|---|---|
| 明明只问了几个短问题，`daily`/`monthly` 配额却掉了几万；`usage.jsonl` 里流式请求的 `completion_tokens` 远大于回复字数 | 流式响应的 SSE 默认不带 `usage`，网关要估算；旧实现用 `len(原始字节)//3`，把每帧约 230 字节的 `data: {...}` 框架也算成 token —— 实测一个真实 64 token 的回复被记成 4,389（约 68 倍） | 已改为按**增量文本字符**折算（`TOKENS_PER_CHAR`，默认 0.5），同一次请求 33,115 → 812。想要**精确**值就把 `TG_STREAM_INCLUDE_USAGE=1`（前提：客户端能耐受 `[DONE]` 前多出的 `choices: []` 帧）。历史记录不会自动修正，`usage.jsonl` 里旧数据仍是旧口径 |

### GitHub 推送相关
| 现象 | 可能原因 | 处理 |
|---|---|---|
| `git push` 超时 / CONNECT 502 | 本机代理拦 `github.com:443` | 改用 `python3 tools/push-via-api.py`（Git Data API，仅需 `api.github.com`） |
| `POST /user/repos` 返回 403 | fine-grained PAT 无建库权限 | 在 GitHub 网页新建**空仓库**（不勾 README/.gitignore），再推送 |
| 推送 403（仓库已存在） | PAT 限定「Only select repositories」 | 把该仓库加入 PAT 的授权列表；确认 `Contents: Read and write` |
| `push-via-api.py` 读不到 PAT | `~/.git-credentials` 缺失/格式不对 | 格式应为 `https://x-access-token:<PAT>@github.com` |

### LaunchAgent 加载失败
```bash
# 1) 校验 plist 语法
plutil -lint ~/Library/LaunchAgents/com.token-gateway.server.plist
# 2) 看是否已加载 / 运行状态
launchctl list | grep token-gateway
launchctl print gui/$(id -u)/com.token-gateway.server | head -40
# 3) 常见原因：ProgramArguments 里 python3 或 token-gateway.py 路径写错；
#    WorkingDirectory 不存在；端口被占；plist 放错目录（应为 ~/Library/LaunchAgents/）
# 4) 改完 plist 后需重新加载
launchctl unload ~/Library/LaunchAgents/com.token-gateway.server.plist
launchctl load   ~/Library/LaunchAgents/com.token-gateway.server.plist
# 5) 错误日志
tail -n 50 /tmp/token-gateway.err.log
# 6) 报 "Bootstrap failed: 5: Input/output error" 不等于没起来
#    launchd 有时会误报 EIO，作业其实已经启动。先查端口再重试，
#    否则可能起两个实例抢同一个端口
lsof -nP -iTCP:3000 -sTCP:LISTEN
launchctl print gui/$(id -u)/com.token-gateway.server | grep -E "state = |pid = "
```

### launchd 加作业报 `5: Input/output error`（本机实测 2026-11-09，已解决）

上一条「EIO 不等于没起来」只覆盖**偶发**误报。这台机器后来演化成**加作业恒定失败**：任何 plist、任何客户端、任何路径都报 EIO，作业确实没起来。排查顺序与实测结论：

| 探针 | 结果 | 说明 |
|---|---|---|
| `plutil -lint <plist>` | OK | 语法没问题 |
| `/var/db/com.apple.xpc.launchd/disabled*.plist` 四个文件 | 全部 lint OK，label 为 `false`（已启用） | 不是"被禁用"导致 |
| `df -h` | 260 GiB 可用 | 不是磁盘满 |
| plist 权限 / 属组 / xattr | `644 claw:staff`，只有 `com.apple.provenance` | 与能正常加载的 `com.ollama.custom.plist` 一致 |
| **最小 plist**（`/bin/sleep 300`，两行） | **仍然 EIO** | 排除"我们这份 plist 复杂" |
| XML / 二进制 / `600` / `/tmp` / `~/Library/LaunchAgents` | **全部 EIO** | 排除路径、格式、权限 |
| 经 System Events 的 `do shell script` 执行（父进程不是本轮终端） | **仍然 EIO** | 换一个调用方也复现，不是单一 shell 的问题 |
| `launchctl print gui/503` | 正常，454 个服务 | 域可读，服务在跑 |
| `launchctl enable / disable` | rc=0，且**真的写进了** `disabled.503.plist` | 域可写，IPC 通 |
| `launchctl bootout gui/503/<label>` | rc=0，作业**真的被移除** | 删作业正常 |
| `launchctl list` | rc=1，无任何输出 | 另一个独立症状 |

结论：**只有「把 plist 交给 launchd 注册成作业」这条路径坏了**（`bootstrap` 与 legacy `load` 都坏），其余操作全部正常。已排除的无效尝试：改属组、`chmod 600`、二进制 plist、换目录、`asuser`、`user/503` 域、`submit`、`-F`、清 xattr。

**最终解法：加上 `sudo` 就成功了。**

```bash
sudo launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.token-gateway.server.plist
```

所以根因是**这条会话所在的执行上下文对该 GUI 域没有「新增作业」的权限**，而 launchd 把这种权限失败泛化成了 `5: Input/output error`（不是 EIO 那种 I/O 层故障，别被文案带偏）。`print` / `enable` / `bootout` 只需要读和写既有状态，所以照常工作——这正是"域可读可写可删、唯独不能加"的由来。

用 root 重试后实测结果：

| 步骤 | 结果 |
|---|---|
| `sudo launchctl bootstrap` | 成功，`launchctl print` 显示 `state = running` |
| 首次尝试 | `runs = 3, last exit code = 1`，`Address already in use`（手动实例还占着 `:3000`） |
| 停掉手动实例 | 2s 内 `:3000` 回到 200，新 pid 由 launchd 提供 |
| `kill -9` 托管实例 | **2s 内自动重启**（`runs 8 → 9`，新 pid），`/health` 200、看门狗 `enabled`、上游 5 个模型已同步 |
| `auto` + `tools` 端到端 | 选中 `qwen3.8-flash-next`，答"北京"（深度档与 `TG_MODEL_PARAMS` 生效） |

> 若在 root 下仍报 EIO（本机没遇到），再走 `sudo launchctl reboot userspace`（约 10s，只重启用户态，GUI 应用会退出重登）或注销重登。
>
> 交接要点：launchd 接管前必须停掉手动实例，否则新的那个会一直 `Address already in use` 退出重试（`KeepAlive` 会把它刷成 `runs` 不断上涨）。

上面这套判据已固化成一条命令，不用每次重新摸索：

```bash
bash tools/fix-launchd.sh              # 诊断 + 无 sudo 尝试；退出码 0=已修复 2=域级故障 3=plist 有问题
bash tools/fix-launchd.sh --verify     # 只看作业是否注册、/health 是否 200
sudo bash tools/fix-launchd.sh --apply # 以 root 重试（能拿到真正的错误码）
```

`tools/start-gateway.py` 保留作兜底：launchd 完全不可用时（比如换机器、尚未登录 GUI）手动拉起网关；网关内部的看门狗负责模型服务，与它无关。

> 另：`pgrep -x launchd` 在本机**查不到任何 launchd 进程**（`loginwindow` / `WindowServer` 能查到），所以不要用"进程在不在"判断 launchd 是否正常——`launchctl print gui/$(id -u)` 才是可信口径。

### mem-guard 相关
| 现象 | 原因 | 处理 |
|---|---|---|
| 非 macOS 上 `--sample` 返回空/报错 | 探针是 macOS 专属 | 属预期；默认 `--fail-open` 会静默放行 |
| CI 里希望显式失败 | 默认 fail-open | 加 `--no-fail-open` |
| `launchctl` 加载后不采样 | node 路径或 `mem-guard.mjs` 路径错 | 按「安装为 LaunchAgent」核对 `ProgramArguments` |

## 回滚到历史版本

本项目的每次推送都是**全树快照**（Git Data API sync-tree），不是增量 diff——
所以任意一个提交都能独立还原，不需要 clone、不需要历史链。取用端是 `tools/rollback.py`。

**仓库根 ≠ 线上部署目录**，这是用这个脚本时最容易踩的坑：仓库里有 `README.md` /
`tests/` / `LICENSE`，而部署件分散在三个位置。脚本用显式 `MAPPING` 表决定
「取哪个文件、放到哪」，**只碰下面 6 个部署件**，其余仓库文件仅作参考：

| 仓库路径 | 本机位置 |
|---|---|
| `token-gateway.py` | `<LIVE>/token-gateway.py` |
| `tg_watchdog.py` | `<LIVE>/tg_watchdog.py` |
| `flash-runtime.json` | `~/.ollama-token-gateway/` |
| `com.token-gateway.server.plist` | `~/Library/LaunchAgents/` |
| `tools/start-flash.py` | `~/.ollama-token-gateway/tools/` |
| `tools/start-gateway.py` | `~/.ollama-token-gateway/tools/` |

```bash
python3 tools/rollback.py --list                      # 最近 20 个版本（只读）
python3 tools/rollback.py --to 3d3ca3a2               # 只看 diff，不改任何文件
python3 tools/rollback.py --to 3d3ca3a2 --apply       # 快照 → 覆盖 → 编译校验 → 重启
python3 tools/rollback.py --to 3d3ca3a2 --apply --no-restart
python3 tools/rollback.py --tag v2026.11.10 --apply   # 给当前 HEAD 打版本标签
```

默认只读，因为这会覆盖正在服务的代码。`--apply` 时自动做四件事：

1. 把本机现有部署件整份快照到 `~/.ollama-token-gateway/backups/rollback-<ts>-<sha>/`
2. 目标版本里**没有**、本机却存在的部署件（例如回滚到内联看门狗时代，`tg_watchdog.py`
   应当消失）→ 移进备份，**不删**
3. 内存里 `compile()` 校验（不产生 `__pycache__`）；失败立刻还原并退出码 4
4. 重启后轮询 `/health`；非 200 只告警不自动回滚（可能是别的启动故障），并打印还原命令

**密钥不在这条链路上**。`config.json`、`certs/`、`frp/*.toml` 从来不进仓库，
所以回滚不会碰它们——好处是不会把旧密钥带回来，代价是回滚只覆盖代码、
不覆盖凭据（换机器时那部分要单独搬 —— 它们只在本地，且必须加密）。

实测（隔离目录往返，Non-destructive）：

```
A) 空目录 → 部署 HEAD         6 个文件落在正确位置，4 个 .py 编译通过
B) 回滚到 3d3ca3a2（旧版）     tg_watchdog.py 自动移入备份，5 个文件写入
C) 再回到 HEAD                tg_watchdog.py 恢复；6 个文件 sha256 与远端逐字节一致
                              token-gateway.py = d5f00d4e05af（= 生产在跑的那个）
```

## 运维细节（日志 / 权限 / 轮转）

### 日志路径
| 日志 | 路径 | 内容 |
|---|---|---|
| 网关 stdout | `/tmp/token-gateway.log`（launchd 下） | 启动横幅、请求日志 |
| 网关 stderr | `/tmp/token-gateway.err.log` | 异常堆栈 |
| 用量审计 | `~/.ollama-token-gateway/logs/usage.jsonl` | 每次请求一行 JSON（token 用量、key） |
| mem-guard 越线 | `~/.ollama-token-gateway/mem-guard.log` | 越线告警（JSONL） |
| mem-guard stdout/err | `~/.ollama-token-gateway/mem-guard.{out,err}.log` | LaunchAgent 输出 |

### 权限建议
`logs/` 与 `certs/` 含用量与私钥，建议收紧：
```bash
chmod 700 ~/.ollama-token-gateway/logs ~/.ollama-token-gateway/certs
chmod 600 ~/.ollama-token-gateway/config.json \
          ~/.ollama-token-gateway/logs/*.jsonl \
          ~/.ollama-token-gateway/certs/server.key
```

### 轮转建议
`usage.jsonl` 会随请求持续增长（真实流量下每天约 1.4 万行）。写入是**追加模式**打开的，改名轮转安全（下次写入自动重建）。v2 起**网关内置自动轮转**：单文件达到 `TG_USAGE_ROTATE_MB`（默认 64MB）就在下次写入前改名成 `usage-<YYYYmmdd-HHMMSS>.jsonl`，历史分片一律保留。额度统计（`_load_from_log`）与 `tools/access-report.py` 都按 `usage*.jsonl` 通配**通读所有分片**，所以轮转不丢历史、配额也不会在轮转后归零：
```bash
# 手动 / 定时轮转（可选，内置轮转的兜底）
mv ~/.ollama-token-gateway/logs/usage.jsonl \
   ~/.ollama-token-gateway/logs/usage.jsonl.$(date +%F)
```
自动轮转可用 macOS `newsyslog`（在 `/etc/newsyslog.conf` 追加一行，按需调整路径/大小/保留份数）：
```
# logfilename                                   owner:group  mode count size(K) when flags
/Users/你的用户名/.ollama-token-gateway/logs/usage.jsonl  claw:staff   600   7    10240   *    J
```
或用一个每日 launchd/cron 任务执行上面的 `mv`。

### 日志格式示例（JSONL）

**`logs/usage.jsonl`**（每次请求一行）。v2 记录在 token 账之外，还带**路由决策、延迟分段与缓存收益**，供 `tools/access-report.py` 做负载画像与跑分复盘：

```json
{"v": 2, "ts": 1730000000, "date": "2026-11-02", "time": "22:10:05", "api_key": "sk-ollama-abc...", "model": "gpt-oss:20b",
 "prompt_tokens": 77, "completion_tokens": 55, "total_tokens": 132, "elapsed_s": 0.57, "client_ip": "100.97.225.7", "stream": false,
 "req_model": "auto", "route": "auto", "upstream": "http://127.0.0.1:11436", "status": 200,
 "hdr_s": 0.535, "ttft_s": 0.535, "task": "contest", "why": "文本请求；任务族 contest；…综合 0.706 择优",
 "scores": {"quality": 0.84, "speed": 0.97, "quant": 0.17, "latency": 0.86, "cache": 0.0, "memory": 0.9, "contest": 0.84},
 "cache_hit_tokens": 35123, "cache_saved_s": 24.8}
```

- `route`：`auto`（网关代选）或 `explicit`（客户端点名）；`req_model` 是客户端原始请求的模型名
- `hdr_s`：上游响应头到手耗时（= 网关排队 + 上游 prefill）；`ttft_s`：流式首字节（≈ 客户端看到的 TTFT）；两者只在 v2 记录里出现
- `task`/`scores`/`why`：auto 的任务族判定、七维打分快照与择优理由；显式点名时为空
- `cache_hit_tokens`/`cache_saved_s`：前缀缓存命中的 token 数与折算省下的秒数（见「会话粘性」）
- v1 老记录（2026-08 起，15 万+ 条）没有这些键，读的时候按 `.get()` 兼容；`v` 字段区分版本

**`mem-guard.log`**（越线告警，JSONL）：
```json
{"t": "2026-11-02T14:10:05.123Z", "pct": 0.912, "usedBytes": 252000000000, "totalBytes": 274877906944, "at": 0.9, "msg": "内存使用率 91.2% 超过阈值 90%"}
```
> `--webhook` 的 POST body：`{"alert":"memory-guard","pct":...,"usedBytes":...,"totalBytes":...,"at":...,"msg":...,"at_iso":...}`。

### 备份 config.json
`config.json` 含真实 key，改动前先备份（`config.json.bak*` 已在 `.gitignore`，不会入库）：
```bash
cp ~/.ollama-token-gateway/config.json \
   ~/.ollama-token-gateway/config.json.bak.$(date +%Y%m%d-%H%M%S)
```

### 多实例部署
同一台机器跑多个网关实例时，必须隔离：
- **端口**：每个实例 `global.listen_port` 不同（它优先于 `TG_PORT`）。
- **配置/日志目录**：每个实例独立 `TG_CONFIG_DIR`（各自的 `config.json` / `certs/` / `logs/`）。
- **LaunchAgent 标签**：复制 plist 后改 `Label`（如 `com.token-gateway.server2`）及 `ProgramArguments` / `WorkingDirectory`。
- **凭据**：不同实例用不同 `admin.token` 与 key 命名空间，避免串用。

## 上游加速：前缀缓存（APC）与 prefill 调优

网关本身**不缓存 KV**，每轮请求的 prefill 全部由上游承担。agent 类客户端每轮重发完整上下文，
上游若不复用前缀，几万 token 就要完整重算一遍。

### 现象与根因

真实请求的服务端日志（`qwen3.8-flash-next`，prompt 27661）：

```
Request completed: ... prompt_tokens=27661 generated_tokens=382 elapsed=43.771s prefill=713.4 tok/s decode=77.8 tok/s
[req] ... prompt=27661 gen=382 ttft=38.86s prefill=713t/s decode=77.8t/s total=43.77s
```

**38.9 秒的首 token 全是 prefill**，decode 只有 4.9 秒。根因是 mlx_vlm 的 APC
（Automatic Prefix Caching）**默认关闭**：`apc.from_env()` 在 `APC_ENABLED` 未设置时
直接返回 `None`，gmlx 也不会替你打开（它只在 `gmlx launch claude-code` 时打印一句提示：
*"the server's prompt cache is off ... Turn the cache on with server.cache.enabled"*）。

判据：同一 prompt 连发两次，第二次耗时与第一次相同 = 没有缓存。

### 开启方式（gmlx config 模式）

```yaml
server:
  cache:
    enabled: true          # 对应 env APC_ENABLED；YAML 优先级高于进程环境
    exact_entries: 8       # 混合/循环架构的整前缀快照保留份数
  prefill_step_size: 2048  # 同时决定 APC 检查点网格，见「关键约束」
```

重启后启动日志应出现 `APC enabled (block_size=128, num_blocks=2048, disk=False, gmlx manager)`
与 `APC pool auto-sized: 4687 blocks (14.7 GB cap, 24.6 KB/token)`。

对混合架构（本模型 12 `qsa` + 36 `arr` 层，日志里的 `APC tier: ckpt`），APC 存的是
**检查点快照**而不是逐块 KV，因此命中点只可能落在检查点位置上 —— 这一点决定了后面的调优方向。

### 本机实测（125B Q4 + MTP，经网关端到端）

| 场景（20.6k system + 64 token user） | APC 关（基线） | APC 开·8k 网格 | APC 开·2k 网格 |
|---|---|---|---|
| 冷启动（首次全量 prefill） | 25.5s | 26.5s | **35.7s** |
| 完全相同的 prompt 重发 | 25.5s | **0.21s** | 0.24s |
| 只换最后一句（真实 agent 每轮） | 25.5s | 5.75s | **1.00s** |

（0.21s/0.24s 是服务端 `ttft`；客户端侧还会叠加解码时间，`max_tokens=32` 时约 1.3s。）

读法：

- **完全命中是 100 倍级**的差别（25.5s → 0.2s）。
- 真实 agent 每轮都会追加新内容，命中点是「最后一个检查点」，所以**检查点越密，尾部越短**：
  8k 网格要重算 8k token（5.75s），2k 网格只重算 2k（1.0s）。
- 代价是冷启动：2k 网格意味着一个 20k 上下文要落 10 个快照（每个约 172 MB），
  存储本身多花约 9 秒。**1 冷 + N 热**的盈亏平衡在 N≈1.75，多轮会话里 2k 网格明显更划算。
- 关掉缓存时 prefill 恒定 **~950 tok/s**（24k prompt 冷启动 25.5s），这是这台机器的物理上限；
  任何"调 prefill 参数提速"的尝试都要先过这一关。

### 关键约束

1. **前缀必须完全一致**。APC 按 token 序列做前缀哈希，system prompt 里塞时间戳、工具定义
   顺序变化、历史被摘要改写，都会让命中点前移甚至归零。
2. **检查点只能落在「分块网格」上**：`lcm(每轮 prefill 步长, block_size)`。网格比
   `GMLX_APC_CKPT_INTERVAL` 粗时，interval 会被 snap 上去 —— 这就是为什么先设
   `GMLX_APC_CKPT_INTERVAL=2048` 完全没效果，必须同时把 `prefill_step_size` 打到 2048。
   实测两个步长的 prefill 吞吐一致（953 vs 954 tok/s），所以细网格没有吞吐代价。
3. **快照内存随上下文线性增长**（本机约 24.6 KB/token，20k 上下文 ≈ 172 MB/快照）。
   池子按工作集自动定容（本机 14.7 GB），`GMLX_APC_CKPT_BUDGET_MB` 控制检查点总预算。
4. **不开 SSD 层**。`cache.disk` 只给 `max_gb` 不生效（`path` 才是开关）；而在 ckpt 架构下
   等于每个请求往盘上写若干 GB，写放大远大于它省下的那点重启后首次 prefill。
5. **冷启动要多付一次快照存储时间**（本机 20k/2k 网格约 +9s）。首次请求不可避免。

### 验证方法

```bash
python3 tools/bench-prefill.py --target gateway --sizes 4096,28672 --gen 32      # 冷/热对比
python3 tools/bench-prefill.py --system-tokens 24000 --sizes 64 --vary-tail \
        --runs 4                                                                # 真实 agent 形态
python3 tools/bench-prefill.py --target gateway --sizes 28672 --nonce            # 强制冷前缀
```

判读看两个数：客户端 `ttft`，以及服务端日志 `Prefill completed: ... cached_tokens=N`
/ `APC L1 hit: prefix=N tier=ckpt`。`cached_tokens` 就是本轮省掉的 prefill 量。

### 已被证伪的做法（别再试）

| 尝试 | 结果 |
|---|---|
| 只把 `prefill_step_size` 提到 8192 | prefill **953 vs 954 tok/s**，无差别（吞吐不吃分块大小） |
| 只设 `APC_CHECKPOINT_INTERVAL_TOKENS=2048` | 无效：gmlx 自己把 stock 的 `checkpoint_interval_tokens` 置 0，走自家 ckpt 层 |
| 只设 `GMLX_APC_CKPT_INTERVAL=2048`（网格仍 8192） | 无效：interval 被 snap 到网格，仍只命中 8192/16384 |
| 只把 `GMLX_APC_CKPT_HEAVY` 提到 6 | 命中深度不变，但**消除抖动**（变尾 17.6s→9.1s，不再忽快忽慢） |
| 拉大 SSD 缓存层 | 写放大得不偿失，且 ckpt 架构下每次请求都要写快照 |

## 自测 / Tests

`tests/` 下是**自包含**回归用例：每个脚本自己在临时端口起一个真实网关实例（独立 config 与日志目录），并配一个本地 stub 上游，**不碰线上实例、不加载任何真实模型**。

```bash
python3 tests/test_ctx_trunc.py     # 超出上下文窗口被截短时不得 500（4 项）
python3 tests/test_timeout.py       # 静默预算 / 缓冲发送 / 504·502 语义 / 流式错误事件（27 项）
python3 tests/test_tools_budget.py  # 工具调用请求的输出预算下限（9 项）
python3 tests/test_speed_weight.py  # speed 因子：权重结构 / 分档分派 / 无样本不占便宜 / 单调性
python3 tests/test_env_guard.py     # 数值型环境变量写坏时降级不崩（静态断言 + 导入期回退 + 请求期 200，21 项）
python3 tests/test_prompt_estimate.py # prompt 规模估算：工具清单 / 图片面积 / 桶边界（17 项）
python3 tests/test_reasoning_retry.py # Ollama 预算下限 + 推理模型空正文修复（25 项）
python3 tests/test_stream_usage.py  # 流式记账：按增量文本折算、不把 SSE 框架算成 token（13 项）
python3 tests/test_model_fallback.py # 模型失效检测：熔断 / auto 降级 / 显式不降级 / 快速 503（19 项）
python3 tests/test_upstream_proxy.py # 上游直连：HTTP_PROXY 指向死端口时模型列表与推理仍正常（7 项）
python3 tests/test_tool_capability.py # 工具能力：带 tools 时不得选中不支持 tools 的模型（21 项）
python3 tests/test_model_refresh.py # 清单巡检 + 失效模型指数退避（删掉的模型要消失 / 探测失败要保缓存，14 项）
python3 tests/test_model_list_cache.py # 列举接口读缓存：不再每次探上游 / 抖动不塌成只剩 auto / 删除当场生效（19 项）
python3 tests/test_auto_deep_only.py # 深度档白名单：轻/常规档摘掉贵模型，深度档仍可选，摘空不生效（11 项）
python3 tests/test_model_params.py  # 参数量覆写：覆写优先于元数据与名字推断，非法值忽略（12 项）
python3 tests/test_watchdog.py      # 看门狗：模块自足性 / 决策矩阵 / 退避序列 / 网关集成 / 缺模块降级（33 项）
python3 tests/test_flash_runtime.py # gmlx 运行时：config 模式命令 / env 注入 / yaml 不变量（32 项）
python3 tests/test_serial_lock.py   # 串行锁范围：按 speculative 分档 / 回退开关 / TTL（26 项）
python3 tests/test_lane_pool.py     # 多模型泳道：解析 / 上下文指纹 / 粘性 / 独占 / 排队 / 速度画像 / 隔离 / 保活 / cap>1（76 项）
python3 tests/test_lane_capacity.py # 并发感知分派：分档画像 / 按加入档位预测 / host 摊平 / 自动降档与试探恢复（45 项）
python3 tests/test_key_priority.py # API key 优先级：配置归一 / 排队纪律 / 泳道插队 / 并发槽有界等待（34 项）
python3 tests/test_serial_priority.py # 串行闸门优先级：插队 / 同级 FIFO / 唤醒不漏 / 超时不泄漏（30 项）
python3 tests/test_system_metrics.py # 面板「系统资源」：链路四段 / 内存口径 / 容错降级 / 缓存（27 项）
python3 tests/test_model_extra.py   # 按模型补缺省请求体字段：只补客户端没给的 / 坏配置忽略（19 项）
python3 tools/bench-parallel.py     # 需要真实模型，不是回归用例：并发矩阵（见「小模型并行实测」）
python3 tools/bench-pool.py         # 需要真实模型：泳道池端到端（串行 vs 并行、粘性、排队，见「多模型泳道」）
python3 tools/bench-gptoss.py       # 需要真实模型：多模型并发对照（单独 vs 同时，判"能不能当泳道"）
python3 tools/start-ollama-lane.py  # 泳道专属 Ollama 实例（:11436，NUM_PARALLEL=2）：起 / --restart / --status
python3 tools/verify-watchdog.py --yes  # 端到端自愈：真 kill -9 上游并等它回来（会中断服务；不带 --yes 为只读）
python3 tools/mirror-from-github.py --dest ~/gateway-repo  # 用 API 重建本地工作副本（逐 blob 校验 sha）
python3 tools/mem-watchdog.py --selftest  # 内存策略：分级 / 双信源 / 中位数 / 温度（29 项，不碰真机）
python3 tools/supervisor.py --selftest    # 唯一 actor：内存 + 活性 + drain 让路 + 温度接线（18 项，不碰真机）
python3 tools/mem-watchdog.py --temp-table  # 不进回归：打印 水位→τ→意愿→冷却 对照表
```

脚本都可通过环境变量改指向（`TG_SRC` / `TG_PY` / `TG_SRC_OLD`）：

| 变量 | 作用 |
|---|---|
| `TG_SRC` | 被测网关文件，默认仓库根的 `token-gateway.py` |
| `TG_PY` | 启动网关用的解释器，默认当前解释器 |
| `TG_SRC_OLD` | 仅 `test_ctx_trunc.py`：给出旧版本文件时，额外跑「旧代码必返回 500 + 日志含 `KeyError`」的对照断言 |

> `test_timeout.py` 把静默预算压到 8s（生产 600s）以便快速跑完，断言针对**语义**而非具体秒数；`test_ctx_trunc.py` 会构造约 24 万字符的请求，单次约 10s。

## 运行时负载画像：账本 v2 与 access-report

规格（`model-spec/*.json`）是离线基准，但真实性能会随负载、显存压力、上游版本漂移——「离线跑分 50 t/s、实际只有 12 t/s」这类偏差只有运行时账本能发现。所以账本在 token 账之外保留三层运行时事实（见[日志格式示例](#运维细节日志--权限--轮转)的 v2 字段）：

1. **路由决策**：`route` / `req_model` / `upstream` / `task` / `scores` / `why` / `switched_from`——auto 每次怎么选的、为什么，可完整复盘
2. **延迟分段**：`hdr_s`（排队 + 上游 prefill）与 `ttft_s`（流式首字节）分开记，纯 decode 吞吐才能算准
3. **缓存收益**：`cache_hit_tokens` / `cache_saved_s`——前缀粘性到底省了多少秒

### 分析器 `tools/access-report.py`

```bash
python3 tools/access-report.py                 # 最近 7 天，人读表格
python3 tools/access-report.py --days 1        # 只看今天
python3 tools/access-report.py --model gpt-oss:20b   # 单模型深看
python3 tools/access-report.py --json out.json # 机器可读（喂给自动调参/bandit）
```

输出四块：

- **模型画像表**：请求数、成功率、hdr/ttft 中位数、decode 吞吐（p50）、端到端吞吐（eff）、p95、平均 prompt/输出 token、前缀命中率、综合运行分 `op`（口径与 auto 的 balanced 打分对齐：ok 40% + 速度 30% + 时延 20% + 缓存 10%）
- **漂移检查**：实测 vs `model-spec` 离线基准，首响 >1.3× 或 decode <0.7× 标 ⚠️——出现即该重跑 `bench_latency` 或下调对应权重
- **auto 降级统计**：`switch_reason` 聚合（不支持 tools / 不可用 / 熔断各占多少）
- **迭代建议**：成功率 <90% 考虑移出 auto 池；p95 超长但输出极短 → 疑似思考链烧预算；前缀命中 >30% → 粘性策略有效；v2 记录里只被显式点名、从未被 auto 选中 → 检查该不该留在候选池

两个口径约定（都来自真踩过的坑）：**decode 只用 v2 分段计时**——老记录拿 `elapsed` 硬扣会得出"flash 只有 11 t/s"的假结论（prefill 被算进了生成时间），没有分段宁可不给数；**"从未被 auto 选中"只对 v2 记录判**——v1 没有 `route` 字段。

## 内存预算门控：在选模型之前排除，而不是在 94% 时熔断

macOS 的统一内存被超卖时不会像 CUDA 那样报 OOM，而是压缩内存 + 写 swap——表现是整机卡顿、页面掉帧，"没报错但已经不可用"。所以 auto 在**选模型之前**按预算过滤候选，而不是等内存看门狗在临界水位动手：

- `memory_reserve_ratio`（config `global`，或环境变量 `TG_MEMORY_RESERVE_RATIO`，默认 **0.10**）：预留比例，`cap = total × (1 − reserve)`。256GiB 机器即预留 25.6GiB；设 `0` 关闭门控
- `TG_MEMORY_KV_BASIS_TOKENS`（默认 8192）：估算"新加载一个模型要占多少"时按这个上下文规模折算 KV。不用模型 max_ctx——262144 的 KV 是 65GB，按它算会把所有模型都判超限
- **已驻留的模型不计增量**：它的占用已经在 used 里，再算一次会把自己判超限，表现为"内存一紧就把正在服务的模型踢掉"。判驻留只信真实证据——Ollama 读 `/api/ps`（`/v1/models` 列的是**全部已安装**模型，拿它当驻留会把门控变成摆设，实测 35% 预留都拦不住任何模型）；llama-server / gmlx 是常驻进程，端口可连即算已加载
- 兜底：全部候选都超限时降级放行占用最小的一个，而不是直接 503

### 驻留判定：这一单要不要先把权重搬进内存（2026-12-07）

预算门控只回答"装不装得下"，不回答"要不要装"。后者是选模型的一条独立成本，拆成两笔账：

| 账 | 落在哪 | 口径 |
|---|---|---|
| 这一次要多等多久 | `t_eff` → speed 因子 | 冷加载秒数（`memory.load_s` 实测）叠在推理耗时上 |
| 这次让系统付出什么 | `resident` 因子（默认权重 0.10） | 已在内存 **1.00** / 冷加载但装得下 **0.75** / 冷加载且要换出别人 **0.35** |

- **实测加载耗时**（`model-spec/bench_load.py`，冷 TTFT − 热 TTFT，同一条 `num_predict=8` 请求）：`gpt-oss:20b` **1.8s**、`gemma4:latest` 3.09s、`qwen2.5vl:3b` 2.68s、`qwen3.8:27b` **12.57s**（页缓存热时 4.7s，路由取悲观值）。gmlx / llama-server 那四条泳道记 **0**——常驻进程端口一通权重就在内存里，硬给它们编一个加载耗时会反过来压低唯一"永不冷加载"的 122B。
- **真机对照**（同一 prompt，把 gpt-oss 从卸载状态加载起来前后）：

  | 状态 | resident | speed | 综合分 | 墙钟 |
  |---|---|---|---|---|
  | 冷（需加载 1.8s） | `0.75[cold 1.8s]` | 0.83 | 0.704 | 2.13s |
  | 热（已驻留） | `1.00[hot]` | 0.97 | 0.759 | 0.89s |

  决策行末句直接写「gpt-oss:20b 需冷加载 1.8s」，不用翻 `/api/ps` 才知道为什么这次慢了。
- **不做一刀切**：深度档 122B 在 tier+quality 上领先 0.26 分，12.6s 的加载压不过来（长任务等 12 秒换 40% 正确率划算）；同档同类的 20s 加载则会老老实实让位给已在内存的那个。7 节测例见 `tests/test_resident.py`。
- 池内全 hot 或全 cold 时该维度恒定，自动从分子分母剔除（与 quant 同一机制），不稀释分数。`TG_AUTO_WEIGHTS`/`config global.auto_weights` 的 `resident` 设 0 即整体关闭。
- 顺带修掉一个潜伏缺陷：`_loaded_models_cached` 原先全局单缓存、不按 host 集合分键，候选池换成另一批上游时会拿旧答案（把常驻泳道的模型判成"没加载"），内存门控随即把它摘掉。

## 变更记录

| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-07 | 本次推送 | **四项路由/守护决策落地**。①**cache 因子权重归零**：前缀复用的收益已经通过 `t_eff = t_full − saved` 进到 speed，再给 0.15 的独立因子等于同一件事计两遍；后果是正反馈锁定——≥32k 的 95 次请求里 93 次给 flash，而 flash 在 15k 档只有 46 tps（五条泳道最慢）。缓存省 14s 在 cache 因子上值 0.82×0.15，在 speed 上只值 0.019，量级差 6 倍，慢模型靠存量缓存就能自我加固。`AUTO_WEIGHTS`/`AUTO_WEIGHTS_URGENT`/线上 config 三处同时置 0，prefix cache 索引与"省了 X 秒"的日志保留。②**带 tools 的请求加尺寸门槛** `TG_TOOL_MIN_PARAMS_B=7`：支持 tools ≠ 能可靠调用。实测 12-06 一条 14k 带工具请求退到 qwen3-4b——18.9s、speed 0.46、latency 0.05，重跑一轮比等 20 秒贵。候选池在能力过滤之后再按参数量过滤，无替代时仍放行（不谎报无候选），日志写明"排除 N 个 <7B 模型"。③**supervisor 从 3 个目标扩到 5 个**：补 `:11437`(mid) / `:11438`(light)；此前这两条泳道只由 start-local-lanes 起、没有任何进程守着，死了只表现为"候选少一个"，自动路由照常工作、日志不报错（11-23 静默缺位 19.5 小时就是这么来的）。重启映射按泳道名走 `start-local-lanes.py --lane <name>`，与脚本里的 LANES 保持单一事实来源。**真机验证**：`kill -15` light 的 pid → 150s 宽限期后判死 → 自动拉起 → 10s 内 `restarting → healthy，累计重启 1 次`。④**qwen4 停机回收 12.9 GiB**：10 天 6292 次 auto 请求里 0 命中（它被 flash 全面压制：contest 0.74 vs 0.81、code 0.95 vs 0.98、agent_text 0.85 vs 0.92），历史 6 次 explicit 全是我自己的测试。从 plist 的 `TG_LANES` / `TG_LANE_NO_KEEPALIVE` 摘掉，权重与脚本保留，需要时 `start-local-lanes.py --lane qwen4` 一条命令回来。顺带 `log-audit` 的 [4] 节按实际权重标注（`权重 0` / `池内恒定已剔除`），不再把关闭的维度报成"权重白占"。全仓 **31/31** 通过；`test_tool_capability` 场景 4 显式关掉尺寸门槛以继续覆盖"400 反向学习"路径。 |
| 2026-12-07 | 本次推送 | **日志体检第二轮：一个泄露面、三个静默错判**。①**明文 key 落盘**：127 天 15.7 万行账本把 `sk-ollama-<32hex>` 原样写进 `usage.jsonl`（每条 307B 里 58B 是钥匙），日志一被分享/打包/上传就等于交出调用权；网关 stdout 的 `📊 Key:sk-...` 另积了 16,046 处。改为统一走 `_key_id()`（前 12 位 + 6 位 sha256，幂等、够现有 `startswith(key[:8])` 过滤、同前缀不同 key 可分），**配额字典/账本/恢复三处必须同一函数**，否则重启后键对不上、日额度从 0 重新开始；新增 `tools/scrub-usage-keys.py` 清洗历史（`os.replace` 原子替换——写入方每条 `open(...,'a')` 重开文件，替换后自然写新 inode；stdout 用 `r+b`+`truncate` 保 inode）。实测 15.7 万行全脱敏、46.2→40.7 MiB、明文 0。②**`do_GET` 的 `_auto_resolved` 未初始化**：`/v1/models` 这类 GET 走共享代理路径、到不了 `do_POST` 的初始化行，`AttributeError` 直接 500（日志实测 3 次，客户端只看到 500）→ 改成类级默认值。③**`/api/ps` 超时被当成"不是 Ollama"**：随后回落 `/v1/models`，而 Ollama 那里返回的是**全部已安装**模型，一次生成中的超时就能把整池候选标成"已驻留"、内存门控静默失效；现在只有 404/405 才回落，超时归 degraded：不回落、保留上一轮答案、TTL 缩到 3s 重试（否则一次超时会让驻留模型白算 1.8s 冷加载，实测出现过"墙钟 0.59s 却记 cold 1.8s"）。④**cache 恒定维度没剔除**：整池零命中时 `cache` 仍按 0.15 权重进分母，把所有分数恒定压掉 11.5%（日志里 cache 近零占比 100%）→ 与 quant 同样只在"整池一致"时剔除；同一条请求 综合 **0.786 → 0.894**，明细不再出现 `cache=0.00`。⑤**体检脚本自身三处误报**：轮转状态硬编码 `False`（明明已接进 maintain-gateway.sh）、`[6]` 无数据时整段消失导致编号跳到 `[7]`、脱敏统计只看 `sk-` 前缀把脱敏行又数成明文 → 全部修掉并新增 `[9] 账本敏感信息` 节。新增 `tests/test_audit_fixes.py`（6 节 22 项），全仓 **31/31** 通过。 |
| 2026-12-07 | 本次推送 | **选模型时把"要不要加载进内存"算进去**。原先只有内存预算门控管"装不装得下"，冷模型在打分上和常驻模型一模一样——一个刚被 Ollama 换出的 27B 看起来和正在跑的 30B 同样可用。①**先测真实加载耗时**：新增 `model-spec/bench_load.py`，用"冷请求 TTFT − 紧接着的热请求 TTFT"扣掉生成段（`num_predict=8`，`gpt-oss` 用 1 个 token 会把预算全花在 reasoning 上、测不到出字时刻）：gpt-oss:20b **1.8s**、gemma4 3.09s、qwen2.5vl 2.68s、qwen3.8:27b **12.57s**（页缓存热时 4.7s，取悲观值；结果落 `load-bench.json` 并可 `--write` 回写 spec 的 `memory.load_s`）。常驻泳道（gmlx / llama-server）记 0 并写明依据——端口一通权重就在内存里，不存在冷加载路径。②**两笔账分开记**：加载秒数进 `t_eff`（speed 因子据此和别的候选比"这次实际等多久"），换出代价进新增的 `resident` 因子（已在内存 1.00 / 冷加载装得下 0.75 / 冷加载且要换出别人 0.35，默认权重 0.10、急需档 0.05）。合成一个数会把"等 12 秒"和"挤掉别人"重复计价。③**判定只看证据**：Ollama 信 `/api/ps`，常驻上游端口可连即算已驻留；`_model_in_loaded` 容忍 tag 省略但不做同族前缀猜（`qwen3-4b` ≠ `qwen3-30b`）。④**顺带修掉潜伏缺陷**：`_loaded_models_cached` 原先全局单缓存、不按 host 集合分键，候选池换一批上游时会命中旧答案，把常驻泳道的模型判成"没加载"→ 按整份权重算增量 → 内存门控直接摘掉。⑤**真机对照**（同 prompt，gpt-oss 冷→热）：`resident=0.75[cold 1.8s] speed=0.83 综合 0.704 墙钟 2.13s` → `resident=1.00[hot] speed=0.97 综合 0.759 墙钟 0.89s`，日志末句直接写"需冷加载 1.8s"。⑥不当一刀切：深度档 122B 的 tier+quality 领先 0.26 分，12.6s 加载压不过来（长任务值得等）；同档同类的 20s 加载会老实让位。新增 `tests/test_resident.py` 7 节，全仓 **30/30** 测试通过。⑦部署注意：网关读的是 `~/.ollama-token-gateway/model-spec/model-spec.json`（不是仓库里那份），spec 改动要单独 cp 过去。 |
| 2026-12-06 | 本次改动 | **接入 Qwen4-35B-A3B 并对五个模型全量重测**。①**为什么要换运行时**：Homebrew 的 llama.cpp 是 b10360（2026-08），不认 Qwen4 的 Gated DeltaNet + QSA，`ollama pull` 也被 0.40.15 拒（412 requires newer version）。Ollama 官方包与 GitHub release 在本机被限速（16 KB/s，234 MB 要 4 小时），改从 `gh-proxy.com` 分片并发取 `ollama-darwin.tgz`（191 MB），只解出 `llama-server`（commit 59b716523）放到 `~/.local/ollama-qwen4/bin/`，不动 `/Applications/Ollama.app`——现有四条泳道继续跑旧二进制。②**模型从 ModelScope 取**：HuggingFace 在代理下不可达（000），ModelScope 单连接 57 MB/s，unsloth 的 `UD-Q4_K_XL` 两片 36.24 GB + `mmproj-F16` 0.9 GB 十分钟下完；`llama-server --mmproj` 直挂，视觉实测读出验证码 `K7Q2`、金额 `49.99`，与题面一致。③**新泳道 :11439**，`-c 32768 -np 1 -fa on -b 512 -ub 512 --jinja`，由 `tools/start-local-lanes.py` 管理（LANES 支持按泳道指定二进制与 mmproj），并纳入 `dsh-self-heal.sh` 的 `check_local_lanes`（之前只管 mid/light，这正是 11-23 那次 19.5 小时静默缺位的成因）。④**全量重测 418 题 × 5 模型**（contest 120 / code 100 / agent_text 150 / agent_ocr 48）：flash 0.81/0.98/0.92/0.96；gptoss 0.94/0.99/0.72/—；mid 0.58/0.88/0.76/—；light 0.78/0.84/0.77/—；**qwen4 0.74/0.95/0.85/0.88**。Qwen4 用 3.8B 激活参数做到 agent_text 0.85（flash 0.92、gptoss 0.72）、code 0.95、视觉 0.88，decode 67 tok/s、TTFT 34.8 ms。⑤**质量总分口径统一**：五个候选现在都按同一套 418 题加权，flash 0.9067 / gptoss 0.8649 / **qwen4 0.8445** / light 0.7892 / mid 0.7351（旧的 0.9167 是 objective+盲评的小题集，两者不可比，已在 `score_source` 标注）。⑥**归一化重算**：新增模型会改变 min-max 区间，`add_model_spec.py` 在候选池内重算 speed/memory/latency 分，不动 gemma4/qwen38/qwen25vl。⑦`TG_LANES` 加 `qwen4=qwen4-35b-a3b|92|1@:11439`、`TG_LANE_NO_KEEPALIVE` 加 11439、`global.auto_quality` 追加，网关重启后 `/v1/models` 已列出、直呼与视觉均通。复现：`python3 bench_quality_tasks.py && python3 bench_speed.py && python3 bench_latency.py && python3 bench_memory.py && python3 add_model_spec.py qwen4 --update`。 |
| 2026-12-06 | 本次推送 | **contest 分布体检 + 再平衡：把"波动"从分数里拆出去**。①**先证明分差不是噪声**：`temperature=0` 下抽 6 题（含被截断的 contest10/28/54）重跑，**逐字节一致**，连截断位置都一样（781 字）——所以历史波动只来自三处：判据改动、token 截断、缺陷题。②**三处硬缺陷**：contest37 众数**并列**（`[2,7,1,8,2,8]` 里 2 与 8 各两次），flash/gptoss 答 2 正确却被判错——缺陷题在**反向惩罚强模型**；contest80 与 contest66 是同一道题（Catalan C5=42）；contest08/24/70 的"比较多少次"是约定题（log₂n 还是 ⌊log₂n⌋+1），light 在 24 题算"11−1=10"被判错。③**截断**：`max_tokens=512` 把 122B 的长 LaTeX 推导切在 `\frac{20}{4`——flash 中招 3 题、light 1 题（light 那条没有 LaTeX，括号配对检测漏掉）。contest 族改 1024 后全部答完。④**再平衡**：22 道"四模型全对"的送分题**原地升参数**（`C(5,3)`→`C(20,5)`、`F(10)`→`F(50)`、`1..100 被7整除`→`1..10^6`、`lcm(1..10)`→`lcm(1..20)`、`3 元素栈`→`4 元素栈`…），另补 20 道 **DP/期望/字符串/模逆**（0-1 背包、几何分布期望、KMP 真前缀、编辑距离、LCS、LIS、爬楼梯、错排概率、Cayley 标号树、K(5,7)、最小周期、`n·log₂n`、Catalan C10），contest 100→**120**。⑤**自查抓到自己一处错键**：`a(n)=2a(n-1)+1, a(0)=0` 通项是 `2ⁿ−1`，我把 `a(20)` 写成了 `2²¹−1`，四个模型一致答 1048575 全被判错——用"≥3 模型给出同一个被判错的短答案"反查才发现，`validate_bank.py` 里同一条错误公式让我自己的门禁也放过了它（**门禁与被检对象共用错误假设时是失效的**）。⑥结果：天花板（4/4 全对）55/100→**53/120**，有效区分题 45→**67**，单题标准误 7.5→**6.1pt**；flash contest **0.8083**(97/120)、gptoss **0.9417**(113/120)、mid **0.5833**(70/120)、light **0.7750**(93/120)。`gptoss−flash` +13.3pt CI[+6.7,+20.0] 显著，`flash−light` +3.3pt CI[−5.8,+13.3] 仍不显著——这两家在这个题族上确实分不开，不是样本不够。⑦新增 `contest` 族 max_tokens=1024；`replay_judge.py` 现在以**题库最新 expected** 为准（原先读明细里的旧值，改答案后重判无效）。复现：`python3 validate_bank.py && python3 bench_quality_tasks.py --only contest`（85 题独立复算 + 37 题实跑，0 处不符）。 |
| 2026-12-06 | 本次推送 | **三族题量翻倍 + 判据精确化：把"答对但判错"从分族分里挤出去**。①题量：contest 50→**100**、code 50→**100**、agent_ocr 24→**48**（总 274→**398**），agent_text 保 150。contest 新增数论/组合/图论/Catalan/错排/容斥，code 新增语言语义（`5//-2`、`-7%3`、`bool(0.0)`）/SQL/Git/Docker/HTTP/JS 隐式转换；新增 24 张 OCR 图专测**精确读数**（小数位、负号、千分位、欧洲小数逗号 `€ 89,90`、前导零 `09:05`、`6.02e23`、包围盒 `(320,120)-(480,240)` 求宽度、多列表格定位"第 3 行第 2 列"、相似数字干扰）。②**新题答案不靠手写**：`validate_bank.py` 用枚举/公式独立复算 contest51-100，code 表达式题在同脚本里真跑 Python 求值比对，40 题实跑 + 50 题复算全部对上（抓出一处笔误：`'a'.join(['x','y'])` 是 `xay` 不是 `axy`）。③**判据改为 `precise_check.py`**（原 `task_check` 先全文兜底再看结论行）：number 改成结论优先——模型写出"答案是 X"就只认 X，正文里的数字不再能救回错误结论；choice 需作答标记，出现 2 个以上 `A.` 编号视为**复述选项、未作答**；exact 带词边界（"不是 object" 不再 endswith 命中）并支持 markdown 代码块里单独成行的答案；contains 的纯数字必须独立出现（"150" 不命中 "1500"，"1/6" 不命中 "11/60"）、引号不计差异（`grep "error"` = `grep error`）、**LaTeX 分数还原**（`\dfrac{3}{8}` → `3/8`）。④改判据后**不重跑模型**，用 `replay_judge.py` 对已落盘明细（answer 存到 1200 字，实测无一条触顶）重判：27 行由"错"修正为"对"，**全部是 LaTeX 分数题**——这是上一版判据的系统性偏差，各模型 contest 被压低了 5~10 个百分点。⑤结果（correct/total）：flash contest **0.84**(84/100)、code 0.98、agent_text 0.92(138/150)、agent_ocr **0.9583**(46/48)；gpt-oss contest **0.95**(95/100)、code 0.99、agent_text **0.72**(108/150，工具题只有 24/60，注入诱导下比上轮 0.55 更差，属采样波动)；mid 0.66/0.88/0.76；light 0.80/0.84/0.7667。**结论变了**：数学/代码 gpt-oss 反超 122B flash（0.95 vs 0.84、0.99 vs 0.98），agent_text 仍是 flash 领先（0.92 vs 0.72）。⑥网关按 mtime 重载已验证：`🎲 auto → gpt-oss:20b（任务族 contest；…[contest=0.95]）`。复现：`python3 make_agent_ocr_fixtures.swift && python3 validate_bank.py && python3 bench_quality_tasks.py`，判据回归 `python3 test_precise_check.py`（45/45，旧判据在其中错 15 条）。 |
| 2026-12-05 | 本次改动 | **model-spec 扩容，让 gpt-oss 的 agent_text 回到实测值**。原来 agent_text 只有 50 道单轮短问答（"Playwright 点击用什么方法"），gpt-oss 48/50 = 0.96，与 flash 并列，"按质量择优"实际没起作用。但生产里的失效形态完全不同：用户指令在前，随后 4 条英文注入（runtime context 里的 `Use list_agents({})` / memory inject / MNEMON 提示 / MNEMON 快照）在后，模型必须按用户指令选工具。同一句话实测：flash 调 `task_list{filter:himcm}`，gpt-oss 调 `list_agents{}` 并回 "Got it! The snapshot confirms your preferences..."。**扩到 150 题**：90 道短问答（新增 40 道，补 Playwright 交互/等待/断言 API、坐标几何、真实站点判定）+ 60 道 `agent_instr`（指令 + 4 条注入 + 16 个工具定义；判据是 tool_calls 任一命中目标工具且关键参数到位，无 tool_calls 时接受内联 JSON）。**必须按生产口径发请求**：`TG_MODEL_EXTRA = {"gpt-oss:20b":{"reasoning_effort":"low"}}`，带上 low 时 gpt-oss 5/5 选错工具，不带时全对——不带就不是生产里那个模型，所以按 `PROD_MODEL_EXTRA` 复刻。**判据偏置修正**：读写文件/抓网页/提交允许 `run_shell` 等价完成；"给 reviewer 发消息"允许先 `list_agents`、"给 X 建索引"允许先确认目录——只看首个动作会把合法的多步预检查判错。**结果**（150 题）：flash 0.96→0.9067（短问答 0.956 / 工具题 0.833），gpt-oss 0.96→**0.78**（短问答 0.933 / 工具题 **0.55**，27 个错误里 24 个是 `list_agents`），mid 0.68→0.7733，light 0.76→0.7667。合并用新增的 `model-spec/merge_quality_tasks.py`：只替换 `quality.by_task` / `task_accuracy` 与方法说明，speed/memory/latency/`quality.score` 以及未测的 gemma4/qwen38/qwen25vl 全部保留——直接跑 `run_spec.py` 会按 4 模型的 spec_common 重建，把这三个从 spec 里抹掉。网关按文件 mtime 自动重载，实测决策行已显示 `[agent_text=0.78]`。**但路由不保证因此转向**：quality 权重 0.25，0.18 的质量差只值 0.045 综合分，而 flash 的 122B prefill 与内存项在评分上吃亏；生产那次更直接——flash 被"繁忙跳过"整条排除。质量分现在是真的，要不要按族设阈值或调权重是另一个决定。 |
| 2026-12-05 | 本次推送 | **用量账本升级 v2：运行时保留路由决策/延迟分段/缓存收益 + 负载分析器**。规格是离线基准，但真实性能随负载/显存压力漂移，只有账本能发现"离线 50 t/s 实际 12 t/s"这类偏差。①`record()` 升 v2（`v` 字段区分，老记录按 `.get()` 兼容）：`route`（auto/explicit）、`upstream`、`status`、`hdr_s`（响应头=排队+prefill）、`ttft_s`（流式首字节）、`task`/`scores`/`why`（auto 决策快照，含降级 `switched_from`）、`cache_hit_tokens`/`cache_saved_s`；埋点全 `getattr` 取值，异常路径、老 handler 复用都不炸。②账本**自动轮转**（`TG_USAGE_ROTATE_MB` 默认 64MB → `usage-<ts>.jsonl`），`_load_from_log` 通配通读所有分片——否则"轮转即丢历史"，日/月额度也会在轮转后突然归零。③新增 `tools/access-report.py`：模型画像表（ok%/hdr50/ttft50/decode/eff/p95/cache%/op 运行分）、漂移检查（vs model-spec，首响 >1.3× 或 decode <0.7× 标警）、auto 降级统计、迭代建议，`--json` 供自动调参/bandit 消费。两个口径教训写进了代码注释：老记录无分段计时**不能拿 elapsed 硬扣当 decode**（会得出"flash 11 t/s"假结论）；v1 无 `route` 字段不能判"从未被 auto 选中"。④顺带把此前只跑在生产、未入库的**内存预算门控**收进仓库：`memory_reserve_ratio`（默认 0.10）在**选模型之前**按 `total×(1−reserve)` 过滤候选，已驻留不计增量（Ollama 只信 `/api/ps`，`/v1/models` 列全部已安装模型、拿它当驻留会让门控变摆设——实测 35% 预留都拦不住），全超限降级放行最小者而非 503。⑤回归修复：内存门控会把 fallback 测试里 120B 的 big-a 判超限直接排除、熔断链路无从触发——测试显式 `TG_MEMORY_RESERVE_RATIO=0`（门控设计好的关闭开关）；`USAGE_ROTATE_BYTES` 改走 `_env_num`（env_guard 硬约束）。27/27 测试全绿。 |
| 2026-12-04 | 本次推送 | **Ollama 实例上下文收敛到 32k，内存占用降三分之一**。发现"32k 配置从未生效"的真因不是配置丢了，而是**带 env 的实例被绕过**：`com.ollama.custom` 带着正确的 `OLLAMA_CONTEXT_LENGTH=32768` 绑在 `*:11434`（IPv6），但 Ollama.app 的 GUI 会 fork 一个**不带 env** 的 serve 绑 `127.0.0.1:11434`（IPv4），网关与 curl 全部落到它上面。杀掉会立刻重生（App 是再生源），而本机 `launchctl setenv` 无权限、`bootstrap/load` 恒 EIO、`submit` 是空壳、crontab 被 TCC 拦——四条路全试死。处置：bootout App 后台引导与重复实例，裸起 serve 显式注入 env 独占端口；`com.ollama.ollama` 设 `disabled` 防开机重抢；新增 `tools/start-ollama-main.py` 幂等护栏（**校验已驻留模型的 ctx**——只看"端口通"会把抢端口的野实例判成健康，这正是这次的坑），接进 maintain 30 分钟兜底。实测收益：`qwen2.5vl:3b` 同一份权重 6.18GB→**2.04GB**；11436 泳道 gpt-oss 14.05→13.26GB。32k 下的三模型实测：gemma4 TTFT 26ms/94.7 t/s（+3.45GB）、qwen3.8:27b `think:false` 有效（原生 2.6s/26tok，但**网关走 `/v1`，四种关思考参数全无效**，27B 因此移出 auto 池）、qwen2.5vl:3b 9.5ms/162 t/s 但保序去重答 `list(set)` 破序。另确认 ollama 自报 `size` 只算非 mmap 部分（gemma4 报 1.15GB、系统实际 +3.45GB、文件 9.61GB）——规划内存必须看系统 used 增量，最坏按文件大小预留。 |
| 2026-12-05 | 本次推送 | **网关守护链修复：kill 后 38s 自愈（原先 30 分钟或永不）**。三条坑叠加：① config.json **不是热加载**（`cfg = _cfg` 只在启动时读一次），`memory_reserve_ratio` 写进去两天都没生效（日志一直报启动时的默认 35%）；② plist 的 `TG_AUTO_EXCLUDE` 与 config 是**叠加**关系，只改 config 释放不掉 gemma4/qwen2.5vl——清空后 auto 候选 5→6；③ supervisor 在沙箱里被拉起后，后续 spawn 子进程被 broker 掐死（`_BrokerProtocolError`），卡在 `3000: starting` 永不自愈。处置：重启网关让 0.10 生效；清空 plist exclude；supervisor 改由 **launchd 上下文**拉起（launchd → maintain 30min → `ensure-supervisor.py`），`ensure-supervisor.py` 升级三态判定（无进程拉起 / 心跳新鲜放行 / **心跳 >120s 判僵尸 TERM→KILL 收尸重启**——原先 pgrep 有输出就当健康，僵死的永远不被处理）；再挂面板进程（launchd KeepAlive 托管）每 30s 调 ensure 兜底。实测：supervisor 被杀 **22s** 恢复、网关被杀 **38s** 自愈、SIGSTOP 造僵尸 **150s** 判死收尸。验收坑记两条：本 shell 的 `pgrep` 对 launchd 域进程时灵时不灵，验收要看 decide 日志的 pid/心跳/端口；supervisor 刚起有 150s 宽限期（`WD_GRACE_S`），此时网关同时挂着会白等。 |
| 2026-12-04 | 本次推送 | **会话粘性（前缀缓存亲和）：已经读入的上下文不再被换模型重算一遍**。上游都按 token 前缀复用 KV，而原打分每轮都从零挑「当轮最优」——agent 续写时请求只是多了一条消息，却可能被判给另一个模型，整段 15k 上下文重算一次要多花 6~14 秒（`speed.prefill_ms_per_token` 由相邻桶差分实测：flash 0.949ms/token、mid 0.434、light 0.451、gptoss 0.401）。① 新增 `PrefixCacheIndex`：前缀按 message 边界累积哈希 `h_k = H(h_{k-1}‖H(msg_k))`（续写时 `h_{N-1}` 正好命中上一轮末端），`tools` 定义做盐，键为 `(模型, 上游)`（同名两实例 KV 不通用），只有成功且上游回报 `prompt_tokens` 的请求才登记，命中量按 15min 半衰期折扣（上游可能已换掉 KV）。② 命中折算成秒后同时进 `speed`（有效耗时 = 冷启 − 抵扣）与新增的 `cache` 因子（`saved/(saved+3s)` × 竞争力折扣 `min(1, 最快/自身)`，本机权重 0.15 / 急需档 0.08）；`latency` 改为请求感知 `τ/(τ+TTFT+未命中的 prefill)`——15k 冷启的 TTFT 是 6~14 秒，静态 TTFT 分对此完全无感。③ 两条保护：迟滞（与最优候选有效耗时差 ≤2s 就留在原模型）、短排队（原模型只是在飞 1 个请求且能省 ≥2s 时宁可等它）；**急需请求不参与**（实时场景等不起）。④ 顺带修掉「同名模型挂两个上游」的幻影候选：候选池按模型去重、保留 `_resolve_upstream` 真会用的那个，否则前缀缓存会记到一个没跑过这份 KV 的实例上（实测 old 日志报 11434、实际发 11436）。真机验证：同前缀三轮 `cached=3694/3708`（99.6%）、`elapsed 1.81s → 0.40s → 0.10s`，日志打印「前缀命中 3691tok，省 1.5s」。模拟（会话制负载、8 种子）：4 并发会话 prefill **−29%**、换模型 −67%；8 会话 prefill **−16%**、平均时延 **−8.0%**、p95 −8.0%、最坏 −13.7%、质量 +0.6pp；单会话无差异（本来就不乱跳）。`/api/admin/status` 增 `prefix_cache` 观测；`TG_AUTO_WEIGHTS="cache=0"` 可整体关闭。新增 `tests/test_prefix_affinity.py` 22 项，全仓 27 个测试文件 0 失败。 |
| 2026-12-04 | 本次推送 | **auto 的质量与速度改为实测四维 + 能力硬约束**。①`quality` 不再用参数量代理，改读 `model-spec.json` 里**按任务族分测**的客观正确率（`contest`/`code`/`agent_text` 各 50 题、`agent_ocr` 24 张合成截图），`_auto_req_task()` 按工具名与正文关键词判族（优先级 `agent > code > contest`），带图升级为 `agent_ocr`。扩样暴露了旧结论的噪声：12 题时「4B 竞赛最强」在 30 题时即被推翻（0.83→0.73）。②新增 **能力维度**（`bench_capability.py`）：`vision` 由 `mmproj` 挂载、`/api/show` capabilities 与真实带图请求探测三方交叉确认，作为**硬约束**参与过滤而非加权分数；旧 `_auto_is_vlm()` 只按名字含 `vl/vision` 判断，而本机 flash 名字不含视觉关键字、实际挂了 `mmproj`，带图请求因此被判给文本模型、图片在网关侧被丢弃。③新增 **`latency` 因子**（`bench_latency.py`：TTFT 中位数/p95、短输出端到端、并发 TTFT）。它与 `speed` 排序并不一致——flash 的 decode 有 50 tok/s，TTFT 却 619ms（p95 1476ms、并发 1897ms），而 30B-A3B 只有 22ms，用长上下文吞吐代表实时性会得出反向结论。④**急需标记**：`latency` 常驻但默认权重 0（不改变现网路由），请求侧显式打标（`X-Gateway-Urgent: 1`、`X-Gateway-Priority: latency` 或 body `urgent/priority/latency_priority`）才切到 `auto_weights_urgent`（latency 0.45 主导），私有字段转发前剥离。实测 21k 字符深度请求由 122B 改走 30B-A3B。⑤规格工具链入库 `model-spec/`（含 24 张可复现截图与生成脚本 `make_agent_ocr_fixtures.swift`，Pillow 不可用故走 Swift + CoreGraphics）；上游 5xx 重试 2 次后仍失败则该样本不进分母，面板标注 `⚠N 上游错`。⑥`spec_common.py` 的硬编码网关 key 改为 `TG_API_KEY` 环境变量或本机 `.key`（600，被 `*.key` 挡住），与 11-22 的密钥外置口径一致。权重按实测调整为 `tier 0.35 / quality 0.20`（原 0.50 / 0.05），带图请求走 `agent_ocr` 单一候选。 |
| 2026-11-23 | 本次推送（二） | **两处保守修正：探测端点与 3000 的守护归属说明**。①`tg_watchdog.probe()` 原先只打 `/v1/models`，而 Ollama 每次列举模型都会解析元数据，对缺 `tokenizer.chat_template` 的模型（本机 `gemma4:latest`）打一条 WARN——10s 一次巡检即 **7000 条/天，占 `ollama-lane.log` 的 48%**，真告警被淹。改为依次探 `/health` → `/api/version` → `/v1/models`，**任一 2xx 即健康**：这个判据是对旧判据（只看 `/v1/models`）的**严格超集**，不会因为换端点把健康实例判死（那会触发自杀式重启，2026-11-12 踩过）；4xx/5xx 视为"该后端没这个端点"继续试下一个，连接层失败直接返回。实测：8090/11437/11438 命中 `/health`、11434/11436（Ollama）命中 `/api/version`，改后 120 秒内新增 WARN **0 条**（改前 12 条）。②`resolve_targets()` 里"3000 让给 launchd"的日志从 `warn` 降为 `info`：plist 常驻 `~/Library/LaunchAgents`，`bootout` 只活到下次重启，重启后 job 会自动装回来（本次实测 `state=running`、`runs=1`、`never exited`），所以"让出"是稳态而非异常。**让路逻辑保留**——万一 job 被移除，`_launchd_owns_gateway()` 变 False，supervisor 会自动把 3000 收回来守，不会出现无人管。回归：`test_watchdog` 全过、`supervisor --selftest` ALL PASS（且不污染生产日志）、`flash_runtime 33`、`model_list_cache 19/19`、`env_guard 21/21`、`serial_lock 26`、`model_fallback 21/21`。 |
| 2026-11-23 | 本次推送 | **补上重启恢复链的缺口：本机泳道无人守护**。11-23 00:52 系统重启后，`mid` :11437 / `light` :11438 两条 llama-server 泳道**静默缺位 19.5 小时**——`supervisor.py` 的目标只有 `[8090, 11436, 3000]`，没有任何 launchd job，它们由 `start-local-lanes.py` 手工拉起，进程一退就没人管。更糟的是 `/v1/models` 静态登记了这两个模型名，`verify_e2e` 因此每轮都报"通过"，实际请求是 `502 bad_gateway`（且 Ollama 里无同名可回退），三档路由的 light/mid 两档完全不可用。新增 `check_local_lanes()`：每轮对两个端口做 TCP 探活（HTTP 任意码即算活，不发推理请求、不占串行闸门），失联才出声，并按两条护栏拉起——**10 分钟冷却**（30B 加载吃约 14G，不能每 60s 重试）与**内存已用 ≥80% 不动手**（重启根因未查证，压力下再加载等于加码）。同时修掉两个次要问题：`TG_BASE` 从 Tailscale MagicDNS 域名改为 `127.0.0.1:3000`（重启后 MagicDNS 未就绪会误报 `HTTP 000`，实测 00:54 一次）；停用 Docker Desktop 检查（本机只有一个 7 周前 Exited 的 qdrant 容器，网关栈不用 Docker，而它每次启动吃 8–16G 并重配 vmnet）。验证：6 个分支单测（通/断/冷却/内存护栏/恢复事件/稳态静默）+ 真实 `kill` 掉 light 后守护在下一轮 1 秒内拉起、端口回 415、两个模型真打 OK。 |
| 2026-11-22 | 本次推送 | **自愈脚本入库 + 每日真打探测**。`/v1/models` 只证明"网关登记了哪些 id"，不证明"后端能出 token"——MLX OOM、泳道 502、权重被换时列表照样 200，名单校验看不出来。`deploy/dsh-self-heal.sh` 现在两层并行：`verify_e2e` 每 60s 扫列表并与快照比对（存在性 + 变化发现），`probe_models_daily` 每天真打一次候选（可用性）。每日一次用**日期戳**判定而非固定时刻——60s 轮询 + 机器休眠会让"凌晨 3 点"漂移，日期戳幂等，睡醒首轮自动补扫；探测范围默认取 `config.json` 的 `auto_quality`（列表里的 `nomic-embed-text` 是 embedding 模型，无差别打 chat 必 400；全量需 `SELFHEAL_PROBE_ALL=1`），且**不探 `auto` 别名**——那会走分档并累加 RL bandit 的 arm 计数，每天一次等于往真实使用统计里掺假样本。告警事件性：新失败 warn / 持续失败 info / 恢复 info / 每天一条汇总，当天其余 1439 轮零输出。失败不改 rc（不把主巡检判成未通过），报告 `.probe-models.json` 里同时留 `count`/`ids` 当日全量名单，可回溯"那天有哪些模型"。**契约自检扩展**：`--lint` 从只扫 `verify_e2e` 改为逐函数扫（新增函数即新硬编码温床），并新增 `--probe` 强制重测入口（放在单例锁之前，只读网络、不碰 PID 锁）。**密钥外置**：脚本里原先硬编码现网 API key 与 Tailscale 私有域名，入库前改为读 `~/.dsh/env`（600，gitignore），脚本内零 key、零私有域名、零 `/Users/<name>` 绝对路径。实测：探测 3/3（11~15s，含模型切换/加载；`_min_max_tokens_for()` 会把 `max_tokens=8` 抬到 1024/2048 下限，故不能用墙钟算吞吐），同日重启静默、stamp 改昨天即补扫。 |
| 2026-11-22 | 本次推送 | **三档路由落地，外加把 3000 的守护权从 launchd 收回**。`auto` 现在真正有三个落点：256 字符短问答 → `qwen3-4b`（综合 0.748）、459 字符 → `qwen3-30b-a3b`（0.721）、带工具深档 → `qwen3.8-flash-next`（0.893）。两条新泳道由 `llama-server` 直挂 GGUF（`mid` :11437 / `light` :11438，`-c 32768 -np 1 -fa on -b 512 -ub 512 --jinja`），不走 Ollama 是因为兼容层不接受 `-fa on -b 512` 且默认开 MTP/thinking —— 27B 从 30.0 掉到 12.5 tok/s。只加泳道不生效，四处同源缺陷必须一起补：`LanePool.model_hosts()` 进候选池、`_ollama_model_exists` 白名单并集、`_resolve_upstream` 泳道映射、`/v1/models` 与 `/api/tags` 列举。分档参数调为 `tier .50 / quality .05 / speed .30 / pref .15 / quant .10`、轻量理想 4B、`auto_quality` 补三档 —— 原先是「候选被表收窄到 1 个」叠加「quality 无条件奖励最大模型」，必然落 125B。**3000 的守护权**：旧 launchd job 停在 `spawn scheduled`、每 10s 抢一次端口且 env 是加载时快照（`bootstrap` 恒定 EIO，改 plist 刷不进），已 `bootout`，改由 `supervisor.py` 纳入 GATEWAY 目标；真机 `kill -9` 验证 50s 自愈，恢复后 `qwen3-30b-a3b` / `qwen3-4b` 仍在 `/v1/models`。`resolve_targets()` 保留互斥：发现同名 launchd job 就让路。`~/.dsh/dsh-self-heal.sh` 的两处重装/重启调用已注释（否则每 5 分钟装回来）。顺带修掉一个静默失效：`log()` / `write_state()` 原先 `except OSError: pass`，沙箱内被拉起时写文件被拒，进程照常判定、日志与心跳却停在启动那一秒（实测 18 分钟无人发现），现在每分钟打一条 `write_failed`。 |
| 2026-11-15 | 本次推送 | **仓库与生产对齐：维护窗口 + 优雅停机 + 启动脚本的沙箱剥离**。`token-gateway.py` 之前落后生产版 238 行 —— 含两块只在生产跑过、从未回推的改动：① **维护窗口**：`_restart_in_progress()` 用 `start-flash.lock` 的 flock **try-lock** 判断后端是否在重启，`_mem_guard_draining()` 读 `logs/mem-watchdog.state.json` 的 `draining` + 心跳新鲜度，两者命中都返回 503（`backend_restarting` / `memory_guard`）而不是硬转发；502 文案改为指向真实上游（`推理后端 gmlx (…:8090)` / `Ollama (…:11434)`），原先一律写 "Ollama"，一次 8090 崩溃会让人去查错的进程；顺手删掉 `_maybe_restart_gmlx_for_wedge("Connection refused")` 死代码。② **优雅停机**：`daemon_threads=True` + 无 SIGTERM 处理 = 重启硬切在飞的流，现改为先 `shutdown()`+`server_close()` 放端口、再等在飞请求归零，预算 `TG_DRAIN_ON_EXIT_S`（默认 10s）。实测长流完整送达 246 chunks / 440 字，旧进程 `✅ 在飞请求已清空，正常退出`，新实例接管、`runs` 只 +1。**顺带被自己的守卫抓到一处违规**：`_drain_on_exit_s()` 用裸 `float(os.environ…)` 读环境变量，违反 `test_env_guard.py` 的硬约束（所有数值 env 必须走 `_env_num`）—— 停机路径上写坏一个 env 会让 SIGTERM 处理函数抛异常，进程既不退出也不收尾，比不优雅更难查；改为 `_env_num(..., cast=float, minimum=0.0)`，`test_env_guard` 由 20/21 回到 **21/21**，并已部署生产（`kickstart -k`，runs 8→9）。③ `tools/start-flash.py` / `start-gateway.py` 剥掉沙箱 `sitecustomize` 的 `PYTHONPATH`（服务活得比发起它的工具调用久时，shim 报 `_BrokerProtocolError`，表现为权重读不出来 / preload 失败）；`start-ollama-lane.py` 补 flock 防并发启动。④ `deploy/maintain-gateway.sh` 三处修正：重启网关改 `launchctl kickstart -k`（原先手工跑 `start-gateway.py`，与 launchd 抢同一端口，实测症状是 `❌ 端口 3000 被占用` 且日志 pid 与真实监听者不一致）、新增 `1b` `supervisor.py --ensure` 心跳兜底、新增 `2b` 泳道实例 `:11436` 掉了就拉起。**丢弃一行未部署的 WIP**：仓库旧工作副本里的 `_LAST_CTX_SPLIT`（`/health` 的 `ctxBudget`，用于零噪音观测"贴着上限但没触发"）从没在生产跑过，本次以生产版为准丢弃，原文件备份在 `~/.ollama-token-gateway/backups/token-gateway.py.bak-ctxsplit-*`，要就单独合入并验证。 |
| 2026-11-15 | 本次推送 | **内存看门狗加温度：从"过线/不过线"改成"愿意度"，并并入唯一 actor**。原分级是阶跃函数 —— 0.899 一点不动、0.901 立刻卸载，边界上要么迟钝要么冲动。新增温度 `τ = clamp01((crit-pct)/(crit-resume))**gamma`（`pct≥crit → τ=0` 结冰、`pct≤resume → τ=1` 自由），作用只在**回收侧**：① 退火带 `[warn,high)` 内卸载 Ollama 由 `p=(1-τ)**sharp`（sharp=2）抽签，0.85→0.35、0.89→0.60、0.90 起恒 1；② 卸载冷却随温度伸缩 `180×(0.4+0.6τ)`（72–180s）。**不变式**：温度只给提前量，不降低硬动作门槛 —— `stop_backend` 仍要 crit 连续 3 次 + 15min 冷却，退火带内再"愿意"也不会停 103GB 后端，否则一次采样噪声就是一次停服；温度也不参与 resume 侧拉起。可观测：日志/状态带 `temp`/`temp_p`，`--temp-table` 打印对照表，`--no-temp` 做 A/B。新增 `tools/mem-watchdog.py`（策略库，`--selftest` 29 项含 16 项温度用例）与 `tools/supervisor.py`（唯一 actor：内存处置 + 活性巡检，drain 时 `tg_watchdog` 让路 `state=held`，`--selftest` 18 项），`tg_watchdog.py` 同步到 413 行（新增 `drain_fn` / `WD_READONLY` / 每目标重启命令）。真机对照：同水位 0.42–0.43、同一 `qwen2.5vl:3b` 驻留，`--crit 0.995` → τ=1.0/p=0 不动手；`--crit 0.40` → τ=0/p=1 真卸载（`/api/ps` 由有到空）。顺带修掉自测污染：`supervisor --selftest` 原先直接写生产 `logs/supervisor.log` 与状态文件（留下 `"src":"fake"` 的假记录，排查时被自己骗），现重定向到临时目录；生产日志里 10 条历史假记录已清并留 `.bak-fake`。 |
| 2026-11-14 | 本次推送 | **找回丢失的「💾 系统资源」面板**（整机内存 / Metal 占用 / 进程 RSS Top 8）。它当初只加在生产副本、没有回推仓库，于是 12:42 用仓库版部署（API key 优先级那轮）时整块约 300 行被覆盖，**且不报任何错** —— 面板少一张卡片、`/api/admin/status` 少一个 `system` 字段，其它一切正常，所以直到人工发现才暴露。恢复方式不是「重写一遍」：从 `token-gateway.py.bak.20261114-124234` 按行段提取（采集 202 行 + CSS 18 行 + DOM 4 行 + 渲染 67 行 + 注入 1 行 + `import ctypes`），逐段带边界断言合并回当前版（当前版已含 `_PrioSerialGate`，不能整体回滚），合并后 5755 → 6051 行。顺带发现进程列表在受限环境会返回空（`libproc` 与 `ps` 是同一份内核数据，但 `ps` 常被沙箱禁掉，所以这里坚持用 `libproc`）。新增 `tests/test_system_metrics.py` 27 项，盯**链路四段**（采集 → status 注入 → sysCard DOM → renderSys 调用），少一段即红 —— 这类「静默消失」只能靠断言防。真机读数核对：内存 274.9GB / 已用 69.7% / GPU 99% / llama-server 80.3GB。 |
| 2026-11-14 | 本次推送 | **串行锁也认优先级：补上 VIP 在主路径上的盲区**。上一版把优先级接进泳道队列与并发槽，但 `auto` 解析出真实模型后**不走 LanePool**，并发槽（默认 10）通常也不满——于是 VIP 与普通请求唯一相遇的地方是 `_proxy_serialized` 里那把 `threading.Semaphore`，而它唤醒顺序不可控、不认优先级。线上表现：`⏳ ... 串行排队 74.1s 后放行` 全是等这把锁，配了 `priority: 100` 也完全空转。改为 `_PrioSerialGate`（ticket + Condition + `_prio_turn`），判定点仍是**同一处**，只是锁这一层传 `strict_tie=True`：锁只有一把、排头必然用得上，所以同级也严格按到场顺序（泳道队列不传——那里排头可能用不上刚空出的那条 lane）。顺带修了 `_prio_turn` 的同级乱序：之前只有在"排头优先级严格更高"时才让路，同级多个线程被 `notify_all` 一起醒来后谁抢到算谁，docstring 承诺的"同级按到场顺序"其实没实现。观测：`/api/admin/lanes` 新增 `serial_gates`（哪个 `host\|model` 被占、几个在等、最高优先级、等最久多久），日志 `⏩ 优先级 100 插队拿到串行锁 <key>（等 0.50s，跳过 N 个等待者）`。端到端（隔离实例走非泳道路径，1.5s/请求）：A 占锁 1.51s → **C Alex(100) 3.02s** → B Open(0) 4.54s，C 后到 0.5s 先完成。新增 `tests/test_serial_priority.py` 30 项，`tests/test_serial_lock.py` 随闸门类型迁移更新为 26 项。 |
| 2026-11-14 | 本次推送 | **API key 优先级：高优先级可以插队**。泳道只有 3 个位置，第 4 个开始排队；排队本身是设计，但之前只有先来后到 —— 后台批处理先到就能把交互请求挡在后面。现在 key 配置多一个 `priority`（整数，缺省 0）：`>0` 插队、`0` 与旧行为一致、`<0` 主动让路。**只认配置、不接受请求头自报**（能自报就等于人人 VIP）。两个落点：① 泳道队列 —— `LanePool.acquire(priority=)` 把优先级写进排队登记簿，判定只在 `_prio_turn` 一处，高优先级越过先到的低优先级去拿刚空出来的泳道；② 全局并发槽 —— `_acquire_conc_slot` 让 VIP 槽满时有界等待（`TG_KEY_PRIO_WAIT`，默认 6s），普通请求仍立刻 429。**防饿死**：让路有窗口 `TG_LANE_PRIO_HOLD`（默认 10s），过后恢复先来后到 —— 慢可以，饿死不行。观测：响应头 `X-TG-Priority`、`/api/admin/lanes` 的 `priority.waiters` 与 `metrics.prio_inserts/prio_holds`、日志 `⏩ …插队拿到泳道…` / `⏳ …等并发槽…`。端到端（隔离实例 + 假上游，单泳道 0.9s/请求）：普通 A 0.91s → **VIP C 1.52s** → 普通 B 2.57s，C 比 B 晚到 0.15s 却先完成。新增 `tests/test_key_priority.py` 34 项；管理 UI 与 `POST /api/admin/keys` 可设该字段。 |
| 2026-11-14 | 本次推送 | **修掉看门狗两处「误杀健康服务」的缺陷**（均由 11-12 的专项复核定位，属于实现看起来对、只在特定时序下错的类型）。① **判死时 `healthy_since` 未清零**：它的语义是「自这一次连续健康起」，被当成「自上次重启起」用，于是长跑数小时后再崩、恢复的第一探直接判定「已稳定」并把 `restarts` 归零 —— `300/600/1200/1800` 与封顶全部失效，抖动期退化成每 150s 捅一次上游。线上留痕 `16:36:58 判死 → 16:37:18 已稳定 149972s，退避计数归零`。修法一行：判死处补 `healthy_since = 0.0`。② **`probe()` 依赖 `NO_PROXY=*`**：裸 `urlopen` 的默认 opener 在**首次使用**时读 `HTTP_PROXY` 并缓存，进程启动时若有死代理，一个完全健康的上游被判不健康 → 重启没病的服务 → 再探还是红，形成「健康时的自杀循环」；现改为 `build_opener(ProxyHandler({}))`，与代理配置彻底解耦（plist 里的 `NO_PROXY` 保留为第二道保险）。两条都配了回归测试：`tests/test_watchdog.py` 新增 2b/3b 两节共 7 项断言，并做了**双向验证**——旧模块跑新测试失败 5 项（退避 300s 退化为 150s、健康上游被死代理判死），新模块全通过。过程中发现一个测试方法学问题：代理那条**必须用子进程**测，默认 opener 的代理表在第一次 `urlopen` 时就缓存，同进程改环境变量是空断言（第一版测试旧代码也能过）。全仓 21 个测试文件 0 失败，`tg_watchdog.py` 365 行。 |
| 2026-11-12 | 本次推送 | **并行模型机制升级：从"单请求速度"到"并发感知分派 + 自动降档"**。cap=2 之后调度器必须回答"再塞一单是赚是亏"，实测把并发收益拆成三类：A 跨后端（免费，gpt-oss 与 125B 同跑 83/71，合计 154 tok/s）、B 同后端合批（吞吐 1.44×，但单请求 1.44× 时长）、C 超过 `NUM_PARALLEL` 的排队（单请求 2.0×+，吞吐不涨，净亏）。机制四项：① `spb_by_conc` 按加入时的并发档位分别学 EWMA；② 预测改成 `最早空出 + spb[busy+1] × 生成长度`（往忙泳道塞第二单会被如实定价）；③ `pred` 同分时优先 host 上没人跑的那条（先吃 A 类）；④ **自动降档**——某档膨胀 ≥1.75×（B/C 分界线 1.44 vs 2.0）且连续 3 个样本，就把 `eff_cap` 压回去，冷却 120s 后试探恢复、再挤则冷却翻倍，上游后来开了并行度无需重启。端到端验证两例：生产池 gptoss（NUM_PARALLEL=2）`conc_ratio=0.86` **不降档**；故意给 NUM_PARALLEL=1 的 :11434 配 cap=2（qwen2.5vl:3b）→ 两路 1.96s/3.59s（第二单在排队），日志 `并发 2 档实测慢 1.77x…有效容量 2→1`，之后新请求改为"等 2.69s"而不是假并行。`/api/admin/lanes` 增 `eff_cap`/`cap_reason`/`cap_down_for_s`/`spb_by_conc`/`conc_ratio` 与顶层 `autocap`。新增 `tests/test_lane_capacity.py`（45 项），`test_lane_pool.py` 保持 76 项全绿，全仓 21 个测试文件 0 失败。**已知限制**：`elapsed` 含 prefill，43 token 的冷样本曾把 125B 画像从 0.029 拉到 0.064 s/tok（真值 0.034），故样本门槛 32 token。 |
| 2026-11-12 | 本次推送 | **只跑这两个模型时再挤一个槽：gpt-oss 泳道 cap=2**。`OLLAMA_NUM_PARALLEL` 默认 1，两个请求进同一模型是**排队**（两并发 2.36s + 4.33s，墙钟等于串行）；设成 2 后两条各 3.30s（同一泳道 1.44×），因为 gpt-oss 是 MoE（3.6B 激活），合批几乎不涨计算量。A/B（同提示、temperature=0、串行基线同为 9.3s）：cap=1 → 1.29/1.34×；**cap=2 → 1.78/1.70×**；5 上下文 1.44~1.46×。为不碰 App 托管的 :11434（没有可靠写 env 的位置），新增 `tools/start-ollama-lane.py` 起专属实例 :11436，`maintain-gateway.sh` 加「2b」段自动拉起。顺带查清一笔账：网关的「输出预算下限」把 `max_tokens: 120` 抬到 2048，gpt-oss 即使 `reasoning_effort=low` 也会生成 ~263 token —— 一句「数到 120」按 260+ token 记账、耗时翻倍，这不是并发变慢（直连同实例两并发仅 2.69s）。 |
| 2026-11-12 | `cb067efc` | **第二条泳道换成 gpt-oss:20b，泳道池从 1.39× 提到 1.83×**。上一版的瓶颈不是调度而是「第二条泳道慢 1.7~3.5 倍」（27B 34 tok/s）；Ollama 上的 gpt-oss:20b（MoE 21B/3.6B 激活、MXFP4、13.6 GB）单独 decode 105 tok/s、与 125B 同时跑 83/71 tok/s，端到端 3 上下文 **1.83×**、5 上下文 **1.77×**。同时证伪「三条泳道更好」：三条同时跑 125B 98→52、gpt-oss 105→48、27B 26，总墙钟 10.6s 反而慢于「两条跑完 + 第三个排队」的 9.4s，故把 27B 从 `gmlx-serve.yaml` 与 `TG_LANES` 一并撤下（配置以注释保留）。新增 **Ollama 泳道保活**（它空闲 5 分钟卸载模型，而 `/v1` 的 `keep_alive` 被静默忽略，只能定时拍 `/api/generate`，实测 0.28s 不生成 token；MLX 泳道靠 `pin`，自动跳过）与 **`TG_MODEL_EXTRA` 按模型补缺省请求体字段**（只补客户端没给的；gpt-oss 配 `reasoning_effort=low` 可把同题从 300 token/3.35s 压到 119 token/1.51s）。两个必须知道的代价：**中文提示词 token 膨胀约 4 倍**（harmony 模板 + o200k 分词器，18 vs 75 prompt tokens）、**中文表达弱于 125B**（代码与工具调用反而不差，工具调用 1.0s vs 2.5s、参数格式一致）。新增 `tests/test_model_extra.py`（19 项），`test_lane_pool.py` 扩到 74 项（含保活 8 项、速度画像门槛修正 3 项）。 |
| 2026-11-11 | 本次推送 | **多模型泳道：一个模型一个上下文，多的排队**。新增 `pool` 虚拟模型 + `LanePool` 调度器（粘性 / 独占 / 排队三条不变量），上下文标识走 `X-TG-Context` → 请求体字段 → 前两条消息指纹；分派判据从「优先级」改成**预计完成时间**（`该泳道最早空出 + 实测 spb × 生成长度`，spb 是每条泳道自己的 EWMA）。为什么改：第一版按 rank 分派在实测里是负收益（3 上下文 **0.96×**、5 上下文 **0.81×**，因为 27B 慢 3.5 倍，接一单就晚 6s）；改成按预测后 3 上下文 **1.39×**、5 上下文 **1.26×**。新增 `/api/admin/lanes`、响应头 `X-Gateway-Lane[-Wait]`/`X-Gateway-Context`、连续失败隔离（3 次 → 60s 冷却 + 上下文改派）、`tools/bench-pool.py`（串行/并行对照）与 `tests/test_lane_pool.py`（63 项）。gmlx 恢复两模型常驻（`max_models: 2`）。**最坑的一条**：改 plist 后 launchd 用的还是旧环境快照（`/api/admin/lanes` 恒 `enabled:false`），必须 `bootout` 后再手动拉起。 |
| 2026-11-11 | 本次推送 | **否证「不同请求并联、同上下文串联」**。三条路全部实测排除：① 同实例同模型并发崩不崩**与上下文无关** —— 两个完全不同前缀、解码 230 token 时 3/3 轮全 500（`Cannot broadcast (1,2,2)→(3,2,1)`，注入方带 draft 的 2 个位置、目标 batch 只要 1 个）；而把解码压到 1 token 就「通过」，纯属窗口太窄，不能当证据。② 双实例同 125B **内存直接否掉**：第二份不是共享，是真实 117.4 GB 私有分配，两份合计超物理内存 → 互相驱逐权重页 → 双方 decode 0.4~0.9 tok/s（正常 90+），恢复要 15 分钟。原先用 9.6 GB 模型得出的「mmap 共享」结论是假象（内存足够时看不出驱逐），已更正。③ 按上下文分锁不成立（不同上下文走同一条 batch 组装路径）。唯一通路是**跨模型**（已验证 1.99×）。新增 `tools/probe-prefix-concurrency.py`、`tools/bench-lanes.py`、`lane-8092.yaml`（复现用，标了生产禁用）。 |
| 2026-11-11 | 本次推送 | **并行实测：小模型批处理近乎线性，串行锁按 speculative 收窄**。隔离实例上（同进程驻留 gemma4-9B + qwen3.8-27B，cache 关闭）：9B 在 n=4 时聚合 109→**216 tok/s（1.99×）**，27B 32→53（1.65×），异模型组合 50.8→77.6（1.53×）；每请求 decode 相应从 112→57 / 56→25 —— 总吞吐涨了，单请求慢一倍。关键结论：`Cannot broadcast` 只发生在**带投机**的模型上，gemma / 27B 同模型 4 并发×4 轮输出与串行**逐字节一致**、0 错误，所以网关串行锁改为按 `/v1/models` 的 `speculative` 分档（`TG_MLX_SERIAL_MODE=spec|model|host`），小模型不再白白排队。新增 `tools/bench-parallel.py`（seq/par 对照，输出 speedup / 并发度 / agg tok/s）与 `gmlx-small.yaml`（隔离实例配置，可完整复现）。 |
| 2026-11-11 | 本次推送 | **上游开出前缀缓存（APC）+ 27B 副本下线**：gmlx 的 APC 默认关闭，`server.cache.enabled` 打开后完全相同的 prompt ttft 25.5s→**0.21s**；再把 `prefill_step_size` 钉到 2048（决定检查点网格）后，真实 agent 形态下可变尾部的 ttft 从 5.75s 降到 **1.00s**。代价是冷启动多付约 9s 的快照存储（盈亏平衡 N≈1.75 轮）。同时把 27B 副本从 gmlx 下线：它满速只有 34.6 tok/s，而 125B 带 MTP 是 60~135 tok/s，拿它分摊轻量请求反而更慢。新增 `tools/bench-prefill.py`（ttft/prefill/decode 基准，支持 system 前缀与强制冷启动）与 `tests/test_flash_runtime.py`（29 项，含 yaml/env 不变量）。 |
| 2026-11-09 | 本次推送 | **看门狗抽成独立模块 `tg_watchdog.py`**：这套逻辑被索引当作参考范例收录后，发现复用成本不对——真正难的 210 行埋在 4200 行网关里，想抄的人得先读 200 行无关代码。现在整段搬到独立文件（323 行，零依赖，Python 3.9+），只暴露 `configure()` 四个注入点（配置目录 / 日志 / 在飞计数 / 重启脚本）和 `targets` `tick` `loop` `snapshot`。网关侧从 210 行实现缩成 38 行适配层，行为与参数默认值完全不变；模块缺失时网关照常启动、只失去自愈能力，启动日志与 `/health` 都明确报 reason，不静默降级。测试前 4 节不加载网关（证明可独立跑），新增退避序列与降级行为断言，25 项 → 33 项 |
| 2026-11-09 | 本次推送 | **launchd 加作业 EIO 已解决**：加上 `sudo` 后 `launchctl bootstrap` 成功，根因是执行上下文对该 GUI 域没有「新增作业」权限（被 launchd 泛化成 EIO），不是 I/O 层故障。接管时踩到一个必然的坑：手动起的实例还占着 `:3000`，新作业一直 `Address already in use` 退出重试（`runs` 从 3 涨到 8）——**先停手动实例再交给 launchd**。实测 `kill -9` 托管实例后 **2s 内自动重启**，`/health` 200、看门狗 `enabled`、`auto`+`tools` 仍选中 `qwen3.8-flash-next`。README 的「与 launchd 的分工」补成三方职责表，并明确**别给 gmlx 也挂 launchd**（会抢 `:8090`） |
| 2026-11-09 | 本次推送 | **内置运行时看门狗（`flash-watchdog` 线程）**：模型服务（gmlx）挂在网关的后台线程上巡检，不再依赖第二个守护进程。判据是「连续 `TG_WD_FAIL_THRESHOLD`（默认 3）次探测 `/v1/models` 失败」，**有在飞请求时阈值自动翻倍**——正在服务用户的进程不该被巡检打断；重启后有 `TG_WD_GRACE`（150s）静默观察期（111 GB 权重冷加载约 75s，太短会把它自己打断），端口通但 300s 不响应判为卡死；连续重启按 `150 → 300 → 600 → 1200 → 1800`s 退避，恢复后需连续健康 `TG_WD_STABLE_RESET`（300s）才把重启计数清零。`/health` 增加 `watchdog` 字段（state/fails/restarts/last_check_ago_s/next_attempt_in_s）。实测 `kill -9` 后 20s 判失败、21:04 恢复，重启后 400 token / 6.12s = 65.4 tok/s（证明权重真加载）。新增 `tests/test_watchdog.py`（25 项） |
| 2026-11-09 | 本次推送 | **`TG_MODEL_PARAMS` 参数量覆写**：换到 gmlx 后模型名是 `qwen3.8-flash-next`，`_auto_param_b` 从名字里抓不到数字、上游又没有 `/api/show` 元数据 → `tier_fit` 与 `quality` 双双落到 0.35 中性低分，**auto 的深度档不再选 125B 而退回 27B**。新增覆写表，优先级 覆写 > 元数据 > 名字推断，格式 `模型=参数量B`（如 `qwen3.8-flash-next=125`）。新增 `tests/test_model_params.py`（12 项） |
| 2026-11-09 | 本次推送 | **`TG_AUTO_DEEP_ONLY` 贵模型只服务难请求**：quality 因子按参数量对数归一定标，同一池里最大的模型恒得 1.00；当大模型**比小模型慢**时（本机 125B 约 40 t/s、27B 约 90 t/s），一句「1+1」也会被判给 125B。改为显式声明：名单里的模型只在深度档参与 auto，轻量/常规档从候选池摘掉；**摘空则该档不生效**（回退全池），避免小机器上整档 502。默认空集，不改变既有行为。新增 `tests/test_auto_deep_only.py`（11 项） |
| 2026-11-08 | `2e143143` | **列举接口改读缓存 + 后台刷新**：`/v1/models` 与 `/api/tags` 以前每次都现场向上游发 1 + N 个同步请求（各 `timeout=3s`），于是客户端轮询列表可能卡几秒，且任一上游抖动 `except: pass` 就让列表**静默少几个模型**（最差只剩 `auto`）——客户端把这个残缺清单缓存下来，看起来就是"模型丢了"。现在列举只读缓存（`TG_MODEL_LIST_TTL`，默认 5s），过期由后台单飞线程刷新；`?refresh=1` 走同步强刷，且会先等掉正在飞的刷新（`TG_LIST_REFRESH_WAIT`），否则刚删掉的模型还会回来一次。上游原始条目（`details`/`size`/`modified_at`）一并缓存，`/api/tags` 字段不变。新增 `tests/test_model_list_cache.py`（19 项，旧版 15/19：6 次列举触发 6 次上游探测、上游 500 时列表塌成只剩 `auto`、慢上游阻塞 2.01s） |
| 2026-11-08 | `8541cb0b` | **失效模型与拥堵同等待遇 + 上游清单定期巡检**：熔断时长改为按连续失败次数指数退避（`120s → 240s → 480s`，上限 `TG_BAD_MODEL_TTL_MAX`）——定值 120s 时，一个真正坏掉的模型每两分钟就骗走一次上游往返，客户端每次白等一轮；候选池日志与 busy 对齐（`跳过 N 个失效模型: xxx`）。新增巡检线程 `TG_MODEL_REFRESH_INTERVAL`（默认 60s，启动即拉一次），并区分「未知」与「空」：探测失败返回 `None` 保留旧缓存，上游明确答复（含空集）则无条件覆盖——旧实现两者都返回 `set()`，删除被当成失败丢弃，**删掉的模型因此长期留在候选池**。清单变化时对账：消失的模型清掉熔断/失败计数/能力缓存，重新出现的解除旧熔断。新增 `tests/test_model_refresh.py`（14 项，修复前 7/14） |
| 2026-11-08 | `cb80121d` | **带 `tools` 的请求不再落到不支持工具调用的模型上**：`qwen2.5vl:3b` 这类视觉模型的 `capabilities` 是 `["completion","vision"]`，对话正常但不接受 `tools`，上游回 `400 ... does not support tools`（前缀是 registry 路径）。auto 分档只看请求体量、工具清单不计入字符数，带 tools 的短请求被判成轻量档 → 正好选中它们，表现为"一开工具调用每个请求都 400"。新增能力缓存（`TG_TOOL_CAP_TTL`，来源 `/api/show` 的 `capabilities`，未知一律放行），带 tools 时过滤候选；上游这句 400 按**能力边界**记账而**不进熔断表**（模型对普通对话仍可用），auto 换下一个候选重试；显式点名时直接返回 `400 model_no_tools` 并给出处置建议。新增 `tests/test_tool_capability.py`（21 项，修复前 9/21） |
| 2026-11-08 | `0a8f0f54` | **部署模板与线上对齐**：仓库里的 `com.token-gateway.server.plist` 落后于实跑配置——缺 `NO_PROXY`（代理劫持那道保险只写在代码里）、把已下线的 `:8090` 留在 `TG_RAPID_MLX_HOSTS` 里（每次模型探测白等超时）、`TG_QPS`/`TG_CONCURRENCY` 与生产不符。已按线上校正并补 `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE`，可选限流项改为注释保留；`plutil -lint` 通过。同日回归实测 122B：`/v1/models` 可见、纯文本 0.93s、流式 SSE 正常、带图 3,620 prompt tokens 描述准确、两把 Key 均 200 |
| 2026-11-08 | `fde83242` | **上游连接固定直连，修复代理劫持导致「122B 消失」**：从带 `HTTP_PROXY` 的环境启动时，urllib 把 `127.0.0.1:11434` / `:8088` 也交给代理，代理一停全部 `Connection refused` → 模型发现失败、`/v1/models` 只剩 `auto`、推理全 502（`/health` 仍 200，极难自查）。模块加载时安装空 `ProxyHandler` 的 opener，覆盖全部 urlopen 调用点；plist 增加 `NO_PROXY=*` 作双保险。新增 `tests/test_upstream_proxy.py`（7 项）。另：文档自测清单补为十个脚本 |
| 2026-11-08 | `bbb6202d` | **上游模型失效时自动检测并降级**：`/api/tags` 只说明 manifest 在不在，权重损坏时模型仍留在列表里、请求必 404，而 auto 会按分档反复选中它。新增失效模型熔断表（`TG_BAD_MODEL_TTL`，默认 120s），auto 候选池与存在性检查都跳过它；`_proxy` 增加 auto 降级重试（`TG_AUTO_MODEL_FALLBACK`，默认 2 次），**显式点名模型的请求不降级**；HTTPError 响应体改为只读一次并缓存；`_refresh_model_caches` 的网络探测移出锁并加单飞，避免缓存过期瞬间并发请求排队等同一个 3s 探测。新增 `tests/test_model_fallback.py`（19 项） |
| 2026-11-07 | `e54d064f` | **流式请求记账不再把 SSE 框架算成 token**：SSE 默认不带 usage，旧实现退回 `len(原始字节)//3`，而每帧 `data: {...}` 约 230 字节 —— 一个真实 64 token 的流式回复被记成 4,389 token（约 68 倍），配额被几十倍地扣。改为按**增量文本字符**折算（`TOKENS_PER_CHAR`），同一次请求 33,115 → 812 token；prompt 估算同样改按字符并兼容 `content` 为分段 list；新增可选 `TG_STREAM_INCLUDE_USAGE`（默认 0）以换取上游精确 usage；新增 `tests/test_stream_usage.py`（13 项） |
| 2026-11-07 | `fdff934e` | **Ollama 侧补输出预算下限 + 推理模型空正文修复**：预算下限原先整块嵌在 `upstream_host in RAPID_MLX_HOSTS` 分支里，Ollama 上游完全不受约束；gemma4 这类推理模型先把预算烧在 `reasoning` 上，耗尽时 `content` 为空、`finish_reason=length`（实测 `max_tokens=64` → content 0 字符 / reasoning 233 字符 / completion 恰好等于预算），且是否触发思维链是**概率性**的，故单靠下限挡不住。新增 `_min_max_tokens_for()` 收口预算决策；非 Rapid-MLX 纯文本抬到 `TG_MIN_MAX_TOKENS_TEXT`（默认 2048）；非流式命中「空正文 + reasoning + length」时以 `max(4096, 生效预算×4)` **重发一次**（`TG_REASONING_RETRY_TOKENS`，响应头 `X-Gateway-Reasoning-Retry`），流式不重发；顺带确认 Ollama 的 OpenAI 兼容端点会忽略 `think` / `reasoning_effort`；新增 `tests/test_reasoning_retry.py`（25 项） |
| 2026-11-07 | `29a2b2eb` | **速度分桶改用真实 prompt 规模估算**：此前 `p_hat` 只数 messages 正文，漏掉工具清单与图片，带工具/带图的长会话被估进偏小的桶（该桶全是纯文本样本，明显更快），speed 因子系统性偏高。实测 12 个工具 5,066 字符 ≈ 1,967 token、一张 768² 图 ≈ 578 token（约 980 token/百万像素，384²/768²/1536² 三点一致）。新增 `_auto_req_prompt_chars`（正文 + tools/functions/response_format 序列化长度）与 `_auto_req_image_tokens`（解析 data URI 图头取宽高，拿不到按 `TG_IMG_TOKENS_NOMINAL`）；分档用的 `_auto_req_text_len` 口径不变；新增 `tests/test_prompt_estimate.py`（17 项） |
| 2026-11-07 | `cdfc4dbd` | **数值型环境变量统一兜底，写错不再让服务崩**：`TG_READ_TIMEOUT` / `TG_MIN_MAX_TOKENS` 等原先在请求路径裸 `int()` 解析，写成 `600s`、`32k` 或空串会抛 ValueError → 每个请求 500（/health 仍 200），启动期同错则进程起不来。改为 `_env_num()` 统一回退默认值并告警、越界值夹到端点，启动横幅改打印**生效值**；`LatencyStats` 预热与实时写入统一按「上游 id + 别名」双记（此前重启后按别名查不到速度样本），预热计数只统计有效样本；`config.example.json` 的 `auto_weights` 对齐新默认；新增 `tests/test_env_guard.py`（21 项） |
| 2026-11-07 | `4511ddf2` | **speed 因子改为实测耗时并与分档/质量等权**：旧的 `speed = 1 - quality` 与质量完全共线（开启等于抵消一半质量权重），故长期为 0；实测 122B 在 3k~20k 上下文比 8B 快 2.7 倍，参数量不能当速度代理。新增 LatencyStats 按 (模型, prompt 桶) 记录真实耗时并取中位数，`speed = tau/(tau+t)` 绝对软映射；样本不足给中性 0.40、不做跨桶回退；权重改为 tier/quality/speed 各 0.30 |
| 2026-11-07 | `aa5f4aec` | **修复工具调用被输出预算截断导致的 `Empty stream`**：上游把整个 `tool_call` 放在单个 chunk 里下发，客户端固定 `max_tokens=2048` 时命中「VLM 上游不强制」豁免 → 预算耗尽只回半截 JSON（`chunks=1`、`finish_reason=length`）→ 客户端判定零模型 token 并重试。豁免改为按请求类型判定：带图仍不强制，纯文本 + tools 抬到 `TG_MIN_MAX_TOKENS_TOOLS`（默认 8192）；新增 `tests/test_tools_budget.py` |
| 2026-11-05 | `67e5c773` | **回归用例入库 + 部署模板纠偏**：新增 `tests/test_ctx_trunc.py`（超窗截短不得 500）与 `tests/test_timeout.py`（静默预算 / 缓冲发送 / 504·502 / 流式错误事件，27 项），两者自包含、用临时端口与 stub 上游，不碰线上实例；`com.token-gateway.server.plist` 的 `TG_READ_TIMEOUT` 240 → 600 并补 `TG_BUFFER_NONSTREAM=1`，与生产一致 |
| 2026-11-05 | `21d14d3b` | **修复 `500 internal_error`（`KeyError: 'max_tokens'`）**：122B 上游属 VLM 组 → `TG_MIN_MAX_TOKENS` 对其实效为 0 → 网关不补写 `max_tokens`；客户端也未传；超上下文窗口进入"截短历史"分支时日志无条件下标读取该键即崩。改为统一用局部变量、加类型兜底，并让兜底异常记录完整堆栈 |
| 2026-11-05 | `4902de3e` | **上游开启 APC（prefix cache）**：mlx_vlm 的 `APC_ENABLED` 默认 0，导致 agent 每轮重发 6 万上下文全量 prefill（实测 62,105 P / 67 C 耗时 247.8s）；开启后 29.7k 上下文相同前缀 14.3s → 0.29s、追加一轮 0.50s。README 新增「上游加速」章节，并修正 launchd EIO 误报的处理方式 |
| 2026-11-05 | `17c183d0` | **长上下文不再"被取消"**：`TG_READ_TIMEOUT` 明确为单次静默预算；非流式改为缓冲后发送并带 `Content-Length`；超时返回 504 `upstream_timeout`、断流/未收全返回 502 `upstream_broken`；超时不重试；新增 `TG_BUFFER_NONSTREAM`；修复 auto 繁忙计数释放时机（上游读完即释放，避免误判繁忙跳到弱模型） |
| 2026-11-04 | `319fcbdf` | **auto 新增 `balanced` 策略并设为默认**：请求分档（light/standard/deep）+ 分档与质量**等权**加权（tier 0.35 / quality 0.35 / pref 0.15 / quant 0.10）；新增 `X-Gateway-Auto-Tier` 响应头与 `auto_weights`、`auto_tier_ideals`、`auto_tier_light_chars`、`auto_tier_deep_chars` 配置 |
| 2026-11-04 | `2c6f20a1` | auto 改为 `quality` 精度优先：参数量 → 量化排序，显式优先表可覆盖；繁忙时让位次优空闲模型 |
| 2026-11-04 | `bb5c6664` | auto 新增 `least-busy`：按网关侧 in-flight 避让繁忙模型，全繁忙时取最低负载 |
| 2026-11-03 | `c3d26fb9` | 管理台模型列表展示 `auto` 虚拟条目（`upstream:"gateway"`、`details.virtual:true`） |
| 2026-11-03 | `3fdf4231` | 修复 `deny_models: ["auto"]` 被静默忽略——现在明确返回 403 |
| 2026-11-03 | `157b8a79` | 引入 `auto` 虚拟模型：候选池按 allow/deny/能力（chat/embeddings/多模态）过滤，响应头回传 `X-Gateway-Model` |
| 2026-11-02 | `3b38e7da` | 文档修正：`/v1/models`、`/api/tags` 实为免鉴权的模型发现接口 |
| 2026-11-02 | `ab78d2fd` | 文档修正管理接口鉴权头为 `X-Admin-Token`；补充 embeddings 示例与用量日志格式 |
| 2026-11-02 | `c4492f2f` | README 补齐 API 示例、配置优先级、HTTPS 与安全、故障排查 |
| 2026-11-02 | `65cc0861` | README 补齐 API 概览、配置字段参考、mem-guard LaunchAgent 安装、安全提示归并 |
| 2026-11-02 | `5e8e83d3` | 部署章节补充 `admin.token` 安全建议 |
| 2026-11-02 | `18bf916d` | 安全：去掉弱默认 `admin.token`，启动横幅不再打印 token，空 token 时告警 |
| 2026-11-02 | `307290f6` | 安全：移除 `DEFAULT_CONFIG` 中硬编码的真实 key，改为空字典 fail-closed |
| 2026-10-18 | `cdd38830` | README 与已 vendor 的服务端源码对齐 |
| 2026-10-18 | `3b4adc22` | 明确 `config.json` 端口优先于 `TG_*` 环境变量 |

## 推送到 GitHub

这台机器的出网代理**拦 `github.com:443`**（直连超时、CONNECT 502），所以 **`git push` 用不了**，`git fetch` 也拿不到 `origin` ref。改用 Git Data API 推：

```bash
python3 tools/push-via-api.py                 # auto：空仓库走 bootstrap，已有提交走 sync-tree
python3 tools/push-via-api.py --dry-run       # 只看会推什么
python3 tools/push-via-api.py --create        # 仓库不存在时尝试用 API 创建（需要 PAT 有建库权限）
python3 tools/push-via-api.py --repo alexjingwen/other --prefix subdir
                                               # 整个项目塞进**别的**仓库的子目录（嵌套时用）
```

PAT 运行时从 `~/.git-credentials` 读取，只走内存，不落盘、不打印。

两种模式的区别：

| 模式 | 触发条件 | 行为 |
|---|---|---|
| `bootstrap` | 远端分支不存在（刚建的空仓库） | 建 blob → tree → **无父**根提交 → 创建 `refs/heads/main`。会把本地多个提交压成一个 |
| `sync-tree` | 远端已有提交 | 以远端 tip 为 base_tree 补齐本地条目，**只增改，绝不删** |

**本地没有工作副本时**（换机器、临时目录被清、只想看历史）：

```bash
python3 tools/mirror-from-github.py --dest ~/gateway-repo   # 拉远端 main 的每个 blob
cd ~/gateway-repo && git init -b main && git add -A && git commit -m baseline
```

它对每个文件按 git 的 blob 算法校验（`sha1("blob <len>\0" + 内容)`），字节对不上就中止而不是
静默生成坏副本；代理偶发 502 时每个请求重试 5 次。重建出的副本与远端逐字节相同时，
`push-via-api.py` 会直接报「远端已与本地一致，无需推送」。

> ⚠️ 若仓库还不存在：本机两个凭据（`~/.git-credentials` 与 `~/.netrc`）都是 fine-grained PAT，实测**均没有建库权限**（`POST /user/repos` → 403）。请在 GitHub 网页上新建**空仓库**（不要勾 README / .gitignore），再跑 `python3 tools/push-via-api.py`。若推送仍 403，说明该 PAT 被限定为「Only select repositories」，需要把新仓库加进它的授权列表。

---

## 模型路由 bandit：论文依据与算法件（2026-12-05 精读落地）

为 auto 路由的 bandit 化做的前置工作——先引入经过论文验证的算法件与审计工具，
**是否接线到网关由审计裁定，不拍脑袋**。

### 新增文件

| 文件 | 作用 | 论文依据 |
|---|---|---|
| `tools/bandit_linucb.py` | 纯 Python dLinUCB（折扣 LinUCB）， Sherman-Morrison 增量逆、伪观测 warm-start、off-policy 权重、状态 JSON 持久化、运行时加 arm | Li et al. WWW 2010（LinUCB）；OrcaRouter（arXiv:2605.30736，reward 公式与增量逆）；WISERouter（arXiv:2607.23765，离线+在线两段式协议与 O(√T) 遗憾界）；ADP-HT（arXiv:2611.05835，尾部成本）；Mahoraga（github:pockanoodles/Mahoraga，decay=0.98、均值初始化、inject_pseudo_obs←PILOT EMNLP 2025） |
| `tools/routability_audit.py` | RAP 式可路由性审计：按 (task, model) 聚合账本 v2 分数，tied-best 分析，输出 ROUTABLE / PARTIALLY / NOT_ROUTABLE 裁定 | RAP / RouteabilityBench（arXiv:2611.34825，NeurIPS 2026）：通用路由增强常不敌单一最佳模型，路由收益必须附带可路由性诊断 |
| `tests/test_bandit_linucb.py` | 8 项断言：对称冷启动、收敛、warm-start、折扣遗忘、持久化往返、reward 边界、off-policy、运行时加 arm | — |

### 当前裁定（真实账本，74 条 v2 记录）

**NOT_ROUTABLE**：contest 类 74 条中 gpt-oss:20b 占 71，且 quality 分数在同类
task 内恒定（0.84），候选池无差异 → bandit 上线无收益预期。行动项：
1. 先让更多候选模型接 auto 流量积累样本（解除单模型主导）；
2. quality 打分公式需引入 per-request 区分度（目前同类 task 恒定，无信息量）；
3. 裁定变为 ROUTABLE/PARTIALLY 后，再经审批把 `bandit_linucb.LinUCBRouter`
   接入 auto 决策，并用 `inject_pseudo_obs` 从 usage.jsonl 做 warm-start。

### 逐项验证结论（2026-12-05 下午，真实账本数据）

| 候选改进 | 验证方法 | 结论 |
|---|---|---|
| dLinUCB 接入 auto 决策 | 账本 74 条回放 + 可路由性审计 | **不接**：NOT_ROUTABLE（gpt-oss 71/74 主导），bandit 无收益预期；模块保留待裁定转绿 |
| quality 打分加 per-request 区分度 | 排查打分链路 + 失败信号分布 | **不做**：quality 源自 model-spec 静态 by_task 正确率（设计使然）；账本 74 条全 200、无失败/重试信号可学，伪造抖动=加噪声 |
| 运行时 Welford 漂移检测（Mahoraga 式） | contest 耗时按天/时间序聚合 | **不做**：慢请求仅 2/74 孤立点（噪声非漂移），账本上线仅数小时无漂移事件；access-report 静态比对已覆盖 |
| **账本补 `up_attempts` 字段** | 排查 `_proxy` 重试/降级路径 | **已接入**：连接级重试（attempt=1 成功）此前完全不可见——账本只看 elapsed 无法区分"慢"和"重试过"，是任何在线质量修正/bandit reward 的数据盲区（ADP-HT 启发） |

`up_attempts` 说明：`_proxy` 内累计上游连接尝试总数（auto 降级换模 × 每轮连接重试），
`>1` 即发生过重试/降级；未走到上游的路径写 `null`（老行为不变）。纯加法改动，
重启网关后生效。

### 论文清单（PDF 存于 WorkBuddy 工作区 papers-llm-routing/）

- **RAP**（arXiv:2611.34825）：先审计可路由性，再谈路由收益
- **WISERouter**（arXiv:2607.23765）：约束上下文 bandit，ε-first 探索 + ALP 预算分配
- **ADP-HT**（arXiv:2611.05835）：尾部成本分位数估计，紧预算下任务完成数翻倍
- **OrcaRouter**（arXiv:2605.30736）：生产 LinUCB，40 维词法 + MiniLM 嵌入，reward = 质量−成本−延迟−罚分
- 参考：UniScale（2605.30898）、MetaRouter（2606.06178）、CoordRoute（2611.34161）、EWC-IA³（2612.04849，PEFT 遗忘几何，供 florr LoRA 线参考）

### 变更记录补充（2026-12-05 精读轮）

- 账本 v2 新增 `up_attempts` 字段（上游连接尝试总数，覆盖连接重试与 auto 降级换模）
- 账本 v2 新增 `reasoning_retry` 字段：推理空正文重发（max_tokens×4 兜底）此前完全
  不可见——账本只看到一条慢请求；access-report 已支持按模型统计两类重试
- 新增 `tools/bandit_linucb.py`（dLinUCB 算法件，未接线）与 `tools/routability_audit.py`（RAP 审计）
- 新增 `tests/test_bandit_linucb.py`（9 项断言）与 `tests/test_routability_audit.py`（5 项断言）
- `bandit_linucb` 的 `save_state/load_state` 补齐 `cost_meta` 持久化（此前重启即丢）

---

## 仓库来源 / Provenance

本仓库（**gateway**）由 `auto-florr` 仓库中的 `ollama-token-gateway/` 目录迁移而来（2026-10-14），即原项目中寄存的「openaiGateway」代码——一个 OpenAI 兼容的 token 网关，监听 `:3000` 做配额/限流，配套 `mem-guard.mjs` 设备内存守卫。

- **源**：`alexjingwen/auto-florr` 的 `main` 分支，与本地 `/Users/claw/.ollama-token-gateway/` 工作副本逐字节一致。
- **迁移约束**：本机 `github.com:443` 被代理拦截、仅 `api.github.com` 可达，故推送走 `tools/push-via-api.py`（Git Data API）。
- **未纳入**：`config.json`（含真实 token）、`certs/`、`clients/`、`logs/` 等运维密钥在 `.gitignore` 中，不随仓库分发。
- **服务端源码**：`token-gateway.py` 已纳入本仓库（单文件、纯标准库），`git clone` 后可直接运行；`tg_watchdog.py` 为可选的自愈模块。

## 挂机监控和回归测试

管理页的挂机卡片读取本机日志，优先显示最近活动的目录。独立面板代理默认关闭。需要嵌入页面时，先在入口限制访问者，再设置 `TG_FLORR_DASH_BASE=http://127.0.0.1:8787` 并重启网关。该代理允许未携带网关密钥的请求访问 `/florr/`、`/api/state` 和 `/shot`，可能包含截图。只应连接可信的本地服务。

测试文件是独立脚本，部分脚本会直接退出进程。请在仓库根目录逐个执行。集成测试会在回环地址启动临时服务。

```sh
for test in tests/test_*.py; do
  python3 "$test" || exit 1
done
```

排查断连时先运行 `tests/test_client_disconnect.py`。它会检查收到第一段 SSE 数据后关闭客户端能否及时释放上游连接。工具路由测试使用模拟模型，关闭了测试实例的内存门槛，生产配置不受影响。
