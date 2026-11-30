"""Column catalog reads behind the schema description handed to the model."""

from storage.pg import PgClient


def columns_by_relation(schemas=("stock", "fin")) -> dict[str, list[str]]:
    """Column names in physical order for each relation of the schemas, keyed 'schema.table'."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            "SELECT table_schema, table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = ANY(%s) "
            "ORDER BY table_schema DESC, table_name, ordinal_position",
            (list(schemas),),
        )
    columns: dict[str, list[str]] = {}
    for row in rows:
        relation = f"{row['table_schema']}.{row['table_name']}"
        columns.setdefault(relation, []).append(row["column_name"])
    return columns
