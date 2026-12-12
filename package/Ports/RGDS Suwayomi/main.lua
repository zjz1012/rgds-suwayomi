--[[
  main.lua —— 应用分发器（RGDS Plus / 纯触摸版）

  ============================================================================
  为什么要有这一层
  ============================================================================
  LÖVE 只认一个入口：`main.lua` + 同目录 `conf.lua`。
  而我们现在要跑**两个**程序（触摸验证 / 阅读器），它们又必须共用
  rgds_evdev / rgds_input / rgds_screen / net 这几个模块。

  LÖVE 的文件系统是**沙箱**的：require 只能在"游戏目录"里找，
  不允许 `../`。所以：
      ❌ 再开一个兄弟目录（比如 `Ports/RGDS Suwayomi Reader/`）
         —— 那样 require 不到这些模块，
         还得把运行时定位 / tpctrl / 日志那套重新抄一遍（复制两份，迟早跑偏）
      ✅ 就在**同一个目录**里放多个应用模块，由本文件分发

  分发方式（两种都支持，正式走第一种）：
      1) 命令行参数：`love <本目录> reader`     ← launch.sh 传
      2) 环境变量  ：`RGDS_TT_APP=reader`

  可用值：
      suwayomi（默认）—— ★ Suwayomi 阅读器**正式应用**（库 → 章节 → 看图，纯触摸）
      msgbox          —— 极简文本显示器（上屏兜底通道，参数由调用方给）
      touchtest       —— 触摸链路验证（四角靶心 / 坐标 / 统计；开发期用）
      reader          —— 阅读器骨架（纯触摸 + 连通性探测；开发期用）

  ★ 第十五轮合并入口后，只有 suwayomi 和 msgbox 还有调用方
    （msgbox 是 launch.sh 的上屏兜底通道）。后两个保留是因为
    tools/ 下的测试还在直接测它们 —— 它们不会再出现在 Ports 菜单里。

  ★ msgbox 以前是**独立游戏目录**（`<app>/msgbox/`），于是
    `require("rgds_input")` 在沙箱里找不到 → 输入层静默失效 →
    那个窗口根本没有关闭手段。现在它也是这里的一个应用模块，
    和其他应用共用同一批模块，不会再"找不到模块"。

  ============================================================================
  ★ 本版策略：纯触摸
  ============================================================================
  物理按键通路默认关闭（`rgds_input` 里 `RGDS_INPUT_KEYS` 默认 0）。
  理由：触摸已实机验证可用，按键的修法（自己读 evdev）还没验证过。
  先把"用触摸把应用做出来"跑通，按键随后再补。

  ============================================================================
  本文件必须足够"笨"
  ============================================================================
  它是唯一不可能被替换掉的入口。所以：
    * 不 require 任何自定义模块（只在真正要跑时按需 require）
    * 应用模块加载失败时**画出错误**，而不是白屏（白屏没法诊断）
    * 错误屏上点一下就能退出（否则就是一个关不掉的僵尸窗口）
]]

local APP_NAMES = { "suwayomi", "touchtest", "reader", "msgbox" }
-- ★ 第十五轮：默认应用从 touchtest（触摸链路验证）改成 suwayomi（正式应用）。
--   合并入口之后，包在 Ports 菜单里只暴露一个入口，而那个入口显式传
--   "suwayomi" 参数；这里改默认值是**第二道保险** —— 万一哪天有人
--   直接双击这个目录、或者旧入口脚本残留，也应该是进正式应用，
--   而不是掉进一个画着四角靶心的触摸测试界面。
local DEFAULT_APP = "suwayomi"

local impl      = nil
local app_name  = DEFAULT_APP
local load_err  = nil
local font      = nil

-- ---------------------------------------------------------------------------
-- 决定跑哪个应用
-- ---------------------------------------------------------------------------
local function pick_name(args)
  -- 1) 命令行参数（launch.sh 走这条）
  if type(args) == "table" then
    for _, v in ipairs(args) do
      if type(v) == "string" then
        local k = v:lower()
        for _, n in ipairs(APP_NAMES) do
          if k == n then return n end
        end
      end
    end
  end
  -- 2) 环境变量
  local e = os.getenv("RGDS_TT_APP")
  if e and #e > 0 then
    local k = e:lower()
    for _, n in ipairs(APP_NAMES) do
      if k == n then return n end
    end
  end
  return DEFAULT_APP
end

local function try_load(name)
  local ok, mod = pcall(require, name)
  if not ok then
    return nil, string.format("require(%q) 失败：%s", name, tostring(mod))
  end
  if type(mod) ~= "table" or type(mod.load) ~= "function" then
    return nil, string.format("%s 没有提供 load()（是模块没写完？）", name)
  end
  return mod, nil
end

