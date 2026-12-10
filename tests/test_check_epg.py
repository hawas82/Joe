import gzip
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_epg  # noqa: E402


SAMPLE_CONFIG = check_epg.WatchlistConfig(
    epg_url="https://epg.ovh/pltv.gz",
    timezone_name="Europe/Warsaw",
    retention_days=30,
    items=(
        check_epg.WatchItem(
            id="czekajac-na-joe",
            name="Czekając na Joe (Touching the Void, 2003)",
            title_patterns=("czekajac na joe", "touching the void"),
            desc_keywords=("siula grande", "joe simpson"),
            years=(2003, 2004),
            channels=(),
        ),
    ),
)


def make_xmltv(programmes_xml: str, channels_xml: str | None = None) -> bytes:
    if channels_xml is None:
        channels_xml = (
            '<channel id="Film Mania"><display-name lang="pl">Film Mania</display-name></channel>'
            '<channel id="TVP 1"><display-name lang="pl">TVP 1</display-name></channel>'
            '<channel id="ch.planete"><display-name lang="pl">Planete+</display-name></channel>'
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<tv>\n"
        f"{channels_xml}\n"
        f"{programmes_xml}\n"
        "</tv>\n"
    )
    return xml.encode("utf-8")


class NormalizeTextTests(unittest.TestCase):
    def test_polish_diacritics_and_l_stroke(self) -> None:
        self.assertEqual(check_epg.normalize_text("Łódź, Żółć, Źdźbło!"), "lodz, zolc, zdzblo!")
        self.assertEqual(check_epg.normalize_text("  CZEKAJĄC   NA  JOE  "), "czekajac na joe")
        self.assertEqual(check_epg.normalize_text("Łukasz Świątek"), "lukasz swiatek")

    def test_non_nfkd_latin_chars(self) -> None:
        self.assertEqual(check_epg.normalize_text("Đorđe Øresund Straße"), "dorde oresund strasse")


class ParseXmltvTimeTests(unittest.TestCase):
    def test_positive_and_negative_offsets_including_half_hour(self) -> None:
        self.assertEqual(
            check_epg.parse_xmltv_time("20261210200000 +0100"),
            datetime(2026, 12, 10, 19, 0, 0, tzinfo=timezone.utc),
        )
        # -0230 must subtract both 2h and 30m -> add 2h30m to reach UTC
        self.assertEqual(
            check_epg.parse_xmltv_time("20261210200000 -0230"),
            datetime(2026, 12, 10, 22, 30, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            check_epg.parse_xmltv_time("20261210200000 +0230"),
            datetime(2026, 12, 10, 17, 30, 0, tzinfo=timezone.utc),
        )

    def test_z_and_naive_fallback(self) -> None:
        self.assertEqual(
            check_epg.parse_xmltv_time("20261210200000 Z"),
            datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc),
        )
        warsaw = check_epg.ZoneInfo("Europe/Warsaw")
        self.assertEqual(
            check_epg.parse_xmltv_time("202607102000", default_tz=warsaw),
            datetime(2026, 7, 10, 18, 0, 0, tzinfo=timezone.utc),
        )


class ScanEpgTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 10, 18, 0, 0, tzinfo=timezone.utc)

    def test_title_variants_desc_fallback_years_and_time_filtering(self) -> None:
        progs = """
        <programme start="20261210150000 +0100" stop="20261210170000 +0100" channel="Film Mania">
            <title lang="pl">Czekając na Joe</title>
            <date>2003</date>
        </programme>
        <programme start="20261210183000 +0100" stop="20261210203000 +0100" channel="Film Mania">
            <title lang="pl">CZEKAJĄC NA JOE</title>
            <desc lang="pl">G: dokument. R: 2003.</desc>
        </programme>
        <programme start="20261211210000 +0100" stop="20261211230000 +0100" channel="Film Mania">
            <title lang="pl">Kino wieczorne: Czekając na Joe!</title>
            <date>2004</date>
        </programme>
        <programme start="20261212200000 +0100" stop="20261212220000 +0100" channel="ch.planete">
            <title lang="pl">Inny tytuł polski</title>
            <title lang="en">Touching the Void</title>
            <desc lang="pl">Opowieść górska.</desc>
        </programme>
        <programme start="20261213190000 +0100" stop="20261213210000 +0100" channel="TVP 1">
            <title lang="pl">Dramat w Andach</title>
            <desc lang="pl">Historia wspinaczki na Siula Grande z udziałem Joe Simpsona.</desc>
            <date>2003</date>
        </programme>
        <programme start="20261214190000 +0100" stop="20261214210000 +0100" channel="TVP 1">
            <title lang="pl">Czekając na Joe</title>
            <date>1995</date>
        </programme>
        """
        raw = make_xmltv(progs)
        matches, stats = check_epg.scan_epg(raw, SAMPLE_CONFIG, now_utc=self.now)

        self.assertEqual(stats.channels_count, 3)
        self.assertEqual(stats.programmes_count, 6)
        # First skipped (ended at 16:00Z <= 18:00Z); last skipped (wrong year 1995)
        self.assertEqual(len(matches), 4)

        self.assertEqual(matches[0].channel_name, "Film Mania")  # ongoing (17:30Z..19:30Z)
        self.assertEqual(matches[0].match_reason, "title")
        self.assertEqual(matches[0].year, 2003)

        self.assertEqual(matches[1].channel_name, "Film Mania")
        self.assertEqual(matches[1].year, 2004)

        self.assertEqual(matches[2].channel_name, "Planete+")
        self.assertIsNone(matches[2].year)  # missing year allowed
        self.assertIn("Touching the Void", matches[2].title)

        self.assertEqual(matches[3].channel_name, "TVP 1")
        self.assertEqual(matches[3].match_reason, "description")

    def test_gzipped_and_channel_filter(self) -> None:
        progs = """
        <programme start="20261212200000 +0100" stop="20261212220000 +0100" channel="Film Mania">
            <title lang="pl">Czekając na Joe</title>
            <date>2003</date>
        </programme>
        <programme start="20261212210000 +0100" stop="20261212230000 +0100" channel="TVP 1">
            <title lang="pl">Czekając na Joe</title>
            <date>2003</date>
        </programme>
        """
        gz_bytes = gzip.compress(make_xmltv(progs))
        filtered_cfg = check_epg.WatchlistConfig(
            epg_url="https://epg.ovh/pltv.gz",
            timezone_name="Europe/Warsaw",
            retention_days=30,
            items=(
                check_epg.WatchItem(
                    id="czekajac-na-joe",
                    name="Joe",
                    title_patterns=("czekajac na joe",),
                    desc_keywords=(),
                    years=(2003,),
                    channels=("film mania",),
                ),
            ),
        )
        matches, _ = check_epg.scan_epg(gz_bytes, filtered_cfg, now_utc=self.now)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].channel_name, "Film Mania")


class DeduplicationTests(unittest.TestCase):
    def _make_match(
        self,
        *,
        channel: str = "Film Mania",
        start_utc: datetime = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc),
    ) -> check_epg.BroadcastMatch:
        return check_epg.BroadcastMatch(
            item_id="czekajac-na-joe",
            item_name="Czekając na Joe",
            channel_id=channel,
            channel_name=channel,
            title="Czekając na Joe",
            matched_title="Czekając na Joe",
            start_utc=start_utc,
            stop_utc=start_utc + timedelta(hours=2),
            year=2003,
            category="dokument",
            country="UK",
            desc="Opis filmu.",
            match_reason="title",
        )

    def test_exact_shift_replay_channel_and_retention(self) -> None:
        now = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
        base = self._make_match()
        old_entry_dt = now - timedelta(days=45)
        state = {
            "version": 1,
            "notified": {
                check_epg.build_dedup_key("czekajac-na-joe", "Film Mania", old_entry_dt): {
                    "item_id": "czekajac-na-joe",
                    "channel": "Film Mania",
                    "channel_norm": "film mania",
                    "start_utc": old_entry_dt.isoformat(),
                }
            },
        }
        state = check_epg.record_notified(state, [base], now_utc=now, retention_days=30)
        # Old 45-day entry pruned, new entry kept
        self.assertEqual(len(state["notified"]), 1)

        # Exact same broadcast -> skipped
        self.assertTrue(check_epg.is_already_notified(base, state))
        # Shifted by +10 minutes -> skipped
        shifted = self._make_match(start_utc=base.start_utc + timedelta(minutes=10))
        self.assertTrue(check_epg.is_already_notified(shifted, state))
        # Replay 3 hours later -> NOT skipped
        replay = self._make_match(start_utc=base.start_utc + timedelta(hours=3))
        self.assertFalse(check_epg.is_already_notified(replay, state))
        # Different channel at same time -> NOT skipped
        other_ch = self._make_match(channel="Planete+")
        self.assertFalse(check_epg.is_already_notified(other_ch, state))


