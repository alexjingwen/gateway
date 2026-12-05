"""能力维度实测：为每个候选模型判定 modality / vision / tools，输出 capability.json。

为什么需要它：此前 auto 只靠模型名里的 vl/vision 猜多模态，而本机唯一的视觉模型
qwen3.8-flash-next 名字里没有任何视觉关键字（它靠 gmlx 的 mmproj-F16.gguf 提供视觉），
带图请求因此被判给文本模型。能力属于硬约束，不能靠名字猜。

证据来源（按优先级）：
  1. gmlx 泳道：gmlx-serve.yaml 启用段里的 `mmproj:` 且文件真实存在
  2. Ollama 泳道：/api/show 返回的 capabilities（含 vision / tools）
  3. llama-server 泳道：start-local-lanes.py 启动命令是否带 --mmproj
  4. 以上都拿不到时：None（未知），由网关回退到名字特征，不擅自排除
"""
import datetime
import json
import pathlib
import re
import sys
import urllib.request

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import selected  # noqa: E402

HOME = pathlib.Path.home()

OUT = HERE / "capability.json"
GMLX_YAML = HOME / ".ollama-token-gateway/gmlx-serve.yaml"
LANES_PY = HOME / ".ollama-token-gateway/tools/start-local-lanes.py"


def _expand(p: str) -> pathlib.Path:
    return pathlib.Path(p.replace("~", str(HOME))).expanduser()


def _gmlx_mmproj():
    """返回 (是否挂载, 证据文本)；注释段里的 mmproj 不算。"""
    if not GMLX_YAML.exists():
        return None, f"{GMLX_YAML} 不存在"
    found = []
    for line in GMLX_YAML.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^\s*mmproj:\s*(.+?)\s*$", line)
        if m:
            found.append(m.group(1).strip().strip('"\''))
    if not found:
        return False, "gmlx-serve.yaml 启用段无 mmproj"
    ok = [p for p in found if _expand(p).exists()]
    if ok:
        return True, f"gmlx 启用段挂载 {', '.join(ok)}（文件存在）"
    return False, f"gmlx 启用段声明 {', '.join(found)} 但文件不存在"


def _ollama_caps(host: str, model: str):
    try:
        req = urllib.request.Request(
            host.rstrip("/") + "/api/show",
            data=json.dumps({"name": model}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read() or b"{}")
    except Exception as e:
        return None, f"/api/show 失败: {e}"
    caps = data.get("capabilities")
    if not isinstance(caps, list) or not caps:
        return None, "/api/show 未返回 capabilities"
    return [str(c).lower() for c in caps], f"Ollama /api/show capabilities={caps}"


def _llama_mmproj():
    """llama-server 只有显式 --mmproj 才支持视觉；仅有同目录文件不算。"""
    if not LANES_PY.exists():
        return None, f"{LANES_PY} 不存在"
    txt = LANES_PY.read_text(encoding="utf-8")
    if "--mmproj" in txt:
        m = re.search(r"--mmproj[^\n]*", txt)
        return True, f"启动命令含 {m.group(0).strip()[:120] if m else '--mmproj'}"
    return False, "start-local-lanes.py 启动命令无 --mmproj（同目录也无加载）"


def main():
    caps_gmlx, ev_gmlx = _gmlx_mmproj()
    caps_lanes, ev_lanes = _llama_mmproj()
    out = {}
    for key, m in selected().items():
        lane, host, mid = m["lane"], m["host"], m["id"]
        vision, tools = None, None
        ev_v, ev_t = "未知", "未知"
        if lane == "flash":
            vision, ev_v = caps_gmlx, ev_gmlx
        elif host.rstrip("/").endswith((":11434", ":11436")):
            # 所有 Ollama 泳道都有 /api/show capabilities，不止第二实例
            caps, ev = _ollama_caps(host, mid)
            vision = (True if caps and "vision" in caps else
                      (False if caps is not None else None))
            tools = (True if caps and "tools" in caps else
                     (False if caps is not None else None))
            ev_v, ev_t = ev, ev
        elif lane in ("mid", "light"):
            vision, ev_v = caps_lanes, ev_lanes
        if vision is True:
            modality = "image+text"
        elif vision is False:
            modality = "text"
        else:
            modality = "unknown"
        out[key] = {
            "id": mid,
            "modality": modality,
            "vision": vision,
            "tools": tools,
            "evidence": {
                "vision": ev_v,
                "tools": ev_t,
            },
        }
    # 只测子集时并入已有结果：能力是硬约束，缺一条就退化成"未知→按名字猜"
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text(encoding="utf-8")).get("models") or {}
        except Exception:
            prev = {}
        if prev:
            print("  并入已有 %d 条能力判定" % len(prev))
            prev.update(out)
            out = prev

    payload = {
        "schema": 1,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "method": {
            "vision": "gmlx 启用段 mmproj / Ollama capabilities / llama-server --mmproj",
            "tools": "Ollama capabilities；其余上游无能力接口时为 null（未知即放行）",
            "modality": "image+text / text / unknown；未知时网关回退名字特征",
        },
        "models": out,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print("saved", OUT)
    for key, v in out.items():
        print(f"{key:8s} modality={v['modality']:11s} vision={v['vision']!s:5s} tools={v['tools']!s:5s}  {v['evidence']['vision']}")


if __name__ == "__main__":
    main()
