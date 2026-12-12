--[[
  json.lua —— 零依赖纯 Lua JSON 编解码（阶段二的地基）

  ============================================================================
  为什么要自己写一个
  ============================================================================
  阶段二全部内容都要跟 Suwayomi 的 GraphQL 打交道，而 GraphQL 的响应是 JSON。
  问题是：**LÖVE 不自带可靠的 JSON 库**。

    * `require("json")`  —— 不能指望。LÖVE 各版本打包的第三方库不一致，
                            赌它在 = 赌一个可能黑屏的启动路径。
    * `require("dkjson")` —— 同理，不在。
    * 自己解析 GraphQL 响应 —— 手写字符串匹配，遇到 `title` 里带 `"data"` 就崩。

  所以这里写一份**零依赖**的实现：只用一个 `require("json")` 就能拿到，
  不碰任何外部库，在任何 LÖVE 版本、以及离线测试环境里行为完全一致。

  ============================================================================
  ★ 必须兼容 LuaJIT / Lua 5.1（这条是真的会咬人）
  ============================================================================
  真机 LÖVE 用的是 **LuaJIT（= Lua 5.1）**，而离线测试用的 lupa 是 **Lua 5.5**。
  两边语法差异意味着"测试全绿但真机黑屏"是可能的。所以本文件里
  **刻意不用**下面这些东西：

    ✗ `goto` / `::label::`      —— 5.2+ 才有
    ✗ `//` 整除、`& | ~ << >>`  —— 5.3+ 才有
    ✗ `string.format("%d", x)` 用在**可能带小数**的值上
                                 —— 5.3+ 会直接报 "number has no integer
                                 representation"，5.1 只是截断。
                                 本文件一律先 `math.floor` 再格式化。
    ✗ `table.unpack` / `load("字符串")` 无 fallback —— 5.1 里分别是
                                 `unpack` 和 `loadstring`
    ✗ `\u{XXXX}` 字符串转义   —— 5.3+ 才有，5.1 里是普通字符
    ✗ 依赖整数/浮点子类型      —— 5.1 里所有数字都是 double

  （`tools/lua51lint.py` 会静态扫描这些写法，防止以后再踩。）

  ============================================================================
  JSON null 怎么表示（必须先说清，否则调用方会误判）
  ============================================================================
  分**两种**处理，这是刻意的取舍：

    * 对象字段里的 null  -> **Lua 的 nil**（字段等同于不存在）
          `{"manga":null}` -> `t.data.manga == nil`
          这样最常见的写法可以自然表达"没找到"：
              local d = resp.data.manga
              if not d then return "这部漫画不存在" end
          如果这里用哨兵对象，哨兵是**真值**，上面那句就永远不成立 ——
          那是最难查的一类 bug。

    * 数组元素里的 null -> **M.NULL 哨兵**（一个唯一表）
          `[1,null,3]` -> `{1, M.NULL, 3}`
          理由很实在：Lua 用 nil 表示数组空洞时，`#t` 是**未定义行为**
          （5.1 可能给 3，也可能给 1）。一旦给 1，第 3 个元素就**静默消失**了。
          用哨兵把槽位填满，`#t` 永远是准确的。
          `M.is_null(v)` 判断，或用 `M.null_to_nil` 递归转成 nil。

    * 顶层 null -> `M.decode("null")` 返回 `ok=true, value=M.NULL`
          （用 `ok` 区分"解析失败"和"结果就是 null"）
          只想要 nil 语义时用 `M.decode_or_nil`。

  ============================================================================
  对外 API
  ============================================================================
    * M.decode(s)          -> ok(boolean), value | 错误字符串, warning
                             （第三个返回值是"能用但不干净"的提示，例如
                               服务端在 JSON 后面多吐了一段日志。**不算失败**——
                               因为一次失败就意味着整个阅读器打不开，代价太大。）
    * M.decode_or_nil(s)   -> value | nil（不关心原因时用）
    * M.encode(v)          -> 字符串（永不失败；循环引用会写 "null"）
    * M.encode_pretty(v)   -> 缩进两格的字符串（写诊断文件用）
    * M.array(t)           -> 打上"这是数组"标记（空数组必需）
    * M.is_array(v)        -> 启发式判断
    * M.ARRAY_MT           -> 数组标记 metatable
    * M.NULL               -> JSON null 在**数组/顶层**里的哨兵（见上）
    * M.is_null(v)         -> v 是不是那个哨兵
    * M.null_to_nil(v)     -> 递归把哨兵换成 nil（少数场合才需要）
    * M.MAX_DEPTH          -> 嵌套上限（防恶意/畸形响应打爆栈）

  设计取舍：
    * **宁可宽容地解析，不要因为一个小毛病全盘失败** —— 服务端多打一个
      尾逗号不该让整个阅读器打不开。尾逗号 / 单引号 / 裸键名都接受。
    * 但**结构性错误必须报出来并带上位置**（"第 37 字节：期望 , 或 }"），
      否则拿到 "JSON 解析失败" 完全没法定位。
]]

