"""VLM 视觉判定：文字搜图时从网格拼图中选优；以图搜图时对比原图与候选缩略图判定匹配等级。"""

from __future__ import annotations

import asyncio
import base64
import json
import re

from astrbot.api import logger
from astrbot.api.provider import Provider

# 单张拼图保留的图片比例（候选数 >10 时按比例取，至少 1 张）
SELECTION_RATIO = 0.12


def _normalize_indices(
    raw: list[int], total_images_count: int, max_selection: int
) -> list[int]:
    """把原始编号裁剪到合法范围、保序去重，并截断到 max_selection 张。

    VLM 不一定遵守 prompt 的数量约束，故在输出端强制裁剪——"该选几张"以 max_selection
    为唯一可信来源（决赛圈"砍一半"的收敛逻辑依赖于此）。
    """
    valid = [n for n in raw if 1 <= n <= total_images_count]
    return list(dict.fromkeys(valid))[:max_selection]


async def select_from_collage(
    image_bytes: bytes,
    prompt: str,
    total_images_count: int,
    vlm_provider: Provider,
    max_selection: int | None = None,
) -> list[int]:
    """让 VLM 从网格图中挑选匹配的图片，返回 1-based 编号列表（裁剪到 1..total_images_count）。

    ``max_selection`` 为本批最大选出张数：调用方显式指定时以其为准，留空则按
    SELECTION_RATIO 估算，确保"该选几张"只有单一来源。
    """
    base64_str = base64.b64encode(image_bytes).decode("utf-8")
    image_url = f"base64://{base64_str}"

    if max_selection is None:
        max_selection = (
            1
            if total_images_count <= 10
            else max(1, round(total_images_count * SELECTION_RATIO))
        )
    else:
        max_selection = max(1, min(max_selection, total_images_count))

    prompt_template = (
        "This is a grid of images, each with a numeric label. Please observe each "
        "labeled image carefully.\n"
        f"Based on the following description: '{prompt}', identify all matching images.\n\n"
        f"You must select a maximum of {max_selection} image(s).\n\n"
        'Your response MUST be a JSON object containing a single key "selected_indices".\n'
        "The value should be a list of the numeric labels of all matching images.\n"
        "Do not include any other text, explanations, or markdown formatting "
        "outside of the JSON object.\n\n"
        "Example of a valid response:\n"
        '{"selected_indices": [1, 5, 8]}'
    )

    retries = 3
    for attempt in range(retries):
        try:
            response = await vlm_provider.text_chat(
                prompt=prompt_template, image_urls=[image_url]
            )
            result = response.completion_text or ""
            logger.debug(f"[serpapi_imgsearch] VLM 原始响应: '{result}'")

            try:
                json_match = re.search(r"\{.*\}", result, re.DOTALL)
                if json_match:
                    data = json.loads(json_match.group(0))
                    selected = data.get("selected_indices")
                    if isinstance(selected, list):
                        nums = [
                            int(n)
                            for n in selected
                            if isinstance(n, (int, str)) and str(n).isdigit()
                        ]
                        return _normalize_indices(
                            nums, total_images_count, max_selection
                        )
            except (json.JSONDecodeError, AttributeError):
                logger.debug("[serpapi_imgsearch] VLM JSON 解析失败，改用正则兜底")

            # 正则兜底：仅保留落在合法编号范围内的数字，避免误抓年份/分辨率等
            numbers = [int(n) for n in re.findall(r"\d+", result)]
            return _normalize_indices(numbers, total_images_count, max_selection)

        except Exception as e:  # noqa: BLE001 - 重试
            logger.warning(
                f"[serpapi_imgsearch] VLM 调用第 {attempt + 1}/{retries} 次失败: {e}"
            )
            if attempt < retries - 1:
                await asyncio.sleep(2)

    logger.error("[serpapi_imgsearch] VLM 调用全部失败")
    return []


# ---------------------------------------------------------------------------
# 以图搜图：对比图判定
# ---------------------------------------------------------------------------
MATCH_EXACT = "exact"
MATCH_SIMILAR = "similar"
MATCH_UNRELATED = "unrelated"
_MATCH_LEVELS = (MATCH_EXACT, MATCH_SIMILAR, MATCH_UNRELATED)


def _parse_verdicts(raw: str, total: int) -> dict[int, str] | None:
    """从 VLM 响应中解析 {编号: 判定} 映射；解析失败返回 None。"""
    json_match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not json_match:
        return None
    try:
        data = json.loads(json_match.group(0))
    except json.JSONDecodeError:
        return None
    verdicts = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(verdicts, dict):
        return None
    parsed: dict[int, str] = {}
    for key, value in verdicts.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        level = str(value).strip().lower()
        if 1 <= idx <= total and level in _MATCH_LEVELS:
            parsed[idx] = level
    return parsed


async def verify_matches(
    comparison_bytes: bytes,
    total: int,
    vlm_provider: Provider,
) -> dict[int, str]:
    """让 VLM 对比「原图 | 编号候选图」，返回 {编号: exact/similar/unrelated}。

    编号缺失表示 VLM 未给出判定（调用方按 unverified 处理）；调用全部失败返回空 dict。
    """
    if total <= 0:
        return {}
    image_url = f"base64://{base64.b64encode(comparison_bytes).decode('utf-8')}"
    prompt = (
        "The left part of this picture (labeled ORIGINAL) is the query image. "
        f"On the right is a grid of {total} candidate images, each with a numeric label "
        f"from 1 to {total}. Compare the ORIGINAL against EVERY candidate one by one and "
        "classify each candidate into exactly one category:\n"
        f'- "{MATCH_EXACT}": the same picture (allowing for cropping, resizing, '
        "compression, watermarks, color shifts or small edits);\n"
        f'- "{MATCH_SIMILAR}": a different picture that clearly shows the same character, '
        "person, product, artwork series, or the same artist's distinctive style;\n"
        f'- "{MATCH_UNRELATED}": anything else.\n\n'
        "Be strict: only use exact when the composition is essentially identical.\n"
        'Your response MUST be a JSON object with a single key "verdicts" mapping every '
        "candidate label (as a string) to its category. Do not include any other text.\n"
        'Example: {"verdicts": {"1": "exact", "2": "unrelated", "3": "similar"}}'
    )

    retries = 3
    for attempt in range(retries):
        try:
            response = await vlm_provider.text_chat(prompt=prompt, image_urls=[image_url])
            result = response.completion_text or ""
            logger.debug(f"[serpapi_imgsearch] VLM 比对原始响应: '{result}'")
            parsed = _parse_verdicts(result, total)
            if parsed is not None:
                return parsed
            logger.warning(
                f"[serpapi_imgsearch] VLM 比对响应无法解析（第 {attempt + 1}/{retries} 次）"
            )
        except Exception as e:  # noqa: BLE001 - 重试
            logger.warning(
                f"[serpapi_imgsearch] VLM 比对第 {attempt + 1}/{retries} 次失败: {e}"
            )
        if attempt < retries - 1:
            await asyncio.sleep(2)

    logger.error("[serpapi_imgsearch] VLM 比对全部失败")
    return {}
