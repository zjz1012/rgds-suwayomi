#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 reader.lua —— 纯触摸版阅读器骨架。

这一版要回答的问题只有一个：

    **界面画在手指所在那块屏、全靠触摸操作、还包括"退出"的 LÖVE 应用，
      在这台掌机上能不能点得到、退得出去？**

所以这里要断言的都是"能不能用手指完成"：
    * 四个大按钮的命中判定必须和绘制位置一致（点哪儿触发哪个）
    * ★ 点空白处**不能**误退出（应用型宿主：点击是点按钮，不是关闭）
    * 退出有**两个**入口：大按钮 + 右上角 ✕（一个失灵还有另一个）
    * 「连接测试」走 net.lua，结果要写到屏幕上 + 落到卡根目录的 txt
    * 阻塞请求前必须先 present() 一帧，否则界面安静卡住，看起来像崩溃

做法：真实加载 rgds_screen / net / rgds_input，只把 LÖVE 和网络传输层换成替身。
"""
import os
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")

TMP = tempfile.mkdtemp(prefix="rgds_reader_")
LOGDIR = os.path.join(TMP, "logs")
os.makedirs(LOGDIR, exist_ok=True)
TMPF = TMP.replace("\\", "/")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

BOOT = r"""
_G.ENV = { RGDS_TT_ROOT = "__ROOT__", RGDS_SERVER = "http://192.0.2.10:4567" }
os.getenv = function(k) return _G.ENV[k] end

_G.QUIT   = false
_G.TEXT   = {}
_G.PRESENT = 0
_G.ORDER  = {}      -- 记录事件顺序（验证 present 在请求之前）
_G.REPLY  = { ok = true, status = 200,
              body = '{"data":{"__schema":{"queryType":{"name":"Query"}}}}',
              err = nil }
_G.SPECS  = {}

love = {}
love.event  = { quit = function() _G.QUIT = true end }
love.timer  = { getTime = function() return _G.NOW or 0 end }
_G.NOW = 0
love.window = {
  setTitle = function() end,
  getDesktopDimensions = function() return 2048, 768 end,
  setMode = function(w, h) _G.CUR = { w, h }; return true end,
}
_G.CUR = { 2048, 768 }
love.joystick = { getJoysticks = function() return {} end }
love.graphics = {
  newFont       = function(sz) return { size = sz } end,
  getFont       = function() return { size = 12 } end,
  setFont       = function() end,
  setColor      = function() end,
  setBackgroundColor = function() end,
  setScissor    = function() end,
  push          = function() end,
  pop           = function() end,
  translate     = function() end,
  rectangle     = function() end,
  circle        = function() end,
  line          = function() end,
  clear         = function() end,
  print         = function(s) table.insert(_G.TEXT, tostring(s)) end,
  printf        = function(s) table.insert(_G.TEXT, tostring(s)) end,
  present       = function() _G.PRESENT = _G.PRESENT + 1
                            table.insert(_G.ORDER, "present") end,
  getWidth      = function() return 2048 end,
  getHeight     = function() return 768 end,
  getDimensions = function() return _G.CUR[1], _G.CUR[2] end,
}

-- 输入层：真实 rgds_input + 真实 rgds_screen，触摸由 _G.TOUCH_BATCH 驱动。
-- ★ 走**真实路径**：touch device -> rgds_input.update -> onTap -> 应用按钮判定。
--   （love.mousepressed 只是 SDL 把触摸当鼠标时的兜底，另外单独测。）
_G.TOUCH_BATCH = {}
_G.TOUCH_OPENED = false

package.preload["rgds_evdev"] = function()
  return {
    open = function()
      _G.TOUCH_OPENED = true
      return {
        path = "/dev/input/event1", name = "gt9xx-0", ev_size = 24, grabbed = true,
        axis_ranges = function()
          return { x = { min = 0, max = 1024, x_ok = true },
                   y = { min = 0, max = 768,  y_ok = true } }
        end,
        grab  = function() return true end,
        close = function() end,
        poll  = function(self, cb)
          local b = _G.TOUCH_BATCH
          _G.TOUCH_BATCH = {}
          if cb and #b > 0 then cb(b) end
        end,
      }
    end,
    list_devices = function() return {} end,
    list_key_devices = function() return {} end,
    open_raw = function() return nil, "stub" end,
    key_name = function(c) return "KEY_" .. tostring(c) end,
  }
