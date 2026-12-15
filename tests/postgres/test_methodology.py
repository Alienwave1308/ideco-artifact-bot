from uuid import UUID
import psycopg, pytest
from core.methodology import Methodology, Proposal
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from db.repositories import PostgresPrincipalDirectory
from web.service import Workspace

pytestmark = pytest.mark.postgres


@pytest.fixture
def owner(system):
    with psycopg.connect(system[0], autocommit=True) as db:
        db.execute("INSERT INTO ideco.users(id) VALUES(%s)", (UUID(int=40),))
        db.execute(
            "INSERT INTO ideco.memberships(user_id,organization_id,roles) VALUES(%s,%s,ARRAY['user','methodology_owner'])",
            (UUID(int=40), UUID(int=1)),
        )
    return PostgresPrincipalDirectory(system[2], UUID(int=1)).get_principal(
        UUID(int=40)
    )


def test_proposals_require_separate_owner_approval_and_explicit_versioned_selection(
    system, owner
):
    method = Methodology(Workspace(system[1], system[2]))
    first = method.propose(
        system[3][10],
        Proposal(
            stage="fact", version="v1", instructions="Evaluate exact factual evidence."
        ),
    )
    ident = UUID(first["id"])
    with pytest.raises(AccessDenied):
        method.approve(system[3][12], ident, first["content_hash"], "admin", "eval")
    with pytest.raises(AccessDenied):
        method.activate(owner, ident, None, "unapproved")
    method.approve(
        owner, ident, first["content_hash"], "owner-reference", "evaluation-reference"
    )
    assert (
        method.activate(owner, ident, None, "pilot-selection")["runtime_changed"]
        is False
    )
    second = method.propose(
        system[3][10],
        Proposal(
            stage="fact",
            version="v2",
            instructions="Updated exact evidence rules.",
            parent_id=ident,
        ),
    )
    next_id = UUID(second["id"])
    method.approve(owner, next_id, second["content_hash"], "approval2", "eval2")
    with pytest.raises(JobConflict):
        method.activate(owner, next_id, None, "stale")
    method.activate(owner, next_id, ident, "select v2")
    method.activate(owner, ident, next_id, "rollback v1")
    assert next(row for row in method.list(owner) if row["id"] == str(ident))["active"]
    with pytest.raises(AccessDenied):
        method.propose(
            system[3][20],
            Proposal(stage="fact", version="x", instructions="Partner change"),
        )
    with system[1].connect() as db:
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(
                "UPDATE ideco.methodology_versions SET instructions=%s WHERE id=%s",
                ("tamper", ident),
            )


def test_owner_cannot_self_approve(system, owner):
    method = Methodology(Workspace(system[1], system[2]))
    proposal = method.propose(
        owner,
        Proposal(stage="review", version="one", instructions="Review all blocks."),
    )
    with pytest.raises(AccessDenied):
        method.approve(
            owner, UUID(proposal["id"]), proposal["content_hash"], "self", "self"
        )
