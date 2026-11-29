from django.core.management.base import BaseCommand

from fleet.queue import advance_all


class Command(BaseCommand):
    help = ('Backstop for the stage queue: lapse old reservations, demote late buses and '
            'close shifts open over 16 hours. GPS fixes and board reads do this live.')

    def handle(self, *args, **options):
        stages, shifts = advance_all()
        self.stdout.write(f'advanced {stages} stage(s), closed {shifts} stale shift(s)')
