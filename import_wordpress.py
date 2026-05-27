#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import mimetypes
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import WordPress post payloads through the WP REST API.")
    parser.add_argument("--site-url", required=True, help="Base URL of the target WordPress site, e.g. https://example.com")
    parser.add_argument("--username", required=True, help="WordPress username")
    parser.add_argument("--application-password", required=True, help="WordPress application password")
    parser.add_argument(
        "--input-file",
        type=Path,
        default=Path("wordpress-posts-import.json"),
        help="Path to the generated rest-import payload file.",
    )
    parser.add_argument(
        "--manifest-file",
        type=Path,
        help="Path to archive_manifest.json from an asset-backed export. Required for media upload.",
    )
    parser.add_argument(
        "--assets-dir",
        type=Path,
        help="Directory containing archived assets. Defaults to the manifest sibling assets/ directory.",
    )
    parser.add_argument(
        "--import-media",
        action="store_true",
        help="Upload archived media files to WordPress and rewrite post HTML to the new media URLs.",
    )
    parser.add_argument(
        "--media-cache-file",
        type=Path,
        help="JSON file used to persist uploaded media mappings across importer runs.",
    )
    parser.add_argument(
        "--progress-file",
        type=Path,
        help="JSON file used to persist post-level import progress and resume interrupted runs.",
    )
    parser.add_argument("--skip-existing", action="store_true", help="Skip posts whose slug already exists on the target site.")
    parser.add_argument("--dry-run", action="store_true", help="Validate the payloads and print what would be imported without creating posts.")
    return parser.parse_args()


