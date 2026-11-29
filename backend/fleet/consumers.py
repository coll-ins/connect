from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from users.identity import is_driver_account_for
from users.permissions import COMPANY_ROLES
from users.route_scope import can_handle_route
from users.ws_auth import RecheckedPush


class _FleetConsumer(RecheckedPush, AsyncJsonWebsocketConsumer):
    """Pushes a nudge when a queue changes; the page then reloads it over HTTP."""

    prefix = ''

    async def connect(self):
        self.group = None
        self.object_id = int(self.scope['url_route']['kwargs']['pk'])
        user = self.scope.get('user')
        if not user or not user.is_authenticated:
            await self.close(code=4401)
            return
        if not await self._allowed(user):
            await self.close(code=4403)
            return
        self.group = f'{self.prefix}-{self.object_id}'
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        if self.group:
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def fleet_update(self, event):
        await self.push(event['payload'])


class StageBoardConsumer(_FleetConsumer):
    prefix = 'fleet-stage'

    @database_sync_to_async
    def _allowed(self, user):
        from companies.models import PickupStage

        stage = PickupStage.objects.select_related('route').filter(pk=self.object_id).first()
        if stage is None:
            return False
        if user.is_superuser:
            return True
        return (getattr(user, 'role', None) in COMPANY_ROLES
                and user.company_id == stage.route.company_id
                and can_handle_route(user, stage.route_id))


class DriverQueueConsumer(_FleetConsumer):
    prefix = 'fleet-driver'

    @database_sync_to_async
    def _allowed(self, user):
        from drivers.models import Driver

        return is_driver_account_for(user, Driver.objects.filter(pk=self.object_id).first())
