#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 rgds_screen.lua —— 双屏布局探测 + 触摸坐标映射。

为什么这个模块必须被单独测：

    "纯触摸"能不能成立，**全押在这一个判断上**。
    RGDS Plus 的触摸面板在下屏，Weston 默认把 1024x768 的窗口放在上屏 ——
    界面和手指不在同一块屏上，按钮永远点不到。
    而 LÖVE 这边没有"把窗口放到指定屏"的 API，只能开一个横跨两屏的
    2048x768 窗口（Balatro 就是这么做的）。

    但"能不能开出来"取决于 Weston 把两路 DSI 暴露成一个输出还是两个 ——
    这在本机**没有被验证过**。所以这里的重点是：
      * 拿不到双屏时**必须明确退回单屏并报警**，而不是假装成功
      * 阶梯重试的每一档都要被记录（卡上/日志里能看出卡在哪一档）
      * 坐标映射必须可逆（to_window / to_local 互逆）

做法：stub 一个可编程的 love.window/love.graphics，
      把 getDesktopDimensions / setMode / getDimensions 的返回值全部置于测试控制下。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "rgds_screen.lua")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
-- ★ 环境变量可控（理由同 test_input：lupa 里的 Lua 可能读不到 Python 改的 env）
_G.ENV = {}
os.getenv = function(k) return _G.ENV[k] end

_G.DESKTOP  = { 2048, 768 }     -- getDesktopDimensions 的返回值
_G.CUR      = { 2048, 768 }     -- 当前"窗口"实际尺寸
_G.MODE_HINT = {}               -- 第 n 次 setMode 之后，getDimensions 返回什么
_G.SETMODE_CALLS = {}

love = {}
love.window = {
  getDesktopDimensions = function()
    return _G.DESKTOP[1], _G.DESKTOP[2]
  end,
  setMode = function(w, h, flags)
    local idx = #_G.SETMODE_CALLS + 1
    _G.SETMODE_CALLS[idx] = {
      w = w, h = h,
      fullscreen = flags and tostring(flags.fullscreen) or "nil",
      fstype = flags and tostring(flags.fullscreentype) or "nil",
    }
    local hint = _G.MODE_HINT[idx]
    if hint then _G.CUR = { hint[1], hint[2] } else _G.CUR = { w, h } end
    return true
  end,
}
love.graphics = {
  getDimensions = function() return _G.CUR[1], _G.CUR[2] end,
}

