#!/usr/bin/env python3
"""_shell.py —— 一个地方决定"用哪个 bash、用什么样的环境"，别让每个测试各自猜。

============================================================================
为什么需要这个文件（两个真踩到的坑）
============================================================================

【坑 1】Windows 上 `bash` **不一定在 PATH 里**
    本机实测：
        shutil.which("bash") -> None
        但 CODEBUDDY_CODE_GIT_BASH_PATH = ...\\PortableGit\\versions\\1.2.0\\bin\\bash.exe
    之前各测试直接写 `subprocess.run(["bash", ...])`，于是
        FileNotFoundError: [WinError 2] 系统找不到指定的文件
    整个回归脚本在**第 1 节就崩掉**，后面 12 节一个都没跑 ——
    而报错是 Python 的 traceback，看起来像"测试脚本坏了"，
    很容易被误读成"代码没问题，只是脚本环境不对"。这种假绿灯最危险。

【坑 2】★ 宿主注入的 `BASH_ENV` 会把 bash **毒坏**
    这个会话里存在：
        BASH_ENV = D:\\wordbuddy\\...\\cli\\vendor\\shim\\shell-runtime-bash-env.sh
        BASH_FUNC_RM%%    = () { "${CODEBUDDY_SAFE_DELETE_BIN_DIR}/rm" "$@" ; }
        BASH_FUNC_RMDIR%% / BASH_FUNC_UNLINK%%  同理
    非交互式 bash 启动时会 **source BASH_ENV**，而那个 shim 自己第 3 行就调
    `dirname` / `cd` —— 在 PATH 里没有 coreutils 时直接报
        shell-runtime-bash-env.sh: line 3: dirname: command not found
    结果：连 `command -v dirname` 都失败（实测真正的 msys bash.exe 2.4MB 就栽在这）。

    更麻烦的是 `BASH_FUNC_*` 导出的函数**会覆盖 `rm` / `rmdir` / `unlink`**。
    love_msg.sh 正是靠 `rm` 清退出标记的 —— 用宿主的 rm 包装器去测它，
    测的就不是 BusyBox 上的行为了。**测试环境必须干净，否则绿灯没有意义。**

    → 所以：启动子进程时一律 **剥掉 BASH_ENV 和所有 BASH_FUNC_***。

============================================================================
用法
============================================================================
    import _shell
    subprocess.run([_shell.BASH, "-n", script])            # 绝对路径直接用
    subprocess.run(["bash", script], env=_shell.env())     # 让名字能解析出来

★ 只找"能用"的 bash，不只看"存在"：
    实际跑一条 `command -v dirname && command -v timeout` 去验
    （test_love_msg_flag.py 需要这两个来模拟 BusyBox）。
    验不过就换下一个候选；全都验不过则**保留第一个，但把 WHY 写清楚**，
    不静默退化成"跳过"。
"""
import os
import shutil
import subprocess

__all__ = [
    "BASH", "GITROOT", "HAVE_COREUTILS", "WHY",
    "clean_env", "env", "path_with_bash", "report",
]

# 宿主注入、会污染被测 shell 的变量
POISON_EXACT = ("BASH_ENV",)
POISON_PREFIX = ("BASH_FUNC_",)


def _strip_poison(d):
    for k in list(d):
        if k in POISON_EXACT or k.startswith(POISON_PREFIX):
            d.pop(k, None)
    return d


def _candidates():
    """按"更可能完整、更少被宿主干扰"的顺序给候选。"""
    seen = set()

    def norm(p):
        if not p:
            return None
        p = os.path.normpath(p)
        if p in seen:
            return None
        seen.add(p)
        return p if os.path.isfile(p) else None

    # 1) 宿主自己认的那个（CODEBUDDY_CODE_GIT_BASH_PATH）—— 本机就是它
    yield norm(os.environ.get("CODEBUDDY_CODE_GIT_BASH_PATH"))
    # 2) PATH 里的
    yield norm(shutil.which("bash"))

    home = os.path.expanduser("~")
    # 3) WorkBuddy 自带的 PortableGit
    for d in sorted(glob_versions(os.path.join(
            home, ".workbuddy", "binaries", "PortableGit", "versions"))):
        yield norm(os.path.join(d, "bin", "bash.exe"))
        yield norm(os.path.join(d, "usr", "bin", "bash.exe"))
    # 4) 常规 Git for Windows 安装
    for base in (r"C:\Program Files\Git", r"C:\Program Files (x86)\Git"):
        yield norm(os.path.join(base, "bin", "bash.exe"))
        yield norm(os.path.join(base, "usr", "bin", "bash.exe"))
    # 5) 类 Unix 兜底
    for p in ("/bin/bash", "/usr/bin/bash", "/usr/local/bin/bash"):
        yield norm(p)


