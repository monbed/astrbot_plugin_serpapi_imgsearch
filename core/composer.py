"""图片下载与网格图拼接：异步下载候选图，Pillow 拼成带编号网格图供 VLM 比较；
以图搜图则拼成「原图 | 候选缩略图网格」对比图供 VLM 逐一判定匹配程度。"""

from __future__ import annotations

import asyncio
import io
import math
import ssl
from collections.abc import Sequence

import aiohttp
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

from astrbot.api import logger

from .image_utils import HttpService


def _insecure_ssl_context() -> ssl.SSLContext:
    """构造不校验证书的 SSL 上下文（仅用于证书不规范图源的降级重试）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def download_image(
    url: str, http: HttpService, retries: int = 2
) -> bytes | None:
    """异步下载单张图片（带重试），失败返回 None。

    默认校验证书；仅在该 URL 出现 SSL 证书错误时对它单独降级为不校验重试，
    把"关闭校验"的暴露面收敛到确有证书问题的图源，而非一律不校验。
    """
    last_exception = None
    verify_ssl = True
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
    session = await http.session()

    for attempt in range(retries):
        try:
            ssl_arg = True if verify_ssl else _insecure_ssl_context()
            async with session.get(
                url,
                proxy=http.proxy_url,
                headers={"User-Agent": http.user_agent},
                timeout=timeout,
                ssl=ssl_arg,
            ) as resp:
                resp.raise_for_status()
                return await resp.read()
        except aiohttp.ClientSSLError as e:
            last_exception = e
            if verify_ssl:
                logger.debug(f"[serpapi_imgsearch] 证书校验失败，降级为不校验重试: {url}")
                verify_ssl = False
                continue
            logger.debug(f"[serpapi_imgsearch] 不校验仍 SSL 错误，跳过: {url}")
            return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            last_exception = e
            if isinstance(e, aiohttp.ClientResponseError) and e.status in (403, 404):
                logger.debug(f"[serpapi_imgsearch] 下载遇到 {e.status}，跳过: {url}")
                return None
            logger.debug(
                f"[serpapi_imgsearch] 下载第 {attempt + 1}/{retries} 次失败: {url}: {e}"
            )
            if attempt < retries - 1:
                await asyncio.sleep(1)

    logger.debug(f"[serpapi_imgsearch] 下载全部失败: {url}. 最后错误: {last_exception}")
    return None


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """尝试加载可用字体，失败回退默认字体（尽量带上字号）。"""
    for font_name in (
        "Arial.ttf",
        "msyh.ttc",
        "simsun.ttc",
        "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(font_name, size)
        except (IOError, OSError):
            continue
    try:
        # Pillow ≥10.1 支持给位图默认字体指定字号，编号更清晰
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _create_collage_sync(
    image_bytes_list: list[bytes], original_urls: list[str]
) -> tuple[bytes | None, list[str]]:
    """同步拼接网格图（放入线程池执行，避免阻塞事件循环）。"""
    successful_images: list[Image.Image] = []
    successful_urls: list[str] = []
    tile_size = 256

    for i, img_bytes in enumerate(image_bytes_list):
        if not img_bytes:
            continue
        try:
            img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            img = img.resize((tile_size, tile_size), Image.Resampling.LANCZOS)
            successful_images.append(img)
            successful_urls.append(original_urls[i])
        except (IOError, UnidentifiedImageError, Image.DecompressionBombError) as e:
            logger.debug(f"[serpapi_imgsearch] 跳过无法处理的图片 {original_urls[i]}: {e}")
            continue

    if not successful_images:
        return None, []

    columns = 4
    rows = math.ceil(len(successful_images) / columns)
    collage = Image.new("RGB", (columns * tile_size, rows * tile_size), (255, 255, 255))
    draw = ImageDraw.Draw(collage)
    font = _get_font(24)

    for i, img in enumerate(successful_images):
        row, col = i // columns, i % columns
        x_offset, y_offset = col * tile_size, row * tile_size
        collage.paste(img, (x_offset, y_offset))

        label = str(i + 1)
        draw.rectangle(
            [x_offset + 5, y_offset + 5, x_offset + 30, y_offset + 30], fill="black"
        )
        draw.text((x_offset + 8, y_offset + 8), label, fill="white", font=font)

    # 源图已贴入拼图，释放其解码资源（拼图本身已持有像素副本）
    for img in successful_images:
        img.close()

    buffer = io.BytesIO()
    collage.save(buffer, format="PNG")
    return buffer.getvalue(), successful_urls


async def create_collage(
    image_urls: list[str],
    http: HttpService,
) -> tuple[bytes | None, list[str]]:
    """并发下载图片并拼接网格图，返回 (拼接图字节, 成功对应的原始 URL 列表)。"""
    results = await asyncio.gather(
        *[download_image(url, http) for url in image_urls],
        return_exceptions=True,
    )

    successful = [
        (b, u) for b, u in zip(results, image_urls) if isinstance(b, bytes) and b
    ]
    if not successful:
        return None, []

    image_bytes_list, original_urls = zip(*successful)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _create_collage_sync, list(image_bytes_list), list(original_urls)
    )


# ---------------------------------------------------------------------------
# 以图搜图：原图 vs 候选缩略图 对比图
# ---------------------------------------------------------------------------
_CMP_TILE = 256  # 候选缩略图格子边长
_CMP_COLUMNS = 4  # 候选网格列数
_CMP_ORIGINAL_BOX = 512  # 原图展示框边长（等比缩放居中）
_CMP_GAP = 24  # 原图与候选网格之间的分隔带宽度


def _fit_into(img: Image.Image, box: int) -> Image.Image:
    """把图片等比缩放并居中贴到 box×box 的白底画布上（不拉伸，便于视觉比对）。"""
    img = img.convert("RGB")
    img.thumbnail((box, box), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (box, box), (255, 255, 255))
    canvas.paste(img, ((box - img.width) // 2, (box - img.height) // 2))
    return canvas


def _create_comparison_sync(
    original_bytes: bytes, candidate_bytes: list[bytes]
) -> tuple[bytes | None, list[int]]:
    """同步拼接「原图 | 编号候选网格」对比图（放入线程池执行）。

    返回 (JPEG 字节, 成功贴入的候选下标列表)；候选按贴入顺序编号 1..K，
    编号 i 对应返回列表的第 i-1 项，调用方据此映射回结果条目。
    输出 JPEG 而非 PNG：内容是照片/插画，10 格 PNG 会超过 1MB，JPEG 可缩到几分之一，
    减轻 VLM 请求体与 token 负担；编号标签为纯黑底白字，压缩后仍清晰。
    原图解码失败返回 (None, [])。
    """
    try:
        original = _fit_into(Image.open(io.BytesIO(original_bytes)), _CMP_ORIGINAL_BOX)
    except (IOError, UnidentifiedImageError, Image.DecompressionBombError) as e:
        logger.warning(f"[serpapi_imgsearch] 原图无法解码，跳过对比图: {e}")
        return None, []

    tiles: list[Image.Image] = []
    kept: list[int] = []
    for i, data in enumerate(candidate_bytes):
        if not data:
            continue
        try:
            tiles.append(_fit_into(Image.open(io.BytesIO(data)), _CMP_TILE))
            kept.append(i)
        except (IOError, UnidentifiedImageError, Image.DecompressionBombError) as e:
            logger.debug(f"[serpapi_imgsearch] 跳过无法解码的候选缩略图 #{i}: {e}")
    if not tiles:
        original.close()
        return None, []

    columns = min(_CMP_COLUMNS, len(tiles))
    rows = math.ceil(len(tiles) / columns)
    grid_w, grid_h = columns * _CMP_TILE, rows * _CMP_TILE
    left_w = _CMP_ORIGINAL_BOX + _CMP_GAP
    height = max(_CMP_ORIGINAL_BOX, grid_h)
    canvas = Image.new("RGB", (left_w + grid_w, height), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    font = _get_font(24)

    # 左侧原图 + "ORIGINAL" 标签；分隔带画一条灰线
    canvas.paste(original, (0, 0))
    draw.rectangle([5, 5, 125, 35], fill="black")
    draw.text((10, 8), "ORIGINAL", fill="white", font=font)
    sep_x = _CMP_ORIGINAL_BOX + _CMP_GAP // 2
    draw.line([(sep_x, 0), (sep_x, height)], fill=(160, 160, 160), width=3)

    for i, tile in enumerate(tiles):
        row, col = i // columns, i % columns
        x, y = left_w + col * _CMP_TILE, row * _CMP_TILE
        canvas.paste(tile, (x, y))
        # 格子描边：候选图等比居中后四周留白，描边让编号与图片的归属关系一目了然
        draw.rectangle(
            [x, y, x + _CMP_TILE - 1, y + _CMP_TILE - 1],
            outline=(200, 200, 200),
            width=2,
        )
        draw.rectangle([x + 5, y + 5, x + 40, y + 35], fill="black")
        draw.text((x + 10, y + 8), str(i + 1), fill="white", font=font)
        tile.close()
    original.close()

    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=88, optimize=True)
    return buffer.getvalue(), kept


async def download_first(urls: Sequence[str], http: HttpService) -> bytes | None:
    """按顺序尝试多个候选直链，返回第一个下载成功的字节（全部失败返回 None）。"""
    for url in urls:
        if not url:
            continue
        data = await download_image(url, http)
        if data:
            return data
    return None


async def create_comparison_collage(
    original_bytes: bytes,
    candidate_urls: Sequence[str | Sequence[str]],
    http: HttpService,
) -> tuple[bytes | None, list[int]]:
    """下载候选缩略图并与原图拼成对比图。

    candidate_urls 每项可为单个直链，或按优先级排列的多个备选直链（如 Google 缩略图 →
    原站大图），逐个尝试直到下载成功。返回 (对比图字节, 成功贴入的候选下标列表)，
    下标对应 candidate_urls 的位置；对比图中的编号 1..K 与该列表顺序一致。
    """
    groups = [[c] if isinstance(c, str) else list(c) for c in candidate_urls]
    results = await asyncio.gather(
        *[download_first(g, http) for g in groups],
        return_exceptions=True,
    )
    candidate_bytes = [b if isinstance(b, bytes) else b"" for b in results]
    if not any(candidate_bytes):
        return None, []
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _create_comparison_sync, original_bytes, candidate_bytes
    )
