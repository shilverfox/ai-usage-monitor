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
        }
    }

    /// 把当前登录的账号存成槽位（第一次用、或手动登录后刷新快照时调）
    func snapshotCurrent() {
        run(["save", "--json"], markBusy: true, label: "保存快照") { data, err in
            if let err { self.lastError = err; return }
            self.lastError = nil
            self.flash("已保存当前账号快照")
            self.reload()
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
            self.flash("已切换到 \(to)，Codex 已重启")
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

    /// 切完重启桌面 App（Codex 是否热读 auth.json 未经验证，重启最稳）
    func restartCodexApp() {
        DispatchQueue.global(qos: .userInitiated).async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            p.arguments = ["-e", "quit app id \"com.openai.codex\""]
            try? p.run()
            p.waitUntilExit()
            Thread.sleep(forTimeInterval: 0.8)
            let open = Process()
            open.executableURL = URL(fileURLWithPath: "/usr/bin/open")
            open.arguments = ["-b", "com.openai.codex"]
            try? open.run()
            open.waitUntilExit()
        }
    }

    // MARK: 内部

    private func flash(_ msg: String) {
        toast = msg
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak self] in
            if self?.toast == msg { self?.toast = nil }
        }
    }

    private func run(_ args: [String], markBusy: Bool, label: String? = nil,
                     done: @escaping @MainActor (Data?, String?) -> Void) {
        guard let script = scriptPath else {
            lastError = "找不到切换脚本（scripts/codex_account.py）"
            return
        }
        if markBusy { switching = true; busyLabel = label }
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
