# Studio 3 tačke API — v1 domain

Everything under `/api/v1`. Reads need a signed-in user (Bearer token),
writes need `member`, deleting what other rows hang off needs `admin`.
The live schema is at `/docs` (OpenAPI); this file explains the shapes and
the flows the screens are built on.

Conventions:

- **Money** is a float on the wire (two decimals at most). Sums are per
  currency and never converted.
- **Times** are ISO, with Belgrade's offset (`2026-12-10T18:00:00+01:00`). A
  time sent without an offset is read as Belgrade's. **Dates** (`date`,
  `sold_on`, …) are plain `YYYY-MM-DD`. "Today" is Belgrade's.
- **Errors**:
  - **422**: a rule was broken. `detail` is a sentence for her, e.g.
    `"11 700 RSD was paid for this booking — at most that can go back"`.
  - **409**: a conflict, such as already on this session, or in use (archive
    instead).
  - **404**: not found. **403**: not allowed for this role.
- **PATCH** changes only the fields it names. Sending `null` on a field that
  must hold a value is a 422.
- **Someone** (`ClientRef`): anywhere a payer or a person is asked for, send
  `{"client_id": …}` for someone already in the book. Otherwise send
  `{"name": "Ana", "phone"?, "email"?, "instagram"?, "kind"?: "person"|"company", "channel"?}`
  and a new profile is made. The API never matches people by name.
- **Payment taken with the thing** (`PaymentIn`): every field is optional,
  and `{}` means "paid in full, in cash, today".

  ```json
  {
    "amount": 15300,        // default: what is still due
    "account_id": "…",      // default: the cash jar
    "date": "2026-12-10",   // default: today (the legacy /pay: the session's day)
    "category_id": "…",     // default: the one that fits (below)
    "note": "…",            // default: "Studio · Wheel throwing · Thu 10 Dec 18:00"
    "needs_invoice": true   // default: true when the payer is a company
  }
  ```

  Each income category is found by name, falling back to "Other income":

  | Paid for | Category |
  |---|---|
  | workshop | Workshop |
  | course block, or a single course class | Course |
  | event | Birthday party, Team building or Other income, by `event_type` |
  | service sale | Services (kiln firing…) |
  | voucher | Voucher |
  | product sale | Product sale |

## Payment state (worked out, never stored)

Every booking, course block, voucher and sale has a `payment`:

```json
{ "total": 15300, "paid": 11700, "refunded": 3600, "vouchers": 0, "due": 0, "status": "paid" }
```

- `paid` is the sum of the income lines pointing at the thing, minus the
  refunds pointing at it.
- `vouchers` is the value of the vouchers redeemed on it (no money).
- `due` = total − paid − vouchers. It is negative when overpaid, and `null`
  when there is no total.
- `status` is one of:
  - `unpaid`
  - `partly_paid`
  - `paid`
  - `in_block`: a class paid by its course block
- A booking is also settled when it was **marked paid** with no line
  (`marked_paid: true`, the old "paid outside the book").

Deleting a payment line in Money makes the thing unpaid again. The book is
the truth.

---

## Team — `/team`

| | |
|---|---|
| `GET /team?include_inactive=true&month=YYYY-MM` | `TeamRead[]`: `{id, name, color, active, sort_order}`. With `month`, also `sessions` (how many they ran) and `payouts` (`[{currency, amount}]`). Milica, Tijana and Stefan are seeded. |
| `POST /team` | `{name, color?, active?, sort_order?}` |
| `PATCH /team/{id}` | `active: false` archives. |
| `DELETE /team/{id}` | Admin. 409 while they ran a session or were paid out. |

## Programs — `/studio/programs`

`ProgramRead`:

```
{id, name, kind: workshop|course|event|service, event_type: birthday|team_building|other|null,
 price, child_price, currency, classes_per_block, capacity, duration_minutes,
 description, color, archived, sort_order, session_count, upcoming_count, last_session}
```

- An event gets `event_type: "other"` unless one is given. Other kinds have
  `null`.