class IcsTests(unittest.TestCase):
    def test_ics_format_escaping_folding_and_valarm(self) -> None:
        long_desc = "Żółć, gęślą jaźń; " * 12 + "backslash \\ oraz\nnowa linia"
        match = check_epg.BroadcastMatch(
            item_id="czekajac-na-joe",
            item_name="Czekając na Joe",
            channel_id="Film Mania",
            channel_name="Film Mania",
            title="Czekając na Joe — dokument, Góry; Edycja Specjalna",
            matched_title="Czekając na Joe",
            start_utc=datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc),
            stop_utc=datetime(2026, 12, 15, 21, 50, tzinfo=timezone.utc),
            year=2003,
            category="film dokumentalny",
            country="Wielka Brytania",
            desc=long_desc,
            match_reason="title",
        )
        ics_bytes = check_epg.build_ics(
            [match], now_utc=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        )
        # Must decode cleanly as UTF-8 (never split multibyte chars across folds)
        ics_text = ics_bytes.decode("utf-8")
        self.assertTrue(ics_text.endswith("\r\n"))
        for raw_line in ics_text.split("\r\n")[:-1]:
            self.assertLessEqual(len(raw_line.encode("utf-8")), 75)

        unfolded = ics_text.replace("\r\n ", "")
        self.assertIn("BEGIN:VCALENDAR", unfolded)
        self.assertIn("BEGIN:VEVENT", unfolded)
        self.assertIn("BEGIN:VALARM", unfolded)
        self.assertIn("TRIGGER:-PT30M", unfolded)
        self.assertIn(r"Czekając na Joe — dokument\, Góry\; Edycja Specjalna", unfolded)
        self.assertIn(r"backslash \\ oraz\nnowa linia", unfolded)


class EmailAndTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.smtp = check_epg.load_smtp_config(
            {
                "SMTP_HOST": "",
                "SMTP_PORT": "",
                "SMTP_USER": "sender@example.com",
                "SMTP_PASSWORD": "app-password",
                "EMAIL_TO": "a@example.com, b@example.com",
                "EMAIL_FROM": "",
            }
        )

    def test_smtp_config_defaults_and_recipients(self) -> None:
        self.assertEqual(self.smtp.host, "smtp.gmail.com")
        self.assertEqual(self.smtp.port, 465)
        self.assertEqual(self.smtp.email_to, ("a@example.com", "b@example.com"))
        self.assertEqual(self.smtp.email_from, "TV Alert (EPG) <sender@example.com>")

    def test_build_alert_email_single_and_multiple(self) -> None:
        m1 = check_epg.BroadcastMatch(
            item_id="czekajac-na-joe",
            item_name="Czekając na Joe",
            channel_id="Film Mania",
            channel_name="Film Mania",
            title="Czekając na Joe",
            matched_title="Czekając na Joe",
            start_utc=datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc),
            stop_utc=datetime(2026, 12, 15, 21, 50, tzinfo=timezone.utc),
            year=2003,
            category="dokument",
            country="UK",
            desc="Opis <test>",
            match_reason="title",
        )
        msg1 = check_epg.build_alert_email([m1], smtp=self.smtp)
        parsed1 = BytesParser(policy=policy.default).parsebytes(msg1.as_bytes())
        self.assertIn("[TV Alert] Czekając na Joe — Film Mania", parsed1["Subject"])
        attachments = list(parsed1.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_filename(), "emisje-tv.ics")
        html_part = parsed1.get_body(preferencelist=("html",)).get_content()
        self.assertIn("Opis &lt;test&gt;", html_part)

        m2 = dataclasses_replace_start(m1, hours=26)
        msg2 = check_epg.build_alert_email([m1, m2], smtp=self.smtp)
        self.assertIn("Znaleziono 2 emisje", msg2["Subject"])

    def test_build_test_email(self) -> None:
        stats = check_epg.EpgStats(
            source="https://epg.ovh/pltv.gz",
            channels_count=796,
            programmes_count=109952,
            min_start_utc=datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc),
            max_start_utc=datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc),
            last_modified="Thu, 10 Dec 2026 15:20:44 GMT",
        )
        msg = check_epg.build_test_email(stats, SAMPLE_CONFIG, smtp=self.smtp)
        parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
        self.assertTrue(parsed["Subject"].startswith("[TEST]"))
        attachments = list(parsed.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_filename(), "emisje-tv.ics")

    def test_transactional_safety_and_test_email_does_not_modify_state(self) -> None:
        future_start = datetime.now(timezone.utc) + timedelta(days=2)
        start_str = f"{future_start:%Y%m%d%H%M%S} +0000"
        stop_str = f"{(future_start + timedelta(hours=2)):%Y%m%d%H%M%S} +0000"
        epg_bytes = make_xmltv(
            f'<programme start="{start_str}" stop="{stop_str}" channel="Film Mania">'
            "<title lang=\"pl\">Czekając na Joe</title><date>2003</date></programme>"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            watchlist_path = tmp / "watchlist.json"
            state_path = tmp / "notified.json"
            epg_path = tmp / "epg.xml.gz"

            watchlist_path.write_text(
                json.dumps(
                    {
                        "epg_url": "https://epg.ovh/pltv.gz",
                        "timezone": "Europe/Warsaw",
                        "retention_days": 30,
                        "items": [
                            {
                                "id": "czekajac-na-joe",
                                "name": "Czekając na Joe",
                                "title_patterns": ["czekajac na joe"],
                                "desc_keywords": [],
                                "years": [2003],
                                "channels": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            initial_state = '{"notified": {}, "version": 1}\n'
            state_path.write_text(initial_state, encoding="utf-8")
            epg_path.write_bytes(gzip.compress(epg_bytes))

            env = {
                "SMTP_USER": "user@example.com",
                "SMTP_PASSWORD": "secret",
            }
            with mock.patch.dict(check_epg.os.environ, env, clear=False):
                # 1. Failing send_email must NOT modify state
                with mock.patch.object(
                    check_epg, "send_email", side_effect=RuntimeError("SMTP down")
                ):
                    with self.assertRaises(RuntimeError):
                        check_epg.main(
                            [
                                "--watchlist",
                                str(watchlist_path),
                                "--state",
                                str(state_path),
                                "--epg-file",
                                str(epg_path),
                            ]
                        )
                self.assertEqual(state_path.read_text(encoding="utf-8"), initial_state)

                # 2. --test-email must send email but NOT modify state
                with mock.patch.object(check_epg, "send_email") as send_mock:
                    rc = check_epg.main(
                        [
                            "--watchlist",
                            str(watchlist_path),
                            "--state",
                            str(state_path),
                            "--epg-file",
                            str(epg_path),
                            "--test-email",
                        ]
                    )
                self.assertEqual(rc, 0)
                send_mock.assert_called_once()
                self.assertEqual(state_path.read_text(encoding="utf-8"), initial_state)

                # 3. Successful normal run saves state
                with mock.patch.object(check_epg, "send_email") as send_mock:
                    rc = check_epg.main(
                        [
                            "--watchlist",
                            str(watchlist_path),
                            "--state",
                            str(state_path),
                            "--epg-file",
                            str(epg_path),
                        ]
                    )
                self.assertEqual(rc, 0)
                send_mock.assert_called_once()
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["notified"]), 1)
                self.assertIsNotNone(saved["last_alert_at"])


class HeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.smtp = check_epg.load_smtp_config(
            {
                "SMTP_USER": "sender@example.com",
                "SMTP_PASSWORD": "app-password",
            }
        )
        self.stats = check_epg.EpgStats(
            source="https://epg.ovh/pltv.gz",
            channels_count=796,
            programmes_count=109952,
            min_start_utc=datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc),
            max_start_utc=datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc),
            last_modified="Thu, 10 Dec 2026 15:20:44 GMT",
        )

    def test_load_watchlist_heartbeat_days_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            wl = Path(tmpdir) / "watchlist.json"
            base = {
                "epg_url": "https://epg.ovh/pltv.gz",
                "timezone": "Europe/Warsaw",
                "retention_days": 30,
                "items": [{"id": "x", "title_patterns": ["foo"]}],
            }

            wl.write_text(json.dumps(base), encoding="utf-8")
            self.assertEqual(check_epg.load_watchlist(wl).heartbeat_days, 7)

            wl.write_text(json.dumps({**base, "heartbeat_days": 0}), encoding="utf-8")
            self.assertEqual(check_epg.load_watchlist(wl).heartbeat_days, 0)

            wl.write_text(json.dumps({**base, "heartbeat_days": 14}), encoding="utf-8")
            self.assertEqual(check_epg.load_watchlist(wl).heartbeat_days, 14)

            wl.write_text(json.dumps({**base, "heartbeat_days": -1}), encoding="utf-8")
            with self.assertRaises(ValueError):
                check_epg.load_watchlist(wl)

    def test_is_heartbeat_due_calendar_days_and_alert_suppression(self) -> None:
        fresh_state = {"version": 1, "last_alert_at": None, "last_heartbeat_at": None, "notified": {}}
        day0 = datetime(2026, 12, 10, 17, 45, tzinfo=timezone.utc)  # 18:45 CET (28 min late cron)

        # Fresh state -> due when enabled, never due when disabled (0)
        self.assertTrue(
            check_epg.is_heartbeat_due(
                fresh_state, now_utc=day0, tz_name="Europe/Warsaw", heartbeat_days=7
            )
        )
        self.assertFalse(
            check_epg.is_heartbeat_due(
                fresh_state, now_utc=day0, tz_name="Europe/Warsaw", heartbeat_days=0
            )
        )

        # 6 days later -> not due yet
        state_hb = {
            "version": 1,
            "last_alert_at": None,
            "last_heartbeat_at": day0.isoformat(),
            "notified": {},
        }
        day6 = datetime(2026, 12, 16, 17, 17, tzinfo=timezone.utc)
        self.assertFalse(
            check_epg.is_heartbeat_due(
                state_hb, now_utc=day6, tz_name="Europe/Warsaw", heartbeat_days=7
            )
        )

        # 7 calendar days later, even 28 min earlier (6d 23h 32m elapsed) -> due!
        day7_earlier = datetime(2026, 12, 17, 17, 17, tzinfo=timezone.utc)
        self.assertTrue(
            check_epg.is_heartbeat_due(
                state_hb, now_utc=day7_earlier, tz_name="Europe/Warsaw", heartbeat_days=7
            )
        )

        # Recent real alert 3 days ago suppresses heartbeat even if last_heartbeat_at was 10 days ago
        state_recent_alert = {
            "version": 1,
            "last_alert_at": (day7_earlier - timedelta(days=3)).isoformat(),
            "last_heartbeat_at": (day7_earlier - timedelta(days=10)).isoformat(),
            "notified": {},
        }
        self.assertFalse(
            check_epg.is_heartbeat_due(
                state_recent_alert, now_utc=day7_earlier, tz_name="Europe/Warsaw", heartbeat_days=7
            )
        )

    def test_build_heartbeat_email_no_attachment_and_existing_matches(self) -> None:
        msg = check_epg.build_heartbeat_email(self.stats, SAMPLE_CONFIG, smtp=self.smtp)
        parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
        self.assertEqual(
            parsed["Subject"],
            "[TV Monitor] Raport tygodniowy — skrypt działa (brak nowych emisji)",
        )
        self.assertEqual(list(parsed.iter_attachments()), [])
        plain_body = parsed.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("796", plain_body)
        self.assertIn("109952", plain_body)
        self.assertIn("Nowe trafienia:   0", plain_body)

        existing = check_epg.BroadcastMatch(
            item_id="czekajac-na-joe",
            item_name="Czekając na Joe",
            channel_id="Film Mania",
            channel_name="Film Mania",
            title="Czekając na Joe",
            matched_title="Czekając na Joe",
            start_utc=datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc),
            stop_utc=datetime(2026, 12, 14, 21, 50, tzinfo=timezone.utc),
            year=2003,
            category="dokument",
            country="UK",
            desc="Opis",
            match_reason="title",
        )
        msg_with_existing = check_epg.build_heartbeat_email(
            self.stats, SAMPLE_CONFIG, smtp=self.smtp, all_matches=[existing]
        )
        parsed2 = BytesParser(policy=policy.default).parsebytes(msg_with_existing.as_bytes())
        self.assertIn(
            "Nadchodzące emisje już wcześniej zgłoszone",
            parsed2.get_body(preferencelist=("plain",)).get_content(),
        )
        self.assertIn(
            "Film Mania",
            parsed2.get_body(preferencelist=("html",)).get_content(),
        )

    def test_heartbeat_transactional_safety_and_lifecycle(self) -> None:
        future_start = datetime.now(timezone.utc) + timedelta(days=2)
        start_str = f"{future_start:%Y%m%d%H%M%S} +0000"
        stop_str = f"{(future_start + timedelta(hours=2)):%Y%m%d%H%M%S} +0000"

        empty_epg = gzip.compress(make_xmltv(""))
        matching_epg = gzip.compress(
            make_xmltv(
                f'<programme start="{start_str}" stop="{stop_str}" channel="Film Mania">'
                "<title lang=\"pl\">Czekając na Joe</title><date>2003</date></programme>"
            )
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            watchlist_path = tmp / "watchlist.json"
            state_path = tmp / "notified.json"
            empty_epg_path = tmp / "empty.xml.gz"
            match_epg_path = tmp / "match.xml.gz"

            watchlist_path.write_text(
                json.dumps(
                    {
                        "epg_url": "https://epg.ovh/pltv.gz",
                        "timezone": "Europe/Warsaw",
                        "retention_days": 30,
                        "heartbeat_days": 7,
                        "items": [
                            {
                                "id": "czekajac-na-joe",
                                "name": "Czekając na Joe",
                                "title_patterns": ["czekajac na joe"],
                                "desc_keywords": [],
                                "years": [2003],
                                "channels": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            seeded_state = {
                "last_alert_at": "2026-11-01T17:00:00+00:00",
                "last_heartbeat_at": None,
                "notified": {
                    "czekajac-na-joe|film mania|20990101T2000Z": {
                        "item_id": "czekajac-na-joe",
                        "channel": "Film Mania",
                        "channel_norm": "film mania",
                        "start_utc": "2099-01-01T20:00:00+00:00",
                    }
                },
                "version": 1,
            }
            initial_state_text = json.dumps(seeded_state, indent=2, sort_keys=True) + "\n"
            state_path.write_text(initial_state_text, encoding="utf-8")
            empty_epg_path.write_bytes(empty_epg)
            match_epg_path.write_bytes(matching_epg)

            env = {"SMTP_USER": "user@example.com", "SMTP_PASSWORD": "secret"}
            with mock.patch.dict(check_epg.os.environ, env, clear=False):
                # 1. Failing send_email during heartbeat must NOT modify state
                with mock.patch.object(
                    check_epg, "send_email", side_effect=RuntimeError("SMTP down")
                ):
                    with self.assertRaises(RuntimeError):
                        check_epg.main(
                            [
                                "--watchlist",
                                str(watchlist_path),
                                "--state",
                                str(state_path),
                                "--epg-file",
                                str(empty_epg_path),
                            ]
                        )
                self.assertEqual(state_path.read_text(encoding="utf-8"), initial_state_text)

                # 2. Successful heartbeat sends email without attachment & saves last_heartbeat_at
                with mock.patch.object(check_epg, "send_email") as send_mock:
                    rc = check_epg.main(
                        [
                            "--watchlist",
                            str(watchlist_path),
                            "--state",
                            str(state_path),
                            "--epg-file",
                            str(empty_epg_path),
                        ]
                    )
                self.assertEqual(rc, 0)
                send_mock.assert_called_once()
                sent_msg = send_mock.call_args.args[0]
                self.assertEqual(list(sent_msg.iter_attachments()), [])
                after_hb = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertIsNotNone(after_hb["last_heartbeat_at"])
                self.assertEqual(after_hb["last_alert_at"], "2026-11-01T17:00:00+00:00")
                self.assertIn("czekajac-na-joe|film mania|20990101T2000Z", after_hb["notified"])

                # 3. Subsequent run right after heartbeat sends NO email and keeps state intact
                state_after_hb_text = state_path.read_text(encoding="utf-8")
                with mock.patch.object(check_epg, "send_email") as send_mock:
                    rc = check_epg.main(
                        [
                            "--watchlist",
                            str(watchlist_path),
                            "--state",
                            str(state_path),
                            "--epg-file",
                            str(empty_epg_path),
                        ]
                    )
                self.assertEqual(rc, 0)
                send_mock.assert_not_called()
                self.assertEqual(state_path.read_text(encoding="utf-8"), state_after_hb_text)

                # 4. Real match alert updates last_alert_at while preserving last_heartbeat_at
                with mock.patch.object(check_epg, "send_email") as send_mock:
                    rc = check_epg.main(
                        [
                            "--watchlist",
                            str(watchlist_path),
                            "--state",
                            str(state_path),
                            "--epg-file",
                            str(match_epg_path),
                        ]
                    )
                self.assertEqual(rc, 0)
                send_mock.assert_called_once()
                after_alert = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(after_alert["last_heartbeat_at"], after_hb["last_heartbeat_at"])
                self.assertNotEqual(after_alert["last_alert_at"], "2026-11-01T17:00:00+00:00")


def dataclasses_replace_start(
    match: check_epg.BroadcastMatch, *, hours: int
) -> check_epg.BroadcastMatch:
    import dataclasses

    return dataclasses.replace(
        match,
        start_utc=match.start_utc + timedelta(hours=hours),
        stop_utc=match.stop_utc + timedelta(hours=hours),
    )


if __name__ == "__main__":
    unittest.main()
