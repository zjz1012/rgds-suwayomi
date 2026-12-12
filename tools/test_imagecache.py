#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 imagecache.lua —— 图片下载 / 解码 / 缓存。

为什么这一层必须测
================
它是本项目里**唯一既碰网络又碰图形**的模块，而这两样离线都没有。
所以逻辑全是注入出来的替身跑的，但被验证的东西是真代码：

    * 缓存键稳定吗？同一 URL 换一台机器换一个 Lua 版本，键会变吗？
      （变了 = 缓存永远命中不了，而且**完全不报错**，只是每次都重下）
    * 负缓存生效吗？失败的 URL 会不会每帧重试、把队列堵死？
    * 每帧预算生效吗？一次排 10 张，会不会一口气全做掉、界面卡死？
    * 0 字节的残骸文件会不会被当成"已缓存"，然后每次解码都失败？
    * 解码失败的那份会不会留在磁盘上，永远占着预算反复失败？
    * 内存上限到了会不会丢最旧的？

这些问题的共同点是：**在屏幕上都不报错**，只是慢、或者封面串了。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "imagecache.lua")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
package.preload["imagecache"] = assert(loadfile("__SRC__"))
_G.IC = require("imagecache")

-- ---------------------------------------------------------------------------
-- 基础设施替身：一张"假磁盘" + 一个可控的抓取器 + 一个可控的解码器
-- ---------------------------------------------------------------------------
_G.DISK = {}            -- path -> 字节数（0 表示残骸）
_G.ORDER = {}           -- 磁盘上文件的顺序（旧 -> 新）；★ 第二十六轮：list_dir 靠它
_G.REMOVED = {}         -- 记录被删掉的 path
_G.REMOVE_OK = true     -- false = "删了但其实没删掉"（真机上真发生过）
_G.LSDIR = nil          -- nil = 由 DISK/ORDER 生成；"fail" = 列不出来；表 = 直接用
_G.LSCHED = 0           -- list_dir 被调用几次（"每会话只清一次"靠它断言）
_G.RELEASED = 0         -- 假图被 release 了几次（第二十六轮）
_G.FETCHED = {}         -- 记录抓过的 url
_G.FETCH_OK = true
_G.FETCH_ERR = "模拟抓取失败"
_G.FETCH_BODY = "IMAGEDATA"

_G.DECODE_OK = true
_G.DECODE_ERR = "模拟解码失败"
_G.DECODED = {}         -- 记录解码过的 path

_G.NOW = 1000

