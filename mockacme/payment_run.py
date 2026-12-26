#!/usr/bin/env python3
"""A payment run: pay what SAP says is due, and hear from the bank what it took.

The payables side of the chain `pay_invoices` walks from the EDI end. Here
the invoices are already posted in SAP, and the run does what `F110` does:
select the open supplier items that are due, pay each one to the account its
invoice names, and read the bank's `pain.002` to learn which payments it took.

    mock-sap  ──open items──▶  payment_run  ──pain.001──▶  mock-bank
                                            ◀──pain.002──  accepted, or why not
                                            ◀──camt.053──  what actually left
    mock-sap  ◀──FINSTA01─────  payment_run                the items it cleared

Then it reconciles: each `camt.053` for the paying account is converted into a
`FINSTA01` bank statement and posted to SAP, which clears every open item a
debit line pays by reference and amount.

What it gets right that is easy to get wrong:

- **SAP decides what is payable, not the run.** The selection asks for
  supplier lines (`K`) that are not cleared and not blocked, and pays only the
  ones due by the run date. A blocked invoice is blocked for a reason; a run
  that pays it anyway has overruled somebody.
- **One payment per open item, and its `EndToEndId` is the supplier's own
  invoice number** (`SupplierInvoiceIDByInvcgParty`), which is what the
  supplier's remittance and the bank statement will both carry back. The open
  item does not have it, so each item is joined to its supplier invoice
  through the accounting document.
- **Except where a supplier has a credit memo open.** Then their invoices
  less their credit memos are one payment for the difference, as F110 pays
  (#104), carried by the invoice with the first reference. The statement
  brings back that one reference, and SAP clears the set only when the line
  names every document, so `quote_sets` finds the rest in SAP by the run's
  claim. See `net`.
- **The account is the one the invoice names** (`BPBankAccountInternalID`),
  not whichever of the supplier's accounts comes back first.
- **The run is its own identity.** `MsgId` is made of the run date and the
  run's identification, as `F110`'s are, so running the same run again sends
  a file the bank has already seen. The bank refuses it with `DUPL`, and that
  refusal must not undo what the first file did. A NACHA header has no
  `MsgId`, so there the identification goes into the file creation time and
  modifier, which hold one to three letters or digits exactly. Two runs on one
  day are then never one file, and a longer identification is refused.
- **A statement is checked before it is believed.** Opening balance plus the
  entries must be the closing balance, to the cent. When it is not, the
  difference is a payment the statement left out; the accepted payment for
  exactly that amount is reported as unreconciled, and its item stays open.
- **An item is paid by one run at a time.** SAP has no state between open
  and cleared (mock-sap#90), so an item this company has already instructed a
  bank to pay still looks open to the next selection. The run keeps a
  `Register` of what it has sent, written before the file goes out, and a
  later run leaves those items alone until the bank refuses the payment or
  SAP clears it. See `Register` for what that does and does not promise.
- **Accepted is not paid.** An item is paid when a statement shows the debit
  and SAP clears it. A payment made after the cutoff is on the next business
  day's statement, not today's, and until then it is simply still accepted.
- **Accepted can still be refused.** A bank can refuse a payment it accepted,
  on the day it was to settle, when the paying account closed in between: a
  second `pain.002`, or in NACHA mode a return file, and no statement ever
  shows it. `reconcile` reads it and the item is `rejected` with the bank's
  code, and its claim comes off, as for a refusal on acceptance. A later run
  that finds such an item claimed by another run reads the same refusal and
  takes the claim off itself, so the invoice is not skipped for ever.
- **Paid is not final.** A payment the receiving bank sends back arrives days
  later as a credit on a statement, under the same `EndToEndId`. Posted to
  SAP, it reverses the clearing and the invoice is owed again: `returned`,
  with the bank's reason, and open to the next run. SAP keeps it
  distinguishable from an invoice that was never paid.

Standard library only, and it imports neither mock: it talks to both over
HTTP as it would to a real S/4HANA system and a real bank. What it shares
with `pay_invoices.py` is in `bank_messages.py`, which a copy takes with it.
"""
from __future__ import annotations

import datetime
import http.cookiejar
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from . import net
from .bank_messages import (ACCEPTED, NO_ANSWER, PAIN001, bank_documents, call, child_text,
                           entries, tag)

ODATA = "/sap/opu/odata/sap"
ITEMS = ODATA + "/API_OPLACCTGDOCITEMCUBE_SRV/A_OperationalAcctgDocItemCube"
INVOICES = ODATA + "/API_SUPPLIERINVOICE_PROCESS_SRV/A_SupplierInvoice"
BANKS = ODATA + "/API_BUSINESS_PARTNER_SRV/A_BusinessPartnerBank"

# What SAP is asked for: supplier lines, not cleared, not blocked. Due is
# compared here, against the run date, rather than in the filter.
OPEN_SUPPLIER_ITEMS = ("AccountingDocumentItemType eq 'K' and "
                       "ClearingAccountingDocument eq '' and "
                       "PaymentBlockingReason eq ''")

# SAP's key for a payment run is the pair F110 asks for: an identification of up
# to six characters (`LAUFI`) and the run date (`LAUFD`). A run writes both on
# each invoice it is about to pay, SAP carries them to the open item, and that
# is how the next run knows the item is in flight (mock-sap#90).
RUN_ID_LENGTH = 6

# What a credit line on a FINSTA01 declares itself to be, in `E1IDPF1-LINACTION`
# (mock-sap#89): a payment of ours coming back, or money arriving.
RETURNED, RECEIVED = "RET", "RCV"

# Payment methods this run pays by transfer. Blank is the supplier's default,
# which is what an inbound INVOIC posts with.
TRANSFER = {"", "T"}

# The mailbox types a statement arrives as, and the NACHA return file an ACH
# payment's reason comes back in; and what each is called in a problem.
STATEMENT_KINDS = ("camt.053", "bai2")
# What a BAI2 statement cannot carry back unchanged (mock-bank#171, mock-bank#164 item 2). BAI2 has
# no escape character, so `mockbank.bai2._safe` replaces anything that would end a
# field, a record or a line with a space - and SAP matches the structured
# reference exactly. A reference that comes back changed never clears its invoice,
# so every run selects it again and pays it again.
#
# This is `mockbank.bai2.UNSAFE + CONTROLS`, written out because this example
# imports no mock; `tests/test_payment_run_readers.py` holds the two equal, so the
# copy cannot drift from the writer it is about.
UNCARRIABLE = ((",", "/", "\u2028", "\u2029", "\u0085")
               + tuple(chr(code) for code in range(0x20)) + ("\x7f",))

NACHA_RETURN = "nacha.return"
WHAT = {"camt.053": "statement", "bai2": "BAI2 statement",
        NACHA_RETURN: "return file"}

# NACHA mode: the run identifications a file header can tell apart (see
# `nacha_time_and_modifier`), the 36 file ID modifiers, and the first amount an
# entry's ten digits of cents cannot hold.
IDENTIFICATION = re.compile(r"[A-Z0-9]{1,3}")
# What a NACHA record holds: the printable characters of ASCII. A control
# character is ASCII too, and a line feed among them ends the record where it
# stands, so `str.isascii()` is not the test.
NACHA_PRINTABLE = re.compile(r"[ -~]*")
# A routing number: nine of the digits 0 to 9. `str.isdigit()` is true of
# other digits too, a superscript two among them, and those are not ASCII.
ROUTING = re.compile(r"[0-9]{9}")
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
NACHA_AMOUNT_LIMIT = Decimal("100000000.00")


def unprintable(text: str) -> List[str]:
    """The characters of `text` a NACHA record does not hold, each once."""
    return sorted(set(NACHA_PRINTABLE.sub("", text)))


def naming(text: str) -> str:
    """The end of a refusal: which characters they are, or "" if there are none."""
    found = unprintable(text)
    return ": it holds %s" % ", ".join(repr(c) for c in found) if found else ""


def odata(base: str, path: str, **query) -> List[Dict]:
    """Every row of an entity set, following the server's paging."""
    query["$format"] = "json"
    url = base.rstrip("/") + path + "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    rows: List[Dict] = []
    while url:
        with urllib.request.urlopen(url, timeout=net.TIMEOUT) as response:
            payload = json.loads(response.read())["d"]
        rows.extend(payload["results"])
        url = payload.get("__next", "")
    return rows


def credit_memo(row: Dict) -> bool:
    """Whether an open supplier item is a credit memo: a debit on the
    supplier's account, `DebitCreditCode` `S`. An invoice is `H`. The amount's
    sign says nothing: SAP stores it unsigned and lets the code say the side,
    so a row with no code is read as an invoice, as it always was."""
    return row.get("DebitCreditCode") == "S"


# A payment run's MsgId (`Run.msg_id`), read back off a statement line: the
# run's date and identification, which is what its claims in SAP carry.
SENT_AS = re.compile(r"F110-(\d{8})-(.{1,%d})$" % RUN_ID_LENGTH)


def amount_of(row: Dict) -> Decimal:
    return abs(Decimal(row["AmountInTransactionCurrency"])).quantize(Decimal("0.01"))


def owed(items: Iterable["Item"]) -> Decimal:
    """What a set of documents comes to: invoices less credit memos."""
    return sum((-Decimal(i.invoiced or i.amount) if i.credit
                else Decimal(i.invoiced or i.amount) for i in items), Decimal("0.00"))


def to_sap_date(day: datetime.date) -> str:
    """A date as OData V2 writes one in JSON: `/Date(1788220800000)/`."""
    return "/Date(%d)/" % ((day - datetime.date(1970, 1, 1)).days * 86400000)


def sap_date(raw: str) -> Optional[datetime.date]:
    """OData V2's `/Date(1788220800000)/`, as a date."""
    found = re.search(r"-?\d+", raw or "")
    if not found:
        return None
    return (datetime.datetime(1970, 1, 1)
            + datetime.timedelta(milliseconds=int(found.group()))).date()


class Register:
    """The run's own copy of what it has sent to a bank and is not yet settled.

    **SAP holds this now, and a run does not need a register.** From mock-sap
    0.19.0 the open item itself says which payment run has it in flight
    (mock-sap#90), `PaymentRun` writes that before a file goes out, and every
    other run reads it, whichever machine or program it is. This class is from
    before SAP could say so (#2), when the only place the fact could live was
    with whoever did the paying. It is kept for a caller that already passes
    one, and it adds one thing: a record that is the caller's own, which holds
    even if somebody takes the claim off the invoice in SAP.

    One entry per open item, keyed by `company code/fiscal year/accounting
    document`, saying which run's file carries it. An entry is written **before**
    the file is sent, so that a crash between the two leaves an item held back
    rather than free to be paid twice. It goes when one of two things is known:

    - the bank refused the payment, so no money moved and the item is owed;
    - SAP cleared the item from a statement. If that payment later comes back,
      SAP reopens the item, and it is open to the next run as it should be.

    Anything else leaves it held: accepted and not yet on a statement, a
    statement that did not add up, a bank that never answered. **A held item is
    not paid again by a different run**, and that run says which run holds it.
    The run that holds it may send its file again, because the bank knows that
    file and refuses a copy. An entry nothing will ever resolve - the bank lost
    the file, say - is for a person to `release`.

    `Register(path)` keeps the entries in a JSON file, rewritten whole and
    swapped into place on every change. `Register()` keeps them in memory, which
    covers one process and nothing else.

    What it costs. It is a second record of one fact, and it is let go by this
    code where SAP's is let go by SAP. **Whoever posts the statements has to be
    given the same register, or an entry outlives the claim**: SAP clears the
    item, the payment comes back, SAP reopens it free to pay, and the run with
    the old entry still leaves it alone. Two processes writing one file at the
    same moment are not kept apart either; nothing here locks it.
    """

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self.entries: Dict[str, Dict[str, str]] = {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
            if stored.get("version") != 1:
                # Not guessed at: an entry misread is an invoice paid twice or
                # never, and neither is found until a supplier calls.
                raise ValueError("%s is not a payment register this version reads: "
                                 "its version is %r, not 1" % (path, stored.get("version")))
            self.entries = stored["in_payment"]

    def holder(self, document: str) -> Optional[Dict[str, str]]:
        """The entry holding this open item, or None when it is free to pay."""
        return self.entries.get(document)

    def hold(self, items: List["Item"], run: "Run") -> None:
        """Record that `run`'s file carries these items. Call before sending."""
        for item in items:
            self.entries[item.document] = {
                "msg_id": run.msg_id, "run_on": run.run_on.isoformat(),
                "reference": item.reference, "amount": item.amount,
                "currency": item.currency}
        self.save()

    def release(self, document: str) -> bool:
        """Forget an item, so that the next run may pay it. True if it was held.

        `document` is the full key, or the accounting document number alone,
        which is all SAP gives back when it clears from a statement.
        """
        held = [key for key in self.entries
                if key == document or key.rsplit("/", 1)[-1] == document]
        for key in held:
            del self.entries[key]
        if held:
            self.save()
        return bool(held)

    def save(self) -> None:
        if not self.path:
            return
        # Written beside the file and swapped in, so that a crash half way
        # through leaves the old register rather than half of the new one.
        scratch = self.path + ".writing"
        with open(scratch, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "in_payment": self.entries}, handle,
                      indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, self.path)


