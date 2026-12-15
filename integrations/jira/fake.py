"""In-memory remote-system double. Deliberately cannot authorize real release."""

from hashlib import sha256
from integrations.jira.contracts import IssueSnapshot


class FakeJira:
    synthetic = True

    def __init__(self):
        self.issues, self.files, self.submissions = {}, {}, {}

    def submit(self, request, policy, data, pdf):
        key = str(request.correlation_id)
        pdf_hash = sha256(pdf).hexdigest() if pdf is not None else None
        fingerprint = (
            request.model_dump_json(), policy.digest, sha256(data).hexdigest(), pdf_hash,
        )
        if key in self.submissions:
            issue, old = self.submissions[key]
            if old != fingerprint:
                raise ValueError("Conflicting idempotent submission")
            return issue
        if (
            request.artifact_hash != sha256(data).hexdigest()
            or request.pdf_hash != pdf_hash
        ):
            raise ValueError("Submitted bytes do not match review request")
        issue = f"{policy.project_key}-{len(self.issues)+1}"
        self.issues[issue] = IssueSnapshot(
            issue_id=issue, project_key=policy.project_key,
            label=policy.label, request=request, status_id="open",
        )
        self.files[issue] = {"submitted": data}
        if pdf is not None:
            self.files[issue]["submitted-pdf"] = pdf
        self.submissions[key] = (issue, fingerprint)
        return issue

    def snapshot(self, issue_id):
        return self.issues[issue_id]

    def attachment(self, issue_id, attachment_id):
        return self.files[issue_id][attachment_id]

    def result_attachments(self, issue_id):
        self.files[issue_id]["result-final"] = self.files[issue_id]["submitted"]
        pdf_id = None
        if "submitted-pdf" in self.files[issue_id]:
            pdf_id = "result-final-pdf"
            self.files[issue_id][pdf_id] = self.files[issue_id]["submitted-pdf"]
        return "result-final", pdf_id

    def append(self, issue_id, event):
        old = self.issues[issue_id]
        self.issues[issue_id] = old.model_copy(update={"events": old.events + (event,)})

    def set_status(self, issue_id, status_id):
        self.issues[issue_id] = self.issues[issue_id].model_copy(update={"status_id": status_id})
