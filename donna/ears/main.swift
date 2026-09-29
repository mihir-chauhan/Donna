// Donna Ears: a tiny background helper that owns the microphone permission
// and streams audio from one named input device to Donna over a unix socket.
//
//   donna-ears --socket PATH     serve (run by launchd, see donna/ears.py)
//   donna-ears --selftest        check the mixdown/resampling path offline
//
// Protocol: the client sends ONE JSON line, then
//   {"cmd":"status"}   -> {"ok":true,"mic":"...","devices":[...],"pid":N}
//   {"cmd":"request"}  -> asks macOS for microphone access, then {"ok":true,"mic":"..."}
//   {"cmd":"capture","device":"BlackHole 2ch","rate":16000}
//                      -> {"ok":true,"rate":16000} then raw little-endian
//                         float32 mono samples until the client hangs up.
import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

func log(_ s: String) {
    FileHandle.standardError.write(("donna-ears: " + s + "\n").data(using: .utf8)!)
}

// ------------------------------------------------------------ permission
func micStatus() -> String {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized: return "authorized"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "undetermined"
    @unknown default: return "unknown"
    }
}

// ------------------------------------------------------------ CoreAudio devices
struct InputDevice {
    let id: AudioObjectID
    let name: String
    let uid: String
    let channels: Int
    let rate: Double
}

func address(_ sel: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal)
    -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope,
                               mElement: kAudioObjectPropertyElementMain)
}

func stringProperty(_ id: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var addr = address(sel)
    var value: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let err = withUnsafeMutablePointer(to: &value) {
        AudioObjectGetPropertyData(id, &addr, 0, nil, &size, $0)
    }
    guard err == noErr, let v = value else { return nil }
    return v.takeRetainedValue() as String
}

func inputChannels(_ id: AudioObjectID) -> Int {
    var addr = address(kAudioDevicePropertyStreamConfiguration, kAudioDevicePropertyScopeInput)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr, size > 0 else { return 0 }
    let raw = UnsafeMutableRawPointer.allocate(
        byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
    defer { raw.deallocate() }
    guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr else { return 0 }
    let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
    return list.reduce(0) { $0 + Int($1.mNumberChannels) }
}

func nominalRate(_ id: AudioObjectID) -> Double {
    var addr = address(kAudioDevicePropertyNominalSampleRate)
    var rate: Float64 = 0
    var size = UInt32(MemoryLayout<Float64>.size)
    guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &rate) == noErr else { return 0 }
    return rate
}

func inputDevices() -> [InputDevice] {
    var addr = address(kAudioHardwarePropertyDevices)
    let system = AudioObjectID(kAudioObjectSystemObject)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(system, &addr, 0, nil, &size) == noErr else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(system, &addr, 0, nil, &size, &ids) == noErr else { return [] }
    return ids.compactMap { id in
        let ch = inputChannels(id)
        guard ch > 0, let name = stringProperty(id, kAudioObjectPropertyName),
              let uid = stringProperty(id, kAudioDevicePropertyDeviceUID) else { return nil }
        return InputDevice(id: id, name: name, uid: uid, channels: ch, rate: nominalRate(id))
    }
}

/// Exact (case-insensitive) name first, else the first substring match.
func findDevice(_ query: String) -> InputDevice? {
    let q = query.lowercased()
    let all = inputDevices()
    return all.first { $0.name.lowercased() == q } ?? all.first { $0.name.lowercased().contains(q) }
}

// ------------------------------------------------------------ audio conversion
/// Interleaved float frames -> mono (channel average).
func mixdown(_ src: UnsafePointer<Float>, frames: Int, channels: Int) -> [Float] {
    if channels == 1 { return Array(UnsafeBufferPointer(start: src, count: frames)) }
    var out = [Float](repeating: 0, count: frames)
    let scale = 1 / Float(channels)
    for i in 0..<frames {
        var s: Float = 0
        for c in 0..<channels { s += src[i * channels + c] }
        out[i] = s * scale
    }
    return out
}

/// Streaming mono Float32 sample-rate conversion (keeps filter state between calls).
final class Resampler {
    let inFmt: AVAudioFormat
    let outFmt: AVAudioFormat
    let converter: AVAudioConverter?

