"""Unit tests for core WhatsApp Outreach Engine modules."""

import csv
import os
import tempfile
import unittest

from core.contact_loader import (
    export_cleaned_contacts,
    load_blacklist,
    load_contacts,
    load_processed_numbers,
    normalize_phone,
    record_excluded_number,
    record_sent_number,
)
from core.reports import generate_campaign_reports
from core.scheduler import CampaignScheduler
from core.spintax import interpolate_variables, parse_spintax, render_message
from core.templates import delete_template, load_templates, save_template


class SpintaxTests(unittest.TestCase):
    def test_parse_spintax_resolves_nested_choices(self):
        result = parse_spintax("{{Hi|Hi}|Hi} {there|there}")
        self.assertEqual(result, "Hi there")

    def test_interpolate_variables_handles_defaults_and_backslashes(self):
        msg = interpolate_variables(
            "Hello {Name}, welcome to {Company} {Unused}!",
            {"name": "", "company": r"ACME \1 Corp"},
            default_name="Friend",
        )
        self.assertEqual(msg, r"Hello Friend, welcome to ACME \1 Corp !")

    def test_render_message_combines_variables_and_spintax(self):
        rendered = render_message(
            "  {Hi|Hi} {name}, code={code}  ",
            {"name": "Sadman", "code": "VIP"},
        )
        self.assertEqual(rendered, "Hi Sadman, code=VIP")


class ContactLoaderTests(unittest.TestCase):
    def test_normalize_phone_bangladesh_and_international(self):
        self.assertEqual(normalize_phone("01712-345678"), "8801712345678")
        self.assertEqual(normalize_phone("1712345678"), "8801712345678")
        self.assertEqual(normalize_phone("+8801712345678"), "8801712345678")
        self.assertEqual(normalize_phone("+1 (415) 555-0199"), "14155550199")
        self.assertIsNone(normalize_phone("12345"))
        self.assertIsNone(normalize_phone("not-a-phone"))

    def test_load_contacts_deduplicates_txt_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt_path = os.path.join(tmp, "leads.txt")
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write("# comment\n01711000001, Alice\n+8801711000001, Alice Dup\n01811000002\n")

            contacts = load_contacts(txt_path)
            self.assertEqual(len(contacts), 2)
            self.assertEqual(contacts[0]["phone"], "8801711000001")
            self.assertEqual(contacts[0]["name"], "Alice")
            self.assertEqual(contacts[1]["phone"], "8801811000002")

            csv_path = os.path.join(tmp, "leads.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Mobile", "Customer"])
                writer.writerow(["01911000003", "Bob"])
                writer.writerow(["bad", "Skip"])

            csv_contacts = load_contacts(csv_path)
            self.assertEqual(len(csv_contacts), 1)
            self.assertEqual(csv_contacts[0]["phone"], "8801911000003")
            self.assertEqual(csv_contacts[0]["name"], "Bob")

    def test_history_blacklist_and_cleaned_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            contacts_path = os.path.join(tmp, "contacts.txt")
            with open(contacts_path, "w", encoding="utf-8") as f:
                f.write("01711000001, SentUser\n01711000002, ExcludedUser\n01711000003, Blacklisted\n01711000004, CleanUser\n")

            history_path = os.path.join(tmp, "sent_history.txt")
            record_sent_number(history_path, "8801711000001")
            record_excluded_number(history_path, "8801711000002")

            blacklist_path = os.path.join(tmp, "blacklist.txt")
            with open(blacklist_path, "w", encoding="utf-8") as f:
                f.write("01711000003\n")

            processed = load_processed_numbers(history_path)
            self.assertEqual(processed, {"8801711000001", "8801711000002"})
            self.assertEqual(load_blacklist(blacklist_path), {"8801711000003"})

            out_csv = os.path.join(tmp, "clean.csv")
            summary = export_cleaned_contacts(
                contacts_path,
                out_csv,
                history_path,
                blacklist_file=blacklist_path,
            )
            self.assertEqual(summary["total_parsed"], 4)
            self.assertEqual(summary["clean_count"], 2)  # Sent + Blacklisted removed in export
            self.assertEqual(summary["removed_history"], 1)
            self.assertEqual(summary["removed_blacklist"], 1)
            self.assertTrue(os.path.isfile(out_csv))


class TemplateAndReportTests(unittest.TestCase):
    def test_template_crud_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpl_file = os.path.join(tmp, "templates.json")
            defaults = load_templates(tpl_file)
            self.assertGreaterEqual(len(defaults), 1)

            save_template("Promo", "  Hi {name}!  ", tpl_file)
            loaded = load_templates(tpl_file)
            self.assertEqual(loaded["Promo"], "Hi {name}!")

            self.assertTrue(delete_template("Promo", tpl_file))
            self.assertFalse(delete_template("NonExistent", tpl_file))

    def test_generate_campaign_reports_escapes_html_and_writes_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = [
                {
                    "timestamp": "2026-11-26 17:00:00",
                    "phone": "8801711000004",
                    "name": 'Alice <script>alert("x")</script>',
                    "status": "SENT",
                    "notes": "Delivered",
                    "message_preview": 'Hello "Alice" & team',
                },
                {
                    "timestamp": "2026-11-26 17:00:10",
                    "phone": "8801711000005",
                    "name": "",
                    "status": "NOT_ON_WHATSAPP",
                    "notes": "Unregistered",
                    "message_preview": "Hi",
                },
            ]
            paths = generate_campaign_reports(records, tmp, campaign_name='Run <1>')
            self.assertTrue(os.path.isfile(paths["csv"]))
            self.assertTrue(os.path.isfile(paths["html"]))

            with open(paths["html"], "r", encoding="utf-8") as f:
                html_body = f.read()
            self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", html_body)
            self.assertIn("<title>Run &lt;1&gt; - Session Telemetry</title>", html_body)
            self.assertNotIn('<script>alert("x")</script>', html_body)


class SchedulerTests(unittest.TestCase):
    def test_schedule_at_validates_time_format_and_cancels(self):
        scheduler = CampaignScheduler()
        with self.assertRaises(ValueError):
            scheduler.schedule_at("invalid", lambda: None)
        with self.assertRaises(ValueError):
            scheduler.schedule_at("25:99", lambda: None)

        scheduler.schedule_countdown(10, lambda: None, label="in 10s")
        self.assertTrue(scheduler.is_active())
        self.assertEqual(scheduler.get_target_display(), "in 10s")
        scheduler.cancel()
        self.assertFalse(scheduler.is_active())


if __name__ == "__main__":
    unittest.main()
