"""Typer + Rich CLI for operating the AI Trading Firm."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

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

RootOpt = Annotated[Path | None, typer.Option(help="Project root directory")]


def _load_firm(root: Path | None = None) -> TradingFirm:
    cfg = load_config(root)
    return TradingFirm(cfg)


@app.command()
def status(root: RootOpt = None) -> None:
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
    root: RootOpt = None,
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
def backtest(root: RootOpt = None) -> None:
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
def approvals(root: RootOpt = None) -> None:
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
    signed_approval_file: Annotated[
        Path | None,
        typer.Option(
            help="Path to owner-signed Ed25519 ApprovedOrder JSON envelope (required when server has public key only)",
        ),
    ] = None,
    root: RootOpt = None,
) -> None:
    """Owner-approve a pending order and execute it through the deterministic Order Gate."""
    import json

    firm = _load_firm(root)
    signed = (
        json.loads(signed_approval_file.read_text(encoding="utf-8"))
        if signed_approval_file is not None
        else None
    )
    updated = firm.owner_decide_approval(
        approval_id, approve=True, note=note, signed_approval=signed
    )
    console.print(f"[bold]{updated.approval_id}[/bold] → {updated.status} ({updated.decision_note})")


@app.command()
def reject(
    approval_id: str = typer.Argument(..., help="Approval ID to reject"),
    note: str = typer.Option("Rejected by Owner via CLI", help="Rejection note"),
    root: RootOpt = None,
) -> None:
    """Reject a pending approval item."""
    firm = _load_firm(root)
    updated = firm.owner_decide_approval(approval_id, approve=False, note=note)
    console.print(f"[bold]{updated.approval_id}[/bold] → {updated.status}")


@app.command()
def kill(
    reason: str = typer.Option("Manual Owner emergency stop", help="Reason for arming kill switch"),
    root: RootOpt = None,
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
    root: RootOpt = None,
) -> None:
    """RESET the Kill Switch (Owner only)."""
    firm = _load_firm(root)
    firm.owner_reset_kill_switch(note)
    console.print("[green bold]KILL SWITCH DISARMED[/green bold] by Owner.")


@app.command("close-all")
def close_all(
    confirm: str = typer.Option(..., help="Type 'CONFIRM CLOSE ALL' to liquidate all paper holdings"),
    root: RootOpt = None,
) -> None:
    """Separate Owner-confirmed action to liquidate all open paper positions."""
    firm = _load_firm(root)
    fills = firm.owner_close_all_positions(confirm)
    console.print(f"Closed {len(fills)} position(s).")


@app.command()
def audit(
    limit: int = typer.Option(25, help="Number of recent events to show"),
    root: RootOpt = None,
) -> None:
    """Verify HMAC-SHA256 hash chain + external anchor and print recent append-only audit entries."""
    firm = _load_firm(root)
    integrity = firm.audit_log.verify_integrity()
    console.print(f"Integrity: [{'green' if integrity.ok else 'red'} bold]{integrity.detail}[/]")
    table = Table(title=f"Recent Audit Log (last {limit} of {integrity.entry_count})")
    table.add_column("Seq")
    table.add_column("Actor")
    table.add_column("Event")
    table.add_column("Severity")
    table.add_column("Hash (prefix)")
    for ev in firm.audit_log.list_events(limit=limit):
        table.add_row(str(ev.seq), ev.actor_id, ev.event_type, ev.severity, ev.entry_hash[:12])
    console.print(table)


auth_app = typer.Typer(
    name="auth",
    help="Provision fail-closed Owner web authentication and Ed25519 signing keys",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth")


@auth_app.command("init-owner")
def init_owner(
    username: str = typer.Option("owner", help="Owner username for dashboard login"),
) -> None:
    """Interactively generate argon2id password hash and TOTP secret (never saves plaintext password)."""
    import pyotp

    from trading_firm.adapters.web_auth import Argon2PasswordHasher
    from trading_firm.domain.web_auth import validate_password_policy

    password = typer.prompt("Owner password (min 12 chars)", hide_input=True, confirmation_prompt=True)
    validate_password_policy(password)
    pw_hash = Argon2PasswordHasher().hash_password(password)
    totp_secret = pyotp.random_base32()
    uri = pyotp.TOTP(totp_secret).provisioning_uri(name=username, issuer_name="AI Trading Firm")

    console.print("[bold green]Owner credentials generated.[/bold green] Store these in your environment or secrets manager (NOT in git):")
    console.print(f"export TRADING_FIRM_OWNER_USERNAME='{username}'")
    console.print(f"export TRADING_FIRM_OWNER_PASSWORD_HASH='{pw_hash}'")
    console.print(f"export TRADING_FIRM_OWNER_TOTP_SECRET='{totp_secret}'")
    console.print(f"\n[cyan]Authenticator provisioning URI:[/cyan]\n{uri}")


@auth_app.command("keygen")
def keygen() -> None:
    """Generate an Ed25519 Owner approval keypair (put PUBLIC key on server, keep PRIVATE key offline)."""
    from trading_firm.adapters.signing_ed25519 import Ed25519OwnerSigner

    signer = Ed25519OwnerSigner.generate()
    console.print("[bold green]Ed25519 Owner keypair generated.[/bold green]")
    console.print(f"Server env (public key only):\nexport TRADING_FIRM_OWNER_PUBLIC_KEY='{signer.public_key_base64()}'")
    console.print(
        f"\n[yellow]Keep strictly on your own device (NEVER put on server or git):[/yellow]\n"
        f"OWNER_ED25519_PRIVATE_KEY='{signer.private_key_base64()}'"
    )


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host (non-loopback refused without explicit opt-in)"),
    port: int = typer.Option(8000, help="Bind port"),
    root: RootOpt = None,
) -> None:
    """Start the FastAPI server and Web Dashboard with fail-closed Owner authentication."""
    import uvicorn

    from trading_firm.adapters.web_auth import build_web_auth_from_env
    from trading_firm.domain.web_auth import validate_bind_host
    from trading_firm.web.app import create_app

    cfg = load_config(root)
    auth_service = build_web_auth_from_env(db_path=cfg.db_file)
    validate_bind_host(
        host,
        allow_public_bind=auth_service.config.allow_public_bind,
        cookie_secure=auth_service.config.cookie_secure,
    )
    firm = TradingFirm(cfg)
    application = create_app(firm, auth_service=auth_service)
    uvicorn.run(application, host=host, port=port, reload=False)


data_app = typer.Typer(
    name="data",
    help="Inspect real market data provenance and import official NSE UDiFF EOD bhavcopy archives",
    no_args_is_help=True,
)
app.add_typer(data_app, name="data")


@data_app.command("status")
def data_status(root: RootOpt = None) -> None:
    """Show market data provenance, date range, official/synthetic flags, and survivorship warning."""
    firm = _load_firm(root)
    summary = firm.data_store.summary()
    synth_flag = "[red bold]YES — REFUSED IN PRODUCTION[/red bold]" if summary["is_synthetic"] else "[green]NO[/green]"
    official_flag = "[green]YES[/green]" if summary["is_official"] else "[yellow]NO[/yellow]"
    console.print(
        Panel(
            f"Source: [bold]{summary['source_name']}[/bold]  |  Official: {official_flag}  |  Synthetic: {synth_flag}\n"
            f"Dates: {summary['start_date'] or 'empty'} → {summary['end_date'] or 'empty'} "
            f"({summary['trading_days']} sessions, {summary['symbols_count']} symbols)\n"
            f"Survivorship: {summary['survivorship_warning'] or 'N/A'}",
            title="Market Data Provenance Status",
        )
    )


@data_app.command("import-bhavcopy")
def import_bhavcopy(
    start: str = typer.Option(..., help="Start date YYYY-MM-DD"),
    end: str = typer.Option(..., help="End date YYYY-MM-DD"),
    symbols: str = typer.Option("", help="Comma-separated symbol filter (empty = all EQ symbols)"),
    cache_dir: str = typer.Option("data/nse_cache", help="Local cache directory for raw NSE ZIP archives"),
    snapshot_dir: str = typer.Option("data/snapshots", help="Immutable content-hashed snapshot directory"),
    root: RootOpt = None,
) -> None:
    """Download official NSE UDiFF EOD bhavcopy ZIPs, run quality gates, save immutable snapshot, and load DB."""
    from datetime import date

    from trading_firm.adapters.nse_bhavcopy import NseBhavcopyAdapter
    from trading_firm.adapters.snapshot_store import ImmutableSnapshotStore
    from trading_firm.domain.market_data import run_data_quality_gates

    firm = _load_firm(root)
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] or None
    adapter = NseBhavcopyAdapter(cache_dir=firm.config.root_dir / cache_dir, clock=firm.control_plane.clock)
    bars, prov = adapter.fetch_eod_bars(
        start_date=date.fromisoformat(start),
        end_date=date.fromisoformat(end),
        symbols=sym_list,
    )
    if not bars:
        console.print("[yellow]No EQ bars found for the requested date range.[/yellow]")
        raise typer.Exit(code=1)
    quality = run_data_quality_gates(bars, firm.calendar)
    if not quality.passed:
        console.print(f"[red bold]Data quality gate FAILED:[/red bold] dupes={quality.duplicate_rows}, non_pos={quality.non_positive_price_rows}")
        raise typer.Exit(code=1)
    snap_hash, snap_path = ImmutableSnapshotStore(firm.config.root_dir / snapshot_dir).save_snapshot(
        bars, prov, quality
    )
    firm.data_store.load_ohlcv_bars(bars, prov, calendar=firm.calendar)
    cas_note = (
        "\nClose methodology notes:\n  - " + "\n  - ".join(prov.close_methodology_notes)
        if prov.close_methodology_notes
        else ""
    )
    mem_meta = firm.data_store.get_membership_meta()
    ca_meta = firm.data_store.get_corporate_actions_meta()
    console.print(
        f"[green bold]Imported {len(bars)} real NSE raw bars[/green bold] ({prov.source_name}, official={prov.is_official})\n"
        f"Snapshot: {snap_hash[:16]} → {snap_path}\n"
        f"Membership loaded: {'YES (' + str(mem_meta['file_hash'])[:12] + ')' if mem_meta else '[yellow]NO — run `trading-firm data import-membership` before backtesting[/yellow]'}\n"
        f"Corporate actions loaded: {'YES (' + str(ca_meta['file_hash'])[:12] + ')' if ca_meta else '[yellow]NO — run `trading-firm data import-actions` before backtesting[/yellow]'}\n"
        + (f"Warnings: {'; '.join(quality.warnings)}" if quality.warnings else "Quality warnings: none")
        + cas_note
    )


@data_app.command("import-membership")
def import_membership(
    csv_file: Annotated[
        Path,
        typer.Option("--csv", help="Reviewed PIT membership CSV with source_pdf_hash per row"),
    ],
    require_pdf_hash: bool = typer.Option(True, help="Fail if any interval omits source_pdf_hash"),
    root: RootOpt = None,
) -> None:
    """Import reviewed, content-hashed point-in-time NIFTY 100 membership intervals."""
    from trading_firm.adapters.nifty_constituents import load_verified_membership_csv
    from trading_firm.domain.membership import validate_membership_coverage

    firm = _load_firm(root)
    intervals, file_hash = load_verified_membership_csv(csv_file, require_pdf_hash=require_pdf_hash)
    cov_start = min(iv.start_date for iv in intervals)
    cov_end = max(iv.end_date for iv in intervals)
    validate_membership_coverage(intervals, cov_start, cov_end, require_pdf_hash=require_pdf_hash)
    firm.data_store.save_verified_membership(
        intervals,
        file_hash=file_hash,
        source_name=f"csv:{csv_file.name}",
        updated_at=firm.control_plane.clock.now_utc(),
    )
    console.print(
        f"[green bold]Imported {len(intervals)} verified PIT membership interval(s)[/green bold]\n"
        f"Coverage: {cov_start.isoformat()} → {cov_end.isoformat()} | Hash: {file_hash[:16]}"
    )


@data_app.command("import-actions")
def import_actions(
    csv_file: Annotated[
        Path,
        typer.Option("--csv", help="Curated corporate-actions CSV"),
    ],
    manifest_file: Annotated[
        Path | None,
        typer.Option(
            "--manifest",
            help="Evidence coverage manifest JSON (source, retrieved_at, symbols, start_date, end_date, source_hash)",
        ),
    ] = None,
    root: RootOpt = None,
) -> None:
    """Import corporate actions with manifest coverage proof, rebuild exact adjusted_prices, and gate jumps."""
    from trading_firm.adapters.nse_corporate_actions import (
        build_coverage_from_manifest,
        load_corporate_actions_csv,
        load_coverage_manifest,
    )
    from trading_firm.domain.corporate_actions import (
        CorporateActionDataError,
        adjust_prices_strict,
        compute_actions_inputs_hash,
        compute_raw_inputs_hash,
        detect_unexplained_jumps,
    )

    if manifest_file is None:
        console.print(
            "[red bold]Refusing import-actions without --manifest:[/red bold] "
            "self-declared --start/--end coverage is forbidden (F2). Provide a JSON manifest "
            "with source, retrieved_at, symbols, start_date, end_date, and source_hash."
        )
        raise typer.Exit(code=1)

    firm = _load_firm(root)
    try:
        manifest = load_coverage_manifest(manifest_file)
        actions, file_hash = load_corporate_actions_csv(csv_file, clock=firm.control_plane.clock)
        coverages = build_coverage_from_manifest(manifest, actions, csv_hash=file_hash)
        raw_bars = firm.data_store.get_raw_ohlcv_bars()
        raw_hash = compute_raw_inputs_hash(raw_bars)
        act_hash = compute_actions_inputs_hash(actions)
        adj_res = adjust_prices_strict(
            raw_bars,
            actions,
            factor_tolerance_pct=firm.config.strategy.ca_factor_tolerance_pct,
            include_dividends=False,
            calendar=firm.calendar,
        )
    except (ValueError, CorporateActionDataError) as exc:
        console.print(f"[red bold]Corporate-action import FAILED:[/red bold] {exc}")
        raise typer.Exit(code=1) from exc

    now = firm.control_plane.clock.now_utc()
    firm.data_store.save_corporate_actions(
        actions,
        coverages,
        file_hash=file_hash,
        source_name=manifest.source,
        adjustment_method=adj_res.adjustment_method,
        updated_at=now,
    )
    firm.data_store.save_adjusted_bars(
        adj_res.adjusted_bars,
        raw_input_hash=raw_hash,
        actions_input_hash=act_hash,
        adjustment_method=adj_res.adjustment_method,
        updated_at=now,
    )
    jumps, lookup_syms = detect_unexplained_jumps(
        adj_res.adjusted_bars, record_date_only_symbols=adj_res.record_date_only_symbols
    )
    console.print(
        f"[green bold]Imported {len(actions)} action(s), covered {len(coverages)} symbol(s)[/green bold]\n"
        f"Evidence kind: [yellow]OPERATOR_ASSERTION[/yellow] (operator manifest — NOT proof of exchange completeness)\n"
        f"Method: {adj_res.adjustment_method} | Hash: {file_hash[:16]}\n"
        f"Raw input hash: {raw_hash[:16]} | Actions hash: {act_hash[:16]}\n"
        f"Excluded symbols: {adj_res.excluded_symbols or 'none'}\n"
        f"Unexplained jumps flagged: {len(jumps)} | Per-symbol lookup needed: {list(lookup_syms) or 'none'}"
    )
    if jumps:
        console.print(
            "[red bold]Unresolved unexplained jumps detected[/red bold] — "
            "backtesting will refuse until actions are fixed or signed waivers are recorded."
        )
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
