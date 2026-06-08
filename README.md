# Premiere Project Packager

Premiere Project Packager 是一个用于 Adobe Premiere Pro 工程的序列素材打包工具。它会读取 `.prproj` 工程中的序列，生成指定序列实际使用素材的清单，并将勾选的在线素材复制到目标打包目录。

## 主要功能

- 选择 `.prproj` 工程后自动读取序列列表。
- 针对指定序列生成素材清单。
- 默认递归包含嵌套序列底层素材，也可以关闭。
- 支持按自定义关键字筛除素材路径。
- 显示素材条数、总大小、离线素材数量和复制进度。
- 打包逻辑为复制，不会移动或删除原工程、原素材。
- 目标目录已有同名文件时，默认跳过；勾选“覆盖已有文件”后才会覆盖。
- 打包输出会分开存放：`Media/` 保存素材，`Project/` 保存原 `.prproj` 工程副本，`media_copy_report.json` 保存报告。
- macOS App 内置 Node 运行时，并声明外置盘/网络盘访问用途。

## 运行方式

开发环境直接运行：

```bash
python3 main.py
```

macOS 打包：

```bash
./build_app.sh
```

生成的 App 位于 `dist/` 目录，名称格式为 `Premiere Project Packager-v版本号.app`。

## 使用流程

1. 选择或拖入 Premiere 工程文件。
2. 等待工具自动读取序列列表。
3. 选择一个序列并生成素材清单。
4. 根据需要添加筛选关键字，确认保留的素材数量和总大小。
5. 选择目标文件夹并开始打包。
6. 打包完成后，在目标文件夹中查看 `Media/`、`Project/` 和 `media_copy_report.json`。

## 版本

当前版本：`1.1.2`
