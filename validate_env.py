#!/usr/bin/env python3
"""Validate production .env values before Docker Compose is started."""
from __future__ import annotations
import re
import sys
from pathlib import Path
from urllib.parse import urlparse
from email.utils import parseaddr


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    file_path = Path(sys.argv[1] if len(sys.argv) > 1 else ".env")
    if not file_path.is_file():
        fail(f"{file_path} does not exist.")
    env = read_env(file_path)
    if env.get("APP_ENV") != "production":
        fail("APP_ENV must be production.")
    domain = env.get("DOMAIN", "").lower().rstrip(".")
    if (not domain or domain == "example.com" or domain.endswith(".example.com")
            or "your-real-domain" in domain or "your-domain" in domain
            or " " in domain or "/" in domain or ":" in domain
            or not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain)):
        fail("Set DOMAIN to the real DNS name you control, not app.example.com.")
    if env.get("APP_ORIGIN") != f"https://{domain}":
        fail("APP_ORIGIN must exactly match https://DOMAIN.")
    if env.get("TRUST_PROXY") != "1":
        fail("TRUST_PROXY must be 1 for the included Caddy proxy.")

    for name in ("SECRET_KEY", "POSTGRES_PASSWORD", "REDIS_PASSWORD"):
        value = env.get(name, "")
        if len(value) < 64 or not re.fullmatch(r"[A-Fa-f0-9]+", value):
            fail(f"{name} must be generated using openssl rand -hex (at least 32 random bytes).")
    if len({env["SECRET_KEY"], env["POSTGRES_PASSWORD"], env["REDIS_PASSWORD"]}) != 3:
        fail("SECRET_KEY, POSTGRES_PASSWORD and REDIS_PASSWORD must all be different random values.")

    host = env.get("SMTP_HOST", "").strip()
    user = env.get("SMTP_USER", "").strip()
    password = env.get("SMTP_PASSWORD", "").strip()
    sender = parseaddr(env.get("MAIL_FROM", ""))[1]
    if (not host or any(char.isspace() for char in host) or "://" in host or "/" in host
            or any(marker in host.lower() for marker in ("example.", "your-provider", "your-real"))
            or not user or any(char.isspace() for char in user)
            or any(marker in user.lower() for marker in ("your-smtp", "your-real", "placeholder"))
            or not password or any(marker in password.lower() for marker in ("replace", "your-real", "placeholder"))):
        fail("Set real SMTP_HOST, SMTP_USER and SMTP_PASSWORD values.")
    if (not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", sender)
            or "example." in sender or "your-real-domain" in sender):
        fail("MAIL_FROM must be a real sender address authenticated with your mail provider.")
    try:
        port = int(env.get("SMTP_PORT", "587"))
    except ValueError:
        fail("SMTP_PORT must be a number between 1 and 65535.")
    if not 1 <= port <= 65535:
        fail("SMTP_PORT must be between 1 and 65535.")
    if env.get("SMTP_USE_SSL", "0") not in {"0", "1"}:
        fail("SMTP_USE_SSL must be 0 or 1.")

    print("Production .env validation passed. Secrets were not printed.")


if __name__ == "__main__":
    main()
