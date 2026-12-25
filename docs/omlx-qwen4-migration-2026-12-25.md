# 变更说明：接入 oMLX 原生 MLX 引擎运行 Qwen4-35B-A3B（2026-12-25）

## 摘要

本机新增一条由 **oMLX 0.8.9**（原生 MLX 引擎，含 QSA / 门控残差专用 Metal 内核与 MTP 投机解码）托管的
`Qwen4-35B-A3B` 泳道，经网关 `:3000` 以模型别名 `qwen4-35b-a3b-omlx` 对外提供文本与图像能力；
在带图请求的 `auto` 路线上成为首选候选，并纳入 `supervisor` 看门狗巡检，进程被回收时可自动拉起。

| 项 | 值 |
|---|---|
| 变更日期 | 2026-12-25 |
| 影响范围 | 网关新增 1 条泳道（rank 92）+ `auto` 候选表 + `model-spec` + `supervisor` 巡检目标 |
| 未触碰 | `:8090`（125B 主泳道）、`:11439`（Qwen4 GGUF 回退）、`:11437`、`:11438`、`:11436`、`token-gateway.py` 源码 |
| 新增服务 | `:8000` oMLX serve（`127.0.0.1` 本机监听） |
| 新增磁盘 | 约 **36 GiB**（应用 405.7 MB + 权重 32.8 GiB） |
| 仓库内文件 | `tools/start-omlx.py`（新）、`tools/supervisor.py`、`model-spec/*`（7 个） |
| 仓库外配置 | `~/Library/LaunchAgents/com.token-gateway.server.plist`、`~/.ollama-token-gateway/config.json` |

---

## 一、背景与动机

1. Qwen4-35B-A3B（Apache-2.0）的部署此前只有 GGUF + llama.cpp 一条路径（`:11439`，32K 上下文、未启用 MTP）。
2. 2026-12-04 发布的 oMLX 0.8.5+ 为该架构补上了原生支持：QSA / 门控残差自定义 Metal kernel、
   Lightning MTP、`oQ4e` 量化格式；官方与社区实测显示同模型在 Apple Silicon 上有 1.3–2.6 倍解码加速。
3. 目标是在不触碰 125B 主泳道的前提下，把 Qwen4 以更快的推理路径接入网关，并使 `auto` 带图请求可用。

---

## 二、变更清单

### 2.1 引擎：oMLX v0.8.9

- 安装包 `oMLX-0.8.9-macos26-27.dmg`（405,651,272 B），
  SHA256 `a8d48a76ebf0253cea0bbca61ebe8d3c39af0c19877b63ffca7676080a6264f9`（与官方 release 摘要一致，下载后已校验）。
- 安装至 `/Applications/oMLX.app`，CLI shim 位于 `~/.omlx/bin/omlx`。
- 5 个预编译 Metal 内核包全部可用：`attention`、`lowbit`、`oqh`、`quant_matmul`、`sparse_index`。
- 启动参数：`omlx serve --model-dir ~/.omlx/models --host 127.0.0.1 --port 8000 --headless`。
- 选择预编译 DMG 而非 Homebrew `--with-custom-kernel`：本机仅有 CommandLineTools，无 `metal` 工具链，无法本地编译 Qwen4 依赖的内核。

### 2.2 权重：`mlx-community/Qwen4-35B-A3B-oQ4e-mtp`

- Revision `b2ba2a33a33b9885ec2795ad418bcf54735499d1`，Apache-2.0。
- 7 个 safetensors 分片 + 配套文件共 35,215,477,491 B（32.80 GiB），21 个文件，已逐文件 SHA256 校验。
- 落盘目录 `~/.omlx/models/Qwen4-35B-A3B-oQ4e-mtp`，无 `.aria2` 等下载残留。
- 含 `processing_qwen4.py` 等自定义 Python 文件，故需 `trust_remote_code=true`。

### 2.3 oMLX 模型设置（`~/.omlx/model_settings.json`）

通过 Admin API `PUT /admin/api/models/Qwen4-35B-A3B-oQ4e-mtp/settings` 写入：

