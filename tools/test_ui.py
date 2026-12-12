#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 ui.lua —— 纯触摸界面件（大按钮 / 拖拽列表 / toast / 加载态）。

为什么这一层必须单独测
====================
触摸界面的坑几乎全在「手势的归属」上，而它们在屏幕上看**都很正常**：

    * 按下去没反应           —— 其实是 slop 太小，手指抖 20px 就判成了拖动
    * 想滚动结果点开了第一行   —— 其实是滚动和点击没分家
    * 松手后列表不动了         —— 其实是没人通知它手势结束了（on_cancel 没接）
    * 首页几千本漫画，帧率崩了 —— 其实是把所有行都画了，没做可见区裁剪
    * 标题里一个 % 就整个白屏  —— 其实是 print/printf 把文本当格式串了

后两条尤其阴：它们**只在数据量或内容特殊时才发作**，
而「发布前拿一个正常标题试一下」永远碰不到。

做法：交互逻辑走真代码；绘制塞一个**记录调用的假 love.graphics** 进去，
于是「画了什么 / 画到框外没有 / 有没有转义 %」都能断言。
时间由 View:update(dt) 自己推进，不读 love.timer —— 惯性断言因此是确定的。

★ 这个文件里所有 widget 交互都写成 Lua 片段交给 Lua 侧执行。
  原因：通过 lupa 拿到的 Lua 方法再直接调用**不会自动传 self**，
  `tbl:method()` 的冒号语法糖只在 Lua 里成立 —— 在 Python 侧写成
  `tbl.method(a)` 会把 a 当成 self，报出来的错还指向方法内部，极难定位。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "ui.lua")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
