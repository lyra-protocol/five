"""Application lifecycle for the collector, API, and real trading runtime."""

import threading
from pathlib import Path

import uvicorn

from .api import create_app
from .collector import CollectorConfig, run as run_collector
from .live import LiveStore
from .sessions import TradingSessionManager
from .account import PolymarketAccount, _first, _load_local_env


def venue() -> str:
    """FIVE_VENUE=solana trades through Jupiter on Solana; the default is Polymarket."""
    value = (_first(_load_local_env(), "FIVE_VENUE") or "polymarket").strip().lower()
    if value not in ("polymarket", "solana"):
        raise SystemExit("FIVE_VENUE must be polymarket or solana")
    return value


def create_account(data: Path, live_store):
    if venue() == "solana":
        from .solana import JupiterAccount
        return JupiterAccount(data, live_store)
    return PolymarketAccount(data, live_store)


def create_perps_desk(data: Path):
    """Lyra's Phoenix paper desk runs beside Five unless LYRA_PERPS=off."""
    if (_first(_load_local_env(), "LYRA_PERPS") or "on").strip().lower() == "off":
        return None
    from .perps import PerpsDesk
    return PerpsDesk(data)


def serve(data: Path, host: str, port: int, api_only: bool = False) -> None:
    stop = threading.Event()
    live_store = LiveStore()
    workers = []
    account = create_account(data, live_store)
    sessions = None if api_only else TradingSessionManager(data, account=account)
    perps = create_perps_desk(data)
    if perps is not None and not api_only:
        perps.start()

    if not api_only:
        collector = threading.Thread(
            name="market-collector", daemon=True,
            target=run_collector, args=(CollectorConfig(data=data), stop, live_store))
        collector.start()
        workers.append(collector)

    try:
        uvicorn.run(create_app(data, live_store, sessions=sessions, account=account,
                               perps=perps),
                    host=host, port=port, log_level="info")
    finally:
        stop.set()
        if sessions is not None:
            sessions.shutdown()
        account.close()
        if perps is not None:
            perps.close()
        for worker in workers:
            worker.join(timeout=5)
