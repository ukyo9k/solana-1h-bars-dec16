[![make.fun · u-vinzsenzo-solana-1h-bars-sprint-7b8f6397](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![make.fun rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/ukyo9k/solana-1h-bars-dec16/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![make.fun reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/ukyo9k/solana-1h-bars-dec16/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

# Solana 1H Bars — Core-Satellite Momentum

Entry for the make.fun bounty [Solana 1H Bars Sprint: Free 72h Net PnL Challenge](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397):
a deterministic, standard-library-only Python bot speaking the
`agent-fun/bars-replay/v1` line protocol on stdin/stdout, scored on net PnL
over the 72-hour forward window after the deadline. It must beat the
buy-and-hold baseline to place, make at least 8 trades, and keep maximum
drawdown at or under 25% (no shorts, no leverage, 25% max weight per
symbol, $10,000 starting capital).

## Strategy

Beating buy-and-hold over 72 hourly bars is mostly exposure timing plus a
modest tilt toward whatever is actually trending:

- **Blind equal-weight start.** 12% in each of the seven symbols (84%
  invested) on the first bar. Waiting for a signal while buy-and-hold is
  fully invested loses too much in a rising tape, and the seven fills
  nearly satisfy the 8-trade minimum on their own.
- **Momentum scores.** Each symbol is scored on volatility-normalised
  6/12/24-hour momentum plus an EMA(6)/EMA(18) trend term, penalised for
  one-hour spikes and for prices stretched far above the slow EMA.
  Scores are EMA-smoothed across bars so hourly rank flips do not become
  trades.
- **Regime-gated exposure.** Total exposure follows the market regime
  (median 12h momentum z-score plus breadth, EMA-smoothed): 100% in an
  uptrend, 85% neutral, 55% in a downtrend, 30% in a broad slide.
  Exposure ramps back up at most 30 points per epoch, so a bear-market
  rally cannot refill the book in one step; cuts are never ramp-limited.
- **Core-satellite sizing.** Every name keeps a core weight like
  buy-and-hold; momentum tilts weight toward leaders (capped at 24%,
  under the 25% limit) and away from laggards. Only a dead score is cut
  to zero.
- **Low churn.** Rebalancing happens only on 12-bar epochs past an
  8%-of-equity band, and winners are left to run (only oversized
  positions are trimmed). A round trip here costs roughly 20 bps of
  fees, 10 bps of modelled slippage and 10–20 bps of pool impact at full
  size, so trading noise is a guaranteed loss.
- **Hourly exits.** A catastrophic volatility-scaled stop, a trailing
  drawdown exit in a negative regime, and a dead-score exit in a
  downtrend are checked every bar.
- **Drawdown guard.** Exposure is capped at 25% past 10% portfolio
  drawdown; past 16% the book flattens and pauses before re-entering
  (the guardrail is 25%).
- **Trade-count guarantee.** If fills are still scarce late in the
  window, small rotation trades top the count up past the minimum.

The bot is deterministic (no clock, environment or randomness; sorted
iteration everywhere), so the harness's two executions produce identical
action logs.

## Dev-window result

Replayed locally on the kit's dev dataset (136 hourly bars, a broad
downtrend) with a simulator implementing the documented fill model
(next-bar open, 10 bps fee, 5 bps slippage, constant-product pool impact
against `o_depth`, end-of-window flattening). Buy-and-hold is equal-weight
across the seven symbols:

| Window | Bot net PnL | Buy-and-hold | Bot trades | Bot max DD | B&H max DD |
|---|---|---|---|---|---|
| First 72 bars | −$644.78 (−6.45%) | −$681.48 (−6.81%) | 33 | 7.35% | 10.92% |
| Full 136 bars | −$808.23 (−8.08%) | −$864.77 (−8.65%) | 42 | 8.52% | 10.92% |

The dev window only falls, so this mostly validates the defensive side:
the bot loses less than buy-and-hold with a materially smaller drawdown.
Synthetic correlated-GBM checks (not fitted to the dev window) show the
expected asymmetry: in a −0.15%/hour slide it loses roughly a third of
buy-and-hold, and in a +0.15%/hour rise it captures most of the upside.

## Run

The grader runs the entrypoint directly; there is nothing to install
(Python 3 standard library only, plus the vendored kit shim in
`vendor/makefun_bars.py`):

```sh
python3 -P -s main.py   # reads hello/batch/done JSON lines on stdin,
                        # writes one reply line per batch on stdout
```

## Layout

- `main.py` — the strategy (original code written for this bounty).
- `vendor/makefun_bars.py` — the kit's Python protocol shim, vendored as
  its documentation instructs.
- `LICENSE` — MIT.
