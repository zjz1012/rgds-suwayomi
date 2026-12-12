#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""变异探针：把应用层的 .lua 逐条改坏，验证 test_suwayomi.py 的断言**真的会红**。

为什么需要它
==========
断言绿只说明"现在没坏"，**不说明"坏了能发现"**。
显示方向这一段（第十三轮）尤其危险 —— 它的断言全是坐标数字，
很容易写成"把 W/H 写颠倒也照样绿"这种摆设。所以这里逐条把实现改坏，
要求每一条都被**指定的**那几个断言抓到（红在别处不算数）。

怎么做的
=======
把 tools/*.py 和 package/Ports/RGDS Suwayomi/*.lua 复制到一个临时目录，
在**副本**里改坏、在副本里跑测试 —— 源仓库全程只读（本机 os.remove 会被
接管成回收站操作，句柄被占时抛 OSError，所以这里**一次删除都不做**，
每轮只覆盖写）。

★ 每条变异可以指定改哪个文件（元组第 5 项，默认 suwayomi.lua）。
  第二十二轮的改造横跨 suwayomi.lua / ui.lua / net.lua ——
  只盯着 suwayomi.lua 的话，"退出按钮在加载态点不动"这类
  跨文件语义根本没有变异守着。

用法
====
    python tools/mutate_suwayomi.py            # 全跑
    python tools/mutate_suwayomi.py -k 180     # 只跑名字里含 180 的

退出码：全部抓住才 0。
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPSRC = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
LUA = os.path.join(APPSRC, "suwayomi.lua")

# (名字, 原文, 改成, 期望抓到的断言 id 里至少出现一个[, 改哪个文件[, 跑哪个测试]])
# ★ 第 5 项省略 = suwayomi.lua
# ★★ 第二十三轮：第 6 项 = 用哪个测试文件验证。
#    这一轮的断言分散在三处（总预算 -> test_suwayomi 的 S 段、
#    异步诊断 -> test_net_async 的 T 段、字节上限 -> test_imagecache 的 J 段），
#    只跑 test_suwayomi 的话，改坏 imagecache / net_async 会显示"漏网" ——
#    那不是断言弱，是**探针没去看那个文件**。假绿最伤人，所以这里必须分开。
MUTS = [
    ("push_panel 90° 用 W 当平移量（W/H 写颠倒）",
     "      g.translate(r.x + H, r.y)\n",
     "      g.translate(r.x + W, r.y)\n",
     ["I8", "I13.90", "I14.90"]),

    ("push_panel 270° 用 H 当平移量（W/H 写颠倒）",
     "      g.translate(r.x, r.y + W)\n",
     "      g.translate(r.x, r.y + H)\n",
     ["I10", "I13.270", "I14.270"]),

    ("180° 的平移量把 W/H 调了个（只有 180° 会错）",
     "      g.translate(r.x + W, r.y + H)\n",
     "      g.translate(r.x + H, r.y + W)\n",
     ["I12", "I13.180", "I14.180"]),

    ("apply_layout 竖屏时没把 W/H 换过来（画布还是 1024x768 —— 用户报的那个症状）",
     "    W, H = 768, 1024",
     "    W, H = 1024, 768",
     ["I5", "I9", "I26", "I32", "I34"]),

    ("to_logical 整个逆变换没做（四档全当 0°）",
     "  if rot == 90 then\n    X, Y = y, H - x\n"
     "  elseif rot == 270 then\n    X, Y = W - y, x\n"
     "  elseif rot == 180 then\n    X, Y = W - x, H - y\n"
     "  else\n    X, Y = x, y\n  end\n",
     "  X, Y = x, y\n",
     ["I14.90", "I14.270", "I14.180"]),

    ("to_logical 270° 把 W 写成 H（只错一档，且只错一个字母）",
     "    X, Y = W - y, x\n",
     "    X, Y = H - y, x\n",
     ["I14.270", "I19", "I20"]),

    ("to_logical 90° 只换 X/Y、忘了 H-x 那一半",
     "    X, Y = y, H - x\n",
     "    X, Y = y, x\n",
     ["I14.90", "I19"]),

    ("上屏画漫画时又退回用 self.page（第十二轮那个真 bug）",
     "  local idx = self.page\n  if self:two_page_active() then\n"
     "    local up = self:panel_pages()\n    idx = up\n  end\n",
     "  local idx = self.page\n",
     ["H6a", "H6b", "H14a"]),

    ("下屏画漫画时退回用 self.page（左起时才看得出来）",
     "  local idx = self.page\n  if self:two_page_active() then\n"
     "    local _, low = self:panel_pages()\n    idx = low\n  end\n",
     "  local idx = self.page\n",
     ["H33b", "H34b"]),

    ("panel_pages 把 90/270 判反（上屏到底在左还是在右）",
     "  local left, right = self:spread()\n  if self.rot == 270 then\n",
     "  local left, right = self:spread()\n  if self.rot == 90 then\n",
     ["I16", "I17", "I20"]),

    ("upper_side_label 写死「左页」（摸不到的那块屏唯一的线索）",
     '  if self.rot == 270 then return "上屏 · 右页" end\n',
     '  if self.rot == 270 then return "上屏 · 左页" end\n',
     ["I17"]),

    ("apply_rot 改了 W/H 却不重建视图（按钮留在旧坐标上）",
     "  apply_layout(self.rot)\n  self.pan_y = 0\n  self.pan_drag = {}\n"
     "  self:relayout()\n  return self.rot\n",
     "  apply_layout(self.rot)\n  self.pan_y = 0\n  self.pan_drag = {}\n"
     "  return self.rot\n",
     ["I5", "I26", "I32", "I34"]),

    ("close_x 又写死 1024（竖屏下按钮跑到屏外）",
     "local function close_x() return W - CLOSE_W - 12 end\n",
     "local function close_x() return 1024 - CLOSE_W - 12 end\n",
     ["I26", "I27"]),

    ("右起的配对规则写成左起（第 1 页不再单独占右）",
     "      lo = (a % 2 == 0) and a or (a - 1)   -- 偶数在左、奇数在右\n",
     "      lo = (a % 2 == 1) and a or (a - 1)   -- 偶数在左、奇数在右\n",
     ["H5b", "H3c", "H8b"]),

    ("anchor_of 不把偶数页吸附到右页（同一跨页要点两次才动）",
     "    if p % 2 == 1 then return p end\n",
     "    if p % 2 == 0 then return p end\n",
     ["H22", "H20"]),

    ("cycle_rot 的循环取错了下一档（四档转不起来）",
     "    if ROTS[i] == cur then nd = ROTS[(i % #ROTS) + 1] break end\n",
     "    if ROTS[i] == cur then nd = ROTS[i] break end\n",
     ["I21", "I22", "I23", "I24"]),

    # === 第十四轮：全屏模式 + 放大态单屏语义 =============================

    ("全屏时 title 又用 `a and nil or b` 的老写法（Lua 三元陷阱，永远拿不到 nil）",
     "  local title = nil\n"
     "  if not self.immersive then title = self:reader_title() end\n"
     "  local view = self:new_view(title)\n",
     "  local view = self:new_view(\n"
     "    self.immersive and nil or self:reader_title())\n",
     ["J11"]),

    ("全屏时照样把工具栏建出来（「加了不画」—— 屏底埋一排看不见却点得着的按钮）",
     "  if self.immersive then\n"
     "    -- ★ 全屏：工具栏按钮**一个都不加**（而不是\"加了不画\"）——\n",
     "  if false then\n"
     "    -- ★ 全屏：工具栏按钮**一个都不加**（而不是\"加了不画\"）——\n",
     ["J12", "J14"]),

    ("content_h 拿模块常量算（全屏后画面仍被「看不见的标题条」挤掉 100px）",
     "function App:content_h()\n"
     "  if self.immersive then return H end\n"
     "  return H - TITLE_H - TOOLBAR_H\n"
     "end\n",
     "function App:content_h()\n"
     "  return H - TITLE_H - TOOLBAR_H\n"
     "end\n",
     ["J9", "J16"]),

    ("content_top 全屏时没归零（内容区从标题条下面开始）",
     "function App:content_top() return self.immersive and 0 or TITLE_H end\n",
     "function App:content_top() return TITLE_H end\n",
     ["J10"]),

    ("draw_upper_body 漏掉 self.zoom（放大时上屏画回信息板，两块屏各干各的）",
     "  if self:two_page_active() or self.zoom then\n"
     "    return self:draw_upper_page(g, r)\n",
     "  if self:two_page_active() then\n"
     "    return self:draw_upper_page(g, r)\n",
     ["H14a", "J19"]),

    ("缩略图上的视口白框不跟随 pan（滚动时框钉在原地，等于没有地图小窗）",
     "  local vy = ty + self.pan_y * ratio\n",
     "  local vy = ty\n",
     ["J22"]),

    ("白框退化成整页大小（「只看到页面的一部分」这句话就变成假的）",
     "  local vw = math.min(iw * s_z, W) / s_z * ratio\n"
     "  local vh = math.min(ih * s_z, area_h) / s_z * ratio\n",
     "  local vw = tw\n"
     "  local vh = th\n",
     ["J21b"]),

    ("三条杠的 x 写死横屏的 1024（竖屏时整颗飘到屏外，唯一的出口点不着）",
     "local function hamb_x() return W - HAMB_W - 10 end\n",
     "local function hamb_x() return 1024 - HAMB_W - 10 end\n",
     ["J13b", "J17"]),

    ("缩略图没画成时报告里不写原因（上屏一片空白，却没有任何线索）",
     '  if self.zoom and self._thumb_why and self._thumb_why ~= "ok" then\n',
     '  if self.zoom and self._thumb_why and self._thumb_why == "ok" then\n',
     ["J29"]),

    ("标题条那颗【退出】改回直接退 —— 二级确认在标题栏这一处被绕开"
     "（新加按钮时最容易忘的就是这种散落入口）",
     "    always = true,\n"
     "    on_activate = function() self:ask_quit() end,\n",
     "    always = true,\n"
     "    on_activate = function() self:request_quit() end,\n",
     ["D31", "K3", "K4", "K19"]),

    ("确认层只拦住两颗按钮、不再吃掉整块屏"
     "（底下的翻页区照样收到按下，而按下那一瞬间就可能改变状态）",
     "  if self.confirm then\n"
     "    self.confirm_down = self:hit_confirm(x, y)\n"
     "    return true\n"
     "  end\n",
     "  if self.confirm then\n"
     "    self.confirm_down = self:hit_confirm(x, y)\n"
     "    if self.confirm_down then return true end\n"
     "  end\n",
     ["K13", "K15"]),

    ("只记按下落在哪颗按钮上、松手在哪不管"
     "（手指抖一下就退出，防误触只是换了个失效方式）",
     "    if hit and hit == down then\n",
     "    if down then\n",
     ["K11", "K12"]),

    ("弹层宽度写死横屏的 944（竖屏版式下被顶出屏外，和 close_x 同款坑）",
     "  local pw = math.min(W - 80, 620)\n",
     "  local pw = 944\n",
     ["K18"]),

    ("两颗按钮左右对调（【退出】跑到左边，用户按「取消」的那个习惯位置反而真退）",
     "  local cancel = { x = px + CONFIRM_PAD, y = by, w = bw, h = CONFIRM_BTN_H }\n"
     "  local ok     = { x = px + pw - CONFIRM_PAD - bw, y = by, w = bw, h = CONFIRM_BTN_H }\n",
     "  local cancel = { x = px + pw - CONFIRM_PAD - bw, y = by, w = bw, h = CONFIRM_BTN_H }\n"
     "  local ok     = { x = px + CONFIRM_PAD, y = by, w = bw, h = CONFIRM_BTN_H }\n",
     ["K6"]),

    ("阅读器上屏退回完整诊断板（用户点名的四项之外又塞回字体 / 屏幕那些行）",
     "  if self.state == \"reader\" then\n"
     "    local lines = self:upper_lines_reader()\n",
     "  if false then\n"
     "    local lines = self:upper_lines_reader()\n",
     ["L5"]),

    ("精简版里偷偷加回「字体」那一行（四项变五项，用户说的「无用数据」又回来了）",
     "  local function put(s2) out[#out + 1] = tostring(s2) end\n"
     "  put(\"服务端   \" .. self:server_desc())\n",
     "  local function put(s2) out[#out + 1] = tostring(s2) end\n"
     "  put(\"字体     \" .. tostring(self.fonts_desc))\n"
     "  put(\"服务端   \" .. self:server_desc())\n",
     ["L1", "L3"]),

    # ===== 第二十二轮：实机的「卡」与「卡死」（R 段） =====================

    # ---------------------------------------------------------------
    # 第二十三轮：实机「触摸页面锁死」+「整个系统很卡」
    # ---------------------------------------------------------------
    ("取图片列表去掉**总预算**（回到 4 次 x 30 秒 = 120 秒不动的画面）",
     "        local left  = budget - spent",
     "        local left  = 99999",
     ["S1", "S4"]),

    ("单次超时写死 30 秒（不再吃预算 —— 屏幕上那句「在等」完全看不出区别）",
     "          timeout = math.max(PAGE_MIN, left),",
     "          timeout = 30,",
     ["S4"]),

    ("预算用尽却不回 stop（后面每一步还会各等一次超时，等于没设预算）",
     "            ok = false, stop = true, budget_out = true,",
     "            ok = false, budget_out = true,",
     ["T17"], "suwayomi.lua", "test_net_async.py"),

    ("图片缓存去掉**字节上限**（回到只数张数 —— 24 张 720x4200 长条图 = 290 MB 纹理）",
     "  while #self.order > 1\n"
     "        and (#self.order > self.max_memory or self.bytes_mem > self.max_bytes) do",
     "  while #self.order > 1 and #self.order > self.max_memory do",
     ["J1", "J11"], "imagecache.lua", "test_imagecache.py"),

    ("存入新图前不减旧计数（同一 URL 算两次 -> 每次误判超限 -> 图总是黑的）",
     "  self:_forget(url)          -- 换新前先把旧的减掉，免得同一 URL 被算两次\n",
     "",
     ["J8"], "imagecache.lua", "test_imagecache.py"),

    ("worker 的面包屑不往 why 里带（通道不通时就又只剩一句「没回 hello」）",
     '        parts[#parts + 1] = "worker 面包屑：" .. table.concat(ls, " | ")\n',
     '        parts[#parts + 1] = "（面包屑已忽略）"\n',
     ["T2"], "net_async.lua", "test_net_async.py"),

    ("worker 不再先推 ping（两段式变回一段 —— 又分不清「线程没起来」和「卡在 require」）",
     '  local okp, perr = pcall(RES.push, RES, { t = "ping", why = "worker 活着" })',
     '  local okp, perr = pcall(RES.push, RES, { t = "pong", why = "worker 活着" })',
     ["T9"], "net_async.lua", "test_net_async.py"),

    ("worker 回到「假设 love 全局一定在」（require 那条兜底路没了）",
     '  local ok, m = pcall(require, "love." .. name)',
     '  local ok, m = false, "跳过"',
     ["T6"], "net_async.lua", "test_net_async.py"),

    ("reprobe 不赶走旧 worker（两个工人抢一个活，而且它们带着旧假设跑起来了）",
     "  if self.req then\n"
     '    for i = 1, #self.threads do pcall(self.req.push, self.req, "quit") end\n'
     "  end\n",
     "  -- 不赶了\n",
     ["T12"], "net_async.lua", "test_net_async.py"),

    # ---------------------------------------------------------------
    # 第二十三轮之二：服务端错误分类 + kotlin 堆栈瘦身（卡上日志铁证）
    # ---------------------------------------------------------------
    ("GraphQL 错误不再分类（kind 丢掉 —— 上层只能回到「拿不到图片列表」"
     "这句没用的话，用户除了反复点重试没有别的路）",
     "    meta.kind = M.classify_error(msg)\n",
     "    meta.kind = nil\n",
     ["P9", "P10"], "api.lua", "test_api.py"),

    ("服务端消息不再瘦身（50 行 kotlin 堆栈原样进日志和**下屏**）",
     """           L("GraphQL 错误：", oneline(msg, M.ERR_CLIP)), meta\n""",
     """           L("GraphQL 错误：", tostring(msg)), meta\n""",
     ["P6", "P8"], "api.lua", "test_api.py"),

    ("5 条变体全念出来（下屏一屏噪音；实机 41KB 日志里近 300 行就是它）",
     "  for i = 1, math.min(#errs, 3) do shown[i] = errs[i] end\n",
     "  for i = 1, #errs do shown[i] = errs[i] end\n",
     ["P13"], "api.lua", "test_api.py"),

    ("任务泵改回同步（协程那一层拿掉）—— 实机那句「整个界面会卡死，等很久才能退出」"
     "原样回来：请求又在主线程里跑完才轮到下一帧",
     "  -- ③ 起协程（不是 pcall —— 见 _advance_coro 上方的说明）\n"
     "  t.i = next_i\n"
     "  t.co_started = self.t\n"
     "  t.co_net, t.co_sleep_until = nil, nil\n"
     "  t.co = coroutine.create(function() return step.run(self, t) end)\n"
     "\n"
     "  local res = self:_advance_coro(t)\n",
     "  -- ③ 起协程（不是 pcall —— 见 _advance_coro 上方的说明）\n"
     "  t.i = next_i\n"
     "  t.co_started = self.t\n"
     "  t.co_net, t.co_sleep_until = nil, nil\n"
     "  local pok, pval = pcall(step.run, self, t)\n"
     "  local res\n"
     "  if pok then\n"
     "    if type(pval) == \"table\" then res = pval\n"
     "    else res = { ok = true, value = pval } end\n"
     "  else\n"
     "    res = { ok = false, err = tostring(pval) }\n"
     "  end\n",
     # ★ 这条变异的**唯一**目的是"拿掉协程"，别顺手改返回值形态 ——
     #   多包一层 { ok=, value= } 的话先红的是 A13/A17（on_done 拿到的东西
     #   变了），看起来像"变异改坏了别的东西"，而不是"R 段守住了异步"。
     #   形态必须和 _advance_coro 里协程 dead 那一路完全一致：
     #       if type(y) == "table" then return y end return { ok=true, value=y }
     ["R5", "R6", "R7", "R8"]),

    # ★ 第二十八轮收尾：原文要跟上 App:update 的现状（出错口已改成
    #   self:_update_failed("poll", perr)），而且变异要**真的**把 poll
    #   挪到泵后面（原来那条是整块删掉，名不副实）—— R23 盯的就是
    #   「back.poll 在 self._pump_task 之前的下标」。
    ("update 里把「收后台回件」排到「推进任务」**之后**"
     "（顺序看着无所谓，代价是每一份结果都要白搭一整帧）",
     "  local back = self.async\n"
     "  if type(back) == \"table\" and back.poll then\n"
     "    local okp, perr = pcall(back.poll, back)\n"
     "    if not okp then self:_update_failed(\"poll\", perr) end\n"
     "  end\n"
     "\n"
     "  -- ① 推进网络任务（现在这里是\"推进协程\"，不再是\"阻塞请求\"）\n"
     "  --    ★ 包 pcall（第二十八轮）：泵本身抛异常不许把整帧带走。\n"
     "  --      注意协程是 _advance_coro 里 resume 的（resume 自己就返回\n"
     "  --      (ok, err)），yield 不会跨过这里这个 pcall —— 挡不住协程。\n"
     "  do\n"
     "    local ok, err = pcall(self._pump_task, self)\n"
     "    if not ok then self:_update_failed(\"_pump_task\", err) end\n"
     "  end\n",
     "  do\n"
     "    local ok, err = pcall(self._pump_task, self)\n"
     "    if not ok then self:_update_failed(\"_pump_task\", err) end\n"
     "  end\n"
     "\n"
     "  -- ① 推进网络任务（现在这里是\"推进协程\"，不再是\"阻塞请求\"）\n"
     "  --    ★ 包 pcall（第二十八轮）：泵本身抛异常不许把整帧带走。\n"
     "  --      注意协程是 _advance_coro 里 resume 的（resume 自己就返回\n"
     "  --      (ok, err)），yield 不会跨过这里这个 pcall —— 挡不住协程。\n"
     "  local back = self.async\n"
     "  if type(back) == \"table\" and back.poll then\n"
     "    local okp, perr = pcall(back.poll, back)\n"
     "    if not okp then self:_update_failed(\"poll\", perr) end\n"
     "  end\n",
     ["R23"]),

    ("net 层不再走异步（自检过的后端被无视，请求回到同步阻塞）",
     "  if async_backend and async_backend.state == \"ok\" and can_yield() then\n",
     "  if false then\n",
     ["R5", "R7", "R8", "R27"], "net.lua"),

    ("set_busy 又变回「每次调用都作废手势 + 重置计时」"
     "（任务泵每帧都会调它 -> 用户正按着的【退出】被吹掉，"
     "而且屏幕上永远写着「已等待 0.0 秒」）",
     "  if self.busy_msg == m then return end\n"
     "  if not self.busy_msg then\n"
     "    self.busy_since = self.now\n",
     "  self.busy_since = self.now\n"
     "  if true then\n",
     ["R10", "R12", "R14"], "ui.lua"),

    ("加载态又吃掉**所有**触摸（放行名单没了）—— "
     "「画面是活的、按钮还是点不动」，实机症状只修了一半",
     "  if self.busy_msg and not (w and w.always) then return false end\n",
     "  if self.busy_msg then return false end\n",
     ["R10"], "ui.lua"),

    ("【退出】丢掉 always 标记（白名单构造不写这一行就传不进去）",
     "    always = true,\n"
     "    on_activate = function() self:ask_quit() end,\n",
     "    on_activate = function() self:ask_quit() end,\n",
     ["R10", "R25"], "suwayomi.lua"),

    ("start() 去掉引导屏分支（没配地址也硬去连 —— 别人第一次运行看到的是「连接失败」，"
     "而不是该去改哪一行）",
     # ★ 锚点只取到 end —— 后面那两行中间夹着第二十二轮加的 net_async()，
     #   把 start_connect() 也写进锚点，这条变异就会静默 SKIP（本机已发生一次）。
     #   教训：锚点带"后面还有别的语句"的部分，等于给自己埋一个会长期 SKIP 的坑。
     "  if not has(self.server) then\n"
     "    self:show_setup()\n"
     "    return self\n"
     "  end\n",
     "  if false then\n"
     "    self:show_setup()\n"
     "    return self\n"
     "  end\n",
     ["M1"]),

    # === 第二十四轮：加载态【取消】+ 同步兜底压短 + 丢弃在途 =============
    # ★ 这一组守的是用户那句「服务端下载卡住，客户端应该能主动退出下载查询界面」。
    #   把请求挪到后台只治好了"画面冻住"；加载态如果继续吃掉所有触摸、
    #   而唯一的出口又被全屏遮罩盖着，用户照样只能长按电源键。

    ("加载遮罩把【取消】也一起吃掉（看得见却点不着 —— 用户还是出不去）",
     """  if self.busy_msg then
    local cr = self:busy_cancel_rect()
    if cr and rect_contains(x, y, cr.x, cr.y, cr.w, cr.h) then
      self.busy_cancel_press = slot
      return true
    end
  end
""",
     """  if false then
    local cr = self:busy_cancel_rect()
    if cr and rect_contains(x, y, cr.x, cr.y, cr.w, cr.h) then
      self.busy_cancel_press = slot
      return true
    end
  end
""",
     ["C28"], "ui.lua", "test_ui.py"),

    ("【取消】按下就触发（手指划过也算 —— 与所有普通按钮的防误触语义相反）",
     """      self.busy_cancel_press = slot
      return true
""",
     """      self.busy_cancel_press = slot
      if self.busy_cancel.on_activate then self.busy_cancel.on_activate() end
      return true
""",
     ["C29"], "ui.lua", "test_ui.py"),

    ("【取消】松手时不检查手指还在不在按钮里（滑出去也照样取消）",
     """  if self.busy_cancel_press == slot then
    self.busy_cancel_press = nil
    local cr = self:busy_cancel_rect()
    if cr and rect_contains(x, y, cr.x, cr.y, cr.w, cr.h) then
""",
     """  if self.busy_cancel_press == slot then
    self.busy_cancel_press = nil
    local cr = self:busy_cancel_rect()
    if cr then
""",
     ["C32"], "ui.lua", "test_ui.py"),

    ("遮罩上不再画【取消】（回到「加载态里没有一个看得见的出口」）",
     """    local cr = self:busy_cancel_rect()
    if cr then
""",
     """    local cr = nil
    if cr then
""",
     ["C36", "C37"], "ui.lua", "test_ui.py"),

    ("set_busy 不再接 cancel（白名单构造漏写 -> 按钮永远出不来）",
     """  if type(opts) == "table" and opts.cancel then
    self.busy_cancel = {
""",
     """  if false then
    self.busy_cancel = {
""",
     ["C25"], "ui.lua", "test_ui.py"),

    ("cancel_task 只收遮罩、**不摘任务**"
     "（画面看着回到列表了，后台还在跑，过一会儿自己进阅读器）",
     """  local t = self.task
  if not t then return false end
  self.task = nil
""",
     """  local t = self.task
  if not t then return false end
""",
     ["U5", "U8"], "suwayomi.lua", "test_suwayomi.py"),

    ("run_task 不把 on_cancel 接到遮罩上（任务的取消声明成了摆设）",
     """  local opts
  if task.on_cancel then
""",
     """  local opts
  if false then
""",
     ["U2"], "suwayomi.lua", "test_suwayomi.py"),

    ("同步兜底不再压短超时（退回 20 秒阻塞主线程 —— 中断不了还照旧卡）",
     "  local budget   = syncing and SYNC_PAGE_BUDGET or PAGE_BUDGET\n",
     "  local budget   = PAGE_BUDGET\n",
     ["U13"], "suwayomi.lua", "test_suwayomi.py"),

    ("同步分支不立 out_of_budget"
     "（文案退回「图片可能还在后台抓取」-> 骗用户继续干等）",
     """        if not has and syncing then
          stop = true
          out_of_budget = true
        end
""",
     """        if false then
          stop = true
          out_of_budget = true
        end
""",
     ["U14"], "suwayomi.lua", "test_suwayomi.py"),

    ("abandon() 只回报数字、不清表（在途照旧挂着，done 表照旧涨）",
     """function M:abandon()
  local n = 0
  for id in pairs(self.inflight) do self.inflight[id] = nil; n = n + 1 end
  for id in pairs(self.done) do self.done[id] = nil; n = n + 1 end
  return n
end
""",
     """function M:abandon()
  local n = 0
  for id in pairs(self.inflight) do n = n + 1 end
  for id in pairs(self.done) do n = n + 1 end
  return n
end
""",
     ["W2", "W3"], "net_async.lua", "test_net_async.py"),

    ("被放弃的请求回来时照样登记进 done"
     "（done 表永远涨，还假装「这一帧收到了东西」）",
     """        self.done[id] = r
      end
    end
  end
  return n
end
""",
     """      end
      self.done[id] = r
    end
  end
  return n
end
""",
     ["W4", "W5"], "net_async.lua", "test_net_async.py"),

    # -----------------------------------------------------------------------
    # ★★ 第二十六轮：磁盘上限（P1）与显式释放（P1）、任务泵里的 GC 步进
    #    这 15 条的判据全在 test_imagecache 的 X 段与 test_suwayomi 的 V 段。
    # -----------------------------------------------------------------------

    ("★ 淘汰时不再 release（内存又回到「等 GC 时机」）",
     "    if release_img(it.img) then self.released = self.released + 1 end\n",
     "    -- 变异：不还内存\n",
     ["X21", "X22"], "imagecache.lua", "test_imagecache.py"),

    ("★ clear_memory 不再 release（换章/退出时那一次省掉）",
     "    if it and release_img(it.img) then self.released = self.released + 1 end\n",
     "    if it and false then self.released = self.released + 1 end\n",
     ["X23"], "imagecache.lua", "test_imagecache.py"),

    ("★ update 里不调 prune_once（磁盘上限等于没接上 —— 规则存在但没人跑）",
     "  self:prune_once()\n\n  if not self.dl then return self:_update_sync() end\n",
     "  if not self.dl then return self:_update_sync() end\n",
     ["X1", "X2"], "imagecache.lua", "test_imagecache.py"),

    ("★ 每会话只清一次的闸门失效（变成每帧列一次目录 = 每帧起一个 shell）",
     "  if self.disk_pruned then return nil end\n  self.disk_pruned = true\n",
     "  if false then return nil end\n  self.disk_pruned = true\n",
     ["X2"], "imagecache.lua", "test_imagecache.py"),

    ("★ 清理时不保护「正在看的页 / 在途下载」（把最急的那张删掉）",
     "      if not keep[path] then\n        if self.remove(path) then\n",
     "      if true then\n        if self.remove(path) then\n",
     ["X10", "X12", "D6", "D7"], "imagecache.lua", "test_imagecache.py"),

    ("★ 删除失败也照样记账（报告会说「清了 N 个」，其实一个都没删掉）",
     "      if not keep[path] then\n        if self.remove(path) then\n"
     "          removed = removed + 1\n          freed   = freed + (tonumber(it.size) or 0)\n"
     "        end\n      end\n",
     "      if not keep[path] then\n        self.remove(path)\n"
     "          removed = removed + 1\n          freed   = freed + (tonumber(it.size) or 0)\n"
     "      end\n",
     ["X18", "D8"], "imagecache.lua", "test_imagecache.py"),

    ("★ .part 残骸不清理（上次会话中断的半截文件永远留着）",
     "      if not keep[path] and self.remove(path) then parts = parts + 1 end\n",
     "      if false and self.remove(path) then parts = parts + 1 end\n",
     ["X13", "X15"], "imagecache.lua", "test_imagecache.py"),

    ("★ 水位清理的顺序反了（删最新的，留最旧的 —— 用户刚读过的全被删）",
     "  for i = 1, #list do\n    if total - freed <= max then break end\n",
     "  for i = #list, 1, -1 do\n    if total - freed <= max then break end\n",
     ["X6", "D5"], "imagecache.lua", "test_imagecache.py"),

    ("★ 列不出目录时假装成功（返回空结果 -> 「清了 0 个」看起来像「本来就没有」）",
     '    self:_diag("磁盘缓存清理跳过：" .. tostring(lerr))\n    return nil, lerr\n',
     '    self:_diag("磁盘缓存清理跳过：" .. tostring(lerr))\n'
     "    return { files = 0, bytes = 0, removed = 0 }\n",
     ["X16"], "imagecache.lua", "test_imagecache.py"),

    ("★ 目录名里的单引号不再拦（拼 shell 命令时那是一条注入路径）",
     '  if dir:find("\'", 1, true) then\n',
     "  if false then\n",
     ["X27"], "imagecache.lua", "test_imagecache.py"),

    ("★★ 任务泵里的 GC 步进整个失效（内存又完全靠 GC 时机）",
     "  if gi > 0 and (self.frame_n % gi) == 0 then\n"
     "    self.gc_steps = (self.gc_steps or 0) + 1\n"
     '    pcall(self.gc_fn or collectgarbage, "step")\n  end\n',
     "  if false then\n"
     "    self.gc_steps = (self.gc_steps or 0) + 1\n"
     '    pcall(self.gc_fn or collectgarbage, "step")\n  end\n',
     ["V3", "V4"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ GC 用了全停顿的 collect（掌机上就是一次可感的卡顿）",
     '    pcall(self.gc_fn or collectgarbage, "step")\n',
     '    pcall(self.gc_fn or collectgarbage, "collect")\n',
     ["V5"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ GC 节流失效（每帧都催一次 GC）",
     "  if gi > 0 and (self.frame_n % gi) == 0 then\n",
     "  if gi > 0 then\n",
     ["V2"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ 应用层不把磁盘上限传下去（规则在 imagecache 里，但没人告诉它）",
     "    disk_max_bytes = 512 * 1024 * 1024,\n",
     "    disk_max_bytes = 1,\n",
     ["V9"], "suwayomi.lua", "test_suwayomi.py"),

    ("★ 报告里不写磁盘那一行（「卡满 -> 会话存不下」这条链就看不见了）",
     '    put("图片磁盘 : " .. tostring(st.disk_files or 0) .. " 个 / " ..\n'
     '        string.format("%.1f", (st.disk_bytes or 0) / 1048576) .. " MB" ..\n'
     '        (st.disk_pruned and "" or "（本会话还没清过）") ..\n'
     '        "，上限 " .. string.format("%.0f", (st.disk_max or 0) / 1048576) ..\n'
     '        " MB，已清 " .. tostring(st.disk_removed or 0) .. " 个")\n',
     "    -- 变异：不写磁盘那一行\n",
     ["V15"], "suwayomi.lua", "test_suwayomi.py"),

    # ===== 第二十八轮 · 方案 E：每帧白干活清零 + update 异常可见 + 退出兜底 =====
    ("★★★ 退出兜底整个删掉（update 异常一挡，【退出】就永远收不了尾）",
     "  if self.quit_at > 0 and self.t >= self.quit_at then\n"
     "    self.quit_at = 0\n"
     "    self:really_quit()\n"
     "    return\n"
     "  end\n",
     "  if false then self:really_quit() end\n",
     ["X1"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ 缺图的页不再被自动补排队（负缓存之后就永远卡在载入中）",
     "  self:_ensure_wanted()\n",
     "  -- 变异：不补排队了\n",
     ["X6", "C14b"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ 补排队时连已在内存的也 request（「命中」又被每帧灌水）",
     "    if url and not im:image(url) then\n"
     "      im:request(url)\n"
     "    end\n",
     "    if url then\n"
     "      im:request(url)\n"
     "    end\n",
     ["X7"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ draw 又退回 want_page（每帧白 request，记账灌水的老毛病回来）",
     "function App:page_url(idx)\n"
     "  return self.pages and self.pages[idx] or nil\n"
     "end\n",
     "function App:page_url(idx)\n"
     "  return self:want_page(idx)\n"
     "end\n",
     ["X4", "X5", "C14"], "suwayomi.lua", "test_suwayomi.py"),

    ("★★ stats() 又退回每帧 pairs 全表数一遍（上屏每帧调它）",
     "    memory = self.n_memory,\n",
     '    memory = (function() local n = 0\n'
     "      for _ in pairs(self.memory) do n = n + 1 end return n end)(),\n",
     ["C15c"], "imagecache.lua", "test_imagecache.py"),

    ("★★ _forget 忘了减张数（stats 的 memory 数字慢慢飘高）",
     "    self.n_memory = self.n_memory - 1      -- ★ 张数与表同生共死（第二十八轮）\n"
     "    if self.n_memory < 0 then self.n_memory = 0 end\n",
     "    -- 变异：忘减\n",
     ["J1"], "imagecache.lua", "test_imagecache.py"),

    ("★★ Cache:size 又改回建 {w,h} 表（每帧 5 处调它，GC 白干活）",
     "  return e.w, e.h\n",
     "  return { w = e.w, h = e.h }\n",
     ["C14b"], "imagecache.lua", "test_imagecache.py"),

    ("★★ wrap_text 的 memo 拆掉（每帧十几次折行又开始全量重算）",
     "  local hit = memo_take(WRAP_MEMO, cols, s)     -- ★ 命中就不再逐字符折\n"
     "  if hit then\n"
     "    M.text_stats.wrap_hit = M.text_stats.wrap_hit + 1\n"
     "    return hit\n"
     "  end\n",
     "  local hit = nil\n"
     "  if hit then\n"
     "    M.text_stats.wrap_hit = M.text_stats.wrap_hit + 1\n"
     "    return hit\n"
     "  end\n",
     ["X1", "X1b"], "ui.lua", "test_ui.py"),

    ("★★ TextBlock:set_text 不再自己拷一份（append 把共享缓存表写脏）",
     "  local ls = M.wrap_text(s, self.cols)\n"
     "  local out = {}\n"
     "  for i = 1, #ls do out[i] = ls[i] end\n"
     "  self.lines = out\n",
     "  self.lines = M.wrap_text(s, self.cols)\n",
     ["X3"], "ui.lua", "test_ui.py"),

    ("★★ esc 的 memo 拆掉（带 % 的标题每帧又开始 gsub 建新串）",
     "  local hit = memo_take(ESC_MEMO, 0, t)\n",
     "  local hit = nil\n",
     ["X4"], "ui.lua", "test_ui.py"),

    ("★★ esc 快路拆掉（无 % 的也每次 gsub 建新串）",
     "  if not t:find(\"%\", 1, true) then\n",
     "  if false then\n",
     ["X4b"], "ui.lua", "test_ui.py"),

    ("★★★ main.lua 的 update 又把 pcall 的 err 丢掉（错误零痕迹）",
     "    local ok, err = pcall(impl.update, dt)\n"
     "    -- ★★ 第二十八轮：这个 err 以前被丢掉（P0，见文件顶上 fail 的说明）\n"
     '    if not ok then fail("update", err) end\n',
     "    pcall(impl.update, dt)\n",
     ["C10", "E3"], "main.lua", "test_dispatch.py"),
]


def main(argv):
    only = None
    if "-k" in argv:
        only = argv[argv.index("-k") + 1]

    run_dir = tempfile.mkdtemp(prefix="rgds-mut-")
    tools_dst = os.path.join(run_dir, "tools")
    app_dst = os.path.join(run_dir, "package", "Ports", "RGDS Suwayomi")
    os.makedirs(tools_dst, exist_ok=True)
    os.makedirs(app_dst, exist_ok=True)

    # 只搬 .py / .lua：这两样是测试真正要加载的，字体等大文件不必进副本
    for f in os.listdir(os.path.join(BASE, "tools")):
        if f.endswith(".py"):
            shutil.copy2(os.path.join(BASE, "tools", f),
                         os.path.join(tools_dst, f))
    for f in os.listdir(APPSRC):
        if f.endswith(".lua"):
            shutil.copy2(os.path.join(APPSRC, f), os.path.join(app_dst, f))

    # ★ 三个测试的失败行前缀不一样：test_suwayomi / test_imagecache 用 FAIL，
    #   test_net_async 用 XX。判据要认这两种，不然 test_net_async 的变异
    #   永远被记成"漏网"（其实是没认出来）。
    def run_tests(test_name="test_suwayomi.py"):
        tp = os.path.join(tools_dst, test_name)
        if not os.path.exists(tp):
            return (99, ["FAIL 找不到测试文件 %s" % test_name], "")
        r = subprocess.run([sys.executable, tp], cwd=run_dir,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
        return (r.returncode,
                [ln for ln in out.splitlines()
                 if ln.startswith("FAIL") or ln.startswith("XX")],
                out)

    def restore():
        # ★ 全量恢复：变异可以落在任意 .lua 上，只恢复 suwayomi.lua 会让
        #   上一条变异留在 ui.lua 里，污染下一条的结果。
        for f in os.listdir(APPSRC):
            if f.endswith(".lua"):
                shutil.copy2(os.path.join(APPSRC, f), os.path.join(app_dst, f))

    print("副本：%s" % run_dir)
    print("基线（未改坏）……")
    restore()
    t0 = time.time()
    bad = []
    for tn in ("test_suwayomi.py", "test_net_async.py", "test_imagecache.py",
               "test_api.py", "test_ui.py", "test_dispatch.py"):
        rc, fails, out = run_tests(tn)
        if rc != 0:
            bad.append((tn, fails))
    print("  基线（六个测试）用时 %.1fs" % (time.time() - t0))
    if bad:
        print("!! 基线都不绿，先修测试再谈变异：")
        for tn, fails in bad:
            print("   %s：失败 %d 项" % (tn, len(fails)))
            for f in fails[:4]:
                print("      " + f)
        return 1

    rows = []
    for mut in MUTS:
        name, old, new, expect = mut[:4]
        fname = mut[4] if len(mut) > 4 else "suwayomi.lua"
        tname = mut[5] if len(mut) > 5 else "test_suwayomi.py"
        if only and only not in name:
            continue
        restore()
        fpath = os.path.join(APPSRC, fname)
        fdst = os.path.join(app_dst, fname)
        src = io.open(fpath, encoding="utf-8").read()
        n = src.count(old)
        if n != 1:
            rows.append((name, "SKIP",
                         "[%s] 原文命中 %d 次（应为 1）" % (fname, n), ""))
            continue
        io.open(fdst, "w", encoding="utf-8", newline="").write(
            src.replace(old, new))
        rc, fails, out = run_tests(tname)
        hit = sorted({e for e in expect
                      if any(re.match(r"(?:FAIL|XX)\s+%s\b" % re.escape(e), f)
                             for f in fails)})
        if rc == 0:
            rows.append((name, "漏网",
                         "改坏了却全绿（%d 项通过）" % out.count("OK "), ""))
        elif hit:
            rows.append((name, "抓住", "红在 %s" % ",".join(hit),
                         fails[0][:78]))
        else:
            rows.append((name, "抓错",
                         "红了但不是预期断言：%s"
                         % (fails[0][:70] if fails else "?已红"), ""))
    restore()

    print()
    print("=" * 108)
    print("变异探针结果（★ 抓住 = 断言真的守住了这条语义）")
    print("=" * 108)
    ok = total = 0
    for name, verdict, detail, sample in rows:
        total += 1
        mark = {"抓住": "OK  ", "漏网": "MISS", "抓错": "BAD ", "SKIP": "SKIP"}[verdict]
        if verdict == "抓住":
            ok += 1
        print("%s %-58s %s" % (mark, name[:58], detail))
        if sample and verdict != "抓住":
            print("       %s" % sample)
    print()
    print("抓住 %d / %d" % (ok, total))
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
