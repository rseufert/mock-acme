# mock-acme

**The integration between the mocks.** [mock-sap](https://github.com/rseufert/mock-sap),
[mock-edi](https://github.com/rseufert/mock-edi),
[mock-bank](https://github.com/rseufert/mock-bank) and
[mock-einvoice](https://github.com/rseufert/mock-einvoice) stand in for systems you do
not own, so that the code between them can be tested. This is that code: ACME's
middleware, the fourth actor in every story the mocks tell.

It is not a mock, and it is not a client library to put in front of real money.
It is a reference: worked integrations, each with tests that run against the
released mocks, kept in one place so that there is one copy of each.

By [Rick Seufert](https://rickseufert.com). The [worked examples page](https://rickseufert.com/examples/)
describes each one, and the mocks' own pages are linked from it.

## What is here

| Module | Carries | Between |
| --- | --- | --- |
| `mockacme.po_bridge` | a purchase order out as an 850, the 855 back as an ORDRSP IDoc | SAP, supplier |
| `mockacme.invoice_check` | the supplier's 856 received in SAP as a goods receipt, and its 810 matched to the order and the receipt, posted as an INVOIC IDoc or blocked, or held while the invoice's own shipment has not been received | SAP, supplier |
| `mockacme.pay_invoices` | a supplier's 810s, each paid in a pain.001 and followed to the statement | supplier, bank |
| `mockacme.payment_run` | SAP's open items, paid as a pain.001 or a NACHA file, cleared by posting the statement as a FINSTA01 | SAP, bank |
| `mockacme.remittance` | SAP's payment advice (a PEXR2002 it generates) out as an 820, and what the supplier made of it | SAP, supplier |
| `mockacme.procure_to_pay` | one purchase from the order to the cleared payment, and the supplier told what it was for; a backorder as a second payable on the same order; an invoice ahead of its ship notice, not paid until the notice comes | all three |
| `mockacme.e_invoice` | the supplier's invoice as a UBL e-invoice, matched and posted as an 810 is, and answered with Peppol Invoice Responses: received, accepted or rejected with the reason, and paid when SAP has cleared it | SAP, supplier (e-invoicing and EDI) |
| `mockacme.order_to_cash` | SAP as the seller: a billing document out as a UBL e-invoice through our own access point, what the customer says of it, and paid when the customer's money is on a statement and SAP has cleared the receivable | SAP, customer (e-invoicing), bank |

`mockacme.bank_messages` is what the two payment modules share: the call to the
bank and the reading of its ISO 20022 answers.

Every module talks to the mocks over HTTP and imports none of them. The package
has no dependencies.

## Installing

```bash
python3 -m pip install mock-acme
```

That installs the package and nothing else. The mocks it talks to are separate:
`pip install mock-sap mock-edi mock-bank mock-einvoice`.

`invoice_check` needs **mock-sap 0.23.0 or later**, and so do `procure_to_pay`
and `e_invoice`, which post through it. The totals, tax, date, terms and line
amounts of an invoice go in the codes SAP documents, and an older mock-sap read
others: it answers status `51` and posts nothing.

`payment_run` needs **mock-sap 0.19.0 or later**. It writes which payment run
has an invoice on the invoice itself, which an older mock-sap refuses, so
nothing is paid. And against an older one, a customer's payment that quotes
the number of an invoice already paid reopens that invoice. To net a
supplier's credit memos against their invoices it needs **mock-sap 0.25.0 or
later**: an older one does not clear a statement line that names a credit
memo, so the payment stays accepted and its documents stay claimed.

### Against mocks on a pinned clock

What mock-acme sends is dated by the computer's clock, in UTC. Against mocks
that were started at a fixed time, give it a clock of your own, so that the same
run writes the same dates on any day:

```python
p2p = ProcureToPay(sap, edi, bank, our_id="ACME", company=company,
                   now=lambda: datetime.datetime(2026, 10, 1, 9, 0, tzinfo=datetime.timezone.utc))
```

`now` is called for each document, so it can follow mocks that are moved on in
between. `ProcureToPay`, `PaymentRun`, `PayInvoices`, `Bridge` and `EInvoices` each
take one. It dates documents and does not choose when to pay: a payment run is
given its date, and only `PayInvoices.pay` goes by the clock when it is given
none.

## Tested against

What each release was tested against: the mocks CI installed for the run on
the release's own commit.

| mock-acme | mock-sap | mock-edi | mock-bank | mock-einvoice |
| --- | --- | --- | --- | --- |
| 0.9.0 | 0.24.0 | 0.9.0 | 0.9.0 | 0.4.0 |
| 0.8.0 | 0.23.0 | 0.9.0 | 0.9.0 | 0.4.0 |
| 0.7.0 | 0.22.0 | 0.9.0 | 0.9.0 | 0.4.0 |
| 0.6.1 | 0.21.0 | 0.9.0 | 0.9.0 | 0.3.0 |
| 0.6.0 | 0.21.0 | 0.9.0 | 0.9.0 | 0.3.0 |
| 0.5.0 | 0.21.0 | 0.9.0 | 0.9.0 | 0.1.0 |
| 0.4.0 | 0.21.0 | 0.9.0 | 0.9.0 | 0.1.0 |
| 0.3.2 | 0.19.0 | 0.8.0 | 0.9.0 | not used |
| 0.3.1 | 0.19.0 | 0.8.0 | 0.9.0 | not used |
| 0.3.0 | 0.19.0 | 0.7.0 | 0.7.0 | not used |
| 0.2.0 | 0.18.0 | 0.7.0 | 0.7.0 | not used |
| 0.1.0 | 0.17.1 | 0.7.0 | 0.7.0 | not used |

A row is what was run, and nothing else. It does not say an earlier or a later
mock fails. The lowest versions the tests are known to need are the floors in
the `test` extra in [`pyproject.toml`](pyproject.toml), and nothing runs the
tests at those floors, so they say "not below this" and no more.

Rows are not typed in. [`tools/tested_against.py`](tools/tested_against.py)
writes one from the mocks installed where the tests have just run, and
`publish.yml` refuses to publish a release whose row is not what its own run
installed. The rows up to 0.5.0 are older than the tool, and were read from
the CI logs of each release commit.

## Running the tests

From a checkout:

```bash
python3 -m pip install -e ".[test]"
python3 -m unittest discover -s tests -t . -v
```

That is the whole arrangement. Importing `tests` starts the four mocks, each on
a port the operating system chose, and stops them afterwards.
[`tests/__init__.py`](tests/__init__.py) says how to point the tests at a mock
that is already running, which is how they are run against a mock's `main`.

`tests/test_payment_run_readers.py` is the one test that imports a mock rather
than talking to it: it gives `payment_run`'s hand-written statement readers the
same statement mock-bank wrote as a `camt.053` and as BAI2, and five BAI2 files
from [moov-io/bai2](https://github.com/moov-io/bai2), and holds them to
mock-bank's own reader. The samples and their licence are in
[`tests/samples/external/`](tests/samples/external/SOURCES.md).

`payment_run` pays by ACH as well. The same tests in that mode:

```bash
PAYMENT_RUN_FORMAT=nacha python3 -m unittest -v tests.test_payment_run
```

The released mocks are what a pull request is tested against, on Linux and
Windows. The tests run on macOS every night, in
[`macos.yml`](.github/workflows/macos.yml), and by hand before a release. A third
workflow, [`mocks-main.yml`](.github/workflows/mocks-main.yml), runs the same
tests every night against each mock's `main`, so that a change merged there
which breaks this code is seen before it is released. It is not a required
check; a red run there says something about another repository. To do the same
by hand:

```bash
python3 -m pip install \
  "mock-sap @ git+https://github.com/rseufert/mock-sap@main" \
  "mock-edi @ git+https://github.com/rseufert/mock-edi@main" \
  "mock-bank @ git+https://github.com/rseufert/mock-bank@main" \
  "mock-einvoice @ git+https://github.com/rseufert/mock-einvoice@main"
```

## Known to be wrong

Two payment runs that select at the same moment can both pay an invoice. A run
says in SAP which run has each item before its file goes out, as `PaymentRunID`
and `PaymentRunDate` on the invoice, and every other run leaves that item alone
until the bank refuses the payment, SAP clears it, or the payment comes back
([#2](https://github.com/rseufert/mock-acme/issues/2),
[#21](https://github.com/rseufert/mock-acme/issues/21)). But reading the open
items and writing the claim are two requests, and nothing makes them one: two
runs that both read before either writes both pay. One run after another, on
any machine, is safe; two at once are not.

An e-invoice posted by a process that stopped before saying so is never
answered. `e_invoice` keeps what it has collected and said in memory, and a
new process asks the supplier's side what each invoice was last told, so
nothing is acknowledged, accepted or rejected twice, and an invoice accepted
before a restart is still told "paid". But when the last thing said was
"received" and SAP already holds the invoice, there are two ways that came
about: the earlier process posted it and stopped before it said "accepted", or
the invoice is a copy of one that reached SAP another way. SAP holds a number
and a supplier, not who posted it. So the invoice is reported as blocked with
both reasons, the supplier is told nothing, and "paid" is never said for it. A
person has to look. An XRechnung invoice, which is told nothing, is reported
as blocked for being in SAP after every restart, for the same reason.

A ship notice is taken as the goods receipt. `invoice_check` posts a goods
receipt to SAP for each shipment as soon as its 856 is read, for what the
notice says was sent ([#56](https://github.com/rseufert/mock-acme/issues/56)).
A real receipt is the warehouse's count of what arrived, posted when it
arrives; nothing here models a warehouse. A caller that does passes
`receive_on_notice=False` and calls `receive` with the count, and an invoice
that names its shipment then waits for that. The receipt posts no accounting
document, in mock-sap and so here, so there is no GR/IR clearing to look at.

What a shipment has been billed is SAP's to say in `DurableInvoiceCheck`,
which asks it by the goods receipt each invoice item billed, and survives a
restart. `InvoiceCheck`, which asks SAP nothing, keeps the count in memory
and loses it, as it loses what it posted: a new process posts a second
invoice for a shipment already billed. An invoice that names no shipment is
not counted against one at all: two of them for parts of one delivery are
each compared with the order's latest notice on its own, which is memory too.
mock-edi sends neither a second invoice for a shipment nor one that names
none, so the tests write them.

A held invoice waits for ever if its ship notice never comes, and is reported
as held on every run. What is held, like what has shipped, is one process's
memory: a restart loses it, and the invoice with it, since collecting from the
mailbox took it out.

It has other edges:

- An e-invoice names no shipment, so `e_invoice` never holds one: an
  e-invoice for more than the order's latest ship notice is rejected.
- `e_invoice` does not read allowances or charges, so an e-invoice with one is
  rejected because it does not add up. It does not read a credit note at all.
  A part payment is not told as one: a payable is cleared or it is not.
- Which of Peppol's reason codes an e-invoice is rejected with is this
  package's reading: its list has no code for a duplicate, which is told as a
  wrong reference (`REF`), nor for a currency, which is told as other (`OTH`).

- A supplier's credit memos are taken off their invoices due in the run, and
  the difference is paid in one payment, as SAP's F110 pays. Its `EndToEndId`
  is the invoice with the first reference, and its remittance names every
  document. The statement brings back only that one reference, so the run
  finds the others in SAP, as the documents claimed by the same run for the
  same supplier, and quotes them only when they come to the line. Credit
  memos that come to as much as the invoices or more are carried forward, and
  nothing is paid. In NACHA mode nothing is netted: an ACH entry and a BAI2
  statement carry one reference, so the supplier's invoices are left for a
  person while a credit memo is open. A run that stopped after claiming a
  supplier's credit memo, before any invoice it outweighs, sent nothing; a
  different run then leaves that supplier's invoices alone and says to start
  the stopped run again, since it may still be running. Netting never pays two invoices without
  a credit memo in one payment: mock-sap does not yet clear that
  (mock-sap#271).
- A run's identification is one to six characters, which is SAP's own limit.
  A longer one is refused before anything is selected.
- When the bank refuses a payment and SAP cannot then be reached, the claim
  stays on the item and the run says so as a problem. The next run reads the
  refusal again and takes the claim off. In NACHA mode it does not, because
  the refusal is in the acknowledgement and not in a return file, and a person
  has to.
- A payment the bank accepted and then refused when it was to settle, because
  the paying account closed in between, is read from the bank's second
  `pain.002`, or in NACHA mode from its return file, and the item is
  rejected and its claim taken off, as for a refusal on acceptance. In NACHA
  mode the return file names no payment run: an entry is taken to be an
  item's when it has the item's invoice number and amount and went to the
  account the item is to be paid into. A return of an earlier, refused
  payment of the same invoice to the same account would be read as the
  current one's and take its claim off.
- These refusals are read from the bank's mailbox and left in it, because a
  run that took them would take them from the run they are about. mock-bank
  answers a mailbox read by handing over what it lists, so anything else that
  collects from ACME's mailbox first, a test's own check among them, leaves
  nothing to read. `payment_run` itself takes only the NACHA return files, when
  it reconciles.
- Statements stay in the mailbox too, and SAP is asked which of them it holds:
  one is the same when its account, number, day and two balances are. One SAP
  does not post is posted by the next `reconcile`, and the ones after it wait
  behind it, so a statement SAP will never take holds up the account until a
  person posts it. Asking reads every statement SAP has, one request each. It
  is two requests and not one, so two processes reconciling at the same moment
  can both post a statement.
- `Register`, the run's own record from before SAP could hold this, is still
  accepted and no longer needed. Passing one means two records of one fact:
  whoever posts the statements has to be given the same register, or its entry
  outlives the claim and holds an item SAP says is free.

A payment the bank reports without its reference is not cleared. A statement
line that quotes nothing goes to SAP quoting nothing, mock-sap matches no item
to it (it does not fall back to the amount), and the invoice stays open and
claimed by the run that paid it, so no later run pays it either
([#44](https://github.com/rseufert/mock-acme/issues/44)). The run says so as a
problem, with SAP's reason and its own accepted payments of that amount
([#46](https://github.com/rseufert/mock-acme/issues/46)), and a person has to
clear the item or take the claim off. It does the same for any debit SAP
places nowhere, which includes one that was never this run's: the run cannot
tell. mock-bank always gives the reference back, so the first case takes a
statement from somewhere else.

Money arriving clears the receivable it quotes, where SAP can tell which
that is, and where it cannot the money is applied to nothing and
`order_to_cash` says so with SAP's reason
([#42](https://github.com/rseufert/mock-acme/issues/42)). What that leaves:

- A customer who pays short, or over, is applied to nothing. mock-sap posts
  no part payment and no residual item, and nothing here decides whether a
  shortfall is a deduction or an instalment.
- A payer who writes the invoice number in the `EndToEndId` and something
  else in the remittance information is not applied. The remittance
  information is believed over the `EndToEndId`, which is the payer's own
  number for the payment; only a payer who writes no remittance information
  at all has the `EndToEndId` read.
- A BAI2 statement carries no note to payee, so on an account that banks in
  NACHA only a structured reference or the `EndToEndId` can name the invoice.
- `order_to_cash` writes an invoice at one rate of tax, in the standard
  category, for one sales order. A billing document with no tax, or over
  several orders, is not sent, and neither is a credit memo or a
  cancellation. Nobody is reminded when an invoice is past due.
- Who is selling, the rate of tax and where each customer takes its invoices
  are given to `order_to_cash` and not read from SAP: mock-sap has no company
  code master, no rate on a billing document and no e-invoicing address on a
  business partner. A real system holds all three somewhere.

## Releasing

A release is the same three acts as in the mocks,
by one person in one sitting: merge a pull request that sets `version` in
`pyproject.toml` and `__version__` in `mockacme/__init__.py` and dates the
section in [`CHANGELOG.md`](CHANGELOG.md), and has the release's row under
[Tested against](#tested-against), written by `python3 tools/tested_against.py
--write` after the tests have passed; tag that commit `v<version>`; publish
a GitHub Release from the tag. Publishing the Release runs
[`publish.yml`](.github/workflows/publish.yml), which runs the tests, builds,
refuses a tag that disagrees with the package or a "Tested against" row that
disagrees with the mocks it just tested with, and uploads to PyPI through
Trusted Publishing. Running that workflow by hand uploads to TestPyPI instead.

There is no `tools/release.py` here as there is in the mocks: the steps are done
by hand. CI checks that the two places the version is written agree, and that
the version has a row under "Tested against".

## Where the code came from

The modules were copied on 2026-10-04 from the `examples/` folder of the mock
each was written beside, with their tests; `remittance` was written there
afterwards and followed on 2026-10-05. Nothing in them changed but imports,
the lines saying how to run the tests, and issue references, which now name the
repository they belong to.

| Here | From | At |
| --- | --- | --- |
| `po_bridge`, its tests | mock-edi `examples/` | `0e86279` (0.7.0) |
| `invoice_check`, its tests | mock-sap `examples/` | `0ea524d` |
| `remittance`, its tests | mock-sap `examples/` | `73055a2` |
| `bank_messages`, `pay_invoices`, `payment_run`, `procure_to_pay`, their tests | mock-bank `examples/` | `fd618e6` (0.7.0) |

The originals were removed from those repositories on 2026-10-05, and each
left an `examples/README.md` saying which file became which. This is the only
copy.

The repository's settings are described in [docs/GITHUB.md](docs/GITHUB.md), and
how to contribute in [CONTRIBUTING.md](CONTRIBUTING.md).
