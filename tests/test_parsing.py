import json

import pytest

from parsing import normalize_cards, robust_json_loads


def test_valid_json_keeps_real_newlines():
    """A schema-constrained provider encodes a line break as the JSON escape
    \\n. That must come back as a newline, not as literal backslash-n text."""
    raw = json.dumps({"cards": [{"question": "Q", "answer": "Step 1\nStep 2"}]})
    assert robust_json_loads(raw)["cards"][0]["answer"] == "Step 1\nStep 2"


def test_valid_json_keeps_escaped_latex_and_newlines_together():
    answer = "$$\\frac{a}{b}$$\n\n- item one\n- item two"
    raw = json.dumps({"cards": [{"question": "Q", "answer": answer}]})
    parsed = robust_json_loads(raw)
    assert parsed["cards"][0]["answer"] == answer
    # normalize_cards must not touch a correctly escaped document either.
    assert normalize_cards(parsed["cards"])[0]["answer"] == answer


def test_valid_json_without_math_keeps_tabs_and_newlines():
    raw = json.dumps({"cards": [{"question": "Q", "answer": "for x:\n\tprint(x)"}]})
    assert robust_json_loads(raw)["cards"][0]["answer"] == "for x:\n\tprint(x)"


def test_unescaped_latex_that_still_parses_is_repaired():
    """A raw \\frac inside a JSON string decodes as form-feed + "rac". No
    escaped backslash anywhere plus math delimiters marks it as broken LaTeX,
    so the repair path runs and restores the command."""
    raw = '{"cards": [{"question": "Q", "answer": "$\\frac{1}{2}$"}]}'
    assert robust_json_loads(raw)["cards"][0]["answer"] == "$\\frac{1}{2}$"


def test_invalid_json_from_unescaped_latex_is_repaired():
    # "\a" is not a JSON escape at all, so json.loads fails outright.
    raw = '{"cards": [{"question": "Q", "answer": "$\\alpha + \\beta$"}]}'
    assert robust_json_loads(raw)["cards"][0]["answer"] == "$\\alpha + \\beta$"


def test_code_fences_are_stripped():
    raw = "```json\n" + json.dumps({"cards": []}) + "\n```"
    assert robust_json_loads(raw) == {"cards": []}


def test_garbage_still_raises():
    with pytest.raises(json.JSONDecodeError):
        robust_json_loads("not json at all")


def test_cloze_pattern_accepts_latex_braces_in_the_blank():
    from parsing import CLOZE_PATTERN
    match = CLOZE_PATTERN.search(r"Half: {{c1::\frac{1}{2}}}.")
    assert match and match.group(1) == r"\frac{1}{2}"
    nested = CLOZE_PATTERN.search(r"{{c1::\frac{\sqrt{2}}{2}}}")
    assert nested and nested.group(1) == r"\frac{\sqrt{2}}{2}"
    assert CLOZE_PATTERN.search("plain {braces} only") is None
    assert CLOZE_PATTERN.search("{{c1::unbalanced {brace}}") is None


@pytest.mark.parametrize("latex", [
    r"$$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$$",
    r"$$f(x) = \begin{cases}x\\y\end{cases}$$",  # no space after the break
    r"\[\begin{aligned} a &= b \\ &= c \end{aligned}\]",
    r"$\sum_{\substack{i<n \\ j<m}} a_{ij}$",
])
def test_normalize_keeps_row_breaks(latex):
    assert normalize_cards([{"answer": latex}])[0]["answer"] == latex


def test_normalize_still_repairs_double_escaped_latex():
    cards = [{"question": r"$\\frac{1}{2}$",
              "answer": r"$$\\begin{pmatrix} a \\\\ b \\end{pmatrix}$$"}]
    fixed = normalize_cards(cards)[0]
    assert fixed["question"] == r"$\frac{1}{2}$"
    assert fixed["answer"] == r"$$\begin{pmatrix} a \\ b \end{pmatrix}$$"
