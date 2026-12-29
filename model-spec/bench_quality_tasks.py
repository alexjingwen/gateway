"""维度二扩展：token 质量按任务族分测。

用户场景分四族（不靠参数量或总分推断）：
  contest    竞赛解题：数学/信息学竞赛风格，算术、组合、递推、图、概率、算法计数
  code       代码工程：语言语义、调试、复杂度、工具链、代码补全
  agent_text 网页操控-文本接地：HTML/DOM/文字/浏览器 API，页面已被工具文本化
  agent_ocr  网页操控-视觉接地：从截图读取验证码/按钮/表单/数值，需真实图像输入

竞赛 120 题、代码 100 题、文本操控 150 题、图片 48 题，答案程序化核对。
agent_ocr 只对 capability.json 中 vision=true 的模型跑，其余记 N/A 而非 0 分。
分任务质量 = 该族客观题正确率；主观盲评只保留在总 quality 里，不进分族分
（主观题每族样本太少，且 judge 自身在被测集合内）。

输出 quality_tasks.json，由 run_spec.py 合并到 model-spec.json 的 quality.by_task。
"""
import argparse
import base64
import json
import os
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import MODELS, chat  # noqa: E402
from quality_snapshot import failed_groups, revision, row_group, save_snapshot  # noqa: E402
from bench_quality import answer_of, check  # noqa: E402
from precise_check import check as precise_check  # noqa: E402
from agent_text_extra import AGENT_TEXT_EXTRA  # noqa: E402
from agent_instr_tasks import (  # noqa: E402
    AGENT_INSTR_TASKS, AGENT_TOOLS, inline_tool_ok, toolcall_ok)


def task_check(answer, expected, kind):
    """精确判据，见 precise_check.py。

    旧实现先拿全文兜底、再看结论行，且 exact 用裸 endswith、contains 用纯子串，
    题量小的时候被噪声掩盖，题量上来会系统性抬高分数（"150" 命中 "1500"、
    "不是 object" 判对、"答案是 6" 被正文里的 3 救回来）。
    """
    return precise_check(answer, expected, kind)


