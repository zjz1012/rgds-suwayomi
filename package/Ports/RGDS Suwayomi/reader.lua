--[[
  reader.lua —— RGDS Plus / Suwayomi 阅读器（★ 纯触摸版骨架 / 阶段二·第一块）

  ============================================================================
  这一版要回答的问题（就一个问题）
  ============================================================================
  不是"能不能做出好看的界面"，而是：

      **这台掌机上，一个"界面画在手指所在那块屏、全靠触摸操作"的 LÖVE 应用，
        能不能跑起来、点得到、退得出去？**

  上一轮已确认：
    * 触摸链路可用（gt9xx-0 -> evdev -> 下屏本地坐标，实机验证）
    * 界面原来画在【上屏】，而手指在【下屏】—— 按钮根本点不到（rgds_screen 修）
    * 按键的修法还没实机验证过 → **本程序完全不依赖按键**（rgds_input 默认纯触摸）

  所以界面上每一个动作都必须能用一根手指完成，包括"退出"。

  ============================================================================
  布局（rgds_screen 定，界面在【下屏】）
  ============================================================================
    上屏：说明 / 服务端地址 / 屏幕模式诊断 / 探测结果（只读，不需要点）
    下屏：★ 真正的操作区 —— 四个大按钮 + 日志 + 两个退出入口
          按钮做得很大（约 470x210），因为这版还要顺带验证"手指落点准不准"

  ============================================================================
  网络（net.lua）
  ============================================================================
  服务端 http://<ip>:4567/ 是**明文 HTTP**，LÖVE 自带 luasocket 够用，
  不需要 TLS / 不需要 curl（本机也确实没有 curl）。
  ★ socket.http 是**阻塞**的：所以点按钮后先画"连接中…"并 present() 推屏，
    再去发请求 —— 否则界面会安静地卡几秒，看起来像崩溃。

  ============================================================================
  环境变量
  ============================================================================
    RGDS_SERVER      服务端地址（平时写在 <程序目录>/config.txt）
                     ★ 第十五轮起**没有**内置默认地址：没配就停在引导屏
                       上告诉你去改哪个文件的哪一行，而不是硬去连一个空地址
    RGDS_READER_HOLD 可选：多少秒后自动退出（0/未设 = 不自动退）
    RGDS_INPUT_KEYS  1 = 额外打开物理按键通路（默认关）
]]

local screen = require("rgds_screen")
local net    = require("net")
local store  = require("store")

local M = {}

local input = nil
local font, font_big, font_small

local DEFAULT_SERVER = store.DEFAULT_SERVER
local TIMEOUT = 4

local base_url = DEFAULT_SERVER
local results  = {}      -- net.describe() 的结果行
local logs     = {}      -- 界面日志（只留最后几行）
local echo_log = {}      -- 完整日志（写文件用）
local LOG_FILE = nil

local busy      = false
local busy_text = ""
local started   = 0
local hold      = 0      -- >0 时自动退出（安全网，默认关）

local flash     = nil    -- 点击反馈 {x=,y=,t=}
local pressed   = nil    -- {name=, t=}
local banner    = nil
local quit_at   = 0

local result_file_written = false

-- ---------------------------------------------------------------------------
-- 日志
-- ---------------------------------------------------------------------------
-- ★ 日志的落盘/格式化统一交给 store.logger：
--   它修掉了一个真 bug —— 原来的 log() 无条件调 string.format(fmt, ...)，
--   而日志里混着**服务端返回的数据**，只要里面有一个 `%`
--   就会抛 "invalid option '%' in format"。**打日志本身把程序打崩。**
local _raw_log
_raw_log, LOG_FILE, echo_log = store.logger("reader")

