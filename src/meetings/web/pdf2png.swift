// Render PDFs to transparent PNGs at a given scale (keeps alpha, unlike `qlmanage -t`).
// Usage: pdf2png <scale> <out-dir> <file.pdf>...        first page of each -> <out-dir>/<file.pdf>.png
//        pdf2png --pages <scale> <out-dir> <file.pdf>    every page -> <out-dir>/page-001.png, page-002.png, ...
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

var args = CommandLine.arguments
let allPages = args.count > 1 && args[1] == "--pages"
if allPages { args.remove(at: 1) }
guard args.count >= 4, let scale = Double(args[1]) else {
    FileHandle.standardError.write("usage: pdf2png <scale> <out-dir> <file.pdf>...\n".data(using: .utf8)!)
    exit(2)
}
let outDir = URL(fileURLWithPath: args[2])
func render(_ page: CGPDFPage, to out: URL) {
    let box = page.getBoxRect(.cropBox)
    let w = max(1, Int((box.width * scale).rounded())), h = max(1, Int((box.height * scale).rounded()))
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpace(name: CGColorSpace.sRGB)!,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return }
    ctx.clear(CGRect(x: 0, y: 0, width: w, height: h))
    ctx.scaleBy(x: CGFloat(w) / box.width, y: CGFloat(h) / box.height)
    ctx.translateBy(x: -box.minX, y: -box.minY)
    ctx.drawPDFPage(page)
    guard let img = ctx.makeImage(),
          let dst = CGImageDestinationCreateWithURL(out as CFURL, UTType.png.identifier as CFString, 1, nil) else { return }
    CGImageDestinationAddImage(dst, img, nil)
    CGImageDestinationFinalize(dst)
}
for path in args[3...] {
    let url = URL(fileURLWithPath: path)
    guard let doc = CGPDFDocument(url as CFURL) else { continue }
    if allPages {
        for n in 1...max(1, doc.numberOfPages) {
            if let page = doc.page(at: n) { render(page, to: outDir.appendingPathComponent(String(format: "page-%03d.png", n))) }
        }
    } else if let page = doc.page(at: 1) {
        render(page, to: outDir.appendingPathComponent(url.lastPathComponent + ".png"))
    }
}
