-- =============================================================================
-- fonts.lua —— 中文字体加载（★ 解决"中文全是方框"）
-- =============================================================================
-- 为什么需要这个模块
-- ------------------
-- LÖVE 的默认字体是 **Vera Sans**，里面**一个汉字都没有**。
-- `love.graphics.newFont(18)` 建出来的字体遇到汉字就画成 □（tofu／豆腐块）。
--
-- 实机取证（2026-09-20 18:54）：RGDS Suwayomi 在真机上双屏、触摸、按钮落点
-- 全部正常，但**整屏中文都是方框** —— 用户"无法确认界面上写的是什么"，
-- 等于把唯一的反馈通道堵死了。所以这不是"好看不好看"，是**可用性问题**。
--
-- 解决办法：随包带一份裁过的中文字体
-- ----------------------------------
-- `fonts/NotoSansSC-RGDS.ttf` —— Noto Sans SC（SIL OFL 1.1，可自由再分发），
-- 用 `fontTools` 从可变字体实例化到 wght=400 后再取子集：
--   * 字符集 = ASCII + 拉丁 + **GB2312 全集（6763 汉字）** + 日文假名 + 中文标点
--   * 7330 个码位 / **2.10 MB**（原可变字体 17.7 MB）
--
-- 为什么打到 GB2312 全集而不是只留 UI 那几个字：
--   漫画书名和章节名是**服务端来的动态文本**，"海贼王"「进击的巨人」这种
--   你没法预先枚举。裁太狠的结果是 UI 正常、书名全是方框 —— 修了个寂寞。
-- 为什么要假名：Suwayomi 的漫画源大量是日文，书名/章节名里假名非常常见。
--
-- 三级阶梯（后面的只是保险，正常永远命中第一个）
-- ----------------------------------------------
--   ① 随包字体   `fonts/NotoSansSC-RGDS.ttf`（走 love.filesystem，沙箱内）
--   ② 系统字体   /usr/share/fonts/... 里的 CJK 字体（走普通 io，绝对路径）
--   ③ LÖVE 默认  退回 `love.graphics.newFont(size)` —— 会出现方框，但**不崩**
--
-- ★ 为什么 ② 要绕一圈：`love.graphics.newFont(绝对路径, size)` 走的是
--   `love.filesystem`，**沙箱不允许绝对路径**，直接就是 nil。
--   但普通 Lua 的 `io.open` 不受沙箱限制 → 读出字节后用
--   `love.filesystem.newFileData(bytes, name)` 包一下再交给 newFont。
--
-- 用法
-- ----
--   local fonts = require("fonts")
--   local F, info = fonts.load{ love = love }
--   -- F.big / F.mid / F.small 拿来 setFont；F.ok 表示"至少建出一个"
--   -- info.source / info.path / info.why 进日志与回传报告
--
-- 设计约束
-- --------
-- * **不 require 任何东西**（除了可选的 ui）—— 加载字体失败是最底层的事故，
--   这时候再去 require 别的模块只会把问题放大。
-- * 任何一步都 pcall —— 只有一个字号建失败时，其余字号仍可用。
-- * 全部依赖注入（love / io / fs 都可换），离线测试才能不起 LÖVE 就跑。
-- =============================================================================

local M = {}

M.VERSION = 2

-- 默认字号。与各应用原来的取值保持一致，避免换字体后行高突变。
M.SIZES = { big = 26, mid = 19, small = 15 }

--- 随包字体（相对"游戏目录"，走 love.filesystem）
--  第一个能读到的就用；留多个是为了将来换字体时不用改调用方。
M.BUNDLED = {
  "fonts/NotoSansSC-RGDS.ttf",
}

--- 系统兜底字体（绝对路径，走普通 io）
--  正常永远用不到（随包那份一定在），列出来是为了**随包字体被误删**时
--  还能至少显示中文，而不是退回方框。
--  .ttc 是字体集合，FreeType 会取第 0 个 face —— 对这几款来说就是常规体。
M.SYSTEM = {
  "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
  "/usr/share/fonts/truetype/droid/DroidSansFallback.ttf",
  "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
  "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
  "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
  "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
  "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
  "/usr/share/fonts/truetype/arphic/uming.ttc",
  "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
}

