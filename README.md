# Clean Hourly Solana Paper Bot — Donchian Trend, Inverse-Vol Sized

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) [![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/qsc985/u-luna-dev-clean-hourly-solana-06360413/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) [![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/qsc985/u-luna-dev-clean-hourly-solana-06360413/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly paper-trading bot for the make.fun competition
`u-luna-dev-clean-hourly-solana-06360413` (bars-replay/v1): 10,000 USDC,
long only, seven Solana-ecosystem symbols (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF), 25% max weight per symbol, ranked by net PnL over a future
3-day window, with prizes only for beating equal-weight buy-and-hold.

## Strategy: Donchian trend with volatility-targeted sizing

- **Cold start near the baseline.** With little usable history the bot
  starts near equal weight across the priced universe so an opening rally
  is not missed; warm-up bars, when provided, make the first allocation
  already trend-tilted.
- **Scoring.** Each symbol is scored on 9h and 27h returns plus a
  10h-over-30h SMA trend term, a Donchian term for where the close sits in
  its trailing 30-hour range, a small bonus for a shallow 4h dip inside an
  intact uptrend (buy the pullback, not the vertical spike), and a penalty
  for downside semivolatility over 27h.
- **Rotation and sizing.** Every 5 hours the bot rotates into at most 5
  positive-score names, weighted by inverse 27h realised volatility and
  capped at 22% per symbol; clipped weight stays in cash.
- **Majors set exposure.** Total exposure follows how many of SOL, WETH and
  JITOSOL are in an uptrend (10h SMA above 30h SMA): 97% with all three,
  stepping down through 88% and 68% to 45% with none. If nothing scores
  positive, only a 12% toe-hold in the least-bad major is kept. Cash in a
  falling window is where the bot can beat buy-and-hold; near-full
  investment in a rising window lets the trend tilt work.
- **Trailing stops.** Between rotations, a holding that falls more than
  max(5.5%, 3× its hourly volatility) from its peak close since entry is
  exited in full and cooled down for 4 bars before it can re-enter.
- **Cost discipline.** A 1.8%-of-equity dead-band suppresses churn against
  the 10bps fee, 5bps slippage and constant-product pool impact; orders
  whose modelled impact exceeds ~70bps are shrunk. Sells are issued a bar
  before the buys they fund, since sell proceeds cannot fund same-batch
  buys, and the active target stays live for a few bars until funded.
- **Guardrails.** Scheduled rotations plus the initial entry clear the
  8-trade minimum, with a late-window forced rotation (dead-band off) as
  insurance if trading was suppressed; exposure scaling, the per-symbol
  cap and trailing stops keep drawdown in check.

## Layout

- `main.py` — the strategy (Python standard library only, deterministic:
  no clock, randomness, network or environment reads).
- `vendor/makefun_bars.py` — the bars-replay/v1 protocol shim from the
  competition kit, copied unchanged.

## License

MIT — see [LICENSE](LICENSE).
