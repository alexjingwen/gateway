"""维度二扩展：token 质量按任务族分测。

用户场景分四族（不靠参数量或总分推断）：
  contest    竞赛解题：数学/信息学竞赛风格，算术、组合、递推、图、概率、算法计数
  code       代码工程：语言语义、调试、复杂度、工具链、代码补全
  agent_text 网页操控-文本接地：HTML/DOM/文字/浏览器 API，页面已被工具文本化
  agent_ocr  网页操控-视觉接地：从截图读取验证码/按钮/表单/数值，需真实图像输入

文本三族各 50 道客观题 + agent_ocr 24 道图片题，答案程序化核对。
agent_ocr 只对 capability.json 中 vision=true 的模型跑，其余记 N/A 而非 0 分。
分任务质量 = 该族客观题正确率；主观盲评只保留在总 quality 里，不进分族分
（主观题每族样本太少，且 judge 自身在被测集合内）。

输出 quality_tasks.json，由 run_spec.py 合并到 model-spec.json 的 quality.by_task。
"""
import base64
import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))
from spec_common import selected, chat  # noqa: E402
from bench_quality import answer_of, check  # noqa: E402

# 推理模型常在 content 里先写推导再给结论；直接对整个回答取"最后一个数"
# 会取到中间步骤。先按结论行复核，失败再用全文兜底。
MARKERS = ("答案是", "答案为", "答案是：", "结果是", "结果为", "最终答案",
           "所以", "因此", "故", "answer is", "answer:", "therefore", "so the")


def task_check(answer, expected, kind):
    if check(answer, expected, kind):
        return True
    lines = [ln.strip() for ln in (answer or "").splitlines() if ln.strip()]
    for line in reversed(lines[-4:]):
        if any(mark in line.lower() for mark in MARKERS) and check(line, expected, kind):
            return True
    # 方法名题：scrollTo() / scrollTo；括号不是答案的一部分
    if kind == "exact" and check((answer or "").strip().rstrip("()"), expected, "exact"):
        return True
    return False

