// Fixture producer for `node ios/seal.test.cjs` on macOS.
import Foundation

@main
struct SealTests {
    static let master = Data(0..<32)
    static let chunk = 4 * 1024 * 1024

    static func expectFailure(_ operation: () throws -> Void) {
        do { try operation() } catch { return }
        fatalError("Expected seal operation to fail")
    }

    static func main() throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        expectFailure { _ = try BackupSeal(directory: root, name: "a", master: master.prefix(31)) }

        let interrupted = try BackupSeal(directory: root, name: "b", master: master)
        try interrupted.append(Data(repeating: 42, count: chunk + 1))
        let first = root.appendingPathComponent("0.part")
        var spill = try Data(contentsOf: first)
        precondition(spill.prefix(chunk) != Data(repeating: 42, count: chunk))
        spill[spill.count - 1] ^= 1
        try spill.write(to: first)
        expectFailure { _ = try interrupted.finish() }
        expectFailure { _ = try interrupted.finish() }

        for index in 0..<Int(CommandLine.arguments[2])! {
            let directory = root.appendingPathComponent(String(index))
            let name = try String(contentsOf: directory.appendingPathComponent("name"), encoding: .utf8)
            let source = try Data(contentsOf: directory.appendingPathComponent("source"))
            let writer = try BackupSeal(directory: directory, name: name, master: master)
            try writer.append(Data())
            try writer.append(source.prefix(17))
            try writer.append(source.dropFirst(17))
            let result = try writer.finish()
            expectFailure { try writer.append(Data([1])) }
            expectFailure { _ = try writer.finish() }
            try JSONSerialization.data(withJSONObject: result).write(to: directory.appendingPathComponent("session.json"))
        }
    }
}
