#!/bin/bash
# =============================================================================
# RGDS Suwayomi —— 启动器（本机 Ports 启动脚本的通行结构；不依赖任何第三方 Port）
# =============================================================================
# 职责：准备环境 -> 切 tpctrl -> 启动 LÖVE -> 收集日志到内存卡 -> 恢复 tpctrl
# =============================================================================

set -u

APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 1
export RGDS_TT_ROOT="$APP_DIR"

# 本包所在的 Ports 父目录（$APP_DIR 的上一级）。
# ★ 只用于在报告里标注「本包在哪张卡上」——**不用于查找任何其他 Port**。
#   本程序自带运行时、完全自包含：查找顺序只有
#   ① 自己的 runtime/  ② RGDS_TT_LOVE 环境变量  ③ 系统 love，三者都不涉及别的 Port。
PORTS_PARENT=$(dirname "$APP_DIR")

# --- 环境变量（本机 RGDS Plus 上已实机验证过的一组）---
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/var/run}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export SDL_VIDEODRIVER=wayland
export SDL_VIDEO_DOUBLE_BUFFER=1
export SDL_RENDER_VSYNC=1
export LOVE_GRAPHICS_USE_OPENGLES=1
export SDL_AUDIODRIVER=pulse
export ALSOFT_DRIVERS=pulse
export PULSE_SERVER=unix:/tmp/pulse-socket
export ALSOFT_LOGLEVEL=0

# 应用独立数据目录，避免污染玩家存档
export XDG_DATA_HOME="$APP_DIR/saves"
export XDG_CONFIG_HOME="$APP_DIR/saves"
mkdir -p "$APP_DIR/logs" "$APP_DIR/cache" "$XDG_DATA_HOME" || exit 1

# --- 日志 ---
SESSION="$APP_DIR/logs/$(date +%Y%m%d-%H%M%S)-$$"
LOG="$SESSION.log"
printf '%s\n' "$LOG" > "$APP_DIR/logs/latest-path.txt"

# =============================================================================
# 多卡适配：RGDS Plus 是双卡机型（TF1 系统卡 / TF2 游戏卡），两张卡都可能有 Ports。
# 因此不假设挂载点，而是动态枚举所有可能位置。
# =============================================================================

# 候选：本机已取证 + 双卡常见挂载点
# ⚠️ 2026-09-20 实机探测新增：
#   /mnt/ports  = /dev/mmcblk1p7 (ext4)  ← 分区 label 就叫 ports，之前漏了！
#   /mnt/vendor = /dev/mmcblk1p8 (ext4)
#   /mnt/mmc    = /dev/mmcblk1p11 (vfat) ← 固件前端【实际】认的 Ports 入口
#   /mnt/sdcard = /dev/mmcblk2p1 (fuseblk 118G，当前空)
CARD_ROOTS="/mnt/mmc /mnt/ports /mnt/sdcard /mnt/tf2 /mnt/game /mnt/sdcard2 /mnt/ext"

# --- 定位 LÖVE 运行时 ---
# ★ 本包**自带**运行时（runtime/，随压缩包一起发出去），不依赖卡上任何其他程序。
#   love.aarch64 只是"瘦启动器"，真正实现在同目录的 libs.aarch64/ ——
#   只认有 love.aarch64 就当作可用是错的（拿去跑必然失败）。
#   判据：**love.aarch64 与 libs.aarch64/ 同时存在**。
LOVE_BIN=""
LOVE_LIB=""

love_dir_ok() {
    [ -n "$1" ] && [ -f "$1/love.aarch64" ] && [ -d "$1/libs.aarch64" ]
}

