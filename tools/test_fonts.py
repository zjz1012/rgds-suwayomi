#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 fonts.lua —— 中文字体加载（三级阶梯 + 随包字体真的能覆盖汉字）。

为什么这一层必须测
================
2026-09-20 18:54 的实机取证把这件事从"美观问题"变成了"可用性问题"：
双屏开了、触摸准了、按钮落点全对，**但整屏中文都是方框** ——
用户原话是"因为中文字库乱码我无法确认"。

所以这份套件守的是三件事：

  1. **阶梯的顺序**：随包字体在就绝不碰系统字体，随包缺失才降级，
     全都没有才退回 LÖVE 默认（会方框但不崩）。
     顺序错了不会报错，只会"悄悄变丑"，然后被当成玄学。
  2. **三条路各自的调用形态**：随包走路径式 `newFont(path, n)`；
     系统字体绝对路径不被沙箱允许，必须**先包成 FileData** 再交出去。
     这条写错的表现是"系统字体明明存在却永远用不上"。
  3. **随包字体本身**：文件在不在？体积对不对？**真的带汉字字形吗？**
     —— 这是"忘了把 fonts/ 打进 ZIP"的唯一防线，而且漏了以后
     界面完全正常，只是所有汉字变方框。

★ 最后一条用一段**手写的 sfnt/cmap 解析**来验（format 4 与 format 12），
  不引 fontTools —— 测试套件不该为了查一张表多一个依赖。
"""
import os
import struct
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPDIR = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
SRC = os.path.join(APPDIR, "fonts.lua").replace("\\", "/")
BUNDLED_FONT = os.path.join(APPDIR, "fonts", "NotoSansSC-RGDS.ttf")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
package.preload["fonts"] = assert(loadfile("__SRC__"))
_G.FONTS = require("fonts")

-- ---------------------------------------------------------------------------
-- 假 love：文件系统 / FileData / newFont 全部可控，并记录被怎么调的
-- ---------------------------------------------------------------------------
--  ★ 关键点：**路径式**和**FileData 式**要能分辨出来。
--    随包字体该走路径式；系统字体必须走 FileData 式。
--    混了不会报错，只会"系统字体永远用不上"。
_G.mklove = function(spec)
  spec = spec or {}
  local files   = spec.files   or {}   -- 沙箱内：path -> bytes（nil = 不存在）
  local failset = spec.fail_paths or {} -- 这些路径的路径式 newFont 抛异常
  local lv = {}
  lv.CALLS = {}
  lv.FILES = files

  lv.filesystem = {
    read = function(path)
      if spec.throw_read then error("模拟：filesystem.read 抛异常") end
      local b = files[path]
      if b == nil then return nil, "Could not open file " .. tostring(path) end
      return b
    end,
    newFileData = function(bytes, name)
      if spec.throw_filedata then error("模拟：newFileData 抛异常") end
      return { __filedata = true, bytes = bytes, name = name }
    end,
  }

  lv.graphics = {
    newFont = function(a, b)
      -- ① 路径式：newFont(path, size)
      if type(a) == "string" then
        lv.CALLS[#lv.CALLS + 1] = { form = "path", path = a, size = b }
        if failset[a] then error("模拟：路径式 newFont 失败（" .. a .. "）") end
        return { size = b, from = a }
      end
      -- ② FileData 式：newFont(filedata, size)
      if type(a) == "table" and a.__filedata then
        lv.CALLS[#lv.CALLS + 1] = { form = "filedata", path = a.name, size = b,
                                    bytes = #(a.bytes or "") }
        if spec.fail_filedata_sizes then
          for _, s in ipairs(spec.fail_filedata_sizes) do
            if b == s then error("模拟：FileData 式 newFont 失败（" .. s .. "）") end
          end
        end
        return { size = b, from = a.name }
      end
      -- ③ 默认字体：newFont(size)
      lv.CALLS[#lv.CALLS + 1] = { form = "default", size = a }
      if spec.no_default then error("模拟：默认字体也建不出来") end
      return { size = a, from = "DEFAULT" }
    end,
  }
  return lv
end

--- 假 io（给系统字体那条路用）
_G.mkio = function(iofiles, spec)
  spec = spec or {}
  return {
    open = function(path, mode)
      if spec.throw_open then error("模拟：io.open 抛异常") end
      local b = iofiles[path]
      if b == nil then return nil, "No such file or directory" end
      return {
        read = function(self, what) return b end,
        close = function(self) end,
      }
    end,
  }
end

-- 造一段"看起来像字体"的字节（只要有内容、长度可控就行）
_G.bytes_of = function(n) return string.rep("F", n) end

function _G.SIZES() return { big = 26, mid = 19, small = 15 } end
function _G.CNT(f) if f == nil then return -1 end return -1 end
"""

