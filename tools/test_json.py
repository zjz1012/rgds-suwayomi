#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 json.lua —— 零依赖纯 Lua JSON 编解码。

这一层错了，上面全部会跟着错（GraphQL 的响应就是 JSON），所以测得比较狠：
用 **Python 自带的 json 当裁判**，做 400 条随机数据的往返对拍。

★ 一个必须记住的前提：测试跑在 **Lua 5.5**（lupa），真机跑在 **LuaJIT / Lua 5.1**。
  所以这里除了功能，还专门盯几处两边行为不一致的地方：
    * 数字编码（5.1 的 %d 会静默截断小数，5.3+ 会直接报错）
    * 控制字符的 pattern（%z 在 5.3+ 没了）
    * 转义 / Unicode / 代理对
    * 整数精度（2^53 边界）
"""
import json
import os
import random
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
JSON_LUA = os.path.join(APP, "json.lua").replace("\\", "/")

TMP = tempfile.mkdtemp(prefix="rgds_json_")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

L.execute(r"""
package.preload["json"] = assert(loadfile("__JSON__"))
json = require("json")

-- 统一成一个字符串返回，免得 Python 侧去处理"几个返回值"这种不定长问题
function JDEC(s)
  local ok, v, w = json.decode(s)
  if not ok then return "!ERR " .. tostring(v) end
  return "!OK " .. json.encode(v) .. " || " .. tostring(w or "")
