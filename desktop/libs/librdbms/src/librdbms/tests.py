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
import logging
from unittest.mock import MagicMock, patch

import pytest

import desktop.tests
import librdbms.conf
import librdbms.jdbc
from librdbms.jdbc import AuthenticationRequired, CleanupError, Jdbc, mask_ssl_secrets, query_and_fetch, ssl_url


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


class TestJdbcSslSection(object):
  """The [librdbms] [[ssl]] section: the keys of the section and their guards."""

  def test_enabled_is_off_by_default(self):
    assert librdbms.conf.SSL.ENABLED.get() is False

  def test_cacerts_is_empty_by_default(self):
    assert not librdbms.conf.SSL.CACERTS.get()

  def test_the_password_is_hidden(self):
    assert librdbms.conf.SSL.PASSWORD.config.private
    assert librdbms.conf.SSL.PASSWORD.config.secret
    assert librdbms.conf.SSL.PASSWORD_SCRIPT.config.secret

  def test_the_section_sits_under_librdbms_ssl(self):
    # The section members are nested under [[ssl]]: a module-level Config would bind to the
    # root of [librdbms] and the keys of hue.ini would be ignored.
    assert librdbms.conf.SSL.ENABLED.get_fully_qualifying_key() == 'librdbms.ssl.enabled'
    assert librdbms.conf.SSL.CACERTS.get_fully_qualifying_key() == 'librdbms.ssl.cacerts'
    assert librdbms.conf.SSL.PASSWORD.get_fully_qualifying_key() == 'librdbms.ssl.password'
    assert librdbms.conf.SSL.PASSWORD_SCRIPT.get_fully_qualifying_key() == 'librdbms.ssl.password_script'


