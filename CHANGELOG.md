# 更新日志

本文件记录本插件的重要变更，版本号遵循语义化版本。

## [1.3.0] - 2026-08-09

### 新增
- 以图搜图在 aiocqhttp（OneBot v11）平台上**优先复用原始上报中的 QQ 图片直链**，免去图床上传：框架 v4.26.0 起入站图片的 `Image.url` 会被预处理改写为本地路径，但 OneBot 原始事件（当前消息的 `raw_message`、被引用消息的 `get_msg` 返回）里仍保留平台直链。现按「当前消息原始段 → 被引用消息原始段」顺序提取，兼容消息段 dict 数组与 CQ 码字符串两种上报格式（CQ 码值做 HTML 反转义）。
- 提取范围包含 `image`（普通图片）与 `mface`（商城表情）两类消息段——商城表情此前无法参与以图搜图，现在可以直接检索。
- 提取失败（非 aiocqhttp 平台 / 原始段无直链 / `get_msg` 异常）时自动回退到原有「还原字节 → 上传图床」路径，行为完全向后兼容；QQ 直链带 rkey 有时效，但以图搜图只需链接短暂存活，足够使用。

## [1.2.0] - 2026-08-04

### 新增
- 以图搜图新增 **SauceNAO 附加引擎**（官方 JSON API，`output_type=2`）：Google Lens 始终为默认引擎；开启 `saucenao.enabled` 后两引擎**并发**检索，两组结果合并交给 LLM 交叉印证。SauceNAO 擅长二次元/插画溯源，可精确到 pixiv 作品、danbooru 条目、番剧出处（含集数/时间点索引）等；结果按相似度降序，自动丢弃低于服务端 `minimum_similarity` 阈值的不可信条目。配套配置：
  - `saucenao.enabled`：是否启用附加引擎，默认关闭（行为与旧版完全一致）；
  - `api_keys.saucenao_api_key`：SauceNAO API Key，留空则以游客额度调用（限制更严）；
  - `saucenao.hide`（0-3）：成人内容过滤等级，按 API 返回的 `hidden` 标记剔除整条结果；
  - `saucenao.dbs`：限定检索的索引编号列表（如 `5`=pixiv、`9`=danbooru），留空检索全部索引（`db=999`）。
- 双引擎互不拖累：单引擎失败时仍返回另一引擎的结果，失败原因随 payload 的 `engine_errors` 字段一并交给 LLM。
- SauceNAO 走独立额度、不消耗 SerpApi；未配置 SerpApi Key 但启用了 SauceNAO 时，以图搜图退化为仅用 SauceNAO（文字搜图仍需 SerpApi Key）。

### 变更
- 未配置 SerpApi Key 时的启动警告文案更新，明确其影响范围为文字搜图与 Google Lens 以图搜图。

## [1.1.1] - 2026-07-02

### 移除
- 移除 `network.litterbox_time` 配置项：Litterbox 文件保留时长固定为 **1h**（硬编码）。以图搜图只需链接存活几分钟，1h 已绰绰有余，无需暴露为配置。旧配置文件中残留的该项会被自动忽略，无需手动清理。

## [1.1.0] - 2026-06-27

### 新增
- 图床可选：新增 `network.image_host`（`litterbox` / `uguu` / `catbox`）与 `network.litterbox_time`（`1h`/`12h`/`24h`/`72h`）。litterbox、uguu 为临时图床，更适合以图搜图，且对代理/机房 IP 更友好（Catbox 常按 IP 封禁上传，返回 `412 Invalid uploader`）。

### 修复
- 适配 AstrBot 主框架 **v4.26.0**（PR #8764「统一媒体引用处理」）：该版本起，预处理阶段会把入站图片落地为本地临时文件并改写 `Image.url`/`Image.file`，导致**以图搜图取不到图片直链**。现改为通过框架的 `Image.convert_to_base64()` 还原图片字节后上传图床，恢复以图搜图。向下兼容旧版框架——图片本身是公网直链时仍直接复用，不下载、不上传。

### 变更
- 界面语言 `region.hl` 默认值由 `en` 改为 `zh-cn`。
- 默认图床由 Catbox 改为 **Litterbox**（临时、默认 1h；对代理/机房 IP 更友好，以图搜图只需链接短暂存活即可）。

### 移除
- 移除 `network.allow_local_file_access` 配置项：改用框架解析器取图后该开关已对主路径失效。本地/临时图片的读取与上传现统一由 `network.allow_image_upload` 把关——关闭即不读取、不上传任何非公网图片。
