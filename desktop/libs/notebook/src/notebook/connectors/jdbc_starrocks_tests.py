#!/usr/bin/env python
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from desktop.conf import KERBEROS
from desktop.lib.django_test_util import make_logged_in_client
from notebook.connectors.base import AuthenticationRequired, QueryError
from notebook.connectors.jdbc_starrocks import JdbcApiStarrocks, StarrocksAssist
from useradmin.models import User


class TestJdbcApiStarrocks(TestCase):

  @classmethod
  def setup_class(cls):
    cls.client = make_logged_in_client(username='hue_test', groupname='default', recreate=True, is_superuser=False)
    cls.user = User.objects.get(username='hue_test')

  def setup_method(self, method):
    # The cache is a module global: nothing of another test is left in it.
    from notebook.connectors.jdbc import API_CACHE
    API_CACHE.clear()

  def test_a_cached_jdbc_that_the_engine_no_longer_takes_is_replaced_by_the_new_password(self):
    # The cached Jdbc is refused on its next probe: the password the user typed opens a new
    # one, which takes its place, and the refused one is kept out.
    from notebook.connectors.base import AuthenticationRequired
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver',
               'user': 'root', 'password': 'old'}
    stale = MagicMock(name='Jdbc_stale')
    stale.test_connection.return_value = False
    fresh = MagicMock(name='Jdbc_fresh')

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=[stale, fresh]):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_stale'})
      api.create_session(properties=[{'name': 'password', 'value': 'new'}])

    stale.test_connection.assert_called_once_with(throw_exception=False)
    fresh.test_connection.assert_called_once_with(throw_exception=True)
    assert api.db is fresh and API_CACHE[api.cache_key].db is fresh

    # A password the engine refuses takes nothing: the cached Jdbc stays, and the form again.
    refused = MagicMock(name='Jdbc_refused')
    refused.test_connection.side_effect = AuthenticationRequired('Access denied')
    fresh.test_connection.return_value = False
    with patch('notebook.connectors.jdbc.Jdbc', return_value=refused):
      with pytest.raises(AuthenticationRequired):
        api.create_session(properties=[{'name': 'password', 'value': 'wrong'}])

    assert api.db is fresh and API_CACHE[api.cache_key].db is fresh

  def _make_api(self, show_catalogs=None):
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'user': 'root', 'password': ''}
    if show_catalogs is not None:
      options['show_catalogs'] = str(show_catalogs).lower()
    with patch('notebook.connectors.jdbc.Jdbc'):
      api = JdbcApiStarrocks(self.user, interpreter={'options': options, 'name': 'starrocks'})
    api.db = MagicMock()
    return api

  def test_a_password_that_the_engine_refuses_is_not_kept_in_the_cache(self):
    # create_session builds a connection for the password the user typed: it is kept for the
    # interpreter and the user only when the engine accepts it. A refused one would close the
    # way to the next attempt.
    import pytest

    from notebook.connectors.base import AuthenticationRequired
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver'}
    candidate = MagicMock(name='Jdbc')
    candidate.test_connection.side_effect = AuthenticationRequired('Access denied')

    # create_session is written in JdbcApi: the constructor is patched there.
    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_refused'})

      with pytest.raises(AuthenticationRequired):
        api.create_session(properties=[{'name': 'password', 'value': 'wrong'}])

    assert api.cache_key not in API_CACHE
    assert api.db is None

  def test_the_cache_tells_an_interpreter_of_one_user_from_another_pair(self):
    # The key of the cache is the interpreter and the user, as two things: a hyphen between
    # two names glued `sr-prod` with `alice` to `sr` with `prod-alice`, and the second got the
    # connection of the first.
    from notebook.connectors.jdbc import API_CACHE
    alice = User(username='alice')
    prod_alice = User(username='prod-alice')
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      of_alice = JdbcApiStarrocks(alice, interpreter={'options': dict(options), 'name': 'sr-prod'})
      of_prod_alice = JdbcApiStarrocks(prod_alice, interpreter={'options': dict(options), 'name': 'sr'})

    assert jdbc.call_count == 2
    assert of_alice.db is not of_prod_alice.db
    assert of_alice.cache_key == (None, None, 'sr-prod', 'alice')
    assert API_CACHE[of_prod_alice.cache_key].db is of_prod_alice.db

  def test_the_cache_does_not_keep_a_jdbc_built_for_other_options(self):
    # The options of an interpreter can change while Hue runs. A Jdbc that was built to run as
    # the account of Hue must not be reused once the interpreter asks for impersonation.
    from notebook.connectors.jdbc import API_CACHE
    base = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}

    def api_with(impersonation):
      return JdbcApiStarrocks(self.user, interpreter={'options': dict(base, impersonation=impersonation),
                                                      'name': 'sr_mode', 'type': 'starrocks_mode'})

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      as_hue = api_with('False')
      as_hue_again = api_with('False')
      as_user = api_with('True')

    # The same options keep the Jdbc of the cache: one built.
    assert jdbc.call_count == 2 and as_hue_again.db is as_hue.db
    # The session of the new one is the user's own, and it takes the place of the old one.
    assert jdbc.call_args.kwargs['session_user'] == 'hue_test'
    assert as_user.db is not as_hue.db and API_CACHE[as_user.cache_key].db is as_user.db

  def test_the_cache_does_not_keep_a_jdbc_of_another_address_or_account(self):
    from notebook.connectors.jdbc import API_CACHE
    base = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}

    def api_with(**changed):
      return JdbcApiStarrocks(self.user, interpreter={'options': dict(base, **changed), 'name': 'sr_addr', 'type': 'starrocks_addr'})

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      first = api_with()
      moved = api_with(url='jdbc:mysql://elsewhere:9030/')
      other_account = api_with(url='jdbc:mysql://elsewhere:9030/', user='svc')

    assert jdbc.call_count == 3
    assert first.db is not moved.db is not other_account.db
    assert API_CACHE[other_account.cache_key].db is other_account.db

  def test_the_cache_is_read_in_one_step(self):
    # What a Jdbc was built from travels in the entry of the cache with it: read in two steps, a
    # request could take the old Jdbc and match it against the record of the one that replaced it.
    from notebook.connectors import jdbc as module

    class Counting(dict):
      def __init__(self):
        dict.__init__(self)
        self.reads = 0

      def get(self, key, default=None):
        self.reads += 1
        return dict.get(self, key, default)

      def __getitem__(self, key):
        self.reads += 1
        return dict.__getitem__(self, key)

    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}
    cache = Counting()
    with patch('notebook.connectors.jdbc.API_CACHE', cache), \
         patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      first = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_steps'})
      later = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_steps'})

    assert cache.reads == 2 and jdbc.call_count == 1 and later.db is first.db
    assert not hasattr(module, 'BUILT_FOR')

  def test_the_cache_does_not_keep_a_jdbc_of_a_password_that_was_changed_or_removed(self):
    from notebook.connectors.jdbc import API_CACHE
    # The password of the settings can change while Hue runs. A Jdbc built for the old one is not
    # reused for the new one, and without a password in the settings the auth form is back.
    base = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver'}

    def api_with(password):
      options = dict(base, password=password) if password is not None else dict(base)
      return JdbcApiStarrocks(self.user, interpreter={'options': options, 'name': 'sr_rot', 'type': 'starrocks_rot'})

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      first = api_with('one')
      rotated = api_with('two')
      removed = api_with(None)

    assert jdbc.call_count == 2
    assert jdbc.call_args_list[0].args[3] == 'one' and jdbc.call_args_list[1].args[3] == 'two'
    assert rotated.db is not first.db and API_CACHE[rotated.cache_key].db is rotated.db
    assert removed.db is None

  def test_the_cache_does_not_keep_a_jdbc_of_another_java_home(self):
    from notebook.connectors.jdbc import API_CACHE
    # The java of the interpreter is resolved from its service on every request: a Jdbc started
    # on one java is not reused for another.
    base = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': '',
            'java_runtime_service': 'java8'}

    def api_with():
      return JdbcApiStarrocks(self.user, interpreter={'options': dict(base), 'name': 'sr_java', 'type': 'starrocks_java'})

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      with patch('desktop.lib.runtime_utils.resolve_java_home', return_value='/usr/lib/jvm/a'):
        first = api_with()
        again = api_with()
      with patch('desktop.lib.runtime_utils.resolve_java_home', return_value='/usr/lib/jvm/b'):
        moved = api_with()

    assert jdbc.call_count == 2 and again.db is first.db
    assert jdbc.call_args_list[0].kwargs['java_home'] == '/usr/lib/jvm/a'
    assert jdbc.call_args_list[1].kwargs['java_home'] == '/usr/lib/jvm/b'
    assert moved.db is not first.db and API_CACHE[moved.cache_key].db is moved.db

  def test_the_cache_tells_two_interpreters_with_one_name_apart(self):
    # Two configured interpreters can carry one display name and serve one user with different
    # options. The key holds the type and the id of the interpreter, so they never share a Jdbc.
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}
    interpreter_of_the_user = self.user

    def api_of(interpreter_type, interpreter_id=None):
      interpreter = {'options': dict(options), 'name': 'sr', 'type': interpreter_type}
      if interpreter_id is not None:
        interpreter['id'] = interpreter_id
      return JdbcApiStarrocks(interpreter_of_the_user, interpreter=interpreter)

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')):
      of_prod, of_dev = api_of('starrocks_prod'), api_of('starrocks_dev')
      first_compute, second_compute = api_of('trino-compute', 7), api_of('trino-compute', 9)

    assert of_prod.cache_key != of_dev.cache_key and of_prod.db is not of_dev.db
    assert first_compute.cache_key != second_compute.cache_key and first_compute.db is not second_compute.db

  def test_a_password_the_engine_takes_opens_the_session(self):
    # One Jdbc is built for the password the user typed, tested once, and kept.
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver'}
    candidate = MagicMock(name='Jdbc')

    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate) as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_taken'})
      props = api.create_session(properties=[{'name': 'password', 'value': 'right'}])

    assert jdbc.call_count == 1
    candidate.test_connection.assert_called_once_with(throw_exception=True)
    assert api.db is candidate and API_CACHE[api.cache_key].db is candidate
    assert props['properties'] == {'user': 'hue_test'}

    # The Jdbc the session kept is the one the next request of the same interpreter takes.
    with patch('notebook.connectors.jdbc.Jdbc', return_value=MagicMock()) as again:
      later = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_taken'})
    again.assert_not_called()
    assert later.db is candidate

  def _kerberos_api(self, impersonation=None):
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver',
               'auth_type': 'kerberos'}
    name = 'starrocks_kerberos_%s' % uuid.uuid4().hex
    if impersonation is not None:
      options['impersonation'] = impersonation
    # A name of its own: the cache_key holds the name of the interpreter, and the tests above
    # hold 'starrocks' there.
    with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
      JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': name})
    return jdbc

  def test_kerberos_connects_with_the_service_principal_and_the_logged_in_user(self):
    # No password in the options and no auth form: the ticket of Hue authenticates, and the
    # session is switched to the logged-in user.
    # The account of Hue on the engine: `user` of the options, else the first component of
    # the principal of Hue, else `hue`. The ticket authenticates, the password is not sent.
    self._kerberos_api().assert_called_once_with(
        'org.mariadb.jdbc.Driver', 'jdbc:mariadb://starrocks-krb:9030/', 'hue', None,
        impersonation_property=None, impersonation_user='hue_test', java_home=None,
        kerberos=True, session_user='hue_test'
    )

  def test_kerberos_takes_the_account_of_the_options_or_the_principal_of_hue(self):
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver',
               'auth_type': 'kerberos', 'user': 'hue_account'}
    with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
      JdbcApiStarrocks(self.user, interpreter={'options': dict(options),
                                              'name': 'starrocks_kerberos_user'})
    assert jdbc.call_args.args[2] == 'hue_account'
    # The account of the options is the account of the login, never the user of the session.
    assert jdbc.call_args.kwargs['session_user'] == 'hue_test'

    # No principal: the account is `hue`.
    finish = KERBEROS.HUE_PRINCIPAL.set_for_testing('')
    try:
      with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
        options.pop('user')
        JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_kerberos_principal'})
      assert jdbc.call_args.args[2] == 'hue'
    finally:
      finish()

    # The account is the first component of the principal: without its instance and its realm.
    for principal, name in (('svc_hue/host.svc.cluster.local@EXAMPLE.COM', 'starrocks_kerberos_instance'),
                            ('svc_hue@EXAMPLE.COM', 'starrocks_kerberos_realm')):
      finish = KERBEROS.HUE_PRINCIPAL.set_for_testing(principal)
      try:
        with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
          JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': name})
        assert jdbc.call_args.args[2] == 'svc_hue'
      finally:
        finish()

  def test_the_cache_does_not_keep_a_jdbc_of_another_account_of_hue(self):
    # Without `user` the account of the login is the first component of the principal of Hue. The
    # same interpreter keeps its Jdbc while the principal is the same, and builds a new one once
    # the principal changes.
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    # One name and one type: the key of the cache is the same for every call.
    interpreter = {'options': dict(options), 'name': 'sr_principal', 'type': 'starrocks_principal'}

    def api_under(principal):
      finish = KERBEROS.HUE_PRINCIPAL.set_for_testing(principal)
      try:
        return JdbcApiStarrocks(self.user, interpreter=interpreter)
      finally:
        finish()

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      first = api_under('svc_one/h@EXAMPLE.COM')
      same = api_under('svc_one/h@EXAMPLE.COM')
      other = api_under('svc_two/h@EXAMPLE.COM')

    assert jdbc.call_count == 2 and same.db is first.db
    assert [call.args[2] for call in jdbc.call_args_list] == ['svc_one', 'svc_two']
    assert other.db is not first.db and API_CACHE[first.cache_key].db is other.db

  def test_an_access_denied_on_a_kerberos_engine_is_the_error_of_the_engine(self):
    # Not an auth form: the editor shows the refusal of the engine.
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    with patch('notebook.connectors.jdbc.Jdbc'):
      api = JdbcApiStarrocks(self.user,
                             interpreter={'options': dict(options), 'name': 'starrocks_kerberos_denied'})
    api.db = MagicMock()
    with patch('notebook.connectors.jdbc.query_and_fetch',
               side_effect=Exception('Access denied; you need the IMPERSONATE privilege')):
      with pytest.raises(QueryError, match='IMPERSONATE'):
        api.execute({}, {'statement': 'SELECT 1'})

  def test_kerberos_without_impersonation_runs_as_the_account_of_hue(self):
    # Only an explicit false switches it off, in the spellings an ini can carry.
    for value in ('False', False, 'false'):
      assert self._kerberos_api(value).call_args.kwargs['session_user'] is None
    # Zero is not a false of its own: it would switch the impersonation off by accident.
    assert self._kerberos_api(0).call_args.kwargs['session_user'] == 'hue_test'

  def test_impersonation_is_off_in_every_spelling_of_false(self):
    # An ini carries strings, in any case.
    for value in ('False', False, 'false', 'FALSE'):
      assert self._kerberos_api(value).call_args.kwargs['session_user'] is None

  def test_without_a_principal_the_account_is_hue(self):
    from notebook.connectors.jdbc import API_CACHE
    API_CACHE.clear()
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    finish = KERBEROS.HUE_PRINCIPAL.set_for_testing(None)
    try:
      with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
        JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_kerberos_noprincipal'})
      assert jdbc.call_args.args[2] == 'hue'
    finally:
      finish()

  def test_impersonation_is_on_unless_it_is_said_to_be_off(self):
    for value in (None, 'True', True, 'true', 'yes'):
      assert self._kerberos_api(value).call_args.kwargs['session_user'] == 'hue_test'

  def test_kerberos_with_impersonation_on_switches_the_session(self):
    assert self._kerberos_api('True').call_args.kwargs['session_user'] == 'hue_test'

  def test_the_interpreter_honours_enable_auth_form_like_the_others(self):
    # With the form switched off the password of the settings is not used: the connection is
    # opened without one, as the other JDBC interpreters do.
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': 'secret',
               'enable_auth_form': 'False'}
    with patch('notebook.connectors.jdbc.Jdbc', return_value=MagicMock(name='Jdbc')) as jdbc:
      JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_no_form'})

    assert jdbc.call_count == 1 and jdbc.call_args.args[3] == ''

  def test_a_jdbc_of_the_form_is_dropped_when_the_settings_of_the_interpreter_change(self):
    # The Jdbc was built for the password of the form. It stays while the settings stay, and is
    # built again for a new address, driver, session parameter, Java or account, a Kerberos mode,
    # or a password of the settings. Every case starts from the entry of the form.
    base = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver'}
    shape = {'name': 'sr_form_change', 'type': 'starrocks_form'}

    def api_with(**changed):
      return JdbcApiStarrocks(self.user, interpreter=dict(shape, options=dict(base, **changed)))

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      built = api_with()
      built.create_session(properties=[{'name': 'password', 'value': 'typed'}])
      assert jdbc.call_count == 1 and built.db is not None

      # The same settings: the Jdbc of the form is kept.
      assert api_with().db is built.db and jdbc.call_count == 1
      # Other settings: nothing of the form is kept for them.
      assert api_with(url='jdbc:mysql://elsewhere:9030/').db is None
      assert api_with(driver='org.mariadb.jdbc.Driver').db is None
      assert api_with(impersonation_property='user').db is None
      assert jdbc.call_count == 1
      with patch('desktop.lib.runtime_utils.resolve_java_home', return_value='/usr/lib/jvm/b'):
        assert api_with(java_runtime_service='java').db is None
      assert api_with(user='svc').db is None
      assert jdbc.call_count == 1
      # Kerberos builds a Jdbc at once, from no password, in place of the entry of the form.
      assert api_with(auth_type='kerberos').db is not None
      assert jdbc.call_count == 2 and jdbc.call_args.kwargs['kerberos'] is True
      # The entry of the form again: a password of the settings builds a Jdbc in its place too.
      api_with().create_session(properties=[{'name': 'password', 'value': 'typed'}])
      assert jdbc.call_count == 3
      assert api_with(password='set').db is not None
      assert jdbc.call_count == 4 and jdbc.call_args.args[3] == 'set'

  def test_the_cache_records_what_the_jdbc_was_built_from_before_the_probe(self):
    # The engine is probed after the Jdbc is built. When the options change meanwhile, the entry
    # says what the Jdbc was built from, not what the options are now.
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'name': 'sr_probe_race'}
    candidate = MagicMock(name='Jdbc')

    def probe(**_):
      # The settings of the interpreter change while the engine answers.
      api.options['url'] = 'jdbc:mysql://elsewhere:9030/'

    candidate.test_connection.side_effect = probe
    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate) as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_probe_race', 'type': 'starrocks_probe'})
      api.create_session(properties=[{'name': 'password', 'value': 'typed'}])
      # The same request goes on reading its options: nothing more is built.
      assert api.db is candidate
      later = JdbcApiStarrocks(self.user, interpreter={'options': dict(api.options), 'name': 'sr_probe_race', 'type': 'starrocks_probe'})

    kept = API_CACHE[api.cache_key]
    assert kept.built_from[1] == 'jdbc:mysql://starrocks:9030/'
    assert later.db is None and jdbc.call_count == 1

  def test_the_jdbc_and_its_record_come_from_one_reading_of_the_settings(self):
    # The record is taken, and the Jdbc is built: the settings must be read once for both. When
    # they change in between, the Jdbc follows what its record says, never the new settings.
    from notebook.connectors.jdbc import API_CACHE, JdbcApi
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver',
               'auth_type': 'kerberos', 'impersonation': 'True'}

    def account_of_hue(api):
      # The settings change between the record and the build.
      api.options['impersonation'] = 'False'
      return 'hue'

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc, \
         patch.object(JdbcApi, '_login_account', autospec=True, side_effect=account_of_hue):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_one_reading', 'type': 'starrocks_one'})

    assert jdbc.call_args.kwargs['session_user'] == 'hue_test'
    kept = API_CACHE[api.cache_key]
    assert kept.db is api.db and kept.built_from.impersonation_off is False and kept.built_from.account == 'hue'

  def test_a_close_that_fails_after_a_good_query_is_not_a_request_for_a_password(self):
    # The error of a close after a good query carries the words of a refused credential: the
    # editor shows it as an error of the query, not as the form for a password.
    from librdbms.jdbc import CleanupError
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}
    with patch('notebook.connectors.jdbc.Jdbc'):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_close_denied'})
    api.db = MagicMock()
    with patch('notebook.connectors.jdbc.query_and_fetch',
               side_effect=CleanupError('Access denied; trustStorePassword=***')):
      with pytest.raises(QueryError) as e:
        api.execute({}, {'statement': 'SELECT 1'})

    assert not isinstance(e.value, AuthenticationRequired)

  def test_the_jdbc_takes_the_password_of_the_same_reading_as_its_record(self):
    # The record is taken, and the Jdbc is built: the password comes from the record, not from a
    # second reading of the options.
    from notebook.connectors.jdbc import API_CACHE, JdbcApi
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': 'one'}
    credential_of_the_settings = JdbcApi._credential

    def credential_then_another(api):
      credential = credential_of_the_settings(api)
      api.options['password'] = 'two'
      return credential

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc, \
         patch.object(JdbcApi, '_credential', autospec=True, side_effect=credential_then_another):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_password_reading', 'type': 'starrocks_password'})

    assert jdbc.call_args.args[3] == 'one'
    assert API_CACHE[api.cache_key].built_from.credential == ('settings', 'one')

  def test_the_session_is_switched_to_the_logged_in_user_never_to_the_account_of_the_settings(self):
    # A non-Kerberos interpreter can carry an account in its settings and a session parameter.
    # The account is the login; the session is switched to the user who is logged in to Hue.
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': '',
               'user': 'svc', 'impersonation_property': 'user'}
    alice = User(username='alice')
    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      JdbcApiStarrocks(alice, interpreter={'options': dict(options), 'name': 'sr_impersonated', 'type': 'starrocks_impersonated'})

    assert jdbc.call_args.args[2] == 'svc'
    assert jdbc.call_args.kwargs['impersonation_user'] == 'alice'

  def test_the_constructor_reads_the_settings_once(self):
    # The gate of the constructor, the Jdbc and its record come from one snapshot. The options
    # change after it was taken: the Jdbc follows the snapshot, and nothing without a password
    # is cached as a Jdbc of the form.
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': 'one'}
    build = JdbcApiStarrocks._jdbc

    def build_after_the_settings_changed(api, settings, password):
      api.options.pop('password')
      return build(api, settings, password)

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc, \
         patch.object(JdbcApiStarrocks, '_jdbc', autospec=True, side_effect=build_after_the_settings_changed):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_one_gate', 'type': 'starrocks_gate'})

    assert jdbc.call_count == 1 and jdbc.call_args.args[3] == 'one'
    assert API_CACHE[api.cache_key].built_from.credential == ('settings', 'one')
    # The settings without the password: the entry is not theirs.
    assert api._db_of_the_cache(api._settings()) is None

  def test_a_form_password_under_an_account_of_the_settings_logs_in_as_the_user_of_hue_and_is_kept(self):
    # The settings carry an account and no password: the Jdbc of the form logs in as the user
    # of Hue, its record is the one of the settings, and the next request finds it.
    from notebook.connectors.jdbc import API_CACHE
    options = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'user': 'svc'}
    shape = {'name': 'sr_form_account', 'type': 'starrocks_form_account'}
    candidate = MagicMock(name='Jdbc')

    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate) as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter=dict(shape, options=dict(options)))
      api.create_session(properties=[{'name': 'password', 'value': 'typed'}])
      later = JdbcApiStarrocks(self.user, interpreter=dict(shape, options=dict(options)))

    assert jdbc.call_count == 1
    assert jdbc.call_args.args[2:4] == ('hue_test', 'typed')
    assert API_CACHE[api.cache_key].built_from.login == 'svc' and later.db is candidate

  def test_a_password_sent_to_a_kerberos_interpreter_whose_probe_says_no_builds_no_jdbc_of_the_form(self):
    # The interpreter is Kerberos: its refusal is the error of the engine, and the password of the
    # editor never builds a Jdbc of the form for it, even when the probe answers without raising.
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    candidate = MagicMock(name='Jdbc')
    candidate.test_connection.return_value = False

    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate) as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_kerberos_probe_no'})
      api.create_session(properties=[{'name': 'password', 'value': 'typed'}])

    assert jdbc.call_count == 1 and api.db is candidate

  def test_the_mode_of_the_jdbc_of_the_request_decides_what_an_access_denied_means(self):
    # The Jdbc of the request is the one of Kerberos, and the settings of the interpreter say
    # otherwise by now: its refusal is still the error of the engine, not a form for a password.
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    with patch('notebook.connectors.jdbc.Jdbc'):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_mode_of_the_jdbc'})
    api.db = MagicMock(name='Jdbc')
    api.db.kerberos = True
    api.options.pop('auth_type')
    with patch('notebook.connectors.jdbc.query_and_fetch',
               side_effect=Exception('Access denied; you need the IMPERSONATE privilege')):
      with pytest.raises(QueryError, match='IMPERSONATE'):
        api.execute({}, {'statement': 'SELECT 1'})

  def test_a_password_sent_to_a_kerberos_interpreter_is_not_used(self):
    # The probe of the engine succeeds and the editor sends a password anyway: the only Jdbc is
    # the one of Kerberos, and the password reaches neither the driver nor the session.
    options = {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver', 'auth_type': 'kerberos'}
    candidate = MagicMock(name='Jdbc')
    candidate.test_connection.return_value = True

    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate) as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'sr_kerberos_password'})
      props = api.create_session(properties=[{'name': 'password', 'value': 'typed'}])

    # One Jdbc, the one of the constructor: the password branch of create_session is not entered.
    assert jdbc.call_count == 1
    assert jdbc.call_args.args[3] is None and jdbc.call_args.kwargs['kerberos'] is True
    assert props['properties'] == {} and api.db is candidate

  def test_the_interface_of_jdbc_caches_the_jdbc_of_its_interpreter_itself(self):
    # JdbcApi without the connector of StarRocks: the Jdbc is built once and read from the cache.
    from notebook.connectors.jdbc import JdbcApi
    options = {'url': 'jdbc:mysql://sr:9030/', 'driver': 'com.mysql.cj.jdbc.Driver', 'password': ''}
    interpreter = {'options': dict(options), 'name': 'jdbc_plain', 'type': 'jdbc_plain'}

    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc:
      first = JdbcApi(self.user, interpreter=interpreter)
      later = JdbcApi(self.user, interpreter=interpreter)

    assert jdbc.call_count == 1 and later.db is first.db and first.db is not None
    assert jdbc.call_args.args[2] == 'hue_test'

  def test_show_catalogs_default(self):
    assert self._make_api().show_catalogs is True

  def test_show_catalogs_true(self):
    assert self._make_api(show_catalogs=True).show_catalogs is True

  def test_show_catalogs_false(self):
    assert self._make_api(show_catalogs=False).show_catalogs is False

  def test_get_browse_query_with_catalogs(self):
    result = self._make_api().get_browse_query({}, 'default_catalog.my_db', 'my_table')
    assert result == 'SELECT * FROM `default_catalog`.`my_db`.`my_table` LIMIT 1000'

  def test_get_browse_query_without_catalogs(self):
    result = self._make_api(show_catalogs=False).get_browse_query({}, 'my_db', 'my_table')
    assert result == 'SELECT * FROM `my_db`.`my_table` LIMIT 1000'

  def test_autocomplete_databases_with_catalogs(self):
    api = self._make_api()
    with patch.object(StarrocksAssist, 'get_all_databases', return_value=['default_catalog.db1', 'default_catalog.db2']):
      response = api.autocomplete({})
      assert response['status'] == 0
      assert response['databases'] == ['default_catalog.db1', 'default_catalog.db2']

  def test_autocomplete_databases_without_catalogs(self):
    api = self._make_api(show_catalogs=False)
    with patch.object(StarrocksAssist, 'get_databases', return_value=['db1', 'db2']):
      response = api.autocomplete({})
      assert response['status'] == 0
      assert response['databases'] == ['db1', 'db2']

  def test_autocomplete_tables_with_catalogs(self):
    api = self._make_api()
    tables = [{'name': 'table1', 'type': 'Table', 'comment': ''}, {'name': 'table2', 'type': 'Table', 'comment': ''}]
    with patch.object(StarrocksAssist, 'get_tables_full', return_value=tables) as mock_tables:
      response = api.autocomplete({}, database='default_catalog.my_db')
      mock_tables.assert_called_once_with('default_catalog', 'my_db')
      assert response['status'] == 0
      assert response['tables'] == ['table1', 'table2']

  def test_autocomplete_tables_without_catalogs(self):
    api = self._make_api(show_catalogs=False)
    tables = [{'name': 'table1', 'type': 'Table', 'comment': ''}]
    with patch.object(StarrocksAssist, 'get_tables_full', return_value=tables) as mock_tables:
      response = api.autocomplete({}, database='my_db')
      mock_tables.assert_called_once_with(None, 'my_db')
      assert response['status'] == 0

  def test_autocomplete_columns_with_catalogs(self):
    api = self._make_api()
    columns = [
      {'name': 'id', 'type': 'int', 'comment': ''},
      {'name': 'name', 'type': 'varchar', 'comment': 'user name'},
    ]
    with patch.object(StarrocksAssist, 'get_columns_full', return_value=columns) as mock_cols:
      response = api.autocomplete({}, database='default_catalog.my_db', table='my_table')
      mock_cols.assert_called_once_with('default_catalog', 'my_db', 'my_table')
      assert response['status'] == 0
      assert response['columns'] == ['id', 'name']
      assert response['extended_columns'] == columns

  def test_autocomplete_columns_without_catalogs(self):
    api = self._make_api(show_catalogs=False)
    columns = [{'name': 'id', 'type': 'int', 'comment': ''}]
    with patch.object(StarrocksAssist, 'get_columns_full', return_value=columns) as mock_cols:
      response = api.autocomplete({}, database='my_db', table='my_table')
      mock_cols.assert_called_once_with(None, 'my_db', 'my_table')
      assert response['status'] == 0

  def test_get_sample_data_success(self):
    rows = [['1', 'Alice'], ['2', 'Bob']]
    description = [('id', 'int'), ('name', 'varchar')]
    with patch.object(StarrocksAssist, 'get_sample_data', return_value=(rows, description)):
      response = self._make_api().get_sample_data({}, database='default_catalog.my_db', table='my_table')
      assert response['status'] == 0
      assert response['rows'] == rows
      assert response['headers'] == ['id', 'name']
      assert response['full_headers'] == [
        {'name': 'id', 'type': 'int', 'comment': ''},
        {'name': 'name', 'type': 'varchar', 'comment': ''},
      ]

  def test_get_sample_data_empty(self):
    with patch.object(StarrocksAssist, 'get_sample_data', return_value=([], [])):
      response = self._make_api().get_sample_data({}, database='default_catalog.my_db', table='my_table')
      assert response['status'] == -1
      assert response['message'] == 'Failed to get sample data.'

  def test_a_kerberos_engine_that_refuses_is_not_replaced_by_a_password_login(self):
    # The editor sent a password: the probe of a Kerberos engine raises the refusal instead of
    # answering it with a form and a second connection. No password login is built, and the
    # error of the engine reaches the user.
    def probe(throw_exception=True):
      # As the real test_connection does with a refused engine.
      if throw_exception:
        raise Exception('Access denied; you need the IMPERSONATE privilege')
      return False

    with patch('notebook.connectors.jdbc.Jdbc') as jdbc:
      api = JdbcApiStarrocks(self.user, interpreter={
          'options': {'url': 'jdbc:mariadb://starrocks-krb:9030/', 'driver': 'org.mariadb.jdbc.Driver',
                      'auth_type': 'kerberos'},
          'name': 'starrocks_kerberos_refused'})
      api.db.test_connection.side_effect = probe

      with pytest.raises(Exception, match='IMPERSONATE'):
        api.create_session(properties=[{'name': 'password', 'value': 'wrong'}])

    api.db.test_connection.assert_called_once_with(throw_exception=True)
    assert jdbc.call_count == 1
    assert jdbc.call_args.kwargs['kerberos']


