# Dresdner News Archive Exporter

This repository is a migration toolkit for moving the Dresdner Fecht-Club news archive from the public Jimdo site into WordPress.

It does two production-relevant jobs:

- exports the public archive into stable local artifacts
- imports those artifacts into WordPress through either WXR or the REST API

The exporter targets `https://www.dresdner-fecht-club.de/news/`, discovers posts through the site sitemap when available, preserves post HTML, downloads referenced assets, and emits WordPress-oriented output formats.

## Production status

The current workflow is suitable for real migration use if you want a repeatable import process rather than a one-off manual copy.

- sitemap-based discovery reaches beyond the visible 99-post listing
- local asset archiving avoids dependency on the old Jimdo media URLs after cutover
- REST import supports media upload, post HTML rewriting, skip-existing behavior, and resumable progress tracking
- WXR output is also available when a browser-driven WordPress import is preferred

## Prerequisites

- Linux or another environment with Python 3.10+
- network access to the source site and target WordPress site
- a WordPress account with permission to create posts and upload media
- a WordPress application password for REST imports

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## Recommended production workflow

### 1. Export the archive

```bash
python3 export_dresdner_news.py \
  --output-dir exports/dfc-news \
  --output-format all \
  --rss-file feed.xml
```

### 2. Rehearse the WordPress import

```bash
python3 import_wordpress.py \
  --site-url https://your-wordpress-site.example \
  --username your-user \
  --application-password 'xxxx xxxx xxxx xxxx xxxx xxxx' \
  --input-file exports/dfc-news/wordpress-posts-import.json \
  --manifest-file exports/dfc-news/archive_manifest.json \
  --assets-dir exports/dfc-news/assets \
  --media-cache-file exports/dfc-news/.media-import-cache.json \
  --progress-file exports/dfc-news/.import-progress.json \
  --import-media \
  --skip-existing \
  --dry-run
```

### 3. Run the live import

```bash
python3 import_wordpress.py \
  --site-url https://your-wordpress-site.example \
  --username your-user \
  --application-password 'xxxx xxxx xxxx xxxx xxxx xxxx' \
  --input-file exports/dfc-news/wordpress-posts-import.json \
  --manifest-file exports/dfc-news/archive_manifest.json \
  --assets-dir exports/dfc-news/assets \
  --media-cache-file exports/dfc-news/.media-import-cache.json \
  --progress-file exports/dfc-news/.import-progress.json \
  --import-media \
  --skip-existing
```

If the live import is interrupted, rerun the exact same command. The importer reuses the media cache and skips posts already recorded in the progress file.

## What the export contains

Each export directory can contain these files:

- `archive.json`: REST response-like archive output for preservation and inspection
- `wordpress-posts-import.json`: create-payload JSON for `POST /wp/v2/posts`
- `wordpress-export.xml`: WXR file for the built-in WordPress importer
- `archive_manifest.json`: source metadata and per-post asset mapping
- `assets/`: downloaded media files
- `feed.xml`: optional RSS 2.0 feed derived from the archive

This JSON-plus-assets layout is stable for production migration work because post content, media metadata, and binary files are kept separate but linked through the manifest.

## Discovery scope

- the visible news page only advertises the latest 99 posts
- the sitemap exposes dated article URLs beyond that list
- the exporter prefers `sitemap.xml`, which currently exposes 531 article-style URLs
- if the sitemap is unavailable, the exporter falls back to discovery from the `news/` page

## Export usage

Basic example:

```bash
python3 export_dresdner_news.py --output-dir archive_output
```

Useful options:

```bash
python3 export_dresdner_news.py --limit 10
python3 export_dresdner_news.py --skip-assets
python3 export_dresdner_news.py --skip-existing
python3 export_dresdner_news.py --output-format rest-api
python3 export_dresdner_news.py --output-format rest-import
python3 export_dresdner_news.py --output-format wxr
python3 export_dresdner_news.py --output-format all
python3 export_dresdner_news.py --asset-url-mode local
python3 export_dresdner_news.py --asset-url-mode remote
python3 export_dresdner_news.py --rss-file archived-feed.xml
python3 export_dresdner_news.py --rss-file ""
```

