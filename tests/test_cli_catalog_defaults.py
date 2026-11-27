"""The catalog path must come from the settings, never be hard-coded."""
import os

from geodatacatalog.explorer.cli import _default_catalog_path, build_parser
from geodatacatalog.settings import load_settings


def _subparser(name):
    parser = build_parser()
    return parser._subparsers._group_actions[0].choices[name]


def test_default_catalog_path_is_the_setting():
    assert _default_catalog_path() == load_settings().catalog
    assert _default_catalog_path() != "catalog.yml"
    assert _default_catalog_path().startswith(os.path.expanduser("~"))


def test_add_and_init_catalog_default_to_the_setting():
    expected = load_settings().catalog
    assert _subparser("add").get_default("output") == expected
    assert _subparser("init-catalog").get_default("output") == expected


def test_help_mentions_the_configured_path():
    expected = load_settings().catalog
    fmt = _subparser("fetch")._actions
    catalog_action = next(a for a in fmt if a.dest == "catalog")
    assert expected in catalog_action.help
