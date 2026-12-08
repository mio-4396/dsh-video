# dsh-video

让 DSH 里的 agent 能"看"视频 —— 全部在本机跑，文件不上传、不烧云端额度。

## 它做什么

视频对纯文本模型是黑箱。这个插件把视频拆成四路可读信号，合成一份带时间轴的报告：

| 信号 | 引擎 | 说明 |
|---|---|---|
| 内嵌字幕 | ffmpeg 抽字幕轨 | 视频自带 srt/ass 时最准，直接给出原文与时间 |
| 语音 | faster-whisper（large-v3，CUDA） | 没有字幕时的主要信息源，约 8x 实时 |
| 画面文字 | RapidOCR PP-OCRv6（DirectML/CPU） | 只对"画面真的变了"的帧 OCR，读 PPT、代码、弹窗、报错、硬字幕 |
| 关键帧 | ffmpeg | 按时间存图，需要真"看"一眼时交给视觉模型或人 |

## 工具

```
video_watch   主工具：跑完整链路，返回 markdown 报告 + 关键帧路径
video_probe   只读文件头：时长/分辨率/编码/有无音轨/有无字幕轨，秒回
video_frame   抽指定秒的帧成图片，返回路径
```

`video_watch` 参数：

- `path` 视频绝对路径
- `start` / `duration` 只看某一段（长视频必用，命中的片段会缓存）
- `every` 抽帧间隔秒数（默认 2；PPT 类 3–5，操作演示 1）
- `hint` 术语提示，逗号分隔，显著改善 Whisper 对专有名词的识别
- `skipAsr` / `skipOcr` 只取一路信号
- `maxChars` 返回给模型的报告上限（完整报告始终落盘）

## 报告长什么样

```markdown
# 视频报告：xxx.mp4
| 时长 | 00:35:54 | 画面 | hevc 1280x720 @ 25/1 | 内嵌字幕 | 无 |

## 内嵌字幕（若有）
**[00:00:07]** 这是字幕原文

## 语音转写
**[00:05:00]** 在软件的工具栏当中，同样包括软件的新建、打开、保存等…

## 画面文字（OCR，26 个变化帧）
**固定界面元素**（反复出现，已从时间轴剔除）：授权用户 / 放大倍数 / …
### 时间轴
- **[00:05:50]** 画面：新建路段 / 路段ID / 车道宽度 / 最大通行能力1600 veh/h/ln　底部：线段长度 219.671m

## 关键帧（时间 → 文件）
- 00:05:00  `…/keyframes/t0300.0.jpg`
```

高频重复文本（标题栏、状态栏）自动归入"固定界面元素"，纯数字/坐标被过滤，相邻帧相同内容合并成时间区间。

## 缓存与磁盘占用

分析产物全部落在**插件目录下的 `cache/`**，不写系统盘：

```
<插件目录>/cache/
  <视频指纹>/<参数指纹>/report.md   完整报告
                       /data.json   结构化结果
                       /keyframes/  关键帧 jpg
  urls/<链接指纹>/                  从网络下载的视频本体（分析完即删）
  frames/<视频指纹>/                 video_frame 抽出的单帧
```

**下载策略**：从链接看的视频**保留复用**，同一个链接再看直接秒开、不重下。`cache/urls/` 有总量上限，**默认 2048 MB，超了就按「最久未用」淘汰**（复用过的视频会刷新时间戳，排在淘汰队列末尾）。实测：上限设 30 MB 时，先下 p4（26.8 MB）保留，再下 p5（27.3 MB）触发淘汰，p4 被清掉、只剩 p5。

换上限：

```
DSHVID_CACHE_MAX_MB=8192     # 环境变量，0 = 不限
--max-mb 512                 # 或者单次调用时指定
```

想换缓存位置就设 `DSHVID_CACHE`（Node 与 Python 两侧都认），例如：

```
DSHVID_CACHE=E:\video-cache
```

抽帧用的临时目录也建在 `cache/` 下，分析结束即删。不需要任何旧结果时直接删 `cache/`。

## 安装

### 1. 装插件

DSH → 设置 → 插件 → 添加插件，选这个目录；或者交给 agent：

```
plugin_manager(install_bundle, target: <这个目录>)
```

装完后 `video_probe` / `video_watch` / `video_frame` 出现在工具列表里。

### 2. 装 Python 侧依赖

插件外壳是 Node，重活在 Python 里。需要 Python 3.10+：

```
pip install rapidocr onnxruntime-directml faster-whisper yt-dlp
```

| 包 | 作用 | 缺了会怎样 |
|---|---|---|
| `rapidocr` | 画面文字 OCR | 报告里没有「画面文字」段 |
| `onnxruntime-directml` | 让 OCR 走 GPU（Windows） | 退回 CPU，每帧慢约 4 倍 |
| `faster-whisper` | 语音转写 | 只剩字幕与 OCR，听不到人说话 |
| `yt-dlp` | 下载网络视频 | 只能看本地文件 |

ffmpeg 由 npm 依赖 `ffmpeg-static` 提供；该包被沙箱拦掉安装脚本时，手动跑 `node node_modules/ffmpeg-static/install.js`，或装一个系统 ffmpeg（会从 PATH 找）。

### 3. 下 Whisper 模型

约 2.9 GB：

```
HF_ENDPOINT=https://hf-mirror.com python -c "from huggingface_hub import snapshot_download as d; d('Systran/faster-whisper-large-v3', local_dir='models/faster-whisper-large-v3')"
```

模型目录查找顺序（也可用 `DSHVID_MODELS` 直接指定）：

1. `$DSHVID_MODELS`
2. `<插件目录>/models`
3. `<插件目录>/../video-models`
4. `~/.dsh/dsh-video/models`

找不到任何模型时，把 `small` 交给 faster-whisper 让它自己去下（74 MB，质量差一些，能用）。

### 4. 验证

```
python scripts/video_engine.py probe <任意视频>
```

打印出时长与分辨率就成了。

### 环境变量

| 变量 | 作用 |
|---|---|
| `DSHVID_PYTHON` | Python 解释器路径 |
| `DSHVID_MODELS` | Whisper 模型目录 |
| `DSHVID_CACHE` | 缓存根目录（默认插件目录下 `cache/`） |
| `DSHVID_CACHE_MAX_MB` | 下载视频缓存上限，默认 2048 |
| `DSHVID_FFMPEG` / `DSHVID_FFPROBE` | 显式指定二进制 |

没有 GPU 时自动退回 CPU（Whisper 约 1.5x 实时、OCR 每帧 2–4 秒），能跑但慢。

## 局限

- OCR 只读可见文字。画面里的形状、动作、图表走势读不出来 —— 需要视觉模型配合 `video_frame`。
- 语音与画面文字是两路独立信号，只对齐到秒级，不做逐字对齐。
- 加密 / DRM、m3u8 直播流不支持。
- 首次分析长视频需要几分钟（36 分钟 720p 约 6–10 分钟），同片段重复调用命中缓存。

## 目录

```
index.js              插件主体（3 个工具）
cordis.patch.yml      bundle 补丁
scripts/video_engine.py   本地引擎（probe / asr / ocr / frames / watch）
docs/DETAIL.md        DSH 插件详情页
locale/{zh,en}.json   显示元数据
```
