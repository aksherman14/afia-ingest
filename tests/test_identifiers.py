import pytest

from afia_ingest.identifiers import (InvalidIdentifier, isbn13_to_10, normalize_gtin, normalize_isbn,
                                     normalize_ndc, normalize_plu, upce_to_upca)
from afia_ingest.adapters.dailymed import drug_upc
from afia_ingest.adapters.notices import extract_gtins, extract_lots


def test_gtin_forms_converge():
    assert normalize_gtin("737628064502") == normalize_gtin("0737628064502") == normalize_gtin("00737628064502")
    assert normalize_gtin("7 37628 06450 2") == "00737628064502"
    with pytest.raises(InvalidIdentifier):
        normalize_gtin("737628064503")


def test_upce():
    assert upce_to_upca("04252614") == "042100005264"
    assert normalize_gtin("04252614") == "00042100005264"


def test_isbn():
    assert normalize_isbn("0-14-032872-6") == "9780140328721"
    assert isbn13_to_10("9780140328721") == "0140328726"
    with pytest.raises(InvalidIdentifier):
        normalize_isbn("9780140328722")


def test_ndc_layouts():
    assert normalize_ndc("0002-3227-30") == ("ndc_package", "00002-3227-30")
    assert normalize_ndc("55500-111-14") == ("ndc_package", "55500-0111-14")
    assert normalize_ndc("12345-6789-1") == ("ndc_package", "12345-6789-01")
    assert normalize_ndc("55500-111") == ("ndc_product", "55500-0111")
    with pytest.raises(InvalidIdentifier):
        normalize_ndc("5550011114")   # 10 digits unhyphenated: ambiguous
    assert drug_upc("55500-111-14") == "00355500111146"


def test_plu():
    assert normalize_plu("4011") == "4011" and normalize_plu("94011") == "94011"
    with pytest.raises(InvalidIdentifier):
        normalize_plu("84011")


def test_notice_text_extraction():
    assert extract_gtins("Trail Mix, UPC 0 70000 00001 0, 8 oz") == ["00070000000010"]
    assert extract_gtins("Order 123456789") == []
    assert extract_lots("Lot numbers: 24A117, 24A118. Best By 06/30/2027") == ["24A117", "24A118"]
    assert extract_lots("All codes") == []
