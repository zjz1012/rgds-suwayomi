--[[
  msgbox_app.lua —— RGDS Plus 极简文本显示器（纯触摸 + 界面在下屏）

  ============================================================================
  它为什么存在
  ============================================================================
  /bin/weston-terminal 在本机**任何选项都被拒**（连 usage 里列着的 --shell=
  都不接受，实测存活 44ms），而本程序的触摸链路已实机证实 **LÖVE 一定能上屏**。
  所以把"显示一段文字"交给 LÖVE —— 这是最后也最可靠的兜底通道。

  ============================================================================
  ★★ 本轮修掉的两个真 bug（都是"表面看不出来"的那种）
  ============================================================================

  ① **require 沙箱**：原来 msgbox 是**独立的游戏目录**（`<app>/msgbox/`），
     love_msg.sh 跑的是 `love <app>/msgbox ...`。
     而 LÖVE 的 require 只能在"游戏目录"内找 —— 于是
         require("rgds_input")   ->  <app>/msgbox/rgds_input.lua  -> 没有
     **整个输入层静默加载失败**，msgbox 根本没有关闭手段，只能等它跑满时长。
     因为它包在 pcall 里、失败只写日志，所以谁都没发现
     （notify.sh 又用"存活时长"判成功，正好把这个问题盖住了）。

     修法：msgbox 改成**同一个游戏目录下的一个应用模块**，
     由 main.lua 分发（`love <app> msgbox <body> <title> <hold>`）。
     这样它和 touchtest / reader 共用 rgds_evdev / rgds_input / rgds_screen，
     不会再出现"模块找不到"。

  ② **窗口尺寸**：原来没有 conf.lua，LÖVE 默认 **800x600**，
     而界面按 1024x768 画 → 右边和下边被裁（用户反馈的"预览图不完整"）。
     现在 conf.lua 明确 1024x768，并由 rgds_screen 升到 2048x768 双屏。

  ============================================================================
  关闭方式（本版：纯触摸）
  ============================================================================
  触摸是真机验证过的那条路。物理按键通路默认关闭（RGDS_INPUT_KEYS=1 可开）。
  点屏幕任意位置 → 亮 1.4 秒「★ 输入已收到」横幅 → 退出。
  ★ 横幅不能省：否则窗口瞬间消失，用户分不清"点击生效了"还是"到时自动退了"。

  ============================================================================
  退出标记（调用方靠它把"短存活"判成成功）
  ============================================================================
     <RGDS_TT_ROOT>/logs/input_seen.flag     或
     /tmp/rgds_input_seen.flag
  调用方（love_msg.sh）要求它**比本轮启动戳更新**才采信 ——
  不依赖"有没有 rm 成功"，避免上一轮的标记冒充这一轮。

  ============================================================================
  参数（由 main.lua 转发）
  ============================================================================
    args = { "msgbox", <正文文件>, [标题], [停留秒] }
    环境变量 RGDS_MSG_BODY / RGDS_MSG_TITLE / RGDS_MSG_HOLD 亦可（有则优先用于兜底）
]]

local screen = require("rgds_screen")

local M = {}

local body_path, title, hold

local lines = {}
local font, font_small
local scroll = 0
local elapsed = 0
local log_file = nil
local flag_file = nil      -- ★ 输入触发的退出标记（供调用方判定）
local input = nil          -- rgds_input 模块
local taps = {}            -- 最近点击的视觉反馈 {x=,y=,t=}
local diag_lines = {}      -- 最近几条输入诊断，直接画在屏幕上
local banner = nil         -- ★ "已收到输入"横幅文字
local quitting = false
local quit_at = 0
local started = 0

local TITLE_H = 46
local FOOT_H  = 34
local DIAG_MAX = 4
local BANNER_MS = 1.4      -- 收到输入后，横幅停留多久再真正退出

-- ---------------------------------------------------------------------------
-- 独立日志 + 标记文件（不依赖启动器 stdout）
-- ---------------------------------------------------------------------------
do
  local roots = {}
  local r = os.getenv("RGDS_TT_ROOT") or os.getenv("RGDS_APP_DIR")
  if r and #r > 0 then
    roots[#roots + 1] = { log = r .. "/logs/msg.log",
                          flag = r .. "/logs/input_seen.flag" }
  end
  roots[#roots + 1] = { log = "/tmp/rgds_msg.log",
                        flag = "/tmp/rgds_input_seen.flag" }
  for _, p in ipairs(roots) do
    local f = io.open(p.log, "w")
    if f then
      log_file  = p.log
      flag_file = p.flag
      f:close()
      break
    end
  end
