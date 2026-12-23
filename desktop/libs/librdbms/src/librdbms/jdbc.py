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
import logging
import threading
from builtins import object, range

from desktop.lib.i18n import force_unicode, smart_str
from notebook.conf import DBPROXY_EXTRA_CLASSPATH
from notebook.connectors.base import AuthenticationRequired

LOG = logging.getLogger()

try:
  from py4j.java_gateway import JavaGateway, JavaObject
  from py4j.protocol import Py4JNetworkError
except Exception:
  LOG.warning('Failed to import py4j')

# The gateway JVM of one java binary is one per process: the connectors of the interface share it,
# the ones replaced or evicted leave it to the next connection, and die_on_exit ends it with the
# process. Before, every Jdbc launched a JVM of its own and nothing shut one down, so the JVMs of
# the replaced and invalidated connectors outlived their owners for the life of the worker.
_GATEWAYS = {}
_GATEWAY_LOCK = threading.Lock()
_DEFAULT_JAVA_BIN = '/usr/java/default/bin'


def _is_dead(gateway):
  """Whether the JVM behind the gateway has exited, when the py4j of the image tells it."""
  process = getattr(gateway, 'java_process', None)
  return process is not None and process.poll() is not None


def _gateway_stderr():
  """The stream the JVM writes its stderr to: the stderr of the process, or the real one when the
  stderr was replaced by a stream without a file descriptor (a test capture, a console), or none
  (py4j sends it to os.devnull) when neither has one: the launch must not fail on it."""
  for stream in (sys.stderr, sys.__stderr__):
    try:
      descriptor = stream.fileno() if stream is not None else None
      if isinstance(descriptor, int) and descriptor >= 0:
        return stream
    except (AttributeError, OSError, ValueError, TypeError):
      continue
  return None


def _gateway_for(java_path):
  """The shared gateway launched with the java binary at java_path, launched on the first call and
  relaunched when its JVM has died."""
  with _GATEWAY_LOCK:
    gateway = _GATEWAYS.get(java_path)
    if gateway is not None and _is_dead(gateway):
      gateway = None
    if gateway is None:
      if java_path is None and _DEFAULT_JAVA_BIN not in os.environ['PATH'].split(os.pathsep):
        os.environ['PATH'] += ':' + _DEFAULT_JAVA_BIN  # TODO: more generic
      classpath = os.environ.get('CLASSPATH', '')
      if DBPROXY_EXTRA_CLASSPATH.get():
        classpath = '%s:%s' % (DBPROXY_EXTRA_CLASSPATH.get(), classpath)
      # The JVM writes its stderr to the stderr of the process: a launch or a driver failure must
      # be seen, py4j sends it to os.devnull by default. stdout is left alone on purpose: py4j
      # closes the stream it redirects the stdout to when the JVM exits, and the stream of the
      # process (the access log of gunicorn writes there) must survive the death of a gateway.
      gateway = _GATEWAYS[java_path] = JavaGateway.launch_gateway(
          classpath=classpath, java_path=java_path, die_on_exit=True, redirect_stderr=_gateway_stderr())
    return gateway


def _forget_gateway(java_path, gateway):
  """Drops the gateway of the java binary when it still is the given one: a connect that lost the
  JVM asks for a fresh one, a late failure of an older gateway leaves a fresher launch alone."""
  with _GATEWAY_LOCK:
    if _GATEWAYS.get(java_path) is gateway:
      del _GATEWAYS[java_path]


def query_and_fetch(db, statement, n=None):
  data = None
  try:
    db.connect()
    curs = db.cursor()

    try:
      if curs.execute(statement):
        data = curs.fetchmany(n)
      meta = curs.description
      return data, meta
    finally:
      curs.close()
  except Exception as e:
    message = force_unicode(smart_str(e))
    if 'Access denied' in message:
      raise AuthenticationRequired()
    raise
  finally:
    db.close()


class Jdbc(object):

  def __init__(self, driver_name, url, username, password, impersonation_property=None, impersonation_user=None, java_home=None):
    if 'py4j' not in sys.modules:
      raise Exception('Required py4j module is not imported.')

    java_path = None
    if java_home:
      candidate = os.path.realpath(os.path.join(java_home, 'bin', 'java'))
      if os.path.isfile(candidate):
        java_path = candidate
      else:
        LOG.warning("Configured java_home '%s' has no bin/java; falling back to default java", java_home)

    self._java_path = java_path
    self.gateway = _gateway_for(java_path)
    # The API cache hands one connector to every request of its user: the gateway and the
    # connection change under it, one connect or close at a time.
    self._lock = threading.Lock()

    self.jdbc_driver = driver_name
    self.db_url = url
    self.username = username
    self.password = password

    if impersonation_property and impersonation_user:
      self.db_url += ";{}={};".format(impersonation_property, impersonation_user)

    self.conn = None

  def test_connection(self, throw_exception=True):
    try:
      self.connect()
      return True
    except Exception as e:
      message = force_unicode(smart_str(e))
      if throw_exception:
        if 'Access denied' in message:
          raise AuthenticationRequired()
        raise
      else:
        return False
    finally:
      self.close()

  def connect(self):
    with self._lock:
      if _is_dead(self.gateway):
        # The JVM died under the open connection of this connector: the connection went with it.
        self.conn = None
        self.gateway = None
      if self.conn is None:
        if self.gateway is None:
          self.gateway = _gateway_for(self._java_path)
        try:
          self.gateway.jvm.Class.forName(self.jdbc_driver)
          self.conn = self.gateway.jvm.java.sql.DriverManager.getConnection(self.db_url, self.username, self.password)
        except Py4JNetworkError:
          # The JVM behind the shared gateway is gone or is not answering: the map and this connector
          # (the API cache holds it for the user) forget it, the next connect launches a fresh one.
          _forget_gateway(self._java_path, self.gateway)
          self.gateway = None
          raise

  def cursor(self):
    return Cursor(self.conn)

  def close(self):
    with self._lock:
      if self.conn is not None:
        self.conn.close()
        self.conn = None


class Cursor(object):
  """Similar to DB-API 2.0 Cursor interface"""

  def __init__(self, conn):
    self.conn = conn
    self.stmt = None
    self.rs = None
    self._meta = None

  def execute(self, statement):
    self.stmt = self.conn.createStatement()
    has_rs = self.stmt.execute(statement)

    if has_rs:
      self.rs = self.stmt.getResultSet()
      self._meta = self.rs.getMetaData()
    else:
      self._meta = self.stmt.getUpdateCount()

    return has_rs

  def fetchmany(self, n=None):
    res = []

    while self.rs.next() and (n is None or n > 0):
      row = []
      for c in range(self._meta.getColumnCount()):
        cell = self.rs.getObject(c + 1)

        if isinstance(cell, JavaObject):
          cell = str(cell)  # DATETIME
        row.append(cell)

      res.append(row)
      if n is not None:
        n -= 1

    return res

  def fetchall(self, n=None):
    return self.fetchmany()

  @property
  def description(self):
    if not self.rs:
      return self._meta
    else:
      return [[
        self._meta.getColumnName(i),
        self._meta.getColumnTypeName(i) + '_TYPE',
        self._meta.getColumnDisplaySize(i),
        self._meta.getColumnDisplaySize(i),
        self._meta.getPrecision(i),
        self._meta.getScale(i),
        self._meta.isNullable(i),
      ] for i in range(1, self._meta.getColumnCount() + 1)]

  def close(self):
    self._meta = None

    if self.rs is not None:
      self.rs.close()
      self.rs = None

    if self.stmt is not None:
      self.stmt.close()
      self.stmt = None
