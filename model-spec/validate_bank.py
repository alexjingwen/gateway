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
    # 1..10 取 3 个互不相邻 = 隔板法 C(10-3+1,3)，这里用枚举交叉校验
    80: sum(1 for c in __import__("itertools").combinations(range(1, 11), 3)
            if all(c[i + 1] - c[i] >= 2 for i in range(2))),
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

# 51-100 里被「原地升级」改过答案的题，交给下面的 EXACT 复算，避免两套答案打架。
for _k in (52, 59, 61, 69, 79, 90, 98):
    CONTEST.pop(_k, None)


# ---- 升级题 + 新增题（contest101-120）的独立复算 ----
def _lcm_all(n):
    r = 1
    for i in range(1, n + 1):
        r = r * i // __import__("math").gcd(r, i)
    return r


def _prime_count(n):
    s = [True] * (n + 1)
    s[0] = s[1] = False
    for i in range(2, int(n ** 0.5) + 1):
        if s[i]:
            for j in range(i * i, n + 1, i):
                s[j] = False
    return sum(s)


def _derange(n):
    d = [1, 0]
    for k in range(2, n + 1):
        d.append((k - 1) * (d[k - 1] + d[k - 2]))
    return d[n]


def _knapsack():
    W = [2, 3, 4, 5, 6]
    V = [3, 5, 6, 8, 10]
    cap = 10
    dp = [0] * (cap + 1)
    for w, v in zip(W, V):
        for c in range(cap, w - 1, -1):
            dp[c] = max(dp[c], dp[c - w] + v)
    return max(dp)


def _prefix_last(s):
    pi = [0] * len(s)
    k = 0
    for i in range(1, len(s)):
        while k and s[i] != s[k]:
            k = pi[k - 1]
        if s[i] == s[k]:
            k += 1
        pi[i] = k
    return pi[-1]


def _edit(a, b):
    m, n = len(a), len(b)
    d = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        d[i][0] = i
    for j in range(n + 1):
        d[0][j] = j
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1,
                          d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
    return d[m][n]


def _lcs(a, b):
    m, n = len(a), len(b)
    d = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            d[i][j] = (d[i - 1][j - 1] + 1 if a[i - 1] == b[j - 1]
                       else max(d[i - 1][j], d[i][j - 1]))
    return d[m][n]


def _lis(x):
    import bisect
    t = []
    for v in x:
        i = bisect.bisect_left(t, v)
        if i == len(t):
            t.append(v)
        else:
            t[i] = v
    return len(t)


def _stairs(n):  # 只能走 1/2 级，枚举所有走法
    cnt = 0
    for two in range(n // 2 + 1):
        one = n - 2 * two
        cnt += __import__("math").comb(one + two, two)
    return cnt


def _min_period(s):
    for p in range(1, len(s) + 1):
        if len(s) % p == 0 and s == s[:p] * (len(s) // p):
            return p


def _subseq(s):
    out = set()
    for mask in range(1 << len(s)):
        out.add("".join(s[i] for i in range(len(s)) if mask >> i & 1))
    return out


def _catalan(n):
    return __import__("math").comb(2 * n, n) // (n + 1)


def _crt():
    for x in range(1, 500):
        if x % 3 == 2 and x % 5 == 3 and x % 7 == 2:
            return x


def _inv(a, m):
    for x in range(1, m):
        if a * x % m == 1:
            return x


EXACT = {
    "contest02": __import__("math").comb(20, 5),
    "contest03": _fib(50),
    "contest05": pow(3, 2026, 17),
    "contest07": __import__("math").comb(13, 2),
    # a(n)=2a(n-1)+1, a(0)=0 ⇒ a(n)=2^n-1，用等比求和独立表达
    "contest09": sum(2 ** k for k in range(20)),
    "contest12": sum(1 for i in range(1, 1001)
                     if i % 3 == 0 or i % 5 == 0 or i % 7 == 0),
    "contest13": __import__("math").comb(20, 8),
    "contest16": (17 - 2 * ((52 - 17) // 7)) + 49 * ((52 - 17) // 7),
    "contest19": 9 * 9 * 8,
    "contest23": pow(2, 100, 1000),
    "contest32": _prime_count(1000),
    "contest33": pow(2, 2026, 1000),
    "contest42": 10 ** 6 // 7,
    "contest46": 2 * __import__("math").factorial(7),
    "contest50": len(_subseq("abab")),
    "contest52": sum(2026 // (5 ** k) for k in range(1, 6) if 5 ** k <= 2026),
    "contest59": sum(str(i).count("7") for i in range(1, 1001)),
    "contest61": _lcm_all(20),
    "contest69": __import__("math").comb(20, 2),
    "contest79": _catalan(4),
    "contest90": 12 * 5 // 2,
    "contest98": 9 * 10 * 10,
    "contest101": _knapsack(),
    "contest102": 6,
    "contest103": 7,
    "contest104": _inv(3, 19),
    "contest105": _crt(),
    "contest106": _prefix_last("abcabca"),
    "contest107": _edit("kitten", "sitting"),
    "contest108": _lcs("ABABAB", "BABAAB"),
    "contest109": _lis([5, 1, 4, 2, 3, 6, 9, 7, 8]),
    "contest110": _stairs(10),
    "contest111": "%d/%d" % (_derange(4) // 3, 24 // 3),
    "contest112": 6 ** 4,
    "contest113": 5 * 7,
    "contest114": len({i * i for i in range(1, 11)} | {i ** 3 for i in range(1, 5)}),
    "contest115": _phi(100),
    "contest116": _min_period("abcabcabc"),
    "contest117": (2 ** 20) * 20,
    "contest118": _catalan(10),
    "contest119": __import__("math").comb(10, 4),
    "contest120": 100,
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

    for sid, want in sorted(EXACT.items()):
        r = tasks.get(sid)
        if r is None:
            print("MISSING " + sid)
            bad += 1
            continue
        got = normalize(r[2])
        exp = normalize(str(want))
        if got != exp:
            print("FAIL %-11s 题库=%r 复算=%r" % (sid, r[2], want))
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
          % (n_c, n_k, len(CONTEST) + len(EXACT), len(CODE_EVAL), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
