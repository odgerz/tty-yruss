# tty-yruss

1983 Konami *Gyruss* for the terminal. Zero-dependency Python 3 + curses 360° radial warp-tunnel shooter, with a `--crt` green phosphor mode.

## Quick start

```bash
curl -fsSLO https://github.com/odgerz/tty-yruss/releases/latest/download/tty-yruss.py && chmod +x tty-yruss.py && ./tty-yruss.py
```

Or run it with Python directly:

```bash
python3 tty-yruss.py
python3 tty-yruss.py --crt
```

Needs Python 3 and a terminal of at least 64x22. No pip packages.

## Screenshots

![tty-yruss warp tunnel, Stage 01, 2 warps to Neptune](tty-yruss-preview.png)

![tty-yruss green phosphor CRT mode](tty-yruss-crt.png)

![Nyaa's 60,300 point run on Stage 05, Uranus Chance Stage](screenshots/nyaa-yruss-highscore.png)

Nyaa's high-score run: **60,300** on Stage 05, the Uranus Chance Stage.

## Controls

| Key | Action |
| --- | --- |
| `Left` / `Right` or `A` / `D` | Orbit counter-clockwise / clockwise |
| `Up` / `Down` or `W` / `S` | Steer toward the top / bottom of the ring |
| `Space` / `Z` / `Enter` | Fire inward |
| `F` | Toggle auto-fire |
| `H` / `Tab` | Toggle the stats panel |
| `P` | Pause |
| `R` | Reset to title |
| `Q` / `Esc` | Quit |

## CLI flags

| Flag | Effect |
| --- | --- |
| `--crt` / `--phosphor` | Monochrome green phosphor CRT styling |
| `--ascii` | ASCII-only glyphs instead of Unicode |
| `--no-color` | Disable colors (also honors `NO_COLOR`) |
| `--demo` | AI attract mode (score never saved) |
| `--start-stage N` | Starting stage index (0 = 2 WARPS TO NEPTUNE) |
| `--lives N` | Starting lives (default 3) |
| `--seed SEED` | Random seed |
| `--self-test` | Run built-in tests and exit |

## 1983 arcade Gyruss

- 360° orbit around the outer ring of the warp tunnel; shots fly inward toward the vanishing point
- Journey: 2 warps to Neptune, then 3 warps each to Uranus, Saturn, Jupiter, Mars, and Earth, with a Chance Stage after every planet (harmless enemies, 100 each, +10,000 for a perfect clear). After Earth the loop repeats faster
- Solar Satellite power-up grants Double Shot; losing a ship reverts Double to Single
- Fighters warp in from the center, hold a rotating ring, then dive; wiping a wave during deployment scores 1,000 + 500 per previous wipe that stage
- Asteroids deflect shots; paired satellites are joined by a deadly energy beam
- 3 lives, extra life at 30,000 and every 60,000 after

The high score is saved to `~/.local/share/tty-yruss/top_score.json`.
