from datetime import datetime, timedelta

import pytest

from receiving_check import CartonLine, OrderLine, Rules, RulesError, load_rules, reconcile, sscc


def po(**lines):
    return [OrderLine(sku, qty, "PO-1") for sku, qty in lines.items()]


def carton(name, sku, qty, condition="ok"):
    return CartonLine(name, sku, qty, condition)


def by_sku(result):
    return {line.sku: line for line in result.lines}


def test_clean_delivery_is_accepted():
    result = reconcile(po(A=10, B=5), [carton("C1", "A", 10), carton("C1", "B", 5)])
    assert result.decision == "accept" and result.issues == [] and result.hold_reasons == []
    assert all(line.shipped is None for line in result.lines)


def test_short_is_a_variance_by_default():
    result = reconcile(po(A=10), [carton("C1", "A", 7)])
    line = by_sku(result)["A"]
    assert (line.status, line.variance) == ("short", -3)
    assert result.decision == "variance"


def test_over_holds_unless_within_tolerance():
    receipts = [carton("C1", "A", 104)]
    assert reconcile(po(A=100), receipts).decision == "hold"
    result = reconcile(po(A=100), receipts, rules=Rules(over_tolerance_pct=5))
    assert by_sku(result)["A"].status == "over-ok" and result.decision == "variance"
    assert (
        by_sku(reconcile(po(A=100), [carton("C1", "A", 106)], rules=Rules(over_tolerance_pct=5)))["A"].status == "over"
    )


def test_short_tolerance():
    result = reconcile(po(A=100), [carton("C1", "A", 98)], rules=Rules(short_tolerance_pct=2))
    assert by_sku(result)["A"].status == "short-ok"


def test_not_on_po_and_unordered_extra_line_order():
    result = reconcile(po(B=1), [carton("C1", "B", 1), carton("C1", "Z", 2), carton("C1", "A", 1)])
    assert [line.sku for line in result.lines] == ["B", "A", "Z"]
    assert by_sku(result)["Z"].status == "not-on-po"
    assert result.decision == "hold" and result.hold_reasons == ["not-on-po"]


def test_damaged_units():
    receipts = [carton("C1", "A", 8), carton("C1", "A", 2, "damaged")]
    line = by_sku(reconcile(po(A=10), receipts))["A"]
    assert (line.received, line.damaged, line.status, line.flags) == (8, 2, "short", ["damaged"])
    line = by_sku(reconcile(po(A=10), receipts, rules=Rules(damaged_counts_as_received=True)))["A"]
    assert (line.received, line.status) == (10, "match")


def test_asn_comparison_and_cartons():
    asn = [carton("C1", "A", 6), carton("C1", "B", 4), carton("C2", "A", 4), carton("C3", "C", 5)]
    receipts = [carton("C1", "A", 6), carton("C1", "B", 3), carton("C2", "A", 4), carton("C9", "B", 1)]
    result = reconcile(po(A=10, B=4, C=5, D=2), receipts, asn)
    lines = by_sku(result)
    assert (lines["A"].shipped, lines["A"].status, lines["A"].flags) == (10, "match", [])
    assert lines["B"].status == "match" and lines["B"].flags == []  # 3 + 1 from an unexpected carton
    assert lines["C"].flags == ["asn-short"]
    assert lines["D"].flags == ["not-shipped"]
    issues = {(i.code, i.carton) for i in result.cartons}
    assert issues == {("carton-mismatch", "C1"), ("missing-carton", "C3"), ("unexpected-carton", "C9")}
    assert result.decision == "hold" and "missing-carton" in result.hold_reasons


@pytest.mark.parametrize(
    ("shipped", "scanned", "flags"),
    [
        (24, 24, ["asn-short-of-po"]),  # announced by the supplier
        (24, 20, ["asn-short", "asn-short-of-po"]),  # announced, and 4 more lost on the way
        (48, 24, ["asn-short"]),  # lost on the way
        (60, 60, []),
        (0, 0, ["not-shipped"]),
    ],
)
def test_asn_short_of_po(shipped, scanned, flags):
    asn = [carton("C1", "A", shipped)] if shipped else []
    receipts = [carton("C1", "A", scanned)] if scanned else []
    assert by_sku(reconcile(po(A=48), receipts, asn))["A"].flags == flags


def test_asn_short_of_po_needs_an_asn_and_can_hold():
    receipts = [carton("C1", "A", 24)]
    assert by_sku(reconcile(po(A=48), receipts))["A"].flags == []
    assert reconcile(po(A=48), receipts, receipts).decision == "variance"
    held = reconcile(po(A=48), receipts, receipts, Rules(hold_on=("asn-short-of-po",)))
    assert held.hold_reasons == ["asn-short-of-po"]


def test_sscc_written_differently_is_the_same_carton():
    code = sscc.make(0, "0614141", 7)
    asn = [carton(code, "A", 5)]
    receipts = [carton(f"(00){code}", "A", 5)]
    result = reconcile(po(A=5), receipts, asn)
    assert result.cartons == [] and result.decision == "accept"


