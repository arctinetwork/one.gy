import AppKit
import SwiftUI
import WebKit

private struct PhotosMenu: View {
    @ObservedObject var model: RelayModel
    let connect: () -> Void
    @State private var askDisconnect = false
    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            HStack(spacing:12) {
                Image(systemName:"photo.stack").font(.title).foregroundStyle(.teal)
                VStack(alignment:.leading,spacing:3) {
                    Text("One Storage Photos").font(.headline)
                    Text(model.account.isEmpty ? "Mac relay · Not connected" : model.account + " / iPhone Backup")
                        .font(.subheadline).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer()
                if model.busy { ProgressView().controlSize(.small) }
            }
            Divider()
            HStack {
                Text("Sync photos and videos").font(.system(size:15,weight:.medium))
                Spacer()
                Toggle("Sync photos and videos",isOn:Binding(get:{ model.enabled },set:model.setEnabled))
                    .toggleStyle(.switch).labelsHidden().tint(.teal)
                    .disabled(model.account.isEmpty || (model.busy && !model.enabled))
            }
            if !model.account.isEmpty {
                Label(model.range,systemImage:"calendar").font(.callout)
            }
            Text(model.message).fixedSize(horizontal:false,vertical:true).foregroundStyle(.secondary)
            if !model.counts.isEmpty { Text(model.counts).monospacedDigit().lineSpacing(4) }
            if let last = model.lastCheck { Text("Last check: " + last.formatted()).font(.caption).foregroundStyle(.secondary) }
            if model.account.isEmpty {
                TextField("Server Tailscale IPv4 · 100.x.x.x",text:$model.address)
                Button("Connect One Storage…",action:connect).buttonStyle(.borderedProminent).disabled(model.busy)
            } else {
                HStack {
                    Button("Check Now",action:model.sync).disabled(!model.enabled || model.busy)
                    Spacer()
                    Button("Disconnect…") { askDisconnect = true }.disabled(model.enabled || model.busy)
                        .alert("Disconnect this Mac?",isPresented:$askDisconnect) {
                            Button("Cancel",role:.cancel) {}
                            Button("Disconnect",role:.destructive,action:model.disconnect)
                        } message: { Text("Revoke the device and remove its Keychain entry. Originals and stored backups stay intact.") }
                }
            }
            Divider()
            Text("One-way archive. The switch controls this Mac only, not iCloud Photos. No originals are deleted.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
            HStack {
                Button("Open Photos") { NSWorkspace.shared.open(URL(fileURLWithPath:"/System/Applications/Photos.app")) }
                Spacer()
                Button("Quit") { NSApp.terminate(nil) }
            }
        }.padding(18).frame(width:345)
    }
}

@MainActor private final class FilesLogin: NSObject, WKNavigationDelegate {
    let web: WKWebView
    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        web = WKWebView(frame:.zero,configuration:config)
        super.init()
        web.navigationDelegate = self
        web.load(URLRequest(url:URL(string:"https://one.gy/files")!))
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url, url.scheme == "https", url.host == "one.gy", (url.port ?? 443) == 443 else {
            decisionHandler(.cancel); return
        }
        decisionHandler(.allow)
    }
    func destination() async throws -> Enrollment {
        guard let path = Bundle.main.url(forResource:"Backup",withExtension:"js") else { throw BackupError.message("Missing backup component.") }
        let script = try String(contentsOf:path,encoding:.utf8)
        let first = try await web.callAsyncJavaScript(script,arguments:["job":["check":true]],in:nil,contentWorld:.page)
        guard let account = first as? String else { throw BackupError.message("Unlock Files first.") }
        let result = try await web.callAsyncJavaScript(script,arguments:["job":["account":account,"enroll":true]],in:nil,contentWorld:.page)
        guard let values = result as? [String:Any] else { throw BackupError.message("Cannot access iPhone Backup.") }
        return try JSONDecoder().decode(Enrollment.self,from:JSONSerialization.data(withJSONObject:values))
    }
}

private struct FilesView: NSViewRepresentable {
    let login: FilesLogin
    func makeNSView(context: Context) -> WKWebView { login.web }
    func updateNSView(_ nsView: WKWebView,context: Context) {}
}

