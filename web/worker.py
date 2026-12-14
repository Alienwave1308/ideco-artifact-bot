"""Synthetic text execution only. No model SDK or outbound network adapter."""

import asyncio
from uuid import uuid4, uuid5, NAMESPACE_URL
from core.billing.contracts import TokenLimits, TokenUsage
from core.billing.gateway import Gateway, ProviderReply
from core.billing.ledger import Billing, BudgetExceeded, BillingConflict
from core.errors import AccessDenied
from core.jobs.runtime import LeaseLost


class SyntheticProvider:
    async def generate(self, *, model, prompt, limits, idempotency_key):
        if model != "demo-text-v1":
            raise ValueError("Only the synthetic demonstrator model is supported")
        text = (
            "Тестовый результат\n\n"
            + prompt
            + "\n\nЭто демонстрация рабочего процесса. Агенты генерации, фактчекинга и ревью ещё не подключены. Материал не проверен и не предназначен для публикации."
        )
        return ProviderReply(
            text=text,
            request_id="demo-" + idempotency_key,
            usage=TokenUsage(
                input_tokens=min(len(prompt), limits.input_tokens),
                output_tokens=min(len(text), limits.output_tokens),
            ),
        )


class DemoWorker:
    def __init__(self, space, rate_id):
        self.space, self.rate_id, self.worker_id = space, rate_id, uuid4()
        self.billing = Billing(space.core)
        rate = self.billing.rate(rate_id)
        if rate.provider != "synthetic" or rate.model != "demo-text-v1":
            raise ValueError("Synthetic tariff required")
        self.gateway = Gateway(
            self.billing, {"synthetic": SyntheticProvider()}, data_policy=self.policy
        )

    def policy(self, lease, rate, prompt):
        self.space.authorize_sources(lease.principal, lease.request.source_ids)
        if rate.provider != "synthetic":
            raise AccessDenied()

    def run_once(self):
        lease = self.space.queue.lease(self.worker_id)
        if lease is None:
            return False
        try:
            docs = self.space.authorize_sources(
                lease.principal, lease.request.source_ids
            )
            snapshot = [
                {
                    "id": str(d.resource.id),
                    "version": d.resource.version,
                    "hash": d.content_sha256,
                }
                for d in docs
            ]
            prompt = (
                lease.request.brief
                + "\n\nВыбранные источники: "
                + (", ".join(d.title for d in docs) or "не выбраны")
            )
            attempt = uuid5(
                NAMESPACE_URL, f"ideco-local-demo:{lease.job_id}:{lease.step_id}"
            )
            text = asyncio.run(
                self.gateway.generate(
                    lease,
                    attempt,
                    self.rate_id,
                    prompt,
                    TokenLimits(input_tokens=40000, output_tokens=45000),
                )
            )
            self.space.save_result(lease, text, snapshot)
            self.space.queue.complete(
                lease, uuid5(NAMESPACE_URL, f"demo-result:{lease.job_id}")
            )
        except LeaseLost:
            pass
        except (BudgetExceeded, BillingConflict):
            self._fail(lease, "budget_unavailable")
        except AccessDenied:
            self._fail(lease, "source_not_available")
        except Exception:
            self._fail(lease, "execution_unavailable")
        return True

    def _fail(self, lease, code):
        try:
            self.space.queue.fail(lease, code)
        except LeaseLost:
            pass