A live progress bar (via `tqdm`) reports asset downloads while the export runs, showing
how many assets were newly downloaded versus reused. By default every asset is fetched again
(rewrite everything); pass `--skip-existing` to reuse assets already present in the output
`assets/` directory so re-runs only download what is missing.

## Output targets

- `rest-api`: writes `archive.json` as a WordPress REST response-like array. In `auto` asset mode it rewrites HTML to local asset paths.
- `rest-import`: writes `wordpress-posts-import.json` as create-payload JSON for scripts that call `POST /wp/v2/posts`. In `auto` asset mode it keeps remote asset URLs.
- `wxr`: writes `wordpress-export.xml` for the built-in WordPress importer under `Tools > Import`. In `auto` asset mode it keeps remote asset URLs.
- `all`: writes all three outputs in one run.

`--asset-url-mode auto` chooses the safer default per target:

- local asset paths for archive-style JSON
- remote asset URLs for `rest-import` and `wxr`, where keeping reachable source URLs is safer unless you also run the media-aware REST importer

## Importing into WordPress

### Built-in WordPress importer

Use the `wxr` output when you want the closest out-of-the-box WordPress import.

1. Run the exporter with `--output-format wxr` or use the generated `wordpress-export.xml` from an `all` export.
2. In WordPress admin, go to `Tools > Import`.
3. Install the `WordPress` importer if it is not installed yet.
4. Click `Run Import` and upload `wordpress-export.xml`.
5. Assign the imported content to an existing user or create a new one during import.
6. Finish the import.

Operational notes:

- the generated WXR keeps image URLs remote by default, so imported posts still reference the source site images
- this is the lowest-friction route for content-only import
- if the old site will disappear, use the REST importer with `--import-media` instead

### REST API import

Use `wordpress-posts-import.json` if you want to import with your own script against `POST /wp/v2/posts`.

Typical flow:

1. Create a WordPress application password for an admin or editor account.
2. Export with `--output-format rest-import`.
3. Read `wordpress-posts-import.json`.
4. POST each object to `/wp-json/wp/v2/posts` using Basic Auth with the application password.

Example Python outline:

```python
import json
import requests

with open("wordpress-posts-import.json", "r", encoding="utf-8") as handle:
  posts = json.load(handle)

session = requests.Session()
session.auth = ("your-user", "your-application-password")

for post in posts:
  response = session.post(
    "https://your-wordpress-site.example/wp-json/wp/v2/posts",
    json=post,
    timeout=60,
  )
  response.raise_for_status()
```

There is also a ready-made importer script in this project:

```bash
python import_wordpress.py \
  --site-url https://your-wordpress-site.example \
  --username your-user \
  --application-password 'xxxx xxxx xxxx xxxx xxxx xxxx' \
  --input-file exports/your-export/rest-import/wordpress-posts-import.json \
  --skip-existing
```

Useful flags:

- `--dry-run`: print what would be imported without creating posts
- `--skip-existing`: skip posts whose slug already exists on the target site
- `--media-cache-file`: persist uploaded media mappings across reruns so the importer can reuse already-uploaded files
- `--progress-file`: persist post-level creation progress so interrupted runs can resume without recreating finished posts

### REST API import with media upload

If the old site URLs will disappear, use an asset-backed export plus the importer's media upload mode.

Recommended flow:

1. Create an export without `--skip-assets` so you have a local `assets/` directory and `archive_manifest.json`.
2. Use `wordpress-posts-import.json` as the post payload source.
3. Point the importer at the matching `archive_manifest.json` and `assets/` directory.
4. Enable `--import-media` so each archived file is uploaded to the WordPress media library before the post is created.
5. The importer rewrites post HTML from the old source URLs or local archive paths to the new WordPress media URLs.

Example:

```bash
python import_wordpress.py \
  --site-url https://your-wordpress-site.example \
  --username your-user \
  --application-password 'xxxx xxxx xxxx xxxx xxxx xxxx' \
  --input-file exports/asset-backed/wordpress-posts-import.json \
  --manifest-file exports/asset-backed/archive_manifest.json \
  --assets-dir exports/asset-backed/assets \
  --media-cache-file exports/asset-backed/.media-import-cache.json \
  --progress-file exports/asset-backed/.import-progress.json \
  --import-media \
  --skip-existing
```

