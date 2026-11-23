"""Replace an interval of a project's audio while keeping the source video."""

import json
import math
import shutil
from dataclasses import dataclass
from pathlib import Path

from ai_shorts_studio.media.probe import binary, probe, run
from ai_shorts_studio.media.render import Cancelled, Renderer


MICROSECONDS = 1_000_000
MAX_VOICE_ROUNDING_US = 1_000


@dataclass(frozen=True)
class RedubPlan:
    audio_path: Path
    start_us: int
    end_us: int
    original_audio_index: int | None


def probe_voice(path):
    path = Path(path)
    if path.suffix.lower() not in ('.wav', '.wave', '.m4a'):
        raise ValueError('Выберите файл озвучки WAV или M4A.')
    if not path.is_file():
        raise FileNotFoundError('Файл озвучки не найден.')
    data = json.loads(run([
        binary('ffprobe'), '-v', 'error', '-select_streams', 'a:0',
        '-show_entries', 'stream=duration:format=duration', '-of', 'json', str(path),
    ]))
    streams = data['streams']
    if not streams:
        raise ValueError('В файле озвучки нет аудиодорожки.')
    for value in (streams[0].get('duration'), data.get('format', {}).get('duration')):
        try:
            duration = float(value)
        except (ValueError, TypeError):
            continue
        if math.isfinite(duration) and duration > 0:
            return round(duration * MICROSECONDS)
    raise ValueError('Не удалось определить длительность озвучки.')


def seconds(microseconds):
    return f'{microseconds / MICROSECONDS:.6f}'


def audio_graph(plan, window_start, window_end):
    """Use a shared timeline for the export and a short window of its preview."""
    relative_start = max(0, min(window_end, plan.start_us) - window_start)
    relative_end = max(0, min(window_end, plan.end_us) - window_start)
    window_duration = window_end - window_start
    regions = [region for region in (
        (0, relative_start, False), (relative_start, relative_end, True),
        (relative_end, window_duration, False),
    ) if region[0] < region[1]]
    original_count = sum(not is_voice for _, _, is_voice in regions)
    parts = []
    audio_format = (
        'aresample=48000:async=1:first_pts=0,'
        'aformat=sample_fmts=fltp:channel_layouts=stereo'
    )
    keep_original = plan.original_audio_index is not None and original_count
    original_labels = [f'[original{i}]' for i in range(original_count)]
    if keep_original:
        original = f'[0:{plan.original_audio_index}]{audio_format},apad'
        if original_count == 1:
            parts.append(original + original_labels[0])
        else:
            parts.append(original + f',asplit={original_count}' + ''.join(original_labels))
    original_inputs = iter(original_labels)
    labels = []
    for start, end, is_voice in regions:
        label = f'[part{len(labels)}]'
        if is_voice:
            duration = seconds(end - start)
            part = f'[1:a:0]{audio_format},apad,atrim=duration={duration}'
        elif keep_original:
            part = f'{next(original_inputs)}atrim=start={seconds(start)}:end={seconds(end)}'
        else:
            part = f'anullsrc=r=48000:cl=stereo:d={seconds(end - start)}'
        parts.append(part + ',asetpts=PTS-STARTPTS' + label)
        labels.append(label)
    parts.append(''.join(labels) + f'concat=n={len(labels)}:v=0:a=1[a]')
    return ';'.join(parts)


class RedubRenderer(Renderer):
    def render_redub(self, source, metadata, plan, destination, progress=lambda _: None, *, preview_range=None):
        if self.cancelled.is_set():
            raise Cancelled()
        destination = Path(destination)
        if destination.exists():
            raise FileExistsError(f'Файл уже существует: {destination}')
        if destination.suffix.lower() != '.mp4':
            raise ValueError('Укажите имя видео с расширением MP4.')
        duration_us = metadata['duration_us']
        if not 0 <= plan.start_us < plan.end_us <= duration_us:
            raise ValueError('Интервал переозвучки должен находиться в пределах видео.')
        original_indices = {track['index'] for track in metadata['audio']}
        if plan.original_audio_index is not None and plan.original_audio_index not in original_indices:
            raise ValueError('Выбранная исходная аудиодорожка не найдена.')
        voice_duration = probe_voice(plan.audio_path)
        if plan.end_us - plan.start_us > voice_duration + MAX_VOICE_ROUNDING_US:
            raise ValueError('Файл озвучки короче выбранного интервала. Уменьшите интервал.')

        start_us, end_us = (0, duration_us) if preview_range is None else preview_range
        if not 0 <= start_us < end_us <= duration_us:
            raise ValueError('Границы предпросмотра выходят за пределы видео.')
        duration = (end_us - start_us) / MICROSECONDS
        if preview_range is None:
            needed = Path(source).stat().st_size + math.ceil(duration * 25_000) + 4 * 1024**2
            if shutil.disk_usage(destination.parent).free < needed:
                raise RuntimeError('Недостаточно места для нового видео с озвучкой.')

        args = [binary('ffmpeg'), '-hide_banner', '-nostdin', '-v', 'error']
        if start_us:
            args += ['-ss', seconds(start_us)]
        args += ['-i', str(source)]
        if plan.start_us < start_us < plan.end_us:
            args += ['-ss', seconds(start_us - plan.start_us)]
        args += ['-i', str(plan.audio_path), '-filter_complex', audio_graph(plan, start_us, end_us),
                 '-map', f"0:{metadata['video_index']}", '-map', '[a]', '-c:a', 'aac', '-b:a', '192k']
        if preview_range is None:
            args += ['-c:v', 'copy']
        else:
            args += ['-vf', "scale='min(iw,1280)':'min(ih,720)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                     '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                     '-t', seconds(end_us - start_us)]
        args += ['-movflags', '+faststart', '-progress', 'pipe:1', '-nostats', '-n']
        self.on_status('Сборка предпросмотра озвучки' if preview_range else 'Замена звука в MP4')

        def validate(path):
            result = probe(path)
            if [track['codec'] for track in result['audio']] != ['aac']:
                raise RuntimeError('Не удалось проверить новую аудиодорожку.')
            tolerance = max(.15, 2 / metadata['fps'])
            if abs(result['duration_us'] / MICROSECONDS - duration) > tolerance:
                raise RuntimeError('Длительность результата отличается от выбранного интервала.')
            if preview_range is None:
                fields = ('video_codec', 'width', 'height', 'rotation')
                if any(result[field] != metadata[field] for field in fields):
                    raise RuntimeError('Параметры видеопотока результата отличаются от исходника.')

        return self._write_mp4(args, destination, duration, progress, validate)
