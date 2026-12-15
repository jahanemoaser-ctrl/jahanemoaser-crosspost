import unittest

from bridge import ApiError, chat_matches, message_content, safe_filename


class MessageContentTests(unittest.TestCase):
    def test_text_post_is_preserved(self):
        self.assertEqual(
            message_content({"text": "سلام"}),
            ("text", "سلام", None, ""),
        )

    def test_largest_photo_variant_is_selected(self):
        sizes = [{"file_id": "small"}, {"file_id": "large"}]
        kind, caption, media, filename = message_content(
            {"photo": sizes, "caption": "تصویر"}
        )
        self.assertEqual((kind, caption, filename), ("photo", "تصویر", "image.jpg"))
        self.assertEqual(media["file_id"], "large")

    def test_video_caption_and_filename_are_preserved(self):
        kind, caption, media, filename = message_content(
            {"video": {"file_id": "video-id", "file_name": "clip.mp4"}, "caption": "ویدئو"}
        )
        self.assertEqual((kind, caption, filename), ("video", "ویدئو", "clip.mp4"))
        self.assertEqual(media["file_id"], "video-id")

    def test_unsupported_content_is_an_explicit_error(self):
        with self.assertRaises(ApiError):
            message_content({"poll": {"id": "poll-id"}})


class SourceChannelTests(unittest.TestCase):
    def test_channel_username_comparison_is_case_insensitive(self):
        self.assertTrue(chat_matches({"id": -1, "username": "Jahanemoaser"}, "@jahanemoaser"))
        self.assertFalse(chat_matches({"id": -1, "username": "another"}, "@jahanemoaser"))

    def test_numeric_chat_id_comparison(self):
        self.assertTrue(chat_matches({"id": -100123}, "-100123"))

    def test_filename_is_reduced_to_safe_basename(self):
        self.assertEqual(safe_filename("../../clip.mp4"), "clip.mp4")


if __name__ == "__main__":
    unittest.main()
