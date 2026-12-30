<div align="center">

# Roon Companion · 离线全能伴侣

**用手机选择播放音区和专辑版本，让另一块屏幕显示封面、进度和同步歌词。**

[![CI](https://github.com/xqdwww/roon-companion/actions/workflows/ci.yml/badge.svg)](https://github.com/xqdwww/roon-companion/actions/workflows/ci.yml)
[![License: GPL-2.0-or-later](https://img.shields.io/badge/License-GPL--2.0--or--later-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](pyproject.toml)
[![Legacy iPad Ready](https://img.shields.io/badge/前端兼容-ES2018%20%2F%20iOS%2012.5%2B-c69c3a.svg)](#核心特性)

[English](README.md) · **简体中文**

</div>

---

Roon Companion 运行在自己的电脑上，连接 Roon Server。点顶栏的 ↑↓ 选择要控制的音区；搜索同名专辑时可先选版本，再查看曲目、总时长或收藏。播放和本地曲库浏览可离线使用。

| 主遥控界面（`/`）· 曜石黑 | OLED 黑胶歌词副屏（`/display`） |
| :---: | :---: |
| ![主遥控界面与双语滚动歌词](docs/screenshots/remote-play-dark.png) | ![OLED 黑胶旋转唱片与远距双语歌词副屏](docs/screenshots/display-vinyl.png) |

<details>
<summary>展开查看暖纸白浅色主题与统一设置中心（<code>⚙ 设置</code>）</summary>
<br>
<p align="center">
  <img src="docs/screenshots/settings-light.png" alt="暖纸白浅色模式与统一设置中心弹窗" width="84%">
</p>
</details>

截图使用虚构的曲库、封面、歌词和音区。

[发行版本](https://github.com/xqdwww/roon-companion/releases) · [1.5.0 更新记录](CHANGELOG.md#150--2026-12-30)

---

## 三步快速上手

环境要求：**Python 3.11+**。

```bash
git clone https://github.com/xqdwww/roon-companion.git
cd roon-companion
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
cp config.example.json config.json
```

1. **配置你的 Roon Core**（编辑 `config.json`，已加入 `.gitignore`）：

   ```json
   {
     "bind": "127.0.0.1",
     "port": 8899,
     "roon_host": "auto",
     "roon_port": 9100,
     "music_root": "/path/to/your/music",
     "max_volume": 80
   }
   ```

   *（如果只想先体验遥控器 + 黑胶副屏，`music_root` 可保持 `null`；`roon_host` 填你的 Roon Core 主机名/IP，或填 `"auto"` 自动局域网发现。）*

2. **启动服务并在 Roon 内授权**：

   ```bash
   roon-companion
   ```

   打开 Roon 客户端 → **设置 → 扩展（Extensions）→ 启用** `Roon Companion`。配对令牌会以 `0600` 仅属主可读权限原子保存至 `state_dir`。

3. **浏览器直连使用**：
   - 主控台：`http://127.0.0.1:8899`
   - OLED 黑胶歌词副屏：`http://127.0.0.1:8899/display`

> 想先看界面再配对？将 `roon_host` 留空直接启动 `roon-companion`，即可零扫描、零外联预览完整页面。

---

## 本地必选 vs. 可选增强功能一览

| 层级 | 所需条件 | 可用能力 |
| --- | --- | --- |
| **1. 核心遥控** *(开箱即用)* | 仅需连接 Roon Core | 多音区播控、在线电台、队列管理、全局与分设备音量上限、安全音区选择、渐弱睡眠定时、音乐闹钟、OLED 黑胶副屏、深浅色主题、iOS 快捷指令单链接口（`/api/quick/*`） |
| **2. 本地曲库增强** *(可选)* | 配置 `music_root` | 内嵌歌词与校时、更正（FLAC/MP4/MP3/DSF）、本地母带规格与随碟 PDF 册查看、6 维离线智能整专电台、12 个原生 `.m3u8` 轮换歌单、中英双语古典检索引擎、每日一碟取证、可选古典/爵士音乐厅（`/hall-app/`） |
| **3. 联网与 AI 接口** *(可选，网页 `⚙ 设置` 配置)* | 在设置弹窗中按需开启 | 统一 AI 接口（OpenAI / Anthropic Claude / Google Gemini / DeepSeek / OpenRouter / Ollama / 通用 OpenAI 兼容网关）、8 平台网络音乐库（Apple Music / 网易云音乐 / Deezer / Spotify / Tidal / Qobuz / QQ 音乐 / 自定义模板）、LRCLIB/网易云歌词补全、自动刷新双语 AI 翻译 |

---

## 核心特性

- **稍后听** — 点播放页书签添加或移出，可撤销。点右侧数字或“我的 → 收藏与清单”打开清单。多版本需选定后再播放。连接或刷新曲库后，后台会读取 Roon 专辑曲序，索引完成前单曲显示“曲库待核实”。
- **下一首播放** — 在队列里点 ↳ 插播一首，或多选最多 20 首。按点选顺序插入副本，原队列项保留。切换音区会清空选择。
- **智能点歌台** — 输入艺人、曲名、古典作品或流派，核对候选后播放。流派筛选使用本地曲库标签。启用 OpenAI 兼容服务时，会发送点歌描述和候选曲目元数据用于排序。服务不可用时按本地规则排单。只有点“保存歌单”才会在伴侣数据库中保存。
- **单曲封面** — 设置 `music_root` 并完成文件索引后，单曲和杂锦单曲目录可显示音轨内嵌封面。无法唯一定位时使用 Roon 封面。
- **零构建依赖、老旧 iPad 原生可用**：纯 HTML/CSS 与严格 **ES2018** JavaScript，深浅两种主题共用单色 SVG 图标。WebSocket 与 HTTP 轮询按同一顺序更新播放状态，兼容目标为 **iPad mini 2 的 iOS 12.5.8 Safari**。播放页、副屏和音乐厅共用触控音量滑块。
- **双语滚动歌词与 OLED 黑胶副屏（`/display`）**：读取内嵌标签与 `.lrc` 文件（支持双语对译、`[offset:]` 偏移校正与异常内容过滤），按需回退公开歌词源。主控台可查找和预览歌词、校准时间及恢复原词。歌词和音频规格按录音版本匹配，曲目信息会显示可用的作曲者信息。曲库离线时，请重新连接后再编辑，系统不会排队写入。可选 AI 翻译完成后两端自动刷新。独立副屏内置黑胶转盘与动态唱臂、远距大字号预设、像素防烧屏位移、夜间护眼降亮、纯器乐聆听线索与待机时钟画框。
- **统一设置中心（`⚙ 设置`）**：4 组运行时配置（**AI 接口**、**网络曲库**、**播放与外观**、**系统状态**）以 `0600` 原子写入 `state_dir/runtime_settings.json`，改完即时热生效；提供一键连通性测试、密钥脱敏、SSRF URL 校验与切换主机防密钥外泄保护。
- **中英双语古典与全库搜索**：跨艺术家、作曲家、专辑与单曲统一检索，支持中英古典作品简称展开（如 `贝多芬第九`、`自新大陆`、`莫扎特20`、`肖邦夜曲`）、41 标准流派探索、最近入库封面墙及可复用筛选书签。搜索结果显示时长，并兼容第三幕与 Act III 等幕次写法。
- **红心同步与红心电台** — 伴侣读取 Roon 的 `最爱` 与 `Favorites` 歌单和标签，并导出 M3U8 供 Roon 扫描。将 `music_root` 和可选的 `music_zones` 配置为 Roon 监视的目录。红心电台每轮从一个分区轮换最多 60 首。在「我的」点击「同步红心」即可立即重新导入和导出。
- **智能整专电台与 12 个本地原生歌单**：基于 6 维声场与情绪亲和度的离线自动续播（`smart_radio.py`）、12 个自动防重复轮换的 `.m3u8` 原生歌单（`radio_playlists.py`），写入带回退备份。播前最多预览 5 张专辑，可立即播放、排队或下一首播。无损书签仅接受所有已索引曲目均确认无损的发行。
- **在线电台** — 打开「随心听 → 在线电台」，即可播放 Roon「My Live Radio」中已保存的电台。已保存的电台排在前面，另有 [11 个内置公共 Hi-Fi 电台可手动或批量导入](#在线电台导入)。
- **关灯以后** — 将 `lights_out_playlist` 指向自己的 UTF-8 M3U8 文件即可增加一个电台。每行填写一条相对于 `music_root` 的路径，可跨已配置的分区。电台列表与播放队列共用已索引且可用的曲目，按文件顺序播放。
- **每日一碟导赏与听歌品味动向**：每日精选专辑与本地母带规格/演职员取证（`daily_album.py`）、近期听歌趋势与库外同脉络探索（`taste_analyzer.py`）、本周三条线索、路径沙箱隔离的随碟册预览，以及三步馆藏延伸漫游（`companion_features.py`）。
- **可选古典与爵士音乐厅（`/hall-app/`）**：默认关闭（`CONCERT_HALL_ENABLED=false`）。用 `roon-companion scan-hall` 从本地目录生成 `catalogue.json` 即可启用独立或内嵌（`?embed=1`）浏览、多版本横向对比卡与双方案整作排单（支持单点替换）。馆藏可用性使用缓存，页面隐藏时暂停轮询，AI 离线时提供本地导聆。
- **音区安全与稍后续听** — 全局和分设备音量上限覆盖实时调节与睡眠恢复。保存播放位置后可继续听；在「我的」查看伴侣红心、音乐厅计划与 Roon 歌单。
- **只读 Roon 头像/封面审计工具**：附带 [`tools/roon_image_audit.py`](tools/roon_image_audit.py) 直接通过 Roon Extension API 扫描缺失头像与封面的艺人/作曲家/专辑，以及 [`skills/roon-music-library/SKILL.md`](skills/roon-music-library/SKILL.md) 整理规范。

## 在线电台导入

Roon 官方 Extension API 无法直接添加电台。内置的 11 个公共 Hi-Fi 电台可逐个手动添加，也可在 macOS 上用工具操作 Roon 桌面端批量导入。

**任意系统手动添加**。在「随心听 → 在线电台」中点标有「待添加」的卡片，复制播放地址。在 Roon 的「My Live Radio → + Add station（添加电台）」中粘贴并保存，再回到伴侣点「刷新」。

**macOS 批量导入**。启动伴侣，在 Roon 桌面端打开「My Live Radio」，滚动到顶部并保持窗口位置不变。在「系统设置 → 隐私与安全性 → 辅助功能」中允许终端控制电脑。在仓库根目录执行以下命令。

1. 首次运行 `python tools/roon_radio_manager.py --record`。按提示将鼠标移到 5 个目标位置，分别轻按 **Control**，再校准封面选择器。在选择器中打开 `~/.local/state/roon-companion/live_radio/stage/`。校准完成后取消测试弹窗，返回电台列表。
2. 运行 `python tools/roon_radio_manager.py --add-all`。工具按名称和显示标题跳过已保存的电台，为每个新电台生成并上传 800×800 JPEG 封面。将鼠标移到屏幕左上角可急停。导入完成后回到伴侣点「刷新」。

用 `--record-cover` 可单独重录封面选择器。无需封面时，给两条命令都加上 `--no-cover`。如果选择器看不到暂存目录，可用 `--state-dir` 为两条命令指定同一个可见目录。

**Linux、Windows 和 macOS 均可预览**。可用 `--api` 指定伴侣服务地址。需要鉴权时，设置环境变量 `ROON_COMPANION_TOKEN`。

```bash
python tools/roon_radio_manager.py --list        # 查看电台及保存状态
python tools/roon_radio_manager.py --gen-covers  # 将 JPEG 写入状态目录下的 covers/ 文件夹
```

---

## 配置项说明

环境变量优先级高于 `config.json`（由 `ROON_CONFIG` 指定，默认 `./config.json`），且通过环境变量锁定的字段在网页端自动呈只读状态：

| JSON 字段 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `bind`, `port` | `ROON_BIND`, `ROON_PORT` | `127.0.0.1`, `8899` | Web 服务监听地址与端口 |
| `roon_host`, `roon_port` | `ROON_HOST`, `ROON_CORE_PORT` | `""`, `9100` | Roon Core 主机名或 IP（`"auto"` 开启局域网 UDP 发现） |
| `state_dir` | `ROON_STATE_DIR` | `~/.local/state/roon-companion` | 私有 SQLite 数据库、`0600` 配对令牌与 `runtime_settings.json` 目录 |
| `music_root` | `ROON_MUSIC_ROOT` | `null` | 可选本地音乐根目录（用于内嵌歌词、规格取证、随碟册与本地电台） |
| `music_zones` | `ROON_MUSIC_ZONES` | 自动识别 | 可选曲库分区子目录列表（逗号分隔或数组） |
| `default_zone` | `ROON_DEFAULT_ZONE` | `""` | 默认 Roon 音区名称或 ID |
| `max_volume` | `ROON_MAX_VOLUME` | `80` | 全局最大音量硬上限（%） |
| `access_token` | `ROON_ACCESS_TOKEN` | `""` | 非本机监听时强制要求的 Bearer 令牌（不少于 24 位） |
| `allow_lan_no_auth` | `ROON_ALLOW_LAN_NO_AUTH` | `false` | 显式允许在可信家庭局域网内免鉴权直连 |
| `settings_readonly` | `ROON_SETTINGS_READONLY` | `false` | 锁定网页端所有服务端设置修改为只读 |
| `allow_lan_settings_write` | `ROON_ALLOW_LAN_SETTINGS_WRITE` | `false` | 局域网免鉴权模式下是否显式允许修改 AI 及敏感曲库接口 |
| `hall_enabled`, `hall_catalogue` | `CONCERT_HALL_ENABLED`, `CONCERT_CATALOGUE` | `false`, `null` | 启用 `/hall-app/` 音乐厅及对应的本地 `catalogue.json` 路径 |
| `classical_guides_store` | `CLASSICAL_GUIDES_STORE` | `null` | 用户自行提供的 SQLite 古典导聆库路径 |
| `ai_provider`, `ai_base_url`, `ai_api_key`, `ai_model` | `AI_PROVIDER`, `AI_BASE_URL`, `AI_API_KEY`, `AI_MODEL` | `none`, `""`, `""`, `gpt-4o-mini` | 可选 AI 服务商预设、端点、密钥与模型（未配置时自动走本地规则） |
| `music_provider`, `music_country`, `music_open_mode` | `ROON_MUSIC_PROVIDER`, `ROON_MUSIC_COUNTRY`, `ROON_MUSIC_OPEN_MODE` | `apple_music`, `US`, `web` | 默认网络曲库平台、区服及打开方式（`web` 网页 / `app_uri` 客户端 App） |
| `live_radio_config` | `ROON_LIVE_RADIO_CONFIG` | 内置列表 | 可选的 JSON 文件路径，用于替换内置在线电台预设 |
| `lights_out_playlist` | `ROON_LIGHTS_OUT_PLAYLIST` | `null` | 可选的「关灯以后」M3U8 歌单路径 |

### 局域网安全边界

- 监听 `127.0.0.1` 时自动拦截非本机 `Host` 请求头（`403`）。
- 监听 `0.0.0.0` 或局域网地址时默认 **安全拒止（fail closed）**，除非配置不少于 24 位的 `ROON_ACCESS_TOKEN`，或仅在受信任的家庭内网显式启用 `ROON_ALLOW_LAN_NO_AUTH=true`。
- 启用 `ROON_ACCESS_TOKEN` 后，所有 `/api/*`、`/hall-app/api/*` 与 `/ws` 均需令牌鉴权，主控页将令牌保存在标签页的 `sessionStorage`，浏览器禁用存储时仅保留在当前页面内存中。
- 在局域网免鉴权模式下，AI 接口与敏感曲库凭据默认锁定不可通过网页修改（`403`），需配置令牌或显式开启 `ROON_ALLOW_LAN_SETTINGS_WRITE=true`。

---

## 可选古典导聆

将 `CLASSICAL_GUIDES_STORE` 或 `classical_guides_store` 指向自己的 SQLite 导聆库。索引 `music_root` 后，匹配的录音会在播放页和专辑抽屉显示导聆，桌面展示屏会显示纯器乐聆听提示。启用音乐厅时，也可在其中查看导聆。导聆库中有同一作品、同一乐章的其他录音时，对比卡会显示演奏者及可用的年份、时长。播放对照版本需要匹配本地曲目并在 Roon 中确认唯一发行版本。

伴侣以只读方式打开 SQLite，安装包不包含导聆内容。数据库需要 `tracks(id, album_id, disc, track, details, base)` 和 `aliases(key, id)`，可选 `comparisons(id, payload)`、`file_manifest(relative_path, track_id)` 和 `track_keys(id, nas_id, release_track_id, path, local_relative_path)`。`base` 是含 `track`、`work` 和 `sections` 的 JSON 对象，录音时长存于 `details` JSON 对象，对照条目存于 `payload` JSON 数组。使用相对于 `music_root` 的 `path:` 别名或文件清单路径可跨设备匹配，文件清单保留文件名大小写。未配置路径或文件缺失时，功能自动停用。

## 可选音乐厅与封面审计

从任意本地古典或爵士文件夹生成经校验的 `catalogue.json`（请勿放入 Git 仓库）：

```bash
roon-companion scan-hall /path/to/Classical --output ~/.local/state/roon-companion/hall_catalogue.json
CONCERT_HALL_ENABLED=true CONCERT_CATALOGUE=~/.local/state/roon-companion/hall_catalogue.json roon-companion
```

可选择 Roon 音区或「本机」，从整张专辑或指定曲目开始播放。本机播放需要浏览器支持相应的音频格式，且 `music_root` 必须与扫描目录一致。旧目录文件缺少相对路径时，请重新运行 `scan-hall`。启用令牌后，音频请求的 URL 会携带令牌，请勿分享。

只读扫描 Roon 曲库中缺失的艺术家、作曲家与专辑图片：

```bash
python tools/roon_image_audit.py --output roon_live_audit.json
```

---

## 架构概览

```text
src/roon_companion/
├── app.py                  # FastAPI 路由、WebSocket 推送、设置 API、鉴权中间件、封面代理
├── ai_client.py            # 统一 AI 适配层（OpenAI 兼容 / Anthropic / Gemini）与短时熔断
├── music_catalog.py        # 8 平台在线音乐库检索与深度链接适配器
├── settings_manager.py     # 线程安全 0600 运行配置存储、密钥脱敏与 SSRF/防外泄校验
├── library.py              # Roon 录音索引和稍后听匹配
├── smart_dj.py             # 本地排单、候选排序及显式保存
├── track_art.py            # 单曲内嵌封面
├── bridge.py               # 线程安全 Roon API 桥接、0600 令牌存储、睡眠定时与闹钟调度
├── config.py               # 显式 JSON + 环境变量配置加载与校验
├── hall.py                 # 可选音乐厅路由、版本对比卡、双方案排单与 scan-hall CLI
├── lyric_editing.py        # 歌词候选、校时、更正、恢复和翻译
├── file_transactions.py   # 原子曲库写入、回退日志和 SMB 文件锁回退
├── recording.py           # 曲目标题匹配和时长查找
├── lyrics_db.py            # SQLite 索引、内嵌/LRC/在线歌词、红心收藏、闹钟与播放历史
├── classical_search.py     # 中英双语古典作品与作曲家检索引擎
├── smart_radio.py          # 6 维离线专辑亲和度续播引擎
├── radio_playlists.py      # 12 个原生 Roon .m3u8 电台歌单生成器
├── daily_album.py          # 每日一碟导赏与本地音频母带取证
├── taste_analyzer.py       # 听歌品味走势分析与库外新碟挖掘
├── companion_features.py   # 录音规格、沙箱随碟册、三步馆藏漫游、器乐线索与本周三线索
└── static/
    ├── index.html          # 主控台（严守 ES2018，深浅双色，桌面/iPad/手机自适应）
    ├── display.html        # OLED 黑胶转盘与远距双语歌词副屏
    ├── playback-state.js    # 播放状态、进度和音乐厅队列
    ├── volume-controls.js   # 触控音量调节与请求合并
    ├── active-guide.js      # 导聆与录音对比卡
    ├── assets.js            # 鉴权媒体地址和队列渲染辅助
    ├── lyric-timing.js      # 两端共用的同步歌词定位
    └── live_radio_stations.json
```

---

## 本地开发与发布门禁

```bash
python -m pip install -e '.[dev]'
python tools/privacy_scan.py
ruff check .
python -m compileall -q src tests tools
node --test tests/*.test.cjs
python tools/check_browser.py
python -m pytest -q
```

`tools/privacy_scan.py` 会同时扫描当前工作区与**全部可达 Git 历史对象及提交信息**，对私人路径、私网 IP 字面量、凭据、音频/数据库文件及运行状态目录一律拒止（仅放行经审计的 `docs/screenshots/*.png` 合成演示截图）。

---

> 独立开源社区项目，采用 **GPL-2.0-or-later** 协议，与 Roon Labs 无任何隶属关系。  
> 配套曲库整理工具：[xqdwww/music-library-organizer](https://github.com/xqdwww/music-library-organizer) · 另见 [docs/provenance.md](docs/provenance.md)、[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)、[SECURITY.md](SECURITY.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
