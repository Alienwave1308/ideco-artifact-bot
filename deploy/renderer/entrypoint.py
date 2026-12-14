"""Bounded one-shot stdin/stdout protocol. Run only inside the isolated renderer."""

import base64
import json
import sys
from agents.contracts import Draft
from core.coordination import canonical
from core.pipeline.design import OfficeRenderer


def main():
    value = sys.stdin.buffer.read(15000001)
    if len(value) > 15000000:
        raise ValueError("Input too large")
    request = json.loads(value)
    if set(request) != {"data", "format", "draft"} or request["format"] not in {
        "docx",
        "pptx",
    }:
        raise ValueError("Invalid protocol")
    data = base64.b64decode(request["data"], validate=True)
    if len(data) > 10000000:
        raise ValueError("Office file too large")
    draft = Draft.model_validate_json(canonical(request["draft"]))
    pdf, report = OfficeRenderer().render(data, request["format"], draft)
    sys.stdout.write(
        json.dumps({"pdf": base64.b64encode(pdf).decode("ascii"), "report": report})
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Do not echo document content, parser errors or filesystem paths.
        sys.stderr.write("renderer_failed\n")
        raise SystemExit(1)
