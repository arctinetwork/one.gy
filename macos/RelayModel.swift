import Foundation
import Photos
import SwiftUI

extension RelayAPI: ArchiveAPI {}

@MainActor final class RelayModel: ObservableObject {
    @Published private(set) var enabled = false
    @Published private(set) var busy = false
    @Published private(set) var account = ""
    @Published private(set) var range = ""
    @Published private(set) var message = "Connect your One Storage account to begin."
    @Published private(set) var counts = ""
    @Published private(set) var lastCheck: Date?
    @Published var address = UserDefaults.standard.string(forKey:"serverAddress") ?? ""
    private var identity: BackupIdentity?
    private var current: RelayRun?
    private var timer: Timer?
    private let prefs = UserDefaults.standard
    private let pin: String
    var iconChanged: ((Bool) -> Void)?

    init(pin: String) {
        self.pin = pin
        BackupOptions.register()
    }
    func start() {
        guard prefs.bool(forKey:"enrolled") else { return }
        do {
            guard let saved = try BackupIdentity.load() else { throw BackupError.message("Device keys missing. Reconnect this Mac.") }
            use(saved)
            if prefs.bool(forKey:"syncEnabled") { setEnabled(true) }
        } catch { message = error.localizedDescription }
    }
    private func use(_ device: BackupIdentity) {
        identity = device
        account = device.username
        range = device.cutoff.map { "Captured since " + $0.formatted(date:.abbreviated,time:.shortened) } ?? "Full visible library"
        message = "Sync is off. No photos will be transferred."
    }
    func client() throws -> RelayAPI {
        let api = try RelayAPI(address:address.trimmingCharacters(in:.whitespacesAndNewlines),pin:pin)
        api.identity = identity
        return api
    }
    func authorize(_ info: Enrollment, password: String, code: String, newOnly: Bool) async throws {
        guard identity == nil, !busy else { throw BackupError.message("This Mac is already connected.") }
        let api = try client()
        busy = true
        defer { busy = false; api.cancel() }
        let device = try await api.authorize(info,password:password,code:code,cutoff:newOnly ? Date() : nil)
        do { try device.store() } catch {
            api.identity = device
            try? await api.revoke()
            throw error
        }
        prefs.set(address,forKey:"serverAddress")
        prefs.set(false,forKey:"syncEnabled")
        prefs.set(true,forKey:"enrolled")
        use(device)
    }
    func disconnect() {
        guard !enabled && !busy, identity != nil else { return }
        busy = true
        Task {
            defer { busy = false }
            do {
                let api = try client()
                defer { api.cancel() }
                try await api.revoke()
                try BackupIdentity.clear()
                prefs.set(false,forKey:"enrolled")
                account = ""; identity = nil; counts = ""; lastCheck = nil
                message = "Disconnected. Your originals and archive are unchanged."
            } catch { message = "Could not disconnect. Check the private connection. " + error.localizedDescription }
        }
    }

    func setEnabled(_ on: Bool) {
        guard !on || (identity != nil && !busy) else { return }
        enabled = on
        prefs.set(on,forKey:"syncEnabled")
        iconChanged?(on)
        timer?.invalidate(); timer = nil
        if !on {
            current?.stop()
            message = busy ? "Stopping…" : "Paused. No new uploads."
            return
        }
        timer = Timer.scheduledTimer(withTimeInterval:300,repeats:true) { [weak self] _ in
            Task { @MainActor in self?.sync() }
        }
        sync()
    }

    func sync() {
        guard enabled && !busy, let identity = identity else { return }
        busy = true
        Task {
            defer {
                current?.stop(); current = nil; busy = false
                if !enabled && message == "Stopping…" { message = "Paused. No new uploads." }
            }
            guard enabled else { return }
            let access = await PHPhotoLibrary.requestAuthorization(for:.readWrite)
            guard enabled else { return }
            guard access == .authorized else {
                setEnabled(false)
                message = "Allow Photos in System Settings → Privacy & Security, then enable sync."
                return
            }
            do {
                let root = try FileManager.default.url(for:.applicationSupportDirectory,in:.userDomainMask,appropriateFor:nil,create:true)
                    .appendingPathComponent("One Storage Photos",isDirectory:true)
                    .appendingPathComponent(backupHash(identity.account + ":" + String(identity.folderID)),isDirectory:true)
                let runner = RelayRun(source:PhotoWork(),api:try client(),identity:identity,root:root)
                current = runner
                let report: (String) -> Void = { [weak self,weak runner] status in
                    DispatchQueue.main.async {
                        guard let self = self, let runner = runner, self.enabled, self.current === runner else { return }
                        let rows = status.split(separator:"\n",maxSplits:1)
                        if let first = rows.first { self.message = String(first) }
                        if rows.count > 1 { self.counts = String(rows[1]) }
                    }
                }
                counts = try await Task.detached(priority:.utility) { try await runner.run(report:report) }.value
                lastCheck = Date()
                message = "Checked Photos. Next scan in five minutes."
            } catch {
                if enabled { message = error.localizedDescription + " Retrying in five minutes." }
            }
        }
    }
}
