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

import os
import sys
import shutil
import tempfile
import unittest
import threading
from unittest.mock import MagicMock, patch

from py4j.protocol import Py4JNetworkError

import desktop.tests
import librdbms.conf
import librdbms.jdbc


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


class _FakeProcess(object):
  """A stand-in for the Popen of the gateway: poll tells whether the JVM has exited."""

  def __init__(self):
    self.poll_value = None

  def poll(self):
    return self.poll_value


class _StubGateway(object):
  """A stand-in for the py4j JavaGateway: launch_gateway records the call and hands back a stub."""

  launched = []
  made = []
  fail_first = False

  def __init__(self, tag):
    self.tag = tag
    self.shutdowns = 0
    self.java_process = _FakeProcess()
    self.jvm_error = False
    self.hold = None

  @classmethod
  def launch_gateway(cls, **kwargs):
    if cls.fail_first:
      cls.fail_first = False
      raise Py4JNetworkError('the launch of the gateway failed')
    cls.launched.append(kwargs)
    stub = cls('gw%d' % len(cls.launched))
    cls.made.append(stub)
    return stub

  @property
  def jvm(self):
    if self.jvm_error:
      raise Py4JNetworkError('the JVM of the gateway is gone')
    if self.hold is not None:
      self.hold()
    return MagicMock()

  def shutdown(self):
    self.shutdowns += 1


class _StubClasspath(object):
  """A stand-in for the DBPROXY_EXTRA_CLASSPATH config of the notebook."""

  value = ''

  @staticmethod
  def get():
    return _StubClasspath.value