def load_posts(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_manifest(path: Path | None) -> dict | None:
    if path is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def infer_media_cache_file(args: argparse.Namespace) -> Path | None:
    if args.media_cache_file is not None:
        return args.media_cache_file
    if args.manifest_file is None:
        return None
    return args.manifest_file.parent / ".media-import-cache.json"


def load_media_cache(path: Path | None) -> dict[str, dict]:
    if path is None or not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def write_media_cache(path: Path | None, cache: dict[str, dict]) -> None:
    if path is None:
        return
    write_json_file(path, cache)


def infer_progress_file(args: argparse.Namespace) -> Path | None:
    if args.progress_file is not None:
        return args.progress_file
    if args.dry_run:
        return None
    return args.input_file.parent / ".import-progress.json"


def write_json_file(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    temp_path.replace(path)


def load_progress(path: Path | None) -> dict:
    if path is None or not path.exists():
        return {"version": 1, "completed_posts": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    completed_posts = data.get("completed_posts")
    if not isinstance(completed_posts, dict):
        raise ValueError(f"Invalid progress file structure: {path}")
    return data


def progress_key(index: int, post: dict) -> str:
    slug = (post.get("slug") or "").strip()
    return slug or f"index:{index}"


def record_progress(progress: dict, key: str, payload: dict) -> None:
    progress.setdefault("completed_posts", {})[key] = payload


def write_progress(path: Path | None, progress: dict) -> None:
    if path is None:
        return
    write_json_file(path, progress)


def make_session(args: argparse.Namespace) -> requests.Session:
    session = requests.Session()
    session.auth = (args.username, args.application_password)
    return session


def slug_exists(session: requests.Session, site_url: str, slug: str) -> bool:
    response = session.get(
        f"{site_url.rstrip('/')}/wp-json/wp/v2/posts",
        params={"slug": slug, "_fields": "id,slug"},
        timeout=60,
    )
    response.raise_for_status()
    return bool(response.json())


def infer_assets_dir(args: argparse.Namespace) -> Path | None:
    if args.assets_dir is not None:
        return args.assets_dir
    if args.manifest_file is None:
        return None
    return args.manifest_file.parent / "assets"


def content_type_for_file(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def resolve_asset_file(assets_dir: Path, local_path: str) -> Path:
    candidate = Path(local_path)
    if candidate.is_absolute():
        return candidate
    prefixed_candidate = assets_dir.parent / candidate
    if prefixed_candidate.exists():
        return prefixed_candidate
    return assets_dir / candidate


def upload_media(session: requests.Session, site_url: str, file_path: Path, dry_run: bool) -> dict:
    if dry_run:
        return {
            "id": 0,
            "source_url": f"DRY-RUN:{file_path.name}",
            "media_details": {},
            "mime_type": content_type_for_file(file_path),
        }

    with file_path.open("rb") as handle:
        response = session.post(
            f"{site_url.rstrip('/')}/wp-json/wp/v2/media",
            data=handle.read(),
            headers={
                "Content-Disposition": f'attachment; filename="{file_path.name}"',
                "Content-Type": content_type_for_file(file_path),
            },
            timeout=300,
        )
    response.raise_for_status()
    return response.json()


def media_still_exists(session: requests.Session, site_url: str, media: dict, dry_run: bool) -> bool:
    media_id = media.get("id")
    if dry_run:
        return True
    if not media_id:
        return False
    response = session.get(
        f"{site_url.rstrip('/')}/wp-json/wp/v2/media/{media_id}",
        timeout=60,
    )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    refreshed = response.json()
    media.update(
        {
            "id": refreshed.get("id"),
            "source_url": refreshed.get("source_url"),
            "mime_type": refreshed.get("mime_type"),
        }
    )
    return True


def rewrite_post_with_media(
    post: dict,
    assets: list[dict],
    assets_dir: Path,
    session: requests.Session,
    site_url: str,
    upload_cache: dict[str, dict],
    media_cache: dict[str, dict],
    dry_run: bool,
) -> dict:
    rewritten = dict(post)
    content = rewritten.get("content", "")
    excerpt = rewritten.get("excerpt", "")
    first_image_id = None

    for asset in assets:
        local_path = asset.get("local_path")
        if not local_path:
            continue
        if local_path not in upload_cache:
            cached_media = media_cache.get(local_path)
            if cached_media and media_still_exists(session, site_url, cached_media, dry_run):
                upload_cache[local_path] = cached_media
            else:
                file_path = resolve_asset_file(assets_dir, local_path)
                if not file_path.exists():
                    raise FileNotFoundError(f"Missing archived asset: {file_path}")
                upload_cache[local_path] = upload_media(session, site_url, file_path, dry_run)
                media_cache[local_path] = upload_cache[local_path]
        media = upload_cache[local_path]
        target_url = media.get("source_url")
        if not target_url:
            continue

        source_url = asset.get("source_url")
        if source_url:
            content = content.replace(source_url, target_url)
            excerpt = excerpt.replace(source_url, target_url)
        content = content.replace(local_path, target_url)
        excerpt = excerpt.replace(local_path, target_url)

        mime_type = media.get("mime_type") or asset.get("content_type") or ""
        if first_image_id is None and mime_type.startswith("image/"):
            first_image_id = media.get("id")

    rewritten["content"] = content
    rewritten["excerpt"] = excerpt
    if first_image_id and not rewritten.get("featured_media"):
        rewritten["featured_media"] = first_image_id
    return rewritten


def import_posts(args: argparse.Namespace) -> int:
    posts = load_posts(args.input_file)
    manifest = load_manifest(args.manifest_file)
    assets_dir = infer_assets_dir(args)
    media_cache_file = infer_media_cache_file(args)
    progress_file = infer_progress_file(args)
    session = make_session(args)
    endpoint = f"{args.site_url.rstrip('/')}/wp-json/wp/v2/posts"

    if args.import_media:
        if manifest is None:
            raise ValueError("--manifest-file is required when --import-media is enabled")
        if assets_dir is None:
            raise ValueError("--assets-dir could not be determined")
        if not assets_dir.exists():
            raise FileNotFoundError(f"Assets directory does not exist: {assets_dir}")

    upload_cache: dict[str, dict] = {}
    media_cache: dict[str, dict] = load_media_cache(media_cache_file)
    progress = load_progress(progress_file)
    completed_posts = progress.setdefault("completed_posts", {})

    created = 0
    resumed = 0
    skipped = 0
    for index, post in enumerate(posts, start=1):
        slug = post.get("slug", "")
        key = progress_key(index, post)

        if key in completed_posts:
            prior = completed_posts[key]
            print(f"RESUME {slug or key}: already marked {prior.get('status', 'done')}")
            resumed += 1
            continue

        if args.skip_existing and slug and slug_exists(session, args.site_url, slug):
            print(f"SKIP {slug}: already exists")
            if not args.dry_run:
                record_progress(
                    progress,
                    key,
                    {
                        "index": index,
                        "slug": slug,
                        "status": "skipped-existing",
                    },
                )
                write_progress(progress_file, progress)
            skipped += 1
            continue

        payload = post
        if args.import_media:
            post_assets = manifest.get("assets_by_post", {}).get(str(index), [])
            payload = rewrite_post_with_media(
                post,
                post_assets,
                assets_dir,
                session,
                args.site_url,
                upload_cache,
                media_cache,
                args.dry_run,
            )

        if args.dry_run:
            print(f"DRY RUN {slug or post.get('title', '<untitled>')}")
            continue

        response = session.post(endpoint, json=payload, timeout=120)
        response.raise_for_status()
        created_post = response.json()
        print(f"CREATED {created_post.get('id')} {created_post.get('slug')}")
        record_progress(
            progress,
            key,
            {
                "index": index,
                "slug": created_post.get("slug") or slug,
                "status": "created",
                "post_id": created_post.get("id"),
            },
        )
        write_progress(progress_file, progress)
        created += 1

    print(f"Created {created} posts")
    if args.import_media:
        print(f"Uploaded {len(upload_cache)} unique media files")
        if not args.dry_run:
            write_media_cache(media_cache_file, media_cache)
    if args.skip_existing:
        print(f"Skipped {skipped} existing posts")
    if resumed:
        print(f"Resumed past {resumed} already-recorded posts")
    if progress_file is not None and not args.dry_run:
        print(f"Progress saved to {progress_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(import_posts(parse_args()))