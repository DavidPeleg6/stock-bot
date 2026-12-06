---
tags: [stock-bot, setup, moc]
updated: 2026-12-06
---
# Stock bot setup

Map of the notes that describe how the stock bot is built and how to rebuild it.

- [[Architecture]]: the four actors, the data flow and how a monthly pick is made
- [[Schedules]]: every cron job and scheduled task, when it runs and what it calls
- [[Agent rules]]: who may write what, and why
- [[Rebuild from scratch]]: the short version of SETUP.md
- [[Rebuild kit]]: what the kit repo holds and how to keep it current

Live data lives in the generated notes: [[Current plan]], [[TECH100]], [[Enrichment log]].

**Goal.** A simulated $30,000, 12-position portfolio, rebuilt on the 1st of every month, that estimates
which tech supply-chain stocks are most likely to rise over the coming month, tracks them daily against
SPY and the TECH index, and learns from each month's result. No real trades are placed.
