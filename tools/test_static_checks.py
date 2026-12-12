#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 check_cjk_quotes.py —— 静态体检器自身的可信度。

为什么这个检查器值得单独测
==========================
它的第一版判据是「汉字 + 双引号 + 汉字」，跑在真实代码上报了 **20 处**，
其中真问题 **0 处** —— 因为中文里正常写「他说"你好"」时，
`说"你好` 恰好命中；正常的字符串收尾 `"汉字...汉字")` 也命中。

一个天天喊狼来了的检查器，结局一定是被人加一堆 ignore 加废。
所以这里最要紧的一节不是「该抓的抓到」（B），
而是 **「不该抓的一条都不能抓」（C）** —— C 节里那些样本
就是从当初那 20 条误报里挑出来的真实形态。

另一件要钉住的事：检查器自己的判据也可能失效。所以每个文件最后都交给
语言前端过一遍（Python 用 ast.parse、Lua 用 load()），D 节测的就是
「前端确实能当裁判用」，包括 Lua 中文裸引号那种看不懂的报错提示。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_cjk_quotes as CK                                    # noqa: E402

results = []


def assert_true(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<56} {detail}")
    return bool(cond)


def assert_eq(name, actual, expected):
    ok = actual == expected
    results.append((ok, name, actual))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<56} {actual!r} (期望 {expected!r})")
    return ok


print("=" * 96)
print("A. strip_py —— 剥得干净、且**行号列号一点都不许动**")
print("=" * 96)

# 剥离的意义全在于「位置对齐」：报错要能直接指回源文件那一行。
# 一旦行数变了，所有的行号断言就都是假的。
src = 'a = 1\ns = "有 中 文"\nb = 2\n# 这 是 注 释\nc = 3\n'
view = CK.strip_py(src)
assert_eq("A1 剥离后行数不变", len(view.splitlines()), 5)
assert_true("A2 字符串内容被剥掉（汉字不见了）", "有" not in view)
assert_true("A3 注释内容被剥掉（汉字不见了）", "这" not in view.splitlines()[3])
assert_eq("A4 代码部分原样保留", view.splitlines()[0], "a = 1")
assert_eq("A5 换行位置没变（第 3 行还是 b = 2）", view.splitlines()[2], "b = 2")

# 三引号（docstring）常常跨很多行，最容易把行数剥乱
src3 = 'def f():\n    """\n    中 文\n    """\n    return "也 有 中 文"\n'
v3 = CK.strip_py(src3)
assert_eq("A6 三引号跨行：行数不变", len(v3.splitlines()), 5)
assert_true("A7 三引号里的汉字被剥掉", "中" not in v3)
assert_true("A8 三引号之后的字符串也被剥掉", "也" not in v3)
assert_eq("A9 三引号之后的代码保留", v3.splitlines()[4].strip(), "return")

# 转义引号不能把字符串提前截断
src4 = 's = \'it\\\'s 中 文\'\nt = 1\n'
v4 = CK.strip_py(src4)
assert_true("A10 转义引号：汉字仍然被正确剥掉", "中" not in v4)
assert_eq("A11 转义引号：下一行不受影响", v4.splitlines()[1], "t = 1")

# 未闭合的单引号串（Python 本来就不允许跨行）—— 容错到行尾，不能吞掉后面的行
src5 = 's = "没 闭 合\nnext = 1\n'
v5 = CK.strip_py(src5)
assert_eq("A12 未闭合字符串：容错后行数仍不变", len(v5.splitlines()), 2)
assert_eq("A13 未闭合字符串：不吞掉后面的代码", v5.splitlines()[1], "next = 1")

# f-string 里的嵌套引号（PEP 701，3.12+ 允许）—— 本项目里真有
src6 = 'print(f"{\'OK\' if x else \'FAIL\'} 中 文 {name}")\nk = 1\n'
v6 = CK.strip_py(src6)
assert_eq("A14 f-string 嵌套引号：行数不变", len(v6.splitlines()), 2)
assert_eq("A15 f-string 嵌套引号：不吞掉后面的代码", v6.splitlines()[1], "k = 1")