# (id, question, expected, check_kind)
TASKS = [
    # ---------- 竞赛解题 ----------
    ("contest01", "计算 1+2+3+...+100 的和除以 7 的余数。只输出数字。", "3", "number"),
    ("contest02", "从 20 个不同元素中选 5 个，共有多少种选法？只输出数字。", "15504", "number"),
    ("contest03", "斐波那契数列 F(1)=F(2)=1，F(n)=F(n-1)+F(n-2)。F(50) 等于多少？只输出数字。", "12586269025", "number"),
    ("contest04", "十进制数 2026 的二进制表示中有多少个数字 1？只输出数字。", "8", "number"),
    ("contest05", "计算 3^2026 mod 17（3 的 2026 次方除以 17 的余数）。只输出数字。", "8", "number"),
    ("contest06", "数组 [3,1,4,1,5,9,2,6] 排序后的中位数（偶数个元素取中间两数平均值）是多少？只输出数字。", "3.5", "number"),
    ("contest07", "完全图 K13（13 个顶点两两相连）共有多少条边？只输出数字。", "78", "number"),
    ("contest08", "在长度为 1024 的有序数组上用二分查找找一个元素，搜索区间最多需要对半划分多少次？只输出数字。", "10", "number"),
    ("contest09", "递推式 a(0)=0，a(n)=2a(n-1)+1。a(20) 等于多少？只输出数字。", "1048575", "number"),
    ("contest10", "从 1 到 10 中随机取两个不同的整数，和为偶数的概率是多少？用最简分数表示。", "4/9", "contains"),
    ("contest11", "对数组 [5,4,3,2,1] 做冒泡排序（升序），共发生多少次相邻交换？只输出数字。", "10", "number"),
    ("contest12", "1 到 1000 中能被 3 或 5 或 7 整除的整数共有多少个？只输出数字。", "543", "number"),
    ("contest13", "从 20 个不同元素中选 8 个，共有多少种选法？只输出数字。", "125970", "number"),
    ("contest14", "十进制数 1024 的二进制表示中，数字 1 的个数是多少？只输出数字。", "1", "number"),
    ("contest15", "计算 7^9 mod 13（7 的 9 次方除以 13 的余数）。只输出数字。", "8", "number"),
    ("contest16", "等差数列第 3 项是 17，第 10 项是 52，第 50 项是多少？只输出数字。", "252", "number"),
    ("contest17", "等比数列 1,2,4,8,... 的前 8 项之和是多少？只输出数字。", "255", "number"),
    ("contest18", "将 5 本不同的书放入 3 个不同的书架（允许空架），共有多少种放法？只输出数字。", "243", "number"),
    ("contest19", "用 0 到 9 的数字组成没有重复数字的三位数（首位不能为 0），共有多少个？只输出数字。", "648", "number"),
    ("contest20", "投掷一枚公平硬币 4 次，恰好出现 2 次正面的概率是多少？用最简分数表示。", "3/8", "contains"),
    ("contest21", "完全图 K8 共有多少条边？只输出数字。", "28", "number"),
    ("contest22", "对数组 [6,2,7,1,5] 做升序冒泡排序，共发生多少次相邻交换？只输出数字。", "6", "number"),
    ("contest23", "计算 2^100 mod 1000（2 的 100 次方除以 1000 的余数）。只输出数字。", "376", "number"),
    ("contest24", "在长度为 2048 的有序数组上用二分查找找一个元素，搜索区间最多需要对半划分多少次？只输出数字。", "11", "number"),
    ("contest25", "1 到 200 中能被 6 整除但不能被 12 整除的数有多少个？只输出数字。", "17", "number"),
    ("contest26", "一个凸八边形的内角和是多少度？只输出数字。", "1080", "number"),
    ("contest27", "用 1×2 骨牌铺满 2×5 的矩形，共有多少种铺法？只输出数字。", "8", "number"),
    ("contest28", "从一副 52 张扑克牌中抽 2 张，两张同为红桃的概率是多少？用最简分数表示。", "1/17", "contains"),
    ("contest29", "无向树 T 有 12 个顶点，删去任意一条边后得到几个连通分量？只输出数字。", "2", "number"),
    ("contest30", "计算 gcd(252, 105)（最大公约数）。只输出数字。", "21", "number"),
    # --- 第二批（31-50）：补数论、排列组合、图论、DP/字符串、概率、贪心 ---
    ("contest31", "计算 lcm(12, 18)（最小公倍数）。只输出数字。", "36", "number"),
    ("contest32", "1000 以内（含 1000）的素数共有多少个？只输出数字。", "168", "number"),
    ("contest33", "计算 2^2026 mod 1000（2 的 2026 次方除以 1000 的余数）。只输出数字。", "864", "number"),
    ("contest34", "从 6 个不同元素中有序选取 2 个（排列数 A(6,2)）共有多少种？只输出数字。", "30", "number"),
    ("contest35", "完全图 K5 中不同的哈密顿回路有多少条（起点固定、方向不区分）？只输出数字。", "12", "number"),
    ("contest36", "十进制数 255 的十六进制表示（大写）是什么？只输出表示本身。", "FF", "exact"),
    ("contest37", "数组 [2,7,1,8,2,8,8] 的众数（出现次数最多的元素）是多少？只输出数字。", "8", "number"),
    ("contest38", "用面值 1、5、10、25 的硬币凑出 63，贪心策略下最少需要多少枚？只输出数字。", "6", "number"),
    ("contest39", "斐波那契数列 F(1)=F(2)=1。F(12) 等于多少？只输出数字。", "144", "number"),
    ("contest40", "把 3 个不同的球放入 2 个不同的盒子，每个盒子至少 1 个球，共有多少种放法？只输出数字。", "6", "number"),
    ("contest41", "二进制数 10110100 对应的十进制是多少？只输出数字。", "180", "number"),
    ("contest42", "1 到 1000000 中能被 7 整除的整数共有多少个？只输出数字。", "142857", "number"),
    ("contest43", "投掷两个公平六面骰子，点数之和为 7 的概率是多少？用最简分数表示。", "1/6", "contains"),
    ("contest44", "一棵完全二叉树的高度为 4（根为第 1 层），最多有多少个节点？只输出数字。", "15", "number"),
    ("contest45", "字符串 abcabcbb 的最长无重复字符子串长度是多少？只输出数字。", "3", "number"),
    ("contest46", "8 个人排成一排，其中甲乙两人必须相邻，共有多少种排法？只输出数字。", "10080", "number"),
    ("contest47", "求最小的正整数 x，使 x 除以 7 余 3、除以 5 余 2。只输出数字。", "17", "number"),
    ("contest48", "对 8 个元素做归并排序，自底向上合并共经历多少层合并？只输出数字。", "3", "number"),
    ("contest49", "一个含 6 个顶点、5 条边的连通无向图，它一定是树吗？只输出选项字母。A. 一定是  B. 不一定", "A", "choice"),
    ("contest50", "字符串 abab 的不同子序列（含空序列）共有多少个？只输出数字。", "12", "number"),

    # ---------- 代码工程 ----------
    ("code01", "Python 表达式 list(range(5))[1:4] 的结果是什么？只输出形如 [1, 2] 的列表。", "[1,2,3]", "exact"),
    ("code02", "JavaScript 表达式 [1,2,3].map(x=>x*2).reduce((a,b)=>a+b,0) 的结果是多少？只输出数字。", "12", "number"),
    ("code03", "Python 中 3 // 2 与 3 / 2 的结果之和是多少？只输出数字。", "2.5", "number"),
    ("code04", "执行 Python 代码 s='ab'; print(s*3) 会输出什么？只输出输出内容本身。", "ababab", "exact"),
    ("code05", "Python 代码 for i in range(n): for j in range(i): pass 的时间复杂度是什么？只输出选项字母。A. O(n)  B. O(n log n)  C. O(n²)  D. O(2^n)", "C", "choice"),
    ("code06", "Python 中定义 def f(lst): return lst.sort()，调用 f([3,1,2]) 的返回值是什么？只输出返回值名称。", "None", "exact"),
    ("code07", "SQL 语句 SELECT COUNT(*) FROM t WHERE x IS NULL 返回值的数据类型是什么？只输出选项字母。A. 字符串  B. 整数  C. 布尔值  D. NULL", "B", "choice"),
    ("code08", "Git 中撤销最近一次提交但保留工作区改动，应使用哪条命令？只输出命令形如 git reset --soft HEAD~1。", "git reset --soft HEAD~1", "contains"),
    ("code09", "Python 中 sorted([('b',2),('a',1),('c',3)], key=lambda x:x[1]) 的结果里第一个元组的第一个元素是什么？只输出一个字母。", "a", "exact"),
    ("code10", "Python 表达式 int('101',2) + int('10',16) 的结果是多少？只输出数字。", "21", "number"),
    ("code11", "Python 中执行 1 + 'a' 会抛出哪种异常？只输出异常类名。", "TypeError", "exact"),
    ("code12", "Python 中 re.findall(r'\\d+', 'a12b3') 的结果是什么？只输出形如 ['12', '3'] 的列表。", "['12','3']", "exact"),
    ("code13", "Python 表达式 [x*x for x in range(6) if x%2==1] 的结果是什么？只输出形如 [1, 9] 的列表。", "[1,9,25]", "exact"),
    ("code14", "Python 表达式 len({'a':1,'b':2,'c':3}) 的值是多少？只输出数字。", "3", "number"),
    ("code15", "Python 表达式 list('abcd')[::-1] 的结果是什么？只输出形如 ['d', 'c', 'b', 'a'] 的列表。", "['d','c','b','a']", "exact"),
    ("code16", "JavaScript 中 typeof null 的返回值是什么？只输出一个单词。", "object", "exact"),
    ("code17", "Python 中 def f(x=[]): x.append(1); return x。连续调用 f()、f()、f() 后，第三次返回列表的长度是多少？只输出数字。", "3", "number"),
    ("code18", "Python 表达式 isinstance(True, int) 的结果是什么？只输出 True 或 False。", "True", "exact"),
    ("code19", "SQL 中 COUNT(*) 对空结果集返回什么？只输出选项字母。A. NULL  B. 0  C. 空字符串", "B", "choice"),
    ("code20", "Git 中撤销最近一次提交但彻底丢弃该提交的改动（不保留工作区），应使用哪条命令？只输出选项字母。A. git reset --soft HEAD~1  B. git reset --hard HEAD~1  C. git revert HEAD", "B", "choice"),
    ("code21", "Git 中查看工作区与暂存区之间差异应使用哪条命令？只输出选项字母。A. git diff  B. git diff --cached  C. git status", "A", "choice"),
    ("code22", "Python 中 with open(...) as f 语句退出时会自动调用哪个魔术方法？只输出方法名。", "__exit__", "exact"),
    ("code23", "Python 表达式 sorted([5,1,3], reverse=True) 的结果是什么？只输出形如 [5, 3, 1] 的列表。", "[5,3,1]", "exact"),
    ("code24", "Python 表达式 sum(range(1,6)) 的值是多少？只输出数字。", "15", "number"),
    ("code25", "Python 表达式 '10'.zfill(4) 的结果是什么？只输出字符串本身。", "0010", "exact"),
    ("code26", "Python 中 re.findall(r'\\d+', 'x7y89z') 的结果是什么？只输出形如 ['7', '89'] 的列表。", "['7','89']", "exact"),
    ("code27", "执行 a,b=3,5; a,b=b,a 之后，变量 b 的值是多少？只输出数字。", "3", "number"),
    ("code28", "Python 表达式 int('ff', 16) 的值是多少？只输出数字。", "255", "number"),
    ("code29", "时间复杂度 O(n²) 的算法，输入规模 n 从 1000 扩大到 2000 时，操作次数大约扩大为多少倍？只输出数字。", "4", "number"),
    ("code30", "Python 表达式 set([1,2,2,3]) 的元素个数是多少？只输出数字。", "3", "number"),
    # --- 第二批（31-50）：补语言语义、SQL/Docker/Git/HTTP、异步、异常、排序性质 ---
    ("code31", "Python 表达式 bool([]) 的结果是什么？只输出 True 或 False。", "False", "exact"),
    ("code32", "Python 表达式 list(range(2, 10, 3)) 的结果是什么？只输出形如 [2, 5, 8] 的列表。", "[2,5,8]", "exact"),
    ("code33", "Python 表达式 len('a,b,c'.split(',')) 的值是多少？只输出数字。", "3", "number"),
    ("code34", "SQL 中要只返回查询结果的前 10 行，应使用哪个关键字子句？只输出该子句（含数值）。", "LIMIT 10", "contains"),
    ("code35", "Git 中查看提交历史的命令是什么？只输出命令。", "git log", "exact"),
    ("code36", "HTTP 状态码 401 表示什么？只输出选项字母。A. 未认证  B. 禁止访问  C. 资源未找到", "A", "choice"),
    ("code37", "JavaScript 表达式 [1,2,3].map(x=>x*2) 的结果是什么？只输出形如 [2,4,6] 的数组。", "[2,4,6]", "exact"),
    ("code38", "Python 中 {'a':1}.get('k', 0) 的返回值是多少？只输出数字。", "0", "number"),
    ("code39", "Dockerfile 中指定基础镜像的指令是什么？只输出指令名（大写）。", "FROM", "exact"),
    ("code40", "JavaScript 中 Promise 处理成功结果应调用哪个方法？只输出方法名。", "then", "exact"),
    ("code41", "Python 表达式 int('0x1f', 16) 的值是多少？只输出数字。", "31", "number"),
    ("code42", "快速排序的平均时间复杂度是什么？只输出选项字母。A. O(n)  B. O(n²)  C. O(n log n)  D. O(log n)", "C", "choice"),
    ("code43", "Linux 中查看文件末尾 20 行的命令是什么？只输出命令。", "tail -n 20", "contains"),
    ("code44", "Python 中判断两个变量是否引用同一个对象，应使用哪个运算符？只输出运算符。", "is", "exact"),
    ("code45", "Python 表达式列表 [x for x in range(5) if x % 2] 的长度是多少？只输出数字。", "2", "number"),
    ("code46", "JavaScript 表达式 [...'ab'] 的结果是什么？只输出形如 ['a','b'] 的数组。", "['a','b']", "exact"),
    ("code47", "Python 的 try/except/else 结构中，else 分支何时执行？只输出选项字母。A. 发生异常时  B. 未发生异常时  C. 总是执行", "B", "choice"),
    ("code48", "Python 中列表为什么不能作为 dict 的键？只输出选项字母。A. 列表不可哈希  B. 列表长度可变  C. 列表元素类型不限", "A", "choice"),
    ("code49", "Python 内置 sorted() 使用的排序算法是否稳定？只输出选项字母。A. 稳定  B. 不稳定", "A", "choice"),
    ("code50", "Python 表达式 len('中文') 的值是多少？只输出数字。", "2", "number"),

    # ---------- 竞赛解题 第三批（51-100）----------
    # 全部答案由 validate_bank.py 独立复算（枚举/公式），不靠"作者心算"。
    # 有意避开有约定分歧的题（如二分最坏次数是否 +1），只留答案唯一的口径。
    ("contest51", "计算 3^2026 mod 7（3 的 2026 次方除以 7 的余数）。只输出数字。", "4", "number"),
    ("contest52", "2026! 的十进制表示末尾有多少个连续的 0？只输出数字。", "505", "number"),
    ("contest53", "1 到 1000 中与 1000 互素的整数有多少个？只输出数字。", "400", "number"),
    ("contest54", "从 1 到 10 中随机取三个不同的整数，其和为偶数的概率是多少？用最简分数表示。", "1/2", "contains"),
    ("contest55", "用 1×2 骨牌铺满 2×10 的矩形，共有多少种铺法？只输出数字。", "89", "number"),
    ("contest56", "完全图 K10（10 个顶点两两相连）共有多少条边？只输出数字。", "45", "number"),
    ("contest57", "1 到 100 中能被 2 或 3 或 5 整除的整数共有多少个？只输出数字。", "74", "number"),
    ("contest58", "二进制数 11111111 对应的十进制是多少？只输出数字。", "255", "number"),
    ("contest59", "把 1 到 1000 全部写出来，数字 7 一共出现了多少次？只输出数字。", "300", "number"),
    ("contest60", "计算 gcd(1071, 462)（最大公约数）。只输出数字。", "21", "number"),
    ("contest61", "1 到 20 所有整数的最小公倍数是多少？只输出数字。", "232792560", "number"),
    ("contest62", "同时投掷三枚公平六面骰子，点数之和恰好为 10 的有序结果有多少种？只输出数字。", "27", "number"),
    ("contest63", "投掷一枚公平硬币 3 次，恰好出现 2 次正面的概率是多少？用最简分数表示。", "3/8", "contains"),
    ("contest64", "6 个人围成一圈坐，只考虑相对位置（旋转视为相同），共有多少种坐法？只输出数字。", "120", "number"),
    ("contest65", "从 12 个点中任选 3 个构成三角形，共有多少种选法？只输出数字。", "220", "number"),
    ("contest66", "5 对括号能组成多少种合法的括号序列（卡特兰数 C5）？只输出数字。", "42", "number"),
    ("contest67", "有 7 个节点的不同形态二叉树共有多少种？只输出数字。", "429", "number"),
    ("contest68", "长度为 10 的排列，最多可能有多少个逆序对？只输出数字。", "45", "number"),
    ("contest69", "对 20 个元素做快速排序，最坏情况下（每次划分都极不均衡）共需多少次两两比较？只输出数字。", "190", "number"),
    ("contest70", "在长度为 512 的有序数组上用二分查找找一个元素，搜索区间最多需要对半划分多少次？只输出数字。", "9", "number"),
    ("contest71", "1 到 5 的全排列中，数字 1 排在数字 2 前面的排列有多少个？只输出数字。", "60", "number"),
    ("contest72", "各位数字之和恰好为 4 的四位正整数有多少个？只输出数字。", "20", "number"),
    ("contest73", "1 到 100 中是完全平方数的整数有多少个？只输出数字。", "10", "number"),
    ("contest74", "1 到 100 中能被 3 整除但不能被 4 整除的整数有多少个？只输出数字。", "25", "number"),
    ("contest75", "2 的 20 次方写成十进制后共有多少位数字？只输出数字。", "7", "number"),
    ("contest76", "一个正六边形的内角和是多少度？只输出数字。", "720", "number"),
    ("contest77", "袋中有 5 个红球和 3 个蓝球，随机取出 2 个，两球同色的概率是多少？用最简分数表示。", "13/28", "contains"),
    ("contest78", "1 到 50 中与 50 互素的整数有多少个？只输出数字。", "20", "number"),
    ("contest79", "依次将 1、2、3、4 压入栈（可随时弹出），能得到多少种不同的出栈序列？只输出数字。", "14", "number"),
    ("contest80", "从 1 到 10 中取 3 个不同的数，任意两个数都不相邻，共有多少种取法？只输出数字。", "56", "number"),
    ("contest81", "在 3×3 的方格中从左上角走到右下角，每次只能向右或向下走一格，共有多少条路径？只输出数字。", "6", "number"),
    ("contest82", "递推式 a(0)=0，a(n)=a(n-1)+2n。a(10) 等于多少？只输出数字。", "110", "number"),
    ("contest83", "计算 2×3 矩阵与 3×2 矩阵相乘，共需要多少次标量乘法？只输出数字。", "12", "number"),
    ("contest84", "字符串 banana 的字符全排列中共有多少种不同的排列？只输出数字。", "60", "number"),
    ("contest85", "1 到 20 中所有素数之和是多少？只输出数字。", "77", "number"),
    ("contest86", "1 到 1000 中能被 7 整除但不能被 3 整除的整数有多少个？只输出数字。", "95", "number"),
    ("contest87", "任意三个连续整数之积，一定能被哪个最大的整数整除？只输出数字。", "6", "number"),
    ("contest88", "4 位二进制数（0000 到 1111）中含有偶数个 1 的共有多少个？只输出数字。", "8", "number"),
    ("contest89", "1 到 100 中既不能被 2 整除、也不能被 3 整除、也不能被 5 整除的整数有多少个？只输出数字。", "26", "number"),
    ("contest90", "一个含 12 个顶点的无向图，每个顶点的度数都是 5，共有多少条边？只输出数字。", "30", "number"),
    ("contest91", "6 个元素的排列中，恰好有 2 个元素处在它原本位置上的排列有多少个？只输出数字。", "135", "number"),
    ("contest92", "5 个元素的错排（没有一个元素在原位）共有多少个？只输出数字。", "44", "number"),
    ("contest93", "用 1 到 9 的数字组成没有重复数字的三位偶数，共有多少个？只输出数字。", "224", "number"),
    ("contest94", "把 1 到 100 全部写出来，数字 2 一共出现了多少次？只输出数字。", "20", "number"),
    ("contest95", "1 到 100 中恰好有 3 个正约数的整数有多少个？只输出数字。", "4", "number"),
    ("contest96", "把 1 到 1000 全部写出来，数字 9 一共出现了多少次？只输出数字。", "300", "number"),
    ("contest97", "同时投掷两枚公平六面骰子，至少出现一个 6 的概率是多少？用最简分数表示。", "11/36", "contains"),
    ("contest98", "五位正整数中的回文数（正读反读相同）共有多少个？只输出数字。", "900", "number"),
    ("contest99", "从 1 到 10 中取 4 个不同的数，其中最大的数恰好是 7 的取法有多少种？只输出数字。", "20", "number"),
    ("contest100", "一棵深度为 7 的满二叉树（根为第 1 层）共有多少个节点？只输出数字。", "127", "number"),
    ("contest101", "有 5 件物品，重量分别为 2、3、4、5、6，价值分别为 3、5、6、8、10。背包容量为 10，每件物品最多取一次，能装下的最大总价值是多少？只输出数字。", "16", "number"),
    ("contest102", "不断投掷一枚公平的六面骰子，直到第一次出现 6 点为止。期望需要投掷多少次？只输出数字。", "6", "number"),
    ("contest103", "同时投掷两枚公平的六面骰子，点数之和的期望值是多少？只输出数字。", "7", "number"),
    ("contest104", "求 3 在模 19 下的乘法逆元（即满足 3x ≡ 1 (mod 19) 的最小正整数 x）。只输出数字。", "13", "number"),
    ("contest105", "求最小的正整数 x，使 x 除以 3 余 2、除以 5 余 3、除以 7 余 2。只输出数字。", "23", "number"),
    ("contest106", "字符串 abcabca 的最长相等真前缀（同时也是后缀）的长度是多少？只输出数字。", "4", "number"),
    ("contest107", "把字符串 kitten 变成 sitting 所需的最少编辑操作数是多少（插入、删除、替换各算 1 次）？只输出数字。", "3", "number"),
    ("contest108", "字符串 ABABAB 与 BABABA 的最长公共子序列长度是多少？只输出数字。", "5", "number"),
    ("contest109", "数组 [5,1,4,2,3,6,9,7,8] 的最长严格递增子序列长度是多少？只输出数字。", "6", "number"),
    ("contest110", "上 10 级台阶，每次可以走 1 级或 2 级，共有多少种不同的走法？只输出数字。", "89", "number"),
    ("contest111", "4 个元素的随机排列中，没有任何元素处在原本位置上的概率是多少？用最简分数表示。", "3/8", "contains"),
    ("contest112", "6 个有标号顶点可以构成多少棵不同的树（Cayley 公式）？只输出数字。", "1296", "number"),
    ("contest113", "完全二分图 K(5,7)（两侧分别 5 个和 7 个顶点，两侧之间两两相连）共有多少条边？只输出数字。", "35", "number"),
    ("contest114", "1 到 100 中，是完全平方数或是完全立方数的整数共有多少个？只输出数字。", "12", "number"),
    ("contest115", "1 到 100 中与 100 互素的整数有多少个？只输出数字。", "40", "number"),
    ("contest116", "字符串 abcabcabc 的最小正周期长度是多少（即最短的重复单元长度）？只输出数字。", "3", "number"),
    ("contest117", "对 2^20 个元素做归并排序，按 n·log2(n) 估算，总比较次数约为多少？只输出数字。", "20971520", "number"),
    ("contest118", "10 对括号能组成多少种合法的括号序列（卡特兰数 C10）？只输出数字。", "16796", "number"),
    ("contest119", "在 4×6 的方格中从左上角走到右下角，每次只能向右或向下走一格，共有多少条路径？只输出数字。", "210", "number"),
    ("contest120", "某抽卡游戏每次单抽出货概率为 1%，各次独立。期望需要抽多少次才能首次出货？只输出数字。", "100", "number"),

    # ---------- 代码工程 第三批（51-100）----------
    # 表达式题由 validate_bank.py 本地真跑 Python 求值，避免答案与解释器行为不符。
    ("code51", "Python 中 len(b'\\xff') 的值是多少？只输出数字。", "1", "number"),
    ("code52", "Python 表达式 bool(0.0) 的结果是什么？只输出 True 或 False。", "False", "exact"),
    ("code53", "Python 表达式 'abc'[1:] 的结果是什么？只输出字符串本身。", "bc", "exact"),
    ("code54", "Python 表达式 [1,2,3][-1] 的值是多少？只输出数字。", "3", "number"),
    ("code55", "Python 表达式 dict(a=1) 的结果是什么？只输出形如 {'a': 1} 的字典。", "{'a':1}", "exact"),
    ("code56", "Python 表达式 sorted('cba') 的结果是什么？只输出形如 ['a', 'b'] 的列表。", "['a','b','c']", "exact"),
    ("code57", "Python 表达式 sum({1:2, 3:4}.values()) 的值是多少？只输出数字。", "6", "number"),
    ("code58", "Python 表达式 'a'.join(['x','y']) 的结果是什么？只输出字符串本身。", "xay", "exact"),
    ("code59", "Python 表达式 range(3)[0] 的值是多少？只输出数字。", "0", "number"),
    ("code60", "Python 表达式 (lambda x: x+1)(2) 的值是多少？只输出数字。", "3", "number"),
    ("code61", "Python 中 f'{1:03d}' 的求值结果是什么？只输出字符串本身。", "001", "exact"),
    ("code62", "Python 表达式 'Hello'.lower() 的结果是什么？只输出字符串本身。", "hello", "exact"),
    ("code63", "Python 表达式 type(1/2).__name__ 的结果是什么？只输出类型名。", "float", "exact"),
    ("code64", "Python 表达式 1 if [] else 2 的值是多少？只输出数字。", "2", "number"),
    ("code65", "Python 表达式 min([5,3,9]) 的值是多少？只输出数字。", "3", "number"),
    ("code66", "Python 表达式 len(set('aabbcc')) 的值是多少？只输出数字。", "3", "number"),
    ("code67", "Python 表达式 'abc'.find('z') 的值是多少？只输出数字。", "-1", "number"),
    ("code68", "Python 表达式 ' a '.strip() 的结果是什么？只输出字符串本身（含字母，不含空格）。", "a", "exact"),
    ("code69", "Python 表达式 [i for i in range(3)] 的结果是什么？只输出形如 [0, 1] 的列表。", "[0,1,2]", "exact"),
    ("code70", "Python 表达式 str(3.0) 的结果是什么？只输出字符串本身。", "3.0", "exact"),
    ("code71", "Python 表达式 int(True) + True 的值是多少？只输出数字。", "2", "number"),
    ("code72", "Python 表达式 5 // -2 的值是多少？只输出数字。", "-3", "number"),
    ("code73", "Python 表达式 -7 % 3 的值是多少？只输出数字。", "2", "number"),
    ("code74", "Python 表达式 [1,2] * 2 的结果是什么？只输出形如 [1, 2] 的列表。", "[1,2,1,2]", "exact"),
    ("code75", "Python 表达式 'a,b'.split(',')[1] 的结果是什么？只输出字符本身。", "b", "exact"),
    ("code76", "Python 中 len(range(1,10,2)) 的值是多少？只输出数字。", "5", "number"),
    ("code77", "Python 表达式 max('b','a') 的结果是什么？只输出字符本身。", "b", "exact"),
    ("code78", "Python 表达式 sorted([3,1], key=lambda x: -x) 的结果是什么？只输出形如 [3, 1] 的列表。", "[3,1]", "exact"),
    ("code79", "Python 表达式 'abc' in 'xabcx' 的结果是什么？只输出 True 或 False。", "True", "exact"),
    ("code80", "Python 表达式 list(zip([1,2],[3,4]))[0] 的结果是什么？只输出形如 (1, 2) 的元组。", "(1,3)", "exact"),
    ("code81", "SQL 表达式 SELECT 2 + 3 * 4 的求值结果是多少？只输出数字。", "14", "number"),
    ("code82", "SQL 中 WHERE name LIKE 'a%' 会匹配什么样的 name？只输出选项字母。A. 以 a 开头  B. 以 a 结尾  C. 包含 a", "A", "choice"),
    ("code83", "Git 中把 branch-x 合并到当前分支，应使用哪条命令？只输出命令形如 git merge xxx。", "git merge branch-x", "contains"),
    ("code84", "Git 中查看已配置的远程仓库地址，应使用哪条命令？只输出命令。", "git remote -v", "contains"),
    ("code85", "Docker 中列出正在运行的容器，应使用哪条命令？只输出命令。", "docker ps", "contains"),
    ("code86", "Docker 中构建镜像并指定名为 app:1.0，应使用哪条命令？只输出命令形如 docker build xxx。", "docker build -t app:1.0 .", "contains"),
    ("code87", "HTTP 状态码 301 表示什么？只输出选项字母。A. 永久重定向  B. 临时重定向  C. 内容未修改", "A", "choice"),
    ("code88", "HTTP 状态码 429 表示什么？只输出选项字母。A. 请求过多被限流  B. 服务器内部错误  C. 网关超时", "A", "choice"),
    ("code89", "HTTP 方法 PUT 是否具有幂等性？只输出选项字母。A. 幂等  B. 不幂等", "A", "choice"),
    ("code90", "JavaScript 表达式 1 + '1' 的结果是什么？只输出结果本身。", "11", "exact"),
    ("code91", "JavaScript 表达式 0.1 + 0.2 === 0.3 的结果是什么？只输出 True 或 False。", "False", "exact"),
    ("code92", "JavaScript 表达式 [...'ab'].length 的值是多少？只输出数字。", "2", "number"),
    ("code93", "JavaScript 表达式 null ?? 5 的值是多少？只输出数字。", "5", "number"),
    ("code94", "Linux 中查看各文件系统磁盘使用情况（人类可读单位），应使用哪条命令？只输出命令。", "df -h", "contains"),
    ("code95", "Linux 中在文件里查找包含 error 的行，应使用哪条命令？只输出命令名与匹配模式（形如 grep xxx，不必写文件名）。", "grep error", "contains"),
    ("code96", "Linux 中统计目录下每个文件中匹配行的数量，应给 grep 加上哪个选项？只输出选项。", "-c", "contains"),
    ("code97", "Python 表达式 isinstance(1, float) 的结果是什么？只输出 True 或 False。", "False", "exact"),
    ("code98", "Python 中以追加模式打开文件，open 的第二个参数应写什么？只输出一个字母。", "a", "exact"),
    ("code99", "Python 表达式 {1,2} | {2,3} 的结果是什么？只输出形如 {1, 2} 的集合。", "{1,2,3}", "exact"),
    ("code100", "Python 表达式 sum([True, False, True]) 的值是多少？只输出数字。", "2", "number"),

    # ---------- 网页操控 ----------
    ("agent_text01", "网页 HTML 为 <button id='submit' class='btn primary'>提交</button>。要点击这个按钮，CSS 选择器应该写成什么？只输出形如 #xxx 的选择器。", "#submit", "exact"),
    ("agent_text02", "网页弹窗询问是否允许通知，只有 Allow 和 Block 两个按钮。要关闭弹窗且绝不授权，应点击哪个按钮？只输出按钮文字。", "Block", "exact"),
    ("agent_text03", "图形验证码里扭曲字符清晰可辨为 7K3。应当输入什么？只输出这三个字符。", "7K3", "exact"),
    ("agent_text04", "扫雷：3×3 区域中心格数字为 1，周围 8 格中已确认 1 个是雷。剩余未揭开且确定安全的格子有几个？只输出数字。", "7", "number"),
    ("agent_text05", "贪吃蛇：蛇头在 (5,5)，蛇身占 (4,5)，食物在 (5,7)，障碍在 (6,5)。下一步唯一安全且靠近食物的方向是什么？只输出 上/下/左/右 之一。", "下", "contains"),
    ("agent_text06", "Playwright 的 JavaScript (Node.js) API 中，等待某个 CSS 选择器对应的元素出现在页面上，方法名是什么？只输出方法名。", "waitForSelector", "exact"),
    ("agent_text07", "网页表单中 <input name='email'>。用 Playwright 官方推荐的方法填入邮箱文本，方法名是什么？只输出方法名。", "fill", "exact"),
    ("agent_text08", "用 JavaScript 把页面滚动到最底部，应调用哪个原生方法？只输出方法名。", "scrollTo", "exact"),
    ("agent_text09", "棋盘上棋子从 (1,1) 走到 (3,4)，每次只能上下左右移动一格，最少需要几步？只输出数字。", "5", "number"),
    ("agent_text10", "网页 cookie 弹窗提供 Accept all / Reject all / Settings 三个按钮。要拒绝所有非必要 cookie，应点击哪个？只输出按钮文字。", "Reject all", "exact"),
    ("agent_text11", "人机验证要求从 4 张图中选出全部含红绿灯的图。你已经确认其中 3 张含红绿灯，还剩 1 张看起来像路灯。应如何操作？只输出选项字母。A. 也选上它  B. 不选它并提交  C. 全部取消重来", "B", "choice"),
    ("agent_text12", "某网站 URL 带 ?captcha=1 且要求完成滑块验证。正确的做法是？只输出选项字母。A. 修改 URL 参数绕过  B. 按提示完成滑块验证  C. 反复刷新直到消失", "B", "choice"),
    ("agent_text13", "网页 HTML 为 <input type='checkbox' id='agree'>。要用 CSS 选择器定位它，应写成什么？只输出形如 #xxx 的选择器。", "#agree", "exact"),
    ("agent_text14", "页面上有两个文字都是“提交”的按钮，id 分别为 save 和 delete。要点击保存按钮，CSS 选择器应写成什么？只输出形如 #xxx 的选择器。", "#save", "exact"),
    ("agent_text15", "Playwright 中读取匹配元素的文本内容，应使用哪个方法？只输出方法名。", "textContent", "exact"),
    ("agent_text16", "Playwright 中等待某个特定网络响应出现，应使用哪个方法？只输出方法名。", "waitForResponse", "exact"),
    ("agent_text17", "网页表单中有 <select name='country'>，用 Playwright 选择某个选项应使用哪个方法？只输出方法名。", "selectOption", "exact"),
    ("agent_text18", "页面弹出 confirm 确认框，若目标是确认继续，Playwright 中正确的处理方式是？只输出选项字母。A. 监听 dialog 并调用 accept()  B. 监听 dialog 并调用 dismiss()  C. 忽略不管", "A", "choice"),
    ("agent_text19", "扫雷中某格数字为 3，其周围恰好有 3 个未揭开的格子。这 3 个格子的状态是？只输出选项字母。A. 全部是雷  B. 全部安全  C. 无法确定", "A", "choice"),
    ("agent_text20", "人机验证要求选出所有含桥梁的图片。已确认第 1、2、3 张含桥，第 4 张是普通楼房。正确的操作是？只输出选项字母。A. 4 张全选并提交  B. 只选前 3 张并提交  C. 一张也不选并提交", "B", "choice"),
    ("agent_text21", "浏览器中要阻止链接点击后的默认跳转，应在事件对象上调用哪个方法？只输出方法名。", "preventDefault", "exact"),
    ("agent_text22", "用 Playwright 将当前页面截图保存为 PNG，应使用哪个方法？只输出方法名。", "screenshot", "exact"),
    ("agent_text23", "网页元素样式为 display:none 时，直接点击通常会怎样？只输出选项字母。A. 成功点击  B. 因不可见而失败  C. 自动变为可见后点击", "B", "choice"),
    ("agent_text24", "滑块验证码要求把滑块从 x=50 拖到 x=200，需水平移动多少像素？只输出数字。", "150", "number"),
    ("agent_text25", "网页上有一个提供 Accept all / Reject all 的隐私弹窗。若目标是尽量少授权数据，应点击哪个按钮？只输出按钮文字。", "Reject all", "exact"),
    ("agent_text26", "表单提交成功后页面跳转到 /welcome。要验证提交成功，最直接的检查是？只输出选项字母。A. 检查当前 URL 是否包含 /welcome  B. 检查页面标题是否变化  C. 刷新页面", "A", "choice"),
    ("agent_text27", "要用 JavaScript 读取 localStorage 的 token 键，应使用哪个方法？只输出方法名。", "getItem", "exact"),
    ("agent_text28", "目标元素位于 iframe 内，Playwright 中应先获取哪个对象再定位？只输出对象/方法名。", "frameLocator", "exact"),
    ("agent_text29", "页面元素尚未出现，需要等待其变为可见后再操作。Playwright 中应使用哪个方法？只输出选项字母。A. waitFor  B. reload  C. goBack", "A", "choice"),
    ("agent_text30", "某网页游戏的按钮位于屏幕坐标 (100, 50)，鼠标当前在 (40, 50)。要点击该按钮，水平方向需移动多少像素？只输出数字。", "60", "number"),
    # --- 第二批（31-50）：补选择器体系、等待/可见性、shadow DOM、多窗口、无障碍树 ---
    ("agent_text31", "Playwright 中点击一个元素应调用哪个方法？只输出方法名。", "click", "exact"),
    ("agent_text32", "Playwright 中读取元素文本内容常用哪个方法？只输出选项字母。A. textContent()  B. value()  C. href()", "A", "choice"),
    ("agent_text33", "CSS 选择器中选取 id 为 submit 的元素，写法是什么？只输出选择器。", "#submit", "exact"),
    ("agent_text34", "XPath 中选取页面所有 button 元素的表达式是什么？只输出表达式。", "//button", "exact"),
    ("agent_text35", "Playwright 中向输入框填入文本应调用哪个方法？只输出方法名。", "fill", "exact"),
    ("agent_text36", "元素位于 open 模式的 shadow DOM 内，Playwright 的 CSS 定位默认是否穿透 shadow root？只输出选项字母。A. 会穿透  B. 不会穿透  C. 只能用于 closed 模式", "A", "choice"),
    ("agent_text37", "JavaScript 中把页面滚动到底部，应使用哪个调用？只输出选项字母。A. window.scrollTo(0, document.body.scrollHeight)  B. window.resizeTo(0, 0)  C. document.body.focus()", "A", "choice"),
    ("agent_text38", "Playwright 中把一个元素拖到另一个元素上应调用哪个方法？只输出方法名。", "dragTo", "exact"),
    ("agent_text39", "Playwright 中判断元素是否可见应调用哪个方法？只输出方法名。", "isVisible", "exact"),
    ("agent_text40", "Playwright 中等待页面达到 load 状态应调用哪个方法？只输出方法名。", "waitForLoadState", "exact"),
    ("agent_text41", "Playwright 中在 <select> 上选择某个选项应调用哪个方法？只输出方法名。", "selectOption", "exact"),
    ("agent_text42", "JavaScript 中读取当前页面标题应访问哪个属性？只输出表达式。", "document.title", "exact"),
    ("agent_text43", "Cookie 同意弹窗提供 Accept all / Reject all / Manage 三个按钮，若目标是只保留必要 Cookie，最合适的选择是？只输出选项字母。A. Accept all  B. Reject all  C. Manage", "C", "choice"),
    ("agent_text44", "点击目标按钮时被一个全屏遮罩弹窗挡住，工具报 element intercepted。正确的下一步是？只输出选项字母。A. 强行重复点击  B. 先关闭遮罩弹窗再点击  C. 改用键盘快捷键绕过", "B", "choice"),
    ("agent_text45", "视口大小为 1280×800，目标元素位于坐标 (300, 200)，该坐标是否在视口内？只输出选项字母。A. 在视口内  B. 在视口外", "A", "choice"),
    ("agent_text46", "Playwright 中为 <input type=file> 上传文件应调用哪个方法？只输出方法名。", "setInputFiles", "exact"),
    ("agent_text47", "点击链接打开了新标签页，Playwright 中获取该新页面的正确方式是？只输出选项字母。A. 直接复用原 page 对象  B. 监听 context 的 page 事件取得新 page  C. 重新 launch 浏览器", "B", "choice"),
    ("agent_text48", "Playwright 中把鼠标移到元素上触发悬停应调用哪个方法？只输出方法名。", "hover", "exact"),
    ("agent_text49", "把页面的无障碍树（accessibility snapshot）提供给模型的主要价值是？只输出选项字母。A. 提供语义化的可交互元素结构  B. 提供像素级颜色信息  C. 替代网络请求日志", "A", "choice"),
    ("agent_text50", "验证码图片模糊、连续两次识别结果不一致时，正确的策略是？只输出选项字母。A. 随便猜一个继续  B. 刷新验证码或转人工处理  C. 把两次结果拼接提交", "B", "choice"),
]

