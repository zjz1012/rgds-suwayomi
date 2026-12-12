--[[
  suwayomi.lua —— Suwayomi 阅读器（应用状态机 / 纯触摸 / 界面在下屏）

  ============================================================================
  这一版要回答的问题
  ============================================================================
  前面几块已经把"能不能"解决完了：
      rgds_evdev  能不能读到触摸        —— 能（实机验证）
      rgds_screen 界面能不能画到手边    —— 能（2048x768 双屏窗口）
      ui          界面件能不能用        —— 能（165 项离线测试）
      api         服务端字段名能不能对上 —— 用"变体阶梯"兜住（208 项）
      imagecache  图和缓存            —— 能（70 项）

  这一版把它们接起来，回答最后一个问题：

      **能不能在这台掌机上，用一根手指，从"打开程序"走到"看完一页漫画"？**

  所以下面每一个动作都必须能用手指完成，包括退出。

  ============================================================================
  ★★ 核心结构：状态机 + "一步一帧"的任务泵
  ============================================================================
  界面是若干**屏**（View）：boot / library / chapters / reader / fault。
  每屏自己建一套 widget（列表、工具栏、退出按钮），触摸直接转给它。

  网络那部分是本文件最要紧的设计。`socket.http` 是**阻塞**的，
  一次请求会让整个主循环停住 —— 如果在一个函数里连着发三次请求，
  用户看到的就是"卡住十几秒"，中间连个字都不出来。

  所以每个网络动作都被拆成**步骤**（step）：

      run_task{
        steps = {
          { label = "正在连接 …",     run = fn },   -- 第 1 帧：只把标签画出去
          { label = "正在读取漫画库…", run = fn },   -- 第 2 帧：真的发请求
        },
        on_done = function(app, results) ... end,
      }

  泵（_pump_task）每一帧最多推进**一个**步骤，而且**先画标签再发请求**：
  第一次遇到某个步骤时只 set_busy 就返回，于是这一帧的 draw 会把
  "正在读取漫画库…" 画到屏上；下一帧才真的去发那个阻塞请求。
  用户看到的是"在加载"而不是"死了"。

  步骤还支持 `delay`（做完上一步之后等多久再做这一步）——
  服务端在后台抓章节图时就是这种情况：第一次问它说 0 页，
  过几秒再问才有。有了 delay，等待期间界面照常刷（"已等待 N 秒"在走）。

  ★ 为什么不用 love.thread 把请求挪出去：
    能做到，但那要引一套线程间消息协议，而 imagecache 的**解码必须在主线程**
    （love.graphics.newImage 只能在主线程调）。现在这套"每帧只做一小步"
    已经把停顿压到单次请求的时长（几秒），而且每一帧都还在画。
    真正的异步留给下一轮 —— 先把"能读完一本"跑通。

  ============================================================================
  ★ 双屏：操作在下屏，信息在上屏
  ============================================================================
  上屏（DSI-1）用不了触摸，所以那里只放**只读**的东西：
  当前漫画 / 章节 / 页码 / 登录状态 / 图片缓存统计。看书的时候
  上屏显示进度，下屏显示画面 —— 这也是把浪费的面积用起来了。

  ★ 全部绘制走 View:draw(g)，阅读器的整页图走 view.background 钩子 ——
    位置正好在底色之后、widget 之前。这样阅读器**不需要自己写一套命中判断**
    （写第二套等于把 View 的手势归属逻辑抄一份，迟早跑偏）。

  ============================================================================
  ★ 为什么整个 App 做成可注入的
  ============================================================================
  网络（api）、图片（imagecache）、屏（screen）、日志（log）、落盘（write）
  全都可以从外面塞进来。于是这一层**离线可测**：
  测试里塞一个"第几次调用返回什么"的假 api，就能把
  「登录失败 -> 重试」「会话过期 -> 自动重登一次」「章节 0 页 -> 等一会儿再问」
  这些分支全部走一遍。这些分支恰恰是上机时最容易出问题、又最难复现的部分。

  ============================================================================
  环境变量
  ============================================================================
    RGDS_SERVER       服务端地址（平时写在 <程序目录>/config.txt）
    RGDS_USER/PASS    登录凭据（同一个 config.txt —— 地址和账号密码在一起）
                      ★ 旧版 server.txt / auth.txt 仍然认，但不要再新建了
    RGDS_SCREEN       auto（默认）/ dual / single
    RGDS_INPUT_KEYS   1 = 额外打开物理按键通路（默认纯触摸）
    RGDS_INTROSPECT   1 = 额外拉一份完整 GraphQL schema 存到卡上
    RGDS_SUWAYOMI_HOLD  秒，到底自动退出（安全网，默认关）
]]

local ui     = require("ui")
local api    = require("api")
local screen = require("rgds_screen")
local store  = require("store")

local M = {}

-- ---------------------------------------------------------------------------
-- 布局常量
-- ---------------------------------------------------------------------------
-- ★★★ 第十三轮：显示方向（rot）
--
--   实机把我们上一轮的判断打回来了。用户原话：
--     「双页能激活，但是整个画面没有竖过来」。
--
--   事实：物理把机子转 90°，**帧缓冲里的坐标一个都没变**（窗口还是
--   2048x768，左半上屏 / 右半下屏；触摸也还是那块屏自己的 0..1023/0..767）。
--   但那两块 1024x768 的面板在**用户眼里变成了 768x1024 的竖块**，
--   画面跟着转了 90° —— 所以"没竖过来"。
--
--   ★ 关键：这不是"把输出转一下"就能解决的，而是**要换一套逻辑布局**。
--     ❌ 横屏版式渲染完再转 90°：画面正立了，但版式还是横的，
--        一页 1126x1600 只占 397x564，面板大部分面积浪费在黑边里；
--     ✅ 按竖屏版式（768x1024）重新排版再转 90°：一页能占 720x1024，
--        面积 2.1 倍 —— "利用宽度读两页"的收益全在这里。
--
--   ★ 机子没有重力感应器（探针：/proc/bus/input/devices 里只有
--     pwrkey / gt9xx-0 / 耳机键 x2 / adc-keys / ANBERNIC keys / direct-keys，
--     没有任何 accel/gyro），所以**自动判断方向不可能**，只能给手动档位。
--
--   ★ 四档 0/90/180/270 全部实现是**刻意的**：万一旋转方向的符号推反了，
--     四档里必有一个是对的，用户自己转得出来；只做 90/270 且符号推错的话，
--     两个都是错的，用户无路可走。
--
--   rot 的含义 = 内容在帧缓冲里被旋转的角度（顺时针为正）。
--   用户把机子转 -rot 度，画面看起来就正立。
local ROTS = { 0, 90, 180, 270 }

local W, H = 1024, 768          -- 当前方向下"一块屏"的**逻辑**尺寸（下屏本地坐标）

--- 双屏**逻辑**总宽（放大态要跨两块屏）。
--- ★ 竖屏时是 1536，不是 2048 —— 所以不能像以前那样在加载期算死
---   （原来那句是 `local FULL_W = W * 2`，方向一变就过期）。
local function full_w() return W * 2 end

-- 这三个列宽是"一行放几格"，必须跟着 W 走：竖屏只剩 768 宽，
-- 照抄 1024 时代的 58/30/56 会让文字横着跑出屏幕。
-- 按"可用像素 / 每格像素"反推，方向为 0 时和以前**逐字一致**（58/30/56）。
local UPPER_COLS = 58           -- 上屏信息板一行放几格
local TITLE_COLS = 30           -- 标题栏文字最多几格（右边要给按钮让位）
local TB_COLS    = 56           -- 下屏文本块一行放几格

-- ★ 必须在 apply_layout 之前声明：apply_layout 要用 CLOSE_W 反推 TITLE_COLS。
--   （Lua 的 local 是"从声明点开始可见"，写在后面的话 apply_layout 里那个
--    CLOSE_W 会解析成**全局变量**（nil），算出来的是 nan —— 不报错，只是标题宽度全错。）
local CLOSE_W, CLOSE_H = 88, 84

--- 切换逻辑布局。**必须**在改 W/H 之后同步重算所有跟宽度相关的量。
--  ★ 这里不碰 TITLE_H / TOOLBAR_H / 行高 —— 它们和方向无关。
--  ★ 三个列宽按**可用像素宽 / 每格像素**反推，这样：
--      W=1024 时算出来还是 58 / 30 / 56（和以前**逐字一致**，不是回归），
--      W=768 时自动缩到 42 / 21 / 41（照抄旧值会让文字横着跑出屏幕）。
local function apply_layout(deg)
  if deg == 90 or deg == 270 then
    W, H = 768, 1024            -- 竖屏：面板转过来之后是 768 宽 1024 高
  else
    W, H = 1024, 768
  end
  -- 上屏信息板画在 (r.x+24, w = r.w-48) 里，58 格摊 976px
  UPPER_COLS = math.floor((W - 48) / (976 / 58))
  -- 标题栏右边要给【退出】让位（原值 30 就是 (1024-88-34)/30 来的）
  TITLE_COLS = math.floor((W - CLOSE_W - 34) / 30)
  -- 下屏文本块整幅宽，56 格摊 1024px
  TB_COLS    = math.floor(W / (1024 / 56))
end

-- ★ 标题条 100 是算出来的，不是拍的：
--   右上角那个"退出"按钮高度被 ui.MIN_BUTTON_H 抬到 84（手指友好），
--   上下各留 8 像素内边距 -> 84 + 8*2 = 100。
--   设成 56 的话按钮会从标题条里"长出来"压住列表。
local TITLE_H   = 100
local TOOLBAR_H = 104

local LIST_ROW_H = 132          -- 漫画列表行高（够放大字 + 一行副标题）
local CH_ROW_H   = 120
local TB_ROW_H   = 40           -- 文本块行高

-- ★ 这个以前是加载期算死的常量（CLOSE_X = 1024 - ...）。竖屏下 W 变成 768，
--   算死的值会让【退出】按钮跑到屏幕外 —— 触摸界面上"看得见按不着"最气人。
--   改成函数，每次现算。
local function close_x() return W - CLOSE_W - 12 end

-- 阅读器：左右各留 22% 当翻页区，中间 56% 还能点（切换整页/铺满）
local FLIP_FRAC  = 0.22

-- ★ 全屏模式（第十四轮）右上角那颗"三条杠"：
--   用户原话"全屏时候在右上角增加一个半透明的三条杠小按钮提醒可以点击"。
--   为什么做小 + 半透明：全屏时工具栏整个没了，它是**唯一**能把菜单叫回来的
--   入口（等于救生圈），但又不该在看清画面时抢眼。
local HAMB_W, HAMB_H = 84, 60
-- ★ HAMB_H 只是**请求值**：ui.button 会把高度抬到 MIN_BUTTON_H（84），
--   实机上就是 84 高（这对触摸反而是好事，手指点得着）。
--   所以别拿这个常量去算"三条杠的下边缘在哪"，要看按钮自己的 b.h ——
--   否则半透明底的圆角会和实际命中区对不上。
local HAMB_Y         = 10
local HAMB_ALPHA     = 0.30
-- ★ x 必须现算：竖屏（rot 90/270）W 是 768，写死横屏的 1024 会让
--   这颗唯一的出口整颗飘到屏外 —— "看得见却点不着"。
local function hamb_x() return W - HAMB_W - 10 end

-- ★★ 退出二级确认（第十五轮）：用户原话「退出增加二级确认，避免误触」。
--   这不是可选项 —— 退出按钮在右上角，紧挨着翻页区的右上边缘，一次误触就把
--   整个应用关掉：用户得重新进 Ports 菜单、重新连接、重新翻回刚才那一页。
--   代价和"少点一下"完全不对等。
--
--   ★ 为什么做成**弹层**，而不是"同一颗按钮再点一次才生效"：
--     按钮原地改字，手指还停在原位 —— 用户见"没反应"的常见反应是连点两下，
--     防误触效果接近于零。弹层把两颗按钮**搬到别处**，物理上断掉这条路。
--
--   ★ 宽度**必须现算**：竖屏版式（rot 90/270）下 W 只有 768，
--     加载期算死的 620 会把弹层顶出屏幕 —— 和 close_x / hamb_x 是同一类坑。
local CONFIRM_H      = 300
local CONFIRM_BTN_H  = 88
local CONFIRM_GAP    = 24
local CONFIRM_PAD    = 36
local CONFIRM_DIM    = 0.62                    -- 底层压暗程度
local CONFIRM_DANGER = { 0.78, 0.26, 0.28 }    -- 【退出】的警示色
local function confirm_panel()
  local pw = math.min(W - 80, 620)
  local ph = CONFIRM_H
  return math.floor((W - pw) / 2), math.floor((H - ph) / 2), pw, ph
end

local LOG_TAIL   = 40           -- 内存里留多少行日志（写报告用）

local APP_TITLE  = "Suwayomi 阅读器"

-- ---------------------------------------------------------------------------
-- 安全的小工具
-- ---------------------------------------------------------------------------
local function esc(s) return ui.esc(s) end

local function has(v) return v ~= nil and v ~= "" end

local function contains(r, x, y)
  return r and x >= r.x and x <= r.x + r.w and y >= r.y and y <= r.y + r.h
end

local function title_of(m)
  if type(m) ~= "table" then return "?" end
  return tostring(m.title or m.name or m.id or "?")
end

local function chapter_label(c, i)
  if type(c) ~= "table" then return "#" .. tostring(i) end
  local n = c.name
  if has(n) then return tostring(n) end
  if c.chapterNumber ~= nil then return "第 " .. tostring(c.chapterNumber) .. " 话" end
  return "#" .. tostring(i)
end

--- 这句错误是不是"会话过期/要登录"这一类
--  ★ 分开判它的价值：这类错误**自动重登一次就能好**，
--    不该让用户自己去点重试（他根本不知道点重试有用）。
local function is_auth_error(msg)
  local s = tostring(msg or "")
  if s:find("401", 1, true) or s:find("403", 1, true) then return true end
  if s:find("需要登录", 1, true) then return true end
  if s:find("登录失败", 1, true) then return true end
  if s:find("缺少凭据", 1, true) then return true end
  return false
end

local function truthy_env(name)
  local v = os.getenv(name)
  if v == nil then return false end
  v = tostring(v):lower()
  return v == "1" or v == "on" or v == "true" or v == "yes"
end

-- ---------------------------------------------------------------------------
-- App
-- ---------------------------------------------------------------------------
local App = {}
App.__index = App
M.App = App

--- 造一个阅读器
--  @param opts {
--      server    = "http://…"          服务端地址（已去掉末尾 /）
--      server_src= 这个地址是从哪读来的（config.txt / server.txt（旧）/ 环境变量），
--                  只进报告 —— 用来回答"我改了文件怎么不生效"
--      fonts     = { big=, mid=, small= }
--      api       = 可注入（默认 api.new{base=server, log=log}）
--      images    = 可注入（默认 imagecache.new{dir=<root>/cache, log=log}）
--      ui        = 可注入（默认就是 ui 模块）
--      screenmod = 可注入（默认 rgds_screen）
--      log       = function(line)
--      write     = function(fname, content) -> 写入的位置列表（默认 store.write_everywhere）
--      input_mode= "touch" / "touch+keys"（只进报告）
--      introspect= true 时额外拉一份完整 schema
--  }
function M.new(opts)
  opts = opts or {}
  local app = setmetatable({}, App)

  app.opts      = opts
  app.ui        = opts.ui or ui
  app.screenmod = opts.screenmod or screen
  -- ★★ 第十五轮：不再用"内置默认地址"兜底。没配置就是 nil，
  --   由 start() 直接进配置引导屏 —— 而不是拿一个连不上的地址去撞，
  --   让用户对着"连接失败"猜自己哪里做错了。
  app.server    = opts.server
  -- ★ 只进报告（见 report_text 的「配置来源」那行）
  app.server_src = opts.server_src
  app.fonts       = opts.fonts or {}
  app.fonts_desc  = opts.fonts_desc  or "字体：未提供"
  app.fonts_short = opts.fonts_short or "?"

  app.write     = opts.write or store.write_everywhere
  app.clear_session = opts.clear_session or store.clear_session
  app.input_mode = opts.input_mode or "touch"
  -- ★ 不能写成 `(opts.introspect ~= nil) and opts.introspect or 环境变量`：
  --   opts.introspect == false 时 `true and false or X` 会得到 X，
  --   于是"显式关掉"变成"看环境变量" —— 一个典型的 or 短路陷阱。
  if opts.introspect ~= nil then
    app.introspect_flag = opts.introspect and true or false
  else
    app.introspect_flag = truthy_env("RGDS_INTROSPECT")
  end

  app.t         = 0            -- 自己的时钟（不读 love.timer —— 离线测试要确定性）
  app.logs      = {}
  -- ★★ 第二十六轮：让 GC 定期走一小步。
  --    全项目此前**一次 collectgarbage 都没有** —— 解出来的纹理什么时候还
  --    完全由 GC 说了算，而"记账上限 96 MB"只是估计，恰好还没回收时
  --    实际占用高于它。第二十三轮实机"越翻越卡"就是这一族。
  --  ★ 用 "step" 不用 "collect"：后者是全停顿，掌机上就是一次掉帧；
  --    step 只做一小段，摊到每帧上用户看不见。
  --  ★ 60 帧 ≈ 每秒一次；gc_interval = 0 可关（离线测试要确定性时）。
  --  ★ gc_fn 可注入：测试要断言"到底调了几次、用的是哪个模式"。
  app.frame_n     = 0
  app.gc_steps    = 0
  app.gc_interval = tonumber(opts.gc_interval) or 60
  app.gc_fn       = opts.gc_fn or collectgarbage
  app.state     = "boot"
  app.view      = nil
  app.task      = nil
  app.quit_at   = 0

  -- ★★ 退出二级确认（第十五轮）：非 nil = 正在问"真的要退出吗"。
  --   存成一个表 { ok_label=, cancel_label=, on_ok= } ——
  --   以后别的危险操作（清缓存、删档）能复用同一层，不必再写一个弹窗。
  app.confirm      = nil
  -- 按下时落在哪颗按钮上（nil / "ok" / "cancel"）。
  -- ★ 松手时必须和按下时是**同一颗**才算数：手指滑出去再松手 = 反悔。
  --   这是触摸界面的共同约定，也是防误触的最后一道。
  app.confirm_down = nil
  app.report_written = 0

  app.mangas    = nil
  app.chapters  = nil
  app.manga     = nil
  app.chapter   = nil
  app.pages     = nil
  app.page      = 1
  app.page_mode = "fit"        -- "fit"（整页）/ "width"（铺满宽度 + 上下拖）
  -- ★ 双页阅读（第十二轮）+ 显示方向（第十三轮）：
  --   两块屏各一页 —— 但**只有把机子横过来**，两块屏才是左右并排、
  --   才有"跨页"可言；竖着拿是上下各一页。而横过来之后画面是侧倒的，
  --   所以必须靠 rot 把版式一起转过来（详见文件头 "显示方向" 那一节）。
  --
  --   ⚠️ 第十二轮这里写过一句"不需要任何旋转适配" —— 那是**错的**，
  --     实机反馈「双页能激活，但是整个画面没有竖过来」把它推翻了。
  --     坐标不用改是对的；"所以内容不用重排"是错的，两件事不是一回事。
  app.two_page  = true
  app.zoom      = false        -- 放大：把触摸屏那一页铺满整块逻辑全宽
  app.zoom_page = nil          -- 放大的到底是哪一页

  -- ★★ 显示方向：0 / 90 / 180 / 270（内容在帧缓冲里被转的角度）
  --   作用范围是**全程**（书架 / 章节 / 阅读器 / 放大态一起转），
  --   所以"转一次就能横着拿到底"，不用每进一屏再转一次。
  app.rot       = 0
  -- ★ 右起（日漫原版）：奇数页码在右、偶数在左，第 1 页单独占右边。
  --   这是用户在方案里选的（"小页码在右（日漫右起）"）。
  --   要改回左起只需把这里设成 false —— 但配对规则是跟着变的，见 spread()。
  app.rtl       = true

  -- ★★ 全屏（第十四轮）：藏掉标题条 + 工具栏，把整块屏让给画面。
  --   只在**阅读器**生效（用户在方案里选的"只在阅读器"）——
  --   书架/章节列表本来就没有"画面"，藏了只会让人找不到按钮。
  app.immersive = false

  apply_layout(app.rot)        -- ★ 必须调：W/H 是模块级状态，会被上一个 App 改过
  app.pan_y     = 0
  -- ★ 横向滚动量：放大态用 1:1 原始像素时，**宽的一边也会超出屏幕**
  --   （1126 宽的页在 768 宽的屏上溢出 358px）。以前只有 pan_y，
  --   结果是"放大后右边看不见、而且怎么拖都不动"。
  app.pan_x     = 0
  app.pan_drag  = {}
  app.last_touch = nil
  app._auth_retried = false
  app.last_error = nil
  app.schema    = nil

  app.log_fn    = opts.log or function() end
  app.api       = opts.api
  app.images    = opts.images
  -- ★★ 异步网络后端（第二十二轮）：可注入（离线测试塞一个假的进去）。
  --   nil = 惰性创建真的（net_async + love.thread）；
  --   false = 明确禁用（一律走同步，等价于改造前）。
  app.async     = opts.async
  app.async_inited = false

  return app
