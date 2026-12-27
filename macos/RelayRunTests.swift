import Foundation

private final class Library: ArchiveSource {
    var scans = 0, preparations = 0
    var stopAfterPrepare: (() -> Void)?
    var cancelled = false
    let item = Candidate(version:backupHash("fixture"),asset:"fixture",index:0)
    func scan(queue: BackupQueue, account: String, cutoff: Date?) throws {
        scans += 1
        try queue.scan { generation in try queue.add(item,generation:generation,legacy:false) }
    }
    func prepare(item: Candidate, plan: UploadPlan, identity: BackupIdentity, network: Bool) throws {
        preparations += 1
        try FileManager.default.createDirectory(at:plan.directory,withIntermediateDirectories:true)
        let writer = try BackupSeal(directory:plan.directory,name:"sample.heic",master:identity.master)
        try writer.append(Data("sample".utf8))
        try plan.publish(writer.finish(),version:item.version,folder:identity.folderID)
        stopAfterPrepare?()
    }
    func cancel() { cancelled = true }
}

private final class Receiver: ArchiveAPI {
    var calls = 0
    var verified = 1
    var digest = ""
    var cancelled = false
    func upload(_ plan: UploadPlan) async throws -> (id: String, session: String?) {
        precondition(plan.ready)
        calls += 1
        digest = try plan.read()["cipher_sha256"] as! String
        return ("test", "fixture-session")
    }
    func replicas(_ session: String) async throws -> [String:Any] {
        ["id":"test","payload_checksum":digest,"targets":2,"replicas":2,"verified_replicas":verified]
    }
    func cancel() { cancelled = true }
}

@main struct RelayRunTests {
    static func main() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at:root) }
        let identity = BackupIdentity(account:"test",username:"test",folderID:7,token:"test",master:Data(0..<32),cutoff:nil,stagingID:UUID())
        let initial = Library(), offline = Receiver()
        let first = RelayRun(source:initial,api:offline,identity:identity,root:root)
        initial.stopAfterPrepare = { [weak first] in first?.stop() }
        do { _ = try await first.run { _ in }; fatalError("Expected pause") } catch is CancellationError {}
        precondition(initial.cancelled && offline.cancelled && offline.calls == 0 && initial.preparations == 1)
        let plan = UploadPlan(directory:root.appendingPathComponent(identity.stagingID.uuidString))
        precondition(plan.ready)
        let source = Library(), server = Receiver()
        let resumed = RelayRun(source:source,api:server,identity:identity,root:root)
        let result = try await resumed.run { _ in }
        precondition(!plan.ready && server.calls == 1 && source.preparations == 0)
        precondition(result.contains("1 saved") && result.contains("verified: 0 of 1"))
        let audit = try BackupQueue(root:root).outstanding()[0]
        let mismatched: [String:Any] = ["id":"test","payload_checksum":"wrong","targets":2,"replicas":2,"verified_replicas":2]
        precondition(!audit.matches(mismatched))
        server.verified = 2
        let next = try await resumed.run { _ in }
        precondition(server.calls == 1 && source.preparations == 0 && next.contains("verified: 1 of 1"))
        print("PASS pause before upload, resume staged ciphertext, no duplicate, reject incomplete replicas and bad checksums, verify all targets")
    }
}
