#!/usr/bin/env python3
"""RGDS Plus Ports 包 —— 交付前一键回归。

把原先散落在多处的检查合成一条命令，避免"忘了跑某一项"。

覆盖（★ 分节详述版：每节说明它守什么，并支持单项跳过开关）：

★ 本清单**不是**全量 —— 它只有 17 节。其余套件
  （test_json / test_store / test_api / test_imagecache / test_stress /
   test_evdev_touch / test_ui / test_isolation / test_static_checks /
   test_lua51lint / check_cjk_quotes 等）在 tools/regress_all.py 里
  一次跑完。交付前**两个都要跑**：这里独有的是变异探针与打包。
  ★ 原来这里写的是「覆盖（…全量）」，而它其实只覆盖一部分 ——
    "全量"这个词最危险的地方是**让人不去跑另一个入口**。

  1. Shell 语法（bash -n）
  2. Lua 编译（luacheck.py）—— 有一项缺文件就报错，不静默跳过
  3. ioctl 编码与内核定义一致（check_ioctl.py）
  4. 输入层行为（test_input.py）
     —— ★ 默认纯触摸：按键通路关着、**但扫描照做**；塞 BTN_A 也不该关闭界面
  5. rgds_evdev 设备发现与按键过滤（test_evdev_keys.py）
     —— 电源键/触摸绝不能当按键设备打开
  6. display_agent 读键行为（test_agent_keys.py）
  7. msgbox 端到端输入分发 + 退出标记契约（test_msgbox.py）
     —— 触摸必须能关；★ 到点退出不该写"输入标记"
  8. ★ 双屏布局（test_screen.py）—— 界面必须搬到手指所在的那块屏
  9. ★ 应用分发器（test_dispatch.py）—— 一个目录多个应用 + 出错要画错误屏
 10. ★ 网络层（test_net.py）—— 不猜业务字段、状态码翻译要诚实
 11. ★★ 异步网络层（test_net_async.py）—— 第二十二 / 二十四轮
     —— 后台自检（能不能 require("socket.http")、ImageData 传不传得回来
        是**两个**问题）/ 自检不过就静默回退同步（宁可慢，不可废）/
        net 层的协程挂起（api.lua 一行不改就是靠它）/ 图片解码三闸门 /
        ★ 第二十四轮：abandon() —— 取消时把在途请求丢掉，
        别让被放弃的件回来还登记进 done（那会让"已取消"看起来像"请求还在跑"）
 12. ★ 阅读器骨架（test_reader.py）—— 按钮命中 / 两个退出入口 / 结果落盘
 13. ★★ Suwayomi 正式应用（test_suwayomi.py）
     —— 一步一帧的任务泵 / 401 自动重登（只一次，不转圈）/
        章节图"0 页就再等一会儿" / 阅读器翻页与拖动 / 界面画在下屏 /
        报告与诊断落盘 / 坏输入不崩
        ★ 第二十四轮：取消任务（U1–U17）—— 摘任务 + 丢在途，
        取消后 90 帧不再推进（不摘任务的话过一会儿自己进阅读器）；
        没有异步后端时只试 1 次、超时压到 ≤6 秒、且文案不骗人
 14. ★★★ 变异探针（mutate_suwayomi.py）
     —— 把 suwayomi.lua 逐条改坏（方向变换 W/H 颠倒、触摸逆变换写错、
        两块屏画同一页、改了方向不重建视图……），要求每一条都被
        **指定的**断言抓到。没有它，"测试全绿"和"测试是摆设"分不清。
 15. ★★ 中文字体（test_fonts.py）
     —— 阶梯顺序（随包 > 系统 > LÖVE 默认）/ 系统字体必须走 FileData
        （绝对路径过不了沙箱）/ 每一处 newFont 都在 pcall 里 /
        ★ 随包字体真的带汉字与假名的字形（防"忘了把 fonts/ 打进包"）
 16. love_msg.sh 退出码契约（test_love_msg_flag.py）
     ⚠️ 这一节最慢（Windows 上每次起外部进程 1~2s，4 次调用约 2 分钟）
 17. 打包 + ZIP 与展开目录同源校验（pack.py）

★ 想跳过最慢的第 15 节：设 RGDS_SKIP_SLOW=1
★ 想跳过第 14 节（它会把每条变异各跑一遍测试，是全量回归里第二慢的）：
  设 RGDS_SKIP_MUT=1
  ★ 这里**故意不写条数** —— 变异一直在加，写了就过时（已经过时过两回）。
    条数请以 `mutate_suwayomi.py` 跑出来的那一行为准。
"""
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _shell          # noqa: E402  —— 统一找 bash + 剥掉宿主注入的 BASH_ENV

PY = sys.executable

# ★ 第十五轮：入口合并成一个，这份清单也要跟着缩。
#   留着已删除的路径不会"什么都不发生" —— bash -n 一个不存在的文件返回非 0，
#   于是回归在第 1 节就红，报的还是"文件不存在"这种和被测代码无关的错。
SHELLS = [
    "package/Ports/RGDS Suwayomi.sh",
    "package/Ports/RGDS Suwayomi/launch.sh",
    "package/Ports/RGDS Suwayomi/notify.sh",
    "package/Ports/RGDS Suwayomi/display_agent.sh",
    "package/Ports/RGDS Suwayomi/love_msg.sh",
]

failures = []


def section(title):
    print()
    print("=" * 84)
    print(title)
    print("=" * 84)


