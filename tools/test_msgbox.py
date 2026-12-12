#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端模拟 msgbox_app.lua 的输入分发 + 退出标记契约 + 双屏布局。

验证目标：
    * 触摸点击能关闭窗口（本版唯一被实机验证过的关闭通路）
    * 物理按键通路**默认关闭**（纯触摸策略），提示文字要诚实
    * 跨脚本契约：输入触发退出 → 写标记 + 由调用方按退出码 10 认账；
      到时退出 → **不写**标记（否则会把"没人操作"报成"输入生效"）
    * 界面画在【下屏】（rgds_screen 决定），坐标要偏移 1024

★ 这一轮还修掉了两个真 bug，都要有断言守住：
    ① msgbox 原来是**独立游戏目录** → require("rgds_input") 在 LÖVE 的沙箱里
       找不到 → 输入层静默失效 → 窗口根本关不掉。现在它是同目录下的一个
       应用模块（msgbox_app.lua），所以本测试直接 loadfile 它 —— 能 load 成功
       本身就是"共用模块"这一点的体现。
    ② 原来没有 conf.lua → LÖVE 默认 800x600 窗口 → 1024x768 的界面被裁。
       （用户反馈的"预览图显示不完整"）现在 conf.lua 明确 1024x768。
"""
import os
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
MSGBOX = os.path.join(APP, "msgbox_app.lua")
SCREEN = os.path.join(APP, "rgds_screen.lua")

# 标记文件要落在这个目录下，所以先造好
TMP = tempfile.mkdtemp(prefix="rgds_msgbox_")
LOGDIR = os.path.join(TMP, "logs")
os.makedirs(LOGDIR, exist_ok=True)
FLAG = os.path.join(LOGDIR, "input_seen.flag")
TMPF = TMP.replace("\\", "/")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

BOOT = r"""
-- ===== stub LÖVE =====
-- ★ 时钟必须可控：msgbox 现在收到输入后**不立刻退**，
--   而是亮 1.4s 横幅再退（否则用户分不清"输入生效"和"到时自动退"）。
_G.NOW  = 0
_G.QUIT = false
_G.TAPS = {}
_G.RENDERED = {}

-- ★ 环境变量可控
_G.ENV = { RGDS_TT_ROOT = "__ROOT__", RGDS_MSG_HOLD = "15" }
os.getenv = function(k) return _G.ENV[k] end

_G.DESKTOP = { 2048, 768 }
_G.CUR     = { 2048, 768 }

-- ★ setMode 的可编程结果。
--   默认（MODE_HINT 为空）= "要多大给多大"。
--   填了 MODE_HINT[n] 就表示"第 n 档 setMode 之后实际只有这么大" ——
--   用来模拟"Weston 把两路 DSI 拆成两个 1024x768 输出，开不出 2048"。
--   （rgds_screen 现在是**四档都试**，所以不给个"真的开不出来"的信号，
--     它就会成功拿到双屏，"退回单屏"这条分支根本走不到。）
_G.MODE_HINT = {}
_G.SETMODE_N = 0

love = {}
love.event = { quit = function() _G.QUIT = true end }
love.timer = { getTime = function() return _G.NOW end }
love.window = {
  setTitle = function() end,
  setPosition = function() end,
  getDesktopDimensions = function() return _G.DESKTOP[1], _G.DESKTOP[2] end,
  setMode = function(w, h)
    _G.SETMODE_N = _G.SETMODE_N + 1
    local hint = _G.MODE_HINT[_G.SETMODE_N]
    if hint then _G.CUR = { hint[1], hint[2] } else _G.CUR = { w, h } end
    return true
  end,
}
love.joystick = {
  getJoysticks = function() return _G.FAKE_JOYSTICKS or {} end,
}
love.graphics = {
  newFont            = function(sz) return { size = sz } end,
  getFont            = function() return { size = 12 } end,
  setFont            = function() end,
  setColor           = function() end,
  setBackgroundColor = function() end,
  setScissor         = function() end,
  push               = function() end,
  pop                = function() end,
  translate          = function() end,
  rectangle          = function() end,
  circle             = function() end,
  line               = function() end,
  print              = function(s) table.insert(_G.RENDERED, tostring(s)) end,
  printf             = function(s) table.insert(_G.RENDERED, tostring(s)) end,
  clear              = function() end,
  getWidth           = function() return 2048 end,
  getHeight          = function() return 768 end,
  getDimensions      = function() return _G.CUR[1], _G.CUR[2] end,
}

