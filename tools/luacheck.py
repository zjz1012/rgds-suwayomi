import sys, os, lupa

# 默认校验「实际打包出去的那份」；如需校验别处，命令行传路径即可
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "package", "Ports", "RGDS Suwayomi")
files = sys.argv[1:] or [
    os.path.join(APP, "conf.lua"),          # ★ 必须存在，否则 LÖVE 默认 800x600
    os.path.join(APP, "main.lua"),          # 分发器
    os.path.join(APP, "rgds_screen.lua"),   # 双屏布局 + 坐标映射
    os.path.join(APP, "rgds_evdev.lua"),    # evdev 解码
    os.path.join(APP, "rgds_input.lua"),    # 输入层（默认纯触摸）
    os.path.join(APP, "json.lua"),          # JSON 编解码（自己写的，真机无 cjson）
    os.path.join(APP, "store.lua"),         # 会话落盘
    os.path.join(APP, "net.lua"),           # HTTP / 连通性探测
    os.path.join(APP, "api.lua"),           # GraphQL 接口层
    os.path.join(APP, "imagecache.lua"),    # 图片下载 + 解码 + 负缓存
    os.path.join(APP, "ui.lua"),            # 触摸控件（按钮 / 列表 / 文本块）
    os.path.join(APP, "touchtest.lua"),     # 应用：触摸链路验证
    os.path.join(APP, "reader.lua"),        # 应用：阅读器骨架
    os.path.join(APP, "msgbox_app.lua"),    # 应用：文本显示器
    os.path.join(APP, "suwayomi.lua"),      # 应用：★ 正式阅读器（库→章节→看图）
    os.path.join(APP, "fonts.lua"),         # ★ 中文字体加载（默认字体没有汉字）
]

L = lupa.LuaRuntime(unpack_returned_tuples=True)
load = L.eval("function(s, n) local f, err = load(s, n); if f then return true, nil else return false, err end end")

ok_all = True
for path in files:
    if not os.path.exists(path):
        ok_all = False
        print(f"[FAIL] {path}\n       文件不存在 —— 名字写错了？还是被删掉了？")
        continue
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    ok, err = load(src, path)
    if ok:
        print(f"[OK]   {os.path.relpath(path, BASE)}")
    else:
        ok_all = False
        print(f"[FAIL] {path}\n       {err}")

sys.exit(0 if ok_all else 1)
