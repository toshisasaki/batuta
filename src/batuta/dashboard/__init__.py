from pathlib import Path

_STATIC_DIR = Path(__file__).resolve().parent / "static"

_MIME_TYPES: dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json; charset=utf-8",
    "sw.js": "application/javascript; charset=utf-8",
}


def load_static_asset(filename: str) -> tuple[bytes, str]:
    """Loads a static PWA dashboard asset and returns (content_bytes, content_type)."""
    safe_name = Path(filename).name
    asset_path = _STATIC_DIR / safe_name
    if not asset_path.is_file():
        raise FileNotFoundError(f"Dashboard asset not found: {safe_name}")
    content_type = _MIME_TYPES.get(safe_name, "application/octet-stream")
    return asset_path.read_bytes(), content_type
