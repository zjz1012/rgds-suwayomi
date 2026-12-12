#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 api.lua —— Suwayomi GraphQL 客户端。

这个模块的**全部意义**在于"不赌 schema"：我们没有实机确认过字段名，
所以每条查询都是一条变体阶梯，第一条能用的胜出，命中记录写回卡上。
因此这里测的重点不是"某个字段能不能读到"，而是：

  * 阶梯**真的会往下走**（第一条失败 → 第二条命中，且记录下来是哪条）
  * "HTTP 200 但 GraphQL errors" 被当成**失败**（GraphQL 的老陷阱）
  * "响应结构不认识" 和 "业务上是空库" 被**分开**对待
    （空库是合法的 0 条；结构不认识必须换变体 —— 混在一起会把空库判成错）
  * 要登录（401/403）时**立刻停**，不要白试剩下七条变体
  * 库列表的变体**书架优先、目录垫底**，而且"这次读的是书架还是目录"必须能被报告出来
    （2026-09-20 实机：降级到目录是**静默**的 —— 界面写「漫画库（14504 本）」，
      而书架只有 26 本，从界面上完全看不出来）
  * 登录的多候选端点 / Basic 兜底 / 无需登录时**不写缓存**
  * 会话缓存命中/换服务端/过期

夹具用**可控时钟 + 可控环境变量 + 假 net**，
假 net 的默认行为是"没有规则匹配就明确失败" —— 绝不允许静默成功。
"""
import json
import os
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")


def lua_path(*parts):
    return os.path.join(APP, *parts).replace("\\", "/")


TMP = tempfile.mkdtemp(prefix="rgds_api_")
TMPF = TMP.replace("\\", "/")
os.makedirs(os.path.join(TMP, "logs"), exist_ok=True)
os.makedirs(os.path.join(TMP, "cache"), exist_ok=True)

L = lupa.LuaRuntime(unpack_returned_tuples=True)

L.execute(r"""
package.preload["json"]  = assert(loadfile("__JSON__"))
package.preload["net"]   = assert(loadfile("__NET__"))
package.preload["store"] = assert(loadfile("__STORE__"))
package.preload["api"]   = assert(loadfile("__API__"))

require("store")
local API = require("api")
local realnet = require("net")

-- ★ 必须挂到 _G：夹具里的 `local API` 在 L.eval 那边是看不见的，
--   断言会全部报 "attempt to index a nil value (global 'API')"。
_G.API = API

-- ---------------------------------------------------------------------------
-- 可控时钟（会话 TTL 边界靠它）
-- ---------------------------------------------------------------------------
_G.NOWT = 1789870000
local real_time = os.time
os.time = function(t) if t then return real_time(t) end return _G.NOWT end

-- ---------------------------------------------------------------------------
-- 可控环境变量（store 的 root / 凭据 / 地址都走 os.getenv）
-- ---------------------------------------------------------------------------
_G.ENV = { RGDS_TT_ROOT = "__TMP__" }
os.getenv = function(k)
  local v = _G.ENV[k]
  if v == nil then return nil end
  return v
end

-- ---------------------------------------------------------------------------
-- 假 net：record + rule dispatch
-- ---------------------------------------------------------------------------
_G.CALLS = {}
_G.RULES = {}

-- json 也给测试脚本用（api.lua 里是局部的，这里要 M.NULL 之类的常量）
_G.json = require("json")

_G.DISPATCH = function(req)
  for i = 1, #_G.RULES do
    local r = _G.RULES[i]
    if r.match(req) then return r.reply(req) end
  end
  -- ★ 没有规则匹配就**明确失败**。
  --   如果这里悄悄返回一个成功/空响应，测试会一片绿而什么都没验证到。
  --
  -- ★★ 但**不能**把它做成"传输层失败"（ok=false + status=nil）。因为生产代码
  --    对传输层失败是**早停**的（换一条查询串不可能变好，见 _try_variants），
  --    于是"某条变体忘了写规则"会被读成"整条阶梯到此为止"，
  --    把本该"继续往下退"的用例整片带崩 —— G10 就是这么被顶出来的。
  --    这里回 HTTP 200 + GraphQL errors：照样响亮（原文会进 variant_errors），
  --    但走的是"schema 层失败"那条路，阶梯会继续往下走。
  --    （真要模拟传输层失败请用 _G.REPLY_FAIL —— 那是显式且有意为之的。）
  return true, 200,
    '{"errors":[{"message":"TEST-NO-RULE ' .. tostring(req.kind) .. ' ' ..
      tostring(req.url) .. '"}]}',
    nil, {}
end

