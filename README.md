# 声落成字 WhisperStudio

Windows 本地语音转写桌面应用。转写引擎用 whisper.cpp（Vulkan 加速，可回退 CPU），界面用 pywebview + WebView2，后端 FastAPI。支持批量转写、字幕时间轴对齐、转写文本快速精校。

仓库收录全部源码与转写引擎二进制，模型权重和 ffmpeg 按下文自行获取。

## 怎么开始

只想用，不看源码：到 Releases 页下载 `Shengluo_Setup_<版本>.exe`，双击安装。安装包内已含 `bin/`、`ggml-base.bin`、VAD 模型和 ffmpeg，装完即可转写，不需要再做下面的依赖准备。

想改代码或自行部署：按第一到五节补齐依赖，用 `start-whisper.bat` 启动。

下文默认面向自行部署。界面设计规范与结构说明见 `docs/DESIGN.md`、`docs/UI_BLUEPRINT.md`。

---

## 一、仓库内容范围

下表列出各部分是否随仓库提供。被排除的内容需要在克隆后自行获取，否则无法启动：

| 目录 | 内容 | 是否必须 |
| --- | --- | --- |
| `models/` | 模型权重 | 需下载 base，VAD 模型已随仓库提供 |
| `bin/` | whisper.cpp 编译产物 | 已随仓库提供，无需处理 |
| `third_party/ffmpeg/bin/` | ffmpeg.exe、ffprobe.exe，各约 97 MB | 必须 |
| `runtimes/` | 运行期下载的引擎，目录留空即可 | 不需要 |
| `dist/`、`whisperdone/`、`web/` | 构建产物、打包副本树、虚拟环境 | 不需要 |
| `data/`、`logs/` | 运行数据与日志 | 不需要 |
| `config/llm.json` | 个人 API Key | 不需要 |

仓库当前约 69 MB，其中 `bin/` 占 61.4 MB。默认转写模型 `ggml-base.bin` 不在仓库内，按 3.2 下载。

---

## 二、引擎与音频工具

### 2.1 `bin/` 引擎二进制（已随仓库提供）

`bin/` 已纳入版本控制，克隆后即可使用，不需要自行编译。共 19 个文件、61.4 MB，最大的是 `ggml-vulkan.dll` 的 55.3 MB。

| 文件 | 体积 | 作用 |
| --- | --- | --- |
| `whisper-server.exe` | 0.69 MB | 转写引擎主进程 |
| `whisper.dll` | 1.25 MB | 引擎动态库 |
| `ggml.dll` | 0.06 MB | ggml 基础库 |
| `ggml-base.dll` | 0.61 MB | ggml 基础库 |
| `ggml-cpu.dll` | 0.75 MB | CPU 后端 |
| `ggml-vulkan.dll` | 55.33 MB | Vulkan 加速后端 |
| `whisper-cli.exe` | 0.47 MB | 命令行转写 |
| `whisper-vad-speech-segments.exe` | 0.36 MB | VAD 语音分段 |
| `whisper-quantize.exe` | 0.10 MB | 模型量化 |
| `msvcp140.dll`、`vcruntime140.dll`、`vcruntime140_1.dll`、`vcomp140.dll` | 1.00 MB | VC++ 运行库 |
| `test-vad.exe`、`test-vad-full.exe`、`bench.exe`、`main.exe`、`whisper-bench.exe` | 0.78 MB | 测试与基准工具，运行时不依赖 |

这批文件是 whisper.cpp 在 Windows 下编译的产物，启用 Vulkan 后端并采用动态库链接。官方 Releases 的预编译包是静态链接版，不含 `whisper.dll` 与 `ggml-vulkan.dll`，与本项目不同源，所以这里直接收录可用的构建。

显卡不支持 Vulkan 时程序会自动回退 CPU 后端，`ggml-vulkan.dll` 保留不影响使用。

升级 whisper.cpp 版本需要重新编译：

```bash
git clone https://github.com/ggml-org/whisper.cpp
cd whisper.cpp
cmake -B build -DGGML_VULKAN=ON -DBUILD_SHARED_LIBS=ON
cmake --build build --config Release -j
```

把 `build/Release/` 下的同名文件覆盖进 `bin/`。没有 Vulkan 需求时把 `-DGGML_VULKAN=ON` 换成 `-DGGML_VULKAN=OFF`，只产出 CPU 版。

### 2.2 `third_party/ffmpeg/bin/` 音频处理工具

