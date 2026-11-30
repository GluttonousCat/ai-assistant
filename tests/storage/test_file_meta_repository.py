"""The file-name candidate query keeps its two shapes in the repository."""
from storage.repositories import report_analysis


def test_candidates_skip_topic_texts_and_page_only_when_forced(monkeypatch):
    calls = []

    class Reader:
        def __init__(self, **options):
            calls.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch_all(self, sql, params):
            calls.append((sql, params))
            return [{"report_id": 1}]

    monkeypatch.setattr(report_analysis, "PgClient", Reader)

    assert report_analysis.file_name_candidates(40) == [1]
    sql, params = calls[-1]
    assert "org_name IS NULL" in sql and "OFFSET" not in sql and params == (40,)
    assert "zsxq_topic" in sql and calls[0] == {"read_only": True}

    report_analysis.file_name_candidates(40, 100, force=True)
    sql, params = calls[-1]
    assert "org_name IS NULL" not in sql and "OFFSET %s" in sql and params == (40, 100)
