from django.conf import settings
from django.core.management.base import BaseCommand

from fleet.pay import sweep


class Command(BaseCommand):
    help = ('Backstop for USSD payments: ask M-Pesa about pushes still pending after 2 minutes '
            'and expire the ones with no answer after 10. Does nothing while the flags are off.')

    def handle(self, *args, **options):
        if not (settings.DARAJA_ENABLED and settings.USSD_ENABLED):
            self.stdout.write('USSD payments are off')
            return
        queried, expired = sweep()
        self.stdout.write(f'queried {queried} payment(s), expired {expired}')
