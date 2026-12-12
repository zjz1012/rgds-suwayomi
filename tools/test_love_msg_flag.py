#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""love_msg.sh 的「退出码 10 = 捕获到输入」契约测试。

为什么这条契约非测不可：
    调用方（notify.sh / probe_body.sh）一直靠
    「进程存活时长 ≥ 90% 目标」判断"窗口出现过没有"。

    但按键关闭**必然让存活时长变短** —— 用户 2 秒就按掉了 15 秒的窗口。
    如果判据不改，就会把"按键有效"这个**好消息**报成"没出窗口"这个坏消息。
    用户看到的将是一份自相矛盾的报告。

    所以约定：
        msgbox 因**输入**退出 → 写 logs/input_seen.flag
        love_msg.sh          → 看到**本轮**标记即 exit 10，否则 exit 0
        调用方               → 退出码 10 或 0 都判成功

    ★ 这里重点测一条容易写错的细节：**不能用"标记还在不在"来判断**。
      最初写的是"起窗口前 rm -f，跑完看还在不在"，
      但只要 rm 静默失败一次（只读挂载 / 权限 / 被安全策略拦掉的 rm），
      上一轮的标记就会冒充这一轮 —— 把"没人操作"报成"按键生效"。
      **给错数据比没数据更糟。**
      改成看"标记是不是比 logs/.launch_stamp 更新"之后，rm 成败就无所谓了。

    这里用一个**假的 love.aarch64**（就是一个 shell 脚本）分别模拟
    「按键退出」「跑满时长」「启动失败」三种情形。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
LOVE_MSG = os.path.join(APP_SRC, "love_msg.sh")

# ★ 只留 msys /usr/bin:/bin 相关目录 —— 排除 Windows 的 System32。
#   那里也有个 timeout.exe，但它要的是 /T 参数、语义完全不同，
#   love_msg.sh 的 `command -v timeout` 会误判成"有 timeout"。
#   真机（BusyBox）没这问题，这里只是为了让测试环境干净。
#
# ★ 找 bash 这件事交给 _shell（原来硬编码 PortableGit 路径，
#   换台机器/换个版本就 FileNotFoundError）。同时它会**剥掉宿主注入的
#   BASH_ENV 和 BASH_FUNC_RM%%** —— 后者会把 `rm` 换成安全删除包装器，
#   而 love_msg.sh 正是靠 rm 清退出标记的，不剥掉就不是在测 BusyBox 行为。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _shell          # noqa: E402

BASH = _shell.BASH or "bash"
GITROOT = _shell.GITROOT or ""

_RESTRICTED = [os.path.join(GITROOT, "usr", "bin"),
               os.path.join(GITROOT, "bin"),
               os.path.join(GITROOT, "mingw64", "bin")]
ENV = _shell.env(with_path=False)
ENV["PATH"] = os.pathsep.join([p for p in _RESTRICTED if p and os.path.isdir(p)])

if not _shell.HAVE_COREUTILS:
    print(f"!! 警告：找到的 bash 缺 coreutils（{_shell.WHY}）—— "
          f"本节依赖 `command -v timeout`，结果不可信。")

results = []


def check(label, cond, detail=""):
    results.append((cond, label, detail))
    print("%s %-54s %s" % ("OK  " if cond else "FAIL", label, detail))


# 三种"假 LÖVE"行为
LOVE_FLAG = """#!/bin/sh
# 模拟：msgbox 收到输入后退出了（写标记 + exit 0）
mkdir -p "$RGDS_TT_ROOT/logs" 2>/dev/null
printf '2026-09-20 08:00:00 input=机身按键 BTN_A elapsed=2.31\\n' \\
    > "$RGDS_TT_ROOT/logs/input_seen.flag" 2>/dev/null
exit 0
"""

LOVE_QUIET = """#!/bin/sh
# 模拟：没人操作，跑满时长后自己退了（不写标记）
exit 0
"""

