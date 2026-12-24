"""The image scan warns about what can be fixed, and only fails on critical flaws."""

import json

import pytest

from scripts.security.trivy_verdict import main


def report(tmp_path, *found):
    path = tmp_path / "report.json"
    items = [
        {
            "Severity": severity,
            "VulnerabilityID": "CVE-1",
            "PkgName": "openssl",
            "InstalledVersion": "1",
            **({"FixedVersion": fixed} if fixed else {}),
        }
        for severity, fixed in found
    ]
    path.write_text(json.dumps({"Results": [{"Vulnerabilities": items}]}), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    ("found", "code"),
    [
        ([], 0),
        ([("HIGH", "2")], 0),
        ([("CRITICAL", None)], 0),
        ([("CRITICAL", "2")], 1),
    ],
)
def test_only_critical_flaws_with_a_fix_fail(tmp_path, monkeypatch, found, code):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main(report(tmp_path, *found)) == code


def test_summary_lists_fixable_flaws_and_counts_the_others(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    main(report(tmp_path, ("HIGH", "2"), ("HIGH", None)))
    text = summary.read_text(encoding="utf-8")
    assert "| HIGH | 2 | 1 |" in text
    assert "| HIGH | CVE-1 | openssl | 1 | 2 |" in text


def test_an_empty_report_is_not_a_clean_image(tmp_path):
    path = tmp_path / "report.json"
    path.write_text("{}", encoding="utf-8")
    assert main(str(path)) == 1
