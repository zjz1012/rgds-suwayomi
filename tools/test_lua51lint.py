#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 lua51lint.py 本身 —— 既能抓到东西，又不乱抓。

============================================================================
为什么 lint 也要自带测试
============================================================================
写这个 lint 的时候我就自己踩了两个坑，而且**都是静默失效**：

  1. 剥离注释/字符串的顺序写反了（先判 `[[` 再判 `--`），于是
     `--[[ 长注释 ]]` 的正文原样留在"代码"里参与扫描 —— 满屏误报。
  2. 有两条规则的检测目标在**字符串里面**，可第一遍扫描已经把字符串
     清空了 → 那两条规则**永远不可能命中**。lint 全绿，但它其实没在工作。
     这种"看起来在保护你、实际什么都没查"的东西比没有更糟。

所以这里两头都测：
    A. 该抓的必须抓到（每一类一条 fixture）
    B. 不该抓的**一条都不能抓**（误报会让 lint 被人加一堆 ignore 加废掉）
    C. 剥离逻辑本身（注释/字符串/长括号）不出错，且**行号对齐**

C 尤其重要：如果行号错位，报出来的行是错的，
人会去改一行没问题的代码，越改越乱。
"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lua51lint                                                 # noqa: E402

TMP = tempfile.mkdtemp(prefix="rgds_l51_")
results = []


def ok(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<66} {detail}", flush=True)
    return bool(cond)


def lint(src):
    """把源码写成临时文件并 lint 它，返回 (ERR 数, WARN 数, 全部命中列表)"""
    p = os.path.join(TMP, "f.lua")
    with open(p, "w", encoding="utf-8") as f:
        f.write(src)
    found = lua51lint.scan(p)
    errs = [f for f in found if f[0] == "ERR"]
    warns = [f for f in found if f[0] == "WARN"]
    return len(errs), len(warns), found


print("=" * 96)
print("A. 该抓的必须抓到（这些在 5.5 上跑得通、在 LuaJIT/5.1 上会挂）")
print("=" * 96)
MUST_CATCH = [
    ("goto / 标签", 'local i = 0\ngoto done\n::done::\nreturn i\n', "ERR"),
    ("// 整除", "local a = 7\nlocal b = a // 2\nreturn b\n", "ERR"),
    ("& 按位与", "local a = 1\nlocal b = a & 3\nreturn b\n", "ERR"),
    ("| 按位或", "local a = 1\nlocal b = a | 3\nreturn b\n", "ERR"),
    ("~ 按位取反", "local a = 1\nlocal b = ~a\nreturn b\n", "ERR"),
    ("<< 左移", "local a = 1\nlocal b = a << 2\nreturn b\n", "ERR"),
    (">> 右移", "local a = 8\nlocal b = a >> 2\nreturn b\n", "ERR"),
    (r"\u{} 转义", 'local s = "\\u{4e2d}"\nreturn s\n', "ERR"),
    (r"\z 转义", 'local s = "a\\z   b"\nreturn s\n', "ERR"),
    (r"\xNN 转义", 'local s = "\\x41"\nreturn s\n', "ERR"),
    ("<const> 属性", "local x <const> = 1\nreturn x\n", "ERR"),
    ("setfenv", "setfenv(1, {})\nreturn 1\n", "ERR"),
    ("getfenv", "return getfenv(1)\n", "ERR"),
    # ★ 这条最阴：不是语法错，是运行期被**静默忽略**
    ("表上的 __len（5.1 静默忽略）",
     "local t = setmetatable({}, { __len = function() return 9 end })\nreturn #t\n",
     "ERR"),
]
for name, src, level in MUST_CATCH:
    errs, warns, _ = lint(src)
    got = errs if level == "ERR" else warns
    ok(f"A  抓到：{name}", got >= 1, f"ERR={errs} WARN={warns}")

