# SemiFin trade journal — howto (S24)

Record your broker fills so proposals stay depot-aware. This is a **journal**:
it never places orders — you trade at your broker as always, then log what
happened. Every command below assumes you are on mini (or ask HAL / an agent
session to run it there).

The command lives at `~/semifin/scripts/trade.py`. Short form used below:

    T="~/semifin/.venv/bin/python ~/semifin/scripts/trade.py"

Contract: the FIRST output line is `ok …` (exit 0) or `error: …` (exit 1);
nothing reads stdin; `--dry-run` previews and writes nothing. `buy`/`sell`
accept `--json` for a single-line `ok {json}` payload.

## 1. Record a buy

    $T buy IFX.DE 50 41.20 --fee 2.90
    ok 101 IFX.DE BUY 50 @ 41.2 fee 2.9 EUR
    cash EUR 10000 -> 7937.1
    position IFX.DE 50 @ 41.2 (FIFO)

- qty, price and fee are exact decimals — never rounded.
- Defaults: currency EUR, timestamp = now, fee 0.
- Different timestamp: `--ts "2026-12-29 14:32"` (naive = Europe/Berlin).
- A note for later: `--note "Tradegate, limit 41.30"`.
- Don't touch the cash balance: add `--no-cash` (still bumps `as_of`).

## 2. Preview before recording

    $T sell MXL 40 63.10 --fee 1.95 --dry-run
    would record: MXL SELL 40 @ 63.1 fee 1.95 EUR
    cash EUR 10459.15 -> 12981.2
    position after: MXL 40 @ 58 (FIFO)
    (nothing written)

## 3. Record a sell

    $T sell MXL 40 63.10 --fee 1.95
    ok 102 MXL SELL 40 @ 63.1 fee 1.95 EUR
    cash EUR 10459.15 -> 12981.2
    position MXL 40 @ 58 (FIFO)

Selling more than the journal says you hold is rejected:

    error: holdings ledger: SELL exceeds held qty at row id=None

## 4. Mistake? Undo it

Undos are newest-first per symbol (FIFO stays valid):

    $T undo 102
    ok removed 102 MXL SELL 40 @ 63.1
    cash EUR restored: 10459.15

The `restored` value is the balance from **before** the fill (the row tags
the after-value; undo backs the fill out). Undoing a row without a cash tag
leaves cash untouched and says so.

## 5. Set the account cash directly

After deposits, withdrawals, dividends or a correction:

    $T cash EUR 10000
    ok cash EUR = 10000 (was 10459.15)

## 6. Look at history and positions

    $T list --limit 10     # journalled rows, newest first
    $T list --symbol MXL   # one symbol only
    $T show                # as_of, cash block, every watchlist position
    $T show --json         # machine-readable depot state

`show` merges depot.yaml positions with the ledger: a symbol that exists
only in the journal appears with `source=ledger`, yaml-only with
`source=yaml`.

## 7. Seeding a symbol held before this journal

A sell needs journalled history (typo protection). Seed the opening lot
first, without touching cash and with the ORIGINAL timestamps:

    $T buy MXL 100 58.35 --ts 2026-06-03T10:12 --no-cash

## 8. Let HAL (the bot) do it for you

One line in the chat; nothing interactive, safe to pipe:

    @hal run on mini:
    ~/semifin/.venv/bin/python ~/semifin/scripts/trade.py buy MXL 100 58.35 --fee 1.95

HAL quotes back the `ok ...` / `error: ...` line. For anything bigger than a
straightforward fill, HAL will first show you the `--dry-run` output.

## Reference: every subcommand

    trade.py buy  <SYM> <QTY> <PRICE> [--fee F] [--currency CCY]
                  [--ts ISO] [--note "..."] [--no-cash] [--dry-run] [--json]
    trade.py sell <SYM> <QTY> <PRICE> [... same flags]
    trade.py undo <ROW-ID> [--dry-run]
    trade.py cash <CCY> <AMOUNT> [--dry-run]
    trade.py list [--symbol SYM] [--limit N] [--json]
    trade.py show [--json]
    trade.py help

## Keep the two depots in step

The depot lives per machine (`data/state.db` + `config/depot.yaml` are
git-ignored) — this repo checkout and mini each have their own copy, and
HAL reads mini's. Record every fill **on mini** (that is the one HAL and
the production loop see); if you also ran a fill locally, replay the same
commands on mini or vice versa. One caveat when replaying: row ids differ
between hosts and `undo` is newest-row-only per host.
