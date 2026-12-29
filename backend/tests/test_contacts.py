import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from schemas.contacts import DecisionMakerContact, LeadContacts
from tools.contact_storage import load_keep_leads, save_contacts_outputs
from tools.contact_tool import (
    _extract_fullenrich_phone,
    collect_contacts_for_company,
    fullenrich_find_phones_batch,
)


class TestContactsPipeline(unittest.TestCase):
    def test_load_keep_leads_filters_tiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            csv_path = out_dir / "scored.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["company_name", "domain", "tier", "total_score"])
                writer.writeheader()
                writer.writerow({"company_name": "HighCo", "domain": "high.io", "tier": "high", "total_score": 14})
                writer.writerow({"company_name": "MedCo", "domain": "med.io", "tier": "medium", "total_score": 10})
                writer.writerow({"company_name": "WatchCo", "domain": "watch.io", "tier": "watchlist", "total_score": 7})
                writer.writerow({"company_name": "RejCo", "domain": "rej.io", "tier": "reject", "total_score": 3})

            keep = load_keep_leads(outputs_dir=out_dir)
            self.assertEqual([r["domain"] for r in keep], ["high.io", "med.io"])

    def test_waterfall_stops_when_tomba_succeeds_and_skips_phone_by_default(self):
        person = DecisionMakerContact(
            full_name="Jane Doe",
            first_name="Jane",
            last_name="Doe",
            title="CEO",
            linkedin_url="https://www.linkedin.com/in/janedoe",
        )
        found = person.model_copy(
            update={"email": "jane@acme.io", "email_status": "valid", "email_source": "tomba_linkedin"}
        )

        with (
            patch("tools.contact_tool.discover_decision_makers_serper", new=AsyncMock(return_value=[person])),
            patch("tools.contact_tool.tomba_find_email", new=AsyncMock(return_value=(found, False))) as mock_tomba,
            patch("tools.contact_tool.hunter_find_email", new=AsyncMock()) as mock_hunter,
            patch("tools.contact_tool.apollo_match_person", new=AsyncMock()) as mock_apollo,
            patch("tools.contact_tool.tomba_find_phone", new=AsyncMock()) as mock_phone,
        ):
            res = asyncio.run(
                collect_contacts_for_company(
                    company_name="Acme",
                    domain="acme.io",
                    tier="medium",
                    total_score=10,
                    include_phone=False,
                    pace_seconds=0,
                )
            )
            mock_tomba.assert_called_once()
            mock_hunter.assert_not_called()
            mock_apollo.assert_not_called()
            mock_phone.assert_not_called()
            self.assertEqual(res.decision_makers[0].email, "jane@acme.io")

    def test_waterfall_falls_back_to_hunter_on_tomba_429(self):
        person = DecisionMakerContact(
            full_name="John Smith",
            first_name="John",
            last_name="Smith",
            title="CTO",
            linkedin_url="https://www.linkedin.com/in/johnsmith",
        )
        hunter_found = person.model_copy(
            update={"email": "john@acme.io", "email_status": "valid", "email_source": "hunter"}
        )

        with (
            patch("tools.contact_tool.discover_decision_makers_serper", new=AsyncMock(return_value=[person])),
            patch("tools.contact_tool.tomba_find_email", new=AsyncMock(return_value=(person, True))),
            patch("tools.contact_tool.hunter_find_email", new=AsyncMock(return_value=hunter_found)) as mock_hunter,
            patch("tools.contact_tool.apollo_match_person", new=AsyncMock()) as mock_apollo,
        ):
            res = asyncio.run(
                collect_contacts_for_company(
                    company_name="Acme",
                    domain="acme.io",
                    tier="high",
                    total_score=13,
                    pace_seconds=0,
                )
            )
            mock_hunter.assert_called_once()
            mock_apollo.assert_not_called()
            self.assertEqual(res.decision_makers[0].email_source, "hunter")
            self.assertEqual(res.errors.get("tomba"), "rate_limited_429")

    def test_save_contacts_outputs_creates_csv_json_xlsx(self):
        lead = LeadContacts(
            company_name="Acme",
            domain="acme.io",
            tier="high",
            total_score=14,
            decision_makers=[
                DecisionMakerContact(
                    full_name="Jane Doe",
                    first_name="Jane",
                    last_name="Doe",
                    title="CEO",
                    email="jane@acme.io",
                    email_status="valid",
                    email_source="tomba_linkedin",
                    linkedin_url="https://www.linkedin.com/in/janedoe",
                    confidence=98,
                )
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            csv_path, json_path, xlsx_path = save_contacts_outputs([lead], outputs_dir=Path(tmp))
            self.assertTrue(csv_path.exists())
            self.assertTrue(json_path.exists())
            self.assertTrue(xlsx_path.exists())
            with csv_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["email"], "jane@acme.io")

    def test_extract_fullenrich_phone_prefers_mobile(self):
        v2_payload = {
            "most_probable_phone": {
                "number": "+1 425-786-8281",
                "line_type": "MOBILE",
                "ownership_match": "CONFIRMED",
            },
            "phones": [
                {"number": "+1 765-521-3688", "line_type": "LANDLINE"},
                {"number": "+1 765-465-5218", "line_type": "MOBILE", "ownership_match": "MISMATCH"},
                {"number": "+1 425-786-8281", "line_type": "MOBILE", "ownership_match": "CONFIRMED"},
            ],
        }
        self.assertEqual(_extract_fullenrich_phone(v2_payload), ("+1 425-786-8281", "MOBILE"))
        # Fallback skips MISMATCH entries.
        mismatch_only = {
            "most_probable_phone": None,
            "phones": [
                {"number": "+1 765-465-5218", "line_type": "MOBILE", "ownership_match": "MISMATCH"},
                {"number": "+1 415-555-0199", "line_type": "LANDLINE"},
            ],
        }
        self.assertEqual(_extract_fullenrich_phone(mismatch_only), ("+1 415-555-0199", "LANDLINE"))
        self.assertEqual(_extract_fullenrich_phone({"most_probable_phone": "+491701234567"}), ("+491701234567", "MOBILE"))
        self.assertEqual(_extract_fullenrich_phone({}), (None, None))

    def test_fullenrich_find_phones_batch_updates_missing_only(self):
        lead = LeadContacts(
            company_name="Acme",
            domain="acme.io",
            tier="high",
            total_score=14,
            decision_makers=[
                DecisionMakerContact(
                    full_name="Jane Doe",
                    first_name="Jane",
                    last_name="Doe",
                    linkedin_url="https://www.linkedin.com/in/janedoe",
                    email="jane@acme.io",
                ),
                DecisionMakerContact(
                    full_name="Already Has Phone",
                    first_name="Bob",
                    last_name="Ray",
                    linkedin_url="https://www.linkedin.com/in/bobray",
                    phone="+14155550001",
                    phone_type="MOBILE",
                    phone_source="manual",
                ),
            ],
        )

        class _FakeResp:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self._body = body
                self.text = str(body)

            def json(self):
                return self._body

        fake_client = AsyncMock()
        fake_client.post.return_value = _FakeResp(200, {"enrichment_id": "enr-123"})
        # Simulate FullEnrich returning HTTP 402 CREDITS_INSUFFICIENT with partial results.
        fake_client.get.side_effect = [
            _FakeResp(200, {"status": "IN_PROGRESS", "data": []}),
            _FakeResp(
                402,
                {
                    "status": "CREDITS_INSUFFICIENT",
                    "data": [
                        {
                            "custom": {"ref": "0:0"},
                            "contact_info": {
                                "most_probable_phone": {
                                    "number": "+14155550123",
                                    "line_type": "MOBILE",
                                    "ownership_match": "CONFIRMED",
                                },
                                "phones": [{"number": "+14155550123", "line_type": "MOBILE"}],
                            },
                        }
                    ],
                },
            ),
        ]

        found = asyncio.run(
            fullenrich_find_phones_batch(
                [lead],
                api_key="test-key",
                poll_interval_sec=0,
                max_wait_sec=5,
                client=fake_client,
            )
        )
        self.assertEqual(found, 1)
        # Only the contact missing a phone should be submitted.
        sent_data = fake_client.post.call_args.kwargs["json"]["data"]
        self.assertEqual(len(sent_data), 1)
        self.assertEqual(sent_data[0]["enrich_fields"], ["contact.phones"])
        self.assertEqual(lead.decision_makers[0].phone, "+14155550123")
        self.assertEqual(lead.decision_makers[0].phone_type, "MOBILE")
        self.assertEqual(lead.decision_makers[0].phone_source, "fullenrich")
        self.assertEqual(lead.decision_makers[1].phone, "+14155550001")


if __name__ == "__main__":
    unittest.main()
