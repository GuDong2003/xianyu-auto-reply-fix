"""network_utils IPv6 探测降级 + build_cookies Retry 上限 单测。"""

import asyncio
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import network_utils


class NetworkUtilsTests(unittest.TestCase):
    def setUp(self):
        from urllib3.util import connection as urllib3_conn

        self._saved_gai_family = urllib3_conn.allowed_gai_family
        self._saved_original = network_utils._original_gai_family
        self._saved_env = os.environ.get("AIOHTTP_IP_FAMILY")
        os.environ.pop("AIOHTTP_IP_FAMILY", None)
        network_utils.reset_ip_family_cache()
        network_utils._original_gai_family = None

    def tearDown(self):
        from urllib3.util import connection as urllib3_conn

        urllib3_conn.allowed_gai_family = self._saved_gai_family
        network_utils._original_gai_family = self._saved_original
        network_utils.reset_ip_family_cache()
        if self._saved_env is None:
            os.environ.pop("AIOHTTP_IP_FAMILY", None)
        else:
            os.environ["AIOHTTP_IP_FAMILY"] = self._saved_env

    def test_ipv6_available_cache(self):
        """探测结果带 TTL 缓存：第二次调用不再重复探测。"""
        with mock.patch.object(network_utils, "_probe_ipv6_host_sync", return_value=False) as probe:
            self.assertFalse(network_utils.ipv6_available())
            self.assertFalse(network_utils.ipv6_available())  # 命中缓存
            self.assertEqual(probe.call_count, len(network_utils._IPV6_PROBE_HOSTS))

        network_utils.reset_ip_family_cache()
        with mock.patch.object(network_utils, "_probe_ipv6_host_sync", return_value=True):
            self.assertTrue(network_utils.ipv6_available())

    def test_detect_aiohttp_family_env_override(self):
        """AIOHTTP_IP_FAMILY 环境变量强制覆盖，跳过探测。"""
        with mock.patch.object(network_utils, "_probe_ipv6_host_sync") as probe:
            with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": "ipv4"}):
                self.assertEqual(asyncio.run(network_utils.detect_aiohttp_family()), socket.AF_INET)
            with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": "auto"}):
                self.assertEqual(asyncio.run(network_utils.detect_aiohttp_family()), socket.AF_UNSPEC)
            probe.assert_not_called()

    def test_configure_urllib3_ip_family_apply_and_restore(self):
        """无 IPv6 时替换 allowed_gai_family 为 AF_INET，auto 覆盖或 IPv6 恢复均可还原。"""
        fake_conn = mock.MagicMock()
        orig_fn = lambda: socket.AF_UNSPEC
        fake_conn.allowed_gai_family = orig_fn
        with mock.patch("urllib3.util.connection", fake_conn), \
             mock.patch.object(network_utils, "ipv6_available", return_value=False), \
             mock.patch.object(network_utils, "_log_info") as log_info:
            network_utils.configure_urllib3_ip_family()
            self.assertEqual(fake_conn.allowed_gai_family(), socket.AF_INET)
            self.assertIs(network_utils._original_gai_family, orig_fn)
            # 重复调用不再重复打日志
            network_utils.configure_urllib3_ip_family()
            self.assertEqual(log_info.call_count, 1)

            with mock.patch.dict(os.environ, {"AIOHTTP_IP_FAMILY": "auto"}):
                network_utils.configure_urllib3_ip_family()
                self.assertIs(fake_conn.allowed_gai_family, orig_fn)
                self.assertIsNone(network_utils._original_gai_family)

        # IPv6 探测恢复为可用时也能还原原始实现
        with mock.patch("urllib3.util.connection", fake_conn), \
             mock.patch.object(network_utils, "ipv6_available", side_effect=[False, True]), \
             mock.patch.object(network_utils, "_log_info"):
            network_utils.configure_urllib3_ip_family()
            self.assertEqual(fake_conn.allowed_gai_family(), socket.AF_INET)
            network_utils.configure_urllib3_ip_family()
            self.assertIs(fake_conn.allowed_gai_family, orig_fn)
            self.assertIsNone(network_utils._original_gai_family)

    def test_build_retry_session_retry_limits(self):
        """Retry 只重试建连，total=2，不放开 read/status/POST 重放，且触发 IPv6 降级入口。"""
        from utils.build_cookies import _build_retry_session

        with mock.patch.object(network_utils, "configure_urllib3_ip_family") as configure_mock:
            s = _build_retry_session()
        configure_mock.assert_called_once()
        retry = s.adapters["https://"].max_retries
        self.assertEqual(retry.total, 2)
        self.assertEqual(retry.connect, 2)
        self.assertEqual(retry.read, 0)
        self.assertEqual(retry.status, 0)
        self.assertNotIn("POST", retry.allowed_methods)
        self.assertFalse(retry.status_forcelist)


if __name__ == "__main__":
    unittest.main()
