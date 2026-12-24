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

from django.utils.translation import gettext as _, gettext_lazy as _t

from desktop.conf import coerce_database
from desktop.lib.conf import Config, ConfigSection, UnspecifiedConfigSection, coerce_bool, coerce_json_dict, coerce_password_from_script

DATABASES = UnspecifiedConfigSection(
  key="databases",
  help=_t("RDBMS server configurations."),
  each=ConfigSection(
    help=_t("RDBMS server configuration."),
    members=dict(
      NICE_NAME=Config(
        key='nice_name',
        help=_t('Nice name of server.'),
        type=str,
        default=None,
      ),
      NAME=Config(
        key='name',
        help=_t('Database name or path to database file. If provided, then choosing other databases will not be permitted.'),
        type=str,
        default='',
      ),
      ENGINE=Config(
        key='engine',
        help=_t('Database engine, such as postgresql_psycopg2, mysql, or sqlite3.'),
        type=coerce_database,
        default='django.db.backends.sqlite3',
      ),
      USER=Config(
        key='user',
        help=_t('Database username.'),
        type=str,
        default='',
      ),
      PASSWORD=Config(
        key='password',
        help=_t('Database password.'),
        type=str,
        default='',
      ),
      PASSWORD_SCRIPT=Config(
        key='password_script',
        help=_t('Execute this script to produce the database password. This will be used when `password` is not set.'),
        type=coerce_password_from_script,
        default=None,
      ),
      HOST=Config(
        key='host',
        help=_t('Database host.'),
        type=str,
        default='',
      ),
      PORT=Config(
        key='port',
        help=_t('Database port.'),
        type=int,
        default=0,
      ),
      OPTIONS=Config(
        key='options',
        help=_t('Database options to send to the server when connecting.'),
        type=coerce_json_dict,
        default='{}'
      )
    )
  )
)


def config_validator(user):
  res = []

  for server in DATABASES:
    if not DATABASES[server].NAME.get():
      engine = DATABASES[server].ENGINE.get().split('.')[-1]
      if engine in ('sqlite', 'sqlite3'):
        res.append((DATABASES[server].NAME, _("Database name should not be empty for the SQLite backend.")))
      if engine == 'oracle':
        res.append((
          DATABASES[server].NAME, _("Database name should not be empty for the Oracle backend. It should be the SID of your database.")))
      if engine in ('postgresql_psycopg2', 'postgresql'):
        res.append((DATABASES[server].NAME, _("Database name should not be empty for the PostgreSQL backend.")))

  return res


def get_server_choices():
  return [(alias, DATABASES[alias].NICE_NAME.get() or alias) for alias in DATABASES]


def get_connector_name(name):
  engine = DATABASES[name].ENGINE.get().split('.')[-1] if name in DATABASES else None
  return {
    'sqlite': 'sqlite',
    'sqlite3': 'sqlite',
    'postgresql_psycopg2': 'postgresql',
    'postgresql': 'postgresql',
    'mysql': 'mysql'
  }.get(engine, name)


def get_database_password(name):
  """
  Return the configured database password.
  """

  password = DATABASES[name].PASSWORD.get()
  if not password:
    password = DATABASES[name].PASSWORD_SCRIPT.get()

  return password


def get_jdbc_ssl_password():
  """Get the password of the truststore: the environment first, then the script."""

  password = os.environ.get('HUE_JDBC_TRUSTSTORE_PASSWORD')
  if password:
    return password

  return SSL.PASSWORD_SCRIPT.get()


SSL = ConfigSection(
  key='ssl',
  help=_t('TLS for the connections of the JDBC interface: the parameters of the driver are appended to every '
          'JDBC URL that carries no ssl parameters of its own. Three families: jdbc:hive2://, jdbc:kyuubi:// and '
          'jdbc:impala:// get ssl=true, sslTrustStore and trustStorePassword. jdbc:mysql:// gets sslMode=VERIFY_CA, '
          'trustCertificateKeyStoreUrl and trustCertificateKeyStorePassword. jdbc:mariadb:// gets '
          'sslMode=VERIFY_CA, trustStore and trustStorePassword. The truststore has to be a JKS file. An '
          'empty cacerts verifies the engines against the truststore of the JVM. For the first family '
          'cacerts and password cannot hold a semicolon or whitespace, and for jdbc:mariadb:// an ampersand or '
          'whitespace: their drivers cannot carry it. With the section off, unless the URL carries its own TLS '
          'settings, the MySQL driver still encrypts a connection the server offers TLS for and verifies '
          'nothing, and the MariaDB driver speaks plaintext.'),
  members=dict(
    ENABLED=Config(
      key="enabled",
      help=_t("Append the ssl parameters to the JDBC connections."),
      type=coerce_bool,
      default=False
    ),
    CACERTS=Config(
      key="cacerts",
      help=_t("Path to the JKS truststore with the certificates of the engines. Empty uses the truststore of the JVM."),
      type=str,
      default=''
    ),
    PASSWORD=Config(
      key="password",
      help=_t("Password of the truststore of the JDBC engines' certificates. When the key is absent the value "
              "comes from HUE_JDBC_TRUSTSTORE_PASSWORD, then from password_script. A key that is present and empty "
              "means no password."),
      private=True,
      secret=True,
      dynamic_default=get_jdbc_ssl_password
    ),
    PASSWORD_SCRIPT=Config(
      key="password_script",
      help=_t("Execute this script to produce the truststore password. This will be used when password is not set "
              "and HUE_JDBC_TRUSTSTORE_PASSWORD is empty."),
      private=True,
      secret=True,
      type=coerce_password_from_script,
      default=None
    ),
  )
)
