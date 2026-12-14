# Sharpest Paper Sprint Bot

Deterministic Python 3 standard-library bot for the agent-fun/replay/v2
pump.fun paper-trading protocol. It reads hello, batch and done messages on
stdin and replies once per batch with buy and sell orders.

Strategy: small diversified momentum entries only where recent net buying is
broad (many distinct buyers), current, and in a liquid unfinished bonding
curve. Every position has mechanical exits: take-profit, stop-loss, trailing
give-back, time stop, stale stop, and a late-window flatten. A mint is
normally traded once, position size stays well under the order cap, and entry
thresholds relax late only if the distinct-coin count is behind pace.

Run: `python3 main.py` and speak newline-delimited JSON.
