import Foundation
import SQLite3

extension BackupQueue {
    func prepareAudit() throws {
        try execute("CREATE TABLE IF NOT EXISTS audit(version TEXT PRIMARY KEY, file TEXT NOT NULL, digest TEXT NOT NULL, session TEXT, verified INTEGER DEFAULT 0, checked INTEGER DEFAULT 0)")
    }

    func record(version: String, file: String, digest: String, session: String?) throws {
        try execute("INSERT OR IGNORE INTO audit(version,file,digest,session) VALUES(?,?,?,?)",[version,file,digest,session ?? ""])
        try confirm(version,receipt:file)
    }

    struct Audit {
        let version, file, digest, session: String
        func matches(_ response: [String:Any]) -> Bool {
            guard response["id"] as? String == file, response["payload_checksum"] as? String == digest,
                  let targets = response["targets"] as? Int, targets >= 2,
                  let copies = response["replicas"] as? Int, copies == targets,
                  let verified = response["verified_replicas"] as? Int, verified == targets else { return false }
            return true
        }
    }

    func outstanding() throws -> [Audit] {
        var rows = [Audit]()
        try execute("SELECT version,file,digest,session FROM audit WHERE verified=0 AND session<>'' ORDER BY checked,rowid LIMIT 40") { row in
            func text(_ i: Int32) -> String { String(cString:sqlite3_column_text(row,i)) }
            rows.append(Audit(version:text(0),file:text(1),digest:text(2),session:text(3)))
        }
        return rows
    }

    func mark(_ row: Audit, response: [String:Any]) throws {
        try execute("UPDATE audit SET verified=?,checked=strftime('%s','now') WHERE version=?",[row.matches(response) ? "1" : "0",row.version])
    }

    func summary() throws -> String {
        var audit = ""
        try execute("SELECT count(*),coalesce(sum(verified),0) FROM audit") { row in
            audit = "Replication verified: \(sqlite3_column_int64(row,1)) of \(sqlite3_column_int64(row,0))"
        }
        return try counts() + "\n" + audit
    }
}

protocol ArchiveAPI: AnyObject {
    func upload(_ plan: UploadPlan) async throws -> (id: String, session: String?)
    func replicas(_ session: String) async throws -> [String:Any]
    func cancel()
}

protocol ArchiveSource: AnyObject {
    func scan(queue: BackupQueue, account: String, cutoff: Date?) throws
    func prepare(item: Candidate, plan: UploadPlan, identity: BackupIdentity, network: Bool) throws
    func cancel()
}
extension PhotoWork: ArchiveSource {}

// One owner for cancellation, the Photos request and the current network session.
final class RelayRun {
    let source: ArchiveSource
    let api: ArchiveAPI
    let identity: BackupIdentity
    let root: URL
    private let lock = NSLock()
    private var stopped = false

    init(source: ArchiveSource, api: ArchiveAPI, identity: BackupIdentity, root: URL) {
        self.source = source
        self.api = api
        self.identity = identity
        self.root = root
    }
    func stop() {
        lock.lock(); stopped = true; lock.unlock()
        source.cancel()
        api.cancel()
    }
    func check() throws {
        lock.lock(); defer { lock.unlock() }
        if stopped || Task.isCancelled { throw CancellationError() }
    }

    private func verify(_ db: BackupQueue) async throws {
        for receipt in try db.outstanding() {
            try check()
            let response: [String:Any]
            do { response = try await api.replicas(receipt.session) }
            catch { try check(); try db.mark(receipt,response:[:]); continue }
            try db.mark(receipt,response:response)
        }
    }

    func run(report: @escaping (String) -> Void) async throws -> String {
        try check()
        let fm = FileManager.default
        try fm.createDirectory(at:root,withIntermediateDirectories:true,attributes:[.posixPermissions:0o700])
        let db = try BackupQueue(root:root)
        try db.prepareAudit()
        let plan = UploadPlan(directory:root.appendingPathComponent(identity.stagingID.uuidString,isDirectory:true))
        var issue: String?
        func publish() async throws {
            try check()
            let fields = try plan.read()
            guard fields["folder_id"] as? Int == identity.folderID, let digest = fields["cipher_sha256"] as? String,
                  digest.count == 64 else { throw BackupError.message("Wrong folder or incomplete encrypted manifest.") }
            let version = try String(contentsOf:plan.directory.appendingPathComponent("version"),encoding:.utf8)
            report("Uploading encrypted original…\n" + (try db.summary()))
            do {
                let receipt = try await api.upload(plan)
                try db.record(version:version,file:receipt.id,digest:digest,session:receipt.session)
            } catch UploadLimit.exceeded {
                try db.postpone(version)
                issue = "An original exceeds the server file-size limit. It remains in Photos."
            }
            // Only the staged, encrypted copy. Never modify the Photos library.
            try fm.removeItem(at:plan.directory)
        }
        if plan.ready { try await publish() }
        try check()
        report("Checking the System Photo Library…")
        try source.scan(queue:db,account:identity.account,cutoff:identity.cutoff)
        try await verify(db)
        while let item = try db.next() {
            try check()
            report("Preparing original…\n" + (try db.summary()))
            do { try source.prepare(item:item,plan:plan,identity:identity,network:true) }
            catch {
                try check()
                if error is ArchiveStorageFull { throw error }
                try db.postpone(item.version)
                issue = "An original was unavailable. Retrying later."
                continue
            }
            try await publish()
        }
        try check()
        try await verify(db)
        return try db.summary() + (issue.map { "\n" + $0 } ?? "")
    }
}
