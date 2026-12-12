--[[
  rgds_evdev.lua —— RGDS Plus 输入设备发现 + evdev 解码

  设计依据：本机 RGDS Plus 的移植手册（已实机取证）
  关键约束（不要"优化"掉）：
    1. 按 device/name == "gt9xx-0" 发现节点，扫 event0..31，绝不写死 event1
    2. aarch64 上 struct input_event 为 24 字节；换 ABI 必须重新确认
    3. 物理 evdev 上报的已是【下屏本地坐标】，不要减 1024
    4. 轴范围用 ioctl(EVIOCGABS) 实读，不硬编码 1024/768
    5. SYN_REPORT 才提交完整报告；SYN_DROPPED 必须取消 + 重同步
    6. 只在聚焦时持 EVIOCGRAB，失焦/退出释放，不全程霸占系统输入

  本模块提供两类能力：
    A. 触摸（Type-B 多点解码 -> 下屏本地坐标）
       M.open{ name = "gt9xx-0" } / Device:poll(cb) / Device:axis_ranges()
    B. ★ 通用按键 / 手柄（原样读 EV_KEY，绕过 Weston 投递）
       M.list_key_devices() / M.open_raw(path) / RawDev:poll_key(cb)
       —— 为什么需要 B，见文件中部那段长注释（weston-terminal 焦点问题）。

  本模块只负责"设备 -> 事件流"，不含手势/键位语义。
]]

local ffi = require("ffi")
local bit = require("bit")

ffi.cdef[[
  struct input_event {
    long  tv_sec;
    long  tv_usec;
    unsigned short type;
    unsigned short code;
    int   value;
  };

  int open(const char *pathname, int flags);
  int close(int fd);
  int ioctl(int fd, unsigned long request, ...);
  long read(int fd, void *buf, unsigned long count);
  int ioctl_abs(int fd, unsigned long request, void *arg);
]]

local C = ffi.C

-- fcntl 常量（Linux aarch64 / x86_64 通用）
local O_RDONLY    = 0
local O_NONBLOCK  = 0x800

-- evdev 常量
local EV_SYN = 0x00
local EV_KEY = 0x01
local EV_ABS = 0x03

-- EV_KEY 的 value
local KEY_RELEASE, KEY_PRESS = 0, 1

local SYN_REPORT  = 0
local SYN_DROPPED = 3

local ABS_MT_SLOT        = 0x2f  -- 47
local ABS_MT_POSITION_X  = 0x35  -- 53
local ABS_MT_POSITION_Y  = 0x36  -- 54
local ABS_MT_TRACKING_ID = 0x39  -- 57

-- _IOC(dir,type,nr,size) = (dir<<30) | (size<<16) | (type<<8) | nr
--   _IOC_NRSHIFT=0  _IOC_TYPESHIFT=8  _IOC_SIZESHIFT=16  _IOC_DIRSHIFT=30
--   _IOC_READ=2
-- EVIOCGABS(abs) = _IOR('E', 0x40 + abs, struct input_absinfo)
--   ★ 内核的 nr 是 0x40 + abs，不是 abs 本身。漏掉 0x40 会让 ioctl 落到
--     一个不存在的命令号上，内核返回 -EINVAL/-ENOTTY，读到的 min/max 全是 0。
local IOC_READ       = 2
local IOC_TYPE_EVDEV = 0x45      -- 'E'
local ABSINFO_SIZE   = 24        -- struct input_absinfo = 6 * int32
local EVIOCGABS_NR_BASE = 0x40

local function IOC(dir, type_, nr, size)
  return bit.bor(
    bit.lshift(dir, 30),
    bit.lshift(size, 16),
    bit.lshift(type_, 8),
    nr
  )
end

local function EVIOCGABS(abs)
  return IOC(IOC_READ, IOC_TYPE_EVDEV, EVIOCGABS_NR_BASE + abs, ABSINFO_SIZE)
end

-- EVIOCGRAB = _IOW('E', 0x90, int)  → size 字段是 int 的 4，不是 0
local EVIOCGRAB = IOC(1, IOC_TYPE_EVDEV, 0x90, 4)

local EV_SYN_CONST = EV_SYN

local M = {}