    init?(from: Double, to: Double) {
        guard let i = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: from,
                                    channels: 1, interleaved: false),
              let o = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: to,
                                    channels: 1, interleaved: false) else { return nil }
        inFmt = i
        outFmt = o
        if from == to {
            converter = nil
        } else {
            guard let c = AVAudioConverter(from: i, to: o) else { return nil }
            converter = c
        }
    }

    func process(_ x: [Float]) -> [Float] {
        guard let conv = converter, !x.isEmpty else { return x }
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: inFmt, frameCapacity: AVAudioFrameCount(x.count))
        else { return [] }
        inBuf.frameLength = AVAudioFrameCount(x.count)
        x.withUnsafeBufferPointer { inBuf.floatChannelData![0].update(from: $0.baseAddress!, count: x.count) }
        let cap = AVAudioFrameCount(Double(x.count) * outFmt.sampleRate / inFmt.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return [] }
        var fed = false
        var err: NSError?
        let status = conv.convert(to: out, error: &err) { _, st in
            if fed { st.pointee = .noDataNow; return nil }
            fed = true
            st.pointee = .haveData
            return inBuf
        }
        if status == .error {
            log("convert failed: \(err?.localizedDescription ?? "?")")
            return []
        }
        return Array(UnsafeBufferPointer(start: out.floatChannelData![0], count: Int(out.frameLength)))
    }
}

// ------------------------------------------------------------ socket helpers
func sendAll(_ fd: Int32, _ data: UnsafeRawBufferPointer) -> Bool {
    var off = 0
    while off < data.count {
        let n = send(fd, data.baseAddress! + off, data.count - off, 0)
        if n < 0 {
            if errno == EINTR { continue }
            return false
        }
        off += n
    }
    return true
}

@discardableResult
func sendJSON(_ fd: Int32, _ obj: [String: Any]) -> Bool {
    guard var data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    else { return false }
    data.append(0x0A)
    return data.withUnsafeBytes { sendAll(fd, $0) }
}

/// One line (up to 64 KB) from the client, or nil.
func readLine(_ fd: Int32) -> String? {
    var line = [UInt8]()
    var byte: UInt8 = 0
    while line.count < 65536 {
        let n = recv(fd, &byte, 1, 0)
        if n < 0 && errno == EINTR { continue }
        if n <= 0 { break }
        if byte == 0x0A { return String(decoding: line, as: UTF8.self) }
        line.append(byte)
    }
    return line.isEmpty ? nil : String(decoding: line, as: UTF8.self)
}

func setTimeout(_ fd: Int32, _ opt: Int32, seconds: Int) {
    var tv = timeval(tv_sec: seconds, tv_usec: 0)
    setsockopt(fd, SOL_SOCKET, opt, &tv, socklen_t(MemoryLayout<timeval>.size))
}

// ------------------------------------------------------------ capture
/// AudioQueue input on one specific device (not the system default), at the
/// device's own rate, mixed to mono and resampled, written to the client.
final class Capture {
    let fd: Int32
    let device: InputDevice
    let channels: Int
    let resampler: Resampler
    let dq = DispatchQueue(label: "com.donna.ears.capture")
    var aq: AudioQueueRef?
    var ready = false      // samples flow only after the ok line (set on dq)
    var stopping = false   // touched on dq and under stop()
    var sent = 0

    init?(fd: Int32, device: InputDevice, rate: Double) {
        self.fd = fd
        self.device = device
        channels = min(device.channels, 2)
        guard device.rate > 0, let r = Resampler(from: device.rate, to: rate) else { return nil }
        resampler = r
    }