end

package.preload["rgds_screen"] = assert(loadfile("__SCREEN__"))
package.preload["rgds_input"]  = assert(loadfile("__INPUT__"))
package.preload["net"]         = assert(loadfile("__NET__"))
-- ★ reader 现在把「日志落盘 / 结果写卡 / 服务端地址解析」委托给 store。
--   store 又依赖 json。两个都要挂上，否则 require 会在沙箱里找不到模块 ——
--   而"找不到模块"的表现是**输入层/日志静默失效**，不是报错，很难查。
package.preload["json"]        = assert(loadfile("__JSON__"))
package.preload["store"]       = assert(loadfile("__STORE__"))
"""

boot = (BOOT.replace("__ROOT__", TMPF)
            .replace("__SCREEN__", os.path.join(APP, "rgds_screen.lua").replace("\\", "/"))
            .replace("__INPUT__",  os.path.join(APP, "rgds_input.lua").replace("\\", "/"))
            .replace("__NET__",    os.path.join(APP, "net.lua").replace("\\", "/"))
            .replace("__JSON__",   os.path.join(APP, "json.lua").replace("\\", "/"))
            .replace("__STORE__",  os.path.join(APP, "store.lua").replace("\\", "/")))
L.execute(boot)

# net 的传输层换成替身（真机上走 luasocket，这里只验证"发什么、怎么解释"）
L.execute(r"""
_G.NET = require("net")
NET.set_transport(function(spec)
  table.insert(_G.ORDER, "request:" .. (spec.method or "GET"))
  _G.SPECS[#_G.SPECS+1] = { url = spec.url, method = spec.method or "GET" }
  return _G.REPLY.ok, _G.REPLY.status, _G.REPLY.body, _G.REPLY.err
end)
""")

READER_LUA = os.path.join(APP, "reader.lua").replace("\\", "/")

results = []


def assert_true(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    # flush=True：Lua 那边的 print 是**无缓冲**的，Python 的是块缓冲。
    # 不 flush 的话，几百行 Lua 日志会全部挤到最前面，断言顺序完全看不出来。
    print(f"{'OK  ' if cond else 'FAIL'} {name:<58} {detail}", flush=True)
    return bool(cond)


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<58} {actual!r} (期望 {expected!r})",
          flush=True)
    return ok


def boot_app(env=None):
    """重启应用。

    ★ env 里把某个 key 设成 None = **删掉**这个环境变量。
      不能只用 "if v is None: continue" 跳过赋值 ——
      因为下面每次都会把 _G.ENV 整个重建（里面带着 RGDS_SERVER 的默认值），
      跳过赋值等于这个变量**一直存在**，于是"没设 RGDS_SERVER 时该去读 server.txt"
      这条分支永远走不到，测试会假通过。
    """
    overrides = []
    for k, v in (env or {}).items():
        if v is None:
            overrides.append('_G.ENV["%s"] = nil' % k)
        else:
            overrides.append('_G.ENV["%s"] = "%s"' % (k, v))
    L.execute(
        "_G.QUIT = false; _G.TEXT = {}; _G.PRESENT = 0; _G.ORDER = {}\n"
        "_G.SPECS = {}; _G.NOW = 0; _G.TOUCH_BATCH = {}\n"
        '_G.ENV = { RGDS_TT_ROOT = "%s", RGDS_SERVER = "http://192.0.2.10:4567" }\n'
        % TMPF
        + "\n".join(overrides)
    )
    L.execute(
        'package.loaded["reader"] = nil\n'
        'package.loaded["rgds_screen"] = nil\n'
        'local chunk = assert(loadfile("%s"))\n'
        "local app = chunk()\n"
        "_G.APP = app\n"
        'app.load({ "reader" })\n' % READER_LUA
    )


_tid = [0]


def tap(lx, ly):
    """★ 走真实路径：触摸 evdev 报的是**下屏本地坐标**，
    由 rgds_input.update() -> onTap -> 应用按钮判定。

    ★★ 一次点击 = down + up **两批**，而且每次换一个 tracking id。
       原来这里只喂 down、且 id 固定写死 1 —— rgds_input 补上
       「同一 slot + 同一 id = 同一根手指在移动」的判别之后，
       第二次点击会被判成 move，onTap 就不再触发了。

       那不是 rgds_input 的回归，而是这个夹具**失真**：
       真实的第二次点击，中间一定夹着一次抬起；而 evdev 在抬起时会
       把 TRACKING_ID 置 -1（也是"换 id"）。夹具两样都缺，
       于是就构造出了一种物理上不存在的手势。
    """
    _tid[0] += 1
    L.execute('_G.TOUCH_BATCH = { { phase="down", slot=0, id=%d, x=%d, y=%d } }'
              % (_tid[0], lx, ly))
    L.execute("require('rgds_input').update()")
    L.execute('_G.TOUCH_BATCH = { { phase="up", slot=0, id=%d, x=%d, y=%d } }'
              % (_tid[0], lx, ly))
    L.execute("require('rgds_input').update()")


def tap_window(wx, wy):
    """SDL 把触摸当鼠标事件送进来时走这条（坐标是**窗口坐标**）"""
    L.execute("_G.APP.mousepressed(%d, %d, 1)" % (wx, wy))


def text():
    """取「当前这一帧」屏幕上写着的所有文字。

    ★ 为什么必须先重画一帧：
      present_now() 是在**发请求之前**推的帧（那一刻还没有结果，画的是"连接中"覆盖层），
      请求回来后才把结果写进 results。真机上主循环每帧都会 draw()，所以下一帧就看到了；
      测试里没有主循环，必须自己补上这一帧，否则读到的是**上一帧的文本**，
      会误判成"结果没写到屏幕上"（实际是测试写法的问题，不是应用的问题）。
    """
    L.execute("_G.TEXT = {}; _G.APP.draw()")
    return " | ".join(str(x) for x in L.eval("_G.TEXT").values())


print("=" * 88)
print("场景 A：启动（纯触摸 + 界面在下屏 + 服务端地址）")
print("=" * 88)
boot_app()
L.execute("_G.TEXT = {}; _G.APP.draw()")
t = text()
assert_true("A1 画面上写出服务端地址", "192.0.2.10" in t, t[:120])
assert_true("A2 明确告诉用户「操作全在下屏」", "下屏" in t, t[:120])
assert_true("A3 画面上写清两个退出入口（大按钮 + ✕）",
            "退出" in t, t[:200])

L.execute("_G.TEXT = {}; _G.APP.draw()")
L.execute("_G.ORD = {}")   # 占位，避免误用
logf = os.path.join(LOGDIR, "reader.log")
assert_true("A4 写了 reader.log（用户没法敲命令，只能拔卡看日志）",
            os.path.exists(logf), logf)
with open(logf, "r", encoding="utf-8") as f:
    lg = f.read()
assert_true("A5 ★ 日志写明输入模式是 touch（纯触摸，按键通路关闭）",
            "输入模式：touch" in lg, lg.strip().splitlines()[-3:] if lg.strip() else "")
assert_true("A6 ★ 提示是「关闭：屏幕点击」（纯触摸，不写机身任意键）",
            "关闭：屏幕点击" in lg and "机身" not in lg,
            [l for l in lg.splitlines() if "关闭" in l][:1])
assert_true("A7 日志里有屏幕布局诊断", "屏：" in lg,
            [l for l in lg.splitlines() if l.startswith("屏：")][:1])

print()
print("=" * 88)
print("★ 场景 B：按钮命中判定必须和绘制位置一致")
print("=" * 88)
# BUTTONS 在 reader.lua 里：
#   1 root  (32, 96, 470,208)     2 api   (522, 96, 470,208)
#   3 clear (32,320, 470,150)     4 quit  (522,320, 470,150)
#   ✕ (936,8,80,64)

boot_app()
tap(32 + 235, 96 + 104)          # 1. 连接测试
assert_eq("B1 点「1. 连接测试」-> 发了一次 GET /",
          L.eval("_G.SPECS[1].url"), "http://192.0.2.10:4567/")
assert_eq("B2 用的是 GET", L.eval("_G.SPECS[1].method"), "GET")
assert_true("B3 结果被写到屏幕上",
            "HTTP 200" in text(), text()[:200])
assert_true("B4 结果里给出结论（不需要登录）",
            "不需要登录" in text(), text()[:220])

boot_app()
tap(522 + 235, 96 + 104)         # 2. 测 GraphQL
assert_eq("B5 点「2. 测 GraphQL」-> POST /api/graphql",
          L.eval("_G.SPECS[1].url"), "http://192.0.2.10:4567/api/graphql")
assert_eq("B6 用的是 POST", L.eval("_G.SPECS[1].method"), "POST")

boot_app()
tap(32 + 235, 96 + 104)
assert_true("B7 探测前已经有一条结果", L.eval("#_G.SPECS") == 1)
tap(32 + 235, 320 + 75)          # 3. 清空记录
assert_true("B8 点「3. 清空记录」-> 屏幕上的结果被清掉",
            "HTTP 200" not in text(), text()[:200])
assert_true("B9 清空不会重新发请求", L.eval("#_G.SPECS") == 1,
            "specs=%s" % L.eval("#_G.SPECS"))

print()
print("  --- 兜底路径：SDL 把触摸当鼠标送进来（坐标是**窗口坐标**）---")
boot_app()
tap_window(1024 + 267, 200)      # 下屏按钮在窗口坐标里是 1024+267
assert_eq("B10 窗口坐标 (1291,200) -> 正确换算成下屏 (267,200) 并命中按钮",
          L.eval("_G.SPECS[1].url"), "http://192.0.2.10:4567/")
boot_app()
tap_window(267, 200)             # 落在【上屏】区域，不该命中任何按钮
assert_true("B11 ★ 窗口坐标落在上屏区域 -> 不该命中下屏的按钮",
            L.eval("#_G.SPECS") == 0, "specs=%s" % L.eval("#_G.SPECS"))

print()
print("=" * 88)
print("★ 场景 C：★ 点空白处不能误退出（应用型宿主的基本要求）")
print("=" * 88)
boot_app()
tap(500, 640)                    # 日志区空白
tap(300, 60)                     # 下屏顶栏（非 ✕ 区域）
assert_true("C1 点空白/顶栏 -> 不退出",
            L.eval("_G.QUIT") is False, "quit=%s" % L.eval("_G.QUIT"))
assert_true("C2 点空白也不该发请求", L.eval("#_G.SPECS") == 0,
            "specs=%s" % L.eval("#_G.SPECS"))
L.execute("_G.APP.update(0.016)")
assert_true("C3 走一帧 update 也不退", L.eval("_G.QUIT") is False)

print()
print("=" * 88)
print("★ 场景 D：两个退出入口都要能用")
print("=" * 88)
boot_app()
tap(522 + 235, 320 + 75)         # 4. 退出
assert_true("D1 点「4. 退出」-> 不当场消失（先给 0.5s 反馈）",
            L.eval("_G.QUIT") is False)
L.execute("_G.NOW = _G.NOW + 1.0; _G.APP.update(0.016)")
assert_true("D2 0.5s 后确实退出", L.eval("_G.QUIT") is True,
            "quit=%s" % L.eval("_G.QUIT"))

boot_app()
tap(936 + 40, 8 + 32)            # 右上角 ✕
L.execute("_G.NOW = _G.NOW + 1.0; _G.APP.update(0.016)")
assert_true("D3 右上角 ✕ 也能退出（一个入口失灵还有另一个）",
            L.eval("_G.QUIT") is True, "quit=%s" % L.eval("_G.QUIT"))

print()
print("=" * 88)
print("★ 场景 E：阻塞请求前必须先推一帧（否则界面安静卡住，像崩溃）")
print("=" * 88)
boot_app()
tap(32 + 235, 96 + 104)
order = [str(x) for x in L.eval("_G.ORDER").values()]
assert_true("E1 present() 在发请求**之前**被调用",
            "present" in order and order.index("present") < order.index("request:GET"),
            str(order))
assert_true("E2 一共 present 了一次（不多不少）", L.eval("_G.PRESENT") == 1,
            "present=%s" % L.eval("_G.PRESENT"))

print()
print("=" * 88)
print("★ 场景 F：结果必须落到卡上（用户没法敲命令，只能拔卡看文件）")
print("=" * 88)
boot_app()
tap(32 + 235, 96 + 104)
rf = os.path.join(TMP, "RGDS_Suwayomi_reader_result.txt")
assert_true("F1 写出 RGDS_Suwayomi_reader_result.txt", os.path.exists(rf), rf)
with open(rf, "r", encoding="utf-8") as f:
    content = f.read()
assert_true("F2 文件里有服务端地址", "192.0.2.10" in content, content[:120])
assert_true("F3 文件里有探测结论", "HTTP 200" in content, content[:200])
assert_true("F4 文件里有屏幕模式诊断（判断界面画在哪块屏）",
            "屏" in content, content[:200])
assert_true("F5 文件里有输入模式（确认是纯触摸）",
            "输入模式" in content, content[:200])

print()
print("=" * 88)
print("场景 G：故障路径——连不上时必须如实说，不能装作成功")
print("=" * 88)
boot_app()
L.execute("_G.REPLY = { ok=false, status=nil, body=nil, err='connection refused' }")
tap(32 + 235, 96 + 104)
t = text()
assert_true("G1 连不上时屏幕上写「连不上」", "连不上" in t, t[:220])
assert_true("G2 带上原因（refused）", "refused" in t, t[:220])
assert_true("G3 不崩、仍可继续操作（不退出）", L.eval("_G.QUIT") is False)

boot_app()
L.execute("_G.REPLY = { ok=true, status=401, body='Unauthorized', err=nil }")
tap(522 + 235, 96 + 104)
t = text()
assert_true("G4 401 -> 明确提示「需要登录」（这正是阶段二要回答的问题）",
            "需要登录" in t, t[:220])

print()
print("=" * 88)
print("场景 H：服务端地址可配置（改 server.txt 即可，不用重新打包）")
print("=" * 88)
# ★ 随包发的 server.txt 顶上有一大段 # 注释说明，真正的地址在第 14 行。
#   所以"只读第一行"的实现会**静默失效**、退回内置默认值 —— 这正是要测出来的东西。
with open(os.path.join(TMP, "server.txt"), "w", encoding="utf-8") as f:
    f.write("# 注释行\n# 第二行注释\n\n   \nhttp://10.0.0.9:9999/\n")

boot_app(env={"RGDS_SERVER": None})      # None = 删掉这个环境变量
t = text()
assert_true("H1 从 server.txt 读到地址（跳过 # 注释行和空行，并去掉结尾 /）",
            "10.0.0.9:9999" in t, t[:200])
assert_true("H1b 读到的不该是内置默认值",
            "192.0.2.10" not in t, t[:200])
tap(32 + 235, 96 + 104)
assert_eq("H2 请求确实发往 server.txt 里的地址（且结尾的 / 已归一）",
          L.eval("_G.SPECS[1].url"), "http://10.0.0.9:9999/")

print()
print("=" * 88)
failed = [r for r in results if not r[0]]
shutil.rmtree(TMP, ignore_errors=True)
if failed:
    print(f"失败 {len(failed)} 项：")
    for _, name, detail in failed:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
