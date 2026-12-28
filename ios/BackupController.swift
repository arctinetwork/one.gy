import UIKit
import Photos
import BackgroundTasks
import Network

@objc(BackupController) final class BackupController: NSObject {
    @objc static let shared = BackupController()
    static let processing = "gy.one.storage.photos.v2"
    private let transfer = Transfer()
    private let network = NWPathMonitor()
    private let worker = DispatchQueue(label:"gy.one.storage.photos",qos:.utility)
    private var background: BGProcessingTask?
    private var work: PhotoWork?
    private var inFlight = false
    private var checkingTasks = false
    private var pathReady = false
    private var manual = false
    private var rescan = true
    private var lastScan = Date.distantPast
    private var retryAfter = Date.distantPast
    private var registered = false
    private(set) var identity: BackupIdentity?
    private(set) var counts = ""
    private(set) var status = "Not connected" { didSet { changed?() } }
    private(set) var scheduleWarning = ""
    private(set) var lastIssue = ""
    var rangeDescription: String {
        guard let cutoff = identity?.cutoff else { return "Full visible library" }
        return "Captured since " + DateFormatter.localizedString(from:cutoff,dateStyle:.medium,timeStyle:.short)
    }
    var changed: (() -> Void)?
    @objc var connected: Bool { identity != nil }
    @objc var summary: String { connected ? "\(identity!.username) · \(status)\n\(counts)" : status }
    private var automatic: Bool { BackupOptions.enabled("automatic") }