- A course gets `classes_per_block: 4` unless a number is given. Other kinds
  have `null`.
- `child_price` null means a child pays the adult price.

| | |
|---|---|
| `GET /studio/programs?kind=` | All of them, archived ones included. |
| `POST /studio/programs` | `{name, kind, price?, child_price?, event_type?, classes_per_block?, capacity?, duration_minutes?, …}` |
| `GET` / `PATCH /studio/programs/{id}` | A course with blocks cannot change kind (422). |
| `DELETE /studio/programs/{id}` | Admin. 409 while it has sessions, blocks or vouchers; archive it instead. |

## Sessions — `/studio/sessions`

`SessionRead`:

```
{id, program_id, program: {id, name, kind, event_type, color, price, child_price, currency},
 title, starts_at, ends_at, rescheduled_from, capacity, effective_capacity,
 led_by, team: [{id, name, color}], note, status: planned|done|cancelled,
 taken, attended, no_show, booking_count, paid, unpaid}
```

- `taken`: the seats of the bookings that are not cancelled.
- `attended` and `no_show`: counted per person, so a named attendee can
  differ from their group.
- `booking_count`: group orders that are not cancelled.
- `paid`: the bookings that are settled.
- `unpaid`: the bookings that came but are not settled.

`SessionDetail` is a `SessionRead` plus:

- `bookings: BookingRead[]`, sorted A–Z by payer;
- `money: [{currency, income, costs, result}]`;
- `costs: EntryBrief[]`.

| | |
|---|---|
| `GET /studio/overview?from=&to=` | The agenda. A week from today unless a range is given. Returns `{start, end, sessions, session_count, taken, capacity, unpaid}`. |
| `GET /studio/sessions?from=&to=&program_id=&status=&kind=` | Oldest first. |
| `POST /studio/sessions` | `{program_id, starts_at, ends_at? \| duration_minutes?, capacity?, team_ids?, led_by?, title?, note?, status?}` |
| `POST /studio/sessions/series` | A course's weeks: `{program_id, starts_at, count, weekdays?, every_weeks?, team_ids?, …}` |
| `GET /studio/sessions/{id}` | `SessionDetail` |
| `PATCH /studio/sessions/{id}` | `team_ids` replaces the team. Moving `starts_at` without `ends_at` keeps the length. Moving a session that has bookings sets `rescheduled_from` (the first planned start); moving it back there clears it. |
| `DELETE /studio/sessions/{id}` | 409 while anyone is booked on it. Cancel it instead (`status: cancelled`). |
| `POST /studio/sessions/{id}/attended` | Everyone still `booked` came, named attendees included, and the session is `done`. Returns `{session, changed}`. |

## Bookings — a group order

`BookingRead`:

```
{id, session_id, client_id, client_name, client_kind, client_visits, client_regular,
 payer_attends, status: booked|attended|no_show|cancelled,
 adults, children, seats, cancelled_adults, cancelled_children,
 adult_price, child_price, discount_amount, discount_percent, subtotal, total, currency,
 marked_paid, payment, paid, money_entry_id,
 payments: EntryBrief[], vouchers: [{id, code, value, currency}],
 attendees: [{id, client_id, name, child, status, effective_status}],
 moves: [{id, from_session_id, to_session_id, from_starts_at, to_starts_at, moved_at, note}],
 enrollment_id, is_makeup, note, created_at}
```

How the fields work:

- **Total** = adults × adult price + children × child price − discount.
  - The child price falls back to the adult price.
  - The discount is an amount or a percent, not both.
  - The total is null while there is no price.
- **Total given with seat prices**: when `total` is sent and there is a seat
  price (in the request or the program), the discount is set so that the
  total comes out right. A total above the subtotal is a 422.
- **Lump sum**: when `total` is sent and there is no seat price anywhere, the
  total is the agreed sum for the whole booking (`adult_price` is null).
  This is how an event at one price is booked.
- **The payer** counts as an adult seat when `payer_attends` (default: yes,
  unless there are no adult seats).
