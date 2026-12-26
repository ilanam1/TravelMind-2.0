"""Write the current, credential-free API contract without starting either service."""
import json
from pathlib import Path
import sys

WEB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB.parent))

from backend.config import Settings  # noqa: E402
from backend.main import create_app  # noqa: E402

destination = WEB / ".generated" / "openapi.json"
destination.parent.mkdir(exist_ok=True)
schema = create_app(Settings()).openapi()
destination.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"Wrote {destination.relative_to(WEB)}")