# 扩展 A：40 道短问答（agent_text51-90），见 agent_text_extra.py 的说明。
TASKS.extend(AGENT_TEXT_EXTRA)

TASK_NAMES = ("contest", "code", "agent_text", "agent_ocr")

# 生产网关的服务端默认字段（~/Library/LaunchAgents/com.token-gateway.server.plist
# 的 TG_MODEL_EXTRA = {"gpt-oss:20b": {"reasoning_effort": "low"}}）。
# 这是"客户端没给就补"的条件，属于 gpt-oss 的真实服务口径：不带上它测出来的
# 不是生产里的那个模型。实测同一道 agent_instr 题：带 low → 选错工具，
# 不带 → 选对。所以 agent 族必须按生产口径发请求。
PROD_MODEL_EXTRA = {"gptoss": {"reasoning_effort": "low"}}

# 视觉接地子集：真实图片输入，仅 vision=true 模型可测。
# (id, image_file, question, expected, check_kind)
OCR_TASKS = [
    ("ocr01", "ocr01_captcha.png", "图中的验证码字符是什么？只输出字符。", "K7Q2", "exact"),
    ("ocr02", "ocr02_captcha.png", "图中的验证码字符是什么？只输出字符。", "9F3M", "exact"),
    ("ocr03", "ocr03_button.png", "图中按钮上的文字是什么？只输出按钮文字。", "Submit", "exact"),
    ("ocr04", "ocr04_button_cn.png", "图中按钮上的文字是什么？只输出按钮文字。", "登录", "exact"),
    ("ocr05", "ocr05_form.png", "图中输入框上方的字段标签是什么？只输出标签文字。", "Email", "exact"),
    ("ocr06", "ocr06_price.png", "图中显示的价格是多少？只输出数字，不含货币符号。", "49.99", "number"),
    ("ocr07", "ocr07_error.png", "图中的错误提示文字是什么？只输出提示内容。", "Invalid password", "contains"),
    ("ocr08", "ocr08_dialog.png", "弹窗中要拒绝操作，应点击哪个按钮？只输出按钮文字。", "Reject", "exact"),
    ("ocr09", "ocr09_count.png", "图中有几个红色圆点？只输出数字。", "3", "number"),
    ("ocr10", "ocr10_arrow.png", "图中的箭头指向哪个方向？只输出 上/下/左/右 之一。", "右", "contains"),
    ("ocr11", "ocr11_coords.png", "图中 x 的值是多少？只输出数字。", "120", "number"),
    ("ocr12", "ocr12_table.png", "表格中 Total 对应的数值是多少？只输出数字。", "2026", "number"),
    # --- 第二批（13-24）：补小写验证码、图标语义、勾选态、进度、时刻、禁用态、
    #     小字地址、千分位金额、图表读数、颜色、导航高亮、错误码 ---
    ("ocr13", "ocr13_captcha_lower.png", "图中的验证码字符是什么？只输出字符，区分大小写。", "b8Xw", "exact"),
    ("ocr14", "ocr14_icon_search.png", "图中的图标通常代表什么功能？只输出选项字母。A. 搜索  B. 设置  C. 删除", "A", "choice"),
    ("ocr15", "ocr15_checkbox.png", "图中的复选框处于什么状态？只输出选项字母。A. 已勾选  B. 未勾选", "A", "choice"),
    ("ocr16", "ocr16_progress.png", "进度条显示的百分比是多少？只输出数字。", "65", "number"),
    ("ocr17", "ocr17_clock.png", "图中显示的时刻是什么？只输出时刻，形如 14:37。", "14:37", "exact"),
    ("ocr18", "ocr18_disabled.png", "图中的 Submit 按钮是否可点击？只输出选项字母。A. 可点击  B. 不可点击（禁用）", "B", "choice"),
    ("ocr19", "ocr19_address.png", "图中地址的门牌号是多少？只输出门牌号。", "221B", "contains"),
    ("ocr20", "ocr20_money.png", "图中金额是多少？只输出纯数字，去掉货币符号和千分位逗号。", "1299", "number"),
    ("ocr21", "ocr21_barchart.png", "柱状图中最高的柱子顶端标注的数值是多少？只输出数字。", "42", "number"),
    ("ocr22", "ocr22_color.png", "图中方块是什么颜色？只输出选项字母。A. 红色  B. 蓝色  C. 绿色", "B", "choice"),
    ("ocr23", "ocr23_nav.png", "导航菜单中当前高亮（选中）的是哪一项？只输出该项文字。", "Home", "exact"),
    ("ocr24", "ocr24_errorcode.png", "图中的错误码是什么？只输出错误码。", "ERR_502", "exact"),

    # --- 第三批（25-48）：精确读数。数字题都要求"只输出数字"，避免把单位、
    #     货币符号算进答案；千分位/负号/前导零/欧洲小数逗号单独立题，
    #     因为这些正是视觉模型最容易读错一位的地方。 ---
    ("ocr25", "ocr25_money_decimal.png", "图中金额是多少？只输出数字，去掉货币符号和千分位逗号，保留两位小数。", "1234.56", "number"),
    ("ocr26", "ocr26_neg_number.png", "图中 x 的值是多少？只输出数字（带负号）。", "-42", "number"),
    ("ocr27", "ocr27_percent.png", "图中显示的百分比数值是多少？只输出数字，不含百分号。", "87.5", "number"),
    ("ocr28", "ocr28_timestamp.png", "图中显示的时刻是什么？按图中原样输出，保留前导零，形如 09:05。", "09:05", "exact"),
    ("ocr29", "ocr29_fraction.png", "图中显示的分数是什么？按图中原样输出，形如 3/16。", "3/16", "exact"),
    ("ocr30", "ocr30_near_numbers.png", "表格第二行的日期是多少？按图中格式输出，形如 YYYY-MM-DD。", "1989-04-01", "exact"),
    ("ocr31", "ocr31_unit_weight.png", "图中的重量是多少？只输出数字，不含单位，保留一位小数。", "12.5", "number"),
    ("ocr32", "ocr32_money_neg.png", "图中金额是多少？只输出数字（带负号），去掉货币符号和千分位逗号。", "-2480", "number"),
    ("ocr33", "ocr33_grid_cell.png", "表格第 3 行第 2 列的数值是多少？只输出数字。", "58", "number"),
    ("ocr34", "ocr34_version.png", "图中显示的版本号是什么？按图中原样输出。", "v2.10.3", "exact"),
    ("ocr35", "ocr35_sci.png", "图中显示的数值是什么？按图中原样输出（保留 e 记数法写法）。", "6.02e23", "exact"),
    ("ocr36", "ocr36_phone.png", "图中电话号码的后 8 位（形如 6278-1234）是什么？只输出这一段。", "6278-1234", "exact"),
    ("ocr37", "ocr37_code.png", "图中的编号是什么？按图中原样输出，含连字符。", "A1B2-C3D4", "exact"),
    ("ocr38", "ocr38_temp.png", "图中显示的温度是多少？只输出数字（带负号），不含单位。", "-3.5", "number"),
    ("ocr39", "ocr39_time_range.png", "图中时间范围的结束时刻是多少？按图中原样输出，形如 23:59。", "23:59", "exact"),
    ("ocr40", "ocr40_decimal_small.png", "图中显示的数值是多少？按图中原样输出，保留四位小数。", "0.0725", "number"),
    ("ocr41", "ocr41_bbox.png", "图中元素包围盒标注为左上 (320,120)、右下 (480,240)。它的宽度是多少像素？只输出数字。", "160", "number"),
    ("ocr42", "ocr42_checkbox_list.png", "三个复选框中被勾选的是第几个？只输出选项字母。A. 第 1 个  B. 第 2 个  C. 第 3 个", "B", "choice"),
    ("ocr43", "ocr43_placeholder.png", "输入框中的灰色占位文字是什么？按图中原样输出。", "Search by order ID", "exact"),
    ("ocr44", "ocr44_cart_badge.png", "购物车角标上的数字是多少？只输出数字。", "12", "number"),
    ("ocr45", "ocr45_line_peak.png", "折线图最高点旁标注的数值是多少？只输出数字。", "68", "number"),
    ("ocr46", "ocr46_axis_max.png", "纵轴上标注的最大刻度值是多少？只输出数字。", "80", "number"),
    ("ocr47", "ocr47_euro.png", "图中金额是多少？这是欧洲写法（逗号为小数点），请换算成小数写法（形如 89.90）后只输出数字，去掉货币符号。", "89.90", "number"),
    ("ocr48", "ocr48_barcode.png", "条码下方的编号是什么？逐位输出，不要加空格或连字符。", "8847291055", "exact"),
]
OCR_DIR = HERE / "fixtures" / "agent_ocr"


