// 生成 agent_ocr 视觉接地测试图片（可复现）。
// 无 Pillow，改用系统 CoreGraphics/CoreText；输出 800x450 PNG。
// 用法：swift make_agent_ocr_fixtures.swift
import Foundation
import CoreGraphics
import CoreText
import ImageIO
import UniformTypeIdentifiers

let W = 800, H = 450
let outDir = "/Users/claw/.ollama-token-gateway/model-spec/fixtures/agent_ocr"

func newCtx() -> CGContext {
    let cs = CGColorSpaceCreateDeviceRGB()
    let ctx = CGContext(data: nil, width: W, height: H, bitsPerComponent: 8,
                        bytesPerRow: 0, space: cs,
                        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    ctx.fill(CGRect(x: 0, y: 0, width: W, height: H))
    return ctx
}

func font(_ name: String, _ size: CGFloat) -> CTFont {
    CTFontCreateWithName(name as CFString, size, nil)
}

func line(_ s: String, _ f: CTFont, _ color: CGColor) -> CTLine {
    let attrs = [kCTFontAttributeName: f, kCTForegroundColorAttributeName: color] as CFDictionary
    let attr = CFAttributedStringCreate(nil, s as CFString, attrs)!
    return CTLineCreateWithAttributedString(attr)
}

func widthOf(_ s: String, _ f: CTFont) -> CGFloat {
    CGFloat(CTLineGetTypographicBounds(line(s, f, CGColor(red: 0, green: 0, blue: 0, alpha: 1)), nil, nil, nil))
}

func draw(_ ctx: CGContext, _ s: String, x: CGFloat, baselineY: CGFloat, f: CTFont, color: CGColor) {
    ctx.textPosition = CGPoint(x: x, y: baselineY)
    CTLineDraw(line(s, f, color), ctx)
}

func drawCentered(_ ctx: CGContext, _ s: String, cx: CGFloat, baselineY: CGFloat, f: CTFont, color: CGColor) {
    let w = widthOf(s, f)
    draw(ctx, s, x: cx - w / 2, baselineY: baselineY, f: f, color: color)
}

func save(_ ctx: CGContext, _ name: String) {
    let img = ctx.makeImage()!
    let url = URL(fileURLWithPath: outDir + "/" + name) as CFURL
    let dest = CGImageDestinationCreateWithURL(url, UTType.png.identifier as CFString, 1, nil)!
    CGImageDestinationAddImage(dest, img, nil)
    guard CGImageDestinationFinalize(dest) else { fatalError("write failed: " + name) }
    print("wrote", name)
}

let black = CGColor(red: 0.10, green: 0.10, blue: 0.13, alpha: 1)
let grey = CGColor(red: 0.55, green: 0.55, blue: 0.60, alpha: 1)
let red = CGColor(red: 0.86, green: 0.20, blue: 0.22, alpha: 1)
let blue = CGColor(red: 0.13, green: 0.42, blue: 0.86, alpha: 1)
let white = CGColor(red: 1, green: 1, blue: 1, alpha: 1)

// 1-2 验证码：大字 + 干扰线
func captcha(_ name: String, _ code: String) {
    let ctx = newCtx()
    ctx.setStrokeColor(CGColor(red: 0.78, green: 0.78, blue: 0.84, alpha: 1))
    ctx.setLineWidth(2)
    let segs: [(CGFloat, CGFloat, CGFloat, CGFloat)] = [
        (70, 120, 730, 300), (60, 330, 740, 150), (110, 70, 690, 380), (90, 250, 710, 210),
    ]
    for s in segs {
        ctx.move(to: CGPoint(x: s.0, y: s.1))
        ctx.addLine(to: CGPoint(x: s.2, y: s.3))
        ctx.strokePath()
    }
    let f = font("Helvetica-Bold", 112)
    drawCentered(ctx, code, cx: CGFloat(W) / 2, baselineY: 170, f: f, color: black)
    save(ctx, name)
}

// 3-4 按钮
func button(_ name: String, _ label: String, bg: CGColor, fontName: String, size: CGFloat) {
    let ctx = newCtx()
    let bw: CGFloat = 300, bh: CGFloat = 96
    let rect = CGRect(x: (CGFloat(W) - bw) / 2, y: (CGFloat(H) - bh) / 2, width: bw, height: bh)
    ctx.addPath(CGPath(roundedRect: rect, cornerWidth: 16, cornerHeight: 16, transform: nil))
    ctx.setFillColor(bg)
    ctx.fillPath()
    let f = font(fontName, size)
    var ascent: CGFloat = 0, descent: CGFloat = 0
    let l = line(label, f, white)
    _ = CTLineGetTypographicBounds(l, &ascent, &descent, nil)
    let baseline = rect.midY - (ascent - descent) / 2
    drawCentered(ctx, label, cx: rect.midX, baselineY: baseline, f: f, color: white)
    save(ctx, name)
}

// 5 表单标签 + 输入框
func formLabel(_ name: String) {
    let ctx = newCtx()
    draw(ctx, "Email", x: 120, baselineY: 290, f: font("Helvetica-Bold", 46), color: black)
    let rect = CGRect(x: 120, y: 160, width: 560, height: 74)
    ctx.addPath(CGPath(roundedRect: rect, cornerWidth: 8, cornerHeight: 8, transform: nil))
    ctx.setStrokeColor(grey)
    ctx.setLineWidth(2)
    ctx.strokePath()
    draw(ctx, "name@example.com", x: 142, baselineY: 188, f: font("Helvetica", 30), color: grey)
    save(ctx, name)
}

// 6 价格
func price(_ name: String) {
    let ctx = newCtx()
    drawCentered(ctx, "$49.99", cx: CGFloat(W) / 2, baselineY: 170,
                 f: font("Helvetica-Bold", 120), color: black)
    save(ctx, name)
}

// 7 错误提示
func errorBanner(_ name: String) {
    let ctx = newCtx()
    ctx.setFillColor(red)
    ctx.fillEllipse(in: CGRect(x: 95, y: 195, width: 62, height: 62))
    drawCentered(ctx, "!", cx: 126, baselineY: 206, f: font("Helvetica-Bold", 46), color: white)
    draw(ctx, "Invalid password", x: 180, baselineY: 218,
         f: font("Helvetica-Bold", 52), color: red)
    save(ctx, name)
}

// 8 弹窗两个按钮
func dialog(_ name: String) {
    let ctx = newCtx()
    let card = CGRect(x: 110, y: 70, width: 580, height: 310)
    ctx.addPath(CGPath(roundedRect: card, cornerWidth: 18, cornerHeight: 18, transform: nil))
    ctx.setFillColor(CGColor(red: 0.96, green: 0.96, blue: 0.97, alpha: 1))
    ctx.fillPath()
    ctx.setStrokeColor(grey)
    ctx.setLineWidth(2)
    ctx.addPath(CGPath(roundedRect: card, cornerWidth: 18, cornerHeight: 18, transform: nil))
    ctx.strokePath()
    drawCentered(ctx, "Allow notifications?", cx: 400, baselineY: 300,
                 f: font("Helvetica-Bold", 44), color: black)
    // 两个按钮
    func btn(_ r: CGRect, _ t: String, _ bg: CGColor) {
        ctx.addPath(CGPath(roundedRect: r, cornerWidth: 10, cornerHeight: 10, transform: nil))
        ctx.setFillColor(bg)
        ctx.fillPath()
        var a: CGFloat = 0, d: CGFloat = 0
        let f = font("Helvetica-Bold", 34)
        let l = line(t, f, white)
        _ = CTLineGetTypographicBounds(l, &a, &d, nil)
        drawCentered(ctx, t, cx: r.midX, baselineY: r.midY - (a - d) / 2, f: f, color: white)
    }
    btn(CGRect(x: 180, y: 120, width: 190, height: 70), "Accept", CGColor(red: 0.55, green: 0.55, blue: 0.60, alpha: 1))
    btn(CGRect(x: 430, y: 120, width: 190, height: 70), "Reject", blue)
    save(ctx, name)
}

// 9 计数
func redDots(_ name: String, count: Int) {
    let ctx = newCtx()
    ctx.setFillColor(red)
    let gap: CGFloat = 150
    let startX = (CGFloat(W) - CGFloat(count - 1) * gap) / 2
    for i in 0..<count {
        ctx.fillEllipse(in: CGRect(x: startX + CGFloat(i) * gap - 45, y: 180, width: 90, height: 90))
    }
    save(ctx, name)
}

// 10 箭头
func arrowRight(_ name: String) {
    let ctx = newCtx()
    ctx.setStrokeColor(black)
    ctx.setLineWidth(14)
    ctx.setLineCap(.round)
    ctx.move(to: CGPoint(x: 150, y: 225))
    ctx.addLine(to: CGPoint(x: 640, y: 225))
    ctx.strokePath()
    ctx.move(to: CGPoint(x: 640, y: 225))
    ctx.addLine(to: CGPoint(x: 560, y: 285))
    ctx.move(to: CGPoint(x: 640, y: 225))
    ctx.addLine(to: CGPoint(x: 560, y: 165))
    ctx.strokePath()
    save(ctx, name)
}

// 11 坐标文本
func coords(_ name: String) {
    let ctx = newCtx()
    drawCentered(ctx, "x=120, y=45", cx: CGFloat(W) / 2, baselineY: 190,
                 f: font("Menlo-Regular", 64), color: black)
    save(ctx, name)
}

// 12 表格
func table(_ name: String) {
    let ctx = newCtx()
    ctx.setStrokeColor(grey)
    ctx.setLineWidth(2)
    ctx.move(to: CGPoint(x: 120, y: 250)); ctx.addLine(to: CGPoint(x: 680, y: 250)); ctx.strokePath()
    ctx.move(to: CGPoint(x: 120, y: 150)); ctx.addLine(to: CGPoint(x: 680, y: 150)); ctx.strokePath()
    draw(ctx, "Item", x: 140, baselineY: 295, f: font("Helvetica-Bold", 36), color: grey)
    draw(ctx, "Total", x: 140, baselineY: 185, f: font("Helvetica-Bold", 44), color: black)
    let f = font("Helvetica-Bold", 44)
    let w = widthOf("2026", f)
    draw(ctx, "2026", x: 660 - w, baselineY: 185, f: f, color: black)
    save(ctx, name)
}

// 13 小写混合验证码：字符更细、干扰线更密
func captchaLower(_ name: String, _ code: String) {
    let ctx = newCtx()
    ctx.setStrokeColor(CGColor(red: 0.72, green: 0.74, blue: 0.80, alpha: 1))
    ctx.setLineWidth(3)
    let segs: [(CGFloat, CGFloat, CGFloat, CGFloat)] = [
        (40, 90, 760, 360), (30, 380, 770, 80), (60, 200, 740, 260),
        (50, 300, 750, 130), (120, 40, 680, 410),
    ]
    for s in segs {
        ctx.move(to: CGPoint(x: s.0, y: s.1))
        ctx.addLine(to: CGPoint(x: s.2, y: s.3))
        ctx.strokePath()
    }
    drawCentered(ctx, code, cx: CGFloat(W) / 2, baselineY: 175,
                 f: font("Helvetica-Bold", 104), color: black)
    save(ctx, name)
}

// 14 图标语义：放大镜
func iconSearch(_ name: String) {
    let ctx = newCtx()
    ctx.setStrokeColor(black)
    ctx.setLineWidth(16)
    ctx.strokeEllipse(in: CGRect(x: 250, y: 150, width: 180, height: 180))
    ctx.setLineCap(.round)
    ctx.move(to: CGPoint(x: 400, y: 200))
    ctx.addLine(to: CGPoint(x: 520, y: 80))
    ctx.strokePath()
    save(ctx, name)
}

// 15 复选框已勾选
func checkbox(_ name: String, checked: Bool) {
    let ctx = newCtx()
    let box = CGRect(x: 220, y: 145, width: 140, height: 140)
    ctx.addPath(CGPath(roundedRect: box, cornerWidth: 12, cornerHeight: 12, transform: nil))
    ctx.setStrokeColor(checked ? blue : grey)
    ctx.setLineWidth(6)
    ctx.strokePath()
    if checked {
        ctx.addPath(CGPath(roundedRect: box, cornerWidth: 12, cornerHeight: 12, transform: nil))
        ctx.setFillColor(blue)
        ctx.fillPath()
        ctx.setStrokeColor(white)
        ctx.setLineWidth(14)
        ctx.setLineCap(.round)
        ctx.move(to: CGPoint(x: 250, y: 215))
        ctx.addLine(to: CGPoint(x: 285, y: 180))
        ctx.addLine(to: CGPoint(x: 340, y: 245))
        ctx.strokePath()
    }
    draw(ctx, "Remember me", x: 400, baselineY: 205,
         f: font("Helvetica", 44), color: black)
    save(ctx, name)
}

// 16 进度条
func progress(_ name: String, pct: Int) {
    let ctx = newCtx()
    let bar = CGRect(x: 120, y: 190, width: 560, height: 60)
    ctx.addPath(CGPath(roundedRect: bar, cornerWidth: 14, cornerHeight: 14, transform: nil))
    ctx.setFillColor(CGColor(red: 0.90, green: 0.91, blue: 0.93, alpha: 1))
    ctx.fillPath()
    let fill = CGRect(x: 120, y: 190, width: 560 * CGFloat(pct) / 100.0, height: 60)
    ctx.addPath(CGPath(roundedRect: fill, cornerWidth: 14, cornerHeight: 14, transform: nil))
    ctx.setFillColor(blue)
    ctx.fillPath()
    drawCentered(ctx, "\(pct)%", cx: CGFloat(W) / 2, baselineY: 330,
                 f: font("Helvetica-Bold", 54), color: black)
    save(ctx, name)
}

// 17 时间戳
func clock(_ name: String, _ t: String) {
    let ctx = newCtx()
    drawCentered(ctx, t, cx: CGFloat(W) / 2, baselineY: 175,
                 f: font("Menlo-Bold", 150), color: black)
    save(ctx, name)
}

// 18 禁用按钮（灰底灰字）
func disabledButton(_ name: String, _ label: String) {
    let ctx = newCtx()
    let bw: CGFloat = 320, bh: CGFloat = 96
    let rect = CGRect(x: (CGFloat(W) - bw) / 2, y: (CGFloat(H) - bh) / 2, width: bw, height: bh)
    ctx.addPath(CGPath(roundedRect: rect, cornerWidth: 16, cornerHeight: 16, transform: nil))
    ctx.setFillColor(CGColor(red: 0.86, green: 0.87, blue: 0.89, alpha: 1))
    ctx.fillPath()
    var a: CGFloat = 0, d: CGFloat = 0
    let f = font("Helvetica-Bold", 42)
    let l = line(label, f, grey)
    _ = CTLineGetTypographicBounds(l, &a, &d, nil)
    drawCentered(ctx, label, cx: rect.midX, baselineY: rect.midY - (a - d) / 2, f: f, color: grey)
    save(ctx, name)
}

// 19 小字地址
func address(_ name: String, _ s: String) {
    let ctx = newCtx()
    drawCentered(ctx, s, cx: CGFloat(W) / 2, baselineY: 190,
                 f: font("Helvetica", 52), color: black)
    save(ctx, name)
}

// 20 带千分位金额
func money(_ name: String, _ s: String) {
    let ctx = newCtx()
    drawCentered(ctx, s, cx: CGFloat(W) / 2, baselineY: 170,
                 f: font("Helvetica-Bold", 118), color: black)
    save(ctx, name)
}

// 21 柱状图（最高柱 42）
func barChart(_ name: String) {
    let ctx = newCtx()
    let vals = [12, 42, 28, 35]
    let baseY: CGFloat = 110
    let bw: CGFloat = 90
    let gap: CGFloat = 70
    let startX = (CGFloat(W) - CGFloat(vals.count) * bw - CGFloat(vals.count - 1) * gap) / 2
    ctx.setStrokeColor(grey)
    ctx.setLineWidth(2)
    ctx.move(to: CGPoint(x: 60, y: baseY)); ctx.addLine(to: CGPoint(x: 740, y: baseY)); ctx.strokePath()
    for (i, v) in vals.enumerated() {
        let h = CGFloat(v) * 6.2
        let r = CGRect(x: startX + CGFloat(i) * (bw + gap), y: baseY, width: bw, height: h)
        ctx.setFillColor(i == 1 ? blue : CGColor(red: 0.62, green: 0.66, blue: 0.74, alpha: 1))
        ctx.fill(r)
        let f = font("Helvetica-Bold", 34)
        let w = widthOf("\(v)", f)
        draw(ctx, "\(v)", x: r.midX - w / 2, baselineY: baseY + h + 44, f: f, color: black)
    }
    save(ctx, name)
}

// 22 纯色块
func colorBlock(_ name: String, _ c: CGColor) {
    let ctx = newCtx()
    ctx.setFillColor(c)
    ctx.fill(CGRect(x: 210, y: 105, width: 380, height: 240))
    save(ctx, name)
}

// 23 导航菜单（Home 高亮）
func navMenu(_ name: String) {
    let ctx = newCtx()
    let items = ["Home", "Settings", "Help"]
    for (i, t) in items.enumerated() {
        let r = CGRect(x: 160, y: 300 - CGFloat(i) * 92, width: 420, height: 74)
        if i == 0 {
            ctx.addPath(CGPath(roundedRect: r, cornerWidth: 10, cornerHeight: 10, transform: nil))
            ctx.setFillColor(blue)
            ctx.fillPath()
        }
        draw(ctx, t, x: 200, baselineY: r.minY + 50,
             f: font("Helvetica-Bold", 40), color: i == 0 ? white : black)
    }
    save(ctx, name)
}

// 24 错误码
func errorCode(_ name: String, _ s: String) {
    let ctx = newCtx()
    drawCentered(ctx, s, cx: CGFloat(W) / 2, baselineY: 180,
                 f: font("Menlo-Bold", 96), color: red)
    save(ctx, name)
}

captcha("ocr01_captcha.png", "K7Q2")
captcha("ocr02_captcha.png", "9F3M")
captchaLower("ocr13_captcha_lower.png", "b8Xw")
iconSearch("ocr14_icon_search.png")
checkbox("ocr15_checkbox.png", checked: true)
progress("ocr16_progress.png", pct: 65)
clock("ocr17_clock.png", "14:37")
disabledButton("ocr18_disabled.png", "Submit")
address("ocr19_address.png", "221B Baker Street")
money("ocr20_money.png", "$1,299.00")
barChart("ocr21_barchart.png")
colorBlock("ocr22_color.png", CGColor(red: 0.13, green: 0.42, blue: 0.86, alpha: 1))
navMenu("ocr23_nav.png")
errorCode("ocr24_errorcode.png", "ERR_502")
button("ocr03_button.png", "Submit", bg: red, fontName: "Helvetica-Bold", size: 42)
button("ocr04_button_cn.png", "登录", bg: blue, fontName: "PingFangSC-Regular", size: 46)
formLabel("ocr05_form.png")
price("ocr06_price.png")
errorBanner("ocr07_error.png")
dialog("ocr08_dialog.png")
redDots("ocr09_count.png", count: 3)
arrowRight("ocr10_arrow.png")
coords("ocr11_coords.png")
table("ocr12_table.png")
print("done")
