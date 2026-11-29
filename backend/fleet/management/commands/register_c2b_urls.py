from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fleet import daraja


class Command(BaseCommand):
    help = 'Register the Paybill confirmation and validation URLs with Daraja. --dry-run only prints them.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        if not (settings.DARAJA_SHORTCODE and settings.DARAJA_CALLBACK_BASE and settings.DARAJA_CALLBACK_TOKEN):
            raise CommandError('Set DARAJA_SHORTCODE, DARAJA_CALLBACK_BASE and DARAJA_CALLBACK_TOKEN first.')
        confirmation, validation = daraja.c2b_urls()
        hide = lambda url: url.replace(settings.DARAJA_CALLBACK_TOKEN, '<token>')  # noqa: E731
        self.stdout.write(f'{settings.DARAJA_ENV} shortcode {settings.DARAJA_SHORTCODE}, ResponseType Completed\n'
                          f'  confirmation: {hide(confirmation)}\n  validation:   {hide(validation)}')
        if options['dry_run']:
            return
        if not settings.DARAJA_CALLBACK_BASE.startswith('https://'):
            raise CommandError('Daraja only accepts https callback URLs.')
        try:
            daraja.register_c2b()
        except daraja.DarajaError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write('registered')
