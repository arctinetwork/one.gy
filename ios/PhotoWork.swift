import Foundation
import Photos

#if os(macOS)
struct ArchiveStorageFull: LocalizedError {
    var errorDescription: String? { "Less than 5 GiB available. Free space on the Mac before resuming." }
}
#endif

struct BackupOptions {
    static let prefs = UserDefaults.standard
    static let switches = [("automatic","Automatic backup"), ("cellular","Allow cellular uploads"),
        ("charging","Only prepare while charging"), ("photos","Photos"), ("videos","Videos"),
        ("live","Live Photo motion"), ("screenshots","Screenshots")]
    static func register() {
        prefs.register(defaults: ["v2.automatic":true, "v2.photos":true, "v2.videos":true, "v2.live":true, "v2.screenshots":true])
    }
    static func enabled(_ key: String) -> Bool { prefs.bool(forKey:"v2." + key) }
    let photos = enabled("photos"), videos = enabled("videos"), live = enabled("live"), screenshots = enabled("screenshots")

    func includes(_ resource: PHAssetResource, of asset: PHAsset) -> Bool {
        if !screenshots && asset.mediaSubtypes.contains(.photoScreenshot) { return false }
        switch resource.type {
        case .photo, .alternatePhoto: return photos
        case .pairedVideo: return photos && live
        case .video: return videos
        default: return false
        }
    }
}

final class PhotoWork {
    private let options = BackupOptions()
    private let lock = NSLock()
    private var stopped = false
    private var request: PHAssetResourceDataRequestID?
    private let manager = PHAssetResourceManager.default()

    func cancel() {
        lock.lock(); stopped = true; let id = request; lock.unlock()
        if let id = id { manager.cancelDataRequest(id) }
    }
    private func check() throws {
        lock.lock(); defer { lock.unlock() }
        if stopped { throw CancellationError() }
    }

    // Preserve v1's exact resource index and timestamp when matching local receipts.
    private func resources(_ asset: PHAsset) -> [PHAssetResource] {
        PHAssetResource.assetResources(for: asset).filter {
            [.photo,.video,.pairedVideo,.alternatePhoto].contains($0.type) && !($0.originalFilename as NSString).lastPathComponent.isEmpty
        }
    }
    private func suffix(_ asset: PHAsset, _ resource: PHAssetResource, _ index: Int) -> String {
        let date = (asset.modificationDate ?? asset.creationDate)?.timeIntervalSinceReferenceDate ?? 0
        return String(format: ":%@:%.17g:%ld:%lu:%@", asset.localIdentifier, date, resource.type.rawValue, index,
                      (resource.originalFilename as NSString).lastPathComponent)
    }

    func scan(queue: BackupQueue, account: String, cutoff: Date?) throws {
        let prefs = UserDefaults.standard
        let entries = prefs.array(forKey:"Sources." + account) as? [[String:Any]] ?? []
        let albums = entries.compactMap { $0["album"] == nil ? nil : $0["id"] as? String }
        let fetch = PHFetchOptions()
        if let cutoff = cutoff { fetch.predicate = NSPredicate(format:"creationDate >= %@",cutoff as NSDate) }
        fetch.sortDescriptors = [NSSortDescriptor(key:"creationDate",ascending:false)]
        let assets = PHAsset.fetchAssets(with: fetch)
        try queue.scan { generation in
            for i in 0..<assets.count {
                try check()
                try autoreleasepool {
                    let asset = assets.object(at:i)
                    for (index, resource) in resources(asset).enumerated() where options.includes(resource, of:asset) {
                        let value = suffix(asset,resource,index)
                        let old = queue.acceptsLegacyReceipts && albums.contains { prefs.bool(forKey:backupHash(account + $0 + value)) }
                        let item = Candidate(version:backupHash(value),asset:asset.localIdentifier,index:index)
                        try queue.add(item,generation:generation,legacy:old)
                    }
                }
            }
            try check()
        }
    }

    func prepare(item: Candidate, plan: UploadPlan, identity: BackupIdentity, network: Bool) throws {
        try check()
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers:[item.asset],options:nil).firstObject else {
            throw BackupError.message("Photo unavailable. Check Photos permissions.")
        }
        let available = resources(asset)
        guard available.indices.contains(item.index), options.includes(available[item.index],of:asset),
              backupHash(suffix(asset,available[item.index],item.index)) == item.version else {
            throw BackupError.message("Library changed. Rescan required.")
        }
        let resource = available[item.index]
        let fm = FileManager.default
        if fm.fileExists(atPath:plan.directory.path) {
            guard !plan.ready else { throw BackupError.message("Finish the previous upload first.") }
            try fm.removeItem(at:plan.directory)
        }
        try fm.createDirectory(at:plan.directory, withIntermediateDirectories:true)
        defer { if !plan.ready { try? fm.removeItem(at:plan.directory) } }
        let writer = try BackupSeal(directory:plan.directory,name:(resource.originalFilename as NSString).lastPathComponent,master:identity.master)
        let settings = PHAssetResourceRequestOptions()
        settings.isNetworkAccessAllowed = network
        // PhotoKit calls the handlers serially. Apply backpressure rather than buffering the movie.
        let finished = DispatchSemaphore(value:0)
        var problem: Error?
        #if os(macOS)
        var spaceCheck = 0
        #endif
        let id = manager.requestData(for:resource,options:settings, dataReceivedHandler:{ bytes in
            guard problem == nil else { return }
            do {
                try self.check()
                #if os(macOS)
                if spaceCheck <= 0 {
                    let free = try plan.directory.resourceValues(forKeys:[.volumeAvailableCapacityKey]).volumeAvailableCapacity ?? 0
                    guard free > 5 * 1024 * 1024 * 1024 + bytes.count else {
                        throw ArchiveStorageFull()
                    }
                    spaceCheck = 32 * 1024 * 1024
                }
                spaceCheck -= bytes.count
                #endif
                try writer.append(bytes)
            } catch {
                problem = error
                #if os(macOS)
                if error is ArchiveStorageFull { self.cancel() }
                #endif
            }
        },completionHandler:{ error in
            if problem == nil { problem = error }
            finished.signal()
        })
        lock.lock(); request = id; let cancelled = stopped; lock.unlock()
        if cancelled { manager.cancelDataRequest(id) }
        finished.wait()
        lock.lock(); request = nil; lock.unlock()
        if let problem = problem { throw problem }
        try check()
        let fields = try writer.finish(check: check)
        try check()
        try plan.publish(fields,version:item.version,folder:identity.folderID)
    }
}
