import UIKit
import Photos

extension BackupController {
    @objc func settings(_ host: UIViewController) {
        let screen = BackupSettings(style:.insetGrouped)
        host.present(UINavigationController(rootViewController:screen),animated:true)
    }

    @objc func setup(_ host: UIViewController, info: [String:Any]) {
        guard !connected && !enrolling, let data = try? JSONSerialization.data(withJSONObject:info),
              let destination = try? JSONDecoder().decode(Enrollment.self,from:data) else { return }
        PHPhotoLibrary.requestAuthorization(for:.readWrite) { access in
            DispatchQueue.main.async {
                guard access == .authorized else {
                    let alert = UIAlertController(title:"Full Photos access needed",message:"Allow Full Access in Settings to back up your library.",preferredStyle:.alert)
                    alert.addAction(UIAlertAction(title:"OK",style:.cancel))
                    host.present(alert,animated:true); return
                }
                let alert = UIAlertController(title:"Enable iPhone Backup?",message:"Destination: \(destination.username) · iPhone Backup. Full visible library may upload existing photos again when earlier receipts lack a destination. Choose New captures only if you have verified your archive. Wi-Fi by default. This device keeps the account encryption key in Keychain, accessible after first unlock. Backup stays connected after signing out of Files. Disconnect separately under Photos.",preferredStyle:.alert)
                alert.addTextField { field in
                    field.placeholder = "ONE.GY password"; field.isSecureTextEntry = true; field.textContentType = .password
                }
                alert.addTextField { field in
                    field.placeholder = "Two-factor code (if enabled)"; field.keyboardType = .numberPad; field.textContentType = .oneTimeCode
                }
                alert.addAction(UIAlertAction(title:"Cancel",style:.cancel))
                for (title,newOnly) in [("New captures only",true),("Full visible library",false)] {
                    alert.addAction(UIAlertAction(title:title,style:.default) { [weak alert] _ in
                        guard let fields = alert?.textFields else { return }
                        self.enroll(destination,password:fields[0].text ?? "",code:fields[1].text ?? "",newOnly:newOnly)
                        fields.forEach { $0.text = nil }
                    })
                }
                host.present(alert,animated:true)
            }
        }
    }
}

private final class BackupSettings: UITableViewController {
    let controller = BackupController.shared
    let status = UILabel()
    override func viewDidLoad() {
        super.viewDidLoad()
        title = "iPhone Backup"
        navigationItem.rightBarButtonItem = UIBarButtonItem(barButtonSystemItem:.done,target:self,action:#selector(close))
        status.numberOfLines = 0
        status.font = .preferredFont(forTextStyle:.body)
        controller.changed = { [weak self] in self?.refresh() }
        refresh()
    }
    private func refresh() {
        status.text = [controller.summary,controller.rangeDescription,controller.lastIssue,controller.scheduleWarning].filter { !$0.isEmpty }.joined(separator:"\n")
        tableView.beginUpdates(); tableView.endUpdates()
    }
    @objc func close() { dismiss(animated:true) }
    override func numberOfSections(in tableView: UITableView) -> Int { 3 }
    override func tableView(_ tableView: UITableView, numberOfRowsInSection section: Int) -> Int {
        [1,BackupOptions.switches.count,2][section]
    }
    override func tableView(_ tableView: UITableView, titleForFooterInSection section: Int) -> String? {
        switch section {
        case 0: return "Counts are for this destination. Live Photo images and motion count separately. iOS decides when to run. Do not force-quit the app."
        case 1: return "Originals only. Changes apply to future preparation. An already prepared file can finish. Back Up Now overrides charging and scheduling, not cellular settings."
        default: return "Signing out of Files does not stop this backup. Disconnect removes device keys, not photos. Deleting on iPhone does not delete stored copies."
        }
    }
    override func tableView(_ tableView: UITableView, cellForRowAt indexPath: IndexPath) -> UITableViewCell {
        let cell = UITableViewCell(style:.default,reuseIdentifier:nil)
        cell.selectionStyle = .none
        switch indexPath.section {
        case 0:
            status.translatesAutoresizingMaskIntoConstraints = false
            cell.contentView.addSubview(status)
            let g = cell.contentView.layoutMarginsGuide
            NSLayoutConstraint.activate([status.topAnchor.constraint(equalTo:g.topAnchor),status.bottomAnchor.constraint(equalTo:g.bottomAnchor),status.leadingAnchor.constraint(equalTo:g.leadingAnchor),status.trailingAnchor.constraint(equalTo:g.trailingAnchor)])
        case 1:
            let (key,name) = BackupOptions.switches[indexPath.row]
            cell.textLabel?.text = name; cell.textLabel?.numberOfLines = 0
            let toggle = UISwitch()
            toggle.tag = indexPath.row; toggle.isOn = BackupOptions.enabled(key)
            toggle.addTarget(self, action:#selector(change(_:)), for:.valueChanged)
            cell.accessoryView = toggle
        default:
            cell.textLabel?.text = indexPath.row == 0 ? "Back Up Now" : "Disconnect iPhone Backup"
            cell.textLabel?.textColor = indexPath.row == 0 ? .systemBlue : .systemRed
            cell.selectionStyle = .default
        }
        return cell
    }
    @objc func change(_ sender: UISwitch) {
        BackupOptions.prefs.set(sender.isOn,forKey:"v2." + BackupOptions.switches[sender.tag].0)
        controller.optionsChanged(); refresh()
    }
    override func tableView(_ tableView: UITableView, didSelectRowAt indexPath: IndexPath) {
        tableView.deselectRow(at:indexPath,animated:true)
        guard indexPath.section == 2 else { return }
        if indexPath.row == 0 { controller.backUpNow(); return }
        let alert = UIAlertController(title:"Disconnect this backup?",message:"Uploads will stop. Existing backups stay in One Storage. Legacy album uploads remain off.",preferredStyle:.alert)
        alert.addAction(UIAlertAction(title:"Cancel",style:.cancel))
        alert.addAction(UIAlertAction(title:"Disconnect",style:.destructive) { _ in
            self.controller.disconnect()
            if !self.controller.connected { self.close() }
        })
        present(alert,animated:true)
    }
}
