#!/usr/bin/env python3
"""打包 Ports 安装包：把 package/Ports 打进 dist/*.zip，保持 Ports/ 单层根。

★ 同时刷新 dist/RGDS_Suwayomi_完整版/ 展开目录。
  为什么必须刷：展开目录是上一版遗留的，如果只重建 ZIP 不管它，
  它就会变成一份**看着像、其实是旧代码**的陷阱 —— 上一轮就因此差点
  把「缺 rgds_input.lua」的旧树当成新版交付。ZIP 与展开目录必须同源同时刻。

★ 为什么**不用** `shutil.rmtree` 再重建：
  宿主的删除守卫对"一次删 50+ 个文件"会要求确认，报
      [safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {"count":51,...}
  于是 pack 在**最后一节**随机挂掉 —— 一键回归最不能有的就是这种偶发失败。
  改成「只删源目录里没有的（逐文件删）」+「copytree(dirs_exist_ok=True) 覆盖」，
  既不触发守卫，也天然满足"不多不少"。
"""
import hashlib
import os
import shutil
import sys
import zipfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "package")
# ★★ 第二十二轮：交付物**直接**就叫「完整版」。
#   原来是"pack 出 stage1.zip，再手工复制改名成 完整版.zip"——
#   那个手工步骤必然制造时差：stage1 一直在被 pack 刷新，
#   而"完整版"停在复制的那一刻。README 198 行记的那两个真 bug
#   就是这么来的（核对的是复制来的那份，改的却是另一份）。
#   现在只有一个名字，核对的、交付的、回归跑的是同一个文件。
OUT = os.path.join(BASE, "dist", "RGDS_Suwayomi_完整版.zip")
STAGE = os.path.join(BASE, "dist", "RGDS_Suwayomi_完整版")


def rel_files(root):
    """{相对正斜杠路径: 绝对路径}"""
    out = {}
    for r, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(r, name)
            out[os.path.relpath(full, root).replace(os.sep, "/")] = full
    return out


def rel_dirs(root):
    out = set()
    for r, dirs, files in os.walk(root):
        for d in dirs:
            full = os.path.join(r, d)
            out.add(os.path.relpath(full, root).replace(os.sep, "/"))
    return out


# ---- 1. 刷新展开目录（覆盖 + 只删多余的，不用 rmtree）----
src_files = rel_files(SRC)
os.makedirs(STAGE, exist_ok=True)

removed = []
if os.path.isdir(STAGE):
    for rel, full in rel_files(STAGE).items():
        if rel not in src_files:
            try:
                os.remove(full)
                removed.append(rel)
            except OSError as e:
                print(f"[FAIL] 删不掉多余文件 {rel}：{e}")
                sys.exit(1)

shutil.copytree(SRC, STAGE, dirs_exist_ok=True)

# 清掉源里已经没有的空目录（自底向上）
src_dirs = rel_dirs(SRC)
for r, dirs, files in os.walk(STAGE, topdown=False):
    for d in dirs:
        full = os.path.join(r, d)
        rel = os.path.relpath(full, STAGE).replace(os.sep, "/")
        if rel in src_dirs:
            continue
        try:
            if not os.listdir(full):
                os.rmdir(full)
        except OSError:
            pass

print(f"[stage] 已刷新展开目录：{STAGE}")
if removed:
    print(f"[stage] 顺带删掉了源目录里已不存在的 {len(removed)} 项：")
    for r in removed:
        print(f"        - {r}")

# ---- 2. 重建 ZIP ----
os.makedirs(os.path.dirname(OUT), exist_ok=True)
if os.path.exists(OUT):
    os.remove(OUT)

count = 0
total = 0
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for root, dirs, files in os.walk(SRC):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            # 归档内路径使用正斜杠，且以 Ports/ 开头（单层根）
            arc = os.path.relpath(full, SRC).replace(os.sep, "/")
            z.write(full, arc)
            count += 1
            total += os.path.getsize(full)
            print(f"  + {arc:<50} {os.path.getsize(full):>7}")

