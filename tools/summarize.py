#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 tools/run.py 产出的若干报告汇总成一张表（给 PowerShell 吞输出时用）。

用法：
    python tools/summarize.py F:/Temp/rgds_test_a.txt F:/Temp/rgds_test_b.txt ...
"""
import io
import os
import re
import sys

OK_RE = re.compile(r"^(OK|PASS)\b")
FAIL_RE = re.compile(r"^(FAIL|ERROR|X)\b")


def scan(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return {"path": path, "err": str(e)}
    passed = failed = 0
    fails = []
    rc = None
    for line in text.splitlines():
        if OK_RE.match(line):
            passed += 1
        elif FAIL_RE.match(line):
            failed += 1
            fails.append(line.strip())
        m = re.match(r"^---- exit=(-?\d+) ----$", line)
        if m:
            rc = int(m.group(1))
    return {"path": path, "passed": passed, "failed": failed,
            "fails": fails, "rc": rc}


def main():
    paths = sys.argv[1:]
    if not paths:
        sys.stderr.write("用法: summarize.py <报告文件>...\n")
        return 2
    rows = [scan(p) for p in paths]
    out = io.StringIO()
    total_p = total_f = 0
    bad = 0
    out.write("%-34s %6s %6s %5s\n" % ("报告", "通过", "失败", "退出码"))
    out.write("-" * 58 + "\n")
    for r in rows:
        name = os.path.basename(r["path"])
        if "err" in r:
            out.write("%-34s  -- 读取失败: %s\n" % (name, r["err"]))
            bad += 1
            continue
        total_p += r["passed"]
        total_f += r["failed"]
        if r["rc"]:
            bad += 1
        out.write("%-34s %6d %6d %5s\n" % (name, r["passed"], r["failed"],
                                           r["rc"]))
        for line in r["fails"][:20]:
            out.write("        %s\n" % line)
    out.write("-" * 58 + "\n")
    out.write("合计 通过 %d / 失败 %d / 异常套件 %d\n" % (total_p, total_f, bad))
    text = out.getvalue()
    with open(sys.argv[1] + ".summary.txt", "w", encoding="utf-8",
              newline="\n") as f:
        f.write(text)
    sys.stdout.write(text)
    return 0 if (total_f == 0 and bad == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
