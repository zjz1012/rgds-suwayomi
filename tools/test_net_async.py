#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 net_async.lua（后台线程）/ net.lua 的异步分支 / imagecache 的异步下载。

为什么必须单独测这一层
====================
第二十二轮实机两个 bug 的根因是同一个 —— 请求在主线程里同步跑：
    「一种是彩图很大的，加载时候感觉加载几页会卡。
      一种是需要服务端调用，整个界面会卡死，等很久才能退出」
修法是把请求挪到 love.thread 里。但那条路**恰恰是离线测不了的**：
lupa 里没有 love.thread，也没有 OS 线程。

所以这一套件的打法是：**把线程那一侧换成"手动投递"**。
    · 假 love.thread：channel 用 Lua 表模拟，newThread 只负责回一条 hello；
    · 想让它"下载完成"时，测试自己往结果 channel 里塞一条回件。

这样"第几帧收到回件"完全可控 —— 而**时序**正是异步代码最容易错的地方
（回件早一帧、晚一帧，表现完全不同）。

★ 最关键的一条断言不在这里，在 test_suwayomi.py 的 R 段：
  **协程挂起期间，用户点【退出】必须立刻弹出确认层。**
  那才是用户报的"等很久才能退出"。
★ 这一套里同样重要的一条：**自检不过时必须老实退回同步** ——
  异步是"能用则用"的加速件，绝不能变成"没有它就打不开"。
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
-- 依赖：全部用**真模块**（要测的是接线，替身只能换掉最外面那一层）
-- ---------------------------------------------------------------------------
package.preload["json"]       = assert(loadfile("__JSON__"))
package.preload["store"]      = assert(loadfile("__STORE__"))
package.preload["net"]        = assert(loadfile("__NET__"))
package.preload["net_async"]  = assert(loadfile("__NA__"))
package.preload["imagecache"] = assert(loadfile("__IMG__"))

_G.NET = require("net")
_G.NA  = require("net_async")
_G.IMG = require("imagecache")

_G.NALOG = {}
_G.IMLOG = {}

-- ---------------------------------------------------------------------------
-- 假 love.thread：channel = Lua 表；线程**不真跑**，谁想"回件"谁自己塞
-- ---------------------------------------------------------------------------
-- ★ 为什么这样假：这是 lupa 里的离线测试，没有 love 也没有 OS 线程；
--   而真正要测的是**主线程侧的状态机**（探测/提交/收件/回退）。
--   线程那一侧的行为由 _G.TH.hello 和 _G.TH.push_res() 扮演 ——
--   于是"什么时候回件"变成一个可以由测试摆布的量。
_G.TH = { channels = {}, hello = nil, start_boom = false }

