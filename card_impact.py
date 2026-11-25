#!/usr/bin/env python3
"""Card impact, lethality, human choice ranking, and win rate lift CLI.

Forwarding wrapper for `playtest.ai.card_impact`.

Usage:
    python card_impact.py [LOG_FILES ...]
    python card_impact.py --dir path/to/logs
    python card_impact.py --sort lift --markdown path/to/logs/*.json
"""

import sys
from playtest.ai.card_impact import main

if __name__ == "__main__":
    sys.exit(main())
