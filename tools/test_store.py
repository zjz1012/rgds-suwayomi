#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 store.lua —— 配置读取 / 日志 / 会话缓存。

这一层里有一处**已经出过真 bug**，所以测得格外细：

    随包的 server.txt 前 13 行全是 `#` 注释说明，
    而当时的实现"只读第一行" → 用户在卡上改地址**静默无效**（退回内置默认值），
    日志写着"来源：内置默认值"却没人看，表现成"我明明改了，怎么还连老地址"。
    → 所以 B4 这条断言就是专门钉住它的。

另外 C4 钉的是另一个真 bug：
    原日志函数无条件 `string.format(fmt, ...)`，
    而日志内容里混着**服务端返回的数据**——只要里面有一个 `%`，
    就会抛 "invalid option '%' in format"。**打日志本身把程序打崩。**
"""
import os
import shutil
import sys
import tempfile

import lupa

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
STORE_LUA = os.path.join(APP, "store.lua").replace("\\", "/")
JSON_LUA = os.path.join(APP, "json.lua").replace("\\", "/")

TMP = tempfile.mkdtemp(prefix="rgds_store_")
TMPF = TMP.replace("\\", "/")
os.makedirs(os.path.join(TMP, "logs"), exist_ok=True)
os.makedirs(os.path.join(TMP, "cache"), exist_ok=True)

L = lupa.LuaRuntime(unpack_returned_tuples=True)

L.execute(r"""
package.preload["json"]  = assert(loadfile("__JSON__"))
package.preload["store"] = assert(loadfile("__STORE__"))
store = require("store")

-- 可控时钟：会话 TTL 的边界全靠它
_G.NOWT = 1789870000
local real_time = os.time
os.time = function(t) if t then return real_time(t) end return _G.NOWT end

-- 可控环境变量
_G.ENV = {}
os.getenv = function(k)
  local v = _G.ENV[k]
  if v == nil then return nil end
  return v
end

-- 一次性取一个"可能不存在"的字符串（Lua nil -> Python None 会让断言很难写）
-- ★ 名字必须够独特：第一版叫 `S`，结果 F 段里用 `_G.S` 存了会话表，
--   把**辅助函数本身覆盖掉了** —— 后面所有 call() 都报
--   "attempt to call a nil value"，而且报错点在几百行之外，非常难查。
function _RGDS_STRV(x)
  if x == nil then return "<nil>" end
  return tostring(x)
end
""".replace("__JSON__", JSON_LUA).replace("__STORE__", STORE_LUA))

results = []


def ok(name, cond, detail=""):
    results.append((bool(cond), name, detail))
    print(f"{'OK  ' if cond else 'FAIL'} {name:<64} {detail}", flush=True)
    return bool(cond)


def eq(name, actual, expected):
    good = actual == expected
    results.append((good, name, actual))
    print(f"{'OK  ' if good else 'FAIL'} {name:<64} {actual!r} (期望 {expected!r})",
          flush=True)
    return good


def call(expr):
    """求值并带回可 None 的字符串表示"""
    return str(L.eval("_RGDS_STRV(%s)" % expr))


def run(code):
    L.execute(code)


def write(path, text):
    full = os.path.join(TMP, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return full


def reset(env=None):
    os.environ.pop("RGDS_TT_ROOT", None)
    vals = {"RGDS_TT_ROOT": TMPF}
    vals.update(env or {})
    parts = ["_G.ENV = {}"]
    for k, v in vals.items():
        if v is None:
            parts.append('_G.ENV["%s"] = nil' % k)
        else:
            parts.append('_G.ENV["%s"] = "%s"' % (k, str(v).replace("\\", "/")))
    run("; ".join(parts))
    run("_G.NOWT = 1789870000")


print("=" * 94)
print("A. read_config —— 逐行解析，跳过空行和 # 注释")
print("=" * 94)
# ★ 完全照抄随包 server.txt 的真实形态：13 行注释 + 1 行地址
write("server.txt", """# ============================================================
# RGDS Suwayomi 阅读器 —— 服务端地址
# ============================================================
#
# 改法：把下面那行改成你的服务端地址，保存即可（不用重新打包）。
# 写在机内卡上：/mnt/mmc/Ports/RGDS Suwayomi/server.txt
#
# 格式要求：
#   * 一行一个地址，只取**第一个**非空、非 # 开头的行
#   * 结尾的 / 会被自动去掉，写不写都行
#   * 也可以用环境变量 RGDS_SERVER 覆盖（它的优先级更高）
#
# 下面是真正的地址：
http://192.0.2.10:4567
""")
reset()
eq("A1 ★ 前 13 行注释，地址在第 14 行 —— 必须能读到",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/server.txt", true)))'),
   "http://192.0.2.10:4567")
eq("A1b 而且读出来的是第 14 行那个，不是第一行注释",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/server.txt", true)))')
   [:4], "http")
eq("A1c 有效行数只有 1 行（其余都是注释）",
   call('(select(2, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/server.txt", true)))[1]'),
   "http://192.0.2.10:4567")

write("only_comments.txt", "# 只有注释\n\n   \n# 还是注释\n")
eq("A2 全是注释/空行 -> nil",
   call('store.read_config(_G.ENV.RGDS_TT_ROOT .. "/only_comments.txt", true)'),
   "<nil>")
eq("A3 文件不存在 -> nil",
   call('store.read_config(_G.ENV.RGDS_TT_ROOT .. "/nope.txt", true)'),
   "<nil>")

write("auth.txt", """# 登录凭据
# 格式： user=xxx  pass=yyy
user = admin
pass = hunter2

