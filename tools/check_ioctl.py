#!/usr/bin/env python3
"""核对 rgds_evdev.lua 里的 ioctl 编码是否符合 Linux 内核定义。

⚠️ 本脚本必须【直接从 Lua 源码里解析】编码，不能手抄一份副本。
   2026-09-20 的教训：早期版本把 Lua 实现硬编码在 Python 里，结果 Python 抄错了，
   报出"一致"，而真正的 Lua 漏了 0x40 偏移 —— 检查器本身成了盲区。

Linux 内核（asm-generic/ioctl.h）:
    _IOC_NRBITS   = 8      _IOC_NRSHIFT   = 0
    _IOC_TYPEBITS = 8      _IOC_TYPESHIFT = 8
    _IOC_SIZEBITS = 14     _IOC_SIZESHIFT = 16
    _IOC_DIRBITS  = 2      _IOC_DIRSHIFT  = 30
    _IOC_READ = 2, _IOC_WRITE = 1
    _IOC(dir,type,nr,size) = (dir<<30)|(type<<8)|(nr<<0)|(size<<16)

input.h:
    #define EVIOCGABS(abs) _IOR('E', 0x40 + (abs), struct input_absinfo)
    #define EVIOCGRAB      _IOW('E', 0x90, int)

struct input_absinfo = { __s32 value, minimum, maximum, fuzz, flat, resolution } = 24 字节
"""

import os
import re
import sys

SIZEOF_ABSINFO = 24
IOC_READ = 2
IOC_WRITE = 1
TYPE_EVDEV = 0x45  # 'E'


def _IOC(dir_, type_, nr, size):
    return (dir_ << 30) | (type_ << 8) | nr | (size << 16)


def _IOR(type_, nr, size):
    return _IOC(IOC_READ, ord(type_), nr, size)


def _IOW(type_, nr, size):
    return _IOC(IOC_WRITE, ord(type_), nr, size)


def kernel_EVIOCGABS(abs_):
    return _IOR("E", 0x40 + abs_, SIZEOF_ABSINFO)


def kernel_EVIOCGRAB():
    return _IOW("E", 0x90, 4)  # int = 4 字节


# ---------------------------------------------------------------------------
# 从 Lua 源码解析实际用到的常量与编码
# ---------------------------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LUA = os.path.join(
    os.path.dirname(HERE),
    "package", "Ports", "RGDS Suwayomi", "rgds_evdev.lua",
)


