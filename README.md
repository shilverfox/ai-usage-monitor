# UsageMonitor

macOS 菜单栏常驻的 AI 编码助手用量监控：一屏看到 Claude Code 与 Codex 各自的额度、重置时刻，以及**按账号分开**的余量。

纯本地运行，无遥测、无上传。唯一的网络请求是向 Anthropic 官方 `api.anthropic.com/api/oauth/usage` 查 Claude 额度。

![面板](docs/screenshot.png)

## 它回答三个问题

同时用 Claude Code 和 Codex、还各有多个账号时，真正要紧的只有三件事：

1. **现在还能不能跑** —— 5 小时窗口还剩多少
2. **什么时候回满** —— 重置时刻 + 倒计时
3. **哪个账号还有余量** —— 多账号横向对比，不用切过去看

## 两个值得记下来的实现结论

### 1. Codex 多账号不能靠 `session_meta.creator_account_id` 归因

一开始的设计是按 rollout 文件里的 `creator_account_id` 分组，看起来天经地义。实测把这个假设推翻了：

> 某账号登录的 1 小时窗口内共产生 **246 条**额度观测，其中 **225 条写在另一个账号名下的旧会话文件里**。

原因：Codex 恢复旧会话时会继续往**原文件**追加记录，而 `rate_limits` 反映的永远是「观测发生那一刻登录的账号」，不是「这个文件属于谁」。

所以正确做法是维护一份登录时间线——监听 `~/.codex/auth.json` 的 mtime 变化，解析其中的 id_token 拿到 `account_id / email / plan`，按**观测时刻**归因；文件里的账号字段只能做交叉校验。

这一点靠读代码或读文档都发现不了，只有真的在两个账号之间切换过一次才看得见。

### 2. 窗口过期不等于 0%

额度窗口（`resets_at`）过去之后，真实剩余量是「**未知**」，不是 0%。

早期实现直接返回 `0`，配上「已重置」文案，界面看起来就像额度刚刚回满——你会据此放心开一个大任务，然后撞上 429。最讽刺的是它出错的方向恰好指向「可以放心用」。

现在过期状态返回 `nil`：进度条画成灰条、副标题写「窗口已重置，等待新数据」，菜单栏显示 `–%` 而不是 `0%`。宁可说「不知道」，不给一个看着舒服的错数。

## 数据来源

| 数据 | 来源 | 是否需要网络 |
|---|---|---|
| Claude 额度 | 钥匙串 `Claude Code-credentials` → `/api/oauth/usage` | 是（仅 Anthropic） |
| Codex 额度 | `~/.codex/sessions/**/*.jsonl` 的 `token_count.rate_limits` | 否 |
| Token 用量 | 两侧本地日志逐条增量 | 否 |
| 账号身份 | `~/.claude.json` 的 `oauthAccount`；`~/.codex/auth.json` 的 id_token 声明 | 否 |

Codex 侧**不走 API、只读日志**，因此额度新鲜度取决于最后一次运行 `codex` 的时间——界面上会标注「观测于 X 前」。这是刻意的取舍：不替你发请求，就不会有额外限流风险。

## 多账号快速切换（Codex）

Codex 只有一个 `~/.codex/auth.json`，换账号＝覆盖这个文件。每次走「登出 + 浏览器授权」要 2–3 分钟，
`scripts/codex_account.py` 把它变成一次文件替换：每个账号的 `auth.json` 存成快照放在
`~/.config/usagemonitor/codex-accounts/`（目录 0700、文件 0600）。

```bash
python3 scripts/codex_account.py list             # 当前账号 + 所有快照
python3 scripts/codex_account.py save             # 把当前登录存成快照
python3 scripts/codex_account.py switch 32688856  # 切过去（自动退/起 Codex，约 5 秒）
python3 scripts/codex_account.py restart          # 只重启 Codex
```

面板里每个非当前账号行右侧有「切换到 xxx」，卡片底部没有按钮——**快照全自动维护**：
面板每次刷新都会比对 `auth.json` 的 `last_refresh` 与槽位记录，不一致就静默回写，没有该账号的槽位就自动新建。
（只写 `~/.config/usagemonitor/codex-accounts/`，不碰 `auth.json`。这样能避免槽位里留着被轮换掉的
旧 `refresh_token`——切过去会触发 `refresh_token_reused`，把整条链撤销。）

切换后若 Codex 没能自动起来，面板会在橙色告警行右侧就地出现「打开 Codex」补救按钮（平时不占位）。
（面板不提供「只重启 Codex」：它和在 Codex 里退出再打开等价，且无法校验；需要时用
`python3 scripts/codex_account.py restart`。）

### 为什么必须重启 App

