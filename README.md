# 抖音音频提取 · 飞牛 fnOS 应用

把抖音分享链接或整段分享文案粘进界面，自动提取 **MP3** 并保存到飞牛 NAS 的共享目录，在「文件管理 → 应用文件」里直接播放、下载。

- 应用标识：`douyin-audio` ｜ 版本：`1.3.0` ｜ 开发者 / 发布者：月饼里没有月亮
- 形态：Native 应用（Python 3.12 运行时 + 统一网关，无需 Docker）
- 访问地址：`/app/douyin-audio`（复用飞牛登录态，不额外暴露端口）
- 输出位置：`/vol{n}/@appshare/douyin-audio`（`config/resource` 声明的 `data-share`）

![首页界面](docs/screenshot-home.png)

![保存位置设置](docs/screenshot-storage.png)

---

## 1. 功能

| 能力 | 说明 |
|---|---|
| 两种输入 | 抖音短链（`v.douyin.com/...`）、网页长链（`/video/`、`/note/`、`modal_id=`）、纯作品 ID、整段分享文案 |
| 两种音轨 | **完整音轨**（推荐）：下载无水印视频后 ffmpeg 转 MP3，含完整人声与背景音；**平台原声**：优先取 `music.play_url`，作品未提供独立原声时自动回退完整音轨并提示 |
| 存储位置 | 默认保存到应用共享目录；在飞牛「应用设置 → 授权目录」授权 NAS 文件夹后，可在应用「设置」里直接选择保存到存储空间中的目录（支持子文件夹，如 `抖音音频`） |
| 文件重命名 | 提交前可填写自定义文件名（留空自动用 `标题_作品ID`）；提取完成后可在结果卡片点「重命名」直接改名。非法字符自动清洗、`../` 等路径穿越被消解、同名冲突给出提示，历史记录同步显示新文件名 |
| 垃圾清理 | 下载的视频/音频只在转码期间存在于临时目录，任务结束（成功或失败）立即删除；启动与每次任务后自动清理超过 24 小时的残留；日志超过 5 MB 自动轮转为 `app.log.1`；「设置」中可查看临时文件占用并一键清理（不会删除已保存的 MP3） |
| 后台任务 | 提交即返回，SQLite 持久化任务，前端轮询进度；单 worker 串行处理，每用户最多 3 个进行中任务 |
| 在线播放 | 历史记录与结果卡片内置 `<audio>` 播放器，文件接口支持 HTTP Range，可拖动进度 |
| Cookie（可选） | 设置页粘贴浏览器 `Cookie` 整行或 Netscape `cookies.txt`，供内置 yt-dlp 备用引擎使用；保存到应用数据目录，不回显、不写日志 |
| 备用引擎 | 内置 yt-dlp 2026.12.12；直连解析失败时自动降级（抖音目前对 yt-dlp 要求 Cookie，会给出明确提示） |
| 适配 | 浅色 / 深色主题自适应，移动端响应式 |

## 2. 架构

```
浏览器（飞牛桌面 iframe）
   │  /app/douyin-audio/...
   ▼
飞牛统一网关（校验 NAS 登录态，转发 X-Trim-Username / X-Trim-Isadmin）
   │  Unix Socket：${TRIM_APPDEST}/app.sock
   ▼
server.py（stdlib HTTP，线程化）
   ├─ 静态页面 www/index.html
   ├─ /api/jobs、/api/jobs/{id}、/api/jobs/{id}/file、/api/settings/cookie、/api/health
   └─ worker 线程（串行）
         └─ douyin.extract_audio()
              1. 规范化输入 → 短链 resolve → aweme_id
              2. GET iesdouyin 分享页 → 解 window._ROUTER_DATA（含 WAF PoW 挑战求解）
              3. 取 video.play_addr（playwm→play）或 music.play_url
              4. 流式下载（.part 原子落盘）→ ffmpeg libmp3lame 转 MP3
              5. 失败则降级 yt-dlp（可带 Cookie）
              6. 写入目标目录（默认共享目录或已授权的 NAS 目录）：{标题}_{aweme_id}.mp3
```

