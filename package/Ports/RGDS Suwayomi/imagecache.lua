--[[
  imagecache.lua —— 封面 / 漫画页的下载 + 解码 + 缓存

  ============================================================================
  它要解决的三件事
  ============================================================================
    1. **别重复下载**。一本漫画的封面会在列表里、详情页里都出现；
       读完一话再退回去看，也不该重新下一遍。所以先查内存，再查磁盘。

    2. **别把主循环卡死**。luasocket 的 socket.http 是**阻塞**的，
       而 LÖVE 的 love.graphics.newImage **只能在主线程**调。
       所以这一层的形状是：
           抓取（可以慢、可以将来挪到线程里）→ 落盘
           解码（必须主线程）→ 在 update() 里做
       并且 update() **每帧只处理有限张**（budget），
       这样界面在加载过程中仍然每帧都有机会画 —— 用户看得见"在加载"，
       而不是黑屏几秒然后突然出现。

    3. **失败了要有明确的落点**。网络抖动、服务端 404、图片格式不支持，
       这三种都不该让应用崩或者空着 —— 调用方拿到的是一句人话 +
       一个布尔值，自己去画占位块。**失败也会被记住**（负缓存），
       否则每一帧都会去重试同一个坏 URL。

  ============================================================================
  ★ 为什么把 fetch / decode / exists / now 都做成可注入的
  ============================================================================
  这一层是本项目里唯一"既碰网络又碰图形"的模块 —— 而这两样在离线
  测试环境里都没有。如果把它们硬写死在模块里，这个模块就**永远测不了**，
  而那恰恰是最容易出错的部分（缓存键冲突、负缓存没生效、budget 不生效、
  临时文件残留……）。

  所以：默认实现走 net.lua + love.image/love.graphics，
  测试里换成假实现，逻辑本身（缓存、去重、预算、失败记忆）是**真代码**。

  ============================================================================
  对外 API
  ============================================================================
    M.new{ dir=, budget=, fetch=, decode=, exists=, remove=, now=,
           max_memory=, retry_after=, timeout=, headers= }
           headers = function(url) -> { ["Authorization"] = "Basic ..." } | nil
                     （图片端点要认证；不传就是裸请求，401）
    M:key(url)            稳定的缓存键（同一 URL 永远同一个键）
    M:path(url)           磁盘上的文件路径
    M:image(url)          已经解好的图（没有就 nil，不触发下载）
    M:size(url)           w, h 两个数（没解好就 nil）
                          ★ 第二十八轮：以前返回 { w=, h= } 一张表 ——
                            每帧有 5 处调它，等于每帧白建 5 张表喂 GC。
    M:request(url, cb)    排队请求；cb(ok, image_or_err, url)
    M:update()            每帧调；处理有限张
    M:pending()           队列里还有多少
    M:recently_failed(url) 这个 URL 是不是刚刚失败过（负缓存里）
                           ★ 名字不叫 failed —— 那是**计数字段**的名字，
                             同名字段会遮蔽同族方法（见下面那条说明）
    M:stats()             { hits, misses, failed, decoded, bytes,
                            released, disk_files, disk_bytes, disk_removed, … }
    M:has_memory(url) / M:drop(url) / M:clear_memory()
    M:prune_disk([max])   把 cache/ 删到 max 字节以内；顺手清 .part 残骸
                           （不问就调用也没事：第一帧会自动跑一次）
    M:reset_stats()

  ★★ 第二十六轮：内存有上限，磁盘此前**一个字节的上限都没有** ——
     cache/ 只写不删。这不是"省空间"，是**防止卡写满**：
     卡满之后 io.open(..., "w") 会全部静默返回 nil，
     于是会话/书架/设置一起存不下去 —— 用户看到的症状是
     「登录怎么又失效了」，根因却在图片缓存。
     另外，全项目此前**一次 release() 都没有**，纹理还回去的时机由 GC 说了算。
]]

local M = {}

local DEFAULT_BUDGET      = 1       -- 每帧最多处理几张（= 一次网络往返）
local DEFAULT_MAX_MEMORY  = 24      -- 内存里最多留几张解好的图
-- ★★ 第二十三轮：**光有条数上限是不行的**。
--    实机证据：漫画 13982（偷窥）的页是 720x4200 的长条图。
--      720 x 4200 x 4 字节 = 12.1 MB / 张，24 张 = **290 MB 纹理**
--    而掌机的内存是和 GPU 共享的 —— 于是"翻几页之后整个系统都开始卡"。
--    条数上限是按**普通页**（800x1124 ≈ 3.6 MB）估出来的，遇到长条图就失效：
--    24 张普通页 = 86 MB（没问题），24 张长条图 = 290 MB（要命）。
--    所以再压一道**字节上限**，两条谁先到算谁。
local DEFAULT_MAX_BYTES   = 96 * 1024 * 1024
local DEFAULT_RETRY_AFTER = 60      -- 失败后多久允许重试（秒）
local DEFAULT_TIMEOUT     = 8
-- ★★ 第二十六轮：**磁盘**也要有上限（第二十五轮体检的 P1）。
--    内存 96 MB 有上限，cache/ 却只写不删 —— 读过的每一页都留一份 jpg。
--    512 MB 是按"够放几本读过的书"定的（掌机 TF 卡常见 32–128 GB）：
--    真到快满时才收手，平时完全不打扰（清理只在启动后跑一次）。
local DEFAULT_DISK_MAX    = 512 * 1024 * 1024

-- ---------------------------------------------------------------------------
-- 缓存键
-- ---------------------------------------------------------------------------
-- ★ 不能用 bit 库：LuaJIT 有 require("bit")，而离线测试跑的 Lua 5.5 没有
--   （它用原生位运算符）。两边共用的东西只有算术。
-- ★ 也不能用"一次大乘法再取模"：LuaJIT 的数字是 double，
--   h * 16777619 会超过 2^53 丢精度，同一 URL 在不同环境下算出不同的键 ——
--   那会让缓存永远命中不了，而且完全不报错。（djb2 每次只乘 33，
--   中间值不超过 2^37，两种运行时都安全。）
--
-- 两个独立的 djb2 变体拼成 64 位：单用 32 位的话，几千个 URL 的
-- 碰撞概率就有千分之几 —— 而碰撞的表现是"这本漫画显示了另一本的封面"，
-- 极其难查。两个拼起来实际等于不可能碰。
local function djb2(s, seed)
  local h = seed
  for i = 1, #s do
    h = (h * 33 + s:byte(i)) % 4294967296
  end
  return h
