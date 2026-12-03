# 更新日志

本文件记录本插件的重要变更，版本号遵循语义化版本。

## [1.5.1] - 2026-12-03

### 变更
- `vlm_image_format` 选 `temp_file` 时，临时图片改写到 AstrBot 的 `data/temp` 目录（此前写在系统临时目录），调用结束后照常删除。视觉模型的提供商如果限制可读取的目录，需要放行的是这个目录。

### 文档
- 补回 1.4.3 的记录，并更正 1.5.0 的记录（原先把 1.4.3 已有的 `vlm_image_format` 写成了新配置）。

## [1.5.0] - 2026-12-03

### 变更
- `vlm_image_format` 的默认值由 `data_uri` 改回 `base64`，即 1.4.2 及更早版本的行为：AstrBot 4.26.0 之前内置的 Claude / Gemini 提供商不识别 Data URI，默认用它会让这些环境下的视觉模型调用失败。已经保存过的配置不受影响；视觉模型的提供商不认 `base64://` 时，请手动改成 `data_uri` 或 `temp_file`。
- `metadata.yaml` 声明 `astrbot_version: ">=4.24.2"`：AstrBot 从这个版本起支持随插件提供 `skills/`。更早的 AstrBot 会拒绝加载本插件，并提示版本不满足要求。
- `metadata.yaml` 补充市场分类（`category: utility`）、搜索标签（`tags`）和问题反馈链接（`links.issues`）。

### 修复
- `data_uri` 与 `temp_file` 下图片无法解码时，不再把原始字节标成 JPEG 发给视觉模型，改为跳过这次调用；写临时文件失败时同样跳过。

## [1.4.3] - 2026-12-02

### 新增
- 新增配置项 `vlm_image_format`，支持在管理面板选择传给视觉模型（VLM）的图片引用格式：
  - `data_uri`（默认，推荐）：标准 `data:image/png;base64,...` / `data:image/jpeg;base64,...`，兼容 AstrBot ≥ 4.26.0 内置提供商与不识别 AstrBot 私有 `base64://` 协议的第三方后端（如 AGY）；
  - `temp_file`：落盘为 `.png`/`.jpg` 临时文件并传本地路径，调用结束后自动清理，兼容不支持 `data:` 的 AstrBot < 4.26.0 旧版 Claude/Gemini 提供商；
  - `base64`：沿用原 `base64://` 前缀，供仅认该写法的自定义后端使用。
- `data_uri` 与 `temp_file` 模式会自动将非 PNG/JPEG 的原图字节（如 WebP、GIF）经 Pillow 归一化为 PNG（含透明通道）或 JPEG，覆盖文字搜图（`select_from_collage`）、以图搜图对比核验（`verify_matches`）和无果降级辨识（`describe_image`）三处 VLM 调用。

## [1.4.2] - 2026-09-18

### 变更
- **检索无果时的降级由插件接管**：反向检索无结果、各引擎均失败、或候选全部无关（`no_match`）时，插件先用视觉模型对原图做一次溯源导向的辨识（画面内容 / 风格媒介 / 画面内文字逐字抄录 / 仅在有视觉依据时给出角色·作品·作者并标注把握程度），随结果以 `visual_analysis` 字段交给对话模型转述。此前只是一句"请改用你自身视觉能力"，模型常无视并继续调用网页搜索等工具。
- 无结果 / 引擎失败路径改为与正常路径**同构的 JSON**（`verdict: no_match`、`verify_method: none`、`reason`、`engine_errors`），不再返回口语化文本或 `error:` 前缀字符串。
- `no_match` 的 `instruction` 改为硬性禁令：明确列出不得再调用网页搜索、网页提取、再次搜图/识图，并给出固定回复格式。SKILL.md 同步：`no_match` 时禁止调用任何工具，名称核实步骤仅适用于 `confirmed` / `suspected`。
- 视觉模型不可用时只下达禁令，由对话模型自行看图。

