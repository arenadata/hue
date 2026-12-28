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

import unittest
from unittest.mock import Mock, patch

import pytest

import desktop.tests
import librdbms.conf
from librdbms.jdbc import Jdbc


class TestDatabasePasswordConfig(desktop.tests.BaseTestPasswordConfig):

  def setup_method(self):
    self.finish = librdbms.conf.DATABASES.set_for_testing({'test': {}})

  def teardown_method(self):
    self.finish()

  def get_config_password(self):
    return librdbms.conf.DATABASES['test'].PASSWORD

  def get_config_password_script(self):
    return librdbms.conf.DATABASES['test'].PASSWORD_SCRIPT

  def get_password(self):
    return librdbms.conf.get_database_password('test')


class TestJdbcGateway(unittest.TestCase):

  def test_shutdown_stops_the_gateway_of_the_connection(self):
    """The gateway of a connection that is not kept must not stay up: shutdown stops it."""
    with patch('librdbms.jdbc.JavaGateway.launch_gateway') as launch:
      db = Jdbc('org.example.Driver', 'jdbc:example://db/', 'user', 'pw')
      db.shutdown()
      launch.return_value.shutdown.assert_called_once()

  def test_shutdown_stops_the_gateway_when_the_close_fails(self):
    """A connection that cannot be closed must not keep its gateway up."""
    with patch('librdbms.jdbc.JavaGateway.launch_gateway') as launch:
      db = Jdbc('org.example.Driver', 'jdbc:example://db/', 'user', 'pw')
      db.close = Mock(side_effect=Exception('broken connection'))
      with pytest.raises(Exception):
        db.shutdown()
      launch.return_value.shutdown.assert_called_once()
