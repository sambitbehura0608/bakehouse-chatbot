import sys
from pathlib import Path

# Make backend/app.py importable as "app" for the tests.
BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))
