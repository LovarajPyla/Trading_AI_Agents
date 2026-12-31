# AI Trading Firm (V1 Paper)

A multi-agent AI trading company modeled after **`AI_trading_firm_complete_plan.pdf`** and inspired by **[TauricResearch/TradingAgents](https://github.com/tauricresearch/tradingagents)** (Markdown agent/skill specs, numbered source citations `[1]`, `[2]`, plan mode, and bounded budgets).

> **Safety notice**: V1 runs strictly in **paper trading mode** on synthetic NIFTY 100-style EOD data with zero real money and zero broker keys. This is an engineering implementation, not financial advice.

## Architecture

```text
OWNER (You — Ultimate Kill Switch + Order Approval + Risk Limits)
  └── CEO Agent (assigns tasks, enforces budgets, daily report — NO broker keys)
        ├── Research Department   [Planner → Developer → Tester → Analyser → Final Authoriser]
        ├── Backtesting Dept      [Planner → Developer → Tester → Analyser → Final Authoriser]
        └── Execution Department  [Planner → Developer → Tester → Analyser → Final Authoriser]
              └── Owner Approval Screen (no answer / 24h timeout = REJECT)
                    └── Deterministic Order Gate (PLAIN CODE — sole holder of broker handle)
                          ├── Paper Broker (Indian cash delivery charges: STT, stamp, GST, SEBI, slippage)
                          └── Append-Only SHA-256 Audit Log (SQLite WAL + tamper-blocking triggers)
```

### Key Safeguards Implemented
- **Owner Kill Switch above CEO**: persistent fail-closed state file (`data/kill_switch.state`). Missing/corrupt state behaves as `ARMED`. Cancels pending approvals, stops agent runs, blocks new orders, and **never** auto-sells holdings (`Close All Positions` is a separate Owner action requiring `CONFIRM CLOSE ALL`). Only the Owner can reset it.
- **Role separation inside every department**: `Planner` → `Developer` → `Tester` (real deterministic checks) → `Analyser` (devil's advocate on a different model config) → `FinalAuthoriser` (checklist gatekeeper). Max **2 rework rounds**, then escalates to Owner.
- **Deterministic Order Gate**: ≤0.5% risk per trade, ≤10% per stock, 2% daily loss buy halt, 10% peak drawdown halt, no F&O, no leverage/shorting, stale data rejection, price deviation sanity check, duplicate/idempotency blocking, and OPS/daily rate limits.
- **Prompt-injection defence**: external news/filings are wrapped in `<untrusted_data>` delimiters and scanned for override instructions (logged to the audit trail).
- **Reproducible Point-in-Time Backtester**: NIFTY 100 6–12m momentum skipping latest month, EWMA 12% volatility target sizing (future-invariance verified), 15% no-trade band, Indian equity cost model, AI veto (can only block buys, never create/upsize), and single-use unseen holdout split.

## Quick Start

```bash
cd /home/antigravity/ai-trading-firm
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"

# Run full test suite
pytest

# Check firm status
trading-firm status

# Run full firm cycle (add --simulate-rework to watch the Tester -> Developer rework loop!)
trading-firm run-cycle --simulate-rework

# Run standalone backtest audit
trading-firm backtest

# Launch the live Owner Control Plane Web Dashboard
trading-firm serve --port 8000
```

## Switching from Zero-Key Mock Mode to Real LLMs

Edit `config/models.yaml` (or set `TRADING_FIRM_LLM_PROVIDER`) and add only the LLM keys you need to `.env` (see `.env.example`). Supported providers: `mock`, `anthropic`, `openai`, `gemini`, `openai_compat` (Ollama/vLLM/DeepSeek/Qwen). Keep `tester` and `analyser` on different models than `developer` to prevent self-confirmation bias.

## Next Roadmap Steps (PDF Part 12)
- **V2**: Sentiment/NLP department with hand-labelled validation set, Low-level coding & Deployment departments, PostgreSQL backend, OpenAlgo Indian broker adapter (gated strictly behind `OrderGate`), Telegram alerts, 3+ months forward paper trading.
- **V3**: Voice interface (Whisper STT → CEO → TTS) for briefings and pause only — never placing orders or raising limits.