实测（2026-11-30）：Codex 只在**启动时**读 `auth.json`，运行期间不热读；反过来它的 `app-server`
在内存里持有当前账号，会周期性把这份账号**写回** `auth.json`。所以只要它活着，换进去的文件
一分钟内就被覆盖回去——面板显示新账号、Codex 里还是旧账号。唯一可行的顺序是：

```
退出 Codex → 等主进程真的消失 → 回写当前快照 → 原子替换 → 校验 → 启动 Codex
```

`switch` 默认就走这个顺序（`--no-restart` 仅供调试，会被 App 写回）。App 退不掉时脚本以
退出码 6 中止，**不会**留下半个切换。

### 三条必须守住的约束

1. **切走前先把当前 auth.json 回写进它自己的快照。** OpenAI 的 `refresh_token` 单次使用、
   用后轮换，复用旧值会返回 `refresh_token_reused`，整条 token 链作废、只能重新授权。
   账号不活跃时不会轮换，所以「离开那一刻回写」就够了。
2. **快照的 `access_token` 过期要先续期再切，不能拿旧快照硬切。** 2026-11-30 真实踩过：
   某号的快照存于 15:37，但该号在 15:41 才登出，中间 token 已轮换；把旧快照装回去触发刷新，
   服务端判定「复用旧 token」→ 整链撤销、该号必须重登。
   脚本现在的做法是**切换前主动续期**：用目标快照的 `refresh_token` 换一枚新 `access_token`，
   成功就立刻写回快照再切（这样即使快照放了几小时也不会失效）；换失败（会话已被撤销）就中止，
   **一个字节都不动**，并提示该号需要重新登录。`--force` 可跳过续期强行切换，仅供排障。
3. **不要在同一个 `CODEX_HOME` 里并行两个账号。** 那是同一份 auth.json，会互相覆盖。

### 快照失效了怎么办

面板的「账号切换」区块里，每个账号右侧都有「**重新登录**」。点它会在独立目录
`~/.config/usagemonitor/codex-relogin/<账号ID>` 里跑一次 `codex login`：

- **不碰 `~/.codex`**，当前正在用的账号完全不受影响
- 浏览器授权完成后自动校验身份；登成了别的号会拒绝写入并提示重试
- 成功即写入槽位、删掉临时目录，按钮当场可用

⚠️ 为什么不能在 Codex 里「退出登录」再登：登出会让**服务端撤销该账号的 session**
（实测 `refresh_token_invalidated`：「Your session has ended」），等于拿一个号换另一个号，
越换越少。这条是 2026-11-30 两个号先后失效的直接原因。

状态点的含义（只看本地 `id_token` 过期时间，**不发网络请求**，避免探测本身消耗 token）：

| 点 | 含义 | 要不要处理 |
|---|---|---|
| 🟢 有效至 HH:MM | access_token 还有效 | 不用 |
| 🟡 待续期 | access_token 过期，但切换时脚本会自动续 | 不用 |
| 🔴 报错「会话已结束」 | refresh_token 也被撤销 | 点「重新登录」 |

命令行等价物（平时不需要）：

```bash
python3 scripts/codex_account.py relogin <账号ID>          # 独立目录重新授权
python3 scripts/codex_account.py relogin <账号ID> --json   # 机器可读结果
```


Codex 侧并发是安全的：它的 `persist_tokens` 写回前会比对账号与 token，不符报
`Account credentials changed during refresh.`，不会在刷新过程中把刚换进去的文件冲掉。

顺带一条隔离手段：`CODEX_HOME` 会重定向整个家目录（认证、配置、会话），
`CODEX_HOME=/tmp/x codex login status` → `Not logged in` 可验证。想要两个账号**同时在线**，
就让桌面端用默认 `~/.codex`、终端用 `CODEX_HOME=~/.codex-b`，两边互不干扰。

## 构建

要求 macOS 14+、Xcode 命令行工具。**零第三方依赖**，不需要 Xcode 工程或 SwiftPM：

```bash
./build.sh                 # 编译并打包成 build/UsageMonitor.app
open build/UsageMonitor.app
```

签名方式为 ad-hoc（`codesign --sign -`），首次打开需在「系统设置 → 隐私与安全性」放行一次。

菜单栏应用，`LSUIElement=true`，不占 Dock。

## 界面

- 卡片支持**抽屉式折叠**，状态持久化到 UserDefaults，下次打开保持
- 折叠后头部仍显示摘要（`5h 47% · 本周 94%`），异常状态不会被折叠藏起来
- 每张卡片可展开看近 24 小时柱状图、近 7 天按模型拆分

## 已知限制

- **冷启动首次扫描约 20-25 秒**（要回读 8 天日志），之后走增量
- 历史账号的额度停留在**最后一次观测**，不切换回去就不会更新——这是日志式数据源的固有限制，界面上有明确标注
- 菜单栏只显示当前账号的百分比；多账号对比需要点开面板
- 仅在 Apple Silicon + macOS 14 上验证过

## 许可

MIT