-- ★★ 第二十六轮：列目录也必须是**注入**的 ——
--   离线测试里绝不能起 shell 进程（真实现是 io.popen("ls -lrt ...")）。
--   _G.LSDIR = nil  -> 按 DISK/ORDER 生成（就像真有一块盘）
--   _G.LSDIR = "fail" -> 模拟"列不出来"（io.popen 被禁 / 目录不存在）
--   _G.LSDIR = 表   -> 直接用这张表
function _G.mklist()
  return function(dir)
    _G.LSCHED = _G.LSCHED + 1
    if _G.LSDIR == "fail" then return nil, "替身：列不出目录" end
    if type(_G.LSDIR) == "table" then return _G.LSDIR end
    local out = {}
    for i = 1, #_G.ORDER do
      local p = _G.ORDER[i]
      if _G.DISK[p] ~= nil and p:sub(1, #dir + 1) == dir .. "/" then
        out[#out + 1] = { name = p:sub(#dir + 2), size = _G.DISK[p] }
      end
    end
    return out
  end
end

--- 往"假磁盘"上放一个文件（放进来的顺序 = 旧 -> 新）
function _G.mkdisk(path, size)
  _G.DISK[path] = size
  _G.ORDER[#_G.ORDER + 1] = path
end

function _G.mk(opts)
  opts = opts or {}
  local o = {
    dir    = "/cache",
    exists = function(p) local n = _G.DISK[p]; return n ~= nil and n > 0 end,
    -- ★★ 第二十六轮：**删除要如实回报**。原来无条件把表项置空、
    --   连返回值都没有 —— 于是"删了 200 个"这句话永远无法被验证。
    remove = function(p)
      _G.REMOVED[#_G.REMOVED + 1] = p
      if not _G.REMOVE_OK then return nil, "替身：删不掉" end
      if _G.DISK[p] == nil then return nil, "替身：本来就没有" end
      _G.DISK[p] = nil
      return true
    end,
    list_dir = _G.mklist(),
    now    = function() return _G.NOW end,
    fetch  = function(url, dest)
                _G.FETCHED[#_G.FETCHED + 1] = url
                if not _G.FETCH_OK then return false, _G.FETCH_ERR end
                _G.DISK[dest] = #_G.FETCH_BODY
                return true
              end,
    decode = function(path)
                _G.DECODED[#_G.DECODED + 1] = path
                if not _G.DECODE_OK then return nil, _G.DECODE_ERR end
                return { getWidth = function() return 800 end,
                         getHeight = function() return 1200 end,
                         tag = path,
                         -- ★★ 第二十六轮：假图也要能被 release，
                         --   否则"有没有真的还内存"这件事没法断言。
                         release = function() _G.RELEASED = _G.RELEASED + 1 end }
              end,
  }
  for k, v in pairs(opts) do o[k] = v end
  return _G.IC.new(o)
end

-- ---------------------------------------------------------------------------
-- ★★ 真空区：**默认** fetch / **默认** decode 的探针
--   为什么非测不可：这两个"真实现"紧挨着注入缝（opts.fetch / opts.decode），
--   旁边全是被测过的假件，于是它自己**一行都不会被执行**。
--   上一次就是这么翻车的：默认 fetch 把 net 的返回值顺序写反了
--   （net 返回 (ok, status, body, err)，老代码写成 body, status, err = ...），
--   于是 body 拿到布尔 ok、`f:write(body)` 每张图都崩 —— 而当时全套单测全绿。
-- ---------------------------------------------------------------------------
_G.NET_CALLS = { get = {}, get_with = {} }
_G.NET_RET   = { get = { true, 200, "BODYBYTES" },
                 get_with = { true, 200, "BODYBYTES" } }
_G.FAKENET = {
  get = function(url, timeout)
    local c = _G.NET_CALLS.get
    c[#c + 1] = { url = url, timeout = timeout }
    local r = _G.NET_RET.get
    return r[1], r[2], r[3], r[4]
  end,
  get_with = function(url, headers, timeout)
    local c = _G.NET_CALLS.get_with
    c[#c + 1] = { url = url, headers = headers, timeout = timeout }
    local r = _G.NET_RET.get_with
    return r[1], r[2], r[3], r[4]
  end,
}
package.preload["net"] = function() return _G.FAKENET end

--- 真磁盘 + **真**默认 fetch 的缓存（只有 H 组用）
--- ★ decode 仍然注入假的：离线环境没有 love，真解码器测不了；
---   这一组要盯的是"抓取 → 落盘 → 交给解码器"那条链。
function _G.mkreal(dir, opts)
  local o = {
    dir = dir,
    exists = function(p)
      local f = io.open(p, "rb")
      if not f then return false end
      local n = f:seek("end"); f:close()
      return n ~= nil and n > 0
    end,
    remove = function(p)
      _G.REMOVED[#_G.REMOVED + 1] = p
      local ok = os.remove(p)
      return ok ~= nil
    end,
    list_dir = _G.mklist(),     -- ★★ 第二十六轮：真磁盘版**也不许**起 shell 进程
    now    = function() return _G.NOW end,
    decode = function(path)
      _G.DECODED[#_G.DECODED + 1] = path
      if not _G.DECODE_OK then return nil, _G.DECODE_ERR end
      return { getWidth = function() return 800 end,
               getHeight = function() return 1200 end, tag = path }
    end,
  }
  for k, v in pairs(opts or {}) do o[k] = v end
  return _G.IC.new(o)
end
"""

L.execute(STUB.replace("__SRC__", SRC.replace("\\", "/")))
print("模块加载成功")
print()

results = []


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<58} {actual!r} (期望 {expected!r})")
    return ok


def assert_true(name, cond, detail=""):
    # ★★★ 第二十四~二十六轮连续抓到的假绿：把 Lua 片段**裸字符串**传给 cond，
    #   Python 里非空串恒真 -> 这条断言永远绿。同类错误就在这里当场炸掉。
    if isinstance(cond, str):
        raise TypeError("assert_true 的 cond 是字符串（恒真！）：%s = %r" % (name, cond))
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<58} {detail}")
    return bool(cond)


def run(lua):
    L.execute(lua)


def ev(expr):
    return L.eval(expr)


def fresh(extra=""):
    run("""
      _G.DISK = {}; _G.FETCHED = {}; _G.DECODED = {}
      _G.ORDER = {}; _G.REMOVED = {}
      _G.FETCH_OK = true; _G.DECODE_OK = true; _G.NOW = 1000
      _G.REMOVE_OK = true; _G.LSDIR = nil; _G.LSCHED = 0; _G.RELEASED = 0
    """)
    run("_G.C = mk(%s)" % extra)


U1 = "http://192.0.2.10:4567/api/v1/manga/12/thumbnail"
U2 = "http://192.0.2.10:4567/api/v1/manga/13/thumbnail"


# ===========================================================================
print("=" * 100)
print("A. 缓存键：必须稳定、且不同 URL 不撞（撞了的表现是「这本显示另一本的封面」）")
print("=" * 100)

fresh("")

k1 = ev('IC.hash("%s")' % U1)
assert_eq("A1 键是 16 位十六进制（两个 32 位拼成 64 位）", len(k1), 16)
assert_true("A2 键只含十六进制字符", all(c in "0123456789abcdef" for c in k1), k1)
assert_eq("A3 ★ 同一 URL 每次都是同一个键", ev('IC.hash("%s")' % U1), k1)
assert_true("A4 不同 URL 键不同", ev('IC.hash("%s")' % U2) != k1,
            "%s vs %s" % (k1, ev('IC.hash("%s")' % U2)))
assert_eq("A5 空 URL 不崩", len(ev('IC.hash("")')), 16)
assert_eq("A6 带了查询串也稳定",
         ev('IC.hash("http://h/a.png?v=2")') == ev('IC.hash("http://h/a.png?v=2")'),
         True)

# ★★ 跨实现一致性：在 Python 里按同样的算术独立算一遍再比对。
#   为什么值得这么写：djb2 只乘 33，中间值 < 2^37，double 也不会丢精度 ——
#   所以 LuaJIT(5.1) 和 Lua 5.5 会得到同一个键。
#   哪天有人把它换成"乘一个大质数再取模"（那是 LuaJIT 上会静默溢出、
#   5.5 上不会的写法），两个运行时就会算出不同的键 ——
#   表现是"缓存永远命中不了"，一句错都不报。这条断言就是钉这个的。
def _djb2(data, seed):
    h = seed
    for b in data:
        h = (h * 33 + b) % (2 ** 32)
    return h


_data = U1.encode("utf-8")
_exp = "%08x%08x" % (
    _djb2(_data, 5381),
    (_djb2(_data, 2166136261 % (2 ** 32)) * 33 + len(_data)) % (2 ** 32),
)
assert_eq("A7 ★★ 键值由 Python 独立算一遍比对（换算法会立刻暴露）", k1, _exp)

# 一千个 URL 不撞
run("""
  _G.SEEN = {}
  _G.DUP = 0
  for i = 1, 1000 do
    local h = IC.hash("http://192.0.2.10:4567/img/" .. i .. "/page-1.png")
    if _G.SEEN[h] then _G.DUP = _G.DUP + 1 end
    _G.SEEN[h] = true
  end
""")
assert_eq("A8 一千个相似 URL 零碰撞", ev("_G.DUP"), 0)

assert_eq("A9 扩展名从 URL 里取（便于在卡上认文件）",
         ev('_G.C:path("%s")' % U1), "/cache/%s.img" % k1)
assert_eq("A10 有扩展名就用真的",
         ev('_G.C:path("http://h/a/b.png")'), "/cache/%s.png" % ev('IC.hash("http://h/a/b.png")'))
assert_eq("A11 认不出的扩展名退回 .img",
         ev('_G.C:path("http://h/a/b.php")'), "/cache/%s.img" % ev('IC.hash("http://h/a/b.php")'))
assert_eq("A12 .JPEG 大小写不敏感",
         str(ev('_G.C:path("http://h/a/b.JPEG")')).endswith(".jpeg"), True)


# ===========================================================================
print()
print("=" * 100)
print("★ B. 每帧预算：加载过程中界面必须还能画")
print("=" * 100)

fresh("")
run("""
  for i = 1, 5 do
    _G.C:request("http://h/img/" .. i .. ".png")
  end
""")
assert_eq("B1 5 张都排进队列", ev("_G.C:pending()"), 5)
assert_eq("B2 默认每帧只处理 1 张（= 一次阻塞的网络往返）", ev("_G.C:update()"), 1)
assert_eq("B3 处理完一张，还剩 4 张", ev("_G.C:pending()"), 4)
assert_eq("B4 而且只真下了 1 次", ev("#_G.FETCHED"), 1)
run("for _ = 1, 10 do _G.C:update() end")
assert_eq("B5 多推几帧就把队列清空", ev("_G.C:pending()"), 0)
assert_eq("B6 5 张各下了一次（没有重复下）", ev("#_G.FETCHED"), 5)
assert_eq("B7 队列空了之后 update 不做事", ev("_G.C:update()"), 0)

# budget 可调
fresh("{ budget = 3 }")
run('for i = 1, 5 do _G.C:request("http://h/x/" .. i .. ".png") end')
assert_eq("B8 budget=3 时一帧能处理 3 张", ev("_G.C:update()"), 3)

# 同一 URL 排两次只下一次
fresh("")
run("""
  _G.C:request("http://h/dup.png")
  _G.C:request("http://h/dup.png")
  _G.C:request("http://h/dup.png")
""")
assert_eq("B9 ★ 同一 URL 排三次也只占队列一个位置", ev("_G.C:pending()"), 1)
run("for _ = 1, 3 do _G.C:update() end")
assert_eq("B10 也只真下了一次", ev("#_G.FETCHED"), 1)

# prefer：用户刚点开的那一页优先
fresh("")
run("""
  for i = 1, 4 do _G.C:request("http://h/p" .. i .. ".png") end
  _G.OK = _G.C:prefer("http://h/p4.png")
""")
assert_eq("B11 prefer 找到了目标", ev("_G.OK"), True)
run("_G.C:update()")
assert_eq("B12 ★ prefer 之后先下的是那一张（用户点开的那页不该排在最后）",
         list(ev("_G.FETCHED").values()), ["http://h/p4.png"])


# ===========================================================================
print()
print("=" * 100)
print("★ C. 命中与去重：内存 -> 磁盘 -> 网络")
print("=" * 100)

fresh("")
run('_G.C:request("%s")' % U1)
assert_eq("C1 第一次请求：没命中", ev('_G.C:has_memory("%s")' % U1), False)
run("_G.C:update()")
assert_eq("C2 处理完之后内存里有", ev('_G.C:has_memory("%s")' % U1), True)
assert_eq("C3 stats.hits 还是 0（这次是 miss）", ev("_G.C:stats().hits"), 0)
assert_eq("C4 stats.misses = 1", ev("_G.C:stats().misses"), 1)
assert_eq("C5 stats.decoded = 1", ev("_G.C:stats().decoded"), 1)
assert_eq("C6 stats.fetched = 1", ev("_G.C:stats().fetched"), 1)

# 再来一次：内存命中，且**立刻**回调（不进队列）
run("""
  _G.GOT = nil
  _G.C:request("%s", function(ok, img) _G.GOT = ok end)
""" % U1)
assert_eq("C7 ★ 内存命中时立刻回调（滚动列表反复路过封面不该每帧排队）",
         ev("_G.GOT"), True)
assert_eq("C8 也没有排队", ev("_G.C:pending()"), 0)
assert_eq("C9 hits = 1", ev("_G.C:stats().hits"), 1)
assert_eq("C10 没有重新下", ev("#_G.FETCHED"), 1)

# 新实例（模拟重启进程）：磁盘上已有 -> 直接解码，不再下载
run("""
  _G.MEM = _G.C.memory
  _G.C2 = mk()
  _G.GOT2 = nil
  _G.C2:request("%s", function(ok) _G.GOT2 = ok end)
  _G.C2:update()
""" % U1)
assert_eq("C11 ★ 进程重启后走磁盘缓存，不再下载", ev("#_G.FETCHED"), 1)
assert_eq("C12 而且解码成功了", ev("_G.GOT2"), True)
assert_eq("C13 stats.fetched 仍为 0（这次一张都没下）", ev("_G.C2:stats().fetched"), 0)

# 尺寸能读到
# ★ 这里用 type() 兜住：变异「size 改回建 {w,h} 表」时 w 会是表，
#   直接 w .. "x" 会抛 Lua 异常把整个测试崩掉（rc≠0 却没有 FAIL 行，
#   变异判据认不出来）。先判类型、给出可读的失败值，断言才能「红」而不是「崩」。
assert_eq("C14 尺寸读到了（阅读器要按它算铺满）—— size 直接返 w, h 两个数",
         ev('(function() local w, h = _G.C:size("%s")'
            '  if type(w) ~= "number" or type(h) ~= "number" then'
            '    return "返的不是两个数：" .. type(w) .. "," .. type(h) end'
            '  return w .. "x" .. h end)()' % U1),
         "800x1200")
assert_eq("C14b ★★ 命中时返回值的**个数**是 2（不再建 {w,h} 表 —— 每帧 5 处调它）",
         ev('select("#", _G.C:size("%s"))' % U1), 2)
assert_eq("C15 没解好的 URL 尺寸是 nil",
         ev('_G.C2:size("http://h/nope.png")'), None)

# ★★ stats() 的 memory 计数必须是 O(1)（n_memory 记账）—— 上屏每帧调它，
#    以前每次 for _ in pairs(self.memory) 全表数一遍（白干活 + 建表）。
#    这里把 pairs 换成计数器：stats() 一次都不许遍历 memory 表。
assert_true("C15c ★★ stats() 是 O(1)：不 pairs 遍历 memory（张数已记账，值还对）",
            ev('''
              (function()
                local real_pairs = pairs
                local n = 0
                pairs = function(t)
                  if t == _G.C.memory then n = n + 1 end
                  return real_pairs(t)
                end
                local st = _G.C:stats()
                pairs = real_pairs
                return (n == 0) and (st.memory == 1)
              end)()
            '''),
            "（pairs 计数或 memory 计数不对）")


# ===========================================================================
print()
print("=" * 100)
print("★ D. 失败：要记住、要有落点、不能反复重试把队列堵死")
print("=" * 100)

fresh("")
run("_G.FETCH_OK = false")
run('_G.C:request("%s", function(ok, err) _G.LAST_OK, _G.LAST_ERR = ok, err end)' % U1)
run("_G.C:update()")
assert_eq("D1 抓取失败：回调被叫到，ok=false", ev("_G.LAST_OK"), False)
assert_true("D2 错误里带得上原因", "模拟抓取失败" in str(ev("_G.LAST_ERR")),
            ev("_G.LAST_ERR"))
assert_eq("D3 stats.failed = 1", ev("_G.C:stats().failed"), 1)
assert_eq("D4 ★ 失败被记住（负缓存）", ev('_G.C:recently_failed("%s")' % U1), True)
assert_eq("D5 于是它不再排队", ev('_G.C:request("%s")' % U1), False)
assert_eq("D6 队列里也没有它", ev("_G.C:pending()"), 0)

# 再请求：仍然会回调（调用方要据此画占位块），但不会去重试
run("""
  _G.GOT3 = "unset"
  _G.C:request("%s", function(ok) _G.GOT3 = ok end)
  for _ = 1, 5 do _G.C:update() end
""" % U1)
assert_eq("D7 ★ 负缓存期间回调照样给（否则占位块永远不知道要显示）",
         ev("_G.GOT3"), False)
assert_eq("D8 而且一次都没重下", ev("#_G.FETCHED"), 1)

# 过了重试窗口 -> 放行
run("_G.NOW = 1000 + 61")
assert_eq("D9 ★ 过了 retry_after 就放行（网络恢复了要能自己好）",
         ev('_G.C:recently_failed("%s")' % U1), False)
run("_G.FETCH_OK = true")
run('_G.C:request("%s")' % U1)
assert_eq("D10 放行后重新排队", ev("_G.C:pending()"), 1)
run("_G.C:update()")
assert_eq("D11 这次成功了", ev('_G.C:has_memory("%s")' % U1), True)

# 解码失败：必须删掉磁盘那份
fresh("")
run("_G.DECODE_OK = false")
run('_G.C:request("%s", function(ok, err) _G.LAST_OK, _G.LAST_ERR = ok, err end)' % U1)
run("_G.C:update()")
assert_eq("D12 解码失败回调报 false", ev("_G.LAST_OK"), False)
assert_true("D13 错误里说明了是解码", "解码" in str(ev("_G.LAST_ERR")), ev("_G.LAST_ERR"))
assert_eq("D14 ★★ 解码失败的那份被从磁盘删掉（否则每次都要重解一遍、永远失败）",
         ev('_G.DISK[_G.C:path("%s")]' % U1), None)

# 0 字节残骸
fresh("")
run('_G.DISK[_G.C:path("%s")] = 0' % U1)
run("_G.GOT4 = 'unset'")
run('_G.C:request("%s", function(ok) _G.GOT4 = ok end)' % U1)
run("_G.C:update()")
assert_eq("D15 ★★ 0 字节残骸不当成「已缓存」（上一次下载中断的产物）",
         ev("#_G.FETCHED"), 1)
assert_eq("D16 而是重新下一遍并成功", ev("_G.GOT4"), True)


# ===========================================================================
print()
print("=" * 100)
print("E. 内存上限：LRU 丢最旧的")
print("=" * 100)

fresh("{ max_memory = 3 }")
run("""
  for i = 1, 5 do
    _G.C:request("http://h/m" .. i .. ".png")
    _G.C:update()
  end
""")
assert_eq("E1 塞了 5 张，内存里只留 3 张", ev("_G.C:stats().memory"), 3)
assert_eq("E2 最旧的被丢了", ev('_G.C:has_memory("http://h/m1.png")'), False)
assert_eq("E3 最新的留着", ev('_G.C:has_memory("http://h/m5.png")'), True)
run("_G.C:drop('http://h/m5.png')")
assert_eq("E4 可以手动丢一张", ev('_G.C:has_memory("http://h/m5.png")'), False)
run("_G.C:clear_memory()")
assert_eq("E5 一键清空", ev("_G.C:stats().memory"), 0)


# ===========================================================================
print()
print("=" * 100)
print("F. 健壮性：坏输入不许把更新循环带走")
print("=" * 100)

fresh("")
run('_G.C:request("")')
assert_eq("F1 空 URL 不崩、不排队，但会回调 false", ev("_G.C:pending()"), 0)
run('_G.C:request(nil)')
assert_eq("F2 nil URL 也不崩", ev("_G.C:pending()"), 0)
run('_G.C:request("http://h/x.png", nil)')
assert_eq("F3 不给回调也行", ev("_G.C:pending()"), 1)

# ★ 回调自己抛异常，不能把 update 带走（否则一张坏图卡死整个加载队列）
fresh("")
run("""
  _G.C:request("http://h/bad1.png", function() error("回调自己炸了") end)
  _G.C:request("http://h/good1.png", function(ok) _G.OK2 = ok end)
""")
run("_G.N = _G.C:update()")
assert_eq("F4 ★★ 回调抛异常时 update 仍然正常返回（而且确实处理完了那一张）",
         (ev("_G.N"), ev("#_G.FETCHED")), (1, 1))
run("_G.C:update()")
assert_eq("F5 后面那张照样处理（一张坏图不能堵死队列）", ev("_G.OK2"), True)

# 没有 love 的纯 Lua 环境：默认解码器要给出人话，而不是崩
run("""
  _G.LOVE_SAVED = rawget(_G, "love")
  love = nil
  _G.NOLOVE = IC.new{
    dir = "/cache",
    -- ★★ 第二十六轮：夹具也要跟上 —— 产品代码现在每会话会列一次磁盘目录，
    --   不注入 list_dir 的话，测试会真的去起一个 cmd.exe 跑 ls。
    --   离线测试**绝不碰 IO**。
    list_dir = _G.mklist(),
    exists = function(p) local n = _G.DISK[p]; return n ~= nil and n > 0 end,
    remove = function(p) _G.DISK[p] = nil end,
    fetch  = function(url, dest) _G.DISK[dest] = 16; return true end,
  }
  _G.GOT5 = "unset"
  _G.NOLOVE:request("http://h/nolove.png",
                    function(ok, err) _G.GOT5, _G.GOT5E = ok, err end)
  _G.NOLOVE:update()
  love = _G.LOVE_SAVED
""")
assert_eq("F6 ★ 没有 love 时解码失败（不崩），并给出人能看懂的原因",
         ev("_G.GOT5"), False)
assert_true("F7 原因里点名是 love 不可用",
            "love" in str(ev("_G.GOT5E")).lower(), ev("_G.GOT5E"))

# reset_stats
fresh("")
run('_G.C:request("http://h/r1.png"); _G.C:update(); _G.C:request("http://h/r1.png")')
assert_true("F8 reset_stats 前有计数", ev("_G.C:stats().hits") + ev("_G.C:stats().decoded") > 0)
run("_G.C:reset_stats()")
st = ev("_G.C:stats()")
assert_eq("F9 reset_stats 把计数清零（内存内容不清）",
         (st.hits, st.misses, st.failed, st.decoded, st.fetched), (0, 0, 0, 0, 0))
assert_eq("F10 但内存里的图还在", ev('_G.C:has_memory("http://h/r1.png")'), True)


# ===========================================================================
print()
print("=" * 100)
print("★ G. 格式嗅探：本机 LÖVE 11.5 **没有 WebP 解码器**，必须提前认出来")
print("=" * 100)
# ★★ 背景（2026-09-20 实机取证）：
#   本机 liblove-11.5.so 里能解的就 JPEG / PNG / QOI / BMP / TGA ——
#   整份二进制里搜 "webp" / "VP8" / "libwebp" **一字不中**。
#   而 Suwayomi 默认把章节页以 image/webp 吐出来，于是每一页都解不开，
#   P0-4（翻页）直接卡死，报的还是一句看不懂的 "Could not decode ..."。
#   修法是让服务端转码（api.M.PAGE_FORMAT = "image/jpeg"），
#   但这一层必须再留一步守门：万一还是 WebP，要报一句能照着修的人话。

import tempfile

SNIFF = tempfile.mkdtemp(prefix="rgds_sniff_").replace("\\", "/")


def put(name, data):
    p = os.path.join(SNIFF, name)
    with open(p, "wb") as f:
        f.write(data)
    return p.replace("\\", "/")


P_WEBP = put("a.webp", b"RIFF\x20\x00\x00\x00WEBPVP8 ")
P_JPEG = put("b.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00")
P_PNG = put("c.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
P_GIF = put("d.gif", b"GIF89a\x01\x00\x01\x00\x00\x00")
P_BMP = put("e.bmp", b"BM\x36\x00\x00\x00\x00\x00\x00\x00")
P_QOI = put("f.qoi", b"qoif\x00\x00\x00\x40\x00\x00\x00\x40")
P_JUNK = put("g.bin", b"\x00\x01\x02\x03not an image at all")

assert_eq("G1 ★★ WebP 被认出来（本机解不了它，认不出来就只能报一句看不懂的错）",
          ev('IC.sniff_image("%s")' % P_WEBP), "webp")
assert_eq("G2 JPEG 认出来了", ev('IC.sniff_image("%s")' % P_JPEG), "jpeg")
assert_eq("G3 PNG 认出来了", ev('IC.sniff_image("%s")' % P_PNG), "png")
assert_eq("G4 GIF 认出来了", ev('IC.sniff_image("%s")' % P_GIF), "gif")
assert_eq("G5 BMP 认出来了", ev('IC.sniff_image("%s")' % P_BMP), "bmp")
assert_eq("G6 QOI 认出来了（liblove 支持它）",
          ev('IC.sniff_image("%s")' % P_QOI), "qoi")
assert_eq("G7 认不出来时返回 '?'（不假装认识、也不崩）",
          ev('IC.sniff_image("%s")' % P_JUNK), "?")
assert_eq("G8 文件打不开时返回 nil 而不是崩",
          ev('IC.sniff_image("/no/such/file.png")'), None)

# ---------------------------------------------------------------------------
# ★★ G9~ 默认解码器：WebP / GIF 必须**在撞 newImageData 之前**就被挡住。
#   为什么"提前挡"重要：newImageData 对 WebP 只回一句 "Could not decode ..."，
#   用户拿着这句话完全不知道下一步该做什么；而"服务端没按 format=image/jpeg
#   转码"是一句能直接照着修的话。
# ---------------------------------------------------------------------------
run("""
  _G.LOVE_SAVE = rawget(_G, "love")
  _G.DECODE_TRY = {}
  _G.REMOVED = {}
  love = {
    image = { newImageData = function(p)
                _G.DECODE_TRY[#_G.DECODE_TRY + 1] = p
                return { getWidth = function() return 4 end,
                         getHeight = function() return 4 end } end },
    graphics = { newImage = function(d) return d end },
  }
  _G.CW = IC.new{
    dir    = "%s",
    list_dir = _G.mklist(),     -- ★★ 第二十六轮：同上，夹具不许起 shell 进程
    now    = function() return _G.NOW end,
    exists = function(p) return true end,       -- 强制走"磁盘上已有 -> 解码"
    remove = function(p)
      _G.REMOVED[#_G.REMOVED + 1] = p
      return true               -- ★★ 第二十六轮：删除要如实回报
    end,
  }
""" % SNIFF)

# 把真内容摆到这一层**自己算出来**的路径上（路径是 hash 出来的，从外面猜不到）
for _p, _d in ((str(ev('_G.CW:path("http://h/w.webp")')), b"RIFF\x20\x00\x00\x00WEBPVP8 "),
               (str(ev('_G.CW:path("http://h/g.gif")')), b"GIF89a\x01\x00\x01\x00"),
               (str(ev('_G.CW:path("http://h/j.jpg")')), b"\xff\xd8\xff\xe0\x00\x10JFIF")):
    with open(_p, "wb") as _f:
        _f.write(_d)

run('_G.CW:request("http://h/w.webp", function(ok, err) _G.GOTW, _G.GOTWE = ok, err end)')
run("_G.CW:update()")
assert_eq("G9 ★★ WebP 在这一层就被挡住（不把看不懂的解码错抛给上层）",
          ev("_G.GOTW"), False)
assert_true("G10 ★★ 原因里点明是 WebP，并指向 format=image/jpeg —— 照着这句就能修",
            "WebP" in str(ev("_G.GOTWE"))
            and "format=image/jpeg" in str(ev("_G.GOTWE")), ev("_G.GOTWE"))
assert_eq("G11 ★ 而且解码器**根本没被调用**（认出来就停，不去撞 newImageData）",
          ev("#_G.DECODE_TRY"), 0)
assert_eq("G12 ★ 解不了的那份被删掉（不删就每次重解一遍、永远失败）",
          ev("#_G.REMOVED"), 1)

run('_G.CW:request("http://h/g.gif", function(ok, err) _G.GOTG, _G.GOTGE = ok, err end)')
run("_G.CW:update()")
assert_eq("G13 ★ GIF 也提前挡掉（LÖVE 11.5 只读第一帧，本包没启用它）",
          ev("_G.GOTG"), False)
assert_true("G14 原因里说了是 GIF", "GIF" in str(ev("_G.GOTGE")), ev("_G.GOTGE"))

run('_G.CW:request("http://h/j.jpg", function(ok) _G.GOTJ = ok end)')
run("_G.CW:update()")
assert_eq("G15 ★★ JPEG 能过 —— 服务端按 format=image/jpeg 转码之后这一页就通了",
          ev("_G.GOTJ"), True)
assert_eq("G16 而且这次真的调了解码器", ev("#_G.DECODE_TRY"), 1)
run("love = _G.LOVE_SAVE")


# ===========================================================================
print()
print("=" * 100)
print("★★ H. 默认抓取（真实现）：返回值顺序 / 认证头 / 非 200 / 空正文")
print("=" * 100)
# ★★★ 这一组是本文件的**补盲**。
#   以前所有用例都注入假的 fetch，于是 imagecache.lua 里那个真 fetch
#   —— 紧挨着注入缝的那个函数 —— **一次都没被执行过**。而它把
#   net 的返回值顺序写反了（net 给的是 (ok, status, body, err)，
#   老代码写成 `local body, status, err = net.get(...)`），于是
#   `f:write(body)` 往文件里写布尔值，真机上**每一张图都崩**。
#   在设备上它一直没露头，因为更上游取数错（章节数恒为 0）
#   导致**从来没有请求过任何一张图** —— 直到把书架修对、图片第一次真被请求。

REAL = tempfile.mkdtemp(prefix="rgds_imgreal_").replace("\\", "/")


def wipe():
    """H 组用真磁盘：每个用例前把目录清空（★ 只删本目录内的临时文件）"""
    for f in os.listdir(REAL):
        try:
            os.remove(os.path.join(REAL, f))
        except OSError:
            pass


def net_reset(get_ret='{ true, 200, "BODYBYTES" }', with_ret=None):
    run("_G.NET_CALLS = { get = {}, get_with = {} }")
    run("_G.NET_RET.get = %s" % get_ret)
    run("_G.NET_RET.get_with = %s" % (with_ret or get_ret))


def realcache(opts="{}"):
    wipe()
    run("_G.DECODED = {}")
    run('_G.CR = mkreal("%s", %s)' % (REAL, opts))


# H1 正常路径：body 必须**原样**写进文件
net_reset()
realcache("{}")
run('_G.GOTH = "unset"')
run('_G.CR:request("http://h/ok.png", function(ok) _G.GOTH = ok end)')
run("_G.CR:update()")
assert_eq("H1 ★★★ 默认抓取成功（老代码把返回值顺序搞反，写文件时每张图都崩）",
          ev("_G.GOTH"), True)
assert_eq("H2 ★★★ 文件里就是响应正文 —— 不是 'true'、也不是状态码",
          open(str(ev('_G.CR:path("http://h/ok.png")')), "rb").read(), b"BODYBYTES")
assert_eq("H3 ★★ 落盘走的是 .part + 改名（中途断电不会留下冒充成缓存的半截文件）",
          os.path.exists(str(ev('_G.CR:path("http://h/ok.png")')) + ".part"), False)
assert_eq("H4 ★ 没配认证头时走 get（不硬塞一个空 headers）",
          (ev("#_G.NET_CALLS.get"), ev("#_G.NET_CALLS.get_with")), (1, 0))
assert_eq("H5 超时按构造时给的传下去", ev("_G.NET_CALLS.get[1].timeout"), 8)
assert_eq("H6 落盘之后照常解码成功", ev("_G.CR:stats().decoded"), 1)

# H7 401：图片端点不带认证头就是这个
net_reset(get_ret='{ true, 401, "Unauthorized" }')
realcache("{}")
run('_G.GOT4 = "unset"')
run('_G.CR:request("http://h/401.png", function(ok, err) _G.GOT4, _G.E4 = ok, err end)')
run("_G.CR:update()")
assert_eq("H7 ★ 401 判为失败（不把错误页当图片写进缓存）", ev("_G.GOT4"), False)
assert_true("H8 ★★ 401 的错误里直接点出「图片端点也要认证」—— 这是唯一自动可修的方向",
            "401" in str(ev("_G.E4")) and "认证" in str(ev("_G.E4")), ev("_G.E4"))
assert_eq("H9 失败时磁盘上不留残骸",
          os.path.exists(str(ev('_G.CR:path("http://h/401.png")'))), False)

# H10 正文不是字符串 —— 老 bug 的签名就是"这里拿到一个布尔值"
net_reset(get_ret='{ true, 200, true }')
realcache("{}")
run('_G.GOT5 = "unset"')
run('_G.CR:request("http://h/bool.png", function(ok, err) _G.GOT5, _G.E5 = ok, err end)')
run("_G.CR:update()")
assert_eq("H10 ★★ 正文不是字符串时明确失败（老代码正是把布尔 ok 当 body 往文件里写）",
          ev("_G.GOT5"), False)
assert_true("H11 而且原因说的是「正文」，不是含糊的失败",
            "正文" in str(ev("_G.E5")), ev("_G.E5"))

# H12 空正文
net_reset(get_ret='{ true, 200, "" }')
realcache("{}")
run('_G.GOT6 = "unset"')
run('_G.CR:request("http://h/empty.png", function(ok) _G.GOT6 = ok end)')
run("_G.CR:update()")
assert_eq("H12 空正文也判失败（0 字节本来就会被当成「不存在」，不如现在就报）",
          ev("_G.GOT6"), False)

# H13 ★★ 认证头必须真的传到 net 层 —— 图片端点没有它就是 401
net_reset()
realcache('{ headers = function(url) return { ["Authorization"] = "Basic dTpw" } end }')
run('_G.GOT7 = "unset"')
run('_G.CR:request("http://h/auth.png", function(ok) _G.GOT7 = ok end)')
run("_G.CR:update()")
assert_eq("H13 ★★ 配了认证头就走 get_with（图片端点不带它就是 401）",
          ev("#_G.NET_CALLS.get_with"), 1)
assert_eq("H14 ★★ Authorization 头真的到了 net 层",
          str(ev('_G.NET_CALLS.get_with[1].headers.Authorization')), "Basic dTpw")
assert_eq("H15 参数顺序是 (url, headers, timeout)",
          (str(ev("_G.NET_CALLS.get_with[1].url")),
           ev("_G.NET_CALLS.get_with[1].timeout")), ("http://h/auth.png", 8))
assert_eq("H16 有认证头时不会退回裸 get", ev("#_G.NET_CALLS.get"), 0)
assert_eq("H17 认证头这条路也真的落盘 + 解码成功", ev("_G.GOT7"), True)
assert_eq("H18 ★ M.new 把 headers 存在实例上（排查「认证头配上了没」就看它）",
          ev("_G.CR.headers") is not None, True)

# H19 ★★ 取认证头时抛异常 -> 退化成裸请求，不能把这次下载带走
net_reset()
realcache('{ headers = function(url) error("取认证头时炸了") end }')
run('_G.GOT8 = "unset"')
run('_G.CR:request("http://h/boom.png", function(ok) _G.GOT8 = ok end)')
run("_G.CR:update()")
assert_eq("H19 ★★ 认证头回调抛异常也不致命（退化成裸请求，最多 401）",
          ev("#_G.NET_CALLS.get") + ev("#_G.NET_CALLS.get_with"), 1)
assert_eq("H20 而且照样成功（假 net 给的是 200）", ev("_G.GOT8"), True)

# H21 ★★ headers 返回 nil -> 也走裸 get（不是把 nil 塞进 net）
net_reset()
realcache('{ headers = function(url) return nil end }')
run('_G.CR:request("http://h/nohdr.png")')
run("_G.CR:update()")
assert_eq("H21 ★ headers 返回 nil 时走裸 get（不把 nil 塞给 net）",
          (ev("#_G.NET_CALLS.get"), ev("#_G.NET_CALLS.get_with")), (1, 0))


# ===========================================================================
print()
print("=" * 100)
print("★★★ I. 默认解码（真实现）：绝对路径不能进 newImageData —— 沙箱")
print("=" * 100)
# ★★★ 这是第二处「真空区」，而且这回**真机上确实炸了**。
#   实机 21:02 那轮，章节、页地址、图片格式全对（服务端亲手给的 25 个
#   ?format=image%2Fjpeg 地址），可 14 张图**每一张**都失败，报的是：
#       Could not open file /mnt/mmc/.../cache/092d34bc66d0ed4c.img. Does not exist.
#   而这个文件对 io.open 明明存在 —— 我们刚用它写完。
#
#   真因（LÖVE 11.5 源码 wrap_Image.cpp，逐字核过）：
#       love.image.newImageData 收**字符串**时走
#           filesystem::luax_cangetdata -> luax_getdata
#       也就是按 love.filesystem 的**搜索路径**解析；而缓存目录是
#       launch.sh 在真实文件系统上 mkdir 出来的绝对路径，不在搜索路径里。
#   同理 liblove-11.5.so 里确实有 "Could not open file " 和 "Does not exist."
#   这两段文案 —— 报错点就在那儿。
#
#   为什么这个错特别难认（值得单独记一条）：
#     ① _load_one 第 ③ 步"落盘成功了吗"用的是 io.open → 一路通过；
#     ② 真炸在最后一步，报的却是 "Does not exist"，看着像网络没下来；
#     ③ 失败后 _decode_and_store 还会把这份**好文件**删掉 →
#        cache/ 里只剩 session.json，更像"根本没下载成功"。
#
#   修法照抄字体那条已在真机上跑通的路（skill 9.15）：
#      native io 读字节 → love.filesystem.newFileData(bytes, name) → newImageData
#   为防万一再兜两条（相对路径 / 原始路径），并把三条各自的失败原因一起报出来。
#
#   这一组用一个**仿真 love**：按真机行为"只认 FileData、不认绝对路径"，
#   于是它在旧代码上必红、在新代码上必绿 —— 断言才算承重。


def lua_list(expr):
    r = L.eval("(function() local o = {} for i, v in ipairs(%s) do o[#o+1] = v end return o end)()"
               % expr)
    return [r[i] for i in range(1, len(r) + 1)] if r is not None else []


run(r"""
_G.DCD_CALLS = {}
_G.DCD_LOGS  = {}
_G.DCD_BYTES = nil

--- 造一个"仿真 love"。accept 决定它**只接受哪一路**（复刻真机的挑剔）：
---   "filedata"  只认 FileData（真机就是这个行为）
---   "relpath"   只认相对路径（模拟"源目录里能按名字读到"）
---   "none"      什么都不认
function _G.mklove(accept, source)
  _G.DCD_CALLS = {}
  local function rejected(a)
    error("Could not open file " .. tostring(a) .. ". Does not exist.", 0)
  end
  _G.love = {
    image = {
      newImageData = function(a, b)
        -- 数字形态 = 造空 ImageData（自检要用它造探针）
        if type(a) == "number" then
          _G.DCD_CALLS[#_G.DCD_CALLS + 1] = "blank"
          return { __blank = true,
                   encode = function(self, fmt)
                     return { __filedata = true,
                              getString = function()
                                return "\137PNG\r\n\26\nFAKEPNGDATA"
                              end }
                   end }
        end
        local tag
        if type(a) == "table" and a.__filedata then tag = "filedata"
        elseif type(a) == "string" then tag = "path:" .. a
        else tag = type(a) end
        _G.DCD_CALLS[#_G.DCD_CALLS + 1] = tag
        if accept == "filedata" then
          if type(a) == "table" and a.__filedata then return { __imgdata = true } end
        elseif accept == "relpath" then
          if type(a) == "string" and a:sub(1, 1) ~= "/" then
            return { __imgdata = true }
          end
        end
        rejected(a)
      end,
    },
    filesystem = {
      newFileData = function(bytes, name)
        _G.DCD_BYTES = #bytes
        return { __filedata = true, n = #bytes, name = name }
      end,
      getSource = function() return source or "" end,
    },
    graphics = { newImage = function(d) return { __img = true } end },
  }
end
""")

DCD = tempfile.mkdtemp(prefix="rgds_decode_").replace("\\", "/")
DCD_PATH = DCD + "/page.img"
with open(DCD_PATH, "wb") as _fh:
    _fh.write(b"\xff\xd8\xff\xe0" + b"JPEGPAYLOAD" * 4)   # 真 jpeg 魔数 + 44 字节


def dcd_decode(accept, source=None, path=None):
    run('_G.mklove("%s", %s)' % (accept, '"%s"' % source if source else "nil"))
    run('_G.DCD_C = _G.IC.new{ dir = "%s" }' % DCD)   # 不给 decode -> 走真实现
    run('_G.DCD_IMG, _G.DCD_ERR, _G.DCD_ROUTE = _G.DCD_C.decode("%s")'
        % (path or DCD_PATH))


# ---------------------------------------------------------------------------
# I1~ 首选路：字节 -> FileData -> newImageData
# ---------------------------------------------------------------------------
dcd_decode("filedata")
assert_true("I1 ★★★ 只认 FileData 的机器上照样解出来（旧代码给的是绝对路径，必失）",
            ev("_G.DCD_IMG") is not None, ev("_G.DCD_ERR"))
assert_eq("I2 ★★ 走通的是首选路", str(ev("_G.DCD_ROUTE")), "①字节→FileData")
assert_eq("I3 ★★ 交给 newImageData 的是 FileData，不是路径字符串",
          str(ev("_G.DCD_CALLS[1]")), "filedata")
assert_eq("I4 ★ 只试了一条路就成（后面两条不白试）", ev("#_G.DCD_CALLS"), 1)
assert_eq("I5 ★ FileData 里装的字节数 = 文件真实大小（native io 读的，不受沙箱限制）",
          ev("_G.DCD_BYTES"), 48)

# ---------------------------------------------------------------------------
# I6~ FileData 这条路不通时，退到相对路径
# ---------------------------------------------------------------------------
dcd_decode("relpath", source=DCD)
assert_true("I6 ★ FileData 那条不通时退到相对路径（源目录里能按名字读到）",
            ev("_G.DCD_IMG") is not None, ev("_G.DCD_ERR"))
assert_eq("I7 走通的是相对路径那条", str(ev("_G.DCD_ROUTE")), "②相对路径")
assert_eq("I8 ★ 相对路径真把源目录前缀切掉了（不是原样再喂一遍绝对路径）",
          str(ev("_G.DCD_CALLS[2]")), "path:page.img")
assert_eq("I9 一共试了两条（第二条才通）", ev("#_G.DCD_CALLS"), 2)

# ---------------------------------------------------------------------------
# I10~ 三条都不通：错误必须带上**文件事实**和**每条路失败的原因**
# ---------------------------------------------------------------------------
dcd_decode("none", source=DCD)
assert_eq("I10 三条都不通时返回 nil", ev("_G.DCD_IMG"), None)
assert_true("I11 ★★ 原因里带上了字节数（区分「数据坏」和「路不对」的唯一线索）",
            "48 字节" in str(ev("_G.DCD_ERR")), ev("_G.DCD_ERR"))
assert_true("I12 ★★ 原因里带上了魔术字节结论（这里应该是 jpeg）",
            "jpeg" in str(ev("_G.DCD_ERR")), str(ev("_G.DCD_ERR"))[:160])
assert_true("I13 ★ 三条路各自的失败原因都在 —— 不再只剩一句 Does not exist",
            all(k in str(ev("_G.DCD_ERR")) for k in ("①", "②", "③")),
            str(ev("_G.DCD_ERR"))[:220])
assert_eq("I14 三条路都真的试过了", ev("#_G.DCD_CALLS"), 3)

# ---------------------------------------------------------------------------
# I15~ 文件本身的问题：要一句话说清是"打不开"还是"空的"
# ---------------------------------------------------------------------------
dcd_decode("filedata", path="/no/such/dir/nope.img")
assert_eq("I15 文件不存在 -> 返回 nil", ev("_G.DCD_IMG"), None)
assert_true("I16 ★ 而且说的是「打不开缓存文件（io.open 失败）」，不是含糊的解码失败",
            "io.open" in str(ev("_G.DCD_ERR")), ev("_G.DCD_ERR"))

DCD_EMPTY = DCD + "/empty.img"
open(DCD_EMPTY, "wb").close()
dcd_decode("filedata", path=DCD_EMPTY)
assert_true("I17 ★ 0 字节的文件说「缓存文件是空的」（0 字节残骸是上一个 bug 的签名）",
            "空" in str(ev("_G.DCD_ERR")), ev("_G.DCD_ERR"))

# ---------------------------------------------------------------------------
# I18~ WebP 守门在**阶梯之前**：一个都不许喂给 newImageData
# ---------------------------------------------------------------------------
DCD_WEBP = DCD + "/w.webp"
with open(DCD_WEBP, "wb") as _fh:
    _fh.write(b"RIFF\x20\x00\x00\x00WEBPVP8 ")
dcd_decode("filedata", path=DCD_WEBP)
assert_true("I18 ★★ WebP 在撞 newImageData **之前**就被挡住（阶梯一次都没启动）",
            "WebP" in str(ev("_G.DCD_ERR"))
            and "format=image/jpeg" in str(ev("_G.DCD_ERR")), ev("_G.DCD_ERR"))
assert_eq("I19 而且解码阶梯确实一次都没走", ev("#_G.DCD_CALLS"), 0)

# ---------------------------------------------------------------------------
# I20~ 整条链：假 net -> 真落盘 -> 真解码阶梯
#   这才是实机上失败的那个**组合**：只有网络传输是假的，其余全是真代码。
# ---------------------------------------------------------------------------
net_reset()
run('_G.mklove("filedata")')
run("_G.DCD_LOGS = {}")
run("""
  _G.DCD_FULL = _G.IC.new{ dir = "%s",
                           list_dir = _G.mklist(),   -- ★ 第二十六轮：不起 shell 进程
                           now = function() return _G.NOW end,
                           log = function(s)
                             _G.DCD_LOGS[#_G.DCD_LOGS + 1] = tostring(s)
                           end }
""" % DCD)
run('_G.FULL_OK = "unset"')
run('_G.DCD_FULL:request("http://h/full.jpg", function(ok, e) _G.FULL_OK, _G.FULL_E = ok, e end)')
run("_G.DCD_FULL:update()")
assert_eq("I20 ★★★ 整条链通了（假 net → 真落盘 → 真解码阶梯）—— 实机就是卡在这一步",
          ev("_G.FULL_OK"), True)
assert_eq("I21 ★★ 实例上记下了走通的路（报告/日志里能看到）",
          str(ev("_G.DCD_FULL.decode_route")), "①字节→FileData")
assert_true("I22 ★ 首次成功时日志里报了一句「解码路径」—— 下次不用再拿 14 次失败去反推",
            any("解码路径" in str(x) for x in lua_list("_G.DCD_LOGS")),
            lua_list("_G.DCD_LOGS"))
assert_eq("I23 落盘那份是响应正文本身（不是 'true'、也不是状态码）",
          open(str(ev('_G.DCD_FULL:path("http://h/full.jpg")')), "rb").read(), b"BODYBYTES")

# ---------------------------------------------------------------------------
# I24~ 自检：开机先问一句"解码这条路通不通"
# ---------------------------------------------------------------------------
run('_G.mklove("filedata")')
assert_eq("I24 ★★ 自检通过时返回 nil（「通过」是 nil，不是一句字符串）",
          ev("IC.selfcheck()"), None)

run('_G.mklove("none")')
_w = str(ev("IC.selfcheck()"))
assert_true("I25 ★★ 首选路不可用时自检给出一句能照着查的话（并指向日志里的「解码路径」）",
            "首选解码路" in _w and "相对路径" in _w, _w)

run('_G.DCD_SAVE = rawget(_G, "love"); _G.love = nil')
assert_eq("I26 没有 love 时自检不崩，只说明跳过了",
          str(ev("IC.selfcheck()")), "无 LÖVE/图像模块（跳过）")
run("_G.love = _G.DCD_SAVE")


# ===========================================================================
print()
print("=" * 100)
print("J 组（第二十三轮）：缓存的**字节上限** —— 长条图一张顶三张")
print("=" * 100)
print()
print("实机证据：漫画 13982（偷窥）的页是 720x4200 的长条图。")
print("  720 x 4200 x 4 = 12.1 MB / 张，而原来的上限是 24 **张**")
print("  （不是字节）-> 24 x 12.1 = 290 MB 纹理。掌机的内存和 GPU 是共享的，")
print("  于是用户看到的是「图片队列加载中，然后整个系统很卡」。")

run(r"""
_G.mkjc = function(max_bytes, max_memory, w, h)
  return _G.IC.new{
    dir = "/cachej",
    list_dir = _G.mklist(),     -- ★ 第二十六轮：不起 shell 进程
    max_bytes  = max_bytes,
    max_memory = max_memory or 999,
    exists = function(p) return false end,
    remove = function(p) end,
    now    = function() return _G.NOW end,
    fetch  = function() return false, "x" end,
    decode = function(p) return { getWidth  = function() return w end,
                                  getHeight = function() return h end } end,
    log    = function(s) end,
  }
end
""")

# 100x100 = 40000 字节/张
run('_G.JC = _G.mkjc(100 * 1024, 999, 100, 100)')
run('do local c=_G.JC for i=1,3 do c:_decode_and_store("u"..i, "/p"..i, "网络") end end')
assert_eq("J1 ★★★ 字节上限会把旧的挤掉：3 张 40 KB + 100 KB 上限 -> 只留 2 张"
          "（原来只数条数，长条图就把内存吃穿了）",
          ev("_G.JC:stats().memory"), 2)
assert_eq("J2 ★★ 而且丢的是最旧的那张（LRU 语义没变）",
          ev('_G.JC.memory["u1"] == nil'), True)
assert_eq("J3 ★★ 字节计数跟着表一起退，不是只增不减",
          ev("_G.JC:stats().bytes"), 80000)
assert_eq("J4 ★ 上限值就是传进来的那个（没有偷偷改成别的）",
          ev("_G.JC:stats().max_bytes"), 102400)

# 单张图本身就超上限：那是**正在看的那一页**
run('_G.JC2 = _G.mkjc(10 * 1024, 999, 100, 100)')
run('_G.JC2:_decode_and_store("big", "/big", "网络")')
assert_eq("J5 ★★★ 单张图本身就超上限时**不能把它自己丢掉** —— "
          "720x4200 那种长条图就是这种情况，丢了等于永远看不到这一页",
          ev("_G.JC2:stats().memory"), 1)
assert_eq("J6 ★★ 而且没有死循环（没设 `#order > 1` 这个下界的话这里会转不出来）",
          ev('_G.JC2.memory["big"] ~= nil'), True)

# 计数退回
run('_G.JC2:drop("big")')
assert_eq("J7 ★★ drop 之后字节数归零", ev("_G.JC2:stats().bytes"), 0)
run('_G.JC2:_decode_and_store("big", "/big", "网络")')
run('_G.JC2:_decode_and_store("big", "/big", "网络")')
assert_eq("J8 ★★ 同一个 URL 重解码不会把字节数算两次"
          "（算两次 -> 每次都误判超限 -> 图总是黑的，比不设上限还难查）",
          ev("_G.JC2:stats().bytes"), 40000)
run('_G.JC2:clear_memory()')
assert_eq("J9 ★ clear_memory 也要把计数清零", ev("_G.JC2:stats().bytes"), 0)

# 默认值不许退步
run('_G.JD = _G.mkjc(96 * 1024 * 1024, 24, 800, 1200)')
run('do local c=_G.JD for i=1,24 do c:_decode_and_store("d"..i, "/d"..i, "网络") end end')
assert_eq("J10 ★★ 普通页（800x1200 = 3.84 MB）24 张仍落在 96 MB 之内 —— "
          "新上限不该误伤原来那条「最多 24 张」的行为",
          ev("_G.JD:stats().memory"), 24)

# 长条图：24 张根本放不下，会被压到 7 张左右
run('_G.JE = _G.mkjc(96 * 1024 * 1024, 24, 720, 4200)')
run('do local c=_G.JE for i=1,24 do c:_decode_and_store("e"..i, "/e"..i, "网络") end end')
assert_true("J11 ★★★ 长条图（720x4200 = 12.1 MB/张）24 张会被压到 8 张以内 —— "
            "这就是「整个系统很卡」被治好的那个数",
            ev("_G.JE:stats().memory") <= 8 and ev("_G.JE:stats().bytes") <= 96 * 1024 * 1024,
            "留了 %s 张 / %.1f MB" % (ev("_G.JE:stats().memory"),
                                      ev("_G.JE:stats().bytes") / 1048576.0))


# ===========================================================================
print()
print("=" * 100)
print("X. ★★★ 第二十六轮：磁盘上限 + 显式释放（第二十五轮体检的两条 P1）")
print("=" * 100)


def tblcount(expr):
    r = L.eval("(function() local n = 0 for _ in pairs(%s) do n = n + 1 end return n end)()" % expr)
    return int(r)


# ---------------------------------------------------------------- 每会话只清一次
fresh("")
run("_G.LSCHED = 0")
run("_G.C:update()")
assert_eq("X1 ★★ 第一帧自动清一次磁盘（顺序：先清理，再收件/解码）",
          ev("_G.LSCHED"), 1)
run("_G.C:update(); _G.C:update(); _G.C:update()")
assert_eq("X2 ★★★ 而且**只清一次** —— 它要起一个 shell 进程列目录，绝不能每帧做",
          ev("_G.LSCHED"), 1)
assert_eq("X3 ★ 默认上限就是承诺的 512 MB", ev("_G.C.disk_max"), 512 * 1024 * 1024)
assert_eq("X4 ★ 没清过之前 disk_pruned 是 false（报告据此写「本会话还没清过」）",
          ev("_G.C.disk_pruned"), True)

# ---------------------------------------------------------------- 超上限 -> 删最旧的
fresh("")
run("for i = 1, 10 do _G.mkdisk('/cache/f' .. i .. '.jpg', 1000) end")
r = ev("_G.C:prune_disk(4000)")
assert_eq("X5 ★★★ 10 个 x1000 字节 / 上限 4000 -> 删 6 个（回到 4000 以内）",
          ev("#_G.REMOVED"), 6)
assert_eq("X6 ★★★ 删的是**最旧的**那批（新的留着 —— 用户往回翻还能命中）",
          [str(x) for x in lua_list("_G.REMOVED")],
          ["/cache/f%d.jpg" % i for i in range(1, 7)])
assert_eq("X7 ★★ 记账：删 6 个 / 释放 6000 字节（报告里就靠这两个数）",
          (ev("_G.C:stats().disk_removed"), ev("_G.C:stats().disk_removed_bytes")),
          (6, 6000))
assert_eq("X8 ★ 清完剩下的文件数与字节数也记下来（disk_files / disk_bytes）",
          (ev("_G.C:stats().disk_files"), ev("_G.C:stats().disk_bytes")), (4, 4000))

# 没超上限：一个都不许删
fresh("")
run("for i = 1, 3 do _G.mkdisk('/cache/n' .. i .. '.jpg', 1000) end")
run("_G.C:prune_disk(10 * 1024 * 1024)")
assert_eq("X9 ★★ 没超上限时一个都不删（清理只该在快满时动手）",
          (ev("#_G.REMOVED"), tblcount("_G.DISK")), (0, 3))

# ---------------------------------------------------------------- 该留的不能删
fresh("")
run("for i = 1, 6 do _G.mkdisk('/cache/g' .. i .. '.jpg', 1000) end")
P_G1 = str(ev('_G.C:path("http://h/g1")'))
run('_G.mkdisk("%s", 1000)' % P_G1)
run('_G.C:_decode_and_store("http://h/g1", "%s", "磁盘")' % P_G1)
run("_G.C:prune_disk(0)")          # 上限 0 = 能删的全删
assert_true("X10 ★★★ 内存里正在看的那一页**不许被删**（上限 0 也一样）——"
            "删了它就得重下一遍，而它恰恰是最急的那张",
            ev('_G.DISK["%s"] ~= nil' % P_G1),
            "g1 还在吗：%s" % ev('_G.DISK["%s"] ~= nil' % P_G1))
assert_eq("X11 ★★ 别的都删掉了（上限 0 就是「删到只剩必须留的」）",
          tblcount("_G.DISK"), 1)

# 在途下载的 .part 也不许删
fresh("")
P_X = str(ev('_G.C:path("http://h/x")'))
run('_G.mkdisk("%s.part", 500)' % P_X)
run('_G.C.inflight_dl["http://h/x"] = 77')
run("_G.C:prune_disk(0)")
assert_eq("X12 ★★★ 正在下载的 .part **不许删** —— 手动清缓存不该把在途的下载弄哑",
          ev('_G.DISK["%s.part"] ~= nil' % P_X), True)

# ---------------------------------------------------------------- .part 残骸
fresh("")
run("_G.mkdisk('/cache/old.jpg.part', 500)")
run("_G.mkdisk('/cache/keep.jpg', 100)")
run("_G.C:prune_disk(10 * 1024 * 1024)")
assert_eq("X13 ★★ .part 残骸被清掉（上次会话中断留下的，永远不会变成完整缓存）",
          ev('_G.DISK["/cache/old.jpg.part"] == nil'), True)
assert_eq("X14 ★ 而正常文件一个不动（残骸清理与水位清理是两件事）",
          ev('_G.DISK["/cache/keep.jpg"]'), 100)
assert_eq("X15 ★ 残骸也计入「已清」的总数（报告里那两个数要能对上）",
          ev("_G.C:stats().disk_removed"), 1)

# ---------------------------------------------------------------- 列不出目录
fresh("")
run("_G.LSDIR = 'fail'")
run("_G.LOGS26 = {}")
run("local c = _G.C; local old = c.log; c.log = function(s) _G.LOGS26[#_G.LOGS26+1] = s end")
r = ev("(function() local a = _G.C:prune_disk(); return a end)()")
assert_eq("X16 ★★★ io.popen 被禁 / 目录不存在时**不崩**：返回 nil + 原因",
          r, None)
assert_true("X17 ★★ 而且日志里留一句跳过 —— 免得「以为清了其实没清」",
            any("跳过" in str(x) for x in lua_list("_G.LOGS26")),
            str(lua_list("_G.LOGS26"))[:90])

# ---------------------------------------------------------------- 删不掉要如实说
fresh("")
run("for i = 1, 5 do _G.mkdisk('/cache/k' .. i .. '.jpg', 1000) end")
run("_G.REMOVE_OK = false")
run("_G.C:prune_disk(0)")
assert_eq("X18 ★★★ 删除失败时**不许记账**（否则报告会说「清了 5 个」，而一个都没删掉）",
          ev("_G.C:stats().disk_removed"), 0)
assert_eq("X19 ★★ 失败也回滚统计：文件数与字节数照原样报", 
          (tblcount("_G.DISK"), ev("#_G.REMOVED")), (5, 5))

# ---------------------------------------------------------------- 显式释放
fresh("")
run('_G.C:_decode_and_store("http://h/r1", "/cache/r1.jpg", "磁盘")')
run('_G.C:_decode_and_store("http://h/r2", "/cache/r2.jpg", "磁盘")')
assert_eq("X20 解码本身不 release（图正要拿去画）", ev("_G.RELEASED"), 0)
run('_G.C:_forget("http://h/r1")')
assert_eq("X21 ★★★ 被淘汰的图**当场 release**（第二十五轮体检：全项目此前一次 release 都没有）",
          ev("_G.RELEASED"), 1)
assert_eq("X22 ★ 计数进 stats（报告里要能看见「显式释放 N 张」）",
          ev("_G.C:stats().released"), 1)
run("_G.C:clear_memory()")
assert_eq("X23 ★★★ clear_memory 把剩下的也 release（换章/退出阅读器正是确定能还的时候）",
          ev("_G.RELEASED"), 2)
assert_eq("X24 ★ clear_memory 后内存表与字节数一起归零（老行为不许退步）",
          (ev("_G.C:stats().memory"), ev("_G.C:stats().bytes")), (0, 0))

# 假图没有 release 方法时不许崩（真机上有旧版 LÖVE / 特殊纹理）
fresh("")
run('_G.C.decode = function(p) return { getWidth = function() return 800 end,'
    ' getHeight = function() return 1200 end } end')
run('_G.C:_decode_and_store("http://h/nr", "/cache/nr.jpg", "磁盘")')
run('_G.C:_forget("http://h/nr")')
assert_eq("X25 ★★ 图没有 release 方法时不崩、也不算数（还内存这件事永远不该把应用弄崩）",
          ev("_G.C:stats().released"), 0)

# ---------------------------------------------------------------- 默认实现
SRC_TXT = open(SRC, "rb").read().decode("utf-8")
assert_true("X26 ★★ 默认列目录用 io.popen，且**列不出来时返回 nil 而不是抛异常**"
            "（设备上的 io.popen 可能被禁）",
            'io.popen("ls -lrt ' in SRC_TXT
            and "if not p then return nil" in SRC_TXT
            and '%s+(%d+)%s"' in SRC_TXT,
            "io.popen / 失败分支 / 解析都在")
assert_true("X27 ★★ 目录名带单引号时**在起 shell 之前**就放弃（那是命令注入面）",
            'dir:find("\'", 1, true)' in SRC_TXT and "单引号" in SRC_TXT, "")
assert_true("X28 ★★ 默认删除实现要把结果返回出去（原来直接 os.remove，调用方永远看不出来）",
            "return os.remove(path)" in SRC_TXT, "")
assert_true("X29 ★★★ 每会话只自动清一次的闸门在（`self.disk_pruned` 先置 true 再清）",
            "self.disk_pruned = true\n  return self:prune_disk()" in SRC_TXT, "")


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