class TestStarrocksAssist(TestCase):

  def setUp(self):
    self.db = MagicMock()
    self.assist = StarrocksAssist(self.db)

  def test_get_catalogs(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch',
               return_value=([['default_catalog'], ['hive_catalog'], ['information_schema']], None)):
      result = self.assist.get_catalogs()
      assert result == ['default_catalog', 'hive_catalog']

  def test_get_databases(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=([['db1'], ['db2']], None)):
      result = self.assist.get_databases('default_catalog')
      assert result == ['db1', 'db2']

  def test_get_all_databases(self):
    with patch.object(StarrocksAssist, 'get_catalogs', return_value=['default_catalog', 'hive_catalog']):
      with patch.object(StarrocksAssist, 'get_databases', side_effect=[['db1', 'db2'], ['db3']]):
        result = self.assist.get_all_databases()
        assert result == ['default_catalog.db1', 'default_catalog.db2', 'hive_catalog.db3']

  def test_get_all_databases_skips_inaccessible_catalog(self):
    with patch.object(StarrocksAssist, 'get_catalogs', return_value=['default_catalog', 'restricted_catalog']):
      with patch.object(StarrocksAssist, 'get_databases', side_effect=[['db1'], Exception('Access denied')]):
        result = self.assist.get_all_databases()
        assert result == ['default_catalog.db1']

  def test_get_tables_full(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=([['table1'], ['table2']], None)) as mock_qaf:
      result = self.assist.get_tables_full('default_catalog', 'my_db')
      mock_qaf.assert_called_once_with(self.db, 'SHOW TABLES FROM `default_catalog`.`my_db`')
      assert result == [
        {'name': 'table1', 'type': 'Table', 'comment': ''},
        {'name': 'table2', 'type': 'Table', 'comment': ''},
      ]

  def test_get_tables_full_without_catalog(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=([['table1']], None)) as mock_qaf:
      result = self.assist.get_tables_full(None, 'my_db')
      mock_qaf.assert_called_once_with(self.db, 'SHOW TABLES FROM `my_db`')
      assert result == [{'name': 'table1', 'type': 'Table', 'comment': ''}]

  def test_get_columns_full(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch',
               return_value=([['id', 'int', 'primary key'], ['name', 'varchar', '']], None)) as mock_qaf:
      result = self.assist.get_columns_full('hive_catalog', 'my_db', 'my_table')
      mock_qaf.assert_called_once_with(
        self.db,
        "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_COMMENT FROM `hive_catalog`.information_schema.columns "
        "WHERE TABLE_SCHEMA='my_db' AND TABLE_NAME='my_table'"
      )
      assert result == [
        {'name': 'id', 'type': 'int', 'comment': 'primary key'},
        {'name': 'name', 'type': 'varchar', 'comment': ''},
      ]

  def test_get_columns_full_without_catalog(self):
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=([['id', 'int', '']], None)) as mock_qaf:
      result = self.assist.get_columns_full(None, 'my_db', 'my_table')
      mock_qaf.assert_called_once_with(
        self.db,
        "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_COMMENT FROM information_schema.columns "
        "WHERE TABLE_SCHEMA='my_db' AND TABLE_NAME='my_table'"
      )
      assert result == [{'name': 'id', 'type': 'int', 'comment': ''}]

  def test_get_sample_data(self):
    rows = [['1', 'Alice'], ['2', 'Bob']]
    description = [('id', 'int'), ('name', 'varchar')]
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=(rows, description)):
      result_rows, result_desc = self.assist.get_sample_data('default_catalog', 'my_db', 'my_table')
      assert result_rows == rows
      assert result_desc == description

  def test_get_sample_data_with_column(self):
    rows = [['1'], ['2']]
    description = [('id', 'int')]
    with patch('notebook.connectors.jdbc_starrocks.query_and_fetch', return_value=(rows, description)) as mock_qaf:
      self.assist.get_sample_data('default_catalog', 'my_db', 'my_table', column='id')
      mock_qaf.assert_called_once_with(self.db, 'SELECT id FROM `default_catalog`.`my_db`.`my_table` LIMIT 100')
