#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""En yeni resmi Stockfish sürümünü GitHub'dan indirir ve ./engines/ klasörüne çıkarır.

Kullanım:
    python download_stockfish.py            # en yeni resmi sürümü indir
    python download_stockfish.py --check    # sadece en yeni sürümü ve kurulu motoru göster
"""
from __future__ import annotations

import argparse
import io
import json
import os
import platform
import stat
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ENGINES_DIR = APP_DIR / "engines"
API_URL = "https://api.github.com/repos/official-stockfish/Stockfish/releases/latest"
UA = {"User-Agent": "CustomFish-downloader", "Accept": "application/vnd.github+json"}


def _get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def latest_release() -> dict:
    return json.loads(_get(API_URL).decode("utf-8"))


def pick_asset(release: dict) -> dict:
    """İşletim sistemi ve mimariye uygun resmi paketi seçer."""
    assets = {a["name"]: a for a in release.get("assets", [])}
    system = platform.system().lower()
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if system == "windows":
        prefs = ["stockfish-windows-arm64-universal.zip"] if arm else []
        prefs += ["stockfish-windows-x86-64-universal.zip", "stockfish-windows-x86-64-avx2.zip",
                  "stockfish-windows-x86-64-sse41-popcnt.zip", "stockfish-windows-x86-64.zip"]
    elif system == "darwin":
        prefs = ["stockfish-macos-universal.tar.gz", "stockfish-macos-m1-apple-silicon.tar.gz",
                 "stockfish-macos-x86-64-universal.tar.gz"]
    else:
        prefs = ["stockfish-linux-arm64-universal.tar.gz"] if arm else []
        prefs += ["stockfish-linux-x86-64-universal.tar.gz", "stockfish-linux-x86-64-avx2.tar.gz",
                  "stockfish-linux-x86-64-sse41-popcnt.tar.gz"]
    for name in prefs:
        if name in assets:
            return assets[name]
    # yedek: aynı platform için içinde stockfish geçen herhangi bir paket
    key = "windows" if system == "windows" else ("macos" if system == "darwin" else "linux")
    for name, a in assets.items():
        if key in name and "x86-64" in name:
            return a
    raise RuntimeError("Bu işletim sistemi için uygun Stockfish paketi bulunamadı: " + ", ".join(assets))


def _is_binary_name(name: str) -> bool:
    base = Path(name).name.lower()
    if not base.startswith("stockfish"):
        return False
    suffix = Path(base).suffix.lower()
    return suffix in ("", ".exe")


def extract_binaries(data: bytes, asset_name: str, tag: str) -> list[Path]:
    ENGINES_DIR.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    if asset_name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members = [(n, zf.read(n)) for n in zf.namelist() if _is_binary_name(n) and not n.endswith("/")]
    else:
        members = []
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for m in tf.getmembers():
                if m.isfile() and _is_binary_name(m.name):
                    f = tf.extractfile(m)
                    if f:
                        members.append((m.name, f.read()))
    for name, blob in members:
        base = Path(name).name
        stem, ext = os.path.splitext(base)
        dest = ENGINES_DIR / f"{stem}-{tag}{ext}"
        dest.write_bytes(blob)
        if os.name != "nt":
            dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        out.append(dest)
    return out


def installed_engine_name() -> str | None:
    try:
        import chess.engine
        from customfish_engine import find_stockfish
        path = find_stockfish()
        eng = chess.engine.SimpleEngine.popen_uci(path)
        try:
            return f"{eng.id.get('name', '?')}  ({path})"
        finally:
            eng.quit()
    except Exception as exc:  # pragma: no cover
        return f"bulunamadı ({exc})"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="En yeni resmi Stockfish'i indir")
    ap.add_argument("--check", action="store_true", help="indirmeden sadece sürümleri göster")
    args = ap.parse_args(argv)
    try:
        rel = latest_release()
    except Exception as exc:
        print(f"GitHub'a ulaşılamadı: {exc}", file=sys.stderr)
        return 2
    tag = rel.get("tag_name", "latest")
    print(f"En yeni resmi Stockfish sürümü: {tag}  ({rel.get('published_at', '')})")
    if args.check:
        print("Şu an kullanılan motor:", installed_engine_name())
        return 0
    asset = pick_asset(rel)
    print(f"İndiriliyor: {asset['name']} ({asset.get('size', 0) / 1e6:.1f} MB) ...")
    data = _get(asset["browser_download_url"], timeout=600)
    files = extract_binaries(data, asset["name"], tag)
    if not files:
        print("Paket içinde Stockfish ikilisi bulunamadı.", file=sys.stderr)
        return 1
    for f in files:
        print(f"Kuruldu: {f}")
    print("Şu an kullanılan motor:", installed_engine_name())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
