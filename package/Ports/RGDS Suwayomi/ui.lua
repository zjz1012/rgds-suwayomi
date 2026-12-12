--[[
  ui.lua —— RGDS Plus 纯触摸界面件（大按钮 / 可拖拽滚动列表 / toast / 加载态）

  ============================================================================
  这个模块存在的理由
  ============================================================================
  前面几层已经把"能不能拿到触摸事件"解决了（rgds_evdev 读 evdev、
  rgds_input 还原 down/move/up），但**事件正确 ≠ 界面能用**。触摸屏上的
  界面有一类专属的坑，这一层专门用来堵：

    1. **手指不是鼠标**。鼠标坐标是精确的，手指是一片。所以：
       按钮必须够大（最小高度见 MIN_BUTTON_H），
       而且按下之后允许手指抖几个像素 —— 这叫 slop，没有它按钮会"按不动"。

    2. **滚动和点击在同一个手势里**。手指按在某一行上往下拖，到底算
       "点这一行"还是"滚动列表"？这是触摸界面最经典的冲突。
       本模块的判据：**松手时位移超过 slop 就是滚动，否则才是点击**。
       → 所以行是"松手才触发"，而按钮是"按下就触发"（见下）。

    3. **evdev 的 down 不等于"一次按下"**。手指移动不换 TRACKING_ID，
       拖动一次会涌出一串 down（详见 rgds_input 头部注释）。
       rgds_input 已经把那一串还原成 down/move/up 了，这一层直接接
       onDown/onMove/onUp 就行 —— **不需要再猜一遍**。

    4. **手势收不了尾**。手势如果永远等不到 up，会一直停在"拖拽中"
       （表现：列表顶着不动、惯性也不跑，看起来像卡死）。所以除了 onUp，
       还必须有 on_cancel 这条兜底（设备被拔 / SYN_DROPPED / 切界面）。

  ============================================================================
  ★ 一个刻意的设计选择：谁"按下就触发"、谁"松手才触发"
  ============================================================================
      **按钮：按下就触发**（activate_on = "down"，默认）
          理由：按钮上没有拖拽语义 —— 按下去就是要按。更实际的好处是
          它**不依赖 up**：万一 up 哪天又丢了，按钮仍然能用。

      **列表行：松手才触发**（且位移超过 slop 就不触发）
          理由：不这样的话，想滚动列表必然先点开第一行 —— 没法用。

      **列表还配了翻页按钮**（List:page）
          这是"拖动万一不好使"的兜底：翻页按钮是按钮，按下就翻一屏，
          既不依赖 up 也不依赖 move。**列表再坏也走不到死路**。

  ============================================================================
  离线可测（这条决定了整个模块的形状）
  ============================================================================
  交互逻辑全是纯 Lua：位置、命中、slop、滚动量、惯性、翻页边界。
  时间来自 View:update(dt) 自己累加的 now，**不读 love.timer** ——
  惯性和 toast 的断言因此是确定性的，不会因机器快慢而飘。

  绘制单独走 View:draw(g)，g 默认取 love.graphics。测试里塞一个记录调用的
  假 g 进去，就能断言"画了什么、有没有把行画到框外"。没有 love 的环境下
  （纯逻辑测试）不传 g，draw 直接返回 false，不报错。

  ============================================================================
  对外 API
  ============================================================================
    ui.TAP_SLOP                        默认点击容差（像素）
    ui.MIN_BUTTON_H                    按钮最小高度（手指友好）
    ui.COLOR                           配色表
    ui.new_view{...}                   -> View
    ui.button{...}                     -> Button
    ui.list{...}                       -> List
    ui.text_block{...}                 -> TextBlock（多行长文本，可滚动）
    ui.toolbar_buttons(view, specs)    底部均分大按钮（返回按钮数组）

    ui.display_width(s)                一个字符串占几格（中文按 2 格）
    ui.clip_text(s, cols)              按格数截断 + 省略号
    ui.wrap_text(s, cols)              按格数折行 -> 行数组
      ★ 两者都有 memo（第二十八轮）；wrap_text 命中返回**共享表**，
        只许读不许改 —— 要改自己拷一份（见 TextBlock:set_text）。

    View:add(w) / View:clear() / View:widgets_list()
    View:on_down(x,y,slot) / :on_move / :on_up / :on_cancel([slot])
    View:update(dt) / View:draw([g])
    View:toast(text[, seconds])        底部弹一句（带剩余时间条）
    View:set_busy(msg) / :clear_busy() / :is_busy()
    View:set_status(text)              标题条右侧常驻状态
    View:content_rect()                列表可用区域
    View:widget_at(x,y) / :gesture(slot) / :open_gestures()
    view.background = function(view, g) 背景钩子（阅读器盖整页图用）

    TextBlock:set_text / :set_lines / :append / :append_text / :clear
    TextBlock:to_bottom() / :line_at(y) / :page(dir)

  设计原则：
    * 一次手势只属于**一个** widget（谁接管了就一直是它）——
      这是多指不串台的前提。
    * 坐标全部用**下屏本地坐标** 0..1023 / 0..767（和 evdev 报的一致）。
    * 加载态期间**不接受任何触摸**。
    * 所有跨 love 的调用都能在 "没装 love" 的情形下安全跳过。
    * List 和 TextBlock 的滚动/惯性/slop **共用一份实现**（sc_*）——
      那一套里有个"惯性永远跑不起来"的老坑，抄第二份就等于抄那个坑。
]]

local M = {}

local SLOP         = 18      -- 默认点击容差（px；1024 宽下的尺度）
local MIN_BUTTON_H = 84      -- 按钮最小高度：再小手指按着容易抖出去
local FRICTION     = 0.02    -- 惯性：每秒保留的速度比例（帧率无关）

M.TAP_SLOP     = SLOP
M.MIN_BUTTON_H = MIN_BUTTON_H
M.FRICTION     = FRICTION

-- ---------------------------------------------------------------------------
-- 小工具
-- ---------------------------------------------------------------------------
local function rect_contains(x, y, rx, ry, rw, rh)
  return x >= rx and x <= rx + rw and y >= ry and y <= ry + rh
end

local function setc(g, c)
  if not c then return end
  if type(c) == "table" then
    g.setColor(c[1] or 1, c[2] or 1, c[3] or 1, c[4] or 1)
  else
    g.setColor(1, 1, 1, 1)
  end
end

--- ★ 只有在字体非 nil 时才 setFont。
--  调用 g.setFont(nil) 在 LÖVE 里会报错，而"没传字体"是完全合法的用法
--  （这时就用 LÖVE 的默认字体）。测试的假 g 也不一定有 setFont。
local function setfont(g, f)
  if f and g.setFont then g.setFont(f) end
end

--- ★★ LÖVE 的 print/printf 收的字符串是**格式串**，不是普通文本。
--  漫画标题里出现 `%` 一点都不稀奇（"50%同步率"、"100%鲜榨"），
--  直接喂进去轻则显示错乱、重则报错中断绘制 —— 整个界面白屏。
--  ★ print 也有这个问题（LÖVE 在给了额外参数时就会去格式化），
--    所以两条路都必须过这里，不留后门。
--  ★★ 第二十八轮收尾：esc 的**定义**挪到下面（要用文本 memo 基建）。
--    这里先只立名字 —— pfmt/ppr 捕获的是这个 local 的**引用**，
--    定义赋值在后面不影响它们调到（Lua upvalue 是晚绑定的）。
local esc

local function pfmt(g, s, x, y, w, align)
  g.printf(esc(s), x, y, w, align)
end

