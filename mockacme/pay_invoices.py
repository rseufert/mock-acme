#!/usr/bin/env python3
"""Pay the supplier's invoices, and believe only the statement.

The step after `invoice_check`. A supplier sends an EDIFACT `INVOIC`; this pays
it on its due date with an ISO 20022 `pain.001` and then works out, from what
the bank sends back, which invoices are actually paid.

    mock-edi  ──INVOIC──▶  pay_invoices  ──pain.001──▶  mock-bank
                                         ◀──pain.002──  accepted, or why not
                                         ◀──camt.054──  debited on the settlement date
                                         ◀──camt.053──  the statement: this is "paid"

Things it gets right that are easy to get wrong:

- **Accepted is not paid.** A `pain.002` that accepts a payment says the bank
  will try. The invoice is *scheduled* until a `camt.053` shows the debit, and
  a `camt.054` saying the money left is still not the statement.
- **A retried run cannot pay twice.** Each invoice goes in a file of its own,
  and the `MsgId` is derived from the invoice and nothing else: not the day,
  and not what else is being paid. So a run that crashed after sending and is
  run again, tomorrow or with more to pay, sends a `MsgId` the bank has
  already seen. The bank refuses it with `DUPL`, and the refusal must not undo
  the original's acceptance.
- **Sent is not received.** A bank that does not answer may or may not have
  the file. The invoice is *unanswered*, and the next run sends it again,
  which is safe for the same reason.
- **Nothing is taken out of a mailbox.** Both are read and left as they are,
  because taking a message says it has been dealt with, and it has not until
  the ledger is saved. A run that stops before then reads it again. So every
  message can be read any number of times, and counts once.
- **A return reopens what the statement paid.** A payment the supplier's bank
  sends back shows up days later as a credit on the statement, under the same
  `EndToEndId`. The invoice is owed again, and nothing else will say so.
- **Accepted can still be refused.** A bank that accepted a payment can
  refuse it on the day it was to settle (the paying account closed in
  between): a second `pain.002` rejects it, and no statement will ever show
  it. The invoice goes back to open and held, with the bank's reason, as if
  it had been refused on acceptance.
- **Everything is matched by `EndToEndId`**, which is the invoice number, and
  by the `MsgId` it was sent in - never by position or by amount.

Standard library only, and it imports neither mock: it talks to them over
HTTP the way it would talk to a real supplier's VAN and a real bank. The
payables ledger is a plain dict so a test can snapshot it; a real one is a
table.
"""
from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Callable, Dict, List, Optional
from xml.etree import ElementTree as ET

from .bank_messages import (  # noqa: F401 - call is used by the tests
    ACCEPTED, NO_ANSWER, PAIN001, bank_documents, call, child_text, entries, tag)


# ---------------------------------------------------------------------------
# Reading the supplier's INVOIC
# ---------------------------------------------------------------------------

def edifact_segments(payload: str) -> List[List[List[str]]]:
    """An interchange as segments of elements of components.

    The `UNA` header, when present, names the separators; `?` releases the
    next character, so `Mueller ?+ Soehne` is one element.
    """
    component, element, release, terminator = ":", "+", "?", "'"
    if payload.startswith("UNA"):
        component, element, release, terminator = (payload[3], payload[4],
                                                   payload[6], payload[8])
        payload = payload[9:]
    segments, elements, parts, text = [], [], [], ""
    escaped = False
    for char in payload:
        if escaped:
            text += char
            escaped = False
        elif char == release:
            escaped = True
        elif char == component:
            parts.append(text)
            text = ""
        elif char == element:
            parts.append(text)
            elements.append(parts)
            parts, text = [], ""
        elif char == terminator:
            parts.append(text)
            elements.append(parts)
            if elements[0][0].strip():
                elements[0][0] = elements[0][0].strip()
                segments.append(elements)
            elements, parts, text = [], [], ""
        else:
            text += char
    return segments


