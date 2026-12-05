# 도서 상세 탭에 필요한 파일 정보, 관련작품, 추천항목을 제공합니다.
import os
import html as html_lib
from html.parser import HTMLParser

try:
    import fcntl
except ImportError:  # Windows has no fcntl; provide the small flock subset used below.
    import msvcrt

    class _FcntlCompat:
        LOCK_EX = 1
        LOCK_NB = 2
        LOCK_UN = 8

        @staticmethod
        def flock(file_descriptor, operation):
            non_blocking = bool(operation & _FcntlCompat.LOCK_NB)
            if operation & _FcntlCompat.LOCK_UN:
                mode = msvcrt.LK_UNLCK
            else:
                mode = msvcrt.LK_NBLCK if non_blocking else msvcrt.LK_LOCK

            # msvcrt.locking locks bytes, so keep one byte in the sidecar file.
            # The file is opened in append mode by both callers; concurrent first
            # use is harmless because every process locks byte zero.
            if not (operation & _FcntlCompat.LOCK_UN) and os.fstat(file_descriptor).st_size == 0:
                current_position = os.lseek(file_descriptor, 0, os.SEEK_CUR)
                try:
                    os.lseek(file_descriptor, 0, os.SEEK_END)
                    os.write(file_descriptor, b'\0')
                finally:
                    os.lseek(file_descriptor, current_position, os.SEEK_SET)

            os.lseek(file_descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(file_descriptor, mode, 1)
            except OSError as error:
                if non_blocking:
                    raise BlockingIOError(error.errno, str(error)) from error
                raise

    fcntl = _FcntlCompat()
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import zipfile
from collections import deque
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse, parse_qsl, urlencode
from xml.etree import ElementTree as ET

from . import collection_history
from flask import g, has_request_context, request, session
from plugins.metadata.base import BaseMetadataProvider
from .provider_search import SOURCE_KINDS, SOURCE_LABELS, NOVEL_GENRES, search_novelpia_author, search as search_additional_provider

PLUGIN_VERSION = '5.1.33'
REQUIRED_CORE_COMMIT = '9ba7c93'
SERIES_TYPES_BY_LIBRARY = {
    'manga': {'manga', 'manhwa', 'manhua', 'oel'},
    'manhwa': {'manga', 'manhwa', 'manhua', 'oel'},
    'novel': {'novel'},
    'webnovel': {'novel'},
    'book': {'other'},
}
RELATION_FIELDS = {
    'main_story': 'relationships_main_story',
    'prequel': 'relationships_prequel',
    'sequel': 'relationships_sequel',
    'spin_off': 'relationships_spin_off',
    'side_story': 'relationships_side_story',
    'alternative': 'relationships_alternative',
    'adaptation': 'relationships_adaptation',
    'other': 'relationships_other',
}
RELATION_KINDS = (
    'main_story', 'original', 'prequel', 'sequel', 'spin_off', 'side_story',
    'alternative', 'adaptation', 'parody', 'contains', 'compilation', 'cameo',
    'series', 'remake', 'crossover', 'summary', 'reboot', 'expansion',
    'character_focus', 'uncollected', 'other',
)

METADATA_SOURCES = ('series_db', 'ridi', 'naver', 'kyobo', 'yes24', *SOURCE_KINDS)
METADATA_SOURCE_LABELS = {
    'series_db': '데이터베이스', 'ridi': '리디', 'naver': '네이버시리즈',
    'kyobo': '교보문고', 'yes24': '예스24',
    **SOURCE_LABELS,
}
METADATA_FIELDS = (
    'title', 'localized_series', 'author', 'cover_artist', 'translator', 'publisher', 'summary',
    'genre', 'tags', 'release_date', 'isbn', 'link', 'cover',
    'publication_status', 'books_lv', 'publication_start_date', 'publication_end_date',
)
METADATA_COVER_KIND_PATTERN = re.compile(r'^[a-z][a-z0-9_-]{0,23}$')
YES24_NOVEL_SECTIONS = frozenset({
    # eBook>판타지/무협 (017001049), eBook>로맨스 (017001046),
    # eBook>라이트노벨 (017001063). goodsSortNm can omit the parent label.
    '웹소설', '판타지/무협', '판타지', '퓨전', '현대', '게임', '스포츠', '대체역사', '무협',
    '로맨스', '현대물', '역사/시대물', 'tl/삽화소설', '할리퀸', '로맨틱판타지',
    '라이트노벨', '시프트노벨', 'nt 노벨', 'l노벨', '노블엔진', '시드노벨',
    's노벨', 'ak novel', '길찾기', '나이트노벨', '노블오즈', '익스트림노벨',
    '제이노블', '기타 라이트노벨',
})
YES24_WEB_NOVEL_SECTIONS = frozenset({
    # Serialized fiction is also sold as unnumbered or per-volume e-books.
    '웹소설', '판타지/무협', '판타지', '퓨전', '현대', '게임', '스포츠',
    '대체역사', '무협', '로맨스', '현대물', '역사/시대물', 'bl',
    'tl/삽화소설', '할리퀸', '로맨틱판타지',
})

# Scanner hooks can be delivered by more than one background thread (the
# ``new books`` and ``scan completed`` events are intentionally independent in
# the core).  Automatic collection must therefore serialize its database and
# remote-provider work.  The lock is process-local, which is sufficient for a
# single BookOasis worker and avoids starting a second nested daemon thread.
_AUTO_COLLECT_LOCK = threading.Lock()
_COMPLETION_SCAN_MARKERS = deque(maxlen=512)
_COVER_PREFERENCE_LOCK = threading.Lock()
_COVER_RECONCILE_START_LOCK = threading.Lock()
_COVER_RECONCILE_STARTED = False
_EXTERNAL_COVER_PREFERENCES_KEY = 'rabbit_plugins:external-cover-preferences:v1'
_EXTERNAL_COVER_PREFIX = 'rabbit_plugins:external-cover:v2:'
_EXTERNAL_LINK_PREFERENCES_KEY = 'rabbit_plugins:external-link-preferences:v1'
_EXTERNAL_LINK_PREFIX = 'rabbit_plugins:external-link:v2:'
_METADATA_UCI_KEY_PREFIX = 'rabbit_plugins:metadata-uci:'
_LINK_PREFERENCE_LOCK = threading.Lock()


def _setting_text(gateway, key, default=''):
    row = gateway.get_setting(key, None)
    if isinstance(row, dict):
        return str(row.get('value') or default)
    return str(row or default)


def _external_cover_preferences(gateway):
    # Legacy entries remain readable; individual records override them. Never
    # rewrite the growing legacy JSON (MariaDB settings.value is bounded).
    try:
        legacy = json.loads(_setting_text(gateway, _EXTERNAL_COVER_PREFERENCES_KEY, '{}'))
    except (TypeError, ValueError):
        legacy = {}
    values = dict(legacy) if isinstance(legacy, dict) else {}
    for row in gateway.fetch_all(
            "SELECT `key`, `value` FROM settings WHERE `key` LIKE ?",
            (_EXTERNAL_COVER_PREFIX + '%',)):
        key = str(row.get('key') or '')
        if not key.startswith(_EXTERNAL_COVER_PREFIX):
            continue
        try:
            value = json.loads(row.get('value') or '{}')
        except (TypeError, ValueError):
            continue
        values[key[len(_EXTERNAL_COVER_PREFIX):]] = value
    return {key: value for key, value in values.items()
            if str(key).isascii() and str(key).isdigit() and int(key) > 0
            and isinstance(value, dict)}


def _stored_cover_exists(relative_path):
    # Only the local generated-cover store is touched, never mounted books.
    from services.cover_storage_service import get_covers_dir
    try:
        root = Path(get_covers_dir()).resolve()
        path = (root / relative_path).resolve()
        return path.is_relative_to(root) and path.is_file()
    except (OSError, ValueError, TypeError):
        return False


def _stored_cover_size(relative_path):
    from PIL import Image
    from services.cover_storage_service import get_covers_dir
    if not _stored_cover_exists(relative_path) or _stored_cover_is_notice(relative_path):
        return (0, 0)
    try:
        with Image.open(Path(get_covers_dir()) / relative_path) as image:
            return image.size
    except (OSError, ValueError):
        return (0, 0)


@lru_cache(maxsize=256)
def _cover_matches_age_placeholder(path, modified, size):
    from PIL import Image, ImageChops, ImageStat
    try:
        with Image.open(path) as actual, Image.open(
                Path(__file__).parent / 'assets' / 'ridi-age-placeholder.webp') as reference:
            if abs(actual.width / actual.height - reference.width / reference.height) > 0.03:
                return False
            a = actual.convert('RGB').resize((60, 90))
            b = reference.convert('RGB').resize((60, 90))
            # Match the known notice, not arbitrary grayscale/adult covers.
            return max(ImageStat.Stat(ImageChops.difference(a, b)).rms) < 4
    except (OSError, ValueError):
        return False


def _stored_cover_is_notice(relative_path):
    from services.cover_storage_service import get_covers_dir
    try:
        root = Path(get_covers_dir()).resolve()
        path = (root / relative_path).resolve()
        if not path.is_relative_to(root):
            return False
        stat = path.stat()
        return _cover_matches_age_placeholder(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, TypeError):
        return False


def _external_link_preferences(gateway):
    try:
        value = json.loads(_setting_text(gateway, _EXTERNAL_LINK_PREFERENCES_KEY, '{}'))
    except (TypeError, ValueError, json.JSONDecodeError):
        value = {}
    preferences = value if isinstance(value, dict) else {}
    # Read legacy records without rewriting the growing aggregate TEXT value.
    for row in gateway.fetch_all(
            'SELECT `key`, value FROM settings WHERE `key` LIKE ?',
            (_EXTERNAL_LINK_PREFIX + '%',)):
        if not str(row.get('key') or '').startswith(_EXTERNAL_LINK_PREFIX):
            continue
        try:
            item = json.loads(row.get('value') or '{}')
            if (isinstance(item, dict) and isinstance(item.get('identity'), str)
                    and isinstance(item.get('links'), str)):
                preferences[item['identity']] = item['links']
        except (TypeError, ValueError):
            continue
    return preferences


def _metadata_uci_key(book_id):
    try:
        book_id = int(book_id)
    except (TypeError, ValueError, OverflowError):
        return ''
    return f'{_METADATA_UCI_KEY_PREFIX}{book_id}' if book_id > 0 else ''


def _metadata_uci_value(value):
    """Normalize a UCI identifier while rejecting empty/provider placeholders."""
    if isinstance(value, bool):
        return ''
    if isinstance(value, (list, tuple)):
        for item in value:
            result = _metadata_uci_value(item)
            if result:
                return result
        return ''
    if isinstance(value, dict):
        preferred = ('uci', 'uci_id', 'uci_code', 'uci_no', 'uci_number',
                     'unified_content_identifier', 'value', '@value')
        values = {re.sub(r'[^a-z0-9]+', '', str(key).casefold()): item
                  for key, item in value.items()}
        for key in preferred:
            item = values.get(re.sub(r'[^a-z0-9]+', '', key.casefold()))
            if item not in (None, '', [], {}):
                result = _metadata_uci_value(item)
                if result:
                    return result
        label = ' '.join(str(value.get(key) or '') for key in
                         ('propertyID', 'propertyId', 'name', '@type', 'type'))
        if 'uci' in re.sub(r'[^a-z0-9]+', '', label.casefold()):
            for key in ('identifier', 'id', 'value', '@value'):
                if value.get(key):
                    result = _metadata_uci_value(value[key])
                    if result:
                        return result
        return ''
    text = html_lib.unescape(str(value or '')).strip()
    if not text:
        return ''
    text = re.sub(r'(?i)^\s*UCI(?:\s*[:：]\s*|\s+)', '', text).strip()
    if not text or text.casefold() in {'-', '—', '–', 'n/a', 'na', 'none', 'null'}:
        return ''
    compact = re.sub(r'[\s\-‐‑‒–—]', '', text)
    if compact and re.fullmatch(r'0+', compact):
        return ''
    return text


def _metadata_uci_from_mapping(values):
    if not isinstance(values, dict):
        return ''
    for key, value in values.items():
        normalized = re.sub(r'[^a-z0-9]+', '', str(key).rsplit(':', 1)[-1].casefold())
        if normalized in {'uci', 'ucid', 'ucicode', 'ucino', 'ucinumber',
                          'unifiedcontentidentifier'}:
            result = _metadata_uci_value(value)
            if result:
                return result
    return ''


def _metadata_uci_from_jsonld(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            result = _metadata_uci_from_jsonld(item)
            if result:
                return result
        return ''
    if isinstance(value, dict):
        direct = _metadata_uci_from_mapping(value)
        if direct:
            return direct
        label = ' '.join(str(value.get(key) or '') for key in
                         ('propertyID', 'propertyId', 'name', '@type', 'type'))
        if 'uci' in re.sub(r'[^a-z0-9]+', '', label.casefold()):
            return _metadata_uci_value(
                value.get('value') or value.get('@value') or value.get('identifier')
                or value.get('id'))
        return ''
    raw = html_lib.unescape(str(value or '')).strip()
    return _metadata_uci_value(raw) if re.match(r'(?i)^UCI(?:\s*[:：]|\s+)', raw) else ''


def _read_metadata_uci(gateway, book_id):
    key = _metadata_uci_key(book_id)
    if not key:
        return ''
    return (_metadata_uci_value(_setting_text(gateway, key))
            or _metadata_uci_value(_setting_text(gateway, f'book:uci:{int(book_id)}')))


def _remember_metadata_uci(gateway, book_id, value, overwrite=False):
    key = _metadata_uci_key(book_id)
    value = _metadata_uci_value(value)
    if not key or not value:
        return False
    existing = _read_metadata_uci(gateway, book_id)
    if existing and not overwrite:
        return False
    if existing == value:
        return False
    gateway.set_setting(key, value)
    return True


def _remember_external_links(gateway, library_id, series_name, links):
    """Retain selected provider links across a later ComicInfo rescan."""
    links = _join_links(links)
    if not links or not series_name:
        return
    key = f'{int(library_id)}:{series_name}'
    storage_key = _EXTERNAL_LINK_PREFIX + hashlib.sha256(key.encode('utf-8')).hexdigest()
    payload = json.dumps({'identity': key, 'links': links},
                         ensure_ascii=False, separators=(',', ':'))
    with _LINK_PREFERENCE_LOCK:
        if _setting_text(gateway, storage_key) == payload:
            return
        gateway.set_setting(storage_key, payload)


def _reconcile_external_links(provider, db_type, library_id):
    """Restore provider URLs replaced by an archive's shorter Web list."""
    try:
        library_id = int(library_id)
    except (TypeError, ValueError):
        return 0
    if library_id < 1:
        return 0
    gateway = provider.get_db_gateway(db_type)
    preferences = _external_link_preferences(gateway)
    prefix = f'{library_id}:'
    changed = 0
    for key, expected in preferences.items():
        if not key.startswith(prefix) or not isinstance(expected, str):
            continue
        series_name = key[len(prefix):]
        if not series_name:
            continue
        rows = gateway.fetch_all(
            'SELECT id, link, metadata_locked FROM books WHERE library_id = ? '
            'AND series_name = ? AND COALESCE(is_deleted, 0) = 0',
            (library_id, series_name),
        )
        desired = _join_links(expected).split(', ')
        for row in rows:
            if int(row.get('metadata_locked') or 0):
                continue
            current = str(row.get('link') or '').strip()
            current_links = _join_links(current).split(', ') if current else []
            # ComicInfo may carry a distinct Ridi product URL for each volume.
            # Keep that URL and restore the series-level provider links.
            incoming = [link for link in desired if not (
                _link_provider(link) == 'ridi' and any(
                    _link_provider(old) == 'ridi' for old in current_links))]
            restored = _replace_provider_links(current, incoming)
            if restored and restored != _join_links(current):
                gateway.execute('UPDATE books SET link = ? WHERE id = ?',
                                (restored, row['id']))
                changed += 1
    if changed:
        print(f'[RabbitPlugins-Metadata] scanner link restore db={db_type} '
              f'library_id={library_id} changed={changed}')
    return changed


def _remember_external_cover(gateway, book_id, cover_path, library_id, content_kind, source="", file_path=None):
    """Remember the plugin-selected cover independently from scanner caches.

    Remote Lazy Scanner work can finish minutes after the metadata hook and
    replace ``books.cover_image`` with Kavita/cover.jpg output.  The preference
    lets the plugin restore the already-downloaded external cover without
    fetching the provider again.
    """
    try:
        book_id, library_id = int(book_id), int(library_id)
    except (ValueError, TypeError, OverflowError):
        return
    if book_id < 1 or library_id < 1 or not cover_path or _stored_cover_is_notice(cover_path):
        return
    value = {'path': str(cover_path), 'library_id': library_id,
             'content_kind': _metadata_content_kind(content_kind), 'source': source}
    if file_path:
        value['file_path'] = str(file_path)
    # Separate keys also avoid read/modify/write losses between workers.
    gateway.set_setting(_EXTERNAL_COVER_PREFIX + str(book_id),
                        json.dumps(value, ensure_ascii=False, separators=(',', ':')))


def _scanner_generated_cover(cover_path, file_path='', library_id=None):
    path = str(cover_path or '')
    if ('__bo_cover_' in path or '__bo_embedded_' in path
            or path.rsplit('/', 1)[-1].startswith('folder_')):
        return True
    # Image-directory books still use the older path-derived name.
    legacy = f'book_{hashlib.md5(str(file_path).encode("utf-8")).hexdigest()}.webp'
    return bool(file_path) and path in (legacy, f'{library_id}/{legacy}')


def _reconcile_external_covers(provider, db_type):
    """Restore configured external covers after delayed remote scanner writes."""
    gateway = provider.get_db_gateway(db_type)
    preferences = _external_cover_preferences(gateway)
    if not preferences:
        return 0
    config = provider.get_plugin_config(db_type, {}) or {}
    if not _config_bool(config.get('metadata_collect_cover'), True):
        return 0

    ids = []
    for raw_id in preferences:
        try:
            ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    changed = 0
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        placeholders = ','.join('?' for _ in chunk)
        rows = gateway.fetch_all(
            'SELECT b.id, b.cover_image, b.library_id, b.file_path, b.metadata_locked, '
            'COALESCE(NULLIF(l.content_kind, ""), "unspecified") AS content_kind '
            'FROM books b LEFT JOIN libraries l ON l.id = b.library_id '
            f'WHERE b.id IN ({placeholders}) AND COALESCE(b.is_deleted, 0) = 0',
            tuple(chunk),
        )
        for row in rows:
            preference = preferences.get(str(row.get('id'))) or {}
            desired = str(preference.get('path') or '').strip()
            if desired and _stored_cover_is_notice(desired):
                gateway.set_setting(_EXTERNAL_COVER_PREFIX + str(row['id']), '{}')
                continue
            if str(preference.get('library_id')) != str(row.get('library_id')):
                continue
            if preference.get('file_path') and preference['file_path'] != row.get('file_path'):
                continue
            if int(row.get('metadata_locked') or 0):
                continue
            kind = _metadata_content_kind(row.get('content_kind'))
            if preference.get('source') == 'series_db' and kind != 'manhwa':
                continue
            metadata_overwrite = _metadata_overwrite_enabled(config, kind)
            if not desired or not _metadata_cover_enabled(config, kind):
                continue
            if not _metadata_cover_overwrite_enabled(config, kind, metadata_overwrite):
                continue
            if str(row.get('cover_image') or '').strip() == desired:
                continue
            if (kind == 'manhwa' and row.get('cover_image')
                    and row['cover_image'] != 'NO_COVER'
                    and not _scanner_generated_cover(
                        row['cover_image'], row.get('file_path'), row.get('library_id'))):
                # A saved webtoon main cover replaces scanner output, not a
                # later manual or separately selected external cover.
                continue
            if not _stored_cover_exists(desired):
                continue
            affected = gateway.execute(
                'UPDATE books SET cover_image = ?, cover_updated_at = CURRENT_TIMESTAMP '
                "WHERE id = ? AND library_id = ? AND COALESCE(cover_image, '') = ? "
                "AND file_path = ? AND COALESCE(metadata_locked, 0) = 0 "
                'AND COALESCE(is_deleted, 0) = 0',
                (desired, row['id'], row['library_id'], row.get('cover_image') or '',
                 row.get('file_path') or ''),
            )
            changed += int(affected or 0)
    if changed:
        print(f'[RabbitPlugins-Metadata] delayed scanner cover restore db={db_type} changed={changed}')
    return changed


def _config_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in ('1', 'true', 'yes', 'on')


def _config_list(value, allowed):
    if isinstance(value, (list, tuple)):
        raw = value
    else:
        raw = str(value or '').replace(';', ',').split(',')
    result = []
    for item in raw:
        key = str(item or '').strip().casefold()
        if key in allowed and key not in result:
            result.append(key)
    return result


def _metadata_source_order(config):
    configured = _config_list(config.get('metadata_sources'), METADATA_SOURCES)
    values = configured if 'metadata_sources' in config else list(METADATA_SOURCES)
    # Each catalogue/webtoon pair moves as one priority block. Activation is
    # still independent, so a block can contain only its enabled member.
    for group in (('naver', 'naver_webtoon'), ('kakaopage', 'kakao_webtoon')):
        enabled = [source for source in group if source in values]
        if not enabled:
            continue
        insert_at = min(values.index(source) for source in enabled)
        values = [source for source in values if source not in set(group)]
        values[insert_at:insert_at] = enabled
    return values


def _metadata_source_supports_kind(source, content_kind):
    kinds = SOURCE_KINDS.get(source)
    if not kinds:
        return True
    return content_kind in kinds if isinstance(kinds, (tuple, list, set)) else kinds == content_kind


def _metadata_content_kind(value):
    """Normalize core/custom library labels before choosing provider tabs."""
    text = str(value or '').strip().casefold()
    if text in ('novel', '소설', '라노벨', '라이트노벨', '웹소설', 'webnovel', 'web_novel', 'web novel'):
        return 'novel'
    if text in ('manga', '만화', 'comic', 'comics'):
        return 'manga'
    if text in ('manhwa', '웹툰'):
        return 'manhwa'
    if text in ('book', '도서'):
        return 'book'
    return text


_BOOK_FOLDER_AUTHOR_NOISE = {
    '단행', '단행본', '도서', '연재', '소설', '만화', '웹툰', '일반',
    '완결', '단편', '스캔', '원본', '리디', '교보', '예스', '예스24', '네이버',
}

# Kyobo's per-volume identifiers are encoded as a 12-digit S/E code in many
# ebook filenames.  Keep this deliberately strict so ordinary numeric volume
# labels are never treated as a provider product code.
_KYOBO_SE_CODE_PATTERN = re.compile(r'(?<![A-Z0-9])([SsEe]\d{12})(?!\d)', re.IGNORECASE)


def _metadata_ebook_code(value):
    """Return a normalized Kyobo S/E product code found in a filename/query."""
    text = unicodedata.normalize('NFKC', str(value or ''))
    match = _KYOBO_SE_CODE_PATTERN.search(text)
    return match.group(1).upper() if match else ''


def _kyobo_product_url(code):
    """Build the same direct Kyobo URL used by Comic Book Butler."""
    normalized = _metadata_ebook_code(code)
    if not normalized:
        return ''
    if normalized.startswith('S'):
        return f'https://product.kyobobook.co.kr/detail/{normalized}'
    return f'https://ebook-product.kyobobook.co.kr/dig/epd/ebook/{normalized}'


def _metadata_book_folder_identity(value, content_kind):
    """Split a media folder's ``시리즈명 [작가명]`` convention.

    BookOasis stores the folder basename as ``series_name``.  For book
    libraries, manga, novels, and webtoons, a trailing bracket group can be
    the author's disambiguator.  Known source/status/resolution markers keep
    their previous meaning and are not treated as authors.
    """
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    if _metadata_content_kind(content_kind) not in {'book', 'manga', 'novel', 'manhwa'} or not text:
        return text, ''

    match = re.match(r'^(.+?)\s*\[([^\[\]\r\n]+)\]\s*$', text)
    if not match:
        return text, ''

    title = re.sub(r'\s+', ' ', match.group(1)).strip()
    author = re.sub(r'\s+', ' ', match.group(2)).strip()
    author_key = re.sub(r'\s+', '', unicodedata.normalize('NFKC', author)).casefold()
    # Do not mistake a resolution/source/status marker for an author when a
    # legacy folder happens to use the same trailing-bracket syntax.
    if (
        not title or not author or author.casefold() in _BOOK_FOLDER_AUTHOR_NOISE
        or _metadata_ebook_code(author)
        or re.fullmatch(r'\d{2,5}(?:x\d{2,5}|x)?(?:p|i)?', author_key, flags=re.IGNORECASE)
        or re.fullmatch(r'(?:vol(?:ume)?|v|권|화)\.?\d+', author_key, flags=re.IGNORECASE)
        or author_key in {'raw', 'hq', 'kr', 'jp', 'en', 'scan', 'translated'}
    ):
        return text, ''
    return title, author


def _metadata_author_parts(value):
    return [
        part.strip() for part in re.split(r'[,;|/·・]+', str(value or ''))
        if part.strip()
    ]


def _romanize_hangul_name(value):
    """Romanize Hangul syllables for matching Korean and Latin creator credits."""
    initials = (
        'g', 'kk', 'n', 'd', 'tt', 'r', 'm', 'b', 'pp', 's', 'ss', '',
        'j', 'jj', 'ch', 'k', 't', 'p', 'h',
    )
    vowels = (
        'a', 'ae', 'ya', 'yae', 'eo', 'e', 'yeo', 'ye', 'o', 'wa', 'wae',
        'oe', 'yo', 'u', 'wo', 'we', 'wi', 'yu', 'eu', 'ui', 'i',
    )
    finals = (
        '', 'k', 'k', 'ks', 'n', 'nj', 'nh', 't', 'l', 'lk', 'lm', 'lb',
        'ls', 'lt', 'lp', 'lh', 'm', 'p', 'ps', 't', 't', 'ng', 't', 't',
        'k', 't', 'p', 't',
    )
    result = []
    for character in str(value or ''):
        code = ord(character) - 0xAC00
        if 0 <= code < 11172:
            initial, remainder = divmod(code, 588)
            vowel, final = divmod(remainder, 28)
            result.append(initials[initial] + vowels[vowel] + finals[final])
        else:
            result.append(character)
    return ''.join(result)


def _metadata_author_key(value):
    normalized = unicodedata.normalize('NFKC', str(value or ''))
    normalized = _romanize_hangul_name(normalized).casefold()
    return re.sub(r'[\s()（）\[\]【】{}"\']+', '', normalized)


def _metadata_is_placeholder_isbn(value):
    """Recognize provider sentinel ISBNs that do not identify a real edition."""
    normalized = re.sub(
        r'^(?:ISBN(?:-1[03])?\s*[:：]?\s*)', '', str(value or '').strip(),
        flags=re.IGNORECASE)
    normalized = re.sub(r'[\s\-‐‑‒–—]+', '', normalized)
    if re.fullmatch(r'\d{9}[\dXx]', normalized):
        return normalized == '0000000000' or sum(
            (10 if c.upper() == 'X' else int(c)) * (10-i)
            for i, c in enumerate(normalized)) % 11 != 0
    if re.fullmatch(r'\d{13}', normalized):
        return not normalized.startswith(('978', '979')) or sum(
            int(c) * (1 if i % 2 == 0 else 3)
            for i, c in enumerate(normalized)) % 10 != 0
    return False


def _metadata_author_matches(hint, candidate):
    """Return whether a provider author contains the folder author hint."""
    hint_parts = [_metadata_author_key(part) for part in _metadata_author_parts(hint)]
    candidate_parts = [_metadata_author_key(part) for part in _metadata_author_parts(candidate)]
    hint_parts = [part for part in hint_parts if part]
    candidate_parts = [part for part in candidate_parts if part]
    if not hint_parts or not candidate_parts:
        return False
    return any(
        hint_part == candidate_part
        or hint_part in candidate_part
        or candidate_part in hint_part
        for hint_part in hint_parts
        for candidate_part in candidate_parts
    )


def _metadata_candidate_author(candidate):
    values = []
    metadata = candidate.get('metadata') or {}
    if isinstance(metadata, dict):
        # A search card may shorten credits to "외 N명". The hydrated detail
        # contains the full names and is the safer identity for auto matching.
        values.extend((metadata.get('author'), metadata.get('writer')))
    values.extend((candidate.get('author'), candidate.get('_match_author')))
    return next((str(value).strip() for value in values if str(value or '').strip()), '')


def _metadata_book_type_value(value):
    """Normalize a media type supplied by an older core/detail bundle."""
    text = str(value or '').strip().casefold()
    if text in ('novel', '소설', '라노벨', '라이트노벨', '웹소설', 'webnovel', 'web_novel', 'web novel'):
        return 'novel'
    if text in ('webtoon', '웹툰'):
        return 'webtoon'
    if text in ('series', '연재', '만화 연재'):
        return 'series'
    if text in ('single', '단행', '단행본', '만화 e북', '만화 ebook'):
        return 'single'
    if text in ('book', '도서'):
        return 'book'
    return text


def _metadata_value_map(value):
    """Parse one value conversion per line: ``incoming -> replacement``."""
    rules = {}
    chunks = []
    for line in re.split(r'[\r\n;]+', str(value or '')):
        chunks.extend(re.split(r'\s*,\s*(?=[^,]+?\s*(?:=>|->|=))', line))
    for chunk in chunks:
        match = re.match(r'^(.+?)\s*(?:=>|->|=)\s*(.+)$', chunk.strip())
        if not match:
            continue
        source = re.sub(r'\s+', ' ', match.group(1)).strip()
        replacement = re.sub(r'\s+', ' ', match.group(2)).strip()
        if source and replacement:
            rules[source.casefold()] = replacement
    return rules


def _metadata_convert_terms(value, rules):
    if not value or not rules:
        return value
    converted = []
    for term in re.split(r'[,|\n]', str(value or '')):
        term = re.sub(r'\s+', ' ', term).strip()
        if not term:
            continue
        converted.append(rules.get(term.casefold(), term))
    return _join_terms(converted)


def _metadata_apply_conversions(metadata, config):
    """Apply configured genre and publisher conversions at save time."""
    result = dict(metadata or {})
    genre_rules = _metadata_value_map(config.get('metadata_genre_map'))
    publisher_rules = _metadata_value_map(config.get('metadata_publisher_map'))
    if result.get('genre'):
        result['genre'] = _metadata_convert_terms(result['genre'], genre_rules)
    if result.get('publisher'):
        result['publisher'] = _metadata_convert_terms(result['publisher'], publisher_rules)
    return result


def _metadata_internal_cover(row):
    """Keep the reader's own cover; inspect ZIP entries without extracting files.

    Unavailable archives are left to the scanner rather than replaced remotely.
    """
    path = str(row.get('file_path') or '')
    extension = Path(path).suffix.lower()
    if extension in {'.pdf', '.cbr', '.rar', '.cb7', '.7z', '.jpg', '.jpeg', '.png', '.webp', '.avif'}:
        return True
    if extension in {'.epub', '.cbz', '.zip'}:
        try:
            with zipfile.ZipFile(path) as archive:
                return any(not entry.is_dir() and entry.file_size > 0
                           and Path(entry.filename).suffix.lower() in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.avif', '.svg'}
                           for entry in archive.infolist())
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
            return True
    return False


def _commit_external_cover(gateway, row, cover_path, overwrite, timestamp=True):
    """Reject a download based on stale identity/cover state.

    The cover read before network I/O is an optimistic concurrency token.
    With overwrite disabled, whichever eligible result commits first wins.
    """
    if _stored_cover_is_notice(cover_path):
        return 0
    updated = ', cover_updated_at = CURRENT_TIMESTAMP' if timestamp else ''
    guard = '' if overwrite else " AND COALESCE(cover_image, '') = ? AND COALESCE(metadata_locked, 0) = 0"
    params = [cover_path, row['id'], row.get('file_path') or '']
    if overwrite and 'cover_image' in row:
        guard = " AND COALESCE(cover_image, '') = ? AND COALESCE(metadata_locked, 0) = ?"
        params.extend([row.get('cover_image') or '', int(row.get('metadata_locked') or 0)])
    elif not overwrite:
        params.append(row.get('cover_image') or '')
    return gateway.execute(
        'UPDATE books SET cover_image = ?' + updated
        + ' WHERE id = ? AND file_path = ? AND COALESCE(is_deleted, 0) = 0' + guard,
        tuple(params),
    )


def _commit_shared_webtoon_cover(gateway, row, cover_path, overwrite, timestamp=True):
    if not overwrite or int(row.get('metadata_locked') or 0):
        return _commit_external_cover(gateway, row, cover_path, overwrite, timestamp)
    if _stored_cover_is_notice(cover_path):
        return 0
    # Evaluate the scanner-cover exception in the write itself. A second
    # scanner write cannot invalidate an intermediate read/retry snapshot.
    updated = ', cover_updated_at = CURRENT_TIMESTAMP' if timestamp else ''
    legacy = f'book_{hashlib.md5(str(row.get("file_path") or "").encode("utf-8")).hexdigest()}.webp'
    applied = gateway.execute(
        'UPDATE books SET cover_image = ?' + updated
        + ' WHERE id = ? AND library_id = ? AND file_path = ? '
        'AND COALESCE(is_deleted, 0) = 0 AND COALESCE(metadata_locked, 0) = 0 '
        "AND (COALESCE(cover_image, '') = ? OR cover_image = ? "
        "OR INSTR(COALESCE(cover_image, ''), '__bo_cover_') > 0 "
        "OR INSTR(COALESCE(cover_image, ''), '__bo_embedded_') > 0 "
        "OR INSTR(COALESCE(cover_image, ''), ?) = 1 "
        "OR INSTR(COALESCE(cover_image, ''), 'folder_') = 1 "
        "OR cover_image IN (?, ?))",
        (cover_path, row['id'], row['library_id'], row.get('file_path') or '',
         row.get('cover_image') or '', cover_path, f'{row["library_id"]}/folder_',
         legacy, f'{row["library_id"]}/{legacy}'))
    if applied:
        return applied
    # MariaDB can report zero changed rows for an already-current cover.
    current = gateway.fetch_one(
        'SELECT id, library_id, file_path, cover_image, metadata_locked '
        'FROM books WHERE id = ? AND COALESCE(is_deleted, 0) = 0', (row['id'],))
    if (not current or current.get('file_path') != row.get('file_path')
            or str(current.get('library_id')) != str(row.get('library_id'))
            or int(current.get('metadata_locked') or 0)):
        return 0
    return int(current.get('cover_image') == cover_path)


def _metadata_cover_eligible(row, webtoon, overwrite, source='', per_volume=False):
    # Metadata matching selects the external URL; archive contents do not
    # determine eligibility and must not trigger remote reads here.
    if int(row.get('metadata_locked') or 0) == 1 and not overwrite:
        return False
    if webtoon:
        return True
    return overwrite or not row.get('cover_image')


def _metadata_cover_enabled(config, content_kind):
    """Return whether cover downloads are enabled for this library type.

    Missing ``metadata_cover_kinds`` keeps the previous behavior and allows all
    types. An explicitly empty value means that no type should download covers.
    """
    if not _config_bool(config.get('metadata_collect_cover'), True):
        return False
    if 'metadata_cover_kinds' not in config:
        return True
    raw = config.get('metadata_cover_kinds')
    values = raw if isinstance(raw, (list, tuple)) else str(raw or '').replace(';', ',').split(',')
    selected = {
        str(item).strip().casefold() for item in values
        if METADATA_COVER_KIND_PATTERN.fullmatch(str(item).strip().casefold())
    }
    kind = str(content_kind or 'unspecified').strip().casefold()
    if not METADATA_COVER_KIND_PATTERN.fullmatch(kind):
        kind = 'unspecified'
    if kind in selected:
        return True
    try:
        defaults_version = int(config.get('metadata_kind_defaults_version') or 0)
    except (TypeError, ValueError):
        defaults_version = 0
    return kind == 'webnovel' and defaults_version < 1 and 'novel' in selected


def _metadata_kind_enabled(config, key, content_kind, default=True):
    """Check a dynamic library type setting while keeping old configs valid."""
    if key not in config:
        return default
    raw = config.get(key)
    values = raw if isinstance(raw, (list, tuple)) else str(raw or '').replace(';', ',').split(',')
    selected = {
        str(item).strip().casefold() for item in values
        if METADATA_COVER_KIND_PATTERN.fullmatch(str(item).strip().casefold())
    }
    kind = str(content_kind or 'unspecified').strip().casefold()
    if not METADATA_COVER_KIND_PATTERN.fullmatch(kind):
        kind = 'unspecified'
    if kind in selected:
        return True
    try:
        defaults_version = int(config.get('metadata_kind_defaults_version') or 0)
    except (TypeError, ValueError):
        defaults_version = 0
    return kind == 'webnovel' and defaults_version < 1 and 'novel' in selected


def _metadata_overwrite_enabled(config, content_kind):
    return (
        _config_bool(config.get('metadata_overwrite'), False)
        and _metadata_kind_enabled(config, 'metadata_overwrite_kinds', content_kind)
    )


def _metadata_overwrite_kinds(config):
    """Return automatic-overwrite kinds, or ``None`` for an old all-kind config."""
    if not _config_bool(config.get('metadata_overwrite'), False):
        return set()
    if 'metadata_overwrite_kinds' not in config:
        return None
    raw = config.get('metadata_overwrite_kinds')
    values = raw if isinstance(raw, (list, tuple)) else str(raw or '').replace(';', ',').split(',')
    selected = {
        str(item).strip().casefold() for item in values
        if METADATA_COVER_KIND_PATTERN.fullmatch(str(item).strip().casefold())
    }
    try:
        defaults_version = int(config.get('metadata_kind_defaults_version') or 0)
    except (TypeError, ValueError):
        defaults_version = 0
    if defaults_version < 1 and 'novel' in selected:
        selected.add('webnovel')
    return selected


def _metadata_manual_overwrite_enabled(config):
    """Whether an explicit admin metadata apply may replace existing values."""
    return _config_bool(config.get('metadata_manual_overwrite'), False)


def _metadata_cover_overwrite_enabled(config, content_kind, metadata_overwrite):
    if 'metadata_cover_overwrite' in config:
        enabled = _config_bool(config.get('metadata_cover_overwrite'), False)
    else:
        # Older configurations used metadata_overwrite for both metadata and covers.
        enabled = metadata_overwrite
    if not enabled:
        return False
    if 'metadata_cover_overwrite_kinds' in config:
        return _metadata_kind_enabled(config, 'metadata_cover_overwrite_kinds', content_kind)
    if 'metadata_overwrite_kinds' in config:
        return _metadata_kind_enabled(config, 'metadata_overwrite_kinds', content_kind)
    return True


def _metadata_field_selection(config, requested=None, automatic=False):
    values = _config_list(requested or config.get('metadata_fields'), METADATA_FIELDS)
    if not values:
        values = list(METADATA_FIELDS)
    # Translator support predates the field selector checkbox, so existing
    # saved configurations do not contain it. Include it for those configs
    # until the settings UI has saved the selector schema marker. A user can
    # still opt out after saving the updated settings form.
    try:
        field_schema_version = int(config.get('metadata_fields_version') or 0)
    except (TypeError, ValueError):
        field_schema_version = 0
    if automatic and field_schema_version < 1 and 'translator' not in values:
        values.append('translator')
    if _config_bool(config.get('metadata_collect_cover'), True) and 'cover' not in values:
        values.append('cover')
    return values


def _metadata_missing_condition(selected_fields, artist_sql='NULL',
                                localized_sql='NULL', translator_sql='NULL',
                                ignored_fields=()):
    """Build scan eligibility from missing fields, including legacy translators."""
    ignored_fields = set(ignored_fields or ())
    conditions = [
        'COALESCE(author, "") = ""',
        'COALESCE(summary, "") = ""',
        'COALESCE(genre, "") = ""',
        'COALESCE(cover_image, "") = ""',
        "INSTR(COALESCE(summary, ''), '작품소개') > 0",
        "SUBSTR(RTRIM(COALESCE(summary, '')), -3) = '...'",
        "INSTR(COALESCE(title_alias, ''), '작품소개') > 0",
        "(INSTR(COALESCE(link, ''), 'ridibooks.com/books/') > 0 "
        "AND INSTR(COALESCE(link, ''), CHAR(63)) > 0)",
    ]
    if 'isbn' not in ignored_fields:
        conditions.extend([
            'COALESCE(isbn, "") = ""',
            "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(UPPER(TRIM(COALESCE(isbn, ''))), "
            "'ISBN-13', ''), 'ISBN-10', ''), 'ISBN', ''), '-', ''), ' ', '') "
            "IN ('0000000000', '0000000000000')",
        ])
    if artist_sql != 'NULL':
        conditions.append(f'COALESCE({artist_sql}, "") = ""')
    if localized_sql != 'NULL':
        conditions.append(f'COALESCE({localized_sql}, "") = ""')
    if 'translator' in selected_fields and translator_sql != 'NULL':
        conditions.append(f'COALESCE({translator_sql}, "") = ""')
    return ' OR '.join(conditions)


def _json_values(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    try:
        parsed = json.loads(value or '[]')
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else [parsed] if isinstance(parsed, dict) else []


def _json_names(value):
    result = []
    for item in _json_values(value):
        if isinstance(item, dict):
            item = item.get('name') or item.get('title') or item.get('author')
        item = str(item or '').strip()
        if item and item not in result:
            result.append(item)
    return result


def _join_terms(value):
    raw_values = value if isinstance(value, (list, tuple)) else [value]
    values = []
    for raw_value in raw_values:
        if isinstance(raw_value, dict):
            raw_value = raw_value.get('name') or raw_value.get('label') or ''
        values.extend(re.split(r'[,;|\n]', html_lib.unescape(str(raw_value or ''))))
    result = []
    for item in values:
        item = html_lib.unescape(str(item or '')).strip()
        if item and item != '-' and item.casefold() not in {x.casefold() for x in result}:
            result.append(item)
    return ', '.join(result)


def _merge_variant_genres(incoming, existing):
    """Merge genres while replacing mutually exclusive product variants."""
    incoming_terms = [part.strip() for part in _join_terms(incoming).split(',') if part.strip()]
    existing_terms = [part.strip() for part in _join_terms(existing).split(',') if part.strip()]
    variant_groups = (
        {'만화 e북', '만화 연재', '웹툰'},
        {'소설 e북', '웹소설', '라이트노벨'},
    )
    replaced = set()
    incoming_keys = {term.casefold() for term in incoming_terms}
    for group in variant_groups:
        group_keys = {term.casefold() for term in group}
        if incoming_keys & group_keys:
            replaced.update(group_keys)
    kept_existing = [term for term in existing_terms if term.casefold() not in replaced]
    return _join_terms([*incoming_terms, *kept_existing])


def _merge_converted_genres(incoming, existing, rules, overwrite=False):
    """Apply genre rules to saved terms before retaining them in a merge."""
    incoming = _metadata_convert_terms(incoming, rules)
    if overwrite:
        return incoming
    return _merge_variant_genres(incoming, _metadata_convert_terms(existing, rules))


def _metadata_has_adult_genre(value, rules=None):
    converted = _metadata_convert_terms(value, rules or {})
    return any('성인' in term for term in _join_terms(converted).split(', '))


def _merge_preserving_genres(incoming, existing, rules):
    """Preserve existing genre data while retaining an explicit adult marker."""
    if (_metadata_has_adult_genre(incoming, rules)
            and not _metadata_has_adult_genre(existing, rules)):
        return _merge_converted_genres('성인', existing, rules, overwrite=False)
    return str(existing or '').strip()


def _join_links(*values):
    result = []
    for value in values:
        items = value if isinstance(value, (list, tuple)) else re.split(r'[,;|\n]', str(value or ''))
        for item in items:
            item = html_lib.unescape(str(item or '')).strip()
            parsed = urlparse(item)
            host = (parsed.hostname or '').casefold().removeprefix('www.')
            if host == 'ridibooks.com' and parsed.path.startswith('/books/'):
                # Search-result tracking parameters are not part of the book
                # identity and otherwise make the same Ridi product look like
                # two different links.
                item = f'https://ridibooks.com{parsed.path}'
            if item and item not in result:
                result.append(item)
    return ', '.join(result)


def _mangabaka_series_ids(value):
    """Extract explicit Series DB IDs from saved MangaBaka links."""
    if isinstance(value, (list, tuple)):
        links = value
    else:
        raw = str(value or '').strip()
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            decoded = None
        links = decoded if isinstance(decoded, list) else re.split(r'[,;|\n]', raw)

    result = []
    for raw_link in links:
        link = html_lib.unescape(str(raw_link or '').strip())
        if not link:
            continue
        if link.startswith('//'):
            link = 'https:' + link
        elif not re.match(r'^[a-z][a-z0-9+.-]*://', link, re.IGNORECASE):
            link = 'https://' + link.lstrip('/')
        parsed = urlparse(link)
        host = (parsed.hostname or '').casefold().removeprefix('www.')
        if host != 'mangabaka.org' and not host.endswith('.mangabaka.org'):
            continue
        for segment in reversed([part for part in parsed.path.split('/') if part]):
            if re.fullmatch(r'\d+', segment):
                series_id = int(segment)
                if series_id > 0 and series_id not in result:
                    result.append(series_id)
                break
    return result


def _link_provider(value):
    """Return the metadata provider represented by one external URL."""
    host = (urlparse(str(value or '').strip()).hostname or '').casefold()
    if host == 'mangabaka.org' or host.endswith('.mangabaka.org'):
        return 'series_db'
    if host == 'ridibooks.com' or host.endswith('.ridibooks.com') or host == 'ridi.com' or host.endswith('.ridi.com'):
        return 'ridi'
    if host == 'series.naver.com':
        return 'naver'
    if host == 'comic.naver.com':
        return 'naver_webtoon'
    if host.endswith('kyobobook.co.kr'):
        return 'kyobo'
    if host == 'yes24.com' or host.endswith('.yes24.com'):
        return 'yes24'
    if host.endswith('kakao.com'):
        return 'kakao'
    if host.endswith('munpia.com'):
        return 'munpia'
    if host.endswith('novelpia.com'):
        return 'novelpia'
    return ''


def _replace_provider_links(existing, incoming):
    """Replace stale editions from providers represented by incoming links.

    Applying a newly selected Ridi e-book must remove an older Ridi serial
    link while preserving unrelated Naver, Kakao, or database links.
    """
    incoming_links = _join_links(incoming).split(', ') if _join_links(incoming) else []
    incoming_providers = {_link_provider(link) for link in incoming_links}
    incoming_providers.discard('')
    existing_links = _join_links(existing).split(', ') if _join_links(existing) else []
    kept = [
        link for link in existing_links
        if not _link_provider(link) or _link_provider(link) not in incoming_providers
    ]
    return _join_links(kept, incoming_links)


def _metadata_title(value):
    text = html_lib.unescape(str(value or '')).strip()
    text = re.split(r'\s*작품\s*소개\s*[:：]', text, maxsplit=1)[0]
    return re.sub(r'\s+', ' ', text).strip()


def _ridi_search_title(value):
    """Clean provider-only labels from a Ridi search result title."""
    text = _metadata_title(value)
    return re.sub(
        r'^\s*(?:\[\s*(?:e북|전자책|웹툰|연재|웹소설|라이트노벨|라노벨|소설)\s*\]|【\s*(?:e북|전자책|웹툰|연재|웹소설|라이트노벨|라노벨|소설)\s*】)\s*',
        '', text, count=1, flags=re.IGNORECASE)


def _metadata_variant_excluded(value):
    """Reject editions that are not a normal work or volume candidate."""
    text = html_lib.unescape(str(value or '')).casefold()
    return any(marker in text for marker in (
        '세트', '전권', '합본', '묶음', '체험판', 'box set', 'boxset', 'bundle',
    ))


def _is_provider_site_summary(value):
    text = re.sub(r'\s+', ' ', _html_text(str(value or ''))).strip()
    return bool(re.fullmatch(
        r'웹툰,? 웹소설,? 전자책 모두 여기에! 이야기를 즐기는 나만의 공간,? RIDI[.!]?',
        text, re.I))


def _metadata_summary(value, title=''):
    """Remove provider labels that were accidentally copied into summaries.

    Some provider pages expose a description as ``제목 작품소개: 설명`` (and
    occasionally as the placeholder ``작품소개: 작품소개``).  The label and
    title are not part of the book description, so keep only the description
    while preserving any HTML such as ComicInfo ``<img>`` tags.
    """
    text = html_lib.unescape(str(value or '')).strip()
    if not text or _is_provider_site_summary(text):
        return ''
    # Strip a provider's leading section heading without flattening body HTML.
    text = re.sub(r'^\s*<(h[1-6]|p|div|strong|b)\b[^>]*>\s*작품\s*소개\s*[:：]?\s*</\1>\s*', '', text, count=1, flags=re.I)
    text = re.sub(r'^\s*(?:#{1,6}\s*)?작품\s*소개(?:\s*[:：]\s*|\s+|$)', '', text, count=1)
    text = re.sub(r'^\s*\[\s*줄거리\s*\]\s*', '', text, count=1)
    clean_title = _metadata_title(title)
    if clean_title:
        text = re.sub(
            r'^\s*' + re.escape(clean_title) + r'\s*작품\s*소개\s*[:：]\s*',
            '', text, count=1, flags=re.IGNORECASE)
    # Handle a title variant that differs only by a leading publisher tag.
    text = re.sub(
        r'^\s*(?:\[[^\]\r\n]+\]\s*)?[^\r\n:]{1,200}?\s+작품\s*소개\s*[:：]\s*',
        '', text, count=1, flags=re.IGNORECASE)
    # Providers sometimes repeat the label as its placeholder value.
    for _ in range(2):
        text = re.sub(r'^\s*작품\s*소개\s*[:：]\s*', '', text, count=1, flags=re.IGNORECASE)
    text = text.strip()
    if re.fullmatch(r'작품\s*소개\s*[:：]?\s*', text, flags=re.IGNORECASE):
        return ''
    return text


def _summary_image_tags(value):
    class Images(HTMLParser):
        def __init__(self):
            super().__init__(); self.images = []
        def handle_starttag(self, tag, attrs):
            if tag.lower() != 'img':
                return
            attributes = dict(attrs)
            src = html_lib.unescape(attributes.get('data-src') or attributes.get('src') or '').strip()
            if src.startswith('//'):
                src = 'https:' + src
            if not re.match(r'^https?://[^/\s]+/', src, re.I):
                return
            image = '<img src="' + html_lib.escape(src, quote=True) + '"/>'
            if image not in self.images:
                self.images.append(image)
    parser = Images()
    parser.feed(str(value or ''))
    return parser.images


def _summary_preserve_images(existing, incoming):
    """Provider plain text must not erase a book's existing introduction art."""
    incoming = str(incoming or '')
    if not incoming.strip() or _summary_image_tags(incoming):
        return incoming
    images = _summary_image_tags(existing)
    return '\n'.join(images) + '\n\n' + incoming if images else incoming


def _ridi_summary_with_images(source, summary, book_id):
    # Legacy pages expose introduction art separately from JSON-LD text.
    # Accept only the selected product's intro URL, not covers/recommendations.
    expected = 'misc.ridibooks.com/desc.intro/' + str(book_id)
    images = [tag for tag in _summary_image_tags(source)
              if re.search(r'https?://' + re.escape(expected) + r'(?:[?"/]|$)', tag)]
    return _summary_preserve_images(''.join(images), summary)


def _summary_needs_cleanup(value):
    """Detect the provider title/label prefix in an already stored summary."""
    raw = str(value or '').strip()
    return bool(raw and _metadata_summary(raw) != raw)


def _summary_should_refresh(existing, incoming):
    """Allow a longer provider description to replace a truncated preview."""
    current = str(existing or '').strip()
    replacement = str(incoming or '').strip()
    if not replacement:
        return False
    if _summary_image_tags(replacement) and not _summary_image_tags(current):
        return True
    if not current or _summary_needs_cleanup(current):
        return True
    return len(replacement) > len(current) and current.endswith('...')


def _metadata_keyword_list(value):
    """Read comma/newline separated search keywords without duplicating them."""
    raw = value if isinstance(value, (list, tuple)) else re.split(r'[,;|\n]+', str(value or ''))
    result = []
    seen = set()
    for item in raw:
        term = re.sub(r'\s+', ' ', str(item or '')).strip()
        key = term.casefold()
        if term and key not in seen:
            result.append(term)
            seen.add(key)
    return result


def _metadata_search_query(value, config):
    """Remove only explicitly configured terms; preserve title parentheses.

    The legacy keep-key storage now backs the special-exclusion field.
    Both exclusion lists use literal, case-insensitive matching.
    """
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    terms = set()
    for key in ('metadata_search_remove_keywords', 'metadata_search_keep_keywords'):
        terms.update(_metadata_keyword_list(config.get(key)))
    if terms:
        # A single substitution avoids removing newly formed matches on this pass.
        pattern = '|'.join(re.escape(term) for term in sorted(terms, key=len, reverse=True))
        text = re.sub(pattern, ' ', text, flags=re.IGNORECASE)
    return re.sub(r'\s+', ' ', text).strip()


def _read_series_dates(gateway, key):
    raw = gateway.get_setting(key, '{}')
    if isinstance(raw, dict):
        raw = raw.get('value', '{}')
    try:
        value = json.loads(raw or '{}')
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _chapter_file_coverage(files, total):
    """Compare positive episode numbers; episode zero is an optional prologue."""
    try:
        total = int(total)
    except (ValueError, TypeError):
        return {}
    if not 0 < total <= 1000000:
        return {}
    intervals = []
    unknown = False
    for row in files:
        if str(row.get('file_format') or '').lower() not in {'txt', 'text', 'epub'}:
            unknown = True
            continue
        name = Path(str(row.get('file_path') or '')).stem
        match = re.search(r'(?:^|\s)(\d{1,6})\s*[-~～]\s*(\d{1,6})(?:\s*(?:화|회))?(?:\s*\([^)]*\)|\s*\[[^]]*\])*\s*$', name)
        if not match:
            unknown = True
            continue
        start, end = map(int, match.groups())
        if end < start:
            unknown = True
            continue
        if end >= 1 and start <= total:
            intervals.append((max(1, start), min(total, end)))
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    present = sum(end - start + 1 for start, end in merged)
    return {'total': total, 'present': present, 'missing': max(0, total - present),
            'known': bool(intervals) and not unknown}


def _volume_file_coverage(files, total):
    """Compare indexed volume numbers with the provider's total volume count."""
    try:
        total = int(total or 0)
    except (ValueError, TypeError, OverflowError):
        total = 0
    if not 0 < total <= 1000000:
        return {'known': False, 'present': 0, 'total': 0, 'missing': 0}
    volumes = set()
    for row in files or ():
        try:
            volume = float(_detail_file_metadata(row).get('volume') or 0)
        except (TypeError, ValueError, OverflowError):
            volume = 0
        if 0 < volume <= total:
            volumes.add(volume)
    # Older rows may have a total Count but no persisted per-file Volume.
    present = len(volumes) if volumes else min(total, len(files or ()))
    present = min(total, present)
    return {
        'known': True,
        'present': present,
        'total': total,
        'missing': max(0, total - present),
    }


def _detail_holdings_coverage(files, publication_status):
    """Presentation only: keep source Count/status intact and never reopen archives."""
    try:
        from services.series_coverage import coverage
    except ImportError:
        # Older cores have no shared coverage helper. Do not require a core upgrade.
        if str(publication_status or '').strip() != '2':
            return {'holdings_status': 'unknown', 'holdings_label': ''}
        totals = [_detail_file_metadata(row).get('count') for row in files or ()]
        total = max((_metadata_number(value, integer_only=True) or 0 for value in totals), default=0)
        current = _volume_file_coverage(files, total)
        missing = current.get('known') and current.get('missing', 0) > 0
        return {'holdings_status': 'missing' if missing else 'unknown',
                'holdings_label': ('누락 (' + str(current['present']) + '/' + str(current['total']) + '권)') if missing else ''}
    return coverage(files, publication_status)


def _series_dates_key(library_id, series_name):
    identity = json.dumps([str(library_id), str(series_name)], ensure_ascii=False)
    return 'rabbit_plugins:publication_dates:' + hashlib.sha256(identity.encode()).hexdigest()


def _metadata_hold_key(library_id, series_name):
    identity = json.dumps([str(library_id), str(series_name)], ensure_ascii=False)
    return 'rabbit_plugins:metadata_hold:' + hashlib.sha256(identity.encode()).hexdigest()


def _read_metadata_hold(gateway, library_id, series_name):
    stored = gateway.get_setting(_metadata_hold_key(library_id, series_name))
    try:
        value = json.loads((stored or {}).get('value') or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get('reason') == 'author_conflict' else {}


def _metadata_hold_entries(gateway, db_type):
    """List author-conflict holds, resolving older hash-only records to books."""
    rows = gateway.fetch_all(
        "SELECT `key`, `value` FROM settings "
        "WHERE `key` LIKE ? ESCAPE '!'",
        ('rabbit_plugins:metadata!_hold:%',))
    pending = {}
    for row in rows or ():
        key = str(row.get('key') or row.get('KEY') or '')
        try:
            value = json.loads(row.get('value') or row.get('VALUE') or '{}')
        except (TypeError, ValueError):
            continue
        if key and isinstance(value, dict) and value.get('reason') == 'author_conflict':
            pending[key] = value
    if not pending:
        return []

    libraries = {}
    try:
        libraries = {
            str(row.get('id')): str(row.get('name') or '')
            for row in gateway.fetch_all('SELECT id, name FROM libraries', ()) or ()
        }
    except Exception:
        pass

    legacy_keys = {
        key for key, value in pending.items()
        if not value.get('series_name') or value.get('library_id') is None
    }
    legacy_rows = {}
    if legacy_keys:
        for row in gateway.fetch_all(
                'SELECT MIN(b.id) AS book_id, b.library_id, b.series_name, '
                'COUNT(*) AS book_count, MAX(l.name) AS library_name '
                'FROM books b LEFT JOIN libraries l ON l.id = b.library_id '
                'WHERE COALESCE(b.is_deleted, 0) = 0 '
                'GROUP BY b.library_id, b.series_name', ()) or ():
            identity_key = _metadata_hold_key(row.get('library_id'), row.get('series_name'))
            if identity_key in legacy_keys:
                legacy_rows[identity_key] = row

    result = []
    for key, hold in pending.items():
        identity = legacy_rows.get(key, {})
        library_id = hold.get('library_id', identity.get('library_id'))
        series_name = str(hold.get('series_name') or identity.get('series_name') or '').strip()
        book_id = hold.get('book_id') or identity.get('book_id')
        try:
            book_id = int(book_id)
        except (TypeError, ValueError):
            continue
        if not series_name or library_id is None:
            continue
        candidates = [
            {
                'source': str(item.get('source') or ''),
                'title': str(item.get('title') or '').strip(),
                'author': str(item.get('author') or '').strip(),
                'url': str(item.get('url') or '').strip(),
            }
            for item in hold.get('candidates') or ()
            if isinstance(item, dict) and item.get('title') and item.get('author')
        ]
        result.append({
            'db_type': db_type,
            'book_id': book_id,
            'library_id': library_id,
            'library_name': str(hold.get('library_name') or identity.get('library_name')
                                or libraries.get(str(library_id)) or ''),
            'series_name': series_name,
            'book_count': int(identity.get('book_count') or hold.get('book_count') or 0),
            'query': str(hold.get('query') or series_name),
            'checked_at': str(hold.get('checked_at') or ''),
            'auto_last_message': str(hold.get('auto_last_message') or ''),
            'candidates': candidates,
        })
    result.sort(key=lambda item: (item['checked_at'], item['series_name']), reverse=True)
    return result


def _metadata_date(value):
    text = str(value or '').strip()[:10].replace('.', '-').replace('/', '-')
    if re.fullmatch(r'\d{8}', text):
        text = f'{text[:4]}-{text[4:6]}-{text[6:]}'
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ''


_PROVIDER_SITE_KEYWORDS = frozenset({
    '리디', 'ridi', '리디북스', 'ridibooks', '책', 'webnovel',
    '웹툰', '웹소설', 'webtoon', 'comic', 'ebook', 'e북', '전자책',
})


def _metadata_content_tags(tags, *records):
    """Provider SEO credits are metadata, not content keywords."""
    excluded = set(_PROVIDER_SITE_KEYWORDS)
    for record in records:
        for field in ('author', 'cover_artist', 'translator', 'publisher', 'title', 'genre'):
            excluded.update(_title_key(term) for term in _join_terms(record.get(field)).split(', ') if term)
    return _join_terms([term for term in _join_terms(tags).split(', ')
                        if term and _title_key(term) not in excluded])


def _metadata_cover_url(value):
    """Remove Naver's thumbnail transform, retaining unrelated query parameters."""
    if not isinstance(value, str):
        return ''
    value = html_lib.unescape(value).strip()
    if value.startswith('//'):
        value = 'https:' + value
    parsed = urlparse(value)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname:
        return value
    if parsed.hostname.lower().endswith('.pstatic.net'):
        query = [(key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
                 if not (key == 'type' and re.fullmatch(r'[mw]\d+(?:x\d+)?', val))]
        return parsed._replace(query=urlencode(query)).geturl()
    return value


def _metadata_cover_size(url):
    """Read bounded image headers; never download a whole image just to rank it."""
    import requests
    from PIL import ImageFile

    try:
        with requests.get(url, headers={'User-Agent': 'Mozilla/5.0'},
                          stream=True, timeout=(3, 5)) as response:
            response.raise_for_status()
            parser = ImageFile.Parser()
            consumed = 0
            deadline = time.monotonic() + 8
            for chunk in response.iter_content(16384):
                consumed += len(chunk)
                if consumed > 262144 or time.monotonic() > deadline:
                    break
                parser.feed(chunk)
                if parser.image:
                    return parser.image.size
                if consumed >= 262144:
                    break
    except Exception:
        pass
    return (0, 0)


def _metadata_clean(item):
    """Normalize one crawler/Series.db item to the plugin's DB field names."""
    item = dict(item or {})
    title = _metadata_title(item.get('title') or item.get('name') or '')
    genres = item.get('genre', item.get('genres', ''))
    tags = item.get('tags', '')
    author = _join_terms(item.get('author') or item.get('authors') or item.get('writer'))
    publisher = str(item.get('publisher') or '').strip()
    genre_text = _join_terms(genres)
    genre_keys = {term.strip().casefold() for term in re.split(r'[,;|\n]', genre_text) if term.strip()}
    metadata_keys = {
        term.strip().casefold()
        for value in (author, publisher, title, _join_terms(item.get('cover_artist') or item.get('artists') or item.get('penciller')), _join_terms(item.get('translator') or item.get('translators')))
        for term in re.split(r'[,;|\n]', value)
        if term.strip()
    }
    clean_tags = [term.strip() for term in re.split(r'[,;|\n]', _join_terms(tags))
                  if term.strip()
                  and term.strip().casefold() not in genre_keys
                  and term.strip().casefold() not in metadata_keys]
    isbn = next((str(value).strip() for value in (
        item.get('isbn'), item.get('isbn13'), item.get('isbn10')
    ) if value and not _metadata_is_placeholder_isbn(value)), '')
    uci = (_metadata_uci_from_mapping(item)
           or _metadata_uci_from_jsonld(item.get('identifier')))
    result = {
        'title': title,
        'localized_series': str(item.get('localized_series') or item.get('original_title') or '').strip(),
        'author': author,
        'cover_artist': _join_terms(item.get('cover_artist') or item.get('artists') or item.get('penciller')),
        'translator': _join_terms(item.get('translator') or item.get('translators') or item.get('translation')),
        'publisher': publisher,
        'summary': _metadata_summary(item.get('summary') or item.get('description') or '', title),
        'genre': genre_text,
        'tags': ', '.join(dict.fromkeys(clean_tags)),
        'release_date': _metadata_date(item.get('release_date') or item.get('releaseDate')),
        'total_chapters': int(item['total_chapters']) if re.fullmatch(r'[0-9]{1,7}', str(item.get('total_chapters', ''))) and 0 < int(item['total_chapters']) <= 1000000 else 0,
        'publication_start_date': _metadata_date(item.get('publication_start_date')),
        'publication_end_date': _metadata_date(item.get('publication_end_date')),
        'publication_status_label': '연재중단' if item.get('publication_status_label') == '연재중단' else '',
        'publication_status': str(item.get('publication_status', '')) if str(item.get('publication_status', '')) in {'0', '1', '2'} else '',
        'books_lv': str(item.get('books_lv') or '').strip(),
        'isbn': isbn,
        'uci': uci,
        'link': _join_links(item.get('link') or item.get('url') or item.get('web_url') or ''),
        'cover': _metadata_cover_url(item.get('cover') or item.get('cover_url') or item.get('coverUrl') or ''),
        'is_standalone': item.get('is_standalone') is True,
    }
    result['tags'] = _metadata_content_tags(result['tags'], result)
    return {key: value for key, value in result.items() if value}


def _metadata_remove_terms(value, excluded):
    excluded_keys = {
        str(term or '').strip().casefold()
        for term in re.split(r'[,;|\n]', str(excluded or ''))
        if str(term or '').strip()
    }
    if not excluded_keys:
        return _join_terms(value)
    terms = [
        term for term in re.split(r'[,;|\n]', str(value or ''))
        if term.strip().casefold() not in excluded_keys
    ]
    return _join_terms(terms)


def _metadata_author_cleanup(existing, incoming, artist):
    """Remove misplaced illustrator credits without bypassing no-overwrite."""
    existing = str(existing or '').strip()
    incoming = str(incoming or '').strip()
    artist = str(artist or '').strip()
    if not artist:
        return existing or incoming
    if incoming and _metadata_author_key(incoming) == _metadata_author_key(artist):
        # A creator credited for both writing and drawing still belongs in
        # the writer field. Replace an older romanized credit when the
        # provider supplies the same person's Korean name.
        if not existing or (re.search(r'[\uac00-\ud7a3]', incoming)
                            and not re.search(r'[\uac00-\ud7a3]', existing)):
            return incoming
        return existing
    cleaned_existing = _metadata_remove_terms(existing, artist) if existing else ''
    cleaned_incoming = _metadata_remove_terms(incoming, artist) if incoming else ''
    return cleaned_existing or cleaned_incoming


def _metadata_artist_refresh(existing, incoming):
    """Replace a legacy romanized artist with a provider's Korean value."""
    existing = str(existing or '').strip()
    incoming = str(incoming or '').strip()
    if not existing or not incoming or existing == incoming:
        return ''
    has_hangul = lambda value: bool(re.search(r'[\uac00-\ud7a3]', value))
    return incoming if has_hangul(incoming) and not has_hangul(existing) else ''


def _parse_rating_level(value):
    """Convert the core/ComicInfo books_lv variants to a conservative level."""
    if value is None:
        return None
    text = str(value).strip().casefold()
    if not text or text in ('-', 'none', 'null'):
        return None
    try:
        numeric = float(text)
    except (TypeError, ValueError):
        numeric = None
    if numeric is not None:
        if numeric >= 18:
            return 18
        if numeric >= 15:
            return 15
        if numeric >= 0:
            return 0
    compact = re.sub(r'[\s_-]+', '', text)
    if compact == 'm' or compact in {
        'r18', 'r18+', 'x18+', 'xrated', 'adultonly18+', 'adultsonly18+',
        'adultonly18', 'adultsonly18', '18+', '18세', '18세이상',
        'adult', '성인', '19금', '청소년관람불가'
    } or re.search(r'(?:r18|adult|성인|19금|청소년관람불가|18세|18\+|x-rated)', text):
        return 18
    if compact in {'ma15', 'ma15+', 'm15', 'm15+', '15세', '15+', '청소년'} or re.search(r'(?:ma15|m15|15세|15\+|청소년)', text):
        return 15
    if compact in {'everyone', 'general', 'all', 'allages', '전체', '전체이용가', '일반', '전연령', '0세'}:
        return 0
    return None


def _fallback_effective_level(row):
    """Use books_lv when an older core has no ContentRatingService contract."""
    level = _parse_rating_level(row.get('books_lv'))
    return 18 if level is None else level


def _home_rating_group_dir(path, file_format):
    from repositories.rated_series_page import _dir
    return _dir(path, file_format)


def _home_rating_visible_series(db_type, rows, max_rating):
    """Batch the core series-rating check for one recent-books page.

    The dashboard only needs a small set of recent candidates. Reuse the core
    rating expressions to check those series in one query instead of repeating
    per-book permission lookups for every candidate.
    """
    if not rows:
        return set()
    try:
        import database
        from repositories.rated_series_page import (
            _dir, _has_pending_delete_column, _rating_expressions,
        )
    except ImportError:
        return None

    candidates = set()
    for row in rows:
        try:
            library_id = int(row.get('library_id'))
        except (TypeError, ValueError):
            continue
        series_name = row.get('series_name') or '기타 단행본'
        group_dir = _dir(row.get('file_path'), row.get('file_format'))
        candidates.add((library_id, series_name, group_dir))
    if not candidates:
        return set()

    conn = None
    try:
        conn = database.get_connection(db_type)
        level_expr, directory_expr, rating_params = _rating_expressions(conn)
        candidate_values = []
        params = []
        for index, (library_id, series_name, group_dir) in enumerate(sorted(candidates)):
            candidate_values.append(
                'SELECT ? AS library_id, ? AS group_name, ? AS group_dir'
                if index == 0 else 'SELECT ?, ?, ?'
            )
            params.extend((library_id, series_name, group_dir))

        pending_delete = (
            'COALESCE(l.pending_delete, 0)=0'
            if _has_pending_delete_column(conn, db_type) else '1=1'
        )
        sql = f"""WITH candidates(library_id, group_name, group_dir) AS (
                {' UNION ALL '.join(candidate_values)}
            ), series_ratings AS (
                SELECT c.library_id, c.group_name, c.group_dir,
                       MAX({level_expr}) AS series_level
                FROM candidates c
                JOIN books b
                  ON b.library_id=c.library_id
                 AND COALESCE(NULLIF(b.series_name,''),'기타 단행본')=c.group_name
                 AND ({directory_expr})=c.group_dir
                LEFT JOIN libraries l ON l.id=b.library_id
                WHERE (b.is_deleted=0 OR b.is_deleted IS NULL)
                  AND {pending_delete}
                GROUP BY c.library_id, c.group_name, c.group_dir
            )
            SELECT library_id, group_name, group_dir
            FROM series_ratings
            WHERE series_level <= ?"""
        params.extend(rating_params)
        params.append(int(max_rating))
        cursor = conn.cursor()
        cursor.execute(sql, tuple(params))
        return {
            (int(row['library_id']), row['group_name'], row['group_dir'])
            for row in cursor.fetchall()
        }
    except Exception as error:
        print('[Rabbit widget] 묶음 연령등급 확인 실패, 기존 권한 확인으로 전환: '
              f'{type(error).__name__}: {error}')
        return None
    finally:
        if conn is not None:
            conn.close()


def _load_core_dependencies():
    """Load core contracts while keeping missing optional capabilities safe."""
    missing = []
    dependencies = {}
    try:
        from api import auth as auth_api
    except ImportError as exc:
        return None, (
            f'Rabbit Plugins {PLUGIN_VERSION} requires BookOasis core main '
            f'{REQUIRED_CORE_COMMIT} or later; api.auth could not be loaded ({exc}).'
        )

    required = 'check_adult_permission'
    dependency = getattr(auth_api, required, None)
    if callable(dependency):
        dependencies[required] = dependency
    else:
        missing.append(f'api.auth.{required}')

    # 구버전 코어에는 아직 없는 선택 기능이다. 다운로드는 항상 거부하고,
    # 등급 권한 함수는 없을 때 플러그인 자체의 books_lv 판정을 사용한다.
    for name in ('check_download_permission', 'check_book_rating_permission'):
        dependency = getattr(auth_api, name, None)
        if callable(dependency):
            dependencies[name] = dependency
    dependencies.setdefault('check_download_permission', lambda: False)
    dependencies['check_book_rating_permission'] = dependencies.get('check_book_rating_permission')

    try:
        from services.content_rating_service import ContentRatingService
    except ImportError:
        dependencies['ContentRatingService'] = None
    else:
        dependencies['ContentRatingService'] = ContentRatingService

    if missing:
        missing_names = ', '.join(missing)
        return None, (
            f'Rabbit Plugins {PLUGIN_VERSION} requires BookOasis core main '
            f'{REQUIRED_CORE_COMMIT} or later. Missing core API: {missing_names}. '
            'Please update BookOasis or switch to the core detail renderer.'
        )
    return dependencies, None


def tokens(value):
    return {part.strip().casefold() for part in re.split(r'[,;|\n]', str(value or ''))
            if part.strip() and part.strip() != '-'}


_RECOMMENDATION_IGNORED_TERMS = frozenset({'만화 e북', '만화연재', '개인스캔'})


def _recommendation_tokens(field, value):
    terms = tokens(value)
    if field in ('genre', 'tags'):
        terms.difference_update(_RECOMMENDATION_IGNORED_TERMS)
    return terms


def _term_filter(groups):
    clauses, values = [], []
    for field, terms in groups.items():
        for term in sorted(terms)[:12]:
            clause = f"LOWER(COALESCE(b.{field}, '')) LIKE ? ESCAPE '!'"
            value = '%' + term.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            clauses.append(clause)
            values.append(value)
    if not clauses:
        return '', []
    return '(' + ' OR '.join(clauses) + ')', values


def _title_key(value):
    text = unicodedata.normalize('NFKC', str(value or '')).casefold()
    return re.sub(r'[\s‐‑‒–—―−-]+', '', text)


def _series_title_key(value):
    text = re.sub(r'\s*\[[^\[\]]+\]\s*$', '', str(value or '').strip())
    return _title_key(re.sub(r'["“”„‟″′〝〞]', '', text))


def _metadata_match_key(value):
    """Build a strict work-title key for automatic candidate matching.

    Search pages include provider labels, volume markers, and edition labels in
    their link text.  Those parts are safe to remove for comparison.  Extra
    title words are kept, so a related work such as ``위장복을 벗으면 야수``
    cannot match the shorter work ``벗으면 야수``.
    """
    text = unicodedata.normalize('NFKC', html_lib.unescape(str(value or '')).strip())
    if not text:
        return ''
    # Provider/imprint labels are commonly prepended in square or round
    # brackets: [e북] [베리쉬] 제목, [코이] 제목.
    for _ in range(4):
        stripped = re.sub(
            r'^\s*(?:\[[^\]]+\]|【[^】]+】|\([^)]*\)|（[^）]*）)\s*', '', text)
        if stripped == text:
            break
        text = stripped
    # Remove a volume/chapter marker and its trailing edition labels.
    text = re.sub(
        r'\s*(?:제?\s*\d+(?:[.,]\d+)?\s*(?:권|화|편|vol(?:ume)?\.?)'
        r'|\(\s*총\s*\d+\s*(?:권|화|편)(?:\s*/[^)]*)?\)'
        r'|【\s*총\s*\d+\s*(?:권|화|편)(?:\s*/[^】]*)?】)'
        r'(?:\s*(?:\[[^\]]+\]|【[^】]+】|\([^)]*\)|（[^）]*）))*\s*$',
        '', text, flags=re.IGNORECASE)
    # Search results sometimes put only an edition label after the title.
    text = re.sub(
        r'(?:\s*(?:\[[^\]]+\]|【[^】]+】|\([^)]*\)|（[^）]*）))+\s*$',
        '', text)
    # Retailers mix ASCII, curly and double-prime quotation marks in the
    # same work title. They are typography, not an identity difference.
    return _title_key(re.sub(r'["“”„‟″′〝〞]', '', text))


def _series_db_title_matches(query, candidate_title):
    """Local aliases include identity qualifiers, not retailer edition labels."""
    def key(value):
        text = html_lib.unescape(str(value or '')).strip()
        return _title_key(re.sub(r'["“”„‟″′〝〞]', '', text))
    return bool(key(query)) and key(query) == key(candidate_title)


def _metadata_title_matches(query, candidate_title, allow_partial=False):
    query_key = _metadata_match_key(query)
    candidate_key = _metadata_match_key(candidate_title)
    if not query_key or not candidate_key:
        return False
    if query_key == candidate_key:
        return True
    # Manual searches may intentionally use a shortened work title.  Keep
    # automatic collection exact, while allowing an entered title prefix (or
    # a provider's longer canonical title) in the manual result list.
    return bool(allow_partial and query_key in candidate_key)


def _quoted_title_search(query, finder, allow_partial=False):
    """Retry a quoted title by its distinctive opening phrase, then verify it."""
    candidates = finder(query, allow_partial)
    if candidates:
        return candidates
    text = str(query or '').strip()
    if not text.startswith(('"', '“', '″', '〝')):
        return candidates
    closing = re.search(r'["”″〞]', text[1:])
    if not closing:
        return candidates
    phrase = text[1:closing.start() + 1].strip()
    if len(_metadata_match_key(phrase)) < 12:
        return candidates
    return [candidate for candidate in finder(phrase, True)
            if _metadata_title_matches(text, candidate.get('title'),
                                       allow_partial=allow_partial)]


def _metadata_candidate_variant_label(candidate, content_kind, book_type=''):
    """Normalize a result label against the target library media kind.

    Provider category text such as ``BL 소설 e북`` contains the generic word
    ``e북``. It must never be interpreted as ``만화 e북`` when the target is a
    novel library. Apply this after every provider adapter so the correction is
    source-independent.
    """
    kind = _metadata_content_kind(content_kind)
    current = str(candidate.get('variant_label') or candidate.get('media_type_label') or '').strip()
    metadata = candidate.get('metadata') if isinstance(candidate.get('metadata'), dict) else {}
    evidence = ' '.join(str(value or '') for value in (
        current, candidate.get('title'), candidate.get('genre'),
        metadata.get('genre'), metadata.get('tags'),
    ))
    if kind != 'novel':
        return current

    is_bl = bool(re.search(r'(?<![a-z])bl(?![a-z])', evidence, re.I))
    if re.search(r'라이트\s*노벨|라노벨', evidence, re.I):
        return 'BL 라이트노벨' if is_bl else '라이트노벨'
    is_ebook = bool(re.search(r'소설\s*e북|전자책|단행본|총\s*\d+\s*권', evidence, re.I))
    is_serial = bool(re.search(r'웹소설|연재|총\s*\d+\s*화', evidence, re.I))
    if current in {'웹소설', 'BL 웹소설'}:
        return 'BL 웹소설' if is_bl else '웹소설'
    if is_ebook:
        return 'BL 소설 e북' if is_bl else '소설 e북'
    if is_serial:
        return 'BL 웹소설' if is_bl else '웹소설'
    return 'BL 소설' if is_bl else '소설'


def _metadata_source_variant_score(candidate, content_kind, book_type):
    """Prefer the configured media type when a source has exact duplicates."""
    source = str(candidate.get('source') or '').casefold()
    title = ' '.join(
        str(candidate.get(key) or '')
        for key in ('title', 'variant_label', 'genre')
    ).casefold()
    url = str(candidate.get('url') or '').casefold()
    score = 0
    if source == 'ridi':
        if book_type == 'webtoon' and '웹툰' in title:
            score += 4
        elif book_type == 'series' and ('연재' in title or '웹툰' in title):
            score += 4
        elif book_type == 'single' and ('e북' in title or '단행본' in title):
            score += 4
        elif book_type == 'novel' and ('소설' in title or '라이트노벨' in title):
            score += 4
    elif source == 'naver':
        path = urlparse(url).path
        expected = {
            'novel': '/novel/',
            'book': '/ebook/',
            'webtoon': '/comic/',
            'series': '/comic/',
            'single': '/ebook/',
        }.get(book_type or str(content_kind or '').casefold(), '')
        if expected and expected in path:
            score += 4
    return score


def _metadata_source_variant_allowed(candidate, content_kind, book_type):
    """Reject a clearly different Naver product type during auto collection."""
    source = str(candidate.get('source') or '').casefold()
    if source != 'naver':
        return True
    title = str(candidate.get('title') or '').casefold()
    if re.search(r'(?:세트|합본)', title):
        return False
    has_chapter_marker = bool(re.search(r'(?:총\s*\d+\s*화|웹툰|연재)', title))
    has_volume_marker = bool(re.search(r'(?:총\s*\d+\s*권|단행본)', title))
    if book_type == 'single':
        return has_volume_marker and not has_chapter_marker
    if book_type in {'series', 'webtoon'}:
        return has_chapter_marker and not has_volume_marker
    return True


def _volume_number(value):
    """Extract a volume/episode number from a title without treating years as volumes."""
    text = str(value or '').strip()
    if not text:
        return None
    for pattern in (
        r'(?<!\d)(\d+(?:[.,]\d+)?)\s*(?:권|화|편|vol(?:ume)?\.?)(?!\w)',
        r'(?<!\d)(\d+(?:[.,]\d+)?)\s*(?=[\]\)】])',
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        try:
            number = float(match.group(1).replace(',', '.'))
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return None


def _volume_key(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ''
    if number <= 0:
        return ''
    return str(int(number)) if number.is_integer() else f'{number:.6f}'.rstrip('0').rstrip('.')


def _row_volume_key(row):
    """Return a DB row's volume using metadata first and filename as fallback."""
    key = _volume_key(row.get('volume_index'))
    if key:
        return key
    for value in (row.get('title_alias'), row.get('title'), row.get('file_path')):
        key = _volume_key(_volume_number(value))
        if key:
            return key
    return ''


def _row_explicit_volume_key(row):
    """Return a volume only when the local name explicitly says ``N권``."""
    for value in (row.get('title_alias'), row.get('title'), row.get('file_path')):
        name = os.path.basename(str(value or '').replace('\\', '/'))
        match = re.search(r'(?<!\d)(\d+(?:\.\d+)?)\s*권(?:\b|\s|\)|\]|$)', name)
        if match:
            return _volume_key(match.group(1))
    return ''


def _row_mapped_cover(row, cover_by_volume, cover_by_title):
    """Resolve only an exact volume/title cover, never a series fallback."""
    volume = _row_explicit_volume_key(row) or _volume_key(row.get('volume_index'))
    if not volume:
        return ''
    cover = str((cover_by_volume or {}).get(volume) or '').strip()
    if cover:
        mapped_volumes = {_volume_key(key) for key, value in (cover_by_volume or {}).items()
                          if str(value or '').strip() == cover and _volume_key(key)}
        if len(mapped_volumes) > 1:
            return ''
        return cover
    title = row.get('title_alias') or row.get('title') or ''
    return str((cover_by_title or {}).get(_title_key(title)) or '').strip()


def _requires_volume_specific_cover(rows):
    """Do not fan one representative cover out across numbered local volumes."""
    rows = list(rows or ())
    return len(rows) > 1 or any(
        _row_explicit_volume_key(row) or (
            _volume_key(row.get('volume_index')) not in ('', '1')
        ) for row in rows)


def _use_ridi_volume_covers(source, rows, cover_by_volume, cover_by_title):
    """Use strict volume matching only when a local series has many volumes.

    A completed web novel is commonly stored as one TXT file such as
    ``1-470``. Ridi can still expose a one-item series map, but treating that
    map as a multi-volume contract makes the TXT range fail exact matching and
    suppresses the representative cover entirely.
    """
    return (
        str(source or '').strip().casefold() == 'ridi'
        and len(rows or ()) > 1
        and any(_row_explicit_volume_key(row) for row in (rows or ()))
        and bool(cover_by_volume or any(
            _row_mapped_cover(row, {}, cover_by_title) for row in (rows or ())))
    )


def _use_ridi_exact_single_cover(source, rows, cover):
    """Allow the selected Ridi e-book cover for one explicit local volume."""
    return (
        str(source or '').strip().casefold() == 'ridi'
        and len(rows or ()) == 1
        and bool(_row_explicit_volume_key((rows or [])[0]))
        and bool(str(cover or '').strip())
    )


def _korean_titles(titles, secondary_titles):
    result = []
    for raw in (titles, secondary_titles):
        try:
            entries = json.loads(raw or '[]') if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                title = entry.get('title')
                if not str(entry.get('language') or '').casefold().startswith('ko'):
                    continue
            else:
                title = entry
            title = str(title or '').strip()
            # Some Series.db aliases mix an ASCII opening quote with a
            # typographic closing quote, while local folders use both curly.
            if title.startswith('"') and '”' in title:
                title = '“' + title[1:]
            if title and title not in result:
                result.append(title)
    return result


def _native_titles(native_title, titles):
    """Keep the canonical original title and explicitly marked native aliases."""
    result = [str(native_title or '').strip()] if str(native_title or '').strip() else []
    try:
        entries = json.loads(titles or '[]') if isinstance(titles, str) else titles
    except (TypeError, ValueError):
        entries = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get('traits'), list):
            continue
        if 'native' not in entry['traits']:
            continue
        title = str(entry.get('title') or '').strip()
        if title and title not in result:
            result.append(title)
    return result


def _series_native_titles(series):
    try:
        titles = json.loads(series.get('native_titles') or '[]')
    except (TypeError, ValueError):
        titles = []
    canonical = str(series.get('native_title') or '').strip()
    result = [canonical] if canonical else []
    if isinstance(titles, list):
        result.extend(title.strip() for title in titles if isinstance(title, str) and title.strip())
    return list(dict.fromkeys(result))


def _recommendation_slug(item):
    series_id = item.get('series_id')
    if series_id is not None and str(series_id).strip().isdigit():
        return str(int(series_id))
    match = re.search(r'/series/([^/?#]+)', str(item.get('series_url') or ''), re.I)
    return match.group(1).casefold() if match else ''


def _recommendation_keys(item):
    keys = [_recommendation_slug(item)]
    match = re.search(r'/series/([^/?#]+)', str(item.get('series_url') or ''), re.I)
    if match:
        keys.append(match.group(1).casefold())
    return list(dict.fromkeys(key for key in keys if key))


def _relation_ids(value):
    try:
        values = json.loads(value or '[]')
    except (TypeError, ValueError):
        return []
    result = []
    if isinstance(values, list):
        for value in values:
            try:
                series_id = int(value)
            except (TypeError, ValueError):
                continue
            if series_id > 0 and series_id not in result:
                result.append(series_id)
    return result


def _series_relation_ids(row):
    """Use v2 relationships when present; keep legacy arrays for older DBs."""
    result = {kind: [] for kind in RELATION_KINDS}
    try:
        entries = json.loads(row.get('relationships_v2') or '[]')
    except (TypeError, ValueError):
        entries = []
    if isinstance(entries, list) and entries:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get('relation_type') or '').strip().casefold()
            if kind in ('main', 'parent', 'parent_story'):
                kind = 'main_story'
            elif kind == 'source':
                kind = 'original'
            if kind not in result:
                kind = 'other'
            try:
                series_id = int(entry.get('to_series_id'))
            except (TypeError, ValueError):
                continue
            if series_id > 0 and series_id not in result[kind]:
                result[kind].append(series_id)
        return result
    for kind, field in RELATION_FIELDS.items():
        result[kind] = _relation_ids(row.get(field))
    return result


def _comicinfo_metadata(book):
    return dict(_read_comicinfo(
        str(book.get('file_path') or '').strip(),
        str(book.get('file_format') or '').casefold(),
        str(book.get('cover_artist') or '').strip(),
        str(book.get('file_mtime') or ''),
        str(book.get('file_size') or ''),
    ))


def _detail_file_metadata(book):
    """Build file detail metadata from the scan database without touching media paths."""
    return {
        'artist': str(book.get('cover_artist') or '').strip(),
        'writer': str(book.get('author') or '').strip(),
        'translator': str(book.get('translator') or '').strip(),
        'format': '',
        'count': book.get('document_volume_count'),
        'volume': book.get('document_volume_index'),
        'number': book.get('document_number'),
        'date': str(book.get('release_date') or '').strip(),
        'summary': str(book.get('summary') or '').strip(),
        'localized_series': str(book.get('localized_series') or '').strip(),
        'publication_status': str(book.get('publication_status') if book.get('publication_status') is not None else '').strip(),
    }


def _optional_column_sql(gateway, table, alias, column):
    supported = {
        'books': {
            'localized_series', 'cover_artist', 'translator', 'metadata_title', 'title_alias',
            'document_volume_index', 'document_number', 'document_volume_count', 'cover_updated_at', 'publication_status', 'books_lv',
            'teams', 'locations', 'characters',
        },
        'libraries': {'content_kind'},
    }
    if column not in supported.get(table, set()):
        raise ValueError('Unsupported optional database column')
    engine = str(getattr(gateway, '_engine', 'sqlite')).casefold()
    # Request-local only: no cross-user/database state and no retained rows.
    cache = None
    cache_key = (id(gateway), engine, table)
    if has_request_context():
        cache = g.setdefault('_rabbit_column_names', {})
        if cache_key in cache:
            names = cache[cache_key]
            return (alias + '.' + column) if column in names else (
                "'unspecified'" if (table, column) == ('libraries', 'content_kind') else 'NULL')
    if engine in ('mariadb', 'mysql'):
        columns = gateway.fetch_all('SHOW COLUMNS FROM ' + table)
        name = 'Field'
    else:
        columns = gateway.fetch_all('PRAGMA table_info(' + table + ')')
        name = 'name'
    names = {str(row.get(name) or '').casefold() for row in columns}
    if cache is not None:
        cache[cache_key] = names
    if column in names:
        return alias + '.' + column
    return "'unspecified'" if (table, column) == ('libraries', 'content_kind') else 'NULL'


def _series_type_matches_library(series_type, content_kind):
    allowed_types = SERIES_TYPES_BY_LIBRARY.get(str(content_kind or 'unspecified').strip().casefold())
    return allowed_types is None or str(series_type or '').strip().casefold() in allowed_types


def _localized_series_value(book):
    return str(book.get('localized_series') or _comicinfo_metadata(book).get('localized_series') or '').strip()


def _comicinfo_summary(element):
    if element is None:
        return ''

    parts = [element.text or '']
    for child in element:
        name = child.tag.rsplit('}', 1)[-1].casefold()
        if name in ('img', 'br'):
            parts.append(ET.tostring(child, encoding='unicode', method='html'))
        else:
            parts.append(_comicinfo_summary(child))
        parts.append(child.tail or '')
    return ''.join(parts).strip()


def _metadata_number(value, integer_only=False):
    match = re.search(r'(?<!\d)(\d+(?:\.\d+)?)', str(value or ''))
    if not match:
        return None
    try:
        number = float(match.group(1))
    except (TypeError, ValueError, OverflowError):
        return None
    if number <= 0 or (integer_only and not number.is_integer()):
        return None
    return int(number) if number.is_integer() else number


def _series_volume_and_count(entries):
    """Read explicit volume/count labels from EPUB and PDF document metadata."""
    volume = count = None
    searchable = []
    volume_keys = {
        'volume', 'vol', 'volumenumber', 'seriesindex', 'volumeindex',
        'booknumber', 'bookindex', 'issuenumber', 'issue', 'groupposition',
    }
    count_keys = {
        'count', 'seriescount', 'volumecount', 'totalcount', 'totalvolumes',
        'numberofvolumes', 'totalbooks', 'numberofbooks', 'totalissues',
        'numberofissues', 'seriestotal',
    }

    for key, raw_value in entries:
        key_text = str(key or '').strip()
        value = str(raw_value or '').strip()
        if not value:
            continue
        normalized = re.sub(r'[^a-z0-9]+', '', key_text.casefold())
        searchable.append(f'{key_text}: {value}')
        if volume is None and (
            normalized in volume_keys
            or normalized.endswith(('seriesindex', 'volumeindex', 'volumenumber', 'booknumber', 'groupposition'))
        ):
            volume = _metadata_number(value)
        if count is None and (
            normalized in count_keys
            or normalized.endswith(('seriescount', 'volumecount', 'totalcount', 'totalvolumes', 'totalissues'))
        ):
            count = _metadata_number(value, integer_only=True)

    text = '\n'.join(searchable)
    if volume is None:
        match = re.search(
            r'(?i)(?:calibre[\s:_-]*)?(?:series[\s:_-]*)?'
            r'(?:index|volumes?|vol\.?|issues?|books?)'
            r'(?:[\s:_-]*(?:number|no\.?))?\s*[:=#-]?\s*(\d+(?:\.\d+)?)',
            text,
        )
        if match:
            volume = _metadata_number(match.group(1))
    if volume is None:
        match = re.search(r'(?<!\d)(\d+(?:\.\d+)?)\s*(?:권|巻)', text)
        if match:
            volume = _metadata_number(match.group(1))

    position = re.search(r'(?i)\b(\d+(?:\.\d+)?)\s*(?:of|/)\s*(\d+)\b', text)
    if position:
        volume = volume or _metadata_number(position.group(1))
        count = count or _metadata_number(position.group(2), integer_only=True)
    if count is None:
        match = re.search(
            r'(?i)(?:\b(?:series[\s:_-]*)?(?:count|total[\s:_-]*count)\b'
            r'|\b(?:total[\s:_-]*|number[\s:_-]*of[\s:_-]*)'
            r'(?:volumes?|books?|issues?)\b)\s*[:=#-]?\s*(\d+)',
            text,
        )
        if match:
            count = _metadata_number(match.group(1), integer_only=True)
    return volume, count


def _row_volume_and_count(row):
    """Resolve volume labels from persisted data and names without opening media."""
    volume = _metadata_number(row.get('volume_index'))
    count = _metadata_number(row.get('volume_count'), integer_only=True)
    path = str(row.get('file_path') or '').replace('\\', '/')
    filename = os.path.basename(path) or str(row.get('title_alias') or row.get('title') or '')
    filename = os.path.splitext(filename)[0]
    filename_volume, filename_count = _series_volume_and_count([('filename', filename)])
    volume = volume or filename_volume
    count = count or filename_count
    if count is None and re.search(
            r'(?i)(?:\(|\[|\s)(?:완결|complete|completed|finished|final)(?:\)|\]|\s|$)',
            filename):
        count = volume
    return volume, count


def _series_number(entries):
    """Read a chapter/episode number without treating it as a volume."""
    number_keys = {
        'number', 'chapternumber', 'chapter', 'episodenumber', 'episode',
    }
    searchable = []
    for key, raw_value in entries:
        key_text = str(key or '').strip()
        value = str(raw_value or '').strip()
        if not value:
            continue
        normalized = re.sub(r'[^a-z0-9]+', '', key_text.casefold())
        searchable.append(f'{key_text}: {value}')
        if normalized in number_keys:
            number = _metadata_number(value)
            if number is not None:
                return number
    text = '\n'.join(searchable)
    match = re.search(
        r'(?i)\b(?:chapter|chap\.?|episode|ep\.?|number|no\.?)\s*[:=#-]?\s*(\d+(?:\.\d+)?)',
        text,
    )
    return _metadata_number(match.group(1)) if match else None


def _metadata_publication_date(entries):
    """Use explicit publication dates; a PDF file-creation timestamp is not publication time."""
    date_keys = {'date', 'dcdate', 'publicationdate', 'publisheddate', 'datepublished', 'releasedate'}
    for key, raw_value in entries:
        value = str(raw_value or '').strip()
        if not value:
            continue
        normalized = re.sub(r'[^a-z0-9]+', '', str(key or '').casefold())
        candidates = [value] if normalized in date_keys else []
        label = re.search(
            r'(?i)(?:publication\s*date|published(?:\s+date)?|release\s*date|released\s*date|dc:date)'
            r'\s*[:=#]\s*(D:\s*\d{8,14}|\d{4}(?:[-/.]?\d{1,2})?(?:[-/.]?\d{1,2})?)',
            value,
        )
        if label:
            candidates.append(label.group(1))
        for candidate in candidates:
            match = re.search(r'(?<!\d)(\d{4})(?:[-/.]?(\d{2}))?(?:[-/.]?(\d{2}))?', candidate)
            if not match:
                continue
            try:
                return date(
                    int(match.group(1)), int(match.group(2) or 1), int(match.group(3) or 1)
                ).isoformat()
            except (ValueError, OverflowError):
                continue
    return ''


def _read_pdf_series_metadata(path, result):
    """Read PDF document properties without rendering pages."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        metadata = document.get_metadata_dict() or {}
    finally:
        document.close()
    entries = [(str(key), str(value)) for key, value in metadata.items() if value]
    entries.append(('filename', Path(path).stem))
    result['volume'], result['count'] = _series_volume_and_count(entries)
    result['number'] = _series_number(entries)
    result['date'] = _metadata_publication_date(entries)
    return result


@lru_cache(maxsize=2048)
def _read_comicinfo(path, file_format, artist, _file_mtime, _file_size):
    result = {
        'artist': artist,
        'writer': '',
        'translator': '',
        'format': '', 'count': None, 'volume': None, 'number': None, 'date': '',
        'summary': '', 'localized_series': '', 'publication_status': '',
    }
    if not path:
        return result

    if file_format == 'pdf':
        try:
            return _read_pdf_series_metadata(path, result)
        except Exception:
            # Invalid, encrypted, or unsupported PDF metadata must not break detail rendering.
            return result

    try:
        with zipfile.ZipFile(path) as archive:
            if file_format == 'epub':
                container_name = next((name for name in archive.namelist()
                                       if name.casefold() == 'meta-inf/container.xml'), None)
                opf_name = ''
                if container_name:
                    container = ET.fromstring(archive.read(container_name))
                    rootfile = next((element for element in container.iter()
                                     if element.tag.rsplit('}', 1)[-1].casefold() == 'rootfile'), None)
                    opf_name = str(rootfile.get('full-path') or '') if rootfile is not None else ''
                if not opf_name:
                    opf_name = next((name for name in archive.namelist()
                                     if name.casefold().endswith('.opf')), '')
                if not opf_name or archive.getinfo(opf_name).file_size > 2_000_000:
                    return result
                root = ET.fromstring(archive.read(opf_name))
                dates, meta, metadata_entries = [], {}, []
                for element in root.iter():
                    key = element.tag.rsplit('}', 1)[-1].casefold()
                    if key == 'date' and element.text and element.text.strip():
                        dates.append(element.text.strip())
                    if key == 'title' and element.text:
                        metadata_entries.append(('title', element.text.strip()))
                    if key == 'meta':
                        name = str(element.get('name') or element.get('property') or '').casefold()
                        value = (element.get('content') or element.text or '').strip()
                        if name and value:
                            metadata_entries.append((name, value))
                            meta[name] = value
                metadata_entries.append(('filename', Path(path).stem))
                result['volume'], result['count'] = _series_volume_and_count(metadata_entries)
                result['number'] = _series_number(metadata_entries)
                result['localized_series'] = meta.get('comic-book-butler:localizedseries', '')
                result['format'] = meta.get('comic-book-butler:format', '') or meta.get('format', '')
                for raw_date in dates:
                    result['date'] = _metadata_publication_date([('date', raw_date)])
                    if result['date']:
                        break
                return result

            if file_format not in ('cbz', 'zip'):
                return result
            xml_name = next((name for name in archive.namelist()
                             if name.replace('\\', '/').rsplit('/', 1)[-1].casefold() == 'comicinfo.xml'), None)
            if not xml_name or archive.getinfo(xml_name).file_size > 2_000_000:
                entries = [('filename', Path(path).stem)]
                result['volume'], result['count'] = _series_volume_and_count(entries)
                result['number'] = _series_number(entries)
                if re.search(r'(?i)(?:\(|\[|\s)(?:완결|complete|completed|finished|final)(?:\)|\]|\s|$)', Path(path).stem):
                    result['publication_status'] = '2'
                    result['count'] = result['count'] or result['volume']
                return result
            root = ET.fromstring(archive.read(xml_name))
        summary = next((element for element in root.iter()
                        if element.tag.rsplit('}', 1)[-1].casefold() == 'summary'), None)
        values = {}
        for element in root.iter():
            key = element.tag.rsplit('}', 1)[-1].casefold()
            if element.text and key not in values:
                values[key] = element.text.strip()

        def positive_number(value):
            try:
                number = float(value)
                return int(number) if number > 0 and number.is_integer() else None
            except (TypeError, ValueError, OverflowError):
                return None

        result.update({
            'writer': values.get('writer', ''),
            'artist': values.get('artist') or values.get('penciller') or values.get('coverartist') or result['artist'],
            'translator': values.get('translator', ''),
            'isbn': next((value for value in (values.get('gtin', ''), values.get('isbn', ''))
                          if value and not _metadata_is_placeholder_isbn(value)), ''),
            'format': values.get('format', ''),
            'count': positive_number(values.get('count')),
            'volume': positive_number(values.get('volume')),
            'number': positive_number(values.get('number')),
            'summary': _metadata_summary(_comicinfo_summary(summary), values.get('title', '')),
            'localized_series': values.get('localizedseries', ''),
        })
        if result['volume'] is None or result['count'] is None:
            file_volume, file_count = _series_volume_and_count([('filename', Path(path).stem)])
            result['volume'] = result['volume'] or file_volume
            result['count'] = result['count'] or file_count
        if re.search(r'(?i)(?:\(|\[|\s)(?:완결|complete|completed|finished|final)(?:\)|\]|\s|$)', Path(path).stem):
            result['publication_status'] = '2'
            result['count'] = result['count'] or result['volume']
        if values.get('year'):
            try:
                result['date'] = date(
                    int(values['year']), int(values.get('month') or 1), int(values.get('day') or 1)
                ).isoformat()
            except (ValueError, OverflowError):
                pass
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile, ET.ParseError):
        pass
    return result


class _MetadataPageParser(HTMLParser):
    """Small dependency-free HTML parser for the four manual-search sources."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.meta = {}
        self._link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        tag = tag.casefold()
        if tag == 'meta':
            key = attrs.get('property') or attrs.get('name')
            content = attrs.get('content')
            if key and content:
                self.meta[str(key).casefold()] = html_lib.unescape(str(content)).strip()
        elif tag == 'a' and attrs.get('href'):
            self._link = {'href': attrs['href'], 'text': []}

    def handle_data(self, data):
        if self._link is not None:
            self._link['text'].append(data)

    def handle_endtag(self, tag):
        if tag.casefold() == 'a' and self._link is not None:
            self.links.append({
                'href': str(self._link.get('href') or '').strip(),
                'text': re.sub(r'\s+', ' ', ' '.join(self._link.get('text') or [])).strip(),
            })
            self._link = None


def _html_text(value):
    value = html_lib.unescape(re.sub(r'<[^>]+>', ' ', str(value or '')))
    return re.sub(r'\s+', ' ', value).strip()


def _inline_json_object(source, variable):
    """Read a JSON object assigned to a small inline provider variable."""
    match = re.search(
        rf'(?:var|let|const)\s+{re.escape(variable)}\s*=\s*',
        html_lib.unescape(str(source or '')), re.I)
    if not match:
        return {}
    payload = html_lib.unescape(str(source or ''))[match.end():].lstrip()
    try:
        value, _ = json.JSONDecoder().raw_decode(payload)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _ridi_keyword_tags(value, metadata):
    """Keep Ridi's keywords without its SEO media, credit and publisher terms."""
    excluded = set(_PROVIDER_SITE_KEYWORDS) | {'라이트노벨', '라노벨'}
    for field in ('genre', 'author', 'cover_artist', 'publisher'):
        excluded.update(
            _title_key(term) for term in _metadata_keyword_list(metadata.get(field))
        )
    result = []
    for term in _metadata_keyword_list(value):
        key = _title_key(term)
        if key and key not in excluded and term not in result:
            result.append(term)
    return _join_terms(result)


def _ridi_genres(source):
    """Extract Ridi's parent and child categories as genres.

    Ridi exposes the useful category (for example ``만화 e북``) in the
    category-link list, while JSON-LD commonly contains only ``성인``.  Keep
    the same parent-first ordering used by Comic Book Butler and fall back to
    the inline ``bookDetail`` payload when the links are not rendered.
    """
    html = html_lib.unescape(str(source or ''))
    genres = []
    containers = re.findall(
        r'<ul\b[^>]*class=["\'][^"\']*\brigrid-kzglsd\b[^"\']*["\'][^>]*>(.*?)</ul>',
        html, re.I | re.S)
    for container in containers:
        links = re.findall(
            r'<a\b[^>]*class=["\'][^"\']*\brigrid-8ycyyy\b[^"\']*["\'][^>]*>(.*?)</a>',
            container, re.I | re.S)
        for value in links:
            text = _html_text(value)
            if text and text != '미정' and text not in genres:
                genres.append(text)
        if genres:
            break

    detail = _inline_json_object(html, 'bookDetail')
    if not detail:
        detail = _inline_json_object(html, 'book_detail')
    for key in ('parent_category_name', 'genre_name', 'category_name', 'category_name2', 'genre2_name'):
        value = detail.get(key)
        if isinstance(value, (list, tuple)):
            values = value
        else:
            values = re.split(r'[,|]', str(value or ''))
        for item in values:
            text = _html_text(item)
            if text and text != '미정' and text not in genres:
                genres.append(text)
    # Ridi files light novels beneath the COMIC catalogue internally, but
    # its visible breadcrumb identifies them as light novels.
    if str(detail.get('sub_genre') or '').casefold() == 'lightnovel':
        genres = ['라이트노벨'] + [name for name in genres
                              if name not in {'만화 e북', '만화 연재', '라이트노벨'}]
    adult_flag = str(detail.get('is_adult_only') or '').strip().casefold()
    age_limit = re.sub(r'\D', '', str(detail.get('age_limit') or ''))
    if adult_flag in {'true', '1', 'yes', 'y'} or age_limit == '19':
        # Ridi stores the adult restriction separately from its catalogue
        # categories. Include the explicit adult genre alongside categories so
        # a manual same-work overwrite does not discard an existing marker.
        if not any(name.casefold() == '성인' for name in genres):
            genres.insert(0, '성인')
    return genres


def _json_ld_metadata(source):
    result = {}
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        source or '', re.I | re.S)
    for raw in scripts:
        try:
            value = json.loads(html_lib.unescape(raw.strip()))
        except (TypeError, ValueError):
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get('@graph'), list):
                values.extend(item['@graph'])
            raw_kind = item.get('@type') or ''
            kinds = {str(kind).casefold() for kind in (raw_kind if isinstance(raw_kind, list) else [raw_kind])}
            if not kinds.intersection({'book', 'product', 'creativework', 'comicstory'}):
                continue
            author = item.get('author')
            publisher = item.get('publisher')
            image = item.get('image')
            if isinstance(author, list):
                author = ', '.join(str(x.get('name') if isinstance(x, dict) else x) for x in author)
            elif isinstance(author, dict):
                author = author.get('name')
            if isinstance(publisher, dict):
                publisher = publisher.get('name')
            if isinstance(image, list):
                image = image[0] if image else ''
            if isinstance(image, dict):
                image = image.get('contentUrl') or image.get('url') or ''
            result.update({
                'title': item.get('name') or '',
                'author': author or '', 'publisher': publisher or '',
                'summary': item.get('description') or '', 'cover': image or '',
                'isbn': item.get('isbn') or '',
                'uci': _metadata_uci_from_jsonld(item.get('identifier')),
                'release_date': item.get('datePublished') or '',
                'genre': item.get('genre') or '', 'link': item.get('url') or '',
            })
            if result.get('title'):
                return _metadata_clean(result)
    return {}


def _next_data_books(source):
    """Read the small result objects exposed by Ridi's __NEXT_DATA__ payload."""
    scripts = re.findall(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', source or '', re.I | re.S)
    found = []
    for raw in scripts:
        try:
            value = json.loads(html_lib.unescape(raw.strip()))
        except (TypeError, ValueError):
            continue

        def walk(item):
            if isinstance(item, dict):
                for key, child in item.items():
                    if str(key).casefold() in ('books', 'initialbooks') and isinstance(child, list):
                        found.extend(value for value in child if isinstance(value, dict))
                    walk(child)
            elif isinstance(item, list):
                for child in item:
                    walk(child)
        walk(value)
    return found


def _next_data_detail_metadata(source, book_id=''):
    """Read the full Ridi introduction instead of its truncated meta preview."""
    scripts = re.findall(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', source or '', re.I | re.S)
    introductions = []
    descriptions = []
    keywords = []
    covers = []
    ucis = []
    restricted = False
    target_id = str(book_id or '').strip()
    for raw in scripts:
        try:
            value = json.loads(html_lib.unescape(raw.strip()))
        except (TypeError, ValueError):
            continue

        restricted = restricted or bool(value.get('props', {}).get('pageProps', {}).get('adultBridge'))

        def walk(item):
            if isinstance(item, dict):
                identity = str(item.get('id') or item.get('bookId') or item.get('book_id') or '').strip()
                product_fields = {'title', 'introductionHtml', 'introduction_html',
                                  'bookDetailPageCover', 'description', 'authors', 'uci'}
                if (target_id and identity.isdecimal() and identity != target_id
                        and product_fields.intersection(item)):
                    return
                for key, child in item.items():
                    normalized = str(key).casefold().replace('_', '')
                    if key == 'cell__BookDetailHomeHeader' and isinstance(child, dict):
                        header_id = str((child.get('information') or {}).get('bookId') or '')
                        if target_id and header_id == target_id:
                            cover = ((child.get('thumbnail') or {}).get('cover') or {})
                            image = cover.get('xxlarge') or cover.get('large') or cover.get('small')
                            if image:
                                covers.insert(0, str(image).strip())
                    if normalized == 'ecn' and isinstance(child, str):
                        # Ridi uses ECN as the field name for its G720 UCI identifier.
                        if re.fullmatch(r'G720:[A-Za-z0-9+._:/-]+', child.strip()):
                            ucis.append(child.strip())
                    if normalized == 'introductionhtml' and isinstance(child, str) and child.strip():
                        introductions.append(child.strip())
                    elif normalized == 'description' and isinstance(child, str) and child.strip():
                        descriptions.append(child.strip())
                    elif normalized in ('keywords', 'keyword'):
                        if isinstance(child, (list, tuple)):
                            keywords.extend(str(value).strip() for value in child if str(value).strip())
                        elif isinstance(child, str) and child.strip():
                            keywords.append(child.strip())
                    elif normalized in {'uci', 'ucid', 'ucicode', 'ucino', 'ucinumber',
                                        'unifiedcontentidentifier'}:
                        identifier = _metadata_uci_value(child)
                        if identifier:
                            ucis.append(identifier)
                    elif (
                        normalized == 'bookdetailpagecover' and isinstance(child, dict)
                        and (not target_id or str(item.get('id') or '').strip() == target_id)
                    ):
                        cover = child.get('xxlarge') or child.get('large') or child.get('small')
                        if cover:
                            covers.append(str(cover).strip())
                    walk(child)
            elif isinstance(item, list):
                for child in item:
                    walk(child)

        walk(value)
    summary = max(introductions, key=len) if introductions else max(descriptions, key=len, default='')
    return {
        'summary': summary,
        '_restricted': restricted,
        'tags': _join_terms(keywords),
        'cover': next((cover for cover in covers if cover), ''),
        'uci': next(iter(ucis), ''),
    }


def _ridi_volume_cover_maps(source):
    """Extract Ridi's exact per-volume covers from a series detail page.

    Current pages expose the episode list in Next.js data. Older pages have
    server-rendered series rows, so retain that parser as a fallback.
    """
    by_volume = {}
    by_title = {}
    next_data = re.search(
        r'<script\b[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        str(source or ''), re.I | re.S)
    if next_data:
        try:
            page = json.loads(html_lib.unescape(next_data.group(1)))
            cells = (page['props']['pageProps']['sectionProps']['gridQuery']
                    ['riGrid']['grid']['cells'])
            for cell in cells:
                episode_list = cell.get('cell__BookDetailHomeEpisodeBookList') or {}
                for book in episode_list.get('books') or ():
                    title = str(book.get('title') or '').strip()
                    cover_data = book.get('cover') or {}
                    cover = str(next((cover_data.get(size) for size in ('xxlarge', 'large', 'small') if cover_data.get(size)), '') if isinstance(cover_data, dict) else cover_data).strip()
                    volume = _volume_key(_volume_number(title))
                    cover_host = (urlparse(cover).hostname or '').casefold()
                    if (not volume or not cover or urlparse(cover).scheme != 'https'
                            or cover_host != 'img.ridicdn.net'):
                        continue
                    by_volume[volume] = cover
                    by_title[_title_key(title)] = cover
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    legacy = re.search(r'(?:var|let|const)\s+seriesBookListJson\s*=', str(source or ''))
    if legacy:
        try:
            books, _ = json.JSONDecoder().raw_decode(str(source)[legacy.end():].lstrip())
        except (ValueError, TypeError):
            books = []
        for book in books[:1000] if isinstance(books, list) else ():
            if not isinstance(book, dict) or book.get('is_trial'):
                continue
            title = str(book.get('title') or '')
            product_id = str(book.get('id') or '')
            volume = _volume_key(book.get('volume'))
            if (not product_id.isdecimal() or not volume
                    or re.search(r'\d+\s*화|체험판', title)):
                continue
            # Each listed product has its own stable Ridi CDN cover URL.
            cover = f'https://img.ridicdn.net/cover/{product_id}/xxlarge#1'
            by_volume.setdefault(volume, cover)
            by_title.setdefault(_title_key(title), cover)
    starts = list(re.finditer(
        r'<li\b(?=[^>]*\bclass=["\'][^"\']*\bjs_series_book_list\b[^"\']*["\'])[^>]*>',
        str(source or ''), re.I | re.S))
    for index, match in enumerate(starts):
        opening = match.group(0)
        block_end = starts[index + 1].start() if index + 1 < len(starts) else len(source or '')
        block = str(source or '')[match.start():block_end]
        volume_match = re.search(r'\bdata-volume=["\']([^"\']+)', opening, re.I)
        title_match = re.search(
            r'<div\b[^>]*class=["\'][^"\']*\bjs_book_title\b[^"\']*["\'][^>]*>(.*?)</div>',
            block, re.I | re.S)
        image_match = re.search(
            r'<img\b[^>]*(?:data-original-cover|data-fallback|data-src)=["\'](https?://[^"\']+)["\']',
            block, re.I | re.S)
        if not image_match:
            continue
        cover = html_lib.unescape(image_match.group(1)).strip()
        volume = _volume_key(volume_match.group(1)) if volume_match else ''
        if volume and cover:
            by_volume[volume] = cover
        title = _html_text(title_match.group(1)) if title_match else ''
        title_key = _title_key(title)
        if title_key and cover:
            by_title[title_key] = cover
    return by_volume, by_title


def _ridi_role_metadata(source):
    """Read Ridi's separate story-writer, illustrator, and translator credits.

    JSON-LD exposes both people as one ``author`` string, but the page's
    ``bookDetail`` object keeps the role-specific maps.  Prefer those maps so
    the core's ``author`` and ``cover_artist`` columns stay separate.
    """
    detail = _inline_json_object(source, 'bookDetail')
    authors = detail.get('authors') if isinstance(detail, dict) else {}
    if not isinstance(authors, dict):
        authors = {}

    def names(value):
        if isinstance(value, dict):
            value = list(value.values())
        elif not isinstance(value, (list, tuple)):
            value = [value]
        return _join_terms(value)

    result = {}
    writer = names(
        authors.get('story_writer') or authors.get('original_author')
        or authors.get('originalAuthor') or authors.get('original_writer')
        or authors.get('writer'))
    # Ridi separates the comic artist from an ``original_illustrator`` credit
    # (displayed as 원화). Both are visual contributors and must survive role
    # splitting so legacy flattened author holds can be matched exactly.
    artist = _join_terms([
        names(authors.get(field))
        for field in ('illustrator', 'original_illustrator', 'artist', 'penciller')
        if authors.get(field)
    ])
    translator = names(
        authors.get('translator') or authors.get('translators')
        or authors.get('translation') or authors.get('translation_author'))
    generic = names(authors.get('author'))
    if generic and not writer:
        writer = generic
    # Some Ridi manga detail records put a creator only in story_writer even
    # when the page explicitly labels that same person "글, 그림". Preserve
    # both roles from this higher-priority source so a later provider's Latin
    # spelling does not fill cover_artist with a duplicate credit.
    if not artist and re.search(r'글\s*,\s*그림', _html_text(source), re.I):
        artist = writer or generic
    if writer:
        result['author'] = writer
    if artist:
        result['cover_artist'] = artist
    if not translator:
        for label in ('번역', '번역가', '옮긴이', '역'):
            match = re.search(
                rf'<li\b[^>]*>\s*<span\b[^>]*>\s*{label}\s*</span>(.*?)</li>',
                str(source or ''), re.I | re.S)
            if not match:
                continue
            names_in_links = [
                _html_text(value) for value in re.findall(
                    r'<a\b[^>]*>(.*?)</a>', match.group(1), re.I | re.S)
            ]
            names_in_links = [value for value in names_in_links if value]
            translator = _join_terms(names_in_links or [_html_text(match.group(1))])
            if translator:
                break
    if translator:
        result['translator'] = translator
    return result


def _merge_ridi_role_metadata(fetched, candidate):
    """Merge candidate fields without letting generic credits erase Ridi roles."""
    fetched = dict(fetched or {})
    role_fields = ('author', 'cover_artist', 'translator')
    role_credits = {field: fetched.get(field) for field in role_fields if fetched.get(field)}
    fetched.update(candidate or {})
    # Search result JSON-LD can flatten writer and illustrator into one author
    # string. The fetched detail page has the explicit role rows, so keep those
    # values when combining the candidate's remaining fields.
    fetched.update(role_credits)
    return fetched


def _ridi_volume_release_dates(source):
    """Read dated volume entries from Ridi's series list, excluding episodes."""
    match = re.search(r'(?:var|let|const)\s+seriesBookListJson\s*=',
                      str(source or ''))
    if not match:
        return {}
    try:
        books, _ = json.JSONDecoder().raw_decode(str(source)[match.end():].lstrip())
    except (TypeError, ValueError):
        return {}
    if not isinstance(books, list):
        return {}
    dates = {}
    for book in books[:1000]:
        if not isinstance(book, dict) or not re.search(r'\d+\s*권',
                                                      str(book.get('title') or '')):
            continue
        volume = _volume_key(book.get('volume'))
        raw_date = str(book.get('open_date') or book.get('reg_date') or '')
        value = _metadata_date(raw_date[:10].replace('.', '-'))
        if not value and re.match(r'^\d{8}', raw_date):
            value = _metadata_date(f'{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}')
        if volume and value:
            dates[volume] = value
    return dates


def _ridi_publication_metadata(source):
    detail = _inline_json_object(source, 'bookDetail')
    result = {}
    age = str(detail.get('age_limit', ''))
    if detail.get('is_adult_only') is True or age in ('18', '19'):
        result['books_lv'] = 'm'
    elif age == '15':
        result['books_lv'] = 'ma15+'
    elif age == '0':
        result['books_lv'] = 'everyone'
    complete = str(detail.get('is_series_complete', ''))
    is_series = str(detail.get('is_series', '')) == '1' or bool(detail.get('series_id'))
    is_standalone = (str(detail.get('is_series', '')) == '0'
                     and not detail.get('series_id')
                     and str(detail.get('volume', '') or '0') == '0')
    if is_standalone:
        result['is_standalone'] = True
    if is_series and complete in ('0', '1'):
        result['publication_status'] = '2' if complete == '1' else '0'
    raw_date = str(detail.get('pub_date') or '')
    published = _metadata_date(f'{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}') if re.fullmatch(r'\d{8}', raw_date) else _metadata_date(raw_date)
    if published:
        result['release_date'] = published
        if str(detail.get('volume')) == '1':
            result['publication_start_date'] = published
    volume_dates = _ridi_volume_release_dates(source)
    if volume_dates:
        result['release_dates_by_volume'] = volume_dates
        first = min(volume_dates, key=lambda value: float(value))
        last = max(volume_dates, key=lambda value: float(value))
        result['publication_start_date'] = volume_dates[first]
        if complete == '1':
            result['publication_end_date'] = volume_dates[last]
    return result


def _local_standalone_marker(file_path):
    """Only an explicit single-work filename marker is affirmative evidence."""
    stem = Path(str(file_path or '').replace('\\', '/')).stem
    return bool(re.search(r'(?:^|[\s(\[【])단편(?:$|[\s)\]】])', stem))


def _standalone_series(rows, metadata):
    if len(rows) != 1:
        return False
    row = rows[0]
    text = ' '.join(str(row.get(key) or '') for key in ('title', 'file_path'))
    if _row_explicit_volume_key(row) or re.search(r'(?<!\d)\d+\s*화(?:\D|$)', text):
        return False
    return (metadata.get('is_standalone') is True
            or _local_standalone_marker(row.get('file_path')))


def _naver_role_metadata(source):
    """Read Naver Series' separate 글/그림 credit rows."""
    result = {}
    for label, field in (('글', 'author'), ('그림', 'cover_artist'), ('출판사', 'publisher')):
        match = re.search(
            rf'<li\b[^>]*>\s*<span\b[^>]*>\s*{label}\s*</span>(.*?)</li>',
            str(source or ''), re.I | re.S)
        if not match:
            continue
        names = [
            _html_text(value) for value in re.findall(
                r'<a\b[^>]*>(.*?)</a>', match.group(1), re.I | re.S)
        ]
        names = [name for name in names if name]
        if names:
            result[field] = _join_terms(names)
    # Restrict categories to this work's detail block, excluding navigation.
    detail = re.search(r'<ul\b[^>]*class=["\'][^"\']*end_info[^"\']*["\'][^>]*>(.*?)<div\b[^>]*class=["\']end_dsc', str(source or ''), re.I | re.S)
    if detail:
        genres = re.findall(r'<a\b[^>]*href=["\'][^"\']*genreCode=[^"\']*["\'][^>]*>(.*?)</a>', detail.group(1), re.I | re.S)
        if genres:
            result['genre'] = _join_terms([_html_text(value) for value in genres])
        text = _html_text(detail.group(1))
        for label, value in [('완결', '2'), ('휴재', '1'), ('연재중', '0')]:
            if label in text:
                result['publication_status'] = value
                break
        if '전체 이용가' in text:
            result['books_lv'] = 'everyone'
        else:
            age = re.search(r'(15|18|19)\s*세', text)
            if age:
                result['books_lv'] = {'15': 'ma15+', '18': 'r18', '19': 'adult only'}[age.group(1)]
    synopsis = re.findall(r'<div\b[^>]*class=["\']_synopsis["\'][^>]*>(.*?)</div>', str(source or ''), re.I | re.S)
    if synopsis:
        text = re.sub(r'<span\b[^>]*class=["\']al_r["\'][^>]*>.*?</span>', '', synopsis[-1], flags=re.I | re.S)
        result['summary'] = _html_text(text)
    return result


def _naver_search_cover(source, href):
    """Extract the thumbnail attached to one Naver Series search result.

    Naver leaves the search page's ``og:image`` empty.  The result thumbnail
    is rendered inside the detail link instead, so use the product number to
    keep each candidate's cover paired with its own link.
    """
    product = re.search(r'[?&]productNo=(\d+)', str(href or ''), re.I)
    if not product:
        return ''
    for href_value, body in re.findall(
            r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
            str(source or ''), re.I | re.S):
        if dict(parse_qsl(urlparse(html_lib.unescape(href_value)).query)).get('productNo') != product.group(1):
            continue
        for image in re.findall(r'<img\b[^>]*>', body, re.I):
            attrs = dict((key.casefold(), html_lib.unescape(value)) for key, value in
                         re.findall(r'([\w-]+)=["\']([^"\']*)["\']', image))
            for key in ('data-src', 'data-original', 'src'):
                value = attrs.get(key, '').strip()
                if value and not re.search(r'(?:noimg|blank|transparent)', value, re.I):
                    url = urljoin('https://series.naver.com', value)
                    if urlparse(url).scheme in ('http', 'https'):
                        return _metadata_cover_url(url)
    return ''


def _kyobo_search_cover(source, href):
    """Find the image belonging to one Kyobo search result, not page og:image."""
    product = re.search(r'/detail/([A-Za-z0-9]+)', str(href or ''), re.I)
    if not product:
        return ''
    product_id = re.escape(product.group(1))
    for match in re.finditer(
            rf'<a\b(?=[^>]*href=["\'][^"\']*/detail/{product_id}(?:[?"\']))'
            r'[^>]*>(.*?)</a>', str(source or ''), re.I | re.S):
        image = re.search(r'<img\b[^>]*>', match.group(1), re.I | re.S)
        if not image:
            continue
        attrs = dict((name.casefold(), html_lib.unescape(value)) for name, value in
                     re.findall(r'([\w-]+)=["\']([^"\']*)["\']', image.group(0)))
        for key in ('data-src', 'data-original', 'src'):
            value = str(attrs.get(key) or '').strip()
            if value and not re.search(r'(?:noimg|blank|transparent)', value, re.I):
                image_url = urljoin('https://search.kyobobook.co.kr', value)
                if urlparse(image_url).scheme in ('http', 'https'):
                    return image_url
        # Kyobo's image loader fills src in the browser from this ISBN field.
        isbn = str(attrs.get('data-kbbfn-bid') or '').strip()
        if re.fullmatch(r'\d{10}|\d{13}', isbn):
            return f'https://contents.kyobobook.co.kr/sih/fit-in/300x0/pdt/{isbn}.jpg'
    return ''


def _ridi_search_cover(item, book, series, book_id):
    """Use the result's cover, then Ridi's product-specific cover endpoint."""
    for payload in (series, book, item):
        for key in ('bookDetailPageCover', 'cover', 'cover_url', 'coverUrl', 'image', 'thumbnail'):
            value = payload.get(key) if isinstance(payload, dict) else ''
            if isinstance(value, dict):
                value = next((value.get(size) for size in ('xxlarge', 'large', 'small')
                              if value.get(size)), '')
            if isinstance(value, str) and value.strip():
                url = urljoin('https://ridibooks.com', value.strip())
                if urlparse(url).scheme in ('http', 'https'):
                    return url
    if re.fullmatch(r'\d+', str(book_id or '')):
        return f'https://img.ridicdn.net/cover/{book_id}/xxlarge#1'
    return ''


def _naver_variant_label(content_kind, title='', href=''):
    """Describe the Naver result's catalogue type beside its source."""
    kind = str(content_kind or '').strip().casefold()
    text = f'{title} {href}'
    if re.search(r'\[\s*단행본\s*\]|단행본', text, re.I):
        return '만화 e북'
    if re.search(r'총\s*\d+\s*화|연재|comic/detail', text, re.I):
        return '만화 연재'
    if kind == 'novel':
        return '라이트노벨'
    if kind == 'book':
        return '도서'
    if kind == 'manhwa':
        return '웹툰'
    return '만화 e북'


def _naver_catalogue_metadata(title):
    """Read completion and a final count from a Naver Series result title."""
    text = _html_text(title)
    result = {}
    if '미완결' in text:
        result['publication_status'] = '0'
    elif '완결' in text:
        result['publication_status'] = '2'
    count = re.search(r'총\s*(\d+)\s*(?:화|권)', text)
    if count and result.get('publication_status') == '2':
        result['total_chapters'] = int(count.group(1))
    return result


def _source_result_filter(source, href):
    href = str(href or '').strip()
    if source == 'ridi':
        return '/books/' in href
    if source == 'naver':
        return bool(re.search(r'series\.naver\.com/(?:comic|novel|ebook)/detail\.series\?[^#]*productNo=\d+', href))
    if source == 'kyobo':
        return ('product.kyobobook.co.kr/detail/' in href or
                'ebook-product.kyobobook.co.kr/' in href)
    return False


def _source_url_allowed(url, source):
    host = urlparse(str(url or '')).hostname or ''
    host = host.casefold().removeprefix('www.')
    allowed = {
        'ridi': {'ridibooks.com'}, 'naver': {'series.naver.com', 'naver.com'},
        'kyobo': {'kyobobook.co.kr'},
    }.get(source, set())
    return any(host == domain or host.endswith('.' + domain) for domain in allowed)


def _source_link(value, source):
    for link in re.split(r'[,;|\n]', str(value or '')):
        link = html_lib.unescape(link).strip()
        if link and _source_url_allowed(link, source):
            return link
    return ''


def _ridi_linked_volume_candidate(query, link):
    """Use a linked Ridi parent page only if its volume list names this work."""
    url = _source_link(link, 'ridi')
    if not url:
        return None
    remote = _remote_fetch_metadata(url, 'ridi')
    query_key = _title_key(query)
    matched_covers = {
        title: cover for title, cover in (remote.get('cover_by_title') or {}).items()
        if re.sub(r'(?<!\d)\d+(?:[.,]\d+)?(?:권|화)(?:\(완결\))?$', '', _title_key(title)) == query_key
    }
    if not matched_covers or not remote.get('author'):
        return None
    # The parent page's description, ISBN, status and volume numbers belong
    # to the parent work. Reuse only shared credits and this work's cover.
    metadata = {key: remote[key] for key in
                ('author', 'cover_artist', 'publisher', 'genre', 'tags', 'books_lv')
                if remote.get(key)}
    metadata.update(title=query, link=url, cover=next(iter(matched_covers.values())),
                    cover_by_title=matched_covers)
    return {'source': 'ridi', 'title': query, 'author': remote['author'],
            'url': url, 'link': url, 'metadata': metadata, '_metadata_fetched': True,
            '_match_titles': [query]}


def _metadata_book_type(content_kind, title='', file_path=''):
    """Map a library/file to the Ridi search category used by the crawlers."""
    kind = _metadata_content_kind(content_kind)
    if kind in ('', 'unspecified'):
        extension = Path(str(file_path or '').replace('\\', '/')).suffix.casefold()
        # Older cores may return ``unspecified`` while the library actually
        # contains text ebooks.  Use the file format as a search hint so a
        # manual Ridi search is not incorrectly sent to the comic catalogue.
        if extension in {'.epub', '.epub3', '.mobi', '.azw', '.azw3', '.fb2', '.txt', '.rtf'}:
            return 'novel'
    title_text = str(title or '').strip()
    file_name = os.path.basename(str(file_path or '').replace('\\', '/')).strip()
    text = f'{title_text} {file_name}'.strip()
    episode_file = bool(re.search(r'(?<!\d)\d+(?:[.,]\d+)?\s*화(?:\D|$)', text, re.I))
    volume_file = bool(re.search(r'(?<!\d)\d+(?:[.,]\d+)?\s*권(?:\D|$)', text, re.I))
    if kind == 'manhwa' or re.search(r'(?:^|[\s(\[【])웹툰(?:$|[\s)\]】])', text, re.I):
        if episode_file or '연재' in text:
            return 'series'
        if volume_file or '단행본' in text:
            return 'single'
        return 'webtoon'
    if kind == 'novel':
        return 'novel'
    if kind == 'manga':
        # Ridi distinguishes 만화 e북 and 만화 연재.  The scanner's title may
        # not retain the filename marker, so keep the filename in the decision
        # and treat any explicit ``연재`` marker as the serialized search.
        return 'series' if episode_file or '연재' in text else 'single'
    if kind == 'book':
        return 'book'
    return ''


def _ridi_variant_label(title='', book=None, item=None, book_type=''):
    """Return the Ridi media category shown next to a search candidate.

    Ridi's search payload does not expose one stable category key across all
    result versions.  The selected search tab is authoritative when it is
    known, while the small category/type fields are used as a fallback for
    older payloads.
    """
    kind = str(book_type or '').strip().casefold()
    by_type = {
        'webtoon': '웹툰',
        'series': '만화 연재',
        'single': '만화 e북',
        'book': '도서',
    }
    if kind in by_type:
        return by_type[kind]

    values = [title]
    for payload in (book, item):
        if not isinstance(payload, dict):
            continue
        for key in (
            'category', 'category_name', 'categoryName', 'type', 'book_type',
            'bookType', 'series_type', 'seriesType', 'publication_type',
            'publicationType', 'kind', 'tab', 'tab_name', 'tabName',
        ):
            value = payload.get(key)
            if isinstance(value, dict):
                value = value.get('name') or value.get('label') or value.get('title')
            if isinstance(value, (list, tuple)):
                value = ' '.join(str(part) for part in value)
            if value:
                values.append(str(value))
        categories = payload.get('categories')
        if isinstance(categories, list):
            values.extend(
                str(category.get('name') if isinstance(category, dict) else category)
                for category in categories if category
            )
    text = ' '.join(values).casefold()
    if kind == 'novel':
        if '라이트노벨' in text or '라노벨' in text:
            return '라이트노벨'
        if '웹소설' in text:
            return '웹소설'
        if 'e북' in text or '전자책' in text or '단행본' in text:
            return '소설 e북'
        return '소설'
    if '웹툰' in text:
        return '웹툰'
    if '웹소설' in text:
        return '웹소설'
    if '라이트노벨' in text or '라노벨' in text:
        return '라이트노벨'
    if '연재' in text:
        return '만화 연재'
    if 'e북' in text or '전자책' in text or '단행본' in text:
        return '만화 e북'
    if '소설' in text:
        return '소설'
    if kind == 'novel':
        return '소설'
    return ''


def _ridi_book_type_allowed(book_type, title='', book=None, item=None):
    """Keep novel searches from surfacing a comic edition from mixed pages."""
    if _metadata_book_type_value(book_type) != 'novel':
        return True
    values = [title]
    category_values = []
    for payload in (book, item):
        if not isinstance(payload, dict):
            continue
        categories = payload.get('categories')
        if isinstance(categories, list):
            category_values.extend(
                str(category.get('name') if isinstance(category, dict) else category)
                for category in categories if category
            )
        for key in ('category', 'category_name', 'categoryName', 'type', 'book_type',
                    'bookType', 'series_type', 'seriesType', 'publication_type',
                    'publicationType', 'kind', 'tab', 'tab_name', 'tabName'):
            value = payload.get(key)
            if isinstance(value, dict):
                value = value.get('name') or value.get('label') or value.get('title')
            if isinstance(value, (list, tuple)):
                value = ' '.join(str(part) for part in value)
            if value:
                values.append(str(value))
    text = ' '.join(values + category_values).casefold()
    # Ridi files Korean fantasy, romance and martial-arts e-books under the
    # WEBNOVEL catalogue, but their category names need not contain "소설".
    novel_category = r'웹소설|라이트노벨|라노벨|소설|(?:판타지|로맨스|로판|무협|BL)\s*e북'
    has_novel = bool(re.search(novel_category, text, re.I))
    has_comic = bool(re.search(r'만화|웹툰', text))
    if category_values:
        # Ridi's mixed search response can include a comic edition even on
        # the WEBNOVEL page. Keep comics out while admitting fantasy e-books.
        category_text = ' '.join(category_values).casefold()
        return bool(re.search(novel_category, category_text, re.I)) and not bool(
            re.search(r'만화|웹툰', category_text))
    return not has_comic or has_novel


def _metadata_display_title(query, title):
    """Use the searched spelling for a title that differs only by spacing."""
    query_text = _metadata_title(query)
    title_text = _metadata_title(title)
    if (query_text and title_text and _metadata_match_key(query_text) == _metadata_match_key(title_text)
            and _title_key(query_text) == _title_key(title_text)
            and not re.search(r'\d|총|완결|미완결|단행본', title_text, re.IGNORECASE)):
        return query_text
    return title_text


def _remote_source_url(source, query, content_kind, book_type='',
                       all_categories=False):
    encoded = quote_plus(str(query or '').strip())
    if source == 'ridi':
        kind = _metadata_content_kind(content_kind)
        ridi_type = _metadata_book_type_value(book_type)
        if all_categories and not ridi_type:
            # The core's generic manual-search endpoint does not pass the
            # selected book's library content kind.  Search all Ridi tabs in
            # that case so a novel is not incorrectly forced into COMIC.
            return f'https://ridibooks.com/search?q={encoded}&tab=ALL&page=1'
        if ridi_type == 'webtoon' or kind == 'manhwa':
            return f'https://ridibooks.com/search?q={encoded}&adult_exclude=n&tab=WEBTOON&page=1'
        if ridi_type == 'novel' or kind == 'novel':
            # Ridi's current search page has no populated NOVEL parent tab.
            # Web novels, light novels, and general novel e-books are exposed
            # through WEBNOVEL, LIGHT_NOVEL, and BOOK/NOVEL respectively.
            tab = 'WEBNOVEL'
            return f'https://ridibooks.com/search?q={encoded}&tab={tab}&page=1'
        if ridi_type == 'book' or kind == 'book':
            return f'https://ridibooks.com/search?q={encoded}&tab=BOOK&page=1'
        tab = 'COMIC'
        child_tab = 'SERIAL' if ridi_type == 'series' else 'EBOOK' if ridi_type == 'single' else ''
        suffix = f'&child_tab={child_tab}' if child_tab else ''
        return f'https://ridibooks.com/search?q={encoded}&tab={tab}&page=1{suffix}'
    if source == 'naver':
        query_type = {'novel': 'novel', 'book': 'ebook', 'manhwa': 'comic'}.get(str(content_kind or '').casefold(), 'comic')
        return f'https://series.naver.com/search/search.series?t={query_type}&q={encoded}'
    if source == 'kyobo':
        return f'https://search.kyobobook.co.kr/search?keyword={encoded}&gbCode=EBK&target=all'
    return ''


def _remote_source_urls(source, query, content_kind, book_type='',
                        all_categories=False):
    """Return the provider pages needed for one metadata search.

    Ridi splits the novel catalogue across three tabs. Query all of them for
    a novel library so a web novel is not hidden by a light-novel-only or
    invalid aggregate tab.
    """
    primary = _remote_source_url(
        source, query, content_kind, book_type,
        all_categories=all_categories)
    if source != 'ridi':
        return [primary] if primary else []
    kind = _metadata_content_kind(content_kind)
    ridi_type = _metadata_book_type_value(book_type)
    if ridi_type != 'novel' and kind != 'novel':
        return [primary] if primary else []
    encoded = quote_plus(str(query or '').strip())
    return [
        primary,
        f'https://ridibooks.com/search?q={encoded}&tab=LIGHT_NOVEL&page=1',
        f'https://ridibooks.com/search?q={encoded}&tab=BOOK&child_tab=NOVEL&page=1',
    ]


def _remote_search_page(source, query, content_kind, book_type='', limit=8,
                        allow_partial=False, url_override=''):
    url = url_override or _remote_source_url(source, query, content_kind, book_type)
    if not url:
        return []
    try:
        import requests
        from . import ridi_http
        fetch = ridi_http.get if source == 'ridi' else requests.get
        response = fetch(url, headers={
            'User-Agent': 'Mozilla/5.0 RabbitPlugins/1.0',
            'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.6',
        }, timeout=12)
        response.raise_for_status()
        parser = _MetadataPageParser()
        parser.feed(response.text)
    except Exception as error:
        # A provider timeout, DNS failure, or proxy HTML response used to look
        # exactly like a valid search with no matches.  Keep the UI resilient,
        # but leave a useful reason in the server log so a NAS deployment can
        # distinguish network access from title matching problems.
        collection_history.fetch_failed.set(True)
        print(f'[RabbitPlugins-Metadata] {source} 검색 실패 query={query!r} '
              f'url={url!r}: {type(error).__name__}: {error}')
        return []
    result = []
    seen = set()
    if source == 'ridi':
        next_data_items = _next_data_books(response.text)
        for item in next_data_items:
            book_id = item.get('id') or item.get('book_id') or item.get('bookId')
            if not book_id:
                continue
            href = f'https://ridibooks.com/books/{book_id}'
            if href in seen:
                continue
            book = item.get('book') if isinstance(item.get('book'), dict) else {}
            series = book.get('series') if isinstance(book.get('series'), dict) else {}
            title_value = series.get('title') or book.get('title') or item.get('title') or item.get('name') or ''
            if isinstance(title_value, dict):
                title_value = title_value.get('main') or title_value.get('title') or title_value.get('name') or ''
            title = _ridi_search_title(title_value)
            # NextData sometimes contains a book description or a related
            # product in the same ``books`` array.  Automatic collection only
            # accepts exact titles; manual searches may use a shortened title.
            if (len(title) < 2 or _metadata_variant_excluded(title)
                    or not _ridi_book_type_allowed(book_type, title, book, item)
                    or not _metadata_title_matches(query, title,
                                                    allow_partial=allow_partial)):
                continue
            title = _metadata_display_title(query, title)
            authors = book.get('authors') or item.get('author') or item.get('authors') or item.get('writer')
            if isinstance(authors, list):
                authors = [author.get('name') if isinstance(author, dict) else author for author in authors]
            publication = book.get('publicationInfo') if isinstance(book.get('publicationInfo'), dict) else {}
            categories = book.get('categories') if isinstance(book.get('categories'), list) else []
            category_names = [
                str(category.get('name') if isinstance(category, dict) else category)
                for category in categories if category
            ]
            category_genres = _join_terms(
                (['웹소설'] if any('웹소설' in name for name in category_names) else [])
                + category_names)
            seen.add(href)
            result.append({
                'id': f'ridi:{book_id}', 'title': title[:500], 'url': href, 'link': href,
                'source': 'ridi', 'source_label': METADATA_SOURCE_LABELS['ridi'],
                'variant_label': _ridi_variant_label(title, book, item, book_type),
                'author': _join_terms(authors),
                'publisher': str(publication.get('name') or item.get('publisher') or '').strip(),
                'genre': category_genres,
                'cover': _ridi_search_cover(item, book, series, book_id),
            })
            if len(result) >= limit:
                return result
        # The current Ridi page always includes structured Next.js results.
        # Do not fall through to navigation links, whose labels can describe
        # a neighboring edition and reintroduce a comic as a novel result.
        if next_data_items:
            return result
    for link in parser.links:
        href = urljoin(url, link.get('href') or '')
        if not _source_result_filter(source, href) or href in seen:
            continue
        if source == 'ridi':
            book_id_match = re.search(r'/books/(\d+)', href)
            if book_id_match:
                href = f'https://ridibooks.com/books/{book_id_match.group(1)}'
                if href in seen:
                    continue
        title = _ridi_search_title(_html_text(link.get('text') or '')) if source == 'ridi' else _metadata_title(_html_text(link.get('text') or ''))
        if len(title) < 2 or title.casefold() in {'검색', '상세보기', '더보기'} or _metadata_variant_excluded(title):
            continue
        # Keep results tied to the title.  Partial matching is enabled only
        # for an explicit manual search, so automatic collection cannot merge
        # an unrelated work whose description happens to contain the query.
        if not _metadata_title_matches(query, title, allow_partial=allow_partial):
            continue
        title = _metadata_display_title(query, title)
        seen.add(href)
        # The search page's og:image is a site-wide logo, not a product cover.
        cover = ''
        variant_label = _ridi_variant_label(title, book_type=book_type) if source == 'ridi' else ''
        if source == 'naver':
            cover = _naver_search_cover(response.text, href)
            variant_label = _naver_variant_label(content_kind, title, href)
        elif source == 'kyobo':
            cover = _kyobo_search_cover(response.text, href)
        if not cover:
            detail_cover = _remote_fetch_metadata(href, source).get('cover', '')
            if not (source == 'kyobo' and '/resources/fo/images/common/' in detail_cover):
                cover = detail_cover
        candidate = {
            'id': f'{source}:{hashlib.sha1(href.encode()).hexdigest()[:12]}',
            'title': title[:500], 'url': href, 'link': href,
            'source': source, 'source_label': METADATA_SOURCE_LABELS[source],
            'variant_label': variant_label,
            'publisher': '네이버시리즈' if source == 'naver' else '',
            'cover': cover,
        }
        if not _metadata_source_variant_allowed(candidate, content_kind, book_type):
            continue
        result.append(candidate)
        if len(result) >= limit:
            break
    return result


def _remote_search(source, query, content_kind, book_type='', limit=8,
                   allow_partial=False, all_categories=False):
    """Search one provider, combining Ridi's split novel catalogues."""
    results = []
    seen = set()
    for url in _remote_source_urls(
            source, query, content_kind, book_type,
            all_categories=all_categories):
        remaining = max(0, int(limit or 0) - len(results))
        if remaining <= 0:
            break
        page_results = _remote_search_page(
            source, query, content_kind, book_type,
            limit=remaining, allow_partial=allow_partial,
            url_override=url)
        for candidate in page_results:
            key = str(candidate.get('url') or candidate.get('id') or '').casefold()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            results.append(candidate)
            if len(results) >= limit:
                break
    return results[:limit]


def _yes24_credits(value):
    """Separate YES24's display suffixes from writer and illustrator names."""
    writers = []
    artists = []
    credits = re.sub(r'\s+글\s*(?:[·ㆍ/]\s*)?그림\b', ' 글그림', str(value or ''))
    for part in re.split(r'[,;|/\n]+', credits):
        name = _html_text(part)
        if not name:
            continue
        combined = re.fullmatch(r'(.+?)\s+글그림', name)
        if combined:
            writers.append(combined.group(1))
            artists.append(combined.group(1))
            continue
        match = re.fullmatch(r'(.+?)\s+(저|지음|글|공저|그림|역|옮김|감수|편저|편)', name)
        if match:
            name, role = match.groups()
            if role == '그림':
                artists.append(name)
                continue
            if role in ('역', '옮김', '감수', '편저', '편'):
                continue
        writers.append(name)
    return _join_terms(writers), _join_terms(artists)


def _yes24_public_metadata(item_id):
    """Read the public introduction and product tags omitted by the Goods API."""
    if not re.fullmatch(r'\d+', str(item_id or '')):
        return {}
    url = f'https://www.yes24.com/product/goods/{item_id}'
    try:
        import requests
        response = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=8)
        response.raise_for_status()
        if urlparse(getattr(response, 'url', url)).path != f'/product/goods/{item_id}':
            return {}
    except Exception as error:
        print(f'[RabbitPlugins-Metadata] 예스24 공개 상세 조회 실패: {type(error).__name__}')
        return {}
    match = re.search(
        r'<div\b[^>]*\bid=["\']infoset_introduce["\'][^>]*>'
        r'.*?<textarea\b[^>]*\bclass=["\'][^"\']*\btxtContentText\b[^"\']*["\'][^>]*>'
        r'(.*?)</textarea>', response.text, re.I | re.S)
    intro = ''
    if match:
        intro = html_lib.unescape(match.group(1))
        intro = re.sub(r'<br\s*/?>', '\n', intro, flags=re.I)
        intro = re.sub(r'<[^>]+>', ' ', intro)
        intro = re.sub(r'[^\S\n]+', ' ', intro)
        intro = re.sub(r'\n\s*\n+', '\n', intro).strip()
    tag_area = re.search(
        r'<div\b[^>]*\bid=["\']infoset_tagList["\'][^>]*>'
        r'.*?<div\b[^>]*\bid=["\']tagArea["\'][^>]*>(.*?)</div>',
        response.text, re.I | re.S)
    tags = re.findall(r'data-hashTagNm=["\']([^"\']+)["\']',
                      tag_area.group(1), re.I) if tag_area else []
    return _metadata_clean({
        'summary': _metadata_summary(intro[:20000]),
        'tags': _join_terms([html_lib.unescape(tag) for tag in tags]),
    })


def _yes24_public_summary(item_id):
    return _yes24_public_metadata(item_id).get('summary', '')


def _yes24_candidate_item_id(candidate):
    value = str(candidate.get('id') or '')
    match = re.fullmatch(r'yes24:(\d+)', value)
    if match:
        return match.group(1)
    match = re.fullmatch(
        r'https://www\.yes24\.com/product/goods/(\d+)',
        str(candidate.get('url') or candidate.get('link') or ''))
    return match.group(1) if match else ''


def _yes24_item_kind(item):
    """Classify a product from YES24's catalogue path, not its eBook flag."""
    goods_type = str(item.get('goodsType') or '').strip().casefold()
    parts = [part.strip().casefold() for part in re.split(r'\s*[-＞>]\s*',
             str(item.get('goodsSortNm') or '')) if part.strip()]
    if goods_type not in {'ebook', '도서', '국내도서', '외국도서', '만화'} or len(parts) < 2:
        return ''
    if parts[0] not in {'ebook', '국내도서', '외국도서'}:
        return ''
    section = parts[1]
    rest = parts[2:]
    if section == '무료ebook' and rest:
        section, rest = rest[0], rest[1:]
    if any('웹툰' in part for part in parts[1:]):
        return 'manhwa'
    if section in {'만화', 'bl만화'} or (parts[0] == '외국도서' and
            any('만화' in part for part in rest)):
        return 'manga'
    if section == '만화/라이트노벨':
        if any('라이트노벨' in part for part in rest):
            return 'novel'
        return 'manga' if goods_type == '만화' else ''
    if section in YES24_NOVEL_SECTIONS or section in {'소설', '소설/시/희곡', 'bl'}:
        return 'novel'
    if section == '문학' and any('소설' in part for part in rest):
        return 'novel'
    if section == '잡지':
        return 'magazine'
    if section in {'무료ebook', '오디오북', 'ebook 리더기', 'ebook 대량/법인',
                   '대여', 'gl'}:
        return ''
    return 'book'


def _yes24_genres(item, item_kind, item_edition):
    """Use the product's catalogue path as genres, without its store label."""
    parts = [part.strip() for part in re.split(r'\s*[-＞>]\s*',
             str(item.get('goodsSortNm') or '')) if part.strip()]
    categories = [part for part in parts[1:]
                  if part.casefold() not in {'ebook', '무료ebook', '국내도서',
                                             '외국도서', '대여', '소장'}]
    if item_kind == 'novel' and (item_edition == 'series' or any(
            category.casefold() in YES24_WEB_NOVEL_SECTIONS
            for category in categories)):
        categories.insert(0, '웹소설')
    return _join_terms(categories)


def _yes24_edition(title):
    """A numbered episode is serialized; a volume or bare title is an e-book."""
    title = unicodedata.normalize('NFKC', html_lib.unescape(str(title or '')))
    if (re.search(r'^\s*(?:\[[^\]]*연재[^\]]*\]|【[^】]*연재[^】]*】)', title)
            or re.search(r'(?<!\d)\d+(?:[.,]\d+)?\s*화(?:\D|$)', title)
            or re.search(r'총\s*\d+\s*화', title)):
        return 'series'
    return 'single'


def _yes24_local_edition(file_names):
    """Use local episode markers; an unnumbered file defaults to e-book."""
    names = [os.path.basename(str(name).replace('\\', '/')) for name in file_names or ()]
    editions = {_yes24_edition(Path(name).stem) for name in names if name}
    return editions.pop() if len(editions) == 1 else ('single' if not editions else '')


def _yes24_search(query, content_kind, api_key, allow_partial=False, limit=8,
                  edition=''):
    """Search the official YES24 Goods API without exposing its key in URLs."""
    api_key = str(api_key or '').strip()
    if not api_key:
        return []
    try:
        import requests
        response = requests.get(
            'https://apis.yes24.com/v1/goods/itemList',
            params={
                'query': query,
                'category': 'ALL' if content_kind == 'book' else 'EBOOK',
                'page': 1, 'pageSize': 40, 'detail': 'Y',
            },
            headers={'X-Api-Key': api_key, 'Accept': 'application/json'},
            timeout=12,
        )
        if response.status_code == 404:
            return []
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get('success') is not True:
            collection_history.fetch_failed.set(True)
            print('[RabbitPlugins-Metadata] 예스24 검색 응답 실패: '
                  f'{str(payload.get("errorCode") or "invalid response") if isinstance(payload, dict) else "invalid response"}')
            return []
    except Exception as error:
        collection_history.fetch_failed.set(True)
        print(f'[RabbitPlugins-Metadata] 예스24 검색 실패: {type(error).__name__}')
        return []
    data = payload.get('data') or {}
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    results = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get('itemId') or '').strip()
        title = str(item.get('title') or '').strip()
        if (not item_id.isdigit() or item_id in seen or len(title) < 2
                or _metadata_variant_excluded(title)
                or not _metadata_title_matches(query, title, allow_partial=allow_partial)):
            continue
        item_kind = _yes24_item_kind(item)
        requested_kind = {'잡지': 'magazine'}.get(content_kind, content_kind)
        if not item_kind or (requested_kind in {'book', 'manga', 'novel', 'manhwa', 'magazine'}
                             and item_kind != requested_kind):
            continue
        item_edition = _yes24_edition(title)
        if edition and item_edition != edition:
            continue
        seen.add(item_id)
        link = f'https://www.yes24.com/product/goods/{item_id}'
        content = item.get('contentDetail') if isinstance(item.get('contentDetail'), dict) else {}
        author, cover_artist = _yes24_credits(item.get('author'))
        original_title = str(item.get('originalTitle') or '').strip()
        cover = str(item.get('cover') or '').strip()
        if urlparse(cover).scheme != 'https':
            cover = ''
        metadata = _metadata_clean({
            'title': title,
            'localized_series': original_title if _title_key(original_title) != _title_key(title) else '',
            'author': author, 'cover_artist': cover_artist,
            'publisher': item.get('publisher'),
            'summary': content.get('bookIntroduction') or content.get('bookSummary') or '',
            'genre': _yes24_genres(item, item_kind, item_edition),
            'cover': cover, 'isbn': item.get('isbn13') or item.get('isbn10'),
            'uci': (_metadata_uci_value(item.get('uci') or item.get('uciCode')
                                        or item.get('uciNo') or item.get('uciNumber'))
                    or _metadata_uci_from_mapping(content)
                    or _metadata_uci_from_jsonld(item.get('identifier'))
                    or _metadata_uci_from_jsonld(content.get('identifier'))),
            'release_date': item.get('publishDate'), 'link': link,
            # YES24 adultYn is a boolean age gate, not a pornography label.
            # Preserve the manga distinction while avoiding a false Porn grade.
            'books_lv': (
                ('r18' if item_kind in {'manga', 'manhwa'} else 'm')
                if str(item.get('adultYn') or '').upper() == 'Y' else ''
            ),
        })
        media_type = {'novel': '소설 e북', 'manga': '만화 e북',
                      'manhwa': '웹툰', 'book': '도서', 'magazine': '잡지'}.get(item_kind, '전자책')
        if item_edition == 'series':
            media_type = {'novel': '웹소설', 'manga': '만화 연재',
                          'manhwa': '웹툰 연재'}.get(item_kind, media_type)
        results.append({
            'id': f'yes24:{item_id}', 'title': title, 'url': link, 'link': link,
            'source': 'yes24', 'source_label': METADATA_SOURCE_LABELS['yes24'],
            'variant_label': media_type, 'author': metadata.get('author', ''),
            'publisher': metadata.get('publisher', ''), 'cover': metadata.get('cover', ''),
            'metadata': metadata, '_metadata_fetched': True,
        })
        if len(results) >= limit:
            break
    return results


class _KyoboBookParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}
        self.depth = 0
        self.text = []
        self.in_button = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('id'):
            self.values[attrs['id']] = attrs.get('value', '')
        if tag == 'div':
            if self.depth:
                self.depth += 1
            elif attrs.get('id') == 'bookIntc':
                self.depth = 1
        if self.depth and tag == 'button':
            self.in_button = True
        if self.depth and not self.in_button and tag in ('br', 'p'):
            self.text.append('\n')

    def handle_endtag(self, tag):
        if tag == 'button':
            self.in_button = False
        if tag == 'div' and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if self.depth and not self.in_button:
            self.text.append(data)


def _kyobo_detail_metadata(source):
    parser = _KyoboBookParser()
    parser.feed(source)
    fields = {'cmdtHnglName': 'title', 'autrNm': 'author', 'pbcmName': 'publisher',
              'stdBksIdnfNum': 'isbn'}
    result = {field: parser.values[key].strip() for key, field in fields.items() if parser.values.get(key)}
    uci = _metadata_uci_from_mapping(parser.values)
    if uci:
        result['uci'] = uci
    genre = _join_terms([parser.values.get(key, '') for key in ('largeCtgrName', 'middleCtgrName', 'subCtgrName')])
    if genre:
        result['genre'] = genre
    published = parser.values.get('elbkPublDate', '')
    if re.fullmatch(r'\d{8}', published):
        result['release_date'] = _metadata_date(f'{published[:4]}-{published[4:6]}-{published[6:]}')
    summary = '\n'.join(line.strip() for line in ''.join(parser.text).splitlines() if line.strip())
    if summary:
        result['summary'] = summary
    return result


def _remote_fetch_metadata(url, source):
    if not _source_url_allowed(url, source):
        return {'link': url, '_fetch_error': 'invalid_source_url'}
    try:
        import requests
        from . import ridi_http
        fetch = ridi_http.get if source == 'ridi' else requests.get
        response = fetch(url, headers={'User-Agent': 'Mozilla/5.0 RabbitPlugins/1.0'}, timeout=12)
        response.raise_for_status()
        parser = _MetadataPageParser()
        parser.feed(response.text)
        metadata = _json_ld_metadata(response.text)
        book_id_match = re.search(r'/books/(\d+)', str(url or ''))
        detail_data = _next_data_detail_metadata(
            response.text, book_id_match.group(1) if book_id_match else '')
        if source == 'ridi' and detail_data.get('_restricted'):
            collection_history.fetch_failed.set(True)
            return {'link': url, '_fetch_error': 'adult_verification_required'}
        # Ridi exposes ISBN in a books:isbn meta tag on pages where JSON-LD
        # has no isbn value. Keep this source-specific value before cleaning
        # the response into the common metadata shape.
        if not metadata.get('isbn'):
            metadata['isbn'] = (
                parser.meta.get('books:isbn')
                or parser.meta.get('book:isbn')
                or parser.meta.get('isbn')
                or ''
            )
        if not metadata.get('uci'):
            metadata['uci'] = (
                _metadata_uci_from_mapping(parser.meta)
                or _metadata_uci_value(detail_data.get('uci'))
            )
        metadata.update({
            'title': metadata.get('title') or parser.meta.get('og:title') or parser.meta.get('twitter:title'),
            'summary': detail_data.get('summary') or metadata.get('summary') or parser.meta.get('description') or parser.meta.get('og:description'),
            'cover': (
                detail_data.get('cover') if source == 'ridi' and detail_data.get('cover')
                else metadata.get('cover') or parser.meta.get('og:image') or parser.meta.get('twitter:image')
            ),
            'link': url, 'source': source,
        })
        ridi_cover_by_volume = {}
        ridi_cover_by_title = {}
        ridi_release_dates_by_volume = {}
        if source == 'ridi':
            metadata['summary'] = _ridi_summary_with_images(
                response.text, metadata.get('summary'), book_id_match.group(1) if book_id_match else '')
            ridi_genres = _ridi_genres(response.text)
            if ridi_genres:
                # JSON-LD often reports only the adult marker.  Ridi's
                # category links are authoritative for the media category,
                # so keep the parent (for example ``만화 e북``) and children.
                metadata['genre'] = _join_terms(ridi_genres)
            metadata.update(_ridi_role_metadata(response.text))
            metadata.update(_ridi_publication_metadata(response.text))
            ridi_release_dates_by_volume = metadata.pop('release_dates_by_volume', {})
            ridi_cover_by_volume, ridi_cover_by_title = _ridi_volume_cover_maps(response.text)
        elif source == 'naver':
            metadata.update(_naver_role_metadata(response.text))
            # The Naver catalogue provider is Naver Series. Keep this stable
            # even when a detail page exposes a separate content imprint.
            metadata['publisher'] = '네이버시리즈'
        elif source == 'kyobo':
            metadata.update(_kyobo_detail_metadata(response.text))
        keyword_text = (detail_data.get('tags') or parser.meta.get('keywords', '')) if source == 'ridi' else (parser.meta.get('keywords', '') or detail_data.get('tags', ''))
        hashtag_text = re.findall(r'#([^\s,#]+)', str((parser.meta.get('description') if source == 'naver' else metadata.get('summary')) or ''))
        if keyword_text or hashtag_text:
            metadata['tags'] = keyword_text or ', '.join(hashtag_text)
        if source == 'ridi' and metadata.get('tags'):
            metadata['tags'] = _ridi_keyword_tags(metadata['tags'], metadata)
        if source == 'ridi' and any(
                '웹소설' in str(value or '')
                for value in (metadata.get('genre'),)):
            metadata['genre'] = _join_terms(['웹소설', metadata.get('genre')])
        if source == 'naver':
            metadata['tags'] = _metadata_remove_terms(metadata.get('tags', ''), 'NOVEL, COMIC, WEBTOON')
        result = _metadata_clean(metadata)
        if ridi_cover_by_volume:
            result['cover_by_volume'] = ridi_cover_by_volume
        if ridi_cover_by_title:
            result['cover_by_title'] = ridi_cover_by_title
        if ridi_release_dates_by_volume:
            result['release_dates_by_volume'] = ridi_release_dates_by_volume
        return result
    except Exception as error:
        collection_history.fetch_failed.set(True)
        print(f'[RabbitPlugins-Metadata] {source} 상세 수집 실패 url={url!r}: '
              f'{type(error).__name__}: {error}')
        return {'link': url, '_fetch_error': type(error).__name__}


def _kyobo_code_candidate(query, code):
    """Create a search candidate for a Kyobo S/E code.

    The normal provider search is title based, but a code identifies one
    volume exactly.  Fetching the direct page here gives the manual result a
    real title/cover while the ``_match_titles`` fallback still lets automatic
    collection accept a provider title that differs in spacing or volume text.
    """
    normalized_code = _metadata_ebook_code(code)
    url = _kyobo_product_url(normalized_code)
    if not url:
        return None
    fetched = _remote_fetch_metadata(url, 'kyobo')
    metadata = _metadata_clean(fetched)
    title = metadata.get('title') or str(query or '').strip() or normalized_code
    fetched_ok = bool(metadata.get('title') or metadata.get('author')
                      or metadata.get('publisher') or metadata.get('cover'))
    return {
        'id': f'kyobo:{normalized_code}',
        'title': title,
        'url': url,
        'link': url,
        'source': 'kyobo',
        'source_label': METADATA_SOURCE_LABELS['kyobo'],
        'author': metadata.get('author', ''),
        'publisher': metadata.get('publisher', ''),
        'cover': metadata.get('cover', ''),
        'metadata': metadata,
        '_match_titles': [str(query or '').strip(), title],
        '_metadata_fetched': fetched_ok,
    }


class RabbitPluginsMetadataProvider(BaseMetadataProvider):
    id = 'rabbit_plugins'
    name = 'Rabbit Plugins · 상세페이지'
    version = PLUGIN_VERSION
    is_searchable = True

    def get_plugin_config(self, db_type, default=None):
        # The settings screen saves one shared configuration in the general DB.
        # Adult metadata collection must use those rules too; an explicit adult
        # configuration may still override individual shared values.
        shared = super().get_plugin_config('general', {}) or {}
        # A plugin-manager hot reload need not rerun the core's boot hook.
        # Start on the next real plugin request as well; background calls do
        # not have a request context and cannot recurse here.
        if has_request_context() and request.endpoint:
            from . import series_refresh
            series_refresh.start(self, fcntl)
        if db_type in (None, '', 'general'):
            return shared or ({} if default is None else default)
        local = super().get_plugin_config(db_type, {}) or {}
        merged = {**shared, **local}
        return merged or ({} if default is None else default)

    config_schema = [
        {'key': 'support_summary_html', 'label': 'ComicInfo 소개 이미지 표시', 'type': 'checkbox', 'default': True},
        {'key': 'relation_graph_enabled', 'label': '관계도 표시', 'type': 'checkbox', 'default': True},
        {'key': 'relation_graph_mobile_enabled', 'label': '모바일에서 관계도 표시', 'type': 'checkbox', 'default': True},
        {'key': 'recommendation_graph_enabled', 'label': '추천 관계도 표시', 'type': 'checkbox', 'default': True},
        {'key': 'relation_graph_motion_enabled', 'label': '관계도 움직임 효과', 'type': 'checkbox', 'default': True},
        {'key': 'series_db_path', 'label': 'Series.db 경로', 'type': 'text', 'default': ''},
        {'key': 'series_auto_update_enabled', 'label': 'Series DB 매일 자동 갱신', 'type': 'checkbox', 'default': True},
        {'key': 'exclude_tags', 'label': '제외할 태그', 'type': 'text', 'default': ''},
        {'key': 'exclude_genres', 'label': '제외할 장르', 'type': 'text', 'default': ''},
        {'key': 'metadata_deferred_minutes', 'label': '자동 재시도 / 동일 작품 대기 시간 (분)', 'type': 'number', 'default': 0},
        {'key': 'metadata_auto_enabled', 'label': '메타데이터 자동 수집', 'type': 'checkbox', 'default': False},
        {'key': 'novelpia_author_search_url', 'label': '노벨피아 작가 보조 검색 URL (선택)', 'type': 'text', 'default': ''},
        {'key': 'metadata_sources', 'label': '메타데이터 제공처 우선순위', 'type': 'text', 'default': 'series_db,ridi,naver,naver_webtoon,kyobo,yes24,kakaopage,kakao_webtoon,munpia,novelpia'},
        {'key': 'yes24_api_key', 'label': '예스24 Open API 키', 'type': 'password', 'default': ''},
        {'key': 'metadata_fields', 'label': '자동으로 가져올 필드', 'type': 'text', 'default': 'title,localized_series,author,cover_artist,translator,publisher,genre,tags,release_date,isbn,link,cover'},
        {'key': 'metadata_genre_map', 'label': '장르 변환', 'type': 'text', 'default': ''},
        {'key': 'metadata_publisher_map', 'label': '출판사 변환', 'type': 'text', 'default': ''},
        {'key': 'metadata_search_remove_keywords', 'label': '검색에서 제거할 키워드', 'type': 'text', 'default': ''},
        {'key': 'metadata_search_keep_keywords', 'label': '검색에서 특별제외할 키워드', 'type': 'text', 'default': ''},
        {'key': 'metadata_collect_cover', 'label': '웹툰 표지 가져오기', 'type': 'checkbox', 'default': True},
        {'key': 'metadata_cover_kinds', 'label': '표지를 가져올 자료 유형', 'type': 'text', 'default': 'manga,novel,webnovel,manhwa,unspecified'},
        {'key': 'metadata_manual_overwrite', 'label': '수동 메타데이터 적용 시 기존 값 덮어쓰기', 'type': 'checkbox', 'default': False},
        {'key': 'metadata_overwrite', 'label': '기존 메타데이터 덮어쓰기', 'type': 'checkbox', 'default': False},
        {'key': 'metadata_overwrite_kinds', 'label': '기존 메타데이터 덮어쓰기 자료 유형', 'type': 'text', 'default': ''},
        {'key': 'metadata_cover_overwrite', 'label': '기존 표지 덮어쓰기', 'type': 'checkbox', 'default': False},
        {'key': 'metadata_cover_overwrite_kinds', 'label': '기존 표지 덮어쓰기 자료 유형', 'type': 'text', 'default': ''},
        {'key': 'metadata_kind_defaults_version', 'label': '자료 유형 기본값 버전', 'type': 'text', 'default': '0'},
    ]
    detail_view = {'title': 'Rabbit Plugins · 상세페이지', 'sessions': ['general', 'adult', 'audiobook', 'video'], 'initial_data_mode': 'files'}
    rating_widget = {'title': '성인도서 별점', 'order': 10, 'sessions': ['adult']}
    home_widget = {
        'title': '라이브러리별 신규 도서',
        'subtitle': '선택한 라이브러리의 최근 추가 작품',
        'icon': 'fa-solid fa-square-plus',
        'order': 30,
        'limit': 20,
        'sessions': ['general', 'adult'],
        'layout': 'full',
        # 홈 화면 HTML에 첫 데이터를 함께 주입해 초기 API 요청과 로딩 깜빡임을 줄인다.
        'initial_data': True,
    }
    dashboard_widget = None
    category_tab = None
    # 저장소 설치 검증과 플러그인 매니저의 자동 업데이트에 사용하는 계약.
    # 저장소 루트가 곧 플러그인 루트이므로 raw_base_url 아래에 런타임 파일을
    # 직접 나열한다. README/CHANGELOG는 실행 파일이 아니어서 업데이트 대상에서
    # 제외한다.
    update_manifest = {
        'enabled': True,
        'provider': 'github-raw',
        'raw_base_url': 'https://raw.githubusercontent.com/daydreamrabbit/rabbit_plugins/main',
        'files': [
            'rabbit_plugins.py', 'provider_search.py', '__init__.py', 'VERSION', 'series_db_optimize.sql', 'series_refresh.py',
            'manual_relations.py', 'collection_history.py', 'ridi_http.py', 'deferred_metadata.py', 'author_repair.py',
            'assets/ridi-age-placeholder.webp',
            'settings.html', 'settings.css', 'settings.js',
            'dashboard.html', 'dashboard.css', 'dashboard.js',
            'detail/index.html', 'detail/style.css', 'detail/script.js',
        ],
        'version_file': 'VERSION',
        'version_key': 'plugin version',
        'show_sample_update_button': True,
    }

    def start_background_service(self, db_type):
        """Keep external cover overwrite authoritative after remote Lazy scans.

        BookOasis starts this hook once per application worker.  A process-wide
        guard plus an advisory file lock leaves one lightweight reconciler for
        the whole container.  It reads only saved DB preferences and never
        repeats provider HTTP requests.
        """
        from .deferred_metadata import start
        start(self, fcntl)
        from . import series_refresh
        series_refresh.start(self, fcntl)
        global _COVER_RECONCILE_STARTED
        with _COVER_RECONCILE_START_LOCK:
            if _COVER_RECONCILE_STARTED:
                return
            _COVER_RECONCILE_STARTED = True

        def worker():
            lock_path = os.path.join(tempfile.gettempdir(), 'rabbit_plugins_cover_reconcile.lock')
            try:
                lock_file = open(lock_path, 'a+b')
            except OSError:
                return
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                lock_file.close()
                return
            try:
                while True:
                    for target_db in ('general', 'adult'):
                        try:
                            _reconcile_external_covers(self, target_db)
                        except Exception as error:
                            print(f'[RabbitPlugins-Metadata] cover reconcile failed db={target_db}: '
                                  f'{type(error).__name__}: {error}')
                    time.sleep(10)
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()

        threading.Thread(
            target=worker,
            name='rabbit-cover-reconcile',
            daemon=True,
        ).start()

    def _adult_rating_scope(self, db_type, context):
        if db_type != 'adult' or not has_request_context() or not session.get('user_id'):
            return None, '성인도서 별점을 사용할 수 없습니다.'
        if session.get('has_adult_access') != 1 or session.get('is_default_password') == 1:
            return None, '성인도서 접근 권한이 없습니다.'
        try:
            book_id = int((context or {}).get('book_id'))
            user_id = int(session['user_id'])
        except (TypeError, ValueError):
            return None, '별점을 매길 도서를 찾을 수 없습니다.'
        if book_id < 1 or user_id < 1:
            return None, '별점을 매길 도서를 찾을 수 없습니다.'
        gateway = self.get_db_gateway('adult')
        book = gateway.fetch_one(
            'SELECT id, library_id, series_name, books_lv, genre, tags FROM books '
            'WHERE id = ? AND COALESCE(is_deleted, 0) = 0', (book_id,))
        if not book:
            return None, '별점을 매길 도서를 찾을 수 없습니다.'
        library_id = (context or {}).get('library_id')
        if library_id not in (None, ''):
            try:
                if int(library_id) != int(book['library_id']):
                    return None, '도서와 서재가 일치하지 않습니다.'
            except (TypeError, ValueError):
                return None, '서재 정보를 확인해 주세요.'
        if session.get('role') != 'admin' and not gateway.fetch_one(
            'SELECT 1 AS allowed FROM user_category_permissions '
            'WHERE user_id = ? AND library_id = ? AND has_access = 1',
            (user_id, book['library_id'])):
            return None, '이 서재에 접근할 수 없습니다.'
        from services.content_rating_service import ContentRatingService
        try:
            max_level = int(session.get('content_rating_max', 18))
        except (TypeError, ValueError):
            max_level = 18
        level = ContentRatingService.compute_effective_level(
            book.get('books_lv'), book.get('genre'), book.get('tags'))
        if level > max_level:
            return None, '이 도서의 연령등급을 볼 수 없습니다.'
        identity = json.dumps([int(book['library_id']), str(book['series_name'])], ensure_ascii=False)
        series_hash = hashlib.sha256(identity.encode()).hexdigest()
        return (gateway, f'rabbit_plugins:adult_rating:{series_hash}:', user_id), ''

    @staticmethod
    def _adult_rating_summary(gateway, prefix, user_id):
        escaped = prefix.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        rows = gateway.fetch_all(
            "SELECT `key`, `value` FROM settings WHERE `key` LIKE ? ESCAPE '!'", (escaped,))
        ratings = []
        mine = None
        own_key = prefix + str(user_id)
        for row in rows:
            try:
                rating = float(row.get('value'))
            except (TypeError, ValueError):
                continue
            if rating not in {step / 2 for step in range(1, 11)}:
                continue
            ratings.append(rating)
            if row.get('key') == own_key:
                mine = rating
        return {'success': True, 'average': round(sum(ratings) / len(ratings), 1) if ratings else 0,
                'count': len(ratings), 'my_rating': mine}

    def get_rating_widget_data(self, db_type, context):
        scope, error = self._adult_rating_scope(db_type, context)
        if error:
            return {'success': False, 'error': error}
        return self._adult_rating_summary(*scope)

    def get_sort_ratings(self, db_type):
        if db_type != 'adult' or not has_request_context() or not session.get('user_id'):
            return {'success': False, 'error': '별점 정렬 권한이 없습니다.'}
        user = int(session['user_id'])
        rows = self.get_db_gateway('adult').fetch_all(
            "SELECT `key`,`value` FROM settings WHERE `key` LIKE ? ESCAPE '!'",
            (f'rabbit!_plugins:adult!_rating:%:{user}',))
        values = {}
        for row in rows:
            key = str(row.get('key') or '').split(':')
            try:
                value = float(row.get('value'))
            except (ValueError, TypeError):
                continue
            if len(key) == 4 and key[3] == str(user) and len(key[2]) == 64 and value in {step / 2 for step in range(1, 11)}:
                values[key[2]] = value
        return {'success': True, 'identity': 'adult_series', 'ratings': values}

    def submit_rating(self, db_type, context, rating):
        scope, error = self._adult_rating_scope(db_type, context)
        if error:
            return {'success': False, 'error': error}
        try:
            value = float(rating)
        except (TypeError, ValueError):
            return {'success': False, 'error': '별점은 0.5점 단위로 선택해 주세요.'}
        if value not in {step / 2 for step in range(1, 11)}:
            return {'success': False, 'error': '별점은 0.5점 단위로 선택해 주세요.'}
        gateway, prefix, user_id = scope
        gateway.set_setting(prefix + str(user_id), str(value))
        return self._adult_rating_summary(gateway, prefix, user_id)

    def cancel_rating(self, db_type, context):
        scope, error = self._adult_rating_scope(db_type, context)
        if error:
            return {'success': False, 'error': error}
        gateway, prefix, user_id = scope
        gateway.execute('DELETE FROM settings WHERE `key` = ?', (prefix + str(user_id),))
        return self._adult_rating_summary(gateway, prefix, user_id)

    def search(self, db_type, query):
        config = self.get_plugin_config(db_type or 'general', {}) or {}
        # The provider search endpoint is an explicit manual search.  It may
        # return a longer canonical title for a shortened query; automatic
        # scan collection keeps its exact-title policy below.
        return self._search_metadata(
            str(query or '').strip(), config, db_type, manual=True)

    def apply(self, db_type, book_id, item_data):
        if not has_request_context() or session.get('role') != 'admin':
            return False, '관리자만 메타데이터를 저장할 수 있습니다.'
        try:
            book_id = int(book_id)
        except (TypeError, ValueError):
            return False, '올바른 도서를 선택해 주세요.'
        config = self.get_plugin_config(db_type or 'general', {}) or {}
        gateway = self.get_db_gateway(db_type or 'general')
        return self._apply_metadata(gateway, book_id, item_data or {}, config, manual=True)

    def _search_metadata(self, query, config, db_type='general', content_kind=None,
                         book_type='', manual=False, ebook_code='', author_hint='', refresh=False,
                         yes24_edition='', original_title=''):
        from . import ridi_http
        collection_history.priority_failed.set('')
        priority = next((source for source in _metadata_source_order(config)
                         if source != 'series_db' and _metadata_source_supports_kind(source, content_kind or 'manga')), '')
        if priority == 'ridi' and ridi_http.cooling_down():
            collection_history.priority_failed.set('ridi')
            collection_history.fetch_failed.set(True)
            return []
        ebook_code = _metadata_ebook_code(ebook_code or query)
        query, query_author = _metadata_book_folder_identity(query, content_kind)
        author_hint = author_hint or query_author
        query = _metadata_search_query(query, config)
        original_title = _metadata_search_query(
            _metadata_book_folder_identity(original_title, content_kind)[0], config)
        if len(query) < 2:
            if not ebook_code:
                return []
            # A code-only manual search still needs an identity for candidate
            # matching; providers other than Kyobo will simply return no
            # title result for this fallback query.
            query = ebook_code
        content_kind = _metadata_content_kind(
            content_kind or ('novel' if db_type == 'adult' else 'manga'))
        book_type = _metadata_book_type_value(book_type)
        if not manual and not yes24_edition:
            yes24_edition = 'series' if book_type == 'series' else 'single'
        yes24_api_key = str(config.get('yes24_api_key') or '').strip()
        if not yes24_api_key and db_type != 'general' and 'yes24' in _metadata_source_order(config):
            # Plugin management saves its settings in the general DB; the
            # adult detail view can reuse that key without copying it to a
            # second library database.
            try:
                yes24_api_key = str((self.get_plugin_config('general', {}) or {}).get('yes24_api_key') or '').strip()
            except Exception:
                yes24_api_key = ''
        # Candidate filtering and media-type labels are part of the result
        # shape; invalidate older cached cards that may contain description
        # rows from the unfiltered Ridi response.
        # v10 intentionally invalidates the older cache, which could contain an
        # empty response from a transient NAS/proxy failure.  Empty searches
        # are not cached so a later scan can retry the provider immediately.
        # Manual and automatic searches have different title matching rules,
        # so they must never share a cache entry.
        cache_key = 'metadata-search:v38:' + hashlib.sha256(
            json.dumps([
                query, content_kind, book_type,
                _metadata_source_order(config), bool(manual), ebook_code, author_hint,
                yes24_edition, original_title,
                config.get("novelpia_author_search_url", ""),
                hashlib.sha256(yes24_api_key.encode()).hexdigest(),
            ], ensure_ascii=False).encode()
        ).hexdigest()
        # Manual searches must query every selected provider on every submit.
        # Caching a successful Naver response while Ridi is temporarily
        # unreachable makes the missing Ridi card look permanent for the next
        # five minutes, even after the provider is reachable again.
        if not manual and not refresh:
            try:
                cached = self.cache_get(cache_key)
                if cached:
                    return json.loads(cached)
            except (TypeError, ValueError):
                pass
        results = []
        seen = set()
        seen_work_keys = set()
        source_order = _metadata_source_order(config)
        for source in source_order:
            if not _metadata_source_supports_kind(source, content_kind):
                continue
            failure_token = collection_history.fetch_failed.set(False)
            if source in SOURCE_KINDS:
                try:
                    candidates = search_additional_provider(
                        source, query,
                        lambda q, title: _metadata_title_matches(q, title, allow_partial=manual),
                        content_kind=content_kind)
                except Exception as error:
                    print(f'[RabbitPlugins-Metadata] {source} 검색 실패: {type(error).__name__}: {error}')
                    collection_history.fetch_failed.set(True)
                    candidates = []
                if source == 'novelpia':
                    author_key = 'novelpia-author:v1:' + hashlib.sha256(
                        re.sub(r'\s+', '', author_hint).casefold().encode()).hexdigest()
                    try:
                        known_ids = json.loads(self.cache_get(author_key) or '[]') if author_hint else []
                        if not isinstance(known_ids, list):
                            known_ids = []
                    except (TypeError, ValueError):
                        known_ids = []
                    # A successful title search also teaches subsequent searches
                    # the author profile, without any external search service.
                    found_ids = [str(c.get('author_id')) for c in candidates
                        if str(c.get('author_id') or '').isdigit()
                        and _metadata_author_matches(author_hint, _metadata_candidate_author(c))]
                    if found_ids and author_hint:
                        self.cache_set(author_key, json.dumps(list(dict.fromkeys(found_ids))[:3]), ttl=604800)
                    matched = bool(candidates) if not author_hint else any(
                        _metadata_author_matches(author_hint, _metadata_candidate_author(c)) for c in candidates)
                    search_url = str(config.get('novelpia_author_search_url') or '').strip()
                    if not matched:
                        try:
                            extra, verified = search_novelpia_author(
                                query, author_hint,
                                lambda q, title: _metadata_title_matches(q, title, allow_partial=manual),
                                search_url=search_url, known_ids=known_ids)
                            if not verified and known_ids and search_url:
                                extra, verified = search_novelpia_author(
                                    query, author_hint,
                                    lambda q, title: _metadata_title_matches(q, title, allow_partial=manual),
                                    search_url=search_url)
                            candidates.extend(extra)
                            if not verified:
                                print('[RabbitPlugins-Metadata] novelpia 공개 검색에서 작가 번호를 확인하지 못함: 작품 없음으로 확정하지 않음')
                            if verified and author_hint:
                                self.cache_set(author_key, json.dumps(verified), ttl=604800)
                        except Exception as error:
                            print(f'[RabbitPlugins-Metadata] novelpia 작가 보조 검색 실패: {type(error).__name__}')
            elif source == 'series_db':
                candidates = self._series_db_search(query, content_kind)
                if original_title and not self._series_db_exact_candidates(
                        query, content_kind, candidates=candidates):
                    original_candidates = self._series_db_search(original_title, content_kind)
                    known = {str(item.get('id') or '') for item in candidates}
                    candidates.extend(item for item in original_candidates
                                      if str(item.get('id') or '') not in known)
            elif source == 'yes24':
                candidates = _quoted_title_search(
                    query,
                    lambda term, partial: _yes24_search(
                        term, content_kind, yes24_api_key,
                        allow_partial=partial, edition=yes24_edition),
                    allow_partial=bool(manual))
            elif source == 'kyobo' and ebook_code:
                direct = _kyobo_code_candidate(query, ebook_code)
                candidates = [direct] if direct else []
            else:
                finder = lambda term, partial: _remote_search(
                    source, term, content_kind, book_type,
                    allow_partial=partial,
                    all_categories=bool(manual and source == 'ridi'
                                       and not book_type
                                       and content_kind == 'manga'))
                candidates = (_quoted_title_search(query, finder, allow_partial=bool(manual))
                              if source == 'ridi' else finder(query, bool(manual)))
            source_failed = collection_history.fetch_failed.get()
            collection_history.fetch_failed.reset(failure_token)
            if source_failed:
                collection_history.fetch_failed.set(True)
                if source == priority:
                    collection_history.priority_failed.set(source)
                    print(f'[RabbitPlugins-Metadata] 우선 제공처 {source} 조회 실패: 하위 제공처 적용 보류')
                    return []
            for candidate in candidates:
                if (author_hint and _metadata_candidate_author(candidate)
                        and not _metadata_author_matches(author_hint, _metadata_candidate_author(candidate))):
                    continue
                key = str(candidate.get('url') or candidate.get('id') or '').casefold()
                if not key or key in seen:
                    continue
                source = str(candidate.get('source') or '').casefold()
                title_key = _metadata_match_key(
                    candidate.get('title') or (candidate.get('metadata') or {}).get('title'))
                work_key = ((source, title_key, _yes24_edition(candidate.get('title')))
                            if source == 'yes24' and title_key else
                            (source, title_key) if source in METADATA_SOURCES and source != 'series_db' and title_key
                            else None)
                if work_key and work_key in seen_work_keys:
                    continue
                seen.add(key)
                if work_key:
                    seen_work_keys.add(work_key)
                candidate['metadata'] = _metadata_clean(candidate.get('metadata') or candidate)
                candidate['variant_label'] = _metadata_candidate_variant_label(
                    candidate, content_kind, book_type)
                results.append(candidate)
                if len(results) >= 24:
                    break
            if len(results) >= 24:
                break
        if 'naver' in source_order and 'naver_webtoon' in source_order:
            results = self._combine_naver_candidates(results, book_type)
        if 'kakaopage' in source_order and 'kakao_webtoon' in source_order:
            results = self._combine_kakao_candidates(results)
        if results and not manual and not refresh:
            try:
                self.cache_set(cache_key, json.dumps(results, ensure_ascii=False), ttl=300)
            except Exception:
                pass
        return results

    @staticmethod
    def _combine_naver_candidates(candidates, book_type=''):
        """Attach Naver Webtoon serialization fields to Naver Series cards.

        Naver Series remains the primary catalogue for title, edition, cover,
        credits and publisher. Naver Webtoon supplies the reliable hiatus,
        completion and publication timeline. Episode totals are not copied to
        a collected-volume candidate because the units are different.
        """
        series_rows = [row for row in candidates if row.get('source') == 'naver']
        webtoon_rows = [row for row in candidates if row.get('source') == 'naver_webtoon']
        if not series_rows or not webtoon_rows:
            return candidates
        replacements = {}
        consumed_webtoon = set()
        for primary in series_rows:
            fallback = next((row for row in webtoon_rows if _metadata_title_matches(
                primary.get('title'), row.get('title'))), None)
            if not fallback:
                continue
            fetched = _remote_fetch_metadata(primary.get('url'), 'naver') if primary.get('url') else {}
            primary_values = _metadata_clean({
                **primary,
                **(primary.get('metadata') or {}),
                **fetched,
                **_naver_catalogue_metadata(primary.get('title')),
            })
            fallback_values = _metadata_clean(fallback.get('metadata') or fallback)
            merged = dict(fallback_values)
            merged.update({key: value for key, value in primary_values.items() if value})
            # Naver Webtoon is authoritative for these fields, which Naver
            # Series either omits or reduces to a generic ongoing value.
            for field in ('publication_status', 'publication_start_date',
                          'publication_end_date'):
                if fallback_values.get(field):
                    merged[field] = fallback_values[field]
            if book_type != 'single' and fallback_values.get('total_chapters'):
                merged['total_chapters'] = fallback_values['total_chapters']
            elif book_type == 'single' and not primary_values.get('total_chapters'):
                merged.pop('total_chapters', None)
            merged['link'] = _join_links(
                primary.get('url'), primary_values.get('link'), fallback_values.get('link'))
            # Tags are intentionally additive across the paired Naver catalogs,
            # even though ordinary scalar fields follow Series first.
            merged['tags'] = _metadata_remove_terms(
                _join_terms([primary_values.get('tags'), fallback_values.get('tags')]),
                merged.get('genre'))
            if fetched.get('_fetch_error'):
                merged['_fetch_error'] = fetched['_fetch_error']
            combined = dict(primary)
            combined.update({key: value for key, value in merged.items() if value})
            combined.update({
                'source': 'naver',
                'source_label': '네이버시리즈 + 네이버웹툰',
                'title': primary.get('title'),
                'url': primary.get('url'),
                'metadata': merged,
                '_metadata_fetched': True,
                '_combined_sources': ['naver', 'naver_webtoon'],
            })
            replacements[id(primary)] = combined
            consumed_webtoon.add(id(fallback))
        result = []
        for candidate in candidates:
            if id(candidate) in consumed_webtoon:
                continue
            result.append(replacements.get(id(candidate), candidate))
        return result

    @staticmethod
    def _combine_kakao_candidates(candidates):
        """Combine matching KakaoPage and Kakao Webtoon results safely.

        KakaoPage remains the primary catalogue. A Kakao Webtoon result fills
        only missing fields and contributes its link. Same-title works with
        conflicting known authors remain separate candidates.
        """
        page_rows = [row for row in candidates if row.get('source') == 'kakaopage']
        webtoon_rows = [row for row in candidates if row.get('source') == 'kakao_webtoon']
        if not page_rows or not webtoon_rows:
            return candidates
        replacements = {}
        consumed_webtoon = set()
        for primary in page_rows:
            primary_author = _metadata_candidate_author(primary)
            fallback = next((row for row in webtoon_rows
                if id(row) not in consumed_webtoon
                and _metadata_title_matches(primary.get('title'), row.get('title'))
                and (
                    not primary_author
                    or not _metadata_candidate_author(row)
                    or _metadata_author_matches(primary_author, _metadata_candidate_author(row))
                )), None)
            if not fallback:
                continue
            primary_values = _metadata_clean(primary.get('metadata') or primary)
            fallback_values = _metadata_clean(fallback.get('metadata') or fallback)
            merged = dict(fallback_values)
            merged.update({key: value for key, value in primary_values.items() if value})
            merged['link'] = _join_links(
                primary.get('url'), primary_values.get('link'),
                fallback.get('url'), fallback_values.get('link'))
            # Keep keywords from both Kakao catalogs while preserving the
            # KakaoPage-first priority for ordinary fields.
            merged['tags'] = _metadata_remove_terms(
                _join_terms([primary_values.get('tags'), fallback_values.get('tags')]),
                merged.get('genre'))
            combined = dict(primary)
            combined.update({key: value for key, value in merged.items() if value})
            combined.update({
                'source': 'kakaopage',
                'source_label': '카카오페이지 + 카카오웹툰',
                'title': primary.get('title'),
                'url': primary.get('url'),
                'metadata': merged,
                '_metadata_fetched': True,
                '_combined_sources': ['kakaopage', 'kakao_webtoon'],
            })
            replacements[id(primary)] = combined
            consumed_webtoon.add(id(fallback))
        result = []
        for candidate in candidates:
            if id(candidate) in consumed_webtoon:
                continue
            result.append(replacements.get(id(candidate), candidate))
        return result

    @staticmethod
    def _select_auto_candidates(candidates, query, content_kind, book_type,
                                source_order, author_hint='', diagnostics=None,
                                original_title=''):
        """Select exact works before merging fields from configured sources.

        Manual search intentionally returns several candidates so an admin can
        choose one.  Automatic collection must be stricter: merging every
        result from a search page used to combine unrelated works and all
        Ridi/Naver editions.  Keep at most one exact remote work per source;
        Series.db may contribute multiple exact rows because it can contain
        separate records for the same work and their links are deduplicated
        later.  For book folders using ``series [author]``, a provider author
        match is preferred and known non-matching author results are rejected.
        """
        selected = []
        identities = []
        author_candidates = []
        ordered_sources = list(source_order or METADATA_SOURCES)
        by_source = {}
        for candidate in candidates or []:
            source = str(candidate.get('source') or '').strip().casefold()
            if source:
                by_source.setdefault(source, []).append(candidate)

        for source in ordered_sources:
            exact = [
                candidate for candidate in by_source.get(source, [])
                if any(
                    (_series_db_title_matches if source == 'series_db' else _metadata_title_matches)(match_query, title)
                    for title in (
                        candidate.get('_match_titles')
                        or [
                            candidate.get('title')
                            or (candidate.get('metadata') or {}).get('title')
                            or candidate.get('original_title')
                        ]
                    )
                    for match_query in ([query, original_title] if source == 'series_db'
                                        and original_title else [query])
                ) and _metadata_source_variant_allowed(candidate, content_kind, book_type)
                and not _metadata_variant_excluded(
                    candidate.get('title') or (candidate.get('metadata') or {}).get('title'))
            ]
            if not exact:
                continue
            if source in ('ridi', 'naver', 'kyobo'):
                hydrated = []
                for candidate in exact:
                    candidate = dict(candidate)
                    if candidate.get('url') and not candidate.get('_metadata_fetched'):
                        detail = _remote_fetch_metadata(candidate['url'], source)
                        search_author = _metadata_candidate_author(candidate)
                        detail_author = str(detail.get('author') or '').strip()
                        if (detail_author and search_author
                                and re.search(r'외\s*\d+\s*명', detail_author)
                                and len(_metadata_author_parts(search_author)) > 1
                                and _metadata_author_matches(
                                    _metadata_author_parts(detail_author)[0], search_author)):
                            # Some Ridi detail pages collapse several credited
                            # creators to "A 외 N명" even though the search
                            # result has their full names. Keep those names
                            # for both identity checks and saved metadata.
                            detail['author'] = search_author
                        if source == 'ridi' and '웹소설' in str(
                                (candidate.get('metadata') or {}).get('genre') or ''):
                            # Search-card categories identify the precise
                            # edition. A detail page can expose the adjacent
                            # e-book category instead of the serial one.
                            detail['genre'] = (candidate.get('metadata') or {}).get('genre')
                        candidate['metadata'] = {**(candidate.get('metadata') or candidate),
                                                 **{k: v for k, v in detail.items() if v}}
                        candidate['_metadata_fetched'] = True
                        if detail.get('author'):
                            candidate['author'] = detail['author']
                    hydrated.append(candidate)
                exact = hydrated
            if author_hint and source != 'series_db':
                with_author = [
                    candidate for candidate in exact
                    if _metadata_candidate_author(candidate)
                ]
                author_exact = [
                    candidate for candidate in with_author
                    if _metadata_author_matches(
                        author_hint, _metadata_candidate_author(candidate))
                ]
                if author_exact:
                    exact = author_exact
                elif with_author and len(with_author) == len(exact):
                    # The provider gave an author for every exact title, but
                    # none agrees with the folder hint. Do not auto-apply a
                    # same-title work by another author.
                    continue
                elif source != 'series_db':
                    # An author hint requires a verified author, not title alone.
                    continue
            if source != 'series_db':
                for candidate in exact:
                    author = _metadata_candidate_author(candidate)
                    if author:
                        identities.append(author)
                        author_candidates.append({
                            'source': source,
                            'title': str(candidate.get('title') or '').strip(),
                            'author': author,
                            'url': str(candidate.get('url') or '').strip(),
                        })
            if source == 'series_db':
                selected.extend(exact)
                continue
            exact.sort(
                key=lambda candidate: _metadata_source_variant_score(
                    candidate, content_kind, book_type),
                reverse=True,
            )
            verified = [candidate for candidate in exact if _metadata_candidate_author(candidate)]
            if verified:
                selected.append(verified[0])
        if not author_hint and any(not _metadata_author_matches(a, b)
                                   for i, a in enumerate(identities) for b in identities[i + 1:]):
            if diagnostics is not None:
                diagnostics.append({
                    'reason': 'author_conflict',
                    'query': query,
                    'candidates': list({(item['source'], item['title'], item['author']): item
                                        for item in author_candidates}.values())[:12],
                })
            print('[RabbitPlugins-Metadata] 동명 작품의 작가가 달라 자동 적용 보류: 수동 선택 필요')
            return []
        return selected

    def _merge_metadata_candidates(self, candidates, content_kind='', original_title=''):
        """Use source order as priority while filling fields absent in earlier results."""
        if not candidates:
            return None
        candidates = list(candidates)
        series_identity = []
        if original_title:
            series_identity = self._series_db_exact_candidates(
                original_title, content_kind, limit=80)
            if len(series_identity) == 1 and not any(
                    item.get('source') == 'series_db'
                    and item.get('id') == series_identity[0].get('id')
                    for item in candidates):
                # Series.db is a local identity source. It may contribute its
                # exact original title and stored links even when the user has
                # disabled its result card in the provider list.
                candidates.append(series_identity[0])
        if len(series_identity) != 1:
            series_identity = []
        merged = {}
        links = []
        cover_sources = []
        webtoon_cover_candidates = []
        failed_cover_sources = []
        cover_by_volume = {}
        cover_by_title = {}
        cover_maps_by_source = {}
        release_dates_by_volume = {}
        genre_source = ''
        explicit_adult_genre = False
        tag_values = []
        credit_records = []
        credits_selected = False
        credits_deferred = False
        for candidate in candidates:
            values = dict(candidate.get('metadata') or candidate)
            source = str(candidate.get('source') or '').strip().casefold()
            if source == 'series_db':
                # Older cached candidates may still carry creator credits.
                # Local identity data must not take precedence over the
                # selected external provider's writer/illustrator roles.
                series_db_status = str(values.get('publication_status') or '').strip()
                values = {key: value for key, value in values.items()
                          if key in {'localized_series', 'link', 'cover'}}
                if series_db_status == '1':
                    values['publication_status'] = '1'
            if source == 'series_db' and _metadata_content_kind(content_kind) != 'manhwa':
                for field in ('cover', 'cover_by_volume', 'cover_by_title'):
                    values.pop(field, None)
            if source == 'yes24' and (
                    (not values.get('summary') and not merged.get('summary'))
                    or (not values.get('tags') and not merged.get('tags'))):
                values = dict(values)
                details = _yes24_public_metadata(_yes24_candidate_item_id(candidate))
                for field in ('summary', 'tags'):
                    if details.get(field) and not values.get(field):
                        values[field] = details[field]
            if candidate.get('source') in ('ridi', 'naver', 'kyobo') and candidate.get('url'):
                fetched = (
                    values if candidate.get('_metadata_fetched')
                    else _remote_fetch_metadata(candidate['url'], candidate['source'])
                )
                # Some remote pages expose only the Korean title.  Fill the
                # original title and Series.db links when a strict local
                # identity can be established from total volume and credits.
                identity = self._series_db_remote_identity(
                    candidate, fetched, content_kind)
                if identity.get('localized_series'):
                    fetched['localized_series'] = identity['localized_series']
                if identity.get('link'):
                    fetched['link'] = _join_links(identity['link'], fetched.get('link'))
                values = {**values, **fetched}
            if values.get('_fetch_error') and not cover_sources:
                failed_cover_sources.append(source)
            for key, destination in (
                ('cover_by_volume', cover_by_volume),
                ('cover_by_title', cover_by_title),
            ):
                mapping = (values.get(key) or candidate.get(key)) if not (
                    source == 'series_db' and _metadata_content_kind(content_kind) != 'manhwa') else None
                if isinstance(mapping, dict):
                    clean_mapping = {
                        str(map_key).strip(): _metadata_cover_url(map_value)
                        for map_key, map_value in mapping.items()
                        if str(map_key).strip() and isinstance(map_value, str)
                        and re.match(r'^https?://', _metadata_cover_url(map_value))
                    }
                    for map_key, map_value in clean_mapping.items():
                        destination.setdefault(map_key, map_value)
                    source_maps = cover_maps_by_source.setdefault(
                        source, {'cover_by_volume': {}, 'cover_by_title': {}})
                    for map_key, map_value in clean_mapping.items():
                        source_maps[key].setdefault(map_key, map_value)
            if source == 'ridi' and isinstance(values.get('release_dates_by_volume'), dict):
                for volume, date in values['release_dates_by_volume'].items():
                    if _metadata_date(date):
                        release_dates_by_volume.setdefault(str(volume), _metadata_date(date))
            cleaned = _metadata_clean(values)
            if values.get('_fetch_error'):
                cleaned = {key: value for key, value in cleaned.items() if key == 'link'}
            credit_records.append(cleaned)
            if values.get('_fetch_error') and not credits_selected:
                credits_deferred = True
            # Creator roles form one provider record. Confirmation means the
            # books are identical, not that credits from different catalogues
            # may fill each other's empty role slots.
            if not credits_selected and not credits_deferred and (cleaned.get('author') or cleaned.get('cover_artist')):
                for field in ('author', 'cover_artist'):
                    if cleaned.get(field):
                        merged[field] = cleaned[field]
                credits_selected = True
            explicit_adult_genre = (
                explicit_adult_genre
                or _metadata_has_adult_genre(cleaned.get('genre'))
            )
            if cleaned.get('cover') and source in METADATA_SOURCES:
                if _metadata_content_kind(content_kind) == 'manhwa':
                    webtoon_cover_candidates.append({'source': source, 'cover': cleaned['cover']})
                if source not in cover_sources:
                    cover_sources.append(source)
                if source in ('ridi', 'naver'):
                    volume = _volume_number(candidate.get('title') or cleaned.get('title'))
                    if volume is not None:
                        cover_by_volume.setdefault(_volume_key(volume), cleaned['cover'])
                        cover_maps_by_source.setdefault(
                            source, {'cover_by_volume': {}, 'cover_by_title': {}}
                        )['cover_by_volume'].setdefault(_volume_key(volume), cleaned['cover'])
                    title_key = _title_key(candidate.get('title') or cleaned.get('title'))
                    if title_key:
                        cover_by_title.setdefault(title_key, cleaned['cover'])
                        cover_maps_by_source.setdefault(
                            source, {'cover_by_volume': {}, 'cover_by_title': {}}
                        )['cover_by_title'].setdefault(title_key, cleaned['cover'])
            links.extend(_join_links(candidate.get('link'), candidate.get('url'), cleaned.get('link')).split(', '))
            for key, value in cleaned.items():
                if key in ('author', 'cover_artist'):
                    continue
                if key == 'is_standalone' and merged.get('publication_status'):
                    continue
                if key == 'publication_status' and merged.get('is_standalone'):
                    continue
                if key == 'link':
                    continue
                if key == 'tags':
                    if value:
                        tag_values.append(value)
                    continue
                if value and not merged.get(key):
                    merged[key] = value
                    if key == 'genre':
                        genre_source = source
        if explicit_adult_genre and merged.get('genre'):
            merged['genre'] = _merge_converted_genres(
                '성인', merged['genre'], {}, overwrite=False)
        if tag_values:
            merged_tags = _metadata_content_tags(_join_terms(tag_values), *credit_records)
            if merged.get('genre'):
                merged_tags = _metadata_remove_terms(merged_tags, merged['genre'])
            if merged_tags:
                merged['tags'] = merged_tags
        link_value = _join_links(links)
        if link_value:
            merged['link'] = link_value
        if series_identity:
            identity_metadata = _metadata_clean(series_identity[0].get('metadata') or {})
            if identity_metadata.get('localized_series'):
                merged['localized_series'] = identity_metadata['localized_series']
            if identity_metadata.get('publication_status') == '1':
                merged['publication_status'] = '1'
        result = dict(candidates[0])
        for field in ('cover', 'cover_by_volume', 'cover_by_title', 'cover_maps_by_source', 'release_dates_by_volume',
                      'webtoon_cover_candidates'):
            result.pop(field, None)
        result['source'] = 'merged'
        if credits_deferred:
            result['metadata_deferred'] = True
        result['genre_source'] = genre_source
        result['metadata'] = merged
        kind = str(content_kind or '').strip().casefold()
        if kind == 'manhwa' and 'series_db' in cover_sources:
            result['cover_source'] = 'series_db'
            merged['cover'] = next((
                (candidate.get('metadata') or candidate).get('cover') for candidate in candidates
                if candidate.get('source') == 'series_db' and (candidate.get('metadata') or candidate).get('cover')
            ), merged.get('cover', ''))
        else:
            # Keep the configured candidate order for covers too. A later
            # Ridi/Naver result must not silently replace an earlier source's
            # series cover; its per-volume map remains available separately.
            result['cover_source'] = cover_sources[0] if cover_sources else ''
        if failed_cover_sources and not (kind == 'manhwa' and result.get('cover_source') == 'series_db'):
            result['cover_deferred'] = failed_cover_sources
            merged.pop('cover', None)
        if cover_by_volume:
            result['cover_by_volume'] = cover_by_volume
        if cover_by_title:
            result['cover_by_title'] = cover_by_title
        if cover_maps_by_source:
            result['cover_maps_by_source'] = cover_maps_by_source
        if webtoon_cover_candidates:
            result['webtoon_cover_candidates'] = webtoon_cover_candidates
        if release_dates_by_volume:
            result['release_dates_by_volume'] = release_dates_by_volume
        return result

    def _series_db_exact_candidates(self, query, content_kind, limit=80, candidates=None):
        """Return only Series.db rows whose Korean/original title exactly matches."""
        if not str(query or '').strip():
            return []
        rows = candidates if candidates is not None else self._series_db_search(
            query, content_kind, limit=limit)
        return [candidate for candidate in rows or [] if any(
            _series_db_title_matches(query, title)
            for title in candidate.get('_match_titles') or (
                candidate.get('title'), candidate.get('original_title'))
        )]

    def _series_db_search(self, query, content_kind, limit=8):
        path = self._series_db_path()
        if not path.is_file():
            return []
        clean_query = re.sub(r'\s*\[[^\[\]]+\]\s*$', '', query).strip()
        # Search through an opening quote variant as well: Series.db can
        # store an ASCII opening quote for a curly-quoted folder title.
        search_query = clean_query[1:] if clean_query.startswith(('“', '"')) else clean_query
        clean_pattern = '%' + search_query.replace('%', '%%') + '%'
        compact_pattern = '%' + re.sub(r'\s+', '', search_query).replace('%', '%%') + '%'
        key = _series_title_key(query)
        rows = []
        try:
            with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=12) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(
                    'SELECT id, title, native_title, secondary_titles_ko, titles, type, links, authors, artists, '
                    'cover_raw_url, status, content_rating FROM series '
                    "WHERE title LIKE ? OR native_title LIKE ? OR secondary_titles_ko LIKE ? OR titles LIKE ? "
                    "OR REPLACE(REPLACE(COALESCE(title, ''), ' ', ''), char(12288), '') LIKE ? "
                    "OR REPLACE(REPLACE(COALESCE(native_title, ''), ' ', ''), char(12288), '') LIKE ? "
                    "OR REPLACE(REPLACE(COALESCE(secondary_titles_ko, ''), ' ', ''), char(12288), '') LIKE ? "
                    "OR REPLACE(REPLACE(COALESCE(titles, ''), ' ', ''), char(12288), '') LIKE ? "
                    'ORDER BY id LIMIT 80',
                    (clean_pattern, clean_pattern, clean_pattern, clean_pattern,
                     compact_pattern, compact_pattern, compact_pattern, compact_pattern)).fetchall()
        except (OSError, sqlite3.Error):
            return []
        candidates = []
        for row in rows:
            if not _series_type_matches_library(row['type'], content_kind):
                continue
            titles = [str(row['title'] or '').strip(), str(row['native_title'] or '').strip()]
            titles.extend(_korean_titles(row['titles'], row['secondary_titles_ko']))
            titles = list(dict.fromkeys(item for item in titles if item))
            korean_titles = _korean_titles(row['titles'], row['secondary_titles_ko'])
            score = 0 if any(_series_title_key(item) == key for item in titles) else 1
            links = _json_names(row['links'])
            # Series.db supplies identity, links, cover, and hiatus only.
            # Releasing/completed statuses are not used.
            metadata = _metadata_clean({
                'localized_series': row['native_title'],
                'cover': row['cover_raw_url'], 'link': links,
                'publication_status': '1' if str(row['status'] or '').strip().casefold() == 'hiatus' else '',
            })
            candidates.append({
                'id': f"series_db:{row['id']}",
                'title': korean_titles[0] if korean_titles else (row['title'] or row['native_title']),
                'original_title': row['native_title'] or '', 'author': metadata.get('author', ''),
                'publisher': '', 'cover': metadata.get('cover', ''), 'url': metadata.get('link', ''),
                'link': metadata.get('link', ''), 'source': 'series_db',
                'source_label': METADATA_SOURCE_LABELS['series_db'], 'metadata': metadata,
                # Series.db author credits are used only to disambiguate a
                # book folder's ``series [author]`` hint.  The external
                # provider remains responsible for the saved author field.
                '_match_author': _join_terms(
                    _json_names(row['authors']) or row['authors']),
                '_match_titles': titles,
                '_score': score,
            })
        candidates.sort(key=lambda item: (item.get('_score', 1), str(item.get('title') or '')))
        for item in candidates:
            item.pop('_score', None)
        return candidates[:limit]

    def _series_db_remote_identity(self, candidate, metadata, content_kind):
        """Recover a Series.db identity only from an exact title match."""
        if not self._series_db_path().is_file():
            return {}
        candidate_title = str((candidate or {}).get('title') or '').strip()
        # Do not attach a Series.db link through a count/author guess. A title
        # match is required to avoid linking a different work by the same author.
        title_query = re.sub(r'\s*\(\s*총\s*\d+\s*(?:권|화|편).*$', '', candidate_title)
        title_query = re.sub(r'\s*\[[^\[\]]+\]\s*$', '', title_query).strip()
        title_matches = [row for row in self._series_db_search(title_query, content_kind, limit=80)
                         if any(_metadata_title_matches(title_query, title)
                                for title in row.get('_match_titles') or ())]
        if not title_matches:
            original_query = str((metadata or {}).get('localized_series')
                                 or (candidate or {}).get('original_title') or '').strip()
            title_matches = self._series_db_exact_candidates(
                original_query, content_kind, limit=80)
        if title_matches:
            if len(title_matches) != 1:
                return {}
            values = _metadata_clean(title_matches[0].get('metadata'))
            return {key: values[key] for key in ('localized_series', 'link') if values.get(key)}
        return {}

    def _manual_series_db_metadata(self, query, content_kind, original_title=''):
        """Fill the local original title and links for a manual remote match."""
        exact = self._series_db_exact_candidates(query, content_kind, limit=80)
        if not exact and original_title:
            exact = self._series_db_exact_candidates(
                original_title, content_kind, limit=80)
        if len(exact) != 1:
            return {}
        localized = ''
        links = []
        for candidate in exact:
            values = _metadata_clean(candidate.get('metadata') or candidate)
            localized = localized or values.get('localized_series', '')
            links.append(values.get('link', ''))
        result = {}
        if localized:
            result['localized_series'] = localized
        if any(_metadata_clean(candidate.get('metadata') or {}).get('publication_status') == '1'
               for candidate in exact):
            result['publication_status'] = '1'
        link = _join_links(*links)
        if link:
            result['link'] = link
        return result

    def _webtoon_cover_selection(self, target, cover, source, item_data, config,
                                provider_cover=None, existing_cover=''):
        """Keep Series.db unless a verified provider offers a sharper portrait."""
        cover = _metadata_cover_url(cover)
        width, height = _metadata_cover_size(cover)
        if width >= 400 and height >= 600:
            return cover, source
        best = (cover, source, width, height)
        w, h = _stored_cover_size(existing_cover)
        if w >= width and h >= height and w * h > width * height:
            best = (existing_cover, 'stored', w, h)
            if w >= 400 and h >= 600:
                return best[:2]
        if not width or not height:
            return best[:2]
        choices = list(item_data.get('webtoon_cover_candidates') or [])
        if provider_cover:
            choices.append({'source': provider_cover[0], 'cover': provider_cover[1]})
        seen = {cover}
        query, _ = _metadata_book_folder_identity(target['series_name'], 'manhwa')
        for provider in _metadata_source_order(config):
            if provider == 'series_db':
                continue
            urls = [_metadata_cover_url(item.get('cover')) for item in choices
                    if isinstance(item, dict) and item.get('source') == provider and item.get('cover')]
            # Older matches do not retain alternative cover URLs. A stored
            # Naver comic link is still usable after checking its actual title.
            # Never issue extra Ridi detail requests for cover-quality fallback.
            if not urls and provider == 'naver':
                link = _source_link(target.get('link'), provider)
                if link and urlparse(link).path.startswith('/comic/'):
                    details = _remote_fetch_metadata(link, provider)
                    if (not details.get('_fetch_error') and details.get('cover')
                            and _metadata_title_matches(query, details.get('title'))):
                        urls.append(_metadata_cover_url(details['cover']))
            for url in dict.fromkeys(urls):
                if not url or url in seen:
                    continue
                seen.add(url)
                w, h = _metadata_cover_size(url)
                if w >= best[2] and h >= best[3] and w < h and w * h > best[2] * best[3]:
                    best = (url, provider, w, h)
                    if w >= 400 and h >= 600:
                        return url, provider
                if len(seen) >= 4:
                    return best[:2]
        return best[:2]

    def _apply_metadata(self, gateway, book_id, item_data, config, fields=None, manual=False,
                        preserve_existing=False):
        from . import ridi_http
        if collection_history.priority_failed.get():
            return False, '우선 제공처 조회 실패로 적용을 보류했습니다. 기존 메타데이터는 유지됩니다.'
        if ('ridi' in _metadata_source_order(config)
                and ridi_http.cooling_down()):
            return False, '리디 요청 제한 대기 중이므로 자동 적용을 보류했습니다. 기존 메타데이터는 유지됩니다.'
        if item_data.get('metadata_deferred'):
            return False, '우선 제공처 조회가 제한되어 기존 메타데이터를 유지했습니다. 잠시 후 다시 시도해 주세요.'
        localized_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
        artist_sql = _optional_column_sql(gateway, 'books', 'b', 'cover_artist')
        translator_sql = _optional_column_sql(gateway, 'books', 'b', 'translator')
        cover_updated_sql = _optional_column_sql(gateway, 'books', 'b', 'cover_updated_at')
        volume_sql = _optional_column_sql(gateway, 'books', 'b', 'document_volume_index')
        count_sql = _optional_column_sql(gateway, 'books', 'b', 'document_volume_count')
        target = gateway.fetch_one(
            'SELECT b.id, b.series_name, b.library_id, b.file_path, b.cover_image, b.metadata_locked, b.author, b.isbn, '
            'b.publisher, b.summary, b.link, b.genre, b.tags, b.release_date, b.title_alias, '
            + volume_sql + ' AS volume_index, ' + count_sql + ' AS volume_count, '
            + localized_sql + ' AS localized_series, ' + artist_sql + ' AS cover_artist, '
            + translator_sql + ' AS translator '
            'FROM books b WHERE b.id = ? AND COALESCE(b.is_deleted, 0) = 0',
            (book_id,))
        if not target:
            return False, '도서를 찾을 수 없습니다.'
        library_kind_sql = _optional_column_sql(gateway, 'libraries', 'l', 'content_kind')
        library_row = gateway.fetch_one(
            'SELECT ' + library_kind_sql + ' AS content_kind FROM libraries l WHERE l.id = ?',
            (target['library_id'],)) or {}
        content_kind = library_row.get('content_kind') or 'unspecified'
        item_source = str(item_data.get('source') or '').strip().casefold()
        raw_metadata = dict(item_data.get('metadata') or item_data)
        cover_fetch_error = raw_metadata.get('_fetch_error')
        remote_cover_by_volume = {}
        remote_cover_by_title = {}
        release_dates_by_volume = dict(item_data.get('release_dates_by_volume') or {})
        local_metadata = {}
        if manual and item_source in METADATA_SOURCES and item_source != 'series_db':
            # A remote result can identify the work, but Series.db is the
            # local authority for the original title and its stored links.
            # Combine those values before the selected provider is fetched so
            # they survive the normal field-priority and cleaning steps.
            local_metadata = self._manual_series_db_metadata(
                target.get('series_name') or '', content_kind,
                original_title=(target.get('localized_series')
                                or raw_metadata.get('localized_series') or ''))
            if local_metadata.get('localized_series'):
                raw_metadata['localized_series'] = local_metadata['localized_series']
            if local_metadata.get('link'):
                raw_metadata['link'] = _join_links(
                    local_metadata.get('link'), raw_metadata.get('link'), item_data.get('url'))
            if local_metadata.get('publication_status') == '1':
                raw_metadata['publication_status'] = '1'
        metadata = _metadata_clean(raw_metadata)
        if item_source == 'yes24' and (not metadata.get('summary') or not metadata.get('tags')):
            details = _yes24_public_metadata(_yes24_candidate_item_id(item_data))
            for field in ('summary', 'tags'):
                if details.get(field) and not metadata.get(field):
                    metadata[field] = details[field]
        if item_source == 'series_db':
            # A manual Series.db result may still contain legacy top-level fields
            # from a cached browser response. Never use those to rename a series.
            series_db_status = str(metadata.get('publication_status') or '').strip()
            metadata = {
                key: value for key, value in metadata.items()
                if key in {'localized_series', 'link', 'cover'}
            }
            if series_db_status == '1':
                metadata['publication_status'] = '1'
        if item_data.get('url') and item_data.get('source') in ('ridi', 'naver', 'kyobo'):
            fetched = _remote_fetch_metadata(item_data.get('url'), item_data.get('source'))
            if item_source == 'ridi' and fetched.get('_fetch_error'):
                return False, '리디 상세 조회에 실패하여 기존 메타데이터를 유지했습니다. 잠시 후 다시 시도해 주세요.'
            cover_fetch_error = fetched.get('_fetch_error')
            if item_source == 'ridi':
                if isinstance(fetched.get('cover_by_volume'), dict):
                    remote_cover_by_volume.update(fetched['cover_by_volume'])
                if isinstance(fetched.get('cover_by_title'), dict):
                    remote_cover_by_title.update(fetched['cover_by_title'])
                if isinstance(fetched.get('release_dates_by_volume'), dict):
                    release_dates_by_volume.update(fetched['release_dates_by_volume'])
            identity = self._series_db_remote_identity(
                item_data, fetched, content_kind)
            if identity.get('localized_series'):
                fetched['localized_series'] = identity['localized_series']
            if identity.get('link'):
                fetched['link'] = _join_links(identity['link'], fetched.get('link'))
            if item_source == 'kyobo':
                metadata.update({key: value for key, value in fetched.items() if value})
            if item_source == 'ridi':
                fetched = _merge_ridi_role_metadata(fetched, metadata)
            else:
                fetched.update(metadata)
            if identity.get('localized_series'):
                fetched['localized_series'] = identity['localized_series']
            if identity.get('link'):
                fetched['link'] = _join_links(identity['link'], fetched.get('link'))
            metadata = fetched
            metadata = _metadata_clean(metadata)
        if local_metadata.get('publication_status') == '1':
            metadata['publication_status'] = '1'
        metadata = _metadata_apply_conversions(metadata, config)
        metadata = _metadata_clean(metadata)
        genre_rules = _metadata_value_map(config.get('metadata_genre_map'))
        publisher_rules = _metadata_value_map(config.get('metadata_publisher_map'))
        requested_fields = fields or item_data.get('fields')
        selected = set(_metadata_field_selection(config, requested_fields))
        # Translator is a distinct author credit. If a provider returns it,
        # persist it even when the older saved field list predates this field.
        if metadata.get('translator'):
            selected.add('translator')
        if manual and not requested_fields:
            # Manual application is an explicit administrator action, so keep
            # the provider introduction available unless the caller supplied
            # an explicit field list.
            selected.add('summary')
        if manual and local_metadata:
            # Local identity fields are part of a manual match even when the
            # optional automatic-field list omitted them.
            selected.update({'localized_series', 'link'})
            if local_metadata.get('publication_status') == '1':
                selected.add('publication_status')
        overwrite = (
            not preserve_existing and (
                _metadata_overwrite_enabled(config, content_kind)
                or (manual and _metadata_manual_overwrite_enabled(config))
            )
        )
        cover_overwrite = _metadata_cover_overwrite_enabled(config, content_kind, overwrite)
        values = {}
        # A saved publisher conversion also normalizes an existing publisher.
        # This is a rename rule, so it must work when metadata overwrite is off.
        existing_publisher = str(target.get('publisher') or '').strip()
        converted_publisher = _metadata_convert_terms(existing_publisher, publisher_rules)
        if 'publisher' in selected and converted_publisher != existing_publisher:
            values['publisher'] = converted_publisher
        mapping = {
            'author': 'author', 'publisher': 'publisher', 'summary': 'summary', 'genre': 'genre',
            'tags': 'tags', 'release_date': 'release_date', 'isbn': 'isbn', 'link': 'link',
        }
        for source, column in mapping.items():
            value = str(metadata.get(source) or '').strip()
            if source == 'isbn':
                existing_isbn = str(target.get(column) or '').strip()
                if _metadata_is_placeholder_isbn(value):
                    value = ''
                if _metadata_is_placeholder_isbn(existing_isbn):
                    # A provider's all-zero ISBN is a sentinel, not a book
                    # identifier. Replace it with a valid ISBN if available,
                    # otherwise clear it. Do not fill an unselected field.
                    values[column] = value if source in selected else ''
                    continue
            if source not in selected:
                continue
            if not value:
                continue
            if source == 'release_date' and release_dates_by_volume and content_kind == 'novel':
                # The representative Ridi page's date belongs to one volume.
                # Apply the dated series list to each local volume below.
                continue
            if source == 'link':
                raw_existing = str(target.get(column) or '').strip()
                existing = _join_links(raw_existing)
                merged_link = _join_links(value) if overwrite else _replace_provider_links(existing, value)
                if merged_link and merged_link != raw_existing:
                    values[column] = merged_link
                continue
            existing_value = str(target.get(column) or '').strip()
            if source == 'summary':
                if (not overwrite and existing_value and _summary_image_tags(value)
                        and not _summary_image_tags(existing_value)):
                    value = _summary_preserve_images(value, existing_value)
                else:
                    value = _summary_preserve_images(existing_value, value)
            if source == 'tags' and existing_value:
                # Tags remain additive even when overwrite is enabled for
                # scalar metadata. Preserve unrelated ComicInfo and user tags.
                cleaned_tags = (
                    _metadata_remove_terms(existing_value, metadata.get('genre'))
                    if metadata.get('genre') else existing_value
                )
                merged_tags = _join_terms([cleaned_tags, value])
                if merged_tags != existing_value:
                    values[column] = merged_tags
                continue
            if preserve_existing and existing_value:
                if source == 'summary' and _summary_image_tags(value) and not _summary_image_tags(existing_value):
                    values[column] = _summary_preserve_images(value, existing_value)
                if source == 'genre':
                    # A confirmed adult-only flag is a missing marker, even
                    # when ComicInfo already supplied the other genre terms.
                    replacement = _merge_preserving_genres(
                        value, existing_value, genre_rules)
                    if replacement != existing_value:
                        values[column] = replacement
                continue
            if source == 'author' and 'cover_artist' in selected:
                cleaned_author = (
                    _metadata_remove_terms(value, metadata.get('cover_artist'))
                    if overwrite else
                    _metadata_author_cleanup(
                        existing_value, value, metadata.get('cover_artist'))
                )
                if cleaned_author and cleaned_author != existing_value:
                    values[column] = cleaned_author
                    continue
            if source == 'genre' and existing_value:
                # Automatic metadata follows the configured provider priority
                # and only fills an empty genre. Explicit overwrite can replace
                # it; manual application retains its established merge behavior.
                if not overwrite and not manual:
                    continue
                replacement = _merge_converted_genres(
                    value, existing_value, genre_rules, overwrite)
                if replacement != existing_value:
                    values[column] = replacement
                continue
            if overwrite or not existing_value or (
                column == 'summary' and _summary_should_refresh(existing_value, value)
            ):
                values[column] = value
        if 'tags' in selected:
            clean_tags = _metadata_content_tags(
                _join_terms([target.get('tags'), metadata.get('tags')]), target, metadata)
            if clean_tags != str(target.get('tags') or ''):
                values['tags'] = clean_tags
            else:
                values.pop('tags', None)
        optional = {
            'localized_series': _optional_column_sql(gateway, 'books', 'b', 'localized_series') != 'NULL',
            'cover_artist': _optional_column_sql(gateway, 'books', 'b', 'cover_artist') != 'NULL',
            'translator': _optional_column_sql(gateway, 'books', 'b', 'translator') != 'NULL',
        }
        if 'localized_series' in selected and optional['localized_series']:
            value = str(metadata.get('localized_series') or '').strip()
            if value and (overwrite or not str(target.get('localized_series') or '').strip()):
                values['localized_series'] = value
        if 'cover_artist' in selected and optional['cover_artist']:
            value = str(metadata.get('cover_artist') or '').strip()
            existing_artist = str(target.get('cover_artist') or '').strip()
            refreshed_artist = _metadata_artist_refresh(existing_artist, value)
            if value and (overwrite or not existing_artist
                          or (not preserve_existing and refreshed_artist)):
                values['cover_artist'] = value
        if 'translator' in selected and optional['translator']:
            value = str(metadata.get('translator') or '').strip()
            existing_translator = str(target.get('translator') or '').strip()
            if value and (overwrite or not existing_translator):
                values['translator'] = value

        if 'title' in selected and metadata.get('title'):
            raw_title_alias = str(target.get('title_alias') or '').strip()
            clean_title_alias = _metadata_title(raw_title_alias)
            # The provider title is a series title.  It must not replace the
            # per-file title/alias, because Comic Book Butler keeps the
            # filename-derived volume title (for example, ``01권 (한정판)``).
            # Clean an old description-suffixed alias when one is present.
            if raw_title_alias and clean_title_alias != raw_title_alias:
                values['title_alias'] = clean_title_alias
        if values:
            sets = ', '.join(f'{column} = ?' for column in values)
            params = list(values.values())
            gateway.execute(f'UPDATE books SET {sets} WHERE id = ?', (*params, book_id))

        # Series metadata is shared by all volumes, but locked rows are left intact.
        series_rows = gateway.fetch_all(
            'SELECT id, title, title_alias, file_path, cover_image, metadata_locked, link, '
            + volume_sql + ' AS volume_index, ' + count_sql + ' AS volume_count '
            'FROM books b WHERE series_name = ? AND library_id = ? '
            'AND COALESCE(is_deleted, 0) = 0 ORDER BY id', (target['series_name'], target['library_id']))
        volume_series = content_kind == 'novel' and any(
            _row_explicit_volume_key(row) for row in series_rows)
        standalone = _standalone_series(series_rows, metadata)
        if standalone:
            # Ridi sets is_series_complete=0 even on a single e-book. A
            # previous scan may have persisted that as "ongoing". The
            # provider's single-work identity takes precedence here.
            for field in ('publication_status', 'publication_start_date',
                          'publication_end_date', 'total_chapters'):
                metadata.pop(field, None)
        series_link = ''
        if 'link' in selected:
            series_link = (
                _join_links(metadata.get('link'))
                if overwrite else _replace_provider_links(
                    _join_links(*(row.get('link') for row in series_rows)),
                    metadata.get('link'))
            )
            raw_target_link = str(target.get('link') or '').strip()
            if series_link and series_link != raw_target_link:
                values['link'] = series_link
        updated_ids = {book_id} if values else set()
        if series_rows and len(series_rows) > 1:
            # ``series_rows`` is ordered by database id, while the selected
            # target can be any volume (automatic collection usually starts
            # with the newest row).  Skip only that target so earlier volumes
            # receive the same metadata as later ones.
            for row in series_rows:
                if row.get('id') == target.get('id'):
                    continue
                if int(row.get('metadata_locked') or 0) == 1 and not overwrite:
                    continue
                if not values:
                    row_values = gateway.fetch_one(
                        'SELECT author, isbn, publisher, summary, link, genre, tags, release_date, title_alias, '
                        + localized_sql.replace('b.', '') + ' AS localized_series, '
                        + artist_sql.replace('b.', '') + ' AS cover_artist, '
                        + translator_sql.replace('b.', '') + ' AS translator FROM books b WHERE b.id = ?',
                        (row['id'],)) or {}
                    row_changes = {
                        column: value for column, value in metadata.items()
                        if column != 'isbn' and column in mapping and column in selected and value and
                        (column == 'link' or overwrite or not str(row_values.get(mapping[column]) or '').strip()
                         or (column == 'summary' and _summary_should_refresh(
                             row_values.get(mapping[column]), value)))
                    }
                    if 'link' in selected and metadata.get('link'):
                        raw_existing = str(row_values.get('link') or '').strip()
                        merged_link = series_link or _join_links(raw_existing, metadata.get('link'))
                        if merged_link and merged_link != raw_existing:
                            row_changes['link'] = merged_link
                    if 'genre' in selected and metadata.get('genre'):
                        raw_existing = str(row_values.get('genre') or '').strip()
                        if preserve_existing and raw_existing:
                            replacement = _merge_preserving_genres(
                                metadata['genre'], raw_existing, genre_rules)
                            if replacement and replacement != raw_existing:
                                row_changes['genre'] = replacement
                        elif not (raw_existing and not overwrite and not manual):
                            replacement = _merge_converted_genres(
                                metadata['genre'], raw_existing, genre_rules, overwrite)
                            if replacement and replacement != raw_existing:
                                row_changes['genre'] = replacement
                    if 'tags' in selected and (metadata.get('genre') or metadata.get('tags')):
                        raw_existing = str(row_values.get('tags') or '').strip()
                        cleaned_tags = (
                            _metadata_remove_terms(raw_existing, metadata.get('genre'))
                            if metadata.get('genre') else raw_existing
                        )
                        merged_tags = _metadata_content_tags(
                            _join_terms([cleaned_tags, metadata.get('tags')]), row_values, metadata)
                        if merged_tags != raw_existing:
                            row_changes['tags'] = merged_tags
                    if 'author' in selected and 'cover_artist' in selected:
                        cleaned_author = (
                            _metadata_remove_terms(metadata.get('author'), metadata.get('cover_artist'))
                            if overwrite else
                            _metadata_author_cleanup(
                                row_values.get('author'), metadata.get('author'), metadata.get('cover_artist'))
                        )
                        if cleaned_author and cleaned_author != str(row_values.get('author') or '').strip():
                            row_changes['author'] = cleaned_author
                    if 'title' in selected and metadata.get('title'):
                        raw_title_alias = str(row_values.get('title_alias') or '').strip()
                        clean_title_alias = _metadata_title(raw_title_alias)
                        if raw_title_alias and clean_title_alias != raw_title_alias:
                            row_changes['title_alias'] = clean_title_alias
                    if 'localized_series' in selected and optional['localized_series'] and metadata.get('localized_series') and (overwrite or not str(row_values.get('localized_series') or '').strip()):
                        row_changes['localized_series'] = metadata['localized_series']
                    if 'cover_artist' in selected and optional['cover_artist'] and metadata.get('cover_artist'):
                        existing_artist = str(row_values.get('cover_artist') or '').strip()
                        if overwrite or not existing_artist or _metadata_artist_refresh(existing_artist, metadata['cover_artist']):
                            row_changes['cover_artist'] = metadata['cover_artist']
                    if 'translator' in selected and optional['translator'] and metadata.get('translator'):
                        existing_translator = str(row_values.get('translator') or '').strip()
                        if overwrite or not existing_translator:
                            row_changes['translator'] = metadata['translator']
                else:
                    row_values = gateway.fetch_one(
                        'SELECT author, isbn, publisher, summary, link, genre, tags, release_date, title_alias, '
                        + localized_sql.replace('b.', '') + ' AS localized_series, '
                        + artist_sql.replace('b.', '') + ' AS cover_artist, '
                        + translator_sql.replace('b.', '') + ' AS translator FROM books b WHERE b.id = ?',
                        (row['id'],)) or {}
                    row_changes = {
                        column: value for column, value in values.items()
                        if column != 'isbn' and (column == 'link' or overwrite or not str(row_values.get(column) or '').strip()
                        or (column == 'summary' and _summary_should_refresh(
                            row_values.get(column), value)))
                    }
                    if series_link and series_link != str(row_values.get('link') or '').strip():
                        row_changes['link'] = series_link
                    if 'genre' in selected and metadata.get('genre'):
                        raw_existing = str(row_values.get('genre') or '').strip()
                        if preserve_existing and raw_existing:
                            replacement = _merge_preserving_genres(
                                metadata['genre'], raw_existing, genre_rules)
                            if replacement and replacement != raw_existing:
                                row_changes['genre'] = replacement
                        elif not (raw_existing and not overwrite and not manual):
                            replacement = _merge_converted_genres(
                                metadata['genre'], raw_existing, genre_rules, overwrite)
                            if replacement and replacement != raw_existing:
                                row_changes['genre'] = replacement
                    if 'tags' in selected and (metadata.get('genre') or metadata.get('tags')):
                        raw_existing = str(row_values.get('tags') or '').strip()
                        cleaned_tags = (
                            _metadata_remove_terms(raw_existing, metadata.get('genre'))
                            if metadata.get('genre') else raw_existing
                        )
                        merged_tags = _metadata_content_tags(
                            _join_terms([cleaned_tags, metadata.get('tags')]), row_values, metadata)
                        if merged_tags != raw_existing:
                            row_changes['tags'] = merged_tags
                    if 'author' in selected and 'cover_artist' in selected:
                        cleaned_author = (
                            _metadata_remove_terms(metadata.get('author'), metadata.get('cover_artist'))
                            if overwrite else
                            _metadata_author_cleanup(
                                row_values.get('author'), metadata.get('author'), metadata.get('cover_artist'))
                        )
                        if cleaned_author and cleaned_author != str(row_values.get('author') or '').strip():
                            row_changes['author'] = cleaned_author
                    if 'title' in selected and metadata.get('title'):
                        raw_title_alias = str(row_values.get('title_alias') or '').strip()
                        clean_title_alias = _metadata_title(raw_title_alias)
                        if raw_title_alias and clean_title_alias != raw_title_alias:
                            row_changes['title_alias'] = clean_title_alias
                    if 'cover_artist' in selected and optional['cover_artist'] and metadata.get('cover_artist'):
                        existing_artist = str(row_values.get('cover_artist') or '').strip()
                        if overwrite or not existing_artist or _metadata_artist_refresh(existing_artist, metadata['cover_artist']):
                            row_changes['cover_artist'] = metadata['cover_artist']
                    if 'translator' in selected and optional['translator'] and metadata.get('translator'):
                        existing_translator = str(row_values.get('translator') or '').strip()
                        if overwrite or not existing_translator:
                            row_changes['translator'] = metadata['translator']
                if preserve_existing:
                    # Same-work confirmation fills missing credits on every
                    # volume, including siblings of the selected book.
                    for field in ('author', 'cover_artist', 'translator'):
                        if str(row_values.get(field) or '').strip():
                            row_changes.pop(field, None)
                if 'publisher' in selected:
                    existing = str(row_values.get('publisher') or '').strip()
                    converted = _metadata_convert_terms(existing, publisher_rules)
                    if converted != existing and (not overwrite or 'publisher' not in row_changes):
                        row_changes['publisher'] = converted
                if 'summary' in row_changes:
                    current_summary = row_values.get('summary') or ''
                    incoming_summary = metadata.get('summary') or row_changes['summary']
                    if (not overwrite and current_summary and _summary_image_tags(incoming_summary)
                            and not _summary_image_tags(current_summary)):
                        row_changes['summary'] = _summary_preserve_images(incoming_summary, current_summary)
                    else:
                        row_changes['summary'] = _summary_preserve_images(current_summary, incoming_summary)
                if row_changes:
                    row_sets = ', '.join(f'{column} = ?' for column in row_changes)
                    gateway.execute(f'UPDATE books SET {row_sets} WHERE id = ?', (*row_changes.values(), row['id']))
                    updated_ids.add(row['id'])

        date_key = _series_dates_key(target['library_id'], target['series_name'])
        if standalone:
            stored_dates = _read_series_dates(gateway, date_key)
            stored_dates.update(standalone=True)
            for field in ('start', 'end', 'total_chapters', 'publication_status_label'):
                stored_dates.pop(field, None)
            gateway.set_setting(date_key, json.dumps(stored_dates, ensure_ascii=False))
            for row in series_rows:
                if int(row.get('metadata_locked') or 0) == 1 and not overwrite:
                    continue
                gateway.execute('UPDATE books SET publication_status = NULL WHERE id = ?', (row['id'],))
                updated_ids.add(row['id'])
        if any(field in selected and metadata.get(field) for field in ('publication_start_date', 'publication_end_date')) or ('publication_status' in selected and metadata.get('publication_status')):
            try:
                saved_dates = _read_series_dates(gateway, date_key)
            except (ValueError, TypeError):
                saved_dates = {}
            for field, key in [('publication_start_date', 'start'), ('publication_end_date', 'end')]:
                if field in selected and metadata.get(field) and (overwrite or not saved_dates.get(key)):
                    saved_dates[key] = metadata[field]
            if 'publication_status' in selected and metadata.get('publication_status'):
                saved_dates['publication_status_label'] = metadata.get('publication_status_label', '')
            if volume_series:
                saved_dates.pop('total_chapters', None)
            elif 'publication_status' in selected and metadata.get('total_chapters'):
                saved_dates['total_chapters'] = metadata['total_chapters']
            if saved_dates.get('start') and saved_dates.get('end') and saved_dates['start'] > saved_dates['end']:
                return False, '연재종료일이 시작일보다 빠릅니다.'
            gateway.set_setting(date_key, json.dumps(saved_dates))

        for row in series_rows:
            if int(row.get('metadata_locked') or 0) == 1 and not overwrite:
                continue
            extra = {}
            if ('release_date' in selected and volume_series and release_dates_by_volume):
                volume_date = release_dates_by_volume.get(_row_explicit_volume_key(row))
                if volume_date:
                    extra['release_date'] = volume_date
            if (item_data.get('genre_source') or item_source) == 'novelpia' and 'genre' in selected and 'tags' in selected:
                current = gateway.fetch_one('SELECT genre, tags FROM books WHERE id = ?', (row['id'],)) or {}
                terms = list(dict.fromkeys(re.split(r'[,;|\n]', _join_terms([current.get('genre'), current.get('tags'), metadata.get('genre'), metadata.get('tags')]))))
                terms = [term.strip() for term in terms if term.strip()]
                extra['genre'] = _join_terms([term for term in terms if term in NOVEL_GENRES])
                extra['tags'] = _join_terms([term for term in terms if term not in NOVEL_GENRES])
            for field in ('publication_status', 'books_lv'):
                if field not in selected or field not in metadata:
                    continue
                if _optional_column_sql(gateway, 'books', 'b', field) == 'NULL':
                    continue
                current = gateway.fetch_one(f'SELECT {field} FROM books WHERE id = ?', (row['id'],)) or {}
                existing = str(current.get(field) if current.get(field) is not None else '').strip()
                if field == 'books_lv' and existing:
                    # Scanner-imported ComicInfo/Kavita ratings are already
                    # persisted in books_lv. External metadata overwrite must
                    # not replace that embedded rating. Providers can still
                    # fill the field when the scanner left it blank.
                    continue
                if overwrite or not existing or (field == 'publication_status' and existing in {'0', '1'}):
                    extra[field] = metadata[field]
            if any(field in selected and metadata.get(field) for field in ('publication_start_date', 'publication_end_date')):
                # Do not open each CBZ during metadata application. On a remote
                # rclone mount even checking whether ComicInfo.xml exists can
                # block on archive I/O. Use scan-persisted values and filename
                # labels; if the final volume is unknown, leave its release date
                # unset rather than synchronously probing the archive.
                volume, count = _row_volume_and_count(row)
                dates = []
                if volume == 1 and 'publication_start_date' in selected and metadata.get('publication_start_date'):
                    dates.append(metadata['publication_start_date'])
                if count and volume == count and 'publication_end_date' in selected and metadata.get('publication_end_date'):
                    dates.append(metadata['publication_end_date'])
                # One release_date column cannot represent two distinct dates.
                if len(set(dates)) == 1:
                    current = gateway.fetch_one('SELECT release_date FROM books WHERE id = ?', (row['id'],)) or {}
                    if overwrite or not current.get('release_date'):
                        extra['release_date'] = dates[0]
            if extra:
                gateway.execute('UPDATE books SET ' + ', '.join(f'{key} = ?' for key in extra) + ' WHERE id = ?', (*extra.values(), row['id']))
                updated_ids.add(row['id'])

        if 'link' in selected and series_link and (overwrite or any(
                int(row.get('metadata_locked') or 0) == 0 for row in series_rows)):
            _remember_external_links(
                gateway, target['library_id'], target['series_name'], series_link)

        cover_deferred = item_data.get('cover_deferred') or cover_fetch_error
        selected_cover_source = str(item_data.get('cover_source') or item_source).strip().casefold()
        series_cover_allowed = (selected_cover_source != 'series_db'
                                or _metadata_content_kind(content_kind) == 'manhwa')
        if (_metadata_cover_enabled(config, content_kind) and 'cover' in selected
                and not cover_deferred and series_cover_allowed):
            try:
                from tools.scanner.cover import download_cover_from_url
                rows = series_rows or [target]
                webtoon = str(content_kind).casefold() == 'manhwa'
                cover_source = str(item_data.get('cover_source') or item_source).strip().casefold()
                if cover_source == 'merged':
                    cover_source = str(item_data.get('cover_source') or '').strip().casefold()
                cover_by_volume = item_data.get('cover_by_volume') or {}
                if not isinstance(cover_by_volume, dict):
                    cover_by_volume = {}
                cover_by_volume = {**remote_cover_by_volume, **cover_by_volume}
                cover_by_title = item_data.get('cover_by_title') or {}
                if not isinstance(cover_by_title, dict):
                    cover_by_title = {}
                cover_by_title = {**remote_cover_by_title, **cover_by_title}
                source_maps = item_data.get('cover_maps_by_source') or {}
                if isinstance(source_maps, dict) and source_maps:
                    # A lower-priority provider's volume map must not be used
                    # as if it belonged to the chosen cover provider.
                    selected_maps = source_maps.get(cover_source) or {}
                    cover_by_volume = selected_maps.get('cover_by_volume') or {}
                    cover_by_title = selected_maps.get('cover_by_title') or {}
                ridi_per_volume = _use_ridi_volume_covers(
                    cover_source, rows, cover_by_volume, cover_by_title)
                volume_specific_covers = _requires_volume_specific_cover(rows)
                exact_volume_matching = ridi_per_volume or volume_specific_covers
                ridi_exact_single = _use_ridi_exact_single_cover(
                    cover_source, rows, metadata.get('cover'))
                eligible = [
                    row for row in rows
                    if _metadata_cover_eligible(
                        row, webtoon, cover_overwrite,
                        source=cover_source,
                        per_volume=(exact_volume_matching or ridi_exact_single))
                ]
                if webtoon and eligible:
                    provider_cover = (cover_source, metadata.get('cover'))
                    stored_row = next((row for row in rows if
                                       '__bo_external_' in str(row.get('cover_image') or '')
                                       and _stored_cover_exists(row.get('cover_image'))), {})
                    query, _ = _metadata_book_folder_identity(target['series_name'], content_kind)
                    for candidate in self._series_db_search(query, content_kind, limit=80):
                        titles = candidate.get('_match_titles') or [candidate.get('title'), candidate.get('original_title')]
                        local_cover = (candidate.get('metadata') or candidate).get('cover')
                        if local_cover and any(_metadata_title_matches(query, title) for title in titles):
                            metadata['cover'] = local_cover
                            cover_source = 'series_db'
                            break
                    if metadata.get('cover'):
                        metadata['cover'], cover_source = self._webtoon_cover_selection(
                            target, metadata['cover'], cover_source, item_data, config, provider_cover,
                            stored_row.get('cover_image') or '')

                # Series.db only has a representative image.  Webtoon rows share
                # one stored file so a long series does not duplicate the bytes.
                shared_cover = webtoon
                if shared_cover and eligible and metadata.get('cover'):
                    shared_key = f'rabbit_plugins:series-cover:{target["library_id"]}:{_series_title_key(target["series_name"])}'
                    if cover_source == 'stored':
                        cover_path = metadata['cover']
                        saved = gateway.get_setting(_EXTERNAL_COVER_PREFIX + str(stored_row['id'])) or {}
                        try:
                            cover_source = json.loads(saved.get('value') or '{}').get('source') or ''
                        except (ValueError, TypeError):
                            cover_source = ''
                    else:
                        cover_path = download_cover_from_url(
                            shared_key, metadata['cover'], force=True, library_id=target['library_id'],
                            series_name=target['series_name'])
                    if cover_path:
                        for row in eligible:
                            applied = _commit_shared_webtoon_cover(
                                gateway, {**row, 'library_id': target['library_id']},
                                cover_path, cover_overwrite,
                                timestamp=cover_updated_sql != 'NULL')
                            if applied:
                                updated_ids.add(row['id'])
                            if applied and cover_overwrite:
                                _remember_external_cover(
                                    gateway, row['id'], cover_path,
                                    target['library_id'], content_kind, source=cover_source,
                                    file_path=row.get('file_path'))
                elif cover_source in ('ridi', 'naver') or volume_specific_covers:
                    downloaded_covers = {}
                    # Use exact cover maps for every numbered multi-volume
                    # series, regardless of the selected cover provider. A
                    # single series-level image (for example Series.db when a
                    # provider is rate limited) has no proof that it belongs to
                    # each local volume. Unmatched volumes keep their current
                    # cover instead of inheriting the representative one.
                    for row in eligible:
                        cover_url = _metadata_cover_url(_row_mapped_cover(
                            row, cover_by_volume, cover_by_title))
                        if not cover_url and not exact_volume_matching:
                            link = _source_link(row.get('link'), cover_source)
                            if link:
                                cover_url = _remote_fetch_metadata(link, cover_source).get('cover', '')
                        if (not cover_url and not exact_volume_matching
                                and row.get('id') == target.get('id')):
                            cover_url = metadata.get('cover', '')
                        if not cover_url:
                            continue
                        display_key = (cover_url, row.get('title') or row.get('file_path'))
                        cover_path = downloaded_covers.get(display_key)
                        if not cover_path:
                            cover_key = f'rabbit_plugins:url-cover:{cover_url}'
                            cover_path = download_cover_from_url(
                                cover_key, cover_url, force=cover_overwrite,
                                library_id=target['library_id'], series_name=target['series_name'],
                                book_title=row.get('title') or row.get('file_path'))
                            if cover_path:
                                downloaded_covers[display_key] = cover_path
                        if cover_path:
                            applied = _commit_external_cover(
                                gateway, row, cover_path, cover_overwrite,
                                timestamp=cover_updated_sql != 'NULL')
                            if applied and cover_overwrite:
                                _remember_external_cover(
                                    gateway, row['id'], cover_path,
                                    target['library_id'], content_kind, source=cover_source)
                elif metadata.get('cover'):
                    for row in eligible:
                        cover_key = f'rabbit_plugins:url-cover:{metadata["cover"]}'
                        cover_path = download_cover_from_url(
                            cover_key, metadata['cover'],
                            force=cover_overwrite, library_id=target['library_id'],
                            series_name=target['series_name'], book_title=row.get('title') or row.get('file_path'))
                        if cover_path:
                            applied = _commit_external_cover(
                                gateway, row, cover_path, cover_overwrite,
                                timestamp=cover_updated_sql != 'NULL')
                            if applied and cover_overwrite:
                                _remember_external_cover(
                                    gateway, row['id'], cover_path,
                                    target['library_id'], content_kind, source=cover_source)
            except Exception as error:
                print(f'[RabbitPlugins-Metadata] 표지 저장 실패: {error}')
        if manual:
            gateway.set_setting(_metadata_hold_key(target['library_id'], target['series_name']), '')
        if metadata.get('uci'):
            _remember_metadata_uci(gateway, book_id, metadata['uci'], overwrite=overwrite)
        if 'isbn' in selected and metadata.get('isbn'):
            date_key = _series_dates_key(target['library_id'], target['series_name'])
            saved_dates = _read_series_dates(gateway, date_key)
            empty_fields = set(saved_dates.get('manual_empty_fields') or ())
            if 'isbn' in empty_fields:
                empty_fields.discard('isbn')
                if empty_fields:
                    saved_dates['manual_empty_fields'] = sorted(empty_fields)
                else:
                    saved_dates.pop('manual_empty_fields', None)
                gateway.set_setting(date_key, json.dumps(saved_dates, ensure_ascii=False))
        db_type = getattr(gateway, 'db_type', None)
        if db_type in ('general', 'adult'):
            from services.series_service import SeriesService
            from utils.cover_helper import invalidate_series_cover_cache
            SeriesService.invalidate_all_books_cache(db_type)
            invalidate_series_cover_cache(
                db_type=db_type, lib_id=target['library_id'],
                series_name=target['series_name'])
        message = f'메타데이터 {len(updated_ids)}권에 적용했습니다.'
        if cover_deferred:
            message += ' 우선 제공처 조회 실패로 표지는 유지했습니다. 잠시 후 다시 적용해 주세요.'
        return True, message

    def _refresh_newly_completed_series(self, gateway, db_type, payload, config, source_order,
                                        do_refresh=True):
        """Refresh only mutable completion fields when a new final file arrives.

        The core scan hook supplies a count and the first ten titles, not book
        IDs. Newly inserted books have the highest IDs in their library, so
        inspect exactly that many rows and require an older ongoing sibling.
        """
        try:
            new_count = int(payload.get('new_books_count') or 0)
            library_id = int(payload.get('library_id') or 0)
        except (TypeError, ValueError):
            return set(), 0
        if new_count < 1 or library_id < 1:
            return set(), 0
        localized_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
        new_rows = gateway.fetch_all(
            'SELECT b.id, b.series_name, b.title, b.file_path, '
            + localized_sql + ' AS localized_series FROM books b '
            'WHERE b.library_id = ? AND COALESCE(b.is_deleted, 0) = 0 '
            'ORDER BY id DESC LIMIT ?', (library_id, new_count))
        final_series = {
            str(row.get('series_name') or '').strip() for row in new_rows
            if re.search(r'\(\s*완결\s*\)|（\s*완결\s*）',
                         os.path.basename(str(row.get('file_path') or '').replace('\\', '/')),
                         re.IGNORECASE)
            and str(row.get('series_name') or '').strip()
        }
        if not final_series:
            return set(), 0

        library = gateway.fetch_one('SELECT content_kind FROM libraries WHERE id = ?',
                                    (library_id,)) or {}
        content_kind = str(library.get('content_kind') or 'manga')
        new_ids = {row['id'] for row in new_rows}
        handled = set()
        changed = 0
        for series in sorted(final_series):
            books = gateway.fetch_all(
                'SELECT b.id, b.title, b.file_path, b.publication_status, b.tags, b.metadata_locked, '
                + localized_sql + ' AS localized_series FROM books b '
                'WHERE b.library_id = ? AND b.series_name = ? '
                'AND COALESCE(b.is_deleted, 0) = 0 ORDER BY b.id',
                (library_id, series))
            marker_ids = [row['id'] for row in new_rows if row.get('series_name') == series]
            already_handled = any((db_type, library_id, marker_id) in _COMPLETION_SCAN_MARKERS
                                  for marker_id in marker_ids)
            ongoing_sibling = any(
                row['id'] not in new_ids
                and str(row.get('publication_status') or '').strip() == '0'
                for row in books)
            if not ongoing_sibling and not already_handled:
                continue
            handled.add(series)
            if not do_refresh or already_handled:
                continue
            if any(row['id'] not in new_ids
                   and str(row.get('publication_status') or '').strip() == '0'
                   and int(row.get('metadata_locked') or 0) == 1
                   for row in books):
                print(f'[RabbitPlugins-Metadata] 완결 갱신 보류, 기존 연재 도서 잠금: {series!r}')
                continue
            for marker_id in marker_ids:
                _COMPLETION_SCAN_MARKERS.append((db_type, library_id, marker_id))
            search_title, author_hint = _metadata_book_folder_identity(series, content_kind)
            original_title = next((row.get('localized_series') for row in books
                                   if str(row.get('localized_series') or '').strip()), '')
            book_type = _metadata_book_type(
                content_kind, books[0].get('title'),
                ' '.join(os.path.basename(str(row.get('file_path') or '').replace('\\', '/'))
                         for row in books))
            candidates = self._search_metadata(
                search_title, config, db_type, content_kind, book_type,
                author_hint=author_hint, refresh=True, original_title=original_title)
            selected = self._select_auto_candidates(
                candidates, search_title, content_kind, book_type, source_order,
                author_hint=author_hint, original_title=original_title)
            if not selected:
                continue
            metadata = _metadata_clean(
                (self._merge_metadata_candidates(
                    selected, content_kind, original_title=original_title) or {}).get('metadata') or {})
            if metadata.get('publication_status') != '2':
                print(f'[RabbitPlugins-Metadata] 완결 파일 감지, 제공처 완결 미확인: {series!r}')
                continue
            end_date = metadata.get('publication_end_date') or ''
            incoming_tags = metadata.get('tags') or ''
            for row in books:
                if int(row.get('metadata_locked') or 0) == 1:
                    continue
                updates = {}
                if str(row.get('publication_status') or '').strip() != '2':
                    updates['publication_status'] = '2'
                if incoming_tags:
                    tags = _join_terms([row.get('tags'), incoming_tags])
                    if tags != str(row.get('tags') or '').strip():
                        updates['tags'] = tags
                if updates:
                    gateway.execute(
                        'UPDATE books SET ' + ', '.join(f'{field} = ?' for field in updates)
                        + ' WHERE id = ?', (*updates.values(), row['id']))
                    changed += 1
            if end_date:
                date_key = _series_dates_key(library_id, series)
                saved = _read_series_dates(gateway, date_key)
                if saved.get('end') != end_date:
                    saved['end'] = end_date
                    gateway.set_setting(date_key, json.dumps(saved, ensure_ascii=False))
                    changed += 1
            print(f'[RabbitPlugins-Metadata] 완결 갱신: series={series!r} '
                  f'end_date={end_date or "제공처 값 없음"} '
                  f'tags={bool(incoming_tags)}')
        return handled, changed

    def _auto_collect(self, db_type, payload):
        progress_callback = payload.get('_rabbit_progress_callback')

        def report_progress(event, **details):
            if callable(progress_callback):
                try:
                    progress_callback(event, **details)
                except Exception as progress_error:
                    print(f'[RabbitPlugins-Metadata] 진행 상태 보고 실패: {progress_error}')

        report_progress('started')
        has_book_scope = 'book_ids' in payload
        target_book_ids = []
        if has_book_scope:
            seen_book_ids = set()
            for raw_book_id in payload.get('book_ids') or ():
                try:
                    book_id = int(raw_book_id)
                except (TypeError, ValueError, OverflowError):
                    continue
                if book_id > 0 and book_id not in seen_book_ids:
                    seen_book_ids.add(book_id)
                    target_book_ids.append(book_id)
            if not target_book_ids:
                report_progress('clear')
                return {'rows': 0, 'processed': 0, 'matched': 0, 'updated': 0}
        config = self.get_plugin_config(db_type, {}) or {}
        gateway = self.get_db_gateway(db_type)
        library_id = payload.get('library_id')
        source_order = _metadata_source_order(config)
        selected_fields = _metadata_field_selection(config, automatic=True)
        completion_series, completion_updated = self._refresh_newly_completed_series(
            gateway, db_type, payload, config, source_order,
            do_refresh=payload.get('_rabbit_allow_overwrite', True))
        localized_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
        artist_sql = _optional_column_sql(gateway, 'books', 'b', 'cover_artist')
        translator_sql = _optional_column_sql(gateway, 'books', 'b', 'translator')
        scoped_start_date_check = (
            has_book_scope and 'publication_start_date' in selected_fields
        )
        missing_condition = _metadata_missing_condition(
            selected_fields, artist_sql, localized_sql, translator_sql)
        missing_without_isbn = _metadata_missing_condition(
            selected_fields, artist_sql, localized_sql, translator_sql,
            ignored_fields={'isbn'})
        overwrite_kinds = (
            _metadata_overwrite_kinds(config)
            if payload.get('_rabbit_allow_overwrite', True) else set()
        )
        # Publication dates live in per-series plugin settings, not in the
        # books row. For a just-scanned scope, fetch only those scanned IDs
        # and check the saved start date below alongside ordinary DB fields.
        # This lets a blank start date trigger collection even when ISBN and
        # the other book columns are already populated.
        candidate_missing_condition = '1 = 1' if scoped_start_date_check else missing_condition
        target_conditions = [
            f'(COALESCE(b.metadata_locked, 0) = 0 AND ({candidate_missing_condition}))'
        ]
        query_params = [library_id] if library_id else []
        if overwrite_kinds is None:
            target_conditions.append('1 = 1')
        elif overwrite_kinds:
            placeholders = ','.join('?' for _ in sorted(overwrite_kinds))
            target_conditions.append(
                f'COALESCE(NULLIF(l.content_kind, ""), "unspecified") IN ({placeholders})')
            query_params.extend(sorted(overwrite_kinds))
        book_scope_sql = ''
        if has_book_scope:
            placeholders = ','.join('?' for _ in target_book_ids)
            book_scope_sql = f'AND b.id IN ({placeholders}) '
            query_params.extend(target_book_ids)
        query = (
            'SELECT b.id, b.series_name, b.title, b.title_alias, b.file_path, b.file_format, '
            'b.file_mtime, b.file_size, b.link, b.library_id, b.author, '
            'l.content_kind AS _content_kind, '
            + localized_sql + ' AS localized_series, '
            f'CASE WHEN ({missing_condition}) THEN 1 ELSE 0 END AS _metadata_missing, '
            f'CASE WHEN ({missing_without_isbn}) THEN 1 ELSE 0 END AS _metadata_missing_without_isbn '
            'FROM books b '
            'LEFT JOIN libraries l ON l.id = b.library_id '
            'WHERE COALESCE(b.is_deleted, 0) = 0 '
            + ('AND b.library_id = ? ' if library_id else '') +
            'AND (' + ' OR '.join(target_conditions) + ') '
            + book_scope_sql +
            'ORDER BY b.id DESC LIMIT 80'
        )
        rows = gateway.fetch_all(query, tuple(query_params))
        date_state = {}
        eligible_rows = []
        for row in rows:
            item_series = str(row.get('series_name') or row.get('title') or '').strip()
            date_key = (row.get('library_id'), item_series)
            other_missing = bool(row.get('_metadata_missing_without_isbn'))
            content_kind = str(row.get('_content_kind') or 'unspecified').strip().casefold()
            should_check_manual_empty = (
                scoped_start_date_check
                or (row.get('_metadata_missing') and not other_missing)
            )
            saved_dates = {}
            if should_check_manual_empty:
                if date_key not in date_state:
                    date_state[date_key] = _read_series_dates(
                        gateway, _series_dates_key(date_key[0], date_key[1]))
                saved_dates = date_state[date_key]
            manual_empty = set(saved_dates.get('manual_empty_fields') or ())
            start_missing = scoped_start_date_check and not _metadata_date(
                saved_dates.get('start'))
            isbn_only_missing = bool(row.get('_metadata_missing')) and not other_missing
            if ('isbn' in manual_empty and isbn_only_missing and not start_missing):
                # An administrator explicitly cleared ISBN. Do not repeatedly
                # search the same title (and recreate an author-conflict hold)
                # when ISBN is the only missing field, even if automatic
                # overwrite is enabled for this library type.
                continue
            if scoped_start_date_check:
                if row.get('_metadata_missing') or start_missing:
                    eligible_rows.append(row)
            else:
                eligible_rows.append(row)
        rows = eligible_rows
        print(f'[RabbitPlugins-Metadata] runtime=metadata-v19-overwrite-internal pid={os.getpid()} 자동 수집 대상={len(rows)}권 '
              f'db={db_type} library_id={library_id or "all"} '
              f'sources={",".join(source_order)} fields={",".join(selected_fields)}')
        series_files = {}
        for item in rows:
            item_series = str(item.get('series_name') or item.get('title') or '').strip()
            item_key = (item_series.casefold(), item.get('library_id'))
            if item_series:
                series_files.setdefault(item_key, []).append(str(item.get('file_path') or ''))
        total_series = len({
            (str(row.get('series_name') or row.get('title') or '').strip().casefold(), row.get('library_id'))
            for row in rows
            if str(row.get('series_name') or row.get('title') or '').strip()
            and str(row.get('series_name') or row.get('title') or '').strip() not in completion_series
        })
        report_progress('progress', completed=0, total=total_series, matched=0, updated=0)
        seen = set()
        processed = 0
        matched = 0
        updated = 0
        for row in rows:
            series = str(row.get('series_name') or row.get('title') or '').strip()
            key = (series.casefold(), row.get('library_id'))
            if not series or key in seen or series in completion_series:
                continue
            seen.add(key)
            files = gateway.fetch_all(
                'SELECT id, file_path, file_size, file_mtime, title FROM books '
                'WHERE library_id = ? AND series_name = ? AND COALESCE(is_deleted, 0) = 0 ORDER BY id',
                (row['library_id'], series))
            signature = collection_history.fingerprint(
                files or [{'id': row['id'], 'file_path': row.get('file_path'),
                           'file_size': row.get('file_size'), 'file_mtime': row.get('file_mtime')}],
                config, row.get('_content_kind'))
            with collection_history.attempt(
                    gateway, db_type, row['library_id'], series, signature, fcntl,
                    book_id=row['id'], config=config) as history:
                if history is None:
                    processed += 1
                    report_progress('progress', completed=processed, total=total_series,
                                    matched=matched, updated=updated)
                    report_progress('item_result', book_id=row['id'], title=series,
                                    status='skipped', reason='변경 없는 수집 이력 또는 진행 중인 작업 재사용')
                    continue
                processed += 1
                report_progress('item_started', book_id=row['id'], title=series,
                                sources=','.join(source_order))
                content_kind = 'manga'
                try:
                    library = gateway.fetch_one('SELECT content_kind FROM libraries WHERE id = ?', (row['library_id'],))
                    content_kind = str((library or {}).get('content_kind') or 'manga')
                except Exception:
                    pass
                book_type = _metadata_book_type(
                    content_kind,
                    row.get('title'),
                    ' '.join(
                        os.path.basename(str(path).replace('\\', '/'))
                        for path in series_files.get(key, [])
                    ),
                )
                search_title, author_hint = _metadata_book_folder_identity(series, content_kind)
                # The scanner has already persisted ComicInfo's writer as books.author.
                # Reopening every CBZ here makes each scan completion perform duplicate
                # remote archive I/O, even when the embedded metadata has not changed.
                file_author = str(row.get('author') or '').strip()
                ebook_code = next(
                    (
                        code for code in (
                            _metadata_ebook_code(path)
                            for path in series_files.get(key, [])
                        ) if code
                    ),
                    _metadata_ebook_code(series),
                )
                linked = None
                if 'ridi' in source_order and _source_link(row.get('link'), 'ridi'):
                    url = _source_link(row.get('link'), 'ridi')
                    remote = _remote_fetch_metadata(url, 'ridi')
                    if remote.get('_fetch_error'):
                        report_progress('item_result', book_id=row['id'], title=series,
                                        status='skipped', reason='기존 리디 링크 조회 실패; 재검색하지 않고 재시도 대기')
                        report_progress('progress', completed=processed, total=total_series,
                                        matched=matched, updated=updated)
                        continue
                    if not remote.get('_fetch_error') and _metadata_title_matches(search_title, remote.get('title')):
                        linked = {'source': 'ridi', 'title': remote['title'],
                                  'author': remote.get('author', ''), 'url': url, 'link': url,
                                  'metadata': remote, '_metadata_fetched': True}
                    elif not remote.get('_fetch_error'):
                        linked = _ridi_linked_volume_candidate(search_title, row.get('link'))
                search_config = config
                if linked:
                    search_config = {**config, 'metadata_sources': ','.join(
                        source for source in source_order if source != 'ridi')}
                candidates = self._search_metadata(
                    search_title, search_config, db_type, content_kind, book_type,
                    ebook_code=ebook_code, author_hint=author_hint,
                    yes24_edition=_yes24_local_edition(series_files.get(key, ())),
                    original_title=row.get('localized_series')) if not linked or any(
                        source != 'ridi' for source in source_order) else []
                if collection_history.priority_failed.get():
                    report_progress('item_result', book_id=row['id'], title=series,
                                    status='skipped', reason='우선 제공처 조회 실패로 전체 적용 보류')
                    continue
                if linked:
                    candidates.append(linked)
                if 'ridi' in source_order and not any(item.get('source') == 'ridi' for item in candidates):
                    linked_ridi = _ridi_linked_volume_candidate(search_title, row.get('link'))
                    if linked_ridi and (not file_author or _metadata_author_matches(
                            file_author, _metadata_candidate_author(linked_ridi))):
                        candidates.append(linked_ridi)
                        if file_author and not author_hint:
                            author_hint = file_author
                diagnostics = []
                selected_candidates = self._select_auto_candidates(
                    candidates,
                    search_title,
                    content_kind,
                    book_type,
                    _metadata_source_order(config),
                    author_hint=author_hint,
                    diagnostics=diagnostics,
                    original_title=row.get('localized_series'),
                )
                hold_key = _metadata_hold_key(row['library_id'], series)
                if diagnostics:
                    previous_hold = _read_metadata_hold(gateway, row['library_id'], series)
                    hold = {
                        **diagnostics[0],
                        'checked_at': datetime.now().isoformat(timespec='seconds'),
                        'book_id': int(row['id']),
                        'library_id': row['library_id'],
                        'series_name': series,
                        'book_count': len(series_files.get(key, [])),
                    }
                    if previous_hold.get('candidates') == hold.get('candidates'):
                        hold['checked_at'] = previous_hold.get('checked_at') or hold['checked_at']
                    gateway.set_setting(hold_key, json.dumps(hold, ensure_ascii=False))
                elif _read_metadata_hold(gateway, row['library_id'], series):
                    gateway.set_setting(hold_key, '')
                if selected_candidates:
                    matched += 1
                    selected = self._merge_metadata_candidates(
                        selected_candidates, content_kind,
                        original_title=row.get('localized_series'))
                    applied, message = self._apply_metadata(
                        gateway, row['id'], selected, config, fields=selected_fields)
                    history['status'] = 'applied' if applied else 'retry'
                    if applied:
                        updated += 1
                    selected_sources = ','.join(
                        str(item.get('source') or '').strip() for item in selected_candidates)
                    print(f'[RabbitPlugins-Metadata] series={series!r} query={search_title!r} '
                          f'author_hint={author_hint!r} ebook_code={ebook_code or "없음"} '
                          f'sources={selected_sources} '
                          f'applied={applied} message={message}')
                    report_progress('item_result', book_id=row['id'], title=series,
                                    status='applied' if applied else 'skipped',
                                    sources=selected_sources, reason=message or '')
                else:
                    history['status'] = 'hold' if diagnostics else 'no_match'
                    search_query = _metadata_search_query(search_title, config)
                    print(f'[RabbitPlugins-Metadata] series={series!r} 결과 없음 '
                          f'query={search_query!r} author_hint={author_hint!r} '
                          f'ebook_code={ebook_code or "없음"} '
                          f'content_kind={content_kind!r} '
                          f'book_type={book_type!r}')
                    report_progress('item_result', book_id=row['id'], title=series,
                                    status='not_matched', sources=','.join(source_order),
                                    reason='자동 적용 조건에 맞는 후보 없음' if not diagnostics else
                                    str(diagnostics[0].get('message') or diagnostics[0].get('reason') or '후보 검증 조건으로 자동 적용 보류'))
                report_progress(
                    'progress', completed=processed, total=total_series,
                    matched=matched, updated=updated)
        if total_series == 0 and completion_updated == 0:
            # Avoid leaving a completed 0/0 activity for a scan that had
            # nothing eligible for automatic metadata collection.
            report_progress('clear')
        return {
            'rows': len(rows), 'processed': processed,
            'matched': matched, 'updated': updated + completion_updated,
        }

    def _confirm_same_work(self, db_type, book_id, automatic=False):
        try:
            book_id = int(book_id)
        except (TypeError, ValueError):
            return {'success': False, 'error': '확정할 도서를 선택해 주세요.'}
        gateway = self.get_db_gateway(db_type or 'general')
        localized_sql = _optional_column_sql(
            gateway, 'books', 'b', 'localized_series')
        target = gateway.fetch_one(
            'SELECT b.id, b.series_name, b.library_id, b.title, b.file_path, '
            + localized_sql + ' AS localized_series FROM books b '
            'WHERE id = ? AND COALESCE(is_deleted, 0) = 0', (book_id,))
        if not target:
            return {'success': False, 'error': '도서를 찾을 수 없습니다.'}
        hold = _read_metadata_hold(gateway, target['library_id'], target['series_name'])
        expected = hold.get('candidates') or []
        if not 2 <= len(expected) <= 12 or not all(
                isinstance(item, dict) and item.get('source') in METADATA_SOURCES
                and item.get('title') and item.get('author') for item in expected):
            return {'success': False, 'error': '확인할 후보가 없습니다. 다시 스캔해 주세요.'}
        config = self.get_plugin_config(db_type or 'general', {}) or {}
        if automatic:
            from .deferred_metadata import distinct_sources
            if not distinct_sources(expected, METADATA_SOURCES):
                return {'success': False, 'error': '제공처별 단일 후보만 자동 확정합니다.'}
            locked = gateway.fetch_one('SELECT metadata_locked FROM books WHERE id = ?', (book_id,)) or {}
            if locked.get('metadata_locked'):
                return {'success': False, 'error': '잠긴 메타데이터입니다.'}
        sources = {item['source'] for item in expected}
        # A hold is a saved set of candidates the administrator has already
        # reviewed. Keep its providers available even if settings changed
        # after the hold was created; current priority still determines the
        # merge order, with the saved order as a fallback.
        order = [source for source in _metadata_source_order(config) if source in sources]
        saved_order = list(dict.fromkeys(item['source'] for item in expected))
        order.extend(source for source in saved_order if source not in order)
        kind_sql = _optional_column_sql(gateway, 'libraries', 'l', 'content_kind')
        library = gateway.fetch_one(
            'SELECT ' + kind_sql + ' AS content_kind FROM libraries l WHERE l.id = ?',
            (target['library_id'],)) or {}
        content_kind = str(library.get('content_kind') or 'manga')
        book_type = _metadata_book_type(
            content_kind, target.get('title'), target.get('file_path'))
        search_config = {**config, 'metadata_sources': ','.join(order)}
        try:
            fresh = self._search_metadata(
                str(hold.get('query') or target['series_name']), search_config,
                db_type, content_kind, book_type, manual=False,
                ebook_code=_metadata_ebook_code(target.get('file_path')),
                yes24_edition=_yes24_local_edition([target.get('file_path')]),
                original_title=target.get('localized_series'))
        except Exception as error:
            # Search is only a metadata refresh here. The saved hold remains
            # the administrator's explicit selection if a provider is down.
            print('[RabbitPlugins-Metadata] 보류 후보 최신 정보 조회 실패: '
                  f'{type(error).__name__}: {error}')
            fresh = []
            if automatic:
                return {'success': False, 'error': '제공처 조회 실패로 재시도 대기 중입니다.'}

        if automatic and (collection_history.fetch_failed.get() or collection_history.priority_failed.get()):
            return {'success': False, 'error': '제공처 조회 실패로 재시도 대기 중입니다.'}

        def matches_held_identity(held, item):
            if str(item.get('source') or '').casefold() != str(
                    held.get('source') or '').casefold():
                return False
            held_url = str(held.get('url') or '').strip()
            if held_url:
                return str(item.get('url') or '').strip() == held_url
            held_title = unicodedata.normalize(
                'NFKC', str(held.get('title') or '')).strip().casefold()
            item_title = unicodedata.normalize(
                'NFKC', str(item.get('title') or '')).strip().casefold()
            return bool(held_title) and item_title == held_title

        selected = []
        for held in expected:
            # Prefer a refreshed result only when it is still the exact
            # provider product the administrator saw. If the search now
            # returns a different result, use the saved candidate instead
            # of rejecting the explicit "same work" decision.
            match = next((item for item in fresh
                if matches_held_identity(held, item)), None)
            if automatic and not match:
                return {'success': False, 'error': '저장된 후보를 최신 검색에서 확인하지 못해 재시도 대기 중입니다.'}
            candidate = {**(match or {}), **held}
            refreshed_metadata = (match or {}).get('metadata') or {}
            saved_metadata = held.get('metadata') or {}
            metadata = dict(refreshed_metadata) if isinstance(refreshed_metadata, dict) else {}
            if isinstance(saved_metadata, dict):
                metadata.update(saved_metadata)
            source = str(held.get('source') or '')
            url = str(held.get('url') or '').strip()
            if url and source in ('ridi', 'naver', 'kyobo'):
                details = _remote_fetch_metadata(url, source)
                if automatic and details.get('_fetch_error'):
                    return {'success': False, 'error': '후보 상세 조회 실패로 재시도 대기 중입니다.'}
                if source == 'ridi':
                    # Preserve Ridi's role-specific credits. A search card
                    # may flatten writers and visual contributors together.
                    metadata = _merge_ridi_role_metadata(details, metadata)
                else:
                    metadata = {
                        **metadata,
                        **{key: value for key, value in details.items() if value},
                    }
                candidate['_metadata_fetched'] = True
            elif match and (match.get('_metadata_fetched') or metadata):
                candidate['_metadata_fetched'] = bool(match.get('_metadata_fetched'))
            if metadata:
                candidate['metadata'] = metadata
            selected.append(candidate)
        if automatic and (collection_history.fetch_failed.get() or collection_history.priority_failed.get()):
            return {'success': False, 'error': '후보 상세 조회 실패로 재시도 대기 중입니다.'}
        selected.sort(key=lambda item: order.index(item['source']))
        merged = self._merge_metadata_candidates(
            selected, content_kind, original_title=target.get('localized_series'))
        applied, message = self._apply_metadata(
            gateway, book_id, merged, config, manual=True,
            preserve_existing=True)
        result = {'success': applied, 'message': message}
        if not applied:
            result['error'] = message
            retryable = bool(
                collection_history.priority_failed.get()
                or collection_history.fetch_failed.get()
                or '요청 제한 대기 중' in str(message or '')
            )
            if retryable:
                retry_message = (
                    '우선 제공처 조회가 일시 지연되어 적용을 보류했습니다. '
                    '기존 메타데이터와 보류 항목은 유지했습니다. 잠시 후 다시 시도해 주세요.'
                )
                result.update({
                    'error': retry_message,
                    'message': retry_message,
                    'retryable': True,
                    'error_code': 'provider_deferred',
                })
        return result

    def _queue_auto_collect(self, db_type, payload):
        config = self.get_plugin_config(db_type, {}) or {}
        if not _config_bool(config.get('metadata_auto_enabled'), False):
            print(f'[RabbitPlugins-Metadata] 자동 수집 건너뜀 db={db_type}: '
                  '설정이 꺼져 있습니다.')
            return {'success': True, 'skipped': True, 'message': '자동 메타데이터 수집이 꺼져 있습니다.'}
        if db_type not in ('general', 'adult'):
            print(f'[RabbitPlugins-Metadata] 자동 수집 건너뜀 db={db_type}: '
                  '일반/성인 서재가 아닙니다.')
            return {'success': True, 'skipped': True, 'message': '도서 서재만 자동 수집합니다.'}
        app = None
        if has_request_context():
            try:
                from flask import current_app
                app = current_app._get_current_object()
            except Exception:
                app = None

        # The scanner already calls plugin hooks from its event worker.  The
        # previous implementation created a second daemon thread here, so a
        # container restart or worker teardown could silently discard the
        # actual collection after the hook had reported success.  Run the
        # bounded operation in this hook instead and serialize overlapping
        # new-book/completion events with one process lock.
        try:
            with _AUTO_COLLECT_LOCK:
                if app is not None:
                    with app.app_context():
                        stats = self._auto_collect(db_type, dict(payload or {}))
                else:
                    stats = self._auto_collect(db_type, dict(payload or {}))
                if payload.get('_rabbit_allow_overwrite') and not payload.get('book_ids'):
                    stats['links_restored'] = _reconcile_external_links(
                        self, db_type, payload.get('library_id'))
                callback = payload.get('_rabbit_progress_callback')
                if callable(callback):
                    callback('completed', **stats)
            return {
                'success': True,
                'completed': True,
                'stats': stats,
                'message': '메타데이터 자동 수집을 완료했습니다.',
            }
        except Exception as error:
            callback = payload.get('_rabbit_progress_callback')
            if callable(callback):
                try:
                    callback('failed')
                except Exception:
                    pass
            print(f'[RabbitPlugins-Metadata] 자동 수집 실패 db={db_type}: '
                  f'{type(error).__name__}: {error}')
            return {'success': False, 'error': str(error), 'message': '메타데이터 자동 수집에 실패했습니다.'}

    def on_scan_new_books_detected(self, db_type, payload):
        # The scan-completed hook runs for new and existing books alike. Keep
        # collection there so each scan creates only one metadata search pass.
        return {
            'success': True,
            'skipped': True,
            'message': '메타데이터 수집은 스캔 완료 훅에서 처리합니다.',
        }

    def on_scan_completed(self, db_type, payload):
        # Run one metadata pass after every completed scan, including scans
        # that did not report new files. This also applies configured overwrite
        # rules and publishes progress to Scan Activity when the core supports it.
        event = dict(payload or {})
        event['_rabbit_allow_overwrite'] = True
        result = self._queue_auto_collect(db_type, event)
        if event.get('force_rescan'):
            # The forced scan has already committed fresh values to BookOasis.
            # Invalidate the plugin-facing BookOasis list/summary caches even
            # when optional remote metadata collection is disabled or fails.
            result = dict(result or {})
            stats = dict(result.get('stats') or {})
            stats['book_cache_refresh_required'] = True
            result['stats'] = stats
        return result

    def run_context_menu_action(self, db_type, action_id, context):
        if action_id == 'series_refresh_status':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 Series DB 갱신 상태를 확인할 수 있습니다.'}
            from . import series_refresh
            series_refresh.start(self, fcntl)
            return series_refresh.status(self)
        if action_id in ('author_repair_scan', 'author_repair_status', 'author_repair_apply'):
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 글작가 복구를 실행할 수 있습니다.'}
            if db_type not in ('general', 'adult'):
                return {'success': False, 'error': '도서 유형에서만 지원합니다.'}
            from . import author_repair
            operation = {'author_repair_scan': author_repair.scan,
                         'author_repair_status': author_repair.status,
                         'author_repair_apply': author_repair.apply}[action_id]
            return operation(self, db_type, context or {})
        if action_id in ('related_search', 'related_list', 'related_add', 'related_remove'):
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 관련작품을 관리할 수 있습니다.'}
            if db_type not in ('general', 'adult'):
                return {'success': False, 'error': '도서 유형에서만 지원합니다.'}
            from . import manual_relations
            gateway = self.get_db_gateway(db_type)
            try:
                book_id = int(context.get('book_id') or 0)
                other_id = int(context.get('target_book_id') or 0)
            except (TypeError, ValueError):
                return {'success': False, 'error': '잘못된 도서 번호입니다.'}
            source = gateway.fetch_one(
                'SELECT b.*,l.content_kind FROM books b LEFT JOIN libraries l ON l.id=b.library_id WHERE b.id=? AND COALESCE(b.is_deleted,0)=0', (book_id,))
            if not source or not source.get('series_name'):
                return {'success': False, 'error': '시리즈를 찾을 수 없습니다.'}
            connected = None
            if action_id in ('related_list', 'related_search'):
                automatic = self._discovery_data(gateway, source, '', (), lambda row: True,
                    lambda *args: True, db_type, 24, relations_only=True)
                combined = manual_relations.merge_result(automatic, manual_relations.cards(gateway, source),
                    manual_relations.suppressed(gateway, source))
                connected = [item for items in combined['relations'].values() for item in items]
            if action_id == 'related_list':
                return {'success': True, 'items': connected}
            if action_id == 'related_search':
                query = str(context.get('query') or '').strip()[:150]
                if not query:
                    return {'success': True, 'items': []}
                exclusions = ''
                excluded_params = []
                connected_keys = set(manual_relations.connected_series(gateway))
                connected_keys.update((item['library_id'], item['series_name']) for item in connected)
                for linked_library, linked_series in sorted(connected_keys):
                    exclusions += ' AND NOT (b.library_id=? AND b.series_name=?)'
                    excluded_params.extend((linked_library, linked_series))
                rows = gateway.fetch_all(
                    'SELECT MIN(b.id) AS book_id,b.series_name,b.library_id,MAX(l.name) AS library_name '
                    'FROM books b JOIN libraries l ON l.id=b.library_id '
                    'WHERE COALESCE(b.is_deleted,0)=0 AND b.series_name LIKE ? '
                    'AND NOT (b.library_id=? AND b.series_name=?) '
                    + exclusions + ' GROUP BY b.library_id,b.series_name ORDER BY b.series_name LIMIT 30',
                    ('%'+query+'%', source['library_id'], source['series_name'], *excluded_params))
                return {'success': True, 'items': rows}
            target = gateway.fetch_one(
                'SELECT id,library_id,series_name FROM books WHERE id=? AND COALESCE(is_deleted,0)=0', (other_id,))
            if not target or not target.get('series_name'):
                return {'success': False, 'error': '연결할 시리즈를 찾을 수 없습니다.'}
            return manual_relations.change(gateway, source, target, action_id == 'related_remove',
                                           str(context.get('relation_type') or 'other'),
                                           context.get('reverse_relation_type'))
        if action_id == 'save_series_banner':
            return self._save_series_banner(db_type, context)
        if action_id == 'metadata_list_holds':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 자동 적용 보류 목록을 볼 수 있습니다.'}
            holds = []
            warnings = []
            for target_db in ('general', 'adult'):
                try:
                    from .deferred_metadata import describe_hold
                    from . import ridi_http
                    gateway = self.get_db_gateway(target_db)
                    config = self.get_plugin_config(target_db, {}) or {}
                    entries = _metadata_hold_entries(gateway, target_db)
                    blocked = ridi_http.cooling_down()
                    for entry in entries:
                        entry['auto_status'] = describe_hold(entry, config, gateway, blocked)
                    holds.extend(entries)
                except Exception as error:
                    if target_db == 'general':
                        return {'success': False, 'error': f'일반 도서 보류 목록을 읽지 못했습니다: {error}'}
                    warnings.append('성인 도서 보류 목록을 읽지 못했습니다.')
            return {'success': True, 'holds': holds, 'warnings': warnings}
        if action_id == 'optimize_series_db':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 Series.db를 최적화할 수 있습니다.'}
            if db_type != 'general':
                return {'success': False, 'error': '일반 도서 설정에서 실행해 주세요.'}
            result = self._optimize_series_db()
            result['database_path'] = str(self._series_db_path())
            return result
        if action_id == 'metadata_search':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 메타데이터를 검색할 수 있습니다.'}
            query = str(context.get('query') or context.get('series_name') or '').strip()
            config = self.get_plugin_config(db_type or 'general', {}) or {}
            sources = _config_list(context.get('sources'), METADATA_SOURCES)
            if 'sources' in context:
                config = dict(config)
                config['metadata_sources'] = sources
            content_kind = str(context.get('content_kind') or '').strip() or None
            book_type = str(context.get('book_type') or '').strip()
            ebook_code = _metadata_ebook_code(query)
            folder_author = ''
            if context.get('book_id'):
                try:
                    gateway = self.get_db_gateway(db_type or 'general')
                    localized_sql = _optional_column_sql(
                        gateway, 'books', 'b', 'localized_series')
                    target = gateway.fetch_one(
                        'SELECT b.title, b.series_name, b.file_path, b.library_id, '
                        + localized_sql + ' AS localized_series FROM books b '
                        'WHERE b.id = ?', (int(context.get('book_id')),)) or {}
                    if not content_kind and target.get('library_id'):
                        kind_sql = _optional_column_sql(gateway, 'libraries', 'l', 'content_kind')
                        library = gateway.fetch_one(
                            'SELECT ' + kind_sql + ' AS content_kind FROM libraries l WHERE l.id = ?',
                            (target['library_id'],)) or {}
                        content_kind = str(library.get('content_kind') or '').strip() or None
                    if not book_type:
                        book_type = _metadata_book_type(
                            content_kind, target.get('title'), target.get('file_path'))
                    ebook_code = ebook_code or _metadata_ebook_code(target.get('file_path'))
                    folder_title, hint = _metadata_book_folder_identity(target.get('series_name'), content_kind)
                    if _metadata_title_matches(query, folder_title, allow_partial=True):
                        folder_author = hint
                except (TypeError, ValueError):
                    pass
            query, author_hint = _metadata_book_folder_identity(query, content_kind)
            author_hint = author_hint or folder_author
            search_query = _metadata_search_query(query, config)
            print(f'[RabbitPlugins-Metadata] 수동 검색 query={search_query!r} '
                  f'content_kind={content_kind!r} book_type={book_type!r} '
                  f'ebook_code={ebook_code or "없음"} sources={",".join(sources)}')
            results = self._search_metadata(
                search_query, config, db_type, content_kind, book_type,
                manual=True, ebook_code=ebook_code, author_hint=author_hint,
                original_title=target.get('localized_series') if context.get('book_id') else '')
            return {'success': True, 'results': results, 'query': search_query}
        if action_id == 'metadata_confirm_same_work':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 후보를 확정할 수 있습니다.'}
            return self._confirm_same_work(db_type, context.get('book_id'))
        if action_id == 'metadata_apply':
            if not has_request_context() or session.get('role') != 'admin':
                return {'success': False, 'error': '관리자만 메타데이터를 저장할 수 있습니다.'}
            try:
                book_id = int(context.get('book_id'))
            except (TypeError, ValueError):
                return {'success': False, 'error': '적용할 도서를 선택하지 않았습니다.'}
            config = self.get_plugin_config(db_type or 'general', {}) or {}
            return_value = self._apply_metadata(
                self.get_db_gateway(db_type or 'general'), book_id,
                context.get('metadata') or context.get('item_data') or {}, config,
                context.get('fields'), manual=True)
            return {'success': return_value[0], 'message': return_value[1]}
        if action_id != 'save_detail_metadata':
            return {'success': False, 'error': '지원하지 않는 작업입니다.'}
        if not has_request_context() or session.get('role') != 'admin':
            return {'success': False, 'error': '관리자만 메타정보를 수정할 수 있습니다.'}
        if db_type not in ('general', 'adult'):
            return {'success': False, 'error': '지원하지 않는 서재입니다.'}

        series_name = str(context.get('series_name') or '').strip()
        artist = str(context.get('cover_artist') or '').strip()
        release_date = str(context.get('release_date') or '').strip()
        start_date = str(context.get('publication_start_date') or '').strip()
        end_date = str(context.get('publication_end_date') or '').strip()
        chapter_text = str(context.get('manual_chapter_count') or '').strip()
        manual_fields = context.get('manual_fields') if isinstance(context.get('manual_fields'), dict) else {}
        translator_requested = 'translator' in manual_fields
        translator = str(manual_fields.get('translator') or '').strip()
        editable_adult_fields = ('teams', 'locations', 'characters') if db_type == 'adult' else ()
        if translator_requested and len(translator) > 500:
            return {'success': False, 'error': '번역가는 500자 이내로 입력해 주세요.'}
        for field in editable_adult_fields:
            if field in manual_fields and len(str(manual_fields[field] or '')) > 255:
                return {'success': False, 'error': '그룹·작품·캐릭터는 255자 이내로 입력해 주세요.'}
        if chapter_text and (not chapter_text.isdigit() or not 1 <= int(chapter_text) <= 1000000):
            return {'success': False, 'error': '회차 수는 1부터 1000000 사이의 정수로 입력해 주세요.'}
        if start_date and end_date and start_date > end_date:
            return {'success': False, 'error': '연재종료일이 시작일보다 빠릅니다.'}
        if not series_name or len(artist) > 500:
            return {'success': False, 'error': '시리즈명 또는 그림작가 값을 확인해 주세요.'}
        for value in (start_date, end_date, release_date):
            if value:
                try:
                    date.fromisoformat(value)
                except ValueError:
                    return {'success': False, 'error': '날짜는 YYYY-MM-DD 형식으로 입력해 주세요.'}

        gateway = self.get_db_gateway(db_type)
        books = gateway.fetch_all(
            'SELECT id, library_id, file_path, file_format, file_mtime, file_size FROM books '
            'WHERE series_name = ? AND COALESCE(is_deleted, 0) = 0 ORDER BY id',
            (series_name,))
        if not books:
            return {'success': False, 'error': '수정할 시리즈를 찾을 수 없습니다.'}
        if 'release_date' in context:
            gateway.execute('UPDATE books SET release_date = ? WHERE series_name = ? AND COALESCE(is_deleted, 0) = 0', (release_date or None, series_name))
        volumes = [(book, _detail_file_metadata(book)) for book in books]
        count = next((info['count'] for _, info in volumes if info['count']), 0)
        start_books = [book for book, info in volumes if info['volume'] == 1]
        end_books = [book for book, info in volumes if count and info['volume'] == count]
        # 코어 공용 편집 API가 그림작가와 권별 연재일을 받지 않아 플러그인 액션으로 함께 저장한다.
        cover_artist_supported = _optional_column_sql(gateway, 'books', 'b', 'cover_artist') != 'NULL'
        translator_supported = _optional_column_sql(gateway, 'books', 'b', 'translator') != 'NULL'
        artist_requested = 'cover_artist' in context
        artist_changed = artist_requested and any(str(info.get('artist') or '').strip() != artist for _, info in volumes)
        if cover_artist_supported and artist_requested:
            gateway.execute(
                'UPDATE books SET cover_artist = ? WHERE series_name = ? AND COALESCE(is_deleted, 0) = 0',
                (artist, series_name))
        if translator_requested and translator_supported:
            gateway.execute(
                'UPDATE books SET translator = ? WHERE series_name = ? AND COALESCE(is_deleted, 0) = 0',
                (translator, series_name))
        for field in editable_adult_fields:
            if field in manual_fields and _optional_column_sql(gateway, 'books', 'b', field) != 'NULL':
                gateway.execute(
                    f'UPDATE books SET {field} = ? WHERE series_name = ? AND COALESCE(is_deleted, 0) = 0',
                    (str(manual_fields[field] or '').strip(), series_name))
        empty_fields = set()
        for library_id in {book['library_id'] for book in books}:
            key = _series_dates_key(library_id, series_name)
            stored = _read_series_dates(gateway, key)
            if 'publication_start_date' in context:
                stored['start'] = start_date
            if 'publication_end_date' in context:
                stored['end'] = end_date
            if 'manual_chapter_count' in context:
                if chapter_text:
                    stored['manual_chapter_count'] = int(chapter_text)
                else:
                    stored.pop('manual_chapter_count', None)
            empty_fields = set(stored.get('manual_empty_fields') or ())
            for field in ('summary', 'genre', 'tags', 'cover_artist', 'translator', 'release_date', 'isbn'):
                if field in manual_fields:
                    if field == 'translator' and not translator_supported and str(manual_fields[field] or '').strip():
                        continue
                    if str(manual_fields[field] or '').strip():
                        empty_fields.discard(field)
                    else:
                        empty_fields.add(field)
            if empty_fields:
                stored['manual_empty_fields'] = sorted(empty_fields)
            else:
                stored.pop('manual_empty_fields', None)
            gateway.set_setting(key, json.dumps(stored))
        warnings = []
        if not cover_artist_supported and artist_changed:
            warnings.append('현재 DB에 cover_artist 컬럼이 없어 그림작가 변경은 저장하지 못했습니다.')
        if translator_requested and not translator_supported and translator:
            warnings.append('현재 DB에 translator 컬럼이 없어 번역가 변경은 저장하지 못했습니다.')
        return {
            'success': True,
            'cover_artist_saved': cover_artist_supported or not artist_changed,
            'translator_saved': not translator_requested or translator_supported or not translator,
            'manual_empty_fields': sorted(empty_fields),
            'warnings': warnings,
        }

    def _save_series_banner(self, db_type, context):
        if not has_request_context() or session.get('role') != 'admin':
            return {'success': False, 'error': '관리자만 배너를 수정할 수 있습니다.'}
        if db_type not in ('general', 'adult'):
            return {'success': False, 'error': '지원하지 않는 서재입니다.'}
        series_name = str(context.get('series_name') or '').strip()
        try:
            library_id = int(context.get('library_id'))
        except (TypeError, ValueError):
            library_id = 0
        if not series_name or library_id < 1:
            return {'success': False, 'error': '시리즈와 라이브러리를 확인해 주세요.'}

        remove = context.get('remove_banner') is True
        image_data = context.get('banner_data') or ''
        if not isinstance(image_data, str):
            return {'success': False, 'error': '배너 이미지 형식이 올바르지 않습니다.'}
        if remove == bool(image_data):
            return {'success': False, 'error': '배너 교체 또는 제거 작업을 하나만 선택해 주세요.'}
        gateway = self.get_db_gateway(db_type)
        book = gateway.fetch_one(
            'SELECT id FROM books WHERE series_name = ? AND library_id = ? '
            'AND COALESCE(is_deleted, 0) = 0 LIMIT 1', (series_name, library_id))
        if not book:
            return {'success': False, 'error': '수정할 시리즈를 찾을 수 없습니다.'}

        banner_path = None
        if not remove:
            import base64
            import io
            from PIL import Image, ImageOps
            from services.cover_storage_service import get_covers_dir

            match = re.fullmatch(r'data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)', image_data)
            if not match or len(match.group(2)) > 14 * 1024 * 1024:
                return {'success': False, 'error': '10MB 이하의 JPG, PNG, WebP 이미지를 선택해 주세요.'}
            try:
                raw = base64.b64decode(match.group(2), validate=True)
                if len(raw) > 10 * 1024 * 1024:
                    raise ValueError('image too large')
                with Image.open(io.BytesIO(raw)) as image:
                    if image.format.lower() != match.group(1):
                        raise ValueError('image format mismatch')
                    if image.width < 1 or image.height < 1 or image.width * image.height > 25_000_000:
                        raise ValueError('image dimensions invalid')
                    converted = ImageOps.exif_transpose(image).convert('RGB')
            except (ValueError, OSError, Image.DecompressionBombError):
                return {'success': False, 'error': '이미지 파일을 읽을 수 없거나 허용 크기를 초과했습니다.'}

            target_dir = Path(get_covers_dir()) / str(library_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.md5(f'{db_type}:{library_id}:{series_name}'.encode('utf-8')).hexdigest()
            filename = f'banner_{digest}.webp'
            banner_path = f'{library_id}/{filename}'
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=target_dir, suffix='.webp', delete=False) as file:
                    temporary = file.name
                converted.save(temporary, format='WEBP', quality=88)
                os.replace(temporary, target_dir / filename)
            finally:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)

        gateway.execute(
            'UPDATE books SET banner_image = ?, banner_updated_at = ? '
            'WHERE series_name = ? AND library_id = ? AND COALESCE(is_deleted, 0) = 0',
            (banner_path, datetime.now().isoformat(timespec='microseconds'), series_name, library_id))
        return {'success': True, 'banner_image': banner_path or ''}

    def _home_recently_added(self, db_type, limit=20):
        if not has_request_context() or not session.get('user_id'):
            return {'success': False, 'error': '로그인이 필요합니다.'}
        if session.get('is_default_password') == 1:
            return {'success': False, 'error': '비밀번호를 먼저 변경해 주세요.'}
        db_type = str(db_type or '').strip().lower()
        if db_type not in ('general', 'adult'):
            return {'success': False, 'error': '도서 홈 위젯입니다.'}
        if db_type == 'adult' and session.get('role') != 'admin' and session.get('has_adult_access') != 1:
            return {'success': False, 'error': '성인도서 접근 권한이 없습니다.'}

        try:
            limit = min(20, max(1, int(limit)))
        except (TypeError, ValueError):
            limit = 20

        config = self.get_plugin_config('general', {})
        section_key = 'home_adult_library_sections' if db_type == 'adult' else 'home_library_sections'
        sections = config.get(section_key, []) if isinstance(config, dict) else []
        if isinstance(sections, str):
            try:
                sections = json.loads(sections)
            except (TypeError, ValueError):
                sections = []
        if not isinstance(sections, list):
            sections = []

        from repositories import CategoryRepository
        if session.get('role') == 'admin':
            libraries = CategoryRepository.get_all_libraries(db_type)
        else:
            libraries = CategoryRepository.get_libraries_by_user_permissions(
                db_type, session['user_id'])
        available = {str(library['id']): library for library in libraries}
        selected = []
        seen = set()
        for section in sections:
            if not isinstance(section, dict):
                continue
            library_id = str(section.get('library_id') or '').strip()
            try:
                item_limit = min(limit, 20, max(1, int(section.get('limit', 5))))
            except (TypeError, ValueError):
                item_limit = min(limit, 5)
            if library_id in available and library_id not in seen:
                selected.append((library_id, item_limit))
                seen.add(library_id)

        if not selected:
            return {'success': True, 'items': [{
                'item_type': 'metric', 'metric': '설정 안내',
                'value': '표시할 라이브러리를 선택해 주세요.',
                'description': 'Rabbit Plugins 설정에서 라이브러리와 작품 수를 추가해 주세요.',
            }]}

        from services.book_service import get_cover_image_with_t

        gateway = self.get_db_gateway(db_type)
        core, error = _load_core_dependencies()
        if error:
            return {'success': False, 'error': error}
        check_rating = core.get('check_book_rating_permission')
        rating_service = core.get('ContentRatingService')
        try:
            max_rating = int(session.get('content_rating_max', 18))
        except (TypeError, ValueError):
            max_rating = 0
        def visible(row):
            if check_rating:
                return bool(check_rating(db_type, row['id']))
            level = (rating_service.compute_effective_level(row.get('books_lv'), row.get('genre'), row.get('tags'))
                     if rating_service else _fallback_effective_level(row))
            return level <= max_rating
        items = []
        query = (
            'SELECT id, library_id, title, title_alias, series_name, series_alias, author, publisher, '
            'cover_image, cover_updated_at, file_path, file_format, total_pages, created_at, books_lv, genre, tags FROM books '
            'WHERE library_id = ? AND COALESCE(is_deleted, 0) = 0 '
            'ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?'
        )
        for library_id, item_limit in selected:
            library = available[library_id]
            by_series = {}
            for offset in range(0, 1000, 100):
                rows = gateway.fetch_all(query, (library_id, 100, offset))
                batch_visible = _home_rating_visible_series(db_type, rows, max_rating)
                for row in rows:
                    series_name = str(row.get('series_name') or '').strip()
                    key = series_name or f"__single__:{row['id']}"
                    if key in by_series:
                        continue
                    if batch_visible is not None:
                        try:
                            rating_key = (
                                int(row.get('library_id')),
                                row.get('series_name') or '기타 단행본',
                                _home_rating_group_dir(row.get('file_path'), row.get('file_format')),
                            )
                        except (TypeError, ValueError):
                            continue
                        allowed = rating_key in batch_visible
                    else:
                        allowed = visible(row)
                    if not allowed:
                        continue
                    by_series.setdefault(key, row)
                    if len(by_series) >= item_limit:
                        break
                if len(by_series) >= item_limit or len(rows) < 100:
                    break

            recent = list(by_series.values())[:item_limit]
            items.append({
                'item_type': 'metric',
                'metric': library['name'],
                'value': f'{len(recent)}개',
                'description': '신규 도서' if recent else '표시할 작품이 없습니다.',
                'library_id': library_id,
                'limit': item_limit,
            })
            for row in recent:
                cover = get_cover_image_with_t(row.get('cover_image'), row.get('cover_updated_at'))
                series_name = str(row.get('series_name') or '').strip()
                items.append({
                    'id': row.get('id'),
                    'library_id': row.get('library_id'),
                    'title': row.get('title') or '제목 없음',
                    'title_alias': row.get('title_alias') or '',
                    'series_name': series_name or '기타 단행본',
                    'series_alias': row.get('series_alias') or '',
                    'author': row.get('author') or '',
                    'publisher': row.get('publisher') or '',
                    'pubDate': str(row.get('created_at') or '')[:10],
                    'cover': cover,
                    'file_format': row.get('file_format') or '',
                    'total_pages': row.get('total_pages') or 0,
                })

        for item in items:
            item['db_type'] = db_type
        return {'success': True, 'items': items}

    def get_dashboard_data(self, db_type, limit=12):
        # 홈 위젯 요청에는 book_id가 없고, 상세페이지의 파일/추천 요청에는 항상 들어온다.
        if has_request_context() and 'book_id' not in request.args:
            return self._home_recently_added(db_type, limit)

        # 공용 데이터 라우트에 login_required가 없으므로 여기서 반드시 검사한다.
        if not has_request_context() or not session.get('user_id'):
            return {'success': False, 'error': '로그인이 필요합니다.'}
        if session.get('is_default_password') == 1:
            return {'success': False, 'error': '비밀번호를 먼저 변경해 주세요.'}
        db_type = str(db_type or 'general').strip().lower()
        admin = session.get('role') == 'admin'
        if db_type not in ('general', 'adult', 'audiobook', 'video') or (
            db_type == 'adult' and not admin and session.get('has_adult_access') != 1
        ):
            return {'success': False, 'error': '접근할 수 없는 서재입니다.'}
        try:
            book_id = int(request.args.get('book_id', ''))
            limit = min(24, max(1, int(limit)))
        except (ValueError, TypeError):
            return {'success': False, 'error': '올바른 도서를 선택해 주세요.'}
        mode = request.args.get('mode', 'files')
        if book_id < 1 or mode not in ('files', 'similar', 'discovery'):
            return {'success': False, 'error': '올바르지 않은 요청입니다.'}

        core, compatibility_error = _load_core_dependencies()
        if compatibility_error:
            return {'success': False, 'error': compatibility_error}
        check_adult_permission = core['check_adult_permission']
        check_download_permission = core['check_download_permission']
        check_book_rating_permission = core.get('check_book_rating_permission')
        ContentRatingService = core.get('ContentRatingService')
        if not check_adult_permission(db_type):
            return {'success': False, 'error': '접근할 수 없는 서재입니다.'}
        max_rating = session.get('content_rating_max', 18)
        def visible(row):
            if admin:
                return True
            level = (ContentRatingService.compute_effective_level(
                row.get('books_lv'), row.get('genre'), row.get('tags'))
                if ContentRatingService else _fallback_effective_level(row))
            return level <= int(max_rating)

        gateway = self.get_db_gateway(db_type)
        libraries = [] if admin else sorted(str(row['library_id']) for row in gateway.fetch_all(
            'SELECT library_id FROM user_category_permissions WHERE user_id = ? AND has_access = 1',
            (session['user_id'],)))
        permission = '' if admin else ' AND b.library_id IN (' + ','.join('?' for _ in libraries) + ')'
        if not admin and not libraries:
            return {'success': False, 'error': '접근 가능한 서재가 없습니다.'}
        if db_type in ('audiobook', 'video'):
            media_mode = 'similar' if mode == 'discovery' else mode
            result = self._media_data(gateway, db_type, book_id, media_mode, limit, admin, permission, libraries)
            if mode == 'discovery' and result.get('success'):
                return {'success': True, 'relations': {}, 'recommendations': result.get('items', [])}
            return result
        localized_series_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
        adult_detail_sql = ', '.join(
            _optional_column_sql(gateway, 'books', 'b', column) + ' AS ' + column
            for column in ('teams', 'locations', 'characters'))
        content_kind_sql = _optional_column_sql(gateway, 'libraries', 'l', 'content_kind')
        target = gateway.fetch_one(
            'SELECT b.id, b.series_name, b.series_alias, ' + localized_series_sql + ' AS localized_series, '
            'b.link, b.library_id, ' + content_kind_sql + ' AS content_kind, b.author, b.genre, b.tags, b.books_lv, '
            'b.file_path, b.file_format, b.file_mtime, b.file_size, ' + adult_detail_sql + ' FROM books b '
            'LEFT JOIN libraries l ON l.id = b.library_id '
            'WHERE b.id = ? AND COALESCE(b.is_deleted, 0) = 0' + permission,
            (book_id, *libraries))
        if not target or not visible(target):
            return {'success': False, 'error': '도서를 찾을 수 없거나 접근 권한이 없습니다.'}
        expected_series_name = unicodedata.normalize(
            'NFKC', str(request.args.get('expected_series_name') or '')).strip()
        target_series_name = unicodedata.normalize(
            'NFKC', str(target.get('series_name') or '')).strip()
        if expected_series_name and expected_series_name != target_series_name:
            return {'success': False, 'error': '요청한 작품과 다른 시리즈의 데이터입니다.'}
        expected_library_id = str(request.args.get('expected_library_id') or '').strip()
        if expected_library_id:
            try:
                expected_library_id = int(expected_library_id)
            except (TypeError, ValueError):
                return {'success': False, 'error': '요청한 서재 정보가 올바르지 않습니다.'}
            if expected_library_id != int(target.get('library_id') or 0):
                return {'success': False, 'error': '요청한 작품과 다른 서재의 데이터입니다.'}
        # The scanner has already imported Kavita/ComicInfo series titles into
        # the books row. Do not reopen the selected archive during a detail API
        # request just to recover a value that was not persisted.
        target['localized_series'] = str(target.get('localized_series') or '').strip()

        if mode == 'files':
            config = self.get_plugin_config('general', {})
            support_summary_html = config.get('support_summary_html', True)
            support_summary_html = (
                support_summary_html is True
                or str(support_summary_html).casefold() in ('1', 'true', 'yes', 'on')
            )
            exclude_tags = str(config.get('exclude_tags') or '').strip()
            exclude_genres = str(config.get('exclude_genres') or '').strip()
            library = gateway.fetch_one('SELECT name FROM libraries WHERE id = ?', (target['library_id'],))
            cover_artist_sql = _optional_column_sql(gateway, 'books', 'b', 'cover_artist')
            translator_sql = _optional_column_sql(gateway, 'books', 'b', 'translator')
            localized_series_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
            volume_sql = _optional_column_sql(gateway, 'books', 'b', 'document_volume_index')
            number_sql = _optional_column_sql(gateway, 'books', 'b', 'document_number')
            count_sql = _optional_column_sql(gateway, 'books', 'b', 'document_volume_count')
            metadata_title_sql = _optional_column_sql(gateway, 'books', 'b', 'metadata_title')
            title_alias_sql = _optional_column_sql(gateway, 'books', 'b', 'title_alias')
            comicinfo_book = gateway.fetch_one(
                'SELECT b.file_path, b.file_format, ' + cover_artist_sql + ' AS cover_artist, '
                + translator_sql + ' AS translator, '
                'b.file_mtime, b.file_size, b.release_date, b.author, b.summary, b.publication_status, '
                + localized_series_sql + ' AS localized_series, '
                + volume_sql + ' AS document_volume_index, ' + number_sql + ' AS document_number, '
                + count_sql + ' AS document_volume_count '
                'FROM books b '
                'WHERE b.id = ? AND COALESCE(b.is_deleted, 0) = 0' + permission,
                (book_id, *libraries))
            def detail_file_metadata(row):
                # File-list rendering must not list remote folders or reopen
                # CBZ/EPUB archives. Scanner-imported values already live in DB;
                # a per-volume archive probe here stalls mounted libraries.
                return _detail_file_metadata(row)

            comicinfo = detail_file_metadata(comicinfo_book or {})
            comicinfo['uci'] = _read_metadata_uci(gateway, book_id)
            if comicinfo_book and comicinfo_book.get('release_date'):
                comicinfo['date'] = comicinfo_book['release_date']
            files = gateway.fetch_all(
                'SELECT b.id, b.file_path, b.file_format, ' + cover_artist_sql + ' AS cover_artist, '
                + metadata_title_sql + ' AS metadata_title, ' + title_alias_sql + ' AS title_alias, '
                + translator_sql + ' AS translator, '
                + volume_sql + ' AS document_volume_index, '
                + number_sql + ' AS document_number, '
                + count_sql + ' AS document_volume_count, b.author, b.summary, '
                + localized_series_sql + ' AS localized_series, '
                'b.file_size, b.file_mtime, b.created_at, '
                'b.books_lv, b.genre, b.tags, b.release_date, b.publication_status, b.total_pages, b.link, '
                'COALESCE(p.pages_read, 0) AS pages_read, COALESCE(p.is_completed, 0) AS is_completed, p.last_read_at '
                'FROM books b LEFT JOIN user_progress p ON p.book_id = b.id AND p.user_id = ? '
                'WHERE b.series_name = ? AND b.library_id = ? AND COALESCE(b.is_deleted, 0) = 0 ORDER BY b.id',
                (session['user_id'], target['series_name'], target['library_id']))
            files = [row for row in files if visible(row)]
            volume_metadata = []
            for row in files:
                info = dict(comicinfo) if int(row['id']) == book_id else detail_file_metadata(row)
                if row.get('document_volume_index') is not None:
                    info['volume'] = row['document_volume_index']
                if row.get('document_number') is not None:
                    info['number'] = row['document_number']
                if row.get('document_volume_count') is not None:
                    info['count'] = row['document_volume_count']
                info['date'] = row.get('release_date') or info['date']
                volume_metadata.append(info)
            comicinfo['summary'] = comicinfo.get('summary') or next(
                (item['summary'] for item in volume_metadata if item.get('summary')), '')
            comicinfo['translator'] = _join_terms([
                item.get('translator') for item in volume_metadata if item.get('translator')])
            localized_series = target.get('localized_series') or next(
                (item['localized_series'] for item in volume_metadata if item.get('localized_series')), '')
            if not support_summary_html:
                comicinfo['summary'] = ''
            count_values = []
            volume_values = set()
            number_values = set()
            for item in volume_metadata:
                try:
                    item_count = int(item.get('count') or 0)
                except (TypeError, ValueError, OverflowError):
                    item_count = 0
                if item_count > 0:
                    count_values.append(item_count)
                try:
                    item_volume = float(item.get('volume') or 0)
                except (TypeError, ValueError, OverflowError):
                    item_volume = 0
                if item_volume > 0:
                    volume_values.add(item_volume)
                try:
                    item_number = float(item.get('number') or 0)
                except (TypeError, ValueError, OverflowError):
                    item_number = 0
                if item_number > 0:
                    number_values.add(item_number)
            count = max(count_values, default=0)
            comicinfo['count'] = count or None
            comicinfo['final_volume_found'] = bool(count and float(count) in volume_values)
            comicinfo['available_volume_count'] = len(volume_values)
            volume_coverage = _volume_file_coverage(files, count)
            comicinfo['final_number_found'] = bool(count and float(count) in number_values)
            comicinfo['available_number_count'] = len(number_values)
            publication_status = next(
                (str(row.get('publication_status') or '').strip()
                 for row in files if str(row.get('publication_status') or '').strip()),
                '')
            if not publication_status:
                publication_status = next(
                    (str(item.get('publication_status') or '').strip()
                     for item in volume_metadata if str(item.get('publication_status') or '').strip()),
                    '')
            # The shared coverage helper is optional.  Newer BookOasis cores
            # provide it, while older/official cores do not.  Keep the detail
            # endpoint usable without turning the relation/recommendation
            # payload into a 500 response; the detail UI will use its local
            # status fallback when this helper is unavailable.
            try:
                from services.series_coverage import resolve_status_label
            except ImportError:
                comicinfo['publication_status_label'] = ''
            else:
                comicinfo['publication_status_label'] = resolve_status_label(
                    files, publication_status, book_count=len(files))
                if comicinfo['publication_status_label'] == '알 수 없음':
                    comicinfo['publication_status_label'] = ''
            visible_files = []
            for row, info in zip(files, volume_metadata):
                item = {key: row[key] for key in (
                    'id', 'file_path', 'file_format', 'file_size', 'file_mtime', 'created_at', 'books_lv', 'genre', 'tags',
                    'release_date', 'total_pages', 'pages_read', 'is_completed', 'last_read_at'
                )}
                item['metadata_title'] = row.get('metadata_title') or ''
                item['title_alias'] = row.get('title_alias') or ''
                item['link'] = row.get('link') or ''
                # These values come from each file's embedded metadata.  The
                # detail renderer uses them to distinguish chapters from
                # volumes and to group chapters inside a volume.
                item['volume'] = info.get('volume')
                item['count'] = info.get('count')
                item['number'] = info.get('number')
                visible_files.append(item)
            publication_dates = {
                'start': next((item['date'] for item in volume_metadata
                               if item['date'] and (item['volume'] == 1 or (not volume_values and item.get('number') == 1))), ''),
                'end': next((item['date'] for item in volume_metadata
                             if item['date'] and count and
                             (item['volume'] == count or (not volume_values and item.get('number') == count))), ''),
            }
            try:
                stored_dates = _read_series_dates(gateway, _series_dates_key(target['library_id'], target['series_name']))
            except (ValueError, TypeError):
                stored_dates = {}
            is_standalone = (len(files) == 1 and (
                stored_dates.get('standalone') is True
                or _local_standalone_marker(files[0].get('file_path'))))
            if publication_status == '1' and stored_dates.get('publication_status_label') == '연재중단':
                comicinfo['publication_status_label'] = '연재중단'
            for key in ('start', 'end'):
                if key in stored_dates:
                    publication_dates[key] = _metadata_date(stored_dates.get(key))
            # Web novels can be stored as one TXT for the complete work, with
            # its chapter range in the filename and the series start date in
            # info.yaml. Such a file is numbered as the final chapter rather
            # than chapter 1, so the per-volume date rule above cannot select
            # its release_date as the series start.
            if (not publication_dates.get('start')
                    and str(target.get('content_kind') or '').strip().casefold() == 'webnovel'):
                start_dates = sorted(
                    date for row in files
                    if (date := _metadata_date(row.get('release_date')))
                )
                if start_dates:
                    publication_dates['start'] = start_dates[0]
            # 기존 저장 API의 WHERE series_name 범위와 일치시킨다(삭제 표시 행도 포함).
            scope = gateway.fetch_one(
                'SELECT COUNT(*) AS books, COUNT(DISTINCT library_id) AS libraries FROM books WHERE series_name = ?',
                (target['series_name'],)) if admin else None
            return {
                'success': True, 'db_type': db_type, 'files': visible_files, 'comicinfo': comicinfo,
                'series_name': target['series_name'],
                'localized_series': localized_series, 'publication_dates': publication_dates,
                'adult_detail': {key: target.get(key) or '' for key in ('teams', 'locations', 'characters')}
                    if db_type == 'adult' else {},
                'is_standalone': is_standalone,
                'publication_coverage': _chapter_file_coverage(files, stored_dates.get('total_chapters')),
                'publication_volume_coverage': volume_coverage,
                'holdings_coverage': _detail_holdings_coverage(files, publication_status),
                'manual_chapter_count': stored_dates.get('manual_chapter_count'),
                'manual_empty_fields': stored_dates.get('manual_empty_fields') or [],
                'support_summary_html': support_summary_html, 'exclude_tags': exclude_tags,
                'relation_graph_enabled': _config_bool(config.get('relation_graph_enabled'), True),
                'relation_graph_mobile_enabled': _config_bool(config.get('relation_graph_mobile_enabled'), True),
                'recommendation_graph_enabled': _config_bool(config.get('recommendation_graph_enabled'), True),
                'relation_graph_motion_enabled': _config_bool(config.get('relation_graph_motion_enabled'), True),
                'exclude_genres': exclude_genres, 'metadata_sources': _metadata_source_order(config),
                'metadata_auto_enabled': _config_bool(config.get('metadata_auto_enabled'), False),
                'metadata_hold': _read_metadata_hold(
                    gateway, target['library_id'], target['series_name']) if admin else {},
                'metadata_fields': _metadata_field_selection(config, automatic=True),
                'can_edit': admin, 'edit_scope': scope,
                'library_name': library['name'] if library else '',
                'library_id': target['library_id'],
                'content_kind': target.get('content_kind') or 'unspecified',
                'can_download': check_download_permission(),
            }

        if mode == 'discovery':
            include_graph = request.args.get('graph') == '1'
            result = self._discovery_data(
                gateway, target, permission, libraries, visible, check_book_rating_permission, db_type, limit,
                include_graph=include_graph)
            from . import manual_relations
            linked = manual_relations.cards(gateway, target, permission, libraries, visible,
                                             check_book_rating_permission, db_type)
            result = manual_relations.merge_result(result, linked, manual_relations.suppressed(gateway, target))
            if include_graph:
                result['relation_graph'] = self._merge_relation_graph(gateway, result)
            return result
        return self._similar_data(
            gateway, target, permission, libraries, visible, check_book_rating_permission, db_type, limit)

    def _series_db_path(self):
        configured = str(self.get_plugin_config('general', {}).get('series_db_path') or '').strip()
        if configured:
            path = Path(configured).expanduser()
        else:
            try:
                from flask import current_app
                root_path = Path(current_app.root_path)
            except RuntimeError:
                root_path = Path('/app')
            path = root_path / 'db' / 'series.full.sqlite'
        if not path.is_absolute():
            from flask import current_app
            try:
                root_path = Path(current_app.root_path)
            except RuntimeError:
                root_path = Path('/app')
            path = root_path / path
        path = path.resolve()
        if not path.is_file() and re.fullmatch(r'series\.\d{4}\.\d{2}\.\d{2}\.sqlite', path.name):
            try:
                state = json.loads((path.parent / '.rabbit-series-refresh-state.json').read_text(encoding='utf-8'))
                name = str(state.get('active_name') or '')
                if re.fullmatch(r'series\.\d{4}\.\d{2}\.\d{2}\.sqlite', name):
                    managed = path.parent / name
                    if managed.is_file():
                        return managed
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return path

    def _optimize_series_db(self):
        path = self._series_db_path()
        if not path.is_file():
            return {'success': False, 'error': f'Series.db 파일을 찾을 수 없습니다: {path}'}

        required_columns = {
            'id', 'title', 'type', 'links', 'status', 'titles', 'artists', 'authors',
            'content_rating', 'cover_raw_url', 'native_title',
            'romanized_title', 'secondary_titles_ko', 'secondary_titles_en',
            'secondary_titles_ja', 'source_manga_updates_response_series_id',
            'source_manga_updates_response_recommendations',
            'source_manga_updates_response_category_recommendations', 'relationships_v2',
            'relationships_other', 'relationships_sequel', 'relationships_spin_off',
            'relationships_main_story', 'relationships_alternative', 'relationships_adaptation',
            'relationships_prequel', 'relationships_side_story',
        }
        optimized_objects = {
            ('table', 'series_title_fts'), ('table', 'series_creator_fts'),
            ('view', 'series_recommendation_items'), ('view', 'series_relationship_items'),
            ('trigger', 'series_fts_after_insert'), ('trigger', 'series_fts_after_delete'),
            ('trigger', 'series_fts_after_update'), ('index', 'idx_series_manga_updates_id'),
            ('index', 'idx_series_type_status'),
        }
        uri = path.as_uri() + '?mode=ro'

        def inspect_database():
            db = sqlite3.connect(uri, uri=True, timeout=30)
            try:
                columns = {row[1] for row in db.execute('PRAGMA table_info(Series)')}
                objects = set(db.execute(
                    "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
                row = db.execute('SELECT COUNT(*) FROM Series').fetchone()
                missing = required_columns - columns
                if missing:
                    return 'unsupported', '필수 컬럼이 없어 변경하지 않았습니다: ' + ', '.join(sorted(missing)), row[0]
                if ('table', 'Series_compact_new') in objects:
                    return 'unsupported', '기존 Series_compact_new 테이블이 있어 변경하지 않았습니다.', row[0]
                if columns == required_columns and not (optimized_objects - objects):
                    return 'optimized', '', row[0]
                return 'ready', '', row[0]
            except sqlite3.Error as exc:
                return 'error', str(exc), 0
            finally:
                db.close()

        def status_result(status):
            if status[0] == 'optimized':
                return {'success': True, 'already_optimized': True,
                        'message': '이미 최적화된 DB입니다. 파일을 변경하지 않았습니다.'}
            if status[0] == 'unsupported':
                return {'success': False, 'error': status[1]}
            if status[0] == 'error':
                return {'success': False, 'error': 'Series.db 구조를 확인하지 못했습니다: ' + status[1]}
            return None

        status = inspect_database()
        result = status_result(status)
        if result:
            return result

        lock_path = path.with_name(path.name + '.rabbit-plugins-optimize.lock')
        try:
            with open(lock_path, 'a+b') as lock:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return {'success': False, 'error': 'Series.db 최적화가 이미 실행 중입니다.'}

                status = inspect_database()
                result = status_result(status)
                if result:
                    return result

                script_path = Path(__file__).with_name('series_db_optimize.sql')
                if not script_path.is_file():
                    return {'success': False, 'error': '최적화 SQL 파일이 플러그인에 없습니다.'}

                try:
                    test_db = sqlite3.connect(':memory:')
                    try:
                        test_db.execute("CREATE VIRTUAL TABLE fts_test USING fts5(value, tokenize='trigram')")
                    finally:
                        test_db.close()
                except sqlite3.Error as exc:
                    return {'success': False, 'error': f'현재 SQLite가 FTS5 trigram을 지원하지 않습니다: {exc}'}

                original_size = path.stat().st_size
                original_rows = status[2]
                required_free = original_size * 3 + 64 * 1024 * 1024
                if shutil.disk_usage(path.parent).free < required_free:
                    return {'success': False, 'error': '백업과 VACUUM에 필요한 여유 공간이 부족합니다.'}

                backup_path = path.with_name(
                    f'{path.stem}.backup-{datetime.now().strftime("%Y%m%d-%H%M%S-%f")}{path.suffix}')
                source_db = backup_db = None
                backup_ready = False
                try:
                    source_db = sqlite3.connect(uri, uri=True, timeout=60)
                    backup_db = sqlite3.connect(str(backup_path), timeout=60)
                    source_db.backup(backup_db, pages=10000, sleep=0.1)
                    backup_check = backup_db.execute('PRAGMA quick_check').fetchone()[0]
                    backup_db.close()
                    backup_db = None
                    source_db.close()
                    source_db = None
                    if backup_check != 'ok':
                        backup_path.unlink(missing_ok=True)
                        return {'success': False, 'error': '자동 백업 검증에 실패해 최적화를 중단했습니다.'}
                    if path.stat().st_size != original_size:
                        return {'success': False, 'error': '백업 중 원본 DB가 바뀌어 최적화를 중단했습니다.',
                                'backup_path': str(backup_path)}
                    backup_ready = True

                    db = sqlite3.connect(str(path), timeout=60)
                    try:
                        db.execute('PRAGMA busy_timeout=60000')
                        db.executescript(script_path.read_text(encoding='utf-8'))
                    finally:
                        db.close()

                    status = inspect_database()
                    if status[0] != 'optimized':
                        raise RuntimeError(status[1] or '최적화된 DB 구조를 확인하지 못했습니다.')
                    if status[2] != original_rows:
                        raise RuntimeError('최적화 전후 작품 수가 달라졌습니다.')
                    verify_db = sqlite3.connect(uri, uri=True, timeout=60)
                    try:
                        integrity = verify_db.execute('PRAGMA integrity_check').fetchone()[0]
                    finally:
                        verify_db.close()
                    if integrity != 'ok':
                        raise RuntimeError('SQLite integrity_check 결과가 ok가 아닙니다: ' + integrity)

                    return {
                        'success': True,
                        'message': f"Series.db 최적화와 검증을 완료했습니다. {status[2]:,}개 작품이 남았습니다.",
                        'backup_path': str(backup_path),
                    }
                except Exception as exc:
                    if source_db:
                        source_db.close()
                    if backup_db:
                        backup_db.close()
                    if not backup_ready:
                        backup_path.unlink(missing_ok=True)
                        return {'success': False,
                                'error': f'자동 백업 중 오류가 발생해 원본 DB를 변경하지 않았습니다: {exc}'}
                    try:
                        saved_db = sqlite3.connect(str(backup_path), timeout=60)
                        restored_db = sqlite3.connect(str(path), timeout=60)
                        try:
                            saved_db.backup(restored_db, pages=10000, sleep=0.1)
                        finally:
                            restored_db.close()
                            saved_db.close()
                    except Exception as restore_exc:
                        return {'success': False,
                                'error': f'최적화에 실패했고 자동 복구도 실패했습니다: {restore_exc}. 백업: {backup_path}'}
                    return {'success': False,
                            'error': f'최적화에 실패해 백업으로 복구했습니다: {exc}. 백업: {backup_path}',
                            'backup_path': str(backup_path)}
        except OSError as exc:
            return {'success': False, 'error': f'Series.db 최적화를 시작하지 못했습니다: {exc}'}

    def _series_index(self):
        """Build a small searchable sidecar without writing to the 4.5 GB source DB."""
        from flask import current_app

        source = self._series_db_path()
        if not source.is_file():
            return None
        stat = source.stat()
        source_path = str(source)
        index = Path(current_app.root_path) / 'cache' / 'rabbit_plugins_series_index.sqlite'
        temporary = index.with_name(index.name + '.tmp')
        lock_path = index.with_name(index.name + '.lock')

        def is_current():
            try:
                with sqlite3.connect(index.as_uri() + '?mode=ro', uri=True) as db:
                    columns = {row[1] for row in db.execute('PRAGMA table_info(series_lookup)')}
                    title_columns = {row[1] for row in db.execute('PRAGMA table_info(series_title_lookup)')}
                    native_columns = {row[1] for row in db.execute('PRAGMA table_info(series_native_title_lookup)')}
                    if (not {'series_type', 'native_title', 'native_titles'} <= columns
                            or not {'series_id', 'title_key'} <= title_columns
                            or not {'series_id', 'title_key'} <= native_columns):
                        return False
                    row = db.execute('SELECT source_path, source_size, source_mtime_ns, index_version FROM index_meta').fetchone()
                return row == (source_path, stat.st_size, stat.st_mtime_ns, 2)
            except (OSError, sqlite3.Error):
                return False

        try:
            index.parent.mkdir(parents=True, exist_ok=True)
            with open(lock_path, 'a+b') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                if is_current():
                    return index
                temporary.unlink(missing_ok=True)
                source_db = sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=30)
                source_db.row_factory = sqlite3.Row
                index_db = sqlite3.connect(temporary, timeout=30)
                index_db.execute('PRAGMA journal_mode=OFF')
                index_db.execute('PRAGMA synchronous=OFF')
                index_db.execute(
                    'CREATE TABLE series_lookup '
                    '(id INTEGER PRIMARY KEY, series_type TEXT, native_title TEXT, native_key TEXT, ko_titles TEXT, manga_updates_id TEXT, native_titles TEXT)')
                index_db.execute('CREATE TABLE series_title_lookup (series_id INTEGER, title_key TEXT)')
                index_db.execute('CREATE TABLE series_native_title_lookup (series_id INTEGER, title_key TEXT)')
                index_db.execute('CREATE TABLE index_meta (source_path TEXT, source_size INTEGER, source_mtime_ns INTEGER, index_version INTEGER)')
                source_columns = {row[1] for row in source_db.execute('PRAGMA table_info(Series)')}
                manga_updates_column = ('source_manga_updates_id'
                                        if 'source_manga_updates_id' in source_columns
                                        else 'source_manga_updates_response_series_id')
                cursor = source_db.execute(
                    'SELECT id, type AS series_type, native_title, titles, secondary_titles_ko, '
                    + manga_updates_column + ' AS manga_updates_id FROM series')
                while True:
                    batch = cursor.fetchmany(3000)
                    if not batch:
                        break
                    values, title_values, native_values = [], [], []
                    for row in batch:
                        native_title = str(row['native_title'] or '').strip()
                        native_key = _title_key(native_title)
                        native_titles = _native_titles(native_title, row['titles'])
                        ko_titles = _korean_titles(row['titles'], row['secondary_titles_ko'])
                        manga_updates_id = str(row['manga_updates_id'] or '').strip().casefold()
                        if native_titles or ko_titles or manga_updates_id:
                            values.append((row['id'], row['series_type'], native_title, native_key,
                                           json.dumps(ko_titles, ensure_ascii=False), manga_updates_id,
                                           json.dumps(native_titles, ensure_ascii=False)))
                            title_values.extend((row['id'], _series_title_key(title)) for title in ko_titles
                                                if _series_title_key(title))
                            native_values.extend((row['id'], key) for key in dict.fromkeys(
                                _title_key(title) for title in native_titles) if key)
                    if values:
                        index_db.executemany('INSERT INTO series_lookup VALUES (?, ?, ?, ?, ?, ?, ?)', values)
                    if title_values:
                        index_db.executemany('INSERT INTO series_title_lookup VALUES (?, ?)', title_values)
                    if native_values:
                        index_db.executemany('INSERT INTO series_native_title_lookup VALUES (?, ?)', native_values)
                after = source.stat()
                if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                    source_db.close()
                    index_db.close()
                    temporary.unlink(missing_ok=True)
                    return None
                index_db.execute('CREATE INDEX idx_series_lookup_native ON series_lookup(native_key)')
                index_db.execute('CREATE INDEX idx_series_lookup_mu ON series_lookup(manga_updates_id)')
                index_db.execute('CREATE INDEX idx_series_title_lookup_key ON series_title_lookup(title_key)')
                index_db.execute('CREATE INDEX idx_series_native_title_lookup_key ON series_native_title_lookup(title_key)')
                index_db.execute('INSERT INTO index_meta VALUES (?, ?, ?, 2)', (source_path, stat.st_size, stat.st_mtime_ns))
                index_db.commit()
                source_db.close()
                index_db.close()
                os.replace(temporary, index)
            return index
        except (OSError, sqlite3.Error):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def _source_series_rows(self, series_ids):
        ids = list(dict.fromkeys(int(value) for value in series_ids if str(value).isdigit()))
        if not ids:
            return {}
        fields = list(RELATION_FIELDS.values()) + ['source_manga_updates_response_recommendations']
        path = self._series_db_path()
        try:
            with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=20) as db:
                db.row_factory = sqlite3.Row
                columns = {row[1] for row in db.execute('PRAGMA table_info(Series)')}
                status_field = 'status' if 'status' in columns else "'' AS status"
                v2_field = ('relationships_v2' if 'romanized_title' in columns
                            else 'NULL AS relationships_v2')
                query = 'SELECT id, ' + ', '.join(fields + [status_field, v2_field]) + ' FROM series WHERE id IN (' + ','.join('?' for _ in ids) + ')'
                return {row['id']: dict(row) for row in db.execute(query, ids)}
        except (OSError, sqlite3.Error):
            return {}

    @staticmethod
    def _graph_identity(item):
        return (str(item['library_id']), str(item['series_name']))

    @classmethod
    def _source_graph_edges(cls, rows, items):
        """Explicit edges between already-visible local works, without traversal."""
        edges, seen = [], set()
        for source_id, row in rows.items():
            if source_id not in items:
                continue
            for kind, targets in _series_relation_ids(row).items():
                for target_id in targets:
                    if target_id not in items:
                        continue
                    a, b = cls._graph_identity(items[source_id]), cls._graph_identity(items[target_id])
                    edge_kind = kind
                    if kind == 'prequel':
                        a, b, edge_kind = b, a, 'sequel'
                    key = (a, b, edge_kind)
                    if a == b or key in seen:
                        continue
                    seen.add(key)
                    edges.append({'source_key': list(a), 'target_key': list(b), 'relation_type': edge_kind})
        return edges

    @classmethod
    def _merge_relation_graph(cls, gateway, result):
        from . import manual_relations
        allowed = {cls._graph_identity(item) for items in result.get('relations', {}).values() for item in items}
        edges = [edge for edge in (result.get('relation_graph') or {}).get('edges', [])
                 if tuple(edge['source_key']) in allowed and tuple(edge['target_key']) in allowed]
        # Saved overrides and disabled links also apply between graph members.
        for disabled in (True, False):
            for _, pair, kinds in manual_relations.edges(gateway, disabled=disabled):
                if not all(isinstance(item, list) and len(item) == 2 for item in pair):
                    continue
                a, b = ((str(item[0]), str(item[1])) for item in pair)
                if a not in allowed or b not in allowed or a == b:
                    continue
                edges = [edge for edge in edges if
                         {tuple(edge['source_key']), tuple(edge['target_key'])} != {a, b}]
                if disabled:
                    continue
                kind = kinds[0] if isinstance(kinds, list) and len(kinds) == 2 else 'other'
                if kind == 'prequel':
                    a, b, kind = b, a, 'sequel'
                edges.append({'source_key': list(a), 'target_key': list(b),
                              'relation_type': kind if kind in RELATION_KINDS else 'other', 'manual': True})
        return {'edges': edges}

    def _discovery_data(self, gateway, target, permission, libraries, visible,
                        check_rating, db_type, limit, relations_only=False, include_graph=False):
        index_path = self._series_index()
        if not index_path:
            if relations_only:
                return {'success': True, 'relations': {}, 'recommendations': []}
            similar = self._similar_data(
                gateway, target, permission, libraries, visible, check_rating, db_type, limit,
                use_cache=False)
            return {'success': True, 'relations': {}, 'recommendations': similar['items']}

        local_titles = [target['series_name'], target['series_alias']]
        local_title_keys = {_series_title_key(value) for value in local_titles if _series_title_key(value)}
        try:
            with sqlite3.connect(index_path.as_uri() + '?mode=ro', uri=True) as db:
                db.row_factory = sqlite3.Row
                native_matches = {}
                title_matches = {}
                localized_key = _title_key(target.get('localized_series'))
                linked_matches = {}
                linked_series_ids = _mangabaka_series_ids(target.get('link'))
                if linked_series_ids:
                    placeholders = ','.join('?' for _ in linked_series_ids)
                    rows = db.execute(
                        'SELECT id, series_type, native_title, native_key, ko_titles, manga_updates_id, native_titles '
                        'FROM series_lookup WHERE id IN (' + placeholders + ')', tuple(linked_series_ids))
                    for row in rows:
                        candidate = dict(row)
                        korean_keys = {_series_title_key(title)
                                       for title in _korean_titles(candidate['ko_titles'], None)}
                        native_keys = {_title_key(title) for title in _series_native_titles(candidate)}
                        matches_title = bool(local_title_keys & korean_keys)
                        matches_native = bool(localized_key and localized_key in native_keys)
                        # An explicit Series DB URL identifies the source row
                        # even when an artbook is stored in a manga library.
                        # Check its saved title too, so a stale URL cannot
                        # silently attach another work's relations.
                        identity_matches = (
                            matches_title and (not localized_key or matches_native)
                        ) or (matches_native and not local_title_keys)
                        if identity_matches:
                            linked_matches[candidate['id']] = candidate
                if localized_key:
                    rows = db.execute(
                        'SELECT s.id, s.series_type, s.native_title, s.native_key, s.ko_titles, s.manga_updates_id, s.native_titles '
                        'FROM series_native_title_lookup n JOIN series_lookup s ON s.id = n.series_id '
                        'WHERE n.title_key = ?', (localized_key,))
                    native_matches.update((row['id'], dict(row)) for row in rows)
                if local_title_keys:
                    placeholders = ','.join('?' for _ in local_title_keys)
                    rows = db.execute(
                        'SELECT DISTINCT s.id, s.series_type, s.native_title, s.native_key, s.ko_titles, s.manga_updates_id, s.native_titles '
                        'FROM series_title_lookup t JOIN series_lookup s ON s.id = t.series_id '
                        'WHERE t.title_key IN (' + placeholders + ')', tuple(local_title_keys))
                    title_matches.update((row['id'], dict(row)) for row in rows)

                # A shared native title can identify both a novel and its
                # adaptation. Prefer the source row matched by the local
                # Korean title; unioning native-title matches imports the
                # other work's direct relations and can mislabel it as an
                # alternative edition.
                matched_by_title = []
                for row in title_matches.values():
                    if _series_type_matches_library(row['series_type'], target.get('content_kind')):
                        matched_by_title.append(row)
                native_title_matches = [row for row in native_matches.values()
                    if _series_type_matches_library(row['series_type'], target.get('content_kind'))
                    and localized_key
                    and localized_key in {_title_key(title) for title in _series_native_titles(row)}]
                exact_native_title_matches = [row for row in matched_by_title
                    if localized_key
                    and localized_key in {_title_key(title) for title in _series_native_titles(row)}]
                source_matches = (list(linked_matches.values()) or exact_native_title_matches
                                  or matched_by_title or native_title_matches)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            source_matches = []
        if not source_matches:
            if relations_only:
                return {'success': True, 'relations': {}, 'recommendations': []}
            similar = self._similar_data(
                gateway, target, permission, libraries, visible, check_rating, db_type, limit,
                use_cache=False)
            return {'success': True, 'relations': {}, 'recommendations': similar['items']}

        source_ids = [row['id'] for row in source_matches]
        source_rows = self._source_series_rows(source_ids)
        if not source_rows:
            similar = self._similar_data(
                gateway, target, permission, libraries, visible, check_rating, db_type, limit,
                use_cache=False)
            return {'success': True, 'relations': {}, 'recommendations': similar['items']}

        relation_ids = {kind: [] for kind in RELATION_KINDS}
        recommendations = []
        for row in source_rows.values():
            for kind, ids in _series_relation_ids(row).items():
                for value in ids:
                    if value not in relation_ids[kind]:
                        relation_ids[kind].append(value)
            try:
                values = json.loads(row['source_manga_updates_response_recommendations'] or '[]')
            except (TypeError, ValueError):
                values = []
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, dict) and _recommendation_slug(value) and all(
                        _recommendation_slug(old) != _recommendation_slug(value) for old in recommendations):
                        recommendations.append(value)

        # Automatic relations come only from the matched source records.
        # Never traverse a related work to infer another edge or its type.
        all_ids = list(dict.fromkeys(value for values in relation_ids.values() for value in values))
        slugs = list(dict.fromkeys(key for value in recommendations for key in _recommendation_keys(value)))
        try:
            with sqlite3.connect(index_path.as_uri() + '?mode=ro', uri=True) as db:
                db.row_factory = sqlite3.Row
                by_id = {}
                if all_ids:
                    placeholders = ','.join('?' for _ in all_ids)
                    by_id = {row['id']: dict(row) for row in db.execute(
                        'SELECT id, series_type, native_title, native_key, ko_titles, manga_updates_id, native_titles FROM series_lookup WHERE id IN (' + placeholders + ')',
                        all_ids)}
                by_slug = {slug: [dict(row) for row in db.execute(
                    'SELECT id, series_type, native_title, native_key, ko_titles, manga_updates_id, native_titles FROM series_lookup WHERE manga_updates_id = ?',
                    (slug,))] for slug in slugs}
        except (OSError, sqlite3.Error):
            by_id, by_slug = {}, {}

        candidates = list(by_id.values()) + [row for rows in by_slug.values() for row in rows]
        korean_titles = list(dict.fromkeys(
            [str(title).strip() for title in local_titles if str(title or '').strip()] +
            [title for row in candidates for title in json.loads(row['ko_titles'] or '[]') if str(title).strip()]))
        native_titles = list(dict.fromkeys(
            title for row in candidates for title in _series_native_titles(row)))
        local_books = []
        if korean_titles or native_titles:
            localized_series_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
            content_kind_sql = _optional_column_sql(gateway, 'libraries', 'l', 'content_kind')
            identity_conditions = []
            query_params = []
            if korean_titles:
                placeholders = ','.join('?' for _ in korean_titles)
                title_patterns = [
                    re.sub(r'([!%_])', r'!\1', str(title)) + '%[%]'
                    for title in korean_titles
                ]
                pattern_conditions = ' OR '.join(
                    "(b.series_name LIKE ? ESCAPE '!' OR b.series_alias LIKE ? ESCAPE '!')"
                    for _ in title_patterns
                )
                identity_conditions.append(
                    '(b.series_name IN (' + placeholders + ') OR b.series_alias IN ('
                    + placeholders + ') OR ' + pattern_conditions + ')')
                query_params.extend(korean_titles)
                query_params.extend(korean_titles)
                query_params.extend(pattern for pattern in title_patterns for _ in range(2))
            if native_titles and localized_series_sql != 'NULL':
                native_placeholders = ','.join('?' for _ in native_titles)
                identity_conditions.append(
                    localized_series_sql + ' IN (' + native_placeholders + ')')
                query_params.extend(native_titles)
            volume_sql = _optional_column_sql(gateway, 'books', 'b', 'document_volume_index')
            local_books = gateway.fetch_all(
                'SELECT b.id, b.library_id, ' + content_kind_sql + ' AS content_kind, b.series_name, b.series_alias, '
                + localized_series_sql + ' AS localized_series, b.cover_image, b.cover_updated_at, '
                + volume_sql + ' AS volume_index, '
                'b.author, b.publisher, b.books_lv, b.genre, b.tags, '
                'b.file_path, b.file_format, b.file_mtime, b.file_size '
                'FROM books b LEFT JOIN libraries l ON l.id = b.library_id '
                'WHERE COALESCE(b.is_deleted, 0) = 0 AND '
                '(' + ' OR '.join(identity_conditions) + ')' +
                permission + ' ORDER BY b.id',
                (*query_params, *libraries))
        books_by_title = {}
        books_by_localized = {}
        for book in local_books:
            if not visible(book):
                continue
            # A relation can point to a distinct external edition with the
            # same native title. Exclude only the current library's own
            # series, not a manga adaptation in another library with the
            # same Korean title as the novel (or vice versa).
            if (str(book['library_id']) == str(target['library_id'])
                    and book['series_name'] == target['series_name']):
                continue
            for name in (book['series_name'], book['series_alias']):
                key = _series_title_key(name)
                if key:
                    books_by_title.setdefault(key, []).append(book)
            localized_key = _title_key(_localized_series_value(book))
            if localized_key:
                books_by_localized.setdefault(localized_key, []).append(book)

        def local_item(series):
            native_keys = {_title_key(title) for title in _series_native_titles(series) if _title_key(title)}
            if not native_keys:
                return None
            try:
                titles = json.loads(series['ko_titles'] or '[]')
            except (TypeError, ValueError):
                titles = []
            # A related work without a Korean title has no proven Korean
            # identity. Using the *current* work's title here made an
            # unowned NANA fanbook appear as the owned series "나나".
            matches = []
            for title in titles:
                for book in books_by_title.get(_series_title_key(title), []):
                    if not _series_type_matches_library(series.get('series_type'), book.get('content_kind')):
                        continue
                    book['localized_series'] = _localized_series_value(book)
                    if (not book['localized_series'] or
                        _title_key(book['localized_series']) in native_keys) and (
                        not check_rating or check_rating(db_type, book['id'])
                    ) and book not in matches:
                        matches.append(book)
            # Some Series.db relations have no Korean alias.  The local book
            # can still be linked by the original/native title saved in
            # ``localized_series`` during metadata matching.
            for native_key in native_keys:
                for book in books_by_localized.get(native_key, []):
                    if (_series_type_matches_library(series.get('series_type'), book.get('content_kind'))
                        and (not check_rating or check_rating(db_type, book['id']))
                        and book not in matches):
                        matches.append(book)
            if not matches:
                return None
            matches.sort(key=lambda book: (
                str(book['library_id']) != str(target['library_id']),
                not bool(book['cover_image']), int(book['id'])))
            book = matches[0]
            same_library = [item for item in matches if str(item['library_id']) == str(book['library_id'])]
            def representative_volume(item):
                key = _row_volume_key({
                    'volume_index': item.get('volume_index'),
                    'title_alias': item.get('series_alias'),
                    'title': item.get('series_name'),
                    'file_path': item.get('file_path'),
                })
                try:
                    value = float(key) if key else float('inf')
                except (TypeError, ValueError):
                    value = float('inf')
                # 100000 is BookOasis's sentinel for a standalone/special item,
                # not a real volume number in a multi-volume series.
                return value if 0 < value < 100000 else float('inf')

            representative = min(same_library, key=lambda item: (
                not bool(item.get('cover_image')),
                representative_volume(item), int(item['id'])))
            from services.book_service import get_cover_image_with_t

            return {
                'book_id': representative['id'], 'series_name': representative['series_name'],
                'display_name': re.sub(r'\s*\[[^\[\]]+\]\s*$', '',
                                       representative['series_alias'] or representative['series_name']).strip(),
                'localized_series': representative['localized_series'] or series.get('native_title', ''),
                'library_id': representative['library_id'],
                'cover': get_cover_image_with_t(
                    representative.get('cover_image'), representative.get('cover_updated_at')),
                'author': representative['author'], 'publisher': representative['publisher'],
                'book_count': len(same_library),
                'series_type': str(series.get('series_type') or 'other').strip().casefold(),
            }

        def work_key(item):
            return _series_title_key(item['series_name'])

        relations = {}
        graph_items = {}
        relation_seen = set()
        for kind, ids in relation_ids.items():
            items, seen = [], set()
            for series_id in ids:
                series = by_id.get(series_id)
                if not series:
                    continue
                item = local_item(series)
                key = work_key(item) if item else None
                # Series.db stores reciprocal links in more than one relation
                # bucket (for example a sequel can also be listed as a
                # spin-off). Keep the first, most specific bucket only so the
                # detail page does not render the same work repeatedly.
                if item and key not in seen and key not in relation_seen:
                    items.append(item)
                    seen.add(key)
                    relation_seen.add(key)
                if include_graph and item and key in relation_seen:
                    graph_items[series_id] = item
                if len(items) >= limit:
                    break
            if items:
                relations[kind] = items

        graph_result = {}
        if include_graph and graph_items:
            # One bounded source query. It never adds nodes or changes the
            # direct relation categories used by the existing card list.
            graph_result['relation_graph'] = {'edges': self._source_graph_edges(
                self._source_series_rows(list(graph_items)), graph_items)}
        if relations_only:
            return {'success': True, 'relations': relations, 'recommendations': [], **graph_result}
        related_keys = {work_key(item) for items in relations.values() for item in items}
        recommended, seen = [], set()
        for source in recommendations:
            matches = [series for key in _recommendation_keys(source) for series in by_slug.get(key, [])]
            for series in matches:
                item = local_item(series)
                key = work_key(item) if item else None
                if item and key not in related_keys and key not in seen:
                    recommended.append(dict(item, recommendation_source='manga_updates'))
                    seen.add(key)
                    break

        similar = self._similar_data(
            gateway, target, permission, libraries, visible, check_rating, db_type, limit,
            include_random_fallback=False, use_cache=False)['items']
        for item in similar:
            key = work_key(item)
            if key not in related_keys and key not in seen:
                recommended.append(dict(item, recommendation_source='similarity'))
                seen.add(key)
                if len(recommended) >= limit:
                    break
        if not recommended:
            recommended = self._random_genre_tag_recommendations(
                gateway, target, permission, libraries, visible, check_rating, db_type, limit,
                excluded=related_keys)
        return {'success': True, 'relations': relations, 'recommendations': recommended[:limit],
                **graph_result}

    def _matching_book_rows(self, gateway, target, permission, libraries, groups, random_order=False):
        condition, values = _term_filter(groups)
        if not condition:
            return []
        order = 'b.id DESC'
        if random_order:
            order = 'RAND()' if getattr(gateway, '_engine', '') in ('mariadb', 'mysql') else 'RANDOM()'
        localized_series_sql = _optional_column_sql(gateway, 'books', 'b', 'localized_series')
        volume_sql = _optional_column_sql(gateway, 'books', 'fb', 'document_volume_index')
        volume_order = (f'CASE WHEN {volume_sql} > 0 AND {volume_sql} < 100000 '
                        f'THEN {volume_sql} ELSE 100000 END, fb.id ASC')
        return gateway.fetch_all(
            'SELECT b.id, b.series_name, b.series_alias, ' + localized_series_sql + ' AS localized_series, '
            'b.library_id, b.author, b.cover_updated_at, '
            'b.books_lv, b.genre, b.tags, b.cover_image, '
            'fc.cover_image AS first_cover, fc.cover_updated_at AS first_cover_updated_at '
            'FROM books b LEFT JOIN books fc ON fc.id = (SELECT fb.id FROM books fb '
            'WHERE fb.series_name = b.series_name AND fb.library_id = b.library_id '
            'AND COALESCE(fb.is_deleted, 0) = 0 AND fb.cover_image IS NOT NULL '
            "AND fb.cover_image <> '' ORDER BY " + volume_order + " LIMIT 1) "
            'WHERE COALESCE(b.is_deleted, 0) = 0 '
            "AND b.series_name IS NOT NULL AND b.series_name <> '' AND b.series_name <> ?" + permission +
            ' AND ' + condition + ' ORDER BY ' + order + ' LIMIT 400',
            (target['series_name'], *libraries, *values))

    def _random_genre_tag_recommendations(self, gateway, target, permission, libraries,
                                          visible, check_rating, db_type, limit, excluded=()):
        groups = {field: _recommendation_tokens(field, target[field]) for field in ('genre', 'tags')}
        rows = self._matching_book_rows(
            gateway, target, permission, libraries, groups, random_order=True)
        from services.book_service import get_cover_image_with_t

        target_names = {_series_title_key(value) for value in (target['series_name'], target['series_alias'])
                        if _series_title_key(value)}
        excluded = set(excluded)
        found, found_by_both = {}, {}
        for row in rows:
            if not visible(row) or (check_rating and not check_rating(db_type, row['id'])):
                continue
            shared_genres = groups['genre'] & _recommendation_tokens('genre', row['genre'])
            shared_tags = groups['tags'] & _recommendation_tokens('tags', row['tags'])
            if _series_title_key(row['series_name']) in target_names or (not shared_genres and not shared_tags):
                continue
            item = {
                'book_id': row['id'], 'series_name': row['series_name'],
                'display_name': re.sub(r'\s*\[[^\[\]]+\]\s*$', '',
                                       row['series_alias'] or row['series_name']).strip(),
                'localized_series': row['localized_series'], 'library_id': row['library_id'],
                'author': row['author'], 'recommendation_source': 'genre_tag_fallback', 'cover': get_cover_image_with_t(
                    row['first_cover'] or row['cover_image'], row.get('first_cover_updated_at')),
            }
            key = (_series_title_key(item['series_name']), item['library_id'])
            work = _series_title_key(item['series_name'])
            if work not in excluded and key not in found:
                found[key] = item
            if work not in excluded and groups['genre'] and groups['tags'] and shared_genres and shared_tags:
                found_by_both.setdefault(key, item)
        return list((found_by_both or found).values())[:limit]

    def _similar_data(self, gateway, target, permission, libraries, visible, check_rating, db_type, limit,
                      include_random_fallback=True, use_cache=True):
        signature = json.dumps([
            db_type, target, libraries, session.get('user_id'), session.get('content_rating_max', 18)
        ], sort_keys=True, ensure_ascii=False)
        cache_key = 'similar-v7:' + hashlib.sha256(signature.encode()).hexdigest()
        if use_cache:
            try:
                cached = self.cache_get(cache_key)
                if cached:
                    items = json.loads(cached)
                    items = [item for item in items if
                             not check_rating or check_rating(db_type, item['book_id'])][:limit]
                    if items or not include_random_fallback:
                        return {'success': True, 'items': items}
                    return {'success': True, 'items': self._random_genre_tag_recommendations(
                        gateway, target, permission, libraries, visible, check_rating, db_type, limit)}
            except (ValueError, TypeError):
                pass

        groups = {
            'author': tokens(target['author']),
            'genre': _recommendation_tokens('genre', target['genre']),
            'tags': _recommendation_tokens('tags', target['tags']),
        }
        rows = self._matching_book_rows(gateway, target, permission, libraries, groups)
        ranked = {}
        from services.book_service import get_cover_image_with_t

        target_names = {_series_title_key(value) for value in (target['series_name'], target['series_alias'])
                        if _series_title_key(value)}
        for row in rows:
            if not visible(row):
                continue
            shared_author = groups['author'] & tokens(row['author'])
            shared_genres = groups['genre'] & _recommendation_tokens('genre', row['genre'])
            shared_tags = groups['tags'] & _recommendation_tokens('tags', row['tags'])
            shared_descriptors = len(shared_genres | shared_tags)
            score = 6 * len(shared_author) + shared_descriptors
            # Generic catalog tags do not count. Keep a candidate only when it
            # shares an author or at least two genre/tag descriptors.
            if (not shared_author and shared_descriptors < 2) or _series_title_key(row['series_name']) in target_names:
                continue
            key = (_series_title_key(row['series_name']), row['library_id'])
            item = {
                'book_id': row['id'], 'series_name': row['series_name'],
                'display_name': re.sub(r'\s*\[[^\[\]]+\]\s*$', '',
                                       row['series_alias'] or row['series_name']).strip(),
                'localized_series': row['localized_series'], 'library_id': row['library_id'],
                'author': row['author'], 'recommendation_source': 'similarity', 'score': score, 'cover': get_cover_image_with_t(
                    row['first_cover'] or row['cover_image'], row.get('first_cover_updated_at')),
            }
            if key not in ranked or score > ranked[key]['score']:
                ranked[key] = item
        items = sorted(ranked.values(), key=lambda item: (-item['score'], item['series_name']))[:24]
        if use_cache:
            self.cache_set(cache_key, json.dumps(items, ensure_ascii=False), ttl=120)
        if check_rating:
            items = [item for item in items if check_rating(db_type, item['book_id'])]
        if not items and include_random_fallback:
            items = self._random_genre_tag_recommendations(
                gateway, target, permission, libraries, visible, check_rating, db_type, limit)
        return {'success': True, 'items': items[:limit]}

    def _media_data(self, gateway, db_type, book_id, mode, limit, admin, permission, libraries):
        # 테이블과 필드는 검증된 세션에 대한 고정 매핑만 사용한다.
        audio = db_type == 'audiobook'
        table, field = ('audiobooks', 'author') if audio else ('videos', 'genres')
        target = gateway.fetch_one(
            f'SELECT b.id, b.title, b.library_id, b.{field} AS terms FROM {table} b '
            'WHERE b.id = ? AND COALESCE(b.is_deleted, 0) = 0' + permission,
            (book_id, *libraries))
        if not target:
            return {'success': False, 'error': '미디어를 찾을 수 없거나 접근 권한이 없습니다.'}
        if mode == 'files':
            library = gateway.fetch_one('SELECT name FROM libraries WHERE id = ?', (target['library_id'],))
            scope = gateway.fetch_one(
                'SELECT COUNT(*) AS books, COUNT(DISTINCT library_id) AS libraries FROM audiobooks '
                'WHERE title = ? OR folder_name = ?', (target['title'], target['title'])) if audio and admin else None
            # 크기와 경로는 코어 상세 컨텍스트의 트랙/에피소드 데이터를 사용한다.
            return {'success': True, 'files': [], 'can_edit': audio and admin, 'edit_scope': scope, 'library_name': library['name'] if library else '', 'library_id': target['library_id']}
        terms = tokens(target['terms'])
        if not terms or not audio:
            return {'success': True, 'items': []}
        values = ['%' + term.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
                  for term in sorted(terms)[:12]]
        clauses = ' OR '.join([f"LOWER(b.{field}) LIKE ? ESCAPE '!'" for _ in values])
        # ponytail: 후보 400개 한도. 대형 미디어 서재의 누락이 문제면 토큰 인덱스로 확장한다.
        rows = gateway.fetch_all(
            f'SELECT b.id, b.title, b.library_id, b.{field} AS terms FROM {table} b '
            'WHERE b.id <> ? AND COALESCE(b.is_deleted, 0) = 0' + permission +
            ' AND (' + clauses + ') ORDER BY b.id DESC LIMIT 400', (book_id, *libraries, *values))
        items = []
        for row in rows:
            common = terms & tokens(row['terms'])
            if common:
                items.append({'book_id': row['id'], 'series_name': row['title'], 'library_id': row['library_id'],
                              'author': row['terms'] if audio else '',
                              'cover': f"/api/media/{table}/{row['id']}/cover", 'file_format': '',
                              'score': len(common)})
        items.sort(key=lambda item: (-item['score'], item['series_name']))
        return {'success': True, 'items': items[:limit]}
