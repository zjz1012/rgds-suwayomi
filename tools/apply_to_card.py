#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 `package/Ports/RGDS Suwayomi/` 同步到掌机卡上的 `Ports/RGDS Suwayomi/`。

为什么要单独做一个脚本
====================
上卡是**唯一一个"不可逆且碰用户数据"**的步骤：卡上那份 `config.txt`
是用户自己填的服务器地址与账号密码。手工复制很容易顺手全选覆盖 ——
那等于把用户的配置清空，而且**当场看不出来**（下次启动才发现登录失败）。

所以这里的规矩是硬的：

    * 默认 **dry run**：只打印"会覆盖哪几个、备份到哪"，一个字节都不写
    * `--apply` 才真写
    * **`config.txt` 永不在候选里**（写死在 NEVER 里，不看内容、不比时间）
    * 覆盖前先把卡上那份**备份**出去（含时间戳），并核对备份 md5
    * 写完**复核**：本地 vs 卡上 md5 必须一致，不一致就报红

用法
====
    python tools/apply_to_card.py                 # 先看清单（dry run）
    python tools/apply_to_card.py --apply         # 真写
    python tools/apply_to_card.py --card J:       # 指定盘符
    python tools/apply_to_card.py --apply --all   # 连"卡上没有的新文件"也一起放上去
"""
import hashlib
import os
import shutil
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
REL = os.path.join("Ports", "RGDS Suwayomi")

# ★★★ 这三个字是硬的：卡上那份是用户自己的服务器与账号
NEVER = {"config.txt"}

# 卡上不用放的东西（只上真机跑得着的）
SKIP_SUFFIX = (".md", ".pyc")


def md5(path, buf=1 << 20):
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            while True:
                b = f.read(buf)
                if not b:
                    break
                h.update(b)
    except OSError as e:
        return "<读不了：%s>" % e
    return h.hexdigest()


def find_card(explicit=None):
    """找一张插着的卡：<盘符>:/Ports 存在。"""
    if explicit:
        cands = [explicit.rstrip("/\\")]
    else:
        cands = ["%s:" % c for c in "IJKLMNOPQRSTUVWXYZ"]
    for d in cands:
        if os.path.isdir(os.path.join(d + os.sep, "Ports")):
            return d
    return None


def main(argv):
    apply_ = "--apply" in argv
    card = None
    if "--card" in argv:
        card = argv[argv.index("--card") + 1]
    allf = "--all" in argv

    if not os.path.isdir(SRC_DIR):
        print("!! 本地目录不存在：%s" % SRC_DIR)
        return 2

    c = find_card(card)
    if not c:
        print("找不到卡：没有任何盘符下存在 `Ports` 目录。")
        print("（插上卡再说 —— 也可以显式指定：--card J:）")
        return 1
    dst_dir = os.path.join(c + os.sep, REL)
    print("卡：%s" % c)
    print("目标目录：%s（%s）" % (dst_dir, "已存在" if os.path.isdir(dst_dir) else "★ 不存在"))

    names = sorted(n for n in os.listdir(SRC_DIR)
                   if not n.endswith(SKIP_SUFFIX))
    same, diff, missing, refused = [], [], [], []
    for n in names:
        s = os.path.join(SRC_DIR, n)
        d = os.path.join(dst_dir, n)
        if n in NEVER:
            refused.append(n)
            continue
        if not os.path.isfile(d):
            missing.append(n)
            continue
        (same if md5(s) == md5(d) else diff).append(n)

    print()
    print("本地 %d 个文件：" % len(names))
    print("  一致 %d：%s" % (len(same), "、".join(same[:6]) + ("…" if len(same) > 6 else "")))
    print("  不同 %d：%s" % (len(diff), "、".join(diff) if diff else "（无）"))
    print("  卡上没有 %d：%s" % (len(missing), "、".join(missing) if missing else "（无）"))
    print("  ★ 拒不动 %d：%s  ← 卡上那是你自己的服务器地址与账号密码"
          % (len(refused), "、".join(refused) if refused else "（无）"))

    todo = diff + (missing if allf else [])
    if not todo:
        print()
        print("要覆盖的：0 个 —— 卡上已经是最新的（%s）"
              % ("含新文件" if allf else "★ 卡上没有的新文件没算在内，需要就加 --all"))
        return 0

    stamp = time.strftime("%Y%m%d_%H%M%S")
    bk = os.path.join("F:", os.sep, "Temp", "card_backup_" + stamp)

    print()
    print("将要覆盖 %d 个（备份到 %s）：" % (len(todo), bk))
    for n in todo:
        s = os.path.join(SRC_DIR, n)
        print("  %-22s %9d 字节" % (n, os.path.getsize(s)))

    if not apply_:
        print()
        print("（dry run，一个字节都没写。要真写：加 --apply）")
        return 0

    os.makedirs(bk, exist_ok=True)
    print()
    for n in todo:
        s = os.path.join(SRC_DIR, n)
        d = os.path.join(dst_dir, n)
        if os.path.isfile(d):
            fid = md5(d)
            shutil.copy2(d, os.path.join(bk, n))
            if md5(os.path.join(bk, n)) != fid:
                print("!! 备份核对失败，停在这里：%s" % n)
                return 3
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copy2(s, d)
        ok = md5(s) == md5(d)
        print("  %s %s" % ("OK  " if ok else "FAIL", n))
        if not ok:
            return 3

    print()
    print("复核：本地 == 卡上，共 %d 个。" % len(todo))
    if os.path.isfile(os.path.join(dst_dir, "config.txt")):
        print("config.txt 原样没动：%s 字节"
              % os.path.getsize(os.path.join(dst_dir, "config.txt")))
    print("备份在：%s" % bk)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
