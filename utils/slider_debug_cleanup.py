"""滑块调试快照（logs/slider_debug）的保留策略与定期清理。"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

DEFAULT_SLIDER_DEBUG_DIR = os.path.join("logs", "slider_debug")
DEFAULT_MAX_AGE_DAYS = 7.0
DEFAULT_MAX_SNAPSHOTS = 100
DEFAULT_MAX_TOTAL_MB = 200.0
DEFAULT_CLEANUP_INTERVAL_SECONDS = 3600
DEFAULT_WRITE_THROTTLE_SECONDS = 60.0

_SNAPSHOT_SUFFIXES = (
    "__frame.html",
    ".html",
    ".json",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
)

_CLEANUP_LOCK = threading.Lock()
_LAST_WRITE_CLEANUP_TS = 0.0


def _read_env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def _read_env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def is_slider_debug_snapshot_enabled() -> bool:
    """是否允许保存滑块失败调试快照（默认开启，可通过 SLIDER_DEBUG_SNAPSHOT_ENABLED=false 关闭）。"""
    raw = os.getenv("SLIDER_DEBUG_SNAPSHOT_ENABLED")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _snapshot_group_key(filename: str) -> str:
    """将同一次快照生成的 .png / .html / __frame.html / .json 归入同一组。"""
    for suffix in _SNAPSHOT_SUFFIXES:
        if filename.endswith(suffix) and len(filename) > len(suffix):
            return filename[: -len(suffix)]
    return filename


def cleanup_slider_debug_snapshots(
    debug_dir: Optional[str] = None,
    *,
    max_age_days: Optional[float] = None,
    max_snapshots: Optional[int] = None,
    max_total_mb: Optional[float] = None,
    now: Optional[float] = None,
) -> Dict[str, int]:
    """按过期天数、最大快照组数与目录总大小上限清理滑块调试快照。

    采用三道上限（先清超期，再按最旧优先裁切超组数与超体积），跳过符号链接和子目录。
    """
    target_dir = debug_dir or os.getenv("SLIDER_DEBUG_DIR", "").strip() or DEFAULT_SLIDER_DEBUG_DIR
    effective_max_age_days = (
        DEFAULT_MAX_AGE_DAYS if max_age_days is None else float(max_age_days)
    ) if max_age_days is not None else _read_env_float("SLIDER_DEBUG_MAX_AGE_DAYS", DEFAULT_MAX_AGE_DAYS, minimum=0.0)
    effective_max_snapshots = (
        max(0, int(max_snapshots))
        if max_snapshots is not None
        else _read_env_int("SLIDER_DEBUG_MAX_SNAPSHOTS", DEFAULT_MAX_SNAPSHOTS, minimum=0)
    )
    effective_max_total_mb = (
        max(0.0, float(max_total_mb))
        if max_total_mb is not None
        else _read_env_float("SLIDER_DEBUG_MAX_TOTAL_MB", DEFAULT_MAX_TOTAL_MB, minimum=0.0)
    )
    max_total_bytes = int(effective_max_total_mb * 1024 * 1024) if effective_max_total_mb > 0 else 0
    current_ts = time.time() if now is None else float(now)
    cutoff_ts = current_ts - (effective_max_age_days * 86400.0) if effective_max_age_days > 0 else None

    result = {
        "removed_files": 0,
        "removed_groups": 0,
        "freed_bytes": 0,
        "remaining_files": 0,
        "remaining_bytes": 0,
    }

    if not os.path.isdir(target_dir):
        return result

    with _CLEANUP_LOCK:
        groups: Dict[str, List[Tuple[str, float, int]]] = {}
        try:
            with os.scandir(target_dir) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    group_key = _snapshot_group_key(entry.name)
                    groups.setdefault(group_key, []).append((entry.path, float(st.st_mtime), int(st.st_size)))
        except OSError as exc:
            logger.debug(f"扫描滑块调试快照目录失败 ({target_dir}): {exc}")
            return result

        if not groups:
            return result

        # 按每组最新文件的 mtime 从旧到新排序
        ordered_groups: List[Tuple[str, float, int, List[Tuple[str, float, int]]]] = []
        for group_key, files in groups.items():
            group_mtime = max(item[1] for item in files)
            group_size = sum(item[2] for item in files)
            ordered_groups.append((group_key, group_mtime, group_size, files))
        ordered_groups.sort(key=lambda item: (item[1], item[0]))

        to_delete: List[Tuple[str, float, int, List[Tuple[str, float, int]]]] = []
        kept: List[Tuple[str, float, int, List[Tuple[str, float, int]]]] = []

        # 1) 过期清理
        for group in ordered_groups:
            if cutoff_ts is not None and group[1] < cutoff_ts:
                to_delete.append(group)
            else:
                kept.append(group)

        # 2) 按快照组数上限清理最旧项
        if effective_max_snapshots > 0 and len(kept) > effective_max_snapshots:
            overflow = len(kept) - effective_max_snapshots
            to_delete.extend(kept[:overflow])
            kept = kept[overflow:]

        # 3) 按总占用空间上限清理最旧项
        if max_total_bytes > 0 and kept:
            total_kept_bytes = sum(group[2] for group in kept)
            trim_idx = 0
            while trim_idx < len(kept) and total_kept_bytes > max_total_bytes:
                total_kept_bytes -= kept[trim_idx][2]
                to_delete.append(kept[trim_idx])
                trim_idx += 1
            if trim_idx > 0:
                kept = kept[trim_idx:]

        removed_files = 0
        removed_groups = 0
        freed_bytes = 0
        for _group_key, _group_mtime, _group_size, files in to_delete:
            group_had_deletion = False
            for path, _mtime, size in files:
                try:
                    os.unlink(path)
                    removed_files += 1
                    freed_bytes += size
                    group_had_deletion = True
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    logger.debug(f"删除过期滑块调试快照失败 ({path}): {exc}")
            if group_had_deletion:
                removed_groups += 1

        remaining_files = sum(len(group[3]) for group in kept)
        remaining_bytes = sum(group[2] for group in kept)

        result.update(
            {
                "removed_files": removed_files,
                "removed_groups": removed_groups,
                "freed_bytes": freed_bytes,
                "remaining_files": remaining_files,
                "remaining_bytes": remaining_bytes,
            }
        )

    if result["removed_files"] > 0:
        freed_mb = result["freed_bytes"] / (1024 * 1024)
        remaining_mb = result["remaining_bytes"] / (1024 * 1024)
        logger.info(
            f"滑块调试快照清理完成: 删除 {result['removed_groups']} 组/{result['removed_files']} 个文件 "
            f"(释放 {freed_mb:.2f} MB), 剩余 {result['remaining_files']} 个文件 ({remaining_mb:.2f} MB)"
        )

    return result


def maybe_cleanup_slider_debug_snapshots(
    debug_dir: Optional[str] = None,
    *,
    min_interval_seconds: float = DEFAULT_WRITE_THROTTLE_SECONDS,
) -> Optional[Dict[str, int]]:
    """写入调试快照后的节流清理入口，避免高频失败时反复全量扫描目录。"""
    global _LAST_WRITE_CLEANUP_TS
    now = time.monotonic()
    if min_interval_seconds > 0 and (now - _LAST_WRITE_CLEANUP_TS) < min_interval_seconds:
        return None
    _LAST_WRITE_CLEANUP_TS = now
    return cleanup_slider_debug_snapshots(debug_dir=debug_dir)


async def slider_debug_cleanup_loop(
    debug_dir: Optional[str] = None,
    *,
    interval_seconds: Optional[int] = None,
) -> None:
    """后台定期清理滑块调试快照（启动后立即执行一次，之后按周期轮询）。"""
    effective_interval = (
        max(60, int(interval_seconds))
        if interval_seconds is not None
        else _read_env_int(
            "SLIDER_DEBUG_CLEANUP_INTERVAL_SECONDS",
            DEFAULT_CLEANUP_INTERVAL_SECONDS,
            minimum=60,
        )
    )
    while True:
        try:
            await asyncio.to_thread(cleanup_slider_debug_snapshots, debug_dir)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"滑块调试快照定期清理异常: {exc}")
        await asyncio.sleep(effective_interval)
