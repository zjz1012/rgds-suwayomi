--[[
  rgds_input.lua —— RGDS Plus 统一输入层（默认：纯触摸；物理按键可选）

  ============================================================================
  ★★ 当前策略：这个项目按【纯触摸】推进，物理按键通路**默认关闭**
  ============================================================================

  决定（知喵~，2026-09-20）：
      触摸已实测可用；按键的修法（自己读 evdev）**还没在实机验证过**。
      所以先把主链路跑通 —— 用触摸把应用做出来、测出来，按键随后再补。

  于是这里做成开关，默认关：
      RGDS_INPUT_KEYS 未设置 / =0   -> 纯触摸（**默认**）
      RGDS_INPUT_KEYS=1             -> 打开 evdev 物理按键通路

  ★ 为什么默认关，而不是"开着也无所谓"：
      开着一条未验证的通路会**污染诊断**。万一某个按键设备误报，
      界面会莫名关闭 —— 看起来像崩溃，实际是那条通路干的。
      纯触摸版本要保证"界面上发生的一切都可以用手指解释"。

  ★ 但**扫描**永远做（只读 /sys，不打开任何设备节点）：
      这是将来补按键时要用的数据，成本几乎为零，写进日志/屏幕比回头再测划算。

  ============================================================================
  为什么按键需要单独一条路（2026-09-20 实机结论，别"优化"掉）
  ============================================================================

  现象：早期几个验证程序（触摸链路验证 / 阅读器骨架）都有画面了，但**按键完全无效**，
        只能等它自己到时退出。触摸（早期验证程序里）却是好用的。

  ★ 根因（按重要性排序）：**跑在 weston-terminal 里面，收不到 Weston 的按键投递**

    Weston 只把按键事件投递给**持有键盘焦点的 surface**。我们这套是：
        weston-terminal（持有焦点）
          └── SHELL=agent 裸跑 → display_agent.sh → LÖVE(msgbox)
    LÖVE 窗口是**终端的子窗口**，焦点在终端身上，所以
    `love.keypressed` / `love.joystickpressed` **一次都不会触发**。

    Weston 日志本身就写着：
        associating input device event1 with output DSI-1
        has no enabled output associated (none named)

    为什么顶层 client 型 Port 没这个问题：
        它是作为 Weston 的**顶层 client** 直接起的，自己就持有焦点。
        —— 所以"照着顶层 Port 抄"抄不到东西，处境根本不同。

    为什么触摸却能用：
        rgds_evdev 是**自己读 /dev/input/event1**，完全绕开 Weston 的投递。
        ★ 结论：按键也必须走同一条路 —— 自己读 evdev。

  次要因素（也一并修了，避免将来接 USB 键盘时再踩）：

    2) LÖVE 把机身按键当**手柄**收
       本机输入设备（Probe 报告）里没有键盘：
           event0 rk805 pwrkey / event1 gt9xx-0 / event2 headset-keys
           event3 rk817 Headset / event4 adc-keys / event5 ANBERNIC-rk3568-keys
           event6 dierct-keys-polled
       ANBERNIC-rk3568-keys 与 dierct-keys-polled 是**手柄/gamepad**，
       SDL 归类成 joystick → 回调走 joystickpressed，永不触发 keypressed。
       → 所以 KEY_DISMISS / JOY_DISMISS 两套键位表都得挂。

    3) 触摸在 msgbox 里被 conf.lua 关掉了
           t.modules.touch = false    -- 原来的错
       → 兜底窗口没法用触摸关闭。已改成 true。

  ============================================================================
  本模块提供
  ============================================================================
    * M.attach(opts)              挂输入（默认 触摸；开 RGDS_INPUT_KEYS=1 才挂物理按键）
    * opts.onDismiss(why)         任意"关闭"动作触发时调用
    * opts.onDown(x, y, slot)     可选，**手指真正按下**时调用（下屏本地坐标）
    * opts.onMove(x, y, slot)     可选，手指按着移动时调用（每个事件批次一次）
    * opts.onUp(x, y, slot)       可选，手指抬起时调用（**收尾用**：拖动/长按靠它结束）
    * opts.onTap                  onDown 的旧名字，等价（保留兼容）
    * opts.enableKeys             true/false 显式指定；nil 时看 RGDS_INPUT_KEYS
    * M.update()                  每帧调用（读 evdev，必须调）
    * M.detach()                  释放
    * M.dismiss_hint()            返回给用户看的能力提示（按实际情况生成）
    * M.input_mode()              "touch" / "touch+keys"
    * M.keys_enabled()            物理按键通路开没开
    * M.key_device_count()        真正**打开**了几个按键设备（纯触摸时恒为 0）
    * M.key_scan_count()          **扫描**到几个可当按键设备的节点（诊断用，永远有值）
    * M.key_scan()                扫描结果明细 { {index=,name=,dev=}, ... }
    * M.hasJoystick()             本机是否真的存在手柄
    * M.tap_count()               收到几次**真正的按下**（拖动不会把它加上去）
    * M.move_count() / M.up_count()  收尾统计（诊断用）
    * M.finger_count()            当前有几根手指按着（随时可查，用于画调试十字）
    * M.touch_open()              evdev 触摸通路是否已打开（宿主做鼠标兜底前先问它）

  ----------------------------------------------------------------------------
  ★★ 为什么要区分 down / move / up（2026-09-20 修完 rgds_evdev 后才成立的）
  ----------------------------------------------------------------------------
  evdev Type-B 里**手指移动不换 TRACKING_ID**，所以 `rgds_evdev` 每一批
  SYN_REPORT 报出来的都还是"一只按着的手指"，只是 x/y 变了 —— 那一层
  只有 `phase="down"`，`phase="move"` 在那一层是伪概念。

  如果这里把每一批都当成一次"按下"，后果是：
      * 拖动一次会触发几十次 onDown/onTap  → 界面上按钮被连点、tap_count 虚高
      * 点到哪、点了多少次全部失控

  所以这一层用「slot + tracking id」配对：
      同 slot、同 id 再次出现  ->  move（同一根手指在动）
      新 slot，或 id 变了      ->  down（真正的新按下）
      phase == "up"            ->  up（收尾；id 是**抬起前**的那个）

  ★ 这一层**不做**"这是点击还是拖动"的判断 —— 要不要用位移阈值、阈值取多少，
    只有画按钮的人知道，属于 ui 层策略。

  ★ 但**这一层必须把 up 送出去**。正在拖动的手势收不到 up 会永远停在"拖拽中"
    （表现：一段滚动一直顶着，界面像卡住）。这正是 rgds_evdev 之前漏报 up
    时埋下的坑，上层要能靠 onUp 收尾。


  设计原则：
    * **不做假设**——能挂上的全挂上，哪种输入来了都能关。
    * **evdev 直读优先**，LÖVE 回调兜底：前者不依赖 Weston 焦点，最可靠。
    * 键位表覆盖 SDL 可能给出的所有名字（键盘 + 手柄两套命名）。
    * 摇杆必须带死区，否则一开机漂移就自动关闭。
    * attach 必须可重复调用（宿主每进一次界面挂一次），否则 done 残留。
]]