# (id, question, expected, check_kind)
TASKS = [
    # ---------- 竞赛解题 ----------
    ("contest01", "计算 1+2+3+...+100 的和除以 7 的余数。只输出数字。", "3", "number"),
    ("contest02", "从 5 个不同元素中选 3 个，共有多少种选法？只输出数字。", "10", "number"),
    ("contest03", "斐波那契数列 F(1)=F(2)=1，F(n)=F(n-1)+F(n-2)。F(10) 等于多少？只输出数字。", "55", "number"),
    ("contest04", "十进制数 2026 的二进制表示中有多少个数字 1？只输出数字。", "8", "number"),
    ("contest05", "计算 3^13 mod 17（3 的 13 次方除以 17 的余数）。只输出数字。", "12", "number"),
    ("contest06", "数组 [3,1,4,1,5,9,2,6] 排序后的中位数（偶数个元素取中间两数平均值）是多少？只输出数字。", "3.5", "number"),
    ("contest07", "完全图 K6（6 个顶点两两相连）共有多少条边？只输出数字。", "15", "number"),
    ("contest08", "在长度为 1024 的有序数组中用二分查找一个元素，最坏情况下需要比较多少次？只输出数字。", "10", "number"),
    ("contest09", "递推式 a(0)=0，a(n)=2a(n-1)+1。a(5) 等于多少？只输出数字。", "31", "number"),
    ("contest10", "从 1 到 10 中随机取两个不同的整数，和为偶数的概率是多少？用最简分数表示。", "4/9", "contains"),
    ("contest11", "对数组 [5,4,3,2,1] 做冒泡排序（升序），共发生多少次相邻交换？只输出数字。", "10", "number"),
    ("contest12", "1 到 100 中能被 3 或 5 整除的整数共有多少个？只输出数字。", "47", "number"),
    ("contest13", "从 8 个不同元素中选 4 个，共有多少种选法？只输出数字。", "70", "number"),
    ("contest14", "十进制数 1024 的二进制表示中，数字 1 的个数是多少？只输出数字。", "1", "number"),
    ("contest15", "计算 7^9 mod 13（7 的 9 次方除以 13 的余数）。只输出数字。", "8", "number"),
    ("contest16", "等差数列 2,5,8,11,... 的第 20 项是多少？只输出数字。", "59", "number"),
    ("contest17", "等比数列 1,2,4,8,... 的前 8 项之和是多少？只输出数字。", "255", "number"),
    ("contest18", "将 5 本不同的书放入 3 个不同的书架（允许空架），共有多少种放法？只输出数字。", "243", "number"),
    ("contest19", "从 1 到 9 中不重复地选 3 个数字组成三位数，共有多少个？只输出数字。", "504", "number"),
    ("contest20", "投掷一枚公平硬币 4 次，恰好出现 2 次正面的概率是多少？用最简分数表示。", "3/8", "contains"),
    ("contest21", "完全图 K8 共有多少条边？只输出数字。", "28", "number"),
    ("contest22", "对数组 [6,2,7,1,5] 做升序冒泡排序，共发生多少次相邻交换？只输出数字。", "6", "number"),
    ("contest23", "递推式 a(0)=1，a(n)=3a(n-1)。a(6) 等于多少？只输出数字。", "729", "number"),
    ("contest24", "在长度为 2048 的有序数组中二分查找，最坏情况需要比较多少次？只输出数字。", "11", "number"),
    ("contest25", "1 到 200 中能被 6 整除但不能被 12 整除的数有多少个？只输出数字。", "17", "number"),
    ("contest26", "一个凸八边形的内角和是多少度？只输出数字。", "1080", "number"),
    ("contest27", "用 1×2 骨牌铺满 2×5 的矩形，共有多少种铺法？只输出数字。", "8", "number"),
    ("contest28", "从一副 52 张扑克牌中抽 2 张，两张同为红桃的概率是多少？用最简分数表示。", "1/17", "contains"),
    ("contest29", "无向树 T 有 12 个顶点，删去任意一条边后得到几个连通分量？只输出数字。", "2", "number"),
    ("contest30", "计算 gcd(252, 105)（最大公约数）。只输出数字。", "21", "number"),
    # --- 第二批（31-50）：补数论、排列组合、图论、DP/字符串、概率、贪心 ---
    ("contest31", "计算 lcm(12, 18)（最小公倍数）。只输出数字。", "36", "number"),
    ("contest32", "100 以内（含 100）的素数共有多少个？只输出数字。", "25", "number"),
    ("contest33", "计算 2^10 mod 1000（1024 除以 1000 的余数）。只输出数字。", "24", "number"),
    ("contest34", "从 6 个不同元素中有序选取 2 个（排列数 A(6,2)）共有多少种？只输出数字。", "30", "number"),
    ("contest35", "完全图 K5 中不同的哈密顿回路有多少条（起点固定、方向不区分）？只输出数字。", "12", "number"),
    ("contest36", "十进制数 255 的十六进制表示（大写）是什么？只输出表示本身。", "FF", "exact"),
    ("contest37", "数组 [2,7,1,8,2,8] 的众数（出现次数最多的元素）是多少？只输出数字。", "8", "number"),
    ("contest38", "用面值 1、5、10、25 的硬币凑出 63，贪心策略下最少需要多少枚？只输出数字。", "6", "number"),
    ("contest39", "斐波那契数列 F(1)=F(2)=1。F(12) 等于多少？只输出数字。", "144", "number"),
    ("contest40", "把 3 个不同的球放入 2 个不同的盒子，每个盒子至少 1 个球，共有多少种放法？只输出数字。", "6", "number"),
    ("contest41", "二进制数 10110100 对应的十进制是多少？只输出数字。", "180", "number"),
    ("contest42", "1 到 1000 中能被 7 整除的整数共有多少个？只输出数字。", "142", "number"),
    ("contest43", "投掷两个公平六面骰子，点数之和为 7 的概率是多少？用最简分数表示。", "1/6", "contains"),
    ("contest44", "一棵完全二叉树的高度为 4（根为第 1 层），最多有多少个节点？只输出数字。", "15", "number"),
    ("contest45", "字符串 abcabcbb 的最长无重复字符子串长度是多少？只输出数字。", "3", "number"),
    ("contest46", "5 个人排成一排，其中甲乙两人必须相邻，共有多少种排法？只输出数字。", "48", "number"),
    ("contest47", "求最小的正整数 x，使 x 除以 7 余 3、除以 5 余 2。只输出数字。", "17", "number"),
    ("contest48", "对 8 个元素做归并排序，自底向上合并共经历多少层合并？只输出数字。", "3", "number"),
    ("contest49", "一个含 6 个顶点、5 条边的连通无向图，它一定是树吗？只输出选项字母。A. 一定是  B. 不一定", "A", "choice"),
    ("contest50", "字符串 abc 的不同子序列（含空序列）共有多少个？只输出数字。", "8", "number"),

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

TASK_NAMES = ("contest", "code", "agent_text", "agent_ocr")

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
]
OCR_DIR = HERE / "fixtures" / "agent_ocr"


