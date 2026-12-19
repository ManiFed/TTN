import Cocoa
import WebKit

/// The first-run setup window. It shows the node agent's /setup page, does the
/// two things a web page cannot (restart Claude, remove itself), and is gone
/// once setup is finished.

let setupURL = URL(string: "http://127.0.0.1:5173/setup")!
// The assistants the page may ask us to restart. Anything else is refused.
let assistantBundleIDs: Set<String> = [
    "com.anthropic.claudefordesktop",  // Claude
    "com.openai.codex",                // ChatGPT desktop
]

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate,
                         WKUIDelegate, WKScriptMessageHandler {
    private var window: NSWindow!
    private var webView: WKWebView!

    func applicationDidFinishLaunching(_ notification: Notification) {
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "setup")
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1060, height: 760),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Telescope Net Setup"
        window.minSize = NSSize(width: 640, height: 560)
        window.contentView = webView
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        load()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    private func load() { webView.load(URLRequest(url: setupURL)) }

    // The agent can take a while on first run; keep trying.
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        webView.loadHTMLString(
            "<body style='background:#070c19;color:#F2F5FF;font:16px -apple-system;" +
            "display:grid;place-items:center;height:90vh'>Starting the telescope software…</body>",
            baseURL: nil)
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self.load() }
    }

    // target=_blank links (the Claude download, the help address) open in the
    // real browser or mail app.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url, url.scheme == "https" || url.scheme == "mailto" {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func userContentController(_ controller: WKUserContentController,
                               didReceive message: WKScriptMessage) {
        // Only our own local page may ask for either action.
        guard message.frameInfo.securityOrigin.host == "127.0.0.1",
              let action = message.body as? String else { return }
        if action == "restartClaude" { restartAssistant("com.anthropic.claudefordesktop") }
        if action.hasPrefix("restart:") {
            let id = String(action.dropFirst("restart:".count))
            if assistantBundleIDs.contains(id) { restartAssistant(id) }
        }
        if action == "finish" { removeSelf() }
    }

    private func restartAssistant(_ bundleID: String) {
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
        running.forEach { $0.terminate() }
        waitThenOpen(bundleID, running, attempt: 0)
    }

    private func waitThenOpen(_ bundleID: String, _ old: [NSRunningApplication], attempt: Int) {
        if old.contains(where: { !$0.isTerminated }) {
            // Claude may be asking about unsaved work: never force it.
            if attempt >= 20 { return report(false) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                self.waitThenOpen(bundleID, old, attempt: attempt + 1)
            }
            return
        }
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID)
        else { return report(false) }
        NSWorkspace.shared.openApplication(at: url, configuration: .init()) { _, error in
            DispatchQueue.main.async { self.report(error == nil) }
        }
    }

    private func report(_ ok: Bool) {
        webView.evaluateJavaScript("window.claudeRestarted(\(ok))", completionHandler: nil)
    }

    private func removeSelf() {
        // Trash, not delete: recoverable, and needs no admin rights because
        // the installer gives the bundle to the member.
        NSWorkspace.shared.recycle([Bundle.main.bundleURL]) { _, error in
            DispatchQueue.main.async {
                if error != nil {
                    let alert = NSAlert()
                    alert.messageText = "Setup is finished"
                    alert.informativeText =
                        "Drag “Telescope Net Setup” from Applications to the Trash."
                    alert.runModal()
                }
                NSApp.terminate(nil)
            }
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
