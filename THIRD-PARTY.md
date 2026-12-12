# 第三方组件与致谢

本仓库中由本项目自己编写的代码以 MIT 许可证发布（见 `LICENSE`）。
以下组件随包分发，各自遵循原有许可证。

## 运行时（`package/Ports/RGDS Suwayomi/runtime/`）

| 组件 | 版本 | 许可证 | 说明 |
| --- | --- | --- | --- |
| LÖVE | 11.5 | zlib | 图形 / 输入运行时，aarch64 构建。全文见 `runtime/LICENSE-love.txt` |
| LuaJIT | 5.1 | MIT | `liblove` 链接的 Lua 运行时 |
| libogg | — | BSD-3-Clause | Ogg 容器解复用 |
| libmodplug | — | Public Domain | MOD 音乐解码（LÖVE 依赖） |

`runtime/LICENSE-love.txt` 内附 LÖVE 及其依赖（ENet、FreeType、SDL 等）的许可证全文。

## 字体（`package/Ports/RGDS Suwayomi/fonts/`）

- **Noto Sans SC**（思源黑体家族），SIL Open Font License 1.1。
  本仓库内的 `NotoSansSC-RGDS.ttf` 是为这个项目裁剪的子集，许可证全文见
  `fonts/LICENSE-NotoSansSC.txt`。

## 其他

- `json.lua`、`lua` 各模块、`tools/` 下的 Python 工具均为本项目自写，不含第三方代码。
- **触摸方案致谢 [Roc]**：本项目的触摸层（`rgds_evdev.lua` / `rgds_input.lua`）是自己写的
  —— 自己扫描设备节点、自己解 Type-B 多点协议、自己做 `SYN_DROPPED` 重同步；
  但「怎么让 RG DS Plus 上的程序真正拿到触摸」这条思路，受益于 Roc 开源的方案。
  本仓库**不含**其项目的任何代码。
- 阅读器的**双页交互**参考了 Roc 的阅读器（只参考交互方式，未复制代码）。
