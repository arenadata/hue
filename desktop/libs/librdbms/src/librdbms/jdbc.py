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
import re
import sys
import logging
from builtins import object, range
from contextlib import contextmanager
from urllib.parse import parse_qsl, quote, unquote

from desktop.lib.i18n import force_unicode, smart_str
from librdbms.conf import SSL
from notebook.conf import DBPROXY_EXTRA_CLASSPATH
from notebook.connectors.base import AuthenticationRequired

LOG = logging.getLogger()

try:
  from py4j.java_gateway import JavaGateway, JavaObject
except Exception:
  LOG.warning('Failed to import py4j')

# The URL grammars the ssl parameters are written for. The session variables of the Hive2
# family are joined with ';', and the driver decodes the path of the URL before it splits them,
# so their values travel percent-encoded and a semicolon cannot travel at all. The query of the
# MySQL protocol is joined with '&' and its two drivers read it differently: the MySQL driver
# decodes the values, the MariaDB driver takes them as they are and knows no fragment. A URL of
# another driver is handed over as it is: its TLS travels in its own parameters.
JDBC_SSL_HIVE2_PREFIXES = ('jdbc:hive2://', 'jdbc:kyuubi://', 'jdbc:impala://')
JDBC_SSL_MYSQL_PREFIX = 'jdbc:mysql://'
JDBC_SSL_MARIADB_PREFIX = 'jdbc:mariadb://'
_SSL_PASSWORD_WARNED = [False]
# The value of the password runs to the next ampersand, a blank or the end: the longest run a
# driver of the three families puts there, so the mask never stops inside a value.


def _key_of_the_mask(key):
  """The key as a driver may echo it: every letter plain or percent-encoded."""
  def encoded(code):
    digits = '%%%02X' % code
    return ''.join(c if c.isdigit() or c == '%' else '[%s%s]' % (c, c.lower()) for c in digits)

  letters = []
  for char in key:
    # The key is read in any case, and a driver may encode the letter from either case.
    letters.append('%s|%s|%s' % (char, encoded(ord(char.upper())), encoded(ord(char.lower()))))
  return ''.join('(?:%s)' % letter for letter in letters)


_SSL_SECRET_RE = re.compile(
    r'(%s)=[^&\s]*|(%s)=[^;&\s#]*' % (_key_of_the_mask('trustStorePassword'), _key_of_the_mask('trustCertificateKeyStorePassword')),
    re.IGNORECASE
)
# The keys of a URL that mean the TLS of this driver is configured there: a URL that names one
# of them is not touched.
_HIVE2_SSL_KEYS = ('ssl', 'ssltruststore', 'truststorepassword')
# requireSSL and verifyServerCertificate are the legacy pair of Connector/J: a sslMode written
# beside them makes the driver ignore them.
_MYSQL_SSL_KEYS = (
    'sslmode', 'usessl', 'requiressl', 'verifyservercertificate',
    'trustcertificatekeystoreurl', 'trustcertificatekeystorepassword',
)
# The driver takes the names of the MySQL driver as aliases of trustStore and its password.
_MARIADB_SSL_KEYS = (
    'sslmode', 'usessl', 'serversslcert', 'truststore', 'truststorepassword',
    'trustcertificatekeystoreurl', 'trustcertificatekeystorepassword',
)
_HIVE2_FORBIDDEN_RE = re.compile(r'[;\s]')
_MARIADB_FORBIDDEN_RE = re.compile(r'[&\s]')
_HIVE2_AUTHORITY_END = '/;?#'


def mask_ssl_secrets(message):
  """A driver that echoes its connection URL would carry the password of the truststore of
  the deployment with it."""
  # The key stays as the driver wrote it, the value goes.
  return _SSL_SECRET_RE.sub(lambda m: m.group(0)[:m.group(0).index('=')] + '=***', message)


class _MaskTheTruststorePassword(logging.Filter):
  """py4j logs every command it sends at DEBUG, the URL of a connection with the password of
  the truststore among them: the record is masked before a handler sees it."""

  def filter(self, record):
    message = record.getMessage()
    masked = mask_ssl_secrets(message)
    if masked != message:
      record.msg = masked
      record.args = ()
    return True


# A filter of a logger sees the records of that logger only, and py4j logs on this one.
logging.getLogger('py4j.java_gateway').addFilter(_MaskTheTruststorePassword())


