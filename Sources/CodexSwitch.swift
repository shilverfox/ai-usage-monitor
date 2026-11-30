import Foundation
import SwiftUI

// MARK: - 数据模型
//
// 由 scripts/codex_account.py 读写。槽位 = 每个账号一份 ~/.codex/auth.json 快照，
// 切换＝把目标槽位原子替换回 ~/.codex/auth.json。脚本侧负责回写当前槽位、
// 加锁、校验与失败回滚，App 侧只做展示与触发。

struct CodexSlotIdentity: Codable, Equatable {
    var accountId: String
    var email: String?
    var plan: String?
    var userId: String?
    var idTokenExp: Int?
    var lastRefresh: String?
}

struct CodexSlot: Codable, Identifiable, Equatable {
    var accountId: String
    var email: String?
    var plan: String?
    var savedAt: String?
    var lastRefresh: String?
    var idTokenExp: Int?
    var isCurrent: Bool
    var path: String?

    var id: String { accountId }

    /// 脱敏邮箱，沿用账号卡的显示口径
    var label: String { maskEmail(email) ?? shortAccountId(accountId) }

    var savedDate: Date? {
        guard let s = savedAt else { return nil }
        return SubDate.parseTimestamp(s)
    }

    /// access_token 是否已过期。纯本地判断，不发网络请求
    /// （主动探测会消耗并轮换 refresh_token，有把好号测坏的风险）
    var isExpired: Bool {
        guard let e = idTokenExp else { return false }
        return Double(e) < Date().timeIntervalSince1970
    }

    var expiryLabel: String? {
        guard let e = idTokenExp else { return nil }
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return f.string(from: Date(timeIntervalSince1970: Double(e)))
    }
}

struct CodexReloginAccount: Codable {
    var accountId: String?
    var email: String?
    var plan: String?
    var path: String?
    var savedAt: String?
}

struct CodexReloginResult: Codable {
    var ok: Bool?
    var code: String?
    var error: String?
    var authUrl: String?
    var account: CodexReloginAccount?
}

struct CodexSlotsPayload: Codable {
    var ok: Bool?
    var codexHome: String?
    var current: CodexSlotIdentity?
    var slots: [CodexSlot]?
    var needsLogin: Bool?
}

struct CodexSwitchResult: Codable {
    var ok: Bool?
    var noop: Bool?
    var error: String?
    var switchedTo: CodexSlot?
    var verified: Bool?
    var launched: Bool?
    var restarted: Bool?
    var rolledBack: Bool?
}

// MARK: - Store

@MainActor
final class CodexSwitchStore: ObservableObject {
    @Published private(set) var slots: [CodexSlot] = []
    @Published private(set) var currentId: String?
    @Published private(set) var currentEmail: String?
    @Published private(set) var switching = false
    @Published private(set) var busyLabel: String?
    @Published var lastError: String?
    @Published private(set) var toast: String?
    /// 非致命警告：账号切成功了，但 Codex 没起来（事实与预期不符，不谎报成成功）
    @Published private(set) var warning: String?

    /// 自动回写快照进行中（防止 reload → save → reload 递归）
    private var autoSyncing = false

    /// 脚本位置：优先 app bundle（build.sh 拷进去），否则退回源码仓库
    private var scriptPath: String? {
        if let bundled = Bundle.main.path(forResource: "codex_account", ofType: "py") {
            return bundled
        }
        let repo = NSHomeDirectory() + "/workshop/ai/Claude/UsageMonitor/scripts/codex_account.py"
        return FileManager.default.fileExists(atPath: repo) ? repo : nil
    }

    var available: Bool { scriptPath != nil }

    init() {
        reload()
    }

    // MARK: 读取

    func reload() {
        run(["list", "--json"], markBusy: false) { payload, err in
            guard let data = payload,
                  let decoded = try? JSONDecoder().decode(CodexSlotsPayload.self, from: data) else {
                if let err { self.lastError = err }
                return
            }
            self.slots = decoded.slots ?? []
            self.currentId = decoded.current?.accountId
            self.currentEmail = decoded.current?.email
            self.lastError = nil
            self.autoSyncCurrent(decoded)
        }
    }

    /// 自动维护快照，不需要用户点按钮。
    ///
    /// 为什么必须自动：refresh_token 是一次性、用后轮换的。槽位里若留着旧值，
    /// 下次切过去会被服务端判为 refresh_token_reused，把整条链撤销（A 号就是这样废的）。
    /// 所以只要 auth.json 的 last_refresh 与槽位记录不一致，就静默回写。
    /// 只写 ~/.config/usagemonitor/codex-accounts/，不碰 auth.json。
    private func autoSyncCurrent(_ p: CodexSlotsPayload) {
        guard let cur = p.current, !autoSyncing, !switching else { return }
        let slot = (p.slots ?? []).first { $0.accountId == cur.accountId }
        let isNew = (slot == nil)
        let stale: Bool = {
            guard let slot else { return true }
            guard let a = cur.lastRefresh, let b = slot.lastRefresh else { return false }
            return a != b
        }()
        guard stale else { return }

        autoSyncing = true
        run(["save", "--json"], markBusy: false) { _, err in
            self.autoSyncing = false
            guard err == nil else { return }        // 自动同步失败不打扰用户，下次刷新再试
            if isNew { self.flash("已自动记录账号：\(cur.email ?? cur.accountId)") }
            self.reload()                            // 回写后 lastRefresh 一致，不会再次触发
        }
    }

    // MARK: 切换