# ① 自带运行时（正常情况下走这条）
if love_dir_ok "$APP_DIR/runtime"; then
    LOVE_BIN="$APP_DIR/runtime/love.aarch64"
    LOVE_LIB="$APP_DIR/runtime/libs.aarch64"
    # ★ 兜一下执行位
    #   卡是 vfat，挂载时所有文件都是 777，所以本机上一直没暴露过这个问题。
    #   但如果有人把 ZIP 解到 **ext4** 分区（或从 Linux 那边拷过来），
    #   解压工具**不一定保留可执行位** —— 那 love 就起不来，
    #   症状是「点菜单什么都没发生」，非常难查（没有报错、没有日志）。
    #   chmod 失败（比如分区只读）也不影响继续。
    if [ ! -x "$LOVE_BIN" ]; then
        chmod +x "$LOVE_BIN" 2>/dev/null || true
    fi
    if [ -d "$LOVE_LIB" ]; then
        chmod +x "$LOVE_LIB"/*.so* 2>/dev/null || true
    fi
fi

# ② 环境变量指定 —— 调试 / 特殊机型用，不是给最终用户的配置项
#    RGDS_TT_LOVE 可以给"目录"（内含 love.aarch64 + libs.aarch64/），
#    也可以直接给可执行文件。
if [ -z "$LOVE_BIN" ] && [ -n "${RGDS_TT_LOVE:-}" ]; then
    if [ -d "$RGDS_TT_LOVE" ] && love_dir_ok "$RGDS_TT_LOVE"; then
        LOVE_BIN="$RGDS_TT_LOVE/love.aarch64"
        LOVE_LIB="$RGDS_TT_LOVE/libs.aarch64"
    elif [ -x "$RGDS_TT_LOVE" ]; then
        LOVE_BIN="$RGDS_TT_LOVE"
        _env_love_dir=$(dirname "$RGDS_TT_LOVE")
        [ -d "$_env_love_dir/libs.aarch64" ] && LOVE_LIB="$_env_love_dir/libs.aarch64"
    fi
fi

# ③ 系统自带的 love（部分机型有；本机实测没有，只作最后的兜底）
if [ -z "$LOVE_BIN" ] && command -v love >/dev/null 2>&1; then
    LOVE_BIN=$(command -v love)
fi
if [ -z "$LOVE_BIN" ]; then
    for c in /usr/bin/love /usr/local/bin/love; do
        [ -x "$c" ] && { LOVE_BIN="$c"; break; }
    done
fi

# --- tpctrl：只在确认已知值 0/1 时切换 ---
TPCTRL=/sys/class/anbernic_misc/tpctrl
TPCTRL_ORIG=""
if [ -r "$TPCTRL" ]; then
    v=$(cat "$TPCTRL" 2>/dev/null)
    case "$v" in
        0|1) TPCTRL_ORIG="$v" ;;
        *)   TPCTRL_ORIG="" ;;
    esac
fi

restore_tpctrl() {
    if [ -n "$TPCTRL_ORIG" ] && [ -w "$TPCTRL" ]; then
        cur=$(cat "$TPCTRL" 2>/dev/null)
        # 只在仍为 0（我们设的值）时恢复，避免覆盖别的程序
        [ "$cur" = "0" ] && echo "$TPCTRL_ORIG" > "$TPCTRL" 2>/dev/null
    fi
}
trap restore_tpctrl EXIT

# --- 把以下过程写入日志 ---
exec >> "$LOG" 2>&1

printf '[launcher] date=%s\n' "$(date -Iseconds)"
printf '[launcher] app=%s\n' "$APP_DIR"
printf '[launcher] love=%s\n' "${LOVE_BIN:-(未找到)}"
printf '[launcher] love_lib=%s\n' "${LOVE_LIB:-(无)}"
printf '[launcher] tpctrl_orig=%s\n' "${TPCTRL_ORIG:-(未知/不可读)}"
printf '[launcher] card_roots=%s\n' "$CARD_ROOTS"
printf '[launcher] firmware='
uname -a
echo

# =============================================================================
# 失败必可见：早期退出时也要①屏幕有字②卡上有文件
# -----------------------------------------------------------------------------
# 教训（2026-09-20 实机）：原来这里只 echo 到 stdout，
# 但 RGDS Plus 上没有 zenity/yad，用户看到的就是"黑屏 + 自动退出"，无从判断。
# 现在任何早期失败都：写一份可拔卡读取的 txt + 调 notify.sh 上屏。
# =============================================================================
screen_msg() {   # screen_msg <标题> <正文文件> [停留秒]
    local t="$1" f="$2" h="${3:-12}"
    local n="$APP_DIR/notify.sh"
    # RGDS_APP_DIR 让 notify.sh 能定位同目录的 display_agent.sh
    [ -r "$n" ] && RGDS_APP_DIR="$APP_DIR" /bin/bash "$n" "$t" "$f" "$h" >/dev/null 2>&1
    return 0
}

# 拼一份"给人看"的摘要，同时写进日志
card_summary() {  # card_summary <标题> <额外说明...>
    local title="$1"; shift
    local out="$APP_DIR/logs/LAST_FAILURE.txt"
    {
        printf '===== %s =====\n' "$title"
        printf '时间   : %s\n' "$(date -Iseconds)"
        printf '程序   : %s\n' "$APP_DIR"
        printf '所在卡 : %s\n' "$PORTS_PARENT"
        echo
        for line in "$@"; do printf '%s\n' "$line"; done
        echo
        echo '########## 完整启动日志 ##########'
        cat "$LOG" 2>/dev/null
    } > "$out" 2>&1

    # 同时写到【所有】可写卡的根目录 —— 拔哪张都能读到
    for root in /mnt/mmc /mnt/sdcard /mnt/tf2 /mnt/game /mnt/sdcard2 /mnt/ext /tmp; do
        [ -d "$root" ] && [ -w "$root" ] || continue
        cp "$out" "$root/RGDS_Suwayomi_log.txt" 2>/dev/null || true
    done
    sync 2>/dev/null || true
    printf '%s' "$out"
}

if [ -z "$LOVE_BIN" ]; then
    echo "[launcher] 致命：找不到 LÖVE 运行时"
    echo "[launcher] 期望位置：$APP_DIR/runtime/love.aarch64"
    echo "[launcher] 判据：love.aarch64 与 libs.aarch64/ 必须同时存在"
    echo "[launcher] 已尝试：1) 自带 runtime/  2) RGDS_TT_LOVE 环境变量  3) 系统 love"

    F=$(card_summary 'RGDS Suwayomi 无法启动：缺少 LÖVE 运行时' \
        '' \
        '【原因】程序自带的 runtime/ 不完整。' \
        '        完整 = love.aarch64 与 libs.aarch64/ 同时存在。' \
        '' \
        '【怎么修】重新解压一次压缩包、选「全部替换」覆盖一遍即可。' \
        '          这份运行时是**随包自带**的，不需要另外安装任何程序。' \
        '' \
        '【期望位置】' \
        "  $APP_DIR/runtime/love.aarch64" \
        "  $APP_DIR/runtime/libs.aarch64/" \
    )
    screen_msg "RGDS Suwayomi 启动失败" "$F" 15
    exit 2
fi

if [ ! -r "$APP_DIR/main.lua" ]; then
    echo "[launcher] 致命：缺少 main.lua"
    F=$(card_summary 'RGDS Suwayomi 无法启动：缺少 main.lua' \
        '【原因】程序文件不完整，重新解压压缩包覆盖一次即可。')
    screen_msg "RGDS Suwayomi 启动失败" "$F" 12
    exit 2
fi

# FAT/exFAT 可能丢失可执行位
chmod +x "$LOVE_BIN" 2>/dev/null || true

# 库搜索路径
if [ -n "$LOVE_LIB" ] && [ -d "$LOVE_LIB" ]; then
    export LD_LIBRARY_PATH="$LOVE_LIB:/usr/lib:/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

# 切入触摸模式（仅当原值已知）
if [ -n "$TPCTRL_ORIG" ] && [ "$TPCTRL_ORIG" != "0" ]; then
    echo 0 > "$TPCTRL" 2>/dev/null && echo "[launcher] tpctrl: $TPCTRL_ORIG -> 0"
fi

cd "$APP_DIR" || exit 1

# ★ 要跑哪个应用：main.lua 是分发器，第一个参数就是应用名。
#   在真实菜单里，这个值由 Ports 入口脚本给出（见 Ports/RGDS Suwayomi.sh，
#   它 export 的是 suwayomi）。touchtest / reader 是开发期模块，菜单里没有入口。
TT_APP="${RGDS_TT_APP:-suwayomi}"

echo "[launcher] 启动 LÖVE..."
echo "[launcher] app=$TT_APP  RGDS_INPUT_KEYS=${RGDS_INPUT_KEYS:-<未设=纯触摸>}  RGDS_SCREEN=${RGDS_SCREEN:-<未设=auto>}"
echo "[launcher] LD_LIBRARY_PATH=$LD_LIBRARY_PATH"
echo "----------------------------------------"

"$LOVE_BIN" "$APP_DIR" "$TT_APP"
rc=$?

echo "----------------------------------------"
printf '[launcher] love_exit_rc=%s date=%s\n' "$rc" "$(date -Iseconds)"

# 若有错误，补一份崩溃信息
if [ "$rc" -ne 0 ]; then
    {
        printf 'exit_code=%s\n' "$rc"
        tail -120 "$LOG"
        echo '[kernel tail]'
        dmesg 2>/dev/null | tail -60
    } > "$SESSION.crash.txt" 2>&1
    echo "[launcher] 已写崩溃信息到 $SESSION.crash.txt"
fi

# --- 汇总便于回传的单文件日志，写到【所有】可写的卡 ---
# 双卡机型：不确定前端认哪张、也不确定你会拔哪张，所以两张都写。
write_summary() {
    target="$1"
    {
        echo "===== RGDS Suwayomi 回传日志 ====="
        echo "时间        : $(date)"
        echo "退出码      : $rc"
        echo "LÖVE 运行时 : $LOVE_BIN"
        echo "程序目录    : $APP_DIR"
        echo "本包所在卡  : $PORTS_PARENT"
        echo "tpctrl 原值 : ${TPCTRL_ORIG:-(未知)}"
        echo
        echo "########## 挂载情况（用于判断双卡）##########"
        mount 2>/dev/null | grep -E 'mmcblk|sd'
        echo
        echo "########## 启动器 + 程序日志 ##########"
        cat "$LOG" 2>/dev/null
        echo
        echo "########## 程序自写日志 (logs/self.log) ##########"
        for p in "$APP_DIR/logs/self.log" /tmp/rgds_suwayomi.log; do
            if [ -f "$p" ]; then
                echo "--- $p ---"
                cat "$p"
            fi
        done
        echo
        echo "===== 日志结束 ====="
    } > "$target" 2>&1
}

WROTE=""
for root in /mnt/mmc /mnt/ports /mnt/sdcard /mnt/tf2 /mnt/game /mnt/sdcard2 /mnt/ext; do
    [ -d "$root" ] && [ -w "$root" ] || continue
    if write_summary "$root/RGDS_Suwayomi_log.txt"; then
        WROTE="$WROTE
$root"
    fi
done

# 同时在本应用目录留一份（随卡走，最不容易丢）
write_summary "$APP_DIR/logs/RGDS_Suwayomi_log.txt" 2>/dev/null && WROTE="$WROTE
$APP_DIR/logs"

# 兜底
if [ -z "$(printf '%s' "$WROTE" | tr -d ' \n')" ] && [ -w /tmp ]; then
    write_summary "/tmp/RGDS_Suwayomi_log.txt"
    WROTE="/tmp"
fi

# 去掉行首空白，得到干净的多行列表
WROTE=$(printf '%s\n' "$WROTE" | sed '/^[[:space:]]*$/d')

echo "[launcher] 回传日志已写入：$WROTE"

# --- 退出时上屏提示（实机无 zenity/yad，靠 notify.sh 的 weston-terminal 通道）---
RC_FILE="$APP_DIR/logs/EXIT_NOTICE.txt"
{
    printf 'RGDS Suwayomi 已退出\n\n'
    printf '退出码   : %s\n' "$rc"
    if [ "$rc" -eq 0 ]; then
        printf '状态     : 正常退出\n'
    else
        printf '状态     : 异常退出（详见崩溃信息）\n'
    fi
    printf '回传日志 : \n'
    printf '%s\n' "$WROTE" | while IFS= read -r r; do
        [ -n "$r" ] && printf '           %s/RGDS_Suwayomi_log.txt\n' "$r"
    done
    printf '\nLÖVE     : %s\n' "$LOVE_BIN"
} > "$RC_FILE" 2>&1

# ★ 只在**异常退出**时才上屏提示。
#   正常退出（rc=0）必须静默 —— 原来无条件弹一个停 12 秒的窗口，
#   那是早期排障用的，用户明确反馈"退出时那个等 12 秒的窗口不该再出现"。
#   异常退出仍然要弹：那种情况下用户需要看到退出码和日志路径。
if [ "$rc" -ne 0 ]; then
    screen_msg "RGDS Suwayomi 退出（异常 rc=$rc）" "$RC_FILE" 12
fi

sync
exit "$rc"
