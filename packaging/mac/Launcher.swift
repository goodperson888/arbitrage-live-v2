import AppKit

final class Launcher: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var window: NSWindow!
    private let title = NSTextField(labelWithString: "正在启动…")
    private let detail = NSTextField(wrappingLabelWithString: "")
    private let openButton = NSButton(title: "打开控制台", target: nil, action: nil)
    private var task: Process?
    private var input: Pipe?
    private var url: URL?
    private var quitting = false
    private var issue: String?
    private let checking = CommandLine.arguments.contains("--verify-offline")

    func applicationDidFinishLaunching(_ notification: Notification) {
        signal(SIGPIPE, SIG_IGN)
        let menu = NSMenu()
        let item = menu.addItem(withTitle: "Arbitrage Live", action: nil, keyEquivalent: "")
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出 Arbitrage Live", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.submenu = appMenu
        NSApp.mainMenu = menu
        window = NSWindow(contentRect: NSRect(x:0,y:0,width:488,height:250),styleMask:[.titled,.closable,.miniaturizable],backing:.buffered,defer:false)
        window.title = "Arbitrage Live V2  ·  客户版"
        window.delegate = self
        window.isReleasedWhenClosed = false
        let content = window.contentView!
        func place(_ view:NSView, _ x:Int, _ y:Int, _ w:Int, _ h:Int) {
            view.frame = NSRect(x:x,y:y,width:w,height:h)
            content.addSubview(view)
        }
        title.font = .systemFont(ofSize: 21,weight:.semibold)
        place(title,26,189,440,34)
        detail.textColor = .secondaryLabelColor
        detail.font = .systemFont(ofSize:14)
        place(detail,27,118,434,68)
        let hint = NSTextField(wrappingLabelWithString:"关闭网页不会停止交易。要停止程序，请点「停止并退出」。")
        hint.textColor = .secondaryLabelColor
        place(hint,27,74,434,36)
        openButton.target = self
        openButton.action = #selector(show)
        openButton.keyEquivalent = "\r"
        openButton.bezelStyle = .rounded
        openButton.controlSize = .large
        place(openButton,315,20,150,40)
        let quit = NSButton(title:"停止并退出",target:NSApp,action:#selector(NSApplication.terminate(_:)))
        quit.bezelStyle = .rounded
        place(quit,20,23,120,32)
        window.center()
        if !checking { window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps:true) }
        let center = NSWorkspace.shared.notificationCenter
        center.addObserver(self,selector:#selector(sleeping),name:NSWorkspace.willSleepNotification,object:nil)
        center.addObserver(self,selector:#selector(waking),name:NSWorkspace.didWakeNotification,object:nil)
        start()
    }

    @objc func sleeping() { send("S") }
    @objc func waking() {
        send("W")
        if url != nil && !quitting { detail.stringValue = "已从休眠唤醒。请重新核对校时、行情和账户，再手动开启实盘。" }
    }
    private func send(_ s:String) {
        try? input?.fileHandleForWriting.write(contentsOf:Data(s.utf8))
    }
    @objc func show() {
        if let address = url { NSWorkspace.shared.open(address) }
        else if task == nil { start() }
    }
    private func stop() {
        title.stringValue = "正在停止服务…"
        detail.stringValue = "正在等待程序保存状态并退出，请勿强制结束。"
        openButton.isEnabled = false
        try? input?.fileHandleForWriting.close()
        input = nil
    }
    private func start() {
        openButton.isEnabled = false
        openButton.title = "打开控制台"
        url = nil
        issue = nil
        title.stringValue = "正在启动…"
        detail.stringValue = "如有钥匙串提示，请确认是本应用后允许访问设备授权。"
        let process = Process(), events = Pipe(), commands = Pipe()
        task = process
        input = commands
        process.executableURL = Bundle.main.resourceURL!.appendingPathComponent("Host/AV2Host")
        process.arguments = checking ? ["--verify-offline"] : []
        process.environment = ProcessInfo.processInfo.environment.filter { !($0.key.hasPrefix("ARB_V2_") || $0.key.hasPrefix("PYTHON")) }
        process.standardOutput = events
        process.standardInput = commands
        process.standardError = FileHandle.nullDevice
        do { try process.run() } catch { failed(); return }
        DispatchQueue.global().async {
            var buffer = Data()
            while true {
                let data = events.fileHandleForReading.availableData
                if data.isEmpty { break }
                buffer.append(data)
                while let i = buffer.firstIndex(of:10) {
                    let line = String(decoding:buffer[..<i],as:UTF8.self)
                    buffer.removeSubrange(...i)
                    DispatchQueue.main.async { self.message(line) }
                }
            }
            process.waitUntilExit()
            DispatchQueue.main.async { self.finished(process.terminationStatus) }
        }
    }
    private func message(_ line:String) {
        if line.hasPrefix("AV2_ERROR:") { issue = line; return }
        let fields = line.split(separator:" ")
        guard line.hasPrefix("V2 console: "),fields.count >= 3,let address = URL(string:String(fields[2])),
              address.scheme == "http", address.host == "127.0.0.1", address.port != nil, !quitting else { return }
        url = address
        title.stringValue = "控制台已启动"
        detail.stringValue = "行情和校时会自动连接。首次使用请先激活，再核对账户与风控。自动交易需要在控制台手动开启，当前状态请查看控制台。"
        openButton.isEnabled = true
        if checking {
            print("READY " + address.absoluteString); fflush(stdout)
            sleeping(); waking()
            DispatchQueue.main.asyncAfter(deadline:.now()+0.8) { NSApp.terminate(nil) }
        } else { show() }
    }
    private func failed() {
        if checking { exit(1) }
        task = nil; input = nil; url = nil
        title.stringValue = "服务未运行"
        switch issue {
        case "AV2_ERROR:busy": detail.stringValue = "同一用户已有客户版正在运行。请切换到原窗口。"
        case "AV2_ERROR:vault": detail.stringValue = "无法读取设备授权。请登录原 Mac 用户，解锁钥匙串并允许访问。不要删除账本或设备文件。"
        default: detail.stringValue = "请确认应用完整并安装在本机，或联系提供方。再次启动前请核对未决订单。"
        }
        openButton.title = "重新启动"
        openButton.isEnabled = true
    }
    private func finished(_ code:Int32) {
        task = nil; input = nil
        if quitting {
            if checking && code != 0 { exit(1) }
            NSApp.terminate(nil)
        } else { failed() }
    }
    func windowShouldClose(_ sender:NSWindow) -> Bool { NSApp.terminate(nil); return false }
    func applicationShouldTerminate(_ sender:NSApplication) -> NSApplication.TerminateReply {
        guard task != nil else { return .terminateNow }
        quitting = true; stop()
        // Keep the main queue running until the child has finished its graceful shutdown.
        return .terminateCancel
    }
}
let app = NSApplication.shared
let delegate = Launcher()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
