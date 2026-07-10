#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from bs4 import XMLParsedAsHTMLWarning
import warnings
import xml.etree.ElementTree as ET

try:
    from tqdm import tqdm as _tqdm
except ImportError:  # pragma: no cover - tqdm is an optional convenience dependency
    _tqdm = None


class _FallbackBar:
    """Minimal drop-in used when tqdm is not installed."""

    def __init__(self, iterable=None, **kwargs) -> None:
        self.iterable = iterable if iterable is not None else []

    def __iter__(self):
        yield from self.iterable

    def update(self, _n: int = 1) -> None:
        pass

    def set_postfix(self, **_kwargs) -> None:
        pass

    def set_description(self, _desc: str) -> None:
        pass

    def close(self) -> None:
        pass

    def __enter__(self) -> "_FallbackBar":
        return self

    def __exit__(self, *_exc) -> None:
        pass


def progress_bar(iterable=None, **kwargs):
    """Return a tqdm progress bar, or a no-op fallback when tqdm is absent."""
    if _tqdm is not None:
        return _tqdm(iterable, **kwargs)
    return _FallbackBar(iterable, **kwargs)


BASE_URL = "https://www.dresdner-fecht-club.de/"
RSS_URL = urljoin(BASE_URL, "rss/blog")
NEWS_URL = urljoin(BASE_URL, "news/")
SITEMAP_URL = urljoin(BASE_URL, "sitemap.xml")
DEFAULT_OUTPUT_DIR = Path("archive_output")
USER_AGENT = "dresdner-news-archive/1.0 (+https://www.dresdner-fecht-club.de/)"
REQUEST_TIMEOUT = 30
WP_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"
CONTENT_NAMESPACE = "{http://purl.org/rss/1.0/modules/content/}encoded"
DESCRIPTION_TAG = "description"
ASSET_ATTRS = ("src", "href", "data-src", "data-href", "poster")
SRCSET_ATTRS = ("srcset", "data-srcset")
OUTPUT_FORMATS = ("rest-api", "rest-import", "wxr", "all")
ASSET_URL_MODES = ("auto", "local", "remote")
ARTICLE_PATH_RE = re.compile(r"^/20\d{2}/\d{2}/\d{2}/[^/]+/$")


@dataclass
class AssetRecord:
    source_url: str
    local_path: str
    sha256: str
    content_type: str | None
    size: int


@dataclass
class PreparedPost:
    post_id: int
    source_item: dict
    local_html: str
    remote_html: str
    assets: list[AssetRecord]


