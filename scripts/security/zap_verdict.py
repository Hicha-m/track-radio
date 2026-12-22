"""Fail on OWASP ZAP alerts of medium or high risk that are not explained below.

Usage: python scripts/security/zap_verdict.py zap-report.json
"""

import json
import sys

# Alerts reviewed and accepted, as (rule, exact name, only these directives): a rule
# covers several alerts, and one accepted directive must not hide another one.
ACCEPTED = [
    # The player plays the streams of any radio, some over http, and covers come from
    # the hosts of many catalogues: neither can be listed. Scripts, frames, objects and
    # forms stay restricted; images and audio run no code.
    ("10055", "CSP: Wildcard Directive", {"img-src", "media-src"}),
]


def reported_directives(instance):
    """ZAP ends its explanation with the directives concerned, on their own line."""
    lines = (instance.get("otherinfo") or "unknown").splitlines()
    return {part.strip() for part in lines[-1].split(",")}


def accepted(alert):
    instances = alert.get("instances") or []
    return any(
        str(alert.get("pluginid")) == rule
        and alert.get("alert") == name
        and instances
        and all(reported_directives(instance) <= directives for instance in instances)
        for rule, name, directives in ACCEPTED
    )


def main(path):
    report = json.load(open(path))
    findings = []
    for site in report.get("site", []):
        for alert in site.get("alerts", []):
            risk = int(alert.get("riskcode", 0))
            rule = str(alert.get("pluginid"))
            if risk >= 2 and not accepted(alert):
                findings.append((risk, rule, alert.get("alert"), alert.get("count")))
    for risk, rule, name, count in sorted(findings, reverse=True):
        print(f"risk {risk} rule {rule}: {name} ({count} instances)")
    print(f"{len(findings)} unexplained medium or high risk alerts")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
