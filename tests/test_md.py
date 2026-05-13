from csm import _md


def styles(line):
    return [s for _, s in line]


def texts(line):
    return [t for t, _ in line]


def test_blank_lines_become_empty_segment_lists():
    out = _md.render("a\n\nb")
    assert out[0] == [("a", "text")]
    assert out[1] == []
    assert out[2] == [("b", "text")]


def test_fenced_code_block_strips_fences_and_styles_inner():
    text = "before\n```python\nprint('hi')\n  pass\n```\nafter"
    out = _md.render(text)
    # Opening fence and closing fence each produce a "rule" line.
    assert out[0] == [("before", "text")]
    assert out[1][0][1] == "rule"
    assert "python" in out[1][0][0]
    assert out[2] == [("print('hi')", "code")]
    assert out[3] == [("  pass", "code")]
    assert out[4][0][1] == "rule"
    assert out[5] == [("after", "text")]


def test_fenced_code_inline_markup_is_not_processed():
    text = "```\n**not bold** and `not code`\n```"
    out = _md.render(text)
    assert out[1] == [("**not bold** and `not code`", "code")]


def test_unterminated_fence_emits_trailing_rule():
    out = _md.render("```\nfoo")
    assert out[-1][0][1] == "rule"
    assert out[1] == [("foo", "code")]


def test_inline_code_split():
    out = _md.render("use `git status` to check")
    line = out[0]
    assert ("git status", "inline_code") in line
    assert texts(line) == ["use ", "git status", " to check"]


def test_bold_split():
    out = _md.render("this is **really** bold and __also__ bold")
    line = out[0]
    bolds = [t for t, s in line if s == "bold"]
    assert bolds == ["really", "also"]


def test_header_strips_hashes_and_uppercases_h1():
    out = _md.render("# hello world")
    assert out[0] == [("HELLO WORLD", "header")]
    out2 = _md.render("### deeper")
    assert out2[0] == [("### deeper", "header")]


def test_unordered_bullet_replaced():
    out = _md.render("- first item\n* second")
    assert out[0][0] == ("• ", "bullet")
    assert ("first item", "text") in out[0]
    assert out[1][0] == ("• ", "bullet")


def test_ordered_list_marker_preserved():
    out = _md.render("1. step one\n2. step two")
    assert out[0][0] == ("1. ", "bullet")
    assert out[1][0] == ("2. ", "bullet")


def test_blockquote_prefix():
    out = _md.render("> a quote with `code`")
    assert out[0][0] == ("│ ", "quote")
    assert ("code", "inline_code") in out[0]


def test_horizontal_rule():
    out = _md.render("---")
    assert out[0][0][1] == "rule"


def test_link_rendered_with_underlined_text_and_url():
    out = _md.render("see [docs](https://x.example) here")
    line = out[0]
    assert ("docs", "link_text") in line
    joined = "".join(texts(line))
    assert "https://x.example" in joined


def test_wrap_preserves_styles_across_break():
    segs = [("hello ", "text"), ("WORLD", "bold"), (" again", "text")]
    lines = _md.wrap_segments(segs, width=8)
    # Joined text per line should not exceed width.
    for line in lines:
        assert len("".join(texts(line))) <= 8
    # The bold span should still be marked bold somewhere.
    flat = [seg for line in lines for seg in line]
    assert any(s == "bold" and "WORLD" in t for t, s in flat)


def test_wrap_breaks_on_whitespace():
    segs = [("alpha beta gamma delta", "text")]
    lines = _md.wrap_segments(segs, width=11)
    rendered = ["".join(texts(l)) for l in lines]
    # Every line should split on word boundaries (no trailing partial words).
    assert all(line == line.strip() for line in rendered)
    assert " ".join(rendered).split() == "alpha beta gamma delta".split()


def test_wrap_hard_does_not_word_break():
    segs = [("    if longvariablename == 1:", "code")]
    lines = _md.wrap_segments(segs, width=10, hard=True)
    rendered = ["".join(texts(l)) for l in lines]
    assert "".join(rendered) == "    if longvariablename == 1:"
    assert all(len(l) <= 10 for l in rendered)


def test_wrap_long_word_hard_splits_in_soft_mode():
    segs = [("supercalifragilistic", "text")]
    lines = _md.wrap_segments(segs, width=6)
    rendered = ["".join(texts(l)) for l in lines]
    assert "".join(rendered) == "supercalifragilistic"
    assert all(len(l) <= 6 for l in rendered)


def test_empty_input_round_trips():
    assert _md.render("") == [[]] or _md.render("") == []
    assert _md.wrap_segments([], 10) == [[]]


def test_null_bytes_are_stripped():
    """Curses' addnstr raises ValueError on \\x00; renderer must scrub."""
    out = _md.render("hello\x00world")
    flat = "".join(t for line in out for t, _ in line)
    assert "\x00" not in flat
    assert "helloworld" in flat


def test_other_control_chars_stripped():
    out = _md.render("a\x01b\x1fc")
    flat = "".join(t for line in out for t, _ in line)
    assert flat == "abc"


def test_null_bytes_inside_code_block_stripped():
    out = _md.render("```\nfoo\x00bar\n```")
    flat = "".join(t for line in out for t, _ in line)
    assert "\x00" not in flat
    assert "foobar" in flat
