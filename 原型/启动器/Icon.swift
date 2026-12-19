import AppKit

func draw(_ size: Int) -> Data {
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let c = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0,
                      space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    let scale = CGFloat(size) / 1024
    c.translateBy(x: 0, y: CGFloat(size))
    c.scaleBy(x: scale, y: -scale)
    let tile = CGMutablePath()
    tile.move(to: CGPoint(x: 360, y: 100))
    tile.addLine(to: CGPoint(x: 664, y: 100))
    tile.addCurve(to: CGPoint(x: 924, y: 360), control1: CGPoint(x: 853, y: 100), control2: CGPoint(x: 924, y: 171))
    tile.addLine(to: CGPoint(x: 924, y: 664))
    tile.addCurve(to: CGPoint(x: 664, y: 924), control1: CGPoint(x: 924, y: 853), control2: CGPoint(x: 853, y: 924))
    tile.addLine(to: CGPoint(x: 360, y: 924))
    tile.addCurve(to: CGPoint(x: 100, y: 664), control1: CGPoint(x: 171, y: 924), control2: CGPoint(x: 100, y: 853))
    tile.addLine(to: CGPoint(x: 100, y: 360))
    tile.addCurve(to: CGPoint(x: 360, y: 100), control1: CGPoint(x: 100, y: 171), control2: CGPoint(x: 171, y: 100))
    tile.closeSubpath()
    c.saveGState()
    c.setShadow(offset: CGSize(width: 0, height: -15 * scale), blur: 23 * scale,
                color: CGColor(gray: 0, alpha: 0.25))
    c.addPath(tile)
    c.fillPath()
    c.restoreGState()
    c.addPath(tile)
    c.clip()
    let gradient = CGGradient(colorSpace: space, colorComponents: [
        0.65, 0.57, 1.00, 1,  0.42, 0.35, 0.97, 1,  0.27, 0.22, 0.78, 1
    ], locations: [0, 0.49, 1], count: 3)!
    c.drawLinearGradient(gradient, start: CGPoint(x: 240, y: 100), end: CGPoint(x: 754, y: 914),
                         options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    c.addPath(tile)
    c.setLineWidth(10)
    c.setStrokeColor(CGColor(gray: 1, alpha: 0.21))
    c.strokePath()
    c.translateBy(x: 512 - 18.5 * 23, y: 512 - 18 * 23)
    c.scaleBy(x: 23, y: 23)
    c.setShadow(offset: CGSize(width: 0, height: -8 * scale), blur: 12 * scale,
                color: CGColor(red: 0.14, green: 0.05, blue: 0.59, alpha: 0.25))
    func stroke(_ x: CGFloat, _ y: CGFloat, _ dx: CGFloat, _ dy: CGFloat, _ light: Bool) {
        c.move(to: CGPoint(x: x, y: y))
        c.addLine(to: CGPoint(x: x + dx, y: y - dy))
        c.addLine(to: CGPoint(x: x + dx + (light ? 3 : 5), y: y - dy + (light ? 4 : 0)))
        c.addLine(to: CGPoint(x: x + 5, y: y))
        c.closePath()
        c.setFillColor(light ? CGColor(red: 0.80, green: 0.78, blue: 1, alpha: 1) : CGColor(gray: 1, alpha: 1))
        c.fillPath()
    }
    stroke(6, 22, 7, 13, false)
    stroke(12, 27, 10, 18, false)
    stroke(21, 27, 7, 13, true)
    return NSBitmapImageRep(cgImage: c.makeImage()!).representation(using: .png, properties: [:])!
}

let dest = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
for n in [16, 32, 128, 256, 512] {
    for scale in 1...2 {
        let name = "icon_\(n)x\(n)" + (scale == 2 ? "@2x" : "") + ".png"
        try draw(n * scale).write(to: dest.appendingPathComponent(name))
    }
}
