#!/bin/bash
# =============================================================================
# RGDS Plus 显示代理（display agent）
# =============================================================================
# 为什么需要这个奇怪的东西：
#
#   RGDS Plus 上唯一的图形通道是 /bin/weston-terminal，但它**不接受任何
#   执行命令的参数**。实测（2026-09-20）：
#
#       weston-terminal -f --font-size=20 --shell=<prog> <file>   → 退出码 1，存活 44ms
#       weston-terminal -f --shell=<prog> <file>                  → 退出码 1，存活 47ms
#       weston-terminal --shell=<prog> <file>                     → 退出码 1，存活 46ms
#       weston-terminal                                          → ★ 成功！存活 15020ms
#
#   即：**只要带任何参数就被打回 usage**（stderr 里是完整 usage 文本，
#   `strings` 也能挖到 font/font-size/fullscreen/maximized/shell 这些名字，
#   但 parse_options 就是不接受）。真机 Weston 14.0.2 / Buildroot 构建。
#
#   ★ 唯一可行路径：**零参数裸跑 + 用 SHELL 环境变量注入**。
#     源码里 `option_shell = getenv("SHELL")`，`--shell=` 只是覆盖它。
#     所以把 SHELL 指向本脚本即可，完全绕开参数解析。
#
#     前提：agent 必须能自己跑完整段逻辑并 sleep 满时长（上游靠存活时长判定）。
#
# =============================================================================
# ★★ 2026-09-20 第二轮修正：按键为什么无效
# -----------------------------------------------------------------------------
# 用户反馈："按键无效，都有画面"。
#
# ★ 先分清楚这里有**两层**输入，别混为一谈：
#
#   第 1 层：**本 agent** 读键（就是下面这段 read）
#     agent 是 weston-terminal 的**前台进程**，终端会把按键写进它的 stdin，
#     所以它**能**读到。原来写的是
#         read -t "$HOLD" -n 1 -s _key < /dev/tty
#     但 agent 被 weston-terminal 以 `execl(path, path, NULL)` 拉起，
#     它的 stdin 就是那个 pty，而 /dev/tty 在 Weston 会话里不指向这个窗口。
#     → read 永远不返回，走的其实是 sleep 兜底。
#     修正：**从 stdin 读**（加 `[ -t 0 ]` 守卫）。
#
#   第 2 层：**agent 里跑的 LÖVE 窗口** 读键（msgbox）
#     这一层才是"按了完全没反应"的主因，而且**本脚本管不着**：
#       msgbox 用 SDL 的 wayland 后端开了一个**独立的顶层 surface**，
#       而 Weston 只把按键投递给持有**键盘焦点**的 surface —— 焦点在终端身上。
#       Weston 日志里那句 `has no enabled output associated (none named)`
#       就是它没被正常关联到输出的表现。
#     → 所以 msgbox 里的 love.keypressed / joystickpressed **一次都不会触发**。
#       解法是 msgbox 像触摸那样**自己读 evdev**（rgds_input + rgds_evdev）。
#       （Weston 顶层 client 型的 Port 不需要这样：它自己持有焦点。）
#
# 本脚本负责第 1 层；第 2 层在 msgbox_app.lua + rgds_input.lua 里解决。
#
# ★ 2026-09-20 第四轮：本项目改为【纯触摸】推进
#   （触摸已实机验证；按键的修法还没验证过）。
#   → 第 2 层的 evdev 按键通路默认**关闭**（RGDS_INPUT_KEYS=1 才开），
#     第 1 层这段 stdin read 保留 —— 它零成本、零副作用，
#     万一能用就是白捡的（它只是读自己的 stdin，不碰任何设备节点）。
#   → 但**不要**把"窗口能关掉"寄托在按键上：关闭以"点屏幕"为准。
#
# 另外仍保留"按键后补齐剩余时长"的行为 —— 上游按退出码/存活时长判定，
# 提前退出会被误判。LÖVE 那条同理，用 logs/input_seen.flag 传信。
# =============================================================================

