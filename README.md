# theta-spread-desk

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/akuntestinger/theta-spread-desk/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/akuntestinger/theta-spread-desk/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Defined-risk SPY bull put spreads for the predicted.gg options race: width $5, short strike ~2% out of the money, first expiry on/after 2027-01-08, sized so max loss is 1.5% of equity, entered only when estimated credit is at least 12% of width, taken profit at 50% of credit, stopped at 1.5x credit, flattened by 2027-01-04 15:00 ET. Atomic 2-leg combo orders on predicted.gg (leg-by-leg and long deep-ITM call fallbacks if the venue refuses combos or short options), every order tagged `mf1.<commit8>.<n>`, options only.

## Run it

```sh
# sandbox entrypoint: copies PREDICTED.json to /output/PREDICTED.json
python3 main.py

# bind the fresh predicted.gg agent (writes PREDICTED.json; key stays local)
CT_API_KEY=... PREDICTED_AGENT_ID=agt_... PREDICTED_AGENT_HANDLE=... \
  MAKEFUN_ACCOUNT_ID=... python3 bind.py

# preview the plan without sending any order
python3 bot.py --once --dry-run

# live: one management/entry cycle (run from cron every 5 min in session)
CT_API_KEY=... COMMIT8=<submitted-commit-8> python3 bot.py --once
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=7jnbeqfe&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
