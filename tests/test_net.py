"""#81: every request has a time limit, so a system that takes the connection
and says nothing does not stop the program for good. Nothing here needs the
mocks: the silent system is a socket in the test."""
import datetime
import socket
import threading
import time
import unittest
import unittest.mock
import urllib.error

from mockacme import net
from mockacme.bank_messages import NO_ANSWER, call
from mockacme.invoice_check import InvoiceCheck
from mockacme.invoice_check import Sap as CheckSap
from mockacme.payment_run import PaymentRun, SapSession
from mockacme.po_bridge import Sap as BridgeSap

LIMIT = 0.5         # seconds, the time limit for these tests
ENOUGH = 10         # seconds: far longer than the limit, far shorter than for ever


class ASystemThatSaysNothing(unittest.TestCase):
    def setUp(self):
        self.listening = socket.socket()
        self.listening.bind(("127.0.0.1", 0))
        self.listening.listen(16)
        self.addCleanup(self.listening.close)
        self.held = []
        threading.Thread(target=self.hold, daemon=True).start()
        self.silent = "http://127.0.0.1:%d" % self.listening.getsockname()[1]
        limit = unittest.mock.patch.object(net, "TIMEOUT", LIMIT)
        limit.start()
        self.addCleanup(limit.stop)

    def hold(self):
        """Take every connection, read nothing, answer nothing."""
        while True:
            try:
                taken, _ = self.listening.accept()
            except OSError:
                return
            self.held.append(taken)
            self.addCleanup(taken.close)

    def ends(self, what, *raising):
        """Run `what`; it must end, by answering or by raising one of `raising`,
        well before ENOUGH. What it answered, or None."""
        started = time.monotonic()
        try:
            return what()
        except raising:
            return None
        finally:
            self.assertLess(time.monotonic() - started, ENOUGH)

    def test_a_bank_call_is_no_answer(self):
        status, said = self.ends(lambda: call(self.silent, "GET", "/statements"))
        self.assertEqual(status, NO_ANSWER, said)

    def test_each_sap_session_raises(self):
        for name, ask in (
                ("invoice_check read", lambda: CheckSap(self.silent).request("GET", "/x")),
                ("invoice_check write", lambda: CheckSap(self.silent).request("POST", "/x", {})),
                ("po_bridge write", lambda: BridgeSap(self.silent).request("POST", "/x", {})),
                ("payment_run write",
                 lambda: SapSession(self.silent).write("POST", "/x", "{}", "application/json"))):
            with self.subTest(name):
                with self.assertRaises(OSError):
                    self.ends(ask)

    def test_an_invoice_check_whose_mailbox_says_nothing_ends(self):
        check = InvoiceCheck(CheckSap(self.silent), self.silent, our_id="ACME")
        self.ends(check.run, OSError)

    def test_a_payment_run_whose_systems_say_nothing_ends(self):
        run = PaymentRun(self.silent, self.silent, "ACME")
        self.ends(lambda: run.run(datetime.date(2026, 10, 2), "R1"), OSError)


class AnExpiredToken(unittest.TestCase):
    """#80, without the mocks: which answers are an expired token."""

    def refused(self, code, said):
        headers = {"x-csrf-token": said} if said is not None else {}
        return urllib.error.HTTPError("http://sap/x", code, "Forbidden", headers, None)

    def test_only_403_with_required(self):
        self.assertTrue(net.token_expired(self.refused(403, "Required")))
        self.assertTrue(net.token_expired(self.refused(403, " required ")))
        for code, said in ((403, None), (403, "abc"), (401, "Required"), (500, "Required")):
            with self.subTest(code=code, said=said):
                self.assertFalse(net.token_expired(self.refused(code, said)))


if __name__ == "__main__":
    unittest.main()
