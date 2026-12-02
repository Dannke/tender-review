import copy
import hashlib
from email.message import Message
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from procurement.conditions import materialize
from procurement.domain import InputError
from procurement.fixtures import espo_release, load_fixture, FIXTURES
from procurement.source import BASE, MAX_BYTES, SourceError, canonical_digest, fetch_process, parse_release, read_package, target


class SourceContract(TestCase):
    def test_allowed_targets_and_invalid_formats(self):
        ocid = "ocds-h6vhtk-051bce"
        self.assertEqual(target(" " + ocid + " "), ("process", ocid))
        self.assertEqual(target(f"{BASE}/Notice/084772-2025?utm_source=x"), ("notice", "084772-2025"))
        for value in ("", "http://www.find-tender.service.gov.uk/Notice/084772-2025",
                      "https://example.org/Notice/084772-2025", "https://example.org@www.find-tender.service.gov.uk/Notice/084772-2025",
                      BASE + "/foo", BASE + ":444/Notice/084772-2025", BASE + "/Notice/084772-2025/PDF"):
            with self.subTest(value=value), self.assertRaises(InputError):
                target(value)

    def test_package_filters_foreign_process_and_reports_empty(self):
        ocid = "ocds-h6vhtk-051bce"
        original = espo_release("084772-2025")
        foreign = {**original, "ocid": "ocds-h6vhtk-000000"}
        self.assertEqual(fetch_process(ocid, lambda _: {"releases": [foreign, original]}), (ocid, [original]))
        for data in ({"releases": []}, {"releases": [foreign]}):
            with self.assertRaises(SourceError) as error:
                fetch_process(ocid, lambda _: data)
            self.assertEqual(error.exception.code, "source_empty")

    def test_rejects_foreign_next_page_without_fetching_it(self):
        original = espo_release("084772-2025")
        reader = MagicMock(return_value={"releases": [original], "links": {"next": "https://example.org/"}})
        with self.assertRaises(SourceError):
            fetch_process(original["ocid"], reader)
        self.assertEqual(reader.call_count, 1)

    def test_network_errors_have_distinct_codes(self):
        url = BASE + "/api/1.0/ocdsReleasePackages/084772-2025"
        responses = [
            (HTTPError(url, 404, "", None, None), 502, "source_404"),
            (HTTPError(url, 429, "", None, None), 503, "source_rate"),
            (HTTPError(url, 503, "", None, None), 503, "source_http"),
            (HTTPError(url, 302, "", None, None), 502, "source_redirect"),
            (URLError(TimeoutError()), 504, "source_timeout"),
            (URLError(OSError()), 503, "source_network"),
        ]
        for failure, status, code in responses:
            with self.subTest(code=code), patch("procurement.source.build_opener") as opener:
                opener.return_value.open.side_effect = failure
                with self.assertRaises(SourceError) as error:
                    read_package(url)
                self.assertEqual((error.exception.status, error.exception.code), (status, code))

    def test_bounds_and_json_format(self):
        for body, error_code in ((b"{", "source_json"), (b"x" * (MAX_BYTES + 1), "source_format")):
            with self.subTest(code=error_code), patch("procurement.source.build_opener") as opener:
                stream = opener.return_value.open.return_value.__enter__.return_value
                stream.status = 200
                stream.headers = Message()
                stream.headers["Content-Type"] = "application/json"
                stream.read.return_value = body
                with self.assertRaises(SourceError) as error:
                    read_package(BASE)
                self.assertEqual(error.exception.code, error_code)
                stream.read.assert_called_once_with(MAX_BYTES + 1)

    def test_manifest_matches_original_bytes_and_publication_list(self):
        manifest = load_fixture("public", "manifest")
        self.assertEqual(len(manifest["files"]), 3)
        for record in manifest["files"]:
            with self.subTest(file=record["file"]):
                path = FIXTURES / "public" / record["file"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), record["sha256"])
                package = load_fixture("public", path.stem)
                self.assertEqual({r["id"] for r in package["releases"]}, set(record["release_ids"]))
                self.assertTrue(all(r["ocid"] == record["ocid"] for r in package["releases"]))
                self.assertEqual(package["publisher"], record["publisher"])


