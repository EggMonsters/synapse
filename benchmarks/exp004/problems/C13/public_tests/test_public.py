import unittest

from c13_cursor_paging import (
    Cursor,
    InvalidCursorError,
    ScoredItem,
    decode_cursor,
    encode_cursor,
    paginate,
)


class TestPublicCursorPaging(unittest.TestCase):
    def test_distinct_scores_paginate_descending(self) -> None:
        items = [
            ScoredItem("a", 10),
            ScoredItem("b", 30),
            ScoredItem("c", 20),
        ]
        page1 = paginate(items, limit=2)
        self.assertEqual([it.item_id for it in page1.items], ["b", "c"])
        self.assertTrue(page1.has_more)
        self.assertIsNotNone(page1.next_cursor)

        page2 = paginate(items, limit=2, cursor=page1.next_cursor)
        self.assertEqual([it.item_id for it in page2.items], ["a"])
        self.assertFalse(page2.has_more)
        self.assertIsNone(page2.next_cursor)

    def test_tied_scores_do_not_drop_items_across_pages(self) -> None:
        items = [
            ScoredItem("u3", 50),
            ScoredItem("u1", 50),
            ScoredItem("u2", 50),
            ScoredItem("u4", 40),
        ]
        collected: list[str] = []
        cursor = None
        while True:
            page = paginate(items, limit=2, cursor=cursor)
            collected.extend(it.item_id for it in page.items)
            if not page.has_more:
                break
            cursor = page.next_cursor
        self.assertEqual(collected, ["u1", "u2", "u3", "u4"])

    def test_cursor_round_trip_preserves_dual_keys(self) -> None:
        token = encode_cursor(99.5, "item-007")
        decoded = decode_cursor(token)
        self.assertEqual(decoded, Cursor(score=99.5, item_id="item-007"))

    def test_invalid_cursor_raises(self) -> None:
        with self.assertRaises(InvalidCursorError):
            paginate([ScoredItem("a", 1)], limit=1, cursor="not-a-valid-cursor!!!")


if __name__ == "__main__":
    unittest.main()