| 设置项 | 值 | 说明 |
|---|---|---|
| `trust_remote_code` | `true` | 权重仓库自带 tokenizer / chat template 代码 |
| `model_alias` | `qwen4-35b-a3b-omlx` | 与网关泳道 model 字段一致 |
| `mtp_enabled` | `true` | 启用权重自带的 MTP 头（Lightning MTP） |
| `mtp_adaptive_max_depth` | `3` | 投机深度上限 3 |
| `enable_thinking` | `false` | 与 GGUF 回退端做同口径对照 |
| `qwen4_ple_ssd_offload` | **`false`** | 256 GB 内存可全量常驻 35 GB，offload 反而降速 |
| `a8_prefill_enabled` | **`false`** | 源码注明仅 M5+ 具备原生 INT8 张量加速，M3 Ultra 无收益且改变数值 |
| `turboquant_kv_enabled` | **`false`** | 无内存压力，KV 压缩会改变数值 |

后三项是对初始提案的**有意收紧**，依据为本机硬件与 v0.8.9 源码约束。

### 2.4 网关路由（`~/Library/LaunchAgents/com.token-gateway.server.plist`，该文件不在本仓库内）

```diff
 <key>TG_LANES</key>
-<string>flash=qwen3.8-flash-next|100|1@http://127.0.0.1:8090,gptoss=gpt-oss:20b|95|2@http://127.0.0.1:11436,mid=qwen3-30b-a3b|90|1@http://127.0.0.1:11437,light=qwen3-4b|85|1@http://127.0.0.1:11438</string>
+<string>flash=...|100|1@:8090,gptoss=...|95|2@:11436,qwen4omlx=qwen4-35b-a3b-omlx|92|1@http://127.0.0.1:8000,mid=...|90|1@:11437,light=...|85|1@:11438</string>
 <key>TG_LANE_NO_KEEPALIVE</key>
-<string>http://127.0.0.1:11437,http://127.0.0.1:11438</string>
+<string>http://127.0.0.1:11437,http://127.0.0.1:11438,http://127.0.0.1:8000</string>
```

- `rank=92` 位于 `gptoss(95)` 与 `mid(90)` 之间；`TG_LANE_NO_KEEPALIVE` 追加 `:8000`，避免网关对 33 GB 常驻模型做保活探测。
- 备份：同目录 `com.token-gateway.server.plist.bak-20261224-omlx`。
- 生效方式：`python3 ~/.ollama-token-gateway/tools/start-gateway.py` 优雅重启网关（仅重启 `:3000`）。

### 2.5 `model-spec` 与 `auto` 候选表

| 文件 | 变更 |
|---|---|
| `model-spec/spec_common.py` | 新增 `qwen4omlx` 定义（`id=qwen4-35b-a3b-omlx`、`:8000`、35B、`oQ4e`、1M 原生上下文） |
| `model-spec/capability.json` | 新增条目：`vision=true`、`tools=true` 及实测证据 |
| `model-spec/memory.json` | 新增条目：权重 35,221,034,500 B、监听进程 RSS 10,067,623,936 B |
| `model-spec/speed.json` | 新增条目：decode 5k = 124.55 tok/s、prefill 5k = 723.4 tok/s 等 |
| `model-spec/latency.json` | 新增条目：TTFT 中位 62.7 ms / p95 68.7 ms、短输出端到端 154.5 ms |
| `model-spec/quality_tasks.json` | 新增 418 题实测明细；其余 5 个模型数据保持完整（已核对未丢失） |
| `model-spec/model-spec.json` | 由 `add_model_spec.py qwen4omlx` 生成并重算归一化 |
| `~/.ollama-token-gateway/config.json` | `global.auto_quality` 中失效名 `qwen4-35b-a3b` → `qwen4-35b-a3b-omlx`（config.json 含密钥，被 `.gitignore` 排除，不入库） |

> 归一化副作用：新模型加入后基准分母变化，既有模型的 `speed` / `latency` 归一化分整体小幅下调
> （例如 gpt-oss latency 0.899 → 0.7495），**相对排序不变**。这属于预期内的重标定，不是性能变化。

### 2.6 看门狗：`tools/start-omlx.py`（新）与 `tools/supervisor.py`

