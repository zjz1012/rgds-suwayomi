#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立性测试：证明 RGDS Suwayomi 在「卡上只有它自己」时也能跑起来。

为什么非测不可
--------------
用户的要求原话：

    「我只是借用他的逻辑，但是不可能也用他的程序，他跟我不是一个团队开发者。
      你需要把必须运行文件移植进去，并且变成我这个项目的。」

所以"不依赖任何别的 Port"不是一句注释，是一条**契约**。但这件事光靠
`grep Balatro` 是守不住的 —— 静态检查只能证明"现在文本里没有那个名字"，
证明不了"运行时不会去别的目录找东西"。

    ★ 2026-09-21：静态零匹配之后，`launch.sh` 里其实还留着整套
      「扫 BalatroDual → 扫 任意 Port/*/runtime → 把借来的拷回来收养」，
      只是名字被换掉了。**名字查不出来的依赖，要靠行为才查得出来。**

测法（诱饵法）
--------------
造一张假卡，`Ports/` 下除了自己，**故意**放几个"看起来可用"的诱饵：

    DecoyPort/            陌生 Port，runtime 齐全
    BalatroDual/          直接用小丑牌的名字
    RGDS TouchTest/       用本项目自己的旧名

诱饵的 `love.aarch64` 都是一个 shell stub —— **一旦被调用就写一个标记文件**。
跑完只要标记文件没出现，就说明它压根没去碰别人。

反向验证（这条才是关键）
------------------------
光测"正常时用自带的"不够 —— 还得测「**自带的坏了会怎样**」：

    B) 删掉自带 runtime        -> 必须失败(exit 2)，且**不许**去借诱饵
    C) 自带 runtime 只剩启动器  -> 同上（只认 love.aarch64 不算数，见 love_dir_ok）

如果 B/C 里它成功启动了，说明它偷偷借了别人的 —— 那就不叫独立。
**宁可失败也不去借**，才是真正的自包含。
"""
import os
import shutil
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_PORTS = os.path.join(BASE, "package", "Ports")
SRC_ENTRY = os.path.join(SRC_PORTS, "RGDS Suwayomi.sh")
SRC_APP = os.path.join(SRC_PORTS, "RGDS Suwayomi")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _shell          # noqa: E402

BASH = _shell.BASH or "bash"

# 诱饵的 love 被调用时会写这个（放在卡根目录，方便检查）
STUB = (
    "#!/bin/sh\n"
    'printf "STUB-CALLED name=%s argv1=%s argv2=%s\\n" "$(basename "$(dirname "$(dirname "$0")")")" "$1" "$2"\n'
    'printf "called\\n" > "$(dirname "$0")/../CALLED.txt" 2>/dev/null\n'
    "exit 0\n"
)

# 自带 runtime 的 love 换成 stub：写进程序自己的 logs/，用来确认"真的调用了它"
SELF_STUB = (
    "#!/bin/sh\n"
    'printf "argv1=%s argv2=%s\\n" "$1" "$2" > "$(dirname "$0")/../logs/SELF_LOVE_CALLED.txt" 2>/dev/null\n'
    "exit 0\n"
)

results = []


def check(label, cond, detail=""):
    results.append((cond, label, detail))
    print("%s %-58s %s" % ("OK  " if cond else "FAIL", label, detail))


def make_decoy(ports, name):
    """造一个 runtime 齐全的诱饵 Port。"""
    rt = os.path.join(ports, name, "runtime")
    os.makedirs(os.path.join(rt, "libs.aarch64"))
    with open(os.path.join(rt, "love.aarch64"), "w", encoding="utf-8", newline="\n") as f:
        f.write(STUB)
    with open(os.path.join(rt, "libs.aarch64", "liblove-11.5.so"), "w",
              encoding="utf-8", newline="\n") as f:
        f.write("placeholder\n")
    return rt


def build_card(mode):
    """造一张隔离卡。mode: 'self' | 'no_runtime' | 'skinny'

    ★ 全程零删除：每轮 mkdtemp 开新目录（本机 os.remove 会被接管成"移入回收站"，
      目标被别的进程攥着句柄时会抛 OSError 把脚本带死）。
    """
    card = tempfile.mkdtemp(prefix="iso_card_", dir="F:/Temp" if os.path.isdir("F:/Temp") else None)
    ports = os.path.join(card, "Ports")
    os.makedirs(ports)

    # 只有自己 —— 故意不拷任何别的 Port
    shutil.copy2(SRC_ENTRY, ports)

    def _skip_rt(_dir, names):
        return ["runtime"] if os.path.basename(_dir) == "RGDS Suwayomi" else []

    app = os.path.join(ports, "RGDS Suwayomi")
    shutil.copytree(SRC_APP, app, ignore=_skip_rt)

    # 诱饵三个：陌生 Port / 小丑牌 / 本项目旧名
    for n in ("DecoyPort", "BalatroDual", "RGDS TouchTest"):
        make_decoy(ports, n)

    # 自带 runtime
    if mode != "no_runtime":
        rt = os.path.join(app, "runtime")
        os.makedirs(rt)
        if mode != "skinny":            # skinny = 只有启动器、没有库
            os.makedirs(os.path.join(rt, "libs.aarch64"))
            with open(os.path.join(rt, "libs.aarch64", "liblove-11.5.so"), "w",
                      encoding="utf-8", newline="\n") as f:
                f.write("placeholder\n")
        with open(os.path.join(rt, "love.aarch64"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(SELF_STUB)
    return card, app


def run_launcher(app):
    env = _shell.env().copy()
    for k in ("RGDS_TT_LOVE", "RGDS_TT_ROOT", "RGDS_APP_DIR"):
        env.pop(k, None)
    env["RGDS_TT_APP"] = "suwayomi"
    try:
        return subprocess.run([BASH, os.path.join(app, "launch.sh")],
                              capture_output=True, text=True, env=env, cwd=app,
                              timeout=300)
    except subprocess.TimeoutExpired:
        return type("R", (), {"returncode": -9, "stdout": "", "stderr": "TIMEOUT"})()


def read_log(app):
    """bash 写进 latest-path.txt 的是 MSYS 形式的路径（/tmp/... 或 /f/...），
    Windows 侧不能直接 open —— 只取文件名，拼回 Python 侧的 logs/。"""
    lp = os.path.join(app, "logs", "latest-path.txt")
    if not os.path.exists(lp):
        return ""
    p = open(lp, encoding="utf-8", errors="replace").read().strip()
    name = p.replace("\\", "/").rstrip("/").split("/")[-1]
    q = os.path.join(app, "logs", name)
    if not os.path.exists(q):
        return ""
    return open(q, encoding="utf-8", errors="replace").read()


def decoy_called(card):
    """返回被调用过的诱饵名字列表。"""
    hit = []
    for n in ("DecoyPort", "BalatroDual", "RGDS TouchTest"):
        if os.path.exists(os.path.join(card, "Ports", n, "CALLED.txt")):
            hit.append(n)
    return hit


def third_party_in_log(log):
    low = log.lower()
    return [w for w in ("balatro", "小丑牌", "decoyport", "touchtest") if w in low]


print("=" * 100)
print("A) 自带 runtime 完整 + 旁边放着 3 个「可用的」诱饵 Port")
print("=" * 100)
card, app = build_card("self")
r = run_launcher(app)
log = read_log(app)
love = [l for l in log.split("\n") if l.startswith("[launcher] love=")]
print("  launch.sh 退出码 = %s" % r.returncode)
for l in love:
    print("  " + l)
print()

check("A1 运行时取自**卡内自带**那份",
      bool(love) and os.path.basename(card) in love[0],
      (love[0].split("=", 1)[1] if love else "缺 love= 行"))
hit = decoy_called(card)
check("A2 三个诱饵 Port **一次都没被碰**", not hit, ("被调用了: %s" % hit) if hit else "")
check("A3 日志里零第三方名（balatro/小丑牌/decoy/touchtest）",
      not third_party_in_log(log), str(third_party_in_log(log)[:3]))
mark = os.path.join(app, "logs", "SELF_LOVE_CALLED.txt")
check("A4 自带运行时**真的被调用**了",
      os.path.exists(mark),
      (open(mark, encoding="utf-8").read().strip() if os.path.exists(mark)
       else "未调用（Windows 上 shell 执行位限制）"))
sm = os.path.join(app, "logs", "RGDS_Suwayomi_log.txt")
sml = ""
if os.path.exists(sm):
    sml = [l for l in open(sm, encoding="utf-8", errors="replace").read().split("\n")
           if l.startswith("LÖVE 运行时")]
check("A5 回传日志的「LÖVE 运行时」也指向卡内",
      bool(sml) and os.path.basename(card) in sml[0],
      (sml[0][:78] if sml else "缺"))

print()
print("=" * 100)
print("B) ★ 反向：**删掉**自带 runtime —— 必须失败，且不许去借诱饵")
print("=" * 100)
card_b, app_b = build_card("no_runtime")
rb = run_launcher(app_b)
log_b = read_log(app_b)
print("  launch.sh 退出码 = %s（期望 2）" % rb.returncode)
for l in log_b.split("\n"):
    if "找不到" in l or "已尝试" in l:
        print("  " + l)
print()

check("B1 缺运行时 -> 正确失败（exit 2）", rb.returncode == 2, "rc=%s" % rb.returncode)
hitb = decoy_called(card_b)
check("B2 ★★ 失败时也没去借小丑牌/别的 Port（诱饵零调用）",
      not hitb, ("★ 借了: %s" % hitb) if hitb else "宁可失败 —— 真正的自包含")
check("B3 失败提示写明只试过「自带 / 环境变量 / 系统 love」",
      "已尝试" in log_b and "系统 love" in log_b)

print()
print("=" * 100)
print("C) 自带 runtime 只有瘦启动器、没有 libs.aarch64/ —— 也必须判失败")
print("=" * 100)
card_c, app_c = build_card("skinny")
rc_ = run_launcher(app_c)
log_c = read_log(app_c)
print("  launch.sh 退出码 = %s（期望 2）" % rc_.returncode)
print()
check("C1 只有 love.aarch64、没有 libs/ -> 正确拒绝启动", rc_.returncode == 2,
      "rc=%s" % rc_.returncode)
hitc = decoy_called(card_c)
check("C2 同样没去借诱饵", not hitc, str(hitc) if hitc else "")

if not _shell.HAVE_COREUTILS:
    print()
    print("!! 警告：找到的 bash 缺 coreutils（%s）—— 结果可能不可信。" % _shell.WHY)

print()
print("=" * 100)
n_ok = sum(1 for c, _, _ in results if c)
n_bad = len(results) - n_ok
print("通过 %d / 失败 %d / 共 %d 项" % (n_ok, n_bad, len(results)))
print("=" * 100)
sys.exit(1 if n_bad else 0)
