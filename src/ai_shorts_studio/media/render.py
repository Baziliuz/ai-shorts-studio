"""One composition graph shared by preview and export. No shell invocation."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from ai_shorts_studio.media.probe import binary, finish_process_log, process_log, run, validate_mp4_file

MIB = 1024**2
MIN_FREE_DURING_RENDER = 32 * MIB

class Cancelled(Exception):
    pass

def crop(rect):
    return f'crop=iw*{rect.w}:ih*{rect.h}:iw*{rect.x}:ih*{rect.y}'

def fill(w,h):
    return f'scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1'

def fit(w,h):
    return f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1'

def graph(clip, metadata):
    w,h = clip.width,clip.height
    duration = (clip.end_us - clip.start_us) / 1e6
    # FFmpeg autorotates before filters; normalize sample aspect ratio before crop.
    prefix = (
        f"[0:{metadata['video_index']}]trim=end={duration:.6f},"
        "scale=trunc(iw*sar/2)*2:ih,setsar=1"
    )
    parts = []
    if clip.mode == 'source':
        parts.append(f"[0:{metadata['video_index']}]trim=end={duration:.6f}[v]")
    elif clip.mode == 'blur':
        parts += [prefix+' ,split=2[bg][fg]',f'[bg]{fill(w,h)},boxblur=20:2[b]',
                  f'[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[f]',
                  '[b][f]overlay=(W-w)/2:(H-h)/2[v0]']
    elif clip.mode == 'gaming':
        top = int(h*clip.camera_share)//2*2
        parts += [prefix+',split=2[cam][game]', f'[cam]{crop(clip.camera)},{fill(w,top)}[c]',
                  f'[game]{crop(clip.game)},{fit(w,h-top)}[g]', '[c][g]vstack=inputs=2[v0]']
    else:
        parts += [prefix+(','+crop(clip.crop) if clip.mode=='manual' else '')+','+fill(w,h)+'[v0]']
    if clip.mode != 'source':
        parts += [f'[v0]fps=fps={clip.fps:.8f}:start_time=0,format=yuv420p[v]']
    valid = {str(a['index']) for a in metadata['audio']}
    labels = []
    by_index = {}
    for index, volume in clip.audio.items():
        if str(index) not in valid:
            raise ValueError('Аудиодорожка отсутствует в исходнике')
        label = f'a{len(labels)}'
        # Pad delayed or empty track ranges with silence before mixing.
        parts += [
            f'[0:{int(index)}]atrim=end={duration:.6f},volume={float(volume)},'
            f'aresample=48000:async=1:first_pts=0,apad=whole_dur={duration:.6f}[{label}]'
        ]
        labels.append(f'[{label}]')
        by_index[str(index)]=f'[{label}]'
    if labels:
        if clip.duck_game:
            voice=by_index[str(clip.voice_index)]
            games=[v for k,v in by_index.items() if k!=str(clip.voice_index)]
            parts += [voice+'asplit=2[voice][side]',
                      ''.join(games)+f'amix=inputs={len(games)}:normalize=0:duration=longest[games]',
                      '[games][side]sidechaincompress=threshold=0.03:ratio=8:attack=15:release=300[ducked]',
                      '[voice][ducked]amix=inputs=2:normalize=0:duration=longest[mixed]']
        else:
            parts += [''.join(labels)+f'amix=inputs={len(labels)}:normalize=0:duration=longest[mixed]']
        effects='loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,' if clip.normalize_audio else ''
        parts += [f'[mixed]{effects}alimiter=limit=0.95:latency=1[a]']
    return ';'.join(parts), bool(labels)

def encoder_available(encoder):
    try:
        run([binary('ffmpeg'),'-v','error','-f','lavfi','-i','color=s=64x64:r=1',
             '-frames:v','1','-c:v',encoder,'-f','null','-'],timeout=20)
        return True
    except (RuntimeError, subprocess.TimeoutExpired):
        return False

def capabilities():
    filters = run([binary('ffmpeg'),'-hide_banner','-filters'])
    required = ('trim', 'atrim', 'scale', 'crop', 'overlay', 'boxblur', 'vstack',
                'apad', 'amix', 'alimiter', 'fps', 'loudnorm', 'sidechaincompress')
    missing = [x for x in required if f' {x} ' not in filters]
    if missing:
        raise RuntimeError('В FFmpeg отсутствуют фильтры: '+', '.join(missing))
    return {'nvenc':encoder_available('h264_nvenc'), 'software':encoder_available('libx264')}

def choose_encoder(preference='auto'):
    if preference not in ('auto', 'h264_nvenc', 'libx264'):
        raise ValueError('Неизвестный кодировщик H.264')
    available = capabilities()
    if preference != 'libx264' and available['nvenc']:
        return 'h264_nvenc'
    if available['software']:
        return 'libx264'
    raise RuntimeError('Нет доступного кодировщика H.264 для выбранного режима')

def require_disk_space(folder, needed):
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise RuntimeError(f'Недостаточно места на диске: доступно {free / MIB:.1f} МБ, '
                           f'требуется {needed / MIB:.1f} МБ ({folder})')

def check_space(folder, duration, clip, metadata):
    # Estimate a working reserve from the output profile and the source bitrate.
    # The encoder may exceed this estimate on complex scenes, so also monitor free space during encoding.
    output_rate = clip.width * clip.height * clip.fps / 50
    source_rate = metadata.get('size', 0) * 1e6 / metadata['duration_us']
    if source_rate:
        output_rate = min(output_rate, source_rate * 2)
    audio_rate = 192_000 / 8 if clip.audio else 0
    needed = max(128 * MIB, int(duration * (output_rate + audio_rate)))
    require_disk_space(folder, needed)

def validate_export(result, clip, duration, audio):
    if (result['width'], result['height']) != (clip.width, clip.height):
        raise RuntimeError('Разрешение результата отличается от выбранного профиля')
    if abs(result['duration_us'] / 1e6 - duration) > max(.15, 2 / clip.fps):
        raise RuntimeError('Длительность результата отличается от границ клипа')
    if clip.mode != 'source' and abs(result['fps'] - clip.fps) > .01:
        raise RuntimeError('Частота кадров результата отличается от выбранной')
    if result['video_codec'] != 'h264':
        raise RuntimeError('Видеодорожка результата имеет кодек, отличный от H.264')
    if [track['codec'] for track in result['audio']] != (['aac'] if audio else []):
        raise RuntimeError('Проверка звуковой дорожки не пройдена')

class Renderer:
    def __init__(self):
        self.cancelled = threading.Event()
        self.process = None
        self.on_status = lambda message: None

    def cancel(self):
        self.cancelled.set()
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    def render(self, source, clip, metadata, destination, encoder='libx264', progress=lambda x:None,
               _proxy=False, *, log_path=None):
        if self.cancelled.is_set():
            raise Cancelled()
        if not _proxy:
            clip.validate(metadata['duration_us'])
        if clip.fps > metadata['fps'] + .01:
            raise ValueError('Частота экспорта выше исходной. Выберите частоту исходника.')
        destination = Path(destination)
        if destination.exists():
            raise FileExistsError(f'Файл уже существует: {destination}')
        duration = (clip.end_us-clip.start_us)/1e6
        check_space(destination.parent, duration, clip, metadata)
        if encoder == 'auto':
            encoder = choose_encoder()
        filters,audio = graph(clip,metadata)
        args = [binary('ffmpeg'), '-nostdin', '-v', 'info', '-xerror', '-abort_on', 'empty_output']
        if clip.start_us:
            # Accurate input seeking decodes from the preceding keyframe and shifts every track together.
            args += ['-ss', f'{clip.start_us / 1e6:.6f}']
        args += ['-i', str(source), '-filter_complex', filters, '-map', '[v]']
        if audio:
            args += ['-map','[a]','-c:a','aac','-b:a','192k']
        pixel_format = 'yuv420p'
        if clip.mode == 'source':
            args += ['-fps_mode:v', 'passthrough', '-enc_time_base:v', '-1']
            dimensions = (metadata.get('coded_width', clip.width), metadata.get('coded_height', clip.height))
            if any(value % 2 for value in dimensions):
                pixel_format, encoder = 'yuv444p', 'libx264'
        args += ['-c:v',encoder,'-pix_fmt',pixel_format,'-movflags','+faststart','-t',f'{duration:.6f}',
                 '-progress','pipe:1','-nostats','-n']
        return self._write_mp4(args, destination, duration, progress,
                               lambda result: validate_export(result, clip, duration, audio),
                               strict_fps=True, log_path=log_path)

    def _write_mp4(self, args, destination, duration, progress, validate, *, strict_fps=False, log_path=None):
        attempt_dir = Path(tempfile.mkdtemp(prefix='.ai-shorts-render-', dir=destination.parent))
        temporary = attempt_dir / 'result.mp4'
        try:
            self._encode([*args, str(temporary)], attempt_dir, duration, progress, log_path)
            if self.cancelled.is_set():
                raise Cancelled()
            metadata = validate_mp4_file(temporary, strict_fps=strict_fps, log_path=log_path)
            validate(metadata)
            if self.cancelled.is_set():
                raise Cancelled()
            # Atomic no-clobber publication on the same filesystem.
            if os.name == 'nt':
                os.rename(temporary,destination)  # Windows rename rejects an existing destination.
            else:
                os.link(temporary,destination)
            progress(1)
            return str(destination)
        finally:
            # Windows/antivirus can briefly retain the output after process termination.
            for attempt in range(7):
                try:
                    shutil.rmtree(attempt_dir)
                    break
                except PermissionError:
                    if os.name != 'nt' or attempt == 6:
                        raise
                    time.sleep(.05 * 2**attempt)

    def _encode(self, args, attempt_dir, duration, progress, log_path):
        with process_log(args, log_path if log_path is not None else attempt_dir / 'ffmpeg.log') as (errors, log_start):
            if self.cancelled.is_set():
                raise Cancelled()
            process = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=errors, text=True, encoding='utf-8', errors='replace',
                creationflags=0x08000000 if os.name == 'nt' else 0,
            )
            self.process = process
            try:
                if self.cancelled.is_set():
                    raise Cancelled()
                last_space_check = time.monotonic()
                for line in process.stdout:
                    if self.cancelled.is_set():
                        break
                    if line.startswith('out_time_us='):
                        now = time.monotonic()
                        if now - last_space_check >= 1:
                            require_disk_space(attempt_dir, MIN_FREE_DURING_RENDER)
                            last_space_check = now
                        try:
                            elapsed = int(line.split('=', 1)[1]) / 1e6
                        except ValueError:
                            continue
                        progress(min(.99, max(0, elapsed / duration)))
                if self.cancelled.is_set():
                    raise Cancelled()
                process.wait()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
                self.process = None
                detail = finish_process_log(errors, log_start, process.returncode)
            if self.cancelled.is_set():
                raise Cancelled()
            if process.returncode:
                raise RuntimeError(f'FFmpeg не завершил запись MP4 (код {process.returncode}).\n{detail}'.strip())
