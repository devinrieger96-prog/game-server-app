"""Prints a session cookie for signing in as a user id without Plex (local testing only):
    DATA_DIR=/tmp/gs/config python3 tests/login_as.py 1"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NO_WORKER", "1")
os.environ.setdefault("BACKUP", "false")
from app import app  # noqa: E402

s = app.session_interface.get_signing_serializer(app)
print(s.dumps({"uid": int(sys.argv[1]), "csrf": "testcsrf", "_permanent": True}))
