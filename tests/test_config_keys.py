"""catalog.yml key handling: snake_case aliases and unknown-key warnings."""

import logging

from geodatacatalog.config import load_catalog


def _write(tmp_path, search, product):
    import yaml

    yml = tmp_path / "catalog.yml"
    yml.write_text(yaml.safe_dump(
        {"prov": {"search": search, "products": {"l": product}}}), encoding="utf-8")
    return yml


def test_snake_case_keys_are_accepted(tmp_path):
    yml = _write(
        tmp_path,
        {"type": "REST", "api_endpoint": "https://example.org",
         "bbox_params": {"geometry": "{minx},{miny},{maxx},{maxy}"},
         "params": {"f": "geojson"}},
        {"product_type": "1/query", "data_key": "features"},
    )
    cat = load_catalog(yml, cache_dir=str(tmp_path / "cache"))
    layer = cat.layers["prov__l"]
    assert layer.url == "https://example.org/1/query"
    assert layer.bbox_params == {"geometry": "{minx},{miny},{maxx},{maxy}"}
    assert layer.data_key == "features"


def test_camel_case_keys_still_work(tmp_path):
    yml = _write(
        tmp_path,
        {"type": "REST", "api_endpoint": "https://example.org",
         "bboxParams": {"geometry": "{minx},{miny},{maxx},{maxy}"}},
        {"productType": "1/query", "dataKey": "features"},
    )
    cat = load_catalog(yml, cache_dir=str(tmp_path / "cache"))
    layer = cat.layers["prov__l"]
    assert layer.url == "https://example.org/1/query"
    assert layer.bbox_params["geometry"] == "{minx},{miny},{maxx},{maxy}"
    assert layer.data_key == "features"


def test_unknown_key_warns_with_suggestion(tmp_path, caplog):
    yml = _write(
        tmp_path,
        {"type": "REST", "api_endpoint": "https://example.org",
         "bbox_paramz": {"geometry": "{minx},{miny},{maxx},{maxy}"}},
        {"productType": "1/query"},
    )
    with caplog.at_level(logging.WARNING):
        load_catalog(yml, cache_dir=str(tmp_path / "cache"))
    assert "unknown key 'bbox_paramz'" in caplog.text
    assert "did you mean 'bbox_param'" in caplog.text
