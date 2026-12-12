--[[
  rgds_screen.lua —— RGDS Plus 双屏布局探测 + 触摸坐标映射（纯触摸路线的基础件）

  ============================================================================
  为什么必须有这个模块（这是"纯触摸"能不能成立的前提）
  ============================================================================

  RGDS Plus 的关键事实（探针报告 + 本机移植手册，均已实机取证）：

      逻辑 x=0..1023    -> DSI-1 -> 物理【上屏】
      逻辑 x=1024..2047 -> DSI-2 -> 物理【下屏】
      触摸面板 gt9xx-0 装在【下屏】，报的坐标是 **下屏本地坐标 0..1023 / 0..767**

  ★ Weston 把触摸的设备绑定标到了 DSI-1（日志原话
    `associating input device event1 with output DSI-1`），
    但物理面板其实在下屏 —— 这个错位就是必须自写 rgds_evdev 的根因。
    我们自己读 evdev，拿到的是**下屏本地坐标**，不需要减 1024；
    反过来，**要在下屏画东西，就必须把绘制坐标 +1024**。

  ★ 由此得到一条很容易被忽略、但会直接毁掉"纯触摸"的结论：

      如果 LÖVE 只开一个 1024x768 的窗口，Weston 会把它放在 DSI-1（上屏）。
      于是 —— 界面画在【上屏】，而你的手指在【下屏】。
      手指按的地方和按钮长得在的地方**不是同一块屏**，按钮永远点不到。

    这正是早期触摸验证程序的处境（用户看到"点下屏、上屏预览跟手"）。
    原来的触摸验证程序对此无所谓（它就是来看坐标的），
    但**真正的应用必须有界面在手指所在的那块屏上**。

  → 所以：开一个 **2048x768 的窗口**（Weston 的桌面就是 2048x768），
    左半 = 上屏，右半 = 下屏。界面画在右半，触摸坐标 +1024 映射进去。
    这也是双屏机型的通行做法（左半上屏、右半下屏）。

  ============================================================================
  开窗口这件事不能想当然，所以做成了"阶梯重试"
  ============================================================================
  Weston 可能把两路 DSI 暴露成：
    (a) 一个 2048x768 的输出   -> fullscreen 一把就成
    (b) 两个各 1024x768 的输出 -> fullscreen 只会占满其中一块，得换形态
  所以按 fullscreen/desktop -> fullscreen/normal -> fullscreen/exclusive
  -> borderless 依次试，每次都**读回真实尺寸**再决定，读不到 2048 就继续下一档，
  全失败则**明确退回单屏**并给出警告（不静默画到错误的屏上）。

  ★ 关键的一条：**不因为 getDesktopDimensions() 报得窄就提前放弃。**
    那个值可能只反映单个输出的宽度，而实际能开出 2048 的全宽窗口。
    把它当门槛 = 明明能双屏的机器被判死，直接退回"界面在上屏"的不可用状态。
    试一次的代价只有几毫秒，所以**默认总是试**。

  可用 RGDS_SCREEN 强制：auto（默认）/ dual / single

  ============================================================================
  对外 API
  ============================================================================
    * M.init([force])        探测 + 按需重开窗口（在 love.load 里调）
    * M.is_dual()           是否拿到双屏
    * M.mode()              "dual" | "single"
    * M.win_w(), M.win_h()  真实窗口尺寸
    * M.lower_rect()        下屏（触摸屏）在窗口里的 {x, y, w, h}
    * M.upper_rect()        上屏在窗口里的 {x, y, w, h}
    * M.to_window(x, y)     下屏本地坐标 -> 窗口坐标（画触摸点用这个）
    * M.to_local(x, y)      窗口坐标 -> 下屏本地坐标（反查用）
    * M.describe()          一行诊断（写日志 / 画在屏幕上）
    * M.warning()           单屏时的警告文字；双屏时返回 nil
    * M.reset()             清状态（测试用）

  设计原则：
    * **绝不静默**：拿不到双屏就返回警告，让调用方画在屏幕上。
    * 没有 love 的环境（离线测试 / 纯 Lua）也能跑 —— 全部走 rawget(_G,"love")。
    * 真的拿不到双屏时**不假装成功**，退回原来被实机验证过的 1024x768 单屏行为。
]]

local M = {}

local DUAL_W, DUAL_H = 2048, 768
local HALF_W, HALF_H = 1024, 768

