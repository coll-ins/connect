"""An open fleet socket stops pushing once the conductor's access is gone."""
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TransactionTestCase, override_settings

from companies.models import Company
from drivers.models import Driver

User = get_user_model()
LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


@override_settings(CHANNEL_LAYERS=LAYERS)
class DriverSocketRecheck(TransactionTestCase):
    async def test_reassigned_driver_record_stops_the_stream(self):
        from connect.ws_origin import build_websocket_application

        def setup():
            co = Company.objects.create(name='S Co', areas_served='N')
            drv = Driver.objects.create(name='D', phone_number='+254700000071', bus_number='K1', company=co)
            user = User.objects.create_user(username='sd', password='pw-123456', phone_number='+254700000071', role='driver', company=co)
            c = Client()
            c.force_login(user)
            return drv, c.cookies['sessionid'].value

        drv, sid = await database_sync_to_async(setup)()
        headers = [(b'origin', b'http://localhost:5173'), (b'cookie', f'sessionid={sid}'.encode())]
        comm = WebsocketCommunicator(build_websocket_application(), f'/ws/fleet/driver/{drv.id}/', headers=headers)
        self.assertTrue((await comm.connect())[0])
        # The record now belongs to another number: the old login is no longer this conductor.
        await database_sync_to_async(Driver.objects.filter(pk=drv.pk).update)(phone_number='+254700000072')
        await get_channel_layer().group_send(f'fleet-driver-{drv.id}', {'type': 'fleet.update', 'payload': {'type': 'queue'}})
        self.assertEqual((await comm.receive_output(timeout=1))['type'], 'websocket.close')
        await comm.disconnect()
