"""Build dist/OsuMapDownloader.exe using Nuitka (default) or PyInstaller."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
DIST = ROOT / "dist"
BUILD = ROOT / "build"

sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT))

from core.paths import APP_AUTHOR, APP_COPYRIGHT, APP_TITLE, APP_VERSION  # noqa: E402
from tools import build_web_bundle  # noqa: E402


def verify_binary(exe: Path):
    """Ensure built executable contains zero secrets and no plaintext UI strings."""
    data = exe.read_bytes()
    forbidden = [
        b"OSU_CLIENT_SECRET",
        "ключ".encode("utf-8"),
        b"window.I18N",
    ]
    hits = [token for token in forbidden if token in data]
    if hits:
        raise AssertionError(f"Forbidden plaintext tokens found in {exe.name}: {hits}")
    print(f"Binary scan OK: {exe.name} ({len(data) / (1024 * 1024):.1f} MB), zero secrets or plaintext JS.")


def build_nuitka() -> Path:
    icon = APP / "assets" / "icon.ico"
    default_list = APP / "data" / "default_list.json.gz"
    if not icon.is_file():
        raise FileNotFoundError(f"Missing icon: {icon} (run tools/make_icon.py first)")
    if not default_list.is_file():
        raise FileNotFoundError(f"Missing default list: {default_list}")

    BUILD.mkdir(parents=True, exist_ok=True)
    nuitka_out = Path(tempfile.mkdtemp(prefix=f"nuitka_{APP_VERSION}_", dir=BUILD))
    DIST.mkdir(parents=True, exist_ok=True)
    exe = DIST / "OsuMapDownloader.exe"

    try:
        build_web_bundle.write_embedded_module()
        try:
            env = os.environ.copy()
            prev_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{APP}{os.pathsep}{prev_pp}" if prev_pp else str(APP)

            cmd = [
                sys.executable, "-m", "nuitka",
                "--onefile",
                "--windows-console-mode=disable",
                "--assume-yes-for-downloads",
                f"--windows-icon-from-ico={icon}",
                f"--company-name={APP_AUTHOR}",
                f"--product-name={APP_TITLE}",
                f"--file-version={APP_VERSION}.0",
                f"--product-version={APP_VERSION}.0",
                "--file-description=osu! Map Downloader - Download played beatmaps from any osu! profile",
                f"--copyright={APP_COPYRIGHT}",
                f"--output-dir={nuitka_out}",
                "--output-filename=OsuMapDownloader.exe",
                f"--include-data-files={default_list}=data/default_list.json.gz",
                "--include-package=core",
                "--include-package=pythonnet",
                "--include-package=clr_loader",
                "--include-package=rosu_pp_py",
                "--include-package-data=webview",
                "--include-package-data=pythonnet",
                "--include-package-data=clr_loader",
                "--include-package-data=rosu_pp_py",
                "--nofollow-import-to=tests",
                "--nofollow-import-to=tools",
                str(APP / "main.py"),
            ]
            print("Running:", " ".join(cmd))
            subprocess.run(cmd, check=True, cwd=str(ROOT), env=env)
        finally:
            build_web_bundle.clean_embedded_module()

        built = nuitka_out / "OsuMapDownloader.exe"
        if not built.is_file():
            raise FileNotFoundError(f"Expected Nuitka output missing: {built}")

        shutil.copy2(built, exe)
    finally:
        shutil.rmtree(nuitka_out, ignore_errors=True)

    verify_binary(exe)
    print(f"Built {exe} ({exe.stat().st_size / (1024 * 1024):.1f} MB)")
    return exe


def build_pyinstaller() -> Path:
    icon = APP / "assets" / "icon.ico"
    default_list = APP / "data" / "default_list.json.gz"
    if not icon.is_file():
        raise FileNotFoundError(f"Missing icon: {icon} (run tools/make_icon.py first)")
    if not default_list.is_file():
        raise FileNotFoundError(f"Missing default list: {default_list}")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "OsuMapDownloader",
        "--icon", str(icon),
        "--paths", str(APP),
        "--add-data", f"{APP / 'web'};web",
        "--add-data", f"{default_list};data",
        "--collect-all", "webview",
        "--collect-all", "pythonnet",
        "--collect-all", "clr_loader",
        "--collect-all", "rosu_pp_py",
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(ROOT),
        str(APP / "main.py"),
    ]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))

    exe = DIST / "OsuMapDownloader.exe"
    if not exe.is_file():
        raise FileNotFoundError(f"Expected output missing: {exe}")

    verify_no_secrets(exe)
    print(f"Built {exe} ({exe.stat().st_size / (1024 * 1024):.1f} MB)")
    return exe


def verify_no_secrets(exe: Path):
    from PyInstaller.archive.readers import CArchiveReader

    reader = CArchiveReader(str(exe))
    names = list(reader.toc.keys()) if isinstance(reader.toc, dict) else [str(e[5]) for e in reader.toc]
    try:
        pyz = reader.open_embedded_archive("PYZ-00.pyz")
        names.extend(list(pyz.toc.keys()) if isinstance(pyz.toc, dict) else [str(e) for e in pyz.toc])
    except Exception:
        pass
    forbidden_anywhere = ("ключ", ".env", "most_played.csv", "_played.log")
    forbidden_prefixes = ("tools\\", "tools/", "tests\\", "tests/")
    hits = [
        n for n in names
        if any(f in n.lower() for f in forbidden_anywhere)
        or n.lower().startswith(forbidden_prefixes)
    ]
    if hits:
        raise AssertionError(f"Forbidden files found in bundle: {hits}")
    has_web = any(n.startswith("web\\") or n.startswith("web/") for n in names)
    has_data = any("default_list.json.gz" in n for n in names)
    has_rosu = any("rosu_pp_py" in n.lower() for n in names)
    if not (has_web and has_data and has_rosu):
        raise AssertionError(f"Expected bundled data missing (has_web={has_web}, has_data={has_data}, has_rosu={has_rosu})")
    print(f"Archive check OK: {len(names)} TOC entries, rosu_pp_py included, zero secrets/dev files.")


def main():
    ap = argparse.ArgumentParser(description="Build OsuMapDownloader.exe")
    ap.add_argument("--pyinstaller", action="store_true", help="Build with PyInstaller instead of Nuitka")
    args = ap.parse_args()
    if args.pyinstaller:
        build_pyinstaller()
    else:
        build_nuitka()


if __name__ == "__main__":
    main()
