# Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/oxrhein/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/oxrhein/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A flow-filtered sniper bot for the pump.fun 6h free paper replay
(pumpfun-replay/v2). It only enters young coins whose tape already
proves demand — at least three distinct non-creator buyers in a recent
window, a small creator dev-buy, and real reserves deep enough that
the harness size cap allows a meaningful order. Stake scales with
liquidity (0.02–0.05 SOL), positions that run earn pyramid adds at
1.6x and 2.6x cost, and exits are mechanical: take profit at +100%
over blended cost, stop loss at -20%.

Standard library only. `main.py` is the entrypoint; the wire protocol
lives in `vendor/makefun_bot.py` from the competition kit SDK.
