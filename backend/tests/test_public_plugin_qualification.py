import pytest

from scripts.qualify_public_plugins import CONTRACT, REQUIRED, qualify, source_digest


def test_portable_contract_is_stable_and_cannot_confer_desktop_support():
    result = qualify()
    assert result["schema"] == CONTRACT and result["result"] == "passed"
    assert result["executedPlugins"] is False and result["desktopQualified"] is False
    assert len(result["activationOrder"]) >= len(REQUIRED)
    assert len(set(result["rejected"])) == 10
    assert "missing-dependency" in result["rejected"]
    assert "wss-wildcard" in result["rejected"]
    assert result == qualify()


def test_comparable_hash_binds_names_and_contents_but_not_line_endings(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.write_bytes(b"abc\r\n")
    second.write_bytes(b"abc\n")
    digest = source_digest(tmp_path, [first, second])
    assert digest == source_digest(tmp_path, [second, first])
    assert source_digest(tmp_path, [first]) != source_digest(tmp_path, [second])
    first.write_bytes(b"abc\n")
    assert digest == source_digest(tmp_path, [first, second])
    second.write_bytes(b"changed")
    assert digest != source_digest(tmp_path, [first, second])


def test_absent_examples_are_not_a_green_check(tmp_path):
    with pytest.raises(ValueError, match="Missing required examples"):
        qualify(tmp_path)
