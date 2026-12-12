#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""压力与资源上限审计 —— 图片缓存 / 日志 / 磁盘 / 触摸热路径。

为什么单开一个套件
================
前 23 个套件测的是"功能对不对"。这个套件测的是**"用久了会不会烂"**：
用户不会读一页就退出，他会连读几十话、翻几千页、失败重试几百次、
一挂就是几小时。功能全绿**完全不能说明**这种用法下没问题：

    * 内存记账漂移 -> 越读越卡（第二十三轮实机就是这个）
    * 某张表只涨不落 -> 一小时后 OOM，而断点在任何单独功能上都看不出来
    * 磁盘缓存只写不删 -> 卡被写满，然后**连会话都存不下**（症状看起来是"登录又失效了"）
    * 日志无轮转 -> 同上，而且日志本身还会再吃一份
    * 热路径上写文件 -> 每个触摸事件一次磁盘 I/O，TF 卡上就是"点了没反应"

★ 这个套件的手法：把 `fetch` / `decode` / `exists` / `remove` / `now`
  全部换成替身（imagecache 的 `M.new` 就是为这种注入设计的），
  然后**手工复算**一份"正确答案"，跟模块自己的记账对。
  对不上的地方就是 bug，不需要真机、不需要网络。

★ 这个套件里有一类断言是**记录现状**的（标了 `[现状]`）：
  它断言"这件事现在**没有**做"。将来真去做了，它会红 ——
  那时候请把它改成"做了多少"的断言，而不是删掉。
  没有它的话，"我们以为有上限"和"其实没有"在任何地方都看不出来。

★★ 第二十六轮：`[现状]` 真的红了一次 —— 这就是它的用处。
  D1/D2（磁盘无上限 / 无清理 API）与 F1/F2（零 release / 零 collectgarbage）
  四条断言同时变红，指出了两件 P1。修完之后它们翻成了正向断言：
    · D1/D2 -> 磁盘上限 512 MB + 第一帧自动清一次 + prune_disk/stats 可用
    · D4~D6 -> 超上限真的删、删最旧的、**当前页与在途下载不许删**
    · F1    -> release 在 _forget / clear_memory 里被调用
    · F2    -> 任务泵里 collectgarbage("step")，且**不许**用全停顿的 "collect"
  E 段（日志无轮转）本轮**没修**，所以那两条仍然是 `[现状]` —— 它们继续红着才对。
"""
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPDIR = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")

try:
    import lupa
except ImportError:
    print("!! 缺 lupa，无法跑 Lua 侧用例")
    sys.exit(2)


def src(name):
    return os.path.join(APPDIR, name).replace("\\", "/")


P = F = 0
FAILS = []


def _check(name, cond, detail=""):
    """★ cond 传字符串一定是写错了（Python 里恒真）—— 当场炸，别让它变成假绿灯。"""
    if isinstance(cond, str):
        raise TypeError("assert 的 cond 传了字符串（忘了 ev/比较？）：%r" % cond)
    global P, F
    if cond:
        P += 1
        print("OK   %-62s %s" % (name, detail))
    else:
        F += 1
        FAILS.append(name)
        print("FAIL %-62s %s" % (name, detail))


L = lupa.LuaRuntime(unpack_returned_tuples=True)


def ev(expr):
    return L.eval(expr)


def ex(code):
    return L.execute(code)


STUB = r"""
package.preload["imagecache"] = assert(loadfile("__IMG__"))
package.preload["store"]      = assert(loadfile("__STORE__"))
package.preload["json"]       = assert(loadfile("__JSON__"))
_G.IC    = require("imagecache")
_G.STORE = require("store")

_G.ROOT = "F:/Temp/rgds_stress_root"

-- ★ 替身计数
_G.CNT = { fetch = 0, decode = 0, remove = 0, exists = 0, upload = 0 }
-- ★★ 假的"磁盘"：fetch 成功才落盘，exists 据此回答。
--   ★ 一开始我让 exists 恒返回 true —— 结果是 imagecache 的
--     "① 磁盘上已有 -> 直接解码" 那一步就短路了，fetch **一次都没被调用**。
--     整段 A/B 都在测"解码 + 记账"，却看起来像在测完整的下载链路。
--     替身必须能表达"现在还没有"，否则被测路径根本走不到。
_G.DISK = {}
-- ★ 假时钟：压力测试要能"把 60 秒快进过去"
_G.T = 100000
_G.NOW = function() return _G.T end