-- ---------------------------------------------------------------------------
-- 错误屏 —— 保证"出问题时看得见、退得掉"
-- ---------------------------------------------------------------------------
local function draw_error()
  local W, H = love.graphics.getWidth(), love.graphics.getHeight()
  love.graphics.clear(0.16, 0.06, 0.08, 1)
  if not font then
    -- ★ 中文字体：默认字体（Vera Sans）没有汉字，错误屏全是方框
    --   就等于"没有错误屏" —— 而错误屏恰恰是最需要看清的那一块。
    local okm, fm = pcall(require, "fonts")
    if okm and fm and fm.load then font = fm.load{ love = love }.mid end
    if not font then
      local ok, f = pcall(love.graphics.newFont, 18)
      font = ok and f or love.graphics.getFont()
    end
  end
  love.graphics.setFont(font)
  love.graphics.setColor(1, 0.85, 0.85, 1)
  love.graphics.printf("RGDS 启动失败", 40, 40, W - 80, "left")
  love.graphics.setColor(1, 0.70, 0.70, 1)
  love.graphics.printf(tostring(load_err or "未知错误"), 40, 80, W - 80, "left")
  love.graphics.setColor(0.95, 0.95, 0.95, 1)
  love.graphics.printf(string.format(
    "应用名：%s\n\n日志：<程序目录>/logs/self.log\n\n点屏幕任意位置退出。",
    tostring(app_name)), 40, 200, W - 80, "left")
end

-- ---------------------------------------------------------------------------
-- 应用抛异常的统一出口 —— ★★ update / draw / 输入回调**同等待遇**（第二十八轮）
-- ---------------------------------------------------------------------------
--  以前 love.update 里是 `pcall(impl.update, dt)` —— 结果直接丢掉：
--  异常零痕迹（屏幕没有、日志没有），而 App:really_quit() 又排在
--  App:update 的最后一步，一旦前面的步骤抛异常就永远轮不到 ——
--  【退出】显示"正在退出…"却退不掉，用户只能长按电源键（实测 quit 0 次）。
--  现在三条路都走这里：记 dispatch.log + 落错误屏。
--  ★ 错误屏点一下就能退（见下面 FORWARD 里 impl == nil 那段）——
--    也就是说出错之后"退出"这条路永远通，这正是错误屏存在的意义。
local function fail(where, err)
  impl = nil
  load_err = string.format("应用 %s() 抛异常：%s", tostring(where), tostring(err))
  do
    local root = os.getenv("RGDS_TT_ROOT")
    local path = (root and (root .. "/logs/dispatch.log")) or "/tmp/rgds_dispatch.log"
    local f = io.open(path, "a")
    if f then
      f:write(string.format("%s %s() 抛异常：%s\n",
        os.date("%Y-%m-%d %H:%M:%S"), tostring(where), tostring(err)))
      f:close()
    end
  end
end

-- ---------------------------------------------------------------------------
-- LÖVE 回调：一律转发给当前应用；没有应用就走错误屏
-- ---------------------------------------------------------------------------
function love.load(args)
  app_name = pick_name(args)
  impl, load_err = try_load(app_name)

  -- 记一行日志：出错时这行是唯一的线索
  do
    local root = os.getenv("RGDS_TT_ROOT")
    local path = (root and (root .. "/logs/dispatch.log")) or "/tmp/rgds_dispatch.log"
    local f = io.open(path, "a")
    if f then
      f:write(string.format("%s app=%s ok=%s err=%s\n",
        os.date("%Y-%m-%d %H:%M:%S"), tostring(app_name),
        tostring(impl ~= nil), tostring(load_err)))
      f:close()
    end
  end

  if impl and impl.load then
    local ok, err = pcall(impl.load, args)
    if not ok then fail("load", err) end
  end
end

function love.update(dt)
  if impl and impl.update then
    local ok, err = pcall(impl.update, dt)
    -- ★★ 第二十八轮：这个 err 以前被丢掉（P0，见文件顶上 fail 的说明）
    if not ok then fail("update", err) end
  end
end

function love.draw()
  if impl and impl.draw then
    local ok, err = pcall(impl.draw)
    if not ok then fail("draw", err) end
  end
  if not impl then draw_error() end
end

local FORWARD = {
  "keypressed", "keyreleased",
  "joystickpressed", "joystickreleased", "joystickaxis", "joystickadded",
  "joystickremoved", "gamepadpressed", "gamepadreleased", "gamepadaxis",
  "mousepressed", "mousereleased", "touchpressed", "touchreleased",
}

for _, name in ipairs(FORWARD) do
  love[name] = function(...)
    if impl and impl[name] then
      local ok, err = pcall(impl[name], ...)
      if not ok then fail(name, err) end
    elseif not impl then
      -- 错误屏期间：点一下就退，别留一个关不掉的窗口
      if name == "mousepressed" or name == "touchpressed" then
        love.event.quit()
      end
    end
  end
end

function love.quit()
  if impl and impl.quit then pcall(impl.quit) end
end
