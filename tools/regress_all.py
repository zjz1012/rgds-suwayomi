#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完全部测试套件，输出一张总表。

为什么需要一个统一入口
----------------------
套件已经有二十多个（测试 + 静态检查），散着跑很容易漏掉一两个
（★ 不写死数字：每加一个套件就过时一次。总数看末尾汇总表里的「套件数」）
—— 而漏掉的那个往往正是被改动影响到的那一个。这个脚本负责：

  1. 用 tools/run.py 逐个跑（它解决本机 "PowerShell 把中文输出转成乱码" 的问题）
  2. 解析每个套件的通过/失败/退出码
  3. 汇总成一张表 + 一份 TSV 给机器读
  4. 任何一项失败就返回非 0

用法：
    python tools/regress_all.py [输出目录]
默认输出到 /tmp（= F:\\Temp），文件名 rgds_<套件>.txt。
"""
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(BASE, "tools")
PY = sys.executable

APP_REL = os.path.join("package", "Ports", "RGDS Suwayomi")

# (套件文件名, 运行参数)
#   ★ 参数里**不要**自己写 `--`：分隔符由 run_suite 统一加。
#     写重了会变成 `-- -- <路径>`，run.py 只吃掉第一个，
#     结果 "--" 被当成待扫描文件 -> lint 报「[FAIL] -- 文件不存在」，
#     看起来像代码有问题，其实是命令拼错了。
SUITES = [
    ("test_json.py", []),
    ("test_lua51lint.py", []),
    ("test_static_checks.py", []),
    ("test_store.py", []),
    ("test_net.py", []),
    # ★ 第二十二轮加：异步网络层。实机「整个界面会卡死」的根子就在
    #   "socket.http 在主线程里同步跑"，这个套件专守那一层
    #   （后台自检 / 优雅回退 / 协程挂起 / 图片解码闸门）。
    ("test_net_async.py", []),
    ("test_api.py", []),
    ("test_imagecache.py", []),
    # ★ 第二十五轮加：压力与资源上限审计。前 22 个套件测"功能对不对"，
    #   这一个测"用久了会不会烂"（内存记账漂移 / 表只涨不落 /
    #   磁盘缓存只写不删 / 日志无轮转 / 热路径上写文件）。
    #   手法是把 fetch/decode/exists/remove/now 全换成替身，
    #   再**手工复算**一份正确答案跟模块自己的记账对。
    ("test_stress.py", []),
    ("test_evdev_keys.py", []),
    ("test_evdev_touch.py", []),
    ("test_input.py", []),
    ("test_screen.py", []),
    ("test_ui.py", []),
    ("test_dispatch.py", []),
    ("test_msgbox.py", []),
    ("test_love_msg_flag.py", []),
    # ★ 第二十一轮加：独立性（诱饵法）。用户的契约是
    #   「不依赖卡上任何别的 Port」，这条只能靠行为验证。
    ("test_isolation.py", []),
    ("test_agent_keys.py", []),
    ("test_reader.py", []),
    ("test_suwayomi.py", []),
    ("test_fonts.py", []),
    # 静态检查
    ("lua51lint.py", [APP_REL]),
    ("check_cjk_quotes.py", ["tools", APP_REL]),
]

# ★ 有的套件（lua51lint.py / check_cjk_quotes.py）把结论写成 `[OK] 文件名`，
#   行首是方括号。不认这种写法的话，它们的通过数会被统计成 0
#   —— 退出码还能兜住"红"，但汇总表会显示成"这个套件根本没跑"，
#   而"没跑"和"跑了且全过"在表上长得一模一样，正是最容易骗过人的那种。
OK_RE = re.compile(r"^\[?(OK|PASS)\]?\b")
FAIL_RE = re.compile(r"^\[?(FAIL|ERROR)\]?\b")
EXIT_RE = re.compile(r"^---- exit=(-?\d+) ----$")


def run_suite(name, extra, outdir):
    target = os.path.join("tools", name)
    out = os.path.join(outdir, "rgds_%s.txt" % name.replace(".py", ""))
    cmd = [PY, os.path.join("tools", "run.py"), target, out]
    cmd += (["--"] if extra else []) + extra
    proc = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True)
    try:
        with open(out, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return {"name": name, "rc": proc.returncode, "passed": 0, "failed": 0,
                "err": "读不到报告：%s" % e, "out": out}

    passed = failed = 0
    fails = []
    rc = None
    for line in text.splitlines():
        if OK_RE.match(line):
            passed += 1
        elif FAIL_RE.match(line):
            failed += 1
            fails.append(line.strip()[:110])
        m = EXIT_RE.match(line)
        if m:
            rc = int(m.group(1))
    return {"name": name, "rc": rc if rc is not None else proc.returncode,
            "passed": passed, "failed": failed, "fails": fails, "out": out}


def main():
    outdir = sys.argv[1] if len(sys.argv) > 1 else (
        "F:/Temp" if os.path.isdir("F:/Temp") else "/tmp")
    rows = []
    for name, extra in SUITES:
        if not os.path.exists(os.path.join(TOOLS, name)):
            rows.append({"name": name, "rc": -1, "passed": 0, "failed": 0,
                         "fails": ["套件文件不存在"], "out": ""})
            print("跳过（不存在）：%s" % name, flush=True)
            continue
        print("跑 %s ..." % name, flush=True)
        rows.append(run_suite(name, extra, outdir))

    lines = []
    lines.append("%-26s %7s %7s %6s" % ("套件", "通过", "失败", "退出码"))
    lines.append("-" * 52)
    tp = tf = bad = 0
    for r in rows:
        tp += r["passed"]
        tf += r["failed"]
        if r["rc"]:
            bad += 1
        lines.append("%-26s %7d %7d %6s" % (r["name"], r["passed"], r["failed"],
                                            r["rc"]))
        for f in r.get("fails", [])[:12]:
            lines.append("      %s" % f)
    lines.append("-" * 52)
    lines.append("合计：通过 %d / 失败 %d / 异常套件 %d / 套件数 %d"
                 % (tp, tf, bad, len(rows)))
    report = "\n".join(lines)

    path = os.path.join(outdir, "rgds_ALL.txt")
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(report + "\n")
    except OSError:
        path = "(写不进去)"
    sys.stdout.write(report + "\n\n汇总已写到 %s\n" % path)
    return 1 if (tf or bad) else 0


if __name__ == "__main__":
    sys.exit(main())
