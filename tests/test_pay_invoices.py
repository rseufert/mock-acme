"""Integration tests for pay_invoices, against mock-edi and mock-bank.

    python3 -m unittest -v tests.test_pay_invoices

`tests/__init__.py` starts the mocks, and says how to point the tests at
mocks that are already running.
"""
import copy
import datetime
import json
import os
import unittest
import unittest.mock
import urllib.request
from xml.etree import ElementTree as ET

import tests
from mockacme import pay_invoices
from mockacme.bank_messages import NO_ANSWER
from mockacme.pay_invoices import PayInvoices, call

EDI = os.environ.get("EDI_URL", "http://127.0.0.1:8080")
BANK = os.environ.get("BANK_URL", "http://127.0.0.1:8090")

ACME = {"id": "ACME", "name": "ACME Corporation",
        "iban": "NL41MOCK0000000001", "bic": "MOCKNL2A"}
# The supplier is mock-edi itself. Its account is at a bank mock-bank does
# not hold, so paying it is an ordinary transfer that settles.
SUPPLIER = {"name": "Mock EDI Supply Co", "iban": "NL03MOCK0000000006",
            "bic": "MOCKNL2A"}
# INITECH's account, which mock-bank holds and has closed: the stale bank
# details a vendor master is never short of.
CLOSED = {"name": "Mock EDI Supply Co", "iban": "NL84MOCK0000000003",
          "bic": "MOCKNL2A"}


def control(base, method, path, body=None):
    """Talk to a mock's /_mock control plane."""
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as response:
        return json.loads(response.read() or "null")


def orders(po_number, quantity=12):
    """An EDIFACT ORDERS from ACME for control panels at 89.00, in euros."""
    today = datetime.date.today().strftime("%Y%m%d")
    return "\n".join([
        "UNA:+.? '",
        "UNB+UNOC:3+ACME:14+MOCKEDI:ZZ+%s:0900+%s'" % (today[2:], po_number[-4:]),
        "UNH+1+ORDERS:D:96A:UN'",
        "BGM+220+%s+9'" % po_number,
        "DTM+137:%s:102'" % today,
        "NAD+BY+ACME::9++ACME Corporation'",
        "CUX+2:EUR:9'",
        "LIN+1++PANEL-A4:VP'",
        "QTY+21:%d:PCE'" % quantity,
        "PRI+AAA:89.00'",
        "UNS+S'",
        "CNT+2:1'",
        "UNT+11+1'",
        "UNZ+1+%s'" % po_number[-4:],
    ])


class Paying:
    """Everything reset, ACME trading EDIFACT, and the helpers the tests use."""

    def setUp(self):
        control(EDI, "POST", "/_mock/reset")
        control(BANK, "POST", "/_mock/reset")
        # ACME trades EDIFACT in euros here, so its invoices can be paid
        # by SEPA transfer from its account at mock-bank.
        control(EDI, "PATCH", "/_mock/partners/ACME",
                {"dialect": "EDIFACT", "version": "D:96A:UN", "qualifier": "14"})
        self.run_ = PayInvoices(EDI, BANK, ACME, {"MOCKEDI": dict(SUPPLIER)})

    # -- helpers ------------------------------------------------------------

    def supplier_behaves(self, behaviour):
        control(EDI, "PATCH", "/_mock/partners/ACME", {"behaviour": behaviour})

    def bank_behaves(self, **changes):
        control(BANK, "PATCH", "/_mock/accounts/ACME", changes)

    def invoiced(self, *po_numbers):
        """Order from the supplier and let it answer, up to the INVOIC."""
        for po_number in po_numbers:
            status, raw = call(EDI, "POST", "/edi", orders(po_number),
                               "application/edifact")
            self.assertEqual(status, 200, raw)
            self.assertTrue(json.loads(raw)["accepted"], raw)
        control(EDI, "POST", "/_mock/advance?all")
        return self.run_.collect()

    def balance(self):
        return control(BANK, "GET", "/_mock/accounts/ACME")["balance"]

    def settle(self):
        """Move bank time past every scheduled payment and its statement."""
        latest = max(datetime.date.fromisoformat(r["settles_on"])
                     for r in self.run_.ledger.values() if r["settles_on"])
        # Four days past: the settlement day's statement is issued when that
        # business day ends, and a Friday's is not issued until Monday.
        control(BANK, "POST", "/_mock/advance?to=%s"
                % (latest + datetime.timedelta(days=4)).isoformat())

    def statuses(self):
        return {key: (r["status"], r["problem"]) for key, r in self.run_.ledger.items()}



