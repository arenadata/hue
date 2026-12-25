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

from unittest.mock import MagicMock, patch

from django.test import TestCase

from desktop.lib.django_test_util import make_logged_in_client
from notebook.connectors.jdbc_starrocks import JdbcApiStarrocks, StarrocksAssist
from useradmin.models import User


class TestJdbcApiStarrocks(TestCase):

  @classmethod
  def setup_class(cls):
    cls.client = make_logged_in_client(username='hue_test', groupname='default', recreate=True, is_superuser=False)
    cls.user = User.objects.get(username='hue_test')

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

    # create_session is written in JdbcApi: the constructor there is patched as well.
    with patch('notebook.connectors.jdbc.Jdbc', return_value=candidate), \
         patch('notebook.connectors.jdbc.Jdbc', return_value=candidate):
      api = JdbcApiStarrocks(self.user, interpreter={'options': dict(options), 'name': 'starrocks_refused'})

      with pytest.raises(AuthenticationRequired):
        api.create_session(properties=[{'name': 'password', 'value': 'wrong'}])

    assert api.cache_key not in API_CACHE
    assert api.db is None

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

  def test_a_jdbc_of_the_form_is_dropped_when_the_settings_of_the_interpreter_change(self):
    # The Jdbc was built for the password of the form. It stays while the settings stay, and is
    # built again for a new address, driver, session parameter, Java or account, or a password of
    # the settings. Every case starts from the entry of the form.
    base = {'url': 'jdbc:mysql://starrocks:9030/', 'driver': 'com.mysql.cj.jdbc.Driver'}
    shape = {'name': 'sr_form_change', 'type': 'starrocks_form'}

    def api_with(**changed):
      return JdbcApiStarrocks(self.user, interpreter=dict(shape, options=dict(base, **changed)))

    # The constructor of the connector builds its Jdbc through the Jdbc of its own module.
    with patch('notebook.connectors.jdbc.Jdbc', side_effect=lambda *args, **kwargs: MagicMock(name='Jdbc')) as jdbc, \
         patch('notebook.connectors.jdbc.Jdbc', jdbc):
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
      # A password of the settings builds a Jdbc of the settings, in place of the entry of the form.
      assert api_with(password='set').db is not None
      assert jdbc.call_count == 2 and jdbc.call_args.args[3] == 'set'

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

  def test_a_close_that_fails_after_a_good_query_is_not_a_request_for_a_password(self):
    # The error of a close after a good query carries the words of a refused credential: the
    # editor shows it as an error of the query, not as the form for a password.
    import pytest

    from librdbms.jdbc import CleanupError
    from notebook.connectors.base import AuthenticationRequired, QueryError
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