end
function JENC(v) return json.encode(v) end
""".replace("__JSON__", JSON_LUA))

results = []


def ok(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<60} {detail}", flush=True)
    return bool(cond)


def eq(name, actual, expected):
    good = actual == expected
    results.append((good, name, actual))
    print(f"{'OK  ' if good else 'FAIL'} {name:<60} {actual!r} (期望 {expected!r})",
          flush=True)
    return good


def dec(s):
    """解码，返回 (ok, 编码回的字面量, warning)"""
    r = str(L.eval("JDEC")(s))
    if r.startswith("!ERR "):
        return False, r[5:], ""
    body = r[4:]
    if " || " in body:
        v, w = body.split(" || ", 1)
        return True, v, (None if w == "nil" else w)
    return True, body, ""


def enc(v):
    """把 Python 值当 Lua 值编码（lupa 负责类型转换）"""
    return str(L.eval("JENC")(v))


def enc_lua(expr):
    """按 Lua 表达式编码，例如 enc_lua("{}") / enc_lua("json.array({})")"""
    return str(L.eval("json.encode(%s)" % expr))


def lua_expr(expr):
    return L.eval(expr)


def jset(name, src):
    """把一段 JSON 解出来存到 Lua 全局名 name 上。

    ★ 必须用 `select(2, ...)`：`json.decode` 返回 (ok, value)，
      写成 `local ok, t = json.decode(s)` 才对；而 `(json.decode(s))` 这种
      加括号的写法会把多返回值**截成第一个** —— 于是拿到的是布尔 true，
      索引它自然报 "attempt to index a boolean value"，非常容易看错方向。
    用 `[==[ ]==]` 长括号包住，免得 JSON 里的引号跟 Lua 字符串打架。
    """
    assert "]==]" not in src, "测试数据里不该出现 ]==]"
    L.execute("_G.%s = select(2, json.decode([==[%s]==]))" % (name, src))


def lstr(expr):
    """按 Lua 的 tostring 语义求值（nil 会得到 "nil" 而不是 Python 的 None）"""
    return str(L.eval("tostring(%s)" % expr))


print("=" * 92)
print("A. 基本类型")
print("=" * 92)
for src, want in [
    ("null", "null"), ("true", "true"), ("false", "false"),
    ("0", "0"), ("-7", "-7"), ("42", "42"),
    ('"hi"', '"hi"'), ("[]", "[]"), ("{}", "{}"),
    ('{"a":1}', '{"a":1}'), ("[1,2,3]", "[1,2,3]"),
    ('{"a":{"b":[1,2,3]}}', '{"a":{"b":[1,2,3]}}'),
    ("[1,null,3]", "[1,null,3]"),          # ★ 数组里的 null 必须保住
    ("[[],[],{}]", "[[],[],{}]"),
]:
    good, body, _ = dec(src)
    ok(f"A  解码+编码 {src}", good and body == want, body)

ok("A  ★ 顶层 null -> 哨兵 M.NULL（不是 nil，也不是失败）",
   bool(lua_expr('json.is_null(select(2, json.decode("null")))')), "")
ok("A  区分「解析失败」和「结果就是 null」—— ok 仍为 true",
   bool(lua_expr('select(1, json.decode("null"))')), "")
eq("A  decode_or_nil 把哨兵换成 nil",
   str(lua_expr('tostring(json.decode_or_nil("null"))')), "nil")
jset("OBJNULL", '{"manga":null}')
eq("A  ★ 对象字段的 null 是 nil（这样 if not t.data.manga then 才成立）",
   lstr("_G.OBJNULL.manga"), "nil")

print()
print("=" * 92)
print("B. 字符串转义 / Unicode / 代理对")
print("=" * 92)
def jd(x):
    """Python 值 -> JSON 文本，但**不要**把非 ASCII 转成 \\uXXXX。

    ★ 默认的 `json.dumps(ensure_ascii=True)` 会把中文写成 `\\u4e2d\\u6587`，
      拿它跟 Lua 的输出比是在比两件不同的事：我们的编码器
      **故意直通 UTF-8**（省字节、而且服务端本来就收 UTF-8），
      所以比较基准也必须用 ensure_ascii=False。
    """
    return json.dumps(x, ensure_ascii=False)


ok("B1 \\\" 转义", dec(r'"a\"b"')[1] == jd('a"b'))
ok("B2 \\\\ 转义", dec(r'"a\\b"')[1] == jd("a\\b"))
ok("B3 \\n 换行", dec(r'"line1\nline2"')[1] == jd("line1\nline2"))
ok("B4 \\uXXXX -> UTF-8 中文", dec(r'"\u4e2d\u6587"')[1] == jd("中文"))

good, body, _ = dec(r'"\ud83d\ude00"')
ok("B5 ★ 代理对 -> 4 字节 UTF-8（emoji）",
   good and json.loads(body) == "\U0001f600", body)
ok("B5b 代理对确实是 4 个字节而不是 2 个（合成对了，不是两个孤立码元）",
   good and len(json.loads(body).encode("utf-8")) == 4, body)
ok("B6 \\t", dec(r'"tab\there"')[1] == jd("tab\there"))
good, body, _ = dec(r'"\u0000ok"')
ok("B7 \\u0000（NUL）不炸", good and "\x00" in json.loads(body), repr(body))

eq("B8 编码时换行被转义", enc("a\nb"), '"a\\nb"')
eq("B9 编码时引号被转义", enc('say "hi"'), '"say \\"hi\\""')
eq("B10 编码时反斜杠被转义", enc("a\\b"), '"a\\\\b"')
eq("B11 编码时控制字符走 \\u00XX",
   str(lua_expr("json.encode(string.char(7))")), '"\\u0007"')
eq("B12 编码时中文原样输出（UTF-8 直通，不转 \\u）", enc("中文"), '"中文"')
eq("B13 ★ \x7f(DEL) 也是控制字符，必须转义",
   str(lua_expr("json.encode(string.char(127))")), '"\\u007f"')

print()
print("=" * 92)
print("C. 宽容性（服务端偶尔不老实，不该因此整个打不开）")
print("=" * 92)
ok("C1 数组尾逗号", dec("[1,2,3,]")[1] == "[1,2,3]")
ok("C2 对象尾逗号", dec('{"a":1,}')[1] == '{"a":1}')
ok("C3 裸键名", dec("{a:1}")[1] == '{"a":1}')
ok("C4 单引号字符串", dec("'single'")[1] == '"single"')

good, body, warn = dec('{"a":1}\nExtra log line from server')
ok("C5 ★ JSON 后面多吐了东西 -> 仍然解析成功（只是给 warning）", good, body)
ok("C5b 而且 warning 说明了原因", warn is not None and "多余" in warn, repr(warn))

good, body, _ = dec("  \n\t {\"a\":1}  \n ")
ok("C6 前后空白", good and body == '{"a":1}', body)
good, body, _ = dec("NaN")
ok("C7 非标准 NaN 不炸（当 null）", good, body)
good, body, _ = dec("null   \n  ")
ok("C8 顶层 null 后面带空白", good and body == "null", body)

print()
print("=" * 92)
print("★ D. 真的坏了就必须失败，而且要说清在哪 —— 否则没法定位")
print("=" * 92)
for src, why, want_pos in [
    ('{"a":1', "对象没收尾", True),
    ('[1,2', "数组没收尾", True),
    ('"abc', "字符串没收尾", True),
    ('{"a"}', "键后面少 :", True),
    ('{"a":1 "b":2}', "对象里少 ,", True),
    ('[1 2]', "数组里少 ,", True),
    ('{"a":}', "值是空的", True),
    ('tru', "关键字不认识", True),
    ('', "空内容", False),
    ('   ', "只有空白", False),
]:
    good, msg, _ = dec(src)
    has_pos = "字节" in msg
    ok(f"D  必须失败：{why:<14} {src!r}",
       (not good) and msg and (has_pos == want_pos) and len(msg) > 4, msg)

good, msg, _ = dec('{"aaa":1,\n"bbb":xxx}')
ok("D★ 错误信息里带**位置**（第几字节），便于定位",
   (not good) and "第 " in msg and "字节" in msg, msg)
ok("D★ 错误信息里带**原因**（不是光一句「解析失败」）",
   (not good) and len(msg) > 12, msg)

print()
print("=" * 92)
print("E. 深度上限（畸形/截断响应不该把栈打爆）")
print("=" * 92)
good, _, _ = dec("[" * 150 + "1" + "]" * 150)
ok("E1 150 层（< 上限 200）能解析", good)
good, msg, _ = dec("[" * 400 + "1" + "]" * 400)
ok("E2 400 层被拦下（不是栈溢出崩溃，而是干净地报错）",
   (not good) and "嵌套" in msg, msg)
good, _, _ = dec('{"a":' * 100 + "1" + "}" * 100)
ok("E3 对象深嵌套也走得通", good)

print()
print("=" * 92)
print("F. 编码（数字类型是 5.1 / 5.3 行为差异最大的地方）")
print("=" * 92)
eq("F1 整数不带小数点", enc(1.0), "1")
eq("F2 负整数", enc(-42), "-42")
eq("F3 大整数（manga id 这种）", enc(123456789), "123456789")
eq("F4 小数保留", enc(0.5), "0.5")
eq("F5 ★ 带小数的值不会走 %d（5.3+ 会直接报错、5.1 会静默截断）",
   enc(3.5), "3.5")
eq("F6 空表默认是对象 {}", enc_lua("{}"), "{}")
eq("F7 ★ 空数组必须用 json.array 显式声明",
   enc_lua("json.array({})"), "[]")
eq("F8 非空连续表自动当数组", enc_lua("{1,2,3}"), "[1,2,3]")
eq("F9 有洞的表当对象（避免悄悄地错位）",
   enc_lua('{[1]="a",[3]="c"}'), '{"1":"a","3":"c"}')
eq("F10 键排序稳定（同一份数据每次输出一致，便于 diff）",
   enc_lua("{b=1,a=2,c=3}"), '{"a":2,"b":1,"c":3}')
eq("F11 nil 值 -> null", enc(None), "null")
eq("F12 true / false", enc(True) + enc(False), "truefalse")
eq("F13 NaN -> null（不写 NaN，那不是合法 JSON）",
   str(lua_expr("json.encode(0/0)")), "null")
eq("F14 无穷 -> null", str(lua_expr("json.encode(1/0)")), "null")
eq("F15 对象里的 nil 字段被跳过（Lua 语义如此）",
   enc_lua('{a=1,b=nil}'), '{"a":1}')
eq("F16 数字键 -> 字符串键", enc_lua('{[7]="x"}'), '{"7":"x"}')
eq("F17 ★ 2^53 边界上的整数不丢精度",
   enc(9007199254740992), "9007199254740992")
eq("F18 略小于 2^53 的整数也精确", enc(9007199254740991), "9007199254740991")
eq("F19 超过 2^53 时退化成科学计数法（而不是写出错值）",
   str(lua_expr("json.encode(1e300)")), "1e+300")

cyc = str(lua_expr("(function() local t={} t.self=t return json.encode(t) end)()"))
ok("F20 ★ 循环引用不挂死（写成 null）", cyc == '{"self":null}', cyc)

pretty = str(lua_expr("json.encode_pretty({a=1})"))
ok("F21 encode_pretty 有换行和缩进", "\n" in pretty and "  " in pretty, repr(pretty))

eq("F22 函数/userdata 字段写 null，不报错",
   str(lua_expr('json.encode({f=print})')), '{"f":null}')

print()
print("=" * 92)
print("★ G. 与 Python json 随机对拍（裁判是标准库，不是我）")
print("=" * 92)


def rand_value(depth=0):
    kinds = ["int", "float", "str", "bool"]
    if depth < 3:                 # ★ 必须有深度上限，否则递归爆栈
        kinds += ["list", "dict", "list", "dict"]
    k = random.choice(kinds)
    if k == "int":
        return random.choice([0, 1, -1, 42, -999, 123456789, 2 ** 40, 2 ** 53])
    if k == "float":
        return random.choice([0.5, -1.25, 3.14159, 1e-7, 2.5e10, -0.125, 1.0])
    if k == "str":
        alphabet = list("abcXYZ019 _-") + ['"', "\\", "\n", "\t", "中", "\U0001f600", "é"]
        return "".join(random.choice(alphabet) for _ in range(random.randint(0, 12)))
    if k == "bool":
        return random.choice([True, False])
    if k == "list":
        items = []
        for _ in range(random.randint(0, 5)):
            # 数组里允许 null —— 哨兵机制就是为它准备的
            items.append(None if random.random() < 0.15 else rand_value(depth + 1))
        return items
    # ★ 对象里故意**不放** None：Lua 里 `{a=nil}` 等于字段不存在，
    #   这是刻意选择的语义（见 json.lua 文件头），单独在 G5 里断言。
    return {("k%d" % i) + random.choice(["", "_x", "中"]): rand_value(depth + 1)
            for i in range(random.randint(0, 5))}


def close(a, b, tol=1e-9):
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol * max(1.0, abs(a), abs(b))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(close(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(close(a[k], b[k], tol) for k in a)
    return a == b


random.seed(20260920)
cases = [rand_value() for _ in range(400)]
# 再补几条真实形状（阶段二真正要吃的东西）
cases += [
    {"data": {"mangas": {"nodes": [{"id": 1, "title": "某漫画",
                                     "thumbnailUrl": "/api/v1/manga/1/thumbnail"}],
                          "totalCount": 1}}},
    {"errors": [{"message": 'Cannot query field "foo" on type "Query".',
                 "locations": [{"line": 1, "column": 3}]}]},
    {"data": {"fetchChapterPages": {"chapter": {"id": 7, "pageCount": 3},
                                     "pages": ["/api/v1/manga/1/chapter/7/page/0",
                                               "/api/v1/manga/1/chapter/7/page/1",
                                               "/api/v1/manga/1/chapter/7/page/2"]}}},
    {"data": {"aboutServer": {"name": "Suwayomi", "version": "v2.0.1723"}}},
    {"data": {"manga": {"id": 1, "title": "x", "chapters": {"nodes": []}}}},
]

# ★ 少数**刻意不对称**的样本：往返之后会变样，而且这是设计如此。
#   放在这里单独断言"它变成了什么"，比把它从测试里删掉诚实得多 ——
#   删掉的话，以后有人改坏了这里，测试是发现不了的。
KNOWN_ASYMMETRIC = [
    # 对象字段的 null 在 Lua 里就是"字段不存在"，所以回写时这个键会消失。
    # 这是为了让 `if not resp.data.manga then` 能正常工作（见 json.lua 文件头）。
    ({"data": {"manga": None}}, {"data": {}}),
]

src_path = os.path.join(TMP, "cases.jsonl")
out_path = os.path.join(TMP, "out.jsonl")
with open(src_path, "w", encoding="utf-8", newline="") as f:
    for c in cases:
        f.write(json.dumps(c, ensure_ascii=random.random() < 0.5) + "\n")

# 让 Lua 直接读文件，避免 Python->Lua 传字符串时的编码歧义（真机也是走文件）
script = os.path.join(TMP, "roundtrip.lua")
with open(script, "w", encoding="utf-8") as f:
    f.write(
        'local json = require("json")\n'
        'local fi = assert(io.open([[__SRC__]], "r"))\n'
        'local fo = assert(io.open([[__OUT__]], "w"))\n'
        'local n, bad = 0, 0\n'
        'for line in fi:lines() do\n'
        '  if #line > 0 then\n'
        '    local ok, v = json.decode(line)\n'
        '    if not ok then\n'
        '      fo:write("!ERR ", tostring(v), "\\n"); bad = bad + 1\n'
        '    else\n'
        '      fo:write(json.encode(v), "\\n")\n'
        '    end\n'
        '    n = n + 1\n'
        '  end\n'
        'end\n'
        'fi:close(); fo:close()\n'
        '_G.RT_N, _G.RT_BAD = n, bad\n'
        .replace("__SRC__", src_path.replace("\\", "/"))
        .replace("__OUT__", out_path.replace("\\", "/")))
L.execute("assert(loadfile([[%s]]))()" % script.replace("\\", "/"))

n = int(L.eval("_G.RT_N"))
bad = int(L.eval("_G.RT_BAD"))
ok(f"G1 全部 {len(cases)} 条都被解析（无一条报错）",
   n == len(cases) and bad == 0, f"n={n} bad={bad}")

with open(out_path, "r", encoding="utf-8") as f:
    outs = [ln for ln in f.read().split("\n") if ln]

assert len(outs) == len(cases), (len(outs), len(cases))
mismatches = []
for i, (src_obj, out_line) in enumerate(zip(cases, outs)):
    if out_line.startswith("!ERR"):
        mismatches.append((i, "Lua 解码失败", src_obj, out_line))
        continue
    try:
        back = json.loads(out_line)
    except Exception as e:                       # noqa: BLE001
        mismatches.append((i, "Lua 编出来的不是合法 JSON", src_obj, out_line[:80], e))
        continue
    if not close(src_obj, back):
        mismatches.append((i, "往返不一致", src_obj, back))

ok(f"G2 ★ {len(cases)} 条随机数据 Lua 编出来的都是合法 JSON"
   "（否则服务端会因为非法 JSON 拒收）",
   len(mismatches) == 0, str(mismatches[:3]))
ok("G3 ★ 往返语义一致（Python json -> Lua -> Python json）",
   len(mismatches) == 0, f"不一致 {len(mismatches)} 条")

# G4：刻意不对称的那几条，必须**正好**变成我们预期的样子
for i, (src_obj, want) in enumerate(KNOWN_ASYMMETRIC):
    good_p, body_p, _ = dec(json.dumps(src_obj, ensure_ascii=False))
    got = json.loads(body_p) if good_p else f"<解析失败 {body_p}>"
    eq(f"G4.{i + 1} ★ 刻意不对称样本往返后变成预期形状", got, want)

# G5：把「对象里的 null -> nil -> 字段消失」这条**刻意**的语义钉住，
#     免得以后有人"顺手修好"它，反而破坏 if not t.field 这种写法。
eq("G5 ★ 对象里的 null 会变成「字段不存在」（刻意语义，别乱改）",
   dec('{"a":null,"b":1}')[1], '{"b":1}')
eq("G5b 数组里的 null 必须原样保留（对比上面那条）",
   dec("[null,1,null]")[1], "[null,1,null]")

print()
print("=" * 92)
print("H. 真实 Suwayomi 响应形状")
print("=" * 92)
LIB = ('{"data":{"mangas":{"totalCount":2,"nodes":['
       '{"id":1,"title":"漫画A","unreadCount":3},'
       '{"id":2,"title":"漫画B","unreadCount":0}]}}}')
jset("LIB", LIB)
eq("H1 库列表：取节点数", lstr("#_G.LIB.data.mangas.nodes"), "2")
eq("H2 库列表：取标题（中文要能过）", lstr("_G.LIB.data.mangas.nodes[1].title"), "漫画A")
eq("H3 库列表：totalCount", lstr("_G.LIB.data.mangas.totalCount"), "2")
eq("H3b 库列表：第二部的 unreadCount 是 0（0 不能被当成「假」）",
   lstr("_G.LIB.data.mangas.nodes[2].unreadCount"), "0")

ERR = '{"errors":[{"message":"Cannot query field \\"foo\\" on type \\"Query\\"."}]}'
jset("ERR", ERR)
eq("H4 ★ GraphQL 错误能被读出原文（这是最重要的诊断信息）",
   lstr("_G.ERR.errors[1].message"),
   'Cannot query field "foo" on type "Query".')

PAGES = ('{"data":{"fetchChapterPages":{"chapter":{"id":7,"pageCount":3},'
         '"pages":["/api/v1/manga/1/chapter/7/page/0",'
         '"/api/v1/manga/1/chapter/7/page/1",'
         '"/api/v1/manga/1/chapter/7/page/2"]}}}')
jset("PAGES", PAGES)
eq("H5 章节页列表：页数", lstr("#_G.PAGES.data.fetchChapterPages.pages"), "3")
eq("H6 章节页列表：第一页路径",
   lstr("_G.PAGES.data.fetchChapterPages.pages[1]"),
   "/api/v1/manga/1/chapter/7/page/0")

jset("NULLM", '{"data":{"manga":null}}')
eq("H7 data.manga 为 null -> 就是 nil（能自然判「没找到」）",
   lstr("_G.NULLM.data.manga"), "nil")
jset("CN", '{"c":{"chapterNumber":12.5}}')
eq("H8 chapterNumber 是小数（可能是 12.5 这种）",
   lstr("_G.CN.c.chapterNumber"), "12.5")
jset("BIG", '{"c":{"id":9007199254740992}}')
eq("H9 大 id 往返不丢精度", str(lua_expr("json.encode(_G.BIG.c.id)")),
   "9007199254740992")
jset("ABOUT", '{"data":{"aboutServer":{"name":"Suwayomi","version":"v2.0.1723"}}}')
eq("H10 版本号能被读出来（晚上实机就拿它判断 schema 差异）",
   lstr("_G.ABOUT.data.aboutServer.version"), "v2.0.1723")

print()
print("=" * 92)
failures = [r for r in results if not r[0]]
shutil.rmtree(TMP, ignore_errors=True)
if failures:
    print(f"失败 {len(failures)} 项：")
    for _, name, detail in failures:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