-- ---------------------------------------------------------------------------
-- 内部状态
-- ---------------------------------------------------------------------------
local S = {
  inited     = false,
  mode       = "single",     -- "dual" | "single"
  win_w      = HALF_W,
  win_h      = HALF_H,
  desktop_w  = 0,
  desktop_h  = 0,
  lower_x    = 0,            -- 下屏在窗口内的 x 偏移
  lower_y    = 0,
  lower_w    = HALF_W,
  lower_h    = HALF_H,
  reason     = "尚未初始化",
  attempts   = {},           -- 每一档尝试的结果，写日志用
}

-- ---------------------------------------------------------------------------
-- 对 love 的访问一律走这里，便于离线测试时注入
-- ---------------------------------------------------------------------------
local function L()
  return rawget(_G, "love")
end

local function desktop_dims()
  local lv = L()
  if not (lv and lv.window and lv.window.getDesktopDimensions) then
    return nil, nil
  end
  local ok, w, h = pcall(lv.window.getDesktopDimensions)
  if ok and type(w) == "number" and w > 0 then
    return w, h
  end
  return nil, nil
end

local function real_dims()
  local lv = L()
  if lv and lv.graphics and lv.graphics.getDimensions then
    local ok, w, h = pcall(lv.graphics.getDimensions)
    if ok and type(w) == "number" and w > 0 then
      return w, h
    end
  end
  return nil, nil
end

local function try_setmode(w, h, flags)
  local lv = L()
  if not (lv and lv.window and lv.window.setMode) then
    return false, "love.window.setMode 不可用"
  end
  local ok, res = pcall(lv.window.setMode, w, h, flags)
  if not ok then
    return false, "setMode 抛异常：" .. tostring(res)
  end
  if res == false then
    return false, "setMode 返回 false"
  end
  return true, "ok"
end

-- ---------------------------------------------------------------------------
-- 状态与窗口尺寸同步
-- ---------------------------------------------------------------------------
local function sync_from_window()
  local w, h = real_dims()
  if w then
    S.win_w, S.win_h = w, h
  end
  if S.mode == "dual" then
    S.lower_x, S.lower_y = HALF_W, 0
    S.lower_w, S.lower_h = HALF_W, HALF_H
  else
    -- 单屏：只能画在唯一的那块屏上（通常是上屏）。
    -- 不假装下屏在别处 —— 警告由 M.warning() 给出。
    S.lower_x, S.lower_y = 0, 0
    S.lower_w, S.lower_h = math.min(S.win_w, HALF_W), S.win_h
  end
  return S
end

