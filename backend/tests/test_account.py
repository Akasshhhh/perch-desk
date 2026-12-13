"""Read-only account proof: `/info` only, no key, no signer (C4 item 8)."""
from app.exec import hyperliquid as hl


async def test_mainnet_read_cli_never_builds_an_exchange(monkeypatch):
    """The read-only mainnet proof (item 8) uses `/info` only: no key, no signer."""
    from app.exec import account

    def boom(*_a, **_k):
        raise AssertionError("an account READ must never construct an Exchange")

    monkeypatch.setattr(hl, "make_exchange", boom)

    class FakeInfo:
        def user_state(self, address):
            assert address == "0xabc"
            return {"marginSummary": {"accountValue": "123.45"},
                    "withdrawable": "1",
                    "assetPositions": [{"position": {
                        "coin": "BTC", "szi": "0.01", "entryPx": "48000",
                        "unrealizedPnl": "1.2"}}]}

    out = await account.read_account("mainnet", "0xabc", info=FakeInfo())
    assert out["network"] == "mainnet"
    assert out["account_value"] == "123.45"
    assert out["positions"] == [{"symbol": "BTC", "size": "0.01",
                                 "entry_price": "48000", "unrealized_pnl": "1.2"}]