_G.FAKE_NET = {
  header = realnet.header,          -- 大小写不敏感那个，直接复用真实现
  post_json = function(url, body, timeout, headers)
    _G.CALLS[#_G.CALLS + 1] = { kind = "json", url = url, body = body,
                                timeout = timeout, headers = headers }
    return _G.DISPATCH(_G.CALLS[#_G.CALLS])
  end,
  post_form = function(url, form, timeout, headers)
    _G.CALLS[#_G.CALLS + 1] = { kind = "form", url = url, body = form,
                                timeout = timeout, headers = headers }
    return _G.DISPATCH(_G.CALLS[#_G.CALLS])
  end,
}

API.set_net(_G.FAKE_NET)

-- ---------------------------------------------------------------------------
-- 测试小工具
-- ---------------------------------------------------------------------------
function _G.RESET()
  _G.CALLS = {}
  _G.RULES = {}
end

function _G.RULE(name, matchfn, replyfn)
  _G.RULES[#_G.RULES + 1] = { name = name, match = matchfn, reply = replyfn }
end

--- 把请求体解成 payload（必须是合法 JSON 且有 query 字段）
--  ★★★ 这是本文件里最关键的一个细节，第一版就栽在这儿：
--    GraphQL 的查询文本是**塞在 JSON 字符串里**发出去的，
--    所以查询里的双引号在 body 里是 `\"`（带反斜杠）。
--    拿原始 body 去 find `__type(name: "Query")` **永远不命中** ——
--    而那会表现为"变体没命中"，看起来像阶梯写错了，方向完全错。
--    正确做法是先把 body 解码，再在**解码后的 query 文本**上匹配。
function _G.PAYLOAD(req)
  if req.kind ~= "json" or req.body == nil then return nil end
  local ok, payload = pcall(function() return select(2, _G.json.decode(req.body)) end)
  if not ok or type(payload) ~= "table" then return nil end
  if type(payload.query) ~= "string" then return nil end
  return payload
end

--- 匹配"解码后的查询文本里含这段"
function _G.MATCH_Q(sub)
  return function(req)
    local payload = _G.PAYLOAD(req)
    if not payload then return false end
    return payload.query:find(sub, 1, true) ~= nil
  end
end

--- 匹配"解码后的查询文本里含这几段里任意一段"
--  ★ 需要它是因为子串匹配太容易吃过头：
--    `q("chapters")` 会把 `manga(id){chapters}` 这种内嵌变体也吃掉，
--    于是"退到内嵌取章节"这条阶梯永远走不到，测试还会假通过。
function _G.MATCH_SUBS(subs)
  return function(req)
    local payload = _G.PAYLOAD(req)
    if not payload then return false end
    for i = 1, #subs do
      if payload.query:find(subs[i], 1, true) ~= nil then return true end
    end
    return false
  end
end

function _G.MATCH_PATH(p)
  return function(req)
    return req.url ~= nil and req.url:find(p, 1, true) ~= nil
  end
end

function _G.MATCH_KIND(k)
  return function(req) return req.kind == k end
end

--- 组合子：matcher 是**函数**，直接拼字符串接不起来（第一版就栽在这儿：
--- `path("/login") + ' and ...'` 得到的是把函数 repr 和文本粘起来的废串）。
function _G.AND(a, b)
  return function(req) return a(req) and b(req) end
end

function _G.NOT(f)
  return function(req) return not f(req) end
end

function _G.NOAUTH(req)
  return req.headers == nil or req.headers.Authorization == nil
end

function _G.HASAUTH(req)
  return req.headers ~= nil and req.headers.Authorization ~= nil
end

--- 精确匹配"URL 尾部的路径"（`/login` 不该匹配到 `/api/login`）
function _G.MATCH_EXACT_PATH(p)
  return function(req)
    if req.url == nil then return false end
    local tail = req.url:match("^https?://[^/]*(.*)$") or req.url
    return tail == p
  end
end

function _G.REPLY(status, body, hdrs)
  return function() return true, status, body, nil, hdrs end
end

--- GraphQL 老陷阱：HTTP 200，但 errors 非空 → 整条查询作废
function _G.REPLY_GQL_ERRORS(msg)
  return function()
    return true, 200, '{"errors":[{"message":"' .. msg .. '"}]}', nil, {}
  end
end

function _G.REPLY_FAIL(err, status)
  return function() return false, status, "", err, nil end
end

--- "第一次 0 页、之后有页" —— 模拟服务端后台还在抓取
--  ★ 用闭包计数而不是全局标志：全局标志要记得在每个用例前清，
--    漏清一次就会变成一条永远走另一分支的假测试。
function _G.REPLY_PAGES_AFTER_FIRST(first_body, later_body)
  local n = 0
  return function()
    n = n + 1
    if n == 1 then return true, 200, first_body, nil, {} end
    return true, 200, later_body, nil, {}
  end
end

--- 造一个客户端（默认带好地址与日志收集）
_G.LINES = {}
function _G.NEWC(base, timeout)
  _G.LINES = {}
  return API.new{ base = base or "http://h:4567", timeout = timeout or 2,
                  log = function(l) _G.LINES[#_G.LINES + 1] = l end }
end

--- 让库列表的变体阶梯测试不受内省影响（这是**缓存**，不是行为）
function _G.PRESET_SCHEMA(c, ignore_mangas)
  c._root_types = { query = "Query", mutation = "Mutation" }
  if ignore_mangas then
    c._query_fields = { sources = true }
  else
    c._query_fields = { mangas = true, manga = true, chapters = true, chapter = true }
  end
  return c
end

function _G.STRV(x)
  if x == nil then return "<nil>" end
  return tostring(x)
end

function _G.NCALLS() return #_G.CALLS end
function _G.CBODY(i)
  local c = _G.CALLS[i]
  if not c then return "<无此调用>" end
  return tostring(c.body)
end
function _G.CURL(i)
  local c = _G.CALLS[i]
  if not c then return "<无此调用>" end
  return tostring(c.url)
end
function _G.CHDR(i, n)
  local c = _G.CALLS[i]
  if not c or not c.headers then return "<无>" end
  return _G.STRV(c.headers[n])
end
""".replace("__JSON__", lua_path("json.lua"))
   .replace("__NET__", lua_path("net.lua"))
   .replace("__STORE__", lua_path("store.lua"))
   .replace("__API__", lua_path("api.lua"))
   .replace("__TMP__", TMPF))

results = []


def ok(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<66} {detail}", flush=True)
    return bool(cond)


def eq(name, actual, expected):
    good = actual == expected
    results.append((good, name, actual))
    print(f"{'OK  ' if good else 'FAIL'} {name:<66} {actual!r} (期望 {expected!r})",
          flush=True)
    return good


def run(code):
    L.execute(code)


def s(expr):
    """求值并带回可 None 的字符串（Lua nil -> Python None 会让断言很难写）"""
    return str(L.eval("_G.STRV(%s)" % expr))


def val(expr):
    return L.eval(expr)


def deepv(expr, default=None):
    """安全求值：字段路径不存在时返回 default，而不是抛异常。

    ★ 为什么需要它：`_G.C.variant_hits.chapters.index` 在"没命中"时
      会报 "attempt to index a nil value" —— 那是个 LuaError，
      会把**整个套件中断**，后面的用例一条都跑不到，
      于是"一处失败"看起来像"到处失败"。查阶梯的事情，
      最需要的恰恰是看到后面还有哪些断言过了。
    """
    try:
        return L.eval(expr)
    except Exception:
        return default


def body_of(i):
    """第 i 次 HTTP 调用的请求体"""
    return str(L.eval("_G.CBODY(%d)" % i))


def call_of(i):
    """第 i 次 HTTP 调用记录（Python dict）"""
    t = L.eval("_G.CALLS[%d]" % i)
    if t is None:
        return None
    return {k: t[k] for k in t.keys()}


def payload_of(i):
    """第 i 次 HTTP 调用体的 JSON 解析结果"""
    try:
        return json.loads(body_of(i))
    except Exception:
        return None


def reset():
    run("_G.RESET()")


def newc(base="http://h:4567", timeout=2):
    run(f"_G.C = _G.NEWC({base!r}, {timeout})")
    return "_G.C"


def rule(name, match_lua, reply_lua):
    run(f"_G.RULE({name!r}, {match_lua}, {reply_lua})")


def q(sub):
    """按查询文本片段匹配"""
    return '_G.MATCH_Q([==[%s]==])' % sub


def subs(*fragments):
    """按"含任意一段"匹配（子串匹配太容易吃过头时用）"""
    return '_G.MATCH_SUBS({ %s })' % ", ".join(
        "[==[%s]==]" % f for f in fragments)


def path(p):
    return '_G.MATCH_PATH([==[%s]==])' % p


def reply(status, body, hdrs="{}"):
    return '_G.REPLY(%d, [==[%s]==], %s)' % (status, body, hdrs)


def lua_tbl(d):
    """Python dict -> Lua 表字面量。

    ★ 不能直接塞 JSON：`{"Set-Cookie":"x"}` 在 Lua 里是语法错
      （Lua 的表字面量只认 `["Set-Cookie"] = "x"` 这种写法），
      而且报错是 `'}' expected near ':'` —— 看着像别的地方坏了。
    """
    if not d:
        return "{}"
    items = []
    for k, v in d.items():
        items.append("[%s] = %s" % (json.dumps(k, ensure_ascii=False),
                                    json.dumps(v, ensure_ascii=False)))
    return "{" + ", ".join(items) + "}"


def reply_h(status, body, headers_dict):
    return reply(status, body, lua_tbl(headers_dict))


def reply_json_obj(status, obj, hdrs=None):
    """把 Python 对象序列化成 GraphQL 响应体"""
    return reply(status, json.dumps(obj, ensure_ascii=False),
                 json.dumps(hdrs or {}, ensure_ascii=False))


def gql_ok(data):
    return {"data": data}


def gql_err(msg):
    return {"errors": [{"message": msg}]}


print()
print("=" * 88)
print("场景 A：base64 / url_encode / form_encode —— 纯算术实现，不能碰位运算")
print("=" * 88)

# base64 用 Python 的 base64 当裁判
import base64 as _b64

for raw in ("", "a", "ab", "abc", "abcd", "admin:hunter2",
            "中文用户:密码&带特殊字符", "a" * 31):
    want = _b64.b64encode(raw.encode("utf-8")).decode("ascii")
    got = s(f"API.base64([==[{raw}]==])")
    eq(f"A1 base64({raw[:14]!r}...) 与 Python 一致", got, want)

eq("A2 base64 的填充符位置正确（长度不是 3 的倍数时补 =）",
   s("API.base64('abcde')"), _b64.b64encode(b"abcde").decode())

# url_encode：Python 的 quote 用的是同一个 unreserved 集合
from urllib.parse import quote as _quote

for raw in ("", "admin", "a b", "a&b=c", "p@ss:word/!", "中文"):
    want = _quote(raw, safe="-._~")
    got = s(f"API.url_encode([==[{raw}]==])")
    eq(f"A3 url_encode({raw[:12]!r}) 转义正确", got, want)

eq("A4 ★ 用户名里的 @ 会被转义（不转义在某些服务端上直接把表单切错）",
   s(r"API.url_encode('a@b.com')"), "a%40b.com")
eq("A5 ★ 密码里的 & 会被转义（不转义会把表单拆成两个字段）",
   s(r"API.url_encode('x&y=1')"), "x%26y%3D1")
eq("A6 form_encode 拼表单",
   s(r"API.form_encode({ {'user','admin'}, {'password','a&b'} })"),
   "user=admin&password=a%26b")

print()
print("=" * 88)
print("场景 B：list_of / pages_of —— 三种返回形态的归一")
print("=" * 88)

B_CASES = [
    # (说明, Lua 表达式, 期望列表长度 或 -1 表示 nil)
    ("nodes 形态（Relay）",
     "API.list_of({ totalCount = 3, nodes = { {id=1}, {id=2}, {id=3} } })", 3),
    ("edges 形态",
     "API.list_of({ edges = { {node={id=1}}, {node={id=2}} } })", 2),
    ("直接数组（早期形态）",
     "API.list_of({ {id=1}, {id=2} })", 2),
    ("★ 空 nodes 数组 = 合法的 0 条（不是失败）",
     "API.list_of({ totalCount = 0, nodes = {} })", 0),
    ("★ 空直接数组 = 认不出来（返回 nil，让上层换变体）",
     "API.list_of({})", -1),
    ("不是表 -> nil", "API.list_of(nil)", -1),
    ("字符串 -> nil", "API.list_of('nope')", -1),
    ("nodes 不是表 -> nil", "API.list_of({ nodes = 5 })", -1),
]

for name, expr, want in B_CASES:
    run(f"_G.BX = {{ {expr} }}")
    n = val("_G.BX[1] == nil and -1 or #_G.BX[1]")
    eq(f"B {name}", n, want)

eq("B9 list_of 带回 totalCount",
   val("select(2, API.list_of({ totalCount = 42, nodes = {} }))"), 42)
eq("B10 edges 形态也能带回 totalCount",
   val("select(2, API.list_of({ totalCount = 7, edges = {} }))"), 7)

P_CASES = [
    ("payload 直接是 pages 数组", "{ 'u0', 'u1' }", 2),
    ("{ pages = {...} }", "{ pages = { 'u0', 'u1', 'u2' } }", 3),
    ("{ chapter = { pages = {...} } }", "{ chapter = { pages = { 'a' } } }", 1),
    ("认不出来 -> nil", "{ nope = 1 }", -1),
]
for name, expr, want in P_CASES:
    run(f"_G.PX = {{ API.pages_of({expr}) }}")
    n = val("_G.PX[1] == nil and -1 or #_G.PX[1]")
    eq(f"B11 pages_of {name}", n, want)

# string_list：过滤掉 null 哨兵 / 空串 / 非字符串
run("_G.SL = API.string_list({ 'a', '', json.NULL, 5, 'b' })")
eq("B12 ★ string_list 把 null 哨兵/空串/非字符串滤掉（护着后面的解码）",
   val("#_G.SL"), 2)
eq("B13 string_list 保序", s("_G.SL[1] .. _G.SL[2]"), "ab")

print()
print("=" * 88)
print("场景 C：graphql 的请求形状与失败判定")
print("=" * 88)

reset()
rule("root_types", q("{ __schema { queryType { name }"), reply(200, '{"data":{}}'))
newc()
run("_G.GOK, _G.GD, _G.GE, _G.GM = _G.C:graphql('{ ping }')")
eq("C1 POST 到 /api/graphql（不是根路径）", s("_G.CURL(1)"),
   "http://h:4567/api/graphql")
eq("C2 请求体是合法 JSON 且带 query 字段",
   payload_of(1), {"query": "{ ping }"})
eq("C3 请求用的是 json 方式（Content-Type 由 net 层负责）",
   val("_G.CALLS[1].kind"), "json")
eq("C4 失败时 ok=false（假 net 没匹配到规则会明确失败）",
   val("_G.GOK"), False)
ok("C5 失败原因里带着「没有规则」的线索，不是空字符串",
   "TEST-NO-RULE" in s("_G.GE"), s("_G.GE")[:60])

# 成功路径
reset()
rule("ok", q("{ ping }"), reply(200, '{"data":{"ping":"pong"}}'))
newc()
run("_G.GOK, _G.GD, _G.GE, _G.GM = _G.C:graphql('{ ping }')")
eq("C6 成功 -> ok=true", val("_G.GOK"), True)
eq("C7 data 解出来了", s("_G.GD.ping"), "pong")
eq("C8 没有错误", s("_G.GE"), "<nil>")
eq("C9 meta 里带状态码 200", val("_G.GM.status"), 200)

# ★ GraphQL 老陷阱
reset()
rule("gqlerr", q("{ ping }"), reply(200, '{"errors":[{"message":"Cannot query field \'ping\'"}]}'))
newc()
run("_G.GOK, _G.GD, _G.GE, _G.GM = _G.C:graphql('{ ping }')")
eq("C10 ★★ HTTP 200 但 errors 非空 -> 必须当成失败", val("_G.GOK"), False)
ok("C11 错误信息里带着服务端原文（排查要靠它）",
   "Cannot query field" in s("_G.GE"), s("_G.GE")[:80])
eq("C12 meta.errors 也保留下来", val("#_G.GM.errors"), 1)

# 非 200
for status in (401, 403, 500, 302):
    reset()
    rule("st", q("{ ping }"), reply(status, "nope"))
    newc()
    run("_G.GOK, _, _G.GE = _G.C:graphql('{ ping }')")
    eq(f"C13 HTTP {status} -> 失败且错误里带状态码",
       s("_G.GE"), f"HTTP {status}")

# body 不是 JSON
reset()
rule("html", q("{ ping }"), reply(200, "<html><body>Login</body></html>"))
newc()
run("_G.GOK, _, _G.GE = _G.C:graphql('{ ping }')")
eq("C14 ★ body 是 HTML（会话过期时最典型的表现）-> 明确报「不是合法 JSON」",
   val("_G.GOK"), False)
ok("C15 错误里带了正文片段，能看出是登录页",
   "Login" in s("_G.GE"), s("_G.GE")[:90])

# 连接失败
reset()
rule("down", q("{ ping }"), '_G.REPLY_FAIL("connection refused")')
newc()
run("_G.GOK, _, _G.GE = _G.C:graphql('{ ping }')")
eq("C16 连不上 -> ok=false", val("_G.GOK"), False)
ok("C17 原因保留", "connection refused" in s("_G.GE"), s("_G.GE")[:60])

# variables
reset()
rule("v", q("query($x:Int)"), reply(200, '{"data":{}}'))
newc()
run("_G.C:graphql('query($x:Int){ manga(id:$x){id} }', { x = 7 })")
eq("C18 variables 传下去了", payload_of(1)["variables"], {"x": 7})

# ★★ 元级检查：钉住"JSON body 里的引号是转义的"这件事。
#    不钉的话，以后有人把 MATCH_Q 改回"在原始 body 上 find"，
#    含引号的查询（`__type(name: "Query")`）会**静默永不命中** ——
#    表现成"变体阶梯失灵"，方向完全错。
reset()
rule("quoted", q('__type(name: "Query")'), reply(200, '{"data":{"__type":{"name":"Query"}}}'))
newc()
run(r"""_G.QOK = select(1, _G.C:graphql('{ __type(name: "Query") { name } }'))""")
ok("C19 ★★ 原始 body 里查询的双引号带反斜杠（转义过）",
   '\\"' in body_of(1), body_of(1)[:90])
eq("C20 ★★ 但解码后能匹配上（MATCH_Q 匹配的是解码后的 query）",
   val("_G.QOK"), True)

print()
print("=" * 88)
print("场景 D：probe_auth —— 「这个端点要不要登录」必须先确定")
print("=" * 88)

D_CASES = [
    ("200 + __schema -> 不需要登录", True, 200,
     '{"data":{"__schema":{"queryType":{"name":"Query"}}}}', False),
    ("401 -> 需要登录", True, 401, "Unauthorized", True),
    ("403 -> 需要登录", True, 403, "Forbidden", True),
    ("200 + error -> 需要登录", True, 200, '{"errors":[{"message":"unauthorized"}]}', True),
    ("200 但内容看不懂 -> 未知(nil)", True, 200, '{"weird":1}', None),
    ("连不上 -> 未知(nil)", False, None, "", None),
]

for i, (name, okflag, status, body, want) in enumerate(D_CASES, 1):
    reset()
    newc()
    run("_G.C.cookie, _G.C.auth_header = nil, nil")
    if okflag:
        rule("probe", '_G.MATCH_KIND("json")', reply(status, body))
    else:
        rule("probe", '_G.MATCH_KIND("json")', '_G.REPLY_FAIL("refused")')
    run("_G.NEED, _G.WHY = _G.C:probe_auth()")
    got = val("_G.NEED")
    if want is None:
        ok(f"D{i} {name}", got is None, f"need={got!r} why={s('_G.WHY')[:50]}")
    else:
        eq(f"D{i} {name}", got, want)

# 探针必须**不带** cookie（不然永远试不出"要登录"）
reset()
run("_G.ENV.RGDS_USER = 'admin'\n_G.ENV.RGDS_PASS = 'pw'")
newc()
run("_G.C.cookie = 'JSESSIONID=old'")
rule("probe", '_G.MATCH_KIND("json")', reply(200, '{"data":{}}'))
run("_G.C:probe_auth()")
eq("D7 ★ 探针请求**不带** cookie（带了就永远试不出要登录）",
   s("_G.CALLS[1].headers.Cookie"), "<nil>")
eq("D8 探针跑完之后 cookie 被恢复了",
   s("_G.C.cookie"), "JSESSIONID=old")

print()
print("=" * 88)
print("场景 E：login —— 多候选端点 + Basic 兜底 + 缺凭据")
print("=" * 88)

# E1 登录成功（表单，302 + Set-Cookie）
reset()
run("_G.ENV.RGDS_USER = 'admin'\n_G.ENV.RGDS_PASS = 'hunter2'")
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("login-ok", path("/login"),
     reply_h(302, "", {"Set-Cookie": "JSESSIONID=s3cr3t; Path=/; HttpOnly"}))
run("_G.LOK, _G.LI = _G.C:login()")
eq("E1 表单登录成功", val("_G.LOK"), True)
eq("E2 拿到的是 cookie 的值（不是整条 Set-Cookie）",
   s("_G.C.cookie"), "JSESSIONID=s3cr3t")
eq("E3 命中的是 POST /login", s("_G.LI.candidate"), "POST /login")
eq("E4 ★ 302 也算成功 —— 判据是拿到会话 cookie，不是状态码",
   val("_G.LI.status"), 302)
eq("E5 登录态是人话，进日志用", s("_G.C.login_state"), "表单登录成功")

# E6 第二个候选端点命中
#   ★ 这里必须用 MATCH_EXACT_PATH：`/login` 是 `/api/login` 的子串，
#     用子串匹配的话第一条候选就"命中"了，E6 会假通过。
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("c1", '_G.MATCH_EXACT_PATH("/login")', '_G.REPLY_FAIL("404")')
rule("c2", '_G.MATCH_EXACT_PATH("/api/login")',
     reply_h(200, "ok", {"set-cookie": "SESSION=xyz; Path=/"}))
run("_G.LOK, _G.LI = _G.C:login()")
eq("E6 第一条候选不通时能走到第二条", val("_G.LOK"), True)
eq("E7 命中的是 POST /api/login", s("_G.LI.candidate"), "POST /api/login")
eq("E8 ★ 响应头名大小写不敏感（set-cookie 也能认出来，登录靠它）",
   s("_G.C.cookie"), "SESSION=xyz")

# E9 三个候选都不通 -> Basic 兜底成功
#   ★ probe 规则必须排除"带 Authorization 的请求"。
#     否则 Basic 那次请求会被 probe 规则吃掉（它问的是同一条查询），
#     Basic 永远试不通 —— 而且表现得像"Basic 不支持"，方向完全错。
reset()
newc()
rule("probe", '_G.AND(_G.MATCH_Q([==[{ __schema { queryType { name }]==]), _G.NOAUTH)',
     reply(401, "no"))
rule("loginfail", '_G.MATCH_KIND("form")', reply(200, "bad password"))
rule("basic-ok", '_G.HASAUTH',
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
run("_G.LOK, _G.LI = _G.C:login()")
eq("E9 三个表单端点都不通 -> Basic 兜底成功", val("_G.LOK"), True)
eq("E10 how=basic", s("_G.LI.how"), "basic")
run("_G.BASIC = _G.CALLS[#_G.CALLS].headers.Authorization")
eq("E11 ★ Basic 头格式是 base64(user:pass)",
   s("_G.BASIC"), "Basic " + _b64.b64encode(b"admin:hunter2").decode())

# E12 没凭据
reset()
run("_G.ENV.RGDS_USER = nil\n_G.ENV.RGDS_PASS = nil")
run("os.remove(string.format('%s/auth.txt', _G.ENV.RGDS_TT_ROOT))")
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
run("_G.LOK, _G.LI = _G.C:login()")
eq("E12 要登录但没凭据 -> 失败", val("_G.LOK"), False)
ok("E13 失败原因里说清楚「没找到凭据」（不能只说「登录失败」）",
   "凭据" in s("_G.LI.why"), s("_G.LI.why")[:80])

# E14 ★ 不需要登录 -> 跳过，不发登录请求
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"),
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
run("_G.LOK, _G.LI = _G.C:login()")
eq("E14 服务端不需要登录 -> 直接跳过", val("_G.LOK"), True)
eq("E15 how=skip", s("_G.LI.how"), "skip")
eq("E16 ★ 只发了探针那一次请求，没有多余的登录尝试", val("#_G.CALLS"), 1)

# E17 登录时用户名/密码要做百分号编码
reset()
run("_G.ENV.RGDS_USER = 'a@b.com'\n_G.ENV.RGDS_PASS = 'x&y'")
newc()
rule("probe", '_G.AND(_G.MATCH_Q([==[{ __schema { queryType { name }]==]), _G.NOAUTH)',
     reply(401, "no"))
rule("loginfail", '_G.MATCH_KIND("form")', reply(200, "no"))
rule("basic-ok", '_G.HASAUTH',
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
run("_G.C:login()")
eq("E17 ★ 表单里用户名的 @ 被编码（否则服务端解析出的用户名就错了）",
   body_of(2), "user=a%40b.com&password=x%26y")  # CALLS[1] 是探针
run("_G.ENV.RGDS_USER = 'admin'\n_G.ENV.RGDS_PASS = 'hunter2'")

print()
print("=" * 88)
print("场景 F：ensure_session —— 卡上缓存 25 分钟")
print("=" * 88)

# F1 第一次：缓存里没有 -> 登录 -> 写缓存
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("login-ok", path("/login"),
     reply_h(302, "", {"Set-Cookie": "JSESSIONID=cached; Path=/"}))
run("_G.SOK, _G.SHOW = _G.C:ensure_session()")
eq("F1 首次 ensure_session 成功", val("_G.SOK"), True)
eq("F2 缓存文件写出来了",
   os.path.exists(os.path.join(TMP, "cache", "session.json")), True)
with open(os.path.join(TMP, "cache", "session.json"), encoding="utf-8") as f:
    SESS = json.load(f)
eq("F3 缓存里的 cookie 正确", SESS.get("cookie"), "JSESSIONID=cached")
eq("F4 缓存里记了服务端地址（换地址要作废）", SESS.get("server"), "http://h:4567")
eq("F5 ★ 缓存里记了时间戳（TTL 全靠它）", SESS.get("saved_at"), 1789870000)

# F6 第二次（同一进程内已经有 cookie）-> 不再请求
n_before = val("#_G.CALLS")
run("_G.SOK, _G.SHOW = _G.C:ensure_session()")
eq("F6 同一进程内第二次直接复用，不发请求", val("#_G.CALLS"), n_before)

# F7 新客户端（模拟重开应用）：命中缓存，一次请求都不发
reset()
newc()
run("_G.SOK, _G.SHOW = _G.C:ensure_session()")
eq("F7 ★ 新客户端命中卡上缓存", val("_G.SOK"), True)
eq("F8 用的就是缓存里那个 cookie", s("_G.C.cookie"), "JSESSIONID=cached")
eq("F9 ★ 命中缓存时**一次 HTTP 请求都没发**", val("#_G.CALLS"), 0)
ok("F10 说明里带上了「多少秒前登录」，便于排查",
   "秒前" in s("_G.SHOW"), s("_G.SHOW")[:70])

# F11 过期（26 分钟前）-> 重登
reset()
run("_G.NOWT = 1789870000 + 26 * 60")
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("login-ok", path("/login"),
     reply_h(302, "", {"Set-Cookie": "JSESSIONID=fresh; Path=/"}))
run("_G.SOK, _G.SHOW = _G.C:ensure_session()")
eq("F11 ★ 26 分钟前的缓存 -> 作废并重登", val("_G.SOK"), True)
eq("F12 拿到的是新 cookie", s("_G.C.cookie"), "JSESSIONID=fresh")
run("_G.NOWT = 1789870000")

# F13 换服务端地址 -> 缓存作废
reset()
newc("http://other:4567")
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("login-ok", path("/login"),
     reply_h(302, "", {"Set-Cookie": "JSESSIONID=other; Path=/"}))
run("_G.SOK = _G.C:ensure_session()")
eq("F13 ★ 缓存是另一个服务端的不复用 -> 重新登录", s("_G.C.cookie"),
   "JSESSIONID=other")

# F14 ★ 不需要登录的服务端：不能把空 cookie 写进缓存
run("os.remove(string.format('%s/cache/session.json', _G.ENV.RGDS_TT_ROOT))")
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"),
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
run("_G.SOK, _G.SHOW = _G.C:ensure_session()")
eq("F14 不需要登录 -> 成功", val("_G.SOK"), True)
ok("F15 ★★ 不需要登录时**不写**空 cookie 进缓存（写了下次会误以为有会话）",
   not os.path.exists(os.path.join(TMP, "cache", "session.json")),
   "缓存文件存在=%s" % os.path.exists(os.path.join(TMP, "cache", "session.json")))

print()
print("=" * 88)
print("★ 场景 G：library 的变体阶梯 —— 这一节是 api.lua 存在的理由")
print("=" * 88)

LIB_OK = json.dumps(gql_ok({"mangas": {
    "totalCount": 2,
    "nodes": [{"id": 2, "title": "Berserk"}, {"id": 1, "title": "Akira"}],
}}), ensure_ascii=False)

# G1 第一条就命中
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1", q("mangas(condition: {inLibrary: true}"), reply(200, LIB_OK))
run("_G.LOK, _G.LL, _G.LT, _G.LE = _G.C:library()")
eq("G1 第一条变体就命中", val("_G.LOK"), True)
eq("G2 拿到 2 本", val("#_G.LL"), 2)
eq("G3 totalCount 也拿到了", val("_G.LT"), 2)
eq("G4 命中的是第 1 条", deepv("_G.C.variant_hits.library.index", -1), 1)
eq("G5 ★ 只发了 1 次请求（没有白试剩下 6 条）", val("#_G.CALLS"), 1)
eq("G5a ★★ 首选命中时 scope 就是 library（书架）", s("_G.C.library_scope"), "library")

# G6 ★★ 字段名不对 -> 阶梯往下走（顺带钉住「一路降字段」这件事）
#   ★ 这里也钉住了本次修掉的那个**很贵的坑**：`limit` 不是 mangas 的参数。
#     老阶梯拼的是 `mangas(offset: 0, limit 200)` —— `limit 200` 缺一个冒号，
#     服务端回语法错，阶梯于是把"语法错"当成"这条变体不行"，一路降级到
#     `{ mangas { nodes { id title } } }`：**语法合法、语义却是"全站目录"**，
#     并在那儿命中。表现是书架 26 本、界面写「漫画库（14504 本）」，完全静默。
#     新阶梯只用 first，而且**书架变体全部排在目录变体之前**。
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1fail", q("unreadCount"),
     reply_json_obj(200, gql_err("Cannot query field 'unreadCount' on type 'MangaType'")))
rule("v3fail", q("filter: {inLibrary: {equalTo: true}}"),
     reply_json_obj(200, gql_err("Unknown argument 'filter' on field 'mangas'")))
rule("v2fail", q("mangas(condition: {inLibrary: true}) { totalCount nodes { id title thumbnailUrl }"),
     reply_json_obj(200, gql_err("Cannot query field 'thumbnailUrl' on type 'MangaType'")))
rule("v4ok", q("mangas(condition: {inLibrary: true}) { totalCount nodes { id title } }"),
     reply(200, LIB_OK))
run("_G.LOK, _G.LL, _G.LT, _G.LE = _G.C:library()")
eq("G6 ★★ 前三条失败仍能成功（不可用的字段自动降到可用字段）",
   val("_G.LOK"), True)
eq("G7 ★ 命中的是第 4 条（书架的最小字段变体，不是目录变体）",
   deepv("_G.C.variant_hits.library.index", -1), 4)
eq("G7a ★★ 降级到最小字段时**仍然是书架**（scope 跟着命中变体走）",
   s("_G.C.library_scope"), "library")
eq("G8 ★ 前面三条的失败原因被记下来了（写回卡上就是线索）",
   deepv("#(_G.C.variant_errors.library or {})", -1), 3)
ok("G9 失败原因里带着服务端原文",
   "Cannot query field" in s("_G.C.variant_errors.library[1]"),
   s("_G.C.variant_errors.library[1]")[:80])

# G10 早期形态（直接数组）
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("legacy", q("mangas { id title }"),
     reply_json_obj(200, gql_ok({"mangas": [{"id": 1, "title": "Akira"}]})))
run("_G.LOK, _G.LL, _G.LT = _G.C:library()")
eq("G10 早期「直接数组」形态也能读出来", val("_G.LOK"), True)
eq("G11 读到了 1 本", val("#_G.LL"), 1)
eq("G12 ★ 命中的是最后那条变体", deepv("_G.C.variant_hits.library.index", -1), 7)
eq("G12a ★★ 而且会被标成「全站目录，不是书架」—— 降级只要能说出来就不是静默的",
   s("_G.C.library_scope"), "catalog")

# G13 ★★ 空库必须是成功，不是失败
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("empty", q("mangas(condition: {inLibrary: true}"),
     reply_json_obj(200, gql_ok({"mangas": {"totalCount": 0, "nodes": []}})))
run("_G.LOK, _G.LL, _G.LT, _G.LE = _G.C:library()")
eq("G13 ★★ 空库 = 成功（0 本），不是失败", val("_G.LOK"), True)
eq("G14 列表是空的", val("#_G.LL"), 0)
eq("G15 ★ 没有继续往下试变体（空库不该被当成「结构不认识」）",
   val("#_G.CALLS"), 1)
eq("G16 命中的仍是第 1 条", deepv("_G.C.variant_hits.library.index", -1), 1)

# G17 全部失败
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("allfail", '_G.MATCH_KIND("json")',
     reply_json_obj(200, gql_err("Cannot query field 'mangas'")))
run("_G.LOK, _, _, _G.LE = _G.C:library()")
eq("G17 七条变体全失败 -> 失败", val("_G.LOK"), False)
ok("G18 ★ 错误里说清「试了 7 条都失败」，而不是只报最后一条",
   "7 条变体" in s("_G.LE"), s("_G.LE")[:100])
eq("G19 ★ 记录里也留了全部失败原因", deepv("#(_G.C.variant_errors.library or {})", -1), 7)

# G20 ★ 401 立刻停，不白试 7 次
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("401", '_G.MATCH_KIND("json")', reply(401, "Unauthorized"))
run("_G.LOK, _, _, _G.LE = _G.C:library()")
eq("G20 ★★ 401 时立刻停（只发 1 次请求，不是 7 次）", val("#_G.CALLS"), 1)
ok("G21 报的是「需要登录」而不是「变体全失败」",
   "需要登录" in s("_G.LE"), s("_G.LE")[:80])

# G22 内省说没有 mangas 字段 -> 直接给出可诊断的错误
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C, true)")
run("_G.LOK, _, _, _G.LE = _G.C:library()")
eq("G22 内省显示 Query 没有 mangas -> 失败", val("_G.LOK"), False)
ok("G23 ★ 而且不发无用的请求（内省已经回答了）", val("#_G.CALLS") == 0,
   "请求数=%s" % val("#_G.CALLS"))
ok("G24 原因里点明是根字段名不同", "没有 mangas" in s("_G.LE"), s("_G.LE")[:80])

# G25 本地按标题排序（不依赖服务端 orderBy 枚举）
#   ★ 排序这件事我们**故意**在本地做：orderBy 的枚举值名（TITLE / Title）
#     也是会变的一个轴，放到服务端那边会让变体阶梯直接翻倍。
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1", q("mangas(condition: {inLibrary: true}"), reply(200, LIB_OK))
run("_G.LOK, _G.LL, _G.LT = _G.C:library()")
eq("G25 ★ 本地按标题排序（避开服务端 orderBy 枚举名的不确定性）",
   s("_G.LL[1].title"), "Akira")
eq("G26 第二本也在", s("_G.LL[2].title"), "Berserk")

print()
print("=" * 88)
print("场景 H：chapters 的变体阶梯")
print("=" * 88)

CH_OK = json.dumps(gql_ok({"chapters": {
    "totalCount": 2,
    "nodes": [{"id": 11, "name": "Ch 1", "chapterNumber": 1.0, "sourceOrder": 1},
              {"id": 12, "name": "Ch 2", "chapterNumber": 2.0, "sourceOrder": 2}],
}}), ensure_ascii=False)

CH_NESTED = json.dumps(gql_ok({"manga": {"chapters": {
    "totalCount": 2,
    "nodes": [{"id": 11, "name": "Ch 1", "chapterNumber": 1.0, "sourceOrder": 1},
              {"id": 12, "name": "Ch 2", "chapterNumber": 2.0, "sourceOrder": 2}],
}}}), ensure_ascii=False)

reset()
newc()
rule("n1", q("manga(id: 5) { chapters { totalCount nodes {"), reply(200, CH_NESTED))
run("_G.LOK, _G.LL, _G.LT = _G.C:chapters(5)")
eq("H1 ★★ 首选是「从 manga 里内嵌取章节」（标 MangaType.chapters 实测无分页参数、"
   "777 章不截断，所以它先试）", val("_G.LOK"), True)
eq("H2 拿到 2 章", val("#_G.LL"), 2)
eq("H3 命中的是第 1 条", deepv("_G.C.variant_hits.chapters.index", -1), 1)
eq("H3a 内嵌形态的 totalCount 也读到了", val("_G.LT"), 2)

# H4 内嵌形态取不到、condition 也不支持 -> 退到根字段直接给 mangaId
reset()
newc()
rule("nestedfail", q("manga(id: 5) { chapters"),
     reply_json_obj(200, gql_err("Cannot query field 'chapters' on type 'MangaType'")))
rule("condfail", q("chapters(condition:"),
     reply_json_obj(200, gql_err("Unknown argument 'condition' on field 'chapters'")))
rule("c6ok", q("chapters(mangaId: 5"), reply(200, CH_OK))
run("_G.LOK, _G.LL, _G.LT = _G.C:chapters(5)")
eq("H4 ★ 内嵌取不到、condition 也不支持时退到「根字段 + 直接 mangaId」",
   val("_G.LOK"), True)
eq("H5 ★ 命中的是第 6 条（前 5 条分别是内嵌×2 + condition×3）",
   deepv("_G.C.variant_hits.chapters.index", -1), 6)
eq("H5a 退到根字段形态也读到了 2 章", val("#_G.LL"), 2)

# H6 根字段形态全不通 -> 退到最后的内嵌最小字段变体
#   ★ 「失败」规则必须只匹配**带括号的根字段形态**。写成 q("chapters") 的话，
#     `manga(id: 5) { chapters {...} }` 也会被吃掉 —— 阶梯永远走不到第 7 条，
#     而 H6 会以"失败"的形式暴露出来（历史上就是它把问题顶出来的）。
#   ★ 另外 H6 的前两条内嵌变体故意**不给规则**：假 net 没匹配到规则会明确失败
#     （TEST-NO-RULE），这正是我们要的"第 1、2 条失败"。
reset()
newc()
rule("rootfail", q("chapters("),
     reply_json_obj(200, gql_err("Cannot query field 'chapters' on type 'Query'")))
rule("nestedmin", q("manga(id: 5) { chapters { nodes { id name chapterNumber } } }"),
     reply_json_obj(200, gql_ok({"manga": {"chapters": {
         "nodes": [{"id": 11, "name": "Ch 1", "chapterNumber": 1.0}]}}})))
run("_G.LOK, _G.LL, _G.LT = _G.C:chapters(5)")
eq("H6 ★ 根字段形态全不通时，退到最后那个「内嵌最小字段」变体", val("_G.LOK"), True)
eq("H7 ★ 命中的是第 7 条", deepv("_G.C.variant_hits.chapters.index", -1), 7)
eq("H8 内嵌形态也读到了 1 章", val("#_G.LL"), 1)

# H9 章节排序：乱序输入按 sourceOrder 排回来
RESHUFFLED = json.dumps(gql_ok({"chapters": {
    "totalCount": 3,
    "nodes": [{"id": 3, "name": "Ch 3", "chapterNumber": 3.0, "sourceOrder": 3},
              {"id": 1, "name": "Ch 1", "chapterNumber": 1.0, "sourceOrder": 1},
              {"id": 2, "name": "Ch 2", "chapterNumber": 2.0, "sourceOrder": 2}],
}}), ensure_ascii=False)
reset()
newc()
rule("ch", q("chapters(condition: {mangaId: 5}"), reply(200, RESHUFFLED))
run("_G.LOK, _G.LL, _G.LT = _G.C:chapters(5)")
eq("H9 ★ 按 sourceOrder 排回正序（服务端顺序不可信时靠它）",
   s("_G.LL[1].name"), "Ch 1")
eq("H10 最后一章也对", s("_G.LL[3].name"), "Ch 3")

# H11 一个排序字段都没有 -> 保持服务端顺序，不崩
NOSORT = json.dumps(gql_ok({"chapters": {
    "totalCount": 2, "nodes": [{"id": 9, "name": "Z"}, {"id": 2, "name": "A"}]}}),
    ensure_ascii=False)
reset()
newc()
rule("ch", q("chapters(condition: {mangaId: 5}"), reply(200, NOSORT))
run("_G.LOK, _G.LL = _G.C:chapters(5)")
eq("H11 ★ 没有排序字段时不崩、保持原顺序", val("_G.LOK"), True)
eq("H12 顺序就是服务端给的顺序", s("_G.LL[1].name"), "Z")

# H13 空章节列表
reset()
newc()
rule("ch", q("chapters(condition: {mangaId: 5}"),
     reply_json_obj(200, gql_ok({"chapters": {"totalCount": 0, "nodes": []}})))
run("_G.LOK, _G.LL, _G.LT = _G.C:chapters(5)")
eq("H13 空章节列表 = 成功", val("_G.LOK"), True)
eq("H14 0 章", val("#_G.LL"), 0)

print()
print("=" * 88)
print("场景 I：chapter_pages —— 变体阶梯 + 「后台还在抓」的重试")
print("=" * 88)

PAGES_OK = json.dumps(gql_ok({"fetchChapterPages": {
    "pages": ["/api/v1/manga/1/chapter/11/page/0",
              "http://h:4567/api/v1/manga/1/chapter/11/page/1"]}}),
    ensure_ascii=False)

reset()
newc()
rule("p1", q('fetchChapterPages(input: {chapterId: 11, format: "image/jpeg"})'),
     reply(200, PAGES_OK))
run("_G.LOK, _G.LU, _G.LE = _G.C:chapter_pages(11)")
eq("I1 ★★ 首选变体就带 format（服务端不转码的话本机 LÖVE 解不了 WebP）",
   val("_G.LOK"), True)
eq("I2 拿到 2 个图片地址", val("#_G.LU"), 2)
eq("I2a ★★ 相对地址已经被补成绝对（imagecache 直接拿去下载）",
   s("_G.LU[1]"), "http://h:4567/api/v1/manga/1/chapter/11/page/0")
eq("I3 命中的是第 1 条", deepv("_G.C.variant_hits.chapter_pages.index", -1), 1)

# I4 服务端不认 format 参数（老版本 / 别的实现）-> 退到不带格式的 input 形态
reset()
newc()
rule("f1", q('format: "image/jpeg"'),
     reply_json_obj(200, gql_err("Unknown argument 'format' on field 'fetchChapterPages'")))
rule("f2", q("fetchChapterPages(input: {chapterId: 11})"),
     reply(200, PAGES_OK))
run("_G.LOK, _G.LU = _G.C:chapter_pages(11)")
eq("I4 ★ 服务端不认 format 时退到不带格式的 input 形态（有路可退，不是死路）",
   val("_G.LOK"), True)
eq("I5 命中的是第 2 条", deepv("_G.C.variant_hits.chapter_pages.index", -1), 2)

# I6 ★ 0 页 -> 重试（服务端后台还在抓）
reset()
newc()
run("_G.SLEPT = {}")
run("API.set_sleep(function(s) _G.SLEPT[#_G.SLEPT+1] = s end)")
#   ★ 规则写成 q("fetchChapterPages") 是**故意**的：这样每条变体都命中、
#     每次尝试只发 1 次请求，#CALLS 就等于"重试了几次"。若按带 format 的那条
#     精确匹配，前面几条变体会各发一次请求，计数就变成"变体数 × 重试数"，
#     断言会看着像"重试了 12 次"。
rule("empty", q("fetchChapterPages"),
     reply_json_obj(200, gql_ok({"fetchChapterPages": {"pages": []}})))
run("_G.LOK, _G.LU, _G.LE = _G.C:chapter_pages(11, { retries = 3, wait = 0.5 })")
eq("I6 一直 0 页 -> 最终失败（不是谎报成功）", val("_G.LOK"), False)
eq("I7 ★ 重试了 3 次", val("#_G.CALLS"), 3)
eq("I8 ★ 中间睡了 2 次（第 3 次后面不用再等）", val("#_G.SLEPT"), 2)
eq("I9 等待时长按参数来", val("_G.SLEPT[1]"), 0.5)
ok("I10 错误里说明是「0 页」而不是别的",
   "0 页" in s("_G.LE"), s("_G.LE")[:90])
run("API.set_sleep(nil)")

# I11 先 0 页后出页 -> 成功
#   ★ 用闭包计数器，不用全局标志 —— 全局标志漏清一次就会变成
#     一条永远只走另一分支的假测试。
reset()
newc()
rule("pages-then-empty",
     '_G.AND(_G.MATCH_Q([==[fetchChapterPages]==]), _G.MATCH_KIND("json"))',
     '_G.REPLY_PAGES_AFTER_FIRST([==[%s]==], [==[%s]==])' % (
         json.dumps(gql_ok({"fetchChapterPages": {"pages": []}}), ensure_ascii=False),
         json.dumps(gql_ok({"fetchChapterPages": {
             "pages": ["/p0", "/p1"]}}), ensure_ascii=False)))
run("_G.SLEPT = {}\nAPI.set_sleep(function(s) _G.SLEPT[#_G.SLEPT+1] = s end)")
run("_G.LOK, _G.LU, _G.LE = _G.C:chapter_pages(11, { retries = 3, wait = 0.01 })")
eq("I11 ★ 「先 0 页、后台抓完再问就有」能成功", val("_G.LOK"), True)
eq("I12 拿到了 2 页", val("#_G.LU"), 2)
eq("I12a 中间确实等了一次", val("#_G.SLEPT"), 1)
run("API.set_sleep(nil)")

# I13 结构层面的错（不是 0 页）不重试
reset()
newc()
rule("allbad", '_G.MATCH_KIND("json")', reply_json_obj(200, gql_err("no such field")))
run("_G.LOK, _, _G.LE = _G.C:chapter_pages(11, { retries = 5 })")
eq("I13 ★ 变体全失败时不重试（等多久都不会变）", val("#_G.CALLS"), 5)
eq("I14 失败", val("_G.LOK"), False)

# I15 pages 是 chapter.pages 形态
reset()
newc()
rule("cp", q("fetchChapterPages"),
     reply_json_obj(200, gql_ok({"fetchChapterPages": {
         "chapter": {"pages": ["/p0", "/p1", "/p2"]}}})))
run("_G.LOK, _G.LU = _G.C:chapter_pages(11)")
eq("I15 chapter.pages 嵌套形态也能挖出来", val("#_G.LU"), 3)

# I16 文件名叫 pages 的直接数组形态
reset()
newc()
rule("arr", q("fetchChapterPages"),
     reply_json_obj(200, gql_ok({"fetchChapterPages": ["/a", "/b"]})))
run("_G.LOK, _G.LU = _G.C:chapter_pages(11)")
eq("I16 直接返回数组的形态也能读", val("#_G.LU"), 2)

# I17 相对地址补绝对
run("_G.U1 = _G.C:abs_url('/api/v1/x')")
eq("I17 ★ 相对地址补上服务端前缀（图片下载要绝对地址）",
   s("_G.U1"), "http://h:4567/api/v1/x")
run("_G.U2 = _G.C:abs_url('http://other/y')")
eq("I18 已经是绝对地址就不动", s("_G.U2"), "http://other/y")

# ---------------------------------------------------------------------------
# ★★ I19~ 这一组是**实机取证之后的回归钉子**（2026-09-20）。
#   背景：Suwayomi 默认把章节页以 **WebP** 吐出来，而本机 LÖVE 11.5 的
#   liblove-11.5.so 里**没有 WebP 解码器**（整份二进制里搜 "webp" 一字不中）。
#   所以就算取数全对，每一页也会解不开 —— P0-4（翻页）会直接卡死，
#   而且报的是一句完全看不懂的解码错。唯一可行的是让**服务端转码**。
#   本机实测（192.0.2.10:4567，同一页）：
#     不传 format                  -> image/webp   （解不了）
#     format = "jpeg"/"jpg"/"JPEG" -> 服务端**直接忽略**，还是 image/webp
#     format = "image/jpeg"        -> image/jpeg ✓ 155688 B
#     （PNG 同页 1278672 B = 8 倍，25 页一章就 30 MB，掌机 WiFi 上不可接受）
# ---------------------------------------------------------------------------
run("_G.PVFMT = API.PAGE_FORMAT")
eq("I19 ★★ PAGE_FORMAT 必须是 MIME 类型 —— 实测裸的 jpeg/jpg/JPEG 会被服务端"
   "静默忽略、仍然吐 WebP", s("_G.PVFMT"), "image/jpeg")
run("_G.PV1 = API.pages_variants(11, API.PAGE_FORMAT)[1].query")
ok("I20 ★★ 首选页变体带上了 format（不带就是 WebP，本机解不了）",
   'format: "image/jpeg"' in s("_G.PV1"), s("_G.PV1")[:115])
run("_G.PV0 = API.pages_variants(11, nil)[1].query")
ok("I21 format 传 nil 时不硬塞 format（保留「原样，不转格式」这条退路）",
   "format" not in s("_G.PV0"), s("_G.PV0")[:115])

# ★★ 页地址里的 `?format=image%2Fjpeg` 是**服务端自己 URL 编码过**的。
#   补前缀时只能纯拼接；再编码一次（% -> %25）服务端就认不出格式，又变回 WebP ——
#   而那个失败是**静默**的：地址看上去还在，只是服务端不给你转码了。
run("_G.P3 = _G.C:abs_url('/api/v1/manga/1/chapter/11/page/0?format=image%2Fjpeg')")
eq("I22 ★★ 带 %2F 的页地址原样拼接（编成 %252F 服务端就不认这个格式了）",
   s("_G.P3"),
   "http://h:4567/api/v1/manga/1/chapter/11/page/0?format=image%2Fjpeg")

# ★★ chapter_pages 还要把 meta 带回来：pageCount / isDownloaded / format。
#   界面靠 pageCount 写「共 N 页」、靠 isDownloaded 标「★已下载」，
#   而 format 是回来确认"这次到底要了什么格式"的唯一证据。
META_OK = json.dumps(gql_ok({"fetchChapterPages": {
    "pages": ["/api/v1/manga/1/chapter/11/page/0?format=image%2Fjpeg"],
    "chapter": {"id": 11, "pageCount": 25, "isDownloaded": True}}}),
    ensure_ascii=False)

reset()
newc()
rule("meta", q("fetchChapterPages"), reply(200, META_OK))
run("_G.LOK, _G.LU, _G.LE, _G.LM = _G.C:chapter_pages(11)")
eq("I23 ★★ 返回值是 4 个：ok, urls, err, meta", val("_G.LOK"), True)
eq("I24 ★★ 页地址已经是绝对地址（imagecache 直接拿它下载，不再自己拼）",
   s("_G.LU[1]"),
   "http://h:4567/api/v1/manga/1/chapter/11/page/0?format=image%2Fjpeg")
eq("I25 ★★ meta.format 记下这次要的格式（写回卡上就能确认服务端有没有听话）",
   s("_G.LM.format"), "image/jpeg")
eq("I26 meta.pageCount 带回来了（界面要写「共 25 页」）", val("_G.LM.pageCount"), 25)
eq("I27 ★ meta.isDownloaded 也带回来了（界面靠它标「★已下载」）",
   val("_G.LM.isDownloaded"), True)

# pageCount = -1 是 Suwayomi 的"这章还没抓过页"哨兵。
#   原样交给界面就会显示「共 -1 页」；更糟的是写成 `for i=1,pageCount` 会算出负页数。
META_NEG = json.dumps(gql_ok({"fetchChapterPages": {
    "pages": ["/p0"], "chapter": {"id": 11, "pageCount": -1, "isDownloaded": False}}}),
    ensure_ascii=False)
reset()
newc()
rule("neg", q("fetchChapterPages"), reply(200, META_NEG))
run("_G.LOK, _, _, _G.LM2 = _G.C:chapter_pages(11)")
eq("I28 ★★ pageCount = -1 归一成「未知」（不归一界面就写「共 -1 页」）",
   s("_G.LM2.pageCount"), "<nil>")
eq("I29 isDownloaded = false 也照实带回来", val("_G.LM2.isDownloaded"), False)

# normalize_chapters 本体
run("_G.NCH = API.normalize_chapters({ { id = 1, pageCount = -1 },"
    " { id = 2, pageCount = 25 }, { id = 3 } })")
eq("I30 ★ pageCount = -1 -> nil（负数是哨兵，不是页数）",
   s("_G.NCH[1].pageCount"), "<nil>")
eq("I31 并且标 pages_known = false", val("_G.NCH[1].pages_known"), False)
eq("I32 正常页数保留原值", val("_G.NCH[2].pageCount"), 25)
eq("I33 并且标 pages_known = true", val("_G.NCH[2].pages_known"), True)
eq("I34 字段整个缺失也算未知（不是 0 —— 0 是「真的没有页」，语义完全不同）",
   val("_G.NCH[3].pages_known"), False)
run("_G.NCH2 = API.normalize_chapters({ { id = 7, isDownloaded = true },"
    " { id = 8, isDownloaded = false }, { id = 9 } })")
eq("I35 isDownloaded 归成布尔 true", val("_G.NCH2[1].isDownloaded"), True)
eq("I36 false 就是 false", val("_G.NCH2[2].isDownloaded"), False)
eq("I37 缺失归成 false（不是 nil —— 界面要直接拿它做判断）",
   val("_G.NCH2[3].isDownloaded"), False)

print()
print("=" * 88)
print("场景 J：schema 摘要与命中记录（这两份是要写回卡上的）")
print("=" * 88)

SCHEMA = {
    "__schema": {
        "queryType": {"name": "Query"},
        "mutationType": {"name": "Mutation"},
        "types": [
            {"kind": "OBJECT", "name": "Query", "fields": [
                {"name": "mangas",
                 "args": [{"name": "condition", "type": {"kind": "INPUT_OBJECT", "name": "MangasCondition"}},
                          {"name": "offset", "type": {"kind": "SCALAR", "name": "Int"}}],
                 "type": {"kind": "OBJECT", "name": "Mangas"}},
                {"name": "manga",
                 "args": [{"name": "id", "type": {"kind": "NON_NULL", "name": None,
                                                  "ofType": {"kind": "SCALAR", "name": "Int"}}}],
                 "type": {"kind": "OBJECT", "name": "MangaType"}},
            ]},
            {"kind": "OBJECT", "name": "Mutation", "fields": [
                {"name": "fetchChapterPages",
                 "args": [{"name": "chapterId", "type": {"kind": "SCALAR", "name": "Int"}}],
                 "type": {"kind": "LIST", "name": None,
                          "ofType": {"kind": "SCALAR", "name": "String"}}},
            ]},
            {"kind": "OBJECT", "name": "MangaType", "fields": [{"name": "id"}, {"name": "title"}]},
            {"kind": "SCALAR", "name": "Int", "fields": None},
        ],
    }
}

reset()
newc()
# ★ 必须 `select(2, ...)`：json.decode 返回 (ok, value)，
#   直接赋值拿到的是布尔 true，后面索引它就报
#   "attempt to index a boolean value" —— 方向极其容易看错。
run("_G.SCH = select(2, json.decode([==[%s]==]))"
    % json.dumps(SCHEMA, ensure_ascii=False))
run("_G.SUM = API.schema_summary(_G.SCH.__schema)")
SUM = s("_G.SUM")
ok("J1 摘要里有 Query 类型名", "Query 类型：Query" in SUM, SUM.splitlines()[0] if SUM else "")
ok("J2 ★ 摘要列出了 Query 根字段名（这就是要带回的答案）",
   "mangas(" in SUM, "")
ok("J3 带上了参数名", "condition:" in SUM, "")
ok("J4 带上了返回类型", "->  Mangas" in SUM, "")
ok("J5 ★ Mutation 的字段也列出来了（fetchChapterPages 归哪边很关键）",
   "fetchChapterPages(" in SUM, "")
ok("J6 非根类型只列名字+字段数，不摊开几百行",
   "MangaType(2)" in SUM, "")
ok("J7 参数类型能表达 NON_NULL", "id: Int!" in SUM, "")

# 空 schema 不能崩
run("_G.SUM2 = API.schema_summary(nil)")
ok("J8 schema 是 nil 时不崩", "空" in s("_G.SUM2"), s("_G.SUM2")[:40])

# 命中记录
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1fail", q("unreadCount"),
     reply_json_obj(200, gql_err("Cannot query field 'unreadCount'")))
rule("v2ok", q("mangas(condition: {inLibrary: true})"), reply(200, LIB_OK))
run("_G.C:library()")
run("_G.REP = _G.C:variant_report()")
REP = s("_G.REP")
ok("J9 记录里有命中条目", "命中：第 2 条" in REP, "")
ok("J10 ★ 记录里写了命中的**查询原文**（下次据此定死首选）",
   "mangas(condition: {inLibrary: true})" in REP, "")
ok("J10a ★★ 记录里点名了这次读的是「书架」还是「全站目录」—— "
   "降级必须留下证据，否则它就是静默的",
   "列表来源：library" in REP, "")
ok("J11 记录里写了前面失败的原因", "Cannot query field" in REP, "")
ok("J12 记录里带了服务端地址", "http://h:4567" in REP, "")
ok("J13 记录里带了登录状态", "登录：" in REP, "")
ok("J14 没命中的操作也如实写出来", "manga" in REP, "")
ok("J15 记录里标注了这是实机证据", "实机证据" in REP, "")

# dump 落盘
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1", q("mangas(condition: {inLibrary: true}"), reply(200, LIB_OK))
run("_G.C:library()")
run("_G.WROTE = _G.C:dump_diagnostics(_G.SCH.__schema)")
ok("J16 dump 报告了写入位置", val("#_G.WROTE") >= 1, "写了 %s 处" % val("#_G.WROTE"))
for fname in ("schema-summary.txt", "variant-report.txt", "schema-raw.json"):
    found = False
    for root in (TMP, "/mnt/mmc", "/tmp"):
        if os.path.exists(os.path.join(root, fname)):
            found = True
            break
    ok(f"J17 {fname} 落到某个位置了", found, "")

print()
print("=" * 88)
print("场景 K：root_types / query_fields —— 内省拿 schema 自己的名字")
print("=" * 88)

reset()
newc()
rule("rt", q("{ __schema { queryType { name } mutationType { name } }"),
     reply_json_obj(200, gql_ok({"__schema": {
         "queryType": {"name": "Query"},
         "mutationType": {"name": "Mutation"}}})))
run("_G.QN, _G.MN = _G.C:root_types()")
eq("K1 问出 Query 类型名", s("_G.QN"), "Query")
eq("K2 问出 Mutation 类型名", s("_G.MN"), "Mutation")
eq("K3 缓存了，不重复问", val("#_G.CALLS"), 1)
run("_G.C:root_types()")
eq("K4 第二次不再发请求", val("#_G.CALLS"), 1)

reset()
newc()
rule("rt", q("__type(name: \"Query\")"),
     reply_json_obj(200, gql_ok({"__type": {"name": "Query", "fields": [
         {"name": "mangas", "args": []},
         {"name": "manga", "args": []},
         {"name": "sources", "args": []}]}})))
run("_G.C._root_types = { query = 'Query' }")
run("_G.FS = _G.C:query_fields()")
eq("K5 query_fields 认出 mangas", s("_G.FS.mangas"), "true")
eq("K6 认出 sources", s("_G.FS.sources"), "true")
eq("K7 没有的字段是 nil", s("_G.FS.library"), "<nil>")

# 内省被禁用时不崩
reset()
newc()
rule("no", '_G.MATCH_KIND("json")', reply(200, '{"errors":[{"message":"introspection disabled"}]}'))
run("_G.FS2 = _G.C:query_fields()")
ok("K8 ★ 内省被服务端禁用时不崩，只是返回 nil（阶梯必须能没有它照常工作）",
   val("_G.FS2") is None, str(val("_G.FS2")))

# introspect 本体
reset()
newc()
rule("intro", q("__schema {"), reply_json_obj(200, gql_ok({"__schema": {"queryType": {"name": "Query"}}})))
run("_G.IOK, _G.IS, _G.IE = _G.C:introspect()")
eq("K9 introspect 成功", val("_G.IOK"), True)
eq("K10 拿到 schema", s("_G.IS.queryType.name"), "Query")

reset()
newc()
rule("intro", q("__schema {"), reply(200, '{"data":{}}'))
run("_G.IOK, _, _G.IE = _G.C:introspect()")
eq("K11 响应里没有 __schema -> 失败", val("_G.IOK"), False)
ok("K12 原因里提到可能被禁用（不是含糊的失败）",
   "禁用" in s("_G.IE"), s("_G.IE")[:70])

print()
print("=" * 88)
print("场景 L：变体阶梯自身的结构检查（防止「规则永远不命中」这类元级失效）")
print("=" * 88)

run("_G.LV = API.library_variants(200)")
ok("L1 library 变体数 >= 5", val("#_G.LV") >= 5, str(val("#_G.LV")))
run("_G.CV = API.chapter_variants(5, 1000)")
ok("L2 chapter 变体数 >= 8", val("#_G.CV") >= 8, str(val("#_G.CV")))
run("_G.PV = API.pages_variants(11, API.PAGE_FORMAT)")
ok("L3 pages 变体数 >= 5", val("#_G.PV") >= 5, str(val("#_G.PV")))

# 每条变体都必须有 name 和 query，且 query 是合法的非空字符串
for label, arr in (("library", "_G.LV"), ("chapter", "_G.CV"), ("pages", "_G.PV")):
    run(f"_G.BAD = {{}}")
    run(f"""
      for i = 1, #{arr} do
        local v = {arr}[i]
        if type(v) ~= "table" or type(v.name) ~= "string" or #v.name == 0
           or type(v.query) ~= "string" or #v.query == 0 then
          _G.BAD[#_G.BAD + 1] = tostring(i)
        end
      end
    """)
    ok(f"L4 {label} 的每条变体都有 name 和 query", val("#_G.BAD") == 0,
       "坏的下标: %s" % s("table.concat(_G.BAD, ',')"))

# 每条变体必须是"单条查询"（形如 { ... } 或 mutation { ... }）——
# 拼错了会得到 GraphQL 语法错，而不是"字段名不对"，会白白多跑一轮变体
run("_G.BAD2 = {}")
run("""
  local function check(arr, tag)
    for i = 1, #arr do
      local qy = arr[i].query
      local head = qy:sub(1, 20)
      if not (head:match("^%s*{") or head:match("^%s*mutation%s*{")) then
        _G.BAD2[#_G.BAD2 + 1] = tag .. "#" .. i
      end
      if not qy:match("}%s*$") then
        _G.BAD2[#_G.BAD2 + 1] = tag .. "#" .. i .. " 结尾没有 }"
      end
    end
  end
  check(_G.LV, "library")
  check(_G.CV, "chapter")
  check(_G.PV, "pages")
""")
ok("L5 ★ 每条变体都是完整的一条查询（否则会白跑一轮）",
   val("#_G.BAD2") == 0, s("table.concat(_G.BAD2, ', ')"))

# 花括号必须配平（拼串时最容易漏一个）
run("_G.BAD3 = {}")
run("""
  local function bal(arr, tag)
    for i = 1, #arr do
      local qy = arr[i].query
      local depth, bad = 0, false
      for j = 1, #qy do
        local ch = qy:sub(j, j)
        if ch == "{" then depth = depth + 1
        elseif ch == "}" then depth = depth - 1
          if depth < 0 then bad = true end
        end
      end
      if bad or depth ~= 0 then _G.BAD3[#_G.BAD3 + 1] = tag .. "#" .. i end
    end
  end
  bal(_G.LV, "library")
  bal(_G.CV, "chapter")
  bal(_G.PV, "pages")
""")
ok("L6 ★ 每条变体的花括号配平（拼串漏一个就会得到语法错）",
   val("#_G.BAD3") == 0, s("table.concat(_G.BAD3, ', ')"))

# ---------------------------------------------------------------------------
# ★★ L7~ 元级不变量：这几条钉的是**本次实机上真实发生过的失效**，
#   而不是某个具体字段名。以后任何人动阶梯，只要碰到下面任一条就会立刻红。
# ---------------------------------------------------------------------------

# L7 ★★★ 任何变体里都不许出现 `limit`。
#   GraphQL 的 mangas/chapters **没有 limit 这个参数**（真名 first / last / offset）。
#   拼出 `limit 200` 时缺一个冒号，服务端回
#       Invalid syntax with offending token '200' at line 1 column 57
#   阶梯把"语法错"当成"这条变体不行"，一路降级到
#       { mangas { nodes { id title } } }
#   —— 那条**语法完全合法、语义是"全站目录"**，于是在它上面命中了。
#   表现：书架 26 本，界面写「漫画库（14504 本）」，而且**一句错都不报**。
run("_G.LIM = {}")
run("""
  local function scan(arr, tag)
    for i = 1, #arr do
      if arr[i].query:find("limit", 1, true) then
        _G.LIM[#_G.LIM + 1] = tag .. "#" .. i
      end
    end
  end
  scan(_G.LV, "library")
  scan(_G.CV, "chapter")
  scan(_G.PV, "pages")
""")
ok("L7 ★★★ 任何变体里都不许出现 limit（GraphQL 没这个参数，拼错会静默降级成「全站目录」）",
   val("#_G.LIM") == 0, s("table.concat(_G.LIM, ', ')"))

# L8 ★★★ 书架变体必须**全部排在**目录变体之前，且首选就是书架。
#   顺序反了，或者书架变体被删掉，库列表就会去读全站目录 ——
#   用户看到的是**一整个 B 站的目录**（14504 本），而不是自己的书架。
run("_G.ORD = {}")
run("""
  local seen_catalog = false
  for i = 1, #_G.LV do
    local v = _G.LV[i]
    if v.scope == "catalog" then seen_catalog = true end
    if seen_catalog and v.scope ~= "catalog" then
      _G.ORD[#_G.ORD + 1] = "书架变体被排到了目录变体后面 #" .. i
    end
  end
  if _G.LV[1].scope ~= "library" then _G.ORD[#_G.ORD + 1] = "首选不是书架" end
  local nlib, ncat = 0, 0
  for i = 1, #_G.LV do
    if _G.LV[i].scope == "library" then nlib = nlib + 1
    elseif _G.LV[i].scope == "catalog" then ncat = ncat + 1 end
  end
  if nlib == 0 then _G.ORD[#_G.ORD + 1] = "一条书架变体都没有" end
  if ncat == 0 then _G.ORD[#_G.ORD + 1] = "一条目录兜底都没有（那服务端不认 inLibrary 时就没路可走）" end
""")
ok("L8 ★★★ 书架变体全部排在目录变体之前，且书架/目录两条路都在",
   val("#_G.ORD") == 0, s("table.concat(_G.ORD, '; ')"))

# L9 ★★ 每条 library 变体都必须带 scope 标记。
#   没有标记就没法在报告里说清"这次读的是哪一个" —— 降级就又变成静默的了。
run("_G.NOSCOPE = {}")
run("""
  for i = 1, #_G.LV do
    local s = _G.LV[i].scope
    if s ~= "library" and s ~= "catalog" then
      _G.NOSCOPE[#_G.NOSCOPE + 1] = "#" .. i .. "=" .. tostring(s)
    end
  end
""")
ok("L9 ★★ 每条 library 变体都标了 scope（降级必须能被报告出来）",
   val("#_G.NOSCOPE") == 0, s("table.concat(_G.NOSCOPE, ', ')"))

# L10 ★★ 章节阶梯里，无分页参数的内嵌形态必须排在带 first 的根字段形态之前。
#   MangaType.chapters 实测**没有分页参数**、返回全量（777/777 章都不截断），
#   所以它是最不容易出错的那条；根字段那条恰恰被 limit 坑过。
run("_G.ORDC = {}")
run("""
  local first_nested, first_root = nil, nil
  for i = 1, #_G.CV do
    local qy = _G.CV[i].query
    local nested = qy:find("manga(id: 5) { chapters", 1, true) ~= nil
    local root   = qy:find("chapters(", 1, true) ~= nil
    if nested and not first_nested then first_nested = i end
    if root   and not first_root   then first_root   = i end
  end
  if not first_nested then _G.ORDC[#_G.ORDC + 1] = "没有内嵌形态" end
  if not first_root   then _G.ORDC[#_G.ORDC + 1] = "没有根字段形态" end
  if first_nested and first_root and first_nested > first_root then
    _G.ORDC[#_G.ORDC + 1] = "根字段排到了内嵌前面"
  end
""")
ok("L10 ★★ 章节首选「内嵌取」（无分页参数、不截断），根字段垫后",
   val("#_G.ORDC") == 0, s("table.concat(_G.ORDC, '; ')"))

# L11 ★★ 页阶梯的首选必须带 format（不带 format 服务端就吐 WebP，本机解不了）。
ok("L11 ★★ 页阶梯首选带 format: \"image/jpeg\"（否则每一页都是 WebP，P0-4 直接卡死）",
   'format: "image/jpeg"' in s("_G.PV[1].query"), s("_G.PV[1].query")[:115])

print()
print("=" * 88)
print("场景 M：边界与健壮性")
print("=" * 88)

# 没有 base 就跑
run("_G.NB = API.new{}")
# ★ 解包位置要看清：graphql 返回 (ok, data, err, meta) —— 错误在**第三**位。
#   写成 `_G.NOK, _G.NE = ...` 拿到的是 (ok, data)，NE 恒为 nil，
#   于是断言只会说"原因不对"，把方向指向错误的地方。
run("_G.NOK, _, _G.NE = _G.NB:graphql('{ x }')")
eq("M1 没设服务端地址 -> 失败而不是崩", val("_G.NOK"), False)
ok("M2 原因说明是「还没有服务端地址」", "地址" in s("_G.NE"), s("_G.NE")[:60])

# base 结尾斜杠归一
run("_G.NB2 = API.new{ base = 'http://h:4567/' }")
eq("M3 ★ base 结尾的 / 被归一（否则会拼出 //api/graphql）",
   s("_G.NB2.base"), "http://h:4567")

# abs_url 对 nil / 空串
run("_G.A1 = _G.NB2:abs_url(nil)\n_G.A2 = _G.NB2:abs_url('')")
eq("M4 abs_url(nil) 返回 nil", s("_G.A1"), "<nil>")
eq("M5 abs_url('') 返回空串", s("_G.A2"), "")

# 服务端返回 200 + 空 body
reset()
newc()
rule("emptybody", q("{ x }"), reply(200, ""))
run("_G.EOK, _, _G.EE = _G.C:graphql('{ x }')")
eq("M6 空 body -> 失败（不是崩）", val("_G.EOK"), False)
ok("M7 原因提到 JSON", "JSON" in s("_G.EE"), s("_G.EE")[:60])

# data 里字段是 null -> Lua nil（不是哨兵），这样 if not t.x 才成立
reset()
newc()
rule("nullf", q("{ manga(id: 5)"),
     reply(200, '{"data":{"manga":null}}'))
run("_G.MOK, _G.MD, _G.ME = _G.C:manga(5)")
eq("M8 ★ manga 为 null 时判为失败（对象字段的 null 解成 nil，哨兵会让它永远为真）",
   val("_G.MOK"), False)
eq("M9 而且会继续试下一条变体（发了 3 次）", val("#_G.CALLS"), 3)
ok("M10 原因里说明是「不是对象」", "不是对象" in s("_G.ME"), s("_G.ME")[:80])

# 超时被传下去
reset()
newc(timeout=9)
rule("t", q("{ x }"), reply(200, '{"data":{}}'))
run("_G.C:graphql('{ x }')")
eq("M11 超时参数确实传到了 net 层", val("_G.CALLS[1].timeout"), 9)

# 日志要能记录但绝不能崩：内容里带 % 
reset()
newc()
run("_G.PRESET_SCHEMA(_G.C)")
rule("v1", q("mangas(condition: {inLibrary: true}"), reply(200, LIB_OK))
run("_G.C:library()")
run("_G.C:_log('进度 50% 完成，格式 %s %d 都不该被解释')")
ok("M12 ★★ 日志里有 % 也不会崩（前面已修过同源的 bug，这里守住）",
   val("#_G.LINES") >= 0, "")
run("_G.LASTLINE = _G.LINES[#_G.LINES]")
eq("M13 而且原样记录了", s("_G.LASTLINE"),
   "进度 50% 完成，格式 %s %d 都不该被解释")

print()
print("=" * 88)
print("场景 N：服务端宣告 WWW-Authenticate: Basic 时走 Basic 快路")
print("=" * 88)
# ★ 来源：2026-09-20 18:54 实机取证。本机服务端对 /api/graphql 的匿名请求回的是
#     401 + `WWW-Authenticate: Basic`（= Suwayomi 的 authMode = BASIC_AUTH）。
#     老顺序会先拿三次表单 POST 去撞 —— 那种配置下**必然拿不到 Set-Cookie**，
#     于是白白多三次阻塞往返；在掌机上就是用户实打实多等几秒。

# ★★ 这里必须用 reply_h（它内部走 lua_tbl，把 dict 转成 `["k"] = v`）。
#   我第一版手写了 `{"WWW-Authenticate": "..."}` —— 那是 **JSON** 写法，
#   Lua 的表字面量只认 `=`，报出来是 `'}' expected near ':'`，
#   看着像别处坏了（lua_tbl 的 docstring 早就写着这个坑，还是踩了）。
PROBE_NOAUTH = '_G.AND(_G.MATCH_Q([==[{ __schema { queryType { name }]==]), _G.NOAUTH)'
DEAD_FORM = '_G.MATCH_KIND("form")'


def nform():
    """统计这一轮发了几次表单 POST"""
    run("_G.NF = 0\n"
        "for i = 1, #_G.CALLS do "
        "if _G.CALLS[i].kind == 'form' then _G.NF = _G.NF + 1 end end")
    return val("_G.NF")


# N1/N2 探针把 WWW-Authenticate 抓出来
reset()
run("_G.ENV.RGDS_USER = 'admin'\n_G.ENV.RGDS_PASS = 'hunter2'")
newc()
rule("probe", q("{ __schema { queryType { name }"),
     reply_h(401, "Unauthorized", {"WWW-Authenticate": "Basic realm=Suwayomi"}))
run("_G.NEED, _G.WHY, _G.WWW = _G.C:probe_auth()")
eq("N1 401 仍然判为「需要登录」", val("_G.NEED"), True)
ok("N2 ★ 探针把 WWW-Authenticate 抓下来了（这就是「服务端要什么」的答案）",
   "Basic" in s("_G.WWW"), s("_G.WWW"))

# N3~N6 宣告 Basic -> 走快路，连表单都不碰
reset()
newc()
rule("probe", PROBE_NOAUTH,
     reply_h(401, "Unauthorized", {"WWW-Authenticate": "Basic realm=Suwayomi"}))
rule("basic-ok", '_G.HASAUTH',
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
rule("dead-form", DEAD_FORM, '_G.REPLY_FAIL("401")')
run("_G.LOK, _G.LI = _G.C:login()")
eq("N3 宣告 Basic 时登录成功", val("_G.LOK"), True)
eq("N4 how=basic", s("_G.LI.how"), "basic")
eq("N5 ★★ 总共只发 2 次请求（1 探针 + 1 Basic），不是 5 次", val("#_G.CALLS"), 2)
eq("N6 ★★ 一次表单 POST 都没发（老顺序会先撞三次）", nform(), 0)

# N7 服务端没宣告 Basic -> 老行为一字不变
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
rule("login-ok", path("/login"),
     reply_h(302, "", {"Set-Cookie": "JSESSIONID=s1; Path=/"}))
run("_G.LOK, _G.LI = _G.C:login()")
eq("N7 ★ 没宣告 Basic 时行为不变（还是先表单登录）",
   s("_G.LI.candidate"), "POST /login")

# N8/N9 宣告了 Basic 但 Basic 也不通 -> 退回表单，不放弃
reset()
newc()
rule("probe", PROBE_NOAUTH,
     reply_h(401, "no", {"WWW-Authenticate": "Basic realm=Suwayomi"}))
rule("basic-fail", '_G.HASAUTH', '_G.REPLY_FAIL("401")')
rule("login-ok", path("/login"),
     reply_h(200, "ok", {"Set-Cookie": "S=1; Path=/"}))
run("_G.LOK, _G.LI = _G.C:login()")
eq("N8 ★★ 宣告了 Basic 但 Basic 也不通时仍退回表单（不放弃）", val("_G.LOK"), True)
eq("N9 命中的是表单候选", s("_G.LI.candidate"), "POST /login")

# N10/N11 头名与 scheme 大小写不敏感
reset()
newc()
rule("probe", PROBE_NOAUTH,
     reply_h(401, "no", {"www-authenticate": "basic realm=x"}))
rule("basic-ok", '_G.HASAUTH',
     reply(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}'))
rule("dead-form", DEAD_FORM, '_G.REPLY_FAIL("401")')
run("_G.LOK, _G.LI = _G.C:login()")
eq("N10 ★ 小写 basic / 小写头名也认（HTTP 头名与 scheme 都大小写不敏感）",
   s("_G.LI.how"), "basic")
eq("N11 而且确实没发表单", nform(), 0)

# N12 宣告的是 Bearer -> 不走 Basic 快路
reset()
newc()
rule("probe", PROBE_NOAUTH,
     reply_h(401, "no", {"WWW-Authenticate": "Bearer"}))
rule("login-ok", path("/login"),
     reply_h(200, "ok", {"Set-Cookie": "S=1; Path=/"}))
run("_G.LOK, _G.LI = _G.C:login()")
eq("N12 ★ 宣告的是 Bearer 时不走 Basic 快路（先按表单试）",
   s("_G.LI.candidate"), "POST /login")

# N13~N15 缺凭据时把「往哪写」直接写进错误里
reset()
run("_G.ENV.RGDS_USER = nil\n_G.ENV.RGDS_PASS = nil")
run("pcall(os.remove, string.format('%s/auth.txt', _G.ENV.RGDS_TT_ROOT))")
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
run("_G.LOK, _G.LI = _G.C:login()")
eq("N13 没凭据还是失败", val("_G.LOK"), False)
ok("N14 ★★ 错误里直接给出「往哪写」—— auth.txt（用户没法敲命令，只能看这句）",
   "auth.txt" in s("_G.LI.why"), s("_G.LI.why")[:130])
ok("N15 并说明服务端要的是 HTTP Basic 认证",
   "Basic" in s("_G.LI.why"), s("_G.LI.why")[:130])
run("_G.ENV.RGDS_USER = 'admin'\n_G.ENV.RGDS_PASS = 'hunter2'")

# N16 WWW-Authenticate 缺失（reply 不给 hdrs）时不能崩
reset()
newc()
rule("probe", q("{ __schema { queryType { name }"), reply(401, "no"))
run("_G.NEED2, _G.WHY2, _G.WWW2 = _G.C:probe_auth()")
eq("N16 ★ 没有 WWW-Authenticate 时返回 nil 而不是崩", s("_G.WWW2"), "<nil>")
eq("N17 但仍然正确判为「需要登录」", val("_G.NEED2"), True)

print()
print("=" * 88)
print("场景 O：页查询的超时 —— P0-4「一点进去就失败」的直接原因")
print("=" * 88)
# ★★★ 取证来源：2026-09-20 本机服务端实测（192.0.2.10:4567，都走首选变体）
#       已下载的章节       -> 0.02s        （服务端读本地文件）
#       **没下载**的章节   -> 2.03s / 6.81s / 7.08s（服务端当场去源站抓，页数越多越慢）
#   而 fetchChapterPages 原先走的是**通用**那 6s —— 正好卡在中间。
#   书架里 26 本有 25 本没下载，所以"点进去加载不出来"是常态而不是偶发。
#   这条一旦回归，现象是"接口看着全写错了"，其实只是**没等够**。
#   （同批实测：777 章的取章节查询 0.01~0.07s、内省 0.01~0.02s —— 那两条 6s 够，别动。）

run("_G.PT = API.PAGES_TIMEOUT\n_G.TT = API.TIMEOUT")
ok("O1 ★★ 存在单独的长超时 M.PAGES_TIMEOUT，且明显大于通用超时",
   val("_G.PT") is not None and val("_G.PT") > val("_G.TT"),
   "PAGES_TIMEOUT=%s  TIMEOUT=%s" % (val("_G.PT"), val("_G.TT")))
ok("O2 ★ 至少要盖得住实测最慢那次（7.08s），留出余量",
   val("_G.PT") is not None and val("_G.PT") >= 15,
   "PAGES_TIMEOUT=%s" % val("_G.PT"))

# O3/O4 真的传到 net 层，而且是长超时
reset()
newc(timeout=2)
rule("pg", q("fetchChapterPages"), reply(200, PAGES_OK))
run("_G.C:chapter_pages(11, { retries = 1 })")
eq("O3 ★★ 页查询真的用上了长超时（不是客户端默认那 2s）",
   val("_G.CALLS[1].timeout"), val("API.PAGES_TIMEOUT"))
ok("O4 ★ 且确实不是通用超时",
   val("_G.CALLS[1].timeout") != val("_G.C.timeout"),
   "用了 %s，客户端默认 %s" % (val("_G.CALLS[1].timeout"), val("_G.C.timeout")))

# O5 别的查询**不**跟着变慢（长超时只给页查询，别撒得到处都是）
reset()
newc(timeout=2)
run("_G.PRESET_SCHEMA(_G.C)")
rule("lib", q("mangas(condition: {inLibrary: true}"), reply(200, LIB_OK))
run("_G.C:library()")
eq("O5 ★ 书架查询仍然走通用超时（长超时不能被撒到其它查询上）",
   val("_G.CALLS[1].timeout"), 2)

# O6 单次覆盖
reset()
newc(timeout=2)
rule("pg", q("fetchChapterPages"), reply(200, PAGES_OK))
run("_G.C:chapter_pages(11, { retries = 1, timeout = 7 })")
eq("O6 opts.timeout 可以单次覆盖", val("_G.CALLS[1].timeout"), 7)

# O7~O9 ★★ 传输层失败要**立刻停**：5 条变体各等 30s = 150s，掌机上就是"卡死不动"
reset()
newc(timeout=2)
rule("netdead", '_G.MATCH_KIND("json")', '_G.REPLY_FAIL("timeout")')
run("_G.SLEPT = {}\nAPI.set_sleep(function(s) _G.SLEPT[#_G.SLEPT+1] = s end)")
run("_G.LOK, _, _G.LE = _G.C:chapter_pages(11, { retries = 3, wait = 0.01 })")
eq("O7 ★★ 传输层失败（status=nil）时立刻停：只发 1 次请求，不是 5 次",
   val("#_G.CALLS"), 1)
eq("O8 也不重试（连不上就是连不上，等也没用）", val("#_G.SLEPT"), 0)
eq("O9 而且报的是失败，不是谎报成功", val("_G.LOK"), False)
run("API.set_sleep(nil)")

# O10 对照：schema 层的错（HTTP 200 + errors）**仍然**要把阶梯走完
reset()
newc(timeout=2)
rule("allbad", '_G.MATCH_KIND("json")', reply_json_obj(200, gql_err("no such field")))
run("_G.LOK, _, _ = _G.C:chapter_pages(11, { retries = 3 })")
#   ★ 页阶梯是 pages_variants（5 条），不是 chapters 那个 8 条的阶梯 ——
#     写错函数会让期望值凭空变 8，看着像"少走了 3 条"。
eq("O10 ★ 对照：schema 层的错还是要走完全部变体（早停别做过头）",
   val("#_G.CALLS"), val("#API.pages_variants(11, API.PAGE_FORMAT)"))

# O11~O13 ★★ retryable：告诉调用方"这次失败再试有没有可能好"
#   为什么要它：超时从 6s 提到 30s 之后，"服务端连不上"这条路径
#   若是被外层重试 4 次，就是 120 秒不动的画面（原来 24s）。
#   必须能把"硬失败"和"0 页（后台还在抓，值得等）"分开。
reset()
newc(timeout=2)
rule("netdead", '_G.MATCH_KIND("json")', '_G.REPLY_FAIL("timeout")')
run("_G.LOK, _, _, _G.LM = _G.C:chapter_pages(11, { retries = 1 })")
eq("O11 ★★ 超时/连不上 -> retryable=false（重试没意义，别让外层白等 4 轮）",
   deepv("_G.LM.retryable", "缺"), False)
eq("O12 确实失败了", val("_G.LOK"), False)

reset()
newc(timeout=2)
rule("zero", q("fetchChapterPages"),
     reply_json_obj(200, gql_ok({"fetchChapterPages": {"pages": []}})))
run("_G.SLEPT = {}\nAPI.set_sleep(function(s) _G.SLEPT[#_G.SLEPT+1] = s end)")
run("_G.LOK, _, _, _G.LM = _G.C:chapter_pages(11, { retries = 2, wait = 0 })")
eq("O13 ★★ 一路 0 页 -> retryable=true（服务端可能还在后台抓，值得再等一轮）",
   deepv("_G.LM.retryable", "缺"), True)
run("API.set_sleep(nil)")

reset()
newc(timeout=2)
rule("pg", q("fetchChapterPages"), reply(200, PAGES_OK))
run("_G.LOK, _, _, _G.LM = _G.C:chapter_pages(11, { retries = 1 })")
eq("O14 ★ 成功时也给出 retryable=false（调用方不必再试）",
   deepv("_G.LM.retryable", "缺"), False)
eq("O15 而且成功时 meta 里该有的都还在（别把字段挤掉）",
   deepv("_G.LM.format", "-"), "image/jpeg")

# ===========================================================================
# P 组（第二十三轮）：服务端错误**分类** + kotlin 堆栈瘦身
# ===========================================================================
# 卡上日志铁证（23:28-23:30 那次运行）：
#   !! 读取章节图片 失败：全部 5 条变体都失败：
#     #1 mutation fetchChapterPages(input{chapterId,format}) {pages chapter}
#        -> GraphQL 错误：Exception while fetching data (/fetchChapterPages)
#           : 請在插鍵設定中登入。
#              at kotlin.coroutines.jvm.internal.BaseContinuationImpl.resumeWith(...)
#              ...（约 50 行 kotlin/okhttp 栈）
#     #4 ... -> Validation error (MissingFieldArgument@[fetchChapterPages])
#     #5 ... -> Validation error (FieldUndefined@[chapter/pages])
# 两个毛病：
#   ① 那 50 行堆栈是**塞在 GraphQL 的 message 里**的 —— 原样走：
#      日志一次失败 40+ 行；**下屏**直接显示一坨 okhttp 栈。
#   ② 「請在插鍵設定中登入。」是**确定性**错误 —— 换查询串不会让人去登录，
#      却还在把 5 条变体走完。

P_LONG = ("Exception while fetching data (/fetchChapterPages) : "
          "請在插鍵設定中登入。\n"
          + "\n".join("\tat kotlin.coroutines.C%02d.run(F.kt:%d)" % (i, i)
                      for i in range(50)))
run("_G.P_LONG = [==[%s]==]" % P_LONG)

# --- 分类本身 ---------------------------------------------------------------
eq("P1 ★★★ 服务端说「請在插鍵設定中登入。」-> source_login"
   "（该引导去 WebUI 登录这个源，不是让用户反复点重试）",
   s("API.classify_error(_G.P_LONG)"), "source_login")
eq("P2 ★ 英文提示也认，且不吃大小写",
   s("API.classify_error([==[Unauthorized: please Log In]==])"), "source_login")
eq("P3 ★ 上游超时 -> upstream_timeout（这件事要在 WebUI 里**先下载**才治得好）",
   s("API.classify_error([==[Exception while fetching data : timeout]==])"),
   "upstream_timeout")
eq("P4 ★ 简体「登录」/「插件设置」也认（来源不同，繁简写法不一样）",
   s("API.classify_error([==[请在插件设置中登录]==])"), "source_login")
eq("P5 ★ 对照：schema 层的字段错**不许**被误判成上面两类（那才是客户端自己的事）",
   s("API.classify_error([==[Validation error (FieldUndefined@[chapter/pages])]==])"),
   "graphql")

# --- 堆栈瘦身 ---------------------------------------------------------------
reset()
newc(timeout=2)
rule("login", q("fetchChapterPages"), reply_json_obj(200, gql_err(P_LONG)))
run("_G.LOK, _, _G.LE, _G.LM = _G.C:chapter_pages(11, { retries = 1 })")
ok("P6 ★★★ 50 行 kotlin 堆栈不再原样进日志 / 下屏",
   len(s("_G.LE")) < 400 and "kotlin.coroutines" not in s("_G.LE"),
   "err %d 字节（服务端原文 %d 字节）" % (len(s("_G.LE")), len(P_LONG)))
ok("P7 ★ 但「人话」那第一行必须留着（砍过头用户还是不知道发生了什么）",
   "請在插鍵設定中登入" in s("_G.LE"), "…" + s("_G.LE")[-34:])
ok("P8 ★ 还要交代砍掉了多少（丢东西不能无声无息）",
   "堆栈" in s("_G.LE"), s("_G.LE")[-50:])

# --- 确定性错误：立刻收手 ---------------------------------------------------
reset()
newc(timeout=2)
rule("login", q("fetchChapterPages"),
     reply_json_obj(200, gql_err("Exception while fetching data : 請在插鍵設定中登入。")))
run("_G.LOK, _, _, _G.LM = _G.C:chapter_pages(11, { retries = 1 })")
eq("P9 ★★ 源没登录时立刻放弃 —— 换查询串不会让人去登录，别把 5 条变体走完",
   val("#_G.CALLS"), 1)
eq("P10 ★ 而且把 kind 透传给调用方（上层据此给对症的处置）",
   deepv("_G.LM.kind", "缺"), "source_login")

reset()
newc(timeout=2)
rule("tmo", q("fetchChapterPages"),
     reply_json_obj(200, gql_err("Exception while fetching data : timeout")))
run("_G.LOK, _, _, _G.LM = _G.C:chapter_pages(11, { retries = 1 })")
eq("P11 ★★ 上游超时同样立刻放弃（换查询串也不会让上游变快）",
   val("#_G.CALLS"), 1)
eq("P12 ★ kind 也对", deepv("_G.LM.kind", "缺"), "upstream_timeout")

# --- 末尾只念前 3 条 --------------------------------------------------------
reset()
newc(timeout=2)
rule("bad", '_G.MATCH_KIND("json")', reply_json_obj(200, gql_err("no such field")))
run("_G.LOK, _, _G.LE, _ = _G.C:chapter_pages(11, { retries = 1 })")
_PMSG = s("_G.LE")
ok("P13 ★★ 5 条变体都失败时只念前 3 条（全念 = 下屏一屏噪音："
   "实机那份 41KB 日志里近 300 行就是它）",
   _PMSG.count("#") == 3 and "另有 2 条" in _PMSG,
   "念了 %d 条" % _PMSG.count("#"))

print()
print("=" * 88)
total = len(results)
failed = [r for r in results if not r[0]]
print(f"合计 {total} 项，失败 {len(failed)} 项")
if failed:
    print()
    for _, name, detail in failed:
        print(f"  FAIL  {name}  {detail}")
print("=" * 88)
sys.exit(1 if failed else 0)
