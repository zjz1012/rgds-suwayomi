#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 main.lua —— 应用分发器。

为什么要测它：

    这一层是**唯一不可能被替换掉的入口**。它一旦行为不对，
    表现是"白屏"或"点了没反应"，而白屏本身没法诊断 —— 这是最糟的故障形态。

    所以这里要断言的是：
      * 选应用的优先级：命令行参数 > RGDS_TT_APP > 默认
      * 参数能原样转发给应用（msgbox 靠 args[2..4] 拿正文/标题/时长）
      * ★ 应用模块加载失败 / load() 抛异常 / draw() 抛异常 →
        **必须画出错误屏**，而不是白屏
      * 错误屏期间点一下就退（不能留一个关不掉的僵尸窗口）
      * 每个回调都只转发给当前应用，且应用抛异常时不会把整个程序带崩

做法：把三个应用模块全部换成可编程的 stub，逐个场景走一遍。
"""
import os
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "main.lua")

TMP = tempfile.mkdtemp(prefix="rgds_dispatch_")
LOGDIR = os.path.join(TMP, "logs")
os.makedirs(LOGDIR, exist_ok=True)

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
_G.ENV = {}
os.getenv = function(k) return _G.ENV[k] end
_G.ENV["RGDS_TT_ROOT"] = "__ROOT__"

_G.QUIT   = false
_G.TEXT   = {}
_G.CALLS  = {}

love = {}
love.event = { quit = function() _G.QUIT = true end }
love.window = { setTitle = function() end, setPosition = function() end }
love.timer  = { getTime = function() return 0 end }
love.graphics = {
  newFont  = function(sz) return { size = sz } end,
  getFont  = function() return { size = 12 } end,
  setFont  = function() end,
  setColor = function() end,
  clear    = function() end,
  rectangle = function() end,
  printf   = function(s) table.insert(_G.TEXT, tostring(s)) end,
  print    = function(s) table.insert(_G.TEXT, tostring(s)) end,
  getWidth  = function() return 2048 end,
  getHeight = function() return 768 end,
}

-- ---------------------------------------------------------------------------
-- 三个应用模块的 stub：行为可控（是否抛异常、是否缺 load）
-- ---------------------------------------------------------------------------
_G.APP_MODE = {}   -- name -> "ok" | "nothrow_load" | "load_throws" | "draw_throws"
                    --          | "update_throws" | "no_load" | "missing"

local function rec(name, fn)
  return function(...)
    local a = { ... }
    _G.CALLS[#_G.CALLS+1] = { name = name, argc = #a,
                              arg1 = a[1] and tostring(a[1]) or "" }
    if fn then return fn(...) end
  end
end

local function make_app(name)
  return {
    load         = function(...) 
                     local a = { ... }
                     _G.CALLS[#_G.CALLS+1] = { name = name .. ".load",
                                               argc = #(a[1] or {}),
                                               arg1 = (a[1] and a[1][2]) and tostring(a[1][2]) or "" }
                     if _G.APP_MODE[name] == "load_throws" then
                       error("stub: " .. name .. " load 故意抛异常")
                     end
                   end,
    update       = function(...)
                     local a = { ... }
                     _G.CALLS[#_G.CALLS+1] = { name = name .. ".update", argc = #a,
                                               arg1 = a[1] and tostring(a[1]) or "" }
                     if _G.APP_MODE[name] == "update_throws" then
                       -- ★ 第二十八轮：这条以前根本测不到 —— 旧 C10 用
                       --   load_throws 场景（impl 已经是 nil，update 压根没跑）
                       --   再断言 True，是个永远绿的摆设。
                       error("stub: " .. name .. " update 故意抛异常")
                     end
                   end,
    draw         = function()
                     _G.CALLS[#_G.CALLS+1] = { name = name .. ".draw" }
                     if _G.APP_MODE[name] == "draw_throws" then
                       error("stub: " .. name .. " draw 故意抛异常")
                     end
                   end,
    keypressed   = rec(name .. ".keypressed"),
    mousepressed = rec(name .. ".mousepressed"),
    quit         = rec(name .. ".quit"),
  }
end

-- ★ 第十五轮：默认应用变成了 suwayomi，所以它也必须在这里注册 ——
--   这个列表少一个名字，走"默认"那条路的用例就会撞 require 失败。
for _, n in ipairs({ "suwayomi", "touchtest", "reader", "msgbox" }) do
  package.preload[n] = function()
    if _G.APP_MODE[n] == "missing" then
      error("module '" .. n .. "' not found", 0)
    end
    local app = make_app(n)
    if _G.APP_MODE[n] == "no_load" then app.load = nil end
    return app
  end
end

-- 一个 stub 会抛异常的模块（验证 dispatcher 的 pcall）
package.preload["boom"] = function()
  error("stub: boom 加载就炸", 0)
end

package.preload["main_dispatch"] = assert(loadfile("__SRC__"))
"""