- **`tools/start-omlx.py`**：幂等启动器，`omlx serve --model-dir ~/.omlx/models --host 127.0.0.1 --port 8000 --headless`；
  使用单例 `flock`（`~/.ollama-token-gateway/start-omlx.lock`）、剥离沙箱 `PYTHONPATH` shim、绕开代理探测 `/health`；
  支持 `--status` / `--dry-run`。
- **`tools/supervisor.py`**：
  - 新增目标常量 `OMLX = "http://127.0.0.1:8000"` 并加入 `DEFAULT_TARGETS`（巡检目标 5 → 6）；
  - `restart_cmd_map()` 无条件登记 `OMLX → start-omlx.py`（未登记时会回退到 `start-flash.py`，用 8090 的启动命令去拉 8000，比明确失败更糟）；
  - `--selftest` 增加 2 项断言（8000 用 start-omlx、8000 在默认目标中），共 20 项。

---

## 三、实测数据

### 3.1 与 GGUF 回退端（`:11439`）的 A/B（temperature=0，各 2 轮均值，排除冷启动）

| 场景 | oMLX `:8000` | GGUF `:11439` | decode 倍率 |
|---|---|---|---|
| 短文本（解释 MTP） | 107.4 tok/s（TTFT 0.066 s） | 49.8 tok/s（TTFT 0.102 s） | **2.16×** |
| 长文本（5 个优化器） | 111.8 tok/s（TTFT 0.090 s） | 42.6 tok/s（TTFT 0.133 s） | **2.62×** |
| 图像判读（几何形状） | 117.4 tok/s（TTFT 0.121 s） | 46.5 tok/s（TTFT 0.206 s） | **2.53×** |

图像端到端：0.64–0.76 s vs 2.32–3.32 s（**快 3.5–4.7 倍**）。两端均正确识别 256×256 测试图中的三个图元（红圆左上、绿三角中下、蓝方块右下）。

### 3.2 MTP 与内核实证

oMLX 日志：`MTP path activated`、`Qwen4 fused GDN prefill prework and norm-gate engaged`；
MTP 接受率 **62.5%–76.4%**，`tok/cycle` **2.0–2.33**。实现 decode 101–135 tok/s，与客户端测量一致。

### 3.3 `model-spec` 口径实测

| 维度 | 数值 |
|---|---|
| speed | tiny 133.3 / 1k 146.6 / **5k 124.6** / 15k 129.9 tok/s；5k prefill 723.4 tok/s |
| latency | TTFT 中位 62.7 ms、p95 68.7 ms、短输出端到端 154.5 ms |
| quality（418 题，325 s） | contest 0.75 / code 0.93 / agent_text 0.84 / agent_ocr 0.875 → 加权 **0.8397** |
| capability | `vision=true`、`tools=true` |
| memory | 权重 35.2 GB、RSS 9.38 GiB、footprint 35.2 GB |
| decision | quality 0.8397 / speed 1.0 / latency 1.0 / memory 0.7832 |

### 3.4 经网关 `:3000` 的端到端回归

| 用例 | 结果 |
|---|---|
| `model=qwen4-35b-a3b-omlx` 文本 | 0.287 s，12 tokens，答「模型一次预测多个后续Token，而非仅预测下一个。」 |
| `model=qwen4-35b-a3b-omlx` 图像 | 1.008 s，69 tokens，三图元判读正确 |
| `model=auto` 带图请求 | **3/3 命中 `qwen4-35b-a3b-omlx @ :8000`**，判读正确 |
| `model=auto` 短文本 / 代码 / 带 tools | 仍由 `gpt-oss:20b @ :11436` 胜出（quality 0.94 / code 0.99） |
| `/v1/models` | 已列出 `qwen4-35b-a3b-omlx`（共 12 个） |
| `auto` 候选数 | 6 → 7 |

### 3.5 守护回归

- `supervisor.py --selftest`：20 项全通过。
- 真实故障恢复：12:45:46 向 `:8000`（PID 41444）发 SIGTERM → 12:48:28 由 watchdog 拉起新进程 PID **41410**，`/health` 200、
  `/v1/models` 别名正常；`watchdog-restart.log` 记录「端口无监听（连续 3 次探测失败）→ ✅ 服务就绪 http://127.0.0.1:8000 (pid [41410])」。
