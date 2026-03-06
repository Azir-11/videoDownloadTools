书签视频下载器
================

## 概述

本工具会解析 Chrome 书签导出的 HTML 文件，提取包含视频的链接并并行下载用户勾选的内容。通过 curses 提供的复选框界面选择目标，再通过小型 TUI 追踪每条下载进度；除非使用 `--force`，否则已下载文件会自动跳过。

## 特色

- 以 `ffmpeg` 为核心，优先支持 `m3u8` 播放列表及其加密片段，普通 `mp4` 等资源也可不借助外部工具直接下载。
- 同一页面内的多个视频会依照顺序分别保存（如 `title.mp4`、`title-2.mp4`）；无需手动拆分，可自动处理多路片段。

## 前置要求

- Python 3.10 或更高（脚本依赖现代的类型提示、`queue` 与 `concurrent.futures` 等标准库模块）。
- 可在 `PATH` 中访问的 `ffmpeg`（含 `ffprobe`），以支持 `m3u8` 流和直接 `mp4` 下载。

## 快速启动

1. 将 Chrome 书签导出（通常在 `chrome://bookmarks/` 找到导出选项）并保存为 `video-url.html`，或通过 `-i` 指定其他路径。
2. 确保输出目录存在，例如 `mkdir -p downloads`。
3. 使用下列命令启动下载（可根据需要调整参数）：

```
python3 -B download_single_video.py -i video-url.html -o downloads -t 9
```

## 命令行参数

- `-i, --input`：书签 HTML 文件路径，默认为 `video-url.html`。
- `-o, --output-dir`：视频保存目录，默认为 `downloads`。
- `-t, --threads`：并发下载线程数，范围 1~9，默认 9。
- `--force`：即使已存在目标文件也强制重新下载。
- `--no-tui`：禁用 curses 进度界面，适合脚本或 CI 场景。
- `--keep-error-log`：保留并追加 `error.log`，而不在每次启动时清空。

## 工作流程

1. 解析书签中所有 `http`/`https` 链接，去重后作为候选项。
2. 检查 `output-dir` 中是否已有对应文件（`title.mp4` 或 `title-N.mp4`），若存在则跳过，除非使用 `--force`。
3. 如果终端支持，显示 curses 复选框菜单，第一项为“下载全部”，之后按需勾选。
4. 读取页面 HTML，查找 `<video>`、`<source>`、内联 JS 或嵌套 iframe 中的 `m3u8`/`mp4` 链接。
5. `m3u8` 链接交给 `ffmpeg`，直接文件通过 `urllib.request` 下载。

## 进度与错误记录

- TUI 会为每个工作线程保留一行，展示进度条、百分比和当前状态，并在顶部汇总已完成与失败数量。
- 下载失败时会写入 `error.log`，每条 URL 只记录一次。若想保留历史记录，请配合 `--keep-error-log` 运行。

## 小贴士

- 批量自动化时可组合 `--no-tui --force`，运行后再 `tail -n +1 downloads/*.mp4` 检查输出。
- 若遭遇频繁失败或网络限流，可适当降低 `-t`，否则推荐保持默认 9 以提高吞吐。