L.execute(STUB.replace("__SRC__", SRC.replace("\\", "/")).replace(
    "__ROOT__", TMP.replace("\\", "/")))
# 加载 main.lua（它会注册 love.* 回调）
L.execute("require('main_dispatch')")

results = []


def assert_true(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<58} {detail}")
    return bool(cond)


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<58} {actual!r} (期望 {expected!r})")
    return ok


def fresh(env=None, modes=None):
    L.execute("_G.QUIT = false; _G.TEXT = {}; _G.CALLS = {}")
    L.execute("_G.ENV = { RGDS_TT_ROOT = '%s' }" % TMP.replace("\\", "/"))
    for k, v in (env or {}).items():
        L.execute('_G.ENV["%s"] = "%s"' % (k, v))
    L.execute("_G.APP_MODE = {}")
    for k, v in (modes or {}).items():
        L.execute('_G.APP_MODE["%s"] = "%s"' % (k, v))
    # 清掉已加载的应用模块，模拟"全新一次启动"
    L.execute("""
        for _, n in ipairs({ "suwayomi", "touchtest", "reader", "msgbox" }) do
          package.loaded[n] = nil
        end
    """)


def boot(args_lua):
    L.execute("love.load(%s)" % args_lua)


def calls():
    return [str(c["name"]) for c in L.eval("_G.CALLS").values()]


print("=" * 88)
print("场景 A：选哪个应用（优先级）")
print("=" * 88)

fresh(); boot("{}")
assert_true("A1 无参数无环境变量 -> 默认 suwayomi"
            "（第十五轮改了默认：合并入口后，什么都不传也该进正式应用，"
            "而不是掉进一个画着四角靶心的触摸测试界面）",
            any(c.startswith("suwayomi.") for c in calls()), str(calls()[:3]))

fresh(); boot('{ "reader" }')
assert_true("A2 args={'reader'} -> reader", any(c.startswith("reader.") for c in calls()),
            str(calls()[:3]))

fresh(); boot('{ "msgbox" }')
assert_true("A3 args={'msgbox'} -> msgbox", any(c.startswith("msgbox.") for c in calls()),
            str(calls()[:3]))

fresh(env={"RGDS_TT_APP": "reader"}); boot("{}")
assert_true("A4 RGDS_TT_APP=reader -> reader",
            any(c.startswith("reader.") for c in calls()), str(calls()[:3]))

fresh(env={"RGDS_TT_APP": "reader"}); boot('{ "touchtest" }')
assert_true("A5 ★ args 优先于环境变量", any(c.startswith("touchtest.") for c in calls()),
            str(calls()[:3]))

fresh(env={"RGDS_TT_APP": "READER"}); boot("{}")
assert_true("A6 环境变量大小写不敏感", any(c.startswith("reader.") for c in calls()),
            str(calls()[:3]))

fresh(env={"RGDS_TT_APP": "nonsense"}); boot('{ "also-nonsense" }')
assert_true("A7 无法识别的名字 -> 退回默认 suwayomi（不能白屏）",
            any(c.startswith("suwayomi.") for c in calls()), str(calls()[:3]))

print()
print("=" * 88)
print("★ 场景 B：参数必须原样转发（msgbox 靠 args[2..4] 拿正文/标题/时长）")
print("=" * 88)
fresh()
boot('{ "msgbox", "/tmp/body.txt", "标题X", "15" }')
c = list(L.eval("_G.CALLS").values())[0]
assert_eq("B1 msgbox.load 收到 4 个参数", c["argc"], 4)
assert_eq("B2 args[2]（正文文件）原样送达", str(c["arg1"]), "/tmp/body.txt")

print()
print("=" * 88)
print("★ 场景 C：出错时必须画错误屏（不能白屏）+ 点一下能退")
print("=" * 88)
fresh(modes={"suwayomi": "missing"})
boot("{}")
L.execute("love.draw()")
text = " | ".join(str(x) for x in L.eval("_G.TEXT").values())
assert_true("C1 应用模块加载失败 -> 画出「RGDS 启动失败」",
            "RGDS 启动失败" in text, text[:150])
