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

from unittest.mock import MagicMock, Mock, patch

import pytest
from django.test import TestCase

from desktop.lib.django_test_util import make_logged_in_client
from notebook.connectors.base import AuthenticationRequired, patch_snippet_for_connector
from notebook.connectors.jdbc import API_CACHE, JdbcApi
from useradmin.models import User


def _session(properties, session_type='mysql'):
  return {'sessions': [{'type': session_type, 'id': None, 'properties': properties}]}


def _snippet(snippet_type='mysql', **extra):
  snippet = {'type': snippet_type, 'statement': 'SELECT 1'}
  snippet.update(extra)
  return snippet


def _typed(password):
  return [{'name': 'user', 'value': 'whoever'}, {'name': 'password', 'value': password}]


class TestJdbcApiForm(TestCase):
  """The password of the form travels in the session of the request: a worker without an entry takes it."""

  def setUp(self):
    make_logged_in_client(username='hue_test', groupname='default', recreate=True, is_superuser=False)
    self.user = User.objects.get(username='hue_test')
    cache = patch.dict(API_CACHE, clear=True)
    cache.start()
    self.addCleanup(cache.stop)
    self.interpreter = {'name': 'mysql', 'options': {'url': 'jdbc:mysql://db:3306/', 'driver': 'com.mysql.cj.jdbc.Driver'}}
    jdbc = patch('notebook.connectors.jdbc.Jdbc')
    self.Jdbc = jdbc.start()
    self.addCleanup(jdbc.stop)
    self.Jdbc.return_value.test_connection.return_value = True
    fetch = patch('notebook.connectors.jdbc.query_and_fetch', return_value=([[1]], [('1', 'BIGINT')]))
    self.query_and_fetch = fetch.start()
    self.addCleanup(fetch.stop)

  def test_a_cold_cache_takes_the_password_of_the_session(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    api.execute(_session(_typed('pw-1')), _snippet())
    self.Jdbc.assert_called_once_with('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://db:3306/', 'hue_test', 'pw-1',
                                      impersonation_property=None, impersonation_user='hue_test', java_home=None)
    assert API_CACHE[api.cache_key] is self.Jdbc.return_value
    self.Jdbc.return_value.shutdown.assert_not_called()
    self.query_and_fetch.assert_called_once_with(self.Jdbc.return_value, 'SELECT 1', api.row_limit)

  def test_a_wrong_password_is_refused_and_nothing_is_kept(self):
    self.Jdbc.return_value.test_connection.side_effect = Exception('Access denied for user')
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(AuthenticationRequired):
      api.execute(_session(_typed('wrong')), _snippet())
    assert API_CACHE == {}
    self.query_and_fetch.assert_not_called()
    self.Jdbc.return_value.shutdown.assert_called_once()

  def test_a_shutdown_that_fails_does_not_hide_the_refusal(self):
    """The gateway of a refused connection cannot always be stopped: the refusal still comes out."""
    self.Jdbc.return_value.test_connection.side_effect = Exception('Access denied for user')
    self.Jdbc.return_value.shutdown.side_effect = Exception('gateway gone')
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(AuthenticationRequired):
      api.execute(_session(_typed('wrong')), _snippet())
    assert API_CACHE == {}

  def test_a_session_without_a_password_asks_for_the_form(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    for properties in ([{'name': 'user', 'value': 'hue_test'}], {'user': 'hue_test'}):
      with pytest.raises(AuthenticationRequired):
        api.execute(_session(properties), _snippet())
    self.Jdbc.assert_not_called()

  def test_a_property_item_without_a_name_or_a_value_asks_for_the_form(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(AuthenticationRequired):
      api.execute(_session([{'value': 'pw-1'}, {'name': 'password'}]), _snippet())
    self.Jdbc.assert_not_called()

  def test_a_session_of_another_type_lends_no_password(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(AuthenticationRequired):
      api.execute(_session(_typed('pw-1'), session_type='postgresql'), _snippet())
    self.Jdbc.assert_not_called()

  def test_a_warm_cache_ignores_the_session(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    api.db = MagicMock()
    api.execute(_session(_typed('pw-1')), _snippet())
    self.Jdbc.assert_not_called()
    self.query_and_fetch.assert_called_once_with(api.db, 'SELECT 1', api.row_limit)

  def test_a_refused_session_password_is_asked_for_again_on_the_next_execute(self):
    refused, taken = MagicMock(test_connection=Mock(side_effect=Exception('Access denied for user'))), MagicMock()
    taken.test_connection.return_value = True
    self.Jdbc.side_effect = [refused, taken]
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(AuthenticationRequired):
      api.execute(_session(_typed('wrong')), _snippet())
    refused.shutdown.assert_called_once()
    api.execute(_session(_typed('pw-1')), _snippet())
    assert [call[0][3] for call in self.Jdbc.call_args_list] == ['wrong', 'pw-1']
    assert API_CACHE[api.cache_key] is taken
    taken.shutdown.assert_not_called()

  def test_a_renamed_snippet_matches_its_session_by_its_effective_type(self):
    """get_api renames a snippet to the type of its connector before the connector sees it."""
    api = JdbcApi(self.user, interpreter=self.interpreter)
    notebook = {'sessions': [{'type': 'mysql', 'id': None, 'properties': _typed('other')},
                             {'type': 'mysql2', 'id': None, 'properties': _typed('pw-1')}]}
    snippet = _snippet('mysql', connector={'type': 'mysql2'})
    patch_snippet_for_connector(snippet)
    api.execute(notebook, snippet)
    assert snippet['type'] == 'mysql2'
    assert self.Jdbc.call_args[0][3] == 'pw-1'

  def test_create_session_keeps_the_jdbc_only_after_its_check(self):
    self.Jdbc.return_value.test_connection.side_effect = Exception('Access denied for user')
    api = JdbcApi(self.user, interpreter=self.interpreter)
    with pytest.raises(Exception):
      api.create_session('mysql', [{'name': 'password', 'value': 'wrong'}])
    assert API_CACHE == {}
    self.Jdbc.return_value.shutdown.assert_called_once()
    assert api.db is None

  def test_create_session_keeps_the_jdbc_of_the_form(self):
    api = JdbcApi(self.user, interpreter=self.interpreter)
    props = api.create_session('mysql', [{'name': 'user', 'value': 'whoever'}, {'name': 'password', 'value': 'pw-1'}])
    assert API_CACHE[api.cache_key] is self.Jdbc.return_value
    assert self.Jdbc.call_args[0][2] == 'hue_test'
    assert props['properties'] == {'user': 'hue_test'}
