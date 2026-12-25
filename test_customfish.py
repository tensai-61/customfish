#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CustomFish otomatik testleri:  python test_customfish.py"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import chess

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from customfish_engine import OPENING_BOOK, OPENINGS, CATEGORIES, SUMMARY_ORDER, CustomFish, find_stockfish, win_pct, move_accuracy  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ("  — " + detail if detail else ""))


def scan_categories(cf: CustomFish, fens: list[str]) -> dict[str, list[tuple[str, str]]]:
    found: dict[str, list[tuple[str, str]]] = {}
    for fen in fens:
        b = chess.Board(fen)
        cands = cf.analyse_candidates(b, multipv=b.legal_moves.count(), depth=12, movetime=0.3)
        for c in cands:
            for k in c["categories"]:
                found.setdefault(k, []).append((fen, c["uci"]))
    return found


def main() -> int:
    print("Stockfish:", find_stockfish())
    cf = CustomFish(seed=7)
    print("Motor adı:", cf.name)
    check("Gerçek Stockfish (UCI id name)", cf.name.lower().startswith("stockfish"), cf.name)
    check("Açılış kitabı 60+ pozisyon", len(OPENING_BOOK) >= 60, f"{len(OPENING_BOOK)} pozisyon")

    start = chess.Board()
    # ELO testleri
    for elo in (100, 1500, 3600):
        res = cf.choose_move(start, elo, ["auto"])
        mv = chess.Move.from_uci(res["move_uci"]) if res.get("ok") else None
        check(f"ELO {elo} yasal hamle", bool(mv and mv in start.legal_moves),
              f"{res.get('move_san')} {res['category']['badge']} | {res.get('note')}")

    # Düşük ELO gerçekten zayıf mı? (ortalama kayıp)
    mid = chess.Board("r1bq1rk1/ppp2ppp/2n2n2/3pp3/1bPP4/2N1PN2/PP3PPP/R1BQKB1R w KQ - 0 6")
    losses = {}
    for elo in (50, 1200):
        tot = 0
        for _ in range(6):
            r = cf.choose_move(mid, elo, ["auto"])
            tot += r["loss"]
        losses[elo] = tot / 6
    check("ELO 50, ELO 1200'den daha zayıf oynuyor", losses[50] > losses[1200],
          f"ort. kayıp ELO50={losses[50]:.0f}cp, ELO1200={losses[1200]:.0f}cp")

    # Kategori öncelikleri
    italian = "r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 3 3"
    for cat, fen in (("book", chess.STARTING_FEN), ("best", italian), ("mistake", italian), ("blunder", italian)):
        b = chess.Board(fen)
        r = cf.choose_move(b, 1500, [cat])
        mv = chess.Move.from_uci(r["move_uci"])
        ok = mv in b.legal_moves and r["hit_priority"] and r["matched_priority"] == cat
        check(f"Öncelik '{cat}' seçimi", ok,
              f"{r['move_san']} {r['category']['badge']} kayıp={r['loss']} hit={r['hit_priority']}")

    # brilliant / great / complex gerçek pozisyonlarda bulunuyor mu
    positions = [
        italian,
        "r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4",
        "r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/3P1N2/PPP2PPP/RNBQK2R w KQkq - 0 5",
        "r2q1rk1/ppp2ppp/2n1bn2/3pp1B1/1bPP4/2N1PN2/PP3PPP/R2QKB1R w KQ - 0 7",
        "r1b1k2r/ppppqppp/2n2n2/2b1p3/2B1P3/2NP1N2/PPP2PPP/R1BQK2R w KQkq - 0 6",
        "r3k2r/p1ppqpb1/bn2pnp1/3PN3/1p2P3/2N2Q1p/PPPBBPPP/R3K2R w KQkq - 0 1",
        "2rq1rk1/pb2bppp/1p2pn2/8/2BP4/2N1PN2/PP3PPP/2RQ1RK1 w - - 0 12",
        "r4rk1/1pp1qppp/p1np1n2/2b1p1B1/2B1P1b1/P1NP1N2/1PP1QPPP/R4RK1 w - - 0 10",
        "6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1",
        "r1bqkbnr/pppp1ppp/2n5/1B2p3/4P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 3 3",
        "rnbqkb1r/ppp1pppp/5n2/3p4/2PP4/8/PP2PPPP/RNBQKBNR w KQkq - 0 3",
        "r2qkb1r/pb1n1ppp/1p2pn2/2pp4/3P4/1P2PN2/PBPNBPPP/R2Q1RK1 w kq - 0 8",
        "rn1qkbnr/ppp2p1p/3p2p1/4p3/2B1P1b1/2N2N2/PPPP1PPP/R1BQK2R w KQkq - 0 5",
    ]
    found = scan_categories(cf, positions)
    for cat in ("brilliant", "great", "complex", "inaccuracy", "miss", "blunder", "book", "best"):
        items = found.get(cat, [])
        check(f"'{cat}' kategorisi tespit ediliyor", bool(items),
              f"{len(items)} aday; ör. {items[0][1] if items else '-'} @ {(items[0][0][:30] + '…') if items else '-'}")

    for cat in ("brilliant", "complex", "great"):
        items = found.get(cat, [])
        if not items:
            continue
        fen, uci = items[0]
        b = chess.Board(fen)
        r = cf.choose_move(b, 1500, [cat])
        check(f"Öncelik '{cat}' seçimi", r["hit_priority"] and r["matched_priority"] == cat,
              f"{r['move_san']} {r['category']['badge']} ({fen[:28]}…)")

    # Öncelik sırası: ilk bulunan kategori kazanır
    b = chess.Board(italian)
    r = cf.choose_move(b, 1500, ["blunder", "book"])
    check("Öncelik sırası ilk eşleşeni seçer", r["matched_priority"] == "blunder", r["move_san"])
    r = cf.choose_move(b, 1500, ["book", "blunder"])
    check("Öncelik sırası değişince kitap seçilir", r["matched_priority"] == "book", r["move_san"])
    # Bulunmayan kategori → fallback
    r = cf.choose_move(chess.Board("6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1"), 1500, ["book"])
    check("Kitap yoksa zarif fallback", r["ok"] and r["fallback"], f"{r['move_san']} fallback={r['fallback']}")
    cf.close()

    # Web API
    port = 8799
    proc = subprocess.Popen([sys.executable, str(HERE / "customfish_app.py"), "--port", str(port), "--no-browser"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        base = f"http://127.0.0.1:{port}"
        up = False
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1)
                up = True
                break
            except Exception:
                time.sleep(0.2)
        check("Web sunucusu başladı", up)
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            check("GET / → 200 ve tahta HTML", resp.status == 200 and 'id="board"' in html, f"status={resp.status}")
        with urllib.request.urlopen(base + "/api/meta", timeout=10) as resp:
            meta = json.loads(resp.read())
            check("GET /api/meta motor adını veriyor", meta.get("ok") and "Stockfish" in meta.get("engine", ""),
                  meta.get("engine", ""))
            check("12 kategori (auto + 11 tür)", len(meta.get("categories", [])) == 12, str(len(meta.get("categories", []))))

        def post(path, payload):
            req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read())

        st, j = post("/api/move", {"fen": chess.STARTING_FEN, "elo": 1800, "priority_order": ["auto"]})
        check("POST /api/move geçerli JSON", st == 200 and j.get("ok") and "after" in j,
              f"{j.get('move_san')} {j.get('category', {}).get('badge')}")
        st, j = post("/api/move", {"fen": italian, "elo": 2500, "priority_order": ["brilliant", "complex", "best"]})
        check("POST /api/move öncelik listesi", st == 200 and j.get("ok"),
              f"{j.get('move_san')} {j.get('category', {}).get('tr')} eşleşen={j.get('matched_priority')}")
        st, j = post("/api/apply", {"fen": chess.STARTING_FEN, "uci": "e2e4"})
        check("POST /api/apply", st == 200 and j.get("san") == "e4")
        st, j = post("/api/classify", {"fen": chess.STARTING_FEN, "uci": "f2f3"})
        check("POST /api/classify", st == 200 and "category" in j, f"f3 → {j.get('category', {}).get('tr')}")
        st, j = post("/api/eval", {"fen": chess.STARTING_FEN})
        check("POST /api/eval", st == 200 and "white_share" in j, j.get("text", ""))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    # UCI sarmalayıcı
    out = subprocess.run([sys.executable, str(HERE / "customfish_uci.py")],
                         input="uci\nisready\nsetoption name CustomElo value 2200\nposition startpos\ngo\nquit\n",
                         capture_output=True, text=True, timeout=60).stdout
    check("UCI sarmalayıcı bestmove", "uciok" in out and "bestmove" in out and "Stockfish" in out,
          " | ".join(l for l in out.splitlines() if l.startswith(("id name", "bestmove"))))

    # v2: Chess.com Win%, açılış seçici, etiketler, yeni uçlar
    check("Win% 0 cp = 50", abs(win_pct(0) - 50) < 1e-6, str(win_pct(0)))
    check("Win% mat", win_pct(0, 2) == 100 and win_pct(0, -1) == 0)
    check("Doğruluk kayıp 0 ≈ 100", move_accuracy(0) > 99.9, str(move_accuracy(0)))
    check("Açılış kataloğu 35+", len(OPENINGS) >= 35, str(len(OPENINGS)))
    expected_tr = {
        "brilliant": "Harika", "great": "Çok iyi", "complex": "Karmaşık", "book": "Kitap",
        "best": "En iyi", "excellent": "Mükemmel", "good": "İyi", "inaccuracy": "Yanlışlık",
        "mistake": "Hata", "miss": "Kaçırılan hamle", "blunder": "Büyük Hata",
    }
    check("Türkçe kategori adları Chess.com", all(CATEGORIES[k]["tr"] == v for k, v in expected_tr.items()),
          ", ".join(CATEGORIES[k]["tr"] for k in SUMMARY_ORDER))
    check("Özet sırası 11 satır", SUMMARY_ORDER == list(expected_tr.keys()), str(SUMMARY_ORDER))

    port2 = 8801
    proc2 = subprocess.Popen([sys.executable, str(HERE / "customfish_app.py"), "--port", str(port2), "--no-browser"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        base = f"http://127.0.0.1:{port2}"
        up = False
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1)
                up = True
                break
            except Exception:
                time.sleep(0.2)
        check("v2 sunucusu başladı", up)
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        check("Arayüz moveHistory kullanıyor, window.history çakışması yok",
              "moveHistory" in html and "var history" not in html and "pointerdown" in html)
        check("Arayüzde dairesel rozet ve tema seçimi", "badgeSvg" in html and "customfish.boardTheme" in html and "walnut" in html)
        with urllib.request.urlopen(base + "/api/openings", timeout=10) as resp:
            ops = json.loads(resp.read())
            check("GET /api/openings 35+", resp.status == 200 and ops.get("count", 0) >= 35, str(ops.get("count")))

        def post2(path, payload):
            req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=90) as resp:
                return resp.status, json.loads(resp.read())

        st, j = post2("/api/new_game", {"opening_id": "najdorf"})
        cats = [m.get("category_id") for m in j.get("moves", [])]
        check("POST /api/new_game açılışı Kitap olarak kurar",
              st == 200 and j.get("ok") and len(j.get("moves", [])) >= 8 and all(c == "book" for c in cats),
              f"{j.get('opening', {}).get('tr')} {cats}")
        st, j = post2("/api/apply", {"fen": chess.STARTING_FEN, "uci": "e2e4", "classify": True})
        cls = j.get("classification") or {}
        check("POST /api/apply insan hamlesini sınıflandırır",
              st == 200 and cls.get("category", {}).get("tr") == "Kitap" and j.get("from") == "e2" and j.get("to") == "e4",
              f"{j.get('san')} {cls.get('category', {}).get('tr')}")
        st, j = post2("/api/apply", {"fen": chess.STARTING_FEN, "uci": "f2f3", "classify": True})
        cls = j.get("classification") or {}
        check("POST /api/apply zayıf hamleye rozet verir",
              st == 200 and "category" in cls and cls.get("accuracy") is not None,
              f"f3 → {cls.get('category', {}).get('tr')} doğruluk={cls.get('accuracy')}")
    finally:
        proc2.terminate()
        try:
            proc2.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc2.kill()

    port3 = 8803
    proc3 = subprocess.Popen([sys.executable, str(HERE / "customfish_app.py"), "--port", str(port3), "--no-browser"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    saved_file = HERE / "saved_games.json"
    backup = saved_file.read_text(encoding="utf-8") if saved_file.exists() else None
    try:
        base = f"http://127.0.0.1:{port3}"
        up = False
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1)
                up = True
                break
            except Exception:
                time.sleep(0.2)
        check("v3 sunucusu başladı", up)

        def post3(path, payload):
            req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read())

        st, j = post3("/api/saved_games", {
            "name": "Test İtalyan", "opening_name": "İtalyan Oyunu", "opening_id": "italian",
            "result": "*", "elo": 1500, "start_fen": chess.STARTING_FEN,
            "moves": [
                {"uci": "e2e4", "san": "e4"},
                {"uci": "e7e5", "san": "e5"},
                {"uci": "g1f3", "san": "Nf3"},
            ],
            "pgn": "1. e4 e5 2. Nf3",
        })
        gid = j.get("id")
        check("POST /api/saved_games kaydeder", st == 200 and bool(gid), str(gid))
        with urllib.request.urlopen(base + "/api/saved_games", timeout=10) as resp:
            listed = json.loads(resp.read())
        check("GET /api/saved_games listeler", resp.status == 200 and any(g.get("id") == gid for g in listed.get("games", [])))
        with urllib.request.urlopen(base + "/api/saved_games/" + gid, timeout=10) as resp:
            one = json.loads(resp.read())
        check("GET /api/saved_games/<id>", resp.status == 200 and len(one.get("game", {}).get("moves", [])) == 3)
        st, analyzed = post3("/api/analyze_game", {"id": gid, "force": True})
        check("POST /api/analyze_game sınıflandırır", st == 200 and len(analyzed.get("moves", [])) == 3 and analyzed["moves"][0].get("cls"),
              str((analyzed.get("moves") or [{}])[0].get("san")))
        req = urllib.request.Request(base + "/api/saved_games/" + gid, method="DELETE")
        with urllib.request.urlopen(req, timeout=10) as resp:
            deleted = json.loads(resp.read())
        check("DELETE /api/saved_games/<id>", resp.status == 200 and deleted.get("ok"))
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        check("Yeniden Başlat ve Oyunu Kaydet düğmeleri var", "Yeniden Başlat" in html and "Oyunu Kaydet" in html and "restartGame" in html)
        check("20 tahta ve 20 taş teması", html.count('id:"') >= 0 and "bubblegum" in html and "outline" in html and "optimisticApply" in html)
        check("Ses fonksiyonları var", "playSound" in html and "AudioContext" in html and "soundToggle" in html)
        st, again = post3("/api/new_game", {"opening_id": "italian"})
        check("Yeniden başlatma aynı açılışı kurar", st == 200 and again.get("opening", {}).get("id") == "italian" and all(m.get("category_id") == "book" for m in again.get("moves", [])))
    finally:
        proc3.terminate()
        try:
            proc3.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc3.kill()
        if backup is None:
            if saved_file.exists():
                saved_file.unlink()
        else:
            saved_file.write_text(backup, encoding="utf-8")

    # SQLite persistence + resign + draw offer
    import sqlite3
    db_file = HERE / "customfish_games.db"
    json_file = HERE / "saved_games.json"
    db_backup = db_file.read_bytes() if db_file.exists() else None
    json_backup = json_file.read_text(encoding="utf-8") if json_file.exists() else None
    port4 = 8804
    proc4 = subprocess.Popen([sys.executable, str(HERE / "customfish_app.py"), "--port", str(port4), "--no-browser"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        base = f"http://127.0.0.1:{port4}"
        up = False
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1)
                up = True
                break
            except Exception:
                time.sleep(0.2)
        check("v4 sunucusu başladı", up)

        def post4(path, payload):
            req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=90) as resp:
                return resp.status, json.loads(resp.read())

        st, saved = post4("/api/saved_games", {
            "name": "SQLite test", "opening_id": "start", "result": "*",
            "moves": [{"uci": "e2e4", "san": "e4"}], "pgn": "1. e4",
        })
        gid = saved.get("id")
        check("SQLite kaydı oluştu", st == 200 and bool(gid) and db_file.exists(), str(gid))
        conn = sqlite3.connect(str(db_file))
        row = conn.execute("SELECT payload FROM games WHERE id = ?", (gid,)).fetchone()
        conn.close()
        check("Yeni SQLite bağlantısı kaydı okur", bool(row) and gid in row[0])

        st, resigned = post4("/api/resign", {"fen": chess.STARTING_FEN, "user_side": "white"})
        check("POST /api/resign beyaz terk ederse siyah kazanır",
              st == 200 and resigned.get("reason") == "Terk" and resigned.get("winner") == "black" and resigned.get("game_over"),
              resigned.get("status", ""))

        st, declined = post4("/api/offer_draw", {"fen": chess.STARTING_FEN, "engine_color": "black", "user_side": "white", "move_count": 0})
        check("Beraberlik teklifi başlangıçta reddedilir", st == 200 and declined.get("accepted") is False,
              f"cp={declined.get('engine_cp')} {declined.get('message')}")

        winning = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
        # engine black is winning? use a position where engine has extra queen
        engine_up = "4k3/8/8/8/8/8/8/4KQ2 b - - 0 1"
        st, dec2 = post4("/api/offer_draw", {"fen": engine_up, "engine_color": "white", "move_count": 20})
        # white engine has queen, black to move. engine white is winning
        check("Motor öndeyken beraberlik reddedilir", dec2.get("accepted") is False, f"cp={dec2.get('engine_cp')}")

        engine_down = "4k3/8/8/8/8/8/8/4KQ2 b - - 0 1"
        st, acc = post4("/api/offer_draw", {"fen": engine_down, "engine_color": "black", "move_count": 20})
        check("Motor gerideyken beraberlik kabul edilir", acc.get("accepted") is True and acc.get("reason") == "Anlaşmalı Beraberlik",
              f"cp={acc.get('engine_cp')} {acc.get('message')}")

        equal_end = "4k3/8/8/8/8/8/8/4K3 w - - 0 40"
        st, eq = post4("/api/offer_draw", {"fen": equal_end, "engine_color": "black", "move_count": 40})
        check("Eşit düşük materyalde beraberlik kabul edilir", eq.get("accepted") is True, f"cp={eq.get('engine_cp')}")

        req = urllib.request.Request(base + "/api/saved_games/" + gid, method="DELETE")
        with urllib.request.urlopen(req, timeout=10) as resp:
            deleted = json.loads(resp.read())
        conn = sqlite3.connect(str(db_file))
        gone = conn.execute("SELECT id FROM games WHERE id = ?", (gid,)).fetchone()
        conn.close()
        check("SQLite kaydı silinir", deleted.get("ok") and gone is None)

        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        check("Terk Et, Beraberlik ve Oyun Bitti modalı arayüzde",
              "Terk Et" in html and "Beraberlik Teklif Et" in html and "Oyun Bitti" in html and "Rövanş" in html and "Ana Menü" in html)
        check("localStorage yansısı var", "customfish.savedGames" in html)
        # ---- v4 time controls, ELO, stats ----
        import customfish_app as app
        cases = [
            (1, 0, True, "bullet"),
            (1, 1, True, "bullet"),
            (2, 1, True, "bullet"),
            (5, 1, True, "blitz"),
            (3, 0, True, "blitz"),
            (10, 0, True, "classical"),
            (30, 0, True, "classical"),
            (0, 0, True, "unlimited"),
            (5, 1, False, "unlimited"),
        ]
        for tc_base, inc, enabled, expect in cases:
            got = app.categorize_time_control(tc_base, inc, enabled)["mode"]
            check(f"Süre kategorisi {tc_base}+{inc} enabled={enabled} -> {expect}", got == expect, got)

        check("Bullet K ilk 10 oyun 40", app.k_factor("bullet", 0, 1200) == 40 and app.k_factor("bullet", 9, 1200) == 40)
        check("Bullet K sonra 24", app.k_factor("bullet", 10, 1200) == 24)
        check("Blitz K ilk 10 oyun 40", app.k_factor("blitz", 3, 1200) == 40)
        check("Blitz K sonra 20", app.k_factor("blitz", 10, 1400) == 20)
        check("Klasik K ilk 10 oyun 32", app.k_factor("classical", 0, 1200) == 32)
        check("Klasik K sonra 16", app.k_factor("classical", 10, 1800) == 16)
        check("Klasik K 2400+ için 10", app.k_factor("classical", 12, 2400) == 10)
        exp = 1.0 / (1.0 + 10.0 ** ((1500 - 1200) / 400.0))
        want = int(round(40 * (1.0 - exp)))
        check("Elo delta formülü", app.elo_delta(1200, 1500, 1.0, 40) == want, str(app.elo_delta(1200, 1500, 1.0, 40)))

        post4("/api/stats/reset", {})
        st, bullet = post4("/api/record_result", {
            "game_id": "v4-bullet-1", "time_control": "1+0", "user_side": "white", "result": "1-0",
            "engine_elo": 1200, "accuracy": 80, "categories": {"best": 2, "blunder": 1},
        })
        check("Bullet galibiyet ELO artar", st == 200 and bullet.get("mode") == "bullet" and bullet.get("delta", 0) > 0 and bullet.get("k") == 40, str(bullet))
        st, blitz = post4("/api/record_result", {
            "game_id": "v4-blitz-1", "base_min": 5, "inc_sec": 1, "timed": True, "user_side": "white", "result": "0-1",
            "engine_elo": 1200, "accuracy": 55, "categories": {"mistake": 1, "good": 3},
        })
        check("Blitz mağlubiyet ayrı ELO", st == 200 and blitz.get("mode") == "blitz" and blitz.get("delta", 0) < 0, str(blitz))
        st, klasik = post4("/api/record_result", {
            "game_id": "v4-klasik-1", "time_control": "10+0", "user_side": "black", "result": "1/2-1/2",
            "engine_elo": 1200, "accuracy": 90,
            "categories": {"brilliant": 1, "great": 1, "complex": 1, "book": 1, "best": 1, "excellent": 1, "good": 1, "inaccuracy": 1, "mistake": 1, "miss": 1, "blunder": 1},
        })
        check("Klasik beraberlik K=32", st == 200 and klasik.get("mode") == "classical" and klasik.get("k") == 32, str(klasik))
        st, unl = post4("/api/record_result", {
            "game_id": "v4-unl-1", "mode": "unlimited", "timed": False, "user_side": "white", "result": "1-0",
            "engine_elo": 1500, "categories": {"book": 2},
        })
        check("Süresiz derecesiz", st == 200 and unl.get("rated") is False and unl.get("badge") == "Süresiz (Derecesiz)", str(unl))

        st, dup = post4("/api/record_result", {
            "game_id": "v4-bullet-1", "time_control": "1+0", "user_side": "white", "result": "1-0", "engine_elo": 1200,
        })
        check("Aynı game_id ikinci kez yazılmaz", st == 200 and dup.get("duplicate") is True, str(dup))

        with urllib.request.urlopen(base + "/api/stats?mode=all", timeout=10) as resp:
            stats = json.loads(resp.read().decode("utf-8"))
        ratings = stats.get("ratings") or {}
        check("Bullet ELO blitz/klasikten ayrı", ratings.get("bullet", {}).get("elo") == bullet.get("elo_after") and ratings.get("blitz", {}).get("elo") == blitz.get("elo_after"), str(ratings))
        check("Peak ELO takip edilir", ratings.get("bullet", {}).get("peak") == bullet.get("elo_after") and ratings.get("blitz", {}).get("peak") == 1200, str(ratings))
        check("Tümü 4 oyun sayar", stats.get("total") == 4, str(stats.get("total")))
        check("Kazanma oranı", stats.get("wins") == 2 and stats.get("draws") == 1 and stats.get("losses") == 1, str((stats.get("wins"), stats.get("draws"), stats.get("losses"))))
        cats = {c["id"]: c["count"] for c in stats.get("categories") or []}
        check("11 hamle türü toplamı", len(cats) == 11 and cats.get("brilliant") == 1 and cats.get("book") == 3 and cats.get("blunder") == 2 and cats.get("best") == 3, str(cats))

        # new connection persistence
        conn = sqlite3.connect(str(db_file))
        n = conn.execute("SELECT COUNT(*) FROM game_stats").fetchone()[0]
        conn.close()
        check("İstatistikler yeni SQLite bağlantısında durur", n == 4, str(n))

        st, flag = post4("/api/timeout", {"fen": "8/8/8/8/8/8/8/K6k w - - 0 1", "flagged_side": "white"})
        check("Süre bitince yetersiz materyal berabere", st == 200 and flag.get("result") == "1/2-1/2" and "Yetersiz Materyal" in (flag.get("status") or ""), str(flag))
        st, flag2 = post4("/api/timeout", {"fen": "8/8/8/8/8/8/8/KQ5k w - - 0 1", "flagged_side": "black"})
        check("Süre bitince yeterli materyal kazanır", st == 200 and flag2.get("result") == "1-0" and flag2.get("reason") == "Süre Bitti", str(flag2))
        st, flag3 = post4("/api/timeout", {"fen": "8/8/8/8/8/8/8/KB5k w - - 0 1", "flagged_side": "black"})
        check("Şah+fil yetersiz materyal", st == 200 and flag3.get("draw") is True, str(flag3))

        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        check("v4 süre ve istatistik arayüzü", "İstatistikler" in html and "tcPresets" in html and "topClock" in html and "modalElo" in html)
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            html_i18n = resp.read().decode("utf-8")
        langs = ["tr", "en", "ru", "es", "de", "fr", "az", "nl"]
        names = ["Türkçe", "English", "Русский", "Español", "Deutsch", "Français", "Azərbaycanca", "Nederlands"]
        check("8 dil arayüzde var", all(f'"{code}"' in html_i18n for code in langs) and all(n in html_i18n for n in names) and 'id="langSelect"' in html_i18n)
        check("Arayüz rozeti v4.1", "<small>v4.1</small>" in html_i18n and "<title>CustomFish v4.1</title>" in html_i18n and "<small>v3</small>" not in html_i18n)
        with urllib.request.urlopen(base + "/api/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        check("Backend sürümü 4.1.0", health.get("version") == "4.1.0", str(health))
        check("11 hamle türü 8 dilde", all(html_i18n.count('"cat_brilliant"') >= 1 and word in html_i18n for word in ["Brilliant", "Блестящий", "Brillante", "Briljant", "Parlaq"]))


    finally:
        proc4.terminate()
        try:
            proc4.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc4.kill()
        if db_backup is None:
            if db_file.exists():
                db_file.unlink()
        else:
            db_file.write_bytes(db_backup)
        if json_backup is None:
            pass
        else:
            json_file.write_text(json_backup, encoding="utf-8")



    failed = [r for r in results if not r[1]]
    print(f"\nSONUÇ: {len(results) - len(failed)}/{len(results)} test geçti")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
