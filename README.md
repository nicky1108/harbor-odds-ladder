# Week 01 · Prediction ladder

<!-- competition badges -->
[![Week 01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
<!-- end badges -->

A Python 3.13 standard-library paper trader for the prediction race, 2026-12-26 23:47 UTC to 2027-01-02 23:47 UTC. Linux is required for the local runner's file locking. The offline grader runs only `main.py`.

## Run offline

From the repository root, with no credentials or services running, use

```sh
python3.13 -m unittest discover -s tests -v
python3.13 -m bot.simulator --rounds 20000 --seed 71
```

The tests use temporary fixtures and simulated HTTP responses. The simulator checks portfolio invariants across synthetic books, balances and missed quotes. It also replays delayed orders through a simplified matching model. Its counts describe planned orders. They cannot estimate real fills, returns or ranking.

For a separate **networked, public-data-only** price screen use `python3.13 -m bot.runner --dry-run`. This mode has no access to venue credentials or order submission. It reads up to 1,000 Gamma markets and uses CLOB ticks. Only the authenticated runner can intersect these results with the official listing. Any displayed carry assumes a winning settlement and ignores settlement delay.

## Strategy

- Join binary Polymarket YES and NO tokens to open, tradable prediction instruments by exact venue symbol, including the token-dependent suffix for a long slug. Exclude the last two hours before expiry and expiries after 2027-01-02 14:00 UTC. Require top-three dollar depth of at least 500 bid and 200 ask. The 24-hour volume floor is 15,000, relaxed to 5,000 for tier 1 only when fewer than 12 events qualify.
- Visit different UTC expiry days in turn. Buy one side per market and event. Queue at bid for a one-tick spread, improve to ask minus a tick for two or three ticks, and use a rounded-down midpoint for wider spreads. Require conditional carry of at least 0.35% and 0.12% per day.
- Count held cost and remaining buy quantities together. Cap exposure at 82% of equity, reserve 18% cash, cap overlapping subjects and negative-risk groups at 6%, and cap the tier 2 and 3 portion of each group at 3.5%. Keep at most 30 working orders for entries and rotation.

| Tier | Ask | Spread cap | Single | Total |
| --- | --- | --- | --- | --- |
| 1 | 0.975 through 0.995 | 0.006 | 4.5% | 50% |
| 2 | 0.930 to below 0.975 | 0.015 | 2.5% | 28% |
| 3 | 0.890 to below 0.930, within 48 hours | 0.015 | 1.5% | 10% |

Recheck resting orders every 120 seconds. After 20 minutes or more than two ticks of lag, wait for a confirmed cancellation and refresh positions before replacing. Allow three replacements. After two unfilled rounds, only tier 1 can use a marketable buy limit, with a fee-adjusted conditional yield of at least 0.45%, more than three spreads, and size at most half the best ask. A quote can move in transit. Maker status and fees are uncertain. The planning model uses zero maker fee and `0.05 * qty * p * (1-p)` taker fee.

Every 30 seconds compare bid and venue mark for shocks. An exit cancels conflicting orders, sells by quantity, and can switch to a market sell of the confirmed remainder after three seconds. A stop cannot ensure liquidity. The UTC daily 1.5% loss trip cancels buys and pauses new exposure for at least six hours. Early profit rotation requires a bid of at least 0.996, over a day left and a higher-carry candidate of the same tier.

Every 15 minutes refresh the market set. From December 30 at 12:00 UTC, a fill count under 12 activates minimum-size passive entries in distinct qualifying events until 14 fills. The normal risk limits remain in force. From January 1 at 12:00 UTC, the runner recomputes MPPM from split returns and risk-free rates. It estimates place from the public board. A top-15 estimate with 12 fills, or unavailable rank data, restricts entries to passive tier 1 with ask at least 0.988. Places 20–40 restrict entries to tiers 1 and 2. Ranking estimates are approximate.

## Before enabling orders

1. Use a dedicated claimed agent with no pre-window fills, created on or after 2026-12-26 18:30 UTC. Confirm a readable name, custom avatar, active status and a matching owner. Keep credentials outside this repository. The only runtime secret input is the absolute path to a user-owned, single-link regular file containing just one raw agent key. Use mode 0600 or 0400 and a private directory. Symlinks, shell assignments and key environment variables are unsupported.
2. Confirm the venue's current schema for agent identity, order status and cancellation, public log keys and receipt signing bytes. Verify the signing domain before binding. The local binding verifier expects a keys array, a matching key_id and valid_from or not_before, an encoded public_key and the canonical unsigned JSON receipt, optionally prefixed with a domain line. Live interoperability requires checking these conventions.
3. Only after authorization, use the binding helper. **The following command submits one real administrative paper order.** The fixed competition exception is BTC-USD, buy 0.0001 at a limit of 1, GTC. The strategy cannot submit or cancel it. Replace all uppercase arguments with the actual identifiers or canonical absolute paths.

```sh
python3.13 bind.py --execute-bind --account-id ACCOUNT_ID --agent-id AGENT_ID --handle HANDLE \
    --key-file ABSOLUTE_KEY_FILE --pending ABSOLUTE_EXTERNAL_RECEIPT
```

The helper checks identity, nonce, order hash and Ed25519 signature before creating the root receipt. If signature verification fails, keep the external pending receipt. Use `--verify-only` in place of `--execute-bind`, omit the key option, and use `--domain` only for a confirmed signed domain line. On timeout or missing receipt reconcile with the venue before any further action. Never synthesize a submission receipt.

4. The sandbox reads the real root `PREDICTED.json`, validates its shape and 16 KiB limit, and copies the original bytes to the output with mode 0644. It accepts only the two directory overrides `MAKEFUN_BOT_DIR` and `MAKEFUN_OUTPUT_DIR`. Missing or invalid input fails. No credentials, strategy imports or network calls are involved.
5. For a GitHub entry run `python3.13 prepare_repo.py OWNER/REPOSITORY` after choosing the actual repository name. This edits the local README only. Add `--public-wallet PUBLIC_ADDRESS` if an ownership file is required. Set the GitHub About website to the [competition](https://make.fun/bounty/predicted-predictions-week-01) and the topic to `makefun`. Commit the real receipt and metadata. Check the final commit and original recorded build sessions with the official kit. Use the first eight lowercase hex characters of the **submitted** commit for all race orders.

## Local runner

**Live mode enables paper orders.** Run one instance per agent and keep its external state directory across restarts. No key value belongs on the command line.

```sh
python3.13 -B -u -m bot.runner --live --commit8 COMMIT8 \
    --key-file ABSOLUTE_KEY_FILE --state-dir ABSOLUTE_RUNTIME_DIRECTORY
```

The optional `--once` stops after one live cycle. The user service template in `ops/week01@.service` uses the submitted commit prefix as its instance name. Adjust paths locally before installation. Neither service startup nor submission is automatic.

Monitor JSON lines and the external `heartbeat.json` for stale updates (over 180 seconds), blocked orders, missing feeds, fills and tag share. At least 10 window fills, at least 80% tagged accepted orders and zero out-of-class fills are mandatory. The planner cannot guarantee fills. The runner writes the counter and intent to `bot_state.json` before sending. It reconciles by client ID on restart and stops opening positions while a write is unresolved. Preserve the journal and inspect remote order history before resolving a persistent mismatch. Missing quotes freeze entry, with venue marks retained for stops. Network delays can extend the target polling intervals.
