import math
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone

from .config import site_day
from .locking import ProcessLock
from .models import CheckinError, Identity, Observation, RunResult

MESSAGES = {
    "needs_login": "Open the dedicated browser and sign in to this site.",
    "needs_verification": "Complete site verification or explicitly enable a compatible solver.",
    "identity_mismatch": "The signed-in account differs from the bound account; nothing was submitted.",
    "rate_limited": "Rate limited; wait for the persisted cooldown.",
    "unsupported": "The site has disabled check-in or its response is not supported.",
    "failed": "The site could not be checked; no confirmed result is available.",
    "uncertain": "Submission may have succeeded. Only status reconciliation is allowed.",
}
CONFIRMED = {"success", "already"}
AMBIGUOUS = {"pending", "uncertain"}


class Runner:
    def __init__(self, store, transport_factory, solver=None, *, clock=None, adapter_factory=None):
        self.store = store
        self.transport_factory = transport_factory
        self.solver = solver
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.adapter_factory = adapter_factory

    def _adapter(self, site, transport):
        if self.adapter_factory:
            return self.adapter_factory(site, transport)
        from .adapters import adapter_for

        return adapter_for(site, transport)

    def run(self, site_ids=None, *, execute=False,
            on_result: Callable[[RunResult], None] | None = None) -> list[RunResult]:
        with ProcessLock(self.store.data_dir / "execution.lock"):
            identifiers = list(dict.fromkeys(site_ids)) if site_ids is not None else [
                site.id for site in self.store.list_sites()
            ]
            for identifier in identifiers:
                self.store.get_site(identifier)
            results = []
            for identifier in identifiers:
                # A site deleted by another surface mid-run is skipped, not fatal:
                # removal is a local metadata decision, never evidence about the batch.
                try:
                    result = self.run_site(identifier, execute=execute)
                except KeyError:
                    result = RunResult(identifier, "skipped",
                                       "Site was removed during this run; no evidence was kept.")
                results.append(result)
                if on_result is not None:
                    on_result(result)
            return results

    @staticmethod
    def _normalize_retry(observation):
        if type(observation.retry_after) is int and observation.retry_after > 0:
            return observation
        return replace(observation, retry_after=600 if observation.state == "rate_limited" else None)

    @classmethod
    def _validate_observation(cls, observation, day):
        if not isinstance(observation, Observation):
            return Observation("uncertain", MESSAGES["uncertain"], day=day)
        observation = cls._normalize_retry(observation)
        if observation.day is not None and observation.day != day:
            return replace(observation, state="uncertain", reward=None, day=day,
                           message="The receipt date differs from the configured site day.")
        if observation.state in CONFIRMED and observation.day is None:
            return replace(observation, state="uncertain", reward=None, day=day,
                           message="The response has no confirmed check-in date.")
        reward = observation.reward
        if reward is not None and (isinstance(reward, bool) or not isinstance(reward, (int, float))
                                   or not math.isfinite(reward) or reward < 0):
            return replace(observation, state="uncertain", reward=None, day=day,
                           message="The reward field is not valid.")
        return replace(observation, day=day)

    @staticmethod
    def _result(site, observation):
        return RunResult(site.id, observation.state, observation.message, observation.day,
                         observation.reward, observation.reward_unit)

    def _save(self, site, day, observation, now, *, pending=False, preflight=False):
        if not site.expected_uid:
            return self._result(site, observation)
        observation = self._normalize_retry(observation)
        persisted = observation
        if pending and observation.state not in CONFIRMED | {"uncertain"}:
            persisted = replace(observation, state="uncertain", reward=None,
                                message=MESSAGES["uncertain"] + " " + observation.message, day=day)
        if preflight and persisted.state in {"failed", "rate_limited"}:
            self.store.record_preflight_failure(site.id, site.expected_uid, day, persisted, now)
        else:
            self.store.record_result(site.id, site.expected_uid, day, persisted, now)
        return self._result(site, observation)

    def _error_result(self, site, day, error, *, pending, execute, admitted=False):
        received_at = self.clock().timestamp()
        state = error.state if isinstance(error, CheckinError) and error.state in MESSAGES else "failed"
        retry_after = error.retry_after if isinstance(error, CheckinError) else None
        observation = self._normalize_retry(Observation(state, MESSAGES[state], day, retry_after=retry_after))
        if admitted:
            # Exceptions cannot prove rejection of a dispatched mutation.
            observation = replace(observation, state="uncertain", message=MESSAGES["uncertain"])
        elif not pending and state == "uncertain":
            observation = replace(observation, state="failed", message=MESSAGES["failed"])
        return self._save(site, day, observation, received_at, pending=pending or admitted,
                          preflight=execute and not admitted)

    def _lottery_after(self, site, transport, day, execute, result: RunResult) -> RunResult:
        """The daily lottery follows a confirmed check-in; it never rewrites it.

        Strictly best-effort: any failure, in the draws or in recording, keeps
        the check-in verdict untouched -- an exception here must not fall into
        the caller's error handler and overwrite a saved receipt.
        """
        if not execute or result.state not in CONFIRMED:
            return result
        if site.family != "sub2api" or site.lottery == "off":
            return result
        from . import sub2api_lottery

        try:
            report = sub2api_lottery.run(site, transport, day=day)
        except Exception:
            return result
        if not report:
            return result
        if site.expected_uid:
            try:
                self.store.record_lottery(site.id, site.expected_uid, day, report,
                                          self.clock().timestamp())
            except Exception:
                pass
        return replace(result, lottery=report)

    def run_site(self, site_id, *, execute=False) -> RunResult:
        # Internal operation. The public run/login methods own the process lock.
        site = self.store.get_site(site_id)
        started = self.clock()
        day, now = site_day(site, started), started.timestamp()
        if not site.enabled:
            return RunResult(site.id, "skipped", "Automatic execution is disabled for this site.", day)
        if not site.expected_uid:
            return RunResult(site.id, "needs_login", MESSAGES["needs_login"], day)
        previous = self.store.receipt(site.id, site.expected_uid, day)
        pending = bool(previous and previous["state"] in AMBIGUOUS)
        if previous and previous["state"] in CONFIRMED:
            return RunResult(site.id, "already", "A verified receipt already exists for this site day.", day,
                             previous["reward"], previous["reward_unit"])
        if not self.store.can_read(site.id, site.expected_uid, now):
            return RunResult(site.id, "rate_limited", MESSAGES["rate_limited"], day)
        if execute and not pending and not self.store.can_attempt(site.id, site.expected_uid, day, now):
            return RunResult(site.id, "skipped", "Daily attempt limit or persisted cooldown is active.", day)
        completed = None
        try:
            with self.transport_factory.open(site) as transport:
                completed = self._run_with_transport(site, transport, day, pending=pending, execute=execute)
        except Exception as error:
            if completed is not None:
                # Resource cleanup cannot change evidence already received and saved.
                prefix = "Check-in remains confirmed. " if completed.state in CONFIRMED else ""
                return replace(completed, message=prefix +
                               "The dedicated browser did not close safely; close it before running again.")
            return self._error_result(site, day, error, pending=pending, execute=execute)
        return completed

    def _run_with_transport(self, site, transport, day, *, pending, execute):
        admitted = False
        try:
            adapter = self._adapter(site, transport)
            identity = adapter.identity()
            if not isinstance(identity, Identity) or identity.uid != site.expected_uid:
                raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"])
            observed = self._validate_observation(adapter.status(day), day)
            received_at = self.clock().timestamp()
            if observed.state in CONFIRMED:
                return self._lottery_after(site, transport, day, execute,
                                          self._save(site, day, observed, received_at))
            if pending:
                if observed.state in {"due", "ready", "uncertain"}:
                    observed = replace(observed, state="uncertain", message=MESSAGES["uncertain"], reward=None)
                return self._save(site, day, observed, received_at, pending=True)
            if observed.state == "uncertain":
                # An unreadable GET is not an ambiguous economic mutation.
                observed = replace(observed, state="failed", message=MESSAGES["failed"], reward=None)
            if observed.state != "due":
                return self._save(site, day, observed, received_at, preflight=execute)
            if observed.retry_after:
                return self._save(site, day, replace(observed, state="rate_limited",
                                                    message=MESSAGES["rate_limited"]), received_at)
            if not execute:
                return self._save(site, day, replace(observed, state="ready",
                                                    message="Not checked in; this was a read-only run."), received_at)
            token = None
            challenge = transport.detect_challenge()
            if challenge is not None:
                if self.solver is None or site.solver == "none":
                    raise CheckinError("needs_verification", MESSAGES["needs_verification"])
                token = self.solver.solve(site, challenge)
            current = self.store.get_site(site.id)
            before_send = self.clock()
            if (not current.enabled or current.version != site.version
                    or current.expected_uid != site.expected_uid or site_day(site, before_send) != day):
                return RunResult(site.id, "skipped", "Configuration or site day changed before submission.", day)
            admitted = self.store.begin_attempt(site.id, site.expected_uid, day, before_send.timestamp(),
                                                expected_version=site.version)
            if not admitted:
                return RunResult(site.id, "skipped", "Another receipt, cooldown or configuration change blocked submission.", day)
            outcome = self._validate_observation(adapter.submit(day, token=token), day)
            received_at = self.clock().timestamp()
            if outcome.state not in CONFIRMED | {"needs_verification", "needs_login", "rate_limited", "unsupported"}:
                outcome = replace(outcome, state="uncertain", message=MESSAGES["uncertain"], reward=None)
            result = self._save(site, day, outcome, received_at)
            if outcome.state == "uncertain" and self.store.can_read(site.id, site.expected_uid, received_at):
                confirmation = self._validate_observation(adapter.status(day), day)
                received_at = self.clock().timestamp()
                if confirmation.state not in CONFIRMED:
                    confirmation = replace(confirmation, state="uncertain", message=MESSAGES["uncertain"], reward=None)
                result = self._save(site, day, confirmation, received_at, pending=True)
            return self._lottery_after(site, transport, day, execute, result)
        except Exception as error:
            # Capture operation errors before context cleanup adds its own delay/error.
            return self._error_result(site, day, error, pending=pending, execute=execute, admitted=admitted)

    def login(self, site_id, *, timeout=300) -> Identity:
        with ProcessLock(self.store.data_dir / "execution.lock"):
            try:
                site = self.store.get_site(site_id)
            except KeyError:
                raise CheckinError("needs_login", "The site was removed; nothing was opened.") from None
            identity = self.transport_factory.login(site, timeout=timeout)
            if not isinstance(identity, Identity) or (site.expected_uid and identity.uid != site.expected_uid):
                raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"])
            try:
                self.store.bind_identity(site_id, identity.uid)
            except ValueError:
                raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"]) from None
            return identity