class TestTheGatewayIsShared(unittest.TestCase):
  """The py4j gateway of one java binary is one per process, outlives its connectors, dies with the process and leaves when dead."""

  def setUp(self):
    _StubGateway.launched = []
    _StubGateway.made = []
    _StubGateway.fail_first = False
    _StubClasspath.value = ''
    self._java_patch = patch.object(librdbms.jdbc, 'JavaGateway', _StubGateway)
    self._classpath_patch = patch.object(librdbms.jdbc, 'DBPROXY_EXTRA_CLASSPATH', _StubClasspath)
    # the cache of gateways is the state of the module: every test starts with an empty one
    self._gateways_patch = patch.object(librdbms.jdbc, '_GATEWAYS', {})
    # the fallback appends to the environment of the process: every test keeps its own copy
    self._path_patch = patch.dict(os.environ, {'PATH': '/bin'})
    self._java_patch.start()
    self._classpath_patch.start()
    self._gateways_patch.start()
    self._path_patch.start()

  def tearDown(self):
    self._path_patch.stop()
    self._gateways_patch.stop()
    self._classpath_patch.stop()
    self._java_patch.stop()

  def _java_home(self, symlink_to=None):
    home = tempfile.mkdtemp(prefix='gw-leak-')
    os.makedirs(os.path.join(home, 'bin'))
    java = os.path.join(home, 'bin', 'java')
    if symlink_to:
      os.symlink(os.path.join(symlink_to, 'bin', 'java'), java)
    else:
      open(java, 'w').close()
    self.addCleanup(shutil.rmtree, home, True)
    return home

  def _jdbc(self, java_home=None):
    return librdbms.jdbc.Jdbc('org.example.Driver', 'jdbc:example://host/db', 'user', 'pass', java_home=java_home)

  def test_two_connectors_of_one_java_share_one_gateway(self):
    first = self._jdbc()
    second = self._jdbc()
    self.assertIs(first.gateway, second.gateway)
    self.assertEqual(1, len(_StubGateway.launched))

  def test_a_connector_of_another_java_gets_its_own_gateway(self):
    first = self._jdbc(java_home=self._java_home())
    second = self._jdbc(java_home=self._java_home())
    self.assertIsNot(first.gateway, second.gateway)
    self.assertEqual(2, len(_StubGateway.launched))

  def test_symlinked_paths_of_one_java_share_the_gateway(self):
    home = self._java_home()
    first = self._jdbc(java_home=home)
    second = self._jdbc(java_home=self._java_home(symlink_to=home))
    self.assertIs(first.gateway, second.gateway)
    self.assertEqual(1, len(_StubGateway.launched))

  def test_the_gateway_dies_with_the_process(self):
    self._jdbc()
    self.assertTrue(_StubGateway.launched[0]['die_on_exit'])

  def test_the_jvm_stderr_reaches_the_logs(self):
    """The JVM of the gateway writes its stderr to the stderr of the process instead of os.devnull,
    and its stdout is not redirected: py4j closes the stream of the stdout when the JVM exits."""
    with patch('sys.stderr', sys.__stderr__):  # the stream of the process, whatever the test capture did to sys.stderr
      self._jdbc()
      self.assertIs(sys.__stderr__, _StubGateway.launched[0]['redirect_stderr'])
      self.assertNotIn('redirect_stdout', _StubGateway.launched[0])

  def test_the_jvm_stderr_falls_back_when_the_stream_has_no_descriptor(self):
    """A stderr without a file descriptor is replaced by the real one, and by none when there is no real one."""
    class _NoDescriptor(object):
      def write(self, text):
        pass
    with patch('sys.stderr', _NoDescriptor()):
      self._jdbc()
      self.assertIs(sys.__stderr__, _StubGateway.launched[0]['redirect_stderr'])
    with patch('sys.stderr', _NoDescriptor()), patch('sys.__stderr__', _NoDescriptor()):
      self._jdbc(java_home=self._java_home())
      self.assertIsNone(_StubGateway.launched[1]['redirect_stderr'])

    class _NoNumber(object):
      def fileno(self):
        return -1
    with patch('sys.stderr', _NoNumber()):  # another java: the gateways of the first two are cached
      self._jdbc(java_home=self._java_home())
      self.assertIs(sys.__stderr__, _StubGateway.launched[2]['redirect_stderr'])

  def test_closing_a_connector_shuts_no_gateway_down(self):
    connector = self._jdbc()
    connector.connect()
    connector.close()
    self.assertIsNone(connector.conn)
    self.assertEqual(0, _StubGateway.made[0].shutdowns)
    third = self._jdbc()
    self.assertIs(_StubGateway.made[0], third.gateway)

  def test_an_evicted_connector_leaves_its_gateway_to_the_next(self):
    first = self._jdbc()
    del first
    second = self._jdbc()
    self.assertIs(_StubGateway.made[0], second.gateway)
    self.assertEqual(1, len(_StubGateway.launched))

  def test_a_dead_gateway_is_replaced(self):
    first = self._jdbc()
    first.gateway.java_process.poll_value = 1
    second = self._jdbc()
    self.assertIsNot(first.gateway, second.gateway)
    self.assertEqual(2, len(_StubGateway.launched))

  def test_a_failed_connect_evicts_the_gateway(self):
    first = self._jdbc()
    first.gateway.jvm_error = True
    self.assertRaises(Py4JNetworkError, first.connect)
    second = self._jdbc()
    self.assertIsNot(first.gateway, second.gateway)
    self.assertEqual(2, len(_StubGateway.launched))

  def test_a_connector_whose_gateway_died_connects_again(self):
    """The connector that lost its gateway answers its next connect on a fresh one."""
    first = self._jdbc()
    first.gateway.jvm_error = True
    self.assertRaises(Py4JNetworkError, first.connect)
    first.connect()
    self.assertIs(_StubGateway.made[1], first.gateway)
    self.assertEqual(2, len(_StubGateway.launched))

  def test_a_late_failure_of_an_old_gateway_keeps_the_new_one(self):
    """A connector that reports its dead gateway after a fresh one was launched evicts nothing."""
    first = self._jdbc()
    late = self._jdbc()
    first.gateway.jvm_error = True
    self.assertRaises(Py4JNetworkError, first.connect)
    fresh = self._jdbc()
    self.assertRaises(Py4JNetworkError, late.connect)
    fourth = self._jdbc()
    self.assertIs(fresh.gateway, fourth.gateway)
    self.assertEqual(2, len(_StubGateway.launched))

  def test_a_connector_with_an_open_connection_on_a_dead_gateway_reconnects(self):
    """The connector whose JVM died under its open connection connects again on a fresh gateway."""
    first = self._jdbc()
    first.connect()
    connection = first.conn
    first.gateway.java_process.poll_value = 1
    first.connect()
    self.assertIsNot(connection, first.conn)
    self.assertIs(_StubGateway.made[1], first.gateway)

  def test_the_connects_of_one_connector_wait_for_each_other(self):
    """A second connect of the same connector waits until the first one is over."""
    connector = self._jdbc()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def hold():
      calls.append(threading.current_thread().name)
      if len(calls) == 1:
        entered.set()
        release.wait(10)
    connector.gateway.hold = hold
    errors = []

    def attempt():
      try:
        connector.connect()
      except Exception as e:
        errors.append(e)
    first = threading.Thread(target=attempt)
    first.start()
    self.assertTrue(entered.wait(10))
    second = threading.Thread(target=attempt)
    second.start()
    second.join(0.5)
    overlapped = len(calls) > 1
    release.set()
    first.join(10)
    second.join(10)
    self.assertEqual([], errors)
    self.assertFalse(overlapped)
    self.assertEqual(2, len(calls))
    self.assertIsNotNone(connector.conn)
    self.assertEqual(1, len(_StubGateway.launched))

  def test_a_failed_launch_leaves_no_gateway_behind(self):
    _StubGateway.fail_first = True
    self.assertRaises(Py4JNetworkError, self._jdbc)
    second = self._jdbc()
    self.assertEqual(1, len(_StubGateway.launched))
    self.assertEqual([second.gateway], _StubGateway.made)

  def test_a_nonempty_classpath_reaches_the_launch(self):
    _StubClasspath.value = '/opt/dbproxy.jar'
    self._jdbc()
    self.assertTrue(_StubGateway.launched[0]['classpath'].startswith('/opt/dbproxy.jar'))

  def test_the_path_fallback_appends_itself_once(self):
    self._jdbc()
    self._jdbc()
    self.assertEqual(1, os.environ['PATH'].count('/usr/java/default/bin'))

  def test_the_path_fallback_tells_a_directory_from_its_prefix(self):
    """A directory that only starts with the fallback path does not count as the fallback itself."""
    os.environ['PATH'] = '/opt/x:/usr/java/default/bin-old'
    self._jdbc()
    self.assertIn('/usr/java/default/bin', os.environ['PATH'].split(':'))