def task_of(sid: str) -> str:
    if sid.startswith("agent_text"):
        return "agent_text"
    if sid.startswith("ocr"):
        return "agent_ocr"
    for t in ("contest", "code"):
        if sid.startswith(t):
            return t
    raise ValueError("unknown task id: " + sid)


def vision_models():
    """从 capability.json 取实测 vision=true 的模型 key；缺失时保守返回空集。"""
    try:
        caps = json.loads((HERE / "capability.json").read_text())
    except Exception:
        return set()
    return {k for k, v in (caps.get("models") or {}).items() if v.get("vision") is True}


def image_messages(image_file: str, question: str):
    b64 = base64.b64encode((OCR_DIR / image_file).read_bytes()).decode()
    return [{"role": "user", "content": [
        {"type": "text", "text": question},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
    ]}]


def ask(m, messages, max_tokens=512):
    """带重试的单题请求；返回 (answer, error)。

    gmlx 的 MTP 并发注入 bug 会产生偶发 500（Cannot broadcast array of
    shape (1,2,2) into (3,2,1)），与模型能力无关；仍失败的样本不进分母。
    """
    ans, err = "", ""
    for attempt in range(3):
        try:
            d, _ = chat(m["host"], m["id"], messages,
                        max_tokens=max_tokens, temperature=0.0)
            return answer_of(d), ""
        except Exception as e:
            err = str(e)
            if attempt < 2:
                time.sleep(1.5)
    return ans, err


def selfcheck():
    """回归门禁：改题后重跑前先校验结构，防止题量/ID/答案格式回归。"""
    ids = [r[0] for r in TASKS] + [r[0] for r in OCR_TASKS]
    text_questions = [r[1] for r in TASKS]
    # OCR 题允许题干相同（如两张验证码），identity 是图片本身。
    ocr_keys = [(r[1], r[2]) for r in OCR_TASKS]
    assert len(ids) == 174, "expected 174 tasks, got %d" % len(ids)
    assert len(set(ids)) == len(ids), "duplicate task id"
    assert len(set(text_questions)) == len(text_questions), "duplicate text question"
    assert len(set(ocr_keys)) == len(ocr_keys), "duplicate OCR image+question"
    for t in ("contest", "code", "agent_text"):
        n = sum(1 for r in TASKS if r[0].startswith(t))
        assert n == 50, "%s has %d tasks, expected 50" % (t, n)
    assert len(OCR_TASKS) == 24, "agent_ocr expects 24 tasks"
    for sid, q, expected, kind in TASKS:
        assert check(expected, expected, kind), "answer format invalid: %s" % sid
    for sid, img, q, expected, kind in OCR_TASKS:
        assert (OCR_DIR / img).exists(), "missing fixture: %s" % img
        assert check(expected, expected, kind), "answer format invalid: %s" % sid
    print("selfcheck OK: %d text + %d OCR tasks; ids/questions unique; fixtures present"
          % (len(TASKS), len(OCR_TASKS)),
          flush=True)


