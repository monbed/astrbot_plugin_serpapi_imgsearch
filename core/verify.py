"""以图搜图结果核验：引擎自带可信度优先，灰色地带条目再拼对比图交 VLM 判定，得出结论等级。

判定分两层：
1. **引擎可信度（下限）**：SauceNAO 的 similarity 是基于图像哈希的量化可信度，
   ≥ exact 阈值直接定为 exact、≥ similar 阈值定为 similar；Google Lens 带
   exact_matches 标记的条目定为 exact。这些判定不依赖 VLM，也不会被 VLM 推翻。
2. **VLM 视觉比对（升级）**：只把尚未定为 exact 的候选缩略图与原图拼成对比图交 VLM，
   VLM 判定只能在引擎下限之上升级（similar → exact），或为无下限的条目给出判定
   （unverified → exact/similar/unrelated）。

结论三级（VERDICT_*）：
- confirmed：至少一条 exact → 确认来源；
- suspected：没有 exact 但有 similar → 输出疑似名称/来源；
- no_match：全部无关或无法核验 → 由 LLM 降级为纯视觉辨识。
"""

from __future__ import annotations

from dataclasses import dataclass

from astrbot.api import logger

from .composer import create_comparison_collage
from .image_utils import HttpService
from .reverse_search import SearchResultItem
from .saucenao import SauceNaoResultItem
from .vlm import (
    DEFAULT_VLM_IMAGE_FORMAT,
    MATCH_EXACT,
    MATCH_SIMILAR,
    MATCH_UNRELATED,
    verify_matches,
)

MATCH_UNVERIFIED = "unverified"

VERDICT_CONFIRMED = "confirmed"
VERDICT_SUSPECTED = "suspected"
VERDICT_NO_MATCH = "no_match"

# engine：仅引擎可信度（VLM 未参与或无需参与）；engine+vlm：引擎下限 + VLM 补充判定
METHOD_ENGINE = "engine"
METHOD_ENGINE_VLM = "engine+vlm"

# SauceNAO 相似度默认阈值：≥85% 基本可断定同图（哈希级匹配），≥65% 通常是同图的
# 重度裁剪/编辑版或同角色同画师的相近图；再低就与服务端 minimum_similarity 边缘重叠。
DEFAULT_SAUCENAO_EXACT_SIMILARITY = 85.0
DEFAULT_SAUCENAO_SIMILAR_SIMILARITY = 65.0

ENGINE_LENS = "google_lens"
ENGINE_SAUCENAO = "saucenao"

# 匹配等级强弱序（用于"VLM 只能升级不能降级"的合并规则）
_RANK = {MATCH_EXACT: 3, MATCH_SIMILAR: 2, MATCH_UNRELATED: 1, MATCH_UNVERIFIED: 0}


@dataclass
class Candidate:
    """参与视觉比对的候选：所属引擎 + 在该引擎结果里的 1-based 序号 + 按优先级排列的图片直链。"""

    engine: str
    index: int
    urls: list[str]


@dataclass
class VerifyOutcome:
    """核验结果。matches 键为 (engine, index)，值为 exact/similar/unrelated/unverified。"""

    matches: dict[tuple[str, int], str]
    method: str
    comparison_image: bytes | None = None
    note: str = ""


def engine_matches(
    lens_items: list[SearchResultItem],
    sauce_items: list[SauceNaoResultItem],
    exact_similarity: float = DEFAULT_SAUCENAO_EXACT_SIMILARITY,
    similar_similarity: float = DEFAULT_SAUCENAO_SIMILAR_SIMILARITY,
) -> dict[tuple[str, int], str]:
    """按引擎自带可信度给出每条结果的判定下限，拿不准的一律 unverified。"""
    matches: dict[tuple[str, int], str] = {}
    for idx, item in enumerate(lens_items, start=1):
        matches[(ENGINE_LENS, idx)] = MATCH_EXACT if item.exact else MATCH_UNVERIFIED
    for idx, item in enumerate(sauce_items, start=1):
        if item.similarity >= exact_similarity:
            level = MATCH_EXACT
        elif item.similarity >= similar_similarity:
            level = MATCH_SIMILAR
        else:
            level = MATCH_UNVERIFIED
        matches[(ENGINE_SAUCENAO, idx)] = level
    return matches