def value(elements: List[List[str]], position: int, component: int = 0) -> str:
    """Element `position` (the tag is 0), component `component`, or ""."""
    try:
        return elements[position][component]
    except IndexError:
        return ""


@dataclass
class Invoice:
    supplier: str
    supplier_name: str
    number: str
    po_number: str
    invoiced_on: str        # ISO date
    terms_days: int
    currency: str
    total: str              # a decimal as text, so the ledger stays JSON

    @property
    def due_on(self) -> datetime.date:
        return (datetime.date.fromisoformat(self.invoiced_on)
                + datetime.timedelta(days=self.terms_days))


def read_invoices(payload: str) -> List[Invoice]:
    """Every INVOIC in an interchange: who billed what, and when it is due."""
    invoices: List[Invoice] = []
    current: Optional[Dict[str, str]] = None
    for seg in edifact_segments(payload):
        tag = seg[0][0]
        if tag == "UNH":
            current = {} if value(seg, 2) == "INVOIC" else None
        elif current is None:
            continue
        elif tag == "BGM":
            current["number"] = value(seg, 2)
        elif tag == "DTM" and value(seg, 1) == "137":
            raw = value(seg, 1, 1)
            current["invoiced_on"] = "%s-%s-%s" % (raw[:4], raw[4:6], raw[6:8])
        elif tag == "RFF" and value(seg, 1) == "ON":
            current["po_number"] = value(seg, 1, 1)
        elif tag == "NAD" and value(seg, 1) == "SU":
            current["supplier"] = value(seg, 2)
            current["supplier_name"] = value(seg, 4)
        elif tag == "CUX":
            current["currency"] = value(seg, 1, 1)
        elif tag == "PAT":
            current["terms_days"] = value(seg, 3, 3) or "30"
        elif tag == "MOA" and value(seg, 1) == "139":
            current["total"] = value(seg, 1, 1)
        elif tag == "UNT":
            invoices.append(Invoice(
                supplier=current.get("supplier", ""),
                supplier_name=current.get("supplier_name", ""),
                number=current.get("number", ""),
                po_number=current.get("po_number", ""),
                invoiced_on=current.get("invoiced_on", ""),
                terms_days=int(current.get("terms_days", "30")),
                currency=current.get("currency", "EUR"),
                total=current.get("total", "0.00")))
            current = None
    return invoices


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

# What the bank answers about a file it has read: taken, or refused. Either
# way its `pain.002` says which payments it took. Anything else, or nothing,
# leaves open whether the bank has the file at all.
READ_BY_THE_BANK = (202, 422)

# Sent, and the bank's `pain.002` not read yet.
AWAITING_STATUS = ("submitted", "unanswered")
# A status report's word on a payment whose whole file was rejected.
FILE_REJECTED = "RJCT-FILE"

