#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在真实 Lua 运行时里模拟 rgds_input，验证输入分发 + ★纯触摸默认开关。

为什么必须做这一步：
    "写了 love.keypressed 回调" ≠ "按键真的会生效"。
    本机的坑就是——回调写了，但设备是手柄，回调根本不触发；
    更要命的是我们跑在 weston-terminal 里，**连 Weston 的按键投递都收不到**。

    → 所以真正的按键通路是 rgds_input 内部的 evdev 直读。

★ 本轮（第 4 轮）新增的重点：**物理按键通路默认必须是关的**。

    知喵~ 拍板：这个项目按【纯触摸】推进 —— 触摸已实机验证，按键的修法还没。
    所以这里要断言的不是"按键能用"，而是：

        * 默认（什么都不设）→ 一个按键设备都不打开
        * 但**扫描**照做（只读 /sys），将来补按键时数据还在
        * 提示文字里**不许**出现"机身任意键"（否则用户按不动会以为是自己手的问题）
        * 显式开关（opts.enableKeys / RGDS_INPUT_KEYS=1）能把它打开
        * 触摸在任何模式下都必须能关闭（这是本版唯一被验证过的通路）

★ 场景 G 是后补的（本轮），它补的是**拖动**：
    修好 rgds_evdev 的"从不报 up"之后，手指移动开始以一串 down 的形式涌现
    （Type-B 移动不换 TRACKING_ID），于是"一串 down 里哪些是移动"成了新问题。
    不分的话，拖动一次 = 连点几十次，按钮会乱触发。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "rgds_input.lua")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
_G.FIRED = {}

love = {}
love.joystick = {
  getJoysticks = function() return _G.FAKE_JOYSTICKS or {} end,
}
love.timer = { getTime = function() return 0 end }

-- ★ 环境变量改成**完全可控**的查表。
--   为什么：Python 的 os.environ 改的是本进程 CRT 的 env，
--   而 lupa 里的 Lua 可能是另一套 CRT，os.getenv 读不到 —— 那样测试会
--   静默走"默认值"分支，把"开关没生效"误报成"开关是对的"。这里直接换掉。
_G.ENV = {}
os.getenv = function(k) return _G.ENV[k] end

-- ---------------------------------------------------------------------------
-- rgds_evdev stub
--   * 触摸：由 _G.TOUCH_OK 决定能不能打开；事件队列是 _G.TOUCH_BATCH
--   * 按键：设备列表 _G.FAKE_KEYDEVS，事件队列 _G.RAW[path].batch
-- ---------------------------------------------------------------------------
_G.FAKE_KEYDEVS = {}
_G.RAW = {}
_G.CLOSED = {}
_G.SCAN_CALLS = 0
_G.TOUCH_OK = false
_G.TOUCH_BATCH = {}
-- ★ 排队等待后续批次的事件：一次 poll 只交出一批，
--   这样才能模拟"下 -> 动 -> 抬"这种**跨批**的手势。
_G.TOUCH_MORE = {}

package.preload["rgds_evdev"] = function()
  return {
    open = function()
      if not _G.TOUCH_OK then
        return nil, "stub: 无触摸设备（本用例不测触摸）"
      end
      return {
        path = "/dev/input/event1", name = "gt9xx-0", ev_size = 24, grabbed = true,
        axis_ranges = function()
          return { x = { min = 0, max = 1024, x_ok = true, y_ok = true },
                   y = { min = 0, max = 768,  x_ok = true, y_ok = true } }
        end,
        grab = function() return true end,
        close = function() _G.TOUCH_CLOSED = true end,
        -- ★ 一次 poll 只交出一批事件，等价于"内核一个 SYN_REPORT"。
        --   排了 _G.TOUCH_MORE 就先吐队首；否则吐当前这一批。
        --   rgds_evdev 那边确实是一批一批地报的，这里必须同构，
        --   否则测不出"跨批的同一根手指"该怎么算。
        poll = function(self, cb)
          local b
          if #_G.TOUCH_MORE > 0 then
            b = table.remove(_G.TOUCH_MORE, 1)
          else
            b = _G.TOUCH_BATCH
            _G.TOUCH_BATCH = {}
          end
          if cb and b and #b > 0 then cb(b) end
        end,
      }
    end,

    list_key_devices = function()
      _G.SCAN_CALLS = _G.SCAN_CALLS + 1
      local out = {}
      for i, d in ipairs(_G.FAKE_KEYDEVS) do
        out[i] = { index = i - 1, name = d.name, dev = d.dev }
      end
      return out
    end,

    open_raw = function(path, name)
      if not _G.RAW[path] then
        return nil, "stub: 未注册的节点 " .. tostring(path)
      end
      _G.RAW[path].batch = _G.RAW[path].batch or {}
      return {
        path = path, name = name, closed = false,
        poll_key = function(self, cb)
          local b = _G.RAW[path].batch
          local n = 0
          for _, c in ipairs(b) do n = n + 1; if cb then cb(c) end end
          _G.RAW[path].batch = {}      -- 一次读空，跟非阻塞 evdev 语义一致
          return n
        end,
        close = function(self) self.closed = true; _G.CLOSED[path] = true end,
      }
    end,

    key_name = function(code) return "KEY_" .. tostring(code) end,
  }
