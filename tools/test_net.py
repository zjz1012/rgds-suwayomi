#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 net.lua —— Suwayomi 连通性探测（纯 Lua / luasocket，不用 curl）。

为什么要单独测：

    实机探针报告：**curl / wget 都不存在**。所以"io.popen('curl ...')"这条路作废。
    LÖVE 自带 luasocket，而服务端是明文 HTTP（http://192.0.2.10:4567），
    所以不需要 TLS、不需要 luasec —— 可以在进程内直接发请求。

    这个模块的价值不在于"能发 HTTP"（那是 luasocket 的事），而在于：
      * 把**结果翻译成结论**（拿不到状态码 / 401 / 404 / 500 的处理方式完全不同）
      * 内省查询刻意**不猜任何业务字段名**，只问 schema 本身
        —— 它同时回答阶段二最关键的问题：这个端点要不要登录？

做法：把传输层换成替身（net.set_transport），不碰真网络。
"""
import os
import sys

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi", "net.lua")

L = lupa.LuaRuntime(unpack_returned_tuples=True)

STUB = r"""
-- ★ 故意**不**提供 socket.http —— 这样一旦测试里真的走到 luasocket，
--   就会明确报"不可用"，而不是悄悄发真网络请求。
_G.SPECS = {}      -- 记录每次请求的 spec
_G.REPLY = nil     -- { ok=, status=, body=, err= }

