--[[
  touchtest.lua —— RGDS Plus 触摸链路验证程序（双屏版 / 纯触摸）

  这个文件原来是 main.lua，现在被 main.lua 当"一个应用"分发进来。
  好处：rgds_evdev / rgds_input / rgds_screen 这些模块都在同一个游戏目录里，
  require 得到；不需要搞第二套运行时定位 / tpctrl / 日志。

  目的：在不涉及任何 UI 逻辑的前提下，验证
    gt9xx-0 -> evdev 读取 -> Type-B 解码 -> 下屏本地坐标 -> **画在正确的屏上**
  整条链路是否打通。

  ★★ 2026-09-20 第四轮修正：界面搬到【下屏】

    前三轮一直在修"按键无效"，但有个更基础的问题被放过了：
    本程序原来开的是 **1024x768 的窗口**，Weston 会把它放在 DSI-1 = 【上屏】。
    而触摸面板 gt9xx-0 装在【下屏】。
    → 界面画在上屏，手指按在下屏，**按钮永远点不到**。
    （用户看到的"点下屏、上屏预览跟手"就是这个错位。）

    修法：用 rgds_screen 开 **2048x768** 的窗口（Weston 桌面就是 2048x768），
    左半 = 上屏（只放说明/镜像），右半 = 下屏（真正的界面 + 四角靶心）。
    触摸坐标 = 下屏本地坐标 + 1024。

  ★ 本版按【纯触摸】推进：rgds_input 只挂触摸，物理按键通路默认关闭
    （RGDS_INPUT_KEYS=1 可开）。触摸是实机验证过的，按键还没。
    所以下面所有"关闭"动作都保证**点屏幕一定有效**。

  验收标准：
    1. 界面出现在【下屏】（手指能点到的那块屏）
    2. 手指点下屏四个绿圈，屏幕上的圆点落在对应的圈上（四角都要测）
    3. 拖动时圆点跟随
    4. 抬起后圆点消失
    5. 屏幕上明确写出屏幕模式（双屏/单屏）与物理按键通路状态
    6. 点击任意位置 → 出现"★ 输入已收到"横幅 → 0.9s 后退出
]]

local screen = require("rgds_screen")

local evdev = require("rgds_evdev")

local M = {}

local input = nil          -- rgds_input（可选：加载失败也不影响触摸主逻辑）

local font, font_big
local dev, err

-- 退出横幅（让"到底有没有生效"肉眼可见，别一闪而过）
local banner = nil
local quit_at = 0
local quitting = false
local BANNER_S = 0.9

-- 触摸状态：slot -> { x, y, alive }（**下屏本地坐标**）
local touches = {}
local trail = {}
local TRAIL_MAX = 200

-- 统计
local stats = {
  events = 0, commits = 0, downs = 0, moves = 0, ups = 0,
  dropped = 0, max_slots = 0,
}

local log_lines = {}
local LOG_MAX = 200