-- ---------------------------------------------------------------------------
-- 假的 love.graphics：只记录调用，不画任何东西
-- ---------------------------------------------------------------------------
_G.CALLS = {}
local function rec(name)
  return function(...)
    local n = select("#", ...)
    local a = { name = name, n = n }
    for i = 1, n do a[i] = select(i, ...) end
    _G.CALLS[#_G.CALLS + 1] = a
  end
end
_G.G = {
  setColor  = rec("setColor"),
  setFont   = rec("setFont"),
  rectangle = rec("rectangle"),
  circle    = rec("circle"),
  print     = rec("print"),
  printf    = rec("printf"),
  line      = rec("line"),
  push      = rec("push"),
  pop       = rec("pop"),
  setScissor= rec("setScissor"),
  translate = rec("translate"),
}
_G.FONTS = { big = "FONT_BIG", mid = "FONT_MID", small = "FONT_SMALL" }
love = { graphics = _G.G }

package.preload["ui"] = assert(loadfile("__SRC__"))
"""

L.execute(STUB.replace("__SRC__", SRC.replace("\\", "/")))
L.execute("_G.UI = require('ui')")
print("模块加载成功")
print()

results = []


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<58} {actual!r} (期望 {expected!r})")
    return ok


def assert_true(name, cond, detail=""):
    # ★★★ 第二十四轮：cond 是**字符串**就当场报错。
    #    Python 里非空字符串恒真 —— 写成 assert_true("x", "ev('...')")
    #    就是一条**永远绿**的断言（ev 忘了写）。本轮 U13/U17 真的这么错了，
    #    而且是被变异探针「期望它红、它却没红」揪出来的 —— 肉眼看不出来。
    if isinstance(cond, str):
        raise TypeError(
            "assert_true/check 的 cond 不能是字符串（恒真 = 假绿）：%r" % cond[:60])
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<58} {detail}")
    return bool(cond)


def run(lua):
    L.execute(lua)


def ev(expr):
    return L.eval(expr)


def reset_calls():
    L.execute("_G.CALLS = {}")


def calls(name=None):
    t = L.eval("_G.CALLS")
    rows = [] if t is None else list(t.values())
    if name:
        rows = [r for r in rows if r["name"] == name]
    return rows


def texts():
    out = []
    for r in calls():
        if r["name"] in ("print", "printf"):
            v = r[1]
            if v is not None:
                out.append(str(v))
    return out


def colors():
    out = []
    for r in calls("setColor"):
        out.append(tuple(round(float(r[i]), 3) for i in range(1, int(r["n"]) + 1)))
    return out


# ===========================================================================
print("=" * 100)
print("A. 按钮：大小、命中、以及「按下就触发」这条不依赖 up 的通路")
print("=" * 100)

run("_G.B = UI.button{ label='开始', x=100, y=100, w=300, h=120 }")
assert_eq("A1 命中：中心", ev("_G.B:contains(250, 160)"), True)
assert_eq("A2 命中：右下边界算在内（<= 而不是 <）", ev("_G.B:contains(400, 220)"), True)
assert_eq("A3 不命中：左边差 1 像素", ev("_G.B:contains(99, 160)"), False)
assert_eq("A4 不命中：下边多 1 像素", ev("_G.B:contains(250, 221)"), False)

run("_G.TINY = UI.button{ label='小', x=0, y=0, w=60, h=20 }")
assert_true("A5 ★ 按钮高度被强制抬到最小值（手指友好，不许做小）",
            ev("_G.TINY.h") >= ev("UI.MIN_BUTTON_H"),
            "h=%s min=%s" % (ev("_G.TINY.h"), ev("UI.MIN_BUTTON_H")))

run("""
  _G.HIT = 0
  _G.BTN = UI.button{ label="点我", x=0, y=0, w=200, h=100,
                      on_activate=function() _G.HIT = _G.HIT + 1 end }
  _G.G1 = { slot = 0, x0 = 10, y0 = 10, x = 10, y = 10, dist = 0, t = 0 }
  _G.BTN:on_down(10, 10, _G.G1)
""")
assert_eq("A6 ★ 默认按下就触发（不依赖 up：up 丢了按钮也还能用）", ev("_G.HIT"), 1)
assert_eq("A7 且处于按下态（要看得见反馈）", ev("_G.BTN:is_pressed()"), True)
run("_G.BTN:on_up(10, 10, _G.G1)")
assert_eq("A8 松手不会重复触发（按下已经算过了）", ev("_G.HIT"), 1)
assert_eq("A9 松手后按下态解除", ev("_G.BTN:is_pressed()"), False)

run("""
  _G.HIT2 = 0
  _G.OFF = UI.button{ label="到头了", x=0, y=0, w=200, h=100,
                      enabled = function() return false end,
                      on_activate=function() _G.HIT2 = _G.HIT2 + 1 end }
  _G.OFF:on_down(10, 10, _G.G1)
""")
assert_eq("A10 禁用时按下不触发（翻到头要变灰且点不动）", ev("_G.HIT2"), 0)
assert_eq("A11 禁用按钮不会显示为按下态", ev("_G.OFF:is_pressed()"), False)

run("""
  _G.HIT3 = 0
  _G.UPBTN = UI.button{ label="松手才触发", x=0, y=0, w=200, h=100,
                        activate_on = "up",
                        on_activate=function() _G.HIT3 = _G.HIT3 + 1 end }
  _G.G2 = { slot = 0, x0 = 50, y0 = 50, x = 50, y = 50, dist = 0, t = 0 }
  _G.UPBTN:on_down(50, 50, _G.G2)
""")
assert_eq("A12 activate_on=up：按下时不触发", ev("_G.HIT3"), 0)
run("_G.G2.dist = 4; _G.UPBTN:on_up(54, 52, _G.G2)")
assert_eq("A13 松手且只抖了 4px -> 触发", ev("_G.HIT3"), 1)

run("""
  _G.G3 = { slot = 0, x0 = 50, y0 = 50, x = 50, y = 50, dist = 0, t = 0 }
  _G.UPBTN:on_down(50, 50, _G.G3)
  _G.G3.dist = 60
  _G.UPBTN:on_up(110, 50, _G.G3)
""")
assert_eq("A14 松手前拖了 60px -> 不触发（那是拖动，不是点）", ev("_G.HIT3"), 1)

run("""
  _G.G4 = { slot = 0, x0 = 50, y0 = 50, x = 50, y = 50, dist = 0, t = 0 }
  _G.UPBTN:on_down(50, 50, _G.G4)
  _G.G4.dist = 2
  _G.UPBTN:on_up(500, 500, _G.G4)
""")
assert_eq("A15 ★ 松手时手指已经跑到按钮外 -> 不触发（可以反悔）",
         ev("_G.HIT3"), 1)

run("_G.UPBTN:on_down(50, 50, _G.G2); _G.UPBTN:on_cancel(0, _G.G2)")
assert_eq("A16 on_cancel 解除按下态（手势作废时要用）",
         ev("_G.UPBTN:is_pressed()"), False)


# ===========================================================================
print()
print("=" * 100)
print("★ B. 列表：滚动 vs 点击（触摸界面最经典的冲突）")
print("=" * 100)

run("""
  _G.ACTS = {}
  _G.L = UI.list{ x = 0, y = 0, w = 1024, h = 600, row_h = 120, count = 100,
                  on_activate = function(i) table.insert(_G.ACTS, i) end }
  -- 造一个"手势"替身：直接喂 dist，用来单独测列表自己的判别逻辑
  _G.d = function(slot, y0, y, t0, t1, dist)
    return { slot = slot, x0 = 500, y0 = y0, x = 500, y = y, dist = dist, t = t1 }
  end
""")

assert_eq("B1 行号映射：y=10 -> 第 1 行", ev("_G.L:index_at(10)"), 1)
assert_eq("B2 行号映射：y=130 -> 第 2 行", ev("_G.L:index_at(130)"), 2)
assert_eq("B3 列表外（y 在框上方）-> nil", ev("_G.L:index_at(-5)"), None)
assert_eq("B4 列表外（y 超过底部）-> nil", ev("_G.L:index_at(700)"), None)
assert_eq("B5 可见区间：scroll=0、视口 600、行高 120 -> 恰好 5 行",
         tuple(ev("_G.L:visible_range()")), (1, 5))
assert_eq("B6 内容高度 = 100 行 * 120", ev("_G.L:content_h()"), 12000)
assert_eq("B7 最大滚动 = 内容高 - 视口高", ev("_G.L:max_scroll()"), 11400)
assert_eq("B8 scroll=0 时滚动条在最上：pressed_row 无", ev("_G.L:pressed_row()"), None)

run("""
  _G.L.scroll = 1000
  _G.L:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  _G.L:on_move(500, 260, _G.d(0, 300, 260, 0, 0.05))
""")
assert_eq("B9 手指往上拖 40px -> scroll 增加 40（内容跟着手上走）",
         ev("_G.L.scroll"), 1040)
run("""
  _G.L:on_down(500, 400, _G.d(1, 400, 400, 0, 0))
  _G.L:on_move(500, 350, _G.d(1, 400, 350, 0, 0.05))
""")
assert_eq("B10 ★ 两根手指各拖 40/50px -> 增量叠加（不是各按各的起点打架）",
         ev("_G.L.scroll"), 1090)
assert_eq("B11 同时有两根手指按着", ev("_G.L:dragging()"), 2)

run("""
  _G.L:on_up(500, 260, _G.d(0, 300, 260, 0, 0.05, 40))
  _G.L:on_up(500, 350, _G.d(1, 400, 350, 0, 0.05, 50))
""")
assert_eq("B12 ★★ 移动超过 slop -> 松手**不**触发行（这就是滚动的判别）",
         ev("#_G.ACTS"), 0)
assert_eq("B13 松手后没有手指按着了", ev("_G.L:dragging()"), 0)

run("""
  _G.L.scroll = 0
  _G.L:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  _G.L:on_move(500, 305, _G.d(0, 300, 305, 0, 0.02))
  _G.L:on_up(500, 305, _G.d(0, 300, 305, 0, 0.02, 5))
""")
assert_eq("B14 只抖了 5px -> 算点击，行号正确（y=305 -> 第 3 行）",
         list(ev("_G.ACTS").values()), [3])

# 列表自己也要认 dist 是"最大值"（View 会这么给，但列表不能假设）
run("""
  _G.ACTS = {}
  _G.L:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  _G.L:on_move(500, 200, _G.d(0, 300, 200, 0, 0.10, 100))
  _G.L:on_move(500, 302, _G.d(0, 300, 302, 0, 0.30, 100))
  _G.L:on_up(500, 302, _G.d(0, 300, 302, 0, 0.30, 100))
""")
assert_eq("B15 ★★ 拖远了又抖回来 -> 仍然算滚动（不算点击）", ev("#_G.ACTS"), 0)

run("""
  _G.L:on_down(500, 310, _G.d(0, 310, 310, 0, 0))
  _G.L:on_move(500, 250, _G.d(0, 310, 250, 0, 0.05, 60))
""")
assert_eq("B16 拖动超过 slop 之后就不该再有行看起来是「按着」",
         ev("_G.L:pressed_row()"), None)
run("_G.L:on_cancel()")
assert_eq("B17 on_cancel 后手指清零", ev("_G.L:dragging()"), 0)

run("_G.L:on_down(500, 300, _G.d(0, 300, 300, 0, 0))")
assert_eq("B18 未超过 slop 时能报出「按着」的那一行",
         ev("_G.L:pressed_row()"), ev("_G.L:index_at(300)"))
run("_G.L:on_cancel()")

# 翻页（兜底通路）
run("_G.L.scroll = 2000; _G.L:page(1)")
assert_eq("B19 ★ 翻页一次滚一屏但留一行重叠（600-120=480）",
         ev("_G.L.scroll"), 2480)
run("_G.L:page(-1)")
assert_eq("B20 往回翻同样的量", ev("_G.L.scroll"), 2000)
run("_G.L.scroll = 0; _G.L:page(-1)")
assert_eq("B21 到顶部再往回翻 -> 夹在 0（不越界）", ev("_G.L.scroll"), 0)
assert_eq("B22 顶部时 can_page(-1) 为假（按钮要据此变灰）",
         ev("_G.L:can_page(-1)"), False)
assert_eq("B23 顶部时 can_page(+1) 为真", ev("_G.L:can_page(1)"), True)
run("_G.L.scroll = _G.L:max_scroll(); _G.L:page(1)")
assert_eq("B24 到底部再翻 -> 夹在最大值", ev("_G.L.scroll"), ev("_G.L:max_scroll()"))
assert_eq("B25 到底部时 can_page(+1) 为假", ev("_G.L:can_page(1)"), False)

# 惯性
run("""
  _G.L2 = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=100 }
  _G.L2.scroll = 500
  _G.L2:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  _G.L2:on_move(500, 280, _G.d(0, 300, 280, 0, 0.02, 20))
  _G.L2:on_up(500, 280, _G.d(0, 300, 280, 0, 0.02, 20))
