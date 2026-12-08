from arlo.fetchers import _http_date


def test_http_date_is_iso():
    assert _http_date("Tue, 08 Dec 2026 16:58:51 GMT").startswith("2026-12-08T16:58:51")
    assert _http_date("") == "" and _http_date("not a date") == ""