-- ★ 模拟 main.lua 分发器的转发 —— 真机上走的就是 dispatcher -> app.xxx。
--   所以测试里写 love.mousepressed(...) 才等价于真实路径。
for _, n in ipairs({ "keypressed", "joystickpressed", "gamepadpressed",
                     "joystickaxis", "gamepadaxis",
                     "mousepressed", "touchpressed" }) do
  love[n] = function(...)
    if _G.APP and _G.APP[n] then _G.APP[n](...) end
  end
end

-- ===== rgds_evdev stub：触摸一律失败，按键设备可编程 =====
_G.FAKE_KEYDEVS = {}
_G.RAW = {}

package.preload["rgds_evdev"] = function()
  return {
    open         = function() return nil, "stub: 无触摸（预期）" end,
    list_devices = function() return {} end,
    list_key_devices = function()
      local out = {}
      for i, d in ipairs(_G.FAKE_KEYDEVS) do
        out[i] = { index = i - 1, name = d.name, dev = d.dev }
      end
      return out
    end,
    open_raw = function(path, name)
      if not _G.RAW[path] then return nil, "stub: 未注册 " .. tostring(path) end
      _G.RAW[path].batch = _G.RAW[path].batch or {}
      return {
        path = path, name = name,
        poll_key = function(self, cb)
          local b = _G.RAW[path].batch
          local n = 0
          for _, c in ipairs(b) do n = n + 1; if cb then cb(c) end end
          _G.RAW[path].batch = {}
          return n
        end,
        close = function() end,
      }
    end,
    key_name = function(code) return "KEY_" .. tostring(code) end,
  }
end

