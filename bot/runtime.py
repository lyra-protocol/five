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


def price_feed_configured() -> bool:
    from .market_data import credentials
    try:
        credentials()
    except ValueError:
        return False
    return True


def serve_dashboard(app) -> None:
    """Serve the dashboard from the API origin, for a single public host behind nginx."""
    from fastapi.responses import Response
    from fastapi.staticfiles import StaticFiles

    @app.get("/config.js", include_in_schema=False)
    def dashboard_config():
        return Response("window.BOT_API_URL = window.location.origin;\n",
                        media_type="text/javascript", headers={"Cache-Control": "no-store"})

    folder = Path(__file__).resolve().parent.parent / "ui"
    app.mount("/", StaticFiles(directory=folder, html=True), name="dashboard")


def serve(data: Path, host: str, port: int, api_only: bool = False) -> None:
    stop = threading.Event()
    live_store = LiveStore()
    workers = []
    account = create_account(data, live_store)
    sessions = None if api_only else TradingSessionManager(data, account=account)
    perps = create_perps_desk(data)
    if perps is not None and not api_only:
        perps.start()

    if not api_only and not price_feed_configured():
        print("Price-feed credentials are not set (POLYMARKET_API_KEY, POLYMARKET_API_SECRET, "
              "POLYMARKET_API_PASSPHRASE). The prediction collector is off; the API, dashboard "
              "and perps desk keep running.", flush=True)
    elif not api_only:
        collector = threading.Thread(
            name="market-collector", daemon=True,
            target=run_collector, args=(CollectorConfig(data=data), stop, live_store))
        collector.start()
        workers.append(collector)

    app = create_app(data, live_store, sessions=sessions, account=account, perps=perps)
    if (_first(_load_local_env(), "LYRA_SERVE_UI") or "").strip() == "1":
        serve_dashboard(app)
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        stop.set()
        if sessions is not None:
            sessions.shutdown()
        account.close()
        if perps is not None:
            perps.close()
        for worker in workers:
            worker.join(timeout=5)
