# Nexopay Core

The ticket-selling core of **Nexopay**, an event ticketing platform for Bangladesh, as a small Flask service:
checkout with stock holds, bKash / Nagad / SSLCommerz behind one payment interface, signed QR tickets, and a
gate scanner.

## The problem

Selling a limited number of seats in Bangladesh means taking money through several gateways that each work
differently. bKash needs a token grant and a server-side "execute". Nagad wants every request RSA-encrypted
and signed. Cards go through SSLCommerz, which posts the buyer back and then sends a separate IPN. Any of
these callbacks can be lost, retried or forged. The system has to:

- **never oversell** a tier, even when many buyers hit "pay" at the same moment;
- **never lose a payment**: one that is retried, duplicated, late or never confirmed must still end up as
  either tickets or a recorded refund;
- **never let one QR code admit two people**, because a screenshot of a ticket is as good as the ticket;
- **not let a script hold every seat** with made-up names, emails and numbers until real buyers give up.

## How it works

| Concern | Approach | Where |
|---|---|---|
| Overselling | No read-then-write. One conditional `UPDATE … SET held = held + n WHERE stock - sold - held >= n`; the losing request matches zero rows. A `CHECK (sold + held <= stock)` constraint backs it up. | `checkout.py` |
| State changes under races | Every transition (order pending→paid/expired, attempt →succeeded, ticket valid→redeemed) is a single compare-and-set `UPDATE`; exactly one racer wins. | `db.compare_and_set` |
| Seat hoarding | A hold lasts 3 minutes until the buyer reaches a gateway, then until a fixed deadline. Each network may hold at most 20 unpaid seats per event, counted by an HMAC of its address (IPv6 by /64). | `checkout.py`, `flow.start_payment` |
| One per person | A unique index on `(ticket_type, identity)` with identities by email *and* normalised phone, not an `if` in code. | `PurchaseClaim` |
| Many gateways | Providers are pure adapters (`initiate` / `confirm` / `verify`) that report an `Outcome`. They never touch orders. | `payments/base.py` |
| One success path | Every gateway, free orders and the reconciliation job all go through `record_success`, which is idempotent. A gateway transaction id is unique, so it can pay for only one attempt. | `fulfilment.py` |
| Late and duplicate money | A payment after the hold expired is honoured if stock remains, otherwise a `Refund` is recorded. A second payment for a paid order is recorded as a refund, never as extra tickets. | `fulfilment._accept_late_payment` |
| Lost callbacks | A cron job asks each gateway about attempts left unconfirmed and gives up after 24 h. | `payments/flow.reconcile` |
| Forged tickets | The QR code holds `ticket-id.HMAC-SHA256`. A printed 10-character code is the fallback. | `tickets.py` |
| Double entry | Redemption is one conditional `UPDATE`. A second scan, or two gates scanning at once, gets "Already used". Every scan is logged. | `tickets.redeem_ticket` |

Seat hoarding has no complete fix without verified identities, so these defences only raise its cost.
An order that never reaches a gateway, the usual shape of a hoarding script, gives its seats back in 3 minutes
instead of 10; starting a payment moves the hold to `pay_by` and no further, so retrying can't keep seats
forever. The per-network limit is deliberately generous because Bangladeshi carriers put many real buyers behind
one address (carrier-grade NAT), and a script with many addresses gets past it. It is also a plain count rather
than an atomic guard: two racing requests overshoot by an order each, which doesn't matter for a rate limit, while
stock keeps its atomic guard. The real fixes cost money or friction: an SMS one-time code at checkout, which
proves the phone number that the one-per-person rule already keys on, or a queue that admits buyers in batches
when sales open.

Callback parameters are never trusted: each adapter confirms success with the gateway's own API and checks
the invoice and amount before reporting it.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env                                   # set SECRET_KEY; the mock gateway is on
flask --app nexopay_core init-db
flask --app nexopay_core seed-demo                     # prints buy and scan URLs, and scanner keys
flask --app nexopay_core run
```

Open `/events/robotics-fest` and buy with **Test payment**. The order page shows QR codes. Open
`/scan/robotics-fest` and enter the scanner key printed by `seed-demo`. Paste a ticket's code to check it in,
then paste it again.

Real gateways switch on when their credentials are set (see `.env.example`); all default to sandbox mode.

## Tests

```bash
pytest
```

52 tests cover overselling, the one-per-person rule, hold expiry, idempotent and duplicate payments, late
payments, reconciliation, each gateway adapter against a fake HTTP client, and the whole flow over HTTP. The
Nagad tests generate real RSA key pairs and check that requests are encrypted to the gateway and signed by us.

The concurrency tests start up to 12 threads at once. SQLite runs one write transaction at a time, so locally
they only show the logic holds when transactions are serialized. To race the transactions for real, run
against Postgres:

```bash
TEST_POSTGRES_URL=postgresql+psycopg://user:pass@localhost/nexopay_test pytest   # needs .[postgres]
```

CI (`.github/workflows/tests.yml`) runs the suite on both databases.

## Deploy

```bash
docker build -t nexopay-core .
docker run -p 8000:8000 --env-file .env nexopay-core                    # gunicorn, 3 workers
docker run --env-file .env nexopay-core flask --app nexopay_core init-db
```

Use Postgres in production (`DATABASE_URL=postgresql+psycopg://…`). `init-db` applies the migrations in
`nexopay_core/migrations`, so it is safe to run on every deploy. After changing a model, run
`flask --app nexopay_core new-migration "what changed"` and review the script it writes; a test fails if the
models and the migrations ever disagree.

Two cron jobs keep holds and payments honest:

```cron
* * * * *   flask --app nexopay_core expire-holds
*/3 * * * * flask --app nexopay_core reconcile
```

Stock doesn't depend on the first job running on time: before it reserves anything, checkout releases the
expired holds of the event it is selling, and the event page already counts them as available. On a host
without cron, holds still come back.

## Layout

```
nexopay_core/
  models.py        events, ticket tiers, orders, claims, payment attempts, tickets, scan log
  db.py            engine setup, atomic(), compare_and_set()
  schema.py        migrations (Alembic); scripts in migrations/versions/
  checkout.py      stock holds, one-per-person claims, hold expiry
  fulfilment.py    the single "payment succeeded" contract; late and duplicate payments
  tickets.py       signed QR tokens, redemption, gate counts
  payments/
    base.py        PaymentProvider interface, Outcome, Redirect
    flow.py        start payment, handle callbacks, reconcile
    bkash.py  nagad.py  sslcommerz.py  mock.py
    http.py        timeouts, PaymentError, token cache
  web.py           Flask routes: buying, gateway callbacks, scanner API
  cli.py           init-db, seed-demo, expire-holds, reconcile
tests/
```

## Not included

The full Nexopay platform also has accounts, organizer onboarding and dashboards, a staff control room,
emailed PDF tickets, refunds paid through gateway APIs, Bangla/English content and the Upay and Pathao Pay
gateways. They are left out to keep this to the part worth discussing. Without accounts here, the
unguessable order URL is the buyer's key to their tickets.

## Provenance

Nexopay itself is a Django application. This repository re-implements its core on Flask and SQLAlchemy so it
can be read in one sitting. The gateway adapters and the redemption logic are ported from it; checkout,
fulfilment and the payment flow were restructured along the way. Both codebases were written with the help
of an AI coding assistant (Claude Code).
