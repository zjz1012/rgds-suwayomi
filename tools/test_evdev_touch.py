#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rgds_evdev.lua 的**触摸解码状态机**测试（Type-B 多点协议）。

为什么这份测试现在才写、而且非写不可
------------------------------------
触摸是整个项目的地基：所有交互（点按钮、拖动列表、翻页）都靠它。
但它此前**一行测试都没有** —— 而就在准备写阅读器（需要拖动滚动）时，
发现了一个一直没暴露的缺陷：

    Device:poll 在生成快照时写的是
        if s.id ~= -1 or s.down
    手指抬起时 s.id = -1 且 s.down = false，两个都为假 →
    **那个 slot 被静默跳过，程序从来没有收到过一次 "up"**。

之所以一直没出事：上层只用到了 down（点一下 = 关窗口 / 点按钮）。
但只要是需要"收尾"的手势 —— 拖动滚动、长按、惯性滑动 ——
都会永远收不了尾（界面看起来像卡住）。

这份测试用**假的 ffi/bit + 假的事件队列**把 evdev 的字节流喂进去，
验证解码出来的手势快照。lupa 里没有 ffi/bit，所以必须 stub；
但 stub 只替掉"读字节"这一层，**解码状态机是真代码**。

协议要点（Type-B，实机 gt9xx-0）
--------------------------------
* 每一批以 SYN_REPORT(0) 提交；ABS_MT_SLOT 先切换当前槽位
* ABS_MT_TRACKING_ID = -1 表示这根手指离开
* **没有"move"事件** —— 手指移动时 TRACKING_ID 不变，
  所以每一批报出来的还是 phase="down"，只是 x/y 变了。
  判断"拖动还是点击"是上层的事（这一层刻意不做）。
* SYN_DROPPED(3) 表示内核丢了事件，此时当前手势必须作废，
  而且**必须补一条 up**，否则上层永远停在"拖拽中"。
"""
import os
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "rgds_evdev.lua")

# ---------------------------------------------------------------------------
# evdev 常量
# ---------------------------------------------------------------------------
EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT, SYN_DROPPED = 0, 3
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39

TMP = tempfile.mkdtemp(prefix="rgds_touch_")
SYSFS = os.path.join(TMP, "sys", "class", "input")
DEVFS = os.path.join(TMP, "dev", "input")
TDEV = (DEVFS + "/event1").replace("\\", "/")

# 只放一台设备：触摸屏。event1 是真机上的序号（Probe 报告）。
os.makedirs(os.path.join(SYSFS, "event1", "device", "capabilities"),
            exist_ok=True)
os.makedirs(DEVFS, exist_ok=True)
with open(os.path.join(SYSFS, "event1", "device", "name"), "w",
          encoding="utf-8") as f:
    f.write("gt9xx-0\n")
with open(os.path.join(SYSFS, "event1", "device", "capabilities", "key"),
          "w", encoding="utf-8") as f:
    f.write("0\n")
with open(os.path.join(DEVFS, "event1"), "w") as f:
    f.write("")

os.environ["RGDS_SYSFS"] = SYSFS.replace("\\", "/")
os.environ["RGDS_DEVFS"] = DEVFS.replace("\\", "/")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

L.execute(r"""
-- ---------------------------------------------------------------- 假 bit
package.preload["bit"] = function()
  --- ★ 必须是**变参**的。IOC() 是 `bit.bor(a, b, c, d)` 四个参数拼出来的，
  ---   只吃两个的话高位全丢 —— req 算错 → ioctl 拿不到轴范围 →
  ---   归一化悄悄走兜底分支。第一版就栽在这儿（坐标 100 变成 99.90）。
  local function bor(...)
    local n = select("#", ...)
    local maxv = 0
    for i = 1, n do
      local v = select(i, ...) or 0
      if v > maxv then maxv = v end
    end
    local r, m = 0, 1
    while m <= maxv do
      for i = 1, n do
        local v = select(i, ...) or 0
        if math.floor(v / m) % 2 == 1 then r = r + m; break end
      end
      m = m * 2
    end
    return r
  end
  return {
    bor = bor,
    lshift = function(a, n) return (a or 0) * (2 ^ n) end,
  }
end

