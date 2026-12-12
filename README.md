# RGDS Suwayomi

**给双屏掌机 ANBERNIC RG DS Plus 写的 Suwayomi 漫画客户端。纯触摸、双屏分工，解压进卡就能用。**

A touch-first Suwayomi client for the dual-screen ANBERNIC RG DS Plus handheld, written in Lua on LÖVE 11.5.

> 这个应用不带你任何内容，它只是个客户端。服务器是你的，书源是你的。

---

## 它是什么

你在电脑或 NAS 上跑一个 [Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server)，这个程序把整个漫画库搬进掌机：
书架、章节、阅读器都是原生界面，全程手指操作。

这台机器的正确用法是**上屏看画面、下屏放列表和按钮** —— 手指按的地方和眼睛看的地方分开。
为此程序把两块屏当成一块 2048×768 的画布来布局：左半是上屏（0–1023），右半是下屏（1024–2047），
触摸事件统一换算回下屏坐标。

## 功能

- 书架 → 章节 → 阅读器，两步点进书里
- 服务端**已下载**的章节带标记，点开立刻出图，不用等源站
- 阅读器左右各留一条翻页区；点屏幕中间切换「整页 / 铺满」
- **双页模式**：上屏第 N 页、下屏第 N+1 页，翻一页走两页；横竖拿都成立
- **全屏**：藏掉标题条和工具栏，右上角留一颗半透明三条杠把菜单叫回来
- 【退出】带二级确认，防误触
- 登录状态记在卡上，会话过期会自动重登一次
- 加载中随时【取消（不等了）】，立刻退回书架，不等服务端
- 连不上会明确写出卡在哪一步（登录 / 连接 / 读取漫画库），并给【重试】
- 出问题时有错误屏（点一下就能退），日志落在卡上
- 自带 LÖVE 运行时，不需要预先安装任何东西，也不依赖卡上其他程序

## 安装（3 步）

1. 把仓库里的 `package/Ports` 文件夹合并进内存卡的 `Ports` 目录；提示「是否替换」选**全部替换**。
   装好后卡上会出现 `Ports/RGDS Suwayomi.sh`（菜单入口）和 `Ports/RGDS Suwayomi/`（程序本体）。
2. 用记事本打开 `Ports/RGDS Suwayomi/config.txt`，改三行：

   ```
   server = http://192.168.1.100:4567     ← 改成你自己的服务器地址
   user   =                                ← 没开登录验证就留空
   pass   =                                ← 同上
   ```

   `server` 必须写**局域网 IP**，不要写 `localhost` / `127.0.0.1`（那指的是机器自己）。
3. 插卡回机器，进 Ports 菜单，点【RGDS Suwayomi】。

如果停在引导屏，改完配置直接点屏上的【重新读取】，不用重启机器。

更详细的图文说明见 [`package/Ports/RGDS Suwayomi/使用说明.txt`](package/Ports/RGDS%20Suwayomi/使用说明.txt)。

## 连不上时按顺序查

1. `server` 这一行的 IP 写错没有（路由器重启、换 WiFi、开热点之后 IP 通常会变）
2. 电脑和掌机是不是连在**同一个** WiFi
3. 电脑防火墙有没有挡住 4567 端口

## 目录结构

```
package/
  Ports/
    RGDS Suwayomi.sh              # Ports 菜单入口
    RGDS Suwayomi/
      main.lua                    # 应用分发器（update/draw 对称的错误出口）
      suwayomi.lua                # 应用状态机：连接、书架、章节、阅读器
      ui.lua                      # 触摸控件：大按钮、可拖拽列表、toast、加载态
      reader.lua                  # 阅读器绘制与翻页
      api.lua                     # Suwayomi GraphQL / REST 客户端
      net.lua                     # 连通性探测（luasocket）
      net_async.lua               # 阻塞请求挪到后台线程（love.thread）
      imagecache.lua              # 图片下载 / 解码 / 内存与磁盘缓存
      store.lua                   # 配置、会话、日志的持久化
      rgds_screen.lua             # 双屏探测与触摸坐标映射
      rgds_evdev.lua              # 触摸设备发现与 evdev 解码
      rgds_input.lua              # 统一输入层（纯触摸优先）
      fonts.lua                   # 中文字体加载
      config.txt                  # 空白配置模板
      runtime/                    # LÖVE 11.5 aarch64 运行时（含许可证）
      fonts/                      # Noto Sans SC 子集（含 OFL 许可证）
tools/                            # 开发与测试工具（Python）
docs/ARCHITECTURE.md              # 设计说明：双屏布局、协程网络、缓存策略
```

## 从源码开发

- **运行环境**：RG DS Plus（RK3568 / Linux / 双 1024×768 屏，下屏触摸）。程序本身是 LÖVE 11.5 工程，
  在桌面上也可以用 LÖVE 启动调试（双屏布局会退化成一块窗口）。
- **改代码后**：直接替换卡上 `Ports/RGDS Suwayomi/*.lua` 即可，不用重新打包。
- **测试**（需要 Python 3 + `lupa`）：

  ```bash
  python tools/regress_all.py     # 全部测试套件
  python tools/regress.py         # 变异探针 + 打包断言
  python tools/pack.py            # 打出 dist/RGDS_Suwayomi_完整版.zip
  ```

  测试脚本沿用了开发机的临时目录 `F:/Temp`（不可用时自动退回 `/tmp`），可以按自己的环境改。

## 设计要点

- **双屏不是两块屏，是一块画布**：窗口按 2048×768 布局，下屏从 x=1024 开始；
  旋转（0/90/180/270）通过逻辑布局切换完成，而不是把输出旋转一下。
- **网络一律走协程**：阻塞的 HTTP 放到 worker 线程，主线程靠协程挂起等待，
  所以等待时界面不冻、还能点【取消】。
- **解码在 worker，纹理回主线程**：`love.graphics.newImage` 不能跨线程调用。
- **draw 纯读**：绘制阶段只读状态，缺图由 update 阶段统一排队补；
  否则每帧都会重复发请求，统计数字也会失真。
- **纯触摸优先**：物理按键通路默认关闭；所有必须可达的操作（尤其【退出】）都走屏幕。

更多细节见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 许可证

本项目代码以 **MIT** 发布，见 [`LICENSE`](LICENSE)。
随包分发的 LÖVE 运行时、Noto Sans SC 字体等第三方组件遵循各自许可证，见 [`THIRD-PARTY.md`](THIRD-PARTY.md)。

## 致谢

- [LÖVE](https://love2d.org/) —— 图形与输入运行时
- Noto Sans SC / 思源黑体 —— 中文字体
- **Roc** —— 感谢他开源了 RG DS Plus 上的触摸方案思路。本项目的触摸层是自己写的
  （自己发现设备节点、自己解 Type-B 多点协议、自己做 `SYN_DROPPED` 重同步），
  但没有他先把「怎么让程序真正拿到触摸」这条路走通，就不会有这个界面。
  阅读器的双页交互也参考了他的阅读器。
- [Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server) —— 服务端与其 API
