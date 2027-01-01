"""Compare what was ordered, what the supplier says it shipped, and what was scanned at the dock."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

from . import sscc
from .loaders import CartonLine, OrderLine
from .rules import ISSUES, Rules


@dataclass
class LineResult:
    sku: str
    ordered: int
    shipped: int | None  # None when there is no ship notice
    received: int  # units that count as received (damaged only if the rules say so)
    damaged: int
    status: str  # match, short, short-ok, over, over-ok or not-on-po
    flags: list[str] = field(default_factory=list)
    repeated: int = 0  # units in ``received`` that come from scans that look repeated
    status_without_repeats: str = ""  # set only when ``repeated`` is not 0

    @property
    def variance(self) -> int:
        return self.received - self.ordered


@dataclass
class CartonIssue:
    code: str  # missing-carton, unexpected-carton, carton-mismatch, invalid-sscc or duplicate-scan
    carton: str
    detail: str


@dataclass
class Result:
    po_number: str
    lines: list[LineResult]
    cartons: list[CartonIssue]
    decision: str  # accept, variance or hold
    hold_reasons: list[str]
    notes: list[str] = field(default_factory=list)

    @property
    def issues(self) -> list[str]:
        found = {line.status for line in self.lines if line.status != "match"}
        found.update(flag for line in self.lines for flag in line.flags)
        found.update(issue.code for issue in self.cartons)
        return [code for code in ISSUES if code in found]


def _status(ordered: int, received: int, rules: Rules) -> str:
    diff = received - ordered
    if diff == 0:
        return "match"
    pct = abs(diff) / ordered * 100
    if diff > 0:
        return "over-ok" if pct <= rules.over_tolerance_pct else "over"
    return "short-ok" if pct <= rules.short_tolerance_pct else "short"


def _carton_key(carton: str) -> str:
    # The same SSCC can be written as (00)..., 00... or the bare 18 digits.
    return sscc.normalize(carton) or carton


def _by_carton(lines: list[CartonLine]) -> dict[str, Counter[str]]:
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for line in lines:
        out[_carton_key(line.carton)][line.sku] += line.qty
    return out


def _likely_cartons(code: str, asn: list[CartonLine] | None, receipts: list[CartonLine]) -> list[str]:
    """ASN SSCCs that were not scanned and differ from a scanned ``code`` by one digit."""
    shipped = dict.fromkeys(_carton_key(line.carton) for line in asn or [])
    if code in shipped:
        return []
    missing = shipped.keys() - {_carton_key(line.carton) for line in receipts}
    return [c for c in shipped if c in missing and len(c) == len(code) and sum(map(str.__ne__, c, code)) == 1]


def _carton_issues(asn: list[CartonLine] | None, receipts: list[CartonLine], rules: Rules) -> list[CartonIssue]:
    issues: list[CartonIssue] = []
    seen: set[str] = set()
    for line in [*(asn or []), *receipts]:
        key = _carton_key(line.carton)
        if key in seen:
            continue
        seen.add(key)
        normal = sscc.normalize(line.carton)
        if normal is not None and not sscc.is_valid(normal):
            detail = f"check digit should be {sscc.check_digit(normal[:17])}"
            if likely := _likely_cartons(key, asn, receipts):
                detail += f"; did you mean {' or '.join(likely)} (on the ASN, not scanned)?"
            issues.append(CartonIssue("invalid-sscc", key, detail))
        elif normal is None and rules.require_sscc:
            issues.append(CartonIssue("invalid-sscc", key, "not an 18-digit SSCC"))
    if asn is None:
        return issues
    shipped, scanned = _by_carton(asn), _by_carton(receipts)
    for carton, content in shipped.items():
        if carton not in scanned:
            units = sum(content.values())
            issues.append(CartonIssue("missing-carton", carton, f"on the ASN with {units} units, not scanned"))
        elif content != scanned[carton]:
            diffs = [
                f"{sku} asn {content.get(sku, 0)} scanned {scanned[carton].get(sku, 0)}"
                for sku in sorted(set(content) | set(scanned[carton]))
                if content.get(sku, 0) != scanned[carton].get(sku, 0)
            ]
            issues.append(CartonIssue("carton-mismatch", carton, "; ".join(diffs)))
    for carton, content in scanned.items():
        if carton not in shipped:
            issues.append(CartonIssue("unexpected-carton", carton, f"scanned with {sum(content.values())} units"))
    return issues


def _repeats(receipts: list[CartonLine], rules: Rules) -> list[tuple[CartonLine, str]]:
    """Receipt lines that look like an earlier scan recorded again, with the reason, in file order.

    Same scan_id with the same carton, SKU, condition and quantity is always a repeat. With
    ``duplicate_scan_seconds`` set, so is the same content scanned again within that many seconds.
    """
    found: list[tuple[CartonLine, str]] = []
    first_by_id: dict[tuple, CartonLine] = {}
    timed: dict[tuple, list[CartonLine]] = defaultdict(list)
    for line in receipts:
        content = (_carton_key(line.carton), line.sku, line.condition, line.qty)
        if line.scan_id:
            first = first_by_id.setdefault((line.scan_id, *content), line)
            if first is not line:
                found.append((line, f"scan_id {line.scan_id} already on line {first.line}"))
                continue
        if rules.duplicate_scan_seconds and line.scanned_at is not None:
            timed[content].append(line)
    for lines in timed.values():
        lines.sort(key=lambda x: x.scanned_at)
        for prev, line in zip(lines, lines[1:], strict=False):
            gap = (line.scanned_at - prev.scanned_at).total_seconds()
            if gap <= rules.duplicate_scan_seconds:
                found.append((line, f"{gap:g} s after line {prev.line}"))
    return sorted(found, key=lambda item: item[0].line)


def _spellings(*files: list) -> dict[str, list[str]]:
    """Every way each SKU is written, keyed by its case-folded form, in the order first seen."""
    out: dict[str, list[str]] = defaultdict(list)
    for lines in files:
        for line in lines:
            names = out[line.sku.casefold()]
            if line.sku not in names:
                names.append(line.sku)
    return out


def reconcile(
    po: list[OrderLine],
    receipts: list[CartonLine],
    asn: list[CartonLine] | None = None,
    rules: Rules | None = None,
) -> Result:
    """Reconcile one delivery against its purchase order and, if there is one, its ship notice."""
    rules = rules or Rules()
    notes: list[str] = []
    spellings = _spellings(po, asn or [], receipts)
    if rules.ignore_sku_case:
        # One name per SKU: the PO's spelling, else the ASN's, else the first scan's.
        name = {key: names[0] for key, names in spellings.items()}
        po = [replace(line, sku=name[line.sku.casefold()]) for line in po]
        asn = None if asn is None else [replace(line, sku=name[line.sku.casefold()]) for line in asn]
        receipts = [replace(line, sku=name[line.sku.casefold()]) for line in receipts]
    else:
        notes = [
            f"SKUs {', '.join(names[:-1])} and {names[-1]} differ only by upper and lower case; "
            "set ignore_sku_case = true in the rules file to treat them as one"
            for names in spellings.values()
            if len(names) > 1
        ]
    ordered: Counter[str] = Counter()
    for line in po:
        ordered[line.sku] += line.qty
    shipped: Counter[str] = Counter()
    for line in asn or []:
        shipped[line.sku] += line.qty
    good: Counter[str] = Counter()
    damaged: Counter[str] = Counter()
    for line in receipts:
        (damaged if line.condition == "damaged" else good)[line.sku] += line.qty

    repeats = _repeats(receipts, rules)
    repeated: Counter[str] = Counter()
    for line, _ in repeats:
        if line.condition != "damaged" or rules.damaged_counts_as_received:
            repeated[line.sku] += line.qty
    repeat_skus = {line.sku for line, _ in repeats}

    extra = sorted((set(shipped) | set(good) | set(damaged)) - set(ordered))
    lines: list[LineResult] = []
    for sku in [*ordered, *extra]:
        received = good[sku] + (damaged[sku] if rules.damaged_counts_as_received else 0)
        status = _status(ordered[sku], received, rules) if sku in ordered else "not-on-po"
        flags = ["damaged"] if damaged[sku] else []
        if asn is not None:
            scanned = good[sku] + damaged[sku]
            if scanned < shipped[sku]:
                flags.append("asn-short")
            elif scanned > shipped[sku]:
                flags.append("asn-over")
            if sku in ordered and shipped[sku] == 0:
                flags.append("not-shipped")
            elif shipped[sku] < ordered[sku]:
                flags.append("asn-short-of-po")
        if sku in repeat_skus:
            flags.append("duplicate-scan")
        line = LineResult(
            sku, ordered[sku], shipped[sku] if asn is not None else None, received, damaged[sku], status, flags
        )
        if repeated[sku]:
            line.repeated = repeated[sku]
            without = received - repeated[sku]
            line.status_without_repeats = _status(ordered[sku], without, rules) if sku in ordered else "not-on-po"
        lines.append(line)

    cartons = _carton_issues(asn, receipts, rules)
    cartons += [
        CartonIssue("duplicate-scan", _carton_key(line.carton), f"{line.sku} {line.qty} on line {line.line}, {why}")
        for line, why in repeats
    ]
    result = Result(po[0].po_number if po else "", lines, cartons, "accept", [], notes)
    issues = result.issues
    result.hold_reasons = [code for code in issues if code in rules.hold_on]
    result.decision = "hold" if result.hold_reasons else "variance" if issues else "accept"
    return result
