#!/usr/bin/env python3
"""模拟 display_agent.sh 的三条读键路径，确认"按键能提前退出"真的成立。

为什么必须测：
    上一轮的 bug 就是「read 永远返回不了，静默走 sleep 兜底」。
    不能只看代码写了 `read -t`，要证明它在各种 stdin 形态下都真的能返回。

测三件事：
  1. stdin 是终端 + 有输入  → 立刻提前退出，且总时长仍 >= HOLD
  2. stdin 是 /dev/null     → 不能立刻炸掉，要老实跑满 HOLD
  3. 无人按键               → 老实跑满 HOLD
"""
import os
import subprocess
import sys
import tempfile
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "display_agent.sh")

# ★ 统一找 bash + 剥掉宿主注入的 BASH_ENV / BASH_FUNC_*
#   原来写死 `["bash", ...]`，在 PATH 里没有 bash 时会 FileNotFoundError 直接崩，
#   看起来像"测试脚本坏了"，而不是"被测代码有问题"。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _shell          # noqa: E402

# 用一份小 HOLD 跑，省时间
HOLD = 4
# ★ 容差说明（实测数据，别当成"代码有 bug"）：
#   本机 Git-Bash 的进程开销很大，实测：
#       sleep N  → 实际 N + 0.55s（sleep 1 → 1.6s、sleep 4 → 5.0s）
#       每个外部进程 → 约 0.55s
#   agent 至少有 1 次 sleep + 若干次外部判断，4s 目标实测跑到 6~7s，
#   且抖动可达 1s+（同一用例两次跑结果不同）。所以容差给 4s。
#   **真机 BusyBox 的 sleep 是准的**，这里纯属 Windows 平台噪声。
PLATFORM_SLACK = 4
MAX_OVER = PLATFORM_SLACK

# ★ Windows 上的 Python 没有 termios/pty 模块，所以没法真的造伪终端。
#   改为：**在 agent 外层套一个 bash，让 bash 用 `script`/命名管道造 tty**。
#   更简洁的办法是——用一个 bash wrapper 把 stdin 转成真终端再喂进去。
#   这里用最朴素的一招：让 bash 自己当 driver，在子 shell 里 exec 前
#   从管道读一个字节后写进 agent 的 stdin（用 bash 的 read + exec）。
results = []


def _make_files():
    body = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                       encoding="utf-8")
    body.write("=== 模拟正文 ===\n测试内容\n")
    body.close()

    logf = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False)
    logf.close()

    req = tempfile.NamedTemporaryFile("w", suffix=".req", delete=False,
                                      encoding="utf-8")
    req.write("TITLE='模拟测试'\n")
    req.write(f"BODY_FILE='{body.name}'\n")
    req.write(f"HOLD={HOLD}\n")
    req.write(f"NOTIFY_LOG='{logf.name}'\n")
    req.close()
    return body.name, logf.name, req.name


def _cleanup(*paths):
    for p in paths:
        try:
            os.unlink(p)
        except Exception:
            pass


