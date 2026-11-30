#!/usr/bin/env python3
"""Codex 账号快照切换：把每个账号的 ~/.codex/auth.json 存成槽位，按需原子替换。

为什么需要它
------------
Codex 只有一个 ~/.codex/auth.json，换账号＝覆盖这个文件。每次手动「登出 + 浏览器授权」
既慢（2-3 分钟）又会在服务端留下新的登录事件。本脚本复用已有 token，切换只做文件替换。

refresh_token 是「单次使用、用后轮换」的
----------------------------------------
服务端在每次刷新时下发新的 refresh_token，旧的立即作废（复用会返回
refresh_token_reused → RefreshTokenFailure::Exhausted，整条 token 链作废、必须重登）。
所以有一条必须守住的不变量：

    切走之前，先把当前 auth.json 回写进它自己的槽位。

账号不活跃时不会发生轮换，因此「切走前回写」足以让每个槽位在离开时刻永远是最新的。

与 Codex 并发的安全性
--------------------
Codex 的 persist_tokens 有 CAS 守卫：写回前比对 refresh_token/access_token/账号，
不符则报 "Account credentials changed during refresh."，不会把我们刚换进去的文件冲掉。
本脚本仍会 best-effort 拿 auth.json.lock（拿不到就继续，原子替换本身是安全的）。

为什么必须先退 App 再换文件
----------------------------
Codex 的 app-server 在内存里持有当前账号，运行期间会周期性把它写回 auth.json；
它又只在启动时读 auth.json。所以「活着换文件」一分钟内就会被覆盖回去（实测反复复现）。
正确的切换只有一种顺序：

    退出 Codex → 等主进程真的消失 → 回写当前槽位 → 原子替换 → 校验 → 启动 Codex

switch 默认就走这个顺序；--no-restart 仅供调试。

用法
----
    codex_account.py list                 # 当前账号 + 所有槽位
    codex_account.py save                 # 把当前 auth.json 存进它自己的槽位
    codex_account.py switch <ref>         # 切到槽位（自动退/起 Codex）；ref 可为 ID 前缀/邮箱前缀/序号
    codex_account.py switch <ref> --json  # 机器可读结果
    codex_account.py restart              # 只重启 Codex
    codex_account.py relogin <账号ID>      # 在独立 home 重新登录该账号并写入槽位（不碰当前登录）
    codex_account.py status

退出码
------
    0 成功    2 无此槽位    3 校验失败已回滚    4 当前未登录
    5 目标槽位会话已失效（需重新登录）
    6 退 App 失败（未改动 auth.json）
    7 切换后启动 App 又被改回（账号不一致）
    8 找不到 codex 可执行文件
    9 登录超时/未完成
   10 登录的账号与目标不一致（未写入槽位）
"""

import argparse
import base64
import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
AUTH_PATH = os.path.join(CODEX_HOME, "auth.json")
# Codex CLI 自己用的 OAuth client_id（从 CodexCLI 二进制里取，实测有效）
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
LOCK_PATH = os.path.join(CODEX_HOME, "auth.json.lock")
SLOT_DIR = os.path.expanduser("~/.config/usagemonitor/codex-accounts")
BACKUP_KEEP = 3
APP_BUNDLE_ID = "com.openai.codex"

# 重新登录用的独立家目录根：每个账号一个子目录，登录完即删。
# 关键点：它必须与 ~/.codex 完全分离，否则「登录新号」会顶掉当前登录的号。
RELOGIN_ROOT = os.path.expanduser("~/.config/usagemonitor/codex-relogin")
CODEX_BIN_CANDIDATES = [
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
]


# ------------------------------------------------------------------ 基础

