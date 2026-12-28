import Foundation
import CryptoKit

enum UploadLimit: Error { case exceeded }

struct UploadPlan {
    let directory: URL
    var manifest: URL { directory.appendingPathComponent("create.json") }
    var complete: URL { directory.appendingPathComponent("complete.json") }
    func part(_ index: Int) -> URL { directory.appendingPathComponent("\(index).part") }
    var ready: Bool { FileManager.default.fileExists(atPath: manifest.path) }

    func publish(_ fields: [String:Any], version: String, folder: Int) throws {
        var body = fields
        body["folder_id"] = folder
        body["upload_id"] = UUID().uuidString.lowercased()
        try Data("{}".utf8).write(to: complete, options: .atomic)
        try Data(version.utf8).write(to: directory.appendingPathComponent("version"), options: .atomic)
        // A published manifest must survive until a checked receipt is recorded.
        try JSONSerialization.data(withJSONObject: body).write(to: manifest, options: .atomic)
    }

    func read() throws -> [String:Any] {
        guard let fields = try JSONSerialization.jsonObject(with: Data(contentsOf: manifest)) as? [String:Any] else {
            throw BackupError.message("Invalid upload manifest.")
        }
        return fields
    }

    enum Step: Equatable {
        case create, part(String, Int), complete(String), confirmed(String)
    }

    func next(_ response: [String:Any], fields: [String:Any]) throws -> Step {
        let invalid = BackupError.message("Unexpected server receipt. Kept encrypted copy for retry.")
        if let session = response["session_id"] as? String {
            guard UUID(uuidString: session) != nil, let received = response["parts_received"] as? [Int],
                  let count = fields["chunk_count"] as? Int, count > 0 else { throw invalid }
            let saved = Set(received)
            if let index = (0..<count).first(where: { !saved.contains($0) }) { return .part(session,index) }
            return .complete(session)
        }
        let node = response["node"] as? [String:Any] ?? response
        guard let id = node["id"] as? String, !id.isEmpty,
              let sum = fields["cipher_sha256"] as? String, node["payload_checksum"] as? String == sum else { throw invalid }
        return .confirmed(id)
    }
}

// One file in flight. The server's parts_received list is authoritative after a restart.
final class Transfer: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    static let identifier = "gy.one.storage.upload.v2"
    var onResult: ((String, Result<[String:Any],Error>) -> Void)?
    var finishEvents: (() -> Void)?
    private var replies = [Int:Data]()
    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.background(withIdentifier: Self.identifier)
        config.sessionSendsLaunchEvents = true
        config.httpShouldSetCookies = false
        config.urlCache = nil
        return URLSession(configuration: config, delegate: self, delegateQueue: .main)
    }()

    func connect() { _ = session }
    func cancel() { session.getAllTasks { $0.forEach { $0.cancel() } } }
    func pending(_ uid: String, _ then: @escaping (Bool) -> Void) {
        session.getAllTasks { tasks in DispatchQueue.main.async { then(tasks.contains { $0.taskDescription == uid }) } }
    }

    func send(_ step: UploadPlan.Step, plan: UploadPlan, identity: BackupIdentity, cellular: Bool) throws {
        let fields = try plan.read()
        guard let uid = fields["upload_id"] as? String, fields["folder_id"] as? Int == identity.folderID else {
            throw BackupError.message("Backup destination changed. Reconnect the original folder.")
        }
        let base = BackupIdentity.base.appendingPathComponent("sync/uploads")
        let body: URL
        var request: URLRequest
        switch step {
        case .create:
            body = plan.manifest
            request = URLRequest(url: base)
        case .part(let sid, let index):
            body = plan.part(index)
            request = URLRequest(url: base.appendingPathComponent("\(sid)/parts/\(index)"))
            let hash = SHA256.hash(data: try Data(contentsOf: body, options: .mappedIfSafe))
            request.setValue(hash.map { String(format:"%02x",$0) }.joined(), forHTTPHeaderField:"X-Content-SHA256")
            request.httpMethod = "PUT"
        case .complete(let sid):
            body = plan.complete
            request = URLRequest(url: base.appendingPathComponent("\(sid)/complete"))
        case .confirmed: return
        }
        if request.httpMethod != "PUT" { request.httpMethod = "POST" }
        request.setValue(request.httpMethod == "PUT" ? "application/octet-stream" : "application/json", forHTTPHeaderField:"Content-Type")
        request.setValue("Bearer " + identity.token, forHTTPHeaderField:"Authorization")
        request.allowsCellularAccess = cellular
        request.allowsExpensiveNetworkAccess = cellular
        let task = session.uploadTask(with: request, fromFile: body)
        task.taskDescription = uid
        task.resume()
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        if (replies[dataTask.taskIdentifier]?.count ?? 0) + data.count > 2_000_000 { dataTask.cancel(); return }
        replies[dataTask.taskIdentifier,default:Data()].append(data)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        let bytes = replies.removeValue(forKey:task.taskIdentifier) ?? Data()
        guard let uid = task.taskDescription else { return }
        let result = Result<[String:Any],Error> {
            if let error = error { throw error }
            let response = task.response as? HTTPURLResponse
            let status = response?.statusCode ?? 0
            guard (200..<300).contains(status), response?.url?.host == "one.gy" else {
                if status == 400, let json = try? JSONSerialization.jsonObject(with:bytes) as? [String:Any],
                   json["error"] as? String == "File exceeds max_upload" { throw UploadLimit.exceeded }
                let reason: String
                switch status {
                case 401,403: reason = "Access denied. Check device authorization."
                case 413: reason = "Check storage quota and server upload limits."
                case 429: reason = "Server rate limit. Will retry."
                default: reason = "Encrypted upload saved for retry."
                }
                throw BackupError.message("HTTP \(status). \(reason)")
            }
            guard let json = try JSONSerialization.jsonObject(with: bytes) as? [String:Any] else {
                throw BackupError.message("Missing upload receipt.")
            }
            return json
        }
        onResult?(uid,result)
    }

    func urlSessionDidFinishEvents(forBackgroundURLSession session: URLSession) {
        let handler = finishEvents
        finishEvents = nil
        handler?()
    }
}
