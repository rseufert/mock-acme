"""Integration tests for po_bridge, against mock-sap and mock-edi.

    python3 -m unittest -v tests.test_po_bridge

`tests/__init__.py` starts the mocks, and says how to point the tests at
mocks that are already running.

The walkthrough: https://rickseufert.com/blog/2026/09/24/testing-an-sap-to-edi-integration
"""
import contextlib
import json
import os
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

from mockacme import net
from tests.test_order_to_cash import closed_port
from mockacme.po_bridge import PO_SERVICE, BadState, Bridge, Sap

SAP = os.environ.get("SAP_URL", "http://127.0.0.1:8000")
EDI = os.environ.get("EDI_URL", "http://127.0.0.1:8080")


def control(base, method, path, body=None):
    """Talk to a mock's /_mock control plane."""
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as response:
        return json.loads(response.read() or "null")


class PurchaseOrderToSupplier(unittest.TestCase):

    def setUp(self):
        control(SAP, "POST", "/_mock/reset")
        control(EDI, "POST", "/_mock/reset")
        self.sap = Sap(SAP)
        self.bridge = Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI")
        # a fresh PO in SAP: 100 blue widgets and 40 brackets
        self.po = self.sap.request("POST", PO_SERVICE + "/A_PurchaseOrder", {
            "PurchaseOrderType": "NB", "CompanyCode": "1710",
            "PurchasingOrganization": "1710", "PurchasingGroup": "001",
            "Supplier": "1000012", "DocumentCurrency": "USD",
            "to_PurchaseOrderItem": [
                {"Material": "TG11", "OrderQuantity": "100", "NetPriceAmount": "12.50",
                 "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"},
                {"Material": "TG12", "OrderQuantity": "40", "NetPriceAmount": "4.15",
                 "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"},
            ]})["d"]["PurchaseOrder"]

    def another_order(self, price="12.50"):
        return self.sap.request("POST", PO_SERVICE + "/A_PurchaseOrder", {
            "PurchaseOrderType": "NB", "CompanyCode": "1710",
            "PurchasingOrganization": "1710", "PurchasingGroup": "001",
            "Supplier": "1000012", "DocumentCurrency": "USD",
            "to_PurchaseOrderItem": [
                {"Material": "TG11", "OrderQuantity": "10", "NetPriceAmount": price,
                 "PurchaseOrderQuantityUnit": "PC", "Plant": "1010"}]})["d"]["PurchaseOrder"]

    def supplier_behaves(self, behaviour):
        control(EDI, "PATCH", "/_mock/partners/ACME", {"behaviour": behaviour})

    def ordrsp_idocs(self):
        return control(SAP, "GET", "/_mock/idocs?mestyp=ORDRSP")["results"]

    def test_supplier_confirms_everything(self):
        summary = self.bridge.send(self.po)
        self.assertTrue(summary["accepted"])
        self.assertEqual(summary["transactionSets"][0]["findings"], [])

        result = self.bridge.receive()[self.po]
        self.assertEqual(result["lines"], {"00010": ("confirmed", 100.0),
                                           "00020": ("confirmed", 40.0)})
        self.assertEqual(result["exceptions"], [])
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_short_shipment_is_raised_as_an_exception(self):
        self.supplier_behaves("short-ship")
        self.bridge.send(self.po)

        result = self.bridge.receive()[self.po]
        self.assertNotEqual(result["exceptions"], [])
        for item in result["exceptions"]:
            status, quantity = result["lines"][item]
            self.assertEqual(status, "short")
            self.assertLess(quantity, {"00010": 100, "00020": 40}[item])

    def test_rejected_line_reaches_sap(self):
        self.supplier_behaves("reject-line")
        self.bridge.send(self.po)

        result = self.bridge.receive()[self.po]
        rejected = [i for i, (status, _) in result["lines"].items() if status == "rejected"]
        self.assertEqual(len(rejected), 1)
        # the IDoc SAP received says so too (E1EDP01 ACTION 003)
        idoc = control(SAP, "GET", "/sap/bc/idoc/" + result["idoc"])
        self.assertIn("<POSEX>%s</POSEX><ACTION>003</ACTION>" % rejected[0], idoc["payload"])

    def test_silent_supplier_leaves_nothing_to_post(self):
        self.supplier_behaves("no-ack")
        self.bridge.send(self.po)

        self.assertEqual(self.bridge.receive(), {})
        self.assertEqual(self.ordrsp_idocs(), [])

    def test_a_line_status_it_does_not_know_holds_that_order_and_the_rest_go_on(self):
        """#77: a disputed price, `ACK*IP`, raised KeyError on every run, and no
        later order was confirmed either."""
        disputed = self.another_order(price="12.40")    # the supplier sells at 12.50
        self.bridge.send(disputed)
        self.bridge.send(self.po)
        results = self.bridge.receive()
        self.assertEqual((results[self.po]["posted"], results[self.po]["exceptions"]),
                         (True, []))
        held = results[disputed]
        self.assertEqual((held["posted"], held["idoc"], held["exceptions"]),
                         (False, None, ["00010"]))
        self.assertIn("item 00010 is IP", held["problems"][0])
        self.assertEqual(len(self.ordrsp_idocs()), 1)
        self.assertEqual([h["document"]["reference"] for h in self.bridge.held], [disputed])
        self.assertEqual(self.bridge.receive(), {}, "held, and not tried again")

    def test_an_ordrsp_sap_did_not_post_is_not_reported_as_confirmed(self):
        """#77: filed in status 51, it was reported confirmed with no exceptions."""
        control(SAP, "POST", "/_mock/idoc-posting", {
            "mestyp": "ORDRSP", "status": "51", "message": "Order is locked", "count": 1})
        self.bridge.send(self.po)
        result = self.bridge.receive()[self.po]
        self.assertEqual(result["posted"], False)
        self.assertTrue(result["idoc"])
        self.assertIn("status 51", result["problems"][0])
        self.assertIn("Order is locked", result["problems"][0])
        self.assertEqual(len(self.bridge.held), 1)
        self.assertEqual(self.bridge.receive(), {}, "SAP has it: not sent again")
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_a_restarted_bridge_goes_on_from_its_control_number_and_its_855s(self):
        """#77: a new Bridge started at 000000001 again, and the supplier
        refused its next order as one it had seen."""
        state = os.path.join(tempfile.mkdtemp(), "bridge.json")
        self.addCleanup(lambda: os.path.exists(state) and os.remove(state))
        first = Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI", state=state)
        self.assertTrue(first.send(self.po)["accepted"])
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 503, "count": 1})
        # collected, and SAP was down
        self.assertTrue(first.receive()[self.po]["waiting"])

        again = Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI", state=state)
        self.assertEqual((again.control, len(again.pending)), (1, 1))
        later = self.another_order()
        self.assertTrue(again.send(later)["accepted"])
        results = again.receive()
        self.assertEqual(sorted(results), sorted([self.po, later]))
        self.assertTrue(all(r["posted"] for r in results.values()))
        with open(state, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle),
                             {"version": 1, "control": 2, "pending": [], "held": []})

    def state_file(self):
        state = os.path.join(tempfile.mkdtemp(), "bridge.json")
        self.addCleanup(lambda: os.path.exists(state) and os.remove(state))
        return state

    def test_an_855_sap_has_is_not_sent_again_after_a_failure_on_the_next(self):
        """Review of #77: SAP posted the first ORDRSP, the second request had
        no answer, and the next run, from the file, posted both again."""
        state = self.state_file()
        bridge = Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI", state=state)
        later = self.another_order()
        bridge.send(self.po)
        bridge.send(later)
        real, posts = self.sap.request, []

        def request(method, path, body=None, content_type="application/json"):
            if method == "POST" and path == "/sap/bc/idoc":
                posts.append(path)
                if len(posts) == 2:
                    raise TimeoutError("timed out")     # sent, and no answer
            return real(method, path, body, content_type)
        with unittest.mock.patch.object(self.sap, "request", request):
            results = bridge.receive()
        # #98: no answer to what was sent is held, since SAP may have it,
        # where it stopped the run and the next one sent it again.
        self.assertEqual((results[self.po]["posted"], results[later]["posted"]),
                         (True, False))
        again = Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI", state=state)
        self.assertEqual((len(again.pending), len(again.held)), (0, 1))
        self.assertEqual(again.receive(), {})
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_a_state_file_not_as_written_is_refused_by_name(self):
        state = self.state_file()
        for text in ('{"version": 2, "control": 1, "pending": [], "held": []}', "", "{}",
                     "[]", '{"version": 1, "control": "7", "pending": [], "held": []}',
                     '{"version": 1, "control": 7, "pending": [1], "held": []}'):
            with self.subTest(text=text):
                with open(state, "w", encoding="utf-8") as handle:
                    handle.write(text)
                with self.assertRaises(BadState) as refused:
                    Bridge(self.sap, EDI, our_id="ACME", supplier_id="MOCKEDI", state=state)
                self.assertIn(state, str(refused.exception))

    def test_an_expired_token_is_fetched_again(self):
        """#80: the confirmation waited for the next run."""
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "scenario": "csrf", "count": 1})
        self.bridge.send(self.po)
        self.assertIn(self.po, self.bridge.receive())
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_sap_outage_does_not_lose_the_confirmation(self):
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 503,
            "message": "No dialog work process available", "count": 1})
        self.bridge.send(self.po)

        waiting = self.bridge.receive()[self.po]         # SAP was down
        self.assertEqual((waiting["posted"], waiting["waiting"]), (False, True))
        self.assertIn("SAP answered 503", waiting["problems"][0])
        self.assertIn("No dialog work process available", waiting["problems"][0])
        self.assertEqual(len(self.bridge.pending), 1)   # but we kept the 855
        self.assertEqual(self.bridge.held, [])

        result = self.bridge.receive()                  # next run: SAP is back
        self.assertEqual((result[self.po]["posted"], result[self.po]["waiting"]),
                         (True, False))
        self.assertEqual(self.bridge.pending, [])
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_an_ordrsp_sap_refuses_is_held_and_not_sent_again(self):
        """#100: a 400 was taken for an outage, and the 855 sent on every run."""
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 400,
            "message": "Segment E1EDK01 is missing", "count": 1})
        later = self.another_order()
        self.bridge.send(self.po)
        self.bridge.send(later)
        results = self.bridge.receive()
        held = results[self.po]
        self.assertEqual((held["posted"], held["waiting"], held["idoc"]), (False, False, None))
        self.assertIn("SAP refused the ORDRSP with 400", held["problems"][0])
        self.assertIn("Segment E1EDK01 is missing", held["problems"][0])
        self.assertTrue(results[later]["posted"], "and the next order goes on")
        self.assertEqual(([h["document"]["reference"] for h in self.bridge.held],
                          self.bridge.pending), ([self.po], []))
        self.assertEqual(self.bridge.receive(), {}, "held, and not sent again")
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_a_refused_login_waits_and_is_not_held(self):
        """Review of #108: a 401 says nothing of the 855, and held it for good."""
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 401,
            "message": "Logon failed", "count": 1})
        self.bridge.send(self.po)
        waiting = self.bridge.receive()[self.po]
        self.assertEqual((waiting["posted"], waiting["waiting"]), (False, True))
        self.assertIn("SAP answered 401", waiting["problems"][0])
        self.assertEqual((len(self.bridge.pending), self.bridge.held), (1, []))
        self.assertTrue(self.bridge.receive()[self.po]["posted"], "sent again, and taken")
        self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_a_later_855_waits_behind_an_earlier_one_for_the_order(self):
        """Review of #108: the first got a 503, the second posted, and the
        first was sent after it, so SAP ended on the supplier's older word."""
        self.bridge.send(self.po)
        self.supplier_behaves("short-ship")
        self.bridge.send(self.po)
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 503, "count": 1})
        result = self.bridge.receive()[self.po]
        self.assertTrue(result["waiting"])
        self.assertIn("behind an earlier 855", result["problems"][0])
        self.assertEqual((len(self.bridge.pending), self.ordrsp_idocs()), (2, []))
        result = self.bridge.receive()[self.po]
        self.assertEqual((result["posted"], result["earlier"][0]["posted"]), (True, True))
        self.assertEqual(result["earlier"][0]["exceptions"], [])
        self.assertNotEqual(result["exceptions"], [], "the later, short one is last")
        idocs = sorted(self.ordrsp_idocs(), key=lambda i: i["docnum"])
        self.assertEqual(len(idocs), 2)
        self.assertEqual(idocs[-1]["docnum"], result["idoc"])

    def test_an_ordrsp_sap_took_without_answering_in_time_is_not_sent_again(self):
        """#98: the time ran out after SAP had it, the run stopped, and the
        next run confirmed the order a second time."""
        later = self.another_order()
        self.bridge.send(self.po)
        self.bridge.send(later)
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "scenario": "slow", "count": 1})
        with unittest.mock.patch.object(net, "TIMEOUT", 0.5):
            results = self.bridge.receive()
        held = results[self.po]
        self.assertEqual((held["posted"], held["waiting"]), (False, False))
        self.assertIn("SAP did not answer the ORDRSP, so SAP may have it", held["problems"][0])
        self.assertTrue(results[later]["posted"], "and the run goes on")
        time.sleep(3.5)                 # SAP finishes the slow one
        self.assertEqual(self.bridge.receive(), {}, "held, and not sent again")
        self.assertEqual(len(self.ordrsp_idocs()), 2, "one for each order")

    def test_an_ordrsp_that_never_reached_sap_waits_and_is_sent_next_run(self):
        """Review of #114: SAP switched off held every 855 for good, as one
        SAP might have, though nothing reached it."""
        later = self.another_order()
        self.bridge.send(self.po)
        self.bridge.send(later)
        self.bridge.sap = Sap(closed_port())
        results = self.bridge.receive()
        for po in (self.po, later):
            self.assertEqual((results[po]["posted"], results[po]["waiting"]), (False, True))
            self.assertIn("did not reach SAP", results[po]["problems"][0])
        self.assertEqual((len(self.bridge.pending), self.bridge.held), (2, []))
        self.bridge.sap = self.sap
        self.assertTrue(all(r["posted"] for r in self.bridge.receive().values()))
        self.assertEqual(len(self.ordrsp_idocs()), 2)

    def test_a_token_that_could_not_be_fetched_waits(self):
        """Review of #114: the write is never sent, whatever the fetch got."""
        for how in ("504", "timeout"):
            with self.subTest(how=how):
                self.setUp()
                self.bridge.send(self.po)
                if how == "504":
                    control(SAP, "POST", "/_mock/faults", {
                        "match": PO_SERVICE + "/", "method": "GET", "status": 504,
                        "message": "Gateway Time-out", "count": 1})
                    patch = contextlib.nullcontext()
                else:
                    patch = unittest.mock.patch.object(
                        self.sap, "_fetch_token", side_effect=TimeoutError("timed out"))
                self.sap.token = None
                with patch:
                    waiting = self.bridge.receive()[self.po]
                self.assertEqual((waiting["posted"], waiting["waiting"]), (False, True))
                self.assertEqual((len(self.bridge.pending), self.bridge.held), (1, []))
                self.assertTrue(self.bridge.receive()[self.po]["posted"])
                self.assertEqual(len(self.ordrsp_idocs()), 1)

    def test_a_gateway_that_gave_up_is_no_answer(self):
        control(SAP, "POST", "/_mock/faults", {
            "match": "/sap/bc/idoc", "method": "POST", "status": 504,
            "message": "Gateway Time-out", "count": 1})
        self.bridge.send(self.po)
        held = self.bridge.receive()[self.po]
        self.assertEqual((held["posted"], held["waiting"]), (False, False))
        self.assertIn("SAP's gateway answered 504 to the ORDRSP, so SAP may have it",
                      held["problems"][0])
        self.assertEqual((self.bridge.pending, len(self.bridge.held)), ([], 1))

    def test_two_855s_for_one_order_leave_both_results(self):
        """#100: the second overwrote the first in the results."""
        self.bridge.send(self.po)
        self.supplier_behaves("short-ship")
        self.bridge.send(self.po)
        result = self.bridge.receive()[self.po]
        self.assertEqual(len(self.ordrsp_idocs()), 2, "both are sent to SAP")
        [first] = result["earlier"]
        self.assertEqual((first["exceptions"], first["posted"]), ([], True))
        self.assertNotEqual(result["exceptions"], [])
        self.assertNotEqual(first["idoc"], result["idoc"])
        self.assertNotIn("earlier", first)


if __name__ == "__main__":
    unittest.main()