class PayingSupplierInvoices(Paying, unittest.TestCase):


    def test_accepted_is_scheduled_and_the_statement_makes_it_paid(self):
        collected = self.invoiced("PO-7001")
        [key] = collected["new"]
        record = self.run_.ledger[key]
        due = (datetime.date.fromisoformat(record["invoice"]["invoiced_on"])
               + datetime.timedelta(days=record["invoice"]["terms_days"]))
        before = self.balance()

        sent = self.run_.pay()
        self.assertEqual([f["http_status"] for f in sent["files"]], [202])
        self.assertEqual(sent["payments"], [key])
        self.run_.reconcile()
        # The bank accepted it. It has not paid it: the money leaves on the
        # due date, and until a statement shows it the invoice is open to
        # anyone who asks whether it was paid.
        self.assertEqual(self.statuses()[key], ("scheduled", ""))
        self.assertEqual(record["settles_on"], due.isoformat())
        self.assertEqual(self.balance(), before)

        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)   # 12 x 89.00, in cents

    def test_closed_supplier_account_leaves_the_invoice_open(self):
        self.run_.vendors["MOCKEDI"] = dict(CLOSED)
        [key] = self.invoiced("PO-7002")["new"]
        before = self.balance()

        self.run_.pay()
        self.run_.reconcile()
        status, problem = self.statuses()[key]
        self.assertEqual(status, "open")
        self.assertTrue(problem.startswith("AC04"), problem)

        # Held, not retried: paying it again would bounce again.
        self.assertEqual(self.run_.pay()["payments"], [])
        self.settle_nothing_and_check(before)

    def settle_nothing_and_check(self, before):
        control(BANK, "POST", "/_mock/advance?days=45")
        self.run_.reconcile()
        self.assertEqual(self.balance(), before)

    def test_an_invoice_sent_twice_is_paid_once(self):
        self.supplier_behaves("duplicate-invoice")
        collected = self.invoiced("PO-7003")
        self.assertEqual((len(collected["new"]), collected["duplicates"]),
                         (1, collected["new"]))
        before = self.balance()

        self.assertEqual(len(self.run_.pay()["payments"]), 1)
        self.run_.reconcile()
        self.settle()
        self.run_.reconcile()
        self.assertEqual(before - self.balance(), 106800)

    def test_a_run_retried_after_a_crash_does_not_pay_twice(self):
        [key] = self.invoiced("PO-7004")["new"]
        before = self.balance()
        # The ledger as it was before the run. The run sends the file and
        # even reads the bank's acceptance, then dies before any of it is
        # saved - so the acceptance has been collected, and is gone.
        saved = copy.deepcopy(self.run_.ledger)
        first = self.run_.pay()
        self.run_.reconcile()

        # Something else emptied the mailbox, too.
        control(BANK, "GET", "/_mock/mailbox")
        self.run_.ledger = saved
        second = self.run_.pay()
        # The same payment makes the same MsgId, so the bank knows it.
        [first], [second] = first["files"], second["files"]
        self.assertEqual(second["msg_id"], first["msg_id"])
        self.assertEqual((first["http_status"], second["http_status"]), (202, 422))

        # All that is left in the mailbox is the copy's group-level DUPL.
        # It is about the copy, not the payments: they stay submitted, and
        # are not reopened for someone to pay again by hand.
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("submitted", ""))
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)

    def test_a_run_retried_the_next_day_does_not_pay_twice(self):
        [key] = self.invoiced("PO-7010")["new"]
        # Overdue, so the day it would be paid is the day of the run.
        self.run_.ledger[key]["invoice"]["terms_days"] = -60
        before = self.balance()
        saved = copy.deepcopy(self.run_.ledger)
        today = datetime.date.fromisoformat(
            control(BANK, "GET", "/_mock/state")["clock"]["date"])
        self.run_.pay(today)
        self.run_.reconcile()

        self.run_.ledger = saved
        tomorrow = self.run_.pay(today + datetime.timedelta(days=1))
        self.assertEqual([f["http_status"] for f in tomorrow["files"]], [422])
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)

    def test_a_run_retried_with_one_more_invoice_pays_each_once(self):
        [first] = self.invoiced("PO-7011")["new"]
        before = self.balance()
        saved = copy.deepcopy(self.run_.ledger)
        self.run_.pay()
        self.run_.reconcile()

        self.run_.ledger = saved
        [second] = self.invoiced("PO-7012")["new"]
        self.assertEqual({f["payment"]: f["http_status"] for f in self.run_.pay()["files"]},
                         {first: 422, second: 202})
        self.run_.reconcile()
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses(), {first: ("paid", ""), second: ("paid", "")})
        self.assertEqual(before - self.balance(), 2 * 106800)

    def test_a_bank_that_is_down_is_sent_the_file_again(self):
        [key] = self.invoiced("PO-7013")["new"]
        before = self.balance()
        self.run_.bank = "http://127.0.0.1:1"
        self.assertEqual(self.run_.pay()["payments"], [])
        status, problem = self.statuses()[key]
        self.assertEqual(status, "unanswered")
        self.assertIn("the next run sends it again", problem)

        self.run_.bank = BANK
        self.assertEqual(self.run_.pay()["payments"], [key])
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("scheduled", ""))
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)

    def test_an_answer_that_was_lost_is_read_from_the_mailbox(self):
        # The bank took the file and the answer never came back.
        [key] = self.invoiced("PO-7014")["new"]

        def loses_the_answer(*request):
            call(*request)
            return NO_ANSWER, b"timed out"

        with unittest.mock.patch.object(pay_invoices, "call", loses_the_answer):
            self.run_.pay()
        self.assertEqual(self.statuses()[key][0], "unanswered")
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("scheduled", ""))
        self.assertEqual(self.run_.pay()["files"], [])

    def test_a_refused_invoice_can_be_paid_once_it_is_put_right(self):
        # The same invoice, and a new payment: not a duplicate of the refused one.
        self.run_.vendors["MOCKEDI"] = dict(CLOSED)
        [key] = self.invoiced("PO-7015")["new"]
        self.run_.pay()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key][0], "open")

        self.run_.vendors["MOCKEDI"] = dict(SUPPLIER)
        self.run_.ledger[key]["problem"] = ""
        self.assertEqual([f["http_status"] for f in self.run_.pay()["files"]], [202])
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("scheduled", ""))

    def test_a_ledger_put_back_from_before_the_next_payment_finds_it_paid(self):
        """#87: the old ledger knew only the refused file, and the bank's
        messages about the payment after it were passed over."""
        self.run_.vendors["MOCKEDI"] = dict(CLOSED)
        [key] = self.invoiced("PO-7023")["new"]
        self.run_.pay()
        self.run_.reconcile()
        self.assertTrue(self.statuses()[key][1].startswith("AC04"))
        saved = copy.deepcopy(self.run_.ledger)

        self.run_.vendors["MOCKEDI"] = dict(SUPPLIER)
        self.run_.ledger[key]["problem"] = ""
        before = self.balance()
        self.assertEqual(self.run_.pay()["payments"], [key])
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))

        self.run_.ledger = saved
        self.assertEqual(self.run_.pay()["files"], [], "held, so nothing is sent")
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(self.run_.pay()["files"], [])
        self.assertEqual(before - self.balance(), 106800, "paid once")

    def test_insufficient_funds_leaves_invoices_open(self):
        self.bank_behaves(behaviour="insufficient-funds", balance=50000)
        keys = self.invoiced("PO-7005", "PO-7006")["new"]

        self.run_.pay()
        self.run_.reconcile()
        for key in keys:
            status, problem = self.statuses()[key]
            self.assertEqual(status, "open")
            self.assertTrue(problem.startswith("AM04"), problem)
        self.settle_nothing_and_check(50000)

    def test_a_returned_payment_reopens_the_invoice(self):
        # Paid, on the statement, and then sent back by the supplier's bank
        # three business days later: account closed, from their side.
        self.bank_behaves(behaviour="return-later",
                          parameters={"days": 3, "reason": "AC04"})
        [key] = self.invoiced("PO-7008")["new"]
        before = self.balance()

        self.run_.pay()
        self.run_.reconcile()
        # To the day after it settled, and no further: the return is three
        # business days behind it and must not have happened yet.
        number = self.run_.ledger[key]["invoice"]["number"]
        settled = control(BANK, "GET", "/_mock/payments/%s" % number)
        day = datetime.date.fromisoformat(settled["settlement_date"])
        control(BANK, "POST", "/_mock/advance?to=%s"
                % (day + datetime.timedelta(days=1)).isoformat())
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key][0], "paid")

        control(BANK, "POST", "/_mock/advance?days=7")
        self.run_.reconcile()
        status, problem = self.statuses()[key]
        self.assertEqual(status, "open")
        self.assertTrue(problem.startswith("returned on ") and problem.endswith("AC04"),
                        problem)
        self.assertEqual(self.balance(), before)
        # Held, not paid again into the account that just sent it back.
        self.assertEqual(self.run_.pay()["payments"], [])

    def test_a_return_read_twice_is_one_return(self):
        # A bank, or a folder of its files, can hand over a statement again.
        self.bank_behaves(behaviour="return-later",
                          parameters={"days": 3, "reason": "AC04"})
        [key] = self.invoiced("PO-7016")["new"]
        self.run_.pay()
        self.run_.reconcile()
        self.settle()
        control(BANK, "POST", "/_mock/advance?days=7")
        self.run_.reconcile()
        first = copy.deepcopy(self.run_.ledger[key])
        self.assertTrue(first["problem"].startswith("returned on "), first)
        self.run_.reconcile()
        self.assertEqual(self.run_.ledger[key], first)
        self.assertEqual(first["refusals"], 1)

    def read_and_not_saved(self):
        """Reconcile, and lose the ledger it was written in."""
        saved = copy.deepcopy(self.run_.ledger)
        self.run_.reconcile()
        read, self.run_.ledger = self.run_.ledger, saved
        self.assertNotEqual(read, saved)
        self.run_.reconcile()
        self.assertEqual(self.run_.ledger, read)

    def test_what_a_run_read_and_did_not_save_is_read_again(self):
        # #84: refused, accepted, paid and returned, each read by a run that
        # then crashed. The mailbox was emptied by it, and nobody ever knew.
        self.run_.vendors["MOCKEDI"] = dict(CLOSED)
        [refused] = self.invoiced("PO-7017")["new"]
        self.run_.pay()
        self.read_and_not_saved()
        self.assertTrue(self.statuses()[refused][1].startswith("AC04"), self.statuses())

        self.run_.vendors["MOCKEDI"] = dict(SUPPLIER)
        self.bank_behaves(behaviour="return-later",
                          parameters={"days": 3, "reason": "AC04"})
        [key] = self.invoiced("PO-7018")["new"]
        self.run_.pay()
        self.read_and_not_saved()
        self.assertEqual(self.statuses()[key], ("scheduled", ""))
        number = self.run_.ledger[key]["invoice"]["number"]
        settled = datetime.date.fromisoformat(
            control(BANK, "GET", "/_mock/payments/%s" % number)["settlement_date"])
        control(BANK, "POST", "/_mock/advance?to=%s" % (settled + datetime.timedelta(days=1)))
        self.read_and_not_saved()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        control(BANK, "POST", "/_mock/advance?days=7")
        self.read_and_not_saved()
        self.assertTrue(self.statuses()[key][1].startswith("returned on "), self.statuses())

    def test_a_payment_after_a_return_is_not_undone_by_the_old_messages(self):
        # Everything about the first payment is read again with the second's.
        self.bank_behaves(behaviour="return-later",
                          parameters={"days": 3, "reason": "AC04"})
        [key] = self.invoiced("PO-7019")["new"]
        self.run_.pay()
        self.settle()
        control(BANK, "POST", "/_mock/advance?days=7")
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key][0], "open")

        self.bank_behaves(behaviour="accept")
        self.run_.ledger[key]["problem"] = ""
        today = datetime.date.fromisoformat(
            control(BANK, "GET", "/_mock/state")["clock"]["date"])
        before = self.balance()
        self.assertEqual(self.run_.pay(today)["payments"], [key])
        self.run_.reconcile()
        # This second payment is made 41 days after the real date, at
        # midnight bank time. On a business day the bank books it at once and
        # the camt.054 makes it `notified`; on a weekend it waits and is
        # `scheduled`. Either is the second payment going ahead, which is what
        # the old messages must not undo. Asserting `scheduled` alone failed
        # whenever the real date was Tuesday to Saturday.
        self.assertIn(self.statuses()[key], [("scheduled", ""), ("notified", "")])
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)

    def test_an_invoice_twice_in_one_message_is_reported_once(self):
        self.invoiced("PO-7021")
        status, raw = call(EDI, "GET", "/_mock/mailbox?partner=ACME&kind=invoice&leave")
        [message] = json.loads(raw)
        # The same UNH..UNT a second time in the same interchange.
        payload = message["payload"]
        one = payload[payload.index("UNH"):payload.index("UNZ")]
        message["payload"] = payload.replace(one, one + one)
        self.run_.ledger = {}
        with unittest.mock.patch.object(pay_invoices, "call", return_value=(
                status, json.dumps([message]).encode())):
            collected = self.run_.collect()
            [key] = collected["new"]
            self.assertEqual(collected["duplicates"], [key])
            self.assertEqual(self.run_.collect(), {"new": [], "duplicates": []})

    def test_invoices_a_run_collected_and_did_not_save_are_collected_again(self):
        self.supplier_behaves("duplicate-invoice")
        first = self.invoiced("PO-7020")
        self.run_.ledger = {}
        self.assertEqual(self.run_.collect(), first)
        # Read once more with the ledger kept, there is nothing new in them.
        self.assertEqual(self.run_.collect(), {"new": [], "duplicates": []})

    def test_a_payment_missing_from_the_statement_is_not_paid(self):
        self.bank_behaves(behaviour="statement-gap")
        [key] = self.invoiced("PO-7007")["new"]

        self.run_.pay()
        self.run_.reconcile()
        self.settle()
        self.run_.reconcile()
        # The camt.054 said the money left; the camt.053 does not show it.
        # The statement is the bank's record, so this is not paid, and it
        # says why rather than sitting quietly in "notified".
        status, problem = self.statuses()[key]
        self.assertEqual(status, "notified")
        self.assertIn("not on the statement", problem)



