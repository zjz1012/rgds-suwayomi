#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 suwayomi.lua —— 阅读器应用（状态机 / 一步一帧的任务泵 / 双屏绘制）。

为什么这一层必须测
================
前面几块各自都是绿的，但它们**接起来**的地方才是真正会长草的地方，
而且接缝上的毛病几乎全都只在实机上才看得见：

    * 网络请求把主循环卡住 -> 界面上是"点了没反应"，用户会再点一次
    * 会话过期 -> 显示一句 401，用户根本不知道"点重试就能好"
    * 章节图还在后台抓 -> 直接报"0 页"，其实等两秒就有
    * 点漫画行没反应 -> 列表回调的参数写错了（widget 当成了行号）
    * 界面画在上屏、手指在下屏 -> 按钮永远点不到
    * 翻页不给任何反馈 -> 用户以为没点动，连点三下直接跳过三页

这六条里，前三条把用户挡在"打不开"上，后三条把用户挡在"用不了"上。
它们全都不需要真机就能测 —— 只要把网络和图片换成"第几次调用返回什么"
的替身，然后把**帧**一帧一帧地推。

★ 一帧一帧推是这个套件的基本手法。任务泵的设计就是"每一步占一帧"，
  所以"第几帧发生了什么"本身就是被测行为：如果某次改动把
  "先画标签再发请求"变成了"同一帧里画完就发"，断言 A2/A4 会立刻红。

★ lupa 侧不直接调 Lua 方法（`tbl.method(a)` 不会自动传 self），
  widget 交互全部写成 Lua 片段交给 Lua 侧执行。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPDIR = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")


def src(name):
    return os.path.join(APPDIR, name).replace("\\", "/")


L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
-- ---------------------------------------------------------------------------
-- 依赖：全部用**真模块**（ui / api / net / json / store / rgds_screen）
-- ---------------------------------------------------------------------------
-- ★ 这里刻意不写替身。要测的是"接线"，如果连被接的件也是假的，
--   那就只是在自己跟自己演戏。真实模块加载起来不碰网络也不碰图形，
--   可以放心在离线环境里 require。
package.preload["json"]        = assert(loadfile("__JSON__"))
package.preload["net"]         = assert(loadfile("__NET__"))
package.preload["store"]       = assert(loadfile("__STORE__"))
package.preload["api"]         = assert(loadfile("__API__"))
package.preload["ui"]          = assert(loadfile("__UI__"))
package.preload["rgds_screen"] = assert(loadfile("__SCREEN__"))
package.preload["suwayomi"]    = assert(loadfile("__SW__"))

_G.SW   = require("suwayomi")
_G.UI   = require("ui")
_G.STORE= require("store")

-- ---------------------------------------------------------------------------
-- 假的 love.graphics：只记录调用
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
  clear     = rec("clear"),
  setColor  = rec("setColor"),
  setFont   = rec("setFont"),
  rectangle = rec("rectangle"),
  circle    = rec("circle"),
  line      = rec("line"),
  print     = rec("print"),
  printf    = rec("printf"),
  push      = rec("push"),
  pop       = rec("pop"),
  setScissor= rec("setScissor"),
  translate = rec("translate"),
  -- ★ 必须补上 rotate：第十三轮的 push_panel 是 `if g.rotate then g.rotate(...) end`，
  --   stub 里没有它的话，测试跑的是"没有旋转"的那条分支 ——
  --   而实机跑的是另一条。测了个实机上不存在的行为。
  rotate    = rec("rotate"),
  draw      = rec("draw"),
  getWidth  = function() return 2048 end,
  getHeight = function() return 768 end,
}
_G.QLOG = function() end
love = {
  graphics = _G.G,
  event = { quit = function() _G.QUIT = (_G.QUIT or 0) + 1 end },
  timer = { getTime = function() return _G.SWAPP:t() end },
  window = { setTitle = function() end, setMode = function() return true end },
  image = {},
}

-- ---------------------------------------------------------------------------
-- 假的双屏模块
-- ---------------------------------------------------------------------------
_G.SCREENFAKE = {
  dual = true,
  lower_rect = function() return { x = 1024, y = 0, w = 1024, h = 768 } end,
  upper_rect = function()
    if not _G.SCREENFAKE.dual then return nil end
    return { x = 0, y = 0, w = 1024, h = 768 }
  end,
  is_dual = function() return _G.SCREENFAKE.dual end,
  describe = function()
    return _G.SCREENFAKE.dual and "双屏 窗口2048x768 下屏区域 1024,0 1024x768 —— 假"
                              or "单屏 窗口1024x768 —— 假"
  end,
  warning = function()
    return _G.SCREENFAKE.dual and nil or "!! 单屏模式（假的）"
  end,
}