-- ---------------------------------------------------------------------------
-- 路径根（可覆盖，别硬编码）
-- ---------------------------------------------------------------------------
-- 默认就是真机的 /sys 和 /dev/input。留出环境变量覆盖是为了：
--   * 在本机（Windows）用一份快照跑测试，否则这个模块完全无法离线验证；
--   * 让 Probe 能对着导出的 sysfs 快照复核设备发现逻辑。
-- 设备上不设这两个变量，行为与硬编码一致。
local SYSFS  = os.getenv("RGDS_SYSFS")  or "/sys/class/input"
local DEVFS  = os.getenv("RGDS_DEVFS")  or "/dev/input"

local function ev_sys(index)
  return string.format("%s/event%d", SYSFS, index)
end

local function ev_dev(index)
  return string.format("%s/event%d", DEVFS, index)
end

-- ---------------------------------------------------------------------------
-- 设备发现
-- ---------------------------------------------------------------------------

--- 读取某 event 节点的设备名
local function read_event_name(path)
  local f = io.open(path .. "/device/name", "r")
  if not f then return nil end
  local name = f:read("*a")
  f:close()
  if not name then return nil end
  return (name:gsub("%s+$", ""))
end

--- 扫描 event0..31，按名字查找设备
--  返回：事件路径, 设备名；失败返回 nil, nil
function M.find_by_name(target, max_index)
  max_index = max_index or 31
  for i = 0, max_index do
    local name = read_event_name(ev_sys(i))
    if name == target then
      return ev_dev(i), name
    end
  end
  return nil, nil
end

