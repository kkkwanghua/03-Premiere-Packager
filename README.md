# 03-Premiere Packager

Adobe Premiere Pro 工程序列素材打包工具（macOS），当前版本 **v2.1.0**。

纯 Python 标准库流式解析 `.prproj` 工程（零 Node.js、零 `tkinterdnd2` 依赖），提取指定序列实际使用到的素材清单（支持递归嵌套序列），筛选确认后安全复制到目标目录；界面与 `04-Video Remux` / `06-PRRelink` 统一采用 macOS 原生 `aqua` 主题并支持原生文件/文件夹拖放。

## 主要功能

- **纯 Python 流式 `.prproj` 解析**：使用 `gzip` + `xml.etree.ElementTree.iterparse`（512KB 缓冲 + 目标标签过滤），不硬编码 PR XML 版本号，正确解码含 `&`/`'`/`"` 的路径，兼容明文 XML 与 UTF-8 BOM；遇到纯音频序列、字幕轨、MOGRT/合成素材与循环嵌套均安全处理不崩溃，损坏的 gzip 直接报错提示。
- **高速并发素材扫描（针对 NAS/SMB 优化）**：
  - 工程对象按 `(路径, mtime, 大小)` 缓存，选完序列再点「生成素材清单」或切换序列无需重复解压 XML；
  - 自动快判未挂载的 macOS `/Volumes/<卷名>` 离线卷；
  - 按父目录分组结合 `os.scandir()` 批量探测（含 Unicode NFC/NFD 归一化兼容 macOS/SMB 中文文件名）、单文件目录改用单次 `os.stat()`，并以 16 线程并发扫描，大幅缩短素材检查耗时。
- **macOS 原生拖放与原生界面**：移除 `tkinterdnd2` 二进制依赖，改用纯标准库 `drop_target.py`（`ctypes` + AppKit），支持将 `.prproj` 拖入工程栏、将文件夹拖入目标栏，兼容 Tk 8.6 / Tk 9.0 及 Intel / Apple Silicon。
- **清晰清单筛选与即时反馈**：
  - 支持「全选 / 全不选 / 反选」、点击勾选、空格切换、点击表头排序；
  - 支持多组「排除关键字」标签，并与「隐藏离线素材」开关独立解耦；
  - 点击「生成素材清单」立即在按钮、光标、表格与底部进度条呈现扫描进度；打包时实时显示拷贝进度、速度（MB/s）与剩余时间（ETA）；日志/报告面板默认收起，可随时点击「显示日志」展开查看。
- **数据安全保障**：
  - 采用临时文件（`.packager-partial`）原子替换写入，复制失败、取消或关闭窗口时**严禁删除原本存在的目标文件**并自动清理临时文件；
  - 扁平模式拷贝前自动检测同名素材冲突（含大小写不敏感冲突），弹窗提供「自动重命名去重（加父目录前缀/序号）」或「改用保留原目录结构」；
  - 保留目录结构时规范化 Windows 盘符 / UNC / 扩展长路径并阻断 `..` 路径穿越；增加源=目标同文件保护；
  - 后台并发执行素材盘读权限预检与目标磁盘剩余空间检查，不卡死主界面；单文件错误与目录型素材包隔离上报，存在任意失败均明确告警并列出原因摘要。
- **清晰输出结构**：自动创建 `Media/`（素材文件）、`Project/`（原样原子复制的 `.prproj` 工程副本，不改写工程内路径）及 `media_copy_report.json`（完整打包报告）。
- **完全离线运行**：内置 Python 运行时与 Tcl/Tk（构建 `.app` 时打包），无需安装 Node.js 或任何第三方依赖。

## 目录结构

