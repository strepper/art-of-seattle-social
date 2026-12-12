import json
import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import publisher as p


def dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def feed_fixture():
    return {
        "schemaVersion": 1,
        "account": "artofseattleguide",
        "generatedAt": "2026-11-16T18:30:00Z",
        "sourceRepository": "strepper/art-of-seattle-refresh",
        "events": [
            {
                "id": "museum-talk-20261119",
                "title": "A Curator’s Talk",
                "kind": "event",
                "eventDate": "2026-11-19",
                "venue": "Seattle Art Museum",
                "sourceUrl": "https://example.org/events/curator-talk",
                "dateLabel": "Thursday, November 19, 2026",
            }
        ],
    }


class PublisherTests(unittest.TestCase):
    def test_import_single_preexisting_post_without_creating_anything(self):
        now = dt("2026-12-12T20:45:00Z")
        slot = "2026-12-14-monday"
        item = {"slot_id": slot, "event_id": "evt", "event_key": "evt|2026-12-14|2026-12-14",
                "origin": "buffer_queue", "status": "scheduled", "caption": "Title\nhttps://example.org",
                "due_at": "2026-12-14T19:00:00Z"}
        state = {"account": p.ACCOUNT, "posts": [], "slotStates": {slot: item}}
        row = {"id": "p1", "channelId": "ch", "text": item["caption"] + "\ufeff", "status": "scheduled",
               "dueAt": "2026-12-14T19:00:00.000Z"}
        same_minute = dict(row, dueAt="2026-12-14T19:00:12.000Z")
        self.assertEqual(p._queued_matches(state, [same_minute], "ch"), [(item, same_minute)])
        for rows in ([], [row, row], [dict(row, channelId="wrong")], [dict(row, text="different")],
                     [dict(row, dueAt="2026-12-14T19:10:00Z")], [dict(row, status="error")]):
            with self.assertRaises(p.SafeError):
                p._queued_matches(state, rows, "ch")
        with tempfile.TemporaryDirectory() as td, patch.object(p, "verify_channel"), \
             patch.object(p, "recent_posts", return_value=[row]), \
             patch.object(p, "_req", side_effect=AssertionError("no extra API calls")), \
             patch.object(p, "fetch_feed", side_effect=AssertionError("no second post")):
            path = Path(td) / "state.json"
            path.write_text(json.dumps(state))
            for _ in range(2):
                result = p.sync_status(path, "test", "org", "ch", now)
                self.assertEqual(len(result["state"]["posts"]), 1)
                self.assertEqual(result["state"]["slotStates"][slot]["buffer_post_id"], "p1")
            result = p.prepare(None, path, dt("2026-12-14T18:30:00Z"), True)
            self.assertEqual(result["outcome"], "already_handled")
            self.assertTrue(p._event_recent(result["state"], item, dt("2026-12-17T18:30:00Z")))
            row.update(status="sent", externalLink="https://www.instagram.com/p/abc123/")
            result = p.sync_status(path, "test", "org", "ch", dt("2026-12-14T19:30:00Z"))
            self.assertTrue(result["state"]["slotStates"][slot]["live_verified"])

    def test_other_scheduled_post_that_day_holds_a_new_event(self):
        slot = "2026-11-16-monday"
        intent = {"status": "armed", "armed_run": "100:1", "due_at": "2026-11-16T19:00:00Z",
                  "caption": "second event", "asset_url": "https://example.org/card.png", "asset_commit": "a"*40}
        first = {"id": "existing", "status": "scheduled", "dueAt": "2026-11-16T20:30:00Z", "text": "first event"}
        with tempfile.TemporaryDirectory() as td, \
             patch.dict("os.environ", {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}), \
             patch.object(p, "verify_channel", return_value={"id": "ch"}), patch.object(p, "verify_public_asset"), \
             patch.object(p, "recent_posts", return_value=[first]), \
             patch.object(p, "_req", side_effect=AssertionError("must not create another post")):
            path = Path(td) / "state.json"
            path.write_text(json.dumps({"account": p.ACCOUNT, "posts": [], "slotStates": {slot: intent}}))
            result = p.publish(path, slot, "test", "org", "ch", dt("2026-11-16T18:35:00Z"))
            self.assertEqual(result["status"], "held")
            self.assertIn("already occupies", result["reason"])

    def test_prior_slot_lifecycle_never_reopens_event_selection(self):
        now = dt("2026-11-16T19:00:00Z")
        handled = ("scheduled", "sent", "sent_unverified", "sending", "error", "uncertain", "held", "skipped")
        for status in (*handled, "future_unknown_state"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                feed_path = Path(tmp) / "feed.json"
                state_path = Path(tmp) / "state.json"
                feed_path.write_text(json.dumps(feed_fixture()))
                state_path.write_text(json.dumps({"schemaVersion": 1, "account": p.ACCOUNT, "posts": [],
                                                  "slotStates": {"2026-11-16-monday": {"status": status}}}))
                with patch.object(p, "fetch_feed", side_effect=AssertionError("must not fetch feed")):
                    result = p.prepare(feed_path, state_path, now, persist=False)
                self.assertIn(result["outcome"], ("already_handled", "held"))
                self.assertEqual(result["state"]["slotStates"]["2026-11-16-monday"]["status"],
                                 "held" if status == "future_unknown_state" else status)

    def test_dst_aware_slot_and_expiration(self):
        # 11 a.m. is 18:00 UTC in PDT and 19:00 UTC in PST.
        self.assertEqual(p.slot_for(dt("2026-03-09T18:00:00Z"))[1].isoformat(), "2026-03-09")
        self.assertEqual(p.slot_for(dt("2026-11-02T19:00:00Z"))[0], "2026-11-02-monday")
        self.assertIsNone(p.slot_for(dt("2026-11-02T18:00:00Z")))
        self.assertIsNone(p.slot_for(dt("2026-11-02T21:00:00Z")))
        self.assertIsNone(p.slot_for(dt("2026-11-03T19:00:00Z")))

    def test_wrong_buffer_account_or_profile_url_fails_closed(self):
        good = {"id": "ch", "name": "@other-account", "externalLink": "https://instagram.com/other-account", "service": "instagram", "organizationId": "org", "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
        with patch.object(p, "_req", return_value={"channels": [good]}):
            with self.assertRaises(p.SafeError):
                p.verify_channel("not-printed", "org", "ch")

    def test_check_access_discovers_only_unique_brand_with_key_alone(self):
        channel = {"id": "brand-channel", "name": "@artofseattleguide", "externalLink": "https://www.instagram.com/artofseattleguide/", "service": "instagram", "organizationId": "brand-org", "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
        calls = []
        def request(query, token, timeout=20):
            calls.append(query)
            if "DiscoverOrganizations" in query:
                return {"account": {"organizations": [{"id": "other", "name": "Private Other Brand"}, {"id": "brand-org", "name": "Private Brand Org"}]}}
            return {"channels": [channel] if '"brand-org"' in query else [{**channel, "id": "other-channel", "name": "@someoneelse", "organizationId": "other"}]}
        with patch.object(p, "_req", side_effect=request):
            result = p.check_access("not-printed", "", "")
        self.assertEqual((result["organization_id"], result["channel_id"]), ("brand-org", "brand-channel"))
        self.assertEqual(len(calls), 3)

    def test_check_access_never_autodiscovers_when_only_one_id_is_set(self):
        with patch.object(p, "_req") as req:
            with self.assertRaises(p.SafeError):
                p.check_access("not-printed", "org", "")
        req.assert_not_called()

    def test_channel_query_uses_only_confirmed_fields(self):
        query = p.channel_query("org")
        self.assertIn("externalLink", query)
        self.assertIn("organizationId", query)
        self.assertNotIn("displayName", query)
        self.assertNotIn("serviceId", query)

    def test_recent_posts_use_documented_date_filter_and_bounded_cursor_pages(self):
        queries = []
        def request(query, token, timeout=20):
            queries.append(query)
            if 'after:"cursor-1"' in query:
                return {"posts": {"edges": [{"node": {"id": "p2", "channelId": "channel"}}], "pageInfo": {"hasNextPage": False}}}
            return {"posts": {"edges": [{"node": {"id": "p1", "channelId": "channel"}}], "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"}}}
        with patch.object(p, "_req", side_effect=request):
            rows = p.recent_posts("secret-not-printed", "org", "channel", dt("2026-11-16T19:00:00Z"))
        self.assertEqual([row["id"] for row in rows], ["p1", "p2"])
        self.assertEqual(len(queries), 4)
        self.assertTrue(all("status:[scheduled]" in q and "startDate:" not in q and "field:dueAt" in q for q in queries[:2]))
        self.assertTrue(all("startDate:" in q and "field:createdAt" in q for q in queries[2:]))

    def test_stale_feed_is_rejected(self):
        now = dt("2026-11-16T19:00:00Z")
        value = feed_fixture()
        value["generatedAt"] = "2026-11-13T00:00:00Z"
        with self.assertRaises(p.SafeError):
            p.validate_feed(value, now)

    def test_source_title_venue_and_actual_year_date_are_required(self):
        item = feed_fixture()["events"][0]
        now = dt("2026-11-16T19:00:00Z")
        with patch.object(p, "fetch_source_text", return_value=p._normalized("A Curator's Talk at Seattle Art Museum on November 19, 2026")):
            p.verify_event_source(item)  # punctuation and smart apostrophe normalize
        with patch.object(p, "fetch_source_text", return_value=p._normalized("A Curator's Talk at Seattle Art Museum on November 19, 2025")):
            with self.assertRaises(p.SafeError):
                p.verify_event_source(item)
        with patch.object(p, "fetch_source_text", return_value=p._normalized("A Curator's Talk on November 19, 2026")):
            with self.assertRaises(p.SafeError):
                p.verify_event_source(item)

    def test_cancellation_and_postponement_status_vetoes_matching_facts(self):
        item = feed_fixture()["events"][0]
        confirmed = "A Curator's Talk Seattle Art Museum November 19, 2026"
        for status in ("CANCELLED", "postponed", "EventPostponed"):
            with self.subTest(status=status), patch.object(p, "fetch_source_text", return_value=p._normalized(confirmed + " " + status)):
                with self.assertRaisesRegex(p.SafeError, "cancelled or postponed"):
                    p.verify_event_source(item)

    def test_source_parser_ignores_bundles_but_reads_visible_text_and_jsonld(self):
        parser = p._SourceHTML()
        parser.feed('<script>const hidden="Fake Title Seattle Art Museum November 19, 2026";</script><p>Visible notice</p><script type="application/ld+json">{"name":"A Curator’s Talk","location":{"name":"Seattle Art Museum"},"startDate":"2026-11-19","eventStatus":"https://schema.org/EventScheduled"}</script>')
        text = parser.searchable_text()
        self.assertIn("visible notice", text)
        self.assertNotIn("fake title", text)
        self.assertIn("2026 11 19", text)
        self.assertIn("eventscheduled", text)
        item = feed_fixture()["events"][0]
        with patch.object(p, "fetch_source_text", return_value=text):
            p.verify_event_source(item)  # JSON-LD can confirm facts; script bundles cannot
        with patch.object(p, "fetch_source_text", return_value=text + " eventpostponed"):
            with self.assertRaisesRegex(p.SafeError, "cancelled or postponed"):
                p.verify_event_source(item)

    def test_dry_run_does_not_write_state_or_card(self):
        now = dt("2026-11-16T19:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fpath, state = root / "feed.json", root / "posting-state.json"
            fpath.write_text(json.dumps(feed_fixture()))
            with patch.object(p, "fetch_source_text", return_value=p._normalized("A Curator's Talk Seattle Art Museum November 19, 2026")), patch.object(p, "ROOT", root):
                result = p.prepare(fpath, state, now, persist=False)
            self.assertEqual(result["outcome"], "prepared")
            self.assertFalse(state.exists())
            self.assertFalse((root / "cards").exists())

    def test_dry_run_summary_is_a_non_sending_preview(self):
        now = dt("2026-11-16T19:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fpath, state, summary = root / "feed.json", root / "state.json", root / "summary.md"
            fpath.write_text(json.dumps(feed_fixture()))
            with patch.object(p, "fetch_source_text", return_value=p._normalized("A Curator's Talk Seattle Art Museum November 19, 2026")), patch.object(p, "ROOT", root):
                result = p.dry_run(fpath, state, now, summary)
            self.assertEqual(result["outcome"], "prepared")
            self.assertFalse(state.exists())
            self.assertIn("Send performed: **No**", summary.read_text())
            self.assertIn("A Curator’s Talk", summary.read_text())

    def test_current_feed_can_preview_next_week_without_weakening_live_checks(self):
        now = dt("2026-11-14T17:00:00Z")
        slot = p.next_preview_slot(now)
        self.assertEqual(slot, dt("2026-11-16T18:30:00Z"))
        self.assertEqual(p.next_preview_slot(dt("2026-11-16T19:00:00Z")),dt("2026-11-19T18:30:00Z"))
        feed = feed_fixture()
        feed["generatedAt"] = "2026-11-14T16:00:00Z"
        with tempfile.TemporaryDirectory() as path, patch.object(p, "verify_event_source"), contextlib.redirect_stdout(io.StringIO()):
            root = Path(path)
            state = root / "posting-state.json"
            fpath = root / "feed.json"
            fpath.write_text(json.dumps(feed))
            with patch.object(p, "ROOT", root):
                preview = p.dry_run(fpath, state, now, upcoming=True)
                self.assertEqual(preview["outcome"],"prepared")
                with self.assertRaises(p.SafeError):
                    p.prepare(fpath, state, slot, persist=True, preview_checked_at=now)
                with self.assertRaises(p.SafeError):
                    p.prepare(fpath, state, slot, persist=True)
                with self.assertRaises(p.SafeError):
                    p.dry_run(fpath, state, dt("2026-11-17T16:00:00Z"), upcoming=True)
            self.assertFalse(state.exists())
            self.assertFalse((root/"cards").exists())

    def test_timestamp_override_is_dry_run_only(self):
        stamp = "2026-11-16T18:30:00Z"
        with patch.object(p, "dry_run", return_value={}) as dry, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(["dry-run", "--now", stamp]), 0)
            dry.assert_called_once()
            self.assertEqual(p.main(["prepare", "--now", stamp]), 2)

    def test_recent_event_identity_is_skipped_without_source_fetch(self):
        now = dt("2026-11-16T19:00:00Z")
        card = p._card_event(feed_fixture()["events"][0], "2026-11-16-monday", now.astimezone(p.TZ).date())
        state = {"schemaVersion": 1, "account": p.ACCOUNT, "posts": [{"event_id": card["event_id"], "event_key": card["event_key"], "observed_at": "2026-11-01T19:00:00Z"}], "slotStates": {}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fpath, spath = root / "feed.json", root / "state.json"
            fpath.write_text(json.dumps(feed_fixture()))
            spath.write_text(json.dumps(state))
            with patch.object(p, "fetch_source_text") as source:
                result = p.prepare(fpath, spath, now, persist=False)
            self.assertEqual(result["outcome"], "skipped")
            source.assert_not_called()

    def test_falls_back_to_next_event_when_first_source_fails(self):
        now = dt("2026-11-16T19:00:00Z")
        fixture = feed_fixture()
        second = dict(fixture["events"][0], id="second-event", title="Second Event", sourceUrl="https://example.org/events/second")
        fixture["events"].append(second)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fpath, spath = root / "feed.json", root / "state.json"
            fpath.write_text(json.dumps(fixture))
            def source(url):
                if url.endswith("curator-talk"):
                    return p._normalized("A Curator's Talk Seattle Art Museum November 19, 2026 EventCancelled")
                return p._normalized("Second Event Seattle Art Museum November 19, 2026")
            with patch.object(p, "fetch_source_text", side_effect=source):
                result = p.prepare(fpath, spath, now, persist=False)
            self.assertEqual(result["outcome"], "prepared")
            self.assertEqual(result["intent"]["event_id"], "second-event")

    def test_missing_source_page_skips_slot(self):
        now = dt("2026-11-16T19:00:00Z")
        fixture = feed_fixture()
        fixture["events"][0]["sourceUrl"] = "http://example.org/not-https"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fpath, spath = root / "feed.json", root / "state.json"
            fpath.write_text(json.dumps(fixture))
            result = p.prepare(fpath, spath, now, persist=False)
            self.assertEqual(result["outcome"], "skipped")

    def test_buffer_sent_status_is_not_reported_as_merely_scheduled(self):
        state = {"posts": []}
        intent = {"event_id": "id", "event_key": "id|2026-11-19|2026-11-19"}
        p._record_post(state, intent, {"id": "p1", "status": "sent", "sentAt": "2026-11-16T19:00:00Z", "externalLink": "https://www.instagram.com/p/abc123/"}, dt("2026-11-16T19:00:00Z"), "scheduled")
        self.assertEqual(intent["status"], "sent")
        self.assertEqual(state["posts"][0]["status"], "sent")

    def test_status_sync_needs_exact_post_id_caption_and_instagram_permalink(self):
        now = dt("2026-11-20T19:00:00Z")
        channel = {"id": "ch", "name": "@artofseattleguide", "externalLink": "https://instagram.com/artofseattleguide/", "service": "instagram", "organizationId": "org", "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            state = {"posts": [{"id": "p1", "status": "scheduled", "event_id": "event1", "event_key": "event1|2026-11-20|2026-11-20"}],
                     "slotStates": {"slot": {"status": "scheduled", "buffer_post_id": "p1", "event_id": "event1", "event_key": "event1|2026-11-20|2026-11-20", "caption": "exact caption", "buffer_status": "scheduled"}}}
            state_path.write_text(json.dumps(state))
            rows = [{"id": "p1", "channelId": "ch", "text": "exact caption", "status": "sent", "sentAt": "2026-11-20T19:00:00Z", "externalLink": None}]
            with patch.object(p, "verify_channel", return_value=channel), patch.object(p, "recent_posts", return_value=rows) as read_posts:
                result = p.sync_status(state_path, "secret-not-printed", "org", "ch", now)
            self.assertEqual(result["state"]["slotStates"]["slot"]["status"], "sent_unverified")
            self.assertFalse(result["state"]["slotStates"]["slot"]["live_verified"])
            self.assertIsNone(result["state"]["slotStates"]["slot"].get("live_permalink"))
            read_posts.assert_called_once()

            rows[0]["externalLink"] = "https://www.instagram.com/p/abc123/"
            with patch.object(p, "verify_channel", return_value=channel), patch.object(p, "recent_posts", return_value=rows):
                result = p.sync_status(state_path, "secret-not-printed", "org", "ch", now)
            self.assertEqual(result["state"]["slotStates"]["slot"]["status"], "sent")
            self.assertTrue(result["state"]["slotStates"]["slot"]["live_verified"])
            self.assertEqual(result["state"]["posts"][0]["external_link"], rows[0]["externalLink"])

    def test_asset_url_is_pinned_to_immutable_intent_commit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "cards").mkdir()
            (root / "cards" / "a.png").write_bytes(b"png")
            state_path = root / "posting-state.json"
            state_path.write_text(json.dumps({"slotStates": {"slot": {"status": "prepared", "asset_path": "cards/a.png"}}}))
            with patch.object(p, "ROOT", root):
                result = p.pin_asset_url(state_path, "slot", "0123456789012345678901234567890123456789")
            self.assertIn("/0123456789012345678901234567890123456789/cards/a.png", result["asset_url"])
            with self.assertRaises(p.SafeError):
                p.pin_asset_url(state_path, "slot", "main")

    def test_uncertain_create_is_reconciled_by_read_and_never_retried(self):
        now = dt("2026-11-16T19:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "posting-state.json"
            state = {"schemaVersion": 1, "account": p.ACCOUNT, "posts": [], "slotStates": {
                "2026-11-16-monday": {"status": "armed", "armed_run": "100:1", "slot_id": "2026-11-16-monday", "event_id": "id1", "event_key": "id1|2026-11-19|2026-11-19", "caption": "caption", "alt_text": "alt", "asset_url": "https://raw.githubusercontent.com/strepper/art-of-seattle-social/0123456789012345678901234567890123456789/cards/abc.png", "asset_commit": "0123456789012345678901234567890123456789", "asset_sha256": "x", "due_at": "2026-11-16T19:00:00+00:00"}
            }}
            state_path.write_text(json.dumps(state))
            channel = {"id": "ch", "name": "@artofseattleguide", "externalLink": "https://instagram.com/artofseattleguide/", "service": "instagram", "organizationId": "org", "isDisconnected": False, "isLocked": False, "isQueuePaused": False}
            mutation_calls = []

            def request(query, token, timeout=20):
                if "CreateEventPost" in query:
                    mutation_calls.append(query)
                    raise p.SafeError("Buffer request failed; mutation outcome may be uncertain")
                if "VerifyChannels" in query:
                    return {"channels": [channel]}
                return {"posts": {"edges": [], "pageInfo": {"hasNextPage": False}}}

            with patch.dict("os.environ", {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}), patch.object(p, "_req", side_effect=request), patch.object(p, "verify_public_asset"):
                result = p.publish(state_path, "2026-11-16-monday", "secret-is-never-logged", "org", "ch", now)
                self.assertEqual(result["status"], "uncertain")
                with self.assertRaises(p.SafeError):
                    p.publish(state_path, "2026-11-16-monday", "secret-is-never-logged", "org", "ch", now)
            self.assertEqual(len(mutation_calls), 1)
            self.assertEqual(json.loads(state_path.read_text())["slotStates"]["2026-11-16-monday"]["status"], "uncertain")


if __name__ == "__main__":
    unittest.main()