--- 列出所有输入设备（调试用）
function M.list_devices(max_index)
  max_index = max_index or 31
  local out = {}
  for i = 0, max_index do
    local name = read_event_name(ev_sys(i))
    if name then
      out[#out + 1] = { index = i, name = name, dev = ev_dev(i) }
    end
  end
  return out
end

-- ---------------------------------------------------------------------------
-- ★ 通用事件设备（按键 / 手柄）—— 绕过 Weston 直接读物理设备
-- ---------------------------------------------------------------------------
-- 为什么必须自己读（2026-09-20 实机结论，别"优化"掉）：
--
--   msgbox 跑在 `weston-terminal` **里面**。Weston 只把按键投递给**有键盘焦点
--   的 surface**，而焦点在 weston-terminal 自己身上，不是里面的 LÖVE 窗口；
--   Weston 日志本身也写着
--       associating input device event1 with output DSI-1
--       has no enabled output associated (none named)
--   → love.keypressed / love.joystickpressed **永远不会触发**。
--
--   触摸之所以一直能用，正是因为 rgds_evdev 是**自己读 /dev/input/event1**，
--   完全绕开了 Weston 的投递。按键必须用同样的办法。
--
--   （Weston 顶层 client 型的 Port 不需要这么做 —— 它作为顶层 client 起，
--     自己就持有焦点。我们是终端的子窗口，拿不到。）
-- ---------------------------------------------------------------------------

-- 不打开的节点：打开它们会出问题，而不是解决问题
local EVDEV_SKIP = {
  ["gt9xx-0"]                = true,  -- 触摸屏，已由触摸通路单独处理
  ["rk805 pwrkey"]           = true,  -- ★ 电源键：按下去系统就关机/息屏了
  ["rockchip-rk817 Headset"] = true,  -- 耳机插孔检测
  ["headset-keys"]           = true,  -- 同上
}

-- ★ 即使设备打开了，这些键码也绝不能当成"关闭窗口"
local KEYCODE_BLOCK = {
  [116] = true,   -- KEY_POWER
  [142] = true,   -- KEY_SLEEP
  [143] = true,   -- KEY_WAKEUP
}

--- 读 capabilities/key 位图，判断该设备有没有按键能力
--  格式是逗号分隔的十六进制大数，例如 "120013,0,0,0,..."
--  只要有任何一位非 0，就认为它会上报按键。
local function has_key_caps(ev_path)
  local f = io.open(ev_path .. "/device/capabilities/key", "r")
  if not f then return false end
  local s = f:read("*a") or ""
  f:close()
  for tok in s:gmatch("[^,%s]+") do
    if tok:match("[1-9a-fA-F]") then return true end
  end
  return false
end

--- 扫描所有"有按键能力"的物理输入设备
--  返回 { { index=, name=, dev= }, ... }
function M.list_key_devices(max_index)
  max_index = max_index or 31
  local out = {}
  for i = 0, max_index do
    local sys = ev_sys(i)
    local name = read_event_name(sys)
    if name and not EVDEV_SKIP[name] and has_key_caps(sys) then
      out[#out + 1] = { index = i, name = name, dev = ev_dev(i) }
    end
  end
  return out
end

-- ---------------------------------------------------------------------------
-- 原始事件设备（不做触摸语义解析，只原样吐 {type, code, value}）
-- ---------------------------------------------------------------------------

local RawDev = {}
RawDev.__index = RawDev

--- 打开一个原始事件设备
--   返回设备对象；失败返回 nil, 原因
function M.open_raw(path, name, exclude_codes)
  local fd = C.open(path, bit.bor(O_RDONLY, O_NONBLOCK))
  if fd < 0 then
    return nil, string.format("打开失败：%s", path)
  end
  local self = setmetatable({}, RawDev)
  self.fd            = fd
  self.path          = path
  self.name          = name or path
  self.closed        = false
  self.ev_size       = ffi.sizeof("struct input_event")
  self.read_buf      = ffi.new("struct input_event[64]")
  self.exclude_codes = exclude_codes or KEYCODE_BLOCK
  self.read_total    = 0
  return self
end

--- 读一轮原始事件
--  @param cb function(type, code, value)  每个事件一次
--  @return 本次读到的条数
function RawDev:poll(cb)
  local n = tonumber(C.read(self.fd, self.read_buf, self.ev_size * 64))
  if not n or n <= 0 then return 0 end
  local count = math.floor(n / self.ev_size)
  self.read_total = self.read_total + count
  for i = 0, count - 1 do
    local e = self.read_buf[i]
    if cb then cb(e.type, e.code, e.value) end
  end
  return count
end

function RawDev:close()
  if self.closed then return end
  C.close(self.fd)
  self.closed = true
end

--- 读一轮，但**只上报按键按下**（EV_KEY / value==1）且**过滤掉危险键**
--  这是给"按任意键关闭窗口"用的：不关心具体是哪个键，所以不做键码映射。
--  @param cb function(code)  每次有效按下调用一次
--  @return 本次上报的按下次数
function RawDev:poll_key(cb)
  local hits = 0
  self:poll(function(t, code, value)
    if t ~= EV_KEY then return end
    if value ~= KEY_PRESS then return end         -- 忽略 release(0) / repeat(2)
    if self.exclude_codes[code] then return end   -- 电源键等不上报
    hits = hits + 1
    if cb then cb(code) end
  end)
  return hits
end

-- 键码 -> 可读名字（只覆盖掌机常见键，其余显示数字，够诊断用）
local KEY_NAMES = {
  [1]   = "ESC",
  [28]  = "ENTER",
  [57]  = "SPACE",
  [103] = "UP",
  [105] = "LEFT",
  [106] = "RIGHT",
  [108] = "DOWN",
  [304] = "BTN_A", [305] = "BTN_B", [307] = "BTN_X", [308] = "BTN_Y",
  [310] = "BTN_TL", [311] = "BTN_TR",
  [314] = "BTN_SELECT", [315] = "BTN_START", [316] = "BTN_MODE",
}

--- 键码转可读名字
function M.key_name(code)
  return KEY_NAMES[code] or ("KEY_" .. tostring(code))
end

-- ---------------------------------------------------------------------------
-- 轴范围
-- ---------------------------------------------------------------------------

--- 用 ioctl(EVIOCGABS) 读取某轴的真实 min/max
local function query_abs(fd, axis)
  -- struct input_absinfo 前三个字段是 int: value, min, max
  local buf = ffi.new("int[6]")
  local req = EVIOCGABS(axis)
  local rc = C.ioctl(fd, req, buf)
  if rc < 0 then return nil end
  return { value = buf[0], min = buf[1], max = buf[2] }
end

-- ---------------------------------------------------------------------------
-- 设备对象
-- ---------------------------------------------------------------------------

local Device = {}
Device.__index = Device

--- 打开触摸设备
--  @param opts table { name = "gt9xx-0", grab = false }
function M.open(opts)
  opts = opts or {}
  local target = opts.name or "gt9xx-0"

  local path, name = M.find_by_name(target)
  if not path then
    return nil, string.format("未找到设备：%s（扫描 event0..31）", target)
  end

  local fd = C.open(path, bit.bor(O_RDONLY, O_NONBLOCK))
  if fd < 0 then
    return nil, string.format("打开失败：%s（检查权限）", path)
  end

  local self = setmetatable({}, Device)
  self.fd      = fd
  self.path    = path
  self.name    = name
  self.grabbed = false
  self.closed  = false

  -- 读轴范围；失败则退回设备树报告的已知值
  local ax = query_abs(fd, ABS_MT_POSITION_X)
  local ay = query_abs(fd, ABS_MT_POSITION_Y)
  self.range_x = ax or { min = 0, max = 1024 }
  self.range_y = ay or { min = 0, max = 768 }
  -- 记录 ioctl 是否真的成功（用于上屏诊断，别把兜底值当成真值）
  self.range_x_ok = (ax ~= nil and (ax.max or 0) > (ax.min or 0))
  self.range_y_ok = (ay ~= nil and (ay.max or 0) > (ay.min or 0))

  -- Type-B 状态机
  self.cur_slot  = 0
  self.slots     = {}   -- slot -> { id, x, y, down }
  self.pending   = {}   -- 本批未提交的轴更新
  self.need_resync = false

  self.read_buf = ffi.new("struct input_event[64]")
  self.ev_size  = ffi.sizeof("struct input_event")

  return self
end

--- 读取所有轴范围（供调用方诊断/上屏）
function Device:axis_ranges()
  return { x = self.range_x, y = self.range_y,
           x_ok = self.range_x_ok, y_ok = self.range_y_ok }
end

--- 抓取设备（仅聚焦时调用）。成功返回 true
function Device:grab()
  if self.grabbed then return true end
  local rc = C.ioctl(self.fd, EVIOCGRAB, ffi.cast("void*", 1))
  if rc == 0 then
    self.grabbed = true
    return true
  end
  return false
end

--- 释放抓取
function Device:ungrab()
  if not self.grabbed then return end
  C.ioctl(self.fd, EVIOCGRAB, ffi.cast("void*", 0))
  self.grabbed = false
end

--- 丢弃所有未提交状态（丢事件/失焦时用）
--  ★ 返回"被强行抬起"的手指列表（{slot, id, x, y}）。
--    调用方**必须**把返回的每一条都当成 up 报给上层：
--    正在拖动的手势如果收不到 up，会永远停在"拖拽中"
--    （表现：一段滚动一直顶着、界面像卡住）。原来这里什么都不返回，
--    于是 SYN_DROPPED 之后上层就永远等不到手指抬起。
function Device:cancel_all()
  local lifted = {}
  for slot, s in pairs(self.slots) do
    if s.down then
      lifted[#lifted + 1] = { slot = slot, id = s.id, x = s.x, y = s.y }
      s.down = false
      s.id = -1
    end
  end
  self.pending = {}
  return lifted
end

--- 归一化到 0..max_out
--  ★ 退化处理：若 ioctl 没拿到有效范围（hi <= lo），不能直接返回 0 ——
--    那会让整条轴恒为 0（曾经的实际故障：X 轴范围 0..0 → 怎么点都在最左侧）。
--    此时按「下屏宽高」的常识上限做兜底，并把结果裁剪到 0..max_out。
local function normalize(raw, rng, max_out)
  local lo, hi = rng.min or 0, rng.max or 0
  if hi <= lo then
    -- 兜底：认为 raw 已是设备原始像素坐标，直接裁剪
    if raw < 0 then return 0 end
    if raw > max_out then return max_out end
    return raw
  end
  local v = (raw - lo) * max_out / (hi - lo)
  if v < 0 then v = 0 end
  if v > max_out then v = max_out end
  return v
end

-- ---------------------------------------------------------------------------
-- 读取与解码
-- ---------------------------------------------------------------------------

--- 读一轮可用事件
--  @param on_commit function(events) —— 每个 SYN_REPORT 触发一次，
--         events 为已完成的手势快照数组：
--         { { slot=0, id=.., x=.., y=.., phase="down"|"up" } }
--  @return 本次读取的事件条数
--
--  ★★★ phase 只有 "down" 和 "up" 两种，**没有 "move"**。
--      这是 evdev Type-B 的本来面目：手指移动时 TRACKING_ID 不变，
--      所以每一批 SYN_REPORT 报出来的都还是"一只按着的手指"，只是 x/y 变了。
--      → "这是拖动还是点击"是**上层**的判断（比较前后两批的坐标），
--        这一层不该替它做，因为阈值之类的策略只在上层知道。
--
--  ★★ 抬起（TRACKING_ID = -1）必须**单独报一条 up**。这里原来漏了：
--      抬起时 s.id = -1 且 s.down = false，而快照的条件原来写的是
--          `if s.id ~= -1 or s.down`
--      —— 两个都为假，那个 slot 被**静默跳过**，于是整个程序
--      **从来没有收到过一次 up**。
--      为什么一直没暴露：上层只用到 down（点一下 = 关窗口/点按钮），
--      凡是需要收尾的手势（拖动滚动、长按、惯性滑动）都会永远收不了尾。
--
--  ★ events 按 slot 排序输出（原来是 pairs 的随机顺序）。
--      多指同时操作时，顺序决定上层先命中哪个按钮 ——
--      不确定的顺序等于随机点错，而且测试也没法写断言。
function Device:poll(on_commit)
  local n = tonumber(C.read(self.fd, self.read_buf, self.ev_size * 64))
  if not n or n <= 0 then return 0 end
  local count = math.floor(n / self.ev_size)

  -- 同一批里 slot 顺序必须确定（见上面那段注释）
  local function sort_by_slot(ev)
    table.sort(ev, function(a, b)
      if a.slot ~= b.slot then return a.slot < b.slot end
      return tostring(a.phase) < tostring(b.phase)
    end)
    return ev
  end

  --- 把 {slot,id,x,y} 列表补上 phase="up"
  local function as_up(list)
    local ev = {}
    for i = 1, #list do
      local u = list[i]
      ev[#ev + 1] = { slot = u.slot, id = u.id, x = u.x, y = u.y, phase = "up" }
    end
    return ev
  end

  local committed = {}

  -- 上一轮 SYN_DROPPED 之后的补救：先把"被作废的手指"报成 up，再重同步
  if self.need_resync then
    local lifted = self:cancel_all()
    self.need_resync = false
    -- ★ 重同步只用来恢复轴边界，**不据此伪造按下**：
    --   我们此刻并不知道手指在哪，编一个 down 出来会让界面点错东西。
    if #lifted > 0 and on_commit then
      on_commit(sort_by_slot(as_up(lifted)))
    end
  end

  for i = 0, count - 1 do
    local e = self.read_buf[i]

    if e.type == EV_SYN_CONST then
      if e.code == SYN_DROPPED then
        -- 丢事件：当前手势当场作废，并且**要让上层知道手指抬起来了**
        local lifted = self:cancel_all()
        self.need_resync = true
        if #lifted > 0 and on_commit then
          on_commit(sort_by_slot(as_up(lifted)))
        end

      elseif e.code == SYN_REPORT then
        -- 提交本批：把 pending 合并进 slots，并记录"这一批有哪些手指抬起了"
        local lifted = {}
        for slot, upd in pairs(self.pending) do
          local s = self.slots[slot]
          if not s then
            s = { id = -1, x = 0, y = 0, down = false }
            self.slots[slot] = s
          end
          local was_down = s.down
          local prev_id  = s.id
          if upd.id ~= nil then
            s.id = upd.id
            s.down = (upd.id ~= -1)
          end
          if upd.x ~= nil then s.x = upd.x end
          if upd.y ~= nil then s.y = upd.y end
          if was_down and not s.down then
            -- 用**抬起前**的 id：上层可能拿它配对手势的起止
            lifted[#lifted + 1] =
              { slot = slot, id = prev_id, x = s.x, y = s.y }
          end
        end
        self.pending = {}

        -- 快照：还按着的手指报 down，本批抬起的报 up
        committed = {}
        for slot, s in pairs(self.slots) do
          if s.down then
            committed[#committed + 1] =
              { slot = slot, id = s.id, x = s.x, y = s.y, phase = "down" }
          end
        end
        local ups = as_up(lifted)
        for j = 1, #ups do committed[#committed + 1] = ups[j] end

        if on_commit and #committed > 0 then
          on_commit(sort_by_slot(committed))
        end
      end
    elseif e.type == EV_ABS then
      local slot = self.cur_slot
      local p = self.pending[slot]
      if not p then
        p = {}
        self.pending[slot] = p
      end

      if e.code == ABS_MT_SLOT then
        self.cur_slot = e.value

      elseif e.code == ABS_MT_TRACKING_ID then
        p.id = e.value  -- -1 表示离开

      elseif e.code == ABS_MT_POSITION_X then
        -- 归一化到 0..1023（下屏本地坐标；不要再减 1024）
        p.x = normalize(e.value, self.range_x, 1023)

      elseif e.code == ABS_MT_POSITION_Y then
        p.y = normalize(e.value, self.range_y, 767)
      end
    end
  end

  return count
end

--- 关闭设备（自动释放 grab）
function Device:close()
  if self.closed then return end
  self:ungrab()
  C.close(self.fd)
  self.closed = true
end

return M