-- ---------------------------------------------------------------------------
-- 依赖取值（都可以被 opts 覆盖，方便离线测试）
-- ---------------------------------------------------------------------------
local function get_love(opts)
  if opts.love then return opts.love end
  -- 真机上 love 是全局的；测试里显式传。这里不直接引用全局 love，
  -- 免得离线 Lua 5.5 下 `love` 未定义直接报错。
  return nil
end

local function get_io(opts)
  return opts.io or io
end

-- ---------------------------------------------------------------------------
-- 读字体字节
-- ---------------------------------------------------------------------------
--- 从 love.filesystem 读（沙箱内，用于随包字体）
--  @return bytes/nil, why
function M.read_bundled(L, path)
  if not (L and L.filesystem and L.filesystem.read) then
    return nil, "没有 love.filesystem"
  end
  local ok, data = pcall(L.filesystem.read, path)
  if not ok then return nil, "读取抛异常：" .. tostring(data) end
  if type(data) ~= "string" or #data == 0 then
    return nil, "读不到（文件不存在？）"
  end
  return data, nil
end

--- 从普通 io 读（绝对路径，不受沙箱限制）
--  @return bytes/nil, why
function M.read_system(opts, path)
  local f, err = get_io(opts).open(path, "rb")
  if not f then return nil, tostring(err or "打不开") end
  local ok, data = pcall(f.read, f, "*a")
  f:close()
  if not ok or type(data) ~= "string" or #data == 0 then
    return nil, "读出来是空的"
  end
  return data, nil
end

-- ---------------------------------------------------------------------------
-- 建字号
-- ---------------------------------------------------------------------------
--- 用一段字节建一个字号
--  绝对路径的字体会**先包成 FileData** —— love.graphics.newFont 收路径时
--  走的是沙箱，收 FileData 时只看字节内容，正好绕开限制。
local function font_from_bytes(L, bytes, name, size)
  if not (L and L.graphics and L.graphics.newFont) then
    return nil, "没有 love.graphics.newFont"
  end
  local mk = L.filesystem and L.filesystem.newFileData
  if mk then
    local ok, fdata = pcall(mk, bytes, name)
    if ok and fdata then
      local ok2, f = pcall(L.graphics.newFont, fdata, size)
      if ok2 and f then return f, nil end
      -- FileData 这条路不通就退回路径式（下面接）
    end
  end
  return nil, "newFileData 这条路建不出来"
end

--- 数一数这套字号里建成了几个（big/mid/small 三个之一）
local function count_sizes(fonts)
  local n = 0
  for _, k in ipairs({ "big", "mid", "small" }) do
    if fonts[k] then n = n + 1 end
  end
  return n
end

--- 用一个"字体来源"建全套字号
--  @return fonts_table/nil, why
local function build_all(L, source, sizes, opts)
  local out, why = {}, nil
  local n = 0
  for _, key in ipairs({ "big", "mid", "small" }) do
    local px = sizes[key]
    if px then
      local f
      if source.kind == "bundled" then
        -- 随包：直接给路径，让 LÖVE 自己读（少一次字节拷贝）
        local ok, got = pcall(L.graphics.newFont, source.path, px)
        f = ok and got or nil
        if not f then
          -- 路径式失败（比如沙箱不认），退回字节式
          f = font_from_bytes(L, source.bytes, source.name, px)
        end
      else
        f = font_from_bytes(L, source.bytes, source.name, px)
      end
      if f then out[key] = f; n = n + 1
      else why = why or ("建 " .. key .. "（" .. tostring(px) .. "px）失败") end
    end
  end
  if n == 0 then return nil, why or "一个字都没建出来" end
  return out, nil
end

