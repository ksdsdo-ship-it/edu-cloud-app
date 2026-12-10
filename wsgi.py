"""Production entry point with configurable storage and explicit secrets."""
import os
from pathlib import Path
from app import create_app

for name in ("SECRET_KEY", "ADMIN_PASSWORD"):
    if len(os.environ.get(name, "")) < (32 if name == "SECRET_KEY" else 12):
        raise RuntimeError(f"Set {name} to a strong value in the hosting environment")
root = Path(os.environ.get("DATA_DIR", ".")).resolve()
root.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("STORAGE_DIR", str(root / "cloud_storage"))
app = create_app(db_path=str(root / "platform.db"))

# Optional synthetic demo accounts and course materials. No local database is uploaded.
if os.environ.get("DEMO_PASSWORD"):
    from demo_init import seed
    seed(app)
