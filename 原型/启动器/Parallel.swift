import OSLog
import AppKit
import WebKit
import UniformTypeIdentifiers

struct BoardAddress {
    let start: URL
    let root: URL

    init?(_ line: String) {
        let prefix = "在浏览器打开 "
        let text = line.hasPrefix(prefix) ? String(line.dropFirst(prefix.count)) : line
        guard let address = URL(string: text), let port = address.port, (1024...65535).contains(port),
              let token = address.fragment, token.utf8.count == 43,
              token.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0)
                                      || (48...57).contains($0) || $0 == 45 || $0 == 95 }),
              let root = URL(string: "http://127.0.0.1:\(port)/"),
              text == root.absoluteString + "#" + token else { return nil }
        self.start = address
        self.root = root
    }

    func allows(_ url: URL?) -> Bool {
        url == start || url == root
    }
}

private func readAddress(from output: FileHandle) -> BoardAddress? {
    // FileHandle.read(upToCount:) 在 macOS 上可能等到管道填满或关闭。
    var line = [UInt8]()
    var chunk = [UInt8](repeating: 0, count: 512)
    while line.count < chunk.count {
        let n = Darwin.read(output.fileDescriptor, &chunk, 512 - line.count)
        if n < 0 && errno == EINTR { continue }
        guard n > 0 else { return nil }
        line.append(contentsOf: chunk.prefix(n))
        if let end = line.firstIndex(of: 10), let text = String(bytes: line[..<end], encoding: .utf8) {
            return BoardAddress(text)
        }
    }
    return nil
}

private final class LocalService {
    let process = Process()
    private let lifetime = Pipe()
    private let finished = DispatchSemaphore(value: 0)

    init(directory: URL, ready: @escaping @MainActor @Sendable (Process, BoardAddress?) -> Void,
         exited: @escaping @MainActor @Sendable (Process) -> Void) throws {
        let output = Pipe()
        var env = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "zh_CN.UTF-8",
                   "HOME": FileManager.default.homeDirectoryForCurrentUser.path]
        if let home = ProcessInfo.processInfo.environment["CODEX_HOME"], home.hasPrefix("/") {
            env["CODEX_HOME"] = home
        }
        process.environment = env
        process.currentDirectoryURL = directory
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", "-E", "-s", "-S", directory.appendingPathComponent("server.py").path,
                             "--no-browser", "--watch-stdin"]
        // 服务只读此管道。即使应用被强制退出，系统也会关闭独占写端。
        process.standardInput = lifetime
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.terminationHandler = { [finished] child in
            finished.signal()
            DispatchQueue.main.async { exited(child) }
        }
        try process.run()
        DispatchQueue.global(qos: .userInitiated).async { [process] in
            let address = readAddress(from: output.fileHandleForReading)
            DispatchQueue.main.async { ready(process, address) }
        }
    }

    func stop() {
        try? lifetime.fileHandleForWriting.close()
        if process.isRunning, finished.wait(timeout: .now() + .milliseconds(700)) == .timedOut,
           process.isRunning { process.terminate() }
    }
}