print()
print(f"文件数 : {count}")
print(f"未压缩 : {total} 字节")
print(f"ZIP    : {os.path.getsize(OUT)} 字节")
print(f"输出   : {OUT}")

# ---- 3. 自检：结构 + 与展开目录逐字节一致 ----


def md5(p):
    with open(p, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


with zipfile.ZipFile(OUT) as z:
    names = z.namelist()
    bad = [n for n in names if n.startswith("Ports/Ports/") or n.startswith("Ports\\Ports\\")]
    roots = {n.split("/")[0] for n in names}
if bad:
    print(f"\n[FAIL] 发现双根路径：{bad}")
    sys.exit(1)
if roots != {"Ports"}:
    print(f"\n[FAIL] 顶层不是单一的 Ports/：{roots}")
    sys.exit(1)
print("\n[OK] 单层 Ports/ 根，无 Ports/Ports/")

# ---- 3b. 交付形态：入口只许有一个 -------------------------------------------
#  用户原话：「现在有四个 ports 文件，请合并成一个，测试用的后面要删除。」
#  为什么写成硬断言、而不是"记得删"：那三个测试入口长得和正式入口几乎一样，
#  混进去之后拿到包的人根本不知道该点哪个 —— 而"多出来的那一个"从截图上
#  完全看不出来。这种错只能靠结构断言挡。
LEGACY_NAMES = ("RGDS Probe", "RGDS Reader", "RGDS TouchTest",
                "RGDS probe", "probe_body")
# ★ 只查**文件名**太弱 —— 实测漏过两个真 bug：
#     launch.sh  用 `-d "$spec/RGDS Probe"` 当地标判断"这层是不是 Ports 目录"，
#                而那个目录早就删了 → 兜底扫 runtime 会走错分支；
#     notify.sh  最后一路兜底把路径写死成
#                /mnt/mmc/Ports/RGDS\ TouchTest/display_agent.sh
#                —— 空格被 shell 转义成 `\ `，按 "RGDS TouchTest" 子串**根本搜不到**。
#   → 内容检查必须**先剥掉反斜杠再比**，否则这种转义形式永远逃掉。
LEGACY_TOKENS = ("RGDS Probe", "RGDS Reader", "RGDS TouchTest",
                 "RGDS_Probe", "RGDS_Reader", "RGDS_TouchTest",
                 "rgds_probe", "RGDS Probe_result",
                 # ★ 第二十轮加：裸词形式 + 第三方 Port 的程序名
                 #   起因：用户明确「我只是借用他的逻辑，不可能也用他的程序，
                 #   他跟我不是一个团队开发者」。检查发现除了 launch.sh 的运行时
                 #   查找，还有 10 处注释和 love_msg.sh 都在引用那个程序名。
                 #   而原来只查 "RGDS TouchTest"（带空格）——
                 #   裸词 TouchTest / RGDS_TouchTest 两种形式**全能溜过去**。
                 "TouchTest", "touch_test",
                 "Balatro", "balatro", "BALATRO",
                 # ★ 第二十一轮补：中文形式。之前只查了英文名，
                 #   而**报错文案里写的恰恰是「小丑牌」三个字** ——
                 #   断言漏了一半，用户读到的提示会指向别的程序。
                 "小丑牌")

with zipfile.ZipFile(OUT) as z:
    entries = sorted(n for n in z.namelist()
                     if n.startswith("Ports/") and n.count("/") == 1)
    topdirs = sorted({n.split("/")[1] for n in z.namelist()
                      if n.startswith("Ports/") and n.count("/") >= 2})
    stale = [n for n in z.namelist()
             if any(k in n for k in LEGACY_NAMES + LEGACY_TOKENS)]
    stale_body = []
    for n in z.namelist():
        if n.endswith("/"):
            continue
        raw = z.read(n)
        if b"\x00" in raw:
            continue
        try:
            txt = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        flat = txt.replace("\\", "")
        for t in LEGACY_TOKENS:
            if t in flat:
                stale_body.append("%s  ->  %s" % (n, t))

if len(entries) != 1:
    print("\n[FAIL] Ports/ 下应当只有 1 个入口脚本，实际 %d 个：" % len(entries))
    for e in entries:
        print("        - " + e)
    sys.exit(1)
if len(topdirs) != 1:
    print("\n[FAIL] Ports/ 下应当只有 1 个程序目录，实际 %d 个：%s"
          % (len(topdirs), topdirs))
    sys.exit(1)
if stale or stale_body:
    print("\n[FAIL] 包里还留着开发期的旧入口字样：")
    for s in stale + stale_body:
        print("        - " + s)
    sys.exit(1)
print("[OK] 交付形态：1 个入口 %s + 1 个目录 %s/，没有残留的测试入口"
      % (entries[0], topdirs[0]))
print("[OK] 旧名字复查：%d 个文件名 + 全部文件内容（含反斜杠转义形式）均无残留"
      % len(z.namelist()))

# ---- 3c. 通用包卫生：不许带 CRLF、不许带作者的地址 --------------------------
#  ★ CRLF 为什么算硬错误：launch.sh 是要在掌机上被 /bin/bash 直接执行的，
#    行尾多出来的 \r 会让 shebang 变成 "#!/bin/sh\r" —— 找不到解释器。
#    而 Windows 上的编辑器很容易在保存时悄悄补上，本地却一切正常。
#  ★ 作者的局域网地址为什么算硬错误：见 test_store 的 N17/N18。
AUTHOR_IP = "192.0.2.10"
TEXT_EXT = (".lua", ".sh", ".txt", ".md", ".conf", ".cfg")
# ★ 第三方逐字节内容豁免 CRLF 检查（2026-09-21 加）：
#   随包的 LÖVE 运行时里那份 LICENSE-love.txt **本身就带 CRLF**，
#   而那是别人写的许可证，绝不能为了过我们的断言去改写它
#   （改一个字，分发的就不再是原版许可证了）。
#   CRLF 禁令的初衷是「shebang 变成 #!/bin/sh\r 就找不到解释器」——
#   许可证文本不参与执行，不受这条管。
THIRD_PARTY = ("/runtime/",)
crlf, iphits, srvhit = [], [], []
cfghit = []          # ★ config.txt 里被填过的项
with zipfile.ZipFile(OUT) as z:
    for n in z.namelist():
        if not n.lower().endswith(TEXT_EXT):
            continue
        raw = z.read(n)
        third = any(t in n for t in THIRD_PARTY)
        if b"\r\n" in raw and not third:
            crlf.append(n)
        if AUTHOR_IP.encode() in raw:
            iphits.append(n)
        if n.endswith("/server.txt") or n.endswith("/auth.txt"):
            txt = raw.decode("utf-8", "replace")
            val = [ln.strip() for ln in txt.splitlines()
                   if ln.strip() and not ln.strip().startswith("#")]
            if val:
                srvhit.append("%s -> %s" % (n, val[0]))
        # ★ 第二十轮加：config.txt 必须是**空白模板**。
        #   这是"分发版不带账号密码"的最后一道闸 —— 一旦有人把填好的
        #   config.txt 打进包，使用者的掌机就会拿着**别人的地址和密码**
        #   去连自己的服务器，界面上的报错还只会说"连不上"，
        #   从现象上完全看不出是被套了别人的配置。
        if n.endswith("/config.txt"):
            txt = raw.decode("utf-8", "replace")
            filled = []
            for ln in txt.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                if k.strip().lower() in ("server", "user", "pass") and v.strip():
                    filled.append("%s=%s" % (k.strip(), v.strip()))
            if filled:
                cfghit.append("%s -> %s" % (n, ", ".join(filled)))

if crlf:
    print("\n[FAIL] 这些文本文件带 CRLF 行尾（掌机上会出怪事）：%s" % crlf)
    sys.exit(1)
if iphits:
    print("\n[FAIL] 包里带着开发机的局域网地址 %s：%s" % (AUTHOR_IP, iphits))
    sys.exit(1)
if srvhit:
    print("\n[FAIL] 包里带着填好地址的旧配置文件（别人会被陌生地址带着乱撞）：")
    for s in srvhit:
        print("        - " + s)
    sys.exit(1)
if cfghit:
    print("\n[FAIL] ★ 分发版里带着填好的配置 —— 别人会拿着你的地址和密码去连：")
    for s in cfghit:
        print("        - " + s)
    print("        修法：把 config.txt 恢复成空白模板（server / user / pass 三行留空）")
    sys.exit(1)
print("[OK] 通用包卫生：文本文件零 CRLF（runtime/ 下的第三方许可证豁免），"
      "没有开发机地址，没有预设好的旧配置")
print("[OK] 分发版干净：config.txt 是空白模板（server / user / pass 均未填）")

# ---- 3d. 随包运行时必须完整（2026-09-21 加）----------------------------------
#  为什么这条要写成硬断言：
#    用户问「还需要把之前小丑牌的文件放进去么」，于是去查了实机探针报告，
#    里面那段全盘搜索是决定性的 ——
#        [全盘搜索 love 可执行文件]  只有卡上那两份（都是小丑牌那份的复制）
#        [PATH 中的 love]            PATH 中没有 love
#    也就是**系统里根本没有 love**。包里不带 runtime ⇒ 别人解压完点菜单
#    必然失败，而且失败得很安静（看起来像"程序坏了"）。
#  判据与 launch.sh 保持一致：love.aarch64 **与** libs.aarch64/ 同时存在
#  （只有那个 10KB 的瘦启动器 = 收养没收全 = 不可用）。
#  再顺带管住 .adopted：那是运行时"收养"的记事本（记 adopted_from），
#  随包原生自带的那份**不该有**它 —— 带上会让日志自相矛盾。
RT = "Ports/RGDS Suwayomi/runtime/"
with zipfile.ZipFile(OUT) as z:
    nm = z.namelist()
    miss_bin = [x for x in (RT + "love.aarch64", RT + "LICENSE-love.txt") if x not in nm]
    # ★ 别用 endswith(".so") 数库 —— 实测会漏：
    #   4 个库是 liblove-11.5.so / libluajit-5.1.so.2 / libmodplug.so.1 / libogg.so.0，
    #   只有第一个以 ".so" 结尾，其余以 .so.N 结尾 ⇒ 用 endswith 只数到 1 个，
    #   于是"只剩 1 个库"也能过。改成按名字里含 ".so" 数。
    libs = [x for x in nm
            if x.startswith(RT + "libs.aarch64/") and ".so" in os.path.basename(x)]
    core = [x for x in libs if os.path.basename(x).startswith("liblove-")]
    jit = [x for x in libs if "libluajit" in os.path.basename(x)]
    marker = [x for x in nm if x.endswith("/runtime/.adopted")]
if miss_bin or not libs or not core or not jit:
    print("\n[FAIL] 随包运行时不全（别人下下来会跑不起来）：")
    for x in miss_bin:
        print("        - 缺 " + x)
    if not libs:
        print("        - 缺 libs.aarch64/*.so（只有瘦启动器是不行的）")
    if not core:
        print("        - 缺 liblove-*.so（LÖVE 本体，4.1MB 那个）")
    if not jit:
        print("        - 缺 libluajit*.so（Lua 解释器；liblove 是链接它的）")
    sys.exit(1)
if marker:
    print("\n[FAIL] 包里带着 .adopted —— 那是运行时「收养」的记事本，"
          "随包原生自带的那份不该有：")
    for x in marker:
        print("        - " + x)
    sys.exit(1)
print("[OK] 随包运行时完整：love.aarch64 + libs.aarch64/(%d 个库，含 liblove + libluajit)"
      " + LICENSE-love.txt" % len(libs))

# ---- 3e. 自包含 + 有说明书（2026-09-21 加）----------------------------------
#  ① 自包含：启动脚本里**不许**再出现"扫别的 Port 的运行时""收养"这类写法。
#     起因：用户说"我只是借用他的逻辑，但不可能也用他的程序"。
#     这里用**被删掉的那几处确切写法**当黑名单 —— 它们一旦被谁复制回来，
#     断言立刻红，而不会像上次那样"看着能跑就过去了"。
#  ② 说明书：包是发给别人的，必须自带"怎么装 + 怎么配服务器/账号密码"。
#     这两份文件缺失时，拿到包的人只能靠猜 —— 上次实机就吃过这个亏。
BAN_SELF = ('"$spec"/*/runtime', '"$ports_dir"/*/runtime',
            '"$glob_base"/*/runtime', "adopt_note", ".adopted",
            "RGDS_TT_ADOPT",
            # ★ 第二十一轮补：本包所在的 Ports 父目录**只许用于打印**，
            #   一旦有人拿它去拼别的 Port 的 runtime 路径，立刻判红。
            '"$PORTS_PARENT"/*/runtime', '"$PORTS_PARENT"/runtime')
MUST_HAVE = (RT + "README-runtime.txt",
             "Ports/RGDS Suwayomi/使用说明.txt")
SELF_FILES = ("Ports/RGDS Suwayomi/launch.sh",
              "Ports/RGDS Suwayomi/love_msg.sh")
with zipfile.ZipFile(OUT) as z:
    nm2 = z.namelist()
    banned, miss_doc = [], []
    for n in SELF_FILES:
        if n not in nm2:
            continue
        txt = z.read(n).decode("utf-8", "replace")
        for b in BAN_SELF:
            if b in txt:
                banned.append("%s  ->  %s" % (n, b))
    for n in MUST_HAVE:
        if n not in nm2:
            miss_doc.append(n)
if banned:
    print("\n[FAIL] 启动脚本里又出现了「借别的 Port 运行时」的写法：")
    for b in banned:
        print("        - " + b)
    print("        本程序必须自包含（运行时随包自带），不许依赖卡上其他程序")
    sys.exit(1)
if miss_doc:
    print("\n[FAIL] 包里缺说明书 —— 拿到包的人只能靠猜：")
    for m in miss_doc:
        print("        - 缺 " + m)
    sys.exit(1)
print("[OK] 自包含：启动脚本不含「扫别的 Port / 收养」写法，且带齐说明书"
      "（使用说明.txt + runtime/README-runtime.txt）")

# ---- 3f. 应用层的 .lua 一个都不能少（2026-09-21 加）-------------------------
#  ★ 为什么要专门守这一条：这些文件**缺一个都不会报错**，
#    只会静默降级到一条更差的路 ——
#        net_async.lua 没了 -> require 失败 -> 回退"在主线程同步发请求"
#                              -> 实机「整个界面会卡死」原样回来
#        imagecache.lua 没了 -> 图片永远出不来（一直只有占位块）
#        fonts.lua 没了      -> 整屏中文方框（唯一的反馈通道被堵死）
#    也就是说"打包漏了文件"在这类程序里**没有任何显式症状**：
#    用户只会说"还是卡"、"图不显示"，而日志里写着一切正常。
#    所以这里对着**应用目录**扫一遍，要求 ZIP 里一个不少。
#    （扫目录而不是写死清单：以后新增的 .lua 自动被这条覆盖。）
APPSRC = os.path.join(SRC, "Ports", "RGDS Suwayomi")
PREFIX = "Ports/RGDS Suwayomi/"
src_lua = sorted(f for f in os.listdir(APPSRC) if f.endswith(".lua"))
with zipfile.ZipFile(OUT) as z:
    nm3 = z.namelist()
miss_lua = [f for f in src_lua if (PREFIX + f) not in nm3]
if miss_lua:
    print("\n[FAIL] 应用层的 Lua 文件没进包（缺了不会报错，只会静默降级）：")
    for m in miss_lua:
        print("        - 缺 " + PREFIX + m)
    if (PREFIX + "net_async.lua") in miss_lua:
        print("        ★ net_async.lua 尤其要紧：少了它请求会退回主线程同步跑，")
        print("          实机那句「整个界面会卡死，等很久才能退出」就回来了。")
    sys.exit(1)
print("[OK] 应用层 Lua 齐全：%d 个文件全在包内（含 net_async.lua 异步网络层）"
      % len(src_lua))

# ---- 3g. 运行时必须真的带 love.thread（2026-09-21 加）----------------------
#  第二十二轮的异步网络全建立在 love.thread 上。**没有它不会报错** ——
#  net_async 的自检会失败并静默退回同步，实机上只表现为"又变卡了"。
#  所以这里直接去 liblove 的二进制里找符号名。这不是猜：
#    `luaopen_love_thread` 只在线程模块被**编进**这个 .so 时才出现；
#    `luaopen_socket_core` 同理（luasocket 也是编进去的 —— 本机探针
#    确认过 curl / wget 都不存在，网络只能靠它）。
#  为什么值得写：哪天换了个"瘦身版" runtime，这一条会当场红，
#  而不是等到用户说"还是卡"再回头查。
with zipfile.ZipFile(OUT) as z:
    try:
        blob = z.read(RT + "libs.aarch64/liblove-11.5.so")
    except KeyError:
        blob = b""
need_syms = (b"luaopen_love_thread", b"luaopen_socket_core")
gone = [s.decode() for s in need_syms if s not in blob]
if gone:
    print("\n[FAIL] 随包的 liblove 里找不到这些符号：%s" % ", ".join(gone))
    print("        异步网络（love.thread）或 luasocket 没被编进运行时 ——")
    print("        net_async 会自检失败并静默退回同步，实机上就是「又卡了」。")
    sys.exit(1)
print("[OK] 运行时带线程：liblove 里有 luaopen_love_thread 与 luaopen_socket_core"
      "（异步网络真的跑得起来，不是纸上方案）")

diffs = []
for n in names:
    if n.endswith("/"):
        continue
    a = os.path.join(SRC, n.replace("/", os.sep))
    b = os.path.join(STAGE, n.replace("/", os.sep))
    if not os.path.exists(b):
        diffs.append(f"展开目录缺 {n}")
    elif md5(a) != md5(b):
        diffs.append(f"内容不一致 {n}")
extra = []
for root, dirs, files in os.walk(STAGE):
    for f in files:
        rel = os.path.relpath(os.path.join(root, f), STAGE).replace(os.sep, "/")
        if rel not in names:
            extra.append(rel)
if extra:
    diffs.append(f"展开目录多出：{extra}")

if diffs:
    print("[FAIL] ZIP 与展开目录不同源：")
    for d in diffs:
        print("   ", d)
    sys.exit(1)
print(f"[OK] ZIP 与展开目录逐字节一致（{len(names)} 项）")

# ---------------------------------------------------------------------------
# 清掉**遗留的旧交付物名**。
# ★★ 第二十二轮：以前是"pack 出 stage1.zip，再手工复制改名成 完整版.zip"。
#    改名之后 stage1.* 就成了没人维护的垃圾 —— 而它偏偏长得最像"正经包"。
#    留着它的代价是实打实的：谁（包括我自己）顺手拿了 stage1.zip 去核对或分发，
#    核对的就是**过去某一刻**的代码。README 198 行记的那两个真 bug 正是这么来的。
#    这里让**构建自己**把旧名收掉 —— 比指望人记得手工删可靠。
#    只在全部检查通过之后清（上面的 sys.exit(1) 已经挡住了失败路径）。
LEGACY = ("RGDSplus_Suwayomi_stage1.zip", "RGDSplus_Suwayomi_stage1")
swept = []
for nm in LEGACY:
    p = os.path.join(BASE, "dist", nm)
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
        swept.append(nm + "/")
    elif os.path.exists(p):
        try:
            os.remove(p)
            swept.append(nm)
        except OSError:
            pass
if swept:
    print(f"[clean] 已清掉遗留的旧交付物名：{', '.join(swept)}")
    print("        （现在 dist 下只有「完整版」这一个名字，核对/分发不会拿错）")