end

-- ---------------------------------------------------------------------------
-- 日志
-- ---------------------------------------------------------------------------
function App:log(s)
  local line = tostring(s == nil and "" or s)
  self.logs[#self.logs + 1] = line
  while #self.logs > LOG_TAIL do table.remove(self.logs, 1) end
  -- ★ 日志里混着服务端返回的原文，随时可能带 `%`。
  --   所以 pcall 包住：万一注入的 log 用 string.format 拼串，
  --   也不能让"打一条日志"把整个程序带崩。
  pcall(self.log_fn, line)
  return line
end

function App:api_client()
  if self.api then return self.api end
  self.api = api.new{ base = self.server, log = function(s) self:log("[api] " .. tostring(s)) end }
  return self.api
end

function App:image_cache()
  if self.images then return self.images end
  local ok, mod = pcall(require, "imagecache")
  if not ok or not mod then
    self:log("!! imagecache 加载失败：" .. tostring(mod))
    return nil
  end
  local dir = (store.root() or "/tmp") .. "/cache"   -- launch.sh 已经 mkdir -p 了
  -- ★★ 图片端点也**要认证**。实测（本机 192.168.1.100:4567）：
  --      带 Authorization -> 200 image/jpeg
  --      不带             -> 401 text/plain
  --    认证头只活在 api 客户端里，imagecache 不该认识 api，
  --    所以这里借一个"按需取头"的函数给它。
  local function auth_headers()
    local cl = self:api_client()
    if not cl then return nil end
    if cl.auth_header then return { ["Authorization"] = cl.auth_header } end
    if cl.cookie then return { ["Cookie"] = cl.cookie } end
    return nil
  end
  -- ★★ 第二十二轮：把后台线程借给图片下载（同一批 worker，不另起炉灶）
  local back = self:net_async()
  local dl = nil
  if type(back) == "table" and back.available then
    local okb, av = pcall(back.available, back)
    if okb and av then dl = back end
  end
  self.images = mod.new{
    dir = dir,
    -- ★ 每帧最多**解码** 1 张 —— "大彩图卡顿"的闸门就在这个数字上。
    --   原来图省事写 1，但那时一次解码还带着同步下载；
    --   现在下载在后台，这一张就是纯粹的解码预算。
    budget = 1,
    -- ★ 每帧最多提交 2 个下载（提交本身不阻塞，只为不让队列顺序失效）
    submit_budget = 2,
    -- ★★ 第二十三轮：纹理内存的**字节上限**。
    --    原来只有"最多 24 张"，而 720x4200 的长条图一张就是 12 MB
    --    （24 张 = 290 MB），掌机的内存和 GPU 共享，于是"整个系统很卡"。
    --    96 MB 是按"够放一屏 + 前后几页"定的：普通页约 26 张，
    --    长条图约 7 张 —— 越界就丢最旧的。
    max_bytes = 96 * 1024 * 1024,
    -- ★★ 第二十六轮：**磁盘**上限（第二十五轮体检的 P1）。
    --    cache/ 原来只写不删，读过的每一页都留一份 jpg ——
    --    卡被写满之后 io.open(..., "w") 全部静默返回 nil，
    --    于是会话/书架/设置一起存不下去，用户看到的是「登录怎么又失效了」。
    --    512 MB 够放几本读过的书，平时不打扰（只在启动后清一次）。
    disk_max_bytes = 512 * 1024 * 1024,
    headers = auth_headers,
    async_downloader = dl,
    -- ★★ 异步没生效时，每张图都是**主线程同步**去拿的 ——
    --    这时候 8 秒的超时就是 8 秒不动的画面，一页一页叠起来
    --    就是"图片队列加载中，然后整个系统很卡"。
    --    所以异步不在时把单张超时砍一半：宁可早报错，不要长冻住。
    --    （异步生效时下载在后台，超时长短无所谓，保持 8 秒。）
    timeout = dl and 8 or 4,
    log = function(s) self:log(tostring(s)) end,
  }
  -- ★★ 解码自检：这一层失败时屏幕上永远是同一句"图片加载失败"，
  --    真因却有六种可能。开机先问一次"解码这条路通不通"，写进日志和报告。
  -- ★ 这里**不能**写 `mod.selfcheck and mod.selfcheck() or "…"`：
  --   自检"通过"时返回的是 nil，会被 `or` 那一半当成"没有 selfcheck"，
  --   于是成功也报成失败。Lua 的 and/or 短路当默认值时，nil 是合法结果。
  local why
  if mod.selfcheck then
    why = mod.selfcheck()
  else
    why = "imagecache 没有 selfcheck"
  end
  self.decode_selfcheck = why or "通过（字节→FileData→newImageData）"
  self:log("[img] 解码自检：" .. self.decode_selfcheck)
  return self.images
end

-- ---------------------------------------------------------------------------
-- ★★ 异步网络（第二十二轮）
-- ---------------------------------------------------------------------------
-- 实机两个 bug 的根子都在"请求在主线程里同步跑"：
--     「需要服务端调用，整个界面会卡死，等很久才能退出」
--     「彩图很大的，加载时候感觉加载几页会卡」
-- 这一层把请求交给后台线程，主线程每帧只做两件很轻的事：
--     poll()  收 worker 回件
--     resume  推进挂起的协程
--
-- ★ 自检不过就返回 nil —— 那时 net.lua 会照着老路同步发请求，
--   行为与改造前完全一致。**宁可慢，不可废**：掌机上没法调试。
function App:net_async()
  if self.async_inited then return self.async end
  self.async_inited = true

  local back = self.async
  if back == nil then
    local ok, mod = pcall(require, "net_async")
    if ok and mod then
      -- ★★ 第二十三轮：把"面包屑文件"的路径交给它。
      --    worker 跑在另一个 Lua state 里，这条路径是**唯一**一条
      --    跟 channel 无关的回传通道 —— 通道不通时全靠它说清死在哪。
      local wp
      local okw, wpath = pcall(store.log_path, "net_async_worker")
      if okw then wp = wpath end
      back = mod.new{
        log = function(s) self:log(tostring(s)) end,
        worker_log = wp,
      }
    else
      self:log("!! net_async 加载失败：" .. tostring(mod))
      back = false
    end
  end

  if back and back.probe then
    local okp, why = back:probe()
    self.async_why = okp and "通过" or tostring(why)
  elseif back then
    self.async_why = "注入的后端没有 probe（当作可用）"
  else
    self.async_why = "已禁用（opts.async == false）"
  end
  self.async = back

  -- ★ 接到 net 上：api.lua 那条调用链上一个 pcall 都没有，
  --   所以 net 这一层的 yield 能一路穿到我们的协程里，
  --   api.lua / 变体阶梯 / 六次重试那些逻辑**一行都不用改**。
  if back then
    local okn, netmod = pcall(require, "net")
    if okn and netmod and netmod.set_async then
      netmod.set_async(back)
    end
  end

  local st = back and back.stats and back:stats() or nil
  self:log("异步网络：" .. tostring(self.async_why) ..
           (st and ("，worker=" .. tostring(st.workers)) or ""))
  return self.async
end

--- 取一份"异步在等的结果"（协程挂起期间每帧来问）
function App:_take_async(id)
  local back = self.async
  if not back or type(back) ~= "table" then return nil end
  if back.take then return back:take(id) end
  return nil
end

-- ---------------------------------------------------------------------------
-- 忙碌态 / 提示
-- ---------------------------------------------------------------------------
function App:set_busy(msg, opts)
  self.busy = msg
  if self.view and self.view.set_busy then
    if msg then self.view:set_busy(msg, opts) else self.view:clear_busy() end
  end
end

--- ★★ 第二十四轮：取消"正在等一个慢请求"的任务。
--  用户原话：「服务端下载卡住，客户端应该能主动退出下载查询界面」。
--  之前**没有**这条路：加载态把触摸全拦了，而唯一标了 always 的【退出】
--  又被全屏遮罩盖住看不见 —— 于是他只剩长按电源键这一条路。
--
--  ★ 这一步**不发任何网络请求、也不等 worker 回复**：
--    只是把任务从泵里摘掉 + 清遮罩 + 丢弃在途结果。被摘掉的协程随任务
--    一起变成垃圾（没有引用），它永远等不到自己的 take。
--    也就是说"取消"是**立刻**生效的，不需要服务端配合。
--  ★ 之所以要"丢弃在途结果"：worker 那条请求还在飞，它回来时如果没人
--    认领，就会一直堆在 done 表里（见 net_async 的 poll）。
function App:cancel_task(why)
  local t = self.task
  if not t then return false end
  self.task = nil
  local back = self.async
  if type(back) == "table" and back.abandon then pcall(back.abandon, back) end
  self:set_busy(nil)
  self:log("用户取消任务：" .. tostring(t.name or "?") ..
           "（" .. tostring(why or "触摸【取消】") .. "）")
  if t.on_cancel then
    local okc, cerr = pcall(t.on_cancel, self, t)
    if not okc then self:log("!! 取消回调抛异常：" .. tostring(cerr)) end
  end
  self:toast("已取消，不再等待")
  return true
end

function App:is_busy() return self.busy ~= nil end

function App:toast(s)
  if self.view and self.view.toast then self.view:toast(s) end
  self:log("· " .. tostring(s))
end

function App:toast_ok(s)
  if self.view and self.view.toast then self.view:toast(s) end
end

-- ---------------------------------------------------------------------------
-- ★ 任务泵：一步一帧
-- ---------------------------------------------------------------------------
--- 起一个任务
--  @param task { name=, steps={ {label=, run=function(app,task), delay=}, … },
--                on_done = function(app, results, task) }
--  ★ steps 可以动态生成（比如"重试 4 次"就是 4 个步骤）——
--    这样每一次尝试都发生在**不同帧**里，界面在两次尝试之间还能刷。
function App:run_task(task)
  self.task = task
  task.i = 0
  task.shown = 0
  task.done_at = nil
  task.results = {}
  local first = task.steps[1]
  -- ★★ 第二十四轮：任务自己声明 on_cancel 时，加载态里才会出现【取消】。
  --    没声明的任务（不该被打断的）保持原样：遮罩上不给出口，
  --    但总预算那道闸门仍然管着它。
  local opts
  if task.on_cancel then
    opts = {
      cancel = function() self:cancel_task("触摸【取消】") end,
      cancel_label = task.cancel_label or "取消",
    }
  end
  self:set_busy((first and first.label) or "载入中…", opts)
  return task
end

function App:_finish_task()
  local t = self.task
  if not t then return end
  self.task = nil
  self:set_busy(nil)
  if t.on_done then
    local ok, err = pcall(t.on_done, self, t.results, t)
    if not ok then
      self:log("!! 任务收尾抛异常：" .. tostring(err))
      self:show_fault("任务收尾失败：" .. tostring(err), nil)
    end
  end
end

local unpack_ = table.unpack or unpack

--- 推进挂起的协程一步
--  @return 结果表（协程结束）| nil（还在等，本帧什么都不做）
--
--  ★ 为什么不用 pcall 包 resume：
--    ① resume 自己就返回 (ok, err)，不需要 pcall；
--    ② pcall 会挡住 yield —— Lua 5.1 里 pcall 不可跨 yield。
--       本项目跑在 LuaJIT 上（可以），但没必要把正确性押在这个差异上。
function App:_advance_coro(t)
  local args = {}

  if t.co_net then
    -- 在等一个后台请求
    local r = self:_take_async(t.co_net)
    if r == nil then return nil end        -- 还没回来：下一帧再问
    t.co_net = nil
    args = { r }
  elseif t.co_sleep_until then
    if self.t < t.co_sleep_until then return nil end
    t.co_sleep_until = nil
    args = {}
  end

  local co = t.co
  local ok, y = coroutine.resume(co, unpack_(args))
  if not ok then
    local step = t.steps[t.i]
    t.co = nil
    return { ok = false,
             err = "步骤「" .. tostring(step and step.label or t.i) ..
                   "」抛异常：" .. tostring(y) }
  end
  if coroutine.status(co) == "dead" then
    t.co = nil
    if type(y) == "table" then return y end
    return { ok = true, value = y }
  end

  -- 挂起了：记下它在等什么
  if type(y) == "table" and y.sleep then
    t.co_sleep_until = self.t + (tonumber(y.sleep) or 1)
  elseif type(y) == "table" and y.net then
    t.co_net = y.net
  else
    -- 认不出的挂起理由：当"等一帧"处理，免得整个任务永远卡在这里
    t.co_sleep_until = self.t + 0.05
  end
  return nil
end

--- 忙碌标签
--  ★★ 第二十二轮：这里**不要**再拼"已等待 N 秒"。
--     加载遮罩上那句话是由 ui.lua 的 View:draw 统一画的（它读的是 busy_since），
--     这里再拼一遍，屏幕上就会并排出现两句一模一样的"已等待"。
--     而且 busy_msg 会变成每帧都在变的状态 —— 没有意义的抖动。
--  ★ 真正让屏幕上那句话"会走"的是 View:set_busy 的改动：
--     它原来**每次**调用都重置 busy_since，而任务泵在等后台结果期间
--     **每帧**都会调它 —— 于是屏幕上永远写着「已等待 0.0 秒」。
--     对一个等待中的用户来说，"不动的秒数"就等于界面死了。
--     （实机反馈「整个界面会卡死」的一半体感来自这里。）
function App:_busy_label(t)
  local step = t.steps[t.i]
  return (step and step.label) or "载入中…"
end

--- 一个步骤跑完了：记结果、判提前收手、决定要不要收尾
function App:_step_done(t, res)
  if type(res) ~= "table" then res = { ok = true, value = res } end
  t.results[t.i] = res
  t.done_at = self.t
  t.co_started = nil
  -- ★ 提前收手：步骤回 { stop = true } 就表示"剩下的尝试不用做了"。
  --   没有这一条的话，"第 1 次就有图"这个**最常见**的情况也要把 N 次尝试全跑完
  --   —— 白等 (N-1) × PAGE_WAIT ≈ 3.6 秒才进阅读器，用户只会觉得点了没反应。
  if res.stop and t.i < #t.steps then
    t.i = #t.steps
    return self:_finish_task()
  end
  if t.i >= #t.steps then return self:_finish_task() end
end

function App:_pump_task()
  local t = self.task
  if not t then return end

  -- ★★ 第二十二轮：步骤跑在协程里。协程还活着时，这一帧只推进它 ——
  --    注意此时**界面照常画、触摸照常处理**，用户点退出是有反应的。
  if t.co then
    local res = self:_advance_coro(t)
    if res == nil then
      self:set_busy(self:_busy_label(t))
      return
    end
    return self:_step_done(t, res)
  end

  if t.i >= #t.steps then return self:_finish_task() end

  local next_i = t.i + 1
  local step = t.steps[next_i]

  -- ① 步骤之间的等待（服务端在后台抓图时用）
  local wait = tonumber(step.delay) or 0
  if wait > 0 and t.done_at and (self.t - t.done_at) < wait then
    if t.shown < next_i then
      t.shown = next_i
      self:set_busy(step.label or "载入中…")
    end
    return
  end

  -- ② ★ 先画后做：标签得先出去。
  --    第一次遇到这一步只 set_busy 就返回，下一帧才真的开始跑。
  --    （现在"跑"也已经是异步的了，但这一帧的让位仍然有用：
  --      它保证用户至少看到**这一帧**的标签，而不是等到下一次 draw 才有字。）
  if t.shown < next_i then
    t.shown = next_i
    self:set_busy(step.label or "载入中…")
    return
  end

  -- ③ 起协程（不是 pcall —— 见 _advance_coro 上方的说明）
  t.i = next_i
  t.co_started = self.t
  t.co_net, t.co_sleep_until = nil, nil
  t.co = coroutine.create(function() return step.run(self, t) end)

  local res = self:_advance_coro(t)
  if res == nil then
    self:set_busy(self:_busy_label(t))
    return
  end
  return self:_step_done(t, res)
end

-- ---------------------------------------------------------------------------
-- ★ 失败处理：会话过期自动重登一次，其它情况给出错屏
-- ---------------------------------------------------------------------------
--- @param res    { ok=false, err=… }
--  @param retry  function  —— 出错屏上【重试】按下去要重新做什么
--  @param what   string    —— 人话，写进日志/报告："读取漫画库"
function App:fail(res, retry, what)
  local msg = tostring((res and res.err) or "未知错误")

  if not self._auth_retried and is_auth_error(msg) then
    self._auth_retried = true
    self:log("会话失效（" .. msg .. "）→ 清掉会话，自动重登一次")
    local a = self:api_client()
    a.cookie, a.auth_header = nil, nil
    pcall(self.clear_session)
    if retry then retry() return end
  end

  self:show_fault(msg, retry, what)
end

-- ---------------------------------------------------------------------------
-- 显示方向（第十三轮）
-- ---------------------------------------------------------------------------
--- 把"当前方向"落到布局上，并**重建当前屏**
--  ★ 为什么必须重建：widget 的 x/y/w/h 都是**建屏那一刻**按当时的 W/H 算死的。
--    只改 W/H 不重建 = 版式还是旧的、画布已经是新的（按钮跑到屏幕外）。
--    这是"改了状态却没重建视图"这一类 bug 的典型形态，而且症状很误导：
--    看起来像"旋转后按钮全坏"，其实是按钮还留在旧坐标上。
function App:apply_rot(deg)
  self.rot = ((math.floor(tonumber(deg) or 0) % 360) + 360) % 360
  apply_layout(self.rot)
  self.pan_y = 0
  self.pan_drag = {}
  self:relayout()
  return self.rot
end

function App:is_portrait()
  return self.rot == 90 or self.rot == 270
end

function App:rot_label()
  local base = tostring(self.rot) .. "°"
  if self.rot == 90 then  return "方向 " .. base .. "（横着拿 · 上屏在右）" end
  if self.rot == 270 then return "方向 " .. base .. "（横着拿 · 上屏在左）" end
  if self.rot == 180 then return "方向 " .. base .. "（倒置）" end
  return "方向 " .. base .. "（原方向）"
end

--- 顺着 ROTS 循环到下一档（0 -> 90 -> 180 -> 270 -> 0）
function App:cycle_rot()
  local cur = self.rot or 0
  local nd  = ROTS[1]
  for i = 1, #ROTS do
    if ROTS[i] == cur then nd = ROTS[(i % #ROTS) + 1] break end
  end
  self:apply_rot(nd)
  self:log(string.format("方向：%d°（逻辑 %dx%d，%s）",
    self.rot, W, H, self:is_portrait() and "竖" or "横"))
  self:toast_ok(self:rot_label())
  return self.rot
end

--- 按当前 state 重建这一屏
--  ★ 只重建"数据已经拿到"的屏；boot / fault 走各自的兜底。
--    （show_library / show_chapters 都是拿现成的 self.mangas / self.chapters
--      建视图，**不会再发请求**，所以重建是安全的。）
function App:relayout()
  local st = self.state
  if st == "reader" and self.pages then
    self:show_reader()
  elseif st == "chapters" and self.chapters then
    self:show_chapters()
  elseif st == "library" and self.mangas then
    self:show_library()
  elseif st == "fault" then
    self:show_fault(self.last_error or "未知错误")
  else
    self:show_boot()
  end
end

-- ---------------------------------------------------------------------------
-- 全屏 + 内容区（第十四轮）
-- ---------------------------------------------------------------------------
--- 阅读器内容区的纵向范围
--  ★ 必须**现算**，不能用 TITLE_H / TOOLBAR_H 常量：全屏开关是每台 App 的
--    状态，而模块常量不会跟着变。照常量算的话全屏后画面还是被"看不见的
--    标题条"挤掉 100px —— 表现为"全屏了个寂寞"，而且极难往这上面想。
function App:content_top() return self.immersive and 0 or TITLE_H end

function App:content_h()
  if self.immersive then return H end
  return H - TITLE_H - TOOLBAR_H
end

--- 当前方向下的逻辑画布尺寸（rot 90/270 时是 768x1024，否则 1024x768）
--  ★ 对外只走这两个函数，别在别处复制 W / H 常量。
--    报告、自检、测试都要用"这一帧的真实尺寸"，而 apply_rot 会改它；
--    谁复制一份出去，谁就会在换方向之后拿着一份过期数字说得头头是道。
function App:logical_w() return W end
function App:logical_h() return H end

--- 全屏开 / 关
--  ★ 开关一变就必须**重建这一屏**：widget 的 x/y/w/h 是建屏那一刻算死的，
--    只改标志不重建 = 翻转带还留在旧位置（图铺满了，但左右点击区还是
--    "有菜单时"那一条）—— 又是"看得见、点不着"那一类。
function App:toggle_immersive()
  self.immersive = not self.immersive
  self.pan_drag = {}
  self:relayout()
  self:log(string.format("全屏：%s（内容区 h=%d/%d）",
    self.immersive and "开" or "关", self:content_h(), H))
  self:toast_ok(self.immersive and "全屏：点右上角三条杠叫回菜单" or "菜单已回来")
  return self.immersive
end

--- 放大态的缩放倍数
--  ★ 至少 1:1（图像 1 像素 = 屏幕 1 像素），图比屏窄时才铺满宽度。
--    为什么不拿"铺满宽度"当默认：一页 1126 宽的图铺满 768 只有 **0.68 倍**，
--    而双页态的整页是 0.64 倍 —— 只大 6%，用户会以为"点了放大根本没变"。
--    1:1 才是真正的"看细节"（零重采样），也是用户在方案里选的那档。
function App:zoom_scale(iw)
  if not iw or iw <= 0 then return 1 end
  local fit = W / iw
  if fit > 1 then return fit end     -- 图比屏窄：铺满宽度
  return 1.0                         -- 否则 1:1
end

--- 放大态两个方向的滚动上限（返回 max_x, max_y）
function App:zoom_pan_limit()
  local idx = self.zoom_page or self.page
  local im  = self:image_cache()
  local url = idx and self:page_url(idx)      -- ★ 只读（第二十八轮）
  local iw, ih = 0, 0
  if url and im and im.size then
    iw, ih = im:size(url)                     -- ★ size 现在直接返两个数
    iw, ih = iw or 0, ih or 0
  end
  if iw <= 0 or ih <= 0 then return 0, 0 end
  local s = self:zoom_scale(iw)
  return math.max(0, iw * s - W), math.max(0, ih * s - self:content_h())
end

--- 夹住放大态的滚动量
--  ★ 不夹的后果不是"拖过头一点"这么轻：pan 会一直累加，
--    松手后图就再也拖不回来了（越拖越远，最后只剩一片黑）。
function App:clamp_zoom_pan()
  local mx, my = self:zoom_pan_limit()
  if self.pan_x > mx then self.pan_x = mx end
  if self.pan_x < 0 then self.pan_x = 0 end
  if self.pan_y > my then self.pan_y = my end
  if self.pan_y < 0 then self.pan_y = 0 end
end

-- ---------------------------------------------------------------------------
-- 屏：公用件
-- ---------------------------------------------------------------------------
function App:new_view(title)
  return self.ui.new_view{
    w = W, h = H, title = title,
    title_h = TITLE_H, toolbar_h = TOOLBAR_H,
    fonts = self.fonts,
  }
end

--- 右上角的"退出"—— 每一屏都有，而且加在最后（在最上层，不会被别的件盖住）
--  ★ 这一条是安全底线：触摸界面上如果有一个点不掉的窗口，
--    用户就只能长按电源键。exit 必须**永远可达**。
--  ★ x 用 close_x() 现算：竖屏下 W 是 768，算死的 924 会把按钮推到屏幕外。
function App:add_close(view)
  view:add(self.ui.button{
    id = "close", label = "退出",
    x = close_x(), y = 8, w = CLOSE_W, h = CLOSE_H,
    accent = self.ui.COLOR.btn_accent,
    -- ★★ 第二十二轮：标上 always —— **加载态也点得动**。
    --   实机反馈「需要服务端调用，整个界面会卡死，等很久才能退出」。
    --   请求挪到后台之后画面是活的，但加载态照样会吃掉所有触摸，
    --   用户还是退不出去。这一条守的就是"exit 必须永远可达"。
    always = true,
    on_activate = function() self:ask_quit() end,
  })
end

--- 工具栏：把【方向】统一追加在最后
--  ★ 为什么挂在工具栏而不是标题条：
--    ① 工具栏**每一屏都有**，而方向是全程生效的 —— 横着拿的时候要能在
--       任何一屏转回来，不能只有阅读器里能转；
--    ② 标题条右上角只剩 1 个按钮的余量（【退出】）。再塞一个就得把
--       TITLE_COLS 从 30 压到 26，于是**所有屏**的标题都跟着变短 —— 不值。
function App:add_toolbar(view, specs)
  if type(specs) == "table" then
    specs[#specs + 1] = {
      id = "rot",
      label = "方向",
      sublabel = "当前 " .. tostring(self.rot or 0) .. "°",
      activate_on = "up",       -- ★ 松手才转：拖动时手指划过不该把画面转掉
      on_activate = function() self:cycle_rot() end,
    }
  end
  return self.ui.toolbar_buttons(view, specs)
end

-- ---------------------------------------------------------------------------
-- 屏：boot（启动 / 正在连接）
-- ---------------------------------------------------------------------------
function App:context_text()
  local t = {}
  t[#t + 1] = "服务端：" .. self:server_desc()
  if self.screenmod.describe then
    t[#t + 1] = "屏幕：" .. tostring(self.screenmod.describe())
  end
  t[#t + 1] = "输入：" .. tostring(self.input_mode)
  -- ★★ 第二十三轮：异步有没有生效，是"卡不卡"的总开关。
  --    实机上这一条只写在**日志**里（「[async] 自检不过：worker 没回 hello」），
  --    于是用户看到"卡死"、我们看到"日志里有一行"，两轮才把它对上。
  --    现在直接摆到屏幕上。
  t[#t + 1] = "异步：" .. tostring(self.async_why or "未初始化")
  local a = self.api
  if a then
    t[#t + 1] = "登录：" .. tostring(a.login_state or "?")
  end
  local w = self.screenmod.warning and self.screenmod.warning()
  if w then t[#t + 1] = tostring(w) end
  return table.concat(t, "\n")
end

function App:show_boot()
  local view = self:new_view(APP_TITLE)
  local tb = self.ui.text_block{
    x = 0, y = TITLE_H, w = W, h = H - TITLE_H - TOOLBAR_H,
    row_h = TB_ROW_H, cols = TB_COLS,
    text = "正在连接 Suwayomi…\n\n" .. self:context_text() ..
           "\n\n第一次连接要登录，可能慢几秒。\n" ..
           "如果一直停在这里，点下面的【重新连接】。",
  }
  view:add(tb)
  self:add_toolbar(view, {
    { id = "retry", label = "重新连接", on_activate = function() self:load_library() end },
    { id = "quit",  label = "退出",
      on_activate = function() self:ask_quit() end },
  })
  self:add_close(view)
  self.state = "boot"
  self.view = view
  return view
end

-- ---------------------------------------------------------------------------
-- 屏：fault（出错了）
-- ---------------------------------------------------------------------------
function App:show_fault(msg, retry, what)
  self.state = "fault"
  self.last_error = tostring(msg)
  self:log("!! " .. (what and (what .. " 失败：") or "失败：") .. tostring(msg))

  local view = self:new_view("出错了")
  local head = (what and (what .. " 失败")) or "操作失败"
  local tb = self.ui.text_block{
    x = 0, y = TITLE_H, w = W, h = H - TITLE_H - TOOLBAR_H,
    row_h = TB_ROW_H, cols = TB_COLS,
  }
  tb:set_text(
    head .. "\n\n" .. tostring(msg) ..
    "\n\n--- 当前状态 ---\n" .. self:context_text() ..
    "\n\n日志在 <程序目录>/logs/suwayomi.log，报告在卡的根目录。")
  view:add(tb)

  local retry_fn = retry or function() self:load_library() end
  self:add_toolbar(view, {
    { id = "back",  label = "返回库",
      on_activate = function()
        if self.mangas and #self.mangas > 0 then self:show_library()
        else self:load_library() end
      end },
    { id = "retry", label = "重试", accent = self.ui.COLOR.btn_accent,
      on_activate = function()
        -- ★ 用户明确要求重来：把"自动重登配额"还回去，这样"会话又过期了"
        --   还能再自救一次。每次都要用户点一下，所以不会自己转圈。
        self._auth_retried = false
        retry_fn()
      end },
    { id = "quit",  label = "退出",
      on_activate = function() self:ask_quit() end },
  })
  self:add_close(view)
  self.view = view
  return view
end

-- ---------------------------------------------------------------------------
-- ★★ 配置引导屏（第十五轮）：没读到服务器地址时的第一屏
-- ---------------------------------------------------------------------------
--  通用包发出去，别人第一次运行看到的就是这一屏 —— 所以它的标准不是
--  "把错误说清楚"，而是"照着做就能成"。
--
--  ★ 为什么把路径写成 `Ports/RGDS Suwayomi/config.txt` 而不是绝对路径：
--    双卡机型（TF1 系统卡 / TF2 游戏卡）都可能被前端认成 Ports 入口，
--    写死 /mnt/mmc/... 有一半概率是错的，用户照着找反而找不着。
function App:show_setup()
  self.state = "setup"
  local view = self:new_view("首次使用：先填服务器地址")
  local tb = self.ui.text_block{
    x = 0, y = TITLE_H, w = W, h = H - TITLE_H - TOOLBAR_H,
    row_h = TB_ROW_H, cols = TB_COLS,
    text =
      "还没读到服务器地址，所以没法连接。\n\n" ..
      "怎么配（不用敲命令，在电脑上改一个文本文件就行）：\n\n" ..
      "1. 把卡插到电脑上，打开这个文件：\n" ..
      "     Ports/RGDS Suwayomi/config.txt\n\n" ..
      "2. 把 server 那一行改成你的服务器地址，形如：\n" ..
      "     server = http://192.168.1.100:4567\n\n" ..
      "3. 服务器开了登录验证的话，再把 user / pass 两行填上\n" ..
      "   （账号密码就在同一个文件里，不用去别处找）\n\n" ..
      "4. 保存、把卡插回机器，重新进一次这个菜单。\n\n" ..
      "服务器地址问给你这个包的人要；\n" ..
      "或者在跑 Suwayomi 的那台电脑上查它的局域网地址。",
  }
  view:add(tb)
  self:add_toolbar(view, {
    { id = "reload", label = "重新读取", sublabel = "改完卡不用重启",
      accent = self.ui.COLOR.btn_accent,
      on_activate = function() self:reload_config() end },
  })
  self:add_close(view)
  self.view = view
  return view
end

--- 重新读一次配置（用户"改完卡就回来试"的路径）
--  ★ 有这个按钮，用户就不必为了试一个地址而反复退出重进 ——
--    而那正是最容易让人放弃的地方。
function App:reload_config()
  local base, why = store.resolve_server()
  self:log("重读配置：" .. tostring(base) .. "（来源：" .. tostring(why) .. "）")
  if not has(base) then
    self:toast_ok("还是没读到地址 —— 确认改的是 config.txt 里的 server 那一行")
    return false
  end
  local user, _pw, csrc = store.credentials()
  if user then self:log("凭据：有（" .. tostring(csrc) .. "）") end
  self.server = base
  self.server_src = why        -- ★ 【重新读取】之后来源也得跟着变
  self:toast_ok("读到服务端：" .. tostring(base))
  self:start_connect()
  return true
end

--- 服务端地址的显示文本
--  ★ 未配置时绝不能显示成 "服务端 nil" —— 那看着像程序自己的 bug，
--    而用户唯一能做的就是抄屏告诉我们，抄一个 "nil" 回来毫无信息量。
--    setup 屏、信息板、报告、连接屏都写这一行，所以统一到这里。
function App:server_desc()
  if has(self.server) then return tostring(self.server) end
  return "（未配置 —— 见 config.txt 的 server 行）"
end

-- ---------------------------------------------------------------------------
-- 网络任务：登录 + 漫画库
-- ---------------------------------------------------------------------------
--- @param auto  true = 这是【自动重登】紧接着自己再跑的那一次（不是用户点的）
--  ★★ 这一位很要紧。如果自动重登这一路也把配额还回去，
--     「401 → 清会话重登 → 还是 401 → 再重登」就成了死循环：
--     实机上的表现是 ensure_session 被调上百次、界面永远停在"正在连接"，
--     而用户只看到一个不动的加载条。这个死循环被测试抓到过（见 B5/B6）。
--     规则：**只有用户主动发起的入口**才还配额（load_library() 不带 auto，
--     以及出错屏上点【重试】），自动重登那一路绝不还。
function App:load_library(auto)
  if not auto then self._auth_retried = false end
  local a = self:api_client()

  local steps = {
    { label = "正在连接 " .. self:server_desc() .. " …",
      run = function(app)
        local ok, how = a:ensure_session()
        return { ok = ok, how = how, err = how }
      end },
    { label = "正在读取漫画库…",
      run = function(app)
        local ok, list, total, err = a:library()
        return { ok = ok, list = list, total = total, err = err }
      end },
  }

  if self.introspect_flag and type(a.introspect) == "function" then
    steps[#steps + 1] = {
      label = "正在拉取 schema（RGDS_INTROSPECT=1）…",
      run = function(app)
        local ok, schema, err = a:introspect()
        app.schema = ok and schema or nil
        return { ok = true, schema = schema, err = err }   -- 内省失败不影响看书
      end,
    }
  end

  self:run_task{
    name = "library",
    steps = steps,
    cancel_label = "取消（不等了）",
    on_cancel = function(app)
      -- ★ 回到 boot 屏：它自带【重新连接】，取消之后随时能再来。
      if app.state == "boot" then app:show_boot() end
    end,
    on_done = function(app, r)
      local s, lib = r[1], r[2]
      if not (s and s.ok) then
        return app:fail(s, function() app:load_library(true) end, "登录 / 连接")
      end
      if not (lib and lib.ok) then
        return app:fail(lib, function() app:load_library(true) end, "读取漫画库")
      end

      app.mangas = lib.list or {}
      app._auth_retried = false
      app.library_scope = a.library_scope or "library"
      app:log("漫画库：" .. #app.mangas .. " 本（服务端 total=" ..
              tostring(lib.total) .. "，来源=" .. tostring(app.library_scope) .. "）")
      -- ★★ 降级到"全站目录"必须是**响的**，不能只是日志里一行。
      --   上一次就是静默降级：书架 26 本，界面显示 14504 本，
      --   用户以为程序在读书架，实际读的是源目录 —— 点进去章节全是 0。
      if app.library_scope == "catalog" then
        app:log("!! 这次读到的是**全站目录**（inLibrary 过滤没生效），不是书架；" ..
                "目录里的书大多没初始化，点进去章节会是 0")
        app:toast("注意：读的是全站目录，不是书架")
      end
      app:show_library()
      app:snapshot()          -- ★ 第一次成功就落盘：万一后面崩了，证据还在
    end,
  }
end

-- ---------------------------------------------------------------------------
-- 网络任务：章节
-- ---------------------------------------------------------------------------
function App:open_manga(m, auto)
  if type(m) ~= "table" or m.id == nil then
    self:toast("这本没有 id，打不开")
    return
  end
  if not auto then self._auth_retried = false end    -- 见 load_library 上方的说明
  self.manga = m
  local a = self:api_client()

  self:run_task{
    name = "chapters",
    cancel_label = "取消（不等了）",
    on_cancel = function(app)
      if app.state == "library" then app:show_library() end
    end,
    steps = {
      { label = "正在读取《" .. ui.clip_text(title_of(m), 14) .. "》的章节…",
        run = function(app)
          local ok, list, total, err = a:chapters(m.id)
          return { ok = ok, list = list, total = total, err = err }
        end },
    },
    on_done = function(app, r)
      local res = r[1]
      if not (res and res.ok) then
        return app:fail(res, function() app:open_manga(m, true) end, "读取章节")
      end
      app.chapters = res.list or {}
      app._auth_retried = false
      app:log("章节：" .. #app.chapters .. " 章（total=" .. tostring(res.total) .. "）")
      app:show_chapters()
    end,
  }
end

-- ---------------------------------------------------------------------------
-- 网络任务：章节图片列表
-- ---------------------------------------------------------------------------
-- ★ 一次问不出图，就等一会儿再问 —— 服务端是**异步**抓的。
--   这里做成 4 个独立步骤（每一步带 delay），而不是在 api 里 sleep：
--   在 api 里 sleep 的话界面会连卡好几秒、一个字都不出来；
--   拆成步骤之后，每次尝试之间界面都在正常刷新（"已等待 N 秒"在走）。
--
-- ★★ 第二十三轮：再加一条**总预算**。
--    实机证据（2026-09-21 的日志 + 直接压测服务端）：
--      服务端取图片列表时会**等上游 30 秒超时**才回 500
--      （实测 ch1 page4 500/30.02s、page6 500/30.01s，源站 manwari.cc）；
--      而 11747 那本 13 章里 12 章的 pageCount = -1，
--      于是服务端回的是"0 页"—— 我们把 0 页当成"后台还在抓、值得再等"
--      （retryable=true）-> 4 次尝试 x 30 秒 = **120 秒不动的画面**。
--    用户原话：「正在取…的图片列表这里有四次尝试，尝试期间无法强制退出，
--    触摸页面锁死」。
--
--    预算的作用：不管后面还打算试几次，**整件事**最多花这么多秒。
--    它同时保住了原来的好意 —— 服务端"很快回 0 页"（后台真在抓）时，
--    每次尝试只花零点几秒 + 1.2 秒等待，4 次照样跑得完。
local PAGE_ATTEMPTS = 4
local PAGE_WAIT     = 1.2
local PAGE_BUDGET   = 20      -- 整件事的总预算（秒）
local PAGE_MIN      = 4       -- 单次至少给这么久的超时（秒）
-- ★★ 第二十四轮：**同步**兜底路径的预算。
--    异步后端没起来时（自检不过），net.lua 会退回同步实现 —— 而同步请求是
--    **不可中断**的：它阻塞在 luasocket 的 C 调用里，主线程连触摸都收不到，
--    所以【取消】按钮那时也点不动。既然中断不了，就只能**自己把最坏耗时压短**：
--    单次超时 6 秒（不是 20），而且只试 1 次（同步重试 = 纯堆积卡顿）。
local SYNC_PAGE_BUDGET = 6

function App:open_chapter(c, auto)
  if type(c) ~= "table" or c.id == nil then
    self:toast("这一章没有 id，打不开")
    return
  end
  if not auto then self._auth_retried = false end    -- 见 load_library 上方的说明
  self.chapter = c
  local a = self:api_client()
  local label = ui.clip_text(chapter_label(c, 1), 20)

  -- ★★ 第二十四轮：这次请求会不会**阻塞主线程**？
  --    异步后端没起来（自检不过）时 net.lua 会退回同步实现，而同步请求
  --    阻塞在 luasocket 的 C 调用里、连【取消】都点不动。
  --    所以同步模式下要自己把最坏耗时压短（见 SYNC_PAGE_BUDGET）。
  self:net_async()
  local syncing  = not (type(self.async) == "table" and self.async.state == "ok")
  local attempts = syncing and 1 or PAGE_ATTEMPTS
  local budget   = syncing and SYNC_PAGE_BUDGET or PAGE_BUDGET

  local steps = {}
  -- ★ 预算用尽时置真：只有"因为太慢而放弃"才会用上它，
  --   第 1 次就成功的话根本走不到那里。
  local out_of_budget = false
  for k = 1, attempts do
    -- ★ 第 1 次专门提醒一句"可能要等几秒"：章节**没下载**时服务端会当场去源站抓，
    --   实测 2.03s / 6.81s / 7.08s（超时给到 api.M.PAGES_TIMEOUT=30）。
    --   不说这一句，用户面对一个 7 秒不动的画面会以为卡死了。
    --   后面几次只是短等待，不用重复这句占地方。
    local hint = (k == 1) and "（未下载的章节要等几秒）" or ""
    steps[k] = {
      label = "正在取《" .. label .. "》的图片列表（第 " .. k .. "/" ..
              attempts .. " 次）" .. hint .. "…",
      delay = (k > 1) and PAGE_WAIT or nil,
      run = function(app, task)
        -- ★★ 总预算（第二十三轮）：见上面 PAGE_BUDGET 的说明。
        --    用 app.t（程序自己的秒表）而不是 os.time：断点续跑、
        --    离线测试里那个时钟都是可控的，而且它是**单调**的。
        task.page_t0 = task.page_t0 or app.t
        local spent = app.t - task.page_t0
        local left  = budget - spent
        if left <= PAGE_MIN then
          out_of_budget = true
          return {
            ok = false, stop = true, budget_out = true,
            err = "服务端取图片列表太慢（已等 " ..
                  string.format("%.1f", spent) .. " 秒）",
            meta = { retryable = false, upstream_timeout = true },
          }
        end
        -- retries=1：重试由**外面的步骤**负责，这样每一次尝试都落在不同帧里
        -- ★ 第 4 个返回值是 meta：服务端会顺手告诉你真实页数 / 是否已下载 / 用了什么格式，
        --   还带一个 retryable（这次失败再试有没有可能好）。
        -- ★ 单次超时 = 剩余预算（不低于 PAGE_MIN）：第一次拿到的是整个
        --   预算，正好让"服务端就是慢"这种情况在**一次**里就花完、直接收手。
        local ok, urls, err, meta = a:chapter_pages(c.id, {
          retries = 1,
          timeout = math.max(PAGE_MIN, left),
        })
        local has = (ok == true and type(urls) == "table" and #urls > 0)
        -- ★ 收手条件（两条）：
        --   ① 拿到图了 —— 后面几次尝试不用做了；
        --   ② 硬失败（超时 / 连不上 / 接口报错，retryable=false）——
        --      这种再试也不会好，而单次超时已经 30 秒了，
        --      把 4 次跑完 = 120 秒不动的画面。原来 6s 时是 24s，调大超时后
        --      这条必须补上，否则是把"出不来图"换成"卡死"。
        --   只有"服务端返回 0 页、可能还在后台抓"（retryable=true）才继续等。
        local stop = has
        if not stop and meta ~= nil and meta.retryable == false then stop = true end
        -- ★★ 第二十四轮：**同步**模式下没有第二次机会 —— 这一次就是全部。
        --   同步的循环只跑 1 步，永远走不到"下一轮的预算判断"，
        --   于是 out_of_budget 会恒为 false，on_done 就会报
        --     「服务端返回 0 页（图片可能还在后台抓取）」
        --   —— 而同步模式根本没在等任何后台，这句话会让用户继续干等。
        --   所以这里直接收手，并把 out_of_budget 立起来，
        --   让 on_done 落到"太慢 / 上游超时"那条**对症**的文案上。
        if not has and syncing then
          stop = true
          out_of_budget = true
        end
        return { ok = ok, urls = urls, err = err, meta = meta,
                 stop = stop or false }
      end,
    }
  end

  self:run_task{
    name = "chapter_pages",
    steps = steps,
    -- ★★ 第二十四轮：这是"用户最想中途放弃"的那个任务 ——
    --    服务端去上游要数据可能等满 30 秒，一套长条图又是几百 MB。
    cancel_label = "取消（不等了）",
    on_cancel = function(app)
      -- ★ 什么都不用切：这一屏本来就是章节列表，任务只是盖了一层遮罩，
      --   清掉遮罩就回到原处了（见 App:cancel_task）。
      app:log("已放弃取图片列表，回到章节列表")
    end,
    on_done = function(app, r, task)
      -- 从后往前找第一次"有图"的结果
      --   ★ 上界用 task.i 而不是 #r：提前收手时 results 只填到第 i 项，
      --     拿 #r 去数一张有洞的表是不可靠的。
      local best, last_err, last_kind
      for k = (task and task.i) or #r, 1, -1 do
        local res = r[k]
        if res and res.ok then
          if res.urls and #res.urls > 0 then best = res break end
          last_err = last_err or "服务端返回 0 页（图片可能还在后台抓取）"
        elseif res and res.err and not last_err then
          last_err = res.err
          -- ★ api 归类过的原因（source_login / upstream_timeout / graphql）
          last_kind = res.meta and res.meta.kind or nil
        end
      end

      if not best then
        -- ★★ 第二十三轮：把最可能的那条原因说清楚，并给一个**用户立刻能做**的处置。
        --    原来只报一句"拿不到图片列表"，用户除了反复点重试没有别的路 ——
        --    而这个情形（服务端去上游要数据超时）**重试一百次也不会好**。
        local msg = tostring(last_err or "拿不到图片列表")
        -- ★★ 第二十三轮（卡上日志铁证）：服务端把原因**原文**塞在 GraphQL
        --    message 里（实机原文「請在插鍵設定中登入。」）。既然知道了原因，
        --    就该给出**对症**的那一步，而不是让用户反复点重试 ——
        --      源没登录 -> 去 WebUI 的【扩展】里登录这个源
        --      上游超时 -> 在 WebUI 里先把这一本下载到服务器
        --    ★ 顺序：先认服务端**明说**的原因（更具体），再退到"太慢"这个泛化判断。
        if last_kind == "source_login" then
          msg = "服务端上的这个源**没有登录**，所以取不到图片列表。\n" ..
                "这不是掌机的问题：\n" ..
                "在 Suwayomi（电脑上的 WebUI）→【扩展】里点开这个源，\n" ..
                "按它的要求登录（有的源要填账号、有的要启用「插键」），\n" ..
                "再回来重试。\n" ..
                "服务端原话：" .. tostring(last_err)
        elseif last_kind == "upstream_timeout" then
          msg = "服务器去上游站取页**超时**了，所以拿不到图片列表。\n" ..
                "在 Suwayomi（电脑上的 WebUI）里把这一本【下载】到服务器，\n" ..
                "再从书架打开就正常了。\n" ..
                "服务端原话：" .. tostring(last_err)
        elseif out_of_budget then
          msg = "服务端取图片列表太慢，已放弃（预算 " .. budget .. " 秒）。\n" ..
                "多半是**服务器去上游站要数据时超时**了 —— 这不是掌机的问题：\n" ..
                "在 Suwayomi（电脑上的 WebUI）里把这一本【下载】到服务器，\n" ..
                "再从书架打开就正常了。"
        end
        return app:fail({ ok = false, err = msg },
                        function() app:open_chapter(c, true) end, "读取章节图片")
      end

      app.pages = best.urls
      app.pages_meta = best.meta
      app.page = 1
      app.pan_y = 0
      app.page_mode = "fit"
      -- ★ 换章节必须把放大态复位：否则新章节一进来就停在"放大某页"，
      --   而 zoom_page 是上一话的页码，很可能是越界的空号。
      app.zoom = false
      app.zoom_page = nil
      app._auth_retried = false
      local fmt = best.meta and best.meta.format
      app:log("章节 " .. tostring(c.id) .. " 拿到 " .. #app.pages .. " 张图" ..
              "（格式 " .. tostring(fmt or "未指定") .. "）")
      -- ★★ 拿到"没转成 JPEG"的页地址 = 服务端会原样吐 WebP，而本机解不了。
      --   这里提前说清楚，不要等到用户看到黑屏再排查。
      if not fmt then
        app:log("!! 页地址没带 format -> 服务端会原样吐 WebP，本机 LÖVE 解不了；" ..
                "应检查 api.M.PAGE_FORMAT 是否为 \"image/jpeg\"")
      end
      app:show_reader()
      app:want_page(1)
      app:prefetch(1)
    end,
  }
end

-- ---------------------------------------------------------------------------
-- 屏：library
-- ---------------------------------------------------------------------------
function App:show_library()
  local mangas = self.mangas or {}
  -- ★★ 标题必须随来源变：读到"全站目录"就明写出来。
  --   静默降级是这个 bug 最害人的地方 —— 数字很大看着像"库很大"，
  --   实际是源目录，点进去全是没有章节的空壳。
  local head = (self.library_scope == "catalog")
    and ("全站目录（" .. #mangas .. " 本 · 不是书架！）")
    or  ("书架（" .. #mangas .. " 本）")
  local view = self:new_view(ui.clip_text(head, TITLE_COLS))

  local list = self.ui.list{
    id = "mangas",
    x = 0, y = TITLE_H, w = W, h = H - TITLE_H - TOOLBAR_H,
    row_h = LIST_ROW_H,
    count_fn = function() return #mangas end,
    label = function(i)
      local m = mangas[i]
      if type(m) ~= "table" then return "#" .. tostring(i) end
      return ui.clip_text(title_of(m), 42)
    end,
    sublabel = function(i)
      local m = mangas[i]
      if type(m) ~= "table" then return nil end
      local parts = {}
      if m.id ~= nil then parts[#parts + 1] = "id=" .. tostring(m.id) end
      if m.unreadCount ~= nil then
        parts[#parts + 1] = "未读 " .. tostring(m.unreadCount)
      end
      if m.inLibrary == false then parts[#parts + 1] = "不在库" end
      if #parts == 0 then parts[#parts + 1] = "点一下看章节" end
      return table.concat(parts, "   ")
    end,
    on_activate = function(i)
      local m = mangas[i]
      if type(m) == "table" then self:open_manga(m) end
    end,
    empty_text = has(self.last_error)
      and ("漫画库是空的。上一次的错误：\n" .. ui.clip_text(self.last_error, 40))
      or "漫画库是空的 —— 先在 WebUI 里加几本书，或检查服务端地址",
  }
  view:add(list)
  self.list = list

  self:add_toolbar(view, {
    { id = "refresh", label = "刷新", sublabel = "重新读取",
      on_activate = function() self:load_library() end },
    { id = "up", label = "上翻", sublabel = "一屏",
      enabled = function() return list:can_page(-1) end,
      on_activate = function() list:page(-1) end },
    { id = "down", label = "下翻", sublabel = "一屏",
      enabled = function() return list:can_page(1) end,
      on_activate = function() list:page(1) end },
  })
  self:add_close(view)

  self.state = "library"
  self.view = view
  return view
end

-- ---------------------------------------------------------------------------
-- 屏：chapters
-- ---------------------------------------------------------------------------
function App:show_chapters()
  local chs = self.chapters or {}
  local mtitle = ui.clip_text(title_of(self.manga), 16)
  local view = self:new_view(ui.clip_text(mtitle .. " · " .. #chs .. " 章", TITLE_COLS))

  local list = self.ui.list{
    id = "chapters",
    x = 0, y = TITLE_H, w = W, h = H - TITLE_H - TOOLBAR_H,
    row_h = CH_ROW_H,
    count_fn = function() return #chs end,
    label = function(i)
      return ui.clip_text(chapter_label(chs[i], i), 44)
    end,
    sublabel = function(i)
      local c = chs[i]
      if type(c) ~= "table" then return nil end
      local parts = {}
      if c.chapterNumber ~= nil then parts[#parts + 1] = "第 " .. tostring(c.chapterNumber) .. " 话" end
      -- ★ 页数未知（服务端对没抓过页的章节会给 -1）要明写"未知"，
      --   不能省着不显示 —— 否则用户分不清"没页数"和"程序坏了"
      if c.pageCount ~= nil then
        parts[#parts + 1] = tostring(c.pageCount) .. " 页"
      elseif c.pages_known == false then
        parts[#parts + 1] = "页数未知"
      end
      if c.isRead == true then parts[#parts + 1] = "已读" end
      -- ★ 已下载的章节不用等源站，是"点了立刻能看"的那批，值得标出来
      if c.isDownloaded == true then parts[#parts + 1] = "★已下载" end
      if c.id ~= nil then parts[#parts + 1] = "id=" .. tostring(c.id) end
      if #parts == 0 then parts[#parts + 1] = "点一下读这一章" end
      return table.concat(parts, "   ")
    end,
    on_activate = function(i)
      local c = chs[i]
      if type(c) == "table" then self:open_chapter(c) end
    end,
    empty_text = "这一本没有章节 —— 服务端可能还没抓完，回库列表刷新一次",
  }
  view:add(list)
  self.list = list

  self:add_toolbar(view, {
    { id = "back", label = "返回", sublabel = "回漫画库",
      on_activate = function() self:back_to_library() end },
    { id = "up", label = "上翻", sublabel = "一屏",
      enabled = function() return list:can_page(-1) end,
      on_activate = function() list:page(-1) end },
    { id = "down", label = "下翻", sublabel = "一屏",
      enabled = function() return list:can_page(1) end,
      on_activate = function() list:page(1) end },
  })
  self:add_close(view)

  self.state = "chapters"
  self.view = view
  return view
end

function App:back_to_library()
  if self.mangas and #self.mangas > 0 then self:show_library()
  else self:load_library() end
end

-- ---------------------------------------------------------------------------
-- 屏：reader
-- ---------------------------------------------------------------------------
function App:page_count() return #(self.pages or {}) end

--- 是不是真的有两块屏（单屏机型上"双页"没有意义）
--  ★ 判据用 screenmod.upper_rect() 而不是"窗口宽 >= 2048"这样的数字比较：
--    以上屏矩形为准，才和"能不能往第二块屏上画东西"完全等价。
function App:dual_screen()
  local sm = self.screenmod
  if not (sm and sm.upper_rect) then return false end
  return sm.upper_rect() ~= nil
end

--- 双页阅读此刻是否**真的生效**（开着、没在放大、在阅读器里、且确实有第二块屏）
--  ★ 必须带 state == "reader" 这一条：draw_upper 是所有屏共用的，
--    少了它库屏/章节屏的上屏也会被当成"左页"去画漫画 —— 实机表现是
--    "回到书架以后，上屏还挂着一张漫画的载入占位"。
function App:two_page_active()
  return self.two_page and (not self.zoom)
     and self.state == "reader"
     and self:dual_screen()
end

--- 一次翻几页：双页一屏一对，所以是 2
function App:page_step()
  return self:two_page_active() and 2 or 1
end

-- ★★ 右起（日漫）的**配对规则**和左起不一样，不只是"左右对调"这么简单：
--      左起：(1,2) (3,4) (5,6) …
--      右起：(—,1) (2,3) (4,5) …   ← 第 1 页单独占右边，左边留空
--    这是纸本日漫的装订顺序：翻开先看到第 1 页在右，之后每跨页
--    "偶数在左、奇数在右"。所以**锚点页码也跟着变**（见 anchor_of）。
--  ★ 只改"哪块屏画哪页"是不够的：那样配对还是 (1,2)(3,4)，只是把
--    (1,2) 整对挪到右边 —— 而右起是先读右页，于是第 2 页跑到了第 1 页
--    前面，整本读反。**配对比左右更根本。**
--
--  ★ 这个开关留在这里：如果"第 1 页单独占右"不合口味（有些源里
--    第 1 页就是正文，不是扉页），把它改成 false 即可，配对回到 (1,2)。
local RTL_FIRST_PAGE_ALONE = true

--- 当前跨页显示哪两页 -> 左页, 右页（0 = 这一侧留空）
function App:spread()
  local n = self:page_count()
  local a = self.page or 1
  local lo
  if self.rtl then
    if RTL_FIRST_PAGE_ALONE and a <= 1 then
      lo = 0                      -- 第 1 页单独在右
    else
      lo = (a % 2 == 0) and a or (a - 1)   -- 偶数在左、奇数在右
      if lo < 1 then lo = 1 end
    end
  else
    lo = (a % 2 == 1) and a or (a - 1)     -- 奇数在左、偶数在右
    if lo < 1 then lo = 1 end
  end
  local left, right = lo, lo + 1
  if left  > n then left  = 0 end
  if right > n then right = 0 end
  return left, right
end

--- 把任意页码"吸附"到它所在那一跨页的锚点上
--  锚点 = 那一跨页里**先读到**的那一页（右起是右页，左起是左页）。
--  ★ 这一步不能省：翻页一次跨 2 页，锚点如果不规范化，
--    "上一页/下一页"可能把同一跨页又显示一遍（点两次才动一下）。
function App:anchor_of(page)
  local n = self:page_count()
  local p = page or 1
  if p < 1 then p = 1 end
  if n > 0 and p > n then p = n end
  if self.rtl then
    if RTL_FIRST_PAGE_ALONE and p <= 1 then return 1 end
    if p % 2 == 1 then return p end
    if p + 1 <= n then return p + 1 end
    return p                       -- 末尾落单的偶数页：它自己就是锚点
  end
  if p % 2 == 0 then p = p - 1 end
  if p < 1 then p = 1 end
  return p
end

--- 上屏 / 下屏 各自画第几页（0 = 这一侧留空）
--  ★ 「哪块屏在用户左边」**取决于转向，不是固定值**：
--      rot 90 （内容顺时针转 = 机子是**逆时针**转的）
--             -> 机子的"上"转到用户左边 -> 上屏落在用户**左**侧
--      rot 270（内容逆时针转 = 机子是**顺时针**转的）
--             -> 机子的"上"转到用户右边 -> 上屏落在用户**右**侧
--      rot 0 / 180 -> 两块屏是上下关系，没有左右之分
--                                （沿用"上屏 = 先读到的那页"）
--  ★ 这条同时修掉一个真 bug：第十二轮的 draw_page 和 draw_upper_page
--    **都用 self.page**，于是双页时两块屏画的是**同一页**。
function App:panel_pages()
  local left, right = self:spread()
  if self.rot == 270 then
    return right, left            -- 上屏在右：上屏拿"右页"
  end
  return left, right
end

--- 上屏在用户眼里叫"哪一侧"（画在它自己的标题/状态条上）
--  ★ 不写死"左页"：rot 270 时上屏在右边，写"左页"会正好说反 ——
--    而这块屏**摸不到**，用户唯一能判断"这是哪一页"的线索就是这行字。
function App:upper_side_label()
  if self.rot == 270 then return "上屏 · 右页" end
  if self.rot == 90  then return "上屏 · 左页" end
  return "上屏 · 先读的那页"
end

--- 当前"正在看"的那一页（放大态看的是 zoom_page）
function App:current_page()
  if self.zoom and self.zoom_page then return self.zoom_page end
  return self.page
end

--- 标题变了就同步 —— 标题里带着页码/页数/章节，任何一种换页都要刷。
--  集中成一个函数，免得五个换页入口里漏掉一个（那就成了"页码条卡住不动"）。
function App:sync_title()
  if self.view and self.view.title ~= nil then
    self.view.title = self:reader_title()
  end
end

function App:reader_title()
  local n = self:page_count()
  local left_txt
  if self:two_page_active() then
    -- ★ 双页时写"第 3-4/183 页"，而且**两侧哪页留空也要能看出来**
    --   （右起时第 1 页是单独占右边、左起时末尾奇数页单独占左边）。
    local a, b = self:spread()
    if a > 0 and b > 0 then
      left_txt = "第 " .. a .. "-" .. b .. "/" .. n .. " 页"
    elseif b > 0 then
      left_txt = "第 " .. b .. "/" .. n .. " 页"
    else
      left_txt = "第 " .. a .. "/" .. n .. " 页"
    end
    if self.rtl then left_txt = left_txt .. "（右起）" end
  else
    left_txt = "第 " .. tostring(self:current_page()) .. "/" .. n .. " 页"
  end
  local left = left_txt
  if self.zoom then
    left = left .. "（放大）"
  elseif self.page_mode == "width" and not self:two_page_active() then
    left = left .. "（铺满）"
  end
  local ch = self.chapter and chapter_label(self.chapter, 1) or ""
  if #ch > 0 then left = left .. "  " .. ch end
  return ui.clip_text(left, TITLE_COLS)
end

function App:show_reader()
  -- ★ state 必须**先**设：reader_title() 里的双页判定带着 state == "reader"。
  --   反过来的话，标题会按单页格式算一次（"第 1/3 页"），而画面上明明是
  --   并排两页 —— 一个只在标题上露出马脚的顺序 bug。
  self.state = "reader"
  -- ★ 全屏时 title 传 nil：View 就是靠 `if self.title` 决定画不画标题条的
  --   （见 ui.lua 的 View:draw），所以"不传标题" = "不画标题条"，
  --   顺带 sync_title() 也不会再往一个全屏界面上写页码。
  --  ★★ 千万别写成 `self.immersive and nil or self:reader_title()`：
  --     Lua 的 `a and b or c` 当 b 为 nil 时**必然**落到 c（"nil or x = x"），
  --     于是这个"三元表达式"永远拿不到 nil —— 全屏时标题条照样画，
  --     症状是"全屏了但顶上一整条还在"，恰恰是全屏最该消掉的东西。
  local title = nil
  if not self.immersive then title = self:reader_title() end
  local view = self:new_view(title)
  local top = self:content_top()
  local area_h = self:content_h()
  local flip_w = math.floor(W * FLIP_FRAC)

  -- ① 左右两个透明翻页区（★ 必须**先**加：后加的在上层，
  --    而中间那块要比它们晚加，否则中间被左右盖住、点不到）
  --    ★ ghost：整页漫画就在底下，画个实心块就把图挡了
  local left = self.ui.button{
    id = "flip_prev", label = "", ghost = true,
    x = 0, y = top, w = flip_w, h = area_h,
    on_activate = function() self:goto_page(-1) end,
  }
  local right = self.ui.button{
    id = "flip_next", label = "", ghost = true,
    x = W - flip_w, y = top, w = flip_w, h = area_h,
    on_activate = function() self:goto_page(1) end,
  }
  view:add(left)
  view:add(right)

  -- ② 中间：整页 / 铺满 切换（松手才触发，所以拖动不会误切）
  self.reader_mid_rect = { x = flip_w, y = top, w = W - flip_w * 2, h = area_h }
  local mid = self.ui.button{
    id = "mid", label = "", ghost = true,
    x = self.reader_mid_rect.x, y = top, w = self.reader_mid_rect.w, h = area_h,
    activate_on = "up",
    -- ★ 动作交给 on_reader_mid_tap 分派：双页→放大 / 放大→退回 / 单页→切铺满。
    --   之前这里直连 toggle_page_mode，"点中间放大"根本无从挂上去。
    on_activate = function() self:on_reader_mid_tap() end,
  }
  -- ★ 中间那块**不画任何东西**（覆盖掉 ghost 的"按住变蓝"）。
  --   ghost 按钮按住时会铺一层不透明的 btn_press，而这块有 573x564 ——
  --   一整片蓝色会把漫画整个盖住，正好在最需要看的时候。
  --   这块区域的作用就是"能点 + 能拖"，不需要可见反馈。
  mid.draw = function() end
  view:add(mid)

  -- ③ 底部工具栏（第十四轮改成二选一：全屏时不建按钮，非全屏时才建）
  --   ★ enabled 一律用 current_page() 而不是 self.page：放大态看的是 zoom_page，
  --     拿 self.page 判会出现"明明还没到最后一页、下一页却灰着"这种事。
  --   ★★ 这里**只能有一份** add_toolbar。上一轮曾在 if 之外无条件加过一次，
  --      结果全屏时工具栏被加了两遍（id 撞车、按钮叠着画），
  --      症状是"全屏以后按钮还在" —— 看着像分支没生效，其实是重复调用。
  if self.immersive then
    -- ★ 全屏：工具栏按钮**一个都不加**（而不是"加了不画"）——
    --   加了不画的话它们照样能被点到，等于屏底埋了一排看不见的按钮；
    --   在"点哪都能翻页"的阅读器里，这就直接变成误触来源。
    --   右上角这颗三条杠是唯一入口：点它，菜单连工具栏一起回来。
    local c = self.ui.COLOR
    local hb = self.ui.button{
      id = "hamb", label = "菜单", ghost = true,
      x = hamb_x(), y = HAMB_Y, w = HAMB_W, h = HAMB_H,
      activate_on = "up",      -- ★ 松手才触发：手指划过不该把菜单叫出来
      on_activate = function() self:toggle_immersive() end,
    }
    hb.draw = function(b, g)
      if not (g.setColor and g.rectangle) then return end
      g.setColor(c.title_bg[1], c.title_bg[2], c.title_bg[3], HAMB_ALPHA)
      g.rectangle("fill", b.x, b.y, b.w, b.h, 10, 10)
      g.setColor(1, 1, 1, 0.85)
      local bw = b.w * 0.44
      local bx = b.x + (b.w - bw) / 2
      for i = -1, 1 do
        g.rectangle("fill", bx, b.y + b.h / 2 + i * 9 - 2, bw, 4, 2, 2)
      end
    end
    view:add(hb)
  else
    self:add_toolbar(view, {
      { id = "back", label = "章节", sublabel = "回章节列表",
        on_activate = function() self:back_to_chapters() end },
      { id = "prev", label = "上一页",
        enabled = function() return self:current_page() > 1 end,
        on_activate = function() self:goto_page(-1) end },
      { id = "next", label = "下一页",
        enabled = function() return self:current_page() < self:page_count() end,
        on_activate = function() self:goto_page(1) end },
      { id = "two", label = "双页", sublabel = "阅读模式",
        on_activate = function() self:toggle_two_page() end },
    })

    -- ★ 右上角：【全屏】和【退出】并排，全屏放**左边**。
    --   【退出】必须继续贴着最右上角 —— 用户对这个位置已经有肌肉记忆了，
    --   为了加个新按钮去挪它，代价是"想退的时候点错成全屏"。
    view:add(self.ui.button{
      id = "full", label = "全屏", sublabel = "藏菜单",
      x = close_x() - CLOSE_W - 8, y = 8, w = CLOSE_W, h = CLOSE_H,
      on_activate = function() self:toggle_immersive() end,
    })
    self:add_close(view)
  end

  -- ④ ★ 整页图走 background 钩子：位置正好在底色之后、widget 之前，
  --    于是"图在下面、按钮在上面"这件事由 View 保证，不用自己画一套。
  view.background = function(v, g) self:draw_page(v, g) end

  self.pan_drag = {}
  self.view = view
  return view
end

--- 离开阅读器之前必须做的收尾
--  ★ 只清 zoom 是不够的：从"点了章节"到"新屏真的建好"之间隔着一次网络请求
--    （load_library 是异步任务），那几帧里 state 还是 "reader"，
--    draw_upper 会继续把上屏当"左页"去画漫画 —— 而此刻下屏已经在显示
--    书架/连接屏了。表现就是"退回书架时，上屏还挂着一张漫画"。
--    所以 state 也要一起落下来，落到一个非 reader 的过渡态。
function App:leave_reader()
  self.zoom = false
  self.zoom_page = nil
  if self.state == "reader" then self.state = "boot" end
end

function App:back_to_chapters()
  self:leave_reader()
  if self.chapters and #self.chapters > 0 then self:show_chapters()
  else self:back_to_library() end
end

function App:toggle_page_mode()
  self.page_mode = (self.page_mode == "fit") and "width" or "fit"
  self.pan_y = 0
  if self.page_mode == "width" then
    self:toast_ok("铺满宽度：上下拖动看下半页；再点中间回整页")
  else
    self:toast_ok("整页显示")
  end
  self:sync_title()
end

-- ---------------------------------------------------------------------------
-- ★ 双页阅读 / 放大（第十二轮）
-- ---------------------------------------------------------------------------
--  设计意图（用户原话："像 ROC 的阅读器一样，机子横过来，利用宽度实现同时
--  阅读两页，点击放大触摸屏那一页"）：
--
--      双页：上屏 = 第 N 页，下屏 = 第 N+1 页，翻页一次走 2 页。
--      放大：点【触摸屏（下屏）中间】→ 把那一页铺满整块 2048x768；
--            再点一次回双页。
--
--  ★ 为什么不需要为"横过来"做任何适配：
--    窗口是 2048x768 的 span，像素坐标就是固定的"左 1024 / 右 1024"。
--    物理上把机器转 90°，只是让"左边那块屏"从上方换到了左侧，
--    而触摸设备报的是**相对自己那块屏**的本地坐标（evdev 的 0..1024），
--    同样不随物理方向变。所以竖着拿 = 上下各一页，横过来 = 左右各一页，
--    同一份代码就对。
--
--  ★ 为什么"点击放大触摸屏那一页"是唯一合理的语义：
--    整机上只有下屏有触摸（rgds_evdev 只打开 event1），上屏**摸不到**。
--    所以"点哪页放大哪页"在物理上只可能是"点下屏、放大下屏那页"。
--    上屏那页想放大也不够不着 —— 放大态一次翻 1 页，翻过去就轮到了。

--- 切双页 / 单页
function App:toggle_two_page()
  if not self:dual_screen() then
    self:toast_ok("单屏机型：双页不可用")
    return false
  end
  self.two_page = not self.two_page
  if self.two_page then
    -- ★ 双页下每页都按"整页"显示 —— "铺满宽度"会让两块屏都只看得到上半截，
    --   所以切过来时顺手复位，否则用户会以为双页坏了。
    self.page_mode = "fit"
    self.pan_y = 0
    -- ★ 提示里写清楚**上/下屏各是哪页**：横着拿的时候"上屏"在用户眼里
    --   可能是左边也可能是右边（取决于转哪边），所以按屏报更准。
    local up, low = self:panel_pages()
    local function nm(v) return (v and v > 0) and ("第 " .. v .. " 页") or "留空" end
    self:toast_ok("双页：上屏 " .. nm(up) .. " · 下屏 " .. nm(low) ..
                  (self.rtl and "（右起）" or ""))
  else
    self:toast_ok("单页阅读")
  end
  self:sync_title()
  return true
end

--- 进入放大：放大的是**触摸屏（下屏）那页**
--  ★ 这一句以前写死成 `self.page + 1`（假定"下屏 = 右页 = page+1"）。
--    改成问 panel_pages()：哪一页在下屏会**随转向变**（rot 90 时上屏才在右），
--    固定 +1 会在某些方向下放大到"跟手指点的那页不是同一页"。
function App:enter_zoom()
  local n = self:page_count()
  if n == 0 then
    self:toast_ok("这一话还没有图片")
    return false
  end
  local _, low = self:panel_pages()
  local p = (low and low > 0) and low or self:current_page()
  if p > n then p = n end
  if p < 1 then p = 1 end
  self.zoom = true
  self.zoom_page = p
  self.pan_y = 0
  self.pan_x = 0
  self:want_page(p)
  self:prefetch(p)
  self:toast_ok("放大第 " .. p .. " 页；再点中间回双页")
  self:sync_title()
  return true
end

--- 退出放大，并让刚看的那页**留在双页视野里**
function App:exit_zoom()
  local p = self.zoom_page or self.page
  self.zoom = false
  self.zoom_page = nil
  -- ★ 这一步不是可有可无：放大时动的是 zoom_page，page 没动。
  --   直接回双页的话，用户刚盯着放大的那页可能已经不在这一对里了 ——
  --   表现为"退出放大以后看到的是别的页"。
  --   ★ 吸附规则必须跟**阅读方向**一致（见 anchor_of）：右起时
  --     "偶数页当左页、奇数页当右页"，用左起那套 %2 规则会偏一页。
  self.page = self:anchor_of(p)
  self.pan_y = 0
  self.pan_x = 0
  self:toast_ok("回到双页")
  self:sync_title()
  return true
end

--- 点阅读器中间那块区域
--   放大态 → 退回双页
--   双页态 → 放大触摸屏那页
--   其余   → 整页 / 铺满 切换（老行为）
function App:on_reader_mid_tap()
  if self.zoom then return self:exit_zoom() end
  if self:two_page_active() then return self:enter_zoom() end
  return self:toggle_page_mode()
end

--- 换页
--  ★ 换页**不等图片解好**：先把页码改掉、把新图排进队列，
--    界面上立刻能看出"翻到了第 5 页（正在载入）"。
--    否则用户会以为点了没反应，然后再点一次 —— 直接跳过一页。
function App:goto_page(delta)
  local n = self:page_count()
  if n == 0 then
    self:toast_ok("这一话还没有图片")
    return false
  end
  local step = self:page_step()
  local cur  = self:current_page()
  local np   = cur + delta * step
  -- ★ 双页翻到"最后一对"时可能只剩一页（总页数是奇数），所以这里是**夹住**
  --   而不是像单页那样越界就拒绝 —— 否则最后一页永远翻不到。
  if np > n then np = n end
  if np < 1 then np = 1 end
  -- ★ 双页时把锚点规范化到"它所在那一跨页"（见 anchor_of）：不规范化的话，
  --   "上一页"可能把同一跨页再显示一遍 —— 用户得点两次才动一下，
  --   看起来像"按钮偶尔失灵"，而且完全取决于当时停在哪一页。
  --   ★ 只在双页时规范化：单页模式必须允许任意页码，不能被拉到奇数。
  if self:two_page_active() then np = self:anchor_of(np) end
  if np == cur then
    self:toast_ok(delta < 0 and "已经是第一页" or "已经是最后一页")
    return false
  end
  if self.zoom then
    self.zoom_page = np
  else
    self.page = np
    self.pan_y = 0
    self.pan_x = 0
  end
  self:want_page(np)
  self:prefetch(np)
  self:sync_title()
  return true
end

--- 只读取"第 idx 页的 URL"（第二十八轮）—— **不**碰缓存
--  ★ 为什么单独有一个只读版：draw 每帧有 5 处要问"这页的 URL 是啥"
--    （blit_page / draw_page / 上屏缩略图 / 放大页 / 放大滚动上限）。
--    原来它们都调 want_page —— 里面 im:request + im:prefer 在图已经
--    在内存里时纯属白干活：request 每次还要 hits+1、把 LRU 搬一次尾巴
--    （O(n) 线性扫），于是"命中"这个诊断数被灌成"帧数"（静止 300 帧涨 300），
--    退出报告里的命中数完全失真。draw 就该只读。
--  ★ 补排队搬去 App:_ensure_wanted()（update 里跑）——
--    "负缓存过一会儿自动再试"的行为保留，只是不再每帧白灌记账。
function App:page_url(idx)
  return self.pages and self.pages[idx] or nil
end

--- update 里把"这一帧正显示的页"补进图片队列（第二十八轮）
--  ★ 职责就是原来 want_page 在 draw 里顺带干的那件事：
--    万一第一次没解好（负缓存），过一会儿它能自己再试。
--    区别在"什么时候试"：原来是每帧 5 个调用点无脑 request（图都在内存里
--    还在 request），现在只在**缺图**时才 request —— request() 在"没图"
--    的分支上很便宜（负缓存 / 已在队列都是 O(1) 判断），每帧跑没问题。
--  ★ 显示哪几页由状态算（zoom_page / page / panel_pages）——
--    和 draw 问的是同一批页，draw 保持纯读、不往任何表里写。
function App:_ensure_wanted()
  local im = self:image_cache()
  if not im then return end
  local want = {}
  if self.zoom then
    want[#want + 1] = self.zoom_page or self.page
  elseif self:two_page_active() then
    local up, low = self:panel_pages()
    want[#want + 1] = up
    want[#want + 1] = low
  else
    want[#want + 1] = self.page
  end
  for i = 1, #want do
    local url = self:page_url(want[i])
    -- ★ 缺图才 request：在内存里的绝不再碰（hits 不灌水、LRU 不空转）
    if url and not im:image(url) then
      im:request(url)
    end
  end
end

--- 把某一页排进图片队列（已经有就立刻返回；已经在队列里也不会重复排）
--  ★ 只在**事件**路径上调（打开章节 / 翻页，见 want_page 的三个调用点）——
--    draw 那边走 page_url 只读，自动再试交给 _ensure_wanted。
function App:want_page(idx)
  local url = self.pages and self.pages[idx]
  if not url then return nil end
  local im = self:image_cache()
  if im then
    im:request(url)
    im:prefer(url)          -- 用户正看着的这一页优先下
  end
  return url
end

--- 预取后面几页（翻页时不用等）
--  ★ 双页模式一屏要吃掉 2 页，所以往后多看一张 —— 否则翻一页之后
--    右半屏永远卡在"载入中"，看起来像双页只做了一半。
function App:prefetch(from)
  local im = self:image_cache()
  if not im then return end
  local span = self:two_page_active() and 3 or 2
  for k = 1, span do
    local url = self.pages and self.pages[from + k]
    if url then im:request(url) end
  end
end

-- ---------------------------------------------------------------------------
-- 绘制：显示方向（第十三轮）
-- ---------------------------------------------------------------------------
--- 把绘制坐标系切到"某一块屏"的**逻辑空间**，并返回该屏在帧缓冲里的矩形。
--  @param which "upper" | "lower"
--  逻辑空间：(0,0) = **用户视角**的左上角，尺寸 W x H（竖屏时是 768x1024）。
--
--  ★★ 这里就是"画面没竖过来"的修法。物理转 90° 之后，面板在用户眼里
--     成了 768x1024，逻辑坐标必须**旋转着**映射进那块 1024x768 的帧缓冲矩形：
--
--       rot 0   : (X,Y) -> (r.x + X,        r.y + Y)
--       rot 90  : (X,Y) -> (r.x + H - Y,    r.y + X)
--       rot 180 : (X,Y) -> (r.x + W - X,    r.y + H - Y)
--       rot 270 : (X,Y) -> (r.x + Y,        r.y + W - X)
--
--     LÖVE 的 rotate(a) 是 (x,y) -> (x·cos a - y·sin a, x·sin a + y·cos a)
--     （y 向下、正角是**顺时针**），所以上面四行对应：
--       90 -> translate(r.x + H, r.y);     rotate( pi/2)   ← 注意 H 是**逻辑高**
--      270 -> translate(r.x,     r.y + W); rotate(-pi/2)   ← 注意 W 是**逻辑宽**
--     180 -> translate(r.x + W, r.y + H); rotate( pi)
--     ★ 90/270 这两处最容易写反：竖屏时 W=768、H=1024，
--       把 W/H 写颠倒不会报错，只会把画面搬到屏幕外（一片黑）。
--
--  ★ setScissor **不受 transform 影响**（LÖVE 的 scissor 用窗口坐标，
--    现网代码本来就是拿窗口坐标调它的，实机验证过）。所以旋转之后
--    scissor 仍然直接用这块屏的帧缓冲矩形，不需要换算 ——
--    这也正是为什么旋转不会把另一块屏的内容糊过来。
function App:push_panel(g, which)
  local sm = self.screenmod
  local r
  if which == "upper" then
    r = sm and sm.upper_rect and sm.upper_rect()
  else
    r = sm and sm.lower_rect and sm.lower_rect()
  end
  if not r then r = { x = 0, y = 0, w = W, h = H } end

  if g.push then g.push() end
  if g.translate then
    local rot = self.rot or 0
    if rot == 90 then
      g.translate(r.x + H, r.y)
      if g.rotate then g.rotate(math.pi / 2) end
    elseif rot == 270 then
      g.translate(r.x, r.y + W)
      if g.rotate then g.rotate(-math.pi / 2) end
    elseif rot == 180 then
      g.translate(r.x + W, r.y + H)
      if g.rotate then g.rotate(math.pi) end
    else
      g.translate(r.x, r.y)
    end
  end
  return r
end

--- 下屏**本地**触摸坐标（0..1023 / 0..767）-> 当前方向下的逻辑坐标。
--  ★ push_panel 的逆运算。四档一一对应：
--       90 : X = y,      Y = H - x
--      270 : X = W - y,  Y = x
--      180 : X = W - x,  Y = H - y
--        0 : X = x,      Y = y
--  ★ 90/270 会算出开区间端点（正好落在 W 或 H 上），夹回 [0, W-1]/[0, H-1]。
--    不夹的话"点最右边那一列"会落到矩形外一格，最右边的按钮偶发点不着。
function App:to_logical(x, y)
  local rot = self.rot or 0
  local X, Y
  if rot == 90 then
    X, Y = y, H - x
  elseif rot == 270 then
    X, Y = W - y, x
  elseif rot == 180 then
    X, Y = W - x, H - y
  else
    X, Y = x, y
  end
  if X > W - 1 then X = W - 1 end
  if Y > H - 1 then Y = H - 1 end
  if X < 0 then X = 0 end
  if Y < 0 then Y = 0 end
  return X, Y
end

-- ---------------------------------------------------------------------------
-- 绘制：阅读器那一页
-- ---------------------------------------------------------------------------
--- 把第 idx 页等比缩放画进矩形 (ox,oy,w,h)。
--  返回 true 表示画上了；false + 原因表示没画（调用方去画占位/提示）。
--
--  ★★ 这个函数**必须**自己 setColor(1,1,1,1)，不能指望调用方。
--     实机 bug（第十二轮）：调用链上游是 View:draw，它为了铺底色刚调过
--     setc(g, M.COLOR.bg)，而 M.COLOR.bg 是 (0.07, 0.08, 0.12)。
--     LÖVE 的 setColor 是**全局状态**，g.draw(img,...) 会把整张图**乘上**
--     这个接近黑的颜色 —— 症状正是"日志说解码成功（尺寸都拿到了）、
--     屏幕上却暗得只剩轮廓"，而且原图越亮反差越明显。
--     只修调用方（View）是**不够**的：这里才是真正 draw 的地方，
--     以后多一个调用者就多踩一次。两处都修，才算真修掉。
function App:blit_page(g, idx, ox, oy, w, h, opts)
  opts = opts or {}
  local n = self:page_count()
  if n == 0 then return false, "empty" end
  if idx < 1 or idx > n then return false, "range" end
  local url = self:page_url(idx)              -- ★ 只读（第二十八轮）
  if not url then return false, "nourl" end
  local im = self:image_cache()
  local img = im and im:image(url)
  if not img then return false, "loading" end

  local iw, ih = 0, 0
  if im.size then
    iw, ih = im:size(url)                     -- ★ size 现在直接返两个数
    iw, ih = iw or 0, ih or 0
  end
  if iw <= 0 or ih <= 0 then
    -- 尺寸读不到（极少数格式）：按原始大小贴左上角，总比什么都不画好
    if g.setColor then g.setColor(1, 1, 1, 1) end
    if g.draw then g.draw(img, ox, oy) end
    return true
  end

  local s
  if opts.cover then
    s = math.max(w / iw, h / ih)      -- 铺满（宁可裁边）
  else
    s = math.min(w / iw, h / ih)      -- 整页（宁可留黑边也不裁切）
  end
  local dw, dh = iw * s, ih * s
  local dx, dy = ox + (w - dw) / 2, oy + (h - dh) / 2
  if g.setColor then g.setColor(1, 1, 1, 1) end
  if g.draw then g.draw(img, dx, dy, 0, s, s) end
  return true
end

function App:draw_page(view, g)
  local top = self:content_top()
  local area_h = self:content_h()
  local bg = self.ui.COLOR

  local function center_text(main, sub)
    if g.printf and g.setColor then
      g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], bg.row_sub[4])
      g.printf(esc(main), 0, top + area_h * 0.38, W, "center")
      if sub then
        g.printf(esc(sub), 0, top + area_h * 0.38 + 40, W, "center")
      end
    end
  end

  local n = self:page_count()
  if n == 0 then
    return center_text("这一话没有图片", "服务端可能还在抓；点【章节】回去或再进一次")
  end

  -- ★★ 下屏画哪一页由 panel_pages() 决定，**不是** self.page：
  --    ① 双页时上下屏各拿一页 —— 第十二轮这里和 draw_upper_page 都用了
  --       self.page，于是"双页"两块屏画的是**同一页**（真 bug）；
  --    ② 哪一页落在下屏会**随显示方向变**（rot 90 时上屏才在右边）。
  --    idx == 0 表示"这一侧留空"：右起时第 1 页单独占右屏，
  --    左起时末尾落单的奇数页单独占左屏。
  local idx = self.page
  if self:two_page_active() then
    local _, low = self:panel_pages()
    idx = low
  end
  if not idx or idx <= 0 then
    -- 留空的一侧画一块淡色占位 —— 完全空白会让人以为"图挂了"，
    -- 而我们刚刚才把"看不见的失败"这一类问题清干净，不该再引入一个。
    if g.setColor and g.rectangle then
      g.setColor(bg.row_b[1], bg.row_b[2], bg.row_b[3], 0.30)
      g.rectangle("fill", W * 0.22, top + area_h * 0.34,
                  W * 0.56, area_h * 0.32, 14, 14)
    end
    return
  end

  local url = self:page_url(idx)              -- ★ 只读（第二十八轮）
  if not url then return center_text("页码超出范围") end

  local im = self:image_cache()
  local img = im and im:image(url)
  if not img then
    -- 占位块：让"在载入"这件事看得见（而不是一片黑）
    local bw, bh = W * 0.5, 180
    if g.rectangle and g.setColor then
      g.setColor(bg.row_b[1], bg.row_b[2], bg.row_b[3], 1)
      g.rectangle("fill", (W - bw) / 2, top + area_h * 0.5 - bh / 2, bw, bh, 14, 14)
      g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
      if g.printf then
        g.printf(esc("第 " .. idx .. "/" .. n .. " 页  载入中…"),
                 0, top + area_h * 0.5 - 14, W, "center")
        local st = im and im.stats and im:stats()
        if st then
          g.printf(esc("图片队列 " .. tostring(st.queued) ..
                       "   失败 " .. tostring(st.failed)),
                   0, top + area_h * 0.5 + 24, W, "center")
        end
      end
    end
    return
  end

  local iw, ih = 0, 0
  if im.size then
    iw, ih = im:size(url)                     -- ★ size 现在直接返两个数
    iw, ih = iw or 0, ih or 0
  end
  if iw <= 0 or ih <= 0 then
    -- 尺寸读不到（极少数图片格式）——把图按原始比例画在左上角总比不画好
    if g.setColor then g.setColor(1, 1, 1, 1) end   -- ★ 见 blit_page 的注释
    if g.draw then g.draw(img, 0, top) end
    return
  end

  local s
  if self.page_mode == "width" and not self:two_page_active() then
    s = W / iw                       -- 铺满宽度
  else
    -- ★ 双页下强制整页："铺满宽度"会让两块屏都只看得到上半截
    s = math.min(W / iw, area_h / ih) -- 整页（宁可留黑边也不裁切）
  end
  local dw, dh = iw * s, ih * s

  local dy
  if dh <= area_h then
    self.pan_y = 0
    dy = top + (area_h - dh) / 2
  else
    local max_pan = dh - area_h
    if self.pan_y > max_pan then self.pan_y = max_pan end
    if self.pan_y < 0 then self.pan_y = 0 end
    dy = top - self.pan_y
    -- 顶部/底部再给一次提示：让人知道"下面还有"
    if g.setColor and g.rectangle then
      g.setColor(bg.bar[1], bg.bar[2], bg.bar[3], 0.55)
      local frac = area_h / dh
      local bh2 = math.max(60, area_h * frac)
      local by = top + (area_h - bh2) * (self.pan_y / max_pan)
      g.rectangle("fill", W - 8, by, 5, bh2, 2, 2)
    end
  end

  local dx = (W - dw) / 2
  if g.setColor then g.setColor(1, 1, 1, 1) end   -- ★ 见 blit_page 的注释
  if g.draw then g.draw(img, dx, dy, 0, s, s) end
end

-- ---------------------------------------------------------------------------
-- 绘制：上屏信息板（只读）
-- ---------------------------------------------------------------------------
function App:upper_lines()
  local out = {}
  local function put(s) out[#out + 1] = tostring(s) end
  put(APP_TITLE)
  put("服务端 " .. self:server_desc())
  local a = self.api
  put("登录   " .. tostring(a and a.login_state or "尚未登录"))
  put("列表   " .. (self.library_scope == "catalog" and "全站目录！不是书架"
                    or "书架 inLibrary"))
  put("字体   " .. tostring(self.fonts_short or "?"))
  if self.screenmod.describe then
    put("屏幕   " .. tostring(self.screenmod.describe()))
  end
  -- ★ 方向 + 阅读方向也写上屏：这是"横着拿"之后**唯一**能确认自己转对了没
  --   的地方（下屏被漫画占着，标题条又窄）。出问题时抄这两行回来即可定位。
  put(string.format("全屏   %s   放大 %s",
      self.immersive and "开（菜单已藏）" or "关",
      self.zoom and ("第 " .. tostring(self.zoom_page) .. " 页 · 1:1 原始像素") or "关"))
  put(string.format("方向   %d°（逻辑 %dx%d · %s）  %s",
      self.rot or 0, W, H,
      self:is_portrait() and "竖屏版式" or "横屏版式",
      self.rtl and "右起" or "左起"))
  put("")
  if self.manga then put("漫画 " .. title_of(self.manga)) end
  if self.chapter then put("章节 " .. chapter_label(self.chapter, 1)) end
  if self:page_count() > 0 then
    local mode = "整页"
    if self.zoom then mode = "放大"
    elseif self:two_page_active() then mode = "双页"
    elseif self.page_mode == "width" then mode = "铺满宽度" end
    local a1, b1 = self:spread()
    local what
    if self:two_page_active() then
      what = (a1 > 0 and b1 > 0) and ("第 " .. a1 .. "-" .. b1 .. " / " .. self:page_count())
          or (b1 > 0 and ("第 " .. b1 .. " / " .. self:page_count())
                       or ("第 " .. a1 .. " / " .. self:page_count()))
    else
      what = "第 " .. tostring(self:current_page()) .. " / " .. tostring(self:page_count())
    end
    put("进度 " .. what .. " 页（" .. mode .. "）")
  end
  local im = self.images
  local st = im and im.stats and im:stats()
  if st then
    put("图片 命中 " .. tostring(st.hits) .. "  解码 " .. tostring(st.decoded) ..
        "  失败 " .. tostring(st.failed) ..
        "  排队 " .. tostring(st.queued) ..
        "  内存 " .. tostring(st.memory))
  end
  if self.busy then put("") put("正在做 " .. tostring(self.busy)) end
  if self.last_error then put("") put("上一次错误：" .. ui.clip_text(self.last_error, 46)) end
  if self.task then
    put("")
    put("任务 " .. tostring(self.task.name) ..
        "  已完成 " .. tostring(self.task.i) .. "/" .. tostring(#self.task.steps) .. " 步")
  end
  return out
end

--- 阅读器里上屏显示什么（★ 精简版，第十五轮）
--  用户原话：「单屏幕时候，左侧显示了很多无用数据」，
--  并点名要留下这四项：**服务端地址 / 登录状态 / 页码 / 章节**。
--
--  ★ 完整的诊断信息板（字体 / 屏幕 / 图片统计 / 任务进度 / 上次错误）
--    在书架、章节、连接屏**原样保留**：那些屏没有漫画可看，上屏空着也是空着，
--    而出问题时那是唯一能回传的现场（用户不能敲命令，只能抄屏）。
--    → 精简只发生在"屏面本来就该让给漫画"的阅读器里。
function App:upper_lines_reader()
  local out = {}
  local function put(s2) out[#out + 1] = tostring(s2) end
  put("服务端   " .. self:server_desc())
  local a = self.api
  put("登录     " .. tostring(a and a.login_state or "尚未登录"))
  local n = self:page_count()
  if n > 0 then
    local mode = (self.page_mode == "width") and "铺满" or "整页"
    put("页码     第 " .. tostring(self:current_page()) .. " / " .. tostring(n) ..
        " 页（" .. mode .. "）")
  else
    put("页码     -")
  end
  if self.chapter then
    put("章节     " .. chapter_label(self.chapter, 1))
  end
  return out
end

--- 双页模式下上屏那一页
--  ★ 布局与下屏**逐像素对齐**（同高标题条 100 + 内容区 + 同高工具栏 104）。
--    不对称的双页（一边大一边小）看起来像界面画歪了，而不是"两页"。
--  ★ r 是**逻辑**矩形：调用方传的是 (0,0,W,H)。帧缓冲偏移已经含在
--    push_panel 的变换里了，这里再加一次就会把整幅画平移出屏。
--  ★ idx 不能写死成 self.page：哪一页落在上屏**随阅读方向和转向变**
--    （见 panel_pages）。第十二轮这里和下屏都用了 self.page，
--    于是"双页"的两块屏画的是**同一页** —— 真 bug。
function App:draw_upper_page(g, r)
  local bg = self.ui.COLOR
  -- ★ 放大态：上屏让给"整页缩略图 + 视口框"（用户在方案里选的那套）。
  --   1:1 时一页只露出 68% x 51%，没有这张小图，用户完全不知道自己
  --   滚到了页面的什么位置 —— 在"上下拖动看细节"的交互里这是刚需。
  if self.zoom then return self:draw_upper_thumb(g, r) end
  local idx = self.page
  if self:two_page_active() then
    local up = self:panel_pages()
    idx = up
  end
  local blank = (not idx) or idx <= 0
  local top    = r.y + self:content_top()
  local area_h = self:content_h()

  -- 底 + 标题条 + 底部只读状态条（**先画满**，留空的那一侧也保持同一版式）
  if g.setColor and g.rectangle then
    g.setColor(bg.bg[1], bg.bg[2], bg.bg[3], 1)
    g.rectangle("fill", r.x, r.y, r.w, r.h)
    if not self.immersive then
      g.setColor(bg.title_bg[1], bg.title_bg[2], bg.title_bg[3], 1)
      g.rectangle("fill", r.x, r.y, r.w, TITLE_H)
      g.setColor(bg.bar_bg[1], bg.bar_bg[2], bg.bar_bg[3], 1)
      g.rectangle("fill", r.x, r.y + r.h - TOOLBAR_H, r.w, TOOLBAR_H)
    end
  end

  -- 标题（全屏时上屏也要吃满，标题条一并省掉）
  if g.printf and not self.immersive then
    if blank then
      if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
      if g.setColor then
        g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
      end
      g.printf(esc(self:upper_side_label() .. " · 这一侧留空"),
               r.x + 20, r.y + 12, r.w - 40, "left")
    else
      if g.setFont and self.fonts.mid then g.setFont(self.fonts.mid) end
      if g.setColor then
        g.setColor(bg.title_fg[1], bg.title_fg[2], bg.title_fg[3], 1)
      end
      g.printf(esc(self:upper_side_label() .. " · 第 " .. idx .. " 页"),
               r.x + 20, r.y + 12, r.w - 40, "left")
    end
  end

  -- 中间：留空 -> 淡色占位（纯黑会被当成"图没出来"）；否则贴图
  if blank then
    if g.setColor and g.rectangle then
      g.setColor(bg.row_b[1], bg.row_b[2], bg.row_b[3], 0.30)
      g.rectangle("fill", r.x + r.w * 0.22, top + area_h * 0.34,
                  r.w * 0.56, area_h * 0.32, 14, 14)
    end
  else
    local ok = self:blit_page(g, idx, r.x, top, r.w, area_h)
    if (not ok) and g.rectangle and g.setColor then
      -- 占位：与下屏 draw_page 的占位同款，用户不会误以为"这页是空的"
      local bw, bh = r.w * 0.5, 180
      g.setColor(bg.row_b[1], bg.row_b[2], bg.row_b[3], 1)
      g.rectangle("fill", r.x + (r.w - bw) / 2, top + area_h * 0.5 - bh / 2,
                  bw, bh, 14, 14)
      g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
      if g.printf then
        g.printf(esc("第 " .. idx .. " 页  载入中…"),
                 r.x, top + area_h * 0.5 - 14, r.w, "center")
      end
    end
  end

  -- 底部：只读状态条（这块屏摸不到，所以只写"这是什么"，不放按钮 ——
  -- 放一个按不动的按钮是所有触摸界面上最气人的东西）
  if g.printf and not self.immersive then
    if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
    if g.setColor then
      g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
    end
    g.printf(esc(self:upper_side_label() .. "（不可触摸）"), r.x + 20,
             r.y + r.h - TOOLBAR_H + 16, r.w - 40, "left")
    g.printf(esc("点【下屏中间】放大下屏那页"), r.x + 20,
             r.y + r.h - TOOLBAR_H + 48, r.w - 40, "left")
  end
  return true
end

--- 放大态的操作提示（一条**半透明**的带子叠在图上）
--  ★ 为什么用叠加而不是像双页态那样占掉 100px 的标题条：
--    放大态的整个意义就是"看细节"，再切掉一条版面等于自相矛盾。
--    半透明叠加既给出了"怎么回去"，又没有真的吃掉画面。
--  ★ 文字宽度要避开右上角：那里有【全屏】【退出】（非全屏时）
--    或那颗三条杠（全屏时），压上去就点不着了。
function App:draw_zoom_hud(g)
  local band = 88
  if g.setColor and g.rectangle then
    g.setColor(0, 0, 0, 0.45)
    g.rectangle("fill", 0, 0, W, band)
  end
  if not g.printf then return end
  local tw = W - CLOSE_W * 2 - 40
  if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
  if g.setColor then g.setColor(1, 1, 1, 0.95) end
  g.printf(esc(self:reader_title()), 16, 10, tw, "left")
  if g.setColor then g.setColor(1, 1, 1, 0.72) end
  g.printf(esc("点【中间】回双页 · 点左右两侧翻页 · 上下/左右拖动看图"), 16, 42, tw, "left")
end

--- 放大态的上屏：当前页的**整页缩略图** + 一个白框标出下屏正显示哪一块
--  ★ 白框外的部分压暗：只描一个框的话，在小屏上很难一眼分清
--    "框里是可见区"还是"框是我要点的东西"。
function App:draw_upper_thumb(g, r)
  local bg  = self.ui.COLOR
  local idx = self.zoom_page or self.page
  local n   = self:page_count()

  if g.setColor and g.rectangle then
    g.setColor(bg.bg[1], bg.bg[2], bg.bg[3], 1)
    g.rectangle("fill", r.x, r.y, r.w, r.h)
    if not self.immersive then
      g.setColor(bg.title_bg[1], bg.title_bg[2], bg.title_bg[3], 1)
      g.rectangle("fill", r.x, r.y, r.w, TITLE_H)
    end
  end

  if g.printf and not self.immersive then
    if g.setFont and self.fonts.mid then g.setFont(self.fonts.mid) end
    if g.setColor then
      g.setColor(bg.title_fg[1], bg.title_fg[2], bg.title_fg[3], 1)
    end
    g.printf(esc(self:upper_side_label() .. " · 第 " .. tostring(idx) .. " 页 缩略图"),
             r.x + 20, r.y + 12, r.w - 40, "left")
  end

  local top    = self:content_top()
  local area_h = self:content_h()
  local url = idx and self:page_url(idx)      -- ★ 只读（第二十八轮）
  local im  = self:image_cache()
  local img = url and im and im:image(url)
  local iw, ih = 0, 0
  if url and im and im.size then
    iw, ih = im:size(url)                     -- ★ size 现在直接返两个数
    iw, ih = iw or 0, ih or 0
  end

  if (not img) or iw <= 0 or ih <= 0 then
    -- ★ 记下"这次为什么没画成"：断言 / 报告里能直接看到原因，
    --   省得为了同一个问题再回来加一遍打印。
    self._thumb_box = nil
    self._thumb_why = "缩略图未画：img=" .. tostring(img ~= nil) ..
                      " iw=" .. tostring(iw) .. " ih=" .. tostring(ih) ..
                      " url=" .. tostring(url)
    if g.setColor and g.rectangle then
      g.setColor(bg.row_b[1], bg.row_b[2], bg.row_b[3], 0.30)
      g.rectangle("fill", r.x + r.w * 0.22, top + area_h * 0.34,
                  r.w * 0.56, area_h * 0.32, 14, 14)
    end
    return true
  end

  local s_t = math.min(r.w / iw, area_h / ih)      -- 整页 fit
  local tw, th = iw * s_t, ih * s_t
  local tx = r.x + (r.w - tw) / 2
  local ty = top + (area_h - th) / 2
  if g.setColor then g.setColor(1, 1, 1, 1) end
  if g.draw then g.draw(img, tx, ty, 0, s_t, s_t) end

  -- ★ 视口框：把"下屏放大后看得见的那一块"换算到缩略图坐标。
  --   ratio = 缩略图倍数 / 放大倍数；1:1 时 ratio = s_t（约 0.64），
  --   于是框只有缩略图的六成宽 —— 一眼就能看出"我只看到中间这一块"。
  local s_z   = self:zoom_scale(iw)
  local ratio = s_t / s_z
  local vx = tx + self.pan_x * ratio
  local vy = ty + self.pan_y * ratio
  -- ★ 可见区宽度 = min(整页放大后的宽, 屏宽) / 放大倍数，再乘 ratio 换到缩略图坐标。
  --   min 那一层是给"图比屏窄"准备的：那时整页都露着，框就该有缩略图那么宽。
  local vw = math.min(iw * s_z, W) / s_z * ratio
  local vh = math.min(ih * s_z, area_h) / s_z * ratio
  -- ★ 记下来：测试要断言"框比缩略图小""拖了会动"，
  --   这两个性质靠肉眼看截图很难自查，但它们是"地图小窗"的全部价值。
  self._thumb_box = { x = vx, y = vy, w = vw, h = vh, s = s_t, sz = s_z,
                      iw = iw, ih = ih }
  self._thumb_why = "ok"
  if g.setColor and g.rectangle then
    g.setColor(0, 0, 0, 0.38)
    g.rectangle("fill", tx, ty, tw, vy - ty)
    g.rectangle("fill", tx, vy + vh, tw, (ty + th) - (vy + vh))
    g.rectangle("fill", tx, vy, vx - tx, vh)
    g.rectangle("fill", vx + vw, vy, (tx + tw) - (vx + vw), vh)
    g.setColor(1, 1, 1, 0.95)
    g.rectangle("line", vx, vy, vw, vh)
  end

  if g.printf and not self.immersive then
    if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
    if g.setColor then
      g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
    end
    g.printf(esc("白框 = 下屏正在看的位置（在下屏拖动可移动）"),
             r.x + 20, r.y + r.h - 44, r.w - 40, "left")
  end
  return true
end

--- 上屏绘制 = "带方向变换的壳" + "本体"
--  ★ 为什么拆成两个函数：本体里有好几个 `return true` 的提前出口
--    （图还没解好、信息板行数画满……），而 pop 必须**无条件**执行。
--    忘了 pop 的话变换栈会一层层堆起来，画几帧之后整个界面漂到屏幕外 ——
--    症状是"一开始好的，几秒后画面自己飞走了"，极难往变换栈上想。
function App:draw_upper(g)
  local fb = self.screenmod.upper_rect and self.screenmod.upper_rect()
  if not fb then return false end         -- 单屏：上屏不存在，没什么可画的
  self:push_panel(g, "upper")
  -- ★ 传的是**逻辑**矩形（永远是 0,0,W,H）：帧缓冲偏移已经含在变换里了。
  --   传帧缓冲矩形（x=0 或 1024）会再叠一次偏移，整幅画平移出屏。
  local ok = self:draw_upper_body(g, { x = 0, y = 0, w = W, h = H })
  if g.pop then g.pop() end
  return ok
end

function App:draw_upper_body(g, r)
  -- ★ 双页阅读时上屏让给漫画（第 N 页），信息板退场。
  --   ★★ 放大态也必须走这条路：two_page_active() 在放大态是 **false**
  --     （放大是单页语义 —— 一屏一页，本来就"不是双页"）。
  --     只拿它当判据的话，放大时上屏会画回信息板 ——
  --     而此刻下屏是一张 1:1 的整页大图，两块屏一个信息板一张图，
  --     看起来像"两块屏各干各的"。这个坑是写测试时才暴露出来的。
  if self:two_page_active() or self.zoom then
    return self:draw_upper_page(g, r)
  end
  local bg = self.ui.COLOR

  if g.setColor and g.rectangle then
    g.setColor(bg.bg[1], bg.bg[2], bg.bg[3], 1)
    g.rectangle("fill", r.x, r.y, r.w, r.h)
    g.setColor(bg.title_bg[1], bg.title_bg[2], bg.title_bg[3], 1)
    g.rectangle("fill", r.x, r.y, r.w, 70)
    g.setColor(0.30, 0.28, 0.45, 1)
    g.rectangle("line", r.x, r.y, r.w, r.h)
  end
  if not g.printf then return true end

  if g.setFont and self.fonts.big then g.setFont(self.fonts.big) end
  if g.setColor then
    g.setColor(bg.title_fg[1], bg.title_fg[2], bg.title_fg[3], 1)
  end
  g.printf(esc(APP_TITLE), r.x + 24, r.y + 16, r.w - 48, "left")

  if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
  if g.setColor then
    g.setColor(0.80, 0.86, 0.96, 1)
  end
  -- ★★ 阅读器里只留四项（第十五轮）。用户原话：「单屏幕时候，
  --   左侧显示了很多无用数据」，并点名要留 **服务端 / 登录 / 页码 / 章节**。
  --   走到这一行的必然是"阅读器里的单页态" —— 双页与放大态在上面已提前返回。
  if self.state == "reader" then
    local lines = self:upper_lines_reader()
    local lh  = 64
    local top = r.y + math.floor((r.h - #lines * lh) / 2) - 20
    if g.setFont and self.fonts.big then g.setFont(self.fonts.big) end
    if g.setColor then g.setColor(0.88, 0.92, 1, 1) end
    local yy = top
    for i = 1, #lines do
      g.printf(esc(lines[i]), r.x + 48, yy, r.w - 96, "left")
      yy = yy + lh
    end
    return true
  end

  local y = r.y + 90
  local lines = self:upper_lines()
  for i = 1, #lines do
    -- ★ 折行自己算（不用字体度量），一行一行画 —— 长标题不会横着跑出屏幕
    local wrapped = ui.wrap_text(lines[i], UPPER_COLS)
    for k = 1, #wrapped do
      if y > r.y + r.h - 24 then return true end
      g.printf(esc(wrapped[k]), r.x + 24, y, r.w - 48, "left")
      y = y + 24
    end
  end
  return true
end

-- ---------------------------------------------------------------------------
-- 绘制：总入口
-- ---------------------------------------------------------------------------
function App:draw(g)
  g = g or (rawget(_G, "love") and _G.love.graphics)
  if not g then return false end

  if g.clear then g.clear(0.06, 0.07, 0.10, 1) end

  -- ★ 放大态单独一条路径（原因见 draw_zoom 的注释：View:draw 会把下屏底色
  --   铺上来、并且把绘制裁在下屏，正好把左半张放大图擦掉）
  --   state 那一半是防御：万一有条路径从放大态直接切了屏，也不至于
  --   在书架/章节屏上继续铺那张放大图。
  if self.zoom and self.state == "reader" then return self:draw_zoom(g) end

  self:draw_upper(g)

  -- ★★ 第十三轮：下屏不再写死 translate(lr.x, lr.y)，改由 push_panel 负责
  --    （方向为 0 时它做的事**完全一样**，所以这是等价替换，不是行为变更）。
  local lr = (self.screenmod.lower_rect and self.screenmod.lower_rect())
             or { x = 0, y = 0, w = W, h = H }
  self:push_panel(g, "lower")
  -- ★ scissor 用**帧缓冲**坐标（不受 transform 影响），而且旋转之后
  --   它仍然正好是这块面板的矩形 —— 旋转是"面板内部"的事，不会溢出。
  local dual = self.screenmod.is_dual and self.screenmod.is_dual()
  if dual and g.setScissor then g.setScissor(lr.x, lr.y, lr.w, lr.h) end

  if self.view then self.view:draw(g) end

  -- ★★ 确认层画在**最上层**（toast 之后、scissor 之内）。
  self:draw_confirm(g)

  if g.setScissor then g.setScissor() end
  if g.pop then g.pop() end
  return true
end

--- 放大态绘制（第十四轮重写）
--  ★ 上一轮这里是"一页铺满全画布（2048x768 / 1536x1024），两块屏各取一半"，
--    实机结果是**画面被切成两段、糊在两屏中间**（用户原话：
--    "现在放大到两个屏幕中间位置了"）。
--    根因是跨屏的**方向**搞反了：两块屏在帧缓冲里是沿 x **左右排列**，
--    而 rot 90/270 下映射到帧缓冲 x 的是**逻辑 y 轴** —— 也就是说
--    "跨两块屏"在竖屏版式里是逻辑 y 方向的事，我却按逻辑 x 方向切
--    （ox = 0 / W），于是两块屏各拿到一条对不齐的横带。
--
--  ★ 现在改成用户在方案里选的语义：**只在有触摸的那块屏（下屏）里放大**
--    （1:1 原始像素 + 上下拖动），另一块屏（上屏，物理上摸不到）显示
--    当前页的**整页缩略图 + 视口框**。
--    每块屏各自是一个 768x1024 的逻辑画布，不用跨屏搬坐标 ——
--    上面那类"接缝错位"从结构上就不存在了。
--
--  ★ 为什么不复用 View:draw：View 会先把下屏整块填成底色，而放大态要的
--    正是"图铺满"，所以这里自己画一遍，再**只把 view 的 widgets 叠上去**
--    —— 这样翻转带 / 中间区 / 工具栏 / 退出的**命中判断**还是同一份
--    （那些命中都在 view 里，抄第二份迟早会走偏，而且是静默走偏）。
function App:draw_zoom(g)
  g = g or (rawget(_G, "love") and _G.love.graphics)
  if not g then return false end

  -- ★ 先夹一次 pan：上屏的视口框要用**这一帧**的滚动量画，
  --   等画完下屏再夹就晚了一帧 —— 表现为"框比画面慢半步"。
  self:clamp_zoom_pan()

  if g.clear then g.clear(0.06, 0.07, 0.10, 1) end

  -- ★★ 每帧先清空上一帧的缩略图记录再画。
  --    不清的话，某一帧"图还没解好、没画成"时，上上帧的框还留在字段里 ——
  --    自检/测试读到的是一份过期数据，会给出"框在、还在跟着动"的**假绿灯**。
  self._thumb_box, self._thumb_why = nil, "未画"

  self:draw_upper(g)                       -- ① 上屏：整页缩略图 + 视口框

  local lr = (self.screenmod.lower_rect and self.screenmod.lower_rect())
             or { x = 0, y = 0, w = W, h = H }
  self:push_panel(g, "lower")
  local dual = self.screenmod.is_dual and self.screenmod.is_dual()
  if dual and g.setScissor then g.setScissor(lr.x, lr.y, lr.w, lr.h) end

  -- 底色：1:1 时图常常盖不满屏（总有一个方向留空），
  -- 不铺一层底就会留下上一帧的残影。
  if g.setColor and g.rectangle then
    g.setColor(0.02, 0.02, 0.03, 1)
    g.rectangle("fill", 0, 0, W, H)
  end

  self:draw_zoom_page(g)                   -- ② 下屏：1:1 + 拖动 + 滚动条
  self:draw_zoom_hud(g)                    -- ③ 半透明操作提示（叠在图上）

  -- ④ 操作区：复用 view 里的 widgets（顺带复用它们的命中）
  if self.view then
    for _, w in ipairs(self.view.widgets) do
      if type(w.draw) == "function" then w:draw(g, self.view) end
    end
  end

  -- ⑤ 确认层：放大态也必须有 —— 放大时工具栏还在，【退出】就在那儿，
  --    少了这一句点了没反应，而放大态恰恰是最常退出的场景之一。
  self:draw_confirm(g)

  if g.setScissor then g.setScissor() end
  if g.pop then g.pop() end
  return true
end

--- 放大态那一页的绘制本体（只负责"图 + 滚动条"）
function App:draw_zoom_page(g)
  local bg  = self.ui.COLOR
  local n   = self:page_count()
  local idx = self.zoom_page or self.page
  if n == 0 or not idx or idx < 1 or idx > n then return false end

  local url = self:page_url(idx)              -- ★ 只读（第二十八轮）
  local im  = self:image_cache()
  local img = url and im and im:image(url)
  local iw, ih = 0, 0
  if url and im and im.size then
    iw, ih = im:size(url)                     -- ★ size 现在直接返两个数
    iw, ih = iw or 0, ih or 0
  end
  self._zoom_iw = iw      -- 报告里要写出"当前按什么倍数在放"

  if (not img) or iw <= 0 or ih <= 0 then
    if g.printf then
      if g.setFont and self.fonts.mid then g.setFont(self.fonts.mid) end
      if g.setColor then
        g.setColor(bg.row_sub[1], bg.row_sub[2], bg.row_sub[3], 1)
      end
      g.printf(esc("第 " .. idx .. " 页  放大中…"), 0, H * 0.5 - 16, W, "center")
    end
    return false
  end

  local top    = self:content_top()
  local area_h = self:content_h()
  local s      = self:zoom_scale(iw)
  local dw, dh = iw * s, ih * s
  local max_px = math.max(0, dw - W)
  local max_py = math.max(0, dh - area_h)

  -- 图比屏幕小时居中；大了才按滚动量摆
  local dx = (max_px <= 0) and ((W - dw) / 2) or (-self.pan_x)
  local dy = (max_py <= 0) and (top + (area_h - dh) / 2) or (top - self.pan_y)

  if g.setColor then g.setColor(1, 1, 1, 1) end   -- ★ 见 blit_page 的注释
  if g.draw then g.draw(img, dx, dy, 0, s, s) end

  -- 滚动条：只在**真的溢出**的那个方向画。
  -- 没溢出也画一条，用户会以为"下面还有"而一直往下拖。
  if g.setColor and g.rectangle then
    g.setColor(bg.bar[1], bg.bar[2], bg.bar[3], 0.55)
    if max_py > 0 then
      local bh = math.max(60, area_h * (area_h / dh))
      local by = top + (area_h - bh) * (self.pan_y / max_py)
      g.rectangle("fill", W - 8, by, 5, bh, 2, 2)
    end
    if max_px > 0 then
      local bw = math.max(60, W * (W / dw))
      local bx = (W - bw) * (self.pan_x / max_px)
      g.rectangle("fill", bx, top + area_h - 8, bw, 5, 2, 2)
    end
  end
  return true
end

-- ---------------------------------------------------------------------------
-- 触摸（由 rgds_input 的 onDown/onMove/onUp 转发过来）
-- ---------------------------------------------------------------------------
function App:on_down(x, y, slot)
  slot = slot or 0
  -- ★★ 进来的 x,y 是**下屏本地**坐标（0..1023 / 0..767），它不随物理方向变。
  --    而逻辑坐标是随方向转的，所以**先换算再判命中**。
  --    少了这一句，横着拿的时候就是"按钮看得见、点不着" ——
  --    这正是触摸界面上最难自查的一类 bug（画面全对，操作全废）。
  local raw_x, raw_y = x, y
  x, y = self:to_logical(x, y)
  -- raw_* 留着：方向推错时，报告里这两组数字能一眼看出是哪一步错的
  self.last_touch = { x = x, y = y, raw_x = raw_x, raw_y = raw_y, at = self.t }
  -- ★★ 确认层在最上层：它在的时候，**整块屏都是它的**。
  --   必须排在 quit_at 判断**之前** —— 点了【退出】之后 quit_at 会被设上，
  --   那时候再判就会把"确认层里那两颗按钮"一起吃掉，用户永远确认不了。
  if self.confirm then
    self.confirm_down = self:hit_confirm(x, y)
    return true
  end
  if self.quit_at > 0 then return false end
  -- ★ 按下时就把"这根手指的起点 y"记下来（**只**在起点落在中间区时才记）。
  --   为什么必须在这里记：on_move 要判的是"手势**起点**在不在中间区"，
  --   而手指斜着拖时很容易滑出中间区 —— 那时候再用当前坐标去判，
  --   就会把 pan_drag 清掉、上推立刻断在半路，用户感觉"拖一半就卡住"。
  --   而且不在这里记的话，第一次 on_move 只能当种子用（last 是 nil），
  --   每一次拖动都会先白丢一个采样点。
  local r = self.reader_mid_rect
  if self.state == "reader" and r and contains(r, x, y) then
    -- ★ 存两个分量而不是只有 y：放大态要**双向**拖
    --   （1:1 时图在宽的方向也会溢出屏幕）。
    self.pan_drag[slot] = { x = x, y = y }
  else
    self.pan_drag[slot] = nil
  end
  if self.view then return self.view:on_down(x, y, slot) end
  return false
end

function App:on_move(x, y, slot)
  slot = slot or 0
  x, y = self:to_logical(x, y)   -- ★ 同 on_down：先换算再判
  -- ★ 阅读器"铺满宽度"模式下的纵向拖动。
  --   为什么放在 App 这一层而不是给中间那个按钮挂 on_move：
  --   按钮的 on_down 会立刻触发（按下就响应），拖动一次就会切模式。
  --   在这里按"手势起点在不在中间区"判，就不会误触。
  -- 确认层吃掉一切移动：弹层期间底下的拖页 / 滚动都不该有反应
  if self.confirm then return true end
  local last = self.pan_drag[slot]
  if last then
    local dx, dy = x - last.x, y - last.y
    self.pan_drag[slot] = { x = x, y = y }
    if self.zoom then
      -- ★ 放大态：双向拖。手指往右 = 看左边的内容，所以是**减** dx。
      --   1:1 时一页只露出 68% x 51%，两个方向都得能拖，
      --   否则"右边那截永远看不到"。
      self.pan_x = self.pan_x - dx
      self.pan_y = self.pan_y - dy
      self:clamp_zoom_pan()
    elseif self.page_mode == "width" then
      -- 老行为（单页铺满宽度）：只上下拖 —— 等价于原来的 (last - y)
      self.pan_y = self.pan_y - dy
    end
  end
  if self.view then return self.view:on_move(x, y, slot) end
  return false
end

function App:on_up(x, y, slot)
  slot = slot or 0
  x, y = self:to_logical(x, y)   -- ★ 同 on_down：先换算再判
  if self.confirm then
    local hit  = self:hit_confirm(x, y)
    local down = self.confirm_down
    self.confirm_down = nil
    -- ★ 只有"按下与松手落在同一颗按钮上"才算数：滑出去再松手 = 反悔。
    if hit and hit == down then
      local c = self.confirm
      self:close_confirm()
      if hit == "ok" then
        if c.on_ok then c.on_ok() end
      else
        self:toast_ok("已取消")
      end
    end
    return true
  end
  self.pan_drag[slot] = nil
  if self.view then return self.view:on_up(x, y, slot) end
  return false
end

function App:on_cancel(slot)
  self.pan_drag = {}
  self.confirm_down = nil
  if self.view then self.view:on_cancel(slot) end
end

--- update 里某一步抛异常的统一出口（第二十八轮）
--  ★ 不是"吞掉"：写日志 + 挂到 last_error —— 上屏信息板和退出报告
--    都会显示"上一次错误"，用户和报告都看得见，不是零痕迹。
--    ★ 同一条错误只记一次日志：每帧都抛的错会把日志写满，
--      而"日志没有轮转"本身还是个没修的坑（第二十五轮），别再踩。
function App:_update_failed(where, err)
  local msg = tostring(err)
  self.last_error = "update/" .. tostring(where) .. "：" .. msg
  if self._update_err_logged ~= msg then
    self._update_err_logged = msg
    self:log("!! update/" .. tostring(where) .. " 抛异常：" .. msg)
  end
end

-- ---------------------------------------------------------------------------
-- 每帧
-- ---------------------------------------------------------------------------
function App:update(dt)
  dt = dt or 0
  self.t = self.t + dt

  -- ⓪ ★★★ 退出倒计时检查**必须排在最前**（第二十八轮 P0）
  --    原来它排在 _pump_task / view:update **之后** —— 这两步一旦抛异常，
  --    这一节就永远轮不到：【退出】显示"正在退出…"却退不掉，实测
  --    love.event.quit 30 帧里调 0 次，用户只能长按电源键。
  --    退出是"必须永远可达"的路，谁都不许挡在它前面。
  --    ★ 真的退了就不再往下走：报告已经写完，后面的步骤没有意义。
  if self.quit_at > 0 and self.t >= self.quit_at then
    self.quit_at = 0
    self:really_quit()
    return
  end

  -- ⓪b ★★ 先收后台线程回来的网络结果（第二十二轮）
  --    必须排在 _pump_task **之前**：协程正在等的那份结果就在这一批里，
  --    先收它，这一帧 pump 就能继续往下走；否则平白多等一整帧。
  local back = self.async
  if type(back) == "table" and back.poll then
    local okp, perr = pcall(back.poll, back)
    if not okp then self:_update_failed("poll", perr) end
  end

  -- ① 推进网络任务（现在这里是"推进协程"，不再是"阻塞请求"）
  --    ★ 包 pcall（第二十八轮）：泵本身抛异常不许把整帧带走。
  --      注意协程是 _advance_coro 里 resume 的（resume 自己就返回
  --      (ok, err)），yield 不会跨过这里这个 pcall —— 挡不住协程。
  do
    local ok, err = pcall(self._pump_task, self)
    if not ok then self:_update_failed("_pump_task", err) end
  end

  -- ①b 把"这一帧正显示的页"补进图片队列（第二十八轮，见 _ensure_wanted）
  self:_ensure_wanted()

  -- ② 图片缓存：每帧只处理有限张，保证界面上"载入中"一直在动
  local im = self.images
  if im and im.update then
    local ok, err = pcall(im.update, im)
    if not ok then self:_update_failed("图片缓存", err) end
  end

  -- ③ 界面（惯性和 toast 靠它推进）
  --    ★ 包 pcall（第二十八轮）：某个 widget 的 update 写坏，
  --      不许把整帧带走（更不许挡住上面的退出检查）。
  if self.view and self.view.update then
    local ok, err = pcall(self.view.update, self.view, dt)
    if not ok then self:_update_failed("view", err) end
  end

  -- ④ ★★ 第二十六轮：让 GC 走一小步（见 App.new 里那段说明）
  --    ★ 这一节必须在**所有**分支之后：它不依赖任何状态，只是"按时还内存"。
  local gi = self.gc_interval or 0
  self.frame_n = (self.frame_n or 0) + 1
  if gi > 0 and (self.frame_n % gi) == 0 then
    self.gc_steps = (self.gc_steps or 0) + 1
    pcall(self.gc_fn or collectgarbage, "step")
  end
end

-- ---------------------------------------------------------------------------
-- ★★ 退出二级确认（第十五轮）
-- ---------------------------------------------------------------------------
--- 弹确认层（**不**直接退）
--  ★ 所有【退出】按钮都必须走这里，不许直接调 request_quit ——
--    散落的直接调用等于"总有一处没加确认"，而这种漏洞只在实机上才暴露。
function App:ask_quit()
  if self.quit_at > 0 then return false end      -- 已经在退出的路上了
  if self.confirm then return false end          -- 已经在问了，别叠第二层
  self.confirm = {
    ok_label     = "退出",
    cancel_label = "取消",
    on_ok        = function() self:request_quit() end,
  }
  -- 弹层出来时把进行中的手势全作废：手指还按着的话，松手会落在一颗
  -- "刚刚才出现"的按钮上 —— 那正是要防的误触。
  if self.view then self.view:on_cancel() end
  self.pan_drag     = {}
  self.confirm_down = nil
  self:log("请求退出 → 等二级确认")
  return true
end

function App:close_confirm()
  self.confirm      = nil
  self.confirm_down = nil
end

--- 弹层几何：面板 + 取消（左）+ 退出（右）
--  ★ 全部现算，理由同 confirm_panel()。
function App:confirm_rects()
  local px, py, pw, ph = confirm_panel()
  local bw = math.floor((pw - CONFIRM_PAD * 2 - CONFIRM_GAP) / 2)
  local by = py + ph - CONFIRM_BTN_H - CONFIRM_PAD
  local cancel = { x = px + CONFIRM_PAD, y = by, w = bw, h = CONFIRM_BTN_H }
  local ok     = { x = px + pw - CONFIRM_PAD - bw, y = by, w = bw, h = CONFIRM_BTN_H }
  return { x = px, y = py, w = pw, h = ph }, cancel, ok
end

--- 落在哪颗按钮上（nil = 都没落到）
function App:hit_confirm(x, y)
  local _, cancel, ok = self:confirm_rects()
  if contains(ok, x, y) then return "ok" end
  if contains(cancel, x, y) then return "cancel" end
  return nil
end

--- 画确认层
--  ★ 排在**最上层**（toast 之后）：这一层的语义就是"在你做决定之前，
--    别的都别动"，被 toast 盖住一角都会让人以为界面卡住了。
--
--  ★ 【取消】放左、【退出】放右：顺着"确认在右"的普遍习惯，
--    但**颜色分开** —— 取消是普通按钮色、【退出】是警示红，
--    手指落下之前眼睛就该分辨得出来。
function App:draw_confirm(g)
  local c = self.confirm
  if not c then return false end
  local bg = self.ui.COLOR
  local px, py, pw = confirm_panel()
  local _, cancel, ok = self:confirm_rects()

  if not g.rectangle then return true end

  -- ① 整屏压暗：既挡住底下的画面，也说明"现在只有这一件事"
  if g.setColor then
    g.setColor(0, 0, 0, CONFIRM_DIM)
    g.rectangle("fill", 0, 0, W, H)
  end

  -- ② 面板
  if g.setColor then
    g.setColor(bg.title_bg[1], bg.title_bg[2], bg.title_bg[3], 1)
    g.rectangle("fill", px, py, pw, CONFIRM_H, 18, 18)
    g.setColor(0.30, 0.28, 0.45, 1)
    g.rectangle("line", px, py, pw, CONFIRM_H, 18, 18)
  end

  -- ③ 文字
  if g.printf then
    if g.setFont and self.fonts.big then g.setFont(self.fonts.big) end
    if g.setColor then g.setColor(0.96, 0.97, 1, 1) end
    g.printf(esc("确定要退出吗？"), px + CONFIRM_PAD, py + 44, pw - CONFIRM_PAD * 2, "center")
    if g.setFont and self.fonts.small then g.setFont(self.fonts.small) end
    if g.setColor then g.setColor(0.72, 0.78, 0.90, 1) end
    g.printf(esc("退出后要重新从 Ports 菜单进来"), px + CONFIRM_PAD, py + 104,
             pw - CONFIRM_PAD * 2, "center")
  end

  -- ④ 两颗按钮
  local function draw_btn(r, label, col)
    if not (g.setColor and g.rectangle) then return end
    g.setColor(col[1], col[2], col[3], 1)
    g.rectangle("fill", r.x, r.y, r.w, r.h, 14, 14)
    if g.printf then
      if g.setFont and self.fonts.mid then g.setFont(self.fonts.mid) end
      g.setColor(1, 1, 1, 1)
      g.printf(esc(label), r.x, r.y + r.h / 2 - 18, r.w, "center")
    end
  end
  draw_btn(cancel, c.cancel_label or "取消", bg.btn)
  draw_btn(ok,     c.ok_label     or "退出", CONFIRM_DANGER)
  return true
end

-- ---------------------------------------------------------------------------
-- 退出与报告
-- ---------------------------------------------------------------------------
function App:request_quit()
  if self.quit_at > 0 then return end
  self:toast_ok("正在退出…")
  self.quit_at = self.t + 0.35
  self:log("请求退出")
end

function App:really_quit()
  -- ★★ 先让后台线程收工（第二十二轮）。
  --    stop() 只推一条 "quit" 就返回，**不等线程结束** ——
  --    退出路径上再阻塞一下，正是这轮要消灭的那种卡顿。
  local back = self.async
  if type(back) == "table" and back.stop then
    pcall(back.stop, back)
  end
  self:snapshot()
  local L = rawget(_G, "love")
  if L and L.event and L.event.quit then L.event.quit() end
end

function App:report_text()
  local t = {}
  local function put(s) t[#t + 1] = tostring(s) end
  put("RGDS Suwayomi 阅读器 —— 运行结果")
  put("时间     : " .. os.date("%Y-%m-%d %H:%M:%S"))
  put("服务端   : " .. self:server_desc())
  -- ★★ 第十五轮新增：通用包最要紧的一行 —— "这个地址到底是从哪读来的"。
  --   用户在掌机上敲不了命令，报告就是他唯一能回传的现场；而
  --   "我明明改了 config.txt 却不生效"的答案就在这一行
  --   （config.txt / server.txt（旧）/ 未配置（…）/ 环境变量 RGDS_SERVER）。
  put("配置来源 : " .. tostring(self.server_src or "-"))
  -- ★ 退出二级确认是个"看不见"的行为（只有点下去才知道有没有），
  --   报告里留一行，半年后才分得清"这版到底有没有防误触"。
  put("退出确认 : 已启用（点【退出】先弹层再确认）  当前" ..
      (self.confirm and "有弹层" or "无弹层"))
  -- ★ 上屏此刻画的是"四项精简"还是"完整诊断板"，看这一行就知道 ——
  --   否则"上屏信息变少了"只能靠猜是精简生效了还是渲染坏了。
  put("上屏     : " .. (self.state == "reader"
      and "阅读器·四项（服务端/登录/页码/章节）" or "诊断板（完整）"))
  put("屏       : " .. (self.screenmod.describe and self.screenmod.describe() or "?"))
  put("输入     : " .. tostring(self.input_mode))
  put("字体     : " .. tostring(self.fonts_desc or "?"))
  put("状态     : " .. tostring(self.state))
  -- ★ 双页/放大/方向是这几轮的新行为，报告里必须留下痕迹 ——
  --   上机出问题时，"它到底以为自己在什么模式"是第一件要问的事。
  --   ★ 方向那行尤其要紧：用户横着拿之后画面是正是侧，全由这几个数字决定；
  --     没有它，"画面歪了"只能靠猜是哪个方向档的问题。
  local lft, rgt = self:spread()
  local pup, plow = self:panel_pages()
  put(string.format("方向     : %d°（逻辑 %dx%d · %s）  阅读方向 %s",
      self.rot or 0, W, H,
      self:is_portrait() and "竖屏版式" or "横屏版式",
      self.rtl and "右起·日漫" or "左起"))
  put("阅读模式 : " .. (self.two_page and "双页" or "单页") ..
      "（上屏 " .. (self:dual_screen() and "有" or "无") .. "）" ..
      "  当前第 " .. tostring(self:current_page()) .. " 页" ..
      (self.zoom and "（放大中）" or ""))
  put(string.format("全屏     : %s（内容区 h=%d / %d）  放大倍数 %s",
      self.immersive and "开 · 标题条与工具栏已藏" or "关",
      self:content_h(), H,
      self.zoom and string.format("%.2f（%s）", self:zoom_scale(self._zoom_iw or 0),
        (self._zoom_iw and self._zoom_iw > 0 and W / self._zoom_iw <= 1)
          and "1:1 原始像素" or "铺满宽度") or "-"))
  -- ★ 只在**放大态且上屏缩略图没画成**时才多一行 —— 那时上屏是空白的，
  --   而"为什么空白"（图没解好 / 尺寸拿不到 / URL 没有）必须在报告里能自己说清，
  --   否则又得让用户跑一趟实机来试。
  if self.zoom and self._thumb_why and self._thumb_why ~= "ok" then
    put("缩略图   : " .. self._thumb_why)
  end
  put("跨页     : 左 " .. tostring(lft) .. " / 右 " .. tostring(rgt) ..
      "  → 上屏 " .. tostring(pup) .. " · 下屏 " .. tostring(plow) ..
      "（0 = 这一侧留空）")
  local a = self.api
  put("登录     : " .. tostring(a and a.login_state or "?") ..
      "（" .. tostring(a and a.session_source or "-") .. "）")
  put("列表来源 : " .. (self.library_scope == "catalog"
      and "★ 全站目录（inLibrary 过滤没生效 —— 这是错的，应该是书架）"
      or  "书架（mangas(condition:{inLibrary:true})）"))
  put("漫画库   : " .. tostring(#(self.mangas or {})) .. " 本")
  if self.manga then put("当前漫画 : " .. title_of(self.manga)) end
  if self.chapters then
    local dl, known = 0, 0
    for i = 1, #self.chapters do
      local c = self.chapters[i]
      if type(c) == "table" then
        if c.isDownloaded then dl = dl + 1 end
        if c.pages_known then known = known + 1 end
      end
    end
    put("章节数   : " .. #self.chapters .. " 章（已下载 " .. dl ..
        "，页数已知 " .. known .. "）")
  end
  if self.chapter then put("当前章节 : " .. chapter_label(self.chapter, 1)) end
  if self.pages then
    put("图片数   : " .. #self.pages .. "（看到第 " .. self.page .. " 页）")
    put("图片格式 : " .. tostring(self.pages_meta and self.pages_meta.format
                                   or "未指定（服务端多半会吐 WebP —— 本机解不了）"))
  end
  if self.last_error then put("上次错误 : " .. self.last_error) end
  local im = self.images
  local st = im and im.stats and im:stats()
  if st then
    put("图片缓存 : 命中 " .. tostring(st.hits) .. " 解码 " .. tostring(st.decoded) ..
        " 失败 " .. tostring(st.failed) .. " 内存 " .. tostring(st.memory))
    -- ★★ 第二十六轮：字节数与磁盘。这两个数是"上限到底有没有在干活"的证据：
    --    · 内存那一行看 bytes 有没有贴住 max_bytes（贴住 = 正在丢最旧的）；
    --    · 磁盘那一行看 cache/ 到底多大 —— 「卡满 → 会话存不下 →
    --      用户以为登录失效」这条链，第一眼就该在这一行看见。
    put("图片内存 : " .. string.format("%.1f", (st.bytes or 0) / 1048576) ..
        " MB / 上限 " .. string.format("%.0f", (st.max_bytes or 0) / 1048576) ..
        " MB，显式释放 " .. tostring(st.released or 0) .. " 张")
    put("图片磁盘 : " .. tostring(st.disk_files or 0) .. " 个 / " ..
        string.format("%.1f", (st.disk_bytes or 0) / 1048576) .. " MB" ..
        (st.disk_pruned and "" or "（本会话还没清过）") ..
        "，上限 " .. string.format("%.0f", (st.disk_max or 0) / 1048576) ..
        " MB，已清 " .. tostring(st.disk_removed or 0) .. " 个")
  end
  -- ★ 「解码自检」和「解码路径」是这一轮加的：图出不来时先看这两行 ——
  --   自检说通过 = 解码链没问题，那就往网络/认证那边查；
  --   自检带了原因 = 解码链本身不成立，别再去怀疑服务端。
  put("解码自检 : " .. tostring(self.decode_selfcheck
                                or "未跑（本次没有任何图片请求）"))
  -- ★★ 第二十三轮：异步状态与计数。报告是要带回来的东西，
  --    "卡死"这类问题第一个要看的就是它。
  put("异步网络 : " .. tostring(self.async_why or "未初始化"))
  local back = self.async
  local ast
  if type(back) == "table" and type(back.stats) == "function" then
    local oks, v = pcall(back.stats, back)
    if oks then ast = v end
  end
  if type(ast) == "table" then
    put("异步计数 : 提交 " .. tostring(ast.sent) ..
        " 收到 " .. tostring(ast.recv) ..
        " 失败 " .. tostring(ast.fails) ..
        " 在途 " .. tostring(ast.waiting))
  end
  if im and im.decode_route then
    put("解码路径 : " .. tostring(im.decode_route))
  end

  put("")
  put("--- 最近 " .. #self.logs .. " 行日志 ---")
  for i = 1, #self.logs do put(self.logs[i]) end

  put("")
  if a and type(a.variant_report) == "function" then
    local ok, rep = pcall(a.variant_report, a)
    put("--- 变体命中记录（这就是要带回的实机证据）---")
    put(ok and rep or ("（生成失败：" .. tostring(rep) .. "）"))
  else
    put("（api 没提供 variant_report —— 变体阶梯没有记录）")
  end
  return table.concat(t, "\n") .. "\n"
end

--- 把报告写到**所有**可写位置（双卡机型：拔哪张都读得到）
function App:save_report(fname)
  fname = fname or "RGDS_Suwayomi_result.txt"
  local text = self:report_text()
  local wrote = {}
  local ok, res = pcall(self.write, fname, text)
  if ok and type(res) == "table" then
    for i = 1, #res do wrote[#wrote + 1] = res[i] end
  elseif not ok then
    self:log("!! 报告写不进去：" .. tostring(res))
  end
  self.report_written = self.report_written + 1
  return wrote, text
end

--- 变体命中记录 / schema 摘要（**每次成功后都落一份**，别等退出）
function App:dump_diagnostics()
  local a = self.api
  if not (a and type(a.variant_report) == "function") then return nil end
  local parts = {}
  local ok, rep = pcall(a.variant_report, a)
  if ok and rep then parts[#parts + 1] = rep end
  if self.schema and api.schema_summary then
    parts[#parts + 1] = ""
    parts[#parts + 1] = "== schema 摘要（RGDS_INTROSPECT=1 时才有）"
    local ok2, sum = pcall(api.schema_summary, self.schema)
    if ok2 and sum then parts[#parts + 1] = sum end
  end
  if #parts == 0 then return nil end
  local text = table.concat(parts, "\n") .. "\n"
  local wrote = {}
  local okw, res = pcall(self.write, "RGDS_Suwayomi_schema.txt", text)
  if okw and type(res) == "table" then wrote = res end
  return wrote, text
end

--- 一次快照：报告 + 诊断都落盘
function App:snapshot()
  self:save_report()
  self:dump_diagnostics()
  return true
end

-- ---------------------------------------------------------------------------
-- 启动
-- ---------------------------------------------------------------------------
--- 真正连上去（连接屏 + 拉库）
--  抽出来是给"改完 config.txt 点【重新读取】"这条路复用的 —— 那条路要
--  从引导屏直接走到连接屏，而这两步必须和启动时**完全一致**。
function App:start_connect()
  self.api = nil                  -- 可能刚换了地址/凭据，客户端必须重建
  self:api_client()
  self:show_boot()
  self:load_library()
end

function App:start()
  -- ★★ 没配服务器地址 → 进引导屏，**不去连**。
  --   这是通用包的第一屏：别人装上看到的不该是"连接失败"，
  --   而该是"去改哪个文件的哪一行"。
  if not has(self.server) then
    self:show_setup()
    return self
  end
  -- ★★ 先把异步网络准备好再发第一个请求（第二十二轮）。
  --    自检最多等 1.2 秒，**只此一次**；之后每一次请求都不再冻住界面。
  --    不这么做的话，"连接服务端"这第一个请求就会以同步形式跑掉 ——
  --    而它恰恰是最可能慢的那一个（连不上时要等满超时）。
  self:net_async()
  self:start_connect()
  return self
end

-- ===========================================================================
-- 模块级入口（LÖVE 的回调，由 main.lua 分发过来）
-- ===========================================================================
local live = nil        -- 当前 App
local live_input = nil  -- rgds_input

function M.app() return live end

function M.load(args)
  local L = rawget(_G, "love")
  local fonts = {}
  local fonts_desc, fonts_short = "字体：未加载（没有 love.graphics）", "?"
  if L and L.graphics and L.graphics.newFont then
    -- ★★ 中文字体：LÖVE 默认字体（Vera Sans）**一个汉字都没有**。
    --    2026-09-20 18:54 实机确认：双屏/触摸/按钮落点全对，但整屏中文是方框，
    --    用户"无法确认界面上写的是什么" —— 唯一的反馈通道被堵死。
    --    所以这不是美观问题，是可用性问题。
    local okf, fm = pcall(require, "fonts")
    if okf and fm and fm.load then
      fonts = fm.load{ love = L }
      fonts_desc  = fm.describe(fonts)
      fonts_short = tostring(fonts.source or "?")
      if fonts.fell_back then fonts_short = fonts_short .. " ★方框" end
    else
      fonts = {
        big   = L.graphics.newFont(26),
        mid   = L.graphics.newFont(19),
        small = L.graphics.newFont(15),
      }
      fonts_desc  = "字体：fonts 模块加载失败（" .. tostring(fm) ..
                    "）→ 退回 LÖVE 默认，中文会显示成方框"
      fonts_short = "★ 默认（方框）"
    end
    if L.window and L.window.setTitle then L.window.setTitle(APP_TITLE) end
  end

  local log_fn, log_path, log_lines = store.logger("suwayomi")
  local function log(s) log_fn(tostring(s == nil and "" or s)) end

  log("=== " .. APP_TITLE .. " 启动 ===")
  log("版本：阶段二 / 纯触摸 / ui+api+imagecache 三件已接")
  log(fonts_desc)

  -- 屏：界面必须在手指所在的那块屏上
  if screen.init then
    local st = screen.init()
    if type(st) == "table" and screen.attempts then
      local ats = screen.attempts()
      for i = 1, #ats do log("屏：" .. tostring(ats[i])) end
    end
    log("屏：" .. tostring(screen.describe and screen.describe() or "?"))
    local w = screen.warning and screen.warning()
    if w then log("屏：" .. tostring(w)) end
  end

  local base, why = store.resolve_server()
  log("服务端：" .. tostring(base) .. "（来源：" .. tostring(why) .. "）")
  local user, _pass, csrc = store.credentials()
  if user then log("凭据：有（" .. tostring(csrc) .. "）")
  else log("凭据：没有 —— " .. tostring(csrc)) end

  local oknet, netmod = pcall(require, "net")
  if oknet and netmod and netmod.available then
    local sok, swhy = netmod.available()
    local why1 = tostring(swhy):match("([^\r\n]*)") or tostring(swhy)
    log("luasocket：" .. (sok and "可用" or ("不可用 —— " .. why1)))
  else
    log("luasocket：net 模块加载失败 —— " .. tostring(netmod))
  end

  -- 输入：纯触摸（按键通路默认关，理由见 rgds_input 头部）
  local ok_i, mod = pcall(require, "rgds_input")
  if ok_i and mod then
    live_input = mod
    mod.attach{
      tapIsDismiss = false,          -- ★ 应用型宿主：点击是"点按钮"，不是"关闭"
      onDown = function(x, y, slot)
        if live then live:on_down(x, y, slot) end
      end,
      onMove = function(x, y, slot)
        if live then live:on_move(x, y, slot) end
      end,
      onUp = function(x, y, slot)
        if live then live:on_up(x, y, slot) end
      end,
      onDismiss = function(who) log("dismiss 回调：" .. tostring(who)) end,
      diag = function(s) log("input: " .. tostring(s)) end,
      logfile = log_path,
    }
    log("输入模式：" .. tostring(mod.input_mode and mod.input_mode() or "?"))
    if mod.dismiss_hint then log(mod.dismiss_hint()) end
  else
    log("!! rgds_input 加载失败：" .. tostring(mod))
  end

  live = M.new{
    server      = base,
    server_src  = why,
    fonts       = fonts,
    fonts_desc  = fonts_desc,
    fonts_short = fonts_short,
    log         = log,
    input_mode  = (ok_i and mod and mod.input_mode and mod.input_mode()) or "touch",
  }
  live:start()
  log("load 完成，state=" .. tostring(live.state))
end

function M.update(dt)
  -- ★ 先读触摸再推进应用：这样"这一帧按下的按钮"和"这一帧的任务泵"
  --   落在同一个 update 里，界面不会有半帧的错位。
  if live_input and live_input.update then live_input.update() end
  if live then live:update(dt) end
end

function M.draw()
  if live then return live:draw() end
  return false
end

-- LÖVE 的鼠标/触摸回调：某些配置下 SDL 会把触摸当鼠标事件送进来。
-- ★ 但如果 evdev 那条路已经在收触摸了，这里就必须**装死** ——
--   否则同一次触摸会被处理两遍（列表翻两屏、按钮连触发）。
local function fallback_tap(x, y)
  if not live then return end
  if live_input and live_input.touch_open and live_input.touch_open() then return end
  local lx, ly = screen.to_local(x, y)
  if lx >= 0 and lx <= W and ly >= 0 and ly <= H then
    live:on_down(lx, ly, 0)
  end
end

local function fallback_release(x, y)
  if not live then return end
  if live_input and live_input.touch_open and live_input.touch_open() then return end
  local lx, ly = screen.to_local(x, y)
  live:on_up(lx, ly, 0)
end

function M.mousepressed(x, y) fallback_tap(x, y) end
function M.mousereleased(x, y) fallback_release(x, y) end
function M.touchpressed(_id, x, y) fallback_tap(x, y) end
function M.touchreleased(_id, x, y) fallback_release(x, y) end

function M.keypressed(key)
  if live_input and live_input.keypressed then live_input.keypressed(key) end
end

function M.quit()
  if live_input and live_input.detach then live_input.detach() end
  if live then
    live:log("退出（正在写报告）")
    live:snapshot()
  end
end

return M