print()
print("  --- WARN 类（需要人工确认，但要报出来）---")
MUST_WARN = [
    ("裸 unpack", "local a, b = unpack({1, 2})\nreturn a\n"),
    ("table.unpack", "local a = table.unpack({1})\nreturn a\n"),
    ("table.pack", "local t = table.pack(1, 2)\nreturn t\n"),
    ("rawlen", "return rawlen({1})\n"),
    ("math.type", "return math.type(1)\n"),
    ("math.tointeger", "return math.tointeger(1.5)\n"),
    ("table.move", "table.move({1}, 1, 1, 2, {})\nreturn 1\n"),
    ("string.pack", 'return string.pack("i4", 1)\n'),
    ("utf8 库", "return utf8.char(65)\n"),
    ("require utf8", 'return require("utf8")\n'),
    ("warn() 5.4+", 'warn("hi")\nreturn 1\n'),
    ("load 传字符串", 'return load("return 1")\n'),
    (r"pattern 里写 \0", 'return ("a\\0b"):match("[\\0]")\n'),
    ("%d 配除法结果", "local a, b = 3, 2\nreturn string.format(\"%d\", a / b)\n"),
]
for name, src in MUST_WARN:
    errs, warns, _ = lint(src)
    ok(f"A  报出 WARN：{name}", warns >= 1, f"ERR={errs} WARN={warns}")

print()
print("=" * 96)
print("★ B. 不该抓的一条都不能抓（误报 = 这个 lint 会被人 ignore 掉）")
print("=" * 96)
MUST_NOT_CATCH = [
    ("URL 里的 //（在字符串里）", 'local u = "http://192.0.2.10:4567/api"\nreturn u\n'),
    ("字符串里的 & 和 |", 'local s = "a & b | c"\nreturn s\n'),
    ("字符串里的 <<>>", 'local s = "a << b >> c"\nreturn s\n'),
    ("字符串里的 goto", 'local s = "goto ::x::"\nreturn s\n'),
    ("~= 不等于（5.1 就有）", "local a, b = 1, 2\nreturn a ~= b\n"),
    ("单个 / 不是整除", "local a, b = 6, 2\nreturn a / b\n"),
    ("行注释里的 goto ///&|", "local a = 1 -- goto x // y & z\nreturn a\n"),
    ("长注释里的 goto / & / //",
     "local a = 1\n--[[ 说明：不要用 goto，也别写 a // b 或 a & b ]]\nreturn a\n"),
    ("长字符串里的 //", 'local s = [[http://a/b]]\nreturn s\n'),
    ("表下标 [0] 不是 \\0",
     'local t = {[0] = "z"}\nreturn t[0]\n'),
    ("格式串里的 / 不是除法",
     'return string.format("%s/event%d", "a", 3)\n'),
    ("格式串里 a %d / b %d 也不是除法",
     'local x, y = 1, 2\nreturn string.format("%d / %d", x, y)\n'),
    ("%d 配整数不是问题", "local n = 5\nreturn string.format(\"%d\", n)\n"),
    ("%d 配 # 不是问题", 'local t = {1, 2}\nreturn string.format("%d", #t)\n'),
    ("%d 配 math.floor 不是问题",
     'local x = 1.7\nreturn string.format("%d", math.floor(x))\n'),
    ("pattern 里的 %d+ 不是格式串",
     'return ("a12"):match("%d+")\n'),
    ("__index 元方法没问题",
     "local t = setmetatable({}, { __index = function() return 1 end })\nreturn t.x\n"),
    ("__tostring 元方法没问题",
     "local t = setmetatable({}, { __tostring = function() return 'x' end })\n"
     "return tostring(t)\n"),
    ("转义过的反斜杠 + z 不是 \\z 转义",
     'local s = "a\\\\z"\nreturn s\n'),
    ("转义过的反斜杠 + x 不是 \\x 转义",
     'local s = "a\\\\x41"\nreturn s\n'),
    ("%c 字符类不受影响", 'return ("a"):gsub("[%c\\\\\\"]", "?")\n'),
]
for name, src in MUST_NOT_CATCH:
    errs, warns, found = lint(src)
    ok(f"B  不误报：{name}", errs == 0 and warns == 0,
       "" if (errs == 0 and warns == 0) else str(found[:2]))

