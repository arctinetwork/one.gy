#if RELAY_TESTS
import Foundation

// Intercept every request in the ephemeral test session; no live server or Keychain.
final class RelayProtocol: URLProtocol {
    static var reply: ((URLRequest) -> (Int, [String:Any]))!
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}
    override func startLoading() {
        let (status, json) = Self.reply(request)
        let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
        client!.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        if status != 204 { client!.urlProtocol(self, didLoad: try! JSONSerialization.data(withJSONObject: json)) }
        client!.urlProtocolDidFinishLoading(self)
    }
}

@main
struct RelayAPITests {
    static func reject(_ operation: () async throws -> Void) async {
        do { try await operation() } catch { return }
        fatalError("Expected rejection")
    }

    static func main() async throws {
        let address = "100.64.0.0", pin = String(repeating: "A", count: 64)
        for bad in ["100.63.255.255", "100.128.0.0", "100.064.0.0", "100.64.0.256", "100.64.0.+1", "100.64.1",
                    "100.64.0.1:5000", "100.64.0.1/", "100.64.0.1@localhost", "100.64.0.1\n", "127.0.0.1"] {
            await reject { _ = try RelayAPI(address: bad, pin: pin) }
        }
        for bad in ["", pin + "0", String(pin.dropLast()), String(pin.dropLast()) + "g"] {
            await reject { _ = try RelayAPI(address: address, pin: bad) }
        }
        try RelayAPI(address: "100.127.255.255", pin: pin).cancel()
        let api = try RelayAPI(address: address, pin: pin)
        let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let plan = UploadPlan(directory: root), sid = UUID().uuidString.lowercased(), sum = backupHash("demo")
        try plan.publish(["chunk_count": 3, "cipher_sha256": sum], version: "demo", folder: 1)
        try Data("demo".utf8).write(to: plan.part(1))
        let url = "https://\(address):5000/apiv1/"
        let receipt = ["id":"ok", "payload_checksum":sum]
        var calls = 0
        RelayProtocol.reply = { request in
            defer { calls += 1 }
            let auth = request.value(forHTTPHeaderField: "Authorization")
            precondition(auth == (calls == 0 ? nil : "Bearer test"))
            let path = request.url!.absoluteString
            switch calls {
            case 0:
                precondition(path == url + "devices/authorize" && request.httpMethod == "POST")
                let stream = request.httpBodyStream ?? InputStream(data: request.httpBody!)
                stream.open(); defer { stream.close() }
                let body = try! JSONSerialization.jsonObject(with: stream) as! [String:Any]
                precondition(body["device_name"] as? String == "One Storage Photos" && body["platform"] as? String == "macos")
                precondition(body["password"] == nil && body["folder_id"] as? Int == 1 && body["totp_code"] as? String == "000000")
                precondition(body["auth_token"] as? String == "jDG1BkFJ6arGjNtCCr7fjcZwjyoRrwCREEjqQOnJG0w=")
                return (201, ["device_token":"test"])
            case 1, 7:
                precondition(path == url + "sync/uploads" && request.httpMethod == "POST")
                return (200, ["session_id":sid, "parts_received":[0,2]])
            case 2, 8:
                precondition(path == url + "sync/uploads/\(sid)/parts/1" && request.httpMethod == "PUT")
                precondition(request.value(forHTTPHeaderField: "X-Content-SHA256") == sum)
                precondition(request.value(forHTTPHeaderField: "Content-Type") == "application/octet-stream")
                return (200, ["session_id":sid, "parts_received":calls == 2 ? [0,1,2] : [0,2]])
            case 3:
                precondition(path == url + "sync/uploads/\(sid)/complete" && request.httpMethod == "POST")
                return (201, receipt)
            case 4: return (200, ["existing":true, "node":receipt])
            case 5:
                precondition(path == url + "sync/uploads/\(sid)/replication" && request.httpMethod == "GET")
                return (200, ["replicas":2])
            case 6: return (200, ["id":"bad", "payload_checksum":"mismatch"])
            case 9:
                precondition(path == url + "devices/self" && request.httpMethod == "DELETE")
                return (204, [:])
            default: fatalError("Unexpected request")
            }
        }
        // Synthetic enrollment: zero-filled salt, nonce and master key, password 'demo'.
        let wrapped = Data(base64Encoded: "uPwAawXM4ZLz5PtfNljgaBop7Xq0cT9ejOsfbZBGVf24RFGUWVkSMA15zqOcf4+O")!
        let info = Enrollment(account: "a", username: "demo", folderID: 1, salt: Data(count: 32), wrapped: wrapped, nonce: Data(count: 12))
        api.identity = try await api.authorize(info, password: "demo", code: "000000", cutoff: nil)
        let result = try await api.upload(plan)
        precondition(result.id == "ok" && result.session == sid)
        let retry = try RelayAPI(address: address, pin: pin)
        retry.identity = api.identity
        api.cancel()
        await reject { _ = try await api.upload(plan) }
        let replay = try await retry.upload(plan)
        precondition(replay.id == result.id && replay.session == result.session)
        let replicas = try await retry.replicas(sid)
        precondition(replicas["replicas"] as? Int == 2)
        await reject { _ = try await retry.replicas("../devices/self") }
        await reject { _ = try await retry.upload(plan) }
        await reject { _ = try await retry.upload(plan) }
        try await retry.revoke()
        precondition(calls == 10)
        print("PASS address, pin syntax, enrollment, resume, checksum, replay, replication, cancellation, stalled transfer and revocation")
    }
}
#endif