- **Attendees** are the others, by name. Named adults (payer included) and
  named children must fit the seats (422 otherwise).
- **Attendee status**: an attendee's `status` null means they follow the
  booking. `effective_status` is the status that applies to them.
- **`paid`** is true when the booking is settled.
- **`money_entry_id`** is the first income line, kept for the first version's
  screens.
- **The same payer** twice on one session is a 409.

| | |
|---|---|
| `POST /studio/sessions/{id}/bookings` | **Book a group with its payment** (`BookingCreate`, below). Returns `BookingResult {booking, warning?, message?, entry?}`. `warning` covers over capacity and a voucher for another program. |
| `GET /studio/bookings/{id}` | `BookingResult` |
| `PATCH /studio/bookings/{id}` | `{status?, payer_attends?, adults?, children?, adult_price?, child_price?, discount_amount?, discount_percent?, total?, currency?, note?}`. The total follows the changes. The currency stays while money hangs off the booking. |
| `DELETE /studio/bookings/{id}` | For a mistake only. 409 while money or a voucher hangs off it; use `/cancel` instead. |
| `POST /studio/bookings/{id}/attendees` | `AttendeeIn[]`: `[{client_id \| name…, child?, status?}]` |
| `PATCH /studio/attendees/{id}` | `{child?, status?}`. One of the group was a no-show. |
| `DELETE /studio/attendees/{id}` | Takes the name off. The seat stays. |
| `POST /studio/bookings/{id}/move` | `{session_id, note?}`. **Move** (below). |
| `POST /studio/bookings/{id}/cancel` | `{adults?, children?, attendee_ids?, refund?: RefundIn, note?}`. **Partial cancel with refund** (below). |
| `POST /studio/bookings/{id}/refund` | `RefundIn {amount, account_id?, date?, note?}`. Money back without cancelling seats. |
| `POST /studio/bookings/{id}/pay` | The first version's "mark paid": `{amount?, account_id?, date?, record?}`. Writes the income line for what is due, dated on the session's day. `record: false` marks it paid with no line. Refusals: 409 when already settled; 422 when there is no price and no amount; 422 for a class (use its block). |
| `DELETE /studio/bookings/{id}/pay` | Unmarks it and deletes the income lines it wrote. Refusals: 409 when a refund exists; 409 when nothing is marked. |

`BookingCreate`, a `ClientRef` for the payer plus:

```json
{
  "name": "Jovana", "adults": 3, "children": 2,
  "adult_price": 4000, "child_price": 2500,      // default: the program's
  "discount_percent": 10,                        // or discount_amount, or total
  "attendees": [{"name": "Mila", "child": true}],
  "voucher_ids": ["…"],                          // redeemed on it
  "payment": {}                                  // optional: taken at once
}
```

## Clients — `/studio/clients`

`ClientRead`:

```
{id, kind: person|company, name, phone, email, instagram, tax_id, birthday, notes,
 tags, channel: instagram|website|recommendation|walk_in|other|null, source, archived, created_at,
 stats: {visits, bookings, no_shows, cancelled, moved, upcoming, first_visit, last_visit,
         next_session, programs, paid: [{currency, amount}], vouchers_bought,
         vouchers_received, course_blocks, regular}}
```

`ClientDetail` is a `ClientRead` plus:

- `history`: `Visit[]`, newest first. A visit is one booking, with
  `role: payer|attendee` and their own `status`, `seats`, `total` and
  `payment_status`.
- `payments`: `EntryBrief[]`, the lines with them as the client.
- `vouchers`: `[{id, code, role: bought|received, value, currency, status, sold_on, other_name}]`.

| | |
|---|---|
| `GET /studio/clients?q=&kind=&sort=last_visit\|visits\|name&include_archived=&limit=` | `q` searches name, phone, e-mail, Instagram and tags. |
| `POST /studio/clients` | `ClientCreate` (`kind` defaults to `person`). |
| `GET` / `PATCH /studio/clients/{id}` | `ClientDetail` |
| `DELETE /studio/clients/{id}` | Admin. 409 while bookings, blocks, vouchers, sales or payments hang off it; archive instead. |
| `GET /studio/tags` | Client tags, most used first. |
| `GET /studio/leaders` | Names for the free-text "led by": the team, then anyone typed before. |

