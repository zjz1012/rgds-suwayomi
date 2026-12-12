--[[
  net_async.lua —— 把阻塞的 HTTP 请求挪到后台线程（love.thread）

  ============================================================================
  为什么必须这么做（第二十二轮：实机报了两个真 bug）
  ============================================================================
  用户实测原话：

      「一种是彩图很大的，加载时候感觉加载几页会卡。
        一种是需要服务端调用，整个界面会卡死，等很久才能退出」

  两条的根因是**同一个**：所有网络请求都在主线程里同步跑。
  LÖVE 是单线程的 —— `socket.http.request()` 一发出，主循环就停在那一行：
  这期间画面不刷、触摸不处理、**退出按钮按不动**。
  而本项目的超时给得偏大（章节目录 30 秒），于是"卡死"就是整整 30 秒。

  之前 suwayomi.lua 用过一招缓解：把"连着发 N 次请求"拆成"一步一帧"，
  于是标签能先画出去。但那只能把 N 次停顿摊开，**单次请求内部仍然是冻的** ——
  用户在冻住的那几秒里点退出，一样没反应。

  所以这一层要解决的是"单次请求期间的冻结"，只有两条路：
      ① 把请求挪到别的线程（本模块）
      ② 把 socket 设成非阻塞、自己在主循环里 select
  选 ①：它复用 net.lua 里那套已经调对的 luasocket 语义
  （包括"request() 带 sink 时返回 4 个值、状态码在第 2 位"那个坑），
  而 ② 要手写 HTTP 分块解析 —— 出错的样子是"图片是坏的"，比卡顿更难查。

  ============================================================================
  ★ 硬证据：这份 LÖVE 构建带了线程（不是猜的）
  ============================================================================
  对 `runtime/libs.aarch64/liblove-11.5.so` 做 ELF 字符串扫描：

      luaopen_love_thread     1 处  -> love.thread 被编译进去了
      socket.core             2 处  -> luasocket 也在
      luaopen_socket_core     1 处
      libluajit-5.1.so.2            -> 运行时是 LuaJIT

  但"符号在"不等于"线程里 require('socket.http') 一定成功"：
  thread 是一个**全新的 Lua state**，它的 package.preload / searcher
  与主线程未必一致。所以本模块**用之前先自检** ——
  让 worker 在启动时试着 require，并把结果回报。

  ★ 自检不过就整体退回同步路径（行为等同改造前，不会更糟）。
    这一条是刻意的：掌机上没法调试，"宁可慢，不可废"。

  ============================================================================
  ★ 协议：两个命名 channel
  ============================================================================
    主线程 -> worker   "RGDSA_ASYNC_REQ"
      { id=1, url="…", method="GET", headers={…}, body="…", timeout=6 }
      { id=2, url="…", headers={…}, dest="/卡上/xxx.jpg", decode=true }
      "quit"                                        收尾

    worker -> 主线程   "RGDSA_ASYNC_RES"
      { t="hello", socket=true, image=true, why="…" }          自检结果
      { t="done", id=1, ok=true, status=200, body="…", headers={…} }
      { t="done", id=2, ok=true, path="…", bytes=…, image=<ImageData> }
      { t="done", id=N, ok=false, err="…", status=… }

  ★★ 图片为什么走"线程里直接写盘 + 顺便解码"：
    ① body 不经 channel 回传 —— 一页几百 KB，跨线程要整份复制一次，
       而 imagecache 本来就要把它落盘，让 worker 直接写省一趟搬运；
    ② 解码（newImageData）也在 worker 里做 —— 那正是"大彩图卡顿"的来源，
       主线程只拿到一个 ImageData，交给 love.graphics.newImage 上传即可。
       主线程剩下的事只有"把纹理交给 GPU"，那是没法更省的。

  ============================================================================
  ★ 多 worker
  ============================================================================
  默认开 3 个线程，它们**共同消费同一个 REQ channel**（LÖVE 的 channel
  是线程安全的，天然就是一个工作窃取队列）。3 个够用：
  掌机走 WiFi 时再多的并发也只是互相抢带宽，而"当前这一页"的优先级
  是靠 imagecache 的 prefer() 在主线程队列里保证的 —— 那才是生效的地方。

  ============================================================================
  ★★★ 第二十三轮：上面这个自检在**实机上从来没通过过**
  ============================================================================
  实机回传（一字不改）：

      [async] 自检不过：worker 没回 hello（等了 1.2 秒） -> 全程退回同步请求

  于是"宁可慢不可废"这条回退纪律，变成了"永远慢" —— 所有请求还是
  主线程同步跑。用户看到的正是：

      「正在取…的图片列表这里有四次尝试，尝试期间无法强制退出，触摸页面锁死」

  而这句话**信息量太少**：线程根本没起来？起来了但 require 崩了？通道名不对？
  根子是 worker 里的一句隐含假设 ——「线程里 love 全局一定在」。
  线程是一个全新的 Lua state，那里有什么、没有什么跟主线程**不一样**，
  假设一旦不成立，worker 就在第一行当场死掉、一个字都不回，
  连"为什么"都带不回来。所以这一版：

    ① 每个 love 子模块 **require 优先、全局兜底**，两条路都不通就如实记下；
    ② 启动先写**面包屑文件**（原生 io，与 channel 无关）——
       通道不通时它是唯一还能把真相带回来的路；
    ③ 先推一条**极简 ping**、再推完整的 hello：
       "通道通不通"和"require 通不通"是两件独立的事，分开报才定位得到；
    ④ 自检失败时主线程把 Thread:getError() 与面包屑一起收进 why 和日志；
    ⑤ 探测不再"一次定生死" —— M:reprobe() 给一个重来的入口。

  ============================================================================
  对外 API
  ============================================================================
    M.new{ log=, workers=, clock=, worker_log= }
                     worker_log 是面包屑文件路径（worker 用原生 io 写它）
    M:probe()        启动线程 + 自检；-> ok, why
    M:reprobe()      自检没过之后再来一次（不是终审）
    na.why           自检没过的人话原因（通过时是 "ok"）
                     ★ 读**字段**，不是方法 —— 见文件里那段说明
    M:worker_diag()  把 worker 侧的死因（线程错误 + 面包屑）拼成人话
    M:submit(spec)   -> id（非阻塞）；spec 见上面的协议
    M:poll()         每帧调：把 worker 回件派给 cb，并留一份给协程取
    M:take(id)       -> 结果表 | nil（协程挂起期间每帧来问这个）
    M:waiting()      在途请求数
    M:stats()        { sent, done, failed, bytes, workers }
    M:stop()         通知 worker 收尾（**不等待**，免得退出时反而被卡住）
]]