```text
03-Premiere-Project-Packager/
├── README.md
├── .gitignore
├── main.py                           # 程序入口
├── version.py                        # 版本号定义
├── prproj_gui.py                     # 图形界面主程序（macOS 原生 aqua 主题）
├── prproj_core.py                    # .prproj 流式解析与安全拷贝核心（无 UI 依赖）
├── drop_target.py                    # macOS 原生拖放（ctypes + AppKit）
├── PRProjTool.command                # 源码方式启动脚本（自动跳过系统 Tk 8.5）
├── build_app.sh                      # 一键构建自包含 .app 脚本
├── assets/
│   ├── PremiereProjectPackager.icns  # 应用图标
│   └── PremiereProjectPackager-1024.png
├── scripts/
│   ├── build_standalone.py           # 纯标准库独立 .app 构建脚本（x86_64 / arm64）
│   └── generate_icon_assets.py       # .icns 图标生成器
├── tests/
│   └── test_prproj_core.py           # 单元测试（纯标准库 unittest）
└── dist/                             # 构建产物（Premiere Packager-v*.app/.zip），未纳入版本库
```

## 使用

### 使用已构建 .app

构建产物 `Premiere Packager-v2.1.0.app` 与压缩包未提交到版本库，可在本地用 `./build_app.sh` 重建，或从发布包获取。首次打开如遇 macOS 隔离提示，右键选择「打开」即可。

### 源码方式

1. 双击 `PRProjTool.command`（自动查找带 `Tk >= 8.6` 的 Python 3.9+，避开 macOS 系统自带 Tk 8.5 闪退），或直接运行：
   ```bash
   python3 main.py
   ```
2. 选择或拖入 `.prproj` 工程文件，等待自动读取序列列表。
3. 选择目标序列并点击「生成素材清单」，按需配置排除关键字、勾选素材或选择保留原目录结构。
4. 选择或拖入目标文件夹，点击「开始打包」，完成后可点击「打开输出目录」查看 `Media/`、`Project/` 与 `media_copy_report.json`。

## 构建 .app

使用纯标准库 `scripts/build_standalone.py`（或封装脚本 `./build_app.sh`）构建 x86_64 / arm64 自包含 `.app`（无需 PyInstaller / Node.js，内置原生 Mach-O C 启动器、`.pyc` 字节码打包、外置/网络卷权限声明与 ad-hoc 签名）：

```bash
# 方式一：自动探测本机 Tk >= 8.6 的 Python 并构建
./build_app.sh

# 方式二：显式指定 Python 根目录与架构
python3 scripts/build_standalone.py \
  --python /path/to/python3.13 \
  --arch x86_64
```

生成的 App 位于 `dist/Premiere Packager-v2.1.0.app`。

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 版本记录

- **v2.1.0**：
  - **架构重构**：移除 Node.js（`prproj_tool_core.js`）与 `tkinterdnd2`（72 个跨平台二进制），全面改用纯 Python 流式 `.prproj` 解析核心（`prproj_core.py`）与纯标准库 macOS 原生拖放（`drop_target.py`），新增纯标准库独立打包脚本 `scripts/build_standalone.py`（包体瘦身至 ~39MB / zip ~16MB），应用更名为 **Premiere Packager**。
  - **数据安全（P0/P1）**：修复拷贝失败异常分支误删原有目标文件的严重缺陷；新增扁平模式同名素材冲突（含大小写不敏感）检测与自动去重/保留目录结构引导弹窗；补齐保留目录结构下的 Windows 盘符/UNC/`..` 路径清洗与源=目标同文件保护；将 `os.makedirs` 移入单文件异常处理并隔离目录型素材包错误；新增后台并发权限预检与目标磁盘剩余空间检查；修复非权限失败被吞导致假成功的问题；补齐主线程状态快照、运行期控件锁定与关闭窗口临时文件清理。
  - **性能与交互升级**：重写界面对齐 `04-Video Remux` / `06-PRRelink` 的 macOS 原生 `aqua` 风格，日志区默认收起可按需展开；新增 16 线程目录级 `os.scandir()` 并发扫描、未挂载卷快判、NFC/NFD 归一化与已解析工程缓存；新增点击扫描即时视觉/实时进度反馈、表头排序、全选/全不选/反选、独立「隐藏离线素材」开关、文件大小/状态列、拷贝速度/ETA 与「打开输出目录」。
  - **测试覆盖**：新增 `tests/test_prproj_core.py` 14 项 `unittest` 自动化测试。
- **v1.1.2**：支持打包时同步复制 `.prproj` 工程副本到 `Project/` 目录。
- **v1.1.1**：初始版本，支持 `.prproj` 序列读取、素材清单筛选与复制打包。
