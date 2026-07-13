#!/usr/bin/env python3
"""Safely archive one or more public web pages as Markdown."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urldefrag, unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

import import_pipeline as pipeline

try:
    import trafilatura
except Exception:  # optional higher-quality extractor
    trafilatura = None


USER_AGENT = "Codex-WebToMarkdown/2.0 (+local archival workflow)"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".avif"}
REDIRECT_CODES = {301, 302, 303, 307, 308}
FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n?", re.S)
STYLE_IMAGE_RE = re.compile(r"background(?:-image)?\s*:\s*url\((['\"]?)(.*?)\1\)", re.I)


def safe_slug(value: str) -> str:
    value = pipeline.repair_text(value).strip().lower()
    value = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "-", value)
    value = re.sub(r"\s+", "-", value)
    return re.sub(r"-+", "-", value).strip("-. ")[:80] or "web-page"


def yaml_value(value: object) -> str:
    if value is None or value == "":
        return '""'
    return json.dumps(value, ensure_ascii=False)


def strip_frontmatter(markdown: str) -> str:
    return FRONTMATTER_RE.sub("", markdown, count=1).strip() + "\n"


def content_hash(body: str) -> str:
    without_image_locations = re.sub(r"(!\[[^\]]*\])\([^)]+\)", r"\1(image)", body)
    normalized = re.sub(r"\s+", " ", without_image_locations).strip()
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compose_markdown(body: str, metadata: dict[str, object]) -> str:
    ordered = (
        "title", "source_url", "final_url", "canonical_url", "author",
        "published_at", "fetched_at", "language", "extractor", "content_hash",
    )
    lines = ["---"]
    for key in ordered:
        lines.append(f"{key}: {yaml_value(metadata.get(key, ''))}")
    lines.extend(["---", "", body.strip(), ""])
    return "\n".join(lines)


def existing_hash(text: str) -> str:
    match = re.search(r"(?m)^content_hash:\s*[\"']?([^\s\"']+)", text)
    return match.group(1) if match else content_hash(strip_frontmatter(text))


def existing_source_url(path: Path) -> str:
    if not path.exists():
        return ""
    match = re.search(r"(?m)^source_url:\s*(.+?)\s*$", path.read_text(encoding="utf-8"))
    if not match:
        return ""
    with contextlib.suppress(Exception):
        return str(json.loads(match.group(1)))
    return match.group(1).strip("\"'")


def choose_output_path(output_dir: Path, title: str, url: str) -> Path:
    candidate = output_dir / f"{safe_slug(title)}.md"
    owner = existing_source_url(candidate)
    if not owner or owner == url:
        return candidate
    suffix = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    return output_dir / f"{safe_slug(title)}-{suffix}.md"


def validate_url(url: str, allow_private: bool, allowed_domains: set[str]) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Only http(s) URLs with a hostname are supported: {url}")
    hostname = parsed.hostname.lower().rstrip(".")
    if allowed_domains and not any(hostname == item or hostname.endswith("." + item) for item in allowed_domains):
        raise ValueError(f"Domain is not allowed: {hostname}")
    if allow_private:
        return url.strip()
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(hostname, parsed.port or 0, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname {hostname}: {exc}") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"Private or special-use address is blocked: {hostname} -> {ip}")
    return url.strip()


def read_limited_response(response: requests.Response, max_bytes: int) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared and int(declared) > max_bytes:
        raise ValueError(f"Response exceeds size limit ({declared} > {max_bytes} bytes)")
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response exceeds size limit ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_response(
    session: requests.Session,
    url: str,
    args: argparse.Namespace,
    *,
    max_bytes: int,
) -> requests.Response:
    current = url
    for redirect_count in range(args.max_redirects + 1):
        current = validate_url(current, args.allow_private_network, args.allowed_domains_set)
        response = session.get(current, timeout=args.timeout, stream=True, allow_redirects=False)
        if response.status_code in REDIRECT_CODES and response.headers.get("Location"):
            response.close()
            if redirect_count == args.max_redirects:
                raise ValueError("Redirect limit exceeded")
            current = urljoin(current, response.headers["Location"])
            continue
        response.raise_for_status()
        response._content = read_limited_response(response, max_bytes)
        response._content_consumed = True
        response.url = current
        return response
    raise ValueError("Redirect limit exceeded")


class RobotsPolicy:
    def __init__(self, session: requests.Session, args: argparse.Namespace):
        self.session = session
        self.args = args
        self.cache: dict[str, RobotFileParser | None] = {}

    def allows(self, url: str) -> bool:
        if self.args.ignore_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self.cache:
            parser = RobotFileParser()
            parser.set_url(origin + "/robots.txt")
            try:
                response = fetch_response(self.session, parser.url, self.args, max_bytes=1024 * 1024)
                parser.parse(pipeline.decode_response_text(response).splitlines())
                self.cache[origin] = parser
            except requests.HTTPError as exc:
                self.cache[origin] = None if exc.response is not None and exc.response.status_code == 404 else parser
            except Exception:
                self.cache[origin] = None
        parser = self.cache[origin]
        return True if parser is None else parser.can_fetch(self.args.user_agent, url)


def fetch_source(
    session: requests.Session,
    robots: RobotsPolicy,
    url: str,
    args: argparse.Namespace,
) -> tuple[str, str, str, str]:
    if not robots.allows(url):
        raise PermissionError(f"robots.txt disallows this URL: {url}")
    response = fetch_response(session, url, args, max_bytes=args.max_html_bytes)
    text = pipeline.decode_response_text(response)
    content_type = response.headers.get("Content-Type", "")
    final_url = response.url or url

    if args.render in {"auto", "browser"} and pipeline.browser_render_available():
        try:
            rendered = pipeline.render_url_in_browser(
                final_url,
                timeout_ms=int(args.timeout * 1000),
                wait_after_load_ms=args.wait_ms,
                wait_selector=args.wait_selector,
                click_selector=args.click_selector,
                scroll_count=args.scroll,
            )
            rendered_url = validate_url(rendered.get("url") or final_url, args.allow_private_network, args.allowed_domains_set)
            html = rendered.get("html") or text
            if len(html.encode("utf-8")) > args.max_html_bytes:
                raise ValueError("Browser-rendered HTML exceeds size limit")
            return html, rendered_url, content_type, f"browser:{rendered.get('browser', 'chromium')}"
        except Exception:
            if args.render == "browser":
                raise
    elif args.render == "browser":
        raise RuntimeError("Playwright is not installed; browser rendering is unavailable")
    return text, final_url, content_type, "http"


def meta_content(soup: BeautifulSoup, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            value = node.get("content") or node.get("href") or node.get("datetime") or node.get_text(" ", strip=True)
            if value:
                return pipeline.repair_text(str(value)).strip()
    return ""


def extract_metadata(html: str, page_url: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    canonical = meta_content(soup, ('link[rel="canonical"]',))
    return {
        "canonical_url": urljoin(page_url, canonical) if canonical else page_url,
        "author": meta_content(soup, ('meta[name="author"]', 'meta[property="article:author"]', '[rel="author"]')),
        "published_at": meta_content(soup, ('meta[property="article:published_time"]', 'meta[name="date"]', 'time[datetime]')),
        "language": (soup.html.get("lang", "") if soup.html else "") or meta_content(soup, ('meta[http-equiv="content-language"]',)),
    }


def discover_links(html: str, page_url: str, root_host: str) -> list[str]:
    links: set[str] = set()
    soup = BeautifulSoup(html, "html.parser")
    for anchor in soup.find_all("a", href=True):
        absolute, _ = urldefrag(urljoin(page_url, anchor["href"].strip()))
        parsed = urlparse(absolute)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.hostname.lower() == root_host:
            links.add(absolute)
    return sorted(links)


def extract_html(page_url: str, source: str) -> tuple[str, str, str]:
    title, fallback_html = pipeline.extract_main_html(page_url, source)
    if trafilatura is not None:
        with contextlib.suppress(Exception):
            extracted = trafilatura.extract(
                source,
                output_format="html",
                include_links=True,
                include_images=True,
                include_tables=True,
                favor_recall=True,
            )
            if extracted and len(BeautifulSoup(extracted, "html.parser").get_text(" ", strip=True)) >= 120:
                return title, extracted, "trafilatura"
    return title, fallback_html, "builtin"


def pick_image_source(image) -> str:
    src = (image.get("src") or image.get("data-src") or image.get("data-original") or "").strip()
    srcset = (image.get("srcset") or image.get("data-srcset") or "").strip()
    if srcset:
        candidates = [item.strip().split()[0] for item in srcset.split(",") if item.strip()]
        if candidates:
            src = candidates[-1]
    return src


def expose_css_images(soup: BeautifulSoup) -> None:
    for node in soup.select('[style*="background"]'):
        match = STYLE_IMAGE_RE.search(node.get("style", ""))
        if match and match.group(2):
            image = soup.new_tag("img", src=match.group(2), alt=node.get("aria-label", ""))
            node.append(image)


def image_extension(url: str, content_type: str) -> str:
    suffix = Path(unquote(urlparse(url).path)).suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        return ".jpg" if suffix == ".jpeg" else suffix
    guessed = mimetypes.guess_extension(content_type.split(";", 1)[0].strip()) or ".png"
    return ".jpg" if guessed == ".jpe" else guessed


def download_images(
    session: requests.Session,
    html: str,
    page_url: str,
    asset_dir: Path,
    markdown_path: Path,
    args: argparse.Namespace,
) -> tuple[str, dict[str, int]]:
    soup = BeautifulSoup(html, "html.parser")
    expose_css_images(soup)
    images = soup.find_all("img")
    asset_dir.mkdir(parents=True, exist_ok=True)
    stats = {"total": len(images), "downloaded": 0, "reused": 0, "failed": 0}
    link_prefix = Path(os.path.relpath(asset_dir, markdown_path.parent)).as_posix()
    known_hashes = {path.stem.split("-")[-1]: path for path in asset_dir.glob("image-*.*")}

    for index, image in enumerate(images, start=1):
        src = pick_image_source(image)
        image_url = urljoin(page_url, src) if src else ""
        if not src or index > args.max_images or urlparse(image_url).scheme not in {"http", "https"}:
            if image_url:
                image["src"] = image_url
            stats["failed"] += 1
            continue
        try:
            response = fetch_response(session, image_url, args, max_bytes=args.max_image_bytes)
            content_type = response.headers.get("Content-Type", "").lower()
            if content_type and not content_type.startswith("image/"):
                raise ValueError(f"not an image: {content_type}")
            digest = hashlib.sha256(response.content).hexdigest()[:16]
            ext = image_extension(response.url or image_url, content_type)
            target = known_hashes.get(digest) or asset_dir / f"image-{digest}{ext}"
            if target.exists():
                stats["reused"] += 1
            else:
                target.write_bytes(response.content)
                known_hashes[digest] = target
                stats["downloaded"] += 1
            image["src"] = f"{link_prefix}/{target.name}"
        except Exception:
            image["src"] = image_url
            stats["failed"] += 1
        for attr in ("data-src", "data-original", "srcset", "data-srcset"):
            image.attrs.pop(attr, None)
    if stats["downloaded"] == 0 and stats["reused"] == 0:
        with contextlib.suppress(OSError):
            asset_dir.rmdir()
    return str(soup), stats


def absolutize_images(html: str, page_url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    expose_css_images(soup)
    for image in soup.find_all("img"):
        src = pick_image_source(image)
        if src:
            image["src"] = urljoin(page_url, src)
        for attr in ("data-src", "data-original", "srcset", "data-srcset"):
            image.attrs.pop(attr, None)
    return str(soup)


def write_result(path: Path, markdown: str, args: argparse.Namespace) -> tuple[str, Path | None]:
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if old and existing_hash(old) == existing_hash(markdown):
        return "unchanged", None
    if old and args.update == "skip":
        return "skipped", None
    diff_path = None
    if old and args.diff:
        diff_text = "".join(difflib.unified_diff(old.splitlines(True), markdown.splitlines(True), fromfile=str(path), tofile=str(path)))
        diff_path = path.with_suffix(path.suffix + ".diff")
        if not args.dry_run:
            diff_path.write_text(diff_text, encoding="utf-8")
    if args.dry_run:
        return "would-update" if old else "would-create", diff_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if old and args.update == "backup":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_suffix(path.suffix + f".{stamp}.bak"))
    path.write_text(markdown, encoding="utf-8")
    return "updated" if old else "created", diff_path


def scrape_one(
    session: requests.Session,
    robots: RobotsPolicy,
    url: str,
    output_path: Path | None,
    args: argparse.Namespace,
) -> tuple[dict[str, object], list[str]]:
    source, final_url, content_type, render_mode = fetch_source(session, robots, url, args)
    parsed = urlparse(final_url)
    fallback = Path(parsed.path).stem.replace("-", " ").replace("_", " ").strip() or parsed.netloc
    page_metadata = extract_metadata(source, final_url) if pipeline.looks_like_html(source) else {
        "canonical_url": final_url, "author": "", "published_at": "", "language": ""
    }
    discovered = discover_links(source, final_url, parsed.hostname.lower()) if pipeline.looks_like_html(source) else []
    title = args.title.strip()
    extractor = "builtin"
    detected_type = "html"
    image_stats = {"total": 0, "downloaded": 0, "reused": 0, "failed": 0}

    if pipeline.is_markdown_like(final_url, content_type, source):
        title = title or pipeline.extract_title_from_markdown(source, fallback)
        body = strip_frontmatter(pipeline.normalize_markdown(source, title, final_url))
        detected_type = "markdown"
    elif pipeline.is_plain_text_like(content_type, source):
        first_line = next((line.strip() for line in source.splitlines() if line.strip()), fallback)
        title = title or first_line[:100] or fallback
        body = strip_frontmatter(pipeline.plain_text_to_markdown(source, title))
        detected_type = "text"
    else:
        detected_title, main_html, extractor = extract_html(final_url, source)
        title = title or detected_title or fallback
        slug = safe_slug(title)
        path = output_path or choose_output_path(args.output_dir_path, title, url)
        asset_dir = Path(args.assets_dir).expanduser().resolve() if args.assets_dir else path.parent / "assets" / slug
        if args.no_images or args.dry_run or (path.exists() and args.update == "skip"):
            main_html = absolutize_images(main_html, final_url)
        else:
            main_html, image_stats = download_images(session, main_html, final_url, asset_dir, path, args)
        body = strip_frontmatter(pipeline.html_to_markdown(main_html, title, final_url))

    path = output_path or choose_output_path(args.output_dir_path, title, url)
    digest = content_hash(body)
    metadata = {
        "title": title,
        "source_url": url,
        "final_url": final_url,
        **page_metadata,
        "fetched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "extractor": extractor,
        "content_hash": digest,
    }
    markdown = compose_markdown(body, metadata)
    status, diff_path = write_result(path, markdown, args)
    return {
        "status": status, "path": str(path), "url": url, "final_url": final_url,
        "title": title, "type": detected_type, "render": render_mode,
        "extractor": extractor, "content_hash": digest, "images": image_stats,
        "diff": str(diff_path) if diff_path else "",
    }, discovered


def load_urls(args: argparse.Namespace) -> list[str]:
    urls = list(args.urls)
    if args.url_file:
        for line in Path(args.url_file).read_text(encoding="utf-8-sig").splitlines():
            value = line.strip()
            if value and not value.startswith("#"):
                urls.append(value)
    return list(dict.fromkeys(urls))


def run(args: argparse.Namespace) -> list[dict[str, object]]:
    seeds = load_urls(args)
    if not seeds:
        raise ValueError("Provide at least one URL or --url-file")
    if args.output and (len(seeds) != 1 or args.crawl):
        raise ValueError("--output is only valid for one URL without --crawl")
    write_manifest = bool(args.crawl or args.url_file or len(seeds) > 1)
    args.output_dir_path = Path(args.output_dir).expanduser().resolve()
    args.allowed_domains_set = {item.lower().strip(". ") for item in args.allowed_domain if item.strip()}
    session = requests.Session()
    session.headers.update({"User-Agent": args.user_agent})
    robots = RobotsPolicy(session, args)
    previous_paths: dict[str, Path] = {}
    previous_manifest = args.output_dir_path / ".scrape-manifest.json"
    if write_manifest and previous_manifest.exists():
        with contextlib.suppress(Exception):
            previous = json.loads(previous_manifest.read_text(encoding="utf-8"))
            previous_paths = {
                item["url"]: Path(item["path"])
                for item in previous.get("results", [])
                if item.get("url") and item.get("path") and Path(item["path"]).exists()
            }
    queue = deque((url, 0, urlparse(url).hostname.lower() if urlparse(url).hostname else "") for url in seeds)
    seen: set[str] = set()
    results: list[dict[str, object]] = []

    while queue and len(results) < args.max_pages:
        url, depth, root_host = queue.popleft()
        normalized, _ = urldefrag(url)
        if normalized in seen:
            continue
        seen.add(normalized)
        explicit_output = Path(args.output).expanduser().resolve() if args.output else previous_paths.get(normalized)
        try:
            result, links = scrape_one(session, robots, normalized, explicit_output, args)
            results.append(result)
            if args.crawl and depth < args.max_depth:
                for link in links:
                    if urlparse(link).hostname and urlparse(link).hostname.lower() == root_host and link not in seen:
                        queue.append((link, depth + 1, root_host))
        except Exception as exc:
            results.append({"status": "failed", "url": normalized, "error": str(exc)})
            if args.fail_fast:
                break
        if queue and args.delay > 0:
            time.sleep(args.delay)

    if not args.dry_run and write_manifest:
        args.output_dir_path.mkdir(parents=True, exist_ok=True)
        manifest = args.output_dir_path / ".scrape-manifest.json"
        manifest.write_text(json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Safely archive public web pages as Markdown.")
    parser.add_argument("urls", nargs="*", help="Public http(s) URLs")
    parser.add_argument("--url-file", help="UTF-8 file containing one URL per line")
    parser.add_argument("-o", "--output", help="Destination .md file for one URL")
    parser.add_argument("--output-dir", default=".", help="Directory for batch/crawl output")
    parser.add_argument("--assets-dir", help="Custom image directory (single-page use recommended)")
    parser.add_argument("--crawl", action="store_true", help="Follow same-host links")
    parser.add_argument("--max-depth", type=int, default=1, help="Same-host crawl depth")
    parser.add_argument("--max-pages", type=int, default=100, help="Maximum pages per run")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay between pages in seconds")
    parser.add_argument("--allowed-domain", action="append", default=[], help="Allow only this domain; repeatable")
    parser.add_argument("--allow-private-network", action="store_true", help="Explicitly allow localhost/private IPs")
    parser.add_argument("--ignore-robots", action="store_true", help="Ignore robots.txt only when authorized")
    parser.add_argument("--max-html-mb", type=float, default=20, help="Maximum HTML response size")
    parser.add_argument("--max-image-mb", type=float, default=15, help="Maximum size per image")
    parser.add_argument("--max-redirects", type=int, default=5)
    parser.add_argument("--no-images", action="store_true", help="Keep absolute remote image URLs")
    parser.add_argument("--max-images", type=int, default=100)
    parser.add_argument("--render", choices=("auto", "browser", "http"), default="auto")
    parser.add_argument("--wait-selector", default="", help="Wait for a visible CSS selector in browser mode")
    parser.add_argument("--click-selector", default="", help="Click one CSS selector after load")
    parser.add_argument("--wait-ms", type=int, default=1200, help="Post-load wait in milliseconds")
    parser.add_argument("--scroll", type=int, default=1, help="Number of full-page scrolls")
    parser.add_argument("--title", default="", help="Override title (single page recommended)")
    parser.add_argument("--update", choices=("overwrite", "skip", "backup"), default="overwrite")
    parser.add_argument("--diff", action="store_true", help="Write a .diff file when existing content changes")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and compare without writing files")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--user-agent", default=USER_AGENT)
    parser.add_argument("--fail-fast", action="store_true")
    return parser


def validate_args(args: argparse.Namespace) -> None:
    for name in ("max_depth", "max_pages", "max_images", "max_redirects", "scroll", "wait_ms"):
        if getattr(args, name) < 0:
            raise ValueError(f"--{name.replace('_', '-')} must be zero or greater")
    if args.max_pages < 1 or args.max_html_mb <= 0 or args.max_image_mb <= 0 or args.timeout <= 0 or args.delay < 0:
        raise ValueError("Page limits, byte limits, and timeout must be positive; delay cannot be negative")
    args.max_html_bytes = int(args.max_html_mb * 1024 * 1024)
    args.max_image_bytes = int(args.max_image_mb * 1024 * 1024)


def main() -> int:
    args = build_parser().parse_args()
    try:
        validate_args(args)
        results = run(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for result in results:
        if result["status"] == "failed":
            print(f"FAILED {result['url']}: {result['error']}", file=sys.stderr)
        else:
            images = result["images"]
            print(f"{result['status'].upper():12} {result['path']} images={images['downloaded']}/{images['total']} title={result['title']}")
    summary = {status: sum(1 for item in results if item["status"] == status) for status in sorted({item["status"] for item in results})}
    print("summary=" + json.dumps(summary, ensure_ascii=False))
    return 1 if any(item["status"] == "failed" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