    @objc func launch() {
        BackupOptions.register()
        UIDevice.current.isBatteryMonitoringEnabled = true
        registered = BGTaskScheduler.shared.register(forTaskWithIdentifier:Self.processing,using:.main) { task in
            guard let processing = task as? BGProcessingTask else { task.setTaskCompleted(success:false); return }
            self.background = processing
            processing.expirationHandler = { DispatchQueue.main.async {
                guard self.background === processing else { return }
                self.work?.cancel()
                self.finish(false)
            } }
            self.rescan = true
            self.schedule()
            self.run()
        }
        transfer.onResult = { [weak self] uid,result in self?.received(uid,result) }
        do {
            identity = try BackupIdentity.load()
            if connected { status = automatic ? "Ready" : "Automatic backup off" }
        } catch { status = error.localizedDescription }
        transfer.connect()
        network.pathUpdateHandler = { [weak self] _ in
            guard let self = self else { return }
            self.pathReady = true
            self.run()
        }
        network.start(queue:.main)
        NotificationCenter.default.addObserver(self, selector:#selector(tick), name:UIApplication.didBecomeActiveNotification, object:nil)
        Timer.scheduledTimer(timeInterval:60,target:self,selector:#selector(tick),userInfo:nil,repeats:true)
        BGTaskScheduler.shared.getPendingTaskRequests { requests in
            if !requests.contains(where: { $0.identifier == Self.processing }) {
                DispatchQueue.main.async { self.schedule() }
            }
        }
    }

    @objc func events(_ name: String, completion: @escaping () -> Void) {
        guard name == Transfer.identifier else { completion(); return }
        transfer.finishEvents = completion
        transfer.connect()
    }

    private func schedule() {
        let scheduler = BGTaskScheduler.shared
        scheduler.cancel(taskRequestWithIdentifier:Self.processing)
        scheduleWarning = ""
        guard connected && automatic else { return }
        let request = BGProcessingTaskRequest(identifier:Self.processing)
        request.requiresNetworkConnectivity = true
        request.requiresExternalPower = BackupOptions.enabled("charging")
        request.earliestBeginDate = Date(timeIntervalSinceNow:15*60)
        do {
            guard registered else { throw BackupError.message("Unavailable") }
            try scheduler.submit(request)
        } catch { scheduleWarning = "Background scheduling unavailable. Check Background App Refresh and signing." }
    }
    private func finish(_ ok: Bool) {
        let task = background
        background = nil
        task?.setTaskCompleted(success:ok)
    }
    @objc private func tick() {
        if !connected {
            if let saved = try? BackupIdentity.load() { identity = saved; schedule() } else { return }
        }
        if automatic && Date().timeIntervalSince(lastScan) >= 300 { rescan = true }
        if automatic || manual { run() }
    }
    func optionsChanged() {
        manual = false
        work?.cancel()
        rescan = true
        schedule()
        if !automatic { status = "Automatic backup off"; finish(true) }
        if inFlight { transfer.cancel() }
        else if automatic { run() }
    }
    func backUpNow() {
        manual = true
        retryAfter = .distantPast
        rescan = true
        run()
    }

    private func location(_ identity: BackupIdentity) throws -> (URL, UploadPlan) {
        let fm = FileManager.default
        var root = try fm.url(for:.applicationSupportDirectory,in:.userDomainMask,appropriateFor:nil,create:true)
            .appendingPathComponent("PhotoBackup-" + backupHash(identity.account),isDirectory:true)
        try fm.createDirectory(at:root,withIntermediateDirectories:true,attributes:[.protectionKey:FileProtectionType.completeUntilFirstUserAuthentication])
        var values = URLResourceValues(); values.isExcludedFromBackup = true
        try root.setResourceValues(values)
        return (root,UploadPlan(directory:root.appendingPathComponent(identity.stagingID.uuidString,isDirectory:true)))
    }
    private func failed(_ error: Error) {
        inFlight = false
        retryAfter = Date(timeIntervalSinceNow:300)
        status = error.localizedDescription
        finish(false)
    }
    private func run() {
        guard let identity = identity, automatic || manual else { finish(true); return }
        guard pathReady && work == nil && !inFlight else { return }
        guard Date() >= retryAfter else { finish(false); return }
        guard UIApplication.shared.applicationState == .active || background != nil else { return }
        guard PHPhotoLibrary.authorizationStatus(for:.readWrite) == .authorized else {
            status = "Full Photos access required"; finish(false); return
        }
        if !manual && BackupOptions.enabled("charging") && ![.charging,.full].contains(UIDevice.current.batteryState) {
            status = "Waiting for power"; finish(true); return
        }
        let cellular = BackupOptions.enabled("cellular")
        let path = network.currentPath
        let networkOK = path.status == .satisfied && (cellular || (!path.isExpensive && !path.usesInterfaceType(.cellular)))
        do {
            let (root,plan) = try location(identity)
            if plan.ready {
                guard let uid = try plan.read()["upload_id"] as? String else { throw BackupError.message("Invalid upload ID.") }
                inFlight = true
                checkingTasks = true
                transfer.pending(uid) { pending in
                    guard self.identity?.token == identity.token && self.checkingTasks else { return }
                    self.checkingTasks = false
                    if pending { self.status = "Transferring encrypted file"; return }
                    if self.automatic || self.manual { self.send(.create,plan:plan,identity:identity) }
                    else { self.inFlight = false }
                }
                return
            }
            let job = PhotoWork()
            work = job
            let scan = rescan, retry = manual && rescan
            rescan = false
            status = scan ? "Checking photo library…" : "Preparing encrypted file…"
            worker.async {
                var counts = ""
                var deferred: Error?
                let result = Result<Bool,Error> {
                    let queue = try BackupQueue(root:root,folderID:identity.folderID)
                    if scan { try job.scan(queue:queue,account:identity.account,cutoff:identity.cutoff) }
                    if retry { try queue.retry() }
                    counts = try queue.counts()
                    guard networkOK else { return false }
                    guard let next = try queue.next() else { return false }
                    do { try job.prepare(item:next,plan:plan,identity:identity,network:networkOK) }
                    catch is CancellationError { throw CancellationError() }
                    catch { try queue.postpone(next.version); deferred = error }
                    return true
                }
                let summary = counts, issue = deferred
                DispatchQueue.main.async {
                    self.work = nil
                    guard self.identity?.token == identity.token else { return }
                    self.counts = summary
                    switch result {
                    case .failure(let error):
                        self.rescan = true
                        if error is CancellationError { self.run() } else { self.failed(error) }
                    case .success(let more):
                        if scan { self.lastScan = Date() }
                        if more {
                            if let issue = issue { self.lastIssue = "Deferred: " + issue.localizedDescription }
                            if plan.ready && (self.automatic || self.manual) { self.send(.create,plan:plan,identity:identity) }
                            else { self.run() }
                        } else {
                            self.manual = false
                            self.status = networkOK ? "Scan finished" : (cellular ? "Waiting for network" : "Waiting for Wi-Fi")
                            self.finish(true)
                        }
                    }
                }
            }
        } catch { failed(error) }
    }

    private func send(_ step: UploadPlan.Step, plan: UploadPlan, identity: BackupIdentity) {
        do {
            inFlight = true
            try transfer.send(step,plan:plan,identity:identity,cellular:BackupOptions.enabled("cellular"))
            switch step {
            case .part(_,let index): status = "Uploading encrypted part \(index+1)"
            case .complete: status = "Verifying upload…"
            default: status = "Opening upload…"
            }
        } catch { failed(error) }
    }
    private func received(_ uid: String, _ result: Result<[String:Any],Error>) {
        guard let identity = identity else { return }
        do {
            let (root,plan) = try location(identity)
            guard plan.ready else { return }
            let fields = try plan.read()
            guard fields["upload_id"] as? String == uid else { return }
            checkingTasks = false
            inFlight = false
            guard automatic || manual else { return }
            if case .failure(UploadLimit.exceeded) = result {
                let version = try String(contentsOf:plan.directory.appendingPathComponent("version"),encoding:.utf8)
                try BackupQueue(root:root,folderID:identity.folderID).postpone(version)
                try FileManager.default.removeItem(at:plan.directory)
                lastIssue = "Deferred a file above the server upload limit."
                run()
                return
            }
            let step = try plan.next(result.get(),fields:fields)
            if case .confirmed(let id) = step {
                let version = try String(contentsOf:plan.directory.appendingPathComponent("version"),encoding:.utf8)
                let queue = try BackupQueue(root:root,folderID:identity.folderID)
                try queue.confirm(version,receipt:id)
                try FileManager.default.removeItem(at:plan.directory)
                counts = try queue.counts()
                status = "Upload verified"
                run()
            } else { send(step,plan:plan,identity:identity) }
        } catch { failed(error) }
    }

    func enroll(_ info: Enrollment, password: String, code: String, newOnly: Bool) {
        guard !connected && !enrolling else { return }
        enrolling = true
        status = "Authorizing iPhone…"
        Task { @MainActor in
            defer { enrolling = false }
            do {
                let candidate = try await info.authorize(password:password,code:code,cutoff:newOnly ? Date() : nil)
                do { try candidate.store() } catch { _ = await candidate.revoke(); throw error }
                BackupOptions.prefs.set(true,forKey:"v2.native." + candidate.account)
                BackupOptions.prefs.set(true,forKey:"v2.automatic")
                identity = candidate
                schedule()
                backUpNow()
            } catch { status = error.localizedDescription }
        }
    }
    private(set) var enrolling = false
    func disconnect() {
        guard let current = identity else { return }
        do { try BackupIdentity.clear() } catch { status = error.localizedDescription; return }
        identity = nil
        work?.cancel()
        transfer.cancel()
        if let (_,plan) = try? location(current) {
            worker.async { try? FileManager.default.removeItem(at:plan.directory) }
        }
        lastIssue = ""
        manual = false; inFlight = false; checkingTasks = false; rescan = true
        finish(false); schedule()
        counts = ""; status = "Disconnected"
        Task { @MainActor in
            if !(await current.revoke()) && !connected { status = "Disconnected locally. Revoke the device under Account → Devices." }
        }
    }
}