    /// ref 用 accountId；脚本支持前缀/邮箱/序号，这里传全 ID 最稳
    func switchTo(_ slot: CodexSlot) {
        guard !switching, !slot.isCurrent else { return }
        run(["switch", slot.accountId, "--json"], markBusy: true, label: "切换中") { data, err in
            if let err {
                // 7 = 切完启动 Codex 后文件又被改回旧号（极少数时序）
                self.lastError = (err == "退出码 7")
                    ? "切换后 Codex 又把账号改回去了，请再点一次"
                    : err
                return
            }
            guard let data else { return }
            let res = try? JSONDecoder().decode(CodexSwitchResult.self, from: data)
            if let e = res?.error {
                self.lastError = e
                return
            }
            self.lastError = nil
            let to = res?.switchedTo?.email ?? slot.email ?? slot.label
            // 关键：open 返回 0 不等于进程起来了（实测踩过：文件换对了但 Codex 没启动）。
            // 只有 launched == false 时如实告警，不报「已重启」。
            if res?.launched == false {
                self.warn("账号已切到 \(to)，但 Codex 没有启动起来。点「打开 Codex」补上")
            } else {
                self.flash("已切换到 \(to)，Codex 已重启")
            }
            self.reload()
        }
    }

    // MARK: 重新登录

    /// 在独立目录里重新授权该账号：不碰 ~/.codex，当前登录的号完全不受影响。
    /// 脚本会等他在浏览器里授权（默认最长 180 秒）。
    func relogin(_ slot: CodexSlot) {
        guard !switching else { return }
        run(["relogin", slot.accountId, "--email", slot.email ?? "", "--json"],
            markBusy: true, label: "等待浏览器授权") { _, err in
            if let err {
                self.lastError = err
                return
            }
            self.lastError = nil
            let who = slot.email ?? slot.label
            self.flash("已重新登录 \(who)，现在可以切换了")
            self.reload()
        }
    }

    /// 只打开 Codex，不退、不换文件（切换后没起来的补救动作）
    func openCodexApp() {
        guard !switching else { return }
        lastError = nil
        warning = nil
        DispatchQueue.global(qos: .userInitiated).async {
            let ok = Self.launchAndVerify()
            DispatchQueue.main.async {
                if ok {
                    self.flash("已打开 Codex")
                    self.reload()
                } else {
                    self.warn("Codex 还是没起来，手动打开一次 /Applications/ChatGPT.app 试试")
                }
            }
        }
    }

    /// 用「进程真的出现」判定启动成功：open 返回 0 不代表起来了
    nonisolated private static func launchAndVerify() -> Bool {
        if codexRunning() { return true }
        let attempts: [[String]] = [
            ["-b", "com.openai.codex"],
            ["-a", "/Applications/ChatGPT.app"],
            ["-n", "-b", "com.openai.codex"],   // 强制开新实例，绕过 LaunchServices 的陈旧注册
        ]
        for args in attempts {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
            p.arguments = args
            p.standardOutput = Pipe()
            p.standardError = Pipe()
            if (try? p.run()) != nil { p.waitUntilExit() }
            if waitCodex(seconds: 6) { return true }
        }
        return false
    }

    /// 主进程（不是 helper）是否在跑
    nonisolated private static func codexRunning() -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        p.arguments = ["-f", "ChatGPT.app/Contents/MacOS/ChatGPT"]
        p.standardOutput = Pipe()
        p.standardError = Pipe()
        guard (try? p.run()) != nil else { return false }
        p.waitUntilExit()
        return p.terminationStatus == 0
    }

    nonisolated private static func waitCodex(seconds: Double) -> Bool {
        let deadline = Date().addingTimeInterval(seconds)
        while Date() < deadline {
            if codexRunning() { return true }
            Thread.sleep(forTimeInterval: 0.3)
        }
        return false
    }

    // MARK: 内部

    private func flash(_ msg: String) {
        warning = nil
        toast = msg
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak self] in
            if self?.toast == msg { self?.toast = nil }
        }
    }

    /// 橙色提示，停留更久（需要用户动手，不能 4 秒就消失）
    private func warn(_ msg: String) {
        toast = nil
        warning = msg
        DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in
            if self?.warning == msg { self?.warning = nil }
        }
    }

    private func run(_ args: [String], markBusy: Bool, label: String? = nil,
                     done: @escaping @MainActor (Data?, String?) -> Void) {
        guard let script = scriptPath else {
            lastError = "找不到切换脚本（scripts/codex_account.py）"
            return
        }
        if markBusy { switching = true; busyLabel = label; warning = nil }
        DispatchQueue.global(qos: .userInitiated).async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = [script] + args
            let out = Pipe(), errPipe = Pipe()
            p.standardOutput = out
            p.standardError = errPipe
            var data = Data()
            var errText = ""
            do {
                try p.run()
                data = out.fileHandleForReading.readDataToEndOfFile()
                let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                errText = String(data: errData, encoding: .utf8)?
                    .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                p.waitUntilExit()
            } catch {
                errText = error.localizedDescription
            }
            // 脚本把错误写 stderr 且退出码非 0；--json 模式下 stderr 也可能是 JSON
            let failed = p.terminationStatus != 0
            var parsedErr: String? = failed ? (errText.isEmpty ? "退出码 \(p.terminationStatus)" : errText) : nil
            if failed, let d = errText.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
               let msg = obj["error"] as? String {
                parsedErr = msg
            }
            let payload = failed ? nil : data
            DispatchQueue.main.async {
                if markBusy { self.switching = false; self.busyLabel = nil }
                done(payload, parsedErr)
            }
        }
    }
}
