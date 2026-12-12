--[[
  store.lua —— 持久化 / 配置 / 日志（阶段二所有应用共用的一层）

  ============================================================================
  为什么要把这些东西单独抽出来
  ============================================================================
  这几件事原来散在 reader.lua 里，而阶段二会有好几个地方要用同一份逻辑。
  其中 `resolve_server()` 尤其不能抄第二遍 —— 它**已经出过一次真 bug**：

      随包发布的 server.txt 前 13 行全是 `#` 注释说明，
      而当时的实现只读第一行 → 用户在卡上改地址会**静默无效**，
      退回内置默认值；日志里写着"来源：内置默认值"但没人去看，
      表现成"我明明改了，怎么还是连老地址"。

  抄一份就等于把这个 bug 抄一份。所以统一收在这里。

  ============================================================================
  这台机器上的落盘为什么这么麻烦
  ============================================================================
  RGDS Plus 是**双卡**机型：TF1 是系统卡（也有 Ports），TF2 平时放游戏（也有 Ports）。
  用户晚上测试时到底会拔哪张、前端认的是哪个挂载点，事先都不知道。
  所以凡是"要给用户看的文件"一律**写到所有可写的位置**（M.write_everywhere），
  拔哪张卡都能读到。用户没法敲命令，这是唯一的回传通道。

  ============================================================================
  ★ 本模块绝不创建目录
  ============================================================================
  目录由 launch.sh 负责（它已经 `mkdir -p logs cache`）。
  这里只在"写不进去"时退到下一个候选位置。
  理由：Lua 里建目录只能靠 `os.execute("mkdir -p ...")`，
  而那是起一个 shell —— 在沙箱里、在 Windows 上都可能出意外，
  为一个非核心功能引入这种不确定性不值得。

  ============================================================================
  对外 API
  ============================================================================
    * M.root()                    本包目录（RGDS_TT_ROOT），可能为 nil
    * M.log_path(name)            -> 路径 | nil   （第一个写得进去的）
    * M.logger(name [,echo])      -> log_fn, path
                                    ★ log_fn 在"没有附加参数"时**不做 % 格式化**，
                                      否则服务端数据里一个 `%` 就会把日志打挂
    * M.write_targets()           -> 所有可写位置
    * M.write_everywhere(f, c)    -> 写入成功的位置列表
    * M.CONFIG_NAME              统一配置文件名（config.txt）
    * M.resolve_server()          -> url, 来源说明（**未配置时 url 为 nil**）
    * M.DEFAULT_SERVER            永远为 nil（第十五轮起不再有内置地址）
    * M.credentials()             -> user, pass, 来源说明（可能全 nil）
    * M.session_path()
    * M.save_session(t)           -> ok, err
    * M.load_session([ttl])       -> tbl, err, age_seconds
    * M.clear_session()
    * M.SESSION_TTL               会话有效期（秒）
    * M.describe()                一行诊断
]]

local json = require("json")

local M = {}

-- ★★ 第十五轮：**没有**内置默认地址了（以前这里是作者自己的局域网 IP）。
--   为什么必须删掉：这个包要发给别人用，而硬编码的地址对别人一定是连不上的
--   —— 装上一看"连接失败"，用户只会认为程序坏了；而日志里那句
--   "来源：内置默认值"没人会去看。宁可**明确地未配置**，由应用弹一屏
--   告诉用户"去改 config.txt 的哪一行"，这才叫可用的通用包。
M.DEFAULT_SERVER = nil

-- ★ 统一配置文件：地址 + 用户名 + 密码在**同一个文件**里。
--   以前是两个文件（server.txt 只有地址、auth.txt 只有凭据），随包只发了
--   前者、后者根本没生成 —— 用户拿到包不知道该把密码填哪去。
M.CONFIG_NAME = "config.txt"

-- Suwayomi WebUI 的登录会话大约 25 分钟过期。
-- 取 25 分钟作为"过期前主动重登"的门槛，避免刚好卡在边界上被踢。
M.SESSION_TTL = 25 * 60

-- 双卡机型上所有"可能可写"的挂载点（本机已取证 + 常见别名）
--   /mnt/mmc    = mmcblk1p11 (vfat) —— 固件前端实际认的 Ports 入口
--   /mnt/ports  = mmcblk1p7  (ext4)
--   /mnt/sdcard = mmcblk2p1  (fuseblk，即 TF2)
M.CARD_ROOTS = {
  "/mnt/mmc", "/mnt/ports", "/mnt/sdcard",
  "/mnt/tf2", "/mnt/game", "/mnt/sdcard2", "/mnt/ext",
}

-- ---------------------------------------------------------------------------
-- 基础
-- ---------------------------------------------------------------------------
function M.root()
  local r = os.getenv("RGDS_TT_ROOT")
  if r and #r > 0 then return r end
  return nil
end

