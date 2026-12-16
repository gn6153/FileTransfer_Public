import os
from pathlib import Path


def data_directory():
    checkout = Path(__file__).resolve().parent.parent
    if (checkout / ".git").exists():
        return checkout / "local_test"
    local_app_data = os.environ.get("LOCALAPPDATA")
    user_data = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return user_data / "FileTransfer"
