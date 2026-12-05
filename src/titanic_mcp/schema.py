"""Data dictionary for the Titanic database, returned by the describe_schema tool."""

from contextlib import closing
from functools import cache

from pydantic import BaseModel, Field

from titanic_mcp import db

NOTES = (
    "Star schema. Observation has one row per passenger. Each *_id column in Observation joins the lookup "
    "table that has a column with the same name, for example Observation.sex_id = Sex.sex_id. The database "
    "declares no keys or foreign keys. The id -1 means unknown and maps to a NULL label. "
    "Example: SELECT s.sex, AVG(o.survived) AS survival_rate "
    "FROM Observation o JOIN Sex s ON s.sex_id = o.sex_id GROUP BY s.sex"
)

# Table name -> (table description, column name -> column description).
DICTIONARY: dict[str, tuple[str, dict[str, str]]] = {
    "Observation": (
        "One row per passenger.",
        {
            "survived": "1 if the passenger survived, 0 if not.",
            "pclass": "Ticket class: 1 = first, 2 = second, 3 = third. Equals class_id + 1.",
            "age": "Age in years, fractional below 1. NULL when unknown (177 passengers).",
            "sibsp": "Number of siblings and spouses aboard.",
            "parch": "Number of parents and children aboard.",
            "fare": "Ticket fare in British pounds.",
            "adult_male": "1 if who is man, else 0.",
            "alone": "1 if sibsp + parch = 0, else 0.",
            "sex_id": "Joins Sex.sex_id.",
            "embarked_id": "Joins Embarked.embarked_id. -1 is unknown.",
            "class_id": "Joins Class.class_id.",
            "who_id": "Joins Who.who_id.",
            "deck_id": "Joins Deck.deck_id. -1 is unknown, which is most passengers.",
            "embark_town_id": "Joins EmbarkTown.embark_town_id. -1 is unknown.",
            "alive_id": "Joins Alive.alive_id. Same meaning as survived.",
        },
    ),
    "Sex": (
        "Passenger sex. 0 = female, 1 = male.",
        {"sex_id": "Key.", "sex": "female or male."},
    ),
    "Class": (
        "Ticket class. 0 = First, 1 = Second, 2 = Third.",
        {"class_id": "Key.", "class": "First, Second or Third."},
    ),
    "Who": (
        "Age and sex group. 0 = child (age below 16), 1 = man, 2 = woman. Unknown ages count as man or woman.",
        {"who_id": "Key.", "who": "child, man or woman."},
    ),
    "Deck": (
        "Cabin deck. 0 to 6 = A to G. -1 = unknown.",
        {"deck_id": "Key.", "deck": "A to G, or NULL when unknown."},
    ),
    "Embarked": (
        "Port of embarkation as a one-letter code. 0 = C, 1 = Q, 2 = S. -1 = unknown.",
        {"embarked_id": "Key.", "embarked": "C, Q, S, or NULL when unknown."},
    ),
    "EmbarkTown": (
        "Port of embarkation. 0 = Cherbourg, 1 = Queenstown, 2 = Southampton. -1 = unknown.",
        {"embark_town_id": "Key.", "embark_town": "Cherbourg, Queenstown, Southampton, or NULL when unknown."},
    ),
    "Alive": (
        "Survival label. 0 = no, 1 = yes.",
        {"alive_id": "Key.", "alive": "no or yes."},
    ),
}


class Column(BaseModel):
    """One column of a table."""

    name: str
    type: str = Field(description="Declared SQLite type.")
    description: str


class Table(BaseModel):
    """One table and its columns."""

    name: str
    description: str
    row_count: int
    columns: list[Column]


class Schema(BaseModel):
    """All tables in the database, with a data dictionary."""

    notes: str = Field(description="How the tables relate, with an example join.")
    tables: list[Table]


@cache
def describe() -> Schema:
    """Combine the data dictionary with the column types and row counts from the database."""
    tables: list[Table] = []
    with closing(db.connect()) as conn:
        for name, (description, columns) in DICTIONARY.items():
            info = conn.execute("SELECT name, type FROM pragma_table_info(?)", (name,)).fetchall()
            (row_count,) = conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()  # noqa: S608  # name is a constant
            tables.append(
                Table(
                    name=name,
                    description=description,
                    row_count=row_count,
                    columns=[Column(name=col, type=type_, description=columns[col]) for col, type_ in info],
                )
            )
    return Schema(notes=NOTES, tables=tables)