def _warn_password_without_truststore():
  if not _SSL_PASSWORD_WARNED[0]:
    _SSL_PASSWORD_WARNED[0] = True
    LOG.warning(
        'The JDBC truststore password is set, but cacerts of [librdbms] [[ssl]] is empty: '
        'the password is not used, the truststore of the JVM verifies the engines.'
    )


def _hive2_has_ssl(session):
  # The driver decodes the path before it splits the session variables: so does the look.
  return any(part.split('=', 1)[0].strip().lower() in _HIVE2_SSL_KEYS for part in unquote(session).split(';')[1:])


def _mariadb_has_ssl(query):
  # The driver decodes nothing and keeps a blank in the name of a key: the key is read as written.
  return any(part.partition('=')[0].lower() in _MARIADB_SSL_KEYS for part in query.split('&'))


def _check_hive2_value(value, what):
  if _HIVE2_FORBIDDEN_RE.search(value):
    # The password is not named in the error.
    raise ValueError(
        'The %s of [librdbms] [[ssl]] carries a semicolon or whitespace, and %s of the hive2 family '
        'cannot carry it: the driver decodes the value before it splits the session variables, so '
        'the URL of the engine is not built'
        % (what, 'sslTrustStore' if what == 'cacerts' else 'trustStorePassword')
    )


def _check_mariadb_value(value, what):
  if _MARIADB_FORBIDDEN_RE.search(value):
    # The password is not named in the error.
    raise ValueError(
        'The %s of [librdbms] [[ssl]] carries an ampersand or whitespace, and %s of the MariaDB driver '
        'cannot carry it: the driver takes the value as it is written, so the URL of the engine is '
        'not built' % (what, 'trustStore' if what == 'cacerts' else 'trustStorePassword')
    )


def _hive2_params(cacerts, password):
  params = ';ssl=true'
  if cacerts:
    _check_hive2_value(cacerts, 'cacerts')
    params += ';sslTrustStore=%s' % quote(cacerts, safe='/')
    if password:
      _check_hive2_value(password, 'password')
      params += ';trustStorePassword=%s' % quote(password, safe='')
  return params


def _hive2_with_path(session):
  """The session part of a hive2 URL with a path: a session variable written right after the
  authority lands in the authority, and the driver refuses the URL."""
  prefix_end = session.index('//') + 2
  end = len(session)
  for mark in _HIVE2_AUTHORITY_END:
    at = session.find(mark, prefix_end)
    if at >= 0:
      end = min(end, at)
  if end < len(session) and session[end] == '/':
    return session
  return session[:end] + '/' + session[end:]


def _mysql_params(cacerts, password):
  params = 'sslMode=VERIFY_CA'
  if cacerts:
    params += '&trustCertificateKeyStoreUrl=file:%s' % quote(cacerts)
    if password:
      params += '&trustCertificateKeyStorePassword=%s' % quote(password, safe='')
  return params


def _mariadb_params(cacerts, password):
  params = 'sslMode=VERIFY_CA'
  if cacerts:
    _check_mariadb_value(cacerts, 'cacerts')
    params += '&trustStore=%s' % cacerts
    if password:
      _check_mariadb_value(password, 'password')
      params += '&trustStorePassword=%s' % password
  return params


def _ssl_url_hive2(url):
  cut = min((p for p in (url.find('?'), url.find('#')) if p >= 0), default=len(url))
  session, tail = url[:cut], url[cut:]
  if _hive2_has_ssl(session):
    return url
  return _hive2_with_path(session) + _hive2_params(*_truststore()) + tail


def _ssl_url_mysql(url):
  query_start = url.find('?')
  fragment_start = url.find('#')
  if query_start >= 0 and fragment_start >= 0 and query_start > fragment_start:
    # A fragment before the query is not a grammar the driver speaks: its query would not be
    # read, and the TLS would be lost in silence.
    raise ValueError(
        'The URL of the engine puts a fragment before its query, and the MySQL driver does not '
        'read it: the ssl parameters of [librdbms] [[ssl]] are not written and the URL of the '
        'engine is not built'
    )
  query_end = fragment_start if fragment_start >= 0 else len(url)
  query = url[query_start + 1:query_end] if query_start >= 0 else ''
  if any(key.lower() in _MYSQL_SSL_KEYS for key, _ in parse_qsl(query, keep_blank_values=True)):
    return url
  params = _mysql_params(*_truststore())
  if query_start < 0:
    at = fragment_start if fragment_start >= 0 else len(url)
    return url[:at] + '?' + params + url[at:]
  return url[:query_start + 1] + (query + '&' if query else '') + params + url[query_end:]


