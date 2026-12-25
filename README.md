# CustomFish v4.1.0

**Custom-strength chess engine & local analysis studio powered by official Stockfish 19.**
Built by **WTS STUDIOS** (`tensai-61`).

CustomFish wraps the official Stockfish engine with a 1–3600 ELO strength scaler, a move-priority system, and a Chess.com-style move classification and review studio that runs entirely on your own machine in the browser.

> CustomFish is an independent project. It is not affiliated with, endorsed by, or connected to Chess.com. "Chess.com-style" only describes the look and the evaluation approach it is inspired by.

## Highlights

### 8-language UI
- The interface can be switched from the top bar between **TR, EN, RU, ES, DE, FR, AZ, NL** (Türkçe, English, Русский, Español, Deutsch, Français, Azərbaycanca, Nederlands).
- The choice is stored in `localStorage` and defaults to Turkish. Changing language re-renders labels without resetting the current game.


### Official Stockfish 19 integration
- All evaluation and move generation is done by the official Stockfish engine over UCI (via `python-chess`).
- `download_stockfish.py` fetches the latest official Stockfish release (currently Stockfish 19) for Linux, macOS or Windows into `engines/`.
- No Stockfish binary is committed to this repository, to respect Stockfish's GPL-3.0 licensing.

### 1–3600 ELO scaling & move priority system
- Strength slider from 1 to 3600: low ELOs play randomly or with frequent mistakes, the mid range uses Stockfish's own `UCI_LimitStrength` / `UCI_Elo`, and 3191–3600 plays at full strength with increasing depth and time.
- Move Priority: order any of the 11 Chess.com-style move categories — Brilliant, Great, Complex (`!?`), Book, Best, Excellent, Good, Inaccuracy, Mistake, Miss, Blunder — and the engine plays the highest-priority category available in the position, falling back to the closest match.

### Win% (Expected Points) move classification & Accuracy %
- Chess.com-style move classification based on the published Win% / Expected Points model, evaluated with Stockfish 19 MultiPV:

  ```
  win_pct(cp) = 50 + 50 * (2 / (1 + exp(-0.00368208 * cp)) - 1)
  accuracy    = 103.1668 * exp(-0.04354 * win_loss) - 3.1669   (clamped to 0–100)
  ```

- Brilliant (sound sacrifice), Great (only good move), Complex (`!?`) and Miss rules are applied on top of the Win% thresholds.
- Circular SVG move badges appear on the top-right corner of the destination square; the origin and destination squares are highlighted in the classification color.
- Live 11-row classification summary table and White/Black Accuracy %.
- Because Chess.com's classification service is closed source, this is a reimplementation using the published formulas and thresholds on top of Stockfish 19; results may differ slightly from Chess.com's own review.

### Modern local web studio (`customfish_app.py`)
- **47 searchable openings** with Turkish/English names and ECO codes; opening moves are classified as Book.
- **20 board themes + 20 custom SVG piece sets** (default: Walnut board + Classic pieces); choices are remembered in the browser.
- **Optimistic drag-and-drop and click-to-move** with legal-move markers; the dropped piece lands instantly on its target square.
- **Full FIDE rules**: castling (including dragging the king onto its rook), en passant, promotion picker, checkmate, stalemate, threefold repetition, 50-move rule and insufficient material.
- **Sound effects** via the Web Audio API: move, capture, castle, check, promotion and game end, with a sound on/off toggle.
- **Resign** and **Draw Offers** evaluated by Stockfish (accepted when the engine is worse or the position is a dead draw).
- Game-over screen with winner, end reason, accuracy and **Analyze**, **Rematch** and **Main Menu** buttons; Restart button.

### Customizable time controls & separate ELO systems
- Unlimited play, Bullet / Blitz / Classical presets (`1+0`, `2+1`, `3+2`, `5+1`, `10+0`, `15+10`, `30+0`, ...) and custom `M+I` clocks.
- Live clocks; low-time warning; timeout handling with the FIDE insufficient-mating-material rule.
- Time controls are categorized by estimated duration (`base + 40 × increment`): under 3 min Bullet, under 10 min Blitz, otherwise Classical.
- **Separate persistent ELO ratings** for Bullet, Blitz and Classical, computed with the standard Elo formula and mode-specific K-factors:

  | Mode | Provisional (first 10 games) | Established |
  |---|---|---|
  | Bullet | K = 40 | K = 24 |
  | Blitz | K = 40 | K = 20 |
  | Classical | K = 32 | K = 16 (K = 10 at 2400+) |

  Unlimited games are unrated.
- **Statistics** studio: rating and peak-rating cards, rating history chart, win/draw/loss rates, average accuracy, streaks, and lifetime totals for each of the 11 move categories, filterable by mode.
- **Saved Games Review**: save games, step through them with `|< < > >|` or the arrow keys, run a Stockfish 19 analysis with evaluation graph and best-move arrow, and export PGN.
- Saved games, ratings and statistics are stored persistently in a local SQLite database (`customfish_games.db`), with a browser `localStorage` backup.

### UCI protocol support (`customfish_uci.py`)
Use CustomFish as an engine in external GUIs such as Arena, CuteChess or En Croissant, with the `CustomElo` (1–3600) and `MovePriority` options.

## Quick start

Requires Python 3.9+ and an internet connection for the first Stockfish download.

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 download_stockfish.py
python3 customfish_app.py
```

### Windows

```bat
py -m venv .venv
.venv\Scripts\activate
py -m pip install -r requirements.txt
py download_stockfish.py
py customfish_app.py
```

The app opens in your browser at <http://127.0.0.1:8765>. Options: `--port 9000`, `--no-browser`, `--stockfish <path>`.

To check only which Stockfish release would be downloaded: `python3 download_stockfish.py --check`.
To install Stockfish manually, download it from <https://stockfishchess.org/download/> and place the binary in `engines/`, or set the `STOCKFISH_PATH` environment variable.

### Command line

```bash
python3 customfish_engine.py --elo 800
python3 customfish_engine.py --fen "<FEN>" --priority brilliant,complex,best
```

### External GUIs (UCI)

Add a new engine pointing to Python (`python3`, or `py` on Windows) with the full path to `customfish_uci.py` as its argument.

## Project layout

| File | Purpose |
|---|---|
| `customfish_engine.py` | Stockfish wrapper, ELO scaling, move priority, Win% classification, opening book |
| `customfish_app.py` | Local web studio (board, themes, clocks, ELO, statistics, saved games, SQLite) |
| `customfish_uci.py` | UCI wrapper for external chess GUIs |
| `download_stockfish.py` | Downloads the latest official Stockfish release into `engines/` |
| `test_customfish.py` | Test suite |
| `engines/.keep` | Placeholder for the downloaded Stockfish binary |

## Test suite

```bash
python3 test_customfish.py
```

**100/100 tests passing** against Stockfish 19 (engine, classification, rules, saved games, time controls, ELO and statistics).

## License

No license file is included yet. Stockfish itself is licensed under GPL-3.0 and is downloaded separately, not redistributed here.