package.preload["rgds_input"] = assert(loadfile("__INPUT__"))
package.preload["rgds_screen"] = assert(loadfile("__SCREEN__"))
"""

boot = (BOOT.replace("__INPUT__", os.path.join(APP, "rgds_input.lua").replace("\\", "/"))
            .replace("__SCREEN__", SCREEN.replace("\\", "/"))
            .replace("__ROOT__", TMPF))
L.execute(boot)
L.execute("_G.SC = require('rgds_screen')")

# 正文文件
# ★ 放测试自己的临时目录，**不要放 dist/** ——
#   测试的残留物混进交付目录里，下一轮很容易被误当成"包里本来就有的东西"。
body = os.path.join(TMP, "msgbox_body.txt")
os.makedirs(os.path.dirname(body), exist_ok=True)
with open(body, "w", encoding="utf-8") as f:
    f.write("=== 测试正文 ===\n这是一段用于验证的文本。\n")
BODY_LUA = body.replace("\\", "/").replace('"', '\\"')
MSGBOX_LUA = MSGBOX.replace("\\", "/")

results = []


def reset(keydevs=None, env=None):
    """重新加载 msgbox（模拟一次新的窗口生命周期）。

    ★ keydevs 必须在 love.load() **之前**注册好 ——
      rgds_input.attach 是在 love.load 里跑的。注册晚了就变成
      "一个按键设备都没有"，于是"按键无效"的假象又出现了（踩过）。
    """
    keydevs = keydevs or []
    L.execute("""
        _G.NOW  = 0
        _G.QUIT = false
        _G.RENDERED = {}
        _G.FAKE_JOYSTICKS = {}
        _G.FAKE_KEYDEVS = {}
        _G.RAW = {}
        _G.SETMODE_N = 0
        _G.CUR = { _G.DESKTOP[1], _G.DESKTOP[2] }
        _G.ENV = { RGDS_TT_ROOT = "%s", RGDS_MSG_HOLD = "15" }
    """ % TMPF)
    for k, v in (env or {}).items():
        L.execute('_G.ENV["%s"] = "%s"' % (k, v))

    for i, p in enumerate(keydevs):
        L.execute('_G.FAKE_KEYDEVS[%d] = { name="fake%d", dev="%s" }' % (i + 1, i, p))
        L.execute('_G.RAW["%s"] = { batch = {} }' % p)

    # ★ 分发器会说 `love <app> msgbox <body> <title> <hold>` —— 参数位要一致
    L.execute("""
        package.loaded["msgbox_app"] = nil
        local chunk = assert(loadfile("%s"))
        local app = chunk()
        _G.APP = app
        app.load({ "msgbox", "%s", "测试标题", "15" })
    """ % (MSGBOX_LUA, BODY_LUA))
    if os.path.exists(FLAG):
        os.remove(FLAG)


def advance(sec):
    L.execute("_G.NOW = _G.NOW + %r; _G.APP.update(0.016)" % sec)


def feed(label, setup, expect_input=True, keydevs=None, env=None):
    reset(keydevs, env)
    if isinstance(setup, str):
        L.execute(setup)
    else:
        setup()

    # ① 输入刚发生的那一刻：不该立刻退出（要先亮横幅）
    quit_immediate = L.eval("_G.QUIT")

    # ② 推进 3 秒（> BANNER_MS=1.4）后必须退出
    advance(3.0)
    quit_final = L.eval("_G.QUIT")
    flag = os.path.exists(FLAG)

    if expect_input:
        ok = (quit_final is True) and flag and (quit_immediate is False)
        detail = "立即退=%s 稍后退=%s 标记=%s" % (quit_immediate, quit_final, flag)
    else:
        ok = (quit_final is False) and (not flag)
        detail = "立即退=%s 稍后退=%s 标记=%s（都应为 False/无）" % (
            quit_immediate, quit_final, flag)
    results.append((ok, label, detail))
    print("%s %-52s %s" % ("OK  " if ok else "FAIL", label, detail))


def check(label, cond, detail=""):
    results.append((cond, label, detail))
    print("%s %-52s %s" % ("OK  " if cond else "FAIL", label, detail))


def rendered():
    return " | ".join(str(x) for x in L.eval("_G.RENDERED").values())


print("=" * 88)
print("msgbox_app 端到端测试（纯触摸 + 双屏 + 退出标记契约）")
print("=" * 88)

# ===========================================================================
print()
print("--- A. ★ 触摸必须能关闭（本版唯一被实机验证过的通路）---")
feed("A1 love.mousepressed（SDL 把触摸当鼠标送）",
     "love.mousepressed(300, 400, 1)")
feed("A2 love.touchpressed（原生触摸事件）",
     "love.touchpressed(1, 500, 600)")
feed("A3 触摸在窗口右半（下屏区域 1024+300=1324）",
     "love.mousepressed(1324, 400, 1)")

# ===========================================================================
print()
print("--- B. 双屏：界面必须画在【下屏】---")
reset()
L.execute("_G.APP.draw()")
r = rendered()
check("B1 屏幕模式写进渲染输出（用户一眼能看到）", "双屏" in r, r[:120])
check("B2 ★ 双屏下 lower_x = 1024（界面要右移 1024 才落在触摸屏上）",
      L.eval("SC.lower_rect().x") == 1024, "lower_x=%s" % L.eval("SC.lower_rect().x"))
check("B3 双屏时不该报「单屏」警告", L.eval("SC.warning()") is None,
      str(L.eval("SC.warning()")))

# 桌面只有 1024，**而且真的开不出 2048** → 必须退回单屏并报警
# （rgds_screen 现在四档都试，所以要给出"每档都只有 1024"的信号，
#   否则它会成功拿到双屏 —— 那就不是在测"退回单屏"这条分支了）
L.execute("_G.DESKTOP = {1024, 768}")
L.execute("_G.MODE_HINT = { {1024,768}, {1024,768}, {1024,768}, {1024,768} }")
reset()
L.execute("_G.APP.draw()")
r2 = rendered()
check("B4 桌面只有 1024 且开不出 2048 → 退回单屏并画出警告",
      "单屏" in r2 or "上屏" in r2, r2[:160])
L.execute("_G.MODE_HINT = {}")
L.execute("_G.DESKTOP = {2048, 768}")

# ===========================================================================
print()
print("--- C. ★ 物理按键通路默认关闭（纯触摸策略）---")
print("      知喵~：『是否可以考虑这个项目只用触摸，不用按键』")


def evdev_press(code):
    def go():
        L.execute('_G.RAW["%s"].batch = { %d }' % (DEV5, code))
        L.execute("_G.APP.update(0.016)")
    return go


DEV5 = "/dev/input/event5"

feed("C1 ★ 默认（纯触摸）：evdev 塞 BTN_A(304) 也不该关闭",
     evdev_press(304), expect_input=False, keydevs=[DEV5])
feed("C2 ★ 默认（纯触摸）：ENTER(28) 也不该关闭",
     evdev_press(28), expect_input=False, keydevs=[DEV5])
feed("C3 RGDS_INPUT_KEYS=1 时才走 evdev 按键",
     evdev_press(304), expect_input=True, keydevs=[DEV5],
     env={"RGDS_INPUT_KEYS": "1"})

reset([DEV5])
L.execute("_G.APP.draw()")
r3 = rendered()
check("C4 ★ 纯触摸提示里**不含**「机身任意键」（否则用户会自责）",
      "机身" not in r3, r3[-200:])
check("C5 纯触摸提示里**含**「点击」", "点击" in r3, r3[-200:])
for line in L.eval("_G.RENDERED").values():
    if "关闭" in str(line) or "秒后" in str(line):
        print("       渲染行：%s" % line)
        break

# ===========================================================================
print()
print("--- D. LÖVE 侧回调（本机收不到，留给 USB 键盘）---")
feed("D1 键盘 ESC", "love.keypressed('escape')")
feed("D2 无效键 'z' 不应关闭", "love.keypressed('z')", expect_input=False)
feed("D3 摇杆漂移 0.25（死区内）不应关闭",
     "love.joystickaxis(nil, 'leftx', 0.25)", expect_input=False)

# ===========================================================================
print()
print("--- E. ★ 到时退出必须**不写**标记（否则把'没人操作'报成'输入生效'）---")
reset()
L.execute("for i = 1, 1000 do _G.NOW = _G.NOW + 0.02; _G.APP.update(0.02) end")
check("E1 到时（约 20s）自动退出", L.eval("_G.QUIT") is True,
      "quit=%s" % L.eval("_G.QUIT"))
check("E2 ★ 到时退出不写标记文件", not os.path.exists(FLAG),
      "标记存在=%s" % os.path.exists(FLAG))

# ===========================================================================
print()
print("--- F. 屏幕渲染：输入确认横幅 ---")
reset()
L.execute("love.mousepressed(300, 400, 1)")
L.execute("_G.RENDERED = {}; _G.APP.draw()")
r4 = rendered()
check("F1 ★ 出现「输入已收到」横幅（否则用户分不清是点击生效还是到时自动退）",
      "输入已收到" in r4, r4[:200])
check("F2 横幅里写出触发原因", "鼠标/触摸" in r4 or "触摸" in r4, r4[:200])

# ===========================================================================
print()
print("--- G. 日志与标记落盘位置正确（调用方要能读到）---")
reset()
check("G1 标记文件不在启动时就存在", not os.path.exists(FLAG), FLAG)
check("G2 诊断日志写在 RGDS_TT_ROOT/logs/msg.log",
      os.path.exists(os.path.join(LOGDIR, "msg.log")),
      os.path.join(LOGDIR, "msg.log"))

# ===========================================================================
print()
print("=" * 88)
failed = [r for r in results if not r[0]]
if failed:
    print("失败 %d 项：" % len(failed))
    for _, name, detail in failed:
        print("  - %s   %s" % (name, detail))
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1)
print("全部 %d 项通过 ✓" % len(results))
shutil.rmtree(TMP, ignore_errors=True)
