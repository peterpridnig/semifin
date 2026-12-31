# SemiFin trade journal — howto (S24)

Record your broker fills so proposals stay depot-aware. This is a **journal**:
it never places orders — you trade at your broker as always, then log what
happened. Every command below assumes you are on mini (or ask NORI / an agent
session to run it there).

**One currency: EUR (§7.2d).** The account carries a single EUR cash balance.
Prices you record are the **venue quote** — whatever the exchange quoted
(EUR German venues, CHF on SIX, USD on Nasdaq) — and the CLI converts the
cash impact to EUR at the offline §7 rate (or your `--fx-rate` override).
You never pass `--currency` for a normal fill.

The command lives at `~/semifin/scripts/trade.py`. Short form used below:

    T="~/semifin/.venv/bin/python ~/semifin/scripts/trade.py"

Contract: the FIRST output line is `ok …` (exit 0) or `error: …` (exit 1);
nothing reads stdin; `--dry-run` previews and writes nothing. `buy`/`sell`
accept `--json` for a single-line `ok {json}` payload.

## 1. Record a buy

    $T buy IFX.DE 50 41.20 --fee 2.90
    ok 101 IFX.DE BUY 50 @ 41.2 fee 2.9 EUR
    cash EUR 10000 -> 9759.1
    position IFX.X 50 @ 41.2 (FIFO)

- qty, price and fee are exact decimals — never rounded.
- Price/fee are in the **venue quote** (here EUR); the cash line is EUR.
  A US-listing fill shows both: `ok 103 MXL BUY 100 @ 58.35 fee 1.95 USD` +
  `cash EUR … -> …` (converted at the §7 rate).
- Override the rate when you disagree with it: `--fx-rate 0.89` (USD per
  EUR equivalent as emitted in the output). The note row records the rate
  either way.
- Skip cash entirely: `--no-cash` (still bumps `as_of`); a warning appears
  when the venue quote has no offline §7 rate.
- Different timestamp: `--ts "2026-12-29 14:32"` (naive = Europe/Vienna).
- A note for later: `--note "Tradegate, limit 41.30"`.

## 2. Preview before recording

    $T sell MXL 40 63.10 --fee 1.95 --dry-run
    would record: MXL SELL 40 @ 63.1 fee 1.95 USD
    cash EUR 10459.15 -> 12345.6
    position after: MXL 40 @ 58 (FIFO)
    (nothing written)

The same preview for a EUR venue shows `EUR` in the would-record line.
Currency mismatches are refused: asking for an `IFX.DE` fill "in USD"
errors out (`error: …venue quote…`), and the cash balance itself can only
be touched in EUR.

## 3. Record a sell

    $T sell MXL 40 63.10 --fee 1.95
    ok 102 MXL SELL 40 @ 63.1 fee 1.95 USD
    cash EUR 10459.15 -> 12345.6
    position MXL 40 @ 58 (FIFO)

Selling more than the journal says you hold is rejected:

    error: holdings ledger: SELL exceeds held qty at row id=None

## 4. Mistake? Undo it

Undos are newest-first per symbol (FIFO stays valid):

    $T undo 102
    ok removed 102 MXL SELL 40 @ 63.1
    cash EUR restored: 10459.15

The `restored` value is the EUR balance from **before** the fill (the row
tags the after-value and the §7.2d FX rate it used; undo backs the fill
out at that same rate). Undoing a row without a cash tag leaves cash
untouched and says so.

## 5. Set the account cash directly

After deposits, withdrawals, dividends or a correction — always EUR:

    $T cash EUR 10000
    ok cash EUR = 10000 (was 10459.15)

A non-EUR amount is refused (§7.2d: one balance, in the account currency).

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

## 7.1 §7.2d FX rates (where they come from)

Cash conversion uses the offline §7 rate store (`config/watchlist.yaml`
`fx:` pairs → `data/candles`), the same source the depot marks use. If the
venue of a fill has no rate there yet, the fill still records but the cash
line shows a warning and skips the balance update (`--no-cash` implied) —
record it again with the rate you got from your broker via `--fx-rate`.
Proposals and every user-facing page state cash in EUR only; per-share
levels show the venue quote with a tag when it is not EUR.

## 8. Let NORI (the bot) do it for you

One line in the chat; nothing interactive, safe to pipe:

    @nori run on mini:
    ~/semifin/.venv/bin/python ~/semifin/scripts/trade.py buy MXL 100 58.35 --fee 1.95

No `--currency` needed — the price is the venue quote (USD here for MXL),
the cash line comes back in EUR automatically. NORI quotes back the
`ok ...` / `error: ...` line. For anything bigger than a straightforward
fill, NORI will first show you the `--dry-run` output.

## Reference: every subcommand

    trade.py buy  <SYM> <QTY> <PRICE> [--fee F] [--ts ISO] [--note "..."]
                  [--fx-rate R] [--no-cash] [--dry-run] [--json]
    trade.py sell <SYM> <QTY> <PRICE> [... same flags]
    trade.py undo <ROW-ID> [--dry-run]
    trade.py cash EUR <AMOUNT> [--dry-run]
    trade.py list [--symbol SYM] [--limit N] [--json]
    trade.py show [--json]
    trade.py help

## Keep the two depots in step

The depot lives per machine (`data/state.db` + `config/depot.yaml` are
git-ignored) — this repo checkout and mini each have their own copy, and
NORI reads mini's. Record every fill **on mini** (that is the one NORI and
the production loop see); if you also ran a fill locally, replay the same
commands on mini or vice versa. One caveat when replaying: row ids differ
between hosts and `undo` is newest-row-only per host.
