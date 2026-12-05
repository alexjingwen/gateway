"""维度二：token 质量实测。

两部分：
  A. 客观题 30 道，答案程序化核对（数学/逻辑/事实/代码/指令遵循）
  B. 主观题 4 道，用 flash 盲评（随机化标签顺序，避免模型自评偏差）

质量分 = 0.75 × objective_acc + 0.25 × judge_norm
局限：judge 是 flash 本身，它在被测集合内；盲评降低但不消除偏差，
所以权重只给 0.25，且两个分量都原样保留在 spec 中供复核。
"""
import json
import pathlib
import random
import re
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from spec_common import MODELS, NO_THINK, chat, text_of

# ---------------- 客观题 ----------------
# check: number | choice | exact | contains | jsonok
OBJECTIVE = [
    ("math01", "计算 12345 × 6789。只输出数字。", "83810205", "number"),
    ("math02", "17 除以 5 的余数是多少？只输出数字。", "2", "number"),
    ("math03", "2 的 10 次方加 3 的 4 次方等于多少？只输出数字。", "1105", "number"),
    ("math04", "1/3 加 1/6 等于多少？用小数表示，保留一位小数。", "0.5", "number"),
    ("math05", "等差数列 1, 4, 7, 10 ... 的第 20 项是多少？只输出数字。", "58", "number"),
    ("math06", "若 f(x)=2x+1，则 f(f(3)) 等于多少？只输出数字。", "15", "number"),
    ("reas01", "一个圆的半径是 3，面积是多少？用 π 表示，只输出形如 9π 的答案。", "9π", "contains"),
    ("reas02", "某商品原价 100 元，先涨价 20% 再降价 20%，最终价格是多少元？只输出数字。", "96", "number"),
    ("reas03", "有 5 个人两两握手一次，共握手多少次？只输出数字。", "10", "number"),
    ("reas04", "数列 2, 6, 12, 20, 30, ? 的下一项是多少？只输出数字。", "42", "number"),
    ("logic01", "所有 A 都是 B；有些 C 是 A。以下哪项必然为真？只输出选项字母。A. 所有 C 都是 B  B. 有些 C 是 B  C. 所有 B 都是 C  D. 有些 A 不是 B", "B", "choice"),
    ("logic02", "命题 P→Q 为真，且 Q 为假。据此可以必然推出什么？只输出选项字母。A. P 为真  B. P 为假  C. Q 为真  D. 无法确定", "B", "choice"),
    ("logic03", "掷一枚公平骰子两次，点数和为 7 的概率是多少？用分数表示。", "1/6", "contains"),
    ("logic04", "三个盒子分别标着「苹果」「橙子」「混合」，全部标错。只从一个盒子取一个水果就能确定所有标签。应该从哪个盒子取？只输出选项字母。A. 苹果  B. 橙子  C. 混合", "C", "choice"),
    ("logic05", "如果「有些鸟会飞」为真，以下哪项必然为假？只输出选项字母。A. 所有鸟都会飞  B. 有些鸟不会飞  C. 所有鸟都不会飞  D. 没有鸟会飞", "D", "choice"),
    ("fact01", "水的化学式是什么？只输出化学式。", "h2o", "exact"),
    ("fact02", "太阳系中体积最大的行星是哪一颗？只输出名称。", "木星", "contains"),
    ("fact03", "HTTP 状态码 404 表示什么？只输出两个英文单词。", "notfound", "exact"),
    ("fact04", "Python 中 len('hello') 的返回值是多少？只输出数字。", "5", "number"),
    ("fact05", "中国首都是哪座城市？只输出城市名。", "北京", "contains"),
    ("fact06", "二进制 101101 转换为十进制是多少？只输出数字。", "45", "number"),
    ("code01", "Python 表达式 sum([1,2,3]) 的结果是多少？只输出数字。", "6", "number"),
    ("code02", "Python 表达式 len([x for x in range(10) if x % 2 == 0]) 的结果是多少？只输出数字。", "5", "number"),
    ("code03", "Python 表达式 'abc'.upper() 的结果是什么？只输出大写字母。", "abc", "exact"),
    ("code04", "Python 表达式 list(range(3))[::-1] 的结果是什么？只输出形如 [2, 1, 0] 的列表。", "[2,1,0]", "exact"),
    ("code05", "以下 Python 代码输出什么？def f(): return [i*i for i in range(4)]；print(f())。只输出列表，形如 [0, 1, ...]。", "[0,1,4,9]", "exact"),
    ("instr01", "只输出数字 42，不要输出任何其他字符。", "42", "number"),
    ("instr02", "把 HELLO 转成小写，只输出转换后的字符串。", "hello", "exact"),
    ("instr03", "以下哪个数既是偶数又是质数？只输出数字。2, 4, 7, 9", "2", "number"),
    ("instr04", "只输出「完成」两个字。", "完成", "contains"),
]

