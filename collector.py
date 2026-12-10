"""Compatibility entry point for the original local collector."""

from backend.app import main, server
from backend.config import LIMIT

__all__ = ["LIMIT", "main", "server"]

if __name__ == "__main__":
    main()