-- ---------------------------------------------------------------------------
-- 探测
-- ---------------------------------------------------------------------------
--- 探测并（必要时）重开窗口
--  @param force 可选 "auto" | "dual" | "single"（默认取环境变量 RGDS_SCREEN，再默认 auto）
--  @return 状态表
function M.init(force)
  local want = force or os.getenv("RGDS_SCREEN") or "auto"
  want = tostring(want):lower()
  S.attempts = {}
  S.inited = true

  local dw, dh = desktop_dims()
  S.desktop_w, S.desktop_h = dw or 0, dh or 0

  local function note(s)
    S.attempts[#S.attempts + 1] = s
  end
  note(string.format("桌面 %sx%s（getDesktopDimensions）",
       tostring(dw), tostring(dh)))

  -- 强制单屏
  if want == "single" or want == "0" then
    S.mode = "single"
    S.reason = "RGDS_SCREEN=single（强制单屏）"
    sync_from_window()
    return S
  end

  -- ★ 只因为"桌面看起来不够宽"就提前放弃，是**错的**。
  --
  --   实测背景：getDesktopDimensions() 报的是 **SDL 认得的那个输出**的尺寸。
  --   Weston 把两路 DSI 暴露成两个独立输出时，它会报 1024x768 ——
  --   但这时候开一个 2048x768 的窗口**仍然可能成功**
  --   （Weston 会把窗口拉伸/拼接过去，顶层 client 型的 Port 就是这么跑的）。
  --
  --   反过来，如果拿这个值当门槛：明明能双屏的机器会被判成"开不了双屏"，
  --   于是退回单屏 —— 而单屏意味着**界面在上屏、手指在下屏**，
  --   应用直接不可用。这个错判的代价是整个程序废掉。
  --
  --   而"总是试一次"的代价只是：setMode 返回 false，或尺寸被夹回 1024x768，
  --   然后继续下一档。四档加起来几毫秒。**便宜、且不会误判。**
  --
  --   → 所以这里只把桌面尺寸当**线索**记进日志，不当门槛。
  local desktop_hint = (dw ~= nil and dw < DUAL_W)
  if want ~= "dual" and want ~= "1" and desktop_hint then
    note(string.format(
      "★ 桌面只报了 %dx%d（< %d），但**照样去试**宽窗口 —— " ..
      "getDesktopDimensions 可能只反映单个输出，不代表开不出 2048",
      dw, dh or 0, DUAL_W))
  end

  -- ★ 阶梯尝试三种窗口形态，每档都读回真实尺寸再决定
  local ladder = {
    { "fullscreen/desktop", { fullscreen = true, fullscreentype = "desktop", vsync = 1 } },
    { "fullscreen/normal",  { fullscreen = true, fullscreentype = "normal",  vsync = 1 } },
    { "fullscreen/exclusive", { fullscreen = true, fullscreentype = "exclusive", vsync = 1 } },
    { "borderless",         { fullscreen = false, borderless = true, vsync = 1 } },
  }

  local got = false
  for _, step in ipairs(ladder) do
    local label, flags = step[1], step[2]
    local ok, why = try_setmode(DUAL_W, DUAL_H, flags)
    local w, h = real_dims()
    note(string.format("尝试 %-20s -> setMode=%s 实测 %sx%s",
         label, tostring(ok), tostring(w), tostring(h)))
    if w and w >= DUAL_W then
      got = true
      note("命中：" .. label)
      break
    end
    if not ok then note("  失败原因：" .. tostring(why)) end
  end

  if got then
    S.mode = "dual"
    S.reason = string.format("双屏窗口 %dx%d，下屏 x=%d..%d",
                             DUAL_W, DUAL_H, HALF_W, DUAL_W - 1)
    sync_from_window()
    return S
  end

  -- 双屏失败 → 明确退回单屏（并保留一份尝试记录）
  S.mode = "single"
  S.reason = "双屏窗口开不出来，已退回单屏 1024x768（界面会在上屏，手指够不到）"
  if S.desktop_w > 0 and S.desktop_w < DUAL_W then
    S.reason = S.reason .. string.format(
      "；桌面只报了 %dx%d，Weston 可能把两路 DSI 当成两个独立输出",
      S.desktop_w, S.desktop_h)
  end
  try_setmode(HALF_W, HALF_H, { vsync = 1 })
  sync_from_window()
  return S
end

-- ---------------------------------------------------------------------------
-- 查询
-- ---------------------------------------------------------------------------
function M.is_dual()  return S.mode == "dual" end
function M.mode()     return S.mode end
function M.win_w()    return S.win_w end
function M.win_h()    return S.win_h end
function M.state()    return S end
function M.attempts() return S.attempts end

function M.lower_rect()
  return { x = S.lower_x, y = S.lower_y, w = S.lower_w, h = S.lower_h }
end

function M.upper_rect()
  if S.mode ~= "dual" then
    return nil   -- 单屏时上屏就是唯一那块屏，没有独立的"上屏区域"
  end
  return { x = 0, y = 0, w = HALF_W, h = HALF_H }
end

--- 下屏本地坐标（evdev 报的 0..1023 / 0..767）-> 窗口坐标
function M.to_window(x, y)
  local sx = (S.lower_w > 0) and (S.lower_w / HALF_W) or 1
  local sy = (S.lower_h > 0) and (S.lower_h / HALF_H) or 1
  return S.lower_x + (x or 0) * sx, S.lower_y + (y or 0) * sy
end

--- 窗口坐标 -> 下屏本地坐标
function M.to_local(x, y)
  local sx = (S.lower_w > 0) and (S.lower_w / HALF_W) or 1
  local sy = (S.lower_h > 0) and (S.lower_h / HALF_H) or 1
  return ((x or 0) - S.lower_x) / sx, ((y or 0) - S.lower_y) / sy
end

--- 一行诊断，写日志/画屏幕都用它
function M.describe()
  return string.format("%s 窗口%dx%d 下屏区域 %d,%d %dx%d —— %s",
    (S.mode == "dual") and "双屏" or "单屏",
    S.win_w, S.win_h,
    S.lower_x, S.lower_y, S.lower_w, S.lower_h,
    S.reason)
end

--- 单屏时返回一句必须让用户看见的警告；双屏返回 nil
function M.warning()
  if S.mode == "dual" then return nil end
  return "!! 单屏模式：界面只能画在上屏，而触摸在下屏 —— 手指点不到界面"
end

function M.reset()
  S = {
    inited = false, mode = "single",
    win_w = HALF_W, win_h = HALF_H,
    desktop_w = 0, desktop_h = 0,
    lower_x = 0, lower_y = 0, lower_w = HALF_W, lower_h = HALF_H,
    reason = "已重置", attempts = {},
  }
end

-- 常量导出（宿主有时要自己算）
M.DUAL_W = DUAL_W
M.DUAL_H = DUAL_H
M.HALF_W = HALF_W
M.HALF_H = HALF_H

return M