The first version's `/studio/participants*` is **renamed** to
`/studio/clients*`. There are no aliases. Booking fields renamed the same
way:

| First version | Now |
|---|---|
| `participant_id` | `client_id` |
| `participant_name` | `client_name` |
| `participant_visits` | `client_visits` |
| `participant_regular` | `client_regular` |
| `price` | `adult_price` (with `total`) |
| `paid` (stored) | `paid` (derived) and `payment` |

## Course blocks — `/studio/enrollments`

`EnrollmentRead`:

```
{id, program, client (the payer), members: [{client_id, name, used, attended, no_shows,
 booked, cancelled, left, to_schedule}], classes_per_block, price, discount_amount,
 discount_percent, total, currency, payment, payments, vouchers,
 classes: [{booking_id, session_id, starts_at, client_id, status, is_makeup}],
 starts_on, status: active|finished|cancelled, note, created_at}
```

- **Used** = attended + no-shows.
- **Left** = the block − used.
- **To schedule** = the block − used − booked.

A class cancelled in time is not used, which frees a make-up.

| | |
|---|---|
| `GET /studio/enrollments?program_id=&client_id=&status=&from=&to=` | `EnrollmentResult[]` |
| `POST /studio/enrollments` | `{client_id \| name…, program_id, members?: ClientRef[], classes_per_block?, price?, discount_*?, total?, first_session_id? \| session_ids?, starts_on?, payment?, voucher_ids?}`. Members default to the payer. Each member is booked on the course's next `classes_per_block` sessions from `first_session_id`. The price is per member. A `total` below price × members becomes the discount (a family price). |
| `GET` / `PATCH /studio/enrollments/{id}` | The PATCH takes price, discount, total, classes (not below what a member used or booked), status and note. |
| `DELETE /studio/enrollments/{id}` | 409 once money, a voucher or a class that happened hangs off it. |
| `POST /studio/enrollments/{id}/classes` | `{client_id, session_id, makeup?: true}` books a make-up or a class not yet booked. 422 when the member has nothing left to schedule. |

Classes are bookings. Cancel one with `POST /studio/bookings/{id}/cancel`
and move one with `/move`; the class must stay in the same course. To pay,
use `POST /studio/payments` with `enrollment_id`.

## Events — `/studio/events`

`EventRead`:

```
{session: SessionRead, booking: BookingRead, event_type, agreed, payment,
 advances: EntryBrief[], costs: EntryBrief[], money: [{currency, income, costs, result}]}
```

| | |
|---|---|
| `GET /studio/events?from=&to=` | The sessions of event programs. |
| `POST /studio/events` | **Record an event with its advance** in one request: `{program_id, starts_at, ends_at?, title?, team_ids?, client_id \| name, kind?: company, adults?, children?, payer_attends?, adult_price? \| total?, advance?: PaymentIn}`. Returns `EventResult {event, warning?, entry?}`. |
| `GET /studio/events/{session_id}` | `EventRead` |

- **Costs** are expenses in Money with `session_id` set to the event's
  session, for example clay bought from the advance.
- **Result** = income (net of refunds) − costs.
- **The rest** is paid later with `POST /studio/payments {booking_id}`.

## Vouchers — `/studio/vouchers`

`VoucherRead`:

```
{id, code, buyer_id, buyer_name, recipient_id, recipient_name, program_kind, program_id,
 program_name, value, currency, channel, sold_on, valid_until,
 status: sold|redeemed|expired, redeemed_on, redeemed_booking_id, redeemed_enrollment_id,
 redeemed_for, payment, payments, note, created_at}
```

