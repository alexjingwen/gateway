"""precise_check 的判据单测：每条都是"旧判据会错、新判据要判对"的具体样本。"""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from bench_quality import check as old_check
from precise_check import check as new_check

CASES = [
    # (答案, 期望, 类型, 应为)
    # --- number：结论 vs 正文 ---
    ("1+2+3=6，所以答案是 3。", "3", "number", True),
    ("1+2+3=6，所以答案是 6。", "3", "number", False),
    ("先算 3。再修正：答案是 5。", "3", "number", False),
    ("先算 3。再修正：答案是 5。", "5", "number", True),
    ("答案是 1500", "150", "number", False),          # 数字必须整体相等（数值比较）
    ("答案是 0.5", "0.5", "number", True),
    ("答案是 -7", "-7", "number", True),
    ("答案是 3.50", "3.5", "number", True),            # 数值比较容忍尾零
    ("不确定", "3", "number", False),
    ("所以 12", "12", "number", True),                 # 结论行只有数字
    ("a(3)=7，因此 a(4)=15", "15", "number", True),
    # --- choice ---
    ("A. 一定是  B. 不一定。答案是 B", "B", "choice", True),
    ("A. 一定是  B. 不一定", "B", "choice", False),     # 只复述选项、未作答
    ("A. 一定是  B. 不一定", "A", "choice", False),     # 同上，复述不该算答对
    ("答案：C", "C", "choice", True),
    ("我选择 D 项", "D", "choice", True),
    ("选 A，不是 B", "A", "choice", True),
    ("选 B，不是 A", "A", "choice", False),
    # --- exact ---
    ("object", "object", "exact", True),
    ("typeof null 返回 object", "object", "exact", True),
    ("不是 object", "object", "exact", False),
    ("not object", "object", "exact", False),
    ("答案是 None", "None", "exact", True),
    ("答案是 Nonesuch", "None", "exact", False),       # 旧 endswith 会放过
    ("FF", "FF", "exact", True),
    ("0x1f 转成十进制是 31，十六进制是 FF", "FF", "exact", True),
    # --- exact：markdown 代码块里的答案（gpt-oss 的真实回答形态） ---
    ("`re.findall` 的结果是：\n\n```python\n['12', '3']\n```\n\n它会返回所有连续数字序列。",
     "['12','3']", "exact", True),
    ("`[x*x for x in range(6) if x%2==1]` 生成的是 **[1, 9, 25]**。\n\n- `range(6)` 产生 0, 1",
     "[1,9,25]", "exact", True),
    ("`dict(a=1)` 生成的字典是：\n\n```python\n{'a': 1}\n```", "{'a':1}", "exact", True),
    ("结果是：\n\n```\n(1, 3)\n```", "(1,3)", "exact", True),
    ("这题答案是 3，不是 object", "object", "exact", False),
    # --- contains：LaTeX 分数 ---
    ("所以最简分数为 \\(\\boxed{\\dfrac{3}{8}}\\)。", "3/8", "contains", True),
    ("\\[ P = \\frac{6}{16} = \\frac{3}{8} \\]", "3/8", "contains", True),
    ("\\[ \\frac{6}{16} \\]", "3/8", "contains", False),
    # --- contains：引号不影响判定 ---
    ('grep "error" filename', "grep error", "contains", True),
    ("grep 'error' 文件名", "grep error", "contains", True),
    ("grep -i error <文件名>", "grep error", "contains", False),
    ("共 1500 个", "150", "contains", False),          # 旧子串会命中
    ("共 150 个", "150", "contains", True),
    ("概率是 11/60", "1/6", "contains", False),
    ("答案是 4/9", "4/9", "contains", True),
    ("不是北京", "北京", "contains", False),
    ("中国首都是北京", "北京", "contains", True),
    ("应使用 git reset --soft HEAD~1 命令", "git reset --soft HEAD~1", "contains", True),
    ("应使用 git reset --soft HEAD~2 命令", "git reset --soft HEAD~1", "contains", False),
]

bad = 0
for ans, exp, kind, want in CASES:
    got = new_check(ans, exp, kind)
    old = old_check(ans, exp, kind)
    flag = "ok" if got == want else "FAIL"
    if got != want:
        bad += 1
    print("%-4s new=%-5s old=%-5s want=%-5s  [%s] %r -> %r"
          % (flag, got, old, want, kind, ans[:40], exp))
print("\n%d/%d passed (旧判据在这些样本上错 %d 条)"
      % (len(CASES) - bad, len(CASES),
         sum(1 for ans, exp, kind, want in CASES if old_check(ans, exp, kind) != want)))
sys.exit(1 if bad else 0)