@dataclass
class Item:
    """One open item, and what became of it."""
    document: str               # company code/fiscal year/accounting document
    supplier: str
    reference: str = ""         # the supplier's invoice number: the EndToEndId
    amount: str = "0.00"
    currency: str = "EUR"
    due_on: str = ""
    name: str = ""
    iban: str = ""
    bic: str = ""
    routing: str = ""           # in NACHA mode: the receiving bank's ABA number
    account: str = ""           # in NACHA mode: the account number there
    status: str = "selected"    # selected, skipped, sent, accepted, rejected,
                                # cleared, unreconciled, returned
    reason: str = ""            # a reason code from the bank, or why it was skipped
    invoice: str = ""           # supplier invoice/fiscal year: where a claim is written
    run_id: str = ""            # the payment run SAP says has it in flight, if any,
    run_date: str = ""          # and that run's date
    credit: bool = False        # a credit memo: money the supplier owes back (#95)
    # A payment that nets (#104): the supplier's other invoices and their credit
    # memos, paid in this item's one transfer, whose `amount` is then the net.
    netted: List["Item"] = field(default_factory=list)
    invoiced: str = ""          # this item's own amount, where `amount` is a net

    def members(self) -> List["Item"]:
        """Every document this payment settles: itself, then what it nets."""
        return [self] + self.netted

    def release_order(self) -> List["Item"]:
        """The order a set's claims come off in (#104): the other invoices,
        then the credit memos, and this one, whose reference the bank knows
        the payment by, last. A crash part way leaves a set with this one in
        it, or this one alone, and either is found again by its reference."""
        return ([m for m in self.netted if not m.credit]
                + [m for m in self.netted if m.credit] + [self])

    def claim_order(self) -> List["Item"]:
        """The order a set's claims go on in (#104): every credit memo before
        any invoice. A crash part way leaves the credit memos claimed with
        some of the invoices, or none of the invoices, and never invoices
        claimed without what is to be taken off them."""
        return ([m for m in self.netted if m.credit]
                + [m for m in self.netted if not m.credit] + [self])


@dataclass
class Run:
    run_on: datetime.date
    identification: str
    items: List[Item] = field(default_factory=list)
    http_status: Optional[int] = None
    duplicate: bool = False     # the bank already had this run's file
    # What the bank said to the file itself when it refused it whole: the
    # reason code and the words with it, or two empty strings.
    refused: Tuple[str, str] = ("", "")
    # One per statement: its number, day, whether it adds up, what SAP cleared
    # and could not place, and the FINSTA01. `already` is true when SAP held it
    # before this run read it, and `error` is there when SAP did not post it.
    statements: List[Dict] = field(default_factory=list)
    # What went wrong talking to either side, in words, rather than an
    # exception half way through a reconciliation.
    problems: List[str] = field(default_factory=list)
    nacha_origin: str = ""      # the company identification, in NACHA mode
    # NACHA mode: each returned entry's R code, by its identification number,
    # from the bank's return files. Kept on the run because the return file and
    # the statement that credits the money back need not arrive together.
    return_reasons: Dict[str, str] = field(default_factory=dict)

    @property
    def msg_id(self) -> str:
        """The file's identity: what the bank tells two files apart by.

        A `pain.001`'s is its `MsgId`. A NACHA file has none; the bank reads the
        immediate origin, creation date, time and file ID modifier instead, so
        in NACHA mode the header is built from the run and this says what the
        bank will read from it. Either way the same run is the same file.
        """
        if self.nacha_origin:
            return "%s-%s%s%s" % ((self.nacha_origin, self.run_on.strftime("%y%m%d"))
                                  + nacha_time_and_modifier(self.identification))
        return "F110-%s-%s" % (self.run_on.strftime("%Y%m%d"), self.identification)

    def paying(self) -> List[Item]:
        return [i for i in self.items if i.status not in ("selected", "skipped")]


