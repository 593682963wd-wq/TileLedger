"""Migrate and initialize the selected local ledger before accepting requests."""

import os
import subprocess
import sys


def main() -> None:
    os.umask(0o077)
    for command in (["migrate", "--noinput"], ["bootstrap"], ["collectstatic", "--noinput"]):
        subprocess.run([sys.executable, "manage.py", *command], check=True)
    os.execvp(
        "gunicorn",
        [
            "gunicorn",
            "--no-control-socket",
            "--bind",
            "0.0.0.0:8000",
            "--workers",
            "2",
            "config.wsgi:application",
        ],
    )


if __name__ == "__main__":
    main()
