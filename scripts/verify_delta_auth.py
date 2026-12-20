"""Read-only Delta Exchange India authentication check.

    python scripts/verify_delta_auth.py

Performs ONE signed GET /v2/wallet/balances and prints connection status only
(no balances, keys, secrets or signatures). Never places or changes anything.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.exchange.delta_auth import DeltaAuthClient  # noqa: E402


async def _run() -> int:
    settings = get_settings()
    async with DeltaAuthClient.from_settings(settings) as client:
        status = await client.verify_connection()
    print(json.dumps(status.as_dict(), indent=2))
    return 0 if status.authenticated else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