local function ppr(g, s, x, y)
  g.print(esc(s), x, y)
end

-- ---------------------------------------------------------------------------
-- 文本度量：折行 / 截断（中文按 2 格算）
-- ---------------------------------------------------------------------------
-- ★★ 第二十八轮：这两个函数加 memo —— 每帧要被调十来次（上屏信息板
--   逐行折行、标题逐处截断），而参数几乎不变（同一标题、同一栏宽）。
--   重算 = 每帧十几次逐字符扫描 + 新建行表，纯白干活还给 GC 找活。
--   ★ wrap_text 命中返回的是**共享缓存表**：调用方只许读、不许改！
--     要改自己拷一份（TextBlock:set_text 就拷了 —— append 会往 lines 加行）。
--   ★ text_stats 计数是为了"缓存真的在干活"**可断言**：
--     变异探针把 memo 拆掉后 wrap_hit / clip_hit 停在 0，断言当场变红。
local MEMO_CAP = 128                     -- 超了就淘汰最老的（FIFO，够用就行）
local WRAP_MEMO, WRAP_Q = {}, {}         -- [cols][s] = 行表
local CLIP_MEMO, CLIP_Q = {}, {}         -- [cols][s] = 字符串
local ESC_MEMO, ESC_Q   = {}, {}         -- [0][s] = 转义后的串（只存带 % 的）
M.text_stats = { wrap_hit = 0, wrap_miss = 0, clip_hit = 0, clip_miss = 0,
                 esc_hit = 0, esc_miss = 0, esc_fast = 0 }

local function memo_take(memo, cols, s)
  local by_col = memo[cols]
  return by_col and by_col[s] or nil
end