def test_invalid_sscc_and_require_sscc():
    bad = sscc.make(0, "0614141", 7)[:-1] + "0"
    if sscc.is_valid(bad):  # pragma: no cover - the generated check digit happened to be 0
        bad = bad[:-1] + "1"
    result = reconcile(po(A=1), [carton(bad, "A", 1)])
    assert [i.code for i in result.cartons] == ["invalid-sscc"] and result.decision == "hold"
    assert reconcile(po(A=1), [carton("LPN-1", "A", 1)]).decision == "accept"
    strict = reconcile(po(A=1), [carton("LPN-1", "A", 1)], rules=Rules(require_sscc=True))
    assert strict.cartons[0].detail == "not an 18-digit SSCC"


def details(result, code):
    return [i.detail for i in result.cartons if i.code == code]


def test_mistyped_sscc_points_to_the_carton_that_was_not_scanned():
    asn = [carton("006141410000001095", "A", 5)]
    result = reconcile(po(A=5), [carton("(00)006141410000001096", "A", 5)], asn)
    assert details(result, "invalid-sscc") == [
        "check digit should be 5; did you mean 006141410000001095 (on the ASN, not scanned)?"
    ]
    assert [i.code for i in result.cartons] == ["invalid-sscc", "missing-carton", "unexpected-carton"]
    assert result.decision == "hold"


def test_mistyped_sscc_lists_every_candidate():
    asn = [carton("006141410000001095", "A", 5), carton("006141410000001040", "A", 5)]
    result = reconcile(po(A=10), [carton("006141410000001045", "A", 5)], asn)
    assert details(result, "invalid-sscc") == [
        "check digit should be 0; did you mean 006141410000001095 or 006141410000001040 (on the ASN, not scanned)?"
    ]


@pytest.mark.parametrize(
    ("asn_cartons", "scans"),
    [
        (["006141410000001095"], ["006141410000001095", "006141410000001096"]),  # the candidate was scanned
        (["006141410000001118"], ["006141410000001096"]),  # more than one digit away
        (["LPN-1"], ["006141410000001096"]),  # not an SSCC
        (["006141410000001095", "006141410000001096"], ["006141410000001096"]),  # printed wrong on the ASN too
    ],
)
def test_no_hint_without_a_likely_carton(asn_cartons, scans):
    asn = [carton(name, "A", 5) for name in asn_cartons]
    result = reconcile(po(A=5), [carton(name, "A", 5) for name in scans], asn)
    assert details(result, "invalid-sscc") == ["check digit should be 5"]


def test_hold_on_can_be_changed():
    receipts = [carton("C1", "A", 10), carton("C1", "A", 1, "damaged")]
    assert reconcile(po(A=10), receipts, rules=Rules(hold_on=())).decision == "variance"
    assert reconcile(po(A=12), [carton("C1", "A", 10)], rules=Rules(hold_on=("short",))).decision == "hold"


def test_duplicate_po_lines_add_up():
    result = reconcile([OrderLine("A", 4), OrderLine("A", 6)], [carton("C1", "A", 10)])
    assert by_sku(result)["A"].ordered == 10 and result.decision == "accept"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"over_tolerance_pct": -1},
        {"short_tolerance_pct": 101},
        {"require_sscc": "yes"},
        {"hold_on": ("late",)},
        {"duplicate_scan_seconds": -1},
        {"duplicate_scan_seconds": True},
        {"ignore_sku_case": "yes"},
    ],
)
def test_invalid_rules(kwargs):
    with pytest.raises(RulesError):
        Rules(**kwargs)


def test_load_rules(examples, write):
    rules = load_rules(examples / "rules.toml")
    assert rules.over_tolerance_pct == 5 and rules.require_sscc
    with pytest.raises(RulesError, match="unknown keys"):
        load_rules(write("r.toml", "speed = 1\n"))
    with pytest.raises(RulesError, match="list of strings"):
        load_rules(write("r.toml", "hold_on = 'over'\n"))
    with pytest.raises(RulesError):
        load_rules(write("r.toml", "over_tolerance_pct = \n"))


def test_example_delivery(examples):
    from receiving_check import load_cartons, load_po

    result = reconcile(
        load_po(examples / "po.csv"),
        load_cartons(examples / "receipts.csv"),
        load_cartons(examples / "asn.csv"),
        load_rules(examples / "rules.toml"),
    )
    assert result.decision == "hold"
    assert result.hold_reasons == ["not-on-po", "damaged", "missing-carton"]
    statuses = {line.sku: line.status for line in result.lines}
    assert statuses == {
        "WIDGET-0042": "short",
        "BOLT-M6-30": "over-ok",
        "TAPE-48MM": "match",
        "BOX-SMALL": "match",
        "GLOVE-L": "short",
        "MARKER-BLK": "not-on-po",
    }


