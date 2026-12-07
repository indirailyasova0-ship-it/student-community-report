import unittest
from unittest.mock import patch

import campus_news as app


SOURCE = {"id": "test", "name": "University", "kind": "университет", "type": "rss", "url": "https://example.org/feed"}


class CampusNewsTests(unittest.TestCase):
    def setUp(self):
        self.db = app.open_database(":memory:")
        self.addCleanup(self.db.close)

    def test_rss_and_atom(self):
        rss = b"""<rss><channel><item><guid>1</guid><link>https://example.org/1</link>
          <title>Academic deadline</title><description>&lt;b&gt;Apply now&lt;/b&gt;</description></item></channel></rss>"""
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>2</id>
          <title>Study abroad</title><link href="https://example.org/2"/><summary>Exchange</summary></entry></feed>"""
        self.assertEqual(list(app.parse_feed(rss))[0]["text"], "Apply now")
        self.assertEqual(list(app.parse_feed(atom))[0]["url"], "https://example.org/2")
        relative = b'''<feed xmlns="http://www.w3.org/2005/Atom" xml:base="/news/"><entry xml:base="campus/">
          <id>3</id><title>News</title><link xml:base="../" href="3"/></entry></feed>'''
        self.assertEqual(list(app.parse_feed(relative, "https://example.org/feed"))[0]["url"], "https://example.org/news/3")
        malformed = b"<rss><channel><item><link>https://[broken</link></item><item><link>/ok</link></item></channel></rss>"
        self.assertEqual(list(app.parse_feed(malformed, "https://example.org/feed"))[1]["url"], "https://example.org/ok")
        self.assertEqual(app.category("Study abroad workshop"), "study_abroad")
        self.assertEqual(app.category("Клубная вечеринка"), "party")
        self.assertEqual(app.category("No matching words"), "other")

    def test_telegram_preview(self):
        parser = app.TelegramPreviewParser()
        parser.feed('''<div class="tgme_widget_message" data-post="websteruniversitysga/123">
          <div class="tgme_widget_message_text">Club <a>event</a><br>Friday &lt;student ID&gt;</div>
          <a><time datetime="2026-01-01T10:00:00Z">date</time></a></div>
          <div data-post="websteruniversitysga/124"><div>photo</div></div>''')
        self.assertEqual(parser.items[0]["url"], "https://t.me/websteruniversitysga/123")
        self.assertEqual(parser.items[0]["text"], "Club event Friday <student ID>")
        self.assertEqual(parser.items[0]["date"], "2026-01-01T10:00:00Z")
        self.assertIn("медиа", parser.items[1]["title"])

    def test_deduplication_and_invalid_links(self):
        items = [
            {"id": "a", "url": "https://example.org/1", "title": "event", "text": "", "date": ""},
            {"id": "b", "url": "https://example.org/1", "title": "event", "text": "", "date": ""},
            {"id": "c", "url": "javascript:alert(1)", "title": "event", "text": "", "date": ""},
            {"id": "d", "url": "https://[broken", "title": "event", "text": "", "date": ""},
        ]
        self.assertEqual(app.collect(self.db, SOURCE, items), 1)
        self.assertEqual(app.collect(self.db, SOURCE, items), 0)

    @patch("campus_news.notify")
    def test_review_edit_approve_and_reject(self, notify):
        notify.return_value = {"message_id": 42}
        app.collect(self.db, SOURCE, [
            {"id": "a", "url": "https://example.org/1", "title": "event", "text": "", "date": ""},
            {"id": "b", "url": "https://example.org/2", "title": "other", "text": "", "date": ""},
        ])
        app.process_command(self.db, "token", "@channel", 123, "/edit 1 Friday at 5, register online")
        app.process_command(self.db, "token", "@channel", 123, "/approve 1 party")
        row = self.db.execute("SELECT * FROM notices WHERE id=1").fetchone()
        self.assertEqual((row["status"], row["category"], row["telegram_message_id"]), ("published", "party", 42))
        post = next(call.args[2] for call in notify.call_args_list if call.args[1] == "@channel")
        self.assertIn("Friday at 5", post)
        self.assertIn("https://example.org/1", post)
        app.process_command(self.db, "token", "@channel", 123, "/approve 1")
        self.assertEqual(sum(call.args[1] == "@channel" for call in notify.call_args_list), 1)
        app.process_command(self.db, "token", "@channel", 123, "/reject 2")
        self.assertEqual(self.db.execute("SELECT status FROM notices WHERE id=2").fetchone()[0], "rejected")
        app.process_command(self.db, "token", "@channel", 123, "/show 999999999999999999999999")
        self.assertIn("Некорректный ID", notify.call_args.args[2])

    @patch("campus_news.notify", side_effect=ValueError("API error"))
    def test_failed_publication_stays_pending(self, notify):
        app.collect(self.db, SOURCE, [{"id": "a", "url": "https://example.org/1", "title": "event", "text": "", "date": ""}])
        with self.assertRaises(ValueError):
            app.process_command(self.db, "token", "@channel", 123, "/approve 1")
        self.assertEqual(self.db.execute("SELECT status FROM notices").fetchone()[0], "pending")

    def test_admin_only_in_private_chat(self):
        message = {"from": {"id": 123}, "chat": {"id": 123, "type": "private"}, "text": "/approve 1"}
        self.assertTrue(app.is_admin_message(message, {123}))
        self.assertFalse(app.is_admin_message(message, {456}))
        message["chat"]["type"] = "group"
        self.assertFalse(app.is_admin_message(message, {123}))

    def test_source_configuration(self):
        app.validate_sources([SOURCE, {"id": "tg", "name": "Club", "kind": "club", "type": "telegram_public", "username": "clubname"}])
        with self.assertRaises(ValueError):
            app.validate_sources([SOURCE, SOURCE])
        with self.assertRaises(ValueError):
            app.validate_sources([{"id": "tg", "name": "Club", "kind": "club", "type": "telegram_public", "username": "../../evil"}])


if __name__ == "__main__":
    unittest.main()
