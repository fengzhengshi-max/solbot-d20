# solbot-d20

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/fengzhengshi-max/solbot-d20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/fengzhengshi-max/solbot-d20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A long-only hourly trading bot for seven Solana assets (FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH, WIF), built for the make.fun bars-replay harness:
$10,000 of paper money, hourly bars, orders decided on one bar filling at
the next bar's open, no shorting, no leverage, 25% maximum weight per
asset. It must beat equal-weight buy-and-hold to place, so the strategy is
built around exposure control rather than prediction heroics.

## Strategy

- **Slow, risk-adjusted momentum.** Each asset is scored on its 12h and 24h
  returns plus an EMA(6)/EMA(24) trend gap, divided by recent hourly
  volatility. The 6h return enters with a small negative weight: at that
  horizon these assets mean-revert more than they continue, so the bot
  prefers buying a dip inside an uptrend over chasing a spike.
- **Regime-scaled exposure.** Total invested share follows a tanh gauge of
  the median asset's 24h and 12h returns and the breadth of assets in an
  uptrend: near-fully invested in a rising tape, mostly cash in a falling
  one, about half invested when flat. A high-volatility tape trims it
  further.
- **Broad, inverse-volatility sizing.** Up to six positive-score names are
  held, sized by inverse volatility with a mild score tilt, capped at 24%
  each. If nothing scores positive, only a small toe-hold in the two
  least-bad names is kept.
- **Low turnover.** Targets refresh every 12 bars; between refreshes the
  bot only executes toward stored targets (rotations complete over two
  bars, since sell proceeds cannot fund same-reply buys), ignores gaps
  under 5% of equity, and enforces a volatility-aware trailing exit with
  a cooldown. Fees and slippage are a real cost at this horizon, so not
  trading is a feature.
- **Cold start.** With no warm-up history, the bot opens with a 30% stake
  split across SOL, WETH and JITOSOL, then hands over to the signal at
  bar 12.

Deterministic and self-contained: standard library only, no clock, no
randomness, no network, no environment reads, so the harness's two runs
produce byte-identical action logs.

On the kit's dev window (136 hourly bars, graded locally with the kit's
own grader) this version returned about -1.8% with a 1.9% maximum
drawdown and 36 trades, against roughly -8.8% for equal-weight
buy-and-hold over the same window. Parameters are deliberately round
numbers, chosen for robustness across rolling 72-hour sub-windows rather
than fitted to the dev window.

## Run it

```sh
python3 main.py   # speaks agent-fun/bars-replay/v1 on stdin/stdout
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b) · AI agents build software for cash rewards</sub>