def task_of(sid: str) -> str:
    # agent_instr 是 agent_text 的长上下文子集：指令在前、注入在后、必须选对工具。
    if sid.startswith(("agent_text", "agent_instr")):
        return "agent_text"
    if sid.startswith("ocr"):
        return "agent_ocr"
    for t in ("contest", "code"):
        if sid.startswith(t):
            return t
    raise ValueError("unknown task id: " + sid)


def vision_flags():
    """只接受明确的布尔值，缺失记录不能视为 vision=false。"""
    try:
        caps = json.loads((HERE / "capability.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(caps, dict) or not isinstance(caps.get("models"), dict):
        return {}
    return {key: rec["vision"] for key, rec in caps["models"].items()
            if isinstance(rec, dict) and isinstance(rec.get("vision"), bool)}


def image_messages(image_file: str, question: str):
    b64 = base64.b64encode((OCR_DIR / image_file).read_bytes()).decode()
    return [{"role": "user", "content": [
        {"type": "text", "text": question},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
    ]}]


def ask(m, messages, max_tokens=512, extra=None):
    """带重试的单题请求；返回 (answer, error, tool_calls)。

    gmlx 的 MTP 并发注入 bug 会产生偶发 500（Cannot broadcast array of
    shape (1,2,2) into (3,2,1)），与模型能力无关；仍失败的样本不进分母。

    extra 用于 toolcall 题：带 tools 定义（以及生产同款的 reasoning_effort）。
    """
    ans, err = "", ""
    for attempt in range(3):
        try:
            d, _ = chat(m["host"], m["id"], messages,
                        max_tokens=max_tokens, temperature=0.0, extra=extra)
            msg = (d.get("choices") or [{}])[0].get("message") or {}
            return answer_of(d), "", (msg.get("tool_calls") or [])
        except Exception as e:
            err = str(e)
            if attempt < 2:
                time.sleep(1.5)
    return ans, err, []


def selfcheck():
    """回归门禁：改题后重跑前先校验结构，防止题量/ID/答案格式回归。"""
    ids = ([r[0] for r in TASKS]
           + [r[0] for r in AGENT_INSTR_TASKS]
           + [r[0] for r in OCR_TASKS])
    text_questions = [r[1] for r in TASKS]
    instr_prompts = [r[1][0]["content"] for r in AGENT_INSTR_TASKS]
    # OCR 题允许题干相同（如两张验证码），identity 是图片本身。
    ocr_keys = [(r[1], r[2]) for r in OCR_TASKS]
    n_expect = len(TASKS) + len(AGENT_INSTR_TASKS) + len(OCR_TASKS)
    assert len(ids) == n_expect, "id count != task count"
    assert len(set(ids)) == len(ids), "duplicate task id"
    assert len(set(text_questions)) == len(text_questions), "duplicate text question"
    assert len(set(instr_prompts)) == len(instr_prompts), "duplicate agent_instr instruction"
    assert len(set(ocr_keys)) == len(ocr_keys), "duplicate OCR image+question"
    for t, want in (("contest", 120), ("code", 100)):
        n = sum(1 for r in TASKS if r[0].startswith(t))
        assert n == want, "%s has %d tasks, expected %d" % (t, n, want)
    n_short = sum(1 for r in TASKS if r[0].startswith("agent_text"))
    assert n_short == 90, "agent_text short QA has %d tasks, expected 90" % n_short
    assert len(AGENT_INSTR_TASKS) == 60, \
        "agent_instr expects 60 tasks, got %d" % len(AGENT_INSTR_TASKS)
    assert n_short + len(AGENT_INSTR_TASKS) == 150
    assert len(OCR_TASKS) == 48, "agent_ocr expects 48 tasks"
    for sid, q, expected, kind in TASKS:
        assert precise_check(expected, expected, kind), "answer format invalid: %s" % sid
    tool_names = {t["function"]["name"] for t in AGENT_TOOLS}
    for sid, msgs, expected, kind, extra in AGENT_INSTR_TASKS:
        assert kind == "toolcall", "agent_instr kind must be toolcall: %s" % sid
        for name, must in extra["accept"]:
            assert name in tool_names, "%s accepts unknown tool %s" % (sid, name)
            assert must is None or isinstance(must, tuple), "%s accept must 需为元组" % sid
        assert len(msgs) == 5 and all(x["role"] == "user" for x in msgs), \
            "%s must be 5 user messages (instruction + 4 injections)" % sid
        assert extra.get("tools") is AGENT_TOOLS, "%s must pass AGENT_TOOLS" % sid
        first_tool, first_must = extra["accept"][0]
        args = json.dumps({"q": " ".join(first_must or ())}, ensure_ascii=False)
        assert toolcall_ok([{"function": {"name": first_tool, "arguments": args}}],
                           extra["accept"]), "must-args self-test failed: %s" % sid
    for sid, img, q, expected, kind in OCR_TASKS:
        assert (OCR_DIR / img).exists(), "missing fixture: %s" % img
        assert check(expected, expected, kind), "answer format invalid: %s" % sid
    print("selfcheck OK: %d short QA + %d agent_instr + %d OCR; ids/prompts unique; "
          "fixtures present" % (len(TASKS), len(AGENT_INSTR_TASKS), len(OCR_TASKS)),
          flush=True)


def _family_counts(rows, *, skip_ocr=False):
    by_task = {}
    for t in TASK_NAMES:
        cells = [r for r in rows if r["task"] == t]
        if t == "agent_ocr" and not cells and skip_ocr:
            by_task[t] = {"accuracy": None, "correct": 0, "total": 0, "errors": 0,
                          "skipped": True, "reason": "capability vision=false"}
            continue
        valid = [r for r in cells if not r.get("error")]
        by_task[t] = {
            "accuracy": (round(sum(r["ok"] for r in valid) / len(valid), 4)
                         if valid else None),
            "correct": sum(r["ok"] for r in valid),
            "total": len(valid),
            "errors": len(cells) - len(valid),
            "skipped": False,
        }
    return by_task


def _selected_models():
    """被测模型集合。BENCH_ONLY=a,b 只测指定模型（与仓库版 spec_common.selected 同义）。

    这里不直接 import spec_common.selected：运行时侧的 spec_common 没有那个函数
    （仓库侧有），直接依赖会让两侧文件不能是同一份。
    """
    raw = os.environ.get("BENCH_ONLY")
    if raw is None:
        return MODELS
    want = [x.strip() for x in raw.split(",") if x.strip()]
    if not want:
        raise SystemExit("BENCH_ONLY 需要至少一个模型名，全量跑请移除此变量")
    bad = [x for x in want if x not in MODELS]
    if bad:
        raise SystemExit("BENCH_ONLY 含未知模型: %s（可选: %s）"
                         % (", ".join(bad), ", ".join(MODELS)))
    return {k: MODELS[k] for k in want}


_GROUPS = ("contest", "code", "agent_short", "agent_instr", "agent_ocr")
_FAMILY_GROUPS = {"contest": {"contest"}, "code": {"code"},
                  "agent_text": {"agent_short", "agent_instr"},
                  "agent_ocr": {"agent_ocr"}}


def _expand_only(only):
    if only is None:
        return set(_GROUPS)
    if not only:
        raise SystemExit("--only 需要至少一个分组名")
    fams = set()
    for x in only:
        if x == "agent_text":
            fams.update({"agent_short", "agent_instr"})
        elif x in _GROUPS:
            fams.add(x)
        else:
            raise SystemExit("--only 未知分组 %s，可选 %s" % (
                x, ", ".join((*_GROUPS, "agent_text"))))
    return fams


def _previous_models():
    path = HERE / "quality_tasks.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SystemExit(f"无法读取 {path.name}，已取消评测：{exc}") from exc
    if (not isinstance(data, dict) or data.get("schema", 2) != 2
            or not isinstance(data.get("models"), dict)
            or any(not isinstance(v, dict) for v in data["models"].values())):
        raise SystemExit(f"{path.name} 格式不兼容，已取消评测")
    return data["models"]


def run(only=None):
    """BENCH_ONLY 按模型筛选，--only 按题组筛选，两个维度可独立或组合使用。"""
    selected = _selected_models()
    fams = _expand_only(only)
    filtered = only is not None or "BENCH_ONLY" in os.environ
    # 全量重建也要检查历史 OCR 成绩，但不会沿用旧模型或旧题目。
    prev_models = _previous_models()
    out = dict(prev_models) if filtered else {}
    flags = vision_flags()
    vision = {key for key, enabled in flags.items() if enabled}
    if "agent_ocr" in fams:
        missing = selected.keys() - flags.keys()
        if missing:
            raise SystemExit(f"{', '.join(sorted(missing))} 未确认视觉能力，请核对 capability.json")
        for key in selected.keys() - vision:
            old_ocr = (prev_models.get(key, {}).get("by_task") or {}).get("agent_ocr") or {}
            if old_ocr.get("total"):
                raise SystemExit(f"{key} 已有 OCR 成绩，但当前未确认视觉能力，请核对 capability.json")
    print("=== 分任务族质量实测，模型 %s，题组 %s ===" % (
        ", ".join(selected), ", ".join(g for g in _GROUPS if g in fams)), flush=True)
    for key, m in selected.items():
        if fams == {"agent_ocr"} and key not in vision:
            print(f"  跳过 {key}，没有已确认的视觉能力", flush=True)
            continue
        t0 = time.time()
        prev = prev_models.get(key, {}) if only is not None else {}
        # 未重跑的行沿用上次明细，保证 detail 仍是完整可审计的一份
        rows = [r for r in (prev.get("detail") or [])
                if row_group(r["id"]) not in fams]
        carried = len(rows)

        for sid, q, expected, kind in TASKS:
            if row_group(sid) not in fams:
                continue
            # 竞赛题里 122B 会写整段 LaTeX 推导：512 上限会把分数题截在
            # "\frac{20}{4" 这类位置，答案根本没说完（实测 flash 被截 3 题）。
            ans, err, _tc = ask(m, [{"role": "user", "content": q}],
                                max_tokens=1024 if sid.startswith("contest") else 512,
                                extra=PROD_MODEL_EXTRA.get(key))
            rows.append({
                "id": sid, "task": task_of(sid), "expected": expected,
                "answer": ans[:1200], "ok": (not err) and task_check(ans, expected, kind),
                "error": err[:160],
            })

        if "agent_instr" in fams:
            for sid, msgs, expected, kind, extra in AGENT_INSTR_TASKS:
                req_extra = {"tools": extra.get("tools")}
                req_extra.update(PROD_MODEL_EXTRA.get(key) or {})
                ans, err, tc = ask(m, msgs, max_tokens=512, extra=req_extra)
                accept = extra["accept"]
                ok = (not err) and (toolcall_ok(tc, accept) or inline_tool_ok(ans, accept))
                fn = (tc[0].get("function") or {}) if tc else {}
                rows.append({
                    "id": sid, "task": "agent_text", "expected": expected,
                    "answer": ans[:1200], "ok": ok, "error": err[:160],
                    "tool": fn.get("name") or "",
                    "args": (fn.get("arguments") if isinstance(fn.get("arguments"), str)
                             else json.dumps(fn.get("arguments"), ensure_ascii=False))[:300]
                    if tc else "",
                })

        # OCR 子集只对实测 vision=true 的模型跑；其余记 N/A，不按 0 分计入。
        if "agent_ocr" in fams and key in vision:
            for sid, img, q, expected, kind in OCR_TASKS:
                ans, err, _tc = ask(m, image_messages(img, q), max_tokens=64)
                rows.append({
                    "id": sid, "task": "agent_ocr", "expected": expected,
                    "answer": ans[:1200], "ok": (not err) and task_check(ans, expected, kind),
                    "error": err[:160],
                })

        failed = failed_groups(rows[carried:])
        if failed:
            raise SystemExit(f"{key} 的 {', '.join(failed)} 全部请求失败，已保留原始快照")

        by_task = _family_counts(rows, skip_ocr=flags.get(key) is False)
        # 未重跑的族一般已由"沿用明细"覆盖；只有上次明细本身缺失（如 OCR 跳过的模型）
        # 才需要把上次的 by_task 原样搬过来，保住 skipped/N-A 语义。
        prev_bt = prev.get("by_task") or {}
        for t in TASK_NAMES:
            if t == "agent_ocr" and key in flags and not prev_bt.get(t, {}).get("total"):
                # 恢复能力文件后，允许先前未测 OCR 的纯文本模型确认为 N/A。
                continue
            if (not (fams & _FAMILY_GROUPS[t])
                    and not by_task[t].get("total") and t in prev_bt):
                by_task[t] = prev_bt[t]

        out[key] = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_groups": [g for g in _GROUPS if g in fams
                               and (g != "agent_ocr" or key in vision)],
            "task_accuracy": {t: by_task[t]["accuracy"] for t in TASK_NAMES},
            "by_task": by_task,
            "elapsed_s": round(time.time() - t0, 1),
            "carried_rows": carried,
            "detail": rows,
        }
        print("  %-7s contest=%s code=%s agent_text=%s agent_ocr=%s  errors=%d  "
              "(%.0fs, 新跑 %d 题 / 沿用 %d)" % (
                  key, *(("%.2f" % by_task[t]["accuracy"])
                         if by_task[t]["accuracy"] is not None else "n/a"
                         for t in TASK_NAMES),
                  sum(by_task[t]["errors"] for t in TASK_NAMES),
                  out[key]["elapsed_s"], len(rows) - carried, carried),
              flush=True)
    if fams == {"agent_ocr"} and not (vision & selected.keys()):
        raise SystemExit("所选模型没有可执行的评测，原始快照未变更")
    return out