local M = {}

M.MAX_DEPTH = 200

-- ---------------------------------------------------------------------------
-- 数组标记
-- ---------------------------------------------------------------------------
-- 空表是 `{}` 还是 `[]`，Lua 里无法区分。默认当**对象**
-- （因为 GraphQL 的 variables 常常就是空对象 {}），
-- 确实要空数组时用 M.array{} 显式声明。
local ARRAY_MT = { __jsontype = "array" }
M.ARRAY_MT = ARRAY_MT

--- 把一张表标记成"JSON 数组"（空表也编码成 []）
function M.array(t)
  return setmetatable(t or {}, ARRAY_MT)
end

-- ---------------------------------------------------------------------------
-- JSON null 的哨兵（只用于数组元素和顶层，见文件头的说明）
-- ---------------------------------------------------------------------------
local NULL = setmetatable({}, {
  __tostring = function() return "json.null" end,
})
M.NULL = NULL

function M.is_null(v) return v == NULL end

--- 递归把 NULL 哨兵换成 nil（连同"值为 nil 的字段"一起抹掉）
--  只在确实需要"就是一份干净的 Lua 数据"时用；平时直接用 NULL 即可。
function M.null_to_nil(v, depth)
  depth = depth or 0
  if depth > M.MAX_DEPTH then return nil end
  if v == NULL then return nil end
  if type(v) ~= "table" then return v end
  local out = {}
  for k, x in pairs(v) do
    out[k] = M.null_to_nil(x, depth + 1)
  end
  -- 保留"这是数组"的标记，别在这一步把它弄丢
  if getmetatable(v) == ARRAY_MT then setmetatable(out, ARRAY_MT) end
  return out
end

--- 是不是"该编码成数组"
function M.is_array(v)
  if type(v) ~= "table" then return false end
  local mt = getmetatable(v)
  if mt == ARRAY_MT then return true end
  if mt ~= nil then return false end          -- 别的 metatable：当对象

  local n, count = 0, 0
  for k in pairs(v) do
    if type(k) ~= "number" then return false end
    n = math.max(n, k)
    count = count + 1
  end
  if count == 0 then return false end          -- 空表默认当对象
  if n ~= count then return false end          -- 有洞或键不是 1..n
  for i = 1, n do
    if v[i] == nil then return false end
  end
  return true
end

-- ---------------------------------------------------------------------------
-- 小工具
-- ---------------------------------------------------------------------------
local function err(s, i, why)
  return string.format("第 %d 字节：%s", i, why)
end

local function is_digit(c)
  return c ~= nil and c >= "0" and c <= "9"
end

