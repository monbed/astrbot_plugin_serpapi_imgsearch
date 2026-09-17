"""SauceNAO 以图搜图引擎：官方 JSON API（output_type=2）封装与结果解析。

作为 Google Lens 之外的可选附加引擎（擅长二次元/插画溯源），不走 SerpApi Key。
API 文档：https://saucenao.com/user.php?page=search-api
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import aiohttp

from astrbot.api import logger

from .image_utils import HTTP_TIMEOUT_SECONDS, HttpService

SAUCENAO_API_URL = "https://saucenao.com/search.php"

# 各索引的 data 字段差异很大（pixiv 有 title/member_name，booru 有 creator/material，
# 番剧索引有 source/est_time 等），按优先级挑一个可读的标题/作者字段。
_TITLE_KEYS = ("title", "source", "material", "eng_name", "jp_name")
_AUTHOR_KEYS = (
    "member_name",
    "creator",
    "author_name",
    "author",
    "twitter_user_handle",
    "pawoo_user_display_name",
    "user_name",
    "company",
)


class SauceNaoError(Exception):
    """SauceNAO 调用失败（鉴权失败、额度耗尽、服务端错误等）。"""


@dataclass
class SauceNaoResultItem:
    """单个 SauceNAO 结果项。"""

    similarity: float
    index_name: str
    title: str
    author: str
    urls: list[str]
    thumbnail: str = ""  # header.thumbnail：SauceNAO 侧缓存的结果缩略图，用于视觉比对


def _pick_str(data: dict, keys: tuple[str, ...]) -> str:
    """按优先级从 data 中取第一个非空字段（列表值合并为字符串）。"""
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            value = " / ".join(str(v) for v in value if v)
        if value:
            return str(value)
    return ""


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def saucenao_search(
    http: HttpService,
    api_key: str,
    image_url: str,
    max_results: int,
    hide: int = 0,
    dbs: list[int] | None = None,
) -> list[SauceNaoResultItem]:
    """通过 SauceNAO JSON API 做反向图片检索，返回按相似度降序的结果列表。

    image_url 须为公网 URL；api_key 可为空（游客额度，限制更严）；
    hide(0-3) 控制 R18 结果过滤（API 只标记 hidden 字段，此处据其剔除整条结果）；
    dbs 为限定检索的索引编号列表，空则检索全部索引（db=999）。
    低于服务端 minimum_similarity 的结果视为不可信，直接丢弃。
    调用失败抛出 SauceNaoError。
    """
    if not image_url.startswith(("http://", "https://")):
        logger.warning("[serpapi_imgsearch] saucenao 仅支持公网 URL 图片")
        return []

    max_results = max(1, max_results)
    # 过滤（hidden / 低相似度）会损耗条目，多要一些再客户端截断
    params: list[tuple[str, str]] = [
        ("output_type", "2"),
        ("numres", str(max(max_results, 8))),
        ("hide", str(min(max(hide, 0), 3))),
        ("url", image_url),
    ]
    if api_key:
        params.append(("api_key", api_key))
    if dbs:
        params.extend(("dbs[]", str(int(n))) for n in dbs)
    else:
        params.append(("db", "999"))

    session = await http.session()
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
    try:
        async with session.get(
            SAUCENAO_API_URL,
            params=params,
            headers={"User-Agent": http.user_agent},
            timeout=timeout,
            proxy=http.proxy_url,
        ) as resp:
            status = resp.status
            text = await resp.text()
    except asyncio.TimeoutError as e:
        raise SauceNaoError("SauceNAO 请求超时") from e
    except aiohttp.ClientError as e:
        raise SauceNaoError(f"SauceNAO 网络错误：{e}") from e

    if status == 429:
        raise SauceNaoError("搜索额度或频率超限（HTTP 429），请稍后再试")
    if status == 403:
        raise SauceNaoError("API Key 无效或被拒绝（HTTP 403）")

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise SauceNaoError(f"SauceNAO 返回非 JSON (HTTP {status}): {text[:160]}") from e
    if not isinstance(data, dict):
        raise SauceNaoError(f"SauceNAO 返回格式异常 (HTTP {status})")

    header = data.get("header") or {}
    api_status = int(_safe_float(header.get("status"), 0))
    results_raw = data.get("results") or []
    # status<0 客户端错误（Key 无效/额度耗尽等），>0 服务端错误但可能仍带部分结果
    if not results_raw and api_status != 0:
        message = str(header.get("message") or f"status={api_status}").strip()
        raise SauceNaoError(f"SauceNAO 返回错误：{message}")

    logger.debug(
        "[serpapi_imgsearch] saucenao 剩余额度: 30s 内 "
        f"{header.get('short_remaining')} 次 / 24h 内 {header.get('long_remaining')} 次"
    )

    min_similarity = _safe_float(header.get("minimum_similarity"), 0.0)
    items: list[SauceNaoResultItem] = []
    for res in results_raw:
        if not isinstance(res, dict):
            continue
        res_header = res.get("header") or {}
        res_data = res.get("data") or {}
        # hide 参数只置位 hidden 字段而不删结果，按其剔除（站点侧也不会展示这些图）
        if int(_safe_float(res_header.get("hidden"), 0)):
            continue
        similarity = _safe_float(res_header.get("similarity"), 0.0)
        if similarity < min_similarity:
            continue
        urls = [u for u in (res_data.get("ext_urls") or []) if isinstance(u, str)]
        index_name = str(res_header.get("index_name", ""))
        title = _pick_str(res_data, _TITLE_KEYS)
        if not (urls or title):
            continue
        thumbnail = str(res_header.get("thumbnail") or "").strip()
        items.append(
            SauceNaoResultItem(
                similarity=similarity,
                index_name=index_name,
                title=title,
                author=_pick_str(res_data, _AUTHOR_KEYS),
                urls=urls,
                thumbnail=thumbnail if thumbnail.startswith("http") else "",
            )
        )

    items.sort(key=lambda item: item.similarity, reverse=True)
    items = items[:max_results]
    logger.info(f"[serpapi_imgsearch] saucenao 返回 {len(items)} 条可信结果")
    return items


def items_to_dicts(items: list[SauceNaoResultItem]) -> list[dict]:
    """把结果列表序列化为交给 LLM 的字典列表（payload 组装在 main 中统一完成）。"""
    return [
        {
            "index": idx,
            "similarity": f"{item.similarity:.1f}%",
            "database": item.index_name,
            "title": item.title,
            "author": item.author,
            "urls": item.urls,
        }
        for idx, item in enumerate(items, start=1)
    ]