| | |
|---|---|
| `GET /studio/vouchers?status=&client_id=&q=&from=&to=` | Newest first. |
| `POST /studio/vouchers` | **Sell a voucher with its payment**: `{buyer: ClientRef, recipient_id? \| recipient_name?, program_kind? (workshop) \| program_id?, value? (the program's price), currency?, channel? (the buyer's), sold_on? (today), valid_until?, code? (V-YYYY-NNN), payment?}` |
| `GET` / `PATCH /studio/vouchers/{id}` | Recipient, validity, value, code, note, and `status: expired` or `status: sold`. |
| `DELETE /studio/vouchers/{id}` | 409 once paid or used. |
| `POST /studio/vouchers/{id}/redeem` | `{booking_id \| enrollment_id, date?}`. Its value counts toward that booking's or block's `payment.vouchers`. **No new money.** |
| `DELETE /studio/vouchers/{id}/redeem` | Back to sold. |

Redeeming can also go with the booking: `voucher_ids` in `BookingCreate`
or `EnrollmentCreate`. The rules:

- A voucher can be used once (409).
- An expired voucher, or one in another currency, is a 422.
- A voucher for another program or kind is allowed; the response carries a
  `warning`.

## Sales — `/studio/sales`, `/studio/products`, `/studio/sales-points`

| | |
|---|---|
| `GET /studio/sales-points` | The studio first (made on first read), then the shops: `{id, name, kind: studio\|shop, note, archived, sort_order}` |
| `POST` / `PATCH` / `DELETE /studio/sales-points[/{id}]` | Delete is a 409 once it has sales; archive it instead. |
| `GET` / `POST` / `PATCH` / `DELETE /studio/products[/{id}]` | `{id, name, price, currency, archived, sort_order}`. Delete is a 409 once sold. |
| `GET /studio/sales?from=&to=&kind=&sales_point_id=&client_id=` | `SaleRead[]` |
| `POST /studio/sales` | **Record a product sale with its payment** (below). |
| `GET` / `PATCH` / `DELETE /studio/sales/{id}` | On PATCH the total follows quantity × unit price. Delete is a 409 while a payment line exists. |

`POST /studio/sales` takes:

- `kind`: `product` (the default) or `service`;
- `product_id`, or a free-text `description`;
- `program_id` for a service; the program must be of kind `service`;
- `quantity?`, `unit_price?` (defaults to the product's or program's
  price), `date?`, `client?: ClientRef`, `payment?`;
- `sales_point_id?`, which defaults to the studio. A service has none (422).

`SaleRead`:

```
{id, date, kind, product_id, program_id, description, quantity, unit_price, total,
 currency, client_id, client_name, sales_point_id, sales_point_name, payment, payments,
 note, created_at}
```

## Payments and refunds after the fact — `/studio/payments`, `/studio/refunds`

| | |
|---|---|
| `POST /studio/payments` | A `PaymentIn` plus exactly one of `booking_id`, `enrollment_id`, `voucher_id` or `sale_id`. Returns `PaymentResult {entry, target, target_id, payment}`. 422 when nothing is due and no amount is given. A course class is paid on its block. |
| `POST /studio/refunds` | A `RefundIn` (`{amount, account_id?, date?, note?}`) plus exactly one target. At most what was paid. The refund goes into the income category of the last payment, so it lowers that income. |

## Money additions — `/money`

- **Accounts**: kind `wallet` is added, for cash in someone's wallet. It
  counts as cash in the balance.
- **Categories**:
  - An expense category has `group`: `fixed|variable|materials|marketing|payouts|other`.
    It defaults to `other`.
  - An income category has none (422 if one is sent).
  - New defaults: "Services (kiln firing…)", "Taxes & fees", "Profit split".