## [1.4.1] - 2026-09-18

### 变更
- 引擎可信度已判出同图（SauceNAO 相似度达 `exact_similarity` 或 Lens `exact_matches`）时**跳过视觉比对**：此时结论已是 `confirmed`，VLM 只能给灰色地带条目补判、无法改变结论，却要多等一次多图调用（实测约 80 秒）。未进 VLM 的条目保持引擎下限（`similar` / `unverified`），`verify_note` 说明跳过原因。新配置 `reverse_verify.skip_vlm_when_confirmed`（默认开）可关闭此短路。

## [1.4.0] - 2026-09-18

### 新增
- 以图搜图新增**两层核验**，结论随 payload 返回给 LLM：
  1. **引擎可信度优先**：SauceNAO 的 `similarity` 是图像哈希级的量化可信度，达 `saucenao.exact_similarity`（默认 85%）直接判定 `exact`、达 `saucenao.similar_similarity`（默认 65%）至少判定 `similar`；Google Lens 带 `exact_matches` 标记的条目判定 `exact`。这些判定不依赖视觉模型，也不会被其推翻。
  2. **视觉模型补充判定**：仅把引擎尚未定为 `exact` 的候选缩略图与原图拼成「原图 | 编号候选网格」对比图，交视觉模型逐条判定 `exact` / `similar` / `unrelated`；视觉判定只能在引擎下限之上升级（如 `similar` → `exact`），或为无下限条目给出判定。
  - 归纳三级结论：`confirmed`（存在同图 → 直接确认来源）/ `suspected`（无同图但有相似 → 输出疑似名称 / 来源）/ `no_match`（全部无关或无法核验 → 才降级为 LLM 自身的视觉辨识）。
- 双引擎均适配：Google Lens 取 `visual_matches[].thumbnail`（gstatic 缩略图不可达时退回 `image` 原站大图）并携带 `exact_matches` 标记；SauceNAO 取 `results[].header.thumbnail`。每个结果条目新增 `match` 字段，Lens 条目另带 `exact_matches`。
- Google Lens 现默认传 `safe=off`，并把 `region.gl` 作为 `country` 参数传入：实测 Google 默认安全搜索会对「疑似」成人内容的缩略图打码，连 SFW 插画也常被误伤，打码后的缩略图无法用于视觉比对。新配置 `lens_safe_search`（默认关）可重新开启安全搜索；SauceNAO 的成人内容过滤仍由 `saucenao.hide` 控制。
- 视觉模型不可用（未配置 / 原图字节读取失败 / 缩略图全部下载失败 / VLM 调用失败）时，灰色地带条目保持引擎下限（`unverified` 或 `similar`），不影响引擎已定级的条目。payload 的 `verify_method`（`engine` / `engine+vlm`）与 `verify_note` 字段说明实际采用的判定方式。
- 新配置：`saucenao.exact_similarity`、`saucenao.similar_similarity`（相似度阈值，%）；`reverse_verify.enabled`（默认开，关闭则只按引擎可信度判定）、`reverse_verify.send_comparison`（默认关，开启后把对比图一并发到会话供用户自行核对）。
- `vlm_provider_id` 现同时用于以图搜图的视觉比对（留空仍用当前会话模型）。

### 变更
- **技能流程重排**：`skills/image-search/SKILL.md` 改为「第一步必须调用 `reverse_image_search` → 按 `verdict` 分流 → 仅 `no_match` 时降级为纯视觉辨识」，不再要求 LLM 先做视觉辨识（此前该步骤常被模型跳过或反客为主）。`reverse_image_search` 的工具描述同步强调应首先调用。
- payload 的 `instruction` 按结论等级给出差异化的呈现要求（confirmed 不再视觉猜测、suspected 明示为相似匹配、no_match 才做视觉推理）。
- 原图字节读取抽为 `HttpService.get_image_bytes()`，图床上传路径复用该逻辑。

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