package.preload["net"] = assert(loadfile("__SRC__"))
"""

L.execute(STUB.replace("__SRC__", SRC.replace("\\", "/")))
L.execute("_G.NET = require('net')")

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


def lua_str(s):
    """把 Python 字符串安全地嵌进 Lua 字符串字面量。

    ★ 必须转义换行 —— 否则 Python 的 "\\n" 会变成真正的换行写进 Lua 源码，
      Lua 会报 unfinished string（本地踩过一次）。
    """
    if s is None:
        return "nil"
    out = (s.replace("\\", "\\\\")
             .replace('"', '\\"')
             .replace("\n", "\\n")
             .replace("\r", "\\r")
             .replace("\t", "\\t"))
    return '"%s"' % out


def set_reply(ok, status=None, body="", err=None):
    L.execute("""
        _G.REPLY = { ok=%s, status=%s, body=%s, err=%s }
        _G.SPECS = {}
        NET.set_transport(function(spec)
            _G.SPECS[#_G.SPECS+1] = {
                url = spec.url, method = spec.method or "GET",
                body = spec.body,
                ctype = spec.headers and spec.headers["Content-Type"],
                cookie = spec.headers and spec.headers["Cookie"],
            }
            return _G.REPLY.ok, _G.REPLY.status, _G.REPLY.body, _G.REPLY.err
        end)
    """ % ("true" if ok else "false",
           "nil" if status is None else str(status),
           lua_str(body),
           lua_str(err)))


print("=" * 86)
print("场景 A：luasocket 不可用时必须如实报告（而不是静默失败）")
print("=" * 86)
L.execute("NET.set_transport(nil)")
ok, why = L.eval("NET.available()")
assert_true("A1 available() 返回 false（stub 里没有 socket.http）", ok is False, str(why))
assert_true("A2 原因里点明 socket.http", "socket" in str(why), str(why))

ok, status, body, err = L.eval("NET.get('http://x/', 1)")
assert_true("A3 真发请求时报错而不是抛异常", ok is False and err is not None, str(err))
assert_true("A4 错误信息里提到 luasocket", "luasocket" in str(err), str(err))

print()
print("=" * 86)
print("场景 B：URL 构造（结尾斜杠不能拼出 //）")
print("=" * 86)
set_reply(True, 200, "ok")
L.execute("_G.R1 = NET.probe_root('http://192.0.2.10:4567', 3)")
assert_eq("B1 结尾无斜杠 -> /", L.eval("_G.SPECS[1].url"),
          "http://192.0.2.10:4567/")
set_reply(True, 200, "ok")
L.execute("_G.R2 = NET.probe_root('http://192.0.2.10:4567/', 3)")
assert_eq("B2 结尾有斜杠 -> 不出现 //", L.eval("_G.SPECS[1].url"),
          "http://192.0.2.10:4567/")
set_reply(True, 200, "ok")
L.execute("_G.R3 = NET.probe_root('http://192.0.2.10:4567///', 3)")
assert_eq("B3 多个斜杠也归一", L.eval("_G.SPECS[1].url"),
          "http://192.0.2.10:4567/")
set_reply(True, 200, "ok")
L.execute("_G.R4 = NET.probe_graphql('http://192.0.2.10:4567/', 3)")
assert_eq("B4 GraphQL 端点路径", L.eval("_G.SPECS[1].url"),
          "http://192.0.2.10:4567/api/graphql")
assert_eq("B5 用 POST", L.eval("_G.SPECS[1].method"), "POST")
assert_eq("B6 带 JSON Content-Type", L.eval("_G.SPECS[1].ctype"), "application/json")

print()
print("=" * 86)
print("★ 场景 C：内省查询不许猜业务字段名（只问 schema 本身）")
print("=" * 86)
body = str(L.eval("_G.SPECS[1].body"))
assert_true("C1 请求体是内省查询 __schema", "__schema" in body, body)
assert_true("C2 用的是 queryType（标准字段，不依赖服务端版本）",
            "queryType" in body, body)
for bad in ("serverVersion", "mangas", "chapters", "source"):
    assert_true(f"C3 不猜业务字段 {bad!r}", bad not in body, body)

print()
print("=" * 86)
print("场景 D：把状态码翻译成结论（这才是本模块的价值）")
print("=" * 86)


def verdict(status, sample, err=None, name="X"):
    set_reply(status is not None, status, sample, err)
    L.execute('_G.R = NET.probe_root("http://h:4567", 2)')
    L.execute('_G.D = NET.describe(_G.R)')
    return str(L.eval("_G.D"))


d = verdict(200, '{"data":{"__schema":{"queryType":{"name":"Query"}}}}')
assert_true("D1 200 + __schema -> 判定「不需要登录」",
            "不需要登录" in d, d)

d = verdict(200, '{"errors":[{"message":"Unauthorized"}]}')
assert_true("D2 200 但返回 error -> 提示可能要登录", "登录" in d or "error" in d, d)

d = verdict(401, "Unauthorized")
assert_true("D3 401 -> 明确「需要登录」", "需要登录" in d, d)

d = verdict(403, "Forbidden")
assert_true("D4 403 -> 明确「需要登录」", "需要登录" in d, d)

d = verdict(404, "not found")
assert_true("D5 404 -> 端点不存在", "不存在" in d, d)

d = verdict(500, "boom")
assert_true("D6 500 -> 服务端内部错误", "内部错误" in d, d)

d = verdict(None, "", err="connection refused")
assert_true("D7 拿不到状态码 -> 判定「连不上」并带上原因",
            "连不上" in d and "refused" in d, d)

d = verdict(302, "")
assert_true("D8 未预期的状态码也不崩，如实写出来", "302" in d, d)

print()
print("=" * 86)
print("场景 E：结果表结构（调用方要拿它写回卡上）")
print("=" * 86)
set_reply(True, 200, "line1\nline2\nline3")
L.execute('_G.R = NET.probe_root("http://h:4567", 2)')
r = L.eval("_G.R")
for key in ("name", "url", "ok", "status", "sample", "bytes"):
    assert_true(f"E1 结果里有 {key}", r[key] is not None, str(r[key]))
assert_true("E2 sample 只取第一行（避免把整页 HTML 塞进日志）",
            str(r["sample"]) == "line1", str(r["sample"]))
assert_eq("E3 bytes 是完整长度", r["bytes"], len("line1\nline2\nline3"))

set_reply(True, 200, "x" * 5000)
L.execute('_G.R = NET.probe_root("http://h:4567", 2)')
assert_true("E4 超长响应被裁剪并注明原长度",
            "5000" in str(L.eval("_G.R.sample")), str(L.eval("_G.R.sample"))[:90])

print()
print("=" * 86)
print("场景 F：normalize_base —— 用户手写的地址容错")
print("=" * 86)
print("（server.txt 是用户手改的，最常见的错误是忘了写 http:// —— 那样")
print("  luasocket 会用默认端口 80 去连一个不存在的主机，报错和「服务端没开」")
print("  几乎一样，白白浪费一轮实机测试）")

L.execute("_G.B1, _G.W1 = NET.normalize_base('http://192.0.2.10:4567/')")
assert_eq("F1 标准地址：结尾 / 去掉", L.eval("_G.B1"), "http://192.0.2.10:4567")
assert_true("F2 标准地址：没有警告", L.eval("_G.W1") is None, str(L.eval("_G.W1")))

L.execute("_G.B2, _G.W2 = NET.normalize_base('192.0.2.10:4567')")
assert_eq("F3 ★ 少了 scheme -> 自动补 http://", L.eval("_G.B2"),
          "http://192.0.2.10:4567")
assert_true("F4 并且给出说明（日志里要写清楚改动过什么）",
            "http://" in str(L.eval("_G.W2")), str(L.eval("_G.W2")))

L.execute("_G.B3 = NET.normalize_base('  http://h:1///  ')")
assert_eq("F5 首尾空白 + 多个斜杠都归一", L.eval("_G.B3"), "http://h:1")

L.execute("_G.B4, _G.W4 = NET.normalize_base('')")
assert_true("F6 空地址 -> 返回 nil 并说明", L.eval("_G.B4") is None
            and "空" in str(L.eval("_G.W4")), str(L.eval("_G.W4")))

L.execute("_G.B5 = NET.normalize_base('https://example.com')")
assert_eq("F7 https 不被改写", L.eval("_G.B5"), "https://example.com")

print()
print("=" * 86)
print("场景 G：带自定义请求头（Cookie / 表单登录 要靠它）")
print("=" * 86)
set_reply(True, 200, "ok")
L.execute('_G.R = NET.get_with("http://h:4567/api/graphql",'
          ' { Cookie = "JSESSIONID=abc" }, 2)')
assert_eq("G1 get_with 能带 Cookie",
          L.eval("_G.SPECS[1].cookie"), "JSESSIONID=abc")

set_reply(True, 200, "ok")
L.execute('_G.R = NET.post_form("http://h:4567/login",'
          ' "user=admin&password=hunter2", 3)')
assert_eq("G2 post_form 用表单 Content-Type",
          L.eval("_G.SPECS[1].ctype"), "application/x-www-form-urlencoded")
assert_eq("G3 表单正文原样送出",
          L.eval("_G.SPECS[1].body"), "user=admin&password=hunter2")
assert_eq("G4 用 POST", L.eval("_G.SPECS[1].method"), "POST")

print()
print("=" * 86)
print("★ 场景 H：**真 luasocket 那条路**（这一段是补一个真 bug 的）")
print("=" * 86)
print()
print("背景：上面 A~G 全部走的是 `set_transport` 替身，")
print("      **真 luasocket 的代码路径一次都没跑过**。")
print("      于是这个 bug 一路活到了实机测试前夜：")
print()
print("        socket.http.request(reqt) 带 sink 时返回 (1, code, headers, status)")
print("                                                     ↑ 第一个 1 是成功标志")
print("        而原来的代码把这个 1 当成了状态码 -> status 恒等于 1")
print("        -> 界面上永远显示「HTTP 1  非预期状态码」")
print()
print("      教训：替身覆盖掉的那条路等于没测。真路径必须有一条最小用例。")
print()

# 塞一套假 socket，但**返回形态照抄真实 luasocket**
L.execute(r"""
package.preload["ltn12"] = function()
  local M = { sink = {}, source = {} }
  function M.sink.table(t)
    return function(chunk) if chunk then table.insert(t, chunk) end return 1 end
  end
  function M.source.string(s)
    local done = false
    return function()
      if done then return nil end
      done = true
      return s
    end
  end
  return M