local M = {}

local ok_evdev, evdev = pcall(require, "rgds_evdev")

-- ---------------------------------------------------------------------------
-- ★ 输入模式开关（纯触摸 / 触摸+按键）
-- ---------------------------------------------------------------------------
local function env_truthy(v)
  if v == nil then return nil end
  v = tostring(v):lower()
  if v == "1" or v == "on" or v == "true" or v == "yes" then return true end
  if v == "0" or v == "off" or v == "false" or v == "no" or v == "" then return false end
  return nil
end

--- 物理按键通路的默认值：**未设置 = 关**（纯触摸）
local function keys_default()
  local v = env_truthy(os.getenv("RGDS_INPUT_KEYS"))
  if v == nil then return false end
  return v
end

-- ---------------------------------------------------------------------------
-- "关闭"键位表
-- ---------------------------------------------------------------------------
-- 键盘名字（SDL keycode 名，小写）
local KEY_DISMISS = {
  escape   = true,
  ["return"] = true,   -- ★ return 是保留字，必须用 ["return"] 形式
  kpenter  = true,
  space    = true,
  backspace = true,
  tab      = true,
  -- 掌机常见的"确认/取消"物理键
  f1       = true,
  f12      = true,
  ac_back  = true,
}

-- 手柄按键名字（SDL 会同时以 joystickpressed 与 gamepadpressed 两种回调出现，
-- 两套命名不一样，所以两张表都放）
local JOY_DISMISS = {
  -- joystick 版命名
  a = true, b = true, x = true, y = true,
  start = true, back = true, guide = true,
  leftshoulder = true, rightshoulder = true,
  -- gamepad 版命名（SDL_GameControllerButton）
  dpdown = true, dpup = true, dpleft = true, dpright = true,
  leftstick = true, rightstick = true,
  a_button = true, b_button = true,
}

