"""po_bridge: send SAP purchase orders to a supplier over X12, and bring
the supplier's answer back into SAP.

    SAP PO (OData)  ->  850  ->  supplier
    SAP  <-  ORDRSP IDoc  <-  855  <-  supplier

An example of the code mock-edi exists to test, with mock-sap
(https://github.com/rseufert/mock-sap) standing in for SAP. The tests are in
tests/test_po_bridge.py.  invoice_check.py, beside this file, is the other half of
the same integration: the 856 and 810 that follow, checked against the
purchase order before the invoice is posted.
"""
import datetime
import http.cookiejar
import json
import os
import urllib.error
import urllib.request
from decimal import Decimal

from . import net

PO_SERVICE = "/sap/opu/odata/sap/API_PURCHASEORDER_PROCESS_SRV"

# SAP material -> the supplier's part number (in SAP this lives in the
# purchasing info record; here it is a dict)
SUPPLIER_PART = {"TG11": "WIDGET-001", "TG12": "BRKT-050", "TG14": "GEAR-100"}

# 855 ACK01 line status -> what we tell SAP
ACK_STATUS = {"IA": "confirmed", "IQ": "short", "IR": "rejected"}
# What we tell SAP -> the ORDRSP item's ACTION
ACTION = {"confirmed": "000", "short": "002", "rejected": "003"}