### 关键设计

- **零第三方 Python 依赖**：后端只用标准库（`http.server`、`urllib`、`sqlite3`、`subprocess`），不依赖 NAS 联网 `pip install`；只需飞牛官方 `python312` 运行时。
- **随包内置工具**：`app/vendor/bin/ffmpeg`（imageio-ffmpeg 0.6.0 静态二进制）与 `app/vendor/yt_dlp`（yt-dlp 2026.12.12），离线可用。
- **直连优先**：当前分享页 SSR 数据中 `music.play_url` 常为空，因此默认走「视频 → ffmpeg → MP3」；`--mode original` 仅在分享页提供原声时直接使用，否则自动回退。
- **存储位置**：后端只接受 `TRIM_DATA_ACCESSIBLE_PATHS` 注入的授权根目录（以及默认共享目录），子文件夹逐段校验、拒绝 `..` 与非法字符，创建后再次用 `realpath` 确认未越界/未被符号链接带出；任务在提交时快照目标目录，文件接口按任务实际目录校验后提供。
- **安全**：仅接受 `douyin.com` / `iesdouyin.com` 域名的链接；静态文件与音频文件都做 `realpath` 边界校验；任务按网关传入的用户名隔离（管理员可见全部）；Cookie 文件权限 `0600`；请求体上限 256 KB。

## 3. 飞牛 fnOS 规范对照

| 规范项 | 本应用实现 |
|---|---|
| 包结构 | `manifest`、`ICON.PNG`、`ICON_256.PNG`、`app/`、`cmd/`、`config/`、`wizard/`，由官方 `fnpack 1.3.4 build --nosign` 生成 |
| `manifest` | `appname=douyin-audio`、`version=1.3.0`、`source=thirdparty`、`platform=x86/arm`（按架构分别打包）、`desktop_uidir=ui`、`desktop_applaunchname=douyin-audio.main`、`os_min_version=1.1.3100`、`install_dep_apps=python312`、`ctl_stop=true`、`checkport=false`、`disable_authorization_path=false`（开放应用设置中的授权目录） |
| 权限 `config/privilege` | `run-as: package`，专用用户/组 `douyin-audio`，全程非 root |
| 资源 `config/resource` | `data-share: douyin-audio`（唯一共享目录，用户可见） |
| 入口 `app/ui/config` | 统一网关入口：`type=iframe`、`gatewayPrefix=/app/douyin-audio`、`gatewaySocket=app.sock`、`url=/app/douyin-audio`、`allUsers=true` |
| 生命周期 `cmd/` | `main`：`start` 校验 python312/ffmpeg/共享目录 → 后台启动 → 轮询 socket 就绪（≤10s）→ 失败写 `$TRIM_TEMP_LOGFILE` 并 `exit 1`；`stop`：TERM→10s→KILL；`status`：进程存活且 socket 存在才返回 0，否则 3；`install_callback`/`upgrade_callback` 幂等准备目录与权限；其余为空实现 |
| 环境变量 | 只使用 `TRIM_APPDEST`、`TRIM_PKGVAR`、`TRIM_DATA_SHARE_PATHS`、`TRIM_DATA_ACCESSIBLE_PATHS`（授权目录，`cmd/main` 以 `ACCESSIBLE_DIRS` 传给服务）、`TRIM_TEMP_LOGFILE`、`TRIM_APPNAME`、`TRIM_APPVER`、`TRIM_USERNAME/GROUPNAME` 等系统变量，不硬编码 `/vol1` |
| 图标 | 64×64 与 256×256 PNG（sRGB、圆角矩形、< 1 MB），入口图标位于 `app/ui/images/icon_{64,256}.png` |
| 打包产物 | `.fpk` 为 gzip tar，含 `app.tgz` + `cmd/` + `config/` + 图标 + `manifest`；`manifest.checksum` = `app.tgz` 的 MD5；脚本与 ffmpeg 权限已修正为 `0755` |
| 架构 | 同时提供 `x86` 与 `arm` 两个包（各含对应架构的 ffmpeg），未使用 `platform=all` 混装 |

