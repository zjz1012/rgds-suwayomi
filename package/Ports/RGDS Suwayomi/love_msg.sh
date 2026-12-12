#!/bin/bash
# =============================================================================
# RGDS Plus 上屏兜底 —— 用 LÖVE 显示一段文字
# =============================================================================
# 为什么需要它：
#   /bin/weston-terminal 在本机**任何选项都被拒**（连 usage 里列着的 --shell=
#   都不接受，实测存活 44ms），而本程序的触摸链路已实机证实 **LÖVE 一定能上屏**。
#   所以把"显示一段文字"交给 LÖVE —— 这是最后也最可靠的通道。
#
# ★ 2026-09-20 第二轮修正：这条通道的优势现在是【关闭方式最灵活】——
#   msgbox 走了 rgds_input，支持 触摸点击 / 手柄键 / 键盘 / 鼠标 四种关闭方式，
#   因为本机根本没有键盘（按键全在手柄类设备上），只挂 love.keypressed 是没用的。
#
#   ⚠️ 但 LÖVE 兜底会【独占】触摸设备（EVIOCGRAB），
#      所以只应在 weston-terminal 通道全灭时才用它 —— notify.sh /
#      probe_body.sh 里的调用顺序已经保证了这一点。
#
# ★ 2026-09-20 第三轮修正：按键真的能用了 —— 但要让调用方认账
# -----------------------------------------------------------------------------
# msgbox 里按任意键会**主动退出**（这才是"按键有效"的直接证据）。
# 可是调用方一律靠「进程存活时长」判断成败，提前退出会被误判成"没出窗口"。
# 所以 msgbox 每次因输入退出时写一个标记文件。
#
# ★★ 关键设计：**不要依赖"标记有没有被删掉"**，而要看"标记是不是这一轮写的"。
#
#   为什么：最初的做法是"起窗口前 rm -f 标记，跑完看标记在不在"。
#   但只要 rm 静默失败一次（只读挂载 / vfat 卡 / 权限 / 卡上残留句柄 ——
#   本机调试时还遇到过被安全策略拦掉的 rm 函数），上一轮的标记就会
#   冒充这一轮，把"没人操作"报成"按键生效"。
#   **给错数据比没数据更糟**：用户会以为按键修好了，其实没有。
#
#   所以改成时间戳判定：
#     起窗口前 `: > logs/.launch_stamp`（纯 bash 内建重定向，零外部依赖）
#     跑完后要求标记文件 **比 stamp 更新**（bash 的 `-nt`）才算本轮产生。
#   rm 仍然照做（能删掉更好），但**判定不再依赖它**。
#
#   标记位置（两个都看，因为 logs/ 建不出来时 msgbox 会退到 /tmp）：
#       $RGDS_TT_ROOT/logs/input_seen.flag
#       /tmp/rgds_input_seen.flag
# -----------------------------------------------------------------------------
#
# ★★ 2026-09-20 第四轮修正：两件事
#
#   ① **msgbox 不再是独立游戏目录**（这个是个真 bug，修前它根本关不掉）
#      原来：love <app>/msgbox ...
#      而 LÖVE 的 require 是**沙箱**的，只能在"游戏目录"里找模块 →
#          require("rgds_input")  ->  <app>/msgbox/rgds_input.lua  -> 没有
#      于是输入层静默加载失败（包在 pcall 里，只写日志），
#      msgbox **没有任何关闭手段**，只能等它跑满 hold 秒。
#      而本脚本又用"存活时长"判成功，正好把这个故障盖住了。
#      现在：love <app> msgbox <body> <title> <hold>
#           由 <app>/main.lua 分发到 <app>/msgbox_app.lua，与其他应用共用模块。
#
#   ② **本版纯触摸**：物理按键通路默认关闭（RGDS_INPUT_KEYS=1 可开）。
#      触摸是实机验证过的。关闭动作以"点屏幕"为准。
#
# 用法：
#   love_msg.sh <正文文件> [标题] [停留秒]
#
# ★ 退出码（调用方按这个判，别去解析 stdout）：
#     10  = 窗口出现过，**且捕获到输入**（触摸点击真的有效）★
#     0   = 窗口出现过，无人操作（跑满时长 / 被 timeout 掐）
#     2   = 找不到完整的 LÖVE 运行时
#     其它 = 失败
# =============================================================================

set -u

BODY="${1:-}"
TITLE="${2:-RGDS}"
HOLD="${3:-15}"

[ -z "$BODY" ] || [ ! -r "$BODY" ] && exit 1

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) 2>/dev/null || SELF_DIR=""
APP_DIR="${RGDS_APP_DIR:-$SELF_DIR}"

