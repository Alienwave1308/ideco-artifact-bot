import json, os, signal, subprocess, sys, tempfile
from pathlib import Path
from core.files.validation import UploadRejected


def extract(kind, data):
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(
        prefix="ideco-parse-"
    ) as name, tempfile.TemporaryFile() as output:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(root),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "core.files.worker", kind],
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.DEVNULL,
            cwd=name,
            env=env,
            start_new_session=True,
        )
        try:
            process.communicate(data, timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise UploadRejected("parser_timeout") from None
        if process.returncode or os.fstat(output.fileno()).st_size > 1000000:
            raise UploadRejected("extraction_failed")
        output.seek(0)
        result = json.loads(output.read(1000001))
    if (
        set(result) != {"text", "warnings"}
        or not isinstance(result["text"], str)
        or not 1 <= len(result["text"]) <= 50000
        or not isinstance(result["warnings"], list)
    ):
        raise UploadRejected("invalid_extraction")
    return result
