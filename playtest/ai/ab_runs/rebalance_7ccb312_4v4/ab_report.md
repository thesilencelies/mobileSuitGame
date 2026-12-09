# Ruleset A/B Report: `before_7ccb312` vs `after_7ccb312`

> Commit 7ccb312 rebalancing (HEAD): Basic Punch init 5, Kick init 4; Adam 3/3/3, Fenrir 3/3/3; Flamekin 18-card/2-booster; Hector 4-weapon/3-booster; Nautilus 3-booster; updated Hector & Flamekin shipped decks.

## 1. 2×2 Cross-Ruleset Matrix (`Variant` perspective vs `Current`)

| Matchup | Under `current` rules | Under `variant` rules | Adaptation Delta (Var − Cur) |
|---|---|---|---|
| **Final Gen vs Final Gen** | 53.1% (-0.13 VP, 66W-21D-57L) | 43.4% (-0.33 VP, 56W-13D-75L) | -9.7% (-0.20 VP) |
| **Top-3 vs Top-3** | 63.9% (+0.83 VP, 20W-6D-10L) | 52.8% (-0.56 VP, 18W-2D-16L) | -11.1% (-1.39 VP) |
| **Champion vs Champion** | 51.0% (+0.04 VP, 22W-5D-21L) | 41.7% (-0.69 VP, 17W-6D-25L) | -9.4% (-0.73 VP) |
| **Current Champ vs Human Anchors** | 54.2% (+0.06 VP, 24W-4D-20L) | 68.8% (+1.46 VP, 31W-4D-13L) | — |
| **Variant Champ vs Human Anchors** | 63.5% (+1.08 VP, 27W-7D-14L) | 60.4% (+1.06 VP, 26W-6D-16L) | — |

## 2. Game Health Comparison

| Metric | Under `current` | Under `variant` | Delta |
|---|---:|---:|---:|
| Avg Total VP / game | 10.48 | 10.22 | -0.27 |
| Avg Kills / game | 2.16 | 2.07 | -0.09 |
| Avg Kill VP / game | 2.16 | 2.07 | -0.09 |
| Avg Obj VP / game | 8.32 | 8.14 | -0.18 |
| Kill VP Share | 20.6% | 20.3% | -0.3% |
| Avg Total Survivors | 5.84 | 5.93 | +0.09 |
| Draw Rate | 13.3% | 9.6% | -3.7% |
| Avg Turns | 5.00 | 5.00 | +0.00 |

## 3. Meta Diversity & Policy Shifts

- **Current Champion**: `['Percival MkIV', 'Hannael', 'J7R-Salaryman', 'Kuwagata']` (`team={'focus_fire': 0.5668, 'planning': 0.3754, 'role_synergy': 0.6345}`)
- **Variant Champion**: `['Percival MkIV', 'Hannael', 'Adam', 'RipperSmasher']` (`team={'focus_fire': 0.3164, 'planning': 0.2216, 'role_synergy': 1.2757}`)
- **Frame Diversity (Final Pop Entropy)**: `2.582` (72.0%) → `2.654` (74.0%)
- **Frame Diversity (Last-20 #1 Squad Entropy)**: `2.491` (69.5%) → `2.143` (59.8%)
- **Top-4 Team Policy Means**: `{'focus_fire': 0.477, 'planning': 0.369, 'role_synergy': 0.539}` → `{'focus_fire': 0.389, 'planning': 0.175, 'role_synergy': 1.246}`
- **Top-4 Unit Policy Means**: `{'aggression': 2.041, 'defense': 0.792, 'objective_weight': 3.298, 'caution': 0.73, 'tempo': 2.059, 'standoff': 1.352}` → `{'aggression': 1.573, 'defense': 1.206, 'objective_weight': 2.687, 'caution': 0.342, 'tempo': 1.149, 'standoff': 1.941}`

### Largest Frame Share Shifts (Final Population)

| Frame | Current Pop | Variant Pop | Share Delta | Last-20 #1 (Cur → Var) |
|---|---:|---:|---:|---:|
| J7R-Salaryman | 14 (29.2%) | 1 (2.1%) | -27.1% | 20 → 0 |
| Adam | 1 (2.1%) | 12 (25.0%) | +22.9% | 0 → 19 |
| RipperSmasher | 0 (0.0%) | 5 (10.4%) | +10.4% | 0 → 19 |
| Flamekin | 3 (6.2%) | 1 (2.1%) | -4.2% | 14 → 1 |
| Hannael | 10 (20.8%) | 12 (25.0%) | +4.2% | 15 → 20 |
| Kuwagata | 3 (6.2%) | 1 (2.1%) | -4.2% | 4 → 1 |
| Percival MkIV | 13 (27.1%) | 12 (25.0%) | -2.1% | 22 → 20 |
| Elemiah | 0 (0.0%) | 0 (0.0%) | +0.0% | 1 → 0 |
| Fenrir | 1 (2.1%) | 1 (2.1%) | +0.0% | 2 → 0 |
| Hector MkI | 1 (2.1%) | 1 (2.1%) | +0.0% | 1 → 0 |
| Kamikiri | 1 (2.1%) | 1 (2.1%) | +0.0% | 1 → 0 |
| VX4-Nautilus | 1 (2.1%) | 1 (2.1%) | +0.0% | 0 → 0 |

### Largest Card / Weapon Group Shifts (Top-4 Squads, copies/unit)

| Group | Current | Variant | Delta |
|---|---:|---:|---:|
| Great Axe | 3.50 | 0.00 | -3.50 |
| Chain | 0.00 | 2.12 | +2.12 |
| Basic | 1.44 | 3.31 | +1.87 |
| Assault Rifle | 1.69 | 0.00 | -1.69 |
| Knife | 0.50 | 2.00 | +1.50 |
| Tactician | 1.44 | 0.00 | -1.44 |
| Booster | 1.94 | 0.69 | -1.25 |
| Greatsword | 0.00 | 1.00 | +1.00 |
| Mace | 0.75 | 1.75 | +1.00 |
| Missile Rack | 0.94 | 0.00 | -0.94 |
| Wunderkid | 0.00 | 0.94 | +0.94 |
| Axe | 1.50 | 0.75 | -0.75 |