## 3.1 下载安装包（推荐）

到 [Releases](../../releases/latest) 下载对应架构的 `.fpk`：

- x86 设备（大多数 Intel/AMD NAS）：`douyin-audio_<版本>_x86.fpk`
- ARM 设备：`douyin-audio_<版本>_arm.fpk`

> Releases 中的包由 GitHub Actions 自动构建，属于**未签名调试包**，适合在飞牛「应用中心 → 手动安装」使用；上架官方应用中心需自行用开发者证书签名。

安装后按 §6.2.1 授权 NAS 目录，即可把 MP3 直接保存到存储空间中的文件夹。

## 4. 目录结构

```
fnos-douyin-audio/
├── fnos/                          # fpk 源目录（fnpack 打包对象）
│   ├── manifest
│   ├── ICON.PNG / ICON_256.PNG
│   ├── app/
│   │   ├── server.py              # HTTP 服务 + 任务队列 + SQLite
│   │   ├── douyin.py              # 解析 / 下载 / ffmpeg / yt-dlp 兜底 / Cookie
│   │   ├── www/index.html         # 单页前端（无外部资源）
│   │   ├── ui/config              # 统一网关入口
│   │   ├── ui/images/icon_*.png
│   │   └── vendor/                # 构建时填充：bin/ffmpeg + yt_dlp/
│   ├── cmd/                       # 生命周期脚本
│   ├── config/                    # privilege + resource
│   └── wizard/                    # 空目录（无安装向导）
├── scripts/
│   ├── fetch_vendor.py            # 下载 yt-dlp 与对应架构 ffmpeg
│   ├── make_icons.py              # 生成图标（Pillow）
│   └── build.py                   # 构建、修正权限、校验 checksum、输出 dist/
├── tests/
│   ├── test_core.py               # 解析/下载/Cookie 单元测试（stdlib unittest）
│   ├── test_storage.py            # 保存位置、授权目录与越权校验测试
│   ├── test_rename.py             # 自定义文件名与重命名测试
│   └── test_maintenance.py        # 临时文件清理与日志轮转测试
├── .github/workflows/release.yml  # 打 v* 标签自动构建 x86/arm 并发布 Release
├── docs/                          # 界面截图
├── LICENSE                        # MIT
├── THIRD_PARTY_NOTICES.md         # yt-dlp / FFmpeg 等第三方许可说明
├── dist/                          # 本地构建产物（已 gitignore）
├── tools/                         # 本地放置的 fnpack（已 gitignore）
└── README.md
```

## 5. 本地开发与测试

### 5.1 单元测试

```bash
python tests/test_core.py
```

```bash
python tests/test_storage.py
python tests/test_rename.py
python tests/test_maintenance.py
```

- `test_core.py`（15 项）：分享文案抽链接、域名白名单、作品 ID 提取、`_ROUTER_DATA` 括号配平解析、`playwm→play`、标题与文件名校验、Cookie 转 Netscape、文件去重等。
- `test_storage.py`（8 项）：授权目录识别、子文件夹清洗、未授权根目录拒绝、默认/授权目录切换、授权被撤销后的降级与报错、`..` 与符号链接逃逸拦截等。
- `test_rename.py`（6 项）：重命名成功/同名无操作/同名冲突拒绝/`../` 路径穿越清洗/空名与未完成任务拒绝/自定义文件名入库。
- `test_maintenance.py`（5 项）：强制清理与按龄清理、启动时清理过期残留、日志轮转、活动任务判定。

### 5.2 本地运行（无需飞牛设备）

