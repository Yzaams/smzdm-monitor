#!/usr/bin/env python3
"""smzdm-monitor 本地一键推送脚本。

用法（在 VS Code 里按 Ctrl+Shift+B，或手动执行）：
    py -3 scripts/vscode-push.py [--skip-gitea] [提交说明]

流程参考 mihomo/scripts/vscode-sync.py：
  1. git add -A；有改动就 git commit（不传提交说明时用默认的时间戳说明）。
  2. git pull --rebase 吸收远程的新提交。
  3. git push 到 GitHub（origin）。
  4. 如果仓库里配置了名为 gitea 的远程且未传 --skip-gitea，再把当前提交推一份到 Gitea；
     未配置或连接不上就跳过本次，不影响已经成功的 GitHub 推送，下次运行会再尝试。

脚本根据自己所在位置定位项目根目录，整个文件夹移动后无需改路径。
首次使用前，当前目录必须先是一个关联了 GitHub 的 Git 仓库。
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

PROJECT = "smzdm-monitor"
REPO = Path(__file__).resolve().parent.parent
GITEA_REMOTE = "gitea"
PUSH_RETRIES = 3
RETRY_WAIT_SECONDS = 3
GIT_TIMEOUT_SECONDS = 120
GITEA_CONNECT_TIMEOUT_SECONDS = 8
GITEA_PUSH_TIMEOUT_SECONDS = 60


class C:
    R = "\033[91m"
    G = "\033[92m"
    Y = "\033[93m"
    B = "\033[94m"
    C = "\033[96m"
    W = "\033[97m"
    BOLD = "\033[1m"
    END = "\033[0m"


def p(message, color="W"):
    print(f"{getattr(C, color)}{message}{C.END}", flush=True)


def ph(title):
    print(f"\n{C.C}{C.BOLD}{'=' * 72}\n{title:^72}\n{'=' * 72}{C.END}\n", flush=True)


def ps(number, title):
    print(f"{C.B}{C.BOLD}[步骤 {number}]{C.END} {title}", flush=True)


def git(*args, timeout=GIT_TIMEOUT_SECONDS):
    return subprocess.run(
        ["git", "-C", str(REPO), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def detail(result):
    text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return text or "（git 没有输出更多信息）"


def git_net(*args, timeout=GIT_TIMEOUT_SECONDS):
    """联网 git 操作；Windows schannel TLS 握手失败时换 openssl 后端重试一次。"""
    result = git(*args, timeout=timeout)
    if result.returncode != 0:
        message = (result.stdout + "\n" + result.stderr).lower()
        if any(k in message for k in ("schannel", "handshake", "ssl", "tls")):
            p("   💡 TLS 握手异常，自动切换 OpenSSL 后端重试...", "Y")
            return git("-c", "http.sslBackend=openssl", *args, timeout=timeout)
    return result


def warn_if_non_noreply_email():
    """只做提醒，不自动改写 Git 提交历史，也不硬编码个人邮箱。"""
    res = git("config", "--get", "user.email")
    email = res.stdout.strip() if res.returncode == 0 else ""
    if email and not email.endswith("@users.noreply.github.com"):
        p(f"   💡 提示：当前 git user.email 为 {email}，如需隐藏真实邮箱请先设置为 GitHub noreply 邮箱", "Y")


def preflight():
    if shutil.which("git") is None:
        return "找不到 git，请先安装 Git 并把 git 加入 PATH。"
    if not (REPO / ".git").exists():
        return (
            f"当前目录不是 Git 仓库（找不到 .git）：{REPO}\n"
            "请先把该目录关联到 GitHub 仓库并配置 origin 远程，再重新运行。"
        )
    top = git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return f"无法识别 Git 仓库：\n{detail(top)}"
    remotes = git("remote")
    if remotes.returncode != 0:
        return f"读取 git 远程失败：\n{detail(remotes)}"
    if "origin" not in remotes.stdout.split():
        return "仓库没有名为 origin 的 GitHub 远程，请先执行 git remote add origin <GitHub 仓库地址>。"
    if git("symbolic-ref", "--quiet", "--short", "HEAD").returncode != 0:
        return "当前处于 detached HEAD 状态，请先切回要推送的分支（例如 git switch main）。"
    return None


def has_remote(name):
    return name in git("remote").stdout.split()


JUNK_DIR_NAMES = {"__pycache__", ".pytest_cache", ".wrangler"}
JUNK_FILE_NAMES = {".env", ".DS_Store"}
JUNK_SUFFIXES = (".pyc", ".pyo", ".tmp")


def untracked_junk():
    """返回未被 .gitignore 覆盖的缓存/临时/运行态文件列表。"""
    result = git("ls-files", "--others", "--exclude-standard")
    if result.returncode != 0:
        return []
    junk = []
    for line in result.stdout.splitlines():
        rel = line.strip()
        if not rel:
            continue
        path = PurePosixPath(rel.replace("\\", "/"))
        if (
            any(part in JUNK_DIR_NAMES for part in path.parts)
            or path.name in JUNK_FILE_NAMES
            or path.name.endswith(JUNK_SUFFIXES)
        ):
            junk.append(rel)
    return junk


def run_checks():
    """推送前依次执行 py_compile、self-test、pytest（可选）与 node 语法检查。"""
    py_files = [
        str(REPO / "smzdm_monitor.py"),
        str(REPO / "scripts" / "vscode-push.py"),
    ]
    for folder in ("smzdm_watch", "tests"):
        py_files.extend(str(p) for p in sorted((REPO / folder).glob("*.py")))

    compile_res = subprocess.run(
        [sys.executable, "-m", "py_compile", *py_files],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if compile_res.returncode != 0:
        return f"py_compile 失败：\n{detail(compile_res)}"
    p("   ✅ py_compile 通过", "G")

    self_res = subprocess.run(
        [sys.executable, str(REPO / "smzdm_monitor.py"), "--self-test"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if self_res.returncode != 0:
        return f"--self-test 失败：\n{detail(self_res)}"
    p("   ✅ --self-test 通过", "G")

    probe = subprocess.run(
        [sys.executable, "-c", "import pytest"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if probe.returncode != 0:
        p("   ⏭️ 未安装 pytest，跳过 pytest 检查", "Y")
    else:
        test_res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if test_res.returncode != 0:
            return f"pytest 失败：\n{detail(test_res)}"
        p("   ✅ pytest 通过", "G")

    node = shutil.which("node")
    worker = REPO / "cf_worker.js"
    if not node:
        p("   ⏭️ 未找到 node，跳过 cf_worker.js 语法检查", "Y")
    elif worker.exists():
        node_res = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=worker.read_text(encoding="utf-8"),
            cwd=str(REPO),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if node_res.returncode != 0:
            return f"cf_worker.js 语法检查失败：\n{detail(node_res)}"
        p("   ✅ cf_worker.js 语法检查通过", "G")
    return None


WATCHLIST_FILE = "watchlist.json"


def sync_remote_watchlist(branch):
    """先同步云端最新的 watchlist.json；若本地有未提交改动则跳过，避免静默覆盖。"""
    local_dirty = git("diff", "--quiet", "--", WATCHLIST_FILE)
    if local_dirty.returncode == 1:
        p(f"   ⚠️ 检测到本地 {WATCHLIST_FILE} 有未提交改动，跳过自动覆盖（将正常提交并由 rebase 处理冲突）", "Y")
        return
    fetched = git_net("fetch", "origin", branch)
    if fetched.returncode != 0:
        return
    exists = git("cat-file", "-e", f"origin/{branch}:{WATCHLIST_FILE}")
    if exists.returncode == 0:
        git("checkout", f"origin/{branch}", "--", WATCHLIST_FILE)


def pull_rebase_auto_watchlist(branch, max_steps=10):
    """执行 git pull --rebase；若仅 watchlist.json 冲突，自动保留云端版本继续。"""
    res = git_net("pull", "--rebase")
    if res.returncode == 0:
        return res
    for _ in range(max_steps):
        unmerged = git("diff", "--name-only", "--diff-filter=U")
        files = [x.strip() for x in unmerged.stdout.splitlines() if x.strip()]
        if files != [WATCHLIST_FILE]:
            git("rebase", "--abort")
            return res
        p("   💡 检测到 watchlist.json 冲突，自动保留云端最新版本...", "Y")
        co = git("checkout", f"origin/{branch}", "--", WATCHLIST_FILE)
        if co.returncode != 0:
            git("rebase", "--abort")
            return co
        git("add", WATCHLIST_FILE)
        cont = git("-c", "core.editor=true", "rebase", "--continue")
        if cont.returncode == 0:
            return cont
        if "nothing to commit" in (cont.stdout + cont.stderr).lower() or "empty" in (cont.stdout + cont.stderr).lower():
            cont = git("rebase", "--skip")
            if cont.returncode == 0:
                return cont
        res = cont
    git("rebase", "--abort")
    return res


def push_with_tls_fallback(*args):
    """推送失败且疑似 Windows schannel TLS 故障时，自动改用 openssl 后端重试。"""
    return git_net(*args)


def push_github(message):
    """add -> commit -> pull --rebase -> push。冲突时 abort，本地提交保留。"""
    try:
        junk = untracked_junk()
        if junk:
            listing = "\n".join(f"     {path}" for path in junk)
            return False, (
                "检测到未被 .gitignore 覆盖的缓存/临时/运行态文件，"
                "请先删除或加入 .gitignore：\n" + listing
            )
        branch_now = git("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        if branch_now:
            sync_remote_watchlist(branch_now)

        status = git("status", "--short")
        if status.stdout.strip():
            p("   本地改动：", "C")
            for line in status.stdout.rstrip().splitlines():
                print("     " + line)

        added = git("add", "-A")
        if added.returncode != 0:
            return False, f"git add 失败：\n{detail(added)}"

        staged = git("diff", "--cached", "--quiet")
        if staged.returncode not in (0, 1):
            return False, f"git diff 失败：\n{detail(staged)}"

        has_commit = staged.returncode == 1
        if has_commit:
            committed = git("commit", "-m", message)
            if committed.returncode != 0:
                return False, f"git commit 失败：\n{detail(committed)}"
            commit_id = git("rev-parse", "--short", "HEAD").stdout.strip()
            p(f"   ✅ 已提交 {commit_id}：{message}", "G")
        else:
            p("   没有新的本地改动，无需提交", "W")

        warn_if_non_noreply_email()

        branch = git("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if upstream.returncode != 0:
            # 新建的空远程仓库第一次推送时，本地分支还没有上游分支。
            p("   💡 当前分支尚未设置上游，检查远程分支...", "C")
            remote_branch = git("ls-remote", "--heads", "origin", f"refs/heads/{branch}")
            if remote_branch.returncode != 0:
                return False, f"读取远程分支失败：\n{detail(remote_branch)}"
            if not remote_branch.stdout.strip():
                p(f"   ⏳ 远程仓库为空，执行首次推送 (git push -u origin {branch})...", "C")
                first = None
                for attempt in range(1, PUSH_RETRIES + 1):
                    first = push_with_tls_fallback("push", "-u", "origin", "HEAD")
                    if first.returncode == 0:
                        return True, ""
                    if attempt < PUSH_RETRIES:
                        p(f"   ⚠️ 首次推送失败，{RETRY_WAIT_SECONDS} 秒后重试（第 {attempt + 1} 次）...", "Y")
                        time.sleep(RETRY_WAIT_SECONDS)
                return False, f"首次 git push 失败（已尝试 {PUSH_RETRIES} 次）：\n{detail(first)}"
            # 远程已经有这个分支，只是本地还没建立跟踪关系。
            p(f"   ⏳ 远程已有 {branch}，设置上游分支...", "C")
            fetched = git_net("fetch", "origin", branch)
            if fetched.returncode != 0:
                return False, f"git fetch 失败：\n{detail(fetched)}"
            tracked = git("branch", f"--set-upstream-to=origin/{branch}", branch)
            if tracked.returncode != 0:
                return False, f"设置上游分支失败：\n{detail(tracked)}"
            p(f"   ✅ 已把 origin/{branch} 设为上游分支", "G")

        p("   ⏳ 拉取远程更新 (git pull --rebase)...", "C")
        pulled = pull_rebase_auto_watchlist(branch)
        if pulled.returncode != 0:
            return False, f"git pull --rebase 失败（本地提交已保留）：\n{detail(pulled)}"

        ahead = git("rev-list", "--count", "@{u}..HEAD")
        if ahead.returncode != 0:
            return False, (
                "当前分支没有配置上游分支，请先设置 upstream"
                "（例如 git branch --set-upstream-to=origin/main main）。\n"
                + detail(ahead)
            )
        if not has_commit and ahead.stdout.strip() == "0":
            return True, "no_changes"

        last = None
        for attempt in range(1, PUSH_RETRIES + 1):
            last = push_with_tls_fallback("push")
            if last.returncode == 0:
                return True, ""
            if attempt < PUSH_RETRIES:
                p(f"   ⚠️ 推送失败，{RETRY_WAIT_SECONDS} 秒后重试（第 {attempt + 1} 次）...", "Y")
                time.sleep(RETRY_WAIT_SECONDS)
                pulled = pull_rebase_auto_watchlist(branch)
                if pulled.returncode != 0:
                    return False, f"重试前 git pull --rebase 失败：\n{detail(pulled)}"
        return False, f"git push 失败（已尝试 {PUSH_RETRIES} 次）：\n{detail(last)}"
    except subprocess.TimeoutExpired:
        return False, f"Git 操作超时（超过 {GIT_TIMEOUT_SECONDS} 秒）"
    except Exception as exc:
        return False, str(exc)


def gitea_endpoint():
    """从 gitea 远程地址解析 (host, port)；失败返回 (None, 原因)。"""
    result = git("remote", "get-url", GITEA_REMOTE)
    if result.returncode != 0:
        return None, f"读取远程地址失败：\n{detail(result)}"
    url = result.stdout.strip()
    try:
        if "://" in url:
            parts = urlsplit(url)
            host = parts.hostname
            port = parts.port or {"http": 80, "https": 443, "ssh": 22, "git": 9418}.get(parts.scheme.lower(), 80)
        else:
            # 兼容 git@host:path 这种 SCP 写法
            host, sep, _ = url.partition(":")
            host = host.rsplit("@", 1)[-1]
            port = 22 if sep else None
    except ValueError:
        host, port = None, None
    if not host or not port:
        return None, f"无法解析远程地址：{url}"
    return (host, port), None


def gitea_connected():
    """用 TCP 探测 Gitea 是否可连接，检测不到就直接跳过。"""
    endpoint, err = gitea_endpoint()
    if err:
        return False, f"无法连接 Gitea：{err}"
    host, port = endpoint
    try:
        with socket.create_connection((host, port), timeout=GITEA_CONNECT_TIMEOUT_SECONDS):
            return True, ""
    except OSError as exc:
        return False, f"无法连接 Gitea（{host}:{port}）：{exc}"


def push_gitea():
    """把当前分支已提交的 HEAD 推到 Gitea 远程。不强推，分叉会被拒绝。

    返回 (状态, 详情)：pushed / skipped / failed。
    未连接或连接超时返回 skipped，不影响已经成功的 GitHub 推送。
    """
    connected, why = gitea_connected()
    if not connected:
        return "skipped", why

    last = None
    try:
        for attempt in range(1, PUSH_RETRIES + 1):
            try:
                last = git("push", GITEA_REMOTE, "HEAD", timeout=GITEA_PUSH_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                if attempt < PUSH_RETRIES:
                    p(f"   ⚠️ Gitea 推送超时，{RETRY_WAIT_SECONDS} 秒后重试（第 {attempt + 1} 次）...", "Y")
                    time.sleep(RETRY_WAIT_SECONDS)
                    continue
                return "skipped", f"推送 Gitea 超时（已尝试 {PUSH_RETRIES} 次，每次最多 {GITEA_PUSH_TIMEOUT_SECONDS} 秒）"
            if last.returncode == 0:
                return "pushed", ""
            if attempt < PUSH_RETRIES:
                p(f"   ⚠️ 推送失败，{RETRY_WAIT_SECONDS} 秒后重试（第 {attempt + 1} 次）...", "Y")
                time.sleep(RETRY_WAIT_SECONDS)
        return "failed", f"git push 失败（已尝试 {PUSH_RETRIES} 次）：\n{detail(last)}"
    except Exception as exc:
        return "skipped", f"推送 Gitea 时连接异常：{exc}"


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    args = sys.argv[1:]
    if any(a in ("-h", "--help") for a in args):
        print(__doc__)
        return 0
    skip_gitea = "--skip-gitea" in args
    args = [a for a in args if a != "--skip-gitea"]

    message = " ".join(args).strip() or f"update {PROJECT}: {datetime.now():%Y-%m-%d %H:%M:%S}"
    ph(f"🚀 {PROJECT} 推送")
    p(f"📁 仓库：{REPO}", "C")

    error = preflight()
    if error:
        p(f"❌ {error}", "R")
        return 1

    ps(0, "推送前本地校验（py_compile / self-test / pytest / node）")
    error = run_checks()
    if error:
        p(f"❌ {error}", "R")
        return 1
    print()

    ps(1, "提交本地修改并推送到 GitHub")
    ok, info = push_github(message)
    if not ok:
        p(f"❌ GitHub 推送失败：{info}", "R")
        return 1
    p("✅ GitHub 推送成功" if info != "no_changes" else "ℹ️ 无需推送，GitHub 已是最新", "G")
    print()

    ps(2, "推送 Gitea 远程（全量备份，未配置或未连接则跳过）")
    if skip_gitea:
        p("⏭️ 已指定 --skip-gitea，跳过 Gitea 推送", "Y")
    elif not has_remote(GITEA_REMOTE):
        p(
            f"⏭️ 未配置远程 {GITEA_REMOTE}，跳过本次 Gitea 推送"
            f"（GitHub 已成功；Gitea 实装后在本仓库执行 git remote add {GITEA_REMOTE} <地址> 即可，下次运行会自动再试）",
            "Y",
        )
    else:
        state, info = push_gitea()
        if state == "pushed":
            p("✅ Gitea 推送成功", "G")
        elif state == "skipped":
            p(f"⏭️ Gitea 未连接，跳过本次 Gitea 推送（GitHub 已成功，下次运行会再尝试）\n{info}", "Y")
        else:
            p(f"❌ Gitea 推送失败：{info}", "R")
            return 1
    print()

    ph("✨ 推送任务完成")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        p("\n⚠️ 用户取消操作", "Y")
        raise SystemExit(130)
    except Exception as exc:
        p(f"❌ 未预期错误：{exc}", "R")
        raise SystemExit(1)
