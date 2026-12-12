#!/bin/sh
# =============================================================================
# RGDS Suwayomi —— Ports 菜单入口
# =============================================================================
# 安装后位置：/mnt/mmc/Ports/RGDS Suwayomi.sh
# 程序目录  ：/mnt/mmc/Ports/RGDS Suwayomi/
#
# ★ 第十五轮起**只有一个入口**。
#   以前这里有四个：上屏探针 / 连通性探测骨架 / 触摸链路验证 / 正式应用。
#   前三个是开发期用来定位问题的，对拿到包的人只是干扰 ——
#   四个长得像的名字摆在一起，没人知道该点哪个。现在只剩这一个。
#
# ★ 配置在同一个目录的 config.txt 里（服务器地址 + 用户名 + 密码三行）。
#   还没配的话，程序会停在引导屏上，照着屏幕写的做就行，不用敲命令。
#
# ★ 为什么要这么麻烦地找目录（而不是 exec ./launch.sh）：
#   Ports 菜单调用本脚本时的工作目录**不是**本脚本所在目录，
#   直接写相对路径会找不到 launch.sh。$0 也可能是个相对路径。
# =============================================================================

set -u

PORTS_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 1
APP_DIR="$PORTS_DIR/RGDS Suwayomi"
LAUNCHER="$APP_DIR/launch.sh"

if [ ! -r "$LAUNCHER" ]; then
    printf '[RGDS Suwayomi] 找不到启动器：%s\n' "$LAUNCHER" >&2
    printf '[RGDS Suwayomi] 请确认 "RGDS Suwayomi" 目录已解压到同一个 Ports/ 下。\n' >&2
    exit 127
fi

export RGDS_TT_APP=suwayomi
exec /bin/bash "$LAUNCHER" "$@"
