--[[
  api.lua —— Suwayomi 服务端 GraphQL 客户端（登录 / 库 / 漫画 / 章节 / 图片地址）

  ============================================================================
  ★★ 这个文件里最要紧的一条设计决定：不赌 schema
  ============================================================================
  到写这份代码为止，我们**没有**在实机上确认过 Suwayomi 的 GraphQL 字段名。
  而 Suwayomi-Server 在不同版本之间确实改过：
    * 早期 `mangas` 直接返回数组；后来改成 Relay 风格 `{ totalCount, nodes }`
      （还有一段时间是 `{ edges { node } }`）
    * `chapters` 的参数从 `mangaId` 变成 `condition: { mangaId }`
    * `fetchChapterPages` 从"直接返回 [String]"变成 `input: {...}` + payload 对象
  赌错一条 → 界面上什么也没有，而排查要拔卡/看日志/重打包，成本极高。

  所以这里的每条查询都是**一条变体阶梯**（M.*_VARIANTS）：
      从"要的字段最多、参数最具体"排到"最朴素、最不可能出错"
  依次发，第一条成功的胜出，并把
      * 用的是第几条、长什么样
      * 其它几条为什么失败（GraphQL 原文）
  记在 `client.variant_hits` / `client.variant_errors` 里，
  再由 `client:variant_report()` 落盘到卡上。

  ★ 那份记录**本身就是本轮要带回的实机证据** ——
    下次就可以把首选那条定死在最前面，阶梯只作为兜底保留。

  ============================================================================
  为什么"返回结构不认识"必须和"请求失败"分开算
  ============================================================================
  GraphQL 有个特性：**字段错一个字，整条查询 200 + errors 全废**。
  所以"HTTP 200"完全不等于"拿到数据"。
  于是 pick 函数先把响应按三种形态归一（Relay / edges / 早期数组），
  归不出来就当作"这条变体不合适"，换下一条 —— 而不是当成业务上的"空库"。
  ★ 空库和解析失败一定要分开：前者是 0 条（合法的成功），后者要换变体。

  ============================================================================
  对外 API
  ============================================================================
    M.new{ base=, timeout=, log= }        造一个客户端
    M.base64(s) / M.url_encode(s)         纯算术实现，无位运算（5.1 兼容）
    M.list_of(x)                          把 nodes/edges/数组 归一成数组
    M.pages_of(x)                         从 payload 里挖出图片地址数组

    client:probe_auth()                   -> need_login(bool), 说明
    client:login()                        -> ok, info      多候选端点 + Basic 兜底
    client:ensure_session()               -> ok, how       先用 25 分钟缓存，不行才登
    client:graphql(query, [vars])         -> ok, data, err, meta
    client:root_types()                   -> query_name, mutation_name
    client:query_fields()                 -> set 形式的 Query 根字段名
    client:introspect()                   -> ok, schema, err
    client:library([opts])                -> ok, list, total, err
    client:manga(id)                      -> ok, manga, err
    client:chapters(id, [opts])           -> ok, list, total, err
    client:chapter_pages(chapter_id)      -> ok, urls, err
    client:abs_url(u)                     相对地址补成绝对
    client:variant_report()               -> 多行文本（写回卡上用）
]]

local json  = require("json")
local net   = require("net")
local store = require("store")

local M = {}

-- ---------------------------------------------------------------------------
-- 常量
-- ---------------------------------------------------------------------------
M.GRAPHQL_PATH = "/api/graphql"
M.TIMEOUT      = 6          -- GraphQL 比连通性探测慢一点，给宽一些

-- ★★ 取章节页（fetchChapterPages）必须单独给一个**长得多**的超时。
--   为什么它不是普通查询：章节**没下载**时，这个 mutation 会让服务端
--   **当场去源站抓**。实测（本机 192.168.1.100:4567，2026-09-20，都走首选变体）：
--       已下载的章节       -> 0.02s        （服务端读本地文件）
--       **没下载**的章节   -> 2.03s / 6.81s / 7.08s   （页数越多越慢）
--   也就是说通用那 6s **正好卡在中间**：书架里 26 本有 25 本没下载，
--   用户一点进去就会在 6s 处超时，然后拿到一句"全部 5 条变体都失败"——
--   看着像接口名全写错，其实是**没等够**。这是 P0-4 出不来图的一条直接原因。
--   已下载的章节仍是毫秒级，所以调大它不会拖慢正常路径。
M.PAGES_TIMEOUT = 30

M.LIBRARY_LIMIT = 200
M.CHAPTER_LIMIT = 1000

-- ★★ 章节页要什么格式：**必须写 MIME 类型**（"image/jpeg"）。
--   实测（本机 192.168.1.100:4567）：
--     不传 format                          -> image/webp  （本机解不了）
--     format = "jpeg" / "jpg" / "JPEG"     -> 服务端**直接忽略**，还是 image/webp
--     format = "image/jpeg"                -> image/jpeg  ✓
--   为什么这是硬需求而不是优化：本机 LÖVE 11.5 的 liblove-11.5.so 里
--   **没有 WebP 解码器**（整个二进制里连 "webp" 字样都搜不到），
--   拿到 WebP 只有一个结果：解码失败、黑屏。
--   为什么用 JPEG 不用 PNG：实测同一页 PNG 1278672 字节 / JPEG 155688 字节
--   （差 8 倍）。25 页一话 = PNG 30MB+，掌机走 WiFi 要等几分钟。
M.PAGE_FORMAT = "image/jpeg"

-- ★ 单条服务端错误消息的显示上限：那条消息里可能塞了 50 行堆栈（见 oneline）
M.ERR_CLIP = 180

-- 章节图片：服务端可能是**异步**抓取的
-- （第一次问它说 0 页，后台下完了再问才有）→ 需要重试
M.PAGE_RETRIES    = 6
M.PAGE_RETRY_WAIT = 1.0

-- ---------------------------------------------------------------------------
-- 可注入的 net 模块（测试用；默认就是真的那个 net）
--   ★ 这里和 net.set_transport 是两个不同高度的接缝：
--     下面那个替掉的是**字节流**，这个替掉的是**HTTP 语义**。
--     两个都要有 —— 只在字节流那层打桩时，"响应是 200 但 body 是 HTML"
--     这类情况是打不出来的，而那恰好是登录失败最常见的表现。
-- ---------------------------------------------------------------------------
local netmod = net

function M.set_net(m)
  netmod = m or net
end

-- 可注入的 sleep（章节图片要等后台抓取时用）
--   默认走 luasocket 的 socket.sleep；离线环境没有就退化成"不睡"。
--
-- ★★ 第二十二轮：在**协程里**（异步模式）改成"挂起"，不再冻主循环。
--   这个 sleep 原来每次 1 秒、最多 5 次，同步做的话用户看到的是
--   "屏幕一动不动 5 秒"——实机反馈里的"整个界面会卡死"就有它一份。
--   挂起之后秒数照样在走（界面上那行「已等待 N 秒」），但触摸和退出
--   照常响应。
local function sleep_fn(seconds)
  local n = tonumber(seconds) or 1
  -- ★ 判断统一交给 net.can_yield()（那里写了三种运行时的返回形态，
  --   以及"判断错会炸穿调用链"的原因）
  local can = net.can_yield and net.can_yield() or false
  if can then
    coroutine.yield{ sleep = n }
    return
  end
  local ok, sk = pcall(require, "socket")
  if ok and type(sk) == "table" and sk.sleep then
    sk.sleep(n)
  end
