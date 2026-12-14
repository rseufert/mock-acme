"""What mock-acme writes is dated by the clock it is given (#72).

    python3 -m unittest -v tests.test_clock

The documents are taken as they are sent. The day is one nobody runs these
tests on, so a date taken from the computer shows.
"""
import datetime
import re
import unittest
import unittest.mock

from mockacme import invoice_check, pay_invoices, payment_run, remittance
from mockacme.pay_invoices import PayInvoices
from mockacme.po_bridge import Bridge
from mockacme.procure_to_pay import ProcureToPay
from tests import test_pay_invoices, test_procure_to_pay
from tests.test_procure_to_pay import ACME, BANK, EDI, SAP

UTC = datetime.timezone.utc
PINNED = datetime.datetime(2031, 2, 3, 4, 5, 6, 789, tzinfo=UTC)
CREATED = re.compile(r"<CreDtTm>([^<]*)</CreDtTm>")


def dated(x12):
    """An interchange's dates: ISA's, GS's, and BEG's where it has one."""
    rows = {row[0]: row for row in (line.split("*") for line in x12.split("~\n"))}
    return (rows["ISA"][9:11], rows["GS"][4:6], rows.get("BEG", [""])[-1])


def recorded(module, name, body):
    """`module.name`, doing what it does, and keeping what was sent by it."""
    real, sent = getattr(module, name), []

    def call(*arguments, **named):
        if len(arguments) > body and arguments[body]:
            sent.append(arguments[body])
        return real(*arguments, **named)
    return unittest.mock.patch.object(module, name, call), sent


class OnePurchaseOnOneClock(unittest.TestCase):
    # Borrowed, neither inherited nor imported by name, so that its tests do not
    # run twice.
    _case = test_procure_to_pay.TestTheSupplierIsTold
    (purchase, a_cleared_purchase, pay_what_is_due, bank_today, advance_bank_to, advise,
     supplier_clock_reaches, middleware, day_after_settlement, open_items) = (
        _case.purchase, _case.a_cleared_purchase, _case.pay_what_is_due, _case.bank_today,
        _case.advance_bank_to, _case.advise, _case.supplier_clock_reaches, _case.middleware,
        _case.day_after_settlement, _case.open_items)

    def taken(self, now):
        """A purchase from its order to the supplier being told, on this clock:
        the 850, the payment file and the 820."""
        self._case.setUp(self)
        self.p2p = ProcureToPay(SAP, EDI, BANK, our_id="ACME", company=ACME, now=now)
        orders, order = recorded(invoice_check, "edi", 3)
        payments, payment = recorded(payment_run, "call", 3)
        with orders, payments:
            _approved, run = self.a_cleared_purchase()
        self.supplier_clock_reaches(self.bank_today())
        [told] = self.advise(run)
        return order[0], payment[0], told["interchange"]

    def test_the_850_the_payment_file_and_the_820_are_dated_by_it(self):
        order, payment, advice = self.taken(lambda: PINNED)
        on = (["310203", "0405"], ["20310203", "0405"])
        self.assertEqual(dated(order), on + ("20310203",))
        self.assertEqual(CREATED.findall(payment), ["2031-02-03T04:05:06+00:00"])
        self.assertEqual(dated(advice), on + ("",))

    def test_the_clock_is_read_for_each_so_it_can_be_moved(self):
        hours = iter(range(1, 99))
        order, payment, advice = self.taken(
            lambda: PINNED + datetime.timedelta(hours=next(hours)))
        self.assertEqual([dated(order)[0][1], CREATED.findall(payment)[0][11:16],
                          dated(advice)[0][1]], ["0505", "06:05", "0705"])

    def test_with_none_given_it_is_the_present_in_utc(self):
        before = datetime.datetime.now(UTC).replace(microsecond=0)
        order, payment, advice = self.taken(None)
        after = datetime.datetime.now(UTC)
        minute = before.replace(second=0)
        for interchange in (order, advice):
            at = datetime.datetime.strptime("".join(dated(interchange)[1]),
                                            "%Y%m%d%H%M").replace(tzinfo=UTC)
            self.assertTrue(minute <= at <= after, at)
        at = datetime.datetime.fromisoformat(CREATED.findall(payment)[0])
        self.assertTrue(before <= at <= after, at)


class TheOthersOnTheirOwn(unittest.TestCase):
    """No mock: what each would send."""

    def test_the_bridges_850(self):
        order = {"PurchaseOrder": "4500000001", "DocumentCurrency": "USD",
                 "to_PurchaseOrderItem": {"results": []}}
        bridge = Bridge(unittest.mock.Mock(**{"purchase_order.return_value": order}),
                        "http://edi", "ACME", "MOCKEDI", now=lambda: PINNED)
        with unittest.mock.patch.object(bridge, "_edi") as sent:
            bridge.send("4500000001")
        self.assertEqual(dated(sent.call_args[0][2]),
                         (["310203", "0405"], ["20310203", "0405"], "20310203"))

    def pays(self, due, **how):
        """What PayInvoices sends for one invoice: (created, execution date)."""
        run = PayInvoices("http://edi", "http://bank", test_pay_invoices.ACME,
                          {"MOCKEDI": dict(test_pay_invoices.SUPPLIER)}, now=lambda: PINNED)
        run.ledger["MOCKEDI/I1"] = {"status": "open", "problem": "", "invoice": dict(
            supplier="MOCKEDI", supplier_name="S", number="I1", po_number="P1", currency="EUR",
            total="10.00", invoiced_on=due.isoformat(), terms_days=0)}
        with unittest.mock.patch.object(pay_invoices, "call", return_value=(202, b"")) as sent:
            run.pay(**how)
        xml = sent.call_args[0][3]
        return CREATED.findall(xml)[0], re.findall(r"<Dt>([^<]*)</Dt>", xml)

    def test_pay_invoices_file_and_the_day_it_calls_today(self):
        past = datetime.date(2031, 1, 1)
        self.assertEqual(self.pays(past), ("2031-02-03T04:05:06+00:00", ["2031-02-03"]))
        # A day it is told is the day, whatever the clock says.
        self.assertEqual(self.pays(past, today=datetime.date(2031, 2, 10)),
                         ("2031-02-03T04:05:06+00:00", ["2031-02-10"]))

    def test_an_820_made_by_hand(self):
        advice = {"total": 1, "settles": "20310203", "trace": "T", "currency": "EUR",
                  "payee": "P", "invoices": []}
        self.assertEqual(dated(remittance.advice_820(advice, "ACME", now=PINNED))[1],
                         ["20310203", "0405"])


if __name__ == "__main__":
    unittest.main()
