# Changelog

Every release of [mock-acme](https://pypi.org/project/mock-acme/). The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
versions follow [semantic versioning](https://semver.org/spec/v2.0.0.html) -
while the major version is 0, a minor bump may change behaviour, and each entry
says so where it does.

## [Unreleased]

**Changes behaviour:** a supplier with a credit memo open is paid the
difference, where their invoices were skipped. Needs mock-sap 0.25.0.

### Added

- **A payment run nets a supplier's credit memos against their invoices**
  ([#104]), as SAP's F110 does. A supplier's invoices due in the run, less
  their open credit memos, are paid as one transfer for the difference. Its
  `EndToEndId` is the invoice with the first reference, and its remittance
  names each document, a credit memo as a credit note (`CREN`). Every
  document gets the run's claim, credit memos first, and the statement line
  is posted to SAP naming each one, found again in SAP by that claim, so a
  process that did not send the payment reconciles it too. SAP clears them
  all with one payment document, and each is `cleared`, or `returned` when
  the payment comes back. A refusal, at once or after acceptance, takes every
  claim off, carrier last, so a crash half way leaves what the next run finds
  again. Credit memos worth as much as the invoices or more are carried
  forward and nothing is paid. An invoice the run cannot pay is left out and
  the rest net. A credit memo that cannot be quoted, or two documents with
  one reference, holds the supplier's invoices for a person. A run started
  again pays exactly what it claimed. In NACHA mode nothing is netted, as
  before.
- **An 820 tells the supplier which credit memo was taken off** ([#104]). A
  row of SAP's payment advice without the minus is money towards us, a credit
  memo netted: it is read as a negative amount and sent as `RMR*CM`.

## [0.9.0] - 2026-12-26

What a crash, a refused login or an answer that never came used to lose, or
do twice.

**Before you upgrade, finish and save any `pay_invoices` run that 0.8.0 left
unfinished.** Its payments go under other message ids here, so the bank would
not know a second copy.

**Changes behaviour:**

- `PayInvoices.pay` sends one file for each invoice, and its answer has
  `files` in place of one `msg_id` and `http_status`.
- `pay_invoices` and `payment_run` leave the messages they read in the
  mailboxes. `payment_run` still takes NACHA return files.
- `Bridge.receive` has a result for every order, with `posted`, `waiting` and
  `problems`, and holds for a person what sending again would not put right.
- A supplier's credit memo is never paid, and that supplier's invoices are
  skipped while one is open.

### Added

- **A clock for what mock-acme writes** ([#72]). `ProcureToPay`, `PaymentRun`,
  `PayInvoices` and `Bridge` take a `now`, as `EInvoices` does, and the 850, the
  820 and a `pain.001`'s creation time are dated by it. `send_order`,
  `advice_820` and `tell_the_supplier` take one as a date and time. They were
  dated by the computer's clock, with no way to say otherwise, so the same run
  against mocks on a pinned clock wrote other dates on another day. With no
  `now` given, nothing changes.

### Changed

- **`PayInvoices.pay` sends one `pain.001` for each invoice** ([#76]), where it
  sent one for all of them, and its answer says what became of each: `files`
  has the invoice, the `msg_id` and the `http_status` of every file. The
  `msg_id` and `http_status` beside `payments` are gone, and `payments` is now
  only the invoices whose file the bank has read. **A run left unfinished by
  0.8.0 is not recognised:** finish and save it before upgrading, because its
  payments are sent under other message ids here.

### Fixed

- **A statement SAP did not post is not lost** ([#74]). `reconcile` took the
  statements out of the bank's mailbox before it posted them, so one that SAP
  refused, or did not answer about, was gone, and its payments stayed `accepted`
  and claimed. Statements are now left there, and SAP is asked which ones it
  holds: one it does not is posted by the next `reconcile`, in order, and one it
  does is not posted twice. The ones after a statement SAP did not post wait for
  it. An IDoc SAP took without posting counts as not posted, where it was
  silently read as a statement that cleared nothing.
- **`payment_run` leaves the bank's messages for whoever shares the mailbox**
  ([#89]). It took the `pain.002`s and the statements of every other payment
  program on the account. It now takes only NACHA return files. So a statement
  another run posted is read for this one as well, and its record in
  `Run.statements` has `already` true.
- **`pay_invoices` started again after a crash cannot pay twice** ([#76]). The
  `MsgId` was made from the date and from everything else being paid, so a run
  started again the next day, or after one more invoice had arrived, sent a file
  the bank had not seen. It is now made from the invoice alone.
- **An invoice sent to a bank that did not answer is sent again** ([#76]). It
  was `submitted` with nothing to say so, and never sent. It is now
  `unanswered`, the report says why, and the next run sends it under the same
  `MsgId`, so a bank that did have it refuses the copy.
- **An invoice the bank refused can be paid the same day it is put right**
  ([#76]). The new payment had the refused one's `MsgId`, so the bank took it
  for a copy and it stayed `submitted`.
- **What `pay_invoices` read just before a crash is read again** ([#84]). It
  emptied the bank's mailbox and the supplier's as it read them, so a run that
  stopped before its ledger was saved lost what they said: a returned payment
  stayed `paid`, and a refused one `submitted`. Messages are now left in both
  mailboxes, and one that is read again changes nothing. **A mailbox is not
  emptied by this any more.** If you empty one yourself, save the ledger first,
  and know that a message that came in since the last read goes with the rest.
- **An SAP error about one invoice no longer undoes the ones before it**
  ([#75]). It stopped `InvoiceCheck.run`, and the next run checked the invoices
  already posted again, found them in SAP and called them `blocked`; over
  e-invoicing the supplier was told `RE`, rejected, for an invoice that was to
  be paid. The invoice asked about is now `waiting`, and each is taken off the
  list as soon as it is decided.
- **An e-invoice SAP took without answering is not rejected** ([#75]). The next
  run found it in SAP and told the supplier `RE`. It is still `blocked`, for a
  person to look at, and the supplier is told nothing.
- **A response the supplier's side did not take is said by the next run**
  ([#75]). After no answer, or a 5xx, it was never said, and neither were the
  ones for the invoices after it.
- **An expired CSRF token is fetched again** ([#80]). When SAP answers `403`
  with `x-csrf-token: Required`, every SAP session fetches a new token and
  sends the request once more. It was taken as a final refusal: an invoice
  IDoc was "not posted" and the invoice lost, a goods receipt was never
  posted, and a payment run did not pay the invoice. Any other `403` is still
  a refusal, and is not sent again at once.
- **Every request has a time limit** ([#81]): `mockacme.net.TIMEOUT`, 60
  seconds to connect and for each read. A system that took the connection and
  said nothing stopped the program for good. `bank_messages.call` now gives
  `NO_ANSWER` for it, as its description said; the rest raise an `OSError`.
- **`pay_invoices` restarted after a refusal cannot pay twice through a bank
  that forgets refused files** ([#88]). With mock-bank's
  `--allow-duplicates`, a payment sent again from a ledger put back after a
  crash has the MsgId of the one refused, and the bank takes it. Its
  refusal and its acceptance were each applied as they came: the refusal
  reopened the invoice, the acceptance found it open and was passed over,
  and the next run paid it again. `reconcile` now reads every status report
  first, and the bank's later word on a payment replaces its earlier one.
  Only an acceptance or a refusal is such a word; any other status leaves
  the payment as it was. A whole file rejected after an acceptance is about
  another copy, and changes nothing.
- **A document that cannot be read no longer loses others or stops every
  run** ([#78]). `invoice_check` reads each 810 on its own. One with no
  `TDS` raised `KeyError: 'total'` on every run, and a good invoice beside
  it was never checked. One with an `IT1` that has no quantity raised once,
  and then both were gone. Each is now `blocked`, saying what it lacks
  (`read_810` raises `Unreadable`), and the rest are checked. A number is
  read only if it is finite and has at most 18 digits before the point:
  `NaN`, `Infinity` and `1E+999999` are not quantities. A ship notice
  that cannot be read is said in `unread`. `EInvoices` marks an e-invoice
  as taken only once it is read: one whose document could not be fetched is
  `waiting` and fetched next run, where it was never acknowledged or
  matched. One that is not an invoice is `blocked`.
- **The payment run does not pay a supplier's credit memo** ([#95]). It took
  every open supplier item that was due, at its amount with `abs()`, so a
  credit memo, which is money the supplier owes back, was paid to them as one
  more invoice. A credit memo (`DebitCreditCode` `S`) is now never paid, and
  is listed in the run as `skipped`, so money owed back is seen. Every
  invoice of a supplier with one open is `skipped`, with the credit memos
  named. SAP's F110 would
  net them and pay the difference, and this run pays whole invoices only, so
  it leaves that to a person rather than pay more than is owed.
- **A line that needs rounding to the cent no longer blocks a correct
  invoice** ([#79]). `invoice_check` added up quantity times price unrounded:
  0.125 at 12.50 is 1.5625, the supplier bills 1.56, and the invoice was
  blocked, "lines add up to 1.56250, invoice total is 1.56". Each line is now
  rounded to the cent, a half cent up, as the supplier rounds it, before it
  is added up or written into the IDoc.
- **The PO bridge carries on past an order it cannot confirm, and remembers
  where it was** ([#77]). An 855 line status it does not know, such as `IP`
  for a price the supplier changed, raised `KeyError` on every run, so no
  later order was confirmed either. An ORDRSP that SAP filed in status `51`
  was reported as confirmed. Each is now held for a person: `posted` is
  false, `problems` says why, and it is kept in `Bridge.held` and not sent
  again. The other orders go on. `Bridge(state=...)` keeps the last control
  number, the 855s not yet in SAP, and those held in a file. Without it a
  restarted bridge began again at `000000001`, and the supplier refused its
  next order. Each 855 leaves the file as soon as SAP has it, so a failure
  on the next one does not send it twice. A state file that is not as
  written, or from a later version, raises `BadState` naming it. Every
  result now has `posted` and `problems`.
- **An e-invoice with no number is blocked, and nothing is said of it**
  ([#102]). A UBL `Invoice` with an empty `cbc:ID` was acknowledged, and the
  supplier's side refused that with `422`, so `EInvoices.run` raised on two
  runs, and then the invoice was gone with no result. `read_ubl` now raises
  `NotAnInvoice` for it, so it is `blocked`, saying it has no number, and
  the supplier is told nothing about it.
- **The PO bridge holds an ORDRSP SAP refuses, and reports one that waits**
  ([#100]). Any HTTP error from SAP left the 855 in `pending` with nothing
  in the results, so a refusal that would never change, such as a `400` for
  the IDoc, was sent on every run for ever. A `4xx` about the document is
  now held for a person, as status `51` is, with what SAP said. A `5xx`, or
  a `401`, `403`, `408` or `429`, which say nothing about the document
  (`net.try_again`), is still kept and sent next run, but now has a result:
  `posted` false, `waiting` true, and SAP's answer in `problems`.
  **`receive` no longer returns `{}` while SAP is down**, and every result
  has `waiting`. Two 855s for one order in one run left one result, and what
  the first came to was lost: the result is now the later one's, with the
  first in its `earlier`. And a later 855 for an order waits while an
  earlier one waits, so SAP takes them in the order the supplier sent them:
  the earlier one, sent again after the later had posted, left SAP on the
  supplier's older word.
- **A ledger put back from before a payment finds that payment** ([#87]).
  `pay_invoices` matched the bank's messages to the `MsgId` the ledger knew.
  A ledger saved after a refusal, and put back after the invoice was paid
  again, knew only the refused file, so the invoice stayed `open` and held
  with the old reason until somebody cleared it. A message about the file an
  open invoice would be paid in next is now read as about that invoice, and
  the ledger catches up: here, to `paid`.
- **An SAP that refuses our login no longer loses the invoice being posted**
  ([#110]). `invoice_check` took every `4xx` as a final no. After a password
  changed, each invoice that arrived was "not posted", or "blocked" if it was
  the order that could not be read, and dropped, and a shipment was never
  received. `401`, `403`, `408` and `429` say nothing about the document, so it
  now waits for the next run, as it does after a `5xx`. A response over
  e-invoicing that is refused that way is said again too. A `400` is final, as
  before.
- **An ORDRSP SAP did not answer is held, not sent twice** ([#98]). With a
  time limit on every request, an ORDRSP that ran out of time raised out of
  `Bridge.receive`, which stopped the run, and the next run sent it again,
  so SAP had the order confirmed twice when it had taken the first. It is
  now held for a person, saying SAP may have it, and the run goes on. So is
  one a gateway answered for with `502` or `504` (`net.may_be_done`), which
  says nothing of what SAP did. One that never reached SAP, because the
  connection was refused or the CSRF token could not be fetched
  (`net.never_sent`), waits for the next run instead, as after a `5xx`.
- **A payment run's claim SAP took without answering is read back**
  ([#98]). A run writes its key on each invoice before paying it. When SAP
  wrote it and the answer was lost, the run skipped the invoice, and every
  later run held it as in payment with that run, so nothing paid it. The
  invoice is now read back, after no answer or a gateway's `502` or `504`:
  a claim SAP holds with this run's identification and date is this run's,
  and it is paid. One that cannot be read back is skipped, saying SAP may
  hold it.
- **An invoice IDoc a gateway answered for is not sent twice** ([#98]).
  `invoice_check` took a `502` or `504` to the invoice IDoc as SAP saying it
  could not, and sent the same IDoc again next run, so an invoice SAP had
  posted behind the gateway was posted twice. It is now no answer
  (`net.may_be_done`): the next run asks SAP before it sends anything, as
  after a timeout. And one that never reached SAP, because the connection
  was refused or the CSRF token for it could not be fetched
  (`net.never_sent`), is sent again: it was blocked next run as one SAP
  might hold, and never posted.

## [0.8.0] - 2026-12-14

Invoices go to SAP in the codes SAP documents.

**Upgrade mock-acme and mock-sap together.** `invoice_check` needs mock-sap
0.23.0 or later, and so do `procure_to_pay` and `e_invoice`, which post
through it. Neither mixed pair posts an invoice:

- mock-acme 0.8.0 with mock-sap 0.22.0 or older, and
- mock-acme 0.7.0 or older with mock-sap 0.23.0.

Each invoice sent by such a pair gets status `51` and is reported as `not
posted`, with SAP's reason. **It is not tried again**: it has been taken from
the supplier's mailbox and is not kept for the next run, so the supplier has to
send it again. Paying, order to cash, purchase orders and remittance advice do
not depend on this.

### Changed

- **The `INVOIC` that `invoice_check` sends has its total, tax, date and line
  amounts in the codes SAP documents** (mock-sap#210). The total is in
  `E1EDS01` `011`, the tax in `E1EDK04` `MWSBT`, the date in `E1EDK03` `012`,
  and each line's amount in `E1EDP26` `003`. It used to send the total in
  `010`, the net in `011`, the tax in `205` and the date in `026`, which
  mock-sap read up to 0.22.0 and SAP does not.
  The amounts posted, owed and paid are the same.
- **An invoice's net days go to SAP as days** (mock-sap#215), in `E1EDK18`
  `003`, and not as a key in `ZTERM`. An invoice on 14 days, or any number
  other than 0, 30, 45 and 60, had no key and was posted as due at once; now it
  is due when it says. The posted invoice has `NetPaymentDays` and a blank
  `PaymentTerms`. `TERMS_BY_NET_DAYS` is gone.
- The test extra requires `mock-sap>=0.23.0`, from 0.22.0.

## [0.7.0] - 2026-10-29

Goods receipts in SAP. **Changes behaviour:** `invoice_check` now posts a
goods receipt to SAP for each shipment, and an invoice that names its
shipment waits for that receipt. The tests need mock-sap 0.22.0.

### Added

- **A shipment is received in SAP** ([#56]). For each ship notice that
  numbers its shipment, `invoice_check` posts a goods receipt
  (`API_MATERIAL_DOCUMENT_SRV`) with the shipment's number as the supplier's
  delivery note, against the order's items, material and plant. SAP is asked
  first, so a notice read twice, or by a process started again, is received
  once. By default the notice is taken as the receipt; `receive_on_notice=False`
  and `InvoiceCheck.receive` are for a caller that counts what arrived.
- **An invoice that names its shipment quotes it as its delivery note**
  (`E1EDP02` `QUALF` `016`), and SAP keeps the goods receipt on each invoice
  item it billed.

### Changed

- **What a shipment has been billed survives a restart in
  `DurableInvoiceCheck`**, which asks SAP by the goods receipt instead of
  keeping a count in memory (#41's count). A new process blocks a second
  invoice for a shipment already billed, where it posted it.
- **An invoice that names its shipment is matched against what its goods
  receipt received**, and held until SAP holds one: "received 4200 in shipment
  ...", where it said "shipped". Nor is it held after a restart for a ship
  notice the new process never saw, since the receipt is in SAP.
- **`InvoiceCheck`, the check that asks SAP nothing, posts an invoice sent
  again after a restart**, where it used to hold it for the forgotten ship
  notice. That hold was never the duplicate being caught; `DurableInvoiceCheck`
  is what catches it, and is what `ProcureToPay` uses.
- `procure_to_pay.odata_string` is `invoice_check.odata_string`, moved where
  both use it.

### Fixed

- **A failed read of the invoices no longer loses the ship notices read just
  before it** ([#63]). `invoice_check` collected both kinds from the
  supplier's mailbox in one expression, and collecting takes a document out of
  it: if the invoice request failed, the run raised before any notice was
  recorded or received, and an invoice naming one of those shipments was held
  for good. Each kind is now dealt with as soon as it is collected, and a
  mailbox that does not answer is said in `InvoiceCheck.unread` rather than
  raised. One that does not answer about the ship notices is not asked for the
  invoices either; both stay for the next run.

## [0.6.1] - 2026-10-22

A fix: a supplier whose payment the bank refused on its settlement day is
paid by the next run, where before it was never paid.

### Fixed

- **A payment the bank accepted and then refused when it was to settle is no
  longer left accepted for ever** ([#53]). mock-bank 0.9.0 refuses an
  accepted payment on its settlement day when the paying account has closed
  in between: a second `pain.002` rejects it with `AC04`, or a NACHA account
  gets a return file with `R02`, and no statement ever shows it.
  - `pay_invoices` read a `pain.002` only for a payment still `submitted`.
    One that rejects a `scheduled` or `notified` payment now puts the
    invoice back to open and held, with the bank's reason, as a refusal on
    acceptance does. A paid invoice stays paid.
  - `PaymentRun.reconcile` now reads those refusals after posting the
    statements, and an item still `accepted` that the bank refused is
    `rejected` with the bank's code and its claim in SAP comes off, with a
    problem saying when it was refused.
  - A later run that finds an item claimed by another run, and the bank's
    refusal of that run's payment, takes the claim off itself and pays it,
    and says whose claim it took off. Before, every later run skipped the
    invoice as "in payment" and the supplier was never paid.
  - In NACHA mode the return file names no run, and an entry is matched by
    the invoice number, amount and receiving account. The README says what
    that can misread.

### Changed

- The README and the package's page on PyPI point at the project's page on
  rickseufert.com, where the worked examples are described
  ([#52](https://github.com/rseufert/mock-acme/pull/52)).

## [0.6.0] - 2026-10-10

Order to cash, with SAP as the seller. **Three things change behaviour:**
`invoice_check` blocks a second invoice for a shipment already billed, where
it posted it; a payment run reports a debit SAP could not place; and money
arriving is told to SAP by what the payer said it pays, not by the payer's
own number for the payment. The tests need mock-sap 0.21.0.

### Added

- **`order_to_cash`: a billing document sent as an e-invoice, and followed to
  paid** ([#42]). SAP as the seller, which nothing here had. `send` writes a
  Peppol BIS Billing 3.0 invoice from a billing document, its sales order,
  the customer's business partner and the receivable's due date, and hands it
  to our own access point, mock-einvoice's supplier side, which holds it to
  its rules and delivers it. `follow` says what the customer last said of
  each and whether SAP has cleared the receivable, apart, and where the two
  disagree: a customer who says paid has not paid until a statement says so.
  `bank` posts the statements and names money that arrived and that SAP
  applied to nothing. Nothing is kept: what was sent is asked of the access
  point, and what is paid, of SAP. Who is selling, the rate of tax and which
  customers take e-invoices are given to it, because mock-sap holds none of
  them; a billing document whose tax is not that rate of its net is not
  written. What it does not do is in the module and the README.
- **A table of the mocks each release was tested against** ([#43]), in the
  README under "Tested against", one row for each release back to 0.1.0. The
  floors a downstream project needs were in prose, a changelog entry here and
  a comment there. A row is not typed in: `tools/tested_against.py --write`
  takes it from the mocks installed where the tests have just run, a test
  fails while the version has no row, and `publish.yml` refuses to publish a
  release whose row is not what its own run installed. The rows up to 0.5.0
  were read from the CI logs of each release commit. It says "tested against"
  and makes no claim about the lowest version that works, because nothing
  runs the tests there.
- **Tests for where mock-sap's reading of a statement line turns on the run's
  claim** ([#44]). Two suppliers billing the same invoice number for the same
  amount both fit the bank's line. From mock-sap 0.21.0 the one a payment run
  has claimed is cleared, where up to 0.20.0 neither was; the claim is the
  `PaymentRunID` this run writes, and nothing here ran that against SAP. The
  tests say which mock-sap their answer belongs to, and the `test` extra asks
  for **mock-sap 0.21.0**. `payment_run` itself still needs 0.19.0.
- **A test for a statement line with no reference** ([#44]). A BAI2 `16`
  record may carry none; it is read as an empty reference and goes to SAP as
  one. mock-sap then clears nothing, even with one open item of that amount
  claimed by the run: it does not match on the amount alone.

### Changed

- **Money arriving is told to SAP by what the payer said it pays** ([#42]).
  The reference on every FINSTA01 line was the entry's `EndToEndId`. That is
  right for a payment of ours, which carries the number this package wrote;
  on money arriving it is the payer's own number, and the invoice is named in
  the remittance information. A receipt now carries its structured creditor
  reference where it has one; its note to payee alone (`E1IDT01`) where it
  has a note and no structured reference, so that SAP searches the note; and
  its `EndToEndId` only where the payer wrote no remittance information at
  all. **Changes behaviour:** a credit with a note used to reach SAP quoting
  its `EndToEndId` and now reaches it quoting the note. Payments of ours,
  going out or coming back, are written as before. `bank_messages.entries`
  returns `reference` and `note`; a statement's record keeps its `lines`.

### Fixed

- **`invoice_check`: a shipment billed twice under two invoice numbers is
  posted once** ([#41]). An invoice that names its shipment was compared with
  that shipment's notice and with what the order had been billed, but not
  with what the shipment had. So on an order whose balance had not shipped, a
  second invoice for the first delivery, under a number of its own and for no
  more than the balance, passed every check: the supplier was owed for goods
  it had not sent, and its real invoice for the balance was the one blocked.
  Each invoice is now counted against the shipment it names. **Changes
  behaviour:** the second is `blocked`, with the shipment and what was
  already billed against it in the reason; two invoices that share a
  shipment between them are both posted, as before. The count is one
  process's memory, in `DurableInvoiceCheck` too, because SAP's supplier
  invoice has nowhere to hold the shipment; the README says what a restart
  does to it. An invoice that names no shipment is matched as before.
- **`payment_run`: a debit SAP clears nothing for is one of the run's
  problems** ([#46]). SAP answers a statement line it can do nothing with
  under `UNPROCESSED`, and the run kept that on the statement's record and
  said nothing. For a payment of the run that is money gone, an item still
  open and still claimed, and a result with no problem in it. The run now
  says which statement and line, the amount, what the line quoted, SAP's
  reason, and its own accepted payments of that amount, none of which it
  picks. A credit left unprocessed is not reported, as before.

- **The comment on why a debit carries no `LINACTION`** ([#44]). It said SAP
  does not look. From mock-sap 0.21.0 it does: a debit carrying `RET` is money
  this company received going back, and clears no payable. What is written is
  unchanged.

## [0.5.0] - 2026-10-07

One order that is not one delivery or one moment, and an e-invoice across a
restart. **Two things change behaviour:** `invoice_check` holds an invoice
whose own ship notice has not arrived, where it blocked and dropped it; and
`e_invoice` started again takes each invoice up where it was, where it
answered every one again. The tests need mock-edi 0.9.0.

### Added

- **`procure_to_pay`: a backorder, and an invoice ahead of its ship notice**
  ([#33]). Two scenarios in `tests/test_procure_to_pay.py`. A supplier with
  less in stock than was ordered ships the rest later: two ship notices, two
  invoices and two payables against one purchase order, neither taken for a
  copy of the other, each paid once, in one run or in two. And an invoice
  that arrives before its ship notice is held, a payment run that fires
  meanwhile pays nothing for it, and the run after the notice arrives pays
  it once. The backorder needs **mock-edi 0.9.0**.

### Changed

- **`invoice_check` matches an invoice to the shipment it names, and holds it
  while that shipment's notice has not arrived** ([#33]). An 810 can name its
  shipment (`REF*SI`), which is the number on the 856 (`BSN02`). Such an
  invoice is now compared with that ship notice, not with the order's latest;
  and if the notice is not there the result is `held`, the invoice is kept,
  and it posts on the run after the notice comes. **Changes behaviour:** it
  was `blocked` for billing more than was shipped, and dropped, so it never
  posted when the notice did come. And where two deliveries of one order were
  read together, the first invoice was blocked against the second delivery's
  notice; it now posts. An invoice with anything else wrong is blocked at
  once, as before, and one that names no shipment is matched as before.
  `read_810` returns `shipment`; `shipment_number` reads an 856's.

### Fixed

- **`e_invoice` started again takes each invoice up where it was** ([#37]). A
  new process collected everything the supplier had sent once more,
  acknowledged each again and rejected it as a duplicate, because SAP held
  it; and it never said "paid" for an invoice posted before the restart. It
  now asks the supplier's side what each invoice was last told. One that was
  accepted, rejected or queried is not matched again; one only acknowledged is
  matched and not acknowledged twice; and one that was accepted is told paid
  when SAP has cleared it, its payable found in SAP by the invoice's number
  and the order's supplier. Responses are numbered on from those already sent.
  **Changes behaviour:** a copy of an invoice that arrives after a restart is
  now left and reported, as one that arrives without a restart is, where it
  was rejected with `RE`. One case is left to a person and told nothing: an
  invoice acknowledged before a restart that SAP already holds, since SAP
  does not say whether the earlier process posted it.

## [0.4.0] - 2026-10-07

One addition: a supplier's e-invoice instead of an 810. Nothing that was there
changes, and the package still needs nothing installed.

### Added

- **`e_invoice`: a supplier's UBL e-invoice, matched, posted and answered**
  ([#34]). The invoice comes from mock-einvoice instead of as an 810; the
  order and the ship notice still go by EDI, with a supplier who sends no
  810. It is read into the dict `read_810` makes, so the three-way match, the
  INVOIC IDoc and the duplicate question are `InvoiceCheck`'s own. The
  supplier is then told with Peppol Invoice Responses: `AB` when the invoice
  is collected, `AP` when SAP posts it, `RE` or `UQ` with a reason from
  Peppol's list and the problem in words when it is blocked, and `PD` when
  the payable is cleared in SAP, which is what the remittance advice rests on
  too. A block that is not the supplier's doing is not told. An XRechnung
  invoice is matched and posted and told nothing, because XRechnung has no
  response message. The tests need **mock-einvoice 0.1.0**, a fourth mock,
  which `tests/__init__.py` now starts with the others.

## [0.3.2] - 2026-10-06

One fix to the payment run, in both formats: a payment file the bank refused
whole could leave its invoices held in SAP for a payment that did not exist,
with nothing reported. Nothing else changes.

### Fixed

- **A payment file the bank refuses whole is a refusal, whether or not the
  bank's report names the run** ([#30]). The bank writes its report to the
  file it read, and a file it could not read far enough has no name the run
  knows. No report was matched, so every item stayed `sent` and claimed in
  SAP with no problem reported: held for a payment that did not exist, and
  skipped by every later run. The refusal is in the bank's answer to the file
  as well, and the run now reads it there: the items are `rejected` with the
  bank's reason code, their claims in SAP come off, and the run reports a
  problem carrying what the bank said. A copy of a file the bank already has
  (`DUPL`) is still a copy, read from the same answer, and its items stay as
  the first file left them. `Run.refused` holds the code and the words.

## [0.3.1] - 2026-10-06

Two fixes to the payment run paying by ACH. In both, one bad value could cost
every payment in the file, or leave them waiting with nothing said; now the
one item is skipped with a reason, or the run is refused before it selects
anything. Nothing changes for a run paying by SEPA transfer.

**One thing a caller may notice:** a company routing number that is not nine
of the digits 0 to 9 now refuses the run, where the file used to go.

### Fixed

- **A control character in a name no longer costs every payment in an ACH
  file** ([#25]). In NACHA mode the run checked that a supplier's name, account
  number and reference, and the company's name and identification, were ASCII.
  A tab, a line feed or a DEL is ASCII and is not a character a NACHA record
  holds: a line feed ended the record in the middle of the name and the bank
  refused the whole file, and mock-bank 0.9.0 refuses the other two as
  well. Each is now held to printable ASCII (0x20 to 0x7E), so the one item
  is skipped, or the run refused if it is the company's, and the reason names
  the character.
- **A routing number that is not nine digits no longer reaches an ACH file**
  ([#27]). A supplier's was checked with `str.isdigit()`, which is true of
  digits that are not 0 to 9, and the bank refused the whole file. The
  company's was not checked at all: with eight digits or ten the file went,
  no acknowledgement named it, and its items stayed `sent` with no problem
  reported; with none the run raised `KeyError`. Now a supplier's skips that
  item and the rest are paid, and the company's refuses the run before
  anything is selected. The check digit is still left to the bank, which
  rejects that one entry.

## [0.3.0] - 2026-10-05

The payment run now leans on mock-sap 0.19.0 for two things it used to work
around. A run says in SAP which run has each invoice before its file goes, so
a second run does not pay it again whoever starts it; and money arriving is
posted with the reference it quotes, because SAP can now tell a receipt from a
return.

**`payment_run` needs mock-sap 0.19.0 or later.** Against an older one a run
pays nothing: SAP refuses the field the claim is written in, and each item is
skipped with that as its reason.

**Four behaviours change for a caller**, under Changed: read them before
upgrading from 0.2.0.

### Added

- **A run claims each item in SAP before it sends the file** ([#21]). It
  writes its identification and date on the invoice, as `PaymentRunID` and
  `PaymentRunDate`, which mock-sap carries to the open item from 0.19.0
  (rseufert/mock-sap#90). A run that finds another run's claim skips the item
  and names that run. SAP takes the claim off when a statement clears the item
  or a returned payment reopens it; the run takes it off when the bank refuses
  the payment. `Item` carries `run_id`, `run_date` and `invoice`.
- An item SAP would not take the claim for is skipped, not sent, and is a
  problem on the run.

### Changed

- **A run's identification is one to six characters**, SAP's limit for it
  ([#21]). Anything else is refused before an open item is selected. It was
  any string outside NACHA mode.
- **`Register` is optional and no longer needed** ([#21]). `PaymentRun(...)`
  and `ProcureToPay(...)` without one keep no record of their own, where they
  kept one in memory. A caller that passes one gets what it did before, beside
  the claim: asked after SAP, and let go of by this code. Its docstring says
  what a second record costs.
- The reason on an item another run holds reads `in payment: SAP has it with
  payment run R1 of 2026-10-05, ...`. It named the file's `MsgId`.
- **A run no longer reports money arriving as a problem** ([#18]). The problem
  said a reference had been withheld, and none is. What SAP made of the line
  is on the statement's record, under `unprocessed`, in SAP's own words.
- **Money arriving is posted to SAP with the reference it quotes** ([#18]).
  It was left off, so that a mock-sap that could not tell a receipt from a
  return did not reopen an invoice on it. Since 0.2.0 each credit says which
  it is, and mock-sap reads that from 0.19.0, so the reference is back: it is
  what SAP will clear a receivable by (rseufert/mock-sap#65).
- The test extra requires `mock-sap>=0.19.0`, from 0.17.0.

## [0.2.0] - 2026-10-05

A second payment run before the statement no longer pays an invoice again,
`invoice_check` is corrected in five places, and `procure_to_pay` ends with the
supplier told what was paid. The statement posted to SAP also says what the
next mock-sap release will need it to. **Two behaviours change for a caller**,
under Changed: read them before upgrading from 0.1.0.

### Added

- **`ProcureToPay.advise` tells the supplier what was paid** ([#15]). The loop
  ended with SAP and the bank agreeing and the supplier not told. `advise`
  takes a reconciled run, asks SAP for the payment advice of each payment it
  cleared, and sends each on as an X12 820 through `remittance`, one per
  payment document. It returns what the supplier made of each, disagreements
  included. A payment the bank refused, or one not yet on a statement, is not
  advised. A payment that later comes back is not corrected: no reversing 820
  is sent.
- **`ProcureToPay` takes the payment run's register** ([#2]).
  `ProcureToPay(..., register=Register(path))` hands it to the `PaymentRun` it
  builds. Without this the register kept in a file, which is the one a
  restarted middleware needs, could not be had through `ProcureToPay` at all.
  Left out, it is in memory as before.
- **A credit on the statement posted to SAP says which kind it is** ([#18]).
  `payment_run` writes `LINACTION` on each credit line of the `FINSTA01`: `RET`
  for a payment coming back, `RCV` for money arriving. mock-sap reads it from
  the release after 0.18.0, where a credit that declares neither reverses
  nothing, so a return that did not say so would no longer reopen its invoice.
  mock-sap up to 0.18.0 ignores the field, and this package works with both.

### Changed

- **A bank that does not answer leaves the run's items held under that run**
  ([#2]). The items stay `selected`, as before, and the same run can be sent
  again. A different run no longer pays them, because a request that timed
  out may have arrived.
- **`InvoiceCheck.run` reports a failure to reach SAP instead of raising**
  ([#13]). A result may now have the status `waiting`: SAP answered with a 5xx
  or did not answer, and the invoice is kept for the next run. An order SAP
  does not have is `blocked`. When SAP did not answer the invoice IDoc itself,
  the invoice may have arrived, so `InvoiceCheck` does not send it again and
  says so on the next run; `DurableInvoiceCheck` asks SAP whether it holds it
  and sends it again only if not.

### Fixed

- **A second payment run before the statement no longer pays the same invoice
  again** ([#2]). `payment_run` keeps a `Register` of what it has sent to the
  bank, written before the file goes out. A later run skips an item another
  run holds and says which run has it; the run that holds it may still send
  its own file again. An item is let go when the bank refuses the payment or
  SAP clears it from a statement, so a payment that comes back is open to the
  next run as before.
  `PaymentRun(..., register=Register(path))` keeps the register in a file.
  **Without `register` it is kept in memory**, which protects one
  `PaymentRun` object and no other process. It is the caller's own record, not
  SAP's: rseufert/mock-sap#90 is still the fix for two installations, or two
  processes at once.
- **A fractional quantity is ordered as it stands** ([#8]). `po_bridge` and
  `invoice_check.send_order` wrote a purchase order's quantity into the 850 with
  `%d`, so an order for 2.5 was sent as an order for 2. The supplier confirmed,
  shipped and billed 2, and the three-way match found nothing wrong.
- **An invoice that carries sales tax is no longer blocked for it** ([#8]).
  `invoice_check` reads the `TXI` segments, adds the tax in before comparing
  the total, and tells SAP the net, the tax and the gross apart. Against
  mock-edi started with `--tax-rate`, every correct invoice used to be blocked
  as not adding up. The rate itself is not checked, and charges and allowances
  (`SAC`) are still not read.
- **`po_bridge` and `invoice_check` no longer take each other's documents out
  of the supplier's mailbox** ([#8]). Each collected the whole mailbox and kept
  what it read, so whichever ran first dropped the other's: no confirmation
  reached SAP, or no invoice did. Each now asks only for the kinds it reads.
- **An invoice for more than was ordered is blocked** ([#12]). The three-way
  match compared what was billed with what the ship notice said was shipped,
  and never with the order, so a supplier that shipped and billed 150 against
  an order for 100 was posted in full. It now counts what earlier invoices for
  the same order item have billed as well. No over-delivery tolerance is read:
  mock-sap's order item carries none, so one unit over is blocked.
  `InvoiceCheck` counts from its own memory of what it posted;
  `procure_to_pay.DurableInvoiceCheck` asks SAP.
- **An invoice taken out of the supplier's mailbox is kept until SAP has dealt
  with it** ([#13]). If SAP could not be asked about the order, `run` raised
  and the collected invoices were gone. They now stay in `pending`, and the
  next run tries again.

## [0.1.0] - 2026-10-05

The first release.

### Added

- **The integrations that lived in the mocks' `examples/` folders, in one
  package** ([#1], [#4]). `mockacme.po_bridge` from mock-edi;
  `mockacme.invoice_check` and `mockacme.remittance` from mock-sap;
  `mockacme.pay_invoices`, `mockacme.payment_run`, `mockacme.procure_to_pay`
  and the `mockacme.bank_messages` they share from mock-bank. Each mock has
  removed its copy, starting with the release after mock-sap 0.17.1, mock-edi
  0.7.0 and mock-bank 0.7.0. Anything that imported
  `mockbank.examples.payment_run` imports `mockacme.payment_run` instead.
- **Tests that start the three mocks themselves** ([#1]). Importing `tests`
  starts mock-sap, mock-edi and mock-bank on ports the operating system chose,
  so there is nothing to start first and no port to keep free.
- **`payment_run`'s statement readers held to mock-bank's own writers**
  ([#6]), with moov-io's BAI2 and NACHA sample files.

### Changed

These differ from the last copies the mocks carried.

- **Money arriving is not posted to SAP as a payment coming back** ([#3]).
  `payment_run` tells a returned payment from a received credit, and posts a
  received credit without the reference it quotes, so that SAP does not reopen
  a paid invoice. It records a problem on the run each time. This is a stopgap
  until a `FINSTA01` can say which kind of credit a line is
  (rseufert/mock-sap#89).
- **A statement is posted to SAP in its own currency** ([#3]). The `FINSTA01`
  carried EUR whatever the statement said. A statement that names no currency
  is not posted, and the run says so. A BAI2 statement with no currency on the
  account or the group is read as USD.

### Known to be wrong

- **A second payment run started before the bank's statement is posted pays
  the same invoice again** ([#2]). SAP has no state between open and cleared
  for a run to write (rseufert/mock-sap#90). A test states this behaviour so
  that it stays visible.

[0.9.0]: https://github.com/rseufert/mock-acme/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/rseufert/mock-acme/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/rseufert/mock-acme/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/rseufert/mock-acme/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/rseufert/mock-acme/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/rseufert/mock-acme/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/rseufert/mock-acme/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/rseufert/mock-acme/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/rseufert/mock-acme/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/rseufert/mock-acme/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/rseufert/mock-acme/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/rseufert/mock-acme/releases/tag/v0.1.0
[#1]: https://github.com/rseufert/mock-acme/pull/1
[#2]: https://github.com/rseufert/mock-acme/issues/2
[#3]: https://github.com/rseufert/mock-acme/pull/3
[#4]: https://github.com/rseufert/mock-acme/pull/4
[#6]: https://github.com/rseufert/mock-acme/pull/6
[#8]: https://github.com/rseufert/mock-acme/issues/8
[#12]: https://github.com/rseufert/mock-acme/issues/12
[#13]: https://github.com/rseufert/mock-acme/issues/13
[#15]: https://github.com/rseufert/mock-acme/issues/15
[#18]: https://github.com/rseufert/mock-acme/issues/18
[#21]: https://github.com/rseufert/mock-acme/issues/21
[#25]: https://github.com/rseufert/mock-acme/issues/25
[#27]: https://github.com/rseufert/mock-acme/issues/27
[#30]: https://github.com/rseufert/mock-acme/issues/30
[#33]: https://github.com/rseufert/mock-acme/issues/33
[#34]: https://github.com/rseufert/mock-acme/issues/34
[#37]: https://github.com/rseufert/mock-acme/issues/37
[#41]: https://github.com/rseufert/mock-acme/issues/41
[#42]: https://github.com/rseufert/mock-acme/issues/42
[#43]: https://github.com/rseufert/mock-acme/issues/43
[#44]: https://github.com/rseufert/mock-acme/issues/44
[#46]: https://github.com/rseufert/mock-acme/issues/46
[#53]: https://github.com/rseufert/mock-acme/issues/53
[#56]: https://github.com/rseufert/mock-acme/issues/56
[#63]: https://github.com/rseufert/mock-acme/issues/63
[#72]: https://github.com/rseufert/mock-acme/issues/72
[#74]: https://github.com/rseufert/mock-acme/issues/74
[#75]: https://github.com/rseufert/mock-acme/issues/75
[#76]: https://github.com/rseufert/mock-acme/issues/76
[#77]: https://github.com/rseufert/mock-acme/issues/77
[#78]: https://github.com/rseufert/mock-acme/issues/78
[#79]: https://github.com/rseufert/mock-acme/issues/79
[#80]: https://github.com/rseufert/mock-acme/issues/80
[#81]: https://github.com/rseufert/mock-acme/issues/81
[#84]: https://github.com/rseufert/mock-acme/issues/84
[#87]: https://github.com/rseufert/mock-acme/issues/87
[#88]: https://github.com/rseufert/mock-acme/issues/88
[#89]: https://github.com/rseufert/mock-acme/issues/89
[#95]: https://github.com/rseufert/mock-acme/issues/95
[#98]: https://github.com/rseufert/mock-acme/issues/98
[#100]: https://github.com/rseufert/mock-acme/issues/100
[#102]: https://github.com/rseufert/mock-acme/issues/102
[#104]: https://github.com/rseufert/mock-acme/issues/104
[#110]: https://github.com/rseufert/mock-acme/issues/110
