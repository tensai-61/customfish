#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CustomFish yerel web tahta uygulaması.

    python customfish_app.py                 # http://127.0.0.1:8765 açılır
    python customfish_app.py --port 9000 --no-browser
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from datetime import datetime
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chess  # noqa: E402
import chess.engine  # noqa: E402
from customfish_engine import (  # noqa: E402
    CATEGORIES, CATEGORY_ORDER, SUMMARY_ORDER, CustomFish, StockfishNotFound,
    book_classification, openings_payload, play_opening,
)

ENGINE_LOCK = threading.Lock()
CF: CustomFish | None = None


def get_engine() -> CustomFish:
    global CF
    if CF is None:
        CF = CustomFish()
    return CF


def board_status(board: chess.Board) -> dict[str, Any]:
    over = board.is_game_over(claim_draw=True)
    text = ""
    reason = ""
    if board.is_checkmate():
        reason = "checkmate"
        text = "Şah Mat! " + ("Siyah kazandı" if board.turn == chess.WHITE else "Beyaz kazandı")
    elif board.is_stalemate():
        reason = "stalemate"
        text = "Pat — berabere"
    elif board.is_insufficient_material():
        reason = "insufficient"
        text = "Yetersiz Materyal — berabere"
    elif board.is_repetition(3) or board.can_claim_threefold_repetition():
        reason = "repetition"
        text = "Üç Kez Konum Tekrarı — berabere"
        over = True
    elif board.is_fifty_moves() or board.can_claim_fifty_moves():
        reason = "fifty"
        text = "50 Hamle Kuralı — berabere"
        over = True
    elif board.is_check():
        text = "Şah!"
    return {"game_over": over, "status": text, "reason": reason, "check": board.is_check(),
            "turn": "white" if board.turn == chess.WHITE else "black", "result": board.result(claim_draw=True)}


def legal_payload(board: chess.Board) -> list[dict[str, Any]]:
    out = []
    for m in board.legal_moves:
        out.append({
            "uci": m.uci(),
            "from": chess.square_name(m.from_square),
            "to": chess.square_name(m.to_square),
            "promotion": chess.piece_symbol(m.promotion) if m.promotion else None,
            "capture": board.is_capture(m),
        })
    return out


def position_payload(board: chess.Board) -> dict[str, Any]:
    king_sq = None
    if board.is_check():
        k = board.king(board.turn)
        if k is not None:
            king_sq = chess.square_name(k)
    pieces = {chess.square_name(sq): pc.symbol() for sq, pc in board.piece_map().items()}
    return {"fen": board.fen(), "pieces": pieces, "legal": legal_payload(board),
            "check_square": king_sq, **board_status(board)}



SAVED_PATH = Path(__file__).resolve().parent / "saved_games.json"
DB_PATH = Path(__file__).resolve().parent / "customfish_games.db"
SAVED_LOCK = threading.Lock()


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS games (
            id TEXT PRIMARY KEY,
            saved_at TEXT,
            payload TEXT NOT NULL
        )"""
    )
    conn.commit()
    return conn


def _migrate_json_if_needed(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    if count or not SAVED_PATH.exists():
        return
    try:
        data = json.loads(SAVED_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(data, dict):
        data = data.get("games", [])
    if not isinstance(data, list):
        return
    for g in data:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or uuid.uuid4().hex[:12])
        g["id"] = gid
        conn.execute(
            "INSERT OR REPLACE INTO games (id, saved_at, payload) VALUES (?, ?, ?)",
            (gid, str(g.get("date") or ""), json.dumps(g, ensure_ascii=False)),
        )
    conn.commit()


def _load_saved() -> list[dict[str, Any]]:
    conn = _db()
    try:
        _migrate_json_if_needed(conn)
        rows = conn.execute("SELECT payload FROM games ORDER BY rowid DESC").fetchall()
    finally:
        conn.close()
    out = []
    for (payload,) in rows:
        try:
            item = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def _write_saved(games: list[dict[str, Any]]) -> None:
    conn = _db()
    try:
        conn.execute("DELETE FROM games")
        # liste yeniden eskiye; rowid artan sırada eski kayıt önce yazılır
        for g in reversed(games):
            gid = str(g.get("id") or uuid.uuid4().hex[:12])
            g["id"] = gid
            conn.execute(
                "INSERT INTO games (id, saved_at, payload) VALUES (?, ?, ?)",
                (gid, str(g.get("date") or ""), json.dumps(g, ensure_ascii=False)),
            )
        conn.commit()
    finally:
        conn.close()


def _summary_game(g: dict[str, Any]) -> dict[str, Any]:
    moves = g.get("moves") or []
    return {
        "id": g.get("id"),
        "name": g.get("name") or g.get("opening_name") or "Kayıtlı oyun",
        "opening_name": g.get("opening_name"),
        "opening_id": g.get("opening_id"),
        "date": g.get("date"),
        "result": g.get("result"),
        "move_count": len(moves),
        "accuracy_white": g.get("accuracy_white"),
        "accuracy_black": g.get("accuracy_black"),
        "elo": g.get("elo"),
        "user_side": g.get("user_side"),
    }


def analyze_game_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Kayıtlı veya verilen oyunun hamlelerini sınıflandırır ve değerlendirme grafiği üretir."""
    moves = data.get("moves")
    game = None
    gid = data.get("id")
    if gid and not moves:
        with SAVED_LOCK:
            game = next((g for g in _load_saved() if g.get("id") == gid), None)
        if game is None:
            raise ValueError("Kayıtlı oyun bulunamadı.")
        moves = game.get("moves") or []
    if not isinstance(moves, list):
        raise ValueError("Hamle listesi gerekli.")
    start = data.get("start_fen") or (game or {}).get("start_fen") or chess.STARTING_FEN
    board = chess.Board(start)
    out_moves = []
    evals = []
    with ENGINE_LOCK:
        cf = get_engine()
        ev0 = cf.evaluate(board)
        evals.append({"ply": 0, "cp": ev0.get("cp"), "text": ev0.get("text"), "white_share": ev0.get("white_share")})
        prev_cat = None
        for i, m in enumerate(moves):
            uci = m.get("uci") if isinstance(m, dict) else str(m)
            move = chess.Move.from_uci(uci)
            if move not in board.legal_moves:
                raise ValueError(f"Yasal olmayan hamle: {uci}")
            existing = m.get("cls") if isinstance(m, dict) else None
            need = data.get("force") or not existing or not (existing.get("category") or existing.get("category_id"))
            if isinstance(m, dict) and m.get("category_id") and not existing:
                existing = {"category_id": m.get("category_id"), "category": m.get("category"), "accuracy": m.get("accuracy")}
                need = bool(data.get("force"))
            if need:
                booked = book_classification(board, move)
                cls = booked if booked is not None else cf.classify_move(board, move, prev_category=prev_cat)
            else:
                cls = existing
            san = board.san(move)
            side = "white" if board.turn == chess.WHITE else "black"
            frm = chess.square_name(move.from_square)
            to = chess.square_name(move.to_square)
            fen_before = board.fen()
            board.push(move)
            ev = cf.evaluate(board)
            best = None
            if not board.is_game_over():
                try:
                    choice = cf.choose_move(board, 3200, ["best"])
                    if choice.get("ok"):
                        best = {"uci": choice.get("move_uci"), "san": choice.get("move_san"),
                                "from": choice.get("from"), "to": choice.get("to")}
                except Exception:
                    best = None
            cat_id = None
            if isinstance(cls, dict):
                cat_id = cls.get("category_id") or ((cls.get("category") or {}).get("id") if isinstance(cls.get("category"), dict) else None)
            prev_cat = cat_id
            item = {
                "ply": i + 1,
                "uci": uci,
                "san": san,
                "from": frm,
                "to": to,
                "side": side,
                "fen_before": fen_before,
                "fen_after": board.fen(),
                "cls": cls,
                "eval": {"cp": ev.get("cp"), "text": ev.get("text"), "white_share": ev.get("white_share"), "mate": ev.get("mate")},
                "best": best,
            }
            out_moves.append(item)
            evals.append({"ply": i + 1, "cp": ev.get("cp"), "text": ev.get("text"), "white_share": ev.get("white_share")})
    def avg(side: str) -> float | None:
        vals = []
        for m in out_moves:
            if m["side"] != side:
                continue
            cls = m.get("cls") or {}
            acc = cls.get("accuracy") if isinstance(cls, dict) else None
            if acc is None and isinstance(cls, dict) and (cls.get("category_id") == "book"):
                acc = 100
            if acc is not None:
                vals.append(float(acc))
        if not vals:
            return None
        return round(sum(vals) / len(vals), 1)
    result = {
        "ok": True,
        "id": gid,
        "moves": out_moves,
        "evals": evals,
        "accuracy_white": avg("white"),
        "accuracy_black": avg("black"),
        "final_fen": board.fen(),
    }
    if gid and data.get("save", True):
        with SAVED_LOCK:
            games = _load_saved()
            for g in games:
                if g.get("id") == gid:
                    old_moves = g.get("moves") or []
                    merged = []
                    for i, item in enumerate(out_moves):
                        base = old_moves[i] if i < len(old_moves) and isinstance(old_moves[i], dict) else {}
                        row = dict(base)
                        for k in ("uci", "san", "from", "to", "side", "fen_before", "fen_after"):
                            row[k] = item[k]
                        row["cls"] = item["cls"]
                        row["eval"] = item["eval"]
                        merged.append(row)
                    g["moves"] = merged
                    g["evals"] = evals
                    g["accuracy_white"] = result["accuracy_white"]
                    g["accuracy_black"] = result["accuracy_black"]
                    break
            _write_saved(games)
    return result



def resign_payload(data: dict[str, Any]) -> dict[str, Any]:
    user_side = str(data.get("user_side") or data.get("side") or "white").lower()
    if user_side not in ("white", "black"):
        user_side = "white"
    winner = "black" if user_side == "white" else "white"
    winner_tr = "Siyah Kazandı" if winner == "black" else "Beyaz Kazandı"
    return {
        "ok": True,
        "game_over": True,
        "accepted": True,
        "reason": "Terk",
        "winner": winner,
        "winner_tr": winner_tr,
        "result": "0-1" if winner == "black" else "1-0",
        "status": winner_tr + " — Terk",
        "user_side": user_side,
    }


def offer_draw_payload(data: dict[str, Any]) -> dict[str, Any]:
    board = chess.Board(data.get("fen") or chess.STARTING_FEN)
    engine_color_name = str(data.get("engine_color") or "").lower()
    user_side = str(data.get("user_side") or "white").lower()
    if engine_color_name not in ("white", "black"):
        engine_color_name = "black" if user_side == "white" else "white"
    engine_color = chess.WHITE if engine_color_name == "white" else chess.BLACK
    move_count = data.get("move_count")
    try:
        move_count = int(move_count)
    except (TypeError, ValueError):
        move_count = board.fullmove_number
    pieces = len(board.piece_map())
    with ENGINE_LOCK:
        cf = get_engine()
        cf._full_strength()
        info = cf.engine.analyse(board, chess.engine.Limit(depth=12, time=0.25))
    from customfish_engine import score_to_cp, mate_of
    cp = score_to_cp(info["score"], engine_color)
    mate = mate_of(info["score"], engine_color)
    being_mated = mate is not None and mate < 0
    engine_cp = cp
    accept = False
    why = ""
    if being_mated or engine_cp <= -80:
        accept = True
        why = "worse"
    elif abs(engine_cp) <= 35 and move_count >= 12:
        accept = True
        why = "equal"
    elif abs(engine_cp) <= 50 and pieces <= 12:
        accept = True
        why = "endgame"
    elif board.halfmove_clock >= 40 and abs(engine_cp) <= 60:
        accept = True
        why = "fifty"
    if accept:
        return {
            "ok": True, "accepted": True, "game_over": True,
            "reason": "Anlaşmalı Beraberlik", "winner": None, "winner_tr": "Berabere",
            "result": "1/2-1/2", "status": "Berabere — Anlaşmalı Beraberlik",
            "engine_cp": engine_cp, "mate": mate, "why": why,
            "message": "CustomFish beraberlik teklifini kabul etti.",
        }
    return {
        "ok": True, "accepted": False, "game_over": False,
        "reason": None, "engine_cp": engine_cp, "mate": mate,
        "message": "CustomFish beraberlik teklifini reddetti — oyun devam ediyor.",
    }



STAT_CATEGORIES = [
    "brilliant", "great", "complex", "book", "best", "excellent", "good",
    "inaccuracy", "mistake", "miss", "blunder",
]


def categorize_time_control(base_min: Any = 0, inc_sec: Any = 0, enabled: bool = True) -> dict[str, Any]:
    try:
        base = float(base_min or 0)
    except (TypeError, ValueError):
        base = 0.0
    try:
        inc = float(inc_sec or 0)
    except (TypeError, ValueError):
        inc = 0.0
    if not enabled or (base <= 0 and inc <= 0):
        return {"mode": "unlimited", "tr": "Süresiz", "rated": False, "total_est": 0, "base_min": base, "inc_sec": inc}
    total = base * 60.0 + 40.0 * inc
    if total < 180:
        mode, tr = "bullet", "Bullet"
    elif total < 600:
        mode, tr = "blitz", "Blitz"
    else:
        mode, tr = "classical", "Klasik"
    return {"mode": mode, "tr": tr, "rated": True, "total_est": total, "base_min": base, "inc_sec": inc}


def k_factor(mode: str, games_played: int, elo: int) -> int:
    provisional = games_played < 10
    if mode == "bullet":
        return 40 if provisional else 24
    if mode == "blitz":
        return 40 if provisional else 20
    if mode == "classical":
        if provisional:
            return 32
        if elo >= 2400:
            return 10
        return 16
    return 0


def elo_delta(player_elo: int, opp_elo: int, score: float, k: int) -> int:
    expected = 1.0 / (1.0 + 10.0 ** ((opp_elo - player_elo) / 400.0))
    return int(round(k * (score - expected)))