class PayInvoices:
    """Collect invoices, pay them, and reconcile what the bank says.

    `company` is the paying account: `{"id", "name", "iban", "bic"}`, where
    `id` is our identity on the EDI side. `vendors` maps a supplier's EDI id
    to the bank details on file for it: `{"name", "iban", "bic"}`. `now` is
    the clock a payment file is dated by, and what `pay` calls today when it is
    not told: the computer's own, in UTC, unless one is given.
    """

    def __init__(self, edi: str, bank: str, company: Dict[str, str],
                 vendors: Dict[str, Dict[str, str]],
                 now: Optional[Callable[[], datetime.datetime]] = None):
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self.edi = edi
        self.bank = bank
        self.company = company
        self.vendors = vendors
        # supplier/invoice number -> record. Plain data, so it can be saved,
        # and so a test can take a copy of it before a "crash".
        self.ledger: Dict[str, Dict] = {}

    # -- 1. collect ---------------------------------------------------------

    def collect(self) -> Dict[str, List[str]]:
        """Read the supplier's invoices in the EDI mailbox, and leave them there.

        A supplier with a retry bug sends the same invoice twice; it is keyed
        on supplier and number, so the second copy is noted and ignored. The
        same message read again is not a copy, and is told by its id.
        """
        status, raw = call(self.edi, "GET", "/_mock/mailbox?partner=%s&kind=invoice&leave"
                           % self.company["id"])
        new, duplicates = [], []
        for message in json.loads(raw or b"[]") if status == 200 else []:
            # What this message brought when it was read before, if it was. An
            # invoice that is in it twice is a copy too, the first time.
            before = {key for key, record in self.ledger.items()
                      if message["id"] in record.get("read_from", ())}
            for invoice in read_invoices(message["payload"]):
                key = "%s/%s" % (invoice.supplier, invoice.number)
                if key in self.ledger:
                    if key not in before:
                        duplicates.append(key)
                        seen = self.ledger[key].setdefault("read_from", [])
                        if message["id"] not in seen:
                            seen.append(message["id"])
                    continue
                self.ledger[key] = {"invoice": asdict(invoice), "status": "open",
                                    "problem": "", "msg_id": "", "settles_on": "",
                                    "booked_on": "", "refusals": 0, "came_back": "",
                                    "read_from": [message["id"]]}
                new.append(key)
        return {"new": new, "duplicates": duplicates}

    # -- 2. pay --------------------------------------------------------------

    def payable(self) -> List[str]:
        """Open invoices with nothing wrong with them, and those sent to a bank
        that did not answer, in a stable order."""
        return sorted(key for key, record in self.ledger.items()
                      if record["status"] == "unanswered"
                      or (record["status"] == "open" and not record["problem"]))

    def pay(self, today: Optional[datetime.date] = None) -> Dict:
        """Send every payable invoice in a pain.001 of its own, on its due date.

        `files` is what was sent: the invoice, the `MsgId` and the bank's HTTP
        status. `payments` is the invoices whose file the bank has read; one
        that is in `files` and not there is sent again by the next run.
        """
        today = today or self.now().date()
        files = []
        for key in self.payable():
            record = self.ledger[key]
            invoice = Invoice(**record["invoice"])
            vendor = self.vendors.get(invoice.supplier)
            if vendor is None:
                if record["status"] == "open":
                    record["problem"] = "no bank details on file for %s" % invoice.supplier
                continue
            when = max(invoice.due_on, today)
            msg_id = self.message_id(key, record)
            # Written down before it is sent: whatever comes of the request,
            # the bank's messages about this file can be matched to it.
            record.update(status="unanswered", msg_id=msg_id, settles_on=when.isoformat(),
                          problem="sent, and the bank has not answered")
            status, body = call(self.bank, "POST", "/payments", self.payment_file(
                msg_id, [(key, invoice, vendor, when)]), "application/xml")
            if status in READ_BY_THE_BANK:
                record.update(status="submitted", problem="")
            else:
                said = ("HTTP %d" % status if status != NO_ANSWER
                        else body.decode("utf-8", "replace"))
                record["problem"] = ("the bank did not take the file (%s): the next "
                                     "run sends it again" % said)
            files.append({"payment": key, "msg_id": msg_id, "http_status": status})
        return {"files": files, "payments": [f["payment"] for f in files
                                             if f["http_status"] in READ_BY_THE_BANK]}

    def message_id(self, key: str, record: Dict) -> str:
        """The same payment of the same invoice always has the same MsgId.

        That is what makes a retry safe: a run that crashed after sending
        sends a file the bank has already seen, and the bank refuses it. So
        nothing goes in that a later run could see differently, such as the
        date. An invoice the bank refused or sent back is a new payment when
        it is paid again, so the times that happened are part of it.
        """
        digest = hashlib.sha1(("%s|%s|%d" % (
            key, record["invoice"]["total"],
            record.get("refusals", 0))).encode("utf-8"))
        return "%s-%s" % (self.company["id"], digest.hexdigest()[:12].upper())

    def reopen(self, record: Dict, problem: str) -> None:
        """The payment came to nothing: the invoice is owed again, and held."""
        record.update(status="open", problem=problem,
                      refusals=record.get("refusals", 0) + 1)

    def payment_file(self, msg_id: str, payments) -> str:
        ET.register_namespace("", PAIN001)

        def add(parent, name, text=None, **attributes):
            element = ET.SubElement(parent, "{%s}%s" % (PAIN001, name), attributes)
            if text is not None:
                element.text = text
            return element

        def total(items) -> str:
            return str(sum((Decimal(p[1].total) for p in items), Decimal("0.00")))

        document = ET.Element("{%s}Document" % PAIN001)
        initiation = add(document, "CstmrCdtTrfInitn")
        header = add(initiation, "GrpHdr")
        add(header, "MsgId", msg_id)
        add(header, "CreDtTm", self.now().replace(microsecond=0).isoformat())
        add(header, "NbOfTxs", str(len(payments)))
        add(header, "CtrlSum", total(payments))
        add(add(header, "InitgPty"), "Nm", self.company["name"])

        # One batch per execution date: a batch has one ReqdExctnDt.
        for when in sorted({p[3] for p in payments}):
            batch_payments = [p for p in payments if p[3] == when]
            batch = add(initiation, "PmtInf")
            add(batch, "PmtInfId", "%s-%s" % (msg_id, when.strftime("%Y%m%d")))
            add(batch, "PmtMtd", "TRF")
            add(batch, "NbOfTxs", str(len(batch_payments)))
            add(batch, "CtrlSum", total(batch_payments))
            add(add(add(batch, "PmtTpInf"), "SvcLvl"), "Cd", "SEPA")
            add(add(batch, "ReqdExctnDt"), "Dt", when.isoformat())
            add(add(batch, "Dbtr"), "Nm", self.company["name"])
            account = add(batch, "DbtrAcct")
            add(add(account, "Id"), "IBAN", self.company["iban"])
            add(account, "Ccy", "EUR")
            add(add(add(batch, "DbtrAgt"), "FinInstnId"), "BICFI", self.company["bic"])
            add(batch, "ChrgBr", "SLEV")
            for _key, invoice, vendor, _when in batch_payments:
                transfer = add(batch, "CdtTrfTxInf")
                add(add(transfer, "PmtId"), "EndToEndId", invoice.number)
                add(add(transfer, "Amt"), "InstdAmt", invoice.total, Ccy=invoice.currency)
                add(add(add(transfer, "CdtrAgt"), "FinInstnId"), "BICFI", vendor["bic"])
                add(add(transfer, "Cdtr"), "Nm", vendor["name"])
                add(add(add(transfer, "CdtrAcct"), "Id"), "IBAN", vendor["iban"])
                add(add(transfer, "RmtInf"), "Ustrd",
                    "Invoice %s, order %s" % (invoice.number, invoice.po_number))
        return ET.tostring(document, encoding="unicode", xml_declaration=True)

    # -- 3. reconcile --------------------------------------------------------

    def record_for(self, msg_id: str, end_to_end_id: str) -> Optional[Dict]:
        """The ledger record a bank message is about: the invoice number, in
        the file it was sent in. Two suppliers can use the same number, and
        their invoices go in two files.

        Or the file the next payment of an open invoice would be sent in: a
        ledger put back from before that payment was sent knows only the one
        before it, and its messages were passed over, so an invoice the bank
        had paid stayed open and held (#87). The record is brought up to
        that file, as sent, and the message is read as about it.
        """
        for record in self.ledger.values():
            if record["msg_id"] == msg_id and record["invoice"]["number"] == end_to_end_id:
                return record
        for key, record in self.ledger.items():
            if record["invoice"]["number"] == end_to_end_id and self.sent_since(
                    key, record, msg_id):
                record.update(status="submitted", msg_id=msg_id, problem="")
                return record
        return None

    def sent_since(self, key: str, record: Dict, msg_id: str) -> bool:
        """Whether `msg_id` is the file this open invoice is paid in next:
        one sent after the ledger was saved."""
        return record["status"] == "open" and msg_id == self.message_id(key, record)

    def reconcile(self) -> None:
        """Read everything the bank has sent, status reports before statements.

        All of it, every time, and it is left in the mailbox: what a run read
        and did not live to save is there for the next one (#84).
        """
        status, raw = call(self.bank, "GET", "/_mock/mailbox?raw&leave")
        documents = list(bank_documents(raw.decode("utf-8"))) if status == 200 else []
        # What each status report says of each payment, the later word
        # replacing the earlier, and only then applied (#88).
        said: Dict = {}
        for root in (d for d in documents if tag(d[0]) == "CstmrPmtStsRpt"):
            self.read_status_report(root[0], said)
        self.apply_statuses(said)
        for root in (d for d in documents if tag(d[0]) == "BkToCstmrDbtCdtNtfctn"):
            for notification in (c for c in root[0] if tag(c) == "Ntfctn"):
                if child_text(notification, "Acct", "Id", "IBAN") == self.company["iban"]:
                    self.read_notification(notification)
        statements = [s for d in documents if tag(d[0]) == "BkToCstmrStmt"
                      for s in d[0] if tag(s) == "Stmt"
                      and child_text(s, "Acct", "Id", "IBAN") == self.company["iban"]]
        for statement in sorted(statements, key=lambda s: child_text(s, "FrToDt", "FrDtTm")):
            self.read_statement(statement)

    def read_status_report(self, report, said: Optional[Dict] = None) -> None:
        """What a status report says of each payment, into `said`, by the
        file's MsgId and the payment's EndToEndId: a later report about the
        same payment replaces an earlier one. A bank that forgets the files it
        refused takes a file sent again under the same MsgId, and its refusal
        and its acceptance are both in the mailbox. Read in order and each
        applied as it came, the refusal reopened the invoice, the acceptance
        then found it open and was passed over, and the invoice was paid a
        second time (#88).

        Called with no `said`, the report is applied at once, alone."""
        alone = said is None
        if alone:
            said = {}
        self._read_status_report(report, said)
        if alone:
            self.apply_statuses(said)

    def apply_statuses(self, said: Dict) -> None:
        """Apply the last word the bank said of each payment."""
        for (msg_id, end_to_end_id), (tx_status, why, accepted_before) in said.items():
            record = self.record_for(msg_id, end_to_end_id)
            if record is None:
                continue
            if tx_status == FILE_REJECTED:
                # Rejected at file level (FF01, say): no payment was looked at.
                if record["status"] in AWAITING_STATUS:
                    self.reopen(record, why)
                continue
            if tx_status == "RJCT" and (record["status"] in ("scheduled", "notified")
                                        or accepted_before
                                        and record["status"] in AWAITING_STATUS):
                # Accepted, and then refused on the day it was to settle: the
                # bank's second word on it. Nothing was debited and no
                # statement will show it, so it is owed, and held as a
                # refusal on acceptance is.
                self.reopen(record, "%s (refused when it was to settle, after "
                            "the bank had accepted it)" % why)
                continue
            if record["status"] not in AWAITING_STATUS:
                continue
            if tx_status in ACCEPTED:
                record.update(status="scheduled", problem="")
            elif tx_status == "RJCT":
                # Back to open, and held: paying it again would be rejected
                # again. Someone has to fix the vendor's bank details first.
                self.reopen(record, why)

    def _read_status_report(self, report, said: Dict) -> None:
        def tell(msg_id, end_to_end_id, tx_status, why):
            # Only an acceptance or a refusal is a word on the payment. Any
            # other status (PDNG, or none) leaves it where it was, as it
            # always did, and so replaces nothing (review of #88).
            if tx_status not in ACCEPTED and tx_status not in ("RJCT", FILE_REJECTED):
                return
            key = (msg_id, end_to_end_id)
            earlier = said.get(key)
            accepted_before = bool(earlier) and (earlier[0] in ACCEPTED or earlier[2])
            if tx_status == FILE_REJECTED and accepted_before:
                # A file the bank could not read cannot be the refusal on the
                # day it was to settle. After an acceptance it is about another
                # copy, as DUPL is: the accepted one is with the bank and will
                # be debited, and reopening it would pay it twice.
                return
            said.pop(key, None)
            said[key] = (tx_status, why, accepted_before)

        group = next(c for c in report if tag(c) == "OrgnlGrpInfAndSts")
        msg_id = child_text(group, "OrgnlMsgId")
        group_status = child_text(group, "GrpSts")
        group_reason = next((e.text for e in group.iter() if tag(e) == "Cd"), "") or ""
        if group_status == "RJCT" and group_reason == "DUPL":
            # This copy of the file was refused because the bank already has
            # it. The original's own status report is what counts; applying
            # this one would reopen invoices the bank is about to pay.
            return
        transactions = [e for e in report.iter() if tag(e) == "TxInfAndSts"]
        if group_status == "RJCT" and not transactions:
            # Rejected at file level (FF01, say): no payment was looked at.
            # A group RJCT *with* transaction statuses is different - every
            # payment was rejected, each for its own reason - and is read
            # below, payment by payment.
            for key, record in self.ledger.items():
                if record["msg_id"] == msg_id or self.sent_since(key, record, msg_id):
                    tell(msg_id, record["invoice"]["number"], FILE_REJECTED,
                         "the bank rejected the whole file: %s"
                         % (group_reason or "no reason given"))
            return
        for info in transactions:
            tell(msg_id, child_text(info, "OrgnlEndToEndId"), child_text(info, "TxSts"),
                 "%s: %s" % (child_text(info, "StsRsnInf", "Rsn", "Cd"),
                             child_text(info, "StsRsnInf", "AddtlInf")))

    def read_notification(self, notification) -> None:
        """camt.054: the money left. Worth knowing; not yet reconciled."""
        for entry in entries(notification):
            record = self.record_for(entry["msg_id"], entry["end_to_end_id"])
            if record is not None and record["status"] in AWAITING_STATUS + ("scheduled",):
                record.update(status="notified", booked_on=entry["booked_on"], problem="")

    def read_statement(self, statement) -> None:
        """camt.053: the only thing that makes an invoice paid."""
        day = child_text(statement, "FrToDt", "FrDtTm")[:10]
        for entry in entries(statement):
            record = self.record_for(entry["msg_id"], entry["end_to_end_id"])
            if record is None or record.get("came_back") == entry["msg_id"]:
                # Not ours, or a payment whose return has been read. A statement
                # read a second time must not count that return again: the next
                # payment's MsgId is made from how many there were.
                continue
            if entry["side"] == "CRDT" and entry["returned_for"]:
                # The payment came back (a pacs.004): the invoice is owed
                # again. Held, not re-paid, because whatever made the
                # supplier's bank return it will make it return it again.
                self.reopen(record, "returned on %s: %s"
                            % (entry["booked_on"], entry["returned_for"]))
                record["came_back"] = entry["msg_id"]
                continue
            if record["status"] == "paid":
                continue
            if entry["side"] != "DBIT" or Decimal(entry["amount"]) != Decimal(record["invoice"]["total"]):
                record["problem"] = ("the statement for %s shows %s %s, not the %s billed"
                                     % (day, entry["side"], entry["amount"],
                                        record["invoice"]["total"]))
                continue
            record.update(status="paid", booked_on=entry["booked_on"], problem="")
        # Anything the notification said was booked on or before this day and
        # that the statement does not show is not paid, whatever the camt.054
        # said: the statement is the bank's record, the notification is news.
        for record in self.ledger.values():
            if record["status"] == "notified" and record["booked_on"] <= day:
                record["problem"] = ("notified as booked on %s but not on the "
                                     "statement for %s" % (record["booked_on"], day))

    # -- the answer -----------------------------------------------------------

    def report(self) -> List[Dict[str, str]]:
        return [{"invoice": key, "total": record["invoice"]["total"],
                 "status": record["status"], "problem": record["problem"]}
                for key, record in sorted(self.ledger.items())]