```bash
# 1) 准备本机测试用的 ffmpeg 与 yt-dlp（Windows/macOS/Linux 自动匹配）
python scripts/fetch_vendor.py --dev

# 2) 启动开发服务（TCP 127.0.0.1:18760，模拟网关前缀）
DATA_DIR=./.dev/data OUTPUT_DIR=./.dev/data/output \
FFMPEG_BIN=./.dev/vendor/bin/ffmpeg.exe YTDLP_DIR=./.dev/vendor \
PORT=18760 GATEWAY_PREFIX=/app/douyin-audio \
python fnos/app/server.py

# 3) 打开 http://127.0.0.1:18760/app/douyin-audio/
#    或直接调 API
curl -X POST http://127.0.0.1:18760/app/douyin-audio/api/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.douyin.com/video/7690973351082881939","mode":"full"}'
```

> Git Bash 下注意：`GATEWAY_PREFIX=/app/...` 这类以 `/` 开头的环境变量会被 MSYS 改写为 Windows 路径，需加 `MSYS_NO_PATHCONV=1`。

### 5.3 实测结果（2026-12-23，本机 Windows + 打包产物解包运行）

| 用例 | 结果 |
|---|---|
| `https://www.douyin.com/video/7690973351082881939`（完整音轨） | ✅ `direct-full`，4.3 MB，MP3 44.1 kHz 立体声 193 kb/s，时长 02:58.94 |
| `https://www.douyin.com/video/7604129988555574538`（整段分享文案 + `original` 模式） | ✅ 分享页无独立原声 → 自动回退完整音轨并提示；9.2 MB |
| 非法链接 `https://example.com/...` | ✅ 400「仅支持抖音分享链接」 |
| 文件接口 `Range: bytes=0-1023` | ✅ 206 Partial Content，`Content-Range` 正确 |
| 路径穿越 `/app/douyin-audio/..%2f..%2fmanifest` | ✅ 404 |
| yt-dlp 备用引擎（无 Cookie） | ✅ 正确识别 `Fresh cookies ... needed` 并提示去设置页配置 Cookie |
| 从 `dist/douyin-audio_1.3.0_x86.fpk` 解包启动再跑真实任务 | ✅ 成功生成 9.2 MB MP3 |
| 授权目录：`POST /api/settings/storage` 选择模拟 NAS 目录 + 子目录 `抖音音频` | ✅ 新任务 MP3 直接落入 `…/vol1/1000/music/抖音音频/`，`job.file_dir` 与文件接口一致（206 正常） |
| 未授权根目录 / 子目录 `../escape` | ✅ 均 400 拒绝（“该目录未授权”“子文件夹名称不合法”） |
| 设置弹窗交互（浏览器自动化） | ✅ 列出 2 个保存位置，切换后预览与页脚实时更新，保存提示“保存位置已更新”，无 JS 报错 |
| 重命名（界面自动化） | ✅ 结果卡片「重命名」→ `old.mp3` 改为 `新名字 测试.mp3`，提示“已重命名为 新名字 测试.mp3”；改成已存在名称时提示“同名文件已存在，请换一个名称” |
| 自定义文件名（界面自动化） | ✅ 提交时填写「我的自定义名字」，任务 `custom_name` 正确入库 |
| 垃圾清理（接口 + 界面自动化） | ✅ 启动时自动删除 48 小时前的残留文件、保留新文件；`POST /api/maintenance/cleanup` 清理 1 个文件释放 2048 B；设置页显示“1 KB · 1 个文件”→ 点击清理提示“已清理 1 KB”→ 显示“0 B（无残留）” |

**未验证项**：尚未在真实飞牛 fnOS 设备上安装（本机无 fnOS 环境）。装机后请按 §6.3 清单逐项确认。

## 6. 构建与安装

### 6.1 构建 fpk