private struct Setup: View {
    @ObservedObject var model: RelayModel
    let login: FilesLogin
    let finish: () -> Void
    @State private var info: Enrollment?
    @State private var password = ""
    @State private var code = ""
    @State private var newOnly = true
    @State private var error = ""
    @State private var checking = false
    var body: some View {
        VStack(alignment:.leading,spacing:12) {
            if let info = info {
                Spacer()
                VStack(alignment:.leading,spacing:16) {
                    Label("Authorize this Mac",systemImage:"lock.shield").font(.title2.bold())
                    Text(info.username + " / iPhone Backup").font(.headline)
                    Text("Confirm your password to unlock encryption locally. The account key and a restricted device token will be stored in this Mac’s login Keychain.")
                    SecureField("One Storage password",text:$password)
                    SecureField("Fresh two-factor code, if enabled",text:$code)
                    Picker("Archive",selection:$newOnly) {
                        Text("New captures only").tag(true)
                        Text("Full visible library").tag(false)
                    }.pickerStyle(.segmented)
                    Text(newOnly ? "From the time you connect. Older imports are excluded. Verify the earlier archive separately." : "Includes older visible items in the Mac’s System Photo Library. Items backed up elsewhere may be uploaded again.")
                        .foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
                    Text("Sync stays off until you enable it in the menu bar.")
                    Button("Authorize Mac") {
                        Task {
                            do {
                                try await model.authorize(info,password:password,code:code,newOnly:newOnly)
                                finish()
                            } catch { self.error = error.localizedDescription }
                            password = ""; code = ""
                        }
                    }.disabled(model.busy || password.isEmpty).buttonStyle(.borderedProminent)
                }.frame(width:440).frame(maxWidth:.infinity)
                Spacer()
            } else {
                Text("Sign in and unlock Files. Then select the encrypted iPhone Backup folder below.").font(.headline)
                FilesView(login:login)
                HStack {
                    Text("The folder will be created if it does not exist.").foregroundStyle(.secondary)
                    Spacer()
                    Button("Use iPhone Backup") {
                        checking = true
                        Task {
                            defer { checking = false }
                            do { info = try await login.destination(); self.error = "" }
                            catch { self.error = "Open Files and unlock encryption, then try again." }
                        }
                    }.disabled(checking).buttonStyle(.borderedProminent)
                }
            }
            if !error.isEmpty { Text(error).foregroundStyle(.red).fixedSize(horizontal:false,vertical:true) }
        }.padding(20).frame(minWidth:660,minHeight:520)
    }
}

@main @MainActor final class PhotosMenuApp: NSObject, NSApplicationDelegate {
    private let status = NSStatusBar.system.statusItem(withLength:NSStatusItem.squareLength)
    private let popover = NSPopover()
    private var window: NSWindow?
    private let model = RelayModel(pin:Bundle.main.object(forInfoDictionaryKey:"OriginCertificateSHA256") as? String ?? "")

    static func main() {
        let app = NSApplication.shared
        let delegate = PhotosMenuApp()
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
    func applicationDidFinishLaunching(_ notification: Notification) {
        status.button?.target = self
        status.button?.action = #selector(showMenu)
        popover.behavior = .transient
        popover.contentViewController = NSHostingController(rootView:PhotosMenu(model:model) { [weak self] in self?.setup() })
        model.iconChanged = { [weak self] on in
            self?.status.button?.image = NSImage(systemSymbolName:on ? "photo.stack.fill" : "photo.stack",accessibilityDescription:"One Storage Photos")
            self?.status.button?.toolTip = "One Storage Photos · " + (on ? "Sync on" : "Sync off")
        }
        model.iconChanged?(false)
        model.start()
    }
    @objc private func showMenu() {
        guard let button = status.button else { return }
        if popover.isShown { popover.performClose(nil) }
        else { NSApp.activate(ignoringOtherApps:true); popover.show(relativeTo:button.bounds,of:button,preferredEdge:.minY) }
    }
    private func setup() {
        do { try model.client().cancel() } catch {
            let alert = NSAlert(); alert.messageText = error.localizedDescription; alert.runModal(); return
        }
        popover.performClose(nil)
        if let window = window, window.isVisible { window.makeKeyAndOrderFront(nil); return }
        let view = Setup(model:model,login:FilesLogin()) { [weak self] in
            self?.window?.close(); self?.window = nil; self?.showMenu()
        }
        let panel = NSWindow(contentViewController:NSHostingController(rootView:view))
        panel.title = "Connect One Storage Photos"
        panel.setContentSize(NSSize(width:900,height:660))
        panel.isReleasedWhenClosed = false
        panel.center(); panel.makeKeyAndOrderFront(nil)
        window = panel
    }
}