local function memo_put(memo, q, cols, s, v)
  local by_col = memo[cols]
  if not by_col then by_col = {}; memo[cols] = by_col end
  by_col[s] = v
  q[#q + 1] = { cols, s }               -- 只在未命中时分配这一张小表
  if #q > MEMO_CAP then
    local old = table.remove(q, 1)
    local bc = memo[old[1]]
    if bc then bc[old[2]] = nil end
  end
end

-- ★★ esc 的真身（第二十八轮收尾）：printf/print 每帧要过它 20 来次，
--   而原写法 `tostring(s):gsub("%%","%%%%")` **每次都造一个新串**
--   （gsub 没命中也照样分配）。分两路走：
--   ① 快路 —— 串里没有 %（绝大多数）：原样返回，不 gsub、不建新串，
--      连 memo 都不问（tostring 对字符串是零分配的）；
--   ② 带 % 的（"50%同步率" 这类标题，每帧同参数）：memo 命中直接回缓存。
--   ★ esc_fast / esc_hit / esc_miss 三个计数都可断言 ——
--     变异探针把哪条路拆掉，对应的计数就停在 0，断言当场变红。
esc = function(s)
  local t = tostring(s == nil and "" or s)
  if not t:find("%", 1, true) then
    M.text_stats.esc_fast = M.text_stats.esc_fast + 1
    return t
  end
  local hit = memo_take(ESC_MEMO, 0, t)
  if hit then
    M.text_stats.esc_hit = M.text_stats.esc_hit + 1
    return hit
  end
  M.text_stats.esc_miss = M.text_stats.esc_miss + 1
  local r = (t:gsub("%%", "%%%%"))
  memo_put(ESC_MEMO, ESC_Q, 0, t, r)
  return r
end

--- ★ 把裸文本变成能安全喂给 LÖVE print/printf 的字符串。
--  阅读器要自己画上屏信息板（不走 View），所以这一条必须导出，
--  否则那里就会漏成一个"标题里带 % 就白屏"的后门。
M.esc = esc

-- ★ 为什么不用 utf8 库：真机是 LÖVE 11（LuaJIT），**没有** `utf8` ——
--   那是 Lua 5.3 才加进来的。用了就会在真机上 "attempt to index a nil
--   value (global 'utf8')"，而离线测试（5.5）反而一切正常。
--   所以这里自己按 UTF-8 的**首字节**数长度。
--
-- ★ 而且要能容忍非法字节：截断一堆日志时很容易切在字符中间，
--   如果遇到 0x80..0xBF 这种"孤儿续字节"还当成多字节字符去跳，
--   就会越跳越界、折行结果乱七八糟。这里一律降级成"占 1 格、前进 1 字节"。
local function utf8_len_of_lead(b)
  if b < 0x80 then return 1 end
  if b < 0xC0 then return 1 end        -- 孤儿续字节：当 1 字节，绝不跳
  if b < 0xE0 then return 2 end
  if b < 0xF0 then return 3 end
  return 4
end

local function byte_at(s, i)
  local b = s:byte(i)
  if not b then return nil, 1 end
  local n = utf8_len_of_lead(b)
  if i + n - 1 > #s then n = #s - i + 1 end
  return s:sub(i, i + n - 1), n
end

--- 一个字符占几格显示宽度（中文/全角/emoji 算 2，其余算 1）
function M.display_width(s)
  s = tostring(s or "")
  local n, i = 0, 1
  while i <= #s do
    local b = s:byte(i)
    if b < 0x80 then
      n = n + 1; i = i + 1
    elseif b < 0xC0 then
      n = n + 1; i = i + 1            -- 孤儿续字节
    elseif b < 0xE0 then
      n = n + 1; i = i + 2            -- 拉丁扩展 / 希腊 / 西里尔
    elseif b < 0xF0 then
      n = n + 2; i = i + 3            -- CJK / 全角标点（本应用绝大多数文本）
    else
      n = n + 2; i = i + 4            -- emoji / 扩展区
    end
  end
  return n
end

--- 按显示宽度截断，超出则补一个省略号
--  ★ 标题栏和列表行都要用它：漫画标题动辄五六十个汉字，
--    直接画出去会盖住右边的按钮，看起来像界面坏了。
function M.clip_text(s, cols)
  s = tostring(s or "")
  cols = tonumber(cols) or 20
  if cols < 2 then return "" end
  local hit = memo_take(CLIP_MEMO, cols, s)     -- ★ 命中就不再逐字符扫
  if hit then
    M.text_stats.clip_hit = M.text_stats.clip_hit + 1
    return hit
  end
  M.text_stats.clip_miss = M.text_stats.clip_miss + 1
  local w, i, out = 0, 1, {}
  while i <= #s do
    local ch, n = byte_at(s, i)
    if not ch then break end
    local cw = M.display_width(ch)
    if w + cw > cols - 1 then
      local r = table.concat(out) .. "…"
      memo_put(CLIP_MEMO, CLIP_Q, cols, s, r)
      return r
    end
    out[#out + 1] = ch
    w = w + cw
    i = i + n
  end
  local r = table.concat(out)
  memo_put(CLIP_MEMO, CLIP_Q, cols, s, r)
  return r
end

--- 按显示宽度折行（显式换行符照样断）
--  ★ 自己算而不用字体度量（font:getWrap）的理由很实在：
--    离线测试里没有字体对象，而"折成几行"这件事**必须可断言** ——
--    否则"错误信息只显示了半句"这种问题只能上机才发现。
function M.wrap_text(s, cols)
  cols = tonumber(cols) or 46
  if cols < 4 then cols = 4 end
  s = tostring(s or "")
  local hit = memo_take(WRAP_MEMO, cols, s)     -- ★ 命中就不再逐字符折
  if hit then
    M.text_stats.wrap_hit = M.text_stats.wrap_hit + 1
    return hit
  end
  M.text_stats.wrap_miss = M.text_stats.wrap_miss + 1
  local out = {}
  for raw_line in (s .. "\n"):gmatch("([^\n]*)\n") do
    if raw_line == "" then
      out[#out + 1] = ""
    else
      local cur, cw = {}, 0
      local i = 1
      while i <= #raw_line do
        local ch, n = byte_at(raw_line, i)
        if not ch then break end
        local cwd = M.display_width(ch)
        if cw > 0 and cw + cwd > cols then
          out[#out + 1] = table.concat(cur)
          cur, cw = {}, 0
        end
        cur[#cur + 1] = ch
        cw = cw + cwd
        i = i + n
      end
      out[#out + 1] = table.concat(cur)
    end
  end
  memo_put(WRAP_MEMO, WRAP_Q, cols, s, out)     -- ★ 返回的是共享表：只许读
  return out
end

-- 配色（深色底、高对比；掌机上斜视/强光下也要看得清）
M.COLOR = {
  bg         = { 0.07, 0.08, 0.12, 1 },
  title_bg   = { 0.16, 0.15, 0.28, 1 },
  title_fg   = { 1.00, 0.86, 0.38, 1 },
  status_fg  = { 0.55, 0.60, 0.72, 1 },
  row_a      = { 0.11, 0.12, 0.18, 1 },
  row_b      = { 0.14, 0.15, 0.22, 1 },
  row_fg     = { 0.92, 0.94, 0.97, 1 },
  row_sub    = { 0.55, 0.60, 0.72, 1 },
  row_press  = { 0.22, 0.32, 0.50, 1 },
  row_sel    = { 0.18, 0.26, 0.42, 1 },
  btn        = { 0.20, 0.22, 0.34, 1 },
  btn_press  = { 0.32, 0.36, 0.58, 1 },
  btn_off    = { 0.12, 0.12, 0.16, 1 },
  btn_fg     = { 0.95, 0.96, 1.00, 1 },
  btn_fg_off = { 0.35, 0.36, 0.42, 1 },
  btn_accent = { 0.98, 0.72, 0.25, 1 },
  bar        = { 0.30, 0.55, 0.95, 1 },
  bar_bg     = { 0.10, 0.11, 0.16, 1 },
  toast_bg   = { 0.10, 0.11, 0.18, 0.96 },
  toast_fg   = { 0.85, 0.92, 1.00, 1 },
  busy_bg    = { 0.00, 0.00, 0.00, 0.55 },
  busy_fg    = { 1.00, 1.00, 1.00, 1 },
  busy_bar   = { 0.35, 0.75, 1.00, 1 },
  warn_fg    = { 1.00, 0.55, 0.45, 1 },
}

-- ---------------------------------------------------------------------------
-- 滚动行为（List 与 TextBlock 共用）
-- ---------------------------------------------------------------------------
-- ★ 为什么不各写一份：
--   这套"拖动 / slop / 夹边界 / 惯性 / 翻页"的逻辑里埋着**已经踩过的坑** ——
--   "撞边界"的判据如果写成"和滚动之前的值比"，正常滚动时那个值当然会变，
--   于是每一帧都把速度吃掉，**惯性永远跑不起来**，而屏幕上只表现为
--   "松手后列表不动"，看起来像功能没做，而不是缺陷。
--   抄第二份就等于把那个坑抄第二份。所以抽出来共用。
--
--   两个 widget 只要提供：rows() 和字段 row_h / h / y / scroll / vel /
--   drag / slop / min_fling / on_scroll。

local function sc_content_h(w) return w:rows() * w.row_h end

local function sc_max_scroll(w)
  local m = sc_content_h(w) - w.h
  return (m > 0) and m or 0
end

local function sc_clamp(w)
  local m = sc_max_scroll(w)
  if w.scroll < 0 then w.scroll = 0 end
  if w.scroll > m then w.scroll = m end
  return w.scroll
end

--- 当前可见的内容行区间（★ 绘制必须按它裁剪：库可能几千本漫画）
local function sc_visible_range(w)
  local n = w:rows()
  if n == 0 then return 0, -1 end
  local first = math.floor(w.scroll / w.row_h) + 1
  local last  = math.floor((w.scroll + w.h - 1) / w.row_h) + 1
  if first < 1 then first = 1 end
  if last > n then last = n end
  return first, last
end

local function sc_index_at(w, y)
  if y < w.y or y > w.y + w.h then return nil end
  local n = w:rows()
  if n == 0 then return nil end
  local i = math.floor((y - w.y + w.scroll) / w.row_h) + 1
  if i < 1 or i > n then return nil end
  return i
end

local function sc_dragging(w)
  local n = 0
  for _ in pairs(w.drag) do n = n + 1 end
  return n
end

--- ★ 翻页：一次滚一屏，但**留一行重叠**，用户不会丢失上下文。
--  这是"拖动万一不好使"的兜底通路 —— 只用按下，不需要 move/up。
local function sc_page(w, dir)
  local step = w.h - w.row_h
  if step < w.row_h then step = w.h end
  w.vel = 0
  w.scroll = w.scroll + (dir >= 0 and step or -step)
  return sc_clamp(w)
end

local function sc_can_page(w, dir)
  if dir >= 0 then return w.scroll < sc_max_scroll(w) - 0.5 end
  return w.scroll > 0.5
end

local function sc_on_down(w, x, y, gest)
  w.vel = 0
  w.drag[gest.slot] = {
    y0 = y, last_y = y, last_t = gest.t, vel = 0, moved = 0, dist = 0,
  }
end

local function sc_on_move(w, x, y, gest)
  local d = w.drag[gest.slot]
  if not d then return end
  local dy = y - d.last_y
  local dt = (gest.t or d.last_t) - d.last_t
  d.last_y = y
  if dt and dt > 0 then
    -- 平滑一下：单批事件的 dt 可能极小，直接把瞬时速度当惯性会"稍微一动就飞出去"
    d.vel = d.vel * 0.6 + (-dy / dt) * 0.4
  end
  d.last_t = gest.t or d.last_t
  d.moved = d.moved + math.abs(dy)
  d.dist  = gest.dist

  -- ★ 用**增量**而不是"相对起点的绝对位移"：
  --   多指同时拖同一个列表时，绝对位移会让两根手指各按各的起点算，
  --   结果来回打架；增量天然可叠加。
  -- ★ "有没有被夹住"要和**夹取之前**的期望值比（理由见本节开头）。
  local want = w.scroll - dy
  w.scroll = want
  sc_clamp(w)
  if w.scroll ~= want then
    d.vel = 0        -- 真的顶到边界了，别攒速度，否则松手会"弹"一下
  end
  if w.on_scroll then w.on_scroll(w.scroll, w) end
end

--- 松手：清掉拖动记录、把速度交给惯性，返回那条记录（调用方要靠它判"点击还是滚动"）
local function sc_on_up(w, x, y, gest)
  local d = w.drag[gest.slot]
  w.drag[gest.slot] = nil
  if not d then return nil end
  if math.abs(d.vel) >= w.min_fling then w.vel = d.vel else w.vel = 0 end
  return d
end

--- ★ 手势被作废（设备拔了 / SYN_DROPPED / 切界面）：必须把"拖拽中"清掉，
--  否则列表会永远停在"手还按着"，惯性和松手都不再发生 —— 看起来就是卡死。
local function sc_on_cancel(w, slot)
  if slot == nil then
    w.drag = {}
  else
    w.drag[slot] = nil
  end
  if next(w.drag) == nil then w.vel = 0 end
end

local function sc_update(w, dt)
  if next(w.drag) ~= nil then return end   -- 手还按着：不跑惯性
  if w.vel == 0 then return end
  -- ★ 同 on_move：判断"有没有被夹住"必须和**夹取之前**的值比。
  local want = w.scroll + w.vel * dt
  w.scroll = want
  -- 摩擦写成"每秒保留多少"再按 dt 取幂，而不是每帧 vel*0.9 ——
  -- 后者一换帧率手感就变（掌机帧率本来就不稳）。
  -- ★ 用 `^` 运算符，**不要用 math.pow**：math.pow 在 Lua 5.4 就被删了
  --   （5.1 / LuaJIT 还有）。这是本项目唯一一个"反向"陷阱 ——
  --   离线测试跑在 5.5 上会当场报 nil，而真机 5.1 反而没事。
  w.vel = w.vel * (FRICTION ^ dt)
  sc_clamp(w)
  if w.scroll ~= want then
    w.vel = 0        -- 撞到边界就停（不做回弹：那要额外弹簧状态，收益不大）
  end
  if math.abs(w.vel) < w.min_fling then w.vel = 0 end
  if w.on_scroll then w.on_scroll(w.scroll, w) end
end

--- 滚动条：让人一眼知道"下面还有"
local function sc_draw_bar(g, w)
  local m = sc_max_scroll(w)
  if m <= 0 then return end
  local track_x = w.x + w.w - 10
  setc(g, M.COLOR.bar_bg)
  g.rectangle("fill", track_x, w.y, 6, w.h, 3, 3)
  local frac = w.h / sc_content_h(w)
  local bh = math.max(40, w.h * frac)
  local by = w.y + (w.h - bh) * (w.scroll / m)
  setc(g, M.COLOR.bar)
  g.rectangle("fill", track_x, by, 6, bh, 3, 3)
end

-- ---------------------------------------------------------------------------
-- 按钮
-- ---------------------------------------------------------------------------
-- ★ 这个方法表必须**在构造函数之前**声明。
--   Lua 的名字是词法解析的：写在后面的话，前面 `M.button` 里的
--   `Button` 会解析成**全局** Button（nil），于是
--       setmetatable(t, { __index = nil })
--   静默挂了个空表 —— 报错点跑到调用方（"attempt to call a nil value
--   (method 'contains')"），看起来像调用方写错了。
local Button = {}

--- 造一个大按钮
--  @param opts {
--      id, label, sublabel, x, y, w, h,
--      on_activate = function(self),
--      activate_on = "down" | "up",   -- 默认 "down"（不依赖 up，最稳）
--      enabled     = function() return bool end,  -- 动态可用性（翻到头要变灰）
--      font, accent, slop, ghost
--  }
--  ★ ghost = true：只响应触摸、不画底。阅读器左右两半的翻页区用它 ——
--    那块区域上盖着整页漫画，画个实心块就把图挡了。
function M.button(opts)
  opts = opts or {}
  local h = opts.h or MIN_BUTTON_H
  if h < MIN_BUTTON_H then h = MIN_BUTTON_H end   -- ★ 不许做小
  return setmetatable({
    kind        = "button",
    id          = opts.id,
    label       = opts.label or "",
    sublabel    = opts.sublabel,
    x = opts.x or 0, y = opts.y or 0,
    w = opts.w or 200, h = h,
    on_activate = opts.on_activate,
    activate_on = opts.activate_on or "down",
    enabled     = opts.enabled,
    font        = opts.font,
    accent      = opts.accent,
    ghost       = opts.ghost,
    -- ★★ 第二十二轮：always —— 标了它的件在**加载态**也收得到触摸。
    --   见 View:on_down 里的说明。这是白名单构造，不写这一行就传不进来。
    always      = opts.always,
    slop        = opts.slop or SLOP,
    pressed     = {},          -- slot -> true
  }, { __index = Button })
end


function Button:contains(x, y)
  return rect_contains(x, y, self.x, self.y, self.w, self.h)
end

function Button:is_enabled()
  if type(self.enabled) == "function" then
    return self.enabled(self) and true or false
  end
  return true
end

function Button:fire()
  if not self:is_enabled() then return false end
  if self.on_activate then self.on_activate(self) end
  return true
end

function Button:on_down(x, y, gest)
  if not self:is_enabled() then return end
  self.pressed[gest.slot] = true
  gest.pressed = true
  -- ★ 默认按下就触发：按钮上没有拖拽语义，而且这条通路不依赖 up。
  if self.activate_on == "down" then self:fire() end
end

function Button:on_up(x, y, gest)
  self.pressed[gest.slot] = nil
  if self.activate_on == "down" then return end
  -- 松手才触发的按钮：要求"基本没动过"，而且松手时手指还在按钮里
  if gest.dist > self.slop then return end
  if not self:contains(x, y) then return end
  self:fire()
end

function Button:on_cancel(slot)
  if slot == nil then
    self.pressed = {}
  else
    self.pressed[slot] = nil
  end
end

function Button:is_pressed()
  return next(self.pressed) ~= nil
end

function Button:draw(g, view)
  local en = self:is_enabled()

  if not self.ghost then
    local col = (not en) and M.COLOR.btn_off
                or (self:is_pressed() and M.COLOR.btn_press or M.COLOR.btn)
    if self.accent and en and not self:is_pressed() then col = self.accent end
    setc(g, col)
    g.rectangle("fill", self.x, self.y, self.w, self.h, 12, 12)
    setc(g, M.COLOR.bar_bg)
    g.rectangle("line", self.x, self.y, self.w, self.h, 12, 12)
  else
    -- ★ 透明按钮：按住时给一层淡色，让人知道"这里是可以按的"。
    --   松手之后什么都不留 —— 底下是整页漫画，不能挡。
    if self:is_pressed() then
      setc(g, M.COLOR.btn_press)
      g.rectangle("fill", self.x, self.y, self.w, self.h, 12, 12)
    end
  end

  if self.label == "" then return end     -- 没有文字就没什么可画的

  setc(g, en and M.COLOR.btn_fg or M.COLOR.btn_fg_off)
  if self.sublabel then
    setfont(g, self.font or (view and view.font_mid))
    pfmt(g, self.label, self.x, self.y + self.h * 0.18, self.w, "center")
    setfont(g, (view and view.font_small) or self.font)
    pfmt(g, self.sublabel, self.x, self.y + self.h * 0.58, self.w, "center")
  else
    setfont(g, self.font or (view and view.font_mid))
    pfmt(g, self.label, self.x, self.y + self.h * 0.5 - 14, self.w, "center")
  end
end

-- ---------------------------------------------------------------------------
-- 列表（可拖拽 + 惯性 + 翻页）
-- ---------------------------------------------------------------------------
-- ★ 同 Button：方法表必须在构造函数之前声明（理由见上面那段注释）。
local List = {}

--- 造一个滚动列表
--  @param opts {
--      id, x, y, w, h, row_h,
--      count        = 行数（或 count_fn = function(self) return n end）
--      label        = function(index, self) -> 主标题
--      sublabel     = function(index, self) -> 副标题
--      on_activate  = function(index, self)   -- ★ 松手且没超过 slop 才算点了
--      on_scroll    = function(scroll, self)
--      selected     = function(index, self) -> bool
--      empty_text   = 空列表时显示什么
--      slop, min_fling, scroll
--  }
function M.list(opts)
  opts = opts or {}
  return setmetatable({
    kind        = "list",
    id          = opts.id,
    x = opts.x or 0, y = opts.y or 0,
    w = opts.w or 1024, h = opts.h or 400,
    row_h       = opts.row_h or 120,
    count       = opts.count or 0,
    count_fn    = opts.count_fn,
    label       = opts.label,
    sublabel    = opts.sublabel,
    on_activate = opts.on_activate,
    on_scroll   = opts.on_scroll,
    selected    = opts.selected,
    empty_text  = opts.empty_text or "（没有内容）",
    slop        = opts.slop or SLOP,
    scroll      = opts.scroll or 0,
    vel         = 0,
    drag        = {},        -- slot -> { y0, last_y, last_t, vel, moved, dist }
    min_fling   = opts.min_fling or 60,   -- 小于这个速度不算甩动
  }, { __index = List })
end


function List:rows()
  if type(self.count_fn) == "function" then
    return tonumber(self.count_fn(self)) or 0
  end
  return tonumber(self.count) or 0
end

-- ★ 下面这些滚动相关的方法全部**转发**给共用的 sc_*（定义在上面）。
--   这样 List 和 TextBlock 的行为不可能跑偏 —— 只有一份实现。
function List:content_h() return sc_content_h(self) end
function List:max_scroll() return sc_max_scroll(self) end
function List:clamp() return sc_clamp(self) end

function List:contains(x, y)
  return rect_contains(x, y, self.x, self.y, self.w, self.h)
end

--- 屏幕坐标 -> 行号；不在列表里或超出内容范围返回 nil
function List:index_at(y) return sc_index_at(self, y) end

--- 当前可见的行号区间（画的时候只画这些 —— 库可能有几千本）
function List:visible_range() return sc_visible_range(self) end

function List:row_y(index)
  return self.y - self.scroll + (index - 1) * self.row_h
end

-- ★ 翻页 / 拖动 / 惯性：转发给共用的 sc_*（只有一份实现，见上面那一节）
function List:page(dir) return sc_page(self, dir) end

function List:can_page(dir) return sc_can_page(self, dir) end

--- 还按着几根手指（正常松手后必须是 0）
function List:dragging() return sc_dragging(self) end

function List:on_down(x, y, gest) sc_on_down(self, x, y, gest) end
function List:on_move(x, y, gest) sc_on_move(self, x, y, gest) end

function List:on_up(x, y, gest)
  local d = sc_on_up(self, x, y, gest)
  if not d then return end
  -- ★ 只有"基本没动过"才算点了某一行。
  --   这一条就是"滚动 vs 点击"的判别；阈值取 slop（手指抖动范围）。
  if gest.dist > self.slop then return end
  if not self:contains(x, y) then return end
  local i = self:index_at(y)
  -- ★ 必须用**点号**调用，不能用冒号。
  --   `self:on_activate(i, self)` 的语法糖会把 self 再插到最前面，
  --   回调实际收到 (widget, i, self) —— 而 `function(i)` 里的 i 就变成了
  --   那个 widget 本身。后果是**点某一行什么都不会发生**
  --   （用户看到的是"点了没反应"），而且一句错都不报。
  --   本文件里其它回调（label / sublabel / selected / enabled / on_scroll）
  --   全都是点号调用，约定是 (index, widget)；这里是唯一的例外，已修。
  if i and self.on_activate then self.on_activate(i, self) end
end

function List:on_cancel(slot) sc_on_cancel(self, slot) end
function List:update(dt) sc_update(self, dt) end

--- 正在按着的那根手指压在第几行（没超过 slop 才算"压着"）。
--  用来画"按下去"的高亮 —— 拖动超过 slop 之后就不该再有行看起来是"按着"的。
function List:pressed_row()
  for _, d in pairs(self.drag) do
    if (d.dist or 0) <= self.slop then
      local i = self:index_at(d.last_y)
      if i then return i end
    end
  end
  return nil
end

function List:draw(g, view)
  setc(g, M.COLOR.bg)
  g.rectangle("fill", self.x, self.y, self.w, self.h)

  local n = self:rows()
  if n == 0 then
    setc(g, M.COLOR.row_sub)
    setfont(g, view and view.font_small)
    pfmt(g, self.empty_text, self.x, self.y + self.h * 0.5 - 12, self.w, "center")
    return
  end

  -- ★ 只画可见的那几行：库可能有几千本漫画，全画会直接把帧率打死。
  local first, last = self:visible_range()
  local pressed = self:pressed_row()
  for i = first, last do
    local ry = self:row_y(i)
    local sel = self.selected and self.selected(i, self)
    local bg = (i == pressed) and M.COLOR.row_press
               or (sel and M.COLOR.row_sel)
               or ((i % 2 == 0) and M.COLOR.row_b or M.COLOR.row_a)
    setc(g, bg)
    g.rectangle("fill", self.x + 4, ry + 3, self.w - 8, self.row_h - 6, 10, 10)

    setc(g, M.COLOR.row_fg)
    setfont(g, view and view.font_mid)
    ppr(g, self.label and self.label(i, self) or ("#" .. i), self.x + 22, ry + 14)

    local sub = self.sublabel and self.sublabel(i, self)
    if sub then
      setc(g, M.COLOR.row_sub)
      setfont(g, view and view.font_small)
      ppr(g, sub, self.x + 22, ry + self.row_h - 40)
    end

    setc(g, M.COLOR.bar_bg)
    g.rectangle("fill", self.x + 4, ry + self.row_h - 1, self.w - 8, 1)
  end

  sc_draw_bar(g, self)
end

-- ---------------------------------------------------------------------------
-- 文本块（可滚动；错误信息 / 状态 / 诊断都用它）
-- ---------------------------------------------------------------------------
-- ★ 为什么需要它：登录说明、错误原文、变体记录都是**多行长文本**，
--   按钮放不下、列表的"一行一个标题"也放不下。没有这个件的话，
--   出错时用户只能看到被截断的半句话 —— 那比不显示更糟：
--   他会以为是自己改错了地址，而不是"服务端字段名变了"。
local TextBlock = {}

--- 造一个可滚动文本块
--  @param opts {
--      id, x, y, w, h,
--      row_h    = 行高（默认 40）
--      cols     = 一行放几格（默认按宽度估算）
--      text     = 初始文本（会按 cols 折行）
--      lines    = 已经是行的数组（给了就用它）
--      empty_text, font, slop, min_fling, scroll, auto_bottom
--  }
--  ★ 折行自己算（M.wrap_text），**不用字体度量**：离线测试里没有字体对象，
--    而"折成几行"必须可断言 —— 否则"错误信息只显示了半句"只能上机才发现。
function M.text_block(opts)
  opts = opts or {}
  local w = setmetatable({
    kind        = "text_block",
    id          = opts.id,
    x = opts.x or 0, y = opts.y or 0,
    w = opts.w or 1024, h = opts.h or 400,
    row_h       = opts.row_h or 40,
    -- 18px 内边距 + 62 格：按 1024 宽、15px 字号估的，够保守
    cols        = opts.cols or 58,
    lines       = {},
    empty_text  = opts.empty_text or "（没有内容）",
    font        = opts.font,
    slop        = opts.slop or SLOP,
    scroll      = opts.scroll or 0,
    vel         = 0,
    drag        = {},
    min_fling   = opts.min_fling or 60,
    auto_bottom = opts.auto_bottom,
  }, { __index = TextBlock })

  if type(opts.lines) == "table" then
    w:set_lines(opts.lines)
  elseif opts.text ~= nil then
    w:set_text(opts.text)
  end
  return w
end

--- 整体换文本（按 cols 折行）。返回折出来的行数。
function TextBlock:set_text(s)
  -- ★★ 第二十八轮：wrap_text 现在返回**共享缓存表**（memo），而
  --   TextBlock:append 会往 self.lines 里加行 —— 直接持有缓存表就
  --   把缓存写脏了（下次命中拿到被加过行的表）。所以这里自己拷一份；
  --   set_text 不是每帧路径，拷一份无感。
  local ls = M.wrap_text(s, self.cols)
  local out = {}
  for i = 1, #ls do out[i] = ls[i] end
  self.lines = out
  sc_clamp(self)
  if self.auto_bottom then self:to_bottom() end
  return #self.lines
end

--- 已经是行的数组（nil 元素当空行；不再折行）
function TextBlock:set_lines(t)
  local out = {}
  if type(t) == "table" then
    for i = 1, #t do out[i] = tostring(t[i] == nil and "" or t[i]) end
  end
  self.lines = out
  sc_clamp(self)
  if self.auto_bottom then self:to_bottom() end
  return #out
end

--- 追加一行（日志式）—— 调用方自己控制换行，不再折行
function TextBlock:append(s)
  self.lines[#self.lines + 1] = tostring(s == nil and "" or s)
  if self.auto_bottom then self:to_bottom() else sc_clamp(self) end
  return #self.lines
end

--- 追加一段（会按 cols 折行）
function TextBlock:append_text(s)
  local ls = M.wrap_text(s, self.cols)
  for i = 1, #ls do self.lines[#self.lines + 1] = ls[i] end
  if self.auto_bottom then self:to_bottom() else sc_clamp(self) end
  return #ls
end

function TextBlock:to_bottom()
  self.scroll = sc_max_scroll(self)
  return self.scroll
end

function TextBlock:clear()
  self.lines = {}
  self.scroll = 0
  self.vel = 0
  self.drag = {}
end

function TextBlock:rows() return #self.lines end
function TextBlock:content_h() return sc_content_h(self) end
function TextBlock:max_scroll() return sc_max_scroll(self) end
function TextBlock:clamp() return sc_clamp(self) end
function TextBlock:contains(x, y)
  return rect_contains(x, y, self.x, self.y, self.w, self.h)
end
function TextBlock:visible_range() return sc_visible_range(self) end
function TextBlock:line_y(i) return self.y - self.scroll + (i - 1) * self.row_h end
function TextBlock:line_at(y) return sc_index_at(self, y) end
function TextBlock:dragging() return sc_dragging(self) end
function TextBlock:page(dir) return sc_page(self, dir) end
function TextBlock:can_page(dir) return sc_can_page(self, dir) end
function TextBlock:on_down(x, y, gest) sc_on_down(self, x, y, gest) end
function TextBlock:on_move(x, y, gest) sc_on_move(self, x, y, gest) end
function TextBlock:on_cancel(slot) sc_on_cancel(self, slot) end
function TextBlock:update(dt) sc_update(self, dt) end

--- 松手：文本块没有"点某一行"的语义，所以只要收尾（惯性照旧）
function TextBlock:on_up(x, y, gest) sc_on_up(self, x, y, gest) end

function TextBlock:draw(g, view)
  setc(g, M.COLOR.bg)
  g.rectangle("fill", self.x, self.y, self.w, self.h)

  local n = #self.lines
  if n == 0 then
    setc(g, M.COLOR.row_sub)
    setfont(g, view and view.font_small)
    pfmt(g, self.empty_text, self.x, self.y + self.h * 0.5 - 12, self.w, "center")
    return
  end

  -- ★ 同样只画可见的几行：登录说明可能几十行，全画没必要
  local first, last = self:visible_range()
  setc(g, M.COLOR.row_fg)
  setfont(g, self.font or (view and view.font_small))
  for i = first, last do
    local line = self.lines[i]
    if line and #line > 0 then
      ppr(g, line, self.x + 18, self:line_y(i) + 8)
    end
  end

  sc_draw_bar(g, self)
end

-- ---------------------------------------------------------------------------
-- View：一屏
-- ---------------------------------------------------------------------------
local View = {}
View.__index = View

--- 造一屏
--  @param opts {
--      w = 1024, h = 768,        -- 下屏本地坐标尺寸
--      title = "标题",
--      title_h = 56,
--      toolbar_h = 104,          -- 底部工具栏高度
--      fonts = { big=, mid=, small= },
--  }
--  ★ toolbar_h 默认 104 不是随手写的：工具栏里还要留 16px 内边距，
--    104-16 = 88 才放得下 MIN_BUTTON_H(84) 的大按钮。
--    设成 96 的话算出来只有 80，会被 M.button 强行抬到 84 ->
--    按钮从工具栏里"长出来"压到列表上。
function M.new_view(opts)
  opts = opts or {}
  local v = setmetatable({}, View)
  v.w = opts.w or 1024
  v.h = opts.h or 768
  v.title = opts.title
  v.title_h = opts.title_h or 56
  v.toolbar_h = opts.toolbar_h or 104
  v.widgets = {}
  v.toasts = {}
  v.now = 0
  v.busy_msg = nil
  v.busy_since = 0
  -- ★★ 第二十四轮：加载态里那颗"永远看得见、点得到"的【取消】。
  --    见 View:busy_cancel_rect 上方那段说明。
  v.busy_cancel = nil
  v.busy_cancel_press = nil
  v.status = nil
  v.gests = {}
  local f = opts.fonts or {}
  v.font_big, v.font_mid, v.font_small = f.big, f.mid, f.small
  return v
end

M.View = View      -- 暴露一下，宿主有时要判断类型
M.TextBlock = TextBlock

--- 列表能用的区域（标题条之下、工具栏之上）
function View:content_rect()
  return {
    x = 0, y = self.title_h,
    w = self.w,
    h = self.h - self.title_h - self.toolbar_h,
  }
end

function View:add(w)
  self.widgets[#self.widgets + 1] = w
  return w
end

function View:clear()
  self.widgets = {}
  self.gests = {}
end

function View:widgets_list() return self.widgets end

--- 找 (x,y) 下面的 widget。**从后往前**找 —— 后加的在上面。
function View:widget_at(x, y)
  for i = #self.widgets, 1, -1 do
    local w = self.widgets[i]
    if type(w.contains) == "function" and w:contains(x, y) then return w end
  end
  return nil
end

function View:gesture(slot) return self.gests[slot] end

function View:open_gestures()
  local n = 0
  for _ in pairs(self.gests) do n = n + 1 end
  return n
end

-- ---------------------------------------------------------------------------
-- 触摸分发（直接接到 rgds_input 的 onDown / onMove / onUp）
-- ---------------------------------------------------------------------------
function View:on_down(x, y, slot)
  slot = slot or 0

  -- ★★ 第二十四轮：加载态的【取消】优先于一切，包括下面那条"加载态拦触摸"。
  --    它画在遮罩**之上**，所以命中判断也必须排在拦截**之前**；
  --    否则它就成了"看得见、点不着" —— 那正是这一轮要消灭的东西。
  --    （按下的记录与触发放在 on_up，与普通按钮的防误触语义一致。）
  if self.busy_msg then
    local cr = self:busy_cancel_rect()
    if cr and rect_contains(x, y, cr.x, cr.y, cr.w, cr.h) then
      self.busy_cancel_press = slot
      return true
    end
  end

  local w = self:widget_at(x, y)
  -- ★ 加载中不接受触摸：免得点到还没准备好的数据上。
  --   这不是洁癖 —— "列表正在替换"的同一瞬间点到旧行的话，
  --   打开的是上一屏的内容，用户完全没法理解发生了什么。
  -- ★★ 但有一条**必须**例外（第二十二轮）：标了 always 的件。
  --   实机反馈「需要服务端调用，整个界面会卡死，等很久才能退出」。
  --   把请求挪到后台只治好了"画面冻住"；加载态如果继续吃掉**所有**触摸，
  --   用户照样退不出去 —— 那时候他只剩下长按电源键这一条路。
  --   触摸界面上有一个点不掉的窗口，比"慢"严重得多。
  --   所以【退出】这类"必须永远可达"的件标 always，其余照旧拦。
  if self.busy_msg and not (w and w.always) then return false end
  if not w then return false end
  local gest = {
    slot = slot, widget = w,
    x0 = x, y0 = y, x = x, y = y,
    dist = 0, t = self.now, opened = self.now,
  }
  self.gests[slot] = gest
  if type(w.on_down) == "function" then w:on_down(x, y, gest) end
  return true
end

function View:on_move(x, y, slot)
  slot = slot or 0
  local gest = self.gests[slot]
  if not gest then return false end
  gest.x, gest.y = x, y
  gest.t = self.now
  local dx, dy = x - gest.x0, y - gest.y0
  local d = math.sqrt(dx * dx + dy * dy)
  -- ★ dist 只记**最大值**：手指抖来抖去又抖回起点附近时，如果按
  --   "当前离起点的距离"来算，一次明显的拖动会被判回"没动过"，
  --   于是松手就点开了行 —— 那正是要防的事。
  if d > gest.dist then gest.dist = d end
  if type(gest.widget.on_move) == "function" then
    gest.widget:on_move(x, y, gest)
  end
  return true
end

function View:on_up(x, y, slot)
  slot = slot or 0

  -- ★★ 第二十四轮：加载态【取消】—— 松手时手指还在按钮里才触发。
  --    与普通按钮一致（防"手指划过就算点了"）。
  --    ★ 取消回调是宿主给的，用 pcall 兜一层：这条通路在触摸分发的最前面，
  --      它抛异常会一路炸到 input，比"这一次没取消成功"严重得多。
  if self.busy_cancel_press == slot then
    self.busy_cancel_press = nil
    local cr = self:busy_cancel_rect()
    if cr and rect_contains(x, y, cr.x, cr.y, cr.w, cr.h) then
      local fn = self.busy_cancel and self.busy_cancel.on_activate
      if fn then pcall(fn) end
    end
    return true
  end

  local gest = self.gests[slot]
  -- ★ 先摘掉再回调：回调里如果又触发一次 on_up（宿主重入）也不会重复处理。
  self.gests[slot] = nil
  if not gest then return false end
  gest.t = self.now
  if type(gest.widget.on_up) == "function" then
    gest.widget:on_up(x, y, gest)
  end
  return true
end

--- 手势作废（设备被拔 / SYN_DROPPED / 切界面）。不传 slot 就全部作废。
--  ★ 这条通路必须有：正在拖动的手势如果没人告诉它"结束了"，
--    列表会永远停在"手还按着"，惯性也不跑 —— 看起来就是界面卡死。
function View:on_cancel(slot)
  if slot == nil then
    local all = self.gests
    self.gests = {}
    for s, gest in pairs(all) do
      if gest.widget and type(gest.widget.on_cancel) == "function" then
        gest.widget:on_cancel(s, gest)
      end
    end
    return
  end
  local gest = self.gests[slot]
  self.gests[slot] = nil
  if gest and gest.widget and type(gest.widget.on_cancel) == "function" then
    gest.widget:on_cancel(slot, gest)
  end
end

-- ---------------------------------------------------------------------------
-- update
-- ---------------------------------------------------------------------------
function View:update(dt)
  dt = dt or 0
  self.now = self.now + dt
  for _, w in ipairs(self.widgets) do
    if type(w.update) == "function" then w:update(dt) end
  end
  -- toast 过期（第二十八轮：就地压缩，不建 keep 表 —— 每帧建一张
  --   只为了删几个过期项，纯给 GC 找活；toast 通常 0~3 个，压缩无感）
  local ts = self.toasts
  if #ts > 0 then
    local j = 0
    for i = 1, #ts do
      if self.now < ts[i].until_ then
        j = j + 1
        ts[j] = ts[i]
      end
    end
    for i = #ts, j + 1, -1 do ts[i] = nil end
  end
end

function View:toast(text, seconds)
  if text == nil then return end
  seconds = seconds or 2.2
  self.toasts[#self.toasts + 1] = {
    text = tostring(text), until_ = self.now + seconds, born = self.now,
  }
  -- 只留最近 3 条，多了会叠成一坨看不清
  while #self.toasts > 3 do table.remove(self.toasts, 1) end
end

function View:current_toast() return self.toasts[#self.toasts] end
function View:toast_count()   return #self.toasts end

function View:set_status(text) self.status = text end
function View:get_status() return self.status end

function View:set_busy(msg, opts)
  local m = msg or "载入中…"
  -- ★★ 第二十四轮：cancel 必须在下面那个 early-return **之前**处理。
  --    任务泵在等待期间每帧都用**同一个文案**调 set_busy；
  --    放在后面的话，第二次调用就被 return 掉，而"这一屏有没有取消按钮"
  --    恰恰要在第二次之后才成立 —— 于是按钮永远出不来。
  if type(opts) == "table" and opts.cancel then
    self.busy_cancel = {
      label = opts.cancel_label or "取消",
      on_activate = opts.cancel,
    }
  end
  -- ★★ 第二十二轮：已经在加载态里，就**只更新文案**，不再作废手势。
  --
  --   为什么必须这样：任务泵在"等后台结果"期间**每一帧**都会 set_busy
  --   刷新那句「已等待 N 秒」（秒数每帧都在变）。原来每次进来都
  --   on_cancel()，于是用户刚按下的【退出】被当场作废 —— 他永远等不到
  --   on_up，界面上就是"按钮点不动"。实机那句「等很久才能退出」有
  --   一半是这里造成的，光把请求挪到后台治不了。
  --
  --   作废手势的初衷是"这一屏的按钮位置马上要变，别让还没松开的手
  --   在变化之后触发按钮" —— 那件事只在**进入**加载态的那一次发生。
  if self.busy_msg == m then return end
  if not self.busy_msg then
    self.busy_since = self.now
    -- ★ 刚**进入**加载态：这一次没有 cancel 就把残留清掉，
    --   否则上一屏的取消按钮会跟着带过来（点下去取消的是别人的任务）。
    if not (type(opts) == "table" and opts.cancel) then
      self.busy_cancel = nil
    end
    self:on_cancel()
  end
  self.busy_msg = m
end

function View:clear_busy()
  self.busy_msg = nil
  self.busy_cancel = nil
  self.busy_cancel_press = nil
end
function View:is_busy() return self.busy_msg ~= nil end
function View:busy_seconds() return self.busy_msg and (self.now - self.busy_since) or 0 end

--- ★★ 第二十四轮：加载态【取消】按钮的矩形。
--  @return 矩形 | nil（这一屏的加载态不给取消）
--
--  为什么它**不能**做成一个普通 widget：
--    View:draw 里加载遮罩是**最后**画的，会盖住一切 widget ——
--    包括那个标了 always 的【退出】。标了 always 只保证"命中得到"，
--    但用户看不见它，看不见就等于不存在。
--    所以这颗按钮必须由 View 自己在**遮罩之后**画，并且命中判断也要
--    排在"加载态拦触摸"那条**之前**（见 on_down）。
--
--  y 用 min() 是为了竖屏（h 较小）时也不会掉出屏幕。
function View:busy_cancel_rect()
  if not self.busy_cancel then return nil end
  local w, h = 300, 84
  return {
    x = (self.w - w) / 2,
    y = math.min(self.h - 24 - h, self.h * 0.5 + 72),
    w = w, h = h,
  }
end

-- ---------------------------------------------------------------------------
-- draw
-- ---------------------------------------------------------------------------
function View:draw(g)
  g = g or (rawget(_G, "love") and _G.love.graphics)
  if not g then return false end          -- 纯逻辑环境：没有图形层就直接跳过

  setc(g, M.COLOR.bg)
  g.rectangle("fill", 0, 0, self.w, self.h)

  -- ★ 背景钩子：给"整屏要盖一张图"的界面用（阅读器）。
  --   位置很关键 —— 必须**在底色之后、标题条和 widget 之前**：
  --     * 放在底色之前 → 图被底色盖掉，什么都看不见
  --     * 放在 widget 之后 → 图会盖住工具栏按钮
  --   有了这个钩子，阅读器就不用自己另画一套命中判断
  --   （那样等于把 View 的手势归属逻辑抄第二份）。
  -- ★★ 调钩子之前，颜色必须复位成**白** —— 这是实机 bug 的修复（第十二轮）。
  --   上面刚 setc(g, M.COLOR.bg)，值是 (0.07, 0.08, 0.12)。而 LÖVE 的
  --   setColor 是**全局状态**，钩子里那句 g.draw(img, ...) 会把整张图
  --   **乘上**这个接近黑的颜色 —— 症状就是"图片解码明明成功（日志里尺寸
  --   都打出来了），屏幕上却暗得只剩轮廓"，而且图越亮反差越明显。
  --   钩子的语义是"你来画背景"，那它拿到的就应该是干净的白底默认值；
  --   至于背景底色，上面那行已经填过了，不需要靠 setColor 残留来当默认。
  if type(self.background) == "function" then
    setc(g, { 1, 1, 1, 1 })
    self.background(self, g)
  end

  if self.title then
    setc(g, M.COLOR.title_bg)
    g.rectangle("fill", 0, 0, self.w, self.title_h)
    setc(g, M.COLOR.title_fg)
    setfont(g, self.font_big)
    ppr(g, self.title, 20, 12)
  end
  if self.status then
    setc(g, M.COLOR.status_fg)
    setfont(g, self.font_small)
    pfmt(g, self.status, 0, self.title_h - 26, self.w - 16, "right")
  end

  for _, w in ipairs(self.widgets) do
    if type(w.draw) == "function" then w:draw(g, self) end
  end

  -- toast（贴在工具栏上方，别挡住按钮）
  local t = self:current_toast()
  if t then
    local bw, bh = self.w - 160, 52
    local bx, by = 80, self.h - self.toolbar_h - bh - 14
    setc(g, M.COLOR.toast_bg)
    g.rectangle("fill", bx, by, bw, bh, 10, 10)
    setc(g, M.COLOR.toast_fg)
    setfont(g, self.font_small)
    pfmt(g, t.text, bx + 16, by + 16, bw - 32, "left")
    -- 剩余时间条：让"还有多久消失"可见
    local life = math.max(0.001, t.until_ - t.born)
    local p = 1 - (t.until_ - self.now) / life
    if p < 0 then p = 0 end
    if p > 1 then p = 1 end
    setc(g, M.COLOR.bar)
    g.rectangle("fill", bx, by + bh - 4, bw * p, 3, 2, 2)
  end

  -- 加载态：必须盖住全部；输入那一侧已经拦了，这里只是让人看见
  if self.busy_msg then
    setc(g, M.COLOR.busy_bg)
    g.rectangle("fill", 0, 0, self.w, self.h)
    local cy = self.h * 0.5
    setc(g, M.COLOR.busy_fg)
    setfont(g, self.font_mid)
    pfmt(g, self.busy_msg, 0, cy - 46, self.w, "center")
    -- 不确定进度条：一段来回走的色块（不需要知道总进度）
    local bw2 = self.w * 0.5
    local bx2 = (self.w - bw2) / 2
    setc(g, M.COLOR.bar_bg)
    g.rectangle("fill", bx2, cy + 8, bw2, 6, 3, 3)
    local span = bw2 * 0.28
    local ph = (math.sin(self.now * (2 * math.pi / 1.4)) + 1) * 0.5
    setc(g, M.COLOR.busy_bar)
    g.rectangle("fill", bx2 + (bw2 - span) * ph, cy + 8, span, 6, 3, 3)
    setc(g, M.COLOR.status_fg)
    setfont(g, self.font_small)
    pfmt(g, string.format("已等待 %.1f 秒", self.now - self.busy_since),
         0, cy + 30, self.w, "center")

    -- ★★ 第二十四轮：【取消】画在遮罩**之上**。
    --    遮罩是全屏的，它盖住了一切 widget —— 包括标了 always 的【退出】。
    --    "看得见才点得到"：加载态里如果没有一个可见的出口，就等于没有出口。
    local cr = self:busy_cancel_rect()
    if cr then
      -- 外圈强调色 + 内块按钮底色。用两个实心矩形而不是 line 模式：
      -- 测试里的假 graphics 不一定有 setLineWidth / "line"。
      setc(g, M.COLOR.btn_accent)
      g.rectangle("fill", cr.x - 3, cr.y - 3, cr.w + 6, cr.h + 6, 12, 12)
      setc(g, M.COLOR.btn)
      g.rectangle("fill", cr.x, cr.y, cr.w, cr.h, 10, 10)
      local fh = 30
      if self.font_mid and self.font_mid.getHeight then
        local okh, hh = pcall(self.font_mid.getHeight, self.font_mid)
        if okh and tonumber(hh) then fh = tonumber(hh) end
      end
      setc(g, M.COLOR.btn_fg)
      setfont(g, self.font_mid)
      pfmt(g, self.busy_cancel.label, cr.x, cr.y + (cr.h - fh) / 2, cr.w, "center")
    end
  end

  return true
end

-- ---------------------------------------------------------------------------
-- 底部工具栏：均分几个大按钮
-- ---------------------------------------------------------------------------
--- 在底部工具栏里均分放几个大按钮
--  @param specs { {id=,label=,sublabel=,on_activate=,enabled=,activate_on=}, ... }
--  @return 按钮数组（已经 add 进 view）
--  ★ 均分 + 大尺寸是刻意的：让用户**不用瞄准**。
--    掌机是双手持着的，拇指精度远不如鼠标。
function M.toolbar_buttons(view, specs)
  local n = #specs
  local gap = 10
  local total_w = view.w - 20
  local bw = math.floor((total_w - gap * (n - 1)) / n)
  local bh = view.toolbar_h - 16
  if bh < MIN_BUTTON_H then bh = MIN_BUTTON_H end
  local by = view.h - view.toolbar_h + 8
  -- ★ 高度被抬上来之后，可能顶出下屏 —— 往上挪，绝不允许按钮跑到屏幕外。
  --   （"按钮有一半在屏幕外"是触摸界面上最让人恼火的 bug 之一：
  --     看得见、按不着，而且用户会以为是自己没点准。）
  if by + bh > view.h then by = view.h - bh end
  local out = {}
  for i, s in ipairs(specs) do
    local b = M.button{
      id = s.id, label = s.label, sublabel = s.sublabel,
      x = 10 + (i - 1) * (bw + gap), y = by, w = bw, h = bh,
      on_activate = s.on_activate,
      enabled = s.enabled,
      activate_on = s.activate_on,
      accent = s.accent,
      slop = s.slop,
    }
    view:add(b)
    out[i] = b
  end
  return out
end

return M
