"""滑块调试快照（logs/slider_debug）清理与 .dockerignore 防护测试。"""

import asyncio
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from utils import slider_debug_cleanup as cleanup_mod


def _write_snapshot_group(
    directory: Path,
    base_name: str,
    *,
    mtime: float,
    payload_bytes: int = 1024,
    include_frame: bool = False,
) -> list[Path]:
    paths = [
        directory / f"{base_name}.png",
        directory / f"{base_name}.html",
        directory / f"{base_name}.json",
    ]
    if include_frame:
        paths.append(directory / f"{base_name}__frame.html")
    for idx, path in enumerate(paths):
        path.write_bytes((b"x" * payload_bytes) if idx == 0 else b"{}")
        os.utime(path, (mtime, mtime))
    return paths


class SliderDebugCleanupTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]
        cache_tmp = self.repo_root / ".agent-cache" / "test"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        self.temp_dir_obj = tempfile.TemporaryDirectory(dir=str(cache_tmp))
        self.addCleanup(self.temp_dir_obj.cleanup)
        self.debug_dir = Path(self.temp_dir_obj.name) / "slider_debug"
        self.debug_dir.mkdir(parents=True, exist_ok=True)

    def test_cleanup_removes_expired_groups_and_preserves_symlinks_and_subdirs(self):
        now = 1_800_000_000.0
        _write_snapshot_group(self.debug_dir, "acc1_fail_old", mtime=now - 10 * 86400, include_frame=True)
        _write_snapshot_group(self.debug_dir, "acc1_fail_new", mtime=now - 1 * 86400)

        # 不应误删子目录或符号链接指向的外部文件
        outside = Path(self.temp_dir_obj.name) / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        symlink_path = self.debug_dir / "acc1_link.png"
        os.symlink(outside, symlink_path)
        subdir = self.debug_dir / "nested"
        subdir.mkdir()

        summary = cleanup_mod.cleanup_slider_debug_snapshots(
            str(self.debug_dir),
            max_age_days=7,
            max_snapshots=100,
            max_total_mb=200,
            now=now,
        )

        self.assertEqual(summary["removed_groups"], 1)
        self.assertEqual(summary["removed_files"], 4)
        self.assertEqual(summary["remaining_files"], 3)
        self.assertFalse((self.debug_dir / "acc1_fail_old.png").exists())
        self.assertFalse((self.debug_dir / "acc1_fail_old__frame.html").exists())
        self.assertTrue((self.debug_dir / "acc1_fail_new.png").exists())
        self.assertTrue(outside.exists())
        self.assertTrue(symlink_path.is_symlink())
        self.assertTrue(subdir.is_dir())

    def test_cleanup_enforces_max_snapshots_keeping_newest_groups(self):
        now = 1_800_000_000.0
        for idx in range(5):
            _write_snapshot_group(self.debug_dir, f"acc1_case_{idx}", mtime=now - (5 - idx) * 60)

        summary = cleanup_mod.cleanup_slider_debug_snapshots(
            str(self.debug_dir),
            max_age_days=30,
            max_snapshots=2,
            max_total_mb=200,
            now=now,
        )

        self.assertEqual(summary["removed_groups"], 3)
        self.assertEqual(summary["removed_files"], 9)
        self.assertEqual(summary["remaining_files"], 6)
        self.assertFalse((self.debug_dir / "acc1_case_0.png").exists())
        self.assertFalse((self.debug_dir / "acc1_case_2.png").exists())
        self.assertTrue((self.debug_dir / "acc1_case_3.png").exists())
        self.assertTrue((self.debug_dir / "acc1_case_4.png").exists())

    def test_cleanup_enforces_max_total_mb_cap(self):
        now = 1_800_000_000.0
        # 每组约 0.6 MB，3 组共 1.8 MB，上限 1.0 MB -> 应淘汰最旧的 2 组，只留最新的 1 组
        chunk = 600 * 1024
        for idx in range(3):
            _write_snapshot_group(
                self.debug_dir,
                f"acc1_big_{idx}",
                mtime=now - (3 - idx) * 10,
                payload_bytes=chunk,
            )

        summary = cleanup_mod.cleanup_slider_debug_snapshots(
            str(self.debug_dir),
            max_age_days=30,
            max_snapshots=100,
            max_total_mb=1.0,
            now=now,
        )

        self.assertEqual(summary["removed_groups"], 2)
        self.assertFalse((self.debug_dir / "acc1_big_0.png").exists())
        self.assertFalse((self.debug_dir / "acc1_big_1.png").exists())
        self.assertTrue((self.debug_dir / "acc1_big_2.png").exists())
        self.assertLessEqual(summary["remaining_bytes"], 1024 * 1024)

    def test_write_throttle_and_enable_flag(self):
        with mock.patch.dict(os.environ, {"SLIDER_DEBUG_SNAPSHOT_ENABLED": "false"}):
            self.assertFalse(cleanup_mod.is_slider_debug_snapshot_enabled())
        with mock.patch.dict(os.environ, {"SLIDER_DEBUG_SNAPSHOT_ENABLED": "true"}):
            self.assertTrue(cleanup_mod.is_slider_debug_snapshot_enabled())

        cleanup_mod._LAST_WRITE_CLEANUP_TS = 0.0
        first = cleanup_mod.maybe_cleanup_slider_debug_snapshots(str(self.debug_dir), min_interval_seconds=60.0)
        second = cleanup_mod.maybe_cleanup_slider_debug_snapshots(str(self.debug_dir), min_interval_seconds=60.0)
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_periodic_loop_runs_immediately_then_cancels_cleanly(self):
        calls = []

        def fake_cleanup(debug_dir=None):
            calls.append(debug_dir)
            return {"removed_files": 0}

        async def run_once():
            with mock.patch.object(cleanup_mod, "cleanup_slider_debug_snapshots", side_effect=fake_cleanup):
                task = asyncio.create_task(
                    cleanup_mod.slider_debug_cleanup_loop(str(self.debug_dir), interval_seconds=3600)
                )
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(run_once())
        self.assertEqual(calls, [str(self.debug_dir)])

    def test_dockerignore_excludes_browser_data_and_runtime_artifacts(self):
        dockerignore = (self.repo_root / ".dockerignore").read_text(encoding="utf-8")
        lines = {line.strip() for line in dockerignore.splitlines() if line.strip() and not line.strip().startswith("#")}
        for expected in ("browser_data/", "qr_screenshots/", "update_backup/", "*.log.*", ".agent-cache/"):
            self.assertIn(expected, lines, f".dockerignore 缺少排除项: {expected}")


if __name__ == "__main__":
    unittest.main()