@MainActor
final class Parallel: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private let runningVersion: String = {
        guard let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String,
              version.wholeMatch(of: /[0-9]+(?:\.[0-9]+){0,2}/) != nil else { return "" }
        return version
    }()
    private let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1312, height: 822),
                                  styleMask: [.titled, .closable, .resizable, .miniaturizable],
                                  backing: .buffered, defer: true)
    private var service: LocalService?
    private var startupTimeout: Timer?
    private var address: BoardAddress?
    private var board: WKWebView?
    private var reportedOcclusion: Bool?

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMenus()
        window.title = "Parallel"
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.isRestorable = false
        window.contentMinSize = NSSize(width: 380, height: 470)
        if let screen = NSScreen.main?.visibleFrame {
            window.setContentSize(NSSize(width: min(screen.width - 40, 1312),
                                         height: min(screen.height - 66, 822)))
        }
        window.center()
        window.setFrameAutosaveName("ParallelMainWindow")
        if NSApp.isActive { window.makeKeyAndOrderFront(nil) }
        start()
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        if !window.isVisible { focusWindow() }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if sender.isActive && !sender.isHidden { focusWindow() }
        return false
    }

    private func focusWindow() {
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
    }

    // WebKit 的 visibilitychange 可能晚于最小化动画。并排使用其他应用时仍保持刷新。
    private func reportVisibility(willHide: Bool = false) {
        guard let board, address?.allows(board.url) == true else { return }
        let hidden = willHide || NSApp.isHidden || window.isMiniaturized || !window.isVisible
            || !window.occlusionState.contains(.visible)
        guard reportedOcclusion != hidden else { return }
        reportedOcclusion = hidden
        board.evaluateJavaScript(hidden ? "window.parallelOccluded?.(true)" : "window.parallelOccluded?.(false)",
                                 completionHandler: nil)
    }

    func windowWillMiniaturize(_ notification: Notification) { reportVisibility(willHide: true) }
    func applicationWillHide(_ notification: Notification) { reportVisibility(willHide: true) }
    func windowDidDeminiaturize(_ notification: Notification) { reportVisibility() }
    func applicationDidUnhide(_ notification: Notification) { reportVisibility() }
    func windowDidChangeOcclusionState(_ notification: Notification) { reportVisibility() }

    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        window.delegate = nil
        disconnect()
    }

    @objc private func start() {
        guard let folder = Bundle.main.resourceURL,
              ["任务看板.html", "本机联动/server.py", "本机联动/codex_meta.py", "本机联动/progress.py",
               "本机联动/desktop_seen.py", "本机联动/work.py", "本机联动/appserver.py",
               "本机联动/remote.py", "本机联动/remote_names.py", "本机联动/remote_signals.py",
               "本机联动/numbering.py", "本机联动/number_service.py", "自动同步/parallel-board/scripts/digest.py"]
                .allSatisfy({ FileManager.default.isReadableFile(atPath: folder.appendingPathComponent($0).path) }) else {
            return failure("应用资源不完整", "请重新构建或复制完整的 Parallel.app。")
        }
        let loading = NSTextField(labelWithString: "正在连接本机看板…")
        loading.alignment = .center
        loading.textColor = .secondaryLabelColor
        let background = NSView()
        background.addSubview(loading)
        loading.translatesAutoresizingMaskIntoConstraints = false
        loading.centerXAnchor.constraint(equalTo: background.centerXAnchor).isActive = true
        loading.centerYAnchor.constraint(equalTo: background.centerYAnchor).isActive = true
        window.contentView = background
        do {
            let service = try LocalService(directory: folder.appendingPathComponent("本机联动"),
                                           ready: { [weak self] child, address in
                guard let self, self.service?.process === child else { return }
                guard let address else {
                    return self.failure("无法连接本机服务", "启动时没有收到有效的本机地址，请重试。")
                }
                self.show(address)
            }, exited: { [weak self] child in
                guard let self, self.service?.process === child else { return }
                if self.address != nil, child.terminationReason == .exit, child.terminationStatus == 0 {
                    NSApp.terminate(nil)
                } else {
                    self.failure("本机服务意外停止", "请重试。若仍失败，请检查系统 Python 3 是否可用。")
                }
            })
            self.service = service
            startupTimeout = Timer.scheduledTimer(timeInterval: 10, target: self,
                                                  selector: #selector(timedOut(_:)), userInfo: nil, repeats: false)
        } catch {
            failure("无法启动本机服务", "请确认系统 Python 3 可用。")
        }
    }

    @objc private func timedOut(_ timer: Timer) {
        guard timer === startupTimeout else { return }
        failure("本机服务启动超时", "等待本机地址超过 10 秒，请重新启动服务。")
    }

    private func cancelTimeout() {
        startupTimeout?.invalidate()
        startupTimeout = nil
    }

    private func disconnect() {
        cancelTimeout()
        service?.stop()
        service = nil
        address = nil
        board?.navigationDelegate = nil
        board?.uiDelegate = nil
        board?.stopLoading()
        board = nil
        window.contentView = nil
    }

    private func failure(_ reason: String, _ detail: String = "请重新连接本机服务。") {
        disconnect()
        let title = NSTextField(labelWithString: reason)
        title.font = .systemFont(ofSize: 18, weight: .semibold)
        let explanation = NSTextField(wrappingLabelWithString: detail)
        explanation.textColor = .secondaryLabelColor
        explanation.alignment = .center
        explanation.preferredMaxLayoutWidth = 320
        let retry = NSButton(title: "重试", target: self, action: #selector(start))
        retry.keyEquivalent = "\r"
        let exit = NSButton(title: "退出", target: NSApp, action: #selector(NSApplication.terminate(_:)))
        let row = NSStackView(views: [exit, retry])
        let stack = NSStackView(views: [title, explanation, row])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        let pane = NSView()
        pane.addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        stack.centerXAnchor.constraint(equalTo: pane.centerXAnchor).isActive = true
        stack.centerYAnchor.constraint(equalTo: pane.centerYAnchor).isActive = true
        window.contentView = pane
    }

    private func show(_ address: BoardAddress) {
        cancelTimeout()
        self.address = address
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        config.userContentController.addUserScript(WKUserScript(
            source: "window.parallelVersion = '\(runningVersion)';",
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let view = WKWebView(frame: .zero, configuration: config)
        view.underPageBackgroundColor = .windowBackgroundColor
        view.allowsLinkPreview = false
        view.navigationDelegate = self
        view.uiDelegate = self
        let zoom = UserDefaults.standard.double(forKey: "TextZoom")
        if (0.7...1.8).contains(zoom) { view.pageZoom = zoom }
        board = view
        window.contentView = view
        window.makeFirstResponder(view)
        view.load(URLRequest(url: address.start))
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard webView === board else { return }
        reportedOcclusion = nil
        reportVisibility()
        if ProcessInfo.processInfo.arguments.contains("--check-launch") {
            // 诊断只输出运行版本和渲染状态，不包含项目、会话或连接地址。
            let test = """
            const ready = () => document.querySelector('#sync .connection.live');
            if (!ready() && document.querySelector('#warning')?.hidden) {
              await new Promise(resolve=>{
                const observer=new MutationObserver(()=>{
                  if(ready()||!document.querySelector('#warning')?.hidden){
                    observer.disconnect();resolve();
                  }
                });
                observer.observe(document.body,{childList:true,subtree:true,attributes:true});
              });
            }
            const badge = [...document.querySelectorAll('.edition')].find(el => {
              const r = el.getBoundingClientRect();
              return r.width && r.height && r.left >= 0 && r.right <= innerWidth &&
                r.top >= 0 && r.bottom <= innerHeight && getComputedStyle(el).visibility === 'visible';
            });
            if (!version || badge?.innerText !== 'v' + version) return 'version';
            const personal = document.querySelector('#nav [data-key="mine"]') &&
              document.querySelector('.top [data-do="new"]:enabled');
            const content = document.querySelector('#surface [data-project] .realOpen, #surface .board');
            const sources = document.querySelector('#nav [data-key="remote-codex"]') &&
              document.querySelector('#nav [data-key="local-codex"]');
            return ready() && personal && content && sources ? 'ready' : 'empty';
            """
            webView.callAsyncJavaScript(test, arguments: ["version": runningVersion], in: nil, in: .page) { [runningVersion] result in
                let log = Logger(subsystem: "local.parallel.codexboard", category: "launch")
                if case .success(let state) = result, state as? String == "ready" {
                    log.notice("Displayed app version \(runningVersion, privacy: .public)")
                    log.notice("Board content ready")
                } else if case .success(let state) = result, state as? String == "version" {
                    log.notice("Missing or incorrect app version")
                } else {
                    log.notice("Board content or personal task controls unavailable")
                }
            }
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
        let allowed = webView === board && action.targetFrame?.isMainFrame == true
            && action.request.httpMethod == "GET" && !action.shouldPerformDownload
            && address?.allows(action.request.url) == true
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationResponsePolicy) -> Void) {
        let allowed = webView === board && response.isForMainFrame
            && address?.allows(response.response.url) == true
            && (response.response as? HTTPURLResponse)?.statusCode == 200
            && response.response.mimeType == "text/html"
        decisionHandler(allowed ? .allow : .cancel)
        if !allowed && webView === board { failure("未能加载本机看板。") }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        if webView === board && (error as NSError).code != NSURLErrorCancelled {
            failure("无法连接到本机看板。")
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        self.webView(webView, didFailProvisionalNavigation: navigation, withError: error)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if webView === board { failure("看板窗口已断开。") }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor @Sendable ([URL]?) -> Void) {
        guard webView === board, frame.isMainFrame, address?.allows(webView.url) == true else {
            completionHandler(nil)
            return
        }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = [.json, UTType(filenameExtension: "jsonl") ?? .plainText]
        panel.beginSheetModal(for: window) { result in
            completionHandler(result == .OK ? panel.urls : nil)
        }
    }

    @objc private func changeZoom(_ sender: NSMenuItem) {
        guard let board else { return }
        let value = sender.tag == 0 ? 1 : board.pageZoom + Double(sender.tag) / 10
        board.pageZoom = max(0.7, min(1.8, value))
        UserDefaults.standard.set(board.pageZoom, forKey: "TextZoom")
    }

    private func installMenus() {
        let main = NSMenu()
        func menu(_ name: String) -> NSMenu {
            let sub = NSMenu(title: name)
            main.addItem(withTitle: name, action: nil, keyEquivalent: "").submenu = sub
            return sub
        }
        let app = menu("Parallel")
        app.addItem(withTitle: "隐藏 Parallel", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(.separator())
        app.addItem(withTitle: "退出 Parallel", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = menu("编辑")
        for (title, key, action) in [("撤销","z","undo:"), ("重做","Z","redo:"), ("剪切","x","cut:"),
                                     ("复制","c","copy:"), ("粘贴","v","paste:"), ("全选","a","selectAll:")] {
            edit.addItem(withTitle: title, action: NSSelectorFromString(action), keyEquivalent: key)
        }
        let view = menu("显示")
        for (title, key, amount) in [("放大","=",1), ("缩小","-",-1), ("实际大小","0",0)] {
            let item = view.addItem(withTitle: title, action: #selector(changeZoom(_:)), keyEquivalent: key)
            item.tag = amount
            item.target = self
        }
        let windows = menu("窗口")
        windows.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = windows
        NSApp.mainMenu = main
    }
}
