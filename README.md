# Apple Music 桌面歌词（Windows）

给 Windows 版 **Apple Music** 补一个类似 QQ 音乐桌面歌词的悬浮窗：透明、无边框、置顶，**逐字弹跳（每个字/词唱到后轻微上浮放大再回弹）** + 逐字卡拉 OK 高亮 + 翻译 + 常驻「歌名 · 歌手」，并通过读取 Apple Music 内部播放时钟（CMTimebase）做到和 Apple Music 原生歌词一致的逐字同步精度。

> 非官方项目，与 Apple 公司无关，仅供个人学习与交流；请支持正版 Apple Music。

**演示视频**：[B站 · AppleMusic桌面歌词](https://www.bilibili.com/video/BV1AkUUzUEQY/)

当前版本：**R1.1.13（正式版）**

> R1.1.13：
> - 新增「歌词库设置」：自动打开歌词页获取官方歌词（默认关闭，可在设置中手动开启）、比对并选用最全歌词、选择歌词库（官方 / AMLL / QQ / LRCLIB / 网易云）
> - 顶部歌名 · 歌手后可显示「来源：xxx」（竖排显示短标签），可在「歌词库设置 → 在标题显示歌词来源」关闭
> - 修复多源比对在慢网下退出卡顿与后台线程累积问题
> - 修复仅选官方歌词库时旧缓存校验失败可能无歌词的问题
> - 优化最全歌词比对，避免时间轴异常或离群长错版干扰结果
> - 注：仅选官方歌词库时会临时联网借用其它歌词库的文本作校验参照，但不会展示或使用其歌词
> - 注：开启「比对并选用最全歌词」后，极端慢网下旧请求可能占用比对并发，导致新歌短暂等待或只返回部分来源结果（默认关闭）

> R1.1.12：
> - 修复打开迷你播放程序时“隐藏 Apple Music”只隐藏小窗、主窗口仍留在桌面的问题
> - 歌词悬停控制条新增队列键（直接打开 Apple Music 窗口）与音量键（只调节 Apple Music 应用音量，不影响系统主音量；注：Apple Music 原生音量滑块数值不会同步变化，但实际听感和音量比例会被正确控制）
> - 内部播放时钟可用时始终以内部时钟为准，不再被 SMTC 滞后误判回退

> R1.1.11：
> - 新增竖排歌词显示（右键歌词 → 歌词设置 → 竖排歌词，可选歌名在左/右）
> - 新增竖排固定窗框与歌名列锚定，歌词列整块紧贴歌名列
> - 支持竖排逐字弹跳、翻译与合唱/和声双槽同屏
> - 修复竖排长句被裁切、同歌回跳进度后卡住、前奏吞第一句歌词问题

> R1.1.0：
> - 新增逐字跳动功能（按 Apple Music 实测复刻，R&B 长音跟随实际演唱时长）
> - 修复歌词检索错误问题
> - 修复找下一首歌时抢占鼠标焦点问题
> - 修复退出时可能导致 Apple Music 崩溃的隐患
> - 修复逐字弹跳时相邻字符重合问题
> - 修复歌词与播放进度不同步问题
> - 修复长句/大字号歌词超出窗口被裁切问题
> - 修复时钟回退后无法自动恢复高精度问题

> R1.0.2 更新：歌曲最后一句唱完后显示**下一首歌的歌名和歌手**（从 Apple Music 播放队列读取，队列为空时显示「已是最后一首」）。

> R1.0.2 修复：隐藏 Apple Music 到后台后，点击任务栏固定图标 / 开始菜单 / 快捷方式重新打开时，Apple Music 不会自己把被 `SW_HIDE` 的旧窗口显示出来（单实例机制只会短暂启动第二个 `AppleMusic.exe` 做激活转发）。现在程序会在隐藏期间监测新出现的 AppleMusic 临时进程，检测到就主动把旧窗口恢复到前台，并取消隐藏状态。

> R1.0.1 重点修复：热门歌曲无歌词（如《珊瑚海》）、合唱/双声部无法同屏显示、R&B 转音长音逐字对不上，以及修改分辨率/缩放后歌词窗卡死。

---

## 功能特性

- **逐字卡拉 OK 高亮**：按真实字级时间戳从左到右平滑扫光，长音/转音按实际时长扫完（不再把长音截成 300ms 瞬间亮满），与 Apple Music 原生歌词填充进度一致；英文歌按单词点亮
- **歌词逐字弹跳**：按 Apple Music 小窗逐帧实测复刻——当前句每个字/词开始唱时约 0.5 秒内上浮约 25% 字高、峰值放大到 1.17 倍再回落；拖长音 / 哼唱（R&B 转音等）保持峰值直到该字唱完再回落；唱完保持轻微放大上提（约 4%），整句不整体跳动；已唱、在唱、未唱分别高亮/扫光/灰色，下方保留翻译和下一句预告；可在「歌词设置 → 歌词逐字弹跳」关闭
- **合唱双声部同屏**：优先读取 Apple Music 当前加载的官方 TTML（只读 AppleMusic.exe 进程内存，无需依赖第三方词库），两个演唱人时间重叠时同时显示两行歌词；背景和声（`x-bg`）也会作为第二行同步显示；官方内存 TTML 取不到时回退 AMLL TTML 词库，再回退 QQ QRC（自动剥离「男：/女：/合：」标注）
- **竖排歌词**：在「歌词设置 → 竖排歌词」切换为竖写竖排，并可选择歌名在左/右；拉丁词与符号保持水平嵌在竖列中，逐字弹跳与翻译照常；固定窗框、恒定字号，歌名列固定锚定，歌词列整块紧贴歌名列，合唱/和声双槽同屏、不遮挡歌名
- **间奏与结尾提示**：前奏 / 长间奏（≥1.5 秒）显示 Apple 风格 `• • •` 动效——三个圆点随间奏进度依次点亮并做呼吸脉冲（变亮、变大、向外散开再收回），下方仍预告下一句；临近最后一句唱完前会后台预取下一首歌，最后一句结束后显示「下一首歌：歌名 · 歌手」（队列最后一首时显示「已是最后一首」），不再一直停留在全亮的最后一句
- **与 Apple Music 原生歌词同源的时钟**：只读挂接 Apple Music 播放引擎 `AMPLibraryAgent.exe` 中 CoreMedia 的 `CMTimebaseGetTime`，直接读内部 `CMTimebase` 播放位置（纳秒级 `value/timescale` + QPC 外推），不再受 SMTC 整秒量化误差影响
- **自动兼容 / 回退**：
  - 内置 `capstone`，Apple Music 更新导致 `CoreMedia.dll` 函数序言变化时自动反汇编、定位 RIP 相对寻址并重定位跳板
  - 挂接失败（Apple Music 未运行、版本无法安全处理、权限不足等）自动退回 SMTC 整秒位置 + 单调钟估算的「兼容模式」，不崩溃不影响播放
  - 托盘菜单显示当前模式：`时钟模式：内部时钟（逐字高精度）` / `时钟模式：兼容模式（SMTC 估算）`
- **顶部常驻歌名 · 歌手**：歌词上方一行小字（如「手写的从前 · 周杰伦」），可同时在后面显示当前歌词来源（如「来源：AMLL TTML」，可在「歌词库设置」关闭）
- **多源歌词**：Apple Music 官方 TTML（只读提取 `AppleMusic.exe` 内存里当前加载的歌词，按歌名/时长/歌词文本核对）→ AMLL TTML 词库（第三方镜像，经 iTunes 搜索反查曲目 ID）→ QQ 音乐 QRC（程序内纯 Python 解密，无需额外依赖）→ QQ 普通 LRC → LRCLIB → 网易云音乐 逐级回退；自动清洗 `(feat. xxx)` 等括号标题再搜索；自动繁转简与异体字归一；按歌名/歌手/专辑/时长匹配版本；缓存到 `data/lyrics/`（不再缓存「暂无歌词」失败结果）
- **分辨率 / 缩放变化自恢复**：监听屏幕几何与 DPI 变化，自动重排、校正位置并重建分层窗口表面；另有绘制看门狗，改分辨率/缩放导致停止重绘时自动恢复
- **歌词悬浮窗交互**：
  - 左键拖动移动（位置记忆）；双击锁定/解锁（锁定后鼠标穿透）；Ctrl + 滚轮调字号
  - 右键歌词或托盘红色「词」图标打开菜单：显示/隐藏、锁定、强制歌词置顶（防新窗口遮挡，默认开启）、显示翻译、显示歌名/歌手、**歌词设置**二级菜单（字号 +/−、歌词提前/延后 0.1 秒按歌单独记忆、当前歌偏移归零、歌词逐字弹跳、竖排歌词与竖排方向）、重新搜索歌词、重置位置等
- **悬停迷你控制条**：解锁状态下鼠标进入歌词窗，底部浮现 ⏮ ⏸ ⏭ 小药丸，走系统 SMTC 控制 Apple Music；锁定时不出现
- **隐藏 Apple Music 到后台**：托盘菜单一键把 Apple Music 主窗口藏起来（任务栏不再占位），音乐继续播放；隐藏后**左键单击托盘「词」图标**即可自动恢复，把 Apple Music 提到前台最上方（右键菜单「显示 Apple Music 窗口」也可恢复）；隐藏期间如果用户从任务栏固定图标 / 开始菜单 / 快捷方式重新打开 Apple Music，程序检测到激活用的临时 AppleMusic 进程后会自动恢复旧窗口并取消隐藏状态
- **开机自启**：托盘菜单勾选即可（写入 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`，无需管理员权限）
- 单实例运行；`--snapshot` 截图自测；`--diag` 诊断自检

---

## 下载与使用

1. 到本仓库 **Releases** 页面下载 `AppleMusicDesktopLyrics-R1.1.11.exe`（单文件，约 60 MB，免安装，不需要 Python；与本地构建的 `dist\AppleMusic桌面歌词R1.1.11.exe` 完全相同）
2. 把 exe 放到**可写目录**（桌面、D 盘任意文件夹等；不要放 `Program Files`，否则设置和歌词缓存无法保存）
3. 打开**微软商店版 Apple Music** 并登录，播放歌曲
4. 双击 exe，托盘出现红色「词」图标，歌词窗出现在屏幕下方居中

### 环境要求

- Windows 10 / 11 64 位
- 已安装并登录 **Microsoft Store 版 Apple Music**（AUMID：`AppleInc.AppleMusicWin_nzyj5cx40ttqa!App`）
- 能联网（首次播放某首歌时在线抓取歌词，之后走本地缓存）

### 首次运行提示

- 程序未做代码签名，Windows SmartScreen 可能显示「Windows 已保护你的电脑」→ 点「更多信息 → 仍要运行」
- 本程序会向 Apple Music 的播放引擎进程写入一小段**只读时钟 hook**，部分杀毒软件可能因此误报/拦截；可将其加入信任。被拦截时程序会自动退回 SMTC 兼容模式，仍可正常显示歌词（精度略低）
- 运行数据（`settings.json`、`app.log`、`lyrics/` 缓存）生成在 exe 同级的 `data` 目录
- 单文件 exe 启动时会在系统临时目录解包；正常退出自动删除。程序启动时会自动清理**本应用**历史崩溃残留的解包目录（只删带本应用标记的 `_MEI*`，不动其它程序、不动正在使用的目录），避免堆满 C 盘

### 使用速查

| 操作 | 效果 |
| --- | --- |
| 左键按住拖动 | 移动歌词窗，位置自动记住 |
| 双击歌词 | 锁定 / 解锁（锁定后鼠标穿透，点击落到下层窗口） |
| 右键歌词 / 托盘「词」图标 | 打开菜单 |
| 左键单击托盘「词」图标 | 若 Apple Music 已隐藏到后台，自动恢复到前台最上方；隐藏期间若从任务栏/开始菜单/快捷方式重新打开 Apple Music，也会自动恢复窗口并取消隐藏状态 |
| Ctrl + 滚轮 | 字号 +2 / −2 |
| 解锁下鼠标悬停歌词窗 | 底部出现上一首 / 播放暂停 / 下一首 控制条 |

---

## 工作原理（简述）

1. **歌曲信息**：Windows SMTC（`GlobalSystemMediaTransportControlsSessionManager`）读取 Apple Music 的歌名、歌手、专辑、时长、播放状态；临近结尾时通过 Windows UI Automation 读取 Apple Music 队列面板首项，取下一首歌的歌名和歌手（若 Apple Music 被隐藏到后台，会临时以最小化不激活状态读取并在完成后立刻重新隐藏；读完恢复队列面板原开合状态）。
2. **播放时钟**：Windows 版 Apple Music 的音频播放引擎在 `AMPLibraryAgent.exe` 进程里（`CoreMedia.dll`，Apple CoreMedia 移植）。程序在 `CMTimebaseGetTime` 入口做 inline hook：跳板保留原指令，调用原函数后把返回的 `CMTime`（`value/timescale`，timescale = 1e9）和 `QueryPerformanceCounter` 时间戳写进目标进程一小块共享内存；本程序每 20ms `ReadProcessMemory` 读取（用 seq 做防撕裂校验），用 `位置 + (当前 QPC − 样本 QPC)` 外推。暂停由 SMTC 状态判定并冻结在最后样本；切歌/拖动直接跟随样本；退出时恢复原入口字节并释放共享块；异常退出遗留的 hook 会被识别并复用。
3. **歌词**：先只读扫描 `AppleMusic.exe` 私有内存里已加载的官方 TTML（按歌曲时长与歌词文本相似度核对是当前歌），取不到时用 iTunes 搜索定位 Apple Music 曲目 ID 从 AMLL TTML 词库获取镜像；再回退 QQ 音乐接口取 QRC（纯 Python 解密得到逐字时间轴），再依序回退 QQ LRC / LRCLIB / 网易云；`zhconv` 繁转简；缓存到本地。
4. **渲染**：PySide6 无边框透明置顶窗口，按字级时间戳从左到右平滑扫光（长音/转音按真实时长）；时间重叠时最多同屏显示两行（合唱/和声）；监听屏幕几何/DPI 变化并带绘制看门狗；分层窗口空白像素不接收鼠标事件，所以悬停检测用全局光标坐标轮询。

---

## 兼容性与已知边界

- 只支持**微软商店版 Apple Music**；iTunes、网页版、其他播放器不适用
- 歌词来自第三方公开/非官方接口，接口可能变动或限流；冷门歌/纯音乐可能没有歌词（菜单可「重新搜索歌词」）
- 第三方歌词时间轴与 Apple Music 的音源母带之间可能有固定差异，可用菜单「歌词提前/延后 0.1 秒」按歌微调（每首歌独立记忆）
- 下一首歌名/歌手来自 Apple Music「队列」面板的首项；读取需要短暂操作队列面板并恢复原状态（约 0.3~0.5 秒）。队列为空/当前为最后一首时显示「已是最后一首」；单曲循环等特殊播放模式按 Apple Music 队列实际显示为准
- 独占全屏（Exclusive Fullscreen）游戏可能盖住置顶窗；无边框窗口化 / 窗口化全屏下正常显示
- 内部时钟 hook 属于对第三方进程的只读逆向；Apple Music 大版本更新后若 capstone 动态分析也无法安全处理序言，会自动退回兼容模式（SMTC 估算）
- 歌词版权归原权利人所有，本程序不附带任何歌词数据，仅运行时在线获取并缓存在本地

---

## 从源码运行 / 构建

```bat
python -m pip install -r requirements.txt
python main.py
```

打包（PyInstaller 单文件）：

```bat
build.bat
```

关键参数：`--collect-all winrt --collect-all zhconv --collect-all capstone --collect-all comtypes`（PyWinRT 投影表、zhconv 词典、capstone 本地库、comtypes 的 UIAutomation 包装模块都是数据/二进制文件，漏了打包版会缺功能）；输出 `dist\AppleMusic桌面歌词R1.1.11.exe`。

### 自测

```bat
AppleMusic桌面歌词R1.1.11.exe --diag diag.txt        :: 自检 SMTC / zhconv / qrc_codec / capstone / 内部时钟 / 窗口控制 / UIAutomation / 开机自启
AppleMusic桌面歌词R1.1.11.exe --snapshot out.png --delay 8   :: 运行 8 秒后把歌词窗渲染成 PNG 再退出
```

---

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `main.py` | 入口：托盘图标、菜单、控制器、按歌偏移、`--snapshot` / `--diag` |
| `overlay.py` | 歌词悬浮窗：逐字/整行卡拉 OK 绘制、歌名歌手行、悬停控制条、拖动、穿透、全局光标悬停检测 |
| `amclock.py` | Apple Music 内部播放时钟：定位 `AMPLibraryAgent.exe`、PE 导出解析、inline hook `CoreMedia!CMTimebaseGetTime`、样本读取与 QPC 外推、capstone 动态序言分析、清理恢复 |
| `smtc.py` | SMTC 后台线程（元数据/状态/进度 + 平滑估计）与 `SmtcControl`（上一首/播放暂停/下一首） |
| `amlyrics.py` | 只读扫描 `AppleMusic.exe` 进程内存，提取当前加载的官方 TTML 歌词 |
| `lyrics.py` | 歌词抓取（官方内存 TTML / AMLL TTML / QQ QRC / QQ LRC / LRCLIB / 网易云）、版本匹配、繁转简、缓存 |
| `ttml_codec.py` | Apple Music TTML 解析：逐字时间轴、多演唱人 agent、背景和声 `x-bg` |
| `qrc_codec.py` | QQ 音乐 QRC 解密与逐字解析 |
| `amqueue.py` | 通过 Windows UI Automation 读取 Apple Music 播放队列首项（下一首歌名/歌手）；隐藏状态下临时最小化读取并恢复 |
| `amwindow.py` | 隐藏 / 恢复 Apple Music 全部窗口（主窗口 + 迷你播放程序，`ShowWindow`）；读取队列时的临时最小化显示管理；轻量进程枚举用于检测用户重新打开 Apple Music |
| `audio_volume.py` | 通过 Windows Core Audio 音频会话（`ISimpleAudioVolume`）只读写 Apple Music 应用音量，不影响系统主音量与其他应用 |
| `autostart.py` | 开机自启注册表读写（HKCU Run） |
| `config.py` / `version.py` | 路径、设置读写；版本号 |
| `assets/app.ico`、`tools/make_icon.py` | 图标与图标生成脚本 |
| `build.bat`、`requirements.txt` | 一键打包脚本与依赖列表 |
| `data/`、`dist/`、`build/` | 运行时/构建产物（已 `.gitignore` 忽略） |

---

## 免责声明

- 本项目为非官方开源工具，与 Apple Inc. 无任何关联，未获 Apple 认可或授权。
- 项目通过只读方式读取 Apple Music 播放引擎的时钟并调用 Windows 系统媒体控件，不修改音频、不破解付费内容、不绕过任何版权保护。
- 对 Apple Music 进程进行 inline hook 可能不符合 Apple 软件许可条款；使用本项目产生的一切后果由使用者自行承担，请遵守当地法律法规并支持正版。
- 歌词内容来自第三方接口，版权归原权利人所有。

## 使用须知

-运行时需要联网（歌词库为在线搜索）
-运行时会获取歌单队列，所以任务栏会偶尔弹出Apple Music，若在打开隐藏Apple Music到后台选项后，Apple Music会在歌曲末尾弹出以便获取下一首歌。
-歌词库由 Apple Music原生 --> AMLL（第三方Apple Music歌词库） -->QQ音乐 -->网易云音乐 逐级提供 若歌曲未搜索到歌词 即为歌词库未匹配 
-由于部分歌曲有多个版本 例：live版 所以有些歌曲歌词会检索出错 可以联系作者改动。

## 联系方式:QQ3028125708 Bilibili:https://space.bilibili.com/473899969?spm_id_from=333.1007.0.0 

## License

[MIT](LICENSE)