def collect_candidates(
    lens_items: list[SearchResultItem],
    sauce_items: list[SauceNaoResultItem],
    floor: dict[tuple[str, int], str],
) -> list[Candidate]:
    """收集需要 VLM 比对的候选：有可下载图片且引擎尚未判定为 exact 的条目。"""
    candidates: list[Candidate] = []
    for idx, item in enumerate(lens_items, start=1):
        if item.preview_urls and floor.get((ENGINE_LENS, idx)) != MATCH_EXACT:
            candidates.append(Candidate(ENGINE_LENS, idx, item.preview_urls))
    for idx, item in enumerate(sauce_items, start=1):
        if item.thumbnail and floor.get((ENGINE_SAUCENAO, idx)) != MATCH_EXACT:
            candidates.append(Candidate(ENGINE_SAUCENAO, idx, [item.thumbnail]))
    return candidates


def merge_level(floor: str, vlm: str | None) -> str:
    """合并引擎下限与 VLM 判定：引擎已给出 exact/similar 时 VLM 只能升级；否则以 VLM 为准。"""
    if vlm is None:
        return floor
    if floor in (MATCH_EXACT, MATCH_SIMILAR):
        return vlm if _RANK[vlm] > _RANK[floor] else floor
    return vlm


async def verify_results(
    original_bytes: bytes | None,
    lens_items: list[SearchResultItem],
    sauce_items: list[SauceNaoResultItem],
    vlm_provider,
    http: HttpService,
    exact_similarity: float = DEFAULT_SAUCENAO_EXACT_SIMILARITY,
    similar_similarity: float = DEFAULT_SAUCENAO_SIMILAR_SIMILARITY,
    skip_vlm_when_confirmed: bool = True,
    image_format: str = DEFAULT_VLM_IMAGE_FORMAT,
) -> VerifyOutcome:
    """引擎可信度打底，再对灰色地带候选拼对比图交 VLM 补充判定。

    skip_vlm_when_confirmed=True 时，引擎层一旦已判出 exact（结论已是 confirmed），
    直接跳过 VLM：视觉比对只能升级灰色地带条目，无法改变结论等级，却要多等一次
    多图 VLM 调用（实测数十秒）。
    """
    floor = engine_matches(lens_items, sauce_items, exact_similarity, similar_similarity)
    outcome = VerifyOutcome(matches=dict(floor), method=METHOD_ENGINE)

    if skip_vlm_when_confirmed and summarize(floor) == VERDICT_CONFIRMED:
        outcome.note = "引擎可信度已判定存在同图（confirmed），跳过视觉比对"
        return outcome

    candidates = collect_candidates(lens_items, sauce_items, floor)
    if not candidates:
        outcome.note = "所有带缩略图的条目已由引擎可信度判定，无需视觉比对"
        return outcome
    if vlm_provider is None:
        outcome.note = "未配置可用的视觉模型，灰色地带条目仅按引擎可信度判定"
        return outcome
    if not original_bytes:
        outcome.note = "无法读取原图字节，未能做视觉比对"
        return outcome

    png, kept = await create_comparison_collage(
        original_bytes, [c.urls for c in candidates], http
    )
    if not png or not kept:
        outcome.note = "候选缩略图下载/拼接失败，未能做视觉比对"
        return outcome

    verdicts = await verify_matches(
        png, len(kept), vlm_provider, image_format=image_format
    )
    outcome.comparison_image = png
    if not verdicts:
        outcome.note = "视觉模型比对失败，灰色地带条目仅按引擎可信度判定"
        return outcome

    # 对比图编号 i 对应 kept[i-1]（candidates 的下标）；VLM 漏判的编号保持引擎下限
    for label, cand_idx in enumerate(kept, start=1):
        cand = candidates[cand_idx]
        key = (cand.engine, cand.index)
        outcome.matches[key] = merge_level(floor[key], verdicts.get(label))
    outcome.method = METHOD_ENGINE_VLM

    counts = {
        level: sum(1 for v in outcome.matches.values() if v == level)
        for level in (MATCH_EXACT, MATCH_SIMILAR, MATCH_UNRELATED, MATCH_UNVERIFIED)
    }
    logger.info(f"[serpapi_imgsearch] 核验完成（引擎下限 + VLM 比对 {len(kept)} 条）：{counts}")
    return outcome


def summarize(matches: dict[tuple[str, int], str]) -> str:
    """由逐条判定归纳结论等级。"""
    levels = set(matches.values())
    if MATCH_EXACT in levels:
        return VERDICT_CONFIRMED
    if MATCH_SIMILAR in levels:
        return VERDICT_SUSPECTED
    return VERDICT_NO_MATCH