""")
v0 = float(ev("_G.L2.vel"))
assert_true("B26 甩动后拿到了惯性速度", abs(v0) >= 60, "vel=%.1f" % v0)
assert_true("B27 方向正确：手指往上甩 -> 速度为正（内容继续往上走）", v0 > 0, v0)
s0 = float(ev("_G.L2.scroll"))
run("for _ = 1, 10 do _G.L2:update(1/60) end")
s1 = float(ev("_G.L2.scroll"))
assert_true("B28 惯性让列表继续滑", s1 > s0, "%.1f -> %.1f" % (s0, s1))
run("for _ = 1, 600 do _G.L2:update(1/60) end")
s2 = float(ev("_G.L2.scroll"))
assert_eq("B29 惯性最终会停（不会永远飘）", ev("_G.L2.vel"), 0)
run("for _ = 1, 30 do _G.L2:update(1/60) end")
assert_true("B30 停下来之后就不再动了",
            abs(float(ev("_G.L2.scroll")) - s2) < 0.001, s2)

run("""
  _G.L3 = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=100 }
  _G.L3.scroll = 500
  _G.L3.vel = 3000
  _G.L3:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  for _ = 1, 30 do _G.L3:update(1/60) end
""")
assert_eq("B31 ★ 手还按着时不跑惯性（否则手指和惯性会打架）",
         ev("_G.L3.scroll"), 500)

run("""
  local function run(dt, n)
    local l = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=100 }
    l.scroll = 500
    l:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
    l:on_move(500, 250, _G.d(0, 300, 250, 0, 0.02, 50))
    l:on_up(500, 250, _G.d(0, 300, 250, 0, 0.02, 50))
    for _ = 1, n do l:update(dt) end
    return l.scroll
  end
  _G.F30 = run(1/30, 30)
  _G.F60 = run(1/60, 60)
""")
f30, f60 = float(ev("_G.F30")), float(ev("_G.F60"))
rel = abs(f30 - f60) / max(1.0, abs(f60))
assert_true("B32 ★ 同样时长、不同帧率 -> 落点一致（摩擦按 dt 取幂，不是每帧乘固定系数）",
            rel < 0.06, "30fps=%.1f 60fps=%.1f 相对差=%.4f" % (f30, f60, rel))

# 空列表
run("_G.EMPTY = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=0 }")
assert_eq("B33 空列表 index_at -> nil", ev("_G.EMPTY:index_at(300)"), None)
assert_eq("B34 空列表 visible_range -> 空区间",
         tuple(ev("_G.EMPTY:visible_range()")), (0, -1))
assert_eq("B35 空列表 max_scroll 为 0（没有东西可滚）",
         ev("_G.EMPTY:max_scroll()"), 0)
run("_G.EMPTY.scroll = 999; _G.EMPTY:clamp()")
assert_eq("B36 空列表 clamp 回 0", ev("_G.EMPTY.scroll"), 0)


# ===========================================================================
print()
print("=" * 100)
print("C. View：手势归属（拖动不串台的前提）")
print("=" * 100)

run("""
  _G.V = UI.new_view{ title = "库", fonts = _G.FONTS }
  _G.VLIST = _G.V:add(UI.list{ x=0, y=56, w=1024, h=608, row_h=120, count=50 })
  _G.VBTN  = _G.V:add(UI.button{ label="返回", x=0, y=0, w=200, h=56 })
""")
assert_eq("C1 后加的 widget 在上层（重叠处点到的是按钮）",
         ev("_G.V:widget_at(100, 20) == _G.VBTN"), True)
assert_eq("C2 不重叠处点到列表",
         ev("_G.V:widget_at(500, 300) == _G.VLIST"), True)
assert_eq("C3 空白处（工具栏区）没人接管 -> nil",
         ev("_G.V:widget_at(500, 740)"), None)
assert_eq("C4 空白处 on_down 返回 false", ev("_G.V:on_down(500, 740, 0)"), False)
assert_eq("C5 命中时 on_down 返回 true", ev("_G.V:on_down(500, 300, 0)"), True)
assert_eq("C6 记下了这个手势", ev("_G.V:open_gestures()"), 1)

run("""
  _G.V:on_cancel()
  _G.VLIST.scroll = 1000
  _G.V:on_down(500, 300, 0)
  _G.V:on_move(500, 200, 0)
  _G.V:on_move(100, 20, 0)
""")
assert_eq("C7 ★ 手势锁定：中途经过按钮也不会改由按钮接管",
         ev("_G.V:gesture(0).widget == _G.VLIST"), True)
assert_eq("C8 而且两次 move 都交给了同一个列表（380 = 100+180）",
         ev("_G.VLIST.scroll"), 1280)
assert_eq("C9 按钮没有被按下（如果串台了它会变按下态）",
         ev("_G.VBTN:is_pressed()"), False)
run("_G.V:on_up(100, 20, 0)")
assert_eq("C10 松手后手势清空", ev("_G.V:open_gestures()"), 0)
assert_eq("C11 没按过的 slot 松手返回 false（不能凭空造事件）",
         ev("_G.V:on_up(100, 20, 7)"), False)
assert_eq("C12 没按过的 slot 移动返回 false",
         ev("_G.V:on_move(100, 20, 7)"), False)

run("_G.V:on_down(500, 300, 0); _G.V:on_down(600, 400, 1)")
assert_eq("C13 两指同时按着", ev("_G.V:open_gestures()"), 2)
run("_G.V:on_cancel()")
assert_eq("C14 ★ on_cancel() 一次作废全部手势", ev("_G.V:open_gestures()"), 0)
assert_eq("C15 并且 widget 自己也收到收尾通知（列表不残留手指）",
         ev("_G.VLIST:dragging()"), 0)

# ★ View 侧的 dist 必须记"最大值"
run("""
  _G.VACT = {}
  _G.V3 = UI.new_view{ fonts = _G.FONTS }
  _G.V3:add(UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=50,
                     on_activate=function(i) table.insert(_G.VACT, i) end })
  _G.V3:on_down(500, 300, 0)
  _G.V3:on_move(500, 150, 0)
  _G.V3:on_move(500, 302, 0)
  _G.V3:on_up(500, 302, 0)
