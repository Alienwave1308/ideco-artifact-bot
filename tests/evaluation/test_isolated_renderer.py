import pytest
from core.pipeline.isolated_renderer import ContainerRenderer
from core.pipeline.design import RendererUnavailable

IMAGE = "ideco-renderer@sha256:" + "a" * 64


def test_isolation_is_mandatory_and_no_host_mounts_or_credentials_are_passed():
    command = ContainerRenderer(IMAGE).command()
    for value in [
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65532:65532",
        "--pids-limit=128",
        "--memory=512m",
        "--cpus=1",
        "--pull=never",
    ]:
        assert value in command
    assert "-v" not in command and "--mount" not in command and "--env" not in command
    assert command[-1] == IMAGE


@pytest.mark.parametrize(
    "image",
    [
        "latest",
        "ideco-renderer:latest",
        "--privileged",
        "https://foreign/image@sha256:" + "b" * 64,
    ],
)
def test_unpinned_or_option_like_images_are_rejected(image):
    with pytest.raises(ValueError):
        ContainerRenderer(image)


def test_supplied_host_template_is_never_mounted_into_renderer():
    with pytest.raises(RendererUnavailable, match="container_template_not_packaged"):
        ContainerRenderer(IMAGE).render(
            b"fake", "docx", None, letter_template="/private/file"
        )


@pytest.mark.parametrize("bad", ["none", "hash", "profile", "format", "cleanup"])
def test_transport_validates_actual_hashes_and_cleans_its_own_container(
    monkeypatch, bad
):
    import base64, json
    from hashlib import sha256
    from types import SimpleNamespace
    from branding.artifacts import build_docx, Section
    from agents.contracts import Draft, Section as DraftSection
    from branding.profile import PROFILE_SHA256
    import core.pipeline.isolated_renderer as module

    draft = Draft(
        title="Учебный материал",
        sections=(DraftSection(title="Раздел", paragraphs=("Текст.",)),),
    )
    data = build_docx(draft.title, [Section("Раздел", ("Текст.",))], draft=False)
    pdf = b"%PDF fixture only"
    calls = []

    class Process:
        pid = 12345
        returncode = 0

        def __init__(self, command, **kwargs):
            calls.append(command)
            self.output = kwargs["stdout"]

        def communicate(self, payload, timeout):
            packet = json.loads(payload)
            assert base64.b64decode(packet["data"]) == data
            assert "organization_id" not in packet
            report = {
                "artifact_hash": sha256(data).hexdigest(),
                "pdf_hash": sha256(pdf).hexdigest(),
                "draft_hash": draft.digest,
                "brand_hash": PROFILE_SHA256,
                "inspector": "office-render-check",
                "version": "1",
                "passed": True,
                "rendered": True,
                "findings": [],
            }
            if bad == "hash":
                report["pdf_hash"] = "0" * 64
            if bad == "profile":
                report["brand_hash"] = "0" * 64
            packet = {"pdf": base64.b64encode(pdf).decode(), "report": report}
            if bad == "format":
                packet["extra"] = "must reject"
            self.output.write(json.dumps(packet).encode())

    monkeypatch.setattr(module.subprocess, "Popen", Process)

    def cleanup(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=1 if bad == "cleanup" else 0)

    monkeypatch.setattr(module.subprocess, "run", cleanup)
    renderer = ContainerRenderer(IMAGE)
    if bad != "none":
        with pytest.raises(
            RendererUnavailable,
            match=(
                "container_cleanup_unconfirmed"
                if bad == "cleanup"
                else "invalid_container_evidence"
            ),
        ):
            renderer.render(data, "docx", draft)
    else:
        output, report = renderer.render(data, "docx", draft)
        assert (
            output == pdf
            and report["image_digest"] == IMAGE
            and report["inspector"] == renderer.id
        )
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[-1] == [
        "docker",
        "--host=unix:///var/run/docker.sock",
        "rm",
        "--force",
        name,
    ]


def test_timeout_kills_client_and_removes_daemon_side_container(monkeypatch):
    from types import SimpleNamespace
    from agents.contracts import Draft, Section as DraftSection
    from branding.artifacts import build_docx, Section
    import core.pipeline.isolated_renderer as module

    draft = Draft(
        title="Материал",
        sections=(DraftSection(title="Раздел", paragraphs=("Текст.",)),),
    )
    data = build_docx(draft.title, [Section("Раздел", ("Текст.",))], draft=False)
    calls = []

    class Process:
        pid = 12345

        def __init__(self, *args, **kwargs):
            self.first = True

        def communicate(self, payload=None, timeout=None):
            if self.first:
                self.first = False
                raise module.subprocess.TimeoutExpired("docker", 60)

    monkeypatch.setattr(module.subprocess, "Popen", Process)
    monkeypatch.setattr(
        module.os, "killpg", lambda pid, signal: calls.append(("kill", pid))
    )

    def cleanup(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", cleanup)
    with pytest.raises(RendererUnavailable, match="container_renderer_timeout"):
        ContainerRenderer(IMAGE).render(data, "docx", draft)
    assert calls[0] == ("kill", 12345)
    assert calls[1][-3:-1] == ["rm", "--force"]


def test_image_change_invalidates_renderer_version():
    first = ContainerRenderer(IMAGE)
    second = ContainerRenderer("ideco-renderer@sha256:" + "b" * 64)
    assert first.version != second.version
    assert IMAGE.rsplit("sha256:", 1)[1] in first.version