def run(label, cmd, cwd=None, retries=0):
    """retries>0 用于时序敏感的测试：Windows 上进程开销抖动大，
    偶尔超出容差属噪声，重试一次以区分'真失败'和'抖动'。"""
    for attempt in range(retries + 1):
        print()
        suffix = f"（第 {attempt + 1} 次）" if retries else ""
        print(f"--- {label}{suffix} ---")
        r = subprocess.run(cmd, cwd=cwd or BASE, shell=isinstance(cmd, str),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=_shell.env())
        out = (r.stdout or "") + (r.stderr or "")
        # 过滤掉 Windows Git-Bash 的 shim 噪音
        lines = [ln for ln in out.splitlines()
                 if "shell-runtime-bash-env.sh" not in ln
                 and "command not found" not in ln
                 and "null directory" not in ln]
        text = "\n".join(lines)
        if r.returncode == 0:
            print(text)
            return True
        if attempt < retries:
            # 只在最后一遍才把失败输出打全，避免刷屏
            print("（本次未过，重试中……）")
            continue
        print(text)
        failures.append(label)
        return False
    return False


section("0/17  Shell 环境自检（★ 找不到能用的 bash 就别往下跑）")
print(_shell.report())
if not _shell.BASH:
    print("!! 找不到任何 bash.exe —— 后面所有 shell 相关的检查都做不了。")
    failures.append("找不到 bash")
if not _shell.HAVE_COREUTILS:
    print(f"!! 找到的 bash 缺 coreutils（{_shell.WHY}）。")
    print("   第 12 节靠 `command -v timeout` 判断 BusyBox 行为，会测不出真东西。")

section("1/17  Shell 语法检查")
for f in SHELLS:
    p = os.path.join(BASE, f)
    r = subprocess.run([_shell.BASH, "-n", p], capture_output=True, text=True,
                       env=_shell.env())
    status = "OK  " if r.returncode == 0 else "FAIL"
    print(f"{status} {f}")
    if r.returncode != 0:
        print(r.stderr)
        failures.append(f"bash -n {f}")

section("2/17  Lua 编译检查")
run("luacheck", [PY, os.path.join(BASE, "tools", "luacheck.py")])

section("3/17  ioctl 编码核对")
run("check_ioctl", [PY, os.path.join(BASE, "tools", "check_ioctl.py")])

section("4/17  输入层行为（★ 默认纯触摸：按键关、扫描照做）")
run("test_input", [PY, os.path.join(BASE, "tools", "test_input.py")])

section("5/17  evdev 设备发现与按键过滤（别把电源键当按键设备打开）")
run("test_evdev_keys", [PY, os.path.join(BASE, "tools", "test_evdev_keys.py")])

section("6/17  display_agent 读键行为")
# 时序敏感，允许重试一次（Windows 进程开销抖动）
run("test_agent_keys", [PY, os.path.join(BASE, "tools", "test_agent_keys.py")],
    retries=1)

section("7/17  msgbox 端到端输入分发 + 退出标记契约")
run("test_msgbox", [PY, os.path.join(BASE, "tools", "test_msgbox.py")])

section("8/17  ★ 双屏布局：界面必须画在手指所在的那块屏")
# test_screen 里没有外部进程，纯 Lua 语义，不需要重试
run("test_screen", [PY, os.path.join(BASE, "tools", "test_screen.py")])

section("9/17  ★ 应用分发器（一个目录多个应用；出错必须画错误屏）")
run("test_dispatch", [PY, os.path.join(BASE, "tools", "test_dispatch.py")])

section("10/17 ★ 网络层（不猜业务字段、状态码翻译要诚实）")
run("test_net", [PY, os.path.join(BASE, "tools", "test_net.py")])

section("11/17 ★★ 异步网络层（请求不在主线程里跑 —— 实机「卡死」的根子）")
# ★ 这一节紧挨着 test_net：同一个模块的"同步语义"和"异步语义"放一起看，
#   哪一边被改动都能立刻对应上。
run("test_net_async", [PY, os.path.join(BASE, "tools", "test_net_async.py")])

section("12/17 ★ 阅读器（按钮命中 / 两个退出入口 / 结果落盘）")
run("test_reader", [PY, os.path.join(BASE, "tools", "test_reader.py")])

section("13/17 ★ Suwayomi 阅读器应用（任务泵 / 401 自救 / 双屏绘制）")
run("test_suwayomi", [PY, os.path.join(BASE, "tools", "test_suwayomi.py")])

section("14/17 ★★★ 变异探针（改坏实现，断言必须真的会红）")
if os.environ.get("RGDS_SKIP_MUT") == "1":
    print("（RGDS_SKIP_MUT=1，跳过）")
else:
    # 这一节自己会跑 1 遍基线 + 每一条变异各一遍，是全量回归里第二慢的
    # （条数不写死：它一直在涨，写死了就是下一条过时注释）
    run("mutate_suwayomi",
        [PY, os.path.join(BASE, "tools", "mutate_suwayomi.py")])

section("15/17 ★★ 中文字体（默认字体没有汉字 -> 整屏方框）")
run("test_fonts", [PY, os.path.join(BASE, "tools", "test_fonts.py")])

section("16/17 love_msg.sh 退出码契约（★ 最慢的一节，约 2 分钟）")
if os.environ.get("RGDS_SKIP_SLOW") == "1":
    print("（RGDS_SKIP_SLOW=1，跳过）")
else:
    run("test_love_msg_flag",
        [PY, os.path.join(BASE, "tools", "test_love_msg_flag.py")])

section("17/17 打包 + 同源校验")
run("pack", [PY, os.path.join(BASE, "tools", "pack.py")])

section("回归结论")
if failures:
    print(f"失败 {len(failures)} 项：")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过 ✓")