""")
assert_eq("C16 ★★ View 记的是位移最大值：拖远了再抖回来仍算拖动（不算点击）",
         ev("#_G.VACT"), 0)

run("""
  _G.VACT2 = {}
  _G.V4 = UI.new_view{ fonts = _G.FONTS }
  _G.V4:add(UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=50,
                     on_activate=function(i) table.insert(_G.VACT2, i) end })
  _G.V4:on_down(500, 300, 0)
  _G.V4:on_move(500, 305, 0)
  _G.V4:on_up(500, 305, 0)
""")
assert_eq("C17 走 View 的完整点击链路（down/move/up 三批）能选中行",
         list(ev("_G.VACT2").values()), [3])

# 加载态
run("_G.V:set_busy('正在连接')")
assert_eq("C18 is_busy", ev("_G.V:is_busy()"), True)
assert_eq("C19 ★ 加载中不接受触摸（避免点到还没准备好的数据）",
         ev("_G.V:on_down(500, 300, 0)"), False)
assert_eq("C20 于是也不会产生手势", ev("_G.V:open_gestures()"), 0)
run("_G.V:clear_busy()")
assert_eq("C21 clear_busy 后恢复可点", ev("_G.V:on_down(500, 300, 0)"), True)
run("_G.V:on_down(600, 300, 1); _G.V:set_busy('重新载入')")
assert_eq("C22 ★ 进加载态会作废进行中的手势（按钮位置马上要变，不能让手接着触发）",
         ev("_G.V:open_gestures()"), 0)
run("_G.V:clear_busy()")

run("_G.VR = _G.V:content_rect()")
assert_eq("C23 content_rect 从标题条下方开始", ev("_G.VR.y"), 56)
assert_eq("C24 content_rect 高度 = 768-56-104（给工具栏留够大按钮的位置）",
         ev("_G.VR.h"), 608)


# ===========================================================================
print()
print("=" * 100)
print("C2. 加载态的【取消】：唯一一个「看得见又点得到」的出口（第二十四轮）")
print("=" * 100)
# ★ 为什么这一段必须存在：
#   实机原话「正在取…的图片列表这里有四次尝试，尝试期间无法强制退出，
#   触摸页面锁死」。把请求挪到后台只治好了"画面冻住"，加载态如果继续
#   吃掉**所有**触摸、而唯一标了 always 的【退出】又被全屏遮罩盖住
#   （看不见 = 点不到），用户照样出不去 —— 只剩长按电源键。

run("_G.CB = UI.new_view{ fonts = _G.FONTS }")
run("""
  _G.CANCEL_HIT = 0
  _G.CB:set_busy("正在取《甲》的图片列表（第 1/4 次）…", {
    cancel = function() _G.CANCEL_HIT = _G.CANCEL_HIT + 1 end,
    cancel_label = "取消（不等了）",
  })
""")
assert_eq("C25 ★★ 带 cancel 的加载态里有取消按钮", ev("_G.CB.busy_cancel ~= nil"), True)
assert_eq("C26 文案原样带上", ev("_G.CB.busy_cancel.label"), "取消（不等了）")
assert_true("C27 ★★★ 取消按钮的矩形落在屏幕内（看不见的按钮等于没有）",
            ev("(function() local r=_G.CB:busy_cancel_rect() "
               "return r and r.x >= 0 and r.y >= 0 "
               "and r.x + r.w <= _G.CB.w and r.y + r.h <= _G.CB.h end)()"))
run("""
  local r = _G.CB:busy_cancel_rect()
  _G.BCX, _G.BCY = r.x + r.w / 2, r.y + r.h / 2
""")
assert_eq("C28 ★★★ 加载态里点在取消按钮上**能**收到触摸（遮罩不再把它一起吃掉）",
         ev("_G.CB:on_down(_G.BCX, _G.BCY, 0)"), True)
assert_eq("C29 ★★ 但按下还**不**触发（与普通按钮一致：松手才算）", ev("_G.CANCEL_HIT"), 0)
assert_eq("C30 ★★★ 松手才触发", ev("_G.CB:on_up(_G.BCX, _G.BCY, 0)"), True)
assert_eq("C31 回调恰好被调 1 次", ev("_G.CANCEL_HIT"), 1)
run("""
  local r = _G.CB:busy_cancel_rect()
  _G.CB:on_down(r.x + r.w / 2, r.y + r.h / 2, 0)
  _G.CB:on_up(r.x - 30, r.y - 30, 0)      -- ★ 松手时已经划到按钮外面
""")
assert_eq("C32 ★★ 手指划出按钮后松手 -> 不触发（防「按着按着滑出去还生效」）",
         ev("_G.CANCEL_HIT"), 1)
assert_eq("C33 ★★ 加载态里点**别处**仍然被拦（不能因为加了取消就把遮罩变成筛子）",
         ev("_G.CB:on_down(20, 700, 0)"), False)

run("_G.CB2 = UI.new_view{ fonts = _G.FONTS }; _G.CB2:set_busy('正在连接')")
assert_eq("C34 ★★ 没给 cancel 的加载态没有取消按钮（不是所有加载都该被打断）",
         ev("_G.CB2.busy_cancel ~= nil"), False)
assert_eq("C35 ★★★ 而且它照旧拦触摸（有 cancel 时才放行 —— 差别就在这里）",
         ev("_G.CB2:on_down(500, 300, 0)"), False)

reset_calls()
run("_G.CB:draw(_G.G)")
assert_true("C36 ★★★ 取消按钮的文字真的被画到了屏幕上",
            any("取消（不等了）" in t for t in texts()), texts()[-8:])
assert_true("C37 ★★ 而且带强调色外圈 —— 它是加载态里唯一能点的东西，必须看得出来",
            any(len(c) >= 3 and abs(c[0] - 0.98) < 0.02 and abs(c[1] - 0.72) < 0.02
                for c in colors()),
            [c for c in colors() if len(c) >= 3][-8:])

run("_G.CB:clear_busy()")
assert_eq("C38 ★ 清掉加载态后取消按钮也清掉（否则正常界面上留着一颗幽灵按钮）",
         ev("_G.CB.busy_cancel ~= nil"), False)


# ===========================================================================
print()
print("=" * 100)
print("D. toast（点了要有回音，否则用户不知道点到没有）")
print("=" * 100)

run("_G.TV = UI.new_view{ fonts = _G.FONTS }; _G.TV:toast('已加入书架')")
assert_eq("D1 弹出后存在 1 条", ev("_G.TV:toast_count()"), 1)
assert_eq("D2 内容对", ev("_G.TV:current_toast().text"), "已加入书架")
run("_G.TV:update(1.0)")
assert_eq("D3 还没到期", ev("_G.TV:toast_count()"), 1)
run("_G.TV:update(1.5)")
assert_eq("D4 ★ 到期自动消失（默认 2.2 秒）", ev("_G.TV:toast_count()"), 0)
run("""
  _G.TV:toast('a', 5); _G.TV:toast('b', 5)
  _G.TV:toast('c', 5); _G.TV:toast('d', 5)
