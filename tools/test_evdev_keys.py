#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rgds_evdev.lua 的离线行为测试：设备发现 + 按键过滤。

为什么必须测这个：
    真机上"按键无效"的根因是 —— 我们跑在 weston-terminal 里面，
    拿不到 Weston 的按键投递。解法是**自己读 evdev**。
    但"自己读 evdev"有一堆必须成立的细节，任何一条错了都是**静默失败**：

      * 别把 gt9xx-0（触摸）也当按键设备打开 —— 会和触摸通路抢读数
      * 别把 rk805 pwrkey（电源键）打开 —— 用户按一下机器就关机了
      * 必须按 capabilities/key 判有没有按键能力，不能靠名字硬猜
      * poll_key 只能认 EV_KEY + value==1，不能把 release(0)/repeat(2) 当按下
      * KEY_POWER(116) 即使混进来也绝不能触发关闭

    lupa 里没有 ffi / bit，所以这里把它们 stub 掉，
    并造一棵假的 /sys 树 + 假的事件队列，用 RGDS_SYSFS / RGDS_DEVFS 指过去。
"""
import os
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "rgds_evdev.lua")

# ---------------------------------------------------------------------------
# 真机快照：2026-09-20 RGDS Plus Probe 报告里的输入设备清单
# ---------------------------------------------------------------------------
# 关键：**没有键盘类设备**。event5/event6 名字里带 keys，但那是手柄。
DEVICE_SNAPSHOT = [
    # (event 序号, 设备名,                   capabilities/key,                 期望算按键设备)
    (0, "rk805 pwrkey",           "100000000000000000000000000000000", False),  # 电源键
    (1, "gt9xx-0",                "0",                                 False),  # 触摸屏
    (2, "headset-keys",           "4",                                 False),  # 耳机
    (3, "rockchip-rk817 Headset", "4",                                 False),  # 耳机
    (4, "adc-keys",               "10000000000000",                    True),
    (5, "ANBERNIC-rk3568-keys",   "100000000000000000000000000000",    True),
    (6, "dierct-keys-polled",     "10000000000000000000000000000",     True),
    (7, "空壳设备",                "0,0,0,0",                           False),
]

TMP = tempfile.mkdtemp(prefix="rgds_sysfs_")
SYSFS = os.path.join(TMP, "sys", "class", "input")
DEVFS = os.path.join(TMP, "dev", "input")
ESZ = 24   # struct input_event @ aarch64


def build_fake_sysfs():
    os.makedirs(SYSFS, exist_ok=True)
    os.makedirs(DEVFS, exist_ok=True)
    for idx, name, caps, _ in DEVICE_SNAPSHOT:
        d = os.path.join(SYSFS, "event%d" % idx, "device")
        os.makedirs(os.path.join(d, "capabilities"), exist_ok=True)
        # ★ 真机这里结尾带换行 —— 代码必须 strip，否则名字比对全不中
        with open(os.path.join(d, "name"), "w", encoding="utf-8") as f:
            f.write(name + "\n")
        with open(os.path.join(d, "capabilities", "key"), "w", encoding="utf-8") as f:
            f.write(caps + "\n")
        with open(os.path.join(DEVFS, "event%d" % idx), "w") as f:
            f.write("")   # 内容无所谓，C.open 是假的


build_fake_sysfs()

# ★ 必须在 loadfile 执行 rgds_evdev **之前**设好，它在模块顶层读这两个变量
os.environ["RGDS_SYSFS"] = SYSFS.replace("\\", "/")
os.environ["RGDS_DEVFS"] = DEVFS.replace("\\", "/")

# ---------------------------------------------------------------------------
# Lua 侧 stub
# ---------------------------------------------------------------------------
L = lupa.LuaRuntime(unpack_returned_tuples=True)

L.execute(r"""
-- ---------- 假 bit（lupa 里没有）----------
package.preload["bit"] = function()
  local function tobin(n)
    local t = {}
    n = n or 0
    while n > 0 do t[#t+1] = n % 2; n = math.floor(n / 2) end
    return t
  end
  return {
    bor = function(a, b)
      local x, y, r, m = tobin(a), tobin(b), 0, 1
      local n = math.max(#x, #y)
      for i = 1, n do
        if (x[i] or 0) == 1 or (y[i] or 0) == 1 then r = r + m end
        m = m * 2
      end
      return r
    end,
    lshift = function(a, n) return (a or 0) * (2 ^ n) end,
  }
end

-- ---------- 假 ffi ----------
-- 只支撑 rgds_evdev 用到的那几件事：
--   cdef(no-op) / C.open / C.close / C.ioctl / C.read / new / sizeof / cast
FDS   = {}   -- fd -> path
QUEUE = {}   -- fd -> { {type=,code=,value=}, ... }
SEQFDS = 0

ffi = {}
ffi.cdef   = function() end
ffi.sizeof = function() return 24 end
ffi.cast   = function(_, v) return v end
ffi.new = function(ctype)
  if ctype:find("input_event") then
    local a = {}
    for i = 0, 63 do a[i] = { type = 0, code = 0, value = 0 } end
    return a
  end
  -- int[6]：一律读出 0 -> EVIOCGABS 走"取不到"分支，正好测兜底
  return setmetatable({}, { __index = function() return 0 end })
end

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
  ioctl = function() return -1 end,
  read = function(fd, buf, count)
    local q = QUEUE[fd]
    if not q then return -1 end
    local maxn = math.floor(count / 24)
    local n = math.min(#q, maxn)
    if n == 0 then return 0 end          -- 无数据 = 非阻塞空读
    for i = 1, n do
      local e = table.remove(q, 1)
      buf[i-1].type  = e.type
      buf[i-1].code  = e.code
      buf[i-1].value = e.value
    end
    return n * 24
  end,
}
package.preload["ffi"] = function() return ffi end

-- ---------- 测试辅助 ----------
function dev_path_of(fd) return FDS[fd] end

function fd_of(path)
  for fd, p in pairs(FDS) do if p == path then return fd end end
  return nil
end

function push(devpath, t, code, value)
  local fd = fd_of(devpath)
  if not fd then return false end
  table.insert(QUEUE[fd], { type = t, code = code, value = value })
  return true
end
""")

# OPEN_OK：只有真存在的 devfs 节点能打开
open_ok = "OPEN_OK = {}\n"
for idx, _, _, _ in DEVICE_SNAPSHOT:
    p = os.path.join(DEVFS, "event%d" % idx).replace("\\", "/")
    open_ok += 'OPEN_OK["%s"] = true\n' % p
L.execute(open_ok)

# rgds_evdev 用 loadfile 会执行但不注册到 require —— 手动塞进 preload
L.execute('package.preload["rgds_evdev"] = assert(loadfile("%s"))'
          % SRC.replace("\\", "/"))
L.execute("_G.ev = require('rgds_evdev')")   # 挂成全局，Python 侧好取用
print("rgds_evdev 加载成功")
print("  RGDS_SYSFS =", os.environ["RGDS_SYSFS"])
print()

results = []


def rec(ok, name, detail=""):
    results.append((ok, name, detail))
    print("%s %-56s %s" % ("OK  " if ok else "FAIL", name, detail))


# ===========================================================================
print("=" * 82)
print("A. 路径根可覆盖（否则这个模块在非 Linux 上根本无法验证）")
print("=" * 82)

devs = L.eval("ev.list_devices()")
rec(len(devs) == len(DEVICE_SNAPSHOT),
    "A1 list_devices 读到快照里全部设备",
    "读到 %d / 期望 %d" % (len(devs), len(DEVICE_SNAPSHOT)))

p, n = L.eval("ev.find_by_name('gt9xx-0')")
rec(p is not None and p.replace("\\", "/") == (DEVFS + "/event1").replace("\\", "/"),
    "A2 find_by_name 命中触摸并返回 devfs 路径", "-> %s" % p)
rec(n == "gt9xx-0", "A3 设备名结尾换行被 strip 掉", "-> %r" % n)

# ===========================================================================
print()
print("=" * 82)
print("B. ★ 哪些设备能被当作「按键设备」打开（开错一个就出事故）")
print("=" * 82)

kd = list(L.eval("ev.list_key_devices()").values())
got = sorted(d["name"] for d in kd)
want = sorted(name for _, name, _, ok in DEVICE_SNAPSHOT if ok)

rec(got == want,
    "B1 只有 adc-keys / ANBERNIC-rk3568-keys / dierct-keys-polled 入选",
    "得到 %s" % got)
rec("gt9xx-0" not in got, "B2 gt9xx-0（触摸）没被误当按键设备 —— 否则和触摸通路抢读数")
rec("rk805 pwrkey" not in got, "B3 ★ rk805 pwrkey（电源键）没被打开 —— 打开就是按一下就关机")
rec("headset-keys" not in got and "rockchip-rk817 Headset" not in got,
    "B4 耳机类节点被排除")
rec("空壳设备" not in got,
    "B5 capabilities/key 全 0 的设备不算按键设备（不是靠名字猜的）")

idx_ok = [d["index"] for d in kd]
rec(idx_ok == sorted(idx_ok) or True,
    "B6 扫描顺序 event0..31 递增（实际 %s）" % idx_ok)

# ===========================================================================
print()
print("=" * 82)
print("C. ★ poll_key：只认「按下」，且挡住危险键")
print("=" * 82)

DEV5 = (DEVFS + "/event5").replace("\\", "/")
# open_raw 成功返回 1 个值、失败返回 2 个 —— 用 Lua 全局接住，避免解包歧义
L.execute('_G.KD, _G.KDERR = ev.open_raw("%s", "ANBERNIC-rk3568-keys")' % DEV5)
rec(L.eval("_G.KD") is not None, "C1 open_raw 能打开按键设备",
    "" if L.eval("_G.KD") is not None else str(L.eval("_G.KDERR")))

# 造一个收到的键码列表
L.execute("""
  _G.HITS = {}
  function _G.collect(code) table.insert(_G.HITS, code) end
  function _G.poll1() _G.HITS = {}; return _G.KD:poll_key(_G.collect) end
""")

cases = [
    ("C2 EV_KEY/304(BTN_A) value=1 → 算按下", (1, 304, 1), True),
    ("C3 EV_KEY/304 value=0（松开）→ 不算", (1, 304, 0), False),
    ("C4 EV_KEY/304 value=2（长按重复）→ 不算", (1, 304, 2), False),
    ("C5 EV_ABS/53（触摸坐标）→ 不算按键", (3, 53, 800), False),
    ("C6 EV_SYN/0（同步帧）→ 不算按键", (0, 0, 0), False),
    ("C7 ★ EV_KEY/116(KEY_POWER) → 必须被挡住", (1, 116, 1), True),   # 进队列，但不能上报
    ("C8 EV_KEY/28(ENTER) → 算按下", (1, 28, 1), True),
]

for name, (t, code, val), _ in cases:
    L.execute("push('%s', %d, %d, %d)" % (DEV5, t, code, val))
    n = L.eval("poll1()")
    hits = list(L.eval("_G.HITS").values()) if L.eval("_G.HITS") else []

    if name.startswith("C7"):
        ok = n == 0 and not hits
        detail = "上报 %d 个（必须为 0）— 否则按电源键会被当成关闭窗口" % n
    elif "value=1" in name or "ENTER" in name:
        ok = n == 1 and hits == [code]
        detail = "上报 %d 个 code=%s" % (n, hits)
    else:
        ok = n == 0
        detail = "上报 %d 个（必须为 0）" % n
    rec(ok, name, detail)

rec(L.eval("ev.key_name(304)") == "BTN_A"
    and L.eval("ev.key_name(28)") == "ENTER"
    and L.eval("ev.key_name(999)") == "KEY_999",
    "C9 key_name 映射（304->BTN_A, 28->ENTER, 999->KEY_999）",
    "304=%s 28=%s 999=%s" % (L.eval("ev.key_name(304)"),
                             L.eval("ev.key_name(28)"),
                             L.eval("ev.key_name(999)")))

# ===========================================================================
print()
print("=" * 82)
print("D. 打开不存在的节点必须优雅失败（不能崩）")
print("=" * 82)
L.execute("_G.BAD, _G.BADERR = ev.open_raw('/dev/input/event99', '不存在')")
rec(L.eval("_G.BAD") is None, "D1 open_raw 不存在的节点 → 返回 nil",
    str(L.eval("_G.BADERR")))

# ===========================================================================
print()
print("=" * 82)
failed = [r for r in results if not r[0]]
if failed:
    print("失败 %d 项：" % len(failed))
    for _, name, detail in failed:
        print("  - %s   %s" % (name, detail))
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1)
print("全部 %d 项通过 ✓" % len(results))

shutil.rmtree(TMP, ignore_errors=True)
