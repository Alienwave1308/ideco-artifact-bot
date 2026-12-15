from hashlib import sha256
import secrets
from core.coordination import transaction, require_actor, current_principal, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict


class Links:
    def __init__(self, space, bots):
        if any(
            c not in {"telegram", "max"} or type(b) is not int or b <= 0
            for c, b in bots.items()
        ):
            raise ValueError("Explicit bot registry required")
        self.space, self.bots = space, dict(bots)

    def check_bot(self, channel, bot_id):
        if self.bots.get(channel) != bot_id:
            raise AccessDenied("unknown_bot")

    def challenge(self, actor, channel, external_user_id):
        bot_id = self.bots.get(channel)
        if (
            bot_id is None
            or type(external_user_id) is not int
            or not 1 <= external_user_id <= 9223372036854775807
        ):
            raise ValueError("Configured bot and expected external ID required")
        token = secrets.token_urlsafe(32)
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"link:{actor.user_id}:{actor.organization_id}",),
            )
            count = conn.execute(
                "SELECT count(*) AS n FROM ideco.channel_challenges WHERE user_id=%s AND organization_id=%s AND expires_at>clock_timestamp() AND NOT consumed",
                (actor.user_id, actor.organization_id),
            ).fetchone()["n"]
            if count >= 5:
                raise JobConflict("Challenge limit reached")
            conn.execute(
                "INSERT INTO ideco.channel_challenges(token_hash,user_id,organization_id,authz_version,channel,bot_id,external_user_id,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '5 minutes')",
                (
                    sha256(token.encode()).hexdigest(),
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                    channel,
                    bot_id,
                    external_user_id,
                ),
            )
        return {
            "token": token,
            "channel": channel,
            "bot_id": bot_id,
            "external_user_id": external_user_id,
            "expires_in": 300,
        }

    def consume(self, channel, bot_id, external_user_id, token):
        self.check_bot(channel, bot_id)
        if not isinstance(token, str) or not 40 <= len(token) <= 64:
            raise AccessDenied()
        with transaction(self.space.core) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.channel_challenges WHERE token_hash=%s AND NOT consumed AND expires_at>clock_timestamp() FOR UPDATE",
                (sha256(token.encode()).hexdigest(),),
            ).fetchone()
            if row is None or (
                row["channel"],
                row["bot_id"],
                row["external_user_id"],
            ) != (channel, bot_id, external_user_id):
                raise AccessDenied()
            actor = current_principal(conn, row["user_id"], row["organization_id"])
            if actor is None or actor.authz_version != row["authz_version"]:
                raise AccessDenied()
            require_actor(conn, actor)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"external:{channel}:{bot_id}:{external_user_id}",),
            )
            old = conn.execute(
                "SELECT * FROM ideco.channel_links WHERE channel=%s AND bot_id=%s AND external_user_id=%s FOR UPDATE",
                (channel, bot_id, external_user_id),
            ).fetchone()
            if (
                old
                and old["active"]
                and (old["user_id"], old["organization_id"])
                != (actor.user_id, actor.organization_id)
            ):
                raise AccessDenied("link_owned")
            conn.execute(
                "INSERT INTO ideco.channel_links(channel,bot_id,external_user_id,user_id,organization_id,authz_version) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(channel,bot_id,external_user_id) DO UPDATE SET user_id=EXCLUDED.user_id,organization_id=EXCLUDED.organization_id,authz_version=EXCLUDED.authz_version,active=true",
                (
                    channel,
                    bot_id,
                    external_user_id,
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                ),
            )
            conn.execute(
                "UPDATE ideco.channel_challenges SET consumed=true WHERE token_hash=%s",
                (row["token_hash"],),
            )
            event(
                conn,
                actor.user_id,
                "channel_linked",
                f'channel-link:{row["token_hash"]}',
                {
                    "channel": channel,
                    "bot_id": bot_id,
                    "external_user_id": external_user_id,
                },
            )
            return actor

    def resolve(self, channel, bot_id, external_user_id):
        self.check_bot(channel, bot_id)
        with transaction(self.space.core) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.channel_links WHERE channel=%s AND bot_id=%s AND external_user_id=%s AND active",
                (channel, bot_id, external_user_id),
            ).fetchone()
            if row is None:
                raise AccessDenied("unlinked")
            actor = current_principal(conn, row["user_id"], row["organization_id"])
            if actor is None or actor.authz_version != row["authz_version"]:
                raise AccessDenied()
            require_actor(conn, actor)
            return actor

    def unlink(self, actor, channel):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            conn.execute(
                "UPDATE ideco.channel_links SET active=false WHERE channel=%s AND user_id=%s AND organization_id=%s",
                (channel, actor.user_id, actor.organization_id),
            )
            event(
                conn,
                actor.user_id,
                "channel_unlinked",
                f"unlink:{secrets.token_hex(16)}",
                {"channel": channel},
            )
