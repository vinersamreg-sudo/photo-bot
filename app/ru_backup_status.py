"""Bounded, non-secret recovery progress for systemd failure notifications."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import traceback

SAMARA = timezone(timedelta(hours=4))
STATUS = Path('/var/lib/ravuna-ru-recovery/attempt-status.json')
CAPACITY_S3_STAGES = {
    'get-bucket-versioning': 'capacity_versioning',
    'list-multipart-uploads': 'capacity_multipart_inventory',
    'list-objects-v2': 'capacity_object_inventory',
}
STAGES = {
    'configuration': 'проверка конфигурации',
    'lock': 'блокировка резервирования',
    'storage_preflight': 'предварительная проверка хранилища',
    'capacity_versioning': 'проверка версионирования S3 (GetBucketVersioning)',
    'capacity_multipart_inventory': 'поиск незавершённых загрузок S3 (ListMultipartUploads)',
    'capacity_object_inventory': 'подсчёт занятости S3 (ListObjectsV2)',
    'rotation_journal': 'чтение журнала ротации',
    'timer_guard': 'подтверждение запуска таймером',
    'archive_create': 'создание зашифрованного архива',
    'local_restore': 'локальная проверка восстановления',
    'upload': 'загрузка в REG.Облако',
    's3_readback': 'скачивание из REG.Облака',
    'object_inventory': 'проверка наличия и размеров архивов в REG.Облаке',
    'archive_integrity': 'проверка SHA-256 архива',
    'remote_restore': 'полная проверка восстановления из REG.Облака',
    'publish': 'публикация журнала ротации',
    'retire': 'завершение безопасной ротации',
    'freshness': 'проверка свежести копий',
    'complete': 'завершено',
    'unknown': 'этап не установлен',
}
REASONS = {
    'timer_evidence': 'Не удалось подтвердить свежий запуск штатным таймером; копии сохранены',
    'catalog': 'Журнал ротации отсутствует, повреждён или не согласован; удаление запрещено',
    'quota': 'Недостаточно безопасного запаса для новой копии; существующие копии сохранены',
    'disk': 'Недостаточно свободного места для безопасного создания и восстановления',
    'configuration': 'Конфигурация или защищённые реквизиты не прошли предварительную проверку',
    'lock': 'Другая операция удерживает блокировку резервирования',
    'stale': 'За ожидаемый день нет свежей полностью проверенной копии',
    'incomplete': 'Журнал не подтверждает две точки без незавершённой ротации',
    'integrity': 'Не совпали контрольные данные или не пройдена проверка восстановления',
    'object_missing': 'Архив из журнала не найден в REG.Облаке',
    'access_denied': 'Хранилище отклонило доступ; проверьте права служебного профиля',
    'transport': 'Не завершён обмен с хранилищем; опубликованные копии сохранены',
    'capacity_deadline': 'Исчерпан общий лимит времени запросов проверки ёмкости S3',
    'capacity_request_timeout': 'Запрос проверки ёмкости S3 завершился по тайм-ауту',
    'systemd_timeout': 'systemd остановил проверку по тайм-ауту службы',
    'systemd_signal': 'Проверка прервана сигналом завершения процесса',
    'systemd_oom_kill': 'Проверка остановлена из-за нехватки памяти',
    'systemd_watchdog': 'Проверка остановлена watchdog systemd',
    'permissions': 'Система отклонила локальную файловую операцию; сохранённые копии не заменены',
    'unknown': 'Операция завершилась ошибкой; безопасный код и этап записаны в журнале',
}


def next_attempt(now, command='daily'):
    local = now.astimezone(SAMARA)
    slots = {'watchdog': ((6, 5),), 'capacity': ((7, 15), (19, 15))}.get(command, ((3, 0), (4, 30)))
    for day in (local.date(), local.date() + timedelta(days=1)):
        for hour, minute in slots:
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=SAMARA)
            if candidate > local:
                return candidate.isoformat()


def read_status(path=STATUS):
    try:
        path = Path(path)
        meta = path.lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_size > 8192
                or (os.name == 'posix' and meta.st_mode & 0o077)):
            return {}
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) and value.get('version') == 1 else {}
    except (OSError, ValueError, TypeError):
        return {}


def safe_reason(exc, stage):
    # Exact known messages or bounded machine classifications only. Never emit str(exc).
    message = str(exc)
    if message == 'Scheduled rotation lacks fresh timer evidence':
        return 'timer_evidence'
    if message in {'Scheduled quota recovery is missing, stale or incomplete',
                   'Scheduled RU recovery is missing, stale or incomplete'}:
        return 'stale'
    if message == 'Quota watchdog catalog is incomplete':
        return 'incomplete'
    if getattr(exc, 'kind', None) == 'duplicate_polling_instance':
        return 'lock'
    reason = getattr(exc, 'reason', None)
    if stage in CAPACITY_S3_STAGES.values():
        if reason == 'capacity_deadline':
            return reason
        if reason in {'connect_timeout', 'read_timeout', 'request_timeout', 'process_timeout'}:
            return 'capacity_request_timeout'
    if reason == 'access_denied':
        return 'access_denied'
    if reason in {'quota', 'insufficient_capacity_or_balance', 'entity_too_large'}:
        return 'quota'
    if reason == 'checksum' or message == 'Quota recovery object size mismatch':
        return 'integrity'
    if message in {'Quota recovery object is missing', 'Quota recovery point is missing',
                   'A published recovery point is missing', 'Published quota recovery point is missing'}:
        return 'object_missing'
    if isinstance(exc, PermissionError):
        return 'permissions'
    if isinstance(exc, OSError) and exc.errno == 28:
        return 'disk'
    if reason is not None:
        return 'transport'
    if message in {'RU recovery disk headroom is below 16 GiB',
                   'Recovery capacity preflight failed (reason=no_space_left)'}:
        return 'disk'
    if message in {'Not enough space for a third archive; both copies preserved',
                   'Preserved verified points; safe replacement capacity is required'}:
        return 'quota'
    if stage == 'rotation_journal':
        return 'catalog'
    if stage in {'local_restore', 'remote_restore', 's3_readback', 'archive_integrity'}:
        return 'integrity'
    if stage in {'configuration', 'storage_preflight'}:
        return 'configuration'
    return 'unknown'


class Attempt:
    def __init__(self, command, start, path=None):
        self._lock = threading.Lock()
        self.path = Path(path) if path is not None else STATUS.with_name('attempt-' + command + '.json')
        previous = read_status(self.path) or read_status(STATUS)
        self.value = {k: previous[k] for k in ('last_snapshot_at', 'last_restore_verified_at', 'verified_points',
                       'last_verified_sha256', 'restore_proof',
                       'catalog_observed_at') if k in previous}
        self.value.update(version=1, command=command, started_at=start.isoformat(),
                          status='running', stage='configuration', reason='unknown')
        invocation = os.environ.get('INVOCATION_ID', '') if command == 'capacity' else ''
        if re.fullmatch(r'[0-9a-f]{32}', invocation):
            self.value['invocation_id'] = invocation
        self.save()

    def save(self):
        self.value['updated_at'] = datetime.now(timezone.utc).isoformat()
        try:
            fd, name = tempfile.mkstemp(prefix='.attempt-status-', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    os.fchmod(stream.fileno(), 0o600) if hasattr(os, 'fchmod') else None
                    json.dump(self.value, stream, separators=(',', ':'))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
        except OSError:
            # Monitoring metadata must not suppress a real backup or its original error.
            print(json.dumps({'backup_status_receipt': 'unavailable'}), flush=True)

    def enter(self, stage):
        stage = stage if stage in STAGES else 'unknown'
        # Multipart workers share this receipt. Persist a transition once,
        # rather than concurrently renaming/chmodding it for every part.
        with self._lock:
            if self.value['stage'] != stage:
                self.value['stage'] = stage
                self.save()

    def observe(self, catalog):
        points = catalog.get('points', [])
        snapshot = verified = None
        if points:
            point = points[0]  # catalog order, not highest timestamp from an unrelated point
            name = point.get('name')
            try:
                stamp = datetime.fromisoformat(point['verified_at'])
                if stamp.utcoffset() is not None:
                    verified = stamp.isoformat()
                if name:
                    snapshot = datetime.strptime(name, 'ravuna-recovery-%Y%m%dT%H%M%S%fZ.tar.gz.enc').replace(tzinfo=timezone.utc).isoformat()
            except (KeyError, ValueError, TypeError):
                pass
        self.value.update(verified_points=len(points),
                          last_snapshot_at=snapshot, last_restore_verified_at=verified,
                          last_verified_sha256=points[0].get('sha256') if points else None,
                          catalog_observed_at=datetime.now(timezone.utc).isoformat())
        self.save()

    def restore_completed(self, proof, digest, completed_at):
        # Local receipt only; never changes the cloud catalog or rotation protocol.
        self.value['restore_proof'] = {'snapshot': proof['backup_timestamp'], 'sha256': digest,
                                       'completed_at': completed_at.isoformat()}
        self.save()

    def finish(self, exc=None):
        self.value.update(status='failed' if exc else 'success',
                          reason=safe_reason(exc, self.value['stage']) if exc else None)
        if not exc:
            self.value['stage'] = 'complete'
        self.save()


def failure_diagnostics(exc):
    allowed = {'ru_recovery.py', 'ru_quota_rotation.py', 'ru_backup_status.py', 'backup.py'}
    frames = [frame for frame in traceback.extract_tb(exc.__traceback__)
              if Path(frame.filename).name in allowed]
    location = (f'{Path(frames[-1].filename).name}:{frames[-1].name}:{frames[-1].lineno}'
                if frames else None)
    # Do not include exception text, filenames involved in I/O, arguments or locals.
    return {'errno': getattr(exc, 'errno', None), 'code_location': location}


def alert_context(command, now, path=None, *, interruption=None, invocation_id=None):
    path = Path(path) if path is not None else STATUS.with_name('attempt-' + command + '.json')
    value = read_status(path)
    if value.get('command') != command:
        value = {}
    current = False
    try:
        age = now - datetime.fromisoformat(value['updated_at'])
        current = value.get('status') == 'failed' and timedelta() <= age <= timedelta(minutes=5)
    except (KeyError, ValueError, TypeError):
        pass
    result = {'stage': value.get('stage', 'unknown'), 'reason': value.get('reason', 'unknown'),
              'current_failure': current, 'next_attempt_at': next_attempt(now, command)}
    if command == 'capacity' and interruption is not None:
        # A terminated process cannot finalize its receipt. Bind the last stage
        # to the failed invocation, never to an earlier run of the timer.
        same_run = (bool(re.fullmatch(r'[0-9a-f]{32}', invocation_id or ''))
                    and value.get('invocation_id') == invocation_id)
        result.update(stage=value.get('stage', 'unknown') if same_run else 'unknown',
                      reason=interruption, current_failure=True)
    if not isinstance(result['stage'], str) or result['stage'] not in STAGES:
        result['stage'] = 'unknown'
    if not isinstance(result['reason'], str) or result['reason'] not in REASONS:
        result['reason'] = 'unknown'
    for field in ('last_snapshot_at', 'last_restore_verified_at', 'catalog_observed_at'):
        try:
            stamp = datetime.fromisoformat(value[field])
            if stamp.tzinfo and stamp <= now:
                result[field] = stamp.isoformat()
        except (KeyError, ValueError, TypeError):
            pass
    verified = value.get('last_restore_verified_at')
    try:
        proof = (value if command == 'daily'
                 else read_status(path.with_name('attempt-daily.json')))['restore_proof']
        completed = datetime.fromisoformat(proof['completed_at'])
        if (datetime.fromisoformat(proof['snapshot']) == datetime.fromisoformat(value['last_snapshot_at'])
                and proof['sha256'] == value.get('last_verified_sha256')
                and datetime.fromisoformat(proof['snapshot']) <= completed <= datetime.fromisoformat(verified) <= now):
            result['last_restore_completed_at'] = completed.isoformat()
    except (KeyError, ValueError, TypeError):
        pass
    count = value.get('verified_points')
    if type(count) is int and 0 <= count <= 3:
        result['verified_points'] = count
    return result


def recovery_alert_text(context):
    context = context if isinstance(context, dict) else {}
    stage_key, reason_key = context.get('stage'), context.get('reason')
    stage = STAGES.get(stage_key, STAGES['unknown']) if isinstance(stage_key, str) else STAGES['unknown']
    reason = REASONS.get(reason_key, REASONS['unknown']) if isinstance(reason_key, str) else REASONS['unknown']
    def stamp(field):
        try:
            value = datetime.fromisoformat(context[field])
            return value.astimezone(SAMARA).strftime('%d.%m.%Y %H:%M:%S') if value.tzinfo else 'нет подтверждения'
        except (KeyError, TypeError, ValueError):
            return 'нет подтверждения'
    count = context.get('verified_points')
    count = str(count) if type(count) is int and 0 <= count <= 3 else 'не подтверждено'
    return (f'Этап: {stage}.\nПричина: {reason}.\n'
            f'Снимок создан: {stamp("last_snapshot_at")}.\n'
            f'Проверка восстановления завершена: {stamp("last_restore_completed_at")}.\n'
            f'Подтверждение восстановления в журнале S3: {stamp("last_restore_verified_at")}.\n'
            f'Сохранено проверенных копий по журналу: {count}.\n'
            f'Следующая автоматическая попытка: {stamp("next_attempt_at")}.\nВремя: Самара (UTC+4).')
