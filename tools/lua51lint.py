#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""Lua 5.1 / LuaJIT 兼容性 lint —— 防止"测试全绿、真机黑屏"。

============================================================================
为什么必须有这一节
============================================================================
本项目有一个**结构性陷阱**：

    离线测试跑在  lupa → Lua 5.5
    真机跑在      LÖVE → LuaJIT → Lua 5.1

也就是说测试用的是一门**比目标更新**的语言。凡是"5.2+/5.3+ 新增、5.1 没有"的
语法，在测试里畅通无阻，一上真机就是语法错误 —— 而 LÖVE 的语法错误表现就是
**窗口一闪而过或全黑**，跟"找不到运行时""权限不对"几乎分不出来，
排查一次要拔卡、看日志、重打包，成本极高。

把这层落差提前到离线阶段静态拦下，比事后 debug 便宜几个数量级。

============================================================================
两遍扫描（这个区分很重要）
============================================================================
   第一遍扫**剥掉注释和字符串之后**的代码：
       语法层面的东西（goto、//、位运算……）。必须先剥，
       否则 URL 里的 `//`、日志文案里的 `&` 全会误报，
       误报多了这个 lint 就会被人加一堆 ignore 加废掉。

   第二遍扫**原始源码**：
       只针对"字符串**里面**的写法"（`\0` 写进 pattern、格式串里的 %d）。
       这些内容在第一遍里已经被剥掉了，只能回头扫原文。
       为了避免误报，第二遍的规则都带"同行必须同时出现某关键词"的前置条件。

