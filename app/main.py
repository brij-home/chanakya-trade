"""
app/main.py
───────────
Entry point for the trading platform.

Run with:
    python -m app.main
    # or after pip install -e .:
    trade
"""

from __future__ import annotations
import logging

logger = logging.getLogger("app.main")


import os
import sys

if sys.platform == "win32":
    try:
        if sys.stdout and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception as e_suppressed:
        logger.debug(f"[app.main] Non-fatal exception suppressed: {e_suppressed}")
import socket
from pathlib import Path

# ── Force IPv4 — SEBI requires registered static IP for API orders ──
# Many ISPs assign both IPv4 and IPv6; Python may pick IPv6 by default,
# which won't match the registered IP on broker developer consoles.
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

# ── Load .env before anything else ───────────────────────────
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# ── Pull keychain credentials into env (after .env so .env wins) ─
from config.credentials import load_all as _load_keychain

_load_keychain()

from rich.console import Console

from brokers.session import login

console = Console(legacy_windows=False)

BANNER = """
[bold gold1]
  ██████╗██╗  ██╗ █████╗ ███╗   ██╗ █████╗ ██╗  ██╗██╗   ██╗ █████╗ 
 ██╔════╝██║  ██║██╔══██╗████╗  ██║██╔══██╗██║ ██╔╝╚██╗ ██╔╝██╔══██╗
 ██║     ███████║███████║██╔██╗ ██║███████║█████═╝  ╚████╔╝ ███████║
 ██║     ██╔══██║██╔══██║██║╚██╗██║██╔══██║██╔═██╗   ╚██╔╝  ██╔══██║
 ╚██████╗██║  ██║██║  ██║██║ ╚████║██║  ██║██║ ╚██╗   ██║   ██║  ██║
  ╚═════╝╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═══╝╚═╝  ╚═╝╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝
   ████████╗██████╗  █████╗ ██████╗ ███████╗
   ╚══██╔══╝██╔══██╗██╔══██╗██╔══██╗██╔════╝
      ██║   ██████╔╝███████║██║  ██║█████╗  
      ██║   ██╔══██╗██╔══██║██║  ██║██╔══╝  
      ██║   ██║  ██║██║  ██║██████╔╝███████╗
      ╚═╝   ╚═╝  ╚═╝╚═╝  ╚═╝╚═════╝ ╚══════╝
[/bold gold1]
[bold cyan]  ChanakyaTrade[/bold cyan] [dim]| AI-Powered Strategic Quant Terminal & Multi-Agent Intelligence[/dim]
"""


def main() -> None:
    console.print(BANNER)

    # ── Check for flags ───────────────────────────────────────
    if "--preflight" in sys.argv:
        from engine.preflight import run_preflight

        rep = run_preflight(verbose=True)
        sys.exit(0 if rep.healthy else 1)

    if "--init-reconciliation-baseline" in sys.argv:
        idx_b = sys.argv.index("--init-reconciliation-baseline")
        if idx_b + 1 >= len(sys.argv):
            console.print(
                "[red]Usage: --init-reconciliation-baseline <OPENING_CASH_INR> [ACCOUNT_ID][/red]"
            )
            sys.exit(2)
        cash_val = float(sys.argv[idx_b + 1])
        acct_arg = (
            sys.argv[idx_b + 2]
            if (idx_b + 2 < len(sys.argv) and not sys.argv[idx_b + 2].startswith("-"))
            else None
        )
        from storage.state_db import establish_reconciliation_baseline

        res_b = establish_reconciliation_baseline(cash_val, account_id=acct_arg, actor="USER_CLI")
        console.print(
            f"[green]Reconciliation baseline saved for {res_b['account_id']}: "
            f"opening_cash=₹{res_b['opening_cash']:,.2f}[/green]"
        )
        sys.exit(0)

    if "eod" in sys.argv:
        from app.commands.eod import run as run_eod

        idx = sys.argv.index("eod")
        rem_args = sys.argv[idx + 1 :]
        target_dt = rem_args[0] if (rem_args and not rem_args[0].startswith("-")) else None
        wants_tg = "--telegram" in rem_args or "-tg" in rem_args
        run_eod(target_date=target_dt, dispatch_telegram=wants_tg)
        sys.exit(0)

    use_tui = "--tui" in sys.argv
    no_broker = "--no-broker" in sys.argv

    # ── Login ─────────────────────────────────────────────────
    if no_broker:
        # Register a mock broker with passthrough_market_data=True
        # so market data methods raise → fallback chain goes to yfinance
        # Account methods (funds, holdings) still return demo data
        console.print(
            "[dim]  Running without broker (--no-broker). Using yfinance for market data.[/dim]"
        )
        console.print("[dim]  To connect a real broker later, run 'login' in the REPL.[/dim]\n")
        from brokers.mock import MockBrokerAPI
        from brokers.session import register_broker

        mock = MockBrokerAPI(passthrough_market_data=True)
        mock.complete_login()
        register_broker("mock", mock, primary=True)
        broker = mock
    else:
        try:
            broker = login()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[yellow]Login cancelled.[/yellow]")
            sys.exit(0)
        except Exception as e:
            console.print(f"\n[red]Login failed: {e}[/red]")
            console.print(
                "[yellow]Dropping into REPL with mock broker so you can fix credentials.[/yellow]"
            )
            console.print("[dim]  Run 'credentials list' to see saved credentials[/dim]")
            console.print("[dim]  Run 'credentials clear' to wipe all and start fresh[/dim]")
            console.print("[dim]  Run 'login' to try again[/dim]\n")
            from brokers.mock import MockBrokerAPI
            from brokers.session import register_broker

            mock = MockBrokerAPI(passthrough_market_data=True)
            mock.complete_login()
            register_broker("mock", mock, primary=True)
            broker = mock

    # ── AI provider setup (runs once if not yet configured) ──────
    from agent.core import ensure_ai_provider_configured

    ensure_ai_provider_configured()

    # ── Nightly post-market quality chain (15:45 IST, weekdays) ─
    # Runs: Mover Autopsy → SNR Recalibration → Drift Check + Corrections → Telegram
    try:
        from engine.nightly_chain import schedule_nightly_chain

        schedule_nightly_chain()
    except Exception as e_suppressed:
        logger.debug(f"[app.main] Non-fatal exception suppressed: {e_suppressed}")

    if use_tui:
        # Launch Textual TUI
        from ui.app import run_tui

        run_tui()
    else:
        # Drop into REPL (default)
        from app.repl import run_repl

        run_repl(broker)


if __name__ == "__main__":
    exit_code = 0
    try:
        main()
    except Exception as e:
        console.print(f"[red]Fatal error: {e}[/red]")
        import traceback

        traceback.print_exc()
        exit_code = 1
    finally:
        # Give daemon threads 2 seconds to finish, then force exit
        # if they don't (WebSocket SDK can hold non-daemon threads)
        import threading

        non_daemon = [
            t
            for t in threading.enumerate()
            if t.is_alive() and not t.daemon and t != threading.main_thread()
        ]
        if non_daemon:
            # Non-daemon threads exist (e.g. WebSocket SDK) — wait up to
            # 2 seconds for them to finish, then force exit.
            for t in non_daemon:
                t.join(timeout=2)
            # If any are still alive after the wait, force kill
            still_alive = [t for t in non_daemon if t.is_alive()]
            if still_alive:
                os._exit(exit_code)
            else:
                sys.exit(exit_code)
        else:
            sys.exit(exit_code)