""")
assert_eq("D5 最多留 3 条（多了会叠成一坨看不清）", ev("_G.TV:toast_count()"), 3)
assert_eq("D6 留的是最近的（最旧那条被挤掉）",
         list(ev("_G.TV.toasts").values())[0]["text"], "b")
run("_G.TV:toast(nil)")
assert_eq("D7 toast(nil) 不崩也不会多出来东西", ev("_G.TV:toast_count()"), 3)
run("_G.TV:set_status('3/50'); _G.TV:set_status('4/50')")
assert_eq("D8 status 可覆盖", ev("_G.TV:get_status()"), "4/50")


# ===========================================================================
print()
print("=" * 100)
print("E. 绘制：用假的 love.graphics 断言「画了什么、有没有画到框外」")
print("=" * 100)

run("_G.SAVED_LOVE = love; love = nil")
reset_calls()
assert_eq("E1 ★ 没有图形层时 draw 返回 false 且不报错（纯逻辑环境可跑）",
         ev("UI.new_view{}:draw()"), False)
run("love = _G.SAVED_LOVE")

reset_calls()
assert_eq("E2 有 g 时返回 true", ev("_G.TV:draw(_G.G)"), True)
assert_true("E3 画了背景矩形", len(calls("rectangle")) > 0,
            "%d 个矩形" % len(calls("rectangle")))

run("""
  _G.DV = UI.new_view{ title = "同步率 50% 的漫画", fonts = _G.FONTS }
  _G.DV:set_status("12/50")
""")
reset_calls()
run("_G.DV:draw(_G.G)")
assert_true("E4 标题确实被画出来了", any("同步率" in t for t in texts()), texts()[:6])
# ★ 这一条是白屏级 bug 的守门员
assert_true("E5 ★★ 标题里的 % 被转义成 %%（否则 LÖVE 会把它当格式符 -> 整个界面白屏）",
            any("%%" in t for t in texts()), texts()[:6])
assert_true("E6 print 和 printf 两条路都转义（不留后门）",
            ev("(function() for _, c in ipairs(_G.CALLS) do "
               "if c[1] and tostring(c[1]):find('%%%%') then "
               "return c.name end end end)()") is not None,
            ev("_G.CALLS[#_G.CALLS].name"))

# 行裁剪
run("""
  _G.BIG = UI.new_view{ fonts = _G.FONTS }
  _G.BIGLIST = _G.BIG:add(UI.list{
    x = 0, y = 56, w = 1024, h = 608, row_h = 120, count = 1000,
    label = function(i) return "ROW" .. i end })
""")
reset_calls()
run("_G.BIG:draw(_G.G)")
rects = len(calls("rectangle"))
rows_drawn = [t for t in texts() if t.startswith("ROW")]
assert_true("E7 ★★ 1000 行的列表只画可见的几行（画全部会把帧率打死）",
            len(rows_drawn) <= 8,
            "画了 %d 行: %s" % (len(rows_drawn), rows_drawn[:10]))
assert_true("E8 矩形调用数也是有界的（不是 1000 倍）", rects < 60, "%d 个" % rects)
assert_true("E9 从可见区起点开始画（第 1 行在内）",
            "ROW1" in rows_drawn, rows_drawn[:6])

run("_G.BIGLIST.scroll = 6000")
reset_calls()
run("_G.BIG:draw(_G.G)")
rows_drawn2 = [t for t in texts() if t.startswith("ROW")]
assert_true("E10 滚动之后画的是中间那几行（不是还在画第 1 行）",
            "ROW1" not in rows_drawn2 and len(rows_drawn2) > 0, rows_drawn2[:8])
nums = sorted(int(t[3:]) for t in rows_drawn2)
assert_true("E11 而且落在可见区间里（scroll=6000 -> 第 51 行起）",
            51 <= nums[0] <= 52, nums)

# 空列表提示
run("""
  _G.EV = UI.new_view{ fonts = _G.FONTS }
  _G.EV:add(UI.list{ x=0, y=56, w=1024, h=608, row_h=120, count=0,
                     empty_text = "书架是空的" })
""")
reset_calls()
run("_G.EV:draw(_G.G)")
assert_true("E12 空列表画出提示文字（而不是一片什么都没写的空白）",
            any("书架是空的" in t for t in texts()), texts())

# 禁用按钮的配色
run("""
  _G.CV = UI.new_view{ fonts = _G.FONTS }
  _G.CV:add(UI.button{ label="到头了", x=0, y=0, w=200, h=100,
                       enabled = function() return false end })
""")
reset_calls()
run("_G.CV:draw(_G.G)")
assert_true("E13 禁用按钮用灰底（一眼能看出点不动）",
            (0.12, 0.12, 0.16, 1.0) in colors(), colors()[:8])

# 加载态
run("_G.DV:set_busy('正在连接 Suwayomi')")
reset_calls()
run("_G.DV:draw(_G.G)")
assert_true("E14 加载态画出提示文案", any("正在连接" in t for t in texts()), texts()[:8])
assert_true("E15 加载态铺了一层遮罩（覆盖整个下屏）",
            # rectangle("fill", x, y, w, h) -> 参数落在 r[2..5]
            any(int(r["n"]) >= 5 and float(r[4]) == 1024.0 and float(r[5]) == 768.0
                for r in calls("rectangle")),
            "矩形数=%d" % len(calls("rectangle")))
run("_G.DV:clear_busy()")

run("_G.DV:toast('测试 % 号')")
reset_calls()
run("_G.DV:draw(_G.G)")
assert_true("E16 toast 里的 % 也被转义（同一类坑不给它留后门）",
            any("%%" in t for t in texts()), texts())

# 反复 draw 不应该越画越多（真实运行时每帧都调）
reset_calls()
run("for _ = 1, 5 do _G.DV:draw(_G.G) end")
n_draw5 = len(calls("rectangle"))
reset_calls()
run("_G.DV:draw(_G.G)")
n_draw1 = len(calls("rectangle"))
assert_eq("E17 ★ 每帧画的东西一样多（没有把状态越攒越多）", n_draw5, n_draw1 * 5)


# ===========================================================================
print()
print("=" * 100)
print("F. 底部工具栏：均分大按钮（让用户不用瞄准）")
print("=" * 100)

run("""
  _G.TB = UI.new_view{ fonts = _G.FONTS }
  _G.BTNS = UI.toolbar_buttons(_G.TB, {
    { label = "上一屏" }, { label = "返回" }, { label = "下一屏" },
  })
