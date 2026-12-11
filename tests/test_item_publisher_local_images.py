"""站内图片路径发布回归：仅允许上传目录内合法图片转存闲鱼 CDN，非法或缺失路径直接报错。

平台拿到 `static/uploads/images/x.png` 这种站内相对路径不会回本站取图，而是拼成
`img.alicdn.com/bao/uploaded/...` 返回 404，商品就变成无图状态。同时必须将本地读取
严格限制在 `static/uploads/images/` 内并排除人脸验证截图，避免任意文件读取与静默回退。
"""

import base64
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
        self.root = os.path.realpath(self._tmp.name)
        self.static_root = os.path.join(self.root, "static")
        self.upload_images_root = os.path.join(self.static_root, "uploads", "images")
        os.makedirs(os.path.join(self.upload_images_root, "nested"), exist_ok=True)
        os.makedirs(os.path.join(self.static_root, "js"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "qr_screenshots"), exist_ok=True)

        self.image_path = os.path.join(self.upload_images_root, "a.png")
        self.space_image_path = os.path.join(self.upload_images_root, "my photo.png")
        self.face_verify_path = os.path.join(self.upload_images_root, "face_verify_12345_20261211.jpg")
        self.face_verify_upper_path = os.path.join(self.upload_images_root, "FACE_VERIFY_12345.png")
        self.hidden_path = os.path.join(self.upload_images_root, ".gitkeep")
        self.other_upload_path = os.path.join(self.static_root, "uploads", "other.png")
        self.static_js_path = os.path.join(self.static_root, "js", "app.js")
        self.qr_path = os.path.join(self.root, "qr_screenshots", "qr.png")
        self.env_path = os.path.join(self.root, ".env")

        for path, content in (
            (self.image_path, b"\x89PNG\r\n\x1a\nimg"),
            (self.space_image_path, b"\x89PNG\r\n\x1a\nspace"),
            (self.face_verify_path, b"\xff\xd8\xffface"),
            (self.face_verify_upper_path, b"\x89PNG\r\n\x1a\nface"),
            (self.hidden_path, b""),
            (self.other_upload_path, b"\x89PNG\r\n\x1a\nother"),
            (self.static_js_path, b"console.log(1);"),
            (self.qr_path, b"\x89PNG\r\n\x1a\nqr"),
            (self.env_path, b"SECRET=1"),
        ):
            with open(path, "wb") as handle:
                handle.write(content)

        patcher = mock.patch.multiple(
            item_publisher_module,
            PROJECT_ROOT=self.root,
            STATIC_ROOT=self.static_root,
            UPLOAD_IMAGES_ROOT=self.upload_images_root,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_valid_upload_image_prefixes_resolve(self):
        publisher = _publisher()
        for url in (
            "static/uploads/images/a.png",
            "/static/uploads/images/a.png",
            "uploads/images/a.png",
            "/uploads/images/a.png",
        ):
            with self.subTest(url=url):
                self.assertEqual(publisher._resolve_local_image_path(url), self.image_path)

    def test_query_string_fragment_and_url_encoding_are_handled(self):
        publisher = _publisher()
        self.assertEqual(
            publisher._resolve_local_image_path("/static/uploads/images/a.png?v=2"),
            self.image_path,
        )
        self.assertEqual(
            publisher._resolve_local_image_path("static/uploads/images/a.png#frag"),
            self.image_path,
        )
        self.assertEqual(
            publisher._resolve_local_image_path("static/uploads/images/a.png#frag?v=2"),
            self.image_path,
        )
        self.assertEqual(
            publisher._resolve_local_image_path("/static/uploads/images/my%20photo.png?v=1"),
            self.space_image_path,
        )

    def test_remote_and_data_urls_return_none(self):
        publisher = _publisher()
        for url in (
            "https://img.alicdn.com/imgextra/i1/x.jpg",
            "HTTPS://img.alicdn.com/imgextra/i1/x.jpg",
            "http://example.com/a.png",
            "//img.alicdn.com/a.png",
            "data:image/png;base64,AAAA",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_rejects_paths_outside_upload_images_root(self):
        publisher = _publisher()
        for url in (
            "../outside.png",
            "static/../.env",
            "/static/../.env",
            "static/../qr_screenshots/qr.png",
            "static/js/app.js",
            "static/uploads/other.png",
            "uploads/other.png",
            "static/uploads/images/../../.env",
            "static/uploads/images/../../../etc/passwd",
            "static/uploads/images/%2e%2e/%2e%2e/.env",
            "static/uploads/images/%2e%2e/other.png",
            "file:///etc/passwd",
            "C:/Windows/win.ini",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_rejects_backslashes_hidden_files_missing_and_directories(self):
        publisher = _publisher()
        for url in (
            "static\\uploads\\images\\a.png",
            "static/uploads/images/%5c..%5c.env",
            "static/uploads/images/.gitkeep",
            "static/uploads/images/nested",
            "static/uploads/images/nope.png",
            "static/uploads/images/a.png\x00.jpg",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_rejects_face_verify_screenshots(self):
        publisher = _publisher()
        for url in (
            "static/uploads/images/face_verify_12345_20261211.jpg",
            "/static/uploads/images/FACE_VERIFY_12345.png",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publisher._resolve_local_image_path(url))

    def test_rejects_symlinks_escaping_root_or_targeting_face_verify(self):
        escape_link = os.path.join(self.upload_images_root, "escape.png")
        face_alias_link = os.path.join(self.upload_images_root, "alias.jpg")
        try:
            os.symlink(self.qr_path, escape_link)
            os.symlink(self.face_verify_path, face_alias_link)
        except OSError:
            self.skipTest("当前环境不支持创建符号链接")

        publisher = _publisher()
        self.assertIsNone(publisher._resolve_local_image_path("static/uploads/images/escape.png"))
        self.assertIsNone(publisher._resolve_local_image_path("static/uploads/images/alias.jpg"))


class PrepareImageForPublishTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.realpath(self._tmp.name)
        self.static_root = os.path.join(self.root, "static")
        self.upload_images_root = os.path.join(self.static_root, "uploads", "images")
        os.makedirs(self.upload_images_root, exist_ok=True)
        os.makedirs(os.path.join(self.root, "qr_screenshots"), exist_ok=True)

        self.payload = b"\x89PNG\r\n\x1a\nfake-bytes"
        self.image_path = os.path.join(self.upload_images_root, "a.png")
        with open(self.image_path, "wb") as handle:
            handle.write(self.payload)
        with open(os.path.join(self.upload_images_root, "empty.png"), "wb") as handle:
            handle.write(b"")
        with open(os.path.join(self.upload_images_root, "face_verify_1.jpg"), "wb") as handle:
            handle.write(b"face-bytes")
        with open(os.path.join(self.root, "qr_screenshots", "qr.png"), "wb") as handle:
            handle.write(b"qr-bytes")

        patcher = mock.patch.multiple(
            item_publisher_module,
            PROJECT_ROOT=self.root,
            STATIC_ROOT=self.static_root,
            UPLOAD_IMAGES_ROOT=self.upload_images_root,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_local_image_is_uploaded_instead_of_passed_through(self):
        publisher = _publisher()
        uploaded = {"url": "https://img.alicdn.com/imgextra/i1/a.png", "width": 800, "height": 800}

        async def fake_upload(*, image_bytes: bytes, filename: str):
            self.assertEqual(image_bytes, self.payload)
            self.assertEqual(filename, "a.png")
            return uploaded

        with mock.patch.object(publisher, "upload_image", side_effect=fake_upload):
            result = await publisher.prepare_image_for_publish({"url": "/static/uploads/images/a.png?v=1"})

        self.assertEqual(result, uploaded)

    async def test_sku_local_image_is_also_uploaded(self):
        publisher = _publisher()
        uploaded = {"url": "https://img.alicdn.com/imgextra/i1/sku.jpg", "width": 600, "height": 600}

        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock(return_value=uploaded)) as mocked_upload:
            prepared = await publisher.prepare_sku_config_for_publish(
                {
                    "enabled": True,
                    "properties": [
                        {
                            "name": "颜色",
                            "type": "default",
                            "support_image": True,
                            "values": [
                                {"value": "红色", "image": {"url": "static/uploads/images/a.png"}},
                                {"value": "蓝色", "image": None},
                            ],
                        }
                    ],
                    "items": [],
                }
            )

        mocked_upload.assert_awaited_once_with(image_bytes=self.payload, filename="a.png")
        self.assertEqual(prepared["properties"][0]["values"][0]["image"], uploaded)

    async def test_remote_image_url_passes_through_case_insensitively(self):
        publisher = _publisher()
        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock()) as mocked_upload:
            for url in (
                "https://img.alicdn.com/a.png",
                "HTTPS://img.alicdn.com/a.png",
                "//img.alicdn.com/a.png",
            ):
                with self.subTest(url=url):
                    result = await publisher.prepare_image_for_publish(
                        {"url": url, "width": 640, "height": 480}
                    )
                    self.assertEqual(result, {"url": url, "width": 640, "height": 480})
        mocked_upload.assert_not_awaited()

    async def test_data_uri_in_url_field_is_decoded_and_uploaded(self):
        publisher = _publisher()
        encoded = base64.b64encode(self.payload).decode("ascii")
        uploaded = {"url": "https://img.alicdn.com/imgextra/i1/data.jpg", "width": 800, "height": 800}

        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock(return_value=uploaded)) as mocked_upload:
            result = await publisher.prepare_image_for_publish(
                {"url": f"data:image/png;base64,{encoded}", "filename": "cover.png"}
            )

        self.assertEqual(result, uploaded)
        mocked_upload.assert_awaited_once_with(image_bytes=self.payload, filename="cover.png")

    async def test_invalid_data_uri_in_url_field_raises(self):
        publisher = _publisher()
        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock()) as mocked_upload:
            for bad_uri in (
                "data:text/plain;base64,AAAA",
                "data:image/png,raw-data",
                "data:image/png;base64,",
            ):
                with self.subTest(bad_uri=bad_uri), self.assertRaises(ValueError):
                    await publisher.prepare_image_for_publish({"url": bad_uri})
        mocked_upload.assert_not_awaited()

    async def test_missing_or_disallowed_local_path_raises_instead_of_passing_through(self):
        publisher = _publisher()
        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock()) as mocked_upload:
            for bad_path in (
                "static/uploads/images/missing.png",
                "/static/../qr_screenshots/qr.png",
                "static/uploads/images/face_verify_1.jpg",
                "static/js/app.js",
                "../secret.png",
            ):
                with self.subTest(bad_path=bad_path), self.assertRaises(ValueError):
                    await publisher.prepare_image_for_publish({"url": bad_path})
        mocked_upload.assert_not_awaited()

    async def test_empty_or_oversized_local_image_raises(self):
        publisher = _publisher()
        with mock.patch.object(publisher, "upload_image", new=mock.AsyncMock()) as mocked_upload:
            with self.assertRaisesRegex(ValueError, "内容为空"):
                await publisher.prepare_image_for_publish({"url": "static/uploads/images/empty.png"})

            with mock.patch.object(item_publisher_module, "MAX_LOCAL_IMAGE_BYTES", 8):
                with self.assertRaisesRegex(ValueError, "超过大小限制"):
                    await publisher.prepare_image_for_publish({"url": "static/uploads/images/a.png"})

        mocked_upload.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
