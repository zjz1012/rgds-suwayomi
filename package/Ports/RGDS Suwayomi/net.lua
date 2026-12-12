--[[
  net.lua —— Suwayomi 服务端连通性探测（纯 Lua / luasocket，不依赖 curl）

  ============================================================================
  为什么不用 curl
  ============================================================================
  探针报告（实机）：
      curl / wget   -> 都不存在
      libcurl.so.4.8.0 -> 存在
  → "io.popen('curl ...')" 这条路在本机直接作废。

  LÖVE 内置 luasocket（`require("socket")` / `socket.http` / `ltn12`），
  服务端是 **http://192.168.1.100:4567/**（明文 HTTP，不是 https），
  所以**不需要 TLS、不需要 luasec**，可以直接在进程内发请求。

  ★ 本模块只负责"发一个请求、把结果结构化地交回来"，
    不负责并发/线程。调用方（reader.lua）决定怎么等。

  ============================================================================
  已知限制（诚实写在这里，别当成 bug）
  ============================================================================
  * `socket.http` 是**阻塞**的。调用方必须先把"连接中…"画出来再调，
    否则界面会安静地卡住几秒 —— 看起来像崩溃。
  * 服务端开了 UI Login 时，`/api/graphql` 可能返回 401/403。
    这里**不做**登录，只如实报告状态码 —— 那正是阶段二要回答的问题。

  ============================================================================
  对外 API
  ============================================================================
    * M.available()                      -> ok, why     luasocket 可用否
    * M.reset_socket_cache()             清缓存（测试要换一套假 socket 时用）
    * M.set_transport(fn)                注入替身（离线测试用）
    * M.request(spec)                    通用入口（自定义头等）
    * M.get(url, [timeout])              -> ok, status, body, err, resp_headers
    * M.get_with(url, headers, [timeout])            带自定义头（Cookie 用这个）
    * M.post_json(url, json, [timeout], [headers])
    * M.post_form(url, form, [timeout], [headers])   登录用
    * M.header(headers, name)            大小写不敏感地取响应头
    * M.normalize_base(url)              -> url, 说明（自动补 http://）
    * M.probe_root(base, [timeout])      -> 结果表   GET / 
    * M.probe_graphql(base, [timeout])   -> 结果表   POST /api/graphql（内省）
    * M.describe(result)                 -> 一行人类可读的结论
]]

local M = {}

local TIMEOUT_DEFAULT = 4

-- ---------------------------------------------------------------------------
-- luasocket 探测（惰性，失败也不抛）
-- ---------------------------------------------------------------------------
local http, ltn12, socket_ok, socket_why

local function ensure_socket()
  if socket_ok ~= nil then return socket_ok, socket_why end
  local ok1, m1 = pcall(require, "socket.http")
  local ok2, m2 = pcall(require, "ltn12")
  if ok1 and ok2 and type(m1) == "table" and type(m2) == "table" then
    http, ltn12 = m1, m2
    socket_ok, socket_why = true, "ok"
  else
    socket_ok = false
    socket_why = string.format("socket.http=%s ltn12=%s",
                               ok1 and "ok" or tostring(m1),
                               ok2 and "ok" or tostring(m2))
  end
  return socket_ok, socket_why
end

function M.available()
  return ensure_socket()
end

--- 清掉"socket 可用性"的缓存
--  测试要在同一个 Lua 状态里换一套假的 socket.http 时用得上。
function M.reset_socket_cache()
  socket_ok, socket_why, http, ltn12 = nil, nil, nil, nil
end

-- ---------------------------------------------------------------------------
-- 可注入的传输层（离线测试用）
-- ---------------------------------------------------------------------------
local transport = nil   -- function(spec) -> ok, status, body, err

function M.set_transport(fn)
  transport = fn
end

