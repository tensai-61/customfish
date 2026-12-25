#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CustomFish çekirdek motoru — Stockfish destekli, 1–3600 ELO ve Chess.com hamle türü öncelikleri.

CLI:
    python customfish_engine.py --fen "<FEN>" --elo 1500 --priority brilliant,complex,best
"""
from __future__ import annotations

import argparse
import math
import os
import random
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable

try:
    import chess
    import chess.engine
except ImportError:  # pragma: no cover
    raise SystemExit("python-chess kurulu değil. Kurmak için: pip install -r requirements.txt")

APP_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------- #
# Hamle kategorileri (Chess.com tarzı)
# --------------------------------------------------------------------------- #
CATEGORIES: dict[str, dict[str, str]] = {
    "auto":       {"id": "auto",       "tr": "Doğal (ELO'ya göre)", "en": "Auto",       "badge": "◆",  "color": "#8b93a7", "icon": "auto"},
    "brilliant":  {"id": "brilliant",  "tr": "Harika",              "en": "Brilliant",  "badge": "!!", "color": "#26c2a3", "icon": "brilliant"},
    "great":      {"id": "great",      "tr": "Çok iyi",             "en": "Great",      "badge": "!",  "color": "#749bbf", "icon": "great"},
    "complex":    {"id": "complex",    "tr": "Karmaşık",            "en": "Interesting","badge": "!?", "color": "#7a66f4", "icon": "complex"},
    "book":       {"id": "book",       "tr": "Kitap",               "en": "Book",       "badge": "📖", "color": "#d5a47d", "icon": "book"},
    "best":       {"id": "best",       "tr": "En iyi",              "en": "Best",       "badge": "★",  "color": "#81b64c", "icon": "best"},
    "excellent":  {"id": "excellent",  "tr": "Mükemmel",            "en": "Excellent",  "badge": "👍", "color": "#81b64c", "icon": "excellent"},
    "good":       {"id": "good",       "tr": "İyi",                 "en": "Good",       "badge": "✓",  "color": "#95b776", "icon": "good"},
    "inaccuracy": {"id": "inaccuracy", "tr": "Yanlışlık",           "en": "Inaccuracy", "badge": "?!", "color": "#f7c631", "icon": "inaccuracy"},
    "mistake":    {"id": "mistake",    "tr": "Hata",                "en": "Mistake",    "badge": "?",  "color": "#ffa459", "icon": "mistake"},
    "miss":       {"id": "miss",       "tr": "Kaçırılan hamle",     "en": "Miss",       "badge": "×",  "color": "#ff7769", "icon": "miss"},
    "blunder":    {"id": "blunder",    "tr": "Büyük Hata",          "en": "Blunder",    "badge": "??", "color": "#fa412d", "icon": "blunder"},
}
# Chess.com Türkçe özet tablosu sırası (11 satır)
SUMMARY_ORDER = [
    "brilliant", "great", "complex", "book", "best", "excellent", "good",
    "inaccuracy", "mistake", "miss", "blunder",
]
CATEGORY_ORDER = list(CATEGORIES.keys())
QUALITY_RANK = {
    "brilliant": 0, "great": 1, "best": 2, "excellent": 3, "good": 4,
    "inaccuracy": 5, "mistake": 6, "miss": 6, "blunder": 7,
}
PIECE_VALUE = {
    chess.PAWN: 100, chess.KNIGHT: 320, chess.BISHOP: 330,
    chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 20000,
}
MATE_CP = 10000


class StockfishNotFound(RuntimeError):
    pass


def find_stockfish(explicit: str | None = None) -> str:
    """Stockfish ikilisini Linux / Windows / macOS üzerinde otomatik bulur."""
    cands: list[str] = []
    if explicit:
        cands.append(explicit)
    env = os.environ.get("STOCKFISH_PATH")
    if env:
        cands.append(env)
    # Önce yerel ./engines/ (download_stockfish.py ile indirilen en yeni resmi sürüm)
    for d in (APP_DIR / "engines", Path.cwd() / "engines"):
        try:
            if d.is_dir():
                for q in sorted(d.glob("**/stockfish*")):
                    if q.is_file() and q.suffix.lower() in ("", ".exe") and os.access(q, os.X_OK | os.R_OK):
                        if os.name == "nt" or os.access(q, os.X_OK):
                            cands.append(str(q))
        except OSError:
            pass
    for name in ("stockfish", "stockfish.exe"):
        f = shutil.which(name)
        if f:
            cands.append(f)
    cands += ["/usr/games/stockfish", "/usr/bin/stockfish", "/usr/local/bin/stockfish",
              "/usr/local/games/stockfish", "/opt/homebrew/bin/stockfish", "/snap/bin/stockfish"]
    dirs = [APP_DIR, Path.cwd(), APP_DIR / "stockfish", APP_DIR / "engine", Path.home() / "Downloads"]
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("LOCALAPPDATA")):
        if base:
            dirs += [Path(base), Path(base) / "Stockfish", Path(base) / "stockfish"]
    for d in dirs:
        for n in ("stockfish", "stockfish.exe"):
            cands.append(str(d / n))
        try:
            if d.is_dir():
                for p in sorted(d.glob("stockfish*")):
                    if p.is_file() and p.suffix.lower() in ("", ".exe"):
                        cands.append(str(p))
                    elif p.is_dir():
                        for q in sorted(p.glob("**/stockfish*.exe")) + sorted(p.glob("**/stockfish")):
                            if q.is_file() and q.suffix.lower() in ("", ".exe"):
                                cands.append(str(q))
        except OSError:
            pass
    for c in cands:
        try:
            p = Path(os.path.expandvars(os.path.expanduser(c)))
            if p.is_file():
                return str(p)
        except OSError:
            continue
    raise StockfishNotFound(
        "Stockfish bulunamadı! Lütfen Stockfish'i kurun:\n"
        "  • Windows: https://stockfishchess.org/download/ adresinden indirin, zip'i açın ve "
        "stockfish.exe dosyasını CustomFish klasörüne koyun (ya da STOCKFISH_PATH ortam değişkenine tam yolu yazın).\n"
        "  • Linux: sudo apt install stockfish\n"
        "  • macOS: brew install stockfish"
    )


# --------------------------------------------------------------------------- #
# Açılış kitabı (teori hatları, SAN)
# --------------------------------------------------------------------------- #
BOOK_LINES: list[str] = [
    "e4 e5 Nf3 Nc6 Bc4 Bc5 c3 Nf6 d4 exd4 cxd4 Bb4+ Bd2",
    "e4 e5 Nf3 Nc6 Bc4 Bc5 b4 Bxb4 c3 Ba5 d4",
    "e4 e5 Nf3 Nc6 Bc4 Nf6 Ng5 d5 exd5 Na5 Bb5+ c6 dxc6 bxc6",
    "e4 e5 Nf3 Nc6 Bc4 Nf6 d3 Bc5 c3 d6 O-O O-O",
    "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7 Re1 b5 Bb3 d6 c3 O-O h3",
    "e4 e5 Nf3 Nc6 Bb5 a6 Bxc6 dxc6 O-O f6 d4 exd4 Nxd4",
    "e4 e5 Nf3 Nc6 Bb5 Nf6 O-O Nxe4 d4 Nd6 Bxc6 dxc6 dxe5 Nf5",
    "e4 e5 Nf3 Nc6 Bb5 d6 d4 Bd7 Nc3 Nf6 O-O",
    "e4 e5 Nf3 Nc6 d4 exd4 Nxd4 Nf6 Nxc6 bxc6 e5 Qe7 Qe2 Nd5",
    "e4 e5 Nf3 Nc6 Nc3 Nf6 Bb5 Bb4 O-O O-O d3 d6",
    "e4 e5 Nf3 Nf6 Nxe5 d6 Nf3 Nxe4 d4 d5 Bd3 Nc6 O-O Be7",
    "e4 e5 Nf3 d6 d4 Nf6 Nc3 Nbd7 Bc4 Be7 O-O O-O",
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Be3 e5 Nb3 Be6 f3",
    "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 g6 Be3 Bg7 f3 O-O Qd2 Nc6",
    "e4 c5 Nf3 Nc6 d4 cxd4 Nxd4 Nf6 Nc3 e5 Ndb5 d6 Bg5 a6 Na3 b5",
    "e4 c5 Nf3 e6 d4 cxd4 Nxd4 Nc6 Nc3 Qc7 Be3 a6 Bd3 Nf6",
    "e4 c5 Nf3 d6 Bb5+ Bd7 Bxd7+ Qxd7 O-O Nc6 c3 Nf6",
    "e4 c5 Nc3 Nc6 g3 g6 Bg2 Bg7 d3 d6",
    "e4 c5 c3 d5 exd5 Qxd5 d4 Nf6 Nf3 e6",
    "e4 e6 d4 d5 Nc3 Bb4 e5 c5 a3 Bxc3+ bxc3 Ne7 Qg4",
    "e4 e6 d4 d5 Nd2 Nf6 e5 Nfd7 Bd3 c5 c3 Nc6 Ne2 cxd4 cxd4",
    "e4 e6 d4 d5 exd5 exd5 Nf3 Nf6 Bd3 Bd6 O-O O-O",
    "e4 e6 d4 d5 e5 c5 c3 Nc6 Nf3 Qb6",
    "e4 c6 d4 d5 Nc3 dxe4 Nxe4 Bf5 Ng3 Bg6 h4 h6 Nf3 Nd7 h5 Bh7 Bd3 Bxd3 Qxd3",
    "e4 c6 d4 d5 e5 Bf5 Nf3 e6 Be2 c5 Be3 Qb6",
    "e4 c6 d4 d5 exd5 cxd5 c4 Nf6 Nc3 e6 Nf3 Bb4",
    "e4 c6 Nc3 d5 Nf3 Bg4 h3 Bxf3 Qxf3",
    "e4 d5 exd5 Qxd5 Nc3 Qa5 d4 Nf6 Nf3 c6 Bc4 Bf5",
    "e4 d6 d4 Nf6 Nc3 g6 Nf3 Bg7 Be2 O-O O-O",
    "e4 g6 d4 Bg7 Nc3 d6 f4 Nf6 Nf3",
    "e4 Nf6 e5 Nd5 d4 d6 Nf3 g6 Bc4 Nb6 Bb3 Bg7",
    "d4 d5 c4 e6 Nc3 Nf6 Bg5 Be7 e3 O-O Nf3 h6 Bh4 b6",
    "d4 d5 c4 e6 Nc3 Nf6 Nf3 Be7 Bf4 O-O e3 c5",
    "d4 d5 c4 c6 Nf3 Nf6 Nc3 e6 e3 Nbd7 Bd3 dxc4 Bxc4 b5 Bd3",
    "d4 d5 c4 c6 Nc3 Nf6 e3 Bf5 cxd5 cxd5 Qb3",
    "d4 d5 c4 dxc4 Nf3 Nf6 e3 e6 Bxc4 c5 O-O a6",
    "d4 d5 Nf3 Nf6 c4 e6 Nc3 c5 cxd5 Nxd5 e4 Nxc3 bxc3 cxd4 cxd4",
    "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 Nf3 O-O Be2 e5 O-O Nc6 d5 Ne7",
    "d4 Nf6 c4 g6 Nc3 d5 cxd5 Nxd5 e4 Nxc3 bxc3 Bg7 Nf3 c5",
    "d4 Nf6 c4 e6 Nc3 Bb4 e3 O-O Bd3 d5 Nf3 c5 O-O Nc6",
    "d4 Nf6 c4 e6 Nc3 Bb4 Qc2 O-O a3 Bxc3+ Qxc3 b6",
    "d4 Nf6 c4 e6 Nf3 b6 g3 Bb7 Bg2 Be7 O-O O-O Nc3 Ne4",
    "d4 Nf6 c4 e6 Nf3 Bb4+ Bd2 Qe7 g3 Nc6",
    "d4 d5 Bf4 Nf6 e3 e6 Nf3 c5 c3 Nc6 Nbd2 Bd6 Bg3 O-O",
    "d4 Nf6 Bf4 e6 e3 c5 c3 Qb6 Qb3 Nc6",
    "d4 Nf6 Bg5 Ne4 Bf4 c5 f3 Qa5+ c3 Nf6 d5 Qb6",
    "d4 d5 Nf3 Nf6 e3 e6 Bd3 c5 b3 Nc6 Bb2 Bd6",
    "c4 e5 Nc3 Nf6 Nf3 Nc6 g3 d5 cxd5 Nxd5 Bg2 Nb6 O-O Be7",
    "c4 c5 Nc3 Nc6 g3 g6 Bg2 Bg7 Nf3 Nf6 O-O O-O",
    "c4 Nf6 Nc3 e6 Nf3 d5 d4 Bb4",
    "Nf3 d5 g3 Nf6 Bg2 e6 O-O Be7 d3 O-O Nbd2 c5 e4",
    "Nf3 d5 c4 e6 g3 Nf6 Bg2 Be7 O-O O-O",
    "d4 Nf6 c4 c5 d5 e6 Nc3 exd5 cxd5 d6 e4 g6 Nf3 Bg7",
    "d4 f5 g3 Nf6 Bg2 e6 Nf3 Be7 O-O O-O c4 d6",
    "d4 d5 c4 e6 Nc3 c5 cxd5 exd5 Nf3 Nc6 g3 Nf6 Bg2 Be7",
    "e4 e5 f4 exf4 Nf3 g5 h4 g4 Ne5 Nf6",
    "e4 e5 Nc3 Nf6 f4 d5 fxe5 Nxe4 Nf3 Be7",
    "e4 e5 d4 exd4 Qxd4 Nc6 Qe3 Nf6 Nc3 Bb4",
    "e4 e5 Nc3 Nc6 Bc4 Nf6 d3 Bb4",
]


def _build_book() -> dict[str, list[str]]:
    book: dict[str, list[str]] = {}
    for line in BOOK_LINES:
        board = chess.Board()
        for san in line.split():
            try:
                move = board.parse_san(san)
            except ValueError:
                break
            lst = book.setdefault(board.epd(), [])
            if move.uci() not in lst:
                lst.append(move.uci())
            board.push(move)
    return book


OPENING_BOOK = _build_book()


# --------------------------------------------------------------------------- #
# Açılış seçici kataloğu (35+)
# --------------------------------------------------------------------------- #
OPENINGS: list[dict[str, str]] = [
    {"id": "start", "tr": "Standart Başlangıç", "en": "Starting Position", "eco": "—", "moves": ""},
    {"id": "italian", "tr": "İtalyan Oyunu", "en": "Italian Game", "eco": "C50", "moves": "e4 e5 Nf3 Nc6 Bc4"},
    {"id": "ruy_lopez", "tr": "İspanyol Açılışı (Ruy Lopez)", "en": "Ruy Lopez", "eco": "C60", "moves": "e4 e5 Nf3 Nc6 Bb5"},
    {"id": "sicilian", "tr": "Sicilya Savunması", "en": "Sicilian Defense", "eco": "B20", "moves": "e4 c5"},
    {"id": "najdorf", "tr": "Sicilya Savunması: Najdorf", "en": "Sicilian Defense: Najdorf", "eco": "B90", "moves": "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6"},
    {"id": "dragon", "tr": "Sicilya Savunması: Dragon", "en": "Sicilian Defense: Dragon", "eco": "B70", "moves": "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 g6"},
    {"id": "sicilian_classical", "tr": "Sicilya Savunması: Klasik", "en": "Sicilian Defense: Classical", "eco": "B56", "moves": "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 Nc6"},
    {"id": "queens_gambit", "tr": "Vezir Gambiti", "en": "Queen's Gambit", "eco": "D06", "moves": "d4 d5 c4"},
    {"id": "qga", "tr": "Vezir Gambiti: Kabul", "en": "Queen's Gambit Accepted", "eco": "D20", "moves": "d4 d5 c4 dxc4"},
    {"id": "qgd", "tr": "Vezir Gambiti: Reddedilmiş", "en": "Queen's Gambit Declined", "eco": "D30", "moves": "d4 d5 c4 e6"},
    {"id": "french", "tr": "Fransız Savunması", "en": "French Defense", "eco": "C00", "moves": "e4 e6"},
    {"id": "caro_kann", "tr": "Caro-Kann Savunması", "en": "Caro-Kann Defense", "eco": "B10", "moves": "e4 c6"},
    {"id": "kings_indian", "tr": "Şah Hint Savunması", "en": "King's Indian Defense", "eco": "E60", "moves": "d4 Nf6 c4 g6"},
    {"id": "london", "tr": "Londra Sistemi", "en": "London System", "eco": "D02", "moves": "d4 d5 Bf4"},
    {"id": "scandinavian", "tr": "İskandinav Savunması", "en": "Scandinavian Defense", "eco": "B01", "moves": "e4 d5"},
    {"id": "vienna", "tr": "Viyana Oyunu", "en": "Vienna Game", "eco": "C25", "moves": "e4 e5 Nc3"},
    {"id": "kings_gambit", "tr": "Şah Gambiti", "en": "King's Gambit", "eco": "C30", "moves": "e4 e5 f4"},
    {"id": "scotch", "tr": "İskoç Oyunu", "en": "Scotch Game", "eco": "C44", "moves": "e4 e5 Nf3 Nc6 d4"},
    {"id": "fried_liver", "tr": "Kızarmış Ciğer Saldırısı", "en": "Fried Liver Attack", "eco": "C57", "moves": "e4 e5 Nf3 Nc6 Bc4 Nf6 Ng5 d5 exd5 Nxd5 Nxf7"},
    {"id": "slav", "tr": "Slav Savunması", "en": "Slav Defense", "eco": "D10", "moves": "d4 d5 c4 c6"},
    {"id": "grunfeld", "tr": "Grünfeld Savunması", "en": "Grünfeld Defense", "eco": "D80", "moves": "d4 Nf6 c4 g6 Nc3 d5"},
    {"id": "nimzo_indian", "tr": "Nimzo-Hint Savunması", "en": "Nimzo-Indian Defense", "eco": "E20", "moves": "d4 Nf6 c4 e6 Nc3 Bb4"},
    {"id": "pirc", "tr": "Pirc Savunması", "en": "Pirc Defense", "eco": "B07", "moves": "e4 d6 d4 Nf6 Nc3 g6"},
    {"id": "alekhine", "tr": "Alekhine Savunması", "en": "Alekhine Defense", "eco": "B02", "moves": "e4 Nf6"},
    {"id": "dutch", "tr": "Hollanda Savunması", "en": "Dutch Defense", "eco": "A80", "moves": "d4 f5"},
    {"id": "english", "tr": "İngiliz Açılışı", "en": "English Opening", "eco": "A10", "moves": "c4"},
    {"id": "reti", "tr": "Réti Açılışı", "en": "Réti Opening", "eco": "A09", "moves": "Nf3 d5 c4"},
    {"id": "catalan", "tr": "Katalan Açılışı", "en": "Catalan Opening", "eco": "E00", "moves": "d4 Nf6 c4 e6 g3"},
    {"id": "benoni", "tr": "Benoni Savunması", "en": "Benoni Defense", "eco": "A60", "moves": "d4 Nf6 c4 c5 d5 e6"},
    {"id": "petrov", "tr": "Petrov Savunması", "en": "Petrov Defense", "eco": "C42", "moves": "e4 e5 Nf3 Nf6"},
    {"id": "philidor", "tr": "Philidor Savunması", "en": "Philidor Defense", "eco": "C41", "moves": "e4 e5 Nf3 d6"},
    {"id": "four_knights", "tr": "Dört At Oyunu", "en": "Four Knights Game", "eco": "C47", "moves": "e4 e5 Nf3 Nc6 Nc3 Nf6"},
    {"id": "trompowsky", "tr": "Trompowsky Saldırısı", "en": "Trompowsky Attack", "eco": "A45", "moves": "d4 Nf6 Bg5"},
    {"id": "colle", "tr": "Colle Sistemi", "en": "Colle System", "eco": "D05", "moves": "d4 d5 Nf3 Nf6 e3"},
    {"id": "evans", "tr": "Evans Gambiti", "en": "Evans Gambit", "eco": "C51", "moves": "e4 e5 Nf3 Nc6 Bc4 Bc5 b4"},
    {"id": "two_knights", "tr": "İki At Savunması", "en": "Two Knights Defense", "eco": "C55", "moves": "e4 e5 Nf3 Nc6 Bc4 Nf6"},
    {"id": "modern", "tr": "Modern Savunma", "en": "Modern Defense", "eco": "B06", "moves": "e4 g6"},
    {"id": "budapest", "tr": "Budapeşte Gambiti", "en": "Budapest Gambit", "eco": "A51", "moves": "d4 Nf6 c4 e5"},
    {"id": "benko", "tr": "Benko Gambiti", "en": "Benko Gambit", "eco": "A57", "moves": "d4 Nf6 c4 c5 d5 b5"},
    {"id": "queens_indian", "tr": "Vezir Hint Savunması", "en": "Queen's Indian Defense", "eco": "E12", "moves": "d4 Nf6 c4 e6 Nf3 b6"},
    {"id": "bogo_indian", "tr": "Bogo-Hint Savunması", "en": "Bogo-Indian Defense", "eco": "E11", "moves": "d4 Nf6 c4 e6 Nf3 Bb4+"},
    {"id": "sicilian_closed", "tr": "Kapalı Sicilya", "en": "Closed Sicilian", "eco": "B23", "moves": "e4 c5 Nc3"},
    {"id": "center_game", "tr": "Merkez Oyunu", "en": "Center Game", "eco": "C21", "moves": "e4 e5 d4"},
    {"id": "ponziani", "tr": "Ponziani Açılışı", "en": "Ponziani Opening", "eco": "C44", "moves": "e4 e5 Nf3 Nc6 c3"},
    {"id": "bird", "tr": "Bird Açılışı", "en": "Bird's Opening", "eco": "A02", "moves": "f4"},
    {"id": "owen", "tr": "Owen Savunması", "en": "Owen's Defense", "eco": "B00", "moves": "e4 b6"},
    {"id": "kia", "tr": "Şah Hint Atak", "en": "King's Indian Attack", "eco": "A07", "moves": "Nf3 d5 g3"},
]


def _extend_book_with_openings() -> None:
    for op in OPENINGS:
        line = op.get("moves") or ""
        if not line.strip():
            continue
        board = chess.Board()
        for san in line.split():
            try:
                move = board.parse_san(san)
            except ValueError:
                break
            lst = OPENING_BOOK.setdefault(board.epd(), [])
            if move.uci() not in lst:
                lst.append(move.uci())
            board.push(move)


_extend_book_with_openings()


def opening_by_id(opening_id: str | None) -> dict[str, str] | None:
    if not opening_id:
        return OPENINGS[0]
    for op in OPENINGS:
        if op["id"] == opening_id:
            return op
    return None


def openings_payload() -> list[dict[str, Any]]:
    out = []
    for op in OPENINGS:
        moves = op["moves"].split() if op["moves"].strip() else []
        out.append({
            "id": op["id"], "tr": op["tr"], "en": op["en"], "eco": op["eco"],
            "moves": moves, "ply": len(moves),
            "label": f'{op["tr"]} / {op["en"]} ({op["eco"]})',
        })
    return out


def play_opening(opening_id: str | None) -> dict[str, Any]:
    """Açılış hamlelerini oynar; her hamleyi Kitap olarak işaretler."""
    op = opening_by_id(opening_id)
    if op is None:
        raise ValueError("Açılış bulunamadı.")
    board = chess.Board()
    played: list[dict[str, Any]] = []
    book_cat = CATEGORIES["book"]
    for san in (op["moves"].split() if op["moves"].strip() else []):
        move = board.parse_san(san)
        fen_before = board.fen()
        mover = "white" if board.turn == chess.WHITE else "black"
        uci = move.uci()
        frm = chess.square_name(move.from_square)
        to = chess.square_name(move.to_square)
        board.push(move)
        played.append({
            "san": san, "uci": uci, "from": frm, "to": to,
            "fen_before": fen_before, "fen_after": board.fen(),
            "side": mover,
            "category": book_cat, "category_id": "book",
            "accuracy": 100.0, "ep_loss": 0.0,
            "explanation": "Açılış teorisinde yer alan kitap hamlesi.",
        })
    return {"opening": {"id": op["id"], "tr": op["tr"], "en": op["en"], "eco": op["eco"], "moves": op["moves"].split() if op["moves"].strip() else []},
            "moves": played, "board": board}


def book_classification(board: chess.Board, move: chess.Move) -> dict[str, Any] | None:
    """Hamle açılış kitabındaysa Kitap sınıflandırması döner."""
    if move not in book_moves(board):
        return None
    cat = CATEGORIES["book"]
    san = board.san(move)
    return {
        "uci": move.uci(), "san": san, "category": cat, "category_id": "book",
        "categories": ["book"], "loss": 0,
        "eval_cp": 0, "eval_text": "kitap",
        "explanation": "Açılış teorisinde yer alan kitap hamlesi.",
        "from": chess.square_name(move.from_square),
        "to": chess.square_name(move.to_square),
        "win_before": None, "win_after": None, "ep_loss": 0.0, "accuracy": 100.0,
        "color": cat["color"], "badge": cat["badge"],
    }


def book_moves(board: chess.Board) -> list[chess.Move]:
    out = []
    for uci in OPENING_BOOK.get(board.epd(), []):
        mv = chess.Move.from_uci(uci)
        if mv in board.legal_moves:
            out.append(mv)
    return out


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #
def clamp_elo(elo: Any) -> int:
    try:
        e = int(round(float(elo)))
    except (TypeError, ValueError):
        e = 1500
    return max(1, min(3600, e))


def normalize_priority(priority: Iterable[str] | str | None) -> list[str]:
    if priority is None:
        return ["auto"]
    if isinstance(priority, str):
        items = [p.strip().lower() for p in priority.replace(";", ",").split(",")]
    else:
        items = [str(p).strip().lower() for p in priority]
    out: list[str] = []
    for p in items:
        if p in CATEGORIES and p not in out:
            out.append(p)
    return out or ["auto"]


def score_to_cp(score: chess.engine.PovScore, color: chess.Color) -> int:
    pov = score.pov(color)
    mate = pov.mate()
    if mate is not None:
        if mate > 0:
            return MATE_CP - 10 * mate
        if mate < 0:
            return -MATE_CP - 10 * mate
        return -MATE_CP
    return int(pov.score() or 0)


def mate_of(score: chess.engine.PovScore, color: chess.Color) -> int | None:
    return score.pov(color).mate()


def eval_text(cp: int, mate: int | None = None) -> str:
    if mate is not None and mate != 0:
        return f"#{mate}" if mate > 0 else f"#-{abs(mate)}"
    if mate == 0:
        return "#"
    if cp >= MATE_CP - 500:
        return f"#{max(1, (MATE_CP - cp) // 10)}"
    if cp <= -(MATE_CP - 500):
        return f"#-{max(1, (MATE_CP + cp) // 10)}"
    return f"{cp / 100.0:+.2f}"


def win_prob(cp: int) -> float:
    cp = max(-2000, min(2000, cp))
    return 1.0 / (1.0 + math.exp(-0.00368208 * cp))


def win_pct(cp: int, mate: int | None = None) -> float:
    """Chess.com Win% (Expected Points * 100), oyuncunun bakış açısından.

    win_pct(cp) = 50 + 50 * (2 / (1 + exp(-0.00368208 * cp)) - 1)
    Mat skorları 100 / 0 olarak eşlenir.
    """
    if mate is not None:
        if mate > 0:
            return 100.0
        return 0.0
    if cp >= MATE_CP - 500:
        return 100.0
    if cp <= -(MATE_CP - 500):
        return 0.0
    cp = max(-4000, min(4000, int(cp)))
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * cp)) - 1.0)


def move_accuracy(win_loss: float) -> float:
    """Chess.com hamle doğruluğu.

    win_loss: kazanma yüzdesi kaybı (0–100 puan).
    103.1668 * exp(-0.04354 * win_loss) - 3.1669, 0–100 arasına sıkıştırılır.
    """
    wl = max(0.0, float(win_loss))
    acc = 103.1668 * math.exp(-0.04354 * wl) - 3.1669
    return max(0.0, min(100.0, acc))


def game_accuracy(accuracies: list[float]) -> float | None:
    """Taraf doğruluğu: hamle doğruluklarının ortalaması (kitap hamleleri 100 sayılır)."""
    if not accuracies:
        return None
    return round(sum(accuracies) / len(accuracies), 1)


def _legal_capture_to(board: chess.Board, frm: int, to: int) -> chess.Move | None:
    for m in board.legal_moves:
        if m.from_square == frm and m.to_square == to:
            return m
    return None


def see(board: chess.Board, square: int, side: chess.Color) -> int:
    """'side' tarafı 'square' üzerindeki rakip taşı alırsa statik değişim kazancı (basit SEE)."""
    target = board.piece_at(square)
    if target is None or target.color == side:
        return 0
    attackers = []
    for sq in board.attackers(side, square):
        pc = board.piece_at(sq)
        if pc is not None:
            attackers.append((PIECE_VALUE[pc.piece_type], sq))
    attackers.sort()
    for _, frm in attackers:
        mv = _legal_capture_to(board, frm, square)
        if mv is None:
            continue
        gain = PIECE_VALUE[target.piece_type]
        if mv.promotion:
            gain += PIECE_VALUE[mv.promotion] - PIECE_VALUE[chess.PAWN]
        if target.piece_type == chess.KING:
            return gain
        b2 = board.copy(stack=False)
        b2.push(mv)
        return max(0, gain - see(b2, square, not side))
    return 0


def hanging_squares(board: chess.Board, color: chess.Color) -> set[int]:
    """'color' tarafının rakip tarafından kazançla alınabilecek taşlarının (piyon hariç) kareleri."""
    res: set[int] = set()
    for sq, pc in board.piece_map().items():
        if pc.color != color or pc.piece_type in (chess.KING, chess.PAWN):
            continue
        if board.is_attacked_by(not color, sq) and see(board, sq, not color) >= 100:
            res.add(sq)
    return res


def is_sacrifice(board: chess.Board, move: chess.Move) -> bool:
    """Hamle materyal feda ediyor mu ya da bir taşı taktik olarak açıkta mı bırakıyor?"""
    us = board.turn
    piece = board.piece_at(move.from_square)
    if piece is None or board.is_castling(move):
        return False
    captured = board.piece_at(move.to_square)
    gained = PIECE_VALUE[captured.piece_type] if captured else (100 if board.is_en_passant(move) else 0)
    before_hang = hanging_squares(board, us)
    b2 = board.copy(stack=False)
    b2.push(move)
    moved = b2.piece_at(move.to_square)
    if moved is None:
        return False
    # 1) Oynanan taş rakip tarafından kazançla alınabiliyor ve alınan taş daha değersiz
    if moved.piece_type not in (chess.KING, chess.PAWN) and b2.is_attacked_by(not us, move.to_square):
        risk = see(b2, move.to_square, not us)
        if risk >= 150 and PIECE_VALUE[moved.piece_type] - gained >= 150:
            return True
    # 2) Hamle başka bir taşımızı açıkta bıraktı
    after_hang = hanging_squares(b2, us)
    newly = {sq for sq in after_hang if sq != move.to_square and sq not in before_hang}
    for sq in newly:
        pc = b2.piece_at(sq)
        if pc and PIECE_VALUE[pc.piece_type] - gained >= 150:
            return True
    return False


def tension_features(board: chess.Board) -> dict[str, int]:
    contested = 0
    hanging = 0
    for sq, pc in board.piece_map().items():
        if pc.piece_type == chess.KING:
            continue
        enemy = not pc.color
        if board.is_attacked_by(enemy, sq):
            if pc.piece_type != chess.PAWN:
                contested += 1
            if see(board, sq, enemy) >= 100:
                hanging += 1
    return {"contested": contested, "hanging": hanging, "check": 1 if board.is_check() else 0}


# --------------------------------------------------------------------------- #
# Motor
# --------------------------------------------------------------------------- #
class CustomFish:
    def __init__(self, stockfish_path: str | None = None, threads: int = 1, hash_mb: int = 64,
                 seed: int | None = None):
        self.path = find_stockfish(stockfish_path)
        self.engine = chess.engine.SimpleEngine.popen_uci(self.path)
        try:
            self.engine.configure({"Threads": max(1, threads), "Hash": hash_mb})
        except chess.engine.EngineError:
            pass
        self.rng = random.Random(seed)
        self.name = self.engine.id.get("name", "Stockfish")

    def close(self) -> None:
        try:
            self.engine.quit()
        except Exception:
            pass

    def __enter__(self) -> "CustomFish":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _full_strength(self) -> None:
        try:
            self.engine.configure({"UCI_LimitStrength": False, "Skill Level": 20})
        except chess.engine.EngineError:
            pass

    # -- aday analizi --------------------------------------------------------
    def analyse_candidates(self, board: chess.Board, multipv: int = 15, depth: int = 12,
                           movetime: float | None = None) -> list[dict[str, Any]]:
        legal = list(board.legal_moves)
        if not legal:
            return []
        self._full_strength()
        n = max(1, min(multipv, len(legal)))
        infos = self.engine.analyse(board, chess.engine.Limit(depth=depth, time=movetime), multipv=n)
        if isinstance(infos, dict):
            infos = [infos]
        us = board.turn
        cands: list[dict[str, Any]] = []
        seen: set[chess.Move] = set()
        for info in infos:
            pv = info.get("pv") or []
            if not pv or "score" not in info:
                continue
            mv = pv[0]
            if mv in seen or mv not in board.legal_moves:
                continue
            seen.add(mv)
            cands.append({
                "move": mv, "uci": mv.uci(), "san": board.san(mv),
                "cp": score_to_cp(info["score"], us), "mate": mate_of(info["score"], us),
                "pv": [m.uci() for m in pv[:6]],
            })
        if n >= len(legal) and len(cands) < len(legal):
            for mv in legal:
                if mv in seen:
                    continue
                san = board.san(mv)
                b2 = board.copy(stack=False)
                b2.push(mv)
                if b2.is_checkmate():
                    cp, mate = MATE_CP - 10, 1
                elif b2.is_game_over():
                    cp, mate = 0, None
                else:
                    inf = self.engine.analyse(b2, chess.engine.Limit(depth=max(4, depth - 4)))
                    cp = score_to_cp(inf["score"], us)
                    mate = mate_of(inf["score"], us)
                cands.append({"move": mv, "uci": mv.uci(), "san": san, "cp": cp, "mate": mate, "pv": [mv.uci()]})
                seen.add(mv)
        cands.sort(key=lambda c: c["cp"], reverse=True)
        self._classify_all(board, cands, depth)
        return cands

    def _opponent_reply_gap(self, board: chess.Board, move: chess.Move, depth: int) -> int:
        b2 = board.copy(stack=False)
        b2.push(move)
        if b2.is_game_over():
            return 0
        opp = b2.turn
        infos = self.engine.analyse(b2, chess.engine.Limit(depth=max(6, depth - 4)), multipv=2)
        if isinstance(infos, dict):
            infos = [infos]
        cps = [score_to_cp(i["score"], opp) for i in infos if "score" in i]
        if len(cps) < 2:
            return 0
        return max(0, cps[0] - cps[1])

    def _classify_all(self, board: chess.Board, cands: list[dict[str, Any]], depth: int) -> None:
        best_cp = cands[0]["cp"]
        second = cands[1] if len(cands) > 1 else None
        books = {m.uci() for m in book_moves(board)}
        best_mate = cands[0]["mate"]
        best_is_mate = best_mate is not None and best_mate > 0
        win_before = win_pct(best_cp, best_mate)
        second_win = win_pct(second["cp"], second["mate"]) if second is not None else None
        gap_ep = ((win_before - second_win) / 100.0) if second_win is not None else 0.0
        prev_opp = getattr(self, "_prev_opp_category", None)

        reply_gaps: dict[str, int] = {}
        for c in [c for c in cands if best_cp - c["cp"] <= 150][:6]:
            try:
                reply_gaps[c["uci"]] = self._opponent_reply_gap(board, c["move"], depth)
            except chess.engine.EngineError:
                reply_gaps[c["uci"]] = 0

        for idx, c in enumerate(cands):
            mv = c["move"]
            cp = c["cp"]
            loss = max(0, best_cp - cp)
            c["loss"] = loss
            c["rank"] = idx + 1
            cats: list[str] = []
            mover_mated_after = c["mate"] is not None and c["mate"] < 0
            win_after = win_pct(cp, c["mate"])
            ep_loss = max(0.0, (win_before - win_after) / 100.0)
            win_loss_pts = max(0.0, win_before - win_after)
            c["win_before"] = round(win_before, 2)
            c["win_after"] = round(win_after, 2)
            c["ep_loss"] = round(ep_loss, 4)
            c["accuracy"] = round(move_accuracy(win_loss_pts), 1)
            c["from"] = chess.square_name(mv.from_square)
            c["to"] = chess.square_name(mv.to_square)

            if ep_loss <= 0.005:
                quality = "best"
            elif ep_loss <= 0.02:
                quality = "excellent"
            elif ep_loss <= 0.05:
                quality = "good"
            elif ep_loss <= 0.10:
                quality = "inaccuracy"
            elif ep_loss <= 0.20:
                quality = "mistake"
            else:
                quality = "blunder"
            if mover_mated_after and ep_loss > 0.10:
                quality = "blunder"

            missed_chance = (
                win_before >= 70.0
                or best_is_mate
                or prev_opp in ("blunder", "mistake", "miss")
            )
            if missed_chance and ep_loss >= 0.12 and not mover_mated_after:
                quality = "miss"
            elif best_cp >= 250 and cp <= 100 and loss >= 150 and ep_loss >= 0.12 and not mover_mated_after:
                quality = "miss"

            in_book = c["uci"] in books
            if in_book:
                cats.append("book")
                c["accuracy"] = 100.0

            b2 = board.copy(stack=False)
            b2.push(mv)
            gives_check = b2.is_check()
            is_capture = board.is_capture(mv)
            try:
                sac = is_sacrifice(board, mv)
            except Exception:
                sac = False
            c["sacrifice"] = sac

            already_crushing = best_cp >= 1000 and not best_is_mate
            if (
                sac
                and ep_loss <= 0.02
                and win_after >= 45.0
                and not already_crushing
                and not in_book
                and quality in ("best", "excellent")
            ):
                cats.append("brilliant")

            if (
                second is not None
                and ep_loss <= 0.02
                and "brilliant" not in cats
                and not in_book
                and (idx == 0 or ep_loss <= 0.005)
            ):
                second_mates = second["mate"] is not None and second["mate"] > 0
                critical = gap_ep >= 0.10 or (best_is_mate and not second_mates and gap_ep >= 0.05)
                if critical and win_after >= 30.0:
                    cats.append("great")

            tf = tension_features(b2)
            rgap = reply_gaps.get(c["uci"], 0)
            sharp = 0
            if gives_check:
                sharp += 1
            if is_capture:
                sharp += 1
            if tf["contested"] >= 3:
                sharp += 1
            if tf["hanging"] >= 2:
                sharp += 1
            if rgap >= 120:
                sharp += 1
            if sac and ep_loss <= 0.05:
                sharp += 1
            c["sharpness"] = sharp
            c["reply_gap"] = rgap
            playable = ep_loss <= 0.10 and not mover_mated_after and quality not in ("blunder", "miss", "mistake")
            tactical = gives_check or is_capture or tf["hanging"] >= 1 or rgap >= 120 or sac
            if playable and sharp >= 3 and tactical and not in_book and "brilliant" not in cats:
                cats.append("complex")

            cats.append(quality)
            c["categories"] = [k for k in CATEGORY_ORDER if k in cats]
            c["category"] = self._primary(c["categories"])
            c["eval_text"] = eval_text(cp, c["mate"])

    @staticmethod
    def _primary(cats: list[str]) -> str:
        for k in ("book", "brilliant", "great", "miss", "blunder", "mistake", "complex",
                  "inaccuracy", "best", "excellent", "good"):
            if k in cats:
                return k
        return cats[0] if cats else "good"

    # -- ELO'ya göre doğal seçim ---------------------------------------------
    def _auto_low_elo(self, cands: list[dict[str, Any]], elo: int) -> tuple[dict[str, Any], str]:
        if len(cands) == 1:
            return cands[0], "Tek yasal hamle."
        t = (elo - 1) / 1318.0
        temperature = 900.0 * (1 - t) ** 2.2 + 28.0
        best_cp = cands[0]["cp"]
        weights = [math.exp(-max(0, best_cp - c["cp"]) / temperature) for c in cands]
        if elo <= 300:
            mix = 0.85 * (1 - (elo - 1) / 299.0) + 0.10
            total = sum(weights) or 1.0
            weights = [(1 - mix) * w / total + mix / len(weights) for w in weights]
        chosen = self.rng.choices(cands, weights=weights, k=1)[0]
        return chosen, f"ELO {elo} için doğal seçim ({len(cands)} aday arasından, ELO'ya kalibre)."

    def _native_elo_move(self, board: chess.Board, elo: int) -> chess.Move | None:
        self.engine.configure({"Skill Level": 20, "UCI_LimitStrength": True,
                               "UCI_Elo": int(max(1320, min(3190, elo)))})
        try:
            res = self.engine.play(board, chess.engine.Limit(time=0.15))
        finally:
            self.engine.configure({"UCI_LimitStrength": False})
        return res.move

    @staticmethod
    def _top_depth_time(elo: int) -> tuple[int, float]:
        t = max(0.0, min(1.0, (elo - 3191) / 409.0))
        return int(round(16 + 8 * t)), 0.25 + 0.75 * t

    # -- öncelik seçimi ------------------------------------------------------
    @staticmethod
    def _matches(c: dict[str, Any], cat: str) -> bool:
        if cat == "excellent":
            return c["loss"] <= 20 and c["category"] not in ("blunder", "miss")
        if cat == "best":
            return c["rank"] == 1 or c["loss"] <= 5
        return cat in c["categories"]

    def _pick_by_priority(self, cands: list[dict[str, Any]], priority: list[str]) -> tuple[dict[str, Any], str | None, bool]:
        for cat in priority:
            if cat == "auto":
                continue
            pool = [c for c in cands if self._matches(c, cat)]
            if not pool:
                continue
            if cat == "blunder":
                pool.sort(key=lambda c: c["cp"])
            elif cat in ("mistake", "miss", "inaccuracy"):
                pool.sort(key=lambda c: c["loss"])
                pool = [pool[len(pool) // 2]]
            else:
                pool.sort(key=lambda c: c["cp"], reverse=True)
            return pool[0], cat, True
        target = next((p for p in priority if p in QUALITY_RANK), None)
        if target is None:
            # book/complex istendi ama yok → en iyi hamle
            return cands[0], None, False
        tr = QUALITY_RANK[target]
        weak = target in ("blunder", "mistake", "miss", "inaccuracy")

        def dist(c: dict[str, Any]) -> tuple[int, int]:
            ranks = [QUALITY_RANK[k] for k in c["categories"] if k in QUALITY_RANK]
            r = min(ranks) if ranks else 4
            return (abs(r - tr), -c["loss"] if weak else c["loss"])
        return sorted(cands, key=dist)[0], None, False

    def _classify_single(self, board: chess.Board, mv: chess.Move, cands: list[dict[str, Any]],
                         depth: int) -> dict[str, Any]:
        us = board.turn
        san = board.san(mv)
        b2 = board.copy(stack=False)
        b2.push(mv)
        if b2.is_checkmate():
            cp, mate = MATE_CP - 10, 1
        elif b2.is_game_over():
            cp, mate = 0, None
        else:
            inf = self.engine.analyse(b2, chess.engine.Limit(depth=max(6, depth - 3)))
            cp = score_to_cp(inf["score"], us)
            mate = mate_of(inf["score"], us)
        c = {"move": mv, "uci": mv.uci(), "san": san, "cp": cp, "mate": mate, "pv": [mv.uci()]}
        merged = sorted(cands + [c], key=lambda x: x["cp"], reverse=True)
        self._classify_all(board, merged, depth)
        return c

    # -- ana API -------------------------------------------------------------
    def choose_move(self, board: chess.Board, elo: int = 1500,
                    priority: Iterable[str] | str | None = None,
                    prev_category: str | None = None,
                    time_cap: float | None = None) -> dict[str, Any]:
        elo = clamp_elo(elo)
        prio = normalize_priority(priority)
        self._prev_opp_category = prev_category
        if board.is_game_over():
            return {"ok": False, "error": "Oyun bitti, hamle yok.", "game_over": True, "result": board.result()}
        legal_count = board.legal_moves.count()
        use_priority = any(p != "auto" for p in prio)

        if elo >= 3191:
            depth, mt = self._top_depth_time(elo)
        elif elo >= 1320:
            depth, mt = 13, 0.35
        else:
            depth, mt = (8 if elo < 600 else 10), 0.25
        multipv = min(15, legal_count)
        if elo <= 300 and not use_priority:
            multipv = min(legal_count, 40)
        if use_priority and any(p in ("blunder", "mistake", "miss", "inaccuracy") for p in prio):
            # Zayıf hamle türleri için tüm yasal hamleler aday olmalı (MultiPV sadece en iyileri verir)
            multipv = legal_count
        if time_cap is not None:
            try:
                cap = float(time_cap)
            except (TypeError, ValueError):
                cap = None
            if cap is not None and cap > 0:
                mt = min(mt, max(0.05, cap))
                if cap < 0.4:
                    depth = min(depth, 8)
        cands = self.analyse_candidates(board, multipv=multipv, depth=depth, movetime=mt)

        if use_priority:
            chosen, matched, hit = self._pick_by_priority(cands, prio)
            mode = "priority"
            if hit:
                note = f"Öncelik listesindeki '{CATEGORIES[matched]['tr']}' türünde hamle bulundu."
            else:
                note = "İstenen hamle türlerinden hiçbiri bu pozisyonda yok; en yakın hamle seçildi."
            cat_id = matched if hit else chosen["category"]
        else:
            mode = "auto"
            hit = True
            matched = None
            if elo < 1320:
                chosen, note = self._auto_low_elo(cands, elo)
            elif elo <= 3190:
                mv = self._native_elo_move(board, elo)
                chosen = next((c for c in cands if c["move"] == mv), None)
                if chosen is None and mv is not None:
                    chosen = self._classify_single(board, mv, cands, depth)
                if chosen is None:
                    chosen = cands[0]
                note = f"Stockfish doğal ELO sınırlaması (UCI_Elo {elo})."
            else:
                chosen = cands[0]
                d, t = self._top_depth_time(elo)
                note = f"Tam güç Stockfish (ELO {elo}, derinlik {d}, ~{t:.2f} sn)."
            cat_id = chosen["category"]

        return self._result(board, chosen, cands, elo, prio, matched, hit, mode, note, cat_id)

    def classify_move(self, board: chess.Board, move: chess.Move, depth: int = 12,
                      prev_category: str | None = None) -> dict[str, Any]:
        """Oynanmış bir hamleyi (ör. kullanıcının hamlesi) sınıflandırır."""
        if move not in board.legal_moves:
            raise ValueError("Hamle yasal değil.")
        self._prev_opp_category = prev_category
        legal_count = board.legal_moves.count()
        # Zayıf hamle MultiPV dışında kalabilir; tüm yasal hamleleri görmek için geniş analiz.
        multipv = legal_count if legal_count <= 40 else min(20, legal_count)
        cands = self.analyse_candidates(board, multipv=multipv, depth=depth, movetime=0.35)
        found = next((c for c in cands if c["move"] == move), None)
        if found is None:
            found = self._classify_single(board, move, cands, depth)
        cat = CATEGORIES[found["category"]]
        return {
            "uci": found["uci"], "san": found["san"], "category": cat,
            "category_id": found["category"],
            "categories": found["categories"], "loss": found["loss"],
            "eval_cp": found["cp"], "eval_text": found["eval_text"],
            "explanation": self._explain(found, found["category"]),
            "from": found.get("from", chess.square_name(move.from_square)),
            "to": found.get("to", chess.square_name(move.to_square)),
            "win_before": found.get("win_before"),
            "win_after": found.get("win_after"),
            "ep_loss": found.get("ep_loss"),
            "accuracy": found.get("accuracy"),
            "color": cat["color"],
            "badge": cat["badge"],
        }

    def evaluate(self, board: chess.Board, depth: int = 12) -> dict[str, Any]:
        """Beyaz bakış açısından değerlendirme (değerlendirme çubuğu için)."""
        if board.is_checkmate():
            white_wins = board.turn == chess.BLACK
            return {"cp": MATE_CP if white_wins else -MATE_CP, "mate": 0,
                    "text": "1-0" if white_wins else "0-1", "white_share": 1.0 if white_wins else 0.0}
        if board.is_game_over():
            return {"cp": 0, "mate": None, "text": "½-½", "white_share": 0.5}
        self._full_strength()
        info = self.engine.analyse(board, chess.engine.Limit(depth=depth, time=0.25))
        cp = score_to_cp(info["score"], chess.WHITE)
        mate = mate_of(info["score"], chess.WHITE)
        return {"cp": cp, "mate": mate, "text": eval_text(cp, mate), "white_share": round(win_prob(cp), 4)}

    # -- çıktı ---------------------------------------------------------------
    @staticmethod
    def _explain(c: dict[str, Any], cat: str) -> str:
        loss = c.get("loss", 0)
        base = {
            "brilliant": "Materyal feda eden ama pozisyonu koruyan harika bir taktik hamle",
            "great": "Pozisyondaki tek iyi hamle; ikinci en iyi hamleden belirgin şekilde üstün",
            "best": "Stockfish'in en iyi hamlesi",
            "excellent": "En iyi hamleye çok yakın, mükemmel bir hamle",
            "good": "Sağlam ve iyi bir hamle",
            "book": "Açılış teorisinde yer alan kitap hamlesi",
            "complex": "İki ucu keskin, taktik gerilimi yüksek karmaşık bir hamle",
            "inaccuracy": "Küçük bir taviz veren yanlışlık",
            "mistake": "Pozisyonu belirgin kötüleştiren hata",
            "miss": "Kazanan avantajı veya taktiği kaçıran hamle",
            "blunder": "Ciddi kayba yol açan büyük hata",
        }.get(cat, "Hamle")
        extra = f"değerlendirme {c.get('eval_text', '')}"
        if loss:
            extra += f", en iyiye göre kayıp {loss} cp"
        return f"{base} ({extra})."

    def _result(self, board: chess.Board, chosen: dict[str, Any], cands: list[dict[str, Any]], elo: int,
                prio: list[str], matched: str | None, hit: bool, mode: str, note: str,
                cat_id: str) -> dict[str, Any]:
        table = []
        for c in cands:
            table.append({
                "uci": c["uci"], "san": c["san"],
                "category": CATEGORIES[c["category"]],
                "categories": [CATEGORIES[k]["badge"] + " " + CATEGORIES[k]["tr"] for k in c["categories"]],
                "category_ids": c["categories"],
                "eval_cp": c["cp"], "eval_text": c["eval_text"], "loss": c["loss"],
                "ep_loss": c.get("ep_loss"), "accuracy": c.get("accuracy"),
                "from": c.get("from"), "to": c.get("to"),
                "chosen": c["uci"] == chosen["uci"],
            })
        return {
            "ok": True,
            "move_uci": chosen["uci"],
            "move_san": chosen["san"],
            "from": chosen.get("from", chess.square_name(chosen["move"].from_square)),
            "to": chosen.get("to", chess.square_name(chosen["move"].to_square)),
            "category": CATEGORIES[cat_id],
            "category_id": cat_id,
            "win_before": chosen.get("win_before"),
            "win_after": chosen.get("win_after"),
            "ep_loss": chosen.get("ep_loss"),
            "accuracy": chosen.get("accuracy"),
            "color": CATEGORIES[cat_id]["color"],
            "category_ids": chosen["categories"],
            "matched_priority": matched,
            "hit_priority": bool(hit) if mode == "priority" else None,
            "fallback": (not hit) if mode == "priority" else False,
            "mode": mode,
            "priority_order": prio,
            "elo": elo,
            "eval": {"cp": chosen["cp"], "mate": chosen["mate"], "text": chosen["eval_text"]},
            "loss": chosen["loss"],
            "explanation": self._explain(chosen, cat_id),
            "note": note,
            "candidates": table,
            "engine": self.name,
            "engine_path": self.path,
        }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CustomFish — Stockfish destekli özel satranç motoru")
    ap.add_argument("--fen", default=chess.STARTING_FEN)
    ap.add_argument("--elo", type=int, default=1500)
    ap.add_argument("--priority", default="auto")
    ap.add_argument("--stockfish", default=None)
    args = ap.parse_args(argv)
    try:
        cf = CustomFish(args.stockfish)
    except StockfishNotFound as e:
        print(e, file=sys.stderr)
        return 2
    try:
        print(f"Motor: {cf.name}  ({cf.path})")
        board = chess.Board(args.fen)
        res = cf.choose_move(board, args.elo, args.priority)
        if not res.get("ok"):
            print(res.get("error"))
            return 1
        c = res["category"]
        print(f"Hamle: {res['move_san']} ({res['move_uci']})  {c['badge']} {c['tr']}  eval {res['eval']['text']}")
        print(f"Not: {res['note']}")
        print(f"Açıklama: {res['explanation']}")
        print("Adaylar:")
        for t in res["candidates"]:
            mark = "→" if t["chosen"] else " "
            print(f" {mark} {t['san']:<7} {t['category']['badge']:<2} {t['category']['tr']:<12} {t['eval_text']:>7}  kayıp {t['loss']}")
    finally:
        cf.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
