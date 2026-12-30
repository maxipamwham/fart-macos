// Private command-line helper. Decode only local files with macOS frameworks.
import AVFoundation
import ImageIO
import Foundation

enum MediaError: Error { case unsupported }

func save(_ image: CGImage, _ url: URL) throws {
    guard let output = CGImageDestinationCreateWithURL(url as CFURL, "public.jpeg" as CFString, 1, nil)
    else { throw MediaError.unsupported }
    CGImageDestinationAddImage(output, image, [kCGImageDestinationLossyCompressionQuality: 0.92] as CFDictionary)
    guard CGImageDestinationFinalize(output) else { throw MediaError.unsupported }
}

func codecName(_ description: CMFormatDescription) -> String {
    let code = CMFormatDescriptionGetMediaSubType(description)
    let bytes = [24, 16, 8, 0].map { UInt8(truncatingIfNeeded: code >> $0) }
    let tag = String(bytes: bytes, encoding: .ascii)?.trimmingCharacters(in: .whitespaces) ?? ""
    let names = ["avc1":"h264", "avc3":"h264", "hvc1":"hevc", "hev1":"hevc",
                 "mp4v":"mpeg4", ".mp3":"mp3", "aach":"aac", "aacp":"aac"]
    return names[tag] ?? (tag.isEmpty ? "unknown" : tag)
}

func probe(_ asset: AVAsset) throws {
    var streams = [[String: Any]]()
    for track in asset.tracks where track.mediaType == .audio || track.mediaType == .video {
        guard let desc = track.formatDescriptions.first else { continue }
        let format = desc as! CMFormatDescription
        let video = track.mediaType == .video
        var stream: [String: Any] = ["codec_type": video ? "video" : "audio",
                                     "codec_name": codecName(format)]
        if video {
            let size = CMVideoFormatDescriptionGetDimensions(format)
            stream["width"] = Int(size.width)
            stream["height"] = Int(size.height)
            if track.nominalFrameRate > 0 { stream["avg_frame_rate"] = String(track.nominalFrameRate) }
        } else if let audio = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee {
            stream["sample_rate"] = Int(audio.mSampleRate)
            stream["channels"] = Int(audio.mChannelsPerFrame)
        }
        streams.append(stream)
    }
    guard !streams.isEmpty else { throw MediaError.unsupported }
    var format: [String: Any] = [:]
    let duration = asset.duration.seconds
    if duration.isFinite && duration >= 0 { format["duration"] = duration }
    if let date = asset.creationDate?.dateValue {
        format["tags"] = ["creation_time": ISO8601DateFormatter().string(from: date)]
    }
    let data = try JSONSerialization.data(withJSONObject: ["streams": streams, "format": format])
    FileHandle.standardOutput.write(data)
}

// Whisper accepts 16 kHz mono samples directly. Stream PCM to a disposable file.
func audio(_ asset: AVAsset, _ destination: URL) throws {
    guard let track = asset.tracks(withMediaType: .audio).first else { throw MediaError.unsupported }
    let reader = try AVAssetReader(asset: asset)
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
        AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
        AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false,
        AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false])
    guard reader.canAdd(output) else { throw MediaError.unsupported }
    reader.add(output)
    guard FileManager.default.createFile(atPath: destination.path, contents: nil),
          reader.startReading() else { throw MediaError.unsupported }
    let file = try FileHandle(forWritingTo: destination)
    defer { try? file.close() }
    while let sample = output.copyNextSampleBuffer() {
        try autoreleasepool {
            guard let block = CMSampleBufferGetDataBuffer(sample) else { throw MediaError.unsupported }
            let length = CMBlockBufferGetDataLength(block)
            if length == 0 { return }
            var chunk = Data(count: length)
            let status = chunk.withUnsafeMutableBytes { buffer in
                CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: buffer.baseAddress!)
            }
            guard status == kCMBlockBufferNoErr else { throw MediaError.unsupported }
            try file.write(contentsOf: chunk)
        }
    }
    guard reader.status == .completed else { throw MediaError.unsupported }
}

func decode(_ args: [String]) throws {
    guard args.count >= 3 else { throw MediaError.unsupported }
    let url = URL(fileURLWithPath: args[2])
    if args[1] == "probe" { return try probe(AVURLAsset(url: url)) }
    if args[1] == "audio", args.count == 4 {
        return try audio(AVURLAsset(url: url), URL(fileURLWithPath: args[3]))
    }
    if args[1] == "frames" {
        guard args.count == 5, let interval = Double(args[4]), interval.isFinite, interval >= 0.1
        else { throw MediaError.unsupported }
        let asset = AVURLAsset(url: url)
        guard let track = asset.tracks(withMediaType: .video).first else { throw MediaError.unsupported }
        let duration = track.timeRange.duration.seconds
        guard duration.isFinite, duration > 0 else { throw MediaError.unsupported }
        let generator = AVAssetImageGenerator(asset: asset)
        generator.appliesPreferredTrackTransform = true
        generator.maximumSize = CGSize(width: 320, height: 320)
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = CMTime(seconds: 0.05, preferredTimescale: 600)
        let folder = URL(fileURLWithPath: args[3], isDirectory: true)
        var i = 0
        while Double(i) * interval < duration {
            try autoreleasepool {
                let time = CMTimeAdd(track.timeRange.start, CMTime(seconds: Double(i) * interval, preferredTimescale: 60000))
                let frame = try generator.copyCGImage(at: time, actualTime: nil)
                try save(frame, folder.appendingPathComponent(String(format: "frame_%03d.jpg", i + 1)))
            }
            i += 1
        }
        return
    }
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let type = CGImageSourceGetType(source) as String?, type.hasPrefix("public.hei")
    else { throw MediaError.unsupported }
    let index = CGImageSourceGetPrimaryImageIndex(source)
    if args[1] == "info" {
        guard let props = CGImageSourceCopyPropertiesAtIndex(source, index, nil) as? [CFString: Any],
              let width = props[kCGImagePropertyPixelWidth] as? Int,
              let height = props[kCGImagePropertyPixelHeight] as? Int else { throw MediaError.unsupported }
        print(width, height)
        return
    }
    let options: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true, kCGImageSourceThumbnailMaxPixelSize: 1600]
    guard args[1] == "image", args.count == 4,
          let image = CGImageSourceCreateThumbnailAtIndex(source, index, options as CFDictionary)
    else { throw MediaError.unsupported }
    try save(image, URL(fileURLWithPath: args[3]))
}

do { try decode(CommandLine.arguments) } catch { exit(1) }