-- ---------------------------------------------------------------------------
-- 假 api：第几次调用返回什么，全由 spec 决定
-- ---------------------------------------------------------------------------
_G.mkapi = function(spec)
  spec = spec or {}
  local a = {
    login_state = "未知", session_source = nil,
    cookie = nil, auth_header = nil,
    calls = {}, page_try = 0,
  }
  function a:ensure_session()
    self.calls[#self.calls + 1] = "ensure_session"
    self.session_calls = (self.session_calls or 0) + 1
    if spec.session_err then return false, spec.session_err end
    self.login_state = spec.login_state or "表单登录成功"
    self.session_source = "POST /login"
    return true, "已登录"
  end
  function a:library()
    self.calls[#self.calls + 1] = "library"
    self.library_calls = (self.library_calls or 0) + 1
    if spec.library_err then return false, nil, nil, spec.library_err end
    local m = spec.mangas or {}
    return true, m, spec.total or #m, nil
  end
  function a:chapters(id)
    self.calls[#self.calls + 1] = "chapters:" .. tostring(id)
    self.chapter_calls = (self.chapter_calls or 0) + 1
    if spec.chapters_err then return false, nil, nil, spec.chapters_err end
    local c = spec.chapters or {}
    return true, c, #c, nil
  end
  function a:chapter_pages(id, opts)
    self.page_try = self.page_try + 1
    self.calls[#self.calls + 1] = "pages:" .. tostring(id) .. "#" .. self.page_try
    -- ★★ 第二十三轮：把每次带下去的超时记下来 ——
    --    「单次超时 = 剩余预算」这条断言就靠它。
    self.page_timeouts = self.page_timeouts or {}
    self.page_timeouts[#self.page_timeouts + 1] = opts and opts.timeout
    -- ★★ 第二十三轮：模拟「服务端等上游 30 秒超时」。
    --    在修好的世界里请求不阻塞主线程，但**时间照样在走** ——
    --    所以这里直接把程序时钟往前推，这才是那个情形在测试里的**正确模型**。
    --    （用"阻塞了多少帧"来模拟会测错东西：预算盯的是耗时，不是帧数。）
    if spec.pages_slow then _G.APP.t = _G.APP.t + spec.pages_slow end
    -- ★ 第 4 个返回值要**和真实现一致**（meta 带 retryable）。
    --   真 api 里：超时 / 连不上 / 接口报错 -> retryable=false（重试没意义）；
    --              一路 0 页（服务端还在后台抓） -> retryable=true。
    --   这里默认跟着真实现走；要模拟"值得再等一轮的失败"传 pages_retryable=true。
    if spec.pages_err then
      return false, nil, spec.pages_err,
             { retryable = spec.pages_retryable and true or false,
               -- ★★ 第二十三轮：真 api 会把服务端**明说**的原因归成 kind
               --    （source_login / upstream_timeout），上层据此给对症的处置。
               --    这里跟着真实现走：要模拟"源没登录"传 pages_kind="source_login"。
               kind = spec.pages_kind }
    end
    if spec.pages_zero_forever then
      return true, {}, nil, { retryable = true }   -- 结构对、但一页都没有
    end
    if self.page_try < (spec.pages_at_attempt or 1) then
      return true, {}, nil, { retryable = true }   -- 结构对、但一页都没有
    end
    return true, spec.pages or {}, nil, { retryable = false }
  end
  function a:variant_report()
    return "== 变体命中记录（假）\n--- library ---\n  命中：第 1 条  mangas(condition){totalCount nodes} 全字段"
  end
  function a:introspect()
    self.calls[#self.calls + 1] = "introspect"
    if spec.introspect_err then return false, nil, spec.introspect_err end
    return true, { types = {}, queryType = { name = "Query" },
                   mutationType = { name = "Mutation" } }, nil
  end
  return a
end

-- ---------------------------------------------------------------------------
-- 假 imagecache
-- ---------------------------------------------------------------------------
_G.mkimg = function(spec)
  spec = spec or {}
  local im = { reqs = {}, prefs = {}, updates = 0, boom = spec.boom }
  function im:request(url, cb)
    self.reqs[#self.reqs + 1] = url
    local hit = (spec.ready or {})[url]
    if hit then
      if cb then cb(true, hit, url) end
      return true
    end
    return false
  end
  function im:prefer(url) self.prefs[#self.prefs + 1] = url; return true end
  function im:image(url) return (spec.ready or {})[url] end
  function im:size(url)
    if not (spec.ready or {})[url] then return nil end
    -- ★ 第二十八轮：和真 imagecache 一致 —— 直接返 w, h 两个数，不建表
    return spec.w or 800, spec.h or 1200
  end
  function im:update()
    self.updates = self.updates + 1
    if spec.boom then error("图片缓存故意炸") end
    return 1
  end
  function im:stats()
    return { hits = 1, misses = 2, failed = 0, decoded = 3, fetched = 1,
             memory = 1, queued = 0 }
  end
  function im:count(u)
    local n = 0
    for i = 1, #self.reqs do if self.reqs[i] == u then n = n + 1 end end
    return n
  end
  return im
end

-- ---------------------------------------------------------------------------
-- 造 App
-- ---------------------------------------------------------------------------
_G.LOGS = {}
_G.WROTE = {}
_G.CLEARED = 0
_G.QUIT = 0

_G.mkapp = function(opts)
  opts = opts or {}
  _G.LOGS = {}; _G.WROTE = {}; _G.CLEARED = 0; _G.QUIT = 0
  local o = {
    server    = "http://192.0.2.10:4567",
    -- ★ 第十五轮新增：「地址是从哪读来的」要进报告（见 F3b~F3e）。
    --   夹具给一个真实会出现的值，这样"那一行写得出来是哪个文件"才被测到。
    server_src = "config.txt",
    fonts     = {},
    screenmod = _G.SCREENFAKE,
    log       = function(s) _G.LOGS[#_G.LOGS + 1] = tostring(s) end,
    write     = function(fname, content)
                  _G.WROTE[#_G.WROTE + 1] = { fname, content }
                  return { "/card/" .. fname }
                end,
    clear_session = function() _G.CLEARED = _G.CLEARED + 1 end,
    introspect = false,
    input_mode = "touch",
    -- ★★ 第二十四轮：离线测试默认把"异步后端"标成可用。
    --    open_chapter 现在会看 self.async.state 决定"这次请求会不会阻塞主线程"
    --    （不可用 -> 只试 1 次、单次超时压到 6 秒）。测试不关心真实线程，
    --    它测的是**异步可用**时的语义（0 页要再等、预算按 20 秒算），
    --    所以要显式给出这个状态；想测同步分支的用例自己传 async = false。
    async     = { state = "ok" },
  }
  for k, v in pairs(opts) do o[k] = v end
  if not o.api    then o.api    = _G.mkapi(opts.api_spec) end
  if not o.images then o.images = _G.mkimg(opts.img_spec) end
  _G.SWAPP = _G.SW.new(o)
  _G.APP   = _G.SWAPP     -- ★ 每次造新都同步过去：各段的 _G.APP 永远指当前这台
  return _G.SWAPP
end

_G.bootapp = function(opts)
  local a = _G.mkapp(opts)
  a:show_boot()
  return a
end

_G.frames = function(n, dt)
  dt = dt or (1/60)
  local a = _G.SWAPP
  for _ = 1, n do a:update(dt) end
  return a
end

--- 一路推到"当前任务做完"（最多 limit 帧）
_G.settle = function(limit, dt)
  limit = limit or 400
  local a = _G.SWAPP
  local n = 0
  while a.task and n < limit do
    a:update(dt or (1/60))
    n = n + 1
  end
  return n
end

_G.tap = function(x, y, slot)
  slot = slot or 0
  _G.SWAPP:on_down(x, y, slot)
  _G.SWAPP:on_up(x, y, slot)
end

_G.drag = function(x1, y1, x2, y2, slot)
  slot = slot or 0
  _G.SWAPP:on_down(x1, y1, slot)
  _G.SWAPP:on_move(x2, y2, slot)
  _G.SWAPP:on_up(x2, y2, slot)
end

--- 直接进阅读器（网络部分在 C 段单独测）
_G.PAGES3 = { "http://h/p1.png", "http://h/p2.png", "http://h/p3.png" }
_G.intoreader = function(pages, chapter, img_spec)
  local a = _G.SWAPP
  a.pages   = pages or _G.PAGES3
  a.chapter = chapter or { id = 7, name = "第 1 话", chapterNumber = 1, pageCount = 3 }
  a.page = 1
  a.pan_y = 0
  a.page_mode = "fit"
  a.page_try = 0
  if img_spec then a.images = _G.mkimg(img_spec) end
  a:show_reader()
  return a
end

--- 找某个 widget（按 id）
_G.wid = function(id)
  local ws = _G.SWAPP.view:widgets_list()
  for i = 1, #ws do
    if ws[i].id == id then return ws[i] end
  end
  return nil
end

_G.texts = function()
  local out = {}
  for i = 1, #_G.CALLS do
    local c = _G.CALLS[i]
    if (c.name == "print" or c.name == "printf") and c[1] ~= nil then
      out[#out + 1] = tostring(c[1])
    end
  end
  return out
end

_G.calls = function(name)
  local out = {}
  for i = 1, #_G.CALLS do
    if _G.CALLS[i].name == name then out[#out + 1] = _G.CALLS[i] end
  end
  return out
end

_G.write_names = function()
  local out = {}
  for i = 1, #_G.WROTE do out[i] = _G.WROTE[i][1] end
  return out
end

_G.wrote = function(fname)
  for i = 1, #_G.WROTE do
    if _G.WROTE[i][1] == fname then return _G.WROTE[i][2] end
  end
  return nil
end
"""


def _fill(template):
    return (template
            .replace("__JSON__", src("json.lua"))
            .replace("__NET__", src("net.lua"))
            .replace("__STORE__", src("store.lua"))
            .replace("__API__", src("api.lua"))
            .replace("__UI__", src("ui.lua"))
            .replace("__SCREEN__", src("rgds_screen.lua"))
            .replace("__SW__", src("suwayomi.lua")))


L.execute(_fill(STUB))
print("模块加载成功（ui / api / net / json / store / rgds_screen 都是真件）")
print()

results = []


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<62} {actual!r} (期望 {expected!r})")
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
    print(f"{'OK  ' if cond else 'FAIL'} {name:<62} {detail}")
    return bool(cond)


def run(lua):
    L.execute(lua)


def ev(expr):
    return L.eval(expr)


def lua_list(expr):
    """Lua 数组 -> Python list（'__EMPTY__' 表示空表）"""
    v = L.eval(expr)
    if v is None:
        return None
    try:
        return list(v.values())
    except Exception:
        return v


def reset_calls():
    L.execute("_G.CALLS = {}")


def texts():
    return lua_list("_G.texts()")


# ===========================================================================
print("=" * 100)
print("★ A. 任务泵：一步一帧（每一步都先画标签、再发那个阻塞请求）")
print("=" * 100)

run("""
  _G.bootapp{ api_spec = { mangas = {
      { id = 1, title = "第一本" }, { id = 2, title = "第二本" },
      { id = 3, title = "第三本" } }, total = 3 } }
  _G.APP = _G.SWAPP
  _G.APP:load_library()
""")
assert_eq("A1 起任务后立刻进入加载态（用户马上看到「在做事」）",
         ev("_G.APP.view:is_busy()"), True)
assert_true("A2 加载文案里带上服务端地址",
            "192.0.2.10" in str(ev("_G.APP.view.busy_msg")),
            ev("_G.APP.view.busy_msg"))

run("_G.frames(1)")
assert_eq("A3 ★★ 第一帧**不发**任何请求（只把标签画出去）",
         lua_list("_G.APP.api.calls"), [])
assert_true("A4 但标签已经换成「正在连接」",
            "连接" in str(ev("_G.APP.view.busy_msg")),
            ev("_G.APP.view.busy_msg"))

run("_G.frames(1)")
assert_eq("A5 第二帧才真的发第一步（登录）",
         lua_list("_G.APP.api.calls"), ["ensure_session"])
assert_eq("A6 任务进度：已完成 1 步", ev("_G.APP.task.i"), 1)

run("_G.frames(1)")
assert_true("A7 第三帧换成第二步的标签",
            "漫画库" in str(ev("_G.APP.view.busy_msg")),
            ev("_G.APP.view.busy_msg"))
assert_eq("A8 而且还没有发第二步", len(lua_list("_G.APP.api.calls")), 1)

run("_G.frames(1)")
assert_eq("A9 ★ 第四帧发第二步，然后任务收尾",
         lua_list("_G.APP.api.calls"), ["ensure_session", "library"])
assert_eq("A10 任务已结束", ev("_G.APP.task"), None)
assert_eq("A11 加载态解除", ev("_G.APP.view:is_busy()"), False)
assert_eq("A12 状态机到了 library", ev("_G.APP.state"), "library")
assert_eq("A13 库里的漫画数对", ev("#_G.APP.mangas"), 3)
assert_eq("A14 列表行数跟着对（count_fn 生效）",
         ev("_G.APP.list:rows()"), 3)
assert_eq("A15 列表标题读的是 title 字段",
         ev("_G.APP.list.label(1, _G.APP.list)"), "第一本")
assert_eq("A16 副标题里带上 id",
         "id=1" in str(ev("_G.APP.list.sublabel(1, _G.APP.list)")), True)

# ---- on_done / step 抛异常都不能把 update 带走 ----
run("""
  _G.CAUGHT = nil
  _G.APP:run_task{
    steps = { { label = "第一步", run = function() return { ok = true, value = 42 } end } },
    on_done = function(app, r) _G.CAUGHT = r[1].value end,
  }
  _G.settle()
""")
assert_eq("A17 步骤的返回值传到了 on_done", ev("_G.CAUGHT"), 42)

run("""
  _G.APP:run_task{
    steps = { { label = "会炸的步骤", run = function() error("步骤故意炸") end } },
    on_done = function(app, r) _G.ERRSTEP = r[1] end,
  }
  _G.settle()
""")
assert_eq("A18 ★ 步骤抛异常 -> 那一步记成 ok=false（不让整个 update 崩）",
         ev("_G.ERRSTEP.ok"), False)
assert_true("A19 错误里带得上原话",
            "步骤故意炸" in str(ev("_G.ERRSTEP.err")), ev("_G.ERRSTEP.err"))

run("""
  _G.APP:run_task{
    steps = { { label = "好步骤", run = function() return { ok = true } end } },
    on_done = function() error("收尾故意炸") end,
  }
  _G.settle()
""")
assert_eq("A20 ★★ on_done 抛异常 -> 落到出错屏（不能静默卡在加载态）",
         ev("_G.APP.state"), "fault")
assert_true("A21 出错屏上能看到那句话",
            "收尾故意炸" in str(ev("_G.APP.last_error")), ev("_G.APP.last_error"))


# ---- delay：两次尝试之间要等，等待期间界面照常刷 ----
run("""
  _G.DELAYGOT = {}
  _G.APP:run_task{
    steps = {
      { label = "第一次", run = function() _G.DELAYGOT[#_G.DELAYGOT+1] = "a"; return { ok = true } end },
      { label = "第二次", delay = 1.0,
        run = function() _G.DELAYGOT[#_G.DELAYGOT+1] = "b"; return { ok = true } end },
    },
    on_done = function() _G.DELAYGOT[#_G.DELAYGOT+1] = "done" end,
  }
""")
run("_G.frames(4)")     # 第 1 步 + 标签帧
assert_eq("A22 第一步做完了", lua_list("_G.DELAYGOT"), ["a"])
assert_eq("A23 任务还挂在第二步", ev("_G.APP.task.i"), 1)
run("_G.frames(10)")    # 才 10/60 秒，远不到 delay=1
assert_eq("A24 ★★ delay 没到就不许做第二步（服务端后台抓图时全靠它）",
         lua_list("_G.DELAYGOT"), ["a"])
run("_G.frames(70)")    # 累计 > 1 秒
assert_eq("A25 delay 到了就做第二步并收尾", lua_list("_G.DELAYGOT"), ["a", "b", "done"])
assert_eq("A26 完成后任务清空", ev("_G.APP.task"), None)
assert_eq("A27 等待期间界面没有停在加载态（task 还在，但 update 一直在跑）",
         ev("_G.APP.t > 1.0"), True)


# ===========================================================================
print()
print("=" * 100)
print("★ B. 登录 / 会话：401 必须自己好，别让用户去猜")
print("=" * 100)

run("_G.bootapp{ api_spec = { session_err = '被拒（HTTP 401）' } }")
run("_G.APP:load_library(); _G.settle()")
assert_eq("B1 登录失败 -> 出错屏", ev("_G.APP.state"), "fault")
assert_true("B2 错误原文在屏幕上（不是一句「失败了」）",
            "401" in str(ev("_G.APP.last_error")), ev("_G.APP.last_error"))
assert_eq("B3 ★★ 401 会先清掉会话再自动重登一次（用户不用懂「点重试」）",
         ev("_G.CLEARED") >= 1, True)
assert_eq("B4 而且自动重登时会把进程内的 cookie 也清掉",
         ev("_G.APP.api.cookie"), None)
assert_true("B5 重登只做一次（不会无限循环）", ev("_G.APP.api.session_calls") >= 2,
            "ensure_session 调了 %s 次" % ev("_G.APP.api.session_calls"))
assert_true("B6 重登也失败之后才出错（调用次数有上限）",
            ev("_G.APP.api.session_calls") <= 4,
            ev("_G.APP.api.session_calls"))

# 401 出现在**库**那一步（会话中途过期）
run("""
  _G.bootapp{ api_spec = { library_err = "需要登录（HTTP 401）" } }
  _G.APP:load_library(); _G.APP.api.session_calls = 0; _G.CLEARED = 0
  _G.settle()
""")
assert_eq("B7 ★★ 库这一步撞上 401 也会自动重登一次", ev("_G.CLEARED"), 1)
assert_eq("B8 然后（重登后还是 401）落到出错屏", ev("_G.APP.state"), "fault")

# 库读失败（非鉴权错误）：不该清会话
run("""
  _G.bootapp{ api_spec = { library_err = "全部 7 条变体都失败：\\n  #1 …" } }
  _G.APP:load_library(); _G.settle()
""")
assert_eq("B9 字段名对不上（非鉴权）-> 出错屏", ev("_G.APP.state"), "fault")
assert_eq("B10 ★ 非鉴权错误不该动会话（清了反而更慢）", ev("_G.CLEARED"), 0)
assert_true("B11 变体失败原因原样显示（这是最要紧的诊断线索）",
            "变体" in str(ev("_G.APP.last_error")), ev("_G.APP.last_error"))

# 成功之后 _auth_retried 复位
run("""
  _G.bootapp{ api_spec = { library_err = "需要登录（HTTP 401）" } }
  _G.APP:load_library(); _G.settle()
  _G.APP._auth_retried = true
  _G.APP.api.spec_ok = true
""")
run("""
  _G.APP.api.library = function(self)
    return true, { { id = 9, title = "恢复后的书" } }, 1, nil
  end
  _G.APP:load_library(); _G.settle()
""")
assert_eq("B12 恢复后能进库屏", ev("_G.APP.state"), "library")
assert_eq("B13 ★ 一次成功之后重登配额复位（下次再过期还能自动救）",
         ev("_G.APP._auth_retried"), False)

# 出错屏的重试按钮真的能重来
run("""
  _G.bootapp{ api_spec = { library_err = "连不上" } }
  _G.APP:load_library(); _G.settle()
  _G.BEFORE = _G.APP.api.library_calls
  _G.APP.api.library = function(self)
    self.library_calls = (self.library_calls or 0) + 1   -- 替换掉真实现，计数得自己来
    return true, { { id = 1, title = "x" } }, 1, nil
  end
  _G.tap(_G.wid("retry").x + 10, _G.wid("retry").y + 10)
  _G.settle()
""")
assert_true("B14 ★ 点【重试】会真的重新发请求",
            ev("_G.APP.api.library_calls") > ev("_G.BEFORE"),
            "%s -> %s" % (ev("_G.BEFORE"), ev("_G.APP.api.library_calls")))
assert_eq("B15 重试成功后回到库屏", ev("_G.APP.state"), "library")


# ===========================================================================
print()
print("=" * 100)
print("★ C. 库 -> 章节 -> 看图：整条闭环")
print("=" * 100)

run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" }, { id = 12, title = "漫画乙" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 3 },
                 { id = 102, name = "第 2 话", chapterNumber = 2, pageCount = 4 } },
    pages = { "http://h/a1.png", "http://h/a2.png", "http://h/a3.png" },
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
""")
assert_eq("C1 进库屏", ev("_G.APP.state"), "library")
assert_eq("C2 列表里有两本", ev("#_G.APP.mangas"), 2)

run("_G.APP:open_manga(_G.APP.mangas[2]); _G.settle()")
assert_eq("C3 ★ 点第二本 -> 请求的是它的 id",
         "chapters:12" in str(lua_list("_G.APP.api.calls")), True)
assert_eq("C4 进章节屏", ev("_G.APP.state"), "chapters")
assert_eq("C5 章节数对", ev("#_G.APP.chapters"), 2)
assert_true("C6 章节屏标题里有漫画名和章节数",
            "漫画乙" in str(ev("_G.APP.view.title")), ev("_G.APP.view.title"))
assert_eq("C7 章节行的主标题优先用 name",
         ev("_G.APP.list.label(1, _G.APP.list)"), "第 1 话")
assert_true("C8 副标题里有页数",
            "3 页" in str(ev("_G.APP.list.sublabel(1, _G.APP.list)")),
            ev("_G.APP.list.sublabel(1, _G.APP.list)"))

run("_G.APP:open_chapter(_G.APP.chapters[2]); _G.settle()")
assert_eq("C9 请求的是第二章的 id",
         "pages:102#1" in str(lua_list("_G.APP.api.calls")), True)
assert_eq("C10 ★★ 进阅读器屏", ev("_G.APP.state"), "reader")
assert_eq("C11 页码从 1 开始", ev("_G.APP.page"), 1)
assert_eq("C12 图片列表装上了", ev("#_G.APP.pages"), 3)
assert_eq("C13 阅读器屏上挂的是翻页区，没有库/章节的列表",
         ev("_G.wid('flip_next') ~= nil and _G.wid('mangas') == nil"
            " and _G.wid('chapters') == nil"),
         True)

# 当前页被排进队列 + prefer —— 但责任在 update / 事件路径上
# （第二十八轮起 draw 只读：原来 draw 每帧 5 处 want_page，图在内存里还
#   反复 request，把诊断数「命中」灌成帧数）
run("_G.APP.images = _G.mkimg{ ready = {} }")
run("_G.APP:show_reader()")
reset_calls()
run("_G.APP:draw(_G.G)")
assert_eq("C14 ★★ draw 不排页（draw 只读）—— 原来这里每帧白 request",
          ev("#_G.APP.images.reqs"), 0)
run("_G.frames(1)")
assert_true("C14b ★ 但当前页会被 update 自动排进图片队列（活儿没丢，只是搬了家）",
            ev('_G.APP.images:count("http://h/a1.png")') >= 1,
            ev("#_G.APP.images.reqs"))
run("_G.APP:want_page(1)")
assert_true("C15 ★ want_page（事件路径）prefer 把当前页提到队首（别排在预取的后面）",
            "http://h/a1.png" in str(lua_list("_G.APP.images.prefs")),
            lua_list("_G.APP.images.prefs"))

# 预取
run("_G.APP.images = _G.mkimg{ ready = {} }; _G.APP:prefetch(1)")
assert_true("C16 ★ 预取后面两页（翻页时不用干等）",
            ev('_G.APP.images:count("http://h/a2.png")') >= 1 and
            ev('_G.APP.images:count("http://h/a3.png")') >= 1,
            lua_list("_G.APP.images.reqs"))

# ---- 服务端还在后台抓：第一次 0 页，第三次才有 ----
run("""
  _G.STARTS = {}
  _G.bootapp{ api_spec = {
    mangas = { { id = 1, title = "甲" } },
    chapters = { { id = 5, name = "第 1 话" } },
    pages = { "http://h/x1.png" },
    pages_at_attempt = 3,
  } }
  -- ★ 把"当前在做什么"的标签收集起来 —— 那是加载期间用户在屏幕上唯一能看到的东西
  local a = _G.APP
  local orig = a.set_busy
  a.set_busy = function(self, msg)
    if msg then _G.STARTS[#_G.STARTS + 1] = msg end
    return orig(self, msg)
  end
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("C17 ★★ 前两次 0 页、第三次才有 -> 最终进得去阅读器（不能报 0 页就放弃）",
         ev("_G.APP.state"), "reader")
assert_eq("C18 一共问了 3 次", ev("_G.APP.api.page_try"), 3)
assert_eq("C19 拿到了那 1 张图", ev("#_G.APP.pages"), 1)
assert_true("C20 每次尝试的标签里写着第几次（用户知道它在重试，不是卡住）",
            any("第 3/4 次" in str(m) for m in (lua_list("_G.STARTS") or [])),
            lua_list("_G.STARTS"))
# ★ 第 1 次必须提醒"要等几秒"：章节没下载时服务端当场去源站抓，实测 2~7s。
#   不说这一句，用户盯着一个 7 秒不动的画面只会以为卡死了。
assert_true("C20a ★ 首次尝试提醒「未下载的章节要等几秒」",
            any("要等几秒" in str(m) for m in (lua_list("_G.STARTS") or [])),
            lua_list("_G.STARTS"))

# ---- 全都 0 页 ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 1, title = "甲" } },
    chapters = { { id = 5, name = "第 1 话" } },
    pages = {}, pages_at_attempt = 99,
  } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("C21 始终 0 页 -> 出错屏（而不是一个空白阅读器）",
         ev("_G.APP.state"), "fault")
assert_true("C22 错误里说明了是 0 页 / 后台抓取",
            ("0 页" in str(ev("_G.APP.last_error"))) or
            ("后台" in str(ev("_G.APP.last_error"))),
            ev("_G.APP.last_error"))

# ---- 接口层报错 ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 1, title = "甲" } },
    chapters = { { id = 5, name = "第 1 话" } },
    pages_err = "全部 5 条变体都失败",
  } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("C23 接口层报错 -> 出错屏", ev("_G.APP.state"), "fault")
assert_true("C24 变体原因保留", "变体" in str(ev("_G.APP.last_error")),
            ev("_G.APP.last_error"))
# ★★ 硬失败只能尝试 1 次。
#   页查询的超时为了"服务端现场抓页"从 6s 提到了 30s（见 api.M.PAGES_TIMEOUT）。
#   如果这条路径还照旧重试 4 轮，就变成 4×30 = **120 秒不动的画面**
#   （原来 6s 时是 24s）—— 把"出不来图"换成了"卡死"，更不能接受。
#   api 层用 meta.retryable=false 明确说"再试也不会好"，这里必须据此收手。
assert_eq("C24a ★★ 接口层硬失败只尝试 1 次（不是把 4 次各等 30 秒跑完）",
         ev("_G.APP.api.page_try"), 1)

# ---- 返回上一屏不重新发请求 ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 1, title = "甲" } },
    chapters = { { id = 5, name = "第 1 话" } },
    pages = { "http://h/x1.png" },
  } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.V = _G.APP.api.chapter_calls
""")
run("_G.APP:back_to_library()")
assert_eq("C25 ★ 返回库屏用的是缓存（不重新发请求）",
         ev("_G.APP.api.chapter_calls"), ev("_G.V"))
assert_eq("C26 而且立刻就在库屏（没有先回到加载态）", ev("_G.APP.state"), "library")
run("_G.APP:open_manga(_G.APP.mangas[1]); _G.settle(); _G.APP:back_to_library()")
assert_eq("C27 章节屏返回库也是走缓存",
         ev("_G.APP.api.library_calls"), 1)
run("_G.APP:back_to_chapters()")
assert_eq("C28 阅读器能回章节屏（也走缓存）", ev("_G.APP.state"), "chapters")


# ===========================================================================
print()
print("=" * 100)
print("★ D. 阅读器：翻页 / 整页与铺满 / 边界")
print("=" * 100)

run("""
  _G.bootapp{ api_spec = {} }
  -- ★★ 这一节整节测的是**单页**语义（也就是双页出现之前的全部老行为）。
  --    双页会把翻页步长改成 2、把上屏让给漫画 —— 那些新行为在 H 节单独测。
  --    两件事混在一节里测，一出问题就分不清是"双页写错了"还是"单页被搞坏了"；
  --    显式关掉双页再跑一遍老断言，等于给"这个开关真的可逆"上了保险。
  --    ★ 必须在 intoreader() **之前**关：标题是在 show_reader 里生成的，
  --      关晚了的话第一屏标题就已经是双页格式了。
  _G.APP.two_page = false
  _G.intoreader()
""")
assert_eq("D1 进的是阅读器", ev("_G.APP.state"), "reader")
assert_eq("D1a ★ 而且单页模式下双页逻辑确实不生效",
         ev("_G.APP:two_page_active()"), False)
assert_eq("D1b 单页一次翻 1 页", ev("_G.APP:page_step()"), 1)
assert_eq("D2 页数是 3", ev("_G.APP:page_count()"), 3)
assert_eq("D3 默认整页模式", ev("_G.APP.page_mode"), "fit")
assert_eq("D4 标题里带页码",
         "第 1/3 页" in str(ev("_G.APP.view.title")), True)
assert_eq("D5 第一页时【上一页】是灰的",
         ev('_G.wid("prev"):is_enabled()'), False)
assert_eq("D6 第一页时【下一页】可点",
         ev('_G.wid("next"):is_enabled()'), True)

run("_G.tap(_G.wid('next').x + 10, _G.wid('next').y + 10)")
assert_eq("D7 点【下一页】(按下即触发) -> 到第 2 页", ev("_G.APP.page"), 2)
assert_true("D8 标题同步更新", "第 2/3 页" in str(ev("_G.APP.view.title")),
            ev("_G.APP.view.title"))
assert_eq("D9 现在【上一页】可点了", ev('_G.wid("prev"):is_enabled()'), True)

run("_G.tap(_G.wid('next').x + 10, _G.wid('next').y + 10)")
assert_eq("D10 到第 3 页", ev("_G.APP.page"), 3)
assert_eq("D11 最后一页时【下一页】变灰", ev('_G.wid("next"):is_enabled()'), False)
run("_G.NB = _G.APP.page; _G.tap(_G.wid('next').x + 10, _G.wid('next').y + 10)")
assert_eq("D12 ★ 在最后一页点灰掉的【下一页】-> 页码不动（不会越界）",
         ev("_G.APP.page"), ev("_G.NB"))
# ★ 灰掉的按钮按不动是对的（用户看得见它是灰的），
#   但**右半屏翻页区**没灰、照样会响应 —— 那里必须给一句人话回音，
#   否则用户以为卡死、连点三下，然后跳到别的地方去了。
run("_G.tap(970, 400)")
assert_eq("D13 ★ 在最后一页点右半屏 -> 页码不动，但**给了回音**（不是点了没反应）",
         ev("_G.APP.page == _G.NB and _G.APP.view:toast_count() > 0"), True)
assert_true("D14 toast 说的是「最后一页」",
            "最后一页" in str(ev("_G.APP.view:current_toast().text")),
            ev("_G.APP.view:current_toast().text"))

run("_G.tap(_G.wid('prev').x + 10, _G.wid('prev').y + 10)")
assert_eq("D15 点【上一页】回第 2 页", ev("_G.APP.page"), 2)

# 左右半屏透明翻页区
run("_G.APP.page = 2")
run("_G.R = _G.APP.reader_mid_rect")
assert_eq("D16 中间区起点紧贴左翻页区右边界", ev("_G.R.x"), 225)
assert_true("D17 中间区不覆盖左右翻页区（三块刚好拼满）",
            ev("_G.R.x") + ev("_G.R.w") < 1024, "%s+%s" % (ev("_G.R.x"), ev("_G.R.w")))
run("_G.tap(60, 400)")
assert_eq("D18 ★ 点左区 -> 上一页", ev("_G.APP.page"), 1)
run("_G.tap(970, 400)")
assert_eq("D19 ★ 点右区 -> 下一页", ev("_G.APP.page"), 2)

# 中间区：点一下切模式
run("_G.tap(_G.R.x + 20, 400)")
assert_eq("D20 ★ 点中间 -> 切到铺满宽度", ev("_G.APP.page_mode"), "width")
assert_true("D21 标题里标出当前模式",
            "铺满" in str(ev("_G.APP.view.title")), ev("_G.APP.view.title"))
run("_G.tap(_G.R.x + 20, 400)")
assert_eq("D22 再点一下切回整页", ev("_G.APP.page_mode"), "fit")

# 中间区：拖动不该切模式，而是上下看
run("_G.APP.page_mode = 'width'; _G.APP.pan_y = 0")
run("_G.drag(_G.R.x + 20, 400, _G.R.x + 20, 300)")
assert_eq("D23 ★★ 中间区拖动**不**切模式（拖和点要分开）",
         ev("_G.APP.page_mode"), "width")
assert_eq("D24 ★ 而是把画面上推了 100（手指往上拖 = 看下半页）",
         ev("_G.APP.pan_y"), 100)
run("_G.drag(_G.R.x + 20, 300, _G.R.x + 20, 260)")
assert_eq("D25 再次拖动继续累加", ev("_G.APP.pan_y"), 140)
assert_eq("D26 松手后拖动状态清干净", ev("#_G.APP.pan_drag"), 0)

run("_G.APP.page_mode = 'fit'; _G.APP.pan_y = 0")
run("_G.drag(_G.R.x + 20, 400, _G.R.x + 20, 300)")
assert_eq("D27 整页模式下拖动不改 pan（整页没有可看的下半页）",
         ev("_G.APP.pan_y"), 0)

run("_G.APP.page_mode = 'width'; _G.APP.pan_y = 400")
run("_G.APP:goto_page(1)")
assert_eq("D28 ★ 翻页后 pan 归零（不然新页一上来就少半截）",
         ev("_G.APP.pan_y"), 0)

# 翻页不等图片解好：页码立刻变
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader(nil, nil, { ready = {} })
  _G.APP.two_page = false      -- 这一节同样按单页语义测（理由见本节开头）
""")
run("_G.APP.images = _G.mkimg{ ready = {} }; _G.APP:goto_page(1)")
assert_eq("D29 ★★ 图片还没解好，页码也立刻变了（用户看得到「翻到第 2 页」）",
         ev("_G.APP.page"), 2)
assert_eq("D30 并且新页已经排进队列",
         ev('_G.APP.images:count("http://h/p2.png")') >= 1, True)

# 阅读器里也能退出
run("_G.tap(960, 50)")
assert_true("D31 ★★ 阅读器屏上【退出】点得到；点下去先弹**确认层**，不当场退"
            "（第十五轮加的二级确认，详见 K 段）",
            ev("_G.APP.confirm ~= nil and _G.APP.quit_at == 0"),
            "confirm=%s quit_at=%s" % (ev("_G.APP.confirm ~= nil"), ev("_G.APP.quit_at")))
run("_G.APP:close_confirm()")     # 收尾：别把弹层留给后面的用例


# ===========================================================================
print()
print("=" * 100)
print("★ E. 双屏绘制与上屏信息板")
print("=" * 100)

run("""
  _G.bootapp{ api_spec = { mangas = { { id = 1, title = "漫画名" } } } }
  _G.APP:load_library(); _G.settle()
  -- ★ 这一节测的是**上屏信息板**，那是单页模式下的东西 ——
  --   双页会把上屏让给漫画页（H 节专测）。同样显式关掉，别让两种语义打架。
  _G.APP.two_page = false
""")
reset_calls()
assert_eq("E1 draw 返回 true", ev("_G.APP:draw(_G.G)"), True)

trs = L.eval("_G.calls('translate')")
trans = [(float(r[1]), float(r[2])) for r in (list(trs.values()) if trs is not None else [])]
assert_true("E2 ★★ 界面被平移到下屏（x=1024）——画在上屏的话手指根本点不到",
            (1024.0, 0.0) in trans, trans)
scis = L.eval("_G.calls('setScissor')")
sciss = [tuple(float(r[i]) for i in range(1, int(r["n"]) + 1))
         for r in (list(scis.values()) if scis is not None else [])]
assert_true("E3 双屏时开了裁剪（界面不会溢出到上屏）",
            any(s[:4] == (1024.0, 0.0, 1024.0, 768.0) for s in sciss if len(s) >= 4),
            sciss)
tx = texts()
assert_true("E4 ★ 上屏画了服务端地址（上屏不能触摸，只放只读信息）",
            any("192.0.2.10" in t for t in tx), tx[:8])
assert_true("E5 ★ 上屏画了库容量，而且写明是「书架」",
            any("书架" in t for t in tx), tx[:14])
assert_true("E5a ★★ 上屏写明了列表来源 —— 读成「全站目录」必须是**看得见**的"
            "（上一次它静默降级到目录，界面只写了个 14504 本，谁也看不出来）",
            any("书架 inLibrary" in t for t in tx), tx[:16])

run("_G.intoreader(nil, { id = 7, name = '第 1 话' }, { ready = {} })")
reset_calls()
run("_G.APP:draw(_G.G)")
tx2 = texts()
assert_true("E6 图片没解好时画占位提示（不是一片黑）",
            any("载入中" in t for t in tx2), tx2[:10])
assert_true("E7 而且告诉用户在等什么（队列里有几张）",
            any("图片队列" in t for t in tx2), tx2[:12])

run("_G.APP.images = _G.mkimg{ ready = { ['http://h/p1.png'] = 'IMG1' } }")
reset_calls()
run("_G.APP:draw(_G.G)")
drw = L.eval("_G.calls('draw')")
n_draw = 0 if drw is None else len(list(drw.values()))
assert_eq("E8 ★★ 图片解好之后真的画出来了（love.graphics.draw）", n_draw, 1)

reset_calls()
run("_G.APP:draw(_G.G)")
tx3 = texts()
assert_true("E9 上屏信息板里有页码进度",
            any("第 1 / 3 页" in t for t in tx3), tx3[:16])
assert_true("E10 上屏也标了当前模式（整页 / 铺满）",
            any("整页" in t or "铺满" in t for t in tx3), tx3[:16])

# 标题里带 % 不能白屏
run("""
  _G.APP.chapter.name = "50%同步率"
  _G.APP.view.title = _G.APP:reader_title()
""")
reset_calls()
run("_G.APP:draw(_G.G)")
assert_true("E11 ★★ 标题里的 % 被转义（否则整屏白屏）",
            any("%%" in t for t in texts()), texts()[:8])

# 单屏：没有上屏，但下屏照画
run("""
  _G.SCREENFAKE.dual = false
  reset_done = true
""")
reset_calls()
run("_G.APP:draw(_G.G)")
assert_true("E12 ★ 单屏模式下 upper_rect 返回 nil -> 不画上屏，但下屏照画",
            len([t for t in texts() if "第 1 / 3 页" in t]) == 0,
            texts()[:8])
trs2 = L.eval("_G.calls('clear')")
assert_true("E13 单屏时也照样 clear + 画下屏（不是白屏）",
            trs2 is not None and len(list(trs2.values())) == 1, "clear 次数")
run("_G.SCREENFAKE.dual = true")

run("""
  _G.NOLOVE = rawget(_G, "love")
  love = nil
  _G.NOG = _G.APP:draw()
  love = _G.NOLOVE
""")
assert_eq("E14 没有图形层时 draw 返回 false（不报错）", ev("_G.NOG"), False)


# ===========================================================================
print()
print("=" * 100)
print("★ H. 双页阅读与放大（第十二轮）")
print("=" * 100)
#  用户原话："像 ROC 的阅读器一样，机子横过来，利用宽度实现同时阅读两页，
#            点击放大触摸屏那一页。"
#
#  ★★ 第十二轮在这段注释里写过一句「不需要为横过来写任何适配」——**那是错的**。
#     第十三轮的实机反馈「双页能激活，但是整个画面没有竖过来」把它推翻了。
#     坐标确实不用改（帧缓冲左半/右半固定、触摸报本地坐标，都不随方向变），
#     但由它推出「内容也不用动」是错的 —— 换成竖屏版式才叫真修，见 I 段。
#
#  ★★ 配对是**右起（日漫）**：奇数在右、偶数在左，第 1 页单独占右边。
#       锚点 1 -> (--, 1)      锚点 3 -> (2, 3)      锚点 5 -> (4, 5)
#     所以下面凡是"两侧都该有页"的断言，都用**锚点 3**，不要用锚点 1。

# ★ 探针 1：记下**每一次 draw 之前最近一次的 setColor**。
#   为什么不只看"有没有出现过白色"：setColor 是全局状态，出问题的方式
#   恰恰是"上游刚设了深色、这里没复位"。只断言"某处出现过白"抓不住它。
run("""
  _G.draw_colors = function()
    local out, last = {}, "nil"
    for i = 1, #_G.CALLS do
      local c = _G.CALLS[i]
      if c.name == "setColor" then
        last = string.format("%s,%s,%s,%s", tostring(c[1]), tostring(c[2]),
                             tostring(c[3]), tostring(c[4]))
      elseif c.name == "draw" then
        out[#out + 1] = last
      end
    end
    return table.concat(out, " | ")
  end
""")

# ★★ 探针 2：**两块屏各自画了哪张图**（按调用顺序 = 先上屏、后下屏）。
#   直接断言"两块屏画的是不是同一页"最省事 —— 第十二轮那个 bug
#   （draw_page 和 draw_upper_page 都用 self.page）就是这样漏掉的：
#   只看 draw 的**次数**查不出来，必须看**画的是哪一张**。
#
#   ★★ 为什么不能只盯 blit_page：
#      **下屏的 draw_page 不走 blit_page**（它有自己一套缩放 + pan 的内联绘制，
#        见 suwayomi.lua 的 draw_page 尾部），只有上屏走 blit_page。
#      所以两处真正的汇合点是 `g.draw(img, ...)` —— 探针必须打在这里，
#      否则"下屏画的是哪页"根本没被观察到，H6 会假绿。
#      （这正是本节第一版犯的错：blitstr 只有 "2"，因为下屏压根没调 blit_page。）
#   假图对象的名字就是页码标记（IMG2 = 第 2 页），断言直接读得懂。
run("""
  _G.blits = {}
  _G.SW.blit_orig = _G.SW.App.blit_page
  _G.SW.App.blit_page = function(self, g, idx, ox, oy, w, h, opts)
    _G.blits[#_G.blits + 1] = tostring(idx)
    return _G.SW.blit_orig(self, g, idx, ox, oy, w, h, opts)
  end
  -- 上屏走的路径（应当永远经过 blit_page）
  _G.blitstr = function() return table.concat(_G.blits, ",") end
  -- ★ 两块屏的共同汇合点：每一个 g.draw 收到的**图对象**
  _G.drawimgs = function()
    local out = {}
    for i = 1, #_G.CALLS do
      local c = _G.CALLS[i]
      if c.name == "draw" and c[1] ~= nil then
        out[#out + 1] = tostring(c[1])
      end
    end
    return table.concat(out, ",")
  end
  _G.spreadstr = function()
    local a, b = _G.APP:spread()
    return tostring(a) .. "," .. tostring(b)
  end
  _G.panelstr = function()
    local a, b = _G.APP:panel_pages()
    return tostring(a) .. "," .. tostring(b)
  end
""")

run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
""")
assert_eq("H1 ★★ 默认就是双页（这是用户要的默认体验）", ev("_G.APP.two_page"), True)
assert_eq("H2 ★ 双页确实生效（在阅读器里 + 确实有两块屏）",
         ev("_G.APP:two_page_active()"), True)
assert_eq("H3 ★ 双页一次翻 2 页", ev("_G.APP:page_step()"), 2)
assert_eq("H3b ★★ 阅读方向默认右起（日漫）—— 用户在方案里选的",
         ev("_G.APP.rtl"), True)
assert_eq("H3c ★★ 右起配对：第 1 页**单独占右边**，左边留空",
         ev("_G.spreadstr()"), "0,1")
assert_eq("H4 ★ 所以第 1 跨页的标题只写一页（没区间可写）",
         ev("_G.APP.view.title"), "第 1/3 页（右起）  第 1 话")

# 拿"锚点 3"测两块屏：右起时跨页 = 第 2-3 页，两侧都有页
run("""
  _G.APP.images = _G.mkimg{ ready = {
    ['http://h/p1.png'] = 'IMG1', ['http://h/p2.png'] = 'IMG2',
    ['http://h/p3.png'] = 'IMG3' } }
  _G.APP.page = 3
  _G.APP:sync_title()
  _G.blits = {}
""")
reset_calls()
run("_G.APP:draw(_G.G)")
txh = texts()
assert_true("H5 ★★ 双页时上屏画的是漫画页（不再是信息板）",
            any("上屏" in t for t in txh), txh[:8])
assert_eq("H5b ★★ 右起跨页 2-3：上屏拿“先读到的那页”（第 2 页）",
         ev("_G.panelstr()"), "2,3")
assert_eq("H6 ★★ 两块屏各画一页 —— 上屏那页走 blit_page（第 2 页）",
         ev("_G.blitstr()"), "2")
assert_eq("H6a ★★★ 而**两块屏真的各画一张不同的图**：上屏 IMG2 · 下屏 IMG3"
         "（这是唯一同时覆盖两条绘制路径的断言 —— 下屏 draw_page 不走 "
         "blit_page，只盯 blit_page 的话下屏画了哪页根本没被观察到）",
         ev("_G.drawimgs()"), "IMG2,IMG3")
run("_G.B1, _G.B2 = _G.drawimgs():match('^(.-),(.*)$')")
assert_true("H6b ★★★ 两块屏画的**不是同一页**"
            "（第十二轮两块屏都用 self.page，所谓双页其实是同一页印两遍）",
            ev("_G.B1") != ev("_G.B2"), "%s vs %s" % (ev("_G.B1"), ev("_G.B2")))

def _draw_pre_colors():
    """每一次 draw 之前最近那次 setColor 是什么（Lua 那边按调用顺序记的）"""
    raw = str(ev("_G.draw_colors()"))
    parts = [p.strip() for p in raw.split(" | ")]

    def white(p):
        xs = [x.strip() for x in p.split(",")]
        if len(xs) != 4:
            return False
        try:
            vals = [float(x) for x in xs]
        except ValueError:
            return False
        return all(abs(v - 1.0) < 1e-6 for v in vals)

    return parts, all(white(p) for p in parts), raw


_parts_h, _white_h, _raw_h = _draw_pre_colors()
assert_true("H7 ★★★ 每次画图之前颜色都被复位成白"
            "（View:draw 为了铺底色把它设成 0.07,0.08,0.12，"
            "不复位整张图就会被乘暗 90% —— 症状就是「日志说解码成功、屏幕上一片黑」）",
            len(_parts_h) >= 2 and _white_h, _raw_h)

# 翻页：双页 +2
run("_G.APP.page = 1")
run("_G.APP:goto_page(1)")
assert_eq("H8 ★ 右起：从锚点 1 翻一次直接到锚点 3（跨页 2-3）", ev("_G.APP.page"), 3)
assert_eq("H8b ★ 标题写出跨页区间",
         ev("_G.APP.view.title"), "第 2-3/3 页（右起）  第 1 话")
run("_G.NB = _G.APP.page")
run("_G.APP:goto_page(1)")
assert_eq("H9 ★★ 最后一跨页再点下一页不越界（是夹住，不是拒绝）",
         ev("_G.APP.page"), ev("_G.NB"))
assert_true("H9b ★ 而且给了人话回音",
            "最后一页" in str(ev("_G.APP.view:current_toast().text")),
            ev("_G.APP.view:current_toast().text"))
run("_G.APP:goto_page(-1)")
assert_eq("H9c ★ 再往回翻一次回到锚点 1", ev("_G.APP.page"), 1)

# 放大：点中间
run("""
  _G.APP.page = 3
  _G.R = _G.APP.reader_mid_rect
""")
run("_G.tap(_G.R.x + 20, 400)")
assert_eq("H10 ★★ 双页点中间 -> 进入放大（不再是切「铺满宽度」）",
         ev("_G.APP.zoom"), True)
assert_eq("H11 ★★ 放大的是**下屏（触摸屏）那一页**（右起跨页 2-3 -> 第 3 页）",
         ev("_G.APP.zoom_page"), 3)
assert_eq("H12 放大时 page 不动（所以才要另立 zoom_page）", ev("_G.APP.page"), 3)
assert_true("H13 标题标出「放大」",
            "放大" in str(ev("_G.APP.view.title")), ev("_G.APP.view.title"))

run("_G.blits = {}")
reset_calls()
run("_G.APP:draw(_G.G)")
# ★★★ 第十四轮把放大态**整个换了语义**：不再是"一页横切两块屏"
#   （实机上那正是"画面被切成两段、糊在两屏中间"），改成
#   "下屏单屏 1:1 放大 + 上屏整页缩略图"。两块屏各自是完整的逻辑画布，
#   都不再经 blit_page（那条路是给"整页 fit"用的）。
assert_eq("H14 ★★★ 放大态不再走 blit_page"
         "（改成「下屏 1:1 + 上屏缩略图」，两块屏各画各的、不跨屏拼图）",
         ev("_G.blitstr()"), "")
assert_eq("H14a ★★★ 两块屏画的仍然是同一页 IMG3"
         "（上屏缩略图 + 下屏放大，都是当前页）",
         ev("_G.drawimgs()"), "IMG3,IMG3")
assert_eq("H14b ★★★ 放大倍数是 1:1 原始像素（1126 宽的图 -> 1.0，屏再宽也不铺）"
         "，不是「铺满宽度」的 0.68（那比双页态只大 6%，用户会以为压根没放大）",
         round(float(ev("_G.APP:zoom_scale(1126)")), 2), 1.0)
# ★★ 期望值**现算**：本机的逻辑宽会随方向在 768/1024 之间变。
#   写死 1.28 的话，换一次方向就从"通过"变成"失败"，而失败的是断言不是代码。
_lw = float(ev("_G.APP:logical_w()"))
assert_true("H14c0 ★ 逻辑宽是 768 / 1024 之一（H14c 的期望值就是由它现算的）",
            _lw in (768.0, 1024.0), _lw)
assert_eq("H14cc ★ 逻辑宽高互换但总面积不变（90/270 是竖屏版式 768x1024）",
         round(float(ev("_G.APP:logical_w()")) * float(ev("_G.APP:logical_h()"))), 768 * 1024)
assert_eq("H14c ★★ 图比屏窄时才退化成「铺满宽度」（600 宽的图 -> 逻辑宽/600，"
         "该 1.28 还是 1.71 由这一帧的方向说了算）",
         round(float(ev("_G.APP:zoom_scale(600)")), 2), round(_lw / 600.0, 2))
assert_true("H14d ★★★ 1:1 时图**确实**比下屏高"
            "（不然「上下拖动看细节」根本无从谈起）",
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() return my>0 end)()"),
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() return mx..','..my end)()"))
txz = texts()
assert_true("H15 ★ 放大态标题说的是正在看的那页（第 3 页）",
            any("第 3/3 页" in t for t in txz), txz[:10])
assert_true("H16 放大态给了「怎么回去」的提示",
            any("回双页" in t for t in txz), txz[:10])
assert_true("H17 ★★ 放大态下屏仍然叠了操作区（工具栏按钮还在，不是一张死图）",
            any("章节" in t for t in txz), txz[:16])
_parts_z, _white_z, _raw_z = _draw_pre_colors()
assert_true("H18 ★★ 放大时画图之前颜色依然是白",
            len(_parts_z) >= 2 and _white_z, _raw_z)

# 退出放大
run("_G.tap(_G.R.x + 20, 400)")
assert_eq("H19 ★★ 放大态再点中间 -> 退回双页", ev("_G.APP.zoom"), False)
assert_eq("H20 ★★★ 退回后**刚放大那页仍在视野里**"
          "（放大第 3 页 -> 视窗回到跨页 2-3；吸附规则按右起走，"
          "拿左起那套 %2 会偏一页）",
          ev("_G.APP.page"), 3)
assert_eq("H20b ★ 标题回到双页写法",
         ev("_G.APP.view.title"), "第 2-3/3 页（右起）  第 1 话")

# 放大态翻页：一次 1 页
run("""
  _G.APP.page = 3
  _G.APP:enter_zoom()
  _G.APP.zoom_page = 1      -- 直接摆到第 1 页，再走一步
  _G.APP:goto_page(1)
""")
assert_eq("H21 ★ 放大态一次只翻 1 页（第 1 -> 第 2）", ev("_G.APP.zoom_page"), 2)
run("_G.APP:exit_zoom()")
assert_eq("H22 ★★ 从放大退回时视窗把第 2 页包住（右起跨页 2-3）",
         ev("_G.APP.page"), 3)

# 双页 / 单页 开关
run("_G.APP.page = 1")
run("_G.APP:toggle_two_page()")
assert_eq("H23 ★ 可以切回单页", ev("_G.APP.two_page"), False)
assert_eq("H24 单页步长回到 1", ev("_G.APP:page_step()"), 1)
run("_G.APP:toggle_two_page()")
assert_eq("H25 再切回双页", ev("_G.APP.two_page"), True)
run("""
  _G.APP.page_mode = 'width'
  _G.APP:toggle_two_page()   -- 关
  _G.APP:toggle_two_page()   -- 再开 -> 应该把「铺满」复位
""")
assert_eq("H26 ★★ 切到双页会把「铺满宽度」复位成整页"
         "（否则两块屏都只看得到上半截）",
         ev("_G.APP.page_mode"), "fit")

# 离开阅读器不能留下放大态
run("""
  _G.APP:enter_zoom()
  _G.APP:back_to_chapters()
""")
assert_eq("H27 ★★ 离开阅读器会把放大态清掉"
         "（不然回到章节屏，上屏还挂着那张放大图）",
         ev("_G.APP.zoom"), False)
assert_eq("H28 ★★ 而且章节屏上双页不生效（two_page_active 里带了 state 判定）",
         ev("_G.APP:two_page_active()"), False)

# 单屏机型
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.SCREENFAKE.dual = false
""")
assert_eq("H29 ★★ 单屏机型上双页自动不生效（不至于画出半张空屏）",
         ev("_G.APP:two_page_active()"), False)
assert_eq("H30 单屏上步长是 1", ev("_G.APP:page_step()"), 1)
run("_G.APP.two_page = false")
run("_G.APP:toggle_two_page()")
assert_eq("H31 ★ 单屏上想开双页会被拒绝（two_page 保持 false）",
         ev("_G.APP.two_page"), False)
assert_true("H32 拒绝的理由是人话",
            "单屏" in str(ev("_G.APP.view:current_toast().text")),
            ev("_G.APP.view:current_toast().text"))
run("_G.SCREENFAKE.dual = true")

# 左起（西文 / 条漫）也仍然能用 —— rtl 是个开关，不是写死的
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.APP.rtl = false
  _G.APP.page = 1
""")
assert_eq("H33 ★★ 左起：第 1 跨页 = (1,2) —— 配对规则跟着 rtl 变，不只是换左右",
         ev("_G.spreadstr()"), "1,2")
#  ★★ 左起是**唯一**能抓到"下屏退回用 self.page"的场合：
#     右起时锚点就是右页、正好等于 self.page（见 anchor_of），
#     所以右起下 self.page 和"下屏那页"恒等，改坏了也看不出来。
#     左起锚点是左页，下屏拿的是它右边那张 —— 两者必然不同。
run("""
  _G.APP.images = _G.mkimg{ ready = {
    ['http://h/p1.png'] = 'IMG1', ['http://h/p2.png'] = 'IMG2',
    ['http://h/p3.png'] = 'IMG3' } }
  _G.APP.page = 1
  _G.APP:sync_title()
""")
reset_calls()
run("_G.APP:draw(_G.G)")
assert_eq("H33b ★★ 左起：上屏第 1 页、下屏第 2 页（两块屏各画一张不同的图）",
         ev("_G.drawimgs()"), "IMG1,IMG2")
run("_G.APP.page = 3")
assert_eq("H34 ★ 左起：锚点 3 的跨页 = (3,4) -> 夹到 (3,0)（末页落单在左）",
         ev("_G.spreadstr()"), "3,0")
#  留空那一侧必须画占位、不能去画别的页
reset_calls()
run("_G.APP:draw(_G.G)")
assert_eq("H34b ★★ 左起末页落单：上屏第 3 页、下屏这一侧**留空**"
         "（下屏若退回用 self.page，这里就会变成 IMG3,IMG3）",
         ev("_G.drawimgs()"), "IMG3")

# 报告里要留下模式痕迹
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.REPH = _G.APP:report_text()
""")
assert_true("H35 ★ 报告里写明了阅读模式（上机出问题时第一个要问的就是这个）",
            "阅读模式 : 双页" in str(ev("_G.REPH")), str(ev("_G.REPH"))[:700])


# ===========================================================================
print()
print("=" * 100)
print("★ I. 显示方向（第十三轮）—— 机子横过来，画面必须跟着竖过来")
print("=" * 100)
#  用户实测原话：「双页能激活，但是整个画面没有竖过来」。
#
#  ★ 机子**没有重力感应器**（探针 /proc/bus/input/devices 里只有
#    pwrkey / gt9xx-0(触摸) / 耳机键 x2 / adc-keys / ANBERNIC-keys /
#    direct-keys），所以"自动判断方向"物理上不可能 —— 只能给手动档位。
#  ★ 四档 0/90/180/270 全做是**刻意的**：万一旋转方向的符号推错了，
#    四档里必有一个是对的，用户自己转得出来；只做 90/270 就没有退路。
#
#  ★ 断言方式：不去断言 translate/rotate 的**参数**（那只是实现细节，
#    推反了也可能"看起来对"），而是自己搭一个**真矩阵栈**，
#    把逻辑点映到帧缓冲点，再和手推的期望值比 —— 并且要求落点
#    必须在那块面板的矩形内（映到屏幕外的话立刻红）。

run("""
  _G.T = { st = {}, m = { 1, 0, 0, 0, 1, 0 } }
  _G.T.mul = function(n)
    local m = _G.T.m
    local a, b, c, d, e, f = m[1], m[2], m[3], m[4], m[5], m[6]
    local na, nb, nc, nd, ne, nf = n[1], n[2], n[3], n[4], n[5], n[6]
    m[1] = a * na + b * nd
    m[2] = a * nb + b * ne
    m[3] = a * nc + b * nf + c
    m[4] = d * na + e * nd
    m[5] = d * nb + e * ne
    m[6] = d * nc + e * nf + f
  end
  _G.T.reset = function() _G.T.st = {}; _G.T.m = { 1, 0, 0, 0, 1, 0 } end
  _G.T.push = function()
    _G.T.st[#_G.T.st + 1] = { _G.T.m[1], _G.T.m[2], _G.T.m[3],
                              _G.T.m[4], _G.T.m[5], _G.T.m[6] }
  end
  _G.T.pop = function()
    local p = table.remove(_G.T.st)
    if p then _G.T.m = p end
  end
  _G.TG = {
    push = _G.T.push,
    pop  = _G.T.pop,
    translate = function(x, y) _G.T.mul{ 1, 0, x, 0, 1, y } end,
    rotate = function(a)
      local c, s = math.cos(a), math.sin(a)
      _G.T.mul{ c, -s, 0, s, c, 0 }
    end,
  }
  -- 逻辑点 -> 帧缓冲点（用当前栈顶矩阵算，语义同 LÖVE：M = M * N）
  _G.T.map = function(x, y)
    local m = _G.T.m
    return m[1] * x + m[2] * y + m[3], m[4] * x + m[5] * y + m[6]
  end
  _G.mapxy = function(which, x, y)
    _G.T.reset()
    _G.APP:push_panel(_G.TG, which)
    local fx, fy = _G.T.map(x, y)
    _G.T.pop()
    return string.format("%d,%d", math.floor(fx + 0.5), math.floor(fy + 0.5))
  end
  -- 逻辑点 -> 下屏**本地**触摸坐标（to_logical 的逆）：
  -- 用它把"想点的逻辑位置"翻译成"手指要按的面板位置"
  _G.locxy = function(x, y)
    _G.T.reset()
    _G.APP:push_panel(_G.TG, "lower")
    local fx, fy = _G.T.map(x, y)
    _G.T.pop()
    return math.floor(fx - 1024 + 0.5), math.floor(fy + 0.5)
  end
  -- 往返一致性：逻辑 -> 帧缓冲 -> 面板本地 -> to_logical，应当回到原点
  _G.roundtrip = function(x, y)
    local lx, ly = _G.locxy(x, y)
    local bx, by = _G.APP:to_logical(lx, ly)
    local ok = (math.abs(bx - x) <= 1.5) and (math.abs(by - y) <= 1.5)
    return (ok and "ok" or "BAD") .. string.format("|%.1f,%.1f", bx, by)
  end
  -- 这一块屏的逻辑尺寸（view 就是按当时的 W/H 建的）
  _G.LWH = function() return _G.APP.view.w .. "x" .. _G.APP.view.h end
""")

run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
""")
assert_eq("I1 ★★★ 默认方向 0°（开机不该自己转）", ev("_G.APP.rot"), 0)
assert_eq("I2 ★★ 0° = 横屏版式 1024x768", ev("_G.LWH()"), "1024x768")
assert_eq("I3 ★ 0° 上屏逻辑原点 -> 帧缓冲 (0,0)", ev("_G.mapxy('upper', 0, 0)"), "0,0")
assert_eq("I4 ★ 0° 下屏逻辑原点 -> 帧缓冲 (1024,0)", ev("_G.mapxy('lower', 0, 0)"), "1024,0")

# 90°：内容顺时针转 -> 机子是逆时针转的
run("_G.APP:apply_rot(90)")
assert_eq("I5 ★★★ 90° 变成竖屏版式 768x1024"
         "（这才是「画面竖过来」的实质：换一套布局，不是把输出转一下）",
         ev("_G.LWH()"), "768x1024")
assert_eq("I6 ★★★ 90° 下屏逻辑原点 -> 帧缓冲 (2048,0)"
         "（用户眼里的左上角 = 面板的右上角，因为机子逆时针转了 90°）",
         ev("_G.mapxy('lower', 0, 0)"), "2048,0")
assert_eq("I7 ★★★ 90° 下屏逻辑右下角 (767,1023) -> 帧缓冲 (1025,767)"
         "（整块逻辑画面仍然老老实实落在这块面板的矩形里）",
         ev("_G.mapxy('lower', 767, 1023)"), "1025,767")
assert_eq("I8 ★★ 90° 上屏逻辑原点 -> 帧缓冲 (1024,0)",
         ev("_G.mapxy('upper', 0, 0)"), "1024,0")

run("_G.APP:apply_rot(270)")
assert_eq("I9 ★★ 270° 也是竖屏版式 768x1024", ev("_G.LWH()"), "768x1024")
assert_eq("I10 ★★★ 270° 下屏逻辑原点 -> 帧缓冲 (1024,768)"
          "（这次是机子顺时针转，映射方向正好跟 90° 相反）",
          ev("_G.mapxy('lower', 0, 0)"), "1024,768")

run("_G.APP:apply_rot(180)")
assert_eq("I11 ★ 180° 回到横屏版式 1024x768", ev("_G.LWH()"), "1024x768")
assert_eq("I12 ★★ 180° 下屏逻辑原点 -> 帧缓冲 (2048,768)",
          ev("_G.mapxy('lower', 0, 0)"), "2048,768")

# 四档里逻辑画面都必须落在自己的面板矩形内 —— 这一条能抓住"W/H 写颠倒"
for _deg in (0, 90, 180, 270):
    run("_G.APP:apply_rot(%d)" % _deg)
    bad = []
    for _p in ((10, 10), (100, 200), (400, 500), (700, 700)):
        _s = str(ev("_G.mapxy('lower', %d, %d)" % _p))
        _fx, _fy = [int(v) for v in _s.split(",")]
        if not (1024 <= _fx <= 2048 and 0 <= _fy <= 768):
            bad.append("%s -> %s" % (_p, _s))
    assert_true("I13.%d ★★★ %d° 时整块逻辑画面都落在下屏矩形内"
                "（W/H 写颠倒的话这里立刻红）" % (_deg, _deg), not bad, bad)

# 触摸反解：逻辑 -> 帧缓冲 -> 面板本地 -> 逻辑，必须原路返回
for _deg in (0, 90, 180, 270):
    run("_G.APP:apply_rot(%d)" % _deg)
    bad = []
    for _p in ((10, 10), (100, 200), (400, 500)):
        _r = str(ev("_G.roundtrip(%d, %d)" % _p))
        if not _r.startswith("ok"):
            bad.append("%s -> %s" % (_p, _r))
    assert_true("I14.%d ★★★ %d° 触摸反解往返一致（误差 <= 1px）" % (_deg, _deg),
                not bad, bad)

# 侧标：上屏在用户眼里是哪一侧，随方向变
#   ★ 先摆到"锚点 3"（跨页 2-3），否则停在锚点 1 时右起是 (0,1)，
#     断言全变成 0,1 —— 那是"页面摆错了"，不是"侧标错了"，混在一起看不出究竟。
run("""
  _G.APP.page = 3
  _G.APP:apply_rot(0)
""")
assert_eq("I15 ★ 0° 时两块屏是上下关系，没有左右之分",
          ev("_G.APP:upper_side_label()"), "上屏 · 先读的那页")
run("_G.APP:apply_rot(90)")
assert_eq("I16 ★★ 90° 时上屏在左：上屏拿左页、下屏拿右页（上屏侧标写「左页」）",
          ev("_G.panelstr()") + "|" + str(ev("_G.APP:upper_side_label()")),
          "2,3|上屏 · 左页")
run("_G.APP:apply_rot(270)")
assert_eq("I17 ★★ 270° 时上屏在右：上屏拿右页、下屏拿左页（映射正好反过来）",
          ev("_G.panelstr()") + "|" + str(ev("_G.APP:upper_side_label()")),
          "3,2|上屏 · 右页")
run("_G.APP:apply_rot(180)")
assert_eq("I17b ★ 180° 是倒置，两块屏仍是上下关系（不引入左右之分）",
          ev("_G.APP:upper_side_label()"), "上屏 · 先读的那页")

# ★★★ 隔着方向点按钮：这一条是"按钮看得见、点不着"的守门人。
#   把"逻辑上的中间"翻译成"手指要按的面板位置"，再走真正的触摸回调。
run("""
  _G.APP:apply_rot(270)
  _G.APP.page = 3
  _G.APP.zoom = false
  _G.R = _G.APP.reader_mid_rect
  _G.MX, _G.MY = _G.locxy(_G.R.x + _G.R.w / 2, _G.R.y + _G.R.h / 2)
""")
assert_true("I18 ★★ 竖屏下中间区映射到面板本地坐标后仍在范围内"
            "（0..1023 / 0..767）",
            ev("_G.MX") >= 0 and ev("_G.MX") <= 1023
            and ev("_G.MY") >= 0 and ev("_G.MY") <= 767,
            "%s,%s" % (ev("_G.MX"), ev("_G.MY")))
run("_G.tap(_G.MX, _G.MY)")
assert_eq("I19 ★★★ 竖屏下按逻辑上的「中间」照样进放大"
          "（触摸没过逆变换的话，手指按的位置和按钮的位置会错开）",
          ev("_G.APP.zoom"), True)
assert_eq("I20 ★★ 而且放大的是**下屏那页**（270° 时下屏是左页 -> 第 2 页）",
          ev("_G.APP.zoom_page"), 2)
run("_G.APP:exit_zoom()")

# 循环顺序
run("_G.APP:apply_rot(0)")
run("_G.APP:cycle_rot()")
assert_eq("I21 ★ 方向键 0 -> 90", ev("_G.APP.rot"), 90)
run("_G.APP:cycle_rot()")
assert_eq("I22 ★ 90 -> 180", ev("_G.APP.rot"), 180)
run("_G.APP:cycle_rot()")
assert_eq("I23 ★ 180 -> 270", ev("_G.APP.rot"), 270)
run("_G.APP:cycle_rot()")
assert_eq("I24 ★ 270 -> 0（四档转一圈回到原点，不会卡死在某档）",
          ev("_G.APP.rot"), 0)

# 布局常量：按钮位置必须跟着窗口尺寸走
run("_G.APP:apply_rot(0)")
assert_eq("I25 ★★ 横屏时【退出】按钮 x=924（和改动前逐像素一致，不是回归）",
          ev("_G.wid('close').x"), 924)
run("_G.APP:apply_rot(90)")
assert_eq("I26 ★★★ 竖屏时【退出】按钮跟着移到 x=668 —— 写死 1024-88-12 的话"
          "它会跑到屏幕外（「看得见按不着」的经典形态）",
          ev("_G.wid('close').x"), 668)
assert_true("I27 ★★ 而且按钮仍然完整落在屏内（竖屏只有 768 宽）",
            ev("_G.wid('close').x") + ev("_G.wid('close').w") <= 768, "")

# 方向按钮：每一屏都要够得着
assert_true("I28 ★★ 【方向】按钮在工具栏里（方向是全程生效的，"
            "不能只有阅读器里能转）", ev("_G.wid('rot') ~= nil"), True)
assert_eq("I29 ★ 副标题写着当前角度", ev("_G.wid('rot').sublabel"), "当前 90°")
run("_G.bootapp{ api_spec = {} }")
run("_G.SWAPP.mangas = {}")
run("_G.SWAPP:show_library()")
assert_true("I30 ★ 书架屏的工具栏也有【方向】", ev("_G.wid('rot') ~= nil"), True)
run("_G.APP:apply_rot(270)")
assert_eq("I31 ★ 书架屏转向后还是书架屏（重建不会把它掉回 boot）",
          ev("_G.APP.state"), "library")
assert_eq("I32 ★ 而且书架屏也跟着变竖屏了", ev("_G.APP.view.w"), 768)

# 不在阅读器里转向
run("_G.bootapp{ api_spec = {} }")
run("_G.APP:apply_rot(90)")
assert_eq("I33 ★ 启动屏转向不炸（走 boot 屏兜底）", ev("_G.APP.state"), "boot")
assert_eq("I34 ★ 而且 boot 屏也是竖屏版式", ev("_G.APP.view.w"), 768)

# 报告
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.APP:apply_rot(270)
  _G.REPI = _G.APP:report_text()
""")
assert_true("I35 ★★ 报告里写明方向（「画面歪了」只能靠这行定位是哪个档）",
            "方向     : 270°" in str(ev("_G.REPI")), str(ev("_G.REPI"))[:900])
assert_true("I36 ★ 报告里写明跨页左右各是哪页（含 0 = 这一侧留空）",
            "跨页     :" in str(ev("_G.REPI")), str(ev("_G.REPI"))[:900])




# ===========================================================================
print()
print("=" * 100)
print("★ J. 全屏模式 + 放大态缩略图（第十四轮）—— 菜单让位给画面")
print("=" * 100)

run("""
  _G.SCREENFAKE.dual = true
  -- ★★ img_spec 必须**把要看的页列进 ready**：测试用的假缓存是同步的
  --    （image(url) 直接查表），没列进去的 URL 一律返回 nil。
  --    不列的话缩略图那条分支走到的是"图还没解好"，
  --    白框根本不会生成 —— 断言于是失败在一个跟缩略图毫无关系的地方。
  --    尺寸给 1126x1600：宽的一边比两块屏都宽，1:1 时**两个方向都溢出**，
  --    这样「双向拖动」「白框比屏小」才有东西可测。
  _G.bootapp{ api_spec = {}, img_spec = {
    ready = { ['http://h/p1.png'] = 'IMG1', ['http://h/p2.png'] = 'IMG2',
              ['http://h/p3.png'] = 'IMG3' },
    w = 1126, h = 1600 } }
  _G.intoreader()
  _G.APP.page = 3
  _G.APP:apply_rot(90)          -- 用户实际就是横着拿：竖屏版式 768x1024
""")

WID = ("(function() local t={} for _,w in ipairs(_G.APP.view.widgets) do "
       "t[#t+1]=tostring(w.id) end return table.concat(t,',') end)()")


def ids():
    """当前屏上所有 widget 的 id（**按项精确比对**）。

    ★★ 绝不能拿拼起来的字符串做 `in` 判断：'prev' 是 'flip_prev' 的子串，
       'next' 是 'flip_next' 的子串，而左右两个翻页带**永远**都在。
       用子串判"工具栏按钮还在不在"，答案永远是"在"——
       全屏那条断言于是永远变红（或者反过来永远变绿），纯属自欺。
    """
    return set(k for k in str(ev(WID)).split(",") if k)


# 工具栏那几颗（back/prev/next/two/rot）——全屏时必须一颗都不在 view 里
TOOLBAR_IDS = {"back", "prev", "next", "two", "rot"}

assert_eq("J1 默认不是全屏", ev("_G.APP.immersive"), False)
assert_eq("J2 ★ 非全屏：内容区 = 1024 - 标题条 100 - 工具栏 104 = 820",
         ev("_G.APP:content_h()"), 820)
assert_eq("J3 非全屏：内容区从标题条下面（100）开始",
         ev("_G.APP:content_top()"), 100)
assert_true("J4 非全屏：标题条在（view.title 有值）",
            ev("_G.APP.view.title") is not None, ev("_G.APP.view.title"))
assert_true("J5 非全屏：工具栏按钮都在（章节/上一页/下一页/双页）",
            TOOLBAR_IDS <= ids(), sorted(ids()))
assert_true("J6 ★★ 非全屏右上角有【全屏】按钮（用户要的那个入口）",
            "full" in ids(), sorted(ids()))
assert_true("J7 非全屏没有三条杠（它只在全屏时出现）",
            "hamb" not in ids(), sorted(ids()))

run("_G.APP:toggle_immersive()")
assert_eq("J8 切进全屏", ev("_G.APP.immersive"), True)
assert_eq("J9 ★★★ 全屏后内容区吃满整块屏（820 -> 1024，多出两成高度）",
         ev("_G.APP:content_h()"), 1024)
assert_eq("J10 全屏后内容区从 0 开始（标题条那 100px 还给了画面）",
         ev("_G.APP:content_top()"), 0)
assert_true("J11 ★★ 全屏后标题条不画（view.title 置空，View:draw 就不会画它）",
            ev("_G.APP.view.title") is None, ev("_G.APP.view.title"))
assert_true("J12 ★★★ 全屏后工具栏按钮**一个都不在 view 里**"
            "（不是「加了不画」—— 那样屏底会留一排看不见却点得着的按钮，"
            "在「点哪都能翻页」的阅读器里就是误触来源）",
            ids().isdisjoint(TOOLBAR_IDS), sorted(ids()))
assert_true("J13 ★★★ 全屏后右上角挂出半透明的三条杠（唯一出口）",
            "hamb" in ids(), sorted(ids()))
HAMB = ("(function() local h for _,w in ipairs(_G.APP.view.widgets) do "
        "if w.id=='hamb' then h=w end end if not h then return 'nil' end "
        "return string.format('%.0f,%.0f,%.0f,%.0f', h.x, h.y, h.w, h.h) end)()")
_hb = [float(v) for v in str(ev(HAMB)).split(",")]
assert_true("J13b ★★ 三条杠真的落在**右上角**、而且整颗都在屏内"
            "（x 必须现算 = W - 宽 - 10；写死一个横屏的数字，"
            "竖屏时它就整颗飘到屏外 —— 变成「看得见却点不着」）",
            _hb[0] + _hb[2] <= float(ev("_G.APP:logical_w()"))
            and _hb[0] >= float(ev("_G.APP:logical_w()")) * 0.7
            and _hb[1] + _hb[3] <= 100, HAMB + " ← " + str(ev(HAMB)))
assert_true("J14 ★★ 全屏里**只有三条杠**这一颗按钮，而且就是独立的那一颗 —— "
            "退出走「三条杠 → 菜单 → 退出」两步；右上角再塞一颗【退出】，"
            "既跟三条杠挤在同一块角上，又把刚省出来的版面又占回去",
            ids() == {"flip_prev", "flip_next", "mid", "hamb"}, sorted(ids()))

run("""
  local iw, ih = 1126, 1600
  local so = math.min(768/iw, 820/ih)
  local sn = math.min(768/iw, 1024/ih)
  _G.AREA_OFF = (iw*so) * (ih*so)
  _G.AREA_ON  = (iw*sn) * (ih*sn)
""")
assert_true("J15 ★★★ 全屏让一页的实际显示面积涨约 56%"
            "（577x820 -> 720x1024；这是全屏模式存在的全部意义）",
            ev("_G.AREA_ON") > ev("_G.AREA_OFF") * 1.5,
            "%.0f -> %.0f" % (ev("_G.AREA_OFF"), ev("_G.AREA_ON")))
assert_eq("J16 ★★ 全屏后「中间那块」（点它放大/回双页）也跟着吃满整块屏",
         [ev("_G.APP.reader_mid_rect.y"), ev("_G.APP.reader_mid_rect.h")], [0, 1024])

# 三条杠 -> 菜单回来（坐标要从逻辑反推回面板，否则 rot 90 下必然点空）
run("""
  _G.panel_of = function(lx, ly)
    local rot = _G.APP.rot or 0
    if rot == 90  then return 1024 - ly, lx end
    if rot == 270 then return ly, 768 - lx end
    if rot == 180 then return 768 - lx, 1024 - ly end
    return lx, ly
  end
  local hb
  for _, w in ipairs(_G.APP.view.widgets) do if w.id == 'hamb' then hb = w end end
  -- ★ 必须**具名**装进表里：写成 `{ _G.panel_of(a, b) }` 只得到 t[1]/t[2]，
  --   而后面按 t.x / t.y 取 —— 拿到两个 nil，报错还报在 to_logical 里
  --   （"attempt to perform arithmetic on a nil value (local 'x')"），
  --   离真正的原因隔了两层，找起来很费劲。
  local px, py = _G.panel_of(hb.x + hb.w / 2, hb.y + hb.h / 2)
  _G.HBP = { x = px, y = py }
""")
run("_G.tap(_G.HBP.x, _G.HBP.y)")
assert_eq("J17 ★★★ 点右上角三条杠 -> 菜单（标题条 + 工具栏）回来",
         ev("_G.APP.immersive"), False)
assert_true("J18 ★★ 而且【全屏】和【退出】都回来了"
            "（退出确实只在菜单态可得 —— 所以三条杠必须一定点得着）",
            {"full", "close"} <= ids(), sorted(ids()))

run("""
  _G.APP:apply_rot(90)
  _G.APP.page = 3
  _G.APP:enter_zoom()
  _G.APP.pan_x, _G.APP.pan_y = 0, 0
  _G.APP:draw(_G.G)
""")
BOX = ("(function() local b=_G.APP._thumb_box if not b then return 'nil' end "
       "return string.format('%.0f,%.0f,%.0f,%.0f', b.x, b.y, b.w, b.h) end)()")
WHY = "(function() return tostring(_G.APP._thumb_why) end)()"
box0 = str(ev(BOX))
assert_true("J19 ★★★ 放大态上屏画的是**整页缩略图 + 视口白框**"
            "（1:1 时一页只露出 68%x51%，没有这张小图根本不知道自己滚到哪）",
            box0 != "nil", "%s ← %s" % (box0, ev(WHY)))
assert_true("J20 ★★★ 白框明显小于整块屏 —— 一眼看出「只看到页面的一部分」",
            float(box0.split(",")[2]) < float(ev("_G.APP:logical_w()"))
            and float(box0.split(",")[3]) < float(ev("_G.APP:logical_h()")), box0)
assert_true("J21 ★★ 缩略图用「整页 fit」倍数、放大用 1:1"
            "（所以白框才有意义：框里 = 放大后看得见的区域）",
            ev("_G.APP._thumb_box.s") < ev("_G.APP._thumb_box.sz"),
            "%s vs %s" % (ev("_G.APP._thumb_box.s"), ev("_G.APP._thumb_box.sz")))
# ★ 白框**两个方向**都要比"整页缩略图本身"明显小。
#   只断言"比屏幕小"是抓不住的：把框写成整页大小时，它照样比屏幕小。
#   而"框 = 整页"恰恰等于"你在看图的全貌"——那句话就变成假的了。
assert_true("J21b ★★★ 白框在两个方向都明显小于整页缩略图"
            "（退化成「框 == 整页」时，一眼看出只看到一部分这句就是假的）",
            ev("(function() local b=_G.APP._thumb_box "
               "return b.w < b.iw*b.s*0.9 and b.h < b.ih*b.s*0.9 end)()"),
            ev("(function() local b=_G.APP._thumb_box return string.format("
               "'框 %.0fx%.0f · 整页 %.0fx%.0f', b.w, b.h, b.iw*b.s, b.ih*b.s) "
               "end)()"))

run("_G.APP.pan_y = 260")
run("_G.APP:draw(_G.G)")
box1 = str(ev(BOX))
assert_true("J22 ★★★ 下屏往下滚 -> 白框在缩略图里也跟着往下移（像地图小窗）",
            float(box1.split(",")[1]) > float(box0.split(",")[1]),
            "%s -> %s" % (box0, box1))

run("_G.APP.immersive = true\n_G.APP:relayout()\n_G.APP:enter_zoom()")
assert_true("J23 ★ 全屏 + 放大时三条杠照样在（放大态不是全屏的例外）",
            "hamb" in ids(), sorted(ids()))
run("_G.APP.immersive = false\n_G.APP:relayout()")

# 放大态的双向拖动
run("""
  _G.APP:apply_rot(0)          -- 先把坐标换算摘掉（rot 0 时 to_logical 是恒等）
  _G.APP.page = 3
  _G.APP:enter_zoom()
  _G.APP.pan_x, _G.APP.pan_y = 0, 0
  local r = _G.APP.reader_mid_rect
  _G.APP:on_down(r.x + 40, r.y + 120, 0)
  _G.APP:on_move(r.x + 40 - 50, r.y + 120 - 80, 0)
  _G.APP:on_up(r.x + 40 - 50, r.y + 120 - 80, 0)
""")
assert_eq("J24 ★★★ 放大态拖动是**双向**的：手指往左上拖 -> 看右下"
         "（pan_x 和 pan_y 都动了；以前只有 pan_y，宽出来的那截永远看不到）",
         ev("(function() return string.format('%.0f,%.0f', _G.APP.pan_x, _G.APP.pan_y) end)()"),
         "50,80")
assert_true("J25 ★★ 拖动被夹在图内（不会越拖越远、最后拉不回来）",
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() "
               "return _G.APP.pan_x>=0 and _G.APP.pan_y>=0 "
               "and _G.APP.pan_x<=mx and _G.APP.pan_y<=my end)()"),
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() "
               "return string.format('mx=%d my=%d px=%d py=%d', mx, my, "
               "_G.APP.pan_x, _G.APP.pan_y) end)()"))

run("_G.APP.pan_x, _G.APP.pan_y = 99999, 99999\n_G.APP:clamp_zoom_pan()")
assert_true("J26 ★★ 就算 pan 被写到天上去了，夹一次就回到边界内"
            "（这就是「图飘走了、再也拖不回来」的保险）",
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() "
               "return _G.APP.pan_x==mx and _G.APP.pan_y==my end)()"),
            ev("(function() local mx,my=_G.APP:zoom_pan_limit() "
               "return string.format('%d/%d', _G.APP.pan_x, mx) end)()"))

# ★ report_text() 返回的就是**一整段文本**（内部已经 table.concat 过了），
#   外面再套一层 concat 是错的 —— 之前那版写成 table.concat(report_text(), '\n')，
#   报出来的是"invalid value (nil) at index 1 in table for 'concat'"，
#   看着像报告自己生成了坏表，其实是测试把字符串当表用了。
run("_G.REPJ = _G.APP:report_text()")
assert_true("J27 ★★ 报告里有「全屏」和「放大倍数」两行"
            "（上机出问题时，它到底以为自己在什么模式，是第一件要问的事）",
            "全屏" in str(ev("_G.REPJ")) and "放大倍数" in str(ev("_G.REPJ")),
            str(ev("_G.REPJ"))[:150])
# ★ 缩略图**正常画出来**时不该多一行（报告是给人读的，条件分支要克制）；
#   而没画成时**必须**把原因写进去 —— 否则"上屏为什么是白的"又得跑一趟实机。
assert_true("J28 ★★ 缩略图正常时不往报告里塞「缩略图」那一行（不加噪音）",
            "缩略图   :" not in str(ev("_G.REPJ")), str(ev("_G.REPJ"))[-200:])
run("""
  _G.APP._thumb_why = "缩略图未画：img=false iw=0 ih=0 url=nil"
  _G.REPJ2 = _G.APP:report_text()
""")
assert_true("J29 ★★ 但没画成时，报告里自己说得出原因"
            "（上屏空白 = 图没解好？尺寸拿不到？URL 没有？——一句就看出来）",
            "缩略图   : 缩略图未画" in str(ev("_G.REPJ2")),
            str(ev("_G.REPJ2"))[-220:])

run("_G.APP:exit_zoom()")

# ===========================================================================
print()
print("=" * 100)
print("★ K. 退出二级确认（第十五轮）：点【退出】不直接退，先问一次")
print("=" * 100)
# 用户原话：「退出增加二级确认，避免误触」。
# 为什么值得单开一段：这一条的全部价值在于"误触不会退"，而"误触"是个
# **时序**问题（按在哪、滑到哪、松在哪）—— 截图看不出来，
# 只有把整条手势序列走一遍才能证明它真的防住了。

run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
""")
assert_eq("K1 刚进来没有确认层（不会一启动就问你要不要退）",
         ev("_G.APP.confirm ~= nil"), False)
assert_eq("K2 也没在退出的路上（quit_at 是 0）", ev("_G.APP.quit_at"), 0)

run("_G.tap(960, 50)")
assert_eq("K3 ★★★ 点【退出】先弹确认层，**不当场退**（这就是二级确认）",
         ev("_G.APP.confirm ~= nil"), True)
assert_eq("K4 ★★ 而且 quit_at 还是 0 —— 真正的退出要等你再确认一次",
         ev("_G.APP.quit_at"), 0)

assert_true("K5 ★★ 弹层几何：面板横向居中、整块在屏幕内",
            ev("""(function()
              local p = _G.APP:confirm_rects()
              local W, H = _G.APP:logical_w(), _G.APP:logical_h()
              return math.abs((p.x + p.w / 2) - W / 2) <= 1
                 and p.x >= 0 and p.y >= 0
                 and p.x + p.w <= W and p.y + p.h <= H
            end)()"""),
            ev("(function() local p = _G.APP:confirm_rects() "
               "return string.format('%d,%d %dx%d (W=%d H=%d)', p.x, p.y, p.w, p.h, "
               "_G.APP:logical_w(), _G.APP:logical_h()) end)()"))

assert_true("K6 ★★ 两颗按钮都在面板内、左右不重叠，且【取消】在左、【退出】在右"
            "（位置分开才有意义：原地改文字防不住连点两下）",
            ev("""(function()
              local p, c, o = _G.APP:confirm_rects()
              local function inside(r)
                return r.x >= p.x and r.y >= p.y
                   and r.x + r.w <= p.x + p.w and r.y + r.h <= p.y + p.h
              end
              return inside(c) and inside(o) and (c.x + c.w) <= o.x
            end)()"""),
            ev("(function() local p, c, o = _G.APP:confirm_rects() "
               "return string.format('cancel=%d+%d  ok=%d+%d', c.x, c.w, o.x, o.w) end)()"))

run("""
  local p, c, o = _G.APP:confirm_rects()
  _G.CB = { x = c.x + c.w / 2, y = c.y + c.h / 2 }
  _G.OB = { x = o.x + o.w / 2, y = o.y + o.h / 2 }
  _G.tap(_G.CB.x, _G.CB.y)
""")
assert_eq("K7 ★★ 点【取消】-> 确认层收起来", ev("_G.APP.confirm ~= nil"), False)
assert_eq("K8 ★ 而且没有退出（取消就是取消，不能变成「延迟退出」）",
         ev("_G.APP.quit_at"), 0)

run("_G.tap(960, 50)")
assert_eq("K9 再点一次【退出】又把确认层叫出来", ev("_G.APP.confirm ~= nil"), True)
run("_G.tap(_G.OB.x, _G.OB.y)")
assert_true("K10 ★★★ 点确认的【退出】-> quit_at 被设上（这次才是真退）",
            ev("_G.APP.quit_at") > 0, ev("_G.APP.quit_at"))
run("_G.APP.quit_at = 0")

run("""
  _G.APP:close_confirm()
  _G.APP:ask_quit()
  _G.APP:on_down(_G.OB.x, _G.OB.y, 0)
  _G.APP:on_move(_G.OB.x, _G.OB.y - 400, 0)
  _G.APP:on_up(_G.OB.x, _G.OB.y - 400, 0)
""")
assert_eq("K11 ★★★ 在【退出】上按下、滑到别处再松手 = 反悔，不退"
         "（不然手指抖一下就退出，防误触只是换了种方式失效）",
         ev("_G.APP.quit_at"), 0)
assert_eq("K12 ★ 而且确认层还留着 —— 用户没表达任何意思，不该被当成点了取消",
         ev("_G.APP.confirm ~= nil"), True)

run("""
  _G.APP:close_confirm()
  _G.APP:ask_quit()
  _G.APP:on_down(200, 400, 0)
""")
# ★★★ 为什么查 gests 而不是查"点不动"：
#   即使实现**不**吞触碰，on_up 那一步也还是会被确认层截住 ——
#   底下那颗按钮照样不会触发，"点了没反应"这条断言于是永远是绿的。
#   那样它就守不住"吞掉整块屏"这个语义（变异探针会当场证明这一点）。
#   查"底层手势根本没开始"才是能红的断言。
assert_true("K13 ★★★ 弹层期间落点被**整块屏**吃掉：底层连手势都不该开始"
            "（只挡住两颗按钮是不够的 —— 底下的翻页区 / 退出按钮照样会收到按下，"
            "而按下的那一瞬间就可能改变状态）",
            ev("_G.APP.view.gests[0] == nil"),
            "gests[0]=%s" % ev("_G.APP.view.gests[0] ~= nil"))
run("_G.APP:on_up(200, 400, 0)")

run("""
  _G.APP:close_confirm()
  _G.APP:ask_quit()
  _G.APP:on_down(960, 50, 0)
  _G.APP:on_up(960, 50, 0)
""")
assert_eq("K13b ★★ 而且底下那颗【退出】确实点不动"
         "（不吞的话连点两下照样真退，二级确认等于白做）",
         ev("_G.APP.quit_at"), 0)
assert_eq("K14 ★ 弹层也没被顶掉", ev("_G.APP.confirm ~= nil"), True)

assert_true("K15 ★★ 弹层期间在别处拖动不会翻页、也不会滚图"
            "（这一层要吃掉**整块屏**的触摸，不只是挡着两颗按钮）",
            ev("""(function()
              local before = _G.APP.pan_y
              _G.APP:on_down(200, 400, 0)
              _G.APP:on_move(200, 300, 0)
              _G.APP:on_up(200, 300, 0)
              return _G.APP.pan_y == before and _G.APP.pan_drag[0] == nil
            end)()"""))

run("_G.APP:close_confirm()")
run("_G.APP:enter_zoom()")
run("_G.APP:ask_quit()")
assert_eq("K16 ★★ 放大态里点【退出】一样弹确认层"
         "（放大时工具栏还在，而放大恰恰是最常退出的场景之一）",
         ev("_G.APP.confirm ~= nil"), True)
run("_G.APP:close_confirm()")
run("_G.APP:exit_zoom()")

reset_calls()
run("_G.APP:ask_quit()")
run("_G.APP:draw(_G.G)")
KTS = " | ".join(str(x) for x in texts())
assert_true("K17 ★★★ 确认层真把字画到屏上了"
            "（不然用户只看到屏一暗，完全不知道在等什么）",
            "确定要退出吗" in KTS and "取消" in KTS and "退出" in KTS, KTS[:260])
run("_G.APP:close_confirm()")

run("_G.APP:apply_rot(90)")
run("_G.APP:ask_quit()")
assert_true("K18 ★★ 竖屏版式（逻辑宽只有 768）下面板照样整块在屏内"
            "（宽度写死横屏数字的话，弹层会被顶出屏外 —— 和 close_x 同款坑）",
            ev("""(function()
              local p, c, o = _G.APP:confirm_rects()
              local W = _G.APP:logical_w()
              return p.x >= 0 and p.x + p.w <= W
                 and c.x >= 0 and o.x + o.w <= W
            end)()"""),
            ev("(function() local p = _G.APP:confirm_rects() "
               "return string.format('px=%d pw=%d W=%d', p.x, p.w, _G.APP:logical_w()) end)()"))
run("_G.APP:close_confirm()")
run("_G.APP:apply_rot(0)")

# ★★★ 静态守门：不许有绕过确认层的退出入口。
#   散落的直接调用是这类功能最常见的漏洞 —— 加的时候都记得，
#   半年后新加一个按钮就忘了，而那种漏洞只在实机上暴露。
_src15 = open(src("suwayomi.lua"), encoding="utf-8").read()
_bare = [ln.strip() for ln in _src15.splitlines()
         if not ln.strip().startswith("--")
         and "self:request_quit()" in ln
         and "on_ok" not in ln]
assert_true("K19 ★★★ 全项目只有确认层里那一处调 request_quit —— "
            "没有任何绕过二级确认的退出入口",
            len(_bare) == 0, _bare)

# ===========================================================================
print()
print("=" * 100)
print("★ L. 阅读器上屏（第十五轮）：只留 服务端 / 登录 / 页码 / 章节")
print("=" * 100)
# 用户原话：「单屏幕时候，左侧显示了很多无用数据」，
# 并点名要留下这四项。
# ★ 完整诊断板在书架 / 章节 / 连接屏**原样保留** —— 那里没有漫画可看，
#   而出问题时那是用户唯一能抄屏带回来的现场。

run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.APP.two_page = false
""")
LR = "table.concat(_G.APP:upper_lines_reader(), '|')"
assert_eq("L1 ★★★ 阅读器上屏恰好 4 行（用户点名的那四项，一行不多）",
         ev("(function() return #_G.APP:upper_lines_reader() end)()"), 4)
_ls = str(ev(LR))
assert_true("L2 ★★★ 这四行正是「服务端 / 登录 / 页码 / 章节」",
            all(k in _ls for k in ("服务端", "登录", "页码", "章节")), _ls)
assert_true("L3 ★★★ 而且**没有**那些用户说「无用」的东西："
            "字体 / 屏幕 / 图片统计 / 任务进度 / 上一次错误 / 列表来源",
            not any(k in _ls for k in ("字体", "屏幕", "图片", "任务",
                                       "上一次错误", "列表")), _ls)

assert_true("L4 ★★ 但完整诊断板**没被删掉** —— 书架屏照样有字体 / 屏幕那些行"
            "（出问题时那是唯一的线索，只是不该出现在阅读器里）",
            any(k in str(ev("table.concat(_G.APP:upper_lines(), '|')"))
                for k in ("字体", "屏幕")),
            str(ev("table.concat(_G.APP:upper_lines(), '|')"))[:200])

reset_calls()
run("_G.APP:draw(_G.G)")
LTS = " | ".join(str(x) for x in texts())
assert_true("L5 ★★★ 单页态那一帧的上屏真的只画了这四行"
            "（不是「改了函数但没人调用」这种假完成）",
            "服务端" in LTS and "字体" not in LTS, LTS[:300])

run("_G.APP:goto_page(1)")
assert_true("L6 ★ 翻页后上屏的页码跟着变（不是一帧的静态快照）",
            "第 2" in str(ev(LR)), str(ev(LR)))

run("_G.APP.server = nil")
assert_true("L7 ★★ 没配地址时写的是人话，不是「服务端 nil」"
            "（抄屏回来一个 nil，等于什么都没抄到）",
            "nil" not in str(ev(LR)), str(ev(LR)))
run("_G.APP.server = 'http://192.0.2.10:4567'")

# ===========================================================================
print()
print("=" * 100)
print("★ M. 没配置时的引导屏（第十五轮）：通用包的第一屏")
print("=" * 100)
# 用户要「做成通用包发出去给大家使用」—— 那么别人第一次运行看到的就是这一屏。
# 它的标准不是"把错误说清楚"，而是"照着做就能成"。

run("""
  _G.bootapp{ api_spec = {} }
  _G.APP.server = nil
  _G.APP:start()
""")
assert_eq("M1 ★★★ 没配地址时 start() 进的是**引导屏**，不是连接屏"
         "（拿个空地址去撞只会让用户看见「连接失败」，分不清没配还是配错）",
         ev("_G.APP.state"), "setup")

reset_calls()
run("_G.APP:draw(_G.G)")
MTS = " | ".join(str(x) for x in texts())
assert_true("M2 ★★★ 引导屏上写着去改哪个文件"
            "（Ports/RGDS Suwayomi/config.txt）",
            "config.txt" in MTS and "Ports" in MTS, MTS[:300])
assert_true("M3 ★★ 还写清了怎么填（形如 server = http://主机:端口）",
            "server = http://" in MTS, MTS[:300])

assert_true("M4 ★★ 引导屏上有【重新读取】按钮"
            "（改完卡不用退出重进 —— 而反复退出重进正是最容易让人放弃的地方）",
            ev("_G.wid('reload') ~= nil"), ev("_G.wid('reload')"))

run("""
  _G.STORE = require("store")
  _G.REAL_RS = _G.STORE.resolve_server
  _G.STORE.resolve_server = function() return nil, "未配置（测试桩）" end
  _G.APP:reload_config()
""")
assert_eq("M5 ★★ 配置里还是没地址时，点【重新读取】不改状态、仍留在引导屏"
         "（不能默默跳到连接屏，那会让用户以为「读到了」）",
         ev("_G.APP.state"), "setup")

run("""
  _G.STORE.resolve_server = function() return "http://stub.local:1234", "测试桩" end
  _G.APP:reload_config()
""")
assert_eq("M6 ★★★ 读到地址后立刻带着新地址去连（不用重启应用）",
         ev("_G.APP.server"), "http://stub.local:1234")
assert_true("M7 ★ 而且网络客户端被重建了（换了地址还用旧客户端就是错的）",
            ev("_G.APP.api ~= nil"))
assert_eq("M8 ★★ 来源也跟着换成新的"
         "（不然报告里会一直写着旧文件 —— 下一个人照报告排查就被带偏了）",
         ev("_G.APP.server_src"), "测试桩")
run("_G.STORE.resolve_server = _G.REAL_RS")


# ===========================================================================
print()
print("=" * 100)
print("★ F. 报告与诊断：出事之后能带得回东西")
print("=" * 100)

run("""
  _G.bootapp{ api_spec = { mangas = { { id = 1, title = "甲" },
                                      { id = 2, title = "乙" } } } }
  _G.APP:load_library(); _G.settle()
""")
assert_true("F1 ★★ 库一加载成功就自动落一份报告（不等退出 —— 崩了就什么都没了）",
            "RGDS_Suwayomi_result.txt" in str(lua_list("_G.write_names()")),
            lua_list("_G.write_names()"))
assert_true("F2 ★ 同时落一份变体命中记录（这才是要带回的实机证据）",
            "RGDS_Suwayomi_schema.txt" in str(lua_list("_G.write_names()")),
            lua_list("_G.write_names()"))

rep = str(ev("_G.wrote('RGDS_Suwayomi_result.txt')"))
assert_true("F3 报告里有服务端地址", "192.0.2.10" in rep, rep[:200])
assert_true("F4 报告里有登录状态", "表单登录成功" in rep, rep[:300])

# ★★ 第十五轮新增的三行。为什么值得单开断言：
#   掌机上敲不了命令，**回传的报告就是唯一的现场** —— 这三行正好对应
#   "通用包发出去以后必然会有人问"的三个问题：
#     ① 我地址填了怎么不生效   -> 「配置来源」
#     ② 这一版到底有没有防误触 -> 「退出确认」
#     ③ 上屏怎么只剩几行了     -> 「上屏」
assert_true("F3b ★★★ 报告里有「配置来源」"
            "（「我明明改了 config.txt 却不生效」的答案就在这里）",
            "配置来源" in rep, rep[:300])
assert_true("F3c ★★ 而且写得出是哪个文件生效（不是含糊一句「已配置」）",
            "config.txt" in rep or "server.txt" in rep
            or "环境变量" in rep or "未配置" in rep, rep[:300])
assert_true("F3d ★★ 报告里有「退出确认」状态"
            "（防误触是个看不见的行为 —— 只有报告能留下痕迹）",
            "退出确认" in rep and "已启用" in rep, rep[:400])
assert_true("F3e ★ 报告里写清上屏此刻是四项精简还是完整诊断板"
            "（不然「上屏信息变少了」只能靠猜是精简生效还是渲染坏了）",
            "上屏" in rep, rep[:400])
assert_true("F5 报告里有库容量", "2 本" in rep, rep[:400])
assert_true("F6 报告里带上了变体命中记录", "变体命中记录" in rep, rep[-400:])
assert_true("F7 报告里有日志尾巴", "漫画库" in rep, rep[-600:])

diag = str(ev("_G.wrote('RGDS_Suwayomi_schema.txt')"))
assert_true("F8 诊断文件里有变体记录正文", "library" in diag, diag[:200])

run("_G.WROTE = {}")
assert_eq("F9 snapshot 一次写两份", ev("_G.APP:snapshot()"), True)
assert_eq("F10 确实写了两份", len(lua_list("_G.write_names()")), 2)

# 日志里带 % 不能把报告生成搞崩
run("""
  _G.APP:log("标题 100% 完成 —— %d 页")
  _G.WROTE = {}
  _G.APP:save_report()
""")
assert_true("F11 ★★ 日志里带 % 不会把报告生成搞崩",
            "100%" in str(ev("_G.wrote('RGDS_Suwayomi_result.txt')")),
            str(ev("_G.wrote('RGDS_Suwayomi_result.txt')"))[-300:])

run("""
  _G.APP.log_fn = function(s) error("日志函数自己炸了") end
  _G.APP:log("这条不能让程序挂")
""")
assert_eq("F12 ★ 注入的日志函数抛异常也不能把程序带崩"
         "（log 先落内部记录，再 pcall 外发）",
         ev("_G.APP.logs[#_G.APP.logs] == '这条不能让程序挂'"), True)

# 没提供 variant_report 的 api 也不能崩
run("""
  local bare = { login_state = "x" }
  _G.bootapp{ api = bare }
  _G.GOT_REP = _G.APP:report_text()
""")
assert_true("F13 api 没有 variant_report 时报告照生成（并写明这一点）",
            "没提供" in str(ev("_G.GOT_REP")), str(ev("_G.GOT_REP"))[-200:])


# ---------------------------------------------------------------------------
# F14~ 图片解码自检：图出不来时，报告里必须先有一句"解码这条路通不通"
#   ★★ 为什么值得在 app 层再钉一遍：实机 21:02 那轮，14 张图全失败，
#      而失败理由（"Does not exist"）看起来像网络问题，实际是 LÖVE 沙箱
#      不认绝对路径。如果当时报告里有一行"解码自检"，一眼就能分流。
# ---------------------------------------------------------------------------
run('package.preload["imagecache"] = assert(loadfile("%s"))' % src("imagecache.lua"))
run("""
  _G.bootapp{ api_spec = { mangas = { { id = 1, title = "甲" } } } }
  _G.APP.images = nil                 -- 把假件拿掉，逼它去 require 真模块
  _G.APP:image_cache()
""")
assert_eq("F14 ★★ 建图片缓存时会跑一次解码自检，并把结论记住",
          ev("_G.APP.decode_selfcheck") is not None, True)
assert_true("F15 ★★ 结论还进了日志（拿到日志就能看出解码链通不通）",
            any("解码自检" in str(x) for x in lua_list("_G.APP.logs")),
            lua_list("_G.APP.logs")[-2:])
assert_eq("F16 测试环境没有 love，自检老老实实说「跳过」，不假装通过",
          str(ev("_G.APP.decode_selfcheck")), "无 LÖVE/图像模块（跳过）")

_run_report = str(ev("_G.APP:report_text()"))
assert_true("F17 ★★ 报告里带上了「解码自检」这一行",
            "解码自检 : " in _run_report, _run_report[:600])
assert_true("F18 ★ 而且没跑过也写清楚原因（不留下一个空白让人猜）",
            "跳过" in _run_report, _run_report[:600])

run("""
  _G.APP.images.decode_route = "①字节→FileData"
  _G.GOT_REP2 = _G.APP:report_text()
""")
assert_true("F19 ★★ 真正走通的那条解码路也写进报告 —— 下次一眼看出用的是哪条",
            "解码路径 : ①字节→FileData" in str(ev("_G.GOT_REP2")),
            str(ev("_G.GOT_REP2"))[:600])


# ===========================================================================
print()
print("=" * 100)
print("★ G. 健壮性与边界")
print("=" * 100)

run("_G.bootapp{ api_spec = {} }")
run("_G.APP:load_library()")
assert_eq("G1 加载中触摸被拦（列表正在替换，点到旧行会打开上一屏的东西）",
         ev("_G.APP:on_down(500, 300, 0)"), False)
run("_G.settle()")

run("_G.APP:request_quit()")
assert_true("G2 点了退出之后不再接受触摸",
            ev("_G.APP:on_down(500, 300, 0)") == False, True)
assert_eq("G3 退出的那一刻先给一句回音（不是「点了没反应」）",
         ev("_G.APP.view:toast_count()") > 0, True)
run("_G.frames(30)")
assert_eq("G4 ★ 倒计时到了才真的退（先画一帧再退）", ev("_G.QUIT"), 1)

# 空库
run("""
  _G.bootapp{ api_spec = { mangas = {}, total = 0 } }
  _G.APP:load_library(); _G.settle()
""")
assert_eq("G5 空库也进库屏（空不是错）", ev("_G.APP.state"), "library")
assert_eq("G6 列表行数为 0", ev("_G.APP.list:rows()"), 0)
assert_true("G7 空库给出人话提示（而不是一片空白）",
            "空的" in str(ev("_G.APP.list.empty_text")), ev("_G.APP.list.empty_text"))

# 坏输入
run("_G.APP:open_manga(nil)")
assert_eq("G8 open_manga(nil) 不崩，只给个 toast", ev("_G.APP.state"), "library")
run("_G.APP:open_manga({ title = '没有 id 的' })")
assert_true("G9 没有 id 的书打不开，但给出提示",
            "id" in str(ev("_G.APP.view:current_toast().text")),
            ev("_G.APP.view:current_toast().text"))
run("_G.APP:open_chapter({ name = '没有 id 的章节' })")
assert_eq("G10 没有 id 的章节不崩", ev("_G.APP.state"), "library")

# 图片缓存 update 抛异常不能把主循环带走
run("""
  _G.bootapp{ api_spec = {}, img_spec = { boom = true } }
  _G.frames(3)
  _G.IMGOK = true
""")
assert_eq("G11 ★★ 图片缓存 update 抛异常不会把主循环带走", ev("_G.IMGOK"), True)
assert_true("G12 而且错误被记进日志（不是静默）",
            any("图片缓存" in str(x) for x in (lua_list("_G.LOGS") or [])),
            lua_list("_G.LOGS"))

# 非阅读器状态下移动不碰 pan
run("""
  _G.bootapp{ api_spec = { mangas = { { id = 1, title = "甲" } } } }
  _G.APP:load_library(); _G.settle()
  _G.APP.pan_y = 77
  _G.APP:on_down(500, 300, 0)
  _G.APP:on_move(500, 100, 0)
  _G.APP:on_up(500, 100, 0)
""")
assert_eq("G13 ★ 库屏上拖动不会动阅读器的 pan",
         ev("_G.APP.pan_y"), 77)
assert_eq("G14 库屏拖动时手指记录被清干净", ev("#_G.APP.pan_drag"), 0)

# 一次手势没收到 up（设备拔了）：on_cancel 兜底
run("""
  _G.bootapp{ api_spec = {}, api = nil }
  _G.intoreader()
  _G.APP:on_down(500, 400, 0)
  _G.APP:on_move(500, 300, 0)
  _G.APP:on_cancel()
""")
assert_eq("G15 ★★ 手势被作废时 pan_drag 清空（否则会永远停在「拖着」）",
         ev("#_G.APP.pan_drag"), 0)

# introspect 开关
run("""
  _G.bootapp{ api_spec = {}, introspect = true }
  _G.APP:load_library(); _G.settle()
""")
assert_true("G16 ★ RGDS_INTROSPECT=1 时才会去拉 schema",
            "introspect" in str(lua_list("_G.APP.api.calls")),
            lua_list("_G.APP.api.calls"))
run("_G.WROTE = {}")
run("_G.APP:dump_diagnostics()")
assert_true("G17 拉到 schema 后诊断文件里多一段摘要",
            "schema 摘要" in str(ev("_G.wrote('RGDS_Suwayomi_schema.txt')")),
            str(ev("_G.wrote('RGDS_Suwayomi_schema.txt')"))[:200])

run("""
  _G.bootapp{ api_spec = {}, introspect = false }
  _G.APP:load_library(); _G.settle()
""")
assert_eq("G18 ★ 显式 introspect=false 时**不**拉 schema"
         "（or 短路写错的话这里会变成看环境变量）",
         ev('_G.APP.api.calls[2]'), "library")

# 内省失败不影响看书
run("""
  _G.bootapp{ api_spec = { introspect_err = "内省被禁用",
    mangas = { { id = 1, title = "甲" } } }, introspect = true }
  _G.APP:load_library(); _G.settle()
""")
assert_eq("G19 内省失败照样进库屏（内省只是加分项）", ev("_G.APP.state"), "library")
assert_eq("G20 但 schema 没留下来", ev("_G.APP.schema"), None)


# ===========================================================================
print()
print("=" * 100)
print("★ R. 主线程不许被请求冻住（第二十二轮）：实机的「卡」与「卡死」")
print("=" * 100)
# 用户原话：
#   「一种是彩图很大的，加载时候感觉加载几页会卡。」
#   「一种是需要服务端调用，整个界面会卡死，等很久才能退出」
#
# 改造前：socket.http 是**阻塞**的，请求就在 update() 里同步跑完。
#   LÖVE 是单线程 + 单循环 —— 请求期间一帧都不画、一次触摸都不处理。
#   用户看到的就是「画面冻住」和「点了退出没反应、要等很久」。
# 改造后：请求交给后台线程，主线程只挂起一下（coroutine.yield）。
#   ★ 这一段的断言全部围绕「**挂起期间界面还是活的**」。
#   把 _pump_task 改回同步（mutate_suwayomi.py 里就有这个变异），R 段会红。
#
# ★★ 这里刻意不碰真线程：用一个"只接单、由测试手动投递结果"的假后端。
#    要验的是「主线程有没有被挡住」，不是「线程能不能跑」——
#    后者归 test_net_async.py 的 P 段。

run(r"""
  _G.mkback = function(spec)
    spec = spec or {}
    local b = {
      state = spec.state or "ok",
      why   = spec.why or "ok",
      subs  = {}, q = {}, polls = 0, recv = 0, stopped = false,
    }
    function b:probe()
      if self.state == "ok" then return true, "ok" end
      return false, self.why
    end
    function b:why() return self.why end
    function b:available() return self.state == "ok" end
    function b:submit(s)
      if self.state ~= "ok" then return nil end
      if self.stopped then return nil end
      self.subs[#self.subs + 1] = s
      return #self.subs
    end
    function b:take(id)
      local r = self.q[id]
      if r == nil then return nil end
      self.q[id] = nil
      self.recv = self.recv + 1
      return r
    end
    function b:deliver(id, r) self.q[id] = r end
    function b:poll() self.polls = self.polls + 1; return 0 end
    function b:stats() return { workers = 3, sent = #self.subs, recv = self.recv } end
    function b:stop() self.stopped = true end
    return b
  end
""")

run(r"""
  _G.BACK = _G.mkback{}
  _G.bootapp{ api_spec = {}, async = _G.BACK }
  _G.APP:net_async()
  _G.intoreader()
""")
assert_eq("R1 注入的后端被自检过一次，结论写进报告", ev("_G.APP.async_why"), "通过")
assert_eq("R2 ★★ 而且真的接到了 net 模块上 —— api 那条调用链就靠这一根线",
         ev('require("net").async_backend() == _G.BACK'), True)
assert_eq("R3 自检通过的后端才被判为可用", ev("_G.BACK:available()"), True)

run(r"""
  _G.RGOT = nil
  _G.APP:run_task{
    steps = { { label = "问服务端", run = function()
      local ok, st, body = require("net").get("http://h/api/graphql", 30)
      return { ok = ok, status = st, body = body }
    end } },
    on_done = function(app, r) _G.RGOT = r[1] end,
  }
""")
run("_G.frames(1)")
assert_eq("R4 ★ 第一帧只画标签，还没发请求（一步一帧的老规矩没被破坏）",
         ev("#_G.BACK.subs"), 0)
run("_G.frames(1)")
assert_eq("R5 ★★ 第二帧才提交 —— 而且是**提交给后台**，不是在主线程里跑",
         ev("#_G.BACK.subs"), 1)
assert_eq("R6 提交的就是这个 URL",
         ev("_G.BACK.subs[1].url"), "http://h/api/graphql")
assert_eq("R7 ★ 超时也带下去了（不然后台用的是 socket 的默认值）",
         ev("_G.BACK.subs[1].timeout"), 30)
assert_eq("R8 ★★ 此刻任务挂在协程上等结果（不是跑完了，也不是在同步阻塞）",
         ev("_G.APP.task.co_net"), 1)
assert_eq("R9 结果还没回来，on_done 当然没跑", ev("_G.RGOT"), None)

# ---------------------------------------------------------------- 核心断言
run("_G.tap(960, 50)")
assert_eq("R10 ★★★ 请求还在后台飞的时候点【退出】—— **立刻**弹出确认层"
         "（改造前这一步要等整个请求超时；实机就是「等很久才能退出」）",
         ev("_G.APP.confirm ~= nil"), True)
assert_eq("R11 而且还没有真退（二级确认照旧，不因为加载中就绕过）",
         ev("_G.APP.quit_at"), 0)

run(r"""
  local p, c, o = _G.APP:confirm_rects()
  _G.tap(o.x + o.w / 2, o.y + o.h / 2)
""")
assert_true("R12 ★★★ 而且当场就能确认退出 —— "
            "加载态不许把退出这条路堵死（那样用户只能长按电源键）",
            ev("_G.APP.quit_at") > 0, ev("_G.APP.quit_at"))
run("_G.APP.quit_at = 0; _G.APP:close_confirm()")

# 挂起期间界面一直在动
run("_G.frames(90)")
assert_true("R13 ★★ 界面一直在走：等了 1.5 秒，程序时间也走了 1.5 秒（没有冻结）",
            ev("_G.APP.t") > 1.4, ev("_G.APP.t"))
reset_calls()
run("_G.APP:draw(_G.G)")
RTS = texts()
assert_true("R14 ★★★ 加载遮罩上那句「已等待 N 秒」真的在**走数** —— "
            "用户分不清「在加载」和「死了」，秒数在动就是还活着"
            "（原来它永远写 0.0：任务泵每帧都 set_busy，把 busy_since 一路重置）",
            any(t.startswith("已等待") and "0.0" not in t for t in RTS), RTS)
assert_eq("R15 ★★ 挂了 90 帧也只提交过 1 次（不会每帧重发同一个请求）",
         ev("#_G.BACK.subs"), 1)

# 结果投回来 -> 接着往下走
run(r"""
  _G.BACK:deliver(1, { ok = true, status = 200, body = "PONG", headers = {} })
  _G.frames(3)
""")
assert_true("R16 ★★★ 结果投回来之后协程接着往下走，步骤拿到了完整的返回值",
            ev("_G.RGOT ~= nil"), ev("_G.RGOT"))
assert_eq("R17 ★★ 形态与同步路径一致（ok / status / body 三个位置都对得上）"
         "—— api 层一行不改就是靠这个",
         (ev("_G.RGOT.ok"), ev("_G.RGOT.status"), ev("_G.RGOT.body")),
         (True, 200, "PONG"))
assert_eq("R18 结果只被取走一次（不会重复消费）", ev("_G.BACK.recv"), 1)
assert_eq("R19 任务收尾了", ev("_G.APP.task"), None)

# ------------------------------------------------------- 反面对照：可用性兜底
run(r"""
  _G.BACK2 = _G.mkback{ state = "fail", why = "这份构建没有 love.thread" }
  _G.bootapp{ api_spec = {}, async = _G.BACK2 }
  _G.APP:net_async()
  _G.intoreader()
  _G.SYNCGOT = nil
  _G.APP:run_task{
    steps = { { label = "问服务端", run = function()
      local ok, st, body = require("net").get("http://h/x")
      return { ok = ok, status = st, body = body }
    end } },
    on_done = function(app, r) _G.SYNCGOT = r[1] end,
  }
  _G.settle(20)
""")
assert_eq("R20 ★★ 后端自检没过 -> 一个请求都不提交给后台（不假装异步）",
         ev("#_G.BACK2.subs"), 0)
assert_eq("R21 ★★★ 而任务照样跑完了 —— 这就是「宁可慢，不可废」："
         "异步没生效，最坏也只是退回改造前的行为",
         ev("_G.SYNCGOT ~= nil"), True)

run("_G.APP:really_quit()")
assert_eq("R22 ★ 真退出时通知后台收工（不留线程在后面跑）",
         ev("_G.BACK2.stopped"), True)

# ------------------------------------------------------------ 结构守门
import re as _re
_src22 = open(src("suwayomi.lua"), encoding="utf-8").read()
_m = _re.search(r"function App:update\(dt\).*?\nend\n", _src22, _re.S)
_ubody = _m.group(0) if _m else ""
# ★ 判据要盯**代码**，不是注释 —— 上面那段注释里就写着 _pump_task 四个字，
#   用 "_pump_task" 去找会先命中注释，于是"先收后推进"这条断言永远红（或永远绿）。
assert_true("R23 ★★ update 里「先收后台回件、再推进任务」的顺序没被写反"
            "（写反的话每份结果都要白搭一整帧的等待）",
            bool(_ubody) and ("back.poll" in _ubody)
            and _ubody.index("back.poll") < _ubody.index("self._pump_task"),
            "poll@%s pump@%s" % (_ubody.find("back.poll"),
                                 _ubody.find("self._pump_task")))
assert_true("R24 ★★★ 任务泵确实是「协程 + 每帧收一次结果」写的 —— "
            "把它改回同步，实机那个「卡死」立刻回来",
            "coroutine.create" in _src22 and "t.co_net" in _src22
            and "_take_async" in _src22, "")
assert_true("R25 ★★ 【退出】标了 always（加载态也收得到触摸）—— "
            "少了它，上面 R10/R12 那两条就只是一句空话",
            'id = "close"' in _src22 and "always = true" in _src22, "")

# ------------------------------------------------ 真 api 也走后台（实证）
# 前面 R4~R19 用的是 net.get，是"最小复现"。但用户报的那句是
# 「需要服务端调用」—— 真正要证明的是 **api.lua 那条链**也能挂起：
#   api 的变体阶梯 / 六次重试 / 401 早停 / sleep 退避，一行都不用改，
#   只是从"冻结主循环"变成"挂起等结果"。
# ★ 这里故意用**真的 api.new**，只把传输换成假后端。
run(r"""
  _G.BACK3 = _G.mkback{}
  _G.bootapp{ api_spec = {}, async = _G.BACK3 }
  _G.APP:net_async()
  _G.APP.api = require("api").new{ base = "http://h", log = function() end }
  _G.APP:load_library()
""")
run("_G.frames(4)")
assert_true("R27 ★★★ 真 api 的请求也交给了后台 —— 这就是「api.lua 一行不改」的实证",
            ev("#_G.BACK3.subs") >= 1, ev("#_G.BACK3.subs"))
assert_true("R28 ★★ 而且任务确实挂在协程上（api 的调用链上没有 pcall 把 yield 挡住）",
            ev("_G.APP.task ~= nil and _G.APP.task.co_net ~= nil"),
            "co_net=%s" % ev("_G.APP.task and _G.APP.task.co_net"))
assert_true("R29 ★★ 提交的 URL 是 api 自己拼出来的（前缀就是 base，没被改道）",
            str(ev("_G.BACK3.subs[1].url") or "").startswith("http://h"),
            ev("_G.BACK3.subs[1].url"))
# ★ 4 帧里只该提交 1 次：结果没回来，任务泵不该往前跑，更不该重发。
assert_eq("R29b ★★ 挂起期间 api 也不会重复提交（等结果时它是在挂起，不是在轮询）",
         ev("#_G.BACK3.subs"), 1)

# ★★ 收尾：把 net 上的后端摘掉 —— net 的 async_backend 是**模块级**的，
#    不摘的话它会活到下一个测试（这段的假后端不该影响任何别的段）。
run('require("net").set_async(nil)')
assert_eq("R26 收尾：把 net 上的后端摘干净（后面的段不该被这段的假后端影响）",
         ev('require("net").async_backend()'), None)

# ===========================================================================
print()
print("=" * 100)
print("S 段（第二十三轮）：取图片列表的**总预算** —— 「四次尝试、触摸锁死」的正解")
print("=" * 100)
print()
print("实机证据（2026-09-21 日志 + 直接压测服务端）：")
print("  服务端取图片列表时会**等上游 30 秒超时**才回（实测 page4 500/30.02s、")
print("  page6 500/30.01s，源站 manwari.cc），而 13 章里 12 章的 pageCount = -1")
print("  -> 服务端回「0 页」-> 我们判成 retryable=true（值得再等）")
print("  -> 4 次 x 30 秒 = **120 秒不动的画面**。")
print("  用户原话：「正在取…的图片列表这里有四次尝试，尝试期间无法强制退出，")
print("            触摸页面锁死」。")

# ---------------------------------------------------------------- 慢 -> 收手
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 21 } },
    pages_zero_forever = true,
    pages_slow = 30,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  -- ★ chapters 是 open_manga 之后才有的 —— 少了这一步，
  --   `_G.APP.chapters[1]` 就是 "attempt to index a nil value"
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("S1 ★★★ 服务端每次都慢（等满上游超时）+ 回 0 页 -> **只问了一次**就收手"
          "（改造前是 4 次 x 30 秒 = 120 秒不动的画面）",
          ev("_G.APP.api.page_try"), 1)
assert_eq("S2 ★★ 而且没有进阅读器（0 页就是 0 页，不许拿空列表糊弄用户）",
          ev("_G.APP.state"), "fault")
assert_true("S3 ★★★ 错误屏必须说清是**服务器去上游要数据超时**，并给出用户立刻能做的那一步"
            "（在 Suwayomi 里先把这本下载到服务器）—— 原来只报一句「拿不到图片列表」，"
            "用户除了反复点重试没别的路，而那个情形重试一百次也不会好",
            "上游" in str(ev("_G.APP.last_error")) and
            "下载" in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:110])
assert_eq("S4 ★★ 第一次带下去的超时就是整个预算（20 秒），不是 api 默认的 30 秒",
          ev("_G.APP.api.page_timeouts[1]"), 20)

# ---------------------------------------------------------------- 快 -> 照跑
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 21 } },
    pages_zero_forever = true,
    pages_slow = 0.05,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  -- ★ chapters 是 open_manga 之后才有的 —— 少了这一步，
  --   `_G.APP.chapters[1]` 就是 "attempt to index a nil value"
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("S5 ★★★ 服务端「很快回 0 页」（后台真在抓）时，4 次尝试**照样跑完** —— "
          "预算只砍「慢」，不砍「等」（这正是原来那个设计里对的部分）",
          ev("_G.APP.api.page_try"), 4)
assert_true("S6 ★★ 而且这种情形**不许**报「上游超时」（两种失败必须分开说）",
            "上游" not in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:90])

# ---------------------------------------------------------------- 正常路径
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 3 } },
    pages = { "http://h/a1.png", "http://h/a2.png", "http://h/a3.png" },
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  -- ★ chapters 是 open_manga 之后才有的 —— 少了这一步，
  --   `_G.APP.chapters[1]` 就是 "attempt to index a nil value"
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("S7 ★★ 第 1 次就有图 -> 只问了一次、直接进阅读器（预算不许拖慢正常路径）",
          ev("_G.APP.api.page_try"), 1)
assert_eq("S8 ★ 进了阅读器", ev("_G.APP.state"), "reader")
assert_eq("S9 ★ 图列表装上了", ev("#_G.APP.pages"), 3)

# ---------------------------------------------------------------- 判据是耗时
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_zero_forever = true,
    pages_slow = 60,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  -- ★ chapters 是 open_manga 之后才有的 —— 少了这一步，
  --   `_G.APP.chapters[1]` 就是 "attempt to index a nil value"
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("S10 ★★★ 收手靠的是**耗时**不是帧数：时钟一次就推了 60 秒（远超 20 秒预算），"
          "所以只跑 1 次 —— 拿帧数当判据的实现这里会跑满 4 次",
          ev("_G.APP.api.page_try"), 1)

# ---------------------------------------------------------------- 不是终审
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 3 } },
    pages_zero_forever = true,
    pages_slow = 30,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  -- ★ chapters 是 open_manga 之后才有的 —— 少了这一步，
  --   `_G.APP.chapters[1]` 就是 "attempt to index a nil value"
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
  _G.FIRST_TRY = _G.APP.api.page_try
  -- 服务端缓过来了：把"慢"和"永远 0 页"都撤掉，再从出错屏点【重试】
  _G.APP.api.spec_pages = nil
  _G.BACKAPI = _G.APP.api
""")
assert_eq("S11a 先确认第一次是收手的（1 次）", ev("_G.FIRST_TRY"), 1)
run("""
  -- 直接换一个"这次会成功"的 api 再重试：证明预算用尽**不是终审**，
  -- 用户点【重试】这条路必须留着（否则掌机上只能长按电源键）
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1, pageCount = 3 } },
    pages = { "http://h/a1.png" },
  }, img_spec = { ready = {} } }
  _G.APP:open_chapter({ id = 101, name = "第 1 话", chapterNumber = 1 }, true)
  _G.settle()
""")
assert_eq("S11 ★★ 换一个正常的服务端再开同一章 -> 进阅读器（预算用尽不是终审）",
          ev("_G.APP.state"), "reader")

# ------------------------------------------------- 对症的处置（第二十三轮）
# ★ 卡上日志铁证：服务端把原因**原文**塞在 GraphQL 的 message 里
#   （「請在插鍵設定中登入。」）。既然原因已知，就该给出**对症**的那一步。
#   不分类的话，用户对这两种失败只能做同一件没用的事：反复点重试。
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_err = "GraphQL 错误：Exception while fetching data : 請在插鍵設定中登入。",
    pages_kind = "source_login",
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_true("S12 ★★★ 服务端说「源没登录」时，错误屏要说清**去 WebUI 登录这个源**"
            "（而不是让用户去下载 —— 下载同样要登录）",
            "登录" in str(ev("_G.APP.last_error")) and
            "扩展" in str(ev("_G.APP.last_error")) and
            "下载" not in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:110])
assert_eq("S12a ★ 而且源没登录是**确定性**失败 -> 一次就收手，不把 4 次尝试跑完",
          ev("_G.APP.api.page_try"), 1)

run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_err = "GraphQL 错误：Exception while fetching data : timeout",
    pages_kind = "upstream_timeout",
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_true("S13 ★★★ 服务端说「上游超时」时，错误屏要说清**在 WebUI 里先下载**"
            "（和 S12 是两种不同的处置，混成一句就等于没说）",
            "下载" in str(ev("_G.APP.last_error")) and
            "登录" not in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:110])

# ===========================================================================
print()
print("=" * 100)
print("U. 加载态【取消】：服务端卡住时用户能自己出来（第二十四轮）")
print("=" * 100)
# ★ 用户原话：「当服务端下载卡主，客户端应该能主动退出下载查询界面」。
#   这条诉求在改造前**根本无解**：加载态拦掉所有触摸，唯一标了 always 的
#   【退出】又被全屏遮罩盖住（看不见 = 点不到），而且【退出】是退程序、
#   不是取消等待 —— 没有任何入口能中止"正在取图片列表"。

run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_zero_forever = true,
    pages_slow = 30,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1])
""")
assert_true("U1 ★★★ 取图片列表进行中：任务在、遮罩在（说明真的在等）",
            ev("_G.APP.task ~= nil") and ev("_G.APP.view:is_busy()"), "")
assert_true("U2 ★★★ 而且遮罩上有【取消】—— 这就是「服务端卡住时用户能自己出来」的那条路",
            ev("_G.APP.view.busy_cancel ~= nil"), "")
assert_eq("U3 文案说明了「不等了」",
          ev("_G.APP.view.busy_cancel.label"), "取消（不等了）")

run("""
  local r = _G.APP.view:busy_cancel_rect()
  _G.UCX, _G.UCY = r.x + r.w / 2, r.y + r.h / 2
  _G.APP:on_down(_G.UCX, _G.UCY, 0)
  _G.U_HELD = _G.APP.task ~= nil      -- 按下时还不该取消
  _G.APP:on_up(_G.UCX, _G.UCY, 0)
""")
assert_true("U4 ★★★ 按下取消按钮时不立刻取消（防手指划过就算）", ev("_G.U_HELD"), "")
assert_true("U5 ★★★ 松手才取消：任务被摘掉、遮罩消失",
            ev("_G.APP.task == nil") and not ev("_G.APP.view:is_busy()"), "")
assert_true("U6 ★★★ 而且真的没进阅读器（取消就是取消，不是「就快好了再等等」）",
            ev("_G.APP.state") != "reader", ev("_G.APP.state"))
assert_true("U7 有回音：toast 说清已经取消（否则用户不知道生效没有）",
            "取消" in str(ev("_G.APP.view:current_toast().text")),
            ev("_G.APP.view:current_toast().text"))

run("""
  _G.UTRY = _G.APP.api.page_try
  for _ = 1, 90 do _G.APP:update(1/60) end
""")
assert_eq("U8 ★★★ 取消之后任务泵不再推进（不会过一会儿又自己进阅读器）",
          ev("_G.APP.api.page_try"), ev("_G.UTRY"))
assert_true("U9 时钟再怎么走也不会出现阅读器",
            ev("_G.APP.state") != "reader", ev("_G.APP.state"))

# ---- 划出按钮不触发 ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_zero_forever = true, pages_slow = 30,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1])
  local r = _G.APP.view:busy_cancel_rect()
  _G.APP:on_down(r.x + r.w / 2, r.y + r.h / 2, 0)
  _G.APP:on_up(r.x - 30, r.y - 30, 0)      -- 松手时已经在按钮外
""")
assert_true("U10 ★★ 松手时手指已划出按钮 -> 不取消（与普通按钮一致）",
            ev("_G.APP.task ~= nil"), "")

# ---- 没声明 on_cancel 的任务不给按钮 ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
  }, img_spec = { ready = {} } }
  _G.APP:run_task{ name = "no_cancel", steps = {
    { label = "不该被打断", run = function(app) return { ok = true } end },
  } }
""")
assert_true("U11 ★★ 没声明 on_cancel 的任务，遮罩上不给取消按钮（白名单，不是所有加载都该被打断）",
            ev("_G.APP.view.busy_cancel == nil"), "")

# ---- 同步分支：async = false ----
run("""
  _G.bootapp{ async = false,      -- ★ 明确禁用异步 -> net 会走同步（阻塞主线程）
    api_spec = {
      mangas = { { id = 11, title = "漫画甲" } },
      chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
      pages_zero_forever = true,
      pages_slow = 0.05,
    }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("U12 ★★★ 异步不可用时只试 **1** 次 —— 同步请求阻塞在 C 调用里、连取消都点不动，"
          "重试就是纯堆积卡顿（原来会把 4 次跑完）",
          ev("_G.APP.api.page_try"), 1)
assert_true("U13 ★★★ 同步兜底的单次超时被压到 6 秒（不是 20 秒）"
            "—— 中断不了的等待，只能自己压短",
            ev("(function() local t = _G.APP.api.page_timeouts[1] "
               "return t ~= nil and t <= 6 end)()"),
            ev("_G.APP.api.page_timeouts[1]"))
assert_true("U14 ★★★ 同步分支的失败文案必须说「太慢/上游超时」，"
            "**不许**说「图片可能还在后台抓取」（同步模式根本没在等后台，"
            "那句话会让用户继续干等）",
            "秒" in str(ev("_G.APP.last_error"))
            and "后台抓取" not in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:100])
assert_true("U15 ★★ 而且文案里的预算写的是 6 秒（不能报 20 秒骗人）",
            "预算 6 秒" in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:100])

# ---- 异步可用时仍然是 4 次 + 20 秒预算（对照，防止"压短"压过头） ----
run("""
  _G.bootapp{ api_spec = {
    mangas = { { id = 11, title = "漫画甲" } },
    chapters = { { id = 101, name = "第 1 话", chapterNumber = 1 } },
    pages_zero_forever = true,
    pages_slow = 0.05,
  }, img_spec = { ready = {} } }
  _G.APP:load_library(); _G.settle()
  _G.APP:open_manga(_G.APP.mangas[1]); _G.settle()
  _G.APP:open_chapter(_G.APP.chapters[1]); _G.settle()
""")
assert_eq("U16 ★★ 对照：异步可用时仍然是 4 次尝试（预算只砍「慢」，不砍「等」）",
          ev("_G.APP.api.page_try"), 4)
assert_true("U17 ★★ 而且单次超时给的是 20 秒预算（不是被同步那 6 秒带着一起缩了）",
            ev("(function() local t = _G.APP.api.page_timeouts[1] "
               "return t ~= nil and t > 6 end)()"),
            ev("_G.APP.api.page_timeouts[1]"))



# ===========================================================================
print()
print("=" * 100)
print("V. ★★★ 第二十六轮：任务泵里的 GC 步进 + 磁盘上限接线")
print("=" * 100)

run("""
_G.GCF = { n = 0, what = {} }
_G.mkgc = function(extra)
  local o = {
    server = "http://192.168.1.100:4567",
    gc_fn  = function(w)
               _G.GCF.n = _G.GCF.n + 1
               _G.GCF.what[#_G.GCF.what + 1] = tostring(w)
               return 0
             end,
  }
  for k, v in pairs(extra or {}) do o[k] = v end
  return _G.mkapp(o)
end
""")

# -------- 节流：60 帧一次，不是每帧 ---------------------------------------
run("_G.GCF = { n = 0, what = {} }; _G.mkgc({})")
assert_eq("V1 ★★★ 默认每 60 帧让 GC 走一步（≈ 每秒一次，不是每帧）",
          ev("_G.APP.gc_interval"), 60)
run("_G.frames(59)")
assert_eq("V2 ★★★ 59 帧还不调 —— 每帧都 GC 才是真的掉帧", ev("_G.GCF.n"), 0)
run("_G.frames(1)")
assert_eq("V3 ★★★ 第 60 帧调一次", ev("_G.GCF.n"), 1)
run("_G.frames(120)")
assert_eq("V4 ★★ 满 180 帧 -> 3 次（节流是持续的，不是「调一次就没了」）",
          ev("_G.GCF.n"), 3)
assert_eq("V5 ★★★ 用的是 step，不是 collect —— 后者是全停顿，掌机上就是一次可感的卡顿",
          lua_list("_G.GCF.what"), ["step", "step", "step"])
assert_true("V6 ★★ 步数也记账（报告与诊断要看得到）", ev("_G.APP.gc_steps") >= 3,
            ev("_G.APP.gc_steps"))

run("_G.GCF = { n = 0, what = {} }; _G.mkgc{ gc_interval = 0 }")
run("_G.frames(300)")
assert_eq("V7 ★★ gc_interval = 0 能关掉（离线测试要确定性；将来想省电也能关）",
          ev("_G.GCF.n"), 0)

# -------- GC 抛异常不许把主循环带走 ---------------------------------------
run("""
_G.GCF = { n = 0 }
_G.mkgc{ gc_fn = function() _G.GCF.n = _G.GCF.n + 1; error("替身：GC 炸了") end }
""")
run("_G.frames(60)")
assert_eq("V8 ★★ GC 本体抛异常也不许把主循环带走（还内存这件事永远不该弄崩应用）",
          (ev("_G.GCF.n"), ev("_G.APP.gc_steps")), (1, 1))

# -------- 磁盘上限与内存上限的接线 ---------------------------------------
run("_G.mkgc({})")
run("_G.APP.images = nil")            # 把假件拿掉，逼它去 require 真模块
run("_G.IGN = _G.APP:image_cache()")
assert_true("V9 ★★★ 应用层把 512 MB 的磁盘上限交给 imagecache（不传 = 永远不清）",
            ev("_G.APP.images ~= nil and _G.APP.images.disk_max == 512 * 1024 * 1024"),
            "disk_max = " + str(ev("tostring(_G.APP.images and _G.APP.images.disk_max)")))
assert_true("V10 ★★ 目录是 <root>/cache（store.root() 没配时退到 /tmp）",
            str(ev("_G.APP.images.dir")).endswith("/cache"),
            ev("_G.APP.images.dir"))
assert_eq("V11 ★★ 内存上限仍是 96 MB（这一轮没动它）",
          ev("_G.APP.images.max_bytes"), 96 * 1024 * 1024)
assert_eq("V12 ★★ 每帧解码仍是 1 张（这一轮没动它）", ev("_G.APP.images.budget"), 1)
assert_eq("V13 ★★ 列目录用的是真实现（不是被替换掉的空壳）",
          ev("type(_G.APP.images.list_dir)"), "function")

# -------- 报告里的两行 ----------------------------------------------------
run("""
local a = _G.mkapp({})
a.images = { stats = function() return {
  hits = 11, decoded = 22, failed = 0, memory = 3,
  bytes = 12 * 1048576, max_bytes = 96 * 1048576, released = 7,
  disk_files = 41, disk_bytes = 300 * 1048576, disk_max = 512 * 1048576,
  disk_removed = 9, disk_pruned = true,
} end }
_G.REP = a:report_text()
""")
REP = str(ev("_G.REP"))
assert_true("V14 ★★★ 报告里有「图片内存」一行：字节 / 上限 / 释放了几张"
            "（内存上限到底有没有在干活，就看这一行）",
            "图片内存" in REP and "12.0 MB" in REP and "96 MB" in REP
            and "显式释放 7 张" in REP,
            [x for x in REP.split("\n") if "图片内存" in x])
assert_true("V15 ★★★ 报告里有「图片磁盘」一行：cache/ 多大、上限多少、清过几个",
            "图片磁盘" in REP and "41 个" in REP and "300.0 MB" in REP
            and "已清 9 个" in REP,
            [x for x in REP.split("\n") if "图片磁盘" in x])

run("""
local a = _G.mkapp({})
a.images = { stats = function() return {
  hits = 0, decoded = 0, failed = 0, memory = 0, bytes = 0, max_bytes = 96 * 1048576,
  released = 0, disk_files = 0, disk_bytes = 0, disk_max = 512 * 1048576,
  disk_removed = 0, disk_pruned = false,
} end }
_G.REP2 = a:report_text()
""")
assert_true("V16 ★★★ 还没清过时报告明说「本会话还没清过」——"
            "免得把 0 个误读成「本来就没有缓存」",
            "本会话还没清过" in str(ev("_G.REP2")),
            [x for x in str(ev("_G.REP2")).split("\n") if "图片磁盘" in x])

# -------- 老夹具（没有新字段的 stats）不许崩 ------------------------------
run("""
local a = _G.mkapp({})
a.images = { stats = function() return { hits = 1, decoded = 2, failed = 0,
                                         memory = 3 } end }
_G.REP3 = a:report_text()
""")
assert_true("V17 ★★ 老式 stats（没有新字段）也不许崩 —— 报告要能降级成 0",
            "图片磁盘" in str(ev("_G.REP3")) and "0 个" in str(ev("_G.REP3")),
            [x for x in str(ev("_G.REP3")).split("\n") if "图片磁盘" in x])


# ===========================================================================
print()
print("=" * 100)
print("X 段（第二十八轮 · 方案 E）：每帧白干活清零 + update 异常可见 + 退出兜底")
print("=" * 100)

# X1 ★★★ 退出兜底：widget 的 update 抛异常也挡不住【退出】收尾。
#    旧代码退出检查排在 view:update **之后** —— 异常一抛，检查永远轮不到，
#    实测 love.event.quit 30 帧里调 0 次，用户只能长按电源键（第二十八轮 P0）。
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()
  _G.SWAPP.view:add({ id = "boom", update = function() error("widget update 炸") end })
  _G.SWAPP:request_quit()
  _G.frames(30)
""")
assert_true("X1 ★★★ widget update 抛异常也挡不住【退出】收尾（退出永远可达）",
            (ev("_G.QUIT") or 0) >= 1,
            "love.event.quit 被调 %s 次" % ev("_G.QUIT"))

# X2/X3 ★★ 异常不是零痕迹：日志 + last_error 都看得见（不是静默吞掉）
assert_true("X2 ★★ widget update 的异常进了日志（不是静默）",
            any("view" in str(x) and "抛异常" in str(x)
                for x in (lua_list("_G.LOGS") or [])), lua_list("_G.LOGS"))
assert_true("X3 ★★ 而且挂到 last_error —— 上屏信息板 / 退出报告都显示它",
            "widget update 炸" in str(ev("_G.APP.last_error")),
            str(ev("_G.APP.last_error"))[:90])

# X4/X5 ★★ draw 是纯读：连画 30 帧不发一个 request / prefer。
#    旧代码 draw 每帧 5 处 want_page —— 图明明在内存里还每帧 request，
#    诊断数「命中」被灌成帧数（静止 300 帧涨 300）。
run("""
  _G.bootapp{ api_spec = {}, img_spec = { ready = { ["http://h/p1.png"] = { fake = 1 } } } }
  _G.intoreader()
  _G.IM = _G.SWAPP.images
  _G.IM.reqs = {}
  _G.IM.prefs = {}
  for _ = 1, 30 do _G.SWAPP:draw(_G.G) end
""")
assert_eq("X4 ★★ draw 纯读：连画 30 帧 request 一次都不发（记账不灌水）",
          ev("#_G.IM.reqs"), 0)
assert_eq("X5 ★★ draw 纯读：prefer 也一次不发", ev("#_G.IM.prefs"), 0)

# X6 ★★ 缺图的页会被 update 自动补进队列（负缓存后自动再试的责任搬了家，
#    行为保留 —— 只是不再由 draw 每帧来发）。
run("""
  _G.bootapp{ api_spec = {} }
  _G.intoreader()                 -- 一张图都没有（缺图）
  _G.IM2 = _G.SWAPP.images
  _G.IM2.reqs = {}
  _G.frames(2)
""")
assert_true("X6 ★★ 缺图的页由 _ensure_wanted 自动补排队（draw 不发，update 在管）",
            ev('_G.IM2:count("http://h/p1.png")') >= 1,
            "reqs=%s" % ev("#_G.IM2.reqs"))

# X7 ★★ 图已经在内存里时，update 也不再反复 request —— 这就是「命中」
#    不再被每帧灌水的另一半（另一半是 X4 的 draw 纯读）。
run("""
  _G.bootapp{ api_spec = {}, img_spec = { ready = {
    ["http://h/p1.png"] = { fake = 1 }, ["http://h/p2.png"] = { fake = 2 },
    ["http://h/p3.png"] = { fake = 3 } } } }
  _G.intoreader()
  _G.IM3 = _G.SWAPP.images
  _G.IM3.reqs = {}
  _G.frames(60)
""")
assert_eq("X7 ★★ 已在内存的页 60 帧里 request 0 次（不再每帧白干活）",
          ev("#_G.IM3.reqs"), 0)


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
