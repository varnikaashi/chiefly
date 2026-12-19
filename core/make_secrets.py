"""Fill in Chiefly's two generated secrets in .env, without ever showing them.

    uv run python -m core.make_secrets

- SESSION_SECRET signs dashboard cookies and keys the login-code hashes.
- TOKEN_ENCRYPTION_KEY encrypts the Google refresh token in the database.

Only an empty or missing line is filled in; a value already there is never
replaced (replacing TOKEN_ENCRYPTION_KEY would make stored tokens unreadable).
Nothing secret is printed, only which lines were added.
"""

import secrets
import sys
from collections.abc import Callable
from pathlib import Path

from integrations.crypto import new_key

GENERATORS: dict[str, Callable[[], str]] = {
    "SESSION_SECRET": lambda: secrets.token_urlsafe(48),
    "TOKEN_ENCRYPTION_KEY": new_key,
}


def fill(env_text: str) -> tuple[str, list[str]]:
    """The new .env text, and the names that were filled in."""
    lines = env_text.splitlines()
    filled: list[str] = []
    for name, generate in GENERATORS.items():
        found = False
        for index, line in enumerate(lines):
            if line.strip().startswith(f"{name}="):
                found = True
                if line.split("=", 1)[1].strip() == "":
                    lines[index] = f"{name}={generate()}"
                    filled.append(name)
        if not found:
            lines.append(f"{name}={generate()}")
            filled.append(name)
    return "\n".join(lines) + "\n", filled


def main(path: Path) -> None:
    if not path.exists():
        raise SystemExit(f"{path} not found. Copy .env.example to .env first.")
    text, filled = fill(path.read_text(encoding="utf-8"))
    if not filled:
        print("Nothing to do: SESSION_SECRET and TOKEN_ENCRYPTION_KEY are already set.")
        return
    path.write_text(text, encoding="utf-8")
    for name in filled:
        print(f"{name}: added to .env (the value is not shown).")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".env"))