assert_true("C2 错误屏写出具体原因（require 失败）",
            "require" in text or "not found" in text, text[:200])
assert_true("C3 错误屏写出应用名（便于对症）", "suwayomi" in text, text[:200])
assert_true("C4 错误屏提示去哪看日志", "logs" in text, text[:200])

L.execute("_G.QUIT = false; love.mousepressed(10, 10, 1)")
assert_true("C5 ★ 错误屏期间点一下就退（不留关不掉的僵尸窗口）",
            L.eval("_G.QUIT") is True, "quit=%s" % L.eval("_G.QUIT"))

print()
print("--- C6 load() 抛异常 ---")
fresh(modes={"suwayomi": "load_throws"})
boot("{}")
L.execute("_G.TEXT = {}; love.draw()")
text = " | ".join(str(x) for x in L.eval("_G.TEXT").values())
assert_true("C6 load() 抛异常 -> 也走错误屏（不白屏）",
            "RGDS 启动失败" in text, text[:150])
assert_true("C7 错误信息里写明是 load() 抛的",
            "load" in text, text[:200])

print()
print("--- C8 模块存在但没有 load() ---")
fresh(modes={"reader": "no_load"})
boot('{ "reader" }')
L.execute("_G.TEXT = {}; love.draw()")
text = " | ".join(str(x) for x in L.eval("_G.TEXT").values())
assert_true("C8 缺 load() -> 错误屏并指出缺少 load()",
            "load()" in text, text[:200])

print()
print("--- C9 draw() 抛异常 ---")
fresh(modes={"suwayomi": "draw_throws"})
boot("{}")
L.execute("_G.TEXT = {}; love.draw(); love.draw()")
text = " | ".join(str(x) for x in L.eval("_G.TEXT").values())
assert_true("C9 draw() 抛异常 -> 当帧就切成错误屏（下一帧不再崩）",
            "RGDS 启动失败" in text and "draw()" in text, text[:200])

print()
print("--- C10 update() 抛异常（第二十八轮 P0：以前 pcall 的结果直接丢掉）---")
fresh(modes={"suwayomi": "update_throws"})
boot("{}")
L.execute("love.update(0.016)")
L.execute("_G.TEXT = {}; love.draw()")
text = " | ".join(str(x) for x in L.eval("_G.TEXT").values())
assert_true("C10 ★★★ update() 抛异常 -> 当帧就落错误屏（和 draw 同等待遇，"
            "不是静默吞掉 —— 旧断言是个永远绿的摆设）",
            "RGDS 启动失败" in text and "update()" in text, text[:200])
L.execute("_G.QUIT = false; love.mousepressed(10, 10, 1)")
assert_true("C10b ★★ update 挂了之后点错误屏还是能退（不留关不掉的窗口）",
            L.eval("_G.QUIT") is True, "quit=%s" % L.eval("_G.QUIT"))
L.execute("_G.CALLS = {}")
L.execute("love.update(0.016)")
assert_true("C10c 下一帧 update 不再被调（impl 已摘掉，不会反复崩同一处）",
            not any(c.startswith("suwayomi.update") for c in calls()),
            str(calls()[-3:]))

print()
print("=" * 88)
print("场景 D：回调转发")
print("=" * 88)
fresh()
boot('{ "reader" }')
L.execute("""
  _G.CALLS = {}
  love.update(0.016)
  love.draw()
  love.keypressed('escape')
  love.mousepressed(1, 2, 1)
  love.quit()
""")
c = calls()
for want in ("reader.update", "reader.draw", "reader.keypressed",
             "reader.mousepressed", "reader.quit"):
    assert_true("D1 转发了 %s" % want, want in c, str(c))

print()
print("=" * 88)
print("场景 E：分发日志（出问题时唯一的线索）")
print("=" * 88)
dlog = os.path.join(LOGDIR, "dispatch.log")
assert_true("E1 dispatch.log 被写到 RGDS_TT_ROOT/logs/", os.path.exists(dlog), dlog)
with open(dlog, "r", encoding="utf-8") as f:
    content = f.read()
assert_true("E2 日志里有 app= 与 ok=", "app=" in content and "ok=" in content,
            content.strip().splitlines()[-1] if content.strip() else "(空)")
assert_true("E3 ★★ update() 抛异常也写进 dispatch.log（错误屏 + 日志双份痕迹，"
            "和 draw 同等待遇）",
            "update() 抛异常" in content,
            [ln for ln in content.splitlines() if "抛异常" in ln][-1:] or "(没找到)")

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
