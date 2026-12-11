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
| Paying refunds back | A refund goes to its gateway at most once: a compare-and-set claims it before the request is sent. If the reply is lost, the refund is looked up later, never sent again blind. An answer that might mean money moved without our knowing goes to a person. | `refunds.py` |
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
then paste it again. On a phone, **Scan with camera** reads the QR code instead: with the browser's own QR
reader where there is one (Chrome on Android), otherwise with jsQR (Safari on iPhone, desktop browsers),
loaded only then and pinned by its hash. Browsers allow the camera only over HTTPS or on localhost.

Real gateways switch on when their credentials are set (see `.env.example`); all default to sandbox mode.

## Tests

```bash
pytest
```

94 tests cover overselling, the one-per-person rule, hold expiry and the hoarding limits, idempotent and
duplicate payments, late payments, reconciliation, refunds sent at most once (lost replies and racing workers
included), each gateway adapter against a fake HTTP client, the migrations against the models, and the whole
flow over HTTP. The Nagad tests generate real RSA key pairs and check that requests are encrypted to the
gateway and signed by us.

The concurrency tests start up to 12 threads at once. SQLite runs one write transaction at a time, so locally
they only show the logic holds when transactions are serialized, and one refund race test runs only on
Postgres. To race the transactions for real, run against Postgres:

```bash
TEST_POSTGRES_URL=postgresql+psycopg://user:pass@localhost/nexopay_test pytest   # needs .[postgres]
```

CI (`.github/workflows/tests.yml`) runs the suite on both databases.

### Load test

`scripts/loadtest.py` makes the same claim over real HTTP: it adds a one-tier event, sends every buyer through
checkout and the mock gateway at once, then checks the database. Against `docker compose up` (gunicorn with 3
sync workers and Postgres 17, in Docker on a laptop):

```text
$ MAX_HELD_PER_CLIENT=0 docker compose up -d       # every test buyer comes from one address
$ python scripts/loadtest.py --database-url postgresql+psycopg://postgres:postgres@localhost:5432/nexopay \
      --buyers 2000 --stock 200 --concurrency 200
2000 buyers for 200 seats, 200 at a time, in 9.2s
   1800  sold out
    200  ticket
checkout latency: median 731 ms, p95 1028 ms, max 1698 ms
database: sold 200, held 0, tickets 200, paid orders 200
  ok  nothing oversold
  ok  every seat sold (200)
  ok  one ticket per paid order
  ok  no hold left behind
  ok  every buyer told 'ticket' got one
```

CI runs it on every push with 1,000 buyers for 100 seats and fails if any check does.

## Deploy

```bash
docker compose up --build        # Postgres and the app on http://localhost:8000, demo events seeded
```

The image's start script (`docker/start.sh`) applies migrations and serves with gunicorn on `$PORT`.
`SEED_DEMO=true` adds the demo events, and `RUN_JOBS=true` runs the cron jobs below inside the container, for
hosts without cron. `/healthz` answers once the app can reach its database.

For a public demo, `render.yaml` sets up the app and a Postgres database on Render's free plan, paying with the
mock gateway: New → Blueprint, choose the repository, then set `SITE_URL` to the service's address. It sets
`PROXY_HOPS=1` so the hold limit sees each buyer's own address behind Render's proxy; elsewhere, set it to the
number of proxies in front of the app, or leave it at 0 when there are none.

Use Postgres in production (`DATABASE_URL=postgresql+psycopg://…`; a host's `postgres://` URL works too).
`init-db` applies the migrations in `nexopay_core/migrations`, so it is safe to run on every deploy. After
changing a model, run `flask --app nexopay_core new-migration "what changed"` and review the script it writes;
a test fails if the models and the migrations ever disagree.

Three cron jobs keep holds, payments and refunds honest:

```cron
* * * * *    flask --app nexopay_core expire-holds
*/3 * * * *  flask --app nexopay_core reconcile
*/10 * * * * flask --app nexopay_core process-refunds
```

Stock doesn't depend on the first job running on time: before it reserves anything, checkout releases the
expired holds of the event it is selling, and the event page already counts them as available. On a host
without cron, holds still come back.

## Refunds

A payment that can't become tickets (a duplicate, or one that arrived after its tier sold out) is owed back.
`process-refunds` pays it through the gateway it came from:

| Status | Meaning | What happens next |
|---|---|---|
| `due` | recorded, not sent yet | the next run sends it |
| `processing` | sent, or perhaps sent if the reply was lost | looked up after 5 minutes, and again until it settles |
| `refunded` | the gateway paid it | nothing; the buyer's order page says so |
| `failed` | the gateway refused, so no money moved | `retry-refund ID` once the cause is fixed |
| `review` | unclear whether money moved, or the gateway has no refund API (Nagad, here) | a person checks the merchant panel, then runs `retry-refund ID` or `mark-refunded ID --reference …` |

`flask --app nexopay_core refunds` lists every refund not yet paid and what it is waiting for. bKash refunds
settle at once and can be looked up by the original payment, so a lost reply sorts itself out. SSLCommerz
settles later and finds a refund only by the id from its reply, so a refund whose reply was lost goes to review.
The refund calls follow each gateway's published API and are tested against a fake HTTP client, like the
payment adapters; try them in the sandbox before relying on them.

## Layout

```
nexopay_core/
  models.py        events, ticket tiers, orders, claims, payment attempts, tickets, scan log
  db.py            engine setup, atomic(), compare_and_set()
  schema.py        migrations (Alembic); scripts in migrations/versions/
  checkout.py      stock holds, one-per-person claims, hold expiry
  fulfilment.py    the single "payment succeeded" contract; late and duplicate payments
  refunds.py       paying refunds through the gateways, once each
  tickets.py       signed QR tokens, redemption, gate counts
  payments/
    base.py        PaymentProvider interface, Outcome, Redirect, RefundResult
    flow.py        start payment, handle callbacks, reconcile
    bkash.py  nagad.py  sslcommerz.py  mock.py
    http.py        timeouts, PaymentError, token cache
  web.py           Flask routes: buying, gateway callbacks, scanner API
  cli.py           init-db, seed-demo, cron jobs, refund commands
tests/
scripts/loadtest.py  many buyers, few seats, over HTTP
docker/start.sh      container start: migrate, optionally seed and run jobs, serve
docs/                design notes
```

## Not included

The full Nexopay platform also has accounts, organizer onboarding and dashboards, a staff control room,
emailed PDF tickets, Bangla/English content and the Upay and Pathao Pay gateways. They are left out to keep
this to the part worth discussing. Without accounts here, the unguessable order URL is the buyer's key to
their tickets. Gates need a connection to check tickets in; `docs/offline-gates.md` designs an offline mode
and what it would cost.

## Provenance

Nexopay itself is a Django application. This repository re-implements its core on Flask and SQLAlchemy so it
can be read in one sitting. The gateway adapters and the redemption logic are ported from it; checkout,
fulfilment and the payment flow were restructured along the way. Both codebases were written with the help
of an AI coding assistant (Claude Code).