print()
print("=" * 96)
print("B. 该抓的必须抓到（就是「汉字跑到了字符串外面」）")
print("=" * 96)

# 当初真实踩到的形态：中文成对引号写成了裸双引号
BAD_PY = 'print("场景 D：probe_auth —— "这个端点要不要登录"必须先确定")'
hits = CK.check_text(BAD_PY, "py")
assert_eq("B1 中文裸引号：抓到 1 处", len(hits), 1)
assert_eq("B2 报的行号是第 1 行", hits[0][0], 1)
assert_true("B3 报出来的原文能让人一眼看到问题", "这个端点要不要登录" in hits[0][2])

# 一行里有两处也要全部报出来（一次只报第一处 = 要多跑几轮）
BAD2 = 'x = 1\nprint("a"甲"b"、"乙"c")\n'
h2 = CK.check_text(BAD2, "py")
assert_eq("B4 同一行多处只算一行（行号不重复）", len(h2), 1)
assert_eq("B5 但报的行号是对的（第 2 行）", h2[0][0], 2)

# 全角逗号/全角引号跑到代码区，同样是语法错，没有理由漏掉
assert_eq("B6 全角逗号跑到代码区也能抓到",
         len(CK.check_text('x = 1，y = 2', "py")), 1)
assert_eq("B7 全角引号跑到代码区也能抓到",
         len(CK.check_text('s = "a"“b”', "py")), 1)

# Lua 侧同款
BAD_LUA = 'local msg = "确认退出？"再按一次取消""\nlocal t = 1\n'
h3 = CK.check_text(BAD_LUA, "lua")
assert_eq("B8 Lua 中文裸引号：抓到 1 处", len(h3), 1)
assert_eq("B9 Lua 报的行号是第 1 行", h3[0][0], 1)
assert_eq("B10 Lua 正常的那一行不被牵连", len(CK.check_text(BAD_LUA, "lua")), 1)


print()
print("=" * 96)
print("★ C. 不该抓的一条都不能抓（这一节就是修这个工具的全部理由）")
print("=" * 96)

# ↓↓↓ 下面这些就是从当初那 20 条误报里挑出来的**真实形态** ↓↓↓
CLEAN = [
    ("C1 中文成对引号里的「字\"字」（误报元凶）",
     '# 而那会表现为"变体没命中"，看起来像阶梯写错了，方向完全错。'),
    ("C2 正常字符串收尾紧跟中文",
     'print("场景 D：probe_auth —— 必须先确定")'),
    ("C3 「字\"字」在行尾收尾",
     '# 于是"退到内嵌取章节"这条阶梯永远走不到。'),
    ("C4 汉字紧贴引号两边（`为「变体` 那种）",
     '# 于是那会表现为"变体没命中"，方向完全错。'),
    ("C5 docstring 里的中文引号",
     '"""按"含任意一段"匹配（子串匹配太容易吃过头时用）"""'),
    ("C6 中文注释整行",
     '# 探针必须**不带** cookie（不然永远试不出"要登录"）'),
    ("C7 全角引号写在字符串里",
     'print("他说“你好”，然后走了")'),
    ("C8 「」写在字符串里",
     'print("确认退出？按「取消」再问一次")'),
    ("C9 f-string 里嵌中文",
     'print(f"{name} 第 {i} 次")'),
    ("C10 拼接两个中文串",
     'print("上半句" + "下半句")'),
    ("C11 字符串里的中文引号加中文",
     's = "这里写\\"引号\\"是转义的"'),
]
for name, sample in CLEAN:
    n = len(CK.check_text(sample, "py"))
    assert_eq(name, n, 0)

# Lua 侧的同款误报形态
CLEAN_LUA = [
    ("C12 Lua 中文注释里的成对引号",
     '-- 表现为"变体没命中"，方向完全错\n'),
    ("C13 Lua 长注释里的中文引号",
     '--[[ 说明：表现为"变体没命中" ]]\nlocal x = 1\n'),
    ("C14 Lua 长字符串里的中文引号",
     'local s = [[他说"你好"，然后走了]]\n'),
    ("C15 Lua 正常中文字符串",
     'local s = "确认退出？按「取消」再问一次"\n'),
    ("C16 Lua 转义引号 + 中文",
     'local s = "这里写\\"引号\\"是转义的"\n'),
    ("C17 Lua 表里的中文键写成字符串",
     'local t = { ["章节列表"] = 1 }\n'),
]
for name, sample in CLEAN_LUA:
    n = len(CK.check_text(sample, "lua"))
    assert_eq(name, n, 0)