local M = {}
M.__index = M

local REQ_NAME = "RGDSA_ASYNC_REQ"
local RES_NAME = "RGDSA_ASYNC_RES"

local DEFAULT_WORKERS = 3
-- ★★ 第二十三轮：探测改成**两段**，因为"线程活没活"和"require 通不通"
--    是两个速度差一个数量级的问题：
--      · worker 的头两行就是 crumb + ping —— 线程真跑起来的话，
--        十几毫秒内就该到。所以第一段很短就能判"线程到底有没有活"。
--      · 而 require("socket.http") 要拉 http.lua/ltn12/mime/socket.core，
--        在掌机那块 SD 卡上冷启可能要好几百毫秒甚至更久。
--    原来只给一段 1.2 秒：线程根本没起来时要白等 1.2 秒（其实 0.2 秒就知道），
--    而 require 慢的时候又不够（于是误判成"没起来"）。
local PROBE_PING_WAIT = 1.5     -- 第一段：等 ping（判"线程活没活"）
local PROBE_REQ_WAIT  = 3.5     -- 第二段：ping 到了才等 hello（判"require 通不通"）

-- ===========================================================================
-- worker 源码
-- ===========================================================================
-- ★ 用**内嵌字符串**而不是独立 .lua 文件，理由：
--   1. love.thread.newThread 传字符串是官方支持的形式，不依赖
--      love.filesystem 的搜索路径 —— 而本项目的 source 目录是卡上
--      一个带空格的绝对路径，能少一层"路径对不对"就少一层故障面；
--   2. worker 必须**自给自足**：它跑在另一个 state 里，require 不了
--      主线程的任何东西。字符串形式强迫它保持独立，读代码时一眼看得出。
--
-- ★ 首行是注释（含换行）：LÖVE 用"字符串里有没有换行"判断
--   "这是代码"还是"这是文件名"，不能让它落在文件名分支上。
local WORKER_SRC = [==[
-- RGDSA 异步 worker（跑在 love.thread 里，与主线程只通过 channel 说话）
--
-- ★★ 第二十三轮：这份 worker 是整套异步方案的地基，而它在**实机上一次都没起来过**。
--    主线程只看到「[async] 自检不过：worker 没回 hello（等了 1.2 秒）」，
--    然后就静默退回同步请求 —— 于是 4 次尝试 x 30 秒超时全压在主线程上。
--
--    原来的写法假设了「线程里 love 全局一定在」。线程是一个**全新的 Lua state**：
--    那里有什么、没有什么跟主线程不一样；而假设一旦不成立，
--    worker 就在第一行当场死掉、一个字都不回 —— 连"为什么"都带不回来。
--    所以这一版把"假设"全部换成"探测"：
--      ① 每个 love 子模块先 require、再退到全局，两条路都不通就如实记下；
--      ② 启动先写**面包屑文件**（原生 io，跟 channel 完全无关）——
--         哪怕通道不通，主线程也能从盘上读到"死在哪一步"；
--      ③ 先推一条**极简 ping**，再推完整的 hello：
--         "通道通不通"和"require 通不通"是两件独立的事，分开报才定位得到；
--      ④ 主循环整体包在 pcall 里：崩了也要把死因留在面包屑里。
local RGDS_WLOG = rawget(_G, "RGDS_WLOG") or ""

local function crumb(s)
  if RGDS_WLOG == "" then return end
  local f = io.open(RGDS_WLOG, "a")
  if f then f:write(tostring(s), "\n") f:close() end
end

pcall(crumb, "===== worker 启动 =====")

-- ---------------------------------------------------------------------------
-- ① love 全局到底在不在（这一步决定了后面每一句该怎么写）
-- ---------------------------------------------------------------------------
local LOVEG = rawget(_G, "love")
pcall(crumb, "love 全局=" .. tostring(type(LOVEG)))

--- 取一个 love 子模块：require 优先，全局兜底
--  两条路都试过还不通，就把两边的原因都记下来 —— 这正是原来缺的那句话。
local function sub(name)
  local ok, m = pcall(require, "love." .. name)
  if ok and type(m) == "table" then
    pcall(crumb, "love." .. name .. "=require 可用")
    return m
  end
  local g = LOVEG and LOVEG[name]
  if type(g) == "table" then
    pcall(crumb, "love." .. name .. "=require 失败(" .. tostring(m) .. ")，全局兜底可用")
    return g
  end
  pcall(crumb, "love." .. name .. "=两条路都不通：require=" .. tostring(m))
  return nil
end

local TH    = sub("thread")
local image = sub("image")
local fs    = sub("filesystem")

-- ---------------------------------------------------------------------------
-- ② 两根 channel
-- ---------------------------------------------------------------------------
local REQ, RES
if type(TH) == "table" and type(TH.getChannel) == "function" then
  local ok1, a = pcall(TH.getChannel, "RGDSA_ASYNC_REQ")
  local ok2, b = pcall(TH.getChannel, "RGDSA_ASYNC_RES")
  if ok1 and ok2 and a and b then
    REQ, RES = a, b
    pcall(crumb, "channel=两根都拿到")
  else
    pcall(crumb, "channel=拿不到：REQ=" .. tostring(a) .. " RES=" .. tostring(b))
  end
else
  pcall(crumb, "channel=没有 love.thread.getChannel —— 跟主线程说不上话")
end

-- ---------------------------------------------------------------------------
-- ③ 第一条消息：极简 ping
-- ---------------------------------------------------------------------------
-- ★ 这一条**不带任何 require 结果、不带 ImageData**，它只证明一件事：
--   "线程在跑，而且这条通道能推"。有了它，主线程就能把
--   "通道不通" 和 "worker 死在 require 上" 分开 —— 这是上一轮最缺的信息。
local pinged = false
if RES then
  local okp, perr = pcall(RES.push, RES, { t = "ping", why = "worker 活着" })
  pinged = okp and true or false
  pcall(crumb, "ping 推送=" .. (pinged and "成功" or ("失败：" .. tostring(perr))))
else
  pcall(crumb, "ping 推送=跳过（没有 RES 通道）")
end

-- ---------------------------------------------------------------------------
-- ④ require luasocket
-- ---------------------------------------------------------------------------
local function tryreq(name)
  local ok, m = pcall(require, name)
  if ok and type(m) == "table" then return m end
  return nil, tostring(m)
end

local http,  http_why = tryreq("socket.http")
local ltn12, ltn_why  = tryreq("ltn12")
pcall(crumb, "socket.http=" .. tostring(http and "ok" or http_why))
pcall(crumb, "ltn12=" .. tostring(ltn12 and "ok" or ltn_why))

local img_ok    = type(image) == "table" and type(image.newImageData) == "function"
local socket_ok = http ~= nil and ltn12 ~= nil

-- ---------------------------------------------------------------------------
-- ⑤ 完整 hello（自检回执）
-- ---------------------------------------------------------------------------
-- ★★ 要回答的是**两个独立的问题**：
--    ① 线程里能不能 require luasocket   -> 能不能下载
--    ② ImageData 能不能**传回主线程**    -> 能不能把解码也挪出来
--    ② 必须**真的传一次**才算数："线程里 newImageData 成功"和
--    "这个对象过得了 channel"是两件不同的事，只测前者会把
--    "解码挪线程"建在一个没验证的假设上（这条路的失败形态还特别隐蔽：
--    worker 会崩，主线程只看到"图永远解不出来"）。
local why_parts = {
  "socket.http=" .. (http and "ok" or tostring(http_why)),
  "ltn12=" .. (ltn12 and "ok" or tostring(ltn_why)),
  "love.image=" .. (img_ok and "ok" or "缺失"),
}

local hello = {
  t      = "hello",
  socket = socket_ok,
  image  = img_ok,
  ping   = pinged,
  why    = table.concat(why_parts, " "),
}

if img_ok then
  local okp, probe = pcall(image.newImageData, 2, 2)
  if okp and probe then
    hello.probe_image = probe
  else
    hello.why = hello.why .. " / newImageData(2,2)=" .. tostring(probe)
  end
end

if RES then
  local okpush, perr = pcall(RES.push, RES, hello)
  if not okpush then
    -- 传不过去：把 ImageData 摘掉，重报一次（自检结果照样要送出去）
    pcall(crumb, "hello 第一次推送失败：" .. tostring(perr) .. "（摘掉探针图重推）")
    hello.probe_image = nil
    hello.transfer = "ImageData 过不了 channel：" .. tostring(perr)
    hello.why = hello.why .. " / " .. hello.transfer
    pcall(RES.push, RES, hello)
  end
  pcall(crumb, "hello 推送完成：" .. hello.why)
else
  pcall(crumb, "hello 没推 —— 没有 RES 通道（只有面包屑能把话带回去）")
end

-- ---------------------------------------------------------------------------
-- 一次 HTTP 往返（照 net.lua 里已经调对的那套语义写）
-- ---------------------------------------------------------------------------
-- ★ 返回值形态必须和主线程那份一致：带 sink 时 request() 返回四个值
--   (1, code, headers, status_line)，**状态码在第二位**。
--   net.lua 上因为这个吃过一次亏（所有探测都显示 "HTTP 1"），这里照抄结论。
local function do_http(job)
  local chunks = {}
  local res = {
    url     = job.url,
    method  = job.method or "GET",
    headers = job.headers or {},
    sink    = ltn12.sink.table(chunks),
    redirect = false,          -- 不自动跟随：重定向本身是信息
    timeout  = job.timeout or 6,
  }
  if job.body then res.source = ltn12.source.string(job.body) end

  local pok, r1, r2, r3, r4 = pcall(http.request, res)
  local body = table.concat(chunks)

  if not pok then
    return { ok = false, err = "请求异常：" .. tostring(r1), body = body }
  end
  local status, headers
  if type(r2) == "number" then
    status, headers = r2, r3
  elseif type(r1) == "number" then
    status, headers = r1, r2
  end
  if not status then
    return { ok = false, err = "取不到状态码：" .. tostring(r2), body = body }
  end
  return { ok = true, status = status, body = body, headers = headers }
end

local function write_atomic(dest, data)
  -- .part + rename：下载中途断掉时不会在缓存里留一个"看着像好图"的残骸
  -- （imagecache 的 exists() 会把 0 字节当不存在，但半个文件就不行了）
  local part = dest .. ".part"
  local f, oerr = io.open(part, "wb")
  if not f then return false, "写不了 " .. tostring(part) .. "：" .. tostring(oerr) end
  local okw, werr = f:write(data)
  f:close()
  if not okw then
    os.remove(part)
    return false, "写失败：" .. tostring(werr)
  end
  os.remove(dest)
  local okr, rerr = os.rename(part, dest)
  if not okr then
    os.remove(part)
    return false, "改名失败：" .. tostring(part) .. " -> " .. tostring(dest) ..
                  "：" .. tostring(rerr)
  end
  return true
end

--- 在 worker 里解码一张**已经在盘上**的图
--  ★ 绝对路径不能直接喂给 newImageData（它按 love.filesystem 搜索路径解析），
--    这条在 imagecache 里已经踩过（skill 9.15 / 9.33）。这里照抄那条结论：
--    native io 读字节 -> love.filesystem.newFileData -> newImageData。
local function decode_file(path)
  if not img_ok then return nil, "这个线程里没有 love.image" end
  local f = io.open(path, "rb")
  if not f then return nil, "打不开 " .. tostring(path) end
  local bytes = f:read("*a")
  f:close()
  if not bytes or #bytes == 0 then return nil, "文件是空的" end

  if fs and fs.newFileData then
    local okfd, fd = pcall(fs.newFileData, bytes, "rgds_async.img")
    if okfd and fd then
      local okd, id = pcall(image.newImageData, fd)
      if okd and id then return id end
      return nil, "newImageData(FileData)：" .. tostring(id)
    end
  end
  local okd, id = pcall(image.newImageData, path)
  if okd and id then return id end
  return nil, "newImageData：" .. tostring(id)
end

-- ---------------------------------------------------------------------------
-- 主循环
-- ---------------------------------------------------------------------------
-- ★★ 整体包在 pcall 里：worker 崩掉时至少把死因留在面包屑上，
--    而不是像原来那样"静默消失、主线程只看到没回 hello"。
local function main()
  while true do
    local job = REQ:demand()          -- 阻塞等活（这里是后台线程，冻住没关系）
    if job == nil or job == "quit" then break end

    if type(job) == "table" then
      local out

      if job.kind == "download" then
        local r = do_http{
          url = job.url, method = "GET", headers = job.headers,
          timeout = job.timeout or 8,
        }
        if not r.ok then
          out = { ok = false, err = r.err, status = r.status }
        elseif r.status ~= 200 then
          local hint = ""
          if r.status == 401 or r.status == 403 then
            hint = "（图片端点也要认证 —— Authorization 头没带上？）"
          end
          out = { ok = false, status = r.status,
                  err = "HTTP " .. tostring(r.status) .. hint }
        elseif type(r.body) ~= "string" or #r.body == 0 then
          out = { ok = false, err = "响应正文是空的（status=" .. tostring(r.status) .. "）" }
        else
          local okw, werr = write_atomic(job.dest, r.body)
          if not okw then
            out = { ok = false, err = werr }
          else
            out = { ok = true, status = r.status, path = job.dest, bytes = #r.body }
            -- ★ decode 可选：主线程说"顺便解一下"才解。
            --   解不出来**不算下载失败** —— 盘上那份是好的，
            --   主线程会退回自己那条解码路（并把它记进日志）。
            if job.decode then
              local id, derr = decode_file(job.dest)
              if id then out.image = id else out.decode_err = derr end
            end
          end
        end

      elseif job.kind == "decode" then
        local id, derr = decode_file(job.dest)
        if id then
          out = { ok = true, path = job.dest, image = id }
        else
          out = { ok = false, err = derr }
        end

      else
        -- 默认：普通 API 请求（body 以字符串回传）
        local r = do_http(job)
        if r.ok then
          out = { ok = true, status = r.status, body = r.body, headers = r.headers }
        else
          out = { ok = false, err = r.err, status = r.status, body = r.body }
        end
      end

      if out then
        out.id = job.id
        out.t  = "done"
        RES:push(out)
      end
    end
  end
end

if REQ and RES then
  local okm, merr = pcall(main)
  if not okm then pcall(crumb, "!! worker 主循环崩了：" .. tostring(merr)) end
else
  pcall(crumb, "worker 没进主循环（缺 REQ 或 RES 通道）")
end
pcall(crumb, "===== worker 结束 =====")
]==]

--- 造一份 worker 源码（把面包屑文件路径注入进去）
--  ★ 用 %q 注入而不是字符串手拼：路径里有空格、反斜杠、中文，
--    手拼一个引号很容易拼出一个"语法就错了"的 worker ——
--    而那种失败在主线程看就是"没回 hello"，跟这次那个 bug 一模一样，
--    等于把新故障伪装成老故障。%q 会把它安全地引起来。
local function worker_source(logpath)
  return string.format("local RGDS_WLOG = %q\n", logpath or "") .. WORKER_SRC
end

-- ===========================================================================
-- 主线程侧
-- ===========================================================================
function M.new(opts)
  opts = opts or {}
  local self = setmetatable({}, M)
  self.log       = opts.log
  self.n_workers = tonumber(opts.workers) or DEFAULT_WORKERS
  self.clock     = opts.clock or function() return os.time() end
  -- ★★ 第二十三轮：worker 的面包屑文件路径。
  --    worker 跑在另一个 Lua state 里，这条路径是**唯一**一条跟 channel
  --    无关的回传通道 —— 通道不通时全靠它说清"死在哪一步"。
  self.worker_log = opts.worker_log
  self.saw_ping   = false

  self.state     = "idle"     -- idle / probing / ok / fail / stopped
  self.why       = "还没探测"
  self.threads   = {}
  self.req       = nil
  self.res       = nil

  self.next_id   = 0
  self.inflight  = {}         -- id -> { cb=..., at=... }
  self.done      = {}         -- id -> 结果（等协程来取）
  self.fails     = 0

  self.sent      = 0
  self.recv      = 0
  self.bytes     = 0
  return self
end

function M:_diag(s)
  if self.log then pcall(self.log, "[async] " .. tostring(s)) end
end

--- 把 worker 侧的死因收集成人话
--  @return string
--
--  ★★ 两条**独立**的取证通道，缺一不可：
--    ① Thread:getError() —— LÖVE 会把"线程里的 Lua 错误"挂在这儿；
--    ② 面包屑文件       —— 线程**连启动都没走到**时，① 也是空的。
--    这一轮就是被"只有一句没回 hello"卡了两轮，所以两条都收。
function M:worker_diag()
  local parts = {}

  for i = 1, #self.threads do
    local th = self.threads[i]
    local ok, e = pcall(function() return th:getError() end)
    if ok and e ~= nil and e ~= false and tostring(e) ~= "" then
      parts[#parts + 1] = "#" .. tostring(i) .. " 线程报错：" .. tostring(e)
    end
  end

  if self.worker_log then
    local f = io.open(self.worker_log, "r")
    if f then
      local txt = f:read("*a") or ""
      f:close()
      local ls = {}
      for l in txt:gmatch("[^\r\n]+") do ls[#ls + 1] = l end
      if #ls > 0 then
        parts[#parts + 1] = "worker 面包屑：" .. table.concat(ls, " | ")
      else
        parts[#parts + 1] = "面包屑是空的（worker 连第一行都没写出来）"
      end
    else
      parts[#parts + 1] = "面包屑文件读不到（" .. tostring(self.worker_log) .. "）"
    end
  end

  if #parts == 0 then parts[1] = "worker 侧什么都没留下" end
  return table.concat(parts, "；")
end

--- 自检：能不能用 love.thread + 线程里能不能 require luasocket
--  @return ok(boolean), why(string)
--
--  ★ 这是**唯一**一处肯阻塞的地方，而且只发生在启动时一次。
--  ★★ 第二十三轮：改成**两段式**，并且把 worker 能留下的东西全收回来。
--     实机原话是「worker 没回 hello（等了 1.2 秒）」，然后就静默退回同步 ——
--     那句话把三种完全不同的病归成了一句：线程没起来 / 起来了但 require 崩了 /
--     通道对不上。两段式 + 面包屑 + getError 之后，一次运行就能分清楚。
function M:probe()
  if self.state == "ok" or self.state == "fail" or self.state == "stopped" then
    return self.state == "ok", self.why
  end

  local love = rawget(_G, "love")
  if not (love and love.thread and love.thread.newThread
          and love.thread.newChannel) then
    self.state, self.why = "fail", "没有 love.thread（这份 LÖVE 构建没带线程）"
    self:_diag("自检不过：" .. self.why .. " -> 全程退回同步请求")
    return false, self.why
  end

  local okc, req = pcall(love.thread.newChannel, REQ_NAME)
  if not okc or not req then
    self.state, self.why = "fail", "建不了 request channel：" .. tostring(req)
    self:_diag("自检不过：" .. self.why)
    return false, self.why
  end
  local okc2, res = pcall(love.thread.newChannel, RES_NAME)
  if not okc2 or not res then
    self.state, self.why = "fail", "建不了 result channel：" .. tostring(res)
    self:_diag("自检不过：" .. self.why)
    return false, self.why
  end

  -- ★ 清掉上一次残留（同名 channel 是全局的；重进应用时可能还有旧消息）
  pcall(req.clear, req)
  pcall(res.clear, res)
  self.req, self.res = req, res
  self.state = "probing"

  -- ★ 面包屑文件先截断：这一轮只看这一轮写的东西
  if self.worker_log then
    local f = io.open(self.worker_log, "w")
    if f then f:close() end
  end

  local src = worker_source(self.worker_log)
  local started = 0
  for i = 1, self.n_workers do
    local okt, th = pcall(love.thread.newThread, src)
    if okt and th then
      local oks, serr = pcall(th.start, th)
      if oks then
        self.threads[#self.threads + 1] = th
        started = started + 1
      else
        self:_diag("第 " .. i .. " 个 worker 起不来：" .. tostring(serr))
      end
    else
      self:_diag("第 " .. i .. " 个 worker 造不出来：" .. tostring(th))
    end
  end

  if started == 0 then
    self.state, self.why = "fail", "worker 线程一个都没起来"
    self:_diag("自检不过：" .. self.why)
    return false, self.why
  end

  -- ---- 收消息 ------------------------------------------------------------
  local timer = love.timer
  local function collect(limit)
    local waited, ping, hello = 0, false, nil
    while waited < limit do
      local m = res:pop()
      while type(m) == "table" do
        if m.t == "ping" then ping = true
        elseif m.t == "hello" then hello = m end
        m = res:pop()
      end
      if hello then break end
      if not (timer and timer.sleep) then break end
      timer.sleep(0.01)
      waited = waited + 0.01
    end
    return ping, hello, waited
  end

  -- 第一段：worker 的头两行就是 crumb + ping —— 线程真跑起来的话很快就到
  local ping, hello, waited = collect(PROBE_PING_WAIT)
  -- ★ 第二段：**ping 到了、hello 没到**才等。这时已经能确定"线程在跑、
  --   通道是通的"，剩下唯一可能的卡点就是 require（冷卡上会很慢）。
  --   反过来说：连 ping 都没到，就不用等了 —— 线程根本没跑起来。
  if not hello and ping then
    local _, h2, w2 = collect(PROBE_REQ_WAIT)
    hello = h2
    waited = waited + w2
  end
  ping = ping or (type(hello) == "table" and hello.ping == true)
  self.saw_ping = ping and true or false

  if type(hello) ~= "table" or hello.t ~= "hello" then
    self.state = "fail"
    local tail = ping
      and "（通道是通的，但它没走到发 hello 那一步 —— 卡在 require 上）"
      or "（连最简的一条 ping 都没回来 —— 线程里根本没跑起来）"
    self.why = "worker 没回 hello（等了 " .. string.format("%.1f", waited) ..
               " 秒）" .. tail .. "；" .. self:worker_diag()
    self:_diag("自检不过：" .. self.why .. " -> 全程退回同步请求")
    return false, self.why
  end
  if not hello.socket then
    self.state = "fail"
    self.why = "worker 里 require 不到 luasocket：" .. tostring(hello.why)
    self:_diag("自检不过：" .. self.why .. " -> 全程退回同步请求")
    return false, self.why
  end

  self.state = "ok"
  self.why = "ok"
  self.have_image = hello.image and true or false
  -- ★ "能不能把 ImageData 传回主线程" —— 只有**真收到**那个探针图才算数。
  --   收到不到就退回"主线程解码"，功能不受影响，只是少省一点 CPU。
  self.transfer_image = (hello.probe_image ~= nil)

  -- ★★ 把**其余 worker 的 hello** 清掉。
  --    每个 worker 启动时都会回一条 hello（它们各自报告"我这边能看到什么"），
  --    而探测只需要第一条。不清的话，剩下 N-1 条会一直躺在结果 channel 里，
  --    随后第一次 poll 会把它们当成"回件"数进去 —— poll 的返回值瞬间虚高，
  --    而它正是上层用来判断"这一帧有没有收到东西"的依据。
  --    （poll 里也做了防御：没有 id 的消息一律不算回件。）
  pcall(res.clear, res)

  self:_diag(string.format(
    "自检通过：%d 个 worker，线程内解码=%s，ImageData 跨线程=%s（%s）",
    started,
    self.have_image and "可用" or "不可用",
    self.transfer_image and "可用" or "不可用",
    tostring(hello.why)))
  return true, self.why
end

--- 重新自检
--  @return ok, why
--
--  ★★ 第二十三轮：自检不过**不该是终审**。
--    原来 fail 是永久状态 —— 实机上启动那一次没赶上，这一整局就都退化成
--    同步请求（然后就是"触摸锁死"）。给一个重来的入口，成本极低。
--  ★ 只允许从 fail 重来：状态是 ok 就没必要；probing 期间不能重入。
function M:reprobe()
  if self.state == "ok" then return true, self.why end
  if self.state == "probing" then return false, self.why end

  -- ★ 之前失败留下的 worker 还在 demand() 上等着 —— 让它们自己走。
  --   不赶走的话，它们会继续吃新提交的请求（"两个工人抢一个活"），
  --   而且旧 worker 是带着旧假设跑起来的。
  if self.req then
    for i = 1, #self.threads do pcall(self.req.push, self.req, "quit") end
  end
  for i = #self.threads, 1, -1 do self.threads[i] = nil end

  self.state = "idle"
  self.why = "还没探测"
  return self:probe()
end

function M:available()
  if self.state == "idle" then self:probe() end
  return self.state == "ok"
end

-- ★★ 第二十四轮：这里原来定义过一个 why 方法（用 `M:why()` 那种完整的
--    函数写法，一行 return self.why）。
--    它**必然坏**：probe() 会把 **实例字段** self.why 设成字符串，
--    而实例字段会遮蔽 metatable 上的同名方法 —— 于是 `inst:why()` 变成
--    "调用一个字符串"，报 attempt to call a string value (method 'why')。
--    它同时是**死代码**：全项目（含测试）一个调用者都没有，
--    只有本文件头部的文档列过它一行。留着只会等下一个踩进来的人。
--    要读原因请用实例字段 `na.why`，或 `na:stats().why`。

--- 线程里能不能解码
--  ★ 两个条件都要：线程里有 love.image，**且** ImageData 过得来 channel。
--    不满足就退回主线程解码（功能一样，只是"大彩图"还得占主线程那一段）。
function M:can_decode_in_thread()
  return self.state == "ok"
     and self.have_image == true
     and self.transfer_image == true
end

--- 提交一个请求（非阻塞）
--  @param spec  见文件头协议
--  @param cb    可选 function(result_table)
--  @return id | nil（自检没过时返回 nil，调用方走同步）
function M:submit(spec, cb)
  if self.state ~= "ok" then return nil end
  if type(spec) ~= "table" or type(spec.url) ~= "string" or #spec.url == 0 then
    return nil
  end
  self.next_id = self.next_id + 1
  local id = self.next_id
  spec.id = id
  self.inflight[id] = { cb = cb, at = self.clock() }
  self.sent = self.sent + 1
  local okp, err = pcall(self.req.push, self.req, spec)
  if not okp then
    self.inflight[id] = nil
    self.sent = self.sent - 1
    self:_diag("提交失败：" .. tostring(err))
    return nil
  end
  return id
end

--- 每帧调：收 worker 回件
--  @return 这一帧收到几件（**只数真正的回件**，见下面 id == nil 那段）
function M:poll()
  if self.state ~= "ok" then return 0 end
  local n = 0
  while true do
    local r = self.res:pop()
    if type(r) ~= "table" then break end

    local id = r.id
    if id == nil then
      -- ★★ 没有 id 的消息不是"回件"，直接丢掉、也**不计数**。
      --    来源是启动阶段：每个 worker 都会回一条 hello，而探测只取第一条，
      --    其余几条会陆续留在这里。把它们算成回件的话，
      --    poll 的返回值（上层据此判断"这一帧收没收到东西"）就是假的。
      --    这里**不做 diag 日志**：启动时最多 2 条，不值得污染日志。
    else
      -- ★★ 第二十四轮：n / recv 和 fails / bytes 一样，必须在 `if job then` 里。
      --   原来它们在 id ~= nil 分支里**无条件**加 —— 于是被 abandon() 放弃的
      --   请求回来时也会把"这一帧收到几件"和 recv 顶上去，
      --   让"已经取消"看起来像"请求还在进行"（而 fails/bytes 却不算，自相矛盾）。
      local job = self.inflight[id]
      if job then
        n = n + 1
        self.recv = self.recv + 1
        self.inflight[id] = nil
        if not r.ok then self.fails = self.fails + 1 end
        if type(r.body) == "string" then self.bytes = self.bytes + #r.body
        elseif tonumber(r.bytes) then self.bytes = self.bytes + tonumber(r.bytes) end
        -- ★ 回调失败不能把整帧带走（回调是宿主给的）
        if job.cb then pcall(job.cb, r) end
        -- ★★ 第二十四轮：只有"还在等的那件"才留一份给协程取（take()）。
        --    原来是无条件 self.done[id] = r —— 被 abandon() 取消掉的请求
        --    回来时还会往里塞，done 表于是永远涨（而且下一轮 poll 会把它
        --    算成"这一帧收到了东西"，与"已取消"的事实不符）。
        self.done[id] = r
      end
    end
  end
  return n
end

--- 取走某个 id 的结果（协程挂起期间每帧来问）
function M:take(id)
  local r = self.done[id]
  if r then self.done[id] = nil end
  return r
end

--- ★★ 第二十四轮：丢弃所有在途 / 已回但没人取的结果。
--  用户按【取消】时调。被摘掉的协程永远不会来 take 了，留着这些条目的
--  后果有两个：done 表一直涨；而且下一轮 poll 会把它算成"这一帧收到了
--  东西"，与"已经取消"这个事实不符。
--  ★ 刻意**不**通知 worker：那条请求本来就在飞，让它自己超时结束即可
--    （worker 侧不需要知道宿主已经不要了）。
function M:abandon()
  local n = 0
  for id in pairs(self.inflight) do self.inflight[id] = nil; n = n + 1 end
  for id in pairs(self.done) do self.done[id] = nil; n = n + 1 end
  return n
end

function M:waiting()
  local n = 0
  for _ in pairs(self.inflight) do n = n + 1 end
  return n
end

function M:stats()
  return {
    state   = self.state,
    why     = self.why,
    workers = #self.threads,
    sent    = self.sent,
    recv    = self.recv,
    fails   = self.fails,
    waiting = self:waiting(),
    bytes   = self.bytes,
    -- ★ 第二十三轮：ping 通了没 —— "线程活没活"和"require 通不通"
    --   分开报之后，诊断板上多一个能一眼看出差别的量。
    saw_ping = self.saw_ping and true or false,
  }
end

--- 收尾
--  ★ 刻意**不等待**线程结束：退出路径上再阻塞一下，正是这轮要消灭的东西。
--    worker 收到 "quit" 会从 demand() 返回并自然结束；LÖVE 退出时会清理。
function M:stop()
  if self.state == "ok" or self.state == "probing" then
    pcall(self.req.push, self.req, "quit")
  end
  self.state = "stopped"
end

return M
