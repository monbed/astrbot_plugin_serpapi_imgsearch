"""以图搜图：SerpApi(google_lens) 反向检索 + 结果格式化为结构化 JSON 交 LLM 展示。"""

from __future__ import annotations

from dataclasses import dataclass

from astrbot.api import logger

from .serpapi_client import SerpApiClient


@dataclass
class SearchResultItem:
    """单个以图搜图结果项。"""

    title: str
    url: str
    source: str = ""


async def google_lens_search(
    client: SerpApiClient,
    image_url: str,
    max_results: int,
    hl: str,
) -> list[SearchResultItem]:
    """通过 SerpApi google_lens 引擎做反向图片检索，返回结果列表。

    image_url 须为公网 URL；max_results 截断返回数；hl 为界面语言。
    SerpApi 出错时由 client 抛出 SerpApiError。
    """
    if not image_url.startswith(("http://", "https://")):
        logger.warning("[serpapi_imgsearch] google_lens 仅支持公网 URL 图片")
        return []

    data = await client.get("google_lens", {"url": image_url, "hl": hl})

    results: list[SearchResultItem] = []
    for match in (data.get("visual_matches") or [])[: max(1, max_results)]:
        title = match.get("title", "")
        link = match.get("link", "")
        if not title or not link:
            continue
        results.append(
            SearchResultItem(
                title=title,
                url=link,
                source=match.get("source", ""),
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
        }
        for idx, item in enumerate(items, start=1)
    ]
