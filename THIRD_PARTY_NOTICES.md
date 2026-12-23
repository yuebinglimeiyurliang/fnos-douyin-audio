# 第三方组件与许可说明

本仓库（`fnos-douyin-audio`）的源码以 MIT License 发布，见 [LICENSE](LICENSE)。

构建脚本 `scripts/fetch_vendor.py` 会在打包时从 PyPI 下载下列第三方组件并放入
`fnos/app/vendor/`（**不提交进本仓库**），生成的 `.fpk` 安装包中会包含它们：

| 组件 | 版本（构建时） | 许可 | 用途 | 项目地址 |
|---|---|---|---|---|
| yt-dlp | 2026.12.12（纯 Python 包，随包内置） | Unlicense | 直连解析失败时的备用提取引擎 | https://github.com/yt-dlp/yt-dlp |
| imageio-ffmpeg | 0.6.0（wheel 内的静态 ffmpeg 可执行文件） | imageio-ffmpeg 为 BSD-2-Clause；其分发的 FFmpeg 二进制遵循 FFmpeg 自身许可（GPL/LGPL，具体取决于构建） | 将视频/音频转为 MP3 | https://github.com/imageio/imageio-ffmpeg · https://ffmpeg.org/legal.html |
| fnpack | 1.3.4（仅构建工具，不随应用分发） | 飞牛 fnOS 官方工具 | 生成 `.fpk` 安装包 | https://developer.fnnas.com/docs/cli/fnpack |

## 注意

- 通过 GitHub Releases 下载的 `.fpk` 内含上述 FFmpeg 静态二进制。如果你再分发该安装包，
  请保留本说明，并遵守 FFmpeg 的许可（通常为 GPL；GPL 要求随二进制提供对应源码或书面源码获取方式）。
  相关源码可从 https://ffmpeg.org/download.html 与所用构建的发布页获取。
- 本应用仅用于个人学习、备份与已获授权的内容处理。下载内容的版权归原作者所有，
  转载或商用需获得授权并保留出处；请遵守抖音服务条款与当地法律法规。
- 本项目与抖音、字节跳动、飞牛 fnOS 官方均无隶属关系；"飞牛"、"fnOS"、"抖音" 等名称归其各自权利人所有。
