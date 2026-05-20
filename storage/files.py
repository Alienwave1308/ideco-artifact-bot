import os
import shutil
from pathlib import Path

import config


def ensure_dirs() -> None:
    Path(config.ARTIFACTS_DIR).mkdir(parents=True, exist_ok=True)


def artifact_path(type_: str, vendor: str, filename: str) -> str:
    folder = Path(config.ARTIFACTS_DIR) / _slug(type_) / _slug(vendor or "general")
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder / os.path.basename(filename))


def save_file(src: str, type_: str, vendor: str, filename: str) -> str:
    dst = artifact_path(type_, vendor, filename)
    shutil.copy2(src, dst)
    return dst


def delete_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _slug(text: str) -> str:
    return text.lower().replace(" ", "-").replace("/", "-")
