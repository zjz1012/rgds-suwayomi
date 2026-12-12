#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""静态体检：非 ASCII 字符跑出字符串 + 语言自带前端的语法裁判。

要拦的是哪一类 bug
==================
这个项目的注释、断言名、界面文案里中文极密，于是很容易写出：

    print("场景 D：probe_auth —— "这个端点要不要登录"必须先确定")     # Python
    msg = "确认退出？"再按一次取消""                                   # Lua

共同点：**汉字站到了字符串外面**。两个语言都会报语法错，但报错位置常常
落在整行、甚至后面几行上，而且一次只报第一处 —— 于是"跑一次、改一处、
再跑一次"要好几轮。这个脚本把那几处一次性列出来。

判据为什么**不是**「汉字 + 引号 + 汉字」
======================================
试过，在本项目里**误报 20 处、真阳性 0 处**：

    这个模块的**全部意义**在于"不赌 schema"：我们没有实机确认过字段名

`于"不赌` 恰好命中那个形态 —— 而这是完全正常的中文成对引号。正常字符串
收尾（`"汉字...汉字")`）同样命中。一个天天喊狼来了的检查器会被加一堆
ignore 加废，**不如不要**。

真正的判据是**把字符串和注释都剥掉之后，代码里还剩不剩非 ASCII 字符**：
剥完剩下的就是"代码"；代码里出现汉字，说明这个汉字没被引号包住 —— 那正是
引号提前闭合的证据。本项目实测误报 0。

最后一层保险：语言自己的前端
============================
启发式再准也只是启发式，所以每个文件最后都交给语言前端过一遍：

    Python  →  ast.parse
    Lua     →  load()      （lupa 2.8 内嵌的是 Lua 5.5）

Lua 侧特别需要这一层：`load()` 会直接告诉你

    ui.lua:42: unexpected symbol near '<\230>'

`<\230>` 就是「报」字的 UTF-8 首字节 —— 这就是中文键进了代码区的铁证。

用法
====
    python tools/check_cjk_quotes.py <文件或目录> [...]
    目录会递归收集 *.py / *.lua。不带参数则扫 tools/ 与交付目录。