def scan(name, sku, qty, line, scan_id="", at=None, condition="ok"):
    when = datetime(2026, 11, 24, 7, 0, 0) + timedelta(seconds=at) if at is not None else None
    return CartonLine(name, sku, qty, condition, line, scan_id, when)


def test_same_scan_id_twice_is_a_repeat():
    # The same scan log exported twice and appended.
    receipts = [scan("C1", "A", 6, 2, "s1"), scan("C2", "A", 4, 3, "s2"), scan("C1", "A", 6, 4, "s1")]
    result = reconcile(po(A=10), receipts)
    line = by_sku(result)["A"]
    assert (line.received, line.status, line.repeated, line.status_without_repeats) == (16, "over", 6, "match")
    assert "duplicate-scan" in line.flags
    issue = [i for i in result.cartons if i.code == "duplicate-scan"]
    assert [(i.carton, i.detail) for i in issue] == [("C1", "A 6 on line 4, scan_id s1 already on line 2")]


def test_time_window_needs_the_rule():
    receipts = [scan("C1", "A", 5, 2, at=0), scan("C1", "A", 5, 3, at=3), scan("C1", "A", 5, 4, at=60)]
    assert by_sku(reconcile(po(A=10), receipts))["A"].repeated == 0
    result = reconcile(po(A=10), receipts, rules=Rules(duplicate_scan_seconds=10))
    line = by_sku(result)["A"]
    assert (line.repeated, line.status_without_repeats) == (5, "match")
    assert [i.detail for i in result.cartons if i.code == "duplicate-scan"] == ["A 5 on line 3, 3 s after line 2"]


def test_different_content_or_condition_is_not_a_repeat():
    receipts = [
        scan("C1", "A", 46, 2, at=0),
        scan("C1", "A", 2, 3, at=1, condition="damaged"),
        scan("C1", "A", 3, 4, at=2),
        scan("C2", "A", 46, 5, at=3),
    ]
    result = reconcile(po(A=95), receipts, rules=Rules(duplicate_scan_seconds=10))
    assert by_sku(result)["A"].repeated == 0 and "duplicate-scan" not in result.issues


def test_repeated_damaged_units_do_not_change_received():
    receipts = [scan("C1", "A", 2, 2, "d1", condition="damaged"), scan("C1", "A", 2, 3, "d1", condition="damaged")]
    line = by_sku(reconcile(po(A=2), [carton("C1", "A", 2), *receipts]))["A"]
    assert (line.received, line.repeated, line.damaged) == (2, 0, 4)
    assert "duplicate-scan" in line.flags


def test_duplicate_scan_does_not_hold_by_default():
    result = reconcile(
        po(A=10), [scan("C1", "A", 5, 2, "x"), scan("C1", "A", 5, 3, "x")], rules=Rules(over_tolerance_pct=50)
    )
    assert result.decision == "variance" and result.hold_reasons == []


def test_sku_case_differs_only_gives_a_note_by_default():
    asn = [carton("C1", "KNIFE-SAFE", 24)]
    result = reconcile(po(**{"KNIFE-SAFE": 24}), [carton("C1", "knife-safe", 24)], asn)
    assert by_sku(result)["knife-safe"].status == "not-on-po" and result.decision == "hold"
    assert result.notes == [
        "SKUs KNIFE-SAFE and knife-safe differ only by upper and lower case; "
        "set ignore_sku_case = true in the rules file to treat them as one"
    ]


def test_ignore_sku_case_matches_and_keeps_the_po_spelling():
    rules = Rules(ignore_sku_case=True, duplicate_scan_seconds=5)
    t = datetime(2026, 12, 3, 6, 30)
    asn = [carton("C1", "Knife-Safe", 24), carton("C2", "tape", 6)]
    receipts = [
        CartonLine("C1", "knife-safe", 20, "ok", 2, "", t),
        CartonLine("C1", "KNIFE-SAFE", 4, "ok", 3, "", t),
        CartonLine("C1", "knife-SAFE", 4, "ok", 4, "", t + timedelta(seconds=2)),
        carton("C2", "TAPE", 6),
    ]
    result = reconcile(po(**{"KNIFE-SAFE": 24}), receipts, asn, rules)
    assert [line.sku for line in result.lines] == ["KNIFE-SAFE", "tape"]
    knife = by_sku(result)["KNIFE-SAFE"]
    assert (knife.shipped, knife.received, knife.repeated, knife.status_without_repeats) == (24, 28, 4, "match")
    assert by_sku(result)["tape"].status == "not-on-po"
    assert [i.code for i in result.cartons] == ["carton-mismatch", "duplicate-scan"]
    assert result.notes == []


def test_ignore_sku_case_spelling_from_the_asn_before_the_scans():
    result = reconcile(
        po(A=1), [carton("C1", "A", 1), carton("C1", "zz-9", 2)], [carton("C1", "ZZ-9", 2)], Rules(ignore_sku_case=True)
    )
    assert [line.sku for line in result.lines] == ["A", "ZZ-9"]
    assert not by_sku(result)["ZZ-9"].flags
