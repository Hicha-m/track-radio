"""The CI gate on ZAP alerts accepts what is explained, and nothing more."""

import json

from scripts.security.zap_verdict import main


def report(tmp_path, *alerts):
    path = tmp_path / "zap.json"
    path.write_text(json.dumps({"site": [{"alerts": list(alerts)}]}))
    return path


def wildcard(directives, name="CSP: Wildcard Directive"):
    info = f"The following directives are overly broadly defined:\n{directives}"
    return {
        "pluginid": "10055",
        "alert": name,
        "riskcode": "2",
        "count": "1",
        "instances": [{"otherinfo": info}],
    }


def test_streams_and_covers_from_any_host_are_accepted(tmp_path):
    assert main(report(tmp_path, wildcard("img-src, media-src"))) == 0


def test_another_directive_or_alert_of_the_same_rule_still_fails(tmp_path):
    assert main(report(tmp_path, wildcard("img-src, script-src"))) == 1
    assert main(report(tmp_path, wildcard("img-src", "CSP: script-src unsafe-inline"))) == 1
    assert main(report(tmp_path, {**wildcard("img-src"), "instances": []})) == 1


def test_low_risk_alerts_do_not_fail(tmp_path):
    assert main(report(tmp_path, {"pluginid": "10063", "alert": "x", "riskcode": "1"})) == 0
