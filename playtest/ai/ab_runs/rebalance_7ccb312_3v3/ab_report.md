# Ruleset A/B Report: `before_7ccb312` vs `after_7ccb312`

> Commit 7ccb312 rebalancing (HEAD): Basic Punch init 5, Kick init 4; Adam 3/3/3, Fenrir 3/3/3; Flamekin 18-card/2-booster; Hector 4-weapon/3-booster; Nautilus 3-booster; updated Hector & Flamekin shipped decks.

## 1. 2×2 Cross-Ruleset Matrix (`Variant` perspective vs `Current`)

| Matchup | Under `current` rules | Under `variant` rules | Adaptation Delta (Var − Cur) |
|---|---|---|---|
| **Final Gen vs Final Gen** | 55.6% (+0.25 VP, 71W-18D-55L) | 51.0% (+0.13 VP, 62W-23D-59L) | -4.5% (-0.12 VP) |
| **Top-3 vs Top-3** | 51.4% (+0.28 VP, 14W-9D-13L) | 79.2% (+1.50 VP, 26W-5D-5L) | +27.8% (+1.22 VP) |
| **Champion vs Champion** | 56.2% (+0.38 VP, 23W-8D-17L) | 60.4% (+0.85 VP, 25W-8D-15L) | +4.2% (+0.48 VP) |
| **Current Champ vs Human Anchors** | 47.9% (+0.02 VP, 19W-8D-21L) | 44.8% (-0.58 VP, 19W-5D-24L) | — |
| **Variant Champ vs Human Anchors** | 50.0% (-0.27 VP, 21W-6D-21L) | 66.7% (+0.46 VP, 29W-6D-13L) | — |

## 2. Game Health Comparison

| Metric | Under `current` | Under `variant` | Delta |
|---|---:|---:|---:|
| Avg Total VP / game | 6.15 | 5.88 | -0.27 |
| Avg Kills / game | 1.54 | 1.37 | -0.16 |
| Avg Kill VP / game | 1.54 | 1.37 | -0.16 |
| Avg Obj VP / game | 4.61 | 4.50 | -0.11 |
| Kill VP Share | 25.0% | 23.4% | -1.6% |
| Avg Total Survivors | 4.46 | 4.63 | +0.16 |
| Draw Rate | 15.1% | 14.5% | -0.6% |
| Avg Turns | 5.00 | 4.99 | -0.01 |

## 3. Meta Diversity & Policy Shifts

- **Current Champion**: `['Percival MkIV', 'Percival MkIV', 'Adam']` (`team={'focus_fire': 1.4995, 'planning': 0.4884, 'role_synergy': 1.6212}`)
- **Variant Champion**: `['Flamekin', 'Kuwagata', 'Kuwagata']` (`team={'focus_fire': 1.5149, 'planning': 0.2187, 'role_synergy': 0.8768}`)
- **Frame Diversity (Final Pop Entropy)**: `2.598` (72.5%) → `2.295` (64.0%)
- **Frame Diversity (Last-20 #1 Squad Entropy)**: `2.322` (64.8%) → `1.126` (31.4%)
- **Top-4 Team Policy Means**: `{'focus_fire': 1.433, 'planning': 0.51, 'role_synergy': 1.411}` → `{'focus_fire': 1.565, 'planning': 0.241, 'role_synergy': 0.92}`
- **Top-4 Unit Policy Means**: `{'aggression': 1.436, 'defense': 2.458, 'objective_weight': 2.792, 'caution': 0.439, 'tempo': 1.977, 'standoff': 1.282}` → `{'aggression': 1.679, 'defense': 0.77, 'objective_weight': 2.97, 'caution': 0.565, 'tempo': 1.635, 'standoff': 1.41}`

### Largest Frame Share Shifts (Final Population)

| Frame | Current Pop | Variant Pop | Share Delta | Last-20 #1 (Cur → Var) |
|---|---:|---:|---:|---:|
| Kuwagata | 1 (2.8%) | 17 (47.2%) | +44.4% | 0 → 39 |
| Percival MkIV | 14 (38.9%) | 0 (0.0%) | -38.9% | 20 → 0 |
| Adam | 9 (25.0%) | 1 (2.8%) | -22.2% | 19 → 0 |
| Flamekin | 1 (2.8%) | 8 (22.2%) | +19.4% | 2 → 19 |
| Elemiah | 1 (2.8%) | 4 (11.1%) | +8.3% | 10 → 1 |
| Hannael | 2 (5.6%) | 0 (0.0%) | -5.6% | 3 → 0 |
| J7R-Salaryman | 2 (5.6%) | 0 (0.0%) | -5.6% | 0 → 0 |
| Hector MkI | 2 (5.6%) | 1 (2.8%) | -2.8% | 0 → 0 |
| Kamikiri | 3 (8.3%) | 2 (5.6%) | -2.8% | 4 → 1 |
| RipperSmasher | 0 (0.0%) | 1 (2.8%) | +2.8% | 1 → 0 |
| VX4-Nautilus | 0 (0.0%) | 1 (2.8%) | +2.8% | 0 → 0 |
| Fenrir | 1 (2.8%) | 1 (2.8%) | +0.0% | 1 → 0 |

### Largest Card / Weapon Group Shifts (Top-4 Squads, copies/unit)

| Group | Current | Variant | Delta |
|---|---:|---:|---:|
| Axe | 0.00 | 2.67 | +2.67 |
| Assault Rifle | 2.33 | 0.00 | -2.33 |
| Knife | 1.33 | 3.33 | +2.00 |
| Railgun | 1.33 | 0.00 | -1.33 |
| Shield | 0.00 | 1.33 | +1.33 |
| Stun Baton | 0.00 | 1.33 | +1.33 |
| Sword | 1.50 | 0.33 | -1.17 |
| Cannon | 0.00 | 1.00 | +1.00 |
| Great Axe | 1.00 | 0.00 | -1.00 |
| Mace | 0.33 | 1.33 | +1.00 |
| Spear | 1.67 | 0.67 | -1.00 |
| Frame | 0.67 | 0.00 | -0.67 |