Recommended production import sequence:

1. Run once with `--dry-run` to validate credentials, file paths, and payload shape.
2. Run the real import with both `--media-cache-file` and `--progress-file` enabled.
3. If the import is interrupted, rerun the exact same command. The importer will skip posts already recorded in the progress file and reuse previously uploaded media from the media cache.
4. Keep the generated cache files until you have verified the migration on the WordPress side.

What this gives you:

- images no longer depend on the old Jimdo URLs
- duplicate archived files are only uploaded once per import run
- reruns can reuse the persistent media cache instead of uploading the same files again
- the first uploaded image can be used as `featured_media` when the post payload has none

## Operational guidance

- Keep the export directory unchanged between dry-run and live import so the manifest, asset paths, cache files, and progress file remain consistent.
- Keep `.media-import-cache.json` and `.import-progress.json` until the migration has been verified on the target WordPress instance.
- Use `--skip-existing` on reruns unless you explicitly want duplicate-post failures from WordPress.
- Prefer importing into a staging WordPress instance first, then repeat the same validated command against production.
- Do not delete the archived `assets/` directory until you have verified that imported posts reference WordPress-hosted media instead of the original Jimdo URLs.

### Archive-only output

`archive.json` is primarily for preservation, inspection, and later transformation. It is close to the WordPress REST response shape, but it is not the preferred file for direct import.

## Output shape

`archive.json` contains a direct post array:

```json
[ 
  {
    "id": 1,
    "date": "2026-05-14T11:04:53",
    "date_gmt": "2026-05-14T09:04:53",
    "guid": {"rendered": "https://www.dresdner-fecht-club.de/..."},
    "slug": "deutschen-mannschaftsmeisterschaften-der-veteranen-in-erfurt",
    "status": "publish",
    "type": "post",
    "link": "https://www.dresdner-fecht-club.de/...",
    "title": {"rendered": "..."},
    "content": {"rendered": "<div>...</div>", "protected": false},
    "excerpt": {"rendered": "<p>...</p>\n", "protected": false},
    "author": 0,
    "featured_media": 0,
    "comment_status": "closed",
    "ping_status": "closed",
    "sticky": false,
    "template": "",
    "format": "standard",
    "categories": [],
    "tags": [],
    "class_list": ["post-1", "post", "type-post", "status-publish", "format-standard", "hentry"],
    "_links": {
      "self": [{"href": "/wp-json/wp/v2/posts/1"}],
      "collection": [{"href": "/wp-json/wp/v2/posts"}]
    }
  }
]
```

`archive_manifest.json` contains the archive-specific side data:

```json
{
  "source": {
    "site": "https://www.dresdner-fecht-club.de/",
    "feed": "https://www.dresdner-fecht-club.de/rss/blog",
    "schema_target": "wp/v2/posts",
    "output_format": "all",
    "asset_url_mode": "auto"
  },
  "count": 99,
  "assets_by_post": {
    "1": [
      {
        "source_url": "https://image.jimcdn.com/...",
        "local_path": "assets/image-1234567890.jpg"
      }
    ]
  }
}
```

## Repository contents

- `export_dresdner_news.py`: exporter and archive builder
- `import_wordpress.py`: REST importer with media upload, cache reuse, and resume support
- `requirements.txt`: Python dependencies
- `README.md`: operational documentation

## Notes

- The source site is Jimdo, not WordPress, so the script uses the public Jimdo RSS feed at `https://www.dresdner-fecht-club.de/rss/blog`.
- Jimdo embeds full post HTML inside the feed description, which is more stable than scraping the rendered page.
- The exporter now prefers sitemap-based article discovery because it reaches substantially more posts than the visible 99-item news page.
- `wordpress-export.xml` is the closest option to an out-of-the-box WordPress import because it targets the native WXR importer.
- `wordpress-posts-import.json` is intended for scripted imports against the WordPress REST API, not the browser importer.
- `import_wordpress.py` automates REST imports, which is useful when the browser-based importer is too manual or you want repeatable imports.
- Local asset downloads are preserved in `assets/`, but WordPress will not automatically ingest those local files unless you also build a media import step. The import-oriented outputs therefore default to remote asset URLs in `auto` mode.