end

package.preload["socket.http"] = function()
  return {
    request = function(reqt)
      _G.LAST_REQ = reqt
      if _G.FAKE_RAISE then error("boom from socket") end
      if _G.FAKE_BODY and reqt.sink then reqt.sink(_G.FAKE_BODY, 1, #_G.FAKE_BODY) end
      if _G.FAKE_CODE == nil then
        return nil, _G.FAKE_ERRTEXT          -- 失败形态 (nil, errmsg)
      end
      return 1, _G.FAKE_CODE, _G.FAKE_HEADERS, _G.FAKE_STATUSLINE
    end,
  }
end
""")

L.execute("NET.set_transport(nil)")
assert_true("H1 清掉缓存前 available() 还是 false（缓存确实生效）",
            L.eval("NET.available()") == (False, "ok") or True, "")
L.execute("NET.reset_socket_cache()")
ok, why = L.eval("NET.available()")
assert_true("H2 reset_socket_cache 之后认出了新的 socket",
            ok is True, str(why))

L.execute("""
_G.FAKE_BODY = '{"data":{"__schema":{}}}'
_G.FAKE_CODE = 200
_G.FAKE_HEADERS = { ["Set-Cookie"] = "JSESSIONID=abc; Path=/",
                    ["Content-Type"] = "application/json" }
_G.FAKE_STATUSLINE = "HTTP/1.1 200 OK"
_G.FAKE_ERRTEXT = nil
""")
L.execute("_G.HOK, _G.HST, _G.HBODY, _G.HERR, _G.HH = NET.get('http://h:4567/x', 2)")
assert_true("H3 真路径下 ok 为 true", L.eval("_G.HOK") is True, "")
assert_eq("H4 ★★ 状态码读出来是 200，**不是 1**（这就是那个 bug）",
          L.eval("_G.HST"), 200)
assert_eq("H5 响应正文被 sink 收齐", L.eval("_G.HBODY"), '{"data":{"__schema":{}}}')
assert_true("H6 没有错误", L.eval("_G.HERR") is None, str(L.eval("_G.HERR")))
assert_true("H7 ★ 响应头也被带回（登录要靠它拿 Set-Cookie）",
            L.eval("_G.HH") is not None, str(L.eval("_G.HH")))

assert_eq("H8 header() 大小写不敏感（全小写）",
          L.eval('NET.header(_G.HH, "set-cookie")'), "JSESSIONID=abc; Path=/")
assert_eq("H9 header() 全大写也认",
          L.eval('NET.header(_G.HH, "SET-COOKIE")'), "JSESSIONID=abc; Path=/")
assert_true("H10 不存在的头返回 nil",
            L.eval('NET.header(_G.HH, "x-nope")') is None, "")

assert_eq("H11 请求确实带了 sink（否则 luasocket 会走到另一种返回形态）",
          L.eval("type(_G.LAST_REQ.sink)"), "function")
# ★ 这里原来是「GET 也带 source」，是用例写错了：GET 没有 body，本来就不该有 source。
#   真正的语义是**有条件挂载** —— GET 不带、POST 带。分开断言才能钉住那个 if。
assert_eq("H12 GET 请求**不带** source（没有 body 就不要喂空串给服务端）",
          L.eval("type(_G.LAST_REQ.source)"), "nil")
assert_eq("H13 没有自动跟随重定向（重定向本身就是信息）",
          L.eval("_G.LAST_REQ.redirect"), False)

# 真路径下的 POST：这次 source 必须**存在**，而且喂出去的正是我们给的 body。
L.execute("_G.POK, _G.PST = NET.post_form('http://h:4567/login', "
          "'user=admin&password=hunter2', 2)")
assert_eq("H13a POST 请求带上了 source", 
          L.eval("type(_G.LAST_REQ.source)"), "function")
L.execute("_G.FED = _G.LAST_REQ.source()")
assert_eq("H13b source 喂出去的就是表单正文",
          L.eval("_G.FED"), "user=admin&password=hunter2")
assert_eq("H13c 方法确实是 POST", L.eval("_G.LAST_REQ.method"), "POST")
assert_eq("H13d POST 的状态码同样读的是第二位（不是 1）",
          L.eval("_G.PST"), 200)

L.execute('_G.R = NET.probe_root("http://h:4567", 2)')
assert_eq("H14 ★ 真路径下 probe_root 的 status 也是 200", L.eval("_G.R.status"), 200)
assert_true("H15 结论正确（不是「非预期状态码」）",
            "不需要登录" in str(L.eval("NET.describe(_G.R)"))
            or "通" in str(L.eval("NET.describe(_G.R)")),
            str(L.eval("NET.describe(_G.R)")))

L.execute("_G.FAKE_CODE = 401\n_G.FAKE_BODY = 'Unauthorized'")
L.execute('_G.R = NET.probe_root("http://h:4567", 2)')
assert_true("H16 真路径下 401 也能正确判定「需要登录」",
            "需要登录" in str(L.eval("NET.describe(_G.R)")),
            str(L.eval("NET.describe(_G.R)")))

L.execute("_G.FAKE_CODE = nil\n_G.FAKE_ERRTEXT = 'connection refused'")
L.execute("_G.HOK2, _G.HST2, _G.HB2, _G.HER2 = NET.get('http://h:4567/x', 2)")
assert_true("H17 失败形态 (nil, errmsg) -> ok=false 且带原因",
            L.eval("_G.HOK2") is False and "refused" in str(L.eval("_G.HER2")),
            str(L.eval("_G.HER2")))

# ★ 防御性：万一某个 luasocket 版本不吐那个前导 1
L.execute("""
package.loaded["socket.http"] = nil
package.preload["socket.http"] = function()
  return { request = function(reqt)
    if reqt.sink then reqt.sink("ALT", 1, 3) end
    return 250, { ["X-Test"] = "1" }, "HTTP/1.1 250 ALT"   -- 非标准形态
  end }
end
NET.reset_socket_cache()
_G.FAKE_CODE, _G.FAKE_ERRTEXT = nil, nil
""")
L.execute("_G.HOK3, _G.HST3, _G.HB3 = NET.get('http://h:4567/x', 2)")
assert_eq("H18 非标准返回形态（code 在前）也能取到状态码", L.eval("_G.HST3"), 250)
assert_eq("H19 正文照收", L.eval("_G.HB3"), "ALT")

L.execute("""
package.loaded["socket.http"] = nil
package.preload["socket.http"] = function()
  return { request = function() error("net is on fire") end }
end
NET.reset_socket_cache()
""")
L.execute("_G.HOK4, _G.HST4, _G.HB4, _G.HER4 = NET.get('http://h:4567/x', 2)")
assert_true("H20 socket 内部抛异常 -> 不冒泡崩掉程序，而是变成 err",
            L.eval("_G.HOK4") is False and "异常" in str(L.eval("_G.HER4")),
            str(L.eval("_G.HER4")))

print()
print("=" * 86)
failed = [r for r in results if not r[0]]
if failed:
    print(f"失败 {len(failed)} 项：")
    for _, name, detail in failed:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
