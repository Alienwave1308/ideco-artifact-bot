from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID


@dataclass(frozen=True)
class DemoIdentity:
    key: str
    label: str
    user_id: UUID
    organization_id: UUID


@dataclass(frozen=True)
class WebConfig:
    allow_demo: bool = False
    origin: str = "http://127.0.0.1:8765"
    identities: tuple[DemoIdentity, ...] = ()
    pipeline_enabled: bool = False
    worker_enabled: bool = False
    rate_id: UUID | None = None
    channel_bots: tuple[tuple[str, int], ...] = ()
    review_polling_enabled: bool = False
    review_poll_interval_seconds: int = 60

    def validate(self):
        if type(self.review_polling_enabled) is not bool or type(self.review_poll_interval_seconds) is not int or not 1 <= self.review_poll_interval_seconds <= 3600:
            raise ValueError("Explicit bounded review polling configuration required")
        if len(dict(self.channel_bots)) != len(self.channel_bots) or any(
            channel not in {"telegram", "max"} or type(ident) is not int or ident <= 0
            for channel, ident in self.channel_bots
        ):
            raise ValueError("Explicit non-secret channel bot registry required")
        url = urlsplit(self.origin)
        if (
            not self.allow_demo
            or url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost"}
            or url.username
            or url.password
            or url.path
            or url.query
            or url.fragment
            or not self.identities
            or len({i.key for i in self.identities}) != len(self.identities)
            or (
                self.worker_enabled
                and not self.pipeline_enabled
                and self.rate_id is None
            )
        ):
            raise ValueError(
                "Explicit loopback demo configuration required; production authentication is unavailable"
            )