class Sap:
    """Just enough of an OData/IDoc client: a session, a CSRF token."""

    def __init__(self, base):
        self.base = base
        jar = http.cookiejar.CookieJar()
        self.http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.token = None

    def request(self, method, path, body=None, content_type="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body.encode() if body is not None else None
        for last in (False, True):
            headers = {"Accept": "application/json"}
            if method != "GET":
                if self.token is None:
                    try:
                        self.token = self._fetch_token()
                    except (urllib.error.URLError, OSError) as error:
                        # The write was never sent, whatever the fetch got.
                        raise NotSent(error)
                headers["X-CSRF-Token"] = self.token
                headers["Content-Type"] = content_type
            req = urllib.request.Request(self.base + path, data, headers, method=method)
            try:
                with self.http.open(req, timeout=net.TIMEOUT) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as error:
                if last or method == "GET" or not net.token_expired(error):
                    raise
                # The token expired: SAP did nothing. A new one, and once more (#80).
                error.close()
                self.token = None

    def _fetch_token(self):
        req = urllib.request.Request(self.base + PO_SERVICE + "/",
                                     headers={"X-CSRF-Token": "Fetch"})
        with self.http.open(req, timeout=net.TIMEOUT) as response:
            return response.headers["X-CSRF-Token"]

    def purchase_order(self, number):
        path = "%s/A_PurchaseOrder('%s')?$expand=to_PurchaseOrderItem" % (PO_SERVICE, number)
        return self.request("GET", path)["d"]


def x12_quantity(raw):
    """An SAP quantity as an X12 decimal: all of it, and no more than it needs.

    SAP answers `2.500` and `100.000`. X12's `R` type writes the decimal point
    only when there is a fraction, so those are `2.5` and `100`. This was `%d`
    of a float, which sent an order for 2.5 as an order for 2: the supplier
    confirmed, shipped and billed 2, every document agreed with every other,
    and nothing downstream could notice (#8).
    """
    quantity = Decimal(str(raw))
    # `f`, because `str` writes 1E+2 for a hundred however it was arrived at.
    if quantity == quantity.to_integral_value():
        return format(quantity.quantize(Decimal(1)), "f")
    return format(quantity.normalize(), "f")


def build_850(po, sender, receiver, control, now=None):
    """Map an SAP purchase order onto an X12 004010 850."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    items = po["to_PurchaseOrderItem"]["results"]
    body = ["ST*850*0001",
            "BEG*00*SA*%s**%s" % (po["PurchaseOrder"], now.strftime("%Y%m%d")),
            "CUR*BY*%s" % po["DocumentCurrency"]]
    for item in items:
        # PO101 carries the SAP item number, so the 855 can be matched back
        body.append("PO1*%s*%s*EA*%s**VP*%s" % (
            item["PurchaseOrderItem"], x12_quantity(item["OrderQuantity"]),
            item["NetPriceAmount"], SUPPLIER_PART[item["Material"]]))
    body.append("CTT*%d" % len(items))
    body.append("SE*%d*0001" % (len(body) + 1))
    isa = "ISA*00*%-10s*00*%-10s*ZZ*%-15s*ZZ*%-15s*%s*%s*U*00401*%09d*0*T*>" % (
        "", "", sender, receiver, now.strftime("%y%m%d"), now.strftime("%H%M"), control)
    gs = "GS*PO*%s*%s*%s*%s*%d*X*004010" % (
        sender, receiver, now.strftime("%Y%m%d"), now.strftime("%H%M"), control)
    trailer = ["GE*1*%d" % control, "IEA*1*%09d" % control]
    return "~\n".join([isa, gs] + body + trailer) + "~\n"


def parse_855(payload):
    """Read an 855 into {sap_item: (status, quantity)}."""
    lines, current = {}, None
    for segment in payload.replace("\n", "").split("~"):
        fields = segment.split("*")
        if fields[0] == "PO1":
            current = fields[1]
        elif fields[0] == "ACK" and current:
            lines[current] = (ACK_STATUS.get(fields[1], fields[1]),
                              float(fields[2] or 0))
    return lines


def ordrsp_idoc(po_number, lines):
    """The supplier's confirmation, as the ORDRSP IDoc SAP expects."""
    items = "".join(
        "<E1EDP01><POSEX>%s</POSEX><ACTION>%s</ACTION><MENGE>%.3f</MENGE></E1EDP01>"
        % (item, ACTION[status], qty)
        for item, (status, qty) in sorted(lines.items()))
    return ("<ORDERS05><IDOC BEGIN=\"1\"><EDI_DC40 SEGMENT=\"1\">"
            "<IDOCTYP>ORDERS05</IDOCTYP><MESTYP>ORDRSP</MESTYP><DIRECT>2</DIRECT>"
            "</EDI_DC40><E1EDK01 SEGMENT=\"1\"><BELNR>%s</BELNR></E1EDK01>%s"
            "</IDOC></ORDERS05>" % (po_number, items))


class BadState(ValueError):
    """A bridge's state file that cannot be what this wrote."""


class NotSent(urllib.error.URLError):
    """A write that was never sent: the CSRF token it needs could not be
    fetched. `reason` is what the fetch got (#98)."""


def report(results, po_number, result):
    """Put an order's result in `results`. One already there, from an 855
    for the same order earlier in the run, goes in this one's `earlier`
    rather than being lost (#100)."""
    before = results.get(po_number)
    if before is not None:
        result["earlier"] = before.pop("earlier", []) + [before]
    results[po_number] = result


def _said(error):
    """What SAP said with an HTTP error, short, for a person to read."""
    try:
        text = error.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        text = ""
    finally:
        error.close()
    try:
        text = json.loads(text)["error"]["message"]["value"]
    except (ValueError, KeyError, TypeError):
        pass
    return " ".join(str(text).split())[:300] or error.reason


def read_state(path):
    """(control, pending, held) from a bridge's state file, or `BadState`
    naming the file. One that is damaged, or from a later version, is not
    taken as a start from 1, which would send control numbers the supplier
    has seen."""
    try:
        with open(path, encoding="utf-8") as handle:
            kept = json.load(handle)
    except ValueError as unread:
        raise BadState("%s is not a bridge's state: %s" % (path, unread))
    if not isinstance(kept, dict) or kept.get("version") != 1:
        raise BadState("%s is not version 1 of a bridge's state" % path)
    control, pending, held = kept.get("control"), kept.get("pending"), kept.get("held")
    if (isinstance(control, bool) or not isinstance(control, int) or control < 0
            or not isinstance(pending, list) or not isinstance(held, list)
            or not all(isinstance(doc, dict) and isinstance(doc.get("reference"), str)
                       and isinstance(doc.get("payload"), str) for doc in pending)):
        raise BadState("%s is a bridge's state with control, pending or held not as "
                       "written: a whole number and two lists of documents" % path)
    return control, pending, held


class Bridge:
    """`now` is the clock the 850s are dated by: called for each one, and the
    computer's own, in UTC, unless one is given.

    `state` is a file to keep what a restart must not lose: the last
    interchange control number, the 855s collected and not yet in SAP, and
    those held for a person. Without one, a new `Bridge` started its control
    numbers at 1 again and the supplier refused its next order as one it had
    seen (#77); it still does, so give one wherever the bridge is restarted.
    """

    def __init__(self, sap, edi_base, our_id, supplier_id, now=None, state=None):
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self.sap, self.edi_base = sap, edi_base
        self.our_id, self.supplier_id = our_id, supplier_id
        self.state = state
        self.control = 0
        self.pending = []
        # 855s that SAP was not given, or did not post, with why: a person's
        # to look at, and not sent again, so not a second ORDRSP each run.
        self.held = []
        if state and os.path.exists(state):
            self.control, self.pending, self.held = read_state(state)

    def save(self):
        if not self.state:
            return
        # Written beside the file and swapped in, as payment_run's register is.
        scratch = self.state + ".writing"
        with open(scratch, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "control": self.control, "pending": self.pending,
                       "held": self.held}, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, self.state)

    def _edi(self, method, path, body=None):
        req = urllib.request.Request(self.edi_base + path, method=method,
                                     data=body.encode() if body else None,
                                     headers={"Content-Type": "application/edi-x12"})
        with urllib.request.urlopen(req, timeout=net.TIMEOUT) as response:
            return json.loads(response.read())

    def send(self, po_number):
        """Read the PO from SAP and send it to the supplier as an 850."""
        po = self.sap.purchase_order(po_number)
        self.control += 1
        self.save()             # before it is sent, so a crash cannot reuse it
        return self._edi("POST", "/edi",
                         build_850(po, self.our_id, self.supplier_id, self.control, self.now()))

    def receive(self):
        """Pick up the supplier's 855s and post each one into SAP.

        Collecting from the mailbox is destructive, so every 855 is kept in
        self.pending until SAP has taken it: an SAP outage delays a
        confirmation instead of losing it.

        Only order responses are collected (`kind=response`). Asking for the
        whole mailbox took the ship notices and invoices out of it too, and
        this has no use for them: `invoice_check`, reading the same mailbox
        afterwards, found nothing to check and no invoice was ever posted (#8).

        Returns {po_number: {"lines": ..., "idoc": ..., "posted": ...,
        "waiting": ..., "exceptions": [...], "problems": [...]}}. `exceptions`
        are the items not confirmed as ordered. An order SAP was not given or
        did not post has `posted` false and `problems` saying why. If SAP
        answered with a 5xx, or refused the login or the timing and not the
        document (`net.try_again`), it is `waiting`: kept in `pending`, and
        sent again next run, and so is any later 855 for the same order, so
        that SAP takes them in the order the supplier sent them. Otherwise it
        is put in `held`:

        - a line status this does not know, as `IP` for a price the supplier
          changed. It stopped every confirmation, this one and every later
          one, with a `KeyError` (#77).
        - an ORDRSP SAP filed in any status but 53. It was reported as
          confirmed (#77). It is not sent again: SAP has it, and posting it
          is done there once what stopped it is put right.
        - an ORDRSP SAP refused with any other 4xx, such as a 400 for the IDoc.
          It was sent again on every run, for ever, and nothing said so (#100).
        - an ORDRSP sent to SAP that did not answer, or that a gateway
          answered for with a 502 or 504 (`net.may_be_done`). SAP may have
          it, and a second copy would confirm the order twice (#98). It
          stopped the run, and the next one sent it again. One that never
          reached SAP (`net.never_sent`: the connection refused, or the CSRF
          token not fetched) waits instead, as after a 5xx.

        Two 855s for one order in one run are both sent to SAP, in the order
        they came. The result is the later one's, and what each before it
        came to is in its `earlier`, a list of results like it (#100).
        """
        self.pending += [doc for doc in self._edi(
            "GET", "/_mock/mailbox?partner=%s&kind=response" % self.our_id)
            if doc["code"] == "855"]
        self.save()             # collecting took them out of the mailbox
        results = {}
        waiting = set()     # orders with an 855 SAP has not taken yet
        for doc in list(self.pending):
            # An 855 leaves `pending`, and the file, the moment SAP has it or
            # it is held, so a failure on a later one, or a crash, does not
            # send it again (review of #77). One SAP did not take stays.
            po_number = doc["reference"]
            lines = parse_855(doc["payload"])
            exceptions = [item for item, (status, _) in sorted(lines.items())
                          if status != "confirmed"]
            unknown = ["item %s is %s, a line status this does not tell SAP" % (item, status)
                       for item, (status, _) in sorted(lines.items()) if status not in ACTION]
            if po_number in waiting:
                # The supplier's later word on an order goes after its
                # earlier one. Sent before it, SAP would take 5, then 9, then
                # the waiting 5 again, and end on the old quantity (#100).
                report(results, po_number, {
                    "lines": lines, "idoc": None, "posted": False, "waiting": True,
                    "exceptions": exceptions, "problems": [
                        "kept for the next run behind an earlier 855 for order %s, "
                        "which SAP has not taken yet" % po_number]})
                continue
            if unknown:
                self.hold(doc, results, lines, None, exceptions, unknown)
                continue
            try:
                receipt = self.sap.request("POST", "/sap/bc/idoc",
                                           ordrsp_idoc(po_number, lines), "application/xml")
            except urllib.error.HTTPError as error:
                said = _said(error)
                if net.may_be_done(error):
                    self.hold(doc, results, lines, None, exceptions, [
                        "SAP's gateway answered %d to the ORDRSP, so SAP may have it, and "
                        "it was not sent again: %s" % (error.code, said)])
                    continue
                if net.try_again(error):
                    # SAP could not, this time, or refused who asked and not
                    # what was sent: the 855 stays, and is tried again.
                    waiting.add(po_number)
                    report(results, po_number, {
                        "lines": lines, "idoc": None, "posted": False, "waiting": True,
                        "exceptions": exceptions, "problems": [
                            "SAP answered %d to the ORDRSP, so it was kept for the next "
                            "run: %s" % (error.code, said)]})
                    continue
                # SAP said no, and saying it again changes nothing (#100).
                self.hold(doc, results, lines, None, exceptions, [
                    "SAP refused the ORDRSP with %d, and it was not sent again: %s"
                    % (error.code, said)])
                continue
            except (urllib.error.URLError, OSError) as error:
                if net.never_sent(error):
                    # It did not reach SAP: SAP has nothing, and it waits.
                    waiting.add(po_number)
                    report(results, po_number, {
                        "lines": lines, "idoc": None, "posted": False, "waiting": True,
                        "exceptions": exceptions, "problems": [
                            "the ORDRSP did not reach SAP, so it was kept for the next "
                            "run: %s" % getattr(error, "reason", error)]})
                    continue
                # Sent, and no answer: SAP may have it. Sent again, SAP would take a
                # second confirmation of the order. It stopped the run, and
                # the next one sent it again (#98).
                self.hold(doc, results, lines, None, exceptions, [
                    "SAP did not answer the ORDRSP, so SAP may have it, and it was not "
                    "sent again: %s" % getattr(error, "reason", error)])
                continue
            if receipt.get("STATUS") != "53":
                self.hold(doc, results, lines, receipt.get("DOCNUM"), exceptions, [
                    "SAP filed the ORDRSP as IDoc %s in status %s and did not post it: %s"
                    % (receipt.get("DOCNUM"), receipt.get("STATUS"),
                       receipt.get("STATUS_TEXT", ""))])
                continue
            report(results, po_number, {"lines": lines, "idoc": receipt["DOCNUM"],
                                        "posted": True, "waiting": False,
                                        "exceptions": exceptions, "problems": []})
            self.pending.remove(doc)
            self.save()
        return results

    def hold(self, doc, results, lines, idoc, exceptions, problems):
        report(results, doc["reference"], {"lines": lines, "idoc": idoc, "posted": False,
                                           "waiting": False, "exceptions": exceptions,
                                           "problems": problems})
        self.held.append({"document": doc, "problems": problems})
        self.pending.remove(doc)
        self.save()