class ABankThatForgetsWhatItRefused(Paying, unittest.TestCase):
    """#88: mock-bank started with `--allow-duplicates` takes a file sent
    again under the MsgId of one it refused. Its refusal and its acceptance
    are both in the mailbox, and the later is the one that counts."""

    @classmethod
    def setUpClass(cls):
        cls.forgetful = tests.another("mockbank", ["--clock", tests.BANK_CLOCK,
                                                   "--allow-duplicates"])

    def setUp(self):
        here = unittest.mock.patch(__name__ + ".BANK", self.forgetful)
        here.start()
        self.addCleanup(here.stop)
        super().setUp()

    def test_a_run_restarted_after_a_refusal_does_not_pay_twice(self):
        [key] = self.invoiced("PO-7088")["new"]
        before = self.balance()
        saved = copy.deepcopy(self.run_.ledger)
        self.run_.vendors["MOCKEDI"] = dict(CLOSED)
        self.run_.pay()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key][0], "open")

        # The account put right, and the ledger from before the refusal put
        # back, as after a crash: the same payment, so the same MsgId.
        self.run_.vendors["MOCKEDI"] = dict(SUPPLIER)
        self.run_.ledger = saved
        self.assertEqual([f["http_status"] for f in self.run_.pay()["files"]], [202])
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("scheduled", ""))

        self.run_.ledger[key]["problem"] = ""
        self.assertEqual(self.run_.pay()["files"], [])
        self.settle()
        self.run_.reconcile()
        self.assertEqual(self.statuses()[key], ("paid", ""))
        self.assertEqual(before - self.balance(), 106800)

    def report(self, msg_id, group_status, *payments):
        """A pain.002 about one file: its group status, and each payment as
        (EndToEndId, TxSts, reason code)."""
        transactions = "".join(
            "<TxInfAndSts><OrgnlEndToEndId>%s</OrgnlEndToEndId><TxSts>%s</TxSts>%s"
            "</TxInfAndSts>" % (number, status, "<StsRsnInf><Rsn><Cd>%s</Cd></Rsn>"
                                "<AddtlInf>said</AddtlInf></StsRsnInf>" % reason
                                if reason else "")
            for number, status, reason in payments)
        group_reason = ("<StsRsnInf><Rsn><Cd>FF01</Cd></Rsn></StsRsnInf>"
                        if group_status == "RJCT" and not payments else "")
        return ET.fromstring(
            "<Document xmlns='urn:iso:std:iso:20022:tech:xsd:pain.002.001.10'>"
            "<CstmrPmtStsRpt><GrpHdr/><OrgnlGrpInfAndSts><OrgnlMsgId>%s</OrgnlMsgId>"
            "<GrpSts>%s</GrpSts>%s</OrgnlGrpInfAndSts><OrgnlPmtInfAndSts>%s"
            "</OrgnlPmtInfAndSts></CstmrPmtStsRpt></Document>"
            % (msg_id, group_status, group_reason, transactions))[0]

    def test_the_bank_s_later_word_counts_when_read_together(self):
        """Each order of two reports, read in one reconcile and then in two."""
        [key] = self.invoiced("PO-7089")["new"]
        self.run_.pay()
        record = self.run_.ledger[key]
        msg_id, number = record["msg_id"], record["invoice"]["number"]
        accepted = ("ACPT", "ACCP", "")
        refused = ("RJCT", "RJCT", "AC04")
        for first, second, expected in (
                (refused, accepted, "scheduled"),
                (accepted, refused, "open"),             # refused when it was to settle
                (accepted, ("PDNG", "PDNG", ""), "scheduled"),
                (refused, ("PDNG", "PDNG", ""), "open"),
                (accepted, ("ACPT", "", ""), "scheduled"),
                (accepted, "file rejected", "scheduled"),  # about another copy
                ("file rejected", accepted, "scheduled"),
                (refused, "file rejected", "open")):
            for together in (True, False):
                with self.subTest(first=first, second=second, together=together):
                    record.update(status="submitted", problem="")
                    reports = [self.report(msg_id, "RJCT") if word == "file rejected"
                               else self.report(msg_id, word[0], (number, word[1], word[2]))
                               for word in (first, second)]
                    if together:
                        said = {}
                        for report in reports:
                            self.run_.read_status_report(report, said)
                        self.run_.apply_statuses(said)
                    else:
                        for report in reports:
                            self.run_.read_status_report(report)
                    # Read apart, a refusal has reopened the invoice before the
                    # acceptance came, as on main. `reconcile` reads the whole
                    # mailbox each time, so once the acceptance is there the
                    # two are read together, and that is the answer that holds.
                    if not together and second == accepted and first != accepted:
                        expected_here = "open"
                    else:
                        expected_here = expected
                    self.assertEqual(record["status"], expected_here, record["problem"])
                    if (first, second) == (accepted, refused):
                        self.assertIn("after the bank had accepted it", record["problem"])

if __name__ == "__main__":
    unittest.main()
