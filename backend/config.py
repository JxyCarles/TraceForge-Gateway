import os

LIMIT = 256 * 1024
PREVIEW_LIMIT = 64 * 1024
PORT = int(os.getenv("TRACEFORGE_PORT", "8868"))
