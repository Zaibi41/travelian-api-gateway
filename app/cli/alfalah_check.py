"""Check Bank Alfalah (APG) from this server with the settings the API uses: the Step 1 handshake only, nothing charged.

Run in a release folder with the API's own settings file (systemd gives the API the shared .env):
    .venv/bin/python -m app.cli.alfalah_check --env-file /opt/travelian-api/shared/.env
Prints the mode, whether the seven settings are there and the keys are 16 characters, and Bank Alfalah's answer.
Never prints a key, password, hash or token. Exit code 0 when Bank Alfalah accepts the handshake.
"""

import asyncio
import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "--env-file":
        from dotenv import dotenv_values

        os.environ.update({key: value for key, value in dotenv_values(argv[1]).items() if value is not None})
    from app.core.config import settings
    from app.vendors.payments import alfalah

    print(f"Bank Alfalah mode: {alfalah.mode()} ({settings.alfalah_base_url})")
    missing = []
    for name in alfalah._REQUIRED:
        try:
            alfalah._secret(name)
        except alfalah.AlfalahError:
            missing.append(name.upper())
    if missing:
        print("FAIL: missing settings: " + ", ".join(missing))
        return 1
    lengths = {name: len(alfalah._secret(name)) for name in ("alfalah_key1", "alfalah_key2")}
    print(f"Key1 length {lengths['alfalah_key1']}, Key2 length {lengths['alfalah_key2']} (each must be 16)")
    if any(length != 16 for length in lengths.values()):
        print("FAIL: Key1 and Key2 must be 16 characters each.")
        return 1
    try:
        asyncio.run(alfalah.handshake(alfalah.new_order_id("TRVCHECK"), f"{settings.public_site_url}/payment/alfalah"))
    except alfalah.AlfalahError as error:
        print(f"FAIL: Bank Alfalah {error.code.replace('_', ' ')}: {error.detail or '-'}")
        return 1
    print("OK: Bank Alfalah accepted the handshake from this server.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
