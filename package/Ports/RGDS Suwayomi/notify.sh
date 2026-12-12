#!/bin/bash
# =============================================================================
# RGDS Plus 屏幕提示模块（被 launch.sh / probe_body.sh 共用）
# =============================================================================
# 为什么需要它：
#   实机探测确认 RGDS Plus 上 **没有 zenity / yad**（Buildroot 精简镜像），
#   唯一的图形通道是 /bin/weston-terminal。
#
# ★ 2026-09-20 02:12 实机破案（第三轮，终于看到 usage 了）：
#
#   weston-terminal 的完整选项只有这 5 个：
#       --fullscreen or -f / --maximized or -m / --font=NAME
#       --font-size=SIZE  / --shell=NAME
#
#   前两轮我一直在猜「参数形态」（-e / -- / --shell=NAME 后面接命令），
#   方向从头就是错的：**这个 GTK 版 weston-terminal 有意不提供 -e**，
#   任何多余参数 → parse_options 失败 → 打 usage → return 1。
#   实测三个形态全部「退出码=1 存活=0s」，完美印证。
#
#   ★ 而 `--shell=NAME` 的语义是「终端里跑哪个程序」，
#     源码落点 `terminal_run(terminal, option_shell)` → `execl(path, path, NULL)`：
#     不带参数地 exec 这个路径。所以把 NAME 指向我们自己的
#     display_agent.sh，agent 就成为终端里的"shell"，全权接管渲染。
#     这是本机唯一可靠的免终端上屏通道。
#
# 用法：
#   notify.sh <标题> <文件路径> [停留秒数]
# =============================================================================

set -u

TITLE="${1:-RGDS}"
BODY_FILE="${2:-}"
HOLD="${3:-12}"

if [ -z "$BODY_FILE" ] || [ ! -r "$BODY_FILE" ]; then
    exit 0
fi

# --- 诊断日志（务必不要丢 /dev/null，否则失败后只能靠猜）---
NOTIFY_LOG="${NOTIFY_LOG:-${TMPDIR:-/tmp}/rgds_notify.log}"
_ndiag() { printf '%s %s\n' "$(date '+%H:%M:%S' 2>/dev/null || echo '--:--:--')" "$1" >> "$NOTIFY_LOG" 2>/dev/null; }

# --- 找 weston-terminal ---
WT=""
for c in /bin/weston-terminal /usr/bin/weston-terminal; do
    [ -x "$c" ] && { WT="$c"; break; }
done
[ -z "$WT" ] && command -v weston-terminal >/dev/null 2>&1 && WT=$(command -v weston-terminal)

# --- 找 display_agent.sh（与本脚本同目录）---
SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) 2>/dev/null || SELF_DIR=""
AGENT=""
for c in "$SELF_DIR/display_agent.sh" \
         "${RGDS_APP_DIR:-}/display_agent.sh" \
         "${RGDS_NOTIFY_DIR:-}/display_agent.sh" \
         /mnt/mmc/Ports/RGDS\ Suwayomi/display_agent.sh; do
    [ -n "$c" ] && [ -r "$c" ] && { AGENT="$c"; break; }
done

# --- 组装请求文件 ---
REQ_FILE=""
for d in "${RGDS_TT_ROOT:-}" /tmp; do
    [ -n "$d" ] && [ -d "$d" ] && [ -w "$d" ] || continue
    REQ_FILE="$d/.rgds_display_req.$$"
    break
done
if [ -n "$REQ_FILE" ]; then
    {
        printf 'TITLE=%s\n'     "$(printf '%s' "$TITLE" | sed "s/'/'\\\\''/g" | sed "s/^/'/;s/\$/'/")"
        printf 'BODY_FILE=%s\n' "$(printf '%s' "$BODY_FILE" | sed "s/'/'\\\\''/g" | sed "s/^/'/;s/\$/'/")"
        printf 'HOLD=%s\n'      "$HOLD"
        printf 'NOTIFY_LOG=%s\n' "$(printf '%s' "$NOTIFY_LOG" | sed "s/'/'\\\\''/g" | sed "s/^/'/;s/\$/'/")"
    } > "$REQ_FILE" 2>/dev/null
    [ -s "$REQ_FILE" ] || REQ_FILE=""
fi

# --- 毫秒级计时（BusyBox date 可能不支持 %N，带回退）---
_now_ms() {
    _n=$(date +%s%N 2>/dev/null || echo "")
    case "$_n" in
        ''|*[!0-9]*) printf '%s000' "$(date +%s 2>/dev/null || echo 0)" ;;   # 回退到秒
        *)           printf '%s' "$(( _n / 1000000 ))" ;;
    esac
}