--- 码点 -> UTF-8 字节（5.1 兼容：纯算术，不用位运算）
local function utf8_char(cp)
  if cp < 0x80 then
    return string.char(cp)
  elseif cp < 0x800 then
    return string.char(
      0xC0 + math.floor(cp / 0x40),
      0x80 + (cp % 0x40))
  elseif cp < 0x10000 then
    return string.char(
      0xE0 + math.floor(cp / 0x1000),
      0x80 + (math.floor(cp / 0x40) % 0x40),
      0x80 + (cp % 0x40))
  else
    return string.char(
      0xF0 + math.floor(cp / 0x40000),
      0x80 + (math.floor(cp / 0x1000) % 0x40),
      0x80 + (math.floor(cp / 0x40) % 0x40),
      0x80 + (cp % 0x40))
  end
end

-- ---------------------------------------------------------------------------
-- 解码
-- ---------------------------------------------------------------------------
local function skip_ws(s, i)
  while true do
    local c = s:sub(i, i)
    if c == " " or c == "\t" or c == "\n" or c == "\r" then
      i = i + 1
    else
      return i
    end
  end
end

local decode_value

--- 读一个 JSON 字符串（i 指向开引号）
local function decode_string(s, i)
  local quote = s:sub(i, i)
  if quote ~= '"' and quote ~= "'" then
    return nil, err(s, i, "期望字符串（没有引号）"), i
  end
  i = i + 1
  local buf = {}
  while true do
    local c = s:sub(i, i)
    if c == "" then
      return nil, err(s, i, "字符串没有收尾引号"), i
    end
    if c == quote then
      return table.concat(buf), nil, i + 1
    end
    if c == "\\" then
      local e = s:sub(i + 1, i + 1)
      if e == "u" then
        local hex = s:sub(i + 2, i + 5)
        if #hex < 4 or not hex:match("^%x%x%x%x$") then
          return nil, err(s, i, "\\u 后面不是 4 位十六进制"), i
        end
        local cp = tonumber(hex, 16)
        i = i + 6
        -- 代理对：D800-DBFF 后面必须跟 DC00-DFFF
        if cp >= 0xD800 and cp <= 0xDBFF then
          local hex2 = s:sub(i + 2, i + 5)
          if s:sub(i, i + 1) == "\\u" and hex2:match("^%x%x%x%x$") then
            local lo = tonumber(hex2, 16)
            if lo >= 0xDC00 and lo <= 0xDFFF then
              cp = 0x10000 + (cp - 0xD800) * 0x400 + (lo - 0xDC00)
              i = i + 6
            end
          end
        end
        buf[#buf + 1] = utf8_char(cp)
      elseif e == "n" then buf[#buf + 1] = "\n"; i = i + 2
      elseif e == "t" then buf[#buf + 1] = "\t"; i = i + 2
      elseif e == "r" then buf[#buf + 1] = "\r"; i = i + 2
      elseif e == "b" then buf[#buf + 1] = "\b"; i = i + 2
      elseif e == "f" then buf[#buf + 1] = "\f"; i = i + 2
      elseif e == "/" then buf[#buf + 1] = "/";  i = i + 2
      elseif e == "\\" then buf[#buf + 1] = "\\"; i = i + 2
      elseif e == '"' then buf[#buf + 1] = '"';  i = i + 2
      elseif e == "'" then buf[#buf + 1] = "'";  i = i + 2
      elseif e == "" then
        return nil, err(s, i, "字符串以单个反斜杠结尾"), i
      else
        -- 宽容：不认识的转义就原样保留那个字符
        buf[#buf + 1] = e
        i = i + 2
      end
    else
      -- 整段无转义的字节一次性吃掉（比逐字节快很多，长正文差异明显）
      local chunk, nxt = s:match("^([^\\" .. quote .. "]+)()", i)
      if chunk and #chunk > 0 then
        buf[#buf + 1] = chunk
        i = nxt
      else
        buf[#buf + 1] = c
        i = i + 1
      end
    end
  end
end

--- 读一个数字
local function decode_number(s, i)
  local j = i
  if s:sub(j, j) == "-" then j = j + 1 end
  if not is_digit(s:sub(j, j)) then
    return nil, err(s, i, "数字开头不是数字"), i
  end
  while is_digit(s:sub(j, j)) do j = j + 1 end
  if s:sub(j, j) == "." then
    j = j + 1
    if not is_digit(s:sub(j, j)) then
      return nil, err(s, j, "小数点后面没有数字"), i
    end
    while is_digit(s:sub(j, j)) do j = j + 1 end
  end
  local e = s:sub(j, j)
  if e == "e" or e == "E" then
    j = j + 1
    local sg = s:sub(j, j)
    if sg == "+" or sg == "-" then j = j + 1 end
    if not is_digit(s:sub(j, j)) then
      return nil, err(s, j, "指数部分没有数字"), i
    end
    while is_digit(s:sub(j, j)) do j = j + 1 end
  end
  local text = s:sub(i, j - 1)
  local n = tonumber(text)
  if n == nil then
    return nil, err(s, i, "无法解析成数字：" .. text), i
  end
  return n, nil, j
end

--- 非标准但确实存在的字面量（JSON5 / 某些 JS 序列化器会吐）
--  ★ 白名单必须**精确**，不能写成"凡是字母开头的未知词都放过"。
--    因为那样的话，`tru`（被截断的 true）也会被当成 null 悄悄咽下去 ——
--    响应被截断时你会得到一堆 null，而不是一个错误。
--    这是"数据静默丢失"，比解析失败严重得多。
--    （宽容只该用在尾逗号、裸键名这种"多说了一点点"的语法糖上，
--      不该用在可能掩盖数据缺失的地方。）
local LENIENT_LITERALS = {
  NaN = true, nan = true, NAN = true,
  Infinity = true, infinity = true, INFINITY = true,
  undefined = true, UNDEFINED = true,
}

--- 读 true / false / null
local function decode_literal(s, i)
  local word = s:match("^([%a]+)", i)
  if word == nil then
    return nil, err(s, i, "无法识别的值"), i, false
  end
  if word == "true"  then return true,  nil, i + 4, true end
  if word == "false" then return false, nil, i + 5, true end
  if word == "null"  then return nil,   nil, i + 4, true end
  if LENIENT_LITERALS[word] then
    return nil, nil, i + #word, true          -- 当 null
  end
  return nil, err(s, i, "不认识的关键字：" .. word
                  .. "（是不是响应被截断了？）"), i, false
end

--- 数组（前向声明，因为要递归）
local function decode_array(s, i, depth)
  i = i + 1                                   -- 吃掉 [
  local out = {}
  i = skip_ws(s, i)
  local function done(pos)
    -- ★ 必须打上数组标记：否则 `[]` 解出来是空表 {}，
    --   再 encode 就变成 `{}` 了 —— 空数组静默变成空对象。
    return setmetatable(out, ARRAY_MT), nil, pos
  end
  if s:sub(i, i) == "]" then return done(i + 1) end
  while true do
    local v, e, nxt = decode_value(s, i, depth + 1)
    if e then return nil, e, i end
    -- ★ 元素里的 null 用哨兵填坑：若填 nil，`#out` 就是未定义行为，
    --   后面的元素会**静默消失**。
    if v == nil then v = NULL end
    out[#out + 1] = v
    i = skip_ws(s, nxt)
    local c = s:sub(i, i)
    if c == "," then
      i = skip_ws(s, i + 1)
      -- 宽容：尾逗号 [1,2,]
      if s:sub(i, i) == "]" then return done(i + 1) end
    elseif c == "]" then
      return done(i + 1)
    elseif c == "" then
      return nil, err(s, i, "数组没有收尾的 ]"), i
    else
      return nil, err(s, i, "数组里期望 , 或 ]，实际是 " .. c), i
    end
  end
end

--- 对象
local function decode_object(s, i, depth)
  i = i + 1                                   -- 吃掉 {
  local out = {}
  i = skip_ws(s, i)
  if s:sub(i, i) == "}" then return out, nil, i + 1 end
  while true do
    i = skip_ws(s, i)
    local key
    local c = s:sub(i, i)
    if c == '"' or c == "'" then
      local e
      key, e, i = decode_string(s, i)
      if e then return nil, e, i end
    else
      -- 宽容：裸键名（{a: 1}）—— 严格 JSON 不允许，但报错没意义
      local w = s:match("^([%w_%-%.]+)", i)
      if not w then
        return nil, err(s, i, "对象的键必须是字符串"), i
      end
      key = w
      i = i + #w
    end
    i = skip_ws(s, i)
    if s:sub(i, i) ~= ":" then
      return nil, err(s, i, "键 " .. tostring(key) .. " 后面期望 :"), i
    end
    i = skip_ws(s, i + 1)
    local v, e, nxt = decode_value(s, i, depth + 1)
    if e then return nil, e, i end
    out[key] = v
    i = skip_ws(s, nxt)
    local d = s:sub(i, i)
    if d == "," then
      i = skip_ws(s, i + 1)
      if s:sub(i, i) == "}" then return out, nil, i + 1 end   -- 宽容：尾逗号
    elseif d == "}" then
      return out, nil, i + 1
    elseif d == "" then
      return nil, err(s, i, "对象没有收尾的 }"), i
    else
      return nil, err(s, i, "对象里期望 , 或 }，实际是 " .. d), i
    end
  end
end

decode_value = function(s, i, depth)
  if depth > M.MAX_DEPTH then
    return nil, string.format("嵌套超过 %d 层（响应被截断或畸形？）", M.MAX_DEPTH), i
  end
  i = skip_ws(s, i)
  local c = s:sub(i, i)
  if c == "" then
    return nil, "内容为空（服务端没返回任何东西？）", i
  end
  if c == "{" then return decode_object(s, i, depth) end
  if c == "[" then return decode_array(s, i, depth)  end
  if c == '"' or c == "'" then return decode_string(s, i) end
  if c == "-" or is_digit(c) then return decode_number(s, i) end
  return decode_literal(s, i)
end

--- 解码。返回 ok, value（失败时 value 是错误字符串）, warning
--  ★ 顶层 null 返回 M.NULL（不是 nil），这样 ok 和 value 各管一件事，
--    调用方不用猜"是失败了还是结果就是空"。
function M.decode(s)
  if type(s) ~= "string" then
    return false, "输入不是字符串，而是 " .. type(s)
  end
  local i = skip_ws(s, 1)
  local v, e, nxt = decode_value(s, i, 1)
  if e then return false, e end
  if v == nil then v = NULL end
  nxt = skip_ws(s, nxt)
  local tail = s:sub(nxt)
  if #tail > 0 then
    -- 尾部还有东西：多数是服务端多吐了点日志，只警告不失败
    -- （失败的话整个阅读器就打不开了，代价太大）
    return true, v, "尾部有多余内容：" .. tail:sub(1, 40)
  end
  return true, v
end

--- 只要值，不关心错误原因（也不保留"是 null"这个信息）
function M.decode_or_nil(s)
  local ok, v = M.decode(s)
  if not ok then return nil end
  if v == NULL then return nil end
  return v
end

-- ---------------------------------------------------------------------------
-- 编码
-- ---------------------------------------------------------------------------
local ESC = {
  ['"'] = '\\"', ["\\"] = "\\\\", ["\b"] = "\\b", ["\f"] = "\\f",
  ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t",
}

-- ★ 这里用 `%c` 而不是 `%z` 或字面 `\0`：
--     `%z` 在 5.1 有、5.3+ 被删；字面 `\0` 反过来只有 5.2+ 能用在 pattern 里。
--     `%c` 两边都在，而且它匹配的是"控制字符类"，所以 subject 里的 \0 也能命中
--     （Lua 5.1 限制的是 **pattern 本身**不能含 \0，不是 subject）。
local function encode_string(s)
  local out = s:gsub('[%c\\"]', function(c)
    local e = ESC[c]
    if e then return e end
    -- 其余控制字符 -> \u00XX
    return string.format("\\u%04x", string.byte(c))
  end)
  return '"' .. out .. '"'
end

--- 数字 -> 字符串
--  ★ 5.1 里 `%d` 对 3.5 会静默截断成 3；5.3+ 会直接报错。
--    这里先判断"是不是整数"，是整数才用 %d —— 两边行为就一致了。
--
--  ★ 上限取 2^53 而不是 1e15：Suwayomi 的 uploadDate 是**毫秒**时间戳（~1.7e12）
--    虽然没超，但 manga/chapter 的 id 在别的实现里可能是雪花 ID，
--    一不小心就过 1e15 —— 那时 `%.14g` 会把 …992 写成 …000，**静默丢精度**。
--    2^53 是双精度能精确表示整数的边界，正好卡在这里。
local MAX_SAFE_INT = 9007199254740992
local function encode_number(n)
  if n ~= n then return "null" end                       -- NaN
  if n == math.huge or n == -math.huge then return "null" end
  if math.floor(n) == n and math.abs(n) <= MAX_SAFE_INT then
    return string.format("%d", math.floor(n))
  end
  local s = string.format("%.14g", n)
  -- %.14g 可能吐出 "1e+20" 这种，JSON 合法，保留
  return s
end

local encode_value

local function encode_table(v, indent, depth, seen)
  if seen[v] then return "null" end                       -- 循环引用
  seen[v] = true

  local nl, pad, pad2 = "", "", ""
  local pretty = indent ~= nil
  if pretty then
    nl   = "\n"
    pad  = string.rep(indent, depth + 1)
    pad2 = string.rep(indent, depth)
  end

  local out
  if M.is_array(v) then
    if #v == 0 then
      out = "[]"
    else
      local parts = {}
      for i = 1, #v do
        parts[#parts + 1] = pad .. encode_value(v[i], indent, depth + 1, seen)
      end
      out = "[" .. nl .. table.concat(parts, "," .. nl) .. nl .. pad2 .. "]"
    end
  else
    local keys = {}
    for k in pairs(v) do
      local t = type(k)
      if t == "string" or t == "number" then
        keys[#keys + 1] = k
      end
    end
    -- 排序：让同一份数据每次编码结果一致（便于 diff 和测试）
    table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)

    if #keys == 0 then
      out = "{}"
    else
      local parts = {}
      for _, k in ipairs(keys) do
        if v[k] ~= nil then
          parts[#parts + 1] = pad .. encode_string(tostring(k)) .. ":"
            .. (pretty and " " or "") .. encode_value(v[k], indent, depth + 1, seen)
        end
      end
      out = "{" .. nl .. table.concat(parts, "," .. nl) .. nl .. pad2 .. "}"
    end
  end

  seen[v] = nil
  return out
end

encode_value = function(v, indent, depth, seen)
  if depth > M.MAX_DEPTH then return "null" end
  local t = type(v)
  if v == nil or v == NULL then return "null" end
  if t == "boolean" then return v and "true" or "false" end
  if t == "number"  then return encode_number(v) end
  if t == "string"  then return encode_string(v) end
  if t == "table"   then return encode_table(v, indent, depth, seen) end
  -- function / userdata / thread：写 null 而不是报错，保证 encode 永不失败
  return "null"
end

function M.encode(v)
  return encode_value(v, nil, 0, {})
end

function M.encode_pretty(v)
  return encode_value(v, "  ", 0, {})
end

return M
