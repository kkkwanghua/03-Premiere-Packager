# Premiere Packager

Premiere Packager 是一个用于 Adobe Premiere Pro 工程的序列素材打包工具（**纯 Python 标准库实现，零 Node.js / 零 `tkinterdnd2` 依赖**）。它会流式读取 `.prproj` 工程中的序列，生成指定序列实际使用素材的清单，并将勾选的在线素材安全复制到目标打包目录。

## 主要功能

- **纯 Python 流式 `.prproj` 解析**：无需 Node.js，不硬编码 PR XML 版本号，正确解码含 `&`/`'`/`"` 的路径，兼容纯音频序列、字幕轨、MOGRT 与合成素材。
- **macOS 原生拖放**：移除 `tkinterdnd2` 二进制依赖，改用纯标准库 `drop_target.py`（`ctypes` + AppKit），兼容 Tk 8.6 / Tk 9.0 及 Intel / Apple Silicon。
- **数据安全保障**：
  - 临时文件（`.packager-partial`）原子替换写入，复制失败或取消时**绝不删除原有目标文件**；
  - 扁平模式自动检测同名素材冲突（含大小写不敏感冲突），弹窗引导自动重命名去重或切换保留原目录结构；
  - 保留目录结构时规范化 Windows 盘符 / UNC 路径并阻止 `..` 路径穿越，且禁止源=目标同文件覆盖；
  - 后台异步执行素材盘权限预检与目标磁盘剩余空间检查，不卡死界面；
  - 任意单文件失败均清晰汇总原因并告警，避免假成功提示。
- **清晰清单与体验**：支持排除关键字（与「隐藏离线素材」解耦）、全选/全不选/反选、文件大小与状态列、实时速度（MB/s）与剩余时间（ETA）、「打开目录」按钮。
- **输出结构**：`Media/` 保存素材，`Project/` 保存原样 `.prproj` 工程副本（不修改工程内路径），`media_copy_report.json` 保存详细报告。

## 运行方式

开发环境直接运行（需要 Tk >= 8.6 的 Python 3.9+）：

```bash
python3 main.py
```

或双击 `PRProjTool.command`。

运行自动化测试：

```bash
python3 -m unittest discover -s tests -v
```

macOS 打包：

```bash
./build_app.sh
```

生成的 App 位于 `dist/` 目录，名称格式为 `Premiere Packager-v版本号.app`。

## 版本

当前版本：`2.1.0`