package.preload["rgds_screen"] = assert(loadfile("__SRC__"))
"""

L.execute(STUB.replace("__SRC__", SRC.replace("\\", "/")))
L.execute("_G.SC = require('rgds_screen')")   # 挂成 Lua 全局，Lua 里才写得到

results = []


def reset(desktop, mode_hint=None, env=None):
    """重新造一个干净的 world 再 require（rgds_screen 有模块级状态）"""
    L.execute("_G.DESKTOP = { %d, %d }" % desktop)
    L.execute("_G.CUR = { %d, %d }" % desktop)
    L.execute("_G.SETMODE_CALLS = {}")
    if mode_hint:
        L.execute("_G.MODE_HINT = { %s }" % ", ".join(
            "{ %d, %d }" % (w, h) for w, h in mode_hint))
    else:
        L.execute("_G.MODE_HINT = {}")
    L.execute("_G.ENV = {}")
    for k, v in (env or {}).items():
        L.execute('_G.ENV["%s"] = "%s"' % (k, v))
    # rgds_screen 是模块级状态表，靠 reset() 清干净
    L.execute("SC.reset()")


def init(force=None):
    if force is None:
        L.execute("_G.ST = SC.init()")
    else:
        L.execute('_G.ST = SC.init("%s")' % force)
    return L.eval("_G.ST")


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<58} {actual!r} (期望 {expected!r})")
    return ok


def assert_true(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<58} {detail}")
    return bool(cond)


print("=" * 88)
print("场景 A：桌面是 2048x768（Weston 把两路 DSI 合成一个输出）→ 应该拿到双屏")
print("=" * 88)
reset((2048, 768))
init()
assert_eq("A1 mode", L.eval("SC.mode()"), "dual")
assert_eq("A2 is_dual()", L.eval("SC.is_dual()"), True)
assert_eq("A3 窗口宽 = 2048", L.eval("SC.win_w()"), 2048)
assert_eq("A4 窗口高 = 768", L.eval("SC.win_h()"), 768)
assert_eq("A5 下屏 x 偏移 = 1024（★ 触摸要加这个）", L.eval("SC.lower_rect().x"), 1024)
assert_eq("A6 下屏宽 = 1024", L.eval("SC.lower_rect().w"), 1024)
assert_true("A7 双屏时 warning() 必须为 nil（不该吓人）",
            L.eval("SC.warning()") is None, str(L.eval("SC.warning()")))
assert_eq("A8 upper_rect 存在且宽 1024", L.eval("SC.upper_rect().w"), 1024)
assert_true("A9 第一档就命中（setMode 只调了 1 次）",
            L.eval("#_G.SETMODE_CALLS") == 1, "calls=%s" % L.eval("#_G.SETMODE_CALLS"))
assert_true("A10 用的是 fullscreen/desktop",
            L.eval('_G.SETMODE_CALLS[1].fstype') == "desktop",
            str(L.eval('_G.SETMODE_CALLS[1].fstype')))
assert_true("A11 describe() 写明是双屏", "双屏" in str(L.eval("SC.describe()")),
            str(L.eval("SC.describe()")))

print()
print("--- A12 坐标映射必须可逆 ---")
for x, y in ((0, 0), (1, 1), (512, 384), (1023, 767)):
    reset((2048, 768)); init()
    L.execute("_G.WX, _G.WY = SC.to_window(%d, %d)" % (x, y))
    L.execute("_G.LX, _G.LY = SC.to_local(_G.WX, _G.WY)")
    wx, wy = L.eval("_G.WX"), L.eval("_G.WY")
    lx, ly = L.eval("_G.LX"), L.eval("_G.LY")
    assert_true(f"A12 ({x},{y}) -> 窗口({wx},{wy}) -> 本地({lx},{ly})",
                wx == x + 1024 and wy == y and lx == x and ly == y,
                f"窗口({wx},{wy}) 本地({lx},{ly})")

print()
print("=" * 88)
print("场景 B：桌面只报 1024x768，而且**真的**开不出 2048 → 必须退回单屏 + 报警")
print("=" * 88)
# ★ 桌面报 1024 时不能提前放弃（见 B10），所以这里同时模拟出
#   "每一档 setMode 之后实际尺寸仍然只有 1024"。
reset((1024, 768), mode_hint=[(1024, 768)] * 8)
init()
assert_eq("B1 mode", L.eval("SC.mode()"), "single")
assert_eq("B2 is_dual()", L.eval("SC.is_dual()"), False)
assert_eq("B3 单屏下 lower_x = 0", L.eval("SC.lower_rect().x"), 0)
assert_true("B4 ★ 单屏时必须给出警告（界面在上屏，手够不到）",
            L.eval("SC.warning()") is not None, str(L.eval("SC.warning()")))
assert_true("B5 警告里写清「上屏/下屏」这件事",
            "上屏" in str(L.eval("SC.warning()")) and "下屏" in str(L.eval("SC.warning()")),
            str(L.eval("SC.warning()")))
assert_true("B6 单屏时 upper_rect 为 nil（没有独立的第二块屏）",
            L.eval("SC.upper_rect()") is None)
# 4 档全试 + 1 次恢复成 1024x768
assert_true("B7 ★ 桌面只报 1024 也必须把四档都试过（不能凭桌面尺寸提前放弃）",
            L.eval("#_G.SETMODE_CALLS") == 5,
            "calls=%s" % L.eval("#_G.SETMODE_CALLS"))
assert_true("B8 最后调了一次 1024x768 把窗口恢复成可用状态",
            L.eval("#_G.SETMODE_CALLS") == 5
            and L.eval("_G.SETMODE_CALLS[5].w") == 1024,
            "最后=%sx%s" % (L.eval("_G.SETMODE_CALLS[5].w"),
                            L.eval("_G.SETMODE_CALLS[5].h")))
assert_true("B9 退回原因里写清「桌面只报了 1024」（卡上/日志可诊断）",
            "1024" in str(L.eval("SC.state().reason")),
            str(L.eval("SC.state().reason")))
for a in list(L.eval("SC.attempts()").values()):
    print("       尝试记录：%s" % a)

print()
print("--- B10 ★★ 不用强制：桌面报 1024，但实际能开 2048 → 也必须拿到双屏 ---")
print("      （这是原来看法上的坑：把 getDesktopDimensions 当门槛，")
print("        会把明明能双屏的机器判死，直接退回'界面在上屏'的不可用状态）")
reset((1024, 768), mode_hint=[(2048, 768)])
init()                                   # ← 注意没有 force
assert_eq("B10 mode = dual（不再被桌面尺寸误导）", L.eval("SC.mode()"), "dual")
assert_eq("B11 下屏 x = 1024", L.eval("SC.lower_rect().x"), 1024)
assert_eq("B12 一次就命中（第一档就给了 2048）", L.eval("#_G.SETMODE_CALLS"), 1)
assert_true("B13 attempts 里解释了「桌面窄也照样试」",
            any("照样去试" in str(a) for a in L.eval("SC.attempts()").values()),
            " | ".join(str(a) for a in L.eval("SC.attempts()").values())[:160])

print()
print("=" * 88)
print("场景 C：阶梯重试（某一档失败要能继续往下试）")
print("=" * 88)
# getDesktopDimensions 说 1024，但 setMode 第 1 档就真的给了 2048
reset((1024, 768), mode_hint=[(2048, 768)])
init(force="dual")            # 显式强制这条分支也要能用
assert_eq("C1 mode = dual（强制 + 实测尺寸）", L.eval("SC.mode()"), "dual")
assert_true("C2 走的是双屏分支", L.eval("SC.lower_rect().x") == 1024,
            "lower_x=%s" % L.eval("SC.lower_rect().x"))

print()
print("--- C3 前两档失败、第三档成功（阶梯继续往下试）---")
# 第 1、2 档 setMode 后仍只有 1024；第 3 档给 2048
reset((2048, 768), mode_hint=[(1024, 768), (1024, 768), (2048, 768)])
init()
assert_eq("C3 mode = dual", L.eval("SC.mode()"), "dual")
assert_eq("C4 setMode 调了 3 次（前两档被实测尺寸否掉）",
          L.eval("#_G.SETMODE_CALLS"), 3)
att = list(L.eval("SC.attempts()").values())
assert_true("C5 attempts 记录了每一档的结果（卡上可诊断）", len(att) >= 4,
            " | ".join(str(a) for a in att[:5]))
for a in att:
    print("       尝试记录：%s" % a)

print()
print("--- C6 ★ 所有形态都开不出 2048 → 必须退回单屏并报警（绝不能假装成功）---")
reset((2048, 768), mode_hint=[(1024, 768)] * 8)
init()
assert_eq("C6 mode 退化为 single", L.eval("SC.mode()"), "single")
assert_true("C7 退回后仍给警告", L.eval("SC.warning()") is not None,
            str(L.eval("SC.warning()")))
assert_true("C8 最后调了一次 1024x768 把窗口恢复成可用状态",
            L.eval("#_G.SETMODE_CALLS") == 5
            and L.eval("_G.SETMODE_CALLS[5].w") == 1024,
            "calls=%s 最后=%sx%s" % (L.eval("#_G.SETMODE_CALLS"),
                                     L.eval("_G.SETMODE_CALLS[5].w"),
                                     L.eval("_G.SETMODE_CALLS[5].h")))
assert_eq("C9 恢复后窗口是 1024x768", (L.eval("SC.win_w()"), L.eval("SC.win_h()")),
          (1024, 768))
assert_true("C10 attempts 里能看到四档全试过",
            len(list(L.eval("SC.attempts()").values())) >= 5,
            "条数=%s" % len(list(L.eval("SC.attempts()").values())))
for a in list(L.eval("SC.attempts()").values()):
    print("       尝试记录：%s" % a)

print()
print("=" * 88)
print("场景 D：环境变量强制（出问题时用户/我们手动定死）")
print("=" * 88)
reset((2048, 768), env={"RGDS_SCREEN": "single"})
init()
assert_eq("D1 RGDS_SCREEN=single → 即使桌面够宽也走单屏", L.eval("SC.mode()"), "single")
assert_true("D2 强制单屏时也报警", L.eval("SC.warning()") is not None)

reset((1024, 768), env={"RGDS_SCREEN": "dual"})
init()
assert_eq("D3 RGDS_SCREEN=dual → 桌面报 1024 也照样去试（且真的开出来了）",
          L.eval("SC.mode()"), "dual")

print()
print("=" * 88)
print("场景 E：没有 love 的环境也不能炸（纯 Lua 里 require 得到就够）")
print("=" * 88)
L.execute("_G.__saved_love = love; love = nil")
L.execute("SC.reset(); _G.ST2 = SC.init()")
assert_eq("E1 无 love 时退回单屏，不抛异常", L.eval("SC.mode()"), "single")
assert_true("E2 无 love 时 describe() 仍可调用",
            len(str(L.eval("SC.describe()"))) > 10, str(L.eval("SC.describe()"))[:80])
L.execute("love = _G.__saved_love")

print()
print("=" * 88)
failed = [r for r in results if not r[0]]
if failed:
    print(f"失败 {len(failed)} 项：")
    for _, name, detail in failed:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
