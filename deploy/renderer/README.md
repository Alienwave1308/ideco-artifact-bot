# Isolated renderer preparation

This opt-in path is prepared and unit-tested at its protocol/command boundaries. Docker is unavailable on the development Mac: the image has **not been built or executed**, and Linux/container/CI results are not claimed. The default local preview continues to use the native renderer with synthetic data only.

A trusted operator builds `deploy/renderer/Dockerfile` using an approved official Python 3.13 Debian base **by digest**, records resolved OS package versions/SBOM, scans the image and approves its resulting digest. The Python lock contains the transitive renderer dependencies from the tested development environment; OS package resolution at build time still requires recording/approval. `.dockerignore` allowlists runtime code/assets only; private notes, original brand package, .env, Git metadata and developer environments are excluded.

```sh
# Supply the approved real python@sha256:... reference through operator config.
docker build --build-arg BASE_IMAGE="$IDECO_RENDERER_BASE_IMAGE" \
  -f deploy/renderer/Dockerfile -t ideco-renderer:staging .
```

Use the approved renderer image digest in `ContainerRenderer(image)` and pass it as `PipelineConfig.renderer`. No web/model setting selects images. The adapter sends only generated Office bytes and bounded structured text over stdin; no key, DB credential, host mount, template path or Docker socket is supplied to the container. Docker's daemon/socket remains a privileged operator boundary on the host. The adapter explicitly addresses the local Linux Unix socket /var/run/docker.sock, so a remote default Docker context is not silently selected.

Enforced run flags: no network; read-only root; non-root UID/GID; all capabilities dropped; no privilege escalation; 512 MiB memory, one CPU, 128 processes; bounded /tmp; no automatic image pulls. Native conversion has its own 45-second bound; the transport has a 60-second timeout, 30 MB output cap and explicitly removes its generated container name after execution. Killing the Docker client alone would leave daemon-side work running. Cleanup failure blocks delivery and requires operator investigation.

The one-shot protocol rejects malformed/oversized input and reports only a generic failure on stderr. The client verifies actual artifact/PDF/draft/brand hashes and inspector version. The final gate retains identity/version checks. Private letter templates are not packaged: this transport blocks letters instead of mounting arbitrary host paths. Packaging an approved template needs a separate reviewed private-image change. Missing official PPTX master still blocks presentations.

Before selecting this renderer for real work, run native/container parity tests, Cyrillic and long-content renders, timeout/OOM/output-limit/daemon-failure tests, external-relationship refusal, process cleanup verification and a network/host-filesystem isolation check in staging. Rebuild and re-evaluate after changing image/native-renderer/fonts. Pinning the image does not by itself establish safety or aesthetic quality.
