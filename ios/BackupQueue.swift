import Foundation
import SQLite3
import CryptoKit

func backupHash(_ value: String) -> String {
    SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
}

struct Candidate {
    let version, asset: String
    let index: Int
}

// The Mac already scopes its root to the folder. iOS keeps the account's
// staging root stable so an interrupted upload can still resume on upgrade.
final class BackupQueue {
    private var db: OpaquePointer?
    let acceptsLegacyReceipts: Bool
    private let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
    private let failure = BackupError.message("Could not update the backup queue. Check free space.")

    init(root: URL, folderID: Int? = nil) throws {
        acceptsLegacyReceipts = folderID == nil
        let name = folderID.map { "queue-\($0).sqlite" } ?? "queue.sqlite"
        let path = root.appendingPathComponent(name).path
        guard sqlite3_open(path, &db) == SQLITE_OK else { throw failure }
        sqlite3_busy_timeout(db, 5000)
        try execute("CREATE TABLE IF NOT EXISTS jobs(version TEXT PRIMARY KEY, asset TEXT, idx INTEGER, receipt TEXT, seen TEXT, retry INTEGER DEFAULT 0)")
    }
    deinit { sqlite3_close(db) }

    func execute(_ sql: String, _ args: [String] = [], row: ((OpaquePointer) -> Void)? = nil) throws {
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK, let statement = stmt else { throw failure }
        defer { sqlite3_finalize(statement) }
        for (i,value) in args.enumerated() {
            guard sqlite3_bind_text(statement, Int32(i+1), value, -1, transient) == SQLITE_OK else { throw failure }
        }
        while true {
            switch sqlite3_step(statement) {
            case SQLITE_ROW: row?(statement)
            case SQLITE_DONE: return
            default: throw failure
            }
        }
    }

    func scan(_ visit: (String) throws -> Void) throws {
        let generation = UUID().uuidString
        try execute("BEGIN IMMEDIATE")
        do {
            try visit(generation)
            try execute("DELETE FROM jobs WHERE receipt IS NULL AND seen <> ?", [generation])
            try execute("COMMIT")
        } catch {
            try? execute("ROLLBACK")
            throw error
        }
    }

    func add(_ item: Candidate, generation: String, legacy: Bool) throws {
        // A v1 album flag has no destination ID and cannot confirm a new folder.
        if legacy && acceptsLegacyReceipts {
            try execute("INSERT OR IGNORE INTO jobs(version,receipt) VALUES(?, 'v1')", [item.version])
        } else {
            try execute("INSERT INTO jobs(version,asset,idx,seen) VALUES(?,?,?,?) ON CONFLICT(version) DO UPDATE SET seen=excluded.seen WHERE receipt IS NULL",
                        [item.version, item.asset, String(item.index), generation])
        }
    }

    func next() throws -> Candidate? {
        var item: Candidate?
        try execute("SELECT version, asset, idx FROM jobs WHERE receipt IS NULL AND retry <= strftime('%s','now') ORDER BY rowid LIMIT 1") { row in
            item = Candidate(version: String(cString: sqlite3_column_text(row,0)), asset: String(cString: sqlite3_column_text(row,1)), index: Int(sqlite3_column_int(row,2)))
        }
        return item
    }

    func postpone(_ version: String) throws {
        try execute("UPDATE jobs SET retry=strftime('%s','now')+3600 WHERE version=? AND receipt IS NULL", [version])
    }
    func retry() throws { try execute("UPDATE jobs SET retry=0 WHERE receipt IS NULL") }
    func confirm(_ version: String, receipt: String) throws {
        try execute("INSERT INTO jobs(version,receipt) VALUES(?,?) ON CONFLICT(version) DO UPDATE SET receipt=excluded.receipt,asset=NULL,idx=NULL,retry=0", [version,receipt])
    }
    func counts() throws -> String {
        var text = ""
        try execute("SELECT count(receipt),count(*)-count(receipt),sum(retry>0) FROM jobs") { row in
            text = "\(sqlite3_column_int(row,0)) saved · \(sqlite3_column_int(row,1)) pending · \(sqlite3_column_int(row,2)) deferred"
        }
        return text
    }
}