# 判据：**退出码为主，存活时间为辅**。
#
# ★ 三种结果，必须严格区分（踩过两次坑，别简化）：
#     124                    → 被 timeout 杀掉，它活满了            → 成功
#     0 且 存活 >= HOLD       → agent 自己跑满时长后正常退出          → 成功
#     其它退出码 / 存活不足    → 失败
#
# 为什么不能只看存活时间：`date +%s` 只到秒，3s 的 timeout 在边界上抖动，
# 会出现「明明 exit 1 立刻失败、却算出存活=3s」的假成功。
# 所以用毫秒，并且**非 0/124 的退出码一律判失败**，不再看时间。
_wt_run() {   # _wt_run <描述> [参数...] —— 无参数 = 裸跑（靠 $SHELL）
    _pass="$1"; shift
    if [ "$#" -eq 0 ]; then
        _ndiag "尝试($_pass)：$WT （无参数）"
    else
        _ndiag "尝试($_pass)：$WT $*"
    fi
    _t0=$(_now_ms)
    if command -v timeout >/dev/null 2>&1; then
        # ★ 不要把 stdout/stderr 丢 /dev/null（失败后什么都没剩）。
        # ★ stdin 保持原样：agent 要用 `read -t` 接按键，
        #   接成 /dev/null 会立刻 EOF，按键就永远无效。
        timeout "$HOLD" "$WT" "$@" >>"$NOTIFY_LOG" 2>&1
        _rc=$?
    else
        "$WT" "$@" >>"$NOTIFY_LOG" 2>&1
        _rc=$?
    fi
    _t1=$(_now_ms)
    _ms=$(( _t1 - _t0 ))
    _hold_ms=$(( HOLD * 1000 ))
    _ndiag "  退出码=$_rc 存活=${_ms}ms（目标 ${_hold_ms}ms）"

    if [ "$_rc" = "124" ]; then
        _ndiag "  → 被 timeout 结束（活满了），判定【窗口确实出现过】"
        return 0
    fi
    if [ "$_rc" = "0" ] && [ "$_ms" -ge "$(( _hold_ms * 9 / 10 ))" ]; then
        _ndiag "  → agent 跑满 ${_ms}ms 后正常退出，判定【窗口确实出现过】"
        return 0
    fi
    _ndiag "  → 退出码=$_rc 且只活了 ${_ms}ms，判定【没出窗口】"
    return 1
}

SHOWN=0
if [ -n "$WT" ] && [ -n "$AGENT" ] && [ -n "$REQ_FILE" ]; then
    _ndiag "WT=$WT AGENT=$AGENT REQ=$REQ_FILE HOLD=$HOLD"
    # ★★★ 首选【已实机验证成功 2026-09-20 02:37】：export SHELL=<agent> + 裸跑
    #   真机实测：任何带参数的调用都被打回 usage（存活 44~47ms），
    #   而**零参数裸跑 + SHELL 注入** → 退出码 124、存活 15020ms、SHOWN=1。
    #   原理：源码里 option_shell = getenv("SHELL")，--shell= 只是覆盖它。
    #   ⚠️ 裸跑时 agent 没有 $1，用环境变量把请求文件传进去。
    if SHELL="$AGENT" RGDS_DISPLAY_REQ="$REQ_FILE" RGDS_DISPLAY_BODY="$BODY_FILE" \
            NOTIFY_LOG="$NOTIFY_LOG" \
            _wt_run "1  SHELL=agent 裸跑(零参数) ★已验证"; then
        SHOWN=1
    # 回退：--shell 空格形式（真机也被拒，仅作理论兜底）
    elif _wt_run "2  --shell agent（空格形式）" --shell "$AGENT" "$REQ_FILE"; then
        SHOWN=1
    elif _wt_run "2b -f --shell agent（空格形式）" -f --shell "$AGENT" "$REQ_FILE"; then
        SHOWN=1
    fi
    rm -f "$REQ_FILE" 2>/dev/null
else
    _ndiag "缺件：WT=${WT:-无} AGENT=${AGENT:-无} REQ=${REQ_FILE:-无}"
fi

[ "$SHOWN" = "1" ] && exit 0

