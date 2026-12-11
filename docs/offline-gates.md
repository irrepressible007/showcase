# Offline gate scanning: a design

Not built. This note sets out the trade-off and what building it would take.

## The problem

Venue Wi-Fi and mobile data tend to fail exactly when thousands of people arrive at once. The scanner
calls the server for every ticket, so when the connection drops, nobody gets in.

The guarantee that one QR code admits one person depends on one place deciding: `redeem_ticket` turns
`valid` into `redeemed` with one conditional `UPDATE`, and only one gate can win it. A gate deciding on its
own can't know that another gate admitted the same screenshot a minute ago. Working offline and admitting
each ticket exactly once can't both be fully true, so the design has to choose how much of each to give up.

## What a gate can check on its own

**That a ticket is genuine.** Today the QR code carries an HMAC made with `SECRET_KEY`. A gate can't be
given that key: phones get lost, and the key signs every ticket. With an Ed25519 signature instead, gates
carry only the public key, so they can verify any ticket but forge none. The token grows by about 50
characters, which a QR code at error level M still holds comfortably.

**That a ticket hasn't been used at this gate.** The gate keeps its own list of what it has admitted.

It can't know what other gates have admitted.

## Options

1. **A ticket list per gate.** Each gate downloads the event's ticket ids and statuses before doors open,
   checks signatures offline and records its own scans. The same gate turns away a repeat, but a shared
   screenshot gets in at most once per gate while the connection is down. The exposure is bounded by the
   number of gates.
2. **Tickets assigned to gates.** Each ticket belongs to one gate, by tier or section, printed on the
   ticket ("VIP: Gate A"). Each gate is then the only judge of its own tickets, so its offline decisions are
   final. The cost is that people must use their assigned gate, which many venues already require.
3. **A server at the venue.** A laptop on the venue's network runs this same app against a local copy of
   the event's tickets. Gates talk to it rather than to the cloud, so there is still one judge and a
   failed internet uplink doesn't matter. It syncs with the cloud whenever it can. This keeps the
   guarantee intact, at the cost of a box someone must set up and look after.

## Catching up afterwards

Whatever the option, gates upload their scans once back online: ticket id, gate, device time and a
per-gate sequence number. The upload is idempotent on (gate, sequence number). The server applies the scans
in time order through the same conditional `UPDATE`. The first scan of a ticket wins; later ones are
logged as `already_redeemed` and flagged as offline conflicts. The organizer's report then shows how many
duplicate entries the outage actually let through, so the cost of option 1 is measured rather than guessed.

## Recommendation

Use option 3 when the organizer can run a box at the venue. Otherwise combine 1 and 2: assign tickets to
gates where the venue allows it, keep a list at every gate, and accept that during an outage a copied
ticket can get in at most once per gate, then shows up in the conflict report.

## What it would take

- Ed25519-signed ticket tokens, with the public key sent to scanners. Old HMAC tokens are still accepted
  online until the event ends.
- `GET /api/events/<slug>/manifest`: ticket ids, tiers, assigned gates and statuses, for a gate to cache.
- `POST /api/events/<slug>/scans`: a batch of offline scans, idempotent per gate and sequence number.
- `ScanLog` gains `gate`, `scanned_at` (device time, next to the server's `created_at`) and `offline_conflict`.
- The scanner page as an installable web app with a service worker, keeping its list and queued scans in
  IndexedDB.
