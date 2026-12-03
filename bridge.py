#!/usr/bin/env python3
"""No-install entry point: `python3 bridge.py <command>` works from a checkout.

Same as the `agent-bridge` command installed by pip/pipx/uv.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_bridge.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