class AssetStore:
    def __init__(self, output_dir: Path, skip_existing: bool = False) -> None:
        self.output_dir = output_dir
        self.skip_existing = skip_existing
        self.url_to_asset: dict[str, AssetRecord] = {}
        self.sha_to_asset: dict[str, AssetRecord] = {}
        self.asset_index = 0
        self.downloaded = 0
        self.skipped = 0

    def _register(self, url: str, asset: AssetRecord) -> AssetRecord:
        self.url_to_asset[url] = asset
        self.sha_to_asset.setdefault(asset.sha256, asset)
        return asset

    def _load_existing(self, url: str) -> AssetRecord | None:
        """Reuse an asset already on disk from a previous run, without re-fetching it."""
        stem = build_asset_stem(url, self.asset_index)
        assets_dir = self.output_dir / "assets"
        matches = sorted(assets_dir.glob(f"{stem}.*"))
        if not matches:
            return None
        target_path = matches[0]
        content = target_path.read_bytes()
        return AssetRecord(
            source_url=url,
            local_path=target_path.relative_to(self.output_dir).as_posix(),
            sha256=hashlib.sha256(content).hexdigest(),
            content_type=mimetypes.guess_type(target_path.name)[0],
            size=len(content),
        )

    def resolve(self, session: requests.Session, url: str) -> AssetRecord:
        if url in self.url_to_asset:
            return self.url_to_asset[url]

        self.asset_index += 1

        if self.skip_existing:
            existing = self._load_existing(url)
            if existing is not None:
                self.skipped += 1
                return self._register(url, existing)

        response = session.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        content = response.content
        content_type = response.headers.get("Content-Type")
        sha256 = hashlib.sha256(content).hexdigest()
        self.downloaded += 1

        if sha256 in self.sha_to_asset:
            asset = self.sha_to_asset[sha256]
            self.url_to_asset[url] = asset
            return asset

        relative_path = build_asset_path(url, content_type, self.asset_index)
        target_path = self.output_dir / relative_path
        ensure_directory(target_path.parent)
        target_path.write_bytes(content)
        asset = AssetRecord(
            source_url=url,
            local_path=relative_path.as_posix(),
            sha256=sha256,
            content_type=content_type,
            size=len(content),
        )
        return self._register(url, asset)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export the Dresdner Fechtclub Jimdo news feed into WordPress-like JSON."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory that will receive archive.json, assets/, and optional RSS output.",
    )
    parser.add_argument(
        "--rss-file",
        default="feed.xml",
        help="RSS file name to write inside the output directory. Use an empty value to skip RSS output.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Only export the newest N items.",
    )
    parser.add_argument(
        "--skip-assets",
        action="store_true",
        help="Keep original remote asset URLs instead of downloading them.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Reuse assets already present in the output 'assets/' directory instead of re-downloading them. "
        "Without this flag every asset is fetched again (rewrite everything).",
    )
    parser.add_argument(
        "--output-format",
        choices=OUTPUT_FORMATS,
        default="rest-api",
        help="Choose the export target: WordPress REST response-like JSON, REST create payload JSON, WXR XML, or all of them.",
    )
    parser.add_argument(
        "--asset-url-mode",
        choices=ASSET_URL_MODES,
        default="auto",
        help="Control whether saved HTML rewrites asset URLs to local files or keeps remote URLs. 'auto' chooses local for archive JSON and remote for import-oriented outputs.",
    )
    return parser.parse_args()


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def fetch_text(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    response.encoding = response.encoding or response.apparent_encoding or "utf-8"
    return response.text


def ensure_directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "post"


def strip_xml_declaration(value: str) -> str:
    return re.sub(r"^\s*<\?xml[^>]+\?>", "", value).strip()


def excerpt_from_html(html: str, limit: int = 220) -> str:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    if len(text) <= limit:
        return text
    shortened = text[: limit - 1].rsplit(" ", 1)[0].rstrip()
    return f"{shortened}…"


def render_excerpt_html(text: str) -> str:
    return f"<p>{html.escape(text)}</p>\n"


def clean_description_html(raw_html: str) -> str:
    cleaned = strip_xml_declaration(raw_html)
    return cleaned


def parse_sitemap_article_links(sitemap_xml: str) -> list[str]:
    root = ET.fromstring(sitemap_xml)
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    links: list[str] = []
    seen: set[str] = set()
    for loc in root.findall("sm:url/sm:loc", namespace):
        text = (loc.text or "").strip()
        if not text:
            continue
        parsed = urlparse(text)
        if parsed.netloc != urlparse(BASE_URL).netloc:
            continue
        if not ARTICLE_PATH_RE.match(parsed.path):
            continue
        if text in seen:
            continue
        seen.add(text)
        links.append(text)
    return links


def parse_article_links(index_html: str) -> list[str]:
    soup = BeautifulSoup(index_html, "html.parser")
    links: list[str] = []
    seen: set[str] = set()
    for anchor in soup.select("a.j-blog-header, a.blogreadmore"):
        href = anchor.get("href")
        if not href:
            continue
        absolute = urljoin(BASE_URL, href)
        if absolute in seen:
            continue
        seen.add(absolute)
        links.append(absolute)
    return links


def parse_article_page(article_html: str, url: str) -> dict:
    soup = BeautifulSoup(article_html, "html.parser")
    title_node = soup.select_one("h1.j-blog-post--headline") or soup.select_one("h1.j-blog-headline")
    content_node = soup.select_one("div.post.j-blog-content")
    published_node = soup.select_one('meta[property="article:published_time"]')

    if title_node is None or content_node is None or published_node is None:
        raise ValueError(f"Could not parse required article fields from {url}")

    title = title_node.get_text(" ", strip=True)
    published_raw = published_node.get("content", "").strip()
    if not published_raw:
        raise ValueError(f"Could not parse article publish date from {url}")

    return {
        "title": title,
        "link": url,
        "guid": url,
        "pub_date_raw": format_article_pub_date(published_raw),
        "content_html": str(content_node),
    }


def format_article_pub_date(value: str) -> str:
    dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt.strftime("%a, %d %b %Y %H:%M:%S %z")


def discover_items(session: requests.Session) -> list[dict]:
    article_links: list[str] = []
    try:
        sitemap_xml = fetch_text(session, SITEMAP_URL)
        article_links = parse_sitemap_article_links(sitemap_xml)
    except (requests.RequestException, ET.ParseError):
        article_links = []

    if not article_links:
        index_html = fetch_text(session, NEWS_URL)
        article_links = parse_article_links(index_html)

    items: list[dict] = []
    for link in progress_bar(article_links, desc="Fetching articles", unit="page"):
        article_html = fetch_text(session, link)
        items.append(parse_article_page(article_html, link))
    return items


def parse_rss_items(feed_xml: str) -> list[dict]:
    root = ET.fromstring(feed_xml)
    items: list[dict] = []
    for item in root.findall("./channel/item"):
        title = item.findtext("title", default="").strip()
        link = item.findtext("link", default="").strip()
        guid = item.findtext("guid", default=link).strip()
        pub_date_raw = item.findtext("pubDate", default="").strip()
        description = item.findtext(DESCRIPTION_TAG, default="")
        encoded = item.findtext(CONTENT_NAMESPACE, default="")
        content_html = clean_description_html(encoded or description)
        items.append(
            {
                "title": unescape(title),
                "link": link,
                "guid": guid,
                "pub_date_raw": pub_date_raw,
                "content_html": content_html,
            }
        )
    return items


def parse_pub_date(value: str) -> datetime:
    dt = parsedate_to_datetime(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def choose_asset_source(tag, attr: str) -> str | None:
    if attr in SRCSET_ATTRS:
        candidates = []
        for part in tag.get(attr, "").split(","):
            token = part.strip().split(" ", 1)[0]
            if token:
                candidates.append(token)
        return candidates[-1] if candidates else None
    if attr == "href" and tag.name == "a":
        data_href = tag.get("data-href")
        href = tag.get("href")
        if data_href:
            return data_href
        if href and href != "javascript:":
            return href
        return None
    value = tag.get(attr)
    return value if value and value != "javascript:" else None


def resolve_asset(
    source: str,
    session: requests.Session,
    download_assets: bool,
    rewrite_to_local: bool,
    asset_store: AssetStore | None,
    seen: dict[str, AssetRecord],
    ordered_assets: list[AssetRecord],
) -> str | None:
    absolute_url = urljoin(BASE_URL, source)
    if absolute_url.startswith("mailto:") or absolute_url.startswith("tel:"):
        return None
    if not download_assets or urlparse(absolute_url).scheme not in {"http", "https"}:
        return absolute_url
    if absolute_url not in seen:
        try:
            if asset_store is None:
                raise RuntimeError("asset_store is required when download_assets is enabled")
            seen[absolute_url] = asset_store.resolve(session, absolute_url)
        except requests.RequestException:
            return None
        ordered_assets.append(seen[absolute_url])
    if rewrite_to_local:
        return seen[absolute_url].local_path
    return absolute_url


def build_asset_stem(url: str, index: int) -> str:
    parsed = urlparse(url)
    raw_name = Path(parsed.path).name
    stem_source = raw_name[: -len(Path(raw_name).suffix)] if raw_name else f"asset-{index:04d}"
    stem = slugify(stem_source) or f"asset-{index:04d}"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return f"{stem}-{digest}"


def build_asset_path(url: str, content_type: str | None, index: int) -> Path:
    parsed = urlparse(url)
    raw_name = Path(parsed.path).name
    suffix = Path(raw_name).suffix.lower()
    if not suffix:
        guessed = mimetypes.guess_extension((content_type or "").split(";", 1)[0].strip())
        suffix = guessed or ".bin"
    return Path("assets") / f"{build_asset_stem(url, index)}{suffix}"


def download_asset(session: requests.Session, url: str, output_dir: Path, index: int) -> AssetRecord:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    content = response.content
    content_type = response.headers.get("Content-Type")
    relative_path = build_asset_path(url, content_type, index)
    target_path = output_dir / relative_path
    ensure_directory(target_path.parent)
    target_path.write_bytes(content)
    return AssetRecord(
        source_url=url,
        local_path=relative_path.as_posix(),
        sha256=hashlib.sha256(content).hexdigest(),
        content_type=content_type,
        size=len(content),
    )


def rewrite_asset_urls(
    html: str,
    session: requests.Session,
    download_assets: bool,
    rewrite_to_local: bool,
    asset_store: AssetStore | None,
) -> tuple[str, list[AssetRecord]]:
    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
    soup = BeautifulSoup(html, "html.parser")
    assets: list[AssetRecord] = []
    seen: dict[str, AssetRecord] = {}

    for tag in soup.find_all(True):
        for attr in ASSET_ATTRS:
            source = choose_asset_source(tag, attr)
            if not source:
                continue
            replacement = resolve_asset(
                source,
                session,
                download_assets,
                rewrite_to_local,
                asset_store,
                seen,
                assets,
            )
            if replacement is None:
                continue
            if attr == "href" and tag.name == "a" and tag.get("data-href"):
                tag["data-href"] = replacement
                continue
            tag[attr] = replacement

        for attr in SRCSET_ATTRS:
            original = tag.get(attr)
            if not original:
                continue
            best_source = choose_asset_source(tag, attr)
            if not best_source:
                continue
            replacement = resolve_asset(
                best_source,
                session,
                download_assets,
                rewrite_to_local,
                asset_store,
                seen,
                assets,
            )
            if replacement is None:
                continue
            tag[attr] = replacement

    return str(soup), assets


def build_post_core(item: dict, post_id: int, html: str) -> dict:
    published_at = parse_pub_date(item["pub_date_raw"])
    slug = slugify(urlparse(item["link"]).path.rstrip("/").split("/")[-1] or item["title"])
    excerpt_text = excerpt_from_html(html)
    return {
        "id": post_id,
        "date": published_at.strftime(WP_DATE_FORMAT),
        "date_gmt": published_at.astimezone(timezone.utc).strftime(WP_DATE_FORMAT),
        "guid": {"rendered": item["guid"]},
        "modified": published_at.strftime(WP_DATE_FORMAT),
        "modified_gmt": published_at.astimezone(timezone.utc).strftime(WP_DATE_FORMAT),
        "slug": slug,
        "status": "publish",
        "type": "post",
        "link": item["link"],
        "title": {"rendered": item["title"]},
        "content": {"rendered": html, "protected": False},
        "excerpt": {"rendered": render_excerpt_html(excerpt_text), "protected": False},
        "author": 0,
        "featured_media": 0,
        "comment_status": "closed",
        "ping_status": "closed",
        "sticky": False,
        "template": "",
        "format": "standard",
        "excerpt_text": excerpt_text,
    }


def build_rest_api_post(item: dict, post_id: int, html: str) -> dict:
    core = build_post_core(item, post_id, html)
    excerpt_text = core.pop("excerpt_text")
    return {
        **core,
        "excerpt": {"rendered": render_excerpt_html(excerpt_text), "protected": False},
        "categories": [],
        "tags": [],
        "class_list": [
            f"post-{post_id}",
            "post",
            "type-post",
            "status-publish",
            "format-standard",
            "hentry",
        ],
        "_links": {
            "self": [{"href": f"/wp-json/wp/v2/posts/{post_id}"}],
            "collection": [{"href": "/wp-json/wp/v2/posts"}],
            "about": [{"href": "/wp-json/wp/v2/types/post"}],
            "author": [{"embeddable": True, "href": "/wp-json/wp/v2/users/0"}],
            "replies": [{"embeddable": True, "href": f"/wp-json/wp/v2/comments?post={post_id}"}],
            "version-history": [{"count": 0, "href": f"/wp-json/wp/v2/posts/{post_id}/revisions"}],
            "wp:attachment": [{"href": f"/wp-json/wp/v2/media?parent={post_id}"}],
            "wp:term": [
                {"taxonomy": "category", "embeddable": True, "href": f"/wp-json/wp/v2/categories?post={post_id}"},
                {"taxonomy": "post_tag", "embeddable": True, "href": f"/wp-json/wp/v2/tags?post={post_id}"},
            ],
            "curies": [{"name": "wp", "href": "https://api.w.org/{rel}", "templated": True}],
        },
    }


def build_rest_import_post(item: dict, post_id: int, html: str) -> dict:
    core = build_post_core(item, post_id, html)
    excerpt_text = core.pop("excerpt_text")
    return {
        "date": core["date"],
        "slug": core["slug"],
        "status": core["status"],
        "title": item["title"],
        "content": html,
        "excerpt": render_excerpt_html(excerpt_text),
        "author": core["author"],
        "featured_media": core["featured_media"],
        "comment_status": core["comment_status"],
        "ping_status": core["ping_status"],
        "format": core["format"],
        "sticky": core["sticky"],
        "template": core["template"],
        "categories": [],
        "tags": [],
    }


def write_json_archive(output_dir: Path, posts: list[dict], file_name: str) -> Path:
    archive_path = output_dir / file_name
    archive_path.write_text(json.dumps(posts, ensure_ascii=False, indent=2), encoding="utf-8")
    return archive_path


def write_manifest(
    output_dir: Path,
    posts: list[dict],
    assets_by_post: dict[int, list[dict]],
    output_format: str,
    asset_url_mode: str,
) -> Path:
    manifest_path = output_dir / "archive_manifest.json"
    payload = {
        "source": {
            "site": BASE_URL,
            "feed": RSS_URL,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "generator": "dresdner-news-archive",
            "schema_target": "wp/v2/posts",
            "output_format": output_format,
            "asset_url_mode": asset_url_mode,
        },
        "count": len(posts),
        "assets_by_post": assets_by_post,
    }
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest_path


def build_wxr(prepared_posts: list[PreparedPost]) -> str:
    ET.register_namespace("excerpt", "http://wordpress.org/export/1.2/excerpt/")
    ET.register_namespace("content", "http://purl.org/rss/1.0/modules/content/")
    ET.register_namespace("wfw", "http://wellformedweb.org/CommentAPI/")
    ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
    ET.register_namespace("wp", "http://wordpress.org/export/1.2/")

    rss = ET.Element(
        "rss",
        attrib={"version": "2.0"},
    )
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Dresdner Fechtclub News Archive"
    ET.SubElement(channel, "link").text = BASE_URL
    ET.SubElement(channel, "description").text = "Imported archive from Jimdo feed"
    ET.SubElement(channel, "pubDate").text = datetime.now().astimezone().strftime("%a, %d %b %Y %H:%M:%S %z")
    ET.SubElement(channel, "language").text = "de-DE"
    ET.SubElement(channel, "{http://wordpress.org/export/1.2/}wxr_version").text = "1.2"
    ET.SubElement(channel, "{http://wordpress.org/export/1.2/}base_site_url").text = BASE_URL
    ET.SubElement(channel, "{http://wordpress.org/export/1.2/}base_blog_url").text = BASE_URL
    author = ET.SubElement(channel, "{http://wordpress.org/export/1.2/}author")
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_id").text = "1"
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_login").text = "archive"
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_email").text = "archive@example.invalid"
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_display_name").text = "Archive Import"
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_first_name").text = "Archive"
    ET.SubElement(author, "{http://wordpress.org/export/1.2/}author_last_name").text = "Import"

    for prepared in prepared_posts:
        item = prepared.source_item
        core = build_post_core(item, prepared.post_id, prepared.remote_html)
        excerpt_text = core.pop("excerpt_text")
        post = ET.SubElement(channel, "item")
        ET.SubElement(post, "title").text = item["title"]
        ET.SubElement(post, "link").text = item["link"]
        ET.SubElement(post, "pubDate").text = parse_pub_date(item["pub_date_raw"]).astimezone().strftime("%a, %d %b %Y %H:%M:%S %z")
        ET.SubElement(post, "{http://purl.org/dc/elements/1.1/}creator").text = "archive"
        ET.SubElement(post, "guid", attrib={"isPermaLink": "false"}).text = item["guid"]
        ET.SubElement(post, "description").text = excerpt_text
        ET.SubElement(post, "{http://purl.org/rss/1.0/modules/content/}encoded").text = prepared.remote_html
        ET.SubElement(post, "{http://wordpress.org/export/1.2/excerpt/}encoded").text = render_excerpt_html(excerpt_text)
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_id").text = str(prepared.post_id)
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_date").text = core["date"].replace("T", " ")
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_date_gmt").text = core["date_gmt"].replace("T", " ")
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}comment_status").text = core["comment_status"]
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}ping_status").text = core["ping_status"]
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_name").text = core["slug"]
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}status").text = core["status"]
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_parent").text = "0"
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}menu_order").text = "0"
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_type").text = "post"
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}post_password").text = ""
        ET.SubElement(post, "{http://wordpress.org/export/1.2/}is_sticky").text = "0"

    xml_bytes = ET.tostring(rss, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8")


def write_wxr_file(output_dir: Path, prepared_posts: list[PreparedPost], file_name: str = "wordpress-export.xml") -> Path:
    wxr_path = output_dir / file_name
    wxr_path.write_text(build_wxr(prepared_posts), encoding="utf-8")
    return wxr_path


def build_prepared_posts(
    items: list[dict],
    session: requests.Session,
    output_dir: Path,
    download_assets: bool,
    skip_existing: bool = False,
) -> tuple[list[PreparedPost], AssetStore | None]:
    prepared: list[PreparedPost] = []
    asset_store = AssetStore(output_dir, skip_existing=skip_existing) if download_assets else None
    bar = progress_bar(items, desc="Downloading assets", unit="post")
    for index, item in enumerate(bar, start=1):
        local_html, assets = rewrite_asset_urls(
            item["content_html"],
            session,
            download_assets=download_assets,
            rewrite_to_local=True,
            asset_store=asset_store,
        )
        remote_html, _ = rewrite_asset_urls(
            item["content_html"],
            session,
            download_assets=False,
            rewrite_to_local=False,
            asset_store=None,
        )
        prepared.append(
            PreparedPost(
                post_id=index,
                source_item=item,
                local_html=local_html,
                remote_html=remote_html,
                assets=assets,
            )
        )
        if asset_store is not None:
            bar.set_postfix(downloaded=asset_store.downloaded, reused=asset_store.skipped)
    return prepared, asset_store


def choose_html(prepared: PreparedPost, args: argparse.Namespace, target: str) -> str:
    if args.asset_url_mode == "local":
        return prepared.local_html
    if args.asset_url_mode == "remote":
        return prepared.remote_html
    if target == "rest-api":
        return prepared.local_html
    return prepared.remote_html


def cdata(text: str) -> str:
    return f"<![CDATA[{text}]]>"


def build_rss(posts: list[dict]) -> str:
    pub_date = datetime.now().astimezone().strftime("%a, %d %b %Y %H:%M:%S %z")
    items: list[str] = []
    for post in posts:
        items.append(
            "\n".join(
                [
                    "    <item>",
                    f"      <title>{cdata(post['title']['rendered'])}</title>",
                    f"      <link>{post['link']}</link>",
                    f"      <guid>{post['guid']['rendered']}</guid>",
                    f"      <description>{cdata(post['excerpt']['rendered'])}</description>",
                    f"      <content:encoded>{cdata(post['content']['rendered'])}</content:encoded>",
                    f"      <pubDate>{datetime.fromisoformat(post['date']).astimezone().strftime('%a, %d %b %Y %H:%M:%S %z')}</pubDate>",
                    "    </item>",
                ]
            )
        )
    return "\n".join(
        [
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>",
            "<rss version=\"2.0\" xmlns:content=\"http://purl.org/rss/1.0/modules/content/\">",
            "  <channel>",
            f"    <title>{cdata('Dresdner Fechtclub News Archive')}</title>",
            f"    <link>{BASE_URL}</link>",
            f"    <description>{cdata('Archived news export')}</description>",
            f"    <pubDate>{pub_date}</pubDate>",
            "    <generator>dresdner-news-archive</generator>",
            *items,
            "  </channel>",
            "</rss>",
            "",
        ]
    )


def write_rss_file(output_dir: Path, file_name: str, posts: list[dict]) -> Path:
    rss_path = output_dir / file_name
    rss_path.write_text(build_rss(posts), encoding="utf-8")
    return rss_path


def main() -> int:
    args = parse_args()
    output_dir = ensure_directory(args.output_dir.resolve())
    assets_dir = ensure_directory(output_dir / "assets")
    session = make_session()
    items = discover_items(session)
    if args.limit is not None:
        items = items[: args.limit]

    prepared_posts, asset_store = build_prepared_posts(
        items,
        session,
        output_dir,
        download_assets=not args.skip_assets,
        skip_existing=args.skip_existing,
    )
    assets_by_post = {prepared.post_id: [asset.__dict__ for asset in prepared.assets] for prepared in prepared_posts}

    written_paths: list[Path] = []
    rest_api_posts: list[dict] = []
    if args.output_format in {"rest-api", "all"}:
        rest_api_posts = [
            build_rest_api_post(prepared.source_item, prepared.post_id, choose_html(prepared, args, "rest-api"))
            for prepared in prepared_posts
        ]
        written_paths.append(write_json_archive(output_dir, rest_api_posts, "archive.json"))

    if args.output_format in {"rest-import", "all"}:
        rest_import_posts = [
            build_rest_import_post(prepared.source_item, prepared.post_id, choose_html(prepared, args, "rest-import"))
            for prepared in prepared_posts
        ]
        written_paths.append(write_json_archive(output_dir, rest_import_posts, "wordpress-posts-import.json"))

    if args.output_format in {"wxr", "all"}:
        written_paths.append(write_wxr_file(output_dir, prepared_posts))

    manifest_posts = rest_api_posts if rest_api_posts else [
        build_rest_api_post(prepared.source_item, prepared.post_id, choose_html(prepared, args, "rest-api"))
        for prepared in prepared_posts
    ]
    manifest_path = write_manifest(
        output_dir,
        manifest_posts,
        assets_by_post,
        output_format=args.output_format,
        asset_url_mode=args.asset_url_mode,
    )
    rss_path = None
    if args.rss_file:
        rss_posts = manifest_posts
        rss_path = write_rss_file(output_dir, args.rss_file, rss_posts)

    print(f"Prepared {len(prepared_posts)} posts for export")
    for path in written_paths:
        print(f"Wrote {path}")
    print(f"Wrote archive manifest to {manifest_path}")
    if args.skip_assets:
        print("Assets were left as remote URLs.")
    else:
        asset_count = sum(len(post_assets) for post_assets in assets_by_post.values())
        print(f"Prepared {asset_count} asset references into {assets_dir}")
        if asset_store is not None:
            print(f"  Downloaded {asset_store.downloaded} new, reused {asset_store.skipped} existing")
    if rss_path is not None:
        print(f"Wrote RSS archive to {rss_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())