end

--- 稳定的缓存键：同一 URL 永远得到同一个键
function M.hash(url)
  url = tostring(url or "")
  local h1 = djb2(url, 5381)
  local h2 = djb2(url, 2166136261 % 4294967296)
  -- 长度也掺进去：能便宜地打散"前缀相同、长度不同"的一批 URL
  h2 = (h2 * 33 + #url) % 4294967296
  return string.format("%08x%08x", h1, h2)
end

local EXT_OK = {
  png = true, jpg = true, jpeg = true, gif = true, bmp = true, webp = true,
  tga = true, ["pnm"] = true,
}

--- 从 URL 里取扩展名（决定落盘时的文件名）
--  ★ 留着真实扩展名不是为了解码（LÖVE 会嗅探内容），而是为了
--    在卡上翻日志/看列表时能一眼认出这是什么。
function M.ext_for(url)
  local e = tostring(url or ""):match("%.(%w%w%w%w?)%s*$")
  if e then
    e = e:lower()
    if EXT_OK[e] then return e end
  end
  return "img"
end

-- ---------------------------------------------------------------------------
-- 默认实现（真机用；测试里会被换掉）
-- ---------------------------------------------------------------------------
local function default_exists(path)
  local f = io.open(path, "rb")
  if not f then return false end
  -- ★ 0 字节的文件要当成"不存在"：上一次下载中断会留下这种残骸，
  --   而它会让 newImageData 报一个完全看不懂的解码错。
  local n = f:seek("end")
  f:close()
  return n and n > 0
end

-- ★★ 第二十六轮：**必须把结果返回出去**。原来直接 `os.remove(path)`，
--    调用方永远看不出删没删掉 —— 而清理的记账正是靠这个返回值。
--    （本机有过教训：删除动作"退出码 0 但文件还在"，只信返回值也会被骗，
--     所以下面 prune 记账时还要求"删完复核"。）
local function default_remove(path)
  return os.remove(path)
end

--- 把一张图**显式**还回去，而不是等 GC 的时机
--  @return true = 确实 release 了 / false = 这对象没有 release（假图、旧版 LÖVE）
--
--  ★★ 第二十六轮：全项目此前一次 release 都没有，内存 100% 靠 GC。
--     "记账上限 96 MB"只是**估计** —— 恰好 GC 还没跑的时候，实际占用高于它。
--     第二十三轮实机"越翻越卡"就是这一族。
--  ★ 为什么全程 pcall：这里会被喂进测试的假图、也会喂进真的 Image；
--    而"还内存"这件事**永远不该把应用弄崩**。
local function release_img(img)
  if img == nil then return false end
  local okf, fn = pcall(function() return img.release end)
  if not okf or type(fn) ~= "function" then return false end
  local oks = pcall(fn, img)
  return oks and true or false
end

--- 列出一个目录下的文件，**按修改时间从旧到新**：{ {name=, size=}, … }
--  ★ 为什么是 `ls -lrt` 而不是 `find -printf '%T@'`：
--    busybox 的 find **没有** -printf；busybox 的 ls 也未必支持 --time-style。
--    而 `-t`（按时间排序）+ `-r`（反序）两边都有 ——
--    于是"哪个更旧"**不需要解析时间字段，顺序本身就是答案**。
--  ★ 解析只认"首字符是 - 的行"，`total 1234` 之类自然被跳过；
--    字段取"第 5 段是大小、最后一段是名字"（我们的文件名是 32 位 hex，不含空格）。
--  ★ 目录名里带单引号就放弃：拼 shell 命令时那是注入面，宁可不清理。
local function default_list_dir(dir)
  if type(dir) ~= "string" or #dir == 0 then return nil, "目录为空" end
  if dir:find("'", 1, true) then
    return nil, "目录名里有单引号，不拼 shell 命令"
  end
  local p = io.popen("ls -lrt '" .. dir .. "' 2>/dev/null")
  if not p then return nil, "io.popen 不可用（列不出目录）" end
  local out = p:read("*a") or ""
  p:close()

  local list = {}
  for line in out:gmatch("[^\r\n]+") do
    if line:sub(1, 1) == "-" then
      local size = tonumber(line:match("^%S+%s+%S+%s+%S+%s+%S+%s+(%d+)%s"))
      local rest = line:match("^%S+%s+%S+%s+%S+%s+%S+%s+%d+%s+(.+)$")
      local name = rest and rest:match("([^%s]+)$")
      if size and name and name ~= "." and name ~= ".." then
        list[#list + 1] = { name = name, size = size }
      end
    end
  end
  return list
end

--- 默认抓取：用 net.lua 下到文件
--  ★ 先写 .part 再改名。中途失败/断电留下的半截文件不会冒充成完整缓存。
--
--  ★★★ 这里原来把返回值顺序写错了，是本次修掉的一个真 bug：
--      net.do_request 返回的是 (ok, status, body, err, ...)，而老代码是
--          local body, status, err = netmod.get(url, timeout)
--      于是 body 拿到的是**布尔值 ok**、err 拿到的是**响应正文**。
--      后果不是"显示错"，而是 `f:write(body)` 往文件里写布尔值 →
--      bad argument to 'write' (string expected, got boolean)，**每张图都崩**。
--      为什么一直没暴露：① 单元测试注入了假的 fetch，直接绕过了这个函数；
--      ② 设备上因为取数错误章节数一直是 0，**从来没请求过任何一张图**。
--      教训：紧挨着注入缝的"真实现"最容易长期不执行 —— 它旁边全是被测过的假件。
--
--  ★ headers_fn(url) 用来给图片请求带认证头：Suwayomi 的图片端点
--    （/api/v1/manga/<id>/chapter/<n>/page/<p>）**同样要 Basic 认证**，
--    不带就是 401。实测：带 Authorization -> 200 image/jpeg；不带 -> 401。
local function make_default_fetch(timeout, headers_fn)
  return function(url, dest)
    local oknet, netmod = pcall(require, "net")
    if not oknet or not netmod then
      return false, "net 模块不可用：" .. tostring(netmod)
    end

    local extra
    if headers_fn then
      local okh, h = pcall(headers_fn, url)
      if okh and type(h) == "table" then extra = h end
    end

    local ok, status, body, err
    if extra and netmod.get_with then
      ok, status, body, err = netmod.get_with(url, extra, timeout)
    else
      ok, status, body, err = netmod.get(url, timeout)
    end

    if not ok or status ~= 200 then
      local hint = ""
      if status == 401 or status == 403 then
        hint = "（图片端点也要认证 —— Authorization 头没带上？）"
      end
      return false, string.format("HTTP 失败 status=%s %s%s",
                                  tostring(status), tostring(err), hint)
    end
    if type(body) ~= "string" or #body == 0 then
      return false, string.format("响应正文是空的（status=%s）", tostring(status))
    end
    local part = dest .. ".part"
    local f = io.open(part, "wb")
    if not f then return false, "写不了 " .. part end
    f:write(body)
    f:close()
    os.remove(dest)
    local okren, rerr = os.rename(part, dest)
    if not okren then
      os.remove(part)
      return false, "改名失败：" .. tostring(rerr)
    end
    return true
  end
end

--- 认一下图片的真实格式（只看魔术字节，不解码）
--  ★ 为什么要这一步：本机 LÖVE 11.5 的 liblove-11.5.so 里**没有 WebP 解码器**
--    （整个二进制里搜不到 "webp"），直接把 WebP 喂给 newImageData 只会得到
--    一句看不懂的 "Could not decode ..."。主动认出来，报错才说得清。
local function sniff_image(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local head = f:read(12) or ""
  f:close()
  if head:sub(1, 4) == "RIFF" and head:sub(9, 12) == "WEBP" then return "webp" end
  if head:sub(1, 3) == "\255\216\255" then return "jpeg" end
  if head:sub(1, 8) == "\137PNG\r\n\26\n" then return "png" end
  if head:sub(1, 4) == "qoif" then return "qoi" end
  if head:sub(1, 6) == "GIF87a" or head:sub(1, 6) == "GIF89a" then return "gif" end
  if head:sub(1, 2) == "BM" then return "bmp" end
  return "?"
end

M.sniff_image = sniff_image

--- 试一条解码路：把某个东西（路径字符串 / FileData）交给 newImageData
--  @param label 这条路的短名（失败原因里要能看出是哪条挂了）
--  @param tries 失败原因累积表
local function try_decode(love, arg, label, tries)
  local okd, data = pcall(love.image.newImageData, arg)
  if not okd or not data then
    tries[#tries + 1] = label .. "：" .. tostring(data)
    return nil
  end
  local oki, img = pcall(love.graphics.newImage, data)
  if not oki or not img then
    tries[#tries + 1] = label .. "（纹理上传）：" .. tostring(img)
    return nil
  end
  return img
end

--- 把绝对路径换算成 love.filesystem 认的相对路径（不在源目录内就返回 nil）
local function rel_to_source(love, path)
  local get = love.filesystem and love.filesystem.getSource
  if not get then return nil end
  local oks, src = pcall(get)
  if not oks or type(src) ~= "string" or #src == 0 then return nil end
  src = src:gsub("/+$", "")
  if path:sub(1, #src + 1) ~= src .. "/" then return nil end
  return path:sub(#src + 2)
end

--- 默认上传：ImageData -> 纹理 Image
--  ★★ 第二十二轮新增。背景：worker 线程里解出来的 ImageData 传回主线程后，
--    还需要一次 love.graphics.newImage 才能画 —— 而这一步**必须**在主线程。
--    有了它，"解码"和"上传"就分开了：
--        解码（重，CPU）-> 后台线程
--        上传（轻，交纹理给 GPU）-> 主线程
--    这正是"彩图很大的，加载几页会卡"的正解：主线程不再做解码那一段。
local function default_upload(data)
  local love = rawget(_G, "love")
  if not (love and love.graphics and love.graphics.newImage) then
    return nil, "没有 love.graphics（传不了纹理）"
  end
  local ok, img = pcall(love.graphics.newImage, data)
  if not ok or not img then
    return nil, "love.graphics.newImage 失败：" .. tostring(img)
  end
  return img
end

--- 默认解码：LÖVE。★ 必须在主线程调用。
--  @return img / (nil, 人话原因, 走通的那条路名)
--
--  ★★★ 绝对路径**不能**直接交给 love.image.newImageData —— 这是和字体
--     一模一样的坑（skill 9.15 记过），图这边第一版漏了。
--     newImageData 收到字符串时按 **love.filesystem 的搜索路径**解析，
--     而缓存目录是 launch.sh 在真实文件系统上 mkdir 出来的绝对路径
--     （/mnt/mmc/Ports/RGDS Suwayomi/cache），不在搜索路径里。得到的是：
--         Could not open file /mnt/mmc/.../092d....img. Does not exist.
--     可这个文件对 native io.open 是**确实存在**的（刚用它写完）。
--
--     实机 21:02 那轮 14 张图全栽在这里，而这个错特别难认：
--       ① _load_one 第 ③ 步"落盘成功了吗"用的是 io.open → 一路通过；
--       ② 真炸在最后一步，报的却是 "Does not exist"，看着像网络没下来；
--       ③ 失败后 _decode_and_store 还会把这份**好文件**删掉 →
--          cache/ 里只剩下 session.json，更像"根本没下载成功"。
--
--     修法照抄字体那条已经在真机上验证过的路：native io 读字节
--     （io.open 不受沙箱限制）→ love.filesystem.newFileData(bytes, name)
--     → 交给 newImageData。后面再兜两条路，并且**把每条的失败原因一起报出来**，
--     不再让一句 "Could not open file … Does not exist" 把真因盖住。
local function default_decode(path)
  local love = rawget(_G, "love")
  if not (love and love.image and love.graphics) then
    return nil, "没有 love.image/love.graphics（纯 Lua 环境解不了图）"
  end
  local kind = sniff_image(path)
  if kind == "webp" then
    return nil, "这一页是 WebP，本机 LÖVE 解不了 —— " ..
                "服务端没按 format=image/jpeg 转码（检查 api.M.PAGE_FORMAT）"
  end
  if kind == "gif" then
    return nil, "这一页是 GIF，LÖVE 11.5 只读第一帧且本包未启用，按不支持处理"
  end

  -- 先把文件的基本事实拿在手里：失败时这几个数字就是唯一的线索
  local f = io.open(path, "rb")
  if not f then
    return nil, "打不开缓存文件（io.open 失败）：" .. tostring(path)
  end
  local bytes = f:read("*a")
  f:close()
  if not bytes or #bytes == 0 then
    return nil, "缓存文件是空的（0 字节）：" .. tostring(path)
  end

  local tries = {}

  -- ① 首选：字节 → FileData → 解码（和字体同一条在真机上跑通的路）
  local mk = love.filesystem and love.filesystem.newFileData
  if mk then
    local okfd, fd = pcall(mk, bytes, "rgds_page." .. kind)
    if okfd and fd then
      local img = try_decode(love, fd, "①字节→FileData", tries)
      if img then return img, nil, "①字节→FileData" end
    else
      tries[#tries + 1] = "①newFileData：" .. tostring(fd)
    end
  else
    tries[#tries + 1] = "①没有 love.filesystem.newFileData"
  end

  -- ② 相对路径（缓存目录在 love.filesystem 源目录里时可用）
  local rel = rel_to_source(love, path)
  if rel then
    local img = try_decode(love, rel, "②相对路径 " .. rel, tries)
    if img then return img, nil, "②相对路径" end
  else
    tries[#tries + 1] = "②算不出相对路径（不在 love.filesystem 源目录下？）"
  end

  -- ③ 原始路径（绝对路径走沙箱，基本必失；留着是给"路径确实在搜索路径里"的环境）
  local img = try_decode(love, path, "③原始路径", tries)
  if img then return img, nil, "③原始路径" end

  return nil, string.format("三条解码路都不通（%d 字节，魔术字节=%s）：%s",
                            #bytes, kind, table.concat(tries, " | "))
end

--- 开机自检：自己造一张 2x2 的 PNG，走一遍**首选解码路**
--  @return nil（通过）/ 一句人话（哪一段不成立）
--
--  ★ 为什么值得单独做一次：这一层在屏幕上永远是同一句话（"图片加载失败"），
--    而真因可能是网络 / 认证 / 落盘 / 沙箱 / 图片格式 / 纹理上传六种之一。
--    把"解码这条路本身通不通"提前问一次，日志开头就有一行铁证，
--    不用再拿 14 次失败去反推（上一轮就是这么绕了一大圈）。
function M.selfcheck()
  local love = rawget(_G, "love")
  if not (love and love.image and love.filesystem and love.graphics) then
    return "无 LÖVE/图像模块（跳过）"
  end
  local okm, probe = pcall(love.image.newImageData, 2, 2)
  if not okm or not probe then
    return "造不出 ImageData：" .. tostring(probe)
  end
  local okp, fd = pcall(probe.encode, probe, "png")
  if not okp or not fd then
    return "ImageData:encode('png') 不可用：" .. tostring(fd)
  end
  local oks, png = pcall(fd.getString, fd)
  if not oks or type(png) ~= "string" or #png == 0 then
    return "FileData:getString 拿不到字节：" .. tostring(png)
  end
  local okf, fd2 = pcall(love.filesystem.newFileData, png, "rgds_selfcheck.png")
  if not okf or not fd2 then
    return "love.filesystem.newFileData 不可用：" .. tostring(fd2)
  end
  local okd, data = pcall(love.image.newImageData, fd2)
  if not okd or not data then
    return "★★ 首选解码路不可用（字节→FileData→newImageData）：" .. tostring(data) ..
           "（会退到相对路径那条，看日志里的「解码路径」）"
  end
  return nil
end

-- ---------------------------------------------------------------------------
-- 内部状态
-- ---------------------------------------------------------------------------
local Cache = {}
Cache.__index = Cache

function M.new(opts)
  opts = opts or {}
  local self = setmetatable({}, Cache)
  self.dir         = opts.dir or "/tmp/rgds_imgcache"
  self.budget      = opts.budget or DEFAULT_BUDGET
  self.max_memory  = opts.max_memory or DEFAULT_MAX_MEMORY
  -- ★★ 字节上限（第二十三轮）：见上面 DEFAULT_MAX_BYTES 的说明。
  --   max_memory 管"普通页不要堆太多"，max_bytes 管"一张长条图顶三张"。
  self.max_bytes   = tonumber(opts.max_bytes) or DEFAULT_MAX_BYTES
  self.bytes_mem   = 0        -- 当前内存里那些纹理的估计字节数
  self.retry_after = opts.retry_after or DEFAULT_RETRY_AFTER
  self.timeout     = opts.timeout or DEFAULT_TIMEOUT

  self.exists = opts.exists or default_exists
  self.remove = opts.remove or default_remove
  -- ★★ 第二十六轮：列目录也做成可注入的 —— 否则这一层又变成"离线测不了"，
  --    而它正是最容易出错的地方（解析 ls 输出、跳过该留的、算错水位）。
  --    注意它**不做排序**：顺序由 list_dir 负责（默认实现靠 ls -lrt）。
  self.list_dir = opts.list_dir or default_list_dir
  self.now    = opts.now or function() return os.time() end
  -- ★ opts.headers 是一个函数：(url) -> { ["Authorization"]="Basic ..." } | nil
  --   图片端点需要认证，认证头必须从上层（api.lua）传进来 ——
  --   本模块不认识 api，也不该认识。
  self.headers = opts.headers
  self.fetch  = opts.fetch or make_default_fetch(self.timeout, opts.headers)
  self.decode = opts.decode or default_decode
  self.upload = opts.upload or default_upload

  -- ★★ 第二十二轮：异步下载
  --   async_downloader 有值时（= net_async 实例，且它自检通过），
  --   下载交给后台线程，主线程每帧只"收件 + 有限解码"。
  --   没有时一切照旧（同步 fetch），行为等同改造前。
  self.dl             = opts.async_downloader
  self.submit_budget  = tonumber(opts.submit_budget) or 2
  self.inflight_dl    = {}    -- url -> id（正在后台下）
  self.to_decode      = {}    -- 下好了、等着解码的（FIFO）
  self.dl_done        = {}    -- worker 回件暂存：poll 时放，update 时取

  self.memory = {}        -- url -> { img, w, h, at }
  -- ★★ 第二十八轮：memory 的**张数**单独记账（stats 每帧被上屏调，
  --    以前每次 for _ in pairs(self.memory) 全表数一遍 —— 白干活还建表）。
  --    四个写入点（这里 / _forget / clear_memory / _decode_and_store）同步维护。
  self.n_memory = 0
  self.order  = {}        -- 内存 LRU 顺序（url 列表）
  self.queued = {}        -- 待处理队列（url 列表，FIFO）
  self.in_q   = {}        -- url -> true，防重复排队
  self.cbs    = {}        -- url -> { fn, ... }
  self.neg    = {}        -- url -> 允许重试的时间戳
  self.log    = opts.log

  self.hits = 0
  self.misses = 0
  self.failed = 0
  self.decoded = 0
  self.fetched = 0

  -- ★★ 第二十六轮：磁盘上限与"还了多少内存"的记账。
  --   disk_pruned 是"每会话只自动清一次"的闸门 ——
  --   prune 要起一个 shell 进程列目录，**绝不能每帧做**。
  self.disk_max         = tonumber(opts.disk_max_bytes) or DEFAULT_DISK_MAX
  self.disk_pruned      = false
  self.disk_files       = 0     -- 上次清完还剩几个文件
  self.disk_bytes       = 0     -- 上次清完还剩多少字节
  self.disk_removed     = 0     -- 累计删掉几个
  self.disk_removed_bytes = 0   -- 累计释放多少字节
  self.released         = 0     -- 显式 release 过几张（第二十六轮）
  return self
end

function Cache:_diag(s)
  if self.log then self.log("[img] " .. s) end
end

function Cache:key(url)  return M.hash(url) end
function Cache:path(url) return self.dir .. "/" .. M.hash(url) .. "." .. M.ext_for(url) end

function Cache:has_memory(url) return self.memory[url] ~= nil end
function Cache:image(url)
  local e = self.memory[url]
  return e and e.img or nil
end
function Cache:size(url)
  local e = self.memory[url]
  if not e then return nil end
  -- ★ 第二十八轮：直接返回两个数，不建 { w=, h= } 表（每帧 5 处调它）
  return e.w, e.h
end

--- 这个 URL 是不是刚刚失败过（负缓存）
--  ★ 名字不能叫 failed：那是**计数字段**的名字，而 Lua 里字段会遮蔽方法 ——
--    `self:failed(url)` 会去调那个数字，报 "attempt to call a number value"，
--    报错点还指向调用方，看起来像调用方的问题。
function Cache:recently_failed(url)
  local t = self.neg[url]
  if not t then return false end
  if self.now() >= t then
    self.neg[url] = nil      -- 过了重试窗口，放行
    return false
  end
  return true
end

function Cache:pending()
  return #self.queued        -- ★ 就是队列长度，别再循环数一遍（第二十八轮）
end

function Cache:stats()
  return {
    hits = self.hits, misses = self.misses, failed = self.failed,
    decoded = self.decoded, fetched = self.fetched,
    -- ★★ 第二十八轮：O(1) —— 张数由四个写入点同步维护（n_memory），
    --    不再每次 for _ in pairs(self.memory) 全表数一遍（上屏每帧调这里）。
    memory = self.n_memory,
    queued = self:pending(),
    inflight = self:inflight(),
    to_decode = #self.to_decode,
    async = self.dl ~= nil,
    -- ★★ 第二十三轮：这两个数就是"内存上限到底有没有在干活"的证据。
    --    实机"越翻越卡"时，第一件事就是看它对不对得上：
    --    普通页 24 张该在 90 MB 上下；如果只有 3 张就已经 96 MB，
    --    那说明这本书是长条图，卡的是显存不是网络。
    bytes = self.bytes_mem,
    max_bytes = self.max_bytes,
    -- ★★ 第二十六轮：磁盘与释放。报告里要能看到这几个数 ——
    --    "卡满 → 会话存不下 → 用户以为登录失效"这条链，
    --    第一眼就该在报告上看出磁盘有多大。
    released            = self.released,
    disk_files          = self.disk_files,
    disk_bytes          = self.disk_bytes,
    disk_removed        = self.disk_removed,
    disk_removed_bytes  = self.disk_removed_bytes,
    disk_max            = self.disk_max,
    disk_pruned         = self.disk_pruned,
  }
end

function Cache:reset_stats()
  self.hits, self.misses, self.failed, self.decoded, self.fetched = 0, 0, 0, 0, 0
end

-- ---------------------------------------------------------------------------
-- 排队与处理
-- ---------------------------------------------------------------------------
--- 请求一张图。已经有就立刻回调；没有就排队，update() 里处理。
--  ★ 立刻回调这一点很重要：列表滚动时反复路过同一张封面，
--    不该每次都排一次队再等一帧。
function Cache:request(url, cb)
  url = tostring(url or "")
  if #url == 0 then
    if cb then cb(false, "空 URL", url) end
    return false
  end

  if self.memory[url] then
    self.hits = self.hits + 1
    self:_touch(url)
    if cb then cb(true, self.memory[url].img, url) end
    return true
  end

  if self:recently_failed(url) then
    -- 刚失败过：不要每帧重试。回调还是要给（调用方要据此画占位块）。
    if cb then cb(false, "刚失败过，稍后重试", url) end
    return false
  end

  if cb then
    local l = self.cbs[url] or {}
    l[#l + 1] = cb
    self.cbs[url] = l
  end
  if not self.in_q[url] then
    self.in_q[url] = true
    self.queued[#self.queued + 1] = url
  end
  return false
end

--- 把 URL 挪到队首（用户刚点开的那一页应该**优先**下）
--  ★★ 第二十八轮收尾：两道 O(1) 早退。
--    ① 不在队列里（点开的页多半已在内存/在途）—— 以前也要白扫一遍整个队列；
--    ② 已经在队首 —— 扫到 i=1 再 remove+insert 等于没动。
--    队列**中段**挪队首仍是 O(队列)：prefer 只在事件路径上被调
--    （翻页/点开那一下，每帧 0 次 —— audit_framepath A 段把关），
--    实测队列 30 项时是微秒级（B 段预算把关），而 O(1) 化要把下标簿记
--    铺到 6 个队列变动点上（request 入队 / 异步 4 处弹队 / 同步弹队），
--    漏一处就是静默 bug —— 不换。
function Cache:prefer(url)
  if not self.in_q[url] then return false end        -- 早退①：不在队列
  if self.queued[1] == url then return true end      -- 早退②：已是队首
  for i = 1, #self.queued do
    if self.queued[i] == url then
      table.remove(self.queued, i)
      table.insert(self.queued, 1, url)
      return true
    end
  end
  return false
end

--- 把一张图从内存里丢掉，并**把它的字节数退回去**
--  ★★ 第二十三轮：字节计数必须和 memory 表同生共死。
--    只减表不减计数，几次翻页之后 bytes_mem 就会虚高，
--    于是每加一张都会触发"超上限"、把刚解码的图立刻丢掉 ——
--    表现是"图总是黑的"，比不设上限还难查。
function Cache:_forget(url)
  local it = self.memory[url]
  if it then
    local n = tonumber(it.bytes) or 0
    self.bytes_mem = self.bytes_mem - n
    if self.bytes_mem < 0 then self.bytes_mem = 0 end
    self.memory[url] = nil
    self.n_memory = self.n_memory - 1      -- ★ 张数与表同生共死（第二十八轮）
    if self.n_memory < 0 then self.n_memory = 0 end
    -- ★★ 第二十六轮：丢掉的图**当场**还回去，不等 GC。
    --    这里的时刻是安全的：外面没有人长期持有 img ——
    --    阅读器每帧都是从 `im:image(url)` 现取的（局部变量），
    --    所以被淘汰的这张不会再被 draw 碰到。
    if release_img(it.img) then self.released = self.released + 1 end
  end
end

function Cache:_touch(url)
  for i = 1, #self.order do
    if self.order[i] == url then
      table.remove(self.order, i)
      break
    end
  end
  self.order[#self.order + 1] = url
  -- 超了就丢最旧的（LRU）。★ 两条上限，谁先到算谁：
  --   · max_memory —— 普通页不要堆太多；
  --   · max_bytes  —— 长条图一张顶三张（第二十三轮实机教训）。
  -- ★ `#self.order > 1` 这一条不能少：单张图本身就超过 max_bytes 时
  --   （比如 720x4200 那种长条），它是**当前正在看的那一页**，
  --   丢掉它就是"永远看不到这一页"。而且没有这个下界，
  --   循环会在只剩它自己时反复取到同一条 —— 死循环。
  while #self.order > 1
        and (#self.order > self.max_memory or self.bytes_mem > self.max_bytes) do
    local old = table.remove(self.order, 1)
    if old and old ~= url then self:_forget(old) end
  end
end

function Cache:drop(url) self:_forget(url) end

function Cache:clear_memory()
  -- ★★ 第二十六轮：清表之前先把每张 release 掉。
  --    直接 `self.memory = {}` 的话，这些纹理只是"没人引用了"，
  --    什么时候还给系统由 GC 说了算 —— 换章/退出阅读器正是**确定**
  --    可以还的时候，白等一轮 GC 没有意义。
  for _, it in pairs(self.memory) do
    if it and release_img(it.img) then self.released = self.released + 1 end
  end
  self.memory = {}
  self.order = {}
  self.bytes_mem = 0
  self.n_memory = 0                           -- ★ 张数与表同生共死（第二十八轮）
end

-- ---------------------------------------------------------------------------
-- ★★ 第二十六轮：磁盘缓存的上限
-- ---------------------------------------------------------------------------
--- 当前**不该被删**的 path 集合
--  ★ 只保护"内存里的"是不够的：用户刚点开的那一页可能还在队列里，
--    它的磁盘文件正是**最急**的那张 —— 删了就得重下一遍。
function Cache:_keep_paths()
  local keep = {}
  for u in pairs(self.memory) do keep[self:path(u)] = true end
  for u in pairs(self.inflight_dl) do
    local p = self:path(u)
    keep[p] = true
    -- ★ 正在下载的 .part 也留着（启动清理时不会有，手动清理时才有）
    keep[p .. ".part"] = true
  end
  for i = 1, #self.queued do keep[self:path(self.queued[i])] = true end
  for i = 1, #self.to_decode do
    local it = self.to_decode[i]
    keep[it.path or self:path(it.url or "")] = true
  end
  return keep
end

--- 把磁盘缓存删到 max 字节以内；顺手清掉 .part 残骸
--  @param max 字节上限（默认 self.disk_max）
--  @return { files=, bytes=, removed=, removed_bytes=, kept= } / nil, 原因
--
--  ★ 顺序由 list_dir 给出（旧 -> 新），所以"删最旧的"不需要比时间戳。
--  ★ 每个删除都要**看返回值**：os.remove 失败会返回 nil + 原因，
--    不算数的话统计就在说谎（"删了 200 个"其实一个都没删掉）。
--  ★ 列不出目录（io.popen 被禁、目录不存在）**不是错误**：
--    记一行日志、返回 nil，应用照常跑。
function Cache:prune_disk(max)
  max = tonumber(max) or self.disk_max
  local list, lerr = self.list_dir(self.dir)
  if not list then
    self:_diag("磁盘缓存清理跳过：" .. tostring(lerr))
    return nil, lerr
  end

  local keep = self:_keep_paths()
  local nkeep = 0
  for _ in pairs(keep) do nkeep = nkeep + 1 end

  -- ① .part 残骸：上次会话中断留下的，永远不会变成完整缓存。
  --    ★ 在途的那些已经在 keep 里，所以这里可以无条件删 ——
  --      而"启动后第一次清理"这一刻，任何 .part 都是残骸。
  local parts = 0
  for i = 1, #list do
    local it = list[i]
    if it.name:sub(-5) == ".part" then
      local path = self.dir .. "/" .. it.name
      if not keep[path] and self.remove(path) then parts = parts + 1 end
    end
  end

  -- ② 总量水位：从旧到新删，跳过该留的
  local total, nfiles = 0, 0
  for i = 1, #list do
    local it = list[i]
    if it.name:sub(-5) ~= ".part" then
      nfiles = nfiles + 1
      total  = total + (tonumber(it.size) or 0)
    end
  end

  local removed, freed = 0, 0
  for i = 1, #list do
    if total - freed <= max then break end
    local it = list[i]
    if it.name:sub(-5) ~= ".part" then
      local path = self.dir .. "/" .. it.name
      if not keep[path] then
        if self.remove(path) then
          removed = removed + 1
          freed   = freed + (tonumber(it.size) or 0)
        end
      end
    end
  end

  self.disk_files = nfiles - removed
  self.disk_bytes = total - freed
  self.disk_removed = self.disk_removed + removed + parts
  self.disk_removed_bytes = self.disk_removed_bytes + freed
  if removed > 0 or parts > 0 then
    self:_diag(string.format(
      "磁盘缓存清理：删 %d 个（含残骸 %d）/ 释放 %.1f MB；" ..
      "现存 %.1f MB，上限 %.0f MB",
      removed + parts, parts, freed / 1048576,
      (total - freed) / 1048576, max / 1048576))
  end
  return { files = nfiles, bytes = total, removed = removed,
           removed_bytes = freed, parts = parts, kept = nkeep }
end

--- 每会话只自动清一次（要起一个 shell 进程列目录，绝不能每帧做）
function Cache:prune_once()
  if self.disk_pruned then return nil end
  self.disk_pruned = true
  return self:prune_disk()
end

function Cache:_finish(url, ok, result)
  local l = self.cbs[url]
  self.cbs[url] = nil
  if not l then return end
  for i = 1, #l do
    -- 回调是宿主给的，出错不能把整个更新循环带走
    pcall(l[i], ok, result, url)
  end
end

--- 每帧调。**异步模式**：收件 -> 有限提交 -> 有限解码。
--  ★ 三个闸门都是刻意的：
--    · 提交有限（submit_budget）：不让队列的优先级失效 ——
--      "用户刚点开那一页优先"是靠队列顺序表达的，一次全推出去就没排序可言了；
--    · 解码有限（budget）：**大彩图卡顿的闸门就在这里**。
--      一页 1126x1600 的 JPEG 解码要几百毫秒，一帧解三张就是"画面不动"；
--      每帧一张，界面才一直有机会画。
function Cache:update()
  -- ★★ 第二十六轮：本会话第一次 update 时清一次磁盘。
  --    放在两种分支**之前**：同步/异步都要有这道闸门。
  --    （每帧检查的是一个 boolean，开销可以忽略；真干活只发生一次。）
  self:prune_once()

  if not self.dl then return self:_update_sync() end

  -- ① 收后台回来的件。★ 这里**只登记、不解码** ——
  --    解码必须走下面的闸门，否则"每帧一张"的承诺就破了。
  local finished = self.dl_done
  self.dl_done = {}
  for i = 1, #finished do
    local it = finished[i]
    local url = it.url
    self.inflight_dl[url] = nil
    local res = it.res or {}
    if res.ok then
      self.fetched = self.fetched + 1
      self.to_decode[#self.to_decode + 1] = {
        url   = url,
        path  = res.path or self:path(url),
        image = res.image,           -- 线程解好的 ImageData（可能为 nil）
        bytes = res.bytes,
        derr  = res.decode_err,
      }
    else
      self.failed = self.failed + 1
      self.neg[url] = self.now() + self.retry_after
      self:_diag(string.format("下载失败 %s：%s", url, tostring(res.err)))
      self:_finish(url, false, res.err or "下载失败")
    end
  end

  -- ② 提交新的下载（有限个）
  local submits = 0
  while submits < self.submit_budget and #self.queued > 0 do
    local url = self.queued[1]
    if self.memory[url] then
      table.remove(self.queued, 1); self.in_q[url] = nil
      self.hits = self.hits + 1
      self:_touch(url)
      self:_finish(url, true, self.memory[url].img)
    elseif self.inflight_dl[url] then
      table.remove(self.queued, 1); self.in_q[url] = nil
    else
      local path = self:path(url)
      if self.exists(path) then
        -- 盘上已有：不必下载，直接排队解码
        table.remove(self.queued, 1); self.in_q[url] = nil
        self.to_decode[#self.to_decode + 1] = { url = url, path = path }
      elseif self:_submit_dl(url, path) then
        table.remove(self.queued, 1); self.in_q[url] = nil
        submits = submits + 1
      else
        break            -- 交不出去（后端忙）：下一帧再试
      end
    end
  end

  -- ③ 解码闸门：每帧最多 budget 张
  local done = 0
  while done < self.budget and #self.to_decode > 0 do
    local it = table.remove(self.to_decode, 1)
    done = done + 1
    if self.memory[it.url] then
      self.hits = self.hits + 1
      self:_touch(it.url)
      self:_finish(it.url, true, self.memory[it.url].img)
    else
      self.misses = self.misses + 1
      if it.derr then
        self:_diag(string.format("线程解码没成(%s)，主线程再试：%s",
                                 tostring(it.url), tostring(it.derr)))
      end
      self:_decode_and_store(it.url, it.path, "网络", it.image)
    end
  end
  return done
end

--- 同步模式（没有异步后端时）：就是改造前那一套，一行没动
function Cache:_update_sync()
  local done = 0
  while done < self.budget and #self.queued > 0 do
    local url = table.remove(self.queued, 1)
    self.in_q[url] = nil
    done = done + 1
    if self.memory[url] then
      self.hits = self.hits + 1
      self:_touch(url)
      self:_finish(url, true, self.memory[url].img)
    else
      self.misses = self.misses + 1
      self:_load_one(url)
    end
  end
  return done
end

--- 提交一次后台下载
--  @return true 交出去了 / false 交不出去（后端忙或不可用）
function Cache:_submit_dl(url, path)
  local back = self.dl
  if not (back and back.submit) then return false end

  -- ★ 线程里能不能顺便解码，由后端自检说了算（它的 hello 里报的）
  local dec = false
  if back.can_decode_in_thread then
    local okc, v = pcall(back.can_decode_in_thread, back)
    dec = (okc and v) and true or false
  end

  local extra
  if self.headers then
    local okh, h = pcall(self.headers, url)
    if okh and type(h) == "table" then extra = h end
  end

  local id = back:submit({
    kind    = "download",
    url     = url,
    headers = extra,
    timeout = self.timeout,
    dest    = path,
    decode  = dec,
  }, function(res)
    -- ★ 回调里**只登记**，不做解码 —— 见上面 ① 的说明。
    --   这个回调是在 App:update 里 back:poll() 那一刻被调的，
    --   那时还没轮到 imagecache 的解码闸门。
    self.dl_done[#self.dl_done + 1] = { url = url, res = res }
  end)
  if not id then return false end
  self.inflight_dl[url] = id
  return true
end

--- 后台下载在途数（诊断用）
function Cache:inflight()
  local n = 0
  for _ in pairs(self.inflight_dl) do n = n + 1 end
  return n
end

function Cache:_load_one(url)
  local path = self:path(url)

  -- ① 磁盘上已有 -> 直接解码
  if self.exists(path) then
    self:_decode_and_store(url, path, "磁盘")
    return
  end

  -- ② 下一个
  local ok, err = self.fetch(url, path, self.timeout)
  if not ok then
    self.failed = self.failed + 1
    self.neg[url] = self.now() + self.retry_after
    self:_diag(string.format("抓取失败 %s：%s", url, tostring(err)))
    self:_finish(url, false, err or "抓取失败")
    return
  end
  self.fetched = self.fetched + 1

  -- ③ 落盘成功后再解码。★ 解码必须在主线程 —— update() 就是主线程。
  if not self.exists(path) then
    self.failed = self.failed + 1
    self.neg[url] = self.now() + self.retry_after
    self:_finish(url, false, "下载后文件不存在（0 字节？）")
    return
  end
  self:_decode_and_store(url, path, "网络")
end

function Cache:_decode_and_store(url, path, from, predecoded)
  local img, err, route
  if predecoded then
    -- ★★ 线程里已经解好了（第二十二轮）：主线程只剩"把纹理交给 GPU"。
    --    这就是"彩图很大的，加载几页会卡"的正解 ——
    --    贵的那一段（JPEG/PNG 解码）已经不占主线程了。
    local oku, up = pcall(self.upload, predecoded)
    if oku and up then
      img, route = up, "线程解码 + 主线程上传"
    else
      -- 上传失败（少见：纹理太大 / 显存不够）：老实退回主线程那条解码路，
      -- 而不是把这一页报成坏图。
      self:_diag("线程解好的 ImageData 上传失败，改走主线程解码：" .. tostring(up))
      img, err, route = self.decode(path)
    end
  else
    img, err, route = self.decode(path)
  end
  if not img then
    self.failed = self.failed + 1
    self.neg[url] = self.now() + self.retry_after
    -- ★ 解码失败要**删掉**磁盘上那份：留着的话每次都会重新解一遍、
    --   每次都失败，而且永远占着队列预算。
    self.remove(path)
    self:_diag(string.format("解码失败(%s) %s：%s", from, url, tostring(err)))
    self:_finish(url, false, err or "解码失败")
    return
  end

  -- ★ 第一次成功时报一句"走的是哪条路"。上一轮的教训：解码链本身出问题时，
  --   日志里只有一堆失败，看不出是"路不对"还是"数据不对"。
  self.decode_route = route
  if route and not self._route_logged then
    self._route_logged = true
    self:_diag("解码路径：" .. tostring(route) .. "（首次成功记录一次）")
  end

  local w, h = 0, 0
  if type(img.getWidth) == "function" then
    local ok, v = pcall(img.getWidth, img)
    if ok then w = v or 0 end
  end
  if type(img.getHeight) == "function" then
    local ok, v = pcall(img.getHeight, img)
    if ok then h = v or 0 end
  end

  -- ★ 记下这张图占多少字节（ARGB8 = 4 字节/像素）：字节上限就靠它算
  local nbytes = w * h * 4
  self:_forget(url)          -- 换新前先把旧的减掉，免得同一 URL 被算两次
  self.memory[url] = { img = img, w = w, h = h, at = self.now(), bytes = nbytes }
  self.n_memory = self.n_memory + 1          -- ★ 张数与表同生共死（第二十八轮）
  self.bytes_mem = self.bytes_mem + nbytes
  -- ★ 长条图（> 16 MB）：报一次。日志里有这一行，才知道"卡"是内存不是网络。
  if nbytes >= 16 * 1024 * 1024 and not self._huge_logged then
    self._huge_logged = true
    self:_diag(string.format(
      "注意：这是一张**很大的图** %dx%d = %.1f MB 纹理（长条图/大彩图）——" ..
      "内存上限 %.0f MB，超过就会开始丢旧的",
      w, h, nbytes / 1048576, self.max_bytes / 1048576))
  end
  self.decoded = self.decoded + 1
  self:_touch(url)
  self:_diag(string.format("解好(%s) %s %dx%d", from, url, w, h))
  self:_finish(url, true, img)
end

return M