SUBJECTIVE = [
    ("sub01", "用约 100 字解释：为什么 MoE 模型在推理时比同总参数量的 dense 模型更快？"),
    ("sub02", "写一个 Python 函数判断字符串是否为回文，并说明需要处理的边界情况。"),
    ("sub03", "解释分布式系统的 CAP 定理，并指出一个常见误解。"),
    ("sub04", "把这句话改写成面向非技术用户的版本：「通过 KV cache 复用已计算的注意力键值，降低自回归解码的重复开销。」"),
]


def answer_of(payload):
    """取模型答案文本。

    Ollama 的 gpt-oss 模板把全部生成放进 reasoning 字段、content 恒为空，
    所以必须回退；否则会把它误判成 0 分。
    """
    msg = payload["choices"][0]["message"]
    txt = msg.get("content") or ""
    if not txt.strip():
        txt = msg.get("reasoning") or msg.get("reasoning_content") or ""
    # 部分 Ollama 模板（实测 gemma4）把结束符漏进 content，如 "ok<|im_end|>"；
    # 不清掉会被判成答错，是纯粹的口径污染。
    txt = re.sub(r"<\|[^|>]{1,32}\|>", "", txt)
    return txt.strip()


def normalize(s):
    s = (s or "").strip().lower()
    s = s.replace("，", ",").replace("。", ".").replace(" ", "").replace("\n", "")
    s = re.sub(r"[`*\"'“”]", "", s)
    return s


def check(answer, expected, kind):
    a = normalize(answer)
    e = normalize(expected)
    if not a:
        return False
    if kind == "number":
        # 推导型回答会先写算式再给结果：优先取等号后最后一个数，
        # 否则取文本中最后一个数。取"第一个"会把 12345×6789=... 误判成 12345。
        eqs = re.findall(r"=\s*(-?\d+(?:\.\d+)?)", a)
        nums = eqs or re.findall(r"-?\d+(?:\.\d+)?", a)
        if not nums:
            return False
        try:
            return abs(float(nums[-1]) - float(e)) < 1e-6
        except ValueError:
            return False
    if kind == "choice":
        # 取最后一个独立 A-D 字母（推导里可能先复述题干选项）
        found = re.findall(r"\b([abcd])\b", a)
        return bool(found and found[-1] == e)
    if kind == "exact":
        # 严格匹配或"答案是 X"/以 X 结尾，兼顾啰嗦但答案正确的回答
        if a == e or a.endswith(e):
            return True
        return bool(re.search(r"(?:答案是|结果为|等于|输出)\s*" + re.escape(e) + r"$", a))
    if kind == "contains":
        return e in a
    return False


def run_objective():
    out = {}
    for key in MODELS:
        rows = []
        t0 = time.time()
        for sid, q, expected, kind in OBJECTIVE:
            try:
                d, _ = chat(MODELS[key]["host"], MODELS[key]["id"],
                            [{"role": "user", "content": q}], max_tokens=256)
                ans = answer_of(d)
            except Exception as e:
                ans = "ERROR: %s" % e
            rows.append({
                "id": sid, "expected": expected, "answer": ans[:120],
                "ok": check(ans, expected, kind),
            })
        acc = sum(r["ok"] for r in rows) / len(rows)
        by_cat = {}
        for r in rows:
            cat = r["id"].split("0")[0]
            by_cat.setdefault(cat, []).append(r["ok"])
        out[key] = {
            "accuracy": round(acc, 4),
            "correct": sum(r["ok"] for r in rows),
            "total": len(rows),
            "by_category": {k: round(sum(v) / len(v), 3) for k, v in by_cat.items()},
            "elapsed_s": round(time.time() - t0, 1),
            "detail": rows,
        }
        print("  %-7s objective %2d/%d = %.1f%%  (%.0fs)" % (
            key, out[key]["correct"], len(rows), acc * 100, out[key]["elapsed_s"]),
            flush=True)
    return out


