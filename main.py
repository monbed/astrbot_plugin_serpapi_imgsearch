"""AstrBot SerpApi 搜图插件：仅注册两个 LLM 函数工具。

- ``pic_search``：文字搜图，SerpApi(google_images) 抓候选图 → VLM 淘汰赛选优 → 直接发图。
- ``reverse_image_search``：以图搜图，取消息中的图 → 转公网 URL → Google Lens 反向检索
  （可选 SauceNAO 并发）→ 引擎可信度（SauceNAO 相似度阈值 / Lens exact_matches）打底，
  灰色地带候选再与原图拼对比图交 VLM 补充判定 → 归纳为 confirmed / suspected / no_match
  三级结论交 LLM 呈现；只有 no_match 才降级为纯视觉辨识。

不注册指令、不做被动监听；错误统一以 ``error: ...`` 字符串返回给 LLM，不抛出。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star

from .core.composer import download_image
from .core.forward_search import fetch_image_urls, run_tournament
from .core.image_utils import (
    HttpService,
    extract_image_from_event,
    extract_onebot_image_url,
)
from .core.reverse_search import google_lens_search
from .core.reverse_search import items_to_dicts as lens_items_to_dicts
from .core.saucenao import items_to_dicts as saucenao_items_to_dicts
from .core.saucenao import saucenao_search
from .core.serpapi_client import SerpApiClient, SerpApiError
from .core.verify import (
    DEFAULT_SAUCENAO_EXACT_SIMILARITY,
    DEFAULT_SAUCENAO_SIMILAR_SIMILARITY,
    ENGINE_LENS,
    ENGINE_SAUCENAO,
    METHOD_ENGINE,
    METHOD_ENGINE_VLM,
    VERDICT_CONFIRMED,
    VERDICT_NO_MATCH,
    VERDICT_SUSPECTED,
    VerifyOutcome,
    engine_matches,
    summarize,
    verify_results,
)
from .core.vlm import (
    VLM_IMAGE_FORMATS,
    describe_image,
    normalize_image_format,
)


class SerpApiImageSearchPlugin(Star):
    """SerpApi 搜图 / 以图搜图工具集（仅 llm_tool 触发）。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = self._config_to_dict(config)

        # 网络配置（代理 / UA / 权限开关 / 图床）封装进 HttpService，随插件实例持有
        network = self._get_nested("network", default={}) or {}
        self.http = HttpService(
            proxy_url=network.get("proxy_url", ""),
            user_agent=network.get("user_agent", ""),
            allow_image_upload=network.get("allow_image_upload", True),
            image_host=network.get("image_host", "litterbox"),
        )

        # 共享 SerpApi 客户端（搜图与以图搜图共用）
        keys = self._get_nested("api_keys", "serpapi_keys", default=[])
        if isinstance(keys, str):
            keys = [keys]
        elif not isinstance(keys, list):
            keys = []
        self.client = SerpApiClient(keys, self.http)

        # 文字搜图配置
        self.vlm_provider_id = str(self.config.get("vlm_provider_id") or "").strip()
        raw_vlm_image_format = self.config.get("vlm_image_format")
        self.vlm_image_format = normalize_image_format(raw_vlm_image_format)
        if (
            raw_vlm_image_format is not None
            and str(raw_vlm_image_format).strip()
            and str(raw_vlm_image_format).strip().lower() not in VLM_IMAGE_FORMATS
        ):
            logger.warning(
                f"[serpapi_imgsearch] 未知的 vlm_image_format 配置 {raw_vlm_image_format!r}，"
                f"已回退为默认值 {self.vlm_image_format!r}。"
            )
        # 拼图为 4 列网格，batch_size 过大会生成超大图片，钳制上限
        self.batch_size = min(self._safe_int(self.config.get("batch_size"), 16), 64)
        self.default_scrape_count = self._safe_int(
            self.config.get("default_scrape_count"), 16
        )

        # 以图搜图配置
        self.max_results = self._safe_int(self.config.get("max_results"), 5)
        self.lens_safe_search = bool(self.config.get("lens_safe_search", False))
        verify_cfg = self._get_nested("reverse_verify", default={}) or {}
        self.visual_verify = bool(verify_cfg.get("enabled", True))
        self.send_comparison = bool(verify_cfg.get("send_comparison", False))
        self.skip_vlm_when_confirmed = bool(
            verify_cfg.get("skip_vlm_when_confirmed", True)
        )
        saucenao_cfg = self._get_nested("saucenao", default={}) or {}
        self.saucenao_enabled = bool(saucenao_cfg.get("enabled", False))
        self.saucenao_api_key = str(
            self._get_nested("api_keys", "saucenao_api_key", default="") or ""
        ).strip()
        try:
            hide = int(saucenao_cfg.get("hide", 0))
        except (TypeError, ValueError):
            hide = 0
        self.saucenao_hide = min(max(hide, 0), 3)
        # 相似度阈值：exact ≥ similar，越界或非法值回退默认
        self.saucenao_exact_similarity = self._safe_percent(
            saucenao_cfg.get("exact_similarity"), DEFAULT_SAUCENAO_EXACT_SIMILARITY
        )
        self.saucenao_similar_similarity = self._safe_percent(
            saucenao_cfg.get("similar_similarity"), DEFAULT_SAUCENAO_SIMILAR_SIMILARITY
        )
        if self.saucenao_similar_similarity > self.saucenao_exact_similarity:
            logger.warning(
                "[serpapi_imgsearch] saucenao.similar_similarity 高于 exact_similarity，"
                "已按 exact 阈值取齐。"
            )
            self.saucenao_similar_similarity = self.saucenao_exact_similarity
        self.saucenao_dbs: list[int] = []
        for value in saucenao_cfg.get("dbs") or []:
            try:
                self.saucenao_dbs.append(int(value))
            except (TypeError, ValueError):
                logger.warning(
                    f"[serpapi_imgsearch] saucenao.dbs 中的无效索引编号已忽略: {value!r}"
                )

        # 搜索地区/语言（地区默认美国，界面语言默认 zh-cn）
        self.gl = str(self._get_nested("region", "gl", default="us") or "us").strip()
        self.hl = str(self._get_nested("region", "hl", default="zh-cn") or "zh-cn").strip()

        if not self.client.has_keys():
            logger.warning(
                "[serpapi_imgsearch] 未配置 SerpApi Key（api_keys.serpapi_keys），"
                "文字搜图与 Google Lens 以图搜图不可用。"
            )
        if self.saucenao_enabled and not self.saucenao_api_key:
            logger.info(
                "[serpapi_imgsearch] 已启用 SauceNAO 附加引擎但未配置 API Key"
                "（api_keys.saucenao_api_key），将以游客额度调用（限制更严）。"
            )

    # ------------------------------------------------------------------ #
    # 配置辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _config_to_dict(config: Any) -> dict:
        """把 AstrBotConfig 转为普通 dict（AstrBotConfig 本身即 dict 子类）。"""
        try:
            return dict(config)
        except (TypeError, ValueError):
            logger.warning("[serpapi_imgsearch] 无法解析配置对象，使用空配置")
            return {}

    def _get_nested(self, *keys: str, default: Any = None) -> Any:
        """读取嵌套配置值。"""
        value: Any = self.config
        for key in keys:
            if isinstance(value, dict):
                value = value.get(key)
            else:
                return default
            if value is None:
                return default
        return value

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        try:
            n = int(value)
            return n if n > 0 else default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_percent(value: Any, default: float) -> float:
        """解析 0-100 的百分比阈值，非法或越界回退默认。"""
        try:
            n = float(value)
        except (TypeError, ValueError):
            return default
        return n if 0 <= n <= 100 else default

    def _get_vlm_provider(self, event: AstrMessageEvent):
        """获取用于选图的视觉模型 Provider。

        优先用配置的 vlm_provider_id，否则用当前会话的对话模型（需支持图片输入）。
        """
        if self.vlm_provider_id:
            provider = self.context.get_provider_by_id(self.vlm_provider_id)
            if provider:
                return provider
            logger.warning(
                f"[serpapi_imgsearch] 未找到 ID 为 '{self.vlm_provider_id}' 的 Provider，"
                "回退到当前会话默认模型。"
            )
        return self.context.get_using_provider(umo=event.unified_msg_origin)

    # ------------------------------------------------------------------ #
    # LLM 工具 1：文字搜图并发图
    # ------------------------------------------------------------------ #
    @filter.llm_tool(name="pic_search")
    async def pic_search(self, event: AstrMessageEvent, query: str = "") -> str:
        """根据关键词搜索一张最匹配的图片，并直接发送给用户。

        Args:
            query(string): 要搜索的图片关键词。
        """
        if not self.client.has_keys():
            return (
                "error: 未配置 SerpApi API Key。请在 AstrBot 管理面板的本插件配置 "
                "api_keys.serpapi_keys 中填写后重试。"
            )

        query = (query or "").strip()
        if not query:
            return "error: query（搜索关键词）不能为空。"

        # 抓取数量完全由面板配置决定（仅做安全上限钳制），不接受 LLM 指定
        scrape_count = max(1, min(self.default_scrape_count, 200))

        vlm_provider = self._get_vlm_provider(event)
        if not vlm_provider:
            return (
                "error: 未找到可用的视觉模型(VLM)。请在插件配置 vlm_provider_id 指定一个"
                "支持图片输入的模型，或为当前会话配置多模态模型。"
            )

        try:
            image_urls = await fetch_image_urls(
                self.client, query, scrape_count, self.hl, self.gl
            )
        except SerpApiError as e:
            return f"error: 搜索图片失败：{e}"
        except Exception as e:  # noqa: BLE001
            logger.error(f"[serpapi_imgsearch] google_images 抓取异常: {e}", exc_info=True)
            return f"error: 搜索图片失败：{e}"

        if not image_urls:
            return f"未找到与「{query}」相关的图片，建议调整关键词后重试。"

        try:
            winner_url = await run_tournament(
                image_urls,
                query,
                vlm_provider,
                self.http,
                self.batch_size,
                image_format=self.vlm_image_format,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[serpapi_imgsearch] VLM 淘汰赛异常: {e}", exc_info=True)
            return f"error: 筛选图片时出错：{e}"

        if not winner_url:
            return "筛选过程没有产生最终结果，请调整描述或关键词后重试。"

        final_bytes = await download_image(winner_url, self.http)
        if not final_bytes:
            return f"无法下载最终选定的图片：{winner_url}"

        try:
            await event.send(event.chain_result([Image.fromBytes(final_bytes)]))
        except Exception as e:  # noqa: BLE001
            logger.error(f"[serpapi_imgsearch] 发送图片失败: {e}", exc_info=True)
            return f"error: 发送图片失败：{e}"

        return "已成功为用户找到并发送了最匹配的图片。"

    # ------------------------------------------------------------------ #
    # LLM 工具 2：以图搜图
    # ------------------------------------------------------------------ #
    @filter.llm_tool(name="reverse_image_search")
    async def reverse_image_search(
        self, event: AstrMessageEvent, image_url: str = ""
    ) -> str:
        """反向检索图片的出处、来源、作者或所属作品，并已用视觉模型把候选图与原图逐一比对，返回 confirmed/suspected/no_match 结论。收到识图/以图搜图/找出处需求时应首先调用本工具，不要先凭自身视觉猜测。

        Args:
            image_url(string): 可选。待检索图片的公网 http/https 直链；留空则自动取当前或被引用消息中的图片。
        """
        # Google Lens 始终是默认引擎；启用 SauceNAO 后两引擎并发检索。
        # 未配置 SerpApi Key 但启用了 SauceNAO 时，退化为仅用 SauceNAO。
        use_lens = self.client.has_keys()
        use_saucenao = self.saucenao_enabled
        if not use_lens and not use_saucenao:
            return (
                "error: 未配置 SerpApi API Key。请在 AstrBot 管理面板的本插件配置 "
                "api_keys.serpapi_keys 中填写（或启用 SauceNAO 附加引擎）后重试。"
            )

        # 原图组件：既用于取公网 URL 兜底，也用于还原字节做视觉比对
        image_comp = extract_image_from_event(event)

        image_url = (image_url or "").strip()
        if image_url.startswith(("http://", "https://")):
            http_url = image_url
        else:
            # aiocqhttp 上优先复用 OneBot 原始上报里的 QQ 图片直链（含商城表情），免图床上传
            http_url = await extract_onebot_image_url(event)
            if http_url:
                logger.info(
                    f"[serpapi_imgsearch] 使用 OneBot 原始上报中的图片直链: {http_url}"
                )
        if not http_url:
            if image_comp is None:
                return (
                    "error: 未在消息中找到图片。请提示用户直接发送一张图片，"
                    "或引用一条包含图片的消息后再试。"
                )
            http_url = await self.http.get_public_url_for_image(image_comp)
            if not http_url:
                # 拿不到公网链接就无法检索，但原图字节仍在，直接走无结果降级（插件自行视觉辨识）
                payload = await self._build_no_match_payload(
                    event,
                    image_comp,
                    "",
                    "无法获取图片的公网链接（图床上传被禁用或失败），未能发起反向检索",
                    {},
                )
                return json.dumps(payload, ensure_ascii=False)

        tasks: dict[str, Any] = {}
        if use_lens:
            tasks[ENGINE_LENS] = google_lens_search(
                self.client,
                http_url,
                self.max_results,
                self.hl,
                self.gl,
                self.lens_safe_search,
            )
        if use_saucenao:
            tasks[ENGINE_SAUCENAO] = saucenao_search(
                self.http,
                self.saucenao_api_key,
                http_url,
                self.max_results,
                self.saucenao_hide,
                self.saucenao_dbs,
            )

        results = await asyncio.gather(*tasks.values(), return_exceptions=True)

        lens_items: list = []
        sauce_items: list = []
        errors: dict[str, str] = {}
        for engine, result in zip(tasks.keys(), results):
            if isinstance(result, BaseException):
                logger.error(f"[serpapi_imgsearch] {engine} 检索失败: {result}")
                errors[engine] = str(result)
            elif engine == ENGINE_LENS:
                lens_items = result
            else:
                sauce_items = result

        if not lens_items and not sauce_items:
            reason = (
                "各引擎均未返回结果"
                if not errors
                else "引擎调用失败：" + "；".join(f"{k}: {v}" for k, v in errors.items())
            )
            payload = await self._build_no_match_payload(
                event, image_comp, http_url, reason, errors
            )
            return json.dumps(payload, ensure_ascii=False)

        # 核验：引擎可信度（SauceNAO 相似度阈值 / Lens exact_matches）打底，
        # 灰色地带条目再拼「原图 | 候选缩略图」对比图交 VLM 补充判定
        if self.visual_verify:
            original_bytes = await self._get_original_bytes(image_comp, http_url)
            outcome = await verify_results(
                original_bytes,
                lens_items,
                sauce_items,
                self._get_vlm_provider(event),
                self.http,
                self.saucenao_exact_similarity,
                self.saucenao_similar_similarity,
                self.skip_vlm_when_confirmed,
                image_format=self.vlm_image_format,
            )
        else:
            outcome = VerifyOutcome(
                matches=engine_matches(
                    lens_items,
                    sauce_items,
                    self.saucenao_exact_similarity,
                    self.saucenao_similar_similarity,
                ),
                method=METHOD_ENGINE,
                note="已在配置中关闭视觉核验，仅按引擎自带可信度判定",
            )
        if outcome.note:
            logger.info(f"[serpapi_imgsearch] 核验说明：{outcome.note}")

        if self.send_comparison and outcome.comparison_image:
            try:
                await event.send(
                    event.chain_result([Image.fromBytes(outcome.comparison_image)])
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[serpapi_imgsearch] 发送对比图失败: {e}")

        payload = self._build_reverse_payload(lens_items, sauce_items, errors, outcome)
        if payload["verdict"] == VERDICT_NO_MATCH:
            # 有结果但全部无关/无法核验：与无结果路径一样，由插件先做视觉辨识再交 LLM 转述
            payload["visual_analysis"] = await self._fallback_visual_analysis(
                event, image_comp, http_url
            )
            payload["instruction"] += self._no_tools_instruction(payload["visual_analysis"])
        return json.dumps(payload, ensure_ascii=False)

    async def _get_original_bytes(
        self, image_comp: Image | None, http_url: str
    ) -> bytes | None:
        """还原原图字节：优先消息组件（本地临时文件/内联），否则按公网直链下载。"""
        data = await self.http.get_image_bytes(image_comp)
        if data:
            return data
        if not http_url:
            return None
        return await download_image(http_url, self.http)

    async def _fallback_visual_analysis(
        self, event: AstrMessageEvent, image_comp: Image | None, http_url: str
    ) -> str:
        """检索无果时的降级：插件自行调用 VLM 对原图做视觉辨识；不可用返回空串。"""
        provider = self._get_vlm_provider(event)
        if provider is None:
            logger.info("[serpapi_imgsearch] 无可用视觉模型，降级辨识交由对话模型自行完成")
            return ""
        original_bytes = await self._get_original_bytes(image_comp, http_url)
        if not original_bytes:
            logger.warning("[serpapi_imgsearch] 无法读取原图字节，跳过降级视觉辨识")
            return ""
        return await describe_image(
            original_bytes, provider, image_format=self.vlm_image_format
        )

    @staticmethod
    def _no_tools_instruction(visual_analysis: str) -> str:
        """no_match 结论下追加给 LLM 的硬性收尾指令：禁止再调用任何工具，直接作答。"""
        source = (
            "visual_analysis 字段是视觉模型对原图的辨识结果，请以它为依据组织回复"
            "（可精简措辞，不要添加其中没有的角色名/作品名/作者名）"
            if visual_analysis
            else "请用你自身的多模态视觉能力分析原图的画面内容、风格、画面内文字，"
            "只在有明确视觉依据时给出可能的角色/作品/作者并标注把握程度"
        )
        return (
            "【必须遵守】反向图片检索流程已全部结束，结论是未找到来源。"
            "现在立即向用户给出最终答复，不要再调用任何工具——包括但不限于网页搜索、网页提取、"
            "再次调用 reverse_image_search 或其他搜图/识图工具——这些操作对本任务没有帮助，"
            "也不会得到更多信息。"
            f"{source}。回复格式：先一句话坦诚说明反向检索未命中，再用纯文本分条给出视觉辨识，"
            "最后如有推测须注明是推测。"
        )

    async def _build_no_match_payload(
        self,
        event: AstrMessageEvent,
        image_comp: Image | None,
        http_url: str,
        reason: str,
        errors: dict[str, str],
    ) -> dict:
        """各引擎均无结果（或全部失败）时的 payload：与正常路径同构，verdict 固定 no_match。"""
        visual_analysis = await self._fallback_visual_analysis(event, image_comp, http_url)
        payload: dict = {
            "success": not errors,
            "verdict": VERDICT_NO_MATCH,
            "verify_method": "none",
            "reason": reason,
            "visual_analysis": visual_analysis,
        }
        if errors:
            payload["engine_errors"] = errors
        payload["instruction"] = (
            f"以图搜图未找到匹配结果（{reason}）。"
            + self._no_tools_instruction(visual_analysis)
        )
        return payload

    @staticmethod
    def _build_reverse_payload(
        lens_items: list,
        sauce_items: list,
        errors: dict[str, str],
        outcome: VerifyOutcome,
    ) -> dict:
        """合并各引擎结果与视觉核验判定为交给 LLM 的结构化 payload（不主动发送，交由 LLM 展示）。"""
        verdict = summarize(outcome.matches)
        payload: dict = {
            "success": True,
            "verdict": verdict,
            "verify_method": outcome.method,
        }
        if outcome.note:
            payload["verify_note"] = outcome.note

        engine_notes: list[str] = []
        if lens_items:
            items = lens_items_to_dicts(lens_items)
            for item in items:
                item["match"] = outcome.matches.get((ENGINE_LENS, item["index"]))
            payload[ENGINE_LENS] = {"count": len(items), "items": items}
            engine_notes.append("google_lens 为 Google Lens 网页匹配（标题+来源+链接）")
        if sauce_items:
            items = saucenao_items_to_dicts(sauce_items)
            for item in items:
                item["match"] = outcome.matches.get((ENGINE_SAUCENAO, item["index"]))
            payload[ENGINE_SAUCENAO] = {"count": len(items), "items": items}
            engine_notes.append(
                "saucenao 为 SauceNAO 相似度检索（similarity 为图像哈希级可信度，越高越可信）"
            )
        if errors:
            payload["engine_errors"] = errors

        method_note = (
            "match 字段以引擎自带可信度为准（SauceNAO 相似度达阈值 / Lens exact_matches 标记"
            "直接定级，不会被推翻），其余灰色地带条目由视觉模型对比原图与缩略图补充判定"
            if outcome.method == METHOD_ENGINE_VLM
            else "match 字段仅由引擎自带可信度得出（灰色地带条目未做视觉比对）"
        )
        common = (
            f"以下是以图搜图结果：{'；'.join(engine_notes)}。"
            f"每个条目的 match 取值：exact=同一张图，similar=同角色/同人物/同作品/同画师的相近图，"
            f"unrelated=无关，unverified=未能核验；{method_note}。"
            "请用纯文本向用户展示，标题 / 作者 / 来源 / 完整链接，"
            "请勿使用 Markdown 链接语法，直接输出完整 URL。"
        )
        if verdict == VERDICT_CONFIRMED:
            guidance = (
                "结论等级 confirmed：已找到与原图完全一致的条目（match=exact）。"
                "请以这些条目为准确认来源（作品名 / 作者 / 出处链接），"
                "unrelated 条目不要展示；无需再做视觉猜测。"
            )
        elif verdict == VERDICT_SUSPECTED:
            guidance = (
                "结论等级 suspected：没有完全一致的条目，但有 match=similar 的条目。"
                "请仅基于这些条目输出「疑似」的角色名 / 作品名 / 作者 / 来源，"
                "明确告知用户这是相似匹配而非同图；unrelated 条目不要展示。"
            )
        else:
            guidance = (
                "结论等级 no_match：候选条目均与原图无关或无法核验，unverified 条目不要当作结论。"
            )
        payload["instruction"] = f"{common}{guidance}"
        return payload

    async def terminate(self) -> None:
        """插件卸载 / 停用时关闭共享的 aiohttp 会话。"""
        await self.http.close()
        logger.info("[serpapi_imgsearch] 插件已停用。")
