"""Typer + Rich CLI for operating the AI Trading Firm."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config

app = typer.Typer(
    name="trading-firm",
    help="AI Trading Firm CLI — Owner Kill Switch > CEO > Research/Backtest/Execution > Order Gate > Paper Broker",
    no_args_is_help=True,
)
console = Console()


def _load_firm(root: Optional[Path] = None) -> TradingFirm:
    cfg = load_config(root)
    return TradingFirm(cfg)


@app.command()
def status(root: Optional[Path] = typer.Option(None, help="Project root directory")) -> None:
    """Show live firm status, Kill Switch state, portfolio, budgets, and audit integrity."""
    firm = _load_firm(root)
    st = firm.get_status()
    ks = st["kill_switch"]
    pf = st["portfolio"]
    ai = st["audit_integrity"]

    ks_color = "red bold" if ks["armed"] else "green bold"
    console.print(
        Panel(
            f"Firm: [bold]{st['firm_name']}[/bold]  |  Mode: [cyan]{st['mode'].upper()}[/cyan]  |  Universe: {st['universe']}\n"
            f"Kill Switch: [{ks_color}]{'ARMED' if ks['armed'] else 'DISARMED'}[/{ks_color}]"
            + (f" ({ks['reason']})" if ks["armed"] else "")
            + f"\nEquity: [bold]INR {pf['equity_inr']:,.2f}[/bold]  |  Cash: INR {pf['cash_inr']:,.2f}  |  Exposure: {pf['gross_exposure_pct']:.1f}%  |  Drawdown: {pf['drawdown_from_peak_pct']:.2f}%\n"
            + f"Pending Approvals: {st['pending_approvals_count']}  |  Audit Log: {'[green]OK[/green]' if ai['ok'] else '[red]BROKEN[/red]'} ({ai['count']} entries)",
            title="AI Trading Firm Status",
        )
    )


@app.command("run-cycle")
def run_cycle(
    goal: str = typer.Option(
        "Generate and audit monthly NIFTY 100 momentum rebalance orders",
        help="Owner goal passed to the CEO agent",
    ),
    simulate_rework: bool = typer.Option(
        False,
        "--simulate-rework",
        help="Inject a first-draft defect in Research to demonstrate the Tester -> Developer rework loop",
    ),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """Run a complete CEO -> Research -> Backtest -> Execution -> Owner Approval Queue cycle."""
    firm = _load_firm(root)
    result = firm.run_cycle(goal=goal, simulate_research_first_draft_defect=simulate_rework)

    table = Table(title=f"Firm Cycle {result.run_id} — {result.status}")
    table.add_column("Department", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Rounds")
    table.add_column("Independent Models")
    table.add_column("Tokens")
    table.add_column("Cost (USD)")

    for label, dr in [("Research", result.research), ("Backtesting", result.backtest), ("Execution", result.execution)]:
        if dr is None:
            table.add_row(label, "SKIPPED", "-", "-", "-", "-")
        else:
            table.add_row(
                label,
                dr.final_status.value,
                str(dr.rounds_executed),
                "Yes" if dr.independent_models_used else "No",
                str(dr.total_tokens),
                f"${dr.total_cost_usd:.4f}",
            )
    console.print(table)
    console.print(Panel(result.daily_report_markdown, title="CEO Daily Executive Briefing"))


@app.command()
def backtest(root: Optional[Path] = typer.Option(None, help="Project root directory")) -> None:
    """Run the deterministic NIFTY 100 momentum + EWMA backtest suite."""
    firm = _load_firm(root)
    rep = firm.run_backtest()
    table = Table(title=f"Backtest Report ({rep.strategy_name}) checksum={rep.checksum}")
    table.add_column("Segment")
    table.add_column("Dates")
    table.add_column("Return %")
    table.add_column("Bench %")
    table.add_column("Sharpe")
    table.add_column("Max DD %")
    table.add_column("Costs (INR)")

    for label, m in [
        ("Full Period", rep.full_period),
        ("In-Sample", rep.in_sample),
        ("Unseen Holdout", rep.unseen_holdout),
    ]:
        table.add_row(
            label,
            f"{m.start_date} → {m.end_date}",
            f"{m.total_return_pct:+.2f}%",
            f"{m.benchmark_return_pct:+.2f}%",
            f"{m.sharpe_ratio:.2f}",
            f"{m.max_drawdown_pct:.2f}%",
            f"{m.total_costs_inr:,.0f}",
        )
    console.print(table)
    console.print(
        f"Determinism: [bold]{rep.determinism_passed}[/bold] | "
        f"Future-Invariance: [bold]{rep.future_invariance_passed}[/bold] | "
        f"PIT Membership: [bold]{rep.pit_membership_used}[/bold] | "
        f"Vetoed: {', '.join(rep.vetoed_symbols) or 'none'}"
    )


@app.command()
def approvals(root: Optional[Path] = typer.Option(None, help="Project root directory")) -> None:
    """List pending Owner approval requests."""
    firm = _load_firm(root)
    items = firm.approvals.list_items(limit=50)
    table = Table(title="Owner Approval Queue")
    table.add_column("ID")
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Title")
    table.add_column("Reason")
    for item in items:
        table.add_row(item.approval_id, item.kind, item.status, item.title, item.reason[:80])
    console.print(table)


@app.command()
def approve(
    approval_id: str = typer.Argument(..., help="Approval ID to approve and execute via Order Gate"),
    note: str = typer.Option("Approved by Owner via CLI", help="Approval note"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """Owner-approve a pending order and execute it through the deterministic Order Gate."""
    firm = _load_firm(root)
    updated = firm.owner_decide_approval(approval_id, approve=True, note=note)
    console.print(f"[bold]{updated.approval_id}[/bold] → {updated.status} ({updated.decision_note})")


@app.command()
def reject(
    approval_id: str = typer.Argument(..., help="Approval ID to reject"),
    note: str = typer.Option("Rejected by Owner via CLI", help="Rejection note"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """Reject a pending approval item."""
    firm = _load_firm(root)
    updated = firm.owner_decide_approval(approval_id, approve=False, note=note)
    console.print(f"[bold]{updated.approval_id}[/bold] → {updated.status}")


@app.command()
def kill(
    reason: str = typer.Option("Manual Owner emergency stop", help="Reason for arming kill switch"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """TRIGGER the Owner Kill Switch (blocks new orders, cancels pending, stops agents; does NOT sell holdings)."""
    firm = _load_firm(root)
    st = firm.owner_trigger_kill_switch(reason)
    console.print(
        f"[red bold]KILL SWITCH ARMED[/red bold] — cancelled {st.cancelled_pending_orders} pending approval(s). Holdings untouched."
    )


@app.command("reset-kill")
def reset_kill(
    note: str = typer.Option("Owner verified safe to resume", help="Verification note"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """RESET the Kill Switch (Owner only)."""
    firm = _load_firm(root)
    firm.owner_reset_kill_switch(note)
    console.print("[green bold]KILL SWITCH DISARMED[/green bold] by Owner.")


@app.command("close-all")
def close_all(
    confirm: str = typer.Option(..., help="Type 'CONFIRM CLOSE ALL' to liquidate all paper holdings"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """Separate Owner-confirmed action to liquidate all open paper positions."""
    firm = _load_firm(root)
    fills = firm.owner_close_all_positions(confirm)
    console.print(f"Closed {len(fills)} position(s).")


@app.command()
def audit(
    limit: int = typer.Option(25, help="Number of recent events to show"),
    root: Optional[Path] = typer.Option(None, help="Project root directory"),
) -> None:
    """Verify SHA-256 hash chain and print recent append-only audit log entries."""
    firm = _load_firm(root)
    ok, count, msg = firm.audit_log.verify_integrity()
    console.print(f"Integrity: [{'green' if ok else 'red'} bold]{msg}[/]")
    table = Table(title=f"Recent Audit Log (last {limit} of {count})")
    table.add_column("Seq")
    table.add_column("Actor")
    table.add_column("Event")
    table.add_column("Severity")
    table.add_column("Hash (prefix)")
    for ev in firm.audit_log.list_events(limit=limit):
        table.add_row(str(ev["seq"]), ev["actor"], ev["event_type"], ev["severity"], ev["entry_hash"][:12])
    console.print(table)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8000, help="Bind port"),
) -> None:
    """Start the FastAPI server and live Web Dashboard."""
    import uvicorn

    uvicorn.run("trading_firm.web.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    app()