def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_private(path: str, data: Dict[str, Any]) -> None:
    """原子写入 + 0600。先写同目录临时文件再 rename，避免 Codex 读到半个文件。"""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = os.path.join(d, ".tmp-%d-%d" % (os.getpid(), int(time.time() * 1000)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _b64url(seg: str) -> bytes:
    import base64
    seg = seg.replace("-", "+").replace("_", "/")
    seg += "=" * (-len(seg) % 4)
    return base64.b64decode(seg)


def decode_id_token(token: str) -> Dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        return json.loads(_b64url(parts[1]))
    except Exception:
        return {}


def identity(auth: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """从 auth.json 的 id_token 里取身份。纯本地解析，不联网。"""
    if not auth:
        return None
    tokens = auth.get("tokens") or {}
    idt = tokens.get("id_token")
    if not idt:
        return None
    claims = decode_id_token(idt)
    if not claims:
        return None
    info = claims.get("https://api.openai.com/auth") or {}
    acc = info.get("chatgpt_account_id")
    if not acc:
        return None
    exp = claims.get("exp")
    return {
        "accountId": acc,
        "email": claims.get("email"),
        "plan": info.get("chatgpt_plan_type"),
        "userId": info.get("chatgpt_user_id"),
        "loginOwnerId": tokens.get("login_owner_id"),
        "idTokenExp": exp,
        "lastRefresh": auth.get("last_refresh"),
    }


def current_identity() -> Optional[Dict[str, Any]]:
    return identity(_read_json(AUTH_PATH))


# ------------------------------------------------------------------ 槽位

def slot_path(account_id: str) -> str:
    return os.path.join(SLOT_DIR, account_id + ".json")


def load_slots() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not os.path.isdir(SLOT_DIR):
        return out
    cur = current_identity()
    cur_id = cur["accountId"] if cur else None
    for name in sorted(os.listdir(SLOT_DIR)):
        if not name.endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(SLOT_DIR, name)
        auth = _read_json(path)
        ident = identity(auth)
        if not ident:
            continue
        try:
            saved_at = datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
        except OSError:
            saved_at = None
        out.append({
            "accountId": ident["accountId"],
            "email": ident["email"],
            "plan": ident["plan"],
            "loginOwnerId": ident.get("loginOwnerId"),
            "lastRefresh": ident.get("lastRefresh"),
            "idTokenExp": ident.get("idTokenExp"),
            "savedAt": saved_at,
            "isCurrent": ident["accountId"] == cur_id,
            "path": path,
        })
    out.sort(key=lambda s: (not s["isCurrent"], s["accountId"]))
    return out


def save_current(quiet: bool = False) -> Optional[Dict[str, Any]]:
    """把当前 auth.json 存进它自己的槽位（切走前必须先做这一步）。"""
    auth = _read_json(AUTH_PATH)
    ident = identity(auth)
    if not ident or not auth:
        if not quiet:
            print("当前 auth.json 无法解析，未保存槽位", file=sys.stderr)
        return None
    path = slot_path(ident["accountId"])
    existing = _read_json(path)
    if existing is not None and existing.get("tokens", {}).get("refresh_token") == \
            auth.get("tokens", {}).get("refresh_token"):
        # 内容一致（同一枚 refresh_token）→ 只刷新 mtime 之外不动，避免无谓写入
        if not quiet:
            print("槽位已是最新：%s" % path)
        return ident
    _write_private(path, auth)
    if not quiet:
        print("已保存槽位：%s（%s）" % (os.path.basename(path), ident.get("email") or ""))
    return ident


def _resolve_ref(ref: str) -> Optional[Dict[str, Any]]:
    slots = load_slots()
    if not slots:
        return None
    ref = ref.strip().lower()
    # 「1」「2」这类序号优先；纯数字也可能是邮箱前缀（如 32688856），超出范围就继续往下匹配
    if ref.isdigit() and len(ref) <= 3:
        i = int(ref) - 1
        if 0 <= i < len(slots):
            return slots[i]
    for s in slots:
        if s["accountId"].lower() == ref:
            return s
    cands = [s for s in slots if s["accountId"].lower().startswith(ref)]
    cands += [s for s in slots if (s.get("email") or "").lower().startswith(ref)]
    uniq = {s["accountId"]: s for s in cands}
    if len(uniq) == 1:
        return list(uniq.values())[0]
    # 唯一命中（例：邮箱本地部分）也算
    hits = [s for s in slots if ref in (s.get("email") or "").lower()]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ 切换

def _lock(timeout: float = 3.0):
    """best-effort 拿 Codex 的 auth 锁；拿不到不阻塞（原子替换本身安全）。"""
    try:
        fh = open(LOCK_PATH, "a+")
    except OSError:
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except (BlockingIOError, OSError):
            time.sleep(0.15)
    try:
        fh.close()
    except OSError:
        pass
    return None


def _prune_backups() -> None:
    try:
        files = sorted(
            (os.path.join(SLOT_DIR, n) for n in os.listdir(SLOT_DIR)
             if n.startswith(".backup-")),
            key=os.path.getmtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[BACKUP_KEEP:]:
        try:
            os.unlink(old)
        except OSError:
            pass


APP_MAIN_MATCH = "ChatGPT.app/Contents/MacOS/ChatGPT"


def _running_count(pattern: str) -> int:
    """pgrep -f 的计数封装；pgrep 退出码 1 表示没匹配到，属正常情况。"""
    try:
        out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return 0
    return len([ln for ln in out.stdout.splitlines() if ln.strip()])


def app_running() -> bool:
    return _running_count(APP_MAIN_MATCH) > 0


def quit_app(timeout: float = 15.0) -> Dict[str, Any]:
    """退出 Codex 并等主进程真的消失。

    为什么必须先退：app-server 在内存里持有当前账号，会周期性把它写回 auth.json。
    只要它活着，我们换进去的文件一分钟内就会被覆盖回去（实测反复复现）。

    实测：本机 Apple Events 权限被拦，osascript 的 quit 常常静默失败，
    所以给它 2.5s 预算，之后直接 SIGTERM，不傻等。
    """
    if not app_running():
        return {"wasRunning": False, "quit": True, "waitedSeconds": 0.0}
    t0 = time.time()

    def wait_until(deadline: float) -> bool:
        while time.time() < deadline:
            if not app_running():
                return True
            time.sleep(0.3)
        return False

    signal_used = None
    if shutil.which("osascript"):
        os.system("osascript -e 'quit app id \"%s\"' >/dev/null 2>&1" % APP_BUNDLE_ID)
        if wait_until(min(t0 + 2.5, t0 + timeout)):
            return {"wasRunning": True, "quit": True, "signal": "osascript",
                    "waitedSeconds": round(time.time() - t0, 1)}

    for sig in ("TERM", "KILL"):
        os.system("pkill -%s -f '%s' >/dev/null 2>&1" % (sig, APP_MAIN_MATCH))
        signal_used = sig
        if wait_until(min(time.time() + (8 if sig == "TERM" else 4), t0 + timeout)):
            return {"wasRunning": True, "quit": True, "signal": sig,
                    "waitedSeconds": round(time.time() - t0, 1)}

    return {"wasRunning": True, "quit": False, "signal": signal_used,
            "waitedSeconds": round(time.time() - t0, 1)}


def launch_app() -> bool:
    try:
        r = subprocess.run(["open", "-b", APP_BUNDLE_ID], capture_output=True, timeout=15)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def restart_app() -> bool:
    q = quit_app()
    if not q.get("quit"):
        return False
    return launch_app()


def _token_expiry(auth: Optional[Dict[str, Any]]) -> Optional[int]:
    """从 id_token 载荷里取 exp（epoch 秒）；解析不出来返回 None。"""
    if not auth:
        return None
    tok = (auth.get("tokens") or {}).get("id_token")
    if not tok:
        return None
    try:
        parts = tok.split(".")
        if len(parts) < 2:
            return None
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad))
        exp = payload.get("exp")
        return int(exp) if exp else None
    except Exception:
        return None


def _refresh_tokens(auth: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
    """用 refresh_token 换一套新 token（服务端会同时轮换 refresh_token）。

    返回 {"ok": True, "auth": 新 auth 字典} 或 {"ok": False, "code": ..., "message": ...}。
    不做任何写盘，调用方负责把新 token 立刻落盘（否则旧 token 已失效，链就断了）。
    """
    rt = (auth.get("tokens") or {}).get("refresh_token")
    if not rt:
        return {"ok": False, "code": "no_refresh_token", "message": "快照里没有 refresh_token"}
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": rt,
        "client_id": OAUTH_CLIENT_ID,
        "scope": "openid profile email",
    }).encode()
    req = urllib.request.Request(OAUTH_TOKEN_URL, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code, message = None, raw[:300]
        try:
            err = json.loads(raw).get("error") or {}
            code = err.get("code")
            message = err.get("message") or raw[:300]
        except Exception:
            pass
        return {"ok": False, "code": code or "http_%d" % e.code, "message": message}
    except Exception as e:  # 网络/超时
        return {"ok": False, "code": "network", "message": "%s: %s" % (type(e).__name__, e)}

    new = json.loads(json.dumps(auth))  # 深拷贝
    tokens = new.setdefault("tokens", {})
    for k in ("id_token", "access_token", "refresh_token"):
        if payload.get(k):
            tokens[k] = payload[k]
    new["last_refresh"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {"ok": True, "auth": new}


def _ensure_target_fresh(target: Dict[str, Any], as_json: bool):
    """目标槽位的 access_token 过期时，先续一次并写回槽位。

    为什么必须续而不是直接切：过期的 access_token 会让 Codex 立刻去 refresh；
    如果这个快照的 refresh_token 在此期间已被别处轮换掉，服务端会判定复用并把整条链作废。
    主动续一次能把两种情况分清楚——续成功说明快照活着（顺便把新 token 写回槽位），
    续失败（refresh_token_invalidated / reused）就中止，一个字节都不动。
    """
    auth = _read_json(target["path"])
    if not auth:
        return None, "槽位文件无法解析：%s" % target["path"]
    exp = _token_expiry(auth)
    if exp and exp > int(time.time()) + 60:
        return auth, None  # 还新鲜，直接用

    res = _refresh_tokens(auth)
    if not res.get("ok"):
        code = res.get("code")
        hint = ("该账号的登录已失效，必须重新登录一次并「保存当前快照」。"
                if code in ("refresh_token_invalidated", "refresh_token_reused",
                            "refresh_token_expired", "invalid_grant")
                else "续期请求失败（%s）。可稍后重试，或加 --force 冒险切换。" % code)
        return None, "目标快照的 token 已过期且续期失败：%s\n%s" % (res.get("message"), hint)

    fresh = res["auth"]
    fid = identity(fresh)
    if (not fid or fid["accountId"] != target["accountId"]
            or not (fresh.get("tokens") or {}).get("refresh_token")):
        # 宁可放弃也不能写半套 token 进槽位——旧的那枚此刻已经作废，写坏就等于把账号弄丢
        return None, "续期返回的数据不完整或账号不符，已放弃写入（槽位保持原样）"
    _write_private(target["path"], fresh)  # 先落盘：旧 refresh_token 此刻已经作废
    return fresh, None


def codex_binary() -> Optional[str]:
    """定位 codex 可执行文件：环境变量 > 应用包内 > PATH。"""
    env = os.environ.get("CODEX_BIN")
    if env and os.path.exists(env):
        return env
    for c in CODEX_BIN_CANDIDATES:
        if os.path.exists(c):
            return c
    return shutil.which("codex")


def cmd_relogin(account_id: str, email: Optional[str], as_json: bool,
                timeout: float = 180.0) -> int:
    """在独立 CODEX_HOME 里跑一次 codex login，成功后写入该账号的槽位。

    为什么不在 ~/.codex 里登录：Codex 只有一个「当前登录位」，登新的必须登出旧的，
    而退出登录会让服务端撤销旧账号的 session（实测 refresh_token_invalidated），
    等于拿一个号换另一个号。独立 home 相当于另开一个登录窗口，当前账号完全不受影响。

    登录完只把 auth.json 拷进槽位，临时 home 立即删除。
    """
    def fail(code: str, msg: str, exit_code: int,
             extra: Optional[Dict[str, Any]] = None) -> int:
        payload: Dict[str, Any] = {"ok": False, "code": code, "error": msg}
        if extra:
            payload.update(extra)
        # 一律写 stderr：App 侧只在退出码非 0 时读 stderr（成功才读 stdout）
        if as_json:
            print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        else:
            print(msg, file=sys.stderr)
        return exit_code

    cx = codex_binary()
    if not cx:
        return fail("no_codex", "找不到 codex 可执行文件（可用环境变量 CODEX_BIN 指定）", 8)
    if not account_id:
        return fail("bad_argument", "缺少账号 ID", 2)

    os.makedirs(RELOGIN_ROOT, mode=0o700, exist_ok=True)
    home = os.path.join(RELOGIN_ROOT, account_id)
    shutil.rmtree(home, ignore_errors=True)          # 每次登录都从干净 home 开始
    os.makedirs(home, mode=0o700, exist_ok=True)

    env = dict(os.environ)
    env["CODEX_HOME"] = home                          # 关键：与 ~/.codex 完全隔离
    env.pop("OPENAI_API_KEY", None)                   # 避免 API key 模式顶掉浏览器授权
    env.pop("CODEX_ACCESS_TOKEN", None)

    try:
        proc = subprocess.Popen([cx, "login"], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
    except OSError as e:
        return fail("spawn_failed", "启动登录进程失败：%s" % e, 8)

    lines: List[str] = []

    def pump() -> None:
        try:
            for line in proc.stdout:                  # type: ignore[union-attr]
                lines.append(line.rstrip())
                del lines[:-12]                       # 只留最后 12 行
        except Exception:
            pass

    threading.Thread(target=pump, daemon=True).start()

    target_auth = os.path.join(home, "auth.json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(target_auth) and os.path.getsize(target_auth) > 0:
            break
        if proc.poll() is not None:                   # 进程已退出
            time.sleep(0.3)                           # 给落盘留一点时间
            break
        time.sleep(0.4)

    timed_out = proc.poll() is None
    if timed_out:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    auth = _read_json(target_auth) if os.path.exists(target_auth) else None
    got = identity(auth)

    if not got:
        tail = [l for l in lines if l.strip()][-6:]
        url = next((l.strip() for l in lines if "https://auth.openai.com/" in l), None)
        msg = ("登录未完成（%d 秒内没拿到凭证）。" % int(timeout)) if timed_out \
            else "登录进程提前退出，没有拿到凭证。"
        if url:
            msg += "\n可手动在浏览器打开授权页后重试：\n%s" % url
        elif tail:
            msg += "\n最后输出：\n" + "\n".join(tail)
        shutil.rmtree(home, ignore_errors=True)
        return fail("login_incomplete", msg, 9, {"authUrl": url} if url else None)

    if got["accountId"] != account_id:
        msg = ("浏览器里登录的是 %s（…%s），不是目标账号 %s，未写入槽位。\n"
               "请重新点击「重新登录」，并在授权页切换到正确账号。"
               % (got.get("email") or "?", got["accountId"][-6:], email or account_id))
        shutil.rmtree(home, ignore_errors=True)
        return fail("account_mismatch", msg, 10,
                    {"gotAccount": {k: got.get(k) for k in ("accountId", "email", "plan")}})

    path = slot_path(account_id)
    try:
        _write_private(path, auth)
    except OSError as e:
        return fail("write_failed", "写入槽位失败：%s" % e, 9)

    shutil.rmtree(home, ignore_errors=True)           # 登录态已拷进槽位，临时 home 不留

    payload = {
        "ok": True,
        "account": {
            "accountId": got["accountId"],
            "email": got.get("email"),
            "plan": got.get("plan"),
            "path": path,
            "savedAt": datetime.fromtimestamp(
                os.path.getmtime(path)).isoformat(timespec="seconds"),
        },
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("已重新登录 %s，槽位已更新：%s"
              % (got.get("email") or account_id, os.path.basename(path)))
    return 0


def cmd_switch(ref: str, as_json: bool, do_restart: bool, force: bool) -> int:
    target = _resolve_ref(ref)
    if not target:
        msg = "找不到槽位：%s（先 save 一次，或用 list 看有哪些）" % ref
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) if as_json else msg,
              file=sys.stderr)
        return 2

    cur = current_identity()
    if cur and cur["accountId"] == target["accountId"]:
        payload = {"ok": True, "noop": True, "account": target}
        print(json.dumps(payload, ensure_ascii=False) if as_json
              else "当前已经是该账号：%s" % (target.get("email") or target["accountId"]))
        return 0

    # 0) 预检 + 续期：目标快照的 token 过期就先续一次，续不上就中止（一个字节都不动）
    target_auth, pre_err = _ensure_target_fresh(target, as_json)
    if pre_err:
        if not force:
            print(json.dumps({"ok": False, "error": pre_err, "staleSlot": True},
                             ensure_ascii=False) if as_json else pre_err, file=sys.stderr)
            return 5
        target_auth = _read_json(target["path"])  # --force：明知有风险也硬切

    os.makedirs(SLOT_DIR, mode=0o700, exist_ok=True)

    # 1) 先退出 Codex：它活着的时候会把内存里的账号写回 auth.json，换文件等于白换
    quit_info = {"wasRunning": False, "quit": True, "waitedSeconds": 0.0}
    if do_restart:
        quit_info = quit_app()
        if not quit_info.get("quit"):
            msg = "Codex 没能退出（等了 %ss），已中止切换，未改动 auth.json" % quit_info.get("waitedSeconds")
            print(json.dumps({"ok": False, "error": msg, "quit": quit_info}, ensure_ascii=False)
                  if as_json else msg, file=sys.stderr)
            return 6

    lock = _lock()

    # 2) 切走前把当前账号回写进自己的槽位（守住 refresh_token 轮换的不变量）
    saved = save_current(quiet=True)

    # 3) 目标槽位必须能解析且账号对得上（防槽位文件被改坏）
    tid = identity(target_auth)
    if not tid or tid["accountId"] != target["accountId"]:
        if lock:
            lock.close()
        msg = "槽位文件损坏或账号不符：%s" % target["path"]
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) if as_json else msg,
              file=sys.stderr)
        return 2

    # 4) 备份当前 auth.json（回滚用）
    backup = None
    if os.path.exists(AUTH_PATH):
        backup = os.path.join(SLOT_DIR, ".backup-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
        try:
            shutil.copy2(AUTH_PATH, backup)
            os.chmod(backup, 0o600)
        except OSError:
            backup = None

    # 5) 原子替换
    try:
        _write_private(AUTH_PATH, target_auth)
    except OSError as e:
        if lock:
            lock.close()
        msg = "写入 auth.json 失败：%s" % e
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) if as_json else msg,
              file=sys.stderr)
        return 3

    # 6) 校验：重新读盘，账号 ID 必须等于目标
    verify = current_identity()
    if not verify or verify["accountId"] != target["accountId"]:
        if backup and os.path.exists(backup):
            try:
                shutil.copy2(backup, AUTH_PATH)
                os.chmod(AUTH_PATH, 0o600)
            except OSError:
                pass
        if lock:
            lock.close()
        msg = "切换校验失败，已回滚到原账号"
        print(json.dumps({"ok": False, "error": msg, "rolledBack": True}, ensure_ascii=False)
              if as_json else msg, file=sys.stderr)
        return 3

    _prune_backups()
    if lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()

    # 7) 启动 Codex，让它在启动时读到新账号（它不热读 auth.json，只能靠重启）
    launched = launch_app() if do_restart else False
    # 启动后再验一次：确认 app-server 没有在启动瞬间把文件改回旧账号
    time.sleep(3)
    after = current_identity()
    still_target = bool(after and after["accountId"] == target["accountId"])

    payload = {
        "ok": still_target,
        "switchedTo": target,
        "previous": ({"accountId": saved["accountId"], "email": saved.get("email")}
                     if saved else None),
        "backup": backup,
        "verified": True,
        "quit": quit_info,
        "launched": launched,
        "restarted": launched,
        "stillTargetAfterLaunch": still_target,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("已切换到 %s（%s）" % (target.get("email") or target["accountId"],
                                 (target.get("plan") or "?")))
        if launched:
            print("已重启 Codex 桌面端" + ("，登录态一致" if still_target else "，但文件被改回：%s"
                                         % (after or {}).get("email")))
        else:
            print("提示：未重启 Codex，它会把内存里的旧账号写回文件（--no-restart 仅供调试）")
    return 0 if still_target else 7


# ------------------------------------------------------------------ 命令

def cmd_list(as_json: bool) -> int:
    cur = current_identity()
    slots = load_slots()
    payload = {
        "ok": True,
        "codexHome": CODEX_HOME,
        "current": cur,
        "slots": slots,
        "needsLogin": cur is None,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    if cur:
        print("当前：%s（%s） 账号 …%s" % (cur.get("email") or "-", cur.get("plan") or "?",
                                        cur["accountId"][-6:]))
    else:
        print("当前：未登录")
    if not slots:
        print("槽位：空（运行 save 建立第一个快照）")
        return 0
    print("槽位：")
    for i, s in enumerate(slots, 1):
        mark = " ←当前" if s["isCurrent"] else ""
        print("  %d. %-28s %-6s 保存于 %s%s" % (
            i, s.get("email") or s["accountId"], s.get("plan") or "?", s.get("savedAt") or "-", mark))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Codex 账号快照切换")
    sub = ap.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="列出当前账号与所有槽位")
    p_list.add_argument("--json", action="store_true")

    p_save = sub.add_parser("save", help="把当前 auth.json 存进它自己的槽位")
    p_save.add_argument("--json", action="store_true")

    p_sw = sub.add_parser("switch", help="切换到某个槽位（默认先退 Codex，换完再启动）")
    p_sw.add_argument("ref")
    p_sw.add_argument("--json", action="store_true")
    p_sw.add_argument("--no-restart", action="store_true",
                      help="不碰桌面 App（仅供调试：Codex 活着会把文件写回）")
    p_sw.add_argument("--restart", action="store_true", help="（已废弃，现在默认就会重启）")
    p_sw.add_argument("--force", action="store_true",
                      help="目标槽位 token 已过期也强行切（可能导致该号必须重登）")

    p_rs = sub.add_parser("restart", help="只重启 Codex 桌面端（退出→等待→启动）")
    p_rs.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="打印当前身份")
    p_st.add_argument("--json", action="store_true")

    p_rl = sub.add_parser("relogin",
                          help="在独立 home 重新登录某账号并写入槽位（不影响当前登录）")
    p_rl.add_argument("account", help="目标账号 ID（槽位文件名去掉 .json）")
    p_rl.add_argument("--email", help="仅用于提示信息")
    p_rl.add_argument("--json", action="store_true")
    p_rl.add_argument("--timeout", type=float, default=180.0,
                      help="等待浏览器授权的秒数，默认 180")

    args = ap.parse_args()
    if args.cmd == "list":
        return cmd_list(args.json)
    if args.cmd == "save":
        ident = save_current()
        if ident is None:
            return 4
        if args.json:
            print(json.dumps({"ok": True, "account": ident}, ensure_ascii=False))
        return 0
    if args.cmd == "switch":
        return cmd_switch(args.ref, args.json, not args.no_restart, args.force)
    if args.cmd == "relogin":
        return cmd_relogin(args.account, args.email, args.json, args.timeout)
    if args.cmd == "restart":
        q = quit_app()
        ok = bool(q.get("quit")) and launch_app()
        if args.json:
            print(json.dumps({"ok": ok, "quit": q}, ensure_ascii=False))
        else:
            print("已重启 Codex 桌面端" if ok else "重启失败：见 quit 详情")
        return 0 if ok else 6
    if args.cmd == "status":
        cur = current_identity()
        if args.json:
            print(json.dumps({"ok": cur is not None, "current": cur}, ensure_ascii=False))
        else:
            print(json.dumps(cur, ensure_ascii=False, indent=2) if cur else "未登录")
        return 0 if cur else 4
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