-- 兜底日志文件：stdout 只保证写到启动器那个 LOG 里。
-- 如果哪天 LOG 是空的（比如 stdout 被前端吞了），至少这里还留着。
local LOG_FILE = nil
do
  local roots = {}
  if os.getenv("RGDS_TT_ROOT") then
    roots[#roots + 1] = os.getenv("RGDS_TT_ROOT") .. "/logs/self.log"
  end
  roots[#roots + 1] = "/tmp/rgds_suwayomi.log"
  for _, p in ipairs(roots) do
    local f = io.open(p, "w")
    if f then LOG_FILE = p; f:close(); break end
  end
end

local function log(fmt, ...)
  local line = string.format(fmt, ...)
  print(line)
  log_lines[#log_lines + 1] = line
  while #log_lines > LOG_MAX do table.remove(log_lines, 1) end
  if LOG_FILE then
    local f = io.open(LOG_FILE, "a")
    if f then f:write(line, "\n"); f:close() end
  end
end

-- 屏幕上的输入诊断（最多 3 条）
local input_diag = {}
local function note(s)
  input_diag[#input_diag + 1] = s
  while #input_diag > 3 do table.remove(input_diag, 1) end
end

-- 设备发现结果（用于诊断显示）
local device_report = {}

function M.load()
  -- ★ 中文字体：LÖVE 默认字体一个汉字都没有，直接用就是整屏方框
  local okf, fm = pcall(require, "fonts")
  local F = (okf and fm and fm.load and
             fm.load{ love = love, sizes = { big = 22, mid = 14, small = 12 } }) or {}
  font     = F.mid or love.graphics.newFont(14)
  font_big = F.big or love.graphics.newFont(22)
  local fonts_desc = (okf and fm and fm.describe) and fm.describe(F)
                     or "字体：fonts 模块不可用 → LÖVE 默认（方框）"
  love.window.setTitle("RGDS Plus 触摸链路验证")

  -- ★★ 先定屏：这一步决定界面画在哪块屏上，必须最先做
  local st = screen.init()
  log("%s", fonts_desc)
  log("--- 屏幕布局 ---")
  for _, a in ipairs(screen.attempts()) do log("  %s", a) end
  log("  %s", screen.describe())
  local warn = screen.warning()
  if warn then log("  %s", warn) end

  -- 枚举所有输入设备，便于对照
  local devs = evdev.list_devices()
  for _, d in ipairs(devs) do
    device_report[#device_report + 1] = string.format("%s = %s", d.dev, d.name)
  end
  log("--- 输入设备表（%d 个）---", #device_report)
  for _, line in ipairs(device_report) do log("  %s", line) end

  -- ★ 单独列出"有按键能力"的节点（纯触摸模式下只作诊断，不打开）
  local kdevs = evdev.list_key_devices()
  log("--- 可作按键设备的节点（排除触摸/电源/耳机）：%d 个 ---", #kdevs)
  for _, d in ipairs(kdevs) do log("  %s = %s", d.dev, d.name) end

  -- 打开触摸
  dev, err = evdev.open({ name = "gt9xx-0" })
  if not dev then
    log("! 打开触摸失败：%s", tostring(err))
  else
    log("已打开触摸：%s", dev.path)
    local ax = dev:axis_ranges()
    log("  X 轴范围：%d .. %d  %s", ax.x.min, ax.x.max,
        ax.x_ok and "(ioctl 实读 OK)" or "!! ioctl 未取到，当前为兜底值")
    log("  Y 轴范围：%d .. %d  %s", ax.y.min, ax.y.max,
        ax.y_ok and "(ioctl 实读 OK)" or "!! ioctl 未取到，当前为兜底值")
    log("  event 结构体大小：%d 字节（aarch64 应为 24）", dev.ev_size)
    if dev:grab() then
      log("已 EVIOCGRAB（本程序聚焦期间独占触摸）")
    else
      log("EVIOCGRAB 失败（继续以非独占方式读取）")
    end
  end

  -- ★ 挂统一输入层。本版为纯触摸：enableKeys 走 RGDS_INPUT_KEYS（默认关）
  local ok_i, mod = pcall(require, "rgds_input")
  if ok_i and mod then
    input = mod
    input.attach{
      enableTouch = false,      -- 触摸已在本程序里直接读，不重复打开
      onDismiss = function(why)
        -- 不立刻退：先亮 0.9s 横幅。否则窗口瞬间消失，用户没法确认
        -- 到底是"点击生效了"还是"程序自己崩了"。
        if quitting then return end
        quitting = true
        banner = why
        quit_at = love.timer.getTime() + BANNER_S
        note("★ 收到：" .. why)
        log("dismiss(%s) -> 0.9s 后退出", why)
      end,
      diag   = function(s) note(s); log("input: %s", s) end,
      logfile = LOG_FILE,
    }
    log("输入模式：%s（物理按键通路 %s）",
        input.input_mode and input.input_mode() or "?",
        (input.keys_enabled and input.keys_enabled()) and "开" or "关")
    log("提示文字：%s", input.dismiss_hint())
    if input.key_scan_count then
      log("按键候选节点 %d 个（仅扫描，未打开）", input.key_scan_count())
    end
  else
    log("! rgds_input 加载失败：%s", tostring(mod))
  end

  log("load 完成")
end

function M.update(dt)
  if input then input.update() end

  -- 收到输入 → 横幅停留够久就退
  if quitting and love.timer.getTime() >= quit_at then
    love.event.quit()
    return
  end

  if not dev then return end

  dev:poll(function(committed)
    stats.commits = stats.commits + 1

    local seen = {}
    for _, c in ipairs(committed) do
      seen[c.slot] = true
      touches[c.slot] = { x = c.x, y = c.y, alive = c.phase ~= "up", id = c.id }

      if c.phase == "down" then
        stats.downs = stats.downs + 1
      else
        stats.moves = stats.moves + 1
      end
      stats.events = stats.events + 1

      if c.phase ~= "up" then
        trail[#trail + 1] = { x = c.x, y = c.y, t = love.timer.getTime() }
        while #trail > TRAIL_MAX do table.remove(trail, 1) end
      end
    end

    for slot, t in pairs(touches) do
      if not seen[slot] and not t.alive then
        touches[slot] = nil
        stats.ups = stats.ups + 1
      end
    end

    local n = 0
    for _ in pairs(touches) do n = n + 1 end
    if n > stats.max_slots then stats.max_slots = n end

    if #committed > 0 then
      local parts = {}
      for _, c in ipairs(committed) do
        parts[#parts + 1] = string.format("[slot%d id%d %s (%d,%d)]",
          c.slot, c.id, c.phase, math.floor(c.x), math.floor(c.y))
      end
      log("COMMIT %s", table.concat(parts, " "))
    end
  end)
end

-- ---------------------------------------------------------------------------
-- 绘制：全部在**下屏本地坐标**（0..1023 / 0..767）里画，
-- 由 M.draw 统一平移到窗口里的下屏位置。
-- ---------------------------------------------------------------------------
local function drawTouch()
  for slot, t in pairs(touches) do
    if t.alive then
      love.graphics.setColor(1, 0.25, 0.25, 0.9)
      love.graphics.circle("fill", t.x, t.y, 28)
      love.graphics.setColor(1, 1, 1, 1)
      love.graphics.circle("line", t.x, t.y, 28)
      love.graphics.print(string.format("slot%d", slot), t.x + 34, t.y - 10)
    end
  end

  love.graphics.setColor(1, 0.7, 0.2, 0.35)
  for i = 2, #trail do
    local a, b = trail[i - 1], trail[i]
    love.graphics.line(a.x, a.y, b.x, b.y)
  end
end

local function drawGrid()
  -- 网格：每 128 一格，并标出象限分隔，便于判断是哪一块屏
  love.graphics.setColor(0.18, 0.18, 0.24, 1)
  for x = 0, 1024, 128 do love.graphics.line(x, 0, x, 768) end
  for y = 0, 768, 128 do love.graphics.line(0, y, 1024, y) end

  love.graphics.setColor(0.28, 0.30, 0.40, 1)
  love.graphics.line(512, 0, 512, 768)
  love.graphics.line(0, 384, 1024, 384)

  -- ★ 四角靶心：这四个圈就是"四角准不准"的判据
  love.graphics.setColor(0.35, 0.95, 0.45, 1)
  local marks = { {24,24,"左上"}, {1000,24,"右上"}, {24,744,"左下"}, {1000,744,"右下"} }
  for _, m in ipairs(marks) do
    love.graphics.circle("line", m[1], m[2], 20)
    love.graphics.circle("line", m[1], m[2], 9)
    love.graphics.print(m[3], m[1] - 14, m[2] + 24)
  end

  -- 中心（如果坐标对，手指点正中间应该压上这个十字）
  love.graphics.setColor(0.45, 0.65, 1, 1)
  love.graphics.line(512 - 16, 384, 512 + 16, 384)
  love.graphics.line(512, 384 - 16, 512, 384 + 16)
  love.graphics.print("中心 (512,384)", 528, 390)
end

local function drawHud()
  love.graphics.setColor(0, 0, 0, 0.74)
  love.graphics.rectangle("fill", 0, 0, 1024, 176)
  love.graphics.setColor(1, 1, 1, 1)
  love.graphics.setFont(font_big)
  love.graphics.print("RGDS Plus 触摸链路验证（下屏）", 12, 8)

  love.graphics.setFont(font)
  love.graphics.setColor(0.78, 0.82, 0.90, 1)
  love.graphics.print(string.format(
    "设备 %s   提交 %d   触点峰值 %d   down %d / move %d / up %d",
    dev and dev.path or "(未打开)", stats.commits, stats.max_slots,
    stats.downs, stats.moves, stats.ups), 12, 40)

  if dev then
    local ax = dev:axis_ranges()
    love.graphics.print(string.format(
      "轴范围 X %d..%d(%s)  Y %d..%d(%s)   struct %d bytes   grab=%s",
      ax.x.min, ax.x.max, ax.x_ok and "实读" or "兜底",
      ax.y.min, ax.y.max, ax.y_ok and "实读" or "兜底",
      dev.ev_size, tostring(dev.grabbed)), 12, 60)
  else
    love.graphics.setColor(1, 0.5, 0.5, 1)
    love.graphics.print("触摸未打开：" .. tostring(err), 12, 60)
  end

  -- ★ 屏幕模式（这行是"界面到底在哪块屏上"的直接证据）
  local warn = screen.warning()
  if warn then
    love.graphics.setColor(1, 0.45, 0.45, 1)
    love.graphics.print(warn, 12, 84)
  else
    love.graphics.setColor(0.45, 0.90, 0.55, 1)
    love.graphics.print(screen.describe(), 12, 84)
  end

  -- 输入模式
  if input then
    local keys_on = input.keys_enabled and input.keys_enabled()
    love.graphics.setColor(keys_on and 0.95 or 0.55, 0.80, 0.50, 1)
    love.graphics.print(string.format(
      "输入模式：%s   物理按键通路：%s   按键候选节点：%s",
      input.input_mode and input.input_mode() or "?",
      keys_on and "开" or "关（纯触摸）",
      input.key_scan_count and tostring(input.key_scan_count()) or "?"),
      12, 104)
  end

  -- 最近日志
  love.graphics.setColor(0.85, 0.88, 0.95, 1)
  local y = 128
  for i = math.max(1, #log_lines - 2), #log_lines do
    love.graphics.print(log_lines[i], 12, y)
    y = y + 17
  end

  -- 右侧：输入诊断
  local dy = 40
  love.graphics.setColor(0.55, 0.85, 0.65, 1)
  for i = math.max(1, #input_diag - 3), #input_diag do
    if input_diag[i] then
      love.graphics.printf(input_diag[i], 520, dy, 496, "left")
      dy = dy + 17
    end
  end

  -- 底部提示
  love.graphics.setColor(0.60, 0.63, 0.72, 1)
  local hint = input and input.dismiss_hint() or "关闭：屏幕点击"
  love.graphics.print(hint .. "   ★ 点四个绿圈验证四角", 12, 744)
end

--- 上屏（双屏模式下的左半）画什么：镜像摘要 + 关键诊断
--  为什么放这个：用户可能先看上屏。上屏必须自己说清
--  "真正的界面在下屏"，否则会以为程序没反应。
local function drawUpperPanel()
  local r = screen.upper_rect()
  if not r then return end
  love.graphics.setColor(0.07, 0.07, 0.11, 1)
  love.graphics.rectangle("fill", r.x, r.y, r.w, r.h)
  love.graphics.setColor(0.30, 0.28, 0.45, 1)
  love.graphics.rectangle("line", r.x, r.y, r.w, r.h)

  love.graphics.setFont(font_big)
  love.graphics.setColor(0.95, 0.85, 0.45, 1)
  love.graphics.printf("RGDS Plus 触摸链路验证", r.x, r.y + 24, r.w, "center")

  love.graphics.setFont(font)
  love.graphics.setColor(0.75, 0.80, 0.90, 1)
  love.graphics.printf("界面在下屏 —— 请用手指点下屏\n（本屏只作说明）",
                       r.x, r.y + 70, r.w, "center")

  local warn = screen.warning()
  if warn then
    love.graphics.setColor(1, 0.45, 0.45, 1)
    love.graphics.printf(warn, r.x + 40, r.y + 130, r.w - 80, "center")
  end

  love.graphics.setColor(0.60, 0.66, 0.78, 1)
  love.graphics.printf(string.format(
    "%s\n提交 %d   触点峰值 %d   触摸 %s",
    screen.describe(), stats.commits, stats.max_slots,
    dev and dev.path or "(未打开)"),
    r.x + 30, r.y + 200, r.w - 60, "center")

  if input then
    love.graphics.printf(string.format("输入模式：%s   按键通路：%s",
      input.input_mode and input.input_mode() or "?",
      (input.keys_enabled and input.keys_enabled()) and "开" or "关（纯触摸）"),
      r.x + 30, r.y + 300, r.w - 60, "center")
  end

  love.graphics.setColor(0.45, 0.50, 0.62, 1)
  love.graphics.printf("点【下屏】任意位置即可关闭本程序",
                       r.x, r.y + r.h - 60, r.w, "center")
end

--- 收在两块屏上都不被裁的位置（横幅按窗口尺寸居中）
local function drawBanner()
  if not (quitting and banner) then return end
  local W, H = love.graphics.getWidth(), love.graphics.getHeight()
  local bw, bh = 660, 92
  local bx, by = (W - bw) / 2, (H - bh) / 2
  love.graphics.setColor(0.10, 0.45, 0.25, 0.95)
  love.graphics.rectangle("fill", bx, by, bw, bh, 10, 10)
  love.graphics.setColor(0.45, 1.00, 0.65, 1)
  love.graphics.rectangle("line", bx, by, bw, bh, 10, 10)
  love.graphics.setFont(font_big)
  love.graphics.setColor(1, 1, 1, 1)
  love.graphics.print("★ 输入已收到", bx + 20, by + 14)
  love.graphics.setFont(font)
  love.graphics.setColor(0.78, 1.00, 0.86, 1)
  love.graphics.print(banner, bx + 20, by + 52)
end

function M.draw()
  love.graphics.clear(0.10, 0.11, 0.14, 1)

  -- 上屏（仅双屏模式有）
  drawUpperPanel()

  -- 下屏：把绘制坐标系平移到下屏区域，之后一律用本地坐标
  local lr = screen.lower_rect()
  love.graphics.push()
  love.graphics.translate(lr.x, lr.y)
  -- 单屏时也要保证不画出窗口外
  if screen.is_dual() then
    love.graphics.setScissor(lr.x, lr.y, lr.w, lr.h)
  end

  drawGrid()
  drawTouch()
  drawHud()

  love.graphics.setScissor()
  love.graphics.pop()

  drawBanner()
end

-- ===========================================================================
-- 输入回调 —— 全部转发给 rgds_input
-- ★ 注意：love.keypressed / joystickpressed 在本机**大概率不会被调用**，
--   因为本程序跑在 weston-terminal 里面，拿不到 Weston 的按键投递。
--   本版是纯触摸版本，关闭以点击屏幕为准（那条路是 evdev 直读，已验证可用）。
-- ===========================================================================

function M.keypressed(key)
  if input then input.keypressed(key) end
end

function M.joystickpressed(joystick, button)
  if input then input.joystickpressed(joystick, button) end
end

function M.gamepadpressed(joystick, button)
  if input then input.gamepadpressed(joystick, button) end
end

function M.joystickaxis(joystick, axis, value)
  if input then input.joystickaxis(joystick, axis, value) end
end

function M.gamepadaxis(joystick, axis, value)
  if input then input.gamepadaxis(joystick, axis, value) end
end

-- 触摸点击 = 退出。注意：本程序已经独占(GRAB)了触摸，love.touch 多半收不到，
-- 所以这里主要是给"没有 grab 成功"的情况兜底。
-- ★ love.touch 的坐标是**窗口坐标**，可能已经在右半（下屏），
--   这里只做显示，不强求换算。
function M.touchpressed(id, x, y)
  note(string.format("love.touch (%d,%d)", x, y))
  log("love.touchpressed (%d,%d) -> 准备退出", x, y)
  if not quitting then
    quitting = true
    banner = string.format("love.touch 窗口坐标(%d,%d)", x, y)
    quit_at = love.timer.getTime() + BANNER_S
  end
end

function M.mousepressed(x, y, button)
  note(string.format("鼠标 (%d,%d)", x, y))
  log("mousepressed (%d,%d) -> 准备退出", x, y)
  if not quitting then
    quitting = true
    banner = string.format("鼠标 窗口坐标(%d,%d)", x, y)
    quit_at = love.timer.getTime() + BANNER_S
  end
end

function M.quit()
  if input then input.detach() end
  if dev then
    dev:close()
    log("已释放触摸设备")
  end
  -- 落盘日志，便于回传（写到包内 logs/，随卡走）
  local paths = {}
  if os.getenv("RGDS_TT_ROOT") then
    paths[#paths + 1] = os.getenv("RGDS_TT_ROOT") .. "/logs/self.log"
  end
  paths[#paths + 1] = "/tmp/rgds_suwayomi.log"
  for _, p in ipairs(paths) do
    local f = io.open(p, "w")
    if f then
      for _, line in ipairs(log_lines) do f:write(line, "\n") end
      f:close()
    end
  end
end

return M
