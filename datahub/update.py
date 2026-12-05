"""Forward the legacy CLI to the sync command."""
from datahub.sync import main


if __name__ == "__main__":
    raise SystemExit(main())
