#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第二十八轮 · 软件本体体检：每帧路径量化 + 静默失效的坑。

和 test_* 套件的区别
====================
test_* 是**回归**套件（跑完必须全绿，进 regress_all.py）；这个脚本是**审计**工具 ——
它把「现在真实跑出来是多少」打出来，并对"应该是什么样"下判断。
审计项里凡是现状不合格的都标 [期望红]：**断言必须能变红**（反向验证），
否则"审计通过"只是在复述现状。

手法（沿用 probe-before-assert）
==============================
先让程序把自己的真实行为打出来（调用次数 / 记账漂移 / 每帧耗时），
再据此下结论 —— 不凭感觉说"这里可能慢"。

    A 段  每帧调用计数（真 imagecache + 计数替身）—— 谁在每帧重复干活
    B 段  记账漂移     —— 「命中」这类诊断数会不会被每帧调用灌水
    C 段  每帧耗时     —— 各屏 update+draw 的实测毫秒（同一 runtime 内 os.clock）
    D 段  静默失效     —— update 抛异常被吞掉后，退出还够不够得着
    E 段  静态扫描     —— draw 改状态 / 每帧建表 这类一眼能看出的坏味道

跑法
====
    python tools/audit_framepath.py
"""
import os
import re
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPDIR = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")


def src(name):
    return os.path.join(APPDIR, name).replace("\\", "/")


# ---------------------------------------------------------------------------
# 结果收集
# ---------------------------------------------------------------------------
FINDINGS = []


def finding(level, name, measured, expected=""):
    """记一条体检结论。level: P0 / P1 / P2 / OK"""
    FINDINGS.append((level, name, measured, expected))
    mark = {"P0": "P0!", "P1": "P1!", "P2": "P2!", "OK": "OK  "}.get(level, level)
    tail = f"   （期望 {expected}）" if expected else ""
    print(f"[{mark}] {name:<52} {measured}{tail}")


# ---------------------------------------------------------------------------
# Lua 侧：真模块 + 假图形 + 真 imagecache（IO 全注入）
# ---------------------------------------------------------------------------
STUB = r"""
-- 真模块（和 test_suwayomi 同一套：要测接线就不能把被接的件也换成假的）
package.preload["json"]        = assert(loadfile("__JSON__"))
package.preload["net"]         = assert(loadfile("__NET__"))
package.preload["store"]       = assert(loadfile("__STORE__"))
package.preload["api"]         = assert(loadfile("__API__"))
package.preload["ui"]          = assert(loadfile("__UI__"))
package.preload["rgds_screen"] = assert(loadfile("__SCREEN__"))
package.preload["imagecache"]  = assert(loadfile("__IMG__"))
package.preload["suwayomi"]    = assert(loadfile("__SW__"))

_G.SW  = require("suwayomi")
_G.UI  = require("ui")
_G.IC  = require("imagecache")

-- 假 graphics：只计数（审计看的是"调了几次"，不是画了什么）
_G.GCOUNT = {}
local function rec(name)
  return function() _G.GCOUNT[name] = (_G.GCOUNT[name] or 0) + 1 end
end
_G.G = {
  clear = rec("clear"), setColor = rec("setColor"), setFont = rec("setFont"),
  rectangle = rec("rectangle"), circle = rec("circle"), line = rec("line"),
  print = rec("print"), printf = rec("printf"), push = rec("push"),
  pop = rec("pop"), setScissor = rec("setScissor"),
  translate = rec("translate"), rotate = rec("rotate"), draw = rec("draw"),
  getWidth = function() return 2048 end,
  getHeight = function() return 768 end,
}
love = {
  graphics = _G.G,
  event = { quit = function() _G.QUIT = (_G.QUIT or 0) + 1 end },
  timer = { getTime = function() return _G.SWAPP:t() end },
  window = { setTitle = function() end, setMode = function() return true end },
  image = {},
}

