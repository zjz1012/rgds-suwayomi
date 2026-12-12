#!/bin/sh
# RGDS Plus 环境只读探测脚本
# 用法：把本文件拷到掌机任一可写目录，chmod +x 后执行：./probe.sh
# 目的：确认 Suwayomi 前端所需的输入/显示/网络能力基线
# 安全：全部为只读操作，不写 sysfs，不改 udev，不抓取触摸独占权

echo "===== Suwayomi for RGDSplus :: 环境探测 ====="
echo "采集时间：$(date)"
echo

echo "--- 1. 系统与内核 ---"
uname -a
echo
echo "model:      $(tr '\000' '\n' < /sys/firmware/devicetree/base/model 2>/dev/null)"
echo "compatible: $(tr '\000' '\n' < /sys/firmware/devicetree/base/compatible 2>/dev/null | tr '\n' ' ')"
echo

echo "--- 2. 内存（前端需常驻，判断余量）---"
grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree|CmaTotal):' /proc/meminfo
echo

echo "--- 3. 输入设备（找出触摸与物理按键的 event 号）---"
# 编号会随固件变化，脚本不写死 event1/event5
echo "按设备名查找（这才是可靠方式）："
for d in /sys/class/input/event*/device; do
    [ -e "$d" ] || continue
    name=$(cat "$d/name" 2>/dev/null)
    ev=$(basename "$(dirname "$d")")
    printf '  %-8s : %s\n' "$ev" "$name"
done
echo
echo "by-path 软链（稳定路径，绕过 event 编号漂移）："
ls -l /dev/input/by-path/ 2>/dev/null | sed 's/^/  /'
echo
echo "关键判定："
echo "  触摸节点应为 gt9xx-0"
echo "  物理按键应为 ANBERNIC-rk3568-keys"
echo

echo "--- 4. 触摸固件模式开关 ---"
if [ -r /sys/class/anbernic_misc/tpctrl ]; then
    echo "tpctrl = $(cat /sys/class/anbernic_misc/tpctrl)"
    echo "  （已知值 0 或 1。若为 1 可能需切 0 才能正常消费触摸，"
    echo "    但本脚本只读，切换请由启动脚本在确认值后处理）"
else
    echo "tpctrl 不存在或不可读 —— 该固件可能没有此开关，属正常情况"
fi
echo

echo "--- 5. 触摸轴范围（映射坐标用）---"
for d in /sys/class/input/event*/device; do
    [ -e "$d/name" ] || continue
    name=$(cat "$d/name" 2>/dev/null)
    [ "$name" = "gt9xx-0" ] || continue
    echo "  找到 gt9xx-0："
    echo "    abs 信息："
    cat "$d/capabilities/abs" 2>/dev/null | sed 's/^/      /'
    # 逐轴读出 min/max，不硬编码 1024/768
    for ax in X Y; do
        case "$ax" in
            X) code=003 ;;
            Y) code=004 ;;
        esac
        # 设备可能不暴露 per-axis 文件，退化处理
        if [ -r "$d/abs" ]; then
            echo "    abs: $(cat "$d/abs")"
            break
        fi
    done
    echo "    slots: $(cat "$d/capabilities/abs" 2>/dev/null | head -c 200)"
    break
done
echo
echo "提示：若上面拿不到精确 min/max，程序运行时应用 ioctl(EVIOCGABS) 读取，"
echo "      不要硬编码 1024/768。"
echo

echo "--- 6. 显示与合成器（双屏是重点）---"
echo "DRM 输出："
for d in /sys/class/drm/card*-*; do
    [ -e "$d" ] || continue
    printf '  %s\n' "$(basename "$d")"
    printf '    status  : %s\n' "$(cat "$d/status" 2>/dev/null)"
    printf '    enabled : %s\n' "$(cat "$d/enabled" 2>/dev/null)"
    printf '    modes   : %s\n' "$(cat "$d/modes" 2>/dev/null | tr '\n' ' ')"
done
echo
echo "Weston 进程与版本："
ps -ef 2>/dev/null | grep -i weston | grep -v grep | sed 's/^/  /'
weston --version 2>/dev/null | sed 's/^/  /'
echo
echo "Weston 日志里的输出布局（若有）："
if [ -r /var/log/weston.log ]; then
    grep -iE 'output|DSI|seat|input|touch|logical' /var/log/weston.log 2>/dev/null | tail -30 | sed 's/^/  /'
else
    echo "  /var/log/weston.log 不可读"
fi
echo

echo "--- 7. Wayland / 运行时环境 ---"
echo "WAYLAND_DISPLAY = ${WAYLAND_DISPLAY:-(未设置)}"
echo "XDG_RUNTIME_DIR = ${XDG_RUNTIME_DIR:-(未设置)}"
echo "socket 文件："
ls -l "${XDG_RUNTIME_DIR:-/var/run}"/wayland-* 2>/dev/null | sed 's/^/  /'
echo

echo "--- 8. 网络与 HTTP 工具（决定 API 层实现方式）---"
echo "本机 IP："
ip addr show 2>/dev/null | grep -E 'inet ' | sed 's/^/  /'
echo
echo "到服务端 192.0.2.10:4567 的连通性："
if command -v curl >/dev/null 2>&1; then
    echo "  curl 存在：$(curl --version 2>/dev/null | head -1)"
    echo "  测试连通（-sS -m 5，只看 HTTP 头）："
    curl -sS -m 5 -o /dev/null -w '    HTTP %{http_code}  耗时 %{time_total}s\n' \
        http://192.0.2.10:4567/ 2>&1 | sed 's/^/  /'
else
    echo "  ! curl 不存在"
fi
echo
if command -v wget >/dev/null 2>&1; then
    echo "  wget 存在：$(wget --version 2>/dev/null | head -1)"
else
    echo "  ! wget 不存在"
fi
echo

echo "--- 9. TLS 能力（若未来用 https/域名）---"
if command -v openssl >/dev/null 2>&1; then
    echo "  openssl: $(openssl version 2>/dev/null)"
else
    echo "  ! openssl 不存在 —— https 需自行带 luasec 或不使用 TLS"
fi
echo

echo "--- 10. LÖVE 运行时（Balatro 已证明可跑，确认路径）---"
find / -maxdepth 6 -name 'love*' -type f 2>/dev/null | grep -iE 'love(\.aarch64)?$|love$' | head -20 | sed 's/^/  /'
echo "  若 Balatro 已安装，参考其运行时："
ls -l /mnt/mmc/Ports/BalatroDual/runtime/ 2>/dev/null | sed 's/^/  /'
echo

echo "--- 11. Ports 目录 ---"
ls -l /mnt/mmc/Ports/ 2>/dev/null | sed 's/^/  /'
echo
echo "挂载情况："
mount 2>/dev/null | grep -E 'mmcblk' | sed 's/^/  /'
echo

echo "===== 探测结束 ====="
echo "请把完整输出回传。"