**下载（198.5 MB，GPL 完整版）：**

```
https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip
```

解压后从 `bin/` 里取出两个文件，放到 `third_party/ffmpeg/bin/`：

| 文件 | 体积 | 作用 |
| --- | --- | --- |
| `ffmpeg.exe` | 97.5 MB | 音视频转码、抽音轨 |
| `ffprobe.exe` | 97.3 MB | 媒体信息探测 |

最终路径必须正好是：

```
third_party/ffmpeg/bin/ffmpeg.exe
third_party/ffmpeg/bin/ffprobe.exe
```

这两个路径写在 `config/settings.default.json` 的 `paths.ffmpeg_bin` 与 `paths.ffprobe_bin`，改位置需要同步改配置。

---

## 三、`models/` 模型文件

### 3.1 必装的两个文件

| 文件 | 体积 | 作用 | 获取方式 |
| --- | --- | --- | --- |
| `ggml-base.bin` | 141.1 MB | 默认转写模型，装好即可开始转写 | 按 3.2 下载 |
| `ggml-silero-v5.1.2.bin` | 0.8 MB | VAD 语音活动检测模型 | 已随仓库提供 |

两个文件都放在项目根的 `models/` 目录，文件名保持原样，不要改名。

**`ggml-silero-v5.1.2.bin` 是做什么的**

这是 Silero VAD 模型，专门判断一段音频里哪些部分是真正的人声。软件依赖它做两件事：

- 长音频先按语音段切分，再分片送转写，避免整段一次性塞进引擎
- 跳过整段静音，空录音不会白跑一遍

缺了这个文件，VAD 相关功能不可用，长音频只能整段处理，速度会明显变慢。它只有 0.8 MB，所以直接随仓库收录，克隆后就在位，不需要额外操作。

### 3.2 `ggml-base.bin` 下载

体积 141.1 MB，从下面地址下载：

```
https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin
```

国内直连 huggingface.co 通常很慢，把域名换成 `hf-mirror.com`，路径完全不变：

```
https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-base.bin
```

`config/settings.default.json` 里 `models.default_model` 指向的就是 `ggml-base.bin`。装好这一个，软件就能正常转写，不需要其他模型。

### 3.3 其他模型

`ggml-base.bin` 之外不需要提前准备任何模型。软件内置「模型管理」页，打开界面即可浏览可选模型并直接下载，覆盖更高精度、中文与方言优化等不同取向，体积从几百 MB 到 3 GB 不等，按机器配置和任务自行选择。

先跑通 base，觉得精度不够再去模型管理页挑更大的模型，这是推荐路径。base 已经是这批模型里最快、占用最小的一个。

CrispASR 引擎跑的是 Qwen3-ASR 系列，模型同样在「模型管理」页下载。实测 `qwen3-asr-1.7b` 效果最好，`qwen3-asr-0.6b` 速度快但长音频错字明显增多。显存或内存装不下 1.7B 时再退到 0.6B 的量化版。

用 CPU 转写时建议只用 base 和 small 两档。更大的模型在 CPU 上效率极低，转写耗时能到音频时长的好几倍，实际用起来等不起。有可用的 Vulkan 显卡就优先走 GPU，模型管理的下载页里也有量化版本可选，量化后同样能在小显存上跑。

### 3.4 校验

手工下载的文件可以自己核对完整性：

```powershell
Get-FileHash models\ggml-base.bin -Algorithm SHA256
```

通过应用内「模型管理」页下载的模型会自动校验 SHA256，手工放入的不校验，只在使用时比对文件体积。

## 四、Python 环境

需要 Python 3.11 及以上，本项目用 3.13 验证。

```bash
python -m venv web/venv
web\venv\Scripts\python.exe -m pip install -U pip
web\venv\Scripts\python.exe -m pip install fastapi uvicorn starlette pydantic numpy pillow jieba pypinyin rapidfuzz requests pywebview psutil
```

`crispasr` 是可选引擎，只在使用 CrispASR 后端时需要，从 PyPI 或对应发布页安装。

界面依赖 Microsoft Edge WebView2 运行时。Windows 11 自带，Windows 10 若缺失，从微软官网装 Evergreen Runtime。

---

## 五、启动

补齐 `bin/`、`third_party/ffmpeg/bin/`、`models/` 三个目录后：

```bash
start-whisper.bat
```

或手动：

```bash
web\venv\Scripts\python.exe start.py
```