```bash
# 需要：Python 3.10+ 与官方 fnpack（放到 tools/ 或用 FNPACK_BIN 指定路径）
# 下载：https://developer.fnnas.com/docs/cli/fnpack
python scripts/build.py --arch x86     # → dist/douyin-audio_1.3.0_x86.fpk
python scripts/build.py --arch arm     # → dist/douyin-audio_1.3.0_arm.fpk
```

也可以直接推送 `v*` 标签，由 GitHub Actions（`.github/workflows/release.yml`）在 Ubuntu 上自动跑测试、构建两个架构并发布 Release：

```bash
git tag v1.3.0
git push origin v1.3.0
```

脚本会：校验/下载对应架构的 vendor 工具 → 复制 `fnos/` 到 `build/staging` → 改写 `manifest.platform` → 调 `fnpack build --nosign` → 修正 `cmd/*` 与 `vendor/bin/ffmpeg` 为 0755 并重算 `checksum` → 校验包结构 → 复制到 `dist/` 并更新 `SHA256SUMS.txt`。

> 产物是 **未签名调试包**，适合「应用中心 → 手动安装」本地使用；上架应用中心需用开发者证书重新签名（`fnpack cert import -key ... -crt ...` 后 `fnpack build`，见官方《应用签名》文档）。

### 6.2 安装到飞牛 NAS

1. 把对应架构的 `.fpk` 拷到 NAS（x86 机器选 `_x86.fpk`，ARM 机器选 `_arm.fpk`）；
2. 飞牛桌面 →「应用中心」→ 右上角「手动安装」→ 选择 `.fpk`；
3. 安装时系统会自动安装依赖 `python312`（若未安装）；安装完成后桌面出现「抖音音频提取」图标；
4. 首次打开 `http://<NAS>/app/douyin-audio`，粘贴链接即可。

也可用官方 CLI：`appcenter-cli install-fpk dist/douyin-audio_1.3.0_x86.fpk`。

### 6.2.1 把文件保存到 NAS 存储空间（授权目录）

1. 安装后在飞牛「应用中心 → 抖音音频提取 → 应用设置（或应用卡片菜单 → 设置）」中找到**授权目录**，添加存储空间里要保存的文件夹（例如 `/vol1/1000/音乐`）；
2. **重启应用**（修改授权目录后需要重启，环境变量才会注入服务）；
3. 打开应用 → 右上角「设置 → 保存位置」，即可看到刚授权的目录，选择它并填写子文件夹（默认 `抖音音频`），点「保存位置」；
4. 之后提交的任务会直接写入 `/vol1/1000/音乐/抖音音频/xxx.mp3`，在「文件管理」中即可看到；已存在的文件不会被移动，可随时切回「应用共享目录」。

### 6.3 装机验收清单

- [ ] 安装成功，依赖 `python312` 已自动就绪；应用卡片图标正常
- [ ] 点击图标能打开 `/app/douyin-audio`（统一网关 iframe，无需额外端口）
- [ ] 设置页显示 `ffmpeg` 可用、`yt-dlp` 可用
- [ ] 提交一条真实分享链接，进度走到 100%，结果卡片出现播放器并可播放
- [ ] `/vol{n}/@appshare/douyin-audio` 出现 `{标题}_{id}.mp3`，文件管理中可播放/下载
- [ ] 应用中心「停止」后 `status` 返回未运行；再「启动」恢复可用
- [ ] 重启 NAS 后应用可自动启动、历史记录仍在
- [ ] 卸载后共享目录中的 MP3 仍在（本应用不删除用户文件）
- [ ] 应用设置中可见「授权目录」，添加 `/vol1/...` 文件夹并重启后，应用「设置 → 保存位置」出现该目录
- [ ] 选择授权目录 + 子文件夹保存后，MP3 直接出现在该 NAS 文件夹中，且可在线播放
- [ ] 未授权的目录无法被设置为保存位置（接口返回 400）

## 7. 运行时数据