def read_lua(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def lua_number(src, name, default=None):
    """取 `local NAME = <十进制或 0x 十六进制>` """
    m = re.search(r"\blocal\s+" + re.escape(name) + r"\s*=\s*(0x[0-9a-fA-F]+|\d+)", src)
    if not m:
        return default
    return int(m.group(1), 0)


def lua_IOC(src):
    """把 `local function IOC(dir, type_, nr, size) return bit.bor(...) end` 求值。

    返回一个「按参数名取值」的求值器。evaluate(resolver) 里的 resolver(name)
    给出每个形参的数值。这样即使 Lua 换了形参顺序也能正确复现。

    ⚠️ 必须同时收集两种项（曾经只收 bit.lshift，结果把裸 nr 漏掉，
       于是检查器自己算错、报了个假"不一致"）：
         bit.lshift(X, N)  ->  (X << N)
         X                 ->  X          （bit.bor 里的裸项，通常是 nr）
    """
    m = re.search(r"local\s+function\s+IOC\s*\((.*?)\)(.*?)end", src, re.S)
    if not m:
        return None
    params = [p.strip() for p in m.group(1).split(",")]
    body = m.group(2)

    # 取出 bit.bor(...) 的完整参数串。注意 Lua 里参数可以换行，
    # 所以不能用 [^)]* 之类的短匹配，要从 bit.bor( 起做括号配平。
    start = body.find("bit.bor(")
    if start < 0:
        return None
    i = start + len("bit.bor(")
    depth = 1
    while i < len(body) and depth > 0:
        if body[i] == "(":
            depth += 1
        elif body[i] == ")":
            depth -= 1
        i += 1
    bor_args = body[start + len("bit.bor("):i - 1]

    # 先把 bit.lshift(...) 整段抠掉，剩下的裸参数就是直接 | 进去的
    terms = []  # (kind, token, shift)
    lshift_re = re.compile(
        r"bit\.lshift\(\s*([A-Za-z_]\w*|0x[0-9a-fA-F]+|\d+)\s*,\s*(\d+)\s*\)"
    )

    def _grab(mm):
        terms.append(("lshift", mm.group(1), int(mm.group(2))))
        return "\x00"   # 占位，避免逗号分割时产生空项

    stripped = lshift_re.sub(_grab, bor_args)
    for raw in stripped.split(","):
        tok = raw.strip()
        if not tok or tok == "\x00":
            continue
        terms.append(("plain", tok, 0))

    if not terms:
        return None

    def evaluate(resolver):
        val = 0
        for kind, tok, shift in terms:
            if tok in params:
                v = resolver(tok)
            elif tok.startswith("0x"):
                v = int(tok, 16)
            elif tok.lstrip("-").isdigit():
                v = int(tok)
            else:
                raise ValueError("无法识别的项：%r" % tok)
            val |= (int(v) & 0xFFFFFFFF) << shift
        return val & 0xFFFFFFFF

    return evaluate


def lua_EVIOCGABS(src):
    """求值 EVIOCGABS(abs)：找出它内部怎么算 nr。"""
    m = re.search(r"local\s+function\s+EVIOCGABS\s*\(\s*(\w+)\s*\)(.*?)\nend", src, re.S)
    if not m:
        return None, "未找到 EVIOCGABS 定义"
    arg, body = m.group(1), m.group(2)

    evaluate = lua_IOC(src)
    if evaluate is None:
        return None, "无法解析 IOC 辅助函数"

    dir_ = lua_number(src, "IOC_READ")
    ty = lua_number(src, "IOC_TYPE_EVDEV", TYPE_EVDEV)
    size = lua_number(src, "ABSINFO_SIZE", SIZEOF_ABSINFO)
    base = lua_number(src, "EVIOCGABS_NR_BASE", 0)
    if dir_ is None or size is None:
        return None, "缺少 IOC_READ / ABSINFO_SIZE 定义"

    # EVIOCGABS 里 nr 是怎么传给 IOC 的？
    if re.search(r"EVIOCGABS_NR_BASE\s*\+\s*" + re.escape(arg), body):
        nr_of = lambda a: base + a
    elif re.search(r"0x40\s*\+\s*" + re.escape(arg), body):
        nr_of = lambda a: 0x40 + a
    else:
        # 直接把 arg 当 nr —— 这就是 bug
        return None, ("EVIOCGABS 没有把 0x40 加进 nr！"
                      "（内核是 0x40 + abs，漏掉会让 ioctl 落到不存在的命令号，"
                      "读回的 min/max 恒为 0）")

    def call(abs_):
        # 按形参名喂值，不依赖 IOC 的具体形参顺序
        values = {"dir": dir_, "type": ty, "type_": ty, "ty": ty,
                  "nr": nr_of(abs_), "size": size}
        return evaluate(lambda name: values.get(name, 0))

    return call, None


def lua_EVIOCGRAB(src):
    m = re.search(r"local\s+EVIOCGRAB\s*=\s*IOC\(([^)]*)\)", src)
    if not m:
        m2 = re.search(r"local\s+EVIOCGRAB\s*=\s*bit\.bor\((.*?)\)\s*\n", src, re.S)
        if m2:
            return None, "EVIOCGRAB 为旧式裸 bit.bor 写法，请改用 IOC() 统一构造"
        return None, "未找到 EVIOCGRAB 定义"

    evaluate = lua_IOC(src)
    if evaluate is None:
        return None, "无法解析 IOC 辅助函数"

    args = [a.strip() for a in m.group(1).split(",")]
    resolved = []
    for name in args:
        if name.startswith("0x"):
            resolved.append(int(name, 16))
        elif name.lstrip("-").isdigit():
            resolved.append(int(name))
        else:
            resolved.append(lua_number(src, name, 0))

    values = {"dir": resolved[0] if len(resolved) > 0 else 0,
              "type": resolved[1] if len(resolved) > 1 else 0,
              "type_": resolved[1] if len(resolved) > 1 else 0,
              "ty": resolved[1] if len(resolved) > 1 else 0,
              "nr": resolved[2] if len(resolved) > 2 else 0,
              "size": resolved[3] if len(resolved) > 3 else 0}
    try:
        return evaluate(lambda name: values.get(name, 0)), None
    except Exception as exc:  # noqa: BLE001
        return None, "EVIOCGRAB 参数解析失败：%s" % exc


def show(label, a, b):
    if a is None or b is None:
        print("%-34s ★ 无法求值（a=%s b=%s）" % (label, a, b))
        return False
    mark = "OK 一致" if a == b else "★ 不一致"
    print("%-34s 内核=0x%08X (%11d)   Lua=0x%08X (%11d)   %s"
          % (label, a, a, b, b, mark))
    return a == b


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_LUA
    if not os.path.isfile(path):
        print("找不到 Lua 源文件：%s" % path)
        return 2
    src = read_lua(path)
    print("源文件：%s" % path)
    print()

    ok_all = True
    print("=" * 100)
    print("EVIOCGABS 对比")
    print("=" * 100)
    lua_gabs, gabs_err = lua_EVIOCGABS(src)
    for name, ax in [("ABS_X(0)", 0), ("ABS_Y(1)", 1),
                     ("ABS_MT_POSITION_X(53)", 53), ("ABS_MT_POSITION_Y(54)", 54)]:
        got = lua_gabs(ax) if lua_gabs else None
        ok_all &= show("EVIOCGABS(%s)" % name, kernel_EVIOCGABS(ax), got)

    print()
    print("=" * 100)
    print("EVIOCGRAB 对比")
    print("=" * 100)
    lua_grab, grab_err = lua_EVIOCGRAB(src)
    ok_all &= show("EVIOCGRAB", kernel_EVIOCGRAB(), lua_grab)

    print()
    print("=" * 100)
    print("结论")
    print("=" * 100)
    if gabs_err:
        print("EVIOCGABS: %s" % gabs_err)
    if grab_err:
        print("EVIOCGRAB: %s" % grab_err)
    if ok_all:
        print("全部一致 ✓ —— 编码与内核定义相符。")
    else:
        print("存在不一致 ✗ —— 上面的 ★ 行就是问题所在。")
        print()
        print("排查口径：")
        print("  EVIOCGABS(abs) 的 nr 必须是 0x40 + abs（input.h 的 _IOR 宏展开）")
        print("  EVIOCGRAB      的 size 字段必须是 4（int），不是 0")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