# ★ msgbox 现在是 APP_DIR 里的一个应用模块（由 main.lua 分发），
#   不再是独立游戏目录 —— 独立目录会让 require("rgds_input") 在沙箱里找不到，
#   输入层静默失效，那个窗口就永远关不掉。
[ -r "$APP_DIR/main.lua" ] || exit 1

LOG="${RGDS_MSG_LOG:-${TMPDIR:-/tmp}/rgds_love_msg.log}"
_mdiag() { printf '%s %s\n' "$(date '+%H:%M:%S' 2>/dev/null || echo '--:--:--')" "$1" >> "$LOG" 2>/dev/null; }

# --- 输入标记文件 + 本轮时间戳基准 ---
_logs_dir="${RGDS_TT_ROOT:-$APP_DIR}/logs"
mkdir -p "$_logs_dir" 2>/dev/null || true
FLAG_APP="$_logs_dir/input_seen.flag"
FLAG_TMP="/tmp/rgds_input_seen.flag"
STAMP="$_logs_dir/.launch_stamp"

# : > 是纯 shell 重定向，不 fork 任何外部命令（本机每次 fork 要 0.5s+）
: > "$STAMP" 2>/dev/null || STAMP=""
# 能删就删（干净些），但下面的判定不依赖这一句成功
rm -f "$FLAG_APP" "$FLAG_TMP" 2>/dev/null || true
rm -f "$_logs_dir/msg.log" 2>/dev/null || true

# 标记必须"比 stamp 新"才算本轮产生；没有 stamp 基准时退回旧行为
_fresh_flag() {
    [ -f "$1" ] || return 1
    [ -z "$STAMP" ] && return 0
    [ "$1" -nt "$STAMP" ]
}


# --- 定位 LÖVE 运行时 ---
# ★ 本包**自带**运行时（runtime/），不依赖卡上任何其他程序。
#   love.aarch64 只是"瘦启动器"，真正实现在同目录的 libs.aarch64/ ——
#   只认有 love.aarch64 就返回是错的（拿去跑必然失败）。
#   判据：**两者同时存在**。
find_love() {
    local d
    # 1) 自己目录的 runtime/（正常情况下走这条）
    for d in "$APP_DIR/runtime" "$SELF_DIR/runtime"; do
        if [ -f "$d/love.aarch64" ] && [ -d "$d/libs.aarch64" ]; then
            printf '%s' "$d/love.aarch64"; return 0
        fi
    done
    # 2) 环境变量指定（调试 / 特殊机型用，不是给最终用户的配置项）
    if [ -n "${RGDS_TT_LOVE:-}" ]; then
        if [ -d "$RGDS_TT_LOVE" ] && [ -f "$RGDS_TT_LOVE/love.aarch64" ] \
           && [ -d "$RGDS_TT_LOVE/libs.aarch64" ]; then
            printf '%s' "$RGDS_TT_LOVE/love.aarch64"; return 0
        fi
        if [ -x "$RGDS_TT_LOVE" ]; then
            printf '%s' "$RGDS_TT_LOVE"; return 0
        fi
    fi
    # 3) 系统自带（部分机型有；本机实测没有，只作最后兜底）
    command -v love 2>/dev/null && return 0
    for d in /usr/bin/love /usr/local/bin/love; do
        [ -x "$d" ] && { printf '%s' "$d"; return 0; }
    done
    return 1
}

LOVE_BIN=$(find_love)
if [ -z "$LOVE_BIN" ] || [ ! -f "$LOVE_BIN" ]; then
    _mdiag "找不到可用的 love.aarch64（需要 love.aarch64 + 同目录 libs.aarch64）"
    # 把候选状态列出来，便于对症下药
    _rtc="$APP_DIR/runtime"
    _mdiag "  候选 $_rtc: love=$([ -f "$_rtc/love.aarch64" ] && echo 有 || echo 无) libs=$([ -d "$_rtc/libs.aarch64" ] && echo 有 || echo 无)"
    _mdiag "  期望：程序目录下 runtime/ 里同时有 love.aarch64 与 libs.aarch64/"
    _mdiag "  修法：重新解压压缩包并选「全部替换」覆盖一遍"
    exit 2
fi

_mdiag "选用运行时：$LOVE_BIN"
_libs_check="$(dirname "$LOVE_BIN")/libs.aarch64"
[ -d "$_libs_check" ] || _mdiag "!! 警告：$_libs_check 不存在，LÖVE 可能起不来"

# FAT/exFAT 丢可执行位 → 必须补回来
if [ ! -x "$LOVE_BIN" ]; then
    chmod +x "$LOVE_BIN" 2>/dev/null
    [ -x "$LOVE_BIN" ] || { _mdiag "chmod +x 失败：$LOVE_BIN"; exit 2; }