============================================================================
检查项
============================================================================
  第一遍（语法，ERR）
    ERR  goto / ::label::        5.2+ 才有
    ERR  //  整除               5.3+ 才有
    ERR  & | ~ << >> 位运算      5.3+ 才有（`~=` 不算，那是 5.1 就有的不等于）
    ERR  \u{XXXX} 字符串转义      5.3+ 才有
    ERR  local x <const>/<close> 5.4+ 才有
    ERR  setfenv / getfenv       5.1 有、5.2+ 删了（我们不用它，出现即可疑）
    WARN unpack( 裸用             5.1 是全局 unpack、5.3+ 只有 table.unpack
    WARN load( 传字符串            5.1 的 load 只接受函数（字符串要用 loadstring）
    WARN math.type / tointeger   5.3+ 才有
    WARN table.move / string.pack 5.3+ 才有
    WARN utf8. / require("utf8")  5.3+ 才有（LÖVE 自己塞了一个，离线环境没有）

  第二遍（字符串内容，WARN）
    WARN \0 直接写在 [...] pattern 里  5.1 的 pattern 不能含 \0（要用 %z）
    WARN string.format 的 %d/%x/%o    5.1 静默截断小数、5.3+ 直接报错

个别确实需要的地方，在那一行加注释 `lua51lint: ignore` 跳过。

用法：
    python tools/lua51lint.py [文件或目录 ...]
    不带参数则扫 package/Ports/RGDS Suwayomi/*.lua
"""
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")

NOQA = re.compile(r"lua51lint:\s*ignore", re.I)


# ===========================================================================
# 第一步：剥离注释与字符串（保持行号完全对齐）
# ===========================================================================
# ★ 顺序不能错：必须先判 `--`，再判 `[[`。
#   反过来的话 `--[[ 长注释 ]]` 会被当成普通行注释处理，
#   长注释里的正文会原样留在"代码"里参与扫描 → 满屏误报。
#   （这个顺序坑我在第一版里就踩了，值得写下来。）
_INTERESTING = re.compile(r"[-\[\"']")


def strip_lua(src, blank_strings=True, blank_comments=True):
    """生成一个"视图"：把注释 / 字符串换成等长空白（换行保留）。

    两种视图各有用处，**不能混**：
        blank_strings=True   给语法规则用（否则 URL 里的 // 会被当整除）
        blank_strings=False  给"字符串里面"的规则用（\\u{ } \\z \\0 …）

    清空时**长度和换行位置完全不变**，所以行号/列号和原文一一对应，
    报错可以直接指回源文件那一行。
    """
    out = []
    n = len(src)
    i = 0

    def repl(seg):
        if blank_strings:
            return "".join("\n" if ch == "\n" else " " for ch in seg)
        return seg

    def repl_comment(seg):
        if blank_comments:
            return "".join("\n" if ch == "\n" else " " for ch in seg)
        return seg

    while i < n:
        m = _INTERESTING.search(src, i)
        if not m:
            out.append(src[i:])
            break
        j = m.start()
        out.append(src[i:j])
        ch = src[j]

        # ---- 注释 ----
        # ★ 必须先判 `--` 再判 `[[`。反过来的话 `--[[ 长注释 ]]` 会被当成
        #   普通行注释，长注释的正文原样留在"代码"里参与扫描 → 满屏误报。
        if ch == "-" and src.startswith("--", j):
            k = j + 2
            lm = re.match(r"\[(=*)\[", src[k:])
            if lm:                                   # 长注释 --[[ ... ]]
                close = "]" + lm.group(1) + "]"
                e = src.find(close, k + len(lm.group(0)))
                e = n if e < 0 else e + len(close)
                out.append(repl_comment(src[j:e]))
                i = e
            else:                                    # 行注释 -- ...
                e = src.find("\n", k)
                if e < 0:
                    e = n
                out.append(repl_comment(src[j:e]))
                i = e
            continue

        # ---- 长字符串 [[ ... ]] / [=[ ... ]=] ----
        if ch == "[":
            lm = re.match(r"\[(=*)\[", src[j:])
            if lm:
                close = "]" + lm.group(1) + "]"
                e = src.find(close, j + len(lm.group(0)))
                e = n if e < 0 else e + len(close)
                out.append(repl(src[j:e]))
                i = e
                continue
            out.append(ch)
            i = j + 1
            continue

        # ---- 短字符串 ----
        k = j + 1
        while k < n:
            if src[k] == "\\":
                k += 2
                continue
            if src[k] == ch:
                k += 1
                break
            if src[k] == "\n":       # 未闭合：容错，停在行尾
                break
            k += 1
        out.append(repl(src[j:k]))
        i = k

    code = "".join(out)
    if len(code) != len(src):        # 不该发生；真发生说明剥离逻辑坏了
        return None
    return code


# ===========================================================================
# 第二步：规则
# ===========================================================================
# ★ 先分清两种不对称，这个区分决定了"什么才值得报错"：
#
#   (X) 5.5 认、5.1 不认        → **测试绿、真机挂**。最危险，必须 ERR。
#                                 （goto / // / 位运算 / \x 转义 …）
#   (Y) 5.1 认、5.5 不认        → 测试会**当场报错**，真机其实能跑。
#                                 烦人但安全（比如 %d 喂小数、tostring(1.0)）。
#
#   所以 ERR 只放 (X)。(Y) 最多 WARN，而且必须**精准**——
#   第一版我把所有 `%d` 都报了，结果 51 条 WARN 里 47 条是
#   `#t`、`math.floor(x)`、`M.MAX_DEPTH` 这种本来就是整数的，
#   纯噪音。噪音的后果是没人看这个 lint，等于没做。
# ===========================================================================
CODE_RULES = [
    # ---- (X) 类：真机会挂 ----
    ("ERR", re.compile(r"(?<![\w.])goto\s+[A-Za-z_]"),
     "goto 是 Lua 5.2+ 的语法，LuaJIT/5.1 不支持",
     "改写成 while/repeat 结构"),
    ("ERR", re.compile(r"::\s*[A-Za-z_]\w*\s*::"),
     "标签（label）是 Lua 5.2+ 的语法",
     "和 goto 一起拿掉"),
    ("ERR", re.compile(r"(?<![/*])//(?![/*])"),
     "`//` 整除是 Lua 5.3+ 的语法",
     "用 math.floor(a / b)"),
    ("ERR", re.compile(r"(?<![-~<>])<<(?!=)|(?<![-])>>(?!=)"),
     "位移运算符是 Lua 5.3+ 的语法",
     "用乘法/除法代替"),
    ("ERR", re.compile(r"(?<![&])&(?![&=])|(?<![|])\|(?![|=])"),
     "按位与/或是 Lua 5.3+ 的语法",
     "用算术或查表代替"),
    ("ERR", re.compile(r"(?<!~)~(?!=)"),
     "按位取反是 Lua 5.3+ 的语法（`~=` 不受影响）",
     "拿掉或用算术代替"),
    ("ERR", re.compile(r"<\s*(const|close)\s*>"),
     "局部变量属性（<const>/<close>）是 Lua 5.4+ 的语法",
     "拿掉属性"),
    ("ERR", re.compile(r"(?<![\w.])setfenv\s*\(|(?<![\w.])getfenv\s*\("),
     "setfenv/getfenv 只在 5.1 有，5.2+ 已删除",
     "用上值（upvalue）或显式参数"),
    # ★ 最阴的一条：不是语法错，是**运行时被静默忽略**。
    #   5.1 只在 userdata 上认 __len，表上的 __len 会被当成不存在，
    #   于是 `#t` 走"原始长度"而不是你的函数 —— 不报错，只是结果不对。
    ("ERR", re.compile(r"__len\s*="),
     "表元方法 __len 在 5.1 被**静默忽略**（5.1 只对 userdata 生效），"
     "不是语法错但结果会不对",
     "用显式的 t:count() 方法，或在 make_* 里存一个 n 字段"),

    # ---- (Y) 类 & 其它版本差异：WARN ----
    ("WARN", re.compile(r"(?<![\w.])unpack\s*\("),
     "裸 unpack 只在 5.1 有；5.3+ 只有 table.unpack",
     "写成 (table.unpack or unpack)"),
    ("WARN", re.compile(r"(?<![\w.])table\.(unpack|pack)\s*\("),
     "table.unpack / table.pack 是 Lua 5.2+ 的",
     "写成 (table.unpack or unpack)"),
    ("WARN", re.compile(r"(?<![\w.])rawlen\s*\("),
     "rawlen 是 Lua 5.2+ 的",
     "用 # 或自己数"),
    ("WARN", re.compile(r"(?<![\w.])coroutine\.isyieldable\b"),
     "coroutine.isyieldable 是 Lua 5.3+ 的",
     "拿掉或自行维护状态"),
    ("WARN", re.compile(r"(?<![\w.])load\s*\(\s*[\"'\[a-zA-Z_]"),
     "5.1 的 load 只接受函数，字符串要用 loadstring",
     "用 loadfile，或 (loadstring or load) 兼容写法"),
    ("WARN", re.compile(r"(?<![\w.])math\.(type|tointeger|maxinteger|mininteger|ult)\b"),
     "math.type / tointeger / maxinteger / ult 是 Lua 5.3+ 的",
     "用 math.floor(n) == n 判断整数"),
    ("WARN", re.compile(r"(?<![\w.])table\.move\s*\(|(?<![\w.])string\.pack\s*\("),
     "table.move / string.pack 是 Lua 5.3+ 的",
     "自己循环实现"),
    # ★ 只查 `utf8.xxx` 这种调用形态（它在剥离字符串后依然可见）。
    #   `require("utf8")` 那种要看见引号才行，放在第二遍里查。
    ("WARN", re.compile(r"(?<![\w.])utf8\.[a-z]"),
     "utf8 库是 Lua 5.3+ 的（LÖVE 自带一份，离线环境没有）",
     "自己实现 UTF-8 处理，或只在 pcall 里 require"),
    ("WARN", re.compile(r"(?<![\w.])warn\s*\("),
     "warn() 是 Lua 5.4+ 才有",
     "用 print 或自己的日志函数"),
]

# 第二遍：扫**原始源码**——因为规则针对的是"字符串里面"的写法，
# 而这些内容在第一遍里已经被剥掉了。
#
# ★ 这个区分不能搞错，否则规则**永远不会命中**，而 lint 照样报 OK：
#   第一版我就把 `require("utf8")` 和 `load("...")` 放在了第一遍，
#   它们的正则里带引号，而第一遍的输入里引号已被清空 → 两条规则形同虚设。
#   自测（test_lua51lint.py 的 A 段）就是专门为抓这种情况写的。
LITERAL_RULES = [
    # (X) 类，藏在字符串里
    ("ERR", re.compile(r"(?<!\\)\\u\{"),
     r"`\u{XXXX}` 转义是 Lua 5.3+ 的；5.1 会报 invalid escape sequence",
     "直接写 UTF-8 字节，或用 string.char()", None),
    ("ERR", re.compile(r"(?<!\\)\\z"),
     r"`\z`（跳过后续空白）是 Lua 5.2+ 的；5.1 会报 invalid escape sequence",
     "把字符串写成多段拼接", None),
    # ★ 注意这里是 Python 正则，不是 Lua pattern：
    #   `%x` 在 Lua pattern 里是"十六进制数字"，在 Python re 里就是字面的 %x。
    #   第一版照抄成了 `\\x%x%x`，于是这条规则一次都没命中过。
    ("ERR", re.compile(r"(?<!\\)\\x[0-9a-fA-F]{2}"),
     r"`\xNN` 十六进制转义是 Lua 5.2+ 的；5.1 会报 invalid escape sequence",
     "用 string.char(0xNN)", None),

    # 需要看见引号才能判断的
    ("WARN", re.compile(r"""require\s*\(\s*["']utf8["']\s*\)"""),
     "utf8 库是 Lua 5.3+ 的（LÖVE 自带一份，离线环境没有）",
     "自己实现 UTF-8 处理，或只在 pcall 里 require", None),
    ("WARN", re.compile(r"""(?<![\w.])load\s*\(\s*["'\[]"""),
     "5.1 的 load 只接受函数，传字符串要用 loadstring",
     "用 loadfile，或 (loadstring or load) 兼容写法", None),

    # (Y) 类 / 需要人工确认
    # ★ Lua 5.1 的 pattern **不能包含 \0**（5.2+ 才可以），只能用 %z。
    ("WARN", re.compile(r"\[\^?[^\]]*\\0[^\]]*\]"),
     r"Lua 5.1 的 pattern 不能包含 \0（5.2+ 才可以），只能用 %z",
     r"改用 %z，或用 [%c] 这样的字符类", None),

    # ★ 只在"同一行确实出现了除法"时才是真问题。
    #   否则 `string.format("%d", #t)` 这种正常写法会被误报。
    #   （而且方向是 (Y)：测试会当场报错，真机反而只是截断 —— 所以只是 WARN。）
    ("WARN", re.compile(r"%[-0-9.]*[dioxX]"),
     "格式串 %d/%i/%o/%x 配上「算出来的值」：5.1 静默截断小数、"
     "5.3+ 直接报错，两边行为不一致",
     "先 math.floor 再格式化，或用 %.0f",
     re.compile(r"[A-Za-z_)\]]\s*/\s*[A-Za-z_(]")),
]


def scan(path):
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    # 两个视图：
    #   code —— 注释和字符串都清空（语法规则用）
    #   lit  —— 只清注释、**保留字符串**（"字符串里面"的规则用）
    code = strip_lua(src, blank_strings=True, blank_comments=True)
    lit = strip_lua(src, blank_strings=False, blank_comments=True)
    if code is None or lit is None:
        return [("ERR", 0, 0, "无法剥离注释/字符串（可能有未闭合的字符串或长括号）",
                 "先修好语法再跑 lint")]

    raw_lines = src.split("\n")
    code_lines = code.split("\n")
    lit_lines = lit.split("\n")
    found = []

    # ---- 第一遍：语法（扫 code）----
    for lineno, line in enumerate(code_lines, 1):
        raw = raw_lines[lineno - 1] if lineno <= len(raw_lines) else ""
        if NOQA.search(raw):
            continue
        for level, pat, msg, hint in CODE_RULES:
            for m in pat.finditer(line):
                found.append((level, lineno, m.start() + 1, msg, hint))

    # ---- 第二遍：字符串内容（扫 lit）----
    for lineno, line in enumerate(lit_lines, 1):
        raw = raw_lines[lineno - 1] if lineno <= len(raw_lines) else ""
        if NOQA.search(raw):
            continue
        for level, pat, msg, hint, need in LITERAL_RULES:
            if need is not None:
                # 约定：need 是**正则**时，在 code（字符串已清空）里找 ——
                #   因为 `%s/event%d` 里的 `/` 不是除法，不能误判；
                #   need 是**子串**时，在 lit 里找。
                if hasattr(need, "search"):
                    cline = code_lines[lineno - 1] if lineno <= len(code_lines) else ""
                    if not need.search(cline):
                        continue
                elif need not in line:
                    continue
            for m in pat.finditer(line):
                found.append((level, lineno, m.start() + 1, msg, hint))

    # 去重（同一位置可能被两条规则命中）
    seen, uniq = set(), []
    for f in found:
        key = (f[1], f[2], f[3])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    return uniq


def main():
    targets = sys.argv[1:] or [APP]
    files = []
    for t in targets:
        if os.path.isdir(t):
            files += [os.path.join(t, fn) for fn in sorted(os.listdir(t))
                      if fn.endswith(".lua")]
        else:
            files.append(t)

    total_err = total_warn = 0
    print(f"Lua 5.1 / LuaJIT 兼容性 lint —— 扫 {len(files)} 个文件")
    print("（测试跑在 Lua 5.5，真机跑在 LuaJIT/5.1 —— 这一节专抓那段落差）")
    print()

    for path in files:
        rel = os.path.relpath(path, BASE)
        if not os.path.exists(path):
            print(f"[FAIL] {rel} —— 文件不存在")
            total_err += 1
            continue
        found = scan(path)
        errs = [f for f in found if f[0] == "ERR"]
        warns = [f for f in found if f[0] == "WARN"]
        total_err += len(errs)
        total_warn += len(warns)

        if not found:
            print(f"[OK]   {rel}")
            continue

        print(f"[{'FAIL' if errs else 'WARN'}] {rel}   ERR={len(errs)} WARN={len(warns)}")
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().split("\n")
        for level, lineno, col, msg, hint in found:
            print(f"        {level}  第 {lineno} 行 第 {col} 列：{msg}")
            print(f"              → {hint}")
            if 0 < lineno <= len(raw):
                print(f"              源码：{raw[lineno - 1].strip()[:110]}")

    print()
    print(f"合计：ERR {total_err} 处，WARN {total_warn} 处")
    if total_err:
        print()
        print("★ ERR 是**真机一定会挂**的写法（5.1 没这个语法），必须改掉。")
        print("  WARN 需要人工确认：有些是历史包袱，有些确实要兼容两套写法。")
    sys.exit(1 if total_err else 0)


if __name__ == "__main__":
    main()