def _ssl_url_mariadb(url):
  # Everything after the first '?' is the query, to the end of the URL: the driver knows no
  # fragment, and it decodes nothing.
  query_start = url.find('?')
  query = url[query_start + 1:] if query_start >= 0 else ''
  if _mariadb_has_ssl(query):
    return url
  params = _mariadb_params(*_truststore())
  if query_start < 0:
    return url + '?' + params
  return url + ('&' if query else '') + params


def _query_separator(url):
  """What joins one more parameter to the query of a URL of the MySQL protocol."""
  query_start = url.find('?')
  if query_start < 0:
    return '?'
  # An empty query, a `?` and nothing after it, needs no ampersand. A `?` of a value does
  # not count: the MariaDB driver passes a value as it is written.
  return '' if query_start == len(url) - 1 else '&'


def _with_impersonation(url, impersonation_property, impersonation_user):
  """The URL with the impersonation of the user appended in the grammar of its driver."""
  session_variable = ';{}={};'.format(impersonation_property, impersonation_user)
  if url.startswith(JDBC_SSL_HIVE2_PREFIXES):
    cut = min((p for p in (url.find('?'), url.find('#')) if p >= 0), default=len(url))
    return url[:cut] + session_variable + url[cut:]
  if url.startswith(JDBC_SSL_MYSQL_PREFIX):
    cut = url.find('#')
    cut = len(url) if cut < 0 else cut
    param = '{}={}'.format(impersonation_property, quote(impersonation_user, safe=''))
    return url[:cut] + _query_separator(url[:cut]) + param + url[cut:]
  if url.startswith(JDBC_SSL_MARIADB_PREFIX):
    # The driver decodes nothing: an ampersand in the name would be one more parameter, and a
    # blank would cut the mask. The name is not repeated in the error.
    if _MARIADB_FORBIDDEN_RE.search(impersonation_user):
      raise ValueError(
          'The name of the user carries an ampersand or whitespace, and the impersonation parameter of '
          'the MariaDB driver cannot carry it: the URL of the engine is not built'
      )
    return url + _query_separator(url) + '{}={}'.format(impersonation_property, impersonation_user)
  # Any other driver keeps what the interface always wrote.
  return url + session_variable


def _close_quietly(conn, message):
  # Nothing in flight depends on it: an error of the close, an interrupt included, is logged.
  try:
    conn.close()
  except BaseException:
    LOG.warning(message)


class CleanupError(Exception):
  """A connection or a cursor of an operation that answered could not be closed. Not a refusal
  of a credential, whatever words the driver uses: the error is shown as it is."""


def _raise_masked(error, cls=Exception):
  """A driver that echoes its URL carries the truststore password of the deployment with it:
  the message is masked, and the original exception survives when nothing was masked (the TLS
  section is off)."""
  message = force_unicode(smart_str(error))
  masked = mask_ssl_secrets(message)
  if masked == message:
    if cls is Exception:
      raise error
    raise cls(masked).with_traceback(sys.exc_info()[2]) from None
  # Raised inside the handler of the error of the driver: `from None` keeps the error, with its
  # plaintext, out of the chain a traceback printer prints.
  raise cls(masked).with_traceback(sys.exc_info()[2]) from None


def _close(resource):
  """A connection or a cursor closed after an operation that answered. The error of the close is
  masked as the errors of the driver are, and is a `CleanupError`: the operation did answer."""
  try:
    resource.close()
  except Exception as e:
    _raise_masked(e, CleanupError)


def _truststore():
  """The truststore and its password of the section, the password dropped with a warning when
  it has no truststore to open."""
  cacerts = SSL.CACERTS.get()
  password = SSL.PASSWORD.get()
  if password and not cacerts:
    _warn_password_without_truststore()
    password = ''
  return cacerts, password


