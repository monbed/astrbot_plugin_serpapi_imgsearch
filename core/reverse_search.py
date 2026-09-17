"""以图搜图：SerpApi(google_lens) 反向检索 + 结果格式化为结构化 JSON 交 LLM 展示。"""

from __future__ import annotations

from dataclasses import dataclass

from astrbot.api import logger

from .serpapi_client import SerpApiClient


@dataclass
class SearchResultItem:
    """单个以图搜图结果项。

    thumbnail 为 Google 缓存的缩略图直链（gstatic，小图、稳定），image 为原站大图直链；
    两者都用于拼对比图做视觉比对（缩略图优先，不可达时退回原站图）。
    exact 为 SerpApi 标记的 ``exact_matches``（Google 认定为同一张图；缺省为 null）。
    """

    title: str
    url: str
    source: str = ""
    thumbnail: str = ""
    image: str = ""
    exact: bool = False

    @property
    def preview_urls(self) -> list[str]:
        """可用于视觉比对的图片直链，按优先级排列。"""
        return [u for u in (self.thumbnail, self.image) if u]


async def google_lens_search(
    client: SerpApiClient,
    image_url: str,
    max_results: int,
    hl: str,
    gl: str = "",
    safe_search: bool = False,
) -> list[SearchResultItem]:
    """通过 SerpApi google_lens 引擎做反向图片检索，返回结果列表。

    image_url 须为公网 URL；max_results 截断返回数；hl 为界面语言，gl 为地区（映射到
    Lens 的 ``country`` 参数）。safe_search=False 时传 ``safe=off``：Google 默认会对
    "疑似成人内容"的缩略图打码（连 SFW 插画也常被误伤），打码后的缩略图无法用于视觉比对。
    SerpApi 出错时由 client 抛出 SerpApiError。
    """
    if not image_url.startswith(("http://", "https://")):
        logger.warning("[serpapi_imgsearch] google_lens 仅支持公网 URL 图片")
        return []

    params = {
        "url": image_url,
        "hl": hl,
        "country": gl,
        "safe": "active" if safe_search else "off",
    }
    data = await client.get("google_lens", params)

    results: list[SearchResultItem] = []
    for match in (data.get("visual_matches") or [])[: max(1, max_results)]:
        title = match.get("title", "")
        link = match.get("link", "")
        if not title or not link:
            continue
        thumbnail = str(match.get("thumbnail") or "").strip()
        image = str(match.get("image") or "").strip()
        results.append(
            SearchResultItem(
                title=title,
                url=link,
                source=match.get("source", ""),
                thumbnail=thumbnail if thumbnail.startswith("http") else "",
                image=image if image.startswith("http") else "",
                exact=bool(match.get("exact_matches")),
            )
        )

    logger.info(f"[serpapi_imgsearch] google_lens 返回 {len(results)} 条结果")
    return results


def items_to_dicts(items: list[SearchResultItem]) -> list[dict]:
    """把结果列表序列化为交给 LLM 的字典列表（payload 组装在 main 中统一完成）。"""
    return [
        {
            "index": idx,
            "title": item.title,
            "url": item.url,
            "source": item.source,
            "exact_matches": item.exact,
        }
        for idx, item in enumerate(items, start=1)
    ]