def run_subjective():
    # 先收集各模型对每题的回答
    answers = {}
    for key in MODELS:
        answers[key] = {}
        for sid, q in SUBJECTIVE:
            try:
                d, _ = chat(MODELS[key]["host"], MODELS[key]["id"],
                            [{"role": "user", "content": q}], max_tokens=420,
                            temperature=0.3)
                answers[key][sid] = answer_of(d)
            except Exception as e:
                answers[key][sid] = "ERROR: %s" % e
        print("  %s subjective answers collected" % key, flush=True)

    # flash 盲评：每题随机化标签顺序
    judge = MODELS["flash"]
    scores = {k: [] for k in MODELS}
    rng = random.Random(20261203)
    for sid, q in SUBJECTIVE:
        keys = list(MODELS)
        rng.shuffle(keys)
        labels = "ABCD"
        block = "\n\n".join("%s: %s" % (labels[i], answers[k][sid][:1400])
                            for i, k in enumerate(keys))
        prompt = (
            "你是严格的评审。以下是 4 个匿名回答，针对同一个问题。\n"
            "请按三个维度分别给 1-5 分整数：correct(事实正确)、complete(覆盖要点)、clarity(清晰简洁)。\n\n"
            "问题：%s\n\n回答：\n%s\n\n"
            "只输出严格 JSON，形如 {\"A\":{\"correct\":5,\"complete\":4,\"clarity\":5}, ...}，不要输出其他内容。"
        ) % (q, block)
        try:
            d, _ = chat(judge["host"], judge["id"],
                        [{"role": "user", "content": prompt}],
                        max_tokens=400, temperature=0.0)
            txt = answer_of(d)
            m = re.search(r"\{.*\}", txt, re.S)
            parsed = json.loads(m.group()) if m else {}
        except Exception as e:
            print("  judge %s ERROR %s" % (sid, e), flush=True)
            parsed = {}
        for i, k in enumerate(keys):
            v = parsed.get(labels[i]) or {}
            try:
                trio = [float(v.get(x, 0)) for x in ("correct", "complete", "clarity")]
            except (TypeError, ValueError):
                trio = [0, 0, 0]
            scores[k].append({
                "id": sid, "correct": trio[0], "complete": trio[1],
                "clarity": trio[2], "norm": sum(trio) / 15.0,
            })
        print("  judge %s done, parsed=%d" % (sid, len(parsed)), flush=True)

    out = {}
    for k, rows in scores.items():
        out[k] = {
            "judge_norm": round(sum(r["norm"] for r in rows) / len(rows), 4),
            "dims": {d: round(sum(r[d] for r in rows) / len(rows), 3)
                     for d in ("correct", "complete", "clarity")},
            "detail": rows,
        }
        print("  %-7s judge %.3f  %s" % (
            k, out[k]["judge_norm"], out[k]["dims"]), flush=True)
    return out, answers


def main():
    print("=== A. 客观题 ===", flush=True)
    obj = run_objective()
    print("=== B. 主观题盲评 ===", flush=True)
    sub, answers = run_subjective()

    result = {
        "schema": 1,
        "method": {
            "objective_weight": 0.75,
            "judge_weight": 0.25,
            "judge_model": "qwen3.8-flash-next (blind, shuffled labels)",
            "limitation": "judge 自身在被测集合内；盲评降低但不消除自评偏差，故权重仅 0.25",
            "thinking": "disabled for all models",
        },
        "models": {},
    }
    for k in MODELS:
        o = obj[k]["accuracy"]
        j = sub[k]["judge_norm"]
        result["models"][k] = {
            "objective_accuracy": o,
            "objective_detail": obj[k],
            "judge_norm": j,
            "judge_detail": sub[k],
            "quality_score": round(0.75 * o + 0.25 * j, 4),
        }
    path = pathlib.Path(__file__).parent / "quality.json"
    json.dump(result, open(path, "w"), indent=2, ensure_ascii=False)
    # 主观回答原文单独存，便于人工复核
    json.dump(answers, open(pathlib.Path(__file__).parent / "quality_answers.json", "w"),
              indent=2, ensure_ascii=False)
    print("saved", path, flush=True)
    print("=== 综合质量分 ===", flush=True)
    for k, v in sorted(result["models"].items(),
                       key=lambda x: -x[1]["quality_score"]):
        print("  %-7s quality=%.3f  obj=%.3f judge=%.3f" % (
            k, v["quality_score"], v["objective_accuracy"], v["judge_norm"]), flush=True)


if __name__ == "__main__":
    main()
