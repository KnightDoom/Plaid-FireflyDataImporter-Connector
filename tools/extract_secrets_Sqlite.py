python3 - ./connector.sqlite ./config/secrets/connector_key my-bank-key <<'PY'
import json
import sqlite3
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

snapshot, key_file, bank_key = sys.argv[1:]
db_uri = Path(snapshot).resolve().as_uri() + "?mode=ro"

with sqlite3.connect(db_uri, uri=True) as db:
    row = db.execute(
        "SELECT token FROM connections WHERE key = ?", (bank_key,)
    ).fetchone()

if not row or not row[0]:
    raise SystemExit("No stored token for that connection key.")

cipher = Fernet(Path(key_file).read_bytes().strip())
try:
    token = json.loads(cipher.decrypt(row[0].encode()))
except InvalidToken:
    raise SystemExit("The connector key does not match, or the encrypted token is damaged.")

print(token)