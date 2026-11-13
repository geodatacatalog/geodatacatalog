"""Regression tests for ``GeoDataCatalog.info()`` (indexing and filtering)."""

from types import SimpleNamespace

import pytest

from geodatacatalog.catalog import GeoDataCatalog

LYS = "sandre_zpl__sage_bassins_versants_nommes"


class _StubLayer:
    """Minimal stand-in for a layer: no network, just the attributes ``info()`` reads."""

    def __init__(self, layer_id: str, typename: str, description: str = ""):
        self.layer_id = layer_id
        self.url = "https://example.org/wfs"
        self.description = description
        self.kind = SimpleNamespace(name="VECTOR")
        self.product = SimpleNamespace(typename=typename)


@pytest.fixture()
def catalog(tmp_path):
    cat = GeoDataCatalog(layers=[], cache_dir=str(tmp_path))
    cat.add_layer(_StubLayer(LYS, "sa:Sage_FXX", "Périmètre officiel du SAGE de la Lys"))
    cat.add_layer(_StubLayer("ign__communes", "ADMINEXPRESS-COG.LATEST:commune"))
    return cat


def test_info_is_indexed_by_layer_id(catalog):
    df = catalog.info()
    assert df.index.name == "layer_id"
    assert set(df.index) == {LYS, "ign__communes"}
    # ``layer_id`` stays a column, so both access styles work
    assert "layer_id" in df.columns
    assert df.loc[LYS]["provider"] == "sandre_zpl"
    assert len(df.loc[[LYS]]) == 1
    assert len(df[df["provider"] == "sandre_zpl"]) == 1


def test_info_legacy_range_index(catalog):
    df = catalog.info(index=False)
    assert df.index.name is None
    assert list(df.index) == [0, 1]


def test_info_filter_accepts_provider_identifier(catalog):
    df = catalog.info(layer="sa:Sage_FXX")
    assert len(df) == 1
    assert df.index[0] == LYS
    assert df.iloc[0]["product"] == "sage_bassins_versants_nommes"


def test_info_filter_unknown_layer_hints(catalog):
    with pytest.raises(ValueError, match="Did you mean"):
        catalog.info(layer="sage_ly")