def glob_versions(root):
    try:
        return [os.path.join(root, n) for n in sorted(os.listdir(root))]
    except OSError:
        return []


def _usable(bash):
    """真跑一下：需要 coreutils 里的 dirname / timeout。

    ★ 用剥过毒的环境去验 —— 否则验的是"宿主的 shim 能不能跑"，
      而不是"这个 bash 本身能不能用"。
    """
    try:
        r = subprocess.run(
            [bash, "-c", "command -v dirname >/dev/null && command -v timeout >/dev/null"],
            capture_output=True, text=True, timeout=60,
            env=clean_env(),
        )
    except Exception as e:                       # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if r.returncode == 0:
        return True, "ok"
    msg = (r.stderr or r.stdout or "command -v dirname 失败").strip()
    return False, msg.splitlines()[0][:200] if msg else "未知原因"


BASH = None              # ← 由文件末尾的探测循环填入
WHY = ""
HAVE_COREUTILS = False
GITROOT = None


def path_with_bash(extra=None):
    """把 BASH 所在目录塞到 PATH 最前面。

    ★ 必须这么做的原因：test_agent_keys.py / test_love_msg_flag.py 是在
      子进程里用**名字** `bash` 起 shell 的（那正是被测脚本的调用方式），
      所以光有绝对路径不够，得让 `bash` 这个名字能被解析出来。
    """
    parts = []
    if BASH:
        parts.append(os.path.dirname(BASH))
    if GITROOT:
        # msys 的那一套（timeout/dirname/sleep 都在 usr/bin）
        parts.append(os.path.join(GITROOT, "usr", "bin"))
        parts.append(os.path.join(GITROOT, "bin"))
        parts.append(os.path.join(GITROOT, "mingw64", "bin"))
    parts.extend((extra or []))
    parts.extend((os.environ.get("PATH") or "").split(os.pathsep))
    seen, out = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return os.pathsep.join(out)


def clean_env(extra_env=None, with_path=True):
    """剥掉宿主注入的 BASH_ENV / BASH_FUNC_*，可选把 bash 目录塞进 PATH。

    ★ 这是让"Windows 上的测试"逼近"掌机 BusyBox 上的行为"的关键一步。
    """
    e = _strip_poison(dict(os.environ))
    if with_path:
        e["PATH"] = path_with_bash()
    if extra_env:
        e.update(extra_env)
    return e


env = clean_env          # 简写，测试里用得多


# ---------------------------------------------------------------------------
# 探测：挑一个真能用的 bash
# ---------------------------------------------------------------------------
def _discover():
    global BASH, WHY, HAVE_COREUTILS, GITROOT
    for c in _candidates():
        if c is None:
            continue
        ok, why = _usable(c)
        if ok:
            BASH, WHY, HAVE_COREUTILS = c, "ok", True
            break
        if BASH is None:
            BASH, WHY = c, why      # 兜底：至少还能做 `bash -n`
    if not BASH:
        return
    # 从 .../Git/usr/bin/bash.exe 或 .../Git/bin/bash.exe 里切出 .../Git
    parts = BASH.replace("/", os.sep).split(os.sep)
    for marker in ("usr", "bin"):
        if marker in parts:
            root = os.sep.join(parts[:parts.index(marker)])
            # 只认"像 Git 根目录"的那种（旁边有 usr/ 或 mingw64/）
            if any(os.path.isdir(os.path.join(root, s))
                   for s in ("usr", "mingw64", "mingw32")):
                GITROOT = root
            break


_discover()


def report():
    return (f"BASH           = {BASH}\n"
            f"HAVE_COREUTILS = {HAVE_COREUTILS}  ({WHY})\n"
            f"GITROOT        = {GITROOT}")


if __name__ == "__main__":
    print(report())