local function log(fmt, ...)
  local line = _raw_log(fmt, ...)
  logs[#logs + 1] = line
  while #logs > 6 do table.remove(logs, 1) end
  return line
end

-- ---------------------------------------------------------------------------
-- 结果落盘 / 服务端地址 —— 都在 store 里，这里只做转发（避免抄出第二份）
-- ---------------------------------------------------------------------------
local function write_everywhere(fname, content)
  return store.write_everywhere(fname, content)
end

local function resolve_server()
  return store.resolve_server()
end

-- ---------------------------------------------------------------------------
-- 探测
-- ---------------------------------------------------------------------------
local function draw_all()   -- 前向声明
end

--- 先推一帧屏，再发（阻塞）请求 —— 否则界面安静地卡住，像崩溃
local function present_now()
  pcall(function()
    draw_all()
    if love.graphics.present then love.graphics.present() end
  end)
end

local function save_result()
  local t = {}
  t[#t + 1] = "RGDS Suwayomi 阅读器骨架 · 连通性探测结果"
  t[#t + 1] = "时间     : " .. os.date("%Y-%m-%d %H:%M:%S")
  t[#t + 1] = "服务端   : " .. base_url
  t[#t + 1] = "屏幕     : " .. screen.describe()
  t[#t + 1] = "输入模式 : " .. (input and input.input_mode and input.input_mode() or "?")
  t[#t + 1] = ""
  if #results == 0 then
    t[#t + 1] = "（还没有做过探测）"
  else
    for _, r in ipairs(results) do t[#t + 1] = r end
  end
  t[#t + 1] = ""
  t[#t + 1] = "--- 完整日志 ---"
  for _, l in ipairs(echo_log) do t[#t + 1] = l end
  write_everywhere("RGDS_Suwayomi_reader_result.txt", table.concat(t, "\n") .. "\n")
  result_file_written = true
end

local function run_probe(kind)
  if busy then return end
  busy = true
  local label = (kind == "root") and "GET /" or "POST /api/graphql"
  busy_text = "正在连接 " .. base_url .. "  (" .. label .. "，最长 " .. TIMEOUT .. "s)"
  log("--- 探测开始：" .. label .. " ---")
  present_now()            -- ★ 先把"连接中"画出去，再阻塞

  local r
  if kind == "root" then
    r = net.probe_root(base_url, TIMEOUT)
  else
    r = net.probe_graphql(base_url, TIMEOUT)
  end
  local line = net.describe(r)
  results[#results + 1] = line
  while #results > 8 do table.remove(results, 1) end
  log(line)
  if r.sample and #r.sample > 0 then log("  响应片段：" .. r.sample) end

  busy = false
  busy_text = ""
  save_result()
end

-- ---------------------------------------------------------------------------
-- 按钮
-- ---------------------------------------------------------------------------
-- ★ 按钮做得很大：这版要顺带验证"手指落点准不准"，小按钮会把问题混进来
local BUTTONS = {
  { name = "root",   label = "1. 连接测试",   sub = "GET  /",
    x = 32,  y = 96,  w = 470, h = 208, act = function() run_probe("root") end },
  { name = "api",    label = "2. 测 GraphQL", sub = "POST /api/graphql（内省）",
    x = 522, y = 96,  w = 470, h = 208, act = function() run_probe("api") end },
  { name = "clear",  label = "3. 清空记录",   sub = "只清屏幕上的",
    x = 32,  y = 320, w = 470, h = 150,
    act = function()
      results = {}
      logs = {}
      log("已清空屏幕记录")
    end },
  { name = "quit",   label = "4. 退出",       sub = "点这里关掉程序",
    x = 522, y = 320, w = 470, h = 150,
    act = function()
      banner = "点【退出】按钮"
      quit_at = love.timer.getTime() + 0.5
      log("请求退出（按钮）")
    end },
}

local CLOSE_BTN = { x = 936, y = 8, w = 80, h = 64 }

local function hit(b, x, y)
  return x >= b.x and x <= b.x + b.w and y >= b.y and y <= b.y + b.h
end

local function handle_tap(x, y)
  flash = { x = x, y = y, t = love.timer.getTime() }
  log(string.format("触摸 (%d,%d)", math.floor(x), math.floor(y)))

  if hit(CLOSE_BTN, x, y) then
    banner = "点右上角 ✕"
    quit_at = love.timer.getTime() + 0.5
    log("请求退出（✕）")
    return
  end
  for _, b in ipairs(BUTTONS) do
    if hit(b, x, y) then
      pressed = { name = b.name, t = love.timer.getTime() }
      log("按下按钮：" .. b.label)
      b.act()
      return
    end
  end
  log("（点在空白处）")
end

-- ---------------------------------------------------------------------------
-- love 回调
-- ---------------------------------------------------------------------------
function M.load()
  started = love.timer.getTime()

  -- ★ 中文字体：默认字体没有汉字，必须换随包的中文字体
  local okf, fm = pcall(require, "fonts")
  local F = (okf and fm and fm.load and
             fm.load{ love = love, sizes = { big = 26, mid = 18, small = 14 } }) or {}
  local fonts_desc = (okf and fm and fm.describe) and fm.describe(F)
                     or "字体：fonts 模块不可用 → LÖVE 默认（方框）"
  font_small = F.small or love.graphics.newFont(14)
  font       = F.mid   or love.graphics.newFont(18)
  font_big   = F.big   or love.graphics.newFont(26)

  love.window.setTitle("RGDS Suwayomi（阅读器骨架）")

  -- ★ 定屏：界面必须在手指所在的那块屏上
  local st = screen.init()
  log("=== RGDS Suwayomi 阅读器骨架 启动 ===")
  log(fonts_desc)
  for _, a in ipairs(screen.attempts()) do log("屏：" .. a) end
  log("屏：" .. screen.describe())
  local warn = screen.warning()
  if warn then log("屏：" .. warn) end

  local why
  base_url, why = resolve_server()
  log("服务端：" .. base_url .. "（来源：" .. tostring(why) .. "）")

  local sok, swhy = net.available()
  -- ★ 只取第一行：require 失败时 Lua 会把几十行 package.path 搜索记录塞进错误消息，
  --   整段写进日志会把真正有用的信息淹掉（用户拔卡看日志时看不出来）。
  do
    local why1 = tostring(swhy):match("([^\r\n]*)") or tostring(swhy)
    log("luasocket：" .. (sok and "可用" or ("不可用 —— " .. why1)))
  end

  hold = tonumber(os.getenv("RGDS_READER_HOLD") or "") or 0
  if hold > 0 then log("自动退出：" .. hold .. " 秒后（RGDS_READER_HOLD）") end

  -- ★ 输入：纯触摸（按键通路默认关）
  local ok_i, mod = pcall(require, "rgds_input")
  if ok_i and mod then
    input = mod
    input.attach{
      tapIsDismiss = false,      -- ★ 应用型宿主：点击是"点按钮"，不是"关闭"
      onTap = function(x, y) handle_tap(x, y) end,
      onDismiss = function(who) log("dismiss 回调：" .. tostring(who)) end,
      diag = function(s) log("input: " .. s) end,
      logfile = LOG_FILE,
    }
    log("输入模式：" .. (input.input_mode and input.input_mode() or "?"))
    log(input.dismiss_hint())
    if input.key_scan_count then
      log("按键候选节点 " .. input.key_scan_count() .. " 个（仅扫描，未打开）")
    end
  else
    log("!! rgds_input 加载失败：" .. tostring(mod))
  end

  save_result()
  log("load 完成")
end

function M.update(dt)
  if input then input.update() end

  if quit_at > 0 and love.timer.getTime() >= quit_at then
    love.event.quit()
    return
  end
  if hold > 0 and (love.timer.getTime() - started) >= hold then
    log("到时自动退出")
    save_result()
    love.event.quit()
  end
end

-- ---------------------------------------------------------------------------
-- 绘制
-- ---------------------------------------------------------------------------
local function draw_button(b, active)
  local now = love.timer.getTime()
  local is_pressed = active and pressed and pressed.name == b.name
                    and (now - pressed.t) < 0.35

  love.graphics.setColor(is_pressed and 0.22 or 0.14,
                         is_pressed and 0.34 or 0.16,
                         is_pressed and 0.42 or 0.26, 1)
  love.graphics.rectangle("fill", b.x, b.y, b.w, b.h, 12, 12)
  love.graphics.setColor(is_pressed and 0.55 or 0.35,
                         is_pressed and 0.95 or 0.42,
                         is_pressed and 0.70 or 0.62, 1)
  love.graphics.rectangle("line", b.x, b.y, b.w, b.h, 12, 12)

  love.graphics.setFont(font_big)
  love.graphics.setColor(0.96, 0.97, 1.00, 1)
  love.graphics.printf(b.label, b.x, b.y + 34, b.w, "center")

  love.graphics.setFont(font_small)
  love.graphics.setColor(0.72, 0.78, 0.88, 1)
  love.graphics.printf(b.sub, b.x, b.y + b.h - 44, b.w, "center")
end

local function draw_lower()
  -- 顶栏（下屏）
  love.graphics.setColor(0.14, 0.13, 0.22, 1)
  love.graphics.rectangle("fill", 0, 0, 1024, 80)
  love.graphics.setFont(font)
  love.graphics.setColor(0.95, 0.85, 0.45, 1)
  love.graphics.print("RGDS Suwayomi（纯触摸）", 16, 12)
  love.graphics.setFont(font_small)
  love.graphics.setColor(0.70, 0.76, 0.88, 1)
  love.graphics.print(base_url, 16, 46)

  -- 右上角 ✕（第二个退出入口，故意做成永远可见）
  love.graphics.setColor(0.40, 0.12, 0.14, 1)
  love.graphics.rectangle("fill", CLOSE_BTN.x, CLOSE_BTN.y,
                          CLOSE_BTN.w, CLOSE_BTN.h, 10, 10)
  love.graphics.setColor(1, 0.75, 0.75, 1)
  love.graphics.setFont(font_big)
  love.graphics.printf("✕", CLOSE_BTN.x, CLOSE_BTN.y + 14,
                       CLOSE_BTN.w, "center")

  for _, b in ipairs(BUTTONS) do draw_button(b, true) end

  -- 日志区
  love.graphics.setFont(font_small)
  love.graphics.setColor(0.55, 0.62, 0.74, 1)
  local y = 496
  for i = math.max(1, #logs - 5), #logs do
    if logs[i] then
      love.graphics.print(logs[i], 32, y)
      y = y + 20
    end
  end

  -- 底部：关闭提示 + 触摸健康度
  love.graphics.setColor(0.13, 0.13, 0.20, 1)
  love.graphics.rectangle("fill", 0, 700, 1024, 68)
  love.graphics.setColor(0.68, 0.72, 0.82, 1)
  love.graphics.print("关闭：点【4. 退出】或右上角 ✕", 32, 712)
  if input then
    local tn = input.tap_count and input.tap_count() or 0
    local age = love.timer.getTime() - started
    if tn == 0 and age > 20 then
      love.graphics.setColor(1, 0.45, 0.45, 1)
      love.graphics.print("!! 20 秒内一次触摸都没收到 —— 检查触摸设备/权限",
                          32, 738)
    else
      love.graphics.setColor(0.55, 0.78, 0.60, 1)
      love.graphics.print(string.format("已收到触摸 %d 次", tn), 32, 738)
    end
  end

  -- 点击反馈
  if flash then
    local age = love.timer.getTime() - flash.t
    if age < 1.0 then
      local r = 20 + age * 60
      local a = math.max(0, 1 - age)
      love.graphics.setColor(0.25, 0.95, 0.60, a * 0.8)
      love.graphics.circle("line", flash.x, flash.y, r)
    else
      flash = nil
    end
  end

  -- "连接中" 覆盖层 —— 阻塞请求期间唯一能看到的东西
  if busy then
    love.graphics.setColor(0, 0, 0, 0.62)
    love.graphics.rectangle("fill", 0, 0, 1024, 768)
    love.graphics.setFont(font_big)
    love.graphics.setColor(1, 0.92, 0.55, 1)
    love.graphics.printf(busy_text, 60, 350, 904, "center")
    love.graphics.setFont(font_small)
    love.graphics.setColor(0.80, 0.85, 0.95, 1)
    love.graphics.printf("（阻塞式请求，最长 " .. TIMEOUT .. " 秒）", 60, 400, 904, "center")
  end
end

local function draw_upper()
  local r = screen.upper_rect()
  if not r then return end
  love.graphics.setColor(0.07, 0.07, 0.11, 1)
  love.graphics.rectangle("fill", r.x, r.y, r.w, r.h)
  love.graphics.setColor(0.30, 0.28, 0.45, 1)
  love.graphics.rectangle("line", r.x, r.y, r.w, r.h)

  love.graphics.setFont(font_big)
  love.graphics.setColor(0.95, 0.85, 0.45, 1)
  love.graphics.printf("RGDS Suwayomi", r.x, r.y + 22, r.w, "center")

  love.graphics.setFont(font_small)
  love.graphics.setColor(0.72, 0.78, 0.90, 1)
  love.graphics.printf("操作全在【下屏】—— 手指能碰到的那块屏",
                       r.x, r.y + 66, r.w, "center")

  local warn = screen.warning()
  if warn then
    love.graphics.setColor(1, 0.45, 0.45, 1)
    love.graphics.printf(warn, r.x + 30, r.y + 102, r.w - 60, "center")
  end

  love.graphics.setColor(0.62, 0.70, 0.84, 1)
  love.graphics.printf("服务端：" .. base_url, r.x + 30, r.y + 150, r.w - 60, "center")

  -- 探测结果
  love.graphics.setFont(font_small)
  local y = r.y + 200
  love.graphics.setColor(0.80, 0.86, 0.96, 1)
  if #results == 0 then
    love.graphics.printf("（还没有探测结果 —— 请在【下屏】点「1. 连接测试」）",
                         r.x + 30, y, r.w - 60, "center")
  else
    for _, line in ipairs(results) do
      love.graphics.printf(line, r.x + 24, y, r.w - 48, "left")
      y = y + 26
    end
  end

  love.graphics.setColor(0.42, 0.48, 0.60, 1)
  love.graphics.printf(screen.describe(), r.x + 20, r.y + r.h - 44,
                       r.w - 40, "center")
end

draw_all = function()
  love.graphics.clear(0.10, 0.11, 0.14, 1)
  draw_upper()

  local lr = screen.lower_rect()
  love.graphics.push()
  love.graphics.translate(lr.x, lr.y)
  if screen.is_dual() then love.graphics.setScissor(lr.x, lr.y, lr.w, lr.h) end
  draw_lower()
  love.graphics.setScissor()
  love.graphics.pop()

  if banner and quit_at > 0 then
    local W, H = love.graphics.getWidth(), love.graphics.getHeight()
    local bw, bh = 560, 80
    local bx, by = (W - bw) / 2, (H - bh) / 2
    love.graphics.setColor(0.10, 0.45, 0.25, 0.95)
    love.graphics.rectangle("fill", bx, by, bw, bh, 10, 10)
    love.graphics.setColor(1, 1, 1, 1)
    love.graphics.setFont(font_big)
    love.graphics.printf("★ " .. banner, bx, by + 22, bw, "center")
  end
end

function M.draw()
  draw_all()
end

-- ---------------------------------------------------------------------------
-- 其他回调
-- ---------------------------------------------------------------------------
function M.keypressed(key)     if input then input.keypressed(key) end end
function M.joystickpressed(j, b) if input then input.joystickpressed(j, b) end end
function M.gamepadpressed(j, b)  if input then input.gamepadpressed(j, b) end end

function M.mousepressed(x, y)
  -- 有些配置下 SDL 把触摸当鼠标事件送进来。窗口坐标 -> 下屏本地坐标。
  local lx, ly = screen.to_local(x, y)
  if lx >= 0 and lx <= 1024 and ly >= 0 and ly <= 768 then
    handle_tap(lx, ly)
  end
end

function M.touchpressed(id, x, y)
  local lx, ly = screen.to_local(x, y)
  if lx >= 0 and lx <= 1024 and ly >= 0 and ly <= 768 then
    handle_tap(lx, ly)
  end
end

function M.quit()
  if input then input.detach() end
  save_result()
  log("退出（结果文件已写）")
end

return M