-- ---------------------------------------------------------------------------
-- ★★ 异步传输（第二十二轮）：把"阻塞"换成"协程挂起"
-- ---------------------------------------------------------------------------
-- 为什么放在**这一层**而不是改 api.lua：
--   api.lua 里的请求调用链（Client:graphql -> netmod.post_json -> do_request）
--   **中间一个 pcall 都没有** —— 查过，这是刻意的运气。所以只要这里
--   `coroutine.yield` 一下，整条 api 逻辑（变体阶梯、六次重试、
--   401 早停……）**一行都不用改**，只是从"冻结主循环"变成"挂起等结果"。
--
-- 为什么不在非协程环境里也走异步：
--   主协程里 yield 会直接报 "attempt to yield from outside a coroutine"。
--   所以这里要求"当前确实在一个可挂起的协程里"，否则老实走同步路径。
--   （imagecache 的图片下载**不在**协程里 —— 它是队列式的，直接调
--     net_async 的 submit/poll，不经过这里。）
local async_backend = nil

function M.set_async(b)
  async_backend = b
end

function M.async_backend() return async_backend end

--- 当前是不是"一个能被挂起的协程"？
--  ★★ 刻意**不**用 coroutine.isyieldable：
--     · 它是 Lua 5.2+/5.3+ 才有的，LuaJIT 上时有时无；
--     · 本项目的 lint 专门禁它 —— 离线测试跑 Lua 5.5、真机跑 LuaJIT，
--       两边的协程语义并不一样，而这个判断两边都必须对。
--     只靠 running() 的**返回形态**判断，三种运行时都覆盖到：
--        Lua 5.1 / LuaJIT ：主协程 -> nil        协程内 -> co
--        Lua 5.2+ / 5.5   ：主协程 -> co, true   协程内 -> co, false
--
--  ★ 判断错的后果很重：在协程外 yield 会抛
--    "attempt to yield from outside a coroutine"，而那是在 api 的调用链上
--    （那里一个 pcall 都没有）—— 会一路炸穿到任务泵。
local function can_yield()
  local co, ismain = coroutine.running()
  if co == nil then return false end          -- Lua 5.1：主协程
  if ismain == true then return false end     -- Lua 5.2+：主协程
  return true
end

M.can_yield = can_yield

local function do_request(spec)
  if transport then
    return transport(spec)
  end

  -- ★ 异步优先：自检通过 + 在协程里 + 提交成功，三者同时成立才走这条路。
  --   任何一条不成立都静默落到下面的同步实现 —— 也就是说，
  --   "异步没生效"的最坏后果只是退回到改造前的行为。
  if async_backend and async_backend.state == "ok" and can_yield() then
    local id = async_backend:submit{
      url     = spec.url,
      method  = spec.method or "GET",
      headers = spec.headers,
      body    = spec.body,
      timeout = spec.timeout or TIMEOUT_DEFAULT,
    }
    if id then
      local r = coroutine.yield({ net = id })
      if type(r) == "table" then
        if r.ok then
          return true, r.status, r.body or "", nil, r.headers
        end
        return false, r.status, r.body or "", (r.err or "请求失败")
      end
      return false, nil, "", "异步任务的结果没有回来（被丢弃了？）"
    end
  end

  local ok, why = ensure_socket()
  if not ok then
    return false, nil, nil, "luasocket 不可用：" .. tostring(why)
  end

  local chunks = {}
  local res = {
    url     = spec.url,
    method  = spec.method or "GET",
    headers = spec.headers or {},
    sink    = ltn12.sink.table(chunks),
    redirect = false,          -- 不自动跟随，重定向本身就是信息
  }
  if spec.body then
    res.source = ltn12.source.string(spec.body)
  end
  -- 超时：luasocket 的 http 用 `timeout` 字段（秒）
  res.timeout = spec.timeout or TIMEOUT_DEFAULT
  if spec.create then
    res.create = spec.create
  end

  -- ==========================================================================
  -- ★★★ 这里原来有一个"所有探测结果都显示 HTTP 1"的 bug
  -- ==========================================================================
  -- `socket.http.request(reqt)` 在"带 sink"的模式下返回**四个**值：
  --
  --      1 ,  code ,  headers ,  status_line
  --      ↑
  --      第一个 1 是"成功标志"，
  --      **状态码在第二个位置**。
  --
  -- 原来的写法把第一个值当成了状态码：
  --      local pok, a, b = pcall(http.request, res)
  --      local status = type(a) == "number" and a or nil   -- ← status 恒等于 1
  -- 于是界面上永远写 "HTTP 1  非预期状态码"。用户会以为是服务端的问题。
  --
  -- 为什么它能活到实机测试前夜：
  --     离线测试**全部**走 `net.set_transport` 替身，
  --     真 luasocket 这条路一次都没被跑过（test_net 里甚至刻意不提供
  --     socket.http，好让"误走真网络"能报出来）。
  --     ➜ 教训：替身覆盖的那条路，等于没测；**真路径必须有一条最小用例**。
  --     现在 test_net.py 的 H 段就是补这个：塞一个假 socket.http，
  --     按真实 luasocket 的返回形态（1, code, headers, status）喂进去。
  local pok, r1, r2, r3, r4 = pcall(http.request, res)
  local body = table.concat(chunks)

  if not pok then
    return false, nil, body, "请求异常：" .. tostring(r1)
  end
  if r1 == nil then
    -- 失败形态：(nil, errmsg)
    return false, nil, body, "无状态码：" .. tostring(r2)
  end

  local status, resp_headers, status_line
  if type(r2) == "number" then
    -- 标准形态 (1, code, headers, status_line)
    status, resp_headers, status_line = r2, r3, r4
  elseif type(r1) == "number" then
    -- 防御：万一某个版本的 luasocket 不吐那个前导 1 —— (code, headers, status)
    status, resp_headers, status_line = r1, r2, r3
  end
  if not status then
    return false, nil, body,
      "取不到状态码（返回形态不认识）"
  end
  return true, status, body, nil, resp_headers, status_line