end

function make_joy(names)
  local list = {}
  for i, n in ipairs(names) do
    list[i] = { getName = function() return n end }
  end
  return list
end

-- ★ 关键：loadfile 只是执行 chunk，不会注册到 package.loaded。
--   必须手动塞进 preload，后续 require('rgds_input') 才拿得到。
package.preload["rgds_input"] = assert(loadfile("__SRC__"))
"""

stub = STUB.replace("__SRC__", SRC.replace("\\", "/"))
L.execute(stub)

L.eval("require('rgds_input')")
print("模块加载成功")
print()

results = []


def set_env(**kv):
    """设置 Lua 侧看到的环境变量"""
    L.execute("_G.ENV = {}")
    for k, v in kv.items():
        if v is None:
            continue
        L.execute('_G.ENV["%s"] = "%s"' % (k, v))


def setup(joysticks=None, keydevs=None, env=None, touch=False):
    joysticks = joysticks or []
    if joysticks:
        names = ", ".join('"%s"' % j["name"] for j in joysticks)
        L.execute(f"_G.FAKE_JOYSTICKS = {{ make_joy({{{names}}}) }}")
    else:
        L.execute("_G.FAKE_JOYSTICKS = {}")

    # ★ keydevs 必须在这之前注册好 —— attach() 里会去 list_key_devices()
    keydevs = keydevs if keydevs is not None else []
    L.execute("_G.FAKE_KEYDEVS = {}; _G.RAW = {}; _G.CLOSED = {}; _G.SCAN_CALLS = 0")
    for i, path in enumerate(keydevs):
        L.execute('_G.FAKE_KEYDEVS[%d] = { name = "fake%d", dev = "%s" }' % (i + 1, i, path))
        L.execute('_G.RAW["%s"] = { batch = {} }' % path)

    L.execute("_G.TOUCH_OK = %s; _G.TOUCH_BATCH = {}; _G.TOUCH_MORE = {}; "
              "_G.TOUCH_CLOSED = false"
              % ("true" if touch else "false"))
    set_env(**(env or {}))


def attach(touch=None, **opts):
    """在当前 setup 之上挂一次输入（touch=None 表示沿用 setup 里的设置）"""
    if touch is not None:
        L.execute("_G.TOUCH_OK = %s; _G.TOUCH_BATCH = {}; _G.TOUCH_MORE = {}"
                  % ("true" if touch else "false"))
    extra = "".join(",%s=%s" % (k, str(v).lower()) for k, v in opts.items())
    # ★ 用 replace 而不是 % 格式化：Lua 代码里有 string.format("%d,%d", ...)，
    #   走 Python 的 % 会把它当成占位符炸掉（踩过）。
    # ★ 三个回调分别记进 _G.EVENTS，用来断言"到底报了几次 down / move / up"。
    #   onTap 当"按下"的探针用 —— 它和 onDown 等价，只是名字旧。
    lua = """
        _G.DISMISSED = nil
        _G.TAPX = nil
        _G.EVENTS = {}
        G = require('rgds_input')
        G.reset()
        G.attach{
            onDismiss = function(why) _G.DISMISSED = why end,
            onTap = function(x,y,slot)
                _G.TAPX = string.format("%d,%d", math.floor(x), math.floor(y))
                table.insert(_G.EVENTS, string.format("down:%d:%d:%d",
                             math.floor(x), math.floor(y), slot))
            end,
            onMove = function(x,y,slot)
                table.insert(_G.EVENTS, string.format("move:%d:%d:%d",
                             math.floor(x), math.floor(y), slot))
            end,
            onUp = function(x,y,slot)
                table.insert(_G.EVENTS, string.format("up:%d:%d:%d",
                             math.floor(x), math.floor(y), slot))
            end,
            diag = function(s) table.insert(_G.LOG or {}, s) end
            __OPTS__
        }
    """.replace("__OPTS__", extra)
    L.execute(lua)


def press(path, code):
    L.execute('_G.RAW["%s"].batch = { %d }' % (path, code))


_tid = [0]


def touch_at(x, y, slot=0):
    """喂一次**独立**按下。

    ★ id 递增：同一个 slot 上用同一个 id 再来一次，会被 rgds_input 正确地
      判成"同一根手指在动"（move）—— 那是它的本职工作。这里要的是
      "一个新的按下"，所以每次换 id。
    """
    _tid[0] += 1
    L.execute('_G.TOUCH_BATCH = { { phase="down", slot=%d, id=%d, x=%d, y=%d } }'
              % (slot, _tid[0], x, y))


def ev(phase, slot, tid, x, y):
    """拼一条事件的 Lua 字面量"""
    return '{ phase="%s", slot=%d, id=%d, x=%d, y=%d }' % (phase, slot, tid, x, y)


def feed(*batches):
    """排入若干批事件，每次 pump() 消费一批（= 一个 SYN_REPORT）"""
    rows = ",".join("{" + ",".join(b) + "}" for b in batches)
    L.execute("_G.TOUCH_MORE = {%s}" % rows)


def events():
    t = L.eval("_G.EVENTS")
    return [] if t is None else list(t.values())


def pump(n=1):
    for _ in range(n):
        L.execute("G.update()")


def check(name, code, expect_fired=True):
    L.execute(code)
    fired = L.eval("_G.DISMISSED")
    ok = bool(fired) == expect_fired
    results.append((ok, name, fired))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<56} fired={fired}")
    return ok


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<56} {actual!r} (期望 {expected!r})")
    return ok


def assert_true(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<56} {detail}")
    return bool(cond)


KEY5 = "/dev/input/event5"
KEY6 = "/dev/input/event6"

print("=" * 86)
print("★ 场景 A：默认 = 纯触摸（本轮的核心诉求）")
print("=" * 86)
print("    知喵~：『是否可以考虑这个项目只用触摸，不用按键，现在触摸调试是可以用的』")
print()

setup(joysticks=[{"name": "ANBERNIC-rk3568-keys"}], keydevs=[KEY5, KEY6])
attach()

assert_eq("A1 默认 → 打开的按键设备数必须是 0", L.eval("G.key_device_count()"), 0)
assert_eq("A2 默认 → keys_enabled() 必须是 false", L.eval("G.keys_enabled()"), False)
assert_eq("A3 默认 → input_mode() == 'touch'", L.eval("G.input_mode()"), "touch")
# ★ 但扫描必须照做（将来补按键要用，成本几乎为零）
assert_eq("A4 ★ 扫描照做：候选节点数 = 2（只读，未打开）",
          L.eval("G.key_scan_count()"), 2)
assert_true("A5 ★ 扫描确实被调用过（不是返回了缓存空表）",
            L.eval("_G.SCAN_CALLS") > 0, "SCAN_CALLS=%s" % L.eval("_G.SCAN_CALLS"))

hint = L.eval("G.dismiss_hint()")
assert_true("A6 纯触摸提示**不含**「机身任意键」（否则用户会自责）",
            "机身" not in hint, hint)
assert_true("A7 纯触摸提示**不含**「手柄」", "手柄" not in hint, hint)
assert_true("A8 纯触摸提示**含**「点击」", "点击" in hint, hint)

# 即使往"设备"里塞事件也不该关闭 —— 因为根本没打开
press(KEY5, 304); pump()
assert_true("A9 ★ 纯触摸下塞进 BTN_A 也不关闭（设备确实没打开）",
            L.eval("_G.DISMISSED") is None,
            "dismissed=%s" % L.eval("_G.DISMISSED"))

print()
print("=" * 86)
print("场景 B：本版唯一被验证过的关闭通路 —— 触摸（两种模式下都必须能用）")
print("=" * 86)

setup(touch=True)
attach()
touch_at(321, 654); pump()
d = L.eval("_G.DISMISSED")
assert_true("B1 触摸点击触发关闭（本版唯一被实机验证过的通路）",
            d is not None, "dismissed=%s" % d)
assert_true("B2 关闭原因里带坐标（可诊断）", d is not None and "321" in str(d), d)

setup(touch=True)
attach(enableKeys=True)          # 按键也开着，触摸仍必须能用
touch_at(10, 20); pump()
assert_true("B3 按键通路也打开时，触摸照样能关闭",
            L.eval("_G.DISMISSED") is not None,
            "dismissed=%s" % L.eval("_G.DISMISSED"))

print()
print("=" * 86)
print("场景 C：LÖVE 侧回调（本机收不到，留给 USB 键盘 / 换启动方式兜底）")
print("=" * 86)
setup(joysticks=[{"name": "ANBERNIC-rk3568-keys"}])
attach()
check("C1 手柄按键 'a'（joystickpressed）",
      "G.reset(); _G.DISMISSED=nil; G.joystickpressed(nil,'a')")
check("C2 gamepad 版按键 'y'",
      "G.reset(); _G.DISMISSED=nil; G.gamepadpressed(nil,'y')")
check("C3 摇杆推过死区（0.9）",
      "G.reset(); _G.DISMISSED=nil; G.joystickaxis(nil,'leftx',0.9)")
check("C4 ★ 摇杆漂移（0.3）不应触发 —— 否则一开机就自动关闭",
      "G.reset(); _G.DISMISSED=nil; G.joystickaxis(nil,'leftx',0.3)",
      expect_fired=False)
check("C5 ESC", "G.reset(); _G.DISMISSED=nil; G.keypressed('escape')")
check("C6 回车（★ 保留字，曾写错成 return=true 编译不过）",
      "G.reset(); _G.DISMISSED=nil; G.keypressed('return')")
check("C7 无效键 'z' 不应触发",
      "G.reset(); _G.DISMISSED=nil; G.keypressed('z')", expect_fired=False)

print()
print("=" * 86)
print("场景 D：显式打开按键通路（留给以后补按键时验证）")
print("=" * 86)

setup(keydevs=[KEY5, KEY6]); attach(enableKeys=True)
assert_eq("D1 opts.enableKeys=true → 打开 2 个", L.eval("G.key_device_count()"), 2)
assert_eq("D2 input_mode() == 'touch+keys'", L.eval("G.input_mode()"), "touch+keys")

check("D3 evdev 收到 BTN_A(304) → update() 后 dismiss",
      "G.reset(); _G.DISMISSED=nil; "
      '_G.RAW["%s"].batch={304}; G.update()' % KEY5)
d = L.eval("_G.DISMISSED")
assert_true("D4 dismiss 原因里带上键码", d is not None and "304" in str(d), d)
check("D5 第二个设备（event6）也能触发",
      "G.reset(); _G.DISMISSED=nil; "
      '_G.RAW["%s"].batch={315}; G.update()' % KEY6)
check("D6 空 batch 不应触发（不能没事就关）",
      "G.reset(); _G.DISMISSED=nil; G.update()", expect_fired=False)

hint = L.eval("G.dismiss_hint()")
assert_true("D7 打开后提示里出现「机身任意键」", "机身" in hint, hint)

setup(keydevs=[KEY5], env={"RGDS_INPUT_KEYS": "1"})
attach()
assert_eq("D8 RGDS_INPUT_KEYS=1 → 打开 1 个", L.eval("G.key_device_count()"), 1)
assert_eq("D9 RGDS_INPUT_KEYS=1 → keys_enabled()==true",
          L.eval("G.keys_enabled()"), True)

setup(keydevs=[KEY5], env={"RGDS_INPUT_KEYS": "0"}); attach()
assert_eq("D10 RGDS_INPUT_KEYS=0 → 不开（0 个）", L.eval("G.key_device_count()"), 0)

setup(keydevs=[KEY5], env={"RGDS_INPUT_KEYS": "true"}); attach()
assert_eq("D11 RGDS_INPUT_KEYS=true → 认得这个写法",
          L.eval("G.key_device_count()"), 1)

setup(keydevs=[KEY5], env={"RGDS_INPUT_KEYS": "1"})
attach(enableKeys=False)
assert_eq("D12 opts.enableKeys=false 压过 env=1（调用方说了算）",
          L.eval("G.key_device_count()"), 0)

print()
print("=" * 86)
print("场景 E：资源管理（detach / 重入 / 幂等）")
print("=" * 86)

setup(keydevs=[KEY5, KEY6]); attach(enableKeys=True)
L.execute("G.detach()")
ok = L.eval("_G.CLOSED['%s'] == true" % KEY5) and L.eval("_G.CLOSED['%s'] == true" % KEY6)
assert_true("E1 detach 关闭了全部按键设备", ok,
            "closed=%d" % len(list(L.eval("_G.CLOSED").values())))

setup(keydevs=[KEY5]); attach(enableKeys=True)
L.execute("""
  _G.COUNT2 = 0
  G.attach{ enableKeys=true, enableJoystickProbe=false,
            onDismiss=function() _G.COUNT2=_G.COUNT2+1 end }
