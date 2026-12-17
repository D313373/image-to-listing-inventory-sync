"""eBay Sell Inventory sync for S-Mart."""

# Keep this package lazy so `py -3.11 -m ebay.sync` does not double-import
# ebay.sync (avoids the runpy RuntimeWarning).

__all__ = ["ebay_credentials_ready", "sync_pending"]


def __getattr__(name: str):
    if name in {"ebay_credentials_ready", "sync_pending"}:
        from . import sync as _sync

        return getattr(_sync, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
