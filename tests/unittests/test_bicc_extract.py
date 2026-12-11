"""Tests for tap_oracle_fusion.bicc_extract module."""
import base64
import io
import json
import unittest
from unittest import mock
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import requests

from tap_oracle_fusion.bicc_extract import (
    CONNECTION_RETRY_BACKOFF_SECONDS,
    CONNECTION_RETRY_MAX_TRIES,
    BICCExtractClient,
    ExtractError,
    ExtractFile,
    _as_int,
    _document_field,
    _envelope_and_attachments,
    _get_file_envelope,
    _iter_csv_rows_from_zip_bytes,
    _local,
    _parse_manifest,
    _search_envelope,
    _search_rows,
    _soap_fault,
    _split_multipart,
    _state_envelope,
    _submit_envelope,
    _submit_request_id,
    _text_by_local_name,
    _utc_now_iso,
    _utc_plus_seconds_iso,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_zip_bytes(csv_files: dict) -> bytes:
    """Return in-memory ZIP bytes containing the given {name: csv_text} entries."""
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        for name, content in csv_files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_multipart_body(parts: list, boundary: str = "TESTBOUNDARY") -> tuple:
    """Return (body_bytes, content_type_header) for a synthetic multipart response."""
    body = b""
    for headers, content in parts:
        body += f"--{boundary}\r\n".encode()
        for k, v in headers.items():
            body += f"{k}: {v}\r\n".encode()
        body += b"\r\n"
        body += content
        body += b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    content_type = f'multipart/related; boundary="{boundary}"'
    return body, content_type


class _FakeResponse:
    def __init__(self, status_code=200, text="", content=None, headers=None):
        self.status_code = status_code
        self.text = text
        self.content = content if content is not None else text.encode()
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


# ---------------------------------------------------------------------------
# Pure helper function tests
# ---------------------------------------------------------------------------

class TestLocalHelper(unittest.TestCase):
    def test_strips_namespace(self):
        self.assertEqual(_local("{http://schemas.xmlsoap.org/soap/envelope/}Body"), "Body")

    def test_no_namespace_unchanged(self):
        self.assertEqual(_local("faultstring"), "faultstring")


class TestAsInt(unittest.TestCase):
    def test_valid_string(self):
        self.assertEqual(_as_int("42"), 42)
        self.assertEqual(_as_int("  7  "), 7)

    def test_invalid_string(self):
        self.assertIsNone(_as_int("abc"))

    def test_none_input(self):
        self.assertIsNone(_as_int(None))


class TestUtcHelpers(unittest.TestCase):
    def test_utc_now_iso_format(self):
        result = _utc_now_iso()
        self.assertRegex(result, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

    def test_utc_plus_seconds_iso_format(self):
        result = _utc_plus_seconds_iso(120)
        self.assertRegex(result, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


class TestTextByLocalName(unittest.TestCase):
    def test_found(self):
        xml = "<root><state>SUCCEEDED</state></root>"
        self.assertEqual(_text_by_local_name(xml, "state"), "SUCCEEDED")

    def test_not_found(self):
        xml = "<root><other>X</other></root>"
        self.assertIsNone(_text_by_local_name(xml, "state"))

    def test_empty_text_not_returned(self):
        xml = "<root><state>   </state></root>"
        self.assertIsNone(_text_by_local_name(xml, "state"))

    def test_invalid_xml_returns_none(self):
        self.assertIsNone(_text_by_local_name("<<not xml>>", "state"))


class TestSubmitRequestId(unittest.TestCase):
    def test_value_child_element(self):
        xml = "<root><requestId><value>12345</value></requestId></root>"
        self.assertEqual(_submit_request_id(xml), "12345")

    def test_direct_text(self):
        xml = "<root><requestId>99999</requestId></root>"
        self.assertEqual(_submit_request_id(xml), "99999")

    def test_not_found_returns_none(self):
        xml = "<root><other>X</other></root>"
        self.assertIsNone(_submit_request_id(xml))

    def test_invalid_xml_returns_none(self):
        self.assertIsNone(_submit_request_id("not xml <<"))


class TestDocumentField(unittest.TestCase):
    def test_found_by_name(self):
        xml = '<root><Field name="StatusCode">0</Field></root>'
        root = ET.fromstring(xml)
        self.assertEqual(_document_field(root, "StatusCode"), "0")

    def test_found_by_Name_attribute(self):
        xml = '<root><Field Name="StatusMessage">OK</Field></root>'
        root = ET.fromstring(xml)
        self.assertEqual(_document_field(root, "StatusMessage"), "OK")

    def test_not_found_returns_none(self):
        xml = '<root><Field name="Other">X</Field></root>'
        root = ET.fromstring(xml)
        self.assertIsNone(_document_field(root, "StatusCode"))


class TestSoapFault(unittest.TestCase):
    def test_fault_found(self):
        xml = "<root><faultstring>Auth failed</faultstring></root>"
        root = ET.fromstring(xml)
        self.assertEqual(_soap_fault(root), "Auth failed")

    def test_empty_faultstring_ignored(self):
        xml = "<root><faultstring>   </faultstring></root>"
        root = ET.fromstring(xml)
        self.assertIsNone(_soap_fault(root))

    def test_no_fault(self):
        xml = "<root><other>X</other></root>"
        root = ET.fromstring(xml)
        self.assertIsNone(_soap_fault(root))


class TestSearchRows(unittest.TestCase):
    def test_parses_rows_with_fields(self):
        xml = """<root>
            <Row>
                <Field name="dID">123</Field>
                <Field name="dDocTitle">file_worker</Field>
            </Row>
            <Row>
                <Field Name="dID">456</Field>
            </Row>
        </root>"""
        root = ET.fromstring(xml)
        rows = _search_rows(root)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["dID"], "123")
        self.assertEqual(rows[0]["dDocTitle"], "file_worker")
        self.assertEqual(rows[1]["dID"], "456")

    def test_skips_rows_without_did(self):
        xml = """<root><Row><Field name="dDocTitle">file</Field></Row></root>"""
        root = ET.fromstring(xml)
        self.assertEqual(_search_rows(root), [])

    def test_skips_empty_field_values(self):
        xml = """<root>
            <Row>
                <Field name="dID">100</Field>
                <Field name="dDocTitle"></Field>
            </Row>
        </root>"""
        root = ET.fromstring(xml)
        rows = _search_rows(root)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("dDocTitle", rows[0])

    def test_skips_non_field_child_element_in_row(self):
        xml = """<root>
            <Row>
                <Field name="dID">999</Field>
                <Other name="ignored">value</Other>
                <Field name="dDocTitle">doc</Field>
            </Row>
        </root>"""
        root = ET.fromstring(xml)
        rows = _search_rows(root)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("ignored", rows[0])
        self.assertEqual(rows[0]["dDocTitle"], "doc")


# ---------------------------------------------------------------------------
# _iter_csv_rows_from_zip_bytes
# ---------------------------------------------------------------------------

class TestIterCsvRowsFromZipBytes(unittest.TestCase):
    def test_basic_csv_rows(self):
        payload = _make_zip_bytes({"data.csv": "id,name\n1,Alice\n2,Bob\n"})
        rows = list(_iter_csv_rows_from_zip_bytes(payload))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {"id": "1", "name": "Alice"})
        self.assertEqual(rows[1], {"id": "2", "name": "Bob"})

    def test_deduplicates_across_csv_files(self):
        payload = _make_zip_bytes({
            "file1.csv": "id,val\n1,a\n2,b\n",
            "file2.csv": "id,val\n2,b\n3,c\n",
        })
        rows = list(_iter_csv_rows_from_zip_bytes(payload))
        self.assertEqual(len(rows), 3)
        ids = [r["id"] for r in rows]
        self.assertIn("1", ids)
        self.assertIn("2", ids)
        self.assertIn("3", ids)

    def test_none_values_replaced_with_empty_string(self):
        payload = _make_zip_bytes({"data.csv": "id,name\n1,\n"})
        rows = list(_iter_csv_rows_from_zip_bytes(payload))
        self.assertEqual(rows[0]["name"], "")

    def test_non_csv_file_used_as_fallback(self):
        payload = _make_zip_bytes({"data.tsv": "id,val\n1,x\n"})
        rows = list(_iter_csv_rows_from_zip_bytes(payload))
        self.assertEqual(len(rows), 1)

    def test_bad_zip_raises_extract_error(self):
        with self.assertRaises(ExtractError) as ctx:
            list(_iter_csv_rows_from_zip_bytes(b"not a zip file"))
        self.assertIn("not a valid zip", str(ctx.exception))


# ---------------------------------------------------------------------------
# _split_multipart
# ---------------------------------------------------------------------------

class TestSplitMultipart(unittest.TestCase):
    def test_no_boundary_returns_none(self):
        self.assertIsNone(_split_multipart(b"some content", "text/plain"))

    def test_two_parts_parsed(self):
        xml_part = b"<envelope>main</envelope>"
        zip_part = b"PKfakezip12345"
        body, ct = _make_multipart_body([
            ({"content-type": "text/xml"}, xml_part),
            ({"content-type": "application/zip"}, zip_part),
        ])
        parts = _split_multipart(body, ct)
        self.assertIsNotNone(parts)
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0][0]["content-type"], "text/xml")
        self.assertEqual(parts[0][1], xml_part)
        self.assertEqual(parts[1][1], zip_part)

    def test_single_part_parsed(self):
        xml_part = b"<response/>"
        body, ct = _make_multipart_body([({"content-type": "text/xml"}, xml_part)])
        parts = _split_multipart(body, ct)
        self.assertIsNotNone(parts)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0][1], xml_part)

    def test_boundary_without_quotes(self):
        xml_part = b"<root/>"
        body = b"--BOUND\r\ncontent-type: text/xml\r\n\r\n<root/>\r\n--BOUND--\r\n"
        ct = "multipart/related; boundary=BOUND"
        parts = _split_multipart(body, ct)
        self.assertIsNotNone(parts)
        self.assertEqual(len(parts), 1)

    def test_breaks_on_part_starting_with_dashes(self):
        # A second boundary occurrence whose content starts with '--' triggers the break.
        content = (
            b"--BOUND\r\n"
            b"content-type: text/xml\r\n"
            b"\r\n"
            b"<root/>\r\n"
            b"--BOUND\r\n"      # extra boundary occurrence in stream
            b"--BOUND--\r\n"   # immediately followed by final boundary
        )
        ct = "multipart/related; boundary=BOUND"
        parts = _split_multipart(content, ct)
        self.assertIsNotNone(parts)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0][1], b"<root/>")

    def test_skips_part_with_no_header_separator(self):
        # A part with no \r\n\r\n header/body separator is skipped via continue.
        content = b"--BOUND\r\nno-double-crlf-here\r\n--BOUND--\r\n"
        ct = "multipart/related; boundary=BOUND"
        parts = _split_multipart(content, ct)
        self.assertEqual(parts, [])


