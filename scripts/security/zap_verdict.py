"""Fail on OWASP ZAP alerts of medium or high risk that are not explained below.

Usage: python scripts/security/zap_verdict.py zap-report.json
"""

import json
import sys

# Alerts reviewed and accepted, with their reason. Add one only with a reason.
ACCEPTED = {
    # Pages are rendered per request; caching hints are deliberate per route.
}


def main(path):
    report = json.load(open(path))
    findings = []
    for site in report.get("site", []):
        for alert in site.get("alerts", []):
            risk = int(alert.get("riskcode", 0))
            rule = str(alert.get("pluginid"))
            if risk >= 2 and rule not in ACCEPTED:
                findings.append((risk, rule, alert.get("alert"), alert.get("count")))
    for risk, rule, name, count in sorted(findings, reverse=True):
        print(f"risk {risk} rule {rule}: {name} ({count} instances)")
    print(f"{len(findings)} unexplained medium or high risk alerts")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