print()
print("  --- 逃生舱：那一行加了 lua51lint: ignore 就该放过 ---")
errs, warns, _ = lint("local a = 1 -- lua51lint: ignore\nlocal b = a // 2\nreturn b\n")
ok("B  lua51lint: ignore 只作用于它所在的那一行",
   errs == 1, f"ERR={errs}（第二行还是该报）")
errs, warns, _ = lint("local a = 1\nlocal b = a // 2 -- lua51lint: ignore\nreturn b\n")
ok("B  lua51lint: ignore 写在问题行的行尾 -> 放过", errs == 0, f"ERR={errs}")

print()
print("=" * 96)
print("★ C. 剥离逻辑与**行号对齐**（行号错位比不报还坏：会去改没问题的代码）")
print("=" * 96)
SAMPLE = "\n".join([
    'local a = 1',                                             # 1
    '--[[ 长注释',                                             # 2
    '   这里写着 goto /// 和 a & b，都不该被抓',                # 3
    ']]',                                                      # 4
    'local url = "http://x/y?a=1&b=2"',                        # 5
    'local s = [[ 长字符串里的 // 和 & 也不算 ]]',              # 6
    '-- 行注释里的 a | b',                                     # 7
    'local c = a // 2',                                        # 8  ← 唯一真问题
    'return c',                                                # 9
])
errs, warns, found = lint(SAMPLE)
ok("C1 9 行样本里只报出 1 个 ERR", errs == 1, f"ERR={errs} {[f[1] for f in found]}")
ok("C2 ★ 报的行号正好是第 8 行（不是第 3 行注释里的，也没错位）",
   found and found[0][1] == 8, str(found))
ok("C3 报的列号落在 `//` 上（第 13 列附近）",
   found and 12 <= found[0][2] <= 15, str(found[0][2] if found else None))

# 剥离后行数必须和原文一致（否则后面所有行号都是错的）
for name, src in [
    ("普通代码", SAMPLE),
    ("未闭合字符串（容错）", 'local s = "abc\nreturn 1\n'),
    ("未闭合长字符串", "local s = [[abc\nreturn 1\n"),
    ("字符串里有转义引号", 'local s = "a\\"b"\nlocal t = 1\n'),
    ("长注释跨多行", "--[[\n\n\n]]\nlocal a = 1\n"),
    ("空文件", ""),
    ("只有注释", "-- 就这一行\n"),
]:
    stripped = lua51lint.strip_lua(src)
    ok(f"C4 剥离后行数不变：{name}",
       stripped is not None and stripped.count("\n") == src.count("\n"),
       f"原 {src.count(chr(10))} 行 -> 剥离后 "
       f"{'None' if stripped is None else stripped.count(chr(10))} 行")

print()
print("=" * 96)
print("D. 真实交付目录必须干净（这条挂了就说明有代码要改）")
print("=" * 96)
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
errs_all, warns_all, bad = 0, 0, []
for fn in sorted(os.listdir(APP)):
    if not fn.endswith(".lua"):
        continue
    found = lua51lint.scan(os.path.join(APP, fn))
    e = [f for f in found if f[0] == "ERR"]
    w = [f for f in found if f[0] == "WARN"]
    errs_all += len(e)
    warns_all += len(w)
    if e or w:
        bad.append((fn, len(e), len(w)))
ok(f"D1 交付目录 {len([f for f in os.listdir(APP) if f.endswith('.lua')])} 个 .lua "
   "文件：0 处 ERR", errs_all == 0, str(bad))
ok("D2 同时 0 处 WARN（有 WARN 说明有地方需要人工看一眼）",
   warns_all == 0, f"WARN={warns_all} {bad}")

print()
print("=" * 96)
failures = [r for r in results if not r[0]]
shutil.rmtree(TMP, ignore_errors=True)
if failures:
    print(f"失败 {len(failures)} 项：")
    for _, name, detail in failures:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