-- ---------------------------------------------------------------- 假 ffi
-- 只支撑 rgds_evdev 用到的那几件事。
FDS   = {}   -- fd -> path
QUEUE = {}   -- fd -> { {type=,code=,value=}, ... }
SEQFDS = 0
EVSZ = 24    -- struct input_event @ aarch64（真机的值）

ffi = {}
ffi.cdef   = function() end
ffi.sizeof = function() return EVSZ end
ffi.cast   = function(_, v) return v end
ffi.new = function(ctype)
  if ctype:find("input_event") then
    local a = {}
    for i = 0, 63 do a[i] = { type = 0, code = 0, value = 0 } end
    return a
  end
  -- int[6]：给 EVIOCGABS 用。
  --  ★★ 这里**不能**加 __newindex 陷阱！第一版为了"读出来一律是 0"
  --     给了一张带 `__newindex = function() end` 的表，结果 ioctl
  --     写进去的 min/max 全部被丢掉 → query_abs 永远返回 0,0,0 →
  --     归一化静默走"读不到范围"的兜底分支 →
  --     **所有坐标测试都变成恒等映射而假通过**（E3/E4 就是被它骗过的）。
  --     只给 __index 兜底读，写入要真的落到表上。
  return setmetatable({}, { __index = function() return 0 end })
end

-- 可控的轴范围（EVIOCGABS 要走 ioctl 才拿得到）
--   _G.IOCTL_OK = false 时 ioctl 返回 -1 -> 走"读不到范围"的兜底分支
_G.IOCTL_OK = true
_G.ABSINFO = {
  [0x35] = { min = 0,    max = 1023 },   -- X
  [0x36] = { min = 0,    max = 767  },   -- Y
}

