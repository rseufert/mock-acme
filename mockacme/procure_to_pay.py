"""procure_to_pay: one purchase, three systems, from order to cleared payment.

The other worked examples each use two mocks. This one uses all three, and it
exists for what only appears between them:

    SAP ──850──▶ supplier          (a purchase order becomes an EDI order)
        ◀──855/856/810── supplier  (confirmed, shipped, invoiced)
    SAP ◀──INVOIC──                (matched, posted, and now owed)
        ──pain.001──▶ bank         (a payment run selects what is due)
    SAP ◀──FINSTA01◀──camt.053──   (the statement clears what was paid)
    SAP ──PEXR2002──▶ 820 ──▶ supplier   (and the supplier is told what for)

Each pair of mocks can be correct on its own while the chain is broken, because
each pair's tests assert what the *next* system received rather than what it
could do with what it received. Three bugs in `invoice_check` were found this
way and none of them was visible to its own five green tests: an `INVOIC` that
named no supplier and so created no payable (mock-sap#68), a mock that reported
status 53 for having posted nothing (mock-sap#67), and an order placed in one
currency that came back invoiced in another (mock-sap#74).

The scenario worth reading first is the same invoice arriving twice. Two things
appear to catch it and neither does - see `DurableInvoiceCheck` below, and
`test_2_without_asking_sap_the_duplicate_is_paid_too`, which resends the despatch
advice alongside the invoice precisely because resending the invoice alone is
stopped for the wrong reason.

Two more are about one order that is not one delivery or one moment. A supplier
that has less in stock than was ordered ships what it has and the rest later:
two ship notices, two invoices and two payables against one purchase order,
neither a copy of the other, each paid once
(`test_a_backorder_is_a_second_payable_and_each_is_paid_once`). And an invoice
that arrives before its ship notice is held: a payment run that fires meanwhile
pays nothing for it, and the run after the notice arrives pays it
(`test_an_invoice_ahead_of_its_ship_notice_is_not_paid_until_the_notice_comes`).
The mistake that scenario is there for is posting unmatched so as not to miss
the run, which pays for goods nobody has said were sent.

This module composes rather than reimplements. The three-way match is
`invoice_check.InvoiceCheck`, a checked copy of mock-sap's example; selection,
payment and reconciliation are `payment_run.PaymentRun`, which lives here. The
only logic of its own is `DurableInvoiceCheck`, and that is the point of the
duplicate scenario below.

**The loop closes with the supplier told.** SAP and the bank agreeing is not the
end of a purchase: a supplier who is paid and not told what for keeps dunning
for the invoice. `advise` asks SAP for the payment advice of each payment a run
cleared and sends it on as an X12 820 (`remittance`), and the supplier says
whether it agrees.

**What it does not do.** It does not tell the supplier when a payment it was
told about comes back. The bank returning a payment reopens the invoice in SAP,
and the supplier still holds an advice saying it was paid; the correction is a
reversing 820, which nothing here sends.

Stdlib only. The tests are in tests/test_procure_to_pay.py.
"""
from __future__ import annotations

import datetime
import urllib.parse
from decimal import Decimal
from typing import Callable, Dict, List, Optional

from . import invoice_check
from . import payment_run
from . import remittance

SUPPLIER_INVOICES = ("/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
                     "/A_SupplierInvoice")
INVOICED_ORDER_ITEMS = ("/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
                        "/A_SuplrInvcItemPurOrdRef")


# Beside the two invoice_check asks with, and the same rule for a quote.
odata_string = invoice_check.odata_string