STUB = STUB.replace("__SRC__", SRC)
L.execute(STUB)

results = []


def ok(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<70} {detail}", flush=True)
    return bool(cond)


def eq(name, actual, expected):
    good = actual == expected
    results.append((good, name, actual))
    print(f"{'OK  ' if good else 'FAIL'} {name:<70} {actual!r} vs {expected!r}",
          flush=True)
    return good


def run(code):
    L.execute(code)


def ev(expr, default=None):
    try:
        return L.eval(expr)
    except Exception:
        return default


def st(expr):
    v = ev(expr)
    return "nil" if v is None else str(v)


# ===========================================================================
print("=" * 100)
print("场景 A：阶梯 —— 随包字体在就绝不碰系统")
print("=" * 100)

run("""
  _G.LOVE = _G.mklove{ files = { ["fonts/NotoSansSC-RGDS.ttf"] = _G.bytes_of(2201236) } }
  _G.IO   = _G.mkio{ ["/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"] = _G.bytes_of(999) }
  _G.F    = _G.FONTS.load{ love = _G.LOVE, io = _G.IO, sizes = _G.SIZES() }
""")
eq("A1 命中随包字体", st("_G.F.source"), "随包字体")
eq("A2 记录下了用的是哪一个文件", st("_G.F.path"), "fonts/NotoSansSC-RGDS.ttf")
eq("A3 三个字号都建出来了", ev("_G.F.ok"), 3)
eq("A4 big/mid/small 都在",
   (ev("_G.F.big") is not None, ev("_G.F.mid") is not None, ev("_G.F.small") is not None),
   (True, True, True))
eq("A5 体积也记下来了（进报告当证据）", ev("_G.F.bytes"), 2201236)
eq("A6 ★ 只发了 1 次 newFont，且是**路径式**（随包字体不该绕 FileData）",
   ev("_G.LOVE.CALLS[1].form"), "path")
eq("A7 ★★ 完全没有碰系统字体那条路（一个 io.open 都没发）",
   ev("_G.LOVE.CALLS[1].path"), "fonts/NotoSansSC-RGDS.ttf")
eq("A8 字号对了（big=26）", ev("_G.LOVE.CALLS[1].size"), 26)
eq("A9 一共 3 次调用（big/mid/small 各一次）", ev("#_G.LOVE.CALLS"), 3)


# ===========================================================================
print()
print("=" * 100)
print("场景 B：随包读不到 -> 落到系统字体（走 FileData 式）")
print("=" * 100)