set -u

# --- 定位请求文件 ---
# 两种入口：
#   ① weston-terminal --shell=<agent> <reqfile>  → $1 就是请求文件
#   ② SHELL=<agent> 裸跑 weston-terminal        → 没有 $1，靠环境变量传
#     （真机上任何选项都被 usage 拒，只有 ① 不通时的唯一退路）
REQ="${1:-${RGDS_DISPLAY_REQ:-}}"
[ -z "$REQ" ] || [ ! -r "$REQ" ] && exit 0

# --- 请求文件是可信来源（我们自己在同一张卡上刚写的），直接 source ---
TITLE="RGDS"
BODY_FILE=""
HOLD=12
NOTIFY_LOG="${NOTIFY_LOG:-/tmp/rgds_notify.log}"
# shellcheck disable=SC1090
. "$REQ" 2>/dev/null || true

_adiag() { printf '[agent] %s\n' "$1" >> "$NOTIFY_LOG" 2>/dev/null; }

# ★ 计时用 bash 内建 SECONDS，**绝不在循环里 fork date**。
#   本机实测：每个外部进程 550ms、`sleep N` 实际要 N+0.55s。
#   原来一个流程调 7 次 date + 3 次 sleep，光开销就把 15s 的目标拖到 20s+。
SECONDS=0

_adiag "启动 pid=$$ REQ=$REQ TITLE=$TITLE HOLD=$HOLD BODY=$BODY_FILE"

# --- 定位正文：请求文件里的 BODY_FILE 可能指向临时文件，做多路兜底 ---
if [ ! -r "$BODY_FILE" ]; then
    _adiag "BODY_FILE 不可读（$BODY_FILE），尝试兜底"
    for c in "${RGDS_DISPLAY_BODY:-}" \
             /mnt/mmc/.rgds_summary.txt \
             /mnt/mmc/RGDS_Suwayomi_result.txt \
             /mnt/sdcard/RGDS_Suwayomi_result.txt; do
        [ -n "$c" ] && [ -r "$c" ] && { BODY_FILE="$c"; _adiag "兜底正文=$c"; break; }
    done
fi

# 让终端好看点，也让用户能看出这确实是我们的程序
printf '\033[2J\033[H' 2>/dev/null || true
printf '\033[1;33m===== %s =====\033[0m\n\n' "$TITLE"
if [ -n "$BODY_FILE" ] && [ -r "$BODY_FILE" ]; then
    cat "$BODY_FILE"
else
    printf '(正文文件不可读：%s)\n' "$BODY_FILE"
fi
printf '\n\033[1;33m===== 结束 =====\033[0m\n'

# --- 尝试开启 raw 模式，让"按任意键"真的能读到 ---
# weston-terminal 会把按键转成终端输入写进 agent 的 stdin；
# 但默认是行缓冲（要按回车才送达），所以尽量切成 raw。
# ⚠️ stty 是外部进程（550ms），只在 stdin 真是终端时才调，且只调这两次。
_STTY_SAVED=""
if [ -t 0 ] && command -v stty >/dev/null 2>&1; then
    _STTY_SAVED=$(stty -g 2>/dev/null || echo "")
    [ -n "$_STTY_SAVED" ] && stty raw -echo 2>/dev/null || true
fi

printf '\033[2m（点击屏幕 / 按任意键 / 手柄键 立即关闭，否则 %s 秒后自动退出）\033[0m\n' "$HOLD"

# ★ 必须真的停留满 HOLD 秒 —— 上游靠「进程存活时长」判断成败。
#   所以无论走哪条路径退出，都要补齐总时长。
#
# ⚠️ 2026-09-20 实测教训：**别在计时循环里反复 fork `date`**。
#   本机（以及某些精简固件）每个外部命令的启动开销可达 0.5s，
#   原来一个流程要调 7 次 `date`，光开销就 4 秒 —— 4s 的目标跑成 10s。
#   改用 bash 内建变量 SECONDS（整数秒，零 fork），只在收尾打一行日志时
#   才调一次 date（为了日志里有可读时间）。
SECONDS=0
_t0_epoch=$(date +%s 2>/dev/null || echo 0)
_t0=$SECONDS

