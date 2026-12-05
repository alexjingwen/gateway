"""判据精确化层：结论优先、边界严格、数字独立出现。

旧判据（bench_quality.check）有四个已知的假阳性来源，题量小的时候被噪声掩盖，
题量上来以后会直接抬高分数：

1. number：取全文最后一个数。推导里出现期望数字即可命中，哪怕结论是别的数。
2. choice：取全文最后一个独立的 A-D 字母。末尾复述选项会取到错字母。
3. exact：用 endswith 兜底。"不是 object" 也 endswith("object")。
4. contains：纯子串。"150" 会命中 "1500"，"1/6" 会命中 "11/60"。

这里的原则是「有明确结论时以结论为准，不给全文兜底」：模型写出了结论行，
就用结论行的值判分；写不出来才退回旧行为——不能因为回答啰嗦就把对的判错。

判定前先做和旧判据相同的归一化（去空格/换行/反引号），保留旧判据能过的形态
（"[1, 2, 3]" 对 "[1,2,3]"、"then()" 对 "then"）；边界类检查另用保留空格的 raw 串。
"""
import re

from bench_quality import normalize

# 结论标记。中文里"所以/因此"通常真的带结论，保留；纯英文的 "so" 太泛，不收。
CONC = re.compile(
    r"(?:答案是|答案为|最终答案|答案|结果(?:是|为)|因此|所以|故|"
    r"answer\s+is|the\s+answer\s+is|answer:|therefore)",
    re.I)

# 强标记：标记后面的片段才是答案本身。"结果是 1，...，和是 2.5" 这种
# 同句多结果不算强标记，否则会取到中间值。
STRONG = re.compile(
    r"(?:答案是|答案为|最终答案|answer\s+is|the\s+answer\s+is|answer:)", re.I)

_NUM = re.compile(r"-?\d+(?:\.\d+)?")

# LaTeX 分数：gpt-oss 习惯输出 \dfrac{3}{8}，按纯文本比会把"答对"判成"答错"
_FRAC = re.compile(r"\\(?:d|t)?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")


def _latex(s):
    """把 \\frac{a}{b} / \\dfrac{a}{b} / \\tfrac{a}{b} 还原成 a/b。"""
    return _FRAC.sub(r"\1/\2", s or "")

# 选项复述形态："A. 一定是  B. 不一定" —— 出现 2 个以上说明在抄选项，没有作答
_OPTS = re.compile(r"(?:^|[\s(（])[a-d]\s*[.、)）]", re.I)


def _lines(answer):
    return [ln.strip() for ln in (answer or "").splitlines() if ln.strip()]


def _last_num(s, spaced=False):
    if spaced:
        eqs = re.findall(r"=\s*(-?\d+(?:\.\d+)?)", s)
        nums = eqs or _NUM.findall(s)
    else:
        eqs = re.findall(r"=(-?\d+(?:\.\d+)?)", s)
        nums = eqs or _NUM.findall(s)
    return nums[-1] if nums else None


def _first_num(s, spaced=True):
    eqs = re.findall(r"=\s*(-?\d+(?:\.\d+)?)", s)
    if eqs:
        return eqs[-1]
    nums = _NUM.findall(s)
    return nums[0] if nums else None


def _strong_value(line):
    """强标记之后片段里的值：有等号取等号后的数，否则取第一个数。

    "答案是 3（即 1+2）" 取 3，不取末尾的 2——答案写在前面时，后面的括注
    多半是验算，取最后一个数会把正确答案判错。
    """
    ms = list(STRONG.finditer(line))
    if not ms:
        return None
    return _first_num(line[ms[-1].end():])


def _conclusion_value(answer):
    """从整段回答里取结论值；取不到返回 None。

    分两步：先找最后一条强标记行（答案常在标记的下一行，如 "答案是：" + "**8**"），
    没有强标记再找最后一条弱标记行。向后最多看 3 行，避免跨段乱抓。
    """
    lines = _lines(answer)
    for pat in (STRONG, CONC):
        idxs = [i for i, ln in enumerate(lines) if pat.search(ln)]
        if not idxs:
            continue
        i = idxs[-1]
        v = _strong_value(lines[i]) if pat is STRONG else _last_num(lines[i], spaced=True)
        if v is not None:
            return v
        for ln in lines[i + 1:i + 4]:
            v = _last_num(ln, spaced=True)
            if v is not None:
                return v
        # 标记行本身没数、后面也没有：向前一行找（"所以：\n\n3" 的变体）
        if i > 0:
            v = _last_num(lines[i - 1], spaced=True)
            if v is not None:
                return v
    return None


def _num_eq(a, e):
    try:
        return abs(float(a) - float(e)) < 1e-6
    except (TypeError, ValueError):
        return False