class PaymentRun:
    """Select from SAP, pay through the bank, and read back the pain.002.

    `company` is the paying account: `{"name", "iban", "bic"}`. House-bank
    data is not read from SAP here; it is the run's own configuration.

    `file_format="nacha"` pays in dollars by ACH instead (mock-bank#55): the file is a
    NACHA file, the answer the bank's acknowledgement, and the suppliers are
    paid to the routing and account numbers SAP holds for them (`BankNumber`,
    `BankAccount`). `company` then also carries `company_id`, the company
    identification the bank knows the account by, and `routing`, the bank's.
    A NACHA account's statement may be BAI2 rather than a `camt.053`, and the
    reason an ACH payment came back is in the bank's NACHA return file:
    `reconcile` reads all three into the same statement (mock-bank#57).

    **An item a run has sent is not paid again by another** (#2, #21). Before
    a file goes out, the run writes its identification and date on each
    invoice in it, as `PaymentRunID` and `PaymentRunDate`; SAP carries them to
    the open item, and a run that finds another run's there leaves the item
    alone and says whose it is. SAP takes the claim off when a statement clears
    the item and when a payment that came back reopens it. The run takes it off
    when the bank refuses the payment, which SAP cannot see. So `identification`
    is one to six characters, SAP's own limit for it, and this needs mock-sap
    0.19.0 or later.

    What that does not do: reading the open items and writing the claim are
    two requests, and two runs that both read before either writes both pay.
    It narrows that window to the moment of selection; it does not close it.

    `register` is optional: the run's own copy of the same fact, from before
    SAP could hold it. See `Register` for what it adds and what it costs.

    `now` is the clock a `pain.001` says it was created by: the computer's own,
    in UTC, unless one is given. It does not choose the run date, which `run` is
    given, and a NACHA file has no other: it is dated by the run.
    """

    def __init__(self, sap: str, bank: str, company: Dict[str, str],
                 file_format: str = "iso20022", register: Optional[Register] = None,
                 now: Optional[Callable[[], datetime.datetime]] = None):
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        # None unless given one: SAP's open item is where "in payment" lives.
        self.register = register
        self.sap = sap
        self.bank = bank
        self.company = company
        if file_format not in ("iso20022", "nacha"):
            raise ValueError("file_format is 'iso20022' or 'nacha', not %r" % file_format)
        self.nacha = file_format == "nacha"
        self.currency = "USD" if self.nacha else "EUR"
        self.session = SapSession(sap)

    def run(self, run_on: datetime.date, identification: str) -> Run:
        run = Run(run_on, identification,
                  nacha_origin=self.company["company_id"] if self.nacha else "")
        refusal = self.refusal(identification)
        if refusal:
            # Nothing selected is nothing paid; the run could not have said
            # in SAP which run it is, or its file could not have been told
            # apart from another, or could not be written.
            run.problems.append(refusal + ", so no open item was selected")
            return run
        try:
            run.items = self.select(run_on)
        except urllib.error.HTTPError as error:
            run.problems.append("SAP answered %d to the selection, so no open item "
                                "was selected" % error.code)
            return run
        except (urllib.error.URLError, OSError) as error:
            # Nothing selected is nothing paid, which is the safe side; the
            # problem says why the list is empty rather than leaving it to look
            # like a day with nothing due.
            run.problems.append(unanswered("SAP", "no open item was selected", error))
            return run
        self.hold_back(run, self.late_refusals(run))
        self.net(run)
        self.send(run)
        self.read_status(run)
        self.follow(run)
        return run

    def refusal(self, identification: str) -> str:
        """Why a run cannot go by this identification, or ""."""
        if not 1 <= len(identification) <= RUN_ID_LENGTH:
            return ("identification %r is not one to %d characters, which is what "
                    "SAP's key for a payment run holds" % (identification, RUN_ID_LENGTH))
        return self.nacha_refusal(identification) if self.nacha else ""

    def hold_back(self, run: Run, late: Optional[Dict] = None) -> None:
        """Leave alone what another run has already sent to the bank (#2).

        SAP still lists the item as open, because nothing clears it until the
        statement is posted; what it says instead is which run has it. The run
        that holds it is not held back from its own items: sending its file
        again is how a run that got no answer finds out whether the bank has
        it, and the bank refuses a copy.

        Nor from an item the bank refused after accepting it (`late`, from
        `late_refusals`): that run's claim is taken off here, because no
        money moved and nothing else would ever take it off.
        """
        ours = (run.identification, run.run_on.isoformat())
        unread = (late or {}).get("unread", "")
        if late and not unread:
            self.refused_sets(run, late)
        for item in run.items:
            if item.status != "selected":
                continue
            if unread and item.run_id and (item.run_id, item.run_date) != ours:
                # Said once, and only where it matters: an item another run
                # holds may be one the bank has since refused.
                run.problems.append("the bank's mailbox %s, so whether the bank refused "
                                    "any payment another run holds was not read" % unread)
                unread = ""
            code, words = (self.refused_later(item, late)
                           if late and item.run_id and (item.run_id, item.run_date) != ours
                           else ("", ""))
            if code:
                held_by = (item.run_id, item.run_date)
                self.let_go(run, item)
                if not item.run_id:
                    if self.register:
                        self.register.release(item.document)
                    run.problems.append(
                        "the bank refused %s from payment run %s of %s after it had "
                        "accepted it (%s: %s), so that run's claim was taken off and "
                        "this run pays it" % ((item.reference,) + held_by + (code, words)))
            if item.run_id and (item.run_id, item.run_date) != ours:
                item.status = "skipped"
                item.reason = ("in payment: SAP has it with payment run %s of %s, and "
                               "it has not been cleared or refused since"
                               % (item.run_id, item.run_date or "no date"))
                continue
            held = self.register.holder(item.document) if self.register else None
            if held and held["msg_id"] != run.msg_id:
                item.status = "skipped"
                item.reason = ("in payment: %s carried it to the bank on %s and it "
                               "has not been cleared or refused since"
                               % (held["msg_id"], held["run_on"]))

    def refused_sets(self, run: Run, late: Dict) -> None:
        """Claims a refused payment left behind, released before selection.

        **A netted payment another run sent** (#104). The refusal names the
        payment by one reference, the carrier's, and every document it would
        have settled holds that run's claim. So the documents one run claimed
        for one supplier, with a credit memo among them, are looked up
        together, and a refusal of any releases them all, carrier last, as
        `PaymentRun.release` would. Every document carrying the claim counts,
        whatever this run makes of it: one this run cannot pay would keep the
        claim for good, since the refusal is not under its reference.

        **This run's own payment, when the run is started again.** A refusal
        releases the documents of the payment it names and no others: the
        set, where a credit memo is among what this run claimed for the
        supplier, or else that one invoice, each of which was its own payment.
        A payment the bank still has keeps its claim and its status. What was
        released is not sent again under this run's file, and nor is anything
        of that supplier's this run did not claim: sent under the same MsgId,
        a bank that does not refuse a copy would pay what was left of a set
        without its credit memos, or a set formed afresh. The next run pays
        them.
        """
        ours = (run.identification, run.run_on.isoformat())
        sets: Dict[Tuple[str, str, str], List[Item]] = {}
        for item in run.items:
            if item.run_id and item.invoice:
                sets.setdefault((item.run_id, item.run_date, item.supplier), []).append(item)
        for (run_id, run_date, supplier), members in sets.items():
            own = (run_id, run_date) == ours
            netted = any(m.credit for m in members)
            if not netted:
                if own:
                    self.refused_own_payments(run, supplier, members, late)
                continue    # another run's payments of one invoice: `hold_back` reads those
            for carrier in members:
                if carrier.credit:
                    continue
                code, words = self.refused_later(carrier, late)
                if not code:
                    continue
                payment = Item(document=carrier.document, supplier=supplier,
                               reference=carrier.reference, invoice=carrier.invoice,
                               run_id=carrier.run_id, run_date=carrier.run_date,
                               netted=[m for m in members if m is not carrier])
                self.release(run, payment)
                carrier.run_id, carrier.run_date = payment.run_id, payment.run_date
                if own:
                    self.not_again(run, supplier, members, carrier.reference, code, words)
                elif not carrier.run_id:
                    run.problems.append(
                        "the bank refused %s from payment run %s of %s after it had "
                        "accepted it (%s: %s), so that run's claims on the %d documents "
                        "it netted were taken off and this run pays them"
                        % (carrier.reference, run_id, run_date, code, words, len(members)))
                break

    def refused_own_payments(self, run: Run, supplier: str, members: List[Item],
                             late: Dict) -> None:
        """This run's payments of one invoice each, started again: each refusal
        releases its own invoice only. A lone carrier whose set was half
        released is one of these, and releasing it alone is right for it too."""
        for item in members:
            code, words = self.refused_later(item, late)
            if not code:
                continue
            self.release(run, item)
            self.not_again(run, supplier, [item], item.reference, code, words)

    @staticmethod
    def not_again(run: Run, supplier: str, released: List[Item], reference: str,
                  code: str, words: str) -> None:
        """What a refusal of this run's own payment released, and what this run
        did not claim for that supplier, is not sent under this run's file."""
        ours = (run.identification, run.run_on.isoformat())
        for item in run.items:
            if item.supplier != supplier or item.status != "selected":
                continue
            if item in released or (item.run_id, item.run_date) != ours:
                item.status, item.reason = "skipped", (
                    "the bank refused this run's payment of %s (%s: %s), so it is not "
                    "sent again under the same file; the next run pays it"
                    % (reference, code, words))

    def nacha_refusal(self, identification: str) -> str:
        """Why this run cannot be a NACHA file from this company, or "".

        The bank tells files apart by origin, date, time and modifier, and
        the time and modifier are all a run's identification can go into: an
        identification of up to three letters and digits fits exactly, so two
        runs never share a file and the same run is always the same file (see
        `nacha_time_and_modifier`). A longer one would have to be hashed, and
        two runs that hashed alike would be one file to the bank: the second
        refused as `DUPL`, a repeat to all appearances, and never paid.
        """
        if not IDENTIFICATION.fullmatch(identification):
            return ("identification %r is not one to three capital letters or digits, "
                    "which is what a NACHA file header can tell apart" % identification)
        company_id, name = self.company["company_id"], self.company["name"]
        if len(company_id) > 10 or unprintable(company_id):
            return ("company identification %r is not ten printable ASCII characters "
                    "or fewer%s" % (company_id, naming(company_id)))
        if unprintable(name):
            return ("company name %r is not printable ASCII, which a NACHA file "
                    "is%s" % (name, naming(name)))
        routing = self.company.get("routing", "")
        if not ROUTING.fullmatch(routing):
            # It heads the file and its first eight digits are in every batch
            # and trace number. A file with any other in that place is one the
            # bank cannot answer by name, and its items would wait for ever.
            return "company routing number %r is not nine digits" % routing
        return ""

    # -- 1. select -------------------------------------------------------------

    def select(self, run_on: datetime.date) -> List[Item]:
        items = []
        for row in odata(self.sap, ITEMS, **{"$filter": OPEN_SUPPLIER_ITEMS}):
            due = sap_date(row.get("NetDueDate"))
            credit = credit_memo(row)
            # A credit memo is a debit on the supplier's account: money they
            # owe back, not money owed to them (#95). Due or not, it is theirs
            # to settle against what is owed them, so it is taken whatever its
            # date, and `net` takes it off their invoices (#104).
            if not credit and (due is None or due > run_on):
                continue
            item = Item(document="%s/%s/%s" % (row["CompanyCode"], row["FiscalYear"],
                                               row["AccountingDocument"]),
                        supplier=row["Supplier"], due_on=due.isoformat() if due else "",
                        currency=row["TransactionCurrency"], credit=credit,
                        run_id=row.get("PaymentRunID") or "",
                        amount=str(abs(Decimal(row["AmountInTransactionCurrency"]))
                                   .quantize(Decimal("0.01"))))
            claimed_on = sap_date(row.get("PaymentRunDate"))
            item.run_date = claimed_on.isoformat() if claimed_on else ""
            if credit:
                self.complete_credit(item, row)
            else:
                self.complete(item, row)
            items.append(item)
        items.sort(key=lambda i: (i.supplier, i.reference, i.document))
        return items

    def complete_credit(self, item: Item, row: Dict) -> None:
        """A credit memo's invoice and reference: where its claim is written,
        and what the statement must quote for SAP to take it off (#104). No
        account: nothing is paid to it."""
        invoices = odata(self.sap, INVOICES, **{"$filter": (
            "AccountingDocument eq '%s' and FiscalYear eq '%s' and CompanyCode eq '%s'"
            % (row["AccountingDocument"], row["FiscalYear"], row["CompanyCode"]))})
        if not invoices:
            item.status, item.reason = "skipped", "no supplier invoice for this credit memo"
            return
        invoice = invoices[0]
        item.invoice = "%s/%s" % (invoice["SupplierInvoice"], invoice["FiscalYear"])
        item.reference = invoice["SupplierInvoiceIDByInvcgParty"]
        if not item.reference:
            item.status, item.reason = "skipped", "the credit memo has no supplier reference"
        elif len(item.reference) > 35 or unprintable(item.reference):
            # Quoted in the payment's remittance, which holds 35, and on the
            # statement SAP is sent: one that cannot be quoted cannot be netted.
            item.status, item.reason = "skipped", (
                "reference %r is not up to 35 printable ASCII characters, as a "
                "payment's remittance quotes one%s" % (item.reference, naming(item.reference)))
        elif item.currency != self.currency:
            item.status, item.reason = "skipped", (
                "a credit memo in %s, which a run paying %s does not net"
                % (item.currency, self.currency))

    def net(self, run: Run) -> None:
        """Take each supplier's credit memos off their invoices: one payment
        for the difference, as SAP's F110 pays (#104).

        A supplier's selected invoices and credit memos become one payment,
        carried by the invoice with the first reference, whose `amount` is
        then the net; the rest are its `netted`. When the credit memos come to
        as much as the invoices or more, nothing is paid, and they are carried
        forward to a run with more to pay. An invoice this run cannot pay is
        left out, for its own reason, and the rest net without it. A credit
        memo that cannot be quoted holds the supplier's invoices: paid whole,
        the supplier would be paid more than they are owed.

        **A run started again pays what it claimed.** A document claimed by
        this run may be in the file the bank already has, so the payment is
        exactly the documents that carry this run's claim, and what has come
        due or been credited since waits for the next run. Credit memos are
        claimed first (`Item.claim_order`), so a crash leaves them all claimed
        with some invoices, which is a smaller net, or no invoice at all, and
        then no file can have gone: the claims come off and the set is formed
        again. Likewise a claimed part that nets to nothing.

        In NACHA mode nothing is netted: an entry has one reference and so
        does a BAI2 statement, so the supplier's invoices are left for a person.
        Then the duplicate reference check, on the payments alone.
        """
        ours = (run.identification, run.run_on.isoformat())
        by_supplier: Dict[str, List[Item]] = {}
        for item in run.items:
            by_supplier.setdefault(item.supplier, []).append(item)
        carriers = {}
        for supplier, group in by_supplier.items():
            credits = [i for i in group if i.credit and i.currency == self.currency]
            if not credits:
                continue
            invoices = [i for i in group if not i.credit and i.status == "selected"]
            open_credits = [i for i in credits if i.status == "selected"]
            if self.nacha:
                for item in invoices:
                    item.status, item.reason = "skipped", (
                        "supplier %s has %s open, which SAP's payment run would net "
                        "against this invoice; an ACH entry and a BAI2 statement carry "
                        "one reference, so it is left for a person" % (
                            supplier, "; ".join("credit memo %s of %s %s" % (
                                c.document.rsplit("/", 1)[-1], c.amount, c.currency)
                                for c in credits)))
                for item in open_credits:
                    item.status, item.reason = "skipped", (
                        "a credit memo of %s %s: money supplier %s owes back, which "
                        "this run does not net" % (item.amount, item.currency, supplier))
                continue
            # Another run that claimed a credit memo of theirs and no invoice it
            # outweighs sent no file: its carrier would be an invoice, and its
            # net more than nothing. It stopped half way, or is half way now,
            # so its claims are not this run's to take off. Paid whole without
            # that credit memo, the supplier is paid more than they are owed.
            stalled = self.stalled_claims(run, group)
            if stalled:
                for item in invoices + open_credits:
                    item.status, item.reason = "skipped", stalled
                continue
            # Before this run skips any of them: a credit memo `complete_credit`
            # could not quote, not one another run holds.
            unquotable = [c for c in credits if c.status == "skipped"
                          and not c.reason.startswith("in payment")]
            claimed = [i for i in invoices + open_credits if (i.run_id, i.run_date) == ours]
            if claimed:
                if (any(not i.credit for i in claimed)
                        and owed(claimed) > 0):
                    for item in invoices + open_credits:
                        if item not in claimed:
                            item.status, item.reason = "skipped", (
                                "not in this run's payment to supplier %s when it was "
                                "sent; left for the next run" % supplier)
                    invoices = [i for i in claimed if not i.credit]
                    open_credits = [i for i in claimed if i.credit]
                    unquotable = []     # the payment went as it was claimed
                else:
                    # No file with these can have gone: its carrier would be
                    # an invoice, and its net more than nothing.
                    for item in sorted(claimed, key=lambda i: i.credit):
                        self.let_go(run, item)
                    if any(i.run_id for i in claimed):
                        for item in invoices + open_credits:
                            item.status, item.reason = "skipped", (
                                "part of supplier %s's payment is still claimed in SAP "
                                "by this run, which could not be taken off" % supplier)
                        continue
            if unquotable:
                for item in invoices:
                    item.status, item.reason = "skipped", (
                        "supplier %s has %s, which cannot be netted against this "
                        "invoice, so it is left for a person" % (supplier, "; ".join(
                            "credit memo %s (%s)" % (c.document.rsplit("/", 1)[-1],
                                                     c.reason) for c in unquotable)))
                for item in open_credits:
                    item.status, item.reason = "skipped", (
                        "carried forward: supplier %s has another credit memo that "
                        "cannot be netted" % supplier)
                continue
            if not open_credits:
                continue
            references = [i.reference for i in invoices + open_credits]
            if len(set(references)) != len(references):
                for item in invoices + open_credits:
                    item.status, item.reason = "skipped", (
                        "two of supplier %s's documents have the same reference, so "
                        "the payment could not say which it settles" % supplier)
                continue
            net = owed(invoices + open_credits)
            if not invoices:
                for item in open_credits:
                    item.status, item.reason = "skipped", (
                        "carried forward: supplier %s has no invoice due in this run to "
                        "take it off" % supplier)
                continue
            if net <= 0:
                for item in invoices + open_credits:
                    item.status, item.reason = "skipped", (
                        "carried forward: supplier %s's credit memos (%s %s) come to as "
                        "much as the invoices due (%s %s) or more, so nothing is paid"
                        % (supplier, owed(open_credits).copy_negate(), self.currency,
                           owed(invoices), self.currency))
                continue
            invoices.sort(key=lambda i: i.reference)
            carrier = invoices[0]
            carrier.invoiced = carrier.amount
            carrier.netted = invoices[1:] + sorted(open_credits, key=lambda i: i.reference)
            carrier.amount = str(net)
            carriers[id(carrier)] = carrier
        netted = {id(m) for c in carriers.values() for m in c.netted}
        run.items = [i for i in run.items if id(i) not in netted]
        for item in run.items:
            if item.credit and item.status == "selected":
                item.status, item.reason = "skipped", (
                    "carried forward: supplier %s has no invoice due in this run to "
                    "take it off" % item.supplier)
        # Two suppliers may use the same invoice number; two payments in one
        # file must not share an EndToEndId, or the pain.002 cannot say which.
        seen = set()
        for item in run.items:
            if item.status == "selected" and item.reference in seen:
                item.status, item.reason = "skipped", "another item in this run has the same reference"
            seen.add(item.reference)
        self.follow(run)

    @staticmethod
    def stalled_claims(run: Run, group: List[Item]) -> str:
        """Why a supplier's invoices wait for another run started again, or ""."""
        ours = (run.identification, run.run_on.isoformat())
        by_run: Dict[Tuple[str, str], List[Item]] = {}
        for item in group:
            if item.run_id and (item.run_id, item.run_date) != ours:
                by_run.setdefault((item.run_id, item.run_date), []).append(item)
        for (run_id, run_date), claimed in sorted(by_run.items()):
            credits = [i for i in claimed if i.credit]
            if credits and (all(i.credit for i in claimed) or owed(claimed) <= 0):
                return ("payment run %s of %s claimed %s of supplier %s and sent "
                        "nothing; start %s again" % (
                            run_id, run_date, "; ".join(
                                "credit memo %s" % (c.reference or c.document)
                                for c in credits), group[0].supplier, run_id))
        return ""

    @staticmethod
    def follow(run: Run) -> None:
        """What became of a payment is what became of what it netted, until
        SAP clears or reopens each document for itself (`settle`)."""
        for carrier in run.items:
            for member in carrier.netted:
                if member.status not in ("cleared", "returned"):
                    member.status = carrier.status
                    member.reason = carrier.reason

    def complete(self, item: Item, row: Dict) -> None:
        """The invoice behind an open item, and the account it is to be paid into."""
        invoices = odata(self.sap, INVOICES, **{"$filter": (
            "AccountingDocument eq '%s' and FiscalYear eq '%s' and CompanyCode eq '%s'"
            % (row["AccountingDocument"], row["FiscalYear"], row["CompanyCode"]))})
        if not invoices:
            item.status, item.reason = "skipped", "no supplier invoice for this item"
            return
        invoice = invoices[0]
        item.invoice = "%s/%s" % (invoice["SupplierInvoice"], invoice["FiscalYear"])
        item.reference = invoice["SupplierInvoiceIDByInvcgParty"]
        if not item.reference:
            item.status, item.reason = "skipped", "the invoice has no supplier reference"
            return
        if invoice.get("PaymentMethod", "") not in TRANSFER:
            item.status, item.reason = "skipped", "payment method %r is not a transfer" % invoice["PaymentMethod"]
            return
        if item.currency != self.currency:
            item.status, item.reason = "skipped", "%s is in %s, not %s" % (
                "an ACH credit" if self.nacha else "a SEPA transfer", self.currency,
                item.currency)
            return
        if self.nacha and (len(item.reference) > 15 or unprintable(item.reference)
                           or " " in item.reference):
            # The individual identification number holds 15; one cut short
            # would be a reference the supplier cannot match, and one with a
            # space could not be read back from the acknowledgement's words.
            item.status, item.reason = "skipped", (
                "reference %r is not up to 15 printable ASCII characters without a "
                "space, as a NACHA entry's identification number is%s"
                % (item.reference, naming(item.reference)))
            return
        if self.nacha:
            cannot_carry = sorted({c for c in item.reference if c in UNCARRIABLE})
            if cannot_carry:
                # Not a NACHA limit: the entry would carry it. The statement that
                # has to bring it back is the one that cannot, so the payment
                # could never be matched to its invoice and the invoice would be
                # paid again on the next run.
                item.status, item.reason = "skipped", (
                    "reference %r holds %s, which a BAI2 statement cannot carry "
                    "back unchanged, so the payment could not be matched to the "
                    "invoice" % (item.reference,
                                 ", ".join(repr(c) for c in cannot_carry)))
                return
        if self.nacha and Decimal(item.amount) >= NACHA_AMOUNT_LIMIT:
            item.status, item.reason = "skipped", (
                "%s is more than a NACHA entry's ten digits hold" % item.amount)
            return
        banks = odata(self.sap, BANKS, **{"$filter": (
            "BusinessPartner eq '%s' and BankIdentification eq '%s'"
            % (item.supplier, invoice["BPBankAccountInternalID"]))})
        if not banks or (not self.nacha and not banks[0].get("IBAN")):
            item.status, item.reason = "skipped", "no IBAN for account %s of %s" % (
                invoice["BPBankAccountInternalID"], item.supplier)
            return
        bank = banks[0]
        item.iban, item.bic = bank["IBAN"], bank.get("SWIFTCode", "")
        item.name = bank.get("BankAccountHolderName") or item.supplier
        if self.nacha:
            item.routing, item.account = bank.get("BankNumber", ""), bank.get("BankAccount", "")
            if not (item.routing and item.account):
                item.status, item.reason = "skipped", (
                    "no ABA routing and account number for account %s of %s"
                    % (invoice["BPBankAccountInternalID"], item.supplier))
            elif not ROUTING.fullmatch(item.routing):
                item.status, item.reason = "skipped", (
                    "routing number %r of account %s of %s is not nine digits"
                    % (item.routing, invoice["BPBankAccountInternalID"], item.supplier))
            elif len(item.account) > 17:
                # Cut short, an account number is somebody else's account.
                item.status, item.reason = "skipped", (
                    "account number %r is longer than a NACHA entry's 17 characters"
                    % item.account)
            elif unprintable(item.account):
                item.status, item.reason = "skipped", (
                    "account number %r is not printable ASCII, which a NACHA file "
                    "is%s" % (item.account, naming(item.account)))
            elif unprintable(item.name):
                item.status, item.reason = "skipped", (
                    "name %r is not printable ASCII, which a NACHA file is%s"
                    % (item.name, naming(item.name)))

    # -- 2. send ---------------------------------------------------------------

    def send(self, run: Run) -> None:
        # Before the file goes, not after: a crash between the two leaves an
        # item held back rather than free to be paid twice.
        self.claim(run)
        paying = [i for i in run.items if i.status == "selected"]
        if not paying:
            return
        if self.register:
            self.register.hold([m for i in paying for m in i.members()], run)
        run.http_status, body = call(
            self.bank, "POST", "/payments",
            self.nacha_file(run, paying) if self.nacha else self.payment_file(run, paying),
            "text/plain" if self.nacha else "application/xml")
        if run.http_status == NO_ANSWER:
            # Nothing came back, so every item stays selected, for the same run
            # to be sent again. The register keeps them under this run all the
            # same: a request that timed out may have arrived, and a different
            # run paying these now would be the second payment.
            run.problems.append("the bank did not answer, so the payment file was "
                                "not sent: %s" % body.decode("utf-8", "replace"))
            return
        if run.http_status not in (202, 422):
            # 422 is a file the bank rejected, and its pain.002 says why; any
            # other answer means the file may not have arrived at all.
            run.problems.append("the bank answered %d to the payment file: %s"
                                % (run.http_status, body.decode("utf-8", "replace")[:200]))
        if run.http_status == 422:
            run.refused = refusal_said(body)
        for item in paying:
            item.status = "sent"

    def claim(self, run: Run) -> None:
        """Say in SAP, on each invoice about to be paid, that this run has it.

        An item whose claim SAP did not take is not sent. Paying it would be
        paying something no other run can see is in flight, which is the
        second payment this exists to prevent.
        """
        for item in run.items:
            if item.status != "selected":
                continue
            # A payment that nets claims every document it settles, credit
            # memos first (#104). One SAP did not take is not sent, and what
            # was claimed for it comes off again.
            for member in item.claim_order():
                if member.run_id:
                    continue    # this run's own from last time
                said = self.write_claim(member, run.identification,
                                        to_sap_date(run.run_on))
                if said and not (item.netted and isinstance(said, Unknown)):
                    item.status = "skipped"
                    item.reason = "not claimed in SAP, so not sent: %s" % said
                    run.problems.append("%s was not paid: %s" % (item.reference, said))
                    if item.netted:
                        self.unclaim(run, item)
                    break
                member.run_id = run.identification
                member.run_date = run.run_on.isoformat()
                if said:
                    # SAP may hold it, so it is taken to: taken off below, or
                    # left for a run started again to read as part of the set.
                    item.status = "skipped"
                    item.reason = "not claimed in SAP, so not sent: %s" % said
                    run.problems.append("%s was not paid: %s" % (item.reference, said))
                    self.unclaim(run, item)
                    break

    def unclaim(self, run: Run, item: Item) -> None:
        """Take off what a set that was never sent claimed (#104): every
        invoice first, then the credit memos, stopping at the first SAP does
        not take. Nothing went, so nothing has to be found by the carrier's
        reference, and what is left always has its credit memos: a run
        started again pays no more than that part nets to, or forms the set
        afresh."""
        for member in ([m for m in item.members() if not m.credit]
                       + [m for m in item.members() if m.credit]):
            if member.run_id:
                self.let_go(run, member)
                if member.run_id:
                    return

    def release(self, run: Run, item: Item, register: bool = True) -> None:
        """A payment that moved no money: every document it settles is owed
        again. Their claims come off in `Item.release_order`, and stop at the
        first SAP does not take, so what is left is still found by the
        payment's reference (#104)."""
        for member in item.release_order():
            if member.run_id:
                self.let_go(run, member)
                if member.run_id:
                    return
            if register and self.register:
                self.register.release(member.document)

    def let_go(self, run: Run, item: Item) -> None:
        """Take this run's claim off an item the bank refused: it is owed."""
        said = self.write_claim(item, "", None)
        if said:
            run.problems.append(
                "the bank refused %s, but it is still marked in SAP as in payment "
                "with run %s of %s, so no run will select it until that is taken "
                "off: %s" % (item.reference, item.run_id, item.run_date, said))
        else:
            item.run_id = item.run_date = ""

    def write_claim(self, item: Item, identification: str, date: Optional[str]) -> str:
        """Write a run's key on an invoice, or take it off. "" or what went wrong.

        A write SAP did not answer may have been done. It is read back: a
        claim SAP took and did not say so left the invoice skipped by this
        run and held by every later one as in payment with it, so no run paid
        it (#98). What SAP holds is what counts.
        """
        number, year = item.invoice.split("/")
        try:
            self.session.write(
                "PATCH", "%s(SupplierInvoice='%s',FiscalYear='%s')" % (INVOICES, number, year),
                json.dumps({"PaymentRunID": identification, "PaymentRunDate": date}),
                "application/json")
        except (urllib.error.URLError, OSError) as error:
            if isinstance(error, urllib.error.HTTPError) and not net.may_be_done(error):
                return "SAP answered %d to the payment run on invoice %s: %s" % (
                    error.code, number, error.read().decode("utf-8", "replace")[:200])
            # No answer, or a gateway's 502 or 504, which says nothing of
            # what SAP did: what SAP holds is read back.
            said = (unanswered("SAP", "the payment run was not written on invoice %s"
                               % number, error)
                    if not isinstance(error, urllib.error.HTTPError) else
                    "SAP's gateway answered %d, so the payment run was not written on "
                    "invoice %s" % (error.code, number))
            try:
                rows = odata(self.sap, INVOICES, **{
                    "$filter": "SupplierInvoice eq '%s' and FiscalYear eq '%s'"
                               % (number, year),
                    "$select": "PaymentRunID,PaymentRunDate"})
            except (urllib.error.URLError, OSError):
                return Unknown("%s; nor could it be read back, so SAP may hold it with "
                               "payment run %r" % (said, identification or item.run_id))
            if rows and self.holds(rows[0], identification, date):
                return ""       # SAP did it, and did not say so
            return said
        return ""

    @staticmethod
    def holds(row: Dict, identification: str, date: Optional[str]) -> bool:
        """Whether an invoice as SAP has it carries this claim: the run's
        identification and its date together, as `hold_back` reads a claim,
        since a run of the same name on another day is another run. A claim
        taken off is no identification, whatever date is left."""
        if (row.get("PaymentRunID") or "") != identification:
            return False
        return not identification or sap_date(row.get("PaymentRunDate")) == sap_date(date)

    def payment_file(self, run: Run, items: List[Item]) -> str:
        ET.register_namespace("", PAIN001)

        def add(parent, name, text=None, **attributes):
            element = ET.SubElement(parent, "{%s}%s" % (PAIN001, name), attributes)
            if text is not None:
                element.text = text
            return element

        total = str(sum((Decimal(i.amount) for i in items), Decimal("0.00")))
        document = ET.Element("{%s}Document" % PAIN001)
        initiation = add(document, "CstmrCdtTrfInitn")
        header = add(initiation, "GrpHdr")
        add(header, "MsgId", run.msg_id)
        add(header, "CreDtTm", self.now().replace(microsecond=0).isoformat())
        add(header, "NbOfTxs", str(len(items)))
        add(header, "CtrlSum", total)
        add(add(header, "InitgPty"), "Nm", self.company["name"])
        # Everything selected is due by the run date, so one batch, executed then.
        batch = add(initiation, "PmtInf")
        add(batch, "PmtInfId", run.msg_id)
        add(batch, "PmtMtd", "TRF")
        add(batch, "NbOfTxs", str(len(items)))
        add(batch, "CtrlSum", total)
        add(add(add(batch, "PmtTpInf"), "SvcLvl"), "Cd", "SEPA")
        add(add(batch, "ReqdExctnDt"), "Dt", run.run_on.isoformat())
        add(add(batch, "Dbtr"), "Nm", self.company["name"])
        account = add(batch, "DbtrAcct")
        add(add(account, "Id"), "IBAN", self.company["iban"])
        add(account, "Ccy", "EUR")
        add(add(add(batch, "DbtrAgt"), "FinInstnId"), "BICFI", self.company["bic"])
        add(batch, "ChrgBr", "SLEV")
        for item in items:
            transfer = add(batch, "CdtTrfTxInf")
            add(add(transfer, "PmtId"), "EndToEndId", item.reference)
            add(add(transfer, "Amt"), "InstdAmt", item.amount, Ccy=item.currency)
            if item.bic:
                add(add(add(transfer, "CdtrAgt"), "FinInstnId"), "BICFI", item.bic)
            add(add(transfer, "Cdtr"), "Nm", item.name[:140])
            add(add(add(transfer, "CdtrAcct"), "Id"), "IBAN", item.iban)
            remittance = add(transfer, "RmtInf")
            if not item.netted:
                add(remittance, "Ustrd", "Invoice %s" % item.reference)
                continue
            # A netted payment names each document it settles, the credit
            # memos as credit notes, for the supplier to see what it is for
            # (#104). The statement brings back only the EndToEndId.
            for member in item.members():
                structured = add(remittance, "Strd")
                document_info = add(structured, "RfrdDocInf")
                add(add(add(document_info, "Tp"), "CdOrPrtry"), "Cd",
                    "CREN" if member.credit else "CINV")
                add(document_info, "Nb", member.reference)
                add(add(structured, "RfrdDocAmt"), "CdtNoteAmt" if member.credit
                    else "DuePyblAmt", member.invoiced or member.amount, Ccy=member.currency)
        return ET.tostring(document, encoding="unicode", xml_declaration=True)

    def nacha_file(self, run: Run, items: List[Item]) -> str:
        """The same payments as a NACHA file: one CCD batch of ACH credits.

        Written by hand here, as the `pain.001` is, because the example imports
        neither mock. The header is built from the run, so the same run is the
        same file (see `Run.msg_id`); every control total is computed.
        """
        odfi = self.company["routing"][:8]
        cents = [int(Decimal(i.amount) * 100) for i in items]
        entry_hash = sum(int(i.routing[:8]) for i in items)
        time, modifier = nacha_time_and_modifier(run.identification)
        lines = [
            "101 %s%s%s%s%s094101%-23s%-23s%8s" % (
                self.company["routing"], self.company["company_id"].rjust(10),
                run.run_on.strftime("%y%m%d"), time, modifier,
                "MOCK BANK", self.company["name"][:23], ""),
            "5220%-16s%20s%-10sCCD%-10s%6s%s   1%s%07d" % (
                self.company["name"][:16], "", self.company["company_id"][:10],
                "SUPPLIERS", "", run.run_on.strftime("%y%m%d"), odfi, 1)]
        for number, (item, amount) in enumerate(zip(items, cents), start=1):
            lines.append("622%s%-17s%010d%-15s%-22s  0%s%07d" % (
                item.routing, item.account, amount, item.reference,
                item.name[:22], odfi, number))
        lines.append("8220%06d%010d%012d%012d%-10s%19s%6s%s%07d" % (
            len(items), entry_hash % 10 ** 10, 0, sum(cents),
            self.company["company_id"][:10], "", "", odfi, 1))
        blocks = -(-(len(lines) + 1) // 10)
        lines.append("9%06d%06d%08d%010d%012d%012d%39s" % (
            1, blocks, len(items), entry_hash % 10 ** 10, 0, sum(cents), ""))
        while len(lines) % 10:
            lines.append("9" * 94)
        return "\n".join(lines) + "\n"

    # -- 3. read the pain.002, or the acknowledgement ----------------------------

    def late_refusals(self, run: Run) -> Dict:
        """What the bank has said no to after it said yes, as `refused_later`
        reads it: a `pain.002`'s rejected payments by file and `EndToEndId`, or
        in NACHA mode the entries of the return files.

        Read and left in the mailbox (`?leave`): they are about whichever run
        sent the payment, and a run that took them would take them from the
        run they are about. A return file is also where a returned payment's
        `R` code is, which `reconcile` collects.

        A mailbox that does not answer is said in `"unread"`, for the caller
        to make a problem of where it matters.
        """
        late: Dict = {"files": {}, "entries": [], "unread": ""}
        kind = NACHA_RETURN if self.nacha else "pain.002"
        status, raw = call(self.bank, "GET", "/_mock/mailbox?raw&leave&type=" + kind)
        if status != 200:
            late["unread"] = said(status, raw)
            return late
        text = raw.decode("utf-8")
        if self.nacha:
            late["entries"] = nacha_returned_entries(text)
        else:
            late["files"] = refused_transactions(text)
        return late

    def refused_later(self, item: Item, late: Dict) -> Tuple[str, str]:
        """The bank's refusal of an item's payment: its code and the words
        with it, or two empty strings.

        In a `pain.002` the payment is named exactly: the run's file by its
        `MsgId`, which the item's claim in SAP gives, and the payment by its
        `EndToEndId`. A NACHA return names no file. An entry is taken to be the
        item's when it has the item's reference and amount and went to the
        account the item is to be paid into; a return of an earlier payment of
        the same invoice to the same account would be read as this one's.
        """
        if self.nacha:
            for entry in late["entries"]:
                if (entry["reference"] == item.reference
                        and entry["amount"] == Decimal(item.amount)
                        and entry["routing"] == item.routing[:8]
                        and entry["account"] == item.account.strip()):
                    return entry["code"], "a return entry, for a payment that was never debited"
            return "", ""
        try:
            claimed = datetime.date.fromisoformat(item.run_date)
        except ValueError:
            return "", ""
        return late["files"].get((Run(claimed, item.run_id).msg_id, item.reference), ("", ""))

    def read_status(self, run: Run) -> None:
        """Match the bank's status reports to the run by MsgId, then EndToEndId.

        Read and left in the mailbox, as every message but a return file is:
        `pay_invoices`, or another run, may share it, and what one took the
        other would never hear (#89). So what was said of an earlier file is
        read again, and only an item still `sent` is moved by it.
        """
        if self.nacha:
            self.read_acknowledgement(run)
        else:
            self.read_status_reports(run)
        if run.http_status == 422 and not run.duplicate:
            self.refused_without_a_report(run)
        # A payment the bank refused moved no money, so the item is owed and
        # free for the next run. SAP cannot see a refusal, so the run takes its
        # own claim off. Everything else stays held.
        for item in run.paying():
            if item.status == "rejected":
                self.release(run, item)

    def refused_without_a_report(self, run: Run) -> None:
        """A file the bank refused whole, when nothing it sent names the run (#30).

        The bank writes its report to the file it read, and a file it could
        not read far enough has no name the run would know, so no report is
        matched and every item would stay `sent`: claimed in SAP for a payment
        that does not exist. The refusal is in the answer to the file as well,
        and that is what is read here. A refusal of the whole file books
        nothing, so its items are refused and their claims come off.

        `DUPL` is the exception, here as in a report: the bank has this run
        already, and what it said about the first file stands.
        """
        code, text = run.refused
        if code == "DUPL":
            run.duplicate = True
            return
        waiting = [i for i in run.paying() if i.status == "sent"]
        if not waiting:
            return
        if not code:
            run.problems.append(
                "the bank refused the payment file and what it said could not be "
                "read, so its %d payments are still held as sent" % len(waiting))
            return
        for item in waiting:
            item.status, item.reason = "rejected", code
        run.problems.append(
            "the bank refused the payment file with %s and sent nothing that names "
            "run %s, so none of its %d payments was made: %s"
            % (code, run.msg_id, len(waiting), text))

    def read_status_reports(self, run: Run) -> None:
        status, raw = call(self.bank, "GET", "/_mock/mailbox?raw&leave&type=pain.002")
        if status != 200:
            run.problems.append("the bank's mailbox %s, so no status report was read"
                                % said(status, raw))
            return
        by_reference = {i.reference: i for i in run.paying() if i.status == "sent"}
        for root in bank_documents(raw.decode("utf-8")):
            report = root[0]
            group = next(c for c in report if tag(c) == "OrgnlGrpInfAndSts")
            if child_text(group, "OrgnlMsgId") != run.msg_id:
                continue
            group_status = child_text(group, "GrpSts")
            group_reason = next((e.text for e in group.iter() if tag(e) == "Cd"), "") or ""
            if group_status == "RJCT" and group_reason == "DUPL":
                # The bank has this run already. What it said about the first
                # file stands; this refusal is about the copy, not the payments.
                run.duplicate = True
                continue
            transactions = [e for e in report.iter() if tag(e) == "TxInfAndSts"]
            if not transactions:
                # A status for the whole file: FF01, say, or every payment taken.
                for item in by_reference.values():
                    if group_status == "RJCT":
                        item.status, item.reason = "rejected", group_reason
                    elif group_status in ACCEPTED:
                        item.status, item.reason = "accepted", ""
            for transaction in transactions:
                item = by_reference.get(child_text(transaction, "OrgnlEndToEndId"))
                if item is None:
                    continue
                code = child_text(transaction, "TxSts")
                if code == "RJCT":
                    item.status = "rejected"
                    item.reason = next((e.text for e in transaction.iter()
                                        if tag(e) == "Cd"), "") or ""
                elif code in ACCEPTED:
                    item.status, item.reason = "accepted", ""

    def read_acknowledgement(self, run: Run) -> None:
        """NACHA mode: the bank's acknowledgement, matched by FILE, then ENTRY.

        The acknowledgement is mock-bank's plain shape, one fact to a line
        starting with what it is, so it is read with `split()`: `STATUS RJCT
        DUPL` is the bank having this run already, and an `ENTRY` line names the
        entry's identification number - the supplier's invoice number - and
        whether it was accepted or rejected with a return code.
        """
        status, raw = call(self.bank, "GET", "/_mock/mailbox?raw&leave&type=nacha.ack")
        if status != 200:
            run.problems.append("the bank's mailbox %s, so no acknowledgement was read"
                                % said(status, raw))
            return
        by_reference = {i.reference: i for i in run.paying() if i.status == "sent"}
        for ack in raw.decode("utf-8").split("ACKNOWLEDGEMENT ")[1:]:
            lines = [line.split() for line in ack.splitlines()]
            fields = {words[0]: words[1:] for words in lines if words}
            if fields.get("FILE") != [run.msg_id]:
                continue
            # `or`, not a default: a bare STATUS line is there and empty.
            state = fields.get("STATUS") or [""]
            if state[:2] == ["RJCT", "DUPL"]:
                run.duplicate = True
                continue
            for words in (w for w in lines if w and w[0] == "ENTRY"):
                item = by_reference.get(words[2])
                if item is None:
                    continue
                if words[4] == "ACCEPTED":
                    item.status, item.reason = "accepted", ""
                else:
                    item.status, item.reason = "rejected", words[5]
            if state[0] == "RJCT" and len(state) > 1 and not any(
                    w[0] == "ENTRY" for w in lines if w):
                for item in by_reference.values():
                    item.status, item.reason = "rejected", state[1]

    # -- 4. reconcile: post the statements to SAP ------------------------------

    def reconcile(self, run: Run) -> None:
        """Post every statement the bank has sent for the paying account.

        Only statements are read; a statement is the bank's record, a
        `camt.054` is news. Oldest first, because SAP chains each statement to
        the one before it.

        **Statements are left in the mailbox, and SAP is asked which it holds**
        (#74). One SAP did not post is posted by the next `reconcile`, in this
        process or another, and one it did post is not posted twice, even when
        its answer was lost. When a statement is not posted, the ones after it
        wait: a payment that came back must not reach SAP before the payment.

        A statement SAP holds already that could be about this run, because it
        is dated the run's day or later, is read for it from what SAP says it
        did, and its record has `already` true.

        In NACHA mode the statement may be a `camt.053` or a BAI2 file, which
        is what a US bank sends an ACH account (mock-bank#57), and both are read into
        the same statement. The reason an ACH payment came back is in the
        bank's NACHA return file rather than on either statement, so that is
        collected too, and a returned item is given its `R` code. That file is
        taken out of the mailbox, because an entry on it names no file: left
        there, an old return would be read as one of a later payment. The first
        mailbox that does not answer is the one problem recorded; what was
        already read is still posted.
        """
        # Before the return files are collected below, which takes them. A
        # mailbox that does not answer here will not answer for a statement.
        late = self.late_refusals(run)
        if late["unread"]:
            run.problems.append("the bank's mailbox %s, so no statement was read"
                                % late["unread"])
            return
        kinds = ((STATEMENT_KINDS + (NACHA_RETURN,)) if self.nacha
                 else STATEMENT_KINDS[:1])
        statements = []
        for kind in kinds:
            status, raw = call(self.bank, "GET", "/_mock/mailbox?raw%s&type=%s"
                               % ("" if kind == NACHA_RETURN else "&leave", kind))
            if status != 200:
                run.problems.append("the bank's mailbox %s, so no %s was read"
                                    % (said(status, raw), WHAT[kind]))
                break
            text = raw.decode("utf-8")
            if kind == NACHA_RETURN:
                run.return_reasons.update(nacha_return_reasons(text))
                continue
            try:
                found = camt_statements(text) if kind == "camt.053" else bai2_statements(text)
            except ValueError as error:
                run.problems.append("a %s from the bank could not be read: %s"
                                    % (WHAT[kind], error))
                continue
            for s in found:
                if s["account"] not in self.own_account():
                    continue
                if s["opening"] is None or s["closing"] is None:
                    run.problems.append(
                        "the %s for %s gives no opening and closing ledger balance "
                        "(010 and 015), so it was not posted" % (WHAT[kind], s["day"]))
                    continue
                if not s["currency"]:
                    # Not guessed (#2): a statement posted in the wrong currency
                    # clears a payable in another one, and nothing says so.
                    run.problems.append(
                        "the %s for %s does not say what currency the account is "
                        "in, so it was not posted" % (WHAT[kind], s["day"]))
                    continue
                statements.append(s)
        statements.sort(key=lambda s: (s["day"], int(s["number"] or 0)))
        self.post_statements(run, statements)
        self.refused_after_acceptance(run, late)
        self.follow(run)

    def post_statements(self, run: Run, statements: List[Dict]) -> None:
        """Post the ones SAP does not hold, in order, up to the first it does
        not take; and read for this run what SAP did with the ones it holds."""
        done = {statement_key(r["finsta"]) for r in run.statements if "error" not in r}
        tried = {statement_key(r["finsta"]) for r in run.statements if "error" in r}
        waiting = []
        for statement in statements:
            key = statement_key(self.finsta_of(statement))
            if key not in done:
                done.add(key)       # one statement the bank sent twice is one
                waiting.append((key, statement))
        if not waiting:
            return
        try:
            held = self.statements_in_sap()
        except (urllib.error.URLError, OSError) as error:
            self.not_posted(run, waiting[0][1], error)
            self.name_the_waiting(run, [s for _, s in waiting[1:]])
            return
        for at, (key, statement) in enumerate(waiting):
            if key in held:
                if statement["day"] >= run.run_on.isoformat() or key in tried:
                    self.read_posted(run, statement, held[key], {
                        row.get("ACCOUNTINGDOCUMENT") for other in held.values()
                        if other["DOCNUM"] >= held[key]["DOCNUM"]
                        for row in other.get("REOPENED", [])})
            elif "error" in self.post_statement(run, statement):
                self.name_the_waiting(run, [s for k, s in waiting[at + 1:] if k not in held])
                return

    def statements_in_sap(self) -> Dict[Tuple, Dict]:
        """Every bank statement SAP has posted, by `statement_key`, with what
        posting it did: SAP files both with the IDoc it arrived on, whose
        number is added as `DOCNUM` and says in what order they were posted."""
        def read(path: str) -> Dict:
            request = urllib.request.Request(self.sap.rstrip("/") + path,
                                             headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=net.TIMEOUT) as response:
                return json.loads(response.read())

        held: Dict[Tuple, Dict] = {}
        for row in read("/sap/bc/idoc?mestyp=FINSTA&limit=1000000")["results"]:
            if row["status"] != "53" or row["direction"] != "2":
                continue            # not posted, or not one SAP was sent
            idoc = read("/sap/bc/idoc/%s" % row["docnum"])
            key = statement_key(idoc["payload"])
            if key:
                # Newest first, so of two copies the first one posted is kept:
                # that is the one that cleared anything.
                held[key] = dict((idoc.get("APPLIED") or [{}])[0], DOCNUM=row["docnum"])
        return held

    def not_posted(self, run: Run, statement: Dict, error: Exception) -> Dict:
        """The record of a statement SAP did not post, and the problem it is."""
        number = statement["number"]
        if isinstance(error, urllib.error.HTTPError):
            why = "SAP refused statement %s: %d %s" % (
                number, error.code, error.read().decode("utf-8", "replace")[:200])
        elif isinstance(error, NotPosted):
            why = "SAP took statement %s and did not post it: %s" % (number, error)
        else:
            why = unanswered("SAP", "statement %s was not posted" % number, error)
        record = {"number": number, "date": statement["day"], "lines": statement["lines"],
                  "adds_up": adds_up(statement), "finsta": self.finsta_of(statement),
                  "error": why, "cleared": [], "reopened": [], "unprocessed": [],
                  "findings": []}
        self.keep(run, record)
        run.problems.append(why)
        return record

    @staticmethod
    def keep(run: Run, record: Dict) -> None:
        """One record for each statement: a new one replaces an earlier failure."""
        key = statement_key(record["finsta"])
        run.statements[:] = [r for r in run.statements
                             if "error" not in r or statement_key(r["finsta"]) != key]
        run.statements.append(record)

    @staticmethod
    def name_the_waiting(run: Run, waiting: List[Dict]) -> None:
        """Say which statements wait behind one SAP did not post."""
        if waiting:
            run.problems.append(
                "so %s not posted either, and the next reconcile posts them in order"
                % (", ".join("statement %s for %s" % (s["number"], s["day"]) for s in waiting)
                   + (" was" if len(waiting) == 1 else " were")))

    def read_posted(self, run: Run, statement: Dict, applied: Dict, reopened: set) -> Dict:
        """What SAP did with a statement it was already sent, read for this run.

        By another run, or by this one when the answer was lost. A document
        SAP has reopened since (`reopened`) keeps its register entry: the entry
        may be a later payment's, and this statement is about the earlier one.
        """
        lines = statement["lines"]

        def ours(row: Dict) -> bool:
            # The line names the file it paid, and an invoice paid, returned
            # and paid again has one line for each.
            try:
                sent_as = lines[int(row.get("LINE")) - 1].get("msg_id") or ""
            except (TypeError, ValueError, IndexError):
                return True
            return sent_as in ("", NOT_PROVIDED, run.msg_id)

        return self.settle(run, statement, applied, already=True, ours=ours,
                           keep_held=reopened)

    def refused_after_acceptance(self, run: Run, late: Dict) -> None:
        """An item still accepted after every statement is posted, that the
        bank has since refused: `rejected` with the bank's code, and its claim
        off, as for a refusal on acceptance, and a problem saying when. After
        the statements, so that a payment that did settle and came back later
        is the statement's to say, as `returned`."""
        for item in run.paying():
            if item.status != "accepted":
                continue
            code, words = self.refused_later(item, late)
            if not code:
                continue
            item.status, item.reason = "rejected", code
            run.problems.append("the bank refused %s when it was to settle, after it had "
                                "accepted it: %s: %s" % (item.reference, code, words))
            self.release(run, item)

    def own_account(self) -> set:
        """What a statement may name the paying account by: its IBAN, or in a
        BAI2 file its domestic account number."""
        return {self.company["iban"], self.company.get("company_id", "")} - {""}

    def finsta_of(self, statement: Dict) -> str:
        return self.finsta(statement["number"], statement["day"], statement["opening"],
                           statement["closing"], statement["lines"], statement["currency"])

    def post_statement(self, run: Run, statement: Dict) -> Dict:
        try:
            self.quote_sets(run, statement)
            applied = self.session.post_idoc(self.finsta_of(statement))
        except (urllib.error.URLError, OSError, NotPosted) as error:
            # Recorded against the statement rather than raised: the ones
            # already posted stay posted, and this one is posted next time.
            return self.not_posted(run, statement, error)
        return self.settle(run, statement, applied)

    def quote_sets(self, run: Run, statement: Dict) -> None:
        """Every document a netted payment settles, on its statement line (#104).

        The bank brings a payment back with the one reference it was sent
        under, the carrier's, and SAP clears a netted payment only when the
        line names each document. What the payment settled is in SAP: every
        document of it carries the claim of the run that sent it, whose
        identification and date the line's `MsgId` gives (`Run.msg_id`). So
        the open items one run claimed for one supplier in the statement's
        currency, with a credit memo among them and the carrier's reference,
        are the set. They are quoted only when they net to exactly the line:
        a set that cannot be proved is not quoted, and the line goes to SAP
        under its one reference, which clears nothing, with a problem saying
        why. A process that did not send the payment reconciles it the same.

        **A netted payment that comes back** is quoted the same way, for SAP
        to reopen what it settled. Those documents are cleared, and their
        claims gone with it, so the set is what SAP's clearing of the
        carrier's document cleared, when it has a credit memo among it and
        comes to the line.

        Raises what SAP raises, so that the statement waits rather than
        going to SAP unable to clear what it pays.
        """
        if self.nacha:
            return
        for line in statement["lines"]:
            if line["side"] == "CRDT" and line.get("returned") and not line.get("references"):
                self.quote_returned_set(line, statement["currency"])
        lines = [line for line in statement["lines"]
                 if line["side"] == "DBIT" and not line.get("returned")
                 and SENT_AS.match(line.get("msg_id") or "")]
        if not lines:
            return
        sets: Dict[Tuple[str, str, str, str], List[Dict]] = {}
        for row in odata(self.sap, ITEMS, **{"$filter": (
                "AccountingDocumentItemType eq 'K' and ClearingAccountingDocument eq ''")}):
            if not row.get("PaymentRunID"):
                continue
            claimed_on = sap_date(row.get("PaymentRunDate"))
            sets.setdefault((row["PaymentRunID"], claimed_on.isoformat() if claimed_on else "",
                             row["Supplier"], row["TransactionCurrency"]), []).append(row)
        sets = {key: rows for key, rows in sets.items()
                if key[3] == statement["currency"] and any(credit_memo(r) for r in rows)}
        references: Dict[str, str] = {}
        for line in lines:
            day, identification = SENT_AS.match(line["msg_id"]).groups()
            day = "%s-%s-%s" % (day[:4], day[4:6], day[6:])
            for key, rows in sets.items():
                if key[:2] != (identification, day):
                    continue
                for row in rows:
                    if row["AccountingDocument"] not in references:
                        references[row["AccountingDocument"]] = self.reference_of(row)
                quoted = [references[r["AccountingDocument"]] for r in rows]
                if line["end_to_end_id"] not in quoted:
                    continue
                net = sum((-amount_of(r) if credit_memo(r) else amount_of(r)
                           for r in rows), Decimal("0.00"))
                if net != Decimal(line["amount"]) or "" in quoted:
                    run.problems.append(
                        "statement %s pays %s %s under %s, but the documents payment run "
                        "%s of %s claimed for supplier %s (%s) come to %s, so only %s was "
                        "quoted and SAP clears none of them" % (
                            statement["number"], line["amount"], statement["currency"],
                            line["end_to_end_id"], identification, day, key[2],
                            ", ".join(q or "no reference" for q in quoted), net,
                            line["end_to_end_id"]))
                    break
                line["references"] = [line["end_to_end_id"]] + sorted(
                    q for q in quoted if q != line["end_to_end_id"])
                break

    def quote_returned_set(self, line: Dict, currency: str) -> None:
        reference = line["end_to_end_id"]
        invoices = odata(self.sap, INVOICES, **{
            "$filter": "SupplierInvoiceIDByInvcgParty eq '%s'" % reference.replace("'", "''"),
            "$select": "AccountingDocument,FiscalYear,CompanyCode"})
        for invoice in invoices:
            for row in odata(self.sap, ITEMS, **{"$filter": (
                    "AccountingDocumentItemType eq 'K' and AccountingDocument eq '%s' and "
                    "FiscalYear eq '%s' and CompanyCode eq '%s'"
                    % (invoice["AccountingDocument"], invoice["FiscalYear"],
                       invoice["CompanyCode"]))}):
                clearing = row.get("ClearingAccountingDocument") or ""
                if not clearing or row["TransactionCurrency"] != currency:
                    continue
                # The payment document's own supplier lines are cleared by
                # it as well: what it settled is everything else.
                cleared = [r for r in odata(self.sap, ITEMS, **{"$filter": (
                    "AccountingDocumentItemType eq 'K' and ClearingAccountingDocument eq '%s'"
                    % clearing)}) if r["AccountingDocument"] != clearing]
                if not any(credit_memo(r) for r in cleared):
                    continue
                net = sum((-amount_of(r) if credit_memo(r) else amount_of(r)
                           for r in cleared), Decimal("0.00"))
                quoted = [self.reference_of(r) for r in cleared]
                if net == Decimal(line["amount"]) and "" not in quoted:
                    line["references"] = [reference] + sorted(
                        q for q in quoted if q != reference)
                    return

    def reference_of(self, row: Dict) -> str:
        """The supplier's own number for an open item's document."""
        invoices = odata(self.sap, INVOICES, **{"$filter": (
            "AccountingDocument eq '%s' and FiscalYear eq '%s' and CompanyCode eq '%s'"
            % (row["AccountingDocument"], row["FiscalYear"], row["CompanyCode"])),
            "$select": "SupplierInvoiceIDByInvcgParty"})
        return invoices[0].get("SupplierInvoiceIDByInvcgParty", "") if invoices else ""

    def settle(self, run: Run, statement: Dict, applied: Dict, already: bool = False,
               ours: Callable[[Dict], bool] = lambda row: True,
               keep_held: Iterable[str] = ()) -> Dict:
        """Record what SAP did with a statement, and move the run's items by it."""
        number, day = statement["number"], statement["day"]
        lines = statement["lines"]
        record = {"number": number, "date": day, "lines": lines,
                  "adds_up": adds_up(statement), "finsta": self.finsta_of(statement),
                  "already": already,
                  "cleared": applied.get("CLEARED", []),
                  "reopened": applied.get("REOPENED", []),
                  "unprocessed": applied.get("UNPROCESSED", []),
                  "findings": applied.get("FINDINGS", [])}
        self.keep(run, record)

        # Keyed on the accounting document, not the invoice number (mock-bank#171, mock-bank#164
        # item 5). An invoice number is a supplier's own sequence, so two
        # suppliers can both bill `INV-1`: keyed on the reference, SAP's row for
        # one supplier's document would be attributed to the other supplier's
        # item. The accounting document is SAP's own identifier and is unique, and
        # SAP returns it on every CLEARED and REOPENED row. mock-sap#87 is the
        # other half - it makes SAP pick the right item; this makes the run agree
        # with whichever item SAP picked.
        # A netted payment's documents are each cleared, and each reopened,
        # by SAP's own row for it (#104).
        self.follow(run)
        by_document = {m.document.rsplit("/", 1)[-1]: m
                       for i in run.paying() for m in i.members()}

        def attributed(line, what):
            """SAP's row matched to the item it is about, or a problem said out loud."""
            document = line.get("ACCOUNTINGDOCUMENT")
            if not document:
                run.problems.append(
                    "SAP's %s row for statement %s names no accounting document, "
                    "so it could not be matched to an item: %r" % (what, number, line))
                return None
            return by_document.get(document)

        for line in record["cleared"]:
            # SAP's own list now says the item is paid, and SAP has taken the
            # run's claim off it. A register's entry has done its work too -
            # whichever run sent it, which is why this goes by SAP's document
            # number and not by this run's items.
            if (self.register and line.get("ACCOUNTINGDOCUMENT")
                    and line["ACCOUNTINGDOCUMENT"] not in keep_held):
                self.register.release(line["ACCOUNTINGDOCUMENT"])
            item = attributed(line, "cleared")
            if item is not None and item.status == "accepted" and ours(line):
                item.status, item.reason = "cleared", line["CLEARINGDOCUMENT"]
        # A return is a credit on a later statement under the original
        # EndToEndId; SAP has reversed the clearing and the invoice is owed
        # again. The reason code is the bank's, from the entry's RtrInf.
        why = {e["end_to_end_id"]: e["returned_for"] for e in lines if e["side"] == "CRDT"}
        why.update(run.return_reasons)
        for line in record["reopened"]:
            item = attributed(line, "reopened")
            if item is not None and item.status == "cleared":
                item.status = "returned"
                item.reason = "%s, returned on %s; SAP reversed the clearing in %s" % (
                    why.get(item.reference) or "no reason given", day,
                    line["REVERSALDOCUMENT"])
        self.name_the_unplaced(run, record, lines)
        if not record["adds_up"]:
            self.name_the_shortfall(run, number, day, statement["opening"]
                                    + moved_by(lines) - statement["closing"])
        return record

    def name_the_unplaced(self, run: Run, record: Dict, lines: List[Dict]):
        """A debit SAP did nothing with, said as a problem of the run (#46).

        The money left and no payable was cleared, so if it was a payment of
        this run its item stays open and claimed, and no later run pays it:
        somebody has to look. SAP's reason is passed on as it was given. Where
        the run has accepted payments of exactly that amount they are named as
        what the line may be, and none is picked, because SAP did not pick.

        Not a credit: money arriving that SAP does nothing with is expected,
        and stays on the statement's record.
        """
        for row in record["unprocessed"]:
            try:
                position = int(row.get("LINE"))
            except (TypeError, ValueError):
                continue
            if not 1 <= position <= len(lines):
                continue    # the totals line, or a row that names none of ours
            line = lines[position - 1]
            if line["side"] != "DBIT":
                continue
            amount = Decimal(str(line["amount"]))
            same = [i.reference for i in run.paying()
                    if i.status == "accepted" and Decimal(i.amount) == amount]
            run.problems.append(
                "statement %s for %s, line %d: a debit of %s quoting %s cleared "
                "nothing in SAP (%s)%s" % (
                    record["number"], record["date"], position, amount,
                    line["end_to_end_id"] or "no reference",
                    row.get("REASON") or "no reason given",
                    "; this run's accepted payment%s of that amount: %s"
                    % ("" if len(same) == 1 else "s", ", ".join(same)) if same else ""))

    def name_the_shortfall(self, run: Run, number: str, day: str, short: Decimal):
        """The accepted payment for exactly the amount a statement is short.

        A missing debit makes the closing balance lower than the entries say,
        by that debit. With one accepted payment of that amount, it is the one
        left out. With several, the statement cannot say which, and each is
        named as a candidate rather than one picked.
        """
        short = short.quantize(Decimal("0.01"))
        candidates = [i for i in run.paying()
                      if i.status == "accepted" and Decimal(i.amount) == short]
        for item in candidates:
            item.status = "unreconciled"
            if len(candidates) == 1:
                item.reason = ("statement %s for %s is %s short, which is this "
                               "payment; the item stays open" % (number, day, short))
            else:
                item.reason = ("statement %s for %s is %s short, which is the amount "
                               "of %s; one of them is missing and the statement "
                               "cannot say which" % (number, day, short, ", ".join(
                                   c.reference for c in candidates)))

    def finsta(self, number: str, day: str, opening: Decimal, closing: Decimal,
               lines: List[Dict[str, str]], currency: str) -> str:
        """A camt.053 as a FINSTA01, the way mock-sap reads one.

        A line's direction is its amount's sign, written SAP's way with the
        minus after the number: SAP declares no field for it, so this is the
        convention agreed with mock-sap on mock-bank#16. The reference is in
        the structured `E1EDP02`, which is matched exactly, rather than only in
        the note to payee.

        **A credit says which kind it is** (#18). Money in has two readings
        that are opposites - a payment of ours coming back, which reopens the
        invoice it paid, and money arriving, which reverses nothing - and the
        sign cannot tell them apart. Each credit line carries `LINACTION`:
        `RET` for a return, `RCV` for a receipt. mock-sap reads it from 0.19.0
        (mock-sap#89), where a credit that declares neither reverses nothing.

        **Money arriving carries its reference too** (#18), and it is the
        declaration that keeps SAP from reopening the invoice it quotes. So
        this needs mock-sap 0.19.0 or later: up to 0.18.0 the field is ignored
        and any credit quoting a cleared invoice reopens it, which is why the
        reference was left off these lines until 0.19.0 was out (#2). From
        mock-sap 0.21.0 a receipt clears the receivable it quotes
        (mock-sap#65), and one it cannot place is answered under `UNPROCESSED`
        with the reason. What a receipt quotes is the payer's to say, and
        `quoted_by` is where it is read from (#42).

        The currency is the statement's own, on every amount and on the
        account. It was `EUR` whatever the account held, and a dollar statement
        cleared euro payables with nothing to show for it (#2, mock-sap#88).
        """
        def sap(amount: Decimal) -> str:
            return "%.2f-" % -amount if amount < 0 else "%.2f" % amount

        def amounts(*pairs) -> str:
            return "".join(
                "<E1IDPU5 SEGMENT=\"1\"><MOAQUAL>%s</MOAQUAL><MOABETR>%s</MOABETR>"
                "<CUXWAERZ>%s</CUXWAERZ></E1IDPU5>" % (q, sap(a), escape(currency))
                for q, a in pairs)

        body = []
        for position, line in enumerate(lines, 1):
            quoted, note = quoted_by(line)
            # A netted payment names each document, in its own E1EDP02 (#104).
            reference = "".join(
                "<E1EDP02 SEGMENT=\"1\"><QUALF>009</QUALF><BELNR>%s</BELNR></E1EDP02>"
                % escape(each) for each in (line.get("references") or [quoted]))
            if note:
                # The note to payee, in lines of 70 as a bank wraps it. SAP
                # searches it only on a line that states no reference.
                reference += "<E1IDT01 SEGMENT=\"1\">%s</E1IDT01>" % "".join(
                    "<TXT%02d>%s</TXT%02d>" % (n, escape(note[at:at + 70]), n)
                    for n, at in enumerate(range(0, min(len(note), 14 * 70), 70), 1))
            # Not on a debit. From mock-sap 0.21.0 SAP reads it there too
            # (mock-sap#181): a debit carrying `RET` is money this company
            # received going back, and clears no payable. A payment of ours
            # must carry no action.
            action = "" if line["side"] != "CRDT" else (
                "<LINACTION>%s</LINACTION>" % (RETURNED if line["returned"] else RECEIVED))
            body.append(
                "<E1IDPF1 SEGMENT=\"1\"><LINLINEIT>%06d</LINLINEIT>%s%s%s</E1IDPF1>"
                % (position, action, reference,
                   amounts(("001", signed(line["amount"], line["side"])))))
        debits = sum((Decimal(e["amount"]) for e in lines if e["side"] == "DBIT"), Decimal(0))
        credits = sum((Decimal(e["amount"]) for e in lines if e["side"] == "CRDT"), Decimal(0))
        body.append("<E1IDPF1 SEGMENT=\"1\"><LINLINEIT>%06d</LINLINEIT>%s</E1IDPF1>" % (
            len(lines) + 1, amounts(("019", opening), ("021", closing),
                                    ("023", debits), ("024", credits))))
        iban = self.company["iban"]
        return ("<?xml version=\"1.0\" encoding=\"utf-8\"?><FINSTA01><IDOC BEGIN=\"1\">"
                "<EDI_DC40 SEGMENT=\"1\"><IDOCTYP>FINSTA01</IDOCTYP><MESTYP>FINSTA</MESTYP>"
                "</EDI_DC40><E1IDKU1 SEGMENT=\"1\"><BGMREF>%s</BGMREF>"
                "<E1EDK03 SEGMENT=\"1\"><IDDAT>026</IDDAT><DATUM>%s</DATUM></E1EDK03>"
                "<E1IDB02 SEGMENT=\"1\"><FIIBKENN>%s</FIIBKENN><FIIKONTO>%s</FIIKONTO>"
                "<FIIBLAND>%s</FIIBLAND><FIIKWAER>%s</FIIKWAER></E1IDB02>%s"
                "</E1IDKU1></IDOC></FINSTA01>"
                % (escape(number), day.replace("-", ""), escape(self.company["bic"]),
                   escape(iban), iban[:2], escape(currency), "".join(body)))


def moved_by(lines: List[Dict]) -> Decimal:
    return sum((signed(e["amount"], e["side"]) for e in lines), Decimal("0"))


def adds_up(statement: Dict) -> bool:
    return statement["opening"] + moved_by(statement["lines"]) == statement["closing"]


def statement_key(finsta: str) -> Tuple:
    """What tells one posted statement from another: its account, number and
    day, and its opening and closing balance, read off the `FINSTA01`.

    The balances as well, because a bank may begin its numbers again. An empty
    tuple for an IDoc that is not XML, which nothing here sent.
    """
    try:
        root = ET.fromstring(finsta)
    except ET.ParseError:
        return ()

    def text(name: str) -> str:
        return (root.findtext(".//" + name) or "").strip()

    sums = {(e.findtext("MOAQUAL") or "").strip(): (e.findtext("MOABETR") or "").strip()
            for e in root.iter("E1IDPU5")}
    return (text("FIIKONTO"), text("BGMREF"), text("DATUM"),
            sums.get("019", ""), sums.get("021", ""))


def camt_statements(text: str) -> List[Dict]:
    """Every `Stmt` in a run of `camt.053` documents, as a plain statement."""
    return [{"account": child_text(s, "Acct", "Id", "IBAN"),
             "currency": child_text(s, "Acct", "Ccy"),
             "number": child_text(s, "ElctrncSeqNb"),
             "day": child_text(s, "FrToDt", "FrDtTm")[:10],
             "opening": balance(s, "OPBD"), "closing": balance(s, "CLBD"),
             "lines": entries(s)}
            for d in bank_documents(text) if tag(d[0]) == "BkToCstmrStmt"
            for s in d[0] if tag(s) == "Stmt"]


# The records a BAI2 file is made of. A line starts one only when it begins
# with one of these and a comma, and a `/` inside a line ends one only when one
# of these and a comma follow it: a slash inside a reference (`AB/GS/RP0001`) or
# an address (`Unit 4/88 Harbour St`) is text, and a line that starts with
# neither is the record above wrapped onto a second line. The same rule as
# `mockbank.bai2` since mock-bank#128, written again here because this example imports
# neither mock, and the rule moov-io/bai2's scanner states too.
BAI2_CODES = ("01", "02", "03", "16", "49", "88", "98", "99")
BAI2_STARTS = re.compile(r"^(?:%s)," % "|".join(BAI2_CODES))
BAI2_NEXT = re.compile(r"/[ \t]*(?=(?:%s),)" % "|".join(BAI2_CODES))


def _bai2_continues(lines: List[str], index: int) -> bool:
    """Whether the line after `lines[index]` continues its record: the next line
    that is not blank, and only if it does not start with a record code."""
    for later in lines[index + 1:]:
        if not later.rstrip():
            continue
        return not BAI2_STARTS.match(later.lstrip())
    return False


def _bai2_ended(piece: str) -> str:
    """A record's text with its terminator off, where one really ends (mock-bank#150)."""
    return piece[:-1] if piece.endswith("/") else piece


def bai2_records(text: str) -> List[List[str]]:
    """The records of a BAI2 file as lists of fields, continuations folded in.

    A record may end at `/`, at the end of its line, or share a line with the
    next; an `88` continues the field stream of the record before it.
    """
    raw: List[str] = []
    lines = text.splitlines()
    for index, raw_line in enumerate(lines):
        trimmed = raw_line.rstrip()
        if not trimmed:
            continue
        # Trailing whitespace survives only when the next line continues this
        # record, because the join inserts nothing and a wrapped field's padding
        # is its content (mock-bank#142). Everywhere else it is padding around a record
        # and comes off, as it did before. moov trims in exactly the same place.
        # A `/` at the end of such a line is content for the same reason (mock-bank#150):
        # a `/` ends a record only when a record code follows it, on this line or
        # the next non-blank one, or when nothing follows. `AB/` + `GS/RP0001`
        # read as `ABGS/RP0001` before this, so a reference lost a character and
        # the invoice behind it stopped matching. A line the next one continues
        # therefore contributes its raw text, terminator and padding alike.
        wrapped = _bai2_continues(lines, index)
        line = raw_line if wrapped else trimmed
        if not BAI2_STARTS.match(line.lstrip()):
            if not raw:
                raise ValueError("a BAI2 file starts with a record code, not %r"
                                 % line.strip()[:40])
            # Joined with nothing (mock-bank#142): a wrapped line continues the one
            # above and the break is not part of any field. moov-io/bai2's own
            # scanner does the same, and `mockbank.bai2._records` is held to this
            # by `tests/test_payment_run_readers.py` - change one and that test
            # fails, which is the point of it.
            raw[-1] += line if wrapped else _bai2_ended(line)
            continue
        # Only the line's last piece can be carried into the next line: anything
        # before it is followed by a record code here, so its `/` ends a record.
        pieces = [p for p in BAI2_NEXT.split(line.lstrip()) if p.strip()]
        raw += [p if (wrapped and position == len(pieces)) else _bai2_ended(p)
                for position, p in enumerate(pieces, start=1)]
    records: List[List[str]] = []
    for record in raw:
        fields = record.split(",")
        if fields[0] == "88" and records:
            records[-1] += fields[1:]
        else:
            records.append(fields)
    return records


def funds_width(fields: List[str]) -> int:
    """How many fields a funds type takes, starting with the type itself.

    Blank, `Z`, `0`, `1` and `2` stand alone; `V` adds a date and a time, `S`
    three amounts, and `D` a count and that many (days, amount) pairs.
    """
    kind = fields[0] if fields else ""
    if kind in ("", "Z", "0", "1", "2"):
        return 1
    if kind == "V":
        return 3
    if kind == "S":
        return 4
    if kind == "D":
        return 2 + 2 * int(fields[1] or "0")
    raise ValueError("funds type %r is not one BAI2 defines" % kind)


# Individual ACH Return Item, on the credit side: a payment this account sent,
# coming back. It is the code mock-bank writes for one, and by its account of
# the specification's table the only individual-item return code among the
# credits (`168` is a settlement total). A bank that reports returns under
# another code would have them read as money arriving, and left alone.
BAI2_RETURNED = "257"


def bai2_statements(text: str) -> List[Dict]:
    """Every account in a run of BAI2 files, as the same plain statement.

    Read by hand, as the `camt.053` is, because the example imports neither
    mock. The `01` gives the file number, the `02` the as-of date, the `03` the
    account and its `010` opening and `015` closing ledger balances, and each
    `16` a movement: amounts are in cents, and the direction is the type code's
    range, 100 to 399 a credit and 400 to 699 a debit, so no particular code
    need be known for that. One code is known, because nothing else on a BAI2
    line says it: `257`, Individual ACH Return Item, is a payment coming back,
    and any other credit is money arriving. The account's currency is the
    `03`'s, or the group's from the `02` when the `03` leaves it out, or `USD`
    when both do, which is the default the BAI2 specification gives; that last
    step is from memory of the specification, not from a copy of it.
    The `EndToEndId` is the bank reference number and the file's
    `MsgId` the customer reference, found after however many fields the funds
    type takes; the text after them runs to the end of the record, commas and
    all, and is not needed here. An account the bank reports
    without both ledger balances - an intraday position, say - comes back with
    `opening` and `closing` of None rather than stopping the file: it is not a
    statement, but the accounts beside it may be.
    """
    out: List[Dict] = []
    number = day = group_currency = ""
    current: Optional[Dict] = None
    for fields in bai2_records(text):
        code = fields[0]
        if code == "01":
            number = fields[5]
        elif code == "02":
            day = "20%s-%s-%s" % (fields[4][:2], fields[4][2:4], fields[4][4:6])
            group_currency = fields[6] if len(fields) > 6 else ""
        elif code == "03":
            balances, at = {}, 3
            while at + 2 < len(fields):
                if fields[at]:
                    balances[fields[at]] = cents(fields[at + 1])
                at += 3 + funds_width(fields[at + 3:])
            current = {"account": fields[1], "number": number, "day": day,
                       "currency": fields[2] or group_currency or "USD",
                       "opening": balances.get("010"), "closing": balances.get("015"),
                       "lines": []}
        elif code == "16" and current is not None:
            kind = int(fields[1])
            if not (100 <= kind <= 699):
                raise ValueError("type code %s is neither a credit nor a debit" % fields[1])
            after = 3 + funds_width(fields[3:])
            refs = fields[after:after + 2] + ["", ""]
            arrived = kind < 400 and fields[1] != BAI2_RETURNED
            current["lines"].append({
                "amount": str(cents(fields[2])),
                "side": "CRDT" if kind < 400 else "DBIT",
                "booked_on": day, "end_to_end_id": refs[0], "msg_id": refs[1],
                "returned_for": "", "returned": fields[1] == BAI2_RETURNED,
                # On money arriving the customer reference is the payer's
                # structured reference (mock-bank's reading of a `16`); on a
                # payment of ours it is our own MsgId. The text is the payer's
                # name and not a note to payee, so none is read.
                "reference": refs[1] if arrived else "", "note": ""})
        elif code == "49" and current is not None:
            out.append(current)
            current = None
    return out


def cents(text: str) -> Decimal:
    """A BAI2 amount, which is in cents with no point: `-1250` is -12.50."""
    return Decimal(int(text or "0")).scaleb(-2)


def nacha_return_reasons(text: str) -> Dict[str, str]:
    """Each returned entry's `R` code, by its identification number.

    Read by hand from the bank's NACHA return files: an entry detail (`6`)
    names the original entry by its individual identification number,
    columns 40 to 54, and the addenda after it (`7`, type `99`) gives the
    return reason code in columns 4 to 6.
    """
    reasons, last = {}, ""
    for line in text.splitlines():
        if line.startswith("6"):
            last = line[39:54].strip()
        elif line.startswith("799") and last:
            reasons[last] = line[3:6]
            last = ""
    return reasons


def refused_transactions(text: str) -> Dict[Tuple[str, str], Tuple[str, str]]:
    """Every payment a run of `pain.002`s rejects, by the file it was in and
    its `EndToEndId`: its reason code and the words with it.

    The reports stay in the mailbox, so the bank's last word on a payment is
    the one that counts. A file refused as `DUPL` is a copy, and says nothing
    about the payments in the first one."""
    refused: Dict[Tuple[str, str], Tuple[str, str]] = {}
    for root in bank_documents(text):
        report = root[0]
        group = next((c for c in report if tag(c) == "OrgnlGrpInfAndSts"), None)
        if group is None:
            continue
        msg_id = child_text(group, "OrgnlMsgId")
        if child_text(group, "GrpSts") == "RJCT" and any(
                tag(e) == "Cd" and e.text == "DUPL" for e in group.iter()):
            continue
        for transaction in (e for e in report.iter() if tag(e) == "TxInfAndSts"):
            key = (msg_id, child_text(transaction, "OrgnlEndToEndId"))
            if child_text(transaction, "TxSts") == "RJCT":
                refused[key] = (
                    child_text(transaction, "StsRsnInf", "Rsn", "Cd"),
                    child_text(transaction, "StsRsnInf", "AddtlInf"))
            elif child_text(transaction, "TxSts") in ACCEPTED:
                refused.pop(key, None)
    return refused


def nacha_returned_entries(text: str) -> List[Dict]:
    """Every entry of the bank's NACHA return files: the original entry's
    identification number (the invoice number), amount, receiving bank and
    account, and the return reason.

    Read by hand, as `nacha_return_reasons` is: the entry detail (`6`) has the
    account in columns 13 to 29, the amount in cents in 30 to 39 and the
    identification number in 40 to 54; the addenda after it (`799`) has the
    reason in 4 to 6 and the original receiving bank's eight digits in 28 to
    35.
    """
    found, entry = [], None
    for line in text.splitlines():
        if line.startswith("6"):
            entry = {"account": line[12:29].strip(), "amount": cents(line[29:39]),
                     "reference": line[39:54].strip()}
        elif line.startswith("799") and entry:
            entry.update(code=line[3:6], routing=line[27:35])
            found.append(entry)
            entry = None
    return found


def nacha_time_and_modifier(identification: str) -> Tuple[str, str]:
    """The file creation time and file ID modifier for a run, from its identification.

    NACHA tells two files of one day from one origin apart by these two, so two
    runs need two pairs and the same run always the same pair: derived from the
    identification, not the clock, which a re-run would move on. Numbering
    every identification of one to three letters and digits in order gives
    47,988 of them, fewer than the 1,440 minutes of a day times the 36
    modifiers, so each has its own pair; `PaymentRun.nacha_refusal` refuses
    the rest.
    """
    number = (sum(36 ** length for length in range(1, len(identification)))
              + int(identification, 36))
    minutes, modifier = divmod(number, 36)
    return "%02d%02d" % divmod(minutes, 60), ALPHABET[modifier]


def refusal_said(body: bytes) -> Tuple[str, str]:
    """The reason code and words in the bank's answer to a file it refused
    whole, or two empty strings if the answer does not say."""
    try:
        answer = json.loads(body.decode("utf-8"))
    except ValueError:
        return "", ""
    if not isinstance(answer, dict) or answer.get("status") != "RJCT":
        return "", ""
    code, text = answer.get("reason"), answer.get("reason_text")
    if not isinstance(code, str) or not code:
        return "", ""
    return code, text if isinstance(text, str) else ""


def said(status: int, body: bytes) -> str:
    """How the bank answered, in words: not at all, or with which status."""
    text = body.decode("utf-8", "replace")[:200]
    if status == NO_ANSWER:
        return "did not answer (%s)" % text
    return "answered %d: %s" % (status, text)


def unanswered(side: str, consequence: str, error) -> str:
    """A host that did not answer at all, named, and what that left undone."""
    return "%s did not answer, so %s: %s" % (side, consequence,
                                              getattr(error, "reason", error))


# What ISO 20022 has a payer write in `EndToEndId` when it has none to give.
NOT_PROVIDED = "NOTPROVIDED"


def quoted_by(line: Dict) -> Tuple[str, str]:
    """What a statement line says it pays: (the reference, the note to payee).

    A payment of ours, going out or coming back, is known by the `EndToEndId`
    this package wrote on it, and has no note worth reading.

    **Money arriving is the payer's to describe**, and the payer says what it
    pays in the remittance information: a structured reference, or prose. The
    `EndToEndId` is the payer's own number for its own payment. So a receipt
    is known by its structured reference where it has one; by its note alone
    where it has a note and no structured reference, so that SAP searches the
    note; and by its `EndToEndId` only where the payer wrote no remittance
    information at all, which is where some payers put the invoice number.
    """
    if line["side"] != "CRDT" or line.get("returned"):
        return line["end_to_end_id"], ""
    reference, note = line.get("reference") or "", line.get("note") or ""
    if reference or note:
        return reference, note
    given = line["end_to_end_id"]
    return ("" if given == NOT_PROVIDED else given), ""


def signed(amount: str, side: str) -> Decimal:
    """An ISO 20022 amount with its `CdtDbtInd`: money out is negative."""
    value = Decimal(amount or "0")
    return -value if side == "DBIT" else value


def balance(statement, code: str) -> Decimal:
    """`OPBD` or `CLBD`, signed: an overdrawn balance is DBIT, not a credit."""
    for element in statement:
        if tag(element) == "Bal" and child_text(element, "Tp", "CdOrPrtry", "Cd") == code:
            return signed(child_text(element, "Amt"), child_text(element, "CdtDbtInd"))
    return Decimal("0")


class Unknown(str):
    """What went wrong writing a claim, when whether SAP did it is not known."""


class NotPosted(Exception):
    """An IDoc SAP took and did not post."""


class SapSession:
    """Writes to SAP: an X-CSRF-Token fetched once, and the session it belongs to."""

    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.token = ""

    def write(self, method: str, path: str, body: str, content_type: str,
              accept: str = "application/json") -> bytes:
        for last in (False, True):
            if not self.token:
                fetch = urllib.request.Request(
                    self.base + ODATA + "/API_BUSINESS_PARTNER_SRV/",
                    headers={"X-CSRF-Token": "Fetch"})
                with self.opener.open(fetch, timeout=net.TIMEOUT) as response:
                    self.token = response.headers.get("X-CSRF-Token", "")
            request = urllib.request.Request(
                self.base + path, method=method, data=body.encode("utf-8"),
                headers={"Content-Type": content_type, "Accept": accept,
                         "X-CSRF-Token": self.token})
            try:
                with self.opener.open(request, timeout=net.TIMEOUT) as response:
                    return response.read()
            except urllib.error.HTTPError as error:
                if last or not net.token_expired(error):
                    raise
                # The token expired: SAP did nothing. A new one, and once more (#80).
                error.close()
                self.token = ""

    def post_idoc(self, xml: str) -> Dict:
        """Post an inbound IDoc; what posting it applied, as SAP says.

        A 201 is SAP having the IDoc, and only status 53 is SAP having posted
        it. Any other is `NotPosted`, with SAP's words.
        """
        receipt = json.loads(self.write("POST", "/sap/bc/idoc/idoc_xml", xml,
                                        "application/xml"))
        if receipt.get("STATUS") != "53":
            raise NotPosted("IDoc %s is in status %s: %s" % (
                receipt.get("DOCNUM"), receipt.get("STATUS"), receipt.get("STATUS_TEXT", "")))
        applied = receipt.get("APPLIED") or [{}]
        return applied[0]
