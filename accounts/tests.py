from django.test import TestCase

from .models import User
from .serializers import UserWriteSerializer


class BrokerRoleChangeTests(TestCase):
    def setUp(self):
        self.broker = User.objects.create_user(email="broker@example.com", role=User.Role.BROKER)
        self.client_user = User.objects.create_user(email="client@example.com", broker=self.broker)

    def update_broker(self, **data):
        serializer = UserWriteSerializer(self.broker, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        self.client_user.refresh_from_db()

    def test_clients_are_unassigned_when_a_broker_changes_role(self):
        self.update_broker(role=User.Role.PROCESSOR)
        self.assertIsNone(self.client_user.broker)

    def test_clients_stay_assigned_when_the_role_does_not_change(self):
        self.update_broker(first_name="Sam", role=User.Role.BROKER)
        self.assertEqual(self.client_user.broker, self.broker)
