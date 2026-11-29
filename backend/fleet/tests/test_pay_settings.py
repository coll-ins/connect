"""Settings for pay by fleet number: off by default, and a half-set-up money flow does not start."""
from django.test import SimpleTestCase

from connect.test_settings import DEV_ENV, PROD_ENV, load_settings

DARAJA = {
    'DARAJA_ENABLED': 'true', 'DARAJA_ENV': 'production', 'DARAJA_CONSUMER_KEY': 'k-from-env', 'DARAJA_CONSUMER_SECRET': 's-from-env',
    'DARAJA_SHORTCODE': '600111', 'DARAJA_PASSKEY': 'p-from-env',
    'DARAJA_CALLBACK_BASE': 'https://api.example.test', 'DARAJA_CALLBACK_TOKEN': 'd' * 40,
}
USSD = {'USSD_ENABLED': 'true', 'USSD_CALLBACK_TOKEN': 'u' * 40}


def starts(env):
    proc = load_settings({**PROD_ENV, **env})
    return proc.returncode == 0, proc.stderr


class PaySettingsTests(SimpleTestCase):
    def test_everything_is_off_and_empty_by_default(self):
        names = ['DARAJA_ENABLED', 'USSD_ENABLED', 'DARAJA_CONSUMER_KEY', 'DARAJA_CONSUMER_SECRET', 'DARAJA_PASSKEY',
                 'DARAJA_CALLBACK_TOKEN', 'USSD_CALLBACK_TOKEN', 'DARAJA_CALLBACK_IPS', 'AT_CALLBACK_IPS',
                 'DARAJA_ENV', 'DARAJA_TRANSACTION_TYPE', 'USSD_FEE_PER_SEAT']
        proc = load_settings(DEV_ENV, names)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        import json
        got = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(got, {'DARAJA_ENABLED': 'False', 'USSD_ENABLED': 'False', 'DARAJA_CONSUMER_KEY': '',
                               'DARAJA_CONSUMER_SECRET': '', 'DARAJA_PASSKEY': '', 'DARAJA_CALLBACK_TOKEN': '',
                               'USSD_CALLBACK_TOKEN': '', 'DARAJA_CALLBACK_IPS': '[]', 'AT_CALLBACK_IPS': '[]',
                               'DARAJA_ENV': 'sandbox', 'DARAJA_TRANSACTION_TYPE': 'CustomerPayBillOnline',
                               'USSD_FEE_PER_SEAT': '30'})

    def test_production_starts_with_the_flags_off_and_with_everything_set(self):
        self.assertTrue(starts({})[0])
        ok, err = starts({**DARAJA, **USSD})
        self.assertTrue(ok, err)

    def test_production_refuses_daraja_with_anything_missing_and_names_it(self):
        for missing in ('DARAJA_CONSUMER_KEY', 'DARAJA_CONSUMER_SECRET', 'DARAJA_SHORTCODE', 'DARAJA_PASSKEY',
                        'DARAJA_CALLBACK_BASE', 'DARAJA_CALLBACK_TOKEN'):
            env = {k: v for k, v in DARAJA.items() if k != missing}
            ok, err = starts(env)
            self.assertFalse(ok, missing)
            self.assertIn(missing, err)

    def test_production_refuses_an_http_callback_base_a_short_token_and_a_placeholder(self):
        for change in ({'DARAJA_CALLBACK_BASE': 'http://api.example.test'}, {'DARAJA_CALLBACK_BASE': 'api.example.test'},
                       {'DARAJA_CALLBACK_TOKEN': 'short'}, {'DARAJA_PASSKEY': 'replace-me'}):
            self.assertFalse(starts({**DARAJA, **change})[0], change)

    def test_production_refuses_sandbox_and_tokens_that_cannot_sit_in_a_url_path(self):
        self.assertFalse(starts({**DARAJA, 'DARAJA_ENV': 'sandbox'})[0])
        for token in ('a/b?c#' + 'd' * 40, 'd' * 31 + ' ', 'd' * 40 + '\u00e9'):
            self.assertFalse(starts({**DARAJA, 'DARAJA_CALLBACK_TOKEN': token})[0], token)
            self.assertFalse(starts({**DARAJA, 'USSD_ENABLED': 'true', 'USSD_CALLBACK_TOKEN': token})[0], token)
        self.assertTrue(starts({**DARAJA, 'DARAJA_CALLBACK_TOKEN': 'Ab_-' * 10})[0])

    def test_ussd_needs_daraja_and_a_strong_token_in_production(self):
        self.assertFalse(starts(USSD)[0])
        self.assertFalse(starts({**DARAJA, 'USSD_ENABLED': 'true', 'USSD_CALLBACK_TOKEN': 'short'})[0])
        self.assertFalse(starts({**DARAJA, 'USSD_ENABLED': 'true'})[0])

    def test_bad_values_are_refused_in_every_mode(self):
        for change in ({'DARAJA_ENV': 'live'}, {'DARAJA_TRANSACTION_TYPE': 'Other'}, {'DARAJA_CALLBACK_IPS': 'not-an-ip'},
                       {'AT_CALLBACK_IPS': '10.0.0.0/99'}, {'DARAJA_ENABLED': 'yes'}, {'USSD_FEE_PER_SEAT': 'lots'},
                       {'USSD_FEE_PER_SEAT': '0'}):
            self.assertFalse(load_settings({**DEV_ENV, **change}).returncode == 0, change)
        self.assertTrue(load_settings({**DEV_ENV, 'DARAJA_CALLBACK_IPS': '196.201.214.0/24, 41.215.1.1'}).returncode == 0)