-- 假双屏
_G.SCREENFAKE = {
  dual = true,
  lower_rect = function() return { x = 1024, y = 0, w = 1024, h = 768 } end,
  upper_rect = function()
    if not _G.SCREENFAKE.dual then return nil end
    return { x = 0, y = 0, w = 1024, h = 768 }
  end,
  is_dual = function() return _G.SCREENFAKE.dual end,
  describe = function() return "双屏 假" end,
}

-- 假 api（只服务 boot/列表/章节/页）
_G.mkapi = function(spec)
  spec = spec or {}
  local a = { login_state = "表单登录成功", calls = {} }
  function a:ensure_session() return true, "已登录" end
  function a:library()
    return true, spec.mangas or {}, #(spec.mangas or {}), nil
  end
  function a:chapters(id)
    return true, spec.chapters or {}, #(spec.chapters or {}), nil
  end
  function a:chapter_pages(id, opts)
    return true, spec.pages or {}, nil, { retryable = false }
  end
  function a:variant_report() return "假" end
  return a
end

-- ★★ 真 imagecache，IO 全注入（新增 io.popen 的地方离线必须能测）
_G.DISK = {}
_G.mkrealimg = function(seed)
  local im = _G.IC.new{
    dir = "/fake/cache",
    exists = function(p) return _G.DISK[p] == true end,
    remove = function(p) _G.DISK[p] = nil; return true end,
    list_dir = function() return {} end,          -- 不起 ls 进程
    now = function() return 0 end,
    fetch = function() return false, "离线审计：不下载" end,
    decode = function() return nil, "离线审计：不解码" end,
    log = function() end,
    upload = function() return false, "离线" end,
  }
  -- 把"已经解好在内存里"的页塞进去（审计看的是调用模式，不是解码）
  -- ★ 直接改 memory 表要同步 n_memory（stats 的 O(1) 张数记账，第二十八轮）
  for i = 1, #(seed or {}) do
    local u = seed[i]
    im.memory[u] = { img = { fake_img = true }, w = 800, h = 1200, bytes = 2000000 }
    im.order[#im.order + 1] = u
    im.bytes_mem = im.bytes_mem + 2000000
  end
  im.n_memory = #(seed or {})
  return im
end

-- 计数替身：包在真 Cache 实例外面（实例方法遮蔽元表方法）
_G.wrap_im = function(im)
  local proto = getmetatable(im).__index
  local C = { request = 0, prefer = 0, stats = 0, size = 0, image = 0 }
  local raw = { request = proto.request, prefer = proto.prefer,
                stats = proto.stats, size = proto.size, image = proto.image }
  function im:request(u, cb) C.request = C.request + 1; return raw.request(self, u, cb) end
  function im:prefer(u)     C.prefer = C.prefer + 1; return raw.prefer(self, u) end
  function im:stats()       C.stats  = C.stats  + 1; return raw.stats(self) end
  function im:size(u)       C.size   = C.size   + 1; return raw.size(self, u) end
  function im:image(u)      C.image  = C.image  + 1; return raw.image(self, u) end
  im.C = C
  return im
end

-- 文本度量计数（上屏信息板每帧重建的证据）
_G.WC = { wrap = 0, clip = 0, printf = 0 }
do
  local rw, rc = UI.wrap_text, UI.clip_text
  function UI.wrap_text(...) _G.WC.wrap = _G.WC.wrap + 1; return rw(...) end
  function UI.clip_text(...) _G.WC.clip = _G.WC.clip + 1; return rc(...) end
  local gp = _G.G.printf
  _G.G.printf = function(...) _G.WC.printf = _G.WC.printf + 1; return gp(...) end
end

-- 造 App（真 suwayomi）
_G.mkapp = function(opts)
  opts = opts or {}
  _G.QUIT = 0
  local o = {
    server = "http://192.0.2.10:4567",
    server_src = "config.txt",
    fonts = {},
    screenmod = _G.SCREENFAKE,
    log = function() end,
    write = function() return { "/card/x.txt" } end,
    clear_session = function() end,
    input_mode = "touch",
    async = { state = "ok" },
  }
  for k, v in pairs(opts) do o[k] = v end
  if not o.api then o.api = _G.mkapi(opts.api_spec) end
  if not o.images then o.images = _G.mkrealimg(opts.seed) end
  if not o.images.C then _G.wrap_im(o.images) end   -- ★ 计数替身必须挂上
  _G.SWAPP = _G.SW.new(o)
  return _G.SWAPP
end

-- 各屏现场
_G.seed_mangas = function(n)
  local t = {}
  for i = 1, n do
    t[i] = { id = i, title = "测试漫画 " .. i .. " 号（很长很长的标题折行看看）",
             unreadCount = i, inLibrary = true }
  end
  return t
end
_G.seed_chapters = function(n)
  local t = {}
  for i = 1, n do
    t[i] = { id = i, name = "第 " .. i .. " 话", chapterNumber = i, pageCount = 20,
             isDownloaded = (i % 3 == 0) }
  end
  return t
end
_G.go_library = function(a)
  a.mangas = _G.seed_mangas(24)
  a.state = "library"
  a:show_library()
end
_G.go_chapters = function(a)
  a.chapters = _G.seed_chapters(30)
  a.state = "chapters"
  a:show_chapters()
end
_G.PAGES = {
  "http://h/p1.png", "http://h/p2.png", "http://h/p3.png",
  "http://h/p4.png", "http://h/p5.png", "http://h/p6.png",
}
_G.go_reader = function(a, opt)
  opt = opt or {}
  a.pages = _G.PAGES
  a.chapter = { id = 7, name = "第 1 话", chapterNumber = 1, pageCount = 6 }
  a.page = opt.page or 1
  a.pan_y = 0
  a.page_mode = "fit"
  a.two_page = (opt.two_page == true)
  a.zoom = (opt.zoom == true)
  a.zoom_page = 1
  a.state = "reader"
  a:show_reader()
end

-- 跑 n 帧（update + draw），返回 Lua 侧 os.clock 花掉的秒数
_G.run_frames = function(a, n, dt)
  dt = dt or (1 / 60)
  collectgarbage("collect")
  local t0 = os.clock()
  for _ = 1, n do
    a:update(dt)
    a:draw(_G.G)
  end
  return os.clock() - t0
end

_G.reset_counts = function()
  _G.WC.wrap, _G.WC.clip, _G.WC.printf = 0, 0, 0
  for k in pairs(_G.GCOUNT) do _G.GCOUNT[k] = 0 end
  if _G.SWAPP and _G.SWAPP.images and _G.SWAPP.images.C then
    local c = _G.SWAPP.images.C
    c.request, c.prefer, c.stats, c.size, c.image = 0, 0, 0, 0, 0
  end
end
"""

L = lupa.LuaRuntime(unpack_returned_tuples=True)
L.execute(
    STUB.replace("__JSON__", src("json.lua"))
    .replace("__NET__", src("net.lua"))
    .replace("__STORE__", src("store.lua"))
    .replace("__API__", src("api.lua"))
    .replace("__UI__", src("ui.lua"))
    .replace("__SCREEN__", src("rgds_screen.lua"))
    .replace("__IMG__", src("imagecache.lua"))
    .replace("__SW__", src("suwayomi.lua"))
)


def ev(expr):
    return L.eval(expr)


def run(code):
    return L.execute(code)


FRAMES = 300

# ---------------------------------------------------------------------------
# A 段：每帧调用计数
# ---------------------------------------------------------------------------
print("\n=== A 段 每帧调用计数（%d 帧/场景，真 imagecache）===" % FRAMES)

SCENARIOS = [
    ("书架（上屏完整诊断板）", "_G.go_library(_G.SWAPP)"),
    ("章节列表（上屏完整诊断板）", "_G.go_chapters(_G.SWAPP)"),
    ("阅读器单页静止", "_G.go_reader(_G.SWAPP, { two_page = false })"),
    ("阅读器双页静止", "_G.go_reader(_G.SWAPP, { two_page = true })"),
    ("阅读器放大态", "_G.go_reader(_G.SWAPP, { two_page = false, zoom = true })"),
]

A_ROWS = []
for name, setup in SCENARIOS:
    run("_G.mkapp({ seed = _G.PAGES })")
    run(setup)
    run("_G.reset_counts()")
    run(f"_G.run_frames(_G.SWAPP, {FRAMES})")
    c = ev("_G.SWAPP.images.C")          # lupa dict-like
    rows = {
        "request/帧": c["request"] / FRAMES,
        "prefer/帧": c["prefer"] / FRAMES,
        "stats/帧": c["stats"] / FRAMES,
        "size调用/帧": c["size"] / FRAMES,
        "wrap_text/帧": ev("_G.WC.wrap") / FRAMES,
        "printf/帧": ev("_G.WC.printf") / FRAMES,
    }
    A_ROWS.append((name, rows))
    print(f"  {name:<22} " + "  ".join(f"{k} {v:.1f}" for k, v in rows.items()))

# 判定：静止看一页时不该每帧重新 request / prefer / size
lib_rows = dict(A_ROWS[2][1])
idle_request = lib_rows["request/帧"]
idle_prefer = lib_rows["prefer/帧"]
finding(
    "P1" if idle_request > 0.5 else "OK",
    "静止显示时每帧仍在 request（图明明已经在内存里）",
    f"阅读器单页 {idle_request:.1f} 次/帧",
    "0 次/帧（只有翻页那帧才请求；补排队只在缺图时）",
)
finding(
    "P2" if idle_prefer > 0.5 else "OK",
    "静止显示时每帧仍在 prefer（队列线性扫描）",
    f"阅读器单页 {idle_prefer:.1f} 次/帧",
    "0 次/帧",
)
# size 每帧仍会被调 5 次（读尺寸本来就是每帧的事）——
# 判据看的是**有没有建表**：返回两个数就没事，返回 {w,h} 就是每帧 5 张表喂 GC。
# ★ 静态查"return {"（Cache:size 的注释里也有花括号，不能只找 "{"）。
ic_text = open(os.path.join(APPDIR, "imagecache.lua"), encoding="utf-8").read()
m = re.search(r"function Cache:size\(url\)(.*?)\nend", ic_text, re.S)
size_body = m.group(1) if m else ""
finding(
    "P1" if "return {" in size_body else "OK",
    "Cache:size() 每帧新建 {w,h} 表（GC 压力）",
    "size() 里 return { … } 建表" if "return {" in size_body
    else f"直接返回两个数（每帧仍被调 {lib_rows['size调用/帧']:.1f} 次，但不建表）",
    "return w, h 两个数（零分配）",
)

# ---------------------------------------------------------------------------
# B 段：记账漂移 —— 「命中」被每帧调用灌水
# ---------------------------------------------------------------------------
print("\n=== B 段 记账漂移（诊断数还准不准）===")
run("_G.mkapp({ seed = _G.PAGES })")
run("_G.go_reader(_G.SWAPP, { two_page = false })")
h0 = ev("_G.SWAPP.images.hits")
run(f"_G.run_frames(_G.SWAPP, {FRAMES})")
h1 = ev("_G.SWAPP.images.hits")
per_frame = (h1 - h0) / FRAMES
finding(
    "P1" if per_frame > 0.5 else "OK",
    "「图片命中」计数被每帧调用灌水（报告里的诊断数失真）",
    f"静止 {FRAMES} 帧命中涨了 {h1 - h0:.0f}（{per_frame:.1f}/帧）",
    "0（只在真正取用缓存时记一次）",
)

# prefer 队列中段挪队首的代价：队列越长越贵。
#   ★ 点名的必须是**队列里**的图：点队外的会被 O(1) 早退挡住，测不到扫描。
#     每次点名不同的图（轮着点），模拟真实点击。
run("""
_G.bench = function(qlen, n)
  local im = _G.mkrealimg(_G.PAGES)
  for i = 1, qlen do im.queued[i] = "http://h/q" .. i .. ".png"; im.in_q[im.queued[i]] = true end
  local t0 = os.clock()
  for i = 1, n do
    local u = "http://h/q" .. (((i - 1) % qlen) + 1) .. ".png"
    im:prefer(u)
  end
  return os.clock() - t0
end
""")
t_short = ev("_G.bench(4, 20000)")
t_long = ev("_G.bench(30, 20000)")
per_call = t_long / 20000
finding(
    # 预算 50µs/次（30 项队列）：实测是微秒级、而且只在事件路径上跑
    # （每帧 0 次由上面那条把关）。超预算说明扫描真的开始贵了才转红。
    "P2" if per_call > 50e-6 else "OK",
    "Cache:prefer 队列中段挪队首仍是线性扫描（事件路径）",
    f"队列 4 项 {t_short * 1000:.1f}ms / 30 项 {t_long * 1000:.1f}ms"
    f"（2 万次，单次 {per_call * 1e6:.1f}µs）",
    "单次 < 50µs —— prefer 只在翻页/点开那一下跑（每帧 0 次），队列几十项时"
    "微秒级；O(1) 化要把下标簿记铺到 6 个队列变动点（request 入队 / 异步 4 处"
    "弹队 / 同步弹队），漏一处=静默 bug，不换。★ 实机 CPU 比这台 PC 慢，"
    "但事件频率也远低于 2 万次/秒",
)

# ---------------------------------------------------------------------------
# C 段：每帧耗时（同一 runtime 内 os.clock，看相对值）
# ---------------------------------------------------------------------------
print("\n=== C 段 每帧耗时（update+draw，1000 帧，单位 ms/帧）===")
C_FRAMES = 1000
C_SCEN = [
    ("书架", "_G.go_library(_G.SWAPP)"),
    ("阅读器单页", "_G.go_reader(_G.SWAPP, { two_page = false })"),
    ("阅读器双页", "_G.go_reader(_G.SWAPP, { two_page = true })"),
    ("放大态", "_G.go_reader(_G.SWAPP, { two_page = false, zoom = true })"),
]
for name, setup in C_SCEN:
    run("_G.mkapp({ seed = _G.PAGES })")
    run(setup)
    run("_G.run_frames(_G.SWAPP, 60)")           # 预热
    secs = run(f"return _G.run_frames(_G.SWAPP, {C_FRAMES})")
    print(f"  {name:<12} {secs / C_FRAMES * 1000:.3f} ms/帧")

# 对照：把上屏砍掉，看信息板占多少
run("_G.mkapp({ seed = _G.PAGES })")
run("_G.go_library(_G.SWAPP)")
run("_G.run_frames(_G.SWAPP, 60)")
run("_G.SCREENFAKE.dual = false")
secs_no_up = run(f"return _G.run_frames(_G.SWAPP, {C_FRAMES})")
run("_G.SCREENFAKE.dual = true")
secs_up = run(f"return _G.run_frames(_G.SWAPP, {C_FRAMES})")
up_ms = secs_up / C_FRAMES * 1000
no_up_ms = secs_no_up / C_FRAMES * 1000
up_share = (secs_up - secs_no_up) / secs_up * 100 if secs_up > 0 else 0
# ★ 第二十八轮收尾：判据从「占比」改成「绝对增量预算」。
#   占比是误导口径 —— 书架帧本身只有 ~0.08ms，上屏 0.03ms 占 40% 听着吓人，
#   绝对值却离 16.6ms 的帧预算差两个数量级（用户口径：报端到端，别被单项倍数骗）。
#   upper_lines 每帧重建字符串是已知小尾巴，留给下一轮（和 draw 就地改状态
#   一起收 —— 都动 draw 路径）。折行/截断的重算已经 memo 掉（E4）。
finding(
    "P1" if (up_ms - no_up_ms) > 0.15 else "OK",
    "上屏信息板每帧开销（重建文字 + 折行 memo 命中 + 绘制）",
    f"有上屏 {up_ms:.3f}ms/帧 vs 无上屏 {no_up_ms:.3f}ms/帧"
    f"（增 {up_ms - no_up_ms:.3f}ms/帧，占书架帧 {up_share:.0f}%）",
    "绝对增量 < 0.15ms/帧（PC 口径）—— 占比只作参考（帧总耗时 0.08ms 时"
    "「40%」是误导口径）；upper_lines 每帧重建字符串留给下轮",
)

# ---------------------------------------------------------------------------
# D 段：静默失效 —— update 抛异常之后，退出还够不够得着
# ---------------------------------------------------------------------------
print("\n=== D 段 静默失效（update 抛异常）===")
D_STUB = r"""
_G.ENV = { RGDS_TT_ROOT = "__ROOT__" }
os.getenv = function(k) return _G.ENV[k] end
_G.QUIT = false
_G.TEXT = {}
_G.UPDATE_THROWS = false
love = {}
love.event = { quit = function() _G.QUIT = true end }
love.window = { setTitle = function() end, setPosition = function() end }
love.timer = { getTime = function() return 0 end }
love.graphics = {
  newFont = function(sz) return { size = sz } end,
  getFont = function() return { size = 12 } end,
  setFont = function() end, setColor = function() end, clear = function() end,
  rectangle = function() end,
  printf = function(s) table.insert(_G.TEXT, tostring(s)) end,
  print = function(s) table.insert(_G.TEXT, tostring(s)) end,
  getWidth = function() return 2048 end, getHeight = function() return 768 end,
}
package.preload["suwayomi"] = function()
  return {
    load = function() end,
    update = function() if _G.UPDATE_THROWS then error("stub: update 故意抛异常") end end,
    draw = function() if _G.DRAW_THROWS then error("stub: draw 故意抛异常") end end,
  }
end
for _, n in ipairs({ "touchtest", "reader", "msgbox" }) do
  package.preload[n] = function() return { load = function() end } end
end
package.preload["main_dispatch"] = assert(loadfile("__SRC__"))
"""
import tempfile  # noqa: E402  （放在用处旁边，读脚本时不用跳来跳去）

TMPD = tempfile.mkdtemp(prefix="rgds_audit_")
os.makedirs(os.path.join(TMPD, "logs"), exist_ok=True)


def dispatch_case(update_throws, draw_throws):
    """起一个**干净**的分发器现场跑一帧。

    ★ 必须每次新建 runtime：上一案的 draw 抛错会把 impl 打成 nil，
      下一案看到的是**上一案的**错误屏 —— 假绿灯（实测踩过）。
    """
    ld = lupa.LuaRuntime(unpack_returned_tuples=True)
    ld.execute(
        D_STUB.replace("__SRC__", src("main.lua")).replace(
            "__ROOT__", TMPD.replace("\\", "/")
        )
    )
    ld.execute("require('main_dispatch')")
    ld.execute("love.load{}")
    ld.execute("_G.UPDATE_THROWS = %s" % ("true" if update_throws else "false"))
    ld.execute("_G.DRAW_THROWS = %s" % ("true" if draw_throws else "false"))
    ld.execute("_G.TEXT = {}")
    ld.execute("love.update(0.016)")
    ld.execute("love.draw()")
    # ★ 直接 eval 表拿到的是键不是值（lupa 迭代语义），在 Lua 侧拼好再取
    text = str(ld.eval("table.concat(_G.TEXT, ' | ')") or "")
    return text, bool(ld.eval("_G.QUIT"))


# D1（对照组）：draw 抛错 —— 现状就该有错误屏
text_draw, _ = dispatch_case(False, True)
draw_has_trace = ("draw" in text_draw) or ("异常" in text_draw) or ("错误" in text_draw)
finding(
    "OK" if draw_has_trace else "P0",
    "对照组：draw() 抛异常 → 错误屏画得出来（现有防线）",
    f"画面上的文字：{text_draw.strip()[:60] or '（什么都没有）'}",
    "错误屏可见",
)
# D2：update 抛错 —— 错误必须看得见（现状：被吞）
text_bad, _ = dispatch_case(True, False)
has_trace = ("update" in text_bad) or ("异常" in text_bad) or ("错误" in text_bad)
finding(
    "OK" if has_trace else "P0",
    "main.lua：update() 抛异常被静默吞掉（无错误屏/无日志）",
    f"update 抛错后画面上的文字：{text_bad.strip()[:60] or '（什么都没有）'}",
    "画面上出现 update 异常的错误屏（和 draw 抛错同等待遇）",
)

# D3：update 每帧都抛时，退出倒计时永远走不到 really_quit
print("  --- D3 退出可达性（App 侧）---")
run("_G.mkapp({ seed = _G.PAGES })")
run("_G.go_reader(_G.SWAPP, { two_page = false })")
run("""
  -- 让界面 update 抛异常（等价于某个 widget 的 update 写坏了）
  _G.SWAPP.view:add({ id = "boom", update = function() error("widget update 炸") end })
  _G.SWAPP:request_quit()          -- 用户点了【退出】并确认
  for _ = 1, 30 do
    pcall(_G.SWAPP.update, _G.SWAPP, 1/60)   -- main.lua 就是这么 pcall 的
    pcall(_G.SWAPP.draw, _G.SWAPP, _G.G)
  end
""")
quit_called = ev("_G.QUIT")
finding(
    "OK" if (quit_called or 0) > 0 else "P0",
    "update 抛异常时【退出】倒计时永远走不到 really_quit（只能长按电源键）",
    f"30 帧后 love.event.quit 被调 {quit_called} 次",
    "≥ 1 次（退出这条路不许被 update 的异常堵死）",
)

# D4：对照 —— 不抛异常时退出正常
run("_G.mkapp({ seed = _G.PAGES })")
run("_G.go_reader(_G.SWAPP, { two_page = false })")
run("""
  _G.SWAPP:request_quit()
  for _ = 1, 30 do
    _G.SWAPP:update(1/60); _G.SWAPP:draw(_G.G)
  end
""")
quit_ok = ev("_G.QUIT")
finding(
    "OK" if (quit_ok or 0) > 0 else "P0",
    "对照组：update 不抛异常时退出正常触发",
    f"love.event.quit 被调 {quit_ok} 次",
    "≥ 1 次",
)

# ---------------------------------------------------------------------------
# E 段：静态扫描
# ---------------------------------------------------------------------------
print("\n=== E 段 静态扫描 ===")


def read(name):
    with open(os.path.join(APPDIR, name), "r", encoding="utf-8") as f:
        return f.read()


main_src = read("main.lua")
sw_src = read("suwayomi.lua")
ic_src = read("imagecache.lua")
ui_src = read("ui.lua")

# E1：love.update 的 pcall 丢掉了返回值（注意：单行 `if … then pcall … end` 也算）
m = re.search(r"function love\.update\(dt\)\s*\n(.*?)\nend", main_src, re.S)
body = m.group(1) if m else ""
calls_pcall = "pcall(impl.update" in body
binds = bool(re.search(r"=\s*pcall\(impl\.update", body))
swallow = calls_pcall and not binds
finding(
    "P0" if swallow else "OK",
    "main.lua love.update：pcall 返回值被丢弃（错误不留痕迹）",
    "pcall(impl.update, dt) 结果未接收" if swallow else "已接收错误",
    "与 draw 同等待遇：接住 err → 错误屏/日志",
)

# E2：draw 里改状态（draw 应该只画）
muts = []
for fn in ("draw_page", "draw_zoom", "draw_zoom_page", "draw_upper_body",
           "draw_upper_page", "draw_confirm"):
    m = re.search(r"function App:" + fn + r"\(.*?\n(.*?)\nend\n", sw_src, re.S)
    if not m:
        continue
    body = m.group(1)
    for line in body.splitlines():
        if re.search(r"self\.\w+\s*=[^=]", line) and "local" not in line:
            muts.append(f"{fn}: {line.strip()}")
finding(
    "P2" if muts else "OK",
    "draw 路径里就地改状态（draw 该只读；双跑一帧=状态变两次）",
    f"{len(muts)} 处：" + " | ".join(muts[:3]),
    "0 处（clamp/清零挪到 update）—— ★ 方案 E 只做了「draw 不再发请求」，"
    "状态就地改保持红，留给下一轮",
)

# E3：每帧建表的统计口径
#    ★ 判据盯**代码**，不是注释：先把 -- 注释剥掉再找。
#      （第二十八轮收尾踩到：解释性注释里写着旧写法「for _ in pairs(self.memory)」，
#       被裸 grep 当成代码命中 —— R23 那条的同款教训。）
ic_code = re.sub(r"--[^\n]*", "", ic_src)
stats_pairs = "for _ in pairs(self.memory)" in ic_code
finding(
    "P1" if stats_pairs else "OK",
    "Cache:stats() 每次 pairs 全表数张数（上屏每帧调它）",
    "stats() 代码里仍有 pairs(self.memory) 遍历" if stats_pairs
    else "O(1)：n_memory 记账（四个写入点同步）；每帧返回的那张小表是可接受微代价",
    "O(1) 计数（增删时同步维护）",
)

# E4：折行 / 截断的 memo（上屏信息板每帧逐行 wrap_text —— 内容一分钟才变一次）
#    ★ 第二十八轮方案 E：加了 memo + text_stats 计数（可断言）。
#      upper_lines 本身仍每帧重建字符串（P2 小尾巴），但重头的逐字符折行已经不重算了。
wrap_memo = "memo_take(WRAP_MEMO" in ui_src and "memo_take(CLIP_MEMO" in ui_src
finding(
    "OK" if wrap_memo else "P1",
    "wrap_text/clip_text 每帧全量重算（上屏信息板逐行折行）",
    "已有 memo（命中直接回缓存，text_stats.wrap_hit 可证）" if wrap_memo
    else "无 memo：每次逐字符扫描 + 新建行表",
    "同参数命中缓存（text_stats 计数可断言，变异拆掉就红）",
)

# E5（负向检查，明确说"没有"）：每帧有没有文件 IO —— io.popen 只许在 prune 一次性路径上
#    ★ 数的是**调用点** `io.popen(`，不是提及 —— 错误文案和注释里写到它不算
popen_sites = [ln.strip() for ln in ic_src.splitlines() if "io.popen(" in ln]
prune_gated = bool(re.search(r"function Cache:prune_once\(\).*?if self\.disk_pruned then return", ic_src, re.S))
finding(
    "OK" if (len(popen_sites) <= 1 and prune_gated) else "P0",
    "负向检查：每帧无文件 IO（io.popen 列目录只在会话首次 prune）",
    f"io.popen 站点 {len(popen_sites)} 处，prune_once 有闸门：{prune_gated}",
    "≤ 1 处且 prune_once 有 disk_pruned 闸门",
)

# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
order = {"P0": 0, "P1": 1, "P2": 2, "OK": 3}
counts = {}
for lv, *_ in FINDINGS:
    counts[lv] = counts.get(lv, 0) + 1
print("汇总：" + "  ".join(f"{k} {counts.get(k, 0)}" for k in ("P0", "P1", "P2", "OK")))
bad = [f for f in FINDINGS if f[0] in ("P0", "P1", "P2")]
if bad:
    print("\n不合格项（[期望红] —— 这些断言现在就该红，修完才转绿）：")
    for lv, name, measured, expected in sorted(bad, key=lambda f: order[f[0]]):
        print(f"  [{lv}] {name}\n        实测：{measured}\n        期望：{expected}")
sys.exit(0)