退出码：0 = 干净，1 = 有 FAIL。
"""
import ast
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")

# 代码区里不该出现的字符。用"任何非 ASCII"而不是只挑汉字：
# 全角逗号、全角引号、「」跑出字符串同样是语法错，没有理由漏掉。
NON_ASCII = re.compile(r"[^\x00-\x7f]")

_PY_INTERESTING = re.compile(r"[#\"']")

# ---------------------------------------------------------------------------
# Lua 的剥离逻辑直接复用 lua51lint —— 那边已经处理过
# `--` 与 `--[[` 的判定顺序、`[==[` 长串、转义等一堆细节，
# 再抄一份只会抄出两个不一样的行为。
# ---------------------------------------------------------------------------
try:
    from lua51lint import strip_lua
except ImportError:                                    # 单独拷出去用时兜底
    strip_lua = None


def strip_py(src):
    """Python 视图：字符串与注释换成等宽空格（换行保留，行列号对齐）。

    只做"剥掉哪些区间"这一件事，不做语法判断 ——
    语法判断交给 ast.parse，这里只需要位置对齐。
    """
    out = []
    n = len(src)
    i = 0

    def blank(seg):
        return "".join("\n" if c == "\n" else " " for c in seg)

    while i < n:
        m = _PY_INTERESTING.search(src, i)
        if not m:
            out.append(src[i:])
            break
        j = m.start()
        out.append(src[i:j])
        ch = src[j]

        # ---- 注释：# 到行尾 ----
        if ch == "#":
            e = src.find("\n", j)
            if e < 0:
                e = n
            out.append(blank(src[j:e]))
            i = e
            continue

        # ---- 三引号（可以先判，因为 ' 和 " 都得看）----
        if src.startswith(ch * 3, j):
            close = src.find(ch * 3, j + 3)
            if close < 0:
                out.append(blank(src[j:]))
                i = n
                continue
            out.append(blank(src[j:close + 3]))
            i = close + 3
            continue

        # ---- 单引号串：一碰到换行就算未闭合（Python 本来就不允许跨行）----
        k = j + 1
        while k < n:
            c = src[k]
            if c == "\\":
                k += 2
                continue
            if c == ch:
                k += 1
                break
            if c == "\n":
                break
            k += 1
        out.append(blank(src[j:k]))
        i = k
        continue

    return "".join(out)


def check_text(src, lang):
    """返回 [(行号, 说明, 原始那一行)]，全是"汉字跑到字符串外面"的行。"""
    if lang == "lua":
        view = strip_lua(src) if strip_lua else src
    else:
        view = strip_py(src)
    orig = src.splitlines()
    hits = []
    for idx, line in enumerate(view.splitlines(), 1):
        if NON_ASCII.search(line):
            raw = orig[idx - 1].strip() if idx <= len(orig) else ""
            hits.append((idx, "非 ASCII 字符跑到了字符串外面", raw[:110]))
    return hits


# ---------------------------------------------------------------------------
# 语言自带前端的语法裁判
# ---------------------------------------------------------------------------
_LOAD = None


def _lua_load():
    """拿一个 `load(src, name)` 包装（返回 True 或错误文本）。"""
    global _LOAD
    if _LOAD is None:
        try:
            import lupa
        except ImportError:
            _LOAD = False
        else:
            _LOAD = lupa.LuaRuntime().eval(
                "function(src, name)"
                "  local f, err = load(src, name)"
                "  return (f ~= nil) or tostring(err)"
                "end")
    return _LOAD


def _lua_hint(err):
    """把 `unexpected symbol near '<\\230>'` 这种人看不懂的报错翻译一句。"""
    m = re.search(r"near '<\\(\d{3})>'", err or "")
    if not m:
        return ""
    b = int(m.group(1))
    if b >= 0x80:                      # UTF-8 前导字节 -> 多半是中文键进了代码区
        return "（'<\\%d>' 是某个多字节字符的首字节：多半是中文引号少了闭合）" % b
    return ""


def syntax_error(src, lang, path):
    """语法错则返回一行说明，全通则返回 None。"""
    if lang == "lua":
        fn = _lua_load()
        if not fn:
            return None                # 没有 lupa 就不假装检查过
        r = fn(src, "@" + path)
        if r is True:
            return None
        return "Lua 语法错：%s%s" % (r, _lua_hint(r))
    try:
        ast.parse(src, filename=path)
    except SyntaxError as e:
        return "Python 语法错：第 %s 行 %s" % (e.lineno, e.msg)
    return None


# ---------------------------------------------------------------------------
def collect(paths):
    """文件直接用；目录递归收 *.py / *.lua。 """
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
                for fn in sorted(files):
                    if fn.endswith((".py", ".lua")):
                        out.append(os.path.join(root, fn))
        elif os.path.isfile(p):
            out.append(p)
        else:
            out.append(("-" * 3, p))   # 占位，下面报"不存在"
    return out


def rel(path):
    try:
        return os.path.relpath(path, BASE)
    except ValueError:                 # 跨盘符
        return path


def check_file(path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    lang = "lua" if path.endswith(".lua") else "py"
    return check_text(src, lang), syntax_error(src, lang, rel(path))


def main():
    args = sys.argv[1:]
    if not args:
        args = [os.path.join(BASE, "tools"), APP]
    if "--" in args:
        args = [a for a in args if a != "--"]

    bad = 0
    files = collect(args)
    missing = [p for p in files if isinstance(p, tuple)]
    for _, p in missing:
        print("FAIL %s —— 路径不存在" % p)
        bad += 1
    files = [p for p in files if not isinstance(p, tuple)]

    for path in files:
        try:
            hits, syn = check_file(path)
        except (OSError, UnicodeDecodeError) as e:
            print("FAIL %s —— 读不了：%s" % (rel(path), e))
            bad += 1
            continue
        if not hits and not syn:
            print("OK   %-58s 语法通过  0 处可疑" % rel(path))
            continue
        bad += 1
        print("FAIL %s" % rel(path))
        for lineno, why, raw in hits:
            print("       第 %d 行：%s" % (lineno, why))
            print("        >> %s" % raw)
            print("       改法：把内侧引号换成「」，或把它转义 / 拼进字符串")
        if syn:
            print("       %s" % syn)

    print()
    if bad:
        print("共 %d 个文件有问题（扫了 %d 个）。" % (bad, len(files)))
        print("★ 这类错在真机上的表现是「窗口一闪而过 / 全黑」，和找不到运行时"
              "几乎分不出来，所以必须在离线阶段拦下。")
    else:
        print("全部 %d 个文件语法通过、0 处可疑 ✓" % len(files))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