class TestJdbcSslParams(object):
  """[librdbms] [[ssl]] enabled=true appends the ssl parameters of the driver to every URL of
  the JDBC interface that carries no ssl parameters of its own. The truststore of the engines'
  certificates is a JKS file. An empty cacerts asks the truststore of the JVM."""

  def setup_method(self):
    librdbms.jdbc._SSL_PASSWORD_WARNED[0] = False
    self.finish_enabled = librdbms.conf.SSL.ENABLED.set_for_testing(True)
    self.finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/mnt/secrets/tls/truststore.jks')
    self.finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('s3cret')

  def teardown_method(self):
    self.finish_password()
    self.finish_cacerts()
    self.finish_enabled()

  def test_a_hive2_url_gets_the_parameters_as_session_variables(self):
    assert ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default') == (
        'jdbc:hive2://kyuubi.analytics.svc:10009/default'
        ';ssl=true;sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret'
    )

  def test_an_impala_url_gets_the_parameters_as_the_kyuubi_one(self):
    assert ssl_url('jdbc:impala://impala.analytics.svc:21050/default') == (
        'jdbc:impala://impala.analytics.svc:21050/default'
        ';ssl=true;sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret'
    )

  def test_a_mysql_key_the_driver_decodes_is_an_opt_out(self):
    url = 'jdbc:mysql://starrocks.analytics.svc:9030/db?ssl%4Dode=DISABLED'
    assert ssl_url(url) == url

  def test_the_hive2_parameters_precede_the_conf_and_the_session_variables_of_the_fragment(self):
    assert ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default?conf=x#kyuubi.engine.profile=trino') == (
        'jdbc:hive2://kyuubi.analytics.svc:10009/default'
        ';ssl=true;sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret'
        '?conf=x#kyuubi.engine.profile=trino'
    )

  def test_a_hive2_url_with_ssl_of_its_own_is_not_touched(self):
    url = 'jdbc:hive2://kyuubi.analytics.svc:10009/default;ssl=false'
    assert ssl_url(url) == url

  def test_a_hive2_url_with_ssl_in_another_case_is_not_touched(self):
    url = 'jdbc:hive2://kyuubi.analytics.svc:10009/default;SSL=TRUE'
    assert ssl_url(url) == url

  def test_a_hive2_url_keeping_its_session_variables_gets_the_parameters_after_them(self):
    assert ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default;version=1.2') == (
        'jdbc:hive2://kyuubi.analytics.svc:10009/default'
        ';version=1.2;ssl=true;sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret'
    )

  def test_a_mysql_url_gets_verify_ca_with_the_truststore(self):
    assert ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/') == (
        'jdbc:mysql://starrocks.analytics.svc:9030/'
        '?sslMode=VERIFY_CA&trustCertificateKeyStoreUrl=file:/mnt/secrets/tls/truststore.jks'
        '&trustCertificateKeyStorePassword=s3cret'
    )

  def test_a_mysql_url_with_a_query_gets_an_ampersand(self):
    assert ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/db?useUnicode=true') == (
        'jdbc:mysql://starrocks.analytics.svc:9030/db?useUnicode=true'
        '&sslMode=VERIFY_CA&trustCertificateKeyStoreUrl=file:/mnt/secrets/tls/truststore.jks'
        '&trustCertificateKeyStorePassword=s3cret'
    )

  def test_a_mysql_url_with_sslmode_of_its_own_is_not_touched(self):
    url = 'jdbc:mysql://starrocks.analytics.svc:9030/db?sslMode=DISABLED'
    assert ssl_url(url) == url

  def test_a_mysql_url_with_the_legacy_switches_of_its_own_is_not_touched(self):
    # The legacy pair of Connector/J: a sslMode written beside it makes the driver ignore it.
    for url in (
        'jdbc:mysql://starrocks.analytics.svc:9030/db?requireSSL=true',
        'jdbc:mysql://starrocks.analytics.svc:9030/db?verifyServerCertificate=false',
    ):
      assert ssl_url(url) == url

  def test_a_mysql_url_with_usessl_of_its_own_is_not_touched(self):
    url = 'jdbc:mysql://starrocks.analytics.svc:9030/db?useSSL=false'
    assert ssl_url(url) == url

  def test_a_mariadb_url_gets_verify_ca_with_the_truststore(self):
    # The MariaDB driver reaches a StarRocks FE that authenticates by Kerberos: its names of the
    # truststore and the password are its own.
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/'
        '?sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )

  def test_a_mariadb_url_with_a_query_gets_an_ampersand(self):
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/db?useUnicode=true') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/db?useUnicode=true'
        '&sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )

  def test_a_mariadb_url_with_sslmode_of_its_own_is_not_touched(self):
    url = 'jdbc:mariadb://starrocks.analytics.svc:9030/db?sslMode=TRUST'
    assert ssl_url(url) == url

  def test_a_mariadb_connection_error_masks_the_truststore_password(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://h:9030/?trustStorePassword=ab;cd#e&useUnicode=true', 'u', 'p')
      j.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = Exception(
          'could not open SSL connection to ' + j.db_url
      )
      import pytest
      with pytest.raises(Exception) as e:
        j.connect()
    assert 'ab;cd#e' not in str(e.value)
    assert 'trustStorePassword=***&useUnicode=true' in str(e.value)

  def test_the_hive2_values_are_percent_encoded(self):
    # The driver decodes the path of the URL before it splits the session variables: every
    # character travels percent-encoded, and a raw percent would break the URI.
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/tls/my-store/tru%st.jks')
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('a=b+c&d?e#f')
    try:
      assert ssl_url('jdbc:kyuubi://kyuubi.analytics.svc:10009/default') == (
          'jdbc:kyuubi://kyuubi.analytics.svc:10009/default'
          ';ssl=true;sslTrustStore=/tls/my-store/tru%25st.jks;trustStorePassword=a%3Db%2Bc%26d%3Fe%23f'
      )
    finally:
      finish_password()
      finish_cacerts()

  def test_a_hive2_url_without_a_path_gets_one(self):
    # A session variable right after the authority lands in the authority: the driver refuses it.
    assert ssl_url('jdbc:kyuubi://kyuubi.analytics.svc:10009') == (
        'jdbc:kyuubi://kyuubi.analytics.svc:10009/'
        ';ssl=true;sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret'
    )

  def test_a_hive2_password_the_grammar_cannot_carry_is_refused(self):
    # The driver decodes the value before it splits the session variables: a semicolon would
    # cut the URL however it is written, and a blank would cut the mask.
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('sec;ret')
    import pytest
    try:
      with pytest.raises(ValueError) as e:
        ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default')
    finally:
      finish_password()
    assert 'sec;ret' not in str(e.value)
    assert 'trustStorePassword' in str(e.value)

  def test_a_hive2_password_with_a_blank_is_refused(self):
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('sec ret')
    import pytest
    try:
      with pytest.raises(ValueError) as e:
        ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default')
    finally:
      finish_password()
    assert 'sec' not in str(e.value)

  def test_a_hive2_truststore_path_with_a_separator_is_refused(self):
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/tls;store/trust.jks')
    import pytest
    try:
      with pytest.raises(ValueError) as e:
        ssl_url('jdbc:kyuubi://kyuubi.analytics.svc:10009/default')
    finally:
      finish_cacerts()
    assert '/tls;store' not in str(e.value)

  def test_a_hive2_url_with_a_truststore_of_its_own_is_not_touched(self):
    url = 'jdbc:hive2://kyuubi.analytics.svc:10009/default;sslTrustStore=/own/trust.jks'
    assert ssl_url(url) == url

  def test_a_mysql_url_with_a_truststore_of_its_own_is_not_touched(self):
    url = 'jdbc:mysql://starrocks.analytics.svc:9030/?trustCertificateKeyStoreUrl=file:/own/trust.jks'
    assert ssl_url(url) == url

  def test_a_mariadb_url_with_a_truststore_of_its_own_is_not_touched(self):
    for tail in ('trustStore=/own/trust.jks', 'serverSslCert=/own/ca.pem', 'useSsl=false'):
      url = 'jdbc:mariadb://starrocks.analytics.svc:9030/?' + tail
      assert ssl_url(url) == url

  def test_a_url_with_a_password_of_its_own_is_not_touched(self):
    # A truststore password of its own means the TLS of the engine is configured in the URL.
    for url in (
        'jdbc:hive2://kyuubi.analytics.svc:10009/default;trustStorePassword=own',
        'jdbc:mysql://starrocks.analytics.svc:9030/?trustCertificateKeyStorePassword=own',
        'jdbc:mariadb://starrocks.analytics.svc:9030/?trustStorePassword=own',
    ):
      assert ssl_url(url) == url

  def test_a_url_with_an_empty_query_or_a_fragment_gets_the_parameters_in_their_place(self):
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/?') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/'
        '?sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )
    assert ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/#f') == (
        'jdbc:mysql://starrocks.analytics.svc:9030/'
        '?sslMode=VERIFY_CA&trustCertificateKeyStoreUrl=file:/mnt/secrets/tls/truststore.jks'
        '&trustCertificateKeyStorePassword=s3cret#f'
    )

  def test_a_query_after_a_fragment_is_refused(self):
    # Not a grammar the driver speaks: the query would not be read, and the TLS would be lost
    # in silence. The URL is refused before any gateway starts.
    import pytest
    with pytest.raises(ValueError) as e:
      ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/#f?q=1')
    assert 's3cret' not in str(e.value)
    with pytest.raises(ValueError):
      ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/db#f?useUnicode=true')

  def test_the_warning_for_a_password_without_a_truststore_is_logged_once(self):
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('')
    try:
      with patch.object(librdbms.jdbc.LOG, 'warning') as warning:
        for _ in range(3):
          ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/')
    finally:
      finish_cacerts()
    assert warning.call_count == 1

  def test_a_connection_error_carries_no_password_in_its_traceback(self):
    # The exception that carries the mask is raised inside the handler of the driver's error: the
    # error of the driver would be chained to it with its plaintext, and a traceback printer
    # prints the chain.
    import traceback

    import pytest
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/', 'u', 'p')
      j.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = Exception(
          'could not open SSL connection to ' + j.db_url
      )
      with pytest.raises(Exception) as e:
        query_and_fetch(j, 'SELECT 1')
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'trustCertificateKeyStorePassword=***' in formatted

  def test_an_authentication_error_carries_no_password_in_its_traceback(self):
    import traceback

    import pytest
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/', 'u', 'p')
      j.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = Exception(
          'Access denied for user, dialled ' + j.db_url
      )
      with pytest.raises(AuthenticationRequired) as e:
        query_and_fetch(j, 'SELECT 1')
    assert 's3cret' not in ''.join(traceback.format_exception(e.type, e.value, e.tb))

  def test_an_empty_cacerts_asks_the_truststore_of_the_jvm(self):
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('')
    try:
      self._an_empty_cacerts_asks_the_truststore_of_the_jvm()
    finally:
      finish_cacerts()

  def _an_empty_cacerts_asks_the_truststore_of_the_jvm(self):
    assert ssl_url('jdbc:hive2://kyuubi.analytics.svc:10009/default') == (
        'jdbc:hive2://kyuubi.analytics.svc:10009/default;ssl=true'
    )
    assert ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/') == (
        'jdbc:mysql://starrocks.analytics.svc:9030/?sslMode=VERIFY_CA'
    )
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/?sslMode=VERIFY_CA'
    )

  def test_a_url_without_tls_stays_as_it_is_with_the_section_off(self):
    finish_enabled = librdbms.conf.SSL.ENABLED.set_for_testing(False)
    try:
      for url in (
          'jdbc:hive2://kyuubi.analytics.svc:10009/default',
          'jdbc:mysql://starrocks.analytics.svc:9030/db?useUnicode=true',
          'jdbc:mariadb://starrocks.analytics.svc:9030/db?useUnicode=true',
      ):
        assert ssl_url(url) == url
    finally:
      finish_enabled()

  def test_the_mysql_values_are_quoted(self):
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/tls store/trust.jks')
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('p&=#%+')
    try:
      assert ssl_url('jdbc:mysql://starrocks.analytics.svc:9030/') == (
          'jdbc:mysql://starrocks.analytics.svc:9030/'
          '?sslMode=VERIFY_CA&trustCertificateKeyStoreUrl=file:/tls%20store/trust.jks'
          '&trustCertificateKeyStorePassword=p%26%3D%23%25%2B'
      )
    finally:
      finish_password()
      finish_cacerts()

  def test_a_mariadb_key_the_driver_does_not_decode_is_no_opt_out(self):
    # The MariaDB driver decodes nothing: `ssl%4Dode` is not sslMode, the TLS is still appended.
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/?ssl%4Dode=DISABLED') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/?ssl%4Dode=DISABLED'
        '&sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )

  def test_a_mariadb_key_with_a_blank_the_driver_keeps_is_no_opt_out(self):
    # The driver keeps the blank in the name of the key and does not know the key.
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/?sslMode =DISABLED') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/?sslMode =DISABLED'
        '&sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )

  def test_a_hive2_key_the_driver_decodes_is_an_opt_out(self):
    # The driver decodes the path before it splits the session variables: `s%73l` is ssl.
    url = 'jdbc:hive2://kyuubi.analytics.svc:10009/default;s%73l=false'
    assert ssl_url(url) == url

  def test_a_mariadb_url_with_an_alias_of_the_truststore_is_not_touched(self):
    # The driver takes the names of the MySQL driver as aliases of trustStore and its password.
    for url in (
        'jdbc:mariadb://starrocks.analytics.svc:9030/?trustCertificateKeyStoreUrl=file:/own/trust.jks',
        'jdbc:mariadb://starrocks.analytics.svc:9030/?trustCertificateKeyStorePassword=own',
    ):
      assert ssl_url(url) == url

  def test_the_mariadb_values_travel_as_they_are(self):
    # The MariaDB driver splits the query on the ampersand and decodes nothing: a percent
    # escape would reach the truststore and its password as written.
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/tls-store/tru%st.jks')
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('p=;#%+?')
    try:
      assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/') == (
          'jdbc:mariadb://starrocks.analytics.svc:9030/'
          '?sslMode=VERIFY_CA&trustStore=/tls-store/tru%st.jks&trustStorePassword=p=;#%+?'
      )
    finally:
      finish_password()
      finish_cacerts()

  def test_a_mariadb_value_with_an_ampersand_or_a_blank_is_refused(self):
    # The ampersand separates the parameters and a blank would cut the mask.
    import pytest
    for key, value in (('CACERTS', '/tls&store/trust.jks'), ('PASSWORD', 'sec ret')):
      finish = getattr(librdbms.conf.SSL, key).set_for_testing(value)
      try:
        with pytest.raises(ValueError) as e:
          ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/')
      finally:
        finish()
      assert value not in str(e.value)
      assert key == 'CACERTS' or 'trustStorePassword' in str(e.value)

  def test_a_mariadb_url_with_a_hash_gets_the_parameters_at_its_end(self):
    # The MariaDB driver knows no fragment: a hash is a character of the value before it.
    assert ssl_url('jdbc:mariadb://starrocks.analytics.svc:9030/db#f') == (
        'jdbc:mariadb://starrocks.analytics.svc:9030/db#f'
        '?sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret'
    )

  def test_a_refused_value_starts_no_gateway(self):
    # The URL is built and checked before the JVM starts: a refused value leaves no gateway.
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('sec;ret')
    import pytest
    try:
      with patch.object(librdbms.jdbc, 'JavaGateway') as gateway:
        with pytest.raises(ValueError):
          Jdbc('org.apache.kyuubi.jdbc.KyuubiHiveDriver', 'jdbc:hive2://kyuubi.analytics.svc:10009/default', 'u', 'p')
    finally:
      finish_password()
    gateway.launch_gateway.assert_not_called()

  def test_impersonation_joins_the_grammar_of_the_driver(self):
    # The impersonation is one more parameter of the URL: it must not run into the value of
    # the truststore password.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      k = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://starrocks.analytics.svc:9030/db?sslMode=VERIFY_CA', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://starrocks.analytics.svc:9030/db', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
      m = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://starrocks.analytics.svc:9030/db', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
      h = Jdbc('org.apache.kyuubi.jdbc.KyuubiHiveDriver', 'jdbc:hive2://kyuubi.analytics.svc:10009/default', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
    assert j.db_url == ('jdbc:mysql://starrocks.analytics.svc:9030/db?sslMode=VERIFY_CA'
                        '&trustCertificateKeyStoreUrl=file:/mnt/secrets/tls/truststore.jks'
                        '&trustCertificateKeyStorePassword=s3cret&hive.server2.proxy.user=bob')
    assert m.db_url == ('jdbc:mariadb://starrocks.analytics.svc:9030/db?sslMode=VERIFY_CA'
                        '&trustStore=/mnt/secrets/tls/truststore.jks&trustStorePassword=s3cret&hive.server2.proxy.user=bob')
    assert k.db_url == ('jdbc:mariadb://starrocks.analytics.svc:9030/db?sslMode=VERIFY_CA&hive.server2.proxy.user=bob')
    assert h.db_url == ('jdbc:hive2://kyuubi.analytics.svc:10009/default;ssl=true'
                        ';sslTrustStore=/mnt/secrets/tls/truststore.jks;trustStorePassword=s3cret;hive.server2.proxy.user=bob;')

  def test_impersonation_is_a_session_variable_before_the_query_of_a_hive2_url(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      a = Jdbc('org.apache.kyuubi.jdbc.KyuubiHiveDriver', 'jdbc:hive2://kyuubi.analytics.svc:10009/default?conf=x',
               'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
      b = Jdbc('org.apache.kyuubi.jdbc.KyuubiHiveDriver', 'jdbc:hive2://kyuubi.analytics.svc:10009/default#kyuubi.engine.profile=trino',
               'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
    assert a.db_url.endswith(';trustStorePassword=s3cret;hive.server2.proxy.user=bob;?conf=x')
    assert b.db_url.endswith(';hive.server2.proxy.user=bob;#kyuubi.engine.profile=trino')

  def test_impersonation_of_a_mariadb_user_the_query_cannot_carry_is_refused(self):
    # The MariaDB driver decodes nothing: an ampersand in the name would be one more parameter,
    # a blank would cut the mask. The URL is refused before any gateway starts.
    import pytest
    for user in ('a&b', 'a b'):
      with patch.object(librdbms.jdbc, 'JavaGateway') as gateway:
        with pytest.raises(ValueError) as e:
          Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://starrocks.analytics.svc:9030/db', user, 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user=user)
      # The error names no value (the words of the message are not the name of the user).
      assert '=%s' % user not in str(e.value)
      gateway.launch_gateway.assert_not_called()

  def test_impersonation_of_another_driver_is_written_as_it_always_was(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('org.postgresql.Driver', 'jdbc:postgresql://h:5432/db', 'bob', 'p',
               impersonation_property='proxyuser', impersonation_user='bob')
    assert j.db_url == 'jdbc:postgresql://h:5432/db;proxyuser=bob;'

  def test_impersonation_joins_a_url_that_keeps_its_own_tls(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/db?sslMode=DISABLED#f', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
    assert j.db_url == 'jdbc:mysql://h:9030/db?sslMode=DISABLED&hive.server2.proxy.user=bob#f'

  def test_a_new_connection_carries_the_parameters(self):
    # Jdbc.__init__ is the one append point: every connector of the interface and every JdbcApi
    # subclass takes the TLS from here, however it builds its connection.
    finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('')
    try:
      self._a_new_connection_carries_the_parameters()
    finally:
      finish_cacerts()

  def _a_new_connection_carries_the_parameters(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('org.apache.kyuubi.jdbc.KyuubiHiveDriver', 'jdbc:hive2://kyuubi.analytics.svc:10009/default', 'u', 'p')
    assert j.db_url == 'jdbc:hive2://kyuubi.analytics.svc:10009/default;ssl=true'

  def test_an_error_of_the_close_masks_the_truststore_password(self):
    # A driver may echo its URL when a connection is closed, as it does when it is opened.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://h:9030/', 'u', 'p')
      j.conn = j.gateway.jvm.java.sql.Connection
      j.conn.close.side_effect = Exception('could not close ' + j.db_url)
      import pytest
      with pytest.raises(Exception) as e:
        j.close()
    assert 's3cret' not in str(e.value)
    assert 'trustStorePassword=***' in str(e.value)
    assert j.conn is None

  def test_a_connection_error_masks_the_truststore_password(self):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/?trustCertificateKeyStorePassword=s3cret', 'u', 'p')
      j.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = Exception(
          'could not open SSL connection to ' + j.db_url
      )
      import pytest
      with pytest.raises(Exception) as e:
        j.connect()
    assert 's3cret' not in str(e.value)
    assert 'trustCertificateKeyStorePassword=***' in str(e.value)


class TestTheTruststorePasswordSources(object):
  """The password of the truststore comes from the environment of the container, then from the
  script. A literal in the ini comes first, as with every dynamic default of Hue."""

  def setup_method(self):
    self.environment = patch.dict(os.environ)
    self.environment.start()
    os.environ.pop('HUE_JDBC_TRUSTSTORE_PASSWORD', None)

  def teardown_method(self):
    self.environment.stop()

  def test_no_script_starts_no_shell(self):
    # An unset password_script is None, as with the databases: an empty default would run an
    # empty command through the shell on every call.
    import subprocess
    assert librdbms.conf.SSL.PASSWORD_SCRIPT.get() is None
    with patch.object(subprocess, 'Popen') as popen:
      assert not librdbms.conf.SSL.PASSWORD.get()
    popen.assert_not_called()

  def test_the_environment_wins(self):
    finish_script = librdbms.conf.SSL.PASSWORD_SCRIPT.set_for_testing('/bin/script')
    try:
      os.environ['HUE_JDBC_TRUSTSTORE_PASSWORD'] = 'envpass'
      assert librdbms.conf.get_jdbc_ssl_password() == 'envpass'
    finally:
      finish_script()

  def test_an_empty_environment_defers_to_the_script(self):
    finish_script = librdbms.conf.SSL.PASSWORD_SCRIPT.set_for_testing('echo from-script')
    try:
      os.environ['HUE_JDBC_TRUSTSTORE_PASSWORD'] = ''
      assert librdbms.conf.get_jdbc_ssl_password() == 'from-script'
    finally:
      finish_script()

  def test_no_source_gives_no_password(self):
    assert not librdbms.conf.get_jdbc_ssl_password()

  def test_an_empty_key_in_the_ini_means_no_password(self):
    # A literal in the ini wins over the environment, and an empty one is a literal too.
    os.environ['HUE_JDBC_TRUSTSTORE_PASSWORD'] = 'envpass'
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('')
    try:
      assert librdbms.conf.SSL.PASSWORD.get() == ''
    finally:
      finish_password()
    assert librdbms.conf.SSL.PASSWORD.get() == 'envpass'


class TestTheMaskOfTheTruststorePassword(object):

  def setup_method(self):
    self.finish_enabled = librdbms.conf.SSL.ENABLED.set_for_testing(True)
    self.finish_cacerts = librdbms.conf.SSL.CACERTS.set_for_testing('/mnt/secrets/tls/truststore.jks')

  def teardown_method(self):
    self.finish_cacerts()
    self.finish_enabled()

  def test_the_mask_covers_both_keys_and_their_whole_values(self):
    masked = mask_ssl_secrets('bad ;trustStorePassword=s3cret&x trustCertificateKeyStorePassword=p@ss word')
    # The value stops at the ampersand of the grammar: what follows is not the password.
    assert masked == 'bad ;trustStorePassword=***&x trustCertificateKeyStorePassword=*** word'

  def test_the_mask_reads_the_keys_in_any_case(self):
    # The MariaDB driver takes a property name in any case.
    masked = mask_ssl_secrets('at jdbc:mariadb://h/?TrustSTorePassword=s3cret and truststorepassword=s3cret')
    assert masked == 'at jdbc:mariadb://h/?TrustSTorePassword=*** and truststorepassword=***'

  def test_the_mask_reads_a_key_the_driver_decodes(self):
    # The MySQL driver decodes the key: a percent-encoded letter still names the password.
    masked = mask_ssl_secrets('at jdbc:mysql://h/?trustCertificateKeyStorePass%77ord=s3cret&x trustSto%72ePassword=s3cret')
    assert masked == 'at jdbc:mysql://h/?trustCertificateKeyStorePass%77ord=***&x trustSto%72ePassword=***'
    masked = mask_ssl_secrets('trustStore%50assword=s3cret')
    assert masked == 'trustStore%50assword=***'
    # A letter of either case, encoded from either case of the letter.
    masked = mask_ssl_secrets('trustCertificateKeyStore%70assword=s3cret and trustSto%72ePass%77ord=s3cret')
    assert masked == 'trustCertificateKeyStore%70assword=*** and trustSto%72ePass%77ord=***'

  def test_the_mask_covers_a_mariadb_value_to_its_ampersand(self):
    # A value of the MariaDB driver may hold a semicolon, a hash and an equals sign.
    masked = mask_ssl_secrets('jdbc:mariadb://h/?trustStorePassword=ab;cd#e=f&useUnicode=true')
    assert masked == 'jdbc:mariadb://h/?trustStorePassword=***&useUnicode=true'

  def test_a_url_of_another_driver_is_not_touched(self):
    url = 'jdbc:postgresql://host:5432/db'
    assert ssl_url(url) == url

  def test_a_connection_error_without_secrets_keeps_the_original_exception(self):
    # The TLS section is off: an error of the driver is passed on as the driver raised it.
    class DriverError(Exception):
      pass

    finish_enabled = librdbms.conf.SSL.ENABLED.set_for_testing(False)
    try:
      self._a_connection_error_without_secrets_keeps_the_original_exception(DriverError)
    finally:
      finish_enabled()

  def _a_connection_error_without_secrets_keeps_the_original_exception(self, DriverError):
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/', 'u', 'p')
      j.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = DriverError('access denied to h')
      import pytest
      with pytest.raises(DriverError):
        j.connect()

  def test_impersonation_after_an_empty_query_needs_no_ampersand(self):
    self.finish_enabled()
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      j = Jdbc('com.mysql.cj.jdbc.Driver', 'jdbc:mysql://h:9030/?', 'bob', 'p',
               impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
    assert j.db_url == 'jdbc:mysql://h:9030/?hive.server2.proxy.user=bob'

  def test_impersonation_after_a_value_that_ends_in_a_question_mark(self):
    # The MariaDB driver passes a value as written: a password may end in `?`, and the query
    # is not empty then.
    finish_password = librdbms.conf.SSL.PASSWORD.set_for_testing('p=;#%+?')
    try:
      with patch.object(librdbms.jdbc, 'JavaGateway'):
        m = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://h:9030/', 'bob', 'p',
                 impersonation_property='hive.server2.proxy.user', impersonation_user='bob')
    finally:
      finish_password()
    assert m.db_url == ('jdbc:mariadb://h:9030/?sslMode=VERIFY_CA&trustStore=/mnt/secrets/tls/truststore.jks'
                        '&trustStorePassword=p=;#%+?&hive.server2.proxy.user=bob')

  def test_the_debug_log_of_py4j_carries_no_password(self):
    # py4j logs every command it sends at DEBUG, the URL of the connection among them.
    import logging

    class Handler(logging.Handler):
      def __init__(self):
        logging.Handler.__init__(self)
        self.lines = []

      def emit(self, record):
        self.lines.append(record.getMessage())

    handler = Handler()
    logger = logging.getLogger('py4j.java_gateway')
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
      logger.debug('Sending command: c2 %s', 'xjdbc:mariadb://h:9030/?sslMode=VERIFY_CA&trustStorePassword=s3cret&useUnicode=true')
    finally:
      logger.removeHandler(handler)
      logger.setLevel(old_level)
    assert handler.lines == ['Sending command: c2 xjdbc:mariadb://h:9030/?sslMode=VERIFY_CA&trustStorePassword=***&useUnicode=true']
    # The filter sits on the logger of py4j: a record of another logger passes as it is.
    other = Handler()
    logger = logging.getLogger('lv.tests.other')
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(other)
    try:
      logger.debug('Sending command: c2 %s', 'xjdbc:mariadb://h:9030/?trustStorePassword=s3cret')
    finally:
      logger.removeHandler(other)
      logger.setLevel(old_level)
    assert other.lines == ['Sending command: c2 xjdbc:mariadb://h:9030/?trustStorePassword=s3cret']


class TestAConnectionPerOperation(object):
  """Every operation of the JDBC interface opens a connection of its own and closes it: the
  Jdbc that the connectors cache holds the credentials and the gateway, not a connection."""

  def _jdbc(self, connections):
    # A Jdbc on a mocked gateway whose driver hands out the given connections in turn.
    import threading
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/', 'u', 'p')
    jdbc.gateway = MagicMock()
    jdbc.conn = None
    # With two connections, both operations are inside the interface at once before any gets
    # its connection.
    gate = threading.Barrier(2) if len(connections) > 1 else None

    def next_connection(*args):
      # The barrier hands every thread its own index: no counter shared by the threads.
      return connections[0 if gate is None else gate.wait(timeout=10)]

    jdbc.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = next_connection
    for conn in connections:
      # One statement with a result set of no rows and one column: a plain SELECT.
      statement = conn.createStatement.return_value
      statement.execute.return_value = True
      result_set = statement.getResultSet.return_value
      result_set.next.return_value = False
      result_set.getMetaData.return_value.getColumnCount.return_value = 1
    return jdbc

  def _query(self, jdbc, thread_results, statement):
    # An exception of a thread would be lost: it travels in the result instead.
    try:
      thread_results.append((statement, query_and_fetch(jdbc, statement)))
    except Exception as e:
      thread_results.append((statement, e))

  def test_two_queries_at_once_get_a_connection_each(self):
    # Before, the second operation borrowed the connection of the first and closed it under it.
    import threading
    connections = [MagicMock(name='conn_%s' % i) for i in range(2)]
    jdbc = self._jdbc(connections)
    results = []

    threads = [threading.Thread(target=self._query, args=(jdbc, results, statement)) for statement in ('SELECT 1', 'SELECT 2')]
    for thread in threads:
      thread.start()
    for thread in threads:
      # Bounded: a thread left behind would hold the test run.
      thread.join(timeout=20)
    assert not [thread for thread in threads if thread.is_alive()]

    assert jdbc.gateway.jvm.java.sql.DriverManager.getConnection.call_count == 2
    for conn in connections:
      conn.close.assert_called_once_with()
    # Every operation came back with the answer of the statement of its own connection.
    assert sorted(statement for statement, _ in results) == ['SELECT 1', 'SELECT 2']
    assert not [result for _, result in results if isinstance(result, Exception)], results
    # The first column name of the metadata of an answer is the one of its own result set.

    def first_column(meta):
      return meta[0][0]

    names = {id(conn.createStatement.return_value.getResultSet.return_value.getMetaData.return_value.getColumnName.return_value)
             for conn in connections}
    assert {id(first_column(result)) for _, (_, result) in results} == names
    assert len(names) == 2
    assert jdbc.conn is None

  def test_the_probe_of_a_connection_never_touches_a_connection_held_by_connect(self):
    # test_connection is the probe of create_session: it opens a connection of its own and
    # closes that one. A connection that a direct caller holds through connect() stays open.
    connections = [MagicMock(name='conn_%s' % i) for i in range(1)]
    jdbc = self._jdbc(connections)
    jdbc.conn = MagicMock(name='held')
    held = jdbc.conn

    assert jdbc.test_connection() is True

    assert jdbc.conn is held
    held.close.assert_not_called()
    connections[0].close.assert_called_once_with()

  def test_a_close_that_fails_after_a_failing_query_keeps_the_error_of_the_query(self):
    # The error of the close neither replaces the error of the query nor is chained to it, and
    # the error of the query is masked as the errors of the driver are.
    conn = MagicMock(name='conn')
    jdbc = self._jdbc([conn])
    jdbc.db_url = 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret'
    conn.createStatement.return_value.execute.side_effect = RuntimeError('query failed ' + jdbc.db_url)
    conn.close.side_effect = RuntimeError('close failed')

    import traceback

    import pytest
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'query failed' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'close failed' not in formatted
    assert 'trustStorePassword=***' in formatted
    conn.close.assert_called_once_with()

  def test_an_interrupt_during_the_close_of_the_connection_keeps_the_error_of_the_query(self):
    # The query fails, and an interrupt comes while its connection is closed: the connection is
    # closed, the error of the query is the one raised, and the interrupt, with the error of the
    # driver unmasked in its chain, is not raised over it.
    conn = MagicMock(name='conn')
    jdbc = self._jdbc([conn])
    jdbc.db_url = 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret'
    conn.createStatement.return_value.execute.side_effect = RuntimeError('query failed ' + jdbc.db_url)
    conn.close.side_effect = KeyboardInterrupt

    import traceback

    import pytest
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'query failed' in str(e.value) and 'trustStorePassword=***' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted and 'KeyboardInterrupt' not in formatted
    conn.close.assert_called_once_with()

  def test_an_interrupt_during_the_close_of_the_statement_keeps_the_error_of_the_query(self):
    # The same for the statement of the query: its close is interrupted, the error of the query
    # stays the one raised, masked.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'u', 'p')
    jdbc.gateway = MagicMock()
    statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
    statement.execute.side_effect = RuntimeError('Query was refused ' + jdbc.db_url)
    statement.close.side_effect = KeyboardInterrupt

    import traceback
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'Query was refused' in str(e.value) and 'trustStorePassword=***' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted and 'KeyboardInterrupt' not in formatted
    statement.close.assert_called_once_with()

  def test_an_interrupt_while_the_result_set_is_closed_still_closes_the_statement(self):
    # The close of the result set is interrupted: the statement is closed all the same, and the
    # interrupt goes on.
    from librdbms.jdbc import Cursor
    curs = Cursor(MagicMock(name='conn'))
    curs.rs, curs.stmt = MagicMock(name='rs'), MagicMock(name='stmt')
    statement = curs.stmt
    curs.rs.close.side_effect = KeyboardInterrupt

    import pytest
    with pytest.raises(KeyboardInterrupt):
      curs.close()

    statement.close.assert_called_once_with()
    assert curs.rs is None and curs.stmt is None

  def test_an_interrupt_while_the_statement_is_closed_wins_over_the_error_of_the_result_set_close(self):
    # The close of the result set fails, and the close of the statement is interrupted: both are
    # closed, and the interrupt is the one raised.
    from librdbms.jdbc import Cursor
    curs = Cursor(MagicMock(name='conn'))
    curs.rs, curs.stmt = MagicMock(name='rs'), MagicMock(name='stmt')
    statement = curs.stmt
    curs.rs.close.side_effect = RuntimeError('result set close failed')
    statement.close.side_effect = KeyboardInterrupt

    import pytest
    with pytest.raises(KeyboardInterrupt):
      curs.close()

    statement.close.assert_called_once_with()
    assert curs.rs is None and curs.stmt is None

  def test_an_interrupt_while_the_result_set_is_closed_after_a_failing_fetch_keeps_the_error_of_the_query(self):
    # The fetch fails, and an interrupt comes while the result set of the query is closed: the
    # statement is closed, the error of the query is the one raised, masked.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'u', 'p')
    jdbc.gateway = MagicMock()
    statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
    statement.execute.return_value = True
    result_set = statement.getResultSet.return_value
    result_set.next.side_effect = RuntimeError('fetch failed ' + jdbc.db_url)
    result_set.close.side_effect = KeyboardInterrupt
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value

    import traceback
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'fetch failed' in str(e.value) and 'trustStorePassword=***' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted and 'KeyboardInterrupt' not in formatted
    statement.close.assert_called_once_with()
    conn.close.assert_called_once_with()

  def test_a_probe_whose_login_succeeds_and_whose_close_fails_is_not_a_refused_credential(self):
    # The login of the probe succeeds and the close of its connection fails: that is not an
    # engine refusing a credential. The error of the close goes on, masked, instead of False.
    for throw_exception in (False, True):
      conn = MagicMock(name='conn')
      jdbc = self._jdbc([conn])
      jdbc.db_url = 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret'
      conn.close.side_effect = RuntimeError('close failed ' + jdbc.db_url)

      import traceback
      with pytest.raises(CleanupError) as e:
        jdbc.test_connection(throw_exception=throw_exception)

      assert 'close failed' in str(e.value) and 'trustStorePassword=***' in str(e.value)
      formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
      assert 's3cret' not in formatted
      conn.close.assert_called_once_with()

  def test_a_close_that_fails_after_a_good_query_is_raised_masked(self):
    conn = MagicMock(name='conn')
    jdbc = self._jdbc([conn])
    jdbc.db_url = 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret'
    conn.close.side_effect = RuntimeError('close failed ' + jdbc.db_url)

    import pytest
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'close failed' in str(e.value)
    assert 's3cret' not in str(e.value)

  def test_a_close_that_says_access_denied_after_a_good_query_is_not_a_refused_credential(self):
    # The query answered, and the close of its connection fails with the words of a refused
    # credential: the credential was not refused. The error is masked and raised as it is, not as
    # a request for a password.
    conn = MagicMock(name='conn')
    jdbc = self._jdbc([conn])
    jdbc.db_url = 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret'
    conn.close.side_effect = RuntimeError('Access denied ' + jdbc.db_url)

    with pytest.raises(CleanupError) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'trustStorePassword=***' in str(e.value) and 's3cret' not in str(e.value)

  def test_a_close_of_the_cursor_that_says_access_denied_after_a_good_query_is_not_a_refused_credential(self):
    # The query answered, and the result set or the statement of its cursor fails to close with
    # the words of a refused credential: not a request for a password, the masked error as it is.
    for which in ('result_set', 'statement'):
      with patch.object(librdbms.jdbc, 'JavaGateway'):
        jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'u', 'p')
      jdbc.gateway = MagicMock()
      statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
      statement.execute.return_value = True
      result_set = statement.getResultSet.return_value
      result_set.next.return_value = False
      result_set.getMetaData.return_value.getColumnCount.return_value = 1
      getattr(result_set if which == 'result_set' else statement, 'close').side_effect = RuntimeError(
          'Access denied ' + jdbc.db_url)

      conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
      with pytest.raises(CleanupError) as e:
        query_and_fetch(jdbc, 'SELECT 1')

      assert 'trustStorePassword=***' in str(e.value) and 's3cret' not in str(e.value), which
      conn.close.assert_called_once_with()

  def test_a_cursor_that_will_not_close_wins_over_an_interrupt_while_the_connection_is_closed(self):
    # The query answered, the close of its cursor fails, and the close of its connection is
    # interrupted: the error of the cursor is the one raised, the interrupt is not raised over it.
    conn = MagicMock(name='conn')
    jdbc = self._jdbc([conn])
    statement = conn.createStatement.return_value
    result_set = statement.getResultSet.return_value
    result_set.close.side_effect = RuntimeError('cursor close failed')
    conn.close.side_effect = KeyboardInterrupt

    with pytest.raises(CleanupError) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'cursor close failed' in str(e.value)
    statement.close.assert_called_once_with()
    conn.close.assert_called_once_with()

  def test_an_interrupt_in_the_query_closes_the_cursor_and_the_connection_and_goes_on(self):
    # An interrupt while the statement runs or the rows are read: the cursor and the connection
    # are closed, and the interrupt goes on.
    for where in ('execute', 'fetch'):
      conn = MagicMock(name='conn')
      jdbc = self._jdbc([conn])
      statement = conn.createStatement.return_value
      if where == 'execute':
        statement.execute.side_effect = KeyboardInterrupt
      else:
        statement.execute.return_value = True
        statement.getResultSet.return_value.next.side_effect = KeyboardInterrupt

      with pytest.raises(KeyboardInterrupt):
        query_and_fetch(jdbc, 'SELECT 1')

      statement.close.assert_called_once_with()
      conn.close.assert_called_once_with()

  def test_an_interrupt_while_the_cursor_of_a_good_query_is_closed_goes_on(self):
    # The query answered, the close of its result set fails, and the close of its statement is
    # interrupted: the interrupt is the one raised.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/', 'u', 'p')
    jdbc.gateway = MagicMock()
    statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
    statement.execute.return_value = True
    result_set = statement.getResultSet.return_value
    result_set.next.return_value = False
    result_set.getMetaData.return_value.getColumnCount.return_value = 1
    result_set.close.side_effect = RuntimeError('result set close failed')
    statement.close.side_effect = KeyboardInterrupt

    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    with pytest.raises(KeyboardInterrupt):
      query_and_fetch(jdbc, 'SELECT 1')

    conn.close.assert_called_once_with()

  def test_a_statement_close_that_fails_after_a_failing_query_keeps_the_error_of_the_query(self):
    # The query fails, and the close of its statement fails too: the error is the one of the
    # query, masked, and the error of the close neither replaces it nor is chained to it.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'u', 'p')
    jdbc.gateway = MagicMock()
    statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
    statement.execute.side_effect = RuntimeError('Query was refused ' + jdbc.db_url)
    statement.close.side_effect = RuntimeError('statement close failed')

    import traceback
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'Query was refused' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'statement close failed' not in formatted

  def test_a_cursor_raises_the_first_error_of_its_two_closes_and_closes_both(self):
    # On a good query nothing catches the error of a close: the first one is raised, and the
    # statement is closed whatever the result set did.
    result_set = MagicMock()
    result_set.close.side_effect = RuntimeError('result set close failed')
    statement = MagicMock()
    statement.close.side_effect = RuntimeError('statement close failed')
    curs = librdbms.jdbc.Cursor(MagicMock())
    curs.rs = result_set
    curs.stmt = statement

    with pytest.raises(RuntimeError, match='result set close failed'):
      curs.close()

    statement.close.assert_called_once_with()
    assert curs.rs is None and curs.stmt is None

  def test_a_statement_is_closed_when_the_close_of_its_result_set_fails(self):
    # The fetch fails, and the close of the result set fails too: the statement is still closed,
    # and the error is the one of the fetch, masked.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'u', 'p')
    jdbc.gateway = MagicMock()
    statement = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.return_value
    statement.execute.return_value = True
    result_set = statement.getResultSet.return_value
    result_set.getMetaData.return_value.getColumnCount.return_value = 1
    result_set.next.side_effect = RuntimeError('Fetch failed ' + jdbc.db_url)
    result_set.close.side_effect = RuntimeError('result set close failed')

    import traceback
    with pytest.raises(Exception) as e:
      query_and_fetch(jdbc, 'SELECT 1')

    assert 'Fetch failed' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'result set close failed' not in formatted
    statement.close.assert_called_once_with()


class TestAKerberosConnection(object):
  """The MariaDB driver reaches a StarRocks FE with Kerberos: the ticket comes from the cache
  of the user of Hue, the engine names its own service, the account of Hue is sent with no
  password, and the session is switched to the logged-in user."""

  def _jdbc(self, **kwargs):
    with patch('librdbms.jdbc.JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', kwargs.pop('url', 'jdbc:mariadb://sr:9030/'), kwargs.pop('username', None),
                  kwargs.pop('password', None), **kwargs)
    jdbc.gateway = MagicMock()
    jdbc.conn = None
    return jdbc

  def _connect(self, jdbc):
    jdbc.connect()
    return jdbc.gateway.jvm.java.sql.DriverManager.getConnection

  def test_the_url_is_not_changed(self):
    # The engine sends its own service principal in the auth switch: the URL carries none.
    assert self._jdbc(kerberos=True).db_url == 'jdbc:mariadb://sr:9030/'

  def test_a_kerberos_connection_is_opened_with_the_account_and_no_password(self):
    # The engine names its user by the account of Hue and checks the ticket: the password
    # is not sent.
    jdbc = self._jdbc(username='hue', password='not-sent', kerberos=True)

    self._connect(jdbc).assert_called_once_with('jdbc:mariadb://sr:9030/', 'hue', None)

  def test_a_kerberos_connection_without_an_account_sends_no_user(self):
    self._connect(self._jdbc(kerberos=True)).assert_called_once_with('jdbc:mariadb://sr:9030/', '', None)

  def test_the_session_is_switched_to_the_user_right_after_the_connection(self):
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value

    self._connect(jdbc)

    statement = conn.createStatement.return_value
    statement.execute.assert_called_once_with("EXECUTE AS 'alice'@'%' WITH NO REVERT")
    statement.close.assert_called_once_with()

  def test_a_failed_switch_leaves_no_open_connection(self):
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    conn.createStatement.return_value.execute.side_effect = RuntimeError('EXECUTE AS failed')

    with pytest.raises(RuntimeError, match='EXECUTE AS failed'):
      self._connect(jdbc)

    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_a_statement_that_cannot_be_created_after_the_login_leaves_no_open_connection(self, caplog):
    # The login of the Kerberos connection succeeds and its statement does not: the connection
    # is closed, and the error is masked as the errors of the driver are.
    with patch.object(librdbms.jdbc, 'JavaGateway'):
      jdbc = Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/?trustStorePassword=s3cret', 'hue', None,
                  kerberos=True, session_user='alice')
    jdbc.gateway = MagicMock()
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    conn.createStatement.side_effect = RuntimeError('denied ' + jdbc.db_url)

    import logging
    import traceback
    with caplog.at_level(logging.WARNING):
      with pytest.raises(Exception) as e:
        query_and_fetch(jdbc, 'SELECT 1')

    assert 'denied' in str(e.value) and 'trustStorePassword=***' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    conn.close.assert_called_once_with()
    # There was no statement to close: no warning says one could not be.
    assert not [r for r in caplog.records if 'statement' in r.getMessage()]

  def test_a_session_user_with_a_quote_or_a_backslash_is_refused(self):
    for session_user in ("ali'ce", 'ali\\ce'):
      with pytest.raises(ValueError, match='carries a quote'):
        self._jdbc(kerberos=True, session_user=session_user)

  def test_a_session_left_on_the_account_of_hue_is_logged_once(self, caplog):
    # With the switch of the session off every query runs under the account of Hue: one warning
    # when the Jdbc is built, none for a Jdbc that switches the session.
    import logging
    with caplog.at_level(logging.WARNING):
      with patch.object(librdbms.jdbc, 'JavaGateway'):
        Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/', 'hue', None, kerberos=True, session_user=None)
      assert len([r for r in caplog.records if 'account of Hue' in r.getMessage()]) == 1
      with patch.object(librdbms.jdbc, 'JavaGateway'):
        Jdbc('org.mariadb.jdbc.Driver', 'jdbc:mariadb://sr:9030/', 'hue', None, kerberos=True, session_user='alice')
      assert len([r for r in caplog.records if 'account of Hue' in r.getMessage()]) == 1

  def test_a_session_switch_to_nobody_is_refused(self):
    # The switch is on and no user is named: the session would silently stay on the account of
    # Hue. Nobody is not a user; the switch off is `None`.
    with pytest.raises(ValueError, match='names no user'):
      self._jdbc(kerberos=True, session_user='')

  def test_a_connection_stays_out_of_sight_until_the_session_is_switched(self):
    # Between the login and EXECUTE AS the connection still runs as the account of Hue: no
    # other request may borrow it from the cache meanwhile.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statements = []
    conn.createStatement.return_value.execute.side_effect = lambda sql: statements.append((sql, jdbc.conn))

    self._connect(jdbc)

    assert statements == [("EXECUTE AS 'alice'@'%' WITH NO REVERT", None)]
    assert jdbc.conn is conn

  def test_a_failed_switch_whose_close_fails_too_keeps_its_own_error(self, caplog):
    # The error of the switch is the one raised, masked as the errors of the driver are; the
    # error of the close does not replace it and is not chained to it.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice',
                      url='jdbc:mariadb://sr:9030/?trustStorePassword=s3cret')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    conn.createStatement.return_value.execute.side_effect = RuntimeError('EXECUTE AS failed ' + jdbc.db_url)
    conn.close.side_effect = RuntimeError('close failed')

    import logging
    import traceback
    with caplog.at_level(logging.WARNING):
      with pytest.raises(Exception) as e:
        self._connect(jdbc)

    assert 'EXECUTE AS failed' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'close failed' not in formatted
    # The warning of the failed close names neither the URL nor the password.
    assert 's3cret' not in caplog.text and 'jdbc:' not in caplog.text
    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_an_interrupt_while_the_statement_of_a_failed_switch_is_closed_keeps_the_error_of_the_switch(self):
    # The switch fails, and an interrupt comes while its statement is closed: the interrupt does
    # not take the place of the error of the switch, and the connection is closed all the same.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice',
                      url='jdbc:mariadb://sr:9030/?trustStorePassword=s3cret')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.execute.side_effect = RuntimeError('EXECUTE AS failed ' + jdbc.db_url)
    statement.close.side_effect = KeyboardInterrupt

    import traceback
    with pytest.raises(Exception) as e:
      self._connect(jdbc)

    assert 'EXECUTE AS failed' in str(e.value) and 'trustStorePassword=***' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted and 'KeyboardInterrupt' not in formatted
    statement.close.assert_called_once_with()
    conn.close.assert_called_once_with()

  def test_a_failed_switch_whose_statement_will_not_close_keeps_its_own_error(self):
    # The statement and the connection fail to close: the error is the one of the switch.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice',
                      url='jdbc:mariadb://sr:9030/?trustStorePassword=s3cret')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.execute.side_effect = RuntimeError('EXECUTE AS failed ' + jdbc.db_url)
    statement.close.side_effect = RuntimeError('statement close failed')
    conn.close.side_effect = RuntimeError('connection close failed')

    import traceback
    with pytest.raises(Exception) as e:
      self._connect(jdbc)

    assert 'EXECUTE AS failed' in str(e.value)
    formatted = ''.join(traceback.format_exception(e.type, e.value, e.tb))
    assert 's3cret' not in formatted
    assert 'statement close failed' not in formatted and 'connection close failed' not in formatted
    statement.close.assert_called_once_with()
    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_an_interrupt_during_the_session_switch_leaves_nothing_open(self):
    # A KeyboardInterrupt or a GreenletExit is not an Exception: the statement and the
    # connection are closed all the same, and the interrupt goes on.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.execute.side_effect = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
      self._connect(jdbc)

    statement.close.assert_called_once_with()
    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_a_statement_that_will_not_close_after_a_good_switch_is_logged_and_the_connection_is_given(self, caplog):
    # The switch succeeded and the close of its statement fails: that is a warning, the
    # connection is handed to the operation.
    import logging
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.close.side_effect = RuntimeError('statement close failed')

    with caplog.at_level(logging.WARNING):
      assert jdbc._open_connection() is conn

    assert len([r for r in caplog.records if 'A statement of a connection could not be closed' in r.getMessage()]) == 1
    assert 'statement close failed' not in ' '.join(r.getMessage() for r in caplog.records)
    conn.close.assert_not_called()

  def test_an_interrupt_while_the_statement_of_a_good_switch_is_closed_closes_the_connection(self):
    # The switch succeeded and the close of its statement is interrupted: the connection is
    # closed before the interrupt goes on.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    conn.createStatement.return_value.close.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
      jdbc._open_connection()

    conn.close.assert_called_once_with()

  def test_an_interrupt_while_the_statement_of_the_switch_is_closed_leaves_nothing_open(self):
    # The switch is interrupted, and the close of its statement is interrupted too: the
    # connection is closed all the same before the interrupt goes on.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.execute.side_effect = KeyboardInterrupt()
    statement.close.side_effect = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
      self._connect(jdbc)

    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_without_a_session_user_nothing_is_executed(self):
    jdbc = self._jdbc(username='hue', kerberos=True)

    self._connect(jdbc)

    jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value.createStatement.assert_not_called()

  def test_without_kerberos_the_connection_is_opened_as_before(self):
    jdbc = self._jdbc()

    self._connect(jdbc).assert_called_once_with(jdbc.db_url, None, None)

  def test_an_access_denied_of_a_kerberos_engine_is_not_an_auth_form(self):
    # The ticket authenticated; what is denied is a right on the engine (the EXECUTE AS switch
    # without the IMPERSONATE right). A password would not help, so the error passes as it is.

    class DriverError(Exception):
      pass
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='viewer')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    conn.createStatement.return_value.execute.side_effect = DriverError(
        'Access denied; you need (at least one of) the IMPERSONATE privilege(s) on USER viewer')

    with pytest.raises(DriverError, match='IMPERSONATE'):
      jdbc.test_connection()

  def _jdbc_for_a_query(self):
    # A Jdbc of this class on a mocked gateway, its one connection answering one statement.
    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    manager = jdbc.gateway.jvm.java.sql.DriverManager
    conn = manager.getConnection.return_value
    statement = conn.createStatement.return_value
    statement.execute.return_value = True
    result_set = statement.getResultSet.return_value
    result_set.next.return_value = False
    result_set.getMetaData.return_value.getColumnCount.return_value = 1
    return jdbc, manager, conn, statement

  def test_every_operation_logs_in_and_switches_the_session_on_its_own_connection(self):
    # A connection is opened for one operation: the login by the ticket and the switch of the
    # session belong to that operation, and the connection is closed with it.
    jdbc, manager, conn, statement = self._jdbc_for_a_query()

    query_and_fetch(jdbc, 'SELECT 1')

    manager.getConnection.assert_called_once_with('jdbc:mariadb://sr:9030/', 'hue', None)
    assert [call[0][0] for call in statement.execute.call_args_list] == [
        "EXECUTE AS 'alice'@'%' WITH NO REVERT", 'SELECT 1']
    conn.close.assert_called_once_with()
    assert jdbc.conn is None

  def test_an_access_denied_of_a_kerberos_engine_is_not_an_auth_form_in_a_query(self):
    # The switch of the session succeeds, the query itself is refused: the error of the engine
    # reaches the user, and no form for a password opens.
    class DriverError(Exception):
      pass

    jdbc = self._jdbc(username='hue', kerberos=True, session_user='alice')
    conn = jdbc.gateway.jvm.java.sql.DriverManager.getConnection.return_value
    statement_of_the_switch = MagicMock(name='statement_of_the_switch')
    statement_of_the_query = MagicMock(name='statement_of_the_query')
    conn.createStatement.side_effect = [statement_of_the_switch, statement_of_the_query]
    statement_of_the_query.execute.side_effect = DriverError(
        'Access denied; you need (at least one of) the SELECT privilege(s)')

    with pytest.raises(DriverError, match='SELECT privilege'):
      query_and_fetch(jdbc, 'SELECT 1')

    statement_of_the_switch.execute.assert_called_once_with("EXECUTE AS 'alice'@'%' WITH NO REVERT")
    statement_of_the_query.execute.assert_called_once_with('SELECT 1')
    statement_of_the_switch.close.assert_called_once_with()
    statement_of_the_query.close.assert_called_once_with()
    conn.close.assert_called_once_with()

  def test_an_access_denied_of_another_engine_still_asks_for_the_password(self):
    jdbc = self._jdbc(username='u', password='p')
    jdbc.gateway.jvm.java.sql.DriverManager.getConnection.side_effect = Exception('Access denied for user')

    with pytest.raises(AuthenticationRequired):
      query_and_fetch(jdbc, 'SELECT 1')