-- 轴触发的死区（掌机摇杆容易漂移，必须给死区，否则一开机就自动关闭）
local AXIS_DEADZONE = 0.6

-- ---------------------------------------------------------------------------
-- 内部状态
-- ---------------------------------------------------------------------------
local state = {
  attached  = false,
  onDismiss = nil,
  onTap     = nil,
  onDown    = nil,      -- ★ onTap 的新名字（语义更准：按下 ≠ 点击）
  onMove    = nil,      -- 手指按着移动
  onUp      = nil,      -- 手指抬起（收尾）
  dev       = nil,      -- evdev 触摸设备
  key_devs  = {},       -- ★ evdev 物理按键设备（绕过 Weston）；纯触摸模式下为空
  key_scan  = {},       -- ★ 扫描到的候选按键节点（只读 /sys，永远有）
  key_scan_err = nil,   -- 扫描失败原因
  keys_enabled = false, -- ★ 物理按键通路是否开启
  joystick  = false,    -- 是否真的发现了手柄
  done      = false,    -- 防重入：dismiss 只触发一次
  diag      = nil,      -- 诊断回调 function(line)
  logfile   = nil,
  taps      = 0,        -- ★ 只数**真正的按下**（拖动不算）
  moves     = 0,
  ups       = 0,
  keys      = 0,        -- 从 evdev 直接读到的按次数
  fingers   = {},       -- ★ slot -> { id=, x=, y= }  当前按着的手指
  tap_is_dismiss = true, -- ★ 点击是否等于"关闭"（应用型宿主设 false）
}

local function diag(msg)
  if state.diag then state.diag(msg) end
  if state.logfile then
    local f = io.open(state.logfile, "a")
    if f then f:write(os.date("%H:%M:%S ") .. msg .. "\n"); f:close() end
  end
end

local function fire_dismiss(why)
  if state.done then return end
  state.done = true
  diag("dismiss 触发：" .. why)
  if state.onDismiss then state.onDismiss(why) end
end

-- ---------------------------------------------------------------------------
-- ★ 安全调用（必须定义在使用者之前 —— Lua 的 local 是词法作用域的）
-- ---------------------------------------------------------------------------
--  ★ 这一层不能省。rgds_evdev 可能是旧版本 / 被裁剪过 / 被测试 stub 掉，
--    直接 `evdev.list_key_devices()` 会在 attach 里**抛异常** ——
--    结果是连触摸和 LÖVE 回调都一起失效，比"按键不能用"更糟。
--    所以每个跨模块调用都先确认函数存在。
local function safe_call(fn_name, ...)
  if not ok_evdev or not evdev then
    return nil, "rgds_evdev 不可用（" .. tostring(evdev) .. "）"
  end
  local fn = evdev[fn_name]
  if type(fn) ~= "function" then
    return nil, "rgds_evdev 没有 " .. fn_name .. "()（版本不匹配？）"
  end
  local a, b = fn(...)
  return a, b
