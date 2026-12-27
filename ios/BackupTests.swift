import Foundation

@main
struct BackupTests {
    static func expectFailure(_ operation: () throws -> Void) {
        do { try operation() } catch { return }
        fatalError("Expected rejection")
    }

    static func main() throws {
        let fixture = try JSONSerialization.jsonObject(with:FileHandle.standardInput.readDataToEndOfFile()) as! [String:Any]
        let info = try JSONDecoder().decode(Enrollment.self,from:JSONSerialization.data(withJSONObject:fixture))
        let keys = try info.unlock(password:"interop sample 🗝")
        precondition(keys.proof == fixture["proof"] as? String && keys.master == Data(0..<32))
        expectFailure { _ = try info.unlock(password:"incorrect sample") }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at:root,withIntermediateDirectories:true)
        defer { try? FileManager.default.removeItem(at:root) }
        let old = Candidate(version:"old",asset:"a",index:0)
        let item = Candidate(version:"new",asset:"b",index:1)
        do {
            let queue = try BackupQueue(root:root)
            try queue.scan { gen in
                try queue.add(old,generation:gen,legacy:true)
                try queue.add(item,generation:gen,legacy:false)
            }
            expectFailure { try queue.scan { _ in throw CancellationError() } }
            let pending = try queue.next()
            precondition(pending?.version == item.version)
            try queue.postpone(item.version)
            let deferred = try queue.next()
            precondition(deferred == nil)
        }
        let queue = try BackupQueue(root:root)
        try queue.retry()
        let retry = try queue.next()
        precondition(retry?.index == 1)
        let plan = UploadPlan(directory:root)
        let writer = try BackupSeal(directory:root,name:"test.mov",master:keys.master)
        for i in 0..<105 { try writer.append(Data(repeating:UInt8(i),count:1024*1024)) }
        try plan.publish(writer.finish(),version:item.version,folder:1)
        let fields = try plan.read()
        precondition(fields["chunk_count"] as? Int == 27)
        let sid = UUID().uuidString
        let missing = try plan.next(["session_id":sid,"parts_received":[0,1,3]],fields:fields)
        precondition(missing == .part(sid,2))
        let complete = try plan.next(["session_id":sid,"parts_received":Array(0..<27)],fields:fields)
        precondition(complete == .complete(sid))
        expectFailure { _ = try plan.next(["id":"ok","payload_checksum":"bad"],fields:fields) }
        let receipt = ["id":"ok","payload_checksum":fields["cipher_sha256"] as! String]
        let direct = try plan.next(receipt,fields:fields)
        let replay = try plan.next(["existing":true,"node":receipt],fields:fields)
        precondition(direct == .confirmed("ok") && replay == direct)
        try queue.confirm(item.version,receipt:"ok")
        try queue.scan { gen in try queue.add(item,generation:gen,legacy:false) }
        let none = try queue.next()
        precondition(none == nil)
        let first = try BackupQueue(root:root,folderID:1)
        try first.scan { gen in try first.add(item,generation:gen,legacy:true) }
        let unverified = try first.next()
        precondition(unverified?.version == item.version)
        try first.confirm(item.version,receipt:"folder-1")
        let second = try BackupQueue(root:root,folderID:2)
        try second.scan { gen in try second.add(item,generation:gen,legacy:true) }
        let needed = try second.next()
        precondition(needed?.version == item.version)
        let reopened = try BackupQueue(root:root,folderID:1)
        try reopened.scan { gen in try reopened.add(item,generation:gen,legacy:false) }
        let alreadySaved = try reopened.next()
        precondition(alreadySaved == nil)
        print("PASS native login interop, queue restart, rollback, destination receipts, 105 MiB encryption, resume, checksum rejection and replay")
    }
}
