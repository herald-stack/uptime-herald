# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_openapi.py - /openapi.json describes the API well enough to use without reading
anything else.

The file is generated from the route declarations, so the addresses, the parameter
names, the types, and the limits cannot disagree with the code. What the
declarations cannot say is written in src/api_docs.py. These tests fail when an
endpoint or a parameter is added without that text, so a new one cannot be left
undescribed.
"""

from fastapi.testclient import TestClient

from src.main import app

client = TestClient(app)


def _spec() -> dict:
    return client.get("/openapi.json").json()


def test_only_the_api_is_described_not_the_dashboard_pages():
    paths = set(_spec()["paths"])
    assert paths, "no paths"
    assert paths <= {p for p in paths if p.startswith("/api/") or p == "/health"}


def test_every_endpoint_has_a_summary_a_description_and_an_example_answer():
    missing = []
    for path, operations in _spec()["paths"].items():
        for method, op in operations.items():
            if not op.get("summary") or not op.get("description"):
                missing.append(f"{method.upper()} {path}: summary or description")
            ok = op.get("responses", {}).get("200", {})
            example = ok.get("content", {}).get("application/json", {}).get("example")
            if example is None:
                missing.append(f"{method.upper()} {path}: example answer")
    assert not missing, "\n".join(missing)


def test_every_parameter_has_a_description():
    missing = []
    for path, operations in _spec()["paths"].items():
        for method, op in operations.items():
            for parameter in op.get("parameters", []):
                if not parameter.get("description"):
                    missing.append(f"{method.upper()} {path}: {parameter['name']}")
    assert not missing, "\n".join(missing)


def test_per_page_does_not_claim_a_default_of_zero():
    parameters = _spec()["paths"]["/api/checks"]["get"]["parameters"]
    per_page = next(p for p in parameters if p["name"] == "per_page")
    assert "default" not in per_page["schema"]
    assert any(
        option.get("minimum") == 1 and option.get("maximum") == 1000
        for option in per_page["schema"]["anyOf"]
    )
    assert "checks_per_page" in per_page["description"]


def test_every_endpoint_that_reads_the_configuration_lists_the_503():
    for path, operations in _spec()["paths"].items():
        responses = operations["get"]["responses"]
        reads_configuration = path not in ("/api/info", "/api/warnings", "/health")
        assert ("503" in responses) == reads_configuration, path


def test_every_endpoint_for_one_monitor_lists_the_404():
    for path, operations in _spec()["paths"].items():
        if path.startswith("/api/monitor/"):
            assert "404" in operations["get"]["responses"], path


def test_every_endpoint_with_pages_lists_the_404_for_a_page_after_the_last():
    for path, operations in _spec()["paths"].items():
        names = {p["name"] for p in operations["get"].get("parameters", [])}
        if "page" in names:
            assert "404" in operations["get"]["responses"], path