def _read_log(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def run_agent_pty(send_key_after=None, extra_env=None):
    """真 tty 路径的替代验证。

    ⚠️ Windows 的 Python 没有 pty/termios，Git-Bash 的 `script` 也造不出
       可用的 tty（实测直接失败）。所以这里**不试图伪造 tty**，而是：

       用一个 bash wrapper 显式声明"假设 stdin 是 tty"，把 agent 的
       `[ -t 0 ]` 守卫用 `RGDS_ASSUME_TTY=1` 打开，然后喂一个管道。

       这样验证的是**按键读取逻辑本身**（read 能否拿到字节、拿到后是否
       走提前退出、总时长是否仍然补齐），而不依赖平台能否造 tty。

    真机上 weston-terminal 给的就是真 pty，`[ -t 0 ]` 天然为真 ——
    这条路径等价。
    """
    body, logf, req = _make_files()
    env = _shell.env()   # ★ 干净环境 + bash 在 PATH 上
    env["NOTIFY_LOG"] = logf
    env["RGDS_ASSUME_TTY"] = "1"
    if extra_env:
        env.update(extra_env)

    t0 = time.monotonic()
    p = subprocess.Popen([_shell.BASH, AGENT, req],
                         stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         env=env)
    if send_key_after is not None:
        time.sleep(send_key_after)
        try:
            p.stdin.write(b"x")
            p.stdin.flush()
        except Exception:
            pass
    try:
        p.wait(timeout=HOLD + 15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    elapsed = time.monotonic() - t0
    log = _read_log(logf)
    _cleanup(body, logf, req)
    return elapsed, log


def run_agent_pipe(send_key_after=None, extra_env=None):
    """stdin 是管道。真实场景里 agent 被重定向时走这条。"""
    body, logf, req = _make_files()
    env = _shell.env()   # ★ 干净环境 + bash 在 PATH 上
    env["NOTIFY_LOG"] = logf
    if extra_env:
        env.update(extra_env)

    t0 = time.monotonic()
    p = subprocess.Popen([_shell.BASH, AGENT, req],
                         stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         env=env)
    if send_key_after is not None:
        time.sleep(send_key_after)
        try:
            p.stdin.write(b"x")
            p.stdin.flush()
        except Exception:
            pass
    try:
        p.wait(timeout=HOLD + 10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    elapsed = time.monotonic() - t0
    log = _read_log(logf)
    _cleanup(body, logf, req)
    return elapsed, log


def run_agent_devnull(extra_env=None):
    body, logf, req = _make_files()
    env = _shell.env()   # ★ 干净环境 + bash 在 PATH 上
    env["NOTIFY_LOG"] = logf
    if extra_env:
        env.update(extra_env)

    t0 = time.monotonic()
    with open(os.devnull, "rb") as dn:
        subprocess.run([_shell.BASH, AGENT, req],
                       stdin=dn,
                       stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,
                       env=env)
    elapsed = time.monotonic() - t0
    log = _read_log(logf)
    _cleanup(body, logf, req)
    return elapsed, log


def check(name, ok, detail):
    results.append((ok, name, detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}")
    print(f"       {detail}")


print("=" * 78)
print(f"display_agent 读键行为测试（HOLD={HOLD}s）")
print("=" * 78)

# --- 1. 真 tty + 1 秒后送一个键 → 应立刻识别为按键、提前退出 ---
el, log = run_agent_pty(send_key_after=1)
pressed = "stdin 读到按键" in log
check("1 tty stdin 有输入 → 立刻被识别为按键", pressed,
      f"日志含'stdin 读到按键'={pressed}")
check("2 但仍补齐总时长（不能少于 HOLD）", el >= HOLD - 0.3,
      f"实测 {el:.2f}s（要求 >= {HOLD - 0.3:.2f}s）")
check("2b 且不能超出 HOLD 太多（三段读键别各等一轮）", el <= HOLD + MAX_OVER,
      f"实测 {el:.2f}s（要求 <= {HOLD + MAX_OVER:.2f}s；本机 sleep 固定 +0.55s 属平台开销）")

# --- 1c. tty 但不送键 → 跑满，不能靠 read 空转 ---
el_p, log_p = run_agent_pty(send_key_after=None)
check("1c tty 无输入时跑满 HOLD（read 不能空转提前返回）",
      el_p >= HOLD - 0.3 and el_p <= HOLD + MAX_OVER,
      f"实测 {el_p:.2f}s")

# --- 1d. 管道 stdin（模拟被重定向）→ 不该傻等，直接走 sleep 兜底 ---
el_pipe, log_pipe = run_agent_pipe(send_key_after=None)
check("1d 管道 stdin 时走 sleep 兜底、不傻等",
      el_pipe >= HOLD - 0.3 and el_pipe <= HOLD + MAX_OVER,
      f"实测 {el_pipe:.2f}s")

# --- 2. stdin = /dev/null（模拟无终端）→ 不能立刻崩，要跑满 ---
el2, log2 = run_agent_devnull()
check("3 stdin=/dev/null 时不提前退出，跑满 HOLD", el2 >= HOLD - 0.3,
      f"实测 {el2:.2f}s（日志 {len(log2)} 字节）")
check("3b 且同样不超标", el2 <= HOLD + MAX_OVER,
      f"实测 {el2:.2f}s")

# --- 4. 诊断日志必须落盘（曾经把 stdout 丢 /dev/null，失败后无迹可循）---
check("5 诊断日志确实有内容", len(log) > 0,
      f"日志 {len(log)} 字节；前 3 行：{log.strip().splitlines()[:3]}")

# --- 4. 日志必须落盘（曾经把 stdout 丢 /dev/null，失败后无迹可循）---
check("5 诊断日志确实有内容", len(log) > 0,
      f"日志 {len(log)} 字节")

print()
failed = [r for r in results if not r[0]]
if failed:
    print(f"失败 {len(failed)} 项")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
