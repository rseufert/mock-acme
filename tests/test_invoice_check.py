"""Integration tests for invoice_check, against mock-sap and mock-edi.

    python3 -m unittest -v tests.test_invoice_check

`tests/__init__.py` starts the mocks, and says how to point the tests at
mocks that are already running.
"""
import datetime
import io
import json
import os
import re
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

import tests
from mockacme import po_bridge
from mockacme.invoice_check import (PO_SERVICE, InvoiceCheck, Sap, invoic_idoc, line_amount,
                                    read_810, send_order)
from mockacme.procure_to_pay import DurableInvoiceCheck

SAP = os.environ.get("SAP_URL", "http://127.0.0.1:8000")
EDI = os.environ.get("EDI_URL", "http://127.0.0.1:8080")


def sap_date(raw):
    """OData V2's `/Date(1788220800000)/`, as a date."""
    found = re.search(r"-?\d+", raw or "")
    return None if not found else (
        datetime.datetime(1970, 1, 1)
        + datetime.timedelta(milliseconds=int(found.group()))).date()


def control(base, method, path, body=None):
    """Talk to a mock's /_mock control plane."""
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as response:
        return json.loads(response.read() or "null")


class SupplierInvoices(unittest.TestCase):

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.check = InvoiceCheck(self.sap, EDI, our_id="ACME")

    def order(self, widget_price="12.50", currency="USD"):
        """A PO in SAP for 100 widgets and 40 brackets, sent to the supplier."""
        po = self.sap.request("POST", PO_SERVICE + "/A_PurchaseOrder", {
            "PurchaseOrderType": "NB", "CompanyCode": "1710",
            "PurchasingOrganization": "1710", "PurchasingGroup": "001",
            "Supplier": "1000012", "DocumentCurrency": currency,
            "to_PurchaseOrderItem": [
                {"Material": "TG11", "OrderQuantity": "100", "NetPriceAmount": widget_price,
                 "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"},
                {"Material": "TG12", "OrderQuantity": "40", "NetPriceAmount": "4.15",
                 "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"},
            ]})["d"]["PurchaseOrder"]
        summary = send_order(self.sap, EDI, po, sender="ACME")
        self.assertTrue(summary["accepted"])
        return po

    def supplier_behaves(self, behaviour):
        control(EDI, "PATCH", "/_mock/partners/ACME", {"behaviour": behaviour})

    def invoice_idocs(self):
        return control(SAP, "GET", "/_mock/idocs?mestyp=INVOIC")["results"]

    def supplier_invoices(self, reference):
        q = urllib.parse.urlencode({
            "$filter": "SupplierInvoiceIDByInvcgParty eq '%s'" % reference,
            "$format": "json"})
        return self.sap.request(
            "GET", "/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
                   "/A_SupplierInvoice?" + q)["d"]["results"]

    def invoice_items(self, supplier_invoice):
        q = urllib.parse.urlencode({
            "$filter": "SupplierInvoice eq '%s'" % supplier_invoice,
            "$format": "json"})
        return self.sap.request(
            "GET", "/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
                   "/A_SuplrInvcItemPurOrdRef?" + q)["d"]["results"]

    def open_items(self):
        """What a payment run would select: open supplier items."""
        q = urllib.parse.urlencode({
            "$filter": "AccountingDocumentItemType eq 'K' and "
                       "ClearingAccountingDocument eq ''",
            "$format": "json"})
        return self.sap.request(
            "GET", "/sap/opu/odata/sap/API_OPLACCTGDOCITEMCUBE_SRV"
                   "/A_OperationalAcctgDocItemCube?" + q)["d"]["results"]

    def test_matching_invoice_is_posted(self):
        po = self.order()

        [result] = self.check.run()
        self.assertEqual((result["po"], result["status"], result["problems"]),
                         (po, "posted", []))
        [idoc] = self.invoice_idocs()
        self.assertEqual((idoc["docnum"], idoc["status"]), (result["idoc"], "53"))

    def test_a_posted_invoice_leaves_money_owed(self):
        """A posted invoice has to leave money owed, or nothing was posted.

        Every test here asserted what SAP *received* - the IDoc and its status -
        and none asserted what posting it created. The IDoc never named the
        supplier, so SAP created no supplier invoice and no payable and answered
        status 53 anyway, and five green tests said it was fine. It went
        unnoticed until there were payables to miss: 0.12.0 added them, and the
        first run of all three mocks together found this the next day. A payment
        run had nothing to pay - the invoice was approved, posted, and owed to
        nobody (mock-sap#67, mock-sap#68).
        """
        po = self.order()

        [result] = self.check.run()
        self.assertEqual(result["status"], "posted")
        self.assertTrue(result["supplier_invoice"], "posting it created nothing")

        invoices = self.supplier_invoices(result["invoice"])
        self.assertEqual(len(invoices), 1, invoices)
        self.assertEqual(invoices[0]["SupplierInvoiceIDByInvcgParty"],
                         result["invoice"],
                         "a payment run matches the bank's answer on this")
        self.assertEqual(invoices[0]["InvoicingParty"], "1000012")

        items = self.open_items()
        self.assertEqual(len(items), 1, items)
        self.assertEqual(items[0]["Supplier"], "1000012")
        # 100 widgets at 12.50 and 40 brackets at 4.15, as the 810 billed.
        self.assertEqual(abs(Decimal(items[0]["AmountInTransactionCurrency"])),
                         Decimal("1416.00"))
        self.assertEqual(items[0]["TransactionCurrency"], "USD")

    def test_the_payable_lines_carry_the_amounts_and_the_order(self):
        """A payable's lines carry the amounts, not just its total.

        A total that is right over lines worth nothing is still wrong: matching
        in SAP happens per item, against the purchase order line. E1EDP26/003
        and E1EDP02/001 in each E1EDP01 are what put them there.
        """
        po = self.order()

        [result] = self.check.run()
        items = self.invoice_items(result["supplier_invoice"])

        self.assertEqual(len(items), 2, items)
        by_amount = sorted(Decimal(i["SupplierInvoiceItemAmount"]) for i in items)
        # 100 widgets at 12.50, and 40 brackets at 4.15.
        self.assertEqual(by_amount, [Decimal("166.00"), Decimal("1250.00")])
        self.assertEqual({i["PurchaseOrder"] for i in items}, {po})

    def test_the_payable_falls_due_on_the_invoices_own_terms(self):
        """Net 30 reaches the payable, so a payment run picks it up when due.

        The 810 carries its net days in ITD07 (`ITD*08*3*2**10**30`) and its
        date in BIG01. Posting with neither left the payable due immediately,
        which is a different invoice from the one the supplier sent.

        What this cannot show is that the baseline is the *invoice's* date
        rather than the posting date: mock-edi bills on the current date, so the
        two are the same here and an assertion would prove nothing. The date is
        read from BIG01 and sent as E1EDK03/012 - see invoic_idoc - and a test
        that could tell them apart needs a supplier that backdates.
        """
        po = self.order()

        [result] = self.check.run()
        self.assertEqual(result["status"], "posted")

        [item] = self.open_items()
        [invoice] = self.supplier_invoices(result["invoice"])
        baseline = sap_date(invoice["DueCalculationBaseDate"])
        self.assertEqual(sap_date(item["NetDueDate"]),
                         baseline + datetime.timedelta(days=30))
        self.assertEqual(invoice["NetPaymentDays"], 30)
        self.assertEqual(invoice["PaymentTerms"], "", "days were sent, and no key")

    def test_short_shipment_billed_as_shipped_is_posted(self):
        # Checking the invoice against the PO quantity would block this one.
        # The supplier shipped 80 and 32 and billed 80 and 32: that is correct.
        self.supplier_behaves("short-ship")
        self.order()

        [result] = self.check.run()
        self.assertEqual(result["status"], "posted")

    def test_an_invoice_in_the_wrong_currency_is_blocked(self):
        """The same number in another currency is not the same price.

        Every other check subtracts and compares bare decimals, so a USD invoice
        against a EUR order passes all of them: the figures agree and mean
        different things. This drives `problems` directly rather than arranging a
        supplier that misbills, because the check is the thing under test and an
        810 in the wrong currency is not something mock-edi will send once the
        850 has declared one.
        """
        po_number = self.order(currency="EUR")
        po = self.sap.purchase_order(po_number)
        invoice = {"number": "INV-FX", "po": po_number, "currency": "USD",
                   "lines": {"00010": (Decimal("100"), Decimal("12.50"))},
                   "total": Decimal("1250.00")}

        problems = self.check.problems(invoice, po)

        self.assertTrue(any("is in USD" in p and "is in EUR" in p for p in problems),
                        problems)

    def test_an_invoice_that_names_no_currency_is_not_blocked_for_it(self):
        """Absence is not disagreement.

        CUR is optional in an 810, and a partner that omits it is not telling us
        the price is in the wrong money. Blocking for a missing segment would
        reject invoices that are fine, so the check needs both sides before it
        says anything - which is the guard this asserts.
        """
        po_number = self.order(currency="EUR")
        po = self.sap.purchase_order(po_number)
        invoice = {"number": "INV-NOCUR", "po": po_number, "currency": "",
                   "lines": {"00010": (Decimal("100"), Decimal("12.50")),
                             "00020": (Decimal("40"), Decimal("4.15"))},
                   "total": Decimal("1416.00")}

        problems = self.check.problems(invoice, po)

        # Not "no problems at all": nothing has read an 856 here, so the
        # quantity check speaks up. The claim is narrower and is the one that
        # matters - a missing CUR is not itself a reason to block.
        self.assertEqual([p for p in problems if "is in" in p], [], problems)

    def test_the_order_declares_its_currency_so_the_supplier_bills_it(self):
        """A EUR order comes back invoiced in EUR, and so is payable by SEPA.

        Without the 850's CUR segment mock-edi bills its own default, USD, and a
        payment run refuses the item because a SEPA transfer is in EUR. This is
        the test that a purchase order's currency survives the round trip.
        """
        self.order(currency="EUR")

        [result] = self.check.run()

        self.assertEqual((result["status"], result["problems"]), ("posted", []))
        [item] = self.open_items()
        self.assertEqual(item["TransactionCurrency"], "EUR")

    def test_price_disagreement_is_blocked(self):
        # We ordered widgets at 11.00; the supplier's catalogue says 12.50,
        # and a real supplier bills its own price.
        self.order(widget_price="11.00")

        [result] = self.check.run()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["problems"], ["item 00010 billed at 12.50, ordered at 11.00"])
        self.assertEqual(self.invoice_idocs(), [])

    def test_an_idoc_sap_would_not_post_is_not_treated_as_posted(self):
        # SAP answers 201 with a docnum and then declines to post the invoice.
        # Reading the docnum and stopping there books an invoice SAP rejected.
        control(SAP, "POST", "/_mock/idoc-posting",
                {"mestyp": "INVOIC", "status": "51",
                 "message": "Posting period 08 2026 is not open"})
        self.order()

        [result] = self.check.run()
        self.assertEqual(result["status"], "not posted")
        self.assertIn("status 51", result["problems"][0])

        # SAP's own record agrees, and the invoice is not marked as posted here,
        # so the resend after someone opens the period is not a duplicate
        [idoc] = self.invoice_idocs()
        self.assertEqual(idoc["status"], "51")
        self.assertEqual(self.check.posted, set())

        control(SAP, "DELETE", "/_mock/idoc-posting")

    def test_duplicate_invoice_is_posted_once(self):
        # A supplier with a retry bug sends the same invoice again a second
        # later.  Release it now rather than sleeping.
        self.supplier_behaves("duplicate-invoice")
        self.order()

        [first] = self.check.run()
        control(EDI, "POST", "/_mock/advance?all")
        [second] = self.check.run()

        self.assertEqual(first["invoice"], second["invoice"])
        self.assertEqual(first["status"], "posted")
        self.assertEqual(second["status"], "blocked")
        self.assertIn("already been posted", second["problems"][0])
        self.assertEqual(len(self.invoice_idocs()), 1)