""")
press(KEY5, 304); pump()
press(KEY5, 305); pump()
assert_eq("E2 attach 重入后按键仍生效，且只算 1 次", L.eval("_G.COUNT2"), 1)

setup(joysticks=[{"name": "x"}]); attach()
L.execute("""
  _G.COUNT = 0
  G.reset()
  G.attach{ onDismiss=function() _G.COUNT=_G.COUNT+1 end }
  G.joystickpressed(nil,'a')
  G.joystickpressed(nil,'b')
  G.keypressed('escape')
  G.joystickaxis(nil,'leftx',0.95)
""")
assert_eq("E3 连按 4 次只算 1 次关闭（幂等）", L.eval("_G.COUNT"), 1)

print()
print("=" * 86)
print("场景 F：应用型宿主（tapIsDismiss=false）—— 点击是「点按钮」，不是「关闭」")
print("=" * 86)

setup(touch=True)
attach(tapIsDismiss=False)
touch_at(100, 200); pump()
assert_true("F1 tapIsDismiss=false → 点到了但**不**关闭",
            L.eval("_G.DISMISSED") is None,
            "dismissed=%s" % L.eval("_G.DISMISSED"))
assert_eq("F2 onTap 仍然给出坐标", L.eval("_G.TAPX"), "100,200")

setup(touch=True)
attach()      # 默认 tapIsDismiss = true
touch_at(7, 9); pump()
assert_true("F3 tapIsDismiss=true（默认）→ 点到就关闭",
            L.eval("_G.DISMISSED") is not None,
            "dismissed=%s" % L.eval("_G.DISMISSED"))

print()
print("=" * 86)
print("★ 场景 G：拖动 —— down / move / up 三态（本轮修的第二个真缺陷）")
print("=" * 86)
print("    rgds_evdev 那一层只有 down 和 up：手指移动**不换 TRACKING_ID**，")
print("    每一批 SYN_REPORT 报出来都还是「一只按着的手指」，只是坐标变了。")
print("    所以这一层必须用 slot+id 把「在动」和「新按下」分开 ——")
print("    不分的话，拖动一次 = 连点几十次，界面上的按钮会乱触发。")
print()

setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 7, 400, 500)],
     [ev("down", 0, 7, 420, 505)],          # 同一根手指在动
     [ev("down", 0, 7, 460, 510)],
     [ev("down", 0, 7, 500, 515)],
     [ev("up",   0, 7, 500, 515)])
pump(5)
E = events()
assert_eq("G1 一批 down 进来只报 1 次按下（其余是 move）",
          E.count("down:400:500:0"), 1)
assert_eq("G2 移动报 3 次 move，坐标逐次更新",
          [e for e in E if e.startswith("move:")],
          ["move:420:505:0", "move:460:510:0", "move:500:515:0"])
assert_eq("G3 抬起报 1 次 up（收尾必须送到）", E.count("up:500:515:0"), 1)
assert_eq("G4 ★ tap_count 只 +1（拖动不会把它加上去）", L.eval("G.tap_count()"), 1)
assert_eq("G5 move_count = 3", L.eval("G.move_count()"), 3)
assert_eq("G6 up_count = 1", L.eval("G.up_count()"), 1)
assert_eq("G7 ★ 事件顺序必须是 down -> move... -> up",
          [e.split(":")[0] for e in E],
          ["down", "move", "move", "move", "up"])
assert_eq("G8 抬起之后没有手指按着了", L.eval("G.finger_count()"), 0)

# 默认宿主（tapIsDismiss=true）：拖动过程中只关闭一次，且用的是最初那一点
setup(touch=True)
attach()
feed([ev("down", 0, 9, 100, 200)],
     [ev("down", 0, 9, 150, 250)],
     [ev("up",   0, 9, 150, 250)])
pump(3)
d = L.eval("_G.DISMISSED")
assert_true("G9 拖动中 dismiss 只触发一次，原因是最初按下那点",
            d is not None and "100" in str(d), d)

# slot 复用 / id 变化 = 新按下（内核会复用 slot，id 才是身份）
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 1, 10, 10)],
     [ev("down", 0, 2, 20, 20)],            # id 变了 -> 新按下
     [ev("down", 0, 2, 30, 30)])            # id 没变 -> 移动
pump(3)
E = events()
assert_eq("G10 slot 复用但 id 变了 = 新按下（不是 move）",
          [e for e in E if e.startswith("down:")],
          ["down:10:10:0", "down:20:20:0"])
assert_eq("G11 而 id 没变的后续批次仍算 move",
          [e for e in E if e.startswith("move:")], ["move:30:30:0"])

# 多指：两个 slot 各自独立，互不干扰
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 1, 10, 10), ev("down", 1, 2, 300, 400)],
     [ev("down", 0, 1, 12, 12), ev("down", 1, 2, 302, 402)],
     [ev("up",   0, 1, 12, 12), ev("down", 1, 2, 304, 404)],
     [ev("up",   1, 2, 304, 404)])
pump(4)
E = events()
assert_eq("G12 slot0 独立计数：1 down / 1 move / 1 up",
          [e for e in E if e.endswith(":0")],
          ["down:10:10:0", "move:12:12:0", "up:12:12:0"])
assert_eq("G13 slot1 不受 slot0 抬起的影响，自己接着算 move",
          [e for e in E if e.endswith(":1")],
          ["down:300:400:1", "move:302:402:1", "move:304:404:1", "up:304:404:1"])
assert_eq("G13b 全抬完 -> 0 根手指", L.eval("G.finger_count()"), 0)

# ★ 幽灵手指：拖动进行中宿主重新 attach（切界面），上一轮的"按着的手指"必须清掉
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 5, 10, 10)])
pump(1)
assert_eq("G14a 拖动中：1 根手指按着", L.eval("G.finger_count()"), 1)
L.execute("""
  _G.EVENTS = {}
  G.attach{ tapIsDismiss=false, enableJoystickProbe=false,
            onDown=function() table.insert(_G.EVENTS, "down") end,
            onMove=function() table.insert(_G.EVENTS, "move") end,
            onUp  =function() table.insert(_G.EVENTS, "up")   end }