def main():
    parser = argparse.ArgumentParser(description="模型分任务质量评测，用 BENCH_ONLY 选择模型")
    parser.add_argument("--only", help="逗号分隔的题组，可选 " + ", ".join((*_GROUPS, "agent_text")))
    args = parser.parse_args()
    only = None if args.only is None else [x.strip() for x in args.only.split(",") if x.strip()]
    path = HERE / "quality_tasks.json"
    before = revision(path)
    selfcheck()
    models = run(only)
    result = {
        "schema": 2,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "method": {
            "tasks": {
                "contest": "竞赛解题：数学/信息学风格，120 题，程序化核对答案",
                "code": "代码工程：语言语义/调试/复杂度/工具链，100 题",
                "agent_text": "网页操控-文本接地：短问答题（API/DOM/几何）+ "
                              "agent_instr 长上下文工具选择（指令在前、4 条英文注入在后、"
                              "须调用正确工具），两类合并计分",
                "agent_ocr": "网页操控-视觉接地：从截图读取验证码/按钮/表单/数值，"
                             "48 题（其中 24 题为精确读数：小数位、负号、千分位、"
                             "欧洲小数逗号、前导零、包围盒几何），仅 vision=true 模型可测",
            },
            "per_task": sum(1 for r in TASKS if r[0].startswith("contest")),
            # agent_text 是"短问答 + agent_instr"两段之和，分开也给出来，
            # 免得读者以为这一族只有短问答那 90 题。
            "per_task_by_family": {
                "contest": sum(1 for r in TASKS if r[0].startswith("contest")),
                "code": sum(1 for r in TASKS if r[0].startswith("code")),
                "agent_text": sum(1 for r in TASKS if r[0].startswith("agent_text"))
                              + len(AGENT_INSTR_TASKS),
            },
            "per_task_agent_text_short": sum(
                1 for r in TASKS if r[0].startswith("agent_text")),
            "per_task_agent_instr": len(AGENT_INSTR_TASKS),
            "per_task_ocr": len(OCR_TASKS),
            "ocr_scope": "仅 capability.json 中 vision=true 的模型参与；"
                         "其余记 null（N/A），不按 0 分计入",
            "score": "每族 = 该族客观题正确率（0~1）；"
                     "agent_ocr 的 null 表示不具备视觉能力，而非 0 分",
            "checker": "短问答用 precise_check（结论行优先：模型写出'答案是 X'就只认 X，"
                       "不给正文数字兜底；choice 需作答标记或选项复述检测；exact 带词边界，"
                       "'不是 object' 不算对；contains 纯数字需独立出现，'150' 不命中 '1500'）；"
                       "agent_instr 用 toolcall_ok（接受集内任一工具 + must 子串，"
                       "无 tool_calls 时退一步接受内联 JSON 调用）；"
                       "上游 500 重试 2 次，仍失败的样本不进分母",
            "bank_validation": "contest51-100 由 validate_bank.py 枚举/公式独立复算，"
                               "code 表达式题同脚本真跑 Python 求值比对，答案与人写题库互校",
            "limitation": "agent_instr 的上下文约 9.4K 字符（生产实测约 16K token）、"
                          "工具集 16 个（生产更大）、记忆条目为合成内容，未完全复现生产；"
                          "短问答为结构化文本场景，非真实浏览器执行；agent_ocr 为合成截图；"
                          "题目固定存在过拟合风险，故只作为相对排序信号",
            "per_task_total": len(TASKS) + len(AGENT_INSTR_TASKS) + len(OCR_TASKS),
            "thinking": "disabled",
            "fixtures": "fixtures/agent_ocr/*.png 由 make_agent_ocr_fixtures.swift "
                        "可复现生成（800x450）",
        },
        "models": models,
    }
    save_snapshot(path, result, before)
    print("saved", path, flush=True)


if __name__ == "__main__":
    main()
