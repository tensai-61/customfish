#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CustomFish UCI sarmalayıcı — Arena, CuteChess, En Croissant gibi arayüzlere motor olarak eklenir.

Seçenekler:
    setoption name CustomElo value 1500
    setoption name MovePriority value brilliant,complex,great,best
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chess  # noqa: E402
from customfish_engine import CustomFish, StockfishNotFound, clamp_elo, normalize_priority  # noqa: E402


def main() -> int:
    board = chess.Board()
    elo = 1500
    priority = ["auto"]
    cf: CustomFish | None = None

    def engine() -> CustomFish:
        nonlocal cf
        if cf is None:
            cf = CustomFish()
        return cf

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0]
        if cmd == "uci":
            try:
                name = engine().name
            except StockfishNotFound as e:
                print(f"info string {e}", flush=True)
                name = "Stockfish bulunamadı"
            print(f"id name CustomFish ({name})", flush=True)
            print("id author WTS STUDIOS", flush=True)
            print("option name CustomElo type spin default 1500 min 1 max 3600", flush=True)
            print("option name MovePriority type string default auto", flush=True)
            print("uciok", flush=True)
        elif cmd == "isready":
            try:
                engine()
            except StockfishNotFound as e:
                print(f"info string {e}", flush=True)
            print("readyok", flush=True)
        elif cmd == "ucinewgame":
            board = chess.Board()
        elif cmd == "setoption":
            # setoption name <ad> [value <değer>]
            if "name" not in parts:
                continue
            i = parts.index("name")
            rest = parts[i + 1:]
            if "value" in rest:
                j = rest.index("value")
                opt = " ".join(rest[:j]).lower()
                val = " ".join(rest[j + 1:])
            else:
                opt = " ".join(rest).lower()
                val = ""
            if opt == "customelo":
                elo = clamp_elo(val)
            elif opt == "movepriority":
                priority = normalize_priority(val)
        elif cmd == "position":
            try:
                if len(parts) >= 2 and parts[1] == "startpos":
                    board = chess.Board()
                    idx = 2
                elif len(parts) >= 2 and parts[1] == "fen":
                    fen_parts = parts[2:8]
                    board = chess.Board(" ".join(fen_parts))
                    idx = 8
                else:
                    continue
                if idx < len(parts) and parts[idx] == "moves":
                    for mv in parts[idx + 1:]:
                        board.push_uci(mv)
            except ValueError as e:
                print(f"info string geçersiz pozisyon: {e}", flush=True)
        elif cmd == "go":
            try:
                res = engine().choose_move(board, elo, priority)
            except StockfishNotFound as e:
                print(f"info string {e}", flush=True)
                print("bestmove 0000", flush=True)
                continue
            if not res.get("ok"):
                print("bestmove 0000", flush=True)
                continue
            cat = res["category"]
            ev = res["eval"]
            score = f"mate {ev['mate']}" if ev.get("mate") else f"cp {ev['cp']}"
            print(f"info score {score} string {res['move_san']} {cat['badge']} {cat['tr']} | {res['note']}", flush=True)
            print(f"bestmove {res['move_uci']}", flush=True)
        elif cmd == "stop":
            pass
        elif cmd == "quit":
            break
        elif cmd == "d":
            print(board, flush=True)
            print(f"FEN: {board.fen()}", flush=True)
    if cf is not None:
        cf.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
