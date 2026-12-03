"""配置项 vlm_image_format 的测试：图片写法、转码、临时文件，以及从工具入口到视觉模型的调用链。

AstrBot 与 aiohttp 用替身模块顶替，只需要 Pillow。在插件目录下运行：

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LOGGER_NAME = "serpapi_imgsearch_test"
_SCRATCH = os.path.join(
    os.path.realpath(tempfile.gettempdir()), f"serpapi_imgsearch_test_{os.getpid()}"
)
ASTRBOT_TEMP_DIR = os.path.join(_SCRATCH, "data", "temp")


def tearDownModule() -> None:
    shutil.rmtree(_SCRATCH, ignore_errors=True)


def _install_stubs() -> None:
    """注册 astrbot.api.* 的最小替身；没有 aiohttp 时也顶替掉（测试不发网络请求）。"""

    class Star:
        def __init__(self, context) -> None:
            self.context = context

    def llm_tool(**_kwargs):
        return lambda func: func

    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    stubs = {
        "astrbot": {},
        "astrbot.api": {"logger": logger, "AstrBotConfig": dict},
        "astrbot.api.provider": {"Provider": object},
        "astrbot.api.event": {
            "AstrMessageEvent": object,
            "filter": SimpleNamespace(llm_tool=llm_tool),
        },
        "astrbot.api.message_components": {
            "Image": type("Image", (), {}),
            "Reply": type("Reply", (), {}),
        },
        "astrbot.api.star": {"Star": Star, "Context": object},
        "astrbot.core": {},
        "astrbot.core.utils": {},
        "astrbot.core.utils.astrbot_path": {
            "get_astrbot_temp_path": lambda: ASTRBOT_TEMP_DIR
        },
    }
    for name, attrs in stubs.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        sys.modules[name] = module
    if importlib.util.find_spec("aiohttp") is None:
        sys.modules["aiohttp"] = mock.MagicMock()


_install_stubs()
sys.path.insert(0, str(PLUGIN_ROOT.parent))
plugin_main = importlib.import_module(f"{PLUGIN_ROOT.name}.main")
forward_search = importlib.import_module(f"{PLUGIN_ROOT.name}.core.forward_search")
reverse_search = importlib.import_module(f"{PLUGIN_ROOT.name}.core.reverse_search")
verify = importlib.import_module(f"{PLUGIN_ROOT.name}.core.verify")
vlm = importlib.import_module(f"{PLUGIN_ROOT.name}.core.vlm")


def make_image(fmt: str, mode: str = "RGB", **save_kwargs) -> bytes:
    color = (200, 30, 30, 120) if mode == "RGBA" else (200, 30, 30)
    buffer = io.BytesIO()
    Image.new(mode, (24, 16), color).save(buffer, format=fmt, **save_kwargs)
    return buffer.getvalue()


def make_animated_gif() -> bytes:
    frames = [Image.new("RGB", (24, 16), c) for c in ((255, 0, 0), (0, 0, 255))]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
    return buffer.getvalue()


def read_ref(ref: str) -> tuple[str, bytes]:
    """把 image_urls 里的字符串还原成 (类型, 图片字节)；本地路径当场读取。"""
    if ref.startswith("base64://"):
        return "base64://", base64.b64decode(ref[len("base64://") :])
    if ref.startswith("data:"):
        header, payload = ref.split(",", 1)
        assert header.endswith(";base64"), header
        return header[len("data:") : -len(";base64")], base64.b64decode(payload)
    path = Path(ref)
    assert path.is_absolute(), ref
    return "file" + path.suffix, path.read_bytes()


async def ref_for(data: bytes, image_format: str) -> tuple[str, bytes] | None:
    async with vlm._image_ref(data, image_format) as ref:
        return None if ref is None else read_ref(ref)


class FakeProvider:
    """记录每次调用收到的 image_urls（连同当时读到的图片字节），并返回固定文本。"""

    def __init__(self, reply: str, fail_first: int = 0) -> None:
        self.reply = reply
        self.fail_first = fail_first
        self.refs: list[str] = []
        self.seen: list[tuple[str, bytes]] = []

    async def text_chat(self, prompt=None, image_urls=None, **_kwargs):
        self.refs.extend(image_urls or [])
        self.seen.extend(read_ref(ref) for ref in image_urls or [])
        if len(self.refs) <= self.fail_first:
            raise RuntimeError("provider failed")
        return SimpleNamespace(completion_text=self.reply)


class ImageRefTest(unittest.IsolatedAsyncioTestCase):
    async def test_base64_keeps_bytes_untouched(self):
        for data in (make_image("PNG"), make_image("WEBP"), b"not an image"):
            self.assertEqual(await ref_for(data, "base64"), ("base64://", data))

    async def test_png_and_jpeg_pass_through(self):
        for fmt, mime, kind in (
            ("PNG", "image/png", "file.png"),
            ("JPEG", "image/jpeg", "file.jpg"),
        ):
            data = make_image(fmt)
            self.assertEqual(await ref_for(data, "data_uri"), (mime, data))
            self.assertEqual(await ref_for(data, "temp_file"), (kind, data))

    async def test_other_formats_are_transcoded(self):
        alpha_webp = make_image("WEBP", "RGBA", lossless=True)
        cases = {
            "webp": (make_image("WEBP"), "image/jpeg", "file.jpg", "JPEG"),
            "bmp": (make_image("BMP"), "image/jpeg", "file.jpg", "JPEG"),
            "animated gif": (make_animated_gif(), "image/jpeg", "file.jpg", "JPEG"),
            "webp with alpha": (alpha_webp, "image/png", "file.png", "PNG"),
        }
        for name, (data, mime, kind, pil_format) in cases.items():
            for image_format, expected in (("data_uri", mime), ("temp_file", kind)):
                with self.subTest(name, image_format=image_format):
                    got, decoded = await ref_for(data, image_format)
                    self.assertEqual(got, expected)
                    with Image.open(io.BytesIO(decoded)) as img:
                        self.assertEqual((img.format, img.size), (pil_format, (24, 16)))
                        rgba = img.convert("RGBA").getpixel((0, 0))
                    if name == "webp with alpha":
                        self.assertEqual(rgba[3], 120)
                    if name == "animated gif":
                        self.assertTrue(
                            rgba[0] > 200 and rgba[2] < 50, "应取首帧（红色）"
                        )

    async def test_undecodable_image_gives_none_and_skips_the_model_call(self):
        for image_format in ("data_uri", "temp_file"):
            with self.subTest(image_format):
                provider = FakeProvider("unused")
                junk = b"not an image"
                with self.assertLogs(LOGGER_NAME, "WARNING"):
                    self.assertIsNone(await ref_for(junk, image_format))
                    text = await vlm.describe_image(junk, provider, image_format)
                    picked = await vlm.select_from_collage(
                        junk, "cat", 4, provider, None, image_format
                    )
                    verdicts = await vlm.verify_matches(junk, 2, provider, image_format)
                self.assertEqual(
                    (text, picked, verdicts, provider.refs), ("", [], {}, [])
                )

    async def test_calls_default_to_base64(self):
        provider = FakeProvider('{"selected_indices": [2], "verdicts": {"1": "exact"}}')
        png = make_image("PNG")
        self.assertEqual(await vlm.select_from_collage(png, "cat", 4, provider), [2])
        self.assertEqual(await vlm.verify_matches(png, 1, provider), {1: "exact"})
        self.assertTrue(await vlm.describe_image(png, provider))
        self.assertEqual(provider.seen, [("base64://", png)] * 3)


class TempFileTest(unittest.IsolatedAsyncioTestCase):
    async def test_file_is_a_plain_path_and_removed_afterwards(self):
        png = make_image("PNG")
        async with vlm._image_ref(png, "temp_file") as ref:
            self.assertFalse(ref.startswith("file:"), ref)
            self.assertTrue(Path(ref).is_absolute() and Path(ref).is_file(), ref)
            self.assertEqual(str(Path(ref).parent), ASTRBOT_TEMP_DIR)
        self.assertFalse(Path(ref).exists())

    async def test_file_is_removed_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            async with vlm._image_ref(make_image("PNG"), "temp_file") as ref:
                raise RuntimeError("boom")
        self.assertFalse(Path(ref).exists())

    async def test_file_stays_across_retries(self):
        png = make_image("PNG")
        provider = FakeProvider("一张红色的图", fail_first=1)
        with (
            mock.patch.object(vlm.asyncio, "sleep", mock.AsyncMock()),
            self.assertLogs(LOGGER_NAME, "WARNING"),
        ):
            text = await vlm.describe_image(png, provider, "temp_file")
        self.assertEqual(text, "一张红色的图")
        self.assertEqual(provider.seen, [("file.png", png)] * 2)
        self.assertEqual(len(set(provider.refs)), 1)
        self.assertFalse(Path(provider.refs[0]).exists())

    async def test_file_is_removed_when_the_call_is_cancelled(self):
        started = asyncio.Event()
        refs: list[str] = []

        async def text_chat(prompt=None, image_urls=None, **_kwargs):
            refs.extend(image_urls)
            started.set()
            await asyncio.Event().wait()

        provider = SimpleNamespace(text_chat=text_chat)
        task = asyncio.create_task(
            vlm.describe_image(make_image("PNG"), provider, "temp_file")
        )
        await asyncio.wait_for(started.wait(), 10)
        self.assertTrue(Path(refs[0]).is_file())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(Path(refs[0]).exists())

    async def test_write_failure_skips_the_model_call(self):
        provider = FakeProvider("unused")
        with (
            mock.patch.object(
                vlm.tempfile, "mkstemp", side_effect=OSError("disk full")
            ),
            self.assertLogs(LOGGER_NAME, "WARNING") as logs,
        ):
            text = await vlm.describe_image(make_image("PNG"), provider, "temp_file")
        self.assertEqual((text, provider.refs), ("", []))
        self.assertIn("disk full", logs.output[0])


class PluginChainTest(unittest.IsolatedAsyncioTestCase):
    """从两个 LLM 工具入口走到视觉模型，确认配置值一路传到了 image_urls。"""

    def make_plugin(self, **config):
        config.setdefault("api_keys", {"serpapi_keys": ["test-key"]})
        return plugin_main.SerpApiImageSearchPlugin(SimpleNamespace(), config)

    def image_format_of(self, **config) -> str:
        return self.make_plugin(**config).vlm_image_format

    def test_config_parsing(self):
        self.assertEqual(self.image_format_of(), "base64")
        self.assertEqual(self.image_format_of(vlm_image_format=""), "base64")
        self.assertEqual(
            self.image_format_of(vlm_image_format=" data_uri "), "data_uri"
        )
        self.assertEqual(
            self.image_format_of(vlm_image_format="temp_file"), "temp_file"
        )
        with self.assertLogs(LOGGER_NAME, "WARNING") as logs:
            self.assertEqual(self.image_format_of(vlm_image_format="file://"), "base64")
        self.assertIn("file://", logs.output[0])

    def test_schema_matches_code(self):
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text("utf-8"))
        node = schema["vlm_image_format"]
        self.assertEqual(tuple(node["options"]), vlm.VLM_IMAGE_FORMATS)
        self.assertEqual(node["default"], vlm.DEFAULT_VLM_IMAGE_FORMAT)
        self.assertEqual(len(node["labels"]), len(node["options"]))

    async def test_pic_search(self):
        collage = make_image("PNG")
        urls = ["https://img.test/1.jpg", "https://img.test/2.jpg"]
        for image_format, kind in (
            (None, "base64://"),
            ("base64", "base64://"),
            ("data_uri", "image/png"),
            ("temp_file", "file.png"),
        ):
            with self.subTest(image_format):
                config = (
                    {} if image_format is None else {"vlm_image_format": image_format}
                )
                plugin = self.make_plugin(**config)
                provider = FakeProvider('{"selected_indices": [1]}')
                with (
                    mock.patch.object(
                        plugin, "_get_vlm_provider", return_value=provider
                    ),
                    mock.patch.object(
                        plugin_main,
                        "fetch_image_urls",
                        mock.AsyncMock(return_value=urls),
                    ),
                    mock.patch.object(
                        forward_search,
                        "create_collage",
                        mock.AsyncMock(return_value=(collage, urls)),
                    ),
                    mock.patch.object(
                        plugin_main, "download_image", mock.AsyncMock(return_value=None)
                    ),
                ):
                    result = await plugin.pic_search(SimpleNamespace(), query="cat")
                self.assertIn(urls[0], result)  # 选出了第 1 张，随后下载被替身拦下
                self.assertEqual(provider.seen, [(kind, collage)])
                if image_format == "temp_file":
                    self.assertFalse(Path(provider.refs[0]).exists())

    async def run_reverse_search(self, image_format: str) -> tuple[dict, FakeProvider]:
        """检索到一条候选、视觉模型判为无关：先比对对比图，再对原图做视觉辨识。"""
        plugin = self.make_plugin(vlm_image_format=image_format)
        provider = FakeProvider('{"verdicts": {"1": "unrelated"}}')
        item = reverse_search.SearchResultItem(
            title="t", url="https://site.test/p", thumbnail="https://img.test/t.jpg"
        )
        self.original = make_image("WEBP")
        self.comparison = make_image("JPEG")
        with (
            mock.patch.object(plugin, "_get_vlm_provider", return_value=provider),
            mock.patch.object(
                plugin,
                "_get_original_bytes",
                mock.AsyncMock(return_value=self.original),
            ),
            mock.patch.object(
                plugin_main, "extract_image_from_event", return_value=None
            ),
            mock.patch.object(
                plugin_main, "google_lens_search", mock.AsyncMock(return_value=[item])
            ),
            mock.patch.object(
                verify,
                "create_comparison_collage",
                mock.AsyncMock(return_value=(self.comparison, [0])),
            ),
        ):
            result = await plugin.reverse_image_search(
                SimpleNamespace(), image_url="https://img.test/query.webp"
            )
        payload = json.loads(result)
        self.assertEqual(payload["verdict"], "no_match")
        self.assertEqual(payload["verify_method"], "engine+vlm")
        self.assertTrue(payload["visual_analysis"])
        return payload, provider

    async def test_reverse_search_base64(self):
        _payload, provider = await self.run_reverse_search("base64")
        self.assertEqual(
            provider.seen,
            [("base64://", self.comparison), ("base64://", self.original)],
        )

    async def test_reverse_search_data_uri_and_temp_file(self):
        for image_format, kind in (
            ("data_uri", "image/jpeg"),
            ("temp_file", "file.jpg"),
        ):
            with self.subTest(image_format):
                _payload, provider = await self.run_reverse_search(image_format)
                (cmp_kind, cmp_bytes), (orig_kind, orig_bytes) = provider.seen
                self.assertEqual((cmp_kind, cmp_bytes), (kind, self.comparison))
                self.assertEqual(orig_kind, kind)
                with Image.open(io.BytesIO(orig_bytes)) as img:
                    self.assertEqual(img.format, "JPEG")
                if image_format == "temp_file":
                    self.assertFalse(any(Path(ref).exists() for ref in provider.refs))


if __name__ == "__main__":
    unittest.main()