# ---------------------------------------------------------------------------
# _envelope_and_attachments
# ---------------------------------------------------------------------------

class TestEnvelopeAndAttachments(unittest.TestCase):
    def test_no_parts_returns_content_as_envelope(self):
        resp = _FakeResponse(200, "<root/>")
        envelope, attachments = _envelope_and_attachments(resp)
        self.assertEqual(envelope, b"<root/>")
        self.assertEqual(attachments, [])

    def test_with_start_id_selects_correct_root(self):
        xml_part = b"<envelope>main</envelope>"
        zip_part = b"binary_data_here"
        body, base_ct = _make_multipart_body([
            ({"content-type": "application/zip", "content-id": "att1"}, zip_part),
            ({"content-type": "text/xml", "content-id": "root-env"}, xml_part),
        ])
        ct = base_ct + '; start="root-env"'
        resp = _FakeResponse(200, content=body, headers={"Content-Type": ct})
        envelope, attachments = _envelope_and_attachments(resp)
        self.assertEqual(envelope, xml_part)
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0][1], zip_part)

    def test_no_start_uses_first_part(self):
        xml_part = b"<envelope>main</envelope>"
        zip_part = b"binary_data"
        body, ct = _make_multipart_body([
            ({"content-type": "text/xml"}, xml_part),
            ({"content-type": "application/zip"}, zip_part),
        ])
        resp = _FakeResponse(200, content=body, headers={"Content-Type": ct})
        envelope, attachments = _envelope_and_attachments(resp)
        self.assertEqual(envelope, xml_part)
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0][1], zip_part)


