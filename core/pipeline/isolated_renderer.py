"""Opt-in OCI renderer transport. Requires an operator-built, digest-pinned image.

Container execution is intentionally not the local default. No host paths,
credentials, network or container socket are passed to the renderer container.
"""

import base64
from hashlib import sha256
import json
import os
import re
import signal
import subprocess
import tempfile
from uuid import uuid4
from threading import Event, Thread
from core.pipeline.design import RendererUnavailable
from branding.profile import PROFILE_SHA256


class ContainerRenderer:
    id = "isolated-office-render-check"
    version = "1"
    synthetic = False

    def __init__(self, image, *, executable="docker"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9./_-]*@sha256:[0-9a-f]{64}", image):
            raise ValueError("Digest-pinned trusted image required")
        self.image, self.executable = image, executable
        # Existing delivery gates pin renderer.version on each download.
        self.version = "1:" + image.rsplit("sha256:", 1)[1]

    def command(self):
        return [
            self.executable,
            "--host=unix:///var/run/docker.sock",
            "run",
            "--name",
            "ideco-render-" + uuid4().hex,
            "--interactive",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65532:65532",
            "--pids-limit=128",
            "--memory=512m",
            "--memory-swap=512m",
            "--cpus=1",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=128m",
            self.image,
        ]

    def render(self, data, format, draft, *, letter_template=None):
        if letter_template is not None:
            raise RendererUnavailable("container_template_not_packaged")
        if (
            format not in {"docx", "pptx"}
            or not isinstance(data, bytes)
            or len(data) > 10000000
        ):
            raise ValueError("Bounded Office data required")
        from core.pipeline.design import inspect_office

        if "external_relationship" in inspect_office(data, format):
            raise RendererUnavailable("unsafe_office_relationship")
        payload = json.dumps(
            {
                "data": base64.b64encode(data).decode("ascii"),
                "format": format,
                "draft": draft.model_dump(mode="json"),
            },
            ensure_ascii=False,
        ).encode()
        command = self.command()
        container_name = command[command.index("--name") + 1]
        with tempfile.TemporaryFile() as output:
            stop = Event()
            exceeded = Event()

            def monitor():
                while not stop.wait(0.05):
                    if os.fstat(output.fileno()).st_size > 30000000:
                        exceeded.set()
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        return

            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                raise RendererUnavailable("container_runtime_unavailable") from None
            watcher = Thread(target=monitor, daemon=True)
            watcher.start()
            try:
                process.communicate(payload, timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise RendererUnavailable("container_renderer_timeout") from None
            finally:
                stop.set()
                watcher.join(timeout=1)
                # Killing docker's client does not kill its daemon-side container.
                try:
                    cleanup = subprocess.run(
                        [
                            self.executable,
                            "--host=unix:///var/run/docker.sock",
                            "rm",
                            "--force",
                            container_name,
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                    if cleanup.returncode:
                        raise RendererUnavailable("container_cleanup_unconfirmed")
                except (OSError, subprocess.TimeoutExpired):
                    raise RendererUnavailable("container_cleanup_unconfirmed") from None
            if (
                exceeded.is_set()
                or process.returncode
                or os.fstat(output.fileno()).st_size > 30000000
            ):
                raise RendererUnavailable("container_renderer_failed")
            output.seek(0)
            raw = output.read(30000001)
        try:
            result = json.loads(raw)
            if set(result) != {"pdf", "report"}:
                raise ValueError("Unexpected renderer fields")
            pdf = base64.b64decode(result["pdf"], validate=True)
            report = result["report"]
            if (
                len(pdf) > 20000000
                or not pdf.startswith(b"%PDF")
                or report["artifact_hash"] != sha256(data).hexdigest()
                or report["pdf_hash"] != sha256(pdf).hexdigest()
                or report["draft_hash"] != draft.digest
                or report["brand_hash"] != PROFILE_SHA256
                or report["inspector"] != "office-render-check"
                or report["version"] != "1"
                or type(report["passed"]) is not bool
                or report["rendered"] is not True
            ):
                raise ValueError("Invalid renderer evidence")
        except (ValueError, TypeError, KeyError):
            raise RendererUnavailable("invalid_container_evidence") from None
        return pdf, report | {
            "inspector": self.id,
            "version": self.version,
            "image_digest": self.image,
        }