-- ---------------------------------------------------------------------------
-- 主入口
-- ---------------------------------------------------------------------------
--  @param opts.love     LÖVE 表（真机上传 love；不传则摸全局）
--  @param opts.sizes    覆盖字号，如 { big=26, mid=19, small=15 }
--  @param opts.bundled  覆盖随包候选（测试用）
--  @param opts.system   覆盖系统候选（测试用）
--  @param opts.io       覆盖 io（测试用）
--  @param opts.log      function(s) 记录过程；默认不记
--  @return fonts{big,mid,small,ok,source,path,why,tried,fell_back}
function M.load(opts)
  opts = opts or {}
  local L = get_love(opts)
  local sizes = opts.sizes or M.SIZES
  local bundled = opts.bundled or M.BUNDLED
  local system = opts.system or M.SYSTEM
  local tried = {}
  local log = opts.log or function() end

  local function try(tag, why)
    tried[#tried + 1] = tag .. "：" .. tostring(why)
    log("字体候选 " .. tag .. " -> " .. tostring(why))
  end

  -- ① 随包字体
  for _, path in ipairs(bundled) do
    local bytes, why = M.read_bundled(L, path)
    if bytes then
      local fonts, berr = build_all(L, {
        kind = "bundled", path = path, bytes = bytes, name = path }, sizes, opts)
      if fonts then
        fonts.ok     = count_sizes(fonts)
        fonts.source = "随包字体"
        fonts.path   = path
        fonts.bytes  = #bytes
        fonts.tried  = tried
        log("字体：命中随包 " .. path .. "（" .. tostring(#bytes) .. " 字节）")
        return fonts
      end
      try(path, "字节读到了但建不出字号：" .. tostring(berr))
    else
      try(path, why)
    end
  end

  -- ② 系统字体
  for _, path in ipairs(system) do
    local bytes, why = M.read_system(opts, path)
    if bytes then
      local fonts, berr = build_all(L, {
        kind = "system", path = path, bytes = bytes, name = path }, sizes, opts)
      if fonts then
        fonts.ok     = count_sizes(fonts)
        fonts.source = "系统字体"
        fonts.path   = path
        fonts.bytes  = #bytes
        fonts.tried  = tried
        log("字体：命中系统 " .. path .. "（" .. tostring(#bytes) .. " 字节）")
        return fonts
      end
      try(path, "字节读到了但建不出字号：" .. tostring(berr))
    else
      try(path, why)
    end
  end

  -- ③ LÖVE 默认（会有方框，但不崩 —— 宁可能用也要能起来）
  if L and L.graphics and L.graphics.newFont then
    local fonts, n = {}, 0
    for _, key in ipairs({ "big", "mid", "small" }) do
      local px = sizes[key]
      if px then
        local ok, f = pcall(L.graphics.newFont, px)
        if ok and f then fonts[key] = f; n = n + 1 end
      end
    end
    if n > 0 then
      fonts.ok        = n
      fonts.source    = "LÖVE 默认（★ 会出现方框）"
      fonts.fell_back = true
      fonts.tried     = tried
      log("字体：★ 退到 LÖVE 默认字体 —— 汉字会显示成方框")
      return fonts
    end
  end

  return {
    ok = 0, source = "没有", fell_back = true, tried = tried,
    why = "随包字体、系统字体、LÖVE 默认三条路都不通",
  }
end

--- 一行摘要（进日志 / 回传报告）
function M.describe(fonts)
  if type(fonts) ~= "table" then return "字体：未加载" end
  local s = "字体：" .. tostring(fonts.source or "?") ..
            "（" .. tostring(count_sizes(fonts)) .. "/3 个字号"
  if fonts.path then s = s .. "，" .. tostring(fonts.path) end
  if fonts.bytes then s = s .. " " .. tostring(fonts.bytes) .. " 字节" end
  s = s .. "）"
  if fonts.fell_back then s = s .. " —— ★ 中文会显示为方框" end
  return s
end

return M