    /// nil on success, else an error message.
    func start() -> String? {
        let bytesPerFrame = UInt32(4 * channels)
        var fmt = AudioStreamBasicDescription(
            mSampleRate: device.rate, mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
            mBytesPerPacket: bytesPerFrame, mFramesPerPacket: 1, mBytesPerFrame: bytesPerFrame,
            mChannelsPerFrame: UInt32(channels), mBitsPerChannel: 32, mReserved: 0)
        var q: AudioQueueRef?
        var err = AudioQueueNewInputWithDispatchQueue(&q, &fmt, 0, dq) { [weak self] aq, buf, _, _, _ in
            self?.handle(aq, buf)
        }
        guard err == noErr, let queue = q else { return "AudioQueueNewInput failed (\(err))" }
        aq = queue
        var uid = device.uid as CFString
        err = withUnsafeMutablePointer(to: &uid) {   // the property is a CFStringRef
            AudioQueueSetProperty(queue, kAudioQueueProperty_CurrentDevice, $0,
                                  UInt32(MemoryLayout<CFString>.size))
        }
        if err != noErr { dispose(); return "could not select device \(device.name) (\(err))" }
        let frames = UInt32(device.rate * 0.032)            // ~32 ms per buffer
        for _ in 0..<4 {
            var buf: AudioQueueBufferRef?
            err = AudioQueueAllocateBuffer(queue, frames * bytesPerFrame, &buf)
            guard err == noErr, let b = buf else { dispose(); return "buffer alloc failed (\(err))" }
            AudioQueueEnqueueBuffer(queue, b, 0, nil)
        }
        err = AudioQueueStart(queue, nil)
        if err != noErr { dispose(); return "AudioQueueStart failed (\(err))" }
        return nil
    }

    private func handle(_ queue: AudioQueueRef, _ buf: AudioQueueBufferRef) {
        if stopping { return }
        let frames = Int(buf.pointee.mAudioDataByteSize) / (4 * channels)
        if ready && frames > 0 {
            let src = UnsafePointer(buf.pointee.mAudioData.assumingMemoryBound(to: Float.self))
            let out = resampler.process(mixdown(src, frames: frames, channels: channels))
            let ok = out.withUnsafeBytes { sendAll(fd, $0) }
            if !ok {
                // Client gone (or stuck for the send timeout): wake the client
                // thread's recv so it stops us.
                stopping = true
                shutdown(fd, SHUT_RDWR)
                return
            }
            sent += out.count
        }
        AudioQueueEnqueueBuffer(queue, buf, 0, nil)
    }

    private func dispose() {
        if let q = aq { AudioQueueDispose(q, true) }
        aq = nil
    }

    func stop() {
        dq.sync { stopping = true }
        if let q = aq { AudioQueueStop(q, true) }
        dispose()
        dq.sync {}   // let any in-flight callback finish before the fd closes
    }
}

// ------------------------------------------------------------ client handling
func handleClient(_ fd: Int32) {
    defer { close(fd) }
    var one: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    setTimeout(fd, SO_RCVTIMEO, seconds: 10)
    guard let line = readLine(fd),
          let obj = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
          let cmd = obj["cmd"] as? String
    else {
        sendJSON(fd, ["ok": false, "error": "expected one JSON line with a cmd"])
        return
    }
    switch cmd {
    case "status":
        sendJSON(fd, ["ok": true, "mic": micStatus(), "devices": inputDevices().map { $0.name },
                      "pid": Int(getpid())])
    case "request":
        log("requesting microphone access")
        let done = DispatchSemaphore(value: 0)
        AVCaptureDevice.requestAccess(for: .audio) { _ in done.signal() }
        done.wait()
        log("microphone: \(micStatus())")
        sendJSON(fd, ["ok": true, "mic": micStatus()])
    case "capture":
        capture(fd, obj)
    default:
        sendJSON(fd, ["ok": false, "error": "unknown cmd \(cmd)"])
    }
}

func capture(_ fd: Int32, _ obj: [String: Any]) {
    let name = obj["device"] as? String ?? "BlackHole 2ch"
    let rate = (obj["rate"] as? NSNumber)?.doubleValue ?? 16000
    guard rate >= 8000 && rate <= 192000 else {
        sendJSON(fd, ["ok": false, "error": "bad rate \(rate)"]); return
    }
    // Never start input without permission: that would pop the system
    // prompt mid-call (undetermined) or silently stream zeros (denied).
    let mic = micStatus()
    guard mic == "authorized" else {
        sendJSON(fd, ["ok": false, "error": "microphone permission is \(mic)", "mic": mic]); return
    }
    guard let dev = findDevice(name) else {
        sendJSON(fd, ["ok": false, "error": "no input device matching \(name)"]); return
    }
    guard let cap = Capture(fd: fd, device: dev, rate: rate) else {
        sendJSON(fd, ["ok": false, "error": "cannot convert \(dev.rate) Hz to \(rate) Hz"]); return
    }
    if let err = cap.start() {
        log("capture \(dev.name): \(err)")
        sendJSON(fd, ["ok": false, "error": err]); return
    }
    // The reply goes out before the first samples (the callback drops audio until ready).
    guard sendJSON(fd, ["ok": true, "rate": Int(rate), "device": dev.name]) else { cap.stop(); return }
    cap.dq.sync { cap.ready = true }
    log("capture start: \(dev.name) (\(Int(dev.rate)) Hz x\(dev.channels)) -> \(Int(rate)) Hz mono")
    setTimeout(fd, SO_RCVTIMEO, seconds: 0)   // block until the client hangs up
    setTimeout(fd, SO_SNDTIMEO, seconds: 2)   // a stuck client counts as gone
    var junk = [UInt8](repeating: 0, count: 256)
    while true {
        let n = recv(fd, &junk, junk.count, 0)
        if n < 0 && errno == EINTR { continue }
        if n <= 0 { break }
    }
    cap.stop()
    log("capture stop: \(dev.name), \(cap.sent) samples sent")
}