# ★ "陈旧标记"必须这样造 —— 光靠预埋文件是**测不出来**的：
#   love_msg.sh 起窗前会 `rm -f "$FLAG_APP"`，rm 成功的话预埋的文件就没了，
#   "有标记但早于本轮"这条诊断永远不会被触发。
#   （这正好解释了为什么本节以前在**被污染的环境**里能过：
#     宿主注入的 BASH_FUNC_RM%% 把 rm 换成了安全删除包装器，rm 静默失败，
#     预埋的标记活了下来 → 那条诊断被打印 → 断言通过。
#     环境一干净、rm 真的生效，假绿灯就露馅了。**容错和知道自己在容错，是两件事。**）
#
#   所以这里让"假 LÖVE"在运行期间**写一个 mtime 在过去的标记**，
#   精确复现 rm 失败时的真实局面，再由脚本的 `-nt` 判据拒绝采信。
LOVE_STALE = """#!/bin/sh
mkdir -p "$RGDS_TT_ROOT/logs" 2>/dev/null
cd "$RGDS_TT_ROOT/logs" 2>/dev/null || exit 0
printf '2026-09-20 07:00:00 input=上一轮遗留 elapsed=1.00\\n' > input_seen.flag
touch -t 202609200700 input_seen.flag 2>/dev/null
exit 0
"""

LOVE_FAIL = """#!/bin/sh
# 模拟：LÖVE 起不来
echo "love: cannot open display" >&2
exit 3
"""


_CASE_N = [0]


def make_app(tmp, love_body):
    """每个用例一个独立目录。

    ⚠️ 不能复用同一个目录：love_msg.sh 的诊断日志是 **append** 的，
       复用会让上一用例的日志混进来，出现"B 用例的日志里有 A 用例判定"
       这种假失败。这个坑本地踩过一次。

    ⚠️⚠️ 第四轮以后必须同时放一份 **main.lua**：
       msgbox 已从"独立游戏目录 <app>/msgbox"改成"<app> 里的应用模块"，
       love_msg.sh 起窗前会 `[ -r "$APP_DIR/main.lua" ] || exit 1`（静默退出 1）。
       夹具不跟着改，测的就不是退出码契约，而是"缺 main.lua 时静默退出 1"
       这条分支 —— 表现为 10 项全红、日志为空，很容易被误读成"代码坏了"。
    """
    _CASE_N[0] += 1
    app = os.path.join(tmp, "case%d" % _CASE_N[0], "RGDS Suwayomi")
    os.makedirs(os.path.join(app, "runtime", "libs.aarch64"), exist_ok=True)
    os.makedirs(os.path.join(app, "logs"), exist_ok=True)
    love = os.path.join(app, "runtime", "love.aarch64")
    with open(love, "w", newline="\n", encoding="utf-8") as f:
        f.write(love_body)
    os.chmod(love, 0o755)
    shutil.copy2(LOVE_MSG, os.path.join(app, "love_msg.sh"))
    # ★ 分发器入口（用随包发的真件，保证"有什么文件就不该缺什么"这条也被覆盖）
    shutil.copy2(os.path.join(APP_SRC, "main.lua"),
                 os.path.join(app, "main.lua"))
    body = os.path.join(app, "体.txt")   # 顺带测一下非 ASCII 文件名
    with open(body, "w", encoding="utf-8") as f:
        f.write("测试正文\n")
    return app, body


