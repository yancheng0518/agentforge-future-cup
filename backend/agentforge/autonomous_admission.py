"""Process-local admission for the three dynamic POST entry points."""
from dataclasses import dataclass
from uuid import uuid4


class AdmissionUnavailable(Exception):
    def __init__(self, reason, active):
        super().__init__(reason)
        self.reason = reason
        self.active = active


@dataclass(frozen=True)
class RunLease:
    lease_id: str
    run_id: str
    generation: str
    entry: str
    active_at_acquire: int

    def receipt(self):
        return {
            "lease_id": self.lease_id, "run_id": self.run_id,
            "generation": self.generation, "entry": self.entry,
            "active": self.active_at_acquire,
        }


class AutonomousAdmission:
    capacity = 2

    def __init__(self):
        self.generation = uuid4().hex
        self._leases = {}
        self._closed = False

    @property
    def active(self):
        return len(self._leases)

    def acquire(self, entry):
        # All mutations run synchronously on the owning ASGI event loop.
        # No request I/O or project lock is acquired inside this section.
        if self._closed:
            raise AdmissionUnavailable("admission_closed", self.active)
        if self.active >= self.capacity:
            raise AdmissionUnavailable("capacity_full", self.active)
        lease = RunLease(uuid4().hex, uuid4().hex, self.generation, entry, self.active + 1)
        self._leases[lease.run_id] = lease
        return lease

    def get(self, run_id):
        return self._leases.get(run_id)

    def release(self, lease):
        if self.get(lease.run_id) != lease:
            return False
        del self._leases[lease.run_id]
        return True

    def close(self):
        self._closed = True
