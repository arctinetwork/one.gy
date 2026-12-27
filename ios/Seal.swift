import CryptoKit
import Foundation

/// One sequential writer per upload directory. Only finished parts are uploadable.
final class BackupSeal {
    private enum Failure: Error { case invalidMaster, closed, tooManyChunks }
    private static let chunkSize = 4 * 1024 * 1024
    private let directory: URL
    private let fileKey = SymmetricKey(size: .bits256)
    private let stagingKey = SymmetricKey(size: .bits256)
    private let metadata: [String: Any]
    private var pending = Data()
    private var staged = 0
    private var closed = false

    init(directory: URL, name: String, master: Data) throws {
        guard master.count == 32 else { throw Failure.invalidMaster }
        self.directory = directory
        let wrapped = try fileKey.withUnsafeBytes {
            try AES.GCM.seal(Data($0), using: SymmetricKey(data: master))
        }
        let filename = try AES.GCM.seal(Data(name.utf8), using: fileKey)
        metadata = [
            "mode": "e2ee",
            "encrypted_file_key": (wrapped.ciphertext + wrapped.tag).base64EncodedString(),
            "file_key_nonce": Data(wrapped.nonce).base64EncodedString(),
            "encrypted_name": (filename.ciphertext + filename.tag).base64EncodedString(),
            "name_nonce": Data(filename.nonce).base64EncodedString(),
            "stored_extension": Self.storedExtension(name)
        ]
    }

    private static func storedExtension(_ name: String) -> String {
        guard let dot = name.lastIndex(of: "."), dot != name.startIndex else { return "" }
        let ext = name[name.index(after: dot)...].lowercased()
        guard (1...10).contains(ext.utf8.count),
              ext.utf8.allSatisfy({ (97...122).contains($0) || (48...57).contains($0) }) else { return "" }
        return "." + ext
    }

    private func be32(_ value: Int) -> Data {
        withUnsafeBytes(of: UInt32(value).bigEndian) { Data($0) }
    }

    private func part(_ index: Int) -> URL {
        directory.appendingPathComponent("\(index).part")
    }

    func append(_ bytes: Data) throws {
        guard !closed else { throw Failure.closed }
        var rest = bytes
        while !rest.isEmpty {
            if pending.count == Self.chunkSize {
                // v2 authenticates the final count in every chunk. Until EOF, spill only
                // encrypted data, bound to its position under a separate, throwaway key.
                closed = true
                guard staged < Int(UInt32.max) - 1 else { throw Failure.tooManyChunks }
                try autoreleasepool {
                    let box = try AES.GCM.seal(pending, using: stagingKey, authenticating: be32(staged))
                    try box.combined!.write(to: part(staged), options: .atomic)
                }
                staged += 1
                pending.removeAll(keepingCapacity: true)
                closed = false
            }
            let length = min(rest.count, Self.chunkSize - pending.count)
            pending.append(rest.prefix(length))
            rest = rest.dropFirst(length)
        }
    }

    func finish(check: () throws -> Void = {}) throws -> [String: Any] {
        guard !closed else { throw Failure.closed }
        closed = true
        defer { pending = Data() }
        // The last chunk stays in memory. Even an empty file gets one authenticated record.
        let count = staged + 1
        let prefix = Data([2]) + be32(count)
        let base = Data(AES.GCM.Nonce())
        let header = prefix + base
        var size = header.count
        var hash = SHA256()
        hash.update(data: header)
        for index in 0..<count {
            try check()
            try autoreleasepool {
                let url = part(index)
                let position = be32(index)
                let plain: Data
                if index == staged {
                    plain = pending
                } else {
                    let box = try AES.GCM.SealedBox(combined: Data(contentsOf: url))
                    plain = try AES.GCM.open(box, using: stagingKey, authenticating: position)
                }
                var nonce = base
                for i in 0..<4 { nonce[8 + i] ^= position[i] }
                let aad = prefix + position + Data([index == staged ? 1 : 0])
                let box = try AES.GCM.seal(plain, using: fileKey, nonce: AES.GCM.Nonce(data: nonce), authenticating: aad)
                var record = be32(box.ciphertext.count + box.tag.count)
                record.append(box.ciphertext)
                record.append(box.tag)
                try record.write(to: url, options: .atomic)
                hash.update(data: record)
                size += record.count
            }
        }
        var fields = metadata
        fields["header_b64"] = header.base64EncodedString()
        fields["chunk_count"] = count
        fields["cipher_size"] = size
        fields["cipher_sha256"] = hash.finalize().map { String(format: "%02x", $0) }.joined()
        return fields
    }
}
