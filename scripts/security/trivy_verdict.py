"""Summarize a Trivy JSON report; fail on CRITICAL vulnerabilities that have a fix.

Usage: python scripts/security/trivy_verdict.py report.json
"""

import json
import os
import sys
from collections import Counter


def vulnerabilities(report):
    return [
        found
        for result in report.get("Results") or []
        for found in result.get("Vulnerabilities") or []
    ]


def summarize(report):
    """Markdown summary, and the number of CRITICAL vulnerabilities with a fix."""
    found = vulnerabilities(report)
    fixable = [item for item in found if item.get("FixedVersion")]
    total = Counter(item["Severity"] for item in found)
    fixed = Counter(item["Severity"] for item in fixable)
    lines = ["## Scan de l'image (Trivy)", "", "| Gravité | Failles | Avec correctif |"]
    lines.append("| --- | --- | --- |")
    lines += [f"| {level} | {total[level]} | {fixed[level]} |" for level in ("CRITICAL", "HIGH")]
    urgent = sorted(
        {
            (item["Severity"], item["VulnerabilityID"], item["PkgName"])
            + (item.get("InstalledVersion") or "?", item["FixedVersion"])
            for item in fixable
            if item["Severity"] in ("CRITICAL", "HIGH")
        }
    )
    if urgent:
        lines += ["", "| Gravité | Faille | Paquet | Installé | Corrigé |"]
        lines.append("| --- | --- | --- | --- | --- |")
        lines += ["| " + " | ".join(row) + " |" for row in urgent]
    return "\n".join(lines) + "\n", fixed["CRITICAL"]


def main(path):
    with open(path, encoding="utf-8") as stream:
        report = json.load(stream)
    if not report.get("Results"):
        print("::error::Trivy n'a rien analysé dans l'image")
        return 1
    summary, critical = summarize(report)
    print(summary)
    if target := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(summary)
    if critical:
        print(f"::warning::{critical} faille(s) critique(s) avec correctif dans l'image")
    return 1 if critical else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