def _ensure_stats_tables(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS player_ratings (
        mode TEXT PRIMARY KEY,
        elo INTEGER NOT NULL,
        peak INTEGER NOT NULL,
        games INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        draws INTEGER NOT NULL DEFAULT 0,
        losses INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS rating_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mode TEXT NOT NULL,
        elo INTEGER NOT NULL,
        game_id TEXT,
        created TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS game_stats (
        game_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        user_side TEXT,
        result TEXT,
        outcome TEXT,
        accuracy REAL,
        categories TEXT,
        rated INTEGER,
        elo_before INTEGER,
        elo_after INTEGER,
        delta INTEGER,
        engine_elo INTEGER,
        created TEXT
    )""")
    conn.execute("CREATE VIEW IF NOT EXISTS saved_games AS SELECT id, saved_at, payload FROM games")
    for mode in ("bullet", "blitz", "classical"):
        conn.execute(
            "INSERT OR IGNORE INTO player_ratings (mode, elo, peak, games, wins, draws, losses) VALUES (?, 1200, 1200, 0, 0, 0, 0)",
            (mode,),
        )
    conn.commit()


def _rating_row(conn: sqlite3.Connection, mode: str) -> dict[str, Any]:
    row = conn.execute("SELECT mode, elo, peak, games, wins, draws, losses FROM player_ratings WHERE mode = ?", (mode,)).fetchone()
    if not row:
        return {"mode": mode, "elo": 1200, "peak": 1200, "games": 0, "wins": 0, "draws": 0, "losses": 0}
    return {"mode": row[0], "elo": row[1], "peak": row[2], "games": row[3], "wins": row[4], "draws": row[5], "losses": row[6]}


def _badge_text(mode, elo_before, elo_after, delta, rated):
    label = {"bullet": "Bullet", "blitz": "Blitz", "classical": "Klasik", "unlimited": "Süresiz"}.get(mode, mode)
    if not rated:
        return "Süresiz (Derecesiz)"
    sign = f"+{delta}" if delta and delta > 0 else str(delta)
    return f"{label} ELO: {elo_before} → {elo_after} ({sign})"


def record_result_payload(data: dict[str, Any]) -> dict[str, Any]:
    game_id = str(data.get("game_id") or "").strip()
    if not game_id:
        raise ValueError("game_id gerekli.")
    mode = str(data.get("mode") or "unlimited")
    if data.get("base_min") is not None or data.get("time_control"):
        tc = data.get("time_control") or {}
        if isinstance(tc, str) and "+" in tc:
            a, b = tc.split("+", 1)
            cat = categorize_time_control(a, b, True)
        else:
            cat = categorize_time_control(data.get("base_min", 0), data.get("inc_sec", 0), bool(data.get("timed", True)))
        mode = cat["mode"]
    if mode in ("klasik", "classical"):
        mode = "classical"
    if mode not in ("bullet", "blitz", "classical", "unlimited"):
        mode = "unlimited"
    user_side = str(data.get("user_side") or "white").lower()
    result = str(data.get("result") or "*")
    if result == "1/2-1/2" or data.get("outcome") == "draw":
        outcome, score = "draw", 0.5
    elif (result == "1-0" and user_side == "white") or (result == "0-1" and user_side == "black") or data.get("outcome") == "win":
        outcome, score = "win", 1.0
    else:
        outcome, score = "loss", 0.0
    try:
        engine_elo = int(data.get("engine_elo") or 1500)
    except (TypeError, ValueError):
        engine_elo = 1500
    cats = data.get("categories") or {}
    if not isinstance(cats, dict):
        cats = {}
    clean_cats = {k: int(cats.get(k) or 0) for k in STAT_CATEGORIES}
    accuracy = data.get("accuracy")
    try:
        accuracy = None if accuracy is None else float(accuracy)
    except (TypeError, ValueError):
        accuracy = None

    with SAVED_LOCK:
        conn = _db()
        try:
            _ensure_stats_tables(conn)
            existing = conn.execute("SELECT game_id, mode, elo_before, elo_after, delta, rated, outcome FROM game_stats WHERE game_id = ?", (game_id,)).fetchone()
            if existing:
                return {
                    "ok": True, "duplicate": True, "game_id": game_id, "mode": existing[1],
                    "elo_before": existing[2], "elo_after": existing[3], "delta": existing[4],
                    "rated": bool(existing[5]), "outcome": existing[6],
                    "badge": _badge_text(existing[1], existing[2], existing[3], existing[4], bool(existing[5])),
                }
            rated = mode in ("bullet", "blitz", "classical")
            elo_before = elo_after = delta = None
            k_used = 0
            if rated:
                row = _rating_row(conn, mode)
                elo_before = int(row["elo"])
                k_used = k_factor(mode, int(row["games"]), elo_before)
                delta = elo_delta(elo_before, engine_elo, score, k_used)
                elo_after = max(100, elo_before + delta)
                delta = elo_after - elo_before
                peak = max(int(row["peak"]), elo_after)
                wins = int(row["wins"]) + (1 if outcome == "win" else 0)
                draws = int(row["draws"]) + (1 if outcome == "draw" else 0)
                losses = int(row["losses"]) + (1 if outcome == "loss" else 0)
                conn.execute(
                    "UPDATE player_ratings SET elo=?, peak=?, games=?, wins=?, draws=?, losses=? WHERE mode=?",
                    (elo_after, peak, int(row["games"]) + 1, wins, draws, losses, mode),
                )
                conn.execute(
                    "INSERT INTO rating_history (mode, elo, game_id, created) VALUES (?, ?, ?, ?)",
                    (mode, elo_after, game_id, datetime.now().isoformat(timespec="seconds")),
                )
            conn.execute(
                """INSERT INTO game_stats
                   (game_id, mode, user_side, result, outcome, accuracy, categories, rated, elo_before, elo_after, delta, engine_elo, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (game_id, mode, user_side, result, outcome, accuracy, json.dumps(clean_cats), 1 if rated else 0,
                 elo_before, elo_after, delta, engine_elo, datetime.now().isoformat(timespec="seconds")),
            )
            conn.commit()
        finally:
            conn.close()
    label = {"bullet": "Bullet", "blitz": "Blitz", "classical": "Klasik", "unlimited": "Süresiz"}[mode]
    if rated:
        sign = f"+{delta}" if delta and delta > 0 else str(delta)
        badge = f"{label} ELO: {elo_before} → {elo_after} ({sign})"
    else:
        badge = "Süresiz (Derecesiz)"
    return {
        "ok": True, "duplicate": False, "game_id": game_id, "mode": mode, "rated": rated,
        "outcome": outcome, "elo_before": elo_before, "elo_after": elo_after, "delta": delta,
        "k": k_used, "badge": badge,
    }


def stats_payload(mode_filter: str | None = None) -> dict[str, Any]:
    mode_filter = (mode_filter or "all").lower()
    if mode_filter in ("tumu", "tümü", ""):
        mode_filter = "all"
    if mode_filter == "klasik":
        mode_filter = "classical"
    with SAVED_LOCK:
        conn = _db()
        try:
            _ensure_stats_tables(conn)
            ratings = {m: _rating_row(conn, m) for m in ("bullet", "blitz", "classical")}
            rows = conn.execute(
                "SELECT game_id, mode, outcome, accuracy, categories, created FROM game_stats ORDER BY rowid ASC"
            ).fetchall()
            history = {}
            for m in ("bullet", "blitz", "classical"):
                history[m] = [r[0] for r in conn.execute("SELECT elo FROM rating_history WHERE mode = ? ORDER BY id ASC", (m,)).fetchall()]
        finally:
            conn.close()
    games = []
    for gid, mode, outcome, accuracy, categories, created in rows:
        try:
            cats = json.loads(categories or "{}")
        except json.JSONDecodeError:
            cats = {}
        games.append({"game_id": gid, "mode": mode, "outcome": outcome, "accuracy": accuracy, "categories": cats, "created": created})
    if mode_filter != "all":
        games = [g for g in games if g["mode"] == mode_filter]
    total = len(games)
    wins = sum(1 for g in games if g["outcome"] == "win")
    draws = sum(1 for g in games if g["outcome"] == "draw")
    losses = sum(1 for g in games if g["outcome"] == "loss")
    accs = [float(g["accuracy"]) for g in games if g["accuracy"] is not None]
    streak = best = 0
    for g in games:
        if g["outcome"] == "win":
            streak += 1
            best = max(best, streak)
        else:
            streak = 0
    cat_totals = {k: 0 for k in STAT_CATEGORIES}
    for g in games:
        for k in STAT_CATEGORIES:
            cat_totals[k] += int((g["categories"] or {}).get(k) or 0)
    cat_sum = sum(cat_totals.values()) or 1
    breakdown = []
    for k in STAT_CATEGORIES:
        breakdown.append({"id": k, "count": cat_totals[k], "pct": round(100.0 * cat_totals[k] / cat_sum, 1)})
    def pct(n: int) -> float:
        return round(100.0 * n / total, 1) if total else 0.0
    return {
        "ok": True,
        "filter": mode_filter,
        "ratings": ratings,
        "history": history,
        "total": total,
        "wins": wins, "draws": draws, "losses": losses,
        "win_pct": pct(wins), "draw_pct": pct(draws), "loss_pct": pct(losses),
        "avg_accuracy": round(sum(accs) / len(accs), 1) if accs else None,
        "current_streak": streak,
        "best_streak": best,
        "categories": breakdown,
    }


def reset_stats() -> dict[str, Any]:
    with SAVED_LOCK:
        conn = _db()
        try:
            _ensure_stats_tables(conn)
            conn.execute("DELETE FROM game_stats")
            conn.execute("DELETE FROM rating_history")
            conn.execute("DELETE FROM player_ratings")
            _ensure_stats_tables(conn)
            conn.commit()
        finally:
            conn.close()
    return {"ok": True}


def _insufficient_mating_material(board: chess.Board, color: chess.Color) -> bool:
    pieces = [p for p in board.piece_map().values() if p.color == color]
    non_king = [p for p in pieces if p.piece_type != chess.KING]
    if not non_king:
        return True
    if len(non_king) == 1 and non_king[0].piece_type in (chess.BISHOP, chess.KNIGHT):
        return True
    return False


def timeout_payload(data: dict[str, Any]) -> dict[str, Any]:
    board = chess.Board(data.get("fen") or chess.STARTING_FEN)
    flagged = str(data.get("flagged_side") or data.get("side") or "white").lower()
    if flagged not in ("white", "black"):
        flagged = "white"
    winner_side = "black" if flagged == "white" else "white"
    winner_color = chess.BLACK if winner_side == "black" else chess.WHITE
    if _insufficient_mating_material(board, winner_color):
        return {
            "ok": True, "game_over": True, "draw": True,
            "reason": "Süre Bitti (Yetersiz Materyal)",
            "winner": None, "winner_tr": "Berabere",
            "result": "1/2-1/2",
            "status": "Berabere — Süre Bitti (Yetersiz Materyal)",
            "flagged_side": flagged,
        }
    winner_tr = "Beyaz Kazandı" if winner_side == "white" else "Siyah Kazandı"
    return {
        "ok": True, "game_over": True, "draw": False,
        "reason": "Süre Bitti",
        "winner": winner_side, "winner_tr": winner_tr,
        "result": "1-0" if winner_side == "white" else "0-1",
        "status": winner_tr + " — Süre Bitti",
        "flagged_side": flagged,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "CustomFish/4.1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/meta":
            info: dict[str, Any] = {
                "categories": [CATEGORIES[k] for k in CATEGORY_ORDER],
                "summary_order": [CATEGORIES[k] for k in SUMMARY_ORDER],
                "version": "4.1.0",
            }
            try:
                with ENGINE_LOCK:
                    cf = get_engine()
                info.update({"engine": cf.name, "engine_path": cf.path, "ok": True})
            except StockfishNotFound as e:
                info.update({"ok": False, "error": str(e)})
            except Exception as e:
                info.update({"ok": False, "error": "Stockfish başlatılamadı: " + str(e)})
            self._json(info)
        elif path == "/api/health":
            self._json({"ok": True, "version": "4.1.0"})
        elif path == "/api/openings":
            self._json({"ok": True, "openings": openings_payload(), "count": len(openings_payload())})
        elif path == "/api/stats":
            q = ""
            if "?" in self.path:
                q = self.path.split("?", 1)[1]
            mode = "all"
            for part in q.split("&"):
                if part.startswith("mode="):
                    mode = part.split("=", 1)[1]
            self._json(stats_payload(mode))
        elif path == "/api/ratings":
            self._json(stats_payload("all"))
        elif path == "/api/saved_games":
            with SAVED_LOCK:
                games = _load_saved()
            self._json({"ok": True, "games": [_summary_game(g) for g in games]})
        elif path.startswith("/api/saved_games/"):
            gid = path.split("/")[-1]
            with SAVED_LOCK:
                game = next((g for g in _load_saved() if g.get("id") == gid), None)
            if game is None:
                self._json({"ok": False, "error": "Kayıtlı oyun bulunamadı"}, 404)
            else:
                self._json({"ok": True, "game": game})
        else:
            self._json({"ok": False, "error": "Bulunamadı"}, 404)

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path.startswith("/api/saved_games/"):
            gid = path.split("/")[-1]
            with SAVED_LOCK:
                games = _load_saved()
                kept = [g for g in games if g.get("id") != gid]
                if len(kept) == len(games):
                    self._json({"ok": False, "error": "Kayıtlı oyun bulunamadı"}, 404)
                    return
                _write_saved(kept)
            self._json({"ok": True, "deleted": gid})
            return
        self._json({"ok": False, "error": "Bulunamadı"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        data = self._read_json()
        try:
            if path == "/api/timeout":
                self._json(timeout_payload(data))
                return
            if path == "/api/record_result":
                self._json(record_result_payload(data))
                return
            if path == "/api/stats/reset":
                self._json(reset_stats())
                return
            if path == "/api/time_category":
                self._json({"ok": True, **categorize_time_control(data.get("base_min", 0), data.get("inc_sec", 0), bool(data.get("enabled", True)))})
                return
            if path == "/api/resign":
                self._json(resign_payload(data))
                return
            if path == "/api/offer_draw":
                self._json(offer_draw_payload(data))
                return
            if path == "/api/saved_games":
                moves = data.get("moves") or []
                if not isinstance(moves, list):
                    self._json({"ok": False, "error": "Hamle listesi geçersiz"}, 400)
                    return
                game = {
                    "id": uuid.uuid4().hex[:12],
                    "name": data.get("name") or data.get("opening_name") or "Kayıtlı oyun",
                    "opening_name": data.get("opening_name"),
                    "opening_id": data.get("opening_id"),
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "result": data.get("result") or "*",
                    "elo": data.get("elo"),
                    "user_side": data.get("user_side"),
                    "start_fen": data.get("start_fen") or chess.STARTING_FEN,
                    "priority": data.get("priority"),
                    "accuracy_white": data.get("accuracy_white"),
                    "accuracy_black": data.get("accuracy_black"),
                    "pgn": data.get("pgn"),
                    "moves": moves,
                    "evals": data.get("evals") or [],
                }
                with SAVED_LOCK:
                    games = _load_saved()
                    games.insert(0, game)
                    _write_saved(games)
                self._json({"ok": True, "game": _summary_game(game), "id": game["id"]})
                return
            if path == "/api/analyze_game":
                res = analyze_game_payload(data)
                self._json(res)
                return
            if path == "/api/position":
                board = chess.Board(data.get("fen") or chess.STARTING_FEN)
                self._json({"ok": True, **position_payload(board)})
                return
            if path == "/api/new_game":
                opening_id = str(data.get("opening_id") or data.get("opening") or "start")
                played = play_opening(opening_id)
                board = played["board"]
                self._json({
                    "ok": True,
                    "opening": played["opening"],
                    "moves": played["moves"],
                    "start_fen": chess.STARTING_FEN,
                    **position_payload(board),
                })
                return
            if path == "/api/apply":
                board = chess.Board(data.get("fen") or chess.STARTING_FEN)
                uci = str(data.get("uci") or "")
                move = chess.Move.from_uci(uci)
                if move not in board.legal_moves:
                    self._json({"ok": False, "error": "Yasal olmayan hamle"}, 400)
                    return
                san = board.san(move)
                side = "white" if board.turn == chess.WHITE else "black"
                frm = chess.square_name(move.from_square)
                to = chess.square_name(move.to_square)
                prev = data.get("prev_category")
                classification = book_classification(board, move)
                if classification is None and data.get("classify", True):
                    with ENGINE_LOCK:
                        cf = get_engine()
                        classification = cf.classify_move(board, move, prev_category=prev if isinstance(prev, str) else None)
                board.push(move)
                payload = {"ok": True, "san": san, "uci": uci, "from": frm, "to": to, "side": side,
                           **position_payload(board)}
                if classification:
                    payload["classification"] = classification
                    payload["category"] = classification.get("category")
                self._json(payload)
                return
            if path in ("/api/move", "/api/analyze"):
                board = chess.Board(data.get("fen") or chess.STARTING_FEN)
                elo = data.get("elo", 1500)
                prio = data.get("priority_order", data.get("priority", ["auto"]))
                prev = data.get("prev_category")
                with ENGINE_LOCK:
                    cf = get_engine()
                    cap = None
                    if data.get("clock_ms") is not None:
                        try:
                            remain = float(data.get("clock_ms"))
                            # Keep a safety margin so the engine does not flag on a low clock.
                            cap = max(0.05, min(2.0, remain / 1000.0 * 0.25))
                            if remain > 15000:
                                cap = None
                        except (TypeError, ValueError):
                            cap = None
                    res = cf.choose_move(board, elo, prio, prev_category=prev if isinstance(prev, str) else None, time_cap=cap)
                    if res.get("ok"):
                        if path == "/api/move":
                            board.push(chess.Move.from_uci(res["move_uci"]))
                            res["after"] = position_payload(board)
                        res["eval_white"] = cf.evaluate(board)
                self._json(res, 200 if res.get("ok") else 400)
                return
            if path == "/api/classify":
                board = chess.Board(data.get("fen") or chess.STARTING_FEN)
                move = chess.Move.from_uci(str(data.get("uci") or ""))
                prev = data.get("prev_category")
                booked = book_classification(board, move)
                if booked is not None:
                    self._json({"ok": True, **booked})
                    return
                with ENGINE_LOCK:
                    cf = get_engine()
                    res = cf.classify_move(board, move, prev_category=prev if isinstance(prev, str) else None)
                self._json({"ok": True, **res})
                return
            if path == "/api/eval":
                board = chess.Board(data.get("fen") or chess.STARTING_FEN)
                with ENGINE_LOCK:
                    cf = get_engine()
                    res = cf.evaluate(board)
                self._json({"ok": True, **res, **board_status(board)})
                return
            self._json({"ok": False, "error": "Bulunamadı"}, 404)
        except StockfishNotFound as e:
            self._json({"ok": False, "error": str(e)}, 503)
        except (ValueError, AssertionError) as e:
            self._json({"ok": False, "error": "Geçersiz istek: " + str(e)}, 400)
        except Exception as e:  # pragma: no cover
            self._json({"ok": False, "error": "Sunucu hatası: " + str(e)}, 500)


INDEX_HTML = ""  # aşağıda doldurulur
INDEX_HTML = r"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CustomFish v4.1</title>
<style>
:root{
  --bg:#262421; --panel:#302e2b; --panel2:#3a3734; --line:#3d3a36;
  --text:#ffffff; --muted:#bab7b2; --accent:#81b64c; --accent2:#a3d160;
  --font:"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font-family:var(--font)}
button,input{font-family:inherit}
header.appbar{display:flex;align-items:center;gap:14px;padding:10px 18px;background:#21201d;border-bottom:1px solid #1a1917}
.logo{font-size:22px;font-weight:800;letter-spacing:.2px}
.logo span{color:var(--accent)}
.logo small{font-size:12px;color:var(--muted);font-weight:600;margin-left:6px}
#engineBadge{font-size:12px;background:#2c3a22;color:#d4efb0;border:1px solid #4a6b32;padding:4px 10px;border-radius:999px}
#engineBadge.err{background:#3a2222;color:#ffb0b0;border-color:#6b3232}
.grow{flex:1}
main.layout{display:grid;grid-template-columns:minmax(340px,760px) 400px;gap:18px;padding:16px 18px 24px;justify-content:center;align-items:start}
.boardCol{display:flex;flex-direction:column;gap:8px}
.boardWrap{display:flex;gap:8px;align-items:stretch}
.evalbar{width:28px;background:#403d39;border-radius:3px;position:relative;overflow:hidden;flex:0 0 28px}
.evalbar .w{background:#f1f1f1;width:100%;position:absolute;left:0;right:0;bottom:0;transition:height .35s ease}
.evalbar .lbl{position:absolute;left:0;right:0;text-align:center;font-size:10px;font-weight:800;z-index:2}
.boardShell{position:relative;width:min(78vh,680px);aspect-ratio:1;flex:0 0 auto}
#board{display:grid;grid-template-columns:repeat(8,1fr);grid-template-rows:repeat(8,1fr);width:100%;height:100%;border-radius:3px;overflow:visible;box-shadow:0 8px 28px rgba(0,0,0,.45);user-select:none;touch-action:none;position:relative}
.sq{position:relative;display:flex;align-items:center;justify-content:center;cursor:pointer}
.sq .pc{width:92%;height:92%;pointer-events:none;z-index:2;position:relative;display:block}
.sq .pc svg{width:100%;height:100%;display:block;filter:drop-shadow(0 1px 1px rgba(0,0,0,.25))}
.cls-hl{position:absolute;inset:0;pointer-events:none;z-index:1}
.sq.sel .cls-hl.selhl{background:rgba(20,85,30,.35)}
.sq.chk::before{content:"";position:absolute;inset:0;background:radial-gradient(circle,rgba(255,0,0,.85) 0%,rgba(231,0,0,.55) 40%,rgba(169,0,0,0) 78%);z-index:1;pointer-events:none}
.sq.sug{outline:3px solid #5c8bb0;outline-offset:-3px;z-index:2}
.dot{position:absolute;width:30%;height:30%;border-radius:50%;background:rgba(0,0,0,.16);z-index:3;pointer-events:none}
.ring{position:absolute;inset:5%;border-radius:50%;border:7px solid rgba(0,0,0,.16);z-index:3;pointer-events:none}
.coord{position:absolute;font-size:11px;font-weight:800;pointer-events:none;z-index:4;line-height:1}
.coord.f{right:3px;bottom:2px}
.coord.r{left:3px;top:2px}
.mbadge-board{position:absolute;z-index:8;pointer-events:none;width:42%;height:42%;transform:translate(38%,-42%);filter:drop-shadow(0 1px 2px rgba(0,0,0,.45))}
.mbadge-board svg{width:100%;height:100%;display:block}
.ghost{position:fixed;z-index:50;pointer-events:none;width:72px;height:72px;transform:translate(-50%,-50%)}
.ghost svg{width:100%;height:100%}
.banner{display:none;position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);background:rgba(38,36,33,.94);border:1px solid #555;border-radius:10px;padding:16px 22px;z-index:12;text-align:center;min-width:240px;box-shadow:0 10px 30px rgba(0,0,0,.45)}
.banner.show{display:block}
.banner h3{margin:0 0 6px;font-size:22px}
.banner p{margin:0;color:var(--muted)}
#statusLine{min-height:20px;font-size:13px;color:#d8d4cc;padding-left:36px}
.side{background:var(--panel);border-radius:8px;overflow:hidden;display:flex;flex-direction:column;min-height:640px;box-shadow:0 8px 24px rgba(0,0,0,.28)}
.tabs{display:flex;background:#262421}
.tabs button{flex:1;background:transparent;border:0;color:var(--muted);padding:12px 8px;font-weight:700;cursor:pointer;border-bottom:3px solid transparent}
.tabs button.on{color:#fff;border-bottom-color:var(--accent);background:#302e2b}
.tabpane{display:none;padding:12px;overflow:auto;flex:1}
.tabpane.on{display:block}
.card{background:#262421;border-radius:6px;padding:10px;margin-bottom:10px}
.card h2{margin:0 0 8px;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.7px}
.row{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
button{background:var(--panel2);color:var(--text);border:1px solid #4a4642;border-radius:5px;padding:7px 10px;cursor:pointer;font-size:13px}
button:hover{background:#45423e}
button.primary{background:var(--accent);border-color:#6a9a3c;color:#fff;font-weight:800}
button.active{outline:2px solid var(--accent)}
input[type=number],input[type=text],input[type=search]{background:#1f1e1c;color:var(--text);border:1px solid #4a4642;border-radius:5px;padding:7px 8px}
input[type=range]{flex:1;accent-color:var(--accent)}
.preset{padding:4px 8px;font-size:12px}
#openingList{max-height:220px;overflow:auto;margin-top:6px;border-radius:5px;background:#1f1e1c}
.op{display:flex;justify-content:space-between;gap:8px;padding:7px 8px;cursor:pointer;border-bottom:1px solid #2c2a27;font-size:13px}
.op:hover,.op.on{background:#3a4a2c}
.op .eco{color:#d5a47d;font-weight:800;font-size:12px}
.op .en{color:var(--muted);font-size:11px}
#moveList{max-height:210px;overflow:auto;font-size:14px}
.mv{display:grid;grid-template-columns:34px 1fr 1fr;gap:4px;padding:3px 2px;border-bottom:1px solid #33302c}
.mv span.cell{display:flex;align-items:center;gap:6px}
.mini{width:18px;height:18px;display:inline-flex;flex-shrink:0}
.mini svg,.sumicon svg,.chipicon svg{width:100%;height:100%;display:block}
.sumtable{width:100%;border-collapse:collapse;font-size:13px}
.sumtable td{padding:5px 4px;border-bottom:1px solid #33302c;vertical-align:middle}
.sumtable td.nm{color:#f0eeea;font-weight:600}
.sumtable td.cnt{text-align:center;font-weight:800;width:42px}
.sumtable td.ico{width:34px;text-align:center}
.sumicon{width:24px;height:24px;display:inline-flex}
.accrow{display:flex;gap:8px;margin-bottom:8px}
.acc{flex:1;background:#1f1e1c;border-radius:6px;padding:8px;text-align:center}
.acc b{display:block;font-size:22px;margin-top:2px}
.acc span{font-size:12px;color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:4px 9px 4px 4px;font-size:12px;border:1px solid #4a4642;cursor:pointer;background:#22201e}
.chipicon{width:20px;height:20px;display:inline-flex}
.chip.on{border-color:#fff;background:#3a3734}
.prio{list-style:none;margin:8px 0 0;padding:0;display:flex;flex-direction:column;gap:4px}
.prio li{display:flex;align-items:center;gap:6px;background:#1f1e1c;border-radius:6px;padding:4px 6px;font-size:13px}
.prio li button{padding:2px 7px}
.prio li .idx{color:var(--muted);width:18px}
#cands{max-height:220px;overflow:auto;font-size:12px}
#cands table{width:100%;border-collapse:collapse}
#cands td,#cands th{padding:4px;border-bottom:1px solid #33302c;text-align:left}
#cands tr.chosen{background:#2c3a22}
#explain{font-size:13px;color:#e6e2dc;margin-top:6px;display:flex;gap:6px;align-items:flex-start}
.themes{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.theme{border:2px solid transparent;border-radius:6px;overflow:hidden;cursor:pointer;background:#1f1e1c;padding:0}
.theme.on{border-color:var(--accent)}
.theme .prev{display:grid;grid-template-columns:repeat(4,1fr);height:54px}
.theme .cap{padding:6px;font-size:12px;text-align:center}
.pieces{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.ptheme{border:2px solid transparent;border-radius:6px;background:#1f1e1c;cursor:pointer;padding:8px;text-align:center}
.ptheme.on{border-color:var(--accent)}
.ptheme .prow{display:flex;justify-content:center;gap:2px;height:42px}
.ptheme .prow span{width:36px;height:36px;display:inline-block}
.small{font-size:12px;color:var(--muted)}
.promo{position:absolute;z-index:15;background:#fff;border-radius:6px;box-shadow:0 8px 24px rgba(0,0,0,.45);display:none;flex-direction:column;overflow:hidden}
.promo button{background:#fff;border:0;border-radius:0;padding:4px;width:64px;height:64px}
.promo button:hover{background:#e8f0d8}
.promo svg{width:54px;height:54px}
.playerbar{display:flex;justify-content:space-between;align-items:center;padding:2px 0 2px 36px;font-size:13px;color:#ddd}
@media (max-width:1040px){main.layout{grid-template-columns:1fr}.boardShell{width:min(92vw,640px)}}

/* Board themes */
.bt-walnut .sq.l{background-color:#c49a62;background-image:repeating-linear-gradient(92deg,rgba(90,48,18,.10) 0 1px,transparent 1px 6px),repeating-linear-gradient(0deg,rgba(255,226,170,.10) 0 1px,transparent 1px 5px),linear-gradient(135deg,#d2aa70,#b8884e 42%,#c99c60 72%,#ae7c46)}
.bt-walnut .sq.d{background-color:#6b3826;background-image:repeating-linear-gradient(88deg,rgba(20,8,4,.22) 0 1px,transparent 1px 5px),repeating-linear-gradient(2deg,rgba(255,190,140,.06) 0 1px,transparent 1px 7px),linear-gradient(125deg,#7c432e,#5a2d1e 46%,#743824 74%,#522618)}
.bt-green .sq.l{background:#eeeed2}.bt-green .sq.d{background:#769656}
.bt-brown .sq.l{background:#f0d9b5}.bt-brown .sq.d{background:#b58863}
.bt-icy .sq.l{background:#eaf0f5}.bt-icy .sq.d{background:#7196b5}
.bt-tournament .sq.l{background:#eae9d2}.bt-tournament .sq.d{background:#4b7399}
.bt-slate .sq.l{background:#cbd2d9}.bt-slate .sq.d{background:#616e7c}
.bt-glass .sq.l{background:#d8e0e8}.bt-glass .sq.d{background:#586b7d}
.bt-purple .sq.l{background:#efefef}.bt-purple .sq.d{background:#8877b7}

.reviewbar{display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding-left:36px}
.arrowLayer{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:7}
.evalGraph{height:54px;margin:4px 0 0 36px;background:#1f1e1c;border-radius:4px;overflow:hidden}
.evalGraph svg{width:100%;height:100%;display:block}
.saved{border-bottom:1px solid #33302c;padding:8px 0}
.saved b{display:block}
.saved .row{margin-top:6px}
#soundToggle{min-width:92px}
.bt-walnut .sq.l{background-color:#c9a272 !important;background-image:repeating-linear-gradient(0deg,rgba(120,72,28,.13) 0 1px,transparent 1px 4px),repeating-linear-gradient(90deg,rgba(255,236,196,.08) 0 2px,transparent 2px 9px),linear-gradient(180deg,#d4b07e,#c9a272 45%,#be945f)}
.bt-walnut .sq.d{background-color:#7c4d2b !important;background-image:repeating-linear-gradient(0deg,rgba(40,18,8,.22) 0 1px,transparent 1px 4px),repeating-linear-gradient(90deg,rgba(255,210,150,.05) 0 2px,transparent 2px 8px),linear-gradient(180deg,#8a5732,#7c4d2b 50%,#6a3f22)}
.bt-oak .sq.l{background-color:#e2c48a;background-image:repeating-linear-gradient(0deg,rgba(140,90,30,.12) 0 1px,transparent 1px 5px),linear-gradient(180deg,#edd3a0,#d7b57a)}
.bt-oak .sq.d{background-color:#a8743e;background-image:repeating-linear-gradient(0deg,rgba(70,40,10,.18) 0 1px,transparent 1px 5px),linear-gradient(180deg,#b7844a,#966433)}
.bt-mahogany .sq.l{background-color:#d7a07a;background-image:repeating-linear-gradient(90deg,rgba(90,30,16,.12) 0 1px,transparent 1px 6px)}
.bt-mahogany .sq.d{background-color:#7a3428;background-image:repeating-linear-gradient(90deg,rgba(30,8,4,.25) 0 1px,transparent 1px 5px)}
.bt-marble .sq.l{background-color:#f4f1ea;background-image:linear-gradient(135deg,rgba(180,180,180,.25),transparent 40%,rgba(160,160,170,.2))}
.bt-marble .sq.d{background-color:#8d8a84;background-image:linear-gradient(120deg,rgba(255,255,255,.18),transparent 45%,rgba(40,40,40,.15))}
.bt-emerald .sq.l{background:#e7f2df}.bt-emerald .sq.d{background:#2f8f62}
.bt-ocean .sq.l{background:#d7eef5}.bt-ocean .sq.d{background:#1f6f8b}
.bt-midnight .sq.l{background:#3d4663}.bt-midnight .sq.d{background:#1b2033}
.bt-sand .sq.l{background:#f3e2b8}.bt-sand .sq.d{background:#c2a15a}
.bt-coral .sq.l{background:#ffe1d6}.bt-coral .sq.d{background:#e07a6a}
.bt-rosewood .sq.l{background:#e7c2b0;background-image:repeating-linear-gradient(0deg,rgba(90,30,30,.1) 0 1px,transparent 1px 5px)}
.bt-rosewood .sq.d{background:#8a3e45;background-image:repeating-linear-gradient(0deg,rgba(30,8,10,.2) 0 1px,transparent 1px 5px)}
.bt-neon .sq.l{background:#1d2433}.bt-neon .sq.d{background:#0c1018}
.bt-neon .sq.l{box-shadow:inset 0 0 0 1px rgba(0,255,220,.15)}
.bt-newspaper .sq.l{background:#f2f2f2}.bt-newspaper .sq.d{background:#4a4a4a}
.bt-bubblegum .sq.l{background:#f8d7ea}.bt-bubblegum .sq.d{background:#b9a0e0}


.modal{display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:40;align-items:center;justify-content:center}
.modal.show{display:flex}
.modalBox{position:relative;background:#302e2b;border:1px solid #4a4642;border-radius:10px;padding:22px 22px 18px;min-width:320px;max-width:420px;box-shadow:0 16px 40px rgba(0,0,0,.5);text-align:center}
.modalBox h2{margin:6px 0 4px;font-size:28px}
.modalBox p{margin:0 0 12px;color:#d8d4cc}
.modalX{position:absolute;right:8px;top:6px;background:transparent;border:0;color:#ccc;font-size:22px;cursor:pointer}
.modalActions{justify-content:center;margin-top:8px}


.clockbar{display:flex;align-items:center;gap:10px;margin:4px 0 4px 36px;background:#1f1e1c;border-radius:6px;padding:6px 10px;border:1px solid #3a3734}
.clockbar.active{outline:2px solid #81b64c;background:#262421}
.clockbar.low{outline:2px solid #ca3431;background:#3a1e1c}
.clockName{font-weight:700}
.eloBadge{font-size:12px;background:#3a3734;border-radius:999px;padding:2px 8px;color:#e6e2dc}
.clockTime{margin-left:auto;font-variant-numeric:tabular-nums;font-size:26px;font-weight:800;letter-spacing:.5px}
.clockbar.low .clockTime{color:#ff6b63}
.tcGrid{display:flex;flex-wrap:wrap;gap:6px}
.tcGrid button.on{outline:2px solid #81b64c}
.eloCards{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.eloCard{background:#1f1e1c;border-radius:6px;padding:8px;text-align:center}
.eloCard b{display:block;font-size:22px}
.eloChart{height:120px;background:#1f1e1c;border-radius:6px;margin-top:6px}
.eloChart svg{width:100%;height:100%}
.wdlBar{display:flex;height:14px;border-radius:6px;overflow:hidden;margin-top:8px;background:#1f1e1c}
.wdlBar span{display:block;height:100%}
.eloDelta{font-weight:800;margin:4px 0 10px}
.eloDelta.up{color:#81b64c}.eloDelta.down{color:#ff6b63}

#langSelect{background:#262421;color:#fff;border:1px solid #3d3a36;border-radius:6px;padding:4px 6px;font-size:13px}
</style>
</head>
<body>
<header class="appbar">
  <div class="logo">Custom<span>Fish</span><small>v4.1</small></div>
  <div id="engineBadge" data-i18n="engineLoading">Motor yükleniyor…</div>
  <div class="grow"></div>
  <select id="langSelect" aria-label="Dil" title="Dil"></select>
  <button id="soundToggle" type="button" data-i18n="soundOn">Ses Açık</button>
  <div class="small" data-i18n="tagline">1–3600 ELO · Chess.com hamle sınıflandırması · WTS STUDIOS</div>
</header>
<main class="layout">
  <section class="boardCol">
    <div class="clockbar" id="topClockBar"><span class="clockName" id="topClockName" data-i18n="opponent">Rakip</span><span class="eloBadge" id="topEloBadge"></span><span class="clockTime" id="topClock">∞</span></div>
    <div class="boardWrap">
      <div class="evalbar" id="evalbar"><div class="w" id="evalw" style="height:50%"></div><div class="lbl" id="evallbl">0.0</div></div>
      <div class="boardShell bt-walnut" id="boardShell">
        <div id="board"></div>
        <svg id="arrowLayer" class="arrowLayer" viewBox="0 0 100 100" preserveAspectRatio="none"></svg>
        <div class="banner" id="endBanner"><h3 id="endTitle"></h3><p id="endSub"></p></div>
        <div class="promo" id="promoBox"></div>
      </div>
    </div>
    <div class="clockbar" id="botClockBar"><span class="clockName" id="botClockName" data-i18n="you">Sen</span><span class="eloBadge" id="botEloBadge"></span><span class="clockTime" id="botClock">∞</span></div>
    <div class="playerbar"><span id="openingName" class="small"></span></div>
    <div class="reviewbar" id="reviewBar">
      <button id="revStart" data-i18n-title="toStart" title="Başa">|&lt;</button>
      <button id="revPrev" data-i18n-title="prev" title="Önceki">&lt;</button>
      <button id="revNext" data-i18n-title="next" title="Sonraki">&gt;</button>
      <button id="revEnd" data-i18n-title="toEnd" title="Sona">&gt;|</button>
      <button id="reviewAnalyze" class="primary" data-i18n="analyze">Analiz Et</button>
      <button id="backToLive" data-i18n="backToGame">Oyuna Dön</button>
      <span id="reviewLabel" class="small"></span>
    </div>
    <div id="evalGraph" class="evalGraph"></div>
    <div id="statusLine"></div>
  </section>
  <aside class="side">
    <div class="tabs">
      <button data-tab="oyun" class="on" data-i18n="tabPlay">Oyun</button>
      <button data-tab="analiz" data-i18n="tabAnalysis">Analiz</button>
      <button data-tab="temalar" data-i18n="tabThemes">Temalar</button>
      <button data-tab="kayitlar" data-i18n="tabSaved">Kayıtlı Oyunlar</button>
      <button data-tab="istatistik" data-i18n="tabStats">İstatistikler</button>
    </div>
    <div class="tabpane on" id="tab-oyun">
      <div class="card">
        <h2 data-i18n="timedMode">Süreli Mod</h2>
        <div class="tcGrid" id="tcPresets"></div>
        <div class="row" style="margin-top:8px">
          <label class="small" data-i18n="customTime">Özel Süre</label>
          <input type="number" id="tcMin" min="0.5" max="180" step="0.5" value="5" style="width:72px" data-i18n-title="minutes" title="Dakika">
          <span class="small" data-i18n="minutes">Dakika</span>
          <input type="number" id="tcInc" min="0" max="60" step="1" value="1" style="width:64px" data-i18n-title="increment" title="Ekleme (sn)">
          <span class="small" data-i18n="increment">Ekleme (sn)</span>
          <button id="tcCustom" data-i18n="apply">Uygula</button>
        </div>
        <div class="small" id="tcLabel" style="margin-top:6px">Süresiz · Derecesiz</div>
      </div>
      <div class="card">
        <h2 data-i18n="openingPicker">Açılış Seçici</h2>
        <input type="search" id="openingSearch" data-i18n-placeholder="searchOpenings" placeholder="Açılış ara: İtalyan, Sicilya, ECO…" style="width:100%">
        <div id="openingList"></div>
      </div>
      <div class="card">
        <h2 data-i18n="game">Oyun</h2>
        <div class="row">
          <button id="newGame" class="primary" data-i18n="newGame">Yeni Oyun</button>
          <button id="restartGame" data-i18n="restart">Yeniden Başlat</button>
          <button id="saveGame" data-i18n="saveGame">Oyunu Kaydet</button>
          <button id="resignBtn" data-i18n="resign">Terk Et</button>
          <button id="drawBtn" data-i18n="offerDraw">Beraberlik Teklif Et</button>
          <button id="undo" data-i18n="undo">Geri Al</button>
          <button id="flip" data-i18n="flip">Tahtayı Çevir</button>
        </div>
        <div class="row" style="margin-top:6px">
          <span class="small" data-i18n="you">Sen</span>
          <button id="sideW" class="active" data-i18n="white">Beyaz</button>
          <button id="sideB" data-i18n="black">Siyah</button>
          <button id="playEngine" data-i18n="playEngine">Motoru Oynat</button>
        </div>
        <div class="row" style="margin-top:6px">
          <input type="text" id="fenIn" placeholder="FEN" style="flex:1;min-width:120px">
          <button id="fenLoad" data-i18n="loadFen">FEN Yükle</button>
          <button id="fenCopy" data-i18n="copyFen">FEN Kopyala</button>
          <button id="pgnCopy" data-i18n="copyPgn">PGN Kopyala</button>
        </div>
      </div>
      <div class="card">
        <h2 data-i18n="moveList">Hamle Listesi</h2>
        <div id="moveList"></div>
      </div>
      <div class="card">
        <h2 data-i18n="classification">Sınıflandırma</h2>
        <div class="accrow">
          <div class="acc"><span data-i18n="whiteAcc">Beyaz Doğruluk</span><b id="accW">—</b></div>
          <div class="acc"><span data-i18n="blackAcc">Siyah Doğruluk</span><b id="accB">—</b></div>
        </div>
        <table class="sumtable" id="sumTable"></table>
      </div>
    </div>
    <div class="tabpane" id="tab-analiz">
      <div class="card">
        <h2>ELO (1–3600)</h2>
        <div class="row">
          <input type="range" id="eloRange" min="1" max="3600" value="1500">
          <input type="number" id="eloNum" min="1" max="3600" value="1500" style="width:80px">
        </div>
        <div class="row" style="margin-top:6px" id="presets"></div>
      </div>
      <div class="card">
        <h2 data-i18n="movePriority">Hamle Önceliği</h2>
        <div class="chips" id="chips"></div>
        <div class="small" style="margin-top:6px" data-i18n="priorityHint">Tıkla: listeye ekle/çıkar. Çift tıkla: sadece o türü seç.</div>
        <ol class="prio" id="prioList"></ol>
        <div class="row" style="margin-top:8px">
          <button id="analyze" class="primary" data-i18n="analyzeSuggest">Motoru Analiz Et / Öner</button>
          <button id="resetPrio" data-i18n="naturalAuto">Doğal (Auto)</button>
        </div>
        <div id="explain"></div>
      </div>
      <div class="card">
        <h2 data-i18n="candidates">Aday Hamleler</h2>
        <div id="cands" class="small" data-i18n="noAnalysis">Henüz analiz yok.</div>
      </div>
    </div>
    <div class="tabpane" id="tab-temalar">
      <div class="card">
        <h2 data-i18n="boardTheme">Tahta Teması</h2>
        <div class="themes" id="boardThemes"></div>
      </div>
      <div class="card">
        <h2 data-i18n="pieceTheme">Taş Teması</h2>
        <div class="pieces" id="pieceThemes"></div>
      </div>
    </div>
    <div class="tabpane" id="tab-istatistik">
      <div class="card">
        <h2>ELO</h2>
        <div class="eloCards" id="eloCards"></div>
      </div>
      <div class="card">
        <h2 data-i18n="eloHistory">ELO Geçmişi</h2>
        <div class="row" id="chartModes"></div>
        <div id="eloChart" class="eloChart"></div>
      </div>
      <div class="card">
        <h2 data-i18n="results">Sonuçlar</h2>
        <div class="row" id="statsFilters"></div>
        <div id="statsMetrics" class="small"></div>
        <div id="wdlBar" class="wdlBar"></div>
      </div>
      <div class="card">
        <h2 data-i18n="moveTypes">Hamle Türleri</h2>
        <table class="sumtable" id="lifeCats"></table>
        <div class="row" style="margin-top:8px"><button id="statsReset" data-i18n="resetStats">İstatistikleri Sıfırla</button></div>
      </div>
    </div>
    <div class="tabpane" id="tab-kayitlar">
      <div class="card">
        <h2 data-i18n="savedGames">Kayıtlı Oyunlar</h2>
        <div id="savedList" class="small" data-i18n="noSaved">Henüz kayıt yok.</div>
      </div>
    </div>
  </aside>
</main>

<div class="modal" id="gameOverModal" aria-hidden="true">
  <div class="modalBox">
    <button class="modalX" id="modalClose" type="button" data-i18n-title="close" title="Kapat">×</button>
    <div class="small" data-i18n="gameOver">Oyun Bitti</div>
    <h2 id="modalWinner" data-i18n="draw">Berabere</h2>
    <p id="modalReason"></p>
    <div id="modalElo" class="eloDelta"></div>
    <div class="accrow">
      <div class="acc"><span data-i18n="whiteAcc">Beyaz Doğruluk</span><b id="modalAccW">—</b></div>
      <div class="acc"><span data-i18n="blackAcc">Siyah Doğruluk</span><b id="modalAccB">—</b></div>
    </div>
    <div class="row modalActions">
      <button id="modalAnalyze" class="primary" data-i18n="analyze">Analiz Et</button>
      <button id="modalRematch" data-i18n="rematch">Rövanş</button>
      <button id="modalMenu" data-i18n="mainMenu">Ana Menü</button>
    </div>
  </div>
</div>
<div class="ghost" id="ghost" style="display:none"></div>
<script>
var FILES = "abcdefgh";
var START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
var boardState = {fen:START, pieces:{}, legal:[], turn:"white", game_over:false, status:"", check_square:null, reason:""};
var moveHistory = [];
var startFen = START;
var flipped = false;
var userSide = "white";
var selectedSq = null;
var lastPlayed = null;
var catList = [];
var summaryOrder = [];
var priority = ["auto"];
var busy = false;
var suggestion = null;
var openings = [];
var currentOpening = "start";
var boardTheme = "walnut";
var pieceTheme = "classic";
var drag = null;
var pendingPromo = null;

var BOARD_THEMES = [
  {id:"walnut", tr:"Ceviz Ahşap", light:"#c9a272", dark:"#7c4d2b"},
  {id:"green", tr:"Klasik Yeşil", light:"#eeeed2", dark:"#769656"},
  {id:"brown", tr:"Klasik Kahve", light:"#f0d9b5", dark:"#b58863"},
  {id:"icy", tr:"Buz Mavisi", light:"#eaf0f5", dark:"#7196b5"},
  {id:"tournament", tr:"Turnuva", light:"#eae9d2", dark:"#4b7399"},
  {id:"slate", tr:"Koyu Gri", light:"#cbd2d9", dark:"#616e7c"},
  {id:"glass", tr:"Cam", light:"#d8e0e8", dark:"#586b7d"},
  {id:"purple", tr:"Mor", light:"#efefef", dark:"#8877b7"},
  {id:"oak", tr:"Meşe Ahşap", light:"#e2c48a", dark:"#a8743e"},
  {id:"mahogany", tr:"Maun", light:"#d7a07a", dark:"#7a3428"},
  {id:"marble", tr:"Mermer", light:"#f4f1ea", dark:"#8d8a84"},
  {id:"emerald", tr:"Zümrüt", light:"#e7f2df", dark:"#2f8f62"},
  {id:"ocean", tr:"Okyanus", light:"#d7eef5", dark:"#1f6f8b"},
  {id:"midnight", tr:"Gece Yarısı", light:"#3d4663", dark:"#1b2033"},
  {id:"sand", tr:"Çöl Kumu", light:"#f3e2b8", dark:"#c2a15a"},
  {id:"coral", tr:"Mercan", light:"#ffe1d6", dark:"#e07a6a"},
  {id:"rosewood", tr:"Gül Ağacı", light:"#e7c2b0", dark:"#8a3e45"},
  {id:"neon", tr:"Siber Koyu", light:"#1d2433", dark:"#0c1018"},
  {id:"newspaper", tr:"Gazete", light:"#f2f2f2", dark:"#4a4a4a"},
  {id:"bubblegum", tr:"Pastel Pembe", light:"#f8d7ea", dark:"#b9a0e0"}
];
var PIECE_THEMES = [
  {id:"classic", tr:"Klasik Chess.com"},
  {id:"neo", tr:"Neo"},
  {id:"wood", tr:"Oyma Ahşap"},
  {id:"minimal", tr:"Minimal"},
  {id:"tournament", tr:"Turnuva Staunton"},
  {id:"glass", tr:"Cam"},
  {id:"marble", tr:"Mermer"},
  {id:"gold", tr:"Altın & Obsidyen"},
  {id:"emerald", tr:"Zümrüt & Fildişi"},
  {id:"royal", tr:"Kraliyet Mavisi"},
  {id:"crimson", tr:"Kızıl & Kemik"},
  {id:"cyber", tr:"Siber Neon"},
  {id:"pixel", tr:"Retro Piksel"},
  {id:"sketch", tr:"Karakalem"},
  {id:"flat", tr:"Düz Yüksek Kontrast"},
  {id:"bronze", tr:"Bronz & Gümüş"},
  {id:"forest", tr:"Orman"},
  {id:"shadow", tr:"Gölge & Altın"},
  {id:"pastel", tr:"Pastel"},
  {id:"outline", tr:"İnce Çizgi"}
];
var reviewMode = false;
var manualEnd = null;
var timeControl = {enabled:false, baseMin:0, incSec:0, mode:"unlimited", label:"Süresiz"};
var clocks = {white:0, black:0};
var clockRunning = false;
var clockStarted = false;
var clockTimer = null;
var clockLast = 0;
var warned20 = {white:false, black:false};
var warned10 = {white:false, black:false};
var gameRecordId = null;
var resultRecorded = false;
var lastEloBadge = "";
var statsFilter = "all";
var chartMode = "blitz";
var playerRatings = {bullet:1200, blitz:1200, classical:1200};
var modalDismissed = false;
var reviewPly = 0;
var reviewSource = null;
var liveSnapshot = null;
var soundOn = true;
var audioCtx = null;
var arrowBest = null;
var evalSeries = [];
var CAT_FALLBACK = {
  brilliant:{id:"brilliant",tr:"Harika",color:"#26c2a3"},
  great:{id:"great",tr:"Çok iyi",color:"#749bbf"},
  complex:{id:"complex",tr:"Karmaşık",color:"#7a66f4"},
  book:{id:"book",tr:"Kitap",color:"#d5a47d"},
  best:{id:"best",tr:"En iyi",color:"#81b64c"},
  excellent:{id:"excellent",tr:"Mükemmel",color:"#81b64c"},
  good:{id:"good",tr:"İyi",color:"#95b776"},
  inaccuracy:{id:"inaccuracy",tr:"Yanlışlık",color:"#f7c631"},
  mistake:{id:"mistake",tr:"Hata",color:"#ffa459"},
  miss:{id:"miss",tr:"Kaçırılan hamle",color:"#ff7769"},
  blunder:{id:"blunder",tr:"Büyük Hata",color:"#fa412d"},
  auto:{id:"auto",tr:"Doğal (ELO'ya göre)",color:"#8b93a7"}
};



var LANGS = [
  {code:"tr", name:"Türkçe"},
  {code:"en", name:"English"},
  {code:"ru", name:"Русский"},
  {code:"es", name:"Español"},
  {code:"de", name:"Deutsch"},
  {code:"fr", name:"Français"},
  {code:"az", name:"Azərbaycanca"},
  {code:"nl", name:"Nederlands"}
];
var uiLang = "tr";
var I18N = {"tr": {"soundOn": "Ses Açık", "soundOff": "Ses Kapalı", "lang": "Dil", "tagline": "1–3600 ELO · Chess.com hamle sınıflandırması · WTS STUDIOS", "engineLoading": "Motor yükleniyor…", "engineMissing": "Stockfish bulunamadı", "enginePrefix": "Motor", "tabPlay": "Oyun", "tabAnalysis": "Analiz", "tabThemes": "Temalar", "tabSaved": "Kayıtlı Oyunlar", "tabStats": "İstatistikler", "you": "Sen", "opponent": "Rakip", "newGame": "Yeni Oyun", "restart": "Yeniden Başlat", "saveGame": "Oyunu Kaydet", "resign": "Terk Et", "offerDraw": "Beraberlik Teklif Et", "undo": "Geri Al", "flip": "Tahtayı Çevir", "white": "Beyaz", "black": "Siyah", "playEngine": "Motoru Oynat", "loadFen": "FEN Yükle", "copyFen": "FEN Kopyala", "copyPgn": "PGN Kopyala", "timedMode": "Süreli Mod", "customTime": "Özel Süre", "minutes": "Dakika", "increment": "Ekleme (sn)", "apply": "Uygula", "unlimited": "Süresiz", "bullet": "Bullet", "blitz": "Blitz", "classical": "Klasik", "unrated": "Derecesiz", "openingPicker": "Açılış Seçici", "searchOpenings": "Açılış ara: İtalyan, Sicilya, ECO…", "game": "Oyun", "moveList": "Hamle Listesi", "classification": "Sınıflandırma", "whiteAcc": "Beyaz Doğruluk", "blackAcc": "Siyah Doğruluk", "movePriority": "Hamle Önceliği", "priorityHint": "Tıkla: listeye ekle/çıkar. Çift tıkla: sadece o türü seç.", "analyzeSuggest": "Motoru Analiz Et / Öner", "naturalAuto": "Doğal (Auto)", "candidates": "Aday Hamleler", "noAnalysis": "Henüz analiz yok.", "boardTheme": "Tahta Teması", "pieceTheme": "Taş Teması", "eloHistory": "ELO Geçmişi", "results": "Sonuçlar", "moveTypes": "Hamle Türleri", "resetStats": "İstatistikleri Sıfırla", "resetConfirm": "İstatistikler sıfırlansın mı?", "savedGames": "Kayıtlı Oyunlar", "noSaved": "Henüz kayıt yok.", "gameOver": "Oyun Bitti", "draw": "Berabere", "analyze": "Analiz Et", "rematch": "Rövanş", "mainMenu": "Ana Menü", "backToGame": "Oyuna Dön", "close": "Kapat", "queen": "Vezir", "rook": "Kale", "bishop": "Fil", "knight": "At", "peak": "En Yüksek", "gamesWord": "oyun", "total": "Toplam", "winPct": "Galibiyet", "drawPct": "Beraberlik", "lossPct": "Mağlubiyet", "avgAcc": "Ort. doğruluk", "streak": "Seri", "bestStreak": "En iyi seri", "all": "Tümü", "noRated": "Henüz dereceli oyun yok.", "noMoves": "Henüz hamle yok.", "review": "İnceleme", "movesWord": "hamle", "accuracy": "Doğruluk", "inspect": "İncele / Analiz Et", "downloadPgn": "PGN İndir", "del": "Sil", "savedOk": "Oyun kaydedildi.", "copied": "Kopyalandı.", "thinking": "CustomFish düşünüyor…", "analyzing": "Analiz ediliyor…", "analyzingGame": "Oyun analiz ediliyor…", "suggestion": "Öneri", "turnWhite": "Sıra: Beyaz", "turnBlack": "Sıra: Siyah", "resultWord": "Sonuç", "check": "Şah!", "whiteWins": "Beyaz Kazandı", "blackWins": "Siyah Kazandı", "checkmate": "Şah Mat", "stalemate": "Pat", "repetition": "Üç Kez Konum Tekrarı", "fifty": "50 Hamle Kuralı", "insufficient": "Yetersiz Materyal", "resignReason": "Terk", "agreedDraw": "Anlaşmalı Beraberlik", "timeout": "Süre Bitti", "timeoutInsufficient": "Süre Bitti (Yetersiz Materyal)", "drawDeclined": "CustomFish beraberlik teklifini reddetti — oyun devam ediyor.", "drawAccepted": "CustomFish beraberlik teklifini kabul etti.", "invalidFen": "Geçersiz FEN", "up": "Yukarı", "down": "Aşağı", "remove": "Kaldır", "toStart": "Başa", "prev": "Önceki", "next": "Sonraki", "toEnd": "Sona", "book": "Kitap", "noAnalyzeMoves": "Analiz edilecek hamle yok.", "analysisDone": "Analiz tamam.", "savedGame": "Kayıtlı oyun", "standardStart": "Standart Başlangıç", "move": "Hamle", "kind": "Tür", "value": "Değer", "loss": "Kayıp", "auto": "Doğal (ELO'ya göre)", "cat_brilliant": "Harika", "cat_great": "Çok iyi", "cat_complex": "Karmaşık", "cat_book": "Kitap", "cat_best": "En iyi", "cat_excellent": "Mükemmel", "cat_good": "İyi", "cat_inaccuracy": "Yanlışlık", "cat_mistake": "Hata", "cat_miss": "Kaçırılan hamle", "cat_blunder": "Büyük Hata"}, "en": {"soundOn": "Sound On", "soundOff": "Sound Off", "lang": "Language", "tagline": "1–3600 ELO · Chess.com-style move classification · WTS STUDIOS", "engineLoading": "Loading engine…", "engineMissing": "Stockfish not found", "enginePrefix": "Engine", "tabPlay": "Play", "tabAnalysis": "Analysis", "tabThemes": "Themes", "tabSaved": "Saved Games", "tabStats": "Statistics", "you": "You", "opponent": "Opponent", "newGame": "New Game", "restart": "Restart", "saveGame": "Save Game", "resign": "Resign", "offerDraw": "Offer Draw", "undo": "Undo", "flip": "Flip Board", "white": "White", "black": "Black", "playEngine": "Play Engine", "loadFen": "Load FEN", "copyFen": "Copy FEN", "copyPgn": "Copy PGN", "timedMode": "Time Control", "customTime": "Custom Time", "minutes": "Minutes", "increment": "Increment (sec)", "apply": "Apply", "unlimited": "Unlimited", "bullet": "Bullet", "blitz": "Blitz", "classical": "Classical", "unrated": "Unrated", "openingPicker": "Opening Selector", "searchOpenings": "Search openings: Italian, Sicilian, ECO…", "game": "Game", "moveList": "Move List", "classification": "Classification", "whiteAcc": "White Accuracy", "blackAcc": "Black Accuracy", "movePriority": "Move Priority", "priorityHint": "Click: add or remove. Double-click: select only that type.", "analyzeSuggest": "Analyze / Suggest", "naturalAuto": "Natural (Auto)", "candidates": "Candidate Moves", "noAnalysis": "No analysis yet.", "boardTheme": "Board Theme", "pieceTheme": "Piece Theme", "eloHistory": "ELO History", "results": "Results", "moveTypes": "Move Types", "resetStats": "Reset Statistics", "resetConfirm": "Reset statistics?", "savedGames": "Saved Games", "noSaved": "No saved games yet.", "gameOver": "Game Over", "draw": "Draw", "analyze": "Analyze", "rematch": "Rematch", "mainMenu": "Main Menu", "backToGame": "Back to Game", "close": "Close", "queen": "Queen", "rook": "Rook", "bishop": "Bishop", "knight": "Knight", "peak": "Peak", "gamesWord": "games", "total": "Total", "winPct": "Wins", "drawPct": "Draws", "lossPct": "Losses", "avgAcc": "Avg. accuracy", "streak": "Streak", "bestStreak": "Best streak", "all": "All", "noRated": "No rated games yet.", "noMoves": "No moves yet.", "review": "Review", "movesWord": "moves", "accuracy": "Accuracy", "inspect": "Review / Analyze", "downloadPgn": "Download PGN", "del": "Delete", "savedOk": "Game saved.", "copied": "Copied.", "thinking": "CustomFish is thinking…", "analyzing": "Analyzing…", "analyzingGame": "Analyzing game…", "suggestion": "Suggestion", "turnWhite": "Turn: White", "turnBlack": "Turn: Black", "resultWord": "Result", "check": "Check!", "whiteWins": "White Wins", "blackWins": "Black Wins", "checkmate": "Checkmate", "stalemate": "Stalemate", "repetition": "Threefold Repetition", "fifty": "50-Move Rule", "insufficient": "Insufficient Material", "resignReason": "Resignation", "agreedDraw": "Agreed Draw", "timeout": "Timeout", "timeoutInsufficient": "Timeout — Insufficient Material", "drawDeclined": "CustomFish declined the draw offer — the game continues.", "drawAccepted": "CustomFish accepted the draw offer.", "invalidFen": "Invalid FEN", "up": "Up", "down": "Down", "remove": "Remove", "toStart": "Start", "prev": "Previous", "next": "Next", "toEnd": "End", "book": "Book", "noAnalyzeMoves": "No moves to analyze.", "analysisDone": "Analysis complete.", "savedGame": "Saved game", "standardStart": "Standard Start", "move": "Move", "kind": "Type", "value": "Eval", "loss": "Loss", "auto": "Natural (by ELO)", "cat_brilliant": "Brilliant", "cat_great": "Great", "cat_complex": "Complex", "cat_book": "Book", "cat_best": "Best", "cat_excellent": "Excellent", "cat_good": "Good", "cat_inaccuracy": "Inaccuracy", "cat_mistake": "Mistake", "cat_miss": "Miss", "cat_blunder": "Blunder"}, "ru": {"soundOn": "Звук вкл.", "soundOff": "Звук выкл.", "lang": "Язык", "tagline": "1–3600 ELO · классификация ходов в стиле Chess.com · WTS STUDIOS", "engineLoading": "Загрузка движка…", "engineMissing": "Stockfish не найден", "enginePrefix": "Движок", "tabPlay": "Игра", "tabAnalysis": "Анализ", "tabThemes": "Темы", "tabSaved": "Сохранённые партии", "tabStats": "Статистика", "you": "Вы", "opponent": "Соперник", "newGame": "Новая партия", "restart": "Начать заново", "saveGame": "Сохранить партию", "resign": "Сдаться", "offerDraw": "Предложить ничью", "undo": "Отменить", "flip": "Перевернуть доску", "white": "Белые", "black": "Чёрные", "playEngine": "Ход движка", "loadFen": "Загрузить FEN", "copyFen": "Копировать FEN", "copyPgn": "Копировать PGN", "timedMode": "Контроль времени", "customTime": "Своё время", "minutes": "Минуты", "increment": "Добавка (сек)", "apply": "Применить", "unlimited": "Без времени", "bullet": "Пуля", "blitz": "Блиц", "classical": "Классика", "unrated": "Без рейтинга", "openingPicker": "Выбор дебюта", "searchOpenings": "Поиск дебюта: итальянская, сицилианская, ECO…", "game": "Партия", "moveList": "Список ходов", "classification": "Классификация", "whiteAcc": "Точность белых", "blackAcc": "Точность чёрных", "movePriority": "Приоритет ходов", "priorityHint": "Клик: добавить или убрать. Двойной клик: выбрать только этот тип.", "analyzeSuggest": "Анализ / подсказка", "naturalAuto": "Естественный (авто)", "candidates": "Ходы-кандидаты", "noAnalysis": "Анализа пока нет.", "boardTheme": "Тема доски", "pieceTheme": "Тема фигур", "eloHistory": "История ELO", "results": "Результаты", "moveTypes": "Типы ходов", "resetStats": "Сбросить статистику", "resetConfirm": "Сбросить статистику?", "savedGames": "Сохранённые партии", "noSaved": "Сохранённых партий пока нет.", "gameOver": "Партия окончена", "draw": "Ничья", "analyze": "Анализ", "rematch": "Реванш", "mainMenu": "Главное меню", "backToGame": "Вернуться к партии", "close": "Закрыть", "queen": "Ферзь", "rook": "Ладья", "bishop": "Слон", "knight": "Конь", "peak": "Максимум", "gamesWord": "партий", "total": "Всего", "winPct": "Победы", "drawPct": "Ничьи", "lossPct": "Поражения", "avgAcc": "Ср. точность", "streak": "Серия", "bestStreak": "Лучшая серия", "all": "Все", "noRated": "Рейтинговых партий пока нет.", "noMoves": "Ходов пока нет.", "review": "Просмотр", "movesWord": "ходов", "accuracy": "Точность", "inspect": "Просмотр / анализ", "downloadPgn": "Скачать PGN", "del": "Удалить", "savedOk": "Партия сохранена.", "copied": "Скопировано.", "thinking": "CustomFish думает…", "analyzing": "Анализ…", "analyzingGame": "Анализ партии…", "suggestion": "Подсказка", "turnWhite": "Ход: белые", "turnBlack": "Ход: чёрные", "resultWord": "Результат", "check": "Шах!", "whiteWins": "Белые победили", "blackWins": "Чёрные победили", "checkmate": "Мат", "stalemate": "Пат", "repetition": "Троекратное повторение", "fifty": "Правило 50 ходов", "insufficient": "Недостаточно материала", "resignReason": "Сдача", "agreedDraw": "Ничья по соглашению", "timeout": "Время вышло", "timeoutInsufficient": "Время вышло — недостаточно материала", "drawDeclined": "CustomFish отклонил предложение ничьей — партия продолжается.", "drawAccepted": "CustomFish принял предложение ничьей.", "invalidFen": "Неверный FEN", "up": "Вверх", "down": "Вниз", "remove": "Убрать", "toStart": "В начало", "prev": "Назад", "next": "Вперёд", "toEnd": "В конец", "book": "Книга", "noAnalyzeMoves": "Нет ходов для анализа.", "analysisDone": "Анализ завершён.", "savedGame": "Сохранённая партия", "standardStart": "Начальная позиция", "move": "Ход", "kind": "Тип", "value": "Оценка", "loss": "Потеря", "auto": "Естественный (по ELO)", "cat_brilliant": "Блестящий", "cat_great": "Отличный", "cat_complex": "Сложный", "cat_book": "Книга", "cat_best": "Лучший", "cat_excellent": "Превосходный", "cat_good": "Хороший", "cat_inaccuracy": "Неточность", "cat_mistake": "Ошибка", "cat_miss": "Упущенная победа", "cat_blunder": "Зевок"}, "es": {"soundOn": "Sonido activado", "soundOff": "Sonido desactivado", "lang": "Idioma", "tagline": "1–3600 ELO · clasificación de jugadas al estilo Chess.com · WTS STUDIOS", "engineLoading": "Cargando motor…", "engineMissing": "No se encontró Stockfish", "enginePrefix": "Motor", "tabPlay": "Jugar", "tabAnalysis": "Análisis", "tabThemes": "Temas", "tabSaved": "Partidas guardadas", "tabStats": "Estadísticas", "you": "Tú", "opponent": "Rival", "newGame": "Nueva partida", "restart": "Reiniciar", "saveGame": "Guardar partida", "resign": "Rendirse", "offerDraw": "Ofrecer tablas", "undo": "Deshacer", "flip": "Girar tablero", "white": "Blancas", "black": "Negras", "playEngine": "Mover motor", "loadFen": "Cargar FEN", "copyFen": "Copiar FEN", "copyPgn": "Copiar PGN", "timedMode": "Control de tiempo", "customTime": "Tiempo personalizado", "minutes": "Minutos", "increment": "Incremento (s)", "apply": "Aplicar", "unlimited": "Sin tiempo", "bullet": "Bullet", "blitz": "Blitz", "classical": "Clásicas", "unrated": "Sin clasificar", "openingPicker": "Selector de aperturas", "searchOpenings": "Buscar apertura: Italiana, Siciliana, ECO…", "game": "Partida", "moveList": "Lista de jugadas", "classification": "Clasificación", "whiteAcc": "Precisión blancas", "blackAcc": "Precisión negras", "movePriority": "Prioridad de jugadas", "priorityHint": "Clic: añadir o quitar. Doble clic: elegir solo ese tipo.", "analyzeSuggest": "Analizar / sugerir", "naturalAuto": "Natural (Auto)", "candidates": "Jugadas candidatas", "noAnalysis": "Aún no hay análisis.", "boardTheme": "Tema del tablero", "pieceTheme": "Tema de piezas", "eloHistory": "Historial de ELO", "results": "Resultados", "moveTypes": "Tipos de jugada", "resetStats": "Restablecer estadísticas", "resetConfirm": "¿Restablecer las estadísticas?", "savedGames": "Partidas guardadas", "noSaved": "Aún no hay partidas guardadas.", "gameOver": "Fin de la partida", "draw": "Tablas", "analyze": "Analizar", "rematch": "Revancha", "mainMenu": "Menú principal", "backToGame": "Volver a la partida", "close": "Cerrar", "queen": "Dama", "rook": "Torre", "bishop": "Alfil", "knight": "Caballo", "peak": "Máximo", "gamesWord": "partidas", "total": "Total", "winPct": "Victorias", "drawPct": "Tablas", "lossPct": "Derrotas", "avgAcc": "Precisión media", "streak": "Racha", "bestStreak": "Mejor racha", "all": "Todas", "noRated": "Aún no hay partidas clasificadas.", "noMoves": "Aún no hay jugadas.", "review": "Revisión", "movesWord": "jugadas", "accuracy": "Precisión", "inspect": "Revisar / analizar", "downloadPgn": "Descargar PGN", "del": "Eliminar", "savedOk": "Partida guardada.", "copied": "Copiado.", "thinking": "CustomFish está pensando…", "analyzing": "Analizando…", "analyzingGame": "Analizando la partida…", "suggestion": "Sugerencia", "turnWhite": "Turno: blancas", "turnBlack": "Turno: negras", "resultWord": "Resultado", "check": "¡Jaque!", "whiteWins": "Ganan las blancas", "blackWins": "Ganan las negras", "checkmate": "Jaque mate", "stalemate": "Ahogado", "repetition": "Triple repetición", "fifty": "Regla de 50 movimientos", "insufficient": "Material insuficiente", "resignReason": "Abandono", "agreedDraw": "Tablas acordadas", "timeout": "Tiempo agotado", "timeoutInsufficient": "Tiempo agotado — material insuficiente", "drawDeclined": "CustomFish rechazó las tablas — la partida continúa.", "drawAccepted": "CustomFish aceptó las tablas.", "invalidFen": "FEN no válido", "up": "Subir", "down": "Bajar", "remove": "Quitar", "toStart": "Inicio", "prev": "Anterior", "next": "Siguiente", "toEnd": "Final", "book": "Libro", "noAnalyzeMoves": "No hay jugadas para analizar.", "analysisDone": "Análisis terminado.", "savedGame": "Partida guardada", "standardStart": "Posición inicial", "move": "Jugada", "kind": "Tipo", "value": "Evaluación", "loss": "Pérdida", "auto": "Natural (según ELO)", "cat_brilliant": "Brillante", "cat_great": "Genial", "cat_complex": "Compleja", "cat_book": "Libro", "cat_best": "Mejor", "cat_excellent": "Excelente", "cat_good": "Buena", "cat_inaccuracy": "Imprecisión", "cat_mistake": "Error", "cat_miss": "Oportunidad perdida", "cat_blunder": "Error grave"}, "de": {"soundOn": "Ton an", "soundOff": "Ton aus", "lang": "Sprache", "tagline": "1–3600 ELO · Zugklassifizierung im Chess.com-Stil · WTS STUDIOS", "engineLoading": "Engine wird geladen…", "engineMissing": "Stockfish nicht gefunden", "enginePrefix": "Engine", "tabPlay": "Spiel", "tabAnalysis": "Analyse", "tabThemes": "Themen", "tabSaved": "Gespeicherte Partien", "tabStats": "Statistik", "you": "Du", "opponent": "Gegner", "newGame": "Neue Partie", "restart": "Neu starten", "saveGame": "Partie speichern", "resign": "Aufgeben", "offerDraw": "Remis anbieten", "undo": "Zurücknehmen", "flip": "Brett drehen", "white": "Weiß", "black": "Schwarz", "playEngine": "Engine ziehen lassen", "loadFen": "FEN laden", "copyFen": "FEN kopieren", "copyPgn": "PGN kopieren", "timedMode": "Bedenkzeit", "customTime": "Eigene Zeit", "minutes": "Minuten", "increment": "Inkrement (Sek.)", "apply": "Übernehmen", "unlimited": "Ohne Zeit", "bullet": "Bullet", "blitz": "Blitz", "classical": "Klassisch", "unrated": "Ungewertet", "openingPicker": "Eröffnungswahl", "searchOpenings": "Eröffnung suchen: Italienisch, Sizilianisch, ECO…", "game": "Partie", "moveList": "Zugliste", "classification": "Klassifizierung", "whiteAcc": "Genauigkeit Weiß", "blackAcc": "Genauigkeit Schwarz", "movePriority": "Zugpriorität", "priorityHint": "Klick: hinzufügen oder entfernen. Doppelklick: nur diesen Typ wählen.", "analyzeSuggest": "Analysieren / Vorschlag", "naturalAuto": "Natürlich (Auto)", "candidates": "Kandidatenzüge", "noAnalysis": "Noch keine Analyse.", "boardTheme": "Brettdesign", "pieceTheme": "Figurendesign", "eloHistory": "ELO-Verlauf", "results": "Ergebnisse", "moveTypes": "Zugarten", "resetStats": "Statistik zurücksetzen", "resetConfirm": "Statistik zurücksetzen?", "savedGames": "Gespeicherte Partien", "noSaved": "Noch keine gespeicherten Partien.", "gameOver": "Partie beendet", "draw": "Remis", "analyze": "Analysieren", "rematch": "Revanche", "mainMenu": "Hauptmenü", "backToGame": "Zurück zur Partie", "close": "Schließen", "queen": "Dame", "rook": "Turm", "bishop": "Läufer", "knight": "Springer", "peak": "Höchstwert", "gamesWord": "Partien", "total": "Gesamt", "winPct": "Siege", "drawPct": "Remis", "lossPct": "Niederlagen", "avgAcc": "Ø Genauigkeit", "streak": "Serie", "bestStreak": "Beste Serie", "all": "Alle", "noRated": "Noch keine gewerteten Partien.", "noMoves": "Noch keine Züge.", "review": "Ansicht", "movesWord": "Züge", "accuracy": "Genauigkeit", "inspect": "Ansehen / Analysieren", "downloadPgn": "PGN herunterladen", "del": "Löschen", "savedOk": "Partie gespeichert.", "copied": "Kopiert.", "thinking": "CustomFish denkt nach…", "analyzing": "Analyse läuft…", "analyzingGame": "Partie wird analysiert…", "suggestion": "Vorschlag", "turnWhite": "Am Zug: Weiß", "turnBlack": "Am Zug: Schwarz", "resultWord": "Ergebnis", "check": "Schach!", "whiteWins": "Weiß gewinnt", "blackWins": "Schwarz gewinnt", "checkmate": "Schachmatt", "stalemate": "Patt", "repetition": "Dreifache Stellungswiederholung", "fifty": "50-Züge-Regel", "insufficient": "Ungenügendes Material", "resignReason": "Aufgabe", "agreedDraw": "Remis durch Vereinbarung", "timeout": "Zeitüberschreitung", "timeoutInsufficient": "Zeitüberschreitung — ungenügendes Material", "drawDeclined": "CustomFish hat das Remisangebot abgelehnt — die Partie geht weiter.", "drawAccepted": "CustomFish hat das Remisangebot angenommen.", "invalidFen": "Ungültiges FEN", "up": "Hoch", "down": "Runter", "remove": "Entfernen", "toStart": "Anfang", "prev": "Zurück", "next": "Weiter", "toEnd": "Ende", "book": "Buch", "noAnalyzeMoves": "Keine Züge zum Analysieren.", "analysisDone": "Analyse abgeschlossen.", "savedGame": "Gespeicherte Partie", "standardStart": "Grundstellung", "move": "Zug", "kind": "Art", "value": "Bewertung", "loss": "Verlust", "auto": "Natürlich (nach ELO)", "cat_brilliant": "Brillant", "cat_great": "Großartig", "cat_complex": "Komplex", "cat_book": "Buch", "cat_best": "Bester", "cat_excellent": "Ausgezeichnet", "cat_good": "Gut", "cat_inaccuracy": "Ungenauigkeit", "cat_mistake": "Fehler", "cat_miss": "Verpasst", "cat_blunder": "Grober Fehler"}, "fr": {"soundOn": "Son activé", "soundOff": "Son coupé", "lang": "Langue", "tagline": "1–3600 ELO · classification des coups façon Chess.com · WTS STUDIOS", "engineLoading": "Chargement du moteur…", "engineMissing": "Stockfish introuvable", "enginePrefix": "Moteur", "tabPlay": "Jouer", "tabAnalysis": "Analyse", "tabThemes": "Thèmes", "tabSaved": "Parties enregistrées", "tabStats": "Statistiques", "you": "Vous", "opponent": "Adversaire", "newGame": "Nouvelle partie", "restart": "Recommencer", "saveGame": "Enregistrer la partie", "resign": "Abandonner", "offerDraw": "Proposer nulle", "undo": "Annuler", "flip": "Retourner l'échiquier", "white": "Blancs", "black": "Noirs", "playEngine": "Faire jouer le moteur", "loadFen": "Charger FEN", "copyFen": "Copier FEN", "copyPgn": "Copier PGN", "timedMode": "Cadence", "customTime": "Cadence perso", "minutes": "Minutes", "increment": "Incrément (s)", "apply": "Appliquer", "unlimited": "Sans limite", "bullet": "Bullet", "blitz": "Blitz", "classical": "Classique", "unrated": "Non classé", "openingPicker": "Choix d'ouverture", "searchOpenings": "Chercher une ouverture : Italienne, Sicilienne, ECO…", "game": "Partie", "moveList": "Liste des coups", "classification": "Classification", "whiteAcc": "Précision blancs", "blackAcc": "Précision noirs", "movePriority": "Priorité des coups", "priorityHint": "Clic : ajouter ou retirer. Double-clic : ne garder que ce type.", "analyzeSuggest": "Analyser / suggérer", "naturalAuto": "Naturel (Auto)", "candidates": "Coups candidats", "noAnalysis": "Pas encore d'analyse.", "boardTheme": "Thème de l'échiquier", "pieceTheme": "Thème des pièces", "eloHistory": "Historique ELO", "results": "Résultats", "moveTypes": "Types de coups", "resetStats": "Réinitialiser les statistiques", "resetConfirm": "Réinitialiser les statistiques ?", "savedGames": "Parties enregistrées", "noSaved": "Aucune partie enregistrée.", "gameOver": "Partie terminée", "draw": "Nulle", "analyze": "Analyser", "rematch": "Revanche", "mainMenu": "Menu principal", "backToGame": "Retour à la partie", "close": "Fermer", "queen": "Dame", "rook": "Tour", "bishop": "Fou", "knight": "Cavalier", "peak": "Record", "gamesWord": "parties", "total": "Total", "winPct": "Victoires", "drawPct": "Nulles", "lossPct": "Défaites", "avgAcc": "Précision moy.", "streak": "Série", "bestStreak": "Meilleure série", "all": "Toutes", "noRated": "Pas encore de parties classées.", "noMoves": "Pas encore de coups.", "review": "Revue", "movesWord": "coups", "accuracy": "Précision", "inspect": "Revoir / analyser", "downloadPgn": "Télécharger PGN", "del": "Supprimer", "savedOk": "Partie enregistrée.", "copied": "Copié.", "thinking": "CustomFish réfléchit…", "analyzing": "Analyse en cours…", "analyzingGame": "Analyse de la partie…", "suggestion": "Suggestion", "turnWhite": "Trait : blancs", "turnBlack": "Trait : noirs", "resultWord": "Résultat", "check": "Échec !", "whiteWins": "Les blancs gagnent", "blackWins": "Les noirs gagnent", "checkmate": "Échec et mat", "stalemate": "Pat", "repetition": "Triple répétition", "fifty": "Règle des 50 coups", "insufficient": "Matériel insuffisant", "resignReason": "Abandon", "agreedDraw": "Nulle par accord", "timeout": "Temps écoulé", "timeoutInsufficient": "Temps écoulé — matériel insuffisant", "drawDeclined": "CustomFish a refusé la nulle — la partie continue.", "drawAccepted": "CustomFish a accepté la nulle.", "invalidFen": "FEN invalide", "up": "Monter", "down": "Descendre", "remove": "Retirer", "toStart": "Début", "prev": "Précédent", "next": "Suivant", "toEnd": "Fin", "book": "Livre", "noAnalyzeMoves": "Aucun coup à analyser.", "analysisDone": "Analyse terminée.", "savedGame": "Partie enregistrée", "standardStart": "Position initiale", "move": "Coup", "kind": "Type", "value": "Évaluation", "loss": "Perte", "auto": "Naturel (selon l'ELO)", "cat_brilliant": "Brillant", "cat_great": "Excellent coup", "cat_complex": "Complexe", "cat_book": "Livre", "cat_best": "Meilleur", "cat_excellent": "Excellent", "cat_good": "Bon", "cat_inaccuracy": "Imprécision", "cat_mistake": "Erreur", "cat_miss": "Occasion manquée", "cat_blunder": "Gaffe"}, "az": {"soundOn": "Səs açıq", "soundOff": "Səs bağlı", "lang": "Dil", "tagline": "1–3600 ELO · Chess.com üslubunda gediş təsnifatı · WTS STUDIOS", "engineLoading": "Mühərrik yüklənir…", "engineMissing": "Stockfish tapılmadı", "enginePrefix": "Mühərrik", "tabPlay": "Oyun", "tabAnalysis": "Analiz", "tabThemes": "Temalar", "tabSaved": "Saxlanmış oyunlar", "tabStats": "Statistika", "you": "Sən", "opponent": "Rəqib", "newGame": "Yeni oyun", "restart": "Yenidən başlat", "saveGame": "Oyunu saxla", "resign": "Təslim ol", "offerDraw": "Heç-heçə təklif et", "undo": "Geri al", "flip": "Lövhəni çevir", "white": "Ağ", "black": "Qara", "playEngine": "Mühərriki oynat", "loadFen": "FEN yüklə", "copyFen": "FEN kopyala", "copyPgn": "PGN kopyala", "timedMode": "Vaxt rejimi", "customTime": "Xüsusi vaxt", "minutes": "Dəqiqə", "increment": "Əlavə (san)", "apply": "Tətbiq et", "unlimited": "Vaxtsız", "bullet": "Bullet", "blitz": "Blits", "classical": "Klassik", "unrated": "Reytinqsiz", "openingPicker": "Debüt seçimi", "searchOpenings": "Debüt axtar: İtalyan, Siciliya, ECO…", "game": "Oyun", "moveList": "Gediş siyahısı", "classification": "Təsnifat", "whiteAcc": "Ağ dəqiqlik", "blackAcc": "Qara dəqiqlik", "movePriority": "Gediş prioriteti", "priorityHint": "Klik: siyahıya əlavə et/çıxar. İkiqat klik: yalnız bu növü seç.", "analyzeSuggest": "Analiz et / təklif et", "naturalAuto": "Təbii (Auto)", "candidates": "Namizəd gedişlər", "noAnalysis": "Hələ analiz yoxdur.", "boardTheme": "Lövhə teması", "pieceTheme": "Fiqur teması", "eloHistory": "ELO tarixçəsi", "results": "Nəticələr", "moveTypes": "Gediş növləri", "resetStats": "Statistikanı sıfırla", "resetConfirm": "Statistika sıfırlansın?", "savedGames": "Saxlanmış oyunlar", "noSaved": "Hələ saxlanmış oyun yoxdur.", "gameOver": "Oyun bitdi", "draw": "Heç-heçə", "analyze": "Analiz et", "rematch": "Revanş", "mainMenu": "Əsas menyu", "backToGame": "Oyuna qayıt", "close": "Bağla", "queen": "Vəzir", "rook": "Top", "bishop": "Fil", "knight": "At", "peak": "Ən yüksək", "gamesWord": "oyun", "total": "Cəmi", "winPct": "Qələbə", "drawPct": "Heç-heçə", "lossPct": "Məğlubiyyət", "avgAcc": "Ort. dəqiqlik", "streak": "Seriya", "bestStreak": "Ən yaxşı seriya", "all": "Hamısı", "noRated": "Hələ reytinqli oyun yoxdur.", "noMoves": "Hələ gediş yoxdur.", "review": "Baxış", "movesWord": "gediş", "accuracy": "Dəqiqlik", "inspect": "Bax / analiz et", "downloadPgn": "PGN endir", "del": "Sil", "savedOk": "Oyun saxlanıldı.", "copied": "Kopyalandı.", "thinking": "CustomFish düşünür…", "analyzing": "Analiz edilir…", "analyzingGame": "Oyun analiz edilir…", "suggestion": "Təklif", "turnWhite": "Növbə: Ağ", "turnBlack": "Növbə: Qara", "resultWord": "Nəticə", "check": "Şah!", "whiteWins": "Ağ qalib gəldi", "blackWins": "Qara qalib gəldi", "checkmate": "Mat", "stalemate": "Pat", "repetition": "Üç dəfə təkrar", "fifty": "50 gediş qaydası", "insufficient": "Kifayət qədər material yoxdur", "resignReason": "Təslim", "agreedDraw": "Razılaşdırılmış heç-heçə", "timeout": "Vaxt bitdi", "timeoutInsufficient": "Vaxt bitdi — kifayət qədər material yoxdur", "drawDeclined": "CustomFish heç-heçə təklifini rədd etdi — oyun davam edir.", "drawAccepted": "CustomFish heç-heçə təklifini qəbul etdi.", "invalidFen": "Yanlış FEN", "up": "Yuxarı", "down": "Aşağı", "remove": "Sil", "toStart": "Əvvəl", "prev": "Əvvəlki", "next": "Növbəti", "toEnd": "Son", "book": "Kitab", "noAnalyzeMoves": "Analiz üçün gediş yoxdur.", "analysisDone": "Analiz tamamlandı.", "savedGame": "Saxlanmış oyun", "standardStart": "Standart başlanğıc", "move": "Gediş", "kind": "Növ", "value": "Qiymət", "loss": "İtki", "auto": "Təbii (ELO-ya görə)", "cat_brilliant": "Parlaq", "cat_great": "Əla", "cat_complex": "Mürəkkəb", "cat_book": "Kitab", "cat_best": "Ən yaxşı", "cat_excellent": "Mükəmməl", "cat_good": "Yaxşı", "cat_inaccuracy": "Qeyri-dəqiqlik", "cat_mistake": "Səhv", "cat_miss": "Buraxılmış gediş", "cat_blunder": "Kobud səhv"}, "nl": {"soundOn": "Geluid aan", "soundOff": "Geluid uit", "lang": "Taal", "tagline": "1–3600 ELO · zetclassificatie in Chess.com-stijl · WTS STUDIOS", "engineLoading": "Engine laden…", "engineMissing": "Stockfish niet gevonden", "enginePrefix": "Engine", "tabPlay": "Spelen", "tabAnalysis": "Analyse", "tabThemes": "Thema's", "tabSaved": "Opgeslagen partijen", "tabStats": "Statistieken", "you": "Jij", "opponent": "Tegenstander", "newGame": "Nieuwe partij", "restart": "Opnieuw beginnen", "saveGame": "Partij opslaan", "resign": "Opgeven", "offerDraw": "Remise aanbieden", "undo": "Zet terugnemen", "flip": "Bord draaien", "white": "Wit", "black": "Zwart", "playEngine": "Engine laten zetten", "loadFen": "FEN laden", "copyFen": "FEN kopiëren", "copyPgn": "PGN kopiëren", "timedMode": "Tijdcontrole", "customTime": "Eigen tijd", "minutes": "Minuten", "increment": "Increment (sec)", "apply": "Toepassen", "unlimited": "Onbeperkt", "bullet": "Bullet", "blitz": "Blitz", "classical": "Klassiek", "unrated": "Ongerangschikt", "openingPicker": "Openingskeuze", "searchOpenings": "Opening zoeken: Italiaans, Siciliaans, ECO…", "game": "Partij", "moveList": "Zettenlijst", "classification": "Classificatie", "whiteAcc": "Nauwkeurigheid wit", "blackAcc": "Nauwkeurigheid zwart", "movePriority": "Zetprioriteit", "priorityHint": "Klik: toevoegen of verwijderen. Dubbelklik: alleen dit type kiezen.", "analyzeSuggest": "Analyseren / voorstel", "naturalAuto": "Natuurlijk (Auto)", "candidates": "Kandidaatzetten", "noAnalysis": "Nog geen analyse.", "boardTheme": "Bordthema", "pieceTheme": "Stukthema", "eloHistory": "ELO-geschiedenis", "results": "Resultaten", "moveTypes": "Zettypen", "resetStats": "Statistieken resetten", "resetConfirm": "Statistieken resetten?", "savedGames": "Opgeslagen partijen", "noSaved": "Nog geen opgeslagen partijen.", "gameOver": "Partij afgelopen", "draw": "Remise", "analyze": "Analyseren", "rematch": "Revanche", "mainMenu": "Hoofdmenu", "backToGame": "Terug naar de partij", "close": "Sluiten", "queen": "Dame", "rook": "Toren", "bishop": "Loper", "knight": "Paard", "peak": "Hoogste", "gamesWord": "partijen", "total": "Totaal", "winPct": "Winst", "drawPct": "Remise", "lossPct": "Verlies", "avgAcc": "Gem. nauwkeurigheid", "streak": "Reeks", "bestStreak": "Beste reeks", "all": "Alle", "noRated": "Nog geen gewaardeerde partijen.", "noMoves": "Nog geen zetten.", "review": "Terugkijken", "movesWord": "zetten", "accuracy": "Nauwkeurigheid", "inspect": "Bekijken / analyseren", "downloadPgn": "PGN downloaden", "del": "Verwijderen", "savedOk": "Partij opgeslagen.", "copied": "Gekopieerd.", "thinking": "CustomFish denkt na…", "analyzing": "Bezig met analyseren…", "analyzingGame": "Partij wordt geanalyseerd…", "suggestion": "Voorstel", "turnWhite": "Aan zet: Wit", "turnBlack": "Aan zet: Zwart", "resultWord": "Uitslag", "check": "Schaak!", "whiteWins": "Wit wint", "blackWins": "Zwart wint", "checkmate": "Schaakmat", "stalemate": "Pat", "repetition": "Driemaal dezelfde stelling", "fifty": "50-zettenregel", "insufficient": "Onvoldoende materiaal", "resignReason": "Opgave", "agreedDraw": "Remise door overeenkomst", "timeout": "Tijd om", "timeoutInsufficient": "Tijd om — onvoldoende materiaal", "drawDeclined": "CustomFish wees het remiseaanbod af — de partij gaat door.", "drawAccepted": "CustomFish accepteerde het remiseaanbod.", "invalidFen": "Ongeldige FEN", "up": "Omhoog", "down": "Omlaag", "remove": "Verwijderen", "toStart": "Begin", "prev": "Vorige", "next": "Volgende", "toEnd": "Einde", "book": "Boek", "noAnalyzeMoves": "Geen zetten om te analyseren.", "analysisDone": "Analyse voltooid.", "savedGame": "Opgeslagen partij", "standardStart": "Beginstand", "move": "Zet", "kind": "Type", "value": "Waarde", "loss": "Verlies", "auto": "Natuurlijk (volgens ELO)", "cat_brilliant": "Briljant", "cat_great": "Geweldig", "cat_complex": "Complex", "cat_book": "Boek", "cat_best": "Beste", "cat_excellent": "Uitstekend", "cat_good": "Goed", "cat_inaccuracy": "Onnauwkeurigheid", "cat_mistake": "Fout", "cat_miss": "Gemiste zet", "cat_blunder": "Blunder"}};
var lastStatusRaw = "";
function t(key){
  var pack = I18N[uiLang] || I18N.tr;
  if(pack && pack[key] != null) return pack[key];
  return (I18N.tr && I18N.tr[key]) || key;
}
function catLabel(id){
  if(id === "auto") return t("auto");
  var key = "cat_" + id;
  var pack = I18N[uiLang] || I18N.tr;
  if(pack && pack[key]) return pack[key];
  return catInfo(id).tr || id;
}
function modeLabel(mode){
  if(mode === "bullet") return t("bullet");
  if(mode === "blitz") return t("blitz");
  if(mode === "classical") return t("classical");
  return t("unlimited");
}
function translatePhrase(text){
  if(!text) return text;
  var s = String(text);
  var map = [
    ["CustomFish düşünüyor…", "thinking"],
    ["Analiz ediliyor…", "analyzing"],
    ["Oyun analiz ediliyor…", "analyzingGame"],
    ["Oyun kaydedildi.", "savedOk"],
    ["Kopyalandı.", "copied"],
    ["Geçersiz FEN", "invalidFen"],
    ["Analiz edilecek hamle yok.", "noAnalyzeMoves"],
    ["Sıra: Beyaz", "turnWhite"],
    ["Sıra: Siyah", "turnBlack"],
    ["CustomFish beraberlik teklifini reddetti — oyun devam ediyor.", "drawDeclined"],
    ["CustomFish beraberlik teklifini kabul etti.", "drawAccepted"],
    ["Şah!", "check"],
    ["Pat — berabere", "stalemate"],
    ["Yetersiz Materyal — berabere", "insufficient"],
    ["Üç Kez Konum Tekrarı — berabere", "repetition"],
    ["50 Hamle Kuralı — berabere", "fifty"],
    ["Berabere — Anlaşmalı Beraberlik", "agreedDraw"],
    ["Berabere — Süre Bitti (Yetersiz Materyal)", "timeoutInsufficient"],
    ["Şah Mat! Beyaz kazandı", "checkmate"],
    ["Şah Mat! Siyah kazandı", "checkmate"]
  ];
  for(var i=0;i<map.length;i++){
    if(s === map[i][0]) return t(map[i][1]);
  }
  if(s.indexOf("Şah Mat! Beyaz kazandı") === 0) return t("checkmate") + " — " + t("whiteWins");
  if(s.indexOf("Şah Mat! Siyah kazandı") === 0) return t("checkmate") + " — " + t("blackWins");
  if(s.indexOf("Beyaz Kazandı — Terk") === 0) return t("whiteWins") + " — " + t("resignReason");
  if(s.indexOf("Siyah Kazandı — Terk") === 0) return t("blackWins") + " — " + t("resignReason");
  if(s.indexOf("Beyaz Kazandı — Süre Bitti") === 0) return t("whiteWins") + " — " + t("timeout");
  if(s.indexOf("Siyah Kazandı — Süre Bitti") === 0) return t("blackWins") + " — " + t("timeout");
  if(s.indexOf("Öneri: ") === 0) return t("suggestion") + ": " + s.slice(7);
  if(s.indexOf("Analiz tamam.") === 0) return t("analysisDone") + s.slice("Analiz tamam.".length).replace("Beyaz", t("white")).replace("Siyah", t("black"));
  if(s.indexOf("Hata: ") === 0) return s;
  return s;
}
function translateWinner(text){
  if(text === "Beyaz Kazandı") return t("whiteWins");
  if(text === "Siyah Kazandı") return t("blackWins");
  if(text === "Berabere") return t("draw");
  return translatePhrase(text);
}
function translateReason(text){
  var map = {
    "Şah Mat":"checkmate", "Pat":"stalemate", "Üç Kez Konum Tekrarı":"repetition",
    "50 Hamle Kuralı":"fifty", "Yetersiz Materyal":"insufficient", "Terk":"resignReason",
    "Anlaşmalı Beraberlik":"agreedDraw", "Süre Bitti":"timeout",
    "Süre Bitti (Yetersiz Materyal)":"timeoutInsufficient"
  };
  if(map[text]) return t(map[text]);
  return translatePhrase(text);
}
function translateEloBadge(text){
  if(!text) return "";
  if(text === "Süresiz (Derecesiz)") return t("unlimited") + " (" + t("unrated") + ")";
  return String(text).replace("Klasik", t("classical")).replace("Süresiz", t("unlimited")).replace("Bullet", t("bullet")).replace("Blitz", t("blitz"));
}
function applyStaticI18n(){
  document.documentElement.lang = uiLang;
  document.title = "CustomFish v4.1";
  document.querySelectorAll("[data-i18n]").forEach(function(el){
    el.textContent = t(el.getAttribute("data-i18n"));
  });
  document.querySelectorAll("[data-i18n-title]").forEach(function(el){
    el.title = t(el.getAttribute("data-i18n-title"));
  });
  document.querySelectorAll("[data-i18n-placeholder]").forEach(function(el){
    el.placeholder = t(el.getAttribute("data-i18n-placeholder"));
  });
  var sel = $("langSelect");
  if(sel){
    sel.title = t("lang");
    sel.setAttribute("aria-label", t("lang"));
    sel.value = uiLang;
  }
}
function refreshLocalizedUi(){
  applyStaticI18n();
  setSoundButton();
  if(typeof renderClocks === "function") renderClocks();
  if(typeof renderMoves === "function") renderMoves();
  if(typeof renderSummary === "function") renderSummary();
  if(typeof renderPriority === "function") renderPriority();
  if(typeof renderThemePickers === "function") renderThemePickers();
  if(typeof renderTcPresets === "function") renderTcPresets();
  if(typeof refreshTcLabel === "function") refreshTcLabel();
  if(typeof loadStats === "function") loadStats();
  if(typeof loadSavedList === "function") loadSavedList();
  if(boardState && boardState.status){
    $("endTitle").textContent = translatePhrase(boardState.status);
  }
  if($("endSub") && boardState && boardState.result && (boardState.game_over || manualEnd)){
    $("endSub").textContent = t("resultWord") + ": " + boardState.result;
  }
  if(lastStatusRaw) $("statusLine").textContent = translatePhrase(lastStatusRaw);
  var modal = $("gameOverModal");
  if(modal && modal.classList.contains("show") && typeof winnerFromState === "function"){
    var info = winnerFromState();
    if(info){
      $("modalWinner").textContent = translateWinner(info.winner);
      $("modalReason").textContent = translateReason(info.reason);
    }
    if($("modalElo")) $("modalElo").textContent = translateEloBadge(lastEloBadge);
  }
  if(reviewMode && $("reviewLabel")){
    var hist = reviewSource || moveHistory;
    $("reviewLabel").textContent = t("review") + ": " + reviewPly + " / " + hist.length;
  }
}
function setLanguage(code, persist){
  if(!I18N[code]) code = "tr";
  uiLang = code;
  if(persist !== false){
    try{ localStorage.setItem("customfish.lang", code); }catch(e){}
  }
  refreshLocalizedUi();
}
function bindLanguage(){
  var sel = $("langSelect");
  if(!sel) return;
  sel.innerHTML = "";
  LANGS.forEach(function(item){
    var opt = document.createElement("option");
    opt.value = item.code;
    opt.textContent = item.name;
    sel.appendChild(opt);
  });
  var saved = "tr";
  try{ saved = localStorage.getItem("customfish.lang") || "tr"; }catch(e){}
  if(!I18N[saved]) saved = "tr";
  sel.value = saved;
  sel.onchange = function(){ setLanguage(sel.value, true); };
  setLanguage(saved, false);
}


var THEME_NAMES = {
  en:{walnut:"Walnut Wood",green:"Classic Green",brown:"Classic Brown",icy:"Ice Blue",tournament:"Tournament",slate:"Slate",glass:"Glass",purple:"Purple",oak:"Oak Wood",mahogany:"Mahogany",marble:"Marble",emerald:"Emerald",ocean:"Ocean",midnight:"Midnight",sand:"Desert Sand",coral:"Coral",rosewood:"Rosewood",neon:"Cyber Dark",newspaper:"Newspaper",bubblegum:"Pastel Pink",classic:"Classic Chess.com",neo:"Neo",wood:"Carved Wood",minimal:"Minimal",tournamentp:"Tournament Staunton",gold:"Gold & Obsidian",royalp:"Royal Blue",crimson:"Crimson & Bone",cyber:"Cyber Neon",pixel:"Retro Pixel",sketch:"Pencil Sketch",flat:"Flat High Contrast",bronze:"Bronze & Silver",forest:"Forest",shadow:"Shadow & Gold",pastel:"Pastel",outline:"Outline"},
  ru:{walnut:"Орех",green:"Классический зелёный",brown:"Классический коричневый",icy:"Ледяной синий",tournament:"Турнирная",slate:"Тёмно-серый",glass:"Стекло",purple:"Фиолетовый",oak:"Дуб",mahogany:"Махагон",marble:"Мрамор",emerald:"Изумруд",ocean:"Океан",midnight:"Полночь",sand:"Песок",coral:"Коралл",rosewood:"Палисандр",neon:"Кибер-тёмный",newspaper:"Газета",bubblegum:"Пастельно-розовый",classic:"Классика Chess.com",neo:"Нео",wood:"Резная древесина",minimal:"Минимал",gold:"Золото и обсидиан",crimson:"Багровый и кость",cyber:"Кибер-неон",pixel:"Ретро-пиксель",sketch:"Карандаш",flat:"Плоский контраст",bronze:"Бронза и серебро",forest:"Лес",shadow:"Тень и золото",pastel:"Пастель",outline:"Контур"},
  es:{walnut:"Nogal",green:"Verde clásico",brown:"Marrón clásico",icy:"Azul hielo",tournament:"Torneo",slate:"Gris oscuro",glass:"Cristal",purple:"Morado",oak:"Roble",mahogany:"Caoba",marble:"Mármol",emerald:"Esmeralda",ocean:"Océano",midnight:"Medianoche",sand:"Arena",coral:"Coral",rosewood:"Palisandro",neon:"Ciber oscuro",newspaper:"Periódico",bubblegum:"Rosa pastel",classic:"Clásico Chess.com",neo:"Neo",wood:"Madera tallada",minimal:"Minimal",gold:"Oro y obsidiana",crimson:"Carmesí y hueso",cyber:"Ciber neón",pixel:"Píxel retro",sketch:"Boceto",flat:"Alto contraste",bronze:"Bronce y plata",forest:"Bosque",shadow:"Sombra y oro",pastel:"Pastel",outline:"Contorno"},
  de:{walnut:"Walnuss",green:"Klassisches Grün",brown:"Klassisches Braun",icy:"Eisblau",tournament:"Turnier",slate:"Schiefer",glass:"Glas",purple:"Lila",oak:"Eiche",mahogany:"Mahagoni",marble:"Marmor",emerald:"Smaragd",ocean:"Ozean",midnight:"Mitternacht",sand:"Wüstensand",coral:"Koralle",rosewood:"Palisander",neon:"Cyber Dunkel",newspaper:"Zeitung",bubblegum:"Pastellrosa",classic:"Klassisch Chess.com",neo:"Neo",wood:"Geschnitztes Holz",minimal:"Minimal",gold:"Gold & Obsidian",crimson:"Karmesin & Knochen",cyber:"Cyber-Neon",pixel:"Retro-Pixel",sketch:"Bleistift",flat:"Flacher Kontrast",bronze:"Bronze & Silber",forest:"Wald",shadow:"Schatten & Gold",pastel:"Pastell",outline:"Umriss"},
  fr:{walnut:"Noyer",green:"Vert classique",brown:"Brun classique",icy:"Bleu glace",tournament:"Tournoi",slate:"Ardoise",glass:"Verre",purple:"Violet",oak:"Chêne",mahogany:"Acajou",marble:"Marbre",emerald:"Émeraude",ocean:"Océan",midnight:"Minuit",sand:"Sable",coral:"Corail",rosewood:"Palissandre",neon:"Cyber sombre",newspaper:"Journal",bubblegum:"Rose pastel",classic:"Classique Chess.com",neo:"Néo",wood:"Bois sculpté",minimal:"Minimal",gold:"Or et obsidienne",crimson:"Cramoisi et os",cyber:"Cyber néon",pixel:"Pixel rétro",sketch:"Crayon",flat:"Contraste plat",bronze:"Bronze et argent",forest:"Forêt",shadow:"Ombre et or",pastel:"Pastel",outline:"Contour"},
  az:{walnut:"Qoz ağacı",green:"Klassik yaşıl",brown:"Klassik qəhvəyi",icy:"Buz mavisi",tournament:"Turnir",slate:"Tünd boz",glass:"Şüşə",purple:"Bənövşəyi",oak:"Palıd",mahogany:"Qırmızı ağac",marble:"Mərmər",emerald:"Zümrüd",ocean:"Okean",midnight:"Gecə yarısı",sand:"Səhra qumu",coral:"Mərcan",rosewood:"Qızılgül ağacı",neon:"Kiber tünd",newspaper:"Qəzet",bubblegum:"Pastel çəhrayı",classic:"Klassik Chess.com",neo:"Neo",wood:"Oyma taxta",minimal:"Minimal",gold:"Qızıl və obsidian",crimson:"Qırmızı və sümük",cyber:"Kiber neon",pixel:"Retro piksel",sketch:"Karandaş",flat:"Yüksək kontrast",bronze:"Bürünc və gümüş",forest:"Meşə",shadow:"Kölgə və qızıl",pastel:"Pastel",outline:"Kontur"},
  nl:{walnut:"Walnoot",green:"Klassiek groen",brown:"Klassiek bruin",icy:"IJsblauw",tournament:"Toernooi",slate:"Leigrijs",glass:"Glas",purple:"Paars",oak:"Eiken",mahogany:"Mahonie",marble:"Marmer",emerald:"Smaragd",ocean:"Oceaan",midnight:"Middernacht",sand:"Woestijnzand",coral:"Koraal",rosewood:"Palissander",neon:"Cyber donker",newspaper:"Krant",bubblegum:"Pastelroze",classic:"Klassiek Chess.com",neo:"Neo",wood:"Gesneden hout",minimal:"Minimaal",gold:"Goud & obsidiaan",crimson:"Karmozijn & been",cyber:"Cyberneon",pixel:"Retropixel",sketch:"Potlood",flat:"Vlak hoog contrast",bronze:"Brons & zilver",forest:"Bos",shadow:"Schaduw & goud",pastel:"Pastel",outline:"Omtrek"}
};
function themeLabel(theme, kind){
  if(uiLang === "tr") return theme.tr;
  var pack = THEME_NAMES[uiLang] || {};
  if(kind === "piece" && theme.id === "tournament" && pack.tournamentp) return pack.tournamentp;
  if(kind === "piece" && theme.id === "royal" && pack.royalp) return pack.royalp;
  return pack[theme.id] || theme.tr;
}

function unlockAudio(){
  try{
    if(!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if(audioCtx.state === "suspended") audioCtx.resume();
  }catch(e){}
}
function tone(freq, dur, type, gain, when, slide){
  if(!audioCtx) return;
  var t0 = audioCtx.currentTime + (when || 0);
  var o = audioCtx.createOscillator();
  var g = audioCtx.createGain();
  o.type = type || "sine";
  o.frequency.setValueAtTime(freq, t0);
  if(slide) o.frequency.exponentialRampToValueAtTime(slide, t0 + dur);
  g.gain.setValueAtTime(0.0001, t0);
  g.gain.exponentialRampToValueAtTime(gain || 0.18, t0 + 0.008);
  g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  o.connect(g); g.connect(audioCtx.destination);
  o.start(t0); o.stop(t0 + dur + 0.02);
}
function noiseBurst(dur, gain, when, freq){
  if(!audioCtx) return;
  var t0 = audioCtx.currentTime + (when || 0);
  var n = Math.floor(audioCtx.sampleRate * dur);
  var buf = audioCtx.createBuffer(1, n, audioCtx.sampleRate);
  var data = buf.getChannelData(0);
  for(var i=0;i<n;i++) data[i] = (Math.random()*2-1) * Math.pow(1 - i/n, 2);
  var src = audioCtx.createBufferSource();
  src.buffer = buf;
  var f = audioCtx.createBiquadFilter();
  f.type = "bandpass"; f.frequency.value = freq || 900;
  var g = audioCtx.createGain();
  g.gain.value = gain || 0.25;
  src.connect(f); f.connect(g); g.connect(audioCtx.destination);
  src.start(t0);
}
function playSound(kind){
  if(!soundOn) return;
  unlockAudio();
  if(!audioCtx) return;
  if(kind === "move"){ noiseBurst(0.06, 0.22, 0, 1200); tone(180, 0.09, "triangle", 0.16, 0, 120); }
  else if(kind === "capture"){ noiseBurst(0.05, 0.32, 0, 800); tone(140, 0.12, "triangle", 0.22, 0, 90); noiseBurst(0.04, 0.2, 0.045, 1500); }
  else if(kind === "castle"){ noiseBurst(0.045, 0.22, 0, 1100); tone(190, 0.07, "triangle", 0.14, 0); noiseBurst(0.045, 0.22, 0.09, 1100); tone(170, 0.07, "triangle", 0.14, 0.09); }
  else if(kind === "check"){ noiseBurst(0.05, 0.24, 0, 1000); tone(160, 0.08, "triangle", 0.16, 0); tone(1320, 0.16, "sine", 0.08, 0.02, 1760); }
  else if(kind === "promote"){ noiseBurst(0.04, 0.16, 0, 1000); tone(523, 0.12, "sine", 0.12, 0.02); tone(659, 0.12, "sine", 0.12, 0.12); tone(784, 0.18, "sine", 0.14, 0.22); }
  else if(kind === "low"){ tone(220, 0.08, "sine", 0.06, 0); }
  else if(kind === "end"){ tone(392, 0.28, "sine", 0.12, 0); tone(494, 0.32, "sine", 0.12, 0.08); tone(587, 0.42, "triangle", 0.14, 0.16); tone(784, 0.5, "sine", 0.1, 0.24); }
}
function playMoveSounds(info, ended){
  info = info || {};
  if(info.promote) playSound("promote");
  else if(info.castle) playSound("castle");
  else if(info.capture) playSound("capture");
  else playSound("move");
}
function setSoundButton(){
  var b = $("soundToggle");
  if(b) b.textContent = soundOn ? t("soundOn") : t("soundOff");
}

function $(id){ return document.getElementById(id); }
function esc(s){ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
function catInfo(id){
  var found = catList.find(function(c){ return c.id === id; });
  return found || CAT_FALLBACK[id] || {id:id, tr:id, color:"#888"};
}
function catIdOf(cls){
  if(!cls) return null;
  if(cls.category_id) return cls.category_id;
  if(cls.category && cls.category.id) return cls.category.id;
  return null;
}

async function api(path, body){
  var opt = body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)};
  var r = await fetch(path, opt);
  var j = await r.json();
  if(!r.ok || j.ok === false) throw new Error(j.error || ("HTTP " + r.status));
  return j;
}
function setStatus(txt){ lastStatusRaw = txt || ""; $("statusLine").textContent = translatePhrase(lastStatusRaw); }

function badgeSvg(id, size){
  var c = catInfo(id);
  var color = c.color || "#888";
  var glyph = "";
  if(id === "brilliant") glyph = '<text x="16" y="21.5" text-anchor="middle" font-size="15" font-weight="800" fill="#fff" font-family="Arial,sans-serif">!!</text>';
  else if(id === "great") glyph = '<text x="16" y="22.5" text-anchor="middle" font-size="20" font-weight="800" fill="#fff" font-family="Arial,sans-serif">!</text>';
  else if(id === "complex") glyph = '<text x="16" y="21.2" text-anchor="middle" font-size="13.5" font-weight="800" fill="#fff" font-family="Arial,sans-serif">!?</text>';
  else if(id === "inaccuracy") glyph = '<text x="16" y="21.2" text-anchor="middle" font-size="13.5" font-weight="800" fill="#fff" font-family="Arial,sans-serif">?!</text>';
  else if(id === "mistake") glyph = '<text x="16" y="22.5" text-anchor="middle" font-size="20" font-weight="800" fill="#fff" font-family="Arial,sans-serif">?</text>';
  else if(id === "blunder") glyph = '<text x="16" y="21.5" text-anchor="middle" font-size="15" font-weight="800" fill="#fff" font-family="Arial,sans-serif">??</text>';
  else if(id === "miss") glyph = '<path d="M10.2 10.2 L21.8 21.8 M21.8 10.2 L10.2 21.8" stroke="#fff" stroke-width="3.2" stroke-linecap="round"/>';
  else if(id === "book") glyph = '<path d="M7.2 10.2c2.4-1.3 5.2-1.2 8.8.6 3.6-1.8 6.4-1.9 8.8-.6v12.2c-2.5-1.2-5.3-1.1-8.8.7-3.5-1.8-6.3-1.9-8.8-.7V10.2z" fill="none" stroke="#fff" stroke-width="1.8" stroke-linejoin="round"/><path d="M16 10.8v12.1" stroke="#fff" stroke-width="1.6"/>';
  else if(id === "best") glyph = '<path d="M16 6.6l2.5 5.2 5.7.8-4.1 4 1 5.7L16 19.6l-5.1 2.7 1-5.7-4.1-4 5.7-.8z" fill="#fff"/>';
  else if(id === "excellent") glyph = '<path d="M12.2 14.2h-2.4c-.8 0-1.4.6-1.4 1.4v6.2c0 .8.6 1.4 1.4 1.4h2.4v-9zm1.6-.4l2.2-5.1c.3-.8 1.3-1.1 2-.6.6.4.8 1.1.6 1.8l-.9 3.3h4.1c1.1 0 1.9 1 1.6 2.1l-1.3 6.1c-.2.9-1 1.5-1.9 1.5h-6.4v-8.2l.0-.9z" fill="#fff"/>';
  else if(id === "good") glyph = '<path d="M8.4 16.6l4.4 4.5 10.6-10.4" fill="none" stroke="#fff" stroke-width="3.1" stroke-linecap="round" stroke-linejoin="round"/>';
  else glyph = '<circle cx="16" cy="16" r="3" fill="#fff"/>';
  var s = size || 32;
  return '<svg viewBox="0 0 32 32" width="'+s+'" height="'+s+'" aria-hidden="true"><circle cx="16" cy="16" r="15.2" fill="'+color+'"/><circle cx="16" cy="16" r="15.2" fill="none" stroke="rgba(0,0,0,.18)" stroke-width="1"/>'+glyph+'</svg>';
}

function piecePalette(theme, white){
  var pal = {
    classic: white ? {fill:"#ffffff", stroke:"#111111", sw:1.9, detail:"#222222"} : {fill:"#141414", stroke:"#050505", sw:1.9, detail:"#f3f3f3"},
    neo: white ? {fill:"#f7f7f7", stroke:"#3a3a3a", sw:1.15, detail:"#3a3a3a"} : {fill:"#4b4b4b", stroke:"#1d1d1d", sw:1.15, detail:"#d9d9d9"},
    wood: white ? {fill:"#f3e0c0", stroke:"#6a4524", sw:1.7, detail:"#8a5a30"} : {fill:"#6b3e24", stroke:"#2a160c", sw:1.7, detail:"#e7c9a0"},
    minimal: white ? {fill:"#ffffff", stroke:"#111111", sw:1.4, detail:"#111111"} : {fill:"#202020", stroke:"#f2f2f2", sw:1.4, detail:"#f2f2f2"},
    tournament: white ? {fill:"#fffdf6", stroke:"#1a1a1a", sw:2.3, detail:"#333"} : {fill:"#1c1c1c", stroke:"#000", sw:2.3, detail:"#eee"},
    glass: white ? {fill:"rgba(255,255,255,.62)", stroke:"#dfefff", sw:1.5, detail:"#ffffff"} : {fill:"rgba(30,40,55,.62)", stroke:"#9ec3e6", sw:1.5, detail:"#d6ecff"},
    marble: white ? {fill:"#f6f3ec", stroke:"#8d887c", sw:1.5, detail:"#b7b1a4"} : {fill:"#3a3d42", stroke:"#111", sw:1.5, detail:"#c9cdd2"},
    gold: white ? {fill:"#f0c14b", stroke:"#7a5410", sw:1.6, detail:"#fff3c4"} : {fill:"#1a1a1a", stroke:"#d4af37", sw:1.6, detail:"#f0c14b"},
    emerald: white ? {fill:"#f7f1dc", stroke:"#1f6b45", sw:1.6, detail:"#2f8f62"} : {fill:"#0f6b45", stroke:"#083824", sw:1.6, detail:"#d9f5e6"},
    royal: white ? {fill:"#e8eef8", stroke:"#1e3f7a", sw:1.6, detail:"#7f9fd0"} : {fill:"#1d4e9e", stroke:"#0c234d", sw:1.6, detail:"#d5e2f7"},
    crimson: white ? {fill:"#f6efe4", stroke:"#7a1e1e", sw:1.6, detail:"#b23a3a"} : {fill:"#9e1f2a", stroke:"#4a0c12", sw:1.6, detail:"#ffd6d6"},
    cyber: white ? {fill:"#102028", stroke:"#22f0ff", sw:1.8, detail:"#9ffcff"} : {fill:"#220818", stroke:"#ff3bd4", sw:1.8, detail:"#ffb0ee"},
    pixel: white ? {fill:"#f4f4f4", stroke:"#111", sw:1.2, detail:"#333"} : {fill:"#222", stroke:"#000", sw:1.2, detail:"#ddd"},
    sketch: white ? {fill:"#fbf7ef", stroke:"#3a332c", sw:1.1, detail:"#6a5d50"} : {fill:"#d9d0c4", stroke:"#2a241e", sw:1.3, detail:"#4a4038"},
    flat: white ? {fill:"#ffffff", stroke:"#000000", sw:2.4, detail:"#000000"} : {fill:"#000000", stroke:"#ffffff", sw:2.2, detail:"#ffffff"},
    bronze: white ? {fill:"#d7dde3", stroke:"#5c6770", sw:1.6, detail:"#ffffff"} : {fill:"#a86b32", stroke:"#5a3414", sw:1.6, detail:"#f0d2a8"},
    forest: white ? {fill:"#f4ecd4", stroke:"#2d4a28", sw:1.6, detail:"#6d8a55"} : {fill:"#245c32", stroke:"#102816", sw:1.6, detail:"#d7efc8"},
    shadow: white ? {fill:"#2a2a2a", stroke:"#e0b84a", sw:1.8, detail:"#f0d78a"} : {fill:"#111111", stroke:"#c9a227", sw:1.8, detail:"#e6c86a"},
    pastel: white ? {fill:"#fff4fb", stroke:"#c58bb0", sw:1.4, detail:"#e7b7d4"} : {fill:"#c9b6ea", stroke:"#6d5a96", sw:1.4, detail:"#f4ecff"},
    outline: white ? {fill:"none", stroke:"#f7f7f7", sw:2.0, detail:"#f7f7f7"} : {fill:"none", stroke:"#1a1a1a", sw:2.2, detail:"#111111"}
  };
  return pal[theme] || pal.classic;
}
function pieceSvg(code, theme){
  var white = code === code.toUpperCase();
  var kind = code.toUpperCase();
  theme = theme || pieceTheme;
  var pal = piecePalette(theme, white);
  var shapeTheme = (theme === "minimal" || theme === "pixel" || theme === "flat") ? "minimal" : "classic";
  var body = piecePath(kind, shapeTheme);
  var extra = "";
  if(theme === "pixel") extra = ' shape-rendering="crispEdges"';
  if(theme === "sketch") extra = ' stroke-dasharray="1.4 0.8"';
  if(theme === "glass") extra = ' opacity="0.92"';
  return '<svg viewBox="0 0 45 45" xmlns="http://www.w3.org/2000/svg"'+extra+'><g fill="'+pal.fill+'" stroke="'+pal.stroke+'" stroke-width="'+pal.sw+'" stroke-linejoin="round" stroke-linecap="round">'+body+'</g><g fill="none" stroke="'+pal.detail+'" stroke-width="1.2" stroke-linecap="round">'+pieceDetail(kind, white, theme)+'</g></svg>';
}

function piecePath(kind, theme){
  if(theme === "minimal"){
    if(kind === "P") return '<circle cx="22.5" cy="14" r="6.2"/><path d="M16 24h13l2.2 12H13.8z"/><rect x="12" y="35.5" width="21" height="4" rx="1"/>';
    if(kind === "R") return '<path d="M12 10h4v4h4v-4h5v4h4v-4h4v9H12z"/><rect x="14" y="19" width="17" height="15"/><rect x="11" y="34" width="23" height="5" rx="1"/>';
    if(kind === "N") return '<path d="M14 36c1-8 2-12 6-16-3 0-6 1-8 3 1-6 5-11 12-13 2 4 3 6 7 8 3 2 4 6 3 10l-2 8z"/><rect x="12" y="35.5" width="22" height="4" rx="1"/>';
    if(kind === "B") return '<circle cx="22.5" cy="9" r="2.4"/><path d="M22.5 12c6 3 8 8 7 14H15.5c-1-6 1-11 7-14z"/><path d="M14 27h17l2 8H12z"/><rect x="12" y="35" width="21" height="4" rx="1"/>';
    if(kind === "Q") return '<circle cx="10" cy="12" r="2.2"/><circle cx="17" cy="8.5" r="2.2"/><circle cx="22.5" cy="7.5" r="2.2"/><circle cx="28" cy="8.5" r="2.2"/><circle cx="35" cy="12" r="2.2"/><path d="M11 15l4 12h15l4-12-6 6-5.5-8-5.5 8z"/><path d="M14 28h17l2 7H12z"/><rect x="11" y="35" width="23" height="4" rx="1"/>';
    if(kind === "K") return '<path d="M21 5h3v4h4v3h-4v4h-3v-4h-4V9h4z"/><path d="M14 18c0-4 17-4 17 0l-2 12H16z"/><path d="M13 30h19l2 5H11z"/><rect x="11" y="35" width="23" height="4" rx="1"/>';
  }
  if(kind === "P") return '<circle cx="22.5" cy="13.2" r="5.6"/><path d="M17.2 20.2c-1.2 2.2-1.4 4.6-.2 6.6h11c1.2-2 .9-4.4-.3-6.6-1.6 1.2-3.4 1.8-5.2 1.8s-3.6-.6-5.3-1.8z"/><path d="M15.2 27.2h14.6l2.4 8.2H12.8z"/><path d="M11.5 35.2h22v4.2h-22z"/>';
  if(kind === "R") return '<path d="M11 8.5h5.2v3.4h3.4V8.5h5.8v3.4h3.4V8.5H34v8.2H11z"/><path d="M13.2 16.7h18.6v3.2H13.2z"/><path d="M14.4 19.9h16.2l1.2 12.4H13.2z"/><path d="M12 32.3h21v3.1H12z"/><path d="M10.2 35.4h24.6v4H10.2z"/>';
  if(kind === "N") return '<path d="M13.2 36.2c.4-6.2 1.6-10.2 4.6-13.4-2.6.4-5.2 1.8-6.8 3.8-.6-3.8 1.2-8.2 4.6-11.2 1.4-1.2 2.2-3.2 2.4-5.4 2.2.6 3.6 2.2 4.6 4.2 3.4-.2 7.4 1.6 9.2 5.2 1.6 3.2 1.4 7.2-.2 10.4l-1.4 6.4z"/><path d="M11.4 35.6h22.4v3.8H11.4z"/>';
  if(kind === "B") return '<circle cx="22.5" cy="8.2" r="2.5"/><path d="M22.5 11.2c5.8 2.2 8.4 7.2 7.2 13.2-1.8 1.4-4.4 2.2-7.2 2.2s-5.4-.8-7.2-2.2c-1.2-6 1.4-11 7.2-13.2z"/><path d="M15.2 26.8h14.6l2.2 5.6H13z"/><path d="M12.2 32.4h20.6v3H12.2z"/><path d="M10.6 35.4h23.8v4H10.6z"/>';
  if(kind === "Q") return '<circle cx="9.2" cy="12.2" r="2.3"/><circle cx="16.2" cy="8.4" r="2.3"/><circle cx="22.5" cy="7.2" r="2.3"/><circle cx="28.8" cy="8.4" r="2.3"/><circle cx="35.8" cy="12.2" r="2.3"/><path d="M9.6 14.6l5.2 12.2h15.4l5.2-12.2-6.4 6.2-6.5-8.4-6.5 8.4z"/><path d="M14.2 26.8h16.6l1.8 5.4H12.4z"/><path d="M12 32.2h21v3.2H12z"/><path d="M10.4 35.4h24.2v4H10.4z"/>';
  if(kind === "K") return '<path d="M20.6 4.6h3.8v3.4h3.4v3.6h-3.4v3.6h-3.8v-3.6h-3.4V8h3.4z"/><path d="M14.2 17.2c1.2-3.4 15.4-3.4 16.6 0 .8 2.2.2 5.2-1.4 7.4H15.6c-1.6-2.2-2.2-5.2-1.4-7.4z"/><path d="M14.6 24.8h15.8l1.8 7.4H12.8z"/><path d="M12 32.2h21v3.2H12z"/><path d="M10.4 35.4h24.2v4H10.4z"/>';
  return "";
}
function pieceDetail(kind, white, theme){
  if(kind === "N") return '<circle cx="25.2" cy="16.2" r="1.1" fill="'+(white ? "#222" : "#f2f2f2")+'" stroke="none"/><path d="M18.5 24.5c2.2-1.4 5.4-1.6 8.2-.2"/>';
  if(kind === "B") return '<path d="M22.5 14.2v7.2M19.4 17.6h6.2"/>';
  if(kind === "R") return '<path d="M15.5 22.5h14"/>';
  if(kind === "Q") return '<path d="M16 24.5h13"/>';
  if(kind === "K") return '<path d="M16.5 21.5h12"/>';
  return "";
}

function squareNameFromPoint(x, y){
  var board = $("board");
  var rect = board.getBoundingClientRect();
  if(x < rect.left || y < rect.top || x > rect.right || y > rect.bottom) return null;
  var fi = Math.floor((x - rect.left) / (rect.width / 8));
  var ri = Math.floor((y - rect.top) / (rect.height / 8));
  fi = Math.max(0, Math.min(7, fi));
  ri = Math.max(0, Math.min(7, ri));
  var file = flipped ? 7 - fi : fi;
  var rank = flipped ? ri + 1 : 8 - ri;
  return FILES[file] + rank;
}

function legalFrom(sq){
  return boardState.legal.filter(function(m){ return m.from === sq; });
}
function resolveTargets(from, to){
  var opts = boardState.legal.filter(function(m){ return m.from === from && m.to === to; });
  if(opts.length) return opts;
  var pc = boardState.pieces[from];
  var target = boardState.pieces[to];
  if(!pc || !target) return [];
  if(pc.toLowerCase() !== "k" || target.toLowerCase() !== "r") return [];
  var same = (pc === pc.toUpperCase()) === (target === target.toUpperCase());
  if(!same) return [];
  var rank = from[1];
  var dest = (to[0] > from[0] ? "g" : "c") + rank;
  return boardState.legal.filter(function(m){ return m.from === from && m.to === dest; });
}

function coordColors(light){
  if(boardTheme === "walnut") return light ? "#6b3826" : "#e6c79a";
  var th = BOARD_THEMES.find(function(t){ return t.id === boardTheme; }) || BOARD_THEMES[0];
  return light ? th.dark : th.light;
}

function renderBoard(){
  var b = $("board");
  b.innerHTML = "";
  var ranks = flipped ? [1,2,3,4,5,6,7,8] : [8,7,6,5,4,3,2,1];
  var files = flipped ? [7,6,5,4,3,2,1,0] : [0,1,2,3,4,5,6,7];
  var showFrom = selectedSq || (drag && drag.from);
  var targets = showFrom ? legalFrom(showFrom) : [];
  var last = lastPlayed;
  var clsId = last && last.cls ? catIdOf(last.cls) : null;
  var clsColor = clsId ? catInfo(clsId).color : null;
  for(var ri = 0; ri < 8; ri++){
    for(var fi = 0; fi < 8; fi++){
      var r = ranks[ri], f = files[fi];
      var sqName = FILES[f] + r;
      var d = document.createElement("div");
      var light = ((f + r) % 2 === 0);
      d.className = "sq " + (light ? "l" : "d");
      d.dataset.square = sqName;
      if(selectedSq === sqName) d.classList.add("sel");
      if(boardState.check_square === sqName) d.classList.add("chk");
      if(suggestion && (suggestion.slice(0,2) === sqName || suggestion.slice(2,4) === sqName)) d.classList.add("sug");
      if(last && clsColor && (last.from === sqName || last.to === sqName)){
        var hl = document.createElement("div");
        hl.className = "cls-hl";
        hl.style.background = clsColor;
        hl.style.opacity = "0.55";
        d.appendChild(hl);
      }else if(last && !clsColor && (last.from === sqName || last.to === sqName)){
        var hl2 = document.createElement("div");
        hl2.className = "cls-hl";
        hl2.style.background = "rgba(255,255,80,.38)";
        d.appendChild(hl2);
      }
      var pc = boardState.pieces[sqName];
      if(pc && !(drag && drag.active && drag.from === sqName)){
        var s = document.createElement("span");
        s.className = "pc";
        s.innerHTML = pieceSvg(pc);
        d.appendChild(s);
      }
      var t = targets.find(function(m){ return m.to === sqName; });
      if(!t && showFrom){
        var mapped = resolveTargets(showFrom, sqName);
        if(mapped.length && sqName !== showFrom) t = mapped[0];
      }
      if(t){
        var m = document.createElement("div");
        m.className = (t.capture || pc) ? "ring" : "dot";
        d.appendChild(m);
      }
      var cc = coordColors(light);
      if(ri === 7){ var c1 = document.createElement("span"); c1.className = "coord f"; c1.textContent = FILES[f]; c1.style.color = cc; d.appendChild(c1); }
      if(fi === 0){ var c2 = document.createElement("span"); c2.className = "coord r"; c2.textContent = String(r); c2.style.color = cc; d.appendChild(c2); }
      if(last && clsId && last.to === sqName){
        var bd = document.createElement("div");
        bd.className = "mbadge-board";
        bd.style.right = "0";
        bd.style.top = "0";
        bd.innerHTML = badgeSvg(clsId, 32);
        d.appendChild(bd);
      }
      b.appendChild(d);
    }
  }
  renderBanner();
  if(typeof renderClocks === "function") renderClocks();
}

function renderBanner(){
  var ban = $("endBanner");
  if((boardState.game_over || manualEnd) && boardState.status){
    ban.classList.add("show");
    $("endTitle").textContent = boardState.status;
    $("endTitle").textContent = translatePhrase(boardState.status);
    $("endSub").textContent = boardState.result ? (t("resultWord") + ": " + boardState.result) : "";
  }else{
    ban.classList.remove("show");
  }
  if(boardState.game_over || manualEnd) maybeShowGameOver();
}

function applyPos(p){
  boardState = {fen:p.fen, pieces:p.pieces, legal:p.legal || [], turn:p.turn, game_over:p.game_over, status:p.status, check_square:p.check_square, reason:p.reason || "", result:p.result};
  $("fenIn").value = p.fen;
  if(p.status) setStatus(p.status);
  else setStatus(boardState.turn === "white" ? "Sıra: Beyaz" : "Sıra: Siyah");
}

function canUserMove(){
  return !manualEnd && !reviewMode && !busy && !boardState.game_over && boardState.turn === userSide && !pendingPromo;
}
function isOwnPiece(sqName){
  var pc = boardState.pieces[sqName];
  if(!pc) return false;
  return (pc === pc.toUpperCase()) === (boardState.turn === "white");
}

function onPointerDown(ev){
  if(!canUserMove()) return;
  var sqName = squareNameFromPoint(ev.clientX, ev.clientY);
  if(!sqName) return;
  if(selectedSq){
    var opts = resolveTargets(selectedSq, sqName);
    if(opts.length){
      ev.preventDefault();
      tryMove(selectedSq, sqName, opts);
      return;
    }
  }
  if(isOwnPiece(sqName)){
    selectedSq = sqName;
    drag = {from:sqName, x:ev.clientX, y:ev.clientY, active:false, pointer:ev.pointerId};
    try{ $("board").setPointerCapture(ev.pointerId); }catch(e){}
    renderBoard();
  }else{
    selectedSq = null;
    renderBoard();
  }
}
function onPointerMove(ev){
  if(!drag) return;
  var dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
  if(!drag.active && (dx*dx + dy*dy) > 36){
    drag.active = true;
    var pc = boardState.pieces[drag.from];
    var g = $("ghost");
    g.innerHTML = pieceSvg(pc);
    g.style.display = "block";
    var rect = $("board").getBoundingClientRect();
    var size = rect.width / 8;
    g.style.width = size + "px";
    g.style.height = size + "px";
    renderBoard();
  }
  if(drag.active){
    var g2 = $("ghost");
    g2.style.left = ev.clientX + "px";
    g2.style.top = ev.clientY + "px";
  }
}
function onPointerUp(ev){
  if(!drag){ return; }
  var from = drag.from;
  var wasDrag = drag.active;
  drag = null;
  $("ghost").style.display = "none";
  var sqName = squareNameFromPoint(ev.clientX, ev.clientY);
  if(wasDrag){
    if(sqName && sqName !== from){
      var opts = resolveTargets(from, sqName);
      if(opts.length){ tryMove(from, sqName, opts); return; }
    }
    selectedSq = null;
    renderBoard();
    return;
  }
  renderBoard();
}

function tryMove(from, to, opts){
  if(opts.some(function(m){ return m.promotion; })){
    pendingPromo = {from:from, to:to, opts:opts};
    showPromotion(to, opts);
    selectedSq = null;
    renderBoard();
    return;
  }
  selectedSq = null;
  playUser(opts[0].uci);
}

function showPromotion(to, opts){
  var box = $("promoBox");
  box.innerHTML = "";
  var white = boardState.turn === "white";
  ["q","r","b","n"].forEach(function(p){
    if(!opts.some(function(m){ return m.promotion === p; })) return;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.title = {q:t("queen"), r:t("rook"), b:t("bishop"), n:t("knight")}[p];
    btn.innerHTML = pieceSvg(white ? p.toUpperCase() : p);
    btn.onclick = function(){
      box.style.display = "none";
      var choice = pendingPromo;
      pendingPromo = null;
      if(!choice) return;
      var mv = choice.opts.find(function(m){ return m.promotion === p; }) || choice.opts[0];
      playUser(mv.uci);
    };
    box.appendChild(btn);
  });
  var board = $("board");
  var shell = $("boardShell");
  var file = FILES.indexOf(to[0]);
  var rank = parseInt(to[1], 10);
  var col = flipped ? 7 - file : file;
  var row = flipped ? rank - 1 : 8 - rank;
  var rect = board.getBoundingClientRect();
  var srect = shell.getBoundingClientRect();
  var size = rect.width / 8;
  box.style.display = "flex";
  var left = (rect.left - srect.left) + col * size;
  var promoTop = (rect.top - srect.top) + row * size;
  if(row > 3) promoTop = promoTop - size * 3;
  box.style.left = Math.max(0, left) + "px";
  box.style.top = Math.max(0, promoTop) + "px";
}

function prevCategoryId(){
  if(!moveHistory.length) return null;
  return catIdOf(moveHistory[moveHistory.length - 1].cls);
}

function clonePieces(pieces){
  var out = {};
  Object.keys(pieces || {}).forEach(function(k){ out[k] = pieces[k]; });
  return out;
}
function optimisticApply(uci){
  var from = uci.slice(0,2), to = uci.slice(2,4);
  var promo = uci.length > 4 ? uci[4] : null;
  var pieces = boardState.pieces;
  var pc = pieces[from];
  if(!pc) return {capture:false, castle:false, promote:false};
  var capture = !!pieces[to];
  var castle = false;
  if(pc.toLowerCase() === "p" && from[0] !== to[0] && !pieces[to]){
    capture = true;
    delete pieces[to[0] + from[1]];
  }
  delete pieces[from];
  var placed = pc;
  if(promo){
    placed = (pc === pc.toUpperCase()) ? promo.toUpperCase() : promo.toLowerCase();
  }
  pieces[to] = placed;
  if(pc.toLowerCase() === "k" && Math.abs(FILES.indexOf(from[0]) - FILES.indexOf(to[0])) === 2){
    castle = true;
    var rank = from[1];
    if(to[0] === "g"){ pieces["f"+rank] = pieces["h"+rank]; delete pieces["h"+rank]; }
    if(to[0] === "c"){ pieces["d"+rank] = pieces["a"+rank]; delete pieces["a"+rank]; }
  }
  return {capture:capture, castle:castle, promote:!!promo};
}

async function playUser(uci){
  if(reviewMode) return;
  busy = true; suggestion = null;
  var before = boardState.fen;
  var snap = {state: JSON.parse(JSON.stringify(boardState)), hist: moveHistory.slice(), last: lastPlayed};
  var info = optimisticApply(uci);
  drag = null;
  $("ghost").style.display = "none";
  selectedSq = null;
  lastPlayed = {from: uci.slice(0,2), to: uci.slice(2,4), uci: uci, cls: null};
  renderBoard();
  playMoveSounds(info, false);
  var played = false;
  try{
    var res = await api("/api/apply", {fen: before, uci: uci, prev_category: prevCategoryId(), classify: true});
    var cls = res.classification || null;
    moveHistory.push({fen: before, san: res.san, uci: uci, from: res.from || uci.slice(0,2), to: res.to || uci.slice(2,4), by: "user", side: res.side, cls: cls, fen_after: res.fen});
    addIncrement(res.side || userSide);
    clockStarted = true;
    applyPos(res);
    lastPlayed = moveHistory[moveHistory.length - 1];
    renderBoard(); renderMoves(); renderSummary();
    updateEval();
    if(res.game_over) playSound("end");
    else if(res.check) playSound("check");
    played = true;
    startClockIfNeeded();
  }catch(e){
    boardState = snap.state;
    moveHistory = snap.hist;
    lastPlayed = snap.last;
    setStatus(e.message);
    renderBoard(); renderMoves(); renderSummary();
  }
  busy = false;
  if(played && !boardState.game_over && boardState.turn !== userSide) await engineMove();
}

function elo(){ var v = parseInt($("eloNum").value || "1500", 10); if(isNaN(v)) v = 1500; return Math.max(1, Math.min(3600, v)); }

async function engineMove(){
  if(boardState.game_over || busy) return;
  busy = true; suggestion = null; setStatus("CustomFish düşünüyor…");
  var before = boardState.fen;
  try{
    var engSide = before.split(" ")[1] === "b" ? "black" : "white";
    var res = await api("/api/move", {fen: before, elo: elo(), priority_order: priority, prev_category: prevCategoryId(), clock_ms: timeControl.enabled ? clocks[engSide] : null});
    var side = before.split(" ")[1] === "b" ? "black" : "white";
    var cls = {category: res.category, category_id: res.category_id || (res.category && res.category.id), explanation: res.explanation, accuracy: res.accuracy, from: res.from, to: res.to};
    moveHistory.push({fen: before, san: res.move_san, uci: res.move_uci, from: res.from || res.move_uci.slice(0,2), to: res.to || res.move_uci.slice(2,4), by: "engine", side: side, cls: cls});
    addIncrement(side);
    clockStarted = true;
    applyPos(res.after);
    lastPlayed = moveHistory[moveHistory.length - 1];
    playMoveSounds({capture: (res.move_san || "").indexOf("x") >= 0, castle: (res.move_san || "").indexOf("O-O") === 0, promote: (res.move_san || "").indexOf("=") >= 0}, false);
    if(res.after && res.after.game_over) playSound("end");
    else if(res.after && res.after.check) playSound("check");
    showResult(res);
    if(res.eval_white) setEval(res.eval_white);
  }catch(e){ setStatus("Hata: " + e.message); }
  busy = false;
  renderBoard(); renderMoves(); renderSummary();
  startClockIfNeeded();
}

function showResult(res){
  var c = res.category;
  var id = res.category_id || (c && c.id);
  $("explain").innerHTML = '<span class="mini">' + badgeSvg(id, 22) + '</span><div><b>' + esc(res.move_san) + "</b> — " + esc(catLabel(c.id)) + " (" + esc(c.en) + "). " + esc(res.explanation) + ' <span class="small">' + esc(res.note || "") + (res.fallback ? " (yedek seçim)" : "") + "</span></div>";
  var rows = (res.candidates || []).map(function(t){
    var tid = t.category && t.category.id;
    return '<tr class="' + (t.chosen ? "chosen" : "") + '"><td>' + (t.chosen ? "▶ " : "") + esc(t.san) + '</td><td><span class="mini">' + badgeSvg(tid, 18) + "</span> " + esc(catLabel(tid)) + "</td><td>" + esc(t.eval_text) + "</td><td>" + esc(t.loss) + "</td></tr>";
  }).join("");
  $("cands").innerHTML = "<table><tr><th>" + t("move") + "</th><th>" + t("kind") + "</th><th>" + t("value") + "</th><th>" + t("loss") + "</th></tr>" + rows + "</table>";
}

async function analyze(){
  if(busy) return;
  busy = true; setStatus("Analiz ediliyor…");
  try{
    var res = await api("/api/analyze", {fen: boardState.fen, elo: elo(), priority_order: priority});
    showResult(res);
    suggestion = res.move_uci;
    if(res.eval_white) setEval(res.eval_white);
    setStatus("Öneri: " + res.move_san + " " + catLabel(res.category_id || (res.category && res.category.id)));
  }catch(e){ setStatus("Hata: " + e.message); }
  busy = false; renderBoard();
}

function setEval(ev){
  var share = Math.max(0.02, Math.min(0.98, ev.white_share == null ? 0.5 : ev.white_share));
  var w = $("evalw");
  if(flipped){
    w.style.bottom = "auto"; w.style.top = "0";
  }else{
    w.style.top = "auto"; w.style.bottom = "0";
  }
  w.style.height = (share * 100) + "%";
  var lbl = $("evallbl");
  lbl.textContent = ev.text;
  var whiteAtBottom = !flipped;
  lbl.style.bottom = whiteAtBottom ? "3px" : "auto";
  lbl.style.top = whiteAtBottom ? "auto" : "3px";
  lbl.style.color = share > 0.5 ? "#111" : "#eee";
}
async function updateEval(){
  try{ var ev = await api("/api/eval", {fen: boardState.fen}); setEval(ev); }catch(e){}
}

function renderMoves(){
  var el = $("moveList");
  var hist = (reviewMode && reviewSource) ? reviewSource : moveHistory;
  var baseFen = (reviewMode && reviewSource && reviewSource._startFen) ? reviewSource._startFen : startFen;
  var parts = baseFen.split(" ");
  var startBlack = parts[1] === "b";
  var num = parseInt(parts[5] || "1", 10);
  var html = "";
  function cell(h){
    if(!h) return "<span></span>";
    var id = catIdOf(h.cls);
    var bd = id ? '<span class="mini" title="' + esc((h.cls.explanation) || catLabel(id)) + '">' + badgeSvg(id, 18) + "</span>" : '<span class="small">…</span>';
    var idx = hist.indexOf(h);
    return '<span class="cell" data-ply="' + (idx + 1) + '" title="' + (h.by === "engine" ? "CustomFish" : (h.by === "book" ? t("book") : t("you"))) + '">' + esc(h.san) + " " + bd + "</span>";
  }
  var i = 0;
  if(startBlack && hist.length){
    html += '<div class="mv"><span class="small">' + num + '...</span><span></span>' + cell(hist[0]) + "</div>";
    i = 1; num++;
  }
  for(; i < hist.length; i += 2){
    html += '<div class="mv"><span class="small">' + num + '.</span>' + cell(hist[i]) + cell(hist[i + 1]) + "</div>";
    num++;
  }
  el.innerHTML = html || '<div class="small">' + t("noMoves") + '</div>';
  el.querySelectorAll("[data-ply]").forEach(function(node){
    node.style.cursor = "pointer";
    node.onclick = function(){ enterReview(parseInt(node.getAttribute("data-ply"), 10), hist, baseFen); };
  });
  el.scrollTop = el.scrollHeight;
}

function renderSummary(){
  var order = summaryOrder.length ? summaryOrder : ["brilliant","great","complex","book","best","excellent","good","inaccuracy","mistake","miss","blunder"].map(catInfo);
  var counts = {white:{}, black:{}};
  var acc = {white:[], black:[]};
  moveHistory.forEach(function(h){
    var id = catIdOf(h.cls);
    var side = h.side || "white";
    if(id){
      counts[side][id] = (counts[side][id] || 0) + 1;
    }
    if(h.cls && h.cls.accuracy != null) acc[side].push(Number(h.cls.accuracy));
    else if(id === "book") acc[side].push(100);
  });
  function avg(a){ if(!a.length) return "—"; return (a.reduce(function(s,x){return s+x;},0) / a.length).toFixed(1); }
  $("accW").textContent = avg(acc.white);
  $("accB").textContent = avg(acc.black);
  var html = "";
  order.forEach(function(c){
    var id = c.id;
    var wc = counts.white[id] || 0;
    var bc = counts.black[id] || 0;
    var col = c.color;
    html += '<tr><td class="nm">' + esc(catLabel(c.id)) + '</td><td class="cnt" style="color:' + col + '">' + wc + '</td><td class="ico"><span class="sumicon">' + badgeSvg(id, 24) + '</span></td><td class="cnt" style="color:' + col + '">' + bc + "</td></tr>";
  });
  $("sumTable").innerHTML = html;
}

function renderPriority(){
  var chips = $("chips"); chips.innerHTML = "";
  var list = catList.length ? catList : Object.keys(CAT_FALLBACK).map(catInfo);
  list.forEach(function(c){
    var el = document.createElement("span");
    el.className = "chip" + (priority.indexOf(c.id) >= 0 ? " on" : "");
    el.innerHTML = '<span class="chipicon">' + badgeSvg(c.id, 20) + "</span>" + esc(catLabel(c.id));
    el.title = c.en || "";
    el.onclick = function(){
      if(c.id === "auto"){ priority = ["auto"]; }
      else{
        priority = priority.filter(function(p){ return p !== "auto"; });
        if(priority.indexOf(c.id) >= 0) priority = priority.filter(function(p){ return p !== c.id; });
        else priority.push(c.id);
        if(!priority.length) priority = ["auto"];
      }
      renderPriority();
    };
    el.ondblclick = function(){ priority = [c.id]; renderPriority(); };
    chips.appendChild(el);
  });
  var ol = $("prioList"); ol.innerHTML = "";
  priority.forEach(function(p, i){
    var c = catInfo(p);
    var li = document.createElement("li");
    li.innerHTML = '<span class="idx">' + (i + 1) + '.</span><span class="mini">' + badgeSvg(p, 20) + '</span><span style="flex:1">' + esc(catLabel(c.id)) + "</span>";
    var up = document.createElement("button"); up.textContent = "▲"; up.title = t("up");
    up.onclick = function(){ if(i > 0){ var t = priority[i-1]; priority[i-1] = priority[i]; priority[i] = t; renderPriority(); } };
    var dn = document.createElement("button"); dn.textContent = "▼"; dn.title = t("down");
    dn.onclick = function(){ if(i < priority.length - 1){ var t = priority[i+1]; priority[i+1] = priority[i]; priority[i] = t; renderPriority(); } };
    var rm = document.createElement("button"); rm.textContent = "✕"; rm.title = t("remove");
    rm.onclick = function(){ priority.splice(i, 1); if(!priority.length) priority = ["auto"]; renderPriority(); };
    li.appendChild(up); li.appendChild(dn); li.appendChild(rm);
    ol.appendChild(li);
  });
}

function renderOpenings(filter){
  var q = (filter || "").trim().toLowerCase();
  var box = $("openingList");
  box.innerHTML = "";
  openings.filter(function(op){
    if(!q) return true;
    return (op.tr + " " + op.en + " " + op.eco + " " + op.id).toLowerCase().indexOf(q) >= 0;
  }).forEach(function(op){
    var d = document.createElement("div");
    d.className = "op" + (op.id === currentOpening ? " on" : "");
    d.innerHTML = '<div><div>' + esc(op.tr) + '</div><div class="en">' + esc(op.en) + (op.moves && op.moves.length ? " · " + esc(op.moves.join(" ")) : "") + '</div></div><div class="eco">' + esc(op.eco) + "</div>";
    d.onclick = function(){ startOpening(op.id); };
    box.appendChild(d);
  });
}

async function startOpening(id){
  if(busy) return;
  manualEnd = null;
  modalDismissed = false;
  hideGameOverModal();
  reviewMode = false;
  busy = true;
  try{
    var res = await api("/api/new_game", {opening_id: id || "start"});
    currentOpening = (res.opening && res.opening.id) || "start";
    startFen = res.start_fen || START;
    moveHistory = (res.moves || []).map(function(m){
      return {fen:m.fen_before, san:m.san, uci:m.uci, from:m.from, to:m.to, by:"book", side:m.side, cls:{category:m.category, category_id:"book", accuracy:100, explanation:m.explanation}};
    });
    selectedSq = null; suggestion = null; pendingPromo = null;
    applyPos(res);
    lastPlayed = moveHistory.length ? moveHistory[moveHistory.length - 1] : null;
    $("openingName").textContent = res.opening ? (res.opening.tr + " · " + res.opening.eco) : "";
    renderOpenings($("openingSearch").value);
    renderBoard(); renderMoves(); renderSummary(); updateEval();
    resetClocks();
    if(moveHistory.length) clockStarted = true;
    startClockIfNeeded();
  }catch(e){ setStatus(e.message); busy = false; return; }
  busy = false;
  if(!boardState.game_over && boardState.turn !== userSide) await engineMove();
  else startClockIfNeeded();
}

async function loadFen(fen){
  manualEnd = null;
  modalDismissed = false;
  hideGameOverModal();
  var p = await api("/api/position", {fen: fen});
  startFen = p.fen; moveHistory = []; lastPlayed = null; selectedSq = null; suggestion = null; currentOpening = "start";
  $("openingName").textContent = "";
  applyPos(p); renderBoard(); renderMoves(); renderSummary(); updateEval();
}

async function newGame(){
  await startOpening(currentOpening || "start");
}

async function rebuild(){
  var cur = startFen;
  for(var i = 0; i < moveHistory.length; i++){
    var r = await api("/api/apply", {fen: cur, uci: moveHistory[i].uci, classify: false});
    cur = r.fen;
  }
  applyPos(await api("/api/position", {fen: cur}));
  lastPlayed = moveHistory.length ? moveHistory[moveHistory.length - 1] : null;
}

async function undo(){
  if(busy || !moveHistory.length) return;
  busy = true;
  try{
    moveHistory.pop();
    await rebuild();
    while(moveHistory.length && boardState.turn !== userSide && moveHistory[moveHistory.length - 1].by !== "book"){
      moveHistory.pop();
      await rebuild();
    }
    suggestion = null;
    renderBoard(); renderMoves(); renderSummary(); updateEval();
  }catch(e){ setStatus(e.message); }
  busy = false;
}

function pgnText(){
  var parts = startFen.split(" ");
  var startBlack = parts[1] === "b";
  var num = parseInt(parts[5] || "1", 10);
  var out = [];
  moveHistory.forEach(function(h, i){
    var whiteMove = startBlack ? (i % 2 === 1) : (i % 2 === 0);
    if(whiteMove) out.push(num + ".");
    else if(i === 0) out.push(num + "...");
    out.push(h.san);
    if(!whiteMove) num++;
  });
  if(boardState.game_over && boardState.result) out.push(boardState.result);
  var head = startFen !== START ? '[SetUp "1"]\n[FEN "' + startFen + '"]\n\n' : "";
  return head + out.join(" ");
}
async function copyText(t){
  try{ await navigator.clipboard.writeText(t); setStatus("Kopyalandı."); }
  catch(e){ window.prompt("Kopyala:", t); }
}

function applyThemes(){
  var shell = $("boardShell");
  BOARD_THEMES.forEach(function(t){ shell.classList.remove("bt-" + t.id); });
  shell.classList.add("bt-" + boardTheme);
  try{
    localStorage.setItem("customfish.boardTheme", boardTheme);
    localStorage.setItem("customfish.pieceTheme", pieceTheme);
  }catch(e){}
  renderBoard();
  renderThemePickers();
}
function renderThemePickers(){
  var bt = $("boardThemes"); bt.innerHTML = "";
  BOARD_THEMES.forEach(function(t){
    var el = document.createElement("button");
    el.type = "button";
    el.className = "theme" + (boardTheme === t.id ? " on" : "");
    var cells = "";
    for(var i = 0; i < 8; i++){
      var light = (Math.floor(i/4) + (i%4)) % 2 === 0;
      cells += '<span style="background:' + (light ? t.light : t.dark) + '"></span>';
    }
    el.innerHTML = '<div class="prev">' + cells + '</div><div class="cap">' + esc(themeLabel(t, "board")) + "</div>";
    el.onclick = function(){ boardTheme = t.id; applyThemes(); };
    bt.appendChild(el);
  });
  var pt = $("pieceThemes"); pt.innerHTML = "";
  PIECE_THEMES.forEach(function(t){
    var el = document.createElement("button");
    el.type = "button";
    el.className = "ptheme" + (pieceTheme === t.id ? " on" : "");
    el.innerHTML = '<div class="prow"><span>' + pieceSvg("N", t.id) + '</span><span>' + pieceSvg("q", t.id) + '</span><span>' + pieceSvg("K", t.id) + '</span></div><div class="cap">' + esc(themeLabel(t, "piece")) + "</div>";
    el.onclick = function(){ pieceTheme = t.id; applyThemes(); };
    pt.appendChild(el);
  });
}

function bindElo(){
  var r = $("eloRange"), n = $("eloNum");
  r.oninput = function(){ n.value = r.value; };
  n.onchange = function(){ n.value = elo(); r.value = n.value; };
  var p = $("presets");
  [100, 600, 1200, 1800, 2500, 3200, 3600].forEach(function(v){
    var b = document.createElement("button"); b.className = "preset"; b.textContent = v;
    b.onclick = function(){ n.value = v; r.value = v; };
    p.appendChild(b);
  });
}

function bindTabs(){
  document.querySelectorAll(".tabs button").forEach(function(btn){
    btn.onclick = function(){
      document.querySelectorAll(".tabs button").forEach(function(b){ b.classList.remove("on"); });
      document.querySelectorAll(".tabpane").forEach(function(p){ p.classList.remove("on"); });
      btn.classList.add("on");
      $("tab-" + btn.dataset.tab).classList.add("on");
    };
  });
}


function snapshotLive(){
  return {
    history: moveHistory.slice(),
    startFen: startFen,
    state: JSON.parse(JSON.stringify(boardState)),
    last: lastPlayed,
    opening: currentOpening,
    openingName: $("openingName").textContent
  };
}
async function positionAfterPly(ply, hist, baseFen){
  var cur = baseFen;
  for(var i=0;i<ply;i++){
    var r = await api("/api/apply", {fen: cur, uci: hist[i].uci, classify: false});
    cur = r.fen;
    hist[i].fen_after = r.fen;
  }
  return api("/api/position", {fen: cur});
}
async function showPly(ply){
  var hist = reviewSource || moveHistory;
  ply = Math.max(0, Math.min(hist.length, ply));
  reviewPly = ply;
  var base = reviewMode && liveSnapshot && reviewSource !== moveHistory ? (liveSnapshot.reviewStart || startFen) : startFen;
  if(reviewSource && reviewSource._startFen) base = reviewSource._startFen;
  var pos = await positionAfterPly(ply, hist, base);
  applyPos(pos);
  lastPlayed = ply > 0 ? hist[ply-1] : null;
  renderBoard();
  renderMoves();
  renderSummaryFor(hist);
  drawArrows();
  $("reviewLabel").textContent = reviewMode ? (t("review") + ": " + ply + " / " + hist.length) : "";
  if(ply > 0 && hist[ply-1].eval) setEval(hist[ply-1].eval);
  else updateEval();
}
function enterReview(ply, source, start){
  stopClock();
  if(!reviewMode){
    liveSnapshot = snapshotLive();
    liveSnapshot.reviewStart = startFen;
  }
  reviewMode = true;
  reviewSource = source || moveHistory;
  if(start) reviewSource._startFen = start;
  showPly(ply == null ? reviewSource.length : ply);
}
async function exitReview(){
  setTimeout(startClockIfNeeded, 0);
  reviewMode = false;
  reviewSource = null;
  arrowBest = null;
  drawArrows();
  if(liveSnapshot){
    moveHistory = liveSnapshot.history;
    startFen = liveSnapshot.startFen;
    boardState = liveSnapshot.state;
    lastPlayed = liveSnapshot.last;
    currentOpening = liveSnapshot.opening;
    $("openingName").textContent = liveSnapshot.openingName || "";
    liveSnapshot = null;
  }
  $("reviewLabel").textContent = "";
  renderBoard(); renderMoves(); renderSummary(); updateEval();
}
function renderSummaryFor(hist){
  var saved = moveHistory;
  moveHistory = hist;
  renderSummary();
  moveHistory = saved;
}
function squareCenterPct(name){
  var file = FILES.indexOf(name[0]);
  var rank = parseInt(name[1], 10);
  var col = flipped ? 7 - file : file;
  var row = flipped ? rank - 1 : 8 - rank;
  return {x: (col + 0.5) * 12.5, y: (row + 0.5) * 12.5};
}
function drawArrows(){
  var svg = $("arrowLayer");
  if(!svg) return;
  if(!arrowBest || !arrowBest.from || !arrowBest.to){ svg.innerHTML = ""; return; }
  var a = squareCenterPct(arrowBest.from);
  var b = squareCenterPct(arrowBest.to);
  svg.innerHTML = '<defs><marker id="arr" markerWidth="4" markerHeight="4" refX="2.2" refY="2" orient="auto"><path d="M0,0 L4,2 L0,4 z" fill="#e23b32"/></marker></defs>' +
    '<line x1="'+a.x+'" y1="'+a.y+'" x2="'+b.x+'" y2="'+b.y+'" stroke="#e23b32" stroke-width="1.6" stroke-linecap="round" marker-end="url(#arr)" opacity="0.9"/>';
}
function drawEvalGraph(series){
  var el = $("evalGraph");
  if(!el) return;
  if(!series || !series.length){ el.innerHTML = ""; return; }
  var w = 320, h = 54;
  var pts = series.map(function(e, i){
    var share = e.white_share == null ? 0.5 : e.white_share;
    var x = series.length === 1 ? 0 : (i / (series.length - 1)) * w;
    var y = (1 - share) * h;
    return x.toFixed(1) + "," + y.toFixed(1);
  }).join(" ");
  el.innerHTML = '<svg viewBox="0 0 '+w+' '+h+'" preserveAspectRatio="none"><rect width="'+w+'" height="'+h+'" fill="#2b2926"/><polyline points="'+pts+'" fill="none" stroke="#f0f0f0" stroke-width="2"/><line x1="0" y1="'+(h/2)+'" x2="'+w+'" y2="'+(h/2)+'" stroke="#666" stroke-dasharray="3 3"/></svg>';
}
async function analyzeReview(){
  var hist = reviewSource || moveHistory;
  if(!hist.length){ setStatus("Analiz edilecek hamle yok."); return; }
  setStatus("Oyun analiz ediliyor…");
  try{
    var payload = {moves: hist.map(function(h){ return {uci:h.uci, san:h.san, cls:h.cls, category_id: catIdOf(h.cls)}; }), start_fen: (reviewSource && reviewSource._startFen) || startFen, force: false};
    var res = await api("/api/analyze_game", payload);
    (res.moves || []).forEach(function(m, i){
      if(!hist[i]) return;
      hist[i].cls = m.cls;
      hist[i].eval = m.eval;
      hist[i].best = m.best;
      hist[i].san = m.san || hist[i].san;
    });
    evalSeries = res.evals || [];
    drawEvalGraph(evalSeries);
    if(!reviewMode) enterReview(reviewPly || hist.length, hist);
    else await showPly(reviewPly);
    var cur = hist[Math.max(0, reviewPly - 1)];
    arrowBest = cur && cur.best ? cur.best : null;
    drawArrows();
    setStatus("Analiz tamam. Beyaz " + (res.accuracy_white == null ? "—" : res.accuracy_white) + " · Siyah " + (res.accuracy_black == null ? "—" : res.accuracy_black));
  }catch(e){ setStatus(e.message); }
}
function accuracyOf(hist, side){
  var vals = [];
  hist.forEach(function(h){
    if((h.side || "white") !== side) return;
    if(h.cls && h.cls.accuracy != null) vals.push(Number(h.cls.accuracy));
    else if(catIdOf(h.cls) === "book") vals.push(100);
  });
  if(!vals.length) return null;
  return Math.round(vals.reduce(function(s,x){return s+x;},0) / vals.length * 10) / 10;
}
async function saveCurrentGame(){
  try{
    var res = await api("/api/saved_games", {
      name: ($("openingName").textContent || "Kayıtlı oyun"),
      opening_name: $("openingName").textContent || "Standart Başlangıç",
      opening_id: currentOpening,
      result: boardState.result || "*",
      elo: elo(),
      user_side: userSide,
      start_fen: startFen,
      priority: priority,
      accuracy_white: accuracyOf(moveHistory, "white"),
      accuracy_black: accuracyOf(moveHistory, "black"),
      pgn: pgnText(),
      moves: moveHistory.map(function(h){
        return {san:h.san, uci:h.uci, from:h.from, to:h.to, side:h.side, fen:h.fen, fen_after:h.fen_after, cls:h.cls, by:h.by};
      })
    });
    setStatus("Oyun kaydedildi.");
    loadSavedList();
  }catch(e){ setStatus(e.message); }
}
async function loadSavedList(){
  var box = $("savedList");
  if(!box) return;
  try{
    var games = [];
    try{
      var res = await api("/api/saved_games");
      games = res.games || [];
      mirrorSaved(games);
    }catch(err){
      games = readMirror();
    }
    if(!games.length){ box.innerHTML = t("noSaved"); return; }
    box.innerHTML = "";
    games.forEach(function(g){
      var d = document.createElement("div");
      d.className = "saved";
      d.innerHTML = "<b>" + esc(g.name || g.opening_name || t("game")) + "</b><div class='small'>" + esc(g.date || "") + " · " + esc(g.result || "*") + " · " + esc(g.move_count) + " " + t("movesWord") + " · " + t("accuracy") + " " + esc(g.accuracy_white == null ? "—" : g.accuracy_white) + " / " + esc(g.accuracy_black == null ? "—" : g.accuracy_black) + "</div>";
      var row = document.createElement("div"); row.className = "row";
      var b1 = document.createElement("button"); b1.textContent = t("inspect");
      b1.onclick = function(){ openSaved(g.id, true); };
      var b2 = document.createElement("button"); b2.textContent = t("downloadPgn");
      b2.onclick = function(){ downloadPgn(g.id); };
      var b3 = document.createElement("button"); b3.textContent = t("del");
      b3.onclick = function(){ deleteSaved(g.id); };
      row.appendChild(b1); row.appendChild(b2); row.appendChild(b3);
      d.appendChild(row);
      d.onclick = function(ev){ if(ev.target === d || ev.target.tagName === "B" || ev.target.className === "small") openSaved(g.id, false); };
      box.appendChild(d);
    });
  }catch(e){ box.textContent = e.message; }
}
async function openSaved(id, analyze){
  var g = null;
  try{
    var res = await api("/api/saved_games/" + id);
    g = res.game;
    try{
      var details = JSON.parse(localStorage.getItem("customfish.savedGameDetails") || "{}");
      details[id] = g;
      localStorage.setItem("customfish.savedGameDetails", JSON.stringify(details));
    }catch(e){}
  }catch(err){
    try{
      var cached = JSON.parse(localStorage.getItem("customfish.savedGameDetails") || "{}");
      g = cached[id];
    }catch(e){}
    if(!g) throw err;
  }
  var hist = (g.moves || []).map(function(m){
    return {fen:m.fen || m.fen_before, san:m.san, uci:m.uci, from:m.from, to:m.to, side:m.side, by:m.by || "saved", cls:m.cls, eval:m.eval, fen_after:m.fen_after};
  });
  enterReview(hist.length, hist, g.start_fen || START);
  if(analyze) await analyzeReview();
}
async function downloadPgn(id){
  var res = await api("/api/saved_games/" + id);
  var text = res.game.pgn || "";
  var blob = new Blob([text], {type:"text/plain"});
  var a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "customfish-" + id + ".pgn";
  a.click();
}
async function deleteSaved(id){
  var r = await fetch("/api/saved_games/" + id, {method:"DELETE"});
  var j = await r.json();
  if(!r.ok || j.ok === false) throw new Error(j.error || "Silinemedi");
  await loadSavedList();
}

function bindTimeControls(){
  renderTcPresets();
  try{
    var savedTc = JSON.parse(localStorage.getItem("customfish.timeControl") || "null");
    if(savedTc && savedTc.enabled) setTimeControl(savedTc.baseMin, savedTc.incSec, true, savedTc.label);
    else setTimeControl(0, 0, false, "unlimited");
  }catch(e){ setTimeControl(0, 0, false, "unlimited"); }
  $("tcCustom").onclick = function(){
    var m = parseFloat($("tcMin").value || "5");
    var inc = parseFloat($("tcInc").value || "0");
    if(isNaN(m)) m = 5; if(isNaN(inc)) inc = 0;
    m = Math.max(0.5, Math.min(180, m));
    inc = Math.max(0, Math.min(60, inc));
    $("tcMin").value = m; $("tcInc").value = inc;
    setTimeControl(m, inc, true, "custom");
  };
  $("statsReset").onclick = async function(){
    if(!window.confirm(t("resetConfirm"))) return;
    await api("/api/stats/reset", {});
    loadStats();
  };
  loadStats();
}


function accuracyText(side){
  var v = accuracyOf(moveHistory, side);
  return v == null ? "—" : String(v);
}
function showGameOverModal(winnerText, reasonText){
  var modal = $("gameOverModal");
  if(!modal) return;
  $("modalWinner").textContent = translateWinner(winnerText || "Berabere");
  $("modalReason").textContent = translateReason(reasonText || "");
  $("modalAccW").textContent = accuracyText("white");
  $("modalAccB").textContent = accuracyText("black");
  modal.classList.add("show");
  modal.setAttribute("aria-hidden", "false");
}
function hideGameOverModal(){
  var modal = $("gameOverModal");
  if(!modal) return;
  modal.classList.remove("show");
  modal.setAttribute("aria-hidden", "true");
}
function winnerFromState(){
  if(manualEnd) return {winner: manualEnd.winner_tr, reason: manualEnd.reason};
  var reason = boardState.reason || "";
  var status = boardState.status || "";
  if(reason === "checkmate" || status.indexOf("Şah Mat") === 0){
    var whiteWon = (boardState.result === "1-0") || status.indexOf("Beyaz kazandı") >= 0;
    return {winner: whiteWon ? "Beyaz Kazandı" : "Siyah Kazandı", reason: "Şah Mat"};
  }
  if(reason === "stalemate") return {winner: "Berabere", reason: "Pat"};
  if(reason === "repetition") return {winner: "Berabere", reason: "Üç Kez Konum Tekrarı"};
  if(reason === "fifty") return {winner: "Berabere", reason: "50 Hamle Kuralı"};
  if(reason === "insufficient") return {winner: "Berabere", reason: "Yetersiz Materyal"};
  if(boardState.game_over) return {winner: status || "Berabere", reason: status};
  return null;
}
function maybeShowGameOver(){
  if(reviewMode || modalDismissed) return;
  var info = winnerFromState();
  if(!info) return;
  stopClock();
  showGameOverModal(info.winner, info.reason);
  recordFinishedGame();
}
function markManualEnd(info){
  manualEnd = info;
  boardState.game_over = true;
  boardState.status = info.status || info.reason;
  boardState.result = info.result || boardState.result;
  boardState.reason = info.reason;
  modalDismissed = false;
  playSound("end");
  renderBoard();
  maybeShowGameOver();
}
async function resignGame(){
  if(manualEnd || boardState.game_over || reviewMode) return;
  try{
    var res = await api("/api/resign", {fen: boardState.fen, user_side: userSide});
    markManualEnd(res);
  }catch(e){ setStatus(e.message); }
}
async function offerDraw(){
  if(manualEnd || boardState.game_over || reviewMode) return;
  try{
    var engineColor = userSide === "white" ? "black" : "white";
    var res = await api("/api/offer_draw", {fen: boardState.fen, engine_color: engineColor, user_side: userSide, move_count: moveHistory.length});
    if(res.accepted){
      markManualEnd(res);
    }else{
      setStatus(res.message || "CustomFish beraberlik teklifini reddetti — oyun devam ediyor.");
    }
  }catch(e){ setStatus(e.message); }
}
function mirrorSaved(games){
  try{ localStorage.setItem("customfish.savedGames", JSON.stringify(games || [])); }catch(e){}
}
function readMirror(){
  try{ return JSON.parse(localStorage.getItem("customfish.savedGames") || "[]"); }catch(e){ return []; }
}


function tcCategory(base, inc, enabled){
  if(!enabled || (Number(base) <= 0 && Number(inc) <= 0)) return {mode:"unlimited", tr:"Süresiz", rated:false, total:0};
  var total = Number(base) * 60 + 40 * Number(inc);
  if(total < 180) return {mode:"bullet", tr:"Bullet", rated:true, total:total};
  if(total < 600) return {mode:"blitz", tr:"Blitz", rated:true, total:total};
  return {mode:"classical", tr:"Klasik", rated:true, total:total};
}
function formatClock(ms){
  if(!timeControl.enabled) return "∞";
  ms = Math.max(0, ms);
  var totalSec = ms / 1000;
  if(totalSec < 20){
    var s = totalSec.toFixed(1);
    var parts = s.split(".");
    var sec = parseInt(parts[0], 10);
    return "0:" + String(sec).padStart(2,"0") + "." + parts[1];
  }
  var secAll = Math.ceil(totalSec);
  var m = Math.floor(secAll / 60);
  var s2 = secAll % 60;
  return m + ":" + String(s2).padStart(2,"0");
}
function clockSideForBar(which){
  var topIsBlack = !flipped;
  if(which === "top") return topIsBlack ? "black" : "white";
  return topIsBlack ? "white" : "black";
}
function renderClocks(){
  ["top","bot"].forEach(function(which){
    var side = clockSideForBar(which);
    var bar = $(which === "top" ? "topClockBar" : "botClockBar");
    var timeEl = $(which === "top" ? "topClock" : "botClock");
    var nameEl = $(which === "top" ? "topClockName" : "botClockName");
    var eloEl = $(which === "top" ? "topEloBadge" : "botEloBadge");
    var isUser = side === userSide;
    nameEl.textContent = isUser ? t("you") : "CustomFish";
    var mode = timeControl.mode;
    var eloTxt = "";
    if(mode === "unlimited") eloTxt = t("unlimited");
    else if(isUser) eloTxt = modeLabel(mode) + " " + (playerRatings[mode] || 1200);
    else eloTxt = "ELO " + elo();
    eloEl.textContent = eloTxt;
    timeEl.textContent = formatClock(clocks[side]);
    bar.classList.toggle("active", timeControl.enabled && clockRunning && boardState.turn === side && !boardState.game_over && !manualEnd && !reviewMode);
    bar.classList.toggle("low", timeControl.enabled && clocks[side] <= 20000 && clocks[side] > 0);
  });
}
function stopClock(){
  clockRunning = false;
  if(clockTimer){ clearInterval(clockTimer); clockTimer = null; }
  renderClocks();
}
function tickClock(){
  if(!clockRunning || !timeControl.enabled || reviewMode || manualEnd || boardState.game_over){ renderClocks(); return; }
  var now = Date.now();
  var dt = now - clockLast;
  clockLast = now;
  var side = boardState.turn;
  var before = clocks[side];
  clocks[side] = Math.max(0, clocks[side] - dt);
  if(before > 20000 && clocks[side] <= 20000 && !warned20[side]){ warned20[side] = true; playSound("low"); }
  if(before > 10000 && clocks[side] <= 10000 && !warned10[side]){ warned10[side] = true; playSound("low"); }
  if(clocks[side] <= 0){
    stopClock();
    onFlag(side);
    return;
  }
  renderClocks();
}
function startClockIfNeeded(){
  if(!timeControl.enabled || reviewMode || manualEnd || boardState.game_over) { renderClocks(); return; }
  if(!clockStarted){
    if(moveHistory.length === 0) { renderClocks(); return; }
    clockStarted = true;
  }
  if(!clockRunning){
    clockRunning = true;
    clockLast = Date.now();
    if(clockTimer) clearInterval(clockTimer);
    clockTimer = setInterval(tickClock, 100);
  }
  renderClocks();
}
function addIncrement(side){
  if(!timeControl.enabled) return;
  clocks[side] += Number(timeControl.incSec) * 1000;
}
function resetClocks(){
  stopClock();
  clockStarted = false;
  var ms = timeControl.enabled ? Number(timeControl.baseMin) * 60 * 1000 : 0;
  clocks = {white: ms, black: ms};
  warned20 = {white:false, black:false};
  warned10 = {white:false, black:false};
  gameRecordId = "g" + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
  resultRecorded = false;
  lastEloBadge = "";
  if($("modalElo")) $("modalElo").textContent = "";
  renderClocks();
}
function setTimeControl(base, inc, enabled, presetId){
  var cat = tcCategory(base, inc, enabled);
  timeControl = {enabled: !!enabled && cat.mode !== "unlimited", baseMin: Number(base)||0, incSec: Number(inc)||0, mode: cat.mode, label: enabled && cat.mode !== "unlimited" ? (base + "+" + inc) : "Süresiz"};
  try{ localStorage.setItem("customfish.timeControl", JSON.stringify(timeControl)); }catch(e){}
  refreshTcLabel();
  document.querySelectorAll("#tcPresets button").forEach(function(b){ b.classList.toggle("on", b.dataset.tc === presetId); });
  resetClocks();
}

function refreshTcLabel(){
  if(!$("tcLabel")) return;
  if(timeControl.enabled){
    $("tcLabel").textContent = timeControl.label + " · " + modeLabel(timeControl.mode) + " ELO";
  }else{
    $("tcLabel").textContent = t("unlimited") + " · " + t("unrated");
  }
}

function renderTcPresets(){
  var box = $("tcPresets");
  if(!box) return;
  var presets = [
    {id:"unlimited", label:t("unlimited"), base:0, inc:0, enabled:false},
    {id:"1+0", label:"1+0", base:1, inc:0, enabled:true},
    {id:"1+1", label:"1+1", base:1, inc:1, enabled:true},
    {id:"2+1", label:"2+1", base:2, inc:1, enabled:true},
    {id:"3+0", label:"3+0", base:3, inc:0, enabled:true},
    {id:"3+2", label:"3+2", base:3, inc:2, enabled:true},
    {id:"5+0", label:"5+0", base:5, inc:0, enabled:true},
    {id:"5+1", label:"5+1", base:5, inc:1, enabled:true},
    {id:"5+3", label:"5+3", base:5, inc:3, enabled:true},
    {id:"10+0", label:"10+0", base:10, inc:0, enabled:true},
    {id:"15+10", label:"15+10", base:15, inc:10, enabled:true},
    {id:"30+0", label:"30+0", base:30, inc:0, enabled:true},
    {id:"30+20", label:"30+20", base:30, inc:20, enabled:true}
  ];
  box.innerHTML = "";
  presets.forEach(function(pr){
    var b = document.createElement("button");
    b.type = "button";
    b.dataset.tc = pr.id;
    b.textContent = pr.id === "unlimited" ? t("unlimited") : pr.label;
    var currentId = timeControl.enabled ? timeControl.label : "unlimited";
    if(currentId === pr.id || (pr.id !== "unlimited" && timeControl.enabled && (timeControl.baseMin + "+" + timeControl.incSec) === pr.id)) b.classList.add("on");
    if(pr.id === "unlimited" && !timeControl.enabled) b.classList.add("on");
    b.onclick = function(){ setTimeControl(pr.base, pr.inc, pr.enabled, pr.id); };
    box.appendChild(b);
  });
}
async function onFlag(side){
  if(manualEnd || boardState.game_over) return;
  try{
    var res = await api("/api/timeout", {fen: boardState.fen, flagged_side: side});
    markManualEnd(res);
  }catch(e){ setStatus(e.message); }
}
function playerCategoryCounts(){
  var counts = {};
  moveHistory.forEach(function(h){
    if((h.side || "white") !== userSide) return;
    var id = catIdOf(h.cls);
    if(!id || id === "auto") return;
    counts[id] = (counts[id] || 0) + 1;
  });
  return counts;
}
function outcomeResult(){
  if(manualEnd && manualEnd.result) return manualEnd.result;
  return boardState.result || "*";
}
async function recordFinishedGame(){
  if(resultRecorded) return;
  if(!(boardState.game_over || manualEnd)) return;
  if(reviewMode) return;
  resultRecorded = true;
  if(!gameRecordId) gameRecordId = "g" + Date.now().toString(36);
  try{
    var res = await api("/api/record_result", {
      game_id: gameRecordId,
      mode: timeControl.mode,
      base_min: timeControl.baseMin,
      inc_sec: timeControl.incSec,
      timed: timeControl.enabled,
      user_side: userSide,
      result: outcomeResult(),
      engine_elo: elo(),
      accuracy: accuracyOf(moveHistory, userSide),
      categories: playerCategoryCounts()
    });
    lastEloBadge = res.badge || "";
    var el = $("modalElo");
    if(el){
      el.textContent = translateEloBadge(lastEloBadge);
      el.className = "eloDelta" + (res.delta > 0 ? " up" : (res.delta < 0 ? " down" : ""));
    }
    if(res.mode && res.elo_after != null) playerRatings[res.mode] = res.elo_after;
    loadStats();
    renderClocks();
  }catch(e){ resultRecorded = false; }
}
function chartSvg(values){
  if(!values || !values.length) return '<div class="small" style="padding:12px">' + t("noRated") + '</div>';
  var w=320, h=110, min=Math.min.apply(null, values), max=Math.max.apply(null, values);
  if(min === max){ min -= 20; max += 20; }
  var pts = values.map(function(v,i){
    var x = values.length===1 ? w/2 : (i/(values.length-1))*w;
    var y = h - ((v-min)/(max-min))*(h-12) - 6;
    return x.toFixed(1)+","+y.toFixed(1);
  }).join(" ");
  return '<svg viewBox="0 0 '+w+' '+h+'" preserveAspectRatio="none"><polyline points="'+pts+'" fill="none" stroke="#81b64c" stroke-width="2.5"/></svg>';
}
async function loadStats(){
  try{
    var res = await api("/api/stats?mode=" + encodeURIComponent(statsFilter));
    var ratings = res.ratings || {};
    ["bullet","blitz","classical"].forEach(function(m){ if(ratings[m]) playerRatings[m] = ratings[m].elo; });
    var cards = $("eloCards");
    if(cards){
      cards.innerHTML = [["bullet", t("bullet")],["blitz", t("blitz")],["classical", t("classical")]].map(function(pair){
        var r = ratings[pair[0]] || {elo:1200, peak:1200, games:0, wins:0, draws:0, losses:0};
        return '<div class="eloCard"><span class="small">'+pair[1]+'</span><b>'+r.elo+'</b><div class="small">' + t("peak") + ' '+r.peak+'</div><div class="small">'+r.games+' ' + t("gamesWord") + ' · '+r.wins+'/'+r.draws+'/'+r.losses+'</div></div>';
      }).join("");
    }
    var cm = $("chartModes");
    if(cm){
      cm.innerHTML = "";
      [["bullet", t("bullet")],["blitz", t("blitz")],["classical", t("classical")]].forEach(function(pair){
        var b=document.createElement("button"); b.textContent=pair[1];
        if(chartMode===pair[0]) b.classList.add("active");
        b.onclick=function(){ chartMode=pair[0]; loadStats(); };
        cm.appendChild(b);
      });
    }
    if($("eloChart")) $("eloChart").innerHTML = chartSvg((res.history || {})[chartMode] || []);
    var ff = $("statsFilters");
    if(ff){
      ff.innerHTML = "";
      [["all", t("all")],["bullet", t("bullet")],["blitz", t("blitz")],["classical", t("classical")],["unlimited", t("unlimited")]].forEach(function(pair){
        var b=document.createElement("button"); b.textContent=pair[1];
        if(statsFilter===pair[0]) b.classList.add("active");
        b.onclick=function(){ statsFilter=pair[0]; loadStats(); };
        ff.appendChild(b);
      });
    }
    if($("statsMetrics")){
      $("statsMetrics").innerHTML = t("total") + " " + res.total + " · " + t("winPct") + " %" + res.win_pct + " · " + t("drawPct") + " %" + res.draw_pct + " · " + t("lossPct") + " %" + res.loss_pct +
        " · " + t("avgAcc") + " " + (res.avg_accuracy == null ? "—" : res.avg_accuracy) +
        " · " + t("streak") + " " + res.current_streak + " · " + t("bestStreak") + " " + res.best_streak;
    }
    if($("wdlBar")){
      $("wdlBar").innerHTML = '<span style="width:'+res.win_pct+'%;background:#81b64c"></span><span style="width:'+res.draw_pct+'%;background:#bab7b2"></span><span style="width:'+res.loss_pct+'%;background:#ca3431"></span>';
    }
    var tb = $("lifeCats");
    if(tb){
      var names = {}; ["brilliant","great","complex","book","best","excellent","good","inaccuracy","mistake","miss","blunder"].forEach(function(id){ names[id] = catLabel(id); });
      tb.innerHTML = (res.categories || []).map(function(c){
        return '<tr><td class="nm">'+(names[c.id]||c.id)+'</td><td class="ico"><span class="sumicon">'+badgeSvg(c.id, 24)+'</span></td><td class="cnt">'+c.count+'</td><td class="cnt">%'+c.pct+'</td></tr>';
      }).join("");
    }
    renderClocks();
  }catch(e){}
}

async function init(){
  bindElo(); bindTabs();
  try{
    boardTheme = localStorage.getItem("customfish.boardTheme") || "walnut";
    pieceTheme = localStorage.getItem("customfish.pieceTheme") || "classic";
  }catch(e){}
  if(!BOARD_THEMES.some(function(t){ return t.id === boardTheme; })) boardTheme = "walnut";
  if(!PIECE_THEMES.some(function(t){ return t.id === pieceTheme; })) pieceTheme = "classic";
  try{
    var meta = await api("/api/meta");
    catList = meta.categories || [];
    summaryOrder = meta.summary_order || [];
    var badge = $("engineBadge");
    if(meta.ok){ badge.textContent = t("enginePrefix") + ": " + meta.engine; badge.title = meta.engine_path || ""; }
    else { badge.textContent = t("engineMissing"); badge.classList.add("err"); setStatus(meta.error); }
  }catch(e){ setStatus(e.message); }
  try{
    var op = await api("/api/openings");
    openings = op.openings || [];
  }catch(e){ openings = []; }
  renderPriority();
  renderOpenings("");
  renderThemePickers();
  applyThemes();
  $("openingSearch").oninput = function(){ renderOpenings($("openingSearch").value); };
  $("newGame").onclick = function(){ if(reviewMode){ reviewMode=false; reviewSource=null; liveSnapshot=null; } startOpening("start"); };
  $("restartGame").onclick = function(){ if(reviewMode){ reviewMode=false; reviewSource=null; liveSnapshot=null; } startOpening(currentOpening || "start"); };
  $("saveGame").onclick = function(){ saveCurrentGame(); };
  $("resignBtn").onclick = function(){ resignGame(); };
  $("drawBtn").onclick = function(){ offerDraw(); };
  $("modalClose").onclick = function(){ modalDismissed = true; hideGameOverModal(); };
  $("modalAnalyze").onclick = function(){ modalDismissed = true; hideGameOverModal(); enterReview(moveHistory.length); analyzeReview(); };
  $("modalRematch").onclick = function(){ modalDismissed = true; hideGameOverModal(); startOpening(currentOpening || "start"); };
  $("modalMenu").onclick = function(){
    modalDismissed = true;
    hideGameOverModal();
    document.querySelectorAll(".tabs button").forEach(function(b){ b.classList.remove("on"); });
    document.querySelectorAll(".tabpane").forEach(function(pn){ pn.classList.remove("on"); });
    var oyunTab = document.querySelector('.tabs button[data-tab="oyun"]');
    if(oyunTab) oyunTab.classList.add("on");
    $("tab-oyun").classList.add("on");
    startOpening("start");
  };
  $("soundToggle").onclick = function(){ soundOn = !soundOn; try{ localStorage.setItem("customfish.sound", soundOn ? "1" : "0"); }catch(e){} setSoundButton(); unlockAudio(); };
  $("revStart").onclick = function(){ if(!reviewMode) enterReview(0); else showPly(0); };
  $("revPrev").onclick = function(){ if(!reviewMode) enterReview(Math.max(0, moveHistory.length - 1)); else showPly(reviewPly - 1); };
  $("revNext").onclick = function(){ if(!reviewMode) enterReview(moveHistory.length); else showPly(reviewPly + 1); };
  $("revEnd").onclick = function(){ var hist = reviewSource || moveHistory; if(!reviewMode) enterReview(hist.length); else showPly(hist.length); };
  $("reviewAnalyze").onclick = function(){ analyzeReview(); };
  $("backToLive").onclick = function(){ exitReview(); };
  document.addEventListener("keydown", function(ev){
    if(ev.key === "ArrowLeft"){ ev.preventDefault(); if(!reviewMode) enterReview(Math.max(0, moveHistory.length - 1)); else showPly(reviewPly - 1); }
    if(ev.key === "ArrowRight"){ ev.preventDefault(); var hist = reviewSource || moveHistory; if(!reviewMode) enterReview(hist.length); else showPly(reviewPly + 1); }
  });
  document.addEventListener("pointerdown", unlockAudio, {once:false});
  try{ soundOn = localStorage.getItem("customfish.sound") !== "0"; }catch(e){ soundOn = true; }
  setSoundButton();
  loadSavedList();
  bindTimeControls();
  bindLanguage();
  $("undo").onclick = undo;
  $("flip").onclick = function(){ flipped = !flipped; renderBoard(); updateEval(); };
  $("sideW").onclick = function(){ userSide = "white"; flipped = false; $("sideW").classList.add("active"); $("sideB").classList.remove("active"); startOpening(currentOpening || "start"); };
  $("sideB").onclick = function(){ userSide = "black"; flipped = true; $("sideB").classList.add("active"); $("sideW").classList.remove("active"); startOpening(currentOpening || "start"); };
  $("playEngine").onclick = function(){ engineMove(); };
  $("analyze").onclick = analyze;
  $("resetPrio").onclick = function(){ priority = ["auto"]; renderPriority(); };
  $("fenLoad").onclick = async function(){ try{ await loadFen($("fenIn").value.trim()); }catch(e){ setStatus("Geçersiz FEN"); } };
  $("fenCopy").onclick = function(){ copyText(boardState.fen); };
  $("pgnCopy").onclick = function(){ copyText(pgnText()); };
  var board = $("board");
  board.addEventListener("pointerdown", onPointerDown);
  board.addEventListener("pointermove", onPointerMove);
  board.addEventListener("pointerup", onPointerUp);
  board.addEventListener("pointercancel", function(){ drag = null; $("ghost").style.display = "none"; renderBoard(); });
  try{ await loadFen(START); }catch(e){ setStatus(e.message); }
}
init();
</script>
</body>
</html>
"""

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CustomFish web tahta uygulaması")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--stockfish", default=None)
    args = ap.parse_args(argv)
    if args.stockfish:
        import os
        os.environ["STOCKFISH_PATH"] = args.stockfish
    try:
        cf = get_engine()
        print("Motor: " + cf.name + "  (" + cf.path + ")")
    except StockfishNotFound as e:
        print(e, file=sys.stderr)
        print("Uygulama yine de açılacak; Stockfish kurulunca yeniden başlatın.", file=sys.stderr)
    httpd = None
    port = args.port
    for p in range(args.port, args.port + 10):
        try:
            httpd = ThreadingHTTPServer((args.host, p), Handler)
            port = p
            break
        except OSError:
            continue
    if httpd is None:
        print("Portlar dolu.", file=sys.stderr)
        return 1
    url = "http://" + args.host + ":" + str(port)
    print("CustomFish hazır: " + url + "   (kapatmak için Ctrl+C)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nKapatılıyor…")
    finally:
        httpd.server_close()
        if CF is not None:
            CF.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
