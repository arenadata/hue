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
import io
import os
import stat
import logging
from datetime import datetime
from urllib.parse import urlparse

import redis

from desktop.conf import TASK_SERVER_V2
from desktop.lib.django_util import JsonResponse
from desktop.lib.temp_paths import ARCHIVE_UPLOAD_TEMPDIR_KEY, NUL_CHARACTER, validate_archive_tempdir
from desktop.lib.upload_lifecycle import (
  UploadLifecycleError,
  is_safe_upload_id,
  validate_upload_owner,
)
from filebrowser.conf import ARCHIVE_UPLOAD_TEMPDIR

LOG = logging.getLogger()


DEFAULT_WRITE_SIZE = 1024 * 1024 * 128

CHUNK_DESTINATION_SCHEMES = ('hdfs', 's3a', 'abfs', 'ofs', 'local')
INVALID_ARCHIVE_TEMPDIR_MESSAGE = 'Invalid %s configuration' % ARCHIVE_UPLOAD_TEMPDIR_KEY
UPLOAD_OWNERSHIP_ERROR_MESSAGE = 'Upload belongs to another user'
UPLOAD_REPLAY_ERROR_MESSAGE = 'Upload id has already been used'


class UploadPartError(Exception):
  pass


def validate_chunk_destination(destination):
  if not destination or not isinstance(destination, str):
    raise ValueError('Invalid upload destination')

  destination = destination.strip()
  if not destination:
    raise ValueError('Invalid upload destination')
  if NUL_CHARACTER in destination or '\\' in destination:
    raise ValueError('Invalid upload destination')
  if destination.startswith('/'):
    return destination

  scheme = destination.split(':', 1)[0].lower() if ':' in destination else None
  if scheme not in CHUNK_DESTINATION_SCHEMES:
    raise ValueError('Unsupported upload destination scheme')

  remainder = destination[len(scheme) + 1:]
  if not remainder.startswith('/'):
    raise ValueError('Invalid upload destination')
  return destination


def validate_chunk_filename(filename):
  if not filename or not isinstance(filename, str):
    raise ValueError('Invalid upload filename')
  if len(filename.encode('utf-8')) > 255:
    raise ValueError('Upload filename is too long')
  if filename in ('.', '..') or '/' in filename or '\\' in filename:
    raise ValueError('Invalid upload filename')
  if any(ord(character) < 32 or ord(character) == 127 for character in filename):
    raise ValueError('Invalid upload filename')
  return filename


def validate_upload_id(upload_id):
  if not is_safe_upload_id(upload_id):
    raise ValueError('Invalid upload id')
  return upload_id


def validate_total_parts(totalparts):
  if not isinstance(totalparts, int) or isinstance(totalparts, bool) or totalparts < 1:
    raise ValueError('Invalid number of upload parts')
  return totalparts


def get_archive_upload_tempdir(create=False):
  validation = validate_archive_tempdir(ARCHIVE_UPLOAD_TEMPDIR.get(), create=create)
  if not validation.valid:
    raise ValueError('%s: %s' % (INVALID_ARCHIVE_TEMPDIR_MESSAGE, '; '.join(validation.errors)))
  return validation.path


def get_upload_part_paths(upload_id, totalparts):
  upload_id = validate_upload_id(upload_id)
  totalparts = validate_total_parts(totalparts)
  directory = get_archive_upload_tempdir()
  return [os.path.join(directory, f'{upload_id}_{index}') for index in range(totalparts)]


def get_upload_part_path(upload_id, part_index):
  upload_id = validate_upload_id(upload_id)
  if not isinstance(part_index, int) or isinstance(part_index, bool) or part_index < 0:
    raise ValueError('Invalid upload part index')
  return os.path.join(get_archive_upload_tempdir(), f'{upload_id}_{part_index}')


def get_upload_part_size(upload_id, totalparts, part_index):
  validate_total_parts(totalparts)
  if not isinstance(part_index, int) or isinstance(part_index, bool) or not 0 <= part_index < totalparts:
    raise ValueError('Invalid upload part index')
  part_path = get_upload_part_path(upload_id, part_index)
  try:
    part_stat = os.lstat(part_path)
  except FileNotFoundError:
    return None
  if not stat.S_ISREG(part_stat.st_mode):
    return None
  return part_stat.st_size


def validate_upload_part(upload_id, totalparts, part_index, expected_size=None):
  size = get_upload_part_size(upload_id, totalparts, part_index)
  if size is None:
    raise UploadPartError('Upload part was not stored')
  if expected_size is not None and size != expected_size:
    raise UploadPartError('Upload part size mismatch')
  return size


def get_expected_chunk_part_size(qqchunksize, qqtotalfilesize):
  return qqchunksize if qqchunksize > 0 else qqtotalfilesize


def calculate_total_size(uuid, totalparts):
  total = 0
  files = get_upload_part_paths(uuid, totalparts)
  for file_path in files:
    try:
      part_stat = os.lstat(file_path)
    except FileNotFoundError:
      LOG.error(f"calculate_total_size: The file '{file_path}' does not exist.")
      continue
    except OSError as e:
      LOG.error(f"calculate_total_size: For the file '{file_path}' error occurred: {e}")
      continue
    if not stat.S_ISREG(part_stat.st_mode):
      LOG.error(f"calculate_total_size: The path '{file_path}' is not a regular file.")
      continue
    total += part_stat.st_size
  return total


