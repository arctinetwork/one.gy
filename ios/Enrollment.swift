import Foundation
import CommonCrypto
import CryptoKit
import Security

enum BackupError: Error, LocalizedError {
    case message(String)
    var errorDescription: String? { switch self { case .message(let text): return text } }
}

final class DirectOnly: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct Enrollment: Decodable {
    let account, username: String
    let folderID: Int
    let salt, wrapped, nonce: Data

    // Same split-key format as static/crypto.js. The password stays in native code.
    func unlock(password: String) throws -> (master: Data, proof: String) {
        guard !password.isEmpty, salt.count == 32, wrapped.count == 48, nonce.count == 12, folderID > 0 else {
            throw BackupError.message("Check your password and account setup.")
        }
        var derived = [UInt8](repeating: 0, count: 64)
        let result = password.withCString { pass in
            salt.withUnsafeBytes { bytes in
                CCKeyDerivationPBKDF(CCPBKDFAlgorithm(kCCPBKDF2), pass, password.utf8.count,
                    bytes.bindMemory(to: UInt8.self).baseAddress, salt.count, CCPseudoRandomAlgorithm(kCCPRFHmacAlgSHA256),
                    600_000, &derived, 64)
            }
        }
        guard result == kCCSuccess else { throw BackupError.message("Key derivation failed.") }
        func split(_ purpose: String) -> SymmetricKey {
            HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: derived),
                salt: Data("onegy-\(purpose)-v1".utf8), info: Data(purpose.utf8), outputByteCount: 32)
        }
        let box = try AES.GCM.SealedBox(combined: nonce + wrapped)
        guard let master = try? AES.GCM.open(box, using: split("wrap")) else {
            throw BackupError.message("Incorrect password or account keys changed. Unlock Files and try again.")
        }
        return (master, split("auth").withUnsafeBytes { Data($0).base64EncodedString() })
    }

    func authorize(password: String, code: String, cutoff: Date?) async throws -> BackupIdentity {
        let keys = try unlock(password: password)
        var request = URLRequest(url: BackupIdentity.base.appendingPathComponent("devices/authorize"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: ["username": username, "auth_token": keys.proof,
            "totp_code": code, "device_name": "iPhone Backup", "platform": "ios", "client_version": "2.0.0", "folder_id": folderID])
        let (data, response) = try await URLSession.shared.data(for: request, delegate: DirectOnly())
        let reply = (try? JSONSerialization.jsonObject(with: data)) as? [String:Any]
        guard (response as? HTTPURLResponse)?.statusCode == 201, let token = reply?["device_token"] as? String,
              !token.isEmpty else {
            throw BackupError.message(reply?["error"] as? String ?? "Server did not authorize iPhone Backup.")
        }
        return BackupIdentity(account: account, username: username, folderID: folderID, token: token, master: keys.master, cutoff: cutoff, stagingID: UUID())
    }
}

struct BackupIdentity: Codable {
    let account, username: String
    let folderID: Int
    let token: String
    let master: Data
    let cutoff: Date?
    let stagingID: UUID
    static let base = URL(string: "https://one.gy/apiv1/")!
    #if os(macOS)
    private static let service = "gy.one.photos.relay"
    #else
    private static let service = "gy.one.storage.backup.v2"
    #endif
    private static var query: [String:Any] {
        [kSecClass as String:kSecClassGenericPassword, kSecAttrService as String:service,
         kSecAttrAccount as String:"device"]
    }

    static func load() throws -> Self? {
        var attributes = query
        attributes[kSecReturnData as String] = true
        var item: CFTypeRef?
        let status = SecItemCopyMatching(attributes as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data else {
            throw BackupError.message("Keychain unavailable. Unlock the device and check app signing.")
        }
        return try JSONDecoder().decode(Self.self, from: data)
    }

    func store() throws {
        var attributes = Self.query
        #if !os(macOS)
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        #endif
        attributes[kSecValueData as String] = try JSONEncoder().encode(self)
        guard SecItemAdd(attributes as CFDictionary, nil) == errSecSuccess else {
            throw BackupError.message("Could not save device keys. Check app signing and Keychain access.")
        }
    }

    static func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw BackupError.message("Could not remove backup keys.") }
    }

    func revoke() async -> Bool {
        var request = URLRequest(url: Self.base.appendingPathComponent("devices/self"))
        request.httpMethod = "DELETE"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        let response = try? await URLSession.shared.data(for: request, delegate: DirectOnly()).1
        return [204,401].contains((response as? HTTPURLResponse)?.statusCode ?? 0)
    }
}