_G.TH.newChannel = function(name)
  local ch = { q = {} }
  function ch:push(v)
    self.q[#self.q + 1] = v
    -- ★ 第二十三轮：记一笔"推过什么"。reprobe 往 req 推的 quit 随后会被
    --   probe 里的 clear 清掉，不记下来就观察不到（而它正是"旧 worker
    --   必须被赶走"这条断言的唯一证据）。
    _G.TH.pushed = _G.TH.pushed or {}
    _G.TH.pushed[#_G.TH.pushed + 1] = v
    return true
  end
  function ch:pop()
    if #self.q == 0 then return nil end
    return table.remove(self.q, 1)
  end
  function ch:demand() return ch:pop() end
  function ch:clear() self.q = {} end
  _G.TH.channels[name] = ch
  return ch
end

_G.TH.getChannel = function(name) return _G.TH.channels[name] end

-- ★★ 第二十三轮：假 worker 也要扮演"会写面包屑、会被 getError 问出来"的角色。
--   真实 worker 写的那个文件，是"通道不通"时**唯一**的证据来源 ——
--   不给假件这个能力，那条路就永远测不到（这正是上一轮翻车的地方：
--   真机上一句「worker 没回 hello」，我们手里什么都没有）。
_G.TH.wlog       = nil    -- 面包屑文件路径（nil = 不写）
_G.TH.crumbs     = nil    -- 扮演 worker 时要写进去的内容
_G.TH.thread_err = nil    -- 扮演"线程自己抛的错"（Thread:getError 会回它）
_G.TH.ping_only  = false  -- 只推 ping、不推 hello（扮演"卡在 require 上"）

_G.TH.newThread = function(code)
  _G.TH.last_code = code
  return {
    start = function(self)
      -- ① 扮演 worker 的第一件事：写面包屑（原生 io，与 channel 无关）
      if _G.TH.crumbs and _G.TH.wlog then
        local f = io.open(_G.TH.wlog, "w")
        if f then f:write(_G.TH.crumbs) f:close() end
      end
      local res = _G.TH.channels["RGDSA_ASYNC_RES"]
      -- ② 扮演 worker 的第二件事：先推一条极简 ping
      if _G.TH.ping_only and res then
        res:push({ t = "ping", why = "worker 活着" })
      end
      if _G.TH.start_boom then error("这个 worker 起不来") end
      if _G.TH.hello and not _G.TH.ping_only then
        if res then res:push(_G.TH.hello) end
      end
      return true
    end,
    getError = function(self) return _G.TH.thread_err end,
  }
end

--- 测试用：往结果 channel 塞一条"worker 回件"
_G.TH.push_res = function(t)
  local res = _G.TH.channels["RGDSA_ASYNC_RES"]
  if res then res:push(t) end
end

_G.TH.req_queue = function()
  local req = _G.TH.channels["RGDSA_ASYNC_REQ"]
  return req and req.q or {}
end

-- ---------------------------------------------------------------------------
-- 假 love
-- ---------------------------------------------------------------------------
_G.LOVET = { sleep = function(_) end }
_G.LOVEIMG = {
  newImageData = function(a, b) return { fake_imagedata = true, w = a, h = b } end,
}
_G.LOVEGFX = {
  newImage    = function(d) return { tex = true, from = d } end,
  getWidth    = function() return 1024 end,
  getHeight   = function() return 768 end,
}
_G.LOVEFS = { newFileData = function(s) return { bytes = s } end }

love = {
  thread     = _G.TH,
  timer      = _G.LOVET,
  image      = _G.LOVEIMG,
  graphics   = _G.LOVEGFX,
  filesystem = _G.LOVEFS,
  event      = { quit = function() _G.QUIT = (_G.QUIT or 0) + 1 end },
}

--- 一条正常的 hello（自检全绿）
_G.HELLO_OK = {
  t = "hello", socket = true, image = true,
  ping = true,                      -- ★ 真 worker 的 hello 里带这个字段
  probe_image = { fake_imagedata = true },
  why = "socket.http=ok ltn12=ok love.image=ok",
}
"""

STUB = (STUB
        .replace("__JSON__", src("json.lua"))
        .replace("__STORE__", src("store.lua"))
        .replace("__NET__", src("net.lua"))
        .replace("__NA__", src("net_async.lua"))
        .replace("__IMG__", src("imagecache.lua")))

L.execute(STUB)

OK = 0
FAIL = 0
FAILED = []


def check(label, cond, detail=""):
    global OK, FAIL
    # ★★★ 第二十四轮：cond 是**字符串**就当场报错。
    #    Python 里非空字符串恒真 —— 写成 assert_true("x", "ev('...')")
    #    就是一条**永远绿**的断言（ev 忘了写）。本轮 U13/U17 真的这么错了，
    #    而且是被变异探针「期望它红、它却没红」揪出来的 —— 肉眼看不出来。
    if isinstance(cond, str):
        raise TypeError(
            "assert_true/check 的 cond 不能是字符串（恒真 = 假绿）：%r" % cond[:60])
    if cond:
        OK += 1
        print("OK   %-72s %s" % (label, detail))
    else:
        FAIL += 1
        FAILED.append(label)
        print("XX   %-72s %s" % (label, detail))


def ev(code):
    return L.eval(code)


def run(code):
    L.execute(code)


print("=" * 100)
print("P 段：net_async 的探测与回退（异步绝不能变成「没有它就打不开」）")
print("=" * 100)

# ---------------------------------------------------------------- P1~P4 自检
run('_G.TH.hello = nil; _G.TH.start_boom = false')
check("P1 worker 没回 hello -> 探测不过（判定准确）",
      ev('(function() local n = _G.NA.new{} local ok, why = n:probe() _G.P1W = why return ok end)()') is False,
      ev('tostring(_G.P1W)'))
check("P1b 而理由是人话，带上了等了多久",
      "hello" in str(ev('tostring(_G.P1W)')), ev('tostring(_G.P1W)'))

run('_G.TH.hello = { t="hello", socket=false, image=true, why="socket.http=boom ltn12=ok" }')
check("P2 worker 里 require 不到 luasocket -> 探测不过",
      ev('(function() local n=_G.NA.new{} local ok,why=n:probe() _G.P2W=why return ok end)()') is False,
      ev('tostring(_G.P2W)'))
check("P2b 理由里引用了 worker 的原话（能照着查）",
      "boom" in str(ev('tostring(_G.P2W)')), ev('tostring(_G.P2W)'))

run('_G.TH.hello = _G.HELLO_OK')
run('_G.TH.start_boom = false')
check("P3 一切正常 -> 探测通过",
      ev('(function() _G.NA1 = _G.NA.new{} local ok = _G.NA1:probe() return ok end)()') is True,
      ev('tostring(_G.NA1.why)'))
check("P3b 起了 3 个 worker（默认值）",
      ev('_G.NA1:stats().workers') == 3, ev('tostring(_G.NA1:stats().workers)'))
check("P3c worker 源码里含着内嵌的线程代码（不是空壳）",
      "RGDSA_ASYNC_REQ" in str(ev('tostring(_G.TH.last_code)')))

# ---------------------------------------------------------------- 回退
run('_G.LOVE_TH_BAK = love.thread; love.thread = nil')
check("P4 这份构建没有 love.thread -> 探测不过（而不是崩）",
      ev('(function() local n=_G.NA.new{} local ok,why=n:probe() _G.P4W=why return ok end)()') is False,
      ev('tostring(_G.P4W)'))
run('love.thread = _G.LOVE_TH_BAK')

# ★ P4b/P4c 要的是"自检没过的后端"，所以必须先让它真没过 ——
#   前面 P4 已经把 love.thread 恢复回去了，不摘掉的话 probe 会成功，
#   这两个断言测的就是另一回事了。
run('_G.LOVE_TH_BAK2 = love.thread; love.thread = nil')
check("P4b ★★ fail 状态下 submit 必须返回 nil（调用方据此走同步）",
      ev('(function() local n=_G.NA.new{} n:probe() return n:submit{ url="http://h/x" } end)()') is None)

check("P4c ★★ fail 状态下 poll 不炸（每帧都会被调）",
      ev('(function() local n=_G.NA.new{} n:probe() return n:poll() end)()') == 0)
run('love.thread = _G.LOVE_TH_BAK2')

# ---------------------------------------------------------------- 提交/收件
run('_G.TH.hello = _G.HELLO_OK')
run('_G.NB = _G.NA.new{}; _G.NB:probe()')

check("P5 submit 返回一个 id（非阻塞）",
      ev('(function() _G.GOT_CB = nil; _G.ID1 = _G.NB:submit({ url="http://h/api" }, function(r) _G.GOT_CB = r end) return _G.ID1 end)()') == 1,
      ev('tostring(_G.ID1)'))

check("P5b 提交后立刻进入在途计数",
      ev('_G.NB:waiting()') == 1, ev('tostring(_G.NB:waiting())'))

check("P5c 提交的规格真的进了 req channel",
      ev('#_G.TH.req_queue()') == 1, ev('tostring(#_G.TH.req_queue())'))

check("P6 没回件时 take 拿到 nil（协程据此继续等）",
      ev('_G.NB:take(_G.ID1)') is None)

run('_G.TH.push_res{ t="done", id=_G.ID1, ok=true, status=200, body="HELLO" }')
run('_G.P7N = _G.NB:poll()')
check("P7 poll 收到 1 件", ev('_G.P7N') == 1, "收到 %s 件" % ev('tostring(_G.P7N)'))

check("P7b ★ 回调被调了，且拿到的是完整结果",
      ev('_G.GOT_CB and _G.GOT_CB.ok and _G.GOT_CB.status == 200')
      and str(ev('_G.GOT_CB.body')) == "HELLO",
      "%s / %s" % (ev('tostring(_G.GOT_CB and _G.GOT_CB.status)'), ev('tostring(_G.GOT_CB and _G.GOT_CB.body)')))

check("P7c 在途计数归零",
      ev('_G.NB:waiting()') == 0, ev('tostring(_G.NB:waiting())'))

check("P8 take 拿走结果后，再取就是 nil（不会重复消费）",
      ev('(function() local r = _G.NB:take(_G.ID1) return (r ~= nil) and (_G.NB:take(_G.ID1) == nil) end)()') is True)

check("P8b 统计对得上",
      ev('_G.NB:stats().sent') == 1 and ev('_G.NB:stats().recv') == 1,
      "sent=%s recv=%s" % (ev('tostring(_G.NB:stats().sent)'), ev('tostring(_G.NB:stats().recv)')))

# ---------------------------------------------------------------- 线程内解码
check("P9 ★★ 自检真的收到过 ImageData -> 允许线程内解码",
      ev('_G.NB:can_decode_in_thread()') is True)

run('''
_G.TH2_BAK = _G.TH.hello
_G.TH.hello = { t="hello", socket=true, image=true, why="没带探针图" }
''')
check("P9b ★★ 没收到探针图 -> 关掉线程内解码（「能 newImageData」不等于「传得回来」）",
      ev('(function() local n=_G.NA.new{} n:probe() return n:can_decode_in_thread() end)()') is False)
run('_G.TH.hello = _G.TH2_BAK')

# ---------------------------------------------------------------- stop
run('_G.NC = _G.NA.new{}; _G.NC:probe()')
run('_G.NC:stop()')
run('_G.P10LAST = tostring(_G.TH.req_queue()[#_G.TH.req_queue()])')
check("P10 ★ stop 往 req channel 推了 quit（让 worker 自己退出）",
      str(ev('_G.P10LAST')) == "quit", str(ev('_G.P10LAST')))
check("P10b stop 之后 submit 不再收（避免退出路上又派活）",
      ev('_G.NC:submit{ url="http://h/x" }') is None)

print()
print("=" * 100)
print("Q 段：net.lua 的「协程挂起」分支（api 层一行不改就是靠它）")
print("=" * 100)

# 假的异步后端（可控）
run(r"""
_G.FB = { state = "ok", sent = 0, ids = 0, done = {}, cbs = {} }
function _G.FB:submit(spec, cb)
  self.ids = self.ids + 1
  spec.id = self.ids
  self.sent = self.sent + 1
  self.last = spec
  self.cbs[spec.id] = cb
  return spec.id
end
function _G.FB:poll() return 0 end
function _G.FB:take(id)
  local r = self.done[id]
  if r then self.done[id] = nil end
  return r
end
function _G.FB:deliver(id, res)
  self.done[id] = res
  if self.cbs[id] then self.cbs[id](res) end
end
function _G.FB:stats() return { state="ok", workers=3, sent=self.sent, recv=0,
                                fails=0, waiting=0, bytes=0 } end
function _G.FB:can_decode_in_thread() return false end
function _G.FB:available() return true end
function _G.FB:probe() return true, "ok" end
function _G.FB:stop() self.stopped = true end
""")

check("Q1 can_yield：主协程里是 false（在协程外 yield 会直接抛）",
      ev('_G.NET.can_yield()') is False)

check("Q1b can_yield：协程里是 true",
      ev('(function() local co = coroutine.create(function() return _G.NET.can_yield() end) local _, v = coroutine.resume(co) return v end)()') is True)

run('_G.NET.set_async(_G.FB)')
run('_G.FB.sent = 0')

check("Q2 ★★ 在协程里调 net.get -> 变成「提交 + 挂起」，不再阻塞",
      ev('''(function()
        _G.QCO = coroutine.create(function()
          return _G.NET.get("http://h/api/graphql")
        end)
        local ok, y = coroutine.resume(_G.QCO)
        _G.QYIELD = y
        _G.QSTATUS = coroutine.status(_G.QCO)
        return _G.FB.sent
      end)()''') == 1,
      "sent=%s 挂起态=%s" % (ev('tostring(_G.FB.sent)'), ev('tostring(_G.QSTATUS)')))

check("Q2b 挂起时拿到的是 { net = id }（告诉泵「我在等这个」）",
      ev('type(_G.QYIELD) == "table" and _G.QYIELD.net ~= nil') is True,
      ev('tostring(_G.QYIELD and _G.QYIELD.net)'))

check("Q2c 协程确实挂起了（不是跑完）",
      str(ev('tostring(_G.QSTATUS)')) == "suspended", ev('tostring(_G.QSTATUS)'))

check("Q2d 提交的 url 传对了",
      str(ev('tostring(_G.FB.last.url)')) == "http://h/api/graphql",
      ev('tostring(_G.FB.last.url)'))

# 结果回来
run('_G.FB:deliver(1, { ok = true, status = 200, body = "PONG", headers = { ["X-A"]="1" } })')
# ★ resume 的返回值是 (true, <协程的返回值...>)。
#   协程里是 `return net.get(...)`，而 net.get 返回 5 个值 ——
#   于是 QRES = { true, ok, status, body, ... }（遇到 nil 处截断）。
# ★ 必须把 take 出来的结果**当 resume 的参数传进去**：
#   协程里那句 `coroutine.yield({net=id})` 的返回值，就是 resume 的第二个参数。
#   不传的话 yield 只能得到 nil，net 于是报"结果没回来" ——
#   第一版测试正是栽在这里（断言红得像是生产代码坏了，其实是测试没喂数据）。
run('_G.QRES = { coroutine.resume(_G.QCO, _G.FB:take(1)) }')

check("Q3 resume 本身成功、协程跑完",
      ev('_G.QRES[1]') is True and ev('_G.QRES[2]') is True,
      "%s / %s" % (ev('tostring(_G.QRES[1])'), ev('tostring(_G.QRES[2])')))

check("Q3b ★★ 状态码/正文与同步路径**形态一致**（api 层一行不用改就是靠这个）",
      str(ev('tostring(_G.QRES[3])')) == "200"
      and str(ev('tostring(_G.QRES[4])')) == "PONG",
      "%s / %s" % (ev('tostring(_G.QRES[3])'), ev('tostring(_G.QRES[4])')))

# 不在协程里 -> 同步
run('_G.FB.sent = 0')
check("Q4 ★★ 不在协程里调 net.get -> 老实走同步（不提交给后台）",
      ev('(function() local ok = _G.NET.get("http://h/x") return _G.FB.sent end)()') == 0,
      "sent=%s" % ev('tostring(_G.FB.sent)'))

# 后端不可用 -> 同步
run('_G.FB.state = "fail"; _G.FB.sent = 0')
check("Q5 ★★ 后端自检没过 -> 即使协程里也走同步（不会把请求丢掉）",
      ev('''(function()
        local co = coroutine.create(function() return _G.NET.get("http://h/x") end)
        coroutine.resume(co)
        return _G.FB.sent
      end)()''') == 0,
      "sent=%s" % ev('tostring(_G.FB.sent)'))
run('_G.FB.state = "ok"')

print()
print("=" * 100)
print("S 段：imagecache 的异步下载 + 解码闸门（「大彩图卡」的闸门就在这里）")
print("=" * 100)

run(r"""
_G.FD = { subs = 0 }
function _G.FD:submit(spec, cb)
  self.subs = self.subs + 1
  spec.id = self.subs
  self.last = spec
  self.cbs = self.cbs or {}
  self.cbs[spec.id] = cb
  return spec.id
end
function _G.FD:can_decode_in_thread() return true end
function _G.FD:poll() return 0 end
-- ★ 按提交顺序把回件交给"还没回过件"的那个回调。
--   不能只记住最后一个 cb —— 预取会连着提交好几张（S3 就是这种情形），
--   只记最后一个的话前几张的回件会被吃掉，等于把要测的行为测没了。
function _G.FD:deliver(res)
  self.cbs = self.cbs or {}
  local ids = {}
  for id in pairs(self.cbs) do ids[#ids + 1] = id end
  table.sort(ids)
  if #ids == 0 then return false end
  local cb = self.cbs[ids[1]]
  self.cbs[ids[1]] = nil
  if cb then cb(res) end
  return true
end
function _G.FD:stats() return { state="ok" } end

_G.UPLOADED = {}
_G.DECODED  = {}
_G.mkim = function(opt)
  opt = opt or {}
  local im = _G.IMG.new{
    dir = "/tmp/imctest",
    async_downloader = opt.dl,
    exists = function(p) return false end,
    remove = function(p) end,
    now    = function() return 0 end,
    headers = function(u) return { ["Authorization"] = "Basic x" } end,
    upload = function(d) _G.UPLOADED[#_G.UPLOADED+1] = d; return { tex = true } end,
    decode = function(p) _G.DECODED[#_G.DECODED+1] = p; return nil, "不该走主线程解码" end,
    log = function(s) _G.IMLOG[#_G.IMLOG+1] = tostring(s) end,
  }
  return im
end
""")

run('_G.UPLOADED = {}; _G.DECODED = {}; _G.IM1 = _G.mkim{ dl = _G.FD }')
run('_G.IM1:request("http://h/p1.jpg")')
run('_G.IM1:update()')

check("S1 ★ 异步模式下 request 之后，update 会把下载**提交给后台**",
      ev('_G.FD.subs') == 1, "提交数=%s" % ev('tostring(_G.FD.subs)'))

check("S1b 而且说的是 download 类型、目标是缓存路径",
      str(ev('tostring(_G.FD.last.kind)')) == "download"
      and str(ev('tostring(_G.FD.last.dest)')) != "nil",
      "%s / %s" % (ev('tostring(_G.FD.last.kind)'), ev('tostring(_G.FD.last.dest)')))

check("S1c ★ 认证头带上了（图片端点也要认证）",
      str(ev('tostring(_G.FD.last.headers and _G.FD.last.headers.Authorization)')) == "Basic x",
      ev('tostring(_G.FD.last.headers and _G.FD.last.headers.Authorization)'))

check("S1d ★★ 让 worker 顺便解码（自检说线程内解码可用）",
      ev('_G.FD.last.decode') is True)

check("S1e 也把超时带下去了（别用 socket 的默认值）",
      ev('tonumber(_G.FD.last.timeout)') is not None and ev('tonumber(_G.FD.last.timeout)') > 0,
      ev('tostring(_G.FD.last.timeout)'))

# 下载完成
run('_G.FD:deliver{ ok = true, path = "/tmp/imctest/a.jpg", bytes = 100, image = { fake = 1 } }')
check("S2 ★ 回件先被登记进 dl_done，**还没**解码（解码要过闸门）",
      ev('#_G.IM1.dl_done') == 1 and ev('#_G.IM1.to_decode') == 0,
      "dl_done=%s to_decode=%s" % (ev('tostring(#_G.IM1.dl_done)'), ev('tostring(#_G.IM1.to_decode)')))

run('_G.IM1:update()')
check("S2b update 之后进 to_decode",
      ev('#_G.IM1.to_decode') == 0 and ev('#_G.IM1.dl_done') == 0)

check("S2c ★★★ 线程解好的图走的是**上传**，主线程解码一次都没跑",
      ev('#_G.UPLOADED') == 1 and ev('#_G.DECODED') == 0,
      "upload=%s decode=%s" % (ev('tostring(#_G.UPLOADED)'), ev('tostring(#_G.DECODED)')))

# 每帧只解一张
run('''
_G.UPLOADED = {}; _G.DECODED = {}
_G.IM2 = _G.mkim{ dl = _G.FD }
_G.IM2:request("http://h/a.jpg"); _G.IM2:update()
_G.IM2:request("http://h/b.jpg"); _G.IM2:update()
_G.IM2:request("http://h/c.jpg"); _G.IM2:update()
_G.FD:deliver{ ok=true, path="/tmp/x/a.jpg", image={u=1} }
_G.FD:deliver{ ok=true, path="/tmp/x/b.jpg", image={u=2} }
_G.FD:deliver{ ok=true, path="/tmp/x/c.jpg", image={u=3} }
''')
run('_G.IM1_UP = _G.IM2:update()')
check("S3 ★★★ 三个回件同时到 -> 一帧只处理 budget=1 张（界面才一直能画）",
      ev('#_G.UPLOADED') == 1 and ev('#_G.IM2.to_decode') == 2,
      "本帧处理=%s 剩余=%s" % (ev('tostring(#_G.UPLOADED)'), ev('tostring(#_G.IM2.to_decode)')))

run('_G.IM2:update(); _G.IM2:update()')
check("S3b 后面两帧各处理一张，队列清空",
      ev('#_G.UPLOADED') == 3 and ev('#_G.IM2.to_decode') == 0,
      "upload=%s 剩余=%s" % (ev('tostring(#_G.UPLOADED)'), ev('tostring(#_G.IM2.to_decode)')))

# 下载失败
run('''
_G.IMF = _G.mkim{ dl = _G.FD }
_G.IMFAIL = nil
_G.IMF:request("http://h/bad.jpg", function(ok, err) _G.IMFAIL = { ok = ok, err = err } end)
_G.IMF:update()
_G.FD:deliver{ ok = false, err = "HTTP 500 服务端内部错误" }
_G.IMF:update()
''')
check("S4 ★ 下载失败 -> 回调拿到 ok=false 和原因（调用方据此画占位块）",
      ev('_G.IMFAIL and _G.IMFAIL.ok == false') is True,
      ev('tostring(_G.IMFAIL and _G.IMFAIL.err)'))

check("S4b ★ 失败被记进负缓存（不会每帧重试同一个坏 URL）",
      ev('_G.IMF:recently_failed("http://h/bad.jpg")') is True)

check("S4c 统计里 failed 加一",
      ev('_G.IMF:stats().failed') == 1, ev('tostring(_G.IMF:stats().failed)'))

# 没有后端时 -> 同步老路
run('_G.IMS = _G.mkim{}')
check("S5 ★★ 没有异步后端 -> 仍用同步老路（stats 里 async=false）",
      ev('_G.IMS:stats().async') is False)

run('_G.IMCALLED = 0')
run('''
_G.IMS2 = _G.IMG.new{
  dir = "/tmp/imctest2",
  exists = function(p) return false end,
  remove = function(p) end,
  now = function() return 0 end,
  fetch  = function(u, p, t) _G.IMCALLED = _G.IMCALLED + 1; return false, "连不上" end,
  decode = function(p) return nil, "no" end,
  log = function(s) end,
}
_G.IMS2:request("http://h/z.jpg")
_G.IMS2:update()
''')
check("S5b 同步模式下确实调了同步 fetch（回退路径真的还活着）",
      ev('_G.IMCALLED') == 1, ev('tostring(_G.IMCALLED)'))

print()
print("=" * 100)
print("T 段（第二十三轮）：自检失败必须**说得出为什么**，而且不许再假设 love 全局存在")
print("=" * 100)

TLOG = "F:/Temp/rgds_t_worker.log"

run(r"""
  _G.tprobe = function(opts)
    _G.TOK, _G.TWHY, _G.TNA = nil, nil, nil
    local n = _G.NA.new(opts or {})
    local ok, why = n:probe()
    _G.TNA, _G.TOK, _G.TWHY = n, ok, why
    return ok
  end
""")

# ---------------------------------------------------------------- 面包屑
run('_G.TH.wlog = "%s"' % TLOG)
run('_G.TH.crumbs = "love 全局=nil | love.thread=两条路都不通\\n"')
run('_G.TH.hello = nil; _G.TH.ping_only = false; _G.TH.thread_err = nil')
check("T1 先确认这种配置下自检确实不过",
      ev('_G.tprobe{ worker_log = "%s" }' % TLOG) is False, ev("_G.TWHY"))
check("T2 ★★★ 自检失败时，worker 写在**盘上**的面包屑必须出现在 why 里 —— "
      "「通道不通」时它是唯一还能把真相带回来的路",
      "两条路都不通" in str(ev("_G.TWHY")), ev("_G.TWHY"))

# ---------------------------------------------------------------- getError
run('_G.TH.thread_err = "attempt to index a nil value (global love)"')
run('_G.tprobe{ worker_log = "%s" }' % TLOG)
check("T3 ★★ 线程自己抛的错（Thread:getError）也要进 why —— "
      "「线程连启动都没走到」时面包屑是空的，只有这一条有内容",
      "attempt to index" in str(ev("_G.TWHY")), ev("_G.TWHY"))

# ---------------------------------------------------------------- 两段式
run('_G.TH.thread_err = nil; _G.TH.ping_only = true; _G.TH.hello = _G.HELLO_OK')
run('_G.tprobe{ worker_log = "%s" }' % TLOG)
check("T4 ★★★ ping 到了、hello 没到 -> why 必须说清「卡在 require 上」",
      "卡在 require" in str(ev("_G.TWHY")), ev("_G.TWHY"))

run('_G.TH.ping_only = false; _G.TH.hello = nil')
run('_G.tprobe{ worker_log = "%s" }' % TLOG)
check("T5 ★★★ 而且要与「连 ping 都没回来」**分开报** —— "
      "「线程没起来」和「线程起来了但 require 崩了」的修法完全不同",
      "根本没跑起来" in str(ev("_G.TWHY")) and "卡在 require" not in str(ev("_G.TWHY")),
      ev("_G.TWHY"))

# ---------------------------------------------------------------- 结构性
WC = str(ev("_G.TH.last_code"))
check("T6 ★★★ worker 不再假设 love 全局存在：必须自带 require 优先 + 全局兜底"
      "（原来就是假设「love 一定在」，一旦不成立就当场死掉、一个字都不回）",
      'require, "love." .. name' in WC and 'rawget(_G, "love")' in WC, "")
check("T7 ★★★ worker 必须用**原生 io** 写面包屑（与 channel 完全无关的那条路）",
      "io.open(RGDS_WLOG" in WC, "")
check("T8 ★★ worker 必须把主循环整体包在 pcall 里（崩了也要留死因在面包屑上）",
      "pcall(main)" in WC and "worker 主循环崩了" in WC, "")

IP, IH = WC.find('"ping"'), WC.find('"hello"')
check("T9 ★★★ 必须是「先推极简 ping、再推完整 hello」—— 顺序反了就又"
      "把「通道不通」和「require 不通」混成一句话",
      IP > 0 and IH > 0 and IP < IH, "ping@%s hello@%s" % (IP, IH))

check("T10 ★★ 面包屑路径是用 string.format(%q) 注入的，不是手拼引号 —— "
      "手拼很容易拼出一个「语法就错了」的 worker，而那种失败看起来跟老 bug 一模一样",
      WC.startswith('local RGDS_WLOG = "') and TLOG in WC,
      WC.split("\n")[0][:70])

# ---------------------------------------------------------------- reprobe
run('_G.TH.wlog = nil; _G.TH.crumbs = nil; _G.TH.ping_only = false')
run('_G.TH.hello = nil; _G.TH.thread_err = nil')
check("T11a 先让它失败", ev("_G.tprobe{}") is False and ev("_G.TNA.state") == "fail",
      ev("_G.TNA.state"))

# ★★ 包一层只回一个值：lupa 开了 unpack_returned_tuples，
#    直接 `ev("_G.TNA:reprobe()")` 拿到的是 (True, "ok") 这个 tuple，
#    拿它跟 True 比永远不等 —— 那是一条**永远绿不了 / 永远红着**的假断言。
run(r"""
  _G.treprobe = function()
    _G.TWHY = nil
    local ok, why = _G.TNA:reprobe()
    _G.TWHY = why
    return ok
  end
""")
run(r"""
  -- ★ 在 Lua 侧数：`ev("_G.TH.pushed")` 拿到的是 lupa 的 LuaTable，
  --   直接迭代拿不到元素（test_suwayomi 里专门有个 lua_list() 就是为这个）。
  _G.TH.quit_count = function()
    local n = 0
    local q = _G.TH.pushed or {}
    for i = 1, #q do if q[i] == "quit" then n = n + 1 end end
    return n
  end
""")
run("_G.TH.pushed = {}")
run('_G.TH.hello = _G.HELLO_OK')
check("T11 ★★★ reprobe 能把失败的探测**救回来** —— 原来 fail 是终审，"
      "启动那一次没赶上就整局退化成同步请求（= 实机的「触摸锁死」）",
      ev("_G.treprobe()") is True, ev("_G.TWHY"))

# ★ 次序很重要：quit 是在 reprobe **里面**推的，所以要在它之后才读记账。
QUITS = ev("_G.TH.quit_count()")
check("T12 ★★ reprobe 会先把旧 worker 赶走（每个都推一条 quit）—— "
      "不赶走的话它们会继续吃新提交的请求（两个工人抢一个活），"
      "而且它们带着旧假设跑起来了",
      QUITS == 3, "quit x %d" % QUITS)
check("T13 ★★ 成功路径的 worker 数还是 3（两段式探测没让它多起线程）",
      ev("_G.TNA:stats().workers") == 3, ev("_G.TNA:stats().workers"))
check("T14 ★★ 诊断里能看出 ping 通没通 —— 这就是把两种病分开的那个量",
      ev("_G.TNA:stats().saw_ping") is True, ev("_G.TNA:stats().saw_ping"))

# ------------------------------------------------- 结构性反回归（另两个文件）
# ★ `src()` 返回的是**路径**，不是内容（我第一版把它当内容用了，
#   于是八条结构性断言全部报"找不到" —— 假红）。
S = open(src("suwayomi.lua"), "rb").read().decode("utf-8")
IC = open(src("imagecache.lua"), "rb").read().decode("utf-8")
N  = open(src("net_async.lua"), "rb").read().decode("utf-8")

# ★ 第二十四轮：预算是**两个来源** —— 异步 20 秒、同步 6 秒
#   （同步请求阻塞主线程、中断不了，只能压短）。
#   判据因此不能再绑死 "PAGE_BUDGET - spent" 这一个字面量，
#   要跟到**意图**上：有预算常量、有"剩余 = 预算 - 已花"这个减法。
check("T15 ★★★ 取图片列表必须有**总预算** —— 4 次 x 30 秒 = 120 秒不动的画面，"
      "实机原话「四次尝试…触摸页面锁死」",
      "local PAGE_BUDGET" in S
      and "local left  = budget - spent" in S
      and "local budget   = syncing and SYNC_PAGE_BUDGET or PAGE_BUDGET" in S, "")
check("T16 ★★★ 单次超时必须 = **剩余预算**（写死 30 秒的话「服务端就是慢」"
      "第一次就把预算吃光，而屏幕上那句话完全看不出区别）",
      "timeout = math.max(PAGE_MIN, left)," in S, "")
check("T17 ★★ 预算用尽必须回 stop —— 不回的话后面每一步还会各等一次超时，"
      "等于没设预算",
      "budget_out = true" in S and "ok = false, stop = true" in S, "")
check("T18 ★★★ 图片缓存必须有**字节上限** —— 24 张 720x4200 长条图 = 290 MB 纹理，"
      "掌机内存与 GPU 共享，这就是「整个系统很卡」",
      "DEFAULT_MAX_BYTES" in IC and "self.bytes_mem > self.max_bytes" in IC, "")
check("T19 ★★ 字节计数必须与表同生共死（只减表不减计数 -> 每加一张都误判超限 -> 图总是黑的）",
      "function Cache:_forget" in IC and "self.bytes_mem = self.bytes_mem - n" in IC, "")
check("T20 ★★ 异步没生效时把单张图片的超时砍半"
      "（同步路径下 8 秒 = 8 秒不动的画面，一页一页叠起来就是「整个系统很卡」）",
      "timeout = dl and 8 or 4," in S, "")
check("T21 ★★ 异步状态必须**上屏**（原来只写在日志里，用户看不到、我们也对不上，"
      "查了两轮）",
      '"异步：" .. tostring(self.async_why' in S, "")
check("T22 ★★ 报告里也要写异步状态与计数（报告是唯一带得回来的东西）",
      'put("异步网络 : "' in S and 'put("异步计数 : 提交 "' in S, "")

# ---------------------------------------------------------------- 取消之后
# ★★ 第二十四轮：宿主按【取消】时会调 abandon()。这三件事必须同时成立：
#    ① 在途的被丢掉；② 丢掉的数量回报；③ **被放弃的请求回来时不再堆积**。
#    ③ 尤其重要：协程已经随任务一起被扔了，没人会来 take，
#       那些结果只会在 done 表里一直涨，还假装"这一帧收到了东西"。
print()
print("=" * 100)
print("W. abandon()：宿主取消之后，在途结果不许再堆积（第二十四轮）")
print("=" * 100)

run('_G.TH.hello = _G.HELLO_OK; _G.TH.ping_only = false; _G.TH.thread_err = nil; _G.TH.wlog = nil')
run('_G.TW = _G.NA.new{}; _G.TW:probe()')
check("W0 前置：假后端自检通过（否则下面的 submit 会直接返回 nil，测的就是别的事了）",
      ev('_G.TW:available()') is True, ev('tostring(_G.TW.why)'))

run('_G.WA = _G.TW:submit{ url="http://h/a" }')
run('_G.WB = _G.TW:submit{ url="http://h/b" }')
check("W1 两个请求在途", ev('_G.TW:waiting()') == 2, ev('tostring(_G.TW:waiting())'))

run('_G.WQ = _G.TW:abandon()')
check("W2 ★★★ abandon() 把在途的全部丢掉，并回报丢了几件",
      ev('_G.WQ') == 2, ev('tostring(_G.WQ)'))
check("W3 在途计数归零", ev('_G.TW:waiting()') == 0, ev('tostring(_G.TW:waiting())'))

run('_G.TH.push_res{ t="done", id=_G.WA, ok=true, status=200, body="LATE" }')
run('_G.WPN = _G.TW:poll()')
check("W4 ★★★ 被放弃的请求回来时不再登记进 done（否则 done 表永远涨）",
      ev('_G.TW:take(_G.WA)') is None, ev('tostring(_G.TW:take(_G.WA))'))
check("W5 ★★ 也不算成「这一帧收到了东西」",
      ev('_G.WPN') == 0, ev('tostring(_G.WPN)'))
check("W6 ★★ recv 计数也不涨 —— 它只该数真正认领了的回件",
      ev('_G.TW:stats().recv') == 0, ev('tostring(_G.TW:stats().recv)'))

# 对照：没被放弃的件照样要能收到（否则 abandon 变成"把整条路关掉"）
run('_G.WC = _G.TW:submit{ url="http://h/c" }')
run('_G.TH.push_res{ t="done", id=_G.WC, ok=true, status=200, body="OK3" }')
run('_G.WPN2 = _G.TW:poll()')
check("W7 ★★★ 对照：正常在途的请求照样能收到（abandon 只丢「被放弃的」，不是把路关掉）",
      ev('_G.WPN2') == 1 and ev('_G.TW:stats().recv') == 1
      and str(ev('_G.TW:take(_G.WC).body')) == "OK3",
      "poll=%s recv=%s" % (ev('tostring(_G.WPN2)'), ev('tostring(_G.TW:stats().recv)')))

# ★ 守门：别再把 why 定义成**方法**。
#   实例字段 self.why 会遮蔽 metatable 上的 M:why，`inst:why()` 必炸
#   （我自己写上面的 W0 时就这么炸了一次）。
check("W8 ★★ net_async 不许再把 why 定义成方法 —— 它和字段 self.why 撞名，"
      "在实例上永远被遮蔽（调用必炸）。要读原因用实例字段或 stats().why",
      "function M:why(" not in N, "")

print()
print("=" * 100)
if FAIL == 0:
    print("全部 %d 项通过 ✓" % OK)
else:
    print("通过 %d，失败 %d：" % (OK, FAIL))
    for f in FAILED:
        print("   XX " + f)
print("=" * 100)

sys.exit(1 if FAIL else 0)
