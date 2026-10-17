from src.parsers import extract_shoe_size


def test_prefers_explicit_shoe_size_over_apparel_size():
    labels = [
        {"propertyName": "尺码", "valueName": "L"},
        {"propertyName": "鞋码", "valueName": "42.5"},
    ]
    assert extract_shoe_size(labels, []) == "42.5"


def test_reads_shoe_size_from_extended_labels():
    labels = [{"properties": "颜色:黑色##尺码:EU 40-42##鞋码:43##"}]
    assert extract_shoe_size([], labels) == "EU 40-42"


def test_keeps_explicit_us_size():
    assert extract_shoe_size([{"propertyName": "尺码", "valueName": "US 9.5"}], []) == "US 9.5"


def test_ignores_unlabelled_or_unknown_size():
    assert extract_shoe_size([{"propertyName": "尺码", "valueName": "M"}], []) == ""
    assert extract_shoe_size([{"propertyName": "鞋码", "valueName": "未标注"}], []) == ""