def run(app, body, pre_flag=False):
    logs = os.path.join(app, "logs")
    os.makedirs(logs, exist_ok=True)
    flag = os.path.join(logs, "input_seen.flag")
    if os.path.exists(flag):
        os.remove(flag)
    if pre_flag:
        # ★ 埋一个"上一轮遗留"的标记 —— 必须被识别出来并**拒绝采信**。
        #   故意把 mtime 设成 10 分钟前，模拟真实的陈旧文件。
        with open(flag, "w", encoding="utf-8") as f:
            f.write("2026-09-20 07:00:00 input=上一轮遗留 elapsed=1.00\n")
        old = time.time() - 600
        os.utime(flag, (old, old))

    logf = os.path.join(app, "run.log")
    env = dict(ENV)
    env["RGDS_APP_DIR"] = app
    env["RGDS_TT_ROOT"] = app
    env["RGDS_MSG_LOG"] = logf

    r = subprocess.run([BASH, os.path.join(app, "love_msg.sh"), body,
                        "测试标题", "4"],
                       env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    out = (r.stdout or "") + (r.stderr or "")
    log = ""
    if os.path.exists(logf):
        with open(logf, encoding="utf-8", errors="replace") as f:
            log = f.read()
    return r.returncode, out, log, os.path.exists(flag)


print("=" * 84)
print("love_msg.sh 退出码契约测试")
print("  目的：按键退出（存活短）不能被误判成「没出窗口」")
print("=" * 84)
print()
print("  注：每跑一次 love_msg.sh 要 ~10s（Windows msys 每次起外部进程 1~2s），")
print("      真机 BusyBox 没这开销。所以用例合并在 4 次调用里。")
print()

TMP = tempfile.mkdtemp(prefix="rgds_lovemsg_")

# ---------------------------------------------------------------------------
print()
print("--- A. 按键退出：存活很短，但必须判成功（退出码 10）---")
app, body = make_app(TMP, LOVE_FLAG)
rc, out, log, flag = run(app, body)
check("A1 退出码 10（= 窗口出现过 + 捕获到输入）", rc == 10, "rc=%s" % rc)
check("A2 日志明确指出是本轮输入触发的退出",
      "本轮" in log and "输入触发" in log,
      [l for l in log.splitlines() if "输入触发" in l][:1])
check("A3 日志判定为「按键/触摸有效」",
      "按键/触摸有效" in log,
      [l for l in log.splitlines() if "判定" in l][:1])
check("A4 stdout 回传 RGDS_INPUT_SEEN=1 供人工核对",
      "RGDS_INPUT_SEEN=1" in out, out.strip()[:60])

# ---------------------------------------------------------------------------
# ★ B 同时覆盖两件事：
#    ① 无人操作 → 判"窗口出现过但没人操作"（退出码 0）
#    ② **预先埋一个 10 分钟前的陈旧标记** → 必须被拒绝采信，不能冒充"按键生效"
print()
print("--- B. 无人操作 + 陈旧标记（★ 最关键的一条）---")
print("      两种造法都覆盖：① 预埋一个（脚本 rm 成功就删掉）")
print("                      ② 运行期间写入一个 mtime 在过去的（rm 失败时的真实局面）")
app, body = make_app(TMP, LOVE_STALE)
rc, out, log, flag = run(app, body, pre_flag=True)
check("B1 退出码 0（不是 10 —— 本轮没人按过）", rc == 0, "rc=%s" % rc)
check("B2 判定为「窗口出现过，但没人操作」",
      "没人操作" in log,
      [l for l in log.splitlines() if "判定" in l][:1])
check("B3 ★ 陈旧标记没有把本轮误报成「输入触发」",
      "本轮**输入触发" not in log and "本轮输入触发" not in log,
      [l for l in log.splitlines() if "输入触发" in l][:1] or "（无，正确）")
check("B4 明确记下「有标记但早于本轮」",
      "早于本轮" in log,
      [l for l in log.splitlines() if "早于本轮" in l][:1] or "（缺这条诊断）")

# ---------------------------------------------------------------------------
print()
print("--- C. LÖVE 起不来 → 必须判失败 ---")
app, body = make_app(TMP, LOVE_FAIL)
rc, out, log, flag = run(app, body)
check("C1 退出码非 0 且非 10（真失败不能被吞掉）",
      rc != 0 and rc != 10, "rc=%s" % rc)
check("C2 日志判定为「失败」", "失败" in log,
      [l for l in log.splitlines() if "判定" in l][:1])

# ---------------------------------------------------------------------------
print()
print("--- D. 找不到完整 LÖVE 运行时 → 明确报错，不静默 ---")
app, body = make_app(TMP, LOVE_FLAG)
# 把 libs.aarch64 删掉，制造"收养不完整"的经典故障
shutil.rmtree(os.path.join(app, "runtime", "libs.aarch64"))
rc, out, log, flag = run(app, body)
check("D1 缺 libs.aarch64 → 退出码 2（找不到可用运行时）", rc == 2, "rc=%s" % rc)
check("D2 日志点明需要 love.aarch64 + libs.aarch64 成对",
      "libs.aarch64" in log,
      [l for l in log.splitlines() if "libs" in l][:1])

# ---------------------------------------------------------------------------
print()
print("=" * 84)
# 清理（tempfile 在 Windows 上偶发占用，失败不影响结论）
try:
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass

failed = [r for r in results if not r[0]]
if failed:
    print("失败 %d 项：" % len(failed))
    for _, name, detail in failed:
        print("  - %s   %s" % (name, detail))
    sys.exit(1)
print("全部 %d 项通过 ✓" % len(results))