def cleanup_upload_chunks(uuid, totalparts, user=None):
  if not uuid or totalparts is None:
    return
  try:
    if user is not None:
      validate_upload_owner(get_archive_upload_tempdir(), uuid, user)
    files = get_upload_part_paths(uuid, totalparts)
  except (ValueError, UploadLifecycleError) as error:
    LOG.warning("Refusing to clean upload chunks for upload id '%s': %s", uuid, error)
    return
  for file_path in files:
    try:
      os.remove(file_path)
    except FileNotFoundError:
      continue
    except OSError as error:
      LOG.warning("Failed to remove temporary upload chunk '%s': %s", file_path, error)


def cleanup_upload_part(part_info):
  if part_info is None:
    return
  if not isinstance(part_info, dict):
    LOG.warning('Refusing to clean malformed stored upload part metadata: %r', part_info)
    return
  upload_id = part_info.get('upload_id')
  part_index = part_info.get('part_index')
  if (
    not upload_id
    or not isinstance(part_index, int)
    or isinstance(part_index, bool)
    or part_index < 0
  ):
    LOG.warning('Refusing to clean malformed stored upload part metadata: %r', part_info)
    return
  try:
    part_path = get_upload_part_path(upload_id, part_index)
  except ValueError as error:
    LOG.warning("Refusing to clean stored upload part for upload id '%s': %s", upload_id, error)
    return
  expected_device = part_info.get('device')
  expected_inode = part_info.get('inode')
  expected_size = part_info.get('size')
  if any(
    not isinstance(value, int) or isinstance(value, bool)
    for value in (expected_device, expected_inode, expected_size)
  ):
    LOG.warning('Refusing to clean stored upload part without identity metadata: %r', part_info)
    return
  try:
    part_stat = os.lstat(part_path)
  except FileNotFoundError:
    return
  except OSError as error:
    LOG.warning("Failed to inspect stored upload part '%s': %s", part_path, error)
    return
  if expected_device != part_stat.st_dev:
    LOG.warning("Refusing to clean replaced upload part '%s': device changed", part_path)
    return
  if expected_inode != part_stat.st_ino:
    LOG.warning("Refusing to clean replaced upload part '%s': inode changed", part_path)
    return
  if expected_size != part_stat.st_size:
    LOG.warning("Refusing to clean replaced upload part '%s': size changed", part_path)
    return
  try:
    os.remove(part_path)
  except FileNotFoundError:
    return
  except OSError as error:
    LOG.warning("Failed to remove stored upload part '%s': %s", part_path, error)


def generate_chunks(uuid, totalparts, default_write_size=DEFAULT_WRITE_SIZE):
  fp = io.BytesIO()
  total = 0
  files = get_upload_part_paths(uuid, totalparts)
  try:
    for file_path in files:
      descriptor = os.open(file_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
      with os.fdopen(descriptor, 'rb') as f:
        while True:
          # Read the file in portions, e.g., 1MB at a time
          portion = f.read(1 * 1024 * 1024)
          if not portion:
            break
          fp.write(portion)
          total = total + len(portion)
          # If buffer size is more than 128MB, yield the chunk
          if fp.tell() >= default_write_size:
            fp.seek(0)
            yield fp, total
            fp.close()
            fp = io.BytesIO()
    # Yield any remaining data in the buffer
    if fp.tell() > 0:
      fp.seek(0)
      yield fp, total + fp.tell()
      fp.close()
    # chances are the chunk is zero and we never yielded
    else:
      fp.close()
  finally:
    try:
      fp.close()
    except OSError:
      pass
    cleanup_upload_chunks(uuid, totalparts)


def parse_broker_url(broker_url):
  parsed_url = urlparse(broker_url)
  host = parsed_url.hostname
  port = parsed_url.port
  db = int(parsed_url.path.lstrip('/'))
  return redis.Redis(host=host, port=port, db=db)


def get_available_space_for_file_uploads(request):
  redis_client = parse_broker_url(TASK_SERVER_V2.BROKER_URL.get())
  try:
    upload_available_space = int(redis_client.get('upload_available_space'))
    if upload_available_space is None:
      raise ValueError("upload_available_space key not set in Redis")
    return JsonResponse({'upload_available_space': upload_available_space})
  except Exception as e:
    LOG.exception("Failed to get available space: %s", str(e))
    return JsonResponse({'error': str(e)}, status=500)
  finally:
    redis_client.close()


def reserve_space_for_file_uploads(uuid, file_size):
  redis_client = parse_broker_url(TASK_SERVER_V2.BROKER_URL.get())
  try:
    upload_available_space = int(redis_client.get('upload_available_space'))
    if upload_available_space is None:
      raise ValueError("upload_available_space key not set in Redis")
    if upload_available_space >= file_size:
      redis_client.decrby('upload_available_space', file_size)
      redis_client.set(f'upload__{uuid}', file_size)
      redis_client.set(f'upload__{uuid}_timestamp', int(datetime.now().timestamp()))
      return True
    else:
      return False
  except Exception as e:
    LOG.exception("Failed to reserve space: %s", str(e))
    return False
  finally:
    redis_client.close()


def release_reserved_space_for_file_uploads(uuid):
  redis_client = parse_broker_url(TASK_SERVER_V2.BROKER_URL.get())
  try:
    reserved_space = redis_client.get(f'upload__{uuid}')
    if reserved_space:
      file_size = int(redis_client.get(f'upload__{uuid}'))
      redis_client.incrby('upload_available_space', file_size)
      redis_client.delete(f'upload__{uuid}')
      redis_client.delete(f'upload__{uuid}_timestamp')
  except Exception as e:
    LOG.exception("Failed to release reserved space: %s", str(e))
  finally:
    redis_client.close()
