"""Display the initial owner credential only on explicit local request."""

import json
import os
from pathlib import Path

mode = os.environ.get("LEDGER_MODE", "demo")
path = Path(".runtime") / f"{mode}-access.json"
if not path.is_file():
    raise SystemExit("Initial credential file unavailable. Use manage.py changepassword.")
owner = next(item for item in json.loads(path.read_text())["accounts"] if item["role"] == "owner")
print(f"Owner / 店主账号   {owner['username']}")
print(f"Initial password / 初始密码   {owner['password']}")