""")
assert_eq("F1 做出 3 个按钮", ev("#_G.BTNS"), 3)
assert_eq("F2 已经挂进 view", ev("#_G.TB:widgets_list()"), 3)
assert_eq("F3 高度 = 工具栏高 - 16 = 88（且不低于最小按钮高）",
         ev("_G.BTNS[1].h"), 104 - 16)
assert_true("F4 三个按钮宽度一致",
            ev("_G.BTNS[1].w") == ev("_G.BTNS[2].w") == ev("_G.BTNS[3].w"),
            ev("_G.BTNS[1].w"))
assert_true("F5 不重叠（前一个右边界 < 后一个左边界）",
            ev("_G.BTNS[1].x + _G.BTNS[1].w") < ev("_G.BTNS[2].x"),
            "%s < %s" % (ev("_G.BTNS[1].x + _G.BTNS[1].w"), ev("_G.BTNS[2].x")))
assert_true("F6 都落在下屏内（右边不越界）",
            ev("_G.BTNS[3].x + _G.BTNS[3].w") <= 1024,
            ev("_G.BTNS[3].x + _G.BTNS[3].w"))
assert_true("F7 ★ 都落在下屏内（底部不越界 —— 按钮一半在屏幕外最恼人）",
            ev("_G.BTNS[1].y + _G.BTNS[1].h") <= 768,
            ev("_G.BTNS[1].y + _G.BTNS[1].h"))
assert_true("F8 整体在工具栏区域内", ev("_G.BTNS[1].y") >= 768 - 104,
            ev("_G.BTNS[1].y"))

# 工具栏太矮时也要保证按钮不跑出屏幕
run("""
  _G.SHORT = UI.new_view{ fonts = _G.FONTS, toolbar_h = 40 }
  _G.SB = UI.toolbar_buttons(_G.SHORT, { { label="A" }, { label="B" } })
""")
assert_true("F9 ★ 工具栏设得再矮，按钮也不会跑出下屏（往上挪）",
            ev("_G.SB[1].y + _G.SB[1].h") <= 768 and ev("_G.SB[1].y") >= 0,
            "y=%s h=%s" % (ev("_G.SB[1].y"), ev("_G.SB[1].h")))

# 工具栏按钮按下就触发 —— 这是"拖动不好使"时的兜底
run("""
  _G.PAGE = 0
  _G.TB2 = UI.new_view{ fonts = _G.FONTS }
  _G.PB = UI.toolbar_buttons(_G.TB2, {
    { label = "▲", on_activate = function() _G.PAGE = _G.PAGE + 1 end },
  })[1]
  _G.PB:on_down(_G.PB.x + 10, _G.PB.y + 10, { slot=0, dist=0, t=0 })
""")
assert_eq("F10 ★★ 翻页按钮**按下**就触发（完全不依赖 move/up —— 列表的兜底通路）",
         ev("_G.PAGE"), 1)


# ===========================================================================
print()
print("=" * 100)
print("★ G. 文本度量与文本块（错误信息 / 日志 / 变体记录要看得完整）")
print("=" * 100)

# --- 显示宽度 ---
assert_eq("G1 ASCII 一个字符占 1 格", ev('UI.display_width("abc")'), 3)
assert_eq("G2 ★ 汉字一个占 2 格（折行/截断都按这个算）",
         ev('UI.display_width("漫画")'), 4)
assert_eq("G3 中英混排按格数相加", ev('UI.display_width("id=12 漫画")'), 10)
assert_eq("G4 全角标点也占 2 格", ev('UI.display_width("（好）")'), 6)
assert_eq("G5 空串占 0 格", ev('UI.display_width("")'), 0)
assert_eq("G6 nil 不崩", ev('UI.display_width(nil)'), 0)
# ★ 这一条是"无限循环 / 越界"的守门员：日志被从中间截断时会出现孤儿续字节
run('_G.BROKEN = "\\229\\189" .. "a"')       # 半个「好」+ a
assert_true("G7 ★★ 孤儿续字节不卡死也不越界（截断出来的半个汉字）",
            1 <= ev("UI.display_width(_G.BROKEN)") <= 3,
            "宽度=%s 字节数=%s" % (ev("UI.display_width(_G.BROKEN)"), ev("#_G.BROKEN")))
run('_G.ALLB = "\\229\\189\\232\\148"')
assert_true("G7b 纯孤儿字节串也不越界（宽度不超过字节数）",
            0 < ev("UI.display_width(_G.ALLB)") <= ev("#_G.ALLB"),
            "%s / %s" % (ev("UI.display_width(_G.ALLB)"), ev("#_G.ALLB")))
assert_eq("G8 emoji 按 2 格", ev('UI.display_width("🎮")'), 2)

# --- 截断 ---
assert_eq("G9 没超长就原样返回", ev('UI.clip_text("短标题", 20)'), "短标题")
assert_eq("G10 超长会被截断", ev('UI.clip_text("一二三四五六七八九十", 8)'), "一二三…")
assert_eq("G11 ★ 按显示宽度算：cols=8 只放得下 3 个汉字 + 省略号",
         ev('UI.display_width(UI.clip_text("一二三四五六七八九十", 8))'), 8)
assert_eq("G12 ASCII 按 1 格算：cols=8 能放 7 个 + 省略号",
         ev('UI.clip_text("abcdefghij", 8)'), "abcdefg…")
assert_eq("G13 cols 太小就返回空串（不能返回 nil）", ev('UI.clip_text("abc", 1)'), "")
assert_eq("G14 nil 安全", ev("UI.clip_text(nil, 10)"), "")

# --- 折行 ---
assert_eq("G15 短文本折成 1 行", list(ev('UI.wrap_text("你好", 20)').values()), ["你好"])
run('_G.WL = UI.wrap_text("aa\\nbb", 20)')
assert_eq("G16 显式换行照样断", list(ev("_G.WL").values()), ["aa", "bb"])
run('_G.WL2 = UI.wrap_text("一二三四五", 4)')
assert_eq("G17 ★ 按宽度折：5 个汉字、一行 4 格 -> 2 行",
         list(ev("_G.WL2").values()), ["一二", "三四", "五"])
assert_eq("G18 空串折出 1 个空行（不是 0 行）",
         list(ev('UI.wrap_text("", 20)').values()), [""])
assert_eq("G19 cols 有下限，不会退化成每格一行",
         len(list(ev('UI.wrap_text("abcdefgh", 1)').values())) < 8, True)
# ★ 守门员：折行绝不能丢字符（丢字符的表现是"错误信息里少了最关键的半句"）
run("""
  _G.SRC = "这是一个很长的中文句子用来验证折行不会丢字符 abcdefg 12345 结束"
  _G.JOIN = table.concat(UI.wrap_text(_G.SRC, 13))