fi

LIBS_DIR="$(dirname "$LOVE_BIN")/libs.aarch64"

# --- LÖVE 启动环境（本机 RGDS Plus 上已实机验证过的一组）---
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/var/run}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export SDL_VIDEODRIVER=wayland
export SDL_VIDEO_DOUBLE_BUFFER=1
export SDL_RENDER_VSYNC=1
export LOVE_GRAPHICS_USE_OPENGLES=1
export SDL_AUDIODRIVER="${SDL_AUDIODRIVER:-pulse}"
export ALSOFT_DRIVERS="${ALSOFT_DRIVERS:-pulse}"
export LD_LIBRARY_PATH="$LIBS_DIR:/usr/lib:/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# 传给 msgbox/main.lua
export RGDS_MSG_BODY="$BODY"
export RGDS_MSG_TITLE="$TITLE"
export RGDS_MSG_HOLD="$HOLD"
export RGDS_TT_ROOT="${RGDS_TT_ROOT:-$APP_DIR}"

# ★ 触摸要能点，tpctrl 必须先切到 0（和 launch.sh 同一套逻辑）。
#   否则 msgbox 里 love.touch / evdev 都读不到手指。
TPCTRL=/sys/class/anbernic_misc/tpctrl
_TP_ORIG=""
if [ -r "$TPCTRL" ]; then
    _v=$(cat "$TPCTRL" 2>/dev/null)
    case "$_v" in
        0|1) _TP_ORIG="$_v" ;;
    esac
fi
_restore_tp() {
    if [ -n "$_TP_ORIG" ] && [ -w "$TPCTRL" ]; then
        [ "$(cat "$TPCTRL" 2>/dev/null)" = "0" ] && echo "$_TP_ORIG" > "$TPCTRL" 2>/dev/null
    fi
}
trap _restore_tp EXIT
if [ -n "$_TP_ORIG" ] && [ "$_TP_ORIG" != "0" ]; then
    echo 0 > "$TPCTRL" 2>/dev/null && _mdiag "tpctrl: $_TP_ORIG -> 0（启用触摸点击关闭）"
fi

_mdiag "LOVE=$LOVE_BIN APP_DIR=$APP_DIR BODY=$BODY HOLD=$HOLD"
_mdiag "LIBS=$LIBS_DIR"
_mdiag "输入模式：RGDS_INPUT_KEYS=${RGDS_INPUT_KEYS:-<未设=纯触摸>} RGDS_SCREEN=${RGDS_SCREEN:-<未设=auto>}"

# 起窗口 —— 判据见文末
# ★ msgbox 由 APP_DIR/main.lua 分发：`love <dir> msgbox <body> <title> <hold>`
if command -v timeout >/dev/null 2>&1; then
    timeout "$(( HOLD + 10 ))" "$LOVE_BIN" "$APP_DIR" msgbox "$BODY" "$TITLE" "$HOLD"
    _rc=$?
else
    "$LOVE_BIN" "$APP_DIR" msgbox "$BODY" "$TITLE" "$HOLD"
    _rc=$?
fi

_mdiag "love 退出码=$_rc"

# --- ★ 判定（调用方按退出码 10 / 0 区分，不必解析 stdout）---
#   ★ 先前写过的那句"起窗口前 rm -f，跑完看还在不在"是不可靠的：
#     rm 失败（只读挂载 / 权限 / 被安全策略拦掉）时，上一轮的标记会冒充这一轮。
#     所以现在要求标记 **比 logs/.launch_stamp 更新**。
if _fresh_flag "$FLAG_APP" || _fresh_flag "$FLAG_TMP"; then
    _flag="$FLAG_APP"
    [ -f "$_flag" ] || _flag="$FLAG_TMP"
    _mdiag "★ 检测到**本轮**输入触发的退出：$(head -n 1 "$_flag" 2>/dev/null)"
    _mdiag "→ 判定【按键/触摸有效，窗口确实出现过】"
    echo "RGDS_INPUT_SEEN=1"
    exit 10
fi

# 有标记但比 stamp 旧 → 是上一轮遗留，明确说出来，别闷着
if [ -f "$FLAG_APP" ] || [ -f "$FLAG_TMP" ]; then
    _mdiag "注意：存在标记文件但早于本轮启动（上一轮遗留）→ 不采信"
fi

if [ "$_rc" = "0" ] || [ "$_rc" = "124" ]; then
    _mdiag "→ 退出码=$_rc，判定【窗口确实出现过，但没人操作】"
    exit 0
fi

_mdiag "→ 退出码=$_rc，判定【失败】"
exit "$_rc"
