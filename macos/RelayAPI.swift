import CryptoKit
import Foundation
import Security

private func relayDigest(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

private final class RelayTrust: NSObject, URLSessionTaskDelegate {
    let address, pin: String

    init(address: String, pin: String) {
        self.address = address
        self.pin = pin.lowercased()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        // The private origin is self-signed. Only its exact leaf DER is trusted.
        guard space.authenticationMethod == NSURLAuthenticationMethodServerTrust, !space.isProxy(),
              space.protocol == "https", space.host == address, space.port == 5000,
              let trust = space.serverTrust, let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
              let leaf = chain.first, relayDigest(SecCertificateCopyData(leaf) as Data) == pin else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        urlSession(session, didReceive: challenge, completionHandler: completionHandler)
    }
}

final class RelayAPI {
    var identity: BackupIdentity?
    private let base: URL
    private let session: URLSession
    private let lock = NSLock()
    private var cancelled = false

    init(address: String, pin: String) throws {
        let parts = address.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, parts[0] == "100", let second = UInt8(parts[1]), (64...127).contains(second),
              parts.allSatisfy({ part in UInt8(part).map { String($0) == part } == true }),
              let base = URL(string: "https://\(address):5000/apiv1/") else {
            throw BackupError.message("Enter the server's Tailscale IPv4 address.")
        }
        guard pin.utf8.count == 64, pin.allSatisfy({ $0.isASCII && $0.isHexDigit }) else {
            throw BackupError.message("Invalid server certificate pin.")
        }
        self.base = base
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.urlCache = nil
        #if RELAY_TESTS
        config.protocolClasses = [RelayProtocol.self]
        #endif
        session = URLSession(configuration: config, delegate: RelayTrust(address: address, pin: pin), delegateQueue: nil)
    }

    deinit { session.invalidateAndCancel() }

    func cancel() {
        lock.lock()
        cancelled = true
        lock.unlock()
        session.invalidateAndCancel()
    }

    private func checkCancellation() throws {
        try Task.checkCancellation()
        lock.lock()
        defer { lock.unlock() }
        if cancelled { throw CancellationError() }
    }

    private func device() throws -> BackupIdentity {
        guard let identity, !identity.token.isEmpty else { throw BackupError.message("Authorize this Mac first.") }
        return identity
    }

    private func send(_ method: String, _ path: String, token: String? = nil, body: Data? = nil,
                      accepting statuses: [Int] = [200, 201]) async throws -> [String:Any] {
        var request = URLRequest(url: base.appendingPathComponent(path))
        request.httpMethod = method
        if let token { request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
        if let body {
            request.httpBody = body
            request.setValue(method == "PUT" ? "application/octet-stream" : "application/json", forHTTPHeaderField: "Content-Type")
            if method == "PUT" { request.setValue(relayDigest(body), forHTTPHeaderField: "X-Content-SHA256") }
        }
        try checkCancellation()
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse, http.url == request.url else {
            throw BackupError.message("Unexpected server response.")
        }
        guard statuses.contains(http.statusCode) else {
            if http.statusCode == 400, let json = try? JSONSerialization.jsonObject(with: data) as? [String:Any],
               json["error"] as? String == "File exceeds max_upload" { throw UploadLimit.exceeded }
            throw BackupError.message("Server rejected the request (HTTP \(http.statusCode)).")
        }
        if method == "DELETE" { return [:] }
        guard let reply = try JSONSerialization.jsonObject(with: data) as? [String:Any] else {
            throw BackupError.message("Missing server receipt.")
        }
        return reply
    }

    func authorize(_ info: Enrollment, password: String, code: String, cutoff: Date?) async throws -> BackupIdentity {
        try checkCancellation()
        let keys = try info.unlock(password: password)
        let body = try JSONSerialization.data(withJSONObject: ["username": info.username, "auth_token": keys.proof,
            "totp_code": code, "device_name": "One Storage Photos", "platform": "macos", "client_version": "2.0.0",
            "folder_id": info.folderID])
        let reply = try await send("POST", "devices/authorize", body: body, accepting: [201])
        guard let token = reply["device_token"] as? String, !token.isEmpty else {
            throw BackupError.message("Server did not authorize this Mac.")
        }
        return BackupIdentity(account: info.account, username: info.username, folderID: info.folderID, token: token,
                              master: keys.master, cutoff: cutoff, stagingID: UUID())
    }

    func upload(_ plan: UploadPlan) async throws -> (id: String, session: String?) {
        try checkCancellation()
        let identity = try device()
        let fields = try plan.read()
        guard fields["upload_id"] is String, fields["folder_id"] as? Int == identity.folderID else {
            throw BackupError.message("Backup destination changed. Reconnect the original folder.")
        }
        let saved = plan.directory.appendingPathComponent("session_id")
        let path = "sync/uploads"
        let invalid = BackupError.message("Unexpected upload progress. Kept encrypted copy for retry.")
        // Reposting the original upload_id resumes an open session or returns a checked existing node.
        let created = try await send("POST", path, token: identity.token, body: JSONSerialization.data(withJSONObject: fields))
        var step = try plan.next(created, fields: fields)
        if case .confirmed(let id) = step {
            let previous = try? String(contentsOf: saved, encoding: .utf8)
            return (id, previous.flatMap { UUID(uuidString: $0) == nil ? nil : $0 })
        }
        guard let sid = created["session_id"] as? String else { throw invalid }
        try Data(sid.utf8).write(to: saved, options: .atomic)
        var last = -1
        while case .part(let session, let index) = step {
            try checkCancellation()
            guard session == sid, index > last else { throw invalid }
            last = index
            let reply = try await send("PUT", "\(path)/\(sid)/parts/\(index)", token: identity.token,
                                       body: Data(contentsOf: plan.part(index), options: .mappedIfSafe))
            step = try plan.next(reply, fields: fields)
        }
        guard step == .complete(sid) else { throw invalid }
        try checkCancellation()
        let receipt = try await send("POST", "\(path)/\(sid)/complete", token: identity.token, body: Data(contentsOf: plan.complete))
        guard case .confirmed(let id) = try plan.next(receipt, fields: fields) else { throw invalid }
        return (id, sid)
    }

    func replicas(_ session: String) async throws -> [String:Any] {
        guard UUID(uuidString: session) != nil else { throw BackupError.message("Invalid upload session.") }
        return try await send("GET", "sync/uploads/\(session)/replication", token: device().token, accepting: [200])
    }

    func revoke() async throws {
        _ = try await send("DELETE", "devices/self", token: device().token, accepting: [204, 401])
    }
}
