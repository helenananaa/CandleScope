"""Qualification must reject missing workers and skipped coverage."""
import json

import pytest

from scripts.qualify_pine_host import main, summarize_junit


def test_junit_counts_skipped_and_failed_cases_without_calling_them_passed(tmp_path):
    path = tmp_path / "tests.xml"
    path.write_text('<testsuites><testsuite><testcase/><testcase><skipped/></testcase>'
                    '<testcase><failure/></testcase><testcase><error/></testcase></testsuite></testsuites>')
    assert summarize_junit(path) == {"tests": 4, "passed": 1, "failures": 1, "errors": 1, "skipped": 1}


def test_missing_runtime_retains_a_failed_receipt_and_never_replaces_it(tmp_path):
    python = tmp_path / "missing-python"
    output = tmp_path / "receipt"
    args = ["--runtime-python", str(python), "--unified-pine-descriptor", str(tmp_path / "unified-pine.json"),
            "--output", str(output)]
    assert main(args) == 1
    receipt = (output / "receipt.json").read_bytes()
    assert json.loads(receipt)["status"] == "FAILED"
    with pytest.raises(FileExistsError):
        main(args)
    assert (output / "receipt.json").read_bytes() == receipt