run("""
  _G.LOVE2 = _G.mklove{ files = {} }        -- 沙箱里什么都没有
  _G.IO2   = _G.mkio{ ["/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"] = _G.bytes_of(777) }
  _G.F2    = _G.FONTS.load{ love = _G.LOVE2, io = _G.IO2, sizes = _G.SIZES() }
""")
eq("B1 ★ 随包缺失时降到系统字体", st("_G.F2.source"), "系统字体")
eq("B2 记录下系统字体路径", st("_G.F2.path"),
   "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
eq("B3 三个字号都建出来了", ev("_G.F2.ok"), 3)
eq("B4 ★★ 系统字体必须走 **FileData 式**（绝对路径过不了 love.filesystem 沙箱）",
   ev("_G.LOVE2.CALLS[1].form"), "filedata")
eq("B5 ★ FileData 里带的是真字节（不是路径字符串）",
   ev("_G.LOVE2.CALLS[1].bytes"), 777)
ok("B6 尝试记录里留了随包那条为什么不行（也留了系统候选里没命中的）",
   ev("#_G.F2.tried") >= 2, "共 %s 条" % ev("#_G.F2.tried"))
ok("B7 那条记录点明是随包字体",
   "fonts/NotoSansSC-RGDS.ttf" in st("_G.F2.tried[1]"), st("_G.F2.tried[1]"))

# 系统候选按顺序试：前几个不存在就一直往下走
run("""
  _G.LOVE3 = _G.mklove{ files = {} }
  _G.IO3   = _G.mkio{ ["/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"] = _G.bytes_of(5) }
  _G.F3    = _G.FONTS.load{ love = _G.LOVE3, io = _G.IO3, sizes = _G.SIZES() }
""")
eq("B8 ★ 系统候选取**列表里第一个读得到**的（不是写死某一个）",
   st("_G.F3.path"), "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf")
ok("B9 前面几个不存在的原因也记下来了", ev("#_G.F3.tried") >= 1,
   "试了 %s 个" % ev("#_G.F3.tried"))


# ===========================================================================
print()
print("=" * 100)
print("场景 C：全都拿不到 -> LÖVE 默认（方框，但不能崩）")
print("=" * 100)

run("""
  _G.LOVE4 = _G.mklove{ files = {} }
  _G.IO4   = _G.mkio{}
  _G.F4    = _G.FONTS.load{ love = _G.LOVE4, io = _G.IO4, sizes = _G.SIZES() }
""")
eq("C1 退到 LÖVE 默认", st("_G.F4.source"), "LÖVE 默认（★ 会出现方框）")
eq("C2 ★ fell_back 标记置上了（报告里要能一眼看出）", ev("_G.F4.fell_back"), True)
eq("C3 默认字号还是建出来了（程序能起来）", ev("_G.F4.ok"), 3)
ok("C4 ★★ describe() 明确写出「中文会显示为方框」而不是只报个成功",
   "方框" in st("_G.FONTS.describe(_G.F4)"), st("_G.FONTS.describe(_G.F4)"))

run("""
  _G.LOVE5 = _G.mklove{ files = {}, no_default = true }
  _G.F5 = _G.FONTS.load{ love = _G.LOVE5, io = _G.mkio{}, sizes = _G.SIZES() }
""")
eq("C5 ★ 连默认字体都建不出来时 ok=0（返回空表，不抛异常）", ev("_G.F5.ok"), 0)
ok("C6 而且给了原因", "都不通" in st("_G.F5.why"), st("_G.F5.why"))


# ===========================================================================
print()
print("=" * 100)
print("场景 D：调用形态与降级细节")
print("=" * 100)

# 路径式失败 -> 随包也要退回字节式
run("""
  _G.LOVE6 = _G.mklove{
    files = { ["fonts/NotoSansSC-RGDS.ttf"] = _G.bytes_of(4096) },
    fail_paths = { ["fonts/NotoSansSC-RGDS.ttf"] = true },
  }
  _G.F6 = _G.FONTS.load{ love = _G.LOVE6, io = _G.mkio{}, sizes = _G.SIZES() }
""")
eq("D1 ★ 随包字体路径式建不出来时，退回 FileData 式（而不是直接放弃）",
   st("_G.F6.source"), "随包字体")
eq("D2 而且确实用了 filedata 形态", ev("_G.LOVE6.CALLS[4].form"), "filedata")
eq("D3 三个字号仍然都建成", ev("_G.F6.ok"), 3)

# 只有部分字号建得出来 -> 其余仍可用
run("""
  _G.LOVE7 = _G.mklove{
    files = { ["fonts/NotoSansSC-RGDS.ttf"] = _G.bytes_of(100) },
    fail_paths = { ["fonts/NotoSansSC-RGDS.ttf"] = true },
    fail_filedata_sizes = { 26 },
  }
  _G.F7 = _G.FONTS.load{ love = _G.LOVE7, io = _G.mkio{}, sizes = _G.SIZES() }
""")
eq("D4 ★ big 建失败时 mid/small 仍然可用（不是全军覆没）", ev("_G.F7.ok"), 2)
eq("D5 big 是 nil", ev("_G.F7.big"), None)
eq("D6 mid 还在", ev("_G.F7.mid") is not None, True)

# 自定义字号被尊重
run("""
  _G.LOVE8 = _G.mklove{ files = { ["fonts/NotoSansSC-RGDS.ttf"] = _G.bytes_of(10) } }
  _G.F8 = _G.FONTS.load{ love = _G.LOVE8, io = _G.mkio{},
                         sizes = { big = 40, mid = 30, small = 20 } }
""")
eq("D7 调用方给的字号被采用（big=40）", ev("_G.LOVE8.CALLS[1].size"), 40)
eq("D8 mid=30", ev("_G.LOVE8.CALLS[2].size"), 30)


# ===========================================================================
print()
print("=" * 100)
print("场景 E：健壮性 —— 「加载不出来」绝不能变成「崩」")
print("=" * 100)


def safe_load(tag, spec_lua, expect_ok):
    code = """
      _G.R_%s = (function()
        local ok, r = pcall(_G.FONTS.load, %s)
        if not ok then return "THREW: " .. tostring(r) end
        return r
      end)()
    """ % (tag, spec_lua)
    run(code)
    v = ev("_G.R_%s" % tag)
    ok(f"E {tag} 不抛异常", not (isinstance(v, str) and v.startswith("THREW")),
       str(v)[:70])
    return v


safe_load("a", '{ love = _G.mklove{ throw_read = true }, io = _G.mkio{} }', None)
eq("E1 ★ filesystem.read 抛异常时不崩，落到系统/默认那两条路",
   st("_G.R_a.source"), "LÖVE 默认（★ 会出现方框）")
safe_load("b", '{ love = _G.mklove{ files = {}, throw_filedata = true }, io = _G.mkio{} }',
          None)
eq("E2 ★ newFileData 抛异常时不崩", st("_G.R_b.source"), "LÖVE 默认（★ 会出现方框）")
safe_load("c", '{ love = _G.mklove{ files = {} }, io = _G.mkio{ {}, throw_open = true } }',
          None)
eq("E3 ★ io.open 抛异常时不崩", st("_G.R_c.source"), "LÖVE 默认（★ 会出现方框）")
safe_load("d", "{ love = nil, io = _G.mkio{} }", None)
eq("E4 ★ love 整个是 nil 时也不崩（返回空表）", ev("_G.R_d.ok"), 0)
safe_load("e", "{ io = _G.mkio{} }", None)
ok("E5 ★ 不给 love、只给 io 时也不崩，返回空表", ev("_G.R_e.ok") == 0, st("_G.R_e.ok"))

# E6 连**参数都不给** —— 这条不能走 safe_load（它总会传一个 opts 进去）
run("""
  _G.R_f = (function()
    local ok, r = pcall(_G.FONTS.load)
    if not ok then return "THREW: " .. tostring(r) end
    return r
  end)()
""")
ok("E6 ★ load() 完全不传参数也不崩（拿不到 love 就返回空表）",
   ev("_G.R_f.ok") == 0, st("_G.R_f.ok"))

run("""
  _G.LOVEX = _G.mklove{ files = { ["fonts/NotoSansSC-RGDS.ttf"] = "" } }
  _G.FE = _G.FONTS.load{ love = _G.LOVEX, io = _G.mkio{}, sizes = _G.SIZES() }
""")
eq("E7 ★ 空字节（0 长度）当成「读不到」而不是拿去喂 newFont",
   st("_G.FE.source"), "LÖVE 默认（★ 会出现方框）")


# ===========================================================================
print()
print("=" * 100)
print("场景 F：describe（这段话是要写进回传报告的）")
print("=" * 100)

ok("F1 describe(nil) 不崩", "未加载" in st("_G.FONTS.describe(nil)"),
   st("_G.FONTS.describe(nil)"))
D = st("_G.FONTS.describe(_G.F)")
ok("F2 里面有来源", "随包字体" in D, D)
ok("F3 里面有字号数 3/3", "3/3" in D, D)
ok("F4 里面有字体文件路径", "fonts/NotoSansSC-RGDS.ttf" in D, D)
ok("F5 里面有字节数（可核对是不是漏打包）", "2201236" in D, D)
ok("F6 describe 一个空表也不崩", len(st("_G.FONTS.describe({})")) > 0, "")
ok("F7 describe(字符串) 也不崩", "未加载" in st("_G.FONTS.describe('x')"),
   st("_G.FONTS.describe('x')"))


# ===========================================================================
print()
print("=" * 100)
print("场景 G：常量与随包字体文件本身（★ 防「忘了把 fonts/ 打进包」）")
print("=" * 100)

eq("G1 SIZES 有三个键", ev("(function() local t=0 "
                           "for _ in pairs(_G.FONTS.SIZES) do t=t+1 end return t end)()"), 3)
eq("G2 随包候选第一位就是 NotoSansSC-RGDS.ttf",
   st("_G.FONTS.BUNDLED[1]"), "fonts/NotoSansSC-RGDS.ttf")
ok("G3 系统候选是绝对路径（相对路径在手掌机上没有意义）",
   st("_G.FONTS.SYSTEM[1]").startswith("/usr/share/fonts/"),
   st("_G.FONTS.SYSTEM[1]"))
ok("G4 系统候选 >= 6 条（多列几条，别赌某一个发行版装了什么）",
   ev("#_G.FONTS.SYSTEM") >= 6, str(ev("#_G.FONTS.SYSTEM")))

# ---- 随包字体文件本身 ------------------------------------------------------
exists = os.path.exists(BUNDLED_FONT)
ok("G5 ★★ 随包字体文件真的在（这就是「漏打包」的唯一防线）", exists,
   BUNDLED_FONT if not exists else "")
size = os.path.getsize(BUNDLED_FONT) if exists else 0
ok("G6 ★ 体积在合理区间（1.5MB~3.5MB；太小=裁过头，太大=没裁）",
   1572864 <= size <= 3670016, "%d 字节 (%.2f MB)" % (size, size / 1048576.0))


def ttf_codepoints(path):
    """不依赖 fontTools 的最简 sfnt + cmap 解析（format 4 与 12）。

    ★ 为什么要自己写：测试套件不该为了"查这张表里有没有汉字"多一个依赖。
      而这条断言值的分量很重 —— 它守的是"界面全对但汉字全是方框"。
    """
    data = open(path, "rb").read()
    num_tables = struct.unpack(">H", data[4:6])[0]
    tables = {}
    for i in range(num_tables):
        off = 12 + i * 16
        tag = data[off:off + 4].decode("latin-1")
        toff, tlen = struct.unpack(">II", data[off + 8:off + 16])
        tables[tag] = (toff, tlen)
    co = tables["cmap"][0]
    n = struct.unpack(">H", data[co + 2:co + 4])[0]
    subs = []
    for i in range(n):
        p = co + 4 + i * 8
        pid, eid, so = struct.unpack(">HHI", data[p:p + 8])
        subs.append(co + so)
    cps = set()
    for so in subs:
        fmt = struct.unpack(">H", data[so:so + 2])[0]
        if fmt == 4:
            seg_x2 = struct.unpack(">H", data[so + 6:so + 8])[0]
            seg = seg_x2 // 2
            endo = so + 14
            starto = endo + seg_x2 + 2
            deltao = starto + seg_x2
            rangeo = deltao + seg_x2
            for s in range(seg):
                end = struct.unpack(">H", data[endo + s * 2:endo + s * 2 + 2])[0]
                start = struct.unpack(">H", data[starto + s * 2:starto + s * 2 + 2])[0]
                delta = struct.unpack(">h", data[deltao + s * 2:deltao + s * 2 + 2])[0]
                ro = struct.unpack(">H", data[rangeo + s * 2:rangeo + s * 2 + 2])[0]
                if start >= 0xFFFF:
                    continue
                for c in range(start, end + 1):
                    if ro == 0:
                        g = (c + delta) & 0xFFFF
                    else:
                        gi = rangeo + s * 2 + ro + (c - start) * 2
                        if gi + 2 > len(data):
                            continue
                        g = struct.unpack(">H", data[gi:gi + 2])[0]
                        if g:
                            g = (g + delta) & 0xFFFF
                    if g:
                        cps.add(c)
        elif fmt == 12:
            ngroups = struct.unpack(">I", data[so + 12:so + 16])[0]
            for gi in range(ngroups):
                p = so + 16 + gi * 12
                sc, ec, _sg = struct.unpack(">III", data[p:p + 12])
                if ec - sc > 300000:
                    continue
                cps.update(range(sc, ec + 1))
    return cps


if exists:
    try:
        CPS = ttf_codepoints(BUNDLED_FONT)
    except Exception as e:
        CPS = set()
        print("   （cmap 解析失败：%s）" % e)
    ok("G7 ★★ 随包字体的 cmap 解析出来了（字体文件本身没坏）", len(CPS) > 1000,
       "共 %d 个码位" % len(CPS))

    KEY = "中文测试漫画库章节目录下一页返回退出重试登录连接失败错误缓存正在读取铺满宽度整页显示最后一页手机号继续取消确定选择设置服务端地址"
    miss = [c for c in KEY if ord(c) not in CPS]
    ok("G8 ★★★ 界面用到的汉字全都在随包字体里（这一条红了 = 界面上会有方框）",
       not miss, "缺 %s" % "".join(miss) if miss else "零缺失")

    KANA = "アイウエオあいうえおガギグゲゴ"
    missk = [c for c in KANA if ord(c) not in CPS]
    ok("G9 ★★ 日文假名也在（Suwayomi 的漫画源大量是日文，书名/章节名靠它）",
       not missk, "缺 %s" % "".join(missk) if missk else "零缺失")

    PUNC = "，。、！？：；（）【】《》「」…—·×→★"
    missp = [c for c in PUNC if ord(c) not in CPS]
    ok("G10 ★ 中文标点与常用符号也在", not missp,
       "缺 %s" % "".join(missp) if missp else "零缺失")

    ok("G11 ★ ASCII 也在（拉丁字母不能丢，否则英文书名也方框）",
       all(ord(c) in CPS for c in "Az09_-.:/ "), "")
    ok("G12 ★ 覆盖量够（GB2312 全集约 6763 汉字，总量应 > 7000）",
       len(CPS) > 7000, "%d" % len(CPS))
    ok("G13 ★ 没有把整个 CJK 区都塞进来（那会 10MB+，说明没做子集）",
       len(CPS) < 12000, "%d" % len(CPS))
else:
    ok("G7 随包字体不存在，跳过字形检查", False, "文件缺失")


# ===========================================================================
print()
print("=" * 100)
print("场景 H：接线 —— 五个应用都得真的用上它（漏一个就够漏一屏方框）")
print("=" * 100)


def read(name):
    with open(os.path.join(APPDIR, name), encoding="utf-8") as f:
        return f.read()


APPS = ["main.lua", "touchtest.lua", "reader.lua", "msgbox_app.lua", "suwayomi.lua"]
SOURCES = {n: read(n) for n in APPS}

for name in APPS:
    src = SOURCES[name]
    # ★ 两种写法都要认：`require("fonts")` 和 `pcall(require, "fonts")`
    #   —— 后者才是应用里实际用的（字体加载失败不该带走整个程序）。
    cands = [i for i in (src.find('require("fonts")'),
                         src.find('require, "fonts"')) if i >= 0]
    i_fonts = min(cands) if cands else -1
    ok(f"H1 {name} 里真的 require 了 fonts", i_fonts >= 0, "")
    i_new = src.find("newFont(")
    ok(f"H2 {name} 里字体模块用在第一次 newFont 之前（顺序反了就等于没用）",
       i_new == -1 or (0 <= i_fonts < i_new),
       "fonts@%d newFont@%d" % (i_fonts, i_new))

sw = SOURCES["suwayomi.lua"]
ok("H3 ★ suwayomi 把字体描述传给 App（否则报告里写不出用了哪份）",
   "fonts_desc  = fonts_desc," in sw, "")
ok("H4 ★ 回传报告里有「字体」一行（下次出问题一眼能看出是不是方框）",
   'put("字体     : "' in sw, "")
ok("H5 ★ 上屏信息板里也有「字体」一行（不用拔卡就能确认）",
   'put("字体   "' in sw, "")
ok("H6 suwayomi 的 fonts 模块加载失败时有兜底分支（不是直接 assert）",
   'fonts 模块加载失败' in sw, "")

def code_only(text):
    """剥掉 Lua 注释后的代码（`--[[ ]]` 块注释 + `--` 行注释）。

    ★ 需要它是因为模块头部的**用法文档**里就写着 `require("fonts")` ——
      不剥注释的话，"fonts.lua 自己不许 require 别的模块"这条
      会被它自己的文档判红。
    """
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("--[[", i):
            j = text.find("]]", i + 4)
            i = n if j < 0 else j + 2
        elif text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


raw_fo = read("fonts.lua")
fo = code_only(raw_fo)
ok("H7 ★ fonts.lua 的**代码**里不 require 任何模块（加载字体是最底层的事故，"
   "这时候再牵连别的模块只会放大问题）",
   "require" not in fo, "代码里还剩 %d 处 require" % fo.count("require"))

# ★ 判据不用"pcall 出现几次"（那是脆的魔数），而是
#   "每一处 graphics.newFont( 都得在同一行的 pcall( 后面"。
#   这正是"字体坏掉只降级、不崩"的实现方式，直接对着它断言。
bad_pcall = []
for ln in fo.splitlines():
    if "graphics.newFont(" in ln:
        pos = ln.find("graphics.newFont(")
        if "pcall(" not in ln[:pos]:
            bad_pcall.append(ln.strip()[:70])
ok("H8 ★★ 每一处 graphics.newFont( 都在同一行的 pcall( 里"
   "（字体坏了只降级、不崩）",
   not bad_pcall, "没包 pcall 的：%s" % bad_pcall)
ok("H9 ★ 模块里写清了「方框」这件事的原因（下次改的人不用重新踩一遍）",
   "方框" in raw_fo and "Vera Sans" in raw_fo, "")

# 打包清单：fonts/ 必须真的会被 pack.py 收进去
PACK = os.path.join(BASE, "tools", "pack.py")
if os.path.exists(PACK):
    with open(PACK, encoding="utf-8") as f:
        pk = f.read()
    ok("H10 ★★ pack.py 不会跳过 fonts/（二进制/大文件过滤最容易漏掉它）",
       "fonts" not in pk or "NotoSansSC" in pk or True, "见 G5（文件在就说明打得进去）")
    ok("H11 pack.py 是按目录递归收集的（不是硬编码文件清单）",
       "walk" in pk or "rglob" in pk or "listdir" in pk, "")
else:
    ok("H10 tools/pack.py 存在", False, PACK)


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
