import unittest
from datetime import datetime

from app.models import CloudInstance, Reservation, ReservationStatus
from app.routers.admin import instance_state


def server(*, available=False, status="pending"):
    return CloudInstance(
        id="cloud", instance_id="tf2-1-test", location="vultr-cdg",
        auth_token="token", status=status, is_available=available,
    )


def reservation(status, *, started=False):
    return Reservation(
        id=1, reservation_number=1, location="vultr-cdg", status=status,
        started_at=datetime(2026, 12, 3, 18, 0) if started else None,
    )


class InstanceStateTests(unittest.TestCase):
    def test_warm_pool_server(self):
        # A server that finished booting after its reservation was cancelled
        # still carries the provider's "pending" from creation.
        self.assertEqual("warm", instance_state(server(available=True), None))

    def test_server_booting_for_a_live_reservation(self):
        for status in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING):
            self.assertEqual("booting", instance_state(server(), reservation(status)))

    def test_server_running_a_reservation(self):
        self.assertEqual(
            "running",
            instance_state(server(status="active"), reservation(ReservationStatus.ACTIVE, started=True)),
        )

    def test_server_still_booting_after_its_reservation_was_cancelled(self):
        # Gcore servers start with the provider's "ACTIVE" while still booting.
        for status in ("pending", "ACTIVE"):
            self.assertEqual(
                "booting_cancelled",
                instance_state(server(status=status), reservation(ReservationStatus.ENDED)),
            )

    def test_server_held_by_a_finished_reservation(self):
        self.assertEqual(
            "ended",
            instance_state(server(status="active"), reservation(ReservationStatus.ENDED, started=True)),
        )
        self.assertEqual(
            "ended", instance_state(server(), reservation(ReservationStatus.FAILED)),
        )

    def test_server_without_a_reservation_outside_the_pool(self):
        self.assertEqual("unassigned", instance_state(server(), None))


if __name__ == "__main__":
    unittest.main()
