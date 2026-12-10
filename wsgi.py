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

# Render stores secrets in environment variables. Materialize the OAuth token
# only in /tmp with owner-only permissions; never write it into the repository.
if os.environ.get("GDRIVE_TOKEN_JSON"):
    token_path = Path("/tmp/educloud-gdrive-token.json")
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as token_file:
        token_file.write(os.environ["GDRIVE_TOKEN_JSON"])
    os.environ["GDRIVE_TOKEN"] = str(token_path)

app = create_app(db_path=str(root / "platform.db"))

# Load supplied course materials without adding shared demo accounts.
if os.environ.get("SEED_MATERIALS") == "1":
    from demo_init import seed_materials
    seed_materials(app)

# Optional synthetic demo accounts. Keep disabled for real student data.
if os.environ.get("DEMO_PASSWORD"):
    from demo_init import seed
    seed(app)
