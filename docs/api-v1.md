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
    "date": "2026-12-10",   // default: today
    "category_id": "…",     // default: the one that fits (below)
    "note": "…",            // default: "Studio · Wheel throwing · Thu 10 Dec 18:00"
    "needs_invoice": true   // default: true when the payer is a company
  }
  ```

  Each income category is found by name; a missing one is made again:

  | Paid for | Category |
  |---|---|
  | workshop | Workshop |
  | course block, or a single course class | Course |
  | event | Birthday party, Team building or Other income, by `event_type` |
  | service sale | Services (kiln firing…) |
  | voucher | Voucher |
  | product sale | Product sale |

## Changes after review (2026-12-03, migration `9c2e7d41b5a8`)

Read this first if you built screens against the earlier version of this
file. Everything below it is already updated.

**Payment state** (`PaymentState`, on bookings, blocks, vouchers, sales)

- `status` values are now `unpaid | partly_paid | paid | no_price`.
  `in_block` is gone.
- `no_price`: there is no total (nothing agreed), whatever came in. An event
  with an advance and no agreed price reads `no_price`, not `paid`, and is
  not settled (`paid: false`).
- A **class of a course block** (`enrollment_id` set) carries its **block's**
  `payment` (the block's total, paid, due, status) — an unpaid block makes
  its classes `unpaid`, and they count in the session's and the agenda's
  `unpaid` once attended. Tell a class by `enrollment_id`.
- `marked_paid: true` reports `due: 0` (it was the remaining amount).

**Money: count differences are not income or expense**

- A count's line (`count_id` set) is left out of `income`, `expense`, `net`,
  `categories`, `groups` and `payouts` in the month and the year. It still
  moves every balance.
- `MonthSummary.accounts[]` adds `adjustments` (signed). Closing =
  opening + income − expense + transfers in − transfers out + other_books +
  adjustments.
- `MonthSummary.totals[].adjustments` is now the signed sum of count
  differences, **not included** in income/expense (it used to be "included
  above"). Show it on its own as "Count differences".
- `YearSummary.months[].totals[]` and `.totals[]` (`FlowTotals`) add
  `adjustments`, `payouts` and `net_before_payouts`.
- **Counts follow the book.** A count says "the balance was X at the end of
  that day". `expected` = opening + every line up to that day + the
  differences of the earlier counts; `difference` = counted − expected; its
  line is rewritten whenever an earlier line or count is added, changed or
  deleted, so counts entered in any order read right. Re-read
  `GET /money/counts` (and `/balance`) after changing older lines. A count
  that matches has no line (`entry: null`).
- **A count's line is locked**: `PATCH /money/entries/{id}` on it is a 422
  if it changes `kind`, `date`, `book`, `amount`, `account_id`,
  `to_account_id`, `currency` or any link; only `category_id`, `note` and
  `counterparty` may change (sending the same values back is fine).
  `DELETE /money/entries/{id}` on it is a 422 — delete the count.

**Money: summaries**

- `MonthSummary.totals[]` adds `payouts` (the expenses in the payouts group,
  inside `expense`) and `net_before_payouts` = net + payouts. A profit split
  no longer has to read as a loss.

**Money: entries**

- New fields on `EntryCreate`/`EntryUpdate`/`EntryRead`: `original_amount`,
  `original_currency` (a card charge in EUR: what it was in; shown, never
  summed). Both or neither; the original currency differs from `currency`.
- **Bank and "other" accounts hold only their own currency.** A line in
  another currency on them is a 422: *"Bank account holds RSD — enter the
  RSD that left it as the amount, and the 40 EUR as the original amount"*.
  Send `{amount: 4700, original_amount: 40, original_currency: "EUR"}`.
  Cash jar and wallets may still hold EUR. (Checked when a line is created
  or its amount/currency/account/kind changes; old lines can still be
  edited otherwise.) A count on a bank account is in its currency (422).
- `EntryRead.warning` (string or null) on `POST` / `PATCH`: e.g. *"1 000 RSD
  more than this booking costs has been paid"*. Overpaying is allowed.
- New refusals (422) for a line that pays for something (`booking_id`,
  `enrollment_id`, `voucher_id`, `sale_id`): not in the studio's book
  (*"A payment for a booking is in the studio's book"*); a course class's
  `booking_id` (*"This class is paid with its course block — put the line
  on the block"*); a currency other than the thing's; a refund above what
  was paid (*"5 500 RSD was paid for this booking — at most that can go
  back"*).
- `GET /money/entries` adds `group=fixed|variable|materials|marketing|payouts|other`
  and `adjustments_only=true|false` (true: only count lines; false: none —
  what income and expense add up; left out: both).

**Money: accounts and categories**

- `PATCH /money/accounts/{id}` with another `currency` is a 422 once the
  account has lines.
- A payment whose category (Workshop, Course, Birthday party, Team building,
  Other income, Services, Voucher, Product sale) is missing — renamed or
  deleted — makes that category again (an archived one is brought back);
  it no longer falls into the first income category.
- The migration merges "Owner draw" into "Profit split" (one category).

**Studio: sessions — "date to be set"**

- `SessionRead.starts_at` and `ends_at` can be **null**: the date is to be
  set. Not for a course (422 *"A session of X (a course) needs its date"*).
- `POST /studio/sessions` without `starts_at` makes one; so does
  `POST /studio/events` without `starts_at`.
- `PATCH /studio/sessions/{id}` `{starts_at}` sets the date later (the end
  is the program's length unless given; no `rescheduled_from`);
  `{starts_at: null}` puts it back to "to be set".
- `GET /studio/overview` adds `to_schedule: SessionRead[]` (every session
  whose date is to be set, not cancelled, whatever the range).
- `GET /studio/sessions` adds `scheduled=true|false`; without a range the
  list ends with the sessions to schedule; a range holds only dated ones.
- `Visit.starts_at` (client history) can be null; such a booking counts in
  `stats.upcoming`.
- Moving a booking to or from a session without a date is a 422; "Everyone
  came" on one is a 422.

**Studio: cancelling**

- `PATCH /studio/sessions/{id}` `{status: "cancelled"}` cancels every
  booking still `booked` on it (a class frees a make-up; a voucher used on
  one goes back to `sold`). Money is never refunded by itself:
  `SessionDetail.warning` names the bookings holding money, e.g. *"Money was
  paid on 1 booking of this session — refund it from each if it goes back:
  Ana (4 000 RSD)"*. `SessionDetail` has a new `warning` field (null on
  reads).
- Cancelling a whole booking (`/cancel` with nothing named, or `PATCH
  {status: "cancelled"}`) takes its redeemed vouchers off (back to `sold`).
- `PATCH /studio/enrollments/{id}` `{status: "cancelled"}` cancels its
  classes still `booked` and takes its vouchers off.

**Studio: prices**

- A `total` **above** what the seats cost is accepted (no 422): every seat
  gets total ÷ seats (adult and child price alike), rounded up to the para;
  the cents over are a `discount_amount` (16 000 for 3 seats → 5 333.34 a
  seat, discount 0.02). Same for a course block (price per member).
- `EventCreate.adults` defaults to null: one adult, or none when
  `payer_attends: false` and there are children (a kids' party has no
  phantom adult seat).

**Vouchers**

- Status adds `refunded`: a refund of everything paid for it voids it. Not
  redeemable; `PATCH {status: "refunded"}` is a 422 (refund it instead);
  `PATCH {status: "sold"}` brings it back, and a new payment does too.
- Redeeming needs a **paid** voucher: 422 *"Voucher V-2026-002 is not paid
  yet (0 RSD of 9 000 RSD) — record its payment first"*; a refunded one:
  422 *"Voucher V-2026-001 was refunded — it cannot be used"*.
- Refunding a voucher that is used is a 422 (take it off first).

**Payments**

- `PaymentResult.warning`, `VoucherResult.warning`, `SaleResult.warning`
  (new on sales) and `BookingResult.warning` say when more was paid than it
  costs.
- `POST /studio/bookings/{id}/pay` stays as a **thin alias** of
  `POST /studio/payments {booking_id}` (plus `record: false`), and its date
  now defaults to **today**, not the session's day. Prefer
  `/studio/payments`. `DELETE …/pay` is unchanged.

**Course blocks**

- New `POST /studio/enrollments/{id}/members`
  `{members: ClientRef[], session_ids?: uuid[]}` → `EnrollmentResult`. Each
  new member is booked on the sessions named, or on the block's classes
  still `booked`; the total grows by the price per member. 409 when already
  on it; 422 when the block is not active.

**Every write**

- A write is committed (and the counts worked out again) **before** its
  response is sent: a read right after it sees it. It used to commit after
  the response.

**Clients**

- `stats.regular`: 3 or more distinct visits, where all the classes of a
  course block count as **one** visit. `stats.visits` still counts every
  attended booking.

---

## Events v2 (2026-12-03, migration `b4d8e2a6c1f3`)

Additive; nothing that worked before changes shape.

- **An event from its type**: `POST /studio/events` takes `event_type`
  (`team_building` / `birthday` / `other`) instead of `program_id`. The
  first event program of that type is used, and one is made when there is
  none ("Team building" 3 h, "Birthday party" 2 h, "Event" 2 h) — no program
  has to be set up before the first team building. `program_id` still works.
- **The people coming**: `EventCreate.attendees: AttendeeIn[]` and
  `POST /studio/events/{id}/participants {participants: AttendeeIn[]}`. Each
  is a client profile (made from the name when new), so they show in People
  with the event in their history. More names than seats **grows the seats**
  (a price per person raises the total; a lump sum stays); the result's
  `warning` says so: *"13 people now (was 12) — the total is 45 500 RSD"*.
  Take one off with `DELETE /studio/attendees/{id}` (the seat stays).
- **A company orders for its people**: with a company as the orderer,
  `payer_attends` defaults to false.
- **Needs invoice, once**: `EventCreate.needs_invoice` / `EventUpdate.needs_invoice`
  is stored on the booking (`studio_bookings.needs_invoice`, null: when the
  payer is a company). Every payment on the booking defaults to it, and
  changing it updates the booking's income lines. `BookingRead.needs_invoice`
  is the value that applies.
- **One edit for the event**: `PATCH /studio/events/{id}` (`EventUpdate`) —
  the session (`title`, `starts_at` / null, `duration_minutes`, `team_ids`,
  `note`, `event_type` / `program_id`), the booking (`adults`, `children`,
  `payer_attends`, `adult_price`, `child_price`, `total`; null prices and a
  null total clear the price), who orders it (`client_id` or a new `name`;
  the booking and its payment lines move to them), `needs_invoice`,
  `settled` (nothing more to pay — "the advance was all": `marked_paid`, no
  line is touched) and `status`: `done` marks everyone came (422 without a
  date), `cancelled` cancels the booking and warns about the money on it
  (an advance kept stays income), `planned` opens it again (the booking back
  to `booked`). Returns `EventResult {event, warning}`.
- **Delete an event** made by mistake: `DELETE /studio/events/{id}`, 409
  once a payment or a cost hangs off it (cancel it instead). Profiles made
  for it stay.
- **A length while the date is to be set**: `studio_sessions.duration_minutes`.
  `SessionRead.duration_minutes` is end − start, or — with no date — the
  length planned (or the program's). Setting the date uses it;
  `PATCH {starts_at: null}` remembers the length; `PATCH {duration_minutes}`
  on a dated session moves its end (sessions too, not only events).

## Payment state (worked out, never stored)

Every booking, course block, voucher and sale has a `payment`:

```json
{ "total": 15300, "paid": 11700, "refunded": 3600, "vouchers": 0, "due": 0, "status": "paid" }
```

- `paid` is the sum of the income lines pointing at the thing, minus the
  refunds pointing at it.
- `vouchers` is the value of the vouchers redeemed on it (no money).
- `due` = total − paid − vouchers. It is negative when overpaid, `0` when
  marked paid, and `null` when there is no total.
- `status` is one of:
  - `unpaid`
  - `partly_paid`
  - `paid`
  - `no_price`: no total agreed (whatever came in)
- A booking is also settled when it was **marked paid** with no line
  (`marked_paid: true`, the old "paid outside the book").
- A class of a course block carries its block's `payment`.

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
 title, starts_at (null: date to be set), ends_at, duration_minutes, rescheduled_from, capacity, effective_capacity,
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
- `costs: EntryBrief[]`;
- `warning`: after a change (a cancelled session's bookings that hold money).

| | |
|---|---|
| `GET /studio/overview?from=&to=` | The agenda. A week from today unless a range is given. Returns `{start, end, sessions, session_count, taken, capacity, unpaid, to_schedule}`. |
| `GET /studio/sessions?from=&to=&program_id=&status=&kind=&scheduled=` | Oldest first, those to schedule last. |
| `POST /studio/sessions` | `{program_id, starts_at?, ends_at? \| duration_minutes?, capacity?, team_ids?, led_by?, title?, note?, status?}`. No `starts_at`: date to be set (not a course). |
| `POST /studio/sessions/series` | A course's weeks: `{program_id, starts_at, count, weekdays?, every_weeks?, team_ids?, …}` |
| `GET /studio/sessions/{id}` | `SessionDetail` |
| `PATCH /studio/sessions/{id}` | `team_ids` replaces the team. Moving `starts_at` without `ends_at` keeps the length; `duration_minutes` sets it (the end moves, or — with no date — it is kept for when the date is set). Moving a session that has bookings sets `rescheduled_from` (the first planned start); moving it back there clears it. Setting the date of one to schedule is the same edit; `starts_at: null` unsets it. `status: cancelled` cancels its booked bookings (see Changes). |
| `DELETE /studio/sessions/{id}` | 409 while anyone is booked on it. Cancel it instead (`status: cancelled`). |
| `POST /studio/sessions/{id}/attended` | Everyone still `booked` came, named attendees included, and the session is `done`. Returns `{session, changed}`. |

## Bookings — a group order

`BookingRead`:

```
{id, session_id, client_id, client_name, client_kind, client_visits, client_regular,
 payer_attends, status: booked|attended|no_show|cancelled,
 adults, children, seats, cancelled_adults, cancelled_children,
 adult_price, child_price, discount_amount, discount_percent, subtotal, total, currency,
 marked_paid, needs_invoice, payment, paid, money_entry_id,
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
  total comes out right. A total above the subtotal raises every seat's
  price to total ÷ seats (rounded up to the para; the cents over are the
  discount).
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
| `POST /studio/bookings/{id}/pay` | The first version's "mark paid", a thin alias of `POST /studio/payments`: `{amount?, account_id?, date?, record?}`. Writes the income line for what is due, dated today. `record: false` marks it paid with no line. Refusals: 409 when already settled; 422 when there is no price and no amount; 422 for a class (use its block). |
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
| `POST /studio/enrollments/{id}/members` | `{members: ClientRef[], session_ids?}`: someone joins; booked on the block's classes still ahead (or the sessions named); the total grows by the price per member. |
| `POST /studio/enrollments/{id}/classes` | `{client_id, session_id, makeup?: true}` books a make-up or a class not yet booked. 422 when the member has nothing left to schedule. |

Classes are bookings. Cancel one with `POST /studio/bookings/{id}/cancel`
and move one with `/move`; the class must stay in the same course. To pay,
use `POST /studio/payments` with `enrollment_id`.

## Events — `/studio/events`

An event is a session of an event program + the booking of whoever orders
it (a company or a person) + Money lines: its payments (advances, the rest)
and its costs (expenses with `session_id`). The people coming are the
booking's attendees. No table of its own, so the agenda, People and Money
read it like any other session.

`EventRead`:

```
{session: SessionRead, booking: BookingRead | null, event_type, agreed, payment,
 advances: EntryBrief[], costs: EntryBrief[], money: [{currency, income, costs, result}]}
```

The people are `booking.attendees`; the count is `booking.seats`; who runs
it is `session.team`; the status is `session.status`; "needs invoice" is
`booking.needs_invoice`; "the advance was all" is `booking.marked_paid`.

| | |
|---|---|
| `GET /studio/events?from=&to=` | The sessions of event programs, oldest first, those to schedule last. |
| `POST /studio/events` | **Record an event** in one request (`EventCreate`): `{event_type \| program_id, starts_at? (none: date to be set), ends_at? \| duration_minutes?, title?, team_ids?, client_id \| name, kind?: company, phone?, email?, adults?, children?, payer_attends?, adult_price?, child_price? \| total?, currency?, attendees?: AttendeeIn[], needs_invoice?, note?, advance?: PaymentIn}`. Returns `EventResult {event, warning?, entry?}`. |
| `GET /studio/events/{session_id}` | `EventRead` (422 for a session that is not an event). |
| `PATCH /studio/events/{session_id}` | One edit for the whole event (`EventUpdate`, see Events v2). Returns `EventResult {event, warning?}`. |
| `POST /studio/events/{session_id}/participants` | `{participants: AttendeeIn[]}` — the seats grow to hold them. Returns `EventResult`. |
| `DELETE /studio/events/{session_id}` | 409 once money hangs off it. |

- **Costs** are expenses in Money with `session_id` set to the event's
  session, for example clay bought from the advance, lunch for the team.
- **Result** = income (net of refunds) − costs.
- **The rest** is paid later with `POST /studio/payments {booking_id}`;
  "nothing more to pay" is `PATCH {settled: true}`.

## Vouchers — `/studio/vouchers`

`VoucherRead`:

```
{id, code, buyer_id, buyer_name, recipient_id, recipient_name, program_kind, program_id,
 program_name, value, currency, channel, sold_on, valid_until,
 status: sold|redeemed|expired|refunded, redeemed_on, redeemed_booking_id, redeemed_enrollment_id,
 redeemed_for, payment, payments, note, created_at}
```

| | |
|---|---|
| `GET /studio/vouchers?status=&client_id=&q=&from=&to=` | Newest first. |
| `POST /studio/vouchers` | **Sell a voucher with its payment**: `{buyer: ClientRef, recipient_id? \| recipient_name?, program_kind? (workshop) \| program_id?, value? (the program's price), currency?, channel? (the buyer's), sold_on? (today), valid_until?, code? (V-YYYY-NNN), payment?}` |
| `GET` / `PATCH /studio/vouchers/{id}` | Recipient, validity, value, code, note, and `status: expired` or `status: sold`. |
| `DELETE /studio/vouchers/{id}` | 409 once paid or used. |
| `POST /studio/vouchers/{id}/redeem` | `{booking_id \| enrollment_id, date?}`. Its value counts toward that booking's or block's `payment.vouchers`. **No new money.** Only a paid voucher (422 otherwise). |
| `DELETE /studio/vouchers/{id}/redeem` | Back to sold. |

Redeeming can also go with the booking: `voucher_ids` in `BookingCreate`
or `EnrollmentCreate`. The rules:

- A voucher can be used once (409).
- An expired, refunded or unpaid voucher, or one in another currency, is a 422.
- Cancelling the booking (or block) it was used on takes it off (back to `sold`).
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
| `POST /studio/refunds` | A `RefundIn` (`{amount, account_id?, date?, note?}`) plus exactly one target. At most what was paid. The refund goes into the income category of the last payment, so it lowers that income. Refunding all of a voucher makes it `refunded`; a used voucher is taken off first (422). |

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

  - `GET /money/entries?book=studio|radnja|all&client_id=&session_id=&team_member_id=&group=&adjustments_only=`,
    plus the filters it had before. Transfers show in every book.
  - `original_amount` / `original_currency`: a card charge in another
    currency. A bank (or "other") account holds only its own currency.
  - A count's adjustment line keeps its kind, date, book, amount, account
    and currency (422 on change) and cannot be deleted on its own. Its
    category, note and counterparty can be edited.
- **Summary**: `GET /money/summary?month=&book=studio|radnja` and
  `/summary/year?year=&book=`.
  - `book`: the book shown.
  - `accounts[]` adds `refunds` and `other_books`, the other book's movements
    through the same account, signed. Closing is physical:
    opening + income − expense + transfers in − transfers out + other_books.
  - `accounts[]` and `totals[]` add `adjustments`: the count differences,
    signed — in the balance, **not** in income, expense or net.
  - `totals[]` adds `refunds`, `other_books`, `payouts` and
    `net_before_payouts`.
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
    difference writes a line in "Count difference" (made on demand) on that
    day, pointing at the count (`count_id`): it moves the balance and is
    neither income nor expense. Every count of the account is worked out
    again when an earlier line or count changes.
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
   `{"event_type": "team_building", "starts_at": "…", "name": "Firma d.o.o.", "kind": "company", "adults": 15, "total": 60000, "attendees": [{"name": "Ana"}], "advance": {"amount": 20000}}`.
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
