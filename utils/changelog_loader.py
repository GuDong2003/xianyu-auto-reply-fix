"""解析并按页提供 static/update_log.txt 的版本更新日志与轻量时间轴索引。"""

from __future__ import annotations

from pathlib import Path
import re
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

_ICON_CATEGORY_MAP: Dict[str, Tuple[str, str]] = {
    '🎉': ('feature', '新功能'),
    '⚡': ('optimize', '优化'),
    '🔧': ('fix', '修复'),
    '🔒': ('security', '安全'),
    '📚': ('docs', '文档'),
}

_PREFIX_CATEGORY_MAP: Dict[str, Tuple[str, str]] = {
    '新功能': ('feature', '新功能'),
    '优化': ('optimize', '优化'),
    '修复': ('fix', '修复'),
    '安全': ('security', '安全'),
    '文档': ('docs', '文档'),
}

_NUMBERED_LINE_RE = re.compile(r'^(\D*?)(\d+)\.\s*(.+)$')
_RELEASE_HEADER_RE = re.compile(
    r'^发布\s+(v\d+(?:\.\d+)+)(?:[（(](\d{4}-\d{2}-\d{2})[）)])?[：:]\s*(.*)$'
)
_BRACKET_PREFIX_RE = re.compile(r'^【(.+?)】(.+)$')

_cache_lock = Lock()
_cached_key: Optional[Tuple[str, int, int]] = None
_cached_releases: List[Dict[str, Any]] = []


def normalize_update_log_line(raw_line: str) -> str:
    line = str(raw_line or '').strip()
    if line.startswith("'"):
        line = line[1:]
    line = re.sub(r"',?\s*$", '', line)
    line = re.sub(r'；\s*$', '', line)
    return line.strip()


def _build_change_item(icon: str, update_text: str) -> Dict[str, str]:
    if icon in _ICON_CATEGORY_MAP:
        change_type, label = _ICON_CATEGORY_MAP[icon]
        return {'type': change_type, 'label': label, 'text': update_text}

    prefix_match = _BRACKET_PREFIX_RE.match(update_text)
    if prefix_match and prefix_match.group(1) in _PREFIX_CATEGORY_MAP:
        change_type, label = _PREFIX_CATEGORY_MAP[prefix_match.group(1)]
        return {'type': change_type, 'label': label, 'text': prefix_match.group(2).strip()}

    return {'type': 'feature', 'label': '更新', 'text': update_text}


def parse_update_log_content(content: str) -> List[Dict[str, Any]]:
    """解析 update_log.txt 为结构化版本列表（按时间倒序）。"""
    releases: List[Dict[str, Any]] = []
    current_release: Optional[Dict[str, Any]] = None

    for raw_line in str(content or '').splitlines():
        line = normalize_update_log_line(raw_line)
        if not line:
            continue

        numbered_match = _NUMBERED_LINE_RE.match(line)
        if not numbered_match:
            continue

        icon_text, number_text, numbered_text = numbered_match.groups()
        icon = icon_text.strip()
        item_number = int(number_text)

        release_match = _RELEASE_HEADER_RE.match(numbered_text)
        update_text = numbered_text
        if release_match:
            version = release_match.group(1)
            date_str = release_match.group(2) or ''
            month_str = date_str[:7] if len(date_str) >= 7 else ''
            current_release = {
                'index': len(releases),
                'version': version,
                'date': date_str,
                'month': month_str,
                'changes': [],
            }
            releases.append(current_release)
            update_text = release_match.group(3).strip()
        elif item_number == 1:
            # 遇到缺少“发布 vX”标题的旧日志分组时停止，避免版本边界错位
            break

        if current_release is None or not update_text:
            continue

        current_release['changes'].append(_build_change_item(icon, update_text))

    return releases


def load_cached_changelog_releases(static_dir: str) -> List[Dict[str, Any]]:
    """按文件 mtime/size 缓存解析后的更新日志，避免重复读盘。"""
    global _cached_key, _cached_releases

    log_path = Path(static_dir) / 'update_log.txt'
    if not log_path.is_file():
        return []

    stat = log_path.stat()
    cache_key = (str(log_path.resolve()), stat.st_mtime_ns, stat.st_size)

    with _cache_lock:
        if _cached_key == cache_key:
            return _cached_releases

    content = log_path.read_text(encoding='utf-8')
    parsed = parse_update_log_content(content)

    with _cache_lock:
        _cached_key = cache_key
        _cached_releases = parsed
        return _cached_releases


def get_paginated_changelog(
    static_dir: str,
    *,
    offset: int = 0,
    limit: int = 6,
    include_index: bool = False,
) -> Dict[str, Any]:
    """返回分页后的版本明细与可选轻量时间轴索引。"""
    releases = load_cached_changelog_releases(static_dir)
    total = len(releases)
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(50, int(limit)))

    items = releases[safe_offset:safe_offset + safe_limit]
    has_more = (safe_offset + len(items)) < total

    payload: Dict[str, Any] = {
        'total': total,
        'offset': safe_offset,
        'limit': safe_limit,
        'has_more': has_more,
        'items': items,
    }
    if include_index:
        payload['timeline_index'] = [
            {
                'index': rel['index'],
                'version': rel['version'],
                'date': rel['date'],
                'month': rel['month'],
            }
            for rel in releases
        ]
    return payload