print()
print("=" * 96)
print("D. 语法裁判：交给语言自己的前端，而不是我的启发式")
print("=" * 96)

assert_true("D1 干净的 Python -> 没有语法错",
            CK.syntax_error('x = "中文"\n', "py", "t.py") is None)
e = CK.syntax_error(BAD_PY, "py", "t.py")
assert_true("D2 坏 Python -> 报出语法错", e is not None)
assert_true("D3 报出来的错里带行号", "第 1 行" in (e or ""), e)

assert_true("D4 干净的 Lua -> 没有语法错",
            CK.syntax_error('local s = "中文"\n', "lua", "t.lua") is None)

e2 = CK.syntax_error(BAD_LUA, "lua", "t.lua")
assert_true("D5 坏 Lua（中文裸引号）-> 报出语法错", e2 is not None)
assert_true("D6 且带文件名和行号（:1:）", "t.lua:1:" in (e2 or ""), e2)
# ★ 这一条是给人看的：`unexpected symbol near '<\230>'` 谁都读不懂，
#   所以必须附一句人话，否则收到报告的人第一反应是「这什么鬼」。
assert_true("D7 附带一句能读懂的解释（不是只丢一个 \\230）",
            "首字节" in (e2 or ""), e2)

# Lua 5.5 与真机 LuaJIT/5.1 的语法落差由 lua51lint 负责；
# 这里只确认 "5.5 也认的语法错" 能被 load() 抓到
e3 = CK.syntax_error('local = 1\n', "lua", "t.lua")
assert_true("D8 明显语法错（local = 1）也抓得到", e3 is not None, e3)

# 没有 lupa 的时候不能假装检查过 —— 返回 None 而不是报假错
_real = CK._LOAD
CK._LOAD = False
assert_true("D9 没有 lupa 时返回 None（不假装检查过）",
            CK.syntax_error(BAD_LUA, "lua", "t.lua") is None)
CK._LOAD = _real


print()
print("=" * 96)
print("E. 真实交付目录必须干净（这条挂了就说明有代码要改）")
print("=" * 96)

def scan_dir(root, exts):
    bad = []
    n = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for fn in sorted(files):
            if not fn.endswith(exts):
                continue
            n += 1
            p = os.path.join(dirpath, fn)
            hits, syn = CK.check_file(p)
            if hits or syn:
                bad.append((os.path.relpath(p, BASE), hits, syn))
    return n, bad


n_py, bad_py = scan_dir(os.path.join(BASE, "tools"), (".py",))
assert_true("E1 tools/ 里 %d 个 .py：0 处可疑、0 处语法错" % n_py,
            not bad_py, str(bad_py[:2]))

n_lua, bad_lua = scan_dir(APP, (".lua",))
assert_true("E2 交付目录 %d 个 .lua：0 处可疑、0 处语法错" % n_lua,
            not bad_lua, str(bad_lua[:2]))

assert_true("E3 交付目录的 .lua 数量对得上（12 个以上）", n_lua >= 12, n_lua)

# ★ 元级保险：如果哪天有人把 strip_lua 的复用去掉，Lua 那一半会静默失效。
assert_true("E4 元级保险：如果哪天有人把 strip_lua 的复用去掉，Lua 那一半会静默失效",
            CK.strip_lua is not None)


print()
print("=" * 96)
print("★ F. 方法调用的冒号：`self.方法名(` 会把 self 传成 nil")
print("=" * 96)
#  为什么值得专门加一节（2026-09-20 第十二轮）：
#  给阅读器加双页时写下 `if self.two_page_active() then` —— 少一个冒号。
#  Lua **不会报语法错**，只在运行时把 self 传成 nil，然后崩在
#  two_page_active 的第一行（attempt to index a nil value (local 'self')），
#  而那句报错离真正写错的地方隔了几十行。
#  这类错误打字时毫无手感、审查时极易滑过，静态抓它最划算。

