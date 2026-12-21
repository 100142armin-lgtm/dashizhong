# Clock/Alarm（大钟表桌面工具箱）

轻量、高颜值的 Windows 桌面悬浮时钟与效率工具箱，数据仅存本地，开箱即用。

- **下载最新版**：[GitHub Releases](https://github.com/100142armin-lgtm/dashizhong/releases/latest)
  - 推荐下载 **`Clock-Alarm-x.x.x-windows-setup.exe`**（标准安装版，支持后续应用内一键更新）
  - 或下载 **`Clock-Alarm-x.x.x-windows-portable.zip`**（免安装绿色便携版）
- **更新记录**：[更新日志 (CHANGELOG.md)](CHANGELOG.md)

## 核心功能

- **悬浮大钟表 & 闹钟**：大号数字时钟、世界时钟、倒计时；支持独立背景透明度（`0%~100%`）、始终置顶开关与贴边自动隐藏。
- **灵动书签（Blink）**：本地 AES-256-GCM 加密书签库，支持 16 位急救码无损重置、谷歌表格/剪贴板批量导入、智能跟随当前浏览器打开。
- **双引擎视频播放器**：支持内置 **`🔍 搜全网`** 直接搜索 YouTube 视频（含高清缩略图卡片）、官方 API 秒播（免风控）与 `yt-dlp` 本地流双模式切换，支持播放列表、收藏与本地音视频。
- **高清屏幕录像**：支持 GPU 硬件加速低 CPU 录制、音画同步，以及蓝牙耳机/扬声器等全设备 WASAPI 系统声音自动采集。
- **区域截图与标注**：极速抓屏、画笔/箭头/马赛克/文字标注、桌面贴图与 Google Drive 一键分享。
- **日常效率工具**：待办事项、桌面便签、安全电脑清理、应用内自动检测与一键更新。

## 常用快捷键

| 快捷键 | 功能 |
| :--- | :--- |
| `Ctrl + Alt + T` | 呼出大钟表面板 |
| `Ctrl + Alt + B` | 打开 / 收起灵动书签 |
| `Ctrl + Alt + A` | 区域截图与标注 |
| `Ctrl + Alt + R` | 打开屏幕录像 |
| `Ctrl + Alt + V` | 打开视频播放器 |
| `Alt + 鼠标滚轮` | 在大钟表上实时调节背景透明度 |

> 面板任意位置**右键**或将鼠标移至左上角 `▾` 均可打开完整菜单，所有快捷键均可在「设置」中自定义。

## 从源码运行

```bat
pip install -r requirements.txt
python main.py
```

## License

MIT
