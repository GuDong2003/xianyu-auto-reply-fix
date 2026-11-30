"""管理端静态资源合并与内容哈希版本化。"""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import threading
from typing import Dict, List, Optional, Set, Tuple, Union

from loguru import logger


HASH_LENGTH = 12
DEFAULT_ASSET_VERSION = '1.0.0'

_LOCAL_IMPORT_RE = re.compile(
    r'^\s*@import\s+(?:url\(\s*(["\']?)([^)"\'\s]+)\1\s*\)|(["\'])([^"\'\s]+)\3)\s*;\s*$'
)
_CHARSET_RE = re.compile(r'^\s*@charset\s+["\'][^"\']+["\']\s*;\s*', re.IGNORECASE)
_APP_CSS_URL_RE = re.compile(r'/static/css/app\.css(?:\?v=[^"\'\s>]+)?')
_STATIC_JS_URL_RE = re.compile(r'/static/js/([A-Za-z0-9._-]+\.js)(?:\?v=[^"\'\s>]+)?')

_CACHE_LOCK = threading.Lock()
_CSS_BUNDLE_CACHE: Dict[str, Tuple[Tuple[Tuple[str, Optional[Tuple[int, int]]], ...], 'CssBundle']] = {}
_FILE_HASH_CACHE: Dict[str, Tuple[Tuple[int, int], str]] = {}


@dataclass(frozen=True)
class CssBundle:
    """合并后的 CSS 字节内容与版本元信息。"""

    content: bytes
    version: str
    etag: str
    files: Tuple[Path, ...]


def _stat_key(path: Path) -> Optional[Tuple[int, int]]:
    """返回用于缓存校验的 (mtime_ns, size)；文件不存在时返回 None。"""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _strip_bom_and_charset(text: str) -> str:
    """移除子样式表开头的 BOM 与 @charset 声明，避免合并后语法无效。"""
    cleaned = text.lstrip('\ufeff')
    return _CHARSET_RE.sub('', cleaned, count=1)


def _is_external_css_target(target: str) -> bool:
    lower = target.lower()
    return lower.startswith(('http://', 'https://', '//', 'data:'))