| 路径 | 内容 | 升级/卸载 |
|---|---|---|
| `/vol{n}/@appshare/douyin-audio/` | 生成的 MP3 文件（用户可见） | 保留 |
| `$TRIM_PKGVAR/jobs.db` | SQLite 任务记录 | 保留 |
| `$TRIM_PKGVAR/cookies.txt` | 可选 Cookie（0600） | 保留 |
| `$TRIM_PKGVAR/settings.json` | 保存位置选择（`output_root` / `output_subdir`） | 保留 |
| `$TRIM_PKGVAR/app.log` / `app.log.1` | 运行日志（含 yt-dlp 输出，不含 Cookie 值），超 5 MB 自动轮转，最多保留一份旧日志 | 保留 |
| `$TRIM_PKGVAR/tmp/` | 下载/转码中间文件（视频、原声、临时 MP3、yt-dlp 工作目录）；任务结束即删，启动与任务后清理超过 24 小时的残留 | — |
| `$TRIM_APPDEST/app.sock` | 统一网关 Unix Socket | 启停时重建 |

### 空间占用说明

| 阶段 | 占用 |
|---|---|
| 任务进行中 | 临时目录同时存在「完整视频 + 转换中的 MP3」，峰值约为视频体积 + 几 MB；原声模式峰值约为原声音频体积 |
| 任务结束（成功/失败） | 临时视频、原声、临时 MP3、yt-dlp 工作目录全部删除，只剩最终 MP3（在共享目录或授权的 NAS 目录） |
| 异常中断（断电/强杀） | 残留文件留在 `$TRIM_PKGVAR/tmp/`，下次启动或下一次任务结束后自动清理超过 24 小时的部分，也可在「设置 → 清理临时文件」手动清空 |
| 日志 | `app.log` 超过 5 MB 自动轮转为 `app.log.1`，只保留一份旧日志 |
| 已保存的 MP3 | 属于用户数据，**应用不会自动删除**，请在文件管理中自行管理 |

## 8. 已知限制

1. **平台原声**：当前分享页 SSR 数据里 `music.play_url` 基本为空，`平台原声` 多数情况会自动回退为完整音轨（界面有黄色提示）；仅当作品数据带原声直链时才会直接落盘原声。
2. **yt-dlp 备用引擎**：抖音要求新鲜 Cookie，默认直连失败且未配置 Cookie 时会明确报错，不会静默失败。
3. **性能**：单 worker 串行；「完整音轨」需要先下载整段视频再转码，长视频耗时与视频体积成正比。
4. **图文作品**：`/note/` 链接可解析，但无音轨时会报「未找到可下载的视频地址」。
5. **签名**：`dist/` 中为无签名调试包，不能直接提交上架。
6. **包体积**：ffmpeg 静态二进制约 70–76 MB，压缩后 fpk 约 27–31 MB。
7. **授权目录**：由飞牛系统 ACL 授予应用用户，应用只能读写用户明确授权的目录；在应用设置中增删授权目录后需要重启应用才会生效；若已选目录被取消授权，新任务会提示重新选择，历史文件仍按原路径尝试读取（未授权时不可播放）。

## 9. 合规

仅用于个人学习、备份与已获授权的内容处理；下载内容版权归原作者所有，转载或商用需获得授权并保留出处；请控制访问频率，勿批量抓取。使用本应用即表示同意遵守抖音服务条款与当地法律法规。

## 10. 开源许可与致谢

- 本项目源码以 **MIT License** 发布，版权归 **月饼里没有月亮** 所有，见 [LICENSE](LICENSE)。
- 安装包内置的第三方组件（yt-dlp、imageio-ffmpeg / FFmpeg 静态二进制）及其许可与再分发注意事项见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 感谢 [yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/)、[imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) 与飞牛开发者文档，以及此前调研过的开源项目作者。
- 欢迎 Issue / PR 反馈问题或提交适配改动；提交前请先跑 `python tests/test_core.py && python tests/test_storage.py`。
