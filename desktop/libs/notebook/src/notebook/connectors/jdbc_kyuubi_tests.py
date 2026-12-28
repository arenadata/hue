#!/usr/bin/env python
# Licensed to Cloudera, Inc. under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  Cloudera, Inc. licenses this file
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

from unittest.mock import Mock, patch

import pytest
from django.test import TestCase

from desktop.lib.exceptions_renderable import PopupException
from notebook.connectors.base import QueryError
from notebook.connectors.jdbc_kyuubi import JdbcApiKyuubi

CONNECTOR_MODULE = 'notebook.connectors.jdbc_kyuubi.has_connectors'


class TestJdbcApiKyuubi(TestCase):

  def _make_api(self, perms, interpreter_type='kyuubi'):
    api = JdbcApiKyuubi.__new__(JdbcApiKyuubi)
    api.user = Mock()
    api.user.has_hue_permission.side_effect = lambda action, app: (app, action) in perms
    api.interpreter = {'type': interpreter_type, 'options': {}}
    return api

  def test_create_session_blocked_without_base_access(self):
    api = self._make_api(perms=set())

    with pytest.raises(PopupException) as exc:
      api.create_session()
    assert exc.value.error_code == 401

  def test_execute_blocked_without_base_access(self):
    """A worker without an entry logs in from the session: the permission of the interpreter guards that path too."""
    api = self._make_api(perms=set())
    api.options, api.db, api.java_home, api.row_limit = {}, None, None, 1000
    notebook = {'sessions': [{'type': 'kyuubi', 'properties': [{'name': 'password', 'value': 'pw-1'}]}]}
    with patch(CONNECTOR_MODULE, return_value=False), patch('notebook.connectors.jdbc.Jdbc') as jdbc:
      # the handler of execute wraps the refusal, the answer of the interface carries its message
      with pytest.raises(QueryError, match='Missing permission'):
        api.execute(notebook, {'type': 'kyuubi', 'statement': 'SELECT 1'})
      jdbc.assert_not_called()

  def test_create_session_blocked_without_engine_access(self):
    api = self._make_api(perms={('kyuubi', 'access')}, interpreter_type='kyuubi_spark3')

    with pytest.raises(PopupException) as exc:
      api.create_session()
    assert exc.value.error_code == 401

  def test_create_session_passes_with_engine_access(self):
    api = self._make_api(
      perms={('kyuubi', 'access'), ('kyuubi', 'access_spark3')},
      interpreter_type='kyuubi_spark3',
    )

    with patch('notebook.connectors.jdbc.JdbcApi.create_session', return_value={'id': 'ok'}) as parent_mock:
      result = api.create_session()

    assert result == {'id': 'ok'}
    parent_mock.assert_called_once()

  def test_create_session_base_type_skips_engine_check(self):
    api = self._make_api(perms={('kyuubi', 'access')}, interpreter_type='kyuubi')

    with patch('notebook.connectors.jdbc.JdbcApi.create_session', return_value={'id': 'ok'}):
      result = api.create_session()

    assert result == {'id': 'ok'}

  def test_create_session_skips_permission_check_in_connector_mode(self):
    # in connector mode has_connectors()=True, access is controlled at connector-discovery level
    # create_session must not raise even when the user has no kyuubi HuePermission
    api = self._make_api(perms=set(), interpreter_type='kyuubi_spark3')

    with patch(CONNECTOR_MODULE, return_value=True), \
         patch('notebook.connectors.jdbc.JdbcApi.create_session', return_value={'id': 'ok'}) as parent_mock:
      result = api.create_session()

    assert result == {'id': 'ok'}
    parent_mock.assert_called_once()