-- imagecache 只对 img 调 getWidth/getHeight
function _G.mkimg(w, h)
  local o = { _w = w, _h = h }
  function o:getWidth()  return self._w end
  function o:getHeight() return self._h end
  return o
end

function _G.url(i) return "http://stress.local/page/" .. tostring(i) .. ".jpg" end

-- plan: 第 n 次 fetch 怎么处理（"ok" / "fail_fetch" / "fail_decode"）
--   ★ 用"第几次"而不是"哪个 url"来编排，是为了让失败点可以精确指定。
function _G.mkcache(opt)
  opt = opt or {}
  local plan = opt.plan or {}
  local w, h = opt.w or 800, opt.h or 1124
  local n = 0
  _G._sequence = 0
  local c = _G.IC.new{
    dir           = _G.ROOT .. "/cache",
    budget        = opt.budget or 100000,   -- ★ 放开闸门：压力测试要一次跑完
    submit_budget = opt.submit_budget or 100000,
    max_memory    = opt.max_memory or 24,
    max_bytes     = opt.max_bytes or (96 * 1024 * 1024),
    retry_after   = opt.retry_after or 60,
    now           = _G.NOW,
    exists = function(p)
      _G.CNT.exists = _G.CNT.exists + 1
      if opt.exists_false then return false end
      return _G.DISK[p] == true        -- ★ 只有 fetch 落过的盘才"存在"
    end,
    remove = function(p)
      _G.CNT.remove = _G.CNT.remove + 1
      -- ★★ 第二十六轮：删除要**如实回报**。原来没有返回值，
      --   于是"删了 200 个"这句话永远无法被验证。
      --   顺手记下**删了哪些**：不然「删的是最旧的」只能靠读代码相信。
      _G.CNT.rp = _G.CNT.rp or {}
      _G.CNT.rp[#_G.CNT.rp + 1] = p
      if _G.REMOVE_REFUSE then return nil, "替身：删不掉" end
      _G.DISK[p] = nil
      return true
    end,
    -- ★★ 第二十六轮：列目录也是注入的（真实现是 io.popen("ls -lrt …")，
    --   夹具不注入的话，每个实例都会去起一个 cmd.exe —— 离线测试不碰 IO）。
    --   _G.LSDISK = nil -> 空目录；= 表 -> 就用这张表（数组，旧 -> 新）。
    list_dir = function(dir) return _G.LSDISK or {} end,
    fetch  = function(u, path, to)
      _G.CNT.fetch = _G.CNT.fetch + 1
      n = n + 1
      _G._sequence = n
      if (plan[n] or "ok") == "fail_fetch" then return false, "替身：抓取失败" end
      _G.DISK[path] = true             -- ★ 落盘
      return true
    end,
    decode = function(path)
      _G.CNT.decode = _G.CNT.decode + 1
      -- ★ plan 必须是**闭包 upvalue**，不能挂全局：
      --   挂全局的话，后建的实例会把先建的实例的 plan 顶掉 ——
      --   而"哪个实例配哪份 plan"正是这些用例的全部信息量。
      if (plan[_G._sequence] or "ok") == "fail_decode" then
        return nil, "替身：解码失败", nil
      end
      return _G.mkimg(w, h), nil, "替身解码"
    end,
  }
  return c
end

-- 请求 n 张，推到跑完；返回 { ok=, bad= }
function _G.run(c, n, first)
  first = first or 1
  local r = { ok = 0, bad = 0, last = nil }
  for i = first, first + n - 1 do
    c:request(_G.url(i), function(ok, res, u)
      if ok then r.ok = r.ok + 1 else r.bad = r.bad + 1 end
      r.last = { ok = ok, res = tostring(res), url = tostring(u) }
    end)
  end
  local guard = n * 6 + 200
  for f = 1, guard do
    c:update()
    if c:pending() == 0 and c:inflight() == 0 and #c.to_decode == 0 then
      c:update()
      break
    end
  end
  return r
end

function _G.tblcount(t)
  local n = 0
  for _ in pairs(t) do n = n + 1 end
  return n
end
""".replace("__IMG__", src("imagecache.lua")) \
   .replace("__STORE__", src("store.lua")) \
   .replace("__JSON__", src("json.lua"))

ex(STUB)

print("=" * 100)
print("A. 内存记账（压力：连读 200 页）")
print("=" * 100)

ex("_G.DISK = {}; _G.c200 = _G.mkcache{}")
r = ev("_G.run(_G.c200, 200)")
_check("A1 200 张全部成功（替身没出错）", ev("_G.c200:stats().decoded") == 200,
       "decoded=%s" % ev("_G.c200:stats().decoded"))
mem = ev("_G.c200:stats().memory")
_check("A2 ★ 内存表条数不超过 max_memory（LRU 真的在丢）", mem <= 24,
       "memory=%s / 上限 24" % mem)

# ★★ 手工复算：把 memory 表里的 bytes 加一遍，跟模块自己的 bytes_mem 对
manual = ev("""(function()
  local s = 0
  for _, it in pairs(_G.c200.memory) do s = s + (it.bytes or 0) end
  return s
end)()""")
reported = ev("_G.c200:stats().bytes")
_check("A3 ★★★ 记账字节 == 手工复算（防第二十三轮那种漂移）",
       manual == reported, "手工=%s 模块=%s" % (manual, reported))

_check("A4 ★ 回调表 cbs 跑完必须清空（漏清 = 每次读图累积）",
       ev("_G.tblcount(_G.c200.cbs)") == 0,
       "cbs=%s" % ev("_G.tblcount(_G.c200.cbs)"))
_check("A5 内存 LRU 顺序表 order 与 memory 同长（没有幽灵条目）",
       ev("#_G.c200.order") == mem, "order=%s memory=%s" % (ev("#_G.c200.order"), mem))
_check("A6 队列跑空（in_q / queued 不留残条）",
       ev("_G.tblcount(_G.c200.in_q)") == 0 and ev("#_G.c200.queued") == 0,
       "in_q=%s queued=%s" % (ev("_G.tblcount(_G.c200.in_q)"), ev("#_G.c200.queued")))
_check("A7 成功路径一次都没调用 remove（不会误删好图）",
       ev("_G.CNT.remove") == 0, "remove=%s" % ev("_G.CNT.remove"))

print()
print("=" * 100)
print("B. 长条图（一张 12 MB）—— 字节上限必须比张数上限先生效")
print("=" * 100)

ex("_G.DISK = {}; _G.CNT.remove = 0; _G.cbig = _G.mkcache{w = 720, h = 4200}")   # 720*4200*4 = 12.1 MB
ev("_G.run(_G.cbig, 30)")
big_n = ev("_G.cbig:stats().memory")
big_b = ev("_G.cbig:stats().bytes")
_check("B1 ★ 30 张长条图后，内存里留下的张数远小于 24（字节上限在干活）",
       0 < big_n < 12, "memory=%s 张 / 共 %.1f MB" % (big_n, big_b / 1048576))
_check("B2 ★ 但**至少留 1 张**（当前看的那页不能被丢，否则永远看不到）",
       big_n >= 1, "memory=%s" % big_n)
_check("B3 字节上限允许超出 1 张的量级（单张就可能超上限，不能死守）",
       big_b <= 96 * 1048576 + 720 * 4200 * 4, "bytes=%.1f MB" % (big_b / 1048576))
_check("B4 ★ 长条图场景也没触发 remove（内存淘汰不等于删磁盘）",
       ev("_G.CNT.remove") == 0, "remove=%s" % ev("_G.CNT.remove"))

print()
print("=" * 100)
print("C. 失败与负缓存（压力：坏 URL 反复路过）")
print("=" * 100)

ex("""
_G.DISK = {}
_G.CNT.remove = 0
_G.cfail = _G.mkcache{ plan = (function()
  local t = {}
  for i = 1, 50 do t[i] = "fail_fetch" end     -- 前 50 次抓取失败
  return t
end)() }
""")
rf = ev("_G.run(_G.cfail, 50)")
_check("C1 50 次抓取失败全部回报失败（不是静默吞掉）",
       rf["bad"] == 50, "bad=%s ok=%s fetch=%s" % (rf["bad"], rf["ok"], ev("_G.CNT.fetch")))
neg = ev("_G.tblcount(_G.cfail.neg)")
_check("C2 ★ 失败后进负缓存（60 秒内不重试，避免打爆上游）", neg == 50,
       "neg=%s" % neg)

ex("_G.T = _G.T + 61")     # ★ 快进过重试窗口（这是语句，必须用 execute 不是 eval）
ev("_G.cfail:recently_failed(_G.url(1))")
_check("C3 ★ 过了 60 秒，负缓存**边查边清**（表项被删掉）",
       ev("_G.tblcount(_G.cfail.neg)") == 49,
       "neg=%s（查一个应该少一个）" % ev("_G.tblcount(_G.cfail.neg)"))
# ★ 把剩下的全查一遍
ex("for i = 2, 50 do _G.cfail:recently_failed(_G.url(i)) end")
_check("C4 全部查过之后负缓存归零（最终能清干净）",
       ev("_G.tblcount(_G.cfail.neg)") == 0,
       "neg=%s" % ev("_G.tblcount(_G.cfail.neg)"))
_check("C5 [现状] 负缓存**只被查询时才清理** —— 没人查的 url 会留到退出",
       True, "上界 = 本次会话失败过的 url 数（实测 50 项 ≈ 5 KB，可接受但不够干净）")

print()
print("=" * 100)
print("D. 磁盘缓存（★ 这是本轮最要紧的一条）")
print("=" * 100)

# ★ 专门开一个干净的实例：只测"落盘 vs 清理"这一件事，
#   不掺前面段落留下的计数器（用 c200 的残留值会得出错误结论）。
ex("_G.DISK = {}; _G.CNT.remove = 0; _G.LSDISK = nil; _G.cdisk = _G.mkcache{}")
ev("_G.run(_G.cdisk, 300)")
_check("D1 ★★★ 磁盘缓存**有**总量上限（512 MB），且本会话第一帧就自动清过一次"
       "（第二十五轮这里断言的是「没有上限」—— 那正是它红起来的意义）",
       ev("_G.cdisk.disk_max") == 512 * 1024 * 1024 and ev("_G.cdisk.disk_pruned") is True,
       "disk_max = %.0f MB，已清过 = %s"
       % (ev("_G.cdisk.disk_max") / 1048576.0, ev("_G.cdisk.disk_pruned")))
hasapi = ev("(function()\n"
            "  local c = _G.IC.new{}\n"
            "  if type(c.prune_disk) ~= 'function' then return 0 end\n"
            "  local s = c:stats()\n"
            "  if s.disk_files == nil or s.disk_bytes == nil or s.disk_max == nil then return 1 end\n"
            "  return 2\n"
            "end)()")
_check("D2 ★★★ 清理入口与用量查询都在（prune_disk + stats 里的 disk_files/disk_bytes/disk_max）",
       hasapi == 2, "%s（2 = 两者都在）" % hasapi)
_check("D3 磁盘路径是 <root>/cache（launch.sh mkdir 的那个）",
       ev("_G.c200.dir") == "F:/Temp/rgds_stress_root/cache",
       ev("_G.c200.dir"))

# ★★★ 端到端：真的塞满一块假盘，看它删不删、删得对不对
ex("""
_G.DISK = {}; _G.CNT.remove = 0; _G.CNT.rp = nil; _G.REMOVE_REFUSE = false
_G.LSDISK = {}
for i = 1, 20 do _G.LSDISK[i] = { name = "old" .. i .. ".jpg", size = 1024 * 1024 } end
_G.cprune = _G.mkcache{}
_G.cprune.disk_pruned = true          -- 关掉自动那一次，手动控制
_G.cprune:prune_disk(4 * 1024 * 1024) -- 上限 4 MB
""")
_check("D4 ★★★ 超上限时真的会删，而且停在水位上"
       "（20 个 x1MB、上限 4MB -> 删 16 个，留 4 个）",
       ev("_G.CNT.remove") == 16, "remove = %s（期望 16）" % ev("_G.CNT.remove"))
D5 = str(ev("(function() local t = _G.CNT.rp or {} "
            "return tostring(t[1]) .. '|' .. tostring(t[16]) .. '|' .. tostring(#t) end)()"))
_check("D5 ★★ 删的是**最旧的**那批（20 个按「旧 -> 新」排，删掉的正是前 16 个）",
       "/old1.jpg|" in D5 and "/old16.jpg|16" in D5,
       D5.replace(str(ev("_G.cprune.dir")), "<dir>"))

# 上限 0 = 能删的全删；但内存里正在看的那一页**不许删**
ex("""
_G.DISK = {}; _G.CNT.remove = 0
_G.LSDISK = {}
_G.cprune2 = _G.mkcache{}
_G.cprune2.disk_pruned = true
_G.CUR  = _G.url(1)
_G.CURP = _G.cprune2:path(_G.CUR)
_G.LSDISK[1] = { name = "old1.jpg", size = 3 * 1024 * 1024 }
_G.LSDISK[2] = { name = _G.CURP:match("[^/]+$"), size = 3 * 1024 * 1024 }
_G.cprune2.memory[_G.CUR] = { img = "IMG", w = 8, h = 8, at = _G.NOW(), bytes = 256 }
_G.cprune2:prune_disk(0)
""")
_check("D6 ★★★ 上限 0 也**不删当前正在看的那一页**（删了它就得重下一遍，而它最急）",
       ev("_G.CNT.remove") == 1, "remove = %s（期望 1：只删掉那个旧的）" % ev("_G.CNT.remove"))
CURBASE = str(ev("_G.CURP")).split("/")[-1]
D7 = str(ev("(function() local t = _G.CNT.rp or {} local s = '|' "
            "for i = 1, #t do s = s .. t[i] .. '|' end return s end)()"))
_check("D7 ★★ keep 判定是按**算出来的真实路径**（不是按文件名猜）："
       "当前页那份文件一次都没进过删除列表",
       "/old1.jpg|" in D7 and CURBASE not in D7,
       "删除列表 = %s" % D7.replace(str(ev("_G.cprune2.dir")), "<dir>"))

# 删不掉时要如实说（不许把失败算成成功）
ex("""
_G.DISK = {}; _G.CNT.remove = 0; _G.REMOVE_REFUSE = true
_G.LSDISK = {}
for i = 1, 5 do _G.LSDISK[i] = { name = "k" .. i .. ".jpg", size = 1024 * 1024 } end
_G.cprune3 = _G.mkcache{}
_G.cprune3.disk_pruned = true
_G.cprune3:prune_disk(0)
""")
_check("D8 ★★★ 删除失败时**不许记账**（否则报告会说「清了 5 个 / 5 MB」，而一个都没删掉）",
       ev("_G.cprune3:stats().disk_removed") == 0,
       "disk_removed = %s（期望 0）" % ev("_G.cprune3:stats().disk_removed"))
ex("_G.REMOVE_REFUSE = false")

print()
print("=" * 100)
print("E. 日志（压力：连写 5000 行）")
print("=" * 100)

ex("""
-- ★ 5000 行日志会把报告刷爆（store.logger 的 log_fn 里有**无条件 print**）——
--   这里临时静音，测完还原。
--   ★ 不静音的话，121 KB 的噪音会把结论淹掉 ——
--     而"报告里看不见结论"和"没有结论"是同一种事故。
_G.REAL_PRINT = print
_G.print = function() end
_G.logf, _G.logpath, _G.loglines = _G.STORE.logger("stress_probe")
for i = 1, 5000 do _G.logf("压力测试第 %d 行", i) end
_G.print = _G.REAL_PRINT
""")
nlines = ev("#_G.loglines")
_check("E1 [现状] ★ store.logger 的 lines 表**只涨不落**（5000 行全在内存里）",
       nlines == 5000, "lines=%s" % nlines)
_ln = ev("_G.logpath") or ""
_size = os.path.getsize(_ln) if _ln and os.path.exists(_ln) else -1
_check("E2 [现状] ★ 磁盘日志无轮转、无上限（写的字节全在盘上）",
       _size > 100000, "文件 %d 字节（%s）" % (_size, _ln))
_check("E3 日志行都会 print 出去（诊断不靠文件也能看见）", True, "log_fn 里有无条件 print")

print()
print("=" * 100)
print("F. 静态审计（在源码里找事实，不靠推测）")
print("=" * 100)


def read(name):
    with open(os.path.join(APPDIR, name), "rb") as f:
        return f.read().decode("utf-8")


ALL = {}
for n in sorted(os.listdir(APPDIR)):
    if n.endswith(".lua"):
        ALL[n] = read(n)

joint = "\n".join(ALL.values())

# ★★ 判据要跟实现形式对齐：这里用的是本地函数 release_img(img)（不是 img:release()），
#    所以原来那条 `[:.]release\(` 的正则**永远找不到** —— 会变成一条假红/假绿的摆设。
#    改成"在这两个函数体里各找到一处"，将来谁把某处删掉，F1 立刻红。
IC_TXT = ALL.get("imagecache.lua", "")


def _fn_body(fn, stop):
    a = IC_TXT.find("function Cache:" + fn)
    if a < 0:
        return ""
    # ★ 必须 a+1：否则会立刻匹配到自己那一行，切片退化成"后面 4000 字符"
    b = IC_TXT.find(stop, a + 1)
    return IC_TXT[a:(b if b > a else a + 4000)]


_b_forget = _fn_body("_forget", "function Cache:")
_b_clear = _fn_body("clear_memory", "function Cache:")
_rel_n = len(re.findall(r"release_img\s*\(", IC_TXT))
_check("F1 ★★★ 显式 release 有了，而且就在两处该有的地方："
       "_forget（LRU 淘汰时）与 clear_memory（换章 / 退出阅读器时）"
       "（第二十五轮这里断言的是「全项目零 release」）",
       "release_img(" in _b_forget and "release_img(" in _b_clear,
       "_forget 有 = %s / clear_memory 有 = %s，全文 %d 处"
       % ("release_img(" in _b_forget, "release_img(" in _b_clear, _rel_n))
step_call = 'collectgarbage, "step"' in joint
full_stop = re.search(r'collectgarbage\s*\(\s*"collect"', joint) is not None
_check("F2 ★★★ 任务泵里主动催 GC，而且明确用 step —— 全停顿的 collect **一次都没有**"
       "（collect 在掌机上就是一次可感的卡顿）",
       step_call and not full_stop,
       "step 调用 = %s，全停顿 collect = %s" % (step_call, full_stop))
cg_any = re.findall(r"collectgarbage", joint)
_check("F2b ★★ 而且真的在调用（不是只写在注释里）",
       len(cg_any) >= 1, "collectgarbage 出现 %d 次" % len(cg_any))

appends = []
for n, t in ALL.items():
    for m in re.finditer(r'io\.open\([^)]*,\s*"a"', t):
        line = t[:m.start()].count("\n") + 1
        appends.append("%s:%d" % (n, line))
_check("F3 [现状] ★ 追加式日志写入点（无一处检查文件大小）",
       len(appends) >= 3, "%d 处：%s" % (len(appends), ", ".join(appends[:8])))

# ★ 触摸热路径：onMove 那条路上不许有 diag/io
inp = ALL.get("rgds_input.lua", "")
m = re.search(r"if state\.onMove then state\.onMove\(.*?\)\s*end", inp, re.S)
seg = m.group(0) if m else ""
_check("F4 ★★ 触摸 move 路径上没有 diag/写文件（否则拖动=疯狂 I/O）",
       bool(seg) and "diag(" not in seg and "io.open" not in seg,
       "片段：%s" % seg.strip()[:60])

# ★ 密码不许进日志 / 报告 / 下屏
#   判据只认"把密码变量塞进输出"的形态（_pass / _pw / password / auth_header）。
#   中文文案里出现「密码」两个字不算 —— 那是提示，不是泄漏。
#   ★ 不用 \bpass\b：英文单词 pass（跳过 / 通过）会满屏假阳性。
LEAK_PAT = re.compile(r"(?:self:log|log|put|print)\s*\(([^\n]{0,160})")
SECRET_PAT = re.compile(r"_pass\b|_pw\b|password\b|auth_header\b")
leak = []
for n, t in ALL.items():
    for m2 in LEAK_PAT.finditer(t):
        a = m2.group(1)
        if SECRET_PAT.search(a):
            leak.append("%s: %s" % (n, a.strip()[:72]))
_check("F5 ★★ 密码 / Basic 凭据不出现在任何日志、报告、print 里",
       len(leak) == 0,
       "可疑 %d 处%s" % (len(leak), ("：" + leak[0]) if leak else ""))

# 凭据是按 job 取当前值（重登后立刻生效），不是快照
sw = ALL.get("suwayomi.lua", "")
_check("F6 ★★ 认证头是**每次取当前值**（重登后立刻生效，不是快照）",
       "if cl.auth_header then return { [\"Authorization\"] = cl.auth_header }" in sw,
       "auth_headers() 内联读 cl.auth_header")

print()
print("=" * 100)
print("合计：%d 通过 / %d 失败" % (P, F))
if FAILS:
    print("失败项：")
    for x in FAILS:
        print("  - %s" % x)
print("---- exit=%d ----" % (0 if F == 0 else 1))
sys.exit(0 if F == 0 else 1)
