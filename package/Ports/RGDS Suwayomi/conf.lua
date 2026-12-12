--[[
  conf.lua —— 游戏/应用目录配置（LÖVE 在 main.lua 之前加载它）

  ★ 这个文件是**必须有的**，而且原来**一直缺着**。
    没有它，LÖVE 用内置默认值 —— 其中窗口尺寸是 **800x600**。

    后果（回看前几轮的实机反馈，全都对上了）：
        用户："预览图显示不完整" / "下超出屏幕范围"
        → 界面是按 1024x768 画的，窗口却只有 800x600，右边和下边被裁掉。

    → 所以这里显式写 1024x768：这是**被实机验证过**的基线尺寸。
      真正要不要双屏，由 rgds_screen.init() 在运行时探测后决定
      （它会把窗口升到 2048x768）。

  ★ 初始尺寸故意写 1024x768 而不是 2048x768：
    万一双屏探测/重开窗口失败，我们仍然落在**已验证过**的配置上，
    而不是一个没验证过的尺寸。
]]

function love.conf(t)
  t.identity = "rgds_touchtest"      -- 存档/save 目录名
  t.version  = "11.5"

  -- 基线尺寸：与实机验证过的一致
  t.window.title     = "RGDS"
  t.window.width     = 1024
  t.window.height    = 768
  t.window.resizable = false
  t.window.vsync     = 1

  -- ★ 这三个必须开
  --   touch    : 本机唯一的"关闭"手段是手指点击
  --   joystick : 本机的物理按键在 SDL 看来是手柄类设备
  --   mouse    : 有些配置下 SDL 把触摸当鼠标事件送进来
  t.modules.touch    = true
  t.modules.joystick = true
  t.modules.mouse    = true

  -- 关掉确定用不到的，降低启动失败概率
  t.modules.physics  = false
  t.modules.video    = false

  -- ★ 保留 audio（不打开设备也不报错），但别让它拖慢启动
  t.modules.audio    = true
end