def ssl_url(url):
  """The URL with the ssl parameters of [librdbms] [[ssl]] appended, when the section is
  enabled and the URL carries no ssl parameters of its own. A URL of another driver, and one
  that opts out, is returned as it is. Raises ValueError when the section holds a value the
  grammar of the driver cannot carry."""
  if not SSL.ENABLED.get():
    return url
  if url.startswith(JDBC_SSL_HIVE2_PREFIXES):
    return _ssl_url_hive2(url)
  if url.startswith(JDBC_SSL_MYSQL_PREFIX):
    return _ssl_url_mysql(url)
  if url.startswith(JDBC_SSL_MARIADB_PREFIX):
    return _ssl_url_mariadb(url)
  return url


def query_and_fetch(db, statement, n=None):
  data = None
  try:
    # A connection for this operation alone, closed with it: two operations of one user never
    # share one, and none closes the connection of another.
    with db.connection() as conn:
      curs = Cursor(conn)

      try:
        if curs.execute(statement):
          data = curs.fetchmany(n)
        meta = curs.description
      except BaseException:
        # The query is failing: its error is the one to raise, and the error of a close that
        # fails too, an interrupt included, neither replaces it nor is chained to it.
        _close_quietly(curs, 'A statement could not be closed after a failed query')
        raise
      # The query answered: a close that fails now is a `CleanupError`, never a request for a
      # password, whatever words the driver uses.
      _close(curs)
      return data, meta
  except Exception as e:
    message = force_unicode(smart_str(e))
    masked = mask_ssl_secrets(message)
    if 'Access denied' in masked and not getattr(db, 'kerberos', False) and not isinstance(e, CleanupError):
      # Not for a Kerberos engine: its refusal is a missing right, and a password would not help.
      # Raised inside the handler of the error of the driver: without `from None` the error,
      # with its plaintext, is chained to this one and a traceback printer prints the chain.
      raise AuthenticationRequired() from None
    if masked != message:
      raise Exception(masked).with_traceback(sys.exc_info()[2]) from None
    raise


