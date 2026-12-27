import SwiftUI
import AVFoundation

final class Broadcaster: NSObject, ObservableObject {
    @Published var isLive = false
    @Published var status = "Off air"
    @Published var level: Float = 0
    @Published var password: String = UserDefaults.standard.string(forKey: "studioPassword") ?? ""

    private var engine: AVAudioEngine?
    private var task: URLSessionWebSocketTask?
    private var wantLive = false
    private var retries = 0
    private var pingTimer: Timer?
    private var converter: AVAudioConverter?
    private let targetFormat = AVAudioFormat(commonFormat: .pcmFormatInt16,
                                             sampleRate: 24000, channels: 1, interleaved: true)!

    func toggle() { wantLive ? stop() : start() }

    private func start() {
        guard !password.isEmpty else { status = "Enter the password first"; return }
        UserDefaults.standard.set(password, forKey: "studioPassword")
        AVAudioSession.sharedInstance().requestRecordPermission { [weak self] granted in
            DispatchQueue.main.async {
                guard let self else { return }
                if granted { self.beginAudio() } else { self.status = "Microphone permission refused" }
            }
        }
    }

    private func beginAudio() {
        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playAndRecord, mode: .voiceChat,
                                    options: [.defaultToSpeaker, .allowBluetooth])
            try session.setActive(true)
        } catch { status = "Audio error: \(error.localizedDescription)"; return }

        let engine = AVAudioEngine()
        let input = engine.inputNode
        let inFormat = input.outputFormat(forBus: 0)
        converter = AVAudioConverter(from: inFormat, to: targetFormat)
        input.installTap(onBus: 0, bufferSize: 4096, format: inFormat) { [weak self] buffer, _ in
            self?.process(buffer)
        }
        do { try engine.start() } catch {
            status = "Microphone error: \(error.localizedDescription)"; return
        }
        self.engine = engine
        wantLive = true
        retries = 0
        connect()
    }

    private func process(_ buffer: AVAudioPCMBuffer) {
        guard let converter else { return }
        let ratio = targetFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 16
        guard let out = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else { return }
        var error: NSError?
        var fed = false
        converter.convert(to: out, error: &error) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard error == nil, out.frameLength > 0,
              let channel = out.int16ChannelData?[0] else { return }
        var peak: Float = 0
        for i in 0..<Int(out.frameLength) {
            peak = max(peak, abs(Float(channel[i])) / 32768)
        }
        DispatchQueue.main.async { self.level = peak }
        guard let task, task.state == .running else { return }
        let data = Data(bytes: channel, count: Int(out.frameLength) * 2)
        task.send(.data(data)) { _ in }
    }

    private func connect() {
        guard wantLive else { return }
        status = retries == 0 ? "Connecting..." : "Reconnecting..."
        var components = URLComponents(string: "wss://radju-tau.onrender.com/live-ws")!
        components.queryItems = [URLQueryItem(name: "key", value: password)]
        let task = URLSession.shared.webSocketTask(with: components.url!)
        self.task = task
        task.resume()
        task.sendPing { [weak self] error in
            DispatchQueue.main.async {
                guard let self, self.wantLive else { return }
                if error == nil {
                    self.isLive = true
                    self.retries = 0
                    self.status = "LIVE - you are on air"
                    self.startPing()
                    self.receiveLoop()
                } else {
                    self.scheduleReconnect()
                }
            }
        }
    }

    private func receiveLoop() {
        task?.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, self.wantLive else { return }
                if case .failure = result { self.scheduleReconnect() }
                else { self.receiveLoop() }
            }
        }
    }

    private func startPing() {
        pingTimer?.invalidate()
        pingTimer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
            self?.task?.sendPing { error in
                if error != nil {
                    DispatchQueue.main.async { self?.scheduleReconnect() }
                }
            }
        }
    }

    private func scheduleReconnect() {
        guard wantLive else { return }
        isLive = false
        pingTimer?.invalidate()
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        retries += 1
        status = "Connection lost - reconnecting by itself..."
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            self?.connect()
        }
    }

    private func stop() {
        wantLive = false
        isLive = false
        pingTimer?.invalidate()
        task?.cancel(with: .normalClosure, reason: nil)
        task = nil
        engine?.inputNode.removeTap(onBus: 0)
        engine?.stop()
        engine = nil
        try? AVAudioSession.sharedInstance().setActive(false)
        level = 0
        status = "Off air"
    }
}

struct ContentView: View {
    @StateObject private var broadcaster = Broadcaster()

    var body: some View {
        VStack(spacing: 24) {
            Text("RADJU TAU")
                .font(.largeTitle.bold())
            Text("Studio")
                .font(.title2)
                .foregroundStyle(.secondary)

            SecureField("Studio password", text: $broadcaster.password)
                .textFieldStyle(.roundedBorder)
                .autocapitalization(.none)
                .disableAutocorrection(true)

            Button(broadcaster.isLive || broadcaster.status.contains("onnect") ? "STOP" : "GO LIVE") {
                broadcaster.toggle()
            }
            .font(.title2.bold())
            .frame(maxWidth: .infinity)
            .padding()
            .background(broadcaster.isLive ? Color.green : Color.red)
            .foregroundStyle(.white)
            .clipShape(RoundedRectangle(cornerRadius: 28))

            ProgressView(value: min(1, Double(broadcaster.level) * 1.4))
                .tint(.orange)

            Text(broadcaster.status)
                .multilineTextAlignment(.center)

            Text("You can lock your iPhone and put it in your pocket. Your voice keeps streaming.")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
        }
        .padding(28)
    }
}