# --- 方案 1.5：★ LÖVE 兜底（本机唯一实机证实能上屏的通道）---
#   本程序的触摸链路已经跑通过，说明 LÖVE 一定能出窗口。
#   所以 weston-terminal 全灭时，直接用 LÖVE 画一个文字窗口。
#
#   ★ 优点：msgbox 走了 rgds_input，关闭方式最多
#     （evdev 物理按键 / 触摸点击 / 手柄键 / 键盘 / 鼠标 / 摇杆）。
#     —— 本机没有键盘类设备，按键全在手柄类节点上，只挂 love.keypressed 没用；
#        而且它跑在 weston-terminal 里收不到 Weston 的按键投递，
#        所以 msgbox 现在是**自己读 evdev**，跟触摸同一条路。
#   ⚠️ 代价：会 EVIOCGRAB 独占触摸设备 —— 所以顺序上必须让
#      weston-terminal 先试（方案 1 实机已成功），LÖVE 只当兜底。
LOVE_MSG="$SELF_DIR/love_msg.sh"
[ -r "$LOVE_MSG" ] || LOVE_MSG="${RGDS_APP_DIR:-}/love_msg.sh"
if [ -r "$LOVE_MSG" ]; then
    _ndiag "尝试(LÖVE 兜底)：$LOVE_MSG $BODY_FILE '$TITLE' $HOLD"
    _t0=$(_now_ms)
    RGDS_APP_DIR="${RGDS_APP_DIR:-$SELF_DIR}" RGDS_MSG_LOG="$NOTIFY_LOG" \
        /bin/bash "$LOVE_MSG" "$BODY_FILE" "$TITLE" "$HOLD" >>"$NOTIFY_LOG" 2>&1
    _rc=$?
    _t1=$(_now_ms)
    _ms=$(( _t1 - _t0 ))
    _ndiag "  LÖVE 兜底：退出码=$_rc 存活=${_ms}ms（目标 $(( HOLD * 1000 ))ms）"
    # ★ 判据（标记文件的全部逻辑都收在 love_msg.sh 里，这里只看退出码）：
    #   ① 退出码 10 → 窗口出现过**且捕获到输入**（按键/触摸真的有效）→ 成功
    #      ⚠️ 少了这条，按键退出（存活时长短）会被判成"没出窗口" ——
    #         正好把好消息报成坏消息，这是本轮专门修掉的坑。
    #   ② 退出码 124 → 被 timeout 掐（活满）→ 成功
    #   ③ 退出码 0 且存活 ≥ 90% 目标 → 自己跑满 → 成功
    if [ "$_rc" = "10" ]; then
        _ndiag "  → 捕获到输入触发的退出，判定【窗口出现过，且按键/触摸有效 ★】"
        exit 0
    fi
    if [ "$_rc" = "124" ] || { [ "$_rc" = "0" ] && [ "$_ms" -ge "$(( HOLD * 900 ))" ]; }; then
        _ndiag "  → LÖVE 窗口确实出现过（无人操作，跑满时长）"
        exit 0
    fi
    _ndiag "  → LÖVE 兜底也没出窗口"
else
    _ndiag "LÖVE 兜底：找不到 love_msg.sh"
fi

# --- 方案 2：zenity / yad（本机没有，保留兼容）---
if command -v zenity >/dev/null 2>&1; then
    zenity --text-info --title "$TITLE" --filename="$BODY_FILE" \
           --width=760 --height=560 --timeout="$HOLD" >/dev/null 2>&1 && exit 0
fi
if command -v yad >/dev/null 2>&1; then
    yad --text-info --title="$TITLE" --filename="$BODY_FILE" \
        --width=760 --height=560 --timeout="$HOLD" --button=OK >/dev/null 2>&1 && exit 0
fi

# --- 方案 3：内核 VT 直写 ---
# ★ 注意：判据已修正。Weston 占着 VT 时，往 /dev/tty0 写东西会"成功"
#   但没有任何人看得见 —— 「写入成功」绝不等于「上屏了」。
#   所以这里只在 **没有 Weston 在跑** 时才认为它有效。
if ! pgrep -x weston >/dev/null 2>&1; then
    for vt in /dev/tty0 /dev/tty1; do
        if [ -w "$vt" ]; then
            {
                printf '\n\n===== %s =====\n\n' "$TITLE"
                cat "$BODY_FILE"
                printf '\n\n===== 结束 =====\n\n'
            } > "$vt" 2>/dev/null && { _ndiag "无 Weston，VT $vt 显示"; sleep "$HOLD"; exit 0; }
        fi
    done
else
    _ndiag "Weston 正在运行，跳过 VT 直写（写了也没人看得见）"
fi

# --- 方案 4：stdout 兜底（通常已重定向到日志）---
{
    printf '[notify] ===== %s =====\n' "$TITLE"
    cat "$BODY_FILE"
    printf '[notify] ===== 结束 =====\n'
}

exit 1