def _negated(a, e, radius=4):
    """e 是否只出现在否定语境里（"不是 X"/"并非 X"）。"""
    if not e or e not in a:
        return False
    i = a.find(e)
    while i >= 0:
        left = a[max(0, i - radius):i]
        if not any(n in left for n in ("不是", "并非", "而不是", "不能", "没有")):
            return False
        i = a.find(e, i + 1)
    return True  # 只出现在否定语境里


def _token_hit(raw, e):
    """e 作为独立片段出现：前后不能紧邻字母/数字/小数点。

    中文没有词边界，故仅对纯 ASCII 的 expected 生效；"北京" 仍用子串。
    """
    if not e:
        return False
    if re.fullmatch(r"[\x00-\x7f]+", e):
        pat = r"(?<![0-9a-z_.])" + re.escape(e) + r"(?![0-9a-z_])"
    else:
        pat = re.escape(e)
    return re.search(pat, raw) is not None


def _line_exact(answer, e):
    """逐行找答案本体：markdown 代码块/加粗行里单独成行的答案也算对。

    gpt-oss 这类模型会把结果写成
        ```python
        ['12', '3']
        ```
    —— 整段 endswith 不成立（后面还有解释），但它确实给出了正确答案。
    只在该行以 e 结尾、且前面只剩结论词（是/为/：）时接受，避免
    "不是 object" 或 "答案不是 3" 被放过。
    """
    for ln in _lines(answer):
        l = normalize(ln).rstrip(".。;；,，:：")
        if not l:
            continue
        if l == e:
            return True
        if l.endswith(e) and not _negated(l, e):
            pre = l[:-len(e)]
            if pre == "" or pre.endswith(("是", "为", "=", "→")):
                return True
            if len(pre) <= 3 and not re.search(r"[0-9a-z]", pre):
                return True
    return False


def check(answer, expected, kind):
    raw = (answer or "").strip().lower()
    a = normalize(answer)
    e = normalize(expected)
    if not a:
        return False

    if kind == "number":
        v = _conclusion_value(answer)
        if v is not None:
            # 结论已明示：只认结论，不拿正文里的数字兜底
            return _num_eq(v, e)
        return _num_eq(_last_num(a), e)

    if kind == "choice":
        pick = re.findall(
            r"(?:答案|选项|应选|选择|选)\s*[:：为是]?\s*([a-d])\b", raw)
        if pick:
            return pick[-1] == e
        # 没有作答标记：出现 2 个以上 "A." 编号就当成在复述选项（未作答）
        if len(_OPTS.findall(raw)) >= 2:
            return False
        found = re.findall(r"\b([a-d])\b", raw)
        return bool(found and found[-1] == e)

    if kind == "exact":
        if a == e:
            return True
        # 方法名题：scrollTo() / page.scrollTo() / scrollTo 都算
        a2 = a.rstrip("()")
        if a2 == e or a2.endswith("." + e):
            return True
        if _line_exact(answer, e):
            return True
        # 结论行里有独立 token 即可（"答案是 None"/"输出：FF"）
        conc = " ".join(ln for ln in _lines(answer) if CONC.search(ln)).lower()
        if conc and _token_hit(conc, e) and not _negated(conc, e):
            return True
        if a.endswith(e) and not _negated(raw, e):
            # 只挡住 "not object"/"不是 object" 这类粘连否定
            prefix = a[:-len(e)] if e else ""
            if not re.search(r"(?:^|[^a-z])(?:not|no|never)$|(?:不是|并非|而不是)$", prefix):
                return True
        return bool(re.search(r"(?:答案是|结果为|等于|输出)" + re.escape(e) + r"$", a))

    if kind == "contains":
        # 空格敏感的片段（"LIMIT 10"、"tail -n 20"）必须在 raw 里找：
        # normalize 会删空格，拿它去 raw 里找永远不中。
        er = (expected or "").strip().lower()
        if not e:
            return False
        # 引号不算内容差异：grep "error" 与 grep error 是同一答案
        # LaTeX 分数还原成 a/b，否则 \dfrac{3}{8} 会被判成没答
        raw_q = _latex(re.sub(r"[\"'`]", "", raw))
        conc = _latex(" ".join(ln for ln in _lines(answer) if CONC.search(ln)).lower())
        if conc and er in conc and not _negated(conc, er):
            return True
        if re.fullmatch(r"-?\d+(?:\.\d+)?", e):
            # 纯数字片段必须独立出现：150 不能命中 1500，0.5 不能命中 10.5
            return re.search(r"(?<![\d.])" + re.escape(e) + r"(?![\d.])", _latex(a)) is not None
        if _negated(raw, er):
            return False
        return _token_hit(raw_q, er)

    return False