class PublishedConditions(TestCase):
    def test_two_public_processes_against_independent_expectations(self):
        expected = load_fixture("public", "expected")
        for sample in expected:
            package = load_fixture("public", sample["file"])
            records = [parse_release(r) for r in package["releases"]]
            for release in sample["releases"]:
                with self.subTest(id=release["id"]):
                    parsed = next(item for item in records if item.id == release["id"])
                    self.assertEqual(parsed.fields["submission"][1], release["submission"])
                    self.assertEqual(parsed.fields["questions"][1], release["questions"])
        espo = [parse_release(r) for r in load_fixture("public", "espo")["releases"]]
        full = materialize(espo)
        first = materialize([r for r in espo if r.id == "084772-2025"])
        self.assertEqual(full["outcome"]["status"], "awarded")
        self.assertEqual([r["id"] for r in full["latest"]], ["086076-2025"])
        self.assertEqual({key for key, field in full["fields"].items() if field["value"] != first["fields"][key]["value"]},
                         {"submission", "questions"})
        self.assertEqual(materialize(list(reversed(espo))), full)
        aberdeen = materialize([parse_release(r) for r in load_fixture("public", "aberdeen")["releases"]])
        self.assertIsNone(aberdeen["fields"]["questions"]["value"])
        self.assertIsNone(aberdeen["fields"]["questions"]["issue"])

    def test_partial_and_explicit_null_preserve_last_known_origin(self):
        original = espo_release("084772-2025")
        update = espo_release("086076-2025")
        update["tender"].pop("enquiryPeriod")
        partial = materialize([parse_release(r) for r in (update, original)])
        self.assertEqual(partial["fields"]["questions"]["release"][0]["id"], original["id"])
        self.assertIsNone(partial["fields"]["questions"]["issue"])
        for value in (None, "2026-01-19T17:00:00", "не дата"):
            update["tender"]["enquiryPeriod"] = {"endDate": value}
            invalid = materialize([parse_release(r) for r in (update, original)])
            self.assertEqual(invalid["fields"]["questions"]["value"], partial["fields"]["questions"]["value"])
            self.assertTrue(invalid["fields"]["questions"]["issue"])

    def test_equal_instants_match_but_conflicting_lots_and_tags_are_not_guessed(self):
        original = espo_release("084772-2025")
        shifted = copy.deepcopy(original)
        shifted["id"] = "090000-2025"
        shifted["tender"]["tenderPeriod"]["endDate"] = "2026-01-22T13:00:00+01:00"
        records = [parse_release(r) for r in (original, shifted)]
        match = materialize(records)
        self.assertIsNone(match["fields"]["submission"]["issue"])
        self.assertEqual(len(match["fields"]["submission"]["release"]), 2)
        shifted["tender"]["tenderPeriod"]["endDate"] = "2026-01-22T13:05:00+01:00"
        conflict = materialize([records[0], parse_release(shifted)])
        self.assertTrue(conflict["fields"]["submission"]["issue"])
        self.assertIsNone(conflict["fields"]["submission"]["value"])
        shifted["tender"]["lots"] = [{"tenderPeriod": {"endDate": "2026-01-22T11:00:00Z"}}]
        self.assertEqual(parse_release(shifted).fields["submission"][0], "invalid")
        shifted["tag"] = ["tender", "award"]
        self.assertEqual(parse_release(shifted).kind, "ambiguous")
        shifted["tag"] = ["futureStage"]
        self.assertEqual(parse_release(shifted).kind, "unknown")

    def test_duplicate_detection_uses_canonical_json(self):
        self.assertEqual(canonical_digest({"b": {"a": 1, "b": 2}, "a": []}),
                         canonical_digest({"a": [], "b": {"b": 2, "a": 1}}))