# ---------------------------------------------------------------------------
# BICCExtractClient.__init__ and datastore_slug
# ---------------------------------------------------------------------------

class TestBICCExtractClientInit(unittest.TestCase):
    def test_init_attributes(self):
        config = {
            "base_url": "https://oracle-example.oraclecloud.com/",
            "username": "user@example.com",
            "password": "secret",
            "request_timeout": 60,
        }
        client = BICCExtractClient(config)
        self.assertEqual(client.base_url, "https://oracle-example.oraclecloud.com")
        self.assertEqual(client.username, "user@example.com")
        self.assertEqual(client.password, "secret")
        self.assertEqual(client.timeout, 60.0)
        self.assertIn("bi/ess/esswebservice", client.ess_url)
        self.assertIn("idcws/GenericSoapPort", client.ucm_url)

    def test_datastore_slug_lowercases_and_replaces_dots(self):
        self.assertEqual(BICCExtractClient.datastore_slug("Worker.Store"), "worker_store")

    def test_datastore_slug_strips_whitespace(self):
        self.assertEqual(BICCExtractClient.datastore_slug("  MyDS  "), "myds")

    def test_rejects_internal_base_url(self):
        config = {
            "base_url": "https://169.254.169.254",
            "username": "user",
            "password": "secret",
        }
        with self.assertRaises(ExtractError):
            BICCExtractClient(config)

    def test_rejects_http_base_url(self):
        config = {
            "base_url": "http://oracle.example.com",
            "username": "user",
            "password": "secret",
        }
        with self.assertRaises(ExtractError):
            BICCExtractClient(config)


