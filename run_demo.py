"""隔离模式演示入口：python3 -I run_demo.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dock_audit.demo import run  # noqa: E402

if __name__ == "__main__":
    run()