def one_line_order(sap, quantity, price="12.50"):
    """A PO in SAP for one line of widgets. Returns its number."""
    return sap.request("POST", PO_SERVICE + "/A_PurchaseOrder", {
        "PurchaseOrderType": "NB", "CompanyCode": "1710",
        "PurchasingOrganization": "1710", "PurchasingGroup": "001",
        "Supplier": "1000012", "DocumentCurrency": "USD",
        "to_PurchaseOrderItem": [
            {"Material": "TG11", "OrderQuantity": quantity, "NetPriceAmount": price,
             "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"}]})["d"]["PurchaseOrder"]


def lines_of(document, *tags):
    """The segments of an X12 payload that start with one of `tags`."""
    return [segment for segment in document["payload"].replace("\n", "").split("~")
            if segment.split("*")[0] in tags]


class AFractionalQuantity(unittest.TestCase):
    """#8: an order for 2.5 goes onto the wire as 2.5.

    It went as 2. The supplier confirmed 2, shipped 2 and billed 2, every
    document agreed with every other, and the invoice was posted with no
    problem found - for less than was ordered.
    """

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)

    def what_the_supplier_made_of_it(self):
        """The supplier's own documents, looked at without collecting them."""
        return {d["code"]: d for d in control(EDI, "GET", "/_mock/mailbox?partner=ACME&leave")}

    def test_sap_holds_the_fraction_this_starts_from(self):
        po = one_line_order(self.sap, "2.5")
        [item] = self.sap.purchase_order(po)["to_PurchaseOrderItem"]["results"]
        self.assertEqual(Decimal(item["OrderQuantity"]), Decimal("2.5"))

    def test_the_supplier_is_asked_for_and_bills_what_was_ordered(self):
        po = one_line_order(self.sap, "2.5")
        self.assertTrue(send_order(self.sap, EDI, po, sender="ACME")["accepted"])
        documents = self.what_the_supplier_made_of_it()
        # The 855 echoes the PO1 it read: what arrived, in the supplier's words.
        self.assertEqual([l.split("*")[2] for l in lines_of(documents["855"], "PO1")], ["2.5"])
        self.assertEqual([l.split("*")[2] for l in lines_of(documents["810"], "IT1")], ["2.5"])
        self.assertEqual(lines_of(documents["810"], "TDS"), ["TDS*3125"])

        [result] = InvoiceCheck(self.sap, EDI, our_id="ACME").run()
        self.assertEqual((result["status"], result["problems"]), ("posted", []))

    def test_a_line_that_needs_rounding_to_the_cent_is_posted_rounded(self):
        """#79: 0.125 at 12.50 is 1.5625, which the supplier bills as 1.56. The
        invoice was blocked, "lines add up to 1.56250, invoice total is 1.56"."""
        po = one_line_order(self.sap, "0.125")
        self.assertTrue(send_order(self.sap, EDI, po, sender="ACME")["accepted"])
        documents = self.what_the_supplier_made_of_it()
        self.assertEqual(lines_of(documents["810"], "TDS"), ["TDS*156"])
        [result] = InvoiceCheck(self.sap, EDI, our_id="ACME").run()
        self.assertEqual((result["status"], result["problems"]), ("posted", []))
        [idoc] = control(SAP, "GET", "/_mock/idocs?mestyp=INVOIC")["results"]
        payload = json.dumps(control(SAP, "GET", "/sap/bc/idoc/%s" % idoc["docnum"]))
        self.assertIn("<BETRG>1.56</BETRG>", payload)

    def test_the_line_amount_is_rounded_half_up(self):
        for qty, price, amount in (("0.125", "12.50", "1.56"), ("0.5", "0.05", "0.03"),
                                   ("3", "1.005", "3.02"), ("2.5", "12.50", "31.25")):
            with self.subTest(qty=qty, price=price):
                self.assertEqual(str(line_amount(Decimal(qty), Decimal(price))), amount)

    def test_the_bridge_sends_the_fraction_as_well(self):
        po = one_line_order(self.sap, "0.125")
        bridge = po_bridge.Bridge(po_bridge.Sap(SAP), EDI, our_id="ACME",
                                  supplier_id="MOCKEDI")
        self.assertTrue(bridge.send(po)["accepted"])
        documents = self.what_the_supplier_made_of_it()
        self.assertEqual([l.split("*")[2] for l in lines_of(documents["855"], "PO1")],
                         ["0.125"])

    def test_a_whole_number_is_written_without_a_point_or_an_exponent(self):
        for raw, written in (("100.000", "100"), ("100", "100"), ("2.500", "2.5"),
                             ("0.125", "0.125"), ("1000000.000", "1000000"),
                             ("1E+2", "100"), (40, "40"), ("0.000", "0")):
            with self.subTest(raw=raw):
                self.assertEqual(po_bridge.x12_quantity(raw), written)


