"""One-time setup of read-only Google Health access (docs/TRAINING.md). Run on a machine with a browser:

    uv run python -m agent.health_auth path/to/client_secret.json

It says what will be read and where it goes, asks for a yes, opens Google's consent page for three read-only
scopes, and prints what to put on the Pi: three lines for .env, with the token encrypted, and the key's own file.
Nothing is written anywhere on this machine.
"""

from __future__ import annotations

import sys

from cryptography.fernet import Fernet

from agent.health import SCOPES, seal
from agent.mail_auth import consent

NOTICE = """Audax får läsa det här från Google Health, och kan inte ändra något:
- träningspass, puls och kondition (VO2 max)
- vilopuls, HRV, andningsfrekvens och hudtemperatur
- sömn

Det används när du frågar om din träning i chatten. Det som behövs för svaret skickas då till Claude (Anthropic)
genom din egen prenumeration. Audax sparar inte mätvärdena, men det som sägs i chatten sparas som annan chatt.
Du kan dra tillbaka åtkomsten på https://myaccount.google.com/permissions.
"""


def main(path: str) -> None:
    print(NOTICE)
    if input("Godkänner du det? Skriv ja: ").strip().lower() != "ja":
        sys.exit("Avbrutet. Inget är anslutet.")
    client_id, client_secret, refresh_token = consent(path, SCOPES)
    key = Fernet.generate_key()
    print("Klart, bara läsbehörighet. Enklast: låt fönstret vara öppet, kör `uv run python -m agent.health_install` i ett "
          "annat på samma dator och klistra in raderna nedan. Eller för hand:\n\n1. Kör det här på Pi:n (nyckeln får en egen fil som bara du kan läsa):\n")
    print(f"mkdir -p ~/.config/audax && (umask 077; echo '{key.decode()}' > ~/.config/audax/health.key)\n")
    print("2. Lägg in de här tre raderna i .env på Pi:n och starta om motorn:\n")
    print(f"HEALTH_CLIENT_ID={client_id}")
    print(f"HEALTH_CLIENT_SECRET={client_secret}")
    print(f"HEALTH_REFRESH_TOKEN={seal(refresh_token, key)}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