def run(sel=None):
    out = {}
    vision = vision_models()
    for key, m in (sel or selected()).items():
        t0 = time.time()
        rows = []
        for sid, q, expected, kind in TASKS:
            ans, err = ask(m, [{"role": "user", "content": q}])
            rows.append({
                "id": sid, "task": task_of(sid), "expected": expected,
                "answer": ans[:400], "ok": (not err) and task_check(ans, expected, kind),
                "error": err[:160],
            })
        # OCR 子集只对实测 vision=true 的模型跑；其余记 N/A，不按 0 分计入。
        ocr_skipped = key not in vision
        if not ocr_skipped:
            for sid, img, q, expected, kind in OCR_TASKS:
                ans, err = ask(m, image_messages(img, q), max_tokens=64)
                rows.append({
                    "id": sid, "task": "agent_ocr", "expected": expected,
                    "answer": ans[:400], "ok": (not err) and task_check(ans, expected, kind),
                    "error": err[:160],
                })
        by_task = {}
        for t in ("contest", "code", "agent_text"):
            cells = [r for r in rows if r["task"] == t]
            valid = [r for r in cells if not r["error"]]
            by_task[t] = {
                "accuracy": (round(sum(r["ok"] for r in valid) / len(valid), 4)
                             if valid else None),
                "correct": sum(r["ok"] for r in valid),
                "total": len(valid),
                "errors": len(cells) - len(valid),
            }
        if ocr_skipped:
            by_task["agent_ocr"] = {
                "accuracy": None, "correct": 0, "total": 0, "errors": 0,
                "skipped": True, "reason": "capability vision=false",
            }
        else:
            cells = [r for r in rows if r["task"] == "agent_ocr"]
            valid = [r for r in cells if not r["error"]]
            by_task["agent_ocr"] = {
                "accuracy": (round(sum(r["ok"] for r in valid) / len(valid), 4)
                             if valid else None),
                "correct": sum(r["ok"] for r in valid),
                "total": len(valid),
                "errors": len(cells) - len(valid),
                "skipped": False,
            }
        out[key] = {
            "task_accuracy": {t: by_task[t]["accuracy"] for t in TASK_NAMES},
            "by_task": by_task,
            "elapsed_s": round(time.time() - t0, 1),
            "detail": rows,
        }
        print("  %-7s contest=%s code=%s agent_text=%s agent_ocr=%s  errors=%d  (%.0fs)" % (
            key, *(("%.2f" % by_task[t]["accuracy"]) if by_task[t]["accuracy"] is not None
                   else "n/a" for t in TASK_NAMES),
            sum(by_task[t]["errors"] for t in TASK_NAMES), out[key]["elapsed_s"]),
            flush=True)
    return out


def main():
    sel = selected()
    print("=== 分任务族质量实测（%d 文本题 + %d OCR 题 × %d 模型）===" % (
        len(TASKS), len(OCR_TASKS), len(sel)), flush=True)
    selfcheck()
    models = run(sel)
    # 只测子集时并入已有结果：quality 全量一轮要一个多小时，加模型不该重跑老模型
    path = HERE / "quality_tasks.json"
    if len(sel) < len(__import__("spec_common").MODELS) and path.exists():
        try:
            prev = json.loads(path.read_text(encoding="utf-8")).get("models") or {}
        except Exception:
            prev = {}
        if prev:
            print("  并入已有 %d 个模型的质量结果" % len(prev), flush=True)
            prev.update(models)
            models = prev
    result = {
        "schema": 2,
        "method": {
            "tasks": {
                "contest": "竞赛解题：数学/信息学风格，程序化核对答案",
                "code": "代码工程：语言语义、调试、复杂度、工具链",
                "agent_text": "网页操控-文本接地：HTML/DOM/文字/浏览器 API，"
                              "工具已把页面文本化，模型不接触像素",
                "agent_ocr": "网页操控-视觉接地：从截图读取验证码/按钮/表单/数值，"
                             "仅 vision=true 模型可测",
            },
            "per_task": sum(1 for r in TASKS if r[0].startswith("contest")),
            "per_task_ocr": len(OCR_TASKS),
            "ocr_scope": "仅 capability.json 中 vision=true 的模型参与；"
                         "其余记 null（N/A），不按 0 分计入",
            "score": "每族 = 该族客观题正确率（0~1）；"
                     "agent_ocr 的 null 表示不具备视觉能力，而非 0 分",
            "checker": "bench_quality.check + 结论行优先复核（task_check）；"
                       "上游 500 重试 2 次，仍失败的样本不进分母",
            "limitation": "agent_text 为结构化文本场景，非真实浏览器执行；"
                          "agent_ocr 为合成截图，非真实站点；题目固定，"
                          "存在过拟合风险，故只作为相对排序信号",
            "thinking": "disabled",
            "fixtures": "fixtures/agent_ocr/*.png 由 make_agent_ocr_fixtures.swift "
                        "可复现生成（800x450）",
        },
        "models": models,
    }
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print("saved", path, flush=True)


if __name__ == "__main__":
    main()