ffi.C = {
  open = function(path)
    if not OPEN_OK[path] then return -1 end
    SEQFDS = SEQFDS + 1
    local fd = 100 + SEQFDS
    FDS[fd] = path
    QUEUE[fd] = {}
    return fd
  end,
  close = function(fd) FDS[fd] = nil; QUEUE[fd] = nil; return 0 end,
  ioctl = function(fd, req, buf)
    if not _G.IOCTL_OK then return -1 end
    -- EVIOCGABS 的 nr 字段 = 0x40 + axis，取低 8 位拿回来
    local axis = (req % 256) - 0x40
    local r = _G.ABSINFO[axis]
    if not r then return -1 end
    buf[0] = 0; buf[1] = r.min; buf[2] = r.max
    return 0
  end,
  read = function(fd, buf, count)
    local q = QUEUE[fd]
    if not q then return -1 end
    local maxn = math.floor(count / EVSZ)
    local n = math.min(#q, maxn)
    if n == 0 then return 0 end          -- 无数据 = 非阻塞空读
    for i = 1, n do
      local e = table.remove(q, 1)
      buf[i-1].type  = e.type
      buf[i-1].code  = e.code
      buf[i-1].value = e.value
    end
    return n * EVSZ
  end,
}
package.preload["ffi"] = function() return ffi end

-- ---------------------------------------------------------------- 辅助
function fd_of(path)
  for fd, p in pairs(FDS) do if p == path then return fd end end
  return nil
end

--- 往**当前设备**的队列里塞一个原始事件
--  ★ 必须直接用 _G.DEV.fd，不能用 fd_of(path)：
--    同一个路径被重复打开过之后 FDS 里会有多个 fd 指向它，
--    而 `for fd, p in pairs(FDS)` 的顺序是不确定的 ——
--    事件会有一半概率塞进**已经没人读**的那个 fd，
--    表现成"喂了事件却什么都没发生"。
function _G.TPUSH(t, code, value)
  if not _G.DEV then error("触摸设备没打开") end
  local fd = _G.DEV.fd
  if not QUEUE[fd] then error("队列不存在 fd=" .. tostring(fd)) end
  table.insert(QUEUE[fd], { type = t, code = code, value = value })
end

--- 记录每一批提交（拷成普通表，方便断言）
_G.BATCHES = {}
function _G.COLLECT(ev)
  local copy = {}
  for i = 1, #ev do
    local e = ev[i]
    copy[i] = { slot = e.slot, id = e.id, x = e.x, y = e.y, phase = e.phase }
  end
  _G.BATCHES[#_G.BATCHES + 1] = copy
end
""")

L.execute('OPEN_OK = {}')
L.execute('OPEN_OK["%s"] = true' % TDEV)
L.execute('package.preload["rgds_evdev"] = assert(loadfile("%s"))'
          % SRC.replace("\\", "/"))
L.execute('ev = require("rgds_evdev")')
L.execute('_G.TPATH = "%s"' % TDEV)

print("rgds_evdev 加载成功（触摸解码状态机测试）")
print()

results = []


def rec(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print("%s %-64s %s" % ("OK  " if cond else "FAIL", name, detail))
    return bool(cond)


def eq(name, actual, expected):
    good = actual == expected
    results.append((good, name, actual))
    print("%s %-64s %r (期望 %r)" % ("OK  " if good else "FAIL", name, actual,
                                     expected))
    return good


def run(code):
    L.execute(code)


def open_dev():
    """开一个新的触摸设备（先把上一个关掉，否则同一路径会有多个 fd）"""
    run("if _G.DEV then _G.DEV:close() end")
    run("_G.BATCHES = {}")
    run("_G.DEV = assert(_G.ev.open{ name = 'gt9xx-0' })")
    return "_G.DEV"


def pump():
    run("if _G.DEV then _G.DEV:poll(_G.COLLECT) end")


def push(t, code, value):
    run("_G.TPUSH(%d, %d, %d)" % (t, code, value))


def feed(events, commit=True):
    """喂一组事件，可选地以 SYN_REPORT 提交这一批"""
    for t, c, v in events:
        push(t, c, v)
    if commit:
        push(EV_SYN, SYN_REPORT, 0)
    pump()


def ev_down(slot, x, y, tid):
    return [(EV_ABS, ABS_MT_SLOT, slot),
            (EV_ABS, ABS_MT_TRACKING_ID, tid),
            (EV_ABS, ABS_MT_POSITION_X, x),
            (EV_ABS, ABS_MT_POSITION_Y, y)]


def ev_move(slot, x, y):
    # ★ 移动**不带** TRACKING_ID —— 这正是"一批 down 只是坐标变了"的由来
    return [(EV_ABS, ABS_MT_SLOT, slot),
            (EV_ABS, ABS_MT_POSITION_X, x),
            (EV_ABS, ABS_MT_POSITION_Y, y)]


def ev_up(slot):
    return [(EV_ABS, ABS_MT_SLOT, slot), (EV_ABS, ABS_MT_TRACKING_ID, -1)]


def batches():
    """取回所有批次的 Python 结构"""
    raw = L.eval("_G.BATCHES")
    out = []
    if raw is None:
        return out
    for i in range(1, len(raw) + 1):
        b = raw[i]
        if b is None:
            continue
        items = []
        j = 1
        while True:
            e = b[j]
            if e is None:
                break
            items.append({"slot": e["slot"], "id": e["id"],
                          "x": e["x"], "y": e["y"], "phase": e["phase"]})
            j += 1
        out.append(items)
    return out


def nbatch():
    return len(batches())


def last_batch():
    b = batches()
    return b[-1] if b else []


def phases():
    return [e["phase"] for e in last_batch()]


# ===========================================================================
print("=" * 84)
print("A. 单指：按下 -> 拖动 -> 抬起")
print("=" * 84)

open_dev()

# A1 按下
feed(ev_down(0, 100, 200, 1))
eq("A1 按下后提交一批，且 phase 是 down", nbatch(), 1)
eq("A2 这一批只有一根手指", len(last_batch()), 1)
eq("A3 X 坐标解出来了", last_batch()[0]["x"], 100)
eq("A4 Y 坐标解出来了", last_batch()[0]["y"], 200)
eq("A5 phase = down", last_batch()[0]["phase"], "down")
eq("A6 跟踪 id 带出来了", last_batch()[0]["id"], 1)

# A7/A8 拖动：连续多批，全是 down 但坐标在变
feed(ev_move(0, 120, 230))
feed(ev_move(0, 140, 260))
eq("A7 ★ 拖动会提交多批（手指按着时每批都提交）", nbatch(), 3)
eq("A8 ★★ 拖动的 phase 仍然是 down（evdev 没有 move —— 判断靠上层比坐标）",
   phases(), ["down"])
eq("A9 坐标确实跟着变了", (last_batch()[0]["x"], last_batch()[0]["y"]),
   (140, 260))
eq("A10 拖动时 id 没变（所以上层知道还是同一根手指）",
   last_batch()[0]["id"], 1)

# A11 ★★ 抬起
feed(ev_up(0))
eq("A11 ★★ 抬起会提交一批 phase=up（这里原来漏了 —— up 从来没被报出来过）",
   phases(), ["up"])
eq("A12 up 事件带着最后已知坐标（上层收尾时要用）",
   (last_batch()[0]["x"], last_batch()[0]["y"]), (140, 260))
eq("A13 up 带着**抬起前**的 id（可用来配对手势起止）",
   last_batch()[0]["id"], 1)
eq("A14 抬起这一批只有这一根手指", len(last_batch()), 1)

# A15 抬起之后再抽一轮：不该再报任何东西
n0 = nbatch()
pump()
eq("A15 ★ 抬起后的空轮不再报事件（不会反复报 up）", nbatch(), n0)

# A16 再按一次：新的一批 down，不会和上一轮串
feed(ev_down(0, 10, 20, 7))
eq("A16 再次按下是新的 down", phases(), ["down"])
eq("A17 新的跟踪 id", last_batch()[0]["id"], 7)
eq("A18 新坐标", (last_batch()[0]["x"], last_batch()[0]["y"]), (10, 20))

print()
print("=" * 84)
print("B. 点击 vs 拖动 —— 上层靠「有没有动过」来区分（这一层刻意不做判断）")
print("=" * 84)

open_dev()
# 一次"点击"：按下 -> 抬起，中间只有一批
feed(ev_down(0, 300, 400, 2))
feed(ev_up(0))
bs = batches()
eq("B1 点击 = 两批：down 然后 up", [e["phase"] for b in bs for e in b],
   ["down", "up"])
eq("B2 两批的坐标一致（所以上层会判成点击）",
   (bs[0][0]["x"], bs[0][0]["y"]) == (bs[1][0]["x"], bs[1][0]["y"]), True)

open_dev()
# 一次"拖动"：down -> 三个 move -> up
feed(ev_down(0, 300, 400, 3))
feed(ev_move(0, 305, 440))
feed(ev_move(0, 310, 500))
feed(ev_up(0))
bs = batches()
eq("B3 拖动 = down + 多次位移 + up", len(bs), 4)
first = bs[0][0]
last = bs[-1][0]
eq("B4 ★ 总位移 > 0（上层据此判成拖动，而不是点击）",
   last["y"] - first["y"], 100)

print()
print("=" * 84)
print("C. 多指：slot 独立，抬起只影响那一根")
print("=" * 84)

open_dev()
feed(ev_down(0, 100, 100, 11) + ev_down(1, 900, 700, 12))
eq("C1 两指同时按下 -> 一批两条", len(last_batch()), 2)
eq("C2 ★ 按 slot 排序输出（原来是 pairs 的随机顺序 —— 顺序不定=可能点错按钮）",
   [e["slot"] for e in last_batch()], [0, 1])
eq("C3 两条都是 down", phases(), ["down", "down"])
eq("C4 slot0 的坐标", (last_batch()[0]["x"], last_batch()[0]["y"]), (100, 100))
eq("C5 slot1 的坐标", (last_batch()[1]["x"], last_batch()[1]["y"]), (900, 700))

feed(ev_up(1))
# ★ slot0 还按着，所以这一批里**两条都在**：slot0=down、slot1=up。
#   断言"只有 up"是错的 —— 要紧的是 slot1 抬起了、slot0 没被误报成抬起。
eq("C6 ★ 抬起 slot1 后，同一批里 slot0 仍是 down、slot1 是 up",
   [(e["slot"], e["phase"]) for e in last_batch()], [(0, "down"), (1, "up")])
eq("C7 有一个且只有一个 up", phases().count("up"), 1)
eq("C7a 那个 up 属于 slot1",
   [e["slot"] for e in last_batch() if e["phase"] == "up"], [1])

feed(ev_move(0, 150, 150))
eq("C8 slot0 还在按着 -> 仍然报 down", phases(), ["down"])
eq("C9 而且只有 slot0 一条（slot1 已经走了）", len(last_batch()), 1)

feed(ev_up(0))
eq("C10 slot0 抬起", phases(), ["up"])

print()
print("=" * 84)
print("D. ★★ SYN_DROPPED：内核丢事件时必须补 up")
print("=" * 84)
print("    这一条同样是修过的缺陷：原来 cancel_all() 只是把 down 抹掉，")
print("    上层永远等不到 up —— 正在拖动的手势会一直停在「拖拽中」。")
print()

open_dev()
feed(ev_down(0, 500, 300, 21))
eq("D1 先正常按下", phases(), ["down"])

feed([(EV_SYN, SYN_DROPPED, 0)])
eq("D2 ★★ 丢事件时立刻补一条 up（不能把手指凭空变没）", phases(), ["up"])
eq("D3 up 用的是最后已知坐标", (last_batch()[0]["x"], last_batch()[0]["y"]),
   (500, 300))

n0 = nbatch()
run("_G.BATCHES = {}")
pump()
eq("D4 ★ 补救只做一次（need_resync 已清，不会反复报 up）", nbatch(), 0)

# D5 丢事件之后，新的按下依然正常工作
feed(ev_down(0, 11, 22, 22))
eq("D5 丢事件之后新按下照常工作", phases(), ["down"])
eq("D6 新坐标正确", (last_batch()[0]["x"], last_batch()[0]["y"]), (11, 22))
eq("D7 新 id 正确", last_batch()[0]["id"], 22)

# D8 cancel_all 自己也要返回被抬起的手（这是新加的契约）
#   ★ cancel_all 返回的就是那个列表本身（不是多个返回值），
#     所以**不能**再包一层 `{ ... }` —— 包了的话长度恒为 1，
#     而 [1] 拿到的还是列表、不是条目（第一版就是这么错的）。
open_dev()
feed(ev_down(0, 1, 2, 31))
run("_G.LIFTED = _G.DEV:cancel_all()")
eq("D8 ★ cancel_all 返回被抬起的手指（调用方必须补报 up）",
   L.eval("#_G.LIFTED"), 1)
eq("D9 返回项里有 slot", L.eval("_G.LIFTED[1].slot"), 0)
eq("D10 返回项里有最后坐标", (L.eval("_G.LIFTED[1].x"), L.eval("_G.LIFTED[1].y")),
   (1, 2))
run("_G.LIFTED2 = _G.DEV:cancel_all()")
eq("D11 再调一次返回空（已经没手指了）", L.eval("#_G.LIFTED2"), 0)

# D12 cancel_all 不擅自改 need_resync（重同步由 poll 决定）
#   ★ 断言要写 `is True`：need_resync 在正常 poll 过之后是 false，
#     nil/false 都能骗过一个 `== None` 的写法 —— 那样的断言等于没写。
run("_G.DEV.need_resync = true")
run("_G.DEV:cancel_all()")
rec("D12 ★ cancel_all 不擅自清 need_resync（重同步由 poll 决定）",
    L.eval("_G.DEV.need_resync") is True,
    "need_resync=%s" % L.eval("_G.DEV.need_resync"))
run("_G.DEV.need_resync = false")

print()
print("=" * 84)
print("E. 坐标归一化（EVIOCGABS 实读 / 读不到时兜底）")
print("=" * 84)

open_dev()
# ★★ 元级检查：必须先确认 ioctl 那条路**真的通了**，否则下面所有坐标断言
#     都会退化成"恒等映射"而假通过（E3/E4 第一版就是被这个骗过的）。
eq("E0-1 ★★ ioctl 实读轴范围这条路确实通了（假 ffi 不能把写入吃掉）",
   L.eval("_G.DEV.range_x_ok"), True)
eq("E0-2 读到的 X 上限就是 ABSINFO 里的值", L.eval("_G.DEV.range_x.max"), 1023)
eq("E0-3 读到的 Y 上限就是 ABSINFO 里的值", L.eval("_G.DEV.range_y.max"), 767)

feed(ev_down(0, 0, 0, 41))
eq("E1 最小值 -> 0", (last_batch()[0]["x"], last_batch()[0]["y"]), (0, 0))
feed(ev_move(0, 1023, 767))
eq("E2 最大值 -> 1023 / 767（下屏本地坐标上限）",
   (last_batch()[0]["x"], last_batch()[0]["y"]), (1023, 767))

# 轴范围是 min=100 max=1123（非零起点）-> 要减掉 min
run("_G.ABSINFO[0x35] = { min = 100, max = 1123 }")
open_dev()
feed(ev_down(0, 350, 0, 42))
eq("E3 ★ 轴范围非零起点时要做仿射映射（不是直接用原值）",
   last_batch()[0]["x"], 250)

# 轴范围是 0..2046（分辨率翻倍）-> 要除 2
run("_G.ABSINFO[0x35] = { min = 0, max = 2046 }")
open_dev()
feed(ev_down(0, 600, 0, 43))
eq("E4 ★ 轴范围比屏幕大一倍时要归一化", last_batch()[0]["x"], 300)

# E5 超出范围要裁剪到 0..1023，不能溢出屏幕
run("_G.ABSINFO[0x35] = { min = 0, max = 1023 }")
open_dev()
feed(ev_down(0, 5000, -500, 44))
eq("E5 ★ 超出范围被裁剪（不会画出屏幕外 / 不会负坐标）",
   (last_batch()[0]["x"], last_batch()[0]["y"]), (1023, 0))

# E6 ★★ ioctl 拿不到范围时的兜底：hi<=lo 不能直接返回 0
#     （曾经的实际故障：X 轴范围 0..0 → 怎么点都在最左侧）
#   ★ 这里不能断言"坐标恰好等于 400"：兜底范围用的是 0..1024，
#     而归一化上限是 1023，所以 400 -> 399.6。要紧的是**接近原值、不是 0**。
run("_G.IOCTL_OK = false")
open_dev()
feed(ev_down(0, 400, 300, 45))
gx = last_batch()[0]["x"]
gy = last_batch()[0]["y"]
rec("E6 ★★ ioctl 读不到轴范围时，兜底不能把坐标压成 0（曾经的实际故障）",
    abs(gx - 400) < 2 and abs(gy - 300) < 2, "解出 %s, %s" % (gx, gy))
feed(ev_move(0, 99999, 99999))
eq("E7 兜底路径下超范围仍然裁剪",
   (last_batch()[0]["x"], last_batch()[0]["y"]), (1023, 767))
run("_G.IOCTL_OK = true")

print()
print("=" * 84)
print("F. 边界与健壮性")
print("=" * 84)

open_dev()
eq("F1 空读 -> poll 返回 0", L.eval("_G.DEV:poll(_G.COLLECT)"), 0)

# 只有 ABS 没有 SYN_REPORT：不提交（未完成的报告不能被当成手势）
run("_G.BATCHES = {}")
for t, c, v in ev_down(0, 50, 60, 51):
    push(t, c, v)
pump()
eq("F2 ★ 没有 SYN_REPORT 就不提交（半截报告不能当手势）", nbatch(), 0)

# 补上 SYN_REPORT 后才提交
push(EV_SYN, SYN_REPORT, 0)
pump()
eq("F3 补上 SYN_REPORT 后正常提交", phases(), ["down"])
eq("F4 而且坐标是之前那几个 ABS 给的", last_batch()[0]["x"], 50)

# F5 抬起但**没有坐标**：用最后已知坐标，不能变成 0,0
feed(ev_down(0, 700, 600, 52))
feed(ev_up(0))
eq("F5 ★ 抬起事件本身不带坐标 -> 用最后已知坐标（不能变 0,0）",
   (last_batch()[0]["x"], last_batch()[0]["y"]), (700, 600))

# F6 同一 slot 连续两次按下（驱动抖 / 重复上报）不会崩
open_dev()
feed(ev_down(0, 5, 5, 61))
feed(ev_down(0, 6, 6, 62))
eq("F6 同一 slot 重复按下：不崩，按最新 id 算", last_batch()[0]["id"], 62)
feed(ev_up(0))
eq("F7 然后正常抬起", phases(), ["up"])

# F8 slot 号较大时也不出错
open_dev()
feed(ev_down(5, 800, 400, 71))
eq("F8 slot 5 也正常", last_batch()[0]["slot"], 5)
feed(ev_up(5))
eq("F9 slot 5 也能抬起", phases(), ["up"])

# F10 关闭设备后 fd 被释放
run("_G.DEV:close()")
eq("F10 close 之后 fd 被释放", L.eval("fd_of(_G.TPATH)"), None)

print()
print("=" * 84)
failed = [r for r in results if not r[0]]
if failed:
    print("失败 %d 项：" % len(failed))
    for _, name, detail in failed:
        print("  - %s  %s" % (name, detail))
    sys.exit(1)
print("全部 %d 项通过 ✓" % len(results))