end

-- ---------------------------------------------------------------------------
-- 触摸（自读 evdev）
-- ---------------------------------------------------------------------------
local function open_touch()
  local dev, err = safe_call("open", { name = "gt9xx-0" })
  if not dev then
    diag("触摸：打开失败 " .. tostring(err))
    return nil
  end
  if type(dev.axis_ranges) ~= "function" then
    diag("触摸：设备对象没有 axis_ranges()（rgds_evdev 版本不匹配？）")
    return dev
  end
  local ax = dev:axis_ranges()
  diag(string.format("触摸：已打开 %s  X %d..%d(%s)  Y %d..%d(%s)",
    dev.path, ax.x.min, ax.x.max, ax.x_ok and "实读" or "兜底",
    ax.y.min, ax.y.max, ax.y_ok and "实读" or "兜底"))
  return dev
end

-- ---------------------------------------------------------------------------
-- ★ 物理按键（自己读 evdev，绕过 Weston 投递）
-- ---------------------------------------------------------------------------
-- 为什么不能只靠 love.keypressed / love.joystickpressed：
--   msgbox 跑在 weston-terminal **里面**，Weston 只把按键投递给持有键盘焦点的
--   surface —— 焦点在 weston-terminal，不在里面的 LÖVE 窗口。
--   （顶层 client 型 Port 没这个问题：它持有焦点，输入不用绕 Weston。）
--   触摸一直能用，正是因为它是自己读 evdev 的。按键照抄这条路。