- **Entries**:
  - `kind` adds `refund`. A refund is money out and needs an income category.
  - `book` is `studio` (the default) or `radnja`. A transfer has no book.
  - Links:

    | Field | Allowed on |
    |---|---|
    | `booking_id`, `enrollment_id`, `voucher_id`, `sale_id` | income or refund, at most one |
    | `session_id` | expense: a cost of a session or event |
    | `team_member_id` | expense: a payout |
    | `client_id` | any |
    | `count_id` | read-only |

  - `GET /money/entries?book=studio|radnja|all&client_id=&session_id=&team_member_id=`,
    plus the filters it had before. Transfers show in every book.
  - A count's adjustment line keeps its amount, account and currency (422 on
    change). Its category and note can be edited.
- **Summary**: `GET /money/summary?month=&book=studio|radnja` and
  `/summary/year?year=&book=`.
  - `book`: the book shown.
  - `accounts[]` adds `refunds` and `other_books`, the other book's movements
    through the same account, signed. Closing is physical:
    opening + income − expense + transfers in − transfers out + other_books.
  - `totals[]` adds `refunds`, `other_books` and `adjustments` (the count
    differences included in income and expense).
  - `income` is net of refunds, both in totals and per category.
  - New lists:
    - `groups`: `[{group, currency, amount, count, share}]`;
    - `marketing`: `[{currency, amount}]`;
    - `payouts`: `[{team_member_id, name, currency, amount, count}]`.
- **Balance**: `GET /money/balance?date=` (end of that day, today by
  default). Returns `{date, accounts: [{account_id, name, kind, archived,
  currency, balance, last_count}], totals: [{currency, cash, bank, other,
  total}]}`. It covers every book.
- **Counts**:
  - `POST /money/counts`: `{account_id, counted, date?, currency?, note?}`.
    Returns `CountRead {…, expected, difference, entry}`. A non-zero
    difference writes an income or expense line in "Count difference"
    (made on demand) in the studio book, on that day.
  - `GET /money/counts?account_id=`.
  - `DELETE /money/counts/{id}` deletes the count and its line.

---

## The flows, one request each

1. **Book a workshop for a group with payment**:
   `POST /studio/sessions/{id}/bookings`
   `{"name": "Jovana", "adults": 3, "children": 2, "discount_percent": 10, "payment": {}}`.
   Returns the booking (total 15 300, paid) and the income line (Workshop,
   cash jar, today).
2. **Sell a voucher with payment**:
   `POST /studio/vouchers`
   `{"buyer": {"name": "Marko"}, "recipient_name": "Ana", "value": 4000, "payment": {}}`.
   Returns voucher V-2026-001 and the income line (Voucher). Later,
   `voucher_ids` on Ana's booking covers it with no new income.
3. **Record an event advance**:
   `POST /studio/events`
   `{"program_id": "…", "starts_at": "…", "name": "Firma d.o.o.", "kind": "company", "adults": 15, "total": 60000, "advance": {"amount": 20000}}`.
   Returns the event (agreed 60 000, partly paid, 40 000 due) and an income
   line in Team building marked needs-invoice. Costs are expenses with
   `session_id`. The rest goes through `POST /studio/payments {booking_id}`.
4. **Record a product sale with payment**:
   `POST /studio/sales`
   `{"product_id": "…", "quantity": 2, "sales_point_id": "…", "payment": {}}`.
5. **Refund part of a booking**:
   `POST /studio/bookings/{id}/cancel`
   `{"adults": 1, "refund": {"amount": 4000}}`.
   One seat is cancelled, the total follows, and a refund line is written.
   The month's Workshop income drops by 4 000 and `refunds` shows 4 000.
6. **Move a booking**: `POST /studio/bookings/{id}/move {"session_id": "…"}`.
   The history keeps "from 12 Oct to 9 Nov". The money stays in the month it
   was paid.
7. **Course block with a make-up**:
   1. `POST /studio/enrollments {name, members, program_id, first_session_id, total, payment: {}}`
      books 4 classes per member.
   2. Cancelling one class (`/bookings/{id}/cancel`) frees it.
   3. `POST /studio/enrollments/{id}/classes {client_id, session_id}` books
      the make-up.
8. **Count the jar**: `POST /money/counts {account_id, counted: 7500}`. The
   difference becomes a line, and `/money/balance` shows the count.
