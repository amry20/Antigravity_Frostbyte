from frostbyte.output_budget import (
    INLINE_BYTE_CAP,
    slice_utf8_bytes,
    slice_utf8_bytes_tail,
    strip_ansi,
    truncate_head_tail_utf8,
    water_fill_budgets,
)


def test_truncate_head_tail_utf8_preserves_head_and_tail_within_cap() -> None:
    head = "ROOT_CAUSE_ERROR: missing symbol foo\n"
    middle = ("verbose diagnostic line 1234567890\n" * 400)
    tail = "\nSUMMARY: 1 failed, 195 passed in 1.23s"
    text = head + middle + tail
    out, truncated = truncate_head_tail_utf8(text, max_bytes=INLINE_BYTE_CAP)
    assert truncated is True
    assert len(out.encode("utf-8")) <= INLINE_BYTE_CAP
    assert "ROOT_CAUSE_ERROR" in out
    assert "1 failed, 195 passed" in out
    assert "head+tail preserved" in out


def test_slice_utf8_handles_multibyte_chars_cleanly() -> None:
    s = "é" * 50 + "🚀" * 10
    head = slice_utf8_bytes(s, 15)
    tail = slice_utf8_bytes_tail(s, 15)
    assert len(head.encode("utf-8")) <= 15
    assert len(tail.encode("utf-8")) <= 15
    assert head.encode("utf-8").decode("utf-8") == head
    assert tail.encode("utf-8").decode("utf-8") == tail


def test_strip_ansi_removes_escape_sequences() -> None:
    assert strip_ansi("\x1b[31mERROR\x1b[0m: bad") == "ERROR: bad"


def test_water_fill_budgets_distributes_fairly() -> None:
    alloc = water_fill_budgets([100, 1000, 1000], 600)
    assert alloc == [100, 250, 250]
    assert sum(alloc) <= 600


def test_truncate_head_tail_utf8_snaps_to_clean_delimiter_boundaries() -> None:
    items = [f"FolderModule_{i:02d}_Subsystem/" for i in range(60)]
    text = "Tree: " + " | ".join(items)
    out, truncated = truncate_head_tail_utf8(text, max_bytes=420)
    assert truncated is True
    assert len(out.encode("utf-8")) <= 420
    before_marker, after_marker = out.split("\n\n[... omitted ", 1)
    _, tail_part = after_marker.split(" ...]\n\n", 1)
    # Neither head nor tail should cut a folder identifier mid-word
    assert before_marker.endswith("/") or before_marker.endswith("|")
    assert tail_part.startswith("FolderModule_") or tail_part.startswith("| ")