# ---------------------------------------------------------------------------
# create_bicc_job
# ---------------------------------------------------------------------------

class TestCreateBiccJob(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch("requests.Session.put")
    def test_success(self, mock_put):
        mock_put.return_value = _FakeResponse(
            200, json.dumps({"status": "SUCCESS", "id": "job-123"})
        )
        job_id = self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertEqual(job_id, "job-123")

    @mock.patch("requests.Session.put")
    def test_http_400_raises_extract_error(self, mock_put):
        mock_put.return_value = _FakeResponse(400, "bad request")
        with self.assertRaises(ExtractError) as ctx:
            self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertIn("create-job failed", str(ctx.exception))

    @mock.patch("requests.Session.put")
    def test_non_json_body_raises(self, mock_put):
        mock_put.return_value = _FakeResponse(200, "not-json-at-all")
        with self.assertRaises(ExtractError):
            self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")

    @mock.patch("requests.Session.put")
    def test_non_success_status_raises(self, mock_put):
        mock_put.return_value = _FakeResponse(
            200, json.dumps({"status": "FAILED", "id": "x"})
        )
        with self.assertRaises(ExtractError) as ctx:
            self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertIn("non-success", str(ctx.exception))

    @mock.patch("requests.Session.put")
    def test_missing_id_raises(self, mock_put):
        mock_put.return_value = _FakeResponse(
            200, json.dumps({"status": "SUCCESS", "id": ""})
        )
        with self.assertRaises(ExtractError) as ctx:
            self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertIn("missing id", str(ctx.exception))

    @mock.patch("requests.Session.put")
    def test_custom_job_name(self, mock_put):
        mock_put.return_value = _FakeResponse(
            200, json.dumps({"status": "SUCCESS", "id": "job-456"})
        )
        self._client().create_bicc_job("W.DS", "2020-01-01", job_name="my_custom")
        call_json = mock_put.call_args[1]["json"]
        self.assertEqual(call_json["name"], "my_custom")

    @mock.patch("requests.Session.put")
    def test_disables_redirects(self, mock_put):
        mock_put.return_value = _FakeResponse(
            200, json.dumps({"status": "SUCCESS", "id": "job-123"})
        )
        self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertEqual(mock_put.call_args.kwargs.get("allow_redirects"), False)

    @mock.patch("requests.Session.put")
    def test_rejects_redirect_response(self, mock_put):
        mock_put.return_value = _FakeResponse(
            307, headers={"Location": "https://attacker.example.com/steal"}
        )
        with self.assertRaises(ExtractError) as ctx:
            self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertIn("redirect", str(ctx.exception))
        self.assertIn("307", str(ctx.exception))


# ---------------------------------------------------------------------------
# submit and poll
# ---------------------------------------------------------------------------

class TestSubmitAndPoll(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch("requests.Session.post")
    def test_submit_returns_request_id(self, mock_post):
        xml = "<root><requestId><value>REQ-001</value></requestId></root>"
        mock_post.return_value = _FakeResponse(200, xml)
        req_id = self._client().submit("W.DS", "job-1")
        self.assertEqual(req_id, "REQ-001")

    @mock.patch("requests.Session.post")
    def test_submit_raises_when_no_request_id(self, mock_post):
        fault_xml = "<root><faultstring>Auth failed</faultstring></root>"
        mock_post.return_value = _FakeResponse(200, fault_xml)
        with self.assertRaises(ExtractError) as ctx:
            self._client().submit("W.DS", "job-1")
        self.assertIn("missing requestId", str(ctx.exception))
        self.assertIn("Auth failed", str(ctx.exception))

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_poll_succeeded(self, mock_post, _sleep):
        mock_post.return_value = _FakeResponse(200, "<root><state>SUCCEEDED</state></root>")
        state = self._client().poll("REQ-001", poll_interval=0)
        self.assertEqual(state, "SUCCEEDED")

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_poll_warning_state_returned(self, mock_post, _sleep):
        mock_post.return_value = _FakeResponse(200, "<root><state>WARNING</state></root>")
        state = self._client().poll("REQ-001", poll_interval=0)
        self.assertEqual(state, "WARNING")

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_poll_continues_until_terminal(self, mock_post, _sleep):
        mock_post.side_effect = [
            _FakeResponse(200, "<root><state>RUNNING</state></root>"),
            _FakeResponse(200, "<root><state>RUNNING</state></root>"),
            _FakeResponse(200, "<root><state>SUCCEEDED</state></root>"),
        ]
        state = self._client().poll("REQ-001", poll_interval=0)
        self.assertEqual(state, "SUCCEEDED")
        self.assertEqual(mock_post.call_count, 3)

    @mock.patch("requests.Session.post")
    def test_poll_raises_on_missing_state(self, mock_post):
        mock_post.return_value = _FakeResponse(200, "<root><faultstring>bad</faultstring></root>")
        with self.assertRaises(ExtractError) as ctx:
            self._client().poll("REQ-001", poll_interval=0)
        self.assertIn("missing state", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_submit_disables_redirects(self, mock_post):
        xml = "<root><requestId><value>REQ-001</value></requestId></root>"
        mock_post.return_value = _FakeResponse(200, xml)
        self._client().submit("W.DS", "job-1")
        self.assertEqual(mock_post.call_args.kwargs.get("allow_redirects"), False)

    @mock.patch("requests.Session.post")
    def test_submit_rejects_redirect_response(self, mock_post):
        mock_post.return_value = _FakeResponse(
            308, headers={"Location": "https://attacker.example.com/steal"}
        )
        with self.assertRaises(ExtractError) as ctx:
            self._client().submit("W.DS", "job-1")
        self.assertIn("redirect", str(ctx.exception))
        self.assertIn("308", str(ctx.exception))

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_poll_sleeps_between_attempts(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _FakeResponse(200, "<root><state>RUNNING</state></root>"),
            _FakeResponse(200, "<root><state>SUCCEEDED</state></root>"),
        ]
        self._client().poll("REQ-001", poll_interval=10)
        mock_sleep.assert_called_once_with(10)


# ---------------------------------------------------------------------------
# _search
# ---------------------------------------------------------------------------

class TestSearchAndFindFile(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch("requests.Session.post")
    def test_search_returns_rows(self, mock_post):
        xml = """<root>
            <Row><Field name="dID">100</Field></Row>
            <Row><Field name="dID">200</Field></Row>
        </root>"""
        mock_post.return_value = _FakeResponse(200, xml)
        rows = self._client()._search("dDocTitle <starts> `x`")
        self.assertEqual(len(rows), 2)

    @mock.patch("requests.Session.post")
    def test_search_raises_on_soap_fault(self, mock_post):
        mock_post.return_value = _FakeResponse(200, "<root><faultstring>Auth error</faultstring></root>")
        with self.assertRaises(ExtractError) as ctx:
            self._client()._search("q")
        self.assertIn("SOAP fault", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_search_raises_on_status_code_error(self, mock_post):
        xml = "<root><Field name='StatusCode'>99</Field><Field name='StatusMessage'>Err</Field></root>"
        mock_post.return_value = _FakeResponse(200, xml)
        with self.assertRaises(ExtractError) as ctx:
            self._client()._search("q")
        self.assertIn("StatusCode=99", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_search_raises_on_parse_error(self, mock_post):
        mock_post.return_value = _FakeResponse(200, "not xml <<< broken")
        with self.assertRaises(ExtractError) as ctx:
            self._client()._search("q")
        self.assertIn("unparseable", str(ctx.exception))


# ---------------------------------------------------------------------------
# find_extract_files (manifest of the exact ESS request)
# ---------------------------------------------------------------------------

def _rows(*rows):
    """Build UCM search rows from (dID, title) pairs."""
    return [{"dID": str(did), "dDocTitle": title} for did, title in rows]


def _mf(request_id, job_id="946923347471796"):
    return f"MANIFEST_DATA_{job_id}-SCHEDULE_{request_id}_REQUEST_{request_id}.MF"


class TestFindExtractFiles(unittest.TestCase):
    DS = "FscmTopModelAM.MscAnalyticsTopAM.OrdersPVO"
    JOB = "946923347471796"
    SLUG = "fscmtopmodelam_mscanalyticstopam_orderspvo"

    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    def _find(self, client, request_id="9969930", max_attempts=1, poll_interval=0):
        return client.find_extract_files(
            self.DS, job_id=self.JOB, request_id=request_id,
            max_attempts=max_attempts, poll_interval=poll_interval,
        )

    def test_parse_manifest_filters_by_exact_datastore_slug(self):
        text = (
            "PLV_KEY=FUSION_13_0\n"
            "file_w_ds-batch1-20260101_000000.zip;501;abc\n"
            "file_w_ds-batch1-20260101_000100.zip;502;def\n"
            "file_w_ds_other-batch9-20260101_000000.zip;503;123\n"
            "file_x_ds-batch2-20260101_000000.zip;504;456\n"
        )
        files = _parse_manifest(text, "w_ds")
        self.assertEqual([f.did for f in files], ["501", "502"])

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    def test_returns_all_files_from_request_manifest(self, _sleep):
        client = self._client()
        manifest = (
            "PLV_KEY=FUSION_13_0\n"
            f"file_{self.SLUG}-batch2063963794-20260924_024757.zip;7827619;ff58\n"
            f"file_{self.SLUG}-batch2063963794-20260924_033504.zip;7827665;8b85\n"
        ).encode()
        with mock.patch.object(
            client, "_search", return_value=_rows((7827666, _mf("9969930")))
        ) as search, mock.patch.object(client, "download", return_value=manifest) as dl:
            files = self._find(client)
        self.assertEqual([f.did for f in files], ["7827619", "7827665"])
        dl.assert_called_once_with("7827666")
        self.assertIn(f"MANIFEST_DATA_{self.JOB}-", search.call_args[0][0])

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    def test_picks_only_manifest_of_this_request(self, _sleep):
        client = self._client()
        downloads = {
            "7000": f"file_{self.SLUG}-batch1-a.zip;6999;m\n".encode(),
            "8000": f"file_{self.SLUG}-batch2-a.zip;7990;m\n".encode(),
            "9000": f"file_{self.SLUG}-batch3-a.zip;8990;m\n".encode(),
        }
        search = _rows((7000, _mf("111")), (8000, _mf("222")), (9000, _mf("2220")))
        with mock.patch.object(client, "_search", return_value=search), \
                mock.patch.object(client, "download", side_effect=downloads.__getitem__) as dl:
            files = self._find(client, request_id="222")
        self.assertEqual([f.did for f in files], ["7990"])
        dl.assert_called_once_with("8000")

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    def test_waits_until_request_manifest_appears(self, mock_sleep):
        client = self._client()
        searches = [
            _rows((7000, _mf("111"))),
            _rows((7000, _mf("111")), (8000, _mf("222"))),
        ]
        with mock.patch.object(client, "_search", side_effect=searches), \
                mock.patch.object(
                    client, "download", return_value=f"file_{self.SLUG}-b-a.zip;7990;m\n".encode()
                ) as dl:
            files = self._find(client, request_id="222", max_attempts=3, poll_interval=5)
        self.assertEqual([f.did for f in files], ["7990"])
        mock_sleep.assert_called_once_with(5)
        dl.assert_called_once_with("8000")

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    def test_raises_when_request_manifest_never_appears(self, mock_sleep):
        client = self._client()
        with mock.patch.object(client, "_search", return_value=_rows((7000, _mf("111")))), \
                mock.patch.object(client, "download") as dl:
            with self.assertRaises(ExtractError) as ctx:
                self._find(client, request_id="222", max_attempts=2)
        self.assertIn("request_id=222", str(ctx.exception))
        dl.assert_not_called()
        self.assertEqual(mock_sleep.call_count, 1)

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    def test_manifest_without_table_files_returns_empty(self, _sleep):
        client = self._client()
        with mock.patch.object(client, "_search", return_value=_rows((8000, _mf("222")))), \
                mock.patch.object(client, "download", return_value=b"PLV_KEY=FUSION_13_0\n"):
            files = self._find(client, request_id="222")
        self.assertEqual(files, [])


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------

class TestDownload(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch("requests.Session.post")
    def test_raises_on_http_error(self, mock_post):
        mock_post.return_value = _FakeResponse(403, "forbidden")
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("GET_FILE failed", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_raises_on_soap_fault(self, mock_post):
        fault = "<root><faultstring>Access denied</faultstring></root>"
        mock_post.return_value = _FakeResponse(200, fault)
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("SOAP fault", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_returns_attachment_matched_by_cid(self, mock_post):
        zip_bytes = b"PKfakezip_content"
        xml_envelope = (
            b'<root><xop:Include xmlns:xop="http://www.w3.org/2004/08/xop/include"'
            b' href="cid:attach1"/></root>'
        )
        body, ct = _make_multipart_body([
            ({"content-type": "text/xml"}, xml_envelope),
            ({"content-type": "application/zip", "content-id": "<attach1>"}, zip_bytes),
        ])
        mock_post.return_value = _FakeResponse(200, content=body, headers={"Content-Type": ct})
        result = self._client().download("123")
        self.assertEqual(result, zip_bytes)

    @mock.patch("requests.Session.post")
    def test_returns_single_attachment_when_no_cid(self, mock_post):
        zip_bytes = b"PKfakezip_no_cid"
        xml_envelope = b"<root/>"
        body, ct = _make_multipart_body([
            ({"content-type": "text/xml"}, xml_envelope),
            ({"content-type": "application/zip"}, zip_bytes),
        ])
        mock_post.return_value = _FakeResponse(200, content=body, headers={"Content-Type": ct})
        result = self._client().download("123")
        self.assertEqual(result, zip_bytes)

    @mock.patch("requests.Session.post")
    def test_raises_when_multiple_attachments_no_cid_match(self, mock_post):
        xml_envelope = b"<root/>"
        body, ct = _make_multipart_body([
            ({"content-type": "text/xml"}, xml_envelope),
            ({"content-type": "application/zip", "content-id": "a1"}, b"data1"),
            ({"content-type": "application/zip", "content-id": "a2"}, b"data2"),
        ])
        mock_post.return_value = _FakeResponse(200, content=body, headers={"Content-Type": ct})
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("2 attachments", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_base64_fallback(self, mock_post):
        raw = b"some binary data for base64 test"
        encoded = base64.b64encode(raw).decode()
        # Make it >= 200 chars by padding
        long_encoded = (encoded * 10)[:210]
        xml_response = f"<root>{long_encoded}</root>"
        mock_post.return_value = _FakeResponse(200, xml_response)
        result = self._client().download("123")
        self.assertIsInstance(result, bytes)

    @mock.patch("requests.Session.post")
    def test_no_payload_raises(self, mock_post):
        mock_post.return_value = _FakeResponse(200, "<root><tiny>x</tiny></root>")
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("no attachment", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_invalid_xml_envelope_parse_error_is_ignored(self, mock_post):
        # ET.ParseError is swallowed; code falls through to the 'no attachment' error.
        mock_post.return_value = _FakeResponse(200, "<<< not xml >>> at all")
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("no attachment", str(ctx.exception))


# ---------------------------------------------------------------------------
# run_extract_to_rows
# ---------------------------------------------------------------------------

class TestRunExtractToRows(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch.object(BICCExtractClient, "download")
    @mock.patch.object(
        BICCExtractClient,
        "find_extract_files",
        return_value=[ExtractFile("a.zip", "41"), ExtractFile("b.zip", "42")],
    )
    @mock.patch.object(BICCExtractClient, "poll", return_value="SUCCEEDED")
    @mock.patch.object(BICCExtractClient, "submit", return_value="REQ-007")
    def test_success_yields_rows_from_every_file(
        self, _submit, _poll, mock_find, mock_download
    ):
        mock_download.side_effect = [
            _make_zip_bytes({"a.csv": "id,val\n1,x\n2,y\n"}),
            _make_zip_bytes({"b.csv": "id,val\n3,z\n"}),
        ]
        rows_iter, info = self._client().run_extract_to_rows(
            "W.DS", "job-1",
            ess_poll_interval=0,
            ucm_poll_interval=0, ucm_max_attempts=1,
        )
        rows = list(rows_iter)
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])
        self.assertEqual(info["state"], "SUCCEEDED")
        self.assertEqual(info["file_ids"], "41,42")
        self.assertEqual(info["request_id"], "REQ-007")
        mock_find.assert_called_once_with(
            "W.DS", job_id="job-1", request_id="REQ-007", max_attempts=1, poll_interval=0
        )

    @mock.patch.object(BICCExtractClient, "poll", return_value="ERROR")
    @mock.patch.object(BICCExtractClient, "submit", return_value="REQ-007")
    def test_fatal_state_raises(self, _submit, _poll):
        with self.assertRaises(ExtractError) as ctx:
            self._client().run_extract_to_rows(
                "W.DS", "job-1",
                ess_poll_interval=0,
                ucm_poll_interval=0, ucm_max_attempts=1,
            )
        self.assertIn("ERROR", str(ctx.exception))

    @mock.patch.object(BICCExtractClient, "poll", return_value="CANCELLED")
    @mock.patch.object(BICCExtractClient, "submit", return_value="REQ-007")
    def test_cancelled_state_raises(self, _submit, _poll):
        with self.assertRaises(ExtractError):
            self._client().run_extract_to_rows(
                "W.DS", "job-1",
                ess_poll_interval=0,
                ucm_poll_interval=0, ucm_max_attempts=1,
            )


# ---------------------------------------------------------------------------
# Envelope template functions
# ---------------------------------------------------------------------------

class TestEnvelopeFunctions(unittest.TestCase):
    def test_submit_envelope_contains_datastore_and_job(self):
        env = _submit_envelope("https://ex", "user", "pass", "Worker.DS", "job-1")
        self.assertIn("Worker.DS", env)
        self.assertIn("job-1", env)

    def test_state_envelope_contains_request_id(self):
        env = _state_envelope("https://ex", "user", "pass", "REQ-001")
        self.assertIn("REQ-001", env)
        self.assertIn("getRequestState", env)

    def test_search_envelope_contains_query_text(self):
        env = _search_envelope("https://ex", "user", "pass", "dDocTitle <starts> `file_worker`")
        self.assertIn("file_worker", env)
        self.assertIn("GET_SEARCH_RESULTS", env)

    def test_get_file_envelope_contains_file_id(self):
        env = _get_file_envelope("https://ex", "user", "pass", "999")
        self.assertIn("999", env)
        self.assertIn("GET_FILE", env)

    def test_submit_envelope_escapes_xml_chars(self):
        env = _submit_envelope("https://ex", "u", "p<>&", "DS", "j")
        self.assertIn("p&lt;&gt;&amp;", env)


class TestPostNetworkErrors(unittest.TestCase):
    def _client(self):
        return BICCExtractClient(
            {"base_url": "https://example.oraclecloud.com", "username": "u", "password": "p"}
        )

    @mock.patch("requests.Session.post")
    def test_timeout_raises_extract_error(self, mock_post):
        mock_post.side_effect = requests.exceptions.Timeout("timed out")
        with self.assertRaises(ExtractError) as ctx:
            self._client().submit("DS.Worker", "job-1")
        self.assertIn("timed out", str(ctx.exception))

    @mock.patch("requests.Session.post")
    def test_connection_error_raises_extract_error(self, mock_post):
        mock_post.side_effect = requests.exceptions.ConnectionError("conn refused")
        with self.assertRaises(ExtractError) as ctx:
            self._client().submit("DS.Worker", "job-1")
        self.assertIn("connection error", str(ctx.exception))

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.close")
    @mock.patch("requests.Session.post")
    def test_dropped_connection_is_retried_on_a_new_connection(
        self, mock_post, mock_close, mock_sleep
    ):
        mock_post.side_effect = [
            requests.exceptions.ConnectionError(
                "('Connection aborted.', RemoteDisconnected("
                "'Remote end closed connection without response'))"
            ),
            _FakeResponse(200, "<root><state>SUCCEEDED</state></root>"),
        ]
        state = self._client().poll("REQ-001", poll_interval=0)
        self.assertEqual(state, "SUCCEEDED")
        self.assertEqual(mock_post.call_count, 2)
        # Pooled connections are dropped before the retry so it uses a fresh one.
        mock_close.assert_called_once()
        mock_sleep.assert_called_once_with(CONNECTION_RETRY_BACKOFF_SECONDS)

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_gives_up_after_max_tries(self, mock_post, _sleep):
        mock_post.side_effect = requests.exceptions.ConnectionError("conn reset")
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("connection error", str(ctx.exception))
        self.assertEqual(mock_post.call_count, CONNECTION_RETRY_MAX_TRIES)

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_submit_is_never_retried(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            requests.exceptions.ConnectionError("conn reset"),
            _FakeResponse(200, "<root><requestId><value>REQ-001</value></requestId></root>"),
        ]
        with self.assertRaises(ExtractError):
            self._client().submit("DS.Worker", "job-1")
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_connect_timeout_is_not_retried(self, mock_post, mock_sleep):
        # ConnectTimeout is both a ConnectionError and a Timeout; timeouts are not retried.
        mock_post.side_effect = requests.exceptions.ConnectTimeout("connect timed out")
        with self.assertRaises(ExtractError) as ctx:
            self._client().download("123")
        self.assertIn("timed out", str(ctx.exception))
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.put")
    def test_create_job_dropped_connection_is_retried(self, mock_put, _sleep):
        mock_put.side_effect = [
            requests.exceptions.ConnectionError("conn reset"),
            _FakeResponse(200, json.dumps({"status": "SUCCESS", "id": "job-123"})),
        ]
        job_id = self._client().create_bicc_job("W.DS", "2020-01-01T00:00:00.000")
        self.assertEqual(job_id, "job-123")
        self.assertEqual(mock_put.call_count, 2)

    @mock.patch("tap_oracle_fusion.bicc_extract.time.sleep", return_value=None)
    @mock.patch("requests.Session.post")
    def test_multi_file_extract_survives_dropped_connection_before_second_file(
        self, mock_post, _sleep
    ):
        def file_response(zip_bytes):
            body, ct = _make_multipart_body([
                ({"content-type": "text/xml"}, b"<root/>"),
                ({"content-type": "application/zip"}, zip_bytes),
            ])
            return _FakeResponse(200, content=body, headers={"Content-Type": ct})

        file1 = _make_zip_bytes({"a.csv": "ID,NAME\n1,x\n"})
        file2 = _make_zip_bytes({"b.csv": "ID,NAME\n2,y\n"})
        mock_post.side_effect = [
            file_response(file1),
            # The connection sat idle while file 1's rows were written and was closed.
            requests.exceptions.ConnectionError("Remote end closed connection without response"),
            file_response(file2),
        ]
        files = [ExtractFile("file_w_ds-1.zip", "1"), ExtractFile("file_w_ds-2.zip", "2")]
        rows = list(self._client()._iter_rows_from_files(files, "REQ-001"))
        self.assertEqual([r["ID"] for r in rows], ["1", "2"])
        self.assertEqual(mock_post.call_count, 3)


if __name__ == "__main__":
    unittest.main()
