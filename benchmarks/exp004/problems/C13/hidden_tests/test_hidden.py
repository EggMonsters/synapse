import base64
import json
import unittest

from c13_cursor_paging import (
    InvalidCursorError,
    ScoredItem,
    decode_cursor,
    encode_cursor,
    paginate,
)


def _collect_all(items: list[ScoredItem], limit: int) -> tuple[list[ScoredItem], int]:
    collected: list[ScoredItem] = []
    cursor = None
    pages = 0
    while True:
        page = paginate(items, limit=limit, cursor=cursor)
        pages += 1
        collected.extend(page.items)
        if not page.has_more:
            assert page.next_cursor is None
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor
        if pages > len(items) + 2:
            raise AssertionError("pagination did not terminate")
    return collected, pages


class TestHiddenCursorPaging(unittest.TestCase):
    def test_order_is_score_desc_then_id_asc(self) -> None:
        items = [
            ScoredItem("id-c", 80),
            ScoredItem("id-a", 80),
            ScoredItem("id-b", 95),
            ScoredItem("id-d", 80),
            ScoredItem("id-e", 95),
        ]
        page = paginate(items, limit=10)
        self.assertEqual(
            [(it.score, it.item_id) for it in page.items],
            [(95, "id-b"), (95, "id-e"), (80, "id-a"), (80, "id-c"), (80, "id-d")],
        )
        self.assertFalse(page.has_more)
        self.assertIsNone(page.next_cursor)

    def test_all_tied_scores_every_item_seen_once(self) -> None:
        items = [ScoredItem(f"k{i:02d}", 100) for i in reversed(range(7))]
        expected_ids = [f"k{i:02d}" for i in range(7)]
        for limit in (1, 2, 3, 7):
            collected, _ = _collect_all(items, limit=limit)
            self.assertEqual([it.item_id for it in collected], expected_ids)

    def test_mixed_ties_across_boundaries(self) -> None:
        items = [
            ScoredItem("x", 100),
            ScoredItem("c", 90),
            ScoredItem("a", 90),
            ScoredItem("b", 90),
            ScoredItem("e", 80),
            ScoredItem("d", 80),
            ScoredItem("z", 50),
        ]
        collected, pages = _collect_all(items, limit=2)
        self.assertEqual(
            [it.item_id for it in collected],
            ["x", "a", "b", "c", "d", "e", "z"],
        )
        self.assertEqual(pages, 4)

    def test_tail_page_exact_multiple_of_limit_has_no_next_cursor(self) -> None:
        items = [
            ScoredItem("a", 10),
            ScoredItem("b", 20),
            ScoredItem("c", 30),
            ScoredItem("d", 40),
        ]
        page1 = paginate(items, limit=2)
        self.assertTrue(page1.has_more)
        self.assertIsNotNone(page1.next_cursor)

        page2 = paginate(items, limit=2, cursor=page1.next_cursor)
        self.assertEqual([it.item_id for it in page2.items], ["b", "a"])
        self.assertFalse(page2.has_more)
        self.assertIsNone(page2.next_cursor)

    def test_empty_input_returns_empty_terminal_page(self) -> None:
        page = paginate([], limit=5)
        self.assertEqual(page.items, [])
        self.assertFalse(page.has_more)
        self.assertIsNone(page.next_cursor)

    def test_input_sequence_is_not_mutated(self) -> None:
        original = [
            ScoredItem("m", 5),
            ScoredItem("a", 20),
            ScoredItem("z", 20),
            ScoredItem("b", 1),
        ]
        snapshot = list(original)
        _ = paginate(original, limit=2)
        self.assertEqual(original, snapshot)

    def test_invalid_cursors_rejected(self) -> None:
        def _b64(obj: object) -> str:
            return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")

        bad_tokens = [
            "",
            "%%%not_base64%%%",
            base64.urlsafe_b64encode(b"not-json").decode("ascii"),
            _b64({"score": 10}),
            _b64({"item_id": "a"}),
            _b64({"score": 10, "item_id": "a", "extra": 1}),
            _b64({"score": "10", "item_id": "a"}),
            _b64({"score": True, "item_id": "a"}),
            _b64({"score": 10, "item_id": 123}),
            _b64([10, "a"]),
        ]
        for token in bad_tokens:
            with self.assertRaises(InvalidCursorError, msg=f"token should fail: {token!r}"):
                decode_cursor(token)

        with self.assertRaises(ValueError):
            encode_cursor(float("nan"), "a")
        with self.assertRaises(ValueError):
            encode_cursor(float("inf"), "a")

    def test_limit_validation_and_negative_float_scores(self) -> None:
        items = [
            ScoredItem("b", -1.5),
            ScoredItem("a", -1.5),
            ScoredItem("c", 0.0),
            ScoredItem("d", -10.25),
        ]
        collected, _ = _collect_all(items, limit=2)
        self.assertEqual([it.item_id for it in collected], ["c", "a", "b", "d"])

        with self.assertRaises(ValueError):
            paginate(items, limit=0)
        with self.assertRaises(ValueError):
            paginate(items, limit=-3)
        with self.assertRaises(TypeError):
            paginate(items, limit=True)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
