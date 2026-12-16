import Foundation
import Vision
import ImageIO

func ocrImage(at path: String, languages: [String]) -> ([String], Error?) {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return ([], NSError(domain: "macos_ocr", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to load image: \(path)"]))
    }

    var lines: [String] = []
    var reqError: Error? = nil
    let request = VNRecognizeTextRequest { req, err in
        if let err = err {
            reqError = err
            return
        }
        guard let observations = req.results as? [VNRecognizedTextObservation] else {
            return
        }
        // Sort top-to-bottom (Vision coordinate origin is bottom-left)
        let sorted = observations.sorted { $0.boundingBox.midY > $1.boundingBox.midY }
        for obs in sorted {
            if let top = obs.topCandidates(1).first {
                let txt = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
                if !txt.isEmpty {
                    lines.append(txt)
                }
            }
        }
    }
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    if !languages.isEmpty {
        request.recognitionLanguages = languages
    }

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return ([], error)
    }
    return (lines, reqError)
}

var args = Array(CommandLine.arguments.dropFirst())
var languages = ["en-US"]
if args.count >= 2 && args[0] == "--lang" {
    languages = [args[1]]
    args = Array(args.dropFirst(2))
}

if args.isEmpty {
    fputs("Usage: macos_ocr [--lang en-US] <image1.png> [image2.png ...]\n", stderr)
    exit(2)
}

var allLines: [String] = []
var firstError: Error? = nil
for imgPath in args {
    let (lines, err) = ocrImage(at: imgPath, languages: languages)
    if let err = err, firstError == nil {
        firstError = err
    }
    allLines.append(contentsOf: lines)
}

if allLines.isEmpty, let err = firstError {
    fputs("Vision OCR error: \(err.localizedDescription)\n", stderr)
    exit(1)
}

for line in allLines {
    print(line)
}
