"""题库答案的独立复算门禁。

题库里的 expected 是手写的，手写就会错；错一个答案等于给所有模型白送/白扣一分。
这里用「枚举/公式/真跑解释器」三条独立路径重算一遍，与题库里的答案比对：

  contest51-100  枚举或解析公式（不引用题库里的任何数字）
  code*          能 eval 的直接在本地 Python 里求值（JS/SQL/Git 靠规范，只做格式校验）

用法：python3 validate_bank.py
"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
import bench_quality_tasks as B  # noqa: E402
from bench_quality import normalize  # noqa: E402

# ---- contest 独立复算 ----
def _phi(n):
    r, m, p = n, n, 2
    while p * p <= m:
        if m % p == 0:
            while m % p == 0:
                m //= p
            r -= r // p
        p += 1
    if m > 1:
        r -= r // m
    return r


def _fib(k):  # F(1)=F(2)=1
    a, b = 1, 1
    for _ in range(k - 1):
        a, b = b, a + b
    return a


def _cat(n):
    from math import comb
    return comb(2 * n, n) // (n + 1)


CONTEST = {
    51: pow(3, 2026, 7),
    52: sum(1000 // 5 ** k for k in range(1, 5)),
    53: _phi(1000),
    54: "1/2",
    55: _fib(11),
    56: __import__("math").comb(10, 2),
    57: sum(1 for i in range(1, 101) if i % 2 == 0 or i % 3 == 0 or i % 5 == 0),
    58: int("11111111", 2),
    59: sum(str(i).count("7") for i in range(1, 101)),
    60: __import__("math").gcd(1071, 462),
    61: __import__("math").lcm(*range(1, 11)),
    62: sum(1 for a in range(1, 7) for b in range(1, 7) for c in range(1, 7) if a + b + c == 10),
    63: "3/8",
    64: __import__("math").factorial(5),
    65: __import__("math").comb(12, 3),
    66: _cat(5),
    67: _cat(7),
    68: 10 * 9 // 2,
    69: 8 * 7 // 2,
    70: 9,
    71: __import__("math").factorial(5) // 2,
    72: sum(1 for n in range(1000, 10000) if sum(map(int, str(n))) == 4),
    73: 10,
    74: sum(1 for i in range(1, 101) if i % 3 == 0 and i % 4 != 0),
    75: len(str(2 ** 20)),
    76: 6 * 120,
    77: "13/28",
    78: _phi(50),
    79: _cat(3),
    80: _cat(5),
    81: __import__("math").comb(4, 2),
    82: sum(2 * n for n in range(1, 11)),
    83: 2 * 3 * 2,
    84: __import__("math").factorial(6) // (__import__("math").factorial(3) * 2),
    85: sum(p for p in (2, 3, 5, 7, 11, 13, 17, 19)),
    86: sum(1 for i in range(1, 1001) if i % 7 == 0 and i % 3 != 0),
    87: 6,
    88: sum(1 for v in range(16) if bin(v).count("1") % 2 == 0),
    89: sum(1 for i in range(1, 101) if i % 2 and i % 3 and i % 5),
    90: 8 * 3 // 2,
    91: __import__("math").comb(6, 2) * 9,   # D4=9
    92: 44,                                  # D5
    93: 4 * 8 * 7,
    94: sum(str(i).count("2") for i in range(1, 101)),
    95: sum(1 for i in range(1, 101)
            if sum(1 for d in range(1, i + 1) if i % d == 0) == 3),
    96: sum(str(i).count("9") for i in range(1, 1001)),
    97: "11/36",
    98: sum(1 for i in range(100, 1000) if str(i) == str(i)[::-1]),
    99: __import__("math").comb(6, 3),
    100: 2 ** 7 - 1,
}

# ---- code 表达式题：本地真跑 ----
CODE_EVAL = {
    51: "len(b'\\xff')",
    52: "bool(0.0)",
    53: "'abc'[1:]",
    54: "[1,2,3][-1]",
    55: "dict(a=1)",
    56: "sorted('cba')",
    57: "sum({1:2, 3:4}.values())",
    58: "'a'.join(['x','y'])",
    59: "range(3)[0]",
    60: "(lambda x: x+1)(2)",
    61: "f'{1:03d}'",
    62: "'Hello'.lower()",
    63: "type(1/2).__name__",
    64: "1 if [] else 2",
    65: "min([5,3,9])",
    66: "len(set('aabbcc'))",
    67: "'abc'.find('z')",
    68: "' a '.strip()",
    69: "[i for i in range(3)]",
    70: "str(3.0)",
    71: "int(True) + True",
    72: "5 // -2",
    73: "-7 % 3",
    74: "[1,2] * 2",
    75: "'a,b'.split(',')[1]",
    76: "len(range(1,10,2))",
    77: "max('b','a')",
    78: "sorted([3,1], key=lambda x: -x)",
    79: "'abc' in 'xabcx'",
    80: "list(zip([1,2],[3,4]))[0]",
    81: "2 + 3 * 4",
    91: "0.1 + 0.2 == 0.3",
    92: "len(list('ab'))",
    93: "(None if False else 5)",
    97: "isinstance(1, float)",
    99: "{1,2} | {2,3}",
    100: "sum([True, False, True])",
}


def main():
    tasks = {r[0]: r for r in B.TASKS}
    bad = 0

    for n, want in sorted(CONTEST.items()):
        r = tasks.get("contest%d" % n)
        if r is None:
            print("MISSING contest%d" % n)
            bad += 1
            continue
        got = normalize(r[2])
        exp = normalize(str(want))
        if got != exp:
            print("FAIL contest%-3d 题库=%r 复算=%r" % (n, r[2], want))
            bad += 1

    for n, expr in sorted(CODE_EVAL.items()):
        r = tasks.get("code%d" % n)
        if r is None:
            print("MISSING code%d" % n)
            bad += 1
            continue
        try:
            val = eval(expr, {"__builtins__": __builtins__})  # noqa: S307
        except Exception as e:  # noqa: BLE001
            print("FAIL code%-3d eval(%r) raised %s" % (n, expr, e))
            bad += 1
            continue
        got = normalize(r[2])
        exp = normalize(repr(val))
        if got != exp:
            print("FAIL code%-3d 题库=%r 实跑=%r (expr=%s)" % (n, r[2], val, expr))
            bad += 1

    # 其余 code 题（SQL/Git/Docker/HTTP）只校验答案形态
    for sid, q, expected, kind in B.TASKS:
        if not sid.startswith("code"):
            continue
        if not B.check(expected, expected, kind):
            print("FAIL %s 答案形态不合法: %r" % (sid, expected))
            bad += 1

    n_c = sum(1 for r in B.TASKS if r[0].startswith("contest"))
    n_k = sum(1 for r in B.TASKS if r[0].startswith("code"))
    print("\ncontest=%d code=%d；复算 %d + 实跑 %d 题，问题 %d 处"
          % (n_c, n_k, len(CONTEST), len(CODE_EVAL), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
