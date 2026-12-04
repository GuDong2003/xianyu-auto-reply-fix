"""站内图片路径发布回归：相对路径必须先转存闲鱼 CDN。

平台拿到 `static/uploads/images/x.png` 这种相对路径不会去本站取图，而是拼成
`img.alicdn.com/bao/uploaded/static/...` 返回 404，商品就变成无图状态。
"""

import os
import tempfile
import unittest
from unittest import mock

from utils import item_publisher as item_publisher_module
from utils.item_publisher import ItemPublisher


def _publisher() -> ItemPublisher:
    return ItemPublisher("unb=1; cookie2=2")


class ResolveLocalImagePathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.abspath(self._tmp.name)
        self.static_root = os.path.join(self.root, "static")
        os.makedirs(os.path.join(self.static_root, "uploads", "images"), exist_ok=True)
        self.image_path = os.path.join(self.static_root, "uploads", "images", "a.png")
        with open(self.image_path, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n")
        patcher = mock.patch.multiple(
            item_publisher_module,
            PROJECT_ROOT=self.root,
            STATIC_ROOT=self.static_root,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_relative_static_path_resolves_to_absolute_file(self):
        resolved = _publisher()._resolve_local_image_path("static/uploads/images/a.png")
        self.assertEqual(resolved, self.image_path)

    def test_leading_slash_is_accepted(self):
        resolved = _publisher()._resolve_local_image_path("/static/uploads/images/a.png")
        self.assertEqual(resolved, self.image_path)

    def test_path_without_static_prefix_uses_static_root(self):
        resolved = _publisher()._resolve_local_image_path("uploads/images/a.png")
        self.assertEqual(resolved, self.image_path)

    def test_query_string_and_fragment_are_stripped(self):
        publisher = _publisher()
        self.assertEqual(
            publisher._resolve_local_image_path("/static/uploads/images/a.png?v=2"),
            self.image_path,
        )
        self.assertEqual(
            publisher._resolve_local_image_path("static/uploads/images/a.png#frag"),
            self.image_path,
        )

    def test_remote_and_data_urls_are_left_to_the_platform(self):
        publisher = _publisher()
        for url in (
            "https://img.alicdn.com/imgextra/i1/x.jpg",
            "http://example.com/a.png",
            "//img.alicdn.com/a.png",
            "data:image/png;base64,AAAA",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_missing_file_returns_none(self):
        self.assertIsNone(_publisher()._resolve_local_image_path("static/uploads/images/nope.png"))

    def test_path_traversal_is_rejected(self):
        publisher = _publisher()
        for url in ("../outside.png", "/static/../../outside.png", "static/../../outside.png"):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_directory_is_not_treated_as_image(self):
        self.assertIsNone(_publisher()._resolve_local_image_path("static/uploads/images"))


class PrepareImageForPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_image_is_uploaded_instead_of_passed_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.abspath(tmp)
            static_root = os.path.join(root, "static")
            os.makedirs(os.path.join(static_root, "uploads"), exist_ok=True)
            image_path = os.path.join(static_root, "uploads", "a.png")
            payload = b"\x89PNG\r\n\x1a\nfake-bytes"
            with open(image_path, "wb") as handle:
                handle.write(payload)

            publisher = _publisher()
            uploaded = {"url": "https://img.alicdn.com/imgextra/i1/a.png", "width": 800, "height": 800}

            async def fake_upload(*, image_bytes: bytes, filename: str):
                self.assertEqual(image_bytes, payload)
                self.assertEqual(filename, "a.png")
                return uploaded

            with mock.patch.multiple(
                item_publisher_module, PROJECT_ROOT=root, STATIC_ROOT=static_root
            ), mock.patch.object(publisher, "upload_image", side_effect=fake_upload):
                result = await publisher.prepare_image_for_publish({"url": "/static/uploads/a.png"})

            self.assertEqual(result, uploaded)

    async def test_remote_image_url_keeps_platform_contract(self):
        publisher = _publisher()
        result = await publisher.prepare_image_for_publish(
            {"url": "https://img.alicdn.com/a.png", "width": 640, "height": 480}
        )
        self.assertEqual(result["url"], "https://img.alicdn.com/a.png")
        self.assertEqual(result["width"], 640)
        self.assertEqual(result["height"], 480)


if __name__ == "__main__":
    unittest.main()