class DurableInvoiceCheck(invoice_check.InvoiceCheck):
    """The same match, but the duplicate question is asked of SAP.

    `InvoiceCheck` remembers what it has posted in a `set`, which is one
    process's memory. Restart the middleware, or run a second worker beside it,
    and the supplier's retried `810` looks new: SAP takes a second supplier
    invoice, a second open payable appears, and a payment run pays it.

    Something will look like it caught it, and did not:

    * **Downstream**, in *one* run, `PaymentRun.select` sorts by reference and
      marks the second item with a reference it has already seen as `skipped` -
      deliberately, so two payments in one file cannot share an `EndToEndId`. It
      looks caught. In **the next run** the first payment has cleared, the second
      item is alone in the selection, and it is paid. Nothing refused it.

    So the end of the chain is not checking: it deduplicates for its own
    reasons, and the second payment goes out in the run after. (A fresh
    `InvoiceCheck` used to hold a resent invoice for the ship notice it had
    forgotten, which looked like a catch at the start of the chain too. The
    shipment's goods receipt is in SAP now (#56), a restart forgets nothing it
    needs, and the invoice posts.)

    So the only place the question can be answered is upstream, against the
    system of record: does SAP already hold a supplier invoice with this
    invoicing party's reference? That is one `$filter`, and it survives a restart
    because SAP is where the answer lives.

    SAP itself will not answer it unasked. mock-sap files both and says so, and
    that is faithful: a duplicate check in SAP is configuration, not arithmetic,
    so a mock that invented one would hide exactly this bug.
    """

    def already_posted(self, reference: str, supplier: str) -> bool:
        query = urllib.parse.urlencode({"$filter": (
            "SupplierInvoiceIDByInvcgParty eq '%s' and InvoicingParty eq '%s'"
            % (odata_string(reference), odata_string(supplier))),
            "$format": "json"})
        found = self.sap.request("GET", "%s?%s" % (SUPPLIER_INVOICES, query))
        return bool(found["d"]["results"])

    def already_billed(self, po_number, item):
        """What SAP holds as invoiced for this order item, whoever posted it.

        The same reasoning as the duplicate question: a running total kept in
        one process is gone after a restart, and SAP has it.
        """
        query = urllib.parse.urlencode({"$filter": (
            "PurchaseOrder eq '%s' and PurchaseOrderItem eq '%s'"
            % (odata_string(po_number), odata_string(item))), "$format": "json"})
        found = self.sap.request("GET", "%s?%s" % (INVOICED_ORDER_ITEMS, query))
        return sum((Decimal(row["QuantityInPurchaseOrderUnit"])
                    for row in found["d"]["results"]), Decimal(0))

    def already_billed_for(self, po_number, shipment, item):
        """What SAP holds as invoiced against this shipment's goods receipt,
        for this order item, whoever posted it.

        Each supplier invoice item that quoted the shipment as its delivery
        note keeps the receipt it billed (`ReferenceDocument`), so this is
        the receipt's invoice items added up, and a restart loses none of it.
        """
        receipt = self.receipt(po_number, shipment)
        total = Decimal(0)
        for document, year in (receipt or {}).get("documents", []):
            query = urllib.parse.urlencode({"$filter": (
                "ReferenceDocument eq '%s' and ReferenceDocumentFiscalYear eq '%s' and "
                "PurchaseOrder eq '%s' and PurchaseOrderItem eq '%s'"
                % (odata_string(document), odata_string(year), odata_string(po_number),
                   odata_string(item))), "$format": "json"})
            found = self.sap.request("GET", "%s?%s" % (INVOICED_ORDER_ITEMS, query))
            total += sum((Decimal(row["QuantityInPurchaseOrderUnit"])
                          for row in found["d"]["results"]), Decimal(0))
        return total

    def after_no_answer(self, invoice, po):
        """Nothing to add: `problems` asks SAP whether it holds the invoice."""
        return []

    def problems(self, invoice, po):
        if self.already_posted(invoice["number"], po["Supplier"]):
            return ["supplier invoice %s from %s is already in SAP"
                    % (invoice["number"], po["Supplier"])]
        return super().problems(invoice, po)