# 换了也行（键名不区分大小写）
""")
eq("A4 auth.txt 解析 k=v（键名两端空格无所谓）",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth.txt", false))).user'),
   "admin")
eq("A5 值是第二个键",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth.txt", false))).pass'),
   "hunter2")
write("auth2.txt", "User = bob\nPASS : secret\n")
eq("A6 键名大小写不敏感",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth2.txt", false))).user'),
   "bob")
eq("A7 `键: 值` 也认（不只 `=`）",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth2.txt", false))).pass'),
   "secret")
write("auth3.txt", "user=\n")
eq("A8 值是空串也要保留（不是当没写）",
   call('(select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth3.txt", false))).user'),
   "")
eq("A8b 空值不会变成 nil（Lua 里 "" 和 nil 差很远）",
   call('tostring((select(1, store.read_config(_G.ENV.RGDS_TT_ROOT .. "/auth3.txt", false))).user) == nil'),
   "false")

print()
print("=" * 94)
print("★ B. resolve_server —— 环境变量 > server.txt > 内置默认值")
print("=" * 94)
reset()
eq("B1 没有环境变量、server.txt 有地址 -> 用 server.txt",
   call("(select(1, store.resolve_server()))"), "http://192.0.2.10:4567")
eq("B2 而且来源说明指得出是哪份文件（日志靠它排查；"
   "第十五轮起旧文件会标注「（旧）」）",
   call("(select(2, store.resolve_server()))"), "server.txt（旧）")

reset(env={"RGDS_SERVER": "http://10.0.0.9:9999/"})
eq("B3 环境变量优先于 server.txt",
   call("(select(1, store.resolve_server()))"), "http://10.0.0.9:9999")
eq("B4 ★ 结尾的 / 被去掉（URL 拼接时少一个斜杠就 404）",
   call("(select(1, store.resolve_server()))"), "http://10.0.0.9:9999")
eq("B5 来源说明写明是环境变量",
   call("(select(2, store.resolve_server()))"), "环境变量 RGDS_SERVER")

write("tmponly/server.txt", "http://only-there.local:1234\n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "tmponly")})
eq("B6 换一个 root 就读到它的 server.txt（不是记住旧值）",
   call("(select(1, store.resolve_server()))"), "http://only-there.local:1234")

reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "empty_dir")})
# ★★★ 第十五轮**改掉了这里的语义**，所以断言跟着翻过来。
#   原来：什么都没配 -> 退回内置默认值（作者自己的局域网 IP）。
#   现在：什么都没配 -> nil。理由是这个包要发给别人用，
#   而"拿一个连不上的地址去撞"会让「没配置」和「配错了」长得一模一样，
#   用户看到的都是"连接失败"，根本不知道该去改什么。
eq("B7 ★★★ 什么都没配 -> **nil**（而不是退回某个内置地址）",
   call("(select(1, store.resolve_server()))"), "<nil>")
ok("B8 ★★ 而且来源说明要告诉用户**去改哪个文件的哪一行**"
   "（用户看不到文档，只能看日志和屏幕）",
   "config.txt" in str(call("(select(2, store.resolve_server()))")),
   call("(select(2, store.resolve_server()))"))

print()
print("=" * 94)
print("★ C. logger —— 打日志不能把程序打崩")
print("=" * 94)
reset()
logf = call('store.log_path("unittest")')
ok("C1 日志路径落在 <root>/logs/ 下",
   str(logf).replace("\\", "/").endswith("/logs/unittest.log"), logf)
run("_G.LOGF = store.log_path('unittest2')")
run("_G.LOG, _G.LOGP, _G.LINES = store.logger('unittest2')")
run("_G.ECHOED = {}; _G.LOG2 = store.logger('unittest3', function(l) table.insert(_G.ECHOED, l) end)")
run("_G.LOG2('echo 一行')")

run("_G.LOG('普通一行')")
run('_G.LOG("带 % 的内容：进度 50% 完成")')
eq("C2 ★ 没有附加参数时不走 format —— 内容里的 % 原样保留",
   str(L.eval("_G.LINES[2]")), "带 % 的内容：进度 50% 完成")
run('_G.LOG("服务端返回：%s 和 %d 和 %")')
eq("C3 ★ 连着多个 % 也不炸，原文落盘",
   str(L.eval("_G.LINES[3]")), "服务端返回：%s 和 %d 和 %")
run('_G.LOG("格式化 %d 个数：%s", 3, "中文")')
eq("C4 有附加参数时正常当格式串用",
   str(L.eval("_G.LINES[4]")), "格式化 3 个数：中文")
eq("C5 echo 回调收到了每一行",
   str(L.eval("_G.ECHOED[1]")), "echo 一行")
eq("C6 lines 按顺序累积（长度对得上）", str(L.eval("#_G.LINES")), "4")

with open(os.path.join(TMP, "logs", "unittest2.log"), "r", encoding="utf-8") as f:
    oncard = f.read()
ok("C7 ★ 日志真的落到卡上了（用户没法敲命令，只能拔卡看文件）",
   "带 % 的内容" in oncard, oncard.strip().splitlines()[-1:])
ok("C8 卡上的内容就是原文（% 没被吃掉）",
   "进度 50% 完成" in oncard, "")
ok("C9 前面几行也在（不是每次覆盖）", "普通一行" in oncard, "")

reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "不存在的目录")})
lp = call('store.log_path("nomansland")')
ok("C10 ★ root 不可写时不崩：要么换到别处，要么如实返回 nil",
   lp == "<nil>" or lp != "", lp)
run('_G.L2 = store.logger("nomansland2")')
run('_G.L2("照样能打日志（只是可能不落盘）")')
ok("C11 即使没有可写日志文件，打日志也不抛异常", True, "")

print()
print("=" * 94)
print("D. write_everywhere —— 双卡机型，拔哪张都能读到")
print("=" * 94)
reset()
run('_G.WROTE = store.write_everywhere("RGDS_TEST_out.txt", "内容 abc\\n")')
ok("D1 至少写成功一处",
   int(L.eval("#_G.WROTE")) >= 1, str(L.eval("_G.WROTE")))
ok("D2 返回值里包含本包目录那一处",
   any(TMPF in str(x).replace("\\", "/") for x in L.eval("_G.WROTE").values()),
   str([str(x) for x in L.eval("_G.WROTE").values()]))
with open(os.path.join(TMP, "RGDS_TEST_out.txt"), "r", encoding="utf-8") as f:
    got = f.read()
eq("D3 内容完整写出（换行也在）", got, "内容 abc\n")

print()
print("=" * 94)
print("E. credentials —— 环境变量 > auth.txt > 未配置")
print("=" * 94)
# ★ 用一个**没有 auth.txt** 的目录，否则会读到 A 段写下的那份，
#   "什么都没配"这条分支永远走不到（第一版就在这上面假通过了一次）。
os.makedirs(os.path.join(TMP, "noauth"), exist_ok=True)
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "noauth")})
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("E1 什么都没配 -> user 是 nil", str(L.eval("_G.CU")), "None")
ok("E2 来源说明要给出**怎么配**（用户看不到文档，只能看日志）"
   "—— 第十五轮起指向统一配置文件 config.txt",
   "config.txt" in str(L.eval("_G.CS")), str(L.eval("_G.CS")))
eq("E2b 没配时 pass 也是 nil", str(L.eval("_G.CP")), "None")

reset(env={"RGDS_USER": "envuser", "RGDS_PASS": "envpass"})
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("E3 环境变量优先", str(L.eval("_G.CU")), "envuser")
eq("E4 密码也跟着来", str(L.eval("_G.CP")), "envpass")
ok("E5 来源写明是环境变量", "环境变量" in str(L.eval("_G.CS")), str(L.eval("_G.CS")))

reset()
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("E6 无环境变量时用 auth.txt", str(L.eval("_G.CU")), "admin")
eq("E7 auth.txt 里的密码", str(L.eval("_G.CP")), "hunter2")
eq("E8 来源写明是哪份文件（旧文件标注「（旧）」）",
   str(L.eval("_G.CS")), "auth.txt（旧）")

write("au4/auth.txt", "user=只有用户名\n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "au4")})
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("E9 只写了 user -> user 读出来", str(L.eval("_G.CU")), "只有用户名")
eq("E10 ★ 没写 pass 时是空串而不是 nil（否则拼 form 会拼出 nil 字面量）",
   str(L.eval("_G.CP")), "")

print()
print("=" * 94)
print("★ F. 会话缓存 —— cookie 的存取与过期（Suwayomi 是 25 分钟）")
print("=" * 94)
reset()
run('store.save_session({ cookie = "JSESSIONID=abc123", server = "http://x:4567" })')
ok("F1 会话文件写出来了",
   os.path.exists(os.path.join(TMP, "cache", "session.json")),
   os.path.join(TMP, "cache", "session.json"))
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F2 读回来 cookie 一致", str(L.eval("_G.S.cookie")), "JSESSIONID=abc123")
eq("F3 server 字段也留着（用来判断是不是同一个服务端）",
   str(L.eval("_G.S.server")), "http://x:4567")
eq("F4 刚存完 age 是 0", str(L.eval("_G.AGE")), "0")

run("_G.NOWT = _G.NOWT + 600")
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F5 10 分钟后仍然有效", str(L.eval("_G.S.cookie")), "JSESSIONID=abc123")
eq("F6 age 算对了", str(L.eval("_G.AGE")), "600")

run("_G.NOWT = _G.NOWT + 901")     # 累计 1501 秒 > 25 分钟(1500)
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F7 ★ 超过 25 分钟就作废（不能让服务端来告诉我们过期了）",
   str(L.eval("_G.S")), "None")
ok("F8 而且原因要写明「过期」，便于排查",
   "过期" in str(L.eval("_G.ERR")), str(L.eval("_G.ERR")))

run("_G.NOWT = 1789870000")
run('store.save_session({ cookie = "c2" })')
run("_G.NOWT = 1789870000 - 99999")      # 机器时间被改到过去
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F9 ★ 时间戳在未来（RTC 没电/时间被改）-> 宁可重登也不要用",
   str(L.eval("_G.S")), "None")
ok("F10 原因说明指向「机器时间」", "时间" in str(L.eval("_G.ERR")),
   str(L.eval("_G.ERR")))

run("_G.NOWT = 1789870000")
with open(os.path.join(TMP, "cache", "session.json"), "w", encoding="utf-8") as f:
    f.write("{ 这不是 json")
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F11 ★ 缓存文件坏了 -> 返回 nil，不崩", str(L.eval("_G.S")), "None")
ok("F12 原因写明「损坏」", "损坏" in str(L.eval("_G.ERR")), str(L.eval("_G.ERR")))

run('store.clear_session()')
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F13 clear 之后读不出来", str(L.eval("_G.S")), "None")
ok("F14 原因写明「没有时间戳」或「还没有」（清成 {} 了）",
   "时间戳" in str(L.eval("_G.ERR")) or "还没有" in str(L.eval("_G.ERR")),
   str(L.eval("_G.ERR")))

os.remove(os.path.join(TMP, "cache", "session.json"))
run('_G.S, _G.ERR, _G.AGE = store.load_session()')
eq("F15 文件不存在 -> nil", str(L.eval("_G.S")), "None")
ok("F16 原因说明是「还没有会话缓存」", "还没有" in str(L.eval("_G.ERR")),
   str(L.eval("_G.ERR")))

print()
print("=" * 94)
print("G. 常量与诊断")
print("=" * 94)
eq("G1 SESSION_TTL = 25 分钟（和 Suwayomi 的行为对齐）",
   str(L.eval("store.SESSION_TTL")), "1500")
ok("G2 CARD_ROOTS 里必须有 /mnt/mmc（实机取证：前端真正认的 Ports 入口）",
   "/mnt/mmc" in [str(x) for x in L.eval("store.CARD_ROOTS").values()],
   str(list(L.eval("store.CARD_ROOTS").values())))
ok("G3 /mnt/sdcard（TF2）也在列表里",
   "/mnt/sdcard" in [str(x) for x in L.eval("store.CARD_ROOTS").values()], "")
reset()
d = call("store.describe()")
ok("G4 describe() 不崩，且带上 root 与可写位置数",
   "root=" in d and "可写位置" in d, d)

print()
print("=" * 94)
print("★ N. 统一配置 config.txt（第十五轮）—— 地址 + 账号密码在同一个文件里")
print("=" * 94)
# 用户原话：「服务器ip地址和账号密码配置方法要一起，现在服务器锁死，
#            我要做成通用包发出去给大家使用。」
# 这一段钉住"通用包"的四条底线：
#   ① 一个文件能配完三项             ② 没配置时**明确地**是未配置
#   ③ 老的两个文件仍然能用           ④ 随包那份不能带作者自己的地址

write("cf1/config.txt", "# 这是注释\n\nserver = http://10.1.2.3:4567\n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "cf1")})
eq("N1 ★★★ config.txt 里的 server 被读到",
   call("(select(1, store.resolve_server()))"), "http://10.1.2.3:4567")
eq("N2 ★★ 来源说明写的是 config.txt（日志里一眼看出是哪份配置生效）",
   call("(select(2, store.resolve_server()))"), "config.txt")

# ★ 根目录里还躺着 A 段写的 server.txt —— config.txt 必须赢
write("config.txt", "server = http://winner.local:1111\n")
reset()
eq("N3 ★★★ 两个文件都在时 config.txt 优先"
   "（否则用户在新文件里改了地址却不生效，而他根本不会想到还有第二处）",
   call("(select(1, store.resolve_server()))"), "http://winner.local:1111")

reset(env={"RGDS_SERVER": "http://10.0.0.9:9999/"})
eq("N4 环境变量仍然最高优先（本机调试时不用改卡）",
   call("(select(1, store.resolve_server()))"), "http://10.0.0.9:9999")

write("cf2/config.txt",
      "server = http://10.1.2.3:4567\nuser = 小明\npass = p@ss:word\n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "cf2")})
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("N5 ★★★ 账号密码从**同一个** config.txt 读出来"
   "（用户不用去找第二个文件）", str(L.eval("_G.CU")), "小明")
eq("N6 ★ 密码里的冒号和 @ 不会被截断（解析只切第一个 = 的前后空白）",
   str(L.eval("_G.CP")), "p@ss:word")
eq("N7 凭据的来源说明同样是 config.txt", str(L.eval("_G.CS")), "config.txt")

write("cf3/config.txt", "server = \n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "cf3")})
eq("N8 ★★★ server 行留空 = 未配置，返回 nil"
   "（不能返回空串 —— 那会让应用以为「配了」，然后去连一个空地址）",
   call("(select(1, store.resolve_server()))"), "<nil>")
ok("N9 ★★ 而且来源说明要指出是 config.txt 的 server 行",
   "config.txt" in call("(select(2, store.resolve_server()))")
   and "server" in call("(select(2, store.resolve_server()))"),
   call("(select(2, store.resolve_server()))"))

write("cf4/config.txt", "server = http://x.local\nuser = onlyuser\n")
reset(env={"RGDS_TT_ROOT": os.path.join(TMPF, "cf4")})
run('_G.CU, _G.CP, _G.CS = store.credentials()')
eq("N10 ★★ 只填了用户名没填密码也算配了"
   "（按「两个都非空」判会把这类用户挡在门外）", str(L.eval("_G.CU")), "onlyuser")

eq("N11 ★★★ 第十五轮起 DEFAULT_SERVER 不再是硬编码地址"
   "（以前这里是作者自己的局域网 IP，别人装上必然连不上）",
   str(L.eval("store.DEFAULT_SERVER")), "None")

# ---- 随包发出去的那一份
_cfg = os.path.join(APP, "config.txt")
ok("N12 ★★★ 随包带着一份 config.txt（用户拿到手只有这一个文件要改）",
   os.path.exists(_cfg), _cfg)
if os.path.exists(_cfg):
    with open(_cfg, encoding="utf-8") as _f:
        _raw = _f.read()
    _sv = None
    for _ln in _raw.splitlines():
        _t = _ln.strip()
        if _t[:6].lower() == "server":
            _sv = _t.split("=", 1)[1].strip() if "=" in _t else ""
            break
    eq("N13 ★★★ 随包那份的 server 行是**空的**"
       "（不然别人会被一个陌生地址带着乱撞）", _sv, "")
    ok("N14 ★ 注释里写清了格式和例子（形如 http://主机:端口）",
       "http://" in _raw, _raw[:120])
    ok("N15 ★★ user / pass 两行也在同一个文件里"
       "（不然又变回「密码往哪填」的老问题）",
       "user" in _raw and "pass" in _raw, "")
    ok("N16 ★ 还提醒了别写 localhost / 127.0.0.1（掌机上没有这个东西）",
       "localhost" in _raw or "127.0.0.1" in _raw, "")

# ---- 随包的另一半：作者的地址绝对不能跟着包走 -----------------------------
# ★ 为什么 N13（config.txt 的 server 行是空的）还不够：
#   **旧文件 server.txt 还可能在同一个目录里**，而 store.lua 把它当兜底。
#   也就是说"新文件没配"并不等于"没地址" —— 只要那个文件还在包里，
#   每个拿到包的人都会被一个陌生的局域网 IP 带着乱撞，看到的还是「连接失败」，
#   然后合理地认为这个程序是坏的。
_legacy = os.path.join(APP, "server.txt")
ok("N17 ★★★ 随包**不带**填好地址的 server.txt"
   "（它是旧文件，留着就等于替用户预设了一个陌生地址）",
   not os.path.exists(_legacy), _legacy)

def _pkg_text():
    out = []
    for _r, _ds, _fs in os.walk(APP):
        for _n in sorted(_fs):
            if _n.lower().endswith((".lua", ".sh", ".txt", ".md")):
                try:
                    out.append(open(os.path.join(_r, _n), encoding="utf-8",
                                    errors="replace").read())
                except OSError:
                    pass
    return "\n".join(out)

ok("N18 ★★★ 随包里任何文本文件都不该出现开发机的局域网地址"
   "（连注释里的例子也不行 —— 那等于把作者的网段也一起发出去）",
   "192.0.2.10" not in _pkg_text(), "")


print()
print("=" * 94)
failures = [r for r in results if not r[0]]
shutil.rmtree(TMP, ignore_errors=True)
if failures:
    print(f"失败 {len(failures)} 项：")
    for _, name, detail in failures:
        print(f"  - {name}  {detail}")
    sys.exit(1)
print(f"全部 {len(results)} 项通过 ✓")