// ------------------------------------------------------------ server
func serve(_ path: String) -> Never {
    let srv = socket(AF_UNIX, SOCK_STREAM, 0)
    guard srv >= 0 else { log("socket: \(String(cString: strerror(errno)))"); exit(1) }
    unlink(path)
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else {
        log("socket path too long: \(path)"); exit(1)
    }
    withUnsafeMutableBytes(of: &addr.sun_path) { raw in
        for (i, b) in bytes.enumerated() { raw[i] = b }
        raw[bytes.count] = 0
    }
    let len = socklen_t(MemoryLayout<sockaddr_un>.size)
    let bound = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(srv, $0, len) }
    }
    guard bound == 0, listen(srv, 8) == 0 else {
        log("bind/listen \(path): \(String(cString: strerror(errno)))"); exit(1)
    }
    chmod(path, 0o600)
    log("listening on \(path) (pid \(getpid()), mic \(micStatus()))")

    signal(SIGTERM, SIG_IGN)
    let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    term.setEventHandler { unlink(path); exit(0) }
    term.resume()

    Thread {
        while true {
            let c = accept(srv, nil, nil)
            if c < 0 {
                if errno != EINTR { log("accept: \(String(cString: strerror(errno)))"); usleep(100_000) }
                continue
            }
            Thread { handleClient(c) }.start()
        }
    }.start()
    dispatchMain()
}

// ------------------------------------------------------------ selftest
/// 1 s of a 440 Hz stereo tone at 48 kHz in 32 ms buffers through the same
/// mixdown + resampler as live capture; prints the output count and pitch.
func selftest() -> Int32 {
    let inRate = 48000.0, outRate = 16000.0, frames = 1536
    guard let rs = Resampler(from: inRate, to: outRate) else { print("no resampler"); return 1 }
    var out = [Float]()
    var t = 0
    while t < Int(inRate) {
        var inter = [Float](repeating: 0, count: frames * 2)
        for i in 0..<frames {
            let v = Float(0.5 * sin(2 * Double.pi * 440 * Double(t + i) / inRate))
            inter[2 * i] = v
            inter[2 * i + 1] = v
        }
        let mono = inter.withUnsafeBufferPointer { mixdown($0.baseAddress!, frames: frames, channels: 2) }
        out += rs.process(mono)
        t += frames
    }
    let tail = out.suffix(8000)
    var crossings = 0
    var prev = tail.first ?? 0
    for v in tail.dropFirst() { if (prev < 0) != (v < 0) { crossings += 1 }; prev = v }
    let hz = Double(crossings) / 2 / (Double(tail.count) / outRate)
    let rms = sqrt(tail.reduce(0) { $0 + Double($1 * $1) } / Double(max(tail.count, 1)))
    print("samples \(out.count) pitch \(Int(hz.rounded())) Hz rms \(String(format: "%.3f", rms))")
    return abs(hz - 440) < 10 && out.count > 15000 && abs(rms - 0.354) < 0.03 ? 0 : 1
}

// ------------------------------------------------------------ main
signal(SIGPIPE, SIG_IGN)
setvbuf(stderr, nil, _IONBF, 0)
let args = CommandLine.arguments
if args.contains("--selftest") { exit(selftest()) }
if let i = args.firstIndex(of: "--socket"), i + 1 < args.count {
    serve(args[i + 1])
}
log("usage: donna-ears --socket PATH | --selftest")
exit(2)
