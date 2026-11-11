"""Compatibility entry point for ``python -m blast.agents``."""
import sys

from ..harness.__main__ import main as harness_main


def main(argv=None) -> int:
    return harness_main(argv, prog="python -m blast.agents")


if __name__ == "__main__":
    sys.exit(main())