function M.write_targets()
  local out = {}
  local r = M.root()
  if r then out[#out + 1] = r end
  for _, d in ipairs(M.CARD_ROOTS) do out[#out + 1] = d end
  out[#out + 1] = "/tmp"
  return out
end

--- 所有可写位置（+ 本包目录），逐个尝试写入
--  拔哪张卡都能读到 —— 这是用户唯一的回传通道（他没法敲命令）
function M.write_everywhere(fname, content)
  local wrote = {}
  for _, d in ipairs(M.write_targets()) do
    local path = d .. "/" .. fname
    local f = io.open(path, "w")
    if f then
      f:write(content)
      f:close()
      wrote[#wrote + 1] = path
    end
  end
  return wrote
end

-- ---------------------------------------------------------------------------
-- 日志
-- ---------------------------------------------------------------------------
--- 挑一个写得进去的日志路径
--  用 "a" 打开：文件不存在会**创建**，目录不存在会失败 —— 正好当可写性探测用
function M.log_path(name)
  local cands = {}
  local r = M.root()
  if r then cands[#cands + 1] = r .. "/logs/" .. name .. ".log" end
  cands[#cands + 1] = "/tmp/rgds_" .. name .. ".log"
  for _, p in ipairs(cands) do
    local f = io.open(p, "a")
    if f then
      f:close()
      return p
    end
  end
  return nil
end

--- 造一个日志函数
--  @param name 日志名（决定文件名：<root>/logs/<name>.log）
--  @param echo 可选 function(line)，每写一行也回调一次（宿主 UI 用）
--  @return log_fn, path, lines
--
--  ★ log_fn 的关键设计：**没有附加参数时不做 % 格式化。**
--    这不是洁癖，是修一个真 bug ——
--    原来 reader.lua 里写的是 `string.format(fmt, ...)` 无条件调用，
--    而日志内容里有**服务端返回的数据**（比如探测响应片段）。
--    服务端只要返回一个 `%`（进度条文案、URL 编码残留都很常见），
--    string.format 就会抛 "invalid option '%' in format"，
--    而它是在日志函数里抛的 —— 于是"打个错误日志"本身把程序打崩了。
function M.logger(name, echo)
  local path = M.log_path(name)
  local lines = {}
  local function log(fmt, ...)
    local line
    if select("#", ...) > 0 then
      -- 有附加参数才当格式串；这时格式错误是调用方的问题，让它露出来
      line = string.format(fmt, ...)
    else
      line = tostring(fmt)
    end
    print(line)
    lines[#lines + 1] = line
    if echo then pcall(echo, line) end
    if path then
      local f = io.open(path, "a")
      if f then
        f:write(line, "\n")
        f:close()
      end
    end
    return line
  end
  return log, path, lines
end

-- ---------------------------------------------------------------------------
-- 服务端地址
-- ---------------------------------------------------------------------------
--- 逐行读一个"键值/单值"配置文件，跳过空行和 `#` 注释
--  @param path 文件路径
--  @param single true = 只取第一个有效行（server.txt）；false = 解析 k=v（auth.txt）
function M.read_config(path, single)
  local f = io.open(path, "r")
  if not f then return nil end
  local lines, kv, first = {}, nil, nil
  for raw in f:lines() do
    local line = raw:gsub("^%s+", ""):gsub("%s+$", "")
    if #line > 0 and not line:match("^#") then
      lines[#lines + 1] = line
      if first == nil then first = line end
      if not single then
        local k, v = line:match("^([%w_%-%.]+)%s*[:=]%s*(.*)$")
        if k then
          kv = kv or {}
          kv[k:lower()] = v
        end
      end
    end
  end
  f:close()
  if single then return first, lines end
  return kv, lines
end

--- 服务端地址：环境变量 > config.txt > server.txt（旧版文件） > **未配置**
--  @return url（**结尾的 / 已去掉**，未配置时为 **nil**）, 来源说明
--
--  ★★ 返回 nil 是第十五轮故意改的（原来是"兜底给一个内置地址"）：
--    通用包在没配置时**必须能区分"未配置"和"配错了"** ——
--    前者要引导用户去填，后者才该报连接失败。
--    拿默认值去撞的结果是两者长得一模一样，用户只能干看着。
function M.resolve_server()
  local e = os.getenv("RGDS_SERVER")
  if e and #e > 0 then
    return (e:gsub("/+$", "")), "环境变量 RGDS_SERVER"
  end

  local r = M.root()
  if r then
    -- ① 统一配置（推荐）：地址 + 凭据都在这里
    local kv = M.read_config(r .. "/" .. M.CONFIG_NAME, false)
    if kv then
      local v = kv.server or kv.url or kv.host
      if v and #v > 0 then
        return (v:gsub("/+$", "")), M.CONFIG_NAME
      end
    end
    -- ② 旧版文件：只有地址。留着是为了让已经改好卡的老用户不被打断
    local line = M.read_config(r .. "/server.txt", true)
    if line then
      -- ★ 逐行读到第一个非空非注释行 —— 随包的 server.txt 前 13 行都是注释。
      --   只读第一行的话，用户改地址会**静默无效**。
      return (line:gsub("/+$", "")), "server.txt（旧）"
    end
  end

  return nil, "未配置（在卡上打开 " .. M.CONFIG_NAME .. "，填 server 那一行）"
end

--- 登录凭据：环境变量 > config.txt > auth.txt（旧版文件） > 无
--  统一配置（config.txt）里就是这几行：
--      # 注释
--      user = 你的用户名
--      pass = 你的密码
--  @return user, pass, 来源说明
--
--  ★ 判据是"user 非空就算配了"：Suwayomi 可以只开用户名不给密码
--    （或者本来就没开验证），按"两个都非空"判会把这类用户挡在门外。
function M.credentials()
  local eu, ep = os.getenv("RGDS_USER"), os.getenv("RGDS_PASS")
  if eu and #eu > 0 then
    return eu, (ep or ""), "环境变量 RGDS_USER/RGDS_PASS"
  end

  local r = M.root()
  if r then
    local kv = M.read_config(r .. "/" .. M.CONFIG_NAME, false)
    if kv then
      local u = kv.user or kv.username or kv.name
      local p = kv.pass or kv.password or kv.pwd
      if u and #u > 0 then
        return u, (p or ""), M.CONFIG_NAME
      end
    end
    local kv2 = M.read_config(r .. "/auth.txt", false)
    if kv2 then
      local u = kv2.user or kv2.username or kv2.name
      local p = kv2.pass or kv2.password or kv2.pwd
      if u and #u > 0 then
        return u, (p or ""), "auth.txt（旧）"
      end
    end
  end

  return nil, nil, "未配置（" .. M.CONFIG_NAME .. " 的 user/pass 留空即可，需要登录再填）"
end

-- ---------------------------------------------------------------------------
-- 会话缓存（登录 cookie）
-- ---------------------------------------------------------------------------
-- 为什么要缓存：Suwayomi 的 UI Login 是表单登录 + session cookie。
-- 每点一次按钮就登一次，既慢又会在服务端刷出一堆会话。
-- 缓存 25 分钟，过期前主动重登。
--
-- 存在 <root>/cache/session.json —— 放在**本包目录**里而不是卡根，
-- 因为它是程序内部状态，不该在用户根目录里散垃圾。
-- 内容形如：{"cookie":"...","server":"http://...","saved_at":1789870000}
function M.session_path()
  local r = M.root()
  if r then return r .. "/cache/session.json" end
  return "/tmp/rgds_session.json"
end

--- @param t table 至少包含 cookie；可带 server / user
function M.save_session(t)
  if type(t) ~= "table" then return false, "session 必须是 table" end
  t.saved_at = os.time()
  local f = io.open(M.session_path(), "w")
  if not f then
    return false, "会话缓存写不进去（目录不存在或卡只读）"
  end
  f:write(json.encode(t))
  f:close()
  return true
end

--- @return tbl, err, age_seconds
--  过期 / 损坏 / 不存在都返回 nil + 原因（原因要写进日志，否则没法排查）
function M.load_session(ttl)
  ttl = ttl or M.SESSION_TTL
  local f = io.open(M.session_path(), "r")
  if not f then return nil, "还没有会话缓存" end
  local raw = f:read("*a")
  f:close()
  if not raw or #raw == 0 then return nil, "会话缓存是空的" end

  local ok, t = json.decode(raw)
  if not ok or type(t) ~= "table" then
    return nil, "会话缓存损坏（不是合法 JSON）"
  end

  local at = tonumber(t.saved_at)
  if not at then return nil, "会话缓存没有时间戳" end
  local age = os.time() - at
  -- age < 0：机器时间被改过 / RTC 没电。这种时候宁可重登，也不要拿一个
  -- 时间上说不清的 cookie 去试。
  if age < 0 then
    return nil, string.format("会话缓存时间戳在未来（差 %d 秒，机器时间不对？）", -age)
  end
  if age > ttl then
    return nil, string.format("会话缓存已过期（%d 秒前，上限 %d 秒）", age, ttl)
  end
  return t, nil, age
end

function M.clear_session()
  local p = M.session_path()
  if not p then return false end
  -- 不删文件，写一个空对象：删不掉也无所谓（os.remove 在只读卡上会失败）
  local f = io.open(p, "w")
  if f then
    f:write("{}")
    f:close()
    return true
  end
  return false
end

-- ---------------------------------------------------------------------------
-- 诊断
-- ---------------------------------------------------------------------------
function M.describe()
  local r = M.root() or "(未设 RGDS_TT_ROOT)"
  local wsk = {}
  for _, d in ipairs(M.write_targets()) do
    local f = io.open(d .. "/.rgds_write_probe", "w")
    if f then
      f:close()
      wsk[#wsk + 1] = d
    end
  end
  return string.format("root=%s  可写位置=%d 个[%s]  日志=%s",
    r, #wsk, table.concat(wsk, " "), tostring(M.log_path("selftest")))
end

return M
