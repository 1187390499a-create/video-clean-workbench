# 视频清理台

Windows 上的本地视频扫描与清理工具。支持 MP4、MOV、M4V。浏览器负责显示操作界面，视频由本机的 FFmpeg 读取和处理。

## 公网网页版

[打开视频清理台网页版](https://1187390499a-create.github.io/video-clean-workbench/)。手机和电脑可通过各自的网络访问。网页版使用 WebAssembly 在当前浏览器执行扫描、预览、重封装、等长补丁和区域水印处理。视频和成品都留在当前设备。

首次处理时会从 jsDelivr 加载固定版本的 FFmpeg、Pyodide 运行时。每个视频上限为 128 MB，队列依次处理。画面和音频只抽检开头 8 秒，桌面版的 Tesseract OCR 在网页上不可用。关闭页面前请下载成品。

运行 `npm ci` 和 `npm run build:web` 可生成 `dist` 静态目录。GitHub Pages 从 `gh-pages` 分支的根目录发布构建结果。

## 启动

双击 `start.cmd`，或在项目目录执行：

```powershell
python main.py gui
```

本机需要 Python 3.10 或更高版本、Tk，以及 PATH 上的 FFmpeg 8 和 ffprobe。画面处理和压缩使用 `libx264`，二维码检测使用 `quirc` 滤镜。安装 Tesseract 和 `eng` 或 `chi_sim` 语言包后，深度扫描也会运行文字 OCR。项目无需安装 Python 第三方包。

## 手机浏览器

1. 让电脑和手机连接同一个可信 Wi-Fi。
2. 在电脑上双击 `start-phone.cmd`，打开电脑端页面并点「手机连接」。用手机相机扫码，或把弹窗里的完整链接复制到手机浏览器。
3. 在手机上选择视频，上传结束后可扫描或触屏框选。导出完成后点「下载成品到手机」。

手机模式使用局域网，保持电脑端运行。上传的临时源文件在正常关停后清理，成品保存在电脑的导出目录。每个上传文件上限为 8 GB。连接二维码依赖 FFmpeg 的 `qrencodesrc`，弹窗也提供可复制的连接链接。

电脑端命令为 `python main.py gui --lan --port 8765`。如果电脑的多个网络接口导致链接选错，可以加 `--lan-address` 指定电脑 Wi-Fi 的 IP 地址。手机无法连接时，检查 Wi-Fi 是否隔离设备，以及 Windows 防火墙是否允许可信网络访问 TCP 8765。

## 操作

1. 添加视频或文件夹。程序会自动做只读快扫。点「深度扫描」或「批量扫描」可进一步检查样本索引、H.264/H.265 SEI、夹带文件及画面和音频。任务进入异步队列，并发上限按 CPU 与可用内存计算，内存吃紧时会延后新增任务。
2. 选择处理方式。
   - **Tier A 等长补丁**将可定位的 UTF-8 容器标签、夹带区域中的明文 VID、SEI 中的明文 VID 和已识别编码器文本等长替换。保留原文件长度和轨道，比较处理前后的解码哈希，验证像素与音频样本保持一致。
   - **Tier B 重封装清理（默认）**重建容器，默认只保留音视频流，并定点清理可识别的明文 VID 和编码器字段。复制音视频码流，保留 HDR 关键数据和其他 SEI。可勾销「随导出移除字幕、封面、数据轨和章节」来保留附加内容。
   - **Tier C 清理并去除可见水印**显式启用。可在预览中手动框选，也可使用经核对的固定图案、OCR 或 QR 候选。区域可使用边缘插值、模糊或黑色遮盖，并在导出前预览。每个视频可选多个区域，区域在整段视频的同一位置生效。
   - **压缩视频**按 CRF 重编码。成品体积达到或超过源文件时，工具会提示调整 CRF。
3. 导出默认写入项目内的 `output`，也可更改目录。导出从临时文件开始，先检查轨道和章节，再完整解码成品的音视频轨。通过验证后才发布文件。遇到同名文件时自动追加序号。

## 命令行

```powershell
python main.py scan "D:\视频\样片.mp4" --deep
python main.py patch "D:\视频\样片.mp4" -o "D:\成品"
python main.py clean "D:\视频" -o "D:\成品" --jobs 2
python main.py repair "D:\视频\样片.mp4" --wm blur --wm-region 40,24,120,42
python main.py slim "D:\视频\样片.mp4" --crf 26
```

`--wm-region` 可重复传入，使用旋转校正后的画面像素坐标 `x,y,宽,高`。`--keep-aux` 用于重封装时保留附加轨道和章节。`--export-to-source` 将成品写入每个源视频旁边的 `repaired` 子目录。

## 已实现的扫描范围

| 范围 | 报告内容 |
| --- | --- |
| 平台标记 | `vid`、`videoId`、`awemeId`、`noteId` 等可识别字段，编码器标签，已定位字段的字节偏移 |
| H.264 / H.265 | MP4 样本和 HEVC 配置中的未注册 SEI、UUID、视频样本尺寸对比。可识别 `Xiaohongshu HEVC`，并移除已识别的普通标记消息 |
| 容器与轨道 | moov 位置和大小，mdat 中样本表未引用的区间，尾部与填充数据，字幕、数据、Timecode、Hint 和封面轨，零时长样本和 edit list |
| 嵌入文件 | 在夹带区间抽查 ZIP、PDF、PNG、JPEG 和 PEM 私钥结构。经结构复核后仅报告类型和偏移 |
| 画面 | 固定图案候选、短暂插帧、QR 码，以及可用时的 OCR 文字区域 |
| 音频 | 最多三条音轨首声道的持续窄带单音和超声载波候选 |
| 凭证与加密 | C2PA/JUMBF 和常见 DRM/加密容器标记，只读报告 |

普通非分片 MP4 通过样本表建立 mdat 覆盖区间。分片、异常样本索引和超预算的数据会在报告里标明。夹带内容有扫描字节预算。视觉和频谱最多抽查三段，每段最多八秒，用于定位可疑痕迹。

可清理范围以报告里的可定位明文为准。未知或二进制 SEI 载荷、未知的像素域隐水印及音频载波不会被自动擦除。固定图案和窄带信号也经常来自素材本身。检测到凭证或加密标记时只提供扫描。HDR 支持等长补丁和重封装。

样本归属检查依据 [Apple 的样本到块表](https://developer.apple.com/documentation/quicktime-file-format/sample-to-chunk_atom) 和 [块偏移表](https://developer.apple.com/documentation/quicktime-file-format/chunk_offset_atom)。QR 扫描读取 [FFmpeg quirc 滤镜提供的角点](https://ffmpeg.org/doxygen/trunk/vf__quirc_8c_source.html)。

## 对参考项目的检查

本项目为独立实现，参考了 [video_scan_clean 的公开功能说明](https://github.com/KitStarLee/video_scan_clean)。参考项目的 [许可证](https://github.com/KitStarLee/video_scan_clean/blob/main/LICENSE.md) 仅允许个人学习、研究和非商业性交流。

- 参考项目的验证逻辑要求成品的编解码器与源文件相同，画面重编码时这可能误报。本实现按处理模式验证，HEVC 转 H.264 的预期变化可通过验证。 [参考验证代码](https://github.com/KitStarLee/video_scan_clean/blob/2eafc01/mp4tool/repair.py#L610)
- 参考项目默认移除 SDR 视频里的全部 SEI，可能一起移除其他随码流传递的信息。本实现仅修改已匹配的普通明文字节。 [参考默认行为](https://github.com/KitStarLee/video_scan_clean#快速开始)
- MOV/MP4 里的章节可能伴随一条容器生成的文本轨。直接映射该轨并重建章节可能重复生成轨道。这里依据容器的章节引用识别对应轨道，单独验证输出章节的标题和时间。