def _resolve_local_css_import(css_root: Path, current_file: Path, raw_target: str) -> Optional[Path]:
    """解析并校验位于 static/css 目录内的本地 @import 目标路径。"""
    target = raw_target.strip()
    if not target or target.startswith('/'):
        return None

    target_path = target.split('?', 1)[0].split('#', 1)[0]
    if not target_path.lower().endswith('.css'):
        return None

    resolved_root = css_root.resolve()
    candidate = (current_file.parent / target_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _collect_css_content(
    css_root: Path,
    current_file: Path,
    visited: Set[Path],
    tracked_files: List[Path],
    is_entry: bool = False,
) -> str:
    resolved_current = current_file.resolve()
    if resolved_current in visited:
        return ''
    visited.add(resolved_current)
    tracked_files.append(resolved_current)

    raw_text = resolved_current.read_text(encoding='utf-8')
    text = raw_text.lstrip('\ufeff') if is_entry else _strip_bom_and_charset(raw_text)
    chunks: List[str] = []

    for line in text.splitlines(keepends=True):
        match = _LOCAL_IMPORT_RE.match(line)
        if not match:
            chunks.append(line)
            continue

        raw_target = (match.group(2) or match.group(4) or '').strip()
        if _is_external_css_target(raw_target):
            chunks.append(line)
            continue

        imported_path = _resolve_local_css_import(css_root, resolved_current, raw_target)
        if imported_path is None:
            logger.warning(f"跳过非法 CSS @import 路径: {raw_target}")
            continue

        if not imported_path.is_file():
            tracked_files.append(imported_path)
            logger.warning(f"跳过不存在的 CSS @import 文件: {imported_path.name}")
            continue

        if imported_path in visited:
            continue

        rel_name = imported_path.relative_to(css_root.resolve()).as_posix()
        nested = _collect_css_content(css_root, imported_path, visited, tracked_files, is_entry=False)
        if nested and not nested.endswith('\n'):
            nested += '\n'
        chunks.append(f'/* === {rel_name} === */\n{nested}')

    return ''.join(chunks)


def get_bundled_app_css(static_dir: Union[str, Path]) -> Optional[CssBundle]:
    """按 app.css 的 @import 顺序动态合并所有本地子样式表并按文件 stat 缓存。"""
    static_root = Path(static_dir)
    css_root = static_root / 'css'
    entry_path = css_root / 'app.css'
    if not entry_path.is_file():
        return None

    cache_key = str(entry_path.resolve())
    with _CACHE_LOCK:
        cached = _CSS_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            signature, bundle = cached
            if all(_stat_key(Path(path_str)) == stat_val for path_str, stat_val in signature):
                return bundle

        tracked_files: List[Path] = []
        visited: Set[Path] = set()
        try:
            merged_text = _collect_css_content(
                css_root=css_root,
                current_file=entry_path,
                visited=visited,
                tracked_files=tracked_files,
                is_entry=True,
            )
        except OSError as exc:
            logger.warning(f"读取样式表 {entry_path} 失败: {exc}")
            return None

        content = merged_text.encode('utf-8')
        version = hashlib.sha256(content).hexdigest()[:HASH_LENGTH]
        bundle = CssBundle(
            content=content,
            version=version,
            etag=f'"{version}"',
            files=tuple(tracked_files),
        )
        signature = tuple((str(path), _stat_key(path)) for path in tracked_files)
        _CSS_BUNDLE_CACHE[cache_key] = (signature, bundle)
        return bundle


def get_file_content_version(file_path: Union[str, Path], default: str = DEFAULT_ASSET_VERSION) -> str:
    """计算静态文件的短 SHA-256 内容哈希，并基于 (mtime_ns, size) 做内存缓存。"""
    path = Path(file_path)
    stat_val = _stat_key(path)
    if stat_val is None:
        return default

    cache_key = str(path.resolve())
    with _CACHE_LOCK:
        cached = _FILE_HASH_CACHE.get(cache_key)
        if cached is not None and cached[0] == stat_val:
            return cached[1]

        try:
            digest = hashlib.sha256()
            with path.open('rb') as fp:
                for chunk in iter(lambda: fp.read(65536), b''):
                    digest.update(chunk)
        except OSError as exc:
            logger.warning(f"计算静态文件 {path} 哈希失败: {exc}")
            return default

        version = digest.hexdigest()[:HASH_LENGTH]
        _FILE_HASH_CACHE[cache_key] = (stat_val, version)
        return version


def inject_admin_asset_versions(html_content: str, static_dir: Union[str, Path]) -> str:
    """为管理页面引用的 app.css 及 /static/js/*.js 统一注入基于内容哈希的版本参数。"""
    static_root = Path(static_dir)
    js_root = (static_root / 'js').resolve()

    bundle = get_bundled_app_css(static_root)
    css_version = bundle.version if bundle is not None else DEFAULT_ASSET_VERSION
    updated = _APP_CSS_URL_RE.sub(f'/static/css/app.css?v={css_version}', html_content)

    def _replace_js(match: re.Match) -> str:
        filename = match.group(1)
        candidate = (js_root / filename).resolve()
        try:
            candidate.relative_to(js_root)
        except ValueError:
            return match.group(0)
        if not candidate.is_file():
            return match.group(0)
        version = get_file_content_version(candidate)
        return f'/static/js/{filename}?v={version}'

    return _STATIC_JS_URL_RE.sub(_replace_js, updated)


def etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """按 RFC 9110 弱比较规则判断 If-None-Match 是否命中当前 ETag。"""
    if not if_none_match:
        return False

    def _strip_weak(tag: str) -> str:
        cleaned = tag.strip()
        if cleaned.startswith('W/'):
            cleaned = cleaned[2:].strip()
        return cleaned

    target = _strip_weak(etag)
    for item in if_none_match.split(','):
        candidate = item.strip()
        if candidate == '*' or _strip_weak(candidate) == target:
            return True
    return False


def clear_static_asset_caches() -> None:
    """清空静态资源内存缓存（供测试使用）。"""
    with _CACHE_LOCK:
        _CSS_BUNDLE_CACHE.clear()
        _FILE_HASH_CACHE.clear()