""")
assert_eq("G20 ★★ 折行后再拼起来和原文一模一样（不丢字符、不加字符）",
         ev("_G.JOIN"), ev("_G.SRC"))
run('_G.LONG = string.rep("字", 500); _G.LN = #UI.wrap_text(_G.LONG, 20)')
assert_eq("G21 超长文本正常折完（不死循环）", ev("_G.LN"), 50)

# --- memo（第二十八轮 · 方案 E）：折行/截断每帧被调十来次，结果不该重算 ---
run('UI.text_stats.wrap_hit = 0; UI.text_stats.clip_hit = 0')
run('UI.wrap_text("缓存探针A", 20); UI.wrap_text("缓存探针A", 20); UI.wrap_text("缓存探针A", 20)')
assert_eq("X1 ★★ wrap_text 有 memo：3 次同参数调用命中 2 次（每帧十几次折行不该重算）",
          ev("UI.text_stats.wrap_hit"), 2)
assert_eq("X1b ★★ 命中返回同一实例（也不重复建行表）",
          ev('(function() local a = UI.wrap_text("缓存探针B", 20)'
             ' local b = UI.wrap_text("缓存探针B", 20) return a == b end)()'),
          True)
run('UI.clip_text("缓存探针C", 12); UI.clip_text("缓存探针C", 12)')
assert_eq("X2 ★★ clip_text 也有 memo：第二次命中", ev("UI.text_stats.clip_hit"), 1)
# ★ wrap_text 命中返回的是**共享表**（只许读）—— TextBlock:set_text 必须
#   自己拷一份：append 会往 self.lines 加行，直接持有缓存表就把它写脏了。
run("""
  _G.TB_POLLUTE = UI.text_block{ cols = 20 }
  _G.TB_POLLUTE:set_text("污染测试")
  _G.TB_POLLUTE:append("追加行")
  local b = UI.wrap_text("污染测试", 20)
  _G.POLLUTE_OK = (#b == 1) and (b[1] == "污染测试")
""")
assert_true("X3 ★★ TextBlock 的 append 写不脏 wrap_text 缓存（set_text 自己拷一份）",
            ev("_G.POLLUTE_OK"),
            "缓存行数=%s" % ev('#UI.wrap_text("污染测试", 20)'))

# --- esc（第二十八轮收尾 · P2-3）：printf/print 每帧过它 20 来次 ---
#  原写法每次 gsub 都造新串；现在：无 % 走快路（零分配）、带 % 走 memo。
run('UI.text_stats.esc_hit = 0; UI.text_stats.esc_miss = 0; UI.text_stats.esc_fast = 0')
run('UI.esc("50%同步率"); UI.esc("50%同步率")')
assert_eq("X4 ★★ esc 有 memo：带 % 的标题第 2 次命中（每帧同参数不该再 gsub）",
          ev("UI.text_stats.esc_hit"), 1)
run('UI.text_stats.esc_hit = 0; UI.text_stats.esc_miss = 0; UI.text_stats.esc_fast = 0')
run('UI.esc("普通标题"); UI.esc("普通标题")')
assert_eq("X4b ★★ 无 % 走快路：不 gsub 不建新串（esc_fast=2、esc_miss=0）",
          ev('(function() return UI.text_stats.esc_fast .. "/" .. UI.text_stats.esc_miss end)()'),
          "2/0")
assert_eq("X4c esc 行为没变：% 转义、nil 变空串",
          ev('(function() return UI.esc("50%鲜榨") .. "|" .. UI.esc(nil) end)()'),
          "50%%鲜榨|")

# --- 文本块 ---
run("""
  _G.TB = UI.text_block{ x = 0, y = 0, w = 1024, h = 300, row_h = 40, cols = 20 }
  _G.TB:set_lines{ "第一行", "第二行", "第三行", "第四行", "第五行",
                   "第六行", "第七行", "第八行", "第九行", "第十行" }
""")
assert_eq("G22 set_lines 行数对", ev("_G.TB:rows()"), 10)
assert_eq("G23 内容高度 = 10*40", ev("_G.TB:content_h()"), 400)
assert_eq("G24 最大滚动 = 400-300", ev("_G.TB:max_scroll()"), 100)
assert_eq("G25 可见区间（视口 300、行高 40 -> 第 1..8 行）",
         tuple(ev("_G.TB:visible_range()")), (1, 8))
assert_eq("G26 line_at(85) -> 第 3 行", ev("_G.TB:line_at(85)"), 3)
assert_eq("G27 line_at 在框外 -> nil", ev("_G.TB:line_at(-1)"), None)

run("""
  _G.TB:on_down(500, 200, _G.d(0, 200, 200, 0, 0))
  _G.TB:on_move(500, 150, _G.d(0, 200, 150, 0, 0.05, 50))
""")
assert_eq("G28 ★ 文本块也能拖动（沿用共用的滚动实现）", ev("_G.TB.scroll"), 50)
run("_G.TB:on_up(500, 150, _G.d(0, 200, 150, 0, 0.05, 50))")
assert_eq("G29 松手后没有手指残留", ev("_G.TB:dragging()"), 0)
run("_G.TB:on_cancel()")

run("""
  _G.TBP = UI.text_block{ x = 0, y = 0, w = 1024, h = 300, row_h = 40, cols = 20 }
  local t = {}
  for i = 1, 20 do t[i] = "行 " .. i end
  _G.TBP:set_lines(t)
""")
assert_eq("G30a 20 行的最大滚动 = 800-300", ev("_G.TBP:max_scroll()"), 500)
run("_G.TBP.scroll = 0; _G.TBP:page(1)")
assert_eq("G30 ★ 翻页：一屏 300 - 一行 40 = 260（留一行重叠，不丢上下文）",
         ev("_G.TBP.scroll"), 260)
run("_G.TBP:page(-1)")
assert_eq("G31 往回翻同样的量", ev("_G.TBP.scroll"), 0)
assert_eq("G32 scroll=0 时 can_page(-1) 为假（按钮要变灰）",
         ev("_G.TBP:can_page(-1)"), False)
assert_eq("G32b 但能往下翻", ev("_G.TBP:can_page(1)"), True)
run("_G.TBP.scroll = 9999; _G.TBP:clamp()")
assert_eq("G32c 到底再翻 -> 夹在最大值", ev("_G.TBP.scroll"), 500)
assert_eq("G32d 到底时 can_page(+1) 为假", ev("_G.TBP:can_page(1)"), False)

run("_G.TBP:to_bottom()")
assert_eq("G33 to_bottom 滚到底", ev("_G.TBP.scroll"), 500)

run("_G.TBC = UI.text_block{ x=0, y=0, w=1024, h=300, row_h=40, cols=20 }")
run("_G.TBC:clear(); _G.TBC:append('a'); _G.TBC:append('b')")
assert_eq("G34 clear + append 正常", ev("_G.TBC:rows()"), 2)
run("_G.TBC:append_text('一二三四五六七')")
assert_eq("G35 append_text 会长折行（7 个汉字、一行 20 格 -> 1 行）",
         ev("_G.TBC:rows()"), 3)
assert_eq("G35b 清掉之后行数干净（没有把旧内容留在里面）",
         ev("_G.TBC.lines[1]"), "a")

run("""
  _G.TB2 = UI.text_block{ x = 0, y = 0, w = 1024, h = 200, row_h = 40,
                          cols = 40, auto_bottom = true }
  for i = 1, 20 do _G.TB2:append("第 " .. i .. " 行") end
""")
assert_eq("G36 ★ auto_bottom（日志式）自动停在底部", ev("_G.TB2.scroll"),
         ev("_G.TB2:max_scroll()"))
assert_true("G37 而且真的滚下去了（不是一直在顶部）", ev("_G.TB2.scroll") > 0,
            ev("_G.TB2.scroll"))

# 绘制
run("""
  _G.TBV = UI.new_view{ fonts = _G.FONTS }
  _G.TB3 = _G.TBV:add(UI.text_block{
    x = 0, y = 56, w = 1024, h = 608, row_h = 40, cols = 30,
    text = "服务端字段名不对的可能性：\\nchapters 参数从 mangaId 变成了 condition",
  })
""")
reset_calls()
run("_G.TBV:draw(_G.G)")
t3 = texts()
assert_true("G38 文本块把内容画出来了", any("服务端字段名" in x for x in t3), t3[:5])
assert_true("G39 换行是拆成两行画的（不是一行硬塞）",
            any("chapters" in x for x in t3), t3[:6])
assert_true("G40 ★ 文本块也按可见区裁剪（长文只画看得到的那几行）",
            len([x for x in t3 if x.strip()]) <= 16,
            "%d 条文本" % len(t3))

run("""
  _G.EMPTYTB = UI.new_view{ fonts = _G.FONTS }
  _G.EMPTYTB:add(UI.text_block{ x=0, y=56, w=1024, h=608,
                                empty_text = "（这里什么都没有）" })
""")
reset_calls()
run("_G.EMPTYTB:draw(_G.G)")
assert_true("G41 空文本块画出提示文字",
            any("什么都没有" in x for x in texts()), texts())

run("""
  _G.PCTB = UI.new_view{ fonts = _G.FONTS }
  _G.PCTB:add(UI.text_block{ x=0, y=56, w=1024, h=608,
                             lines = { "同步率 50% 的说明" } })
""")
reset_calls()
run("_G.PCTB:draw(_G.G)")
assert_true("G42 ★★ 文本块里的 % 也被转义（否则整屏白屏）",
            any("%%" in x for x in texts()), texts())

# --- View 的背景钩子 ---
run("""
  _G.BGV = UI.new_view{ title = "阅读器", fonts = _G.FONTS }
  _G.BGV:add(UI.button{ label = "返回", x = 0, y = 700, w = 200, h = 60 })
  _G.HOOKGOT = 0
  _G.HOOKCOL = nil
  _G.BGV.background = function(v, g)
    _G.HOOKGOT = _G.HOOKGOT + 1
    -- ★ 记下"钩子被调用的那一刻，最后一次 setColor 是什么"。
    --   这一条是实机 bug（第十二轮）的守门人：View:draw 为了铺底色刚把
    --   setColor 设成 M.COLOR.bg = (0.07,0.08,0.12)，钩子里的 g.draw(img,…)
    --   会把整张图**乘上**这个接近黑的颜色 —— 图片明明解码成功，
    --   屏幕上却暗得只剩轮廓。
    for i = #_G.CALLS, 1, -1 do
      local c = _G.CALLS[i]
      if c.name == "setColor" then
        _G.HOOKCOL = string.format("%s,%s,%s,%s",
          tostring(c[1]), tostring(c[2]), tostring(c[3]), tostring(c[4]))
        break
      end
    end
    g.rectangle("fill", 999, 999, 1, 1)
  end
""")
reset_calls()
run("_G.BGV:draw(_G.G)")
calls_all = list(ev("_G.CALLS").values())
idx_bg = idx_hook = idx_title = None
for k, r in enumerate(calls_all):
    if r["name"] != "rectangle":
        continue
    args = [r[i] for i in range(1, int(r["n"]) + 1)]
    if args[:5] == ["fill", 0, 0, 1024, 768]:
        idx_bg = k
    elif args[:5] == ["fill", 999, 999, 1, 1]:
        idx_hook = k
    elif args[:5] == ["fill", 0, 0, 1024, 56]:
        idx_title = k
assert_eq("G43 background 钩子被调了一次", ev("_G.HOOKGOT"), 1)
assert_true("G44 ★★ 钩子在底色之后（否则图被底色盖掉，什么都看不见）",
            idx_bg is not None and idx_hook is not None and idx_bg < idx_hook,
            "底色=%s 钩子=%s" % (idx_bg, idx_hook))
assert_true("G45 ★★ 钩子在标题条之前（否则图会盖住工具栏/标题）",
            idx_hook is not None and idx_title is not None and idx_hook < idx_title,
            "钩子=%s 标题=%s" % (idx_hook, idx_title))

# ★★★ 第十二轮实机 bug 的守门人：钩子拿到的颜色必须是白
_hcol = str(ev("_G.HOOKCOL"))
_hxs = [x.strip() for x in _hcol.split(",")]
assert_eq("G45a ★★★ 调 background 钩子之前颜色被复位成白"
         "（刚 setc 过底色 0.07,0.08,0.12，不复位的话钩子里的 g.draw "
         "会把整张图乘暗 90% —— 症状正是「日志说解码成功、屏幕上一片黑」）",
         len(_hxs) == 4 and all(abs(float(x) - 1.0) < 1e-6 for x in _hxs), True)
run("_G.NOHOOK = UI.new_view{ fonts = _G.FONTS }")
reset_calls()
assert_eq("G46 没设钩子时 draw 照常返回 true",
         ev("_G.NOHOOK:draw(_G.G)"), True)

# --- ★ 钉住刚修掉的那个真缺陷 ---
run("""
  _G.GOT = {}
  _G.L4 = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=50,
                   on_activate = function(i) table.insert(_G.GOT, i) end }
  _G.L4:on_down(500, 300, _G.d(0, 300, 300, 0, 0))
  _G.L4:on_up(500, 300, _G.d(0, 300, 300, 0, 0, 2))
""")
assert_eq("G47 ★★ on_activate 收到的是**行号**，不是 widget 本身"
         "（写成冒号调用的话点是点不开的，而且一句错都不报）",
         list(ev("_G.GOT").values()), [3])
run("""
  _G.GOT2 = nil
  _G.L5 = UI.list{ x=0, y=0, w=1024, h=600, row_h=120, count=50,
                   on_activate = function(i, w) _G.GOT2 = { i, w } end }
  _G.L5:on_down(500, 130, _G.d(0, 130, 130, 0, 0))
  _G.L5:on_up(500, 130, _G.d(0, 130, 130, 0, 0, 1))
""")
assert_eq("G48 第二个参数仍然是 widget 自己（约定 (index, widget)）",
         (ev("_G.GOT2[1]"), ev("_G.GOT2[2] == _G.L5")), (2, True))


# ===========================================================================
print()
print("=" * 100)
failed = [r for r in results if not r[0]]
if failed:
    print(f"失败 {len(failed)} 项：")
    for _, name, detail in failed:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
