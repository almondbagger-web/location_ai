// Apple Vision person detector. Reads image paths (one per line) from stdin,
// prints one JSON line per image: {"path":..,"person":bool,"score":..,"reasons":[..]}
// Detectors: VNDetectHumanRectanglesRequest (full body, full image + 2x2 tiles),
// VNDetectFaceRectanglesRequest, VNClassifyImageRequest (people-related labels).
import Foundation
import Vision
import ImageIO
import CoreGraphics

let peopleLabels: Set<String> = ["people","person","adult","child","crowd","baby","teen","portrait","selfie","face","wedding","bride","groom","sport","athlete","dancer","performer","musician","audience","men","women","girl","boy","hand","finger","foot","leg","skin"]
let humanThreshold: Float = Float(ProcessInfo.processInfo.environment["HUMAN_MIN_CONF"] ?? "0.15") ?? 0.15
let faceThreshold: Float = Float(ProcessInfo.processInfo.environment["FACE_MIN_CONF"] ?? "0.3") ?? 0.3
let classThreshold: Float = Float(ProcessInfo.processInfo.environment["CLASS_MIN_CONF"] ?? "0.12") ?? 0.12

func loadImage(_ path: String) -> CGImage? {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else { return nil }
    let opts: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
                                 kCGImageSourceCreateThumbnailWithTransform: true,
                                 kCGImageSourceThumbnailMaxPixelSize: 2400]
    return CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary)
}

func humans(_ img: CGImage) -> Float {
    let req = VNDetectHumanRectanglesRequest()
    req.upperBodyOnly = false
    let h = VNImageRequestHandler(cgImage: img, options: [:])
    try? h.perform([req])
    return (req.results ?? []).map { $0.confidence }.max() ?? 0
}

func esc(_ s: String) -> String {
    var o = ""
    for c in s.unicodeScalars {
        switch c {
        case "\"": o += "\\\""
        case "\\": o += "\\\\"
        case "\n": o += "\\n"
        default:
            if c.value < 0x20 { o += String(format: "\\u%04x", c.value) } else { o.unicodeScalars.append(c) }
        }
    }
    return o
}

while let line = readLine() {
    let path = line.trimmingCharacters(in: .whitespacesAndNewlines)
    if path.isEmpty { continue }
    autoreleasepool {
        guard let img = loadImage(path) else {
            print("{\"path\":\"\(esc(path))\",\"error\":\"load\",\"person\":true,\"score\":1,\"reasons\":[\"unreadable\"]}")
            fflush(stdout); return
        }
        var reasons: [String] = []
        var score: Float = 0
        // full-body humans on full frame
        let hFull = humans(img)
        if hFull >= humanThreshold { reasons.append(String(format: "human:%.2f", hFull)) }
        score = max(score, hFull)
        // 2x2 overlapping tiles for small / distant figures
        let w = img.width, hgt = img.height
        let tw = Int(Double(w) * 0.6), th = Int(Double(hgt) * 0.6)
        for (x, y) in [(0, 0), (w - tw, 0), (0, hgt - th), (w - tw, hgt - th)] {
            if let tile = img.cropping(to: CGRect(x: x, y: y, width: tw, height: th)) {
                let s = humans(tile)
                if s >= humanThreshold { reasons.append(String(format: "human_tile:%.2f", s)) }
                score = max(score, s)
            }
        }
        // faces (incl. reflections / posters)
        let fr = VNDetectFaceRectanglesRequest()
        let cr = VNClassifyImageRequest()
        let handler = VNImageRequestHandler(cgImage: img, options: [:])
        try? handler.perform([fr, cr])
        let fmax = (fr.results ?? []).map { $0.confidence }.max() ?? 0
        if fmax >= faceThreshold { reasons.append(String(format: "face:%.2f", fmax)) }
        score = max(score, fmax)
        for obs in (cr.results ?? []) where obs.confidence >= classThreshold && peopleLabels.contains(obs.identifier) {
            reasons.append(String(format: "label:%@:%.2f", obs.identifier, obs.confidence))
            score = max(score, obs.confidence)
        }
        let top = (cr.results ?? []).filter { $0.confidence >= 0.2 }.prefix(8).map { "\"\(esc($0.identifier)):\(String(format: "%.2f", $0.confidence))\"" }.joined(separator: ",")
        let person = !reasons.isEmpty
        let rs = reasons.map { "\"\(esc($0))\"" }.joined(separator: ",")
        print("{\"path\":\"\(esc(path))\",\"person\":\(person),\"score\":\(String(format: "%.3f", score)),\"w\":\(w),\"h\":\(hgt),\"reasons\":[\(rs)],\"labels\":[\(top)]}")
        fflush(stdout)
    }
}