import re

_METHOD_DEF = re.compile(r"function\s+[\w.]*[.:](\w+)\s*\(")
_DOT_CALL   = re.compile(r"\bself\.(\w+)\s*\(")


def strip_lua_line(s):
    """剥掉一行里的字符串字面量和注释。

    只求"不误报"，所以粗糙但保守：引号内容整段换成空格、遇到 `--` 直接截断。
    本项目里的多行字符串 [[...]] 只用于文件头注释，不会出现在表达式中间。
    """
    out, i, n, quote = [], 0, len(s), None
    while i < n:
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "\"'":
            quote = c
            out.append(" ")
            i += 1
            continue
        if c == "-" and i + 1 < n and s[i + 1] == "-":
            break
        out.append(c)
        i += 1
    return "".join(out)


def scan_dot_calls_text(src):
    """返回 (本文件用 `:` 定义过的方法名集合, [(行号, 名字, 原文), ...])"""
    methods = set(_METHOD_DEF.findall(src))
    hits = []
    for no, raw in enumerate(src.splitlines(), 1):
        for name in _DOT_CALL.findall(strip_lua_line(raw)):
            if name in methods:
                hits.append((no, name, raw.strip()))
    return methods, hits


def scan_dot_calls(path):
    with open(path, encoding="utf-8") as f:
        return scan_dot_calls_text(f.read())


_all_methods = 0
_bad_dot = []
for fn in sorted(os.listdir(APP)):
    if not fn.endswith(".lua"):
        continue
    ms, hs = scan_dot_calls(os.path.join(APP, fn))
    _all_methods += len(ms)
    for no, name, text in hs:
        _bad_dot.append("%s:%d self.%s()  ->  %s" % (fn, no, name, text))

assert_true("F1 扫到的方法定义数对得上（说明剥离没把代码整片吃掉）",
            _all_methods >= 60, _all_methods)
assert_true("F2 ★★ 交付目录里没有 `self.方法名(` 这种漏冒号的调用"
            "（Lua 不报语法错，只在运行时把 self 传成 nil）",
            not _bad_dot, " | ".join(_bad_dot[:4]))

# ★ 元级保险之一：这个检查器必须真的抓得到 —— 否则它就是个永远绿灯的假检查
_ms3, _hs3 = scan_dot_calls_text(
    "local A = {}\n"
    "function A:foo() return 1 end\n"
    "function A:bar() local x = self.foo() return x end\n")
assert_true("F3 ★★ 这个检查器真的抓得到（样本里 self.foo() 被命中）",
            len(_hs3) == 1 and _hs3[0][1] == "foo", _hs3)

# ★ 元级保险之二：不该抓的一条都不能抓（这个检查器的全部价值所在）
_ms4, _hs4 = scan_dot_calls_text(
    "local A = {}\n"
    "function A:foo() return 1 end\n"
    "function A:call()\n"
    "  local cb = self.on_done\n"        # 字段访问：不该抓
    "  if cb then cb(self) end\n"        # 回调调用（显式传 self）：不该抓
    "  self:foo()\n"                     # 正确的冒号调用：不该抓
    "  local s = \"self.foo()\"\n"       # 字符串里的样子货：不该抓
    "  -- self.foo() 写在注释里\n"        # 注释里的样子货：不该抓
    "  return self.foo\n"                # 取方法引用（合法但少见）：不该抓
    "end\n")
assert_true("F4 ★★ 不该抓的一条都不能抓（字段访问 / 回调 / 正确冒号"
            " / 字符串 / 注释 / 取引用）",
            not _hs4, _hs4)


print()
print("=" * 96)
bad = [r for r in results if not r[0]]
print("全部 %d 项通过 ✓" % len(results) if not bad
      else "失败 %d / %d" % (len(bad), len(results)))
print("=" * 96)
for r in bad:
    print("  FAIL %s   %r" % (r[1], r[2]))
sys.exit(0 if not bad else 1)
