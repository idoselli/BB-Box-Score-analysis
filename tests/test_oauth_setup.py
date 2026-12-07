import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import web_tool
from beta_v1 import auth
from beta_v1.check_auth import main


class PublicSignInTests(unittest.TestCase):
    settings = {'BB_V1_CLIENT_ID': 'bbc_test', 'BB_V1_CLIENT_SECRET': 'bbcs_test',
                'BB_V1_REDIS_URL': 'rediss://test', 'BB_V1_TOKEN_ENCRYPTION_KEY': 'test'}

    def test_public_home_offers_oauth_without_personal_token_form(self):
        with patch.dict('os.environ', self.settings), patch.object(auth, 'current_session', return_value=None):
            response = web_tool.app.test_client().get('/beta/', base_url='https://box-score-analysis.vercel.app')
        self.assertIn(b'Sign in with BuzzerBeater', response.data)
        self.assertIn(b'/beta/oauth/start?feature=public', response.data)
        self.assertNotIn(b'name="api_token"', response.data)

    def test_hosted_token_login_refused_even_with_storage_and_local_headers(self):
        with patch.dict('os.environ', dict(self.settings, VERCEL='1', BB_V1_ALLOW_INMEMORY_TOKEN_LOGIN='true')), web_tool.app.test_request_context('/beta/', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            self.assertFalse(auth.token_signin_available())
            with self.assertRaises(RuntimeError):
                auth.sign_in_with_token('not-a-real-token')

    def test_signed_in_managers_can_request_optional_scopes(self):
        record = {'me': {'username': 'Manager'}, 'csrf': 'test'}
        with patch.dict('os.environ', self.settings), patch.object(auth, 'current_session', return_value=(object(), record)):
            response = web_tool.app.test_client().get('/beta/', base_url='https://box-score-analysis.vercel.app')
        for feature in ['training', 'national', 'market']:
            self.assertIn(('feature=' + feature).encode(), response.data)
        self.assertNotIn(b'name="api_token"', response.data)

    def test_missing_setup_offers_a_recheck_without_starting_oauth(self):
        with patch.dict('os.environ', {}, clear=True):
            client = web_tool.app.test_client()
            home = client.get('/beta/', base_url='https://box-score-analysis.vercel.app')
            start = client.get('/beta/oauth/start', base_url='https://box-score-analysis.vercel.app')
        self.assertIn(b'Ask the Nika site owner to check the sign-in settings.', home.data)
        self.assertIn(b'Check again', home.data)
        self.assertNotIn(b'/beta/oauth/start', home.data)
        self.assertEqual(start.status_code, 503)
        self.assertNotIn(b'Try sign-in again', start.data)

    def test_mismatched_callback_leaves_another_sign_in_attempt_intact(self):
        client = web_tool.app.test_client()
        client.set_cookie('bb_beta_oauth_state', 'new-state', path='/beta')
        with patch.dict('os.environ', self.settings, clear=True), patch.object(auth, 'take_authorization') as pending:
            response = client.get('/beta/oauth/callback?state=old-state&code=old-code')
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Try sign-in again', response.data)
        self.assertEqual(client.get_cookie('bb_beta_oauth_state', path='/beta').value, 'new-state')
        pending.assert_not_called()

    def test_cancelled_scope_upgrade_can_start_a_fresh_attempt_with_the_same_scope(self):
        client = web_tool.app.test_client()
        client.set_cookie('bb_beta_oauth_state', 'cancelled-state', path='/beta')
        with patch.dict('os.environ', self.settings, clear=True), patch.object(auth, '_redis') as redis:
            redis.return_value.getdel.return_value = b'{"feature":"training","verifier":"test"}'
            failed = client.get('/beta/oauth/callback?state=cancelled-state&error=access_denied')
            self.assertIsNone(client.get_cookie('bb_beta_oauth_state', path='/beta'))
            retried = client.get('/beta/oauth/start?feature=training')
        self.assertEqual(failed.status_code, 403)
        self.assertIn(b'/beta/oauth/start?feature=training', failed.data)
        self.assertEqual(failed.headers['Referrer-Policy'], 'no-referrer')
        redis.return_value.getdel.assert_called_once_with('bb-v1:oauth:cancelled-state')
        self.assertEqual(retried.status_code, 302)
        query = parse_qs(urlsplit(retried.location).query)
        self.assertEqual(query['scope'], ['public team'])
        self.assertNotEqual(query['state'][0], 'cancelled-state')
        self.assertEqual(client.get_cookie('bb_beta_oauth_state', path='/beta').value, query['state'][0])

    def test_sign_in_storage_error_displays_retry_without_internal_details(self):
        from redis.exceptions import ConnectionError as RedisConnectionError
        with patch.dict('os.environ', self.settings, clear=True), patch.object(auth, '_redis', side_effect=RedisConnectionError('internal host')):
            response = web_tool.app.test_client().get('/beta/oauth/start?feature=public')
        self.assertEqual(response.status_code, 503)
        self.assertIn(b'Try sign-in again', response.data)
        self.assertNotIn(b'internal host', response.data)

    def test_successful_callback_sets_session_and_clears_attempt(self):
        client = web_tool.app.test_client()
        client.set_cookie('bb_beta_oauth_state', 'valid-state', path='/beta')
        pending = {'feature': 'training', 'verifier': 'test'}
        sid = 'a' * 64
        with (patch.dict('os.environ', self.settings, clear=True),
              patch.object(auth, 'take_authorization', return_value=pending) as take,
              patch.object(auth, 'exchange_code', return_value=sid) as exchange):
            response = client.get('/beta/oauth/callback?state=valid-state&code=valid-code')
        self.assertEqual(response.location, '/beta/national-training')
        self.assertEqual(client.get_cookie('bb_beta_sid', path='/beta').value, sid)
        self.assertIsNone(client.get_cookie('bb_beta_oauth_state', path='/beta'))
        take.assert_called_once_with('valid-state')
        exchange.assert_called_once_with('valid-code', pending)

    def test_setup_checker_names_missing_keys_without_disclosing_values(self):
        with patch.dict('os.environ', {'BB_V1_CLIENT_SECRET': 'hidden-secret'}, clear=True), patch('builtins.print') as output:
            self.assertEqual(main(), 1)
        message = str(output.call_args)
        self.assertIn('BB_V1_CLIENT_ID', message)
        self.assertNotIn('hidden-secret', message)


if __name__ == '__main__':
    unittest.main()