end

function M.set_sleep(fn)
  sleep_fn = fn or function() end
end

-- ---------------------------------------------------------------------------
-- 小工具
-- ---------------------------------------------------------------------------
--- 拼一行日志 / 说明，**完全不做 % 格式化**
--  ★ 这是刻意的：内容里混着服务端返回的原文，随时可能带一个 `%`。
--    用 string.format 拼的话，"打一条日志"本身就会把程序打崩
--    （store.logger 那边已经修过一次同源的 bug，这里从源头绕开）。
--
--  ★ 连接符是空串，不是空格：这些都是要**写回卡上给人读**的中文句子，
--    用空格拼会得到「全部  6  条变体都失败」「HTTP  401 」「被拒（HTTP  401 ）」
--    这种双空格 —— 一眼看上去就像程序坏了，反而盖住了真正有用的信息。
--    需要空格的地方调用方自己写（`L("HTTP ", n)`）。
local function L(...)
  local out, n = {}, select("#", ...)
  for i = 1, n do out[i] = tostring((select(i, ...))) end
  return table.concat(out)
end

local function clip(s, n)
  s = tostring(s or "")
  if #s <= n then return s end
  return s:sub(1, n) .. "…（共 " .. #s .. " 字节）"
end

-- ★★ 第二十三轮（卡上日志铁证）：Suwayomi 会把**整段 Kotlin/okhttp 堆栈**
--   塞进 GraphQL 错误的 message 里。实机原文：
--     Exception while fetching data (/fetchChapterPages) : 請在插鍵設定中登入。
--     	at kotlin.coroutines.jvm.internal.BaseContinuationImpl.resumeWith(...)
--     	at ...（约 50 行）
--   原样走只有两个后果：日志一次失败 40+ 行、**下屏**显示一坨 okhttp 栈。
--   而人话全在**第一行** —— 所以只留第一行，后面用一句话交代还有多少。
local function oneline(s, n)
  s = tostring(s or "")
  local nl = s:find("\n", 1, true)
  if not nl then
    if #s > n then return s:sub(1, n) .. "…" end
    return s
  end
  local head = s:sub(1, nl - 1)
  if #head > n then return head:sub(1, n) .. "…" end
  return head .. "（后面还有 " .. tostring(#s - nl) .. " 字节堆栈，已略）"
end

--- 把服务端的错误归成三类 —— 这三类对用户要做的事**完全不同**。
--  ★ 为什么必须分类（而不是报一句"拿不到"）：实机上这两种都出现过
--      源没登录（請在插鍵設定中登入）-> 去 WebUI 的【扩展】里登录这个源
--      上游超时（timeout / 500）    -> 在 WebUI 里把这一本先下载到服务器
--    不分类的话，用户只能一遍遍点重试 —— 而这两件事重试一百次都不会好。
--  ★ 大小写：先 string.lower（它只动 ASCII a-z，中文字节原样），所以
--    中文关键词照样能匹配，英文关键词也吃大小写。
function M.classify_error(msg)
  local s = string.lower(tostring(msg or ""))
  local keys_login = { "登入", "登录", "插鍵", "插键", "插件设置",
                       "login", "log in", "sign in", "unauthor", "credential" }
  local keys_slow  = { "timeout", "timed out", "超时" }
  for i = 1, #keys_login do
    if s:find(keys_login[i], 1, true) then return "source_login" end
  end
  for i = 1, #keys_slow do
    if s:find(keys_slow[i], 1, true) then return "upstream_timeout" end
  end
  return "graphql"
end

local function trim(s)
  return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

-- ---------------------------------------------------------------------------
-- base64（纯算术，不用位运算 —— LuaJIT 认，但 5.1 兼容的写法更省心）
-- ---------------------------------------------------------------------------
local B64_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

function M.base64(s)
  s = tostring(s or "")
  local out, n = {}, 0
  local i = 1
  while i <= #s do
    local b1 = s:byte(i)
    local b2 = s:byte(i + 1)
    local b3 = s:byte(i + 2)
    local c1 = math.floor(b1 / 4)
    local c2 = (b1 % 4) * 16 + (b2 and math.floor(b2 / 16) or 0)
    local c3 = b2 and ((b2 % 16) * 4 + (b3 and math.floor(b3 / 64) or 0)) or nil
    local c4 = b3 and (b3 % 64) or nil
    n = n + 1; out[n] = B64_ALPHA:sub(c1 + 1, c1 + 1)
    n = n + 1; out[n] = B64_ALPHA:sub(c2 + 1, c2 + 1)
    n = n + 1; out[n] = c3 and B64_ALPHA:sub(c3 + 1, c3 + 1) or "="
    n = n + 1; out[n] = c4 and B64_ALPHA:sub(c4 + 1, c4 + 1) or "="
    i = i + 3
  end
  return table.concat(out)
end

--- 百分号编码（登录表单里用户名的 `@` / 密码里的 `&` 不编码会直接毁掉表单）
function M.url_encode(s)
  return (tostring(s or ""):gsub("[^%w%-%._~]", function(c)
    return string.format("%%%02X", string.byte(c))
  end))
end

function M.form_encode(pairs_list)
  local out = {}
  for i = 1, #pairs_list do
    local k, v = pairs_list[i][1], pairs_list[i][2]
    out[#out + 1] = M.url_encode(k) .. "=" .. M.url_encode(v)
  end
  return table.concat(out, "&")
end

-- ---------------------------------------------------------------------------
-- 响应形态归一
-- ---------------------------------------------------------------------------
--- 把三种可能的列表形态归一成数组
--  @return 数组, totalCount（可能 nil）
--  三种形态：
--    Relay 风：{ totalCount = N, nodes = {...} }
--    edges 风：{ edges = { {node={...}}, ... } }
--    早期风：{ {...}, {...} }      直接就是数组
function M.list_of(x)
  if type(x) ~= "table" then return nil, nil end

  if type(x.nodes) == "table" then
    return x.nodes, tonumber(x.totalCount)
  end
  if type(x.edges) == "table" then
    local out = {}
    for i = 1, #x.edges do
      local e = x.edges[i]
      out[i] = (type(e) == "table" and e.node) or e
    end
    return out, tonumber(x.totalCount)
  end
  -- 直接数组：只有"确实有元素"时才算认出来。
  -- 空表在这里返回 nil，是为了让上层知道"这个形态没法判断是空还是没数据"
  -- —— 但也不能因此把空库判成失败，所以第 4 个形态由 caller 自己兜。
  if #x > 0 and type(x[1]) == "table" then
    return x, #x
  end
  return nil, nil
end

--- 从 fetchChapterPages 的各种 payload 里挖出图片地址数组
--  可能的形态：[ "url", ... ] / { pages = {...} } / { chapter = { pages = {...} } }
function M.pages_of(x)
  if type(x) ~= "table" then return nil end
  if type(x.pages) == "table" then return x.pages end
  if type(x.chapter) == "table" and type(x.chapter.pages) == "table" then
    return x.chapter.pages
  end
  if #x > 0 and type(x[1]) == "string" then return x end
  return nil
end

--- 只留下字符串元素（过滤掉 null 哨兵 / 表 / 空串）
function M.string_list(x)
  local out = {}
  if type(x) ~= "table" then return out end
  for i = 1, #x do
    local v = x[i]
    if type(v) == "string" and #v > 0 then out[#out + 1] = v end
  end
  return out
end

-- ---------------------------------------------------------------------------
-- 变体阶梯
-- ---------------------------------------------------------------------------
-- 字段集也是分档的：GraphQL 里**多要一个不存在的字段 = 整条查询失败**，
-- 所以"降级"必须同时降字段，不能只降参数。

-- MangaType 里最可疑的字段是 unreadCount / inLibrary / thumbnailUrl
-- （relay 化过程中字段名改过），所以从全到少排三档。
local MANGA_FULL = "id title thumbnailUrl inLibrary unreadCount"
local MANGA_MED  = "id title thumbnailUrl"
local MANGA_MIN  = "id title"

-- ChapterType：sourceOrder / pageCount / isRead / isDownloaded 都是可疑字段。
-- ★ isDownloaded 必须有：已下载的章节不用去源站现抓，是"点了就能立刻看"的那批；
--   界面要能标出来，否则用户分不清"卡住"和"在下载"。
local CH_FULL = "id name chapterNumber sourceOrder pageCount isRead isDownloaded lastPageRead lastReadAt"
local CH_MED  = "id name chapterNumber pageCount isDownloaded"
local CH_MIN  = "id name chapterNumber"
local CH_TINY = "id name"

--- 库列表的变体阶梯（书架优先，全站目录垫底）
--  ★★★ 这里踩过一个**很贵的坑**，改参数名之前务必读完：
--  老版本给 mangas 传的是 `offset: 0, limit 200`。而 GraphQL 的 mangas
--  **根本没有 limit 这个参数**（真名是 first / last / offset）。于是拼出来的
--  查询在 `limit 200` 处缺一个冒号，服务端回：
--      Invalid syntax with offending token '200' at line 1 column 57
--  阶梯把"语法错"当成"这条变体不行"，一路降级到 `{ mangas { nodes } }` ——
--  那条**语法完全合法，但语义是"全站目录"**，于是在它上面**命中了**。
--  表现：书架 26 本，界面写「漫画库（14504 本）」，用户以为程序在读书架。
--  教训两条：
--    ① 参数名只用 schema 里真有的（first / last / offset / before / after）；
--    ② **兜底的"目录查询"必须打标记**，让报告能明确写出"这次读的是目录不是书架"，
--       否则降级是静默的 —— 界面上完全看不出来。
--  ★ 排序仍然在本地做（order 的枚举值名也是会变的，多这一轴会让阶梯翻倍）。
local function library_variants(limit)
  local lim = tostring(limit)
  return {
    { scope = "library", name = "mangas(condition{inLibrary},first){totalCount nodes} 全字段",
      query = "{ mangas(condition: {inLibrary: true}, first: " .. lim ..
              ") { totalCount nodes { " .. MANGA_FULL .. " } } }" },
    { scope = "library", name = "mangas(condition{inLibrary}){totalCount nodes} 中字段",
      query = "{ mangas(condition: {inLibrary: true}) { totalCount nodes { " ..
              MANGA_MED .. " } } }" },
    { scope = "library", name = "mangas(filter{inLibrary.equalTo},first) 中字段",
      query = "{ mangas(filter: {inLibrary: {equalTo: true}}, first: " .. lim ..
              ") { totalCount nodes { " .. MANGA_MED .. " } } }" },
    { scope = "library", name = "mangas(condition{inLibrary}){totalCount nodes} 最小字段",
      query = "{ mangas(condition: {inLibrary: true}) { totalCount nodes { " ..
              MANGA_MIN .. " } } }" },
    { scope = "catalog", name = "mangas(first){nodes} 最小字段（★ 全站目录，不是书架）",
      query = "{ mangas(first: " .. lim .. ") { totalCount nodes { " ..
              MANGA_MIN .. " } } }" },
    { scope = "catalog", name = "mangas{nodes} 最小字段（★ 全站目录，不是书架）",
      query = "{ mangas { nodes { " .. MANGA_MIN .. " } } }" },
    { scope = "catalog", name = "mangas 直接数组（早期形态）",
      query = "{ mangas { " .. MANGA_MIN .. " } }" },
  }
end

--- 章节列表的变体阶梯
--  ★★ 首选"从 manga 里内嵌取"，而不是根字段 chapters：
--    ① 实测 `MangaType.chapters` **没有分页参数**，服务端会把该漫画的章节全给你 ——
--       一本 777 章的书直接返回 777 条，不截断（核过 totalCount 和 nodes 长度相等）；
--    ② 少一次参数拼装，就少一个"参数名写错"的机会（根字段那条正是被 limit 坑过）。
--  ★ 根字段那条要用 `first`，**不能写 limit**（和 mangas 同一个坑）。
local function chapter_variants(manga_id, limit)
  local id = tostring(manga_id)
  local lim = tostring(limit)
  local out = {}
  local function add(name, args, fields, wrapped)
    if wrapped then
      out[#out + 1] = { name = name,
        query = "{ chapters" .. args .. " { totalCount nodes { " .. fields .. " } } }" }
    else
      out[#out + 1] = { name = name,
        query = "{ chapters" .. args .. " { " .. fields .. " } }" }
    end
  end
  -- 形态 A（首选）：内嵌取，无分页参数，不截断
  out[#out + 1] = { name = "manga(id){chapters} 内嵌（全字段）",
    query = "{ manga(id: " .. id .. ") { chapters { totalCount nodes { " .. CH_FULL .. " } } } }" }
  out[#out + 1] = { name = "manga(id){chapters} 内嵌（中字段）",
    query = "{ manga(id: " .. id .. ") { chapters { nodes { " .. CH_MED .. " } } } }" }
  -- 形态 B：根字段 + condition
  add("chapters(condition{mangaId},first) 全字段",
      "(condition: {mangaId: " .. id .. "}, first: " .. lim .. ")", CH_FULL, true)
  add("chapters(condition{mangaId}) 中字段",
      "(condition: {mangaId: " .. id .. "})", CH_MED, true)
  add("chapters(condition{mangaId}) 最小字段",
      "(condition: {mangaId: " .. id .. "})", CH_MIN, true)
  -- 形态 C：根字段 + 直接 mangaId（较旧）
  add("chapters(mangaId) 最小字段",
      "(mangaId: " .. id .. ")", CH_MIN, true)
  -- 形态 D：内嵌/直接数组（早期形态）
  out[#out + 1] = { name = "manga(id){chapters} 内嵌（最小字段）",
    query = "{ manga(id: " .. id .. ") { chapters { nodes { " .. CH_MIN .. " } } } }" }
  out[#out + 1] = { name = "manga(id){chapters} 直接数组（早期形态）",
    query = "{ manga(id: " .. id .. ") { chapters { " .. CH_MIN .. " } } }" }
  return out
end

--- 单本漫画详情的变体阶梯
local function manga_variants(id)
  local i = tostring(id)
  return {
    { name = "manga(id) 全字段",
      query = "{ manga(id: " .. i .. ") { " .. MANGA_FULL ..
              " description genre author artist status source { id name } } }" },
    { name = "manga(id) 中字段",
      query = "{ manga(id: " .. i .. ") { " .. MANGA_MED .. " source { id name } } }" },
    { name = "manga(id) 最小字段",
      query = "{ manga(id: " .. i .. ") { " .. MANGA_MIN .. " } }" },
  }
end

--- 章节图片地址的变体阶梯
--  这件事在服务端是个 **mutation**（fetchChapterPages），不是 query ——
--  `ChapterType` 上**没有 pages 字段**（实测报 FieldUndefined）。
--  ★★ format 必须给 **MIME 类型**，见 M.PAGE_FORMAT 的注释。
--  ★ 返回的页地址是**相对路径**，而且 format 那一段是服务端**自己 URL 编码过的**
--  （`?format=image%2Fjpeg`）。所以补绝对地址时只能**纯拼接**，
--  绝对不能再编码一次 —— 把 `%` 编成 `%25`，服务端就认不出这个格式了。
local function pages_variants(chapter_id, fmt)
  local c = tostring(chapter_id)
  local f = ""
  if type(fmt) == "string" and #fmt > 0 then f = ", format: \"" .. fmt .. "\"" end
  return {
    { name = "mutation fetchChapterPages(input{chapterId,format}) {pages chapter}",
      query = "mutation { fetchChapterPages(input: {chapterId: " .. c .. f ..
              "}) { pages chapter { id pageCount isDownloaded } } }" },
    { name = "mutation fetchChapterPages(input{chapterId}) {pages chapter}（不带格式）",
      query = "mutation { fetchChapterPages(input: {chapterId: " .. c ..
              "}) { pages chapter { id pageCount isDownloaded } } }" },
    { name = "mutation fetchChapterPages(input{chapterId}) {pages}",
      query = "mutation { fetchChapterPages(input: {chapterId: " .. c .. "}) { pages } }" },
    { name = "mutation fetchChapterPages(chapterId) {pages}（旧参数名）",
      query = "mutation { fetchChapterPages(chapterId: " .. c .. ") { pages } }" },
    { name = "query chapter(id){pages}（早期形态）",
      query = "{ chapter(id: " .. c .. ") { pages } }" },
  }
end

M.library_variants = library_variants
M.chapter_variants = chapter_variants
M.manga_variants   = manga_variants
M.pages_variants   = pages_variants

-- ---------------------------------------------------------------------------
-- 内省 / 根字段探测
-- ---------------------------------------------------------------------------
-- ★ 只问 schema 自己，**不猜任何业务字段名**。
--   ofType 只下钻两层就够表达 [X!]! / X! 这类形态，再往下 schema 会胖一倍。
M.INTROSPECTION = [[{ __schema {
  queryType { name }
  mutationType { name }
  types {
    kind
    name
    fields(includeDeprecated: false) {
      name
      args { name type { kind name ofType { kind name ofType { kind name } } } }
      type { kind name ofType { kind name ofType { kind name } } }
    }
  }
} }]]

M.ROOT_TYPES_QUERY = "{ __schema { queryType { name } mutationType { name } } }"

--- 某个类型的字段名集合
local function type_fields_query(type_name)
  return "{ __type(name: \"" .. type_name .. "\") { name fields { name args { name } } } }"
end

M.type_fields_query = type_fields_query

-- ---------------------------------------------------------------------------
-- 客户端
-- ---------------------------------------------------------------------------
local Client = {}
Client.__index = Client

M.Client = Client

function M.new(opts)
  opts = opts or {}
  local c = setmetatable({}, Client)
  c.base    = opts.base and (tostring(opts.base):gsub("/+$", "")) or nil
  c.timeout = opts.timeout or M.TIMEOUT
  c.log     = opts.log or function() end

  c.cookie        = nil      -- "JSESSIONID=..."
  c.auth_header   = nil      -- Basic 兜底时的 Authorization 值
  c.login_state   = "未知"   -- 人话，进日志用
  c.session_source = nil

  c.variant_hits   = {}      -- what -> { index, name, query }
  c.variant_errors = {}      -- what -> { "…", "…" }
  c._root_types    = nil
  c._query_fields  = nil
  return c
end

function Client:_log(s)
  if s ~= nil and self.log then self.log(s) end
end

function Client:_url(path)
  local b = self.base
  if not b or #b == 0 then return nil, "还没有服务端地址" end
  if path:sub(1, 1) ~= "/" then path = "/" .. path end
  return b .. path
end

--- 相对地址补成绝对（服务端有时返回 "/api/v1/..." 这种）
function Client:abs_url(u)
  if type(u) ~= "string" or #u == 0 then return u end
  if u:match("^https?://") then return u end
  if not self.base then return u end
  if u:sub(1, 1) ~= "/" then u = "/" .. u end
  return self.base .. u
end

function Client:_headers(extra)
  local h = { ["Accept"] = "application/json" }
  if self.cookie then h["Cookie"] = self.cookie end
  if self.auth_header then h["Authorization"] = self.auth_header end
  if extra then
    for k, v in pairs(extra) do h[k] = v end
  end
  return h
end

-- ---------------------------------------------------------------------------
-- GraphQL
-- ---------------------------------------------------------------------------
--- 发一条 GraphQL 查询
--  @return ok, data, err, meta{status,raw,errors}
--  ★ 注意 "HTTP 200 + errors 全废" 这件事：200 不等于成功。
function Client:graphql(query, variables, opts)
  local payload = { query = query }
  if variables ~= nil then payload.variables = variables end
  local body = json.encode(payload)

  local url, uerr = self:_url(M.GRAPHQL_PATH)
  if not url then return false, nil, uerr, { status = nil } end

  -- ★ opts.timeout：允许**单次调用**把这条查询的超时调大。
  --   页查询走的就是它（M.PAGES_TIMEOUT）—— 服务端现场抓页要好几秒。
  local tmo = self.timeout
  if type(opts) == "table" and tonumber(opts.timeout) then
    tmo = tonumber(opts.timeout)
  end

  local ok, status, resp, err, _hdrs = netmod.post_json(
    url, body, tmo, self:_headers())

  if not ok then
    return false, nil, L("请求失败：", tostring(err or "未知")),
           { status = status }
  end

  local meta = { status = status, raw = resp }

  if status ~= 200 then
    -- 401/403 是"要登录"，和"字段名不对"完全不是一回事，上层要能分辨
    return false, nil, L("HTTP ", tostring(status)), meta
  end

  local pok, parsed = json.decode(resp or "")
  if not pok or type(parsed) ~= "table" then
    return false, nil,
           L("响应不是合法 JSON（前 120 字节：", clip(resp, 120), "）"), meta
  end

  local errs = parsed.errors
  if type(errs) == "table" and #errs > 0 then
    local first = errs[1]
    local msg
    if type(first) == "table" then
      msg = first.message or json.encode(first)
    else
      msg = tostring(first)
    end
    meta.errors = errs
    -- ★ meta.kind 让上层能给出对症的处置（见 classify_error 的说明）
    meta.kind = M.classify_error(msg)
    return false, nil,
           L("GraphQL 错误：", oneline(msg, M.ERR_CLIP)), meta
  end

  return true, parsed.data, nil, meta
end

--- 依次试变体，第一条能归一出数据的胜出
--  @param what      操作名（进命中记录）
--  @param variants  变体数组
--  @param pick      function(data, variant) -> ok, value, why_not
--  @return ok, value, err
function Client:_try_variants(what, variants, pick, opts)
  local errs = {}
  for i = 1, #variants do
    local v = variants[i]
    local ok, data, err, meta = self:graphql(v.query, nil, opts)

    if ok then
      local pok, got, why_not = pick(data, v)
      if pok then
        self.variant_hits[what] = { index = i, name = v.name, query = v.query }
        self.variant_errors[what] = errs
        if i > 1 then
          self:_log(L("· ", what, "：变体 #", tostring(i), " 命中（", v.name, "）"))
        end
        return true, got, nil
      end
      errs[#errs + 1] = L("#", tostring(i), " ", v.name, " -> 响应结构不认识（",
                          tostring(why_not), "）")
    else
      errs[#errs + 1] = L("#", tostring(i), " ", v.name, " -> ", tostring(err))
      -- ★★ 第二十三轮：HTTP 200 + errors 里也可能是**确定性**失败。
      --    实机原文「請在插鍵設定中登入。」—— 换一条查询串不会让源登录；
      --    上游超时同理，换查询串也不会让它变快。这两类立刻停，
      --    别把 5 条变体跑完（跑完也只是把同一句话抄 5 遍）。
      if meta and (meta.kind == "source_login"
                   or meta.kind == "upstream_timeout") then
        self.variant_errors[what] = errs
        return false, nil, err, { kind = meta.kind, retryable = false }
      end
      -- 要登录 / 地址错：换多少条变体都没用，立刻停，别浪费六次往返
      if meta and (meta.status == 401 or meta.status == 403) then
        self.variant_errors[what] = errs
        return false, nil, L("需要登录（HTTP ", tostring(meta.status), "）")
      end
      -- ★ 传输层就失败了（超时 / 连不上 / 地址都拼不出来）—— 此时 status 是 nil。
      --   这时候**换一条查询串不可能变好**，立刻停，别白等。
      --   为什么必须有这条：页查询的超时是 30s（M.PAGES_TIMEOUT），
      --   5 条变体挨个跑完最坏 = 150s —— 掌机上就是"卡住不动"。
      --   早停把它压回一次 30s。和上面 401/403 早停是同一个道理。
      if meta and meta.status == nil then
        self.variant_errors[what] = errs
        return false, nil, err
      end
    end
  end

  self.variant_errors[what] = errs
  -- ★ 只把前 3 条念给用户听：后面几条基本都是"这个字段不存在"这种噪音，
  --   真因通常就在第 1 条。全念 = 下屏一屏堆栈（实机日志 41KB 里近 300 行是它）。
  local shown = {}
  for i = 1, math.min(#errs, 3) do shown[i] = errs[i] end
  if #errs > 3 then
    shown[#shown + 1] = "…另有 " .. tostring(#errs - 3) .. " 条同类错误"
  end
  return false, nil, L("全部 ", tostring(#variants), " 条变体都失败：\n  ",
                       table.concat(shown, "\n  "))
end

-- ---------------------------------------------------------------------------
-- 登录
-- ---------------------------------------------------------------------------
-- Suwayomi 的认证模式有几种（NONE / BASIC_AUTH / SIMPLE_LOGIN / UI_LOGIN）。
-- 用户说的是"有认证，用 UI 登录"，所以按 UI_LOGIN 打，但它到底挂在哪个路径上
-- 我们没实机验证过 → 还是阶梯。
--
-- ★ 这里有个容易踩的点：表单登录成功通常返回 **302 + Set-Cookie**。
--   而 net.lua 里我们**故意关掉了自动跟随重定向** —— 就是为了这一刻：
--   如果自动跟了，302 会被跟成 200，Set-Cookie 在中间那跳就拿到了，
--   但也可能被丢弃，而且我们再也看不到"它到底是不是重定向登录"。
M.LOGIN_CANDIDATES = {
  { name = "POST /login",        path = "/login" },
  { name = "POST /api/login",    path = "/api/login" },
  { name = "POST /api/v1/login", path = "/api/v1/login" },
}

--- 这个端点到底要不要登录？
--  用标准内省查询当探针：**不猜业务字段名**，同时回答这个问题。
--  @return need_login(boolean), 说明
function Client:probe_auth()
  local url, uerr = self:_url(M.GRAPHQL_PATH)
  if not url then return nil, uerr end

  -- 探针不做任何认证（把 cookie 临时摘掉）
  local saved_cookie, saved_auth = self.cookie, self.auth_header
  self.cookie, self.auth_header = nil, nil
  local ok, status, resp, err, hdrs = netmod.post_json(
    url, json.encode({ query = M.ROOT_TYPES_QUERY }), self.timeout, self:_headers())
  self.cookie, self.auth_header = saved_cookie, saved_auth

  if not ok then
    return nil, L("连不上（", tostring(err), "）")
  end
  if status == 401 or status == 403 then
    -- ★★ 2026-09-20 实机取证：服务端回的是 `WWW-Authenticate: Basic`
    --   （Suwayomi 的 authMode = BASIC_AUTH）。抓下来当**提示**交给 login()，
    --   这样就不用拿三次必然失败的表单 POST 去撞 —— 掌机上每一次
    --   阻塞请求都是用户实打实多等的几秒。
    local www = nil
    if hdrs and netmod.header then
      www = netmod.header(hdrs, "www-authenticate")
    end
    return true, L("内省被拒（HTTP ", tostring(status), "）→ 需要登录"), www
  end
  if status ~= 200 then
    return nil, L("内省返回 HTTP ", tostring(status), "（非预期）")
  end
  if resp and resp:find("__schema", 1, true) then
    return false, "内省直接返回了 schema → 这个端点不需要登录"
  end
  if resp and resp:find("error", 1, true) then
    return true, "内省 200 但返回了 error（通常就是要登录）"
  end
  return nil, L("内省响应看不懂（前 120 字节：", clip(resp, 120), "）")
end

--- 用 Basic 认证试一次（成功就把会话定下来）
--  @return ok, why
function Client:_try_basic(user, pass)
  local token = M.base64(user .. ":" .. pass)
  self.auth_header = "Basic " .. token
  -- ★ 注意解包位置：graphql 返回 (ok, data, err, meta)。
  --   这里要的是 ok 和 meta.status —— 别把 data 当状态码用
  --   （前面 net.lua 那个"HTTP 1"的 bug 就是同一类解包错位）。
  local ok, _data, err, meta = self:graphql(M.ROOT_TYPES_QUERY)
  if ok then
    self.cookie = nil
    self.login_state = "Basic 认证成功"
    self.session_source = "Authorization: Basic"
    return true
  end
  local why = L("Authorization: Basic -> HTTP ",
    tostring(meta and meta.status), " ", tostring(err))
  self.auth_header = nil
  return false, why
end

--- 登录
--  @return ok, info{how, cookie, why}
function Client:login()
  local need, why, www = self:probe_auth()

  if need == false then
    self.login_state = "不需要登录"
    return true, { how = "skip", why = why }
  end

  local user, pass, src = store.credentials()
  if not user or #user == 0 then
    self.login_state = "缺少凭据"
    return false, { how = "nocred",
      why = L("服务端要登录（", tostring(why), "），但没找到凭据：", tostring(src),
              "。服务端要的是 HTTP Basic 认证 —— 凭据填 Suwayomi 的",
              " server.basicAuth 用户名/密码，写进 <程序目录>/auth.txt") }
  end

  local tried = {}

  -- ---- 0) ★ 服务端自己宣告了 Basic，就先走 Basic --------------------------
  --   实机取证：本机服务端回的正是 `WWW-Authenticate: Basic`，
  --   而表单登录那三处在这种配置下**必然拿不到 Set-Cookie**。
  --   先走 Basic = 1 次请求；按老顺序 = 4 次请求。
  local wants_basic = type(www) == "string" and www:lower():find("basic", 1, true) ~= nil
  if wants_basic then
    local ok0, why0 = self:_try_basic(user, pass)
    if ok0 then
      return true, { how = "basic", candidate = "Authorization: Basic",
        why = "服务端宣告 WWW-Authenticate: Basic，直接走 Basic 认证成功" }
    end
    tried[#tried + 1] = why0
  end

  -- ---- 1) 表单登录（UI_LOGIN）---------------------------------------------
  local form = M.form_encode({ { "user", user }, { "password", pass } })
  for i = 1, #M.LOGIN_CANDIDATES do
    local cand = M.LOGIN_CANDIDATES[i]
    local url = self:_url(cand.path)
    local ok, status, resp, err, hdrs = netmod.post_form(url, form, self.timeout)
    local setc = hdrs and netmod.header and netmod.header(hdrs, "set-cookie")

    if ok then
      local cookie_name = setc and setc:match("^%s*([^=;]+)=")
      -- 成功判据：**拿到会话 cookie**。
      --   302/200 都可能，别只看状态码 —— 很多实现失败也回 200 附一个错误页。
      if setc and #setc > 0 then
        self.cookie = setc:match("^%s*([^;]+)")
        self.login_state = "表单登录成功"
        self.session_source = cand.name
        return true, { how = "form", candidate = cand.name,
          cookie_name = cookie_name, cookie = self.cookie,
          status = status, why = L(cand.name, " 返回 HTTP ", tostring(status),
                                   " 并给了 ", tostring(cookie_name)) }
      end
      tried[#tried + 1] = L(cand.name, " -> HTTP ", tostring(status),
        "，但没有 Set-Cookie（", clip(resp, 80), "）")
    else
      tried[#tried + 1] = L(cand.name, " -> ", tostring(err))
    end
  end

  -- ---- 2) Basic 兜底（BASIC_AUTH 模式）------------------------------------
  --  已经被上面那条快路试过就不重复试（又一次阻塞往返，没必要）
  if not wants_basic then
    local ok2, why2 = self:_try_basic(user, pass)
    if ok2 then
      return true, { how = "basic", candidate = "Authorization: Basic",
        why = "表单登录三处都不通，但 Basic 认证通过了" }
    end
    tried[#tried + 1] = why2
  end

  self.login_state = "登录失败"
  return false, { how = "fail", why = table.concat(tried, "\n  "), tried = tried }
end

--- 拿一个可用会话：进程内 > 卡上缓存（25 分钟）> 重新登录
--  @return ok, how(说明串)
function Client:ensure_session()
  if self.cookie or self.auth_header then
    return true, "已在本次会话中登录（" .. tostring(self.login_state) .. "）"
  end
  if not self.base or #self.base == 0 then
    return false, "还没有服务端地址"
  end

  local t, err, age = store.load_session()
  if t and type(t.cookie) == "string" and #t.cookie > 0 then
    if t.server == self.base then
      self.cookie = t.cookie
      self.login_state = "会话缓存命中"
      return true, L("复用卡上的会话缓存（", tostring(age), " 秒前登录）")
    end
    self:_log(L("卡上的会话是另一个服务端的（", tostring(t.server), "），忽略"))
  elseif err then
    self:_log(L("会话缓存不可用：", tostring(err)))
  end

  local ok, info = self:login()
  if not ok then
    return false, info and info.why or "登录失败"
  end
  if info.how == "skip" then
    -- 不需要登录的服务端：**不要**把空 cookie 写进缓存，
    -- 否则下次会误以为"有会话"，反而绕过了 probe_auth
    return true, info.why
  end
  local saved, serr = store.save_session{
    cookie = self.cookie or "",
    auth   = self.auth_header or "",
    server = self.base,
    source = self.session_source,
  }
  if not saved then self:_log(L("会话缓存没写进去：", tostring(serr))) end
  return true, info.why
end

-- ---------------------------------------------------------------------------
-- schema
-- ---------------------------------------------------------------------------
--- Query / Mutation 的类型名（不一定是 "Query" —— 从 schema 问出来）
function Client:root_types()
  if self._root_types then return self._root_types.query, self._root_types.mutation end
  local ok, data = self:graphql(M.ROOT_TYPES_QUERY)
  if not ok or type(data) ~= "table" then return nil, nil end
  local s = data.__schema
  if type(s) ~= "table" then return nil, nil end
  local q = type(s.queryType) == "table" and s.queryType.name or nil
  local m = type(s.mutationType) == "table" and s.mutationType.name or nil
  self._root_types = { query = q, mutation = m }
  return q, m
end

--- Query 根字段名集合 { name -> true }
--  拿不到就返回 nil（调用方必须能接受 nil —— 内省本身可能被禁）
function Client:query_fields()
  if self._query_fields then return self._query_fields end
  local qname = self:root_types()
  if not qname then return nil end
  local ok, data = self:graphql(type_fields_query(qname))
  if not ok or type(data) ~= "table" then return nil end
  local t = data.__type
  if type(t) ~= "table" or type(t.fields) ~= "table" then return nil end
  local set = {}
  for i = 1, #t.fields do
    local f = t.fields[i]
    if type(f) == "table" and f.name then set[f.name] = true end
  end
  self._query_fields = set
  return set
end

--- 拉全量 schema
function Client:introspect()
  local ok, data, err = self:graphql(M.INTROSPECTION)
  if not ok then return false, nil, err end
  if type(data) ~= "table" or type(data.__schema) ~= "table" then
    return false, nil, "响应里没有 __schema（服务端可能禁用了内省）"
  end
  return true, data.__schema
end

-- ---------------------------------------------------------------------------
-- schema 的人话摘要（这是要写回卡上的东西）
-- ---------------------------------------------------------------------------
local function type_ref(t)
  if type(t) ~= "table" then return "?" end
  if t.name then
    return t.name .. (t.kind == "NON_NULL" and "!" or "")
  end
  if t.kind == "LIST" then
    return "[" .. type_ref(t.ofType) .. "]"
  end
  if t.ofType then
    local inner = type_ref(t.ofType)
    return inner .. (t.kind == "NON_NULL" and "!" or "")
  end
  return tostring(t.kind or "?")
end

--- 把 schema 转成一份人类可读的清单
--  重点就是 Query / Mutation 的字段名和参数名 ——
--  今晚只要能带回这份，下次就可以把变体阶梯的首选定死了。
function M.schema_summary(schema)
  if type(schema) ~= "table" then return "（schema 是空的）" end
  local out = {}
  local function put(s) out[#out + 1] = s end

  local types = schema.types or {}
  local by_name = {}
  for i = 1, #types do
    local t = types[i]
    if type(t) == "table" and t.name then by_name[t.name] = t end
  end

  local qname = type(schema.queryType) == "table" and schema.queryType.name or nil
  local mname = type(schema.mutationType) == "table" and schema.mutationType.name or nil
  put("Query 类型：" .. tostring(qname))
  put("Mutation 类型：" .. tostring(mname))

  local function dump_type(kind_label, name)
    if not name or not by_name[name] then
      put("")
      put("== " .. kind_label .. "：拿不到（" .. tostring(name) .. " 不在 types 里）")
      return
    end
    local t = by_name[name]
    local fs = t.fields or {}
    put("")
    put("== " .. kind_label .. "（" .. #fs .. " 个）")
    for i = 1, #fs do
      local f = fs[i]
      if type(f) == "table" and f.name then
        local args = {}
        if type(f.args) == "table" then
          for j = 1, #f.args do
            local a = f.args[j]
            if type(a) == "table" and a.name then
              args[#args + 1] = a.name .. ": " .. type_ref(a.type)
            end
          end
        end
        local sig = f.name
        if #args > 0 then sig = sig .. "(" .. table.concat(args, ", ") .. ")" end
        put("   " .. sig .. "  ->  " .. type_ref(f.type))
      end
    end
  end

  dump_type("Query 根字段", qname)
  dump_type("Mutation 根字段", mname)

  -- 其余类型只列名字 + 字段数（几百个类型全展开没有可读性）
  local others = {}
  for i = 1, #types do
    local t = types[i]
    if type(t) == "table" and t.name and t.name ~= qname and t.name ~= mname then
      local n = (type(t.fields) == "table") and #t.fields or 0
      others[#others + 1] = t.name .. "(" .. tostring(n) .. ")"
    end
  end
  table.sort(others)
  put("")
  put("== 其余类型（" .. #others .. " 个）")
  -- 每行放几个，避免几百行
  local line = {}
  for i = 1, #others do
    line[#line + 1] = others[i]
    if #line >= 5 or i == #others then
      put("   " .. table.concat(line, "  "))
      line = {}
    end
  end
  return table.concat(out, "\n")
end

-- ---------------------------------------------------------------------------
-- 业务查询
-- ---------------------------------------------------------------------------
local function sort_by_title(list)
  local function key(m)
    local t = (type(m) == "table" and (m.title or m.name)) or ""
    return tostring(t):lower()
  end
  table.sort(list, function(a, b) return key(a) < key(b) end)
  return list
end

M.sort_by_title = sort_by_title

--- 把服务端给的章节字段归一化
--  ★ 服务端对"还没抓过页的章节"会把 pageCount 报成 **-1**（既不是 0 也不是 nil）。
--    直接用会显示「共 -1 页」；更糟的是有些循环写成 `1, pageCount` 会算出个负数页。
--    统一归一：负数/缺失一律当成"未知"，另给一个 pages_known 布尔值，
--    界面只读 pages_known —— 这样"未知"和"0 页"永远不会混。
local function normalize_chapters(list)
  for i = 1, #list do
    local c = list[i]
    if type(c) == "table" then
      local n = tonumber(c.pageCount)
      if n == nil or n < 0 then
        c.pageCount = nil
        c.pages_known = false
      else
        c.pageCount = n
        c.pages_known = true
      end
      c.isDownloaded = c.isDownloaded and true or false
    end
  end
  return list
end

M.normalize_chapters = normalize_chapters

--- 库列表
--  @param opts.limit
--  @return ok, list, total, err
function Client:library(opts)
  opts = opts or {}
  local limit = opts.limit or M.LIBRARY_LIMIT

  -- 如果内省拿到了 Query 根字段，就可以把"一定不存在"的变体剔掉，
  -- 少发几次注定失败的往返。★ 但这只是优化：拿不到就照阶梯全试。
  local variants = library_variants(limit)
  local fs = self:query_fields()
  if fs then
    if not fs.mangas then
      self.variant_errors.library = {
        "内省显示 Query 里**没有** mangas 字段（库列表的入口名在服务端这边不同）",
      }
      return false, nil, nil, "Query 根字段里没有 mangas"
    end
    -- mangas 存在 → 全部保留；这里留一个可读的日志，方便回来看是哪条命中的
    self:_log(L("· library：内省确认 Query 有 mangas，按阶梯试 ",
                tostring(#variants), " 条变体"))
  end

  local ok, got, err = self:_try_variants("library", variants,
    function(data, v)
      if type(data) ~= "table" then return false, nil, "data 不是对象" end
      local list, total = M.list_of(data.mangas)
      if list then
        -- ★ 记住命中的是"书架"还是"全站目录"。报告和上屏都要写明 ——
        --   降级到目录是**静默**的，不写出来就完全看不出来（这个坑我们踩过）。
        self.library_scope = (type(v) == "table" and v.scope) or "library"
        return true, { list = list, total = total }
      end
      return false, nil, "data.mangas 三种形态都不匹配"
    end)
  if not ok then return false, nil, nil, err end

  local list = got.list
  if opts.sort ~= false then sort_by_title(list) end
  -- 供调用方/报告读：这次到底读的是书架还是目录
  self.library_scope = self.library_scope or "library"
  return true, list, got.total or #list, nil
end

--- 单本漫画详情
function Client:manga(id)
  local ok, got, err = self:_try_variants("manga", manga_variants(id),
    function(data)
      if type(data) ~= "table" then return false, nil, "data 不是对象" end
      local m = data.manga
      if type(m) == "table" then return true, m end
      return false, nil, "data.manga 不是对象"
    end)
  if not ok then return false, nil, err end
  return true, got, nil
end

--- 章节列表
--  @return ok, list, total, err
function Client:chapters(manga_id, opts)
  opts = opts or {}
  local limit = opts.limit or M.CHAPTER_LIMIT

  local ok, got, err = self:_try_variants("chapters",
    chapter_variants(manga_id, limit),
    function(data)
      if type(data) ~= "table" then return false, nil, "data 不是对象" end
      -- 变体 C：从 manga 里内嵌拿
      if data.manga ~= nil then
        if type(data.manga) ~= "table" then
          return false, nil, "data.manga 不是对象"
        end
        local list, total = M.list_of(data.manga.chapters)
        if list then
          normalize_chapters(list)
          return true, { list = list, total = total }
        end
        return false, nil, "data.manga.chapters 形态不匹配"
      end
      local list, total = M.list_of(data.chapters)
      if list then
        normalize_chapters(list)
        return true, { list = list, total = total }
      end
      return false, nil, "data.chapters 形态不匹配"
    end)
  if not ok then return false, nil, nil, err end

  local list = got.list
  -- Suwayomi 的 sourceOrder 是"源站里的顺序"，chapterNumber 才是给人看的。
  -- 排序字段可能一个都没有 → 那就保持服务端给的顺序（章节序号通常已经是对的）
  local has_order = false
  for i = 1, #list do
    local c = list[i]
    if type(c) == "table" and (c.sourceOrder or c.chapterNumber) then
      has_order = true
      break
    end
  end
  if has_order and opts.sort ~= false then
    local function key(c)
      if type(c) ~= "table" then return 0 end
      return tonumber(c.sourceOrder or c.chapterNumber) or 0
    end
    table.sort(list, function(a, b) return key(a) < key(b) end)
  end
  return true, list, got.total or #list, nil
end

--- 章节图片地址（带重试：服务端可能正在后台抓）
--  @param opts.format  "image/jpeg" 之类 MIME；传 false 表示"原样，不要转格式"
--  @param opts.timeout 本次超时（默认 M.PAGES_TIMEOUT=30；服务端现场抓页要等）
--  @return ok, urls, err, meta   meta = { pageCount, isDownloaded, format, retryable }
--  ★ meta.retryable：这次失败**再试一次有没有可能好**。
--    服务端返回 0 页（还在后台抓）-> true，值得等下一次；
--    超时 / 连不上 / 接口报错 -> false，重试只是白等。
--    调用方据此决定要不要把 N 次尝试跑完（见 suwayomi.lua 的 stop）。
--  ★ urls 是**绝对地址**（服务端给的是相对路径，这里已经补好）。
function Client:chapter_pages(chapter_id, opts)
  opts = opts or {}
  local retries = opts.retries or M.PAGE_RETRIES
  local wait    = opts.wait or M.PAGE_RETRY_WAIT

  -- ★ 默认就要 JPEG：不写 format 服务端会原样吐 WebP，而本机 LÖVE 解不了 WebP。
  local fmt = opts.format
  if fmt == nil then fmt = M.PAGE_FORMAT end
  if fmt == false then fmt = nil end

  local last_err
  for attempt = 1, retries do
    local meta = nil
    local ok, got, err, vm = self:_try_variants("chapter_pages",
      pages_variants(chapter_id, fmt),
      function(data)
        if type(data) ~= "table" then return false, nil, "data 不是对象" end
        local payload = data.fetchChapterPages
        if type(payload) == "table" and type(payload.chapter) == "table" then
          meta = payload.chapter      -- 服务端顺手会告诉你真实页数 / 是否已下载
        end
        local raw = M.pages_of(payload) or M.pages_of(data.chapter)
        if raw == nil then
          -- 有些变体直接返回数组，此时 data 本身就是那个数组
          raw = M.pages_of(data)
        end
        if raw == nil then return false, nil, "payload 里找不到 pages" end
        return true, M.string_list(raw)
      end,
      -- ★ 必须带长超时：这个 mutation 会让服务端现场去源站抓页，实测 2~7s。
      --   用通用那 6s 会超时，然后被误报成"接口全错"。
      { timeout = tonumber(opts.timeout) or M.PAGES_TIMEOUT })

    if ok then
      if #got > 0 then
        -- ★ 服务端给的是相对路径，形如
        --   /api/v1/manga/14434/chapter/1/page/0?format=image%2Fjpeg
        --   format 那段是**服务端自己 URL 编码过**的，这里只能纯拼接。
        --   如果再 encode 一次（% -> %25），服务端就认不出格式，又变回 WebP。
        local urls = {}
        for i = 1, #got do urls[i] = self:abs_url(got[i]) end
        local m = meta or {}
        local pc = tonumber(m.pageCount)
        return true, urls, nil, {
          pageCount    = (pc ~= nil and pc >= 0) and pc or nil,
          isDownloaded = m.isDownloaded and true or false,
          format       = fmt,
          retryable    = false,
        }
      end
      -- 结构对了但一页都没有 → 多半是后台还在下，等一会儿再问
      last_err = L("服务端返回 0 页（第 ", tostring(attempt), "/",
                   tostring(retries), " 次）—— 可能还在后台抓取")
      if attempt < retries then sleep_fn(wait) end
    else
      -- 结构/接口层面的错（含超时/连不上），等多久都不会变，直接返回。
      -- ★ retryable=false：调用方别再把这条路径重试 N 次 ——
      --   超时已经是 30s 了，4 次就是 120 秒不动的画面。
      -- ★ kind：把服务端**明说**的原因（源没登录 / 上游超时）传给上层，
      --   上层据此给出对症的那一步（见 suwayomi.lua 的 on_done）。
      return false, nil, err,
             { retryable = false, kind = vm and vm.kind or nil }
    end
  end
  -- ★ 一路都是 0 页：这是**可能变好**的那种失败（服务端在后台抓），
  --   retryable=true，让调用方再等一轮。
  return false, nil, tostring(last_err), { retryable = true }
end

-- ---------------------------------------------------------------------------
-- 命中记录（写回卡上的实机证据）
-- ---------------------------------------------------------------------------
local OPERATION_ORDER = { "library", "manga", "chapters", "chapter_pages" }

function Client:variant_report()
  local out = {}
  out[#out + 1] = "== 变体命中记录（这是实机证据，回来据此把首选定死）"
  out[#out + 1] = "生成时间：" .. os.date("%Y-%m-%d %H:%M:%S")
  out[#out + 1] = "服务端：" .. tostring(self.base)
  out[#out + 1] = "登录：" .. tostring(self.login_state)
    .. "（" .. tostring(self.session_source or "-") .. "）"
  -- ★★ 「这次读的是书架还是全站目录」必须白纸黑字写下来。
  --    库列表的阶梯最后两条是**目录**查询（垫底兜底），它们语法合法、
  --    语义却是"全站目录"。上次就是降级到那儿命中的，表现是
  --    书架 26 本、界面写 14504 本，而**报告里一个字都没提**。
  if self.library_scope then
    out[#out + 1] = "列表来源：" .. tostring(self.library_scope)
      .. (self.library_scope == "catalog"
          and "  ★★ 这是**全站目录**，不是书架！inLibrary 过滤没生效，要去查根字段/参数名"
          or "（书架 inLibrary）")
  end

  local fs = self._query_fields
  if fs then
    local names = {}
    for k in pairs(fs) do names[#names + 1] = k end
    table.sort(names)
    out[#out + 1] = "Query 根字段（内省得到，" .. #names .. " 个）："
      .. table.concat(names, " ")
  else
    out[#out + 1] = "Query 根字段：内省没拿到（不影响变体阶梯，只是少一条线索）"
  end

  out[#out + 1] = ""
  for i = 1, #OPERATION_ORDER do
    local what = OPERATION_ORDER[i]
    local hit = self.variant_hits[what]
    out[#out + 1] = "--- " .. what .. " ---"
    if hit then
      out[#out + 1] = "  命中：第 " .. tostring(hit.index) .. " 条  " .. hit.name
      out[#out + 1] = "  查询：" .. hit.query
      local earlier = self.variant_errors[what]
      if earlier and #earlier > 0 then
        out[#out + 1] = "  前面 " .. tostring(#earlier) .. " 条失败原因："
        for j = 1, #earlier do out[#out + 1] = "    " .. earlier[j] end
      end
    else
      out[#out + 1] = "  没有命中"
      local errs = self.variant_errors[what]
      if errs then
        for j = 1, #errs do out[#out + 1] = "    " .. errs[j] end
      end
    end
    out[#out + 1] = ""
  end
  return table.concat(out, "\n")
end

--- 把命中记录 + schema 摘要一起写到卡上
--  @return 写入成功的路径列表
function Client:dump_diagnostics(schema)
  local wrote = {}
  local function put(fname, content)
    local paths = store.write_everywhere(fname, content)
    for i = 1, #paths do wrote[#wrote + 1] = paths[i] end
  end

  put("schema-summary.txt", M.schema_summary(schema))
  put("variant-report.txt", self:variant_report())
  if schema then
    -- 原始 schema 也留下：它是唯一"不经过我们理解"的一手材料，
    -- 如果摘要漏了什么，还能回头查原文
    local ok, raw = pcall(json.encode, schema)
    if ok and type(raw) == "string" then
      put("schema-raw.json", raw)
    end
  end
  return wrote
end

return M
