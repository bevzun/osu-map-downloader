"""Build-time web asset minifier and in-memory compressed bundler.

Reads app/web/{index.html,style.css,i18n.js,app.js}, minifies CSS/JS, inlines
them into a single HTML document, compresses + masks the payload, and writes
app/core/_embedded_web.py for compilation into native binaries.
"""
from __future__ import annotations

import argparse
import os
import re
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
WEB_DIR = APP / "web"
DEFAULT_OUT = APP / "core" / "_embedded_web.py"

_STYLE_TAG = '<link rel="stylesheet" href="style.css">'
_I18N_TAG = '<script src="i18n.js"></script>'
_APP_TAG = '<script src="app.js"></script>'
_CLOSING_SCRIPT_RE = re.compile(r"</script", re.IGNORECASE)


def minify_css(src: str) -> str:
    import rcssmin

    return str(rcssmin.cssmin(src))


def minify_js(src: str) -> str:
    import rjsmin

    return str(rjsmin.jsmin(src))


def _escape_inline_script(js: str) -> str:
    return _CLOSING_SCRIPT_RE.sub(r"<\\/script", js)


def _replace_once(html: str, target: str, replacement: str, label: str) -> str:
    count = html.count(target)
    if count != 1:
        raise ValueError(f"Expected exactly 1 occurrence of {label} ({target!r}), found {count}")
    return html.replace(target, replacement, 1)


def build_html(web_dir: Path = WEB_DIR) -> str:
    index_html = (web_dir / "index.html").read_text(encoding="utf-8")
    css = minify_css((web_dir / "style.css").read_text(encoding="utf-8"))
    i18n_js = _escape_inline_script(minify_js((web_dir / "i18n.js").read_text(encoding="utf-8")))
    app_js = _escape_inline_script(minify_js((web_dir / "app.js").read_text(encoding="utf-8")))

    html = _replace_once(index_html, _STYLE_TAG, f"<style>{css}</style>", "style.css")
    html = _replace_once(html, _I18N_TAG, f"<script>{i18n_js}</script>", "i18n.js")
    html = _replace_once(html, _APP_TAG, f"<script>{app_js}</script>", "app.js")
    return html


def _xor_bytes(data: bytes, key: bytes) -> bytes:
    klen = len(key)
    return bytes(b ^ key[i % klen] for i, b in enumerate(data))


def write_embedded_module(out_path: Path = DEFAULT_OUT, web_dir: Path = WEB_DIR) -> Path:
    html = build_html(web_dir)
    compressed = zlib.compress(html.encode("utf-8"), level=9)
    key = os.urandom(32)
    payload = _xor_bytes(compressed, key)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    code = (
        '"""Auto-generated embedded web UI bundle. Do not commit."""\n'
        "from __future__ import annotations\n\n"
        "import zlib\n\n"
        f"_KEY = {key!r}\n"
        f"_PAYLOAD = {payload!r}\n\n\n"
        "def get_html() -> str:\n"
        "    k = _KEY\n"
        "    kl = len(k)\n"
        "    raw = bytes(b ^ k[i % kl] for i, b in enumerate(_PAYLOAD))\n"
        '    return zlib.decompress(raw).decode("utf-8")\n'
    )
    out_path.write_text(code, encoding="utf-8")
    return out_path


def clean_embedded_module(out_path: Path = DEFAULT_OUT) -> bool:
    if out_path.exists():
        out_path.unlink()
        return True
    return False


def main():
    ap = argparse.ArgumentParser(description="Build or clean app/core/_embedded_web.py")
    ap.add_argument("--clean", action="store_true", help="Remove generated _embedded_web.py")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="Output Python module path")
    args = ap.parse_args()
    out_path = Path(args.out)
    if args.clean:
        removed = clean_embedded_module(out_path)
        print(f"clean: {'removed' if removed else 'not present'} {out_path}")
    else:
        written = write_embedded_module(out_path)
        print(f"wrote {written} ({written.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