class Jdbc(object):

  def __init__(self, driver_name, url, username, password, impersonation_property=None, impersonation_user=None, java_home=None,
               kerberos=False, session_user=None):
    """`kerberos`: the engine authenticates by Kerberos. The MariaDB driver reads the ticket
    from the cache of the user of Hue, no password is sent, and `username` is the account of
    Hue on the engine. The engine names its own service in the auth switch. `session_user`:
    right after the connection the session is switched to that user (EXECUTE AS of StarRocks)
    and stays so."""
    if session_user and ("'" in session_user or '\\' in session_user):
      raise ValueError('The user of the session carries a quote or a backslash: the session is not switched')
    if session_user is not None and not session_user:
      # The switch is on and nobody is named: the session would silently stay on the account
      # of Hue.
      raise ValueError('The switch of the session names no user: the connection is not opened')
    if kerberos and session_user is None:
      # Said once per Jdbc, not once per connection: every query of this interpreter runs
      # under one account, whoever is logged in.
      LOG.warning('The switch of the session is off for a JDBC interpreter: every query of it runs under the account of Hue')
    if 'py4j' not in sys.modules:
      raise Exception('Required py4j module is not imported.')

    # Built and checked before the JVM starts: a value the section cannot carry raises here and
    # leaves no gateway behind.
    self.db_url = ssl_url(url)
    if impersonation_property and impersonation_user:
      self.db_url = _with_impersonation(self.db_url, impersonation_property, impersonation_user)

    java_path = None
    if java_home:
      candidate = os.path.join(java_home, 'bin', 'java')
      if os.path.isfile(candidate):
        java_path = candidate
      else:
        LOG.warning("Configured java_home '%s' has no bin/java; falling back to default java", java_home)

    if java_path is None:
      os.environ["PATH"] = os.environ["PATH"] + ':/usr/java/default/bin'  # TODO: more generic

    classpath = os.environ.get('CLASSPATH', '')
    if DBPROXY_EXTRA_CLASSPATH.get():
      classpath = '%s:%s' % (DBPROXY_EXTRA_CLASSPATH.get(), classpath)

    self.gateway = JavaGateway.launch_gateway(classpath=classpath, java_path=java_path)

    self.jdbc_driver = driver_name
    self.kerberos = kerberos
    self.session_user = session_user
    self.username = username
    self.password = password

    self.conn = None

  def test_connection(self, throw_exception=True):
    """The probe of a credential: does the engine open a connection? Only a connection that
    does not open is a refused credential. A connection that opens and does not close is
    another error, and goes on whatever `throw_exception` says."""
    try:
      conn = self._open_connection()
    except Exception as e:
      message = force_unicode(smart_str(e))
      masked = mask_ssl_secrets(message)
      if throw_exception:
        if 'Access denied' in masked and not self.kerberos:
          # A Kerberos engine sends no password: an access denied is a right the ticket of Hue
          # lacks, and the error passes as it is. Raised inside the handler of the error of the
          # driver: `from None` keeps the error, with its plaintext, out of the chain.
          raise AuthenticationRequired() from None
        if masked != message:
          raise Exception(masked).with_traceback(sys.exc_info()[2]) from None
        raise
      else:
        return False
    # A connection for the probe alone: closed with the probe, and nothing else.
    _close(conn)
    return True

  def _open_connection(self):
    """A connection of this Jdbc, opened now and owned by the caller: the login, and for a
    Kerberos engine with a session user the switch of the session, on the connection alone."""
    try:
      self.gateway.jvm.Class.forName(self.jdbc_driver)
      if self.kerberos:
        # The engine names its user by the account of Hue and checks the ticket: no password is
        # sent.
        conn = self.gateway.jvm.java.sql.DriverManager.getConnection(self.db_url, self.username or '', None)
      else:
        conn = self.gateway.jvm.java.sql.DriverManager.getConnection(self.db_url, self.username, self.password)
    except Exception as e:
      _raise_masked(e)
    if self.session_user:
      statement = None
      switch_error = None
      try:
        statement = conn.createStatement()
        statement.execute("EXECUTE AS '%s'@'%%' WITH NO REVERT" % self.session_user)
      except BaseException as e:
        # An interrupt too: what was opened is closed before it goes on.
        switch_error = e
      if switch_error is not None:
        # The switch failed: what it opened is closed, and neither an error nor an interrupt of
        # those closes takes the place of the error of the switch.
        if statement is not None:
          _close_quietly(statement, 'A statement of a connection could not be closed after a failed EXECUTE AS')
        _close_quietly(conn, 'A connection could not be closed after a failed EXECUTE AS')
        if isinstance(switch_error, Exception):
          try:
            raise switch_error
          except Exception:
            _raise_masked(switch_error)
        raise switch_error
      # The switch succeeded. The close of its statement never replaces an error in flight (there
      # is none), and an interrupt goes on, the connection closed before it does.
      try:
        statement.close()
      except Exception:
        LOG.warning('A statement of a connection could not be closed after EXECUTE AS')
      except BaseException:
        _close_quietly(conn, 'A connection could not be closed after an interrupted EXECUTE AS')
        raise
    return conn

  @contextmanager
  def connection(self):
    """A connection for one operation, closed with it. The connectors cache the Jdbc for the
    credentials and the gateway it holds, never for a connection."""
    conn = self._open_connection()
    try:
      yield conn
    except BaseException:
      # An error is in flight, the error of the operation or the `CleanupError` of its cursor:
      # that one is raised, and the error of a close that fails too, an interrupt included,
      # neither replaces it nor is chained to it. So an interrupt of the close of the connection
      # does not take the place of a `CleanupError` of the cursor: unlike the two closes of one
      # cursor, these are two cleanups of two resources, and the first error is already the
      # answer to the caller.
      _close_quietly(conn, 'A connection could not be closed after an operation that did not finish cleanly')
      raise
    _close(conn)

  def connect(self):
    # A connection for the callers that hold one: opened and owned by `self.conn` alone.
    if self.conn is None:
      self.conn = self._open_connection()

  def cursor(self):
    return Cursor(self.conn)

  def close(self):
    if self.conn is not None:
      try:
        self.conn.close()
      except Exception as e:
        _raise_masked(e)
      finally:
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

    # Both are closed whatever the other does: the first error is the one raised, and an
    # interrupt (or another error outside Exception) over an error caught before it.
    error = None
    if self.rs is not None:
      try:
        self.rs.close()
      except BaseException as e:
        error = e
      self.rs = None

    if self.stmt is not None:
      try:
        self.stmt.close()
      except BaseException as e:
        if error is None or (not isinstance(e, Exception) and isinstance(error, Exception)):
          error = e
      self.stmt = None

    if error is not None:
      raise error
