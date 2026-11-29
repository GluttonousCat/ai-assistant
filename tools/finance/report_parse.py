"""Report layout parse persistence boundary; callers never hold PG transactions."""

from storage.repositories.report_parse import PARSER, load_parse, save_parse

__all__ = ["PARSER", "load_parse", "save_parse"]
