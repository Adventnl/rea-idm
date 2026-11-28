import AppKit
import SafariServices

let app = NSApplication.shared
app.setActivationPolicy(.accessory)

SFSafariApplication.showPreferencesForExtension(withIdentifier: "com.slipstream.downloads.safari.extension") { error in
    DispatchQueue.main.async {
        if error != nil {
            let alert = NSAlert()
            alert.messageText = "Enable Slipstream in Safari"
            alert.informativeText = "Open Safari Settings, allow unsigned extensions in Developer, then enable Slipstream in Extensions."
            if #available(macOS 14, *) {
                app.activate()
            } else {
                app.activate(ignoringOtherApps: true)
            }
            alert.runModal()
        }
        exit(0)
    }
}
app.run()