class OneMailboxTwoReaders(unittest.TestCase):
    """#8: the bridge and the invoice check each take only what they read.

    Both collected the supplier's whole mailbox, and collecting takes a document
    out of it. Whichever ran first took the other's documents and dropped them.
    """

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.bridge = po_bridge.Bridge(po_bridge.Sap(SAP), EDI, our_id="ACME",
                                       supplier_id="MOCKEDI")
        self.check = InvoiceCheck(self.sap, EDI, our_id="ACME")
        self.po = one_line_order(self.sap, "100")
        self.assertTrue(self.bridge.send(self.po)["accepted"])

    def test_the_bridge_first_leaves_the_invoice_to_be_checked(self):
        self.assertEqual(list(self.bridge.receive()), [self.po])
        [result] = self.check.run()
        self.assertEqual((result["po"], result["status"]), (self.po, "posted"))

    def test_the_check_first_leaves_the_confirmation_to_be_posted(self):
        [result] = self.check.run()
        self.assertEqual(result["status"], "posted")
        confirmed = self.bridge.receive()
        self.assertEqual(list(confirmed), [self.po])
        self.assertEqual(confirmed[self.po]["exceptions"], [])

    def test_what_neither_reads_is_still_in_the_mailbox(self):
        """The 997 is nobody's here, and taking it would be throwing it away."""
        self.bridge.receive()
        self.check.run()
        left = control(EDI, "GET", "/_mock/mailbox?partner=ACME&leave")
        self.assertEqual([d["code"] for d in left], ["997"])