end

--- 通用入口：让上层能自己拼 spec（加自定义请求头等）
--  @return ok, status, body, err, resp_headers, status_line
function M.request(spec)
  return do_request(spec)
end

--- 不带大小写敏感地取一个响应头
--  HTTP 头名是**大小写不敏感**的，而 Lua 表是敏感的 ——
--  Set-Cookie / set-cookie / SET-COOKIE 都得认。
function M.header(headers, name)
  if type(headers) ~= "table" or type(name) ~= "string" then return nil end
  local want = name:lower()
  local direct = headers[name] or headers[want]
  if direct ~= nil then return direct end
  for k, v in pairs(headers) do
    if type(k) == "string" and k:lower() == want then return v end
  end
  return nil
end

-- ---------------------------------------------------------------------------
-- 基础请求
-- ---------------------------------------------------------------------------
--- @return ok(boolean), status(number|nil), body(string), err(string|nil)
function M.get(url, timeout)
  return do_request{
    url = url, method = "GET", timeout = timeout,
    headers = { ["Accept"] = "*/*" },
  }
end

--- @return ok(boolean), status(number|nil), body(string), err(string|nil)
function M.post_json(url, json_body, timeout, extra_headers)
  local h = {
    ["Content-Type"]   = "application/json",
    ["Content-Length"] = tostring(#(json_body or "")),
    ["Accept"]         = "application/json",
  }
  if extra_headers then
    for k, v in pairs(extra_headers) do h[k] = v end
  end
  return do_request{
    url = url, method = "POST", body = json_body,
    timeout = timeout, headers = h,
  }
end

--- GET 并带上自定义请求头（Cookie / Authorization 用这个）
--- @return ok, status, body, err, resp_headers
function M.get_with(url, extra_headers, timeout)
  local h = { ["Accept"] = "*/*" }
  if extra_headers then
    for k, v in pairs(extra_headers) do h[k] = v end
  end
  return do_request{
    url = url, method = "GET", headers = h, timeout = timeout,
  }
end

--- POST 表单（登录用：application/x-www-form-urlencoded）
--- @return ok, status, body, err, resp_headers
function M.post_form(url, form_body, timeout, extra_headers)
  local h = {
    ["Content-Type"]   = "application/x-www-form-urlencoded",
    ["Content-Length"] = tostring(#(form_body or "")),
    ["Accept"]         = "*/*",
  }
  if extra_headers then
    for k, v in pairs(extra_headers) do h[k] = v end
  end
  return do_request{
    url = url, method = "POST", body = form_body,
    timeout = timeout, headers = h,
  }
end

-- ---------------------------------------------------------------------------
-- 探测前先确认服务端地址合法
-- ---------------------------------------------------------------------------
--- 归一化 base url：去掉结尾的 /，并校验看起来像个 http(s) 地址
--  ★ 校验很重要：用户在 server.txt 里可能写成 `192.168.1.100:4567`
--    （忘了写 http://）。那样 luasocket 会用默认端口 80 去连一个奇怪的主机，
--    报出来的错和"服务端没开"几乎一样，白白浪费一轮实机测试。
function M.normalize_base(url)
  local u = tostring(url or ""):gsub("^%s+", ""):gsub("%s+$", ""):gsub("/+$", "")
  if #u == 0 then
    return nil, "地址是空的"
  end
  if not u:match("^https?://") then
    -- 手补一个 scheme（最常见的书写遗漏），并在日志里说明
    u = "http://" .. u
    return u, "补上了缺失的 http://（原写法少了 scheme）"
  end
  return u, nil
end

-- ---------------------------------------------------------------------------
-- 两个具体的探测
-- ---------------------------------------------------------------------------
local function first_line(s)
  if not s then return "" end
  local l = tostring(s):match("([^\r\n]*)")
  return l or ""
end

local function clip(s, n)
  s = tostring(s or "")
  if #s <= n then return s end
  return s:sub(1, n) .. "…（共 " .. #s .. " 字节）"
end

--- GET base + "/" —— 只验证"能不能连上、服务端认不认"
function M.probe_root(base, timeout)
  local url = (base or ""):gsub("/+$", "") .. "/"
  local ok, status, body, err = M.get(url, timeout)
  return {
    name   = "HTTP GET /",
    url    = url,
    ok     = ok,
    status = status,
    err    = err,
    sample = clip(first_line(body), 120),
    bytes  = #(body or ""),
  }
end

-- ★ 用标准内省查询，**不猜任何业务字段名**。
--   它同时回答阶段二最关键的那个问题：这个端点要不要登录？
local INTROSPECTION = '{"query":"{__schema{queryType{name}}}"}'

function M.probe_graphql(base, timeout)
  local url = (base or ""):gsub("/+$", "") .. "/api/graphql"
  local ok, status, body, err = M.post_json(url, INTROSPECTION, timeout)
  return {
    name   = "POST /api/graphql（内省）",
    url    = url,
    ok     = ok,
    status = status,
    err    = err,
    sample = clip(first_line(body), 120),
    bytes  = #(body or ""),
  }
end

-- ---------------------------------------------------------------------------
-- 给人看的结论
-- ---------------------------------------------------------------------------
function M.describe(r)
  if not r then return "（无结果）" end
  if r.err and not r.status then
    return string.format("%s：连不上（%s）", r.name, r.err)
  end
  local s = r.status
  local verdict
  if s == 200 then
    verdict = "通"
    -- 内省查询如果返回的是 JSON 里带 __schema，就是真的通了
    if r.sample and r.sample:find("__schema", 1, true) then
      verdict = "通（且返回了 schema —— 该端点**不需要登录**）"
    elseif r.sample and r.sample:find("error", 1, true) then
      verdict = "通，但返回了 error（可能需要登录或查询被拒）"
    end
  elseif s == 401 or s == 403 then
    verdict = "**需要登录**（UI Login 未带 cookie）"
  elseif s == 404 then
    verdict = "端点不存在（服务端版本不同？）"
  elseif s and s >= 500 then
    verdict = "服务端内部错误"
  else
    verdict = "非预期状态码"
  end
  return string.format("%s -> HTTP %s  %s", r.name, tostring(s), verdict)
end

return M
