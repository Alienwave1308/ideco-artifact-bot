from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "web/static/brand"
_DATA = (ASSETS / "tokens.json").read_bytes()
PROFILE = json.loads(_DATA)
PROFILE_ID = f"{PROFILE['id']}/{PROFILE['version']}"
PROFILE_SHA256 = sha256(_DATA).hexdigest()
STAMP = f"{PROFILE_ID}:{PROFILE_SHA256}"


def artifact_guidance():
    """Trusted formatting context for adapters; no supplied code or global skill install."""
    return {
        "profile": deepcopy(PROFILE),
        "profile_sha256": PROFILE_SHA256,
        "formats": {
            "html": "Local Manrope font files, official SVG, orange/purple palette, left-aligned text.",
            "pdf": "Local Manrope/Open Sans TTF, official logo, embedded fonts, left-aligned text; verify rendering.",
            "docx": "Open Sans 11 pt. Formal letters require the supplied letter template; preserve its headers/footers.",
            "pptx": "Manrope and official logo for new drafts. Preserve existing approved layouts/masters when merging.",
            "graphics": "Use original SVG/PNG assets, palette and logo clear space. Do not redraw or distort the logo.",
        },
        "delivery": "Design compliance does not grant fact-check/review approval. Never label an unreviewed output as approved.",
    }
