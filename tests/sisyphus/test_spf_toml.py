import tomllib

from dotharness.sisyphus.spf_toml import dump_toml


def test_non_bmp_strings_and_keys_round_trip() -> None:
    data = {"a": "hi 😀", "k 😀": "x\x7f\n é"}
    assert tomllib.loads(dump_toml(data)) == data