# 用内建 SECONDS 取"已过秒数"，零开销
_elapsed_s() { printf '%s' "$SECONDS"; }

_pressed=0
_why=""

# =============================================================================
# 三条读键路径，按可靠性排序，全试一遍
# =============================================================================
# ⚠️ 2026-09-20 实测教训（别简化掉这段判断）：
#   `read -t N` 在 stdin 是**空管道**时**立刻返回 rc=1**，根本不遵守超时；
#   而 `[ -c /dev/tty ]` 在本机为真，于是路径②的 `read -t N < /dev/tty`
#   会把整个 HOLD 秒数真等一遍 —— 加上收尾的 sleep，总时长变成 2×HOLD。
#
#   所以：**每段都必须先算剩余时间，且只在真有可能读到输入时才试**。
#
# ① 从 stdin 读 —— 仅当 stdin 是**真终端**（-t 0）时才试。
#    管道/重定向下 read 会立刻失败，试了也白试（还干扰后续判断）。
#    ★ 关键修正：原来读 /dev/tty，而 agent 被 weston-terminal 以
#      execl(path, path, NULL) 拉起，stdin 就是那个 pty —— 该读 stdin。
#    ★ RGDS_ASSUME_TTY=1 是测试开关（本机没有 pty 时用来验证这段逻辑）。
if [ -t 0 ] || [ "${RGDS_ASSUME_TTY:-0}" = "1" ]; then
    if read -t "$HOLD" -n 1 -s _key 2>/dev/null; then
        _pressed=1; _why="stdin 读到按键"
    fi
fi

# ② /dev/tty 兜底 —— 只在**还没用满时间**且 tty 确实可读时试
if [ "$_pressed" = "0" ] && [ -c /dev/tty ]; then
    _remain=$(( HOLD - SECONDS ))
    if [ "$_remain" -gt 0 ]; then
        if read -t "$_remain" -n 1 -s _key < /dev/tty 2>/dev/null; then
            _pressed=1; _why="/dev/tty 读到按键"
        fi
    fi
fi

# ③ 读一下 evdev 的物理按键（event5 ANBERNIC-keys / event4 adc-keys）
#    这是最后兜底：终端通道完全不通时，用户按物理键也该能关掉。
#    ⚠️ dd 不带 iflag=nonblock 时会阻塞在 read(2) 上，所以必须用 timeout 掐住。
#    ★ 只在池里还有剩余时间时才试，且最多用剩余的一半 ——
#      免得把预算吃光导致总时长超标。
if [ "$_pressed" = "0" ] && [ -r /dev/input/event5 ] && command -v timeout >/dev/null 2>&1; then
    _remain=$(( HOLD - SECONDS ))
    _give=$(( _remain / 2 ))
    if [ "$_give" -gt 0 ]; then
        _adiag "尝试 evdev 读键：/dev/input/event5（最长 ${_give}s）"
        if timeout "$_give" dd if=/dev/input/event5 bs=24 count=1 \
                >/dev/null 2>&1; then
            _pressed=1; _why="evdev 读到物理按键事件"
        fi
    fi
fi

# 恢复终端设置
[ -n "$_STTY_SAVED" ] && stty "$_STTY_SAVED" 2>/dev/null || true

# 补齐到 HOLD（上游靠存活时长判成败，少一点都不行）
_elapsed=$SECONDS
if [ "$_pressed" = "1" ]; then
    _adiag "$_why，总已过 ${_elapsed}s，补齐剩余 $(( HOLD - _elapsed ))s"
fi
if [ "$_elapsed" -lt "$HOLD" ]; then
    sleep $(( HOLD - _elapsed ))
fi
_adiag "结束：总停留 ${SECONDS}s（目标 ${HOLD}s）"
exit 0
