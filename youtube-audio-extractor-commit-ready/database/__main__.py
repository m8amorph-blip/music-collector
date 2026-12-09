"""Initialize the configured operational database without touching the CSV."""

from database.state import StateDatabase
from config.settings import DATABASE_PATH


def main() -> None:
    StateDatabase(DATABASE_PATH).initialize()
    print(f"Initialized operational database: {DATABASE_PATH}")


if __name__ == "__main__":
    main()