class ASupplierThatChargesTax(unittest.TestCase):
    """#8: mock-edi started with `--tax-rate`, which made every invoice blocked.

    The 810's total includes the tax and its lines do not, so "lines add up to
    X, invoice total is Y" was the answer to a correct invoice. The mock is
    started here because the rate is a start-up option.
    """

    @classmethod
    def setUpClass(cls):
        cls.taxing = tests.another("mockedi", ["--tax-rate", "0.0825"])

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(self.taxing, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.po = one_line_order(self.sap, "100")
        self.assertTrue(send_order(self.sap, self.taxing, self.po, sender="ACME")["accepted"])

    def test_the_supplier_really_does_charge_it(self):
        """Or the test below passes against a mock that ignored the option."""
        [invoice] = [d for d in control(self.taxing, "GET", "/_mock/mailbox?partner=ACME&leave")
                     if d["code"] == "810"]
        self.assertEqual(lines_of(invoice, "TDS", "TXI"), ["TDS*135313", "TXI*ST*103.13"])

    def test_a_correct_taxed_invoice_is_posted_and_owed_in_full(self):
        [result] = InvoiceCheck(self.sap, self.taxing, our_id="ACME").run()
        self.assertEqual((result["status"], result["problems"]), ("posted", []))
        q = urllib.parse.urlencode({
            "$filter": "AccountingDocument eq '%s'" % result["accounting_document"],
            "$format": "json"})
        rows = self.sap.request(
            "GET", "/sap/opu/odata/sap/API_OPLACCTGDOCITEMCUBE_SRV"
                   "/A_OperationalAcctgDocItemCube?" + q)["d"]["results"]
        booked = sorted((row["AccountingDocumentItemType"], row.get("GLAccount") or "",
                         abs(Decimal(row["AmountInTransactionCurrency"])))
                        for row in rows)
        # Owed gross; the expense and the input tax booked apart, not the tax
        # expensed with the goods.
        self.assertEqual(booked, [("K", "", Decimal("1353.13")),
                                  ("S", "0000154000", Decimal("103.13")),
                                  ("S", "0000400000", Decimal("1250.00"))])


class TheTermsAnInvoiceGives(unittest.TestCase):
    """The net days as SAP reads them, with no mock involved (mock-sap#215)."""

    def idoc(self, net_days):
        invoice = read_810(ReadingTaxFromAnInvoice.INVOICE % "")
        return invoic_idoc(dict(invoice, net_days=net_days), ReadingTaxFromAnInvoice.PO)

    def test_the_days_go_as_the_supplier_sent_them(self):
        """14 has no key in a short table, and went as payable at once."""
        for days in (0, 14, 30):
            idoc = self.idoc(days)
            self.assertIn("<E1EDK18><QUALF>003</QUALF><TAGE>%d</TAGE></E1EDK18>" % days, idoc)
            self.assertNotIn("ZTERM", idoc)

    def test_an_invoice_that_gives_no_days_sends_no_terms(self):
        self.assertNotIn("E1EDK18", self.idoc(None))

    def test_a_due_date_before_the_invoice_is_due_at_once(self):
        self.assertIn("<TAGE>0</TAGE>", self.idoc(-5))


class ReadingTaxFromAnInvoice(unittest.TestCase):
    """The 810 reader and the match on their own, with no mock involved."""

    INVOICE = ("ST*810*0001~BIG*20261005*INV-1**4500000001~CUR*SE*USD~"
               "IT1*00010*100*EA*12.50**VP*WIDGET-001~TDS*135313~%sCTT*1~SE*8*0001~")
    PO = {"Supplier": "1000012", "DocumentCurrency": "USD", "to_PurchaseOrderItem": {
        "results": [{"PurchaseOrderItem": "00010", "NetPriceAmount": "12.50",
                     "OrderQuantity": "100.000"}]}}

    def check(self, invoice):
        check = InvoiceCheck(None, "", "ACME")
        check.shipped = {"4500000001": {"00010": Decimal("100")}}
        return check.problems(invoice, self.PO)

    def test_an_invoice_without_tax_reads_as_no_tax(self):
        invoice = read_810(self.INVOICE.replace("135313", "125000") % "")
        self.assertEqual(invoice["tax"], Decimal("0.00"))
        self.assertEqual(self.check(invoice), [])
        idoc = invoic_idoc(invoice, self.PO)
        self.assertNotIn("E1EDK04", idoc)
        self.assertIn("<SUMID>011</SUMID><SUMME>1250</SUMME>", idoc)

    def test_the_tax_is_added_in_before_the_total_is_compared(self):
        invoice = read_810(self.INVOICE % "TXI*ST*103.13~")
        self.assertEqual(invoice["tax"], Decimal("103.13"))
        self.assertEqual(self.check(invoice), [])

    def test_two_taxes_are_both_counted(self):
        invoice = read_810(self.INVOICE % "TXI*ST*100.00~TXI*CT*3.13~")
        self.assertEqual(invoice["tax"], Decimal("103.13"))
        self.assertEqual(self.check(invoice), [])

    def test_a_taxed_total_that_still_does_not_add_up_is_blocked_and_says_both(self):
        invoice = read_810(self.INVOICE % "TXI*ST*100.00~")
        self.assertEqual(self.check(invoice), [
            "lines add up to 1250.00 and tax to 100.00, invoice total is 1353.13"])

    def test_tax_that_is_not_on_the_invoice_is_not_assumed(self):
        """A total above its lines with no TXI is a wrong total, not hidden tax."""
        invoice = read_810(self.INVOICE % "")
        self.assertEqual(self.check(invoice), [
            "lines add up to 1250.00, invoice total is 1353.13"])

    def test_sap_is_told_the_total_the_tax_and_the_lines_by_its_own_codes(self):
        """The codes on SAP's page for inbound invoices, and none of the ones
        mock-sap read in their place up to 0.22.0 (mock-sap#210)."""
        idoc = invoic_idoc(read_810(self.INVOICE % "TXI*ST*103.13~"), self.PO)
        for said in ("<E1EDS01><SUMID>011</SUMID><SUMME>1353.13</SUMME></E1EDS01>",
                     "<E1EDK04><MWSBT>103.13</MWSBT></E1EDK04>",
                     "<E1EDK03><IDDAT>012</IDDAT><DATUM>20261005</DATUM></E1EDK03>",
                     "<E1EDP02><QUALF>001</QUALF><BELNR>4500000001</BELNR>"
                     "<ZEILE>00010</ZEILE></E1EDP02>",
                     "<E1EDP26><QUALF>003</QUALF><BETRG>1250.00</BETRG></E1EDP26>"):
            self.assertIn(said, idoc)
        for old in ("<SUMID>010</SUMID>", "<SUMID>205</SUMID>", "<IDDAT>026</IDDAT>",
                    "NETWR", "VGBEL"):
            self.assertNotIn(old, idoc)



def an_810(number, po, quantity, price="12.50"):
    """A supplier's invoice for one line, written by hand."""
    total = (Decimal(quantity) * Decimal(price) * 100).to_integral_value()
    return ("ST*810*0001~BIG*20261005*%s**%s~CUR*SE*USD~IT1*00010*%s*EA*%s**VP*WIDGET-001~"
            "TDS*%d~CTT*1~SE*7*0001~" % (number, po, quantity, price, total))


class MoreThanWasOrdered(unittest.TestCase):
    """#12: what is billed is held to the order, not only to the ship notice.

    The 856 is the supplier's own account of what it sent. A supplier that
    ships 150 against an order for 100 and bills 150 agrees with itself, and
    that was all the match asked.
    """

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.po_number = one_line_order(self.sap, "100")
        self.po = self.sap.purchase_order(self.po_number)

    def problems(self, check, number, quantity, shipped="1000"):
        check.shipped = {self.po_number: {"00010": Decimal(shipped)}}
        return check.problems(read_810(an_810(number, self.po_number, quantity)), self.po)

    def test_shipped_and_billed_over_the_order_is_blocked(self):
        check = InvoiceCheck(self.sap, EDI, "ACME")
        self.assertEqual(self.problems(check, "INV-A", "150", shipped="150"),
                         ["item 00010 bills 150, ordered 100"])

    def test_exactly_the_order_is_not(self):
        check = InvoiceCheck(self.sap, EDI, "ACME")
        self.assertEqual(self.problems(check, "INV-A", "100"), [])

    def test_no_tolerance_is_assumed(self):
        """A real order item may allow some; mock-sap's says nothing, so none."""
        check = InvoiceCheck(self.sap, EDI, "ACME")
        self.assertEqual(self.problems(check, "INV-A", "100.5"),
                         ["item 00010 bills 100.5, ordered 100"])

    def test_a_second_invoice_is_counted_with_the_first(self):
        """Each consignment is billed apart, so one invoice alone proves little."""
        self.assertTrue(send_order(self.sap, EDI, self.po_number, sender="ACME")["accepted"])
        check = InvoiceCheck(self.sap, EDI, "ACME")
        [first] = check.run()
        self.assertEqual(first["status"], "posted")          # 100 of 100, from mock-edi
        self.assertEqual(check.already_billed(self.po_number, "00010"), Decimal("100"))
        self.assertEqual(self.problems(check, "INV-B", "10"),
                         ["item 00010 bills 10, with 100 already billed, ordered 100"])

    def test_an_invoice_that_was_blocked_is_not_counted(self):
        check = InvoiceCheck(self.sap, EDI, "ACME")
        check.pending = [(read_810(an_810("INV-A", self.po_number, "60", price="99.00")), False)]
        check.shipped = {self.po_number: {"00010": Decimal("100")}}
        [blocked] = check.run()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(check.already_billed(self.po_number, "00010"), Decimal(0))

    def test_a_restarted_check_has_forgotten_and_one_that_asks_sap_has_not(self):
        """The limit of memory, stated, and the check that does not have it."""
        self.assertTrue(send_order(self.sap, EDI, self.po_number, sender="ACME")["accepted"])
        [first] = InvoiceCheck(self.sap, EDI, "ACME").run()
        self.assertEqual(first["status"], "posted")

        forgetful = InvoiceCheck(self.sap, EDI, "ACME")
        self.assertEqual(self.problems(forgetful, "INV-B", "10"), [])

        asks = DurableInvoiceCheck(self.sap, EDI, "ACME")
        self.assertEqual(asks.already_billed(self.po_number, "00010"), Decimal("100"))
        self.assertEqual(self.problems(asks, "INV-B", "10"),
                         ["item 00010 bills 10, with 100 already billed, ordered 100"])


class GoodsReceipts(unittest.TestCase):
    """#56: a shipment is received in SAP, and an invoice that names it bills
    that receipt. mock-sap 0.22.0."""

    # The supplier-invoice case's set-up and helpers, borrowed rather than
    # inherited, so its tests do not run twice.
    setUp, order, invoice_items = (SupplierInvoices.setUp, SupplierInvoices.order,
                                   SupplierInvoices.invoice_items)

    MATERIAL_ITEMS = ("/sap/opu/odata/sap/API_MATERIAL_DOCUMENT_SRV"
                      "/A_MaterialDocumentItem")

    def received(self, po):
        """SAP's goods receipt items for an order, with their headers'
        delivery notes."""
        rows = self.sap.request("GET", "%s?%s" % (self.MATERIAL_ITEMS, urllib.parse.urlencode(
            {"$filter": "PurchaseOrder eq '%s'" % po, "$expand": "to_MaterialDocumentHeader",
             "$format": "json"})))["d"]["results"]
        return [(row["to_MaterialDocumentHeader"]["ReferenceDocument"], row["PurchaseOrderItem"],
                 row["Material"], row["Plant"], Decimal(row["QuantityInEntryUnit"]),
                 row["EntryUnit"], row["GoodsMovementType"]) for row in rows]

    def notice(self):
        """The supplier's ship notice, peeked at: (po, shipment, lines)."""
        [doc] = control(EDI, "GET", "/_mock/mailbox?partner=ACME&kind=despatch&leave")
        from mockacme.invoice_check import read_856, shipment_number
        po, lines = read_856(doc["payload"])
        return po, shipment_number(doc["payload"]), lines

    def test_the_ship_notice_is_received_and_the_invoice_bills_the_receipt(self):
        po = self.order()
        _po, shipment, lines = self.notice()
        [result] = self.check.run()
        self.assertEqual(result["status"], "posted")
        [receipt] = self.check.receipts
        self.assertEqual(set(receipt), {"po", "shipment", "material_document"})
        self.assertEqual(self.received(po), [
            (shipment, item, material, "1010", lines[item], "PC", "101")
            for item, material in (("00010", "TG11"), ("00020", "TG12"))])
        # The invoice quoted the shipment, and SAP keeps the receipt on each item.
        items = self.invoice_items(result["supplier_invoice"])
        self.assertEqual({(i["ReferenceDocument"], i["ReferenceDocumentItem"]) for i in items},
                         {(receipt["material_document"], "0001"),
                          (receipt["material_document"], "0002")})

    def test_the_invoice_idoc_quotes_its_shipment_as_the_delivery_note(self):
        invoice = {"number": "INV-1", "po": "4500000001", "date": "20261025",
                   "lines": {"00010": (Decimal("1"), Decimal("12.50"))},
                   "total": Decimal("12.50"), "shipment": "SHP-1"}
        po = {"Supplier": "1000012"}
        self.assertIn("<E1EDP02><QUALF>016</QUALF><BELNR>SHP-1</BELNR></E1EDP02>"
                      "<E1EDP26>", invoic_idoc(invoice, po))
        self.assertNotIn("<QUALF>016</QUALF>", invoic_idoc(dict(invoice, shipment=""), po))

    def test_a_notice_read_again_is_not_received_again(self):
        po = self.order()
        self.check.run()
        notice = min(row["id"] for row in control(EDI, "GET", "/_mock/outbox")
                     if row["code"] == "856" and row["reference"] == po)
        control(EDI, "POST", "/_mock/outbox/%d/resend" % notice)
        self.assertEqual(self.check.run(), [])
        first, again = self.check.receipts
        self.assertEqual((again["material_document"], again["already"]),
                         (first["material_document"], True))
        self.assertEqual(len(self.received(po)), 2)         # two items, one receipt

    def test_received_apart_from_the_notice_the_invoice_waits_for_the_receipt(self):
        self.check = InvoiceCheck(self.sap, EDI, our_id="ACME", receive_on_notice=False)
        po = self.order()
        _po, shipment, lines = self.notice()
        [held] = self.check.run()
        self.assertEqual((held["status"], held["problems"]), ("held", [
            "invoice %s bills shipment %s, and its ship notice has arrived, and SAP holds "
            "no goods receipt for that shipment, so it was kept for the next run"
            % (held["invoice"], shipment)]))
        self.assertEqual((self.check.receipts, self.received(po)), ([], []))
        # The warehouse counts the widgets short by ten.
        counted = dict(lines, **{"00010": lines["00010"] - 10})
        self.assertIn("material_document", self.check.receive(po, shipment, counted))
        [blocked] = self.check.run()
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("item 00010 bills %s, received %s in shipment %s"
                      % (x12(lines["00010"]), x12(counted["00010"]), shipment),
                      blocked["problems"])

    def test_what_is_not_received(self):
        po = self.order()
        lines = {"00010": Decimal("1")}
        for shipment, why in (
                ("", "the ship notice gives the shipment no number (BSN02), so there is "
                     "no delivery note to receive it under"),
                ("S" * 17, "shipment %s is longer than the 16 characters a goods receipt "
                           "keeps of a delivery note, so it was not received" % ("S" * 17))):
            self.assertEqual(self.check.receive(po, shipment, lines),
                             {"po": po, "shipment": shipment, "problem": why})
        self.assertEqual(self.check.receive(po, "SHP-NONE", {"00099": Decimal("1")}), {
            "po": po, "shipment": "SHP-NONE", "problem": "shipment SHP-NONE received nothing "
            "that is on purchase order %s, so it was not received" % po})
        self.assertEqual(self.received(po), [])
        # A receipt of sixteen is taken, and an item not on the order is left
        # out of it and said.
        outcome = self.check.receive(po, "S" * 16, {"00010": Decimal("2"), "00099": Decimal("1")})
        self.assertEqual(outcome["problem"], "item 00099 of shipment %s is not on purchase "
                         "order %s, so it was not received" % ("S" * 16, po))
        self.assertEqual([row[:2] for row in self.received(po)], [("S" * 16, "00010")])
        # Nothing received of an item is no line of the receipt.
        self.check.receive(po, "SHP-ZERO", {"00010": Decimal("3"), "00020": Decimal("0")})
        self.assertEqual([row[:2] for row in self.received(po) if row[0] == "SHP-ZERO"],
                         [("SHP-ZERO", "00010")])

    def test_a_receipt_is_in_the_unit_the_order_is_in(self):
        po = self.sap.request("POST", PO_SERVICE + "/A_PurchaseOrder", {
            "PurchaseOrderType": "NB", "CompanyCode": "1710",
            "PurchasingOrganization": "1710", "PurchasingGroup": "001",
            "Supplier": "1000012", "DocumentCurrency": "USD",
            "to_PurchaseOrderItem": [
                {"Material": "TG11", "OrderQuantity": "12", "NetPriceAmount": "1.00",
                 "PurchaseOrderQuantityUnit": "EA", "Plant": "1010"}]})["d"]["PurchaseOrder"]
        self.check.receive(po, "SHP-EA", {"00010": Decimal("12")})
        self.assertEqual([row[5] for row in self.received(po)], ["EA"])

    def test_a_receipt_sap_refuses_is_said_and_not_tried_again(self):
        po = self.order()
        control(SAP, "POST", "/_mock/faults", {"match": "A_MaterialDocumentHeader",
                                               "method": "POST", "status": 400, "count": 1})
        [held] = self.check.run()
        self.assertEqual(held["status"], "held")
        self.assertEqual([r["problem"] for r in self.check.receipts],
                         ["SAP answered 400 to its goods receipt, so it was not received"])
        self.assertEqual(self.check.unreceived, [])

    def test_two_receipts_under_one_delivery_note_are_added_together(self):
        po = self.order()
        self.check.receive(po, "SHP-TWO", {"00010": Decimal("30")})
        self.sap.request("POST", "/sap/opu/odata/sap/API_MATERIAL_DOCUMENT_SRV"
                         "/A_MaterialDocumentHeader", {
                             "ReferenceDocument": "SHP-TWO", "to_MaterialDocumentItem": [{
                                 "Material": "TG11", "Plant": "1010", "PurchaseOrder": po,
                                 "PurchaseOrderItem": "00010",
                                 "QuantityInEntryUnit": "5", "EntryUnit": "PC"}]})
        receipt = self.check.receipt(po, "SHP-TWO")
        self.assertEqual((len(receipt["documents"]), receipt["items"]),
                         (2, {"00010": Decimal("35")}))
        self.assertIsNone(self.check.receipt("4500999999", "SHP-TWO"))
        self.assertIsNone(self.check.receipt(po, "SHP-O'NONE"))


class WhenTheMailboxCannotBeRead(unittest.TestCase):
    """#63: what is collected from the mailbox is kept, whatever the next
    request does, because collecting took it out."""

    setUp, order = SupplierInvoices.setUp, SupplierInvoices.order

    def mailbox_fails_once(self, kind):
        """The supplier's mailbox does not answer one request for this kind."""
        import mockacme.invoice_check as module
        real, state = module.edi, {"done": False}

        def edi(base, method, path, body=None):
            if "kind=%s" % kind in path and not state["done"]:
                state["done"] = True
                raise urllib.error.URLError("timed out")
            return real(base, method, path, body)
        return unittest.mock.patch.object(module, "edi", edi)

    def test_a_failed_invoice_read_loses_no_ship_notice(self):
        po = self.order()
        with self.mailbox_fails_once("invoice"):
            self.assertEqual(self.check.run(), [])
        self.assertEqual(self.check.unread, [
            "the supplier's mailbox did not give its invoice documents, so none was read "
            "this run: timed out"])
        # The notice was taken out of the mailbox and is not lost: recorded,
        # and received in SAP.
        [receipt] = self.check.receipts
        self.assertTrue(receipt["material_document"])
        self.assertEqual(len(self.check.notices), 1)
        self.assertEqual(control(EDI, "GET", "/_mock/mailbox?partner=ACME&kind=despatch&leave"),
                         [])
        # The invoice is still in the mailbox, and the next run posts it.
        [result] = self.check.run()
        self.assertEqual((result["po"], result["status"]), (po, "posted"))

    def test_a_failed_notice_read_leaves_the_invoices_in_the_mailbox_too(self):
        po = self.order()
        with self.mailbox_fails_once("despatch"):
            self.assertEqual(self.check.run(), [])
        self.assertEqual(self.check.unread, [
            "the supplier's mailbox did not give its despatch documents, so none was read "
            "this run: timed out"])
        self.assertEqual((self.check.receipts, self.check.pending), ([], []))
        self.assertEqual(len(control(EDI, "GET",
                                     "/_mock/mailbox?partner=ACME&kind=invoice&leave")), 1)
        [result] = self.check.run()
        self.assertEqual((result["po"], result["status"]), (po, "posted"))


def x12(quantity):
    return po_bridge.x12_quantity(quantity)


class ADocumentThatCannotBeRead(unittest.TestCase):
    """#78: a damaged 810 beside a good one. The supplier sends none, so the
    mailbox is given a damaged copy of the good one, first."""

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.check = InvoiceCheck(self.sap, EDI, our_id="ACME")
        self.po = one_line_order(self.sap, "100")
        self.assertTrue(send_order(self.sap, EDI, self.po, sender="ACME")["accepted"])

    def with_a_damaged_copy(self, damage, code="810"):
        real = self.check.collect

        def collect(kind, wanted):
            found = real(kind, wanted)
            if wanted == code and found:
                copy = dict(found[0], reference="DAMAGED",
                            payload=damage(found[0]["payload"]))
                found = [copy] + found
            return found
        return unittest.mock.patch.object(self.check, "collect", collect)

    def test_one_with_no_total_is_blocked_and_the_good_one_posted(self):
        """It raised KeyError: 'total' on every run, and the good one was never checked."""
        with self.with_a_damaged_copy(lambda p: re.sub(r"TDS\*[^~]*~\n?", "", p)):
            results = self.check.run()
        self.assertEqual([(r["invoice"], r["status"]) for r in results],
                         [("DAMAGED", "blocked"), (results[1]["invoice"], "posted")])
        self.assertIn("no TDS", results[0]["problems"][0])
        self.assertEqual(self.check.run(), [])

    def test_one_with_a_line_that_has_no_quantity_is_blocked_and_the_good_one_posted(self):
        """One run raised, and then both invoices were gone."""
        with self.with_a_damaged_copy(lambda p: re.sub(r"(IT1\*[^*~]*)\*[^*~]*", r"\1*", p)):
            results = self.check.run()
        self.assertEqual([r["status"] for r in results], ["blocked", "posted"])
        self.assertIn("not a number", results[0]["problems"][0])

    def test_a_quantity_decimal_reads_and_no_check_can_use_is_blocked(self):
        """Review of #78: NaN, Infinity and 1E+999999 passed the reader, and the
        check raised on every run."""
        for quantity in ("NaN", "Infinity", "1E+999999", "-sNaN"):
            with self.subTest(quantity=quantity):
                self.setUp()
                with self.with_a_damaged_copy(
                        lambda p: re.sub(r"(IT1\*[^*~]*)\*[^*~]*", r"\1*" + quantity, p)):
                    results = self.check.run()
                self.assertEqual([r["status"] for r in results], ["blocked", "posted"])
                self.assertIn("is not a quantity", results[0]["problems"][0])
                self.assertEqual((self.check.run(), self.check.pending), ([], []))

    def test_a_total_or_a_shipped_quantity_of_nan_is_not_read(self):
        for code, change in (
                ("810", lambda p: re.sub(r"TDS\*[^~]*~", "TDS*NaN~", p)),
                ("856", lambda p: re.sub(r"(SN1\*[^*~]*)\*[^*~]*", r"\1*NaN", p))):
            with self.subTest(code=code):
                self.setUp()
                with self.with_a_damaged_copy(change, code=code):
                    results = self.check.run()
                if code == "810":
                    self.assertEqual([r["status"] for r in results], ["blocked", "posted"])
                    self.assertIn("'NaN' is not", results[0]["problems"][0])
                else:
                    self.assertEqual([r["status"] for r in results], ["posted"])
                    self.assertIn("'NaN' is not", self.check.unread[0])

    def test_a_ship_notice_that_cannot_be_read_is_said_and_the_rest_go_on(self):
        with self.with_a_damaged_copy(lambda p: re.sub(r"(SN1\*[^*~]*)\*[^*~]*", r"\1*x", p),
                                      code="856"):
            results = self.check.run()
        self.assertEqual([r["status"] for r in results], ["posted"])
        self.assertIn("ship notice DAMAGED could not be read", self.check.unread[0])


class WhenSapCannotBeAsked(unittest.TestCase):
    """#13: an invoice taken out of the mailbox is kept until SAP has dealt with it."""

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.check = InvoiceCheck(self.sap, EDI, our_id="ACME")
        self.po = one_line_order(self.sap, "100")
        self.assertTrue(send_order(self.sap, EDI, self.po, sender="ACME")["accepted"])

    def sap_fails_once(self, method, match, count=1):
        control(SAP, "POST", "/_mock/faults", {
            "match": match, "method": method, "status": 503,
            "message": "No dialog work process available", "count": count})

    def refused_login(self, match, method="POST", status=401):
        control(SAP, "POST", "/_mock/faults", {
            "match": match, "method": method, "status": status,
            "message": "Logon failed"})

    def test_a_refused_login_loses_nothing_wherever_it_comes(self):
        """#110: a password that changed is no fault of the invoice's."""
        for method, match, status, said in (
                ("POST", "/sap/bc/idoc", 401, "waiting"),
                ("GET", "A_PurchaseOrder", 401, "waiting"),
                # The invoice waits because its shipment is not received.
                ("POST", "A_MaterialDocumentHeader", 401, "held"),
                ("POST", "/sap/bc/idoc", 403, "waiting"),
                ("POST", "/sap/bc/idoc", 408, "waiting"),
                ("POST", "/sap/bc/idoc", 429, "waiting")):
            with self.subTest(match=match, status=status):
                self.setUp()
                self.refused_login(match, method, status)
                for _run in range(2):           # for as long as it lasts
                    [result] = self.check.run()
                    self.assertEqual(result["status"], said, result)
                    self.assertIn("kept for the next run", result["problems"][0])
                self.assertIn(str(status), result["problems"][0] if said == "waiting"
                              else self.check.receipts[-1]["problem"])
                control(SAP, "DELETE", "/_mock/faults")
                [result] = self.check.run()
                self.assertEqual((result["status"], result["problems"]), ("posted", []))
                self.assertEqual(self.check.run(), [])
                self.assertEqual(len(self.posted_ones()), 1)

    def test_a_refusal_of_the_invoice_itself_is_final(self):
        self.refused_login("/sap/bc/idoc", status=400)
        [result] = self.check.run()
        self.assertEqual(result["status"], "not posted")
        self.assertEqual(self.check.run(), [])

    def invoice_idocs(self):
        return control(SAP, "GET", "/_mock/idocs?mestyp=INVOIC")["results"]

    def posted_ones(self):
        return [i for i in self.invoice_idocs() if i["status"] == "53"]

    def no_answer_once(self, method, match, deliver=False, after=0):
        """SAP's answer to one request is lost. With `deliver`, after SAP acted.
        With `after`, that many such requests are answered first."""
        real, state = self.sap.request, {"done": False, "let": after}

        def request(verb, path, body=None, content_type="application/json"):
            if verb == method and match in path and not state["done"]:
                if state["let"]:
                    state["let"] -= 1
                    return real(verb, path, body, content_type)
                state["done"] = True
                if deliver:
                    real(verb, path, body, content_type)
                # Raw, as urllib raises a time limit run out waiting for the
                # answer: a URLError is a request that never reached SAP (#98).
                raise TimeoutError("timed out")
            return real(verb, path, body, content_type)
        return unittest.mock.patch.object(self.sap, "request", request)

    def test_an_order_sap_cannot_show_is_asked_about_again(self):
        # Twice: the ship notice's goods receipt reads the order first.
        self.sap_fails_once("GET", "A_PurchaseOrder", count=2)
        [waiting] = self.check.run()
        self.assertEqual([r.get("problem") for r in self.check.receipts], [
            "SAP answered 503 to its goods receipt, so it was kept for the next run"])
        self.assertEqual(len(self.check.unreceived), 1)
        self.assertEqual(waiting["status"], "waiting")
        self.assertIn("answered 503 to reading purchase order %s" % self.po,
                      waiting["problems"][0])
        self.assertEqual(len(self.check.pending), 1)
        self.assertEqual(self.invoice_idocs(), [])

        [posted] = self.check.run()                 # SAP is back; the mailbox is empty
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(self.check.pending, [])
        self.assertEqual(self.check.unreceived, [])
        self.assertTrue(self.check.receipts[-1]["material_document"])
        self.assertEqual(len(self.posted_ones()), 1)

    def test_an_error_about_one_invoice_leaves_the_others_decided(self):
        """#75: it escaped `run`, and the invoice posted before it was checked
        again on the next run, found in SAP, and blocked."""
        from mockacme.procure_to_pay import DurableInvoiceCheck
        for durable, lookup in ((False, "A_MaterialDocumentHeader"),
                                (True, "A_SupplierInvoice")):
            for answered in (True, False):
                with self.subTest(durable=durable, answered=answered):
                    self.setUp()
                    if durable:
                        self.check = DurableInvoiceCheck(self.sap, EDI, our_id="ACME")
                    other = one_line_order(self.sap, "100")
                    self.assertTrue(send_order(self.sap, EDI, other, sender="ACME",
                                               control=2)["accepted"])
                    real, asked = self.check.problems, []

                    def problems(invoice, po):
                        asked.append(invoice["number"])
                        if len(asked) == 2:         # SAP is asked about the second
                            if answered:
                                self.sap_fails_once("GET", lookup)
                                self.sap.request("GET", "/sap/opu/odata/sap/%s" % lookup)
                            raise urllib.error.URLError("timed out")
                        return real(invoice, po)

                    with unittest.mock.patch.object(self.check, "problems", problems):
                        first, second = self.check.run()
                    self.assertEqual((first["status"], second["status"]),
                                     ("posted", "waiting"))
                    self.assertIn("answered 503" if answered else "did not answer",
                                  second["problems"][0])
                    self.assertEqual([i["number"] for i, _ in self.check.pending],
                                     [second["invoice"]])
                    [again] = self.check.run()
                    self.assertEqual((again["invoice"], again["status"]),
                                     (second["invoice"], "posted"))
                    self.assertEqual(len(self.posted_ones()), 2)

    def test_whatever_stops_a_run_leaves_the_decided_ones_off_the_list(self):
        other = one_line_order(self.sap, "100")
        self.assertTrue(send_order(self.sap, EDI, other, sender="ACME",
                                   control=2)["accepted"])
        real, seen = self.check.check_one, []

        def check_one(invoice, unanswered):
            seen.append(invoice["number"])
            if len(seen) == 2:
                raise RuntimeError("stopped")
            return real(invoice, unanswered)

        with unittest.mock.patch.object(self.check, "check_one", check_one):
            with self.assertRaises(RuntimeError):
                self.check.run()
        self.assertEqual([i["number"] for i, _ in self.check.pending], [seen[1]])
        self.assertEqual([r["status"] for _, r in self.check.decided], ["posted"])
        self.assertEqual([r["status"] for r in self.check.run()], ["posted"])

    def token_expires_once(self, method, match):
        control(SAP, "POST", "/_mock/faults", {
            "match": match, "method": method, "scenario": "csrf", "count": 1})

    def test_an_expired_token_is_fetched_again_for_the_invoice_idoc(self):
        """#80: it was "not posted", and the invoice was gone."""
        self.token_expires_once("POST", "/sap/bc/idoc")
        [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted", posted)
        self.assertEqual(len(self.posted_ones()), 1)

    def test_an_expired_token_is_fetched_again_for_the_goods_receipt(self):
        """#80: the receipt was never posted, and the invoice held for ever."""
        self.token_expires_once("POST", "A_MaterialDocumentHeader")
        [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted", posted)

    def test_a_403_that_is_not_about_the_token_is_not_sent_again_at_once(self):
        """Only a token is put right by asking again. Anything else about the
        login takes a person, so the invoice waits for the next run (#110)."""
        control(SAP, "POST", "/_mock/faults", {"match": "/sap/bc/idoc", "method": "POST",
                                               "status": 403, "count": 1})
        [refused] = self.check.run()
        self.assertEqual(refused["status"], "waiting", refused)
        self.assertIn("403", refused["problems"][0])
        self.assertEqual(self.posted_ones(), [])

    def test_an_idoc_sap_would_not_take_is_sent_again(self):
        self.sap_fails_once("POST", "/sap/bc/idoc")
        [waiting] = self.check.run()
        self.assertEqual(waiting["status"], "waiting")
        self.assertIn("answered 503 to the invoice IDoc", waiting["problems"][0])
        [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(len(self.posted_ones()), 1)
        self.assertEqual(self.check.run(), [], "and it is not kept after that")

    def test_no_answer_about_the_order_is_asked_again(self):
        # After the one the ship notice's goods receipt reads.
        with self.no_answer_once("GET", "A_PurchaseOrder", after=1):
            [waiting] = self.check.run()
            self.assertEqual(waiting["status"], "waiting")
            self.assertIn("did not answer about purchase order", waiting["problems"][0])
            [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted")

    def test_no_answer_to_the_idoc_is_not_sent_again_by_a_check_that_cannot_ask(self):
        """It may have arrived, and SAP takes a second copy without complaint."""
        with self.no_answer_once("POST", "/sap/bc/idoc", deliver=True):
            [waiting] = self.check.run()
            self.assertEqual(waiting["status"], "waiting")
            self.assertIn("did not answer the invoice IDoc", waiting["problems"][0])
            [blocked] = self.check.run()
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("may hold it already; it was not sent again", blocked["problems"][0])
        self.assertEqual(self.check.pending, [], "said once, and left to a person")
        self.assertEqual(len(self.posted_ones()), 1, "SAP had taken it: one, not two")

    def test_a_check_that_asks_sap_finds_it_there_and_does_not_send_it_again(self):
        self.check = DurableInvoiceCheck(self.sap, EDI, our_id="ACME")
        with self.no_answer_once("POST", "/sap/bc/idoc", deliver=True):
            self.assertEqual(self.check.run()[0]["status"], "waiting")
            [blocked] = self.check.run()
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("is already in SAP", blocked["problems"][0])
        self.assertEqual(len(self.posted_ones()), 1)

    def gateway_answers_once(self, status, deliver):
        """A gateway answers `status` for one invoice IDoc: after SAP took
        it, with `deliver`."""
        real, state = self.sap.request, {"done": False}

        def request(verb, path, body=None, content_type="application/json"):
            if verb == "POST" and "/sap/bc/idoc" in path and not state["done"]:
                state["done"] = True
                if deliver:
                    real(verb, path, body, content_type)
                raise urllib.error.HTTPError(path, status, "Gateway", {}, io.BytesIO(b""))
            return real(verb, path, body, content_type)
        return unittest.mock.patch.object(self.sap, "request", request)

    def test_a_gateway_that_gave_up_is_no_answer_to_the_idoc(self):
        """#98: a 502 or 504 was taken as SAP holding nothing, and a second
        copy of an invoice SAP had posted was sent."""
        for status in (502, 504):
            for durable, said in ((False, "may hold it already; it was not sent again"),
                                  (True, "is already in SAP")):
                with self.subTest(status=status, durable=durable):
                    self.setUp()
                    if durable:
                        self.check = DurableInvoiceCheck(self.sap, EDI, our_id="ACME")
                    with self.gateway_answers_once(status, deliver=True):
                        [waiting] = self.check.run()
                        self.assertEqual(waiting["status"], "waiting")
                        self.assertIn("SAP's gateway answered %d to the invoice IDoc, so "
                                      "SAP may have it" % status, waiting["problems"][0])
                        [blocked] = self.check.run()
                    self.assertEqual(blocked["status"], "blocked")
                    self.assertIn(said, blocked["problems"][0])
                    self.assertEqual(len(self.posted_ones()), 1, "one, not two")

    def test_an_idoc_whose_new_token_could_not_be_fetched_is_sent_again(self):
        """Review of #115: the token expired at the IDoc, and the fetch of a
        new one failed. SAP never had the IDoc, and the next run blocked it
        as one SAP may hold, and nothing was posted."""
        failures = {
            502: urllib.error.HTTPError("token", 502, "Bad Gateway", {}, io.BytesIO(b"")),
            504: urllib.error.HTTPError("token", 504, "Gateway", {}, io.BytesIO(b"")),
            "refused": urllib.error.URLError(ConnectionRefusedError("refused")),
            "timeout": TimeoutError("timed out"),
            401: urllib.error.HTTPError("token", 401, "Unauthorized", {}, io.BytesIO(b"")),
            503: urllib.error.HTTPError("token", 503, "Unavailable", {}, io.BytesIO(b"")),
        }
        for how, failure in failures.items():
            with self.subTest(how=how):
                self.setUp()
                control(SAP, "POST", "/_mock/faults", {
                    "match": "/sap/bc/idoc", "method": "POST", "scenario": "csrf",
                    "count": 1})
                real, fetched = self.sap._fetch_token, []

                def fetch():
                    fetched.append(1)
                    if len(fetched) == 1:   # the new one, after the IDoc's 403
                        raise failure
                    return real()
                with unittest.mock.patch.object(self.sap, "_fetch_token", fetch):
                    [waiting] = self.check.run()
                    self.assertEqual(waiting["status"], "waiting", waiting)
                    [posted] = self.check.run()
                self.assertEqual(posted["status"], "posted", posted)
                self.assertEqual((len(fetched), len(self.posted_ones())), (2, 1))

    def test_an_idoc_sap_refused_the_connection_for_is_sent_again(self):
        """Refused: it never reached SAP, so nothing of it is there to find."""
        real, state = self.sap.request, {"done": False}

        def request(verb, path, body=None, content_type="application/json"):
            if verb == "POST" and "/sap/bc/idoc" in path and not state["done"]:
                state["done"] = True
                raise urllib.error.URLError(ConnectionRefusedError("refused"))
            return real(verb, path, body, content_type)
        with unittest.mock.patch.object(self.sap, "request", request):
            [waiting] = self.check.run()
            self.assertIn("did not reach SAP", waiting["problems"][0])
            [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(len(self.posted_ones()), 1)

    def test_a_check_that_asks_sap_sends_it_again_after_a_gateway_when_sap_had_none(self):
        self.check = DurableInvoiceCheck(self.sap, EDI, our_id="ACME")
        with self.gateway_answers_once(504, deliver=False):
            self.assertEqual(self.check.run()[0]["status"], "waiting")
            [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(len(self.posted_ones()), 1)

    def test_a_check_that_asks_sap_sends_it_again_when_it_never_arrived(self):
        self.check = DurableInvoiceCheck(self.sap, EDI, our_id="ACME")
        with self.no_answer_once("POST", "/sap/bc/idoc", deliver=False):
            self.assertEqual(self.check.run()[0]["status"], "waiting")
            [posted] = self.check.run()
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(len(self.posted_ones()), 1)

    def test_an_order_sap_does_not_have_is_blocked_and_the_rest_carry_on(self):
        """One invoice SAP cannot place must not take the others down with it."""
        self.check.pending = [(read_810(an_810("INV-X", "4599999999", "1")), False)]
        results = {r["invoice"]: r for r in self.check.run()}
        self.assertEqual(results["INV-X"]["status"], "blocked")
        self.assertIn("answered 404 to reading purchase order 4599999999",
                      results["INV-X"]["problems"][0])
        [other] = [r for number, r in results.items() if number != "INV-X"]
        self.assertEqual(other["status"], "posted")
        self.assertEqual(self.check.pending, [])

    def test_the_ship_notice_is_still_there_for_the_second_try(self):
        self.sap_fails_once("GET", "A_PurchaseOrder")
        self.check.run()
        self.assertEqual(self.check.shipped[self.po], {"00010": Decimal("100")})


if __name__ == "__main__":
    unittest.main()
