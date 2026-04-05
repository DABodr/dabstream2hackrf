from __future__ import annotations

import sys


def main() -> int:
    from .gui import HackRFStreamApplication

    app = HackRFStreamApplication()
    return app.run(sys.argv)