local function open_keys()
  local list, lerr = safe_call("list_key_devices")
  if not list then
    diag("按键：无法枚举按键设备 —— " .. tostring(lerr))
    return {}
  end
  local out = {}
  for _, d in ipairs(list) do
    local kd, err = safe_call("open_raw", d.dev, d.name)
    if kd then
      out[#out + 1] = kd
      diag(string.format("按键：已打开 %s（%s）", d.dev, d.name))
    else
      diag(string.format("按键：打开失败 %s（%s）%s", d.dev, d.name,
           tostring(err)))
    end
  end
  if #out == 0 then
    diag("按键：没有找到可读的物理按键设备")
  end
  return out
end

local function close_keys()
  for _, kd in ipairs(state.key_devs) do
    pcall(function() kd:close() end)
  end
  state.key_devs = {}
end

-- ---------------------------------------------------------------------------
-- ★ 触摸手势状态：把 evdev 的"一串 down"还原成 down / move / up
-- ---------------------------------------------------------------------------
-- 详细理由见文件头那段注释，这里只留一句最要紧的：
--   不区分 move 的后果是"拖动一次 = 连点几十次"，按钮会乱触发。
-- 配对规则：同 slot 同 id 再出现 = move；新 slot / id 变了 = down；
--           phase=="up" = up（id 是抬起前的那个，可用来配对手势起止）。
local function dispatch_touch(committed)
  local fingers = state.fingers
  for _, c in ipairs(committed) do
    if c.phase == "up" then
      fingers[c.slot] = nil
      state.ups = state.ups + 1
      diag(string.format("触摸 up   slot%d (%d,%d) id=%s",
           c.slot, math.floor(c.x), math.floor(c.y), tostring(c.id)))
      if state.onUp then state.onUp(c.x, c.y, c.slot) end

    else
      local prev = fingers[c.slot]
      if prev and prev.id == c.id then
        -- 同一根手指还在按 -> 这是移动，**不是**新的按下
        prev.x, prev.y = c.x, c.y
        state.moves = state.moves + 1
        -- ★ move 不写 diag：一次拖动会有几十上百个批次，
        --   全记下来会把日志和屏幕冲掉，真正有用的信息反而看不到。
        if state.onMove then state.onMove(c.x, c.y, c.slot) end
      else
        -- 新按下：slot 之前没有手指，或者 id 变了（上一根手指没发 up 就消失了）
        fingers[c.slot] = { id = c.id, x = c.x, y = c.y }
        state.taps = state.taps + 1
        diag(string.format("触摸 down slot%d (%d,%d) id=%s",
             c.slot, math.floor(c.x), math.floor(c.y), tostring(c.id)))
        local cb = state.onDown or state.onTap
        if cb then cb(c.x, c.y, c.slot) end
        -- 触摸按下 = 关闭（默认行为）。
        -- ★ 但"真正的应用"里，按下是要**点按钮**的，不该一律关闭 ——
        --   那种宿主把 tapIsDismiss 设成 false，自己在 onDown 里决定。
        if state.tap_is_dismiss then
          fire_dismiss(string.format("触摸(%d,%d)",
                       math.floor(c.x), math.floor(c.y)))
        end
      end
    end
  end
end

-- ---------------------------------------------------------------------------
-- 对外 API
-- ---------------------------------------------------------------------------

--- 本机有没有手柄（用于生成提示文字）
function M.hasJoystick()
  return state.joystick
end

--- 物理按键通路开没开
function M.keys_enabled()
  return state.keys_enabled
end

--- 当前输入模式，写日志/画屏幕用
function M.input_mode()
  return state.keys_enabled and "touch+keys" or "touch"
end

--- 生成一句给用户看的操作提示
--  ★ 提示必须**诚实**：纯触摸模式下不写"机身任意键"，
--    否则用户按不动会以为是自己手的问题，而不是这条路本来就没开。
function M.dismiss_hint()
  local parts = {}
  if state.keys_enabled then
    if #state.key_devs > 0 then parts[#parts + 1] = "机身任意键" end
    if state.joystick then parts[#parts + 1] = "手柄任意键" end
    parts[#parts + 1] = "ESC/回车"
  end
  parts[#parts + 1] = "屏幕点击"
  return "关闭：" .. table.concat(parts, " / ")
end

--- 真正打开了几个物理按键设备（纯触摸模式下恒为 0 —— 这是对的，不是故障）
function M.key_device_count()
  return #state.key_devs
end

--- evdev 那条触摸通路是不是真的开着了。
--  ★ 这个方法存在的唯一理由是**防重复处理**：
--    SDL 在有些配置下会把触摸面板的事件同时报成鼠标事件
--    （love.mousepressed / love.touchpressed）。如果宿主在那边也接了一手兜底，
--    同一次触摸就会被处理两遍 —— 列表翻两屏、按钮连触发、页面连翻两页，
--    而且看起来"像是触摸驱动在抖"。
--    所以兜底那条路必须先问一句：evdev 已经在收了吗？是的话就装死。
function M.touch_open()
  return state.dev ~= nil
end

--- 扫描到几个"可以当按键设备打开"的节点（诊断用，纯触摸模式下依然有值）
function M.key_scan_count()
  return #state.key_scan
end

--- 扫描结果明细
function M.key_scan()
  return state.key_scan
end

function M.key_scan_error()
  return state.key_scan_err
end

--- 挂载输入
--  @param opts table {
--      onDismiss = function(why)   -- 必填，关闭时调用
--      onDown    = function(x, y, slot) -- 可选，**手指真正按下**（下屏本地坐标）
--      onMove    = function(x, y, slot) -- 可选，手指按着移动（每批一次）
--      onUp      = function(x, y, slot) -- 可选，手指抬起（收尾）
--      onTap     = function(x, y, slot) -- 可选，onDown 的旧名字（等价）
--      diag      = function(line)  -- 可选，诊断
--      logfile   = "/path"         -- 可选，诊断落盘
--      tapIsDismiss = false        -- 可选，应用型宿主务必设 false（默认 true）
--      enableTouch = true          -- 默认 true
--      enableKeys  = nil           -- ★ nil 时看 RGDS_INPUT_KEYS（默认关 = 纯触摸）
--      enableJoystickProbe = true  -- 默认 true，决定提示里写不写"手柄"
--  }
function M.attach(opts)
  opts = opts or {}
  -- ★ attach 可重复调用（宿主可能每次进界面都挂一次）——必须重置，
  --   否则 done 标志留在上一轮，新的 attach 后再按键永远不触发。
  --   ★ fingers 也一起清：上一轮的"按着的手指"是幽灵，留着会让新的
  --     down 被误判成 move（新手指的 id 恰好不同倒是能救回来，
  --     但同一个 id 被内核复用时就真出问题了）。
  if state.dev then
    pcall(function() state.dev:close() end)
    state.dev = nil
  end
  close_keys()
  state.attached  = true
  state.done      = false
  state.taps      = 0
  state.moves     = 0
  state.ups       = 0
  state.keys      = 0
  state.fingers   = {}
  state.joystick  = false
  state.onDismiss = opts.onDismiss
  state.onTap     = opts.onTap
  state.onDown    = opts.onDown or opts.onTap
  state.onMove    = opts.onMove
  state.onUp      = opts.onUp
  state.diag      = opts.diag
  state.logfile   = opts.logfile
  state.tap_is_dismiss = (opts.tapIsDismiss ~= false)

  -- 触摸
  if opts.enableTouch ~= false then
    state.dev = open_touch()
  end

  -- ★ 先做一次**只读扫描**（无论按键通路开不开）。
  --   扫描只读 /sys 的 capabilities，不打开 /dev 节点 —— 零副作用，
  --   但它是"将来补按键"和"现在判断权限是否到位"的唯一依据。
  local scan, serr = safe_call("list_key_devices")
  state.key_scan     = scan or {}
  state.key_scan_err = serr
  if serr then
    diag("按键扫描：失败 —— " .. tostring(serr))
  else
    diag(string.format("按键扫描：%d 个候选节点", #state.key_scan))
    for _, d in ipairs(state.key_scan) do
      diag(string.format("  候选 %s = %s", d.dev, d.name))
    end
  end

  -- ★ 物理按键通路：默认关（纯触摸），要开就 RGDS_INPUT_KEYS=1
  local want_keys
  if opts.enableKeys == nil then
    want_keys = keys_default()
  else
    want_keys = opts.enableKeys and true or false
  end
  state.keys_enabled = want_keys

  if want_keys then
    state.key_devs = open_keys()
  else
    state.key_devs = {}
    diag(string.format(
      "按键通路：关闭（纯触摸模式；已扫描到 %d 个候选，未打开）",
      #state.key_scan))
    diag("  要启用：export RGDS_INPUT_KEYS=1")
  end

  -- 扫一遍手柄：这决定提示里要不要写"手柄任意键"
  --  ★ 用 _G.love（而非局部 love），这样没有 love 的纯 Lua 环境也能跑，
  --    不会因为 nil 索引炸掉。
  local L = rawget(_G, "love")
  if opts.enableJoystickProbe == false then
    state.joystick = true   -- 不探测时按"最宽"提示，宁多勿少
  elseif L and L.joystick and L.joystick.getJoysticks then
    local ok, list = pcall(L.joystick.getJoysticks)
    if ok and list and #list > 0 then
      state.joystick = true
      diag("手柄：发现 " .. tostring(#list) .. " 个")
      for i, j in ipairs(list) do
        local okn, nm = pcall(function() return j:getName() end)
        diag(string.format("  手柄[%d] %s", i, okn and tostring(nm) or "?"))
      end
    else
      diag("手柄：未发现（本机可能没有手柄类设备）")
    end
  else
    diag("手柄：love.joystick 模块不可用")
  end

  return true
end

--- 每帧调用：读触摸 + 物理按键
function M.update()
  -- ★ 物理按键：自己读 evdev。这是"按任意键关闭"最可靠的一条路。
  for _, kd in ipairs(state.key_devs) do
    if type(kd.poll_key) == "function" then
      -- pcall 包住：某个设备节点被拔掉/权限变化时 read 会返回错误，
      -- 不能让一个坏设备把整个 update 打断（那样连触摸都不响应了）。
      pcall(function()
        kd:poll_key(function(code)
          state.keys = state.keys + 1
          local nm = (ok_evdev and evdev and evdev.key_name
                      and type(evdev.key_name) == "function")
                     and evdev.key_name(code) or tostring(code)
          diag(string.format("按键 down code=%d(%s) @%s", code, nm, kd.name))
          fire_dismiss(string.format("机身按键 %s", nm))
        end)
      end)
    end
  end

  -- ★ 触摸：交给 dispatch_touch 还原成 down / move / up。
  --   注意 evdev 那层的 phase 只有 down/up（移动也报 down），
  --   "这是移动还是新按下"是在 dispatch_touch 里用 slot+id 配出来的。
  local dev = state.dev
  if not dev or type(dev.poll) ~= "function" then return end

  pcall(function()
    dev:poll(function(committed)
      dispatch_touch(committed)
    end)
  end)
end

-- ---------------------------------------------------------------------------
-- 释放资源
-- ---------------------------------------------------------------------------
function M.detach()
  if state.dev then
    pcall(function() state.dev:close() end)
    state.dev = nil
    diag("触摸：已释放")
  end
  close_keys()
  -- ★ 幽灵手指必须清掉：设备关了之后不会再有 up 到来，
  --   留着会让下次 attach 的第一个 down 被误判成 move。
  state.fingers  = {}
  state.attached = false
end

function M.reset()
  state.done = false
end

--- 收到几次**真正的按下**（拖动不会把它加上去）
function M.tap_count()
  return state.taps
end

--- 收到几次"按着移动"的事件批次（诊断/画滚动条用）
function M.move_count()
  return state.moves
end

--- 收到几次抬起（收尾是否正常，看它和 tap_count 对不对得上）
function M.up_count()
  return state.ups
end

--- 当前有几根手指按着。随时可查（界面画调试十字用）。
function M.finger_count()
  local n = 0
  for _ in pairs(state.fingers) do n = n + 1 end
  return n
end

--- 从 evdev 直接读到的按次数（不含 LÖVE 回调那条路）
function M.key_count()
  return state.keys
end

-- ---------------------------------------------------------------------------
-- LÖVE 回调（由宿主 love.keypressed / love.joystickpressed 等转发）
-- ---------------------------------------------------------------------------

--- 键盘按下
function M.keypressed(key)
  if not key then return false end
  local k = tostring(key):lower()
  diag("keypressed: " .. k)
  if KEY_DISMISS[k] then
    fire_dismiss("键盘 " .. k)
    return true
  end
  return false
end

--- 手柄按键（joystick 版）
function M.joystickpressed(_, button)
  local b = tostring(button):lower()
  diag("joystickpressed: " .. b)
  fire_dismiss("手柄按键 " .. b)
  return true
end

--- 手柄按键（gamepad 版，SDL 两套回调都会来）
function M.gamepadpressed(_, button)
  local b = tostring(button):lower()
  diag("gamepadpressed: " .. b)
  fire_dismiss("手柄按键 " .. b)
  return true
end

--- 手柄轴（摇杆/十字键）。必须带死区，否则漂移会一开机就关闭。
function M.joystickaxis(_, axis, value)
  if not value then return false end
  if math.abs(value) >= AXIS_DEADZONE then
    fire_dismiss(string.format("手柄轴 %s=%.2f", tostring(axis), value))
    return true
  end
  return false
end

function M.gamepadaxis(_, axis, value)
  return M.joystickaxis(_, axis, value)
end

--- 手柄插拔（热插拔时更新 hasJoystick，提示文字才准确）
function M.joystickadded()
  state.joystick = true
  diag("手柄：已连接")
end

function M.joystickremoved()
  local L = rawget(_G, "love")
  if L and L.joystick and L.joystick.getJoysticks then
    local ok, list = pcall(L.joystick.getJoysticks)
    state.joystick = ok and list and #list > 0
  end
  diag("手柄：已断开（剩余 " .. tostring(state.joystick) .. "）")
end

return M