- 稳态恢复窗口估算：3×10 s 探测 + 约 10 s 启动 ≈ **33 s**（本次实测耗时较长是因为新 supervisor 仍处 150 s 启动宽限期）。
- 不变式：重启前后 `:8090`、`:11436`、`:11437`、`:11438`、`:11439`、`:3000` 的监听 PID 全部未变。

---

## 四、部署与回滚

### 4.1 首次部署（从零）

1. 安装 oMLX：下载并校验上表 DMG → 挂载 → 复制 `oMLX.app` 至 `/Applications`。
2. 下载权重：镜像（ModelScope `mlx-community/Qwen4-35B-A3B-oQ4e-mtp`）拉取到 `~/.omlx/models/`，逐文件校验 SHA256。
3. 应用 2.3 节模型设置（Admin API，会话 cookie 由 `~/.omlx/settings.json` 的 `auth.secret_key` 签名）。
4. 按 2.4 节修改 plist，备份后 `python3 tools/start-gateway.py` 重启网关。
5. 按 2.5 节更新 `config.json` 的 `auto_quality` 与 `model-spec/*`。
6. 部署 `tools/start-omlx.py` 与 `tools/supervisor.py`，重启 supervisor 加载新目标。

### 4.2 回滚

| 回滚范围 | 操作 |
|---|---|
| 取消 `auto` 优选 | 把 `config.json` 的 `global.auto_quality` 改回 `qwen4-35b-a3b` 并重启网关 |
| 取消网关泳道 | 用 `plist.bak-20261224-omlx` 还原 plist 后重启网关（`:8090` 等不受影响） |
| 取消守护 | 从 `supervisor.py` 的 `DEFAULT_TARGETS` 与 `restart_cmd_map()` 移除 `OMLX` 项，恢复 `supervisor.py.bak-*` |
| 彻底移除引擎 | 停止 `:8000` 进程，删除 `~/.omlx/models/Qwen4-35B-A3B-oQ4e-mtp`（回收 32.8 GiB）与 `/Applications/oMLX.app` |

---

## 五、已知问题与偏差

1. **思考前缀残留**：oMLX 端即便 `enable_thinking=false`（含请求级 `preserve_thinking=false`），输出仍带「当前思考：…」前缀并计入 `content`；GGUF 端可正常关闭。属 oMLX 对该权重自定义 processor 的已知行为，后续排查。
2. **文本不完全逐字一致**：oQ4e 与 UD-Q4_K_XL 量化及模板差异，长文本相似度约 0.47；不要求逐字一致，已以任务质量分对齐（0.8397 vs 0.7417 加权，分族互有高低）。
3. **官方性能数据不可外推**：官方 M5 Ultra 277.6 tok/s 系 M5 硬件（1.2 TB/s 带宽 + GPU Neural Accelerator）实测；本机 M3 Ultra（819 GB/s）实测 decode 约 125–147 tok/s，符合官方基准库同款 M3 Ultra 记录（TG 130–190 tok/s）。
4. **`huggingface.co` 与 `hf-mirror.com` 不可用**：前者经代理 502，后者约 15 GB 后限速至 0.12 MB/s；本次改走 ModelScope 同名仓库（实测 388 MB/s）。`hf` CLI 在本沙箱因 `.gitignore.lock` 文件锁阻塞，改用 aria2c + 校验脚本。
5. **oMLX 进程曾被一次性回收**：后台拉起方式不当会被回收且日志无报错；已由 `start-omlx.py`（`start_new_session=True`）与 watchdog 兜底，本次回归已实测。
6. **`BENCH_ONLY` 不合并旧结果**：`bench_quality_tasks.py` 在过滤模式下会覆盖 `quality_tasks.json` 为单模型；本次已从备份合并恢复 6 个模型明细。后续若复测需注意备份。

---

## 六、不变式

- `:8090`（Qwen3.8-Flash-Next 125B 主泳道）与 `:11439`（Qwen4 GGUF 回退）在本次全部操作中**未被重启或修改**。
- `token-gateway.py` 源码**无改动**；本次只改配置、`model-spec` 数据与守护脚本。
- `config.json`、plist 等含环境相关配置不入公开仓库，本文档仅记录其 diff。
