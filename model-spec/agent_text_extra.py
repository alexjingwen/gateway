"""agent_text 扩展 A：短问答题（agent_text51-90）。

原有 50 题（bench_quality_tasks.TASKS 里的 agent_text 段）覆盖的是 Playwright 主 API、
CSS/XPath 定位、验证码策略、简单几何。这 40 题补上原卷没涉及的面，仍全部程序化核对：

  - Playwright 的交互/等待/断言 API（press / setChecked / dblclick / count / waitForURL /
    route / evaluate / getByRole / getByText / setViewportSize / waitForTimeout / on / accept /
    dismiss / newContext / storageState / first / filter / toHaveCount）
  - 坐标与滚动几何（中心点、越界像素、右下角、多屏 scrollY、nth-child 表格定位）
  - 真实站点的判定策略（遮挡、骨架屏、下载、iframe、验证码重试）

答案格式与主卷一致：number / choice / exact / contains，由 bench_quality.check 核对。
"""

AGENT_TEXT_EXTRA = [
    ("agent_text51", "Playwright 中按下键盘的 Enter 键，应调用哪个方法？只输出方法名。", "press", "exact"),
    ("agent_text52", "Playwright 中把复选框置为已勾选（已勾选时保持不动，幂等），应调用哪个方法？只输出方法名。", "setChecked", "exact"),
    ("agent_text53", "Playwright 中双击某个元素，应调用哪个方法？只输出方法名。", "dblclick", "exact"),
    ("agent_text54", "Playwright 中获取一个 locator 当前匹配到的元素个数，应调用哪个方法？只输出方法名。", "count", "exact"),
    ("agent_text55", "Playwright 中等待页面跳转到某个 URL，应调用哪个方法？只输出方法名。", "waitForURL", "exact"),
    ("agent_text56", "Playwright 中拦截并改写页面的网络请求，应调用 page 的哪个方法？只输出方法名。", "route", "exact"),
    ("agent_text57", "Playwright 中在页面上下文里执行一段 JS 并取回返回值，应调用哪个方法？只输出方法名。", "evaluate", "exact"),
    ("agent_text58", "Playwright 中按无障碍角色定位元素（例如按钮），应使用哪个定位方法？只输出方法名。", "getByRole", "exact"),
    ("agent_text59", "Playwright 中按可见文本定位元素，应使用哪个定位方法？只输出方法名。", "getByText", "exact"),
    ("agent_text60", "Playwright 中把视口尺寸设为 1280×800，应调用哪个方法？只输出方法名。", "setViewportSize", "exact"),

    ("agent_text61", "CSS 选择器中选取 class 为 btn 的所有元素，写法是什么？只输出选择器。", ".btn", "exact"),
    ("agent_text62", "XPath 中选取所有 class 含 btn 的 div 元素，表达式是？只输出选项字母。A. //div[contains(@class,'btn')]  B. //div[@class='btn']  C. /div.btn", "A", "choice"),
    ("agent_text63", "JavaScript 中给元素绑定点击事件处理器，应调用哪个方法？只输出方法名。", "addEventListener", "exact"),
    ("agent_text64", "JavaScript 中由脚本主动派发一个 click 事件到元素上，应调用哪个方法？只输出方法名。", "dispatchEvent", "exact"),
    ("agent_text65", "JavaScript 中获取元素相对视口的位置和尺寸，应调用哪个方法？只输出方法名。", "getBoundingClientRect", "exact"),
    ("agent_text66", "JavaScript 中把元素滚动进可视区域，应调用哪个方法？只输出方法名。", "scrollIntoView", "exact"),

    ("agent_text67", "视口为 1280×800，某元素中心在 (640, 400)，该点是否是视口的正中心？只输出选项字母。A. 是  B. 否", "A", "choice"),
    ("agent_text68", "视口宽 1440px，目标元素中心 x=1500，需向右滚动至少多少像素才能进入视口？只输出数字。", "60", "number"),
    ("agent_text69", "元素宽 200 高 40，左上角坐标是 (100, 200)，其右下角坐标是多少？只输出 x,y 形式。", "300,240", "exact"),
    ("agent_text70", "内容每屏高 900px，滚到第 3 屏顶部时 scrollY 是多少像素？只输出数字。", "1800", "number"),
    ("agent_text71", "表格 12 行，每行 2 个操作按钮。要定位第 5 行第 2 个按钮，CSS 写法是？只输出选项字母。A. tr:nth-child(5) td:nth-child(2) button  B. tr:nth-child(2) td:nth-child(5) button  C. button:nth-child(5)", "A", "choice"),

    ("agent_text72", "Playwright 中强制等待固定毫秒数，应调用哪个方法？只输出方法名。", "waitForTimeout", "exact"),
    ("agent_text73", "为页面的 dialog 事件注册处理器，正确的是？只输出选项字母。A. page.on('dialog', handler)  B. page.waitForDialog()  C. page.dialog().accept()", "A", "choice"),
    ("agent_text74", "Playwright 中接受一个 alert 对话框，应调用 dialog 的哪个方法？只输出方法名。", "accept", "exact"),
    ("agent_text75", "Playwright 中拒绝一个 confirm 对话框，应调用 dialog 的哪个方法？只输出方法名。", "dismiss", "exact"),
    ("agent_text76", "Playwright 中在同一浏览器内新建一个独立的浏览器上下文，应调用哪个方法？只输出方法名。", "newContext", "exact"),
    ("agent_text77", "Playwright 中把登录态保存下来以便后续复用，应调用 context 的哪个方法？只输出方法名。", "storageState", "exact"),

    ("agent_text78", "点击后链接在新标签页打开，要操作新页面应怎么做？只输出选项字母。A. 取新产生的 page 对象  B. 原 page 会自动指向新页  C. 必须重启浏览器", "A", "choice"),
    ("agent_text79", "目标元素在视口下方，Playwright 的 click 默认会自动把它滚动进视口吗？只输出选项字母。A. 会  B. 不会", "A", "choice"),
    ("agent_text80", "目标按钮被页面顶部的 sticky 导航条遮挡，最稳妥的处理是？只输出选项字母。A. 加大 force 强行点击  B. 先滚动使元素离开遮挡区再点击  C. 改用固定坐标点击", "B", "choice"),
    ("agent_text81", "页面上有 3 个同名按钮，Playwright 中只取匹配到的第一个，应调用 locator 的哪个方法？只输出方法名。", "first", "exact"),
    ("agent_text82", "Playwright 中在一个 locator 内按文本进一步筛选子元素，应调用哪个方法？只输出方法名。", "filter", "exact"),
    ("agent_text83", "Playwright 断言 locator 匹配的元素数量，应使用哪个断言方法？只输出方法名。", "toHaveCount", "exact"),

    ("agent_text84", "页面加载 8 秒仍未完成，而默认超时未触发。最合适的动作是？只输出选项字母。A. 无限期继续等待  B. 有限重试，超时后报错并考虑刷新  C. 立即关闭浏览器", "B", "choice"),
    ("agent_text85", "页面先显示骨架屏，判断真实内容是否就绪最可靠的信号是？只输出选项字母。A. 骨架屏消失且目标文本出现  B. 固定等待 2 秒  C. 页面标题非空", "A", "choice"),
    ("agent_text86", "验证码允许重试 3 次，前两次识别结果不一致，第三次应该？只输出选项字母。A. 沿用第二次结果  B. 重新获取新的验证码再识别  C. 随机提交一个", "B", "choice"),
    ("agent_text87", "要操作 iframe 内的元素，Playwright 中第一步应做什么？只输出选项字母。A. 用 frameLocator 进入该 frame  B. 直接在 page 上 querySelector  C. 用 XPath 跨 frame 定位", "A", "choice"),
    ("agent_text88", "同一页面有 2 个 iframe，要稳定操作第 2 个，应优先采用？只输出选项字母。A. 按索引 nth(1) 定位  B. 按 iframe 的 name 或 src 特征定位  C. 任选一个", "B", "choice"),
    ("agent_text89", "点击后触发文件下载，Playwright 中捕获该下载的正确的是？只输出选项字母。A. 监听 page 的 download 事件  B. 读剪贴板  C. 截图后 OCR", "A", "choice"),
    ("agent_text90", "要确认表单已提交成功，最直接的证据是？只输出选项字母。A. 收到提交接口的 2xx 响应或 URL 跳转到目标页  B. 按钮颜色变化  C. 鼠标指针形状变化", "A", "choice"),
]
