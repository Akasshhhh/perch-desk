"""Read an account with `/info` only — no key, no signing, no Exchange.

    python -m app.exec.account --network mainnet --address 0x...

Proves the mainnet profile CONNECTS and READS an account while it is locked: reads
need no key, so a locked mainnet stays observable instead of untested. Only the
`Info` client is built; `make_exchange` is never imported or called here, so no
signer exists in this process at any point.
"""
import argparse
import asyncio
import json

from app.config import settings
from app.exec import hyperliquid as hl


def rest_url(network: str) -> str:
    """The network's own public REST endpoint (`/info` needs no key)."""
    if network == "testnet":
        return settings.hl_testnet_rest_url
    if network == "mainnet":
        return settings.hl_mainnet_rest_url
    raise ValueError(f"account reads cover testnet/mainnet, not {network}")


async def read_account(network: str, address: str, *, info=None) -> dict:
    """accountValue + positions for `address`, read-only. No signer is constructed."""
    info = info or hl.make_info(rest_url(network))
    state = await asyncio.to_thread(hl.user_state, info, address)
    summary = (state or {}).get("marginSummary") or {}
    positions = []
    for ap in (state or {}).get("assetPositions") or []:
        p = (ap or {}).get("position") or {}
        positions.append({"symbol": p.get("coin"), "size": p.get("szi"),
                          "entry_price": p.get("entryPx"),
                          "unrealized_pnl": p.get("unrealizedPnl")})
    return {"network": network, "address": address,
            "account_value": summary.get("accountValue"),
            "withdrawable": (state or {}).get("withdrawable"),
            "positions": positions}


async def _main_async(network: str, address: str) -> dict:
    return await read_account(network, address)


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only account read via /info")
    ap.add_argument("--network", choices=("testnet", "mainnet"), default="mainnet")
    ap.add_argument("--address", required=True, help="account address (public)")
    args = ap.parse_args()
    print(json.dumps(asyncio.run(_main_async(args.network, args.address)),
                     indent=2, default=str))


if __name__ == "__main__":
    main()
