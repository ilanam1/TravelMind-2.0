"""Opt-in semantic interpretation with the existing R1 answer and observer path."""

from ..english_answer.providers import Unavailable, Unsafe
from ..english_answer.service import SEMANTIC_ERRORS, render
from ..english_r1.service import AnswerService as R1AnswerService
from ..english_runtime import runtime
from ..provider import ProviderError
from ..service import retrieve
from . import interpretation


class AnswerService(R1AnswerService):
    def answer(self, question, *, required_current=(), window=None):
        if not runtime.admits_english(question):
            return self.finish(runtime.Result("english_required"))
        try:
            plan = interpretation.understand(self.responses.stage("interpretation"), question,
                self.registry, self.catalog, required_current=required_current)
            if plan.query.clarification_reason or plan.query.temporal_intent == "uncertain":
                local = dict(schema="travelmind.local-retrieval/1", context=plan.context, evidence=[])
            else:
                self.engine.scope(plan.context)
                local = retrieve(self.engine, plan, self.vectors)
            result = runtime.assess(plan, local, self.catalog, self.responses.stage("assessment"))
        except ProviderError as error:
            if isinstance(error, Unsafe) or not (isinstance(error, (interpretation.base.Rejection, Unavailable))
                                                 or str(error) in SEMANTIC_ERRORS):
                raise
            return render("abstention", limit="I couldn't establish a reliable interpretation or answer.",
                          usage=self.responses.budget.receipts)
        return self.finish(result, window=window)
