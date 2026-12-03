import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from fractions import Fraction

def binary(name):
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
    bundled = root / 'bin' / (name + ('.exe' if os.name == 'nt' else ''))
    found = str(bundled) if bundled.exists() else shutil.which(name)
    if not found:
        raise RuntimeError(f"Не найден {name}. Установите полную сборку приложения.")
    return found

@contextmanager
def process_log(args, log_path):
    with Path(log_path).open('a+b') as log:
        log.seek(0, os.SEEK_END)
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        log.write(f'\n[{now}] {json.dumps(args, ensure_ascii=False)}\n'.encode('utf-8'))
        log.flush()
        yield log, log.tell()


def finish_process_log(log, start, returncode):
    end = log.seek(0, os.SEEK_END)
    log.seek(max(start, end - 4000))
    detail = log.read().decode('utf-8', errors='replace').strip()
    log.write(f'\nКод завершения: {returncode}\n'.encode('utf-8'))
    return detail


def run_process(args, *, timeout, log_path=None):
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    if log_path is None:
        process = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=flags)
        return process, process.stderr[-4000:].decode('utf-8', errors='replace').strip()
    with process_log(args, log_path) as (log, start):
        try:
            process = subprocess.run(args, stdout=subprocess.PIPE, stderr=log, timeout=timeout,
                                     creationflags=flags)
        except subprocess.TimeoutExpired:
            finish_process_log(log, start, f'тайм-аут ({timeout} с)')
            raise
        detail = finish_process_log(log, start, process.returncode)
    return process, detail


def run(args, timeout=30, *, log_path=None):
    p, detail = run_process(args, timeout=timeout, log_path=log_path)
    if p.returncode:
        raise RuntimeError(f'{Path(args[0]).name} завершился с кодом {p.returncode}.\n{detail}'.strip())
    return p.stdout.decode('utf-8', errors='replace')

def fingerprint(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

def probe(path, *, strict_fps=False, log_path=None):
    data = json.loads(run([binary('ffprobe'), '-v','error','-show_format','-show_streams','-of','json',str(path)],
                          log_path=log_path))
    videos = [s for s in data['streams'] if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic')]
    if not videos:
        raise ValueError('В файле нет видеопотока')
    v = videos[0]
    duration = float(data['format'].get('duration', v.get('duration',0)))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Не удалось определить длительность')
    try:
        video_duration = float(v['duration'])
        if not math.isfinite(video_duration) or video_duration <= 0:
            video_duration = duration
    except (KeyError, TypeError, ValueError):
        video_duration = duration
    rotation = int(float(v.get('tags',{}).get('rotate',0)))
    for side in v.get('side_data_list',[]):
        rotation = int(side.get('rotation',rotation))
    w,h = v['width'],v['height']
    sar = v.get('sample_aspect_ratio','1:1')
    try:
        w = round(w * float(Fraction(sar.replace(':','/'))))
    except (ValueError, ZeroDivisionError):
        pass
    if rotation % 180:
        w,h = h,w
    try:
        fps = float(Fraction(v['avg_frame_rate']))
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError('Недопустимая частота кадров')
    except (KeyError, ValueError, ZeroDivisionError):
        if strict_fps:
            raise ValueError('Не удалось проверить частоту кадров результата') from None
        fps = 30
    return dict(duration_us=round(duration*1e6), video_duration_us=round(video_duration*1e6),
                width=w, height=h, coded_width=v['width'], coded_height=v['height'], fps=fps,
                size=Path(path).stat().st_size, video_codec=v['codec_name'], video_index=v['index'],
                format_name=data['format']['format_name'],
                rotation=rotation, sar=sar, audio=[dict(index=s['index'], codec=s['codec_name'],
                title=s.get('tags',{}).get('title',f"Дорожка {s['index']}"))
                for s in data['streams'] if s['codec_type']=='audio'])


def validate_mp4_file(path, *, strict_fps=False, log_path=None):
    path = Path(path)
    try:
        info = path.stat()
    except FileNotFoundError as error:
        raise RuntimeError(f'Файл MP4 не создан: {path.name}') from error
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise RuntimeError(f'Файл MP4 пуст или недоступен: {path.name}')
    try:
        metadata = probe(path, strict_fps=strict_fps, log_path=log_path)
        if 'mp4' not in metadata['format_name'].split(','):
            raise ValueError('Неверный формат контейнера')
        return metadata
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f'Проверка MP4 не пройдена: {path.name} ({info.st_size} байт).\n{error}') from error
