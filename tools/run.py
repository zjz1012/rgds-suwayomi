#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用测试运行器：把子脚本的 stdout 原样落盘成 UTF-8 文件。

为什么需要它
------------
本机 PowerShell 把子进程输出经控制台代码页再编码，中文测试报告会变成
`鍦烘櫙 A锛?..` 这种乱码 —— 每次跑测试都要靠猜。而 `>` 重定向又会包成
UTF-16，同样难读。让 **Python 自己**把结果写成 UTF-8 是最省事的一条路。

用法
----
    python tools/run.py tools/test_net.py F:/Temp/out.txt
    python tools/run.py tools/lua51lint.py F:/Temp/out.txt -- "package/Ports/RGDS Suwayomi"

`--` 之后的参数会**原样传给被运行的脚本**（比如 lint 要指定扫哪个目录）。
退出码：透传被运行脚本的退出码（0=全绿，非 0=有失败）。
"""
import io
import os
import runpy
import sys
import traceback


def main():
    if len(sys.argv) < 3:
        sys.stderr.write("用法: run.py <脚本路径> <输出文件> [-- 脚本参数...]\n")
        return 2

    target, out_path = sys.argv[1], sys.argv[2]
    if not os.path.exists(target):
        sys.stderr.write("找不到脚本：%s\n" % target)
        return 2

    # `--` 之后的原样透传
    extra = []
    if "--" in sys.argv:
        extra = sys.argv[sys.argv.index("--") + 1:]

    # 让被运行脚本所在的目录可被 import（有些测试会 import 同级模块）
    target_dir = os.path.dirname(os.path.abspath(target))
    if target_dir not in sys.path:
        sys.path.insert(0, target_dir)

    buf = io.StringIO()
    real_stdout = sys.stdout
    real_stderr = sys.stderr
    real_argv = sys.argv
    rc = 0
    try:
        # ★ 必须把 argv 换掉：runpy.run_path **完全不碰 sys.argv**，
        #   于是 `run.py tools/lua51lint.py out.txt` 会让 lint 收到
        #   argv[1:]=["out.txt"]，把输出文件当成待扫描的 Lua 文件 ——
        #   报一堆无关的语法错，还会崩在跨盘 relpath 上。
        sys.argv = [target] + extra
        sys.stdout = buf
        sys.stderr = buf
        runpy.run_path(target, run_name="__main__")
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except BaseException:
        # 测试脚本自己崩了：把 traceback 也写进报告，别只留一个退出码
        traceback.print_exc(file=buf)
        rc = 1
    finally:
        sys.argv = real_argv
        sys.stdout = real_stdout
        sys.stderr = real_stderr

    text = buf.getvalue()
    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir and not os.path.isdir(out_dir):
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError:
            pass
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.write("\n---- exit=%d ----\n" % rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