只启动界面、不拉起引擎：

```bash
run-ui.bat
```

首次启动会用 `config/settings.default.json` 生成 `config/settings.json`，端口默认 7860（界面）、8080（批量）、8082（llama）。

---

## 六、推荐设置与实测基准

系统设置页的「硬件与加速」卡片里，并行进程推荐、性能分档、对齐进程数都取本机实测标定值，没有采用通用预设。转写页与进度条里出现的速度（RTF、预计耗时）同样来自这台机器的实测数据。基准机器配置：

| 部件 | 配置 |
| --- | --- |
| CPU | AMD Ryzen 7 260，8 物理核 16 线程 |
| 显卡 | Radeon 780M 核显，BIOS 分配 8 GB 显存，走 Vulkan 后端，无独立显卡 |
| 内存 | 32 GB LPDDR5X-7500，单通道 |
| 系统 | Windows 11 |

这台机器的两个特点会直接影响跑出来的数字：

- 显存在 BIOS 里划到 8 GB，系统可见内存因此只剩约 24 GB。这块 carve-out 区放得下 `large-v3` 这类大模型的权重，不用分片往系统内存里挤，速度参考值是在这个前提下测的。
- 内存单通道。CPU 与核显共用这一条 LPDDR5X-7500，带宽是全机瓶颈，并行进程数开到物理核数以上只会互相抢带宽，实测都是掉速。双通道或独显机器上并行余量会更大。
- 并行进程数标定为转写 3、对齐 2，用 1.7B 模型的 q8_0 量化版反复实测定出的结果。这个组合的权重占用已经贴着 8 GB 显存的上限，再加到 4 个转写进程，单是转写权重就有约 9.3 GB，超出部分要在显存与系统内存之间来回搬，实测反而更慢。对齐进程在 CPU 上跑，与显卡侧的转写异构并行，2 个足以跟上 3 个转写的产出节奏。

换到其他机器，程序会按探测到的物理核数、显存、内存总量重新折算推荐值。核显按 UMA 口径处理，单独走算力分档，不套用独显那套显存折算规则。折算只改推荐值，速度基准仍是上表这台机器，CPU 或显卡差距大的机器耗时会有明显偏差，按自己实际跑出来的结果调整并行数更可靠。

显卡加速走 Vulkan，不区分厂商。AMD、Intel、NVIDIA 的 Windows 驱动都自带 Vulkan 运行时，安装或更新显卡驱动即可，不需要额外安装 Vulkan Runtime，也不要手动下载或替换 `vulkan-1.dll`。`vulkan-1.dll` 只负责枚举设备与转发调用，真正执行计算的厂商组件随显卡驱动安装，脱离驱动单独放一份没有作用。

启动时按「有没有 Vulkan 设备」决定走显卡还是 CPU，不判断显卡厂商。日志里出现「未检测到 Vulkan 设备，已降级 CPU」，先更新显卡驱动再排查；也可以在「硬件与加速」里把加速模式改成强制 CPU，确认转写本身正常。

---

## 七、打包

打包脚本 `build/package.py`，用 PyInstaller onedir 产出 `dist/WhisperStudio/`。安装包由 `build/installer.iss` 经 Inno Setup 编译。

打包前必须清掉 `dist/WhisperStudio/` 顶层的运行时目录（`config`、`data`、`models`、`runtimes`），否则 Inno Setup 的递归 Source 会把运行日志和模型打进安装包。

---

## 八、发布

安装包与源码分开分发，安装包发布在仓库的 Releases 页。

| 项目 | 规则 |
| --- | --- |
| tag | `v<版本>`，例如 `v3.6.6` |
| 版本号唯一来源 | `build/installer.iss` 的 `MyAppVersion` |
| 附件名 | `Shengluo_Setup_<版本>.exe`，由 `OutputBaseFilename` 决定 |
| 附件内容 | 含 `bin/`、`ggml-base.bin`、VAD 模型、ffmpeg，3.6.6 版约 270 MB |

发版流程：

1. 改 `build/installer.iss` 的 `MyAppVersion`，其他地方不用动
2. 跑打包脚本产出 `dist/WhisperStudio/`，打包前清掉其顶层的 `config`、`data`、`models`、`runtimes`，见第七节
3. Inno Setup 编译 `build/installer.iss`，得到 `installer/Shengluo_Setup_<版本>.exe`
4. 打 tag 并推送：`git tag v3.6.6`、`git push origin v3.6.6`