""")
assert_eq("G14b ★ 重入 attach 会清掉幽灵手指", L.eval("G.finger_count()"), 0)
feed([ev("down", 0, 5, 80, 80)])
pump(1)
assert_eq("G14c 于是同一个 id 再来也被正确判成**新按下**而不是 move",
          events(), ["down"])

# 防御：没按过就报 up（不该发生，但发了就必须原样送出去，宁可多报不能漏收尾）
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("up", 3, -1, 0, 0)])
pump(1)
assert_eq("G15 没按过就报 up 也不崩，且照样送出去",
          events(), ["up:0:0:3"])
assert_eq("G16 且不会凭空多出一根手指", L.eval("G.finger_count()"), 0)

# onDown 是 onTap 的新名字：只给 onDown 也要能收到
setup(touch=True)
L.execute("""
  _G.EVENTS = {}
  G.attach{ tapIsDismiss=false, enableJoystickProbe=false,
            onDown=function(x,y,s)
              table.insert(_G.EVENTS, "onDown:"..math.floor(x)) end }
""")
touch_at(55, 66); pump()
assert_eq("G17 onDown 是 onTap 的新名字（只给 onDown 也收得到）",
          events(), ["onDown:55"])

# 一个完整手势：按下数和抬起数必须对得上（收尾没丢的证据）
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 1, 1, 1)], [ev("up", 0, 1, 1, 1)])
pump(2)
assert_eq("G18 完整手势：tap_count == up_count（收尾没丢）",
          (L.eval("G.tap_count()"), L.eval("G.up_count()")), (1, 1))

# detach 也要清手指（设备关了就不会再有 up 来了）
setup(touch=True)
attach(tapIsDismiss=False)
feed([ev("down", 0, 3, 5, 5)]); pump()
assert_eq("G19a 按着的时候 finger_count = 1", L.eval("G.finger_count()"), 1)
L.execute("G.detach()")
assert_eq("G19b ★ detach 之后不留幽灵手指", L.eval("G.finger_count()"), 0)

print()
print("=" * 86)
failed = [r for r in results if not r[0]]
if failed:
    print(f"失败 {len(failed)} 项：")
    for _, name, detail in failed:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
