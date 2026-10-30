import math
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
        from .adapters import SiteAdapter
        return SiteAdapter(site, transport)

    def run(self, site_ids=None, *, execute=False) -> list[RunResult]:
        with ProcessLock(self.store.data_dir / "execution.lock"):
            identifiers = list(dict.fromkeys(site_ids)) if site_ids is not None else [
                site.id for site in self.store.list_sites()
            ]
            for identifier in identifiers:
                self.store.get_site(identifier)
            return [self.run_site(identifier, execute=execute) for identifier in identifiers]

    @staticmethod
    def _validate_observation(observation, day):
        if not isinstance(observation, Observation):
            return Observation("uncertain", MESSAGES["uncertain"], day=day)
        if observation.day is not None and observation.day != day:
            return Observation("uncertain", "The receipt date differs from the configured site day.", day=day)
        if observation.state in CONFIRMED and observation.day is None:
            return Observation("uncertain", "The response has no confirmed check-in date.", day=day)
        reward = observation.reward
        if reward is not None and (isinstance(reward, bool) or not isinstance(reward, (int, float))
                                   or not math.isfinite(reward) or reward < 0):
            return Observation("uncertain", "The reward field is not valid.", day=day)
        return replace(observation, day=day)

    @staticmethod
    def _result(site, observation):
        return RunResult(site.id, observation.state, observation.message, observation.day,
                         observation.reward, observation.reward_unit)

    def _save(self, site, day, observation, now, *, pending=False, preflight=False):
        if not site.expected_uid:
            return self._result(site, observation)
        persisted = observation
        if pending and observation.state not in CONFIRMED | {"uncertain"}:
            persisted = Observation("uncertain", MESSAGES["uncertain"] + " " + observation.message, day=day)
        if preflight and persisted.state in {"failed", "rate_limited"}:
            self.store.record_preflight_failure(site.id, site.expected_uid, day, persisted, now)
        else:
            self.store.record_result(site.id, site.expected_uid, day, persisted, now)
        return self._result(site, observation)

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
        if not pending and not self.store.can_attempt(site.id, site.expected_uid, day, now):
            return RunResult(site.id, "skipped", "Daily attempt limit or persisted cooldown is active.", day)
        admitted = False
        try:
            with self.transport_factory.open(site) as transport:
                adapter = self._adapter(site, transport)
                identity = adapter.identity()
                if not isinstance(identity, Identity) or identity.uid != site.expected_uid:
                    raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"])
                observed = self._validate_observation(adapter.status(day), day)
                if observed.state in CONFIRMED:
                    return self._save(site, day, observed, now)
                if pending:
                    if observed.state not in {"due", "ready", "uncertain"}:
                        return self._save(site, day, observed, now, pending=True)
                    return self._save(site, day, Observation("uncertain", MESSAGES["uncertain"], day), now)
                if observed.state == "uncertain":
                    # An unreadable GET is not an ambiguous economic mutation.
                    observed = Observation("failed", MESSAGES["failed"], day)
                if observed.state != "due":
                    return self._save(site, day, observed, now, preflight=execute)
                if not execute:
                    return self._save(site, day, Observation("ready", "Not checked in; this was a read-only run.", day), now)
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
                if outcome.state not in CONFIRMED | {"needs_verification", "needs_login", "rate_limited", "unsupported"}:
                    outcome = Observation("uncertain", MESSAGES["uncertain"], day)
                if outcome.state == "uncertain":
                    try:
                        confirmation = self._validate_observation(adapter.status(day), day)
                        if confirmation.state in CONFIRMED:
                            outcome = confirmation
                    except Exception:
                        pass
                return self._save(site, day, outcome, before_send.timestamp())
        except CheckinError as error:
            state = error.state if error.state in MESSAGES else "failed"
            if admitted:
                # Exceptions do not prove that the server rejected a dispatched request.
                state = "uncertain"
            elif not pending and state == "uncertain":
                state = "failed"
            observation = Observation(state, MESSAGES[state], day, retry_after=error.retry_after)
            return self._save(site, day, observation, now, pending=pending or admitted, preflight=execute and not admitted)
        except Exception:
            state = "uncertain" if admitted else "failed"
            return self._save(site, day, Observation(state, MESSAGES[state], day), now,
                              pending=pending or admitted, preflight=execute and not admitted)

    def login(self, site_id, *, timeout=300) -> Identity:
        with ProcessLock(self.store.data_dir / "execution.lock"):
            site = self.store.get_site(site_id)
            identity = self.transport_factory.login(site, timeout=timeout)
            if not isinstance(identity, Identity) or (site.expected_uid and identity.uid != site.expected_uid):
                raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"])
            try:
                self.store.bind_identity(site_id, identity.uid)
            except ValueError:
                raise CheckinError("identity_mismatch", MESSAGES["identity_mismatch"]) from None
            return identity
