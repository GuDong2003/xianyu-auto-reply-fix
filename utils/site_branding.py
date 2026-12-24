"""站点品牌配置（站点名称、自定义 Logo 与网页 Favicon）读写与校验。"""

from __future__ import annotations

import hashlib
import html as html_lib
import io
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PIL import Image, UnidentifiedImageError

DEFAULT_SITE_NAME = '闲鱼管理系统'
MAX_SITE_NAME_LENGTH = 24
DEFAULT_ICON_URL = '/static/favicon.png'
MAX_BRANDING_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MB

BRANDING_SLOTS = frozenset({'logo', 'favicon'})

ALLOWED_BRANDING_FORMATS: Dict[str, Tuple[str, str]] = {
    'PNG': ('.png', 'image/png'),
    'JPEG': ('.jpg', 'image/jpeg'),
    'WEBP': ('.webp', 'image/webp'),
    'ICO': ('.ico', 'image/x-icon'),
}

EXT_TO_MEDIA_TYPE: Dict[str, str] = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.ico': 'image/x-icon',
}

SETTING_KEY_SITE_NAME = 'site_name'
SETTING_KEY_LOGO_FILE = 'site_logo_file'
SETTING_KEY_LOGO_VERSION = 'site_logo_version'
SETTING_KEY_FAVICON_FILE = 'site_favicon_file'
SETTING_KEY_FAVICON_VERSION = 'site_favicon_version'


def _slot_setting_keys(slot: str) -> Tuple[str, str]:
    normalized = str(slot or '').strip().lower()
    if normalized == 'logo':
        return SETTING_KEY_LOGO_FILE, SETTING_KEY_LOGO_VERSION
    if normalized == 'favicon':
        return SETTING_KEY_FAVICON_FILE, SETTING_KEY_FAVICON_VERSION
    raise ValueError(f'不支持的品牌图标槽位: {slot}')


def get_branding_dir(db_manager: Any) -> Path:
    """持久化目录位于数据库所在 data/ 目录下的 branding/ 子目录。"""
    db_path = getattr(db_manager, 'db_path', None) or 'data/xianyu_data.db'
    return Path(os.path.abspath(str(db_path))).parent / 'branding'


def normalize_site_name(raw_name: Any) -> str:
    text = str(raw_name or '').strip()
    if not text:
        return DEFAULT_SITE_NAME
    if len(text) > MAX_SITE_NAME_LENGTH:
        raise ValueError(f'站点名称不能超过 {MAX_SITE_NAME_LENGTH} 个字符')
    return text


def _resolve_existing_slot_file(db_manager: Any, slot: str) -> Tuple[Optional[Path], str]:
    file_key, version_key = _slot_setting_keys(slot)
    filename = str(db_manager.get_system_setting(file_key) or '').strip()
    version = str(db_manager.get_system_setting(version_key) or '').strip()
    if not filename:
        return None, ''

    # 严格限制为单段安全文件名，防止路径穿越
    if '/' in filename or '\\' in filename or '..' in filename:
        return None, ''

    branding_dir = get_branding_dir(db_manager)
    try:
        resolved_dir = branding_dir.resolve()
        candidate = (branding_dir / filename).resolve()
    except OSError:
        return None, ''

    if candidate.parent != resolved_dir or not candidate.is_file():
        return None, ''

    if not version:
        try:
            version = hashlib.sha256(candidate.read_bytes()).hexdigest()[:12]
        except OSError:
            version = '1'
    return candidate, version


def get_public_site_branding(db_manager: Any) -> Dict[str, Any]:
    """返回公开的站点品牌配置，供页面直出与前端实时刷新使用。"""
    raw_name = str(db_manager.get_system_setting(SETTING_KEY_SITE_NAME) or '').strip()
    site_name = raw_name[:MAX_SITE_NAME_LENGTH] if raw_name else DEFAULT_SITE_NAME

    logo_path, logo_version = _resolve_existing_slot_file(db_manager, 'logo')
    favicon_path, favicon_version = _resolve_existing_slot_file(db_manager, 'favicon')

    has_custom_logo = logo_path is not None
    has_custom_favicon = favicon_path is not None

    logo_url = f'/api/branding/logo?v={logo_version}' if has_custom_logo else DEFAULT_ICON_URL
    if has_custom_favicon:
        favicon_url = f'/api/branding/favicon?v={favicon_version}'
    elif has_custom_logo:
        favicon_url = f'/api/branding/logo?v={logo_version}'
    else:
        favicon_url = DEFAULT_ICON_URL

    return {
        'site_name': site_name,
        'default_site_name': DEFAULT_SITE_NAME,
        'has_custom_site_name': bool(raw_name and raw_name != DEFAULT_SITE_NAME),
        'logo_url': logo_url,
        'favicon_url': favicon_url,
        'default_icon_url': DEFAULT_ICON_URL,
        'has_custom_logo': has_custom_logo,
        'has_custom_favicon': has_custom_favicon,
        'favicon_follows_logo': (not has_custom_favicon) and has_custom_logo,
    }