end

local function log(s)
  if not log_file then return end
  local f = io.open(log_file, "a")
  if f then f:write(os.date("%H:%M:%S ") .. s .. "\n"); f:close() end
end

local function screen_diag(s)
  diag_lines[#diag_lines + 1] = s
  while #diag_lines > DIAG_MAX do table.remove(diag_lines, 1) end
end

local function wrap(text, width)
  local out = {}
  for raw in (text .. "\n"):gmatch("([^\n]*)\n") do
    if #raw == 0 then
      out[#out + 1] = ""
    else
      local cur = ""
      for word in raw:gmatch("%S+") do
        if #cur == 0 then
          cur = word
        elseif #cur + 1 + #word <= width then
          cur = cur .. " " .. word
        else
          out[#out + 1] = cur
          cur = word
        end
      end
      if #cur > 0 then out[#out + 1] = cur end
    end
  end
  return out
end

--- ★ 写"输入触发了退出"的标记文件，调用方据此把短存活判成成功
local function write_flag(why)
  if not flag_file then return end
  local f = io.open(flag_file, "w")
  if f then
    f:write(string.format("%s input=%s elapsed=%.2f\n",
            os.date("%Y-%m-%d %H:%M:%S"), why, elapsed))
    f:close()
    log("已写标记 " .. flag_file)
  else
    log("标记写入失败 " .. tostring(flag_file))
  end
end

--- ★ 统一的"该关闭了"入口：不立刻 quit，先亮 1.4s 横幅。
local function request_quit(why)
  if quitting then return end
  quitting = true
  banner = why
  quit_at = love.timer.getTime() + BANNER_MS
  screen_diag("★ 收到：" .. why)
  log("dismiss(" .. why .. ")")
  write_flag(why)
end

-- ---------------------------------------------------------------------------
-- 参数解析
-- ---------------------------------------------------------------------------
local function parse_args(args)
  -- ★ 不要把位置参数当**唯一**通道 —— 我们并没有实机验证过
  --   `love <dir> msgbox <body> <title> <hold>` 时，LÖVE 交到 love.load 的
  --   arg 表里**含不含游戏目录那一段**。含的话 args[2] 就是 "msgbox" 而不是正文路径，
  --   整个窗口就会显示"无法读取正文文件"（而且不报错，只是内容不对）。
  --
  --   所以这里两手抓、且**以环境变量为准**：
  --     love_msg.sh 在起窗前 export 了 RGDS_MSG_BODY / TITLE / HOLD，
  --     这条通道不依赖 arg 表的形状，最稳。
  --   位置参数改成"锚定 msgbox 标记再往后取三个"，万一 env 没传也能兜住。
  local env_body  = os.getenv("RGDS_MSG_BODY")
  local env_title = os.getenv("RGDS_MSG_TITLE")
  local env_hold  = os.getenv("RGDS_MSG_HOLD")

  -- 从 args 里找 "msgbox" 这个标记，它后面三个就是 body/title/hold
  local at, t = nil, type(args)
  if t == "table" then
    for i = 1, #args do
      if tostring(args[i] or ""):lower() == "msgbox" then at = i; break end
    end
  end
  local a_body, a_title, a_hold
  if at then
    a_body, a_title, a_hold = args[at + 1], args[at + 2], args[at + 3]
  end

  body_path = (env_body and #env_body > 0) and env_body or (a_body or "")
  title     = (env_title and #env_title > 0) and env_title or (a_title or "RGDS")
  hold      = tonumber((env_hold and #env_hold > 0 and env_hold) or a_hold or "") or 15
end

-- ---------------------------------------------------------------------------
-- love 回调
-- ---------------------------------------------------------------------------
function M.load(args)
  parse_args(args)
  started = love.timer.getTime()
  log("load body=" .. tostring(body_path) .. " title=" .. tostring(title)
      .. " hold=" .. tostring(hold))

  -- ★ 定屏：界面要画在手指所在的那块屏上
  local st = screen.init()
  for _, a in ipairs(screen.attempts()) do log("屏：" .. a) end
  log("屏：" .. screen.describe())

  local f = io.open(body_path, "r")
  if f then
    local text = f:read("*a")
    f:close()
    lines = wrap(text, 92)
    log("正文读取成功，行数=" .. tostring(#lines))
  else
    lines = {
      "!! 无法读取正文文件：",
      tostring(body_path),
      "",
      "但本程序能上屏 == LÖVE 通道可用。",
      "",
      "点屏幕任意位置可关闭本窗口。",
    }
    log("正文读取失败：" .. tostring(body_path))
  end

  -- ★ 中文字体：默认字体没有汉字，换随包的中文字体
  local okf, fm = pcall(require, "fonts")
  local F = (okf and fm and fm.load and
             fm.load{ love = love, sizes = { big = 22, mid = 16, small = 13 } }) or {}
  font       = F.big or love.graphics.getFont()
  font_small = F.mid or font

  love.graphics.setBackgroundColor(0.06, 0.06, 0.10)
  love.window.setTitle("RGDS")

  -- ★ 挂输入：本版纯触摸（rgds_input 的按键通路默认关）
  local ok_i, mod = pcall(require, "rgds_input")
  if ok_i and mod then
    input = mod
    input.attach{
      onDismiss = function(why) request_quit(why) end,
      onTap = function(x, y, slot)
        taps[#taps + 1] = { x = x, y = y, t = love.timer.getTime(), slot = slot }
        while #taps > 8 do table.remove(taps, 1) end
      end,
      diag = screen_diag,
      logfile = log_file,
    }
    screen_diag("输入模式：" .. (input.input_mode and input.input_mode() or "?"))
    log("attach 完成；输入模式=" .. (input.input_mode and input.input_mode() or "?")
        .. "；" .. input.dismiss_hint())
  else
    screen_diag("输入层加载失败：" .. tostring(mod))
    log("rgds_input 加载失败：" .. tostring(mod))
  end

  log("load 完成")
end

function M.update(dt)
  elapsed = elapsed + dt
  if input then input.update() end

  if quitting and love.timer.getTime() >= quit_at then
    log("退出（输入触发）")
    love.event.quit()
    return
  end

  -- 自动滚屏
  local total = #lines * 26
  local view = 768 - TITLE_H - FOOT_H - 40
  if total > view then
    scroll = math.min(scroll + dt * 22, total - view)
  end

  -- 到时退出 —— 正常路径，**不走 request_quit**（没有输入就不该写标记）
  if elapsed >= hold and not quitting then
    log("到时退出（" .. tostring(hold) .. "s）")
    love.event.quit()
  end
end

-- ---------------------------------------------------------------------------
-- 绘制（全部在**下屏本地坐标** 0..1023 / 0..767 里）
-- ---------------------------------------------------------------------------
local function draw_lower()
  local W, H = 1024, 768

  -- 标题条
  love.graphics.setColor(0.18, 0.16, 0.30)
  love.graphics.rectangle("fill", 0, 0, W, TITLE_H)
  love.graphics.setColor(1, 0.85, 0.35)
  love.graphics.setFont(font)
  love.graphics.print(title, 16, 10)

  -- 正文
  love.graphics.setColor(0.90, 0.92, 0.95)
  love.graphics.setFont(font_small)
  for i, ln in ipairs(lines) do
    local y = TITLE_H + 14 + (i - 1) * 26 - scroll
    if y > TITLE_H and y < H - FOOT_H then
      love.graphics.print(ln, 16, y)
    end
  end

  -- 触摸点击反馈（大扩散圆环，"我点到了"肉眼可见）
  local now = love.timer.getTime()
  for _, t in ipairs(taps) do
    local age = now - t.t
    if age < 1.2 then
      local r = 26 + age * 46
      local a = math.max(0, 1 - age / 1.2)
      love.graphics.setColor(0.20, 0.95, 0.55, a * 0.85)
      love.graphics.circle("fill", t.x, t.y, r)
      love.graphics.setColor(1, 1, 1, a)
      love.graphics.circle("line", t.x, t.y, r)
    end
  end

  -- 底部条
  love.graphics.setColor(0.10, 0.10, 0.16)
  love.graphics.rectangle("fill", 0, H - FOOT_H, W, FOOT_H)

  -- 左下：输入诊断
  love.graphics.setFont(font_small)
  love.graphics.setColor(0.45, 0.50, 0.60)
  local dy = H - FOOT_H + 4
  for i = math.max(1, #diag_lines - 1), #diag_lines do
    if diag_lines[i] then
      love.graphics.print(diag_lines[i], 12, dy)
      dy = dy + 16
    end
  end

  -- 右下：剩余秒数 + 关闭提示
  local left = math.max(0, hold - elapsed)
  local hint = input and input.dismiss_hint() or "关闭：屏幕点击"
  love.graphics.setColor(0.65, 0.68, 0.76)
  love.graphics.printf(string.format("%.0f 秒后自动退出   %s", left, hint),
                       0, H - FOOT_H + 9, W - 12, "right")

  -- 顶部右侧：屏幕模式（诊断）
  love.graphics.setColor(0.55, 0.60, 0.70)
  love.graphics.printf(screen.mode() == "dual" and "双屏(界面在下屏)" or "单屏!",
                       W - 260, 14, 248, "right")

  -- ★ 单屏时的警告必须画出来。
  --   单屏 = 界面在上屏、手指在下屏 = 按钮点不到 —— 这不是小事，
  --   不能只写进日志（用户看不到日志）。
  local warn = screen.warning()
  if warn then
    love.graphics.setColor(0.10, 0.04, 0.06, 0.9)
    love.graphics.rectangle("fill", 0, TITLE_H, W, 30)
    love.graphics.setColor(1, 0.55, 0.55)
    love.graphics.printf(warn, 12, TITLE_H + 7, W - 24, "left")
  end

  -- ★ 输入确认横幅
  if quitting and banner then
    local bw, bh = W - 120, 96
    local bx, by = 60, (H - bh) / 2
    love.graphics.setColor(0.10, 0.45, 0.25, 0.94)
    love.graphics.rectangle("fill", bx, by, bw, bh, 10, 10)
    love.graphics.setColor(0.45, 1.00, 0.65)
    love.graphics.rectangle("line", bx, by, bw, bh, 10, 10)
    love.graphics.setColor(1, 1, 1)
    love.graphics.setFont(font)
    love.graphics.printf("★ 输入已收到", bx, by + 14, bw, "center")
    love.graphics.setFont(font_small)
    love.graphics.setColor(0.75, 1.00, 0.85)
    love.graphics.printf(banner, bx, by + 50, bw, "center")
  end
end

local function draw_upper()
  local r = screen.upper_rect()
  if not r then return end
  love.graphics.setColor(0.05, 0.05, 0.09, 1)
  love.graphics.rectangle("fill", r.x, r.y, r.w, r.h)
  love.graphics.setFont(font)
  love.graphics.setColor(0.60, 0.66, 0.78, 1)
  love.graphics.printf("RGDS\n界面在【下屏】", r.x, r.y + 40, r.w, "center")
  love.graphics.setFont(font_small)
  love.graphics.printf("点下屏任意位置关闭本窗口",
                       r.x, r.y + 120, r.w, "center")
  local warn = screen.warning()
  if warn then
    love.graphics.setColor(1, 0.45, 0.45, 1)
    love.graphics.printf(warn, r.x + 30, r.y + 160, r.w - 60, "center")
  end
end

function M.draw()
  love.graphics.clear(0.06, 0.06, 0.10, 1)
  draw_upper()

  local lr = screen.lower_rect()
  love.graphics.push()
  love.graphics.translate(lr.x, lr.y)
  if screen.is_dual() then love.graphics.setScissor(lr.x, lr.y, lr.w, lr.h) end
  draw_lower()
  love.graphics.setScissor()
  love.graphics.pop()
end

-- ---------------------------------------------------------------------------
-- 输入回调（转发给 rgds_input；本机这些大概率不触发，按键走 evdev）
-- ---------------------------------------------------------------------------
function M.keypressed(key, scancode, isrepeat)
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
function M.joystickadded(joystick)
  if input then input.joystickadded(joystick) end
end
function M.joystickremoved(joystick)
  if input then input.joystickremoved(joystick) end
end

--- 有些配置下 SDL 把触摸当鼠标事件送进来 —— 坐标是**窗口坐标**，要换算
function M.mousepressed(x, y)
  if not input then return end
  local lx, ly = screen.to_local(x, y)
  screen_diag(string.format("鼠标/触摸 窗口(%d,%d) -> 下屏(%d,%d)",
                            x, y, math.floor(lx), math.floor(ly)))
  taps[#taps + 1] = { x = lx, y = ly, t = love.timer.getTime(), slot = -1 }
  request_quit(string.format("鼠标/触摸 (%d,%d)", math.floor(lx), math.floor(ly)))
end

function M.touchpressed(id, x, y)
  M.mousepressed(x, y)
end

function M.quit()
  if input then input.detach() end
  log(string.format("quit（输入触发的退出=%s）", tostring(quitting)))
end

return M
