"""VLM 视觉判定：文字搜图时从网格拼图中选优；以图搜图时对比原图与候选缩略图判定匹配等级，
检索无果时对原图做一次独立的视觉辨识作为降级结论。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from PIL import Image

from astrbot.api import logger
from astrbot.api.provider import Provider
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

# 单张拼图保留的图片比例（候选数 >10 时按比例取，至少 1 张）
SELECTION_RATIO = 0.12

IMAGE_FORMAT_BASE64 = "base64"
IMAGE_FORMAT_DATA_URI = "data_uri"
IMAGE_FORMAT_TEMP_FILE = "temp_file"
VLM_IMAGE_FORMATS = (
    IMAGE_FORMAT_BASE64,
    IMAGE_FORMAT_DATA_URI,
    IMAGE_FORMAT_TEMP_FILE,
)
# 默认不能换成 Data URI：AstrBot 4.26.0 之前内置的 Claude / Gemini 提供商不识别它
DEFAULT_VLM_IMAGE_FORMAT = IMAGE_FORMAT_BASE64

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg"}


def _transcode_to_png_or_jpeg(data: bytes) -> tuple[bytes, str]:
    """把图片转成 PNG（带透明通道时）或 JPEG，返回 (字节, MIME)；无法解码时抛 ValueError。"""
    try:
        with Image.open(io.BytesIO(data)) as img:
            has_alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            buffer = io.BytesIO()
            if has_alpha:
                img.convert("RGBA").save(buffer, format="PNG")
                return buffer.getvalue(), "image/png"
            img.convert("RGB").save(buffer, format="JPEG", quality=90)
            return buffer.getvalue(), "image/jpeg"
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as e:
        raise ValueError(f"无法解码图片：{e}") from e


async def _as_png_or_jpeg(data: bytes) -> tuple[bytes, str]:
    """返回 (PNG 或 JPEG 字节, MIME)：已是这两种格式时原样返回，否则转码。"""
    if data.startswith(_PNG_MAGIC):
        return data, "image/png"
    if data.startswith(_JPEG_MAGIC):
        return data, "image/jpeg"
    return await asyncio.to_thread(_transcode_to_png_or_jpeg, data)


def _write_temp_file(data: bytes, suffix: str) -> str:
    """把图片写进 AstrBot 的临时目录（data/temp），返回绝对路径。"""
    directory = get_astrbot_temp_path()
    os.makedirs(directory, exist_ok=True)
    fd, path = tempfile.mkstemp(
        prefix="serpapi_imgsearch_", suffix=suffix, dir=directory
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except OSError:
        _remove_file(path)
        raise
    return path


def _remove_file(path: str) -> None:
    """删除临时文件；删不掉只记日志。"""
    try:
        os.unlink(path)
    except OSError as e:
        logger.debug(f"[serpapi_imgsearch] 删除临时图片失败: {path}: {e}")


@asynccontextmanager
async def _image_ref(
    image_bytes: bytes, image_format: str
) -> AsyncIterator[str | None]:
    """按配置的写法给出 image_urls 用的字符串；图片无法处理时给出 None。

    base64 写法不改动图片字节，另外两种只发 PNG / JPEG；临时文件在退出时删除。
    """
    if image_format not in (IMAGE_FORMAT_DATA_URI, IMAGE_FORMAT_TEMP_FILE):
        yield "base64://" + base64.b64encode(image_bytes).decode("ascii")
        return

    try:
        data, mime = await _as_png_or_jpeg(image_bytes)
    except ValueError as e:
        logger.warning(f"[serpapi_imgsearch] 图片转 PNG/JPEG 失败，不调用视觉模型: {e}")
        yield None
        return

    if image_format == IMAGE_FORMAT_DATA_URI:
        yield f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        return

    try:
        path = await asyncio.to_thread(_write_temp_file, data, _SUFFIXES[mime])
    except OSError as e:
        logger.warning(f"[serpapi_imgsearch] 写临时图片失败，不调用视觉模型: {e}")
        yield None
        return
    try:
        # 不加 file:// 前缀：4.26.0 之前内置的 Claude / Gemini 提供商去掉 file:/// 时
        # 会把 Linux 路径开头的 / 一起去掉
        yield path
    finally:
        _remove_file(path)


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
    image_format: str = DEFAULT_VLM_IMAGE_FORMAT,
) -> list[int]:
    """让 VLM 从网格图中挑选匹配的图片，返回 1-based 编号列表（裁剪到 1..total_images_count）。

    ``max_selection`` 为本批最大选出张数：调用方显式指定时以其为准，留空则按
    SELECTION_RATIO 估算，确保"该选几张"只有单一来源。
    """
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
    async with _image_ref(image_bytes, image_format) as image_url:
        if image_url is None:
            return []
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
    image_format: str = DEFAULT_VLM_IMAGE_FORMAT,
) -> dict[int, str]:
    """让 VLM 对比「原图 | 编号候选图」，返回 {编号: exact/similar/unrelated}。

    编号缺失表示 VLM 未给出判定（调用方按 unverified 处理）；调用全部失败返回空 dict。
    """
    if total <= 0:
        return {}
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
    async with _image_ref(comparison_bytes, image_format) as image_url:
        if image_url is None:
            return {}
        for attempt in range(retries):
            try:
                response = await vlm_provider.text_chat(
                    prompt=prompt, image_urls=[image_url]
                )
                result = response.completion_text or ""
                logger.debug(f"[serpapi_imgsearch] VLM 比对原始响应: '{result}'")
                parsed = _parse_verdicts(result, total)
                if parsed is not None:
                    return parsed
                logger.warning(
                    "[serpapi_imgsearch] VLM 比对响应无法解析"
                    f"（第 {attempt + 1}/{retries} 次）"
                )
            except Exception as e:  # noqa: BLE001 - 重试
                logger.warning(
                    f"[serpapi_imgsearch] VLM 比对第 {attempt + 1}/{retries} 次失败: {e}"
                )
            if attempt < retries - 1:
                await asyncio.sleep(2)

    logger.error("[serpapi_imgsearch] VLM 比对全部失败")
    return {}


# ---------------------------------------------------------------------------
# 以图搜图：检索无果时的独立视觉辨识
# ---------------------------------------------------------------------------
async def describe_image(
    image_bytes: bytes,
    vlm_provider: Provider,
    image_format: str = DEFAULT_VLM_IMAGE_FORMAT,
) -> str:
    """让 VLM 对原图做一次溯源导向的视觉辨识，返回中文纯文本；失败返回空串。

    用于反向检索无果时的降级：由插件先把辨识做掉，交给对话 LLM 的就只剩转述，
    避免其再去调用网页搜索等工具"补查"。
    """
    prompt = (
        "你是图片溯源助手。反向图片检索没有找到这张图的来源，请仅凭画面内容做视觉辨识，"
        "用简体中文、纯文本、分条输出，总长不超过 300 字：\n"
        "1. 画面内容：主体、场景、动作、显著元素；\n"
        "2. 风格与媒介：如二次元插画/照片/3D/像素画等，画风特征（线条、上色、构图）；\n"
        "3. 画面内文字：签名、水印、台词、Logo 等，逐字抄录，没有则写「无」；\n"
        "4. 可能的角色/作品/作者：只在有明确视觉依据（标志性服装、发型、道具、签名）时给出，"
        "并标注把握程度（高/中/低）；没有依据就写「无法判断」，不要硬猜。\n"
        "不要使用 Markdown，不要输出与辨识无关的话。"
    )
    retries = 2
    async with _image_ref(image_bytes, image_format) as image_url:
        if image_url is None:
            return ""
        for attempt in range(retries):
            try:
                response = await vlm_provider.text_chat(
                    prompt=prompt, image_urls=[image_url]
                )
                text = (response.completion_text or "").strip()
                if text:
                    return text
                logger.warning("[serpapi_imgsearch] VLM 视觉辨识返回空文本")
            except Exception as e:  # noqa: BLE001 - 重试
                logger.warning(
                    "[serpapi_imgsearch] VLM 视觉辨识"
                    f"第 {attempt + 1}/{retries} 次失败: {e}"
                )
            if attempt < retries - 1:
                await asyncio.sleep(2)
    return ""
