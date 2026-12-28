import io

import pytest

from receiving_check import InputError, load_cartons, load_po, loaders


def test_load_examples(examples):
    po = load_po(examples / "po.csv")
    assert [(line.sku, line.qty) for line in po][:2] == [("WIDGET-0042", 48), ("BOLT-M6-30", 500)]
    assert po[0].po_number == "PO-4471"
    receipts = load_cartons(examples / "receipts.csv")
    assert receipts[3].condition == "damaged"


def test_headers_are_case_insensitive(write):
    path = write("po.csv", "SKU,Qty\nA,1\n")
    assert load_po(path)[0].qty == 1


@pytest.mark.parametrize("separator", [";", "\t"])
def test_header_separator_respects_case_bom_and_quoting(write, separator):
    header = separator.join(['"SKU"', " Qty ", "PO_NUMBER", '"ignored,;\tcolumn"'])
    data = separator.join(['"WIDGET;BLUE"', "2", '"PO,1"', "unused"])
    line = load_po(write("order.csv", "\ufeff" + header + "\n" + data + "\n"))[0]
    assert (line.sku, line.qty, line.po_number, line.line) == ("WIDGET;BLUE", 2, "PO,1", 2)


@pytest.mark.parametrize("separator", [",", ";", "\t"])
def test_detection_does_not_seek_on_input_streams(monkeypatch, separator):
    class NonSeekable(io.StringIO):
        def seek(self, offset, whence=io.SEEK_SET):
            raise io.UnsupportedOperation("not seekable")

    stream = NonSeekable(separator.join(["sku", "qty"]) + "\n" + separator.join(["A", "1"]) + "\n")
    monkeypatch.setattr(loaders, "open", lambda *args, **kwargs: stream, raising=False)
    line = load_po("stream.csv")[0]
    assert (line.sku, line.qty, line.line) == ("A", 1, 2)


@pytest.mark.parametrize("separator", [";", "\t"])
def test_detection_uses_the_logical_header_record(write, separator):
    header = separator.join(['"ignored\ncolumn"', "sku", "qty"])
    data = separator.join(['"extra"', "A", "1"])
    line = load_po(write("order.csv", header + "\n" + data + "\n"))[0]
    assert (line.sku, line.qty, line.line) == ("A", 1, 3)


def test_semicolon_separator_keeps_row_validation_and_line_numbers(write):
    path = write("receipts.csv", "carton;sku;qty\nC1;A;1\n;;\nC2;B;wrong\n")
    with pytest.raises(InputError, match="line 4: quantity 'wrong' is not a whole number"):
        load_cartons(path)


def test_po_errors_list_every_line(write):
    path = write("po.csv", "sku,qty\nA,1\n,2\nB,zero\nC,0\nD,1.5\n")
    with pytest.raises(InputError) as info:
        load_po(path)
    assert [e.split(": ", 1)[0].split()[-1] for e in info.value.errors] == ["3", "4", "5", "6"]


def test_several_pos_need_a_choice(write):
    path = write("po.csv", "po_number,sku,qty\nPO-1,A,1\nPO-2,B,2\n")
    with pytest.raises(InputError, match="choose one with --po-number"):
        load_po(path)
    assert [line.sku for line in load_po(path, "PO-2")] == ["B"]
    with pytest.raises(InputError, match=r"no purchase order 'PO-3' found \(the file has PO-1, PO-2\)$"):
        load_po(path, "PO-3")
    with pytest.raises(InputError, match="no purchase order 'PO-3' found$"):
        load_po(write("po.csv", "sku,qty\nA,1\n"), "PO-3")


def test_missing_columns(write):
    with pytest.raises(InputError, match="missing column"):
        load_cartons(write("r.csv", "carton,qty\nX,1\n"))


def test_carton_errors(write):
    path = write("r.csv", "carton,sku,qty,condition\n,A,1,ok\nC1,,1,ok\nC1,A,-1,ok\nC1,A,1,wet\n")
    with pytest.raises(InputError) as info:
        load_cartons(path)
    text = "\n".join(info.value.errors)
    for expected in ["empty carton", "empty sku", "not a whole number", "condition 'wet'"]:
        assert expected in text


def test_empty_file(write):
    with pytest.raises(InputError, match="empty"):
        load_po(write("po.csv", ""))


def test_blank_rows_are_skipped(write):
    # Spreadsheet exports often end with rows of empty cells.
    po = load_po(write("po.csv", "po_number,sku,qty\nPO-1,A,2\n,,\n  , ,\n"))
    assert [(line.sku, line.qty) for line in po] == [("A", 2)]
    scans = load_cartons(write("r.csv", "carton,sku,qty,condition\nC1,A,2,ok\n,,,\n"))
    assert [line.line for line in scans] == [2]


def test_row_with_only_extra_cells_is_not_blank(write):
    with pytest.raises(InputError, match="line 3: empty sku"):
        load_po(write("po.csv", "sku,qty\nA,1\n,,note\n"))


def test_scan_id_and_scanned_at(write):
    path = write(
        "r.csv",
        "carton,sku,qty,scan_id,scanned_at\nC1,A,1,7,2026-11-24T07:02:11\nC1,A,1,8,\n",
    )
    first, second = load_cartons(path)
    assert (first.scan_id, first.scanned_at.second) == ("7", 11)
    assert (second.scan_id, second.scanned_at) == ("8", None)


def test_scanned_at_with_offset_is_utc(write):
    path = write("r.csv", "carton,sku,qty,scanned_at\nC1,A,1,2026-11-24T07:00:00-08:00\nC1,A,1,2026-11-24T15:00:05Z\n")
    first, second = load_cartons(path)
    assert first.scanned_at.tzinfo is None and (second.scanned_at - first.scanned_at).total_seconds() == 5


def test_scanned_at_errors(write):
    with pytest.raises(InputError, match="line 2: scanned_at 'yesterday'"):
        load_cartons(write("r.csv", "carton,sku,qty,scanned_at\nC1,A,1,yesterday\n"))
    mixed = "carton,sku,qty,scanned_at\nC1,A,1,2026-11-24T07:00:00\nC1,A,1,2026-11-24T07:00:00+00:00\n"
    with pytest.raises(InputError, match="mixes times with and without a UTC offset"):
        load_cartons(write("r.csv", mixed))