class ProcureToPay:
    """One purchase, carried from a purchase order to a cleared payment.

    `durable` chooses which duplicate check the middleware has, because the
    difference between them is a scenario rather than a setting somebody should
    pick by taste. `False` is `invoice_check` as it ships.

    `register` is handed to the payment run and is optional. The run says in
    SAP which run has each item it sends, so middleware started again does not
    pay what the run before it sent, with nothing kept here. A
    `payment_run.Register` is the caller's own second record of that; see it
    for what it adds and what it costs.

    `now` is the clock everything written here is dated by: the 850, the
    payment file and the 820. It is called each time, so it can follow mocks
    that are moved on in between, and it is the computer's own, in UTC, unless
    one is given. It does not choose when to pay: `pay` is told that.
    """

    def __init__(self, sap: str, edi: str, bank: str, our_id: str,
                 company: Dict[str, str], durable: bool = True,
                 register: Optional[payment_run.Register] = None,
                 now: Optional[Callable[[], datetime.datetime]] = None):
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self.sap_url, self.edi, self.bank = sap, edi, bank
        self.sap = invoice_check.Sap(sap)
        check = DurableInvoiceCheck if durable else invoice_check.InvoiceCheck
        self.check = check(self.sap, edi, our_id)
        self.payments = payment_run.PaymentRun(sap, bank, company, register=register,
                                               now=self.now)

    # -- 1. order --------------------------------------------------------------

    def order(self, po_number: str, sender: str, control: int) -> dict:
        """Send a purchase order to the supplier as an 850.

        `control` is the interchange control number and has to differ per order:
        mock-edi refuses a replayed interchange with a `TA1` rather than
        fulfilling it twice, which is correct of it and easy to trip over.
        """
        return invoice_check.send_order(self.sap, self.edi, po_number,
                                        sender=sender, control=control, now=self.now())

    # -- 2. match and post ----------------------------------------------------

    def approve(self) -> List[dict]:
        """Read what the supplier sent, and post the invoices that match."""
        return self.check.run()

    # -- 3. pay and reconcile -------------------------------------------------

    def last_due_date(self) -> Optional[datetime.date]:
        """The latest due date among the open payables; None if nothing is owed.

        Read rather than assumed, because the due date comes from the supplier's
        own invoice - its date and its terms - and hard-coding one would assert
        the arithmetic of whichever day the tests ran.

        The *latest*, so that a run made on it pays everything outstanding. No
        test distinguishes that from the earliest: every invoice in these tests
        is dated the day it was raised, so one due date covers them all. A run
        against invoices of different ages would tell them apart, and this mock's
        supplier does not produce them.
        """
        rows = payment_run.odata(self.sap_url, payment_run.ITEMS,
                                 **{"$filter": payment_run.OPEN_SUPPLIER_ITEMS})
        dates = [payment_run.sap_date(r.get("NetDueDate")) for r in rows]
        dates = [d for d in dates if d is not None]
        return max(dates) if dates else None

    def pay(self, run_on: datetime.date, identification: str):
        return self.payments.run(run_on, identification)

    def reconcile(self, run) -> None:
        self.payments.reconcile(run)

    # -- 4. tell the supplier --------------------------------------------------

    def advise(self, run, sender: str, control: int) -> List[dict]:
        """Tell the supplier what each payment this run cleared was for, as an 820.

        One advice per payment document, not per invoice: SAP pays a supplier's
        invoices from one statement with one document, and its advice names
        every invoice that document settled. Only what SAP has cleared is
        advised. An accepted payment is not yet on a statement, and telling the
        supplier about money the bank has not moved is the mistake the
        supplier's own timing rule exists to catch.

        `control` is the first interchange control number to use; each advice
        takes the next. Returns what `remittance.tell_the_supplier` returns for
        each: what SAP generated, the 820, and what the supplier made of it,
        disagreements included. They are returned rather than raised, because
        the supplier disagreeing is an answer, not a failure to send.

        **The supplier judges the date by its own clock.** The advice carries
        the day the payment settled, which is the bank's day. A supplier whose
        clock is behind the bank's reads that as an advice for money that has
        not arrived yet, and says so.
        """
        # A cleared item's `reason` is the clearing document SAP posted for it
        # (`PaymentRun.post_statement`). Kept in the order the run paid them.
        documents: List[str] = []
        for item in run.items:
            if item.status == "cleared" and item.reason not in documents:
                documents.append(item.reason)
        return [remittance.tell_the_supplier(self.sap, self.edi, document, sender,
                                             control=control + offset, now=self.now())
                for offset, document in enumerate(documents)]