def resolve_branding_asset_path(
    db_manager: Any,
    static_dir: str,
    slot: str,
) -> Tuple[Path, str, bool]:
    """解析品牌图标的真实文件路径，缺失时自动回退到内置默认图标。"""
    normalized = str(slot or '').strip().lower()
    if normalized not in BRANDING_SLOTS:
        raise ValueError(f'不支持的品牌图标槽位: {slot}')

    target_path, _ = _resolve_existing_slot_file(db_manager, normalized)
    if target_path is None and normalized == 'favicon':
        target_path, _ = _resolve_existing_slot_file(db_manager, 'logo')

    if target_path is not None:
        media_type = EXT_TO_MEDIA_TYPE.get(target_path.suffix.lower(), 'image/png')
        return target_path, media_type, True

    default_path = Path(static_dir) / 'favicon.png'
    return default_path, 'image/png', False


def save_site_name(db_manager: Any, raw_name: Any) -> Dict[str, Any]:
    site_name = normalize_site_name(raw_name)
    stored_value = '' if site_name == DEFAULT_SITE_NAME else site_name
    db_manager.set_system_setting(SETTING_KEY_SITE_NAME, stored_value, '自定义站点名称')
    return get_public_site_branding(db_manager)


def validate_and_save_branding_image(
    db_manager: Any,
    slot: str,
    raw_bytes: bytes,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """校验图片字节并持久化保存自定义 Logo / Favicon。"""
    normalized_slot = str(slot or '').strip().lower()
    if normalized_slot not in BRANDING_SLOTS:
        raise ValueError(f'不支持的品牌图标槽位: {slot}')

    if not raw_bytes:
        raise ValueError('上传的图片文件为空')
    if len(raw_bytes) > MAX_BRANDING_IMAGE_BYTES:
        raise ValueError('图片大小不能超过 2MB')

    head_sample = raw_bytes[:512].lstrip().lower()
    if b'<svg' in head_sample or head_sample.startswith(b'<?xml') or head_sample.startswith(b'<!doctype html'):
        raise ValueError('出于安全原因不支持 SVG/HTML 文件，请上传 PNG、JPG、WebP 或 ICO 图片')
    if filename and str(filename).strip().lower().endswith('.svg'):
        raise ValueError('出于安全原因不支持 SVG 文件，请上传 PNG、JPG、WebP 或 ICO 图片')

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img_format = str(img.format or '').upper()
            width, height = img.size
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError('无法识别该图片文件，请上传有效的 PNG、JPG、WebP 或 ICO 图片') from exc

    if img_format not in ALLOWED_BRANDING_FORMATS:
        raise ValueError('仅支持 PNG、JPG、WebP 或 ICO 格式的图片')
    if width <= 0 or height <= 0 or width > 4096 or height > 4096:
        raise ValueError('图片尺寸无效或过大（最大支持 4096×4096）')

    ext, _media_type = ALLOWED_BRANDING_FORMATS[img_format]
    version = hashlib.sha256(raw_bytes).hexdigest()[:12]
    target_filename = f'{normalized_slot}_{version}{ext}'

    branding_dir = get_branding_dir(db_manager)
    branding_dir.mkdir(parents=True, exist_ok=True)
    target_path = branding_dir / target_filename
    temp_path = branding_dir / f'.{target_filename}.tmp'
    try:
        temp_path.write_bytes(raw_bytes)
        os.replace(temp_path, target_path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass

    # 清理该槽位的历史旧文件
    resolved_dir = branding_dir.resolve()
    for existing in branding_dir.glob(f'{normalized_slot}_*'):
        try:
            resolved_existing = existing.resolve()
            if resolved_existing.parent == resolved_dir and existing.name != target_filename and existing.is_file():
                existing.unlink()
        except OSError:
            pass

    file_key, version_key = _slot_setting_keys(normalized_slot)
    db_manager.set_system_setting(file_key, target_filename, f'自定义站点{normalized_slot}文件名')
    db_manager.set_system_setting(version_key, version, f'自定义站点{normalized_slot}版本号')
    return get_public_site_branding(db_manager)


def reset_branding_image(db_manager: Any, slot: str) -> Dict[str, Any]:
    """删除自定义图标并恢复该槽位为默认状态。"""
    normalized_slot = str(slot or '').strip().lower()
    if normalized_slot not in BRANDING_SLOTS:
        raise ValueError(f'不支持的品牌图标槽位: {slot}')

    branding_dir = get_branding_dir(db_manager)
    if branding_dir.is_dir():
        resolved_dir = branding_dir.resolve()
        for existing in branding_dir.glob(f'{normalized_slot}_*'):
            try:
                resolved_existing = existing.resolve()
                if resolved_existing.parent == resolved_dir and existing.is_file():
                    existing.unlink()
            except OSError:
                pass

    file_key, version_key = _slot_setting_keys(normalized_slot)
    db_manager.set_system_setting(file_key, '', f'自定义站点{normalized_slot}文件名')
    db_manager.set_system_setting(version_key, '', f'自定义站点{normalized_slot}版本号')
    return get_public_site_branding(db_manager)


def apply_branding_to_html(html: str, branding: Dict[str, Any], *, page: str) -> str:
    """将当前站点名称、Logo 与 Favicon 注入到 HTML 首屏，避免刷新闪现默认图标。"""
    site_name = html_lib.escape(str(branding.get('site_name') or DEFAULT_SITE_NAME), quote=True)
    logo_url = html_lib.escape(str(branding.get('logo_url') or DEFAULT_ICON_URL), quote=True)
    favicon_url = html_lib.escape(str(branding.get('favicon_url') or DEFAULT_ICON_URL), quote=True)

    rendered = html.replace(
        '<link rel="icon" type="image/png" href="/static/favicon.png">',
        f'<link id="siteFaviconLink" rel="icon" href="{favicon_url}">',
        1,
    )

    if page == 'admin':
        rendered = rendered.replace(
            f'<title>{DEFAULT_SITE_NAME}</title>',
            f'<title>{site_name}</title>',
            1,
        )
        rendered = rendered.replace(
            '<img src="/static/favicon.png" alt="Logo" height="24" class="me-2">',
            f'<img id="sidebarBrandLogo" src="{logo_url}" alt="Logo" height="24" class="me-2">',
            1,
        )
        rendered = rendered.replace(
            f'<a href="#" class="sidebar-brand">\n        <img id="sidebarBrandLogo" src="{logo_url}" alt="Logo" height="24" class="me-2">\n        <span>{DEFAULT_SITE_NAME}</span>',
            f'<a href="#" class="sidebar-brand">\n        <img id="sidebarBrandLogo" src="{logo_url}" alt="Logo" height="24" class="me-2">\n        <span id="sidebarBrandName">{site_name}</span>',
            1,
        )
    elif page == 'login':
        rendered = rendered.replace(
            f'<title>登录 - {DEFAULT_SITE_NAME}</title>',
            f'<title>登录 - {site_name}</title>',
            1,
        )
        rendered = rendered.replace(
            '<img src="/static/favicon.png" alt="Logo" height="64" class="mb-3">',
            f'<img id="loginBrandLogo" src="{logo_url}" alt="Logo" height="64" class="mb-3">',
            1,
        )
        rendered = rendered.replace(
            f'<p>{DEFAULT_SITE_NAME}</p>',
            f'<p id="loginBrandName">{site_name}</p>',
            1,
        )
    elif page == 'register':
        rendered = rendered.replace(
            f'<title>用户注册 - {DEFAULT_SITE_NAME}</title>',
            f'<title>用户注册 - {site_name}</title>',
            1,
        )
        rendered = rendered.replace(
            f'注册后即可使用{DEFAULT_SITE_NAME}',
            f'注册后即可使用{site_name}',
            1,
        )

    return rendered
